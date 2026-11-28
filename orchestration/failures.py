"""What a failed task means, and what to do about it.

Before this, a failed task was the end of a mission: ``run_mission``'s batch
loop set ``MissionStatus.FAILED`` the moment any task in a batch came back
FAILED, and ``_finalize_mission`` did the same for anything FAILED or BLOCKED.
Six phases of real work were written off because the seventh hit a gateway
hiccup, and the only recovery was a human noticing and resuming by hand.

So a failure now produces a *record* and a *decision* instead of a verdict on
the whole mission. The record is what a decider needs to choose: which task,
what went wrong, whether it looks transient, and how many times this task has
already failed. ``decide`` is that chooser, deliberately a rule table rather
than an agent — TANNER becomes the decider once the graph can grow (problem
#3), and a table that can be read in one screen is the right thing to replace
later.

Two of the four actions the plan names are not here yet, on purpose:

* RETRY_ALTERNATE (same task, different agent-model) needs somewhere to get an
  alternate from. ``AgentRegistry`` holds exactly one agent per role and
  ``register`` refuses a second, so this is provider/gateway work, not a
  decision-table entry.
* REPLAN needs to add tasks to a running graph, which is problem #3.

Both would be new ``Action`` members and one more table row each, which is the
point of keeping the table this small.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from cressida.core import Task

# What to do with a failure. Values are what lands in execution_state.json.
RETRY = "retry"
ESCALATE = "escalate"
FAIL = "fail"

# A failure survives this many *mission-level* attempts before the decision
# stops being "run it again". The executor has its own in-task retry for
# transient errors (TaskExecutor._is_transient_failure, 3 attempts), so this is
# the outer tier: a whole-task re-run, guards and all.
DEFAULT_MAX_ATTEMPTS = 2


@dataclass(slots=True)
class FailureRecord:
    task_id: str
    agent: str
    error: str
    transient: bool
    attempt: int
    decision: str = ""
    at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent": self.agent,
            "error": self.error,
            "transient": self.transient,
            "attempt": self.attempt,
            "decision": self.decision,
            "at": self.at,
        }

    @classmethod
    def from_task(cls, task: Task, attempt: int) -> "FailureRecord":
        """Build the record for a task the executor just marked FAILED.

        ``transient`` is read from metadata rather than re-derived: the
        executor already classifies the error to decide its own in-task retry
        (TaskExecutor._is_transient_failure) and stamps the answer on the task.
        Re-running a second classifier over ``task.error`` here would be a
        second source of truth for the same question, free to disagree with the
        one that actually governed the retries.
        """
        return cls(
            task_id=task.id,
            agent=task.agent.value if task.agent else "unknown",
            error=(task.error or "unknown error")[:2000],
            transient=bool(task.metadata.get("transient_failure")),
            attempt=attempt,
        )


def decide(record: FailureRecord, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> str:
    """What to do about one failure.

    The table:

    * attempts left -> RETRY. Covers the failure classes where a plain re-run
      is the known remedy: a gateway that closed the connection, an agent that
      returned prose instead of writing its artifact, a CLI killed by the OS.
      The artifact guards in ``TaskExecutor.execute_task`` reach this tier for
      the first time — they fail with a bare ``return`` *inside* the retry
      loop, so until now "produced no usable output" got zero retries.
    * out of attempts, transient -> ESCALATE. Something outside the mission is
      broken (provider down, auth expired). A human resolving it and resuming
      is the fix, and that path already exists (orchestration/escalation.py),
      so ESCALATED says more than FAILED and keeps the completed work live.
    * out of attempts, real -> FAIL. Unchanged from the old behaviour, which is
      the point: this is the one case where the old verdict was right.
    """
    if record.attempt < max_attempts:
        return RETRY
    return ESCALATE if record.transient else FAIL


def decide_batch(records: list[FailureRecord], max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> str:
    """The action for a batch, which is the worst of its records'.

    Precedence FAIL > ESCALATE > RETRY. A batch holds tasks that run in
    parallel, so one genuinely broken task means re-running its flaky sibling
    buys nothing: the mission cannot proceed past the broken one either way.
    Each record keeps its own ``decision`` so the persisted history shows what
    was decided per task, not just what the batch did.
    """
    actions = set()
    for record in records:
        record.decision = decide(record, max_attempts)
        actions.add(record.decision)
    for action in (FAIL, ESCALATE, RETRY):
        if action in actions:
            return action
    return RETRY
