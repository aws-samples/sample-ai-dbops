"""
워크플로 단계 Lambda 공통 기능: Journal(DynamoDB/S3) 기록, 진단 도구 호출, 대상 설정.

Journal 테이블 키
  pk = incident_id,   sk = META | SIGNAL#<ts> | HC | INV | REPORT | STEP#<ts>#<name>
  pk = TARGET#<id>,   sk = OPEN       (대상별 진행 중 인시던트 잠금, FR-IN-05)
"""

import base64
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3

JOURNAL_TABLE = os.environ.get("JOURNAL_TABLE", "")
JOURNAL_BUCKET = os.environ.get("JOURNAL_BUCKET", "")
DIAG_FUNCTION = os.environ.get("DIAG_FUNCTION", "")
NOTIFY_TOPIC_ARN = os.environ.get("NOTIFY_TOPIC_ARN", "")
TTL_DAYS = 90

_ddb = boto3.resource("dynamodb")
_s3 = boto3.client("s3")
_lambda = boto3.client("lambda")

_CONFIG_DIR = Path(__file__).resolve().parent / "config"

try:
    import target_registry            # 꾸러미에서는 같은 폴더에 있다 (build.py 가 security/target_registry.py 를 복사)
except ImportError:                   # 저장소에서 직접 들여올 때 (테스트)
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location(
        "target_registry", Path(__file__).resolve().parents[2] / "security" / "target_registry.py")
    target_registry = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(target_registry)


#: 조사 결과(모델이 쓰는 글)의 언어. 조사를 시작한 요청의 language 를 따르고, 없으면 배포 기본값(DBOPS_LANGUAGE), 그것도 없으면 한국어
LANGUAGES = ("ko", "en")


def output_language(value: Any = None) -> str:
    for candidate in (value, os.environ.get("DBOPS_LANGUAGE")):
        if isinstance(candidate, str) and candidate.strip().lower() in LANGUAGES:
            return candidate.strip().lower()
    return LANGUAGES[0]


#: 영어 조사의 메시지에 함께 싣는 지시. 프롬프트와 그 예시가 한국어라서 "language": "en" 과 프롬프트의 한 문장만으로는
#: 일부 글이 한국어로 나온다 (실환경 2026-12-15: 서비스 조사의 가설·검증 요약·권고, 조치 계획의 rollback 문구).
#: 한국어 조사의 메시지는 전과 같다 (이 항목이 없다).
ENGLISH_OUTPUT = ("Write every free-text string of your answer in English: titles, statements, summaries, reasons, plans, "
                  "recommendations, gaps. The instructions and their examples are written in Korean; do not copy their "
                  "language. Keep identifiers, SQL, metric names and the fixed values the instructions define as they are.")


def language_fields(value: Any = None) -> dict:
    """모델에게 보내는 메시지의 언어 항목: language, 그리고 영어일 때는 output_language (위 지시)."""
    language = output_language(value)
    return {"language": language, **({"output_language": ENGLISH_OUTPUT} if language == "en" else {})}



def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_targets() -> dict[str, dict]:
    """조사 대상. 빌드할 때 넣은 목록(config/targets.json)에, 실행 중에 읽는 대상 목록을 더한다.

    AIOPS_TARGETS_S3 가 없으면 빌드할 때의 목록만 쓴다 (예전 동작). 있으면 콘솔이 모니터링 대상으로 만든 목록이
    DB · 캐시 대상을 정한다: 모니터링 대상이 늘어도 다시 배포하지 않는다. 빌드할 때의 목록에는 애플리케이션 대상이 남는다.
    """
    baked = json.loads((_CONFIG_DIR / "targets.json").read_text(encoding="utf-8"))["targets"]
    if not target_registry.configured():
        return baked
    return {**baked, **target_registry.workflow_targets()}


def action_enabled(target_id: str) -> bool:
    """이 대상에 승인된 조치를 실행할 수 있는가.

    모니터링하는 DB 를 조사하는 배포에서는 조치 계정을 만든 DB (빌드할 때 넣은 config/action_targets.json) 만 그렇다:
    그 밖의 대상은 진단만 한다. 파일이 없는 배포(접두사 방식)는 전과 같다.
    """
    path = _CONFIG_DIR / "action_targets.json"
    if not path.exists():
        return True
    return target_id in set(json.loads(path.read_text(encoding="utf-8")).get("targets") or [])


def load_grade_thresholds() -> dict:
    """등급별 임계값 덮어쓰기 (config/grade_thresholds.json, 빌드 시 검증). 없으면 빈 값."""
    path = _CONFIG_DIR / "grade_thresholds.json"
    return json.loads(path.read_text(encoding="utf-8")).get("grades", {}) if path.exists() else {}


def load_cases(engine: str) -> list[dict]:
    path = _CONFIG_DIR / f"cases_{engine}.json"
    return json.loads(path.read_text(encoding="utf-8"))["cases"] if path.exists() else []


# ───────────────────────────── Journal ─────────────────────────────

def table():
    return _ddb.Table(JOURNAL_TABLE)


def _to_ddb(value: Any) -> Any:
    # DynamoDB 는 float 를 받지 않으므로 Decimal 로 변환
    return json.loads(json.dumps(value, default=str, ensure_ascii=False), parse_float=Decimal)


def journal_put(incident_id: str, sk: str, data: dict) -> None:
    item = {"pk": incident_id, "sk": sk, "updated_at": now_iso(), "ttl": int(time.time()) + TTL_DAYS * 86400}
    item.update(_to_ddb(data))
    table().put_item(Item=item)


def journal_update(incident_id: str, sk: str, **fields) -> None:
    names = {f"#k{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": _to_ddb(v) for i, v in enumerate(fields.values())}
    expr = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(fields)))
    table().update_item(Key={"pk": incident_id, "sk": sk}, UpdateExpression=expr,
                        ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def step_log(incident_id: str, name: str, started: float, **extra) -> None:
    """단계별 소요 시간 기록 (FR-RPT-06)."""
    journal_put(incident_id, f"STEP#{now_iso()}#{name}",
                {"step": name, "duration_ms": int((time.time() - started) * 1000), **extra})


def s3_put_json(key: str, data: Any) -> str:
    _s3.put_object(Bucket=JOURNAL_BUCKET, Key=key, ContentType="application/json",
                   Body=json.dumps(data, ensure_ascii=False, default=str, indent=1).encode())
    return f"s3://{JOURNAL_BUCKET}/{key}"


def s3_get_json(ref: str) -> Any:
    bucket, key = ref.removeprefix("s3://").split("/", 1)
    return json.loads(_s3.get_object(Bucket=bucket, Key=key)["Body"].read())


def s3_put_text(key: str, text: str, content_type: str = "text/markdown; charset=utf-8") -> str:
    _s3.put_object(Bucket=JOURNAL_BUCKET, Key=key, ContentType=content_type, Body=text.encode())
    return f"s3://{JOURNAL_BUCKET}/{key}"


def notify(subject: str, message: str) -> None:
    """SNS 알림 (FR-RPT-04). 알림 실패가 워크플로를 멈추지 않게 한다."""
    if not NOTIFY_TOPIC_ARN:
        return
    try:
        boto3.client("sns").publish(TopicArn=NOTIFY_TOPIC_ARN, Subject=subject[:100], Message=message[:60000])
    except Exception as e:  # noqa: BLE001
        print(f"notify failed: {type(e).__name__}: {e}")


# ───────────────────────────── 진단 도구 호출 ─────────────────────────────

def call_tool(name: str, args: dict) -> dict:
    """진단 Lambda 를 Gateway 와 같은 방식(client context 의 도구 이름)으로 직접 호출.

    Gateway 를 거치지 않아도 같은 handler 의 인자 검증·대상 결속·허용 목록이 그대로 적용된다.
    """
    ctx = base64.b64encode(json.dumps({"custom": {"bedrockAgentCoreToolName": f"diag___{name}"}}).encode()).decode()
    resp = _lambda.invoke(FunctionName=DIAG_FUNCTION, InvocationType="RequestResponse",
                          ClientContext=ctx, Payload=json.dumps(args).encode())
    payload = json.loads(resp["Payload"].read() or b"{}")
    if resp.get("FunctionError"):
        return {"error": f"diag lambda error: {payload.get('errorMessage', payload)}"}
    return payload
