"""
인시던트 시작/조회 CLI (콘솔 전 단계의 시험 도구).

사용법:
  AWS_PROFILE=<p> AWS_REGION=<r> python start_incident.py start <target_id> "증상 설명" [--wait]
  AWS_PROFILE=<p> AWS_REGION=<r> python start_incident.py show <incident_id>      # Journal 요약 + 리포트 출력
  AWS_PROFILE=<p> AWS_REGION=<r> python start_incident.py list                      # 최근 실행 목록
"""

import argparse
import json
import os
import sys
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key

ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"), region_name=os.environ["AWS_REGION"])
cfn, sfn, s3 = session.client("cloudformation"), session.client("stepfunctions"), session.client("s3")


def _output(key: str) -> str:
    outs = cfn.describe_stacks(StackName=f"{ENV_NAME}-workflow")["Stacks"][0]["Outputs"]
    return next(o["OutputValue"] for o in outs if o["OutputKey"] == key)


def start(target_id: str, symptom: str, wait: bool, at: str = "") -> None:
    arn = _output("StateMachineArn")
    me = session.client("sts").get_caller_identity()["Arn"]
    name = f"{target_id[-40:]}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    payload = {"target_id": target_id, "symptom": symptom, "source": "cli", "requested_by": me}
    if at:
        payload["incident_time"] = at   # 증상이 보인 시각 → 조사 시간창 기준 (workflow/src/window.py)
    ex = sfn.start_execution(stateMachineArn=arn, name=name, input=json.dumps(payload, ensure_ascii=False))
    print(f"execution: {ex['executionArn']}")
    if not wait:
        return
    while True:
        d = sfn.describe_execution(executionArn=ex["executionArn"])
        if d["status"] != "RUNNING":
            break
        time.sleep(10)
        print(".", end="", flush=True)
    print(f"\nstatus: {d['status']}")
    print(d.get("output") or json.dumps({"error": d.get("error"), "cause": d.get("cause")}, ensure_ascii=False))


def show(incident_id: str) -> None:
    table = session.resource("dynamodb").Table(_output("JournalTableName"))
    items = table.query(KeyConditionExpression=Key("pk").eq(incident_id))["Items"]
    for it in items:
        if it["sk"].startswith("STEP#"):
            print(f"step  {it['step']:14} {it['duration_ms']} ms")
    meta = next((i for i in items if i["sk"] == "META"), {})
    print(f"status: {meta.get('status')}  root_cause: {meta.get('root_cause_hypothesis')}")
    ref = meta.get("report_ref")
    if ref:
        bucket, key = ref.removeprefix("s3://").split("/", 1)
        print("\n" + s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode())


def list_runs() -> None:
    arn = _output("StateMachineArn")
    for e in sfn.list_executions(stateMachineArn=arn, maxResults=15)["executions"]:
        print(f"{e['startDate']:%Y-%m-%d %H:%M:%S}  {e['status']:10} {e['name']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("target_id")
    s.add_argument("symptom", nargs="?", default="")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--at", default="", help="증상이 보인 시각 (ISO 8601 UTC, 예: 2026-11-09T12:00:00Z)")
    sub.add_parser("show").add_argument("incident_id")
    sub.add_parser("list")
    a = ap.parse_args()
    {"start": lambda: start(a.target_id, a.symptom, a.wait, a.at), "show": lambda: show(a.incident_id),
     "list": list_runs}[a.cmd]()
    sys.exit(0)
