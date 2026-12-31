#!/usr/bin/env python3
"""Draw a flow described as JSON: one HTML page to comment on, and one SVG picture.

Usage (from the plugin: python3 "${CLAUDE_PLUGIN_ROOT}/skills/feature-development/flow_page.py"):
  python3 skills/feature-development/flow_page.py FLOW.json [--out-dir DIR]

Writes flow.html and flow.svg (default: beside the JSON) and prints both paths.

FLOW.json (JSON object; unknown fields are refused so a typo can't hide a change):
  {"feature": str, "title": str, "version": int,
   "boxes": [{"id": str, "title": str, "text": str?, "code": str?, "n": int?,
              "kind": "start"|"step"|"decision"|"end" (default step),
              "change": "new"|"changed"|"removed" (absent: unchanged),
              "data": [{"where": "memory"|"database"|"cache"|"queue"|"file"|"external",
                        "name": str, "kept": str?}]?}],
   "edges": [{"from": id, "to": id, "label": str?}]?,
   "sequences": [{"title": str, "actors": [str],
                  "messages": [{"from": actor, "to": actor, "text": str, "reply": bool?}]}]?,
   "scenarios": [{"when": str, "expect": str,
                  "state": "planned"|"written"|"passing"|"failing"}]?}
  Boxes are numbered in list order; "n" pins a number, the rest take the free ones.
  An unchanged box fed directly by a changed one is marked "Check this".

Layout: boxes sit in a grid. Arrows only run in the space between rows and columns, where
each arrow has its own track, so they can't cross a box or lie on an unrelated arrow.

Security: every string is html.escape'd; none reaches a style, a script or an id. Neither
file loads anything. The comment fields are made by the page's script, only when the page
is a local file or on localhost.

Exit codes: 0 ok; 2 invalid input or unwritable output (one-line stderr, nothing written).
If change.json (see arch_map.py) sits beside the flow, the page opens with that change marked on the architecture map.
"""
import argparse
import html
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter, namedtuple

MAX_FILE = 1024 * 1024
MAX_BOXES, MAX_EDGES, MAX_DATA = 60, 200, 6
MAX_SEQUENCES, MAX_ACTORS, MAX_MESSAGES = 10, 8, 60
KINDS = ("start", "step", "decision", "end")
CHANGES = ("new", "changed", "removed")
WHERE = {"memory": "Memory", "database": "Database", "cache": "Cache", "queue": "Queue",
         "file": "File", "external": "Outside service"}
MAX_SCENARIOS = 200
STATES = {"planned": "Planned", "written": "Written", "passing": "Passing", "failing": "Failing"}
MARKS = {"new": "New", "changed": "Changes", "removed": "Removed", "check": "Check this"}


class FlowError(Exception):
    pass


# -- validation --------------------------------------------------------
def _show(v):
    s = ascii(v)
    return s if len(s) <= 48 else s[:45] + "..."


def _obj(v, where, required, optional=()):
    if not isinstance(v, dict):
        raise FlowError("%s must be an object" % where)
    dot = "" if where == "flow" else where + "."
    for k in v:
        if k not in required and k not in optional:
            name = k if re.fullmatch(r"[A-Za-z0-9_]{1,40}", k) else _show(k)
            raise FlowError("%s%s is not a known field" % (dot, name))
    for k in required:
        if k not in v:
            raise FlowError("%s%s is missing" % (dot, k))
    return dot


def _str(v, where, limit):
    if not isinstance(v, str):
        raise FlowError("%s must be a string" % where)
    if len(v) > limit:
        raise FlowError("%s is too long: %d characters, the limit is %d" % (where, len(v), limit))
    for ch in v:
        o = ord(ch)
        if (o < 32 and ch not in "\t\n\r") or 127 <= o < 160 or 0xD800 <= o < 0xE000 or o & 0xFFFE == 0xFFFE:
            raise FlowError("%s contains a character that can't be shown: U+%04X" % (where, o))
    if not v.strip():
        raise FlowError("%s is empty" % where)
    return v


def _text(v, where, limit):
    return " ".join(_str(v, where, limit).split())


def _opt(d, key, dot, limit):
    """Optional text; an empty string counts as absent."""
    return "" if d.get(key, "") == "" else _text(d[key], dot + key, limit)


def _list(v, where, limit, least=0):
    if not isinstance(v, list):
        raise FlowError("%s must be a list" % where)
    if len(v) < least:
        raise FlowError("%s needs at least %d item" % (where, least))
    if len(v) > limit:
        raise FlowError("%s has %d items, the limit is %d" % (where, len(v), limit))
    return v


def _pick(v, where, allowed):
    if not isinstance(v, str) or v not in allowed:
        raise FlowError("%s must be one of %s, not %s" % (where, "|".join(allowed), _show(v)))
    return v


def _int(v, where, most):
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= most:
        raise FlowError("%s must be a whole number from 1 to %d" % (where, most))
    return v


def _box(b, i, seen, pinned):
    w = "boxes[%d]" % i
    dot = _obj(b, w, ("id", "title"), ("text", "kind", "change", "data", "code", "n"))
    bid = _str(b["id"], dot + "id", 64)
    if bid in seen:
        raise FlowError("%sid is used twice: %s" % (dot, _show(bid)))
    seen.add(bid)
    n = None
    if "n" in b:
        n = _int(b["n"], dot + "n", 999)
        if n in pinned:
            raise FlowError("%sn is used twice: %d" % (dot, n))
        pinned.add(n)
    data = []
    for j, item in enumerate(_list(b.get("data", []), dot + "data", MAX_DATA)):
        ddot = _obj(item, "%sdata[%d]" % (dot, j), ("where", "name"), ("kept",))
        data.append({"where": _pick(item["where"], ddot + "where", tuple(WHERE)),
                     "name": _text(item["name"], ddot + "name", 80),
                     "kept": _opt(item, "kept", ddot, 60)})
    return {"id": bid, "n": n, "title": _text(b["title"], dot + "title", 80),
            "text": _opt(b, "text", dot, 300), "code": _opt(b, "code", dot, 160),
            "kind": _pick(b.get("kind", "step"), dot + "kind", KINDS),
            "change": _pick(b["change"], dot + "change", CHANGES) if "change" in b else "",
            "data": data}


def _edge(e, i, ids, seen):
    w = "edges[%d]" % i
    dot = _obj(e, w, ("from", "to"), ("label",))
    for k in ("from", "to"):
        if not isinstance(e[k], str) or e[k] not in ids:
            raise FlowError("%s%s names an unknown box: %s" % (dot, k, _show(e[k])))
    out = {"from": e["from"], "to": e["to"], "label": _opt(e, "label", dot, 40)}
    key = (out["from"], out["to"], out["label"])
    if key in seen:
        raise FlowError("%s repeats an earlier edge" % w)
    seen.add(key)
    return out


def _sequence(s, i):
    dot = _obj(s, "sequences[%d]" % i, ("title", "actors", "messages"))
    title = _text(s["title"], dot + "title", 120)
    actors = []
    for j, a in enumerate(_list(s["actors"], dot + "actors", MAX_ACTORS, 1)):
        name = _text(a, "%sactors[%d]" % (dot, j), 40)
        if name in actors:
            raise FlowError("%sactors[%d] is listed twice: %s" % (dot, j, _show(name)))
        actors.append(name)
    messages = []
    for j, m in enumerate(_list(s["messages"], dot + "messages", MAX_MESSAGES)):
        mdot = _obj(m, "%smessages[%d]" % (dot, j), ("from", "to", "text"), ("reply",))
        ends = []
        for k in ("from", "to"):
            who = " ".join(m[k].split()) if isinstance(m[k], str) else None
            if who not in actors:
                raise FlowError("%s%s names an unknown actor: %s" % (mdot, k, _show(m[k])))
            ends.append(actors.index(who))
        if not isinstance(m.get("reply", False), bool):
            raise FlowError("%sreply must be true or false" % mdot)
        messages.append({"from": ends[0], "to": ends[1], "reply": m.get("reply", False),
                         "text": _text(m["text"], mdot + "text", 120)})
    return {"title": title, "actors": actors, "messages": messages}


def _scenario(s, i):
    dot = _obj(s, "scenarios[%d]" % i, ("when", "expect", "state"))
    return {"when": _text(s["when"], dot + "when", 300), "expect": _text(s["expect"], dot + "expect", 300),
            "state": _pick(s["state"], dot + "state", tuple(STATES))}


def validate(raw):
    """Return a clean copy with numbers and marks filled in, or raise FlowError."""
    _obj(raw, "flow", ("feature", "title", "version", "boxes"), ("edges", "sequences", "scenarios"))
    flow = {"feature": _text(raw["feature"], "feature", 80),
            "title": _text(raw["title"], "title", 120),
            "version": _int(raw["version"], "version", 9999)}
    seen, pinned = set(), set()
    boxes = [_box(b, i, seen, pinned) for i, b in enumerate(_list(raw["boxes"], "boxes", MAX_BOXES, 1))]
    free = (n for n in range(1, 2000) if n not in pinned)
    for b in boxes:
        if b["n"] is None:
            b["n"] = next(free)
    dup = set()
    edges = [_edge(e, i, seen, dup) for i, e in enumerate(_list(raw.get("edges", []), "edges", MAX_EDGES))]
    changed = {b["id"] for b in boxes if b["change"]}
    fed = {e["to"] for e in edges if e["from"] in changed}
    for b in boxes:
        b["mark"] = b["change"] or ("check" if b["id"] in fed else "")
    flow["boxes"], flow["edges"] = boxes, edges
    flow["sequences"] = [_sequence(s, i) for i, s in enumerate(
        _list(raw.get("sequences", []), "sequences", MAX_SEQUENCES))]
    flow["scenarios"] = [_scenario(s, i) for i, s in enumerate(
        _list(raw.get("scenarios", []), "scenarios", MAX_SCENARIOS))]
    return flow


# -- text measuring ----------------------------------------------------
# Helvetica widths (1/1000 em) for ASCII 32-126. The reader's font may be a little wider,
# so text_width adds a margin; a box is then a touch roomy, never too small.
_W = (278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556,
      556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667,
      611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667,
      667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500,
      222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584)


def _em(ch, mono):
    o = ord(ch)
    if 32 <= o < 127:
        return .62 if mono else _W[o - 32] / 1000.0
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0.0
    if o >= 0x1F000:
        return 1.35
    return 1.05 if unicodedata.east_asian_width(ch) in "WF" else .75


def text_width(s, size, bold=False, mono=False):
    return sum(_em(c, mono) for c in s) * size * (1.03 if mono else 1.15 if bold else 1.08)


def wrap(text, width, size, bold=False, mono=False, first=0):
    """Greedy line breaks. `first` is space already used on the first line. Code (mono) may
    also break after a slash, which the page allows with <wbr>."""
    lines, cur, room = [], "", width - first
    parts = [(" ", w) for w in text.split()]
    if mono:
        parts = [(" " if n == 0 else "", p) for _, w in parts
                 for n, p in enumerate(re.findall(r"[^/]*/|[^/]+", w))]
    for gap, word in parts:
        trial = cur + gap + word if cur else word
        if text_width(trial, size, bold, mono) <= room:
            cur = trial
            continue
        if cur or room < width:
            lines.append(cur)
            cur, room = "", width
        for ch in word:
            if cur and text_width(cur + ch, size, bold, mono) > room:
                lines.append(cur)
                cur = ""
            cur += ch
    lines.append(cur)
    return lines


# -- layout ------------------------------------------------------------
Rect = namedtuple("Rect", "x y w h")
Store = namedtuple("Store", "box index rect link name sub")
Route = namedtuple("Route", "src dst points label lines align")
Layout = namedtuple("Layout", "width height boxes stores edges text")
BoxText = namedtuple("BoxText", "title text code chip pad")

COLS = 4                      # more would not fit a 1280 px window
WIDTHS = (270, 228, 228, 228)  # the first column fits a 360 px phone
LEFT = 6
TITLE, TEXT, CODE, LABEL = (15.5, 20), (14, 19), (12.5, 17), (13, 16)  # font size, line height
STORE_NAME, STORE_SUB = (14.5, 19), (13, 17)
LABEL_ROOM = 100
STORE_GAP = 12


def _box_text(b, width):
    """Wrap a box's text and return (lines, height). Shared by the page and the picture."""
    chip = 13 + 9 * len(str(b["n"]))
    pad = 15
    if b["kind"] in ("start", "end"):
        pad = 20
    if b["kind"] == "decision":
        for pad in (52, 34):  # a true diamond while the text is short, else a flattened one
            t = _wrap_box(b, width - 2 * pad, 0)
            inner = 26 + _text_height(t)
            height = inner * width / (2.0 * pad) if pad == 52 else inner + 26
            if height <= 190:
                break
        shape = max(108, int(height / 2) * 2 + 2)
        return BoxText(t[0], t[1], t[2], chip, pad), shape
    t = _wrap_box(b, width - 2 * pad, chip + 6)
    return BoxText(t[0], t[1], t[2], chip, pad), max(48, _text_height(t) + 32)


def _wrap_box(b, room, first):
    return (wrap(b["title"], room, TITLE[0], bold=True, first=first),
            wrap(b["text"], room, TEXT[0]) if b["text"] else [],
            wrap(b["code"], room, CODE[0], mono=True) if b["code"] else [])


def _text_height(t):
    return (len(t[0]) * TITLE[1] + (len(t[1]) * TEXT[1] + 3 if t[1] else 0)
            + (len(t[2]) * CODE[1] + 4 if t[2] else 0))


def _store_text(d, width):
    sub = "%s, %s" % (WHERE[d["where"]],
                      "kept " + d["kept"] if d["kept"] else "how long isn\u2019t stated")
    name = wrap(d["name"], width - 24, STORE_NAME[0], bold=True)
    lines = wrap(sub, width - 24, STORE_SUB[0])
    return sub, 36 + len(name) * STORE_NAME[1] + len(lines) * STORE_SUB[1]


def _back_edges(ids, succ, starts):
    """Edges that close a loop, found by a depth-first walk in the author's order."""
    back, state = set(), {}
    fed = {v for u in ids for v in succ[u] if v != u}
    for root in starts + [i for i in ids if i not in fed] + ids:
        if root in state:
            continue
        state[root] = 1
        stack = [(root, iter(succ[root]))]
        while stack:
            u, it = stack[-1]
            for v in it:
                if state.get(v) == 1:
                    back.add((u, v))
                elif v not in state:
                    state[v] = 1
                    stack.append((v, iter(succ[v])))
                    break
            else:
                state[u] = 2
                stack.pop()
    return back


def _components(ids, edges):
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for e in edges:
        parent[find(e["from"])] = find(e["to"])
    groups = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


class _Grid:
    """Gives every box a row and a column."""

    def __init__(self, flow):
        self.by_id = {b["id"]: b for b in flow["boxes"]}
        ids = list(self.by_id)
        succ = {i: [] for i in ids}
        for e in flow["edges"]:
            if e["to"] not in succ[e["from"]]:
                succ[e["from"]].append(e["to"])
        starts = [i for i in ids if self.by_id[i]["kind"] == "start"]
        self.back = _back_edges(ids, succ, starts)
        self.succ = {u: [v for v in succ[u] if (u, v) not in self.back] for u in ids}
        self.pred = {i: [] for i in ids}
        for u in ids:
            for v in self.succ[u]:
                self.pred[v].append(u)
        self.pos, self.used, self.side, self.rows = {}, set(), {}, 0
        for comp in _components(ids, flow["edges"]):
            self._place(comp)

    def _width(self, i):
        return 2 if self.by_id[i]["data"] else 1

    def _topo(self, comp):
        left = {i: len(self.pred[i]) for i in comp}
        order, ready = [], [i for i in comp if not left[i]]
        while ready:
            u = ready.pop(0)
            order.append(u)
            for v in self.succ[u]:
                left[v] -= 1
                if not left[v]:
                    ready.append(v)
        return order

    def _side_boxes(self, comp):
        """A decision's detour or dead end can sit beside it instead of below it."""
        side = {}
        for u in comp:
            outs = self.succ[u]
            if self.by_id[u]["kind"] != "decision" or self.by_id[u]["data"] or len(outs) < 2:
                continue
            fits = [v for v in outs if self.pred[v] == [u] and set(self.succ[v]) <= set(outs)]
            if fits:
                side[u] = fits[-1]
        return side

    def _place(self, comp):
        order = self._topo(comp)
        side = self._side_boxes(comp)
        aside = set(side.values())
        root = next((i for i in comp if self.by_id[i]["kind"] == "start"), order[0])
        far, nxt = {}, {}
        for u in reversed(order):
            far[u], nxt[u] = 1, None
            for v in self.succ[u]:
                if v not in aside and far[v] + 1 > far[u]:
                    far[u], nxt[u] = far[v] + 1, v
        main, u = [], root
        while u is not None:
            main.append(u)
            u = nxt[u]
        side = {u: v for u, v in side.items() if u in main and v not in main}
        layer = {}
        for u in order:
            layer[u] = max([layer[p] + (0 if side.get(p) == u else 1) for p in self.pred[u]] or [0])
        for u in order:  # a second way in belongs just above the box it feeds
            if not self.pred[u] and self.succ[u] and u != root:
                layer[u] = min(layer[v] for v in self.succ[u]) - 1
        self.side.update(side)
        last_main = max(layer[u] for u in main)
        for depth in range(max(layer.values()) + 1):
            here = [u for u in comp if layer[u] == depth]
            top = self.rows
            for u in here:
                if u in main:
                    self._put(u, top, 0)
                    if u in side:
                        self._put(side[u], top, 1)
            first_col = 0 if depth > last_main else 1
            rest = []
            for u in here:
                if u not in self.pos:
                    cols = [self.pos[p][1] for p in self.pred[u]]
                    want = max(first_col, sum(cols) / float(len(cols)) if cols else 1)
                    rest.append((want, len(rest), u))
            for want, _, u in sorted(rest):
                row = top
                while u not in self.pos:
                    size = self._width(u)
                    free = [c for c in range(first_col, COLS - size + 1)
                            if all((row, c + k) not in self.used for k in range(size))]
                    if free:
                        self._put(u, row, min(free, key=lambda c: (abs(c - want), c)))
                    row += 1
            self.rows = max(self.pos[u][0] for u in here) + 1

    def _put(self, u, row, col):
        self.pos[u] = (row, col)
        for k in range(self._width(u)):
            self.used.add((row, col + k))


class _Router:
    """Sends every edge through the space between rows (channels) and columns (gutters).

    Channel c is the space above row c; gutter g is the space right of column g. A track is one
    horizontal line in a channel, a lane one vertical line in a gutter. Lines are only shared by
    edges with the same source ("s"), or the same target ("t"), so a join never looks like a link
    between two unrelated boxes. Positions: column c is 2c and gutter g is 2g+1; channel c is 2c
    and row r is 2r+1.
    """

    def __init__(self, grid, edges):
        self.g, self.edges = grid, edges
        self.cols = max(c for _, c in grid.used) + 1
        self.tracks = [dict() for _ in range(grid.rows + 1)]
        self.lanes = {}
        self.plan = [None] * len(edges)
        self.port = {}                # box -> what its right-hand corner is used for
        self.across = Counter()       # (row, gutter): lines at mid-row crossing the gutter
        self.down = Counter()         # (channel, column): lines passing down the column centre
        for u, (r, c) in grid.pos.items():
            if grid.by_id[u]["data"]:
                self.port[u] = "data"
                self.across[r, c] += 1
        self._short_routes()
        self._right_exits()
        self._next_row()
        self._long_routes()

    def _ends(self, i):
        e = self.edges[i]
        return e["from"], e["to"], self.g.pos[e["from"]], self.g.pos[e["to"]]

    def _todo(self):
        return [i for i, p in enumerate(self.plan) if p is None]

    def _empty(self, row0, row1, col0, col1):
        return not any((r, c) in self.g.used for r in range(row0, row1 + 1) for c in range(col0, col1 + 1))

    def _short_routes(self):
        done = set()
        for i in self._todo():
            u, v, (ru, cu), (rv, cv) = self._ends(i)
            if (u, v) in done:
                continue
            if self.g.side.get(u) == v:
                self.plan[i] = ("side",)
                self.port[u] = "side"
                self.across[ru, cu] += 1
            elif cu == cv and rv > ru and self._empty(ru + 1, rv - 1, cu, cu):
                self.plan[i] = ("straight",)
                for ch in range(ru + 1, rv + 1):
                    self.down[ch, cu] += 1
                if self.edges[i]["label"]:
                    self._track(ru + 1, ("l", i), [2 * cu], label=(i, 1))
            else:
                continue
            done.add((u, v))

    def _drop_ok(self, i):
        _, _, (ru, cu), (rv, cv) = self._ends(i)
        return (cv > cu and rv > ru and self._empty(ru, ru, cu + 1, cv)
                and self._empty(ru + 1, rv - 1, cv, cv))

    def _right_exits(self):
        """One edge per box may leave from the right-hand side."""
        per_box = {}
        for i in self._todo():
            per_box.setdefault(self.edges[i]["from"], []).append(i)
        for u, todo in per_box.items():
            if u in self.port:
                continue
            ru, cu = self.g.pos[u]
            loops = [i for i in todo if self._ends(i)[3][0] <= ru]
            far = [i for i in todo if self._ends(i)[3][0] > ru + 1]
            if self.g.by_id[u]["kind"] == "decision":
                want = [i for i in todo if i in loops or self._ends(i)[3] != (ru + 1, cu)
                        and not (self._ends(i)[3][0] == ru + 1 and self._ends(i)[3][1] < cu)]
            else:
                want = loops or (far if len(far) == 1 else [])
            if not want:
                continue
            i = min(want, key=lambda k: (not self._drop_ok(k), -self._ends(k)[3][1], k))
            if self._drop_ok(i):
                rv, cv = self._ends(i)[3]
                self.plan[i] = ("drop",)
                self.port[u] = "drop"
                for g in range(cu, cv):
                    self.across[ru, g] += 1
                for ch in range(ru + 1, rv + 1):
                    self.down[ch, cv] += 1
            else:
                self.port[u] = i  # a lane; its gutter is chosen in _long_routes

    # tracks ----------------------------------------------------------
    def _track(self, ch, key, xs, up=(), down=(), label=None):
        t = self.tracks[ch].setdefault(key, {"xs": set(), "up": set(), "down": set(), "label": None})
        t["xs"].update(xs)
        t["up"].update(up)
        t["down"].update(down)
        t["label"] = label or t["label"]

    def _above(self, ch):
        """track -> tracks that must be lower, so lines at a column centre don't overlap."""
        ts = self.tracks[ch]
        out = {k: set() for k in ts}
        for a, ta in ts.items():
            for b, tb in ts.items():
                if a != b and (ta["up"] & tb["down"] or (b[0] == "l" and ta["up"] & tb["xs"])
                               or (a[0] == "l" and tb["down"] & ta["xs"])):
                    out[a].add(b)
        return out

    def _order(self, ch):
        """Tracks from top to bottom, or None if the rules contradict each other."""
        ts, below = self.tracks[ch], self._above(ch)
        left = Counter(b for bs in below.values() for b in bs)
        names = {k: n for n, k in enumerate(ts)}

        def rank(k):
            span = max(ts[k]["xs"]) - min(ts[k]["xs"])
            return (k[0] == "t", span if k[0] == "t" else -span, names[k])
        order, ready = [], [k for k in ts if not left[k]]
        while ready:
            k = min(ready, key=rank)
            ready.remove(k)
            order.append(k)
            for b in sorted(below[k], key=rank):
                left[b] -= 1
                if not left[b]:
                    ready.append(b)
        return order if len(order) == len(ts) else None

    def _next_row(self):
        """Edges to the next row need one horizontal line and no lane."""
        todo = []
        for i in self._todo():
            u, v, (ru, cu), (rv, cv) = self._ends(i)
            if rv == ru + 1 and cu != cv and self.port.get(u) != i:
                todo.append(i)
        outs = Counter(self.edges[i]["from"] for i in todo if not self.edges[i]["label"])
        ins = Counter(self.edges[i]["to"] for i in todo if not self.edges[i]["label"])
        for i in todo:
            u, v, (ru, cu), (rv, cv) = self._ends(i)
            label = (i, 1 if cv > cu else -1) if self.edges[i]["label"] else None
            key = ("e", i) if label else ("t", v) if ins[v] >= outs[u] else ("s", u)
            before = {k: dict(t, xs=set(t["xs"]), up=set(t["up"]), down=set(t["down"]))
                      for k, t in self.tracks[rv].items()}
            self._track(rv, key, [2 * cu, 2 * cv], up=[cu], down=[cv], label=label)
            if self._order(rv) is None:
                self.tracks[rv] = before  # takes a lane instead
            else:
                self.plan[i] = ("direct", key)

    def _long_routes(self):
        todo = self._todo()
        outs = Counter(self.edges[i]["from"] for i in todo if not self.edges[i]["label"])
        ins = Counter(self.edges[i]["to"] for i in todo)
        for i in todo:
            u, v, (ru, cu), (rv, cv) = self._ends(i)
            label = self.edges[i]["label"]
            shared = ("t", v) if label or ins[v] >= outs[u] else ("s", u)
            right = self.port.get(u) == i
            if right:
                last = cu
                while last + 1 < self.cols and (ru, last + 1) not in self.g.used:
                    last += 1
                choices = range(cu, last + 1)
            else:
                choices = range(self.cols)
            if shared in self.lanes:
                g = self.lanes[shared]["g"]
                if g not in choices:
                    right = False
            else:
                g = min(choices, key=lambda k: (self._cost(k, ru, cu, rv, cv, right), k))
            lane = self.lanes.setdefault(shared, {"g": g, "lo": 2 * rv, "hi": 2 * rv})
            start = 2 * ru + 1 if right else 2 * ru + 2
            for y in (start, 2 * rv):
                lane["lo"], lane["hi"] = min(lane["lo"], y), max(lane["hi"], y)
            out_key = None
            if right:
                for k in range(cu, g):
                    self.across[ru, k] += 1
            else:
                out_key = ("e", i) if label else ("s", u)
                self._track(ru + 1, out_key, [2 * cu, 2 * g + 1], up=[cu],
                            label=(i, 1 if g >= cu else -1) if label else None)
            self._track(rv, ("t", v), [2 * g + 1, 2 * cv], down=[cv])
            self.plan[i] = ("lane", out_key, shared)

    def _cost(self, g, ru, cu, rv, cv, right):
        x = 2 * g + 1
        cost = abs(x - 2 * cu) + abs(x - 2 * cv)
        rows = range(ru + 1, rv) if rv > ru else range(rv, ru if right else ru + 1)
        cost += 1.5 * sum(self.across[r, g] for r in rows)
        for col, ch in ((cu, None if right else ru + 1), (cv, rv)):
            a, b = sorted((2 * col, x))
            cost += sum(self.down[ch, c] for c in range(self.cols) if a < 2 * c < b)
        return cost + .25 * sum(k["g"] == g for k in self.lanes.values())

    def levels(self, ch):
        """Give each track a level so that tracks on one level don't touch."""
        ts, below = self.tracks[ch], self._above(ch)
        level, taken = {}, []
        for k in self._order(ch):
            lo, hi = min(ts[k]["xs"]), max(ts[k]["xs"])
            n = max([level[a] + 1 for a in level if k in below[a]] or [0])
            while any(m == n and lo <= h and a <= hi for m, a, h in taken):
                n += 1
            level[k] = n
            taken.append((n, lo, hi))
        return level

    def lane_slots(self, g):
        """Give each lane in a gutter its own place, short ones nearest the boxes."""
        mine = sorted((v["hi"] - v["lo"], n, k) for n, (k, v) in enumerate(self.lanes.items()) if v["g"] == g)
        slot, taken = {}, []
        for _, _, k in mine:
            lo, hi = self.lanes[k]["lo"], self.lanes[k]["hi"]
            n = 0
            while any(m == n and lo <= h and a <= hi for m, a, h in taken):
                n += 1
            slot[k] = n
            taken.append((n, lo, hi))
        return slot


def _tidy(points):
    """Drop repeated points and points in the middle of a straight line."""
    out = []
    for p in points:
        if out and out[-1] == p:
            continue
        if len(out) > 1 and (out[-2][0] == out[-1][0] == p[0] or out[-2][1] == out[-1][1] == p[1]):
            out[-1] = p
        else:
            out.append(p)
    return out


def layout(flow):
    """Work out where everything goes. `flow` comes from validate()."""
    edges = flow["edges"]
    grid = _Grid(flow)
    rt = _Router(grid, edges)
    texts, size, stores = {}, {}, {}
    for b in flow["boxes"]:
        w = WIDTHS[grid.pos[b["id"]][1]]
        texts[b["id"]], h = _box_text(b, w)
        size[b["id"]] = (w, h)
        if b["data"]:
            sw = WIDTHS[grid.pos[b["id"]][1] + 1]
            stores[b["id"]] = [(d["name"],) + _store_text(d, sw) for d in b["data"]]
    lines, label_w = {}, {}
    for i, e in enumerate(edges):
        if e["label"]:
            lines[i] = wrap(e["label"], LABEL_ROOM, LABEL[0])
            label_w[i] = max(text_width(s, LABEL[0]) for s in lines[i])

    # labels of edges that leave on the right sit in the gutter, left of its lanes
    beside = {}
    for i, p in enumerate(rt.plan):
        if i in lines and (p[0] in ("side", "drop") or (p[0] == "lane" and p[1] is None)):
            beside.setdefault(grid.pos[edges[i]["from"]][1], []).append(i)

    # columns
    col_x, lane_x, x = [], {}, LEFT
    for c in range(rt.cols):
        col_x.append(x)
        x += WIDTHS[c]
        slots = rt.lane_slots(c)
        room = max([label_w[i] for i in beside.get(c, [])] or [0])
        start = x + (room + 22 if room else 18)
        for k, n in slots.items():
            lane_x[k] = round(start + 12 * n, 1)
        used = (room + 14 if room else 0) + (18 + 12 * (max(slots.values()) + 1) if slots else 0)
        x += max(60, used + 30) if c < rt.cols - 1 else used + 6
        x = round(x, 1)
    width = x

    # rows
    row_h = [0] * grid.rows
    for u, (r, _) in grid.pos.items():
        stack = sum(s[2] + STORE_GAP for s in stores.get(u, [])) - STORE_GAP
        row_h[r] = max(row_h[r], size[u][1], stack)
    for ids in beside.values():
        for i in ids:
            r = grid.pos[edges[i]["from"]][0]
            row_h[r] = max(row_h[r], 2 * (len(lines[i]) * LABEL[1] + 8))
    mid, track_y, label_at, y = [], {}, {}, 0
    for ch in range(grid.rows + 1):
        level = rt.levels(ch)
        heights = [14] * (max(level.values()) + 1 if level else 0)
        for k, n in level.items():
            lab = rt.tracks[ch][k]["label"]
            if lab:
                heights[n] = max(heights[n], len(lines[lab[0]]) * LABEL[1] + 9)
        ends = []
        for h in heights:
            ends.append((ends[-1] if ends else y + 16) + h)
        for k, n in level.items():
            track_y[ch, k] = ends[n]
            lab = rt.tracks[ch][k]["label"]
            if lab:
                label_at[lab[0]] = (ends[n], lab[1])
        edge_room = 14 if ch == 0 else 24 if ch == grid.rows else 46
        y = max(y + edge_room, ends[-1] + (12 if ch == grid.rows else 28)) if ends else y + edge_room
        if ch < grid.rows:
            mid.append(y + row_h[ch] / 2.0)
            y += row_h[ch]
    height = y

    rects, placed = {}, []
    for b in flow["boxes"]:
        r, c = grid.pos[b["id"]]
        w, h = size[b["id"]]
        box = rects[b["id"]] = Rect(col_x[c], mid[r] - h / 2.0, w, h)
        mine = stores.get(b["id"], [])
        sy = mid[r] - (sum(s[2] + STORE_GAP for s in mine) - STORE_GAP) / 2.0
        for j, (name, sub, sh) in enumerate(mine):
            at = Rect(col_x[c + 1], sy, WIDTHS[c + 1], sh)
            fork = at.x - 19
            link = _tidy([(box.x + w, mid[r]), (fork, mid[r]), (fork, sy + sh / 2.0), (at.x, sy + sh / 2.0)])
            placed.append(Store(b["id"], j, at, link, name, sub))
            sy += sh + STORE_GAP

    routes = []
    for i, e in enumerate(edges):
        a, b, p = rects[e["from"]], rects[e["to"]], rt.plan[i]
        ax, bx = a.x + a.w / 2.0, b.x + b.w / 2.0
        ay = a.y + a.h / 2.0
        rv = grid.pos[e["to"]][0]
        if p[0] == "side":
            pts = [(a.x + a.w, ay), (b.x, ay)]
        elif p[0] == "straight":
            pts = [(ax, a.y + a.h), (bx, b.y)]
        elif p[0] == "drop":
            pts = [(a.x + a.w, ay), (bx, ay), (bx, b.y)]
        elif p[0] == "direct":
            ty = track_y[rv, p[1]]
            pts = [(ax, a.y + a.h), (ax, ty), (bx, ty), (bx, b.y)]
        else:
            lx, ty = lane_x[p[2]], track_y[rv, ("t", e["to"])]
            if p[1] is None:
                pts = [(a.x + a.w, ay), (lx, ay)]
            else:
                sy = track_y[grid.pos[e["from"]][0] + 1, p[1]]
                pts = [(ax, a.y + a.h), (ax, sy), (lx, sy)]
            pts += [(lx, ty), (bx, ty), (bx, b.y)]
        label, align = None, 1
        if i in lines:
            h = len(lines[i]) * LABEL[1]
            if i in label_at:
                bottom, align = label_at[i]
                lx = ax + 9 if align > 0 else ax - 9 - label_w[i]
                label = Rect(lx, bottom - h - 4, label_w[i], h)
            else:
                label = Rect(a.x + a.w + 9, ay - h - 4, label_w[i], h)
        routes.append(Route(e["from"], e["to"], _tidy(pts), label, lines.get(i, []), align))
    return Layout(width, height, rects, placed, routes, texts)


# -- drawing shared by the page and the picture -------------------------
def _n(v):
    """Short, stable number: 12, 12.5."""
    s = "%.1f" % v
    return s[:-2] if s.endswith(".0") else s


def _esc(s):
    return html.escape(s, quote=True)


def _line(points):
    """Path with small rounded corners, so a join reads as a turn and a crossing as a cross."""
    d = ["M%s %s" % (_n(points[0][0]), _n(points[0][1]))]
    for a, b, c in zip(points, points[1:], points[2:]):
        la, lc = abs(b[0] - a[0]) + abs(b[1] - a[1]), abs(c[0] - b[0]) + abs(c[1] - b[1])
        r = min(7.0, la / 2.0, lc / 2.0)
        p = [b[k] + (a[k] - b[k]) * r / la for k in (0, 1)]
        q = [b[k] + (c[k] - b[k]) * r / lc for k in (0, 1)]
        d.append("L%s %sQ%s %s %s %s" % tuple(_n(v) for v in (p[0], p[1], b[0], b[1], q[0], q[1])))
    (px, py), (x, y) = points[-2:]
    dx, dy = (x > px) - (x < px), (y > py) - (y < py)
    d.append("L%s %s" % (_n(x - 7 * dx), _n(y - 7 * dy)))
    head = [(x - dx, y - dy), (x - 9 * dx - 4.5 * dy, y - 9 * dy - 4.5 * dx),
            (x - 9 * dx + 4.5 * dy, y - 9 * dy + 4.5 * dx)]
    return "".join(d), " ".join("%s,%s" % (_n(a), _n(b)) for a, b in head)


def _decision_points(r, pad):
    flat = 0 if pad >= 52 else r.w / 2.0 - 30
    cx, cy = r.x + r.w / 2.0, r.y + r.h / 2.0
    pts = [(cx - flat, r.y), (cx + flat, r.y), (r.x + r.w, cy), (cx + flat, r.y + r.h),
           (cx - flat, r.y + r.h), (r.x, cy)]
    if not flat:
        pts = [pts[0], pts[2], pts[3], pts[5]]
    return " ".join("%s,%s" % (_n(a), _n(b)) for a, b in pts)


def _cylinder(r):
    rx, ry = r.w / 2.0, 8
    body = "M%s %sV%sA%s %d 0 0 0 %s %sV%s" % (
        _n(r.x), _n(r.y + ry), _n(r.y + r.h - ry), _n(rx), ry, _n(r.x + r.w), _n(r.y + r.h - ry), _n(r.y + ry))
    return body, (_n(r.x + rx), _n(r.y + ry), _n(rx), ry)


def _svg_text(x, y, s, attrs):
    return '<text x="%s" y="%s"%s>%s</text>' % (_n(x), _n(y), attrs, _esc(s))


def _legend(flow):
    used = {b["mark"] for b in flow["boxes"]}
    names = {"new": "New", "changed": "Changes", "removed": "Removed",
             "check": "Check this: unchanged, but fed by a box that changes", "": "Works as it does today"}
    if used == {""}:
        return []
    return [(m, names[m]) for m in ("new", "changed", "removed", "check", "") if m in used]


# -- the page ----------------------------------------------------------
_LIGHT = ("--bg:#fff;--ink:#12201f;--dim:#4b5c5a;--ac:#0b6e69;--soft:#e3f3f0;--line:#8fa5a2;--chg:#fff1d6;"
          "--chgl:#a86500;--rem:#fbe9e7;--reml:#b3261e;--btn:#0b6e69;--btnt:#fff")
_DARK = ("--bg:#0e1514;--ink:#e6efed;--dim:#a3b5b2;--ac:#5fd0c6;--soft:#143330;--line:#58706c;--chg:#3a2c10;"
         "--chgl:#e0a23a;--rem:#3b1a18;--reml:#ff9a90;--btn:#5fd0c6;--btnt:#0e1514")
_CSS = """
:root{color-scheme:light;%s}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;%s}}
:root[data-theme="light"]{color-scheme:light;%s}
:root[data-theme="dark"]{color-scheme:dark;%s}
""" % (_LIGHT, _DARK, _LIGHT, _DARK) + """*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);-webkit-text-size-adjust:100%;
font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{background:#0b5a56;color:#fff;padding:24px max(16px,calc((100% - 1300px)/2))}
h1{font-size:clamp(25px,4vw,38px);line-height:1.12;letter-spacing:-.02em;margin:0 0 6px;overflow-wrap:anywhere}
header p{margin:0;overflow-wrap:anywhere}
section{max-width:1332px;margin:0 auto;padding:28px 16px 0}
h2{font-size:clamp(20px,3vw,27px);line-height:1.2;letter-spacing:-.015em;margin:0 0 12px;overflow-wrap:anywhere}
.key{display:flex;flex-wrap:wrap;gap:6px 18px;list-style:none;margin:0 0 14px;padding:0;font-size:14px;color:var(--dim)}
.key li{display:flex;align-items:center;gap:7px}
:where(.key span){flex:none;width:22px;height:15px;border-radius:4px;border:1.5px solid var(--line);background:var(--bg)}
.hint{display:none;margin:0 0 10px;font-size:14px;color:var(--dim)}
.scroll{overflow-x:auto}
.cv{position:relative;margin:0 auto}
svg{display:block}.cv>svg{position:absolute;left:0;top:0}
.sq{margin:0 auto}
.n{position:absolute;display:flex;flex-direction:column;justify-content:center;border:1.5px solid var(--line);
border-radius:10px;background:var(--bg);overflow-wrap:anywhere}
.n p{margin:0}
.t{font-weight:700;font-size:15.5px;line-height:20px}
.x{font-size:14px;line-height:19px;padding-top:3px}
.c{font-size:12.5px;line-height:17px;padding-top:4px;color:var(--dim)}
code{font:12.5px/17px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.t b{display:inline-block;background:var(--ink);color:var(--bg);border-radius:5px;padding:0 6px;margin-right:6px;
font-size:13px;line-height:18px}
.tag{position:absolute;top:-11px;right:12px;height:20px;background:var(--bg);border:1.5px solid currentColor;
border-radius:20px;padding:0 9px;font-size:12.5px;line-height:17px;font-weight:700;white-space:nowrap;color:var(--dim)}
.new{background:var(--soft);border-color:var(--ac)}.new .tag{color:var(--ac)}
.changed{background:var(--chg);border-color:var(--chgl)}.changed .tag,.check .tag{color:var(--chgl)}
.check{border:1.5px dashed var(--chgl)}
.removed{background:var(--rem);border:1.5px dashed var(--reml)}.removed .tag{color:var(--reml)}
.removed .t span:not(.tag){text-decoration:line-through}
.pill{border-radius:23px;text-align:center}
.n.d,.n.store{background:none;border:0;text-align:center}
.d .no{line-height:20px;height:24px}.d .no b{margin:0}
.d .tag{position:static;display:inline-block;margin-left:6px;vertical-align:top}
.store{padding:16px 12px 4px}
.store .t{font-size:14.5px;line-height:19px}.store .x{font-size:13px;line-height:17px;padding:0}
.sh{fill:var(--bg);stroke:var(--line);stroke-width:1.5}
.sh.new{fill:var(--soft);stroke:var(--ac)}.sh.changed{fill:var(--chg);stroke:var(--chgl)}
.sh.check{stroke:var(--chgl);stroke-dasharray:4 3}
.sh.removed{fill:var(--rem);stroke:var(--reml);stroke-dasharray:4 3}
.e{fill:none;stroke:var(--ink);stroke-width:1.6}.ds{stroke-dasharray:5 4}.ah{fill:var(--ink)}
svg text{fill:var(--ink);font-size:13px;paint-order:stroke;stroke:var(--bg);stroke-width:4px;stroke-linejoin:round}
svg .h{font-weight:700;stroke:none}.life{stroke:var(--line);stroke-dasharray:3 4}
.hd{fill:var(--soft);stroke:var(--ac)}
footer{height:56px}
.cb{position:absolute;right:12px;bottom:-12px;z-index:2;height:24px;padding:0 9px;border:1.5px solid var(--line);
border-radius:20px;background:var(--bg);color:var(--dim);font:600 12px/20px inherit;font-family:inherit;cursor:pointer}
.cb.on,.bar button,.pan button{background:var(--btn);border-color:var(--btn);color:var(--btnt)}
.cb:hover{border-color:var(--ink);color:var(--ink)}.cb.on:hover{color:var(--btnt)}
button:focus-visible,textarea:focus-visible,.scroll:focus-visible{outline:3px solid var(--ac);outline-offset:2px}
.pan{position:absolute;z-index:5;width:270px;padding:10px;border:1.5px solid var(--ac);border-radius:10px;
background:var(--bg);box-shadow:0 8px 24px rgba(0,0,0,.28)}
.pan label{display:block;font-size:13px;font-weight:700;margin-bottom:6px;overflow-wrap:anywhere}
textarea{display:block;width:100%;height:84px;padding:7px 9px;border:1.5px solid var(--line);border-radius:7px;
background:var(--bg);color:var(--ink);font:16px/1.35 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;resize:vertical}
.pan button,.bar button{border:0;border-radius:8px;font:600 14px/20px system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
padding:8px 14px;cursor:pointer}.pan button{margin-top:8px}
.bar{position:fixed;left:0;right:0;bottom:0;z-index:9;display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;
padding:10px max(16px,calc((100% - 1300px)/2));background:var(--bg);border-top:1.5px solid var(--line);font-size:14px}
.bar p{margin:0;flex:1 1 150px;color:var(--dim)}.bar textarea{height:110px}
.local footer{height:130px}
"""

_JS = """
(function () {
  'use strict';
  var host = location.hostname;
  if (location.protocol !== 'file:' && host !== 'localhost' && host !== '127.0.0.1' && host !== '[::1]') return;
  var key = 'tlmforge-flow-comments:' + document.body.getAttribute('data-feature');
  var notes = new Map(), open = null, kept = true;
  try {
    var saved = JSON.parse(localStorage.getItem(key));
    if (Array.isArray(saved)) saved.forEach(function (p) {
      if (Array.isArray(p) && typeof p[0] === 'string' && typeof p[1] === 'string') notes.set(p[0], p[1]);
    });
  } catch (e) { /* broken or no storage: start empty */ }
  function save() {
    try { localStorage.setItem(key, JSON.stringify(Array.from(notes))); kept = true; } catch (e) { kept = false; }
  }
  function make(tag, cls, text) {
    var el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text) el.textContent = text;
    return el;
  }
  var cv = document.querySelector('.cv');
  var boxes = Array.from(document.querySelectorAll('[data-box]')).map(function (el) {
    return { el: el, id: el.getAttribute('data-box'), n: Number(el.getAttribute('data-n')),
      title: el.querySelector('.t span:not(.tag)').textContent };
  }).sort(function (a, b) { return a.n - b.n; });
  function text(b) { return (notes.get(b.id) || '').replace(/\\s+/g, ' ').trim(); }
  function written() { return boxes.filter(text); }

  document.documentElement.classList.add('local');
  cv.style.minHeight = '215px';
  var pan = make('div', 'pan'), lab = make('label'), field = make('textarea'), done = make('button', '', 'Done');
  field.id = 'comment-field'; lab.htmlFor = field.id; field.maxLength = 4000; done.type = 'button'; pan.hidden = true;
  pan.append(lab, field, done);
  cv.append(pan);
  var bar = make('div', 'bar'), copy = make('button', '', 'Copy my comments'), say = make('p'), out = make('textarea');
  copy.type = 'button'; say.setAttribute('role', 'status'); out.readOnly = true; out.hidden = true;
  out.setAttribute('aria-label', 'Your comments, to copy by hand');
  bar.append(copy, say, out);
  document.body.append(bar);

  function refresh(message) {
    var n = written().length;
    boxes.forEach(function (b) {
      var has = !!text(b);
      b.btn.classList.toggle('on', has);
      b.btn.textContent = has ? 'Commented' : 'Comment';
    });
    say.textContent = message || (n ? n + (n === 1 ? ' comment' : ' comments') + (kept ? ', saved in this browser.' : '. Copy before you close this page.')
      : 'Press Comment on any box, then paste your comments into chat.');
  }
  function close() {
    if (!open) return;
    open.btn.setAttribute('aria-expanded', 'false');
    open.btn.focus();
    open = null;
    pan.hidden = true;
  }
  function show(b) {
    if (open) open.btn.setAttribute('aria-expanded', 'false');
    open = b;
    b.btn.setAttribute('aria-expanded', 'true');
    lab.textContent = 'Box ' + b.n + ' (' + b.title + ')';
    field.value = notes.get(b.id) || '';
    pan.hidden = false;
    pan.style.left = Math.max(0, Math.min(b.el.offsetLeft, cv.offsetWidth - pan.offsetWidth)) + 'px';
    pan.style.top = Math.max(0, Math.min(b.el.offsetTop, cv.offsetHeight - pan.offsetHeight - 4)) + 'px';
    field.focus();
  }
  boxes.forEach(function (b) {
    b.btn = make('button', 'cb');
    b.btn.type = 'button';
    b.btn.setAttribute('aria-expanded', 'false');
    b.btn.title = 'Comment on box ' + b.n;
    b.btn.addEventListener('click', function () { if (open === b) close(); else show(b); });
    b.el.append(b.btn);
  });
  field.addEventListener('input', function () {
    if (field.value.trim()) notes.set(open.id, field.value); else notes.delete(open.id);
    out.hidden = true;
    save();
    refresh();
  });
  done.addEventListener('click', close);
  pan.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
  copy.addEventListener('click', function () {
    var list = written();
    if (!list.length) { refresh('No comments yet. Press Comment on any box.'); return; }
    var all = list.map(function (b) { return 'Box ' + b.n + ' (' + b.title + '): ' + text(b); }).join('\\n');
    function manual() {
      out.value = all;
      out.hidden = false;
      out.focus();
      out.select();
      refresh('The browser didn\\u2019t allow copying. Copy the text below yourself.');
    }
    if (!navigator.clipboard || !navigator.clipboard.writeText) { manual(); return; }
    navigator.clipboard.writeText(all).then(function () {
      out.hidden = true;
      refresh('Copied. Paste into chat.');
    }, manual);
  });
  refresh();
})();
"""


def _place(r):
    return "left:%spx;top:%spx;width:%spx;height:%spx" % (_n(r.x), _n(r.y), _n(r.w), _n(r.h))


def _box_html(b, r, t):
    mark = b["mark"]
    tag = '<span class="tag">%s</span>' % MARKS[mark] if mark else ""
    title = "<span>%s</span>" % _esc(b["title"])
    cls = "n"
    if b["kind"] == "decision":
        cls += " d" + (" removed" if mark == "removed" else "")
        mark_cls = {"new": " new", "changed": " changed", "check": " check"}.get(mark, "")
        cls += mark_cls
        head = '<p class="t no"><b>%d</b>%s</p><p class="t">%s</p>' % (b["n"], tag, title)
    else:
        cls += (" " + mark if mark else "") + (" pill" if b["kind"] in ("start", "end") else "")
        head = '%s<p class="t"><b>%d</b>%s</p>' % (tag, b["n"], title)
    if b["text"]:
        head += '<p class="x">%s</p>' % _esc(b["text"])
    if b["code"]:
        head += '<p class="c"><code>%s</code></p>' % _esc(b["code"]).replace("/", "/<wbr>")
    # the border is inside the box, so take it off the padding
    pad = t.pad - (0 if b["kind"] == "decision" else 1.5)
    return '<div class="%s" data-box="%s" data-n="%d" style="%s;padding:0 %spx">%s</div>' % (
        cls, _esc(b["id"]), b["n"], _place(r), _n(pad), head)


def _chart_html(flow, lay):
    num = {b["id"]: b["n"] for b in flow["boxes"]}
    art = []
    for s in lay.stores:
        body, (cx, cy, rx, ry) = _cylinder(s.rect)
        art.append('<path class="sh" d="%s"/><ellipse class="sh" cx="%s" cy="%s" rx="%s" ry="%s"/>'
                   % (body, cx, cy, rx, ry))
    for b in flow["boxes"]:
        if b["kind"] == "decision":
            art.append('<polygon class="sh %s" points="%s"/>' % (
                b["mark"], _decision_points(lay.boxes[b["id"]], lay.text[b["id"]].pad)))
    for pts in [s.link for s in lay.stores] + [e.points for e in lay.edges]:
        d, head = _line(pts)
        art.append('<path class="e" d="%s"/><polygon class="ah" points="%s"/>' % (d, head))
    for e in lay.edges:
        if e.label:
            art.extend(_label_svg(e, ""))
    said = ["%d to %d%s" % (num[e["from"]], num[e["to"]], " (%s)" % e["label"] if e["label"] else "")
            for e in flow["edges"]]
    w, h = _n(lay.width), _n(lay.height)
    out = ['<svg viewBox="0 0 %s %s" width="%s" height="%s" role="img" aria-label="%s">%s</svg>' % (
        w, h, w, h, _esc("Arrows: " + "; ".join(said) if said else "No arrows"), "".join(art))]
    for b in flow["boxes"]:
        out.append(_box_html(b, lay.boxes[b["id"]], lay.text[b["id"]]))
        for s in lay.stores:
            if s.box == b["id"]:
                out.append('<div class="n store" data-store="%s" style="%s"><p class="t">%s</p>'
                           '<p class="x">%s</p></div>' % (_esc(s.box), _place(s.rect), _esc(s.name), _esc(s.sub)))
    return '<div class="cv" style="width:%spx;height:%spx">%s</div>' % (w, h, "\n".join(out))


def _label_svg(e, attrs):
    x = e.label.x if e.align > 0 else e.label.x + e.label.w
    if e.align < 0:
        attrs += ' text-anchor="end"'
    return [_svg_text(x, e.label.y + 12.5 + n * LABEL[1], s, attrs) for n, s in enumerate(e.lines)]


def _sequence_html(seq):
    pitch, half = 172, 77
    heads = [wrap(a, 2 * half - 16, 13, bold=True) for a in seq["actors"]]
    top = 16 + 17 * max(len(h) for h in heads)
    last = len(heads) - 1
    width = pitch * len(heads) + (120 if any(m["from"] == m["to"] == last for m in seq["messages"]) else 0)
    y, art = top + 14, []
    for m in seq["messages"]:
        a, b = (pitch * k + pitch / 2.0 for k in (m["from"], m["to"]))
        dash = " ds" if m["reply"] else ""
        if a == b:
            lines = wrap(m["text"], pitch - 48, 13)
            h = max(20, 16 * len(lines))
            y += 10
            pts = [(a, y), (a + 26, y), (a + 26, y + h), (a, y + h)]
            words = [_svg_text(a + 34, y + h / 2.0 - 8 * len(lines) + 12.5 + 16 * n, s, "")
                     for n, s in enumerate(lines)]
            y += h + 10
        else:
            lines = wrap(m["text"], abs(a - b) - 26, 13)
            y += 16 * len(lines) + 12
            pts = [(a, y), (b, y)]
            words = [_svg_text((a + b) / 2.0, y - 7 - 16 * (len(lines) - 1 - n), s, ' text-anchor="middle"')
                     for n, s in enumerate(lines)]
            y += 8
        d, head = _line(pts)
        art.append('<path class="e%s" d="%s"/><polygon class="ah" points="%s"/>%s' % (dash, d, head, "".join(words)))
    y += 16
    front = []
    for k, lines in enumerate(heads):
        x = pitch * k + pitch / 2.0
        front.append('<line class="life" x1="%s" y1="%d" x2="%s" y2="%s"/>' % (_n(x), top, _n(x), _n(y)))
        front.append('<rect class="hd" x="%s" y="1" width="%d" height="%d" rx="8"/>' % (_n(x - half), 2 * half, top - 2))
        front.extend(_svg_text(x, top / 2.0 - 8.5 * len(lines) + 13 + 17 * n, s, ' class="h" text-anchor="middle"')
                     for n, s in enumerate(lines))
    return ('<section><h2>%s</h2><div class="scroll" tabindex="0" role="region" aria-label="%s">'
            '<svg class="sq" viewBox="0 0 %d %s" width="%d" height="%s" role="img" aria-label="%s">%s</svg></div></section>'
            % (_esc(seq["title"]), _esc(seq["title"]), width, _n(y), width, _n(y),
               _esc("Sequence: " + seq["title"]), "".join(front + art)))


_SCENARIO_CSS = """.scs{list-style:none;margin:0;padding:0;max-width:75ch}
.sc{padding:10px 0;border-top:1.5px solid var(--line);overflow-wrap:anywhere}.sc p{margin:0}
.sc b{display:inline-block;margin-right:8px;padding:0 9px;border:1.5px solid currentColor;border-radius:20px;
font-size:12.5px;line-height:19px;color:var(--dim)}.sc .passing{color:var(--ac)}.sc .failing{color:var(--reml)}
"""


def _scenarios_html(items):
    rows = "".join('<li class="sc"><p><b class="%s">%s</b>%s</p><p>Expected: %s</p></li>'
                   % (s["state"], STATES[s["state"]], _esc(s["when"]), _esc(s["expect"])) for s in items)
    return '<section><h2>What is tested</h2><ul class="scs">%s</ul></section>' % rows


def render_html(flow, map_part=("", "", "")):
    """`map_part`: CSS, HTML and script of the architecture map, shown first (see arch_map.py)."""
    lay = layout(flow)
    css = _CSS + (_SCENARIO_CSS if flow["scenarios"] else "") + "@media(max-width:%dpx){.hint{display:block}}\n" % (lay.width + 32)
    key = "".join('<li><span class="%s"></span>%s</li>' % (m, _esc(name)) for m, name in _legend(flow))
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>%s</title><style>%s</style></head>\n"
        '<body data-feature="%s"><header><h1>%s</h1><p>%s, design v%d</p></header>\n<main>%s'
        '<section><h2>Flowchart</h2><ul class="key">%s</ul>'
        '<p class="hint">Swipe the chart sideways to see all of it.</p>'
        '<div class="scroll" tabindex="0" role="region" aria-label="Flowchart">%s</div></section>\n%s'
        "</main><footer></footer><script>%s</script></body></html>\n"
        % (_esc(flow["title"]), css + map_part[0], _esc(flow["feature"]), _esc(flow["title"]), _esc(flow["feature"]),
           flow["version"], map_part[1], key, _chart_html(flow, lay),
           "\n".join([_sequence_html(s) for s in flow["sequences"]]
                     + ([_scenarios_html(flow["scenarios"])] if flow["scenarios"] else [])), map_part[2] + _JS))


# -- the picture -------------------------------------------------------
# GitHub shows it as an image: no page styles reach it, so colours are written out, with a white
# background of its own that reads on GitHub's light and dark pages.
_INK, _DIM = "#12201f", "#4b5c5a"
_PAINT = {"": ("#ffffff", "#8fa5a2", _DIM), "new": ("#e3f3f0", "#0b6e69", "#0b6e69"),
          "changed": ("#fff1d6", "#a86500", "#8a5300"), "check": ("#ffffff", "#a86500", "#8a5300"),
          "removed": ("#fbe9e7", "#b3261e", "#b3261e")}
_FONT = "Helvetica Neue,Helvetica,Arial,Liberation Sans,sans-serif"
_MONO = "Menlo,Consolas,Liberation Mono,monospace"


def _shape_attrs(mark):
    fill, line, _ = _PAINT[mark]
    dash = ' stroke-dasharray="4 3"' if mark in ("check", "removed") else ""
    return 'fill="%s" stroke="%s" stroke-width="1.5"%s' % (fill, line, dash)


def _font(size, bold=False, fill=_INK, anchor="", mono=False):
    return ' font-size="%s"%s fill="%s"%s%s' % (
        _n(size), ' font-weight="700"' if bold else "", fill,
        ' text-anchor="%s"' % anchor if anchor else "", ' font-family="%s"' % _MONO if mono else "")


def _pill_svg(x, y, mark):
    """The New / Changes tag with its top left corner at x, y. Returns (svg, width)."""
    w = text_width(MARKS[mark], 12, bold=True) + 18
    colour = _PAINT[mark][2]
    return ('<rect x="%s" y="%s" width="%s" height="20" rx="10" fill="#ffffff" stroke="%s" stroke-width="1.5"/>'
            % (_n(x), _n(y), _n(w), colour)
            + _svg_text(x + w / 2, y + 14.2, MARKS[mark], _font(12, True, colour, "middle"))), w


def _chip_svg(x, y, t, n):
    return ('<rect x="%s" y="%s" width="%d" height="18" rx="5" fill="%s"/>' % (_n(x), _n(y), t.chip, _INK)
            + _svg_text(x + t.chip / 2.0, y + 13.6, str(n), _font(13, True, "#ffffff", "middle")))


def _box_svg(b, r, t):
    out = []
    centre = b["kind"] != "step"
    cx = r.x + r.w / 2.0
    x, anchor = (cx, "middle") if centre else (r.x + t.pad, "")
    y = r.y + (r.h - _text_height(t[:3])) / 2.0
    if b["kind"] == "decision":
        out.append('<polygon points="%s" %s/>' % (_decision_points(r, t.pad), _shape_attrs(b["mark"])))
        y -= 12
        pill, w = _pill_svg(0, 0, b["mark"]) if b["mark"] else ("", 0)
        left = cx - (t.chip + (w + 6 if w else 0)) / 2.0
        out.append(_chip_svg(left, y + 1, t, b["n"]))
        if w:
            out.append(_pill_svg(left + t.chip + 6, y, b["mark"])[0])
        y += 24
    else:
        out.append('<rect x="%s" y="%s" width="%s" height="%s" rx="%d" %s/>' % (
            _n(r.x), _n(r.y), _n(r.w), _n(r.h), 23 if centre else 10, _shape_attrs(b["mark"])))
        if b["mark"]:
            w = _pill_svg(0, 0, b["mark"])[1]
            out.append(_pill_svg(r.x + r.w - 12 - w, r.y - 10, b["mark"])[0])
    strike = ' text-decoration="line-through"' if b["mark"] == "removed" else ""
    for n, s in enumerate(t.title):
        shift = 0
        if n == 0 and b["kind"] != "decision":
            shift = t.chip + 6
            # Helvetica bold as drawn, without the safety margin, so the pair looks centred
            left = cx - (shift + text_width(s, TITLE[0], bold=True) / 1.08) / 2 if centre else x
            out.append(_chip_svg(left, y + 1, t, b["n"]))
            if s:
                out.append(_svg_text(left + shift, y + 15, s, _font(TITLE[0], True) + strike))
        elif s:
            out.append(_svg_text(x, y + 15, s, _font(TITLE[0], True, anchor=anchor) + strike))
        y += TITLE[1]
    y += 3 if t.text else 0
    for s in t.text:
        out.append(_svg_text(x, y + 14, s, _font(TEXT[0], anchor=anchor)))
        y += TEXT[1]
    y += 4 if t.code else 0
    for s in t.code:
        out.append(_svg_text(x, y + 12.5, s, _font(CODE[0], fill=_DIM, anchor=anchor, mono=True)))
        y += CODE[1]
    return "".join(out)


def _store_svg(s):
    r = s.rect
    body, (cx, cy, rx, ry) = _cylinder(r)
    paint = _shape_attrs("")
    out = ['<path d="%s" %s/><ellipse cx="%s" cy="%s" rx="%s" ry="%s" %s/>' % (body, paint, cx, cy, rx, ry, paint)]
    y = r.y + 22
    for text, (size, step), bold in ((s.name, STORE_NAME, True), (s.sub, STORE_SUB, False)):
        for line in wrap(text, r.w - 24, size, bold=bold):
            out.append(_svg_text(r.x + r.w / 2.0, y + step - 5, line, _font(size, bold, anchor="middle")))
            y += step
    return "".join(out)



def render_svg(flow):
    lay = layout(flow)
    margin = 20
    width = max(lay.width + 2 * margin, 420)
    out, y = [], 22
    for s in wrap(flow["title"], width - 2 * margin, 22, bold=True):
        out.append(_svg_text(margin, y + 20, s, _font(22, True)))
        y += 28
    for s in wrap("%s, design v%d" % (flow["feature"], flow["version"]), width - 2 * margin, 14):
        out.append(_svg_text(margin, y + 14, s, _font(14, fill=_DIM)))
        y += 20
    x = margin
    y += 10
    for mark, name in _legend(flow):
        w = 29 + text_width(name, 13)
        if x > margin and x + w > width - margin:
            x, y = margin, y + 22
        out.append('<rect x="%s" y="%s" width="22" height="15" rx="4" %s/>' % (_n(x), _n(y), _shape_attrs(mark)))
        out.append(_svg_text(x + 29, y + 12, name, _font(13, fill=_DIM)))
        x += w + 16
    y += 28
    left = (width - lay.width) / 2.0
    out.append('<g transform="translate(%s %s)">' % (_n(left), _n(y)))
    for pts in [s.link for s in lay.stores] + [e.points for e in lay.edges]:
        d, head = _line(pts)
        out.append('<path d="%s" fill="none" stroke="%s" stroke-width="1.6"/><polygon points="%s" fill="%s"/>'
                   % (d, _INK, head, _INK))
    halo = _font(LABEL[0]) + ' stroke="#ffffff" stroke-width="4" stroke-linejoin="round" paint-order="stroke"'
    for e in lay.edges:
        if e.label:
            out.extend(_label_svg(e, halo))
    out.extend(_store_svg(s) for s in lay.stores)
    out.extend(_box_svg(b, lay.boxes[b["id"]], lay.text[b["id"]]) for b in flow["boxes"])
    out.append("</g>")
    w, h = _n(width), _n(y + lay.height + 14)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %s %s" width="%s" height="%s" role="img" '
            'font-family="%s"><title>%s</title><rect width="%s" height="%s" fill="#ffffff"/>\n%s</svg>\n'
            % (w, h, w, h, _FONT, _esc(flow["title"]), w, h, "\n".join(out)))


# -- command line ------------------------------------------------------
def _no_repeats(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise FlowError("the field %s appears twice in one object" % _show(k))
        d[k] = v
    return d


def load(path):
    with open(path, "rb") as fh:
        raw = fh.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise FlowError("the file is larger than %d KB" % (MAX_FILE // 1024))
    return validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_no_repeats))


def write_all(files):
    """Write every file as UTF-8 to a temp file first, then move them all into place."""
    temps = []
    try:
        for path, text in files:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".flow_page_", suffix=".tmp")
            temps.append(tmp)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            os.chmod(tmp, 0o644)
        for (path, _), tmp in zip(files, temps):
            os.replace(tmp, path)
    finally:
        for tmp in temps:
            if os.path.exists(tmp):
                os.unlink(tmp)


def map_part(flow_path):
    """The feature's change on the architecture map, when change.json sits beside the flow."""
    path = os.path.join(os.path.dirname(os.path.abspath(flow_path)), "change.json")
    if not os.path.exists(path):
        return "", "", ""
    import arch_map
    try:
        _, m, change = arch_map.load_change(arch_map.project_root(os.path.dirname(path)), path)
        why = "<p>%s</p>" % _esc(change["why"]) if change.get("why") else ""
        return arch_map.CSS + ".am{--am-bg:var(--bg)!important}\n", "<section><h2>On the architecture map</h2>%s%s</section>\n" % (why, arch_map.section(m, change)), arch_map.JS
    except arch_map.MapError as e:
        raise FlowError("change.json: %s" % e)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("flow")
    ap.add_argument("--out-dir")
    args = ap.parse_args(argv)
    try:
        flow = load(args.flow)
        on_map = map_part(args.flow)
    except (OSError, ValueError, RecursionError, FlowError) as e:
        why = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
        print("flow_page: invalid flow: %s" % " ".join(why.split()), file=sys.stderr)
        return 2
    out_dir = os.path.abspath(args.out_dir or os.path.dirname(os.path.abspath(args.flow)))
    files = [(os.path.join(out_dir, "flow.html"), render_html(flow, on_map)),
             (os.path.join(out_dir, "flow.svg"), render_svg(flow))]
    if os.path.realpath(args.flow) in [os.path.realpath(p) for p, _ in files]:
        print("flow_page: the output would overwrite the input file", file=sys.stderr)
        return 2
    try:
        os.makedirs(out_dir, exist_ok=True)
        write_all(files)
    except OSError as e:
        print("flow_page: cannot write output: %s" % (e.strerror or "unknown error"), file=sys.stderr)
        return 2
    for path, _ in files:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
