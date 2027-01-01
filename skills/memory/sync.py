"""Keeps the copy on this computer and MemX the same. MemX merges and keeps the rules; the copy works without a connection.

  python3 -m skills.memory.sync
"""
import os
import sqlite3
import sys
import time
from typing import Tuple

from . import memx, state
from .rules import Newer, Rules

BATCH = 20
LONG = 100.0                 # MemX may have to wake up, and takes about a second to merge a rule


def possible() -> bool:
    s = state.settings()
    return bool(state.SUPPORTED and s.on and s.memx and state.since() and state.memx_told() and memx.theirs())


def _wipe() -> bool:
    """Is there a "delete everything" that MemX hasn't heard of?"""
    return bool(state.wiping()) and state.wipe_account() in ("", memx.mark())


def _leaving() -> bool:
    """What they had deleted or forgotten leaves MemX also after they switched it off."""
    if not (state.SUPPORTED and memx.theirs() and state.account() == memx.mark()):
        return False
    try:
        with Rules(create=False) as db:
            return _wipe() or bool(db.gone())
    except (FileNotFoundError, sqlite3.Error, Newer):
        return _wipe()


def run() -> str:
    """"ok", "down", "refused", "busy" or "off"."""
    full = possible()
    if not full and not _leaving():
        return "off"
    with state.lock("sync", wait=0) as alone:
        if not alone:
            return "busy"
        sent = 0
        try:
            if _wipe():
                at = state.wiping()
                memx.call("delete-all", {"spaces": state.wiped_spaces(), "ago": max(0, time.time() - at)}, LONG)    # not what was learned on another computer since
                state.wiped(at)
            try:
                sent, status = _rules(full)
            except sqlite3.DatabaseError as e:
                if type(e) is not sqlite3.DatabaseError or not full:
                    raise
                _set_aside()
                sent, status = _rules(full)
        except memx.Failed as e:
            status = str(e)
        state.log("sync", status=status, sent=sent)
        return status


def _set_aside() -> None:
    """The file is damaged. A new one is filled from MemX."""
    path = os.path.join(state.home(), "memory.db")
    os.replace(path, path + ".damaged")
    for end in ("-wal", "-shm"):
        try:
            os.unlink(path + end)
        except FileNotFoundError:
            pass


def _rules(full: bool) -> Tuple[int, str]:
    if not full and not os.path.exists(os.path.join(state.home(), "memory.db")):
        return 0, "ok"
    with Rules() as db:
        try:
            sent, status = _both_ways(db) if full else (_forget(db, _list(db)) and 0, "ok")
        except memx.Failed as e:
            sent, status = 0, str(e)
        db.kv_set("memx", status)
        return sent, status


def _list(db: Rules) -> list:
    got = memx.call("list", {"spaces": db.all_spaces()}, LONG)       # named, because what our server knows of them can be a minute old
    rows, store = got.get("rules"), got.get("store")
    if (not isinstance(rows, list) or not isinstance(store, str) or type(got.get("known")) is not int
            or not all(isinstance(x, dict) and all(isinstance(x.get(k), str) for k in ("id", "space", "text")) for x in rows)):
        raise memx.Failed("down")
    if db.kv_get("store", store) != store:
        db.again()           # MemX was emptied or moved, and we said so
    elif not got["known"] and db.listed():
        raise memx.Failed("down")    # it always knows what was deleted, so one that knows nothing has lost it
    db.kv_set("store", store)
    return rows


def _forget(db: Rules, rows: list) -> list:
    """What is left of the rows."""
    gone = db.gone()
    out = db.leaving(gone, rows)
    for i in range(0, len(out), 50):
        memx.call("forget", {"rules": [{"id": mid, "space": space} for mid, space in out[i:i + 50]]}, LONG)
    db.forgotten(gone)
    left = [x for x in rows if (x["id"], x["space"]) not in out]
    return [{**x, "tell": x["id"] in {g.mid for g in gone}} for x in left]


def _both_ways(db: Rules) -> Tuple[int, str]:
    if state.account() != memx.mark():
        db.again()           # MemX keeps the rules of each license apart
        state.set_account(memx.mark())
    # Forget first: else MemX could fold a new rule into the one it replaces, and lose both.
    rows = _forget(db, _list(db))
    db.follow(rows, now=time.time(), tell={x["id"] for x in rows if x["tell"]})
    todo, sent, status = db.unsent(), 0, "ok"
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            got = memx.call("store", {"rules": [{"space": r.space, "text": r.text} for r in batch]}, LONG)
        except memx.Failed as e:
            status = str(e)
            break
        ids = got.get("stored")
        if not isinstance(ids, list) or len(ids) != len(batch) or not all(x is None or isinstance(x, str) and x for x in ids):
            raise memx.Failed("down")
        for r, mid in zip(batch, ids):
            if mid:
                db.sent(r, mid, now=time.time(), settled=got.get("settled") is True)
                sent += 1
            else:
                status = "down"
    if sent:
        db.follow(_list(db), now=time.time(), own=True)
    return sent, status


if __name__ == "__main__":
    try:
        print(run())
    except (sqlite3.Error, Newer) as e:
        sys.exit(type(e).__name__)
