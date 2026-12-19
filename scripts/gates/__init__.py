"""Declarative registry of MiniCC repository verification gates.

Single source of truth for scripts/verify_repo.py --list and docs_gate_sync.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GateSpec:
    gate_id: str
    when: str
    blocking: bool
    summary: str


GATES: tuple[GateSpec, ...] = (
    GateSpec(
        gate_id="markdown_links",
        when="fast",
        blocking=True,
        summary="Check local Markdown links in README.md, docs/, and evals/.",
    ),
    GateSpec(
        gate_id="architecture",
        when="fast",
        blocking=True,
        summary="Enforce five-layer AST import boundaries inside src/.",
    ),
    GateSpec(
        gate_id="eval_spec_refs",
        when="fast",
        blocking=True,
        summary="Verify every spec_ref in evals/tools/cases.py exists inside repo.",
    ),
    GateSpec(
        gate_id="staged_secrets",
        when="pre-commit",
        blocking=True,
        summary="Block staged .env/keys/tokens, local absolute paths, and official-doc tasks/ refs.",
    ),
    GateSpec(
        gate_id="docs_gate_sync",
        when="fast",
        blocking=True,
        summary="Verify registered gate IDs exactly match docs/rules/repo-gates.md.",
    ),
    GateSpec(
        gate_id="dead_code",
        when="fast",
        blocking=False,
        summary="Report unused imports/vars, outdated syntax (ruff), and dead code (vulture).",
    ),
    GateSpec(
        gate_id="unit_tests",
        when="full",
        blocking=True,
        summary="Run unittest discovery under tests/.",
    ),
    GateSpec(
        gate_id="offline_evals",
        when="full",
        blocking=True,
        summary="Run offline golden eval suite in evals/run_eval_suite.py.",
    ),
)

GATE_IDS: list[str] = [gate.gate_id for gate in GATES]
