"""Model and effort per agent, read from `~/.claude/tlmforge/models.json`.

An agent runs on the session's model, the one the user chose, unless the user set another
in that file. This module never picks a model itself.

SKILL.md "Model & effort defaults" carries the same rules, so a client without this helper
behaves the same. The helper applies them deterministically and seeds the file.

Slots:
  main                   orchestrator (its model is the session's; only effort applies)
  design                 Stage 2 design pass
  plan_review_architect  Stage 3 architect-reviewer
  implementation         Stage 4 build
  code_review            tester, code-reviewer
  other_review           threat-modeler, red-team-reviewer, phase-auditor, ux-reviewer
  final_audit            Stage 5 phase-auditor (Medium) / architect-reviewer (Deep)

A slot value is a model name or an object {"model", "effort"}. A bad entry is dropped with a
warning. Nothing in the file can raise or block a run.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Iterable, Optional

SESSION_MODEL = "session"
_SESSION_WORDS = frozenset({SESSION_MODEL, "inherit"})

ALLOWED_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})

PATHS = ("light", "medium", "deep")

_AGENT_SLOTS = {
    "main": "high",
    "design": "xhigh",
    "plan_review_architect": "high",
    "implementation": "high",
    "code_review": "high",
    "other_review": "high",
    "final_audit": "high",
}
DEFAULT_EFFORTS: dict = {
    "light": {"main": "high", "implementation": "high"},
    "medium": dict(_AGENT_SLOTS),
    "deep": dict(_AGENT_SLOTS),
}

# Earlier versions had one `review` slot. It still sets both of its successors.
_OLD_SLOTS = {"review": ("code_review", "other_review")}

DEFAULT_CONFIG_PATH = Path.home() / ".claude" / "tlmforge" / "models.json"

# Files seeded by earlier versions start with this note and hold fable for `design` and opus for
# every other slot. A value equal to its seed was not chosen by the user.
_OLD_SEED_NOTE = "TLM Forge per-agent model"
_OLD_SEED_MODELS = {"design": "fable"}
_OLD_SEED_DEFAULT = "opus"

# Pure ASCII: json.dumps would otherwise write \uXXXX escapes into the template.
_HELP_NOTE = (
    "TLM Forge agent settings. Every agent runs on your session's model. To give one agent "
    "another model, add a \"model\" to its slot (see _example): opus, sonnet, haiku or fable. "
    "A family name follows its latest version. Efforts: low, medium, high, xhigh. An invalid "
    "entry is ignored; a broken file never blocks a run. Delete this file to go back to the "
    "defaults."
)
_EXAMPLE_NOTE: dict = {"medium": {"implementation": {"model": "sonnet", "effort": "high"}}}

SLOT_AGENTS: dict = {
    "main": "orchestrator (main agent)",
    "design": "architect-reviewer, Stage 2 design pass",
    "plan_review_architect": "architect-reviewer, Stage 3 plan review",
    "implementation": "main agent + general-purpose fan-out",
    "code_review": "tester, code-reviewer",
    "other_review": "threat-modeler, red-team-reviewer, phase-auditor, ux-reviewer",
    "final_audit": "phase-auditor (Medium) / architect-reviewer (Deep)",
}

_FAMILY = r"(?P<family>opus|sonnet|haiku|fable)"
_TAIL = r"(?:[-@]\d{8})?(?:\[1m\])?"
_MODEL_PATTERNS = (
    # sonnet, sonnet 5.5, claude-sonnet-5-5, claude-haiku-4-5-20251001, claude-opus-4-8[1m]
    re.compile(rf"(?:claude[- ])?{_FAMILY}(?:[- ](?P<major>\d{{1,2}})(?:[.-](?P<minor>\d{{1,2}}))?)?{_TAIL}"),
    # claude-3-5-sonnet-20241022
    re.compile(rf"claude-(?P<major>\d{{1,2}})(?:-(?P<minor>\d{{1,2}}))?-{_FAMILY}{_TAIL}"),
)


def parse_model(value: object) -> Optional[tuple]:
    """(family, (major, minor)) for a Claude model name, (family, None) when it names no
    version, None when it is not a Claude model name."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    for pattern in _MODEL_PATTERNS:
        m = pattern.fullmatch(text)
        if m:
            version = (int(m["major"]), int(m["minor"] or 0)) if m["major"] else None
            return m["family"], version
    return None


def _sets_an_agents_model(path: str, slot: str) -> bool:
    """False where a model in the file has no effect: Light launches no agents, and the main
    agent already runs on the model the user picked."""
    return path != "light" and slot != "main" and (slot in DEFAULT_EFFORTS[path] or slot in _OLD_SLOTS)


def _label(family: str, version: tuple) -> str:
    major, minor = version
    return f"{family.capitalize()} {major}.{minor}" if minor else f"{family.capitalize()} {major}"


def _is_comment_key(key: str) -> bool:
    """JSON has no comments; `//` and `_name` keys stand in for them."""
    return key == "//" or key.startswith("_")


def _is_old_seed(config: dict) -> bool:
    return str(config.get("//", "")).startswith(_OLD_SEED_NOTE)


def resolve_assignments(path: str, overrides: Optional[dict] = None) -> tuple[dict, list]:
    """({slot: {"model", "effort"}}, warnings) for ``path`` with the user's file applied.

    ``model`` is SESSION_MODEL or a family name. Claude Code launches an agent by family, so
    an entry that names a version resolves to its family. Model and effort are checked
    separately: one bad piece does not discard the other.

    Raises ValueError for an unknown ``path``; never for anything in ``overrides``.
    """
    if path not in DEFAULT_EFFORTS:
        raise ValueError(f"unknown recipe path {path!r}; expected one of {PATHS}")

    assigned = {s: {"model": SESSION_MODEL, "effort": e} for s, e in DEFAULT_EFFORTS[path].items()}
    warnings: list = []
    overrides = overrides or {}
    old_seed = _is_old_seed(overrides)
    ignored_seed = False

    for ov_path, slots in overrides.items():
        if _is_comment_key(ov_path):
            continue
        if ov_path not in DEFAULT_EFFORTS:
            warnings.append(f"unknown path {ov_path!r} ignored")
            continue
        if not isinstance(slots, dict):
            warnings.append(f"path {ov_path!r} is not an object; ignored")
            continue
        if ov_path != path:
            continue
        # Old slot names first, so a specific slot wins whatever the order in the file.
        for slot, value in sorted(slots.items(), key=lambda kv: kv[0] not in _OLD_SLOTS):
            if _is_comment_key(slot):
                continue
            targets = [s for s in _OLD_SLOTS.get(slot, (slot,)) if s in assigned]
            where = f"{ov_path}.{slot}" if slot.isascii() else f"{ov_path}.{slot!r}"
            if not targets:
                warnings.append(f"{where} is an unknown slot; ignored")
                continue
            if old_seed and value == _OLD_SEED_MODELS.get(slot, _OLD_SEED_DEFAULT):
                ignored_seed = True
                continue
            if isinstance(value, str):
                value = {"model": value}
            if not isinstance(value, dict):
                warnings.append(f"{where}={value!r} is not a model name or an object; ignored")
                continue
            for key, piece in value.items():
                if key == "model" and not _sets_an_agents_model(path, slot):
                    if str(piece).strip().lower() not in _SESSION_WORDS:
                        why = ("the main agent runs on the model you pick with /model" if slot == "main"
                               else "Light launches no agents")
                        warnings.append(f"{where}: {why}; model ignored")
                    continue
                if key == "model":
                    if isinstance(piece, str) and piece.strip().lower() in _SESSION_WORDS:
                        piece = SESSION_MODEL
                    else:
                        parsed = parse_model(piece)
                        if parsed is None:
                            warnings.append(f"{where}: {piece!r} is not a Claude model; ignored")
                            continue
                        piece = parsed[0]
                elif key == "effort":
                    if not isinstance(piece, str) or piece not in ALLOWED_EFFORTS:
                        warnings.append(
                            f"{where}: {piece!r} is not an effort {sorted(ALLOWED_EFFORTS)}; ignored")
                        continue
                else:
                    warnings.append(f"{where} has unknown key {key!r}; ignored")
                    continue
                for target in targets:
                    assigned[target][key] = piece

    if ignored_seed:
        warnings.append(
            "entries still set to what an earlier version of TLM Forge wrote (design: fable, others: "
            "opus) are ignored. To keep one, write it as {\"model\": \"opus\"}")
    return assigned, warnings


def find_outdated(overrides: dict, latest: Iterable[str]) -> list:
    """[(slot, configured, newest)] for each entry older than the newest version of its family
    in ``latest``, the model ids the session knows about. A family that is not listed there is
    skipped: this never guesses."""
    newest: dict = {}
    for name in latest:
        family, version = parse_model(name) or (None, None)
        if version:
            newest[family] = max(version, newest.get(family, version))

    outdated = []
    for path in PATHS:
        slots = overrides.get(path)
        if not isinstance(slots, dict):
            continue
        for slot, value in slots.items():
            if not _sets_an_agents_model(path, slot):
                continue
            family, version = parse_model(value.get("model") if isinstance(value, dict) else value) or (None, None)
            if version and family in newest and version < newest[family]:
                outdated.append((f"{path}.{slot}", _label(family, version), _label(family, newest[family])))
    return outdated


def outdated_message(outdated: list, config_path: object) -> str:
    """The warning for ``find_outdated``'s result, ending in one question. Empty if none."""
    if not outdated:
        return ""
    groups: dict = {}
    for where, configured, newest in outdated:
        groups.setdefault((configured, newest), []).append(where)
    lines = [
        f"You are relying on an outdated model: {configured} ({', '.join(places)}). The latest is {newest}."
        for (configured, newest), places in groups.items()
    ]
    lines.append(f"Should I update {config_path} to the latest?")
    return "\n".join(lines)


def load_user_config(config_path: Optional[Path] = None) -> tuple[dict, list]:
    """The user's file as (data, warnings). A missing file is normal: ({}, []). An unreadable
    one is ({}, [warning]), never an exception."""
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}, []
    except (OSError, ValueError, RecursionError) as e:  # ValueError: bad JSON or bad UTF-8
        return {}, [f"could not read {path}: {e}; using defaults"]
    if not isinstance(data, dict):
        return {}, [f"{path} must hold a JSON object; using defaults"]
    return data, []


def effective_assignments(path: str, config_path: Optional[Path] = None) -> tuple[dict, list]:
    """resolve_assignments() with the overrides read from the user's file."""
    overrides, load_warnings = load_user_config(config_path)
    assigned, warnings = resolve_assignments(path, overrides)
    return assigned, load_warnings + warnings


def default_config_json() -> str:
    """The template a new client is seeded with: efforts only. models.default.json is this text."""
    obj: dict = {"//": _HELP_NOTE, "_example": _EXAMPLE_NOTE}
    for path in PATHS:
        obj[path] = {slot: {"effort": effort} for slot, effort in DEFAULT_EFFORTS[path].items()}
    return json.dumps(obj, indent=2) + "\n"


def seed_default_config(config_path: Optional[Path] = None) -> str:
    """Write the template if the file is absent. Returns "created", "exists" or "error"; never
    overwrites and never raises, because it runs in a SessionStart hook."""
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    try:
        if path.exists():
            return "exists"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(default_config_json(), encoding="utf-8")
        return "created"
    except OSError:
        return "error"


def render_table(path: str, overrides: Optional[dict] = None,
                 config_path: Optional[Path] = None) -> str:
    """Which agents run on ``path``, on which model and effort. Uses ``overrides`` if given,
    otherwise the user's file."""
    if overrides is not None:
        assigned, warnings = resolve_assignments(path, overrides)
    else:
        assigned, warnings = effective_assignments(path, config_path)

    header = ("Slot", "Agent(s)", "Model", "Effort")
    rows = [
        (slot, SLOT_AGENTS[slot],
         "your session's model" if a["model"] == SESSION_MODEL else a["model"], a["effort"])
        for slot, a in assigned.items()
    ]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(4)]
    out = [f"Agents and models: {path.upper()} path"]
    for r in [header, tuple("-" * w for w in widths), *rows]:
        out.append("  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip())
    out += ["", f"To change a model or effort, edit {config_path or DEFAULT_CONFIG_PATH}"]
    out += [f"warning: {w}" for w in warnings]
    return "\n".join(out)


def _main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Model and effort per agent for the TLM Forge recipe.")
    parser.add_argument("path", nargs="?", choices=PATHS, help="recipe intensity")
    parser.add_argument("--config", type=Path, default=None,
                        help=f"file to read or seed (default: {DEFAULT_CONFIG_PATH})")
    parser.add_argument("--latest", default="", metavar="ID[,ID...]",
                        help="newest model ids the session knows; warns about older ones in the file")
    parser.add_argument("--init", action="store_true",
                        help="seed the file if absent; prints nothing on stdout (SessionStart hook)")
    parser.add_argument("--table", action="store_true", help="print a table instead of JSON")
    parser.add_argument("--emit-default", action="store_true",
                        help="print the template (regenerates models.default.json)")
    args = parser.parse_args(argv)
    config_path = args.config or DEFAULT_CONFIG_PATH

    if args.emit_default:
        sys.stdout.write(default_config_json())
        return 0
    if args.init:
        print(f"model config {seed_default_config(config_path)}: {config_path}", file=sys.stderr)
        return 0
    if not args.path:
        parser.error("a path (light|medium|deep) is required unless --init/--emit-default")

    overrides, _ = load_user_config(config_path)
    latest = [name.strip() for name in args.latest.split(",") if name.strip()]
    for name in latest:
        if parse_model(name) is None:
            print(f"warning: cannot read model id {name!r} in --latest; not checked", file=sys.stderr)
    notice = outdated_message(find_outdated(overrides, latest), config_path)

    if args.table:
        print(render_table(args.path, config_path=config_path))
        if notice:
            print(f"\n{notice}")
        return 0

    assigned, warnings = effective_assignments(args.path, config_path)
    for line in [f"warning: {w}" for w in warnings] + ([notice] if notice else []):
        print(line, file=sys.stderr)
    print(json.dumps(assigned, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
