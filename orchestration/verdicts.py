"""Structured verdict schemas for the gating agents (BOND, REVIEW).

Why this exists: both gates are read back out of free-text artifacts with
regex (``Coordinator._parse_bond_decision_file``,
``cli.commands._parse_review_verdict``) because no provider was ever asked
for a machine-checkable shape. Every phrasing drift in those parsers is a
mission either falsely unblocked or falsely blocked — see the comment blocks
in both parsers for the live incidents that shaped them.

Providers that support a response schema (``claude --json-schema``, ``codex
--output-schema``) now get one from here, and the gate parses *that*. The
regex parsers stay as the fallback for providers with no schema support
(opencode, kilocode, gemini, openai) and for artifacts written before this
existed. They are never deleted, only demoted, and both log when they run.

The JSON Schemas below are written out by hand rather than generated from the
pydantic models. The models describe what we will *accept* (lenient: optional
fields, aliases, extra keys tolerated); the schemas describe what we *ask for*
(strict: every field required, ``additionalProperties: false``), because
provider structured-output implementations differ in how much of JSON Schema
they honour and a schema the provider rejects fails the task outright. One
test asserts the two stay in step.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal, TypeVar

from pydantic import AliasChoices, BaseModel, Field, ValidationError

# ── Models: what we accept back ──────────────────────────────────────────────


class BondDecision(BaseModel):
    """BOND's gate verdict.

    Field names match the on-disk contract in
    ``cli.commands._BOND_DECISION_INSTRUCTIONS`` and every
    ``bond_decisions/*.json`` already written, so one schema serves both the
    artifact and the structured response and the prompt needs no rewording.
    ``rationale`` is accepted as an alias because that is the name the model
    reaches for unprompted.
    """

    model_config = {"populate_by_name": True}

    decision: Literal["APPROVED", "REJECTED", "ESCALATED"]
    reason: str = Field(
        default="", validation_alias=AliasChoices("reason", "rationale")
    )
    confidence: float = 0.0
    approved_mcp_tools: list[str] = Field(default_factory=list)


class ReviewFinding(BaseModel):
    severity: Literal["BLOCKER", "HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    file: str = ""
    issue: str
    fix: str = ""


class ReviewVerdict(BaseModel):
    verdict: Literal["APPROVED", "NEEDS_FIXES"]
    findings: list[ReviewFinding] = Field(default_factory=list)

    def outstanding_text(self) -> str:
        """The findings rendered as the plain list ``_render_fix_brief``
        expects, so the review loop's existing fix-brief path is unchanged
        whether the verdict arrived structured or as markdown."""
        lines = []
        for f in self.findings:
            where = f" ({f.file})" if f.file else ""
            fix = f" — fix: {f.fix}" if f.fix else ""
            lines.append(f"- [{f.severity}]{where} {f.issue}{fix}")
        return "\n".join(lines)


# ── Schemas: what we ask for ─────────────────────────────────────────────────

BOND_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["APPROVED", "REJECTED", "ESCALATED"]},
        "reason": {"type": "string"},
        "confidence": {"type": "number"},
        "approved_mcp_tools": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["decision", "reason", "confidence", "approved_mcp_tools"],
    "additionalProperties": False,
}

REVIEW_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVED", "NEEDS_FIXES"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["BLOCKER", "HIGH", "MEDIUM", "LOW"],
                    },
                    "file": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "file", "issue", "fix"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "findings"],
    "additionalProperties": False,
}


# ── Parsing ──────────────────────────────────────────────────────────────────

_T = TypeVar("_T", bound=BaseModel)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in ``text``, however it is wrapped.

    Three tiers, in order: the whole string, a ```json fenced block, then a
    brace-balanced scan for an embedded object. Needed because "structured
    output" in practice means anything from a bare object to an object the
    model wrapped in a sentence, and the difference must not decide whether a
    mission proceeds.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    candidates = [raw]
    candidates += re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)

    # Brace-balanced scan, ignoring braces inside strings. Cheaper than a
    # parser and enough for "the model said a sentence, then the object".
    start = raw.find("{")
    if start != -1:
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(raw[start : i + 1])
                    break

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_verdict(text: str, model: type[_T]) -> tuple[_T | None, str]:
    """``(verdict, error)`` — exactly one of the two is set.

    ``error`` is phrased for the model to read: it is fed straight back into a
    retry prompt by the providers, which is the whole point of validating here
    rather than hand-rolling key checks at each call site.
    """
    payload = extract_json_object(text)
    if payload is None:
        return None, (
            f"No JSON object found in the response. Reply with a single JSON "
            f"object matching this schema and nothing else: "
            f"{json.dumps(schema_for(model))}"
        )
    try:
        return model.model_validate(payload), ""
    except ValidationError as e:
        return None, (
            f"The JSON object did not match the required schema: {e.errors()!r}. "
            f"Reply with a corrected single JSON object and nothing else."
        )


def schema_for(model: type[BaseModel]) -> dict[str, Any]:
    """The hand-written request schema paired with ``model``."""
    return {
        BondDecision.__name__: BOND_DECISION_SCHEMA,
        ReviewVerdict.__name__: REVIEW_VERDICT_SCHEMA,
    }[model.__name__]


def required_keys(schema: dict[str, Any]) -> list[str]:
    """``schema["required"]`` — the cheap shape check providers use to decide
    whether a response is worth retrying, without needing to know which
    pydantic model the schema belongs to."""
    return [str(k) for k in (schema.get("required") or [])]
