"""Read-only, target-scoped observation of registered collector metrics."""
import json
import math
import re
import time
from datetime import datetime, timezone

from .collection import ConfigError

METRIC_RE = re.compile(r"aki_[a-z0-9_]{1,46}_[a-z_][a-z0-9_]{0,63}\Z")
SCOPE_KEYS = ("account_id", "region", "cluster", "db_engine", "db_instance", "namespace")
MAX_QUERIES = 32
NOTE = "수집 확인 안 됨 — 중앙 게시와 개별 지표 관측은 별도입니다. 게시 완료는 지표 수집 완료를 뜻하지 않습니다. 선언된 aurora_postgresql(Aurora PostgreSQL) 대상만 관측합니다."
WAIT = "관측 대기(예약 작업 약 10분, 조회 값 재사용 최대 3600초(1시간), 표본 수집 주기까지 대기할 수 있습니다). 빈 결과·수집 제외·SQL 오류 여부는 별도 확인이 필요합니다."


def unavailable_report(reason):
    return {"items": [], "notes": [NOTE, "확인 불가: " + reason], "read_only": True}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def observe(client, names, scope, current_scope, *, now=None, published_at=None, deadline=None):
    now = time.time() if now is None else float(now)
    if (not isinstance(scope, dict) or scope != current_scope or set(scope) != set(SCOPE_KEYS)
            or any(not isinstance(v, str) or len(v) > 253 or any(ord(c) < 32 for c in v)
                   for v in scope.values())
            or any(not scope[k] for k in SCOPE_KEYS if k != "cluster")):
        raise ConfigError("지표 조회 범위가 현재 대상과 일치하지 않습니다")
    if (not isinstance(names, (list, tuple)) or not names or len(names) > 16
            or any(not isinstance(n, str) or not METRIC_RE.fullmatch(n) for n in names)
            or len(set(names)) != len(names)):
        raise ConfigError("등록 검증을 통과한 aki_* 메트릭 이름만 조회할 수 있습니다")
    selector = ",".join(k + "=" + json.dumps(scope[k], ensure_ascii=True) for k in SCOPE_KEYS)
    rows = []
    for name in names:
        row = {"metric": name, "status": "pending", "label": "관측 대기", "reason": WAIT,
               "last_sample_at": None, "last_sample_epoch": None, "scope": dict(scope)}
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("observation_deadline")
            data = client.instant("timestamp(%s{%s})" % (name, selector), now)
            if not isinstance(data, dict) or data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
                raise ValueError("invalid_vector")
            stamps = []
            for entry in data["result"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("metric"), dict):
                    raise ValueError("invalid_series")
                labels = entry["metric"]
                if any(str(labels.get(k, "")) != scope[k] for k in SCOPE_KEYS):
                    raise ValueError("response_scope_mismatch")
                raw = entry.get("value")
                if not isinstance(raw, (list, tuple)) or len(raw) != 2:
                    raise ValueError("invalid_timestamp")
                stamp = float(raw[1])
                if not math.isfinite(stamp) or stamp <= 0 or stamp > now + 30:
                    raise ValueError("invalid_timestamp")
                if now - stamp <= 300 and (published_at is None or stamp >= published_at):
                    stamps.append(stamp)
            if stamps:
                stamp = max(stamps)
                row.update(status="observed", label="관측됨", reason="최근 scrape 표본을 관측했습니다. SQL 실행 시각·새 쿼리 반영·값의 정확성·전체 반영 완료를 뜻하지 않습니다.",
                           last_sample_at=_iso(stamp), last_sample_epoch=stamp)
        except Exception as exc:
            row.update(status="unavailable", label="확인 불가", reason="권한·연결·응답 확인 실패 (%s). 원문 오류/자격증명은 표시하지 않습니다." % type(exc).__name__)
        rows.append(row)
    return {"items": rows, "checked_at": _iso(now), "notes": [NOTE, WAIT], "read_only": True}


def published_pg(repo, change, health, *, now=None):
    from . import apply_config, target_inventory
    from .collection import load_repo_module
    out = {"items": [], "notes": [NOTE, WAIT], "read_only": True}
    if change.get("live_status") != "published_pending":
        return out
    result, plan = change.get("deploy_result") or {}, change.get("plan") or {}
    version = next((v.get("version") for v in result.get("versions", []) if v.get("engine") == "postgresql"), None)
    if plan.get("engine") == "postgresql":
        version = plan.get("version")
    if not version:
        out["notes"].append("확인 불가: PostgreSQL 게시 버전이 없어 개별 지표를 확인할 수 없습니다")
        return out
    try:
        if health is None or health._gate():
            raise ConfigError("읽기 연결이 비활성 상태이거나 연결 범위를 확인할 수 없습니다")
        if apply_config.plan_version(apply_config.source_bindings(repo, "postgresql")) != version:
            raise ConfigError("게시 이후 소스가 바뀌어 게시된 지표 목록을 확정할 수 없습니다")
        guard = load_repo_module(repo, "scripts/lib/pg_publish_guard.py", "pg_observation_guard")
        blocks = guard.check_sources(str(repo / "custom-metrics"), lambda *args: None)
        assignments = load_repo_module(repo, "scripts/lib/dbops_assignments.py", "pg_observation_assignments")
        metrics = []
        for tier in assignments.TIERS:
            chosen, _ = assignments.pg_blocks(str(repo / "custom-metrics"), tier, blocks=blocks)
            for name, spec, _ in chosen:
                if not name.startswith("aki_"):
                    continue
                metrics.extend(name + "_" + column for m in spec["metrics"] for column, meta in m.items()
                               if meta["usage"] in ("GAUGE", "COUNTER"))
        metrics = sorted(set(metrics))
        if not metrics:
            return out
        targets = target_inventory.read(repo)["items"]
        targets = [t for t in targets if t.get("engine_family") == "postgresql" and t.get("source") == "declared"]
        if not targets:
            raise ConfigError("현재 관리 범위에 계정·클러스터가 명시된 PG 대상이 없습니다")
        scopes = []
        for target in targets:
            if target.get("cluster") != health.cluster_name:
                raise ConfigError("현재 대상과 Prometheus 클러스터 범위가 일치하지 않습니다")
            scope = {"account_id": target.get("account_id"), "region": target.get("region"),
                     "cluster": "" if health.prometheus_single_cluster else target.get("cluster"),
                     "db_engine": target.get("engine"), "db_instance": target.get("id"),
                     "namespace": plan.get("namespace") or (plan.get("publish") or {}).get("namespace")}
            if not all(scope.get(k) for k in SCOPE_KEYS if k != "cluster"):
                raise ConfigError("현재 대상의 계정·리전·엔진·namespace 범위가 불완전합니다")
            scopes.append(scope)
        stamp = change.get("deploy_finished_at")
        if not isinstance(stamp, str) or not stamp:
            raise ConfigError("게시 완료 시각을 확인할 수 없어 신규 표본을 판정하지 않습니다")
        published_at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        client = health._query_client()
        deadline = time.monotonic() + min(30.0, max(0.0, float(health.deadline_seconds)))
        used = 0
        for scope in scopes:
            for start in range(0, len(metrics), 16):
                batch = metrics[start:start + 16]
                if used + len(batch) > MAX_QUERIES:
                    raise ConfigError("관측 조회 상한 32건을 넘어 나머지 대상은 확인하지 않았습니다")
                report = observe(client, batch, scope, scope, now=now, published_at=published_at,
                                 deadline=deadline)
                out["items"].extend(report["items"])
                used += len(batch)
    except (ConfigError, OSError, ValueError) as exc:
        out["notes"].append("확인 불가: " + str(exc)[:200])
    except Exception as exc:
        out["notes"].append("확인 불가: 기존 읽기 연결을 사용할 수 없습니다 (%s)" % type(exc).__name__)
    return out
