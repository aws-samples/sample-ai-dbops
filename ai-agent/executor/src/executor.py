"""
Executor Lambda (FR-EXE). 승인된 단계 하나를 고정 템플릿으로 실행한다. VPC 안, dbagent_action 계정.

입력: {"incident_id", "target": {...}, "step": {step_id, action, params, approval_id, ...}}
흐름:
  1. 호출마다 대상 결속 초기화 후 target 으로 결속 (다른 DB 로 접속 불가)
  2. 실행 직전 사전 확인(pre_validate)을 다시 수행. 상황이 바뀌었으면 실행하지 않음 (FR-EXE-03)
  3. 실행 전 상태 저장 (FR-EXE-04)
  4. 1030 조치 도구 호출 → 도구 안의 require_action_allowed 가 승인 레코드를
     대상·액션·params_hash·TTL 로 검증하고 1회 소비한다 (FR-EXE-02)
  5. 실행 후 상태 저장, 결과 반환. Step Functions 는 이 호출을 재시도하지 않는다 (FR-EXE-09)

환경: OPERATION_MODE=auto_execute (실행 경로 허용), CROSS_REVIEW_ENABLED=true + 전 등급
      → 정책이 AUTO 로 분류한 조치도 승인 레코드 소비를 강제 (FR-GATE-04, auto_execute 무시)
"""

import json
import logging
from typing import Any

from actions import ACTIONS, validate_params
from security import action_guard
from security.action_guard import GuardError

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _reset():
    with action_guard._lock:  # noqa: SLF001 (호출 단위 결속 초기화)
        action_guard._bound = None  # noqa: SLF001


def _safe(v: Any) -> Any:
    return json.loads(json.dumps(v, default=str, ensure_ascii=False))


# ───────────────────────────── 상태 조회 (읽기 전용) ─────────────────────────────

def _pg_conn():
    from tools.db_action_tools import _get_action_connection
    return _get_action_connection()


def _pg_table_state(schema: str, table: str) -> dict:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            # pg_stat_user_tables 는 스키마 USAGE 없이도 보인다. VACUUM 은 이름 해석에 USAGE 가 필요하므로 함께 확인한다.
            cur.execute("""SELECT n_live_tup, n_dead_tup, last_vacuum, last_autovacuum, last_analyze, last_autoanalyze,
                                  pg_total_relation_size(relid) AS total_bytes,
                                  has_schema_privilege(current_user, schemaname, 'USAGE') AS schema_usage
                             FROM pg_stat_user_tables WHERE schemaname = %s AND relname = %s""", (schema, table))
            row = cur.fetchone()
            if not row:
                return {"exists": False}
            cols = [d[0] for d in cur.description]
            return {"exists": True, **dict(zip(cols, row))}
    finally:
        conn.close()


def _pg_index_state(index_name: str) -> dict:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT n.nspname, c.relname, pg_relation_size(c.oid), i.indisvalid
                             FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
                             JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relname = %s""", (index_name,))
            rows = cur.fetchall()
            return {"exists": bool(rows), "matches": len(rows),
                    "indexes": [{"schema": r[0], "name": r[1], "bytes": r[2], "valid": r[3]} for r in rows]}
    finally:
        conn.close()


def _pg_session_state(pid: int) -> dict:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT pid, usename, state, backend_start, xact_start, left(query, 200),
                                  cardinality(pg_blocking_pids(pid)) AS blocked_by,
                                  (SELECT count(*) FROM pg_stat_activity w WHERE %s = ANY(pg_blocking_pids(w.pid))) AS blocking
                             FROM pg_stat_activity WHERE pid = %s""", (pid, pid))
            r = cur.fetchone()
            if not r:
                return {"exists": False}
            return {"exists": True, "usename": r[1], "state": r[2], "backend_start": r[3], "xact_start": r[4],
                    "query": r[5], "blocked_by": r[6], "blocking": r[7]}
    finally:
        conn.close()


def _pg_terminate(pid: int, approval_id: str) -> dict:
    """pg_terminate_backend. 1030 kill_session 은 실행하지 않고 승인 요청만 돌려주므로 여기서 구현한다."""
    gate = action_guard.require_action_allowed("postgresql", "KILL_SESSION", {"pid": pid}, approval_id=approval_id)
    try:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                # 관리 계정(rdsadmin, 마스터)·자기 자신은 대상에서 제외
                cur.execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                                WHERE pid = %s AND pid <> pg_backend_pid()
                                  AND usename NOT IN ('rdsadmin', 'rdsrepladmin', current_user)""", (pid,))
                row = cur.fetchone()
        finally:
            conn.close()
        return {"status": "SUCCESS" if row and row[0] else "SKIPPED",
                "sql_executed": f"SELECT pg_terminate_backend({pid})",
                "message": "세션 종료 신호 전송" if row and row[0] else "대상 세션 없음 또는 종료 불가 계정"}
    finally:
        action_guard._release_action_lock("KILL_SESSION", gate["db_identifier"], gate.get("lock_token", ""))  # noqa: SLF001


def _my_table_state(schema: str, table: str) -> dict:
    from tools.mysql_action_tools import _get_mysql_action_connection
    conn = _get_mysql_action_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, DATA_FREE, UPDATE_TIME
                             FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s""", (schema, table))
            r = cur.fetchone()
            if not r:
                # information_schema 는 권한이 있는 것만 보여 준다: 스키마가 안 보이면 "없다" 가 아니라 "권한이 없다" 일 수 있다
                cur.execute("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (schema,))
                return {"exists": False, "schema_visible": bool(cur.fetchone())}
            vals = list(r.values()) if isinstance(r, dict) else list(r)
            return {"exists": True, "table_rows": vals[0], "data_length": vals[1], "index_length": vals[2],
                    "data_free": vals[3], "update_time": vals[4]}
    finally:
        conn.close()


# ───────────────────────────── 액션별 실행 ─────────────────────────────

# 권한이 없어 막힌 조치에 붙이는 안내. 예전 버전으로 만든 계정이거나 (MySQL) 계정을 만든 뒤에 생긴 스키마일 때 생긴다
REBOOTSTRAP_HINT = ("AI 스택 배포의 '설정 변경 후 다시 배포'에서 'DB 계정 부트스트랩 다시 실행'을 켜고 다시 배포하면 "
                    "지금 있는 스키마에 권한이 들어갑니다.")


def _run(action: str, p: dict, approval_id: str) -> tuple[dict, dict, dict]:
    """→ (before, result, after)"""
    if action in ("PG_ANALYZE", "PG_VACUUM_ANALYZE"):
        before = _pg_table_state(p["schema"], p["table"])
        if not before.get("exists"):
            return before, {"status": "SKIPPED", "message": "테이블이 없습니다 (사전 확인 실패)"}, {}
        if before.get("schema_usage") is False:
            # 승인 기록을 쓰기 전에 막는다 (실행해도 permission denied for schema 로 실패)
            return before, {"status": "BLOCKED", "message": f"조치 계정에 스키마 {p['schema']} USAGE 권한이 없습니다 "
                                                          f"(사전 확인 실패). {REBOOTSTRAP_HINT}"}, {}
        from tools import db_action_tools as t
        result = (t.run_analyze(p["schema"], p["table"], approval_id=approval_id) if action == "PG_ANALYZE"
                  else t.run_vacuum(p["schema"], p["table"], full=False, approval_id=approval_id))
        return before, result, _pg_table_state(p["schema"], p["table"])
    if action == "PG_REINDEX_CONCURRENTLY":
        before = _pg_index_state(p["index_name"])
        if before.get("matches") != 1:
            return before, {"status": "SKIPPED", "message": "인덱스가 없거나 같은 이름이 여러 스키마에 있습니다"}, {}
        from tools import db_action_tools as t
        result = t.reindex_concurrently(p["index_name"], approval_id=approval_id,
                                        schema=before["indexes"][0]["schema"])
        return before, result, _pg_index_state(p["index_name"])
    if action == "PG_TERMINATE_BACKEND":
        before = _pg_session_state(p["pid"])
        if not before.get("exists"):
            return before, {"status": "SKIPPED", "message": "대상 세션이 이미 없습니다 (사전 확인 실패)"}, {}
        if before.get("blocking", 0) == 0 and before.get("state") != "idle in transaction":
            return before, {"status": "SKIPPED",
                            "message": "대상 세션이 지금은 다른 세션을 막고 있지 않고 idle in transaction 도 아닙니다"}, {}
        result = _pg_terminate(p["pid"], approval_id)
        return before, result, _pg_session_state(p["pid"])
    if action in ("MY_ANALYZE_TABLE", "MY_OPTIMIZE_TABLE", "MY_ADD_INDEX_INPLACE"):
        before = _my_table_state(p["schema"], p["table"])
        if not before.get("exists") and before.get("schema_visible") is False:
            # 조치 계정은 계정을 만들 때 있던 스키마에만 권한이 있다 (bootstrap.py): 그 뒤에 만든 스키마는 보이지 않는다
            return before, {"status": "BLOCKED", "message": f"스키마 {p['schema']} 가 없거나 조치 계정에 이 스키마의 권한이 없습니다 "
                                                          f"(사전 확인 실패). {REBOOTSTRAP_HINT}"}, {}
        if not before.get("exists"):
            return before, {"status": "SKIPPED", "message": "테이블이 없습니다 (사전 확인 실패)"}, {}
        from tools import mysql_action_tools as t
        if action == "MY_ANALYZE_TABLE":
            result = t.analyze_table(p["schema"], p["table"], approval_id=approval_id)
        elif action == "MY_OPTIMIZE_TABLE":
            result = t.optimize_table(p["schema"], p["table"], approval_id=approval_id)
        else:
            result = t.create_index_online(p["schema"], p["table"], p["index_name"], list(p["columns"]),
                                           approval_id=approval_id)
        return before, result, _my_table_state(p["schema"], p["table"])
    if action == "MY_KILL_BLOCKING":
        from tools import mysql_action_tools as t
        # kill_blocking_query 가 실행 직전에 이 thread 가 실제로 다른 세션을 막는지 다시 확인한다
        result = t.kill_blocking_query(p["thread_id"], reason="approved incident step", approval_id=approval_id)
        return {}, result, {}
    raise ValueError(f"실행 수단이 없는 조치: {action}")


def lambda_handler(event: dict, context) -> dict:
    step, target = event["step"], event["target"]
    action, params = step.get("action"), step.get("params") or {}
    base = {"step_id": step.get("step_id"), "action": action, "approval_id": step.get("approval_id")}
    spec = ACTIONS.get(action)
    if not spec or not spec["executable"] or spec["engine"] != target.get("engine"):
        return {**base, "status": "BLOCKED", "reason": "실행할 수 없는 조치"}
    errors = validate_params(action, params)
    if errors:
        return {**base, "status": "BLOCKED", "reason": "; ".join(errors)}
    db_id = target.get("cluster_id") or target.get("instance_id")

    _reset()
    try:
        # PostgreSQL 테이블 · 인덱스 조치는 승인된 단계의 database 인자가 가리키는 데이터베이스에서 실행한다
        #   (없으면 예전처럼 postgres). 이 값은 승인 해시에 들어 있어, 승인 뒤에 바꾸면 가드가 거절한다
        action_guard.bind_target(db_id, spec["engine"], incident_id=event.get("incident_id", ""),
                                 database=(params.get("database") or None) if spec["engine"] == "postgresql" else None)
        before, result, after = _run(action, params, step.get("approval_id", ""))
    except GuardError as ge:
        return {**base, "status": "BLOCKED", "reason": str(ge), "guard_code": ge.code}
    except Exception as e:
        logger.exception("executor failed")
        return {**base, "status": "ERROR", "reason": f"{type(e).__name__}: {str(e)[:300]}"}
    finally:
        _reset()

    rstatus = str((result or {}).get("status", "")).upper()
    status = "EXECUTED" if rstatus in ("SUCCESS", "OK", "COMPLETED") else ("SKIPPED" if rstatus == "SKIPPED" else
                                                                          "BLOCKED" if rstatus == "BLOCKED" else "ERROR")
    out = {**base, "status": status, "result": _safe(result), "before": _safe(before), "after": _safe(after)}
    if status != "EXECUTED":
        # 도구가 실패를 error/reason 키로 돌려주면 리포트에 이유가 비어 보인다 (VACUUM ERROR 원인 미표시)
        res = result or {}
        out["reason"] = str(res.get("reason") or res.get("error") or res.get("message") or "")[:300]
    logger.info(json.dumps({k: out[k] for k in ("step_id", "action", "status")}))
    return out
