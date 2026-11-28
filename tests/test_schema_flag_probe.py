"""The schema flags are a dependency on someone else's CLI surface.

``claude --json-schema`` and ``codex exec --output-schema`` are what makes the
structured verdict channel work (see test_structured_verdicts.py). Neither CLI
ignores a flag it does not know: claude exits 1 with "error: unknown option"
and an EMPTY stdout, which also defeats claude_cli's stream-parse fallback
because that re-invokes with the same flag; codex exits 2. So an upstream
rename would fail BOND and REVIEW before either read its prompt, ending every
mission FAILED.

That already happened once in this codebase: ``opencode run`` dropped ``--dir``
one version bump ago and every opencode task died on the usage message. Hence
the flag is probed rather than assumed, and anything the probe cannot
establish counts as unsupported — a degraded verdict channel beats a dead
mission.
"""
from __future__ import annotations

import sys

from cressida.core.providers.base import ProviderAgentBase, cli_supports_flag
from cressida.core.types import AgentRole, Task
from cressida.orchestration.verdicts import BOND_DECISION_SCHEMA


def _probe(help_output: str, flag: str = "--json-schema") -> bool:
    """Probe a throwaway CLI (this interpreter) whose help prints ``help_output``."""
    cli_supports_flag.cache_clear()
    return cli_supports_flag(sys.executable, flag, ("-c", f"print({help_output!r})"))


def test_a_flag_the_cli_advertises_is_supported():
    assert _probe("usage: claude -p --model <m> --json-schema <s> --verbose") is True


def test_a_flag_the_cli_no_longer_advertises_is_not():
    assert _probe("usage: claude -p --model <m> --verbose") is False


def test_a_cli_that_cannot_be_run_at_all_is_unsupported():
    cli_supports_flag.cache_clear()
    assert cli_supports_flag("no_such_cli_anywhere_12345", "--json-schema") is False


def test_a_cli_that_prints_its_usage_to_stderr_is_still_read():
    # opencode printed its usage to stderr when it rejected --dir.
    cli_supports_flag.cache_clear()
    assert cli_supports_flag(
        sys.executable, "--output-schema",
        ("-c", "import sys; print('usage: --output-schema <file>', file=sys.stderr)"),
    ) is True


def test_the_help_is_read_once_per_cli_and_flag(tmp_path):
    # The probe shells out. A mission must not pay for that per task.
    marker = tmp_path / "calls"
    script = f"open({str(marker)!r}, 'a').write('x'); print('--json-schema')"
    cli_supports_flag.cache_clear()
    for _ in range(3):
        assert cli_supports_flag(sys.executable, "--json-schema", ("-c", script)) is True
    assert marker.read_text() == "x"


class _FakeCLIAgent(ProviderAgentBase):
    """Just enough of a CLI provider to exercise the shared decision point."""

    def __init__(self, cli: str) -> None:
        self.role = AgentRole.BOND
        self._cli = cli

    async def execute(self, state, task, event_bus=None):  # pragma: no cover
        raise NotImplementedError


def _gating_task() -> Task:
    task = Task(id="bond_approve_plan", name="BOND", description="d", agent=AgentRole.BOND)
    task.metadata["output_schema"] = BOND_DECISION_SCHEMA
    return task


def test_the_schema_is_passed_through_when_the_flag_is_there(monkeypatch):
    monkeypatch.setattr("cressida.core.providers.base.cli_supports_flag", lambda *a: True)
    agent = _FakeCLIAgent("claude")
    assert agent._schema_for_cli(_gating_task(), "--json-schema") is BOND_DECISION_SCHEMA


def test_the_schema_is_dropped_when_the_cli_lost_the_flag(monkeypatch):
    monkeypatch.setattr("cressida.core.providers.base.cli_supports_flag", lambda *a: False)
    agent = _FakeCLIAgent("claude")
    # None, not a raise: the gate reads the artifact instead, which is the
    # channel kilo and opencode have always used.
    assert agent._schema_for_cli(_gating_task(), "--json-schema") is None


def test_a_non_gating_task_never_probes_the_cli(monkeypatch):
    def boom(*a):
        raise AssertionError("probed the CLI for a task that carries no schema")

    monkeypatch.setattr("cressida.core.providers.base.cli_supports_flag", boom)
    plain = Task(id="research", name="R", description="d", agent=AgentRole.INTELLIGENCE)
    assert _FakeCLIAgent("claude")._schema_for_cli(plain, "--json-schema") is None


def test_a_dropped_schema_keeps_the_flag_out_of_the_command():
    from cressida.core.providers.claude_cli_agent import ClaudeCLIAgent

    agent = ClaudeCLIAgent(role=AgentRole.BOND)
    cmd = agent._build_cmd(
        "spec.md", __import__("pathlib").Path("."), __import__("pathlib").Path("."),
        "sonnet", None, "stream-json", None,
    )
    assert "--json-schema" not in cmd
