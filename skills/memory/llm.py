"""One headless call to the developer's own Claude Code, answered in JSON.

Any failure gives None: the caller reads the same text again later.
"""
import json
import os
import re
import shutil
import subprocess
from typing import NamedTuple, Optional

_DEFAULT_TIMEOUT = 60.0
TIMEOUT_USD = 0.05           # what a call that never reported its cost counts for


class UsageLimitHit(Exception):
    """Claude says the subscription's usage/rate limit is exhausted — stop, do not retry."""


class LlmResult(NamedTuple):
    data: Optional[object]
    cost_usd: float
    limit_hit: bool
    answered: bool = False


_LIMIT_TEXT = re.compile(r"hit your (?:\w+ )?limit|usage limit|rate[ _]limit|limit reached", re.IGNORECASE)


def run(argv, input_text, timeout, **kw):
    proc = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=timeout, **kw)
    return proc.returncode, proc.stdout, proc.stderr


def _extract_json(text: str):
    """Pull a JSON object/array out of model output (tolerate code fences/prose)."""
    if not text:
        return None
    s = text.strip()
    try:
        return json.loads(s)
    except (ValueError, RecursionError):
        pass
    # strip ```json ... ``` fences
    fence = re.search(r"```(?:json)?\s*(.+?)```", s, re.DOTALL)
    if fence:
        s = fence.group(1).strip()
    # direct parse
    try:
        return json.loads(s)
    except (ValueError, TypeError, RecursionError):
        pass
    # fall back: the {...} or [...] span that opens first
    for open_c, close_c in sorted((("{", "}"), ("[", "]")), key=lambda c: s.find(c[0])):
        i, j = s.find(open_c), s.rfind(close_c)
        if 0 <= i < j:
            try:
                return json.loads(s[i:j + 1])
            except (ValueError, TypeError, RecursionError):
                continue
    return None


def _limit_hit(envelope, stdout: str, stderr: str) -> bool:
    """Only an ERROR response counts — a successful answer may legitimately mention limits."""
    if isinstance(envelope, dict):
        if envelope.get("api_error_status") == 429:
            return True
        return bool(envelope.get("is_error")) and bool(_LIMIT_TEXT.search(str(envelope.get("result") or "")))
    return bool(_LIMIT_TEXT.search(f"{stderr or ''}\n{stdout or ''}"))


def complete_ex(prompt: str, *, model=None, transport=None, timeout=_DEFAULT_TIMEOUT) -> LlmResult:
    """The parsed answer, what the call cost, and whether the usage limit was hit."""
    transport = transport or run
    argv = [shutil.which("claude") or os.environ.get("CLAUDE_CODE_EXECPATH") or "claude", "-p", "--output-format", "json"]
    if model:                # without it: the model the developer uses
        argv += ["--model", model]
    try:
        returncode, stdout, stderr = transport(argv, prompt, timeout)
    except subprocess.TimeoutExpired:
        return LlmResult(None, TIMEOUT_USD, False)
    except Exception:  # noqa: BLE001 — missing binary, etc.
        return LlmResult(None, 0.0, False)
    # claude -p --output-format json wraps the answer: {"type":"result","result":"..."}.
    # Parse the envelope STRICTLY first (it's always clean JSON) so a code fence
    # inside the inner result can't confuse envelope detection. Then fence-strip
    # only the inner result text.
    try:
        envelope = json.loads(stdout.strip())
    except (ValueError, TypeError, AttributeError, RecursionError):
        envelope = None
    cost = 0.0
    if isinstance(envelope, dict):
        try:
            cost = float(envelope.get("total_cost_usd") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
    if _limit_hit(envelope, stdout, stderr):
        return LlmResult(None, cost, True)
    if returncode != 0:
        return LlmResult(None, cost, False)
    if isinstance(envelope, dict) and "result" in envelope:
        if envelope.get("is_error"):
            return LlmResult(None, cost, False)
        result_text = envelope.get("result") or ""
    elif isinstance(envelope, (dict, list)):
        return LlmResult(envelope, cost, False)  # already the model's JSON (no envelope wrapper)
    else:
        result_text = stdout
    return LlmResult(_extract_json(result_text), cost, False, answered=True)
