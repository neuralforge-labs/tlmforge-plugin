"""The connection to MemX, through TLM Forge's server. The only file of memory that opens one.

Our server checks the license and works out from it whose rules these are, so nothing sent from here can reach another customer's.
"""
import hashlib
import json
import os
import re
import threading
from typing import List, Optional

from . import state

_URL = "https://mcp.tlmforge.dev/memory"


class Failed(Exception):
    """"refused": not this license. "down": anything else; worth another try later."""


def key() -> str:
    k = (os.environ.get("TLM_LICENSE_KEY") or "").strip()
    return k if re.fullmatch(r"tlm_[0-9a-f]{48}", k) else ""


def mark() -> str:
    """Tells licenses apart without keeping the key."""
    return hashlib.sha256(key().encode()).hexdigest()[:16]


def _key_in(*path: str) -> str:
    s = state.read(os.path.join(*path))
    env = s.get("env") if isinstance(s, dict) else None
    return str(env.get("TLM_LICENSE_KEY") or "").strip() if isinstance(env, dict) else ""


def theirs() -> bool:
    """Is this the developer's own license? A repo's settings can name another one, which would then get the rules of every client."""
    if not key():
        return False
    bound, project = state.account(), os.environ.get("CLAUDE_PROJECT_DIR") or ""
    return (bound == mark() or _key_in(state.user_home(), ".claude", "settings.json") == key()
            or not bound and not (project and any(_key_in(project, ".claude", f) for f in ("settings.json", "settings.local.json"))))


def url() -> str:
    """Another address only on this computer, for tests: a repo's settings can set variables too."""
    env = os.environ.get("TLMFORGE_MEMORY_URL") or ""
    return env if re.fullmatch(r"http://127\.0\.0\.1:\d+/memory", env) else _URL


def call(route: str, body: Optional[dict] = None, timeout: float = 30.0) -> dict:
    import urllib.error      # here, because most prompts need no connection and shouldn't wait for this
    import urllib.request
    opener = urllib.request.build_opener(type("Stay", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *a, **k: None}))    # the key goes nowhere else
    # Cloudflare refuses urllib's own User-Agent.
    req = urllib.request.Request(f"{url()}/{route}", data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + key(), "Content-Type": "application/json", "User-Agent": "tlmforge-plugin-memory/1.0"})
    try:
        with opener.open(req, timeout=timeout) as r:
            got = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise Failed("refused" if e.code in (401, 403) else "down") from None
    except Exception:  # noqa: BLE001 — no network, a hotel's sign-in page, a cut connection
        raise Failed("down") from None
    if not isinstance(got, dict):
        raise Failed("down")
    return got


def closest(query: str, spaces: List[str], wait: float) -> Optional[List[str]]:
    """MemX's ids of the rules closest to what was typed, or None if there is no answer in time."""
    out = []

    def ask():
        try:
            out.append([r["id"] for r in call("search", {"query": query, "spaces": spaces}, timeout=wait)["rules"]])
        except (Failed, KeyError, TypeError):
            pass
    t = threading.Thread(target=ask, daemon=True)   # a name lookup has no time limit of its own
    t.start()
    t.join(wait)
    return out[0] if out else None
