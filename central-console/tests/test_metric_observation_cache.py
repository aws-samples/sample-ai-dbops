"""Offline tests for bounded, non-gating PostgreSQL observation reads."""
import copy
from itertools import chain, repeat
import sys
import threading
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import apply_config
from dbops_console.service import Service

REAL_SOURCE_BINDINGS = apply_config.source_bindings
USER = {"name": "viewer", "role": "viewer"}
UNSHARED_VALUE = "not shared"   # mutation that must not leak into another caller's cached copy


@pytest.fixture(autouse=True)
def offline_source_bindings():
    with patch("dbops_console.apply_config.source_bindings", return_value={}):
        yield


def ticks(*values):
    return chain(values, repeat(values[-1]))


def change(identifier="a", version="v1", finished="2026-12-01T00:00:00Z"):
    return {"id": identifier, "live_status": "published_pending", "plan": {
        "engine": "postgresql", "version": version, "namespace": "db-monitoring"},
        "deploy_finished_at": finished}


def service_for(doc=None):
    store = Mock()
    store.get.return_value = change() if doc is None else doc
    store.public.side_effect = copy.deepcopy
    health = Mock()
    health.region = "ap-northeast-2"
    health.workspace_id = "workspace-a"
    health.cluster_name = "cluster-a"
    health.endpoint_kind = "amp_query"
    health.prometheus_namespace = None
    health.prometheus_service = "prometheus-server"
    health.prometheus_port = 80
    health.prometheus_local_port = None
    health.prometheus_single_cluster = False
    health.enabled = True
    health._gate.return_value = None
    health._client = None
    return Service(ROOT, store, live_enabled=True, health_backend=health), store, health


def report():
    return {"items": [{"metric": "aki_test_value", "status": "pending"}], "read_only": True}


def test_cache_hit_is_copied_and_ttl_boundary_refreshes():
    svc, store, _ = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 5, 29.99, 30, 30)), \
         patch("dbops_console.metric_observation.published_pg", side_effect=(report(), report())) as observe:
        first = svc.get_change(USER, "a")
        first["metric_observation"]["items"][0]["status"] = "observed"
        assert svc.get_change(USER, "a")["metric_observation"]["items"][0]["status"] == "pending"
        assert svc.get_change(USER, "a")["metric_observation"]["items"][0]["status"] == "pending"
        assert svc.get_change(USER, "a")["metric_observation"]["items"][0]["status"] == "pending"
    assert observe.call_count == 2
    store.put.assert_not_called()
    store.finish_deploy.assert_not_called()


def test_key_change_and_churn_do_not_bypass_global_cooldown():
    svc, store, health = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1, 2, 3, 30, 30)), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        store.get.return_value = change(version="v2")
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
        store.get.return_value = change(identifier="b")
        assert svc.get_change(USER, "b")["metric_observation"]["items"] == []
        health.cluster_name = "cluster-b"
        assert svc.get_change(USER, "b")["metric_observation"]["items"] == []
        assert svc.get_change(USER, "b")["metric_observation"]["items"]
    assert observe.call_count == 2


def test_connection_and_config_change_never_borrow_old_observation():
    svc, store, health = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1, 2, 3, 4)), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        health.workspace_id = "workspace-b"
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
        health.prometheus_local_port = 19090
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
        store.get.return_value = change(finished="2026-12-01T00:00:01Z")
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
        store.get.return_value["plan"]["namespace"] = "other"
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_pending_and_connection_failure_are_not_zero_or_verified():
    svc, store, _ = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 10, 30, 30)), \
         patch("dbops_console.metric_observation.published_pg", side_effect=(
             {"items": [{"status": "unavailable"}], "read_only": True},
             {"items": [{"status": "pending"}], "read_only": True})) as observe:
        for want in ("unavailable", "unavailable", "pending"):
            result = svc.get_change(USER, "a")
            assert result["live_status"] == "published_pending"
            assert result["metric_observation"]["items"][0]["status"] == want
    assert observe.call_count == 2
    store.put.assert_not_called()


def test_exception_cooldown_and_concurrent_single_flight():
    svc, _, _ = service_for()
    entered = threading.Event()
    resume = threading.Event()
    results = []

    def slow(*args):
        entered.set()
        assert resume.wait(5)
        raise RuntimeError("secret cannot leak")

    with patch("dbops_console.service.time.monotonic", return_value=0), \
         patch("dbops_console.metric_observation.published_pg", side_effect=slow) as observe:
        thread = threading.Thread(target=lambda: results.append(svc.get_change(USER, "a")))
        thread.start()
        assert entered.wait(5)
        busy = svc.get_change(USER, "a")
        assert busy["metric_observation"]["items"] == []
        assert "확인 불가" in str(busy["metric_observation"]["notes"])
        resume.set()
        thread.join(5)
        assert not thread.is_alive()
        assert results[0]["metric_observation"]["items"] == []
        assert "secret" not in str(results[0])
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_disabled_live_connection_never_reuses_cached_live_result():
    svc, _, _ = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        svc.live_enabled = False
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_lazy_client_initialization_keeps_same_key_and_gate_can_close():
    svc, _, health = service_for()
    def lazy(*args):
        health._client = object()
        return report()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1, 2)), \
         patch("dbops_console.metric_observation.published_pg", side_effect=lazy) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        health._gate.return_value = "disabled"
        result = svc.get_change(USER, "a")["metric_observation"]
        assert result["items"] == []
        assert "확인 불가" in str(result["notes"])
    assert observe.call_count == 1


def test_source_and_declared_target_changes_do_not_reuse_observation(tmp_path):
    svc, store, _ = service_for()
    svc.repo = tmp_path
    config = tmp_path / "config.yaml"
    config.write_text("databases: {aurora_postgresql: [{name: db-A}]}\n", encoding="utf-8")
    source = ["console-a"]
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1, 2)), \
         patch("dbops_console.apply_config.plan_version", side_effect=lambda *_: source[0]), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        config.write_text("databases: {aurora_postgresql: [{name: db-B}]}\n", encoding="utf-8")
        changed_target = svc.get_change(USER, "a")["metric_observation"]
        assert changed_target["items"] == []
        assert "확인 불가" in str(changed_target["notes"])
        config.write_text("databases: {aurora_postgresql: [{name: db-A}]}\n", encoding="utf-8")
        source[0] = "console-b"
        changed_source = svc.get_change(USER, "a")["metric_observation"]
        assert changed_source["items"] == []
        assert "확인 불가" in str(changed_source["notes"])
    assert observe.call_count == 1
    store.put.assert_not_called()


def test_client_replacement_and_scope_mutation_refuse_old_report():
    svc, _, health = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        health._client = object()
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_connection_changed_during_read_is_not_returned_or_cached():
    svc, _, health = service_for()

    def swapped(*args):
        health.cluster_name = "cluster-b"
        return report()

    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.metric_observation.published_pg", side_effect=swapped) as observe:
        result = svc.get_change(USER, "a")["metric_observation"]
        assert result["items"] == []
        assert "확인 불가" in str(result["notes"])
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_cooldown_starts_after_slow_read_completes():
    svc, _, _ = service_for()
    clock = [0]

    def slow(*args):
        clock[0] += 32
        return report()

    with patch("dbops_console.service.time.monotonic", side_effect=lambda: clock[0]), \
         patch("dbops_console.metric_observation.published_pg", side_effect=slow) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        clock[0] += 1
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        clock[0] += 30
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
    assert observe.call_count == 2


def test_source_binding_read_error_does_not_borrow_cached_observation(tmp_path):
    svc, _, _ = service_for()
    svc.repo = tmp_path
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.apply_config.plan_version", side_effect=("console-a", "console-a", OSError("secret"))), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        result = svc.get_change(USER, "a")["metric_observation"]
        assert result["items"] == []
        assert "secret" not in str(result)
    assert observe.call_count == 1


def test_config_file_read_error_does_not_borrow_cached_observation(tmp_path):
    svc, _, _ = service_for()
    svc.repo = tmp_path
    config = tmp_path / "config.yaml"
    config.write_text("databases: {}\n", encoding="utf-8")
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.apply_config.plan_version", return_value="console-a"), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        config.unlink()
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_real_pg_source_file_change_invalidates_cached_observation(tmp_path):
    svc, _, _ = service_for()
    svc.repo = tmp_path
    source = tmp_path / "custom-metrics/postgresql/standard.yaml"
    source.parent.mkdir(parents=True)
    source.write_text("first\n", encoding="utf-8")
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.apply_config.source_bindings", side_effect=REAL_SOURCE_BINDINGS), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        source.write_text("second\n", encoding="utf-8")
        result = svc.get_change(USER, "a")["metric_observation"]
        assert result["items"] == []
        assert "확인 불가" in str(result["notes"])
    assert observe.call_count == 1


def test_invalid_or_oversized_config_never_returns_stale_report(tmp_path):
    svc, _, _ = service_for()
    svc.repo = tmp_path
    config = tmp_path / "config.yaml"
    config.write_text("databases: {}\n", encoding="utf-8")
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1, 2, 3)), \
         patch("dbops_console.apply_config.plan_version", return_value="console-a"), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        assert svc.get_change(USER, "a")["metric_observation"]["items"]
        config.write_text("x" * 1_048_577, encoding="utf-8")
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
        config.write_text("databases: {aurora_postgresql: [{name: db-B}]}\n", encoding="utf-8")
        assert svc.get_change(USER, "a")["metric_observation"]["items"] == []
    assert observe.call_count == 1


def test_different_authenticated_viewers_get_independent_response_objects():
    svc, _, _ = service_for()
    with patch("dbops_console.service.time.monotonic", side_effect=ticks(0, 0, 1)), \
         patch("dbops_console.metric_observation.published_pg", return_value=report()) as observe:
        first = svc.get_change({"name": "first", "role": "viewer"}, "a")
        first["metric_observation"]["items"].append({"secret": UNSHARED_VALUE})
        second = svc.get_change({"name": "second", "role": "viewer"}, "a")
        assert all("secret" not in item for item in second["metric_observation"]["items"])
        assert second["live_status"] == "published_pending"
    assert observe.call_count == 1
