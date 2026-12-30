"""
A documented YAML SUBSET parser — not a YAML implementation. There is no dependency-install
mechanism anywhere in this plugin (no requirements.txt/pyproject.toml/setup.py/Pipfile), so a
PyYAML dependency is not an option for code that ships inside hooks. See
specs/policy-packs/README.md § Phase 1 "Decisions made" for the full rationale.

Revised after Stage 3 review: the original subset could not parse a flow map
(`applies_to: { intensity: [medium, deep] }`) or depth-2+ block nesting
(`requires.artifact.kind`) — both are exactly what the design's own canonical policy example
uses. hooks/tests/test_yaml_lite.py's test_yaml_lite_parses_every_fenced_example_in_design_md
makes that regression impossible to reintroduce silently.

Revised again after Stage 4 phase-end review (code-reviewer + tester, independently
converged): the original implementation had a document-wide raw-line pre-scan (for
comments/blanks/anchors/multi-doc markers) that ran BEFORE the parser knew which lines were
inside a block scalar body or a quoted string — so a `message: |` body line containing `---`,
a leading `&`, or a blank paragraph break was silently deleted or mistaken for an unsupported
construct, and a quoted value containing ` *` (e.g. `"Publish *before* you push"`) was
rejected outright. Comment/blank handling and anchor/alias detection now happen only at the
point a line or token is actually consumed as document STRUCTURE (a map key, a list item, a
flow token) — never inside a block scalar body, which is read as raw, literal lines. The
"trailing content" and "document must start at column 0" checks, plus a hard recursion-depth
cap (`_MAX_DEPTH`), replace the prior blanket exception-catching as the mechanism that turns a
genuinely malformed document into a YamlLiteError instead of a Python RecursionError/ValueError
escaping past callers that depend on `load()` never raising anything but YamlLiteError.
"""
import re

_BOOL = {"true": True, "false": False, "True": True, "False": False}
_INT_RE = re.compile(r'^-?[0-9]+$')
_FLOW_LIST_RE = re.compile(r'^\[(.*)\]$')
_FLOW_MAP_RE = re.compile(r'^\{(.*)\}$')

# No real policy file needs more than a handful of nesting levels (design.md's own canonical
# example is depth 3). This cap is what turns a maliciously/accidentally deep document into a
# clean YamlLiteError instead of a Python RecursionError — which is NOT a ValueError subclass,
# so callers that catch only YamlLiteError would otherwise see it escape uncaught.
_MAX_DEPTH = 60


class YamlLiteError(ValueError):
    pass


def _is_quoted(token):
    return (len(token) >= 2 and token[0] == '"' and token[-1] == '"') or \
           (len(token) >= 2 and token[0] == "'" and token[-1] == "'")


def _unquote(token):
    if _is_quoted(token):
        return token[1:-1]
    return token


def _coerce_scalar(token):
    token = token.strip()
    if _is_quoted(token):
        return _unquote(token)
    if token.startswith('*'):
        # A bare token starting with `*` is a YAML alias reference — never supported here.
        raise YamlLiteError(f"aliases are not supported: {token!r}")
    if token in _BOOL:
        return _BOOL[token]
    if _INT_RE.match(token):
        # A leading-zero token ("01") is not a real integer literal in this subset — treat
        # it as a string, matching every hand-authored config where "01" means the text "01".
        if token != "0" and token.lstrip("-").startswith("0"):
            return token
        try:
            return int(token)
        except ValueError:
            # Python refuses int() on absurdly long digit strings (a documented DoS guard in
            # the interpreter itself) — treat that the same as any other "not really an
            # integer" token: keep it as text, never let the ValueError escape.
            return token
    return token


def _strip_inline_comment(text):
    """
    Strip a trailing ` #comment`, but never one that starts inside a quoted scalar. A `'`
    only opens/closes quote-tracking when it is not immediately preceded by a letter or digit
    — this keeps a contraction like `don't` from being mistaken for the start of a quoted
    region (real YAML only treats a leading `'`/`"` of a token as a quote delimiter).
    """
    in_single = False
    in_double = False
    for i, ch in enumerate(text):
        if ch == "'" and not in_double:
            if in_single or i == 0 or not text[i - 1].isalnum():
                in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == '#' and not in_single and not in_double:
            if i == 0 or text[i - 1] in (" ", "\t"):
                return text[:i].rstrip()
    return text


def _split_flow_items(inner):
    """Split a flow list/map's inner text on top-level commas (not inside quotes/brackets)."""
    items = []
    depth = 0
    in_single = False
    in_double = False
    current = []
    for i, ch in enumerate(inner):
        if ch == "'" and not in_double:
            if in_single or i == 0 or not inner[i - 1].isalnum():
                in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == ',' and depth == 0:
                items.append(''.join(current).strip())
                current = []
                continue
        current.append(ch)
    tail = ''.join(current).strip()
    if tail:
        items.append(tail)
    return items


def _parse_flow_value(token):
    token = token.strip()
    m = _FLOW_LIST_RE.match(token)
    if m:
        items = _split_flow_items(m.group(1))
        result = []
        for item in items:
            if _FLOW_MAP_RE.match(item) or _FLOW_LIST_RE.match(item):
                raise YamlLiteError(f"nested flow construct not supported: {item!r}")
            result.append(_coerce_scalar(item))
        return result
    if _FLOW_MAP_RE.match(token):
        raise YamlLiteError(f"nested flow map not supported: {token!r}")
    return _coerce_scalar(token)


def _parse_flow_map(token):
    m = _FLOW_MAP_RE.match(token.strip())
    if not m:
        raise YamlLiteError(f"not a flow map: {token!r}")
    result = {}
    for item in _split_flow_items(m.group(1)):
        key, value = _split_key_value(item)
        result[key] = _parse_flow_value(value)
    return result


def _split_key_value(line):
    """
    Split on the FIRST unquoted ": " (or a trailing unquoted ":"), so a value containing its
    own colon (a URL, `github:org/repo@main`) is never mistaken for a nested key. A quoted key
    (`"id": p1`) is unquoted before it is returned.
    """
    in_single = False
    in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ':' and not in_single and not in_double:
            rest = line[i + 1:]
            if rest == "" or rest[:1] in (" ", "\t"):
                return _unquote(line[:i].strip()), rest.strip()
    raise YamlLiteError(f"not a 'key: value' line: {line!r}")


def _looks_like_key_value(token):
    try:
        _split_key_value(token)
        return True
    except YamlLiteError:
        return False


def _indent_of(raw_line):
    if '\t' in raw_line[:len(raw_line) - len(raw_line.lstrip(' \t'))]:
        raise YamlLiteError("tab indentation is not supported")
    return len(raw_line) - len(raw_line.lstrip(' '))


class _Lines:
    """
    Wraps raw physical lines. `peek`/`advance` are STRUCTURAL — they silently skip blank and
    `#`-leading lines, because those are noise between map keys / list items. `peek_raw`/
    `advance_raw` see every physical line unfiltered, because a block scalar's body is literal
    content: a blank line, a `#`-leading line, or a line that merely looks like a document
    separator is part of the string, never something to strip or reject.
    """

    def __init__(self, raw_lines):
        self._lines = raw_lines
        self._i = 0

    def _skip_noise(self):
        while self._i < len(self._lines):
            stripped = self._lines[self._i].strip()
            if stripped == "" or stripped.startswith("#"):
                self._i += 1
                continue
            break

    def peek(self):
        self._skip_noise()
        return self._lines[self._i] if self._i < len(self._lines) else None

    def advance(self):
        self._skip_noise()
        line = self._lines[self._i]
        self._i += 1
        return line

    def done(self):
        self._skip_noise()
        return self._i >= len(self._lines)

    def peek_raw(self):
        return self._lines[self._i] if self._i < len(self._lines) else None

    def advance_raw(self):
        line = self._lines[self._i]
        self._i += 1
        return line


def _parse_block_scalar(lines, indent, style):
    """
    Consumes RAW lines (blank/comment lines included verbatim as content) more indented than
    `indent`. The first non-blank body line's indentation sets the dedent amount for every
    subsequent line — matching real YAML's literal-block-scalar rule — rather than assuming a
    fixed 2-space step.
    """
    collected = []
    body_indent = None
    while True:
        raw = lines.peek_raw()
        if raw is None:
            break
        if raw.strip() == "":
            collected.append("")
            lines.advance_raw()
            continue
        this_indent = _indent_of(raw)
        if this_indent <= indent:
            break
        if body_indent is None:
            body_indent = this_indent
        collected.append(raw[body_indent:] if len(raw) >= body_indent else "")
        lines.advance_raw()
    while collected and collected[-1] == "":
        collected.pop()
    text = "\n".join(collected)
    if style == "|":
        return text + "\n"
    if style == "|-":
        return text
    if style == ">":
        return " ".join(collected) + "\n"
    raise YamlLiteError(f"unknown block scalar style: {style!r}")


def _parse_block(lines, indent, depth):
    """Parse a block map or block list at exactly `indent`. Returns dict or list."""
    if depth > _MAX_DEPTH:
        raise YamlLiteError(f"document nesting exceeds the supported depth ({_MAX_DEPTH})")
    first = lines.peek()
    if first is not None and _indent_of(first) == indent and (
            first.strip() == "-" or first.strip().startswith("- ")):
        return _parse_block_list(lines, indent, depth)
    return _parse_block_map(lines, indent, depth)


def _parse_block_list(lines, indent, depth):
    result = []
    while True:
        raw = lines.peek()
        if raw is None:
            break
        this_indent = _indent_of(raw)
        if this_indent != indent:
            break
        stripped = raw.strip()
        if not (stripped == "-" or stripped.startswith("- ")):
            break
        lines.advance()
        item_text = stripped[1:].strip()
        if item_text == "":
            result.append(_parse_block(lines, indent + 2, depth + 1))
        elif (_looks_like_key_value(item_text)
              and not _FLOW_LIST_RE.match(item_text)
              and not _FLOW_MAP_RE.match(item_text)):
            # `- key: value` (a block map inline with the dash) is outside this subset, same
            # as a nested flow map — raise loudly rather than silently keep the literal text
            # "key: value" as a scalar list item.
            raise YamlLiteError(
                f"block list items containing a nested map are not supported: {item_text!r}")
        else:
            result.append(_parse_scalar_or_flow(item_text))
    return result


def _parse_scalar_or_flow(token):
    token = _strip_inline_comment(token).strip()
    if _FLOW_LIST_RE.match(token):
        return _parse_flow_value(token)
    if _FLOW_MAP_RE.match(token):
        return _parse_flow_map(token)
    return _coerce_scalar(token)


def _parse_one_key_line(lines, stripped, indent, depth):
    key, value = _split_key_value(stripped)
    if value == "":
        nxt = lines.peek()
        if nxt is not None and nxt.strip() != "" and _indent_of(nxt) > indent:
            return key, _parse_block(lines, _indent_of(nxt), depth + 1)
        return key, None
    if value in ("|", "|-", ">"):
        return key, _parse_block_scalar(lines, indent, value)
    return key, _parse_scalar_or_flow(value)


def _parse_block_map(lines, indent, depth):
    result = {}
    while True:
        raw = lines.peek()
        if raw is None:
            break
        this_indent = _indent_of(raw)
        if this_indent != indent:
            break
        stripped = _strip_inline_comment(raw.strip())
        if stripped == "":
            lines.advance()
            continue
        lines.advance()
        key, value = _parse_one_key_line(lines, stripped, indent, depth)
        result[key] = value
    return result


def load(text: str) -> dict:
    """
    Supports: comments, blank lines; UTF-8 BOM (stripped); CRLF/LF normalized; block maps of
    ARBITRARY depth (up to `_MAX_DEPTH`), indent-driven, 2-space steps; single-level flow maps
    `{k: v, k: [a, b]}` (no nested flow maps/flow-maps-in-flow-lists); block lists (`- item`)
    of scalar or flow-construct items — a list item written as `- key: value` (a nested block
    map) is outside the subset and raises, same as a nested flow map; inline flow lists
    `[a, b]`; block scalars via `|`, `|-`, `>`, whose body is read as literal raw lines (blank
    lines, `#`-leading lines, and lines that merely look like `---` are all preserved as
    content, never treated as document structure); scalars split on the FIRST unquoted `": "`
    or a trailing `":"` only; a quoted key (`"id": p1`) is unquoted.

    Tab indentation always raises. Document nesting past `_MAX_DEPTH` always raises (never a
    Python RecursionError).

    Type coercion: true/false/True/False -> bool; an integer-shaped bare token -> int (an
    absurdly long digit string stays str rather than raising); anything else bare (a
    leading-zero token like "01" included) -> str; a quoted scalar is always str. A bare token
    starting with `*` is an alias reference and raises. Duplicate keys: LAST wins. An empty or
    comment-only document returns {}.

    Anchors/aliases, multi-document `---`, nested flow maps, and flow maps inside flow lists
    all raise YamlLiteError — callers must treat that as "this file is malformed", never crash.
    """
    if text.startswith("﻿"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines = _Lines(text.split("\n"))
    if lines.done():
        return {}

    first = lines.peek()
    if _indent_of(first) != 0:
        raise YamlLiteError("document must start at column 0")

    doc = _parse_block(lines, 0, 0)
    if not lines.done():
        raise YamlLiteError("trailing content the parser could not consume")
    if not isinstance(doc, dict):
        raise YamlLiteError("top-level document must be a map")
    return doc
