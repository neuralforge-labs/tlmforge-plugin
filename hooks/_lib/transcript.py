import json
import re
from typing import Optional

from skills import is_recipe_skill


def load_transcript_entries(path: str) -> list:
    """Load all parseable JSONL entries from the transcript file."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return []

    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # skip truncated or malformed lines
    return entries


def find_last_user_index(entries: list) -> Optional[int]:
    """Return the index of the last user-type entry, or None."""
    for i in range(len(entries) - 1, -1, -1):
        if entries[i].get("type") == "user":
            return i
    return None


def skill_invoked_since(entries: list, since: int) -> bool:
    """Return True if a feature-development recipe Skill call appears at or after `since`.

    Accepted names come from `skills.is_recipe_skill` — this function hard-coded a single
    spelling and stopped matching when the install namespace changed, which made the advisory
    reminder fire on every turn even after the skill had run.
    """
    for entry in entries[since:]:
        if entry.get("type") != "assistant":
            continue
        content = entry.get("message", {}).get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use":
                continue
            if block.get("name") != "Skill":
                continue
            inp = block.get("input", {})
            if isinstance(inp, dict) and is_recipe_skill(inp.get("skill")):
                return True
    return False


# Tools whose result IS the user answering, rather than a program finishing.
_ASKING_TOOLS = ("AskUserQuestion", "ExitPlanMode")

# Machine text that older entries carry with no `origin`, so the text is the only tell.
_MACHINE_PREFIXES = ("<task-notification", "<agent-message", "<teammate-message", "<cross-session-message",
                     "<local-command-", "<bash-", "[SYSTEM NOTIFICATION", "[Request interrupted")


def human_replies(entries: list, about=None) -> list:
    """`(index, text)` for everything the user actually said or answered.

    `type: "user"` alone is not that. Tool results, background-task notices, command output,
    messages from other agents and compaction summaries are all stored under it, and a message
    typed while the agent is working is stored as an `attachment` instead. A reply that is only
    a picture has empty text. When a dialog asked several things, `about` (a compiled regex) picks
    the answers to the questions it matches, if it matches any.
    """
    asked = set()
    out = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            continue
        if e.get("type") == "attachment":
            a = e.get("attachment")
            if isinstance(a, dict) and a.get("type") == "queued_command" and _from_human(e) and _from_human(a):
                text = _typed(a.get("prompt"))
                if text is not None:
                    out.append((i, text))
            continue

        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if e.get("type") == "assistant":
            asked.update(str(b.get("id")) for b in blocks
                         if b.get("type") == "tool_use" and b.get("name") in _ASKING_TOOLS)
        elif e.get("type") == "user" and _from_human(e):
            answer = next((b for b in blocks if b.get("type") == "tool_result"
                           and str(b.get("tool_use_id")) in asked and not b.get("is_error")), None)
            text = _typed(content) if answer is None else _dialog_answer(e.get("toolUseResult"), answer, about)
            if text is not None:
                out.append((i, text))
    return out


def _typed(content) -> "str | None":
    """What a person typed, or None when nobody typed anything."""
    if isinstance(content, list):
        blocks = [b for b in content if isinstance(b, dict)]
        text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
        if not text.strip():
            return "" if any(b.get("type") == "image" for b in blocks) else None
    else:
        text = content if isinstance(content, str) else ""
    text = text.strip()
    if text.startswith("<command-"):       # a slash command: only what was typed after it
        found = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        text = found.group(1).strip() if found else ""
    return text if text and not text.startswith(_MACHINE_PREFIXES) else None


def _dialog_answer(result, block, about) -> str:
    """The answers picked in a question dialog, without the questions."""
    given = result.get("answers") if isinstance(result, dict) else None
    if isinstance(given, dict):
        pairs = [(str(q), str(a)) for q, a in given.items()]
    else:
        text = block.get("content")
        if isinstance(text, list):
            text = "\n".join(str(b.get("text") or "") for b in text if isinstance(b, dict))
        text = str(text or "")
        pairs = re.findall(r'"([^"]*)"="([^"]*)"', text) or [("", text)]
    wanted = [p for p in pairs if about and about.search(p[0])] or pairs
    return "\n".join(a for _, a in wanted)


def _from_human(d: dict) -> bool:
    if d.get("isMeta") or d.get("isCompactSummary") or d.get("isSidechain"):
        return False
    if d.get("commandMode") not in (None, "prompt"):
        return False
    origin = d.get("origin")
    return not isinstance(origin, dict) or origin.get("kind") in (None, "human")
