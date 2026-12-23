#!/usr/bin/env python3
"""Verify current exporter metrics through AMP and the AMG data source."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote, urlencode, urlparse
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler, OpenerDirector,
                            ProxyHandler, Request, UnknownHandler)
import uuid

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
import yaml

METRICS = {"mysql": "mysql_up", "postgresql": "pg_up", "sqlserver": "mssql_up",
           "oracle": "oracledb_up", "redis": "redis_up"}
DYNAMODB = "aws_dynamodb_consumed_read_capacity_units_sum"


def query_plan(pods, dynamodb):
    selected = defaultdict(list)
    for pod in pods["items"]:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        name = pod["metadata"]["name"]
        metric = METRICS.get(pod["metadata"].get("labels", {}).get("exporter-type"))
        if metric:
            if not re.fullmatch(r"[a-z0-9-]+", name):
                raise ValueError("Unexpected exporter Pod name")
            selected[metric].append(name)
    terms = []
    for metric, names in selected.items():
        selector = metric + "{pod=~" + json.dumps("|".join(sorted(names))) + "}"
        terms.append(f"(({selector} == 1) and ((time() - timestamp({selector})) < 300))")
    if dynamodb:
        terms.append(f"(({DYNAMODB} >= 0) and ((time() - timestamp({DYNAMODB})) < 300))")
    if not terms:
        raise ValueError("검증할 exporter Pod와 DynamoDB 대상이 없습니다.")
    return " or ".join(terms), {name for names in selected.values() for name in names}


def missing_series(response, expected_pods, dynamodb):
    if response.get("status") != "success":
        raise ValueError("Prometheus 조회 실패: " + str(response.get("error", response.get("status"))))
    rows = response.get("data", {}).get("result")
    if not isinstance(rows, list):
        raise ValueError("Prometheus 응답에 시계열 목록이 없습니다.")
    healthy = {row.get("metric", {}).get("pod") for row in rows
               if float(row["value"][1]) == 1}
    missing = sorted(expected_pods - healthy)
    if dynamodb and not any(row.get("metric", {}).get("__name__") == DYNAMODB
                            and math.isfinite(float(row["value"][1])) for row in rows):
        missing.append("DynamoDB CloudWatch metric")
    return missing


def open_https(request, timeout):
    """https 요청만 연다(AMP · AMG 엔드포인트). 처리기는 urlopen 기본 opener 에서 https 에 필요한 것만 남겼다."""
    if urlparse(request.full_url).scheme != "https":
        raise ValueError("https 엔드포인트가 아닙니다: " + request.full_url)
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), HTTPSHandler(), HTTPDefaultErrorHandler(), HTTPRedirectHandler(),
                    HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def read_json(request):
    with open_https(request, timeout=20) as response:
        return json.load(response)


def verify(config, amp_id, amg_id):
    region = config["aws_region"]
    session = boto3.Session(region_name=region)
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != config["aws_account_id"]:
        raise ValueError("검증 계정과 배포 계정이 다릅니다.")
    amp = session.client("amp").describe_workspace(workspaceId=amp_id)["workspace"]
    grafana = session.client("grafana")
    amg = grafana.describe_workspace(workspaceId=amg_id)["workspace"]
    if amp["status"]["statusCode"] != "ACTIVE" or amg["status"] != "ACTIVE":
        raise ValueError("AMP 또는 AMG가 ACTIVE 상태가 아닙니다.")
    pods = json.loads(subprocess.check_output([
        "kubectl", "get", "pods", "-n", "db-monitoring", "-l", "component=database-exporter",
        "-o", "json"], text=True))
    dynamodb = bool(config["databases"].get("dynamodb"))
    query, expected = query_plan(pods, dynamodb)
    configured = sum(len(config["databases"].get(key, [])) for key in (
        "aurora_mysql", "aurora_postgresql", "rds_sqlserver", "rds_oracle", "elasticache_redis"))
    if len(expected) < configured:
        raise ValueError("설정한 DB 수보다 exporter Pod 수가 적습니다.")

    accounts = [account for page in grafana.get_paginator("list_workspace_service_accounts").paginate(
        workspaceId=amg_id) for account in page["serviceAccounts"]]
    account = next((account["id"] for account in accounts
                    if account["name"] == "installer-verification"), None)
    if not account:
        account = grafana.create_workspace_service_account(
            workspaceId=amg_id, name="installer-verification", grafanaRole="VIEWER")["id"]
    token = grafana.create_workspace_service_account_token(
        workspaceId=amg_id, serviceAccountId=account,
        name="verify-" + uuid.uuid4().hex[:16], secondsToLive=300)["serviceAccountToken"]
    results = {}
    try:
        def amp_query():
            # SigV4 canonical query values require %20 for spaces, not form '+'.
            url = amp["prometheusEndpoint"].rstrip("/") + "/api/v1/query?" + urlencode(
                {"query": query}, quote_via=quote)
            request = AWSRequest(method="GET", url=url)
            SigV4Auth(session.get_credentials().get_frozen_credentials(), "aps", region).add_auth(request)
            return read_json(Request(url, headers=dict(request.headers.items())))

        def grafana_query():
            url = ("https://" + amg["endpoint"] +
                   "/api/datasources/proxy/uid/aiops-amp/api/v1/query?" + urlencode({"query": query}))
            return read_json(Request(url, headers={"Authorization": "Bearer " + token["key"]}))

        pending = {"AMP": amp_query, "AMG": grafana_query}
        for attempt in range(5):
            for name, call in list(pending.items()):
                try:
                    response = call()
                except Exception as error:
                    raise ValueError(f"{name} 조회 실패: {error}") from None
                missing = missing_series(response, expected, dynamodb)
                if not missing:
                    results[name] = {"status": "passed", "exporter_pods": len(expected), "dynamodb": dynamodb}
                    print(f"{name}: 현재 exporter {len(expected)}개와 선택한 DynamoDB의 최신 지표 조회 성공", flush=True)
                    del pending[name]
                else:
                    results[name] = {"status": "missing", "targets": missing}
            if not pending:
                return results
            if attempt < 4:
                time.sleep(15)
        raise ValueError("관리형 수집 경로에 최신 지표가 없습니다: " + json.dumps(results, ensure_ascii=False))
    finally:
        try:
            grafana.delete_workspace_service_account_token(
                workspaceId=amg_id, serviceAccountId=account, tokenId=token["id"])
        except Exception as error:
            print(f"검증용 token 정리 실패 (5분 후 만료): {type(error).__name__}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--amp", required=True)
    parser.add_argument("--amg", required=True)
    args = parser.parse_args()
    record = {"time": datetime.now(timezone.utc).isoformat(), "status": "failed"}
    output = Path(__file__).resolve().parents[1] / ".generated/managed-verification.json"
    try:
        config = yaml.safe_load(Path(args.config).read_text())
        record.update(results=verify(config, args.amp, args.amg), status="passed")
    except Exception as error:
        record["error"] = str(error)
        print("관리형 백엔드 검증 실패: " + str(error), flush=True)
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(record, ensure_ascii=False, indent=2))
    raise SystemExit(0 if record["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
