#!/usr/bin/env python3
"""
SessionStart — shallow, TTL-gated sync of the pinned policy source into the local cache.

Mirrors fetch_flags.py's shape and its two guiding properties:

1. It must not tax session start. `fresh()` is a single `os.path.getmtime()` stat on the fast
   path — no subprocess is spawned at all once a session is inside the TTL window.
2. A failed sync must never destroy a good cache. `git_sync()` always clones fresh into a
   sibling `<dest>.tmp-<pid>` directory and only swaps it into place — via rename-aside,
   rename-in, then remove-old — once the clone AND the meta write have both succeeded. Any
   failure before that point leaves the existing `dest` untouched; the one documented exception
   is the sub-millisecond window between the two renames, where `dest` does not exist. Before the
   Stage 5 final-audit fix round, a concurrent reader observing exactly that window got
   `policy.load_pack() -> ([], None)` on its very first attempt — certified here as "already a
   safe, already-tested state, not a bug" back when nothing actually consumed that result. That
   stopped being true once enforce_policy.py became a real consumer: `([], None)` now flows
   straight through to "no policy applies," silently not-enforcing a `block`-rung policy for that
   one race window. `policy.load_pack()` now detects this specific case (dest absent at both its
   own before/after snapshots, but a live `<dest>.tmp-*`/`<dest>.old-*` sibling — this module's own
   naming convention above — proves a swap is in flight) and retries within its existing budget
   instead of returning immediately; see its docstring and
   `test_load_pack_retries_when_dest_is_absent_but_a_live_sync_sibling_exists`.

`git_sync()` takes an explicit (src_url, ref, dest) rather than a "github:" pin — it has no
opinion on where the pin came from. `sync()` is the dispatcher that turns a pinned source into
that call (or decides not to call it at all): hooks disabled, no pin, unparseable pin, and a
still-fresh cache are all handled here, in that order, each a plain early return.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '_lib'))

from env import is_hooks_disabled  # noqa: E402
from safe import fail_open  # noqa: E402
import policy  # noqa: E402

SYNC_TTL_S = 900  # 15 min. A plain local constant, NOT server-driven (unlike flags.py's cache).

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true", "GIT_CONFIG_NOSYSTEM": "1"}

# Repo-pointing GIT_* variables stripped from every git subprocess's env before GIT_ENV is
# layered on. If any of these is inherited (e.g. the session was launched from inside a git
# hook/rebase editor), git honours it over `cwd=dest` with NO error — silently reading/recording
# an unrelated repository (Stage 4 phase-end review EC-3).
_GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                   "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                   "GIT_CEILING_DIRECTORIES", "GIT_NAMESPACE")

# Reserved out of git_sync()'s own `timeout` budget for head_sha() after a successful clone —
# a purely local `git rev-parse HEAD` on the just-cloned dir, never a network call, so it does
# not need a large share, but it must still have its OWN timeout strictly under the caller's.
_HEAD_SHA_MARGIN_S = 2

_FULL_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")

# `<dest>.tmp-<pid>` / `<dest>.old-<pid>` — the trailing pid is load-bearing: it is how
# _cleanup_stale_siblings tells a leftover from a killed run apart from a live peer's own
# in-progress sibling (never age or existence alone). Bounded to 10 digits (Stage 5 final-audit
# fix round) — no real pid is longer than this on any platform, so an absurdly long numeral is
# rejected outright as "not our naming convention" rather than reaching _pid_is_alive() at all.
# NOTE: this bound alone does not make os.kill() safe — a realistic-looking 10-digit value can
# still exceed the platform's pid_t range (empirically, any value >= 2**31 on this platform); see
# _pid_is_alive()'s own broadened except clause for the fix that actually covers that case.
#
# ALIASED, not re-defined: policy.py's reader (_has_live_sync_sibling) must agree with this writer
# about what "our naming convention" is, or a name this function refuses to clean becomes permanent
# evidence of an in-flight sync over there — red-team PSR Finding 7, measured. One object, one
# convention.
_PID_SUFFIX_RE = policy.SIBLING_PID_SUFFIX_RE


def _git_env() -> dict:
    """The env for every git subprocess call: os.environ with every repo-pointing GIT_* variable
    stripped, then GIT_ENV's three prompt/config controls layered back on."""
    e = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    e.update(GIT_ENV)
    return e


def _report_failure(msg: str) -> None:
    """print() to stderr, but a closed/broken stderr must never itself crash a fail-open hook
    (Stage 4 phase-end review EC-6)."""
    try:
        print(msg, file=sys.stderr)
    except Exception:
        pass


def _pid_is_alive(pid: int) -> bool:
    """Stage 5 final-audit fix round: os.kill() raises OverflowError (not OSError) for a pid
    outside the platform's pid_t range — empirically, any value >= 2**31 on this platform, so even
    a realistic-looking 10-digit numeral (e.g. from a corrupt/hostile sibling name) can trigger it,
    uncaught, permanently freezing every subsequent sync. Treated the same as the existing
    can't-confirm-dead branch below: assume alive, don't touch it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError, ValueError):
        return True  # alive under another user (EPERM), or unknown — assume alive, don't touch it
    return True


def _dest_holds_a_complete_pack(dest: str) -> bool:
    """True iff dest currently has a readable meta file with a non-empty sha — positive evidence
    that some writer's complete atomic rename landed there. `os.path.lexists(dest)` alone is NOT
    sufficient evidence: a junk directory or dangling symlink also satisfies it (EC-5)."""
    return policy._read_meta(dest) is not None


def fresh(dest: str, ttl: int = SYNC_TTL_S) -> bool:
    """
    True iff dest's meta file exists and its mtime is within [now - ttl, now]. A future mtime
    (clock skew, restored backup) is deliberately NOT fresh — `mtime <= now and now - mtime <=
    ttl`, not `abs(now - mtime) <= ttl`, so a far-future mtime forces a resync rather than
    freezing the cache permanently (Stage 3 EC-25).
    """
    try:
        mtime = os.path.getmtime(policy.meta_path(dest))
    except OSError:
        return False
    now = time.time()
    return mtime <= now and (now - mtime) <= ttl


def head_sha(dest: str, timeout: float = 5) -> "str | None":
    """The resolved HEAD commit SHA inside dest, or None on any failure. Never raises."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, env=_git_env(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def write_meta(dest: str, doc: dict) -> None:
    """Temp file + os.replace inside dest, same pattern as fetch_flags._write_atomically."""
    os.makedirs(dest, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest, prefix=".meta.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        os.replace(tmp, policy.meta_path(dest))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cleanup_stale_siblings(dest: str) -> None:
    """
    Removes any `<dest>.tmp-*` / `<dest>.old-*` left behind by a killed previous run (a SIGKILL
    runs no `finally` in the killed process, so the NEXT invocation is where cleanup happens).

    Only a sibling whose encoded pid is confirmed DEAD is removed. Two SessionStarts opened close
    together (the normal case — a second window, or a `/clear`) each have their own live,
    in-progress `.tmp-<pid>` staging clone and possibly a live `.old-<pid>` rename-aside backup of
    the last-known-good cache; deleting either on age/existence alone destroys a concurrently
    running peer's state (Stage 4 phase-end review C1/EC-4 — reproduced live by two independent
    reviewers).
    """
    parent = os.path.dirname(dest) or "."
    base = os.path.basename(dest)
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        if not (name.startswith(base + ".tmp-") or name.startswith(base + ".old-")):
            continue
        m = _PID_SUFFIX_RE.search(name)
        if m is None:
            continue  # not our naming convention — leave it alone
        pid = int(m.group(1))
        if pid == os.getpid() or _pid_is_alive(pid):
            continue  # ours, or still in use by a live peer
        shutil.rmtree(os.path.join(parent, name), ignore_errors=True)


def git_sync(src_url: str, ref: str, dest: str, timeout: int = 8) -> bool:
    """
    Always clones fresh into a sibling temp dir with `--depth 1 --branch <ref>` — never a
    fetch+reset-hard against an existing dest, so there is exactly one code path regardless of
    whether dest already has a (possibly stale) pack in it. `ref == "HEAD"` (parse_source()'s
    documented default for an unqualified pin) omits `--branch` entirely rather than passing the
    literal string "HEAD" to it, which git rejects as an unknown branch name (Stage 4 phase-end
    review C1/EC-1) — omitting `--branch` clones the remote's actual default branch, which is
    what an unqualified pin means. A 40-hex-char ref (a pinned commit SHA) is rejected up front
    with a distinct, actionable message rather than attempted and failing as an indistinguishable
    clone/network error (EC-2) — shallow-cloning an arbitrary SHA needs server-side
    `uploadpack.allowReachableSHA1InWant`, which this Slice does not assume.

    Writes .meta.json INSIDE the temp dir, via write_meta(), BEFORE the atomic swap — a cache
    with policies but no meta, or vice versa, must never be observable.

    Auth/network/timeout failure -> exactly ONE stderr line naming the source (never git's own
    raw, possibly multi-line, output) -> return False. Never raises.
    """
    if _FULL_SHA_RE.match(ref):
        _report_failure(
            f"[tlmforge] policy sync failed for {src_url}: pinning an exact commit SHA is not "
            "supported yet — pin a branch or tag instead"
        )
        return False

    tmp = f"{dest}.tmp-{os.getpid()}"
    old = f"{dest}.old-{os.getpid()}"
    swapped_old = False
    try:
        # Stage 5 final-audit fix round: moved inside this try (was called before it) — this call
        # sat outside git_sync()'s own "never raises" contract, so an exception here (e.g. the
        # OverflowError above, before it was fixed) skipped straight to an uncaught crash instead
        # of degrading to the normal fail-open False every other failure mode in this function
        # already gets. Because cleanup never reached the point of removing the offending sibling,
        # every subsequent SessionStart hit the identical crash — a permanent, silent freeze.
        _cleanup_stale_siblings(dest)
        shutil.rmtree(tmp, ignore_errors=True)
        clone_timeout = max(0.5, timeout - _HEAD_SHA_MARGIN_S)
        clone_cmd = ["git", "clone", "--depth", "1"]
        if ref != "HEAD":
            clone_cmd += ["--branch", ref]
        clone_cmd += ["--", src_url, tmp]
        result = subprocess.run(
            clone_cmd, env=_git_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", timeout=clone_timeout,
        )
        if result.returncode != 0:
            raise RuntimeError("clone failed")

        sha = head_sha(tmp, timeout=_HEAD_SHA_MARGIN_S)
        if not sha:
            raise RuntimeError("could not resolve HEAD after clone")

        write_meta(tmp, {"source": f"{src_url}@{ref}", "sha": sha, "synced_at": time.time()})

        if os.path.lexists(dest):
            os.rename(dest, old)
            swapped_old = True
        try:
            os.rename(tmp, dest)
        except OSError:
            if _dest_holds_a_complete_pack(dest):
                # A concurrent sync of the same source already (re-)populated dest between our
                # check above and this rename with its OWN complete pack — benign, not a failure:
                # the shared cache still ends up with a complete pack (ours or the other
                # writer's). Our own `old` (now superseded) is safe to discard here rather than
                # leaked for the next invocation's _cleanup_stale_siblings to find.
                if swapped_old:
                    shutil.rmtree(old, ignore_errors=True)
                return True
            raise
        shutil.rmtree(old, ignore_errors=True)
        return True
    except Exception:
        _report_failure(f"[tlmforge] policy sync failed for {src_url}")
        if swapped_old and not _dest_holds_a_complete_pack(dest):
            # dest is either missing or holds junk (not a complete pack) — best-effort restore
            # of the previous good cache. Positive evidence (a readable meta), not mere
            # lexists(), gates this: a junk dest must be cleared, not left in place (EC-5).
            try:
                if os.path.lexists(dest):
                    if os.path.isdir(dest) and not os.path.islink(dest):
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        os.unlink(dest)
                os.rename(old, dest)
            except OSError:
                pass  # leaked as .old-<pid>; _cleanup_stale_siblings clears it next run
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sync() -> None:
    """
    The dispatcher. Never raises — every branch is a plain early return, and the one call that
    could fail (git_sync) already contracts to never raise either. main()'s @fail_open wrapper
    is defense in depth, not the primary mechanism.
    """
    if is_hooks_disabled():
        return

    src = policy.pinned_source()
    if src is None:
        return

    parsed = policy.parse_source(src)
    if parsed is None:
        return

    dest = policy.policy_cache_dir(src)
    if fresh(dest):
        return

    if not git_sync(parsed[0], parsed[1], dest) and not _dest_holds_a_complete_pack(dest):
        # Claude Code never shows stderr from a hook that exits 0. With no earlier copy to fall back
        # on, a pinned user would believe rules are checked when none are.
        print(json.dumps({"systemMessage": (
            f"[tlmforge] Your team rules could not be loaded from {parsed[0]}, so none are being "
            "checked. Git must be able to clone that repo over HTTPS without asking for a password "
            "(`gh auth setup-git` sets this up), and the pin must name a branch or tag.")}))


@fail_open
def main():
    sync()
    sys.exit(0)


if __name__ == "__main__":
    main()
