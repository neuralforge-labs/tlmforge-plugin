"""Tests for model_config.py — the single source of truth for per-stage model
assignment and its user-editable global override.

model_config.py is to model assignment what check_convergence.py is to
convergence: a small, pure, importable module that SKILL.md cites and the
recipe invokes at runtime. The recipe MUST invoke it (not read a static table)
because user overrides live outside the repo at ~/.claude/tlmforge/models.json
and can only be reflected by reading that file at run time.

Rule pinned by these tests (2026-09-15 change):
  - Stage 2 design pass  -> Fable   (Medium + Deep)
  - Stage 3 plan review architect -> Opus  (Medium + Deep)  [CHANGED from Fable]
  - Deep Stage 5 final architect audit -> Opus default (Fable permitted)
  - Everything else -> Opus; Light is all-Opus, no Fable anywhere.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR))

from model_config import (  # noqa: E402
    ALLOWED_MODELS,
    ALLOWED_EFFORTS,
    DEFAULT_EFFORT,
    DEFAULT_MODELS,
    PATHS,
    DEFAULT_CONFIG_PATH,
    resolve_models,
    resolve_assignments,
    load_user_config,
    effective_models,
    effective_assignments,
    default_config_json,
    seed_default_config,
    render_table,
)

MODEL_CONFIG_PY = SKILL_DIR / "model_config.py"
SHIPPED_TEMPLATE = SKILL_DIR / "models.default.json"


# ============================================================================
# Defaults encode the rule
# ============================================================================

def test_default_paths_present():
    assert set(DEFAULT_MODELS.keys()) == {"light", "medium", "deep"}
    assert PATHS == ("light", "medium", "deep")


def test_default_models_only_use_allowed_model_names():
    for path, slots in DEFAULT_MODELS.items():
        for slot, model in slots.items():
            assert model in ALLOWED_MODELS, f"{path}.{slot}={model} not allowed"


def test_design_pass_is_fable_on_medium_and_deep():
    for path in ("medium", "deep"):
        models, _ = resolve_models(path)
        assert models["design"] == "fable", f"{path}.design must be Fable"


def test_stage3_plan_review_architect_is_opus_not_fable():
    """The core 2026-09-15 change: architect *review* moved off Fable to Opus."""
    for path in ("medium", "deep"):
        models, _ = resolve_models(path)
        assert models["plan_review_architect"] == "opus", (
            f"{path}.plan_review_architect must be Opus (architect reviews are Opus)"
        )


def test_deep_final_audit_defaults_to_opus():
    models, _ = resolve_models("deep")
    assert models["final_audit"] == "opus"


def test_medium_final_audit_is_opus():
    models, _ = resolve_models("medium")
    assert models["final_audit"] == "opus"


def test_main_and_implementation_and_review_are_opus_everywhere():
    for path in ("medium", "deep"):
        models, _ = resolve_models(path)
        assert models["main"] == "opus"
        assert models["implementation"] == "opus"
        assert models["review"] == "opus"


def test_light_is_all_opus_no_fable():
    models, _ = resolve_models("light")
    assert models["main"] == "opus"
    assert models["implementation"] == "opus"
    assert "fable" not in models.values()


def test_fable_appears_only_at_the_design_slot_by_default():
    """Strong invariant of the new rule: in the recommended defaults, Fable is
    used at exactly (medium.design, deep.design) and nowhere else."""
    fable_slots = set()
    for path, slots in DEFAULT_MODELS.items():
        for slot, model in slots.items():
            if model == "fable":
                fable_slots.add((path, slot))
    assert fable_slots == {("medium", "design"), ("deep", "design")}, fable_slots


def test_default_config_path_is_global_under_dot_claude():
    p = str(DEFAULT_CONFIG_PATH)
    assert p.endswith(".claude/tlmforge/models.json"), p


# ============================================================================
# Overrides — the user can override any recommendation
# ============================================================================

def test_override_replaces_a_recommendation():
    overrides = {"medium": {"plan_review_architect": "fable"}}
    models, warnings = resolve_models("medium", overrides)
    assert models["plan_review_architect"] == "fable"
    assert warnings == []


def test_override_deep_final_audit_to_fable():
    overrides = {"deep": {"final_audit": "fable"}}
    models, warnings = resolve_models("deep", overrides)
    assert models["final_audit"] == "fable"
    assert warnings == []


def test_override_does_not_leak_across_paths():
    overrides = {"medium": {"plan_review_architect": "fable"}}
    deep_models, _ = resolve_models("deep", overrides)
    assert deep_models["plan_review_architect"] == "opus"


def test_unknown_model_in_override_is_ignored_with_warning():
    overrides = {"deep": {"design": "gpt-4o"}}
    models, warnings = resolve_models("deep", overrides)
    assert models["design"] == "fable"  # falls back to default
    assert any("gpt-4o" in w for w in warnings)


def test_unknown_slot_in_override_is_ignored_with_warning():
    overrides = {"deep": {"nonexistent_slot": "opus"}}
    models, warnings = resolve_models("deep", overrides)
    assert "nonexistent_slot" not in models
    assert any("nonexistent_slot" in w for w in warnings)


def test_unknown_path_in_override_is_ignored_with_warning():
    overrides = {"turbo": {"design": "opus"}}
    models, warnings = resolve_models("medium", overrides)
    # medium unaffected; a warning names the unknown path
    assert models["design"] == "fable"
    assert any("turbo" in w for w in warnings)


def test_resolve_unknown_path_raises():
    try:
        resolve_models("turbo")
    except ValueError as e:
        assert "turbo" in str(e)
    else:
        raise AssertionError("expected ValueError for unknown path")


def test_resolve_returns_a_copy_not_the_default_dict():
    models, _ = resolve_models("deep")
    models["design"] = "mutated"
    fresh, _ = resolve_models("deep")
    assert fresh["design"] == "fable"


# ============================================================================
# load_user_config — fails safe to defaults
# ============================================================================

def test_load_missing_file_returns_empty_no_error(tmp_path):
    cfg = tmp_path / "does-not-exist.json"
    overrides, warnings = load_user_config(cfg)
    assert overrides == {}
    assert warnings == []


def test_load_malformed_json_returns_empty_with_warning(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text("{ this is not json ", encoding="utf-8")
    overrides, warnings = load_user_config(cfg)
    assert overrides == {}
    assert any("parse" in w.lower() or "json" in w.lower() for w in warnings)


def test_load_non_object_json_returns_empty_with_warning(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text("[1, 2, 3]", encoding="utf-8")
    overrides, warnings = load_user_config(cfg)
    assert overrides == {}
    assert warnings != []


def test_load_valid_config(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"final_audit": "fable"}}), encoding="utf-8")
    overrides, warnings = load_user_config(cfg)
    assert overrides == {"deep": {"final_audit": "fable"}}
    assert warnings == []


def test_effective_models_applies_file_override(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"final_audit": "fable"}}), encoding="utf-8")
    models, warnings = effective_models("deep", cfg)
    assert models["final_audit"] == "fable"


def test_effective_models_without_file_returns_defaults(tmp_path):
    cfg = tmp_path / "models.json"  # absent
    models, warnings = effective_models("medium", cfg)
    assert models["plan_review_architect"] == "opus"
    assert models["design"] == "fable"


# ============================================================================
# CLI — the recipe invokes this to read the effective (override-honoring) map
# ============================================================================

def _run_cli(*args):
    return subprocess.run(
        [sys.executable, str(MODEL_CONFIG_PY), *args],
        capture_output=True, text=True,
    )


def test_cli_prints_effective_json_for_a_path(tmp_path):
    missing = tmp_path / "none.json"
    r = _run_cli("deep", "--config", str(missing))
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["design"]["model"] == "fable"
    assert data["design"]["effort"] == "high"
    assert data["plan_review_architect"]["model"] == "opus"


def test_cli_honors_config_override(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"final_audit": "fable"}}), encoding="utf-8")
    r = _run_cli("deep", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["final_audit"]["model"] == "fable"


def test_cli_unknown_path_exits_nonzero(tmp_path):
    r = _run_cli("turbo")
    assert r.returncode != 0
    assert "turbo" in (r.stderr + r.stdout)


def test_cli_warnings_go_to_stderr_not_stdout(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"design": "gpt-4o"}}), encoding="utf-8")
    r = _run_cli("deep", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    # stdout is clean JSON (default restored), warning is on stderr
    data = json.loads(r.stdout)
    assert data["design"]["model"] == "fable"
    assert "gpt-4o" in r.stderr


# ============================================================================
# Shipped template + comment-key tolerance
# ============================================================================

def test_default_config_json_parses_and_resolves_to_defaults():
    text = default_config_json()
    obj = json.loads(text)  # must be valid JSON
    assert set(("light", "medium", "deep")).issubset(obj.keys())
    # A comment key documents how to edit; it must not be a recipe path.
    assert "//" in obj
    # Applying the template as an override changes nothing (it *is* the defaults).
    for path in ("medium", "deep"):
        models, warnings = resolve_models(path, obj)
        assert models == DEFAULT_MODELS[path]
        assert warnings == []  # the "//" comment key must NOT warn


def test_comment_keys_are_ignored_silently():
    overrides = {"//": "a note", "_meta": {"x": 1}, "deep": {"final_audit": "fable"}}
    models, warnings = resolve_models("deep", overrides)
    assert models["final_audit"] == "fable"
    assert warnings == []  # neither "//" nor "_meta" produces a warning


def test_shipped_template_file_matches_code_defaults():
    """models.default.json (the file shipped in the client) must not drift from
    the baked-in code defaults. Regenerate with: model_config.py --emit-default."""
    assert SHIPPED_TEMPLATE.exists(), "shipped template models.default.json is missing"
    on_disk = SHIPPED_TEMPLATE.read_text(encoding="utf-8")
    assert on_disk == default_config_json(), (
        "models.default.json is stale — run `python3 model_config.py --emit-default "
        "> models.default.json`"
    )


# ============================================================================
# seed_default_config — automatic, never clobbers a user's edits
# ============================================================================

def test_seed_creates_file_when_absent(tmp_path):
    target = tmp_path / "sub" / "dir" / "models.json"  # parent dirs absent
    status = seed_default_config(target)
    assert status == "created"
    assert target.exists()
    assert target.read_text(encoding="utf-8") == default_config_json()


def test_seed_is_noop_when_present_and_preserves_edits(tmp_path):
    target = tmp_path / "models.json"
    edited = json.dumps({"deep": {"final_audit": "fable"}}, indent=2)
    target.write_text(edited, encoding="utf-8")
    status = seed_default_config(target)
    assert status == "exists"
    assert target.read_text(encoding="utf-8") == edited  # untouched


def test_seed_never_raises_on_unwritable_target(tmp_path):
    # A path whose parent is a file (not a dir) cannot be created; seed must
    # swallow the error and report it, never raise (it runs in a hook).
    blocker = tmp_path / "iamafile"
    blocker.write_text("x", encoding="utf-8")
    target = blocker / "models.json"
    status = seed_default_config(target)
    assert status == "error"


# ============================================================================
# render_table — the agents-and-models table shown at recipe start
# ============================================================================

def test_render_table_lists_slots_agents_and_models_for_a_path():
    table = render_table("medium")
    assert "fable" in table and "opus" in table
    # Names the agents that will run, not just slot keys.
    assert "architect-reviewer" in table
    assert "tester" in table
    # Tells the user how to override and what happens on misconfig.
    assert "models.json" in table
    assert "To change a model" in table
    assert "falls back" in table.lower()


def test_render_table_reflects_an_override():
    table = render_table("deep", overrides={"deep": {"final_audit": "fable"}})
    # find the final_audit row and confirm it now shows fable
    line = next(l for l in table.splitlines() if "final_audit" in l)
    assert "fable" in line


def test_render_table_light_runs_no_fable_agent():
    # No agent ROW may show fable on Light (the footer legitimately names the
    # allowed models opus/fable, so check the rows, not the whole string).
    table = render_table("light")
    body = table.split("To change a model")[0]  # header + rows, before the footer
    assert "fable" not in body


# ============================================================================
# CLI — --init, --table, --emit-default
# ============================================================================

def test_cli_emit_default_prints_template():
    r = _run_cli("--emit-default")
    assert r.returncode == 0, r.stderr
    assert r.stdout == default_config_json()


def test_cli_init_seeds_when_absent_then_noop(tmp_path):
    target = tmp_path / "models.json"
    r1 = _run_cli("--init", "--config", str(target))
    assert r1.returncode == 0, r1.stderr
    assert target.exists()
    assert target.read_text(encoding="utf-8") == default_config_json()
    # stdout stays clean (this runs in a SessionStart hook — must not inject context)
    assert r1.stdout.strip() == ""
    # second run is a no-op
    r2 = _run_cli("--init", "--config", str(target))
    assert r2.returncode == 0
    assert target.read_text(encoding="utf-8") == default_config_json()


def test_cli_table_prints_for_a_path(tmp_path):
    missing = tmp_path / "none.json"
    r = _run_cli("--table", "medium", "--config", str(missing))
    assert r.returncode == 0, r.stderr
    assert "architect-reviewer" in r.stdout
    assert "To change a model" in r.stdout


def test_cli_table_honors_override(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"final_audit": "fable"}}), encoding="utf-8")
    r = _run_cli("--table", "deep", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    line = next(l for l in r.stdout.splitlines() if "final_audit" in l)
    assert "fable" in line


# ============================================================================
# Effort — high by default, overridable per slot alongside model
#
# A slot value in models.json is either a model string (effort stays high) or an
# object {"model"?, "effort"?}. resolve_assignments() is the primary resolver
# returning {slot: {"model", "effort"}}; resolve_models() is its model-only
# projection (back-compat). Model and effort are validated independently, and
# any bad piece is dropped with a warning — never raises, never blocks a run.
# ============================================================================

def test_allowed_efforts_and_default():
    assert ALLOWED_EFFORTS == frozenset({"high", "medium", "low"})
    assert DEFAULT_EFFORT == "high"
    assert DEFAULT_EFFORT in ALLOWED_EFFORTS


def test_resolve_assignments_shape_and_defaults():
    for path in PATHS:
        assigned, w = resolve_assignments(path)
        assert set(assigned) == set(DEFAULT_MODELS[path])
        for slot in assigned:
            assert assigned[slot] == {"model": DEFAULT_MODELS[path][slot], "effort": "high"}
        assert w == []


def test_resolve_assignments_returns_fresh_nested_dicts():
    a, _ = resolve_assignments("deep")
    a["design"]["effort"] = "low"
    fresh, _ = resolve_assignments("deep")
    assert fresh["design"]["effort"] == "high"


def test_string_slot_value_sets_model_and_leaves_effort_high():
    a, w = resolve_assignments("deep", {"deep": {"final_audit": "fable"}})
    assert a["final_audit"] == {"model": "fable", "effort": "high"}
    assert w == []


def test_object_slot_value_sets_model_and_effort():
    a, w = resolve_assignments("medium", {"medium": {"design": {"model": "opus", "effort": "medium"}}})
    assert a["design"] == {"model": "opus", "effort": "medium"}
    assert w == []


def test_object_slot_value_effort_only_keeps_default_model():
    a, w = resolve_assignments("medium", {"medium": {"design": {"effort": "low"}}})
    assert a["design"] == {"model": "fable", "effort": "low"}
    assert w == []


def test_object_slot_value_model_only_keeps_default_effort():
    a, w = resolve_assignments("medium", {"medium": {"design": {"model": "opus"}}})
    assert a["design"] == {"model": "opus", "effort": "high"}
    assert w == []


def test_invalid_effort_is_dropped_with_warning_default_kept():
    a, w = resolve_assignments("medium", {"medium": {"design": {"effort": "ultra"}}})
    assert a["design"]["effort"] == "high"
    assert any("ultra" in x and "effort" in x for x in w)


def test_invalid_model_inside_object_keeps_valid_effort():
    a, w = resolve_assignments("medium", {"medium": {"design": {"model": "gpt-4o", "effort": "low"}}})
    assert a["design"] == {"model": "fable", "effort": "low"}
    assert any("gpt-4o" in x for x in w)
    assert len(w) == 1  # only the model piece warns; effort applied (independent validation)


def test_non_string_model_or_effort_never_raises():
    # A list is unhashable — a naive `x in frozenset` would raise TypeError.
    a, w = resolve_assignments("deep", {"deep": {"design": {"model": ["x"], "effort": 3}}})
    assert a["design"] == {"model": "fable", "effort": "high"}
    assert len(w) == 2


def test_wrong_slot_value_type_is_dropped_with_warning():
    for v in (3, None, True, ["opus"]):
        a, w = resolve_assignments("deep", {"deep": {"design": v}})
        assert a["design"] == {"model": "fable", "effort": "high"}
        assert any("design" in x for x in w)


def test_path_value_not_an_object_is_dropped_with_warning():
    # EC-1: a *path*-level value that is not a dict (distinct from a wrong-typed slot value).
    defaults, _ = resolve_assignments("medium")
    for v in (3, "opus", ["x"], None):
        a, w = resolve_assignments("medium", {"medium": v})
        assert a == defaults
        assert any("is not an object" in x for x in w)


def test_unknown_key_in_slot_object_warns_but_known_keys_apply():
    a, w = resolve_assignments("deep", {"deep": {"design": {"model": "opus", "foo": 1}}})
    assert a["design"]["model"] == "opus"
    assert any("foo" in x for x in w)


def test_effort_override_does_not_leak_across_paths_or_slots():
    ov = {"medium": {"design": {"effort": "low"}}}
    assert resolve_assignments("deep", ov)[0]["design"]["effort"] == "high"
    assert resolve_assignments("medium", ov)[0]["review"]["effort"] == "high"


def test_resolve_models_is_model_projection_of_resolve_assignments():
    ov = {"medium": {"design": {"model": "opus", "effort": "low"}, "review": {"effort": "bogus"}}}
    models, w = resolve_models("medium", ov)
    assert models == {s: a["model"] for s, a in resolve_assignments("medium", ov)[0].items()}
    assert models["design"] == "opus"
    assert "effort" not in json.dumps(models)  # projection drops the effort dimension
    assert any("bogus" in x for x in w)  # effort warnings still surface through the wrapper


def test_effective_assignments_applies_file_override(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"medium": {"design": {"effort": "medium"}}}), encoding="utf-8")
    a, w = effective_assignments("medium", cfg)
    assert a["design"] == {"model": "fable", "effort": "medium"}
    assert w == []


def test_effective_assignments_malformed_effort_falls_back_no_raise(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"medium": {"design": {"effort": 42}}}), encoding="utf-8")
    a, w = effective_assignments("medium", cfg)
    assert a["design"]["effort"] == "high"
    assert w != []


def test_effective_assignments_broken_json_file_falls_back_no_raise(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text("{ not json", encoding="utf-8")
    a, w = effective_assignments("medium", cfg)
    assert a == resolve_assignments("medium")[0]
    assert w != []


def test_render_table_has_effort_column_defaulting_high():
    t = render_table("medium", overrides={})
    lines = t.splitlines()
    header = next(l for l in lines if l.startswith("Slot"))
    assert "Model" in header and header.rstrip().endswith("Effort")
    for slot in DEFAULT_MODELS["medium"]:
        # first-token equality selects the DATA row (agent columns / footer contain slot substrings)
        row = next(l for l in lines if l.split() and l.split()[0] == slot)
        assert row.rstrip().endswith("high")


def test_render_table_reflects_effort_override():
    t = render_table("medium", overrides={"medium": {"design": {"effort": "low"}}})
    lines = t.splitlines()
    design_row = next(l for l in lines if l.split() and l.split()[0] == "design")
    assert design_row.rstrip().endswith("low")
    # first-token equality, NOT `"review" in l` — that would hit plan_review_architect first (EC-2)
    review_row = next(l for l in lines if l.split() and l.split()[0] == "review")
    assert review_row.rstrip().endswith("high")


def test_render_table_footer_mentions_effort():
    t = render_table("medium", overrides={})
    assert "To change a model or effort" in t
    assert "efforts: high, medium, low" in t


def test_cli_prints_effort_in_effective_json(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"final_audit": {"model": "fable", "effort": "medium"}}}), encoding="utf-8")
    r = _run_cli("deep", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["final_audit"] == {"model": "fable", "effort": "medium"}
    for slot, a in data.items():
        if slot != "final_audit":
            assert a["effort"] == "high"


def test_cli_invalid_effort_warns_on_stderr_stdout_clean(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"deep": {"design": {"effort": "ultra"}}}), encoding="utf-8")
    r = _run_cli("deep", "--config", str(cfg))
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert data["design"]["effort"] == "high"
    assert "ultra" in r.stderr


def test_cli_table_shows_effort_column(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps({"medium": {"design": {"effort": "medium"}}}), encoding="utf-8")
    r = _run_cli("--table", "medium", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    header = next(l for l in lines if l.startswith("Slot"))
    assert "Effort" in header
    design_row = next(l for l in lines if l.split() and l.split()[0] == "design")
    assert design_row.rstrip().endswith("medium")


def test_default_template_documents_effort_and_example_is_inert():
    obj = json.loads(default_config_json())
    assert "effort" in obj["//"]
    assert "_example" in obj
    assert obj["_example"] == {"medium": {"design": {"model": "fable", "effort": "medium"}}}
    assert "\\u" not in default_config_json()  # pure ASCII, no escaped unicode
    assert default_config_json().isascii()
    assert resolve_assignments("medium", obj)[1] == []  # _example is a comment key — inert
