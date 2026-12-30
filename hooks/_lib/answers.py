"""Reads what a person answered: a clear yes, a clear no, or neither.

Only a clear yes opens a wait and a clear no closes it again. Everything else is "neither", and the
agent asks again: asking twice is cheap, releasing against someone's word is not. This reads plain
words, not intent, so it stays small on purpose.
"""
import re

_NO_START = re.compile(r"\A\W*(?:no|nope|nah)\b", re.I)
# "no changes", "no problem": nothing is being refused.
_NOTHING_TO_SAY = re.compile(
    r"\A\W*(?:problem|worries|issues?|objections?|concerns?|changes?|comments?|notes?|questions?|corrections?|further|"
    r"more|other|need)\b", re.I)
_STOP = re.compile(
    r"\A\W*(?:wait|hold|stop|abort|never(?! mind)|do ?n[o']t(?! (?:wait|worry|stop|bother|need))|do not(?! wait)|"
    r"not(?! (?:a problem|bad)))\b|\A\W*(?:cancel(?:led)?|later|reject(?:ed)?)(?:\W+\w+){0,2}\W*\Z", re.I)
_NEGATED = re.compile(
    r"(?:\bnot|n't|\bnever)\s+(?:\w+\s+){0,2}(?:approv\w*|ok|okay|ready|good|right|happy|sure|fine|yet|now)\b"
    r"|\bbut (?:wait|hold|stop|not)\b|\bhold (?:off|on)\b", re.I)
_YES_START = re.compile(r"\A\W*(?:yes|yep|yeah|yup|sure|approved|oui|s[ií]|ja)\b|\A\W*(?:y|k|\+1)\W*\Z", re.I)
_YES_PHRASE = re.compile(
    r"\b(?:lgtm|looks? good|go ahead|go for it|good to go|all good|i approve)\b|\U0001f44d|\u2705"
    r"|(?:\A\W*|[,;:]\s*|\b(?:and|please|just)\s+)(?:ship it|do it|proceed)\W*\Z", re.I)
_SHORT = r"(?:ok|okay|great|perfect|fine|good|nice|cool|awesome|excellent|correct)"
_YES_SHORT = re.compile(
    r"\A\W*" + _SHORT + r"(?:\W+(?:" + _SHORT + r"|yes|thanks|thank you|please|(?:for|by|with|to) me)){0,3}\W*\Z", re.I)

_VERB = r"(?:release|ship|merge|deploy|publish)"
# What may follow the verb. "merge it now" is permission; "merge the rows by email" is a task.
_OBJECT = (r"(?:\s+(?:it|this|that|them|everything|all|now|today|right away|away|immediately|too|as well|directly|"
           r"straight|to (?:main|master|prod|production|everyone|all users|users)|"
           r"the (?:pr|pull request|feature|changes?|branch|release)|"
           r"(?:so|once|when|if|as soon as|after|without asking)\b.*)|,\s*(?:don'?t wait|no need to)\b.*)*[\W_]*\Z")
_PERMISSION = re.compile(
    r"(?:\A\W*(?:nothing to add, )?|(?<!where )(?<!so )(?<!that )\b(?:you can|you may|go ahead and|feel free to|please|"
    r"ok(?:ay)? to|(?:yes|yep|yeah|sure|ok|okay|lgtm|looks good|approved),?)\s+)(?:(?:please|also|just|now|then)\s+)*"
    + _VERB + _OBJECT + r"|\bi approve (?:the|this) release\b", re.I)
_NOT_RELEASE = re.compile(
    r"\b(?:don'?t|do not|not|never)\s+(?:\w+\s+){0,2}" + _VERB + r"\b"
    # "release it when I say so" is a plan, not a yes. "release when CI is green" is a yes with a condition.
    r"|" + _VERB + r"\b.*\b(?:after|once|when|if|until|as soon as)\s+(?:i|i've|i'm|we|we've|you hear)\b", re.I)
_FIRST = re.compile(r"\b(?:fix|change|add|update|remove|rename|do|run|test|check|finish|show|let me|let's)\b.*\bfirst\b", re.I)
_BOX_COMMENT = re.compile(r"\s*(?:>|Box \d+ \()")     # quoted text, and comments copied from the diagram page

MAX_SENTENCE = 300                                   # keeps the matching quick on a huge paste
MAX_SENTENCES = 2000


def _sentences(text):
    text = text.replace("\u2019", "'")
    parts = (x for line in text.splitlines() for x in re.split(r"(?<=[.!?])\s+", line.strip()))
    # Without words or a thumbs-up it is only a list number ("1.") or punctuation.
    kept = [x[:MAX_SENTENCE] for x in parts if re.search(r"[^\W\d_]|\U0001f44d|\u2705|\+1", x[:MAX_SENTENCE])]
    return kept[-MAX_SENTENCES:]


def _one(s):
    if "?" in s:
        return None
    no = _NO_START.match(s)
    if no and _NOTHING_TO_SAY.match(s[no.end():]):
        no = None
    rest = s[no.end():] if no else s                 # "No, looks good" answers "any corrections?"
    if _STOP.search(rest) or _NEGATED.search(rest):
        return False
    agrees = not re.search(r"\bbut\b", rest, re.I) and bool(
        _YES_START.search(rest) or _YES_PHRASE.search(rest) or _YES_SHORT.search(rest))
    return True if agrees else False if no else None


def _each(text):
    """One result per sentence. A bare "No." before a clear yes says there is nothing to correct."""
    said = _sentences(text)
    out = [_one(s) for s in said]
    return [r for i, r in enumerate(out)
            if not (r is False and re.fullmatch(r"\W*(?:no|nope|nah)\W*", said[i], re.I) and out[i + 1:i + 2] == [True])]


def _together(results):
    return False if False in results else True if True in results else None


def verdict(text):
    """True: a clear yes. False: a clear no. None: neither."""
    return _together(_each(text))


def first_verdict(text):
    """The same for the opening sentence only: "yes. 2. no, keep SQLite" agrees to the design."""
    return _together(_each(text)[:1])


def release_verdict(text, asked):
    """Did they agree to release? `asked`: this may answer the release question."""
    text = "\n".join(x for x in text.splitlines() if not _BOX_COMMENT.match(x))
    said = _sentences(text)
    if any(_NOT_RELEASE.search(s) or (asked and _FIRST.search(s)) for s in said):
        return False
    answer = verdict(text)
    # When something else was asked, "no" answers that, but "wait" still means wait.
    if answer is False and (asked or (len(text.split()) <= 6 and not _NO_START.match(text))):
        return False
    if any("?" not in s and _PERMISSION.search(s) for s in said):
        return True
    return True if asked and answer else None
