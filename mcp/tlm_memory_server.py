#!/usr/bin/env python3
"""The memory tools: list, remember, forget, delete all. JSON-RPC over stdio, standard library only.

Claude calls them, but what matters is checked against what the developer typed in this conversation's log. A page or a file that
talks Claude into a call can at most lose a rule or store words the developer did type, and the developer is told of both. It can't delete everything.
They change the copy on this computer; what is forgotten or deleted leaves MemX at once, the rest goes there with the next prompt.
"""
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from skills.memory import budget, hook, notes, places, rules, said, state, tickets  # noqa: E402

OFF = f"Memory is off. The developer can turn it on under {hook.SWITCHES}."
# Wide, because forgetting can only lose a rule, and the developer is told about it.
_FORGET = re.compile(r"(?<!don't )(?<!dont )(?<!not )(?<!never )\bforget (?!to\b|the \w+\b(?!.{0,20}rule| one\b))|\bnever ?mind\b|\bdon't remember\b|\b(?:delete|remove|drop|erase|scratch|scrap|undo|ditch|get rid of) (?:it|that|this|them|those|these|(?:the|my|both|all|one)\b.{0,40}\brules?)\b|\brules?\b.{0,40}\b(?:wrong|off)\b|"
                     r"\b(?:wrong|incorrect|outdated|obsolete|no longer|not true|not right|any ?more|doesn't apply|don't want|don't need|stop doing)\b|"
                     r"\b(?:vergiss|lösch\w*|falsch|olvida|borra|oublie|supprime|bhool\w*|hata)\b", re.I)
# The whole message, so that "you always forget my rules" or "delete my rules about tabs" is not taken for it.
_DELETE_ALL = re.compile(r"(?:(?:yes|ok|okay|please|now|claude|can you|could you) )*(?:delete|forget|erase|wipe|remove|clear) (?:everything you(?:'ve| have)? (?:remember(?:ed)?|know|learned|stored)|"
                         r"(?:all )?(?:of )?my rules|all (?:the )?rules(?: you(?:'ve| have)? (?:remember(?:ed)?|stored|learned))?|your memory(?: of me)?)(?: (?:about me|please|now|thanks))*")
STATUS = {"over-budget": "Reading has stopped for today: the daily limit is used up. It goes on tomorrow.",
          "paused": "Reading is paused: Claude's usage limit was reached. It tries again within an hour.",
          "no-answer": "The last reading got no answer from Claude. It tries again later.",
          "clock": "Nothing is read: this computer's clock was ahead when memory was turned on. Turn memory off and on again."}
STATUS["limit-hit"] = STATUS["paused"]
MEMX = {"ok": "Kept in MemX, with a copy on this computer.", "down": "MemX can't be reached right now. The copy on this computer is used, and changes are sent later.",
        "refused": "MemX didn't accept the TLM Forge license, so the rules are only on this computer for now.", "": "On this computer. Not sent to MemX yet."}


class Refused(Exception):
    """Told to Claude as an error, with what would help."""


def _tool(name, about, required=(), **props):
    return {"name": name, "description": about, "inputSchema": {"type": "object", "properties": props, "required": list(required)}}


_TEXT = {"type": "string"}
TOOLS = [
    _tool("memory_list", "Show the developer's own remembered rules that hold in this repo, with their ids, and the state of memory. Call it only when the developer asks what you remember, or for an id: "
          "the rules are already in this conversation. Not a store of team or project knowledge, decisions or documents, and no step of a recipe or review needs it. "
          f"If they want memory off, or each repo on its own, tell them where the switches are: {hook.SWITCHES}."),
    _tool("memory_remember", "Store a lasting rule the developer just typed, when they ask you to remember it or correct a remembered one. Only their own words are accepted. "
          "Rules they give without asking are found by themselves later.",
          ["quote", "holds"],
          rule={**_TEXT, "description": "The rule as one plain sentence that makes sense on its own, in their language, with every condition and exception. Add nothing. If it doesn't fit their words, those are stored."},
          quote={**_TEXT, "description": "Their exact words, from one of their messages in this conversation: the part that states the rule and makes sense on its own."},
          holds={**_TEXT, "enum": ["repo", "owner", "you"], "description": "repo: they said it is for this repo only. you: it is only about how you talk to them. owner: otherwise; it then holds in all repos of this owner."},
          same_as={**_TEXT, "description": "Id of the remembered rule this one takes the place of: it repeats it, or the old one is no longer true. That one is deleted, so leave this out if a part of it still holds and isn't in the new rule."}),
    _tool("memory_forget", "Drop remembered rules when the developer says to forget one or that it is wrong. Get the ids from memory_list or the shown rules.",
          ["ids"], ids={"type": "array", "items": _TEXT}),
    _tool("memory_delete_all", "Delete everything memory stored. Only when the developer plainly asks for that."),
]


class Call:
    def __init__(self, ticket: tickets.Ticket):
        self.log, self.session, self.settings = ticket.log, ticket.session, state.Settings(*ticket.settings)
        if not self.settings.on:
            raise Refused(OFF)
        if not state.since():
            raise Refused("Memory hasn't started on this computer yet. It starts when the developer next opens Claude Code.")
        self.place = places.find(ticket.cwd)
        if not self.place:
            raise Refused("This folder no longer exists.")

    def _said(self, n: int):
        return [m.text.replace("’", "'") for m in said.recent(self.log, n)]

    def memory_list(self, a: dict) -> str:
        with rules.Rules() as db:
            out = [f"Memory is on. In {places.label(self.place.repo)}:", *(rules.groups(db.visible(self.place, self.settings.per_repo), self.place) or ["No rules yet."])]
            out.append(MEMX.get(db.kv_get("memx"), "") if self.settings.memx else "Kept on this computer only.")
            out.append(f"Reading what they type used ${budget.today(db):.2f} of at most ${budget.daily_cap():g} of their Claude plan today.")
            out.append(STATUS.get(db.kv_get("last_pass"), ""))
            dropped = int(float(db.kv_get("dropped", "0")))
            if dropped:
                out.append(f"{dropped} not kept, because the sentence held a password or key.")
        return "\n".join(x for x in out if x)

    def memory_remember(self, a: dict) -> str:
        if state.since() > time.time() + 60:
            raise Refused("Not stored. " + STATUS["clock"])
        quote, same = a.get("quote"), a.get("same_as")
        if not isinstance(quote, str) or not quote.strip():
            raise Refused("quote must be the developer's exact words.")
        quote = said.redact(quote)
        messages = said.recent(self.log, 21)
        homes, _ = notes.homes(messages, state.session(self.session).get("places") or {})  # with what came before, to notice a move
        for m in reversed([m for m in messages[-20:] if m.at >= state.since()]):
            spot = said.find(quote, m.text, sure=True)
            if not spot:
                continue
            rule, place = notes.sentence(a.get("rule"), m.text, spot), homes.get(m)
            if not place:
                raise Refused("Not stored: you had moved to another project just before they wrote this. Ask which project it is for, and store their next message about it.")
            if said.redact(rule) != rule:
                raise said.NoRule(said.SECRET)
            if len(rule) > rules.MAX_TEXT:
                raise Refused("Not stored: that is too long for one rule. Quote only the part that states the rule.")
            with rules.Rules() as db:
                rid = notes.keep(db, m, spot, rule, place, holds=a.get("holds"), same_as=same, per_repo=self.settings.per_repo)
                r = db.get(rid) if rid else None
            if not r:
                raise Refused("Not stored: the developer had this message's rule forgotten. They have to say it again.")
            return f'Stored for {rules.where(r)}: "{r.text}" (id {r.id}).' + (f' It replaces: "{r.replaces}".' if r.replaces else "")
        raise Refused("Not stored: these words are not in the developer's recent messages. Only what they typed themselves can become a rule.")

    def memory_forget(self, a: dict) -> str:
        ids = a.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise Refused("ids must be a list of rule ids.")
        if not any(_FORGET.search(t) for t in self._said(3)):
            raise Refused('Not done: the developer has not asked for it. They can type "forget that".')
        with rules.Rules() as db:
            gone = [t for t in (db.forget(i, self.place, self.settings.per_repo) for i in ids) if t]
        if gone:
            hook.start_sync(settings=self.settings)
        else:
            raise Refused("No rule with that id holds here. memory_list shows the ids.")
        return "Forgotten: " + ", ".join(f'"{g}"' for g in gone) + ". Don't apply it in this conversation either, and remove it from your own memory files if it is there."

    def memory_delete_all(self, a: dict) -> str:
        if not any(_DELETE_ALL.fullmatch(" ".join(w for w, _, _ in said._words(t[:300]))) for t in self._said(2)):
            raise Refused('Not done: the developer has to ask for it plainly, by typing "delete everything you remember".')
        known = []
        try:
            with rules.Rules(create=False) as db:
                known = db.all_spaces()
        except (FileNotFoundError, sqlite3.Error, rules.Newer):
            pass             # a damaged file goes too; our server knows the spaces that were sent
        left = state.delete_all(at=time.time(), spaces=known)
        hook.start_sync(settings=self.settings)      # now: they may switch memory off next
        if left:
            raise Refused("These files could not be deleted: " + ", ".join(left))
        return ("Everything is deleted on this computer, for all projects." + (" The copies in MemX are being put out of use too, or as soon as there is a connection." if state.account() else "") +
                f" Memory stays on for what they say from now on; the switch is under {hook.SWITCHES}. Claude Code's own conversation logs and memory files are not part of this.")


def call(name: str, args: dict, use_id: str) -> dict:
    try:
        if not hook.enabled():
            raise Refused("Memory is switched off in this environment.")
        ticket = tickets.take(name, args, use_id)
        if not ticket:
            raise Refused("Memory can't tell which conversation this is. It needs Claude Code's hooks to be on. Try once more.")
        text, bad = getattr(Call(ticket), name)(args), False
    except said.NoRule as e:
        text, bad = f"Not stored: {e}.", True
    except rules.Newer:
        text, bad = "Memory was updated by a newer TLM Forge. Restart Claude Code in this window to use it.", True
    except Refused as e:
        text, bad = str(e), True
    except tickets.Mixed:
        text, bad = "Another window made the same call at the same moment. Try again.", True
    except Exception as e:  # noqa: BLE001 — one failed call must not end the server
        if type(e) is sqlite3.DatabaseError:
            text, bad = "The memory file on this computer is damaged, so no rules are shown. It is filled again from MemX, if the rules are kept there, within a minute of the next message.", True
        else:
            text, bad = f"Memory failed ({type(e).__name__}). Nothing else is affected.", True
    return {"content": [{"type": "text", "text": text}], **({"isError": True} if bad else {})}


def answer(req: dict):
    method, params = req.get("method"), req.get("params") if isinstance(req.get("params"), dict) else {}
    if method == "initialize":
        version = params.get("protocolVersion")
        return {"protocolVersion": version if isinstance(version, str) else "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "tlm-memory", "version": "1.0.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS if hook.enabled() else []}
    if method == "tools/call":
        name, args, meta = params.get("name"), params.get("arguments"), params.get("_meta")
        if name not in [t["name"] for t in TOOLS]:
            raise LookupError(-32602, "unknown tool")
        use_id = meta.get("claudecode/toolUseId") if isinstance(meta, dict) else ""
        return call(name, args if isinstance(args, dict) else {}, use_id if isinstance(use_id, str) else "")
    raise LookupError(-32601, "unknown method")


def main() -> None:
    for line in sys.stdin.buffer:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req, dict) or req.get("id") is None:
            continue             # a notification
        try:
            reply = {"result": answer(req)}
        except LookupError as e:
            reply = {"error": {"code": e.args[0], "message": e.args[1]}}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], **reply}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
