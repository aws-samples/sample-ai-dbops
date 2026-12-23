"""
후속 질문(agent_api.ask)의 인시던트 종류별 도구 허용 목록과 프롬프트 오프라인 시험. Harness·S3 는 가짜 객체.

  DB 인시던트          → 진단 타깃 도구만 (diag___*) + prompts/ask.md, 대상 정보 키는 이전 그대로
  애플리케이션 인시던트 → Application Signals 타깃 도구만 (appsignals___*) + prompts/application/ask.md, 서비스 키
  애플리케이션 프롬프트 파일이 없는 배포(중앙 콘솔 번들) → error 이벤트, Harness 호출 없음

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_app_ask.py
"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))

import agent_api  # noqa: E402
from agent_api import AgentApi  # noqa: E402

INC = "INC-20261118T015700Z-1a2b3c4d"
DB_TARGET = {"target_id": "example-postgresql-cluster", "engine": "postgresql", "engine_version": "16.4",
             "writer_instance": "example-postgresql-1", "cluster_id": "example-postgresql-cluster", "instance_id": None,
             "amp_instance_label": "example-postgresql-writer", "grade": "gold",
             "server_id": "111122223333/ap-northeast-2/example-postgresql-cluster", "role": "writer"}
APP_TARGET = {"target_id": "svc-order-api", "engine": "application",
              "server_id": "111122223333/ap-northeast-2/svc-order-api", "amp_instance_label": "", "grade": "gold",
              "grade_basis": "app_services.json", "service": "order-api", "environment": "eks:example-eks/shop",
              "namespace": "shop", "depends_on": ["inventory-service", "payment-service"],
              "stores": ["Aurora MySQL (database shop)", "Valkey (keys product:*)"], "role": "service", "status": "n/a",
              "tool_args": {"service_name": "order-api", "environment": "eks:example-eks/shop",
                            "service_key_attributes": {"Type": "Service", "Name": "order-api",
                                                       "Environment": "eks:example-eks/shop"}}}


def incident(target: dict) -> dict:
    return {"incident_id": INC, "meta": {"target": target, "signal": {"symptom": "오류와 응답 지연"},
                                         "window": {"start": "2026-11-18T01:42:00Z", "end": "2026-11-18T01:57:00Z"},
                                         "status": "Recommendation only"},
            "inv": {"verdict": "root_cause_found", "hypotheses": []}, "hc": {"results": []}}


def make_api():
    api = AgentApi.__new__(AgentApi)
    api.harness_arn = "example-harness"
    api.bucket = "example-journal"
    api.s3 = Mock()
    api.s3.list_objects_v2.return_value = {"Contents": []}
    api._chat_cache = {}
    api.agentcore = Mock()
    api.agentcore.invoke_harness.return_value = {"stream": [
        {"contentBlockDelta": {"delta": {"text": "답"}, "contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}}]}
    return api


def ask(api, target: dict):
    events = list(api.ask(incident(target), "왜 느려졌나요?", "alice"))
    return events, api.agentcore.invoke_harness.call_args


def test_allowlist_constants_are_target_scoped():
    assert agent_api.ASK_DB_TOOLS == ["@dbops/diag___*"]
    assert agent_api.ASK_APP_TOOLS == ["@dbops/appsignals___*"]
    # 게이트웨이 전체(@dbops)를 주는 목록은 더 이상 없다
    assert "@dbops" not in agent_api.ASK_DB_TOOLS + agent_api.ASK_APP_TOOLS


@pytest.mark.parametrize("engine", ["postgresql", "mysql", "sqlserver", "valkey"])
def test_db_incident_gets_diag_tools_and_the_existing_prompt(engine):
    api = make_api()
    events, call = ask(api, {**DB_TARGET, "engine": engine})
    assert [name for name, _ in events] == ["delta", "done"]
    kwargs = call.kwargs
    assert kwargs["allowedTools"] == ["@dbops/diag___*"]
    assert kwargs["systemPrompt"] == [{"text": agent_api.ASK_PROMPT.read_text(encoding="utf-8")}]
    assert kwargs["runtimeSessionId"].startswith(INC + "-ask-") and kwargs["maxIterations"] == agent_api.ASK_BUDGET + 4
    # 대상 정보 키는 이전과 같다 (서비스용 키가 섞이지 않는다)
    target = json.loads(kwargs["messages"][0]["content"][0]["text"])["incident"]["target"]
    assert list(target) == ["target_id", "engine", "engine_version", "writer_instance", "cluster_id", "instance_id",
                            "amp_instance_label", "grade"]
    assert target["writer_instance"] == "example-postgresql-1"


def test_incident_without_engine_is_treated_as_db():
    api = make_api()
    _, call = ask(api, {})
    assert call.kwargs["allowedTools"] == ["@dbops/diag___*"]


def test_application_incident_gets_appsignals_tools_and_its_own_prompt(tmp_path, monkeypatch):
    prompt = tmp_path / "application" / "ask.md"
    prompt.parent.mkdir()
    prompt.write_text("애플리케이션 후속 질문 프롬프트 (시험용)", encoding="utf-8")
    monkeypatch.setattr(agent_api, "APP_ASK_PROMPT", prompt)
    api = make_api()
    events, call = ask(api, APP_TARGET)
    assert [name for name, _ in events] == ["delta", "done"]
    kwargs = call.kwargs
    assert kwargs["allowedTools"] == ["@dbops/appsignals___*"]
    assert kwargs["systemPrompt"] == [{"text": "애플리케이션 후속 질문 프롬프트 (시험용)"}]
    target = json.loads(kwargs["messages"][0]["content"][0]["text"])["incident"]["target"]
    assert list(target) == ["target_id", "engine", "service", "environment", "depends_on", "stores", "tool_args", "grade"]
    assert target["service"] == "order-api" and target["tool_args"]["service_key_attributes"]["Name"] == "order-api"
    # 계정이 들어 있는 server_id 는 에이전트 입력에 넣지 않는다 (DB 대상과 같은 원칙)
    assert "server_id" not in target
    # 질문 기록은 이전과 같은 자리에 남는다
    key = api.s3.put_object.call_args.kwargs["Key"]
    assert key.startswith(f"journal/{INC}/chat/")


def test_application_prompt_path_is_fixed_and_only_read_on_use():
    assert agent_api.APP_ASK_PROMPT == CONSOLE.parent / "harness-project" / "prompts" / "application" / "ask.md"
    assert agent_api.ASK_PROMPT == CONSOLE.parent / "harness-project" / "prompts" / "ask.md"


def test_application_incident_without_prompt_file_makes_no_harness_call(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_api, "APP_ASK_PROMPT", tmp_path / "application" / "ask.md")     # 중앙 콘솔 번들: 파일 없음
    api = make_api()
    events, _ = ask(api, APP_TARGET)
    assert events == [("error", {"error": "애플리케이션 인시던트의 후속 질문은 통합 콘솔에서만 지원합니다"})]
    api.agentcore.invoke_harness.assert_not_called()
    api.s3.put_object.assert_not_called()
    # DB 인시던트는 같은 배포에서도 그대로 동작한다
    events, call = ask(api, DB_TARGET)
    assert [name for name, _ in events] == ["delta", "done"] and call.kwargs["allowedTools"] == ["@dbops/diag___*"]


def test_missing_harness_export_still_answers_first():
    api = make_api()
    api.harness_arn = None
    events = list(api.ask(incident(APP_TARGET), "q", "alice"))
    assert events == [("error", {"error": "Harness Export 가 없습니다"})]
