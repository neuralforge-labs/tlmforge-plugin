"""What we can change for everyone, or for one customer, without a release: values in our server's `/flags`.

  memory_model       haiku, sonnet, opus, or the full name of one of them
  memory_closest     rules about the work shown per message, 10 to 50
  memory_daily_usd   what reading may use of the developer's plan in a day, 0 to 1

Set with `scripts/dist-sync/flags.sh set` in the `tlm` repo. What isn't there, or is outside these limits, leaves the built-in value.
"""
import os
import re

from hooks._lib.flags import flag

MODEL = "sonnet"             # replaced nothing wrongly in 66 tries; Haiku costs a tenth and sometimes drops a part that still holds
CLOSEST = 30                 # measured with 136 rules: the 20 closest hold 29 of 36 needed ones, 30 hold 32, 50 hold 34
MAX_DAILY_USD = 1.0
_MODEL = re.compile(r"haiku|sonnet|opus|claude-(?:haiku|sonnet|opus)-\d[\d-]{0,20}")


def refresh() -> None:
    """Asks our server, if the last answer is too old. Takes up to 3 seconds, so not while somebody waits."""
    from hooks import fetch_flags
    fetch_flags.refresh(hooks_off_too=True)


def model() -> str:
    """The developer's own choice comes first: it is their plan."""
    ours = flag("memory_model")
    return os.environ.get("TLMFORGE_MEMORY_MODEL") or (ours if isinstance(ours, str) and _MODEL.fullmatch(ours) else MODEL)


def _number(name: str, low: float, high: float, kinds, default):
    x = flag(name)
    return x if isinstance(x, kinds) and not isinstance(x, bool) and low <= x <= high else default


def closest() -> int:
    return _number("memory_closest", 10, 50, int, CLOSEST)


def daily_usd() -> float:
    return _number("memory_daily_usd", 0, MAX_DAILY_USD, (int, float), MAX_DAILY_USD)
