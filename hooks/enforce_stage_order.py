#!/usr/bin/env python3
"""
Hook 5 — stage-order enforcement: you may not start the next step until this one is finished.

WHY THIS EXISTS AND HOOK 4 DOES NOT COVER IT. Hook 4 verifies, at commit time, that the design
gate left the artifacts it should have. That is far too late for the failure it was meant to
catch. Operator, verbatim: "It is not showing the flowchart or sequence, not waiting at
appropriate steps. That's the problem. Commit is far, far in the future."

The agent walks past a gate mid-run — prints no diagrams, asks nothing, keeps going. By the time
anything is committed the user has already watched it happen. So the gate is enforced HERE, at
the tool call that begins the next stage:

    Agent        → launching reviewers or the council IS Stage 3 starting
    Edit/Write   → touching implementation files IS Stage 4 starting

THE EVIDENCE IS THE TRANSCRIPT, because it is the only record of what the user was actually
shown. Two conditions, and the second is what makes "wait" mechanical rather than aspirational:

    1. an assistant message carrying the presentation block — TWO fenced diagrams plus the
       📐 / 🔗 lines
    2. a reply from the USER after it — a turn that prints the block and barrels on never gave
       anyone the chance to answer, which is exactly the complaint

THE SECOND CONDITION IS THE USER'S CHOICE. `approvals.build` in `.tlmforge.json` says whether to
wait (`wait`) or to build while they review (`proceed`, the default). The first condition always
applies: nobody can review a design they were never shown. See `_lib/approvals.py`.

SAME INVERSION AS HOOK 4. Enforcement requires a `.run` marker, so a repo with no governed run
in progress is untouched, and an abandoned run ages out. Absence of evidence is never treated as
a violation: no transcript, no run, unreadable state → pass.

WHAT IS DELIBERATELY NOT BLOCKED: writes inside `specs/` and `docs/`. Drafting design.md, GOAL.md
and ARCHITECTURE.md is the gate's OWN work, and blocking it would deadlock the run at the very
step it is trying to enforce.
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
from transcript import human_replies, load_transcript_entries
import approvals
from answers import first_verdict
from safe import fail_open

# Tools that begin a later stage. Read-only tools are absent on purpose.
STAGE_ADVANCING = {"Agent", "Edit", "Write", "MultiEdit", "NotebookEdit"}

_FEATURE_NAME_RE = re.compile(r'^[a-zA-Z0-9_\-\.]+$')
RUN_MARKER = ".run"
RUN_MAX_AGE_S = 7 * 24 * 3600

# Paths that ARE the gate's own work. Writing these must never be blocked by the gate.
EXEMPT_DIR_PARTS = ("/specs/", "/docs/")

_BYPASS = "To proceed anyway: set TLMFORGE_HOOKS=0, or include 'just do it' in your message."

MSG_NO_BLOCK = """\
[tlmforge] The design has not been shown yet.

You are about to {action}, which starts the next stage — but no message in this session carries
the design presentation block.

Before going further, print IN ONE MESSAGE:
  • the ASCII flowchart, fenced
  • the ASCII sequence diagram, fenced
  • 📐 Design: specs/<feature>/design.md
  • 🏛 Architecture: docs/ARCHITECTURE.md
  • 🔗 the trail line

{next}

{bypass}
"""

_NEXT = {
    "wait": "then ask whether it reflects what the user wants built, and STOP so they can answer.",
    "proceed": "then ask for corrections and carry on building; the user reviews while you work.",
}

MSG_NOT_WAITED = """\
[tlmforge] The design was shown, but nobody was given a chance to answer.

This repo is set to wait for approval before building ("build": "wait" in .tlmforge.json or
.tlmforge.local.json), and this turn continued straight past the design.

End the turn after the block and the two questions, and wait for a reply.

{bypass}
"""


MSG_REFUSED = """\
[tlmforge] The user's last answer to the design was a no, or "not yet".

This repo waits for approval before building. Change the design, show the block again, and wait for
their answer.

{bypass}
"""


def _run(cmd, cwd=None, timeout=10):
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


def _own_run(repo_root, session):
    """The feature whose .run this session wrote last, or ""."""
    found = []
    for path in glob.glob(os.path.join(glob.escape(repo_root), "specs", "*", RUN_MARKER)):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                doc = json.loads(f.read(65536))
        except (OSError, ValueError, RecursionError):
            continue
        if session and isinstance(doc, dict) and doc.get("session_id") == session:
            started = doc.get("started_at")
            found.append((started if isinstance(started, (int, float)) else 0, os.path.basename(os.path.dirname(path))))
    return max(found)[1] if found else ""


def _deny(msg, **kw):
    print(msg.format(bypass=_BYPASS, **kw), file=sys.stderr)
    sys.exit(2)


def _text_of(entry):
    """All text in one transcript entry, whatever shape the content takes."""
    msg = entry.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(str(b.get("text") or ""))
        elif isinstance(b, str):
            out.append(b)
    return "\n".join(out)


def has_presentation_block(text):
    """
    Is this the presentation block the recipe mandates?

    Deliberately structural, not clever: TWO fenced blocks (flowchart and sequence) plus the
    path and trail markers. A single diagram is the "here is the updated flowchart" half-
    presentation the recipe calls a violation, and diagrams with no 📐/🔗 lines are not the
    block either — those lines are how the user finds the design and the issue.
    """
    if text.count("```") < 4:          # two fenced blocks = four fence markers
        return False
    if "📐" not in text:
        return False
    return "🔗" in text


@fail_open
def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        sys.exit(0)

    if is_hooks_disabled():
        sys.exit(0)

    tool = payload.get("tool_name", "")
    if tool not in STAGE_ADVANCING:
        sys.exit(0)

    # Writing the gate's own artifacts is how the gate gets DONE. Never block it.
    path = str((payload.get("tool_input") or {}).get("file_path") or "")
    if path:
        norm = "/" + path.replace(os.sep, "/").strip("/") + "/"
        if any(part in norm for part in EXEMPT_DIR_PARTS):
            sys.exit(0)

    r = _run(["git", "rev-parse", "--show-toplevel"], cwd=os.getcwd())
    if r.returncode != 0:
        sys.exit(0)
    repo_root = r.stdout.strip()

    # A repo that chose to wait gets the wait, with or without the flag.
    waits = approvals.load(repo_root).build == "wait"
    if not flag("stage_order_enforce") and not waits:
        sys.exit(0)

    marker = os.path.join(repo_root, "specs", ".tlmforge_active_feature")
    if os.path.isfile(marker):
        with open(marker, encoding="utf-8", errors="replace") as f:
            feature = f.read().strip()
    else:
        # The marker is written at Stage 1, after the design stop, so a repo that waits needs this too.
        feature = _own_run(repo_root, payload.get("session_id")) if waits else ""
    if not feature or not _FEATURE_NAME_RE.match(feature):
        sys.exit(0)

    # Same inversion as hook 4: only a governed, current run is enforced.
    run_path = os.path.join(repo_root, "specs", feature, RUN_MARKER)
    if not os.path.isfile(run_path):
        sys.exit(0)
    try:
        with open(run_path, encoding="utf-8", errors="replace") as f:
            run_doc = json.load(f)
        if not isinstance(run_doc, dict):
            sys.exit(0)
    except (OSError, json.JSONDecodeError, ValueError):
        sys.exit(0)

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

    transcript_path = payload.get("transcript_path")
    if not transcript_path or not os.path.isfile(transcript_path):
        sys.exit(0)   # no evidence either way — never block on missing information
    entries = load_transcript_entries(transcript_path)
    if not entries:
        sys.exit(0)

    # Per-message override, same escape hatch as every other hook.
    for e in reversed(entries):
        if e.get("type") == "user":
            if has_override(_text_of(e)):
                sys.exit(0)
            break

    shown_at = None
    for i, e in enumerate(entries):
        if e.get("type") == "assistant" and has_presentation_block(_text_of(e)):
            shown_at = i
    if shown_at is None:
        _deny(MSG_NO_BLOCK, next=_NEXT["wait" if waits else "proceed"],
              action="launch a subagent" if tool == "Agent" else "write implementation code")

    # ...and, when this repo waits, somebody answered it. Without this, printing the block and
    # continuing in the same turn would satisfy the gate, which is the exact behaviour being
    # enforced against.
    if waits:
        answers = [text for i, text in human_replies(entries) if i > shown_at]
        if not answers:
            _deny(MSG_NOT_WAITED)
        # The first sentence decides ("yes. no other comments"), and one yes is enough: a later
        # "no, use tabs" is about the code.
        if all(first_verdict(a) is False for a in answers):
            _deny(MSG_REFUSED)

    sys.exit(0)


if __name__ == "__main__":
    main()
