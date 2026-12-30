"""
Pin resolution, pack loading, and strictly-stricter composition — pure functions over the
filesystem. No git, no network; nothing calls this module yet (Phase 2/3 are the first
callers).

THE LOAD-BEARING RULE (see specs/policy-packs/GOAL.md § "The rule that makes the whole design
safe"): `pinned_source()` reads ONLY user/managed config, NEVER the working repo or cwd. A
`policy_source` planted on a feature branch of the audited repo must never take effect — that
would let anyone self-serve a bypass of their own org's policy.

The second load-bearing rule: `local_overrides()`, `resolve_rung()`, `load_pack()`, and
`pinned_source()` are all TOTAL — they never raise, regardless of how malformed a repo-local
`.tlmforge/policy.yaml`, a synced pack, or a config file is. A malformed input degrades to "no
override" / "no policies" (org policy unchanged, or ship inert), never to an uncaught
exception that an enforcement caller's fail-open wrapper would turn into "no enforcement" —
independently converged on by all three Stage 3 reviewers, and confirmed again at Stage 4
phase-end review (code-reviewer + tester): both found that a narrow `except YamlLiteError`
still let a Python `RecursionError` (from a deeply-nested document) or a bare `ValueError`
(from Python's own integer-string-conversion limit on an absurd digit token) escape uncaught.
Every filesystem read in this module now goes through `_read_small_file()`, which also caps
read size and refuses anything but a regular file — closing a symlink-to-`/dev/zero`-or-a-FIFO
denial-of-service the same review found.
"""
import glob
import hashlib
import json
import os
import re
import time

import yaml_lite

CONFIG_DIR_ENV = "TLMFORGE_CONFIG_DIR"
MANAGED_CONFIG_ENV = "TLMFORGE_MANAGED_CONFIG"
PACK_SCHEMA = 1
RUNGS = {"off": 0, "warn": 1, "block": 2}

# THE ONE definition of sync_policy.py's atomic-swap sibling naming convention:
# `<dest>.tmp-<pid>` / `<dest>.old-<pid>`. It lives here, in the lower layer, because BOTH sides
# need it and sync_policy.py already imports this module — sync_policy._PID_SUFFIX_RE is an alias
# for this object, not a second copy. Red-team PSR Finding 7 and architect PSR low: two
# independent definitions that disagreed on what counts as "our naming convention" produced a
# permanent, uncleanable "a sync is in flight" wedge, with no test tying the two sides together.
#
# The pid is bounded to 10 digits so a longer numeral is rejected as not ours rather than reaching
# os.kill(); that bound alone does not make os.kill() safe (a realistic 10-digit value can still
# exceed the platform's pid_t range) — see sync_policy._pid_is_alive()'s broadened except clause.
SIBLING_PID_SUFFIX_RE = re.compile(r"\.(?:tmp|old)-(\d{1,10})\Z")

_ID_RE = re.compile(r'\A[A-Za-z0-9_.-]{1,64}\Z')
_OWNER_REPO_RE = re.compile(r'\A[A-Za-z0-9_.-]+\Z')
_REF_RE = re.compile(r'\A[A-Za-z0-9_.\-/]+\Z')

# 256 KiB is generous headroom over any real config/policy file — this bounds every read in
# this module and, via _read_small_file's os.path.isfile() gate, also refuses to open a
# symlink pointing at a device or FIFO (which would otherwise hang or exhaust memory).
_MAX_FILE_BYTES = 262144


def _read_small_file(path):
    """
    Read a small regular text file, bounded. None for anything else: missing, not a regular
    file (a directory, a symlink to a device/FIFO, a broken symlink), or larger than the cap.
    Never raises.
    """
    try:
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > _MAX_FILE_BYTES:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(_MAX_FILE_BYTES)
    except OSError:
        return None


def user_config_path() -> str:
    config_dir = os.environ.get(CONFIG_DIR_ENV) or os.path.expanduser("~/.config/tlmforge")
    return os.path.join(config_dir, "config.yaml")


def managed_config_path() -> str:
    return os.environ.get(MANAGED_CONFIG_ENV) or "/etc/tlmforge/config.yaml"


def _read_config(path):
    """Return the parsed config dict, or None if the file is absent/unreadable/malformed."""
    text = _read_small_file(path)
    if text is None:
        return None
    try:
        doc = yaml_lite.load(text)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    return doc


def pinned_source() -> "str | None":
    """
    managed (if the file exists AND parses AND has a non-empty policy_source) else user; else
    None. A managed file that EXISTS but fails to parse is inert (None) and never falls back to
    the user file — a broken org-managed config must not silently hand control back to the
    user. `os.path.lexists` (not `exists`) so a dangling symlink at the managed path is treated
    as "exists but broken" (inert), the same as a corrupt regular file, rather than as "absent"
    (which would fall through to the user pin). NEVER reads any path under a working repo /
    cwd.
    """
    managed_path = managed_config_path()
    if os.path.lexists(managed_path):
        managed = _read_config(managed_path)
        if managed is None:
            return None
        src = managed.get("policy_source")
        if isinstance(src, str) and src.strip():
            return src.strip()

    user = _read_config(user_config_path())
    if user is not None:
        src = user.get("policy_source")
        if isinstance(src, str) and src.strip():
            return src.strip()

    return None


def parse_source(src: str) -> "tuple[str, str] | None":
    """
    "github:owner/repo@ref" -> ("https://github.com/owner/repo", ref). No "@ref" -> ref
    defaults to "HEAD". Only the "github:" scheme is recognised in Slice 1. Anything outside
    that allowlist, or failing the owner/repo/ref charset checks, returns None — callers treat
    that as "unpinned" (ship inert), never as a crash.
    """
    if not isinstance(src, str) or not src.startswith("github:"):
        return None

    rest = src[len("github:"):]
    if not rest:
        return None

    if "@" in rest:
        owner_repo, ref = rest.split("@", 1)
    else:
        owner_repo, ref = rest, "HEAD"

    parts = owner_repo.split("/")
    if len(parts) != 2:
        return None
    owner, repo = parts
    if not _OWNER_REPO_RE.match(owner) or not _OWNER_REPO_RE.match(repo):
        return None
    if ".." in owner or ".." in repo:
        return None
    if not ref or not _REF_RE.match(ref) or ref.startswith("-") or ref.startswith("/") or ".." in ref:
        return None

    return (f"https://github.com/{owner}/{repo}", ref)


def cache_dir() -> str:
    return os.environ.get("TLMFORGE_MARKER_DIR") or os.path.expanduser("~/.cache/tlmforge")


def policy_cache_dir(src: str) -> str:
    digest = hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]
    return os.path.join(cache_dir(), "policy", digest)


def meta_path(dest: str) -> str:
    return os.path.join(dest, ".meta.json")


def _read_meta(dest):
    """The meta dict if usable, else None. Never raises."""
    text = _read_small_file(meta_path(dest))
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    sha = doc.get("sha")
    if not isinstance(sha, str) or not sha.strip():
        return None
    return doc


def _pack_schema(dest):
    """Coerced schema int, or None if unreadable/unparseable/non-coercible."""
    text = _read_small_file(os.path.join(dest, "tlmforge.yaml"))
    if text is None:
        return None
    try:
        doc = yaml_lite.load(text)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    raw = doc.get("schema")
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


_LOAD_PACK_RETRIES = 40
_LOAD_PACK_RETRY_DELAY_S = 0.005


def _dir_identity(dest):
    """(dev, ino) of dest, or None if it does not currently exist. Never raises."""
    try:
        st = os.stat(dest)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _has_live_sync_sibling(dest):
    """True iff a <dest>.tmp-<pid>/<dest>.old-<pid> sibling currently exists -- evidence that
    sync_policy.py's atomic swap is (or very recently was) in flight for this exact dest, not just
    a stably-absent cache. No pid-liveness check: a false positive (a crashed sync's leftover
    sibling not yet cleaned up) costs at most this function's own bounded retry budget, never a
    wrong RESULT, since the loop still falls back to ([], None) on exhaustion exactly as it did
    before this existed.

    Matched with SIBLING_PID_SUFFIX_RE -- the SAME object sync_policy._cleanup_stale_siblings()
    uses to decide what it is willing to remove. Red-team PSR Finding 7: this used to match by
    string prefix alone while the cleaner required the full `-<1..10 digits>` shape, so a name the
    cleaner skipped as "not our naming convention" (e.g. an 11-digit suffix) was read here as
    permanent proof of a permanently-in-flight sync -- an uncleanable wedge adding the full retry
    budget to every PreToolUse/Bash for no change in outcome.

    What sharing the regex actually guarantees, stated precisely because the first version of this
    docstring claimed more (red-team PSR2 Finding 4): it closes the SHAPE axis only. A name this
    function trusts is a name the cleaner also recognises, and that much is true by construction.
    It is NOT true along the LIVENESS axis: the cleaner additionally refuses to remove a sibling
    whose pid is still alive (sync_policy.py's _pid_is_alive), while this function deliberately
    does not check liveness at all. So a well-shaped sibling naming any long-lived pid -- by pid
    reuse after a killed sync, or planted by anyone who can write the cache parent -- is still
    trusted here and still not cleaned there, and still costs the full retry budget (~0.2s,
    measured) on every PreToolUse/Bash. That residual is accepted for the reason in the first
    paragraph: it is a latency tax against a 12s hook budget and never a wrong RESULT. It is
    recorded in design.md's Honest limits, not closed."""
    parent = os.path.dirname(dest) or "."
    base = os.path.basename(dest)
    try:
        names = os.listdir(parent)
    except OSError:
        return False
    for name in names:
        if not name.startswith(base + ".tmp-") and not name.startswith(base + ".old-"):
            continue
        if SIBLING_PID_SUFFIX_RE.search(name[len(base):]):
            return True
    return False


def load_pack(dest: str) -> "tuple[list[dict], dict | None]":
    """
    1. meta_path(dest) missing/unreadable/not-JSON/not-a-dict/no non-empty string `sha` ->
       ([], None) unconditionally.
    2. tlmforge.yaml missing/unparseable, or its schema not coercible to an int, or that int
       greater than PACK_SCHEMA -> ([], meta) — meta is still returned so a "schema too new"
       message can still cite the SHA.
    3. iterate sorted(glob(dest/policies/*.yaml)) — `dest` is glob-escaped first, so a literal
       `[`/`?`/`*` in a cache path (an unusual but legal directory name) can never turn the
       lookup into a pattern that silently matches nothing. Each file must parse as a dict with
       a string `id` matching _ID_RE, else it is skipped (malformed-or-wrong-shaped are treated
       identically).
    4. a duplicate id across files keeps the FIRST occurrence by sorted filename.

    RETRY, added after the phase-2 concurrency test reproduced Stage 4's tester-predicted EC-17:
    this function makes THREE separate filesystem reads of `dest` (meta, schema, policies/*.yaml,
    then each individual policy file) that are not atomic with each other.
    `sync_policy.git_sync()`'s atomic swap (rename-aside/rename-in) always replaces the WHOLE
    `dest` subtree in one `os.rename()`, but a reader spanning that rename with several separate
    syscalls of its own can still observe a mix: some fields read from the generation that was
    there before the swap, others from the one that replaced it (or a moment where `dest` does
    not exist at all, between the two renames of an in-place replacement).

    The guard: snapshot dest's (dev, ino) identity via `_dir_identity()` before starting the
    reads and again after finishing them (including every individual policy file). If the
    identity is unchanged across the whole read — same tuple, or stably absent (None both times)
    — nothing could have swapped underneath us, and the result is trustworthy as-is. If it
    changed (appeared, disappeared, or became a different inode), the fields just read may mix
    two generations, so the whole read is retried from scratch. A STABLE case (genuinely missing
    cache, genuinely too-new schema) never sees its identity change, so it is unaffected and
    returns immediately on the first attempt. Exhausting every retry falls back to `([], None)`
    — the same safe, already-tested "nothing" state a reader gets from a stably-absent cache —
    never a mismatched result.

    Stage 5 final-audit fix round: "absent at both snapshots" is NOT always the stably-absent
    case above. If a live `<dest>.tmp-*`/`<dest>.old-*` sibling exists (sync_policy.py's own
    naming convention for its in-flight atomic swap), `dest` being absent at both snapshots is
    consistent with a sync landing in the exact sub-millisecond window between this function's two
    `_dir_identity()` calls, not with a genuinely, stably missing cache. That case now also
    retries, reusing this same bounded budget, instead of returning `([], None)` on the very first
    attempt — now that enforce_policy.py is a real consumer, `([], None)` flowing straight through
    to "no policy applies" can silently not-enforce a `block`-rung policy for that one race window.
    """
    for attempt in range(_LOAD_PACK_RETRIES):
        is_last_attempt = attempt == _LOAD_PACK_RETRIES - 1
        before = _dir_identity(dest)

        meta = _read_meta(dest)
        result = ([], None)
        if meta is not None:
            schema = _pack_schema(dest)
            if schema is None or schema > PACK_SCHEMA:
                result = ([], meta)
            else:
                pattern = os.path.join(glob.escape(dest), "policies", "*.yaml")
                policies = []
                seen_ids = set()
                for path in sorted(glob.glob(pattern)):
                    text = _read_small_file(path)
                    if text is None:
                        continue
                    try:
                        doc = yaml_lite.load(text)
                    except Exception:
                        continue
                    if not isinstance(doc, dict):
                        continue
                    policy_id = doc.get("id")
                    if not isinstance(policy_id, str) or not _ID_RE.match(policy_id):
                        continue
                    if policy_id in seen_ids:
                        continue
                    seen_ids.add(policy_id)
                    policies.append(doc)
                result = (policies, meta)

        after = _dir_identity(dest)
        stable = before == after
        if stable and before is None and after is None and _has_live_sync_sibling(dest):
            stable = False
        if stable:
            return result

        if not is_last_attempt:
            time.sleep(_LOAD_PACK_RETRY_DELAY_S)

    return ([], None)


def origin_label(meta: dict) -> str:
    """
    meta['source'] + meta['sha'] -> "repo@<sha[:7]>", e.g. "eng-policy@a1f3c92". A non-string
    `source`/`sha` (a hand-edited or truncated cache file) degrades to an empty piece rather
    than raising — `_read_meta` only validates `sha`'s presence/type for `load_pack`'s own
    gate, not every field a caller might later read off the same dict.
    """
    source = meta.get("source")
    source = source if isinstance(source, str) else ""
    sha = meta.get("sha")
    sha = sha if isinstance(sha, str) else ""
    repo = source.split("@", 1)[0].rstrip("/").split("/")[-1]
    return f"{repo}@{sha[:7]}"


def resolve_rung(org_rung, local_rung) -> str:
    """
    TOTAL — never raises regardless of either argument's type or value. `local_rung` not a
    string, or a string not in RUNGS (case-sensitive, exact match only), is treated as "no
    override" and `org_rung` is returned unchanged. `org_rung` not a string (or not in RUNGS)
    is likewise returned as-is, checked via isinstance BEFORE any `in RUNGS` membership test —
    an unhashable `org_rung` (a list or dict, from a structurally-valid-but-wrong-shaped
    policy's `level` field slipping past load_pack's id-only validation) must never reach a
    dict-membership check, which would raise TypeError. Otherwise the stricter (max by RUNGS
    order) of the two.
    """
    if not isinstance(local_rung, str) or local_rung not in RUNGS:
        return org_rung
    if not isinstance(org_rung, str) or org_rung not in RUNGS:
        return org_rung
    if RUNGS[local_rung] > RUNGS[org_rung]:
        return local_rung
    return org_rung


def local_overrides(repo_root: str) -> dict:
    """
    Reads repo_root/.tlmforge/policy.yaml -> {id: rung}. TOTAL: any parse failure, OSError, or
    wrong-shaped document degrades to {} (no overrides), never an exception. Schema: a flat
    block map `overrides: {<id>: <rung>}`. A `policy_source` key anywhere in this file is never
    read by this function.
    """
    path = os.path.join(repo_root, ".tlmforge", "policy.yaml")
    text = _read_small_file(path)
    if text is None:
        return {}
    try:
        doc = yaml_lite.load(text)
    except Exception:
        return {}
    if not isinstance(doc, dict):
        return {}
    overrides = doc.get("overrides")
    if not isinstance(overrides, dict):
        return {}
    return {k: v for k, v in overrides.items() if isinstance(k, str)}


def compose(org_policies: "list[dict]", overrides: dict) -> "list[dict]":
    """
    Applies resolve_rung() per policy id. An override for an id not present in org_policies is
    ignored (not an error) — including an id that isn't even hashable (a policy's `id` field is
    validated as a string by load_pack, but compose() is a pure function callers could in
    principle feed anything, so the lookup itself must not raise). Returns NEW dicts —
    org_policies is never mutated.
    """
    result = []
    for p in org_policies:
        new_p = dict(p)
        try:
            local_rung = overrides.get(p.get("id"))
        except TypeError:
            local_rung = None
        new_p["level"] = resolve_rung(p.get("level"), local_rung)
        result.append(new_p)
    return result
