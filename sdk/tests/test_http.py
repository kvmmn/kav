"""Tests for HTTP/OpenAPI adapter projection (D-026, D-043–D-063)."""
import time

import pytest

from kav_sdk import (
    Budget, Change, Constraints, Domain, EvaluatorDecl, ExperimentResult,
    ExperimentSpec, Evidence, Objective, Parameter, ProjectManifest, SearchSpace,
    SpecValidationError,
)
from kav_sdk.adapter import HostAdapter, HostRunner, SimulatedHost
from kav_sdk.http import AdapterServer, HostError, HttpHostAdapter, load_openapi
from kav_sdk.memory import ProjectMemory
from kav_sdk.tools import make_kav_tools


@pytest.fixture()
def mem(tmp_path):
    m = ProjectMemory(tmp_path, "numerai-demo")
    yield m
    m.close()


def manifest():
    return ProjectManifest(
        project_id="numerai-demo", name="Demo",
        objective=Objective(metric="correlation", direction="maximize", baseline=0.021),
        constraints=Constraints(max_budget_per_experiment={"max_compute_hours": 2}),
        evaluator=EvaluatorDecl(owned_by="host"),
    )


def space():
    return SearchSpace(
        project_id="numerai-demo",
        parameters=[Parameter(name="lr", type="number",
                              domain=Domain(kind="range", min=0.001, max=0.1))],
        defaults={"lr": 0.01},
    )


def spec(eid="exp-http01", lr=0.02):
    return ExperimentSpec(
        experiment_id=eid, project_id="numerai-demo", hypothesis_id="hyp-http01",
        changes=[Change(parameter="lr", value=lr)],
        reproducibility={"seed": 42},
    )


def true_metric(params):
    lr = params["lr"]
    return 0.021 + 0.9 * lr - 15.0 * (lr - 0.03) ** 2


def test_openapi_names_the_four_operations():
    doc = load_openapi()
    assert doc["openapi"].startswith("3.0")
    assert doc["info"]["version"] == "0.1"
    paths = doc["paths"]
    assert "get" in paths["/v0.1/manifest"]
    assert "get" in paths["/v0.1/search-space"]
    assert "post" in paths["/v0.1/experiments"]
    assert "post" in paths["/v0.1/results"]
    exp_ref = paths["/v0.1/experiments"]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert exp_ref.endswith("experiment-spec.schema.json")


def test_http_host_satisfies_protocol():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        assert isinstance(remote, HostAdapter)
        assert remote.manifest().name == "Demo"
        assert remote.search_space().defaults == {"lr": 0.01}


def test_http_run_and_report_roundtrip():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec())
        assert result.status.value == "completed"
        assert result.evidence.metric_value == pytest.approx(true_metric({"lr": 0.02}))
        echoed = remote.report_result(result)
        assert echoed.experiment_id == result.experiment_id


def test_http_openapi_endpoint_served():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        from http.client import HTTPConnection
        from urllib.parse import urlparse
        parsed = urlparse(srv.base_url)
        conn = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/v0.1/openapi.json")
        resp = conn.getresponse()
        assert resp.status == 200
        body = resp.read().decode("utf-8")
        conn.close()
        assert "/v0.1/experiments" in body


def test_http_invalid_spec_is_400():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        from http.client import HTTPConnection
        from urllib.parse import urlparse
        parsed = urlparse(srv.base_url)
        conn = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request(
            "POST", "/v0.1/experiments",
            body=b'{"not": "a spec"}',
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 400
        body = resp.read().decode("utf-8")
        conn.close()
        assert "invalid_spec" in body


def test_host_runner_drains_over_http(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        assert tools["issue_spec"](spec("exp-http10", lr=0.02).model_dump_json()).startswith("ISSUED")
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http10")
        assert row["status"] == "completed"
        assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
        assert mem.pending_specs() == []


def test_http_failed_run_is_ingested(mem):
    def boom(_params):
        raise RuntimeError("evaluator crashed")

    inner = SimulatedHost(manifest(), space(), boom)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec().model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http01")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []


def test_http_run_omitted_wall_ignores_constructor_timeout():
    def slow(_params):
        time.sleep(0.8)
        return true_metric({"lr": 0.02})

    inner = SimulatedHost(manifest(), space(), slow)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url, timeout=0.3)
        result = remote.run_experiment(spec("exp-http20"))
        assert result.status.value == "completed"
        assert result.evidence.metric_value == pytest.approx(true_metric({"lr": 0.02}))


def test_http_run_declared_wall_times_out():
    def hang(_params):
        time.sleep(30)
        return 0.5

    inner = SimulatedHost(_manifest_with_wall(30), space(), hang)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        bounded = spec("exp-http21").model_copy(
            update={"budget": Budget(max_wall_time_seconds=1)}
        )
        result = remote.run_experiment(bounded)
        assert result.status.value == "timeout"
        assert result.error is not None
        assert result.error.code == "wall_time_exceeded"


def test_http_run_declared_wall_still_completes_fast_host():
    inner = SimulatedHost(_manifest_with_wall(30), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url, timeout=0.3)
        bounded = spec("exp-http22").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5)}
        )
        result = remote.run_experiment(bounded)
        assert result.status.value == "completed"


def test_host_runner_http_omitted_wall_ignores_constructor_timeout(mem):
    def slow(_params):
        time.sleep(0.8)
        return true_metric({"lr": 0.02})

    inner = SimulatedHost(manifest(), space(), slow)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url, timeout=0.3))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        assert tools["issue_spec"](spec("exp-http23").model_dump_json()).startswith("ISSUED")
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http23")
        assert row["status"] == "completed"
        runner.close()


def _manifest_with_wall(seconds=1):
    return ProjectManifest(
        project_id="numerai-demo", name="Demo",
        objective=Objective(metric="correlation", direction="maximize", baseline=0.021),
        constraints=Constraints(
            max_budget_per_experiment={
                "max_compute_hours": 2,
                "max_wall_time_seconds": seconds,
            }
        ),
        evaluator=EvaluatorDecl(owned_by="host"),
    )


class _CaptureHost:
    """Wrap a HostAdapter and remember the spec the HTTP server received."""

    def __init__(self, inner):
        self.inner = inner
        self.posted = None

    def manifest(self):
        return self.inner.manifest()

    def search_space(self):
        return self.inner.search_space()

    def run_experiment(self, spec):
        self.posted = spec
        return self.inner.run_experiment(spec)

    def report_result(self, result):
        return self.inner.report_result(result)


def test_http_run_posts_inherited_budget():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http24"))
        assert result.status.value == "completed"
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 30
        assert capture.posted.budget.max_compute_hours == 2
        assert spec("exp-http24").budget.max_wall_time_seconds is None


def test_http_run_omitted_wall_uses_manifest_ceiling():
    def hang(_params):
        time.sleep(30)
        return 0.5

    inner = SimulatedHost(_manifest_with_wall(1), space(), hang)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http25"))
        assert result.status.value == "timeout"
        assert result.error is not None
        assert result.error.code == "wall_time_exceeded"


def test_http_run_declared_budget_over_ceiling_raises():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(1), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url, timeout=0.3)
        over = spec("exp-http26").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5)}
        )
        with pytest.raises(SpecValidationError, match="Law 2"):
            remote.run_experiment(over)
        assert capture.posted is None


def test_http_run_declared_budget_at_ceiling_posts():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        at = spec("exp-http27").model_copy(
            update={"budget": Budget(max_wall_time_seconds=30, max_compute_hours=2)}
        )
        result = remote.run_experiment(at)
        assert result.status.value == "completed"
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 30
        assert capture.posted.budget.max_compute_hours == 2


def test_http_run_declared_budget_uncapped_dimension_raises():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        over = spec("exp-http28").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5)}
        )
        with pytest.raises(SpecValidationError, match="Law 2"):
            remote.run_experiment(over)
        assert capture.posted is None


def test_http_run_rejects_unknown_parameter():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        bad = spec("exp-http60").model_copy(
            update={"changes": [Change(parameter="dropout", value=0.1)]}
        )
        with pytest.raises(SpecValidationError, match="unknown parameter"):
            remote.run_experiment(bad)
        assert capture.posted is None


def test_http_run_rejects_frozen_parameter():
    frozen = SearchSpace(
        project_id="numerai-demo",
        parameters=[Parameter(
            name="lr", type="number", mutable=False,
            domain=Domain(kind="range", min=0.001, max=0.1),
        )],
        defaults={"lr": 0.01},
    )
    capture = _CaptureHost(SimulatedHost(manifest(), frozen, true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        with pytest.raises(SpecValidationError, match="frozen"):
            remote.run_experiment(spec("exp-http61"))
        assert capture.posted is None


def test_http_run_rejects_out_of_domain_change():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        with pytest.raises(SpecValidationError, match="outside domain"):
            remote.run_experiment(spec("exp-http62", lr=0.5))
        assert capture.posted is None


def test_http_run_in_domain_change_still_posts():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http63", lr=0.02))
        assert result.status.value == "completed"
        assert capture.posted is not None
        assert capture.posted.changes[0].value == 0.02


def test_http_run_maps_stale_search_space_400_to_spec_error(monkeypatch):
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    stale = SearchSpace(
        project_id="numerai-demo",
        parameters=[
            Parameter(
                name="lr", type="number",
                domain=Domain(kind="range", min=0.001, max=0.1),
            ),
            Parameter(
                name="dropout", type="number",
                domain=Domain(kind="range", min=0.0, max=0.9),
            ),
        ],
        defaults={"lr": 0.01, "dropout": 0.1},
    )
    monkeypatch.setattr(HttpHostAdapter, "search_space", lambda self: stale)
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        bad = spec("exp-http70").model_copy(
            update={"changes": [Change(parameter="dropout", value=0.1)]}
        )
        with pytest.raises(SpecValidationError, match="unknown parameter"):
            remote.run_experiment(bad)
        assert capture.posted is None


def test_http_run_maps_stale_ceiling_400_to_spec_error(monkeypatch):
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(1), space(), true_metric))
    monkeypatch.setattr(
        HttpHostAdapter, "manifest", lambda self: _manifest_with_wall(30)
    )
    with AdapterServer(capture) as srv:
        remote = HttpHostAdapter(srv.base_url)
        over = spec("exp-http71").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5)}
        )
        with pytest.raises(SpecValidationError, match="Law 2"):
            remote.run_experiment(over)
        assert capture.posted is None


def test_http_client_other_4xx_stays_runtime_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        with pytest.raises(RuntimeError, match="HTTP 404"):
            remote._request("GET", "/v0.1/nope")


def _raw_post_spec(base_url, posted):
    from http.client import HTTPConnection
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.request(
        "POST",
        "/v0.1/experiments",
        body=posted.model_dump_json(),
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    status = resp.status
    body = resp.read().decode("utf-8")
    conn.close()
    return status, body


def test_http_server_posts_inherited_budget():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        status, _body = _raw_post_spec(srv.base_url, spec("exp-http30"))
        assert status == 200
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 30
        assert capture.posted.budget.max_compute_hours == 2
        assert spec("exp-http30").budget.max_wall_time_seconds is None


def test_http_server_declared_budget_stays():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        bounded = spec("exp-http31").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5, max_compute_hours=1)}
        )
        status, _body = _raw_post_spec(srv.base_url, bounded)
        assert status == 200
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 5
        assert capture.posted.budget.max_compute_hours == 1


def test_http_server_both_omitted_stay_unbounded():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        status, _body = _raw_post_spec(srv.base_url, spec("exp-http32"))
        assert status == 200
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds is None
        assert capture.posted.budget.max_compute_hours == 2


def test_http_server_rejects_declared_budget_over_ceiling():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        over = spec("exp-http33").model_copy(
            update={"budget": Budget(max_wall_time_seconds=60, max_compute_hours=9)}
        )
        status, body = _raw_post_spec(srv.base_url, over)
        assert status == 400
        assert "budget_exceeded" in body
        assert "Law 2" in body
        assert capture.posted is None


def test_http_server_declared_budget_at_ceiling_runs():
    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        at = spec("exp-http34").model_copy(
            update={"budget": Budget(max_wall_time_seconds=30, max_compute_hours=2)}
        )
        status, _body = _raw_post_spec(srv.base_url, at)
        assert status == 200
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 30
        assert capture.posted.budget.max_compute_hours == 2


def test_http_server_rejects_unknown_parameter():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        bad = spec("exp-http40").model_copy(
            update={"changes": [Change(parameter="dropout", value=0.1)]}
        )
        status, body = _raw_post_spec(srv.base_url, bad)
        assert status == 400
        assert "search_space_violation" in body
        assert "unknown parameter" in body
        assert capture.posted is None


def test_http_server_rejects_frozen_parameter():
    frozen = SearchSpace(
        project_id="numerai-demo",
        parameters=[Parameter(
            name="lr", type="number", mutable=False,
            domain=Domain(kind="range", min=0.001, max=0.1),
        )],
        defaults={"lr": 0.01},
    )
    capture = _CaptureHost(SimulatedHost(manifest(), frozen, true_metric))
    with AdapterServer(capture) as srv:
        status, body = _raw_post_spec(srv.base_url, spec("exp-http41"))
        assert status == 400
        assert "search_space_violation" in body
        assert "frozen" in body
        assert capture.posted is None


def test_http_server_rejects_out_of_domain_change():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        status, body = _raw_post_spec(srv.base_url, spec("exp-http42", lr=0.5))
        assert status == 400
        assert "search_space_violation" in body
        assert "outside domain" in body
        assert capture.posted is None


def test_http_server_in_domain_change_still_runs():
    capture = _CaptureHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(capture) as srv:
        status, _body = _raw_post_spec(srv.base_url, spec("exp-http43", lr=0.02))
        assert status == 200
        assert capture.posted is not None
        assert capture.posted.changes[0].value == 0.02


def test_http_server_declared_wall_times_out():
    import json

    def hang(_params):
        time.sleep(30)
        return 0.5

    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), hang))
    with AdapterServer(capture) as srv:
        bounded = spec("exp-http50").model_copy(
            update={"budget": Budget(max_wall_time_seconds=1, max_compute_hours=1)}
        )
        status, body = _raw_post_spec(srv.base_url, bounded)
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "timeout"
        assert payload["error"]["code"] == "wall_time_exceeded"
        assert capture.posted is not None


def test_http_server_inherited_wall_times_out():
    import json

    def hang(_params):
        time.sleep(30)
        return 0.5

    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(1), space(), hang))
    with AdapterServer(capture) as srv:
        status, body = _raw_post_spec(srv.base_url, spec("exp-http51"))
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "timeout"
        assert payload["error"]["code"] == "wall_time_exceeded"
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 1


def test_http_server_declared_wall_still_completes_fast_host():
    import json

    capture = _CaptureHost(SimulatedHost(_manifest_with_wall(30), space(), true_metric))
    with AdapterServer(capture) as srv:
        bounded = spec("exp-http52").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5, max_compute_hours=1)}
        )
        status, body = _raw_post_spec(srv.base_url, bounded)
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "completed"
        assert capture.posted is not None
        assert capture.posted.budget.max_wall_time_seconds == 5


class _RaisingHost:
    """HostAdapter whose run_experiment raises after recording the spec."""

    def __init__(self, inner, exc=None):
        self.inner = inner
        self.posted = None
        self.exc = exc if exc is not None else RuntimeError("evaluator exploded")

    def manifest(self):
        return self.inner.manifest()

    def search_space(self):
        return self.inner.search_space()

    def run_experiment(self, spec):
        self.posted = spec
        raise self.exc

    def report_result(self, result):
        return self.inner.report_result(result)


def test_http_server_inner_exception_is_failed_result():
    import json

    raising = _RaisingHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        status, body = _raw_post_spec(srv.base_url, spec("exp-http80"))
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "failed"
        assert payload["error"]["code"] == "host_error"
        assert "exploded" in payload["error"]["message"]
        assert raising.posted is not None


def test_http_server_inner_exception_with_wall_is_failed_not_timeout():
    import json

    raising = _RaisingHost(
        SimulatedHost(_manifest_with_wall(30), space(), true_metric)
    )
    with AdapterServer(raising) as srv:
        bounded = spec("exp-http81").model_copy(
            update={"budget": Budget(max_wall_time_seconds=5, max_compute_hours=1)}
        )
        status, body = _raw_post_spec(srv.base_url, bounded)
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "failed"
        assert payload["error"]["code"] == "host_error"
        assert raising.posted is not None


def test_http_client_inner_exception_is_failed_result():
    raising = _RaisingHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http82"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert raising.posted is not None


def test_host_runner_http_inner_exception_is_ingested(mem):
    raising = _RaisingHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http83").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http83")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []
        runner.close()


def test_http_server_inner_spec_error_still_400():
    raising = _RaisingHost(
        SimulatedHost(manifest(), space(), true_metric),
        exc=SpecValidationError("Law 2: budget exceeds host ceiling"),
    )
    with AdapterServer(raising) as srv:
        status, body = _raw_post_spec(srv.base_url, spec("exp-http84"))
        assert status == 400
        assert "budget_exceeded" in body
        assert raising.posted is not None


class _FiveHundredServer:
    """Non-KAV host: GET contract docs succeed; POST /experiments is HTTP 500."""

    def __init__(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        man = manifest()
        sp = space()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def _send(self, status, payload):
                body = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == "/v0.1/manifest":
                    self._send(200, man.model_dump(mode="json"))
                    return
                if path == "/v0.1/search-space":
                    self._send(200, sp.model_dump(mode="json"))
                    return
                self._send(404, {"error": {"code": "not_found", "message": path}})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == "/v0.1/results":
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                    self._send(200, payload)
                    return
                self._send(
                    500,
                    {"error": {"code": "boom", "message": "host crashed"}},
                )

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = None

    @property
    def base_url(self):
        h, p = self._httpd.server_address[:2]
        return f"http://{h}:{p}"

    def start(self):
        from threading import Thread

        self._thread = Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, *_exc):
        self.stop()


def test_http_client_experiment_5xx_is_failed_result():
    with _FiveHundredServer() as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http90"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "HTTP 500" in result.error.message


def test_http_client_experiment_transport_error_is_failed_result():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/experiments":
                raise OSError("connection reset")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        result = remote.run_experiment(spec("exp-http91"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "connection reset" in result.error.message


def test_http_client_experiment_4xx_stays_runtime_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def not_found(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/experiments":
                raise RuntimeError("HTTP 404: missing")
            return orig(method, path, body, **kwargs)

        remote._request = not_found
        with pytest.raises(RuntimeError, match="HTTP 404"):
            remote.run_experiment(spec("exp-http92"))


def test_host_runner_http_5xx_is_ingested(mem):
    with _FiveHundredServer() as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http93").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http93")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []
        runner.close()


class _FiveHundredGetServer:
    """Non-KAV host: GET /manifest or GET /search-space is HTTP 500."""

    def __init__(self, fail_path="/v0.1/manifest"):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        man = manifest()
        sp = space()
        fail = fail_path.rstrip("/") or "/"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def _send(self, status, payload):
                body = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == fail:
                    self._send(
                        500,
                        {"error": {"code": "boom", "message": "docs crashed"}},
                    )
                    return
                if path == "/v0.1/manifest":
                    self._send(200, man.model_dump(mode="json"))
                    return
                if path == "/v0.1/search-space":
                    self._send(200, sp.model_dump(mode="json"))
                    return
                self._send(404, {"error": {"code": "not_found", "message": path}})

            def do_POST(self):
                self._send(404, {"error": {"code": "not_found", "message": "no post"}})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = None

    @property
    def base_url(self):
        h, p = self._httpd.server_address[:2]
        return f"http://{h}:{p}"

    def start(self):
        from threading import Thread

        self._thread = Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, *_exc):
        self.stop()


def test_http_client_get_manifest_5xx_during_run_is_failed_result():
    with _FiveHundredGetServer("/v0.1/manifest") as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http94"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "HTTP 500" in result.error.message
        with pytest.raises(HostError, match="HTTP 500") as caught:
            remote.manifest()
        assert caught.value.code == "host_error"


def test_http_client_get_search_space_5xx_during_run_is_failed_result():
    with _FiveHundredGetServer("/v0.1/search-space") as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http95"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "HTTP 500" in result.error.message
        with pytest.raises(HostError, match="HTTP 500") as caught:
            remote.search_space()
        assert caught.value.code == "host_error"


def test_http_client_get_transport_error_during_run_is_failed_result():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise OSError("connection reset")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        result = remote.run_experiment(spec("exp-http96"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "connection reset" in result.error.message


def test_http_client_get_4xx_during_run_stays_runtime_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def not_found(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise RuntimeError("HTTP 404: missing")
            return orig(method, path, body, **kwargs)

        remote._request = not_found
        with pytest.raises(RuntimeError, match="HTTP 404"):
            remote.run_experiment(spec("exp-http97"))


def test_host_runner_http_get_5xx_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        runner = HostRunner(mem, remote)
        runner.attach()
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise RuntimeError("HTTP 500: docs crashed")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http98").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http98")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []
        runner.close()


def test_http_client_report_5xx_returns_original():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http99"))
        assert completed.status.value == "completed"
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise RuntimeError("HTTP 500: report crashed")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        echoed = remote.report_result(completed)
        assert echoed.experiment_id == completed.experiment_id
        assert echoed.status.value == "completed"
        assert echoed.evidence.metric_value == completed.evidence.metric_value


def test_http_client_report_transport_error_returns_original():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http100"))
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise OSError("connection reset")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        echoed = remote.report_result(completed)
        assert echoed.status.value == "completed"
        assert echoed.experiment_id == completed.experiment_id


def test_http_client_report_timeout_returns_original():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http170"))
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise TimeoutError("results POST timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        echoed = remote.report_result(completed)
        assert echoed.experiment_id == completed.experiment_id
        assert echoed.status.value == "completed"
        assert echoed.evidence.metric_value == completed.evidence.metric_value


def test_http_client_report_timeout_does_not_rewrite_status():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http171"))
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise TimeoutError("results POST timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        echoed = remote.report_result(completed)
        assert echoed.status.value != "timeout"
        assert echoed.status.value != "failed"
        if echoed.error is not None:
            assert echoed.error.code != "wall_time_exceeded"
            assert echoed.error.code != "host_error"


def test_host_runner_http_report_timeout_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        runner = HostRunner(mem, remote)
        runner.attach()
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise TimeoutError("results POST timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http172").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http172")
        assert row["status"] == "completed"
        assert mem.pending_specs() == []
        runner.close()


def test_http_client_report_4xx_stays_runtime_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http101"))
        orig = remote._request

        def not_found(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise RuntimeError("HTTP 404: missing")
            return orig(method, path, body, **kwargs)

        remote._request = not_found
        with pytest.raises(RuntimeError, match="HTTP 404"):
            remote.report_result(completed)


def test_host_runner_http_report_5xx_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        runner = HostRunner(mem, remote)
        runner.attach()
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "POST" and path == "/v0.1/results":
                raise RuntimeError("HTTP 500: report crashed")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http102").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http102")
        assert row["status"] == "completed"
        assert mem.pending_specs() == []
        runner.close()


class _RaisingReportHost:
    """HostAdapter whose report_result raises after recording the result."""

    def __init__(self, inner, exc=None):
        self.inner = inner
        self.reported = None
        self.exc = exc if exc is not None else RuntimeError("report exploded")

    def manifest(self):
        return self.inner.manifest()

    def search_space(self):
        return self.inner.search_space()

    def run_experiment(self, spec):
        return self.inner.run_experiment(spec)

    def report_result(self, result):
        self.reported = result
        raise self.exc


def _raw_post_result(base_url, posted):
    from http.client import HTTPConnection
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.request(
        "POST",
        "/v0.1/results",
        body=posted.model_dump_json() if hasattr(posted, "model_dump_json") else posted,
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    status = resp.status
    body = resp.read().decode("utf-8")
    conn.close()
    return status, body


def test_http_server_report_inner_exception_returns_original():
    import json

    raising = _RaisingReportHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http110"))
        assert completed.status.value == "completed"
        status, body = _raw_post_result(srv.base_url, completed)
        payload = json.loads(body)
        assert status == 200
        assert payload["status"] == "completed"
        assert payload["experiment_id"] == completed.experiment_id
        assert payload["evidence"]["metric_value"] == completed.evidence.metric_value
        assert raising.reported is not None
        assert raising.reported.experiment_id == completed.experiment_id


def test_http_client_report_inner_exception_returns_original():
    raising = _RaisingReportHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        completed = remote.run_experiment(spec("exp-http111"))
        echoed = remote.report_result(completed)
        assert echoed.experiment_id == completed.experiment_id
        assert echoed.status.value == "completed"
        assert echoed.evidence.metric_value == completed.evidence.metric_value
        assert raising.reported is not None


def test_http_server_report_invalid_result_still_400():
    raising = _RaisingReportHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        status, body = _raw_post_result(srv.base_url, "{}")
        assert status == 400
        assert "invalid_result" in body
        assert raising.reported is None


def test_host_runner_http_report_inner_exception_is_ingested(mem):
    raising = _RaisingReportHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http112").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http112")
        assert row["status"] == "completed"
        assert mem.pending_specs() == []
        assert raising.reported is not None
        runner.close()


class _RaisingDocsHost:
    """HostAdapter whose manifest or search_space raises."""

    def __init__(self, inner, *, on="manifest", exc=None):
        self.inner = inner
        self.on = on
        self.called = []
        self.exc = exc if exc is not None else RuntimeError("docs exploded")

    def manifest(self):
        self.called.append("manifest")
        if self.on == "manifest":
            raise self.exc
        return self.inner.manifest()

    def search_space(self):
        self.called.append("search-space")
        if self.on == "search-space":
            raise self.exc
        return self.inner.search_space()

    def run_experiment(self, spec):
        return self.inner.run_experiment(spec)

    def report_result(self, result):
        return self.inner.report_result(result)


def _raw_get(base_url, path):
    from http.client import HTTPConnection
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.request("GET", path)
    resp = conn.getresponse()
    status = resp.status
    body = resp.read().decode("utf-8")
    conn.close()
    return status, body


def test_http_server_get_manifest_inner_exception_is_host_error():
    import json

    raising = _RaisingDocsHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        status, body = _raw_get(srv.base_url, "/v0.1/manifest")
        payload = json.loads(body)
        assert status == 503
        assert payload["error"]["code"] == "host_error"
        assert "exploded" in payload["error"]["message"]
        assert "manifest" in raising.called


def test_http_server_get_search_space_inner_exception_is_host_error():
    import json

    raising = _RaisingDocsHost(
        SimulatedHost(manifest(), space(), true_metric), on="search-space"
    )
    with AdapterServer(raising) as srv:
        status, body = _raw_get(srv.base_url, "/v0.1/search-space")
        payload = json.loads(body)
        assert status == 503
        assert payload["error"]["code"] == "host_error"
        assert "exploded" in payload["error"]["message"]
        assert "search-space" in raising.called


def test_http_server_get_docs_still_200_when_host_completes():
    import json

    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        status, body = _raw_get(srv.base_url, "/v0.1/manifest")
        payload = json.loads(body)
        assert status == 200
        assert payload["project_id"] == "numerai-demo"
        status, body = _raw_get(srv.base_url, "/v0.1/search-space")
        payload = json.loads(body)
        assert status == 200
        assert payload["defaults"] == {"lr": 0.01}


def test_http_client_get_docs_inner_exception_is_host_error():
    raising = _RaisingDocsHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        with pytest.raises(HostError, match="HTTP 503") as caught:
            remote.manifest()
        assert caught.value.code == "host_error"


def test_http_client_direct_get_search_space_5xx_is_host_error():
    with _FiveHundredGetServer("/v0.1/search-space") as srv:
        remote = HttpHostAdapter(srv.base_url)
        with pytest.raises(HostError, match="HTTP 500") as caught:
            remote.search_space()
        assert caught.value.code == "host_error"


def test_http_client_direct_get_docs_transport_is_host_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise OSError("connection reset")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        with pytest.raises(HostError, match="connection reset") as caught:
            remote.manifest()
        assert caught.value.code == "host_error"


def test_http_client_direct_get_docs_4xx_stays_runtime_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def not_found(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise RuntimeError("HTTP 404: missing")
            return orig(method, path, body, **kwargs)

        remote._request = not_found
        with pytest.raises(RuntimeError, match="HTTP 404") as caught:
            remote.search_space()
        assert not isinstance(caught.value, HostError)


def test_http_client_run_maps_docs_inner_exception_to_failed():
    raising = _RaisingDocsHost(SimulatedHost(manifest(), space(), true_metric))
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        result = remote.run_experiment(spec("exp-http120"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "HTTP 503" in result.error.message


def test_host_runner_http_docs_inner_exception_is_ingested(mem):
    raising = _RaisingDocsHost(
        SimulatedHost(manifest(), space(), true_metric), on="search-space"
    )
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        runner.close()
    with AdapterServer(raising) as srv:
        remote = HttpHostAdapter(srv.base_url)
        runner = HostRunner(mem, remote)
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http121").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http121")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []
        runner.close()


def test_host_runner_attach_get_manifest_5xx_returns_false(mem):
    with _FiveHundredGetServer("/v0.1/manifest") as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        assert runner.attach() is False
        assert mem.get_manifest() is None
        assert mem.get_search_space() is None
        runner.close()


def test_host_runner_attach_get_search_space_5xx_returns_false(mem):
    with _FiveHundredGetServer("/v0.1/search-space") as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        assert runner.attach() is False
        assert mem.get_manifest() is None
        assert mem.get_search_space() is None
        runner.close()


def test_host_runner_attach_docs_transport_returns_false(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def boom(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise OSError("connection reset")
            return orig(method, path, body, **kwargs)

        remote._request = boom
        runner = HostRunner(mem, remote)
        assert runner.attach() is False
        assert mem.get_manifest() is None
        assert mem.get_search_space() is None
        runner.close()


def test_host_runner_attach_docs_4xx_stays_runtime_error(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def not_found(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise RuntimeError("HTTP 404: missing")
            return orig(method, path, body, **kwargs)

        remote._request = not_found
        runner = HostRunner(mem, remote)
        with pytest.raises(RuntimeError, match="HTTP 404"):
            runner.attach()
        assert mem.get_manifest() is None
        runner.close()


def test_http_client_direct_get_docs_timeout_is_host_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        with pytest.raises(HostError, match="docs GET timed out") as caught:
            remote.manifest()
        assert caught.value.code == "host_error"
        assert not isinstance(caught.value, TimeoutError)


def test_http_client_direct_get_search_space_timeout_is_host_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        with pytest.raises(HostError, match="docs GET timed out") as caught:
            remote.search_space()
        assert caught.value.code == "host_error"


def test_http_client_run_docs_timeout_is_failed_host_error():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        result = remote.run_experiment(spec("exp-http160"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code == "host_error"
        assert "docs GET timed out" in result.error.message


def test_http_client_run_docs_timeout_is_not_wall_time():
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        result = remote.run_experiment(spec("exp-http161"))
        assert result.status.value == "failed"
        assert result.error is not None
        assert result.error.code != "wall_time_exceeded"


def test_host_runner_http_docs_timeout_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        runner.attach()
        runner.close()
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        runner = HostRunner(mem, remote)
        tools = {t.__name__: t for t in make_kav_tools(mem)}
        tools["issue_spec"](spec("exp-http162").model_dump_json())
        assert runner.drain_pending() == 1
        row = mem.get_experiment("exp-http162")
        assert row["status"] == "failed"
        assert mem.pending_specs() == []
        runner.close()


def test_host_runner_attach_docs_timeout_returns_false(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/manifest":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        runner = HostRunner(mem, remote)
        assert runner.attach() is False
        assert mem.get_manifest() is None
        assert mem.get_search_space() is None
        runner.close()


def test_host_runner_attach_search_space_timeout_returns_false(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        remote = HttpHostAdapter(srv.base_url)
        orig = remote._request

        def timed_out(method, path, body=None, **kwargs):
            if method == "GET" and path == "/v0.1/search-space":
                raise TimeoutError("docs GET timed out")
            return orig(method, path, body, **kwargs)

        remote._request = timed_out
        runner = HostRunner(mem, remote)
        assert runner.attach() is False
        assert mem.get_manifest() is None
        assert mem.get_search_space() is None
        runner.close()


def test_host_runner_attach_completing_still_true(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    with AdapterServer(inner) as srv:
        runner = HostRunner(mem, HttpHostAdapter(srv.base_url))
        assert runner.attach() is True
        assert mem.get_manifest().name == "Demo"
        assert mem.get_search_space().defaults == {"lr": 0.01}
        runner.close()
