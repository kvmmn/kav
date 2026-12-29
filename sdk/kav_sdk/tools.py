"""KAV Control Plane — whitelisted tools over ProjectMemory.

The agent can ONLY act through these tools. There is no tool that touches the
host's code, evaluator, or repository (Law 1, Law 5). Every tool is a thin,
deterministic wrapper around the SDK — no LLM judgment inside tools.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kav_sdk import (
    ExperimentResult, ExperimentSpec, ResearchFinding,
    inherit_spec_budget, validate_spec_against_project,
)
from kav_sdk.memory import ProjectMemory


def make_kav_tools(memory: ProjectMemory) -> list[Any]:
    """Build the tool whitelist bound to one project's memory."""

    def observe() -> str:
        """OBSERVE node input: desk plus operational overlays.

        Desk mode is a config change (D-031 / D-034): `minimal` (default) is
        champion + top-k + rejuvenated; `rich_digest` adds a compact off-desk
        history. Optional `policy.desk` on the host manifest seeds the mode.
        Optional `policy.k` / `policy.rejuvenation_every` /
        `policy.plateau_window` (D-036) seed desk tunables. Optional
        `policy.digest_cap` (D-038) seeds the rich-digest off-desk row cap.
        Optional `policy.max_inflight` (D-035) seeds the parallel host-run cap.
        Optional `policy.circuit_breaker` (D-037) seeds the halt streak.
        Consumes event-driven wakes (D-030) so each result ingestion is
        delivered to the control plane once.
        """
        desk = memory.desk()
        wakes = memory.consume_wakes()
        return json.dumps({
            "champion": desk["champion"],
            "active_findings": desk["findings"],
            "desk": desk,
            "recent_experiments": memory.recent_experiments(limit=10),
            "failure_streak": memory.consecutive_failures(),
            "similar_failure_streak": memory.consecutive_similar_failures(),
            "circuit_breaker": memory.halt_state(),
            "promotion_policy": memory.get_promotion_policy(),
            "desk_policy": memory.get_desk_policy(),
            "execution_policy": memory.get_execution_policy(),
            "circuit_policy": memory.get_circuit_policy(),
            "pending": [s.experiment_id for s in memory.pending_specs()],
            "inflight": [s.experiment_id for s in memory.inflight_specs()],
            "wakes": wakes,
        })

    def check_spec(spec_json: str) -> str:
        """VALIDATE node: schema + cross-contract validation of an ExperimentSpec."""
        try:
            spec = ExperimentSpec.model_validate_json(spec_json)
            space = memory.get_search_space()
            manifest = memory.get_manifest()
            if space is None or manifest is None:
                return "ERROR: project not initialized (missing manifest/search space)"
            validate_spec_against_project(spec, space, manifest)
            return "VALID"
        except Exception as e:
            return f"INVALID: {e}"

    def issue_spec(spec_json: str) -> str:
        """DESIGN→AWAIT_EXECUTION: persist a validated spec; host picks it up.

        Omitted budget dimensions are filled from the manifest ceiling
        (D-042 / Law 2) so the stored spec carries its bound. Declared
        spec limits stay; exceeding the ceiling still fails check_spec.
        """
        if memory.is_halted():
            return "HALTED: circuit breaker — human must resume_strategy before issuing"
        verdict = check_spec(spec_json)
        if verdict != "VALID":
            return verdict
        spec = ExperimentSpec.model_validate_json(spec_json)
        manifest = memory.get_manifest()
        if manifest is not None:
            spec = inherit_spec_budget(spec, manifest)
        memory.save_spec(spec)
        return f"ISSUED {spec.experiment_id}"

    def ingest_result(result_json: str) -> str:
        """INGEST node: record the host's honest report. Values stored as-is (Law 1).

        Failed/timeout/rejected runs also distill one `inconclusive` finding
        (D-040 / ADR-004 Q3). Completed results stay agent-distilled.
        Reported `cost_actual` that exceeds the declared budget writes one
        `operational` finding (D-041); status is not rewritten.
        """
        result = ExperimentResult.model_validate_json(result_json)
        memory.save_result(result)
        recorded = memory.record_noncompletion_finding(result)
        budgeted = memory.record_budget_finding(result)
        halted = memory.evaluate_circuit_breaker(result)
        rejuvenated = memory.evaluate_rejuvenation()
        if halted:
            return (
                f"HALTED {result.experiment_id} status={result.status.value} "
                "circuit-breaker alert recorded"
            )
        extra = " FINDING" if recorded else ""
        if budgeted:
            extra += " BUDGET"
        if rejuvenated:
            extra += " REJUVENATED"
        return f"RECORDED {result.experiment_id} status={result.status.value}{extra}"

    def resume_strategy() -> str:
        """Human-gated resume after a circuit-breaker halt (ADR-004 Q3)."""
        if not memory.is_halted():
            return "NOT_HALTED"
        memory.clear_halt()
        return "RESUMED"

    def rejuvenate() -> str:
        """Human-gated re-surface of discarded approaches (ADR-004 Q1 / D-029)."""
        if memory.evaluate_rejuvenation(force=True):
            return "REJUVENATED"
        return "NO_CANDIDATES"

    def record_finding(finding_json: str) -> str:
        """DISTILL node: write an immutable finding with lineage.

        In auto_guarded mode (D-028 / D-032 / D-033), a confirmed finding may
        promote the champion when independent-confirmation gates pass. Mode and
        optional min_delta / confirmations are seeded from the host manifest
        on attach.
        """
        f = ResearchFinding.model_validate_json(finding_json)
        memory.save_finding(f)
        if memory.evaluate_auto_guarded(f):
            return f"RECORDED {f.finding_id} PROMOTED (auto_guarded)"
        return f"RECORDED {f.finding_id}"

    def promote(config: dict[str, Any], metric_value: float, experiment_id: str) -> str:
        """PROMOTE_GATE: human-approved champion update (override in both modes)."""
        memory.set_champion(config, metric_value, experiment_id)
        return f"PROMOTED (champion metric={metric_value})"

    return [
        observe, check_spec, issue_spec, ingest_result, record_finding,
        promote, resume_strategy, rejuvenate,
    ]
