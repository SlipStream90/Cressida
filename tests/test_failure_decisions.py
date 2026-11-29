"""A failed task leads to a decision, not straight to a dead mission.

The old batch loop set MissionStatus.FAILED the moment any task in a batch came
back FAILED, so a gateway hiccup in the last phase wrote off six phases of real
work and the only recovery was a human noticing and resuming by hand. These
cover the decision table (orchestration/failures.py) and what the coordinator
does with its answer.
"""
from __future__ import annotations

import json

import pytest

from cressida.cli.commands import _build_mission_state, _rehydrate_from_execution_state
from cressida.core import AgentRole, MissionState, MissionStatus, Task, TaskStatus
from cressida.core.events import EventBus, EventType
from cressida.core.paths import mission_dir, project_dir, resolve_mission_artifact_path
from cressida.core.registry import AgentRegistry
from cressida.memory.system import MemorySystem
from cressida.orchestration.coordinator import Coordinator
from cressida.orchestration.failures import (
    DEFAULT_MAX_ATTEMPTS,
    ESCALATE,
    FAIL,
    RETRY,
    FailureRecord,
    decide,
    decide_batch,
)


# ── The table ────────────────────────────────────────────────────────────────


def _record(*, transient: bool, attempt: int) -> FailureRecord:
    return FailureRecord(
        task_id="research", agent="INTELLIGENCE", error="boom",
        transient=transient, attempt=attempt,
    )


@pytest.mark.parametrize("transient", [True, False])
def test_a_first_failure_is_retried_whatever_it_looks_like(transient):
    assert decide(_record(transient=transient, attempt=1)) == RETRY


def test_an_exhausted_transient_failure_escalates():
    # Someone else's outage. A human fixing it and resuming is the remedy, and
    # ESCALATED keeps the completed phases live where FAILED wrote them off.
    assert decide(_record(transient=True, attempt=DEFAULT_MAX_ATTEMPTS)) == ESCALATE


def test_an_exhausted_real_failure_still_fails():
    # The one case where the old unconditional verdict was right.
    assert decide(_record(transient=False, attempt=DEFAULT_MAX_ATTEMPTS)) == FAIL


def test_the_batch_takes_the_worst_action_and_stamps_each_record():
    broken = _record(transient=False, attempt=DEFAULT_MAX_ATTEMPTS)
    flaky = _record(transient=True, attempt=1)
    # Re-running the flaky sibling buys nothing: the mission cannot get past
    # the broken task either way.
    assert decide_batch([flaky, broken]) == FAIL
    assert flaky.decision == RETRY and broken.decision == FAIL


def test_the_record_reads_transience_off_the_task_not_the_error_text():
    # The executor classifies the error to govern its own in-task retry and
    # stamps the answer; a second classifier here could disagree with the one
    # that actually ran.
    task = Task(id="research", name="R", description="d", agent=AgentRole.INTELLIGENCE)
    task.error = "504 gateway timeout"
    assert FailureRecord.from_task(task, attempt=1).transient is False
    task.metadata["transient_failure"] = True
    assert FailureRecord.from_task(task, attempt=1).transient is True


# ── What the coordinator does with it ────────────────────────────────────────


class _MockAgent:
    """Writes whatever its task declared, so the executor's guards pass."""

    def __init__(self, role: AgentRole) -> None:
        self.role = role

    async def get_capabilities(self) -> list[str]:
        return ["*"]

    def _write_declared(self, state: MissionState, task: Task) -> None:
        if self.role == AgentRole.BOND:
            decisions = mission_dir(state.mission_id) / "bond_decisions"
            decisions.mkdir(parents=True, exist_ok=True)
            (decisions / f"{task.id}.json").write_text(json.dumps({
                "decision": "APPROVED", "reason": "mock", "approved_mcp_tools": [],
            }), encoding="utf-8")
        elif self.role == AgentRole.BRANCH:
            target = project_dir(state)
            target.mkdir(parents=True, exist_ok=True)
            (target / "mock_output.txt").write_text("mock", encoding="utf-8")
        elif self.role == AgentRole.REVIEW:
            # The review gate runs inside the mission now (see
            # Coordinator._handle_review), so a mock REVIEW has to produce a
            # parseable verdict for the same reason mock BOND has to produce a
            # decision — "mock artifact for review" reads as UNKNOWN, which
            # blocks the mission by design.
            from cressida.orchestration.review import report_path
            path = report_path(task, state.mission_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Mock review\n\nRECOMMENDATION: APPROVED\n", encoding="utf-8")
        for raw in task.metadata.get("writes", []):
            path = resolve_mission_artifact_path(
                raw.replace("<mission_id>", state.mission_id), state.mission_id
            )
            out = path if path.suffix else path / f"{task.id}.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            if not out.exists():
                out.write_text(f"mock artifact for {task.id}", encoding="utf-8")

    async def execute(self, state: MissionState, task: Task, event_bus: EventBus | None = None):
        self._write_declared(state, task)
        return f"mock output for {task.id}"


class _FailsThenWorks(_MockAgent):
    """Fails one task's first `failures` runs, then behaves.

    Scoped to a single task id because a role covers several: INTELLIGENCE owns
    both research and product_definition, so counting every call to the role
    would conflate the retry under test with ordinary work.
    """

    def __init__(
        self, role: AgentRole, failures: int, error: str,
        raises: bool = True, task_id: str = "research",
    ) -> None:
        super().__init__(role)
        self._left = failures
        self._error = error
        self._raises = raises
        self._task_id = task_id
        self.calls: dict[str, int] = {}

    async def execute(self, state, task, event_bus=None):
        self.calls[task.id] = self.calls.get(task.id, 0) + 1
        if task.id == self._task_id and self._left > 0:
            self._left -= 1
            if self._raises:
                raise RuntimeError(self._error)
            # No raise and nothing written: the has_usable_output guard fails
            # the task with a bare `return` *inside* the executor's retry loop,
            # so this class of failure used to get no retry at all.
            return "I reviewed the situation and concluded everything is fine."
        return await super().execute(state, task, event_bus)


def _registry(special=None) -> AgentRegistry:
    registry = AgentRegistry()
    for role in AgentRole:
        if special is not None and role == special.role:
            registry.register(special)
        else:
            registry.register(_MockAgent(role))
    return registry


def _coordinator(registry: AgentRegistry, bus: EventBus | None = None) -> Coordinator:
    coord = Coordinator(registry, bus or EventBus(), MemorySystem())
    coord._executor._retry_delay = 0  # no exponential backoff sleeps in tests
    return coord


def _mission(tmp_path, monkeypatch, mission_id):
    monkeypatch.setenv("CRESSIDA_MISSIONS_DIR", str(tmp_path / "missions"))
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return _build_mission_state(
        mission_id, "build a small utility", target_dir=str(project), trivial=True
    ), project


@pytest.mark.asyncio
async def test_a_flaky_task_no_longer_writes_off_the_mission(tmp_path, monkeypatch):
    # The headline change: research fails once, so every downstream task gets
    # BLOCKED, and the mission still completes.
    state, project = _mission(tmp_path, monkeypatch, "mission_fd_flaky")
    # 3 failures exhausts the executor's own in-task transient retry, so the
    # 4th run is the one the coordinator's decision table buys.
    flaky = _FailsThenWorks(AgentRole.INTELLIGENCE, 3, "504 gateway timeout")

    result = await _coordinator(_registry(flaky)).run_mission(state)

    assert result.status == MissionStatus.COMPLETED, [
        (t.id, t.status, t.error) for t in result.tasks.values() if t.error
    ]
    for task in result.tasks.values():
        assert task.status == TaskStatus.COMPLETED, f"{task.id} left {task.status}"
    assert (project / "mock_output.txt").exists()
    # Retried once at the mission level, and the failure is still on record.
    assert [f["decision"] for f in result.metadata["failures"]] == [RETRY]
    assert flaky.calls["research"] == 4


@pytest.mark.asyncio
async def test_a_task_that_produced_nothing_usable_gets_a_retry(tmp_path, monkeypatch):
    state, _ = _mission(tmp_path, monkeypatch, "mission_fd_noout")
    silent = _FailsThenWorks(AgentRole.INTELLIGENCE, 1, "", raises=False)

    result = await _coordinator(_registry(silent)).run_mission(state)

    assert result.status == MissionStatus.COMPLETED
    assert silent.calls["research"] == 2
    assert result.metadata["failures"][0]["transient"] is False


@pytest.mark.asyncio
async def test_a_task_that_always_fails_for_real_still_fails_the_mission(tmp_path, monkeypatch):
    state, project = _mission(tmp_path, monkeypatch, "mission_fd_real")
    broken = _FailsThenWorks(AgentRole.INTELLIGENCE, 99, "ImportError: no module named widget")

    events: list[tuple] = []
    bus = EventBus()
    bus.subscribe(EventType.MISSION_FAILED, lambda e: events.append(("failed", e)))
    result = await _coordinator(_registry(broken), bus).run_mission(state)

    assert result.status == MissionStatus.FAILED
    # Tried twice, then stopped — downstream work never ran.
    assert [f["decision"] for f in result.metadata["failures"]] == [RETRY, FAIL]
    assert not (project / "mock_output.txt").exists()

    saved = json.loads(
        (mission_dir("mission_fd_real") / "execution_state.json").read_text(encoding="utf-8")
    )
    assert saved["status"] == "FAILED"
    assert len(saved["failures"]) == 2


@pytest.mark.asyncio
async def test_a_task_that_always_fails_transiently_escalates_instead(tmp_path, monkeypatch):
    state, _ = _mission(tmp_path, monkeypatch, "mission_fd_transient")
    down = _FailsThenWorks(AgentRole.INTELLIGENCE, 99, "504 upstream idle timeout")

    result = await _coordinator(_registry(down)).run_mission(state)

    assert result.status == MissionStatus.ESCALATED
    assert [f["decision"] for f in result.metadata["failures"]] == [RETRY, ESCALATE]
    # Says why, under its own key — not bond_gate_blocked, which means BOND
    # refused the plan and whose resolution resets the BOND task.
    assert "needs a human" in result.metadata["failure_block"]
    assert "bond_gate_blocked" not in result.metadata
    saved = json.loads(
        (mission_dir("mission_fd_transient") / "execution_state.json").read_text(encoding="utf-8")
    )
    assert saved["status"] == "ESCALATED"
    assert "failure_block" in saved

    # Resolving it has to clear the marker, or the resumed mission still
    # claims it is waiting on a human.
    from cressida.orchestration.escalation import resolve_mission_escalation
    summary = resolve_mission_escalation("mission_fd_transient", "retry", "tester")
    assert summary["failure_block_cleared"] is True
    saved = json.loads(
        (mission_dir("mission_fd_transient") / "execution_state.json").read_text(encoding="utf-8")
    )
    assert "failure_block" not in saved
    # The history itself stays: it is what the attempt count is derived from.
    assert len(saved["failures"]) == 2


@pytest.mark.asyncio
async def test_the_attempt_count_survives_a_resume(tmp_path, monkeypatch):
    # Resume leaves a FAILED task PENDING so it re-runs. Without a durable
    # count, each resume would hand the table a fresh attempt 1 and a mission
    # could be resumed into retrying the same task forever.
    state, _ = _mission(tmp_path, monkeypatch, "mission_fd_resume")
    mission_dir("mission_fd_resume").mkdir(parents=True, exist_ok=True)
    (mission_dir("mission_fd_resume") / "execution_state.json").write_text(json.dumps({
        "mission_id": "mission_fd_resume",
        "status": "FAILED",
        "tasks": {"research": {"status": "FAILED", "agent": "INTELLIGENCE",
                               "name": "Research phase", "error": "boom"}},
        "trivial": True,
        "failures": [
            {"task_id": "research", "agent": "INTELLIGENCE", "error": "boom",
             "transient": False, "attempt": 1, "decision": RETRY, "at": "x"},
            {"task_id": "research", "agent": "INTELLIGENCE", "error": "boom",
             "transient": False, "attempt": 2, "decision": FAIL, "at": "x"},
        ],
    }), encoding="utf-8")

    _rehydrate_from_execution_state(state, "mission_fd_resume")
    assert len(state.metadata["failures"]) == 2

    broken = _FailsThenWorks(AgentRole.INTELLIGENCE, 99, "ImportError: still broken")
    result = await _coordinator(_registry(broken)).run_mission(state)

    assert result.status == MissionStatus.FAILED
    assert broken.calls["research"] == 1, "a resume must not restart the attempt count"
    assert result.metadata["failures"][-1]["attempt"] == 3
