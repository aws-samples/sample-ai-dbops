"""현재 감시 대상 통합 목록(읽기 전용·보고 전용).

출처를 출처·시각과 함께 합친다. 어느 것도 "AWS 전체 DB"를 뜻하지 않는다.
  manual    central-console/manual-targets/registry.yaml (dbops_manual 정규화 결과)
  declared  Production config.yaml databases.* (config.yaml 이 없는 루트는 선언 목록 없음)
  observed  Prometheus ``up`` 고정 질의(기본 Exporter job 과 수동 job 만)

관측 범위는 Prometheus ``up`` 및 Redis/Valkey ``redis_up`` 계열뿐이다. ``up=1`` 은 스크레이프 성공이지 DB 연결 정상
(mysql_up/pg_up 등)과 같지 않다. CloudWatch(YACE)·Exporter 가 없는 RDS·다른 클러스터는 보지
않으므로 ``coverage.complete`` 는 항상 False 이고, 관측이 없으면 0 대가 아니라 ``unavailable``
이다. 신선도는 원본 스크레이프 시각(``timestamp()`` 를 원시 selector 에 적용)으로 ``read`` 시점에
다시 계산하므로 저장된 관측이 계속 신선하게 보이지 않는다. 질의는 이 파일의 고정 카탈로그뿐이며
사용자·모델이 PromQL·주소를 넣는 경로가 없다.
"""
from __future__ import annotations

import importlib
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "dbops.console.target_inventory/v1"
OBSERVATION_SCHEMA = "dbops.console.target_observation/v1"

FRESHNESS_SECONDS = 180.0
FUTURE_SKEW_SECONDS = 60.0
MAX_SERIES = 2000
MAX_CONFIG_BYTES = 1_048_576

# 기본 Exporter job(deploy.sh)과 수동 등록 job.
# sql_exporter 사이드카 job 은 같은 db_instance 를 다시 세게 되므로 넣지 않는다.
# dynamodb job 은 cloudwatch-exporter 1개의 up 이라 테이블별 수집 여부를 말하지 못한다.
BASE_JOBS = ("mysql", "postgresql", "mssql", "redis", "oracle")
MANUAL_JOBS = ("mysql-manual", "postgresql-manual", "sqlserver-manual", "oracle-manual",
               "redis-manual")
JOB_REGEX = "|".join(BASE_JOBS + MANUAL_JOBS)
MANUAL_DB_SOURCE = "manual-selfmanaged"
# 관측 전용 행에는 시크릿 참조가 없다.
_NO_REFERENCE = None

KEPT_LABELS = ("job", "instance", "db_instance", "db_engine", "db_source", "account_id",
               "region", "cluster", "namespace", "pod", "cache_cluster", "cache_shard",
               "monitoring_grade")

ENGINE_FAMILY = {
    "mysql": "mysql", "aurora_mysql": "mysql", "aurora-mysql": "mysql",
    "postgresql": "postgresql", "aurora_postgresql": "postgresql",
    "aurora-postgresql": "postgresql", "postgres": "postgresql",
    "sqlserver": "sqlserver", "rds_sqlserver": "sqlserver", "mssql": "sqlserver",
    "oracle": "oracle", "rds_oracle": "oracle",
    "redis": "redis", "valkey": "redis", "elasticache_redis": "redis",
    "dynamodb": "dynamodb",
}
EXCLUDABLE_FAMILIES = ("mysql", "postgresql", "sqlserver", "redis", "oracle")
# 수동 등록부 엔진 이름. 제외 선택자는 등록부 엔진을 그대로 쓴다(valkey 를 redis 로 바꾸지 않는다).
MANUAL_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis", "valkey")
DAILY_CONFIG = "custom-metrics/monitoring-config.yaml"

PROD_SECTIONS = ("aurora_mysql", "aurora_postgresql", "rds_sqlserver", "rds_oracle",
                 "elasticache_redis", "dynamodb")
SECRET_REF_FIELDS = ("password_secret_arn", "auth_token_secret_arn")
INLINE_CREDENTIAL_FIELDS = ("password", "passwd", "pwd", "auth_token", "token", "secret",
                            "secret_value", "connection_string", "dsn", "uri", "url")

COLLECTION_STATUSES = ("up", "partial", "down", "unknown", "stale", "timestamp_missing", "missing",
                       "no_data", "limit", "not_observable", "unavailable")

SCOPE_NOTE = ("관측 범위는 이 콘솔이 연결한 Prometheus 의 기본 Exporter·수동 job up 및 Redis/Valkey redis_up 계열뿐입니다. "
              "up=1 은 스크레이프 성공이며 DB 연결 정상 판정이 아닙니다. Redis/Valkey는 신선한 redis_up=1도 필요합니다. CloudWatch(YACE) 지표, "
              "Exporter 가 없는 RDS/Aurora, 다른 클러스터·계정은 보지 않았습니다. 이 목록은 AWS "
              "전체 DB 목록이 아닙니다.")


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    text = datetime.fromtimestamp(float(stamp), timezone.utc).isoformat()
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def _clean(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text or None


def engine_family(engine: Any) -> str | None:
    return ENGINE_FAMILY.get(str(engine or "").strip().lower())


def exclusion_selector(*, source: str, engine: Any, instance: Any, account_id: Any = None,
                       region: Any = None, cluster: Any = None
                       ) -> tuple[dict | None, str | None, str | None]:
    """(selector, exclusion_key, unavailable_reason). 미상 값을 와일드카드로 바꾸지 않는다."""
    family = engine_family(engine)
    instance = _clean(instance)
    if family is None:
        return None, None, "engine_unknown"
    if family not in EXCLUDABLE_FAMILIES:
        return None, None, "engine_not_excludable"
    if not instance:
        return None, None, "instance_unknown"
    if source == "manual":
        exact = str(engine or "").strip().lower()
        if exact not in MANUAL_ENGINES:
            return None, None, "manual_engine_unknown"
        return ({"source": "manual", "engine": exact, "instance": instance},
                "manual:%s:%s" % (exact, instance), None)
    scope = {"account_id": _clean(account_id), "region": _clean(region),
             "cluster": _clean(cluster)}
    for name in ("cluster", "account_id", "region"):
        if not scope[name]:
            return None, None, "%s_unknown" % name
    selector = {"source": "aws", "engine": family, "instance": instance, **scope}
    key = "aws:%s:%s:%s:%s:%s" % (scope["cluster"], scope["account_id"], scope["region"],
                                  family, instance)
    return selector, key, None


# ------------------------------------------------------------------ observation
def unavailable_observation(reason: str, *, now: float | None = None,
                            origin: dict | None = None) -> dict:
    """관측 실패/미연결 결과. 이전 관측을 현재 상태로 쓰지 않도록 series 는 비운다."""
    return {"schema": OBSERVATION_SCHEMA, "status": "unavailable", "reason": str(reason),
            "observed_at": _iso(now), "observed_at_epoch": now, "origin": dict(origin or {}),
            "series": [], "series_total": None, "unscoped": None, "queries_sent": 0,
            "limits": {"max_series": MAX_SERIES, "arbitrary_promql": False,
                       "write_path": False}}


def _vector(data: Any) -> list:
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        raise ValueError("instant vector 가 아닙니다")
    result = data.get("result")
    if not isinstance(result, list):
        raise ValueError("result 가 목록이 아닙니다")
    return result


def _labels_value(entry: Any) -> tuple[dict, float | None] | None:
    if not isinstance(entry, dict):
        return None
    metric = entry.get("metric") if isinstance(entry.get("metric"), dict) else {}
    labels = {str(k): str(v) for k, v in metric.items() if k != "__name__"}
    raw = entry.get("value")
    number = None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            number = float(raw[1])
        except (TypeError, ValueError):
            number = None
    if number is not None and not math.isfinite(number):
        number = None
    return labels, number


class Observer:
    """platform_health.Health 의 게이트·고정 클라이언트를 재사용하는 읽기 전용 관측기."""

    def __init__(self, health_backend: Any, *, clock: Any = None,
                 max_series: int = MAX_SERIES) -> None:
        self.health = health_backend
        self._clock = clock if callable(clock) else getattr(health_backend, "_clock", time.time)
        self.max_series = int(max_series)

    def _origin(self) -> dict:
        health = self.health
        return {"endpoint_kind": getattr(health, "endpoint_kind", None),
                "region": getattr(health, "region", None),
                "workspace_id": getattr(health, "workspace_id", None),
                "prometheus_namespace": getattr(health, "prometheus_namespace", None),
                "prometheus_service": getattr(health, "prometheus_service", None),
                "prometheus_port": getattr(health, "prometheus_port", None),
                "prometheus_local_port": getattr(health, "prometheus_local_port", None),
                "connection_kind": ("loopback_forward" if getattr(
                    health, "prometheus_local_port", None) is not None else None),
                "scope_basis": ("configured_single_cluster_endpoint" if getattr(
                    health, "prometheus_single_cluster", False) else "exact_cluster_label"),
                "cluster_name": getattr(health, "cluster_name", None),
                "live_enabled": bool(getattr(health, "enabled", False))}

    def queries(self) -> dict:
        from .platform_health import validate_cluster
        cluster = validate_cluster(self.health.cluster_name)
        value = "" if getattr(self.health, "prometheus_single_cluster", False) else cluster
        selector = 'up{cluster="%s",job=~"%s"}' % (value, JOB_REGEX)
        redis = 'redis_up{cluster="%s",job=~"redis|redis-manual"}' % value
        return {"up": selector,
                "up_timestamp": "timestamp(%s)" % selector,
                "unscoped_by_job": 'count by (job) (up{cluster="",job=~"%s"})' % JOB_REGEX,
                "redis_up": redis, "redis_up_timestamp": "timestamp(%s)" % redis}

    def read(self) -> dict:
        now = float(self._clock())
        origin = self._origin()
        try:
            gate = self.health._gate()
        except Exception as exc:                                     # noqa: BLE001
            return unavailable_observation("gate_failed:%s" % type(exc).__name__, now=now,
                                           origin=origin)
        if gate:
            return unavailable_observation(gate, now=now, origin=origin)
        try:
            queries = self.queries()
            client = self.health._query_client()
        except Exception as exc:                                     # noqa: BLE001
            return unavailable_observation("client_unavailable:%s" % type(exc).__name__,
                                           now=now, origin=origin)
        deadline = now + float(getattr(self.health, "deadline_seconds", 30.0))
        sent = 0

        def run(promql):
            nonlocal sent
            if float(self._clock()) > deadline:
                raise TimeoutError("deadline")
            sent += 1
            return _vector(client.instant(promql, now))

        try:
            values = run(queries["up"])
        except Exception as exc:                                     # noqa: BLE001
            out = unavailable_observation("query_failed:%s" % type(exc).__name__, now=now,
                                          origin=origin)
            out["queries_sent"] = sent
            return out
        base = {"schema": OBSERVATION_SCHEMA, "observed_at": _iso(now),
                "observed_at_epoch": now, "origin": origin,
                "limits": {"max_series": self.max_series, "arbitrary_promql": False,
                           "write_path": False, "jobs": list(BASE_JOBS + MANUAL_JOBS)}}
        if len(values) > self.max_series:
            return base | {"status": "limit", "reason": "too_many_series:%d>%d"
                           % (len(values), self.max_series), "series": [],
                           "series_total": len(values), "unscoped": None,
                           "queries_sent": sent}
        reasons: list[str] = []
        stamps: dict[tuple, float] = {}
        stamp_ok = True
        try:
            for entry in run(queries["up_timestamp"]):
                parsed = _labels_value(entry)
                if parsed is None or parsed[1] is None:
                    continue
                key = tuple(sorted(parsed[0].items()))
                # 같은 라벨 조합이 둘이면 어느 시각인지 알 수 없으므로 쓰지 않는다.
                stamps[key] = float("nan") if key in stamps else parsed[1]
        except Exception as exc:                                     # noqa: BLE001
            stamp_ok = False
            reasons.append("timestamp_query_failed:%s" % type(exc).__name__)
        series = []
        series_keys = []
        seen: set[tuple] = set()
        for entry in values:
            parsed = _labels_value(entry)
            if parsed is None:
                continue
            labels, value = parsed
            key = tuple(sorted(labels.items()))
            if key in seen:
                reasons.append("duplicate_series")
                for previous_key, previous_item in zip(series_keys, series):
                    if previous_key == key:
                        previous_item["value"] = None
                        previous_item["sample_ts"] = None
                        previous_item["duplicate_series"] = True
                        break
                continue
            seen.add(key)
            series_keys.append(key)
            stamp = stamps.get(key)
            if stamp is not None and not math.isfinite(stamp):
                stamp = None
            series.append({"labels": {name: labels[name] for name in KEPT_LABELS
                                      if name in labels},
                           "value": value, "sample_ts": stamp})
        try:
            by_job = {}
            for entry in run(queries["unscoped_by_job"]):
                parsed = _labels_value(entry)
                if parsed and parsed[1] is not None:
                    by_job[parsed[0].get("job", "")] = int(parsed[1])
            unscoped = {"status": "ok", "by_job": by_job,
                        "note": "cluster 라벨이 없는 up 계열 수(질의 평가 시각 기준)입니다. 어느 "
                                "클러스터 것인지 알 수 없어 목록에 넣지 않았습니다."}
            if getattr(self.health, "prometheus_single_cluster", False):
                unscoped = {"status": "ok", "by_job": {}, "accepted_by_job": by_job,
                            "scope_basis": "configured_single_cluster_endpoint",
                            "note": "관리자가 확인한 단일 클러스터 로컬 연결의 라벨 없는 계열입니다. "
                                    "클러스터는 연결 출처에서 정했으며 원시 라벨은 변경하지 않았습니다."}
        except Exception as exc:                                     # noqa: BLE001
            unscoped = {"status": "unknown", "by_job": None,
                        "reason": "query_failed:%s" % type(exc).__name__}
        # Redis Exporter HTTP 성공(up=1)은 DB 연결 실패(redis_up=0) 때도 가능하다.
        # 정확히 같은 원시 라벨의 단일 계열만 결합하며 누락·중복은 미확인으로 둔다.
        redis_items = {id(item) for item in series
                       if engine_family(item["labels"].get("db_engine")) == "redis"
                       or item["labels"].get("job") in ("redis", "redis-manual")}
        if redis_items:
            try:
                redis_values = run(queries["redis_up"])
                redis_stamps = run(queries["redis_up_timestamp"])
                if len(redis_values) > self.max_series or len(redis_stamps) > self.max_series:
                    raise ValueError("redis_series_limit")
                connections, connection_stamps = {}, {}
                for entries, index in ((redis_values, connections), (redis_stamps, connection_stamps)):
                    for entry in entries:
                        parsed = _labels_value(entry)
                        if parsed is not None:
                            key = tuple(sorted(parsed[0].items()))
                            index[key] = None if key in index else parsed[1]
                # 표시용으로 줄이기 전의 원시 라벨로 결합한다.
                for key, item in zip(series_keys, series):
                    if id(item) not in redis_items or item.get("duplicate_series"):
                        continue
                    item["redis_up"] = {"value": connections.get(key),
                                        "sample_ts": connection_stamps.get(key)}
            except Exception as exc:                                 # noqa: BLE001
                reasons.append("redis_up_query_failed:%s" % type(exc).__name__)
        status = "ok" if stamp_ok and not reasons else "partial"
        return base | {"status": status, "reason": ",".join(sorted(set(reasons))) or None,
                       "series": series, "series_total": len(series), "unscoped": unscoped,
                       "queries_sent": sent}


# ------------------------------------------------------------------ sources
def _variant(root: Path) -> str | None:
    if (root / "config.yaml").is_file() and (root / "deploy.sh").is_file():
        return "production"
    if (root / "scripts" / "central-sync.sh").is_file():
        return "workshop"
    return None


def _source(source_id: str, path: str | None) -> dict:
    return {"id": source_id, "status": "error", "path": path, "count": None, "reason": None}


def _manual_rows(root: Path) -> tuple[list[dict], dict]:
    source = _source("manual_registry", None)
    try:
        from . import targets
        targets._library(root)
        registry = importlib.import_module("dbops_manual.registry")
        render = importlib.import_module("dbops_manual.render")
        source["path"] = registry.relpath(root, registry.registry_path(root))
        loaded = registry.load(root)
    except Exception as exc:                                         # noqa: BLE001
        source["reason"] = "수동 등록부를 읽지 못했습니다(%s)" % type(exc).__name__
        return [], source
    rows = []
    for target in loaded["targets"]:
        selector, key, why = exclusion_selector(source="manual", engine=target["engine"],
                                                instance=target["id"])
        try:
            deployment = render.names(target)["deployment"]
        except Exception:                                            # noqa: BLE001
            deployment = None
        secret = target.get("secret") or {}
        rows.append({
            "key": "manual/%s" % target["id"], "id": target["id"],
            "engine": target["engine"], "engine_family": engine_family(target["engine"]),
            "host": target["host"], "port": target["port"],
            "database": target.get("database") or target.get("service_name") or None,
            "source": "manual", "sources": ["manual"],
            "account_id": None, "region": None, "cluster": None,
            "grade": target.get("grade"),
            "secret_ref": ({"kind": "kubernetes_secret", "name": secret.get("name"),
                            "keys": dict(secret.get("keys") or {})}
                           if secret.get("name") else None),
            "manual_target": registry.serializable(target),
            "namespace": target.get("namespace"),
            "exporter_deployment": deployment,
            "editable": True,
            "exclusion_selector": selector, "exclusion_key": key,
            "exclusion_unavailable_reason": why,
            "conflicts": [], "notes": [],
        })
    if rows:
        source.update(status="ok", count=len(rows))
    elif loaded["exists"]:
        source.update(status="empty", count=0, reason="등록부에 대상이 없습니다.")
    else:
        source.update(status="missing", count=0,
                      reason="등록부 파일이 아직 없습니다(수동 등록 0건이며 전체 0대라는 뜻 아님).")
    return rows, source


def _load_yaml(path: Path) -> Any:
    import yaml
    if path.stat().st_size > MAX_CONFIG_BYTES:
        raise ValueError("파일이 %d 바이트를 넘습니다" % MAX_CONFIG_BYTES)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _production_rows(root: Path) -> tuple[list[dict], dict]:
    source = _source("production_config", "config.yaml")
    try:
        body = _load_yaml(root / "config.yaml")
    except Exception as exc:                                         # noqa: BLE001
        first = (str(exc).splitlines() or [""])[0][:200]
        source["reason"] = "config.yaml 을 읽지 못했습니다(%s: %s)" % (type(exc).__name__, first)
        return [], source
    if not isinstance(body, dict):
        source["reason"] = "config.yaml 최상위가 매핑이 아닙니다"
        return [], source
    databases = body.get("databases")
    if databases is None:
        source.update(status="empty", count=0, reason="databases 섹션이 없습니다")
        return [], source
    if not isinstance(databases, dict):
        source["reason"] = "databases 가 매핑이 아닙니다"
        return [], source
    account = _clean(body.get("aws_account_id"))
    region = _clean(body.get("aws_region"))
    eks = body.get("eks") if isinstance(body.get("eks"), dict) else {}
    cluster = _clean(eks.get("cluster_name"))
    rows, problems = [], []
    for section in PROD_SECTIONS:
        entries = databases.get(section)
        if entries is None:
            continue
        if not isinstance(entries, list):
            problems.append("databases.%s 가 목록이 아닙니다" % section)
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                problems.append("databases.%s[%d] 가 매핑이 아닙니다" % (section, index))
                continue
            name = _clean(entry.get("table_name") if section == "dynamodb"
                          else entry.get("name"))
            if not name:
                problems.append("databases.%s[%d] 에 이름이 없습니다" % (section, index))
                continue
            notes = []
            inline = sorted(str(key) for key in entry
                            if str(key).lower() in INLINE_CREDENTIAL_FIELDS
                            and _clean(entry[key]))
            if inline:
                notes.append("inline_credential_field_ignored:%s" % ",".join(inline))
            refs = [{"kind": "aws_secretsmanager_arn", "field": field,
                     "ref": _clean(entry.get(field))}
                    for field in SECRET_REF_FIELDS if _clean(entry.get(field))]
            port = entry.get("port")
            selector, key, why = exclusion_selector(source="aws", engine=section,
                                                    instance=name, account_id=account,
                                                    region=region, cluster=cluster)
            rows.append({
                "key": "declared/production/%s/%s" % (section, name), "id": name,
                "engine": section, "engine_family": engine_family(section),
                "host": _clean(entry.get("endpoint")) if section != "dynamodb" else None,
                "port": port if isinstance(port, int) and not isinstance(port, bool) else None,
                "database": _clean(entry.get("service_name")),
                "source": "declared", "sources": ["declared"],
                "account_id": account, "region": region, "cluster": cluster,
                "grade": None, "secret_ref": refs[0] if len(refs) == 1 else (refs or None),
                "manual_target": None, "editable": False,
                "declared_at": "config.yaml databases.%s[%d]" % (section, index),
                "exclusion_selector": selector, "exclusion_key": key,
                "exclusion_unavailable_reason": why,
                "conflicts": [], "notes": notes,
            })
    status = "partial" if problems else ("ok" if rows else "empty")
    source.update(status=status, count=len(rows), reason="; ".join(problems)[:500] or None)
    return rows, source


def _daily_rows(root: Path) -> tuple[list[dict], dict]:
    """daily.targets 에 명시된 서버. 일일 수집 실행 관측은 연결하지 않았다."""
    source = _source("daily_declared", DAILY_CONFIG)
    path = root / DAILY_CONFIG
    if not path.is_file():
        source.update(status="missing", count=None, reason="%s 이 없습니다" % DAILY_CONFIG)
        return [], source
    try:
        body = _load_yaml(path)
    except Exception as exc:                                         # noqa: BLE001
        source["reason"] = "%s 을 읽지 못했습니다(%s)" % (DAILY_CONFIG, type(exc).__name__)
        return [], source
    daily = body.get("daily") if isinstance(body, dict) else None
    if daily is None:
        source.update(status="empty", count=0, reason="daily 섹션이 없습니다")
        return [], source
    if not isinstance(daily, dict):
        source["reason"] = "daily 섹션이 매핑이 아닙니다"
        return [], source
    entries = daily.get("targets")
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        source["reason"] = "daily.targets 가 목록이 아닙니다"
        return [], source
    rows, problems = [], []
    for index, entry in enumerate(entries):
        name = _clean(entry.get("id")) if isinstance(entry, dict) else None
        if not name:
            problems.append("daily.targets[%d] 에 id 가 없습니다" % index)
            continue
        engine = _clean(entry.get("engine"))
        port = entry.get("port")
        secret = _clean(entry.get("secret_name"))
        rows.append({
            "key": "declared/daily/%s" % name, "id": name, "engine": engine,
            "engine_family": engine_family(engine),
            "host": _clean(entry.get("host")),
            "port": port if isinstance(port, int) and not isinstance(port, bool) else None,
            "database": _clean(entry.get("database")),
            "source": "daily_declared", "sources": ["daily_declared"],
            "account_id": None, "region": None, "cluster": None,
            "grade": None,
            "secret_ref": {"kind": "kubernetes_secret", "name": secret} if secret else None,
            "manual_target": None, "editable": False,
            "exporter_deployment": _clean(entry.get("exporter_deployment")),
            "declared_at": "%s daily.targets[%d]" % (DAILY_CONFIG, index),
            "exclusion_selector": None, "exclusion_key": None,
            "exclusion_unavailable_reason": "daily_target_scope_unknown",
            "conflicts": [], "notes": [],
        })
    status = "partial" if problems else ("ok" if rows else "empty")
    source.update(status=status, count=len(rows), reason="; ".join(problems)[:500] or None)
    return rows, source


# ------------------------------------------------------------------ merge
def _group_series(series: list, cluster: str | None, *,
                  single_cluster_endpoint: bool = False) -> tuple[dict, int, int]:
    """(scope 별 계열 묶음, 식별 불가 수, 범위 밖 cluster 수). 범위 밖 계열은 버린다."""
    groups: dict[tuple, list] = {}
    unidentified = out_of_scope = 0
    for item in series:
        labels = (item.get("labels") if isinstance(item, dict) else None) or {}
        expected_label = None if single_cluster_endpoint else cluster
        if _clean(labels.get("cluster")) != expected_label:
            out_of_scope += 1
            continue
        instance = _clean(labels.get("db_instance"))
        family = engine_family(labels.get("db_engine"))
        if not instance or not family:
            unidentified += 1
            continue
        manual = (labels.get("db_source") == MANUAL_DB_SOURCE
                  and str(labels.get("job", "")).endswith("-manual"))
        key = ("manual" if manual else "aws", cluster, _clean(labels.get("account_id")),
               _clean(labels.get("region")), family, instance)
        groups.setdefault(key, []).append(item)
    return groups, unidentified, out_of_scope


def _single_cluster_origin(origin: Any) -> bool:
    """서비스가 저장한 관측의 명시적 단일 클러스터 로컬 연결 근거를 확인한다."""
    if not isinstance(origin, dict):
        return False
    port = origin.get("prometheus_local_port")
    return (origin.get("scope_basis") == "configured_single_cluster_endpoint"
            and origin.get("endpoint_kind") == "eks_prometheus"
            and origin.get("connection_kind") == "loopback_forward"
            and bool(origin.get("prometheus_namespace"))
            and isinstance(port, int) and not isinstance(port, bool)
            and 1024 <= port <= 65535)


def _collection(items: list, now: float, freshness: float) -> dict:
    jobs = sorted({str((item.get("labels") or {}).get("job", "")) for item in items})
    engines = sorted({str((item.get("labels") or {}).get("db_engine", "")) for item in items})
    redis = any(engine_family(engine) == "redis" for engine in engines) or any(
        job in ("redis", "redis-manual") for job in jobs)
    fresh_up = fresh_down = stale = missing_ts = unknown = 0
    stamps = []
    for item in items:
        stamp = item.get("sample_ts")
        if item.get("duplicate_series"):
            unknown += 1
            continue
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) \
                or not math.isfinite(stamp):
            missing_ts += 1
            continue
        age = now - float(stamp)
        stamps.append(float(stamp))
        if age < -FUTURE_SKEW_SECONDS or age > freshness:
            stale += 1
        elif item.get("value") == 0.0:
            fresh_down += 1
        elif item.get("value") != 1.0:
            unknown += 1
        elif not redis:
            fresh_up += 1
        else:
            connection = item.get("redis_up") if isinstance(item.get("redis_up"), dict) else {}
            connection_ts = connection.get("sample_ts")
            if not isinstance(connection_ts, (int, float)) or isinstance(connection_ts, bool) \
                    or not math.isfinite(connection_ts) \
                    or not -FUTURE_SKEW_SECONDS <= now - connection_ts <= freshness:
                unknown += 1
            elif connection.get("value") == 1.0:
                stamps.append(float(connection_ts))
                fresh_up += 1
            elif connection.get("value") == 0.0:
                stamps.append(float(connection_ts))
                fresh_down += 1
            else:
                unknown += 1
    if (fresh_up and (fresh_down or stale or missing_ts or unknown)) or (
            redis and fresh_down and (stale or missing_ts or unknown)):
        status = "partial"
        reason = ("수집 확인 계열 %d개, 실패 %d개, 오래됨 %d개, 시각 없음 %d개, 미확인 %d개입니다"
                  % (fresh_up, fresh_down, stale, missing_ts, unknown))
    elif fresh_up:
        status = "up"
        reason = ("스크레이프(up=1)와 Redis/Valkey 연결(redis_up=1)이 확인됐습니다." if redis else
                  "스크레이프 성공(up=1)이 확인됐습니다. DB 연결 정상 판정은 아닙니다.")
    elif fresh_down:
        status = "down"
        reason = ("Redis/Valkey 스크레이프(up=0) 또는 연결(redis_up=0) 실패가 확인됐습니다." if redis else
                  "신선한 계열이 모두 up=0 입니다(스크레이프 실패).")
    elif unknown:
        status = "unknown"
        reason = ("스크레이프 성공만으로 Redis/Valkey 연결을 판정하지 않습니다. 신선한 redis_up 값과 원본 시각을 확인할 수 없습니다."
                  if redis else "유효한 up 값(0 또는 1)을 확인할 수 없습니다.")
    elif stale:
        status = "stale"
        reason = "마지막 원본 수집 시각이 신선도 기준(%g초)을 벗어났습니다." % freshness
    else:
        status, reason = "timestamp_missing", "원본 수집 시각을 읽지 못해 신선도를 판정하지 않았습니다."
    oldest = min(stamps) if stamps else None
    return {"status": status, "reason": reason, "observed_at": _iso(oldest),
            "age_seconds": round(now - oldest, 3) if oldest is not None else None,
            "series_total": len(items), "series_up": fresh_up,
            "series_down": fresh_down, "series_unknown": unknown,
            "connection_metric": "redis_up" if redis else None,
            "series_fresh": fresh_up + fresh_down, "jobs": jobs, "db_engines": engines}


def _no_collection(status: str, reason: str) -> dict:
    return {"status": status, "reason": reason, "observed_at": None, "age_seconds": None,
            "series_total": None, "series_up": None, "series_fresh": None, "jobs": [],
            "db_engines": []}


def _candidates(row: dict, groups: dict) -> tuple[list, bool]:
    """(병합 후보, scope 미상이라 병합을 거부했는지)."""
    family, name = row["engine_family"], row["id"]
    if row["source"] == "manual":
        return [key for key in groups if key[0] == "manual" and key[4] == family
                and key[5] == name], False
    same_name = [key for key in groups if key[0] == "aws" and key[4] == family
                 and key[5] == name]
    if not (row["account_id"] and row["region"] and row["cluster"]):
        return [], bool(same_name)
    return [key for key in same_name if key[1] == row["cluster"]
            and key[2] == row["account_id"] and key[3] == row["region"]], False


def _observation_state(observation: Any) -> tuple[dict | None, str, str | None, str | None]:
    """(관측, 상태, 사유, 검증된 cluster). 사용할 수 없으면 상태는 ok/partial 이 아니다."""
    if observation is None:
        return None, "not_loaded", "운영 관측을 아직 읽지 않았습니다(조회 꺼짐 또는 새로고침 전).", None
    if not isinstance(observation, dict):
        return None, "unavailable", "관측 형식이 올바르지 않습니다.", None
    status = observation.get("status")
    if status == "limit":
        return observation, "limit", str(observation.get("reason") or "계열 상한 초과"), None
    if status not in ("ok", "partial"):
        return observation, "unavailable", str(observation.get("reason")
                                               or "운영 관측을 사용할 수 없습니다."), None
    if not isinstance(observation.get("series"), list):
        return observation, "unavailable", "관측 계열 목록이 없습니다.", None
    epoch = observation.get("observed_at_epoch")
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool) or not math.isfinite(epoch):
        return observation, "unavailable", "관측 시각이 없어 사용하지 않았습니다.", None
    cluster = (observation.get("origin") or {}).get("cluster_name") \
        if isinstance(observation.get("origin"), dict) else None
    try:
        from .platform_health import validate_cluster
        cluster = validate_cluster(cluster)
    except Exception:                                                # noqa: BLE001
        return observation, "unavailable", "관측 cluster 범위를 확인할 수 없어 사용하지 않았습니다.", None
    return observation, status, observation.get("reason"), cluster


def read(repo: Any, observation: dict | None = None, *, now: float | None = None,
         freshness_seconds: float = FRESHNESS_SECONDS) -> dict:
    """현재 감시 대상 목록. 소스 오류는 예외가 아니라 ``sources[].status=error`` 로 남긴다."""
    root = Path(repo)
    if not root.is_absolute():
        raise ValueError("the repository root must be an absolute path")
    now = float(time.time() if now is None else now)
    variant = _variant(root)
    rows: list[dict] = []
    sources: list[dict] = []
    manual, source = _manual_rows(root)
    rows += manual
    sources.append(source)
    if variant == "production":
        declared, source = _production_rows(root)
    elif variant == "workshop":
        declared, source = [], _source("declared", None)
        source.update(status="empty", count=0,
                      reason="이 저장소 루트에는 config.yaml 이 없어 선언된 대상 목록이 없습니다")
    else:
        declared, source = [], _source("declared", None)
        source["reason"] = "AWS_AI_DBOPS 체크아웃이 아닙니다"
    rows += declared
    sources.append(source)
    daily, source = _daily_rows(root)
    rows += daily
    sources.append(source)

    obs, obs_status, obs_reason, cluster = _observation_state(observation)
    usable = obs_status in ("ok", "partial")
    single_cluster_endpoint = usable and _single_cluster_origin((obs or {}).get("origin"))
    obs_source = {"id": "prometheus_up", "status": obs_status, "path": None,
                  "count": None, "reason": obs_reason,
                  "observed_at": (obs or {}).get("observed_at"),
                  "origin": (obs or {}).get("origin")}
    reasons: list[str] = []
    groups: dict = {}
    unidentified = out_of_scope = None
    observation_age = None
    if usable:
        groups, unidentified, out_of_scope = _group_series(
            obs["series"], cluster, single_cluster_endpoint=single_cluster_endpoint)
        obs_source["count"] = len(groups)
        observation_age = round(now - float(obs["observed_at_epoch"]), 3)
        if obs_status == "partial":
            reasons.append("observation_partial")
        if unidentified:
            reasons.append("unidentified_series")
        if out_of_scope:
            reasons.append("out_of_scope_series_skipped")
        unscoped = obs.get("unscoped") if isinstance(obs.get("unscoped"), dict) else {}
        if unscoped.get("status") != "ok":
            reasons.append("unscoped_check_unknown")
        elif unscoped.get("by_job"):
            reasons.append("unscoped_series_present")
        if observation_age > freshness_seconds:
            reasons.append("observation_old")
        if observation_age < -FUTURE_SKEW_SECONDS:
            reasons.append("observation_future")
    else:
        reasons.append({"not_loaded": "observation_not_loaded", "limit": "observation_limit"}
                       .get(obs_status, "observation_unavailable"))
    sources.append(obs_source)

    claimed: set = set()
    for row in rows:
        if row["source"] == "daily_declared":
            row["collection"] = _no_collection(
                "not_observable", "일일 수집 대상으로 명시된 서버입니다. 일일 실행 관측은 연결되지 "
                "않았고 up 상태와 같은 뜻이 아닙니다.")
            continue
        if not usable:
            row["collection"] = _no_collection(
                "limit" if obs_status == "limit" else "unavailable", obs_reason or "")
            continue
        if row["engine_family"] == "dynamodb":
            row["collection"] = _no_collection(
                "not_observable", "DynamoDB 는 cloudwatch-exporter 하나의 up 이라 테이블별 "
                "수집 여부를 확인할 수 없습니다.")
            continue
        candidates, scope_refused = _candidates(row, groups)
        candidates = [key for key in candidates if key not in claimed]
        if len(candidates) == 1:
            key = candidates[0]
            claimed.add(key)
            row["collection"] = _collection(groups[key], now, freshness_seconds)
            row["sources"] = sorted(set(row["sources"]) | {"observed"})
            row["cluster_observed"] = key[1]
            if single_cluster_endpoint:
                row["observed_scope_basis"] = "configured_single_cluster_endpoint"
                row["notes"].append("관측 클러스터는 라벨이 아니라 확인된 로컬 연결의 출처입니다.")
        elif len(candidates) > 1:
            row["conflicts"].append("ambiguous_scope")
            row["collection"] = _no_collection(
                "missing", "같은 이름이 여러 scope 에서 관측돼 이 행에 합치지 않았습니다.")
        elif scope_refused:
            row["conflicts"].append("scope_unknown_not_merged")
            row["collection"] = _no_collection(
                "missing", "선언의 계정·리전·클러스터가 비어 있어 같은 이름의 관측 계열과 합치지 "
                "않았습니다(관측 행을 별도로 표시).")
        elif not groups:
            row["collection"] = _no_collection(
                "no_data", "관측은 성공했지만 범위 안 up 계열이 0건입니다(cluster 라벨·수집 배선 확인).")
        else:
            row["collection"] = _no_collection("missing", "이 대상의 up 계열이 관측되지 않았습니다.")

    for key in sorted(k for k in groups if k not in claimed):
        kind, g_cluster, account, region, family, instance = key
        engines = sorted({str((item.get("labels") or {}).get("db_engine", ""))
                          for item in groups[key]})
        grades = sorted({str((item.get("labels") or {}).get("monitoring_grade"))
                         for item in groups[key]
                         if (item.get("labels") or {}).get("monitoring_grade")})
        source_kind = "manual" if kind == "manual" else "aws"
        selector, ex_key, why = exclusion_selector(
            source=source_kind,
            engine=(engines[0] if kind == "manual" and len(engines) == 1 else family), instance=instance, account_id=account,
            region=region, cluster=g_cluster)
        row = {
            "key": "observed/%s/%s/%s/%s/%s/%s" % (kind, g_cluster or "-", account or "-",
                                                   region or "-", family, instance),
            "id": instance, "engine": engines[0] if len(engines) == 1 else family,
            "engine_family": family, "host": None, "port": None, "database": None,
            "source": "observed", "sources": ["observed"],
            "account_id": account, "region": region, "cluster": g_cluster,
            "grade": grades[0] if len(grades) == 1 else None, "secret_ref": _NO_REFERENCE,
            "manual_target": None, "editable": False,
            "exclusion_selector": selector, "exclusion_key": ex_key,
            "exclusion_unavailable_reason": why, "conflicts": [], "notes": [],
            "collection": _collection(groups[key], now, freshness_seconds),
        }
        if kind == "manual":
            row["notes"].append("수동 job 계열이지만 현재 등록부에 없는 ID 입니다(등록부 밖 배포 가능).")
        if single_cluster_endpoint:
            row["observed_scope_basis"] = "configured_single_cluster_endpoint"
            row["notes"].append("클러스터는 확인된 로컬 연결의 출처이며 원시 계열에 cluster 라벨은 없습니다.")
            row["exclusion_selector"] = row["exclusion_key"] = None
            row["exclusion_unavailable_reason"] = "cluster_label_missing"
        rows.append(row)

    by_name: dict[tuple, list] = {}
    by_endpoint: dict[tuple, list] = {}
    for row in rows:
        by_name.setdefault((row["engine_family"], row["id"]), []).append(row)
        if row["host"] and row["port"]:
            by_endpoint.setdefault((row["engine_family"], row["host"].lower(), row["port"]),
                                   []).append(row)
    for label, index in (("same_name", by_name), ("same_endpoint", by_endpoint)):
        for group in index.values():
            if len(group) > 1:
                for row in group:
                    row["conflicts"] += ["%s:%s" % (label, other["key"])
                                         for other in group if other is not row]
    rows.sort(key=lambda row: (row["engine_family"] or "", row["id"], row["key"]))

    by_status = {status: 0 for status in COLLECTION_STATUSES}
    for row in rows:
        by_status[row["collection"]["status"]] += 1
    for item in sources[:3]:
        if item["status"] in ("error", "partial"):
            reasons.append("source_%s:%s" % (item["status"], item["id"]))
    reasons.append("scope_limited_to_prometheus_up")
    return {
        "schema_version": SCHEMA_VERSION,
        "report_only": True,
        "variant": variant,
        "generated_at": _iso(now),
        "observed_at": obs_source["observed_at"] if usable else None,
        "items": rows,
        "sources": sources,
        "coverage": {
            "status": "partial" if usable else "unavailable",
            "complete": False,
            "reason": reasons[0],
            "reasons": reasons,
            "observation_age_seconds": observation_age,
            "observed_cluster": cluster if usable else None,
            "scope_basis": ((obs or {}).get("origin") or {}).get("scope_basis"),
            "unscoped": obs.get("unscoped") if usable else None,
            "scope_note": SCOPE_NOTE,
        },
        "counts": {
            "rows": len(rows),
            "by_source": {item["id"]: item["count"] for item in sources},
            "by_collection_status": by_status,
            "observed_groups": len(groups) if usable else None,
            "unidentified_series": unidentified,
            "out_of_scope_series": out_of_scope,
            "note": "null 은 '확인 불가'이며 0 이 아닙니다.",
        },
        "limits": {"freshness_seconds": freshness_seconds, "max_series": MAX_SERIES,
                   "jobs": list(BASE_JOBS + MANUAL_JOBS), "arbitrary_promql": False,
                   "write_path": False},
        "notes": [SCOPE_NOTE,
                  "수동 등록부 목록만으로 전체라고 하지 않습니다. 등록(local)과 실제 수집(관측)은 다릅니다."],
    }


__all__ = ["SCHEMA_VERSION", "OBSERVATION_SCHEMA", "COLLECTION_STATUSES", "Observer", "read",
           "unavailable_observation", "exclusion_selector", "engine_family"]
