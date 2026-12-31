#!/usr/bin/env python3
import glob
import json
import os
import re
import stat
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '_lib'))

from env import is_hooks_disabled
from overrides import has_override
from transcript import load_transcript_entries, find_last_user_index
from safe import fail_open

# Use search (not match) so compound commands like `cd . && git commit` are caught.
# gh pr create is intentionally excluded per master-plan decision.
GIT_MUTATION_RE = re.compile(
    r'\b(git\s+commit|git\s+push|gh\s+pr\s+merge)\b',
    re.IGNORECASE,
)

# verdict_sha must be a hex SHA (4–40 chars). Rejects refs like "HEAD", "main".
_SHA_RE = re.compile(r'^[0-9a-fA-F]{4,40}$')

# active_feature must be a safe path component — no slashes, no wildcards.
_FEATURE_NAME_RE = re.compile(r'^[a-zA-Z0-9_\-\.]+$')

# User-accepted residual exit: the user accepted a known residual list at this exact HEAD.
_ACCEPTED_RESIDUAL = "accepted_residual.json"
_RESIDUAL_MAX_BYTES = 64 * 1024
_MIN_QUOTE_CHARS = 3

DENY_MSG = """\
[tlmforge] Stage 5 re-review required.

HEAD has changed since the final audit (red-team / architect) was recorded,
and the drift is not docs-only (code, an executable, a symlink, scripts/, or a
change outside specs/, docs/ and the root learnings.md). On `git commit` the
whole worktree counts — staged, unstaged and untracked — because this hook
runs before a chained `git add` has staged anything.

To unblock, one of:
  (a) Run a PSR scoped to the delta — ONE reviewer, regression-only, on
      `git diff <verdict_sha>..HEAD` — and save the result as:
        specs/<feature>/agent_verification/final_audit_<role>_psr_<HEAD>.json
  (b) Set TLMFORGE_HOOKS=0 to bypass enforcement for this session.
  (c) Record an accepted residual — after the USER has accepted the residual
      list, write specs/<feature>/agent_verification/accepted_residual.json with
      head_sha (the commit the user accepted at), accepted_by = "user",
      accepted_at, user_quote (the user's own words, verbatim from their
      message), and residuals: [...] (a non-empty list of non-empty strings).
      It holds only while everything after head_sha is docs-only; code
      changed after the acceptance needs (a) again.

Docs-only drift (.md/.json/.txt at mode 100644 under specs/ or docs/, the diagram
pages specs/<feature>/flow.html and flow.svg, docs/architecture/index.html, the root .tlmforge.json, or the root
learnings.md) passes without a PSR.
"""

# Docs-only drift exemption. A path counts as documentation only when ALL hold:
# extension in the allowlist, git mode 100644 (no executables, symlinks, gitlinks),
# and it lives under one of the roots or IS the root learnings.md by exact path.
# scripts/ is never documentation — operator tooling is production-impact code.
_DOC_EXTS = (".md", ".json", ".txt")
_DOC_ROOTS = ("specs/", "docs/")
_DOC_EXACT = ("learnings.md", ".tlmforge.json")     # .tlmforge.json: settings the run itself saves
# drawn by flow_page.py and arch_map.py
_FLOW_PAGE_RE = re.compile(r'^(?:specs/[^/]+/flow\.(?:html|svg)|docs/architecture/index\.html)$')
_DOC_MODE = "100644"
# `git diff --raw -z --no-renames`: ":<old> <new> <sha> <sha> <status>\0<path>\0"
_RAW_META_RE = re.compile(r'^:(\d{6}) (\d{6}) [0-9a-f]+\.* [0-9a-f]+\.* ([A-Z])\d*$')
_COMMIT_VERB_RE = re.compile(r'\bgit\s+commit\b', re.IGNORECASE)
# In-flight run state the hooks themselves read from the working tree (gitignored by Stage G1,
# but a repo missing that line must not block every post-audit commit on its own lock file).
_RUN_STATE_RE = re.compile(r'^specs/(?:\.tlmforge_active_feature|[^/]+/\.run)$')


def _run(cmd: list, cwd: str = None, capture: bool = True) -> subprocess.CompletedProcess:
    # errors="replace": `git diff -z` emits raw path bytes; a non-UTF-8 name must classify
    # (U+FFFD can never manufacture an allowlisted suffix or root), not raise and fail open.
    return subprocess.run(
        cmd,
        capture_output=capture,
        text=True,
        errors="replace",
        cwd=cwd,
    )


def _is_doc_path(path: str, mode: str) -> bool:
    if mode != _DOC_MODE:
        return False
    if _FLOW_PAGE_RE.match(path):
        return True
    if not path.lower().endswith(_DOC_EXTS):
        return False
    return path in _DOC_EXACT or path.startswith(_DOC_ROOTS)


def _raw_entries(args: list, cwd: str):
    """Parse `git diff --raw -z --no-renames ...`; return list of (mode, path) or None on any error."""
    r = _run(["git", "diff", "--raw", "-z", "--no-renames", *args], cwd=cwd)
    if r.returncode != 0:
        return None
    parts = r.stdout.split("\0")
    entries = []
    i = 0
    while i < len(parts) and parts[i]:
        m = _RAW_META_RE.match(parts[i])
        if not m or i + 1 >= len(parts):
            return None  # unclassifiable output → not exempt
        old_mode, new_mode, status = m.group(1), m.group(2), m.group(3)
        # A deletion's new mode is 000000 — judge the blob that existed.
        mode = old_mode if status == "D" else new_mode
        entries.append((mode, parts[i + 1]))
        i += 2
    return entries


def _oldest_sha(shas: list, cwd: str) -> str:
    """Return the SHA that is an ancestor of every other; '' if any is unreachable or they diverge."""
    uniq = sorted(set(shas))
    if len(uniq) == 1:
        return uniq[0]
    for cand in uniq:
        ok = True
        for other in uniq:
            if other == cand:
                continue
            r = _run(["git", "merge-base", "--is-ancestor", cand, other], cwd=cwd)
            if r.returncode != 0:
                ok = False
                break
        if ok:
            return cand
    return ""


def _worktree_entries(cwd: str):
    """
    Everything a `git commit` in this command could carry: index + tracked worktree vs HEAD,
    plus untracked (non-ignored) files with lstat-derived modes. The hook is PreToolUse, so a
    chained `git add …` has not run yet — the index alone says nothing. None on any error.
    """
    entries = _raw_entries(["HEAD"], cwd)
    if entries is None:
        return None
    r = _run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=cwd)
    if r.returncode != 0:
        return None
    for rel in r.stdout.split("\0"):
        if not rel or _RUN_STATE_RE.match(rel):
            continue
        try:
            st = os.lstat(os.path.join(cwd, rel))
        except OSError:
            return None  # e.g. a non-UTF-8 name we cannot re-address → not exempt
        if stat.S_ISLNK(st.st_mode):
            mode = "120000"
        elif st.st_mode & 0o111:
            mode = "100755"
        else:
            mode = "100644"
        entries.append((mode, rel))
    return entries


def _docs_only_drift(base_shas: list, cmd: str, cwd: str) -> bool:
    """
    True iff every change between the oldest audited SHA and what this command would commit or
    push is a documentation blob. Fails closed: any git error, unreachable base, divergent bases,
    empty/unclassifiable output → False (fall through to the PSR / override / block path).
    """
    base = _oldest_sha(base_shas, cwd)
    if not base:
        return False
    entries = _raw_entries([base, "HEAD"], cwd)
    if entries is None:
        return False
    if _COMMIT_VERB_RE.search(cmd):
        wt = _worktree_entries(cwd)
        if wt is None:
            return False
        entries += wt
    if not entries:
        return False
    return all(_is_doc_path(path, mode) for mode, path in entries)


def _normalize_sha(sha: str, cwd: str) -> str:
    """Expand short or full SHA to 40-char form; return '' on failure."""
    r = _run(["git", "rev-parse", sha], cwd=cwd)
    if r.returncode != 0:
        return ""
    return r.stdout.strip()


def _user_message_texts(transcript_path: str) -> list:
    """Text of every genuine user turn; tool_result blocks, assistant and isMeta (injected) entries never count."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return []
    texts = []
    for entry in load_transcript_entries(transcript_path):
        if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isMeta"):
            continue
        message = entry.get("message")
        content = message.get("content", "") if isinstance(message, dict) else ""
        if isinstance(content, list):
            content = " ".join(
                b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text", ""), str)
                else ""
                for b in content
            )
        if isinstance(content, str):
            texts.append(content)
    return texts


def _squash(text: str) -> str:
    return " ".join(text.split()).lower()


def _read_residual_file(av_dir: str):
    """Parse accepted_residual.json; None unless it is a small regular file holding a JSON object."""
    path = os.path.join(av_dir, _ACCEPTED_RESIDUAL)
    st = os.lstat(path)  # lstat first: a symlink or FIFO must never be opened (a FIFO would hang)
    if not stat.S_ISREG(st.st_mode) or st.st_size > _RESIDUAL_MAX_BYTES:
        return None
    with open(path, "rb") as f:
        raw = f.read(_RESIDUAL_MAX_BYTES + 1)
    if len(raw) > _RESIDUAL_MAX_BYTES:
        return None
    data = json.loads(raw.decode("utf-8-sig"))
    return data if isinstance(data, dict) else None


def _has_accepted_residual(av_dir: str, head_sha: str, cwd: str, cmd: str, transcript_path) -> bool:
    """
    True iff <av_dir>/accepted_residual.json records a USER acceptance and nothing but
    documentation has changed since the anchor commit it names. head_sha in the file is an
    ANCHOR, not an exact-HEAD binding: the acceptance commit itself moves HEAD, and a binding to
    one SHA would deny its own follow-up push. Valid file means: a regular file (no symlink, FIFO)
    of at most 64 KB; a JSON object with a hex head_sha reachable in the repo, accepted_by == "user",
    non-blank accepted_at, a user_quote (>= 3 chars) that appears in a genuine user turn of the
    transcript, and a non-empty list of non-blank strings in residuals. Scope: anchor..HEAD (plus,
    for `git commit`, the pending worktree) must be docs-only; an empty scope is accepted. Any
    read, parse, type or git error → False (fail closed for this exit only).
    """
    try:
        data = _read_residual_file(av_dir)
        if data is None:
            return False
        sha = data.get("head_sha")
        if not isinstance(sha, str) or not _SHA_RE.match(sha.strip()):
            return False
        anchor = _normalize_sha(sha.strip(), cwd)
        if not anchor:
            return False
        if data.get("accepted_by") != "user":
            return False
        accepted_at = data.get("accepted_at")
        if not isinstance(accepted_at, str) or not accepted_at.strip():
            return False
        quote = data.get("user_quote")
        if not isinstance(quote, str) or len(quote.strip()) < _MIN_QUOTE_CHARS:
            return False
        residuals = data.get("residuals")
        if not isinstance(residuals, list) or not residuals:
            return False
        if not all(isinstance(r, str) and r.strip() for r in residuals):
            return False
        needle = _squash(quote)
        if not any(needle in _squash(t) for t in _user_message_texts(transcript_path)):
            return False
        entries = [] if anchor == head_sha else _raw_entries([anchor, "HEAD"], cwd)
        if entries is None:
            return False
        if _COMMIT_VERB_RE.search(cmd):
            wt = _worktree_entries(cwd)
            if wt is None:
                return False
            entries += wt
        return all(_is_doc_path(path, mode) for mode, path in entries)
    except (OSError, ValueError, RecursionError):
        return False


@fail_open
def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        print("[tlmforge] Hook 3: malformed stdin, failing open.", file=sys.stderr)
        sys.exit(0)

    if is_hooks_disabled():
        sys.exit(0)

    tool_name = payload.get("tool_name", "")
    if tool_name != "Bash":
        sys.exit(0)

    cmd = payload.get("tool_input", {}).get("command", "")
    if not GIT_MUTATION_RE.search(cmd):
        sys.exit(0)

    # Find repo root from cwd
    run_cwd = os.getcwd()
    r = _run(["git", "rev-parse", "--show-toplevel"], cwd=run_cwd)
    if r.returncode != 0:
        sys.exit(0)
    repo_root = r.stdout.strip()

    # Read active feature marker
    marker_path = os.path.join(repo_root, "specs", ".tlmforge_active_feature")
    if not os.path.isfile(marker_path):
        sys.exit(0)
    with open(marker_path, encoding="utf-8", errors="replace") as f:
        active_feature = f.read().strip()
    # C-3: reject path-traversal and glob-expansion in feature name
    if not active_feature or not _FEATURE_NAME_RE.match(active_feature):
        sys.exit(0)

    # Glob final audit files
    av_dir = os.path.join(repo_root, "specs", active_feature, "agent_verification")
    audit_pattern = os.path.join(av_dir, "final_audit_*.json")
    audit_files = [
        p for p in glob.glob(audit_pattern)
        if "_psr_" not in os.path.basename(p)
    ]
    if not audit_files:
        sys.exit(0)

    # Extract verdict_sha values from audit files.
    # Distinguish:
    #   - field absent → Stage 3 file, no enforcement, skip
    #   - field present but not hex → invalid (C-1: reject git refs like "HEAD")
    #   - field present and hex → enforce
    verdict_shas = []
    invalid_sha_found = False
    for fpath in audit_files:
        try:
            with open(fpath, encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        sha = data.get("verdict_sha")
        if sha is None:
            continue  # field absent → Stage 3 file, skip
        if isinstance(sha, str) and _SHA_RE.match(sha.strip()):
            verdict_shas.append(sha.strip())
        else:
            # C-1: field present but not a valid hex SHA → block, don't ignore
            invalid_sha_found = True

    if not verdict_shas:
        if invalid_sha_found:
            print(DENY_MSG, file=sys.stderr)
            sys.exit(2)
        sys.exit(0)

    # Get HEAD
    r = _run(["git", "rev-parse", "HEAD"], cwd=repo_root)
    if r.returncode != 0:
        # EC-2: fresh repo with no commits — warn and pass through
        print(
            "[tlmforge] Hook 3: git rev-parse HEAD failed (no commits?), failing open.",
            file=sys.stderr,
        )
        sys.exit(0)
    head_sha = r.stdout.strip()

    # Normalize verdict_shas; if any matches HEAD → pass through
    normalized_shas = []
    for vsha in verdict_shas:
        normalized = _normalize_sha(vsha, repo_root)
        if normalized and normalized == head_sha:
            sys.exit(0)
        # An unnormalizable SHA (rebased away, typo) disqualifies the exemption entirely.
        normalized_shas.append(normalized)

    # HEAD drifted. Docs-only drift (Stage 6/7's own artifacts) needs no PSR.
    if all(normalized_shas) and _docs_only_drift(normalized_shas, cmd, repo_root):
        sys.exit(0)

    # Check override phrase in last user message.
    transcript_path = payload.get("transcript_path")
    if transcript_path and os.path.isfile(transcript_path):
        entries = load_transcript_entries(transcript_path)
        last_user_idx = find_last_user_index(entries)
        if last_user_idx is not None:
            user_content = entries[last_user_idx].get("message", {}).get("content", "")
            if isinstance(user_content, list):
                # Skip tool_result blocks — they carry tool output, not user intent
                text = " ".join(
                    b.get("text", "") if isinstance(b, dict) and b.get("type") == "text"
                    else ""
                    for b in user_content
                )
            else:
                text = str(user_content)
            if has_override(text):
                sys.exit(0)

    # Check for valid PSR marker(s).
    psr_pattern = os.path.join(av_dir, f"final_audit_*_psr_{head_sha}.json")
    psr_files = glob.glob(psr_pattern)
    for psr_path in psr_files:
        try:
            with open(psr_path, encoding="utf-8", errors="replace") as f:
                psr_data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        psr_sha = psr_data.get("verdict_sha")
        if not psr_sha or not isinstance(psr_sha, str):
            continue
        psr_sha = psr_sha.strip()
        # C-1: reject refs in PSR files too
        if not _SHA_RE.match(psr_sha):
            continue
        normalized_psr = _normalize_sha(psr_sha, repo_root)
        if normalized_psr and normalized_psr == head_sha:
            sys.exit(0)

    # User-accepted residual anchored at an earlier HEAD, docs-only since.
    if _has_accepted_residual(av_dir, head_sha, repo_root, cmd, transcript_path):
        sys.exit(0)

    # Block
    print(DENY_MSG, file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
