"""What the developer typed, read from Claude Code's log of the conversation.

Every rule has to point at words from here. Anything Claude Code doesn't mark as typed by the person is left out,
and so is what they pasted. The log format isn't documented, so an unknown record is not the developer's.
"""
import json
import os
import re
import unicodedata
from datetime import datetime
from typing import List, NamedTuple, Optional, Tuple

from .redact import redact

TAIL = 4 * 1024 * 1024
LOOK_BACK = 256 * 1024
MAX_MESSAGE = 4000          # longer ones are mostly pasted; a cut one could turn a rule around, so they are left out
CUT = "[…]"                 # stands where a paste or a quoted line was
_OURS = str.maketrans("⟦⟧«»‹›", "[]“”<>")   # we use these around rules
_NOT_TYPED = ("isMeta", "isCompactSummary", "isSidechain", "textNotTyped", "mayNotBeTyped", "hostSaysNotTyped", "argsNotTyped")
_TAG = (r"(?:pasted_content|system-reminder|ide_[a-z_]+|command-[a-z-]+|local-command-[a-z-]+|bash-[a-z-]+|task-notification|"
        r"agent-message|teammate-message|cross-session-message)")


class Said(NamedTuple):
    text: str               # their own words, secrets masked
    at: float
    cwd: str
    before: str = ""        # what Claude wrote right before it
    end: int = 0            # where the log goes on after it


def _blocks(content) -> List[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list) or any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return []
    return [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]


def own(block: str) -> str:
    """Without pastes, quoted lines and what Claude Code put in."""
    if re.match(r"\s*<%s\b" % _TAG, block, re.I) and not re.match(r"\s*<pasted_content\b", block, re.I):
        return ""
    out = block
    while True:
        m = re.search(r"<(%s)\b" % _TAG, out, re.I)
        if not m:
            break
        ends = list(re.finditer(r"</%s\b[^<>]*>" % re.escape(m.group(1)), out[m.end():], re.I))
        out = out[:m.start()] + (CUT + out[m.end() + ends[-1].end():] if ends else "")  # the last end: an earlier one may be pasted
    if re.search(r"</%s\b" % _TAG, out, re.I):
        return ""
    return "\n".join(CUT if x.lstrip().startswith(">") else x for x in out.splitlines())


def _typed(rec: dict) -> str:
    """The developer's own words in this record, or ""."""
    kind, holder = rec.get("type"), rec
    if kind == "attachment" and isinstance(rec.get("attachment"), dict):
        holder = rec["attachment"]
        if holder.get("type") != "queued_command" or holder.get("commandMode") != "prompt":
            return ""
        content = holder.get("prompt")
    elif kind == "user" and isinstance(rec.get("message"), dict) and rec.get("promptSource") in ("typed", "queued"):
        content = rec["message"].get("content")
    else:
        return ""
    origin = holder.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human" or any(r.get(f) for r in (rec, holder) for f in _NOT_TYPED):
        return ""
    text = redact(_clean("\n".join(own(b) for b in _blocks(content))).translate(_OURS)).strip()
    return text if text.replace(CUT, "").strip() else ""


def _clean(text: str) -> str:
    """Half an emoji can't be sent on."""
    return text.encode("utf-8", "replace").decode()


def _at(rec: dict) -> float:
    try:
        return datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _claude(rec: dict) -> str:
    if rec.get("type") != "assistant" or rec.get("isSidechain") or not isinstance(rec.get("message"), dict):
        return ""
    return "\n".join(_blocks(rec["message"].get("content"))).strip()


def _records(path: str, start: int):
    """(record, offset after it). A last line that isn't finished yet is left for the next time."""
    try:
        with open(path, "rb") as f:
            f.seek(start)
            pos = start
            for line in f:
                if not line.endswith(b"\n"):
                    return
                pos += len(line)
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    rec = None
                yield rec if isinstance(rec, dict) else {}, pos
    except OSError:
        return


def messages(path: str, start: int = 0) -> Tuple[List[Said], int]:
    """The developer's messages after byte `start`, and where to go on next time."""
    try:
        if os.path.getsize(path) < start:
            start = 0
    except OSError:
        return [], start
    out, before, end = [], "", start
    if start:                # what Claude wrote last before it, as context for the first message
        for rec, pos in _records(path, max(0, start - LOOK_BACK)):
            if pos > start:
                break
            before = _claude(rec) or before
    for rec, end in _records(path, start):
        before = _claude(rec) or before
        text = _typed(rec)
        if text:
            out.append(Said(text, _at(rec), str(rec.get("cwd") or ""), redact(_clean(before[-2000:])), end))
    return out, end


def answered(path: str, start: int) -> bool:
    """Did Claude reply after byte `start`?"""
    return any(rec.get("type") == "assistant" for rec, _ in _records(path, start))


def _tail(path: str) -> int:
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    if size <= TAIL:
        return 0
    with open(path, "rb") as f:
        f.seek(size - TAIL)
        return size - TAIL + len(f.readline())


def recent(path: str, n: int, *, quick: bool = False) -> List[Said]:
    """The last n. Claude may have worked for hours since the last message, so a short result reads the whole log, unless it has to be quick."""
    got = messages(path, _tail(path))[0]
    return (got if quick or len(got) >= n else messages(path)[0])[-n:]


# ── from a quote to the developer's sentence ─────────────────────────────────

_WORD = re.compile(r"[\w']+")
_NO_SPACES = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff]")
_CLIENT = re.compile(r"(?i:\b(?:clients?|customer'?s?)\b)|\b(?:for|at|with|of|as|from|by) (?-i:[A-Z])")
MAX_EVERYWHERE = 250        # a longer one holds more than a rule about replies


def _words(text: str):
    return [(m.group().lower().strip("'"), m.start(), m.end()) for m in _WORD.finditer(text.replace("’", "'").replace("‘", "'"))
            if m.group().strip("'_")]


def _close(a: str, b: str) -> bool:
    """At most two letters apart: a typo Claude fixed while copying."""
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1] <= 2


def _closed(text: str, start: int, end: int) -> int:
    """The end, moved behind the mark that closes a quotation opened in the rule: try: `<command>`"""
    marks = re.match(r"[^\w\s]{0,3}", text[end:]).group()
    for opens, closes in ('""', "``", "“”", "«»"):
        rule = text[start:end]
        open_still = rule.count(opens) % 2 if opens == closes else rule.count(opens) > rule.count(closes)
        if open_still and closes in marks:
            return end + marks.index(closes) + 1
    return end


def locate(quote: str, text: str) -> Optional[Tuple[int, int]]:
    """Where the quote stands in the text, compared word by word. Marks like ** or – don't matter."""
    q, t = _words(quote), _words(text)
    if not q:
        return None
    if _NO_SPACES.search(quote):
        bare = quote.strip().strip("\"'「」")
        i = text.find(bare)
        return (i, i + len(bare)) if i >= 0 else None
    want, have = [w[0].strip("_") for w in q], [w[0].strip("_") for w in t]
    for typos in range(2 if len(q) >= 6 else 1):
        for i in range(len(t) - len(q) + 1):
            off = 0
            for a, b in zip(want, have[i:i + len(q)]):
                off += a != b and (1 if typos and _close(a, b) else 2)
                if off > typos:
                    break
            else:
                end = t[i + len(q) - 1][2]
                while end < len(text) and unicodedata.category(text[end])[0] == "M":
                    end += 1     # a Hindi vowel sign isn't a letter for Python
                return t[i][1], _closed(text, t[i][1], end)
    return None


class NoRule(Exception):
    """Why a rule can't be stored, for the developer."""


_DONT = re.compile(r"\b(?:don['’]?t|do not|never|avoid|stop)\s+(?:\w+\s+)?\Z", re.I)    # right before a quote that leaves it out

SECRET = "those words hold a password or key"


def enough(text: str) -> bool:
    return len(_words(text)) > 1 or bool(_NO_SPACES.search(text))


def find(quote: str, text: str, *, sure: bool = False) -> Optional[Tuple[int, int]]:
    """Where the quote stands. Raises NoRule if it can't be stored, or with `sure` if it could be one of several places."""
    lines = quote.split("\n")
    if len(lines) > 1 and not locate(quote, text):
        quote = lines[-1]                    # an entry, quoted together with the heading of its list
    spot = first = locate(quote, text)
    if spot and len(text) > MAX_MESSAGE:
        raise NoRule("that message is too long to be kept with the rule. They can type the rule again in a short message")
    while spot and _words(text[text.rfind("\n", 0, spot[0]) + 1:spot[0]] + (text[spot[1]:] + "\n").split("\n", 1)[0]):
        more = locate(quote, text[spot[1]:])     # the same words again: rather where they are all of their line
        spot = (more[0] + spot[1], more[1] + spot[1]) if more else None
    if not spot and first and sure and locate(quote, text[first[1]:]):
        raise NoRule("those words stand there more than once. Quote more of the sentence")
    spot = spot or first
    if spot and "‹redacted:" in text[slice(*spot)]:
        raise NoRule(SECRET)
    no = spot and _DONT.search(text, max(0, spot[0] - 60), spot[0])
    return (no.start(), spot[1]) if no else spot


def may_mean_a_client(rule: str, names) -> bool:
    """A rule for every project is shown to every client, so it must not tell one about another. `names`: the words in the addresses we know."""
    def known(w):            # "acmes" and "AcmePay" hold a name too, and so does "Globex" of globexcorp
        return any(w == n or min(len(w), len(n)) > 3 and (w.startswith(n) or n.startswith(w)) for n in names)
    return len(rule) > MAX_EVERYWHERE or bool(_CLIENT.search(rule)) or any(known(w) for w in re.findall(r"[^\W_]+", rule.lower()))
