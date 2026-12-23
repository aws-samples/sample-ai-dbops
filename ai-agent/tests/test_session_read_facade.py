import base64
import importlib.util
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture
def facade():
    path = Path(__file__).resolve().parents[1] / "workflow/src/session_read.py"
    spec = importlib.util.spec_from_file_location("session_read_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.Session"), patch.dict(os.environ, {"JOURNAL_TABLE": "owned-journal"}):
        spec.loader.exec_module(module)
    return module


def stored_plan(facade, action="MY_KILL_BLOCKING"):
    facade._journal.get_item.side_effect = [
        {"Item": {"target": {"engine": "mysql", "cluster_id": "owned-mysql"}}},
        {"Item": {"executable_steps": [{"step_id": "s1", "action": action, "params": {"thread_id": 42}}]}},
    ]


@pytest.mark.parametrize("extra", [{"tool": "execute_sql"}, {"db_identifier": "other-db"}, {"thread_id": 99}])
def test_caller_cannot_select_tool_database_or_thread(facade, extra):
    assert facade.lambda_handler({"incident_id": "INC-1", "step_id": "s1", **extra}, None)["status"] == "ERROR"
    facade._journal.get_item.assert_not_called()
    facade._lambda.invoke.assert_not_called()


def test_unrelated_plan_action_never_invokes_diag(facade):
    stored_plan(facade, action="PG_VACUUM")
    assert facade.lambda_handler({"incident_id": "INC-1", "step_id": "s1"}, None)["status"] == "UNSUPPORTED"
    facade._lambda.invoke.assert_not_called()


def test_only_stored_blocker_is_returned(facade):
    stored_plan(facade)
    facade._lambda.invoke.return_value = {"Payload": io.BytesIO(json.dumps({
        "observed_at": "2026-11-17T00:00:00Z",
        "lock_waits": [
            {"blocking_thread_id": 42, "waiting_thread_id": 7, "schema_name": "workshop_01",
             "table_name": "orders", "blocking_user": "loadgen"},
            {"blocking_thread_id": 99, "waiting_thread_id": 8, "blocking_user": "other-user"},
        ],
    }).encode())}
    with patch.dict(os.environ, {"DIAG_FUNCTION": "owned-diag"}):
        result = facade.lambda_handler({"incident_id": "INC-1", "step_id": "s1"}, None)
    assert result["status"] == "OK" and result["thread_id"] == 42
    assert result["waiting_sessions"] == [7] and result["session"]["user"] == "loadgen"
    call = facade._lambda.invoke.call_args.kwargs
    assert call["FunctionName"] == "owned-diag"
    assert json.loads(call["Payload"]) == {"db_identifier": "owned-mysql"}
    assert json.loads(base64.b64decode(call["ClientContext"])) == {
        "custom": {"bedrockAgentCoreToolName": "diag___get_mysql_locking_details"}}
    assert all(call.kwargs["ConsistentRead"] for call in facade._journal.get_item.call_args_list)


def test_empty_lock_waits_are_not_proof_when_performance_schema_is_off(facade):
    """performance_schema 가 꺼진 DB 에서는 대기 쌍이 늘 0건이다: "막고 있지 않음" 이 아니라 "확인할 수 없음" 으로 알린다."""
    for flag, known in ((False, False), (True, True), (None, True)):       # 예전 진단 Lambda 는 이 값을 주지 않는다
        stored_plan(facade)
        body = {"observed_at": None, "lock_waits": []}
        if flag is not None:
            body["performance_schema_enabled"] = flag
        facade._lambda.invoke.return_value = {"Payload": io.BytesIO(json.dumps(body).encode())}
        with patch.dict(os.environ, {"DIAG_FUNCTION": "owned-diag"}):
            result = facade.lambda_handler({"incident_id": "INC-1", "step_id": "s1"}, None)
        assert result["status"] == "OK" and result["is_blocking"] is False and result["blocking_known"] is known, flag


def test_missing_plan_does_not_query_database(facade):
    facade._journal.get_item.return_value = {}
    assert facade.lambda_handler({"incident_id": "INC-unknown", "step_id": "s1"}, None)["status"] == "NOT_FOUND"
    facade._lambda.invoke.assert_not_called()
