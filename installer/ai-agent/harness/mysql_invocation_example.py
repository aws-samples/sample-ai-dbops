"""
AgentCore Harness 호출 예시 — Aurora MySQL

boto3를 사용하여 MySQL DB Operations Agent Harness를 프로그래밍 방식으로 호출합니다.
EventBridge → Lambda → 이 코드 형태로 자동화할 수 있습니다.
"""

import json
import uuid
from datetime import datetime, timezone

import boto3


def invoke_mysql_db_agent(
    message: str,
    context: dict | None = None,
    session_id: str | None = None,
    harness_id: str = "mysql-db-operations-agent",
    region: str = "us-west-2",
) -> dict:
    """
    MySQL DB Operations Agent Harness를 호출합니다.

    Args:
        message: Agent에게 전달할 자연어 메시지
        context: 추가 컨텍스트 (alarm 정보, db_identifier 등)
        session_id: 세션 ID (동일 인시던트 내 연속 대화 시 재사용)
        harness_id: Harness 이름 또는 ARN
        region: AWS 리전

    Returns:
        Agent 응답 딕셔너리
    """
    client = boto3.client("bedrock-agentcore", region_name=region)

    if session_id is None:
        session_id = str(uuid.uuid4())

    input_payload = {
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if context:
        input_payload["context"] = context

    response = client.invoke_agent_runtime(
        agentRuntimeArn=harness_id,
        runtimeSessionId=session_id,
        payload=json.dumps(input_payload).encode('utf-8'),
    )

    result = {
        "session_id": session_id,
        "output": json.loads(response["output"]),
        "stop_reason": response.get("stopReason"),
        "usage": response.get("usage"),
    }

    return result


def handle_mysql_cloudwatch_alarm(event: dict) -> dict:
    """
    CloudWatch Alarm → EventBridge → Lambda에서 호출되는 핸들러.

    Aurora MySQL 관련 alarm을 처리합니다.
    alarm_name은 반드시 "aiops-mysql-" prefix를 가져야 합니다.

    Args:
        event: EventBridge 이벤트 (CloudWatch Alarm State Change)

    Returns:
        Agent 응답
    """
    detail = event.get("detail", {})
    alarm_name = detail.get("alarmName", "Unknown")
    state = detail.get("state", {})
    reason = state.get("reason", "No reason provided")

    # alarm prefix 검증
    if not alarm_name.startswith("aiops-mysql-"):
        return {
            "status": "skipped",
            "reason": f"Alarm '{alarm_name}' does not have 'aiops-mysql-' prefix. Ignoring.",
        }

    # DB identifier 추출 (alarm dimension에서)
    configuration = detail.get("configuration", {})
    metrics = configuration.get("metrics", [{}])
    dimensions = {}
    if metrics:
        metric_stat = metrics[0].get("metricStat", {}).get("metric", {})
        dimensions = metric_stat.get("dimensions", {})

    db_identifier = dimensions.get("DBClusterIdentifier", "")

    # DB identifier 없으면 ERROR (fallback 금지)
    if not db_identifier:
        return {
            "status": "error",
            "reason": "DBClusterIdentifier not found in alarm dimensions. "
                      "Cannot determine target cluster. Manual intervention required.",
        }

    # Agent 호출 메시지 구성
    message = (
        f"CloudWatch Alarm '{alarm_name}'이 트리거되었습니다.\n"
        f"이유: {reason}\n"
        f"DB Cluster: {db_identifier}\n"
        f"Engine: Aurora MySQL\n\n"
        f"Evidence Chain 방법론에 따라 근본 원인을 분석하고, "
        f"적절한 조치를 수행해주세요.\n\n"
        f"주요 확인 사항:\n"
        f"1. get_top_queries()로 rows_examined가 높은 쿼리 확인\n"
        f"2. get_locking_details()로 Lock contention 확인\n"
        f"3. get_innodb_status_summary()로 전반적 상태 확인\n"
        f"4. wait event 패턴 분석 (io/table/sql/handler = missing index 의심)"
    )

    context = {
        "alarm_name": alarm_name,
        "alarm_reason": reason,
        "db_identifier": db_identifier,
        "db_engine": "aurora-mysql",
        "event_time": event.get("time", datetime.now(timezone.utc).isoformat()),
        "source": "cloudwatch_alarm",
    }

    # 동일 alarm에 대해 세션 유지
    session_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{alarm_name}-{db_identifier}"))

    return invoke_mysql_db_agent(
        message=message,
        context=context,
        session_id=session_id,
    )


def handle_mysql_scheduled_check(db_identifier: str) -> dict:
    """
    정기 스케줄(매시간)에 의한 MySQL health check 호출.

    Args:
        db_identifier: Aurora MySQL 클러스터 식별자

    Returns:
        Agent 응답
    """
    message = (
        f"정기 health check를 수행해주세요.\n"
        f"DB Cluster: {db_identifier}\n"
        f"Engine: Aurora MySQL\n\n"
        f"다음 항목을 점검하세요:\n"
        f"1. get_top_queries() — Full Table Scan 쿼리 (examine_to_return_ratio > 1000)\n"
        f"2. get_unused_indexes() — 미사용 인덱스 (write overhead)\n"
        f"3. get_redundant_indexes() — 중복 인덱스 (삭제 후보)\n"
        f"4. get_tables_without_primary_keys() — PK 없는 테이블 (복제 영향)\n"
        f"5. get_index_table_bloat() — InnoDB free space 높은 테이블\n"
        f"6. get_locking_details() — 현재 Lock contention\n"
        f"7. get_innodb_status_summary() — Buffer Pool, connections, slow queries\n\n"
        f"문제 발견 시 Evidence Chain을 구축하고 적절히 조치하세요."
    )

    context = {
        "db_identifier": db_identifier,
        "db_engine": "aurora-mysql",
        "check_type": "scheduled_health_check",
        "source": "eventbridge_schedule",
    }

    return invoke_mysql_db_agent(
        message=message,
        context=context,
    )


# --- 직접 실행 예시 ---
if __name__ == "__main__":
    # 예시 1: CPU 알람 대응 (Missing Index 시나리오)
    print("=" * 60)
    print("예시 1: Aurora MySQL CPU 알람 — Missing Index")
    print("=" * 60)

    result = invoke_mysql_db_agent(
        message=(
            "CPU가 85%입니다. wait/io/table/sql/handler가 Top Wait Event입니다.\n"
            "원인을 진단하고 조치해주세요."
        ),
        context={
            "alarm_name": "aiops-mysql-cpu-high",
            "db_identifier": "auroramysql-dat302",
            "db_engine": "aurora-mysql",
            "timestamp": "2026-08-24T02:00:00Z",
        },
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))

    # 예시 2: 정기 Health Check
    print("\n" + "=" * 60)
    print("예시 2: 정기 Health Check")
    print("=" * 60)

    result = handle_mysql_scheduled_check("auroramysql-dat302")
    print(json.dumps(result, indent=2, ensure_ascii=False))

    # 예시 3: Lock Contention 알람
    print("\n" + "=" * 60)
    print("예시 3: Lock Contention 알람")
    print("=" * 60)

    result = invoke_mysql_db_agent(
        message=(
            "InnoDB row_lock_waits가 급증하고 있습니다.\n"
            "Threads_running도 평소 5에서 40으로 증가했습니다.\n"
            "Lock contention을 진단하고 blocking 쿼리를 식별해주세요."
        ),
        context={
            "alarm_name": "aiops-mysql-lock-wait",
            "db_identifier": "auroramysql-dat302",
            "db_engine": "aurora-mysql",
            "timestamp": "2026-08-24T03:15:00Z",
        },
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
