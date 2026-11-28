from __future__ import annotations

import asyncio

"""Shared base class for all provider-specific LLM agents.

Provider agents (OpenAI, Gemini, Groq, Ollama) inherit from ProviderAgentBase
instead of implementing Agent directly. This keeps spec loading, output writing,
and context assembly in one place without touching the existing core/llm_agent.py
(Anthropic agent).

All provider agents implement:
  execute(state, task) -> Any    (provider-specific agentic loop)
  get_capabilities() -> list[str]  (shared, from TASK_TYPE_ROUTE)
"""

import json
import subprocess
from abc import abstractmethod
from functools import lru_cache
from pathlib import Path
from typing import Any

from cressida.core.events import EventBus, EventType, publish_safe
from cressida.core.interfaces import Agent
from cressida.core import AgentRole, MissionState, Task
from cressida.core.paths import mission_dir, project_dir, resolve_mission_artifact_path, resolve_under_home
from cressida.orchestration.context_builder import ContextBuilder
from cressida.orchestration.verdicts import extract_json_object, required_keys


_MAX_TOOL_ROUNDS = 40


def structured_retry_note(task: Task, text: str) -> str | None:
    """A correction to append to the prompt, or None if no retry is needed.

    Only for providers that can request a response schema (claude's
    ``--json-schema``, codex's ``--output-schema``): even with the schema
    attached, a response can still come back as prose, so the one cheap thing
    worth doing before handing it to the gate is asking again with the problem
    named.

    Deliberately checks only "is there a JSON object, and does it carry the
    schema's required keys" rather than validating the whole schema. The
    authoritative validation is pydantic, at the gate (see
    ``orchestration/verdicts.parse_verdict``), which is where failing closed
    belongs; this is just the signal for whether a second attempt is worth a
    provider round-trip. It also means a provider needs no idea which model a
    schema belongs to.
    """
    schema = task.metadata.get("output_schema")
    if not schema:
        return None
    payload = extract_json_object(text)
    if payload is None:
        missing = required_keys(schema)
    else:
        missing = [k for k in required_keys(schema) if k not in payload]
    if not missing:
        return None
    return (
        "\n\n---\n\nYOUR PREVIOUS RESPONSE WAS REJECTED. It must be a single JSON "
        "object and nothing else"
        + (
            f", and it was missing the required key(s): {', '.join(missing)}"
            if payload is not None
            else ", and no JSON object could be found in it"
        )
        + f". Required schema:\n{json.dumps(schema, indent=2)}\n\n"
        "Reply with the corrected JSON object only — no prose, no markdown fence."
    )


# One in-flight invocation per CLI, process-wide.
#
# OpenCode (and Kilo, its fork) keep session state in a SQLite database under
# the user's data dir, shared by every invocation of that CLI. Cressida runs a
# DAG batch in parallel — methodology_research and product_definition fire
# together — so two `opencode run` processes hit that database at once and one
# dies with "Error: Unexpected error / database is locked", failing a task for
# reasons that have nothing to do with its prompt.
#
# ponytail: a coarse per-CLI lock, so a batch of N tasks on one CLI runs
# serially instead of failing. Parallelism across *different* providers (and
# every API-based provider) is unaffected. If per-session isolation ever lands
# in these CLIs, drop the lock.
_CLI_LOCKS: dict[str, "asyncio.Lock"] = {}


def cli_lock(cli_name: str) -> "asyncio.Lock":
    """The process-wide lock serializing invocations of one CLI."""
    lock = _CLI_LOCKS.get(cli_name)
    if lock is None:
        lock = asyncio.Lock()
        _CLI_LOCKS[cli_name] = lock
    return lock


@lru_cache(maxsize=None)
def cli_supports_flag(cli: str, flag: str, help_args: tuple[str, ...] = ("--help",)) -> bool:
    """Whether ``cli`` still accepts ``flag``, by reading its own help once.

    The schema flags (``claude --json-schema``, ``codex exec
    --output-schema``) are a hard dependency on another project's CLI surface,
    and an unknown flag is fatal rather than ignored: ``claude`` exits 1 with
    "error: unknown option" and an empty stdout, ``codex`` exits 2. On
    claude_cli there is no escape hatch either — empty stdout makes the stream
    parser raise ``_StreamParseFailure``, and that fallback re-invokes with
    the same flag. So a rename or removal upstream would fail BOND and REVIEW
    before either read its prompt, i.e. end every mission FAILED.

    Not hypothetical here: ``opencode run`` dropped ``--dir`` one version bump
    ago and silently broke every opencode task the same way. These CLIs
    auto-update.

    Unsupported (or unreadable) means the caller drops the flag and the gate
    falls back to parsing the artifact, which is the channel kilo and opencode
    have always used — degraded, not broken. Anything unexpected therefore
    answers False: a probe that cannot tell must not be the reason a mission
    dies. Cached for the life of the process; a mission is one process.
    """
    try:
        proc = subprocess.run(
            [cli, *help_args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[providers] could not ask {cli} whether it supports {flag} ({e}); "
              f"assuming it does not")
        return False
    return flag in (proc.stdout or "") or flag in (proc.stderr or "")


def declared_write_targets(mission_id: str, task: Task) -> set[Path]:
    """The files ``_write_output`` will write for ``task``.

    Shared with the executor's file-write verification: that check asks
    whether an agent produced anything, and must not count the summary this
    class persists on the agent's behalf — otherwise it validates its own
    side effect and can never fail.
    """
    targets: set[Path] = set()
    writes: list[str] = task.metadata.get("writes", []) or []
    if not writes:
        targets.add(mission_dir(mission_id) / "outputs" / f"{task.id}.md")
        return targets
    for write_path in writes:
        resolved = write_path.replace("<mission_id>", mission_id)
        p = resolve_mission_artifact_path(resolved, mission_id)
        targets.add(p if p.suffix else (p / f"{task.id}.md"))
    return targets


class ProviderAgentBase(Agent):
    """Abstract base that handles spec loading, context building, and output writing.

    Concrete provider agents only need to implement `execute()`.
    """

    def __init__(
        self,
        role: AgentRole,
        agents_dir: str | Path = "agents",
        cressida_root: str | Path = ".",
        max_tokens: int = 8192,
    ) -> None:
        self.role = role
        # Relative spec dirs are anchored to cressida_home(), not the CWD.
        self._agents_dir = resolve_under_home(agents_dir)
        self._context_builder = ContextBuilder(cressida_root)
        self._max_tokens = max_tokens
        self._spec: str | None = None

    # ── Shared helpers ────────────────────────────────────────────────────────

    def _schema_for_cli(
        self, task: Task, flag: str, help_args: tuple[str, ...] = ("--help",),
    ) -> dict | None:
        """This task's output schema, or None when the CLI can't request one.

        One gate for both schema-capable providers, so a flag that disappears
        upstream costs a mission its structured verdict instead of its life —
        see ``cli_supports_flag``. Returning None also suppresses the retry in
        ``structured_retry_note``'s callers: a schema that was never sent is no
        reason to pay a second round-trip.
        """
        schema = task.metadata.get("output_schema")
        if not schema:
            return None
        cli = getattr(self, "_cli", "")
        if cli_supports_flag(cli, flag, help_args):
            return schema
        print(f"[providers] {cli} does not support {flag}; task {task.id} will be "
              f"read from its artifact instead of a schema-validated response")
        return None

    def _load_spec(self) -> str:
        if self._spec is None:
            spec_path = self._agents_dir / f"{self.role.value.lower()}.md"
            if spec_path.exists():
                self._spec = spec_path.read_text(encoding="utf-8")
            else:
                self._spec = (
                    f"You are the {self.role.value} agent in the CRESSIDA "
                    "multi-agent software engineering framework. "
                    "Execute the task assigned to you according to your role's responsibilities."
                )
        return self._spec

    def _build_user_prompt(self, state: MissionState, task: Task) -> str:
        return self._context_builder.build_prompt(
            task_id=task.id,
            agent_role=task.agent or self.role,
            mission_id=state.mission_id,
            brief=state.brief,
            reads=task.metadata.get("reads", []),
            task_description=task.description,
            writes=task.metadata.get("writes", []),
            objectives=state.objectives if state.objectives else None,
            target_dir=project_dir(state),
            skills=task.metadata.get("skills"),
        )

    def _write_output(self, mission_id: str, task: Task, content: str) -> None:
        writes: list[str] = task.metadata.get("writes", [])
        if not writes:
            out_dir = mission_dir(mission_id) / "outputs"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{task.id}.md").write_text(content, encoding="utf-8")
            return

        # CLI-backed providers (claude_cli, opencode, codex, kilocode) have
        # real Write/Edit tools and are instructed to author these files
        # themselves during the task -- `content` here is just their closing
        # chat message. Unconditionally overwriting `writes` targets with
        # that message was clobbering real documents the agent had already
        # written moments earlier (see missions/mission_20260810_224212:
        # intelligence/PRD.md ended up as a 6-line "verified the artifacts"
        # note while the real 60-line PRD sat one level up, at the mission
        # root -- exactly the path a downstream task's `reads` never looks).
        # `_reconcile_file_write` only falls back to writing `content` when
        # there's no evidence a tool already produced the real file; for
        # providers that only return text (no file-write tools at all), that
        # fallback is what has always persisted their output, unchanged.
        cutoff = (task.started_at.timestamp() - 2.0) if task.started_at else None

        for write_path in writes:
            resolved = write_path.replace("<mission_id>", mission_id)
            # Anchored to cressida_home(), not the CWD. Resolving against the CWD
            # meant a mission launched from outside the package wrote its
            # artifacts into a second mission tree that no downstream `reads`
            # could find. Absolute paths still pass through, which is how a
            # mission writes into an external target project.
            p = resolve_mission_artifact_path(resolved, mission_id)
            target = p if p.suffix else (p / f"{task.id}.md")
            self._reconcile_file_write(mission_id, target, content, cutoff)

    def _reconcile_file_write(
        self, mission_id: str, target: Path, content: str, cutoff: float | None,
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)

        if cutoff is None:
            target.write_text(content, encoding="utf-8")
            return

        if target.exists() and target.stat().st_mtime >= cutoff:
            # The agent's own tools already wrote real content here during
            # this task run -- don't clobber it with the closing chat text.
            return

        # Same basename, different (wrong) location, written during this
        # task run: relocate it rather than losing it under a stub.
        for candidate in mission_dir(mission_id).rglob(target.name):
            if candidate == target:
                continue
            try:
                if candidate.stat().st_mtime >= cutoff:
                    target.write_text(candidate.read_text(encoding="utf-8"), encoding="utf-8")
                    return
            except OSError:
                continue

        # Nothing found -- the agent narrated instead of using a tool (or
        # this provider has no file-write tools at all). Persist the text.
        target.write_text(content, encoding="utf-8")

    async def get_capabilities(self) -> list[str]:
        from cressida.orchestration.router import TASK_TYPE_ROUTE
        return [k for k, v in TASK_TYPE_ROUTE.items() if v == self.role]

    # ── Intra-task observability (optional, purely additive) ───────────────────

    async def _emit_tool_started(
        self, event_bus: EventBus | None, mission_id: str, task_id: str, tool_name: str, tool_input: Any = None,
    ) -> None:
        """Publish TOOL_USE_STARTED. Never raises — see publish_safe's docstring.

        ``tool_input`` is truncated/stringified defensively since it can be
        arbitrary provider-specific structure (a CLI's parsed JSON tool-call
        args, an SDK's typed object, ...) and this must never fail to publish
        just because some input didn't serialize cleanly.
        """
        await publish_safe(
            event_bus, EventType.TOOL_USE_STARTED,
            {
                "mission_id": mission_id, "task_id": task_id, "agent": self.role.value,
                "tool_name": tool_name, "tool_input": _safe_preview(tool_input),
            },
            source=self.role,
        )

    async def _emit_tool_completed(
        self, event_bus: EventBus | None, mission_id: str, task_id: str, tool_name: str,
        result: Any = None, is_error: bool = False,
    ) -> None:
        """Publish TOOL_USE_COMPLETED. Never raises — see publish_safe's docstring."""
        await publish_safe(
            event_bus, EventType.TOOL_USE_COMPLETED,
            {
                "mission_id": mission_id, "task_id": task_id, "agent": self.role.value,
                "tool_name": tool_name, "result_preview": _safe_preview(result), "is_error": is_error,
            },
            source=self.role,
        )

    # ── Abstract ──────────────────────────────────────────────────────────────

    @abstractmethod
    async def execute(self, state: MissionState, task: Task, event_bus: EventBus | None = None) -> Any:
        ...


def _safe_preview(value: Any, limit: int = 300) -> str:
    """Best-effort short string preview of a tool input/output for the live
    log — this is for a human glancing at `cressida watch`, not a faithful
    serialization, so any value that can't be stringified cleanly just
    becomes "<unprintable>" rather than raising."""
    try:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
    except Exception:
        try:
            text = repr(value)
        except Exception:
            return "<unprintable>"
    return text[:limit]
