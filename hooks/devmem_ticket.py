#!/usr/bin/env python3
"""PreToolUse on the memory tools: tell the server which conversation and folder the call comes from.

Claude Code starts the server without either, and one server process can't see them for itself.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from skills.memory import hook, tickets  # noqa: E402


def handle(p: dict) -> dict:
    tool, args = hook.text(p, "tool_name").rsplit("__", 1)[-1], p.get("tool_input")
    log, cwd = hook.text(p, "transcript_path"), hook.text(p, "cwd")
    if tool and log and cwd:
        tickets.write(tool, args if isinstance(args, dict) else {}, use_id=hook.text(p, "tool_use_id"), log=log, cwd=cwd, session=hook.text(p, "session_id"))
    return {}


if __name__ == "__main__":
    hook.run(handle)
