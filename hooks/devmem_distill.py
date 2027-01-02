#!/usr/bin/env python3
"""SessionEnd, PreCompact: read what the developer typed in this conversation, in the background."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from skills.memory import hook, state  # noqa: E402


def handle(p: dict) -> dict:
    session, log = hook.text(p, "session_id"), hook.text(p, "transcript_path")
    if session and log and hook.interactive() and state.settings().on and state.since() and os.path.exists(log):
        hook.start_pass(session, log)
    return {}


if __name__ == "__main__":
    hook.run(handle)
