#!/usr/bin/env python3
"""
SessionStart — refresh the server-driven flag cache.

The plugin is a thin client for methodology; this makes it a thin client for BEHAVIOUR too.
Whether a hook blocks, which mode it runs in, how many council rounds run — all of it becomes
a server decision, so one repo and one install command can serve everyone while behaviour
differs by licence. Without this, changing any of it means cutting a release and waiting for
users to update (hook 2 going advisory was release 0.5.10; the Opus switch was 0.5.16).

TWO PROPERTIES MATTER MORE THAN THE FETCH:

1. It must not tax session start. The answer is not to fetch: the cached document carries a
   server-sent TTL, so every session inside that window skips the network entirely. Only the
   first session in a TTL window pays anything, and that is bounded by a short timeout.

2. A failed refresh must never destroy a good cache. Network down, non-200, garbage body — each
   leaves the previous answers untouched. Clobbering on failure would turn a transient outage
   into "everyone silently reverts to defaults", which is precisely the control this feature
   exists to provide.

Exit code is ALWAYS 0. A session must never fail because of configuration.
"""
import json
import os
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '_lib'))

from env import is_hooks_disabled
from flags import cache_dir, cache_path, key_fingerprint, CLIENT_SCHEMA
from safe import fail_open

FLAGS_URL = os.environ.get("TLMFORGE_FLAGS_URL") or "https://mcp.tlmforge.dev/flags"

# Short by design: this runs at session start. If the brain is slow, the cost of giving up is
# one stale flag document; the cost of waiting is a visibly sluggish session.
TIMEOUT_S = 3


# Cloudflare's bot protection 403s urllib's DEFAULT User-Agent ("Python-urllib/3.x") on this
# zone — verified live against mcp.tlmforge.dev before the endpoint even existed. Without an
# explicit UA every refresh fails silently and the client sits on built-in defaults forever,
# with no error anywhere. This one line is the difference between the feature working and
# appearing to work.
USER_AGENT = "tlmforge-plugin-hook/1.0"


def http_get(url, key, timeout=TIMEOUT_S):
    """Isolated so tests replace exactly this and never touch the network."""
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + key,
        "X-TLM-License-Key": key,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if getattr(resp, "status", 200) != 200:
            return None
        return resp.read().decode("utf-8", errors="replace")


def _cache_is_fresh(key):
    """True when the existing cache is valid, unexpired, and belongs to THIS licence."""
    try:
        with open(cache_path(), encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    if doc.get("key_fp") != key_fingerprint(key):
        return False  # licence changed — refresh regardless of age
    fetched_at, ttl = doc.get("fetched_at"), doc.get("ttl_seconds")
    if not isinstance(fetched_at, (int, float)) or not isinstance(ttl, (int, float)):
        return False
    return (time.time() - fetched_at) <= ttl


def _write_atomically(doc):
    """
    Temp file + rename, so a hook reading concurrently never sees a half-written document.

    The reader already treats an unparseable cache as absent, so a torn write would only ever
    cost a fallback to defaults — but at session start that fallback could silently disable
    enforcement for the whole session, which is exactly the drift this feature removes.
    """
    d = cache_dir()
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".flags.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        os.replace(tmp, cache_path())
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def refresh(hooks_off_too=False):
    """Refresh the cache if needed. Never raises, never clobbers a good cache on failure.

    `hooks_off_too`: for memory, which TLMFORGE_HOOKS=0 leaves on.
    """
    try:
        if is_hooks_disabled() and not hooks_off_too:
            return

        key = (os.environ.get("TLM_LICENSE_KEY") or "").strip()
        if not key:
            return  # no licence: nothing to resolve, and nothing to write

        if _cache_is_fresh(key):
            return  # the common case — no network at all

        body = http_get(FLAGS_URL, key)
        if not isinstance(body, str):
            return

        payload = json.loads(body)
        if not isinstance(payload, dict):
            return

        schema = payload.get("schema")
        if not isinstance(schema, int) or schema > CLIENT_SCHEMA:
            return  # a shape this client cannot read — keep what we have

        flags = payload.get("flags")
        if not isinstance(flags, dict):
            return

        ttl = payload.get("ttl_seconds")
        if not isinstance(ttl, (int, float)) or ttl <= 0:
            return

        _write_atomically({
            "schema": schema,
            "flags": flags,
            "ttl_seconds": ttl,
            "fetched_at": time.time(),
            "key_fp": key_fingerprint(key),
        })
    except Exception:
        # Every failure path keeps the previous cache. Silence is correct here: a noisy
        # SessionStart hook would print on every session for a purely internal concern.
        return


@fail_open
def main():
    refresh()
    sys.exit(0)


if __name__ == "__main__":
    main()
