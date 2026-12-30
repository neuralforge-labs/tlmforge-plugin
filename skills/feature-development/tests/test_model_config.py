"""Tests for model_config.py — the optional helper behind `~/.claude/tlmforge/models.json`.

Rules pinned here (agents-use-session-model, 2026-12-29):
  - An agent runs on the session's model unless the user set a model in models.json.
  - Files seeded by earlier versions name opus/fable in every slot. The user did not choose
    those, so they are ignored; anything else in such a file is the user's.
  - A setting older than the newest version of its family is reported, never changed here.
  - Nothing in the file can raise or block a run.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR))

from model_config import (  # noqa: E402
    ALLOWED_EFFORTS,
    DEFAULT_CONFIG_PATH,
    DEFAULT_EFFORTS,
    PATHS,
    SESSION_MODEL,
    default_config_json,
    effective_assignments,
    find_outdated,
    load_user_config,
    outdated_message,
    parse_model,
    render_table,
    resolve_assignments,
    seed_default_config,
)

MODEL_CONFIG_PY = SKILL_DIR / "model_config.py"
SHIPPED_TEMPLATE = SKILL_DIR / "models.default.json"
LATEST = ["claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"]

# The first words of the note in every file seeded before this change.
OLD_NOTES = (
    "TLM Forge per-agent model config. Edit any value below to override",
    "TLM Forge per-agent model and effort config. Edit any value below to override",
)


def old_seed(note=OLD_NOTES[1], **paths):
    """A models.json as an earlier version seeded it, with optional user edits."""
    slots = ("main", "design", "plan_review_architect", "implementation", "review", "final_audit")
    full = {s: "opus" for s in slots}
    full["design"] = "fable"
    obj = {"//": note, "light": {"main": "opus", "implementation": "opus"},
           "medium": dict(full), "deep": dict(full)}
    for path, edits in paths.items():
        obj[path].update(edits)
    return obj


def run_cli(*args):
    return subprocess.run([sys.executable, str(MODEL_CONFIG_PY), *args], capture_output=True, text=True)


def write(tmp_path, obj):
    cfg = tmp_path / "models.json"
    cfg.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
    return cfg


# --- defaults -------------------------------------------------------------------------------

def test_every_slot_defaults_to_the_session_model():
    for path in PATHS:
        assigned, warnings = resolve_assignments(path)
        assert {a["model"] for a in assigned.values()} == {SESSION_MODEL}
        assert warnings == []


def test_default_efforts_match_the_recipe():
    assert DEFAULT_EFFORTS["medium"]["design"] == DEFAULT_EFFORTS["deep"]["design"] == "xhigh"
    for path in PATHS:
        for slot, effort in DEFAULT_EFFORTS[path].items():
            assert effort in ALLOWED_EFFORTS
            assert slot == "design" or effort == "high"


def test_slots_and_efforts_match_the_recipe_table():
    """The helper and the recipe drifted apart once (`review` against `code_review`)."""
    text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    table = text.split("### Assignment table")[1].split("### Runtime overrides")[0]
    rows = re.findall(r"^\|[^|]+\| `(\w+)` \|([^|]+)\|([^|]+)\|([^|]+)\|$", table, re.M)
    assert rows, "assignment table not found in SKILL.md"
    for path, col in (("light", 1), ("medium", 2), ("deep", 3)):
        want = {r[0]: r[col].strip(" *") for r in rows if r[col].strip() != "—"}
        assert want == DEFAULT_EFFORTS[path]


def test_unknown_recipe_path_raises():
    with pytest.raises(ValueError):
        resolve_assignments("huge")


def test_resolve_returns_fresh_dicts():
    resolve_assignments("deep")[0]["design"]["effort"] = "low"
    assert resolve_assignments("deep")[0]["design"]["effort"] == "xhigh"


def test_default_config_path_is_global():
    assert DEFAULT_CONFIG_PATH == Path.home() / ".claude" / "tlmforge" / "models.json"


# --- reading a model name -------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("sonnet", ("sonnet", None)),
    ("Sonnet", ("sonnet", None)),
    (" opus ", ("opus", None)),
    ("claude-sonnet-5-5", ("sonnet", (5, 5))),
    ("claude-sonnet-5", ("sonnet", (5, 0))),
    ("claude-opus-4-8[1m]", ("opus", (4, 8))),
    ("opus[1m]", ("opus", None)),
    ("claude-haiku-4-5-20251001", ("haiku", (4, 5))),
    ("claude-sonnet-4-20250514", ("sonnet", (4, 0))),
    ("claude-3-5-sonnet-20241022", ("sonnet", (3, 5))),
    ("sonnet 5.5", ("sonnet", (5, 5))),
    ("Sonnet-5.5", ("sonnet", (5, 5))),
    ("Claude Sonnet 5.6", ("sonnet", (5, 6))),
    ("gpt-4o", None), ("", None), ("claude", None), ("sonnetish", None), ("sonnet 5.5 please", None),
    (None, None), (5, None), (["sonnet"], None),
])
def test_parse_model(value, expected):
    assert parse_model(value) == expected


# --- a model the user set is respected ------------------------------------------------------

@pytest.mark.parametrize("value", ["sonnet", {"model": "sonnet"}, "claude-sonnet-5-5"])
def test_a_model_the_user_set_applies_as_its_family(value):
    """Claude Code launches an agent by family name, so that is what the slot resolves to."""
    assigned, warnings = resolve_assignments("medium", {"medium": {"implementation": value}})
    assert assigned["implementation"] == {"model": "sonnet", "effort": "high"}
    assert assigned["design"]["model"] == SESSION_MODEL
    assert warnings == []


def test_opus_in_a_hand_written_file_is_respected():
    assigned, _ = resolve_assignments("deep", {"deep": {"final_audit": "opus"}})
    assert assigned["final_audit"]["model"] == "opus"


def test_the_session_value_can_be_written_out():
    for value in ("session", "inherit"):
        assigned, warnings = resolve_assignments("deep", {"deep": {"design": value}})
        assert assigned["design"]["model"] == SESSION_MODEL
        assert warnings == []


def test_the_main_agent_cannot_be_moved_from_this_file():
    """The main agent is already running on the model the user picked."""
    assigned, warnings = resolve_assignments("deep", {"deep": {"main": {"model": "sonnet", "effort": "low"}}})
    assert assigned["main"] == {"model": SESSION_MODEL, "effort": "low"}
    assert len(warnings) == 1 and "/model" in warnings[0]


def test_light_launches_no_agents_so_a_model_there_is_ignored():
    assigned, warnings = resolve_assignments("light", {"light": {"implementation": "sonnet"}})
    assert assigned["implementation"]["model"] == SESSION_MODEL
    assert len(warnings) == 1 and "Light" in warnings[0]


def test_model_and_effort_are_independent():
    assigned, warnings = resolve_assignments(
        "medium", {"medium": {"design": {"model": "gpt-4o", "effort": "low"}}})
    assert assigned["design"] == {"model": SESSION_MODEL, "effort": "low"}
    assert len(warnings) == 1 and "gpt-4o" in warnings[0]


def test_an_override_does_not_leak_to_another_path():
    assert resolve_assignments("deep", {"medium": {"design": "sonnet"}})[0] == resolve_assignments("deep")[0]


def test_the_old_review_slot_sets_both_review_slots():
    assigned, warnings = resolve_assignments("deep", {"deep": {"review": {"effort": "low"}}})
    assert assigned["code_review"]["effort"] == assigned["other_review"]["effort"] == "low"
    assert warnings == []


def test_a_specific_review_slot_beats_the_old_one_in_any_order():
    for slots in ({"review": "opus", "code_review": "sonnet"}, {"code_review": "sonnet", "review": "opus"}):
        assigned, _ = resolve_assignments("deep", {"deep": slots})
        assert assigned["code_review"]["model"] == "sonnet"
        assert assigned["other_review"]["model"] == "opus"


# --- values an earlier version seeded are not the user's choice -----------------------------

@pytest.mark.parametrize("note", OLD_NOTES)
def test_an_untouched_old_seed_changes_no_model(note):
    for path in PATHS:
        assigned, warnings = resolve_assignments(path, old_seed(note))
        assert assigned == resolve_assignments(path)[0]
        assert len(warnings) == 1  # one line, not one per slot
        assert "earlier version" in warnings[0]


def test_a_value_the_old_seed_never_wrote_is_the_users():
    """Old seeds had fable for design and opus everywhere else."""
    assigned, _ = resolve_assignments("medium", old_seed(medium={"design": "opus", "implementation": "fable"}))
    assert assigned["design"]["model"] == "opus"
    assert assigned["implementation"]["model"] == "fable"
    assert assigned["final_audit"]["model"] == SESSION_MODEL


@pytest.mark.parametrize("old, family", [("claude-opus-5-5", "opus"), ("claude-sonnet-5-5", "sonnet")])
def test_accepting_the_update_keeps_the_users_model(old, family):
    """The recipe writes the object form: a bare "opus" in an old seed would read as seeded."""
    cfg = old_seed(medium={"implementation": old})
    assert find_outdated(cfg, LATEST)
    cfg["medium"]["implementation"] = {"model": family}
    assert resolve_assignments("medium", cfg)[0]["implementation"]["model"] == family
    assert find_outdated(cfg, LATEST) == []


def test_user_edits_inside_an_old_seed_still_apply():
    cfg = old_seed(medium={"implementation": "claude-sonnet-5-5",
                           "design": {"model": "opus", "effort": "low"}})
    assigned, _ = resolve_assignments("medium", cfg)
    assert assigned["implementation"]["model"] == "sonnet"
    assert assigned["design"] == {"model": "opus", "effort": "low"}  # the old seed had no objects


# --- bad files never block a run ------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"medium": {"design": {"effort": "ultra"}}},
    {"medium": {"design": {"model": ["x"], "effort": 3}}},
    {"medium": {"design": 3}}, {"medium": {"design": None}}, {"medium": {"design": ["opus"]}},
    {"medium": {"design": {"foo": 1}}},
    {"medium": {"nope": "opus"}},
    {"medium": "opus"}, {"medium": None},
    {"huge": {"design": "opus"}},
])
def test_an_invalid_entry_warns_and_keeps_the_default(bad):
    assigned, warnings = resolve_assignments("medium", bad)
    assert assigned == resolve_assignments("medium")[0]
    assert warnings


def test_comment_keys_are_silent():
    assert resolve_assignments("deep", {"//": 7, "_meta": {"x": 1}, "deep": {"//": "x", "_note": "y"}})[1] == []


def test_load_user_config_fails_safe(tmp_path):
    assert load_user_config(tmp_path / "none.json") == ({}, [])
    for text in ("{ not json", "[1]"):
        data, warnings = load_user_config(write(tmp_path, text))
        assert data == {} and len(warnings) == 1
    data, warnings = load_user_config(write(tmp_path, "[" * 200_000))
    assert data == {} and len(warnings) == 1
    (tmp_path / "models.json").write_bytes(b"\xef\xbb\xbf{}")  # a byte-order mark is harmless
    assert load_user_config(tmp_path / "models.json") == ({}, [])
    (tmp_path / "models.json").write_bytes(b"\xff\xfe{}")
    data, warnings = load_user_config(tmp_path / "models.json")
    assert data == {} and len(warnings) == 1


def test_effective_assignments_reads_the_file(tmp_path):
    cfg = write(tmp_path, {"medium": {"design": {"effort": "medium"}}})
    assigned, warnings = effective_assignments("medium", cfg)
    assert assigned["design"] == {"model": SESSION_MODEL, "effort": "medium"}
    assert warnings == []


# --- outdated-model warning -----------------------------------------------------------------

def test_owner_case_sonnet_5_5_while_5_6_is_current():
    outdated = find_outdated({"medium": {"implementation": "claude-sonnet-5-5"}}, LATEST)
    assert outdated == [("medium.implementation", "Sonnet 5.5", "Sonnet 5.6")]
    message = outdated_message(outdated, "~/.claude/tlmforge/models.json")
    assert "relying on an outdated model: Sonnet 5.5 (medium.implementation)" in message
    assert "The latest is Sonnet 5.6" in message
    assert message.rstrip().endswith("Should I update ~/.claude/tlmforge/models.json to the latest?")


@pytest.mark.parametrize("value", [
    "claude-sonnet-5-6",   # current
    "claude-sonnet-5-10",  # newer than the list: compared as numbers, not text
    "claude-sonnet-6",
    "sonnet",              # a family name follows the latest version
    "session", "gpt-4o", None, 5,
])
def test_nothing_to_report(value):
    assert find_outdated({"medium": {"implementation": value}}, LATEST) == []


def test_a_family_missing_from_the_list_is_not_guessed():
    assert find_outdated({"deep": {"design": "claude-haiku-4-5"}}, ["claude-sonnet-5-6"]) == []
    assert find_outdated({"deep": {"design": "claude-haiku-4-5"}}, []) == []


def test_the_newest_listed_version_wins():
    assert find_outdated({"deep": {"design": "claude-opus-5-5"}},
                         ["claude-opus-5-6", "claude-opus-4-8"]) == [("deep.design", "Opus 5.5", "Opus 5.6")]


def test_every_path_is_checked_and_grouped_in_one_message():
    cfg = {"_example": {"deep": {"design": "claude-opus-4-8"}},
           "medium": {"implementation": "claude-sonnet-5-5"},
           "deep": {"implementation": {"model": "claude-sonnet-5-5"}, "design": "claude-opus-4-8"}}
    message = outdated_message(find_outdated(cfg, LATEST), "models.json")
    assert message.count("Should I update") == 1
    assert "Sonnet 5.5 (medium.implementation, deep.implementation)" in message
    assert "Opus 4.8 (deep.design)" in message


def test_malformed_config_is_not_reported():
    for cfg in ({}, {"medium": None}, {"medium": ["claude-sonnet-5-5"]}, {"huge": {"a": "claude-sonnet-5-5"}}):
        assert find_outdated(cfg, LATEST) == []
    assert outdated_message([], "models.json") == ""


def test_an_entry_that_sets_no_agent_is_not_reported():
    old = "claude-sonnet-5-5"
    cfg = {"light": {"implementation": old}, "medium": {"main": old, "nope": old, "_note": old, "//": old}}
    assert find_outdated(cfg, LATEST) == []
    assert find_outdated({"medium": {"review": old}}, LATEST) == [("medium.review", "Sonnet 5.5", "Sonnet 5.6")]


def test_cli_says_when_it_cannot_read_a_latest_id(tmp_path):
    cfg = write(tmp_path, {"medium": {"implementation": "claude-sonnet-5-5"}})
    r = run_cli("medium", "--config", str(cfg), "--latest", "us.anthropic.sonnet-latest, ,claude-opus-5-6")
    assert r.returncode == 0
    assert r.stderr.count("cannot read") == 1 and "us.anthropic.sonnet-latest" in r.stderr


def test_an_odd_slot_name_does_not_crash_the_table(tmp_path):
    r = run_cli("--table", "medium", "--config", str(write(tmp_path, '{"medium": {"\\ud800": "opus"}}')))
    assert r.returncode == 0, r.stderr


def test_whole_number_versions_read_naturally():
    assert find_outdated({"deep": {"design": "claude-sonnet-5"}}, LATEST) == [
        ("deep.design", "Sonnet 5", "Sonnet 5.6")]


def test_cli_latest_adds_the_warning_to_the_table_and_leaves_the_file_alone(tmp_path):
    cfg = write(tmp_path, {"medium": {"implementation": "claude-sonnet-5-5"}})
    before = cfg.read_bytes()
    args = ("--table", "medium", "--config", str(cfg))
    assert "outdated" not in run_cli(*args).stdout
    r = run_cli(*args, "--latest", ",".join(LATEST))
    assert r.returncode == 0, r.stderr
    assert "outdated model: Sonnet 5.5" in r.stdout and str(cfg) in r.stdout
    assert cfg.read_bytes() == before


def test_cli_latest_warns_on_stderr_when_printing_json(tmp_path):
    cfg = write(tmp_path, {"medium": {"implementation": "claude-sonnet-5-5"}})
    r = run_cli("medium", "--config", str(cfg), "--latest", ",".join(LATEST))
    assert json.loads(r.stdout)["implementation"]["model"] == "sonnet"
    assert "outdated model: Sonnet 5.5" in r.stderr


# --- shipped template and seeding -----------------------------------------------------------

def test_the_shipped_template_names_no_model():
    obj = json.loads(default_config_json())
    for path in PATHS:
        assert obj[path] == {s: {"effort": e} for s, e in DEFAULT_EFFORTS[path].items()}
        assert resolve_assignments(path, obj) == resolve_assignments(path)
    assert not obj["//"].startswith("TLM Forge per-agent model")  # not mistaken for an old seed
    assert default_config_json().isascii()


def test_a_model_added_to_the_new_template_is_respected():
    obj = json.loads(default_config_json())
    obj["deep"]["design"]["model"] = "opus"
    assert resolve_assignments("deep", obj)[0]["design"] == {"model": "opus", "effort": "xhigh"}


def test_shipped_template_file_matches_the_code():
    assert SHIPPED_TEMPLATE.read_text(encoding="utf-8") == default_config_json()


def test_seed_creates_then_never_overwrites(tmp_path):
    target = tmp_path / "a" / "b" / "models.json"
    assert seed_default_config(target) == "created"
    assert target.read_text(encoding="utf-8") == default_config_json()
    target.write_text("mine", encoding="utf-8")
    assert seed_default_config(target) == "exists"
    assert target.read_text(encoding="utf-8") == "mine"


def test_seed_never_raises(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    assert seed_default_config(tmp_path / "file" / "models.json") == "error"


def test_cli_init_keeps_stdout_empty(tmp_path):
    target = tmp_path / "models.json"
    r = run_cli("--init", "--config", str(target))
    assert r.returncode == 0 and r.stdout == "" and target.exists()


def test_cli_emit_default_and_bad_path():
    assert run_cli("--emit-default").stdout == default_config_json()
    assert run_cli("huge").returncode != 0


# --- table ----------------------------------------------------------------------------------

def row(table, slot):
    return next(l for l in table.splitlines() if l.split() and l.split()[0] == slot)


def test_table_shows_the_session_model_effort_and_overrides():
    table = render_table("medium", overrides={"medium": {"code_review": "sonnet"}})
    assert "your session's model" in row(table, "design")
    assert row(table, "design").rstrip().endswith("xhigh")
    assert "sonnet" in row(table, "code_review")
    assert "tester" in row(table, "code_review")
    assert "models.json" in table


def test_cli_table_reads_the_file(tmp_path):
    r = run_cli("--table", "deep", "--config", str(write(tmp_path, {"deep": {"final_audit": "fable"}})))
    assert r.returncode == 0, r.stderr
    assert "fable" in row(r.stdout, "final_audit")
