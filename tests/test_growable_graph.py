"""The task graph can grow while the mission runs.

The DAG used to be built once and walked as a precomputed list of batches
(`schedule.parallel_batches`), so there was nowhere to put work a mission only
discovers halfway through. Batches now come from the live graph one at a time,
and `extend_graph` adds to it.
"""
from __future__ import annotations

import json

import pytest

from cressida.cli.commands import _build_mission_state, _rehydrate_from_execution_state
from cressida.core import AgentRole, MissionState, MissionStatus, Task, TaskStatus
from cressida.core.events import EventBus
from cressida.core.paths import mission_dir
from cressida.core.registry import AgentRegistry
from cressida.memory.system import MemorySystem
from cressida.orchestration.coordinator import Coordinator
from cressida.orchestration.dependency_graph import CyclicDependencyError


def _coord() -> Coordinator:
    return Coordinator(AgentRegistry(), EventBus(), MemorySystem())


def _state() -> MissionState:
    state = MissionState(mission_id="mission_gg", brief="b", status=MissionStatus.IN_PROGRESS)
    state.add_task(Task(id="a", name="A", description="d", agent=AgentRole.INTELLIGENCE))
    state.add_task(Task(id="b", name="B", description="d", agent=AgentRole.Q, depends_on=["a"]))
    return state


def _task(tid: str, deps: list[str]) -> Task:
    return Task(id=tid, name=tid, description="d", agent=AgentRole.BRANCH, depends_on=deps)


def test_a_new_task_becomes_schedulable():
    coord, state = _coord(), _state()
    coord._build_graph(state)
    assert coord._next_batch(state) == ["a"]

    state.tasks["a"].status = TaskStatus.COMPLETED
    assert coord._next_batch(state) == ["b"]

    # Added mid-run, depending on a task that is already finished.
    assert coord.extend_graph(state, [_task("c", ["a"])]) == ["c"]
    assert sorted(coord._next_batch(state)) == ["b", "c"]


def test_a_new_task_waits_for_its_dependency():
    coord, state = _coord(), _state()
    coord._build_graph(state)
    coord.extend_graph(state, [_task("c", ["b"])])
    # b has not run, so c is not ready even though it exists.
    assert coord._next_batch(state) == ["a"]


def test_an_extension_that_would_make_a_cycle_is_refused_whole():
    coord, state = _coord(), _state()
    coord._build_graph(state)
    # Existing edges cannot be changed from here, so a cycle can only come
    # from inside the extension: two tasks waiting on each other, which is the
    # shape a bad decider proposes.
    with pytest.raises(CyclicDependencyError):
        coord.extend_graph(state, [_task("c", ["d"]), _task("d", ["c"])])
    # Rolled back whole — a half-applied extension would leave the graph
    # unrunnable with nothing left to undo it.
    assert "c" not in coord._graph.nodes and "d" not in coord._graph.nodes
    assert "c" not in state.tasks and "d" not in state.tasks
    assert state.metadata.get("added_tasks", []) == []
    # Still runnable afterwards.
    assert coord._next_batch(state) == ["a"]


def test_a_task_that_depends_on_itself_is_refused():
    coord, state = _coord(), _state()
    coord._build_graph(state)
    with pytest.raises(CyclicDependencyError):
        coord.extend_graph(state, [_task("c", ["c"])])
    assert "c" not in state.tasks


def test_only_pending_tasks_are_handed_back():
    # get_ready_nodes returns anything not completed, FAILED and BLOCKED
    # included; handing those back would spin the run loop forever.
    coord, state = _coord(), _state()
    coord._build_graph(state)
    state.tasks["a"].status = TaskStatus.FAILED
    assert coord._next_batch(state) == []

    state.tasks["a"].status = TaskStatus.COMPLETED
    state.tasks["b"].status = TaskStatus.BLOCKED
    assert coord._next_batch(state) == []


def test_an_already_known_task_is_not_added_twice():
    coord, state = _coord(), _state()
    coord._build_graph(state)
    assert coord.extend_graph(state, [_task("b", ["a"])]) == []
    assert len(state.metadata.get("added_tasks", [])) == 0


def test_added_tasks_survive_a_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    mission_id = "mission_gg_resume"
    project = tmp_path / "project"
    project.mkdir()

    state = _build_mission_state(mission_id, "build a small utility", target_dir=str(project), trivial=True)
    coord = _coord()
    coord._build_graph(state)
    coord.extend_graph(state, [Task(
        id="implementation_fix_1", name="Fix round 1", description="fix the findings",
        agent=AgentRole.BRANCH, depends_on=["review"],
        metadata={"writes": [f"missions/{mission_id}/implementation/"]},
    )])
    for task in state.tasks.values():
        task.status = TaskStatus.COMPLETED
    state.tasks["implementation_fix_1"].status = TaskStatus.PENDING
    coord._persist_state(state)

    saved = json.loads((mission_dir(mission_id) / "execution_state.json").read_text(encoding="utf-8"))
    assert [t["id"] for t in saved["added_tasks"]] == ["implementation_fix_1"]

    # A resume rebuilds the DAG from the brief, which knows nothing about it.
    resumed = _build_mission_state(mission_id, "build a small utility", target_dir=str(project), trivial=True)
    assert "implementation_fix_1" not in resumed.tasks
    _rehydrate_from_execution_state(resumed, mission_id)

    task = resumed.tasks["implementation_fix_1"]
    assert task.status == TaskStatus.PENDING
    assert task.agent == AgentRole.BRANCH
    assert task.depends_on == ["review"]
    assert task.metadata["writes"] == [f"missions/{mission_id}/implementation/"]
    # And it is the only thing left to run.
    coord2 = _coord()
    coord2._build_graph(resumed)
    assert coord2._next_batch(resumed) == ["implementation_fix_1"]
