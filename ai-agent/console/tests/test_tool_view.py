"""
도구 결과 요약(tool_view.summarize) 오프라인 시험. 입력 모양은 실제 진단 도구 응답에서 가져왔다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tool_view  # noqa: E402

CHECKS = {"HC-PG-CPU": {"id": "HC-PG-CPU", "abnormal": (">=", 80)}, "HC-MY-CPU": {"id": "HC-MY-CPU", "abnormal": (">=", 80)}}
LONG_SQL_UNIT = "SELECT count(*) FROM big_events WHERE payload LIKE '%a%'"     # 표에서 잘리는 긴 SQL 의 한 조각


def env(inner) -> dict:
    """Harness 도구 응답 포장"""
    return {"status": "success", "toolUseId": "tooluse_x", "content": [{"text": json.dumps(inner)}]}


def cpu(values):
    return {"metric_group": "cpu", "description": "CPU Utilization (%)", "db_identifier": "pg-writer",
            "period": {"start": "2026-11-08T01:25:00+00:00", "end": "2026-11-08T01:55:00+00:00", "minutes": 30},
            "datapoints": [{"timestamp": f"2026-11-08T01:{25 + i:02d}:00+00:00", "value": v} for i, v in enumerate(values)]}


def test_unwrap_envelope_and_string():
    assert tool_view.unwrap(env({"a": 1})) == {"a": 1}
    assert tool_view.unwrap(json.dumps(env({"a": 1}))) == {"a": 1}
    assert tool_view.unwrap("not json") == "not json"


def test_series_stats_and_status_ok():
    v = tool_view.summarize(env(cpu([8.09, 6.75, 6.48, 8.87, 7.0])), "postgresql", CHECKS)
    assert v["title"] == "CPU Utilization (%)" and v["subject"] == "pg-writer" and v["period"]["minutes"] == 30
    s = v["sections"][0]
    assert s["kind"] == "series" and s["name"] == "CPU Utilization (%)" and s["unit"] == "%"
    assert s["max"] == 8.87 and s["max_at"] == "2026-11-08T01:28:00Z"
    assert s["min"] == 6.48 and s["min_at"] == "2026-11-08T01:27:00Z"
    assert round(s["avg"], 2) == 7.44 and s["interval_s"] == 60 and s["n"] == 5
    assert s["status"] == {"state": "ok", "rule": "HC-PG-CPU >= 80", "threshold": 80}


def test_series_abnormal_and_no_status_without_threshold():
    v = tool_view.summarize(env(cpu([50, 85])), "postgresql", CHECKS)
    assert v["sections"][0]["status"]["state"] == "abnormal"
    aas = {**cpu([0.1, 0.5]), "description": "Average Active Sessions (AAS)", "metric_group": "db_load"}
    assert "status" not in tool_view.summarize(env(aas), "postgresql", CHECKS)["sections"][0]


def test_series_downsampled():
    v = tool_view.summarize(env({"description": "x", "datapoints": [
        {"timestamp": 1794175800 + i * 60, "value": i} for i in range(200)]}))
    assert len(v["sections"][0]["points"]) <= tool_view.MAX_POINTS


def test_prometheus_matrix():
    data = {"status": "success", "result_type": "matrix", "result": [
        {"metric": {"db_instance": "pg-writer"}, "values": [[1794175800, "47579.7"], [1794176100, "291666.6"]]}]}
    s = tool_view.summarize(env(data))["sections"][0]
    assert s["kind"] == "series" and s["name"] == "db_instance=pg-writer" and s["max"] == 291666.6


def test_table_rows_and_head_kv():
    data = {"db_identifier": "pg-writer", "sort_by": "execution_time", "sql_count": 2, "sql_list": [
        {"sql_id": "D8CD", "sql_text": LONG_SQL_UNIT * 5, "db_load": 0.3,
         "calls_per_sec": 1.2, "extra": {"nested": 1}},
        {"sql_id": "AAAA", "sql_text": "SELECT 1", "db_load": 0.01, "calls_per_sec": 10}]}
    v = tool_view.summarize(env(data))
    kinds = [s["kind"] for s in v["sections"]]
    assert kinds == ["kv", "table"]
    assert v["sections"][0]["items"] == [["sql_count", 2]]          # 머리 키(db_identifier, sort_by)는 제외
    t = v["sections"][1]
    assert t["name"] == "sql_list" and t["columns"] == ["sql_id", "sql_text", "db_load", "calls_per_sec"]
    assert t["total"] == 2 and t["rows"][0][1].endswith("…")


def test_kv_status_from_cpu_key():
    data = {"db_identifier": "pg", "os_metrics": {"cpu_utilization_pct": 5.2, "freeablememory": 3136.8}}
    s = tool_view.summarize(env(data), "postgresql", CHECKS)["sections"][0]
    assert s["kind"] == "kv" and s["name"] == "os_metrics"
    assert s["status"] == {"cpu_utilization_pct": {"state": "ok", "rule": "HC-PG-CPU >= 80"}}


def test_explain_plan_tree():
    data = {"plan": [{"Plan": {"Node Type": "Aggregate", "Total Cost": 89074.4, "Plans": [
        {"Node Type": "Gather", "Workers Planned": 2, "Plans": [
            {"Node Type": "Seq Scan", "Relation Name": "big_events", "Total Cost": 88000.1,
             "Filter": "(payload ~~ '%a%'::text)"}]}]}}]}
    lines = tool_view.summarize(env(data))["sections"][0]["lines"]
    assert [(x["depth"], x["node"]) for x in lines] == [(0, "Aggregate"), (1, "Gather"), (2, "Seq Scan")]
    assert lines[2]["relation"] == "big_events" and lines[1]["workers"] == 2


def test_error_and_truncated_preview():
    v = tool_view.summarize(env({"error": "TypeError: unsupported operand", "tool": "get_pg_relation_statistics"}))
    assert v["sections"] == [{"kind": "error", "message": "TypeError: unsupported operand"}]
    # 이전 조사: 1,500자에서 잘린 미리보기 → 요약 없이 원문
    cut = json.dumps(env(cpu([1.0] * 30)))[:1500]
    v = tool_view.summarize(cut)
    assert v["sections"][0]["kind"] == "text" and v["raw"] == cut


def test_promql_title_unit_and_single_series_name():
    q = 'max by (db_instance) (rate(pg_stat_database_temp_bytes{db_instance="w"}[5m]))'
    assert tool_view.promql_title(q) == ("temp 파일 쓰기량 · pg_stat_database_temp_bytes", "B/s")
    data = {"status": "success", "result_type": "matrix", "result": [
        {"metric": {"db_instance": "w"}, "values": [[1794175800, "46000"], [1794176100, "46000"], [1794176400, "291666"]]}]}
    v = tool_view.summarize(env(data), tool_input=json.dumps({"promql": q}))
    s = v["sections"][0]
    assert v["title"] == s["name"] == "temp 파일 쓰기량 · pg_stat_database_temp_bytes"
    assert s["unit"] == "B/s" and s["labels"] == "db_instance=w" and v["query"] == q
    assert s["median"] == 46000 and round(s["peak_ratio"], 1) == 6.3


def test_unit_inference():
    assert tool_view._unit("aws_rds_cpuutilization_average") == "%"
    assert tool_view._unit("pg_stat_activity_max_tx_duration_seconds") == "s"
    assert tool_view._unit("pg_stat_database_xact_commit", "rate(pg_stat_database_xact_commit[5m])") == "/s"
    assert tool_view._unit("pg_up") is None


def test_truncated_input_still_gives_promql():
    cut = json.dumps({"promql": 'max(rate(pg_stat_database_temp_bytes{db_instance="w"}[5m]))', "minutes": 30})[:70]
    data = {"result_type": "matrix", "result": [{"metric": {}, "values": [[1, "1"], [61, "2"]]}]}
    v = tool_view.summarize(env(data), tool_input=cut)
    assert v["title"].startswith("temp 파일 쓰기량")
