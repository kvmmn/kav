"""Tests for Host Adapter v0.1 (D-025) and event-driven dispatch (D-030 / D-039 / D-063 / D-064 / D-065 / D-066 / D-067 / D-068 / D-069 / D-070 / D-071 / D-072 / D-073 / D-074 / D-075)."""
import threading
import time

import pytest

from kav_sdk import (
    Budget, Change, Constraints, Domain, EvaluatorDecl, ExperimentResult,
    ExperimentSpec, Evidence, Objective, Parameter, PolicyDecl, ProjectManifest,
    SearchSpace,
)
from kav_sdk.adapter import HostAdapter, HostError, HostRunner, SimulatedHost
from kav_sdk.memory import (
    DESK_MINIMAL, DESK_RICH_DIGEST, PROMOTION_AUTO_GUARDED, PROMOTION_MANUAL,
    ProjectMemory,
)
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
        constraints=Constraints(max_budget_per_experiment=Budget(max_compute_hours=2)),
        evaluator=EvaluatorDecl(owned_by="host"),
    )


def space():
    return SearchSpace(
        project_id="numerai-demo",
        parameters=[Parameter(name="lr", type="number",
                              domain=Domain(kind="range", min=0.001, max=0.1))],
        defaults={"lr": 0.01},
    )


def spec(eid="exp-ada001", lr=0.02):
    return ExperimentSpec(
        experiment_id=eid, project_id="numerai-demo", hypothesis_id="hyp-ada001",
        changes=[Change(parameter="lr", value=lr)],
        reproducibility={"seed": 42},
    )


def true_metric(params):
    lr = params["lr"]
    return 0.021 + 0.9 * lr - 15.0 * (lr - 0.03) ** 2


def test_simulated_host_satisfies_protocol():
    host = SimulatedHost(manifest(), space(), true_metric)
    assert isinstance(host, HostAdapter)


def test_attach_writes_manifest_and_space(mem):
    runner = HostRunner(mem, SimulatedHost(manifest(), space(), true_metric))
    assert mem.get_manifest() is None
    assert runner.attach() is True
    assert mem.get_manifest().name == "Demo"
    assert mem.get_search_space().defaults == {"lr": 0.01}
    assert mem.get_promotion_policy()["mode"] == PROMOTION_MANUAL


class _HostErrorDocs:
    """In-process adapter whose docs GETs raise HostError (D-059)."""

    def __init__(self, inner, *, on="manifest"):
        self._inner = inner
        self._on = on

    def manifest(self):
        if self._on in ("manifest", "both"):
            raise HostError("docs host down", code="host_error")
        return self._inner.manifest()

    def search_space(self):
        if self._on in ("search-space", "both"):
            raise HostError("docs host down", code="host_error")
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        return self._inner.report_result(result)


def test_attach_host_error_returns_false_without_inventing(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _HostErrorDocs(inner, on="manifest"))
    assert runner.attach() is False
    assert mem.get_manifest() is None
    assert mem.get_search_space() is None


def test_attach_search_space_host_error_writes_neither(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _HostErrorDocs(inner, on="search-space"))
    assert runner.attach() is False
    assert mem.get_manifest() is None
    assert mem.get_search_space() is None


class _TimeoutDocs:
    """In-process adapter whose docs GETs raise TimeoutError (D-060)."""

    def __init__(self, inner, *, on="manifest"):
        self._inner = inner
        self._on = on

    def manifest(self):
        if self._on in ("manifest", "both"):
            raise TimeoutError("docs GET timed out")
        return self._inner.manifest()

    def search_space(self):
        if self._on in ("search-space", "both"):
            raise TimeoutError("docs GET timed out")
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        return self._inner.report_result(result)


def test_attach_timeout_returns_false_without_inventing(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TimeoutDocs(inner, on="manifest"))
    assert runner.attach() is False
    assert mem.get_manifest() is None
    assert mem.get_search_space() is None


def test_attach_search_space_timeout_writes_neither(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TimeoutDocs(inner, on="search-space"))
    assert runner.attach() is False
    assert mem.get_manifest() is None
    assert mem.get_search_space() is None


def test_direct_docs_timeout_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _TimeoutDocs(inner, on="both")
    with pytest.raises(TimeoutError, match="docs GET timed out"):
        host.manifest()
    with pytest.raises(TimeoutError, match="docs GET timed out"):
        host.search_space()


class _TimeoutReport:
    """In-process adapter whose report_result raises TimeoutError (D-063)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise TimeoutError("results report timed out")


def test_host_runner_report_timeout_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TimeoutReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada180").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada180")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_timeout_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TimeoutReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada181").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada181")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_timeout_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _TimeoutReport(inner)
    completed = host.run_experiment(spec("exp-ada182"))
    with pytest.raises(TimeoutError, match="results report timed out"):
        host.report_result(completed)


class _RuntimeErrorReport:
    """In-process adapter whose report_result raises RuntimeError (D-065)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise RuntimeError("results host 404")


def test_host_runner_report_runtime_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _RuntimeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada183").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada183")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_runtime_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _RuntimeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada187").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada187")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_runtime_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _RuntimeErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada188"))
    with pytest.raises(RuntimeError, match="results host 404"):
        host.report_result(completed)


class _ValueErrorReport:
    """In-process adapter whose report_result raises ValueError (D-066)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise ValueError("results host rejected payload")


def test_host_runner_report_value_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _ValueErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada189").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada189")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_value_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _ValueErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada190").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada190")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_value_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _ValueErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada191"))
    with pytest.raises(ValueError, match="results host rejected payload"):
        host.report_result(completed)


class _TypeErrorReport:
    """In-process adapter whose report_result raises TypeError (D-067)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise TypeError("results host type mismatch")


def test_host_runner_report_type_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TypeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada192").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada192")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_type_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _TypeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada193").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada193")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_type_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _TypeErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada194"))
    with pytest.raises(TypeError, match="results host type mismatch"):
        host.report_result(completed)


class _OSErrorReport:
    """In-process adapter whose report_result raises OSError (D-068)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise OSError("results host connection reset")


def test_host_runner_report_os_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _OSErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada195").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada195")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_os_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _OSErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada196").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada196")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_os_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _OSErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada197"))
    with pytest.raises(OSError, match="results host connection reset"):
        host.report_result(completed)


class _AttributeErrorReport:
    """In-process adapter whose report_result raises AttributeError (D-069)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise AttributeError("results host missing handler")


def test_host_runner_report_attribute_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _AttributeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada198").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada198")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_attribute_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _AttributeErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada199").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada199")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_attribute_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _AttributeErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada200"))
    with pytest.raises(AttributeError, match="results host missing handler"):
        host.report_result(completed)


class _KeyErrorReport:
    """In-process adapter whose report_result raises KeyError (D-070)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise KeyError("results host missing key")


def test_host_runner_report_key_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _KeyErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada203").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada203")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_key_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _KeyErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada204").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada204")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_key_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _KeyErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada205"))
    with pytest.raises(KeyError, match="results host missing key"):
        host.report_result(completed)


class _IndexErrorReport:
    """In-process adapter whose report_result raises IndexError (D-071)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise IndexError("results host missing index")


def test_host_runner_report_index_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _IndexErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada206").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada206")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_index_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _IndexErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada207").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada207")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_index_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _IndexErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada208"))
    with pytest.raises(IndexError, match="results host missing index"):
        host.report_result(completed)


class _NameErrorReport:
    """In-process adapter whose report_result raises NameError (D-072)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise NameError("results host missing name")


def test_host_runner_report_name_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _NameErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada209").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada209")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_name_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _NameErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada210").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada210")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_name_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _NameErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada211"))
    with pytest.raises(NameError, match="results host missing name"):
        host.report_result(completed)


class _ImportErrorReport:
    """In-process adapter whose report_result raises ImportError (D-073)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise ImportError("results host missing module")


def test_host_runner_report_import_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _ImportErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada213").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada213")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_import_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _ImportErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada214").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada214")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_import_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _ImportErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada215"))
    with pytest.raises(ImportError, match="results host missing module"):
        host.report_result(completed)


class _SyntaxErrorReport:
    """In-process adapter whose report_result raises SyntaxError (D-074)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise SyntaxError("results host missing syntax")


def test_host_runner_report_syntax_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _SyntaxErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada217").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada217")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_syntax_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _SyntaxErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada218").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada218")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_syntax_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _SyntaxErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada219"))
    with pytest.raises(SyntaxError, match="results host missing syntax"):
        host.report_result(completed)


class _MemoryErrorReport:
    """In-process adapter whose report_result raises MemoryError (D-075)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise MemoryError("results host missing memory")


def test_host_runner_report_memory_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _MemoryErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada221").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada221")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_memory_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _MemoryErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada222").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada222")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_memory_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _MemoryErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada223"))
    with pytest.raises(MemoryError, match="results host missing memory"):
        host.report_result(completed)


def test_host_runner_report_system_error_still_raises(mem):
    class BoomSystem(_MemoryErrorReport):
        def report_result(self, result):
            raise SystemError("results host missing system")

    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, BoomSystem(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada224").model_dump_json())
    with pytest.raises(SystemError, match="results host missing system"):
        runner.drain_pending()
    runner.close()


class _HostErrorReport:
    """In-process adapter whose report_result raises HostError (D-064)."""

    def __init__(self, inner):
        self._inner = inner

    def manifest(self):
        return self._inner.manifest()

    def search_space(self):
        return self._inner.search_space()

    def run_experiment(self, spec):
        return self._inner.run_experiment(spec)

    def report_result(self, result):
        raise HostError("results host down", code="host_error")


def test_host_runner_report_host_error_is_ingested(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _HostErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada184").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada184")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    assert mem.pending_specs() == []
    runner.close()


def test_host_runner_report_host_error_does_not_rewrite_status(mem):
    inner = SimulatedHost(manifest(), space(), true_metric)
    runner = HostRunner(mem, _HostErrorReport(inner))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada185").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada185")
    assert row["status"] != "timeout"
    assert row["status"] != "failed"
    runner.close()


def test_direct_report_host_error_still_raises():
    inner = SimulatedHost(manifest(), space(), true_metric)
    host = _HostErrorReport(inner)
    completed = host.run_experiment(spec("exp-ada186"))
    with pytest.raises(HostError, match="results host down") as caught:
        host.report_result(completed)
    assert caught.value.code == "host_error"


def test_attach_seeds_auto_guarded_from_manifest(mem):
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    assert mem.get_manifest().promotion_mode() == PROMOTION_AUTO_GUARDED
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_attach_seeds_declared_thresholds(mem):
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(
            promotion="auto_guarded", min_delta=0.05, confirmations=4,
        )}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    policy = mem.get_promotion_policy()
    assert policy["mode"] == PROMOTION_AUTO_GUARDED
    assert policy["min_delta"] == 0.05
    assert policy["confirmations"] == 4


def test_attach_seeds_declared_desk(mem):
    mem.set_desk_policy(k=4, mode=DESK_MINIMAL)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(desk="rich_digest")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["mode"] == DESK_RICH_DIGEST
    assert desk["k"] == 4


def test_attach_omitted_desk_keeps_local(mem):
    mem.set_desk_policy(k=4, mode=DESK_RICH_DIGEST)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["mode"] == DESK_RICH_DIGEST
    assert desk["k"] == 4
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_attach_seeds_declared_max_inflight(mem):
    mem.set_execution_policy(max_inflight=3)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(max_inflight=4)}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    assert mem.get_execution_policy()["max_inflight"] == 4


def test_attach_omitted_max_inflight_keeps_local(mem):
    mem.set_execution_policy(max_inflight=3)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    assert mem.get_execution_policy()["max_inflight"] == 3
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_attach_seeds_declared_desk_tunables(mem):
    mem.set_desk_policy(k=4, rejuvenation_every=3, plateau_window=6, mode=DESK_RICH_DIGEST)
    host = SimulatedHost(
        manifest().model_copy(update={
            "policy": PolicyDecl(k=5, rejuvenation_every=2, plateau_window=4),
        }),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["k"] == 5
    assert desk["rejuvenation_every"] == 2
    assert desk["plateau_window"] == 4
    assert desk["mode"] == DESK_RICH_DIGEST


def test_attach_seeds_declared_circuit_breaker(mem):
    mem.set_circuit_policy(threshold=4)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(circuit_breaker=2)}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    assert mem.get_circuit_policy()["threshold"] == 2


def test_attach_omitted_circuit_breaker_keeps_local(mem):
    mem.set_circuit_policy(threshold=4)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    assert mem.get_circuit_policy()["threshold"] == 4
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_attach_omitted_desk_tunables_keeps_local(mem):
    mem.set_desk_policy(k=4, rejuvenation_every=3, plateau_window=6, mode=DESK_RICH_DIGEST)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["k"] == 4
    assert desk["rejuvenation_every"] == 3
    assert desk["plateau_window"] == 6
    assert desk["mode"] == DESK_RICH_DIGEST
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_attach_seeds_declared_digest_cap(mem):
    mem.set_desk_policy(digest_cap=8, mode=DESK_RICH_DIGEST)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(digest_cap=2)}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["digest_cap"] == 2
    assert desk["mode"] == DESK_RICH_DIGEST


def test_attach_omitted_digest_cap_keeps_local(mem):
    mem.set_desk_policy(digest_cap=8, mode=DESK_RICH_DIGEST)
    host = SimulatedHost(
        manifest().model_copy(update={"policy": PolicyDecl(promotion="auto_guarded")}),
        space(),
        true_metric,
    )
    runner = HostRunner(mem, host)
    runner.attach()
    desk = mem.get_desk_policy()
    assert desk["digest_cap"] == 8
    assert desk["mode"] == DESK_RICH_DIGEST
    assert mem.get_promotion_policy()["mode"] == PROMOTION_AUTO_GUARDED


def test_drain_pending_is_noop_when_empty(mem):
    runner = HostRunner(mem, SimulatedHost(manifest(), space(), true_metric))
    runner.attach()
    assert runner.drain_pending() == 0


def test_drain_pending_fifo_and_ingest(mem):
    runner = HostRunner(mem, SimulatedHost(manifest(), space(), true_metric))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    first = spec("exp-ada010", lr=0.02)
    second = spec("exp-ada011", lr=0.04)
    assert tools["issue_spec"](first.model_dump_json()).startswith("ISSUED")
    assert tools["issue_spec"](second.model_dump_json()).startswith("ISSUED")
    pending = mem.pending_specs()
    assert [s.experiment_id for s in pending] == ["exp-ada010", "exp-ada011"]
    assert runner.drain_pending() == 2
    assert mem.pending_specs() == []
    row = mem.get_experiment("exp-ada010")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(true_metric({"lr": 0.02}))
    later = mem.get_experiment("exp-ada011")
    assert later["metric_value"] == pytest.approx(true_metric({"lr": 0.04}))
    assert runner.drain_pending() == 0


def test_drain_pending_stops_after_circuit_breaker_halt(mem):
    def boom(_params):
        raise RuntimeError("evaluator crashed")

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), boom))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    for i, eid in enumerate(["exp-ada101", "exp-ada102", "exp-ada103", "exp-ada104"]):
        tools["issue_spec"](spec(eid).model_dump_json())
    assert runner.drain_pending() == 3
    assert mem.is_halted()
    assert mem.get_experiment("exp-ada104")["result"] is None
    assert [s.experiment_id for s in mem.pending_specs()] == ["exp-ada104"]


def test_failed_host_run_is_ingested(mem):
    def boom(_params):
        raise RuntimeError("evaluator crashed")

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), boom))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec().model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada001")
    assert row["status"] == "failed"
    assert mem.pending_specs() == []
    misses = mem.active_findings(kinds=["inconclusive"])
    assert len(misses) == 1
    assert misses[0].experiment_id == "exp-ada001"
    assert "noncompletion" in misses[0].tags


def test_evaluate_may_return_full_result(mem):
    def as_result(params):
        return ExperimentResult(
            experiment_id="exp-ada001", status="completed",
            evidence=Evidence(metric_value=0.5),
        )

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), as_result))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec().model_dump_json())
    runner.drain_pending()
    assert mem.get_experiment("exp-ada001")["metric_value"] == 0.5


def test_mismatched_result_id_rejected(mem):
    def wrong(_params):
        return ExperimentResult(
            experiment_id="exp-other1", status="completed",
            evidence=Evidence(metric_value=0.1),
        )

    host = SimulatedHost(manifest(), space(), wrong)
    with pytest.raises(ValueError, match="experiment_id"):
        host.run_experiment(spec())


def test_dispatch_allows_issue_while_host_runs(mem):
    started = threading.Event()
    release = threading.Event()

    def slow(params):
        started.set()
        assert release.wait(timeout=5)
        return true_metric(params)

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), slow))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    assert tools["issue_spec"](spec("exp-ada201", lr=0.02).model_dump_json()).startswith(
        "ISSUED"
    )
    assert runner.dispatch_pending() == 1
    assert started.wait(timeout=5)
    assert [s.experiment_id for s in mem.inflight_specs()] == ["exp-ada201"]
    assert tools["issue_spec"](spec("exp-ada202", lr=0.04).model_dump_json()).startswith(
        "ISSUED"
    )
    assert [s.experiment_id for s in mem.pending_specs()] == ["exp-ada202"]
    release.set()
    assert runner.collect_finished(timeout=5) == 1
    assert mem.get_experiment("exp-ada201")["status"] == "completed"
    assert mem.unconsumed_wakes()[0]["experiment_id"] == "exp-ada201"
    assert runner.dispatch_pending() == 1
    assert runner.collect_finished(timeout=5) == 1
    assert mem.get_experiment("exp-ada202")["status"] == "completed"
    runner.close()


def test_dispatch_respects_max_inflight(mem):
    started = threading.Event()
    release = threading.Event()
    running = {"n": 0}
    lock = threading.Lock()

    def slow(params):
        with lock:
            running["n"] += 1
            if running["n"] == 1:
                started.set()
        assert release.wait(timeout=5)
        return true_metric(params)

    mem.set_execution_policy(max_inflight=1)
    runner = HostRunner(mem, SimulatedHost(manifest(), space(), slow))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada301", lr=0.02).model_dump_json())
    tools["issue_spec"](spec("exp-ada302", lr=0.04).model_dump_json())
    assert runner.dispatch_pending() == 1
    assert started.wait(timeout=5)
    assert runner.dispatch_pending() == 0
    assert [s.experiment_id for s in mem.pending_specs()] == ["exp-ada302"]
    release.set()
    assert runner.collect_finished(timeout=5) == 1
    assert runner.dispatch_pending() == 1
    assert runner.collect_finished(timeout=5) == 1
    runner.close()


def test_dispatch_is_noop_when_halted(mem):
    def boom(_params):
        raise RuntimeError("evaluator crashed")

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), boom))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    for eid in ["exp-ada401", "exp-ada402", "exp-ada403", "exp-ada404"]:
        tools["issue_spec"](spec(eid).model_dump_json())
    assert runner.drain_pending() == 3
    assert mem.is_halted()
    assert [s.experiment_id for s in mem.pending_specs()] == ["exp-ada404"]
    assert runner.dispatch_pending() == 0
    assert [s.experiment_id for s in mem.pending_specs()] == ["exp-ada404"]
    runner.close()


def test_drain_times_out_when_spec_declares_wall_time(mem):
    def hang(_params):
        time.sleep(30)
        return 0.5

    capped = manifest().model_copy(
        update={
            "constraints": Constraints(
                max_budget_per_experiment=Budget(
                    max_compute_hours=2, max_wall_time_seconds=5
                )
            )
        }
    )
    runner = HostRunner(mem, SimulatedHost(capped, space(), hang))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    bounded = spec().model_copy(update={"budget": Budget(max_wall_time_seconds=1)})
    tools["issue_spec"](bounded.model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada001")
    assert row["status"] == "timeout"
    misses = mem.active_findings(kinds=["inconclusive"])
    assert len(misses) == 1
    assert misses[0].experiment_id == "exp-ada001"
    assert "timeout" in misses[0].tags
    runner.close()


def test_dispatch_times_out_when_spec_declares_wall_time(mem):
    started = threading.Event()

    def hang(_params):
        started.set()
        time.sleep(30)
        return 0.5

    capped = manifest().model_copy(
        update={
            "constraints": Constraints(
                max_budget_per_experiment=Budget(
                    max_compute_hours=2, max_wall_time_seconds=5
                )
            )
        }
    )
    runner = HostRunner(mem, SimulatedHost(capped, space(), hang))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    bounded = spec("exp-ada501").model_copy(
        update={"budget": Budget(max_wall_time_seconds=1)}
    )
    tools["issue_spec"](bounded.model_dump_json())
    assert runner.dispatch_pending() == 1
    assert started.wait(timeout=5)
    assert runner.collect_finished(timeout=3) == 1
    assert mem.get_experiment("exp-ada501")["status"] == "timeout"
    runner.close()


def test_manifest_wall_time_applies_when_spec_omits_it(mem):
    def hang(_params):
        time.sleep(30)
        return 0.5

    capped = manifest().model_copy(
        update={
            "constraints": Constraints(
                max_budget_per_experiment=Budget(max_wall_time_seconds=1)
            )
        }
    )
    runner = HostRunner(mem, SimulatedHost(capped, space(), hang))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada601").model_dump_json())
    assert runner.drain_pending() == 1
    assert mem.get_experiment("exp-ada601")["status"] == "timeout"
    runner.close()


def test_declared_wall_time_still_completes_fast_host(mem):
    capped = manifest().model_copy(
        update={
            "constraints": Constraints(
                max_budget_per_experiment=Budget(
                    max_compute_hours=2, max_wall_time_seconds=5
                )
            )
        }
    )
    runner = HostRunner(mem, SimulatedHost(capped, space(), true_metric))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    bounded = spec("exp-ada701").model_copy(
        update={"budget": Budget(max_wall_time_seconds=5)}
    )
    tools["issue_spec"](bounded.model_dump_json())
    assert runner.drain_pending() == 1
    assert mem.get_experiment("exp-ada701")["status"] == "completed"
    runner.close()


def test_runner_passes_inherited_budget_to_host(mem):
    seen: dict[str, float | None] = {}

    class Capture(SimulatedHost):
        def run_experiment(self, spec):
            seen["max_compute_hours"] = spec.budget.max_compute_hours
            return super().run_experiment(spec)

    runner = HostRunner(mem, Capture(manifest(), space(), true_metric))
    runner.attach()
    mem.save_spec(spec("exp-ada901"))
    assert runner.drain_pending() == 1
    assert seen["max_compute_hours"] == 2
    stored = ExperimentSpec.model_validate_json(
        mem.get_experiment("exp-ada901")["spec"]
    )
    assert stored.budget.max_compute_hours is None
    runner.close()


def test_drain_records_budget_finding_when_host_reports_overspend(mem):
    def overspend(_params):
        return ExperimentResult(
            experiment_id="exp-ada801",
            status="completed",
            evidence=Evidence(
                metric_value=0.03, cost_actual={"compute_hours": 5}
            ),
        )

    runner = HostRunner(mem, SimulatedHost(manifest(), space(), overspend))
    runner.attach()
    tools = {t.__name__: t for t in make_kav_tools(mem)}
    tools["issue_spec"](spec("exp-ada801").model_dump_json())
    assert runner.drain_pending() == 1
    row = mem.get_experiment("exp-ada801")
    assert row["status"] == "completed"
    assert row["metric_value"] == pytest.approx(0.03)
    alerts = mem.active_findings(kinds=["operational"])
    assert len(alerts) == 1
    assert alerts[0].finding_id == "fnd-budget-ada801"
    assert "budget-exceeded" in alerts[0].tags
    runner.close()
