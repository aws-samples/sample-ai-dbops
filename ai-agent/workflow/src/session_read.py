"""Fixed read facade for the approval UI; caller cannot select a tool or database."""
import base64
import json
import os
import re

import boto3

_session = boto3.Session()
_journal = _session.resource("dynamodb").Table(os.environ["JOURNAL_TABLE"])
_lambda = _session.client("lambda")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")


def lambda_handler(event, context):
    if not isinstance(event, dict) or set(event) != {"incident_id", "step_id"}:
        return {"status": "ERROR", "error": "Only incident_id and step_id are accepted"}
    incident_id, step_id = event["incident_id"], event["step_id"]
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in (incident_id, step_id)):
        return {"status": "ERROR", "error": "Invalid incident or step identifier"}
    meta = _journal.get_item(Key={"pk": incident_id, "sk": "META"}, ConsistentRead=True).get("Item") or {}
    plan = _journal.get_item(Key={"pk": incident_id, "sk": "PLAN"}, ConsistentRead=True).get("Item") or {}
    step = next((item for item in plan.get("executable_steps", []) if item.get("step_id") == step_id), None)
    if not meta or not step:
        return {"status": "NOT_FOUND"}
    if step.get("action") != "MY_KILL_BLOCKING":
        return {"status": "UNSUPPORTED", "action": step.get("action")}
    target = meta.get("target") or {}
    db_id = target.get("cluster_id") or target.get("instance_id") or target.get("target_id")
    try:
        thread_id = int((step.get("params") or {}).get("thread_id", 0))
    except (TypeError, ValueError):
        thread_id = 0
    if target.get("engine") != "mysql" or not db_id or thread_id < 1:
        return {"status": "ERROR", "error": "The stored plan does not identify a MySQL blocking session"}
    # The sole downstream operation is fixed here. No event/context value may
    # override it, and the diagnostic handler additionally checks its allowlist.
    client_context = base64.b64encode(json.dumps({
        "custom": {"bedrockAgentCoreToolName": "diag___get_mysql_locking_details"}
    }).encode()).decode()
    response = _lambda.invoke(
        FunctionName=os.environ["DIAG_FUNCTION"], ClientContext=client_context,
        Payload=json.dumps({"db_identifier": db_id}).encode())
    with response["Payload"] as body_stream:
        body = json.loads(body_stream.read() or b"{}")
    if response.get("FunctionError") or body.get("error"):
        return {"status": "ERROR", "error": str(body.get("error") or body.get("errorMessage") or "Session query failed")[:300]}
    rows = [row for row in body.get("lock_waits", [])
            if str(row.get("blocking_thread_id")) == str(thread_id)]
    result = {
        "status": "OK", "thread_id": thread_id, "observed_at": body.get("observed_at"),
        "truncated": bool(body.get("truncated") or body.get("_truncated")),
        "is_blocking": bool(rows),
        # performance_schema 가 꺼진 DB 에서는 대기 쌍을 볼 수 없다: "막고 있지 않음" 이 아니라 "확인할 수 없음" 이다
        "blocking_known": body.get("performance_schema_enabled") is not False,
        "waiting_sessions": sorted({row["waiting_thread_id"] for row in rows if row.get("waiting_thread_id") is not None}),
        "tables": sorted({f"{row.get('schema_name')}.{row.get('table_name')}" for row in rows}),
    }
    if rows:
        result["session"] = {key: rows[0].get("blocking_" + key) for key in (
            "user", "host", "db", "command", "time_sec", "trx_state", "trx_started",
            "rows_locked", "rows_modified", "query", "info", "duration_sec")}
    return result
