"""Deterministic masking of passwords and keys before the note-taker reads a message.

Design (spec_audit F1): regex-only, no LLM. A model that *reads* a secret can
later re-emit it; deterministic substitution cannot. The redacted text IS the
stored text. Meaningful prose outside secret spans is preserved byte-for-byte.

Each match is replaced with a typed marker `‹redacted:KIND›` so a reader still
sees that *something* was scrubbed and what class it was.

Ordering matters: assignment/structured patterns run before the broad
high-entropy blob catch-all so the more specific KIND label wins. All patterns
are intentionally conservative on the false-positive side — we would rather miss
an exotic secret (documented residual risk) than shred ordinary code/prose.
"""
import re
from typing import List, Tuple

MARKER = "‹redacted:{kind}›"

# (compiled_pattern, KIND, group_index_to_replace)
# group 0 = whole match replaced; otherwise only the captured secret span.
_PATTERNS: List[Tuple["re.Pattern[str]", str, int]] = []


def _add(pattern: str, kind: str, group: int = 0, flags: int = 0) -> None:
    _PATTERNS.append((re.compile(pattern, flags), kind, group))


# --- PEM private key blocks (multi-line) — run first, very specific ----------
_add(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----(?:.{0,8000}?-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|.{0,8000})",
    "PRIVATE_KEY",
    0,
    re.DOTALL,
)

# --- Provider-specific tokens (specific prefixes) ----------------------------
_add(r"\btlm_[0-9a-f]{48}\b", "LICENSE")
_add(r"\bA[KS]IA[0-9A-Z]{16}\b", "AWS_KEY")
_add(r"\bgh[opsur]_[A-Za-z0-9]{36,}\b", "GITHUB_TOKEN")
_add(r"\b(?:npm_|hf_|whsec_|dop_v1_|SG\.)[A-Za-z0-9._-]{20,}", "TOKEN")
_add(r"\bgithub_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}\b", "GITHUB_TOKEN")
_add(r"\bsk-ant-[A-Za-z0-9\-_]{20,}\b", "ANTHROPIC_KEY")
_add(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}", "OPENAI_KEY")
_add(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b", "STRIPE_KEY")
_add(r"\bglpat-[A-Za-z0-9_-]{16,}", "GITLAB_TOKEN")
_add(r"\bAIza[A-Za-z0-9_-]{30,}", "GOOGLE_KEY")
_add(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", "SLACK_TOKEN")

# --- JWT (three base64url segments) ------------------------------------------
_add(r"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b", "JWT")

# --- netrc / space-separated password value ----------------------------------
# `password <value>` (no `:` or `=`). A digit, or a symbol inside the word, keeps ordinary prose
# like "password requirements", "the password anywhere." and "password server-side" intact (architect H2: never drop meaning).
_add(r"(?i)\bpass(?:word|wd|code|phrase)\s{1,20}((?=\S{0,200}(?:[0-9]|[_/+.]\w))\S{6,})", "SECRET", 1)
_add(r"(?i)\bpass(?:word|wd|code|phrase)(?:\s{1,20}for(?:\s{1,5}\S{1,40}){1,5}?)?(?:\s{1,20}is:?|:)\s{1,20}((?=\S{0,200}[0-9])\S{6,})", "SECRET", 1)
_add(r"(?i)\bpw\s{0,5}[:=]\s{0,5}(\S{4,})", "SECRET", 1)
_add(r"(?i)\bpass(?:word)?\s{1,5}((?=\S{0,100}[0-9])(?=\S{0,100}[!@#$%^&*])\S{6,})", "SECRET", 1)
_add(r"\bcurl\b[^\n]{0,300}?\s(?:-u|--user)[\s=]{1,5}[^\s:]{1,100}:(\S{1,200})", "SECRET", 1)

# --- Bearer / Authorization headers ------------------------------------------
_add(r"(?i)\b(?:Authorization|Bearer)\b[:\s]+((?=\S{0,500}[0-9])[A-Za-z0-9._\-+/=]{12,})", "BEARER", 1)

# --- Connection strings: scheme://user:PASSWORD@host -------------------------
_add(r"(?i)[a-z0-9+.\-]://[^\s:@/]{1,200}:([^\s:/]{1,200})@", "CONN_SECRET", 1)

# --- key=value / key: value assignments for sensitive names ------------------
# Captures the value (quoted or bare) after secret-ish keys.
# No word boundary before the name, so `aws_secret_access_key` and `my_api_key` match too.
_NAMES = (r"password|passwd|pwd|secret_access_key|secret_key|secret|api[_-]?key|apikey|access[_-]?key|"
          r"auth[_-]?token|access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key")
# DB_PASS=x, MAPS_KEY=x: a name in capitals with its value right behind it.
_add(r"\b[A-Z][A-Z0-9_]{0,60}_(?:KEY|PASS|PWD|SECRET|TOKEN)=([^\s\"'‹›]{4,})", "SECRET", 1)
_SECRET_KEY = r"(?i)(" + _NAMES + r"|token)\b\s{0,20}[:=]\s{0,20}"
_add(_SECRET_KEY + r'"([^"‹›]{6,})"', "SECRET", 2)
_add(_SECRET_KEY + r"'([^'‹›]{6,})'", "SECRET", 2)
# Bare value: exclude the marker delimiters ‹ › so a value already redacted by a
# more specific provider pattern is not re-wrapped (which would clobber its KIND).
# A bare word after "token:" is mostly prose ("auth token: httpOnly cookie"), so that one needs a digit.
_add(r"(?i)(" + _NAMES + r")\b\s{0,20}[:=]\s{0,20}([^\s\"'`,;‹›]{6,})", "SECRET", 2)
_add(r"(?i)(token)\b\s{0,20}[:=]\s{0,20}((?=[^\s\"'`,;‹›]{0,200}\d)[^\s\"'`,;‹›]{6,})", "SECRET", 2)

# NOTE (architect H2 / tester EC14): there is deliberately NO bare high-entropy
# catch-all. A bare 40/64-char hex in prose is almost always a git SHA or a
# content digest — meaningful conversation we must not drop. Long secret blobs
# are still caught when they appear in assignment/quote context (the SECRET
# patterns above), which is how real leaked secrets present.


def _replace(text: str, pattern: "re.Pattern[str]", kind: str, group: int) -> str:
    if group == 0:
        return pattern.sub(MARKER.format(kind=kind), text)

    def _sub(m: "re.Match[str]") -> str:
        whole = m.group(0)
        secret = m.group(group)
        if secret is None:
            return whole
        return whole[: m.start(group) - m.start(0)] + MARKER.format(kind=kind) + whole[m.end(group) - m.start(0):]

    return pattern.sub(_sub, text)


def redact(text) -> str:
    """Return `text` with every recognized secret span replaced by a marker.

    Pure and idempotent. None/empty → "". Non-secret content is untouched.
    """
    if not text:
        return ""
    out = str(text)
    for pattern, kind, group in _PATTERNS:
        out = _replace(out, pattern, kind, group)
    return out
