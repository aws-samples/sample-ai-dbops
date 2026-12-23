"""
Approved on-demand PostgreSQL target diagnostics (read-only, bounded, per-incident).

Why this module exists
  Existing PostgreSQL diagnostics (tools/db_diagnostic_tools.py) are Top-N snapshots:
  pg_stat_activity Top50, blocking chains Top50, pg_stat_statements Top20. When an
  approved incident diagnosis already names ONE target (a session identity, a statement
  identity, one relation/index pair), those Top-N tools can omit exactly that target and
  the omission is indistinguishable from "nothing wrong". These three tools read the
  named target only.

What this module never does
  - No raw SQL text: no query text column is ever selected, so no masking is relied upon.
  - No EXPLAIN / EXPLAIN ANALYZE, no heap/index physical scan, no pgstattuple.
  - No arbitrary caller SQL: every statement here is a fixed parameterized query.
  - No termination/cancel/VACUUM/ANALYZE/DDL/GUC change/log activation.
  - No always-on collection: on_demand only, one approved target per call.

Approval
  Each tool first calls tools.diagnostic_workflow.require_diagnostic_execution(
  tool_name, arguments) and refuses to connect unless that authenticated workflow
  returns an execution grant for exactly this tool, these argument values and the
  currently bound incident DB. A registry entry or a capability flag is NOT approval.

Load bounds (stated truthfully)
  Every statement sets a server-side statement_timeout, and the module also keeps a
  monotonic total active-query deadline: the next statement gets
  min(per_statement_ms, remaining_total_ms) and no statement starts once the remaining
  total is below _MIN_SLICE_MS. The per-statement timeout is NOT a total deadline, and
  the client-side total budget cannot interrupt a statement already running on the
  server; it only prevents starting further statements.
"""

import datetime
import math
import re
import time

from strands import tool

try:
    from tools import db_diagnostic_tools as _ddt
except ImportError:  # 오프라인 테스트/런타임 경로 차이 (기존 모듈들과 같은 관례)
    import db_diagnostic_tools as _ddt


_GRAPH_PER_STATEMENT_MS = 1000
_GRAPH_TOTAL_MS = 5000
_GRAPH_LOCK_MS = 100
_STATEMENT_PER_STATEMENT_MS = 2000
_STATEMENT_TOTAL_MS = 5000
_METADATA_PER_STATEMENT_MS = 1000
_METADATA_TOTAL_MS = 3000
_METADATA_LOCK_MS = 100
_MIN_SLICE_MS = 100                 # 남은 총예산이 이보다 적으면 다음 문장을 시작하지 않는다
_MAX_DEPTH = 16
_MAX_NODES = 128
_MAX_EDGES = 256
_MAX_CATALOG_ROWS = 50
_MAX_NON_SESSION_HOLDERS = 20
_MAX_PID = 2147483647               # PostgreSQL backend PID 는 int4

_QUERYID_RE = re.compile(r"\A-?[0-9]{1,20}\Z")
_ASPECTS = ("extended_statistics", "fk_support", "index_equivalence")

_LIMIT_NOTE = ("설계 제한값이며 부하 측정값이 아니다. per-statement timeout 은 총 시간 상한이 "
               "아니고, 클라이언트 총예산은 이미 서버에서 실행 중인 문장을 중단시키지 못한다 "
               "(다음 문장을 시작하지 않을 뿐이다).")


class _Budget:
    """Monotonic total active-query budget; shrinks each statement timeout."""

    def __init__(self, total_ms, per_statement_ms):
        self.total_ms = int(total_ms)
        self.per_statement_ms = int(per_statement_ms)
        self._started = time.monotonic()
        self.statements = 0
        self.applied = []
        self.exhausted = False

    def remaining_ms(self):
        spent = (time.monotonic() - self._started) * 1000.0
        return int(math.floor(self.total_ms - spent))

    def slice_ms(self):
        remaining = self.remaining_ms()
        if remaining < _MIN_SLICE_MS:
            self.exhausted = True
            return None
        return min(self.per_statement_ms, remaining)

    def report(self):
        return {
            "per_statement_timeout_ms": self.per_statement_ms,
            "total_active_budget_ms": self.total_ms,
            "min_statement_slice_ms": _MIN_SLICE_MS,
            "statements_executed": self.statements,
            "applied_statement_timeouts_ms": list(self.applied),
            "remaining_total_budget_ms": max(self.remaining_ms(), 0),
            "total_budget_exhausted": self.exhausted,
            "note": _LIMIT_NOTE,
        }


def _budget_blocked(label):
    return "BLOCKED: total_active_budget_exhausted ({})".format(label)


def _budgeted_rows(cur, budget, label, query, params=None):
    """
    총예산을 적용해 보조 조회 1건을 실행한다.

    반환은 기존 _read_rows 와 같은 (rows, status) 계약이다. 서버측 상한을 걸 수 없거나
    총예산이 남지 않으면 조회를 하지 않고 BLOCKED 로 끝낸다(fail-closed).
    """
    slice_ms = budget.slice_ms()
    if slice_ms is None:
        return None, _budget_blocked(label)
    status = _ddt._set_statement_timeout(cur, slice_ms)
    if not _ddt._timeout_enforced(status):
        return None, _ddt._timeout_blocked(status)
    budget.applied.append({"label": label, "statement_timeout_ms": slice_ms})
    budget.statements += 1
    return _ddt._read_rows(cur, label, query, params)


def _set_lock_timeout(cur, lock_timeout_ms):
    try:
        cur.execute(_ddt._pg_timeout_sql("lock_timeout", lock_timeout_ms))
        return "OK"
    except Exception as exc:  # noqa: BLE001 — 상태로 보고한다
        return "NOT_SET: {}".format(_ddt._error_tag(exc))


def _cycle_detected(edges):
    """수집된 엣지 집합에서 순환을 찾는다 (노드<=128, 엣지<=256 이므로 DFS 로 충분).

    서버측 재귀는 중복 전개를 막기 위해 경로를 들고 다니지 않으므로, 순환 판정은 여기서 한다.
    절단된 엣지 집합에서 순환이 안 보이는 것은 '순환 없음'의 증명이 아니다(graph_complete 참조).
    """
    if edges is None:
        return None
    graph = {}
    for edge in edges:
        waiter, blocker = edge.get("waiter_pid"), edge.get("blocker_pid")
        if isinstance(waiter, int) and isinstance(blocker, int):
            graph.setdefault(waiter, set()).add(blocker)
    state = {}
    for start in list(graph):
        if state.get(start):
            continue
        stack = [(start, iter(graph.get(start, ())))]
        state[start] = 1
        while stack:
            node, children = stack[-1]
            advanced = False
            for child in children:
                if state.get(child) == 1:
                    return True
                if state.get(child) is None:
                    state[child] = 1
                    stack.append((child, iter(graph.get(child, ()))))
                    advanced = True
                    break
            if not advanced:
                state[node] = 2
                stack.pop()
    return False


def _now():
    return _ddt._jsonable(datetime.datetime.now(datetime.timezone.utc))


def _base_result(tool_name, arguments):
    return {
        "tool": tool_name,
        "arguments": dict(arguments),
        "observed_at": _now(),
        "collection_status": "UNKNOWN",
        "target_scope": "one approved target in the bound incident database",
        "source_status": {},
        "limits": {},
        "grant": None,
        "live_verified": False,
        "automatic_change_recommendation_allowed": False,
        "safety": {
            "mode": "read_only_report",
            "performed_writes": False,
            "executed_target_workload_sql": False,
            "returned_sql_text": False,
            "physical_scan": False,
        },
        "remaining_limitations": [],
    }


def _blocked(result, error_code, detail=None, status="BLOCKED"):
    result["collection_status"] = status
    result["error_code"] = error_code
    if detail:
        result["error"] = detail
    return result


def _current_target_identifier():
    try:
        from security.action_guard import current_target
    except Exception:  # noqa: BLE001
        return None
    try:
        target = current_target() or {}
    except Exception:  # noqa: BLE001
        return None
    value = target.get("db_identifier") if isinstance(target, dict) else None
    return value if isinstance(value, str) and value else None


def _grant(result, tool_name, arguments):
    """
    인증된 공통 workflow 의 실행 grant 를 요구한다 (없으면 DB 에 접속하지 않는다).

    registry 등록이나 capability flag 는 승인이 아니다. 직접 호출이든 레지스트리 호출이든
    이 관문을 지나야 하며, 모듈이 없거나 계약 키가 없으면 수집 0 으로 끝낸다.
    """
    try:
        try:
            from tools.diagnostic_workflow import require_diagnostic_execution
        except ImportError:
            from diagnostic_workflow import require_diagnostic_execution
    except Exception as exc:  # noqa: BLE001
        _blocked(result, "DIAGNOSTIC_WORKFLOW_UNAVAILABLE",
                 "공통 진단 승인 workflow 를 불러올 수 없다: {}".format(_ddt._error_tag(exc)))
        return None
    try:
        grant = require_diagnostic_execution(tool_name, dict(arguments))
    except Exception as exc:  # noqa: BLE001 — 거부 사유 원문(민감정보 가능)은 흘리지 않는다
        _blocked(result, "DIAGNOSTIC_EXECUTION_NOT_GRANTED", _ddt._error_tag(exc))
        return None
    if not isinstance(grant, dict):
        _blocked(result, "GRANT_CONTRACT_INCOMPLETE", "grant 가 dict 가 아니다")
        return None
    for key in ("tool_name", "arguments", "db_identifier"):
        if key not in grant:
            _blocked(result, "GRANT_CONTRACT_INCOMPLETE", "grant 필수 키 누락: {}".format(key))
            return None
    if grant.get("tool_name") != tool_name or grant.get("arguments") != dict(arguments):
        _blocked(result, "GRANT_ARGUMENT_MISMATCH", "승인된 도구/인자와 실행 인자가 다르다")
        return None
    if not isinstance(grant.get("db_identifier"), str) or not grant["db_identifier"]:
        _blocked(result, "GRANT_CONTRACT_INCOMPLETE", "grant.db_identifier 가 비어 있다")
        return None
    if _current_target_identifier() != grant["db_identifier"]:
        _blocked(result, "TARGET_NOT_BOUND_OR_CHANGED",
                 "승인 대상 DB 와 현재 결속된 대상 DB 가 다르다")
        return None
    result["grant"] = {
        "tool_name": grant.get("tool_name"),
        "db_identifier": grant.get("db_identifier"),
        "incident_id": grant.get("incident_id"),
        "engine": grant.get("engine"),
        "expires_at": grant.get("expires_at"),
        "recorded_only_fields": sorted(k for k in grant
                                       if k not in ("tool_name", "arguments", "db_identifier")),
        "note": ("진단 실행 동의이며 어떤 변경 작업(종료/취소/VACUUM/ANALYZE/DDL/GUC/로그 활성화)도 "
                 "승인하지 않는다. 변경은 별도 승인과 대상 재확인이 필요하다."),
    }
    return grant


def _target_still_bound(result, grant):
    """연결 직후 대상 DB 결속을 다시 확인한다(그 사이 전환/해제를 수집으로 덮지 않는다)."""
    if _current_target_identifier() != grant.get("db_identifier"):
        _blocked(result, "TARGET_NOT_BOUND_OR_CHANGED",
                 "수집 중 대상 DB 결속이 바뀌었거나 해제되었다")
        return False
    return True


def _connect(result):
    try:
        return _ddt._get_db_connection("readonly")
    except Exception as exc:  # noqa: BLE001
        result["source_status"]["connection"] = _ddt._error_tag(exc)
        _blocked(result, "CONNECTION_FAILED", status="ERROR")
        return None


def _parse_timestamp(value):
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.datetime.fromisoformat(text)


def _rollup(statuses):
    """소스 상태를 하나의 수집 상태로 올린다. 실패를 '정상 0건'으로 바꾸지 않는다."""
    values = [s for s in statuses if s is not None]
    if any(str(s).startswith("BLOCKED") for s in values):
        return "BLOCKED"
    if any(str(s) != "OK" for s in values):
        return "PARTIAL"
    return "OK"


# ---------------------------------------------------------------------------
# 1) 선택 세션 1건의 lock/blocking 그래프
# ---------------------------------------------------------------------------

# backend_start 미지정('')은 timestamptz 로 캐스팅할 수 없고 OR 의 단축 평가도 보장되지
# 않으므로, NULLIF 로 빈 값을 NULL 로 바꿔 캐스팅 오류 없이 '미지정'을 표현한다.
_GRAPH_IDENTITY_QUERY = """
    SELECT a.pid,
           a.backend_start,
           (%s = '' OR a.backend_start = NULLIF(%s, '')::timestamptz) AS identity_match,
           a.datid, a.datname, a.usename, a.application_name, a.backend_type,
           a.state, a.wait_event_type, a.wait_event,
           a.backend_xid::text AS backend_xid, a.backend_xmin::text AS backend_xmin,
           a.xact_start, a.query_start, a.state_change,
           (SELECT oid FROM pg_database WHERE datname = current_database()) AS current_dbid,
           current_database() AS current_database,
           current_setting('server_version_num')::int AS server_version_num,
           clock_timestamp() AS observed_at
    FROM pg_stat_activity a
    WHERE a.pid = %s
    LIMIT 1
"""

# 경로(path)를 들고 다니면 다이아몬드/수렴 그래프에서 같은 노드가 경로마다 다시 전개되어
# pg_blocking_pids() 호출이 깊이에 따라 지수적으로 늘어난다(반환 LIMIT 은 CTE 완료 후 적용되므로
# 작업량을 묶지 못한다). UNION(중복 제거)으로 (waiter, blocker, depth) 삼중을 한 번만 전개해
# 작업량을 깊이 x 구분 엣지 수로 유한하게 묶고, 순환 판정은 수집된 엣지 집합에서 클라이언트가
# 한다(_cycle_detected). 순환 때문에 서버측 전개가 멈추지 않지만 깊이 상한이 끝을 보장한다.
_GRAPH_EDGE_QUERY = """
    WITH RECURSIVE g(waiter_pid, blocker_pid, depth) AS (
        SELECT a.pid, b.pid, 1
        FROM pg_stat_activity a
        JOIN LATERAL unnest(pg_blocking_pids(a.pid)) AS b(pid) ON true
        WHERE a.pid = %s
      UNION
        SELECT g.blocker_pid, b.pid, g.depth + 1
        FROM g
        JOIN LATERAL unnest(pg_blocking_pids(g.blocker_pid)) AS b(pid) ON true
        WHERE g.depth < %s
    )
    SELECT waiter_pid, blocker_pid, depth, clock_timestamp() AS observed_at
    FROM g
    ORDER BY depth, waiter_pid, blocker_pid
    LIMIT %s
"""

_GRAPH_NODE_QUERY = """
    SELECT t.pid AS pid,
           (a.pid IS NOT NULL) AS activity_visible,
           a.backend_start, a.datid, a.datname, a.usename, a.application_name,
           a.backend_type, a.state, a.wait_event_type, a.wait_event,
           a.backend_xid::text AS backend_xid, a.backend_xmin::text AS backend_xmin,
           a.xact_start, a.query_start, a.state_change,
           clock_timestamp() AS observed_at
    FROM unnest(%s::int[]) AS t(pid)
    LEFT JOIN pg_stat_activity a ON a.pid = t.pid
    ORDER BY t.pid
    LIMIT %s
"""

_GRAPH_LOCK_QUERY = """
    SELECT l.pid, l.locktype, l.mode, l.granted, l.fastpath,
           l.database AS dbid, l.relation, l.page, l.tuple,
           l.transactionid::text AS transactionid, l.virtualtransaction, l.virtualxid,
           l.classid AS advisory_classid, l.objid AS advisory_objid,
           l.objsubid AS advisory_objsubid,
           (to_jsonb(l)->>'waitstart') AS waitstart,
           (current_setting('server_version_num')::int >= 140000) AS waitstart_supported,
           clock_timestamp() AS observed_at
    FROM pg_locks l
    WHERE l.pid = ANY(%s::int[])
    ORDER BY l.granted, l.pid, l.locktype, l.mode
    LIMIT %s
"""

# pg_locks.pid 가 NULL 인 보유자(준비된 2단계 커밋 트랜잭션 등) — "PID 0/세션 아님" 자리.
#   대상 세션이 기다리는 락 객체와 같은 객체를 잡고 있는 건만 가져온다(전수 조회 금지).
_GRAPH_NON_SESSION_HOLDER_QUERY = """
    SELECT l.locktype, l.mode, l.granted, l.database AS dbid, l.relation,
           l.page, l.tuple, l.virtualxid,
           l.transactionid::text AS transactionid,
           l.classid AS advisory_classid, l.objid AS advisory_objid,
           l.objsubid AS advisory_objsubid,
           p.database AS prepared_database, p.owner AS prepared_owner,
           p.prepared AS prepared_at,
           md5(p.gid) AS prepared_gid_hash,
           clock_timestamp() AS observed_at
    FROM pg_locks l
    LEFT JOIN pg_prepared_xacts p ON p.transaction = l.transactionid
    WHERE l.pid IS NULL
      AND EXISTS (
            SELECT 1 FROM pg_locks w
            WHERE w.pid = ANY(%s::int[]) AND NOT w.granted
              AND w.locktype = l.locktype
              AND w.database IS NOT DISTINCT FROM l.database
              AND w.relation IS NOT DISTINCT FROM l.relation
              AND w.page IS NOT DISTINCT FROM l.page
              AND w.tuple IS NOT DISTINCT FROM l.tuple
              AND w.virtualxid IS NOT DISTINCT FROM l.virtualxid
              AND w.transactionid IS NOT DISTINCT FROM l.transactionid
              AND w.classid IS NOT DISTINCT FROM l.classid
              AND w.objid IS NOT DISTINCT FROM l.objid
              AND w.objsubid IS NOT DISTINCT FROM l.objsubid)
    ORDER BY l.locktype, l.mode
    LIMIT %s
"""


@tool
def get_pg_target_lock_graph(target_pid: int = 0, target_backend_start: str = "",
                             max_depth: int = 8) -> dict:
    """
    승인된 세션 1건(pid@backend_start)의 blocking/lock 그래프를 조회합니다 (읽기 전용).

    기존 get_locks 는 blocking chain 상위 50건만 돌려주므로, 사건에서 이미 지목된 세션이
    그 50건에 없으면 "대기 없음"과 구분되지 않습니다. 이 도구는 지목된 PID 에서 시작하는
    경로만 재귀적으로(깊이 상한) 따라가고, 세션이 아닌 보유자(pg_locks.pid IS NULL —
    준비된 2단계 커밋 등)와 advisory 락 키 메타데이터를 버리지 않습니다.

    확정하지 않는 것:
    - 하나의 근본 원인 PID 를 단정하지 않습니다. 깊이/노드/엣지 상한 초과, 순환, 권한으로
      가려진 필드, 보이지 않는 노드가 있으면 root_attribution 은 INCONCLUSIVE 입니다.
    - page/tuple 은 락이 걸린 물리 위치이며 업무 행이나 그 소유자가 아닙니다.
    - 반환 행수 상한(엣지 256)은 DB 작업량 상한이 아닙니다. 전개는 깊이 x 레벨별 구분 엣지
      수로 묶이고, 실제 종료는 statement_timeout/lock_timeout 이 보장합니다.
    - 순환은 수집된 엣지 집합 안에서만 판정합니다(절단되면 미검출 가능).
    - 종료/취소 권한을 주지 않고, SQL 원문은 수집하지 않습니다.

    Args:
        target_pid: 진단 대상 backend PID (1..2147483647). 0 은 INVALID_INPUT 입니다
            (pg_locks 쪽의 '세션 아닌 보유자'는 입력이 아니라 결과로 표현합니다).
        target_backend_start: 대상 세션의 backend_start(ISO8601). 지정하면 DB 측에서
            timestamptz 로 비교해 PID 재사용 오귀속을 막습니다(불일치 시 수집 중단).
            빈 값이면 식별이 확정되지 않은 상태로 보고합니다.
        max_depth: blocking 경로 추적 깊이 (1..16, 기본 8).

    Returns:
        그래프 증거 JSON (edges/nodes/locks/non_session_holders, 상한·예산, 수집 상태)
    """
    tool_name = "postgresql.get_pg_target_lock_graph"
    arguments = {"target_pid": target_pid, "target_backend_start": target_backend_start,
                 "max_depth": max_depth}
    result = _base_result(tool_name, arguments)
    result["remaining_limitations"] = [
        "Snapshot of one instant; pg_locks and pg_stat_activity are read in separate statements",
        "pg_blocking_pids() reports current blockers, not the originating root or business cause",
        "Cross-database or unprivileged sessions appear with masked/NULL fields, not as absent",
        "page/tuple identify a physical lock location, never a business row or its owner",
        "No termination, cancellation or lock release authority is granted by this evidence",
    ]

    try:
        target_pid = _ddt._require_int("target_pid", target_pid, 1, _MAX_PID)
        target_backend_start = _ddt._require_text("target_backend_start",
                                                  target_backend_start, 64)
        max_depth = _ddt._require_int("max_depth", max_depth, 1, _MAX_DEPTH)
    except _ddt._InvalidInput as exc:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = exc.field
        result["error"] = "{}: {}".format(exc.field, exc.reason)
        return result

    backend_start = target_backend_start.strip()
    if backend_start:
        try:
            _parse_timestamp(backend_start)
        except Exception:  # noqa: BLE001
            result["collection_status"] = "INVALID_INPUT"
            result["invalid_field"] = "target_backend_start"
            result["error"] = "target_backend_start: ISO8601 timestamp 만 허용한다"
            return result

    arguments = {"target_pid": target_pid, "target_backend_start": target_backend_start,
                 "max_depth": max_depth}
    result["arguments"] = dict(arguments)
    grant = _grant(result, tool_name, arguments)
    if grant is None:
        return result

    budget = _Budget(_GRAPH_TOTAL_MS, _GRAPH_PER_STATEMENT_MS)
    result["limits"] = {
        "max_depth": max_depth, "max_depth_allowed": _MAX_DEPTH,
        "max_nodes": _MAX_NODES, "max_edges": _MAX_EDGES,
        "max_non_session_holders": _MAX_NON_SESSION_HOLDERS,
        "lock_timeout_ms": _GRAPH_LOCK_MS,
        "sql_handling": "query text is not selected at all; no masking is relied upon",
        "graph_expansion": {
            "statements": 1,
            "deduplication": "UNION: (waiter, blocker, depth) 삼중을 한 번만 전개한다",
            "cycle_detection": "클라이언트측 DFS (서버 재귀는 경로를 들고 다니지 않는다)",
            "returned_rows_limit": _MAX_EDGES,
            "returned_rows_limit_is_not_work_limit": True,
            "worst_case_blocking_pid_expansions": None,
            "worst_case_is_unbounded_by_return_cap": True,
            "work_bound_note": ("반환 행수 상한(LIMIT {})은 DB 작업량 상한이 아니다. 레벨별 "
                                "엣지 수를 서버측에서 강제하는 장치가 없으므로 pg_blocking_pids() "
                                "호출 횟수의 유한한 worst case 를 이 도구는 주장하지 않는다"
                                "(그래서 null 이다). 전개는 깊이 <= {} 로만 제한되고, 실제 종료 "
                                "보장은 서버측 statement_timeout 과 lock_timeout 뿐이다. "
                                "pg_blocking_pids() 는 호출마다 lock manager 를 훑는다."
                                .format(_MAX_EDGES, max_depth)),
        },
        "budget": budget.report(),
    }
    edges_truncated = nodes_truncated = locks_truncated = holders_truncated = False
    invisible, masked = [], []
    conn = _connect(result)
    if conn is None:
        return result
    try:
        if not _target_still_bound(result, grant):
            return result
        with conn.cursor(cursor_factory=_ddt.psycopg2.extras.RealDictCursor) as cur:
            lock_status = _set_lock_timeout(cur, _GRAPH_LOCK_MS)
            result["source_status"]["lock_timeout"] = lock_status
            if lock_status != "OK":
                return _blocked(result, "LOCK_BUDGET_NOT_SET",
                                "lock_timeout 을 걸 수 없으면 경합 중 조회를 시작하지 않는다")

            identity, status = _budgeted_rows(cur, budget, "target_session_identity",
                                              _GRAPH_IDENTITY_QUERY,
                                              (backend_start, backend_start, target_pid))
            result["source_status"]["target_session_identity"] = status
            if status != "OK":
                result["collection_status"] = ("BLOCKED" if status.startswith("BLOCKED")
                                               else "PARTIAL")
                return result
            if not identity:
                result["collection_status"] = "NOT_FOUND_OR_NOT_VISIBLE"
                result["target_session"] = None
                result["identity_verified"] = False
                result["root_attribution"] = "INCONCLUSIVE"
                result["interpretation"] = (
                    "대상 PID 가 pg_stat_activity 에 보이지 않는다. 종료됨/다른 DB/권한 부족을 "
                    "구분할 수 없으므로 '문제 없음'이 아니다.")
                return result
            row = dict(identity[0])
            result["target_session"] = row
            result["server_version_num"] = row.get("server_version_num")
            if backend_start and row.get("identity_match") is not True:
                return _blocked(result, "PID_REUSED_OR_IDENTITY_MISMATCH",
                                "PID 는 재사용된다. backend_start 가 일치하지 않아 수집을 중단했다")
            result["identity_verified"] = bool(backend_start) and row.get("identity_match") is True
            result["identity_key"] = "{}@{}".format(row.get("pid"), row.get("backend_start"))

            edges, edge_status = _budgeted_rows(cur, budget, "blocking_graph",
                                                _GRAPH_EDGE_QUERY,
                                                (target_pid, max_depth, _MAX_EDGES + 1))
            result["source_status"]["blocking_graph"] = edge_status
            edges_truncated = edges is not None and len(edges) > _MAX_EDGES
            if edges is not None:
                edges = edges[:_MAX_EDGES]
            result["edges"] = edges
            result["edges_truncated"] = edges_truncated
            result["cycle_detected"] = _cycle_detected(edges)
            result["cycle_detection_scope"] = (
                "수집된(절단 가능) 엣지 집합 안에서만 판정한다. False 는 '순환 없음'의 증명이 "
                "아니라 '이 범위에서 보이지 않는다'는 뜻이다.")
            depth_reached = (None if not edges else max(e.get("depth") or 0 for e in edges))
            result["max_depth_reached"] = depth_reached
            result["depth_limit_reached"] = bool(depth_reached is not None
                                                 and depth_reached >= max_depth)

            pids = [target_pid]
            for edge in (edges or []):
                for key in ("waiter_pid", "blocker_pid"):
                    value = edge.get(key)
                    if isinstance(value, int) and value not in pids:
                        pids.append(value)
            nodes_truncated = len(pids) > _MAX_NODES
            pids = pids[:_MAX_NODES]
            result["node_pids"] = list(pids)
            result["nodes_truncated"] = nodes_truncated

            nodes, node_status = _budgeted_rows(cur, budget, "graph_nodes",
                                                _GRAPH_NODE_QUERY, (pids, _MAX_NODES))
            result["source_status"]["graph_nodes"] = node_status
            result["nodes"] = nodes
            invisible = [n.get("pid") for n in (nodes or [])
                         if n.get("activity_visible") is not True]
            masked = [n.get("pid") for n in (nodes or [])
                      if n.get("activity_visible") is True and n.get("state") is None]
            result["nodes_not_visible"] = invisible
            result["nodes_with_masked_fields"] = masked

            locks, locks_status = _budgeted_rows(cur, budget, "target_locks",
                                                 _GRAPH_LOCK_QUERY, (pids, _MAX_EDGES + 1))
            result["source_status"]["target_locks"] = locks_status
            locks_truncated = locks is not None and len(locks) > _MAX_EDGES
            result["locks"] = None if locks is None else locks[:_MAX_EDGES]
            result["locks_truncated"] = locks_truncated
            result["advisory_keys"] = None if locks is None else [
                {k: lock.get(k) for k in ("pid", "granted", "advisory_classid",
                                          "advisory_objid", "advisory_objsubid")}
                for lock in locks[:_MAX_EDGES] if lock.get("locktype") == "advisory"]

            holders, holders_status = _budgeted_rows(
                cur, budget, "non_session_holders", _GRAPH_NON_SESSION_HOLDER_QUERY,
                (pids, _MAX_NON_SESSION_HOLDERS + 1))
            result["source_status"]["non_session_holders"] = holders_status
            holders_truncated = holders is not None and len(holders) > _MAX_NON_SESSION_HOLDERS
            result["non_session_holders"] = (None if holders is None
                                             else holders[:_MAX_NON_SESSION_HOLDERS])
            result["non_session_holders_truncated"] = holders_truncated
            result["non_session_holder_semantics"] = (
                "pg_locks.pid IS NULL (세션 아님: 준비된 2단계 커밋 등). PID 0/NULL 로 보이는 "
                "보유자를 버리지 않고 그대로 표시하며, 이 보유자 쪽으로는 그래프를 더 따라갈 수 "
                "없다. gid 원문 대신 해시(md5)로만 상관키를 제공한다.")
    finally:
        # 조기 반환 경로에서도 실제 적용된 timeout/소진 여부가 보이게 갱신한다.
        result["limits"]["budget"] = budget.report()
        conn.close()

    status = _rollup([result["source_status"].get(k) for k in
                      ("target_session_identity", "blocking_graph", "graph_nodes",
                       "target_locks", "non_session_holders")])
    truncated = bool(edges_truncated or nodes_truncated or locks_truncated or holders_truncated)
    if status == "OK" and truncated:
        status = "TRUNCATED"
    result["collection_status"] = status
    complete = (status == "OK"
                and result.get("identity_verified") is True
                and not truncated
                and not result.get("depth_limit_reached")
                and result.get("cycle_detected") is False
                and not invisible and not masked
                and result.get("non_session_holders") == [])
    result["graph_complete"] = complete
    result["root_attribution"] = "SINGLE_PATH_CANDIDATE" if complete else "INCONCLUSIVE"
    result["interpretation"] = (
        "이 결과는 지목된 PID 에서 시작하는 경로만 본 것이다. 상한 초과·순환·가려진 필드·보이지 "
        "않는 노드·세션 아닌 보유자가 하나라도 있으면 root 를 단정하지 않는다(INCONCLUSIVE). "
        "SINGLE_PATH_CANDIDATE 도 '이 경로에서 더 위가 보이지 않는다'는 뜻이며 업무상 원인이나 "
        "종료 정당성을 뜻하지 않는다.")
    return result


# ---------------------------------------------------------------------------
# 2) 선택된 정확 복합 identity 1건의 statement 통계
# ---------------------------------------------------------------------------

_STATEMENT_CONTEXT_QUERY = """
    SELECT (SELECT oid FROM pg_database WHERE datname = current_database()) AS current_dbid,
           current_database() AS current_database,
           current_setting('server_version_num')::int AS server_version_num,
           pg_postmaster_start_time() AS postmaster_start_time,
           clock_timestamp() AS observed_at
"""

_STATEMENT_EXTENSION_QUERY = """
    SELECT e.extversion,
           (to_regclass('pg_catalog.pg_stat_statements_info') IS NOT NULL) AS info_view_available
    FROM pg_extension e
    WHERE e.extname = 'pg_stat_statements'
    LIMIT 1
"""

_STATEMENT_RESET_QUERY = """
    SELECT (to_jsonb(i)->>'dealloc')::bigint AS dealloc,
           (to_jsonb(i)->>'stats_reset') AS stats_reset,
           clock_timestamp() AS observed_at
    FROM pg_stat_statements_info i
    LIMIT 1
"""

# 질의 원문(query 컬럼)은 선택 자체를 하지 않는다 — 마스킹에 의존하지 않는다.
# total_exec_time/mean_exec_time 은 pg_stat_statements 1.8(PG13 동반) 신설 열이다. 확장이
# 1.7 로 남아 있으면(서버 버전과 확장 버전은 별개로 올라간다) 해당 열이 없어 질의 전체가
# undefined_column 으로 죽는다. 다른 버전가변 열과 같은 방식으로 to_jsonb 로 읽고 1.7 의
# total_time/mean_time 으로 폴백한다. 1.7 의 total_time 은 계획시간을 포함하지 않으므로
# 의미는 같고, 계획/실행 분리만 불가하다(exec_time_columns_split_supported 로 표시).
_STATEMENT_IDENTITY_QUERY = """
    SELECT pss.queryid::text AS queryid, pss.dbid, pss.userid,
           (to_jsonb(pss)->>'toplevel')::boolean AS toplevel,
           (to_jsonb(pss) ? 'toplevel') AS toplevel_column_supported,
           pss.calls,
           coalesce((to_jsonb(pss)->>'total_exec_time')::double precision,
                    (to_jsonb(pss)->>'total_time')::double precision)
               AS total_exec_time_ms,
           coalesce((to_jsonb(pss)->>'mean_exec_time')::double precision,
                    (to_jsonb(pss)->>'mean_time')::double precision)
               AS mean_exec_time_ms,
           (to_jsonb(pss) ? 'total_exec_time') AS exec_time_columns_split_supported,
           pss.rows,
           pss.shared_blks_hit, pss.shared_blks_read,
           pss.temp_blks_read, pss.temp_blks_written,
           (to_jsonb(pss)->>'wal_bytes')::numeric AS wal_bytes,
           (to_jsonb(pss)->>'jit_functions')::bigint AS jit_functions,
           (to_jsonb(pss)->>'jit_generation_time')::double precision AS jit_generation_time_ms,
           (to_jsonb(pss)->>'jit_inlining_time')::double precision AS jit_inlining_time_ms,
           (to_jsonb(pss)->>'jit_optimization_time')::double precision AS jit_optimization_time_ms,
           (to_jsonb(pss)->>'jit_emission_time')::double precision AS jit_emission_time_ms,
           (to_jsonb(pss) ?& ARRAY['jit_functions', 'jit_generation_time',
               'jit_inlining_time', 'jit_optimization_time', 'jit_emission_time'])
               AS jit_columns_available,
           (to_jsonb(pss)->>'stats_since') AS stats_since,
           (to_jsonb(pss)->>'minmax_stats_since') AS minmax_stats_since,
           clock_timestamp() AS observed_at
    FROM pg_stat_statements pss
    WHERE pss.queryid::text = %s
      AND pss.dbid = %s::oid
      AND pss.userid = %s::oid
      AND (%s = '' OR NOT (to_jsonb(pss) ? 'toplevel')
           OR to_jsonb(pss)->>'toplevel' = %s)
    LIMIT 2
"""


@tool
def get_pg_target_statement_stats(queryid: str = "", dbid: int = 0, userid: int = 0,
                                  toplevel: str = "") -> dict:
    """
    승인된 statement 1건(정확 복합 identity)의 pg_stat_statements 통계를 조회합니다.

    기존 get_pg_stat_statements 는 정렬 기준 상위 20건만 돌려주므로, 사건에서 이미 식별된
    statement 가 상위 20에 없으면 통계를 전혀 볼 수 없습니다(누락과 '문제 없음'이 구분되지
    않습니다). 이 도구는 (dbid, userid, queryid[, toplevel]) 를 모두 지정한 1건만 읽고
    워크로드 전체로 넓히지 않습니다. SQL 원문은 선택하지 않습니다.

    확정하지 않는 것:
    - 누적 카운터 스냅샷입니다. 시간 구간 비율이 아니며 1회 호출로는 증감을 알 수 없습니다
      (필요하면 별도 승인으로 독립 표본 2회를 받아 호출자 쪽에서 비교).
    - 0건은 리셋/dealloc 축출/재시작/미실행을 구분하지 못합니다.
    - 2건이 보이면 identity 가 모호한 것이므로 수집을 중단합니다.
    - pg_stat_statements 1.7 에서는 total_time/mean_time 으로 폴백하며 계획/실행 분리가 없고,
      toplevel 열이 없는 서버에서는 toplevel 조건을 적용하지 못한 사실을 그대로 보고합니다
      (조건을 그대로 걸어 행을 없애지 않습니다).

    Args:
        queryid: pg_stat_statements.queryid (부호 있는 정수 문자열, 64bit 정밀도 보호).
        dbid: 대상 DB OID (필수, 1 이상). 현재 접속 DB 와 다르면 수집하지 않습니다.
        userid: 대상 role OID (필수, 1 이상).
        toplevel: ""(미지정) / "true" / "false". PG14+ 에서만 의미가 있습니다.

    Returns:
        statement 증거 JSON (선택 투영 통계, stats_since/리셋 메타데이터, 수집 상태)
    """
    tool_name = "postgresql.get_pg_target_statement_stats"
    arguments = {"queryid": queryid, "dbid": dbid, "userid": userid, "toplevel": toplevel}
    result = _base_result(tool_name, arguments)
    result["remaining_limitations"] = [
        "Cumulative counters since stats_since/reset; this single call is not a rate or a trend",
        "Absent row cannot distinguish reset, dealloc eviction, restart or never executed",
        "No SQL text, plan, parameter value or per-execution history is collected here",
        "total_exec_time is server-side execution only, excluding client and network wait",
        "JIT timings are compilation cost, not net benefit, and are not added to total_exec_time",
    ]

    try:
        queryid = _ddt._require_text("queryid", queryid, 21)
        dbid = _ddt._require_int("dbid", dbid, 0, 4294967295)
        userid = _ddt._require_int("userid", userid, 0, 4294967295)
        toplevel = _ddt._require_text("toplevel", toplevel, 5)
    except _ddt._InvalidInput as exc:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = exc.field
        result["error"] = "{}: {}".format(exc.field, exc.reason)
        return result

    queryid = queryid.strip()
    if not _QUERYID_RE.match(queryid or ""):
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "queryid"
        result["error"] = "queryid: 부호 있는 정수 문자열만 허용한다"
        return result
    if dbid == 0 or userid == 0:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "dbid" if dbid == 0 else "userid"
        result["error"] = ("정확한 복합 identity 만 조회한다: dbid 와 userid 를 모두 지정해야 "
                           "한다(0 은 '전체'가 아니라 거부다)")
        return result
    if toplevel not in ("", "true", "false"):
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "toplevel"
        result["error"] = "toplevel 허용값: 빈 문자열, true, false"
        return result

    arguments = {"queryid": queryid, "dbid": dbid, "userid": userid, "toplevel": toplevel}
    result["arguments"] = dict(arguments)
    grant = _grant(result, tool_name, arguments)
    if grant is None:
        return result

    budget = _Budget(_STATEMENT_TOTAL_MS, _STATEMENT_PER_STATEMENT_MS)
    result["limits"] = {
        "max_identity_rows_read": 2,
        "ambiguity_detection": "2건까지 읽어 모호성을 탐지하고, 2건이면 수집을 중단한다",
        "sql_handling": "query text is not selected at all; no masking is relied upon",
        "budget": budget.report(),
    }
    conn = _connect(result)
    if conn is None:
        return result
    try:
        if not _target_still_bound(result, grant):
            return result
        with conn.cursor(cursor_factory=_ddt.psycopg2.extras.RealDictCursor) as cur:
            context, status = _budgeted_rows(cur, budget, "statement_context",
                                             _STATEMENT_CONTEXT_QUERY)
            result["source_status"]["statement_context"] = status
            if status != "OK" or not context:
                result["collection_status"] = ("BLOCKED" if status.startswith("BLOCKED")
                                               else "PARTIAL")
                return result
            result["context"] = dict(context[0])
            if result["context"].get("current_dbid") != dbid:
                return _blocked(result, "QUERY_DATABASE_NOT_CONFIRMED",
                                "요청 dbid 가 현재 접속 DB 의 OID 와 다르다. 해당 DB 에 결속된 "
                                "연결에서만 이 statement 를 읽는다")

            extension, ext_status = _budgeted_rows(cur, budget, "pg_stat_statements_extension",
                                                   _STATEMENT_EXTENSION_QUERY)
            result["source_status"]["pg_stat_statements_extension"] = ext_status
            if ext_status != "OK":
                result["collection_status"] = ("BLOCKED" if ext_status.startswith("BLOCKED")
                                               else "PARTIAL")
                return result
            if not extension:
                result["collection_status"] = "NOT_AVAILABLE"
                result["error_code"] = "EXTENSION_NOT_INSTALLED"
                result["error"] = ("pg_stat_statements 가 설치되지 않았다. 설치/활성화는 이 "
                                   "도구의 권한이 아니다(별도 변경 승인)")
                return result
            result["extension"] = dict(extension[0])

            reset_metadata = None
            if result["extension"].get("info_view_available") is True:
                reset_rows, reset_status = _budgeted_rows(cur, budget, "pg_stat_statements_info",
                                                          _STATEMENT_RESET_QUERY)
                reset_metadata = reset_rows[0] if reset_rows else None
            else:
                reset_status = "UNSUPPORTED_OR_NOT_VISIBLE"
            result["source_status"]["pg_stat_statements_info"] = reset_status
            result["reset_metadata"] = {
                "status": reset_status,
                "row": reset_metadata,
                "interpretation": ("dealloc 은 항목이 축출된 횟수이며 특정 queryid 의 축출을 "
                                   "증명하지 않는다. stats_reset 이후 누적만 보인다."),
            }

            rows, stat_status = _budgeted_rows(cur, budget, "pg_stat_statements_target",
                                               _STATEMENT_IDENTITY_QUERY,
                                               (queryid, dbid, userid, toplevel, toplevel))
            result["source_status"]["pg_stat_statements_target"] = stat_status
            if rows is None:
                result["collection_status"] = ("BLOCKED" if stat_status.startswith("BLOCKED")
                                               else "PARTIAL")
                return result
            if len(rows) > 1:
                return _blocked(result, "AMBIGUOUS_STATEMENT_IDENTITY",
                                "같은 (dbid,userid,queryid) 에 2건이 보인다. toplevel 을 지정해 "
                                "정확 identity 를 좁혀야 한다")
            if not rows:
                result["collection_status"] = "NO_DATA"
                result["statement"] = None
                result["error_code"] = "TARGET_IDENTITY_NOT_PRESENT"
                result["error"] = ("해당 identity 가 현재 pg_stat_statements 에 없다. 리셋/축출/"
                                   "재시작/미실행을 구분할 수 없으므로 '정상'이 아니다")
                return result
            statement = dict(rows[0])
            result["statement"] = statement
            result["statement_identity"] = {k: statement.get(k)
                                            for k in ("dbid", "userid", "queryid", "toplevel")}
            supported = statement.get("toplevel_column_supported") is True
            result["toplevel_filter_requested"] = bool(toplevel)
            result["toplevel_filter_applied"] = bool(toplevel) and supported
            if statement.get("toplevel") is None:
                result["toplevel_semantics"] = ("NULL 은 미지원(PG13 이하 / pg_stat_statements "
                                                "1.9 미만) 또는 미관측이며 false 가 아니다")
            if bool(toplevel) and not supported:
                # 키가 없는 서버에서 toplevel 조건을 그대로 걸면 (false OR NULL) = NULL 이 되어
                # 실제 존재하는 행이 사라진다(거짓 NO_DATA). 그렇다고 조건을 조용히 무시한 채
                # 성공으로 돌려주면 호출자는 좁혀지지 않은 identity 를 좁혀진 것으로 오해한다.
                # 따라서 거짓 NO_DATA 도 만들지 않고, 미지원 필터를 명시적으로 거부한다.
                result["statement"] = None
                result["statement_identity"] = None
                result["target_row_exists_without_toplevel_filter"] = True
                return _blocked(result, "TOPLEVEL_FILTER_UNSUPPORTED",
                                "이 서버의 pg_stat_statements 에는 toplevel 열이 없어 요청한 "
                                "toplevel 조건을 적용할 수 없다. 조건을 무시한 결과를 성공으로 "
                                "반환하지 않는다. toplevel=\"\" 로 다시 호출하면 해당 "
                                "identity 1건을 읽을 수 있다(단, top-level/nested 구분 없음)")
            if statement.get("exec_time_columns_split_supported") is not True:
                result["exec_time_source"] = ("pg_stat_statements 1.7 의 total_time/mean_time 에서 "
                                              "읽었다. 계획/실행 분리는 이 버전에 없다")
    finally:
        result["limits"]["budget"] = budget.report()
        conn.close()

    status = _rollup([result["source_status"].get(k) for k in
                      ("statement_context", "pg_stat_statements_extension",
                       "pg_stat_statements_target")])
    if status == "OK" and result["source_status"].get("pg_stat_statements_info") != "OK":
        status = "PARTIAL"
    result["collection_status"] = status
    result["observation_window"] = None
    result["interpretation"] = (
        "Top-N 정렬에서 빠진 '이미 식별된' statement 1건만 읽은 결과다. 누적값이므로 이 호출 "
        "하나로 악화/개선을 말할 수 없고, 창(window)은 stats_since 이후 누적일 뿐 사건 구간이 "
        "아니다. 계획/파라미터/원문은 여기서 수집하지 않는다.")
    return result


# ---------------------------------------------------------------------------
# 3) 선택 객체의 카탈로그 메타데이터 (확장통계 / FK 지원 인덱스 / 인덱스 동등성)
# ---------------------------------------------------------------------------

_RELATION_TARGET_QUERY = """
    SELECT c.oid AS relation_oid, c.relkind, c.relam, n.nspname AS schemaname, c.relname,
           (SELECT oid FROM pg_database WHERE datname = current_database()) AS dbid,
           current_setting('server_version_num')::int AS server_version_num,
           clock_timestamp() AS observed_at
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = %s::oid
      AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    LIMIT 1
"""

_EXTENDED_STATS_DEFINITION_QUERY = """
    SELECT e.oid AS stxoid, e.stxrelid, e.stxnamespace, e.stxkeys::text AS stxkeys,
           e.stxkind::text AS stxkind,
           (to_jsonb(e) ? 'stxexprs') AS expression_statistics_supported,
           clock_timestamp() AS observed_at
    FROM pg_statistic_ext e
    WHERE e.stxrelid = %s::oid
    ORDER BY e.oid
    LIMIT %s
"""

_EXTENDED_STATS_POPULATION_QUERY = """
    SELECT d.stxoid,
           (to_jsonb(d) ? 'stxdinherit') AS inherit_column_supported,
           (d.stxdndistinct IS NOT NULL) AS ndistinct_populated,
           (d.stxddependencies IS NOT NULL) AS dependencies_populated,
           ((to_jsonb(d)->>'stxdmcv') IS NOT NULL) AS mcv_populated,
           clock_timestamp() AS observed_at
    FROM pg_statistic_ext_data d
    JOIN pg_statistic_ext e ON e.oid = d.stxoid
    WHERE e.stxrelid = %s::oid
    ORDER BY d.stxoid
    LIMIT %s
"""

_FK_CONSTRAINT_QUERY = """
    SELECT c.oid AS constraint_oid, c.conrelid, c.confrelid, c.conindid,
           c.conkey::text AS conkey, c.confkey::text AS confkey,
           c.convalidated, c.condeferrable, c.condeferred,
           c.confupdtype, c.confdeltype, c.confmatchtype,
           clock_timestamp() AS observed_at
    FROM pg_constraint c
    WHERE c.contype = 'f' AND c.conrelid = %s::oid
      AND (%s = 0 OR c.oid = %s::oid)
    ORDER BY c.oid
    LIMIT %s
"""

_CHILD_INDEX_QUERY = """
    SELECT i.indexrelid, i.indrelid, i.indkey::text AS indkey,
           i.indnatts, i.indnkeyatts, i.indisunique, i.indisvalid, i.indisready,
           i.indclass::text AS opclass, i.indcollation::text AS collation,
           i.indoption::text AS indoption,
           (i.indexprs IS NOT NULL) AS has_expressions,
           (i.indpred IS NOT NULL) AS has_predicate,
           c.relam, clock_timestamp() AS observed_at
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indrelid = %s::oid
    ORDER BY i.indexrelid
    LIMIT %s
"""

# 식/조건 원문은 반환하지 않고 md5 지문만 비교한다 (리터럴 유출 방지).
_INDEX_DEFINITION_QUERY = """
    SELECT i.indexrelid, i.indrelid, i.indnatts, i.indnkeyatts,
           i.indkey::text AS indkey, i.indclass::text AS opclass,
           i.indcollation::text AS collation, i.indoption::text AS indoption,
           i.indisunique, i.indisprimary, i.indisexclusion, i.indisvalid, i.indisready,
           i.indisclustered,
           (to_jsonb(i)->>'indnullsnotdistinct')::boolean AS nulls_not_distinct,
           (i.indexprs IS NOT NULL) AS has_expressions,
           (i.indpred IS NOT NULL) AS has_predicate,
           md5(coalesce(pg_get_expr(i.indexprs, i.indrelid), '')) AS expression_digest,
           md5(coalesce(pg_get_expr(i.indpred, i.indrelid), '')) AS predicate_digest,
           c.relam, (c.reloptions IS NOT NULL) AS has_reloptions,
           clock_timestamp() AS observed_at
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indexrelid = ANY(%s::oid[])
    ORDER BY i.indexrelid
    LIMIT 3
"""

_INDEX_RELOPTION_QUERY = """
    SELECT c.oid AS indexrelid, o.option_name, o.option_value
    FROM pg_class c CROSS JOIN LATERAL pg_options_to_table(c.reloptions) o
    WHERE c.oid = ANY(%s::oid[]) AND o.option_name = ANY(%s::text[])
    ORDER BY c.oid, o.option_name
    LIMIT 8
"""

_INDEX_RELOPTIONS = ("fillfactor", "deduplicate_items")


def _int_vector(text):
    """int2vector/oidvector 텍스트("1 3 5")를 정수 목록으로. 해석 불가면 None."""
    if not isinstance(text, str):
        return None
    try:
        return [int(part) for part in text.split()]
    except ValueError:
        return None


def _attnum_list(conkey_text):
    """pg_constraint.conkey 텍스트("{1,3}")를 정수 목록으로. 해석 불가면 None."""
    if not isinstance(conkey_text, str):
        return None
    inner = conkey_text.strip().lstrip("{").rstrip("}")
    if not inner:
        return []
    try:
        return [int(part) for part in inner.split(",")]
    except ValueError:
        return None


def _fk_support_analysis(constraints, indexes):
    """
    FK 자식열 순서와 인덱스 선행키 순서를 비교한다 (인과가 아니라 구조 비교).

    partial/expression 인덱스, 해석 불가 벡터, 무효 인덱스는 '불일치'로 단정하지 않고
    ambiguous 로 남긴다.
    """
    analysis = []
    for constraint in constraints or []:
        conkey = _attnum_list(constraint.get("conkey"))
        entry = {"constraint_oid": constraint.get("constraint_oid"),
                 "conkey_attnums": conkey, "supporting_index_candidates": [],
                 "ambiguous_candidates": [], "leading_prefix_index_found": None}
        if conkey is None:
            entry["ambiguity_reason"] = "conkey 를 해석할 수 없어 비교하지 않았다"
            analysis.append(entry)
            continue
        found = False
        for index in indexes or []:
            keys = _int_vector(index.get("indkey"))
            nkeyatts = index.get("indnkeyatts")
            item = {"indexrelid": index.get("indexrelid"),
                    "indisvalid": index.get("indisvalid"),
                    "indisready": index.get("indisready"),
                    "indnkeyatts": nkeyatts}
            if keys is None or not isinstance(nkeyatts, int):
                item["reason"] = "indkey/indnkeyatts 를 해석할 수 없다"
                entry["ambiguous_candidates"].append(item)
                continue
            if index.get("has_expressions") or index.get("has_predicate") or 0 in keys:
                item["reason"] = ("expression/partial 인덱스(또는 표현식 키)는 카탈로그 비교만으로 "
                                  "FK 지원 여부를 증명할 수 없다")
                entry["ambiguous_candidates"].append(item)
                continue
            prefix = keys[:len(conkey)]
            item["leading_prefix"] = prefix
            item["prefix_matches_conkey_order"] = (prefix == conkey and nkeyatts >= len(conkey))
            if item["prefix_matches_conkey_order"]:
                if index.get("indisvalid") is True and index.get("indisready") is True:
                    found = True
                else:
                    item["reason"] = "선행키는 맞지만 indisvalid/indisready 가 참이 아니다"
            entry["supporting_index_candidates"].append(item)
        entry["leading_prefix_index_found"] = found
        analysis.append(entry)
    return analysis


_EQUIVALENCE_FIELDS = ("indrelid", "relam", "indnatts", "indnkeyatts", "indkey", "opclass",
                       "collation", "indoption", "indisunique", "nulls_not_distinct",
                       "expression_digest", "predicate_digest")


def _index_equivalence_analysis(left, right, reloptions):
    """두 인덱스의 카탈로그 정의를 필드별로 비교한다. 동등성은 '후보'까지만 말한다."""
    comparison = {}
    for field in _EQUIVALENCE_FIELDS:
        a, b = left.get(field), right.get(field)
        comparison[field] = {"a": a, "b": b, "equal": (a == b),
                             "comparable": not (a is None and b is None)}
    include_a = include_b = None
    keys_a, keys_b = _int_vector(left.get("indkey")), _int_vector(right.get("indkey"))
    if keys_a is not None and isinstance(left.get("indnkeyatts"), int):
        include_a = keys_a[left["indnkeyatts"]:]
    if keys_b is not None and isinstance(right.get("indnkeyatts"), int):
        include_b = keys_b[right["indnkeyatts"]:]
    comparison["include_keys"] = {"a": include_a, "b": include_b,
                                  "equal": include_a == include_b,
                                  "comparable": include_a is not None and include_b is not None}
    options = {}
    for row in reloptions or []:
        options.setdefault(row.get("indexrelid"), {})[row.get("option_name")] = row.get("option_value")
    options_a = options.get(left.get("indexrelid"), {})
    options_b = options.get(right.get("indexrelid"), {})
    comparison["reloptions"] = {"a": options_a, "b": options_b,
                                "equal": options_a == options_b,
                                "comparable": reloptions is not None}
    ambiguous = []
    for side, row in (("a", left), ("b", right)):
        if row.get("has_expressions"):
            ambiguous.append("{}: expression index (원문 대신 지문만 비교)".format(side))
        if row.get("has_predicate"):
            ambiguous.append("{}: partial index (조건 원문 대신 지문만 비교)".format(side))
        if row.get("indisvalid") is not True or row.get("indisready") is not True:
            ambiguous.append("{}: indisvalid/indisready 가 참이 아니다".format(side))
        if _int_vector(row.get("indkey")) is None:
            ambiguous.append("{}: indkey 를 해석할 수 없다".format(side))
    if reloptions is None:
        ambiguous.append("reloptions 를 읽지 못했다(fillfactor/deduplicate_items 미비교)")
    differing = sorted(key for key, value in comparison.items() if not value["equal"])
    if differing:
        verdict = "NOT_EQUIVALENT"
    elif ambiguous:
        verdict = "INCONCLUSIVE"
    else:
        verdict = "EQUIVALENT_CANDIDATE"
    return {
        "field_comparison": comparison,
        "differing_fields": differing,
        "ambiguity": ambiguous,
        "verdict": verdict,
        "verdict_semantics": ("EQUIVALENT_CANDIDATE 는 카탈로그 정의가 같다는 뜻일 뿐이며 DROP "
                              "안전성·사용 이력·제약 의존·동시 DDL 을 증명하지 않는다. 사용량과 "
                              "의존성은 별도 경로이며 변경은 별도 승인이다."),
    }


@tool
def get_pg_target_object_metadata(aspect: str = "", target_relation_oid: int = 0,
                                  target_constraint_oid: int = 0, index_oid_a: int = 0,
                                  index_oid_b: int = 0) -> dict:
    """
    승인된 객체 1건(또는 인덱스 2건)의 카탈로그 메타데이터만 조회합니다 (사용자 행 스캔 없음).

    기존 get_pg_relation_catalog_evidence 는 관계/인덱스/시퀀스의 vacuum·identity 사실을
    주지만, (1) 확장통계(pg_statistic_ext) 정의/채움 여부, (2) FK 자식열 순서와 지원 인덱스
    선행키 호환, (3) 두 인덱스의 정의 동등성은 어느 기존 경로에도 없습니다. 이 세 질문은
    "통계 부족인가", "FK 지원 인덱스가 없는가", "중복 인덱스인가" 같은 사건에서 권고 대상
    객체를 정확히 지목하는 데 필요합니다.

    확정하지 않는 것:
    - 카탈로그/통계 메타데이터만 읽습니다. MCV 값이나 확장통계 내용, 식/조건 원문은 반환하지
      않고(지문 비교), 사용자 행이나 물리 페이지를 스캔하지 않습니다.
    - FK/인덱스 비교는 구조 비교이며 느린 원인·DROP 안전성·업무 의도를 증명하지 않습니다.
    - ANALYZE/CREATE STATISTICS/DROP INDEX 등 어떤 변경도 승인하지 않습니다.

    Args:
        aspect: "extended_statistics" | "fk_support" | "index_equivalence".
        target_relation_oid: extended_statistics/fk_support 에서 필수인 테이블 OID.
        target_constraint_oid: fk_support 에서 특정 FK 1건만 볼 때 지정(0 이면 해당 테이블의
            FK 전체, 최대 50건).
        index_oid_a, index_oid_b: index_equivalence 에서 필수인 서로 다른 인덱스 OID 2개.
            같은 테이블(indrelid)이 아니면 수집하지 않습니다.

    Returns:
        카탈로그 증거 JSON (aspect 별 소스, 비교 결과, 상한·예산, 수집 상태)
    """
    tool_name = "postgresql.get_pg_target_object_metadata"
    arguments = {"aspect": aspect, "target_relation_oid": target_relation_oid,
                 "target_constraint_oid": target_constraint_oid,
                 "index_oid_a": index_oid_a, "index_oid_b": index_oid_b}
    result = _base_result(tool_name, arguments)
    result["remaining_limitations"] = [
        "Catalog and statistics metadata only; no user rows, no MCV values, no physical scan",
        "Extended statistics presence is not freshness; PostgreSQL keeps no per-object analyze time",
        "FK and index comparison is structural, never causality, DROP safety or business intent",
        "Concurrent DDL may change the catalog between statements of this call",
        "Expression and predicate text is never returned; only md5 digests are compared",
    ]

    try:
        aspect = _ddt._require_text("aspect", aspect, 32)
        target_relation_oid = _ddt._require_int("target_relation_oid", target_relation_oid,
                                                0, 4294967295)
        target_constraint_oid = _ddt._require_int("target_constraint_oid", target_constraint_oid,
                                                  0, 4294967295)
        index_oid_a = _ddt._require_int("index_oid_a", index_oid_a, 0, 4294967295)
        index_oid_b = _ddt._require_int("index_oid_b", index_oid_b, 0, 4294967295)
    except _ddt._InvalidInput as exc:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = exc.field
        result["error"] = "{}: {}".format(exc.field, exc.reason)
        return result

    aspect = aspect.strip()
    if aspect not in _ASPECTS:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "aspect"
        result["error"] = "aspect 허용값: {}".format(", ".join(_ASPECTS))
        return result
    if aspect in ("extended_statistics", "fk_support") and target_relation_oid == 0:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "target_relation_oid"
        result["error"] = "{} 는 target_relation_oid(1 이상)가 필요하다".format(aspect)
        return result
    if aspect != "fk_support" and target_constraint_oid != 0:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "target_constraint_oid"
        result["error"] = "target_constraint_oid 는 fk_support 에서만 쓴다"
        return result
    if aspect == "index_equivalence":
        if index_oid_a == 0 or index_oid_b == 0:
            result["collection_status"] = "INVALID_INPUT"
            result["invalid_field"] = "index_oid_a" if index_oid_a == 0 else "index_oid_b"
            result["error"] = "index_equivalence 는 서로 다른 인덱스 OID 2개가 필요하다"
            return result
        if index_oid_a == index_oid_b:
            result["collection_status"] = "INVALID_INPUT"
            result["invalid_field"] = "index_oid_b"
            result["error"] = "같은 인덱스 OID 2개는 비교 대상이 아니다"
            return result
        if target_relation_oid:
            result["collection_status"] = "INVALID_INPUT"
            result["invalid_field"] = "target_relation_oid"
            result["error"] = ("index_equivalence 는 인덱스 OID 로 테이블을 판정한다 "
                              "(target_relation_oid 를 함께 주지 않는다)")
            return result
    elif index_oid_a or index_oid_b:
        result["collection_status"] = "INVALID_INPUT"
        result["invalid_field"] = "index_oid_a" if index_oid_a else "index_oid_b"
        result["error"] = "index_oid_a/b 는 index_equivalence 에서만 쓴다"
        return result

    arguments = {"aspect": aspect, "target_relation_oid": target_relation_oid,
                 "target_constraint_oid": target_constraint_oid,
                 "index_oid_a": index_oid_a, "index_oid_b": index_oid_b}
    result["arguments"] = dict(arguments)
    grant = _grant(result, tool_name, arguments)
    if grant is None:
        return result

    budget = _Budget(_METADATA_TOTAL_MS, _METADATA_PER_STATEMENT_MS)
    result["limits"] = {
        "max_rows_per_source": _MAX_CATALOG_ROWS,
        "lock_timeout_ms": _METADATA_LOCK_MS,
        "user_row_scans": 0,
        "sql_handling": "no SQL text, no expression/predicate text; md5 digests only",
        "budget": budget.report(),
    }
    result["aspect"] = aspect
    sources = {}
    conn = _connect(result)
    if conn is None:
        return result
    try:
        if not _target_still_bound(result, grant):
            return result
        with conn.cursor(cursor_factory=_ddt.psycopg2.extras.RealDictCursor) as cur:
            lock_status = _set_lock_timeout(cur, _METADATA_LOCK_MS)
            result["source_status"]["lock_timeout"] = lock_status
            if lock_status != "OK":
                return _blocked(result, "LOCK_BUDGET_NOT_SET",
                                "lock_timeout 을 걸 수 없으면 카탈로그 조회를 시작하지 않는다")

            if aspect in ("extended_statistics", "fk_support"):
                target, status = _budgeted_rows(cur, budget, "relation_target",
                                                _RELATION_TARGET_QUERY, (target_relation_oid,))
                result["source_status"]["relation_target"] = status
                if status != "OK":
                    result["collection_status"] = ("BLOCKED" if status.startswith("BLOCKED")
                                                   else "PARTIAL")
                    return result
                if not target or target[0].get("relation_oid") != target_relation_oid:
                    result["collection_status"] = "NOT_FOUND_OR_NOT_VISIBLE"
                    result["target"] = None
                    return result
                result["target"] = dict(target[0])
                if result["target"].get("relkind") not in ("r", "p", "m"):
                    result["collection_status"] = "UNSUPPORTED_RELATION_KIND"
                    return result

            if aspect == "extended_statistics":
                sources["extended_statistics_definitions"] = _budgeted_rows(
                    cur, budget, "extended_statistics_definitions",
                    _EXTENDED_STATS_DEFINITION_QUERY,
                    (target_relation_oid, _MAX_CATALOG_ROWS + 1))
                sources["extended_statistics_population"] = _budgeted_rows(
                    cur, budget, "extended_statistics_population",
                    _EXTENDED_STATS_POPULATION_QUERY,
                    (target_relation_oid, _MAX_CATALOG_ROWS + 1))
                result["interpretation"] = (
                    "확장통계 '정의'와 '채움 여부'만 본다. 값(MCV/ndistinct 내용)은 반환하지 않고, "
                    "객체별 마지막 ANALYZE 시각은 PostgreSQL 이 보관하지 않으므로 신선도를 "
                    "증명할 수 없다. 정의가 없다는 것이 '통계가 원인'이라는 증거는 아니다.")
            elif aspect == "fk_support":
                constraints, con_status = _budgeted_rows(
                    cur, budget, "fk_constraints", _FK_CONSTRAINT_QUERY,
                    (target_relation_oid, target_constraint_oid, target_constraint_oid,
                     _MAX_CATALOG_ROWS + 1))
                sources["fk_constraints"] = (constraints, con_status)
                indexes, idx_status = _budgeted_rows(
                    cur, budget, "child_indexes", _CHILD_INDEX_QUERY,
                    (target_relation_oid, _MAX_CATALOG_ROWS + 1))
                sources["child_indexes"] = (indexes, idx_status)
                if con_status == "OK" and idx_status == "OK":
                    result["fk_support_analysis"] = _fk_support_analysis(
                        (constraints or [])[:_MAX_CATALOG_ROWS],
                        (indexes or [])[:_MAX_CATALOG_ROWS])
                else:
                    result["fk_support_analysis"] = None
                result["interpretation"] = (
                    "FK 자식열 순서와 인덱스 선행키의 구조 호환만 본다. expression/partial 인덱스나 "
                    "해석 불가 벡터는 불일치로 단정하지 않고 ambiguous 로 남긴다. 지원 인덱스가 "
                    "없다는 사실이 현재 느림의 원인임을 증명하지 않는다(부모측/쓰기 경로는 별도).")
            else:
                oids = [index_oid_a, index_oid_b]
                definitions, def_status = _budgeted_rows(
                    cur, budget, "index_definitions", _INDEX_DEFINITION_QUERY, (oids,))
                result["source_status"]["index_definitions"] = def_status
                if def_status != "OK":
                    result["collection_status"] = ("BLOCKED" if def_status.startswith("BLOCKED")
                                                   else "PARTIAL")
                    result["sources"] = {"index_definitions": {"status": def_status,
                                                               "rows": None}}
                    return result
                rows = {row.get("indexrelid"): dict(row) for row in (definitions or [])}
                if len(rows) != 2 or index_oid_a not in rows or index_oid_b not in rows:
                    result["collection_status"] = "NOT_FOUND_OR_NOT_VISIBLE"
                    result["error_code"] = "INDEX_TARGETS_NOT_BOTH_VISIBLE"
                    result["sources"] = {"index_definitions": {"status": def_status,
                                                               "rows": definitions}}
                    return result
                left, right = rows[index_oid_a], rows[index_oid_b]
                if left.get("indrelid") != right.get("indrelid"):
                    result["sources"] = {"index_definitions": {"status": def_status,
                                                               "rows": [left, right]}}
                    return _blocked(result, "INDEX_TARGETS_NOT_SAME_RELATION",
                                    "같은 테이블의 인덱스 2개만 비교한다")
                reloptions, opt_status = _budgeted_rows(
                    cur, budget, "index_reloptions", _INDEX_RELOPTION_QUERY,
                    (oids, list(_INDEX_RELOPTIONS)))
                sources["index_definitions"] = ([left, right], def_status)
                sources["index_reloptions"] = (reloptions, opt_status)
                result["target"] = {"relation_oid": left.get("indrelid"),
                                    "index_oid_a": index_oid_a, "index_oid_b": index_oid_b}
                result["index_equivalence_analysis"] = _index_equivalence_analysis(
                    left, right, reloptions if opt_status == "OK" else None)
                result["interpretation"] = (
                    "두 인덱스의 카탈로그 정의만 필드별로 비교한다. 식/조건 원문은 반환하지 않고 "
                    "md5 지문으로만 비교하므로 지문이 같다는 것은 '같은 정의'라는 정황이다. 사용 "
                    "이력·의존 제약·동시 DDL 을 보지 않으므로 DROP 안전성을 말하지 않는다.")
    finally:
        result["limits"]["budget"] = budget.report()
        conn.close()

    projected = {}
    truncated_any = False
    read_statuses = []
    for name, (rows, status) in sources.items():
        truncated = rows is not None and len(rows) > _MAX_CATALOG_ROWS
        truncated_any = truncated_any or truncated
        # 절단은 읽기 실패가 아니다. rollup 은 원래 읽기 상태로 하고 절단은 따로 올린다
        # (절단을 PARTIAL 로 섞으면 권한 실패와 구분되지 않는다).
        read_statuses.append(status)
        projected[name] = {"status": "TRUNCATED" if truncated else status,
                           "read_status": status,
                           "rows": None if rows is None else rows[:_MAX_CATALOG_ROWS],
                           "truncated": truncated, "limit": _MAX_CATALOG_ROWS}
    result["sources"] = projected
    status = _rollup([result["source_status"].get("relation_target")] + read_statuses)
    if status == "OK" and truncated_any:
        status = "TRUNCATED"
    result["collection_status"] = status
    return result
