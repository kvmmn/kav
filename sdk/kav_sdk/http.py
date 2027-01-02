"""HTTP/OpenAPI v0.1 projection of the four adapter operations (D-026).

Stdlib only. Payload JSON Schemas in contracts/ remain canonical (ADR-003).
`HttpHostAdapter.run_experiment` inherits omitted spec budget from the
host manifest (D-044), rejects a declared spec budget that exceeds
the host ceiling before POST (D-049 / Law 2), validates the spec
against the host search space before POST (D-050 / Law 2), maps a
server 400 `search_space_violation` / `budget_exceeded` to
`SpecValidationError` (D-051 / Law 2), and uses the filled wall time
as the HTTP timeout (D-043). The HTTP server applies the same inherit
on POST /experiments (D-045) so a caller that skipped the KAV client
still sends a bounded spec to the evaluator, rejects a declared spec
budget that exceeds the host ceiling (D-046 / Law 2), runs full
search-space validation (D-047 / Law 2), honors filled wall time
as a timeout result (D-048 / Law 2), and maps an inner adapter
exception to a first-class `failed` result (D-052 / D-013) before
the inner adapter is waited on. The HTTP client maps a 5xx or
transport error on the experiment POST to the same failed grain
(D-053 / D-013), and the same mapping on GET `/manifest` and
GET `/search-space` inside `run_experiment` (D-054 / D-013), so a
non-KAV 500 host still presents a first-class `ExperimentResult` to
HostRunner before the POST is sent. POST `/results` 5xx /
transport returns the original result (D-055 / Law 1) so
HostRunner still ingests after a completed run, and constructor
`TimeoutError` on that POST returns the original too (D-062 /
Law 1) — constructor timeout is not declared wall time.
In-process `HostRunner` maps the same constructor timeout on
`report_result` to the original (D-063 / Law 1), in-process
`HostError` on that call does too (D-064 / Law 1),
in-process `RuntimeError` (4xx analog) does too (D-065 / Law 1),
and in-process `ValueError` does too (D-066 / Law 1),
and in-process `TypeError` does too (D-067 / Law 1),
and in-process `OSError` does too (D-068 / Law 1),
and in-process `AttributeError` does too (D-069 / Law 1),
and in-process `KeyError` does too (D-070 / Law 1),
and in-process `IndexError` does too (D-071 / Law 1),
and in-process `NameError` does too (D-072 / Law 1),
and in-process `ImportError` does too (D-073 / Law 1),
and in-process `SyntaxError` does too (D-074 / Law 1),
and in-process `MemoryError` does too (D-075 / Law 1). An inner
adapter exception on POST `/results` also returns the original
result (D-056 / Law 1) instead of HTTP 500. GET `/manifest` and
GET `/search-space` map an inner adapter exception to 503
`host_error` (D-057 / D-013) instead of an uncaught HTTP 500.
Direct `manifest()` / `search_space()` map 5xx / transport to
`HostError` (`code=host_error`) (D-058 / D-013) instead of a
generic `RuntimeError`, and constructor `TimeoutError` on those
GETs to the same `HostError` (D-061 / D-013) — constructor
timeout is not declared wall time. `HostRunner.attach` maps that
`HostError` or an in-process constructor `TimeoutError` to
`False` without inventing a `ProjectManifest` / `SearchSpace`
(D-059 / D-060 / Law 1).
Unknown, frozen, or
out-of-domain changes — and project_id mismatch — raise on the client
and return 400 on the server. Other 4xx stay `RuntimeError`.
Dimensions omitted on both stay unbounded. Other operations keep
the constructor timeout.
"""
from __future__ import annotations

import json
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from kav_sdk.adapter import HostAdapter, HostError
from kav_sdk.models import (
    ErrorInfo,
    ExperimentResult,
    ExperimentSpec,
    ProjectManifest,
    ResultStatus,
    SearchSpace,
    SpecValidationError,
    inherit_spec_budget,
    validate_spec_against_project,
)

_UNSET = object()

_OPENAPI_NAME = "adapter-http.openapi.json"
_CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts"


def load_openapi() -> dict[str, Any]:
    """Load the committed OpenAPI document; fall back to a path-only stub."""
    path = _CONTRACTS_DIR / _OPENAPI_NAME
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "openapi": "3.0.3",
        "info": {"title": "KAV Host Adapter HTTP", "version": "0.1"},
        "paths": {
            "/v0.1/manifest": {"get": {}},
            "/v0.1/search-space": {"get": {}},
            "/v0.1/experiments": {"post": {}},
            "/v0.1/results": {"post": {}},
            "/v0.1/openapi.json": {"get": {}},
        },
    }


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, default=str).encode("utf-8")


def _spec_error_code(exc: BaseException) -> str:
    """Map Law 2 validation failures to HTTP error codes (D-046 / D-047)."""
    if isinstance(exc, SpecValidationError) and "budget exceeds" in str(exc):
        return "budget_exceeded"
    return "search_space_violation"


def _failed_host_result(spec: ExperimentSpec, exc: BaseException) -> ExperimentResult:
    """Map a host/transport exception to a first-class failed result (D-052 / D-053 / D-054)."""
    return ExperimentResult(
        experiment_id=spec.experiment_id,
        status=ResultStatus.failed,
        error=ErrorInfo(code="host_error", message=str(exc)[:500]),
    )


def _is_http_5xx(exc: RuntimeError) -> bool:
    """True when `_request` raised for an HTTP 5xx (GET or experiment POST)."""
    return str(exc).startswith("HTTP 5")


def _docs_client_error(exc: BaseException) -> HostError:
    """Wrap a 5xx / transport / constructor timeout as HostError (D-058 / D-061)."""
    if isinstance(exc, HostError):
        return exc
    return HostError(str(exc)[:500])


def _invoke_inner_adapter(
    adapter: HostAdapter, spec: ExperimentSpec
) -> ExperimentResult:
    """Run the inner adapter; Law 2 raises, other exceptions become failed.

    `SpecValidationError` still propagates so POST `/experiments` can
    return 400 (D-047). Any other `Exception` is a host failure, not an
    HTTP 500 — D-013 failures are first-class `ExperimentResult`s (D-052).
    """
    try:
        return adapter.run_experiment(spec)
    except SpecValidationError:
        raise
    except Exception as exc:
        return _failed_host_result(spec, exc)


def _docs_host_error(exc: BaseException) -> dict[str, Any]:
    """JSON body for GET docs host failure (D-057 / D-013)."""
    return {"error": {"code": "host_error", "message": str(exc)[:500]}}


def _invoke_inner_docs(adapter: HostAdapter, which: str) -> Any:
    """Return the docs payload; host exceptions stay for D-057 mapping.

    GET `/manifest` and GET `/search-space` have no `ExperimentResult`
    envelope. The handler maps a raised exception to 503 `host_error`
    so KAV does not present an uncaught HTTP 500 (D-057 / D-013).
    """
    if which == "manifest":
        return adapter.manifest().model_dump(mode="json")
    return adapter.search_space().model_dump(mode="json")


def _invoke_inner_report(
    adapter: HostAdapter, result: ExperimentResult
) -> ExperimentResult:
    """Echo the original result if inner report_result raises (D-056 / Law 1).

    POST `/results` acknowledges a measurement that already exists. An
    inner adapter exception must not become HTTP 500 and must not
    rewrite a completed metric as `host_error`.
    """
    try:
        return adapter.report_result(result)
    except Exception:
        return result


def _run_experiment_honoring_wall(
    adapter: HostAdapter, spec: ExperimentSpec
) -> ExperimentResult:
    """Wait for the inner adapter up to filled wall time (D-048 / D-039).

    Omitted wall time stays unbounded. On timeout KAV returns
    `status=timeout` with `error.code=wall_time_exceeded` and does not
    kill the evaluator thread (Law 1); it stops waiting (Law 2). Inner
    adapter exceptions become `status=failed` (D-052) except Law 2
    `SpecValidationError`, which still raises.
    """
    wall = spec.budget.max_wall_time_seconds
    if wall is None:
        return _invoke_inner_adapter(adapter, spec)
    result: ExperimentResult | None = None
    error: BaseException | None = None
    done = Event()

    def work() -> None:
        nonlocal result, error
        try:
            result = _invoke_inner_adapter(adapter, spec)
        except BaseException as exc:
            error = exc
        finally:
            done.set()

    Thread(
        target=work, name=f"kav-http-host-{spec.experiment_id}", daemon=True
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
                f"HTTP server run exceeded declared max_wall_time_seconds={wall}"
            ),
        ),
    )


def make_handler(adapter: HostAdapter) -> type[BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler class bound to one HostAdapter."""
    openapi = load_openapi()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _send(self, status: int, payload: Any) -> None:
            body = _json_bytes(payload)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Any:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""
            if not raw:
                raise ValueError("empty body")
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802 — http.server API
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/v0.1/manifest":
                try:
                    self._send(200, _invoke_inner_docs(adapter, "manifest"))
                except Exception as exc:
                    self._send(503, _docs_host_error(exc))
                return
            if path == "/v0.1/search-space":
                try:
                    self._send(200, _invoke_inner_docs(adapter, "search-space"))
                except Exception as exc:
                    self._send(503, _docs_host_error(exc))
                return
            if path == "/v0.1/openapi.json":
                self._send(200, openapi)
                return
            self._send(404, {"error": {"code": "not_found", "message": path}})

        def do_POST(self) -> None:  # noqa: N802 — http.server API
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                data = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(400, {"error": {"code": "invalid_json", "message": str(exc)[:500]}})
                return
            if path == "/v0.1/experiments":
                try:
                    spec = ExperimentSpec.model_validate(data)
                except ValidationError as exc:
                    self._send(400, {"error": {"code": "invalid_spec", "message": str(exc)[:500]}})
                    return
                try:
                    validate_spec_against_project(
                        spec, adapter.search_space(), adapter.manifest()
                    )
                except (SpecValidationError, KeyError) as exc:
                    self._send(
                        400,
                        {
                            "error": {
                                "code": _spec_error_code(exc),
                                "message": str(exc)[:500],
                            }
                        },
                    )
                    return
                filled = inherit_spec_budget(spec, adapter.manifest())
                try:
                    result = _run_experiment_honoring_wall(adapter, filled)
                except SpecValidationError as exc:
                    self._send(
                        400,
                        {
                            "error": {
                                "code": _spec_error_code(exc),
                                "message": str(exc)[:500],
                            }
                        },
                    )
                    return
                self._send(200, result.model_dump(mode="json"))
                return
            if path == "/v0.1/results":
                try:
                    result = ExperimentResult.model_validate(data)
                except ValidationError as exc:
                    self._send(400, {"error": {"code": "invalid_result", "message": str(exc)[:500]}})
                    return
                reported = _invoke_inner_report(adapter, result)
                self._send(200, reported.model_dump(mode="json"))
                return
            self._send(404, {"error": {"code": "not_found", "message": path}})

    return Handler


class AdapterServer:
    """Threading HTTP server wrapping a HostAdapter. Use as a context manager in tests."""

    def __init__(self, adapter: HostAdapter, host: str = "127.0.0.1", port: int = 0) -> None:
        self._httpd = ThreadingHTTPServer((host, port), make_handler(adapter))
        self._thread: Thread | None = None

    @property
    def base_url(self) -> str:
        h, p = self._httpd.server_address[:2]
        return f"http://{h}:{p}"

    def start(self) -> "AdapterServer":
        self._thread = Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def __enter__(self) -> "AdapterServer":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


class HttpHostAdapter:
    """HostAdapter client over the v0.1 HTTP projection."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        parsed = urlparse(base_url)
        if parsed.hostname is None:
            raise ValueError("base_url must include a host")
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float | None | object = _UNSET,
    ) -> Any:
        payload = _json_bytes(body) if body is not None else None
        conn_timeout = self._timeout if timeout is _UNSET else timeout
        conn = HTTPConnection(self._host, self._port, timeout=conn_timeout)
        try:
            headers = {"Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            data = json.loads(raw) if raw else {}
            if resp.status >= 400:
                err = data.get("error") if isinstance(data, dict) else None
                msg = err.get("message") if isinstance(err, dict) else raw[:500]
                code = err.get("code") if isinstance(err, dict) else None
                if resp.status == 400 and code in (
                    "search_space_violation",
                    "budget_exceeded",
                ):
                    raise SpecValidationError(msg or code)
                raise RuntimeError(f"HTTP {resp.status}: {msg}")
            return data
        finally:
            conn.close()

    def _docs_get(self, path: str, model: type[ProjectManifest] | type[SearchSpace]) -> Any:
        """GET a docs payload; 5xx / transport / constructor timeout is HostError.

        Constructor `TimeoutError` is an `OSError`. Mapping it here (D-061)
        keeps constructor timeout distinct from declared wall time (D-043):
        these GETs have no `ExperimentResult` envelope, so KAV raises
        `HostError` instead of leaking `TimeoutError` or inventing a
        `status=timeout` result.
        """
        try:
            return model.model_validate(self._request("GET", path))
        except SpecValidationError:
            raise
        except RuntimeError as exc:
            if not _is_http_5xx(exc):
                raise
            raise _docs_client_error(exc) from exc
        except (OSError, HTTPException) as exc:
            raise _docs_client_error(exc) from exc

    def manifest(self) -> ProjectManifest:
        """GET `/v0.1/manifest`; 5xx / transport / timeout raises HostError (D-058 / D-061)."""
        return self._docs_get("/v0.1/manifest", ProjectManifest)

    def search_space(self) -> SearchSpace:
        """GET `/v0.1/search-space`; 5xx / transport / timeout raises HostError (D-058 / D-061)."""
        return self._docs_get("/v0.1/search-space", SearchSpace)

    def run_experiment(self, spec: ExperimentSpec) -> ExperimentResult:
        """POST the spec; reject over-ceiling, validate space, inherit, honor wall.

        GET the host manifest and search space. `validate_spec_against_project`
        raises `SpecValidationError` for unknown, frozen, out-of-domain, or
        duplicate changes, `project_id` mismatch, and declared budget over
        the host ceiling (D-050 / D-049 / D-047 / D-046 / Law 2). The
        experiment POST is not sent. If the POST still returns 400
        `search_space_violation` or `budget_exceeded` (stale client
        snapshot, or a caller that skipped the local gate), raise
        `SpecValidationError` rather than `RuntimeError` (D-051). Other
        4xx stay `RuntimeError`. A 5xx or transport error on this POST
        returns `status=failed` / `error.code=host_error` (D-053 / D-013)
        so HostRunner still ingests a first-class result. The same
        mapping applies to GET `/manifest` and GET `/search-space`
        inside this call (D-054 / D-013) so a 500 host still presents
        a first-class result before POST. Direct `manifest()` /
        `search_space()` raise `HostError` on 5xx / transport
        (D-058) and on constructor `TimeoutError` (D-061) — that
        timeout is not declared wall time. `HostRunner.attach` maps
        that `HostError` or an in-process constructor `TimeoutError`
        to `False` (D-059 / D-060). POST `/results` 5xx / transport
        returns the original result (D-055); constructor
        `TimeoutError` on that POST also returns the original
        (D-062). In-process `HostRunner` maps the same constructor
        timeout on `report_result` to the original (D-063),
        in-process `HostError` on that call does too (D-064),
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
        and in-process `MemoryError` does too (D-075). An inner
        adapter exception on POST `/results` also
        returns the original (D-056). GET `/manifest` and
        GET `/search-space` inner adapter exceptions return 503
        `host_error` (D-057). A docs GET timeout inside this call
        maps to `status=failed` / `error.code=host_error` via
        `HostError` (D-054 / D-061), not `status=timeout`. Omitted
        dimensions still inherit
        onto the posted spec (D-044 / D-042). Filled
        `max_wall_time_seconds` is the socket timeout (D-043).
        Dimensions omitted on both stay unbounded — the constructor
        timeout does not apply to the experiment POST. Manifest /
        search-space / report keep that constructor timeout. On socket
        timeout of the POST, KAV returns `status=timeout` and does not
        kill the host evaluator (Law 1); it stops waiting (Law 2).
        """
        try:
            manifest = self.manifest()
            space = self.search_space()
        except SpecValidationError:
            raise
        except HostError as exc:
            return _failed_host_result(spec, exc)
        except RuntimeError as exc:
            if not _is_http_5xx(exc):
                raise
            return _failed_host_result(spec, exc)
        except (OSError, HTTPException) as exc:
            return _failed_host_result(spec, exc)
        try:
            validate_spec_against_project(spec, space, manifest)
        except KeyError as exc:
            raise SpecValidationError(str(exc)) from exc
        posted = inherit_spec_budget(spec, manifest)
        wall = posted.budget.max_wall_time_seconds
        try:
            return ExperimentResult.model_validate(
                self._request(
                    "POST",
                    "/v0.1/experiments",
                    posted.model_dump(mode="json"),
                    timeout=wall,
                )
            )
        except TimeoutError:
            return ExperimentResult(
                experiment_id=spec.experiment_id,
                status=ResultStatus.timeout,
                error=ErrorInfo(
                    code="wall_time_exceeded",
                    message=(
                        f"HTTP run exceeded declared max_wall_time_seconds={wall}"
                        if wall is not None
                        else "HTTP run timed out with no declared wall time"
                    ),
                ),
            )
        except SpecValidationError:
            raise
        except RuntimeError as exc:
            if not _is_http_5xx(exc):
                raise
            return _failed_host_result(spec, exc)
        except (OSError, HTTPException) as exc:
            return _failed_host_result(spec, exc)

    def report_result(self, result: ExperimentResult) -> ExperimentResult:
        """POST the result; 5xx / transport / timeout returns original (D-055 / D-062 / D-063 / D-064 / D-065 / D-066 / D-067 / D-068 / D-069 / D-070 / D-071 / D-072 / D-073 / D-074 / D-075).

        HostRunner always calls this after `run_experiment`. A 5xx,
        `OSError` / `HTTPException`, or constructor `TimeoutError`
        must not drop a completed measurement (Law 1). Constructor
        timeout is not declared wall time (D-043) — KAV does not
        rewrite the metric as `status=timeout`. Direct `manifest()` /
        `search_space()` raise `HostError` on 5xx / transport
        (D-058) and on constructor `TimeoutError` (D-061).
        `HostRunner.attach` maps that `HostError` or an in-process
        constructor `TimeoutError` to `False` (D-059 / D-060). GET
        docs inner exceptions return 503 `host_error` (D-057).
        4xx stays `RuntimeError`.
        """
        try:
            return ExperimentResult.model_validate(
                self._request(
                    "POST", "/v0.1/results", result.model_dump(mode="json")
                )
            )
        except TimeoutError:
            return result
        except SpecValidationError:
            raise
        except RuntimeError as exc:
            if not _is_http_5xx(exc):
                raise
            return result
        except (OSError, HTTPException):
            return result
