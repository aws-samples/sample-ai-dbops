"""
MySQL Diagnostic Tools (읽기 전용)

Aurora MySQL 및 RDS MySQL 모두 지원합니다.
모든 연결은 readonly 사용자를 사용하며, read-only 쿼리만 실행합니다.

지원 대상:
- Aurora MySQL (클러스터 — describe_db_clusters, Engine: aurora-mysql)
- RDS MySQL (단일 인스턴스 — describe_db_instances, Engine: mysql)
- EC2 자체 설치형 MySQL (manual_targets.yaml로 수동 등록)

보안:
- information_schema / performance_schema / sys 뷰만 조회
- SELECT 전용, DML/DDL 불가
- 쿼리 타임아웃 30초 제한
"""

import json
import os
import time
from typing import Literal

import boto3
import pymysql
import yaml
from strands import tool

from security.sql_validator import validate_identifier, check_injection_patterns
try:  # 런타임: ai-agent 가 sys.path 루트 (tools 패키지)
    from tools.mysql_innodb_status_parser import parse_engine_details
except ImportError:  # 오프라인 테스트: tools/ 가 직접 sys.path 에 있음
    from mysql_innodb_status_parser import parse_engine_details
from security.action_guard import GuardError, bind_target, require_approval, resolve_credential, verify_connected_host

# 패키지(tools.*) 임포트와 tools 디렉터리를 sys.path 에 둔 단독 실행 양쪽을 지원한다.
try:
    from tools import mysql_purge_session_evidence as purge_evidence
except ImportError:
    import mysql_purge_session_evidence as purge_evidence


# ─────────────────────────────────────────────────────────────────────────────
# SQL 조립 헬퍼 — 값 바인딩(%s)으로 넣을 수 없는 자리만 여기서 채운다
# ─────────────────────────────────────────────────────────────────────────────
def _fill_sql_template(template: str, **fragments) -> str:
    """고정 SQL 템플릿의 {name} 자리를 내부에서 정한 조각으로 채운다.

    조각은 int(bool 제외) 이거나 코드 안 허용목록/상수에서 고른 str 이어야 한다.
    호출자 입력 값은 드라이버 파라미터(%s)로 바인딩한다. 중괄호 규칙은 f-string 과 같다.
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment {!r} must be an int or an allowlisted str".format(name))
    return template.format(**fragments)


def _mysql_use_schema_sql(schema_name: str) -> str:
    """'USE `<스키마>`'. validate_identifier 를 통과한 이름만 받고 백틱을 이스케이프한다."""
    validate_identifier(schema_name)
    return "USE `" + schema_name.replace("`", "``") + "`"


def _mysql_explain_tree_sql(select_sql: str) -> str:
    """'EXPLAIN FORMAT=TREE <SELECT>' (계획만, 실행 안 함).

    대상은 performance_schema digest 원문('?' → NULL 치환본)이다. SELECT 로 시작하고
    check_injection_patterns 를 통과한 문장만 받는다(호출자도 같은 검사를 먼저 한다).
    연결은 read-only 세션이며 pymysql 기본값으로 다중 문장이 꺼져 있다.
    """
    if not select_sql.upper().startswith("SELECT"):
        raise ValueError("EXPLAIN target must be a SELECT statement")
    if not check_injection_patterns(select_sql).get("safe"):
        raise ValueError("EXPLAIN target failed injection pattern check")
    return "EXPLAIN FORMAT=TREE " + select_sql


def _get_mysql_connection(credential_type: str = "readonly"):
    """
    MySQL DB 연결을 생성합니다. Aurora/RDS/EC2 모두 동일하게 동작합니다.
    """
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # AUDIT A02: 사건 대상 DB에 결속된 credential (targets 매핑, fallback 없음)
    _cred = resolve_credential("mysql", credential_type)
    secret_arn = _cred["secret_arn"]

    sm_client = boto3.client("secretsmanager")
    secret_value = sm_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(secret_value["SecretString"])

    verify_connected_host(_cred, secret.get("host", ""))

    conn = pymysql.connect(
        host=secret["host"],
        port=secret.get("port", 3306),
        user=secret["username"],
        password=secret["password"],
        database=secret.get("dbname", "mysql"),
        connect_timeout=10,
        read_timeout=30,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )

    # [FullScan3x B4-S23] docstring 의 "SELECT 전용 / 쿼리 타임아웃" 보장을 세션 레벨로 실제 적용한다.
    #   read_timeout(소켓)만으로는 서버측 쿼리 실행을 제한하지 못하므로, 세션 트랜잭션을 read-only 로 두고
    #   MAX_EXECUTION_TIME(ms) 를 걸어 장시간/쓰기 쿼리를 서버에서 차단한다. (readonly 계정 가정의 2차 방어)
    # [FullScan3x F5] 세션 가드 SET 이 실패하면 보호 미적용 연결을 '정상'으로 반환하지 않는다(fail-open 금지).
    #   첫 SET 이 실패하면 둘째가 시도되지 않으므로, 어떤 실패든 연결을 닫고 GUARD_SETUP_FAILED 로 진단을 중지한다.
    try:
        with conn.cursor() as _c:
            if credential_type == "readonly":
                _c.execute("SET SESSION TRANSACTION READ ONLY")
            # 서버측 쿼리 실행 상한(기본 30초). SELECT 힌트와 별개로 세션 전역 상한을 둔다.
            _c.execute("SET SESSION MAX_EXECUTION_TIME=30000")
        conn.commit()
    except Exception as _e:
        # 보호 미적용 연결을 반환하지 않는다 — 연결을 닫고 분류 가능한 오류로 진단 중지.
        try:
            conn.close()
        except Exception:
            pass
        raise GuardError(
            "GUARD_SETUP_FAILED",
            f"required read-only session guards could not be applied ({type(_e).__name__}); "
            f"refusing to return an unprotected diagnostic connection"
        ) from _e

    # information_schema.TABLES/STATISTICS 의 행 수·data_free 는 기본 24시간 캐시된 값이다
    # (information_schema_stats_expiry=86400). 조치 직후 재점검이 옛 값을 읽어 "변화 없음"으로 판정하지 않게
    # 이 세션에서는 캐시를 쓰지 않는다. 보호 장치가 아니므로 실패해도 진단은 계속한다.
    try:
        with conn.cursor() as _c:
            _c.execute("SET SESSION information_schema_stats_expiry=0")
    except Exception:
        pass

    return conn


# ─────────────────────────────────────────────────────────────────────────────
# Instance Discovery (Aurora + RDS 통합)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def list_mysql_instances() -> dict:
    """
    현재 리전의 Aurora MySQL 클러스터 + RDS MySQL 인스턴스를 모두 조회합니다.

    Returns:
        dict: Aurora 클러스터 목록 + RDS 인스턴스 목록
    """
    rds = boto3.client("rds", region_name=os.getenv("AWS_REGION"))
    aurora_clusters = []
    rds_instances = []

    # 1. Aurora MySQL 클러스터 (describe_db_clusters)
    # paginator 사용 — 클러스터 100개 초과 환경에서 누락 방지
    try:
        cluster_paginator = rds.get_paginator("describe_db_clusters")
        for page in cluster_paginator.paginate():
          for cluster in page.get("DBClusters", []):
            if "aurora-mysql" in cluster.get("Engine", ""):
                aurora_clusters.append({
                    "type": "aurora_mysql",
                    "identifier": cluster["DBClusterIdentifier"],
                    "status": cluster["Status"],
                    "engine_version": cluster["EngineVersion"],
                    "endpoint": cluster["Endpoint"],
                    "reader_endpoint": cluster.get("ReaderEndpoint", ""),
                    "members": len(cluster.get("DBClusterMembers", [])),
                    "cloudwatch_dimension": "DBClusterIdentifier",
                })
    except Exception as e:
        aurora_clusters.append({"error": f"Aurora 조회 실패: {str(e)}"})

    # 2. RDS MySQL 인스턴스 (describe_db_instances, non-Aurora)
    try:
        paginator = rds.get_paginator("describe_db_instances")
        for page in paginator.paginate():
            for db in page["DBInstances"]:
                engine = db.get("Engine", "")
                # "mysql"이면 RDS MySQL, "aurora-mysql"이면 Aurora (위에서 이미 처리)
                if engine == "mysql":
                    rds_instances.append({
                        "type": "rds_mysql",
                        "identifier": db["DBInstanceIdentifier"],
                        "status": db["DBInstanceStatus"],
                        "engine_version": db["EngineVersion"],
                        "instance_class": db["DBInstanceClass"],
                        "endpoint": db.get("Endpoint", {}).get("Address", ""),
                        "port": db.get("Endpoint", {}).get("Port", 3306),
                        "multi_az": db.get("MultiAZ", False),
                        "storage_type": db.get("StorageType", ""),
                        "cloudwatch_dimension": "DBInstanceIdentifier",
                    })
    except Exception as e:
        rds_instances.append({"error": f"RDS 조회 실패: {str(e)}"})

    return {
        "aurora_clusters": aurora_clusters,
        "rds_instances": rds_instances,
        "total": len(aurora_clusters) + len(rds_instances),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Diagnostic Tools (Aurora/RDS/EC2 공통 — pymysql 기반)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_largest_tables(limit: int = 20) -> dict:
    """데이터 + 인덱스 크기 기준 상위 테이블을 조회합니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    TABLE_SCHEMA AS schema_name,
                    TABLE_NAME AS table_name,
                    TABLE_ROWS AS approx_rows,
                    ROUND(DATA_LENGTH/1024/1024, 2) AS data_mb,
                    ROUND(INDEX_LENGTH/1024/1024, 2) AS index_mb,
                    ROUND((DATA_LENGTH + INDEX_LENGTH)/1024/1024, 2) AS total_mb,
                    ROUND(DATA_FREE/1024/1024, 2) AS free_mb
                FROM information_schema.TABLES
                WHERE TABLE_SCHEMA NOT IN ('mysql','performance_schema','information_schema','sys')
                AND TABLE_TYPE = 'BASE TABLE'
                ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC
                LIMIT %s
            """, (limit,))
            results = cursor.fetchall()
            return {"tables": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_unused_indexes() -> dict:
    """서버 시작 이후 한 번도 사용되지 않은 인덱스를 조회합니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    object_schema AS schema_name,
                    object_name AS table_name,
                    index_name
                FROM sys.schema_unused_indexes
                WHERE object_schema NOT IN ('mysql','performance_schema','information_schema','sys')
                ORDER BY object_schema, object_name
            """)
            results = cursor.fetchall()
            return {"unused_indexes": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_redundant_indexes() -> dict:
    """다른 인덱스에 의해 중복(shadowed)되는 인덱스를 조회합니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    table_schema AS schema_name,
                    table_name,
                    redundant_index_name,
                    redundant_index_columns,
                    dominant_index_name,
                    dominant_index_columns,
                    subpart_exists,
                    sql_drop_index
                FROM sys.schema_redundant_indexes
                WHERE table_schema NOT IN ('mysql','performance_schema','information_schema','sys')
                ORDER BY table_schema, table_name
            """)
            results = cursor.fetchall()
            return {"redundant_indexes": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_index_stats(schema_name: str = None, table_name: str = None) -> dict:
    """인덱스별 카디널리티와 마지막 통계 갱신 시점을 조회합니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            query = """
                SELECT
                    s.TABLE_SCHEMA AS schema_name,
                    s.TABLE_NAME AS table_name,
                    s.INDEX_NAME AS index_name,
                    s.COLUMN_NAME AS column_name,
                    s.SEQ_IN_INDEX AS seq,
                    s.CARDINALITY AS cardinality,
                    s.NULLABLE AS nullable,
                    ist.LAST_UPDATE AS last_stats_update
                FROM information_schema.STATISTICS s
                LEFT JOIN mysql.innodb_index_stats ist
                    ON ist.database_name = s.TABLE_SCHEMA
                    AND ist.table_name = s.TABLE_NAME
                    AND ist.index_name = s.INDEX_NAME
                    AND ist.stat_name = 'n_diff_pfx01'
                WHERE s.TABLE_SCHEMA NOT IN ('mysql','performance_schema','information_schema','sys')
            """
            params = []
            if schema_name:
                validate_identifier(schema_name)
                query += " AND s.TABLE_SCHEMA = %s"
                params.append(schema_name)
            if table_name:
                validate_identifier(table_name)
                query += " AND s.TABLE_NAME = %s"
                params.append(table_name)

            query += " ORDER BY s.TABLE_SCHEMA, s.TABLE_NAME, s.INDEX_NAME, s.SEQ_IN_INDEX LIMIT 200"
            cursor.execute(query, params)
            results = cursor.fetchall()
            return {"index_stats": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_index_table_bloat(min_free_mb: float = 100.0) -> dict:
    """InnoDB free space가 큰 테이블(bloat 의심)을 조회합니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    TABLE_SCHEMA AS schema_name,
                    TABLE_NAME AS table_name,
                    TABLE_ROWS AS approx_rows,
                    ROUND(DATA_LENGTH/1024/1024, 2) AS data_mb,
                    ROUND(INDEX_LENGTH/1024/1024, 2) AS index_mb,
                    ROUND(DATA_FREE/1024/1024, 2) AS free_mb,
                    ROUND(DATA_FREE * 100.0 / NULLIF(DATA_LENGTH + INDEX_LENGTH, 0), 1) AS free_pct
                FROM information_schema.TABLES
                WHERE TABLE_SCHEMA NOT IN ('mysql','performance_schema','information_schema','sys')
                AND TABLE_TYPE = 'BASE TABLE'
                AND DATA_FREE > %s * 1024 * 1024
                ORDER BY DATA_FREE DESC
                LIMIT 20
            """, (min_free_mb,))
            results = cursor.fetchall()
            return {"bloat_tables": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_top_queries(
    sort_by: Literal["total_latency", "avg_latency", "exec_count", "rows_examined"] = "total_latency",
    limit: int = 10,
) -> dict:
    """Performance Schema에서 가장 부하가 큰 쿼리 다이제스트를 조회합니다."""
    order_map = {
        "total_latency": "SUM_TIMER_WAIT DESC",
        "avg_latency": "(SUM_TIMER_WAIT / COUNT_STAR) DESC",
        "exec_count": "COUNT_STAR DESC",
        "rows_examined": "SUM_ROWS_EXAMINED DESC",
    }
    order_clause = order_map.get(sort_by, "SUM_TIMER_WAIT DESC")

    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            top_sql = _fill_sql_template("""
                SELECT
                    SCHEMA_NAME AS schema_name,
                    DIGEST_TEXT AS digest_text,
                    COUNT_STAR AS exec_count,
                    ROUND(SUM_TIMER_WAIT/1000000000000, 3) AS total_latency_sec,
                    ROUND(SUM_TIMER_WAIT/COUNT_STAR/1000000000, 2) AS avg_latency_ms,
                    SUM_ROWS_SENT AS rows_sent,
                    SUM_ROWS_EXAMINED AS rows_examined,
                    ROUND(SUM_ROWS_EXAMINED / NULLIF(COUNT_STAR, 0)) AS rows_examined_per_call,
                    SUM_ROWS_SENT AS rows_returned,
                    ROUND(SUM_ROWS_EXAMINED / NULLIF(SUM_ROWS_SENT, 0)) AS examine_to_return_ratio,
                    SUM_NO_INDEX_USED AS no_index_used,
                    FIRST_SEEN,
                    LAST_SEEN
                FROM performance_schema.events_statements_summary_by_digest
                WHERE SCHEMA_NAME NOT IN ('mysql','performance_schema','information_schema','sys')
                AND DIGEST_TEXT IS NOT NULL
                ORDER BY {order_clause}
                LIMIT %s
            """, order_clause=order_clause)
            cursor.execute(top_sql, (limit,))
            results = cursor.fetchall()

            # Top 3에 대해 EXPLAIN 시도
            for i, row in enumerate(results[:3]):
                if row.get("digest_text"):
                    try:
                        sample_sql = row["digest_text"]
                        if sample_sql.upper().startswith("SELECT"):
                            # R7-DIAG-019: digest 의 원래 SCHEMA_NAME 으로 세션 스키마를 바인딩해야
                            #   테이블이 올바르게 해석된다(미설정 시 다른 스키마/실패).
                            _sch = row.get("schema_name")
                            # [FullScan3x B4-S16] USE 성공 추적 + EXPLAIN 전 injection 패턴 검사(공통 안전장치 경유).
                            _use_ok = False
                            if _sch:
                                try:
                                    validate_identifier(_sch)
                                    cursor.execute(_mysql_use_schema_sql(_sch))
                                    _use_ok = True
                                except Exception:
                                    _use_ok = False
                            if _sch and not _use_ok:
                                results[i]["explain_tree"] = {"plan": "", "synthetic": True, "schema_bound": False,
                                    "note": "schema bind(USE) 실패 — EXPLAIN 생략(SCHEMA_BIND_FAILED)"}
                                continue
                            # R7-DIAG-018: DIGEST_TEXT 의 '?' 를 NULL 로 치환한 '합성(plan-only)' 계획이다.
                            explainable_sql = sample_sql.replace('?', 'NULL')
                            if not check_injection_patterns(explainable_sql).get("safe"):
                                results[i]["explain_tree"] = {"plan": "", "synthetic": True,
                                    "schema_bound": (_sch if _use_ok else None),
                                    "note": "injection 패턴 탐지 — EXPLAIN 생략(SQL_VALIDATION_FAILED)"}
                                continue
                            cursor.execute(_mysql_explain_tree_sql(explainable_sql))
                            explain_result = cursor.fetchone()
                            results[i]["explain_tree"] = {
                                "plan": explain_result.get("EXPLAIN", "") if explain_result else "",
                                "synthetic": True,
                                "note": "digest '?' → NULL 치환 기반 plan-only. 실제 파라미터 계획과 다를 수 있음.",
                                "schema_bound": (_sch if _use_ok else None),
                            }
                    except Exception:
                        results[i]["explain_tree"] = {"plan": "", "synthetic": True,
                                                      "note": "EXPLAIN 불가 — 파라미터화된 digest (PLAN_UNAVAILABLE)"}

            return {"top_queries": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_locking_details() -> dict:
    """현재 InnoDB Lock Wait 상황을 조회합니다 (MySQL 8.0+ data_locks/data_lock_waits)."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    w.REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx_id,
                    w.BLOCKING_ENGINE_TRANSACTION_ID AS blocking_trx_id,
                    rl.LOCK_MODE AS waiting_lock_mode,
                    rl.LOCK_TYPE AS waiting_lock_type,
                    rl.OBJECT_SCHEMA AS schema_name,
                    rl.OBJECT_NAME AS table_name,
                    bl.LOCK_MODE AS blocking_lock_mode,
                    bt.trx_state AS blocking_trx_state,
                    bt.trx_started AS blocking_trx_started,
                    bt.trx_query AS blocking_query,
                    bt.trx_mysql_thread_id AS blocking_thread_id,
                    wt.trx_state AS waiting_trx_state,
                    wt.trx_query AS waiting_query,
                    wt.trx_mysql_thread_id AS waiting_thread_id,
                    TIMESTAMPDIFF(SECOND, bt.trx_started, NOW()) AS blocking_duration_sec
                FROM performance_schema.data_lock_waits w
                JOIN performance_schema.data_locks rl
                    ON rl.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
                JOIN performance_schema.data_locks bl
                    ON bl.ENGINE_LOCK_ID = w.BLOCKING_ENGINE_LOCK_ID
                LEFT JOIN information_schema.INNODB_TRX bt
                    ON bt.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
                LEFT JOIN information_schema.INNODB_TRX wt
                    ON wt.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
                LIMIT 20
            """)
            results = cursor.fetchall()
            return {"lock_waits": results, "count": len(results)}
    finally:
        conn.close()


@tool
def get_tables_without_primary_keys() -> dict:
    """Primary Key가 없는 사용자 테이블을 조회합니다.
    Aurora/RDS MySQL 모두에서 PK 없는 테이블은 복제 성능에 영향을 줄 수 있습니다."""
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    t.TABLE_SCHEMA AS schema_name,
                    t.TABLE_NAME AS table_name,
                    t.TABLE_ROWS AS approx_rows,
                    t.ENGINE AS engine
                FROM information_schema.TABLES t
                LEFT JOIN information_schema.TABLE_CONSTRAINTS tc
                    ON tc.TABLE_SCHEMA = t.TABLE_SCHEMA
                    AND tc.TABLE_NAME = t.TABLE_NAME
                    AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
                WHERE t.TABLE_SCHEMA NOT IN ('mysql','performance_schema','information_schema','sys')
                AND t.TABLE_TYPE = 'BASE TABLE'
                AND tc.CONSTRAINT_NAME IS NULL
                ORDER BY t.TABLE_ROWS DESC
            """)
            results = cursor.fetchall()
            return {"tables_without_pk": results, "count": len(results)}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# 선택적 InnoDB 엔진 상세 (opt-in, 읽기 전용, 호출당 SHOW ENGINE 1회)
#
# 근거: MySQL 8.4 Reference Manual
#   - 17.17.3 "InnoDB Standard Monitor and Lock Monitor Output" (인쇄본 pp.3281-3285):
#     LATEST DETECTED DEADLOCK / LATEST FOREIGN KEY ERROR 섹션만이 "어느 트랜잭션이
#     롤백되었는지, 어떤 lock mode를 쥐고/기다렸는지"를 제공한다. 카운터
#     (innodb_metrics.lock_deadlocks)는 '몇 번'만 알려주므로 아래 상세를 대체하지 못한다.
#   - 15.7.7.16 "SHOW ENGINE Statement" (인쇄본 p.2877): PROCESS 권한 필요.
#   - Server Status Variables (인쇄본 p.922): Innodb_truncated_status_writes =
#     SHOW ENGINE INNODB STATUS 출력이 잘린 횟수.
#
# 설계 원칙
#   - 기본 비활성. include_engine_details=False 경로는 기존 쿼리 2건·기존 반환 키만
#     유지하며 SHOW ENGINE을 실행하지 않는다.
#   - 명시 호출 시에만 SHOW ENGINE INNODB STATUS를 "1회" 실행한다(재시도 없음).
#   - 원문·SQL 텍스트·행 값·계정·호스트는 반환하지 않는다. 구조화/검증된 필드만
#     mysql_innodb_status_parser 가 만들어 준다.
#   - PROCESS 권한이 없으면 이 상세만 unavailable 이고, 기존 summary는 그대로 반환한다.
#   - GRANT·전역 변수·innodb_monitor_enable 등 어떤 설정도 변경하지 않는다.
# ─────────────────────────────────────────────────────────────────────────────

# 서버가 잘린 출력을 만든 횟수(공식 상태 변수). 상세 요청 경로에서만 조회한다.
_TRUNCATED_STATUS_WRITES_VAR = "Innodb_truncated_status_writes"


def _engine_details_failure_reason(exc: Exception) -> str:
    """SHOW ENGINE 실패를 권한 문제와 그 외로 구분한다(원문 메시지는 반환하지 않음)."""
    text = str(exc).lower()
    if "denied" in text or "privilege" in text or "access" in text:
        return "permission_denied"
    if "timeout" in text or "timed out" in text or "max_execution_time" in text:
        return "timeout"
    return "query_failed"


def _extract_status_text(rows) -> tuple:
    """SHOW ENGINE INNODB STATUS 결과에서 Status 컬럼만 꺼낸다.

    DictCursor(기본)와 tuple cursor를 모두 처리하며, 모양이 다르면 추측하지 않고
    (None, "unrecognized") 를 돌려준다.
    """
    if not rows:
        return None, "absent"
    row = rows[0]
    if isinstance(row, dict):
        for key in ("Status", "status", "STATUS"):
            if key in row:
                value = row[key]
                return (value, "ok") if isinstance(value, str) else (None, "unrecognized")
        return None, "unrecognized"
    if isinstance(row, (list, tuple)):
        # 공식 결과 셋은 Type / Name / Status 3컬럼이다.
        if len(row) >= 3 and isinstance(row[2], str):
            return row[2], "ok"
        return None, "unrecognized"
    return None, "unrecognized"


def _collect_engine_details(cursor) -> dict:
    """SHOW ENGINE INNODB STATUS를 1회 실행해 bounded·redacted 구조로 변환한다."""
    base = {
        "requested": True,
        "statement": "SHOW ENGINE INNODB STATUS",
        "executions": 0,
        "requires_privilege": "PROCESS",
        "privilege_reference": "MySQL 8.4 Reference Manual 15.7.7.16 (printed p.2877)",
        "read_only": True,
        "server_truncated_status_writes": None,
        "server_truncated_status_writes_status": "not_collected",
    }

    try:
        cursor.execute("SHOW ENGINE INNODB STATUS")
        rows = cursor.fetchall()
        base["executions"] = 1
    except Exception as exc:  # noqa: BLE001 -- 분류 후 요약은 계속 반환해야 한다
        base["status"] = "unavailable"
        base["reason"] = _engine_details_failure_reason(exc)
        base["summary_preserved"] = True
        base["note"] = (
            "SHOW ENGINE INNODB STATUS 를 실행할 수 없어 선택적 상세만 비었다. "
            "status/counter 요약(buffer_pool·row_operations·locking·connections·queries)은 "
            "영향받지 않는다. reason=permission_denied 인 경우 readonly 계정에 PROCESS "
            "권한이 없다는 뜻이며, 이 도구는 권한을 요청하거나 변경하지 않는다."
        )
        return base

    raw_text, extract_status = _extract_status_text(rows)
    if extract_status != "ok":
        base["status"] = "unavailable"
        base["reason"] = "unrecognized_result_shape"
        base["summary_preserved"] = True
        base["note"] = (
            "SHOW ENGINE INNODB STATUS 는 실행됐으나 결과 셋 모양이 공식 Type/Name/Status "
            "형태와 달라 파싱하지 않았다(추측하지 않음)."
        )
        return base

    # 잘림 여부 교차 확인용 공식 카운터. 실패해도 상세 전체를 버리지 않는다.
    try:
        cursor.execute(
            "SELECT /*+ MAX_EXECUTION_TIME(1000) */ VARIABLE_VALUE "
            "FROM performance_schema.global_status "
            "WHERE VARIABLE_NAME = 'Innodb_truncated_status_writes'"
        )
        trunc_row = cursor.fetchone()
        if trunc_row is not None:
            value = trunc_row["VARIABLE_VALUE"] if isinstance(trunc_row, dict) else trunc_row[0]
            base["server_truncated_status_writes"] = value
            base["server_truncated_status_writes_status"] = "ok"
        else:
            base["server_truncated_status_writes_status"] = "absent"
    except Exception:  # noqa: BLE001
        base["server_truncated_status_writes_status"] = "unavailable"

    parsed = parse_engine_details(raw_text)
    base["status"] = parsed["snapshot"]["status"]
    base["parsed"] = parsed
    base["summary_preserved"] = True
    return base


@tool
def get_innodb_status_summary(include_engine_details: bool = False) -> dict:
    """InnoDB 상태 요약 (Buffer Pool, Row Operations, Locking, Connections).

    2026-10-15 수정(own-mysql-audit-20261015): 'Innodb_deadlocks'는 MySQL 공식
    SHOW GLOBAL STATUS 변수 목록(dev.mysql.com Server Status Variables)에 존재하지
    않는 이름이라 global_status 조회로는 항상 매치되지 않아 locking.deadlocks가
    구조적으로 항시 None이었다. 공식 데드락 카운터는
    information_schema.innodb_metrics.lock_deadlocks(subsystem='lock', 기본
    enabled)이며, 이를 별도 쿼리로 조회해 locking.deadlocks를 채운다.

    2026-10-19 추가: include_engine_details (기본 False).
    기본값에서는 동작이 바뀌지 않는다 — 기존과 똑같은 쿼리 2건만 실행하고 똑같은
    반환 키만 돌려주므로 기존 호출자는 영향을 받지 않는다.
    True 로 명시 호출할 때만 같은 readonly 연결/credential 로
    `SHOW ENGINE INNODB STATUS` 를 1회 실행해 `engine_details` 키를 덧붙인다.
    이는 카운터(locking.deadlocks)로는 알 수 없는 '최근 데드락/FK 오류의 피해
    트랜잭션·lock mode·대상 table/index'를 채우기 위한 것이다
    (MySQL 8.4 Reference Manual 17.17.3, 인쇄본 pp.3281-3285).

    engine_details 는 원문·SQL 텍스트·행 값·계정·호스트를 반환하지 않으며,
    섹션별 상태를 parsed/partial/unrecognized/absent 로 구분한다. absent 는
    '과거에 오류가 없었다'는 뜻이 아니다. PROCESS 권한(15.7.7.16, 인쇄본 p.2877)이
    없으면 engine_details 만 status=unavailable 이 되고 위의 요약은 그대로 반환된다.

    Args:
        include_engine_details: True 면 SHOW ENGINE INNODB STATUS 를 1회 실행해
            bounded/redacted 상세를 추가한다. 기본 False.
    """
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT VARIABLE_NAME, VARIABLE_VALUE
                FROM performance_schema.global_status
                WHERE VARIABLE_NAME IN (
                    'Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads',
                    'Innodb_buffer_pool_pages_total', 'Innodb_buffer_pool_pages_free',
                    'Innodb_buffer_pool_pages_dirty',
                    'Innodb_rows_read', 'Innodb_rows_inserted', 'Innodb_rows_updated', 'Innodb_rows_deleted',
                    'Innodb_row_lock_waits', 'Innodb_row_lock_time_avg',
                    'Threads_connected', 'Threads_running', 'Questions', 'Slow_queries'
                )
            """)
            raw = cursor.fetchall()
            status = {r["VARIABLE_NAME"]: r["VARIABLE_VALUE"] for r in raw}

            # 올바른 데드락 카운터 소스: information_schema.innodb_metrics.lock_deadlocks
            # (subsystem='lock', MySQL 8.0 기본값 enabled -- innodb_monitor_enable 불필요).
            # 행이 없거나(구버전/비활성) 조회 실패 시 deadlocks=None으로 명시적 구분(0으로
            # 뭉개 '데드락 없음'으로 오인되지 않게 함).
            deadlocks = None
            try:
                cursor.execute("""
                    SELECT /*+ MAX_EXECUTION_TIME(1000) */ `count`
                    FROM information_schema.innodb_metrics
                    WHERE subsystem = 'lock' AND name = 'lock_deadlocks'
                """)
                row = cursor.fetchone()
                if row is not None:
                    deadlocks = row["count"] if isinstance(row, dict) else row[0]
            except Exception:
                # innodb_metrics 행 부재/권한 부족 등 -- None 유지, 함수 전체를 실패시키지 않음.
                deadlocks = None

            # [FullScan3x B4-S17] 카운터 결측을 0으로 뭉개면 read_requests 결측 시 hit_ratio=0%("치명" 오탐)이 되고,
            #   비수치 값은 int()에서 미처리 예외가 난다. 둘 다 유효 숫자일 때만 계산하고, 아니면 None+status 로 공시.
            def _as_int(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
            read_requests = _as_int(status.get("Innodb_buffer_pool_read_requests"))
            reads = _as_int(status.get("Innodb_buffer_pool_reads"))
            if read_requests is not None and reads is not None and read_requests > 0:
                hit_ratio = round((read_requests - reads) * 100.0 / read_requests, 2)
                hit_ratio_status = "ok"
            else:
                hit_ratio = None
                hit_ratio_status = "no_data" if (read_requests in (None, 0) and reads is None) else "insufficient_data"

            summary = {
                "buffer_pool": {
                    "hit_ratio_pct": hit_ratio,
                    "hit_ratio_status": hit_ratio_status,
                    "pages_total": status.get("Innodb_buffer_pool_pages_total"),
                    "pages_free": status.get("Innodb_buffer_pool_pages_free"),
                    "pages_dirty": status.get("Innodb_buffer_pool_pages_dirty"),
                },
                "row_operations": {
                    "rows_read": status.get("Innodb_rows_read"),
                    "rows_inserted": status.get("Innodb_rows_inserted"),
                    "rows_updated": status.get("Innodb_rows_updated"),
                    "rows_deleted": status.get("Innodb_rows_deleted"),
                },
                "locking": {
                    "deadlocks": deadlocks,
                    "row_lock_waits": status.get("Innodb_row_lock_waits"),
                    "row_lock_time_avg_ms": status.get("Innodb_row_lock_time_avg"),
                },
                "connections": {
                    "threads_connected": status.get("Threads_connected"),
                    "threads_running": status.get("Threads_running"),
                },
                "queries": {
                    "questions_total": status.get("Questions"),
                    "slow_queries": status.get("Slow_queries"),
                },
            }

            if not include_engine_details:
                # 기본 경로: 추가 쿼리도, 추가 반환 키도 없다(기존 호출자 보존).
                return summary

            summary["engine_details"] = _collect_engine_details(cursor)
            return summary
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# HLL / purge 세션·SQL 귀속 증거 (읽기 전용)
#
# 순수 판정/정규화 로직은 mysql_purge_session_evidence.py 에 있다. 여기서는
# readonly 연결로 bounded 조회만 수행한다. KILL/DDL/설정 변경은 하지 않는다.
# ─────────────────────────────────────────────────────────────────────────────

# 사건별 마지막 수집 시각 (단일 프로세스 메모리). 분산 락이 아니므로 동시 실행
# 방지(concurrency guard)로 주장하지 않는다 — 같은 프로세스 내 재수집 간격만 제한한다.
_PURGE_EVIDENCE_LAST_RUN: dict = {}


def _permission_status(exc: Exception) -> str:
    text = str(exc).lower()
    if "denied" in text or "privilege" in text or "access" in text:
        return purge_evidence.STATUS_PERMISSION_DENIED
    if "doesn't exist" in text or "unknown table" in text or "not exist" in text:
        return purge_evidence.STATUS_NOT_SUPPORTED
    return purge_evidence.STATUS_ERROR


@tool
def get_mysql_purge_session_evidence(
    incident_id: str = "",
    include_statement_history: bool = True,
    include_innodb_status: bool = False,
) -> dict:
    """HLL/purge 정체 사건의 '오래 열린 트랜잭션 후보'와 관측된 SQL을 조회합니다 (읽기 전용).

    반환되는 후보는 CANDIDATE 수준이며, Read View 보유자나 유일한 purge blocker 확정이
    아닙니다. 스냅샷을 연 최초 SQL은 항상 UNKNOWN 으로 반환합니다(이력에서 복원 불가).

    Args:
        incident_id: 사건 식별자. 알람/DB 식별자/사건 시작 시각처럼 **안정적으로 재현되는 값**으로
            만들어 전달하십시오(예: "cw-HLLHigh-prod-mysql-1-20261016T0930"). 생략하면
            "unscoped" 버킷을 공유하므로 서로 다른 사건의 재수집이 함께 지연될 수 있습니다.
            같은 키의 재수집은 30초 이상 간격만 허용합니다.
        include_statement_history: performance_schema statement 이력 조회 여부.
        include_innodb_status: SHOW ENGINE INNODB STATUS 기반 Read View 관측(명시 opt-in).

    Returns:
        dict: candidates / statement_history / innodb_status / summary.
              권한 부족·미계측·이력 유실은 상태 코드로 노출되며 0/정상으로 치환하지 않습니다.
    """
    cooldown_key = incident_id if (incident_id or "").strip() else "unscoped"
    cooldown = purge_evidence.check_incident_cooldown(
        cooldown_key, time.time(), _PURGE_EVIDENCE_LAST_RUN,
        purge_evidence.MIN_COOLDOWN_SECONDS,
    )
    if not cooldown["allowed"]:
        return {"status": "COOLDOWN", "cooldown": cooldown,
                "note": "사건당 최소 30초 간격. 이 제한은 단일 프로세스 기준이며 "
                        "동시 실행 방지 장치가 아니다."}
    _PURGE_EVIDENCE_LAST_RUN[cooldown_key] = time.time()

    # 연결 실패는 예외로 터뜨리지 않고 상태로 반환한다('후보 없음'으로 오인 방지).
    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return {
            "status": purge_evidence.STATUS_ERROR,
            "incident_id": incident_id or None,
            "error_type": type(e).__name__,
            "candidates": {"status": purge_evidence.STATUS_ERROR, "candidates": [],
                           "returned": 0, "truncated": False,
                           "note": "DB 연결 실패 — '후보 없음'이 아니다"},
            "statement_history": [],
            "innodb_status": None,
            "summary": {"evidence_level": purge_evidence.EVIDENCE_UNKNOWN_PARTIAL,
                        "read_view_observed": False,
                        "purge_blocker_determination": "NOT_DETERMINED",
                        "snapshot_opening_sql": "UNKNOWN",
                        "limitations": ["connection:ERROR"],
                        "partial": True,
                        "note": "DB 연결 실패로 수집 불가. 정상/무증상으로 해석하지 말 것."},
            "cooldown": cooldown,
        }

    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute(purge_evidence.build_candidate_query())
                candidate_rows = cursor.fetchall()
            except Exception as e:
                # 예외 메시지에 SQL 본문/자격증명이 섞일 수 있어 원문을 반환하지 않는다.
                _st = _permission_status(e)
                return {
                    "status": _st,
                    "error_type": type(e).__name__,
                    "candidates": {"status": _st, "candidates": [],
                                   "returned": 0, "truncated": False,
                                   "note": "후보 조회 실패 — '후보 없음'이 아니다"},
                    "statement_history": [],
                    "innodb_status": None,
                    "summary": {"evidence_level": purge_evidence.EVIDENCE_UNKNOWN_PARTIAL,
                                "read_view_observed": False,
                                "purge_blocker_determination": "NOT_DETERMINED",
                                "snapshot_opening_sql": "UNKNOWN",
                                "limitations": [f"candidates:{_st}"],
                                "partial": True,
                                "note": "후보 조회 실패. 정상/무증상으로 해석하지 말 것."},
                    "cooldown": cooldown,
                }

            candidates = purge_evidence.normalize_candidates(candidate_rows)

            history_results = []
            if include_statement_history:
                for cand in candidates["candidates"]:
                    thread_id = cand.get("ps_thread_id")
                    if thread_id is None:
                        history_results.append({
                            "thread_id": None,
                            "link_status": purge_evidence.STATUS_NOT_OBSERVED,
                            "statements": [], "returned": 0, "truncated": False,
                            "verified_current_transaction_count": 0,
                            "snapshot_opening_sql": "UNKNOWN",
                            "snapshot_opening_sql_reason":
                                "performance_schema.threads 매칭 실패 — 세션 종료/ID 재사용 가능",
                        })
                        continue
                    trx_event = None
                    history_rows = None
                    history_available = True
                    try:
                        cursor.execute(purge_evidence.build_transaction_event_query(), (thread_id,))
                        trx_event = cursor.fetchone()
                    except Exception:
                        trx_event = None
                    try:
                        cursor.execute(
                            purge_evidence.build_statement_history_query("events_statements_history"),
                            (thread_id,),
                        )
                        history_rows = cursor.fetchall()
                    except Exception:
                        history_available = False
                    history_results.append(purge_evidence.attribute_statement_history(
                        thread_id, trx_event, history_rows, history_available=history_available,
                    ))

            innodb_status = None
            if include_innodb_status:
                try:
                    cursor.execute("SHOW ENGINE INNODB STATUS")
                    row = cursor.fetchone()
                    status_text = None
                    if isinstance(row, dict):
                        status_text = row.get("Status")
                    elif row:
                        status_text = row[-1]
                    innodb_status = purge_evidence.parse_innodb_status_read_views(status_text)
                except Exception as e:
                    # 원문 메시지 비노출 — 예외 클래스명만 남긴다.
                    innodb_status = {"status": _permission_status(e),
                                     "transactions": [], "complete_output": False,
                                     "error_type": type(e).__name__,
                                     "note": "SHOW ENGINE INNODB STATUS 수집 실패 — "
                                             "Read View 미관측이 무해 증거는 아니다"}

            return {
                "status": "OK",
                "incident_id": incident_id,
                "candidates": candidates,
                "statement_history": history_results,
                "innodb_status": innodb_status,
                "summary": purge_evidence.summarize_evidence(
                    candidates, history_results, innodb_status),
                "cooldown": cooldown,
            }
    finally:
        conn.close()
