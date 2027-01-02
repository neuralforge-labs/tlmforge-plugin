"""What the three memory hooks share: read the event, never stand in the way, start the note-taker and the syncing."""
import json
import os
import subprocess
import sys
import time

from . import state

SWITCHES = "/plugin → Installed → tlmforge → Configure options"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def text(payload: dict, key: str) -> str:
    v = payload.get(key)
    return v if isinstance(v, str) else ""


def enabled() -> bool:
    """TLMFORGE_HOOKS=0 doesn't count here: it is for the checks that block. Memory has its own switch."""
    return state.SUPPORTED and not os.environ.get("TLMFORGE_MEMORY_CHILD")


def interactive() -> bool:
    """A person is typing here. Not so in a script's `claude -p`, which has no rules to learn."""
    entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT") or ""
    return bool(entry) and not entry.startswith("sdk") and not os.environ.get("CI")


def run(handle) -> None:
    """Prints one JSON object and exits 0, whatever happens."""
    out = {}
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict) and enabled():
            out = handle(payload) or {}
    except Exception as e:  # noqa: BLE001
        print(f"[tlm-memory] skipped: {type(e).__name__}", file=sys.stderr)
        try:
            if state.since():
                state.log("hook-failed", kind=type(e).__name__)
        except Exception:  # noqa: BLE001
            pass
    print(json.dumps(out))
    sys.exit(0)


def _background(module: str, *args: str, settings=None) -> None:
    """Outlives this hook. `settings`: for the tool server, which isn't told the plugin's switches."""
    switches = {f"CLAUDE_PLUGIN_OPTION_{k}": str(v).lower() for k, v in zip(("MEMORY", "MEMORY_IN_MEMX", "MEMORY_PER_REPO"), settings or ())}
    subprocess.Popen([sys.executable, "-m", "skills.memory." + module, *args], cwd=ROOT, env={**os.environ, **switches, "PYTHONPATH": ROOT},
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def start_pass(session: str, log: str) -> None:
    """Reads the conversation, then syncs."""
    state.save_session(session, log=log, started=time.time())
    _background("notes", "--log", log, "--session", session)


def start_sync(session: str = "", settings=None) -> None:
    if session:
        state.save_session(session, synced=time.time())
    _background("sync", settings=settings)
