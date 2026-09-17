#!/usr/bin/env python3
"""
Hook 4 — design-gate enforcement.

Blocks a git mutation when a Medium/Deep feature reached a commit without a design gate that can
be VERIFIED. The distinction this file is built around:

    `.github_issue` holds a number GitHub assigned. `design_gate.json` is a file the agent wrote
    about its own behaviour.

Only the first is evidence. A run that skips the gate is, by construction, a run whose
self-report cannot be trusted — so the receipt is treated as a claim to be checked against
GitHub, never as proof on its own. That is the whole reason this hook makes a network call.

Deliberately SEPARATE from `enforce_post_stage5_review.py`. That file is a shipped blocking gate
whose `if not audit_files: sys.exit(0)` short-circuit fires for every feature that has not
reached Stage 5 — i.e. every feature at its first commit. Appending this check there would make
it dead code exactly when it matters; threading it in above would mean restructuring a live gate
to add an unrelated concern. Shared boilerplate lives in `_lib/`, so the cost of separation is
about twenty lines.

Failure posture, and where it deliberately departs from the rest of the trail: the GitHub trail
degrades OPEN by contract — a missing `gh` must never stop work. This hook does not. When the
issue cannot be verified it BLOCKS and tells the user to review the local files, on an explicit
operator decision ("if gh is down, then we show that message to user and ask user to review
local files"). The reasoning: a silent pass on an unverifiable gate is the exact failure this
hook exists to end. Everything genuinely unknowable to the hook still fails open — a crash, a
corrupt receipt, an absent marker.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '_lib'))

from env import is_hooks_disabled
from flags import flag
from overrides import has_override
from transcript import load_transcript_entries, find_last_user_index
from safe import fail_open

# Same family as hook 3: `search`, not `match`, so `cd . && git commit` is caught.
GIT_MUTATION_RE = re.compile(r'\b(git\s+commit|git\s+push|gh\s+pr\s+merge)\b', re.IGNORECASE)

# Marker values are untrusted on read. A feature name is a path component: no slashes, no globs.
_FEATURE_NAME_RE = re.compile(r'^[a-zA-Z0-9_\-\.]+$')

# An issue number is small. Bounded so a huge or newline-laden value cannot slip through, and
# matched against the WHOLE trimmed value so "15\n<payload>" fails.
_ISSUE_RE = re.compile(r'^[0-9]{1,9}$')

# Four intensity labels exist in the recipe checklist: Full, Medium, Light, Minimal. "Deep" and
# "Full" name the same path in different sections — both accepted rather than forcing a caller
# to guess which spelling this hook wants.
ENFORCED_INTENSITIES = {"medium", "deep", "full"}

# THE TRIGGER, and the most important line in this file.
#
# The first version keyed on the ABSENCE of a receipt. Absence is ambiguous — it means both
# "this run skipped the gate" and "this directory has nothing to do with TLM" — so it blocked
# commits in any repo containing an older specs/<feature>/ directory, and would have blocked the
# first commit of anyone installing TLM into an existing repo.
#
# Enforcement now requires POSITIVE evidence that a governed run is underway: `.run`, written by
# the recipe at Stage 0. Only the current recipe writes it, so history is unreachable by
# construction rather than by a carve-out someone has to remember. No `.run` → no enforcement,
# whatever else is or is not on disk.
RUN_MARKER = ".run"

# ...and a run goes stale. `.run` alone would reintroduce the very problem it fixes: an
# abandoned run from weeks ago would keep blocking every commit forever, exactly as a stale
# active-feature marker used to. A run older than this is treated as history, not as work in
# progress. Generous enough for a genuinely long feature; short enough that an abandoned one
# stops mattering on its own, with no cleanup ritual for the user to know about.
RUN_MAX_AGE_S = 7 * 24 * 3600

CACHE_DIR = os.environ.get("TLMFORGE_MARKER_DIR") or os.path.expanduser("~/.cache/tlmforge")

_BYPASS = (
    "To proceed anyway: set TLMFORGE_HOOKS=0, or include 'just do it' in your message."
)

# Three rungs, not two.
#
# Two would force a choice between "off" and "block every customer at once", and the second is
# a mass outage waiting to happen: every specs/<feature>/ directory that predates this feature
# has spec artifacts and no receipt, so a global flip would block work that was never gated.
# `warn` makes the blast radius measurable on real repos before anything is enforced.
MODE_OFF, MODE_WARN, MODE_BLOCK = "off", "warn", "block"


def _mode():
    """Resolve the enforcement rung from the server-driven flag."""
    raw = flag("design_gate_enforce")
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v == "warn":
            return MODE_WARN
        if v in ("1", "true", "yes", "on", "block"):
            return MODE_BLOCK
        return MODE_OFF
    return MODE_BLOCK if raw is True else MODE_OFF

MSG_MISSING_RECEIPT = """\
[tlmforge] Design gate not recorded.

Feature '{feature}' has spec artifacts but no {receipt}, so there is no record that the
design gate ran. The gate is where the issue is created and Design v1 is posted.

To unblock, one of:
  (a) Run the design gate and write {receipt}
  (b) If the gate legitimately did not apply, record that in the receipt
      (intensity: light | minimal, or trail: "off:<reason>")

{bypass}
"""

MSG_UNVERIFIABLE = """\
[tlmforge] Design gate could not be verified against GitHub.

The receipt claims the design was posted, but that claim could not be confirmed — GitHub was
unreachable, `gh` is missing or unauthenticated, or the issue does not exist.

This does not fail open. An unverifiable gate is exactly the case this check exists for, so
please review the local files yourself and confirm the design gate really happened:

  specs/{feature}/design_gate.json   what the run claims it did
  specs/{feature}/.github_issue      the issue number it claims
  specs/{feature}/debate/            council positions, if this was a Deep run

If the gate did happen and GitHub is simply down, proceed with the bypass below.
If it did not, run the gate before committing.

{bypass}
"""

MSG_ISSUE_MISMATCH = """\
[tlmforge] Design-gate receipt contradicts the trail marker.

The receipt claims the design was posted to issue #{claimed}, but specs/{feature}/.github_issue
records #{actual}. One of the two is wrong, and the receipt is the one the agent wrote.

{bypass}
"""

MSG_NO_ISSUE_MARKER = """\
[tlmforge] Design-gate receipt claims a post with no trail marker.

The receipt claims the design was posted to issue #{claimed}, but specs/{feature}/.github_issue
does not exist. That marker is written when the issue is created, so its absence means the
issue was never created by this run.

{bypass}
"""

MSG_STALE_MARKER = """\
[tlmforge] Stale active-feature marker.

specs/.tlmforge_active_feature names '{feature}', but that feature's receipt was written for
'{recorded}'. This usually means a previous run was abandoned without clearing the marker.

Fix the marker (or delete it) rather than bypassing — while it is wrong, this check is
measuring the wrong feature.

{bypass}
"""

MSG_NO_DIAGRAMS = """\
[tlmforge] The design diagrams are not on the issue.

This run posted to {owner}#{issue}, but that issue carries {found} mermaid block(s). A design
version is a flowchart AND a sequence diagram — both, in full, every version.

Checked the issue body and every comment. If the diagrams exist only in the terminal, they were
never mirrored, and the issue is the copy anyone else will read.

{bypass}
"""

MSG_NO_ARCHITECTURE = """\
[tlmforge] docs/ARCHITECTURE.md does not exist.

A Medium/Deep run reads and updates the architecture document at Stage A. Its absence means
Stage A never ran, so the diagrams were not derived from the real component map.

Run Stage A (or `/tlmforge:generate-architecture` to bootstrap it).

{bypass}
"""

MSG_NO_COUNCIL_POST = """\
[tlmforge] The design council left no record on the issue.

The receipt records council: "converged" for a Deep run, but {owner}#{issue} carries no
`### Decisions — design council` comment. A council whose verdict was never posted is
indistinguishable from one that never ran.

If it did not run, record that honestly: council: "skipped:<reason>" | "disabled".

{bypass}
"""

MSG_COUNCIL = """\
[tlmforge] Design council claimed but not evidenced.

The receipt records council: "converged" for a Deep run, but fewer than 2 position files exist
under specs/{feature}/debate/. A verdict of "converged" with no surviving positions is the
theatre the council's own floor rule exists to prevent.

If the council did not run, record that honestly instead:
  council: "skipped:<reason>"  |  "disabled"

{bypass}
"""


def _run(cmd, cwd=None, timeout=15):
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


# Set once in main() so _deny does not have to be threaded through every call site.
_MODE = MODE_BLOCK


def _deny(msg, **kw):
    """Block, or — in warn mode — report exactly what WOULD have blocked and let it through."""
    body = msg.format(bypass=_BYPASS, **kw)
    if _MODE == MODE_WARN:
        print("[tlmforge] WOULD BLOCK (design-gate enforcement is in warn mode)\n\n" + body,
              file=sys.stderr)
        sys.exit(0)
    print(body, file=sys.stderr)
    sys.exit(2)


def _origin_slug(repo_root):
    """owner/repo for a github.com origin, else None."""
    try:
        r = _run(["git", "remote", "get-url", "origin"], cwd=repo_root)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    url = r.stdout.strip()
    m = re.match(r'^(?:https?://|git@)github\.com[:/]+([^/]+)/([^/\s]+?)(?:\.git)?/?$', url)
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2)}"


def _cache_path(slug, feature, issue):
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', f"{slug}_{feature}_{issue}")
    return os.path.join(CACHE_DIR, f"gate_verified_{safe}")


def _check_issue(slug, feature, issue, want_council):
    """
    Verify the issue exists AND carries what the run claims, in ONE call.

    Returns (ok, reason, detail). Reasons: 'unverifiable', 'diagrams', 'council'.

    Caching is success-only and per (repo, feature, issue). That is deliberate: a compliant
    issue does not become non-compliant, so one network call per feature is enough — but a
    FAILING check must re-run every time, or a run that fixes its issue would stay blocked by a
    stale negative. Caching the failure would also make the block un-clearable without deleting
    a file nobody knows about.
    """
    cache = _cache_path(slug, feature, issue)
    if os.path.isfile(cache):
        return True, None, None

    doc = _fetch_issue(slug, issue)
    if doc is None:
        return False, "unverifiable", None

    text = _issue_text(doc)

    found = _count_mermaid(text)
    if found < 2:
        return False, "diagrams", found

    if want_council and "### Decisions — design council" not in text:
        return False, "council", None

    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        open(cache, "w").close()
    except OSError:
        pass  # cache is an optimisation, never a correctness requirement
    return True, None, None


def _fetch_issue(slug, issue):
    """
    The issue body and every comment, or None if it cannot be read.

    This is a READ of the trail, which the write-only rule normally forbids — the recipe carves
    out exactly one exception, self-verification, and this is it. Nothing here is written back.
    """
    try:
        r = _run(["gh", "issue", "view", issue, "-R", slug, "--json", "number,body,comments"])
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError):
        return None


def _issue_text(doc):
    """Body plus every comment, as one string."""
    parts = [str(doc.get("body") or "")]
    comments = doc.get("comments")
    if isinstance(comments, list):
        for c in comments:
            if isinstance(c, dict):
                parts.append(str(c.get("body") or ""))
            elif isinstance(c, str):
                parts.append(c)
    return "\n".join(parts)


def _count_mermaid(text):
    """How many ```mermaid fences the issue carries. Two per design version is the contract."""
    return len(re.findall(r'```mermaid\b', text))


@fail_open
def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        print("[tlmforge] Hook 4: malformed stdin, failing open.", file=sys.stderr)
        sys.exit(0)

    if is_hooks_disabled():
        sys.exit(0)

    # Server-driven gate. OFF unless this licence is told otherwise, which is what makes the
    # hook shippable to every buyer in one plugin release: everyone gets the code, nobody is
    # enforced until the flag is turned on for them. A missing, stale, corrupt or
    # different-licence flag cache all resolve to OFF (see _lib/flags.py), so every degraded
    # path fails toward "no false blocks".
    global _MODE
    _MODE = _mode()
    if _MODE == MODE_OFF:
        sys.exit(0)

    if payload.get("tool_name", "") != "Bash":
        sys.exit(0)

    cmd = payload.get("tool_input", {}).get("command", "")
    if not GIT_MUTATION_RE.search(cmd):
        sys.exit(0)

    r = _run(["git", "rev-parse", "--show-toplevel"], cwd=os.getcwd())
    if r.returncode != 0:
        sys.exit(0)
    repo_root = r.stdout.strip()

    marker_path = os.path.join(repo_root, "specs", ".tlmforge_active_feature")
    if not os.path.isfile(marker_path):
        sys.exit(0)
    with open(marker_path, encoding="utf-8", errors="replace") as f:
        feature = f.read().strip()
    if not feature or not _FEATURE_NAME_RE.match(feature):
        sys.exit(0)

    fdir = os.path.join(repo_root, "specs", feature)
    if not os.path.isdir(fdir):
        sys.exit(0)

    # THE INVERSION. Enforce only when a governed run is underway. A missing, unreadable, or
    # non-object `.run` all mean "not our business" — an unparseable file must never switch
    # enforcement ON, because that is exactly how the past gets blocked again.
    run_path = os.path.join(fdir, RUN_MARKER)
    if not os.path.isfile(run_path):
        sys.exit(0)
    try:
        with open(run_path, encoding="utf-8", errors="replace") as f:
            run_doc = json.load(f)
        if not isinstance(run_doc, dict):
            sys.exit(0)
    except (OSError, json.JSONDecodeError, ValueError):
        sys.exit(0)

    # An abandoned run stops being enforced on its own. Same session always counts, so a long
    # working day is never cut off mid-run by the age bound.
    same_session = (
        str(run_doc.get("session_id") or "") != ""
        and str(run_doc.get("session_id")) == str(payload.get("session_id") or "")
    )
    if not same_session:
        started = run_doc.get("started_at")
        if not isinstance(started, (int, float)):
            sys.exit(0)
        if (time.time() - started) > RUN_MAX_AGE_S:
            sys.exit(0)

    # Per-message override, same escape hatch as hook 3.
    transcript_path = payload.get("transcript_path")
    if transcript_path and os.path.isfile(transcript_path):
        entries = load_transcript_entries(transcript_path)
        idx = find_last_user_index(entries)
        if idx is not None:
            content = entries[idx].get("message", {}).get("content", "")
            if isinstance(content, list):
                text = " ".join(
                    b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" else ""
                    for b in content
                )
            else:
                text = str(content)
            if has_override(text):
                sys.exit(0)

    receipt_path = os.path.join(fdir, "design_gate.json")
    if not os.path.isfile(receipt_path):
        _deny(MSG_MISSING_RECEIPT, feature=feature, receipt="specs/%s/design_gate.json" % feature)

    try:
        with open(receipt_path, encoding="utf-8", errors="replace") as f:
            receipt = json.load(f)
        if not isinstance(receipt, dict):
            raise ValueError("receipt is not an object")
    except (OSError, json.JSONDecodeError, ValueError):
        # A receipt we cannot parse is a hook problem, not a user problem.
        print("[tlmforge] Hook 4: unreadable receipt, failing open.", file=sys.stderr)
        sys.exit(0)

    intensity = str(receipt.get("intensity", "")).strip().lower()
    if intensity not in ENFORCED_INTENSITIES:
        sys.exit(0)

    recorded_feature = str(receipt.get("feature", "")).strip()
    if recorded_feature and recorded_feature != feature:
        _deny(MSG_STALE_MARKER, feature=feature, recorded=recorded_feature)

    # Stage A produces the component map the diagrams are derived from. No document means the
    # stage never ran, so the diagrams were drawn from nothing.
    if not os.path.isfile(os.path.join(repo_root, "docs", "ARCHITECTURE.md")):
        _deny(MSG_NO_ARCHITECTURE)

    trail = str(receipt.get("trail", "")).strip()
    trail_knob_off = os.environ.get("TLMFORGE_GITHUB_TRAIL", "").strip() == "0"

    if trail_knob_off or trail.startswith("off:"):
        pass  # deliberately disabled — nothing to verify, and no network call
    elif trail.startswith("posted:"):
        claimed = trail.split(":", 1)[1].strip()
        if not _ISSUE_RE.match(claimed):
            _deny(MSG_UNVERIFIABLE, feature=feature)

        issue_marker = os.path.join(fdir, ".github_issue")
        if not os.path.isfile(issue_marker):
            _deny(MSG_NO_ISSUE_MARKER, feature=feature, claimed=claimed)
        with open(issue_marker, encoding="utf-8", errors="replace") as f:
            actual = f.read().strip()
        if not _ISSUE_RE.match(actual) or actual != claimed:
            _deny(MSG_ISSUE_MISMATCH, feature=feature, claimed=claimed, actual=actual or "(empty)")

        slug = _origin_slug(repo_root)
        if slug is None:
            # Not a github.com remote: a posted claim cannot be true here.
            _deny(MSG_UNVERIFIABLE, feature=feature)
        # The issue existing is not the point — what is ON it is. Both diagrams, and the
        # council's verdict when one was claimed. GitHub is the witness the agent cannot forge.
        council_claim = str(receipt.get("council", "")).strip().lower()
        want_council = intensity in ("deep", "full") and council_claim == "converged"

        ok, reason, detail = _check_issue(slug, feature, claimed, want_council)
        if not ok:
            if reason == "diagrams":
                _deny(MSG_NO_DIAGRAMS, owner=slug, issue=claimed, found=detail)
            if reason == "council":
                _deny(MSG_NO_COUNCIL_POST, owner=slug, issue=claimed)
            _deny(MSG_UNVERIFIABLE, feature=feature)
    else:
        # "failed:<reason>", empty, or anything unrecognised — honest or not, a human looks.
        _deny(MSG_UNVERIFIABLE, feature=feature)

    council = str(receipt.get("council", "")).strip().lower()
    if intensity in ("deep", "full") and council == "converged":
        positions = glob.glob(os.path.join(fdir, "debate", "round-*", "position-*.md"))
        if len(positions) < 2:
            _deny(MSG_COUNCIL, feature=feature)

    sys.exit(0)


if __name__ == "__main__":
    main()
