"""Per-stage model assignment for the feature-development recipe.

Single source of truth for the model each agent launches with, described in
human-readable form under SKILL.md "Model & effort defaults". SKILL.md cites
this file; tests import it; the recipe invokes it at runtime.

Why a module and not just a table: the recommended assignment is only a
*default*. The user overrides it — globally for the whole machine — by editing
`~/.claude/tlmforge/models.json`. That file lives outside the repo, so the
effective assignment can only be known by reading it at run time. The recipe
runs this module's CLI to get the effective map; a static table in SKILL.md
cannot reflect a user override.

Effort (high | medium | low, default high) rides alongside the model: a slot
value in models.json is either a model string or an object {"model", "effort"}.
The recipe text carries the same rules; this module is the optional
deterministic helper.

Rule (recommended defaults):
  - Stage 2 design pass  -> Fable   (Medium + Deep)
  - Stage 3 plan review architect -> Opus (Medium + Deep)
  - Deep Stage 5 final architect audit -> Opus by default (Fable is a fine
    override there — the design author's judgment on the final read)
  - Everything else -> Opus. Light is all-Opus; Fable never appears on Light.

Slots (keys in each path's map):
  main                   orchestrator
  design                 Stage 2 design pass (Medium fix plan / Deep master plan)
  plan_review_architect  Stage 3 architect-reviewer (design critique)
  implementation         Stage 4 impl (main agent + general-purpose fan-out)
  review                 tester / code-reviewer / threat-modeler /
                         red-team-reviewer / phase-auditor / ux-reviewer
  final_audit            Medium Stage 5 phase-auditor / Deep Stage 5 architect

Everything fails safe to the defaults: an unreadable, malformed, or partially
invalid override never blocks a run and never yields a model outside
ALLOWED_MODELS or an effort outside ALLOWED_EFFORTS — the offending entry is
dropped and a warning is emitted.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

# The harness model aliases the recipe may launch with.
ALLOWED_MODELS = frozenset({"opus", "fable"})

# The effort levels the recipe may launch with. Default is high everywhere.
ALLOWED_EFFORTS = frozenset({"high", "medium", "low"})
DEFAULT_EFFORT = "high"

PATHS = ("light", "medium", "deep")

# Recommended defaults. A user override (see load_user_config) beats any row.
DEFAULT_MODELS: dict = {
    "light": {
        "main": "opus",
        "implementation": "opus",
    },
    "medium": {
        "main": "opus",
        "design": "fable",               # Stage 2 fix plan — design pass
        "plan_review_architect": "opus", # Stage 3 architect review
        "implementation": "opus",
        "review": "opus",
        "final_audit": "opus",           # Stage 5 phase-auditor
    },
    "deep": {
        "main": "opus",
        "design": "fable",               # Stage 2 master plan — design pass
        "plan_review_architect": "opus", # Stage 3 architect review
        "implementation": "opus",
        "review": "opus",
        "final_audit": "opus",           # Stage 5 architect (Fable permitted)
    },
}

# Global, machine-wide, user-editable override file.
DEFAULT_CONFIG_PATH = Path.home() / ".claude" / "tlmforge" / "models.json"

# One-line help baked into the shipped template as a JSON "//" comment key.
# Pure ASCII (json.dumps defaults to ensure_ascii=True; a non-ASCII char would
# emit an escaped \uXXXX sequence into the shipped template).
_HELP_NOTE = (
    "TLM Forge per-agent model and effort config. Edit any value below to override the "
    "recommended default; the recipe uses this file when present. A slot value is either "
    "a model string (effort stays high) or an object with model and/or effort keys (see "
    "_example). Allowed models: opus, fable. Allowed efforts: high, medium, low (default "
    "high). Slots: main, design, plan_review_architect, implementation, review, "
    "final_audit. Any invalid entry (unknown path/slot, unknown model or effort, or a "
    "wrong value type) or a malformed file falls back to the built-in default; a broken "
    "file never blocks a run. Delete this file to return fully to defaults."
)

# Shown in the shipped template under the "_example" comment key: the object form.
# Never applied (underscore keys are documentation) — it exists so effort is discoverable.
_EXAMPLE_NOTE: dict = {"medium": {"design": {"model": "fable", "effort": "medium"}}}

# Human-readable description of which agents each slot covers — shown in the table.
SLOT_AGENTS: dict = {
    "main": "orchestrator (main agent)",
    "design": "architect-reviewer — Stage 2 design pass",
    "plan_review_architect": "architect-reviewer — Stage 3 plan review",
    "implementation": "main agent + general-purpose fan-out",
    "review": "tester, code-reviewer, threat-modeler, red-team-reviewer, phase-auditor, ux-reviewer",
    "final_audit": "phase-auditor (Medium) / architect-reviewer (Deep)",
}


def _is_comment_key(key: str) -> bool:
    """True for documentation keys in the JSON (JSON has no real comments)."""
    return key == "//" or key.startswith("_")


def resolve_assignments(path: str, overrides: Optional[dict] = None) -> tuple[dict, list]:
    """Effective {slot: {"model", "effort"}} for ``path`` with ``overrides`` merged on top.

    Args:
        path: one of PATHS ("light" | "medium" | "deep").
        overrides: an all-paths override map. A slot value is either a model
            string, e.g. {"deep": {"final_audit": "fable"}}, or an object with
            optional "model" / "effort" keys, e.g.
            {"medium": {"design": {"model": "fable", "effort": "medium"}}}.
            May be None or partial.

    Returns:
        (assigned, warnings). ``assigned`` is a fresh dict of fresh dicts (never
        the module default). Every slot starts at its DEFAULT_MODELS model and
        DEFAULT_EFFORT. Each override piece is applied only if its path is known,
        its slot exists in that path's defaults, and its value is allowed
        (ALLOWED_MODELS / ALLOWED_EFFORTS); otherwise that piece is dropped and
        a warning is recorded. Model and effort are validated independently.

    Raises:
        ValueError: if ``path`` is not a known recipe path.
    """
    if path not in DEFAULT_MODELS:
        raise ValueError(f"unknown recipe path {path!r}; expected one of {PATHS}")

    assigned = {
        slot: {"model": model, "effort": DEFAULT_EFFORT}
        for slot, model in DEFAULT_MODELS[path].items()
    }
    warnings: list = []

    if not overrides:
        return assigned, warnings

    for ov_path, slots in overrides.items():
        if _is_comment_key(ov_path):
            continue  # "//" / "_note" style keys document the file; not a path
        if ov_path not in DEFAULT_MODELS:
            warnings.append(f"override for unknown path {ov_path!r} ignored")
            continue
        if not isinstance(slots, dict):
            warnings.append(f"override for path {ov_path!r} is not an object; ignored")
            continue
        if ov_path != path:
            continue  # a valid override, just not for the path we're resolving
        for slot, value in slots.items():
            if slot not in assigned:
                warnings.append(
                    f"override {ov_path}.{slot} names an unknown slot; ignored"
                )
                continue
            # A slot value is a model string or a {"model", "effort"} object.
            if isinstance(value, str):
                model, effort = value, None
            elif isinstance(value, dict):
                model, effort = value.get("model"), value.get("effort")
                for key in value:
                    if key not in ("model", "effort"):
                        warnings.append(
                            f"override {ov_path}.{slot} has unknown key {key!r}; ignored"
                        )
            else:
                warnings.append(
                    f"override {ov_path}.{slot}={value!r} is not a model string or a "
                    f"{{model, effort}} object; kept default"
                )
                continue
            if model is not None:
                if not isinstance(model, str) or model not in ALLOWED_MODELS:
                    warnings.append(
                        f"override {ov_path}.{slot}={model!r} is not an allowed model "
                        f"({sorted(ALLOWED_MODELS)}); kept default {assigned[slot]['model']!r}"
                    )
                else:
                    assigned[slot]["model"] = model
            if effort is not None:
                if not isinstance(effort, str) or effort not in ALLOWED_EFFORTS:
                    warnings.append(
                        f"override {ov_path}.{slot}.effort={effort!r} is not an allowed effort "
                        f"({sorted(ALLOWED_EFFORTS)}); kept default {assigned[slot]['effort']!r}"
                    )
                else:
                    assigned[slot]["effort"] = effort

    return assigned, warnings


def resolve_models(path: str, overrides: Optional[dict] = None) -> tuple[dict, list]:
    """Effective {slot: model} for ``path`` — the model-only projection of
    resolve_assignments(), kept for callers that predate the effort dimension.
    Warnings are the full set (effort warnings included). Raises ValueError on
    an unknown path, as before.
    """
    assigned, warnings = resolve_assignments(path, overrides)
    return {slot: a["model"] for slot, a in assigned.items()}, warnings


def load_user_config(config_path: Optional[Path] = None) -> tuple[dict, list]:
    """Read the global override file. Fails safe to ``{}`` on any problem.

    A missing file is normal (no override) and yields ({}, []). A file that
    cannot be parsed, or does not hold a JSON object, yields ({}, [warning]) —
    never an exception, so a broken config can never block a run.
    """
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    warnings: list = []

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, warnings
    except OSError as e:
        warnings.append(f"could not read model config {path}: {e}; using defaults")
        return {}, warnings

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        warnings.append(f"could not parse model config {path} as JSON: {e}; using defaults")
        return {}, warnings

    if not isinstance(data, dict):
        warnings.append(
            f"model config {path} must be a JSON object mapping path -> slots; using defaults"
        )
        return {}, warnings

    return data, warnings


def effective_models(path: str, config_path: Optional[Path] = None) -> tuple[dict, list]:
    """Load the global override file and resolve the effective map for ``path``."""
    overrides, load_warnings = load_user_config(config_path)
    models, resolve_warnings = resolve_models(path, overrides)
    return models, load_warnings + resolve_warnings


def effective_assignments(path: str, config_path: Optional[Path] = None) -> tuple[dict, list]:
    """Load the global override file and resolve the effective
    {slot: {"model", "effort"}} map for ``path``."""
    overrides, load_warnings = load_user_config(config_path)
    assigned, resolve_warnings = resolve_assignments(path, overrides)
    return assigned, load_warnings + resolve_warnings


def default_config_json() -> str:
    """The shipped template as pretty JSON text: the baked-in defaults plus two
    documentation keys ("//" help note and "_example" object form). This is what
    a fresh client is seeded with and what `models.default.json` checks in.
    Single source of truth = DEFAULT_MODELS."""
    obj = {"//": _HELP_NOTE}
    obj["_example"] = _EXAMPLE_NOTE
    for path in PATHS:
        obj[path] = dict(DEFAULT_MODELS[path])
    return json.dumps(obj, indent=2) + "\n"


def seed_default_config(config_path: Optional[Path] = None) -> str:
    """Write the default template to ``config_path`` **only if it is absent**.

    Returns "created" if it wrote the file, "exists" if a file was already there
    (a user's edits are never clobbered), or "error" if it could not write
    (never raises — this runs inside a SessionStart hook, where a failure must
    not break the session).
    """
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
    """A plain-text table of the agents that will run on ``path`` and the model
    and effort each uses, followed by how to override and the fall-back rule.

    ``overrides`` (an in-memory map) wins if given; otherwise the global file at
    ``config_path`` (default: ~/.claude/tlmforge/models.json) is read.
    """
    if overrides is not None:
        assigned, warnings = resolve_assignments(path, overrides)
    else:
        assigned, warnings = effective_assignments(path, config_path)

    rows = [
        (slot, SLOT_AGENTS.get(slot, slot), assigned[slot]["model"], assigned[slot]["effort"])
        for slot in assigned
    ]
    w_slot = max([len("Slot")] + [len(r[0]) for r in rows])
    w_agent = max([len("Agent(s)")] + [len(r[1]) for r in rows])
    w_model = max([len("Model")] + [len(r[2]) for r in rows])

    loc = str(config_path) if config_path is not None else str(DEFAULT_CONFIG_PATH)
    out = []
    out.append(f"Agents & models — {path.upper()} path")
    out.append(f"{'Slot':<{w_slot}}  {'Agent(s)':<{w_agent}}  {'Model':<{w_model}}  Effort")
    out.append(f"{'-' * w_slot}  {'-' * w_agent}  {'-' * w_model}  {'------'}")
    for slot, agents, model, effort in rows:
        out.append(f"{slot:<{w_slot}}  {agents:<{w_agent}}  {model:<{w_model}}  {effort}")
    out.append("")
    out.append(f"To change a model or effort, edit {loc}")
    out.append("(JSON: path -> slot -> model string, or {model, effort} object; "
               "models: opus, fable; efforts: high, medium, low).")
    out.append("An invalid entry or a malformed file falls back to the built-in default.")
    for warn in warnings:
        out.append(f"warning: {warn}")
    return "\n".join(out)


def _main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Per-stage model assignment for the feature-development recipe. "
        "Prints the effective map for a path (honoring ~/.claude/tlmforge/models.json), "
        "renders the agents-and-models table, seeds the template, or emits it.",
    )
    parser.add_argument("path", nargs="?", choices=PATHS, help="recipe intensity")
    parser.add_argument(
        "--config", type=Path, default=None,
        help=f"config file to read/seed (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--init", action="store_true",
        help="seed the config file with defaults if absent (never clobbers); "
        "silent on stdout — for the SessionStart hook",
    )
    parser.add_argument(
        "--table", action="store_true",
        help="print the agents-and-models table instead of raw JSON",
    )
    parser.add_argument(
        "--emit-default", action="store_true",
        help="print the default template JSON (used to (re)generate models.default.json)",
    )
    args = parser.parse_args(argv)

    if args.emit_default:
        sys.stdout.write(default_config_json())
        return 0

    if args.init:
        status = seed_default_config(args.config)
        loc = str(args.config) if args.config is not None else str(DEFAULT_CONFIG_PATH)
        # stdout stays empty so this never injects into a SessionStart context.
        print(f"model config {status}: {loc}", file=sys.stderr)
        return 0

    if not args.path:
        parser.error("a path (light|medium|deep) is required unless --init/--emit-default")

    if args.table:
        print(render_table(args.path, config_path=args.config))
        return 0

    models, warnings = effective_assignments(args.path, args.config)
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    print(json.dumps(models, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
