"""The switches, since when memory is on, and a few facts per conversation."""
import json
import math
import os
import re
import tempfile
import time
from contextlib import contextmanager
from typing import List, NamedTuple

try:
    import fcntl
    import pwd
except ImportError:          # Windows: memory is off there
    fcntl = pwd = None

SUPPORTED = fcntl is not None
MAX_LOG = 1024 * 1024
KEEP = 30 * 86400            # a conversation nobody came back to
# The last ones are from versions before 0.15, which could keep unsent text in spool/.
STORE_FILES = ("memory.db", "memory.db-wal", "memory.db-shm", "memory.db-journal", "memory.db.damaged", "memory.log", "devmem.log")
FOLDERS = ("sessions", "tickets", "spool/failed", "spool/dead", "spool", "state")


class Settings(NamedTuple):
    on: bool
    memx: bool               # False: this computer only
    per_repo: bool           # False: the repos of one owner share their rules


def settings() -> Settings:
    """The plugin's switches. Claude Code passes only the ones somebody answered, so the defaults stand here too."""
    def switch(name: str, default: bool) -> bool:
        return {"true": True, "false": False}.get(os.environ.get("CLAUDE_PLUGIN_OPTION_" + name, ""), default)
    return Settings(switch("MEMORY", True), switch("MEMORY_IN_MEMX", True), switch("MEMORY_PER_REPO", False))


def _in_repo(path: str) -> bool:
    while True:
        if os.path.lexists(os.path.join(path, ".git")):
            return True
        if os.path.dirname(path) == path:
            return False
        path = os.path.dirname(path)


def _usable(path: str) -> bool:
    """A repo's settings can set variables, HOME too, so none may lead into a repo."""
    return os.path.isabs(path) and not _in_repo(os.path.realpath(path))


def user_home() -> str:
    user = os.path.expanduser("~")
    return pwd.getpwuid(os.getuid()).pw_dir if pwd and not _usable(user) else user      # may be a repo itself, for dotfiles


def home() -> str:
    """TLMFORGE_MEMORY_HOME, else ~/.tlmforge/memory."""
    env = os.environ.get("TLMFORGE_MEMORY_HOME") or ""
    return env if _usable(env) else os.path.join(user_home(), ".tlmforge", "memory")


def folder(name: str = "") -> str:
    path = os.path.join(home(), name) if name else home()
    os.makedirs(home(), mode=0o700, exist_ok=True)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def read(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def write(path: str, data) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp_")  # 0600
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:    # a full disk
        os.unlink(tmp)
        raise


@contextmanager
def lock(name: str, wait: float = 2.0):
    """One process at a time. Yields False if somebody else holds it for longer than `wait`."""
    with open(os.path.join(folder("locks"), name + ".lock"), "w", opener=lambda p, f: os.open(p, f, 0o600)) as f:
        end = time.time() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= end:
                    yield False
                    return
                time.sleep(0.02 if wait < 60 else 1)
        yield True


# ── since when it is on ──────────────────────────────────────────────────────

def _config_path() -> str:
    return os.path.join(home(), "config.json")


def _number(key: str) -> float:
    c = read(_config_path())
    x = c.get(key) if isinstance(c, dict) else None
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0 else 0.0


def since() -> float:
    """Nothing typed before this is read. 0: the developer hasn't seen the line that says memory is on, so nothing is read, kept or sent."""
    return _number("since")


def _change(fn, wait: float = 2.0):
    with lock("config", wait) as got:
        if not got:
            raise TimeoutError("another window is changing the memory settings")
        c = read(_config_path())
        c = c if isinstance(c, dict) else {}
        out = fn(c)
        write(_config_path(), c)
        return out


def start(at: float, memx: bool = True) -> bool:
    """True for the one window that is to tell the developer. `memx`: the line says that the rules go to MemX."""
    if since():
        return False

    def change(c):
        if since():
            return False
        c.update(since=at, memx=memx)
        return True
    return _change(change)


def _get(key: str):
    c = read(_config_path())
    return c.get(key) if isinstance(c, dict) else None


def _once(key: str, value) -> bool:
    """True for the one window that changes it."""
    return _get(key) != value and _change(lambda c: c.get(key) != value and (c.update({key: value}) or True))


def memx_told() -> bool:
    """Have they seen a line that says the rules go to MemX?"""
    return _get("memx") is True


def tell_memx() -> bool:
    return _once("memx", True)


def account() -> str:
    """The mark of the license the rules are kept under in MemX, "" before the first time. Here and not with the rules, so that it outlives them."""
    a = _get("account")
    return a if isinstance(a, str) else ""


def set_account(mark: str) -> None:
    _once("account", mark)


def tell_other(mark: str) -> bool:
    return _once("other", mark)


def stop() -> None:
    if since():
        _change(lambda c: c.pop("since", None), wait=10.0)


def wiping() -> float:
    """When the developer had everything deleted, until MemX has been told."""
    return _number("wipe")


def wipe_account() -> str:
    """The license that was for."""
    a = _get("wipe_account")
    return a if isinstance(a, str) else ""


def wiped_spaces() -> List[str]:
    found = _get("wipe_spaces")
    return [s for s in found if isinstance(s, str)] if isinstance(found, list) else []


def wiped(at: float) -> None:
    _change(lambda c: [c.pop(k, None) for k in ("wipe", "wipe_spaces", "wipe_account")] if c.get("wipe") == at else None, wait=10.0)


# ── per conversation, only while memory is on ────────────────────────────────

def _session_path(session: str) -> str:
    return os.path.join(home(), "sessions", re.sub(r"[^A-Za-z0-9_-]", "_", session)[:128] + ".json")


def session(session_id: str) -> dict:
    s = read(_session_path(session_id))
    return s if isinstance(s, dict) else {}


def save_session(session_id: str, **values) -> None:
    path = _session_path(session_id)
    folder("sessions")
    if not os.path.exists(path):
        clean(os.path.dirname(path), KEEP)
    write(path, {**session(session_id), **values})


def sessions() -> List[dict]:
    try:
        names = os.listdir(os.path.join(home(), "sessions"))
    except OSError:
        return []
    return [s for s in (read(os.path.join(home(), "sessions", n)) for n in names if n.endswith(".json")) if isinstance(s, dict) and s]


def clean(path: str, age: float) -> None:
    for name in os.listdir(path):
        p = os.path.join(path, name)
        if not name.endswith(".json") and not name.startswith(".tmp_"):
            continue         # not ours
        try:
            if time.time() - os.path.getmtime(p) > age:
                os.unlink(p)
        except OSError:
            pass


def log(event: str, **values) -> None:
    """Ids, counts and states. Never text."""
    path = os.path.join(folder(), "memory.log")
    long = os.path.exists(path) and os.path.getsize(path) > MAX_LOG
    with open(path, "w" if long else "a", opener=lambda p, f: os.open(p, f, 0o600)) as f:
        f.write(json.dumps({"at": round(time.time(), 1), "event": event, **values}) + "\n")


def delete_all(at: float, spaces=()) -> List[str]:
    """Remove our own files by name, and leave a note to do the same in MemX. Returns what could not be removed.

    The new time comes first: it stops a reader that is at work. The locks stay: they are empty, and another process may be holding one.
    """
    _change(lambda c: c.update(since=at, wipe=at, wipe_account=c.get("wipe_account") or c.get("account") or "", wipe_spaces=sorted({*spaces, *(c.get("wipe_spaces") or [])})), wait=10.0)
    left = []
    paths = [os.path.join(home(), n) for n in (*STORE_FILES, *(n for n in os.listdir(home()) if n.startswith(".tmp_")))]
    for f in FOLDERS:
        d = os.path.join(home(), f)
        paths += [p for p in (os.path.join(d, n) for n in (os.listdir(d) if os.path.isdir(d) else [])) if not os.path.isdir(p)]
    for p in paths:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        except OSError:
            left.append(p)
    for f in FOLDERS:
        try:
            os.rmdir(os.path.join(home(), f))
        except OSError:
            pass
    return left
