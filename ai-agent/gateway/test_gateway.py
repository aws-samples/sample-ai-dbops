"""
AgentCore Gateway MCP 테스트 클라이언트 (IAM SigV4 인증).

사용법:
  AWS_PROFILE=<profile> AWS_REGION=<region> .venv/bin/python test_gateway.py list
  AWS_PROFILE=<profile> AWS_REGION=<region> .venv/bin/python test_gateway.py call diag___get_pg_locks '{"db_identifier":"..."}'
  AWS_PROFILE=<profile> AWS_REGION=<region> .venv/bin/python test_gateway.py smoke   # S0 완료 기준 점검

Gateway URL 은 CloudFormation Export(<ENV_NAME>-GatewayUrl)에서 조회합니다.
"""

import json
import os
import sys

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.httpsession import URLLib3Session

ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
PREFIX = os.environ.get("INFRA_PREFIX", "integrated-db-monitoring")
REGION = os.environ["AWS_REGION"]
# AWS_DEFAULT_PROFILE 가 AWS_PROFILE 보다 우선하는 botocore 동작을 피하기 위해 명시 지정
session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"), region_name=REGION)


def _export(name: str) -> str:
    cfn = session.client("cloudformation")
    for page in cfn.get_paginator("list_exports").paginate():
        for e in page["Exports"]:
            if e["Name"] == name:
                return e["Value"]
    raise SystemExit(f"Export 없음: {name}")


GATEWAY_URL = _export(f"{ENV_NAME}-GatewayUrl")
_req_id = 0


def mcp(method: str, params: dict | None = None) -> dict:
    """JSON-RPC 요청을 SigV4 로 서명해 Gateway 로 전송."""
    global _req_id
    _req_id += 1
    body = json.dumps({"jsonrpc": "2.0", "id": _req_id, "method": method, "params": params or {}})
    req = AWSRequest(method="POST", url=GATEWAY_URL, data=body,
                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    SigV4Auth(session.get_credentials().get_frozen_credentials(), "bedrock-agentcore", REGION).add_auth(req)
    resp = URLLib3Session(timeout=300).send(req.prepare())
    raw = resp.content.decode()
    if resp.status_code >= 400:
        raise SystemExit(f"HTTP {resp.status_code}: {raw[:500]}")
    # SSE 응답이면 data: 라인만 추출
    if raw.lstrip().startswith("event:") or "\ndata:" in raw or raw.startswith("data:"):
        raw = next(l[5:].strip() for l in raw.splitlines() if l.startswith("data:"))
    return json.loads(raw)


def call(tool: str, args: dict) -> dict:
    """도구 호출 결과(text content)를 dict 로 반환."""
    res = mcp("tools/call", {"name": tool, "arguments": args})
    if "error" in res:
        return {"jsonrpc_error": res["error"]}
    content = res["result"].get("content", [])
    text = content[0].get("text", "") if content else ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text, "isError": res["result"].get("isError")}


def list_tools() -> list[dict]:
    """tools/list 는 페이지 단위(nextCursor)로 온다."""
    tools, cursor = [], None
    while True:
        res = mcp("tools/list", {"cursor": cursor} if cursor else {})["result"]
        tools += res["tools"]
        cursor = res.get("nextCursor")
        if not cursor:
            return tools


# 인프라 설정 때문에 아직 데이터가 없는 경우만 SKIP으로 표시한다.
# MySQL 도구의 구조화된 PERFORMANCE_SCHEMA_DISABLED는 권한 거부와 다르다.
_KNOWN_GAPS = ("NotAuthorizedException", "존재하지 않습니다", "PERFORMANCE_SCHEMA_DISABLED")


def smoke() -> None:
    """S0 완료 기준: PG/MySQL writer 직접 조회, SQL Server·Valkey·DynamoDB·AMP 조회, 보안 거부."""
    pg, my = f"{PREFIX}-postgresql-cluster", f"{PREFIX}-mysql-cluster"
    # 인스턴스 이름과 실제 역할은 failover 후 달라질 수 있어 현재 writer 를 조회해서 쓴다
    rds = session.client("rds")
    def _writer(cluster):
        members = rds.describe_db_clusters(DBClusterIdentifier=cluster)["DBClusters"][0]["DBClusterMembers"]
        return next(m["DBInstanceIdentifier"] for m in members if m["IsClusterWriter"])
    pg_w, my_w = _writer(pg), _writer(my)
    mssql, valkey = f"{PREFIX}-sqlserver", f"{PREFIX}-valkey-cluster"
    mssql_dbi = rds.describe_db_instances(DBInstanceIdentifier=mssql)["DBInstances"][0]["DbiResourceId"]

    cases = [
        # (도구, 인자, 기대: ok | deny)
        ("diag___get_database_insight_metrics", {"db_identifier": pg_w, "metric_group": "cpu"}, "ok"),
        ("diag___get_os_metrics", {"db_identifier": my_w}, "ok"),
        ("diag___get_pg_stat_activity", {"db_identifier": pg}, "ok"),
        ("diag___get_pg_locks", {"db_identifier": pg}, "ok"),
        ("diag___get_pg_stat_statements", {"db_identifier": pg, "limit": 3}, "ok"),
        ("diag___get_pg_autovacuum_status", {"db_identifier": pg}, "ok"),
        ("diag___explain_pg_query", {"db_identifier": pg, "sql": "SELECT relname FROM pg_class WHERE oid > 1"}, "ok"),
        ("diag___get_mysql_top_queries", {"db_identifier": my, "limit": 3}, "ok"),
        ("diag___get_mysql_locking_details", {"db_identifier": my}, "ok"),
        ("diag___get_mysql_innodb_status_summary", {"db_identifier": my}, "ok"),
        ("diag___get_mysql_largest_tables", {"db_identifier": my, "limit": 5}, "ok"),
        ("diag___get_sqlserver_cloudwatch_metrics", {"db_instance_id": mssql}, "ok"),
        ("diag___get_sqlserver_db_load", {"dbi_resource_id": mssql_dbi}, "ok"),
        ("diag___list_elasticache_clusters", {}, "ok"),
        ("diag___get_elasticache_node_metrics", {"replication_group_id": valkey}, "ok"),
        ("diag___list_dynamodb_tables", {}, "ok"),
        ("diag___query_prometheus", {"promql": "up"}, "ok"),
        ("diag___get_postgresql_error_log", {"cluster_or_instance_id": pg}, "ok"),
        # 보안 검증 (거부되어야 정상)
        ("diag___get_pg_locks", {"db_identifier": pg_w}, "deny"),  # 인스턴스 식별자는 거부
        ("diag___get_pg_locks", {"db_identifier": my}, "deny"),
        ("diag___get_pg_locks", {}, "deny"),
        ("diag___get_top_sql", {"db_identifier": "some-other-cluster"}, "deny"),
        ("diag___explain_pg_query", {"db_identifier": pg, "sql": "DELETE FROM pg_class"}, "deny"),
        ("diag___get_pg_stat_activity", {"db_identifier": pg, "unexpected": 1}, "deny"),
        ("diag___query_prometheus", {"promql": "up", "amp_endpoint": "https://example.com"}, "deny"),
        ("diag___analyze_log_error_trend", {"log_group": "/aws/lambda/x"}, "deny"),
        ("diag___run_vacuum", {"schema": "workshop_08", "table": "wallet"}, "deny"),
    ]
    failed = 0
    for tool, args, expect in cases:
        r = call(tool, args)
        denied = (any(k in r for k in ("error", "jsonrpc_error")) or r.get("isError") is True
                  or r.get("status") in ("BLOCKED", "REJECTED"))
        good = denied if expect == "deny" else not denied
        gap = expect == "ok" and denied and any(g in str(r.get("error", "")) for g in _KNOWN_GAPS)
        failed += 0 if (good or gap) else 1
        mark = "SKIP" if gap else ("PASS" if good else "FAIL")
        print(f"{mark} {expect:4} {tool:42} {json.dumps(r, ensure_ascii=False, default=str)[:140]}")
    print(f"\n실패 {failed} / 전체 {len(cases)} (SKIP = PI·performance_schema 비활성 또는 로그 내보내기 미설정; 조회 검증 미완료)")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        tools = list_tools()
        for t in tools:
            print(t["name"])
        print(f"total: {len(tools)}")
    elif cmd == "call":
        print(json.dumps(call(sys.argv[2], json.loads(sys.argv[3] if len(sys.argv) > 3 else "{}")),
                         ensure_ascii=False, indent=2, default=str))
    elif cmd == "smoke":
        smoke()
