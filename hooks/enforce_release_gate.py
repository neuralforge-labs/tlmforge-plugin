#!/usr/bin/env python3
"""
Hook 7 — release gate: during a governed run, ask the user before releasing.

`approvals.release` in `.tlmforge.json` says `wait` (default) or `proceed`; see
`_lib/approvals.py`. This hook stops the two release commands it can recognise with certainty,
`gh pr merge` and a `git push` to the default branch, until the user has said yes.

It is a backstop for a forgotten step, not a security boundary. Deploy and publish commands differ
in every project and are left to the recipe's own rule, and a determined agent could hide a push
in a script. So it errs toward silence: a command it cannot parse, a missing transcript or a crash
never blocks.

WHAT COUNTS AS YES, from the transcript, because the agent's own notes prove nothing:
    1. the agent asked — a "🚀 Release:" line, in a message or a question dialog — and the user
       agreed, or
    2. the user already said so for this run, in plain words like "you can release" or "merge it".
The latest word counts: a "no" or "wait, don't merge yet" cancels an earlier yes. When the words are
not clear ("add a page to merge customers"), it asks, because asking is cheap and a release is not.

WHEN IT IS ACTIVE: only with a current `.run` marker (same rule as hooks 4 and 5), and only where
somebody chose a release setting or the server flag `release_gate_enforce` is on. A repo that has
never heard of the setting is not blocked by a plugin update.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '_lib'))

import approvals
from answers import release_verdict
from env import is_hooks_disabled
from flags import flag
from overrides import has_override
from safe import fail_open
from transcript import human_replies, load_transcript_entries

_FEATURE_NAME_RE = re.compile(r'\A(?!\.{1,2}\Z)[a-zA-Z0-9_\-.]+\Z')
RUN_MAX_AGE_S = 7 * 24 * 3600

MSG = """\
[tlmforge] Release needs the user's OK first.

`{command}` releases this work, and this repo waits before release ("release": "wait").{problems}

Before releasing, show the user in ONE message:
  • the final diagrams and the proof page
  • anything still open: gaps, unanswered comments, findings not fixed
  • a line starting "🚀 Release:" saying exactly what will be merged, deployed or published

then ask for their OK and STOP so they can answer. If they already agreed in other words, ask them to
say "yes, release". Pushing a feature branch is always fine.
The user can change this in .tlmforge.json, or for themselves in .tlmforge.local.json.

To proceed anyway: set TLMFORGE_HOOKS=0, or include 'just do it' in your message.
"""

# ---------------------------------------------------------------- reading the command

_HEREDOC_RE = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?^[ \t]*\2[ \t]*$", re.S | re.M)
_ASSIGNMENT_RE = re.compile(r'\A\w+=')
_PREFIXES = {"sudo", "command", "env", "time", "nohup", "exec", "if", "while", "until", "then", "do", "else", "!", "{"}
_REDIRECT_RE = re.compile(r"&?\d*(?:>>?|<)&?\d*")
MAX_COMMAND = 64 * 1024                  # longer than any real command; keeps the parsing quick


def _closing(text, start):
    """Index of the bracket that closes the `$(` whose contents begin at `start`."""
    depth = 1
    for i in range(start, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if depth == 0:
            return i
    return len(text)


def simple_commands(command):
    """Split a shell line into commands, each a list of words, honouring quotes. Redirections are
    dropped. None if a quote is never closed."""
    text = _HEREDOC_RE.sub(r"\3\n", command).replace("\\\n", " ")
    out, words, word, quote, i = [], [], None, None, 0
    skip_target = False                  # the next word is the file of a redirection

    def end_word():
        nonlocal word, skip_target
        if word is not None:
            if not skip_target:
                words.append(word)
            word, skip_target = None, False

    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
            elif quote == '"' and text.startswith("$(", i):
                end = _closing(text, i + 2)
                out.extend(simple_commands(text[i + 2:end]) or [])
                word, i = word + "$()", end
            elif c == "\\" and quote == '"' and i + 1 < len(text):
                i += 1
                word += text[i]
            else:
                word += c
        elif c in "'\"":
            quote, word = c, word or ""
        elif c == "\\" and i + 1 < len(text):
            i += 1
            word = (word or "") + text[i]
        elif c == "#" and word is None:
            while i + 1 < len(text) and text[i + 1] != "\n":
                i += 1
        elif c in "<>" or text.startswith("&>", i):
            if word is not None and word.isdigit():
                word = None              # the 2 of 2>
            end_word()
            found = _REDIRECT_RE.match(text, i).group()
            i += len(found) - 1
            skip_target = not re.search(r"&\d+\Z", found)
        elif c in " \t\n;&|()":
            end_word()
            if c not in " \t":
                skip_target = False
                if words:
                    out.append(words)
                    words = []
        else:
            word = (word or "") + c
        i += 1
    if quote:
        return None
    end_word()
    if words:
        out.append(words)
    return out


def _git(args, cwd):
    return approvals._git(args, cwd) or ""


def _default_branches(cwd):
    head = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd)
    return {head.split("/", 1)[1]} if "/" in head else {"main", "master"}


_PUSH_VALUE_OPTS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def _pushes_default(args, cwd, branch):
    """`branch` is where an earlier command in the same line switched to, if one did."""
    refs, everything, tags, skip = [], False, False, False
    for a in args:
        if skip:
            skip = False
        elif a in _PUSH_VALUE_OPTS:
            skip = True
        elif a in ("-n", "--dry-run", "--help", "-h"):
            return False
        elif a in ("--all", "--branches", "--mirror"):
            everything = True
        elif a == "--tags":
            tags = True
        elif not a.startswith("-"):
            refs.append(a)
    if everything:
        return True
    refs = refs[1:]                      # the first word is the remote
    if not refs:
        if tags:
            return False
        refs = ["HEAD"]
    default = _default_branches(cwd)
    for ref in refs:
        dest = ref.lstrip("+").rsplit(":", 1)[-1]
        if dest in ("HEAD", "@"):
            dest = branch or _git(["symbolic-ref", "--short", "HEAD"], cwd)
        if dest.startswith("refs/heads/"):
            dest = dest[len("refs/heads/"):]
        if dest in default:
            return True
    return False


def _moved(cwd, target):
    """`cwd` after `cd target`, or `cwd` itself when only a shell could tell where that is."""
    path = os.path.join(cwd, os.path.expanduser(target))
    return path if os.path.isdir(path) else cwd


def _switched_to(args, cwd):
    """The branch that `git checkout` or `git switch` with these arguments moves to, or None."""
    if "--" in args:
        return None
    for i, a in enumerate(args[:-1]):
        if a in ("-b", "-B", "-c", "-C", "--create", "--orphan"):
            return args[i + 1]
    names = [a for a in args if not a.startswith("-")]
    known = len(names) == 1 and _git(["rev-parse", "--verify", "--quiet", "refs/heads/" + names[0]], cwd)
    return names[0] if known else None


def _is_gh_merge(words):
    rest, skip = [], False
    for w in words[1:]:
        if skip:
            skip = False
        elif w in ("-R", "--repo"):
            skip = True
        elif not w.startswith("-"):
            rest.append(w)
    if rest[:1] == ["api"]:
        return any(re.search(r"pulls/\d+/merge\Z", w) for w in rest)
    return rest[:2] == ["pr", "merge"] and not {"--help", "-h", "--disable-auto"} & set(words)


def release_dir(command, cwd):
    """The directory of the first release command in `command`, or None when there is none."""
    if len(command) > MAX_COMMAND:
        return None
    branch = None
    for words in simple_commands(command) or []:
        while words and (words[0] in _PREFIXES or _ASSIGNMENT_RE.match(words[0])):
            words = words[1:]
        if words[:1] == ["timeout"]:
            words = words[1:]
            while words and (words[0].startswith("-") or words[0][:1].isdigit()):
                words = words[1:]
        if not words:
            continue
        program = os.path.basename(words[0])
        if program == "cd" and len(words) == 2:
            cwd, branch = _moved(cwd, words[1]), None
        elif program == "gh" and _is_gh_merge(words):
            return cwd
        elif program == "git":
            here, i = cwd, 1
            while i < len(words) and words[i].startswith("-"):
                if words[i] == "-C" and i + 1 < len(words):
                    here = _moved(here, words[i + 1])
                i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
            verb, args = "".join(words[i:i + 1]), words[i + 1:]
            if verb in ("checkout", "switch"):
                branch = _switched_to(args, here) or branch
            elif verb == "push" and _pushes_default(args, here, branch):
                return here
    return None


# ---------------------------------------------------------------- the run, and the user's answer

def _run_started(root, payload):
    """Start time of the governed run in `root`, 0.0 if unknown, or None when there is no run."""
    try:
        with open(os.path.join(root, "specs", ".tlmforge_active_feature"), encoding="utf-8") as f:
            feature = f.read(300).strip()
        if not _FEATURE_NAME_RE.match(feature):
            return None
        with open(os.path.join(root, "specs", feature, ".run"), encoding="utf-8") as f:
            doc = json.loads(f.read(65536))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    started = doc.get("started_at")
    known = isinstance(started, (int, float)) and not isinstance(started, bool)
    session = str(doc.get("session_id") or "")
    if session and session == str(payload.get("session_id") or ""):
        return started if known else 0.0
    if not known or time.time() - started > RUN_MAX_AGE_S:
        return None
    return started


def _sent_at(entry):
    try:
        return datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_RELEASE_QUESTION = re.compile(r"\b(?:release|merge|deploy|publish|ship)|\U0001f680", re.I)
_RELEASED_RE = re.compile(r"\b(?:git\s+(?:push|merge)|gh\s+pr\s+merge|deploy|publish)\b")


def _said(entry):
    """(text written, dialog questions, shell commands) of an agent message."""
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return "", "", ""
    content = (entry.get("message") or {}).get("content")
    text, dialog, commands = [], [], []
    for b in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            text.append(str(b.get("text") or ""))
        elif b.get("name") == "AskUserQuestion":
            dialog.append(json.dumps(b.get("input"), ensure_ascii=False))
        elif b.get("name") == "Bash" and isinstance(b.get("input"), dict):
            commands.append(str(b["input"].get("command") or ""))
    return "\n".join(text), "\n".join(dialog), "\n".join(commands)


def user_said_yes(entries, started):
    replies = dict(human_replies(entries, about=_RELEASE_QUESTION))
    agreed = None        # their latest word
    asked = False        # is the release question the one on the table?
    answered = False     # has anyone replied since it was asked?
    skip_reply = False   # the next reply answers the run before this one
    for i, e in enumerate(entries):
        sent = _sent_at(e) if isinstance(e, dict) else None
        earlier = sent is not None and sent < started
        text, dialog, commands = _said(e)
        if "🚀 Release:" in text + dialog:
            asked, answered, skip_reply = not earlier, False, earlier
            agreed = None if earlier else agreed
        elif asked and answered and "?" in text:
            asked = False                                # it moved on to another question
        elif earlier and _RELEASED_RE.search(commands):
            agreed = None                                # that permission was for the work just released
        if i not in replies:
            continue
        if skip_reply:
            skip_reply = False
            continue
        # The request is typed a little before the run is opened, so look back an hour.
        if earlier and sent < started - 3600:
            continue
        said = release_verdict(replies[i], asked)
        answered = True
        if said is not None:
            agreed = said
        if said is False:
            asked = False                                # fix it, then ask again
    return agreed is True


@fail_open
def main():
    try:
        payload = json.loads(sys.stdin.read())
    except (ValueError, RecursionError):
        sys.exit(0)
    if not isinstance(payload, dict) or is_hooks_disabled():
        sys.exit(0)
    command = (payload.get("tool_input") or {})
    command = command.get("command") if isinstance(command, dict) else None
    if not isinstance(command, str) or not ("push" in command or "merge" in command):
        sys.exit(0)

    where = release_dir(command, os.getcwd())
    root = where and approvals.repo_root(where)
    if not root:
        sys.exit(0)
    started = _run_started(root, payload)
    if started is None:
        sys.exit(0)

    setting = approvals.load(root)
    if setting.release != "wait" or not (setting.asked or setting.release_is_set or flag("release_gate_enforce")):
        sys.exit(0)

    path = payload.get("transcript_path")
    entries = load_transcript_entries(path) if isinstance(path, str) else []
    if not entries:
        sys.exit(0)                      # no evidence either way: never block on missing information
    replies = human_replies(entries)
    if replies and has_override(replies[-1][1]):
        sys.exit(0)
    if user_said_yes(entries, started):
        sys.exit(0)

    shown = " ".join(command.split())
    print(MSG.format(command=shown[:120] + ("…" if len(shown) > 120 else ""),
                     problems="".join("\n%s, so the default applies." % p for p in setting.problems)),
          file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
