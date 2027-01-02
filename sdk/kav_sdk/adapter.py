"""Host Adapter v0.1 — in-process projection of the four adapter operations.

The JSON Schemas in contracts/ remain canonical (ADR-003, D-008, D-009).
This module is the Python library transport: attach a host, drain issued
specs, ingest host-reported results. HTTP/OpenAPI lives in `kav_sdk.http`
(D-026). Event-driven dispatch (D-030) starts host runs without blocking
the control plane. Declared wall time is honored as `status=timeout` (D-039).
Reported `cost_actual` over the declared budget is an operational finding
on ingest (D-041); KAV does not rewrite the host status. Omitted spec
budget dimensions inherit the manifest ceiling at issue and again before
the host run (D-042) so the host receives a bounded spec. HTTP
`run_experiment` inherits omitted budget from the host manifest
(D-044), rejects declared budget over the host ceiling before POST
(D-049), validates the spec against the host search space before POST
(D-050), maps a server 400 Law 2 error to `SpecValidationError`
(D-051), and uses the filled wall time as the socket timeout (D-043);
the HTTP server inherits omitted budget (D-045), rejects declared
budget over the host ceiling (D-046), runs full search-space
validation (D-047), honors filled wall time as a timeout
result (D-048), and maps an inner adapter exception to a failed
result (D-052) before waiting on the inner adapter; the HTTP
client maps a 5xx or transport error on that POST to the same
failed grain (D-053), the same mapping on GET `/manifest`
and GET `/search-space` inside `run_experiment` (D-054), and
POST `/results` 5xx / transport to the original result (D-055)
and constructor `TimeoutError` on that POST to the original too
(D-062); in-process `HostRunner.report_result` constructor
`TimeoutError` also returns the original (D-063),
in-process `HostError` on that call does too (D-064), and
in-process `RuntimeError` (4xx analog) does too (D-065),
and in-process `ValueError` does too (D-066),
and in-process `TypeError` does too (D-067),
and in-process `OSError` does too (D-068),
and in-process `AttributeError` does too (D-069),
and in-process `KeyError` does too (D-070),
and in-process `IndexError` does too (D-071),
and in-process `NameError` does too (D-072),
and in-process `ImportError` does too (D-073),
and in-process `SyntaxError` does too (D-074),
and in-process `MemoryError` does too (D-075); an inner
adapter exception on POST `/results` also
returns the original result (D-056); GET `/manifest` and
GET `/search-space` inner adapter exceptions return 503
`host_error` (D-057); direct `manifest()` / `search_space()` map
5xx / transport to `HostError` (D-058) and constructor
`TimeoutError` to the same `HostError` (D-061);
`HostRunner.attach` maps that `HostError` or an in-process
constructor `TimeoutError` to `False` without inventing a
`ProjectManifest` / `SearchSpace` (D-059 / D-060);
dimensions omitted on both stay unbounded
on the experiment POST.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Protocol, runtime_checkable

from kav_sdk.memory import ProjectMemory
from kav_sdk.models import (
    ErrorInfo,
    Evidence,
    ExperimentResult,
    ExperimentSpec,
    ProjectManifest,
    ResultStatus,
    SearchSpace,
    inherit_spec_budget,
)
from kav_sdk.tools import make_kav_tools


class HostError(RuntimeError):
    """First-class host/transport failure (D-058 / D-061 / D-064 / D-013).

    GET `/manifest` and GET `/search-space` have no `ExperimentResult`
    envelope. D-057 already maps a server inner exception to 503
    `host_error`. Direct client calls raise this so a caller can
    distinguish a host failure — including constructor timeout
    (D-061) — from other HTTP errors without inventing a metric
    (Law 1). `HostRunner.attach` maps it — and an in-process
    constructor `TimeoutError` — to `False` rather than inventing a
    `ProjectManifest` / `SearchSpace` (D-059 / D-060). In-process
    `HostRunner` maps `report_result` `HostError` to the original
    `ExperimentResult` (D-064 / Law 1) so a completing measurement
    is not rewritten as `host_error`. In-process `RuntimeError`
    (4xx analog) also returns the original (D-065). In-process
    `ValueError` also returns the original (D-066). In-process
    `TypeError` also returns the original (D-067). In-process
    `OSError` also returns the original (D-068). In-process
    `AttributeError` also returns the original (D-069). In-process
    `KeyError` also returns the original (D-070). In-process
    `IndexError` also returns the original (D-071). In-process
    `NameError` also returns the original (D-072). In-process
    `ImportError` also returns the original (D-073). In-process
    `SyntaxError` also returns the original (D-074). In-process
    `MemoryError` also returns the original (D-075). Direct
    `report_result()` still raises. `SystemError` still raises.
    """

    def __init__(self, message: str, *, code: str = "host_error") -> None:
        super().__init__(message)
        self.code = code


@runtime_checkable
class HostAdapter(Protocol):
    """Four host-facing operations (D-009)."""

    def manifest(self) -> ProjectManifest:
        """Register the project objective, budget ceiling, and evaluator ownership."""

    def search_space(self) -> SearchSpace:
        """Declare the bounded, typed parameter space and defaults."""

    def run_experiment(self, spec: ExperimentSpec) -> ExperimentResult:
        """Execute one validated spec. KAV never touches the evaluator (Law 1)."""

    def report_result(self, result: ExperimentResult) -> ExperimentResult:
        """Return the host's honest measurement as-is (failures included)."""


class SimulatedHost:
    """Deterministic in-process host for tests, walkthrough, and live demo.

    `evaluate` maps the resolved parameter dict (defaults + spec changes) to
    either a metric float or a full `ExperimentResult`. Exceptions become
    failed results with an error explanation.
    """

    def __init__(
        self,
        manifest: ProjectManifest,
        search_space: SearchSpace,
        evaluate: Callable[[Mapping[str, Any]], float | ExperimentResult],
    ) -> None:
        self._manifest = manifest
        self._search_space = search_space
        self._evaluate = evaluate

    def manifest(self) -> ProjectManifest:
        return self._manifest

    def search_space(self) -> SearchSpace:
        return self._search_space

    def run_experiment(self, spec: ExperimentSpec) -> ExperimentResult:
        params: dict[str, Any] = dict(self._search_space.defaults)
        for change in spec.changes:
            params[change.parameter] = change.value
        try:
            out = self._evaluate(params)
        except Exception as exc:
            return ExperimentResult(
                experiment_id=spec.experiment_id,
                status=ResultStatus.failed,
                error=ErrorInfo(code="host_error", message=str(exc)[:500]),
            )
        if isinstance(out, ExperimentResult):
            if out.experiment_id != spec.experiment_id:
                raise ValueError("host result experiment_id must match the spec")
            return out
        return ExperimentResult(
            experiment_id=spec.experiment_id,
            status=ResultStatus.completed,
            evidence=Evidence(metric_value=float(out)),
        )

    def report_result(self, result: ExperimentResult) -> ExperimentResult:
        return result


class HostRunner:
    """Attaches a HostAdapter and drains pending specs into memory."""

    def __init__(self, memory: ProjectMemory, adapter: HostAdapter) -> None:
        self.memory = memory
        self.adapter = adapter
        self._ingest = {t.__name__: t for t in make_kav_tools(memory)}["ingest_result"]
        self._futures: dict[str, Future[Any]] = {}
        self._pool: ThreadPoolExecutor | None = None

    def attach(self) -> bool:
        """Copy host declarations into project memory (adapter's job, not the agent's).

        `save_manifest` also seeds promotion_policy, desk_policy,
        execution_policy.max_inflight, and circuit_policy.threshold from
        optional `manifest.policy` (D-032 / D-033 / D-034 / D-035 / D-036 /
        D-037 / D-038). Omitted policy is manual; omitted `min_delta` /
        `confirmations` / `desk` / `k` / `rejuvenation_every` /
        `plateau_window` / `digest_cap` / `max_inflight` / `circuit_breaker`
        keep project-local tunables.

        Returns True when both declarations were saved. A `HostError` or
        constructor `TimeoutError` on either GET is a host failure with
        no `ProjectManifest` / `SearchSpace` envelope — attach returns
        False and writes neither (D-059 / D-060 / Law 1). HTTP
        `manifest()` / `search_space()` raise `HostError` on 5xx /
        transport (D-058) and on constructor `TimeoutError` (D-061);
        constructor timeout is not declared wall time. In-process
        adapters may still raise `TimeoutError`. GET 4xx still raises.
        """
        try:
            declared = self.adapter.manifest()
            space = self.adapter.search_space()
        except (HostError, TimeoutError):
            return False
        self.memory.save_manifest(declared)
        self.memory.save_search_space(space)
        return True

    def dispatch_pending(self) -> int:
        """Start queued specs up to max_inflight without waiting (D-030).

        Returns how many host runs were started. The agent may issue more
        specs while these execute. Ingest happens in `collect_finished`.
        Halted strategies start nothing.
        """
        if self.memory.is_halted():
            return 0
        room = self.memory.get_execution_policy()["max_inflight"] - len(
            self.memory.inflight_specs()
        )
        started = 0
        for spec in self.memory.pending_specs():
            if room <= 0 or self.memory.is_halted():
                break
            self.memory.mark_started(spec.experiment_id)
            self._futures[spec.experiment_id] = self._executor().submit(
                self._run_one, spec
            )
            started += 1
            room -= 1
        return started

    def collect_finished(self, timeout: float | None = 0) -> int:
        """Ingest completed host runs on the control-plane thread. Returns count.

        `timeout=0` polls already-done futures. `timeout=None` waits for every
        in-flight future. A positive timeout waits that many seconds then
        ingests whatever finished. Halt still blocks further dispatch; already
        started runs are ingested as they complete.
        """
        if not self._futures:
            return 0
        if timeout is None:
            wait(list(self._futures.values()))
        elif timeout > 0:
            wait(list(self._futures.values()), timeout=timeout)
        n = 0
        for eid, fut in list(self._futures.items()):
            if not fut.done():
                continue
            reported = fut.result()
            del self._futures[eid]
            self._ingest(reported.model_dump_json())
            n += 1
        return n

    def drain_pending(self) -> int:
        """Run pending specs FIFO; ingest each host-reported result. Returns count.

        Sequential path (D-025): used by walkthrough/live convenience and halt
        tests. Stops without running further specs once the circuit breaker has
        halted the strategy (D-027). Already-ingested results stay recorded.
        Also waits for any async in-flight runs started via `dispatch_pending`.
        Honors declared wall time the same way as `_run_one` (D-039).
        """
        n = self.collect_finished(timeout=None)
        for spec in self.memory.pending_specs():
            if self.memory.is_halted():
                break
            reported = self._run_one(spec)
            self._ingest(reported.model_dump_json())
            n += 1
        return n

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=False)
            self._pool = None

    def _executor(self) -> ThreadPoolExecutor:
        if self._pool is None:
            workers = self.memory.get_execution_policy()["max_inflight"]
            self._pool = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="kav-host"
            )
        return self._pool

    def _run_one(self, spec: ExperimentSpec) -> ExperimentResult:
        """Invoke the host; honor declared wall time as a timeout result (D-039).

        Wall seconds come from the spec budget, else the manifest ceiling.
        Omitted wall time stays unbounded (existing specs keep working).
        On timeout KAV records `status=timeout` and frees the in-flight slot.
        The host thread may still finish — KAV does not kill the evaluator
        (Law 1); it stops waiting (Law 2).
        """
        wall = self._wall_seconds(spec)
        if wall is None:
            return self._invoke_host(spec)
        result: ExperimentResult | None = None
        error: BaseException | None = None
        done = threading.Event()

        def work() -> None:
            nonlocal result, error
            try:
                result = self._invoke_host(spec)
            except BaseException as exc:
                error = exc
            finally:
                done.set()

        threading.Thread(
            target=work, name=f"kav-host-{spec.experiment_id}", daemon=True
        ).start()
        if done.wait(timeout=wall):
            if error is not None:
                raise error
            assert result is not None
            return result
        return ExperimentResult(
            experiment_id=spec.experiment_id,
            status=ResultStatus.timeout,
            error=ErrorInfo(
                code="wall_time_exceeded",
                message=(
                    f"host run exceeded declared max_wall_time_seconds={wall}"
                ),
            ),
        )

    def _invoke_host(self, spec: ExperimentSpec) -> ExperimentResult:
        """Run then report; timeout / HostError / RuntimeError / ValueError / TypeError / OSError / AttributeError / KeyError / IndexError / NameError / ImportError / SyntaxError / MemoryError keeps original.

        HostRunner always calls `report_result` after `run_experiment`.
        Constructor timeout is not declared wall time (D-043) — KAV
        does not rewrite a completed metric as `status=timeout` or
        `host_error` (Law 1). HTTP `report_result` already returns
        the original on constructor `TimeoutError` (D-062) and on
        5xx / transport (D-055). In-process constructor `TimeoutError`
        returns the original (D-063); in-process `HostError` does too
        (D-064); in-process `RuntimeError` (4xx analog) does too
        (D-065); in-process `ValueError` does too (D-066);
        in-process `TypeError` does too (D-067); in-process
        `OSError` does too (D-068); in-process `AttributeError`
        does too (D-069); in-process `KeyError`
        does too (D-070); in-process `IndexError`
        does too (D-071); in-process `NameError`
        does too (D-072); in-process `ImportError`
        does too (D-073); in-process `SyntaxError`
        does too (D-074); in-process `MemoryError`
        does too (D-075). Direct
        in-process `report_result()` still raises. `SystemError`
        still raises. Completing reports still return the reported result.
        """
        manifest = self.memory.get_manifest()
        if manifest is not None:
            spec = inherit_spec_budget(spec, manifest)
        raw = self.adapter.run_experiment(spec)
        try:
            return self.adapter.report_result(raw)
        except TimeoutError:
            return raw
        except RuntimeError:
            return raw
        except ValueError:
            return raw
        except TypeError:
            return raw
        except OSError:
            return raw
        except AttributeError:
            return raw
        except KeyError:
            return raw
        except IndexError:
            return raw
        except NameError:
            return raw
        except ImportError:
            return raw
        except SyntaxError:
            return raw
        except MemoryError:
            return raw

    def _wall_seconds(self, spec: ExperimentSpec) -> int | None:
        if spec.budget.max_wall_time_seconds is not None:
            return spec.budget.max_wall_time_seconds
        manifest = self.memory.get_manifest()
        if manifest is None:
            return None
        return manifest.constraints.max_budget_per_experiment.max_wall_time_seconds
