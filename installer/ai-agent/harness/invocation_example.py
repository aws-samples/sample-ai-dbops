"""
AgentCore Harness 호출 예시 — Production Multi-DB Operations Agent.

이 스크립트는 Bedrock Agent Runtime을 통해 에이전트를 호출하는 방법을 보여줍니다.
EventBridge 알람 이벤트 또는 수동 진단 요청을 시뮬레이션합니다.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import boto3


def invoke_agent(
    agent_id: str,
    prompt: str,
    session_id: str | None = None,
    region: str = "ap-northeast-2",
) -> dict[str, Any]:
    """Bedrock Agent Runtime을 통해 에이전트 호출.

    Args:
        agent_id: AgentCore에 등록된 에이전트 ID.
        prompt: 사용자/시스템 프롬프트 (진단 요청).
        session_id: 세션 ID (대화 유지용, None이면 새 세션).
        region: AWS 리전.

    Returns:
        에이전트 응답 딕셔너리.
    """
    client = boto3.client("bedrock-agentcore", region_name=region)

    if session_id is None:
        session_id = str(uuid.uuid4())

    response = client.invoke_agent_runtime(
        agentRuntimeArn=agent_id,

        runtimeSessionId=session_id,
        payload=prompt.encode('utf-8'),
    )

    # 스트리밍 응답 조합
    completion = ""
    for event in response["completion"]:
        if "chunk" in event:
            chunk_data = event["chunk"]
            if "bytes" in chunk_data:
                completion += chunk_data["bytes"].decode("utf-8")

    return {
        "session_id": session_id,
        "completion": completion,
    }


def simulate_alarm_event() -> str:
    """EventBridge CloudWatch 알람 이벤트를 진단 요청으로 변환.

    실제 운영에서는 EventBridge → Lambda → Agent 호출 파이프라인으로 동작합니다.
    """
    alarm_event = {
        "source": "aws.cloudwatch",
        "detail-type": "CloudWatch Alarm State Change",
        "detail": {
            "alarmName": "prod-aurora-mysql-cpu-high",
            "state": {"value": "ALARM"},
            "configuration": {
                "metrics": [
                    {
                        "metricName": "CPUUtilization",
                        "namespace": "AWS/RDS",
                        "dimensions": {"DBInstanceIdentifier": "prod-mysql-writer"},
                    }
                ]
            },
            "previousState": {"value": "OK"},
        },
    }

    # 알람 이벤트 → 에이전트 프롬프트 변환
    detail = alarm_event["detail"]
    instance = detail["configuration"]["metrics"][0]["dimensions"]["DBInstanceIdentifier"]
    metric = detail["configuration"]["metrics"][0]["metricName"]

    prompt = (
        f"[ALARM] {detail['alarmName']} triggered.\n"
        f"Instance: {instance}\n"
        f"Metric: {metric}\n"
        f"State: {detail['previousState']['value']} → {detail['state']['value']}\n\n"
        f"3중 데이터 소스를 활용하여 Root Cause를 진단하고 권장 조치를 제시하세요.\n"
        f"Evidence Chain을 구성하여 교차 검증 결과를 포함하세요."
    )
    return prompt


def simulate_manual_diagnosis() -> str:
    """수동 진단 요청 시뮬레이션."""
    return (
        "prod-pg-writer 인스턴스에서 최근 30분간 응답 시간이 느려졌다는 보고가 있습니다.\n"
        "CloudWatch, Prometheus, DB Direct를 모두 활용하여 원인을 진단해주세요.\n"
        "엔진: aurora-postgresql\n"
        "인스턴스: prod-pg-writer"
    )


def simulate_scheduled_check() -> str:
    """정기 헬스체크 시뮬레이션 (EventBridge Scheduled Rule)."""
    return (
        "정기 헬스체크를 수행하세요.\n"
        "대상 인스턴스: prod-mysql-writer, prod-pg-writer, prod-sqlserver-primary\n"
        "각 인스턴스에 대해:\n"
        "1. CloudWatch에서 지난 1시간 핵심 메트릭 확인\n"
        "2. Prometheus에서 엔진별 내부 메트릭 확인\n"
        "3. 이상 발견 시 DB Direct로 상세 진단\n"
        "4. Evidence Chain 형태로 보고"
    )


# ─────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # 실제 에이전트 ID로 교체하세요
    AGENT_ID = "XXXXXXXXXX"

    print("=" * 70)
    print("AI DBOps Production Agent — Invocation Example")
    print("=" * 70)

    # 시나리오 선택
    scenarios = {
        "1": ("CloudWatch 알람 이벤트 대응", simulate_alarm_event),
        "2": ("수동 진단 요청", simulate_manual_diagnosis),
        "3": ("정기 헬스체크", simulate_scheduled_check),
    }

    print("\n시나리오를 선택하세요:")
    for key, (desc, _) in scenarios.items():
        print(f"  [{key}] {desc}")

    choice = input("\n선택 (1/2/3): ").strip() or "1"
    desc, prompt_fn = scenarios.get(choice, scenarios["1"])

    prompt = prompt_fn()
    print(f"\n─── 시나리오: {desc} ───")
    print(f"Prompt:\n{prompt}\n")

    # 에이전트 호출
    print("─── Agent 호출 중... ───")
    result = invoke_agent(
        agent_id=AGENT_ID,
        prompt=prompt,
    )

    print(f"\nSession ID: {result['session_id']}")
    print(f"\n─── Agent 응답 ───\n")
    print(result["completion"])
