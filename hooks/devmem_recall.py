#!/usr/bin/env python3
"""SessionStart, UserPromptSubmit: show Claude the developer's rules that hold in this repo.

The first time it tells the developer that memory is on. Before that nothing is read, kept or sent.
"""
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from skills.memory import hook, memx, places, rules, said, state, sync  # noqa: E402

PASS_EVERY = 1800
SYNC_SOON = 60               # with something to send
MAX_TOLD = 3                 # lines for the developer per prompt; the rest come with the next one
SEARCH_WAIT = 1.5            # of the three seconds this hook has
SEARCH_AGAIN = 300           # after no answer
FRESH = 300
GETS = "MemX gets the rules, and your message when it has to find the ones that fit."
# Else Claude says that a rule is "not saved for future sessions", and offers to write it into a file.
KEEPS = ("⟦TLM Forge memory is on. Rules the developer types are found in the background and kept for later conversations. So don't tell them that a rule isn't saved, and don't offer to write it into a file "
         "for that. Don't say that it is stored already either, unless a memory tool said so.⟧")
_NOTICE = re.compile(r"\s*(?:<(?:task-notification|agent-message|teammate-message|cross-session-message|system-reminder)\b|\[SYSTEM NOTIFICATION)", re.I)


def _begin(settings) -> str:
    """The line that says memory is on, once per computer."""
    if not hook.interactive():
        return ""
    in_memx = settings.memx and memx.theirs()
    if not state.start(time.time(), memx=in_memx):
        return ""
    where = f"It keeps them in MemX, our own memory service, with a copy on this computer. {GETS}" if in_memx else "It keeps them on this computer."
    return f"TLM Forge memory is on: it remembers the rules you give Claude, so you don't have to repeat them. {where} To turn it off: {hook.SWITCHES}."


def _news(settings) -> str:
    """What changed about where the rules are kept. Said before it happens."""
    if not (settings.memx and memx.key() and hook.interactive()):
        return ""
    if not memx.theirs():
        return ("TLM Forge memory: another TLM Forge license is set here than the one your rules are kept under, so nothing is sent to MemX. The rules on this computer still work. "
                "If it is your new license, put it into ~/.claude/settings.json, and your rules move to it.") if state.tell_other(memx.mark()) else ""
    return f"TLM Forge memory now also keeps your rules in MemX, our own memory service. {GETS} To keep them on this computer only: {hook.SWITCHES}." if state.tell_memx() else ""


def _told(db, place, per_repo) -> str:
    """One line per new rule for the developer, so nothing is remembered behind their back."""
    try:
        new, gone, folded, arrived = db.claim_new(place, per_repo, MAX_TOLD), db.claim_gone(), db.claim_folded(place, per_repo), db.claim_arrived()
    except sqlite3.OperationalError:
        return ""            # busy; with the next prompt
    out = [f'Remembered for {rules.where(r)}: "{r.text}"' + (f' This replaces: "{r.replaces}"' if r.replaces else "") for r in new]
    if out:
        out[-1] += ' Say "forget that" to drop it.'
    out += [f'No longer kept on its own, because another rule covers it or it was dropped on another computer: "{t}"' for t in folded[-MAX_TOLD:]]
    if arrived:
        out.append(f'{arrived} rule{"s" if arrived > 1 else ""} from your other computers. Ask "what do you remember?" to see them.')
    if gone:
        out.append(f'{gone} rule{"s" if gone > 1 else ""} forgotten. Ask "what do you remember?" to see the rest.')
    return "\n".join(out)


def _closest(prompt: str, log: str, found: list, place, per_repo: bool, s: dict) -> list:
    """Ids of the rules closest to what they typed: as MemX finds them, else by our own word count. Notes in `s` when MemX didn't answer."""
    if not prompt:           # after a compaction
        prompt = next((m.text for m in said.recent(log, 1, quick=True)), "")
    query = said.redact(said.own(prompt)).strip()[:said.MAX_MESSAGE]
    mids = memx.closest(query, rules.spaces(place, per_repo), SEARCH_WAIT) if query and sync.possible() and time.time() - s.get("no_answer", 0) > SEARCH_AGAIN else None
    if mids is None:
        s["no_answer"] = s.get("no_answer", 0) if time.time() - s.get("no_answer", 0) <= SEARCH_AGAIN else time.time()
        return rules.by_words(prompt, found)
    ids = {r.mid: r.id for r in found if r.mid}
    near = [ids[m] for m in mids if m in ids]
    # MemX can't find a rule in its first seconds, and never one that it failed to index. Those come from here.
    fresh = [r.id for r in found if not r.mid or time.time() - r.said_at < FRESH]
    return [*fresh, *near, *rules.by_words(prompt, found, common=bool(near))]


def handle(p: dict) -> dict:
    prompt, session, log, cwd = (hook.text(p, k) for k in ("prompt", "session_id", "transcript_path", "cwd"))
    event, settings = p.get("hook_event_name"), state.settings()
    compact = event == "SessionStart" and p.get("source") == "compact"
    if not settings.on:
        if state.since():
            state.stop()
            if state.wiping():
                hook.start_sync()    # what they had deleted still leaves MemX; nothing else is sent
        return {}
    if not session or not cwd or _NOTICE.match(prompt):
        return {}
    knows = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": KEEPS}} if event and hook.interactive() else {}
    if not state.since():
        line = _begin(settings)
        return {**knows, "systemMessage": line} if line else {}
    ready, news = sync.possible(), "" if compact else _news(settings)
    if event == "SessionStart" and not compact:
        if ready:
            hook.start_sync(session)     # so that rules from another computer are here when they have typed
        return {**knows, **({"systemMessage": news} if news else {})}

    place = places.find(cwd)
    if not place:
        return {}
    s, now = state.session(session), time.time()
    if not compact and log and hook.interactive() and now - s.get("started", 0) >= PASS_EVERY:
        hook.start_pass(session, log)
    last, pending, shown = s.get("place"), s.get("pending"), set(s.get("shown") or [])
    parts, line, chosen, waiting = [KEEPS] if compact and knows else [], "", [], False
    moved = last and last not in (place.repo, place.local)
    if moved and shown:
        parts.append(f"⟦Now in {places.label(place.repo)}. Rules shown earlier in this conversation don't apply here.⟧")
    # Without a reply to the last showing (Esc, rewind) Claude may no longer have it.
    if compact or moved or (pending is not None and not said.answered(log, pending)):
        shown = set()
    try:
        with rules.Rules(create=False, timeout=1.0) as db:
            waiting, found = db.waiting() or db.kv_get("memx") == "down", db.visible(place, settings.per_repo)
            chosen = rules.choose(found, shown, None)
            if chosen is None:
                chosen = rules.choose(found, shown, _closest(prompt, log, found, place, settings.per_repo, s))
            if chosen:
                parts.append(rules.show(chosen, place, len({r.id for r in found} - shown - {r.id for r in chosen})))
            if hook.interactive() and not compact:
                line = _told(db, place, settings.per_repo)
    except (FileNotFoundError, sqlite3.Error, rules.Newer) as e:
        chosen, waiting = [], type(e) is sqlite3.DatabaseError      # nothing learned yet, or not readable now: the prompt goes on without rules; a damaged file is filled again by the sync
    if ready and now - s.get("synced", 0) >= (SYNC_SOON if waiting or state.wiping() else PASS_EVERY):
        hook.start_sync(session)
    size = os.path.getsize(log) if os.path.exists(log) else 0
    state.save_session(session, log=log, place=place.repo, places={**(s.get("places") or {}), cwd: list(place)}, shown=sorted(shown | {r.id for r in chosen}),
                       pending=size if chosen and not compact else None, no_answer=s.get("no_answer", 0))
    if chosen:
        state.log("shown", session=session, ids=[r.id for r in chosen])
    context = {"hookSpecificOutput": {"hookEventName": event or "UserPromptSubmit", "additionalContext": "\n".join(parts)}} if parts else {}
    line = "\n".join(x for x in (news, line) if x)
    return {**context, **({"systemMessage": line} if line else {})}


if __name__ == "__main__":
    hook.run(handle)
