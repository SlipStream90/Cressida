from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from cressida.core.events import Event, EventBus, EventType
from cressida.core.paths import cressida_home, mission_dir, project_dir
from cressida.core.providers.claude_cli_agent import filter_dynamic_tools
from cressida.core.registry import AgentRegistry
from cressida.core.types import AgentRole, MissionState, MissionStatus, Task, TaskStatus
from cressida.memory.system import MemorySystem
from cressida.state.shared_state import SharedState

from cressida.learning import Curator, PlaybookStore, ReflectionEngine, SkillSynthesizer

from .dependency_graph import CyclicDependencyError, DependencyGraph
from . import review
from .failures import ESCALATE, RETRY, FailureRecord, decide_batch
from .verdicts import BondDecision, extract_json_object, parse_verdict
from .dispatcher import Dispatcher
from .executor import TaskExecutor
from .router import TaskRouter
from .scheduler import Scheduler


# See core/providers/claude_cli_agent.py for why this module attaches its own
# handler rather than assuming root-logger config exists elsewhere in the
# package (it doesn't, as of this change — grepping core/ and orchestration/
# found zero prior logging.getLogger/basicConfig calls).
_logger = logging.getLogger("cressida.coordinator")
if not _logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s: %(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)


class CoordinationError(Exception):
    pass


class Coordinator:
    def __init__(
        self,
        registry: AgentRegistry,
        event_bus: EventBus,
        memory: MemorySystem,
    ) -> None:
        self._registry = registry
        self._event_bus = event_bus
        self._memory = memory
        self._router = TaskRouter()
        self._dispatcher = Dispatcher(self._router)
        self._executor = TaskExecutor(registry, self._router, event_bus)
        self._graph = DependencyGraph()
        self._scheduler = Scheduler(self._graph)

        # Learning layer (agent R): reflection distils lessons into per-agent
        # playbooks after every mission; the curator keeps them consolidated.
        # Anchor to the canonical home so the write side lines up with the
        # ContextBuilder read side, which resolves knowledge/ the same way.
        pkg_dir = cressida_home()
        self._playbooks = PlaybookStore(pkg_dir / "knowledge" / "playbooks")
        self._reflection = ReflectionEngine(
            playbooks=self._playbooks,
            evaluations_path=pkg_dir / "evaluations",
        )
        self._skills = SkillSynthesizer(pkg_dir / "knowledge" / "skills")
        self._curator = Curator(playbooks=self._playbooks, skills=self._skills)

    async def run_mission(self, state: MissionState, shared: SharedState | None = None) -> MissionState:
        state.status = MissionStatus.IN_PROGRESS
        # Persist immediately, not just at the first batch boundary. The
        # mission's first task can run for many minutes, and until this write
        # execution_state.json still says PENDING (cli._persist_initial_state
        # writes that before handing over) — so a running mission was
        # indistinguishable on disk from one that never started, and anything
        # keying off IN_PROGRESS (mission_status, the duplicate-run guard in
        # mcp_server.run_mission) saw the wrong answer for the whole first task.
        self._persist_state(state)
        await self._event_bus.publish(
            Event(type=EventType.MISSION_STARTED, data={"mission_id": state.mission_id, "brief": state.brief}, source="coordinator")
        )

        self._snapshot_project_dir(state)

        try:
            # M commissions the mission first: prune agents/tools/skills per task
            # (annotates task.metadata) so downstream agents run lean. Recording
            # the plan is best-effort and never blocks execution.
            self._commission_mission(state)

            self._build_graph(state)
            schedule = self._scheduler.compute_schedule()
            self._memory.strategic.record_decision(
                decision_id=f"schedule_{state.mission_id}",
                title="Execution schedule",
                description=f"Schedule with {len(schedule.order)} tasks across {len(schedule.parallel_batches)} batches",
                alternatives=[],
                chosen="topological_sort",
                rationale="Optimal parallelization with dependency resolution",
                author="coordinator",
                tags=["scheduling", state.mission_id],
            )

            # Resume overlays may mark BOND completed without replaying its
            # batch. Re-check the durable approval before allowing any
            # downstream planning or implementation task to run.
            bond_task = state.tasks.get("bond_approve_plan")
            downstream_pending = any(
                task.status == TaskStatus.PENDING
                and task.id not in {"research", "methodology_research", "product_definition", "architecture"}
                for task in state.tasks.values()
            )
            if bond_task and bond_task.status == TaskStatus.COMPLETED and downstream_pending:
                approved, detail = self._check_bond_gate(state)
                if not approved:
                    state.status = MissionStatus.ESCALATED
                    state.metadata["bond_gate_blocked"] = detail
                    self._persist_state(state)
                    await self._event_bus.publish(
                        Event(type=EventType.MISSION_FAILED, data={
                            "mission_id": state.mission_id,
                            "error": f"BOND gate blocked resumed planning/implementation: {detail}",
                        }, source="coordinator")
                    )
                    return state

            # Scheduled one batch at a time off the live graph rather than
            # walking schedule.parallel_batches, which was computed once up
            # front and could not see a task added later. `schedule` above is
            # still what gets recorded as the plan; it is no longer the thing
            # being iterated.
            batch_idx = -1
            while True:
                batch_idx += 1
                batch = self._next_batch(state)
                if not batch:
                    break
                batch_tasks = [state.tasks[tid] for tid in batch]
                # Re-runs the batch while the decision table says RETRY. The
                # loop is bounded by the attempt count carried in
                # state.metadata["failures"], which is persisted, so a resumed
                # mission continues counting instead of starting over.
                while True:
                    await self._execute_batch(batch_tasks, state, batch_idx, schedule)
                    if not await self._handle_batch_failures(state, batch_tasks, batch_idx):
                        break
                if state.status in (MissionStatus.FAILED, MissionStatus.ESCALATED):
                    # The decision table gave up on this batch; it has already
                    # persisted the reason and published MISSION_FAILED. A
                    # precondition failure invalidates every downstream
                    # handoff, so nothing further in the schedule may run.
                    return state

                reviews = [
                    t for t in batch_tasks
                    if t.agent == AgentRole.REVIEW and t.status == TaskStatus.COMPLETED
                ]
                if reviews and review.enabled():
                    if not await self._handle_review(state, reviews[-1]):
                        return state

                if any(t.agent == AgentRole.BOND for t in batch_tasks):
                    approved, detail = self._check_bond_gate(state)
                    if not approved:
                        state.status = MissionStatus.ESCALATED
                        state.metadata["bond_gate_blocked"] = detail
                        self._persist_state(state)
                        await self._event_bus.publish(
                            Event(type=EventType.MISSION_FAILED, data={
                                "mission_id": state.mission_id,
                                "error": f"BOND gate blocked planning/implementation: {detail}",
                            }, source="coordinator")
                        )
                        return state

            await self._finalize_mission(state)

        except CyclicDependencyError as e:
            state.status = MissionStatus.FAILED
            self._persist_state(state)
            _logger.error("mission %s failed: cyclic dependency: %s", state.mission_id, e)
            await self._event_bus.publish(
                Event(type=EventType.MISSION_FAILED, data={"mission_id": state.mission_id, "error": str(e)}, source="coordinator")
            )

        except Exception as e:
            state.status = MissionStatus.FAILED
            self._persist_state(state)
            # str(e) is what reaches execution_state.json's "error" field
            # (below) and MISSION_FAILED's event data, but that alone drops the
            # traceback — logger.exception() records it (at the point the
            # exception is actually caught, not re-derived later) so the
            # original raise site survives even if str(e) is uninformative,
            # same rationale as the CLI failure log in claude_cli_agent.py.
            _logger.exception("mission %s failed with an uncaught exception", state.mission_id)
            await self._event_bus.publish(
                Event(type=EventType.MISSION_FAILED, data={"mission_id": state.mission_id, "error": str(e)}, source="coordinator")
            )

        return state

    def _snapshot_project_dir(self, state: MissionState) -> None:
        """Best-effort git checkpoint of the mission's target project, taken
        before any agent touches it.

        Agents now run with --permission-mode bypassPermissions (see
        core/providers/claude_cli_agent.py) — there is no per-action approval
        step left to catch a bad edit or an errant Bash command. This commit is
        the safety net that makes a mission's damage reversible: if it goes
        wrong, ``git diff``/``git reset --hard`` against this commit gets the
        project back to where it started. Uses ``--allow-empty`` so a restore
        point exists even on a first run against an already-clean tree.

        Never raises and never blocks the mission: a missing ``git`` binary, an
        unconfigured commit identity, or any other failure is logged and
        swallowed. The identity is passed per-invocation (``-c user.name=...``)
        rather than written to config, so this never mutates the user's git
        setup.
        """
        import subprocess

        raw_target = state.metadata.get("project_dir")
        if not raw_target:
            return
        target_path = Path(raw_target)
        if not target_path.is_dir():
            return

        try:
            if not (target_path / ".git").exists():
                subprocess.run(
                    ["git", "init", "-q"],
                    cwd=str(target_path), capture_output=True, text=True, timeout=30,
                )
            subprocess.run(
                ["git", "add", "-A"],
                cwd=str(target_path), capture_output=True, text=True, timeout=120,
            )
            result = subprocess.run(
                [
                    "git", "-c", "user.name=Cressida", "-c", "user.email=cressida@local",
                    "commit", "--allow-empty",
                    "-m", f"cressida: pre-mission snapshot ({state.mission_id})",
                ],
                cwd=str(target_path), capture_output=True, text=True, timeout=60,
            )
            if result.returncode == 0:
                sha = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=str(target_path), capture_output=True, text=True, timeout=15,
                ).stdout.strip()
                state.metadata["pre_mission_snapshot"] = sha
                print(f"[coordinator] pre-mission snapshot {sha[:8]} committed for {state.mission_id}")
            else:
                print(f"[coordinator] pre-mission snapshot commit failed: {result.stderr.strip()[:500]}")
        except Exception as e:
            print(f"[coordinator] pre-mission snapshot skipped: {e}")

    @staticmethod
    def _parse_bond_decision_file(path: Path) -> dict[str, Any]:
        """Normalize a BOND decision artifact into ``{"decision", "rationale",
        "approved_mcp_tools"}`` regardless of whether BOND wrote clean JSON
        (via a real ``approve_phase``/``reject_phase`` tool call) or free-text
        markdown (the observed fallback under the ``claude_cli`` provider,
        which does not expose those as real callable tools — see
        ``missions/mission_20260729_194951/bond_decisions/bond_approve_plan.md``
        for a concrete example: ``**Decision: rejected.**`` with no JSON at
        all). A JSON code fence embedded in the markdown is used for
        ``approved_mcp_tools`` if present; otherwise that list is empty,
        which is the safe default — "no tools requested" costs nothing.
        """
        import json as _json
        import re as _re

        text = path.read_text(encoding="utf-8")

        if path.suffix == ".json":
            record = _json.loads(text)
            return {
                "decision": str(record.get("decision", "")).upper(),
                "rationale": str(record.get("reason") or record.get("rationale") or ""),
                "approved_mcp_tools": record.get("approved_mcp_tools") or [],
            }

        # Markdown fallback: look for a "Decision:"/"Verdict:"/"gate": <verdict>"
        # line. BOND has been observed writing all three labels, and using the
        # unsuffixed "APPROVE"/"REJECT" as well as "APPROVED"/"REJECTED". The
        # verdict word must sit on the SAME line as (and right after) the label
        # — `label … : <verdict>` — which is how BOND actually emits it
        # ("Decision: REJECTED", "Decision recorded: **APPROVED**",
        # "My verdict: REJECTED", "**Decision: rejected.**"). This deliberately
        # does NOT allow a whole sentence of prose between the label and the
        # verdict word, because then a rejection that *restates the rubric* ("the
        # gate requires me to APPROVE only when…") or an escalation that mentions
        # "approve" earlier in its sentence would be taken as the verdict and
        # falsely unblock the mission (see mission_20260810_073356 and
        # tests/test_bond_gate_parser.py). A verdict word immediately followed by
        # more separators (e.g. the "APPROVE" inside "APPROVE / REJECT /
        # ESCALATE") is excluded so an options list can't be mistaken for the
        # decision. We scan the lines in order and take the LAST clean label
        # line's verdict — BOND's actual decision is what it writes last, after
        # any reasoning.
        verdict_re = _re.compile(
            r"(APPROVE(?:D)?|REJECT(?:ED)?|ESCALATE(?:D)?)\b", _re.IGNORECASE
        )
        # A label line may carry leading Markdown emphasis (e.g. "**Decision:
        # rejected.**"); strip a leading run of `*_~` before the label check.
        # The verdict must sit within a short window of the label on the same
        # line — `label … <verdict>` — which is how BOND actually emits it
        # ("Decision: REJECTED", "Decision recorded: **APPROVED**",
        # "My verdict: REJECTED", "**Decision: rejected.**"). Bounding the gap is
        # what keeps a rejection that *restates the rubric* ("the gate requires
        # me to APPROVE only when…") or an escalation that mentions "approve"
        # earlier in its sentence from being taken as the verdict and falsely
        # unblocking the mission (see mission_20260810_073356 and
        # tests/test_bond_gate_parser.py).
        label_re = _re.compile(
            r"(?:decision|verdict|gate)\b[^\n]{0,40}?"
            r"(APPROVE(?:D)?|REJECT(?:ED)?|ESCALATE(?:D)?)\b",
            _re.IGNORECASE,
        )
        clean: list[str] = []
        any_match: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.lstrip().lstrip("*_~")
            m = label_re.search(line)
            if not m:
                continue
            verdict = m.group(1).upper()
            any_match.append(verdict)
            # Exclude a verdict immediately continued with separators — that's an
            # option list, not a decision ("APPROVE / REJECT / ESCALATE").
            after = line[m.end():].lstrip()[:1]
            if after and after in "/\\(|":
                continue
            clean.append(verdict)
        decision = clean[-1] if clean else (any_match[-1] if any_match else "")
        decision = {"APPROVE": "APPROVED", "REJECT": "REJECTED", "ESCALATE": "ESCALATED"}.get(decision, decision)
        approved_mcp_tools: list[str] = []
        for fence in _re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, _re.DOTALL):
            try:
                fence_data = _json.loads(fence)
            except Exception:
                continue
            if isinstance(fence_data, dict) and "approved_mcp_tools" in fence_data:
                approved_mcp_tools = fence_data.get("approved_mcp_tools") or []
                break
        return {"decision": decision, "rationale": text[:400], "approved_mcp_tools": approved_mcp_tools}

    @staticmethod
    def _structured_bond_decision(state: MissionState) -> BondDecision | None:
        """BOND's verdict as returned by a schema-capable provider, or None.

        This is the authoritative channel when it exists: the provider asked
        for ``BOND_DECISION_SCHEMA`` and validated against it, so there is no
        phrasing to misread. ``task.output`` is whatever the provider's
        ``execute`` returned — a JSON string for a schema-capable provider
        (see ``_extract_result_text``'s ``structured_output`` branch), the
        agent's closing prose for everyone else, in which case this returns
        None and the caller falls back to reading the artifact.
        """
        task = state.tasks.get("bond_approve_plan")
        if task is None or not isinstance(task.output, str):
            return None
        decision, error = parse_verdict(task.output, BondDecision)
        if decision is None:
            if extract_json_object(task.output) is not None:
                # There *was* an object and it still failed — worth a line,
                # since it means the provider's own schema validation and ours
                # disagree, which is a bug in one of the two.
                _logger.warning(
                    "mission %s: BOND returned a JSON object that failed validation "
                    "(%s); falling back to the decision artifact",
                    state.mission_id, error,
                )
            return None
        return decision

    @staticmethod
    def _persist_structured_decision(state: MissionState, decision: BondDecision) -> None:
        """Write a structured verdict out as ``bond_decisions/<task>.json``.

        Needed because requesting a schema stops BOND writing the decision
        file the prompt asks for: with ``--output-schema`` its whole closing
        message becomes the JSON object, so the only artifact left is the
        ``.md`` ``_write_output`` persists that message to (observed live on
        codex: ``bond_decisions/`` held ``bond_approve_plan.md`` and no
        ``.json``).

        That matters on resume. ``task.output`` is not persisted — see
        ``_persist_state``, which saves status/agent/name/error and nothing
        else — so a resumed mission has no structured verdict to read and
        ``_check_bond_gate`` must fall back to the artifact. Without this the
        fallback's JSON tier would be empty for exactly the providers that
        validated their verdict best, leaving a resumed mission's approval
        resting on markdown-regexing a file that merely happens to contain
        JSON. Writing it here keeps both channels telling the same story.

        Never overwrites: a decision BOND wrote itself is the record, and this
        is only filling a gap. Never raises — a failure here must not turn an
        approval into a block.
        """
        task = state.tasks.get("bond_approve_plan")
        target = (
            mission_dir(state.mission_id) / "bond_decisions"
            / f"{(task.id if task else 'bond_approve_plan')}.json"
        )
        if target.exists():
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(decision.model_dump(), indent=2), encoding="utf-8"
            )
        except OSError as e:
            _logger.warning(
                "mission %s: could not persist the structured BOND decision to %s: %s",
                state.mission_id, target, e,
            )

    def _check_bond_gate(self, state: MissionState) -> tuple[bool, str]:
        """Whether BOND actually approved the plan — the real enforcement this
        gate was missing.

        Previously nothing read BOND's decision at all: ``_execute_batch``
        only checks whether the *task* completed (i.e. produced output without
        raising), not what BOND *decided*, so Planning and Implementation ran
        unconditionally even after a REJECTED or unresolved-ESCALATE verdict.
        That was tolerable when every tool call still needed human approval;
        now that mission subprocesses run with a fixed tool allowlist and no
        per-action prompt (see core/providers/claude_cli_agent.py), this is
        the last checkpoint before code gets written, so it has to actually
        gate.

        Also extracts BOND's ``approved_mcp_tools`` (per-mission additions to
        the default tool floor Q may have requested in
        ``architecture/mcp_tool_requests.json``) and stores the
        keyword-filtered result on ``state.metadata`` for ClaudeCLIAgent to
        pick up on the next subprocess launch. This filtering is deliberately
        redundant with the one ``ClaudeCLIAgent.execute`` does again right
        before building ``--allowedTools`` — see ``filter_dynamic_tools``'s
        docstring for why a single filter pass isn't trusted either.

        Fails closed: no readable decision file, an unparseable one, or any
        decision other than "APPROVED" all block the mission. This is
        deliberate — under the ``claude_cli`` provider, BOND's
        ``approve_phase``/``reject_phase``/``escalate`` tools are not real
        callable tools (see ``ClaudeCLIAgent``'s docstring and the
        ``tooling_gap`` note BOND itself has logged before, e.g.
        ``missions/mission_20260729_120842/bond_decisions/approve_plan.json``),
        so an agent that never wrote a well-formed decision file at all is
        exactly the failure mode to block on, not silently pass through.

        Returns ``(approved, detail)`` where ``detail`` explains the verdict
        or the block reason.
        """
        m_dir = mission_dir(state.mission_id)

        esc_dir = m_dir / "escalations"
        if esc_dir.is_dir():
            import json as _json
            for f in sorted(esc_dir.glob("*.json")):
                try:
                    rec = _json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if str(rec.get("status", "")).upper() == "PENDING":
                    return False, (
                        f"Unresolved escalation at {f}: {rec.get('issue', '(no issue text)')}. "
                        f"Resolve it (see resolve_escalation) before this mission can proceed."
                    )

        # Structured output first — see _structured_bond_decision. The
        # artifact parsers below stay as the fallback for providers with no
        # schema support (opencode, kilocode, gemini, openai) and for
        # decisions written before schemas existed.
        structured = self._structured_bond_decision(state)
        if structured is not None:
            self._persist_structured_decision(state, structured)
            return self._apply_bond_decision(
                state,
                decision=structured.decision,
                rationale=structured.reason,
                approved_mcp_tools=list(structured.approved_mcp_tools),
                source="structured provider output",
            )

        decisions_dir = m_dir / "bond_decisions"
        if not decisions_dir.is_dir():
            return False, (
                f"BOND produced no decisions directory at {decisions_dir}. "
                "No approval on record — refusing to proceed to planning/implementation."
            )

        # Prefer .json over .md outright, rather than "most recent by mtime" —
        # mtime is a race between BOND's own JSON write and markdown write
        # (both can land in the same second under claude_cli's non-interactive
        # tool fallback), not a meaningful signal of which one reflects BOND's
        # actual decision. JSON is structured and unambiguous; markdown-regex
        # parsing (_parse_bond_decision_file) is the fragile fallback and
        # should only be consulted when no JSON artifact exists at all. Within
        # each tier, still break ties by mtime (latest write wins).
        json_candidates = sorted(
            decisions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True,
        )
        md_candidates = sorted(
            decisions_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True,
        )
        candidates = json_candidates or md_candidates
        if not candidates:
            return False, (
                f"BOND's decisions directory ({decisions_dir}) is empty — no approval on record."
            )
        if not json_candidates:
            _logger.warning(
                "mission %s: no JSON BOND decision found, falling back to markdown-regex "
                "parsing of %s — this path is fragile (phrasing drift can misparse an "
                "actual APPROVED as unapproved); prefer BOND emitting a JSON decision file.",
                state.mission_id, candidates[0],
            )

        latest = candidates[0]
        try:
            record = self._parse_bond_decision_file(latest)
        except Exception as e:
            return False, f"BOND's decision file ({latest}) could not be parsed: {e}"

        return self._apply_bond_decision(
            state,
            decision=record["decision"],
            rationale=record["rationale"],
            approved_mcp_tools=list(record["approved_mcp_tools"]),
            source=latest.name,
        )

    @staticmethod
    def _apply_bond_decision(
        state: MissionState,
        decision: str,
        rationale: str,
        approved_mcp_tools: list[str],
        source: str,
    ) -> tuple[bool, str]:
        """Turn a verdict into the gate's ``(approved, detail)``, whichever
        channel it arrived on — one place, so the structured and artifact
        paths cannot drift on what APPROVED permits or which tools it grants."""
        if decision != "APPROVED":
            return False, (
                f"BOND's latest decision ({source}) is '{decision or '(missing)'}', "
                f"not APPROVED: {rationale[:400]}"
            )
        safe_tools, rejected_tools = filter_dynamic_tools(approved_mcp_tools)
        state.metadata["approved_mcp_tools"] = safe_tools
        if rejected_tools:
            print(
                f"[coordinator] BOND approved tool(s) blocked by keyword backstop: "
                f"{[(n, kw) for n, kw in rejected_tools]}"
            )
        tools_note = f" Additional tools granted: {safe_tools}." if safe_tools else ""
        return True, f"BOND approved ({source}): {rationale[:200]}{tools_note}"

    def _commission_mission(self, state: MissionState) -> None:
        """Run M's dispatcher, annotate tasks, and record the plan (best-effort)."""
        try:
            plan = self._dispatcher.commission(state, annotate=True)
        except Exception as e:  # never let commissioning block a mission
            print(f"[coordinator] commission skipped: {e}")
            return

        savings = self._dispatcher.estimate_savings(plan)

        # 1) Strategic memory — durable, queryable record of the plan.
        try:
            self._memory.strategic.record_decision(
                decision_id=f"commission_{state.mission_id}",
                title="M commission plan",
                description=(
                    f"Activated {len(plan.activated_agents)} agents; "
                    f"dropped {savings['tool_schemas_dropped']} tool schemas "
                    f"({savings['tool_schemas_exposed']} exposed)."
                ),
                alternatives=["commission all agents with full toolsets"],
                chosen="selective_commission",
                rationale="Minimise token usage by activating only required agents/tools.",
                author="M",
                tags=["commission", "dispatch", state.mission_id],
            )
        except Exception as e:
            print(f"[coordinator] commission memory write failed: {e}")

        # 2) Obsidian — store the plan as a subnode under the Logs branch.
        try:
            from cressida.obsidian.bridge import get_bridge

            bridge = get_bridge()
            if bridge is not None:
                body = self._render_commission_note(plan, savings)
                bridge.store_subnode(
                    branch="logs",
                    title=f"Commission — {state.mission_id}",
                    content=body,
                    tags=["commission", "dispatch"],
                    metadata={"mission_id": state.mission_id, "agent": "M"},
                )
        except Exception as e:
            print(f"[coordinator] commission obsidian write failed: {e}")

    @staticmethod
    def _render_commission_note(plan: Any, savings: dict[str, int]) -> str:
        lines = [
            f"# Commission Plan — {plan.mission_id}",
            "",
            f"**Activated agents:** {', '.join(a.value for a in plan.activated_agents)}",
            f"**Tool schemas exposed:** {savings['tool_schemas_exposed']}  ",
            f"**Tool schemas dropped:** {savings['tool_schemas_dropped']}  ",
            f"**Agents activated / available:** {savings['agents_activated']} / {savings['agents_available']}",
            "",
            "## Per-task commission",
            "",
            "| Task | Agent | Tools | Skills | Model | Skip |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for c in plan.per_task:
            lines.append(
                f"| {c.task_id} | {c.agent.value} | {', '.join(c.tools) or '—'} | "
                f"{', '.join(c.skills) or '—'} | {c.model or 'default'} | {'yes' if c.skip else 'no'} |"
            )
        return "\n".join(lines)

    def _build_graph(self, state: MissionState) -> None:
        for task_id, task in state.tasks.items():
            self._graph.add_node(task_id, weight=task.priority.value if hasattr(task.priority, "value") else 50)
        for task_id, task in state.tasks.items():
            for dep_id in task.depends_on:
                self._graph.add_dependency(task_id, dep_id)

    def extend_graph(self, state: MissionState, new_tasks: list[Task]) -> list[str]:
        """Add tasks to a mission that is already running. Returns their ids.

        The DAG used to be built once and walked as a precomputed list of
        batches, so there was nowhere to put work a mission only discovers
        halfway through — a review that wants fixes, a failure that needs a
        different approach. Adding to the graph here and scheduling off it in
        ``_next_batch`` is what makes that possible.

        Rejected as a whole if it would make a cycle: a half-applied extension
        would leave the graph unrunnable with no way back, and
        ``topological_sort`` (which ``_next_batch`` does not call) would only
        raise later, from somewhere that cannot say what caused it.

        Also recorded in ``state.metadata["added_tasks"]`` so
        ``_persist_state`` can write them out — a resume rebuilds the DAG from
        the brief, which by definition does not know about anything added
        here.
        """
        if not new_tasks:
            return []
        fresh = [t for t in new_tasks if t.id not in state.tasks]
        for task in fresh:
            self._graph.add_node(
                task.id,
                weight=task.priority.value if hasattr(task.priority, "value") else 50,
            )
            for dep_id in task.depends_on:
                self._graph.add_dependency(task.id, dep_id)
        try:
            self._graph.topological_sort()
        except CyclicDependencyError:
            for task in fresh:
                self._graph.remove_node(task.id)
            raise

        added = state.metadata.setdefault("added_tasks", [])
        for task in fresh:
            state.add_task(task)
            added.append({
                "id": task.id,
                "name": task.name,
                "description": task.description,
                "agent": task.agent.value if task.agent else None,
                "depends_on": list(task.depends_on),
                "metadata": task.metadata,
            })
        _logger.info(
            "mission %s: graph extended with %d task(s): %s",
            state.mission_id, len(fresh), ", ".join(t.id for t in fresh),
        )
        return [t.id for t in fresh]

    def _next_batch(self, state: MissionState) -> list[str]:
        """The PENDING tasks whose dependencies have all completed.

        Filtered to PENDING deliberately: ``get_ready_nodes`` returns anything
        not completed, FAILED and BLOCKED included, and handing those back
        would spin this loop forever on a task that cannot run. An empty list
        is how the mission ends — either everything finished, or what is left
        is waiting on something that never completed.
        """
        completed = {
            tid for tid, task in state.tasks.items()
            if task.status == TaskStatus.COMPLETED
        }
        return [
            tid for tid in self._scheduler.get_next_batch(completed)
            if tid in state.tasks and state.tasks[tid].status == TaskStatus.PENDING
        ]

    async def _execute_batch(
        self,
        tasks: list[Task],
        state: MissionState,
        batch_idx: int,
        schedule: Any,
    ) -> None:
        pending: list[Task] = [t for t in tasks if t.status == TaskStatus.PENDING]
        if not pending:
            return

        # A batch is a static, precomputed set — the schedule is built once, up
        # front, from the dependency graph. Nothing re-checked whether a task's
        # dependencies actually *succeeded* before running it, so a failed
        # upstream task didn't stop anything: observed live, `architecture`
        # completed on a mission whose `product_definition` had failed, i.e. Q
        # designed a system against a PRD that was never written. Dependencies
        # are verified here, at the one place every batch passes through.
        runnable: list[Task] = []
        for task in pending:
            unmet = [
                dep_id for dep_id in task.depends_on
                if (dep := state.tasks.get(dep_id)) is not None
                and dep.status != TaskStatus.COMPLETED
            ]
            if unmet:
                task.status = TaskStatus.BLOCKED
                task.error = f"Blocked by failed upstream task(s): {', '.join(unmet)}"
                _logger.error("task %s blocked: %s", task.id, task.error)
                await self._event_bus.publish(Event(
                    type=EventType.TASK_BLOCKED,
                    data={"task_id": task.id, "mission_id": state.mission_id, "error": task.error},
                    source="coordinator",
                ))
            else:
                runnable.append(task)

        if not runnable:
            self._persist_state(state)
            return

        if len(runnable) == 1:
            await self._executor.execute_task(runnable[0], state)
        else:
            await self._executor.execute_parallel(runnable, state)

        pending = runnable

        for task in pending:
            if task.status == TaskStatus.COMPLETED:
                state.complete_task(task.id)
                await self._event_bus.publish(
                    Event(type=EventType.EVALUATION_RECORDED, data={
                        "task_id": task.id,
                        "agent": str(task.agent) if task.agent else "unknown",
                        "execution_time": task.execution_time,
                    }, source="coordinator")
                )
            elif task.status == TaskStatus.FAILED:
                # task.error is whatever str(exc) the executor caught (see
                # TaskExecutor.execute_task in executor.py) — logged here in
                # full, at the point it's about to become execution_state.json's
                # "error" field, since that field is the only place a human
                # investigating a dead mission looks first.
                _logger.error(
                    "task %s (agent=%s) failed in batch %d: %s",
                    task.id, task.agent.value if task.agent else "unknown",
                    batch_idx, task.error or "unknown error",
                )
                state.fail_task(task.id, task.error or "unknown error")

        failed_ids = {task.id for task in pending if task.status == TaskStatus.FAILED}
        if failed_ids:
            blocked_ids = self._block_dependents(state, failed_ids)
            for blocked_id in blocked_ids:
                await self._event_bus.publish(Event(
                    type=EventType.TASK_BLOCKED,
                    data={
                        "task_id": blocked_id,
                        "mission_id": state.mission_id,
                        "error": state.tasks[blocked_id].error,
                    },
                    source="coordinator",
                ))

        self._persist_state(state)

    async def _handle_review(self, state: MissionState, task: Task) -> bool:
        """Act on a finished code review. False means the mission stops here.

        The review gate used to live outside the mission: the CLI ran the
        mission to completion, read the verdict, and on NEEDS_FIXES built a
        whole separate sub-mission per round with its own DAG, state file and
        Coordinator — a second orchestrator in the CLI layer, where none of a
        mission's own machinery (the failure decision table, resume, the event
        stream) applied. Now that the graph can grow, a fix round is two more
        tasks in the mission that asked for them, and this loop schedules them
        like anything else.

        An unreadable verdict, or NEEDS_FIXES with no items to act on, fails
        the mission rather than looping: both are formatting problems, and
        spending the fix budget on one leaves the real findings unaddressed.
        """
        verdict, outstanding = review.read_verdict(task, state.mission_id)
        path = review.report_path(task, state.mission_id)
        rounds = int(state.metadata.get("review_rounds", 0))

        if verdict == review.APPROVED:
            if rounds:
                _logger.info(
                    "mission %s: approved after %d fix round(s)", state.mission_id, rounds
                )
                review.record_round(
                    state.mission_id, round=rounds, task_id=task.id,
                    verdict=review.APPROVED, final=True,
                )
            return True

        if verdict == review.UNKNOWN:
            return await self._fail_review(
                state, "review_loop_blocked",
                f"No parseable review verdict in {path}; mission cannot be approved.",
            )
        if not outstanding.strip():
            return await self._fail_review(
                state, "review_loop_blocked",
                "Review returned NEEDS_FIXES without parseable outstanding items.",
            )
        if rounds >= review.max_rounds():
            state.metadata["review_loop_exhausted"] = True
            state.metadata["review_loop_last_outstanding"] = outstanding
            review.record_round(
                state.mission_id, round=rounds, task_id=task.id,
                verdict=review.NEEDS_FIXES, exhausted=True,
                outstanding_preview=outstanding[:1000],
            )
            return await self._fail_review(
                state, "review_loop_blocked",
                f"Still not approved after {review.max_rounds()} fix round(s); "
                "outstanding items are in metadata['review_loop_last_outstanding'].",
            )

        rounds += 1
        state.metadata["review_rounds"] = rounds
        # The same upstream context the first review had, minus the
        # implementation dir and report this round replaces.
        extra_reads = [
            r for r in (task.metadata.get("reads") or [])
            if "implementation" not in str(r) and "review_report" not in str(r)
        ]
        self.extend_graph(state, review.fix_round_tasks(
            mission_id=state.mission_id,
            round_num=rounds,
            outstanding=outstanding,
            source_review_task=task,
            project_dir=str(state.metadata.get("project_dir") or project_dir(state)),
            extra_reads=extra_reads,
        ))
        _logger.info(
            "mission %s: review round %d queued to fix %d outstanding item(s)",
            state.mission_id, rounds, len(outstanding.strip().splitlines()),
        )
        review.record_round(
            state.mission_id, round=rounds, task_id=task.id,
            verdict=review.NEEDS_FIXES, outstanding_preview=outstanding[:1000],
            status="queued",
        )
        self._persist_state(state)
        return True

    async def _fail_review(self, state: MissionState, key: str, reason: str) -> bool:
        state.status = MissionStatus.FAILED
        state.metadata[key] = reason
        self._persist_state(state)
        _logger.error("mission %s: %s", state.mission_id, reason)
        await self._event_bus.publish(Event(
            type=EventType.MISSION_FAILED,
            data={"mission_id": state.mission_id, "error": reason},
            source="coordinator",
        ))
        return False

    async def _handle_batch_failures(
        self, state: MissionState, batch_tasks: list[Task], batch_idx: int,
    ) -> bool:
        """Decide what a batch's failures mean. True to run the batch again.

        This is the decision point that replaced "any task failed, therefore
        the mission failed". Every failure becomes a persisted FailureRecord
        and the table in orchestration/failures.py picks the action; a terminal
        action sets the mission status and publishes MISSION_FAILED, exactly as
        the old inline block did, so a genuinely broken mission still stops in
        the same place with the same event.

        Attempt counts come from the persisted record list rather than from
        task state, which is what makes them survive a resume: resume leaves a
        FAILED task PENDING so it is retried (see
        cli.commands._rehydrate_from_execution_state), and without a durable
        count a mission could be resumed into retrying forever.
        """
        failed = [t for t in batch_tasks if t.status == TaskStatus.FAILED]
        if not failed:
            return False

        history: list[dict] = state.metadata.setdefault("failures", [])
        records = [
            FailureRecord.from_task(
                task,
                attempt=1 + sum(1 for r in history if r.get("task_id") == task.id),
            )
            for task in failed
        ]
        action = decide_batch(records)
        history.extend(r.to_dict() for r in records)

        for record in records:
            _logger.warning(
                "batch %d: task %s failed (attempt %d, transient=%s) -> %s: %s",
                batch_idx, record.task_id, record.attempt, record.transient,
                record.decision, record.error[:300],
            )
            await self._event_bus.publish(Event(
                type=EventType.FAILURE_DECIDED,
                data={"mission_id": state.mission_id, **record.to_dict()},
                source="coordinator",
            ))

        if action == RETRY:
            self._reset_for_retry(state, {r.task_id for r in records})
            self._persist_state(state)
            return True

        state.status = (
            MissionStatus.ESCALATED if action == ESCALATE else MissionStatus.FAILED
        )
        summary = "; ".join(
            f"{r.task_id}: {r.error[:200]}" for r in records
        )
        if action == ESCALATE:
            # Its own key, not bond_gate_blocked: that one means "BOND would
            # not approve the plan", and resolving it resets the BOND task.
            # Cleared by orchestration.escalation.resolve_mission_escalation
            # so a resolved mission does not resume carrying a stale reason.
            state.metadata["failure_block"] = (
                f"Task failure needs a human before this can resume: {summary}"
            )
        self._persist_state(state)
        await self._event_bus.publish(Event(
            type=EventType.MISSION_FAILED,
            data={
                "mission_id": state.mission_id,
                "error": f"Task failure ({action}) blocked downstream tasks — {summary}",
            },
            source="coordinator",
        ))
        return False

    def _reset_for_retry(self, state: MissionState, failed_ids: set[str]) -> None:
        """Put a batch back the way it was before the failed attempt.

        The failed tasks go back to PENDING, and so does everything
        ``_block_dependents`` marked BLOCKED on their account — a dependent
        left BLOCKED would stay blocked through a successful retry and fail the
        mission at ``_finalize_mission`` instead, which treats BLOCKED as
        failure.
        """
        for task in state.tasks.values():
            if task.id in failed_ids or task.status == TaskStatus.BLOCKED:
                task.status = TaskStatus.PENDING
                task.error = None
                task.completed_at = None

    def _block_dependents(self, state: MissionState, failed_ids: set[str]) -> list[str]:
        """Mark every transitive downstream task blocked after a failed stage."""
        blocked = set(failed_ids)
        newly_blocked: list[str] = []
        changed = True
        while changed:
            changed = False
            for task in state.tasks.values():
                if task.status != TaskStatus.PENDING:
                    continue
                if any(dep in blocked for dep in task.depends_on):
                    reason = "Blocked by failed upstream task(s): " + ", ".join(sorted(set(task.depends_on) & blocked))
                    state.block_task(task.id, reason)
                    blocked.add(task.id)
                    newly_blocked.append(task.id)
                    changed = True
        return newly_blocked

    async def _finalize_mission(self, state: MissionState) -> None:
        all_completed = all(
            t.status == TaskStatus.COMPLETED for t in state.tasks.values()
        )
        # BLOCKED counts as failure: it only happens when an upstream task
        # failed, and a mission that skipped work is not a completed mission.
        any_failed = any(
            t.status in (TaskStatus.FAILED, TaskStatus.BLOCKED)
            for t in state.tasks.values()
        )
        any_blocked = any(
            t.status == TaskStatus.BLOCKED for t in state.tasks.values()
        )

        if any_failed or any_blocked:
            state.status = MissionStatus.FAILED
            await self._event_bus.publish(
                Event(type=EventType.MISSION_FAILED, data={
                    "mission_id": state.mission_id,
                    "error": "One or more tasks failed or were blocked by an upstream failure",
                }, source="coordinator")
            )
        else:
            # all_completed, or an empty/no-op DAG — both are a completed mission.
            state.status = MissionStatus.COMPLETED
            await self._event_bus.publish(
                Event(type=EventType.MISSION_COMPLETED, data={"mission_id": state.mission_id}, source="coordinator")
            )

        # Close the learning loop: distil this mission's experience into agent
        # playbooks, mint/refresh skills, and consolidate. Best-effort — never
        # allowed to affect the mission's outcome.
        self._learn_from_mission(state)

        self._persist_state(state)

    def _learn_from_mission(self, state: MissionState) -> None:
        """Run reflection + skill synthesis + consolidation after a mission."""
        try:
            insights = self._reflection.reflect_on_mission(
                state,
                strategic_memory=self._memory.strategic,
            )
            skills = self._skills.synthesize_from_mission(state)
            self._curator.consolidate_all(decay=False)

            # Feed this mission's distilled lessons into the retrieval store
            # (core/retrieval/) so future missions' query_memory calls can hit
            # them, per the wiring note in core/retrieval/ingest.py. Best-effort
            # like everything else in this method — retrieval indexing must
            # never affect a mission's outcome.
            try:
                from cressida.core.retrieval.ingest import ingest_learning_insights

                ingest_learning_insights(insights)
            except Exception as e:
                print(f"[coordinator] retrieval ingestion skipped: {e}")
            print(
                f"[learning] mission {state.mission_id}: "
                f"{len(insights)} lesson(s), {len(skills)} skill(s) touched."
            )
        except Exception as e:  # learning must never break a mission
            print(f"[coordinator] learning skipped: {e}")

    def _persist_state(self, state: MissionState) -> None:
        """Write execution_state.json so MCP status tools can read it."""
        # Canonical mission dir — see core/paths.py. The previous
        # `Path(__file__).parent.parent.parent` climbed one level above the repo
        # root and wrote missions outside it, splitting them from agent output.
        path = mission_dir(state.mission_id) / "execution_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tasks_data = {}
        for tid, task in state.tasks.items():
            tasks_data[tid] = {
                "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                "agent": task.agent.value if task.agent else None,
                "name": task.name,
                "error": task.error,
            }
        payload = {
            "mission_id": state.mission_id,
            "status": state.status.value if hasattr(state.status, "value") else str(state.status),
            "tasks": tasks_data,
            "updated_at": datetime.now().isoformat(),
        }
        # Surface the BOND block reason so resolve_escalation and a human
        # reading execution_state.json can see *why* it's ESCALATED, not just
        # that it is. See orchestration/escalation.py, which clears this key
        # once the block is resolved.
        if "bond_gate_blocked" in state.metadata:
            payload["bond_gate_blocked"] = state.metadata["bond_gate_blocked"]
        # Carry the pinned DAG-shape verdict through every write. Without this
        # the first _persist_state after startup would drop the key that
        # cli.commands._load_persisted_trivial reads, and a later resume would
        # re-ask M and risk rebuilding a different-shaped DAG.
        if "trivial" in state.metadata:
            payload["trivial"] = bool(state.metadata["trivial"])
        # The failure history is what the decision table counts attempts from,
        # so it has to be durable: resume puts a FAILED task back to PENDING
        # (cli.commands._rehydrate_from_execution_state), and without the count
        # a mission could be resumed into retrying the same task forever. It
        # doubles as the record of what was decided and why.
        if state.metadata.get("failures"):
            payload["failures"] = state.metadata["failures"]
        if "failure_block" in state.metadata:
            payload["failure_block"] = state.metadata["failure_block"]
        # Tasks added while the mission ran (see extend_graph). A resume
        # rebuilds the DAG from the brief, which cannot know about these, so
        # without this the overlay would drop them and their statuses would be
        # applied to nothing.
        if state.metadata.get("added_tasks"):
            payload["added_tasks"] = state.metadata["added_tasks"]
        # How many fix rounds have been spent. Durable for the same reason the
        # failure attempt count is: the round cap is counted in metadata, and a
        # resume that read zero would grant a mission a fresh set of rounds
        # every time it was resumed — an unbounded loop assembled out of
        # individually bounded runs. Observed empty in execution_state.json on
        # the first live fix round, which is what prompted this.
        if state.metadata.get("review_rounds"):
            payload["review_rounds"] = state.metadata["review_rounds"]
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
