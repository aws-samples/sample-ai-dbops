"""
target_registry.py — 실행 중에 읽는 조사 대상 목록.

콘솔이 "모니터링 대상"(설치 마법사에 등록한 DB, 자동 발견으로 수집기가 붙은 DB)을 AWS 리소스로 확정해
S3 에 한 파일로 게시한다 (`AIOPS_TARGETS_S3 = s3://<bucket>/<key>`). 진단 Lambda 와 조사 흐름 Lambda 는
호출할 때 이 파일을 읽으므로, 모니터링 대상이 늘어도 AI 스택을 다시 배포하지 않아도 된다.

지키는 것
  - `AIOPS_TARGETS_S3` 가 없으면 아무것도 하지 않는다: 꾸러미에 넣어 둔 목록(config/*.json|yaml)만 쓰는 예전 동작 그대로다.
  - 파일의 내용을 그대로 믿지 않는다. 형식이 맞지 않는 항목은 버리고, DB 주소는 RDS/ElastiCache 주소 모양이어야 한다
    (접속 직전에 action_guard 가 RDS API 로 한 번 더 대조한다).
  - 읽지 못하면 마지막으로 읽은 정상본을 쓴다. 한 번도 읽지 못했으면 대상이 없는 것으로 본다 (접속 거부 쪽으로 실패).
  - 표준 라이브러리와 boto3 만 쓴다: 진단·조치 꾸러미(security/)와 조사 흐름 꾸러미(파일 하나를 복사)에 같이 들어간다.

파일 형식 (dbops.ai.targets/v1)
  {"schema": "dbops.ai.targets/v1", "generated_at": "...Z", "env_name": "...",
   "targets": {"<대상 id = AWS 식별자>": {
       "engine": "postgresql|mysql|sqlserver|valkey", "kind": "aurora_cluster|rds_instance|replication_group",
       "endpoint": "<host>", "port": 5432, "engine_version": "...", "role": "writer|single|replica",
       "name": "<모니터링에 등록한 이름>", "metric_label": "<지표의 db_instance 값>",
       "grade": "gold|silver|bronze", "grade_basis": "...",
       "resource_ids": ["<AWS API 도구가 물어볼 수 있는 식별자: 인스턴스 id, DbiResourceId ...>"],
       "monitoring": {"username": "...", "secret_arn": "arn:...", "format": "password|json"} | null,
       "warnings": ["..."], "sources": ["installer|collector"]}}}
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

SCHEMA = "dbops.ai.targets/v1"
ENV_URI = "AIOPS_TARGETS_S3"
ENGINES = ("postgresql", "mysql", "sqlserver", "valkey")
SQL_ENGINES = ("postgresql", "mysql")            # 진단 Lambda 가 DB 에 직접 접속하는 엔진
KINDS = ("aurora_cluster", "rds_instance", "replication_group")
ROLES = ("writer", "single", "replica")
GRADES = ("gold", "silver", "bronze")
SECRET_FORMATS = ("password", "json")            # password: 시크릿 문자열 전체가 비밀번호, json: {"username", "password"}
MAX_TARGETS = 200
MAX_BYTES = 1_000_000

_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,62}")
_RESOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}")
# PostgreSQL 도구가 접속할 데이터베이스 이름 (도구 호출 · 조치 인자로 온다). 접속 문자열에 들어가므로 좁게 받는다
DATABASE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$-]{0,62}")
_HOST_RE = re.compile(r"(?=.{4,253}$)[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?)+")
_SECRET_ARN_RE = re.compile(r"arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@!-]{1,512}")
_URI_RE = re.compile(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/([A-Za-z0-9!_.*'()/-]{1,512})")
# DB 주소는 AWS 관리형 DB 의 주소여야 한다 (목록 파일이 임의의 호스트를 가리키게 두지 않는다)
_HOST_SUFFIX = {"postgresql": (".rds.amazonaws.com", ".rds.amazonaws.com.cn"),
                "mysql": (".rds.amazonaws.com", ".rds.amazonaws.com.cn"),
                "sqlserver": (".rds.amazonaws.com", ".rds.amazonaws.com.cn"),
                "valkey": (".cache.amazonaws.com", ".cache.amazonaws.com.cn")}
_KIND_OF_ENGINE = {"postgresql": ("aurora_cluster", "rds_instance"), "mysql": ("aurora_cluster", "rds_instance"),
                   "sqlserver": ("rds_instance",), "valkey": ("replication_group",)}

_lock = threading.Lock()
_cache: dict = {"at": None, "doc": None, "error": None}


class RegistryError(RuntimeError):
    """목록 파일을 읽지 못했거나 형식이 다르다."""


def configured() -> bool:
    return bool(os.environ.get(ENV_URI, "").strip())


def _ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("AIOPS_TARGETS_TTL_SEC", "60")))
    except ValueError:
        return 60.0


def location() -> tuple[str, str]:
    match = _URI_RE.fullmatch(os.environ.get(ENV_URI, "").strip())
    if not match:
        raise RegistryError(f"{ENV_URI} 는 s3://<bucket>/<key> 형식이어야 합니다")
    return match.group(1), match.group(2)


def _fetch() -> dict:
    import boto3            # 꾸러미마다 있는 boto3. 모듈을 들여올 때가 아니라 쓸 때 부른다 (테스트에서 바꿔 끼우기 쉽게)

    bucket, key = location()
    body = boto3.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise RegistryError("대상 목록 파일이 너무 큽니다")
    return json.loads(body.decode("utf-8"))


def _text(value, pattern, default=None):
    return value if isinstance(value, str) and pattern.fullmatch(value) else default


def clean_entry(target_id, raw) -> tuple[dict | None, str | None]:
    """한 항목을 검사한다. → (정리한 항목, None) 또는 (None, 버린 이유)."""
    if not isinstance(target_id, str) or not _ID_RE.fullmatch(target_id):
        return None, "id"
    if not isinstance(raw, dict):
        return None, "shape"
    engine, kind = raw.get("engine"), raw.get("kind")
    if engine not in ENGINES or kind not in _KIND_OF_ENGINE.get(engine, ()):
        return None, "engine_or_kind"
    endpoint = raw.get("endpoint")
    endpoint = endpoint.lower() if isinstance(endpoint, str) else None
    if endpoint is not None and (not _HOST_RE.fullmatch(endpoint) or not endpoint.endswith(_HOST_SUFFIX[engine])):
        return None, "endpoint"
    port = raw.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        return None, "port"
    entry = {"engine": engine, "kind": kind, "endpoint": endpoint, "port": port,
             "engine_version": raw.get("engine_version") if isinstance(raw.get("engine_version"), str) else None,
             "role": raw.get("role") if raw.get("role") in ROLES else ("writer" if kind == "aurora_cluster" else "single"),
             "name": _text(raw.get("name"), _LABEL_RE, target_id),
             "metric_label": _text(raw.get("metric_label"), _LABEL_RE, target_id),
             "grade": raw.get("grade") if raw.get("grade") in GRADES else None,
             "grade_basis": raw.get("grade_basis") if isinstance(raw.get("grade_basis"), str) else None,
             "resource_ids": sorted({item for item in raw.get("resource_ids") or []
                                     if isinstance(item, str) and _RESOURCE_RE.fullmatch(item)} | {target_id})[:64],
             "warnings": [str(item)[:300] for item in (raw.get("warnings") or []) if isinstance(item, str)][:8],
             "sources": [item for item in (raw.get("sources") or []) if item in ("installer", "collector")],
             "monitoring": None}
    login = raw.get("monitoring")
    if isinstance(login, dict) and engine in SQL_ENGINES:
        username = _text(login.get("username"), _USER_RE)
        arn = _text(login.get("secret_arn"), _SECRET_ARN_RE)
        fmt = login.get("format") if login.get("format") in SECRET_FORMATS else None
        # json 형식은 시크릿 안에 사용자 이름이 있다 (자동 발견의 규약). password 형식은 사용자 이름을 목록이 준다
        if arn and fmt and endpoint and port and (username or fmt == "json"):
            entry["monitoring"] = {"username": username, "secret_arn": arn, "format": fmt}
    return entry, None


def clean(doc) -> dict:
    """파일 전체를 검사한다. 형식이 다른 항목은 버리고 버린 이유를 센다."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("targets"), dict):
        raise RegistryError("대상 목록 파일의 형식이 다릅니다")
    if len(doc["targets"]) > MAX_TARGETS:
        raise RegistryError(f"대상이 너무 많습니다 (최대 {MAX_TARGETS})")
    targets, rejected = {}, {}
    for target_id, raw in doc["targets"].items():
        entry, reason = clean_entry(target_id, raw)
        if entry is None:
            rejected[reason] = rejected.get(reason, 0) + 1
        else:
            targets[target_id] = entry
    return {"schema": SCHEMA, "generated_at": doc.get("generated_at") if isinstance(doc.get("generated_at"), str) else None,
            "targets": targets, "rejected": rejected}


def load(force: bool = False, now=None) -> dict:
    """지금의 대상 목록. 설정이 없으면 빈 목록. → {"configured", "targets", "generated_at", "stale", "error"}"""
    if not configured():
        return {"configured": False, "targets": {}, "generated_at": None, "stale": False, "error": None}
    moment = (now or time.time)()
    with _lock:
        fresh = _cache["at"] is not None and 0 <= moment - _cache["at"] < _ttl()
        if force or not fresh:
            try:
                _cache.update(doc=clean(_fetch()), error=None)
            except Exception as error:      # 읽지 못하면 마지막 정상본을 쓴다 (없으면 대상이 없는 것으로 본다)
                _cache["error"] = type(error).__name__
            _cache["at"] = moment
        doc = _cache["doc"]
        return {"configured": True, "targets": dict((doc or {}).get("targets") or {}),
                "generated_at": (doc or {}).get("generated_at"), "stale": _cache["error"] is not None,
                "error": _cache["error"]}


def reset() -> None:
    """기억해 둔 목록을 지운다 (테스트용)."""
    with _lock:
        _cache.update(at=None, doc=None, error=None)


# ───────────────────────────── 쓰는 쪽에 맞춘 모양 ─────────────────────────────

def db_config_targets(doc: dict | None = None) -> dict:
    """진단 Lambda 의 db_config.yaml `targets` 와 같은 모양 (모니터링 계정으로 직접 조회할 수 있는 대상만)."""
    out = {}
    for target_id, entry in ((doc or load())["targets"]).items():
        login = entry.get("monitoring")
        if entry["engine"] not in SQL_ENGINES or not login:
            continue
        out[target_id] = {"engine": entry["engine"], "endpoints": [entry["endpoint"]], "aliases": [],
                          "kind": entry["kind"], "registry": True,
                          "readonly": {"secret_arn": login["secret_arn"], "username": login["username"],
                                       "format": login["format"], "host": entry["endpoint"], "port": entry["port"]}}
    return out


def allowed_resources(doc: dict | None = None) -> tuple[dict, set]:
    """진단 Lambda 의 허용 목록에 더할 것. → (직접 조회 대상 id → 엔진, AWS API 도구에 줄 수 있는 식별자)"""
    doc = doc or load()
    direct = {target_id: entry["engine"] for target_id, entry in db_config_targets(doc).items()}
    ids = set()
    for target_id, entry in doc["targets"].items():
        ids.add(target_id)
        ids.update(entry.get("resource_ids") or [])
    return direct, ids


def workflow_targets(doc: dict | None = None) -> dict:
    """조사 흐름의 config/targets.json `targets` 와 같은 모양."""
    out = {}
    for target_id, entry in ((doc or load())["targets"]).items():
        out[target_id] = {"kind": entry["kind"], "engine": entry["engine"], "amp_label": entry["metric_label"],
                          "metric_label": entry["metric_label"], "grade": entry.get("grade") or "gold",
                          "grade_basis": entry.get("grade_basis") or "기본값 (대상 목록에 등급 없음)",
                          "registry": True, "direct_sql": bool(entry.get("monitoring")),
                          "warnings": list(entry.get("warnings") or [])}
    return out
