"""Target-scoped AI thresholds, backed by the existing settings writer and rule validator.
No model, network or deployment call is made here: every change is a reviewed edit of
ai-agent/config/ai-trigger-rules.yaml. Besides threshold values the page can declare a target
(generated from an engine default metric set), remove one, and switch automatic analysis on or off.
On a console host the trigger supervisor (ai-agent/trigger/hostd.py) picks the saved file up.
"""
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import yaml
from . import settings
from .collection import ConfigError, file_change, load_repo_module, safe_repo_path, safe_yaml
from .errors import ConsoleError

SOURCE = settings.AI_RULES_REL
KEY = re.compile(r"^ai_trigger\.targets\[(\d+)\]\.metrics\[(\d+)\]\.rule\.(min|absolute|increase_percent|decrease_percent|cooldown_seconds|max)$")
LABELS = {
    "min": ("상승 판정 최소값", "현재값이 이 값 이상일 때 절대 임계치·상승률을 평가합니다. 감소 판정에는 적용하지 않습니다."),
    "absolute": ("절대 호출 임계치", "현재값이 이 값 이상이면 일반 AI 분석 후보가 됩니다. 유효한 양수 비교 기준값이 필요합니다."),
    "increase_percent": ("증가율 (%)", "비교 기준값보다 이 비율 이상 증가하면 분석 후보가 됩니다. 절대 임계치와 OR 조건입니다."),
    "decrease_percent": ("감소율 (%)", "비교 기준값보다 이 비율 이상 감소하면 분석 후보가 됩니다. 실측 0도 포함합니다."),
    "cooldown_seconds": ("재호출 대기시간 (초)", "해당 지표의 분석 시작 시점부터 적용합니다. 0이면 일반 재호출 대기시간이 없어 비용이 증가할 수 있습니다."),
    "max": ("SNS 상한 경보", "현재값이 이 값 이상이면 별도 SNS 경보 후보입니다. 이 값만으로 Bedrock을 호출하지 않습니다."),
}
NOTES = [
    "상승: 현재값 ≥ min AND (절대 임계치 OR 증가율). 감소율은 min과 무관합니다.",
    "비교 기준값이 없거나 0이면 절대 임계치를 포함한 일반 AI 호출 판정을 건너뜁니다. 결측을 0으로 보정하지 않습니다. SNS max 경보는 별도입니다.",
    "임계치 충족은 분석 후보 판정입니다. 제외 시간·대기시간·동시 실행·원격 읽기 전용 정책 등 기존 실행 조건을 그대로 따릅니다.",
    "절대값·최소값·SNS 상한은 조회식 결과와 같은 단위입니다. CPU라도 0~1 비율인지 0~100 퍼센트인지 확인하고, 커넥션 수도 개수인지 사용률인지 확인하세요.",
    "이 화면은 DB 조치를 실행하지 않습니다. 저장한 규칙은 실행 상태에서 실제 연결을 확인하세요.",
    "통합 콘솔 호스트에서는 저장된 파일을 감지한 트리거 관리자가 자동으로 다시 시작합니다(보통 10~20초). AI 스택이 연결되면 임계치를 넘은 대상의 조사 결과가 AI 장애 대응 목록에 나타납니다.",
]

# ── 대상 선언 (엔진별 기본 지표) ────────────────────────────────────────────────
# 조회식은 이중화된 exporter 를 하나로 접은 정규 계열(dbha:<원시 이름>:max|rate5m, 원본 시각은 :observed_at)만
# 읽고, account_id·region·instance 로 한 DB 에 한정한다. 임계치는 예시이며 운영자가 화면에서 고친다.
# 비교 기준값(직전 1분 평균)이 0 이면 판정을 건너뛰므로, 평소 0 인 지표(잠금 대기 수 등)는 기본값에 넣지 않았다.
# 누적 카운터는 반드시 rate5m 계열로 읽는다(:max 는 누적값).
_IDENTITY = "account_id, region, instance"
ENGINES = {
    "mysql": {
        "label": "MySQL / Aurora MySQL",
        "context": "dbha:mysql_global_status_.*:(max|rate5m)",
        "metrics": [
            ("threads_running", "실행 중인 스레드 수", "max", "mysql_global_status_threads_running", "max",
             {"min": 10, "absolute": 30, "increase_percent": 200, "cooldown_seconds": 1800, "max": 100}),
            ("slow_queries_rate", "초당 슬로 쿼리 수(5분 평균)", "max", "mysql_global_status_slow_queries", "rate5m",
             {"min": 1, "absolute": 5, "increase_percent": 300, "cooldown_seconds": 1800}),
            ("queries_rate", "초당 쿼리 수(5분 평균)", "max", "mysql_global_status_queries", "rate5m",
             {"min": 100, "absolute": 5000, "increase_percent": 100, "cooldown_seconds": 1800}),
        ],
    },
    "postgresql": {
        "label": "PostgreSQL / Aurora PostgreSQL",
        "context": "dbha:pg_(stat_activity_count|stat_activity_max_tx_duration|stat_database_numbackends|locks_count"
                   "|stat_database_xact_commit|stat_database_xact_rollback|stat_database_deadlocks"
                   "|settings_max_connections|up):(max|rate5m)",
        "metrics": [
            ("connections", "연결 수(전체 DB 합)", "sum", "pg_stat_database_numbackends", "max",
             {"min": 20, "absolute": 200, "increase_percent": 200, "cooldown_seconds": 1800, "max": 500}),
            ("longest_transaction_seconds", "가장 오래된 트랜잭션(초)", "max", "pg_stat_activity_max_tx_duration", "max",
             {"min": 60, "absolute": 600, "increase_percent": 300, "cooldown_seconds": 1800, "max": 3600}),
            ("commit_rate", "초당 커밋 수(5분 평균, 전체 DB 합)", "sum", "pg_stat_database_xact_commit", "rate5m",
             {"min": 50, "absolute": 5000, "increase_percent": 100, "cooldown_seconds": 1800}),
        ],
    },
    "sqlserver": {
        "label": "SQL Server",
        "context": "dbha:mssql_(connections|batch_requests|deadlocks|page_life_expectancy|up):max",
        "metrics": [
            ("connections", "연결 수(전체 DB 합)", "sum", "mssql_connections", "max",
             {"min": 20, "absolute": 300, "increase_percent": 200, "cooldown_seconds": 1800, "max": 1000}),
            # mssql_batch_requests 는 누적 카운터이고 정규 계열에 rate5m 이 없다. :max 로 읽으면 값이 수천만이라
            # 대상을 추가하자마자 절대 임계치를 넘은 것으로 판정된다(라이브에서 발생). 그래서 기본값에 넣지 않는다.
        ],
    },
}
ACTIONS = ("add_target", "remove_target", "set_enabled")
_ACCOUNT = re.compile(r"[0-9]{12}")
_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,62}")      # 워크플로 intake 가 받는 대상 ID 형식
STATUS_MAX_BYTES = 256 * 1024
STATUS_STALE_SECONDS = 90


def default_target(engine, account_id, region, identifier):
    """엔진 기본 지표로 대상 1건을 만든다. 형식 검증은 호출자가 trigger.config.load 로 한다."""
    spec = ENGINES[engine]
    scope = 'account_id="%s",region="%s",instance="%s"' % (account_id, region, identifier)
    metrics = []
    for metric_id, _label, aggregate, series, kind, rule in spec["metrics"]:
        metrics.append({
            "id": metric_id,
            "query": "%s by (%s) (dbha:%s:%s{%s})" % (aggregate, _IDENTITY, series, kind, scope),
            "timestamp_query": "min by (%s) (dbha:%s:observed_at{%s})" % (_IDENTITY, series, scope),
            "max_age_seconds": 120, "comparison": "previous_1m_average", "rule": dict(rule)})
    return {"server_id": "%s/%s/%s" % (account_id, region, identifier), "db_identifier": identifier,
            "ha_canonical": True, "context_selector": '{__name__=~"%s",%s}' % (spec["context"], scope),
            "metrics": metrics}


def _source(repo):
    path = safe_repo_path(repo, SOURCE)
    if not path.is_file():
        raise ConfigError("AI 트리거 설정 파일이 없습니다: " + SOURCE)
    raw = path.read_bytes()
    if len(raw) > 1024 * 1024:
        raise ConfigError("AI 규칙 파일이 허용 크기를 초과했습니다.")
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    doc = safe_yaml(text, SOURCE)
    if not isinstance(doc, dict) or type(doc.get("enabled")) is not bool or not isinstance(doc.get("targets"), list):
        raise ConfigError("AI 트리거 설정의 enabled/targets 형식을 확인하세요.")
    return text, doc, hashlib.sha256(raw).hexdigest()


def _validate_rules(repo, doc):
    reader = safe_repo_path(repo, "ai-agent/trigger/rules.py")
    alias = "ai_threshold_rules_" + hashlib.sha256(reader.read_bytes()).hexdigest()[:16]
    validator = load_repo_module(repo, "ai-agent/trigger/rules.py", alias)
    for target in doc["targets"]:
        if not isinstance(target, dict) or not isinstance(target.get("server_id"), str) or not isinstance(target.get("metrics"), list):
            raise ConfigError("AI 분석 대상의 server_id/metrics 형식을 확인하세요.")
        for metric in target["metrics"]:
            if not isinstance(metric, dict) or not isinstance(metric.get("id"), str):
                raise ConfigError("AI 분석 지표의 id 형식을 확인하세요.")
            validator.validate_rule(metric.get("rule"))


def read(repo):
    _, doc, digest = _source(repo)
    _validate_rules(repo, doc)
    rows = {r["key"]: r for r in settings.catalog(repo)}
    if _source(repo)[2] != digest:
        raise ConsoleError("source_changed", "AI 규칙 파일이 조회 중 변경되었습니다. 새로고침하세요.", 409)
    targets = []
    for i, target in enumerate(doc["targets"]):
        metrics = []
        for j, metric in enumerate(target["metrics"]):
            fields = []
            for name, (label, description) in LABELS.items():
                key = "ai_trigger.targets[%d].metrics[%d].rule.%s" % (i, j, name)
                row = rows.get(key)
                fields.append({**(row or {}), "key": key, "name": name, "label": label,
                    "description": description, "declared": row is not None,
                    "editable": bool(row and row["editable"]),
                    "value": row["value"] if row else None,
                    "noneditable_reason": row["noneditable_reason"] if row else "원본에 선언되지 않은 항목입니다. 이 화면에서 새 조건을 추가하지 않습니다.",
                    "unit": "%" if name.endswith("percent") else "초" if name == "cooldown_seconds" else "조회 결과 단위",
                    "positive": name.endswith("percent")})
            metrics.append({"key": str(j), "id": metric["id"], "fields": fields,
                "query": metric.get("query"), "timestamp_query": metric.get("timestamp_query"),
                "comparison": metric.get("comparison", "previous_1m_average"),
                "max_age_seconds": metric.get("max_age_seconds")})
        targets.append({"key": str(i), "server_id": target["server_id"],
            "db_identifier": target.get("db_identifier"), "metrics": metrics})
    return {"source": SOURCE, "source_hash": digest, "enabled": doc["enabled"],
        "targets": targets, "runtime_status": "unverified", "notes": NOTES,
        "engines": [{"value": key, "label": spec["label"],
                     "metrics": [{"id": m[0], "label": m[1], "rule": dict(m[5])} for m in spec["metrics"]]}
                    for key, spec in ENGINES.items()],
        "defaults": {"account_id": os.environ.get("DBOPS_ACCOUNT_ID", "") if _ACCOUNT.fullmatch(os.environ.get("DBOPS_ACCOUNT_ID", "")) else "",
                     "region": os.environ.get("AWS_REGION", "") if _REGION.fullmatch(os.environ.get("AWS_REGION", "")) else ""}}


def runtime_status(path):
    """트리거 관리자가 쓴 상태 파일을 화면용으로 읽는다. 파일 내용은 신뢰하지 않고 아는 필드만 고른다."""
    if path is None:
        return {"configured": False, "state": "unknown",
                "reasons": ["이 서버에는 트리거 관리자가 연결되어 있지 않습니다. 통합 콘솔 호스트에서만 자동으로 실행됩니다."]}
    try:
        raw = Path(path).read_bytes()
        if len(raw) > STATUS_MAX_BYTES:
            raise ValueError("too large")
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return {"configured": True, "state": "unknown",
                "reasons": ["트리거 관리자가 아직 상태를 기록하지 않았습니다. 콘솔 시작 직후라면 잠시 뒤 새로고침하세요."]}

    def text(value, limit=600):
        return value[:limit] if isinstance(value, str) else None

    def pick(value, keys):
        return {k: (text(value.get(k)) if not isinstance(value.get(k), (bool, int, float, list)) else value.get(k))
                for k in keys} if isinstance(value, dict) else None

    state = doc.get("state") if doc.get("state") in ("running", "stopped", "waiting") else "unknown"
    reasons = [r[:600] for r in doc.get("reasons") or [] if isinstance(r, str)][:10]
    stale = True
    try:
        updated = datetime.strptime(str(doc.get("updated_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        stale = (datetime.now(timezone.utc) - updated).total_seconds() > STATUS_STALE_SECONDS
    except ValueError:
        pass
    if stale and state != "stopped":
        state = "unknown"
        reasons.insert(0, "트리거 관리자의 상태 기록이 %d초 넘게 갱신되지 않았습니다. 콘솔 호스트의 trigger-supervisor.log 를 확인하세요." % STATUS_STALE_SECONDS)
    last_trigger = pick(doc.get("last_trigger"), ("at", "server_id", "db_identifier", "execution_arn", "symptom", "error"))
    if last_trigger is not None:
        metrics = (doc.get("last_trigger") or {}).get("metrics")
        last_trigger["metrics"] = [{"id": text(m.get("id"), 100), "types": [t for t in m.get("types") or [] if isinstance(t, str)][:3]}
                                   for m in metrics if isinstance(m, dict)][:20] if isinstance(metrics, list) else []
    last_exit = pick(doc.get("last_exit"), ("code", "at"))
    if last_exit is not None:
        tail = (doc.get("last_exit") or {}).get("log_tail")
        last_exit["log_tail"] = [line[:300] for line in tail if isinstance(line, str)][-6:] if isinstance(tail, list) else []
    return {"configured": True, "state": state, "reasons": reasons, "stale": stale,
            "updated_at": text(doc.get("updated_at"), 40), "started_at": text(doc.get("started_at"), 40),
            "heartbeat_at": text(doc.get("heartbeat_at"), 40),
            "config": pick(doc.get("config"), ("enabled", "targets")),
            "dispatch": pick(doc.get("dispatch"), ("kind", "state_machine", "resolved", "notify_topic")),
            "metrics": pick(doc.get("metrics"), ("kind", "endpoint")),
            "last_trigger": last_trigger,
            "last_notice": pick(doc.get("last_notice"), ("at", "kind", "server_id", "message", "metric", "value")),
            "last_exit": last_exit, "log_file": text(doc.get("log_file"), 400)}


# ── 대상 추가·삭제·사용 여부 ────────────────────────────────────────────────────
def _trigger_config(repo):
    """실제 트리거의 설정 검증기(trigger/config.py)를 패키지째 적재한다. sys.path 는 건드리지 않는다.

    실행되는 코드와 같은 판으로 검증하려고 애플리케이션 루트의 것을 먼저 쓰고, 없으면 관리 작업공간의 것을 쓴다.
    """
    for root in (Path(__file__).resolve().parents[2], Path(repo)):
        package = root / "ai-agent" / "trigger"
        if (package / "config.py").is_file() and (package / "__init__.py").is_file():
            break
    else:
        raise ConfigError("트리거 설정 검증기(ai-agent/trigger/config.py)가 없습니다.")
    digest = hashlib.sha256()
    for name in ("__init__.py", "config.py", "rules.py", "amp.py"):
        digest.update((package / name).read_bytes() if (package / name).is_file() else b"")
    alias = "_dbops_console_ai_trigger_" + digest.hexdigest()[:16]
    if alias not in sys.modules:
        spec = importlib.util.spec_from_file_location(alias, package / "__init__.py",
                                                      submodule_search_locations=[str(package)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(alias, None)
            raise
    return importlib.import_module(alias + ".config")


def _validate_document(repo, text):
    """바뀐 규칙 파일을 나머지 두 설정 파일과 함께 트리거의 load() 로 검증한다."""
    config = _trigger_config(repo)
    source_dir = safe_repo_path(repo, SOURCE).parent
    with tempfile.TemporaryDirectory(prefix="ai-rules-") as scratch:
        scratch = Path(scratch)
        for name in ("ai-analysis-exclusions.yaml", "ai-deep-dive.yaml"):
            if not (source_dir / name).is_file():
                raise ConfigError("AI 트리거 설정 파일이 없습니다: ai-agent/config/" + name)
            shutil.copyfile(source_dir / name, scratch / name)
        (scratch / "ai-trigger-rules.yaml").write_text(text, encoding="utf-8")
        try:
            config.load(scratch)
        except Exception as exc:        # 검증기는 ValueError 계열을 낸다. 화면에는 사유만 보인다
            raise ConfigError("트리거 설정 검증에 실패했습니다: " + str(exc)[:400])


def _replace_targets(text, targets):
    """최상위 targets 블록만 다시 쓴다. 그 밖의 줄(주석 포함)은 그대로 둔다."""
    lines = text.split("\n")
    starts = [i for i, line in enumerate(lines) if re.match(r"^targets\s*:", line)]
    if len(starts) != 1:
        raise ConfigError("ai-trigger-rules.yaml 에서 최상위 targets 항목을 하나로 찾을 수 없습니다.")
    start, end = starts[0], starts[0] + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() == "":
            following = next((x for x in lines[end + 1:] if x.strip()), "")
            if not (following[:1] in (" ", "\t") or following.startswith("-")):
                break
        elif not (line[:1] in (" ", "\t") or line.startswith("- ") or line == "-"):
            break
        end += 1
    if targets:
        body = yaml.safe_dump(targets, allow_unicode=True, sort_keys=False, default_flow_style=False, width=100000)
        rendered = ["targets:"] + ["  " + row if row else row for row in body.rstrip("\n").split("\n")]
    else:
        rendered = ["targets: []"]
    return "\n".join(lines[:start] + rendered + lines[end:])


def _plan_action(repo, text, doc, action):
    if not isinstance(action, dict) or action.get("type") not in ACTIONS:
        raise ConfigError("지원하지 않는 변경입니다. 대상 추가·삭제, 자동 분석 사용 여부만 바꿀 수 있습니다.")
    kind = action["type"]
    targets = [dict(t) for t in doc["targets"]]
    enabled = doc["enabled"]
    summary = []
    if kind == "add_target":
        if set(action) - {"type", "engine", "account_id", "region", "identifier", "enable"}:
            raise ConfigError("대상 추가에 허용되지 않는 입력이 있습니다.")
        engine, account, region, identifier = (action.get(k) for k in ("engine", "account_id", "region", "identifier"))
        if engine not in ENGINES:
            raise ConfigError("엔진은 %s 중 하나여야 합니다." % ", ".join(ENGINES))
        if not isinstance(account, str) or not _ACCOUNT.fullmatch(account):
            raise ConfigError("AWS 계정 ID 는 숫자 12자리여야 합니다.")
        if not isinstance(region, str) or not _REGION.fullmatch(region):
            raise ConfigError("리전 형식을 확인하세요. 예: ap-northeast-2")
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
            raise ConfigError("DB 식별자는 영문자로 시작하는 영문·숫자·하이픈 1~63자여야 합니다(Aurora 는 클러스터 식별자, 그 밖의 RDS 는 인스턴스 식별자).")
        target = default_target(engine, account, region, identifier)
        if any(t.get("server_id") == target["server_id"] for t in targets):
            raise ConfigError("이미 등록된 대상입니다: " + target["server_id"])
        targets.append(target)
        summary.append("대상 추가: %s (%s, 지표 %d개)" % (target["server_id"], ENGINES[engine]["label"], len(target["metrics"])))
        if action.get("enable") not in (None, True, False):
            raise ConfigError("enable 은 true/false 여야 합니다.")
        if action.get("enable") and not enabled:
            enabled = True
            summary.append("자동 분석 사용: 켬")
    elif kind == "remove_target":
        if set(action) != {"type", "server_id"} or not isinstance(action["server_id"], str):
            raise ConfigError("삭제할 대상의 server_id 만 입력하세요.")
        remaining = [t for t in targets if t.get("server_id") != action["server_id"]]
        if len(remaining) == len(targets):
            raise ConfigError("등록되지 않은 대상입니다: " + action["server_id"][:300])
        targets = remaining
        summary.append("대상 삭제: " + action["server_id"])
        if not targets and enabled:
            enabled = False      # 대상 없이 켜 둘 수 없다(트리거 설정 검증이 거부한다)
            summary.append("자동 분석 사용: 끔 (남은 대상 없음)")
    else:
        if set(action) != {"type", "enabled"} or type(action["enabled"]) is not bool:
            raise ConfigError("자동 분석 사용 여부는 true/false 로만 지정합니다.")
        if action["enabled"] == enabled:
            raise ConsoleError("no_change", "변경된 값이 없습니다.")
        if action["enabled"] and not targets:
            raise ConfigError("분석 대상이 없으면 자동 분석을 켤 수 없습니다. 먼저 대상을 추가하세요.")
        enabled = action["enabled"]
        summary.append("자동 분석 사용: " + ("켬" if enabled else "끔"))
    updated = text
    if targets != doc["targets"]:
        updated = _replace_targets(updated, targets)
    if enabled != doc["enabled"]:
        updated = settings.set_yaml_value(updated, "enabled", enabled)
    expected = dict(doc, targets=targets, enabled=enabled)
    if safe_yaml(updated, SOURCE) != expected:
        raise ConfigError("ai-trigger-rules.yaml 의 현재 형식에서는 이 변경을 안전하게 쓸 수 없습니다. 파일을 직접 수정하세요.")
    _validate_document(repo, updated)
    change = file_change(repo, SOURCE, updated)
    if change is None:
        raise ConsoleError("no_change", "변경된 값이 없습니다.")
    change["note"] = settings.SAVED_NOT_DEPLOYED
    return [change], summary


def plan(repo, payload):
    if not isinstance(payload, dict) or set(payload) not in ({"source_hash", "values"}, {"source_hash", "action"}):
        raise ConfigError("source_hash와 values만 입력하세요.")
    text, doc, digest = _source(repo)
    if payload["source_hash"] != digest:
        raise ConsoleError("source_changed", "AI 규칙 파일이 변경되었습니다. 새로고침 후 다시 작성하세요.", 409)
    if "action" in payload:
        _validate_rules(repo, doc)
        files, summary = _plan_action(repo, text, doc, payload["action"])
        if _source(repo)[2] != digest:
            raise ConsoleError("source_changed", "AI 규칙 파일이 검증 중 변경되었습니다. 새로고침하세요.", 409)
        reader = safe_repo_path(repo, "ai-agent/trigger/rules.py")
        return files, None, {"live_supported": False, "requires_redeploy": True, "notes": summary + NOTES,
                             "source": SOURCE, "rule_validator_sha256": hashlib.sha256(reader.read_bytes()).hexdigest()}
    values = payload["values"]
    if not isinstance(values, dict) or not values or any(not isinstance(k, str) or not KEY.fullmatch(k) for k in values):
        raise ConfigError("이미 선언된 대상별 AI 임계치만 변경할 수 있습니다.")
    _validate_rules(repo, doc)
    files = settings.build_changes(repo, {"values": values})
    for change in files:
        if change["before_text"] != text:
            raise ConsoleError("source_changed", "AI 규칙 파일이 검증 중 변경되었습니다. 새로고침하세요.", 409)
        if change["path"] != SOURCE:
            raise ConfigError("AI 규칙 이외의 파일 변경은 허용하지 않습니다.")
        _validate_rules(repo, safe_yaml(change["after_text"], SOURCE))
    if _source(repo)[2] != digest:
        raise ConsoleError("source_changed", "AI 규칙 파일이 검증 중 변경되었습니다. 새로고침하세요.", 409)
    reader = safe_repo_path(repo, "ai-agent/trigger/rules.py")
    plan = {"live_supported": False, "requires_redeploy": True, "notes": NOTES,
        "source": SOURCE, "rule_validator_sha256": hashlib.sha256(reader.read_bytes()).hexdigest()}
    return files, None, plan
