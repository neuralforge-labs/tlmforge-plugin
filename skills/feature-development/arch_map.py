#!/usr/bin/env python3
"""One connected picture of the system, kept true to the code.

The only source is docs/architecture/map.json. Everything else is made from it, so the pictures can't disagree:
  docs/ARCHITECTURE.md             Mermaid flowchart of every component, and a fold-out per component (GitHub draws it)
  docs/architecture/index.html     the same map; a component opens in place
A feature describes its change in specs/<feature>/change.json, which is drawn on the same map for review.

Usage (run anywhere inside the project; from the plugin: python3 "${CLAUDE_PLUGIN_ROOT}/skills/feature-development/arch_map.py" ...):
  arch_map.py render [--verified [ID ...]]   write both pages. --verified: you compared the map (or only these components)
                                         with the code as it is now; every other component whose code is not the code
                                         it was compared with gets "may be outdated"
  arch_map.py show ID [ID ...]           print only these components, for an agent that needs a few
  arch_map.py check                      compare the map with the code and the pages with the map; name what to read again
  arch_map.py change CHANGE.json [--page]    check a change and count what it touches; --page writes map.html beside it.
                                         flow_page.py puts the same picture on top of the feature's diagram page
  arch_map.py spill CHANGE.json --base SHA   components whose code changed since SHA but that the change doesn't mention
  arch_map.py apply CHANGE.json          after the build: merge the change into the map and render. Keeps the old map as
                                         map-before.json beside the change, so its page can still be drawn; later
                                         corrections go into map.json too. Run it again if it was interrupted
  arch_map.py adopt                      move an old hand-written ARCHITECTURE.md to docs/architecture/notes/, word for word
  arch_map.py agents-note [--write]      the short note for AGENTS.md and CLAUDE.md, so every coding agent keeps the map

map.json (unknown fields are refused, so a typo can't hide something):
  {"project": str,
   "components": [{"id": str, "name": str, "does": str, "paths": [str], "outside": bool?, "at": [column, row]?,
                   "parts": [{"id": str, "name": str, "does": str, "path": str}]?,
                   "links": [{"from": part id, "to": part id, "label": str}]?,
                   "stores": [{"name": str, "what": str?, "kept": str?}]?,
                   "flags": [{"name": str, "default": str?, "off_means": str?}]?, "notes": str?,
                   "checked": str?}],                (written by render --verified and apply)
   "boundaries": [{"from": id, "to": id, "label": str, "through": str, "carries": str,
                   "proof": {"path": str, "symbol": str?}?}],
   "flows": [{"title": str, "steps": [{"from": id, "to": id, "text": str, "reply": bool?}]}]?}
change.json: the same shapes; a link inside a component can have "state": "removed", another label replaces the old one; each component, part, store, flag and boundary with "state": "new"|"changed"|"removed",
  plus what the reader needs:
  {"feature": str, "title": str, "version": int, "why": str?, "unchanged": str?,
   "components": [{"id": str, "state": ...?, ...only what changes...}], "boundaries": [...],
   "scenarios": [{"when": str, "expect": str, "state": "planned"|"written"|"passing"|"failing"}]?}

What check can't see: whether a description is right; code without a known file ending; code under docs, specs, build, dist and vendor
  at the top of the project unless the map names it (it lists what it left out of the last three); tests.
Security: every string is escaped for the place it goes to; paths must stay inside the project; git runs without a shell.
Exit codes: 0 ok; 1 the check found something (one line each); 2 invalid input or refused (nothing written).
"""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

MAP = "docs/architecture/map.json"
DOC = "docs/ARCHITECTURE.md"
PAGE = "docs/architecture/index.html"
NOTES = "docs/architecture/notes"
MAX_FILE = 1024 * 1024
# More than this and a person can't take the picture in. Split or merge components instead.
MAX_COMPONENTS, MAX_BOUNDARIES, MAX_PARTS, MAX_FLOWS, MAX_STEPS = 12, 24, 8, 3, 10
HARD = 60
COLS = 4
STATES = ("new", "changed", "removed")
TESTS = {"planned": "Planned", "written": "Written", "passing": "Passing", "failing": "Failing"}
DOUBT_DOC, DOUBT_PAGE = "**May be outdated:** nobody has compared this with the code as it is now.", ", may be outdated"
MARK = "tlmforge-architecture-map: v1"
BEFORE = "map-before.json"
SKIP_ANYWHERE = ("test", "tests", "__tests__", "node_modules", ".github", ".claude")
SKIP_ON_TOP = ("docs", "specs")
SKIP_AND_SAY = ("build", "dist", "vendor")
CODE = tuple(("." + " .".join((
    "py js mjs cjs jsx ts mts cts tsx vue svelte astro go rs java kt kts scala groovy clj swift m mm dart rb php c cc cpp cxx h hh hpp cs fs vb "
    "ex exs erl hs ml lua pl r jl zig nim sh bash zsh ps1 psm1 sql graphql proto tf sol").split())).split())


class MapError(Exception):
    pass


# -- reading and validation ---------------------------------------------
def _show(v):
    s = ascii(v)
    return s if len(s) <= 60 else s[:57] + "..."


def _obj(v, where, required, optional=()):
    if not isinstance(v, dict):
        raise MapError("%s must be an object" % where)
    for k in v:
        if k not in required and k not in optional:
            raise MapError("%s: %s is not a known field" % (where, _show(k)))
    for k in required:
        if k not in v:
            raise MapError("%s: %s is missing" % (where, k))
    return v


def _text(v, where, limit=160, empty=False):
    if not isinstance(v, str):
        raise MapError("%s must be text" % where)
    v = " ".join(v.split())
    if any(ord(c) < 32 or 127 <= ord(c) < 160 or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069
           or 0xD800 <= ord(c) < 0xE000 for c in v):
        raise MapError("%s contains a character that can't be shown" % where)
    if not v and not empty:
        raise MapError("%s is empty" % where)
    if len(v) > limit:
        raise MapError("%s is %d characters long, the limit is %d" % (where, len(v), limit))
    return v


def _id(v, where):
    if not isinstance(v, str) or not re.match(r"[a-z][a-z0-9-]{0,39}\Z", v):
        raise MapError("%s must be a short lowercase id (a-z, 0-9 and -), not %s" % (where, _show(v)))
    return v


def _path(v, where):
    """Kept as it is on disk, spaces included; only ./ in front and / at the end go."""
    _text(v, where, 240)
    v = re.sub(r"\A(\./+)+(?=.)", "", v).rstrip("/") or v
    if v != v.strip() or any(c.isspace() and c not in " \u3000" for c in v) or v.startswith(("/", "-", "~")) or "\\" in v or "`" in v or ".." in v.split("/") or ":" in v:
        raise MapError("%s must be a path inside the project, not %s" % (where, _show(v)))
    return v


def _list(v, where):
    if not isinstance(v, list):
        raise MapError("%s must be a list" % where)
    if len(v) > HARD:
        raise MapError("%s has %d items, the limit is %d" % (where, len(v), HARD))
    return v


def _state(d, where, out, change):
    if change:
        if d.get("state") not in STATES:
            raise MapError("%s: state must be one of %s" % (where, ", ".join(STATES)))
        out["state"] = d["state"]
    return out


def _items(d, key, where, change, one, name):
    """A list whose items have a unique name or id."""
    out, seen = [], set()
    for i, raw in enumerate(_list(d.get(key, []), "%s: %s" % (where, key))):
        item = one(raw, "%s: %s[%d]" % (where, key, i), change)
        if item[name] in seen:
            raise MapError("%s: %s is listed twice: %s" % (where, key, _show(item[name])))
        seen.add(item[name])
        out.append(item)
    return out


def _part(d, w, change):
    gone = change and isinstance(d, dict) and d.get("state") == "removed"
    st = ("state",) if change else ()
    _obj(d, w, ("id",) + (() if gone else ("name", "does", "path")) + st, ("name", "does", "path") if gone else ())
    out = {"id": _id(d["id"], w + ": id")}
    for k, limit in (("name", 40), ("does", 160)):
        if k in d:
            out[k] = _text(d[k], "%s: %s" % (w, k), limit)
    if "path" in d:
        out["path"] = _path(d["path"], w + ": path")
    return _state(d, w, out, change)


def _store(d, w, change):
    _obj(d, w, ("name",) + (("state",) if change else ()), ("what", "kept"))
    out = {k: _text(d[k], "%s: %s" % (w, k), 200) for k in ("name", "what", "kept") if k in d}
    return _state(d, w, dict(out, name=_text(d["name"], w + ": name", 120)), change)


def _flag(d, w, change):
    _obj(d, w, ("name",) + (("state",) if change else ()), ("default", "off_means"))
    out = {k: _text(d[k], "%s: %s" % (w, k), 160) for k in ("name", "default", "off_means") if k in d}
    return _state(d, w, dict(out, name=_text(d["name"], w + ": name", 80)), change)


def _component(d, w, change):
    known = ("name", "does", "paths", "outside", "at", "parts", "links", "stores", "flags", "notes")
    if change:
        _obj(d, w, ("id",), known + ("state",))
        full = d.get("state") == "new"
        if "state" in d and d["state"] not in STATES:
            raise MapError("%s: state must be one of %s" % (w, ", ".join(STATES)))
    else:
        _obj(d, w, ("id", "name", "does", "paths"), known + ("checked",))
        full = True
    out = {"id": _id(d["id"], w + ": id")}
    w = "component " + out["id"]
    if full:
        for k in ("name", "does", "paths"):
            if k not in d:
                raise MapError("%s: %s is missing" % (w, k))
    if "name" in d:
        out["name"] = _text(d["name"], w + ": name", 32)
    if "does" in d:
        out["does"] = _text(d["does"], w + ": does", 160)
    if "paths" in d:
        out["paths"] = [_path(p, w + ": paths") for p in _list(d["paths"], w + ": paths")]
    if type(d.get("outside", False)) is not bool:
        raise MapError("%s: outside must be true or false" % w)
    if d.get("outside") or change and "outside" in d:
        out["outside"] = d["outside"]
    if "checked" in d:
        out["checked"] = _text(d["checked"], w + ": checked", 16)
    if full and not out.get("outside") and not out["paths"]:
        raise MapError("%s: paths is empty; only an outside service has none" % w)
    if "at" in d:
        at = d["at"]
        if not (isinstance(at, list) and len(at) == 2 and all(type(n) is int for n in at)
                and 0 <= at[0] < COLS and 0 <= at[1] < 30):
            raise MapError("%s: at must be [column 0-%d, row]" % (w, COLS - 1))
        out["at"] = list(at)
    if "notes" in d:
        out["notes"] = _path(d["notes"], w + ": notes")
    out["parts"] = _items(d, "parts", w, change, _part, "id")
    out["stores"] = _items(d, "stores", w, change, _store, "name")
    out["flags"] = _items(d, "flags", w, change, _flag, "name")
    links = []
    for i, x in enumerate(_list(d.get("links", []), w + ": links")):
        lw = "%s: links[%d]" % (w, i)
        gone = change and isinstance(x, dict) and x.get("state") == "removed"
        _obj(x, lw, ("from", "to") + (() if gone else ("label",)), ("state",) + (("label",) if gone else ()) if change else ())
        if x.get("state", "new") not in STATES:
            raise MapError("%s: state must be one of %s" % (lw, ", ".join(STATES)))
        one = {"from": _id(x["from"], lw), "to": _id(x["to"], lw)}
        if any(one["from"] == l["from"] and one["to"] == l["to"] for l in links):
            raise MapError("%s: %s to %s is listed twice; describe both in one" % (lw, one["from"], one["to"]))
        links.append(dict(one, state="removed") if gone else dict(one, label=_text(x["label"], lw, 60)))
    out["links"] = links
    if change and "state" in d:
        out["state"] = d["state"]
    return out


def _boundary(d, w, change):
    gone = change and isinstance(d, dict) and d.get("state") == "removed"
    need = ("from", "to") + (() if gone else ("label", "through", "carries")) + (("state",) if change else ())
    _obj(d, w, need, ("proof",) + (("label", "through", "carries") if gone else ()))
    out = {"from": _id(d["from"], w + ": from"), "to": _id(d["to"], w + ": to")}
    w = "boundary %s to %s" % (out["from"], out["to"])
    if out["from"] == out["to"]:
        raise MapError("%s: a boundary joins two components" % w)
    for k, limit in (("label", 40), ("through", 160), ("carries", 200)):
        if k in d:
            out[k] = _text(d[k], "%s: %s" % (w, k), limit)
    if "proof" in d:
        p = _obj(d["proof"], w + ": proof", ("path",), ("symbol",))
        out["proof"] = {"path": _path(p["path"], w + ": proof")}
        if "symbol" in p:
            out["proof"]["symbol"] = _text(p["symbol"], w + ": proof symbol", 120)
    return _state(d, w, out, change)


def _boundaries(raw, change):
    out, seen = [], set()
    for i, b in enumerate(_list(raw, "boundaries")):
        b = _boundary(b, "boundaries[%d]" % i, change)
        if (b["from"], b["to"]) in seen:
            raise MapError("boundary %s to %s is listed twice; describe both in one" % (b["from"], b["to"]))
        seen.add((b["from"], b["to"]))
        out.append(b)
    return out


def _joined(m, extra_parts=None):
    """Every link and boundary must end at something that exists."""
    ids = {c["id"] for c in m["components"]}
    for b in m["boundaries"]:
        for k in ("from", "to"):
            if b[k] not in ids:
                raise MapError("boundary %s to %s: there is no component %s" % (b["from"], b["to"], b[k]))
    for c in m["components"]:
        parts = {p["id"] for p in c["parts"]}
        for x in c["links"]:
            for k in ("from", "to"):
                if x[k] not in parts:
                    raise MapError("component %s: a link names a part that isn't listed: %s" % (c["id"], x[k]))


def read_map(raw):
    _obj(raw, "map", ("project", "components", "boundaries"), ("flows",))
    m = {"project": _text(raw["project"], "project", 60)}
    seen, cells = set(), set()
    m["components"] = []
    for i, c in enumerate(_list(raw["components"], "components")):
        c = _component(c, "components[%d]" % i, False)
        if c["id"] in seen:
            raise MapError("component %s is listed twice" % c["id"])
        seen.add(c["id"])
        if tuple(c.get("at", ())) in cells:
            del c["at"]  # two features built side by side took the same free place; the later one gets another
        cells.add(tuple(c.get("at", ("none", i))))
        m["components"].append(c)
    m["boundaries"] = _boundaries(raw["boundaries"], False)
    m["flows"] = []
    for i, f in enumerate(_list(raw.get("flows", []), "flows")):
        w = "flows[%d]" % i
        _obj(f, w, ("title", "steps"))
        steps = []
        for j, s in enumerate(_list(f["steps"], w + ": steps")):
            sw = "%s: steps[%d]" % (w, j)
            _obj(s, sw, ("from", "to", "text"), ("reply",))
            for k in ("from", "to"):
                if _id(s[k], sw) not in seen:
                    raise MapError("%s: there is no component %s" % (sw, s[k]))
            if type(s.get("reply", False)) is not bool:
                raise MapError("%s: reply must be true or false" % sw)
            steps.append({"from": s["from"], "to": s["to"], "text": _text(s["text"], sw, 80), "reply": bool(s.get("reply"))})
        m["flows"].append({"title": _text(f["title"], w, 80), "steps": steps})
    _joined(m)
    return place(m)


def read_change(raw, m):
    """A checked change. What it calls new must not exist yet; what it changes or removes must."""
    _obj(raw, "change", ("feature", "title", "version", "components", "boundaries"), ("why", "unchanged", "scenarios"))
    if type(raw["version"]) is not int or raw["version"] < 1:
        raise MapError("version must be a whole number from 1")
    c = {"feature": _text(raw["feature"], "feature", 80), "title": _text(raw["title"], "title", 120),
         "version": raw["version"], "components": [], "scenarios": []}
    for k in ("why", "unchanged"):
        if k in raw:
            c[k] = _text(raw[k], k, 400)
    seen = set()
    for i, d in enumerate(_list(raw["components"], "components")):
        d = _component(d, "components[%d]" % i, True)
        if d["id"] in seen:
            raise MapError("component %s is listed twice" % d["id"])
        seen.add(d["id"])
        c["components"].append(d)
    c["boundaries"] = _boundaries(raw["boundaries"], True)
    for i, s in enumerate(_list(raw.get("scenarios", []), "scenarios")):
        w = "scenarios[%d]" % i
        _obj(s, w, ("when", "expect", "state"))
        if not isinstance(s["state"], str) or s["state"] not in TESTS:
            raise MapError("%s: state must be one of %s" % (w, ", ".join(TESTS)))
        c["scenarios"].append({"when": _text(s["when"], w, 300), "expect": _text(s["expect"], w, 300), "state": s["state"]})
    merged(m, c)
    _again(merged(m, c, applied=True))
    return c


def _again(m):
    """The map as it will be read from its file. What can't be read is never written."""
    return read_map(json.loads(dump(m)))


def _named(c, m):
    """What map m says about each thing the change names, in the change's own fields: {name for people: value}."""
    out, comps = {}, {x["id"]: x for x in m["components"]}
    pick = lambda d, there: None if there is None else {k: there.get(k, False if k == "outside" else None) for k in d if k not in ("state", "at")}
    for d in c["components"]:
        x = comps.get(d["id"])
        out["component " + d["id"]] = None if x is None else pick([k for k in ("name", "does", "paths", "outside", "notes") if k in d], x)
        for key, name in (("parts", "id"), ("stores", "name"), ("flags", "name")):
            for i in d[key]:
                out["%s %s of %s" % (key[:-1], i[name], d["id"])] = pick(i, next((o for o in (x or {}).get(key, []) if o[name] == i[name]), None))
        for l in d["links"]:
            out["link %s to %s of %s" % (l["from"], l["to"], d["id"])] = next(
                (o["label"] for o in (x or {}).get("links", []) if (o["from"], o["to"]) == (l["from"], l["to"])), None)
    for b in c["boundaries"]:
        out["boundary %s to %s" % (b["from"], b["to"])] = pick(b, next((o for o in m["boundaries"] if (o["from"], o["to"]) == (b["from"], b["to"])), None))
    return out


def _place_change(root, path):
    """(raw, the map the change was drawn on, the change, what of it is in today's map: "none", "all" or the names that are neither)."""
    raw, before = _load(path), os.path.join(os.path.dirname(os.path.abspath(path)), BEFORE)
    now = read_map(_load(os.path.join(root, MAP)))
    if not os.path.exists(before):
        return raw, now, read_change(raw, now), "none"
    old = read_map(_load(before))
    try:
        c = read_change(raw, old)
    except MapError:
        # a folder copied from another feature brings that feature's old map along
        try:
            return raw, now, read_change(raw, now), "none"
        except MapError:
            pass
        raise
    was, new, have = _named(c, old), _named(c, merged(old, c, applied=True)), _named(c, now)
    if have == new:
        return raw, old, c, "all"
    if have == was:
        return raw, now, read_change(raw, now), "none"
    return raw, old, c, [k for k in have if have[k] != new[k]]


def load_change(root, path):
    """The change, and the map it was drawn on: today's, or once it is merged the one kept beside it."""
    return _place_change(root, path)[:3]


def _agree(state, there, what):
    if state == "new" and there:
        raise MapError("%s is called new, but the map already has it" % what)
    if state != "new" and not there:
        raise MapError("%s is called %s, but the map doesn't have it" % (what, state))


def merged(m, c, applied=False):
    """The map with the change on it. applied=False keeps the marks and what is removed, for the picture."""
    out = json.loads(json.dumps(m))
    comps = {x["id"]: x for x in out["components"]}
    for d in c["components"]:
        cid, st = d["id"], d.get("state")
        if st:
            _agree(st, cid in comps, "component " + cid)
        elif cid not in comps:
            raise MapError("component %s isn't in the map; if it is new, give it \"state\": \"new\"" % cid)
        if st == "new":
            x = {k: v for k, v in d.items() if k != "at" or list(v) not in [q["at"] for q in out["components"]]}
            for key in ("parts", "stores", "flags"):
                if any(i["state"] != "new" for i in x[key]):
                    raise MapError("component %s is new, so its %s must be new too" % (cid, key))
            out["components"].append(x)
            comps[cid] = x
            continue
        x = comps[cid]
        for k in ("name", "does", "paths", "outside", "notes"):
            if k in d:
                x[k] = d[k]
        x["state"] = st or "changed"
        if st == "removed":
            continue
        for key, name in (("parts", "id"), ("stores", "name"), ("flags", "name")):
            have = {i[name]: i for i in x[key]}
            for i in d[key]:
                _agree(i["state"], i[name] in have, "%s: %s %s" % (cid, key[:-1], i[name]))
                if i["state"] == "new":
                    x[key].append(i)
                else:
                    have[i[name]].update(i)
        for l in d["links"]:
            old = [i for i, o in enumerate(x["links"]) if (o["from"], o["to"]) == (l["from"], l["to"])]
            if l.get("state") == "removed":
                if not old:
                    raise MapError("component %s: there is no link %s to %s to remove" % (cid, l["from"], l["to"]))
                del x["links"][old[0]]
            elif old:
                x["links"][old[0]] = l
            else:
                x["links"].append(l)
    have = {(b["from"], b["to"]): b for b in out["boundaries"]}
    for b in c["boundaries"]:
        k = (b["from"], b["to"])
        _agree(b["state"], k in have, "boundary %s to %s" % k)
        if b["state"] == "new":
            out["boundaries"].append(dict(b))
        else:
            have[k].update(b)
    listed, by = {d["id"] for d in c["components"]}, {x["id"]: x for x in out["components"]}
    for b in c["boundaries"]:
        if b["from"] not in by or b["to"] not in by:
            continue  # _joined names it
        # whoever makes the call has to change; for a call from outside, whoever answers it
        need = b["to"] if by[b["from"]].get("outside") and by[b["from"]].get("state") != "removed" else b["from"]
        if need not in listed and not (b["state"] == "changed" and {b["from"], b["to"]} & listed):
            raise MapError("boundary %s to %s is %s, so component %s must be listed: its code changes too" % (b["from"], b["to"], b["state"], need))
    for b in out["boundaries"]:
        for k in ("from", "to"):
            if b[k] in by and by[b[k]].get("state") == "removed" and b.get("state") != "removed":
                raise MapError("component %s is removed, but the change doesn't say what happens to the boundary %s to %s" % (b[k], b["from"], b["to"]))
    if applied:
        gone = {x["id"] for x in out["components"] if x.get("state") == "removed"}
        out["components"] = [x for x in out["components"] if x["id"] not in gone]
        out["boundaries"] = [b for b in out["boundaries"]
                             if b.get("state") != "removed" and b["from"] not in gone and b["to"] not in gone]
        out["flows"] = [f for f in out["flows"] if not any(s[k] in gone for s in f["steps"] for k in ("from", "to"))]
        for b in out["boundaries"]:
            b.pop("state", None)
        for x in out["components"]:
            x.pop("state", None)
            for key in ("parts", "stores", "flags"):
                x[key] = [{k: v for k, v in i.items() if k != "state"} for i in x[key] if i.get("state") != "removed"]
            left = {p["id"] for p in x["parts"]}
            x["links"] = [l for l in x["links"] if l["from"] in left and l["to"] in left]
    _joined(out)
    return place(out)


def place(m):
    """Give each component without a place the free one nearest its neighbours. Places never move on their own,
    so people learn one picture."""
    at = {c["id"]: tuple(c["at"]) for c in m["components"] if "at" in c}
    near = {}
    for b in m["boundaries"]:
        near.setdefault(b["from"], []).append(b["to"])
        near.setdefault(b["to"], []).append(b["from"])
    for c in m["components"]:
        if "at" in c:
            continue
        rows = max([r for _, r in at.values()] or [-1]) + 2
        friends = [at[n] for n in near.get(c["id"], []) if n in at]
        free = [(col, row) for row in range(min(rows, 30)) for col in range(COLS) if (col, row) not in at.values()]
        best = min(free, key=lambda p: (sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for q in friends) + .4 * p[1], p[1], p[0]))
        at[c["id"]] = best
        c["at"] = list(best)
    return m


# -- the Markdown page ---------------------------------------------------
def _mm(s):
    """Text for a Mermaid label. A sign it could read as Markdown, a link, an icon or its own syntax goes in as a number."""
    return re.sub(r"(?<![A-Za-z0-9])-|-(?![A-Za-z0-9])|[^A-Za-z0-9 ,'/?\u0080-\U0010ffff-]", lambda g: "#%d;" % ord(g.group()), s)


def _md(s):
    return re.sub(r"([\\`*_\[\]|~#!])", r"\\\1", html.escape(s, quote=False)).replace("@", "&#64;")


def _code(s, cell=True):
    """Code. Only in a table does | need a backslash; elsewhere the backslash would show."""
    s = s.replace("`", "'")
    return "`%s`" % (s.replace("|", "\\|") if cell else s)


def _node(c):
    shape = '(["%s"])' if c.get("outside") else '["%s"]'
    return "  c_%s%s" % (c["id"].replace("-", "_"), shape % _mm(c["name"]))


def _nid(i):
    return "c_" + i.replace("-", "_")


def _proof(b):
    p = b.get("proof")
    return "%s › %s" % (p["path"], p["symbol"]) if p and p.get("symbol") else p["path"] if p else ""


def doc_body(m):
    by = {c["id"]: c for c in m["components"]}
    if not m["components"]:
        return "No components yet.\n\n## Component index\n| Component | Canonical paths |\n|---|---|\n"
    out = ["Every box is a component, every arrow a boundary between two of them. Open a component below to see inside it.", "",
           "```mermaid", "flowchart LR"]
    out += [_node(c) for c in m["components"]]
    out += ['  %s -->|"%s"| %s' % (_nid(b["from"]), _mm(b["label"]), _nid(b["to"])) for b in m["boundaries"]]
    out += ["```", ""]
    for f in m["flows"]:
        ends = []
        for s in f["steps"]:
            ends += [x for x in (s["from"], s["to"]) if x not in ends]
        out += ["## %s" % _md(f["title"]), "", "```mermaid", "sequenceDiagram"]
        out += ["  participant %s as %s" % (_nid(i), _mm(by[i]["name"])) for i in ends]
        out += ["  %s%s%s: %s" % (_nid(s["from"]), "-->>" if s["reply"] else "->>", _nid(s["to"]), _mm(s["text"])) for s in f["steps"]]
        out += ["```", ""]
    out += ["## Inside each component", ""]
    for c in m["components"]:
        if c.get("outside"):
            continue
        out += _doc_component(c, m, by)
    out += ["## Component index", "| Component | Canonical paths |", "|---|---|"]
    out += ["| %s | %s |" % (_md(c["name"]), ", ".join(_code(p) for p in c["paths"])) for c in m["components"] if not c.get("outside")]
    return "\n".join(out) + "\n"


def _doc_component(c, m, by):
    mine = [b for b in m["boundaries"] if c["id"] in (b["from"], b["to"])]
    out = ["<details>", "<summary><b>%s</b>: %s</summary>" % (html.escape(c["name"]), html.escape(c["does"])), ""]
    if c.get("doubt"):
        out += [DOUBT_DOC, ""]
    if c["parts"]:
        out += ["```mermaid", "flowchart LR", '  subgraph inside["%s"]' % _mm(c["name"])]
        out += ['    p_%s["%s"]' % (p["id"].replace("-", "_"), _mm(p["name"])) for p in c["parts"]]
        out += ["  end"]
        out += ['  p_%s -->|"%s"| p_%s' % (l["from"].replace("-", "_"), _mm(l["label"]), l["to"].replace("-", "_")) for l in c["links"]]
        seen = []
        for b in mine:
            other = b["to"] if b["from"] == c["id"] else b["from"]
            if other not in seen:
                seen.append(other)
                out.append(_node(by[other]))
            ends = ("inside", _nid(other)) if b["from"] == c["id"] else (_nid(other), "inside")
            out.append('  %s -->|"%s"| %s' % (ends[0], _mm(b["label"]), ends[1]))
        out += ["```", "", "| Part | What it does | Where |", "|---|---|---|"]
        out += ["| %s | %s | %s |" % (_md(p["name"]), _md(p["does"]), _code(p["path"])) for p in c["parts"]]
        out += [""]
    if mine:
        out += ["| Boundary | Through | What crosses it | Proof |", "|---|---|---|---|"]
        out += ["| %s → %s | %s | %s | %s |" % (_md(by[b["from"]]["name"]), _md(by[b["to"]]["name"]), _md(b["through"]),
                                              _md(b["carries"]), _code(_proof(b)) if _proof(b) else "none") for b in mine]
        out += [""]
    if c["stores"]:
        out += ["**Saves in:** " + "; ".join(_md(s["name"]) + (" (%s)" % _md(", ".join(x for x in (
            s.get("what"), "kept " + s["kept"] if s.get("kept") else "") if x)) if s.get("what") or s.get("kept") else "")
            for s in c["stores"]), ""]
    if c["flags"]:
        out += ["**Switches:** " + "; ".join(_code(f["name"], False) + (" (%s)" % _md(", ".join(x for x in (
            "default " + f["default"] if f.get("default") else "",
            "off: " + f["off_means"] if f.get("off_means") else "") if x)) if f.get("default") or f.get("off_means") else "")
            for f in c["flags"]), ""]
    if c.get("notes"):
        out += ["[More about this component](%s)" % urllib.parse.quote(
            os.path.relpath(c["notes"], "docs").replace(os.sep, "/")), ""]
    return out + ["</details>", ""]


def render_doc(m):
    body = doc_body(m)
    head = ["# %s — Architecture" % _md(m["project"]), "<!-- tlmforge-architecture-doc: v1 -->",
            "<!-- Made from %s. Change that file, then run arch_map.py render. Edits here are lost. -->" % MAP,
            "scan_status: COMPLETE", ""]
    return _seal("\n".join(head) + body, 2)


def _plain(text):
    """Text without what a formatter may change: spacing, empty lines, and the dashes under a table's head."""
    text = text.replace("\r\n", "\n")
    return re.sub(r"\s+", "", re.sub(r"(?m)^[ \t]*\|[ \t:|-]+\|[ \t]*$", lambda g: re.sub(r"-+", "-", g.group()), text))


def _sum(text):
    return hashlib.sha256(_plain(text).encode("utf-8")).hexdigest()


def _same_page(have, want):
    """The same map on both. The "may be outdated" marks depend on the code of the moment, so they don't count."""
    bare = lambda t: _plain(re.sub(r"<!-- %s sha256:[0-9a-f]{64} -->" % re.escape(MARK), "", t).replace(DOUBT_DOC, "").replace(DOUBT_PAGE, ""))
    return bare(have) == bare(want)


def _seal(text, line):
    """Put a checksum of all the rest in as line number `line`, so any later edit shows."""
    lines = text.split("\n")
    return "\n".join(lines[:line] + ["<!-- %s sha256:%s -->" % (MARK, _sum(text))] + lines[line:])


def state(text):
    """'map' if this script made the page and nobody edited it, 'edited' if somebody did, 'old' if it isn't from here."""
    got = re.search(r"<!-- %s sha256:([0-9a-f]{64}) -->" % re.escape(MARK), text)
    if not got:
        return "old"
    return "map" if _sum(text[:got.start()] + text[got.end():]) == got.group(1) else "edited"


# -- the HTML page -------------------------------------------------------
CSS = """
.am{--am-bg:#fff;--am-ink:#14161a;--am-dim:#565d63;--am-line:#8d989c;--am-rule:#d5d9da;--am-ac:#0b5d63;--am-soft:#e6f0f0;--am-hot:#b3401f;--am-hots:#fdeee8;color:var(--am-ink)}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]) .am{--am-bg:#0d1416;--am-ink:#e8eceb;--am-dim:#a3adae;--am-line:#6d7c80;--am-rule:#2c383b;--am-ac:#5fc4c9;--am-soft:#142528;--am-hot:#f08a66;--am-hots:#331c13}}
:root[data-theme=dark] .am{--am-bg:#0d1416;--am-ink:#e8eceb;--am-dim:#a3adae;--am-line:#6d7c80;--am-rule:#2c383b;--am-ac:#5fc4c9;--am-soft:#142528;--am-hot:#f08a66;--am-hots:#331c13}
.am *{box-sizing:border-box}.am button{font:inherit;font-size:15px;min-height:44px;padding:0 16px;border:1.5px solid var(--am-ac);border-radius:0;background:none;color:inherit;cursor:pointer}
.am :focus-visible{outline:3px solid var(--am-hot);outline-offset:2px}
.am-tools{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0 6px}.am-tools[hidden]{display:none}.am-scroll{overflow-x:auto}
.am-map{position:relative;display:grid;grid-template-columns:repeat(4,minmax(172px,1fr));gap:64px 132px;align-items:start;min-width:1088px;padding:8px 2px 14px}.am-c[open] .am-in ul{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:7px;margin-top:7px}.am-c[open] .am-in li{margin:0}
.am-map.am-off{gap:18px}.am-map svg{position:absolute;left:0;top:0;pointer-events:none;overflow:visible}
.am-map polyline{fill:none;stroke:var(--am-line);stroke-width:1.5}.am-map polygon{fill:var(--am-line)}
.am-map g.dim{opacity:.6}.am-map g.new polyline,.am-map g.changed polyline,.am-map g.removed polyline{stroke:var(--am-hot);stroke-width:2.5}
.am-map g.new polyline,.am-map g.removed polyline{stroke-dasharray:7 4}.am-map g.new polygon,.am-map g.changed polygon,.am-map g.removed polygon{fill:var(--am-hot)}
.am-c{position:relative;z-index:1;border:1.5px solid var(--am-ac);background:var(--am-bg);margin:0}.am-c.outside{border-style:dashed}
.am-c.dim{border-color:var(--am-line)}.am-c.new,.am-c.changed,.am-c.removed{border:2.5px solid var(--am-hot)}.am-c.new,.am-c.removed{border-style:dashed}
.am-h{display:block;min-height:var(--am-min,80px);background:var(--am-soft);font-weight:600;font-size:16px;line-height:1.3;padding:13px 30px 12px 13px;cursor:pointer;list-style:none;overflow-wrap:anywhere}
.am-h::-webkit-details-marker{display:none}.outside .am-h{cursor:default;background:none}.am-c.dim .am-h{background:none}.removed>.am-h b{text-decoration:line-through}
.am-h b{display:block;font-weight:600}.am-h ul{list-style:none;margin:7px 0 0;padding:0;font-weight:400;font-size:13px;line-height:1.35}.am .am-h li{background:none;margin:0;padding:0 0 0 12px;text-indent:-12px}.am-h li::before{content:"+ ";color:var(--am-hot);font-weight:600}.am-h li.changed::before{content:"~ "}.am-h li.removed::before{content:"- "}.am-h li.more::before{content:"  "}.am-h small{display:block;font-weight:400;font-size:13px;color:var(--am-dim);margin-top:3px}.am-c.new .am-h small,.am-c.changed .am-h small,.am-c.removed .am-h small{color:var(--am-hot);font-weight:600}
details.am-c>.am-h::after{content:"+";position:absolute;right:11px;top:9px;font-size:20px;line-height:1.2;color:var(--am-ac)}details.am-c[open]>.am-h::after{content:"\\2212"}
.am-in{padding:4px 11px 11px;border-top:1px solid var(--am-rule);font-size:13px;line-height:1.45;overflow-wrap:anywhere}.am-in p{margin:9px 0 0;max-width:none;font-size:13px}.am-in ul{list-style:none;margin:0;padding:0}
.am-in li{border:1px solid var(--am-rule);padding:6px 9px;margin:7px 0 0}.am-in li b{font-weight:600}.am-in li span{display:block;color:var(--am-dim)}.am-in h4{margin:11px 0 0;font-size:13px;font-weight:600}
.am-in .new,.am-in .changed,.am-in .removed{border:2px solid var(--am-hot);background:var(--am-hots)}.am-in .new,.am-in .removed{border-style:dashed}.am em{font-style:normal;font-weight:600;color:var(--am-hot)}.am-in em{float:right;margin-left:6px}
.am code{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;overflow-wrap:anywhere}
.am-labs{position:absolute;inset:0;pointer-events:none;z-index:2}.am .am-lab{position:absolute;transform:translate(-50%,-50%);pointer-events:auto;border:0;min-height:0;background:var(--am-bg);font-size:12.5px;line-height:1.2;padding:2px 4px;max-width:116px;width:max-content;text-align:center}
.am .am-lab.dim{color:var(--am-dim)}.am .am-lab.new,.am .am-lab.changed,.am .am-lab.removed{color:var(--am-hot);font-weight:600}.am-lab:hover,.am-lab[aria-pressed=true]{text-decoration:underline}
.am-pick{background:var(--am-soft);padding:12px 14px;margin:10px 0 0;font-size:15px;max-width:none;overflow-wrap:anywhere}.am-pick code{font-size:13px}
.am-touch{font-size:19px;line-height:1.4;margin:10px 0 4px;max-width:70ch}.am-touch b{color:var(--am-hot)}
.am table{border-collapse:collapse;width:100%;margin:8px 0 0;font-size:15px}.am td,.am th{text-align:left;vertical-align:top;padding:9px 14px 9px 0;border-top:1px solid var(--am-rule);overflow-wrap:anywhere}.am th{font-weight:500;color:var(--am-dim);font-size:14px}.am td em{white-space:nowrap}.am h3{font-size:18px;margin:26px 0 0}
@media(max-width:640px){.am thead{display:none}.am tr{display:block;padding:9px 0;border-top:1px solid var(--am-rule)}.am td{display:block;border:0;padding:2px 0}.am td[data-l]::before{content:attr(data-l) ": ";color:var(--am-dim)}}
@media print{.am-map{min-width:0}}
"""

# Lines run only in the space between columns (gutters) and between rows (channels), so they can't cross a box, open
# or closed. Every end and every bend gets its own place.
JS = """
(function () {
  'use strict';
  var NS = 'http://www.w3.org/2000/svg', STEP = 34;
  document.querySelectorAll('.am').forEach(function (root) {
    var map = root.querySelector('.am-map'), data = JSON.parse(root.querySelector('script[type="application/json"]').textContent);
    var svg = document.createElementNS(NS, 'svg'), labs = document.createElement('div'), pick = root.querySelector('.am-pick'), el = {}, cell = {};
    svg.setAttribute('aria-hidden', 'true'); labs.className = 'am-labs';
    map.insertBefore(svg, map.firstChild); map.appendChild(labs); map.classList.remove('am-off');
    root.querySelector('.am-tools').hidden = false;
    data.components.forEach(function (c) { el[c.id] = root.querySelector('[data-am="' + c.id + '"]'); cell[c.id] = c.at; });
    function say(b, btn) {
      labs.querySelectorAll('button').forEach(function (x) { x.setAttribute('aria-pressed', x === btn); });
      pick.textContent = '';
      function add(tag, text) { var e = document.createElement(tag); e.textContent = text; pick.appendChild(e); }
      add('b', b.a + ' \\u2192 ' + b.z + (b.state ? ' (' + b.state + ')' : ''));
      if (b.through) { add('span', ' goes through '); add('code', b.through); add('span', '. What crosses: ' + b.carries + '.'); }
      if (b.proof) { add('span', ' In the code: '); add('code', b.proof); }
    }
    var buttons = data.boundaries.map(function (b) {
      var x = document.createElement('button');
      x.type = 'button'; x.className = 'am-lab ' + b.cls; x.textContent = b.label; x.title = b.a + ' \\u2192 ' + b.z;
      x.addEventListener('click', function () { say(b, x); });
      labs.appendChild(x);
      return x;
    });
    // which side each line leaves from, which gutters and channel it uses
    var slots = {}, plans = data.boundaries.map(function (b) {
      var a = cell[b.from], z = cell[b.to], p;
      function slot(k) { slots[k] = (slots[k] || 0) + 1; return { k: k, n: slots[k] - 1 }; }
      var between = a[0] === z[0] && data.components.some(function (c) {
        return c.at[0] === a[0] && c.at[1] > Math.min(a[1], z[1]) && c.at[1] < Math.max(a[1], z[1]); });
      if (a[1] === z[1] && Math.abs(a[0] - z[0]) === 1) {
        var g = Math.min(a[0], z[0]);
        return { t: 'side', y: slot('p' + a[1] + '.' + g) };
      }
      if (a[0] === z[0] && !between && a[1] !== z[1]) return { t: 'down', x: slot('d' + a[0] + '.' + Math.min(a[1], z[1]) + '.' + Math.max(a[1], z[1])) };
      var ga = z[0] > a[0] ? a[0] : z[0] < a[0] ? a[0] - 1 : (a[0] < 3 ? a[0] : a[0] - 1);
      var gz = z[0] > a[0] ? z[0] - 1 : z[0] < a[0] ? z[0] : ga;
      p = { t: 'long', ga: ga, gz: gz, ya: slot('p' + a[1] + '.' + ga), yz: slot('p' + z[1] + '.' + gz), xa: slot('g' + ga) };
      if (ga !== gz) { p.xz = slot('g' + gz); p.ch = z[1] >= a[1] ? a[1] : a[1] - 1; p.yc = slot('h' + p.ch); }
      return p;
    });
    var ports = {}, tracks = 1;
    Object.keys(slots).forEach(function (k) {
      var row = k.slice(1).split('.')[0];
      if (k[0] === 'p') ports[row] = Math.max(ports[row] || 1, slots[k]);
      if (k[0] === 'h') tracks = Math.max(tracks, slots[k]);
    });
    data.components.forEach(function (c) { el[c.id].style.setProperty('--am-min', Math.max(80, (ports[c.at[1]] || 1) * STEP + 14) + 'px'); });
    map.style.rowGap = Math.max(64, tracks * 26 + 30) + 'px';
    function draw() {
      var o = map.getBoundingClientRect(), R = {}, rows = {}, colL = [], colR = [];
      Object.keys(el).forEach(function (id) {
        var r = el[id].getBoundingClientRect(), c = cell[id];
        R[id] = { l: r.left - o.left, r: r.right - o.left, t: r.top - o.top, b: r.bottom - o.top };
        var w = rows[c[1]] || (rows[c[1]] = { t: 1e9, b: 0 });
        w.t = Math.min(w.t, R[id].t); w.b = Math.max(w.b, R[id].b);
      });
      var style = getComputedStyle(map), gap = parseFloat(style.columnGap), pad = parseFloat(style.paddingLeft),
        wide = style.gridTemplateColumns.split(' ').map(parseFloat), keys = Object.keys(rows).map(Number).sort(function (a, b) { return a - b; });
      for (var c = 0, at = pad; c < 4; c++) { colL[c] = at; colR[c] = at + wide[c]; at = colR[c] + gap; }
      function gut(s, g) { var l = colR[g], r = colL[g + 1]; return l + (r - l) * (s.n + 1) / (slots[s.k] + 1); }
      function port(s, row) { return rows[row].t + 24 + STEP * s.n; }
      function chan(s, row) {
        var i = keys.indexOf(row), top = i < 0 ? -rowGap() : rows[row].b, below = keys.filter(function (k) { return k > row; })[0];
        var bot = below === undefined ? top + rowGap() : rows[below].t;
        return top + (bot - top) * (s.n + 1) / (slots[s.k] + 1);
      }
      function rowGap() { return parseFloat(style.rowGap); }
      while (svg.firstChild) svg.removeChild(svg.firstChild);
      svg.setAttribute('width', map.clientWidth); svg.setAttribute('height', map.clientHeight);
      var taken = Object.keys(R).map(function (id) { return R[id]; }), bends = [];
      var lines = data.boundaries.map(function (b, i) {
        var a = R[b.from], z = R[b.to], p = plans[i], A = cell[b.from], Z = cell[b.to], pts, right = Z[0] > A[0];
        if (p.t === 'side') { var y = port(p.y, A[1]); pts = right ? [[a.r, y], [z.l, y]] : [[a.l, y], [z.r, y]]; }
        else if (p.t === 'down') { var x = a.l + (a.r - a.l) * (p.x.n + 1) / (slots[p.x.k] + 1); pts = Z[1] > A[1] ? [[x, a.b], [x, z.t]] : [[x, a.t], [x, z.b]]; }
        else {
          var ya = port(p.ya, A[1]), yz = port(p.yz, Z[1]), xa = gut(p.xa, p.ga), sa = p.ga === A[0] ? a.r : a.l, sz = p.gz === Z[0] ? z.r : z.l;
          if (!p.xz) pts = [[sa, ya], [xa, ya], [xa, yz], [sz, yz]];
          else { var xz = gut(p.xz, p.gz), yc = chan(p.yc, p.ch); pts = [[sa, ya], [xa, ya], [xa, yc], [xz, yc], [xz, yz], [sz, yz]]; }
        }
        bends.push(pts);
        var g = document.createElementNS(NS, 'g'), l = document.createElementNS(NS, 'polyline'), h = document.createElementNS(NS, 'polygon');
        var e = pts[pts.length - 1], q = pts[pts.length - 2], dx = Math.sign(e[0] - q[0]), dy = Math.sign(e[1] - q[1]);
        g.setAttribute('class', b.cls);
        l.setAttribute('points', pts.map(function (v) { return v.join(); }).join(' '));
        h.setAttribute('points', [e, [e[0] - 9 * dx - 4.5 * dy, e[1] - 9 * dy - 4.5 * dx], [e[0] - 9 * dx + 4.5 * dy, e[1] - 9 * dy + 4.5 * dx]].join(' '));
        g.appendChild(l); g.appendChild(h); svg.appendChild(g);
        return pts;
      });
      // labels: first free place along the line, longest stretch first
      buttons.map(function (x, i) { return { x: x, i: i, n: lines[i].length }; }).sort(function (a, b) { return a.n - b.n; }).forEach(function (o2) {
        var w = o2.x.offsetWidth / 2, h = o2.x.offsetHeight / 2, best = null, low = 1e9, pts = lines[o2.i], parts = [];
        for (var j = 1; j < pts.length; j++) parts.push([Math.abs(pts[j][0] - pts[j - 1][0]) + Math.abs(pts[j][1] - pts[j - 1][1]), pts[j - 1], pts[j]]);
        parts.sort(function (a, b) { return b[0] - a[0]; });
        parts.forEach(function (s, rank) {
          [.5, .35, .65, .22, .78, .12, .88].forEach(function (f, k) {
            var cx = s[1][0] + (s[2][0] - s[1][0]) * f, cy = s[1][1] + (s[2][1] - s[1][1]) * f, cost = rank * 3 + k;
            if (s[1][1] === s[2][1] && s[0] < 2 * w + 16) cost += 40;
            taken.forEach(function (t) {
              var ox = Math.min(cx + w, t.r) - Math.max(cx - w, t.l), oy = Math.min(cy + h, t.b) - Math.max(cy - h, t.t);
              if (ox > 0 && oy > 0) cost += 50 + ox * oy;
            });
            lines.forEach(function (other, n) {
              if (n === o2.i) return;
              for (var m = 1; m < other.length; m++) {
                var u = other[m - 1], v = other[m];
                if (Math.max(u[0], v[0]) > cx - w && Math.min(u[0], v[0]) < cx + w && Math.max(u[1], v[1]) > cy - h && Math.min(u[1], v[1]) < cy + h) cost += 12;
              }
            });
            if (cost < low) { low = cost; best = [cx, cy]; }
          });
        });
        o2.x.style.left = best[0] + 'px'; o2.x.style.top = best[1] + 'px';
        taken.push({ l: best[0] - w, r: best[0] + w, t: best[1] - h, b: best[1] + h });
      });
    }
    root.querySelectorAll('[data-am-all]').forEach(function (x) {
      x.addEventListener('click', function () { root.querySelectorAll('details.am-c').forEach(function (d) { d.open = x.getAttribute('data-am-all') === '1'; }); });
    });
    var first = data.boundaries.findIndex(function (b) { return b.state; });
    if (data.boundaries.length) say(data.boundaries[Math.max(0, first)], buttons[Math.max(0, first)]);
    root.querySelectorAll('details.am-c').forEach(function (d) { d.addEventListener('toggle', function () {
      var open = [0, 0, 0, 0];
      data.components.forEach(function (c) { if (el[c.id].open) open[c.at[0]] = 1; });
      map.style.gridTemplateColumns = open.map(function (o) { return o ? 'minmax(400px,2fr)' : 'minmax(172px,1fr)'; }).join(' ');
      map.style.minWidth = 400 + 172 * 4 + 228 * (open[0] + open[1] + open[2] + open[3]) + 'px';
      draw();
    }); });
    var ro = new ResizeObserver(draw);
    ro.observe(map); Object.keys(el).forEach(function (id) { ro.observe(el[id]); });
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(draw);
    draw();
  });
})();
"""
STATE_WORD = {"new": "New", "changed": "Changed", "removed": "Removed"}


def _e(s):
    return html.escape(s, quote=True)


def _p(s):
    return _e(s).replace("/", "/<wbr>")


def _tag(i):
    return "<em>%s</em>" % STATE_WORD[i["state"]] if i.get("state") else ""


def _box_html(c, marked):
    st = c.get("state") or ("dim" if marked else "")
    place_css = "grid-column:%d;grid-row:%d" % (c["at"][0] + 1, c["at"][1] + 1)
    counts = {}
    for key in ("parts", "stores", "flags"):
        for i in c[key]:
            if i.get("state"):
                counts[i["state"]] = counts.get(i["state"], 0) + 1
    if c.get("state") in ("new", "removed"):
        sub = STATE_WORD[c["state"]]
    elif c.get("state"):
        sub = ", ".join("%d %s" % (counts[s], s) for s in STATES if s in counts) or "Changed"
    else:
        sub = "outside service" if c.get("outside") else "%d part%s inside" % (len(c["parts"]), "" if len(c["parts"]) == 1 else "s")
    if c.get("doubt"):
        sub += DOUBT_PAGE
    head = "<b>%s</b><small>%s</small>" % (_e(c["name"]), _e(sub))
    if c.get("outside"):
        return '<div class="am-c outside %s" data-am="%s" style="%s"><div class="am-h">%s</div></div>' % (st, c["id"], place_css, head)
    first = lambda items: sorted(items, key=lambda i: not i.get("state"))
    news = [(i["state"], i["name"]) for key in ("parts", "stores", "flags") for i in c[key] if i.get("state")]
    if news:
        head += "<ul>%s%s</ul>" % ("".join('<li class="%s">%s</li>' % (st2, _p(n)) for st2, n in news[:6]),
                                   "<li class=\"more\">and %d more</li>" % (len(news) - 6) if len(news) > 6 else "")
    names = {p["id"]: p["name"] for p in c["parts"]}
    out = ["<p>%s</p>" % _e(c["does"])]
    if c["parts"]:
        out.append("<ul>%s</ul>" % "".join('<li class="%s">%s<b>%s</b><span>%s</span><code>%s</code></li>' % (
            p.get("state", ""), _tag(p), _e(p["name"]), _e(p["does"]), _p(p["path"])) for p in first(c["parts"])))
    if c["links"]:
        out.append("<h4>How they work together</h4>" + "".join("<p>%s → %s: %s</p>" % (
            _e(names[l["from"]]), _e(names[l["to"]]), _e(l["label"])) for l in c["links"]))
    if c["stores"]:
        out.append("<h4>Saves in</h4><ul>%s</ul>" % "".join('<li class="%s">%s<b>%s</b>%s</li>' % (
            s.get("state", ""), _tag(s), _p(s["name"]),
            "<span>%s</span>" % _e(". ".join(x for x in (s.get("what"), "Kept: " + s["kept"] if s.get("kept") else "") if x))
            if s.get("what") or s.get("kept") else "") for s in first(c["stores"])))
    if c["flags"]:
        out.append("<h4>Switches</h4><ul>%s</ul>" % "".join('<li class="%s">%s<code>%s</code>%s</li>' % (
            f.get("state", ""), _tag(f), _e(f["name"]),
            "<span>%s</span>" % _e(". ".join(x for x in ("Default: " + f["default"] if f.get("default") else "",
                                                     "Off: " + f["off_means"] if f.get("off_means") else "") if x))
            if f.get("default") or f.get("off_means") else "") for f in first(c["flags"])))
    return '<details class="am-c %s" data-am="%s" style="%s"><summary class="am-h">%s</summary><div class="am-in">%s</div></details>' % (
        st, c["id"], place_css, head, "".join(out))


def touched(c):
    """Components whose own code changes: listed with a state, or with a part, store or flag that has one."""
    return [d["id"] for d in c["components"]]


def section(m, change=None):
    """The map as one HTML block. Put CSS and JS on the page once."""
    model = merged(m, change) if change else m
    by = {c["id"]: c for c in model["components"]}
    data = {"components": [{"id": c["id"], "at": c["at"]} for c in model["components"]],
            "boundaries": [{"from": b["from"], "to": b["to"], "label": b["label"], "through": b["through"], "carries": b["carries"].rstrip("."),
                            "a": by[b["from"]]["name"], "z": by[b["to"]]["name"], "state": b.get("state", ""), "proof": _proof(b),
                            "cls": b.get("state") or ("dim" if change else "")} for b in model["boundaries"]]}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    names = [by[i]["name"] for i in touched(change)] if change else []
    top = ""
    if change:
        n = len([b for b in change["boundaries"]])
        top = '<p class="am-touch"><b>Touches %d of %d components</b>%s and %d %s between them.%s</p>' % (
            len(names), len(model["components"]), " (%s)" % _e(", ".join(names)) if names else "",
            n, "boundary" if n == 1 else "boundaries", " Unchanged: " + _e(change["unchanged"]) if change.get("unchanged") else "")
    boxes = "".join(_box_html(c, bool(change)) for c in model["components"])
    return ('<div class="am">%s<div class="am-tools" hidden><button type="button" data-am-all="1">Open every component</button>'
            '<button type="button" data-am-all="0">Close all</button></div>'
            '<div class="am-scroll" tabindex="0" role="region" aria-label="Map of the components"><div class="am-map am-off">%s</div></div>'
            '<p class="am-pick" aria-live="polite">Choose a line\u2019s label to see what crosses that boundary.</p>%s'
            '<script type="application/json">%s</script></div>' % (top, boxes, _change_tables(change, by) if change else "", blob))


def _change_tables(c, by):
    def table(title, heads, rows):
        if not rows:
            return ""
        return "<h3>%s</h3><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (
            title, "".join("<th>%s</th>" % h for h in heads),
            "".join("<tr>%s</tr>" % "".join('<td data-l="%s">%s</td>' % (h, v) for h, v in zip(heads, r)) for r in rows))
    word = lambda i: "<em>%s</em>" % STATE_WORD[i["state"]]
    code = lambda s: "<code>%s</code>" % _e(s) if s else ""
    comps = [(word(d), _e(by[d["id"]]["name"]), _e(by[d["id"]]["does"]), ", ".join(code(p) for p in by[d["id"]].get("paths", [])))
             for d in c["components"] if d.get("state") in ("new", "removed")]
    parts = [(word(p), _e(by[d["id"]]["name"]), _e(p.get("name", p["id"])), _e(p.get("does", "")), code(p.get("path", "")))
             for d in c["components"] for p in d["parts"]]
    links = [(word(b), _e(by[b["from"]]["name"]) + " → " + _e(by[b["to"]]["name"]), _e(b.get("through", "")), _e(b.get("carries", "")))
             for b in c["boundaries"]]
    stores = [(word(s), _e(by[d["id"]]["name"]), _e(s["name"]), _e(s.get("what", "")), _e(s.get("kept", "not stated")))
              for d in c["components"] for s in d["stores"]]
    flags = [(word(f), _e(by[d["id"]]["name"]), code(f["name"]), _e(f.get("default", "not stated")), _e(f.get("off_means", "not stated")))
             for d in c["components"] for f in d["flags"]]
    tests = [(_e(s["when"]), _e(s["expect"]), TESTS[s["state"]]) for s in c["scenarios"]]
    return (table("Components", ("State", "Component", "What it does", "Where"), comps)
            + table("Parts inside components", ("State", "Component", "Part", "What it does", "Where"), parts)
            + table("Boundaries: how they interact", ("State", "Between", "Through", "What crosses"), links)
            + table("Where data is saved", ("State", "Component", "Place", "What", "Kept"), stores)
            + table("Switches", ("State", "Component", "Switch", "Default", "When it is off"), flags)
            + table("What is tested", ("When", "What should happen", "State"), tests))


def page(m, change=None):
    title = change["title"] if change else "%s: architecture" % m["project"]
    lead = change.get("why", "") if change else "Open a component to see inside it. Choose a label to see what crosses that boundary."
    note = "%s, design v%d" % (change["feature"], change["version"]) if change else "Made from %s" % MAP
    return _seal("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s</title><style>:root{color-scheme:light dark}:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}"
            "body{margin:0;font:16px/1.5 system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif}.am-page{padding:26px max(16px,calc((100%% - 1300px)/2)) 60px;min-height:100vh;background:var(--am-bg)}"
            ".am-page h1{font-size:clamp(26px,4vw,38px);line-height:1.15;margin:0 0 8px}.am-page>p{margin:0 0 8px;max-width:75ch}%s</style></head>\n"
            "<body><main class=\"am-page am-vars\"><h1>%s</h1><p>%s</p><p><small>%s</small></p>%s</main><script>%s</script></body></html>\n"
            % (_e(title), CSS.replace(".am{--am-bg", ".am,.am-vars{--am-bg").replace(":root:not([data-theme=light]) .am{", ":root:not([data-theme=light]) :is(.am,.am-vars){")
               .replace(":root[data-theme=dark] .am{", ":root[data-theme=dark] :is(.am,.am-vars){"), _e(title), _e(lead), _e(note), section(m, change), JS), 1)


# -- comparing with the code ----------------------------------------------
def git(root, *args, stdin=None):
    try:
        r = subprocess.run(("git", "-C", root) + args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise MapError("git can't be started; the map needs it")
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def covers(path, name):
    return path == "." or name == path or name.startswith(path + "/")


def _places(c):
    return c["paths"] + [p["path"] for p in c["parts"] if p.get("path")]


def owners(m, name):
    """Component ids for a file: the longest matching path wins; a tie belongs to all of them."""
    best, out = -1, []
    for c in m["components"]:
        hits = [0 if p == "." else len(p) for p in _places(c) if covers(p, name)]
        if hits and max(hits) >= best:
            out = out + [c["id"]] if max(hits) == best else [c["id"]]
            best = max(hits)
    return out


def _skipped(m, name):
    """The folder because of which a file isn't looked at, or None. A folder the map names is never skipped."""
    named = max([len(p) + 1 for c in m["components"] for p in _places(c) if p != "." and covers(p, name)] or [0])
    folders = name[named:].split("/")[:-1]
    for f in folders:
        if f in SKIP_ANYWHERE:
            return f
    return folders[0] if folders and not named and folders[0] in SKIP_ON_TOP + SKIP_AND_SAY else None


def _is_code(name):
    return name.lower().endswith(CODE) and not re.match(r"(test_.*|.*(_test|\.test|\.spec)\.\w+)\Z", name.split("/")[-1])


def _files(root):
    """{file: content id} for everything git tracks or would add, as it is on disk now; and the submodules among them."""
    listed = git(root, "ls-files", "-s", "-z")
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", "--")
    extra = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if listed is None or changed is None or extra is None:
        raise MapError("git could not list the files of this project")
    out, subs = {}, set()
    for row in filter(None, listed.split("\0")):
        info, name = row.split("\t", 1)
        out[name] = "link" if info.startswith("120000") else info.split()[1]
        if info.startswith("160000"):
            subs.add(name)
    for name in filter(None, (changed + extra).split("\0")):
        full = os.path.join(root, name)
        if name in subs or os.path.lexists(full):
            out[name] = "link" if os.path.islink(full) else ""
        else:
            out.pop(name, None)  # deleted, only not committed yet
    fresh = [n for n, v in out.items() if not v and n not in subs and "\n" not in n and _is_code(n) and os.path.isfile(os.path.join(root, n))]
    ids = (git(root, "hash-object", "--stdin-paths", stdin="".join("./%s\n" % n for n in fresh).encode("utf-8", "surrogateescape")) or "").split() if fresh else []
    out.update(zip(fresh, ids) if len(ids) == len(fresh) else ())
    for n in subs:
        if not out[n]:
            out[n] = (git(os.path.join(root, n), "rev-parse", "HEAD") or "").strip()
    return out, subs


def _own(m, name, subs):
    """Who owns a file. A submodule also belongs to whoever names something inside it."""
    return owners(m, name) or ([c["id"] for c in m["components"] if any(p.startswith(name + "/") for p in _places(c))] if name in subs else [])


def prints(root, m):
    """{component id: a short id of all its code as it is now}. It needs no history, so a squash merge or a shallow clone is fine."""
    files, subs = _files(root)
    out = {c["id"]: hashlib.sha256() for c in m["components"] if not c.get("outside")}
    for n in sorted(files):
        if (n in subs or _is_code(n)) and not _skipped(m, n):
            for cid in _own(m, n, subs):
                if cid in out:
                    out[cid].update(("%s\0%s\n" % (n, files[n])).encode("utf-8", "surrogateescape"))
    return {i: h.hexdigest()[:16] for i, h in out.items()}


# Text in quotes is kept (a route is one), so a comment sign inside it is not a comment.
_QUOTED = r"""(?P<keep>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)"""
_COMMENTS = {
    "hash": r'(?m:^[ \t]*)(?:\"\"\".*?\"\"\"|' + r"\'\'\'.*?\'\'\')" + r"|(?:(?<=\s)|\A)\#[^\n]*",
    "dash": r"/\*.*?\*/|--[^\n]*",
    "c": r"/\*.*?\*/|<!--.*?-->|//[^\n]*",
}
_COMMENTS["both"] = _COMMENTS["c"] + r"|(?:(?<=\s)|\A)\#(?!\[)[^\n]*"
_COMMENTS = {k: re.compile("%s|%s" % (v, _QUOTED) if k == "hash" else "%s|%s" % (_QUOTED, v), re.S) for k, v in _COMMENTS.items()}
_STYLE = dict([(e, "hash") for e in "py rb sh bash zsh pl r jl ex exs nim ps1 psm1".split()] + [(e, "dash") for e in "sql lua hs".split()]
              + [(e, "both") for e in ("php", "tf")])


def _has_symbol(root, path, symbol):
    """The name is in the code, not only in a comment. For Order.send, Order has to be there too, or in the file's path.
    For a route like POST /orders/{id}, its fixed start has to be there."""
    full = os.path.join(root, path)
    if not os.path.isfile(full) or os.path.getsize(full) > 20 * MAX_FILE:
        return False
    with open(full, encoding="utf-8", errors="replace") as f:
        text = f.read()
    style = _COMMENTS[_STYLE.get(path.rsplit(".", 1)[-1].lower(), "c")]
    text = style.sub(lambda g: g.group("keep") or " ", text)
    word = lambda w, where, flags=0: re.search(r"(?<![\w$])" + re.escape(w) + r"(?![\w$])", where, flags) is not None
    route = next((p for p in symbol.split() if "/" in p), None)
    if route:
        fixed = re.split(r"[{:<\[*]", route)[0].strip("/")
        return word(fixed, text, re.I) if fixed else "/" in text
    parts = [p for p in re.split(r"[.:# ]+", symbol.split("(")[0].strip()) if p] or [symbol]
    return word(parts[-1], text) and (len(parts) == 1 or word(parts[-2], text) or word(parts[-2], path))


def _inside(root, path):
    full = os.path.realpath(os.path.join(root, path))
    return os.path.exists(full) and (full + os.sep).startswith(os.path.realpath(root) + os.sep)


def _lookup(root):
    """here(path): "yes", "no", or "elsewhere" for what git knows but this copy didn't check out."""
    files, subs = _files(root)

    def here(p):
        if _inside(root, p):
            return "yes"
        if os.path.lexists(os.path.join(root, p)):
            return "no"  # a link that leads out or nowhere
        if any(p.startswith(n + "/") and not os.listdir(os.path.join(root, n)) for n in subs if os.path.isdir(os.path.join(root, n))):
            return "elsewhere"
        return "elsewhere" if any(covers(p, n) for n in files) else "no"
    return here


def _named_paths(m):
    return [p for c in m["components"] for p in _places(c) + ([c["notes"]] if c.get("notes") else [])] + [
        b["proof"]["path"] for b in m["boundaries"] if b.get("proof")]


def compare(root, m, pages=True):
    """Problems, one line each."""
    out, here = [], _lookup(root)
    for c in m["components"]:
        for p in c["paths"]:
            if here(p) == "no":
                out.append("%s: %s no longer exists" % (c["id"], p))
        for p in c["parts"]:
            if here(p["path"]) == "no":
                out.append("%s, part %s: %s no longer exists" % (c["id"], p["id"], p["path"]))
        if c.get("notes") and here(c["notes"]) == "no":
            out.append("%s: its notes %s no longer exist" % (c["id"], c["notes"]))
        if len(c["parts"]) > MAX_PARTS:
            out.append("%s: %d parts, the limit is %d; group them" % (c["id"], len(c["parts"]), MAX_PARTS))
    for b in m["boundaries"]:
        w, p = "%s to %s" % (b["from"], b["to"]), b.get("proof")
        if not p:
            out.append("%s: no proof; name the file and function where it happens" % w)
        elif here(p["path"]) == "no":
            out.append("%s: %s no longer exists" % (w, p["path"]))
        elif p.get("symbol") and here(p["path"]) == "yes" and not _has_symbol(root, p["path"], p["symbol"]):
            out.append("%s: %s is no longer in %s" % (w, p["symbol"], p["path"]))
    alone = {c["id"] for c in m["components"]} - {b[k] for b in m["boundaries"] for k in ("from", "to")}
    if len(m["components"]) > 1:
        out += ["%s: connects to nothing" % i for i in sorted(alone)]
    inner = [c for c in m["components"] if not c.get("outside")]
    for n, limit, what in ((len(inner), MAX_COMPONENTS, "components"), (len(m["boundaries"]), MAX_BOUNDARIES, "boundaries"),
                           (len(m["flows"]), MAX_FLOWS, "flows")):
        if n > limit:
            out.append("%d %s, the limit is %d; more than that can't be read at a glance" % (n, what, limit))
    for f in m["flows"]:
        if len(f["steps"]) > MAX_STEPS:
            out.append("flow %s: %d steps, the limit is %d" % (_show(f["title"]), len(f["steps"]), MAX_STEPS))
    files, subs = _files(root)
    lost = {}
    for n in files:
        if (n in subs or _is_code(n)) and not _skipped(m, n) and not _own(m, n, subs):
            k = "/".join(n.split("/")[:2]) if n.count("/") > 1 else n.split("/")[0]
            lost[k] = lost.get(k, 0) + 1
    for k in sorted(lost, key=lambda x: (-lost[x], x))[:12]:
        out.append("%s: %d code file%s that no component covers" % (k, lost[k], "" if lost[k] == 1 else "s"))
    if pages:
        for path, want in ((DOC, render_doc(m)), (PAGE, page(m))):
            have = _read(os.path.join(root, path))
            if have is None:
                out.append("%s is missing; run arch_map.py render" % path)
            elif state(have) == "old":
                out.append("%s is hand-written; %s" % (path, "with the owner's yes, run arch_map.py adopt, then render" if path == DOC
                                                       else "move it somewhere else, then run arch_map.py render"))
            elif state(have) == "edited":
                out.append("%s was edited by hand or has a merge conflict; move any edit to %s, then run arch_map.py render --force" % (path, MAP))
            elif not _same_page(have, want):
                out.append("%s is not up to date; run arch_map.py render" % path)
    return out


def verified(root, m, ids=None):
    """Record that these components (None: all) were compared with the code as it is now."""
    known = [c["id"] for c in m["components"]]
    for i in ids or ():
        if i not in known:
            raise MapError("no component %s; there are: %s" % (_show(i), ", ".join(known)))
    now = prints(root, m)
    for c in m["components"]:
        if c["id"] not in now:
            c.pop("checked", None)
        elif ids is None or c["id"] in ids:
            c["checked"] = now[c["id"]]


def notes(root, m):
    """What to read again, and what was left out. Not a failure: the code can change without the picture being wrong."""
    now, out = prints(root, m), []
    again = ["%s (%s)" % (c["id"], "code changed since it was compared" if c.get("checked") else "never compared")
             for c in m["components"] if c["id"] in now and c.get("checked") != now[c["id"]]]
    if again:
        out.append("Read again: " + ", ".join(again))
    here = _lookup(root)
    away = sorted({p for p in _named_paths(m) if here(p) == "elsewhere"})
    if away:
        out.append("Not checked out here: " + ", ".join(away))
    return out + _left_out(m, _files(root)[0])


def _left_out(m, names):
    left = {}
    for n in names:
        k = _skipped(m, n)
        if k in SKIP_AND_SAY and _is_code(n):
            left[k] = left.get(k, 0) + 1
    return ["Not compared: " + ", ".join("%s (%d code file%s)" % (k, left[k], "" if left[k] == 1 else "s") for k in sorted(left))] if left else []


def spill(root, m, change, base):
    """Components whose code changed since base but that the design doesn't mention, and files nobody owns. And what was left out."""
    if not re.match(r"[0-9A-Za-z][0-9A-Za-z._/~^-]{0,200}\Z", base) or git(root, "rev-parse", "--verify", "--quiet", base + "^{commit}") is None:
        raise MapError("--base is not a commit in this project: %s" % _show(base))
    names = git(root, "diff", "--name-only", "--no-renames", "-z", base, "--")
    extra = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if names is None or extra is None:
        raise MapError("git could not compare the project with %s" % base)
    full, known, out, seen, subs = merged(m, change), set(touched(change)), [], {}, _files(root)[1]
    for n in sorted(set((names + extra).split("\0"))):
        if not n or not (n in subs or _is_code(n)) or _skipped(full, n):
            continue
        own = _own(full, n, subs) or _own(m, n, subs)  # the old place, when the design moves it
        if not own:
            out.append("%s changed, but no component covers it" % n)
        elif not known & set(own):
            seen.setdefault(own[0], []).append(n)
    for cid in sorted(seen):
        files = seen[cid]
        out.append("%s changed, but the design doesn't mention it: %s%s" % (
            cid, ", ".join(files[:4]), " and %d more" % (len(files) - 4) if len(files) > 4 else ""))
    return out, _left_out(full, set((names + extra).split("\0")))


# -- files -----------------------------------------------------------------
def _read(path):
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise MapError("%s is not UTF-8 text" % path)
    except OSError as e:
        raise MapError("can't read %s: %s" % (path, e.strerror))


def _once(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("%s is there twice" % _show(k))
        out[k] = v
    return out


def _load(path):
    try:
        if os.path.getsize(path) > MAX_FILE:
            raise MapError("%s is larger than 1 MB" % path)
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f, object_pairs_hook=_once)
    except OSError as e:
        raise MapError("can't read %s: %s" % (path, e.strerror))
    except (ValueError, RecursionError) as e:
        raise MapError("%s is not valid JSON: %s" % (path, str(e)[:120]))


def _target(root, path):
    """Where a file really goes. A link inside the project is followed; one that leads out is refused."""
    full = os.path.realpath(path if os.path.isabs(path) else os.path.join(root, path))
    if not full.startswith(os.path.realpath(root) + os.sep):
        raise MapError("%s leads outside the project" % path)
    if os.path.isdir(full):
        raise MapError("%s is a folder" % path)
    return full


def _write(root, path, text):
    """Replace a file in one step."""
    full = _target(root, path)
    folder = os.path.dirname(full)
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".arch_map.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.chmod(tmp, os.stat(full).st_mode & 0o777 if os.path.exists(full) else 0o644)
            os.replace(tmp, full)
        except BaseException:
            os.unlink(tmp)
            raise
    except OSError as e:
        raise MapError("can't write %s: %s" % (path, e.strerror))


def dump(m):
    """map.json as people edit it: empty lists left out, one item per line."""
    def tidy(c):
        return {k: v for k, v in c.items() if k == "paths" or v not in ([], None, False)}
    top = [("project", m["project"])]
    j = lambda v: json.dumps(v, ensure_ascii=False)
    comps = []
    for c in m["components"]:
        c = tidy(c)
        rows = ["      %s: %s" % (j(k), "[\n%s\n      ]" % ",\n".join("        " + j(i) for i in v)
                if isinstance(v, list) and v and isinstance(v[0], dict) else j(v)) for k, v in c.items()]
        comps.append("    {\n%s\n    }" % ",\n".join(rows))
    out = ["  %s: %s" % (j(k), j(v)) for k, v in top]
    out.append('  "components": [\n%s\n  ]' % ",\n".join(comps))
    out.append('  "boundaries": [\n%s\n  ]' % ",\n".join("    " + j(b) for b in m["boundaries"]))
    if m["flows"]:
        out.append('  "flows": [\n%s\n  ]' % ",\n".join("    " + j({"title": f["title"], "steps": [tidy(s) for s in f["steps"]]}) for f in m["flows"]))
    return "{\n%s\n}\n" % ",\n".join(out)


def _may_replace(root, path=None, force=False):
    """Only what this script made and nobody edited is replaced. Every page is looked at before anything is said."""
    old, edited = [], []
    for p in [path] if path else [DOC, PAGE]:
        _target(root, p)
        have = _read(os.path.join(root, p))
        {"old": old, "edited": edited, "map": []}[state(have) if have is not None else "map"].append(p)
    if path and (old or edited):
        raise MapError("%s is not as this script made it, so it was left alone; delete it or move it, then run this again" % path)
    if old:
        raise MapError("%s: hand-written, so left alone. %s" % (" and ".join(old), " ".join(
            "With the owner's agreement, run arch_map.py adopt first." if p == DOC else "Move %s somewhere else first." % PAGE for p in old)))
    if edited and not force:
        raise MapError("%s: edited by hand or in a merge conflict, so left alone. Move any edit to %s, then use render --force" % (" and ".join(edited), MAP))


def render(root, m, force=False):
    m = _again(m)
    _may_replace(root, force=force)
    now = prints(root, m)
    _write(root, MAP, dump(m))
    for c in m["components"]:  # only on the pages: in map.json it would conflict in every pair of branches
        c["doubt"] = c["id"] in now and c.get("checked") != now[c["id"]]
    _write(root, DOC, render_doc(m))
    _write(root, PAGE, page(m))


def apply(root, path):
    """Merge a change into the map. The old map is kept beside the change first, so an interrupted run can be finished."""
    _, old, c, there = _place_change(root, path)
    now = read_map(_load(os.path.join(root, MAP)))
    if there == "all":
        pages = [_read(os.path.join(root, p)) for p in (DOC, PAGE)]
        if all(t and _same_page(t, want) for t, want in zip(pages, (render_doc(now), page(now)))):
            return "Already in the map; nothing to do."
        render(root, now)
        return "Already in the map; the pages are made again. Run check."
    if there != "none":
        raise MapError("%s has neither the old nor the new version of: %s. If the map is right, correct the change; if the change is right, "
                       "correct the map; then run render" % (MAP, ", ".join(there)))
    new = merged(old, c, applied=True)
    _may_replace(root)
    _write(root, os.path.join(os.path.dirname(os.path.abspath(path)), BEFORE), dump(now))
    verified(root, new, [i for i in touched(c) if i in [x["id"] for x in new["components"]]])
    render(root, new)
    left = [f["title"] for f in new["flows"]]
    return "\n".join(["Dropped the flow \"%s\": it used a removed component. Write a new one if it still happens." % f["title"]
                      for f in old["flows"] if f["title"] not in left] + ["Merged into the map. Run check."])


def _joined_notes(folder):
    return "".join(_read(os.path.join(folder, n)) or "" for n in sorted(os.listdir(folder)) if n.endswith(".md"))


def adopt(root):
    """Move every section of a hand-written document to a notes file of its own, word for word. Returns the files and
    the relative links in them, which now start from another folder."""
    text = _read(os.path.join(root, DOC))
    if text is None:
        raise MapError("there is no %s" % DOC)
    if state(text) != "old":
        raise MapError("%s was made from the map already" % DOC)
    _target(root, DOC)
    folder = _target(root, NOTES + "/x")[:-2]
    pieces, fence = [[]], False
    for line in text.splitlines(True):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        if line.startswith("## ") and not fence:
            pieces.append([])
        pieces[-1].append(line)
    pieces = [p for p in pieces if p]
    if not (os.path.isdir(folder) and os.listdir(folder)):
        tmp = None
        try:
            os.makedirs(os.path.dirname(folder), exist_ok=True)
            tmp = tempfile.mkdtemp(dir=os.path.dirname(folder), prefix=".notes.")
            for n, lines in enumerate(pieces):
                head = lines[0][3:] if lines[0].startswith("## ") else "start of the document"
                slug = re.sub(r"[^a-z0-9]+", "-", head.lower()).strip("-")[:50].strip("-") or "section"
                with open(os.path.join(tmp, "%0*d-%s.md" % (max(2, len(str(len(pieces)))), n, slug)), "w", encoding="utf-8", newline="") as f:
                    f.write("".join(lines))
            if _joined_notes(tmp) != text:
                raise MapError("the notes don't add up to the old document, so it was left in place")
            os.chmod(tmp, 0o755)
            if os.path.isdir(folder):
                os.rmdir(folder)
            os.rename(tmp, folder)
        except OSError as e:
            raise MapError("can't write %s: %s" % (NOTES, e.strerror))
        finally:
            if tmp and os.path.isdir(tmp):
                shutil.rmtree(tmp)
    elif _joined_notes(folder) != text:
        raise MapError("%s is not empty; nothing was moved" % NOTES)
    links = sorted(set(re.findall(r"\]\((?![a-zA-Z][a-zA-Z0-9+.-]*:|[#/<])([^)\s]+)", text)))
    os.unlink(os.path.join(root, DOC))
    return sorted(os.listdir(folder)), links


AGENTS_MARK, AGENTS_END = "tlmforge-architecture-map:start", "<!-- tlmforge-architecture-map:end -->"
AGENTS = """
## Architecture map

`%s` describes every component, what is inside it, and each boundary between components. `%s` is made from it.
Whichever coding agent you are, for every change that is more than a small fix:
- Before you write code, read the components you will touch. Show the user on that map what is new, changed or removed: components, how
  they interact, where data is saved, and switches. Say so if the change reaches more components than expected.
- Cross a boundary only through what the map names. A new way across is a change to the map.
- If building or debugging changes the design, update the map first and tell the user.
- Finish by updating the map and making the page again (`arch_map.py render`, then `check`, from the TLM Forge plugin). Without the
  script, edit `map.json` only and say that the page must be made again.
""" % (MAP, DOC)


def agents_block(text=AGENTS):
    """The note with a checksum in its first line, so a rule somebody adds between the lines is noticed and kept."""
    return "<!-- %s %s -->%s%s" % (AGENTS_MARK, _sum(text)[:12], text, AGENTS_END)


def agents_note(root):
    """Put the note in AGENTS.md, and in CLAUDE.md if the project has one. Everything else in them stays; both or none are written."""
    todo, seen = [], set()
    for name in ("AGENTS.md", "CLAUDE.md"):
        full = _target(root, name)
        have = _read(full)
        if have is None and name == "CLAUDE.md" or full in seen:
            continue
        seen.add(full)
        crlf = "\r\n" in (have or "")
        text = (have or "").replace("\r\n", "\n") if crlf else have or ""
        got = re.search(r"<!-- %s ([0-9a-f]{12}) -->(.*?)%s" % (re.escape(AGENTS_MARK), re.escape(AGENTS_END)), text, re.S)
        if text.count(AGENTS_MARK) != text.count(AGENTS_END) or text.count(AGENTS_END) > 1 or bool(got) != (AGENTS_END in text):
            raise MapError("%s has a broken architecture note; fix its start and end lines by hand. Nothing was written" % name)
        if got:
            if _sum(got.group(2))[:12] != got.group(1):
                raise MapError("somebody edited the architecture note in %s; move their text outside its start and end lines, then delete the "
                               "note. Nothing was written" % name)
            new = text if _plain(got.group()) == _plain(agents_block()) else text[:got.start()] + agents_block() + text[got.end():]
        else:
            new = text + ("" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n") + agents_block() + "\n"
        if new != text:
            todo.append((name, new.replace("\n", "\r\n") if crlf else new))
    for name, new in todo:
        _write(root, name, new)
    return [name for name, _ in todo]


# -- command line ----------------------------------------------------------
def project_root(start):
    top = git(start, "rev-parse", "--show-toplevel")
    if top is None:
        raise MapError("not inside a git project")
    return top.rstrip("\r\n")


def main(argv=None):
    p = argparse.ArgumentParser(prog="arch_map.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", help="project folder (default: the git project of the current folder)")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("render")
    s.add_argument("--verified", nargs="*", metavar="ID")
    s.add_argument("--force", action="store_true")
    s = sub.add_parser("show")
    s.add_argument("ids", nargs="+")
    sub.add_parser("check")
    for name in ("change", "spill", "apply"):
        s = sub.add_parser(name)
        s.add_argument("file")
        if name == "change":
            s.add_argument("--page", action="store_true")
        if name == "spill":
            s.add_argument("--base", required=True)
    sub.add_parser("adopt")
    s = sub.add_parser("agents-note")
    s.add_argument("--write", action="store_true")
    a = p.parse_args(argv)
    if not a.cmd:
        p.print_help()
        return 2
    for out in (sys.stdout, sys.stderr):  # a Windows console can't show every letter otherwise
        if hasattr(out, "reconfigure"):
            out.reconfigure(encoding="utf-8", errors="replace")
    try:
        root = project_root(a.root or os.getcwd())
        if a.root and os.path.realpath(a.root) != os.path.realpath(root):
            raise MapError("--root must be the top folder of the project, %s" % root)
        if a.cmd == "adopt":
            made, links = adopt(root)
            print("Moved %d sections, word for word, to %s. Now write %s and run render." % (len(made), NOTES, MAP))
            if links:
                print("These links in them started from docs/, so they lead nowhere now: " + ", ".join(links))
            return 0
        if a.cmd == "agents-note":
            print("\n".join("Updated " + n for n in agents_note(root)) or "Nothing to change." if a.write else AGENTS.strip("\n"))
            return 0
        if a.cmd in ("change", "spill"):
            raw, m, c = load_change(root, a.file)
            if a.cmd == "spill":
                found, left = spill(root, m, c, a.base)
                print("\n".join((found or ["Only the components in the design changed."]) + left))
                return 1 if found else 0
            if a.page:
                out = os.path.join(os.path.dirname(os.path.abspath(a.file)), "map.html")
                _may_replace(root, out)
                _write(root, out, page(m, c))
                print(out)
            names = {x["id"]: x["name"] for x in merged(m, c)["components"]}
            print("Touches %d of %d components: %s" % (len(touched(c)), len(names), ", ".join(names[i] for i in touched(c))))
            return 0
        if a.cmd == "apply":
            print(apply(root, a.file))
            return 0
        m = read_map(_load(os.path.join(root, MAP)))
        if a.cmd == "render":
            if a.verified is not None:
                verified(root, m, a.verified or None)
            render(root, m, a.force)
            print("%s\n%s" % (DOC, PAGE))
        elif a.cmd == "show":
            by = {c["id"]: c for c in m["components"]}
            lost = [i for i in a.ids if i not in by]
            if lost:
                raise MapError("no component %s; there are: %s" % (", ".join(lost), ", ".join(by)))
            print("\n".join("\n".join(_doc_component(by[i], m, by)) for i in a.ids))
        elif a.cmd == "check":
            found = compare(root, m)
            fine = "The map matches the code: %d components, %d boundaries." % (len(m["components"]), len(m["boundaries"]))
            print("\n".join((found or [fine if m["components"] else "No components yet, and no code to put in them."]) + notes(root, m)))
            return 1 if found else 0
        return 0
    except MapError as e:
        print("arch_map.py: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
