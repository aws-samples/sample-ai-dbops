"""실시간 대상 상태: CloudWatch/AMP 구분, 누락·오류 격리. 네트워크·DB 변경 없음."""
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_api
from agent_api import AgentApi, _load_checks

NOW = datetime(2026, 11, 9, 6, 30, tzinfo=timezone.utc).timestamp()
CTX = {"C": "test-cluster", "W": "actual-writer", "L": 'db_instance="exporter-writer"',
       "DBI": "db-resource", "CACHE": "test-node"}
CW = {"id": "CPU", "title": "CPU", "unit": "%", "kind": "cloudwatch",
      "namespace": "AWS/RDS", "metric": "CPUUtilization", "stat": "Average",
      "dims": {"DBInstanceIdentifier": "{W}"}, "abnormal": (">=", 80), "ratio": (2.5, 40)}
PROM = {"id": "LOCK", "title": "locks", "kind": "promql", "expr": "max(locks{{{L}}})", "abnormal": (">=", 1)}


def make_api(monkeypatch, checks=None, points=None):
    monkeypatch.setattr(agent_api.time, "time", lambda: NOW)
    if checks is not None:
        monkeypatch.setattr(agent_api, "_load_checks", lambda: {"mysql": checks})
    api = AgentApi.__new__(AgentApi)
    api._live_cache = {}
    api.region = "us-east-1"
    api.amp_endpoint = "https://example.invalid"
    api.session = Mock()
    points = points if points is not None else [(NOW - 60, 90)]
    api.session.client.return_value.get_metric_data.return_value = {"MetricDataResults": [{
        "StatusCode": "Complete", "Timestamps": [datetime.fromtimestamp(ts, timezone.utc) for ts, _ in points],
        "Values": [value for _, value in points]}]}
    def amp(path, params):
        if path.endswith("query_range"):
            return {"data": {"result": [{"values": [[NOW - 60, "1"], [NOW, "1"]]}]}}
        return {"data": {"result": [{"value": [NOW, "1"]}]}}
    api._amp_get = Mock(side_effect=amp)
    return api


@pytest.mark.parametrize("engine", ["postgresql", "mysql", "sqlserver", "valkey"])
def test_entire_real_catalog_does_not_crash_on_cloudwatch_without_expr(monkeypatch, engine):
    expected = len(_load_checks()[engine])
    api = make_api(monkeypatch)
    result = api.live_health("test", engine, CTX)
    assert len(result["checks"]) == expected
    assert sum(result["counts"].values()) == expected
    assert not any("check_error" in r.get("note", "") for r in result["checks"])
    for call in api._amp_get.call_args_list:
        assert isinstance(call.args[1]["query"], str)
    if engine != "valkey":
        assert any(r.get("source") == "cloudwatch" for r in result["checks"])
    else:
        api.session.client.assert_not_called()


def test_cloudwatch_actual_writer_dimensions_baseline_and_recent_peak(monkeypatch):
    api = make_api(monkeypatch, [CW], [(NOW - 64*60, 10), (NOW - 20*60, 20), (NOW - 4*60, 90), (NOW - 60, 15)])
    row = api.live_health("test", "mysql", CTX)["checks"][0]
    assert row["status"] == "ABNORMAL" and row["value"] == 15
    assert row["baseline_1h"] == 15 and row["peak_15m"] == 90
    assert len(row["points"]) == 3 and "최근 15m" in row["note"]
    args = api.session.client.return_value.get_metric_data.call_args.kwargs
    assert args["MetricDataQueries"][0]["MetricStat"]["Metric"]["Dimensions"] == [
        {"Name": "DBInstanceIdentifier", "Value": "actual-writer"}]
    api._amp_get.assert_not_called()


@pytest.mark.parametrize("points,note", [([], "no_data"), ([(NOW - 601, 50)], "stale")])
def test_cloudwatch_missing_or_stale_is_unknown_not_zero_or_ok(monkeypatch, points, note):
    api = make_api(monkeypatch, [CW], points)
    row = api.live_health("test", "mysql", CTX)["checks"][0]
    assert row["status"] == "UNKNOWN" and note in row["note"]


@pytest.mark.parametrize("engine,check_id", [("postgresql", "HC-PG-REPL"), ("mysql", "HC-MY-REPL")])
def test_readerless_cluster_replica_lag_is_not_applicable_only_when_confirmed(monkeypatch, engine, check_id):
    lag = {**CW, "id": check_id, "title": "reader 복제 지연", "metric": "AuroraReplicaLagMaximum"}
    for readers, status in [(0, "SKIPPED"), (1, "UNKNOWN"), (None, "UNKNOWN")]:
        api = make_api(monkeypatch, [lag], [])
        monkeypatch.setattr(agent_api, "_load_checks", lambda: {engine: [lag]})
        ctx = {**CTX}
        if readers is not None:
            ctx["reader_count"] = readers
        row = api.live_health("test", engine, ctx)["checks"][0]
        assert row["status"] == status
        if readers == 0:
            assert "해당 없음" in row["note"] and row["value"] is None
            api.session.client.assert_not_called()
        else:
            assert "no_data" in row["note"]
            api.session.client.assert_called()


def test_one_denied_cloudwatch_check_does_not_remove_amp_results(monkeypatch):
    api = make_api(monkeypatch, [CW, PROM])
    api.session.client.return_value.get_metric_data.side_effect = RuntimeError("AccessDenied")
    result = api.live_health("test", "mysql", CTX)
    assert [r["status"] for r in result["checks"]] == ["UNKNOWN", "ABNORMAL"]
    assert "AccessDenied" in result["checks"][0]["note"]


def test_malformed_query_definition_is_isolated(monkeypatch):
    api = make_api(monkeypatch, [{**PROM, "expr": "{missing}"}, CW])
    rows = api.live_health("test", "mysql", CTX)["checks"]
    assert rows[0]["status"] == "UNKNOWN" and rows[1]["status"] == "ABNORMAL"


def test_missing_amp_does_not_block_cloudwatch(monkeypatch):
    api = make_api(monkeypatch, [PROM, CW])
    api.amp_endpoint = None
    rows = api.live_health("test", "mysql", CTX)["checks"]
    assert rows[0]["status"] == "UNKNOWN" and rows[1]["status"] == "ABNORMAL"
    api._amp_get.assert_not_called()


def test_collector_uses_raw_sample_timestamp_and_max_for_redundant_exporters(monkeypatch):
    collector = {"id": "HC-COLLECTOR", "title": "up", "kind": "collector", "expr": "mysql_up{{{L}}}"}
    api = make_api(monkeypatch, [collector])
    original = api._amp_get.side_effect
    def amp(path, params):
        if params["query"].startswith("time()"):
            return {"data": {"result": [{"value": [NOW, "181"]}]}}
        return original(path, params)
    api._amp_get.side_effect = amp
    row = api.live_health("test", "mysql", CTX)["checks"][0]
    assert row["status"] == "UNKNOWN" and "stale" in row["note"]
    queries = [c.args[1]["query"] for c in api._amp_get.call_args_list]
    assert 'time() - max(timestamp(mysql_up{db_instance="exporter-writer"}))' in queries


def test_cache_and_tool_only_checks_do_not_execute_diagnostic_tools(monkeypatch):
    api = make_api(monkeypatch, [{"id": "TOPSQL", "title": "SQL", "kind": "tool", "tool": "get_top_sql"}])
    first = api.live_health("test", "mysql", CTX)
    assert first["counts"]["SKIPPED"] == 1
    assert api.live_health("test", "mysql", CTX) is first
    api.session.client.assert_not_called()
    api._amp_get.assert_not_called()
