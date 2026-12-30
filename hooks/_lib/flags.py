"""
Client-side flag reading.

Hooks read a CACHE, never the network. A per-commit HTTP call would put a round-trip in front
of every `git commit`, and a hook that hangs is strictly worse than a hook that is wrong. The
cache is written once per session by `fetch_flags.py`.

THE LOAD-BEARING RULE: every degraded path resolves to the built-in default, and every
enforcement default is False. A missing cache, an expired one, a cache belonging to a different
licence, a corrupt file, or a schema this client is too old to read must all fail toward "do
not enforce" — never toward blocking a user whose network happens to be down.

WHY A CACHE AND NOT A LOCAL CONFIG FILE: the point of the feature is that behaviour changes
without a plugin release. A file the user edits would be a local config; a file the server
fills is a remote control with a local fallback. The env override below is the deliberate
exception — a break-glass lever for one machine.

BOUNDARY (from the design council, worth keeping in front of whoever adds the next flag):
a flag may only make behaviour STRICTER than the built-in default. No remote off-switch on a
safety gate, no entitlement decisions, no newly-enabled telemetry. If a flag being absent would
make the product less safe, it does not belong here.
"""
import hashlib
import json
import os
import time

# Mirror of the server's FLAG_DEFAULTS (mcp-worker/src/flags.mjs). Duplicated deliberately:
# the client must have an answer when it has never successfully reached the server at all.
BUILT_IN_DEFAULTS = {
    # Verifies, at commit time, that the design gate left the artifacts it should have.
    "design_gate_enforce": False,
    # Enforces stage ORDER during the run: the diagrams must be shown, and answered, before the
    # next stage may start. This is the one that catches "it moved on without finishing" —
    # commit-time checks cannot, because by then the gate is hundreds of turns in the past.
    "stage_order_enforce": False,
    # Holds merges and pushes to the default branch for the user's OK, in repos where nobody has
    # chosen a release setting yet. A repo that has chosen one is enforced without this flag.
    "release_gate_enforce": False,
}

# Bump only when this client learns to read a NEW response shape. A cache whose schema is
# greater than this was written by a newer client or server; it is refused rather than guessed.
CLIENT_SCHEMA = 1

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def cache_dir() -> str:
    return os.environ.get("TLMFORGE_MARKER_DIR") or os.path.expanduser("~/.cache/tlmforge")


def cache_path() -> str:
    return os.path.join(cache_dir(), "flags.json")


def key_fingerprint(key) -> str:
    """
    Short, stable fingerprint of a licence key.

    Stored beside the cached flags so a machine that switches licences does not silently
    inherit the previous licence's behaviour. Not a security primitive — the cache is local and
    already trusted; this only detects a change of identity.
    """
    if not isinstance(key, str) or not key.strip():
        return ""
    return hashlib.sha256(key.strip().encode("utf-8")).hexdigest()[:16]


def _env_override(name):
    """`TLMFORGE_FLAG_<NAME>` — break glass on one machine, no server round trip."""
    raw = os.environ.get("TLMFORGE_FLAG_" + name.upper())
    if raw is None:
        return None
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return raw


def _read_cache():
    """Return the cached flags dict, or None if it is unusable for ANY reason."""
    try:
        with open(cache_path(), encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return None

    if not isinstance(doc, dict):
        return None

    schema = doc.get("schema")
    if not isinstance(schema, int) or schema > CLIENT_SCHEMA:
        return None

    flags = doc.get("flags")
    if not isinstance(flags, dict):
        return None

    fetched_at = doc.get("fetched_at")
    if not isinstance(fetched_at, (int, float)):
        return None

    ttl = doc.get("ttl_seconds")
    if not isinstance(ttl, (int, float)) or ttl <= 0:
        return None

    # Expired. A cached "on" must not keep enforcing indefinitely on a machine that stopped
    # being able to reach the server — the operator's ability to turn something OFF has to
    # survive the client losing contact.
    if time.time() - fetched_at > ttl:
        return None

    # A different licence's answers are not this licence's answers.
    if doc.get("key_fp") != key_fingerprint(os.environ.get("TLM_LICENSE_KEY")):
        return None

    return flags


def flag(name, default=None):
    """
    Resolve one flag. Never raises.

    Order: env override → fresh cache → built-in default → caller's default.
    """
    try:
        override = _env_override(name)
        if override is not None:
            return override

        flags = _read_cache()
        if flags is not None and name in flags:
            return flags[name]
    except Exception:
        pass  # the flag layer must never take a hook down

    if name in BUILT_IN_DEFAULTS:
        return BUILT_IN_DEFAULTS[name]
    return default
