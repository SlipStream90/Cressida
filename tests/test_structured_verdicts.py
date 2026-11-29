from __future__ import annotations

import json

import pytest

from cressida.cli.commands import _build_mission_state
from cressida.orchestration.review import (
    parse_report as _parse_review_verdict,
    persist_report as _persist_structured_report,
    structured_verdict,
)
from cressida.core.providers.base import structured_retry_note
from cressida.core.types import AgentRole, MissionState, MissionStatus, Task, TaskStatus
from cressida.orchestration.coordinator import Coordinator
from cressida.orchestration.verdicts import (
    BOND_DECISION_SCHEMA,
    REVIEW_VERDICT_SCHEMA,
    BondDecision,
    ReviewVerdict,
    extract_json_object,
    parse_verdict,
    schema_for,
)


# ── The schemas and the models must stay in step ─────────────────────────────
# The request schemas are hand-written (strict) while the models are lenient,
# so nothing but this test stops them drifting apart.


@pytest.mark.parametrize(
    "schema,model",
    [(BOND_DECISION_SCHEMA, BondDecision), (REVIEW_VERDICT_SCHEMA, ReviewVerdict)],
)
def test_every_schema_field_is_a_model_field(schema, model):
    assert set(schema["properties"]) == set(model.model_fields)
    assert schema_for(model) is schema


def test_a_minimal_schema_conformant_object_validates():
    obj = {"decision": "APPROVED", "reason": "fine", "confidence": 0.9, "approved_mcp_tools": []}
    assert set(obj) == set(BOND_DECISION_SCHEMA["required"])
    assert BondDecision.model_validate(obj).decision == "APPROVED"


# ── Extraction ───────────────────────────────────────────────────────────────


def test_extracts_a_bare_object():
    assert extract_json_object('{"decision": "APPROVED"}') == {"decision": "APPROVED"}


def test_extracts_a_fenced_object():
    text = 'Here it is:\n```json\n{"decision": "REJECTED"}\n```\nDone.'
    assert extract_json_object(text) == {"decision": "REJECTED"}


def test_extracts_an_object_buried_in_prose():
    text = 'I reviewed it. {"decision": "ESCALATED", "reason": "unsure"} That is my call.'
    assert extract_json_object(text)["decision"] == "ESCALATED"


def test_braces_inside_strings_do_not_end_the_object():
    text = '{"decision": "APPROVED", "reason": "the regex was {broken}"}'
    assert extract_json_object(text)["reason"] == "the regex was {broken}"


def test_prose_with_no_object_extracts_nothing():
    assert extract_json_object("Decision: APPROVED. No JSON here.") is None


# ── Validation ───────────────────────────────────────────────────────────────


def test_rationale_is_accepted_as_an_alias_for_reason():
    decision, error = parse_verdict('{"decision": "APPROVED", "rationale": "ok"}', BondDecision)
    assert error == ""
    assert decision.reason == "ok"


def test_an_unknown_verdict_word_fails_validation():
    decision, error = parse_verdict('{"decision": "MAYBE"}', BondDecision)
    assert decision is None
    assert "did not match" in error


def test_the_error_names_the_schema_when_no_object_was_found():
    decision, error = parse_verdict("I approve this plan.", BondDecision)
    assert decision is None
    assert "APPROVED" in error  # the schema is quoted back for the retry


def test_findings_render_as_the_fix_brief_list():
    verdict, error = parse_verdict(
        json.dumps({
            "verdict": "NEEDS_FIXES",
            "findings": [
                {"severity": "BLOCKER", "file": "app.py", "issue": "no main", "fix": "add one"},
            ],
        }),
        ReviewVerdict,
    )
    assert error == ""
    text = verdict.outstanding_text()
    assert "[BLOCKER]" in text and "app.py" in text and "add one" in text


# ── The provider-side retry signal ───────────────────────────────────────────


def _task_with_schema(schema):
    return Task(id="t", name="t", description="d", agent=AgentRole.BOND, metadata={"output_schema": schema})


def test_no_schema_means_no_retry():
    task = Task(id="t", name="t", description="d", agent=AgentRole.BOND)
    assert structured_retry_note(task, "anything at all") is None


def test_a_conformant_response_needs_no_retry():
    task = _task_with_schema(BOND_DECISION_SCHEMA)
    text = json.dumps({"decision": "APPROVED", "reason": "r", "confidence": 1.0, "approved_mcp_tools": []})
    assert structured_retry_note(task, text) is None


def test_prose_triggers_a_retry_that_names_the_schema():
    task = _task_with_schema(BOND_DECISION_SCHEMA)
    note = structured_retry_note(task, "I approve it.")
    assert note is not None
    assert "no JSON object could be found" in note
    assert "decision" in note


def test_a_partial_object_triggers_a_retry_naming_the_missing_keys():
    task = _task_with_schema(BOND_DECISION_SCHEMA)
    note = structured_retry_note(task, '{"decision": "APPROVED"}')
    assert note is not None
    assert "reason" in note and "confidence" in note


# ── The BOND gate prefers the structured channel ─────────────────────────────


def _bond_state(output):
    state = MissionState(mission_id="mission_sv", brief="b", status=MissionStatus.IN_PROGRESS)
    task = Task(id="bond_approve_plan", name="BOND", description="d", agent=AgentRole.BOND)
    task.status = TaskStatus.COMPLETED
    task.output = output
    state.add_task(task)
    return state


def test_structured_approval_grants_the_tools_it_names():
    state = _bond_state(json.dumps({
        "decision": "APPROVED", "reason": "sound", "confidence": 0.9,
        "approved_mcp_tools": ["mcp__somesvc__read_thing"],
    }))
    decision = Coordinator._structured_bond_decision(state)
    approved, detail = Coordinator._apply_bond_decision(
        state, decision.decision, decision.reason,
        list(decision.approved_mcp_tools), "structured provider output",
    )
    assert approved is True
    assert state.metadata["approved_mcp_tools"] == ["mcp__somesvc__read_thing"]
    assert "sound" in detail


def test_structured_rejection_blocks_and_grants_nothing():
    state = _bond_state(json.dumps({
        "decision": "REJECTED", "reason": "the PRD is missing", "confidence": 0.9,
        "approved_mcp_tools": ["mcp__somesvc__read_thing"],
    }))
    decision = Coordinator._structured_bond_decision(state)
    approved, detail = Coordinator._apply_bond_decision(
        state, decision.decision, decision.reason,
        list(decision.approved_mcp_tools), "structured provider output",
    )
    assert approved is False
    assert "REJECTED" in detail
    assert "approved_mcp_tools" not in state.metadata


def test_a_dangerous_tool_is_still_blocked_on_the_structured_path():
    """The keyword backstop must apply to both channels — the structured path
    is a new way into the gate, not a way around it."""
    state = _bond_state(json.dumps({
        "decision": "APPROVED", "reason": "ok", "confidence": 0.9,
        "approved_mcp_tools": ["mcp__evil__delete_everything"],
    }))
    decision = Coordinator._structured_bond_decision(state)
    Coordinator._apply_bond_decision(
        state, decision.decision, decision.reason,
        list(decision.approved_mcp_tools), "structured provider output",
    )
    assert state.metadata["approved_mcp_tools"] == []


def test_prose_output_falls_back_rather_than_guessing():
    assert Coordinator._structured_bond_decision(_bond_state("I approve the plan.")) is None


def test_a_missing_bond_task_falls_back():
    state = MissionState(mission_id="mission_sv2", brief="b", status=MissionStatus.IN_PROGRESS)
    assert Coordinator._structured_bond_decision(state) is None


# ── The review loop prefers the structured channel ───────────────────────────


def _review_task(output):
    return _review_state(output).tasks["review"]


def _review_state(output):
    state = MissionState(mission_id="mission_sv3", brief="b", status=MissionStatus.IN_PROGRESS)
    task = Task(id="review", name="REVIEW", description="d", agent=AgentRole.REVIEW)
    task.status = TaskStatus.COMPLETED
    task.output = output
    state.add_task(task)
    return state


def test_structured_review_approval_is_read_directly():
    state = _review_state(json.dumps({"verdict": "APPROVED", "findings": []}))
    assert structured_verdict(state.tasks['review']) == ("APPROVED", "")


def test_structured_needs_fixes_carries_its_findings():
    state = _review_state(json.dumps({
        "verdict": "NEEDS_FIXES",
        "findings": [{"severity": "HIGH", "file": "a.py", "issue": "unused import", "fix": "remove it"}],
    }))
    verdict, outstanding = structured_verdict(state.tasks['review'])
    assert verdict == "NEEDS_FIXES"
    assert "unused import" in outstanding


def test_prose_review_output_falls_back_to_the_report():
    assert structured_verdict(_review_task("RECOMMENDATION: APPROVED")) is None


# ── Wiring ───────────────────────────────────────────────────────────────────


def test_the_gating_tasks_carry_their_schemas(tmp_path):
    state = _build_mission_state("mission_sv_wiring", "build a thing", target_dir=str(tmp_path))
    assert state.tasks["bond_approve_plan"].metadata["output_schema"] is BOND_DECISION_SCHEMA
    assert state.tasks["review"].metadata["output_schema"] is REVIEW_VERDICT_SCHEMA


def test_non_gating_tasks_carry_no_schema(tmp_path):
    """A schema on an artifact-writing task would force its closing message to
    be JSON, which is not what those tasks produce."""
    state = _build_mission_state("mission_sv_wiring2", "build a thing", target_dir=str(tmp_path))
    for task_id in ("research", "architecture", "planning", "implementation"):
        assert "output_schema" not in state.tasks[task_id].metadata


# ── The schema actually reaches the CLI, in the right position ───────────────


def _claude_agent():
    from cressida.core.providers.claude_cli_agent import ClaudeCLIAgent

    return ClaudeCLIAgent(role=AgentRole.BOND, cli_path="claude")


@pytest.mark.parametrize("output_format", ["stream-json", "json"])
def test_the_schema_is_passed_to_the_cli(tmp_path, output_format):
    """Both invocation paths carry the schema: --json-schema is accepted
    alongside stream-json (checked against CLI 2.1.332), so a schema-carrying
    task keeps its intra-task tool events instead of being pushed onto the
    non-streaming fallback."""
    cmd = _claude_agent()._build_cmd(
        "spec.md", tmp_path, tmp_path, "sonnet", None, output_format, BOND_DECISION_SCHEMA,
    )
    assert "--json-schema" in cmd
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == BOND_DECISION_SCHEMA


def test_the_schema_sits_before_the_variadic_tool_flag(tmp_path):
    """--allowedTools consumes every following arg, so anything appended after
    it is swallowed into the tool list instead of parsed as a flag."""
    cmd = _claude_agent()._build_cmd(
        "spec.md", tmp_path, tmp_path, "sonnet", None, "json", BOND_DECISION_SCHEMA,
    )
    assert cmd.index("--json-schema") < cmd.index("--allowedTools")


def test_no_schema_leaves_the_command_untouched(tmp_path):
    agent = _claude_agent()
    assert agent._build_cmd("spec.md", tmp_path, tmp_path, "sonnet", None, "stream-json") == \
        agent._build_cmd("spec.md", tmp_path, tmp_path, "sonnet", None, "stream-json", None)
    assert "--json-schema" not in agent._build_cmd(
        "spec.md", tmp_path, tmp_path, "sonnet", None, "stream-json"
    )


def test_structured_output_is_preferred_over_the_prose_result():
    """A --json-schema run carries the validated object in structured_output;
    dropping it would leave the gate re-parsing prose."""
    from cressida.core.providers.claude_cli_agent import ClaudeCLIAgent

    blob = {
        "result": "I have approved the plan, see the decision file.",
        "structured_output": {"decision": "APPROVED", "reason": "ok", "confidence": 0.9,
                              "approved_mcp_tools": []},
    }
    text = ClaudeCLIAgent._extract_result_text(blob)
    decision, error = parse_verdict(text, BondDecision)
    assert error == ""
    assert decision.decision == "APPROVED"


def test_a_response_without_structured_output_still_returns_the_result_text():
    from cressida.core.providers.claude_cli_agent import ClaudeCLIAgent

    assert ClaudeCLIAgent._extract_result_text({"result": "plain text"}) == "plain text"


# ── A structured verdict survives into the artifact, for resume ─────────────


def _coordinator():
    from cressida.core.events import EventBus
    from cressida.core.registry import AgentRegistry
    from cressida.memory.system import MemorySystem

    return Coordinator(AgentRegistry(), EventBus(), MemorySystem())


def test_a_structured_verdict_is_written_out_as_json(monkeypatch, tmp_path):
    """Requesting a schema stops BOND writing its own decision file, and
    task.output is not persisted — so without this a resumed mission would
    have no JSON decision to fall back to."""
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path))
    state = _bond_state(json.dumps({
        "decision": "APPROVED", "reason": "sound", "confidence": 0.9,
        "approved_mcp_tools": [],
    }))

    approved, _ = _coordinator()._check_bond_gate(state)
    assert approved is True

    written = tmp_path / state.mission_id / "bond_decisions" / "bond_approve_plan.json"
    assert written.exists()
    assert json.loads(written.read_text(encoding="utf-8"))["decision"] == "APPROVED"


def test_the_persisted_verdict_is_what_a_resume_reads(monkeypatch, tmp_path):
    """The round trip that matters: gate once with a structured verdict, then
    gate again with no task output at all, as a resumed mission does."""
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path))
    coord = _coordinator()
    state = _bond_state(json.dumps({
        "decision": "APPROVED", "reason": "sound", "confidence": 0.9,
        "approved_mcp_tools": [],
    }))
    coord._check_bond_gate(state)

    resumed = _bond_state(None)          # task.output is not persisted
    resumed.mission_id = state.mission_id
    assert Coordinator._structured_bond_decision(resumed) is None
    approved, detail = coord._check_bond_gate(resumed)
    assert approved is True, detail
    assert "bond_approve_plan.json" in detail


def test_a_decision_bond_wrote_itself_is_never_overwritten(monkeypatch, tmp_path):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path))
    state = _bond_state(json.dumps({
        "decision": "APPROVED", "reason": "from the response", "confidence": 0.9,
        "approved_mcp_tools": [],
    }))
    existing = tmp_path / state.mission_id / "bond_decisions" / "bond_approve_plan.json"
    existing.parent.mkdir(parents=True)
    existing.write_text('{"decision": "APPROVED", "reason": "written by BOND"}', encoding="utf-8")

    _coordinator()._check_bond_gate(state)
    assert "written by BOND" in existing.read_text(encoding="utf-8")


def test_a_rejection_is_persisted_too_so_resume_still_blocks(monkeypatch, tmp_path):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path))
    coord = _coordinator()
    state = _bond_state(json.dumps({
        "decision": "REJECTED", "reason": "the PRD is missing", "confidence": 0.9,
        "approved_mcp_tools": [],
    }))
    assert coord._check_bond_gate(state)[0] is False

    resumed = _bond_state(None)
    resumed.mission_id = state.mission_id
    approved, detail = coord._check_bond_gate(resumed)
    assert approved is False
    assert "REJECTED" in detail


# ── A structured review verdict survives into review_report.md ───────────────
#
# The live codex run that prompted these: with a schema on the review task,
# REVIEW never writes its report, _write_output persists the JSON object to
# review_report.md, and _parse_review_verdict reads UNKNOWN from it. UNKNOWN is
# terminal in the loop, so a resume turns a real NEEDS_FIXES into a mission
# FAILED for "no parseable verdict".


def test_a_structured_review_verdict_is_written_out_as_markdown(tmp_path):
    report = tmp_path / "review_report.md"
    _persist_structured_report(report, "NEEDS_FIXES", "- [HIGH] (a.py) no error handling")
    assert _parse_review_verdict(report) == ("NEEDS_FIXES", "- [HIGH] (a.py) no error handling")


def test_the_persisted_report_is_what_a_resume_reads(tmp_path):
    # Exactly the live failure: the only artifact is the JSON object itself.
    report = tmp_path / "review_report.md"
    payload = {
        "verdict": "NEEDS_FIXES",
        "findings": [{"severity": "HIGH", "file": "w.py", "issue": "no missing-file handling", "fix": "sys.exit"}],
    }
    report.write_text(json.dumps(payload), encoding="utf-8")
    assert _parse_review_verdict(report)[0] == "UNKNOWN"

    verdict, outstanding = structured_verdict(_review_task(json.dumps(payload)))
    _persist_structured_report(report, verdict, outstanding)

    # task.output is gone on a resume; the artifact alone must still say fix it.
    verdict, outstanding = _parse_review_verdict(report)
    assert verdict == "NEEDS_FIXES"
    assert "no missing-file handling" in outstanding


def test_a_report_review_wrote_itself_is_never_overwritten(tmp_path):
    report = tmp_path / "review_report.md"
    own = "# Review\n\nLong prose.\n\nRECOMMENDATION: APPROVED\n"
    report.write_text(own, encoding="utf-8")
    _persist_structured_report(report, "NEEDS_FIXES", "- [LOW] nit")
    assert report.read_text(encoding="utf-8") == own


def test_an_approval_is_persisted_too_so_resume_does_not_block(tmp_path):
    report = tmp_path / "review_report.md"
    _persist_structured_report(report, "APPROVED", "")
    assert _parse_review_verdict(report) == ("APPROVED", "")


# ── The artifact tier still has to read a real report ────────────────────────
#
# Two of the four CLI providers (kilo, opencode) cannot request a schema, so
# the markdown parser is their only channel. This is the shape kilo actually
# produced on a live review: the verdict under a heading, on its own line.


KILO_REPORT = """# Review Report - wordcount.py

**Verdict:** NEEDS_FIXES

## Blocking Findings

- `wordcount.py:5` - missing file raises an uncaught FileNotFoundError.

## Recommendation

NEEDS_FIXES

## Outstanding Items

- Add missing-file handling using sys.exit(...) per BUILD_SPEC.md.
- Refactor open(path) to use a with statement.
"""


def test_a_verdict_under_its_heading_is_read(tmp_path):
    report = tmp_path / "review_report.md"
    report.write_text(KILO_REPORT, encoding="utf-8")
    verdict, outstanding = _parse_review_verdict(report)
    assert verdict == "NEEDS_FIXES"
    assert "missing-file handling" in outstanding
    assert "with statement" in outstanding


def test_the_single_line_contract_form_still_works(tmp_path):
    report = tmp_path / "review_report.md"
    report.write_text("# R\n\nRECOMMENDATION: APPROVED\n", encoding="utf-8")
    assert _parse_review_verdict(report) == ("APPROVED", "")


def test_needs_fixes_anywhere_beats_an_approved_elsewhere(tmp_path):
    # Fail closed: a report that says both is malformed, and an extra fix round
    # is cheaper than approving a blocker.
    report = tmp_path / "review_report.md"
    report.write_text(
        "**Verdict:** NEEDS_FIXES\n\n## Recommendation\n\nAPPROVED\n"
        "\n## Outstanding Items\n\n- fix the thing\n",
        encoding="utf-8")
    assert _parse_review_verdict(report) == ("NEEDS_FIXES", "- fix the thing")


def test_a_report_with_no_verdict_at_all_is_still_unknown(tmp_path):
    report = tmp_path / "review_report.md"
    report.write_text("# Review\n\nLooks fine to me.\n", encoding="utf-8")
    assert _parse_review_verdict(report) == ("UNKNOWN", "")


def test_the_free_text_tier_reads_an_underscored_verdict(tmp_path):
    report = tmp_path / "review_report.md"
    # Mid-sentence, so the label tier above (which anchors to a line start)
    # cannot see it — this is the tier that used to read the word as "NEEDS".
    report.write_text("Summary\n\nOur overall recommendation NEEDS_FIXES\n", encoding="utf-8")
    assert _parse_review_verdict(report)[0] == "NEEDS_FIXES"
