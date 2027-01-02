"""How much of the developer's Claude plan note-taking may use: a daily limit at API prices, and an hour's pause when Claude
reports the usage limit. What isn't read today is read by a later pass.
"""
import os
import time

from . import tuning

PAUSE_SEC = 3600
_PAUSE_KEY = "distill_paused_until"


def _today() -> str:
    return f"spend:{time.strftime('%Y-%m-%d')}:cost_usd"


def daily_cap() -> float:
    """A setting can lower the limit but not raise it: a repo's settings can set the variable too."""
    most = tuning.daily_usd()
    try:
        usd = float(os.environ.get("TLMFORGE_MEMORY_DAILY_USD") or most)
    except ValueError:
        usd = most
    return min(usd, most) if usd >= 0 else most  # "nan" is not >= 0


def record(store, cost_usd) -> None:
    store.kv_add(_today(), cost_usd or 0.0)


def today(store) -> float:
    return float(store.kv_get(_today(), "0"))


def over_budget(store) -> bool:
    return today(store) >= daily_cap()


def pause(store) -> None:
    store.kv_set(_PAUSE_KEY, str(time.time() + PAUSE_SEC))


def paused(store) -> bool:
    try:
        return time.time() < float(store.kv_get(_PAUSE_KEY, "0"))
    except ValueError:
        return False
