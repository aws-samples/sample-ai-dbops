"""
Evidence Chain 구축 도구

Evidence Chain 방법론을 구현합니다:
  Signal → Metric Context → Top SQL → Wait Event → Execution Plan → Root Cause → Action

세 가지 데이터 소스(CloudWatch PI, pg_stat, EXPLAIN)를 교차 검증하여
근본 원인을 식별합니다.
"""

import json
from datetime import datetime, timezone
from typing import Any, Optional

from strands import tool


@tool
def build_evidence_chain(initial_signal: dict) -> dict:
    """
    Evidence Chain을 구축합니다.

    PI = WHAT (무엇이 문제인가), pg_stat = HOW MUCH (얼마나 심각한가),
    EXPLAIN = WHY (왜 발생하는가)의 세 단계로 증거를 구조화합니다.

    이 함수는 수집 계획을 제시하며, 실제 데이터 수집은 각 Tool을 호출하여 수행합니다.

    Args:
        initial_signal: 초기 알람/시그널 정보
            {
                "alarm_name": "aiops-cpu-high",
                "metric": "CPUUtilization",
                "value": 92.5,
                "threshold": 80,
                "db_identifier": "my-aurora-cluster",
                "timestamp": "2025-01-15T10:30:00Z"
            }

    Returns:
        Evidence Chain 수집 계획:
        {
            "chain_id": "...",
            "signal": {...},
            "collection_plan": {
                "step_1_metric_context": {...},
                "step_2_top_sql": {...},
                "step_3_wait_events": {...},
                "step_4_db_diagnostics": {...},
                "step_5_execution_plan": {...}
            },
            "status": "PLAN_READY"
        }
    """
    chain_id = f"ec-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

    # 알람 유형별 수집 전략 결정
    alarm_metric = str(initial_signal.get("metric") or "").lower()
    db_identifier = initial_signal.get("db_identifier", "")

    # 메트릭 유형에 따라 진단 전략 분기
    if any(term in alarm_metric for term in ("vacuum", "dead_tup", "dead_tuple", "xmin", "xid", "horizon")):
        strategy = "vacuum_horizon_investigation"
        primary_diagnostics = ["get_autovacuum_status", "get_pg_vacuum_horizon_sessions"]
        focus_area = "Session xmin/xid, slot/prepared horizons and native diagnosis; SQL is current/last, not snapshot-opening SQL"
    elif "cpu" in alarm_metric:
        strategy = "cpu_investigation"
        primary_diagnostics = ["get_pg_stat_statements", "get_pg_stat_activity"]
        focus_area = "Top SQL with high execution time"
    elif "lock" in alarm_metric or "wait" in alarm_metric:
        strategy = "lock_investigation"
        primary_diagnostics = ["get_locks", "get_pg_stat_activity"]
        focus_area = "Blocking chains and idle-in-transaction sessions"
    elif "replication" in alarm_metric or "lag" in alarm_metric:
        strategy = "replication_investigation"
        primary_diagnostics = ["get_replication_status", "get_wal_status"]
        focus_area = "WAL generation rate and replica apply lag"
    elif "storage" in alarm_metric or "bloat" in alarm_metric:
        strategy = "bloat_investigation"
        primary_diagnostics = ["get_table_bloat", "get_autovacuum_status", "get_pg_vacuum_horizon_sessions"]
        focus_area = "Dead tuple ratio, autovacuum effectiveness and per-session xmin/xid horizon"
    else:
        strategy = "general_investigation"
        primary_diagnostics = ["get_pg_stat_activity", "get_pg_stat_statements"]
        focus_area = "Overall database health and active workload"

    collection_plan = {
        "step_1_metric_context": {
            "description": "PI = WHAT: CloudWatch/PI에서 현재 상태 확인",
            "tools": ["get_database_insight_metrics", "get_wait_events"],
            "params": {"db_identifier": db_identifier, "period_minutes": 15},
        },
        "step_2_top_sql": {
            "description": "PI = WHAT: 리소스 소비 Top SQL 식별",
            "tools": ["get_top_sql"],
            "params": {"db_identifier": db_identifier, "sort_by": "execution_time"},
        },
        "step_3_db_diagnostics": {
            "description": "pg_stat = HOW MUCH: DB 내부 상세 진단",
            "tools": primary_diagnostics,
            "focus": focus_area,
        },
        "step_4_execution_plan": {
            "description": "EXPLAIN = WHY: 문제 SQL의 실행 계획 분석",
            "tools": ["explain_query"],
            "note": "Top SQL에서 식별된 쿼리에 대해 EXPLAIN 수행",
        },
        "step_5_root_cause": {
            "description": "3소스 교차 검증으로 근본 원인 도출",
            "tools": ["correlate_findings"],
            "note": "PI + pg_stat + EXPLAIN 결과를 종합하여 판단",
        },
    }

    return {
        "chain_id": chain_id,
        "signal": initial_signal,
        "strategy": strategy,
        "collection_plan": collection_plan,
        "status": "PLAN_READY",
        "next_action": "Execute step_1_metric_context tools",
    }


@tool
def correlate_findings(
    cw_data: dict,
    pi_data: dict,
    db_data: dict,
) -> dict:
    """
    3소스(CloudWatch, PI, DB Direct) 데이터를 교차 검증합니다.

    각 소스의 증거를 비교하여 일관성을 확인하고,
    근본 원인 후보를 도출합니다.

    Args:
        cw_data: CloudWatch/PI 메트릭 데이터
            {
                "db_load_aas": 8.5,
                "cpu_pct": 92,
                "top_wait_event": "CPU",
                "top_sql_id": "abc123"
            }
        pi_data: Performance Insights Top SQL 데이터
            {
                "top_sql": [{"sql_id": "abc123", "metric": "db.sql_tokenized.stats...",
                             "metric_value": 1.2, "sql_text": None}],
                "wait_breakdown": {"CPU": 70, "IO:DataFileRead": 20, "Lock": 10}
            }
        db_data: DB 직접 조회 데이터
            {
                "pg_stat_statements": {"queryid": "abc123", "calls": 50000, "mean_time_ms": 150},
                "active_sessions": 45,
                "locks_waiting": 0,
                "bloat_tables": []
            }

    Returns:
        교차 검증 결과:
        {
            "correlation_score": 0.95,
            "root_cause_candidates": [...],
            "evidence_summary": {...},
            "confidence": "HIGH",
            "recommended_action": "..."
        }
    """
    findings = []
    correlation_score = 0.0
    confidence = "LOW"

    # 1. CPU 상관관계 분석
    cw_cpu = cw_data.get("cpu_pct")
    pi_cpu_wait = pi_data.get("wait_breakdown", {}).get("CPU")
    if cw_cpu is not None and pi_cpu_wait is not None and cw_cpu > 80 and pi_cpu_wait > 50:
        findings.append({
            "type": "CPU_BOUND",
            "evidence": f"CloudWatch CPU={cw_cpu}%, PI CPU wait={pi_cpu_wait}%",
            "correlation": "STRONG",
        })
        correlation_score += 0.4

    # 2. Top SQL 교차 검증
    cw_top_sql = cw_data.get("top_sql_id")
    pi_top_sqls = [s.get("sql_id") for s in pi_data.get("top_sql", [])]
    db_top_query = db_data.get("pg_stat_statements", {}).get("queryid")

    # R3: 같은 출처(Database Insights)의 SQL 목록끼리 비교하지 않는다.
    #     Insights Top SQL 본문과 DB pg_stat_statements 최상위 쿼리 본문이 일치할 때만 확인으로 본다.
    # R5: 접두부 비교 금지 — 상수만 정규화한 전체 문장이 같을 때만 확정, 잘린 문장은 판정 보류
    import re as _re
    def _norm_sql(s):
        # R6: 큰따옴표 식별자("Foo")는 대소문자·숫자 정규화 대상에서 제외해 보존한다.
        #     식별자를 자리표시자로 봉인 → 상수(작은따옴표 문자열·$n·숫자)만 치환 → 식별자 복원.
        s = str(s or "").strip().rstrip(";")
        idents = []
        def _seal(m):
            # R7-DIAG-023: 봉인 토큰을 숫자 없는 형태(\x00S..E\x00)로 만들어
            #   이후 숫자 리터럴 치환이 토큰 내부 숫자를 건드리지 못하게 한다.
            idents.append(m.group(0)); return f"\x00S{len(idents)-1}E\x00"
        s = _re.sub(r'"(?:[^"]|"")*"', _seal, s)      # 따옴표 식별자 봉인
        s = _re.sub(r"'(?:[^']|'')*'", "?", s)         # 문자열 리터럴
        s = _re.sub(r"\$\d+", "?", s)                  # 바인드 파라미터
        # 숫자 리터럴 치환 — 봉인 토큰(\x00S\d+E\x00) 안의 숫자는 제외(앞에 \x00S 가 오면 skip)
        s = _re.sub(r"(?<![\x00S])\b\d+(?:\.\d+)?\b(?![E\x00])", "?", s)
        s = s.lower()                                   # 비식별자 부분만 소문자화
        s = _re.sub(r"\x00[sS](\d+)[eE]\x00", lambda m: idents[int(m.group(1))], s)  # 식별자 원형 복원
        return " ".join(s.split())
    pi_raw = ((pi_data.get("top_sql") or [{}])[0] or {}).get("sql_text")
    db_raw = (db_data.get("pg_stat_statements") or {}).get("query_text")
    pi_top_text, db_top_text = _norm_sql(pi_raw), _norm_sql(db_raw)
    truncated = len(str(db_raw or "")) >= 200 or str(pi_raw or "").endswith("...")
    sql_match = bool(pi_top_text and db_top_text and pi_top_text != "n/a"
                     and not truncated and pi_top_text == db_top_text)
    if sql_match:
        findings.append({
            "type": "SQL_CONFIRMED",
            "evidence": "Top SQL confirmed in both Database Insights and pg_stat_statements (text match)",
            "correlation": "STRONG",
        })
        correlation_score += 0.3
    elif pi_data.get("top_sql") and not pi_raw:
        # 출처(PI)가 SQL 본문을 내보내지 않으면 본문 대조는 '불가' 다. 점수를 주지도,
        # 조용히 '불일치' 로 넘기지도 않는다 — sql_id 는 pg_stat_statements queryid 와
        # 식별자 공간이 달라 ID 대조로 대체할 수 없다.
        findings.append({
            "type": "SQL_TEXT_UNAVAILABLE",
            "evidence": "Top SQL 본문이 출처에서 비노출(sql_id 만 제공) — 본문 대조 불가",
            "correlation": "UNDETERMINED",
        })

    # 3. Lock 상관관계
    def _pct(name):
        # LLM 이 직접 채운 dict 도 들어온다. 숫자가 아니면 비교하지 않고 '모름' 으로 둔다.
        value = (pi_data.get("wait_breakdown") or {}).get(name)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    pi_lock_wait = _pct("Lock")
    db_locks_waiting = db_data.get("locks_waiting")
    if db_locks_waiting is not None and pi_lock_wait is not None and pi_lock_wait > 20 and db_locks_waiting > 0:
        findings.append({
            "type": "LOCK_CONTENTION",
            "evidence": f"PI Lock wait={pi_lock_wait}%, DB locks waiting={db_locks_waiting}",
            "correlation": "STRONG",
        })
        correlation_score += 0.3

    # 4. Bloat 상관관계
    db_bloat = db_data.get("bloat_tables", [])
    pi_io_wait = _pct("IO:DataFileRead")
    if db_bloat and pi_io_wait is not None and pi_io_wait > 30:
        findings.append({
            "type": "BLOAT_IO",
            "evidence": f"Table bloat detected with high IO waits",
            "correlation": "MODERATE",
        })
        correlation_score += 0.2

    # Confidence 판정
    if correlation_score >= 0.7:
        confidence = "HIGH"
    elif correlation_score >= 0.4:
        confidence = "MEDIUM"
    else:
        confidence = "LOW"

    # Root cause 후보 도출
    root_cause_candidates = []
    for finding in findings:
        if finding["correlation"] == "STRONG":
            root_cause_candidates.append(finding["type"])

    # 추천 액션 결정
    recommended_action = "ESCALATE_TO_HUMAN"
    if "CPU_BOUND" in root_cause_candidates and "SQL_CONFIRMED" in root_cause_candidates:
        recommended_action = "EXPLAIN_AND_CREATE_INDEX"
    elif "LOCK_CONTENTION" in root_cause_candidates:
        recommended_action = "IDENTIFY_BLOCKER_AND_KILL_SESSION"
    elif "BLOAT_IO" in root_cause_candidates:
        recommended_action = "VACUUM_ANALYZE"

    return {
        "correlation_score": round(min(correlation_score, 1.0), 2),
        "confidence": confidence,
        "findings": findings,
        "root_cause_candidates": root_cause_candidates,
        "recommended_action": recommended_action,
        "evidence_summary": {
            "cloudwatch_signals": cw_data,
            "pi_signals": pi_data,
            "db_direct_signals": db_data,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@tool
def format_incident_context(chain: dict) -> dict:
    """
    Evidence Chain 결과를 구조화된 인시던트 리포트로 포맷합니다.

    사람이 읽기 쉬운 JSON 리포트를 생성합니다.
    Slack/SNS 알림이나 후속 분석에 사용됩니다.

    Args:
        chain: Evidence Chain 전체 데이터
            {
                "chain_id": "ec-20250115103000",
                "signal": {...},
                "findings": [...],
                "root_cause": "...",
                "action_taken": "...",
                "verification": {...}
            }

    Returns:
        구조화된 인시던트 리포트 (JSON)
    """
    signal = chain.get("signal", {})
    findings = chain.get("findings", [])
    root_cause = chain.get("root_cause", "Unknown")
    action_taken = chain.get("action_taken", "None")
    verification = chain.get("verification", {})

    # 심각도 판정
    severity = "INFO"
    correlation_score = chain.get("correlation_score", 0)
    if correlation_score >= 0.7:
        severity = "CRITICAL" if signal.get("value", 0) > signal.get("threshold", 100) * 1.5 else "WARNING"
    elif correlation_score >= 0.4:
        severity = "WARNING"

    report = {
        "incident_id": chain.get("chain_id", "unknown"),
        "severity": severity,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "signal": f"{signal.get('alarm_name', 'N/A')}: "
                      f"{signal.get('metric', 'N/A')} = {signal.get('value', 'N/A')} "
                      f"(threshold: {signal.get('threshold', 'N/A')})",
            "db_identifier": signal.get("db_identifier", "N/A"),
            "root_cause": root_cause,
            "action_taken": action_taken,
        },
        "evidence_chain": {
            "total_findings": len(findings),
            "findings": findings,
        },
        "resolution": {
            "status": verification.get("verdict", "PENDING"),
            "improvement": verification.get("improvement_pct", None),
            "details": verification,
        },
        "metadata": {
            "agent": "DB Operations Agent",
            "methodology": "Evidence Chain (PI→pg_stat→EXPLAIN)",
            "sources_checked": 3,
        },
    }

    return report


# ─────────────────────────────────────────────────────────────────────────────
# AUDIT A07: code-owned 수집 — 실제 도구를 이 모듈이 직접 호출하고 출처·대상·시각을 기록한다.
#   correlate_findings 에 LLM 이 직접 dict 를 채워 넣는 대신 이 함수를 사용한다.
# ─────────────────────────────────────────────────────────────────────────────
def _plain(fn):
    return getattr(fn, "func", None) or getattr(fn, "__wrapped__", None) or fn


@tool
def collect_and_correlate(db_identifier: str, period_minutes: int = 15) -> dict:
    """
    CloudWatch·Database Insights·DB 직접 조회를 코드가 직접 호출해 근거를 수집하고 교차 검증합니다.

    각 근거에는 source(호출한 도구), status(OK/ERROR/NO_DATA), observed_at(조회 시각)이 기록되며,
    오류·결측 근거는 상관 점수 계산에서 제외됩니다. 프롬프트로 값을 채워 넣지 않습니다.

    Args:
        db_identifier: 바인딩된 대상 DB 식별자 (bind_investigation_target 과 동일해야 함)
        period_minutes: 조회 기간(분)
    """
    from tools import cloudwatch_tools as cw
    from tools import db_diagnostic_tools as dbt
    from security.action_guard import current_target

    bound = (current_target() or {}).get("db_identifier")
    if bound and bound != db_identifier:
        return {"status": "BLOCKED", "reason": f"바인딩된 대상({bound})과 요청 대상({db_identifier})이 다릅니다."}

    provenance, now = {}, datetime.now(timezone.utc).isoformat()

    def run(name, fn, *a, **k):
        try:
            r = _plain(fn)(*a, **k)
            if isinstance(r, dict) and (r.get("error") or r.get("status") in ("BLOCKED", "UNSUPPORTED")):
                st = "ERROR"
            elif isinstance(r, dict) and r.get("status") == "NO_DATA":
                # 도구가 '수집 없음' 을 선언하면 그 선언을 따른다. metric_group·period 같은
                # 에코 필드가 비어 있지 않다는 이유로 OK 로 세면 결측이 근거로 집계된다.
                st = "NO_DATA"
            elif not r or (isinstance(r, dict) and not any(
                    v not in (None, [], {}, "") for k2, v in r.items()
                    if k2 not in ("status", "source", "issues"))):
                st = "NO_DATA"   # R2: 빈 응답을 OK 로 세지 않음. issues 만 있어도 데이터가 아니다
            elif isinstance(r, dict) and r.get("status") == "PARTIAL":
                # 부분 결측을 OK 로 세면 '일부만 본 근거' 가 완전한 근거처럼 집계된다.
                # 값은 그대로 쓰되(버리면 더 나쁘다) 등급에서 구분한다.
                st = "PARTIAL"
            else:
                st = "OK"
        except Exception as e:  # noqa: BLE001
            r, st = {"error": str(e)}, "ERROR"
        # R2: 출처별 실제 조회 시각 기록
        provenance[name] = {"status": st, "observed_at": datetime.now(timezone.utc).isoformat(),
                            "error": (r or {}).get("error") if st == "ERROR" else None,
                            "issues": list((r or {}).get("issues") or []) if isinstance(r, dict) else []}
        return r if st in ("OK", "PARTIAL") else {}

    cpu = run("cloudwatch_cpu", cw.get_database_insight_metrics, db_identifier, "cpu", period_minutes)
    waits = run("insights_wait_events", cw.get_wait_events, db_identifier, period_minutes)
    top = run("insights_top_sql", cw.get_top_sql, db_identifier, "execution_time", 5)
    stmts = run("db_pg_stat_statements", dbt.get_pg_stat_statements, "total_exec_time", 5)
    locks = run("db_locks", dbt.get_locks)
    bloat = run("db_table_bloat", dbt.get_table_bloat, 20)

    wait_breakdown = {}
    for c in waits.get("categories", []) or []:
        key = "CPU" if c.get("wait_type") == "CPU" else (
            "Lock" if str(c.get("wait_type", "")).startswith("Lock") else
            ("IO:DataFileRead" if c.get("wait_event") == "DataFileRead" else c.get("wait_event")))
        pct = c.get("pct")
        if pct is None:
            # 비율을 못 구한 항목을 0 으로 합치면 '그 대기는 없었다'로 읽힌다.
            # 사유는 provenance[...]["issues"] 에 남는다.
            continue
        wait_breakdown[key] = round(wait_breakdown.get(key, 0) + pct, 1)

    cw_data = {"cpu_pct": (cpu.get("statistics") or {}).get("max")}   # R3: top_sql_id 는 Insights 와 같은 출처라 제외
    pi_data = {"top_sql": top.get("sql_list", []), "wait_breakdown": wait_breakdown}
    db_data = {"pg_stat_statements": (stmts.get("statements") or [{}])[0] if stmts.get("statements") else {},
               "locks_waiting": len(locks.get("blocking_chains") or []) if locks else None,
               "bloat_tables": bloat.get("tables", []) if bloat else None}

    # 결측 값은 0 으로 대체하지 않는다 — correlate 가 비교하지 않도록 키 자체를 제거
    cw_data = {k: v for k, v in cw_data.items() if v is not None}
    db_data = {k: v for k, v in db_data.items() if v not in (None, {})}
    result = _plain(correlate_findings)(cw_data, pi_data, db_data)
    ok = [k for k, v in provenance.items() if v["status"] == "OK"]
    partial = [k for k, v in provenance.items() if v["status"] == "PARTIAL"]
    usable = ok + partial
    # [FullScan3x B5-09] prefix(split("_")[0]) 집계는 cloudwatch_* 와 insights_* 를 독립 2소스로 세지만
    #   둘 다 get_database_insight_metrics(CloudWatch/PI) 같은 출처다. 명시 매핑으로 'CW/PI 1종 AND DB 직접 1종'
    #   을 요구한다(PRODUCTION cross_validate(min_sources=2) 와 의미 일치). DB 근거 전무 시 ESCALATE 유지.
    _SOURCE_OF = {
        "cloudwatch_cpu": "cw_pi", "insights_wait_events": "cw_pi", "insights_top_sql": "cw_pi",
        "db_pg_stat_statements": "db", "db_locks": "db", "db_table_bloat": "db",
    }
    # 소스 종류 판정에는 PARTIAL 도 넣는다 — 부분 결측이라도 그 소스는 실제로 조회됐다.
    _ok_sources = {_SOURCE_OF.get(k) for k in usable}
    _ok_sources.discard(None)
    result.update({
        "db_identifier": db_identifier,
        "provenance": provenance,
        "sources_ok": ok,
        "sources_partial": partial,
        "sources_unavailable": [k for k in provenance if k not in usable],
        "evidence_source_classes": sorted(_ok_sources),
        "sufficient_evidence": ("cw_pi" in _ok_sources and "db" in _ok_sources),
    })
    if not result["sufficient_evidence"]:
        result["confidence"] = "LOW"
        result["recommended_action"] = "ESCALATE_TO_HUMAN"
        result["note"] = "근거 소스가 2종 미만 — 원인 확정·조치 권고 불가"
    elif partial and result.get("confidence") == "HIGH":
        # 부분 결측 위에서 최고 등급을 주지 않는다. 사유는 provenance[*]["issues"] 에 있다.
        result["confidence"] = "MEDIUM"
        result["partial_note"] = "일부 근거가 PARTIAL(부분 결측) — 등급을 한 단계 낮춤: %s" % ", ".join(partial)
    return result
