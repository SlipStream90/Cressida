"""The code-review gate: reading REVIEW's verdict, and the fix round it asks for.

This used to live outside the mission. ``cli.commands._run_review_loop`` ran
*after* ``run_mission`` returned and, on NEEDS_FIXES, built a whole separate
sub-mission (``<root>_fix1``, ``_fix2``, …) with its own two-task DAG, its own
execution_state.json and its own Coordinator — a second, parallel orchestrator
living in the CLI layer. Everything a mission has (the failure decision table,
the BOND gate, resume, the event stream) had to be re-derived per round or
simply did not apply, each round's artifacts landed in a different mission
directory than the work they reviewed, and nothing outside the CLI could run a
mission to approval.

Now that the graph can grow while it runs (``Coordinator.extend_graph``), a fix
round is just two more tasks in the mission that asked for it: BRANCH fixes the
findings, REVIEW looks again. The loop is the coordinator's own scheduling
loop, so rounds are ordinary tasks — persisted, resumable and visible like any
other.

The verdict has two channels, and both have to work: only claude_cli and codex
can request a response schema, so for kilo and opencode the markdown report is
the only thing to read. See orchestration/verdicts.py.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from cressida.core import AgentRole, MissionState, Priority, Task
from cressida.core.paths import mission_dir, resolve_mission_artifact_path

from .verdicts import (
    REVIEW_VERDICT_SCHEMA,
    ReviewVerdict,
    extract_json_object,
    parse_verdict,
)

APPROVED = "APPROVED"
NEEDS_FIXES = "NEEDS_FIXES"
UNKNOWN = "UNKNOWN"


def enabled() -> bool:
    """``CRESSIDA_REVIEW_LOOP=0`` runs the review but acts on nothing."""
    return os.environ.get("CRESSIDA_REVIEW_LOOP", "1") != "0"


def max_rounds() -> int:
    """A mission still unapproved after this many targeted fix passes needs a
    human look, not more rounds spending the same usage budget."""
    return int(os.environ.get("CRESSIDA_MAX_REVIEW_ROUNDS", "3"))


def review_task_description() -> str:
    """The REVIEW prompt, shared by a mission's first review and every fix
    round — the contract has to be identical everywhere so ``parse_report``
    can read any of them.

    The plain-English "provide a review report" instruction that used to be
    here left REVIEW free to write whatever prose it wanted (observed:
    "Score: 7.5/10, Recommendation: Conditional" with a "Required before
    approval" list in one report, different wording in another) — fine for a
    human to read, useless for code to gate on reliably. This adds a
    structured verdict line on top, the same way BOND's gate needed an
    explicit ``Decision: <verdict>`` contract rather than relying on free
    text.
    """
    return (
        "Review the implemented code for quality, correctness, and adherence to the build "
        "spec. architecture/BUILD_SPEC.md is the specification BRANCH implemented from and is "
        "what compliance is judged against; ARCHITECTURE.md carries the reasoning behind it. "
        "Run tests if available. Provide a review report at the path listed under WRITES.\n\n"
        "End the report with a machine-parseable verdict line, formatted EXACTLY like one of "
        "these (on its own line, no surrounding markdown emphasis):\n\n"
        "RECOMMENDATION: APPROVED\n"
        "RECOMMENDATION: NEEDS_FIXES\n\n"
        "If NEEDS_FIXES, follow it with a `## Outstanding Items` section listing every concrete, "
        "actionable fix required (compile errors, missing files, failing tests, security issues, "
        "etc.) as a plain list — one item per line, specific enough that another engineer could "
        "act on it without re-reading the whole review. Reserve NEEDS_FIXES for things that should "
        "actually block approval; purely optional/nice-to-have suggestions don't count and "
        "shouldn't force APPROVED into NEEDS_FIXES."
    )


# ── Reading the verdict ──────────────────────────────────────────────────────


def report_path(task: Task, mission_id: str) -> Path:
    """Where this review task's report lives, from its own declared write.

    Taken from metadata rather than hardcoded because each fix round writes its
    own file: a round that overwrote the previous report would destroy the
    record of what it was asked to fix.
    """
    writes = task.metadata.get("writes") or []
    if writes:
        resolved = resolve_mission_artifact_path(
            str(writes[0]).replace("<mission_id>", mission_id), mission_id
        )
        if resolved.suffix:
            return resolved
    return mission_dir(mission_id) / "review_report.md"


def structured_verdict(task: Task) -> tuple[str, str] | None:
    """REVIEW's verdict as returned by a schema-capable provider, or None.

    Same two-channel arrangement as the BOND gate (see
    ``Coordinator._structured_bond_decision``): the schema-validated response
    is authoritative where it exists, and ``parse_report`` stays the fallback
    for providers that cannot request a schema.
    """
    if not isinstance(task.output, str):
        return None
    verdict, error = parse_verdict(task.output, ReviewVerdict)
    if verdict is None:
        if extract_json_object(task.output) is not None:
            print(
                f"[review] {task.id} returned a JSON object that failed validation "
                f"({error}); falling back to the report"
            )
        return None
    return verdict.verdict, verdict.outstanding_text()


def parse_report(path: Path) -> tuple[str, str]:
    """Parse a review report written under the ``review_task_description``
    contract into ``(verdict, outstanding_items_text)``.

    ``verdict`` is one of ``"APPROVED"``, ``"NEEDS_FIXES"`` or ``"UNKNOWN"``.
    UNKNOWN (missing file, or no parseable verdict at all) deliberately does
    NOT trigger a fix round — looping on a report the parser can't read would
    burn the fix budget on a formatting problem instead of a real one; that
    case is left for a human, same as BOND failing closed on an unparseable
    decision file.
    """
    if not path.exists():
        return UNKNOWN, ""
    text = path.read_text(encoding="utf-8")

    # The label, then the verdict word, with only colons, markdown emphasis and
    # whitespace (newlines included) allowed in between. Observed live on kilo:
    # a well-formed report whose verdict sat under a "## Recommendation"
    # heading on the next line, plus a "**Verdict:** NEEDS_FIXES" summary at
    # the top. The old ^RECOMMENDATION:<verdict> single-line form matched
    # neither, so a correct NEEDS_FIXES read as UNKNOWN — and UNKNOWN is
    # terminal.
    #
    # A match saying NEEDS_FIXES beats an APPROVED elsewhere in the same
    # report. Two labels disagreeing means a malformed report either way, and
    # the cost of guessing wrong this way is one extra (budgeted) fix round
    # instead of a blocking defect approved on a parser's say-so.
    found = {
        NEEDS_FIXES if "NEED" in w.upper() else APPROVED
        for w in re.findall(
            r"(?:^|\n)[#>*\s]*(?:RECOMMENDATION|VERDICT)\b[:*\s]*(APPROVED|NEEDS[_ -]?FIXES)\b",
            text, re.IGNORECASE,
        )
    }
    if found:
        verdict = NEEDS_FIXES if NEEDS_FIXES in found else APPROVED
    else:
        # Fallback for reports written before this contract existed, or by a
        # REVIEW run that ignored it — free-text "Recommendation: <word>"
        # phrasing observed in the wild (e.g. "**Recommendation: Conditional**").
        # "_" belongs in the word class: without it this tier read
        # "NEEDS_FIXES" as the bare word "NEEDS", which then matched none of
        # the keywords below.
        m2 = re.search(r"recommendation\s*:?\**\s*([A-Za-z][A-Za-z _\-]{0,30})", text, re.IGNORECASE)
        if not m2:
            return UNKNOWN, ""
        word = m2.group(1).strip().lower()
        if "approve" in word and "not" not in word:
            verdict = APPROVED
        elif any(k in word for k in ("need", "condition", "reject", "block", "fail")):
            verdict = NEEDS_FIXES
        else:
            return UNKNOWN, ""

    outstanding = ""
    if verdict == NEEDS_FIXES:
        m3 = re.search(r"##\s*Outstanding Items\s*\n(.*?)(?:\n##\s|\Z)", text, re.IGNORECASE | re.DOTALL)
        if m3:
            outstanding = m3.group(1).strip()
        else:
            # Same fallback tier as above: older/off-contract reports used
            # headings like "Required before approval" / "Missing Items".
            chunks = []
            for heading in (r"required before approval", r"missing items"):
                m4 = re.search(rf"{heading}[^\n]*\n(.*?)(?:\n##\s|\n---|\Z)", text, re.IGNORECASE | re.DOTALL)
                if m4:
                    chunks.append(m4.group(1).strip())
            outstanding = "\n\n".join(chunks).strip()
    return verdict, outstanding


def persist_report(path: Path, verdict: str, outstanding: str) -> None:
    """Write a structured verdict out as a report the parser can read.

    Same gap as ``Coordinator._persist_structured_decision``, and it bites
    harder here. Requesting a schema can turn REVIEW's whole closing message
    into the JSON object, so the report it was told to write never gets written
    and ``_write_output`` persists the JSON there instead (observed live on
    codex with a sandboxed target directory). ``parse_report`` then reads
    UNKNOWN from it, and UNKNOWN is terminal: the mission is failed for "no
    parseable verdict" rather than running the fix round the verdict asked for.
    Since ``task.output`` is not persisted, that is exactly what a resumed
    mission sees. The fix tasks also point BRANCH at this file, so a human
    opening it should find the review, not a JSON blob.

    Only fills a gap: a report that already parses is REVIEW's own record and
    is left alone. Never raises — losing the copy must not fail the mission.
    """
    if parse_report(path)[0] != UNKNOWN:
        return
    body = f"# Code review\n\nRECOMMENDATION: {verdict}\n"
    if outstanding.strip():
        body += f"\n## Outstanding Items\n\n{outstanding.strip()}\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    except OSError as e:
        print(f"[review] could not persist the structured verdict to {path}: {e}")


def read_verdict(task: Task, mission_id: str) -> tuple[str, str]:
    """``(verdict, outstanding)`` for a completed review task, from whichever
    channel answered, with the report left on disk either way."""
    path = report_path(task, mission_id)
    structured = structured_verdict(task)
    if structured is not None:
        verdict, outstanding = structured
        persist_report(path, verdict, outstanding)
        return verdict, outstanding
    return parse_report(path)


# ── The fix round ────────────────────────────────────────────────────────────


def fix_round_tasks(
    mission_id: str,
    round_num: int,
    outstanding: str,
    source_review_task: Task,
    project_dir: str,
    extra_reads: list[str] | None = None,
) -> list[Task]:
    """BRANCH fixes the findings, REVIEW looks again — two tasks for the live
    graph, chained onto the review that asked for them.

    Deliberately not a fresh research/architecture/BOND pass: this is a
    targeted fix against an already-approved architecture. The task ids carry
    the round number so each round keeps its own report and its own place in
    the graph.
    """
    source_report = report_path(source_review_task, mission_id)
    fix_id = f"implementation_fix_{round_num}"
    review_id = f"review_{round_num}"
    reads = list(extra_reads or [])
    report_rel = f"missions/{mission_id}/review_report_round{round_num}.md"

    return [
        Task(
            id=fix_id,
            name=f"Fix review findings (round {round_num})",
            description=(
                f"A code review found issues that must be fixed in the project at "
                f"{project_dir}. The full report is at {source_report}. Fix every "
                "outstanding item below — this is a targeted fix pass, not a rewrite; "
                "do not touch code the review did not flag.\n\n"
                f"## Outstanding items\n\n{outstanding}"
            ),
            agent=AgentRole.BRANCH,
            priority=Priority.HIGH,
            depends_on=[source_review_task.id],
            metadata={
                "reads": reads + [str(source_report)],
                "writes": [f"missions/{mission_id}/implementation/"],
                "project_dir": project_dir,
            },
        ),
        Task(
            id=review_id,
            name=f"Code review (round {round_num})",
            description=review_task_description(),
            agent=AgentRole.REVIEW,
            priority=Priority.HIGH,
            depends_on=[fix_id],
            metadata={
                "reads": reads + [f"missions/{mission_id}/implementation/", str(source_report)],
                "writes": [report_rel],
                "project_dir": project_dir,
                "output_schema": REVIEW_VERDICT_SCHEMA,
            },
        ),
    ]


def record_round(mission_id: str, **fields) -> None:
    """Best-effort append to missions/<id>/review_loop.json so the MCP status
    tools have somewhere to see fix-round history. Never raises — this is
    observability, not control flow."""
    path = mission_dir(mission_id) / "review_loop.json"
    try:
        history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"rounds": []}
    except Exception:
        history = {"rounds": []}
    entry = {"at": datetime.now().isoformat(), **fields}
    history["rounds"].append(entry)
    history["last_updated"] = entry["at"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(history, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[review] review_loop.json write skipped: {e}")
