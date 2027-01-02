# KAV — Knowledge through Adaptive Validation

**KAV** is a domain-agnostic research orchestrator that connects to host systems
through a minimal, schema-first adapter contract. It generates testable hypotheses,
issues bounded experiment specifications, ingests trusted evidence from the host
evaluator, and accumulates project-local memory to improve subsequent research
policy.

> **Think. Test. Learn.**

**Author:** [Kaveh Momeni](https://github.com/kvmmn)  
**Status:** v0.1 — foundation + live cycle + Host Adapter v0.1 (in-process
`HostAdapter` / `SimulatedHost` / `HostRunner`) + HTTP/OpenAPI projection of
the four adapter operations + circuit-breaker **halt** (three similar consecutive
failures stop the strategy and alert a human; optional `policy.circuit_breaker`
on the host manifest) + pluggable promotion chosen per
project via the host manifest (`policy.promotion`: `manual` default;
`auto_guarded` when N independent confirmations beat the champion; optional
`min_delta` / `confirmations`) +
**minimal desk** (champion + top-k) with deliberate **rejuvenation** of discarded
approaches + **rich-history digest** as a desk config (`minimal` default;
`rich_digest` adds compact off-desk history; optional `policy.desk` /
`policy.k` / `policy.rejuvenation_every` / `policy.plateau_window` /
`policy.digest_cap` on the
host manifest) + **event-driven wake** (issue
further hypotheses while the host runs; OBSERVE consumes `result_ingested`
wakes; optional `policy.max_inflight` on the host manifest; declared
`max_wall_time_seconds` is honored as a `timeout` result) + **finding-always**
on failed/timeout/rejected ingest (one `inconclusive` finding with lineage)
+ **reported `cost_actual`** over the declared budget writes one
`operational` finding on ingest (status unchanged) + **inherited spec
budget** (`issue_spec` copies omitted budget dimensions from the host
manifest ceiling onto the stored spec) + **HTTP experiment POST**
inherits that same omitted budget from the host manifest and honors
the filled `max_wall_time_seconds` as the socket timeout; the HTTP
server applies the same inherit on POST `/experiments` so a non-KAV
caller still delivers a bounded spec, **rejects** a declared spec
budget that exceeds the host ceiling, and **rejects** unknown, frozen,
or out-of-domain changes against the host search space; the HTTP
client **rejects** a declared spec budget over that ceiling before
POST, **validates** the spec against the host search space before
POST, and **maps** a server 400 `search_space_violation` /
`budget_exceeded` to `SpecValidationError` (dimensions omitted on
both stay unbounded on that call).
Contracts, SDK, memory, and the deterministic research cycle are implemented;
live LLM-driven cycles remain experimental.

---

## Who KAV is for

KAV is intended for researchers and engineers who operate measurable systems and
want a **repeatable, auditable loop** for structured experimentation:

- Host systems with a declared objective, bounded search space, and trusted evaluator
- Teams that need **evidence-gated** promotion rather than ad-hoc tuning
- Integrators building adapters in any language (contracts are JSON Schema first)

KAV does **not** replace the host evaluator, mutate host code, or claim success
without lineage. The host remains sovereign over measurement.

---

## Research loop

KAV implements a closed loop with explicit gates at each transition:

```
Hypothesis → Bounded Experiment → Trusted Evidence → Memory → Better Hypothesis
```

| Stage | Actor | Output |
|-------|-------|--------|
| Observe | KAV | Desk (champion + top-k + rejuvenated; optional rich-history digest), circuit-breaker state |
| Hypothesize | KAV | One falsifiable claim within the search space |
| Design | KAV | `ExperimentSpec` — single change, fixed budget, reproducible seed |
| Execute | Host (adapter) | Runs experiment; KAV never touches the evaluator |
| Ingest | Host → KAV | `ExperimentResult` — measurement as reported, failures included |
| Distill | KAV | `ResearchFinding` — durable knowledge with lineage |
| Promote | Policy (V1) | Host manifest `policy.promotion`: `manual` (default, human `promote` tool) or `auto_guarded` (D-028 / D-032); optional `min_delta` / `confirmations` (D-033); optional desk tunables (D-036); optional `digest_cap` (D-038); optional `max_inflight` (D-035); optional `circuit_breaker` (D-037); declared wall time as `timeout` (D-039); finding-always on non-completed ingest (D-040); reported `cost_actual` overspend finding (D-041); omitted spec budget inherits the manifest ceiling (D-042); HTTP experiment POST honors declared wall time (D-043), inherits omitted budget from the host manifest (D-044), rejects declared budget over the host ceiling before POST (D-049), validates the spec against the host search space before POST (D-050), and maps a server 400 Law 2 error to `SpecValidationError` (D-051); HTTP server inherits omitted budget before the inner adapter (D-045), rejects declared budget over the host ceiling (D-046), validates the spec against the host search space (D-047), honors filled wall time as a timeout result (D-048), and maps an inner adapter exception to a failed result (D-052); the HTTP client maps a 5xx or transport error on the experiment POST to the same failed grain (D-053), the same mapping on GET `/manifest` and GET `/search-space` inside `run_experiment` (D-054), and POST `/results` 5xx / transport to the original result (D-055) and constructor `TimeoutError` on that POST to the original (D-062); in-process `HostRunner` maps the same constructor timeout on `report_result` to the original (D-063), in-process `HostError` on that call does too (D-064), in-process `RuntimeError` (4xx analog) does too (D-065), in-process `ValueError` does too (D-066), and in-process `TypeError` does too (D-067), and in-process `OSError` does too (D-068), and in-process `AttributeError` does too (D-069), and in-process `KeyError` does too (D-070), and in-process `IndexError` does too (D-071), and in-process `NameError` does too (D-072), and in-process `ImportError` does too (D-073), and in-process `SyntaxError` does too (D-074), and in-process `MemoryError` does too (D-075); an inner adapter exception on POST `/results` also returns the original result (D-056); GET `/manifest` and GET `/search-space` inner adapter exceptions return 503 `host_error` (D-057); the HTTP client maps 5xx / transport on those direct GETs to `HostError` (D-058) and constructor `TimeoutError` to the same `HostError` (D-061); `HostRunner.attach` maps that `HostError` or an in-process constructor `TimeoutError` to `False` without inventing a `ProjectManifest` / `SearchSpace` (D-059 / D-060) |

See [docs/architecture.md](docs/architecture.md) for control-plane vs.
execution-plane separation and adapter operations.

---

## The Five Laws (constitution)

Every design decision, contract field, and SDK validation rule is checkable
against these laws. Amendments require an explicit ADR.

1. **The evaluator is sovereign.** The host owns evaluation. KAV never grades itself.
2. **One hypothesis, one experiment, one budget.** No compound bets.
3. **No claim without lineage.** Every finding traces to evidence.
4. **Memory is project-local.** Findings never cross project boundaries in v0.1.
5. **Attachment is sacred.** The adapter contract is minimal, stable, and versioned.

Full text: [docs/five-laws.md](docs/five-laws.md)

---

## Adapter contract (v0.1)

KAV attaches to a host through four operations defined in [contracts/](contracts/):

| Operation | Schema | Purpose |
|-----------|--------|---------|
| Register manifest | `project-manifest.schema.json` | Objective, constraints, evaluator ownership, optional promotion policy, thresholds, desk mode, and circuit-breaker threshold |
| Declare search space | `search-space.schema.json` | Bounded, typed parameters and defaults |
| Issue experiment | `experiment-spec.schema.json` | Single-change, budgeted, reproducible spec |
| Report result | `experiment-result.schema.json` | Host-reported measurement and artifacts |

Findings (`research-finding.schema.json`) are KAV-owned records distilled from
results. Python bindings live in [sdk/kav_sdk/](sdk/kav_sdk/) (ADR-003:
schema-first, language bindings second).

---

## Repository layout

| Path | Description |
|------|-------------|
| [contracts/](contracts/) | Canonical JSON Schemas (v0.1) plus OpenAPI 3.0 for the HTTP adapter |
| [sdk/](sdk/) | `kav-sdk` — Pydantic models, project-local SQLite memory, Host Adapter v0.1, HTTP/OpenAPI projection, whitelisted tools |
| [examples/](examples/) | Deterministic walkthrough and contract stress tests |
| [docs/](docs/) | Architecture, ADRs, decision log, method notes |
| [docs/adr/](docs/adr/) | Architecture Decision Records (immutable once accepted) |

---

## Quick start

Requirements: Python 3.11+

```bash
# Install the SDK
cd sdk
pip install -e .
python3 -m pytest tests/ -q

# Run the deterministic one-cycle walkthrough (no LLM, no API keys)
cd ..
python3 examples/walkthrough_one_cycle.py
```

The walkthrough simulates the full loop — observe → hypothesize → validate →
issue → HostRunner dispatch (async) / collect → distill → promote — using
in-memory tools, a SimulatedHost, and a temporary SQLite store.

Optional: `examples/live_one_cycle.py` runs an LLM-driven cycle when
`OPENROUTER_API_KEY` is set. This path is experimental and not required to
validate the foundation.

---

## Documentation and governance

KAV follows a **docs-first** process: significant decisions are recorded before
implementation lands.

- [docs/architecture.md](docs/architecture.md) — public architecture overview
- [docs/decisions.md](docs/decisions.md) — lightweight decision log
- [docs/adr/](docs/adr/) — architecture decision records
- [docs/research/](docs/research/) — method notes on the tool itself (contract
  validation, domain vocabulary)

Self-improvement material in this repository covers **KAV's research craft**
(search strategies, hypothesis methods, ADRs). Host-project experiment results
and findings do not belong in this repository.

---

## Citation

If you use KAV in academic or technical work, please cite:

```bibtex
@software{momeni2026kav,
  author       = {Momeni, Kaveh},
  title        = {KAV: Knowledge through Adaptive Validation},
  year         = {2026},
  url          = {https://github.com/kvmmn/kav},
  note         = {Autonomous research orchestrator with schema-first host attachment}
}
```

A [CITATION.cff](CITATION.cff) file is also provided for GitHub's citation widget.

---

## License

MIT License — see [LICENSE](LICENSE).
