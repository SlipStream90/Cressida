"""The review gate, now a check inside the mission's own loop.

It used to run outside: the CLI finished the mission, read the verdict, and on
NEEDS_FIXES built a separate sub-mission per round (`<root>_fix1`, `_fix2`, …)
with its own DAG and its own Coordinator. A fix round is now two tasks added to
the live graph, so these exercise Coordinator._handle_review instead of the
deleted cli.commands._run_review_loop.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from cressida.core import AgentRole, MissionState, MissionStatus, Task, TaskStatus
from cressida.core.events import EventBus
from cressida.core.paths import mission_dir
from cressida.core.registry import AgentRegistry
from cressida.memory.system import MemorySystem
from cressida.orchestration import review
from cressida.orchestration.coordinator import Coordinator


def _state(mission_id: str, tmp_path) -> MissionState:
    state = MissionState(mission_id=mission_id, brief="build a thing", status=MissionStatus.IN_PROGRESS)
    state.metadata["project_dir"] = str(tmp_path / "project")
    state.add_task(Task(
        id="review",
        name="Code review",
        description="Review the target project",
        agent=AgentRole.REVIEW,
        status=TaskStatus.COMPLETED,
        metadata={"writes": [f"missions/{mission_id}/review_report.md"]},
    ))
    return state


def _coord() -> Coordinator:
    return Coordinator(AgentRegistry(), EventBus(), MemorySystem())


def _write_report(mission_id: str, body: str) -> None:
    path = mission_dir(mission_id) / "review_report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def test_an_unparseable_verdict_blocks_the_mission(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_unknown"
    _write_report(mission_id, "Review finished, see notes.")
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is False
    assert state.status == MissionStatus.FAILED
    assert "parseable review verdict" in state.metadata["review_loop_blocked"]


def test_needs_fixes_without_items_blocks_rather_than_looping(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_noitems"
    _write_report(mission_id, "RECOMMENDATION: NEEDS_FIXES\n\nNothing enumerated.\n")
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is False
    assert state.status == MissionStatus.FAILED
    assert "without parseable outstanding items" in state.metadata["review_loop_blocked"]


def test_the_round_cap_blocks_the_mission(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    monkeypatch.setenv("CRESSIDA_MAX_REVIEW_ROUNDS", "0")
    mission_id = "mission_review_exhausted"
    _write_report(
        mission_id,
        "RECOMMENDATION: NEEDS_FIXES\n\n## Outstanding Items\n- Fix the failing test\n",
    )
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is False
    assert state.status == MissionStatus.FAILED
    assert state.metadata["review_loop_exhausted"] is True
    assert "Fix the failing test" in state.metadata["review_loop_last_outstanding"]


def test_an_approval_lets_the_mission_carry_on(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_ok"
    _write_report(mission_id, "# R\n\nRECOMMENDATION: APPROVED\n")
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is True
    assert state.status == MissionStatus.IN_PROGRESS
    assert "review_rounds" not in state.metadata


def test_needs_fixes_adds_a_fix_round_to_the_live_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_round"
    _write_report(
        mission_id,
        "RECOMMENDATION: NEEDS_FIXES\n\n## Outstanding Items\n"
        "- Handle the missing-file case\n- Close the file handle\n",
    )
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is True
    assert state.metadata["review_rounds"] == 1

    fix = state.tasks["implementation_fix_1"]
    again = state.tasks["review_1"]
    assert fix.agent == AgentRole.BRANCH and fix.depends_on == ["review"]
    assert again.agent == AgentRole.REVIEW and again.depends_on == ["implementation_fix_1"]
    # BRANCH is told what to fix, not left to re-read the report and guess.
    assert "Handle the missing-file case" in fix.description
    # Its own report path: overwriting the previous one would destroy the
    # record of what this round was asked to fix.
    assert again.metadata["writes"] == [f"missions/{mission_id}/review_report_round1.md"]
    assert "output_schema" in again.metadata

    # Schedulable, in the right order, off the live graph.
    assert coord._next_batch(state) == ["implementation_fix_1"]
    state.tasks["implementation_fix_1"].status = TaskStatus.COMPLETED
    assert coord._next_batch(state) == ["review_1"]

    # And durable, so a resume does not lose a half-finished round.
    coord._persist_state(state)
    saved = json.loads((mission_dir(mission_id) / "execution_state.json").read_text(encoding="utf-8"))
    assert [t["id"] for t in saved["added_tasks"]] == ["implementation_fix_1", "review_1"]


def test_a_second_round_chains_onto_the_first(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_round2"
    _write_report(
        mission_id,
        "RECOMMENDATION: NEEDS_FIXES\n\n## Outstanding Items\n- First thing\n",
    )
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)
    asyncio.run(coord._handle_review(state, state.tasks["review"]))

    # Round 1's review comes back still unhappy, from its own report file.
    round1 = state.tasks["review_1"]
    path = mission_dir(mission_id) / "review_report_round1.md"
    path.write_text(
        "RECOMMENDATION: NEEDS_FIXES\n\n## Outstanding Items\n- Second thing\n",
        encoding="utf-8",
    )
    state.tasks["implementation_fix_1"].status = TaskStatus.COMPLETED
    round1.status = TaskStatus.COMPLETED

    assert asyncio.run(coord._handle_review(state, round1)) is True
    assert state.metadata["review_rounds"] == 2
    assert state.tasks["implementation_fix_2"].depends_on == ["review_1"]
    assert "Second thing" in state.tasks["implementation_fix_2"].description


def test_the_structured_channel_is_preferred_and_left_on_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_review_structured"
    state = _state(mission_id, tmp_path)
    task = state.tasks["review"]
    # A schema-capable provider can return the verdict and never write the
    # report; the artifact then has to be reconstructed or a resume reads
    # nothing. (The report file does not exist at all here.)
    task.output = json.dumps({
        "verdict": "NEEDS_FIXES",
        "findings": [{"severity": "HIGH", "file": "w.py", "issue": "no error handling", "fix": "guard it"}],
    })
    coord = _coord()
    coord._build_graph(state)

    assert asyncio.run(coord._handle_review(state, task)) is True
    assert "no error handling" in state.tasks["implementation_fix_1"].description
    assert review.parse_report(mission_dir(mission_id) / "review_report.md")[0] == "NEEDS_FIXES"


def test_the_gate_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("CRESSIDA_REVIEW_LOOP", "0")
    assert review.enabled() is False
    monkeypatch.delenv("CRESSIDA_REVIEW_LOOP")
    assert review.enabled() is True


def test_the_round_count_survives_a_resume(tmp_path, monkeypatch):
    """Found on the first live fix round: review_rounds was set in metadata but
    never persisted, so a resumed mission read zero and was granted a fresh set
    of rounds — an unbounded loop assembled out of individually bounded runs."""
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    monkeypatch.setenv("CRESSIDA_MAX_REVIEW_ROUNDS", "1")
    mission_id = "mission_review_rounds_resume"
    _write_report(
        mission_id,
        "RECOMMENDATION: NEEDS_FIXES\n\n## Outstanding Items\n- First thing\n",
    )
    state = _state(mission_id, tmp_path)
    coord = _coord()
    coord._build_graph(state)
    assert asyncio.run(coord._handle_review(state, state.tasks["review"])) is True
    assert state.metadata["review_rounds"] == 1

    saved = json.loads((mission_dir(mission_id) / "execution_state.json").read_text(encoding="utf-8"))
    assert saved["review_rounds"] == 1

    # Resume: same mission, round 1 already spent, cap is 1.
    from cressida.cli.commands import _rehydrate_from_execution_state
    resumed = _state(mission_id, tmp_path)
    _rehydrate_from_execution_state(resumed, mission_id)
    assert resumed.metadata["review_rounds"] == 1

    coord2 = _coord()
    coord2._build_graph(resumed)
    # Its review is still unhappy, but the budget is gone.
    assert asyncio.run(coord2._handle_review(resumed, resumed.tasks["review"])) is False
    assert resumed.status == MissionStatus.FAILED
    assert resumed.metadata["review_loop_exhausted"] is True
