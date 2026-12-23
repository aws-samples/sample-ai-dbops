"""
AMP(Amazon Managed Prometheus) 조회 도구 - Gateway 노출용 래퍼 (AGT-003 대응).

tools/prometheus_tools.py 의 함수는 amp_endpoint/region 을 인자로 받습니다.
SigV4 자격증명으로 서명된 요청이 임의 URL 로 나가지 않도록 엔드포인트는
Lambda 환경변수(AMP_ENDPOINT)로만 정하고, 모델에는 PromQL 과 시간 범위만 노출합니다.
"""

import os
import re
import time
from typing import Literal

from tools import prometheus_tools as pt
from tools import time_window as tw

_MAX_PROMQL = 2000
_MAX_MINUTES = 360
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# exporter(custom-metrics/*/standard.yaml)의 쿼리별 누적 counter. 라벨 = SQL 식별 키
_TOP_SQL = {
    "postgresql": {"total": "pg_std_top_sql_by_time_total_time_seconds", "calls": "pg_std_top_sql_by_time_calls",
                   "keys": ("queryid", "database")},
    "mysql": {"total": "mysql_std_top_sql_by_time_total_time_seconds", "calls": "mysql_std_top_sql_by_time_exec_count",
              "keys": ("sql_digest", "schema_name")},
}


def _endpoint() -> tuple[str, str]:
    endpoint = os.environ.get("AMP_ENDPOINT", "")
    if not endpoint:
        raise RuntimeError("AMP_ENDPOINT 가 설정되지 않았습니다 (AMP 워크스페이스 미연결)")
    return endpoint, os.environ["AWS_REGION"]


def query_prometheus(promql: str, minutes: int = 0, step: str = "60s", start_time: str = "",
                     end_time: str = "") -> dict:
    """
    Workshop AMP 워크스페이스에 PromQL 을 실행합니다 (읽기 전용). EKS 의 DB exporter
    (postgres/mysql/mssql/redis exporter)와 recording rule 메트릭을 조회할 때 사용합니다.
    start_time 을 주면 그 구간의 range 쿼리입니다 (조사 중에는 incident_window 를 그대로 넣습니다).
    start_time 이 없으면 minutes=0 은 현재 시점 instant 쿼리, 1 이상은 최근 N분 range 쿼리입니다.
    range 결과가 50포인트를 넘으면 요약 통계와 함께 압축됩니다.

    Args:
        promql: PromQL 식 (예: rate(pg_stat_database_xact_commit[5m]))
        minutes: 0=instant, 1~360=최근 N분 range 쿼리 (start_time 이 있으면 무시)
        step: range 쿼리 해상도 (예: 30s, 60s, 5m)
        start_time: range 시작 (ISO 8601 UTC, 예: 2026-11-09T12:00:00Z)
        end_time: range 끝 (ISO 8601 UTC). 비우면 지금
    """
    if not promql or len(promql) > _MAX_PROMQL:
        return {"error": f"promql 은 1~{_MAX_PROMQL}자여야 합니다"}
    if start_time:
        try:
            s, e = tw.resolve(start_time, end_time)
        except ValueError as exc:
            return {"error": str(exc)}
        endpoint, region = _endpoint()
        return pt.query_amp_range(promql, start=str(int(s.timestamp())), end=str(int(e.timestamp())), step=step,
                                  amp_endpoint=endpoint, region=region)
    if not 0 <= minutes <= _MAX_MINUTES:
        return {"error": f"minutes 는 0~{_MAX_MINUTES} 범위여야 합니다"}
    endpoint, region = _endpoint()
    if minutes == 0:
        return pt.query_amp(promql, amp_endpoint=endpoint, region=region)
    end = int(time.time())
    return pt.query_amp_range(promql, start=str(end - minutes * 60), end=str(end), step=step,
                              amp_endpoint=endpoint, region=region)


def _vector(promql: str, at: int, keys: tuple, endpoint: str, region: str) -> tuple[dict, str | None]:
    """instant 쿼리 → {키 튜플: 값}, 오류."""
    r = pt.query_amp(promql, amp_endpoint=endpoint, region=region, time=str(at))
    if r.get("error") or r.get("status") not in (None, "success"):
        return {}, str(r.get("error") or r.get("status"))[:200]
    out = {}
    for s in r.get("result", []):
        try:
            out[tuple(s["metric"].get(k, "") for k in keys)] = float(s["value"][1])
        except (KeyError, ValueError, IndexError, TypeError):
            continue
    return out, None


def get_window_top_sql(engine: Literal["postgresql", "mysql"], db_instance_label: str, start_time: str,
                       end_time: str = "", limit: int = 10) -> dict:
    """
    조사 구간 안에서 실제로 쓴 실행 시간(증가분) 기준 Top SQL 과, 바로 앞 같은 길이 구간의 값을 함께 돌려줍니다.
    pg_stat_statements / performance_schema 의 '리셋 이후 누적' 순위와 달리, 이 구간에 부하를 만든 SQL 을 찾습니다.
    exporter 가 누적 Top 20 SQL 만 수집하므로, 누적 순위 밖의 SQL 은 보이지 않을 수 있습니다 (결과 note 참고).

    Args:
        engine: postgresql 또는 mysql
        db_instance_label: exporter 의 db_instance 라벨 값 (target.amp_instance_label)
        start_time: 구간 시작 (ISO 8601 UTC). 조사 중에는 incident_window.start
        end_time: 구간 끝 (ISO 8601 UTC). 비우면 지금
        limit: 반환할 SQL 수 (1~20)
    """
    spec = _TOP_SQL.get(engine)
    if not spec:
        return {"error": f"지원하지 않는 엔진: {engine}"}
    if not _LABEL_RE.match(db_instance_label or ""):
        return {"error": "db_instance_label 형식이 잘못됐습니다"}
    if not start_time:
        return {"error": "start_time 이 필요합니다 (incident_window.start)"}
    try:
        s, e = tw.resolve(start_time, end_time)
    except ValueError as exc:
        return {"error": str(exc)}
    limit = min(max(1, int(limit)), 20)
    dur = max(60, int((e - s).total_seconds()))
    rng = f"{dur}s"
    sel = f'{{db_instance="{db_instance_label}"}}'
    by = ", ".join(spec["keys"])
    # HA exporter: pod 별 increase 를 먼저 구한 뒤 max 로 접는다 (합치면 이중 계산)
    q_total = f"max by ({by}) (increase({spec['total']}{sel}[{rng}]))"
    q_calls = f"max by ({by}) (increase({spec['calls']}{sel}[{rng}]))"
    endpoint, region = _endpoint()
    end_ts, start_ts = int(e.timestamp()), int(s.timestamp())
    # 네 조회 중 하나라도 실패하면 빈 값(=호출 0, 앞 구간 없음)으로 채워 성공처럼 돌려주지 않는다.
    queried = {}
    for name, (q, at) in {"cur_t": (q_total, end_ts), "cur_c": (q_calls, end_ts),
                          "prev_t": (q_total, start_ts), "prev_c": (q_calls, start_ts)}.items():
        queried[name], err = _vector(q, at, spec["keys"], endpoint, region)
        if err:
            return {"error": f"AMP 조회 실패: {err}", "error_code": "AMP_QUERY_FAILED", "query": q}
    cur_t, cur_c, prev_t, prev_c = queried["cur_t"], queried["cur_c"], queried["prev_t"], queried["prev_c"]

    def avg_ms(t, c):
        return round(t / c * 1000, 3) if t is not None and c else None

    rows = []
    for key, t in sorted(cur_t.items(), key=lambda kv: kv[1], reverse=True)[:limit]:
        c, pt_, pc = cur_c.get(key), prev_t.get(key), prev_c.get(key)
        a, pa = avg_ms(t, c), avg_ms(pt_, pc)
        rows.append({**dict(zip(spec["keys"], key)),
                     "window_exec_seconds": round(t, 3), "window_calls": round(c) if c is not None else None,
                     "window_avg_ms": a,
                     "prior_exec_seconds": round(pt_, 3) if pt_ is not None else None,
                     "prior_calls": round(pc) if pc is not None else None, "prior_avg_ms": pa,
                     "avg_ratio": round(a / pa, 2) if a and pa else None,
                     "new_in_window": pt_ is None or pt_ == 0})
    total = sum(cur_t.values())
    for r in rows:
        r["window_share_pct"] = round(r["window_exec_seconds"] / total * 100, 1) if total else None
    if not cur_t:
        return {"engine": engine, "period": {"start": s.isoformat(), "end": e.isoformat()}, "rows": [],
                "status": "UNKNOWN", "note": "no_data: 이 구간에 exporter Top SQL 시계열이 없습니다 (standard tier 미수집 또는 exporter 중단)",
                "query": q_total}
    if total <= 0:
        # 수집된 digest 가 모두 구간 증가분 0 = '부하 없음'이 아니라 '이 구간에 실행된 SQL 이 수집 목록 밖'이다.
        # exporter 는 Top 20 만 내보내므로, 새로 등장한 SQL 은 빠질 수 있다 (v5 MY12: 0 을 근거로 정답 가설 기각).
        return {"engine": engine, "period": {"start": s.isoformat(), "end": e.isoformat()}, "rows": [],
                "status": "UNKNOWN",
                "note": ("coverage_gap: 수집된 Top SQL 모두 이 구간 증가분이 0 입니다. 구간에 실행된 SQL 이 exporter "
                         "Top 20 밖에 있다는 뜻일 수 있으며, 부하가 없다는 근거가 아닙니다. get_top_sql(PI) 로 확인하세요."),
                "query": q_total}
    return {"engine": engine, "period": {"start": s.isoformat(), "end": e.isoformat()},
            "prior_period": {"start": (s - (e - s)).isoformat(), "end": s.isoformat()},
            "rows": rows, "window_total_exec_seconds": round(total, 3),
            "note": "구간 증가분 기준. exporter 는 누적 Top 20 SQL 만 수집하므로 그 밖의 SQL 은 빠질 수 있습니다. "
                    "new_in_window=true 는 앞 구간에 실행 기록이 없던 SQL 입니다.",
            "query": q_total}


def get_prometheus_engine_metrics(
    engine: Literal["aurora-postgresql", "aurora-mysql", "sqlserver", "redis"],
    instance: str,
) -> dict:
    """
    엔진별 핵심 Prometheus 메트릭(promql/*_queries.yaml 정의)을 한 번에 조회합니다.
    HA exporter 중복은 max 로 접고, 원본 수집 시각(observed_at)을 함께 돌려줍니다.
    Valkey 는 engine=redis 로 조회합니다.

    Args:
        engine: DB 엔진
        instance: exporter 의 instance/대상 라벨 값 (예: DB 인스턴스 식별자)
    """
    endpoint, region = _endpoint()
    return pt.get_engine_metrics(engine, instance, amp_endpoint=endpoint, region=region)
