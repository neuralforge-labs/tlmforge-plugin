"""Hands a tool call's conversation and folder from the hook to the server. Used once, good for ten minutes."""
import hashlib
import json
import os
import time
from typing import NamedTuple, Optional

from . import state

GOOD_FOR = 600


class Ticket(NamedTuple):
    log: str
    cwd: str
    session: str
    settings: tuple = (True, True, False)    # the server isn't told the plugin's switches


class Mixed(Exception):
    """Two windows made the same call at once, and this one can't be told from the other."""


def _key(tool: str, args: dict) -> str:
    return hashlib.sha256(json.dumps([tool, args, os.environ.get("CLAUDE_PROJECT_DIR") or ""], sort_keys=True).encode()).hexdigest()[:32]


def _id(use_id: str) -> str:
    return hashlib.sha256(use_id.encode()).hexdigest()[:32]


def write(tool: str, args: dict, *, use_id: str, log: str, cwd: str, session: str) -> None:
    folder = state.folder("tickets")
    state.clean(folder, GOOD_FOR)
    state.write(os.path.join(folder, f"{_key(tool, args)}-{_id(use_id)}.json"), {"log": log, "cwd": cwd, "session": session, "settings": list(state.settings()), "at": time.time()})


def take(tool: str, args: dict, use_id: str = "") -> Optional[Ticket]:
    folder, key = os.path.join(state.home(), "tickets"), _key(tool, args)
    try:
        state.clean(folder, GOOD_FOR)
        names = [n for n in os.listdir(folder) if (n.endswith(f"-{_id(use_id)}.json") if use_id else n.startswith(key + "-"))]
    except OSError:
        return None
    found = set()
    for n in names:
        path = os.path.join(folder, n)
        t = state.read(path)
        try:
            os.unlink(path)
        except OSError:
            continue         # another server was faster
        if isinstance(t, dict) and time.time() - t.get("at", 0) <= GOOD_FOR:
            found.add(Ticket(t["log"], t["cwd"], t["session"], tuple(t["settings"])))
    if len(found) > 1:
        raise Mixed()
    return found.pop() if found else None
