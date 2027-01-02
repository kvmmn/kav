# ADR-004: Research Loop Policies

**Status:** Accepted · **Date:** 2026-08-25

## Q1 — Context richness: Minimal desk (Option A), with deliberate re-exploration
Graph state carries only: champion config + top-k most relevant findings (k≈10).
BUT: the strategy layer may deliberately re-surface previously discarded approaches
("rejuvenation") — e.g., when conditions changed (new data, new features, plateau)
or periodically, so old failures can be rethought rather than permanently buried.
Retrieval mechanism designed so a rich-history digest mode is a config change later.
Implemented as D-031: `desk_policy.mode` `minimal` (default) or `rich_digest`.
Owner-chosen per project via optional `policy.desk` on ProjectManifest (D-034);
attach seeds project-local desk_policy.mode; omitted keeps local values.
Optional `policy.k` / `policy.rejuvenation_every` / `policy.plateau_window`
(D-036) seed the remaining desk tunables; omitted keeps local values
(defaults 10 / 8 / 5). Optional `policy.digest_cap` (D-038) seeds the
rich-digest off-desk row cap; omitted keeps the local value (default 30).

## Q2 — Pauses: parallel async execution; promotion policy is pluggable
- After DESIGN, KAV continues working on other hypotheses while the host executes
  asynchronously. The loop is event-driven (wakes on result ingestion).
  Implemented as D-030 (`dispatch_pending` / `collect_finished` / OBSERVE wakes).
  Owner-chosen per project via optional `policy.max_inflight` on ProjectManifest
  (D-035); attach seeds project-local `execution_policy.max_inflight`; omitted
  keeps local values (default 2). Declared wall time is honored as a timeout
  result (D-039): spec `budget.max_wall_time_seconds`, else the manifest
  ceiling; omitted stays unbounded. KAV stops waiting; it does not kill the
  host evaluator. Reported `cost_actual` is honored as a Law 2 finding
  (D-041 / principle 8.11): if a reported dimension exceeds the spec budget,
  else the manifest ceiling, ingest writes one `operational` finding.
  Status and metric stay as the host reported them (Law 1). Omitted actuals
  and omitted limits stay unbounded. At issue, omitted spec budget
  dimensions inherit that same manifest ceiling (D-042) so the stored
  spec — and the spec the host receives — carries its bound. Declared
  spec limits stay. Specs that exceed still fail validation.   The HTTP
  client inherits omitted spec budget from the host manifest before
  POST (D-044), rejects a declared spec budget that exceeds the host
  ceiling before that POST (D-049), validates the spec against the
  host search space before that POST (D-050), maps a server 400
  `search_space_violation` / `budget_exceeded` to
  `SpecValidationError` (D-051), and honors the filled wall time as
  the experiment POST timeout (D-043); the HTTP server applies the
  same inherit on POST `/experiments` (D-045) so a non-KAV caller
  still delivers a bounded spec, rejects a declared spec budget that
  exceeds the host ceiling (D-046), validates the spec against the
  host search space (D-047), honors filled wall time as a timeout
  result (D-048), and maps an inner adapter exception to 200
  `status=failed` / `error.code=host_error` (D-052) so a non-KAV
  caller still receives a first-class `ExperimentResult` instead of
  HTTP 500; the HTTP client maps a 5xx or transport error on that
  POST to the same failed grain (D-053) so a non-KAV 500 host still
  presents a first-class result to HostRunner, and the same mapping
  on GET `/manifest` and GET `/search-space` inside `run_experiment`
  (D-054) so a 500 docs host still presents that result before POST;
  POST `/results` 5xx / transport returns the original result
  (D-055) so HostRunner still ingests a completed measurement;
  constructor `TimeoutError` on that POST also returns the original
  (D-062); in-process `HostRunner` maps the same constructor timeout
  on `report_result` to the original (D-063), in-process
  `HostError` on that call does too (D-064), in-process
  `RuntimeError` (4xx analog) does too (D-065), in-process
  `ValueError` does too (D-066), and in-process
  `TypeError` does too (D-067), and in-process
  `OSError` does too (D-068), and in-process
  `AttributeError` does too (D-069), and in-process
  `KeyError` does too (D-070), and in-process
  `IndexError` does too (D-071), and in-process
  `NameError` does too (D-072), and in-process
  `ImportError` does too (D-073), and in-process
  `SyntaxError` does too (D-074), and in-process
  `MemoryError` does too (D-075); an inner adapter
  exception on POST `/results` also returns
  the original result (D-056) instead of HTTP 500;
  GET `/manifest` and GET `/search-space` inner adapter exceptions
  return 503 `host_error` (D-057) instead of an uncaught HTTP 500;
  direct `manifest()` / `search_space()` map 5xx / transport to
  `HostError` (`code=host_error`) (D-058) and constructor
  `TimeoutError` to the same `HostError` (D-061); `HostRunner.attach`
  maps that `HostError` or an in-process constructor `TimeoutError`
  to `False` without inventing a `ProjectManifest` / `SearchSpace`
  (D-059 / D-060); dimensions
  omitted on both stay unbounded on that call
  (constructor timeout still applies to manifest / search-space /
  report).
- Promotion policy is a **pluggable component** with two V1 modes:
  - `manual` (default): every promotion requires human approval.
  - `auto_guarded`: auto-promote only when improvement exceeds threshold on N
    independent confirmations AND no forbidden-action violations; human notified.
  Long-run goal: graduated autonomy — the owner chooses per project via manifest/policy.
  Implemented as D-032 + D-033: optional `policy.promotion` on ProjectManifest
  (`manual` default if omitted, or `auto_guarded`) plus optional `min_delta` /
  `confirmations`; attach seeds project-local promotion_policy from those
  declarations. Omitted tunables keep local values.

## Q3 — Failures: finding-always + circuit-breaker
- Every failed/timeout/rejected run routes through normal analysis and distills
  a finding (principle 8.12).
  Implemented as D-040: ingest writes one `inconclusive` finding with lineage
  to the experiment (confidence 0.4 so it does not crowd the desk). Completed
  results stay agent-distilled. Missing measurement is not treated as refuted
  (Law 1).
- Circuit breaker: N consecutive failures of structurally similar specs → halt
  the current strategy, raise a systemic-issue alert to the human.
  Implemented as D-027 (halt + operational alert; default N=3).
  Owner-chosen per project via optional `policy.circuit_breaker` on
  ProjectManifest (D-037); attach seeds project-local
  `circuit_policy.threshold`; omitted keeps local values (default 3).

## Laws check
L1 ✓ host still measures; attach HostError / constructor TimeoutError is False, not invented declarations; POST `/results` constructor TimeoutError returns the original result, not a rewritten timeout; in-process `report_result` constructor TimeoutError also returns the original; in-process `report_result` HostError also returns the original; in-process `report_result` RuntimeError (4xx analog) also returns the original; in-process `report_result` AttributeError also returns the original; in-process `report_result` KeyError also returns the original; in-process `report_result` IndexError also returns the original; in-process `report_result` NameError also returns the original; in-process `report_result` ImportError also returns the original; in-process `report_result` SyntaxError also returns the original; in-process `report_result` MemoryError also returns the original · L2 ✓ declared wall time is timeout (HostRunner wait, HTTP client experiment POST, and HTTP server wait for the inner adapter); omitted spec budget inherits the manifest ceiling at issue, on the HTTP client POST, and again on the HTTP server before the inner adapter; a declared spec budget over that ceiling is rejected on the HTTP client before POST and on POST `/experiments`; unknown / frozen / out-of-domain changes are rejected on the HTTP client before POST and on POST `/experiments`; a server 400 `search_space_violation` / `budget_exceeded` is `SpecValidationError` on the HTTP client, not a generic transport error; an inner adapter exception on POST `/experiments` is 200 `status=failed`, not HTTP 500; a 5xx or transport error on the HTTP client experiment POST is `status=failed`, not a raised `RuntimeError`; a 5xx or transport error on GET `/manifest` or GET `/search-space` inside `run_experiment` is `status=failed`, not a raised `RuntimeError`; a 5xx or transport error on POST `/results` returns the original `ExperimentResult`, not a raised `RuntimeError`; constructor TimeoutError on POST `/results` also returns the original, not a raised `TimeoutError`; in-process `report_result` constructor TimeoutError also returns the original, not a raised `TimeoutError`; in-process `report_result` HostError also returns the original, not a raised `HostError`; in-process `report_result` RuntimeError (4xx analog) also returns the original, not a raised `RuntimeError`; an inner adapter exception on POST `/results` is 200 original result, not HTTP 500; reported cost_actual over budget is an operational finding ·
L3 ✓ every route produces lineage-traced findings · L4 ✓ all memory
project-local · L5 ✓ no new host demands.
