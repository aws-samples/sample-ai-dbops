"""
콘솔의 AI 스택 배포가 서비스 조사 도구를 Gateway 에 붙이기 전에 돌리는 점검 호출 목록 (smoke.py 의 --calls 파일).

  APP_SIGNALS_SERVICES=<서비스,서비스,…> python console_calls.py > calls.json

calls-sample.json 은 예제 서비스 이름(order-api 등)이 적힌 워크스테이션용 목록이다. 콘솔은 사용자가 고른 서비스를
조사 대상으로 쓰므로 같은 종류의 호출을 그 이름으로 만든다. 표준 라이브러리만 쓰고 AWS 를 부르지 않는다.

  - 고른 서비스(앞에서 MAX_SERVICES 개)마다: 트레이스 찾기, 오퍼레이션별 성능. 둘 다 환경을 함께 넘기는 호출이다.
    이름만으로 서비스를 찾는 도구(query_service_metrics)는 성공을 기대하는 호출에 넣지 않는다: 같은 이름의 서비스가
    다른 클러스터에도 있으면 서버가 "also exists outside the allowed environment" 로 거절하는 것이 맞는 동작이고
    (실환경 2026-12-01: 다른 테스트 클러스터에 같은 이름의 서비스가 있어 점검이 여기서 멈췄다), 그것은 배포의 결함이
    아니다. 조사 때 에이전트는 그 거절 문장이 가리키는 get_endpoint_performance 를 쓴다
  - 범위 밖 요청이 거절되는지: 다른 환경, 와일드카드, 이 환경에 없는 서비스·SLO, 제어 경로(/chaos), 없는 도구
모든 호출은 기대와 다르면 점검 실패다 (smoke.py 의 blocking 기본값). 결과에 계정 ID·사설 IP·DB 엔드포인트가 남아
있는지는 smoke.py 가 호출마다 본다.
"""

import json
import os
import re
import sys

MAX_SERVICES = 5
SERVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,58}")      # 콘솔의 contract.SERVICE_NAME_RE 와 같다
FOREIGN_ENVIRONMENT = "eks:not-this-cluster/default"
UNKNOWN_SERVICE = "not-a-service-of-this-environment"
UNKNOWN_SLO = "not-an-slo-of-this-environment"


def parse_services(raw) -> list:
    """쉼표로 이은 서비스 이름 → 목록. 비어 있거나 모양이 틀리면 ValueError."""
    names = [name for name in str(raw or "").split(",") if name]
    if not names or len(set(names)) != len(names) or any(not SERVICE_RE.fullmatch(name) for name in names):
        raise ValueError("APP_SIGNALS_SERVICES: comma-separated service names (letters, digits, hyphen)")
    return names


def build_calls(services: list) -> list:
    """smoke.py 의 호출 목록. {{environment}} 와 {{now…}} 는 smoke.py 가 호출 직전에 채운다."""
    first = services[0]
    key = {"Type": "Service", "Name": first, "Environment": "{{environment}}"}
    calls = [{"name": "list_monitored_services", "arguments": {}, "expect_text": "\"allowed_environments\""}]
    for name in services[:MAX_SERVICES]:
        calls += [
            {"name": "find_traces", "expect_text": "\"root_cause_summary\"",
             "arguments": {"service_name": name, "environment": "{{environment}}", "max_results": 5}},
            {"name": "get_endpoint_performance",
             "arguments": {"service_name": name, "environment": "{{environment}}", "hours": 1}},
        ]
    calls += [
        {"name": "get_group_dependencies", "arguments": {"group_name": "{{environment}}"}},
        {"name": "list_slos", "arguments": {"key_attributes": {"$json": key}}},
        # ── 범위 밖 요청은 거절된다 ──
        {"name": "find_traces", "expect_error": True, "expect_text": "is not an allowed environment",
         "arguments": {"service_name": first, "environment": FOREIGN_ENVIRONMENT}},
        {"name": "find_traces", "expect_error": True, "expect_text": "wildcards are not accepted",
         "arguments": {"service_name": "*"}},
        {"name": "find_traces", "expect_error": True, "expect_text": "Invalid argument: service_name",
         "arguments": {"service_name": first + "\" OR service(\"x\")"}},
        {"name": "get_xray_trace", "expect_error": True, "expect_text": "trace_ids: expected",
         "arguments": {"trace_ids": "not-a-trace-id"}},
        {"name": "query_service_metrics", "expect_error": True,
         "expect_text": "is not a service of the allowed environment",
         "arguments": {"service_name": UNKNOWN_SERVICE, "metric_name": "Latency"}},
        {"name": "query_service_metrics", "expect_error": True, "expect_text": "hours must be an integer from 1 to 24",
         "arguments": {"service_name": first, "metric_name": "Latency", "hours": 168}},
        {"name": "get_endpoint_performance", "expect_error": True, "expect_text": "is not an allowed environment",
         "arguments": {"service_name": first, "environment": FOREIGN_ENVIRONMENT}},
        {"name": "get_endpoint_performance", "expect_error": True, "expect_text": "this server excludes",
         "arguments": {"service_name": first, "operation": "GET /chaos"}},
        {"name": "list_change_events", "expect_error": True, "expect_text": "is not an allowed environment",
         "arguments": {"start_time": "{{now-3h}}", "end_time": "{{now}}", "service_key_attributes": {
             "Type": "Service", "Name": first, "Environment": FOREIGN_ENVIRONMENT}}},
        {"name": "audit_services", "expect_error": True, "expect_text": "wildcards are not accepted", "arguments": {
            "service_targets": {"$json": [{"Type": "service", "Data": {"Service": {"Type": "Service", "Name": "*"}}}]},
            "start_time": "{{now-30m}}", "end_time": "{{now}}"}},
        {"name": "get_slo", "expect_error": True, "expect_text": "is not an SLO of an allowed service",
         "arguments": {"slo_id": UNKNOWN_SLO}},
        {"name": "list_slos", "expect_error": True, "expect_text": "is not a service of the allowed environment",
         "arguments": {"key_attributes": {"$json": {"Type": "Service", "Name": UNKNOWN_SERVICE}}}},
        {"name": "get_group_dependencies", "expect_error": True, "expect_text": "is not an allowed environment",
         "arguments": {"group_name": FOREIGN_ENVIRONMENT}},
        {"name": "create_instrumentation", "expect_error": True, "expect_text": "Unknown tool", "arguments": {}},
    ]
    return calls


def summarize(summary: dict) -> str:
    """smoke.py 가 출력한 요약(JSON) → 작업 로그에 남길 한 줄. 도구 결과의 글은 싣지 않는다."""
    tools = summary.get("tools") or {}
    calls = summary.get("calls") or []
    return (f"tools {tools.get('count')} (policy match: {bool(tools.get('matches_policy'))}), "
            f"calls {len(calls)}, failures {len(summary.get('failures') or [])}, "
            f"warnings {len(summary.get('warnings') or [])}")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--summary"]:
        # smoke.py 의 출력 파일을 읽어 한 줄과 실패 사유(호출 이름과 기대와 다른 점)만 출력한다
        try:
            summary = json.loads(open(argv[1], encoding="utf-8").read())
        except (OSError, ValueError, IndexError):
            print("smoke summary: unreadable")
            return 1
        print("smoke summary: " + summarize(summary))
        for line in (summary.get("failures") or [])[:20]:
            print("  failure: " + str(line)[:300])
        return 0
    try:
        services = parse_services(os.environ.get("APP_SIGNALS_SERVICES"))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    json.dump(build_calls(services), sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
