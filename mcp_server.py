"""Cressida MCP Server.

Exposes Cressida's multi-agent pipeline as MCP tools so Claude Code (or any
MCP-compatible client) can trigger missions, check status, read outputs, and
resolve BOND escalations from anywhere on the device.

Run directly for testing:
    python -m cressida.mcp_server

Register globally in ~/.claude/settings.json:
    {
      "mcpServers": {
        "cressida": {
          "command": "python",
          "args": ["-m", "cressida.mcp_server"],
          "cwd": "C:/Users/adity/Desktop/Cressida"
        }
      }
    }
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

# ── Resolve Cressida root from this file's location ──────────────────────────
# mcp_server.py lives at <root>/cressida/mcp_server.py
_CRESSIDA_PACKAGE = Path(__file__).parent          # .../Cressida/cressida/
_CRESSIDA_ROOT    = _CRESSIDA_PACKAGE.parent       # .../Cressida/  (the *import* root)

# Make sure the package is importable before importing from it.
if str(_CRESSIDA_ROOT) not in sys.path:
    sys.path.insert(0, str(_CRESSIDA_ROOT))

# Missions live under the package dir — which is the repository root and holds the
# tracked agents/, knowledge/, and missions/ trees. The previous anchor used
# _CRESSIDA_ROOT, one level higher, putting missions outside the repo and in a
# different tree from the one agents wrote to. See cressida/core/paths.py.
from cressida.core.paths import (  # noqa: E402
    missions_root as _missions_root,
    new_mission_id,
)
from cressida.core.providers.auto import provider_for_invoker  # noqa: E402

mcp = FastMCP(
    "Cressida",
    instructions=(
        "Multi-agent software engineering framework. "
        "Use run_mission to start a new project from a plain-English brief. "
        "Use mission_status to check progress. "
        "Use read_mission_file to inspect outputs. "
        "Use write_mission_file to create or update artifacts for the active mission. "
        "Use resolve_escalation when BOND requests a human decision."
        " When starting a mission, pass the calling CLI identity as invoker "
        "(claude_cli, opencode, kilocode, or codex) so the mission runs on the "
        "CLI you are in; use provider=auto with no invoker only when the caller "
        "is unknown."
    ),
)



def _coerce_brief_text(brief: Any) -> str:
    """Normalize MCP attachment, bytes, path, and inline brief inputs."""
    if hasattr(brief, "read") and callable(brief.read):
        brief = brief.read()
    if isinstance(brief, bytes):
        return brief.decode("utf-8", errors="replace")
    return str(brief or "")

# ── Status monitoring (starts once on first use) ─────────────────────────────
_monitor_started = False


def _ensure_monitor_started() -> None:
    """Start StatusServer + StallMonitor as background tasks (once)."""
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True
    try:
        from cressida.core.events import EventBus
        from cressida.autonomy.monitor import StatusServer, StallMonitor

        bus = EventBus()
        status_file = _missions_dir() / "status.json"

        server = StatusServer(bus, status_file=str(status_file))
        monitor = StallMonitor(bus)

        loop = asyncio.get_event_loop()
        loop.create_task(server.run())
        loop.create_task(monitor.run())
        print(f"[CRESSIDA] Status monitor started (status_file={status_file})")
    except Exception as exc:
        print(f"[CRESSIDA] Warning: Could not start status monitor: {exc}")

    try:
        from cressida.dashboard import start_dashboard_background

        start_dashboard_background()
    except Exception as exc:
        print(f"[CRESSIDA] Warning: Could not start dashboard: {exc}")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _missions_dir() -> Path:
    d = _missions_root()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _mission_path(mission_id: str) -> Path:
    """Mission directory for an id that came from the model.

    Same validation as core.paths.mission_dir — an id with separators or
    parent references would otherwise resolve outside the missions tree, and
    every tool below builds its paths from this one.
    """
    mid = str(mission_id).strip()
    if (
        not mid or mid in (".", "..")
        or "/" in mid or "\\" in mid or ":" in mid or mid.startswith("~")
    ):
        raise ValueError(
            f"Invalid mission_id {mission_id!r}: expected a single directory name."
        )
    return _missions_dir() / mid


def _mission_file(mission_id: str, filename: str) -> Path:
    """Resolve a mission-relative filename, refusing anything that escapes the
    mission directory (``../``, an absolute path, a symlink pointing out)."""
    base = _mission_path(mission_id).resolve()
    target = (base / filename).resolve()
    if target != base and base not in target.parents:
        raise ValueError(
            f"Refusing to read outside mission {mission_id}: {filename!r}"
        )
    return target



def _load_execution_state(mission_id: str) -> dict:
    p = _mission_path(mission_id) / "execution_state.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def _list_escalations(mission_id: str) -> list[str]:
    esc_dir = _mission_path(mission_id) / "escalations"
    if not esc_dir.exists():
        return []
    return [f.name for f in esc_dir.iterdir() if f.suffix == ".json" and f.stem != "resolution"]


# A mission started via run_mission runs as its own OS subprocess (see
# _spawn_mission_background), with its own EventBus — StallMonitor's
# in-memory bus in *this* process never sees that subprocess's TASK_STARTED
# events, so it can never flag a stalled mission launched the normal way.
# Everything a mission does IS visible on disk though: execution_state.json
# (written immediately on start, then after every batch) and
# live_events.jsonl (appended per event) are both cross-process-readable.
# Their newest mtime is "when did this mission last visibly do anything" —
# a simple, working substitute for the in-memory approach that also covers
# a mission stuck before its first TASK_STARTED (nothing here depends on
# that event existing at all).
_STALL_SECONDS = 1800.0  # matches autonomy/monitor.py's default threshold


def _mission_staleness_seconds(mission_id: str) -> float | None:
    mpath = _mission_path(mission_id)
    mtimes = []
    for name in ("execution_state.json", "live_events.jsonl"):
        f = mpath / name
        if f.exists():
            mtimes.append(f.stat().st_mtime)
    if not mtimes and mpath.exists():
        mtimes.append(mpath.stat().st_mtime)  # mission dir just created, nothing written into it yet
    if not mtimes:
        return None
    return datetime.now().timestamp() - max(mtimes)


# ── Tools ─────────────────────────────────────────────────────────────────────

# Track running missions — either a subprocess.Popen (hidden background
# process) or, when the subprocess can't be started at all, the in-process
# asyncio.Task fallback.
_running_missions: dict[str, asyncio.Task | subprocess.Popen] = {}


def _spawn_mission_background(
    mission_id: str, brief_path: str, provider: str, ollama_model: str, project_dir: str,
    show_window: bool = False,
) -> subprocess.Popen | None:
    """Launch the mission as its own OS process.

    Every mission writes missions/<id>/live_events.jsonl as it runs
    (core/live_log.py), and `cressida watch` tails it for a real-time view —
    that's the primary, always-available way to see what a mission is
    doing, headless or not. mission_status/cressida_status polling still
    works too, unchanged, for callers that just want a point-in-time
    snapshot rather than a live tail.

    By default (show_window=False) the process runs hidden — no popup
    console window stealing focus or cluttering the taskbar every time a
    mission starts. Passing show_window=True brings back the old visible
    console (CREATE_NEW_CONSOLE) for anyone who wants to watch raw
    stdout/stderr scroll by directly instead of (or alongside) `cressida
    watch` / polling — the three are independent and can all be used on the
    same mission at once. A separate OS process is used either way (matches
    how the rest of Cressida treats mission state as disk-shared, not
    in-process — see core/progress.py).

    Returns the Popen handle, or None if the subprocess couldn't be started
    at all, in which case the caller falls back to running the mission
    in-process as before.
    """
    cmd = [
        sys.executable, "-m", "cressida.cli", "run", brief_path,
        "--mission-id", mission_id,
        "--provider", provider,
        "--ollama-model", ollama_model,
    ]
    if project_dir:
        cmd += ["--project-dir", project_dir]

    popen_kwargs: dict = {"cwd": str(_CRESSIDA_ROOT)}
    if sys.platform == "win32":
        if show_window:
            # CREATE_NEW_CONSOLE: opens a real, visible console window that
            # inherits the child's own stdio — no DEVNULL redirect here,
            # the whole point is to let the raw output scroll in that window.
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        else:
            # CREATE_NO_WINDOW: run detached with no console at all (as
            # opposed to CREATE_NEW_CONSOLE) — the process still runs, it's
            # just not visible. Stdio is redirected to DEVNULL since there's
            # no window to inherit console handles from.
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            popen_kwargs["stdout"] = subprocess.DEVNULL
            popen_kwargs["stderr"] = subprocess.DEVNULL
            popen_kwargs["stdin"] = subprocess.DEVNULL
    else:
        # No console-window concept off Windows — the visible/hidden
        # distinction doesn't apply, so show_window is a no-op there.
        popen_kwargs["start_new_session"] = True
        popen_kwargs["stdout"] = subprocess.DEVNULL
        popen_kwargs["stderr"] = subprocess.DEVNULL
        popen_kwargs["stdin"] = subprocess.DEVNULL

    try:
        return subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:
        print(f"[CRESSIDA] Could not spawn background mission process for {mission_id}: {exc}")
        return None


@mcp.tool()
async def run_mission(
    brief: Any,
    provider: str = "auto",
    invoker: str = "",
    ollama_model: str = "llama3.2",
    priority: str = "medium",
    project_dir: str = "",
    show_window: bool = False,
    mission_id: str = "",
) -> str:
    """Start a new Cressida mission from a plain-English brief.

    Cressida runs: research -> methodology research -> product definition ->
    architecture -> BOND gate -> planning -> implementation -> review. Returns
    immediately with a mission ID.

    Usage flow (three independent ways to watch progress — pick any combination):
      1. `cressida watch <mission_id>` — live, no-polling tail of every event
         as it happens, down to individual tool calls. This is the primary,
         always-available option and needs nothing extra passed here.
      2. Call mission_status(mission_id) — a point-in-time snapshot, for
         callers that just want to poll occasionally rather than watch live.
      3. Pass show_window=True to also get a visible console window with the
         mission subprocess's raw stdout/stderr scrolling in it.

    Args:
        brief:        What you want built. Can be a plain-English description
                      or a path to a markdown file containing a PRD.
        provider:     auto | opencode | claude_cli | codex | anthropic | openai | gemini | groq | ollama | kilocode | gateway.
                      `auto` keeps a provider fallback chain; an explicit value pins the mission.
        invoker:      Which CLI is calling this tool — claude_cli, opencode,
                      kilocode, or codex. With provider="auto" the mission runs
                      on that CLI, so a mission started from Claude Code drives
                      agents through `claude` and one started from opencode uses
                      opencode. Ignored when provider is explicit; falls back to
                      the CRESSIDA_INVOKER environment variable, then to
                      availability detection.
        ollama_model: Only used when provider=ollama. Default: llama3.2
        priority:     low | medium | high.
        project_dir:  Absolute path to the project the mission should act on —
                      where implementation code is written. Pass this whenever the
                      mission targets an existing codebase; naming the path in the
                      brief alone is NOT enough, because the agent subprocess is
                      only granted access to directories passed here. Defaults to
                      CRESSIDA_PROJECT_DIR, then the server's working directory.
        show_window:  If True (Windows only), also open a visible console
                      window for the mission subprocess, alongside `cressida
                      watch` / mission_status polling — not instead of them.
                      Default False: the mission runs hidden, and `cressida
                      watch` is the main way to see it live.
        mission_id:   Pass an existing mission ID to RESUME it instead of
                      starting fresh — e.g. after resolve_escalation unblocks
                      a BOND-rejected mission, or after a crash. Tasks already
                      COMPLETED are skipped; the rest (including a reset BOND
                      gate task) re-run. Leave empty to start a new mission.

    Returns:
        Mission ID and status message.
    """
    from datetime import datetime as _dt

    _ensure_monitor_started()

    # An auto mission runs on the CLI that called us, when that CLI said who
    # it is — the user is already authenticated there and it keeps the mission
    # on the tool they chose, instead of on whatever detection ranks first.
    provider = provider_for_invoker(provider, invoker)

    resuming = bool(mission_id)
    if resuming:
        # Refuse to spawn a second process for a mission that is still going.
        # Nothing downstream arbitrates between two runs of the same
        # mission_id: they interleave writes into one execution_state.json,
        # one live_events.jsonl and one set of output files. Observed live —
        # two `cressida.cli run` processes on the same mission produced two
        # mission_started events and ran research/methodology twice, each
        # overwriting the other's artifacts.
        # A crashed/failed/escalated mission is fine to resume (its status is
        # terminal), and so is one whose process is gone (state has gone
        # stale), so only an actively-progressing IN_PROGRESS run is blocked.
        _state = _load_execution_state(mission_id)
        _staleness = _mission_staleness_seconds(mission_id)
        if (
            str(_state.get("status", "")).upper() == "IN_PROGRESS"
            and _staleness is not None
            and _staleness < _STALL_SECONDS
        ):
            return (
                f"Mission {mission_id} is already running (last activity "
                f"{int(_staleness)}s ago). Not starting a second process — two runs of "
                f"one mission overwrite each other's state and artifacts.\n"
                f"Watch it with `cressida watch {mission_id}`, or wait for it to "
                f"finish/stall before resuming."
            )
    # Resolve a path-form brief to its actual content *here*, before it is ever
    # persisted. cli/commands.py:run_mission also resolves a path -- but it
    # resolves the path to the copy this function writes below, not the
    # original argument. If that original argument was itself a path (this
    # tool's docstring explicitly invites that: "or a path to a markdown
    # file"), the copy just contains the path string, and cli/commands.py's
    # resolve step reads back... the path string, one level short of the real
    # content. That silently starved Dispatcher._select_skills (which
    # keyword-matches against state.brief for skill selection) of every real
    # word in the brief -- it only ever saw path fragments like "users" and
    # "desktop", never "frontend" or "dashboard". Skill selection isn't the
    # only downstream reader of state.brief, so this is fixed at the source,
    # not patched in the one place it happened to be noticed.
    brief = _coerce_brief_text(brief)
    resolved_brief = brief
    try:
        candidate = Path(brief.strip())
        if candidate.is_file():
            resolved_brief = candidate.read_text(encoding="utf-8")
    except OSError:
        pass  # Not a valid path on this OS (e.g. too long) -- treat as literal text.

    if not mission_id:
        # Readable and sortable: YYYYMMDD-<slug>-NN. Allocated from the
        # resolved brief (not the path form), and made unique by reserving
        # the directory rather than by a microsecond timestamp.
        mission_id = new_mission_id(resolved_brief)

    # Keep the brief inside the mission it belongs to. It used to be written to
    # the directory above the repo root, where concurrent missions overwrote each
    # other's brief and the stray files were left behind on failure.
    out_dir = _mission_path(mission_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    brief_path = out_dir / "brief.md"
    # A resume must not overwrite the brief the mission was started with. The
    # resume call usually carries a short "continue where you left off" string
    # (or a bare mission_id), and writing that over the original left every
    # re-run agent working from a one-line brief while the real requirements —
    # endpoints, schema, constraints — were gone from disk.
    if not (resuming and brief_path.exists()):
        brief_path.write_text(resolved_brief, encoding="utf-8")

    # Spawn the mission as its own process — hidden by default (`cressida
    # watch` is the main way to see it live), or with a visible console
    # window too if show_window=True. Falls back to the old in-process
    # asyncio task if the subprocess couldn't be started at all.
    proc = _spawn_mission_background(
        mission_id, str(brief_path), provider, ollama_model, project_dir, show_window=show_window,
    )
    if proc is not None:
        _running_missions[mission_id] = proc
        if show_window:
            window_note = (
                f"Running in the background with a visible console window. "
                f"Use `cressida watch {mission_id}` for the live event view, or "
                f"mission_status(mission_id=\"{mission_id}\") to poll.\n"
            )
        else:
            window_note = (
                f"Running in the background (no window). Use `cressida watch {mission_id}` "
                f"for a live view, or mission_status(mission_id=\"{mission_id}\") to poll.\n"
            )
    else:
        task = asyncio.create_task(
            _background_mission(
                mission_id, str(brief_path), provider, ollama_model, priority, project_dir
            )
        )
        _running_missions[mission_id] = task
        window_note = f"Running in-process. Use `cressida watch {mission_id}` for a live view.\n"

    return (
        window_note +
        f"Mission started: {mission_id}\n"
        f"Provider: {provider}\n"
        f"Output: {out_dir}\n\n"
        f"The mission is running in the background. "
        f"Call mission_status(mission_id=\"{mission_id}\") to check progress, or run "
        f"`cressida watch {mission_id}` in a terminal for a live, no-polling view of its "
        f"progress. Files will appear in the output directory as each phase completes."
    )


async def _background_mission(
    mission_id: str, brief_path: str, provider: str, ollama_model: str, priority: str,
    project_dir: str = "",
) -> None:
    """Run a mission in the background."""
    try:
        await _run_mission_bg(
            mission_id, brief_path, provider, ollama_model, priority, project_dir
        )
    except Exception as exc:
        print(f"[CRESSIDA] Mission {mission_id} failed: {exc}")
        _persist_failure(mission_id, str(exc))
    finally:
        _running_missions.pop(mission_id, None)
        # The brief now lives inside the mission directory as part of its record,
        # so it is deliberately not deleted — it is the mission's provenance.


def _persist_failure(mission_id: str, error: str) -> None:
    """Write a failure execution_state.json so mission_status can report it."""
    path = _mission_path(mission_id) / "execution_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mission_id": mission_id,
        "status": "failed",
        "tasks": {},
        "error": error,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[CRESSIDA] Persisted failure state for {mission_id}: {path}")


async def _run_mission_bg(
    mission_id: str, brief_path: str, provider: str, ollama_model: str, priority: str,
    project_dir: str = "",
) -> None:
    prev_cwd = os.getcwd()
    # Paths are resolved via cressida.core.paths now, so this chdir is no longer
    # what makes artifacts land correctly — but keep the process anchored at the
    # canonical home rather than one level above the repo, which is where mission
    # output used to end up.
    os.chdir(_missions_root().parent)
    try:
        from cressida.cli.commands import run_mission as _run_mission
        import argparse

        args = argparse.Namespace(
            brief=brief_path,
            mission_id=mission_id,
            provider=provider,
            ollama_model=ollama_model,
            ollama_host="http://localhost:11434",
            priority=priority,
            project_dir=project_dir or None,
        )

        _missions_dir()
        print(f"[CRESSIDA] Starting mission {mission_id} with provider={provider}")
        exit_code = await _run_mission(args)
        status = "completed" if exit_code == 0 else "failed"
        print(f"[CRESSIDA] Mission {mission_id} {status} (exit_code={exit_code}).")

        # Ensure final state is persisted
        state_path = _mission_path(mission_id) / "execution_state.json"
        if not state_path.exists():
            _persist_failure(mission_id, f"Mission ended with exit code {exit_code}")
    except Exception as exc:
        print(f"[CRESSIDA] Mission {mission_id} error in _run_mission_bg: {exc}")
        _persist_failure(mission_id, str(exc))
        raise
    finally:
        os.chdir(prev_cwd)


@mcp.tool()
def mission_progress(mission_id: str) -> str:
    """Get a detailed progress snapshot for a mission: current phase, per-task
    status, escalations, recently-modified files, and whether it looks stalled.

    Unlike mission_status (which only has data once execution_state.json
    exists), this infers a "phase" — Research, Product Definition,
    Architecture, BOND Gate, Planning, Implementation, Testing, Review — from
    which milestone files are actually on disk, so you can see progress during
    the pre-task research/PRD stretch too. Also flags "stalled": true if no
    file in the mission directory has changed in the last 30 minutes while the
    mission is still running.

    Args:
        mission_id: The mission ID returned by run_mission (e.g. MSN-2026-001)

    Returns:
        JSON with phase, task detail, escalations, file activity, and timing.
    """
    from cressida.core.progress import get_mission_progress

    return json.dumps(get_mission_progress(mission_id), indent=2)


@mcp.tool()
def mission_status(mission_id: str) -> str:
    """Get the current status of a running or completed Cressida mission.

    Args:
        mission_id: The mission ID returned by run_mission (e.g. MSN-2026-001)

    Returns:
        JSON with task states, counts, and any pending escalations.
    """
    state = _load_execution_state(mission_id)
    escalations = _list_escalations(mission_id)

    if not state:
        # Check if mission directory exists at all
        mpath = _mission_path(mission_id)
        if not mpath.exists():
            return f"Mission {mission_id!r} not found. Available missions:\n" + "\n".join(
                d.name for d in _missions_dir().iterdir()
                if d.is_dir() and d.name not in ("inbox", "scheduled", "processed", "_archive")
            ) or "(none)"

        # Mission exists but no execution_state.json yet — report what we have
        files = [str(f.relative_to(mpath)) for f in mpath.rglob("*") if f.is_file()]
        staleness = _mission_staleness_seconds(mission_id)
        stalled = staleness is not None and staleness >= _STALL_SECONDS
        return json.dumps({
            "mission_id": mission_id,
            "status": "initializing",
            "message": "Mission is starting up. execution_state.json not yet created.",
            "files_found": len(files),
            "sample_files": files[:10],
            "stalled": stalled,
            "stall_note": (
                f"No activity for {staleness:.0f}s — likely stuck before its first task "
                f"started (e.g. classification or process launch never completed)."
            ) if stalled else None,
        }, indent=2)

    tasks = state.get("tasks", {})
    counts: dict[str, int] = {}
    for t in tasks.values():
        s = t.get("status", "unknown")
        counts[s] = counts.get(s, 0) + 1

    result = {
        "mission_id": mission_id,
        "status": state.get("status", "unknown"),
        "task_counts": counts,
        "total_tasks": len(tasks),
        "tasks": {tid: {"status": t.get("status"), "agent": t.get("agent")} for tid, t in tasks.items()},
        "pending_escalations": escalations,
    }
    if state.get("error"):
        result["error"] = state["error"]
    if state.get("bond_gate_blocked"):
        result["bond_gate_blocked"] = state["bond_gate_blocked"]
    # Why a repeatedly-failing task escalated, and what it already tried —
    # without these an ESCALATED mission looks identical to a BOND block.
    if state.get("failure_block"):
        result["failure_block"] = state["failure_block"]
    if state.get("failures"):
        result["failures"] = state["failures"][-5:]

    # Terminal states aren't "stalled", they're just done (or blocked pending
    # a human, which pending_escalations/bond_gate_blocked above already
    # surfaces) — only flag staleness while still nominally running.
    if str(result["status"]).lower() not in ("completed", "failed", "escalated", "cancelled"):
        staleness = _mission_staleness_seconds(mission_id)
        if staleness is not None and staleness >= _STALL_SECONDS:
            result["stalled"] = True
            result["stall_seconds"] = round(staleness)

    return json.dumps(result, indent=2)


@mcp.tool()
def list_missions() -> str:
    """List all Cressida missions with their completion status.

    Returns:
        JSON list of missions sorted by most recent first.
    """
    mdir = _missions_dir()
    missions = []
    for d in sorted(mdir.iterdir(), reverse=True):
        if not d.is_dir() or d.name in ("inbox", "scheduled", "processed", "_archive"):
            continue
        state = _load_execution_state(d.name)
        tasks = state.get("tasks", {})
        # Lowercased on read: TaskStatus/MissionStatus serialize as
        # UPPERCASE ("COMPLETED"), while the backlog writer
        # (orchestration/executor._persist_state) writes lowercase. Comparing
        # raw values against lowercase literals matched neither the enum
        # writer nor, therefore, any real mission: every mission reported
        # "unknown", and `stalled` (computed only for "running") never ran.
        statuses = [str(t.get("status", "")).lower() for t in tasks.values()]
        overall = (
            "completed" if all(s == "completed" for s in statuses) and statuses
            else "failed" if any(s == "failed" for s in statuses)
            else "running" if any(s in ("in_progress", "pending") for s in statuses)
            else "unknown"
        )
        stalled = False
        if overall == "running":
            staleness = _mission_staleness_seconds(d.name)
            stalled = staleness is not None and staleness >= _STALL_SECONDS
        missions.append({
            "id": d.name,
            "status": overall,
            "task_count": len(tasks),
            "escalations": _list_escalations(d.name),
            "stalled": stalled,
        })
    return json.dumps(missions, indent=2)


@mcp.tool()
def read_mission_file(mission_id: str, filename: str) -> str:
    """Read an output file from a completed mission.

    Common files to read:
      - dossier.md              — mission brief and summary
      - ARCHITECTURE.md         — system architecture designed by agents
      - intelligence/PRD.md     — product requirements document
      - intelligence/research_report.md
      - review_report.md        — final code review
      - bond_review.md          — BOND's gate decision
      - execution_state.json    — raw task execution state

    Args:
        mission_id: Mission ID (e.g. MSN-2026-001)
        filename:   Relative path within the mission folder

    Returns:
        File contents as text.
    """
    try:
        target = _mission_file(mission_id, filename)
    except ValueError as exc:
        return f"Invalid mission filename: {exc}"
    if not target.exists():
        # List what's actually there to help the caller
        mpath = _mission_path(mission_id)
        if not mpath.exists():
            return f"Mission {mission_id!r} not found."
        files = [str(f.relative_to(mpath)) for f in mpath.rglob("*") if f.is_file()]
        return f"File {filename!r} not found in mission {mission_id}.\n\nAvailable files:\n" + "\n".join(sorted(files))
    return target.read_text(encoding="utf-8", errors="replace")


@mcp.tool()
def write_mission_file(mission_id: str, filename: str, content: str) -> str:
    """Write an artifact inside the active mission directory.

    CLI providers run with the target project as their native-tool sandbox,
    while mission artifacts live elsewhere. This tool gives OpenCode and Kilo
    a provider-neutral way to publish research, PRDs, architecture, and review
    files without attempting to escape their project root with native tools.
    """
    mission = _mission_path(mission_id)
    if not mission.exists():
        return f"Mission {mission_id!r} not found."
    try:
        target = _mission_file(mission_id, filename)
    except ValueError as exc:
        return f"Invalid mission filename: {exc}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"ERROR writing {target}: {exc}"
    return f"Written {len(content)} chars to {target}"


@mcp.tool()
def list_mission_files(mission_id: str) -> str:
    """List all output files produced by a mission.

    Args:
        mission_id: Mission ID (e.g. MSN-2026-001)

    Returns:
        Sorted list of relative file paths.
    """
    mpath = _mission_path(mission_id)
    if not mpath.exists():
        return f"Mission {mission_id!r} not found."
    files = sorted(str(f.relative_to(mpath)) for f in mpath.rglob("*") if f.is_file())
    return "\n".join(files)


@mcp.tool()
def resolve_escalation(mission_id: str, decision: str) -> str:
    """Resolve a BOND escalation so the mission can continue.

    When BOND is unsure about an architectural decision, it escalates and halts
    the mission. Call this tool with your decision to resume.

    Args:
        mission_id: Mission ID with a pending escalation
        decision:   Your plain-English decision or approval text

    Returns:
        Confirmation that the resolution was written.
    """
    from cressida.orchestration.escalation import resolve_mission_escalation

    if not (_mission_path(mission_id) / "execution_state.json").exists() and not (_mission_path(mission_id) / "escalations").exists():
        return f"No mission state or escalations found for mission {mission_id!r}."

    result = resolve_mission_escalation(mission_id, decision, resolved_by="MCP resolve_escalation")

    return (
        f"Resolution written for mission {mission_id}.\n"
        f"Resolved {len(result['escalations_resolved'])} escalation(s): {result['escalations_resolved']}\n"
        f"BOND task reset for re-run: {result['bond_task_reset']}\n"
        f"Task-failure block cleared: {result['failure_block_cleared']}\n"
        f"Restart the mission with run_mission using the same mission_id "
        f"(it will pick up from the last checkpoint)"
    )


@mcp.tool()
def cressida_status() -> str:
    """Get the current Cressida system status.

    Returns:
        JSON with mission counts and system info.
    """
    mdir = _missions_dir()
    missions = []
    for d in sorted(mdir.iterdir(), reverse=True):
        if not d.is_dir() or d.name in ("inbox", "scheduled", "processed", "_archive"):
            continue
        state = _load_execution_state(d.name)
        tasks = state.get("tasks", {})
        # Lowercased on read: TaskStatus/MissionStatus serialize as
        # UPPERCASE ("COMPLETED"), while the backlog writer
        # (orchestration/executor._persist_state) writes lowercase. Comparing
        # raw values against lowercase literals matched neither the enum
        # writer nor, therefore, any real mission: every mission reported
        # "unknown", and `stalled` (computed only for "running") never ran.
        statuses = [str(t.get("status", "")).lower() for t in tasks.values()]
        overall = (
            "completed" if all(s == "completed" for s in statuses) and statuses
            else "failed" if any(s == "failed" for s in statuses)
            else "running" if any(s in ("in_progress", "pending") for s in statuses)
            else "unknown"
        )
        missions.append({"id": d.name, "status": overall})

    return json.dumps({
        "status": "operational",
        "version": "0.1.0",
        "total_missions": len(missions),
        "recent_missions": missions[:10],
    }, indent=2)


# ── Obsidian tools ────────────────────────────────────────────────────────────

def _get_bridge():
    """Return ObsidianBridge or raise a clear error."""
    from cressida.obsidian.bridge import get_bridge
    bridge = get_bridge()
    if bridge is None:
        raise RuntimeError(
            "Obsidian vault not configured. "
            "Set CRESSIDA_OBSIDIAN_VAULT env var to your vault path."
        )
    return bridge


@mcp.tool()
def obsidian_search(query: str, max_results: int = 8) -> str:
    """Search your Obsidian vault for notes matching a query.

    Cressida agents use this automatically via query_memory. Call it directly
    to find relevant notes before starting a mission or to reference prior work.

    Args:
        query:       Natural language or keyword query
        max_results: Max number of matching notes to return (default 8)

    Returns:
        Matching notes with path, title, and excerpt.
    """
    bridge = _get_bridge()
    results = bridge.search(query, max_results=max_results)
    if not results:
        return f"No vault notes found matching {query!r}."
    lines = [f"**{r['title']}** (`{r['path']}`)\n> {r['excerpt']}" for r in results]
    return "\n\n".join(lines)


@mcp.tool()
def obsidian_read(note_path: str) -> str:
    """Read a specific note from your Obsidian vault.

    Args:
        note_path: Vault-relative path (e.g. "Cressida/Knowledge/lessons.md")

    Returns:
        Full note content.
    """
    bridge = _get_bridge()
    content = bridge.read_note(note_path)
    if not content:
        # List nearby files to help
        folder = str(Path(note_path).parent)
        available = bridge.list_notes(folder)
        hint = "\n".join(available[:20]) if available else "(folder not found)"
        return f"Note {note_path!r} not found.\n\nNotes in {folder!r}:\n{hint}"
    return content


@mcp.tool()
def obsidian_write(note_path: str, content: str, tags: str = "") -> str:
    """Write or update a note in your Obsidian vault.

    Writes directly to the vault — the note will appear in Obsidian immediately.
    Existing content is overwritten.

    Args:
        note_path: Vault-relative path (e.g. "Projects/idea.md")
        content:   Markdown content for the note
        tags:      Comma-separated tags to add to frontmatter (optional)

    Returns:
        Confirmation with the full file path written.
    """
    bridge = _get_bridge()
    target = bridge.vault_path(note_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    if tag_list:
        try:
            import yaml
            fm_str = yaml.dump(
                {"created": datetime.utcnow().strftime("%Y-%m-%d"), "tags": tag_list},
                default_flow_style=False,
            ).strip()
            content = f"---\n{fm_str}\n---\n\n{content}"
        except ImportError:
            pass

    target.write_text(content, encoding="utf-8")
    return f"Written: {target}"


@mcp.tool()
def obsidian_store_memory(
    branch: str,
    title: str,
    content: str,
    tags: str = "",
    mission_id: str = "",
    agent: str = "",
) -> str:
    """Store a memory as a subnode under a main branch in your Obsidian vault.

    This is the canonical way to persist CRESSIDA memory into the knowledge
    graph. The note is written under the branch folder and linked from that
    branch's Map-of-Content note, so Obsidian's graph view shows a
    branch → subnode tree.

    Args:
        branch:     Main branch to file under. One of:
                    knowledge | mission | logs | decisions | escalations | postmortems
                    (any other value creates/uses a branch of that name).
        title:      Human-readable title for the subnode (becomes the note name).
        content:    Markdown body of the memory.
        tags:       Comma-separated extra tags (optional).
        mission_id: Owning mission id, if any (optional).
        agent:      Authoring agent, if any (optional).

    Returns:
        Confirmation with the subnode path and the branch it was linked under.
    """
    bridge = _get_bridge()
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    meta = {}
    if mission_id:
        meta["mission_id"] = mission_id
    if agent:
        meta["agent"] = agent
    path = bridge.store_subnode(
        branch=branch,
        title=title,
        content=content,
        tags=tag_list,
        metadata=meta,
    )
    branch_folder = bridge.BRANCHES.get(branch.lower().strip(), branch.strip() or "Misc")
    return f"Stored subnode under [[{branch_folder}]]: {path}"


@mcp.tool()
def learning_playbook(role: str = "", limit: int = 12) -> str:
    """Show CRESSIDA's learned playbooks — the accumulated experience agent R
    distils from past missions and injects into agents' future prompts.

    Args:
        role:  Agent role to show (e.g. BRANCH, TANNER, REVIEW). Leave empty for
               a one-line summary of every role's playbook size.
        limit: Max lessons to show for a specific role.

    Returns:
        The role's top-ranked lessons, or a cross-role summary.
    """
    from cressida.learning.playbook import PlaybookStore

    store = PlaybookStore(_CRESSIDA_PACKAGE / "knowledge" / "playbooks")
    if not role:
        summary = store.summary()
        if not summary:
            return "No playbooks yet — run a mission to start the learning loop."
        return "\n".join(f"{r.upper()}: {n} lesson(s)" for r, n in summary.items())
    rendered = store.render_for_prompt(role, limit=limit)
    return rendered or f"No playbook recorded for {role.upper()} yet."


@mcp.tool()
def learning_nudge() -> str:
    """Return the learning 'nudge' digest — the strongest current lessons across
    all agents plus the reusable skills the framework has synthesised. This is a
    read-only snapshot of how CRESSIDA has improved itself so far.
    """
    from cressida.learning import Curator, PlaybookStore, SkillSynthesizer

    playbooks = PlaybookStore(_CRESSIDA_PACKAGE / "knowledge" / "playbooks")
    skills = SkillSynthesizer(_CRESSIDA_PACKAGE / "knowledge" / "skills")
    return Curator(playbooks=playbooks, skills=skills).nudge()


@mcp.tool()
def obsidian_list(subfolder: str = "") -> str:
    """List all notes in the Obsidian vault (or a subfolder).

    Args:
        subfolder: Vault-relative subfolder path. Leave empty for all notes.

    Returns:
        Newline-separated list of vault-relative note paths.
    """
    bridge = _get_bridge()
    notes = bridge.list_notes(subfolder)
    if not notes:
        return f"No notes found in {subfolder!r}." if subfolder else "Vault appears empty."
    return "\n".join(notes)


@mcp.tool()
def obsidian_sync_mission(mission_id: str) -> str:
    """Manually sync a mission's output files into the Obsidian vault.

    Useful if you want to pull in a mission that ran before Obsidian was configured,
    or to force a re-sync after files changed.

    Args:
        mission_id: Mission ID (e.g. MSN-2026-001)

    Returns:
        Confirmation of what was synced.
    """
    bridge = _get_bridge()
    missions_base = _CRESSIDA_PACKAGE / "missions"
    knowledge_base = _CRESSIDA_PACKAGE / "knowledge"
    bridge.sync_mission_outputs(mission_id, missions_base)
    bridge.sync_knowledge(knowledge_base)
    vault_dir = bridge.missions_dir() / mission_id
    synced = [f.name for f in vault_dir.glob("*.md")] if vault_dir.exists() else []
    return f"Synced {len(synced)} notes to vault for mission {mission_id}:\n" + "\n".join(synced)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    """Console-script entry point (`cressida-mcp`) and `python -m` target."""
    _ensure_monitor_started()
    mcp.run()


if __name__ == "__main__":
    main()
