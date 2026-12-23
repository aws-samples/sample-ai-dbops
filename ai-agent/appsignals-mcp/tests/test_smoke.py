"""점검 클라이언트(smoke.py)의 판정과 calls-sample.json 시험.

앞쪽 시험은 표준 라이브러리만 쓴다. 마지막 시험은 calls-sample.json 전체를 프로세스 안의 서버에 보내 본다
(상위 패키지가 설치된 환경에서만 실행하고 없으면 SKIP, 가짜 AWS 클라이언트).
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

import shapes
import smoke
import tool_policy
import trace_finder

ROOT = Path(__file__).resolve().parents[1]
CALLS = json.loads((ROOT / "calls-sample.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 11, 17, 11, 45, tzinfo=timezone.utc)


def result(text, is_error=False):
    out = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["isError"] = True
    return out


# ───────────────────────────── 자리표시자 ─────────────────────────────

def test_placeholders_are_filled_at_call_time():
    context = {"now": NOW, "environment": "eks:shop-cluster/shop, eks:shop-cluster/batch",
               "trace_ids": ["1-a", "1-b", "1-c"], "foreign_trace_id": ""}
    arguments = {"start_time": "{{now-30m}}", "end_time": "{{now}}", "older": "{{now-3h}}", "n": 5, "flag": True,
                 "environment": "{{environment}}", "trace_ids": "{{trace_ids}}",
                 "service_targets": {"$json": [{"Type": "service", "Data": {"Service": {
                     "Name": "order-api", "Environment": "{{environment}}"}}}]},
                 "service_key_attributes": {"Name": "order-api", "Environment": "{{environment}}"}}
    assert smoke.resolve(arguments, context) == {
        "start_time": "2026-11-17 11:15:00", "end_time": "2026-11-17 11:45:00", "older": "2026-11-17 08:45:00",
        "n": 5, "flag": True, "environment": "eks:shop-cluster/shop", "trace_ids": "1-a,1-b",
        "service_targets": '[{"Type":"service","Data":{"Service":{"Name":"order-api",'
                           '"Environment":"eks:shop-cluster/shop"}}}]',
        "service_key_attributes": {"Name": "order-api", "Environment": "eks:shop-cluster/shop"}}
    with pytest.raises(smoke.Skip, match="SMOKE_FOREIGN_TRACE_ID"):
        smoke.resolve({"trace_ids": "{{foreign_trace_id}}"}, context)
    with pytest.raises(smoke.Skip, match="no trace id"):
        smoke.resolve("{{trace_ids}}", {**context, "trace_ids": []})
    with pytest.raises(ValueError, match="APP_SIGNALS_ENVIRONMENT"):
        smoke.resolve("{{environment}}", {**context, "environment": ""})
    with pytest.raises(ValueError, match="unknown placeholder"):
        smoke.resolve("{{tomorrow}}", context)
    assert smoke.resolve("{{ not a placeholder }} {x}", context) == "{{ not a placeholder }} {x}"


# ───────────────────────────── 결과 판정 ─────────────────────────────

def test_check_call_accepts_expected_results():
    row, problems = smoke.check_call({"name": "list_slos"}, result("No Service Level Objectives found"), NOW)
    assert problems == [] and row["isError"] is False and row["identifiers"] == []
    refused = "Error executing tool get_slo: APPSIGNALS_TOOL_ERROR: Out of scope: slo_id 'x' is not an SLO"
    row, problems = smoke.check_call({"name": "get_slo", "expect_error": True, "expect_text": "is not an SLO"},
                                     result(refused, True), NOW)
    assert problems == [] and row["has_marker"] is True


@pytest.mark.parametrize("call, response, problem", [
    ({"name": "get_slo", "expect_error": True}, result("fine"), "isError=False, expected True"),
    ({"name": "get_slo"}, result("APPSIGNALS_TOOL_ERROR: x", True), "isError=True, expected False"),
    ({"name": "get_slo", "expect_error": True}, result("Unknown tool: get_slo", True),
     "failure text has no APPSIGNALS_TOOL_ERROR"),
    ({"name": "get_slo"}, result("ok APPSIGNALS_TOOL_ERROR"), "successful result contains APPSIGNALS_TOOL_ERROR"),
    ({"name": "get_slo", "expect_text": "Attainment"}, result("something else"), "text does not contain"),
    ({"name": "get_slo"}, result("ARN account " + shapes.ACCOUNT), "result contains 12-digit account id"),
    ({"name": "get_slo"}, result("peer " + shapes.private_ip()), "result contains private IPv4 address"),
    ({"name": "get_slo"}, result("db " + shapes.rds_host()), "result contains database endpoint host"),
    ({"name": "get_slo"}, {**result("ok"), "structuredContent": {"x": 1}}, "structuredContent"),
    ({"name": "find_traces"}, result("not json"), "find_traces result is not JSON"),
    ({"name": "find_traces"}, result('{"traces":[],"service_name":"x","root_cause_summary":[]}'),
     "not in the contract order"),
    ({"name": "find_traces"}, result('{"service_name":"x","traces":[]}'), "not in the contract order"),
    ({"name": "query_service_metrics"}, result("Recent Values:\n• 11/17 20:40: Average: 1.00 Milliseconds\n"),
     "'Recent Values' times are not UTC"),
])
def test_check_call_reports_what_differs(call, response, problem):
    _, problems = smoke.check_call(call, response, NOW)
    assert any(problem in item for item in problems), problems


def test_find_traces_result_is_checked_against_the_contract():
    text = trace_finder.find_traces(shapes.FakeXRay(), service_name="order-api", environment=shapes.ENVIRONMENT,
                                    scrub=tool_policy.redact, now=NOW)
    row, problems = smoke.check_call({"name": "find_traces"}, result(tool_policy.redact(text)), NOW)
    assert problems == []
    assert row["root_cause_groups"] == 3 and row["summary_end_in_preview"] <= 1100
    assert row["trace_ids"][0] == shapes.TRACE_ALLOWED and len(row["trace_ids"]) == 5
    # 요약이 미리보기 밖에서 끝나면 실패로 본다
    late = json.loads(text)
    late["service_name"] = "s" * 1200
    _, problems = smoke.check_call({"name": "find_traces"}, result(json.dumps(late, separators=(",", ":"))), NOW)
    assert any("ends at preview offset" in item for item in problems)


def test_recent_values_are_compared_with_utc_now():
    text = ("Summary:\n• Latest: 1.00\n\nRecent Values:\n• 11/17 11:38: Average: 1.00 ms\n"
            "• 11/17 11:44: Average: 2.00 ms\n")
    assert smoke.recent_values_are_utc(text, NOW) is True
    assert smoke.recent_values_are_utc(text.replace("11:44", "20:44"), NOW) is False  # KST 로 찍힌 값 (미래)
    assert smoke.recent_values_are_utc(text.replace("11:44", "12:44"), NOW) is False  # 한 시간 앞선 시간대
    assert smoke.recent_values_are_utc(text.replace("11:44", "10:50"), NOW) is True   # 구간 안의 오래된 값
    assert smoke.recent_values_are_utc(text.replace("11:44", "09:44"), NOW) is False  # hours=1 구간 밖
    assert smoke.recent_values_are_utc(text.replace("11:44", "09:44"), NOW, hours=3) is True
    assert smoke.recent_values_are_utc("No data points found for metric 'Fault'", NOW) is None
    assert smoke.recent_values_are_utc("Recent Values:\n• 13/40 11:44: x\n", NOW) is False
    row, problems = smoke.check_call({"name": "query_service_metrics"}, result(text.replace("11:44", "05:44")),
                                     NOW, {"hours": 6})
    assert problems == [] and row["recent_values_utc"] is True


# ───────────────────────────── 호출 순서, label, 건너뛰기 ─────────────────────────────

class RecordingClient:
    """rpc 호출을 기록하고 정해 둔 결과를 돌려주는 가짜 클라이언트."""

    def __init__(self, results=None):
        self.sent, self.results = [], results or {}

    def rpc(self, label, method, params=None, *, version=None):
        self.sent.append((label, method, params))
        if method == "tools/list":
            return {"tools": [{"name": name, "inputSchema": {}} for name in tool_policy.expected_tool_names()]}
        return self.results.get(label, result("ok")) if method == "tools/call" else {}


def test_labels_number_each_call_of_a_tool_and_skipped_calls_stay_out_of_calls():
    refusal = result("Error executing tool get_xray_trace: APPSIGNALS_TOOL_ERROR: Invalid argument: x", True)
    calls = [{"name": "get_slo", "arguments": {"slo_id": "a"}},
             {"name": "get_xray_trace", "arguments": {"trace_ids": "1-a"}},
             {"name": "get_xray_trace", "expect_error": True, "arguments": {"trace_ids": "bad"}},
             {"name": "get_xray_trace", "expect_error": True, "optional": True,
              "arguments": {"trace_ids": "{{foreign_trace_id}}"}},
             {"name": "get_xray_trace", "arguments": {"trace_ids": "{{trace_ids}}"}},
             {"name": "get_slo", "arguments": {"slo_id": "b"}}]
    client = RecordingClient({"call-get_xray_trace-2": refusal})
    summary = smoke.run_checks(client, calls, clock=lambda: NOW)
    sent = [label for label, method, _ in client.sent if method == "tools/call"]
    assert sent == ["call-get_slo-1", "call-get_xray_trace-1", "call-get_xray_trace-2", "call-get_slo-2"]
    assert [row["label"] for row in summary["calls"]] == sent
    assert [(row["label"], row["isError"], row["expect_error"]) for row in summary["calls"]][2] == (
        "call-get_xray_trace-2", True, True)
    # 건너뛴 두 건: 선택(optional) 호출은 실패가 아니고, 필수 호출은 실패다
    assert [row["label"] for row in summary["skipped"]] == ["call-get_xray_trace-3", "call-get_xray_trace-4"]
    assert summary["failures"] == ["call-get_xray_trace-4: skipped (no trace id from an earlier find_traces call)"]
    # --repeat 로 다시 돌려도 번호가 이어진다
    again = RecordingClient()
    smoke.run_checks(again, calls[:1], repeat=3, clock=lambda: NOW)
    assert [label for label, method, _ in again.sent if method == "tools/call"] == [
        "call-get_slo-1", "call-get_slo-2", "call-get_slo-3"]


def test_missing_environment_stops_before_any_request(monkeypatch, tmp_path, capsys):
    assert smoke.needs_environment(CALLS) is True
    assert smoke.needs_environment([{"name": "get_slo", "arguments": {"slo_id": "x", "n": 1}}]) is False
    assert smoke.needs_environment([{"name": "list_slos", "arguments": {"key_attributes": {"$json": {
        "Environment": "{{environment}}"}}}}]) is True

    def no_client(*args, **kwargs):
        raise AssertionError("a client was created although the environment is missing")

    monkeypatch.setattr(smoke, "Client", no_client)
    out = tmp_path / "evidence"
    arguments = ["smoke.py", "--url", "http://127.0.0.1:9/mcp", "--calls", str(ROOT / "calls-sample.json"),
                 "--out", str(out)]
    monkeypatch.setattr("sys.argv", arguments)
    for value in (None, "", " , "):
        if value is None:
            monkeypatch.delenv("APP_SIGNALS_ENVIRONMENT", raising=False)
        else:
            monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", value)
        assert smoke.main() == 2
        assert "set APP_SIGNALS_ENVIRONMENT" in capsys.readouterr().err
    assert not out.exists()  # 증적 폴더도 만들지 않았다


# ───────────────────────────── calls-sample.json ─────────────────────────────

def test_sample_calls_cover_every_tool_and_every_scope_rule():
    exposed = set(tool_policy.expected_tool_names())
    allowed = {c["name"] for c in CALLS if not c.get("expect_error")}
    refused = {c["name"] for c in CALLS if c.get("expect_error")}
    assert {c["name"] for c in CALLS} - exposed == {"create_instrumentation"}  # 제거한 도구는 부를 수 없다
    # SLO 는 이 점검 시점에 아직 없다 → get_slo, audit_slos 는 거부되는 호출만 둔다
    assert allowed == exposed - {"get_slo", "audit_slos"}
    assert refused - {"create_instrumentation"} == exposed - {"list_monitored_services"}
    assert all(c.get("expect_text") for c in CALLS if c.get("expect_error"))
    # 세 예제 서비스가 모두 쓰인다
    text = json.dumps(CALLS)
    for service in shapes.SERVICES:
        assert f'"{service}"' in text or f'\\"{service}\\"' in text, service
    # 감사 도구는 계측된 서비스에서 검증되지 않았다 → 결과가 달라도 점검을 멈추지 않는다
    assert {c["name"] for c in CALLS if c.get("blocking") is False} == {"audit_services", "audit_service_operations"}
    assert [c["name"] for c in CALLS if c.get("optional")] == ["get_xray_trace"]


def test_sample_calls_file_names_no_account_or_cluster():
    raw = (ROOT / "calls-sample.json").read_text(encoding="utf-8")
    assert tool_policy.find_identifiers(raw) == []
    assert "arn:aws" not in raw and "recording" not in raw
    # 환경 값은 자리표시자로만 쓴다 (거부 시험용 가짜 환경 값 하나는 예외)
    environments = set(re.findall(r"eks:[A-Za-z0-9_-]+/[a-z0-9-]+", raw))
    assert environments == {"eks:not-this-cluster/default"}


def test_sample_calls_pass_against_the_server_in_process(server, monkeypatch):
    from starlette.testclient import TestClient

    import main

    reference = [{"MetricName": name, "Namespace": "ApplicationSignals", "MetricType": name.upper(),
                  "Dimensions": [{"Name": "Environment", "Value": shapes.ENVIRONMENT}]}
                 for name in ("Latency", "Fault", "Error")]
    signals = shapes.FakeSignals(responses={
        "get_service": {"Service": {"MetricReferences": reference}},
        "list_service_operations": {"ServiceOperations": [{"Name": "POST /orders", "MetricReferences": reference}]},
        "list_entity_events": shapes.change_events(3),
        "list_service_dependencies": {"ServiceDependencies": []},
        "list_audit_findings": {"AuditFindings": []},
        "list_service_dependents": {"ServiceDependents": []},
    })
    xray, cloudwatch = shapes.FakeXRay(), shapes.FakeCloudWatch()
    shapes.install_clients(monkeypatch, signals=signals, xray=xray, cloudwatch=cloudwatch)
    main.SCOPE.clear_cache()

    class LocalClient:
        def __init__(self, http):
            self.http, self.sent = http, []

        def rpc(self, label, method, params=None, *, version=None):
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
            if version and method != "initialize":
                headers["MCP-Protocol-Version"] = version
            self.sent.append((label, params))
            response = self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": len(self.sent),
                                                                     "method": method, "params": params or {}})
            assert response.status_code == 200, response.text
            data = next(line[5:] for line in response.text.splitlines() if line.startswith("data:")) \
                if "text/event-stream" in response.headers["content-type"] else response.text
            return json.loads(data).get("result") or {}

    app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, host=shapes.ALL_INTERFACES)
    with TestClient(app, base_url="http://runtime.test") as http:
        client = LocalClient(http)
        summary = smoke.run_checks(client, CALLS, environment=shapes.ENVIRONMENT, clock=lambda: NOW)
        # 허용 환경 밖의 trace id 를 주면 건너뛰던 호출도 실행된다
        foreign = smoke.run_checks(LocalClient(http), [c for c in CALLS if c.get("optional")],
                                   environment=shapes.ENVIRONMENT, foreign_trace_id=shapes.TRACE_FOREIGN,
                                   clock=lambda: NOW)
    main.SCOPE.clear_cache()

    assert summary["failures"] == [] and summary["warnings"] == [], (summary["failures"], summary["warnings"])
    assert summary["tools"]["count"] == 12 and summary["tools"]["matches_policy"] is True
    assert summary["tools"]["definitions_bytes"] <= 24000
    rows = summary["calls"]
    # SMOKE_FOREIGN_TRACE_ID 가 없을 때 건너뛰는 한 건은 calls 가 아니라 skipped 에 남는다 (get_xray_trace 의 세 번째 호출)
    assert summary["skipped"] == [{"label": "call-get_xray_trace-3", "reason": "SMOKE_FOREIGN_TRACE_ID is not set",
                                   "expect_error": True}]
    assert len(rows) == len(CALLS) - 1 and all("isError" in row for row in rows)
    labels = [row["label"] for row in rows]
    assert len(set(labels)) == len(labels)  # 같은 도구를 여러 번 불러도 label 이 겹치지 않는다
    assert labels == [label for label, _ in client.sent if label.startswith("call-")]  # 보낸 요청과 1:1
    assert sum(1 for row in rows if row.get("isError")) == sum(1 for c in CALLS if c.get("expect_error")) - 1
    assert all(row["has_marker"] for row in rows if row.get("isError"))
    assert all(row["identifiers"] == [] for row in rows)
    # 도구의 정상 호출 행은 그 도구의 실제 결과다 (건너뛴 호출이 0자짜리 성공으로 덮어쓰지 않는다)
    positive = [row for row in rows if row["label"].startswith("call-get_xray_trace-") and not row["expect_error"]]
    assert [row["label"] for row in positive] == ["call-get_xray_trace-1"] and positive[0]["text_chars"] > 500
    # 자리표시자가 채워진 채로 서버에 갔다 (같은 도구의 첫 호출을 본다)
    sent = {}
    for label, params in client.sent:
        sent.setdefault(label, params["arguments"] if label.startswith("call-") else params)
    assert sent["call-get_xray_trace-1"] == {
        "trace_ids": f"{shapes.TRACE_ALLOWED},{shapes.TRACE_ALLOWED[:-1]}2"}  # 바로 앞 find_traces 의 id 두 개
    assert sent["call-list_change_events-1"] == {
        "start_time": "2026-11-17 08:45:00", "end_time": "2026-11-17 11:45:00",
        "service_key_attributes": shapes.key_attributes("order-api")}
    assert json.loads(sent["call-list_slos-1"]["key_attributes"]) == shapes.key_attributes("order-api")
    assert sent["call-get_group_dependencies-1"] == {"group_name": shapes.ENVIRONMENT}
    # 거부된 호출은 AWS 데이터 호출을 만들지 않았다: 데이터 호출은 허용된 호출의 것뿐이다
    assert signals.violations == []
    assert set(signals.data_calls()) == {"get_service", "list_service_operations", "list_entity_events",
                                         "list_service_dependencies", "list_audit_findings",
                                         "list_service_dependents"}

    assert foreign["failures"] == [] and foreign["calls"][0]["isError"] is True
    assert "no segment in an allowed environment" in foreign["calls"][0]["text_head"]
