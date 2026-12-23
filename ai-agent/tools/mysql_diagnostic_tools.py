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

import hashlib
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
from security.action_guard import GuardError, bind_target, open_login, require_approval, resolve_credential, verify_connected_host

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

    조각은 int(bool 제외) 이거나 코드 안 허용목록/상수에서 고른(또는 그 상수만으로
    조립한) str 이어야 한다. 호출자 입력 값은 드라이버 파라미터(%s)로 바인딩한다.
    중괄호 이스케이프 규칙은 f-string 과 같다({{ }}).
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

    # 자격증명 조회 + 주소 확인 (에이전트 계정 시크릿 또는 대상 목록의 모니터링 계정)
    secret = open_login(_cred, 3306, "mysql")

    conn = pymysql.connect(
        host=secret["host"],
        port=secret["port"],
        user=secret["username"],
        password=secret["password"],
        database=secret["dbname"],
        connect_timeout=10,
        read_timeout=30,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )

    # [FullScan3x B4-S23] docstring 의 "SELECT 전용 / 쿼리 타임아웃" 보장을 세션 레벨로 실제 적용한다.
    #   read_timeout(소켓)만으로는 서버측 쿼리 실행을 제한하지 못하므로, 세션 트랜잭션을 read-only 로 두고
    #   MAX_EXECUTION_TIME(ms) 를 걸어 장시간/쓰기 쿼리를 서버에서 차단한다. (readonly 계정 가정의 2차 방어)
    # [FullScan3x F5] 세션 가드 SET 이 실패하면 보호 미적용 연결을 "정상"으로 반환하지 않는다(fail-open 금지).
    #   첫 SET 이 실패하면 둘째가 시도되지 않으므로, 어떤 실패든 연결을 닫고 GUARD_SETUP_FAILED 로 진단을 중지한다.
    try:
        with conn.cursor() as _c:
            if credential_type == "readonly":
                _c.execute("SET SESSION TRANSACTION READ ONLY")
            _c.execute("SET SESSION MAX_EXECUTION_TIME=30000")
        conn.commit()
    except Exception as _e:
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
    try:
        # [FullScan3x B4-S05] paginator 사용 — 클러스터 100개 초과 환경에서 조용한 누락 방지(P 구현 포팅)
        cluster_paginator = rds.get_paginator("describe_db_clusters")
        for _page in cluster_paginator.paginate():
          for cluster in _page.get("DBClusters", []):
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


_UNUSED_INDEX_BASE_SQL = """
                SELECT
                    object_schema AS schema_name,
                    object_name AS table_name,
                    index_name
                FROM sys.schema_unused_indexes
                WHERE object_schema NOT IN ('mysql','performance_schema','information_schema','sys')
                ORDER BY object_schema, object_name
"""

# 유일성/FK 판정은 deep 수집 계획과 같은 보수 기준이다: UNIQUE 는 보호, FK 는 컬럼 단위 정밀
# 분석 대신 참조하는 쪽·참조되는 쪽 테이블 전체를 보호한다(FK 지원 인덱스 오판 방지).
_UNUSED_INDEX_CONSTRAINT_SQL = """
                SELECT
                    u.object_schema AS schema_name,
                    u.object_name AS table_name,
                    u.index_name,
                    (SELECT MIN(s.NON_UNIQUE)
                       FROM information_schema.STATISTICS s
                      WHERE s.TABLE_SCHEMA = u.object_schema
                        AND s.TABLE_NAME = u.object_name
                        AND s.INDEX_NAME = u.index_name) AS non_unique,
                    EXISTS (SELECT 1
                              FROM information_schema.KEY_COLUMN_USAGE k
                             WHERE k.REFERENCED_TABLE_NAME IS NOT NULL
                               AND ((k.TABLE_SCHEMA = u.object_schema AND k.TABLE_NAME = u.object_name)
                                 OR (k.REFERENCED_TABLE_SCHEMA = u.object_schema
                                     AND k.REFERENCED_TABLE_NAME = u.object_name))) AS fk_related_table
                FROM sys.schema_unused_indexes u
                WHERE u.object_schema NOT IN ('mysql','performance_schema','information_schema','sys')
                ORDER BY u.object_schema, u.object_name
"""

_UNUSED_INDEX_WINDOW_NOTE = (
    "미사용 = 관측창 안에서 이 인스턴스의 인덱스 I/O 집계가 0 이라는 뜻이며 삭제 가능하다는 뜻이 "
    "아니다. 관측창은 서버 시작 또는 table_io_waits_summary_by_index_usage TRUNCATE 이후이고, "
    "TRUNCATE 시각은 서버가 보관하지 않아 server_uptime_seconds 보다 짧을 수 있다. 다른 "
    "인스턴스(Aurora 리더/복제본) 사용량, 월말·배치처럼 관측창 밖의 주기 사용은 포함되지 않는다. "
    "performance_schema 계측에서 빠진 테이블은 사용돼도 미사용으로 보일 수 있다. "
    "is_unique/fk_related_table 이 None(제약·FK 메타 결측)이면 보호 여부를 모르는 것이며 "
    "삭제 허가가 아니다. information_schema.KEY_COLUMN_USAGE/STATISTICS 는 진단 계정 권한이 있는 "
    "테이블만 보여 주므로, 보이지 않는 FK 가 있을 수 있어 'FK 없음' 은 확정하지 않는다"
    "(fk_related_table 은 True 또는 None). 따라서 drop_candidate 는 False(보호 확인) 또는 "
    "None(미확정)뿐이다. 실제 삭제는 기존 승인 절차를 따른다."
)


def _flag_or_none(value):
    # 0/1 이외(2, -1, 'yes' 등)는 판정 불가로 둔다 — truthiness 로 보호/비보호를 정하지 않는다.
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return value.strip() == "1"
    return None


def _annotate_unused_index_constraints(row: dict) -> dict:
    # KEY_COLUMN_USAGE 는 권한 있는 테이블만 보여 주므로 EXISTS=0 은 'FK 없음' 의 증거가 아니다.
    #   보이는 FK(True)만 보호 근거로 쓰고, 부재는 완전성을 입증할 원천이 없어 None 으로 둔다.
    #   그래서 drop_candidate 는 False(보호 확인) 또는 None(미확정)뿐이며 True 를 만들지 않는다.
    non_unique = _flag_or_none(row.pop("non_unique", None))
    fk_flag = _flag_or_none(row.get("fk_related_table"))
    is_unique = None if non_unique is None else (not non_unique)
    fk_related = True if fk_flag is True else None
    reasons = []
    if is_unique:
        reasons.append("UNIQUE_CONSTRAINT")
    if fk_related:
        reasons.append("FK_RELATED_TABLE")
    if is_unique is None:
        reasons.append("UNIQUENESS_UNKNOWN")
    if fk_related is None:
        reasons.append("FK_ABSENCE_UNVERIFIED" if fk_flag is False else "FK_RELATION_UNKNOWN")
    row["is_unique"] = is_unique
    row["fk_related_table"] = fk_related
    row["drop_candidate"] = False if (is_unique or fk_related) else None
    row["protection_reasons"] = reasons
    return row


@tool
def get_unused_indexes() -> dict:
    """서버 시작 이후 한 번도 사용되지 않은 인덱스를 조회합니다.

    각 행에 is_unique / fk_related_table / drop_candidate 를 붙인다. UNIQUE 이거나 보이는 FK 로
    연결된 테이블(양방향)의 인덱스는 drop_candidate=False 이고, 그 밖은 권한 범위 밖 FK 를 배제할
    수 없어 None(미확정)이다. 어느 값도 삭제 승인을 뜻하지 않는다.
    """
    conn = _get_mysql_connection("readonly")
    try:
        with conn.cursor() as cursor:
            constraint_status = "OK"
            constraint_error_type = None
            try:
                cursor.execute(_UNUSED_INDEX_CONSTRAINT_SQL)
                results = [_annotate_unused_index_constraints(dict(r))
                           for r in cursor.fetchall()]
            except Exception as _cons_exc:
                # 제약 판정 조회가 실패해도 기존 목록은 돌려주되, 보호 여부는 '모름' 으로 둔다.
                constraint_status = "UNKNOWN"
                constraint_error_type = type(_cons_exc).__name__
                cursor.execute(_UNUSED_INDEX_BASE_SQL)
                results = []
                for r in cursor.fetchall():
                    r = dict(r)
                    r.update({"is_unique": None, "fk_related_table": None,
                              "drop_candidate": None,
                              "protection_reasons": ["CONSTRAINT_LOOKUP_FAILED"]})
                    results.append(r)

            uptime = None
            try:
                cursor.execute(
                    "SELECT VARIABLE_VALUE AS uptime FROM performance_schema.global_status "
                    "WHERE VARIABLE_NAME = 'Uptime'")
                _row = cursor.fetchone() or {}
                uptime = int(_row.get("uptime")) if _row.get("uptime") is not None else None
            except Exception:
                uptime = None

            out = {
                "unused_indexes": results,
                "count": len(results),
                "constraint_status": constraint_status,
                "observation_window": {
                    "basis": "sys.schema_unused_indexes "
                             "(performance_schema.table_io_waits_summary_by_index_usage)",
                    "server_uptime_seconds": uptime,
                    "since": "서버 시작 또는 P_S 요약 TRUNCATE 이후(TRUNCATE 시각 확인 불가)",
                    "instance_scope": "현재 연결 인스턴스만",
                    "constraint_scope": "information_schema 권한 범위 — FK 부재 미확정",
                },
                "note": _UNUSED_INDEX_WINDOW_NOTE,
            }
            if constraint_error_type:
                out["constraint_error_type"] = constraint_error_type
            return out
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


# [completeness-20261025] 8.0 미만/미지원 서버용 폴백 컬럼 목록. 기존 반환 컬럼과
# 동일하며 꼬리 지연 컬럼만 빠진다(결측은 tail_latency_status 로 공시).
_TOP_QUERY_BASE_SQL = """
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
                WHERE (SCHEMA_NAME IS NULL OR SCHEMA_NAME NOT IN ('mysql','performance_schema','information_schema','sys'))
                AND DIGEST_TEXT IS NOT NULL
                {window_clause}
                ORDER BY {order_clause}
                LIMIT %s
"""

_TOP_QUERY_LOOKBACK_MAX_MINUTES = 7 * 24 * 60

_TOP_QUERY_CUMULATIVE_NOTE = (
    "exec_count·latency·rows·p95~p999 는 digest 누적값이다(FIRST_SEEN, 즉 서버 시작 또는 digest "
    "요약 TRUNCATE·digest 행 재생성 이후). lookback_minutes 는 그 기간에 한 번 이상 실행된 digest 를 "
    "순위 전에 고르는 필터일 뿐이며, 수치는 그 기간의 합계가 아니다. 두 시점 샘플의 차이로 기간 "
    "값을 구할 수 있는 것은 exec_count 와 SUM_* 계열 누적 합(총 지연·rows·오류 등)뿐이다. "
    "p95~p999·max 는 누적 분포 값이라 두 시점 차이로도 기간 분위수/최댓값을 구할 수 없다."
)


def _top_query_window(lookback_minutes) -> dict:
    """LAST_SEEN 기간 필터. 범위를 벗어난 값은 조용히 보정하지 않고 거부한다."""
    if lookback_minutes is None:
        return {"rejected": False, "clause": "", "params": (),
                "meta": {"lookback_minutes": None, "filter": None,
                         "applied_before_ranking": False,
                         "values_are_cumulative": True,
                         "note": _TOP_QUERY_CUMULATIVE_NOTE}}
    errors: list = []
    minutes = _coerce_int_arg(lookback_minutes, "lookback_minutes", errors)
    if minutes is not None and not 1 <= minutes <= _TOP_QUERY_LOOKBACK_MAX_MINUTES:
        errors.append(
            f"lookback_minutes: 1~{_TOP_QUERY_LOOKBACK_MAX_MINUTES} 분만 허용한다({minutes})"
            " — 보정하면 요청과 다른 기간으로 순위가 바뀐다")
    if errors:
        return {"rejected": True,
                "validation": {"rejected": True, "errors": errors, "clamped": [],
                               "lookback_minutes": None}}
    return {"rejected": False,
            "clause": "AND LAST_SEEN >= NOW(6) - INTERVAL %s MINUTE",
            "params": (minutes,),
            "meta": {"lookback_minutes": minutes,
                     "filter": f"LAST_SEEN >= NOW(6) - INTERVAL {minutes} MINUTE",
                     "applied_before_ranking": True,
                     "values_are_cumulative": True,
                     "note": _TOP_QUERY_CUMULATIVE_NOTE
                             + " 0건은 '기간 내 실행 없음' 외에 digest 테이블 포화(합산 행은 "
                               "DIGEST_TEXT NULL 로 제외)나 리셋 가능성을 배제하지 않는다."}}


def _classify_top_query_failure(exc: Exception) -> tuple:
    """확장 컬럼 조회 실패를 (상태, 기본컬럼_재조회_가능) 으로 분류한다.

    능력 결측(미지원 컬럼)만 기본 컬럼 1회 재조회 대상이다. 권한 부족이나 일시 오류를
    '지원 불가'로 단정하면 결측 원인을 오인하므로 분리하고, 같은 테이블이 없는 경우는
    재조회해도 동일하게 실패하므로 재조회하지 않는다.
    """
    text = str(exc).lower()
    if "unknown column" in text:
        return purge_evidence.STATUS_NOT_SUPPORTED, True
    if "doesn't exist" in text or "unknown table" in text or "not exist" in text:
        return purge_evidence.STATUS_NOT_SUPPORTED, False
    if "denied" in text or "privilege" in text or "access" in text:
        return purge_evidence.STATUS_PERMISSION_DENIED, False
    return purge_evidence.STATUS_ERROR, False


def _failed_top_queries(status: str, exc: Exception, retried: bool,
                        window: dict = None) -> dict:
    """상위 쿼리 조회 실패를 예외가 아닌 상태로 반환한다(0건으로 오인 방지)."""
    out = _failed_collection(
        status, exc, "top_queries",
        "상위 쿼리 조회 실패 — '부하 쿼리 없음'이 아니다"
        + ("(기본 컬럼 재조회도 실패)" if retried else ""),
    )
    out["count"] = 0
    out["tail_latency_status"] = status
    out["tail_latency_note"] = (
        "상위 쿼리 조회가 실패해 꼬리 지연도 결측이며 '꼬리 지연 없음'이 아니다"
    )
    # 공통 어댑터(_result)는 error 키가 없고 행이 비면 OK 0건으로 본다 — 수집 실패를 '부하 없음'
    #   으로 바꾸지 않도록 상태 코드를 error 로도 싣는다(fail-closed).
    out["error"] = status
    if window is not None:
        out["window"] = window
    return out


@tool
def get_top_queries(
    sort_by: Literal["total_latency", "avg_latency", "exec_count", "rows_examined"] = "total_latency",
    limit: int = 10,
    lookback_minutes: int = None,
) -> dict:
    """Performance Schema에서 가장 부하가 큰 쿼리 다이제스트를 조회합니다.

    lookback_minutes(선택, 1~10080): LAST_SEEN 이 최근 N분 안인 digest 만 남긴 뒤 순위를 매긴다.
    생략하면 기존과 같이 전체 누적 순위다. 어느 쪽이든 수치는 digest 누적값이며 기간 합계가 아니다.
    """
    window = _top_query_window(lookback_minutes)
    if window["rejected"]:
        out = _rejected_inputs(window["validation"], "top_queries")
        out["error"] = "INVALID_ARGUMENT"
        out["count"] = 0
        out["tail_latency_status"] = "UNKNOWN"
        out["tail_latency_note"] = "인자 거부로 조회하지 않아 꼬리 지연을 판단할 수 없다"
        return out
    window_meta = window["meta"]
    query_params = window["params"] + (limit,)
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
            # [completeness-20261025 MY-013/014] 평균/합계만으로는 꼬리 지연과
            #   오류 동반 여부를 판정할 수 없어 QUANTILE_*/MAX_TIMER_WAIT/SUM_ERRORS 를 같은
            #   한 번의 조회에 추가했다(추가 쿼리 없음 = 추가 부하 없음).
            #   QUANTILE_* 는 MySQL 8.0 이상에만 존재하므로 미지원 서버에서는
            #   예외를 삼키지 말고 기본 컬럼으로 1회 재조회하고 상태로 공시한다.
            tail_latency_status = "OK"
            _extended_sql = _fill_sql_template("""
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
                    SUM_NO_GOOD_INDEX_USED AS no_good_index_used,
                    SUM_SELECT_FULL_JOIN AS select_full_join,
                    SUM_SELECT_SCAN AS select_scan,
                    SUM_SORT_MERGE_PASSES AS sort_merge_passes,
                    SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables,
                    SUM_ERRORS AS errors,
                    SUM_WARNINGS AS warnings,
                    ROUND(SUM_LOCK_TIME/1000000000, 2) AS lock_time_total_ms,
                    ROUND(MAX_TIMER_WAIT/1000000000, 2) AS max_latency_ms,
                    ROUND(QUANTILE_95/1000000000, 2) AS p95_latency_ms,
                    ROUND(QUANTILE_99/1000000000, 2) AS p99_latency_ms,
                    ROUND(QUANTILE_999/1000000000, 2) AS p999_latency_ms,
                    NOW(6) AS observed_at,
                    FIRST_SEEN,
                    LAST_SEEN
                FROM performance_schema.events_statements_summary_by_digest
                WHERE (SCHEMA_NAME IS NULL OR SCHEMA_NAME NOT IN ('mysql','performance_schema','information_schema','sys'))
                AND DIGEST_TEXT IS NOT NULL
                {window_clause}
                ORDER BY {order_clause}
                LIMIT %s
            """, window_clause=window["clause"], order_clause=order_clause)
            _base_sql = _fill_sql_template(_TOP_QUERY_BASE_SQL, order_clause=order_clause,
                                           window_clause=window["clause"])
            try:
                cursor.execute(_extended_sql, query_params)
                results = cursor.fetchall()
            except Exception as _ext_exc:
                # 미지원 컬럼(8.0 미만)만 기본 컬럼으로 재조회하고 결측을 명시한다.
                #   권한·일시 오류는 불필요한 재조회 없이 상태로 반환한다.
                _tq_status, _tq_can_fallback = _classify_top_query_failure(_ext_exc)
                if not _tq_can_fallback:
                    return _failed_top_queries(_tq_status, _ext_exc, retried=False,
                                               window=window_meta)
                tail_latency_status = _tq_status
                try:
                    cursor.execute(_base_sql, query_params)
                    results = cursor.fetchall()
                except Exception as _base_exc:
                    # 폴백까지 실패 — 예외로 터뜨리지 않고 상태로 반환한다
                    #   (연결은 바깥 finally 에서 close 된다).
                    return _failed_top_queries(
                        _classify_top_query_failure(_base_exc)[0], _base_exc,
                        retried=True, window=window_meta)

            if not results:
                # 빈 결과는 수집 불가와 무부하를 구분해야 한다. 확인 조회는 한 번만 한다.
                try:
                    cursor.execute("SELECT @@performance_schema AS ps")
                    ps = (cursor.fetchone() or {}).get("ps")
                except Exception:
                    ps = None
                if ps not in (1, "1"):
                    disabled = ps in (0, "0")
                    return {
                        "top_queries": [], "count": 0, "status": "UNKNOWN",
                        "error": ("PERFORMANCE_SCHEMA_DISABLED" if disabled
                                  else "PERFORMANCE_SCHEMA_UNKNOWN"),
                        "performance_schema_status": "DISABLED" if disabled else "UNKNOWN",
                        "tail_latency_status": "UNKNOWN",
                        "tail_latency_note": "digest 수집 가능 여부가 확인되지 않아 꼬리 지연을 판단할 수 없습니다",
                        "note": ("performance_schema 가 꺼져 있어 digest 를 조회할 수 없습니다"
                                 if disabled else "performance_schema 수집 가능 여부를 확인할 수 없습니다"),
                        "window": window_meta,
                    }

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
                            _plan = explain_result.get("EXPLAIN", "") if explain_result else ""
                            results[i]["explain_tree"] = {
                                "plan": _plan,
                                "synthetic": True,
                                "note": "digest '?' → NULL 치환 기반 plan-only. 실제 파라미터 계획과 다를 수 있음.",
                                "schema_bound": (_sch if _use_ok else None),
                                # [completeness-20261025 MY-014] 계획 변화 비교용 지문.
                                #   서버는 계획 이력을 저장하지 않으므로, 이 값은 호출 간
                                #   비교에만 쓸 수 있고 과거 계획을 복원하지 못한다.
                                "plan_hash": (
                                    hashlib.sha256(_plan.encode("utf-8", "replace")).hexdigest()[:16]
                                    if _plan else None
                                ),
                                "plan_history_available": False,
                            }
                    except Exception:
                        results[i]["explain_tree"] = {"plan": "", "synthetic": True,
                                                      "note": "EXPLAIN 불가 — 파라미터화된 digest (PLAN_UNAVAILABLE)"}

            return {
                "top_queries": results,
                "count": len(results),
                "window": window_meta,
                # digest 통계는 조사 구간이 아니라 테이블 생성/TRUNCATE 이후 누적이다
                "window_note": "누적값(digest 테이블 리셋 이후). 조사 구간에 부하를 만든 SQL 근거로 쓰려면 "
                               "get_window_top_sql 사용",
                "tail_latency_status": tail_latency_status,
                "tail_latency_note": (
                    "p95/p99/p999 는 digest 누적 분위수다(서버 기동 이후). 구간 비교에는 "
                    "두 시점 샘플이 필요하다."
                    if tail_latency_status == "OK" else
                    "QUANTILE_*/MAX_TIMER_WAIT 미지원 또는 조회 실패 — 꼬리 지연 결측이며 "
                    "'꼬리 지연 없음'이 아니다"
                ),
            }
    finally:
        conn.close()


_LOCK_WAIT_ROW_CAP = 20


def _lock_target_identity(target) -> tuple:
    t = target or {}
    return (t.get("db_identifier"), _mdl_engine_family(t.get("engine")))


def _lock_details_blocked(status: str, reason: str, note: str, verification: dict) -> dict:
    # error 키를 둬야 공통 어댑터(_result)가 이 응답을 '락 대기 0건' 이 아닌 ERROR 로 본다.
    return {
        "lock_waits": [], "count": 0, "status": status, "reason": reason,
        "error": reason, "truncated": None, "row_cap": _LOCK_WAIT_ROW_CAP,
        "observed_at": None, "target_verification": verification,
        "note": note + " 빈 목록을 '락 대기 없음' 으로 해석하지 말 것.",
    }


@tool
def get_locking_details() -> dict:
    """현재 InnoDB Lock Wait 상황을 조회합니다 (MySQL 8.0+ data_locks/data_lock_waits).

    MySQL 계열 엔진으로 결속된 대상에서만 조회하고, 조회 후 결속이 바뀌면 결과를 버린다.
    최대 20행이며 LIMIT 21 로 절단 여부(truncated)를 판정한다. 대기 쌍 표는 여러 뷰를 읽는
    비원자 스냅샷이다.
    """
    target_before = _mdl_current_target()
    engine_before = _mdl_check_bound_engine(target_before)
    if not engine_before["allowed"]:
        return _lock_details_blocked(
            MDL_STATUS_TARGET_UNVERIFIED, engine_before["reason"],
            "진단 대상 엔진이 MySQL 계열로 확인되지 않아 조회하지 않았다.",
            {"before": engine_before, "after": None})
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
                    bt.trx_rows_locked AS blocking_rows_locked,
                    bt.trx_rows_modified AS blocking_rows_modified,
                    bp.USER AS blocking_user,
                    bp.HOST AS blocking_host,
                    bp.DB AS blocking_db,
                    bp.COMMAND AS blocking_command,
                    bp.TIME AS blocking_time_sec,
                    LEFT(bp.INFO, 1024) AS blocking_info,
                    wt.trx_state AS waiting_trx_state,
                    wt.trx_query AS waiting_query,
                    wt.trx_mysql_thread_id AS waiting_thread_id,
                    TIMESTAMPDIFF(SECOND, bt.trx_started, NOW()) AS blocking_duration_sec,
                    NOW(6) AS observed_at
                FROM performance_schema.data_lock_waits w
                JOIN performance_schema.data_locks rl
                    ON rl.ENGINE = w.ENGINE
                    AND rl.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
                JOIN performance_schema.data_locks bl
                    ON bl.ENGINE = w.ENGINE
                    AND bl.ENGINE_LOCK_ID = w.BLOCKING_ENGINE_LOCK_ID
                LEFT JOIN information_schema.INNODB_TRX bt
                    ON bt.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
                LEFT JOIN information_schema.INNODB_TRX wt
                    ON wt.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
                LEFT JOIN information_schema.PROCESSLIST bp
                    ON bp.ID = bt.trx_mysql_thread_id
                ORDER BY bt.trx_started IS NULL, bt.trx_started,
                         w.BLOCKING_ENGINE_TRANSACTION_ID, w.REQUESTING_ENGINE_TRANSACTION_ID
                LIMIT %s
            """, (_LOCK_WAIT_ROW_CAP + 1,))
            results = list(cursor.fetchall())
            # performance_schema 가 꺼진 DB (Aurora MySQL 의 기본값) 에서는 위 표들이 늘 비어 있다: "대기 쌍 0건" 이
            # "막는 세션이 없다" 는 뜻이 아님을 결과에 적는다
            cursor.execute("SELECT @@performance_schema AS ps")
            _ps = cursor.fetchone()
            ps_enabled = str((_ps.get("ps") if isinstance(_ps, dict) else (_ps[0] if _ps else 1))) not in ("0", "OFF", "False")
    finally:
        conn.close()

    target_after = _mdl_current_target()
    engine_after = _mdl_check_bound_engine(target_after)
    verification = {"before": engine_before, "after": engine_after}
    if (not engine_after["allowed"]
            or _lock_target_identity(target_before) != _lock_target_identity(target_after)):
        return _lock_details_blocked(
            MDL_STATUS_TARGET_CHANGED, "TARGET_CHANGED_DURING_COLLECTION",
            "조회 중 결속 대상/엔진이 바뀌어 다른 대상의 근거가 섞이지 않도록 결과를 버렸다.",
            verification)

    truncated = len(results) > _LOCK_WAIT_ROW_CAP
    results = results[:_LOCK_WAIT_ROW_CAP]
    observed_at = results[0].get("observed_at") if results else None
    return {
        "lock_waits": results,
        "count": len(results),
        "truncated": truncated,
        "row_cap": _LOCK_WAIT_ROW_CAP,
        "total_lock_waits": None if truncated else len(results),
        "observed_at": observed_at,
        "observed_at_source": "server NOW(6)" if results else None,
        "observed_at_client_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "snapshot_atomic": False,
        "performance_schema_enabled": ps_enabled,
        **({} if ps_enabled else {"limitation": (
            "이 DB 는 performance_schema 가 꺼져 있어 data_lock_waits · data_locks 가 비어 있다. lock_waits 가 0건이어도 "
            "막는 세션이 없다는 근거가 되지 못한다. 잠금을 기다리는 트랜잭션(trx_state='LOCK WAIT')과 행 잠금을 쥔 채 열려 "
            "있는 트랜잭션은 information_schema.INNODB_TRX 로 확인한다.")}),
        "target": {"db_identifier": (target_after or {}).get("db_identifier"),
                   "engine": engine_after["bound_engine"],
                   "engine_family": engine_after["engine_family"]},
        "target_verification": verification,
        "note": ("가장 오래된 blocker 트랜잭션 순 최대 {cap}행. truncated=True 이면 실제 대기 쌍이 더 "
                 "있으며 count 는 전체가 아니다. data_lock_waits·data_locks·INNODB_TRX 를 한 문장에서 "
                 "읽지만 원자 스냅샷이 아니어서 그 사이 끝난 대기는 빠지거나 trx 컬럼이 NULL 일 수 있다."
                 ).format(cap=_LOCK_WAIT_ROW_CAP),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Metadata Lock(MDL) 보유자·대기자 (읽기 전용, bounded 40건)
#
# get_locking_details 는 InnoDB 행 잠금(data_locks)만 본다. MDL 은 그 표에 나타나지 않으므로
# "행 잠금 블로커 없음"은 MDL 보유자 부재의 근거가 될 수 없다. MDL 대기는
# performance_schema.metadata_locks 로만 보이고, 보유자는 대개 SQL 을 실행 중이 아닌
# (PROCESSLIST_INFO 가 NULL 인) 열린 트랜잭션이라 INNODB_TRX 의 시작 시각을 함께 읽는다.
# ─────────────────────────────────────────────────────────────────────────────
_MDL_ROW_LIMIT = 40
_MDL_SQL_CHARS = 200
# PENDING 으로 요청되면 뒤의 SHARED 요청까지 막는 배타 계열 락
_MDL_EXCLUSIVE_TYPES = ("EXCLUSIVE", "SHARED_NO_READ_WRITE", "SHARED_UPGRADABLE")

_MDL_DETAIL_SQL = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  ml.OBJECT_TYPE AS object_type,
  ml.OBJECT_SCHEMA AS object_schema,
  ml.OBJECT_NAME AS object_name,
  ml.LOCK_TYPE AS lock_type,
  ml.LOCK_STATUS AS lock_status,
  ml.LOCK_DURATION AS lock_duration,
  t.PROCESSLIST_ID AS conn_id,
  t.PROCESSLIST_USER AS conn_user,
  t.PROCESSLIST_HOST AS conn_host,
  t.PROCESSLIST_COMMAND AS conn_command,
  t.PROCESSLIST_STATE AS conn_state,
  t.PROCESSLIST_TIME AS conn_seconds,
  LEFT(t.PROCESSLIST_INFO, 400) AS observed_sql,
  trx.trx_id AS trx_id,
  trx.trx_state AS trx_state,
  trx.trx_started AS trx_started,
  TIMESTAMPDIFF(SECOND, trx.trx_started, NOW()) AS trx_age_seconds
FROM performance_schema.metadata_locks ml
LEFT JOIN performance_schema.threads t ON t.THREAD_ID = ml.OWNER_THREAD_ID
LEFT JOIN information_schema.INNODB_TRX trx ON trx.trx_mysql_thread_id = t.PROCESSLIST_ID
WHERE ml.OBJECT_TYPE = 'TABLE'
  AND EXISTS (
    SELECT 1 FROM performance_schema.metadata_locks p
     WHERE p.LOCK_STATUS = 'PENDING'
       AND p.OBJECT_TYPE = ml.OBJECT_TYPE
       AND COALESCE(p.OBJECT_SCHEMA, '') = COALESCE(ml.OBJECT_SCHEMA, '')
       AND COALESCE(p.OBJECT_NAME, '') = COALESCE(ml.OBJECT_NAME, '')
  )
  {scope}
ORDER BY ml.LOCK_STATUS ASC, trx_age_seconds DESC, t.PROCESSLIST_TIME DESC
LIMIT {limit}
"""


def _mask_mdl_sql(sql):
    """SQL 리터럴 마스킹 (fail-closed). PG 도구의 마스커를 재사용하고, 못 쓰면 원문 대신 가린다."""
    if sql is None:
        return None
    try:
        try:
            from tools.db_diagnostic_tools import _mask_sql_literals
        except ImportError:  # tools/ 를 sys.path 에 직접 둔 실행 환경
            from db_diagnostic_tools import _mask_sql_literals
    except Exception:  # noqa: BLE001
        return "REDACTED: masking_unavailable"
    return _mask_sql_literals(sql, _MDL_SQL_CHARS)


def classify_mdl_rows(rows) -> dict:
    """
    MDL 행을 역할별로 나눈다.

    DDL 세션은 SHARED_UPGRADABLE(GRANTED) 과 EXCLUSIVE(PENDING) 을 함께 가지므로,
    먼저 '배타 계열을 PENDING 으로 요청한 연결'을 중간 DDL 로 확정한 뒤 나머지
    GRANTED SHARED 보유자를 root 후보로 본다. 순서를 바꾸면 DDL 자신이 root 로 오분류된다.
    """
    pending_exclusive_conns = set()
    for row in rows:
        status = str(row.get("lock_status") or "").upper()
        ltype = str(row.get("lock_type") or "").upper()
        if status == "PENDING" and ltype in _MDL_EXCLUSIVE_TYPES:
            pending_exclusive_conns.add(row.get("conn_id"))

    roles = {"root_holder_candidates": [], "pending_ddl": [], "queued_waiters": [], "other": []}
    for row in rows:
        status = str(row.get("lock_status") or "").upper()
        ltype = str(row.get("lock_type") or "").upper()
        conn_id = row.get("conn_id")
        if conn_id in pending_exclusive_conns:
            roles["pending_ddl"].append(row)
        elif status == "GRANTED" and ltype.startswith("SHARED"):
            roles["root_holder_candidates"].append(row)
        elif status == "PENDING":
            roles["queued_waiters"].append(row)
        else:
            roles["other"].append(row)
    return roles


def _mdl_project(row: dict) -> dict:
    out = {}
    for key, value in dict(row).items():
        if key == "observed_sql":
            out[key] = _mask_mdl_sql(value)
        elif value is None or isinstance(value, (str, int, float, bool)):
            out[key] = value
        else:
            out[key] = str(value)  # datetime/Decimal → 문자열
    return out


def _mdl_summary(roles: dict) -> dict:
    def conns(items):
        return sorted({r.get("conn_id") for r in items if r.get("conn_id") is not None})

    holders = roles["root_holder_candidates"]
    oldest = max(holders, key=lambda r: (r.get("trx_age_seconds") or 0, r.get("conn_seconds") or 0), default=None)
    if holders and roles["pending_ddl"]:
        shape = "holder_ddl_queue"
        note = ("GRANTED SHARED 보유자 → 배타 MDL 을 기다리는 DDL → 그 뒤에 줄 선 요청 순서의 대기열. "
                "큐를 유지하는 쪽은 보유자이며, DDL 만 중단하면 큐는 비지만 보유는 남아 재발한다.")
    elif roles["pending_ddl"]:
        shape = "ddl_waiting_unknown_holder"
        note = "배타 MDL 을 기다리는 DDL 은 보이지만 이 표본에서 SHARED 보유자를 찾지 못했다. 보유자 부재의 증거는 아니다."
    elif roles["queued_waiters"]:
        shape = "waiters_only"
        note = "대기 요청만 보인다. 보유자/DDL 은 이 표본에 없었다 — 스냅샷 시점 차이일 수 있다."
    else:
        shape = "no_pending_in_sample"
        note = "이 시점 표본에 PENDING MDL 이 없다. 정상 확정이 아니라 '지금 관측되지 않음'이다."
    return {
        "queue_shape": shape,
        "root_holder_candidate_conn_ids": conns(holders),
        "pending_ddl_conn_ids": conns(roles["pending_ddl"]),
        "queued_waiter_count": len(roles["queued_waiters"]),
        "oldest_holder": ({k: oldest.get(k) for k in ("conn_id", "conn_user", "conn_host", "conn_command",
                                                       "trx_started", "trx_age_seconds", "object_schema",
                                                       "object_name", "lock_type")} if oldest else None),
        "note": note,
        "limitations": [
            "스냅샷 1회 관측이다. 반복 부하에서는 보유 세션이 바뀌며 재발하므로, 보유자 시작 시각이 지표 onset 보다 "
            "늦다는 사실만으로 MDL 원인을 기각하지 않는다(같은 계정·호스트·대상 객체로 패턴을 본다).",
            "보유자가 idle 이면 observed_sql 이 비고, 트랜잭션을 연 SQL 은 여기서 복원되지 않는다.",
        ],
    }


@tool
def get_metadata_lock_detail(object_schema: str = "", object_name: str = "") -> dict:
    """Metadata Lock(MDL) 대기열의 보유자·DDL·대기자를 조회합니다 (performance_schema.metadata_locks, 읽기 전용, 최대 40건).

    metadata lock pending 이 이상일 때 원인 확인용. get_mysql_locking_details(data_locks)는 MDL 을 보여주지 않으므로
    MDL 가설을 그 결과로 반증하지 않는다. 각 연결의 열린 트랜잭션 시작 시각(trx_started)도 함께 준다.

    Args:
        object_schema: 특정 스키마로 좁힐 때 (선택)
        object_name: 특정 테이블로 좁힐 때 (선택)

    Returns:
        dict: status / roles(root_holder_candidates, pending_ddl, queued_waiters) / summary(queue_shape, oldest_holder).
              조회 실패·권한 부족은 status 로 보고하며 '보유자 없음'으로 치환하지 않는다.
    """
    scope, params = "", []
    try:
        if object_schema:
            validate_identifier(object_schema)
            scope += " AND ml.OBJECT_SCHEMA = %s"
            params.append(object_schema)
        if object_name:
            validate_identifier(object_name)
            scope += " AND ml.OBJECT_NAME = %s"
            params.append(object_name)
    except ValueError as e:
        return {"status": "INVALID_ARGUMENT", "error": str(e)[:200]}
    sql = _fill_sql_template(_MDL_DETAIL_SQL, scope=scope, limit=_MDL_ROW_LIMIT)

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:  # noqa: BLE001 — '보유자 없음'으로 오인되지 않게 상태로 반환
        return {"status": "ERROR", "error_type": type(e).__name__,
                "note": "DB 연결 실패 — MDL 보유자가 없다는 뜻이 아니다"}
    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute(sql, params) if params else cursor.execute(sql)
                rows = cursor.fetchall() or []
            except Exception as e:  # noqa: BLE001
                return {"status": _permission_status(e), "error_type": type(e).__name__,
                        "note": "metadata_locks 조회 실패 — MDL 보유자가 없다는 뜻이 아니다. "
                                "performance_schema 계측(wait/lock/metadata/sql/mdl)이 꺼져 있으면 행이 비어 보일 수 있다"}
    finally:
        conn.close()

    projected = [_mdl_project(r) for r in rows]
    roles = classify_mdl_rows(projected)
    return {
        "status": "OK",
        "scope": {"object_schema": object_schema or None, "object_name": object_name or None},
        "row_count": len(projected),
        "truncated": len(projected) >= _MDL_ROW_LIMIT,
        "roles": roles,
        "summary": _mdl_summary(roles),
    }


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
                    'Innodb_buffer_pool_wait_free', 'Innodb_buffer_pool_pages_flushed',
                    'Innodb_rows_read', 'Innodb_rows_inserted', 'Innodb_rows_updated', 'Innodb_rows_deleted',
                    'Innodb_row_lock_waits', 'Innodb_row_lock_time_avg',
                    'Innodb_row_lock_time_max', 'Innodb_row_lock_current_waits',
                    'Innodb_data_reads', 'Innodb_data_writes', 'Innodb_data_fsyncs',
                    'Innodb_data_read', 'Innodb_data_written',
                    'Innodb_os_log_written', 'Innodb_os_log_fsyncs',
                    'Innodb_log_waits', 'Innodb_log_writes', 'Innodb_log_write_requests',
                    'Threads_connected', 'Threads_running', 'Questions', 'Slow_queries',
                    'Max_used_connections', 'Aborted_connects', 'Aborted_clients',
                    'Connection_errors_max_connections'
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
                    # [completeness-20261025 MY-034] free page 대기는 buffer pool 압박이
                    #   실제 지연으로 번졌음을 보여주는 유일한 카운터다(hit ratio 로는 안 보인다).
                    "wait_free": status.get("Innodb_buffer_pool_wait_free"),
                    "pages_flushed": status.get("Innodb_buffer_pool_pages_flushed"),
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
                    "row_lock_time_max_ms": status.get("Innodb_row_lock_time_max"),
                    "row_lock_current_waits": status.get("Innodb_row_lock_current_waits"),
                },
                # [completeness-20261025 MY-035/036/037/038] I/O 횟수·바이트는 같은
                #   global_status 조회에 포함되므로 추가 부하가 없다. 누적값이며 rate 가
                #   아니다 — 구간 비율은 두 시점 차이로만 계산해야 한다.
                "io": {
                    "data_reads": status.get("Innodb_data_reads"),
                    "data_writes": status.get("Innodb_data_writes"),
                    "data_fsyncs": status.get("Innodb_data_fsyncs"),
                    "data_read_bytes": status.get("Innodb_data_read"),
                    "data_written_bytes": status.get("Innodb_data_written"),
                    "cumulative_since_server_start": True,
                },
                # [completeness-20261025 MY-033/039] redo 압박. log_waits>0 은 로그 버퍼가
                #   작아 쓰기가 대기했다는 직접 증거다.
                "redo_log": {
                    "os_log_written_bytes": status.get("Innodb_os_log_written"),
                    "os_log_fsyncs": status.get("Innodb_os_log_fsyncs"),
                    "log_waits": status.get("Innodb_log_waits"),
                    "log_writes": status.get("Innodb_log_writes"),
                    "log_write_requests": status.get("Innodb_log_write_requests"),
                    "cumulative_since_server_start": True,
                },
                "connections": {
                    "threads_connected": status.get("Threads_connected"),
                    "threads_running": status.get("Threads_running"),
                    # [completeness-20261025 MY-001] 현재값만으로는 연결 포화 이력과
                    #   연결 실패를 구분할 수 없다.
                    "max_used_connections": status.get("Max_used_connections"),
                    "aborted_connects": status.get("Aborted_connects"),
                    "aborted_clients": status.get("Aborted_clients"),
                    "connection_errors_max_connections": status.get(
                        "Connection_errors_max_connections"),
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
    `purge_blocker_determination` 은 설계상 **항상 NOT_DETERMINED** 이므로 반증 근거가 아닙니다.
    가능성 판단은 `summary.blocker_assessment.status`(LIKELY / NOT_LIKELY_IN_SAMPLE / NOT_ASSESSED)를 쓰십시오.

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
    validation = _validate_flags(
        {"include_statement_history": include_statement_history,
         "include_innodb_status": include_innodb_status})
    if validation["rejected"]:
        return _rejected_inputs(validation, "candidates")
    include_statement_history = validation["flags"]["include_statement_history"]
    include_innodb_status = validation["flags"]["include_innodb_status"]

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


# ---- residual 복구 병합 (add-only, 기존 정의 미변경) ----

import math

import re

import threading

try:
    from tools import mysql_session_activity as session_activity
except ImportError:
    import mysql_session_activity as session_activity

try:
    from tools import mysql_collection_completeness as completeness
except ImportError:
    import mysql_collection_completeness as completeness

try:
    from tools import mysql_mdl_detail as mdl_detail
except ImportError:
    import mysql_mdl_detail as mdl_detail

def _failed_collection(status: str, error: Exception, payload_key: str,
                       note: str) -> dict:
    """수집 실패를 '정상 결과'와 구별되는 형태로 반환한다(원문 메시지 비노출)."""
    return {
        "status": status,
        "error_type": type(error).__name__,
        payload_key: [],
        "note": note,
    }

_INPUT_INT_ABS_MAX = 10 ** 9

_TRUE_WORDS = {"true", "yes", "y", "on", "1"}

_FALSE_WORDS = {"false", "no", "n", "off", "0"}

def _coerce_int_arg(value, name: str, errors: list):
    """정수 인자 변환. bool / 비유한 / 소수 / 숫자아닌 문자열은 거부한다."""
    if isinstance(value, bool):
        errors.append(f"{name}: bool 은 정수 인자로 받지 않는다")
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            errors.append(f"{name}: 정수가 아닌 실수({value!r})")
            return None
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        number = int(value.strip())
    elif value is None:
        errors.append(f"{name}: 값이 없다(None)")
        return None
    else:
        errors.append(f"{name}: 정수로 해석할 수 없다({type(value).__name__})")
        return None
    if abs(number) > _INPUT_INT_ABS_MAX:
        errors.append(f"{name}: 허용 범위를 벗어난 크기({number})")
        return None
    return number

def _coerce_bool_arg(value, name: str, errors: list):
    """불린 인자 변환. truthiness 로 넘기지 않는다 — 'false' 는 False 다."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
    errors.append(f"{name}: 불린으로 해석할 수 없다({value!r})")
    return None

def _validate_scan_inputs(limit, min_duration_seconds, limit_cap: int,
                          flags: dict = None) -> dict:
    """스캔 범위 인자를 연결 전에 검증한다.

    limit 은 범위를 벗어나면 안전한 방향으로만 조정하고(기록 남김),
    min_duration_seconds 는 음수/비정수면 거부한다 — 0 으로 되돌리면 하한이
    사라져 스캔 대상이 넓어지기 때문이다.
    """
    errors: list = []
    clamped: list = []
    parsed_limit = _coerce_int_arg(limit, "limit", errors)
    parsed_duration = _coerce_int_arg(min_duration_seconds, "min_duration_seconds",
                                      errors)
    if parsed_duration is not None and parsed_duration < 0:
        errors.append("min_duration_seconds: 음수는 허용하지 않는다"
                      " (0 으로 보정하면 스캔 하한이 사라진다)")
        parsed_duration = None
    resolved_flags = {}
    for name, raw in (flags or {}).items():
        value = _coerce_bool_arg(raw, name, errors)
        if value is not None:
            resolved_flags[name] = value
    if parsed_limit is not None:
        if parsed_limit < 1:
            clamped.append(f"limit {parsed_limit} -> 1")
            parsed_limit = 1
        elif parsed_limit > limit_cap:
            clamped.append(f"limit {parsed_limit} -> {limit_cap}")
            parsed_limit = limit_cap
    return {
        "rejected": bool(errors),
        "errors": errors,
        "clamped": clamped,
        "limit": parsed_limit,
        "min_duration_seconds": parsed_duration,
        "flags": resolved_flags,
        "limit_cap": limit_cap,
    }

def _validate_flags(flags: dict) -> dict:
    """불린 플래그만 검증한다(연결 전). truthiness 로 뒤집히지 않게 한다."""
    errors: list = []
    resolved = {}
    for name, raw in flags.items():
        value = _coerce_bool_arg(raw, name, errors)
        if value is not None:
            resolved[name] = value
    return {"rejected": bool(errors), "errors": errors, "clamped": [],
            "flags": resolved}

def _validate_percent_arg(value, name: str, flags: dict = None) -> dict:
    """백분율 인자 검증. bool/NaN/Inf/숫자아님은 기본값으로 되돌리지 않고 거부한다.

    조용히 기본값(예: 70.0)으로 바꾸면 호출자가 요청한 임계와 다른 기준으로
    '위험 없음'을 보고하게 된다.
    """
    errors: list = []
    clamped: list = []
    number = None
    if isinstance(value, bool):
        errors.append(f"{name}: bool 은 백분율 인자로 받지 않는다")
    elif isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            errors.append(f"{name}: 숫자로 해석할 수 없다({value!r})")
    else:
        errors.append(f"{name}: 숫자가 아니다({type(value).__name__})")
    if number is not None and not math.isfinite(number):
        errors.append(f"{name}: 유한한 값이 아니다({value!r})")
        number = None
    if number is not None:
        if number < 0.0:
            clamped.append(f"{name} {number} -> 0.0")
            number = 0.0
        elif number > 100.0:
            clamped.append(f"{name} {number} -> 100.0")
            number = 100.0
    resolved = _validate_flags(flags or {})
    errors.extend(resolved["errors"])
    return {"rejected": bool(errors), "errors": errors, "clamped": clamped,
            name: number, "flags": resolved["flags"]}

def _rejected_inputs(validation: dict, payload_key: str) -> dict:
    """인자 거부. DB 에 연결하지 않았으므로 '수집 결과 없음'과 구별해 알린다."""
    return {
        "status": purge_evidence.STATUS_ERROR,
        "error_type": "InvalidArgument",
        payload_key: [],
        "input_validation": validation,
        "note": ("인자 검증 실패로 수집을 시작하지 않았다(DB 연결 없음) — "
                 "'활동 없음'이 아니다. " + "; ".join(validation["errors"])),
    }

@tool
def get_mysql_session_activity(
    include_waits: bool = True,
    include_memory: bool = False,
    min_duration_seconds: int = 0,
    limit: int = 50,
) -> dict:
    """세션별 상태·실행 중 SQL·진행 중 대기를 1회 샘플로 수집합니다 (읽기 전용).

    왜 필요한가: 기존 수집은 Threads_connected/Threads_running 같은 인스턴스
    합계만 제공하므로 "누가 무엇을 기다리는지"를 판정할 수 없습니다. 이 도구는
    performance_schema.threads + events_statements_current + innodb_trx 를
    조인해 세션 단위 판정 근거를 제공합니다.

    Args:
        include_waits: events_waits_current 로 진행 중 대기를 함께 조회합니다(기본 True).
        include_memory: 스레드별 메모리 요약을 추가 조회합니다(기본 False — memory/%
            계측이 일부만 켜져 있어 합계가 전체 사용량이 아니며, 조회 1건이 더 듭니다).
        min_duration_seconds: PROCESSLIST_TIME 하한(초). 0 이면 전체.
        limit: 보고 상한(1..50).

    Returns:
        dict: instrumentation(해석 가능 여부) + sessions + truncated.
              계측이 꺼져 있으면 statement/wait 결과는 NOT_INSTRUMENTED 로 표시되며,
              빈 결과를 '대기 없음'으로 해석하지 않습니다.
    """
    validation = _validate_scan_inputs(
        limit, min_duration_seconds, session_activity.SESSION_REPORT_LIMIT,
        flags={"include_waits": include_waits, "include_memory": include_memory})
    if validation["rejected"]:
        return _rejected_inputs(validation, "sessions")
    report_limit = validation["limit"]
    min_duration = validation["min_duration_seconds"]
    include_waits = validation["flags"]["include_waits"]
    include_memory = validation["flags"]["include_memory"]

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "sessions",
            "DB 연결 실패 — '활동 없음'이 아니다")

    try:
        with conn.cursor() as cursor:
            instrumentation = None
            try:
                cursor.execute(session_activity.build_instrumentation_probe_query())
                instrumentation = session_activity.normalize_instrumentation(cursor.fetchall())
            except Exception:
                instrumentation = session_activity.normalize_instrumentation(None)

            try:
                cursor.execute(session_activity.build_session_activity_query(),
                               (min_duration, report_limit + 1))
                rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "sessions",
                    "세션 조회 실패 — '활동 없음'이 아니다")

            thread_ids = [r.get("ps_thread_id") for r in rows[:report_limit]
                          if r.get("ps_thread_id") is not None]

            # 요청했는데 대상 스레드가 없으면 '실패'가 아니라 '조회 대상 없음'이다.
            # 그 경우 요청 플래그를 내려 normalize 가 OK 로 오판하지 않게 한다.
            waits_requested = bool(include_waits) and bool(thread_ids)
            memory_requested = bool(include_memory) and bool(thread_ids)

            wait_rows = None
            if include_waits and thread_ids:
                try:
                    cursor.execute(session_activity.build_session_wait_query(len(thread_ids)),
                                   tuple(thread_ids))
                    wait_rows = cursor.fetchall()
                except Exception:
                    wait_rows = None

            memory_rows = None
            if include_memory and thread_ids:
                try:
                    cursor.execute(session_activity.build_session_memory_query(len(thread_ids)),
                                   tuple(thread_ids))
                    memory_rows = cursor.fetchall()
                except Exception:
                    memory_rows = None

            result = session_activity.normalize_sessions(
                rows, instrumentation, wait_rows, memory_rows,
                report_limit=report_limit,
                waits_requested=waits_requested,
                memory_requested=memory_requested)
            result["waits_requested"] = waits_requested
            result["memory_requested"] = memory_requested
            result["input_validation"] = validation
            return result
    finally:
        conn.close()

@tool
def get_mysql_statement_latency_histogram(schema_name: str = "", digest: str = "", include_raw_buckets: bool = False) -> dict:
    """문장 지연 분포(p50/p95/p99/p99.9)를 히스토그램에서 유도합니다 (읽기 전용).

    왜 필요한가: digest 평균/합계는 꼬리 지연을 숨깁니다. 평균이 정상인데 일부
    호출만 느린 상황은 분위수 없이는 판정할 수 없습니다.

    Args:
        schema_name: digest 범위 조회 시 스키마 이름. digest 와 함께 지정합니다.
        digest: 특정 digest 의 분포를 볼 때 지정합니다. 비우면 인스턴스 전체.
        include_raw_buckets: [overhaul-20261025] True 면 raw bucket count 와 서버
            Uptime 을 함께 반환한다(opt-in, 추가 쿼리 1건: Uptime). 두 시점 스냅샷을
            compare_histogram_window() 에 넘겨 구간(window) 분포를 안전하게 산출하는
            용도이며, percentiles 를 직접 빼서 구간을 만들면 안 된다(비injective).

    Returns:
        dict: percentiles(버킷 상한) + total_samples. 값은 '이 값 이하'의 상한이며
              정확한 분위수가 아닙니다. 서버 기동 이후 누적입니다.
    """
    scope = "GLOBAL"
    params: tuple = ()
    if digest:
        if not schema_name:
            return {
                "status": purge_evidence.STATUS_NOT_SUPPORTED,
                "percentiles": {},
                "note": "digest 범위 조회에는 schema_name 이 필요하다(비교 키가 (SCHEMA_NAME, DIGEST))",
            }
        try:
            completeness.validate_scope_identifier(schema_name, "schema_name")
        except ValueError as e:
            return {"status": purge_evidence.STATUS_ERROR, "percentiles": {},
                    "error_type": type(e).__name__,
                    "note": "schema_name 형식 거부 — 조회하지 않았다"}
        scope = "DIGEST"
        params = (schema_name, digest)

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "percentiles",
            "DB 연결 실패 — '지연 없음'이 아니다")

    try:
        with conn.cursor() as cursor:
            query = (completeness.build_digest_latency_histogram_query()
                     if scope == "DIGEST"
                     else completeness.build_statement_latency_histogram_query())
            try:
                cursor.execute(query, params)
                rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "percentiles",
                    "히스토그램 조회 실패 — events_statements_histogram_* 미지원/미계측 가능")

            result = completeness.derive_latency_percentiles(
                rows, include_raw_buckets=include_raw_buckets)
            result["scope"] = scope
            result["schema_name"] = schema_name or None
            result["digest"] = digest or None
            if include_raw_buckets:
                # 추가 쿼리 1건(opt-in): 재시작/다른서버 판단에 필요한 Uptime+server_uuid.
                # [lead-counterexample 긴급수정 20261025] Uptime 단독으로는 동일 서버/
                # 재시작 없음을 증명 못한다 — server_uuid 를 함께 반환해 호출자(
                # compare_histogram_window)가 identity 검증을 수행하게 한다.
                try:
                    cursor.execute(completeness.build_server_identity_query())
                    id_row = cursor.fetchone() or {}
                    result["uptime_seconds"] = id_row.get("uptime_seconds")
                    result["server_uuid"] = id_row.get("server_uuid")
                except Exception:
                    result["uptime_seconds"] = None
                    result["server_uuid"] = None
                import time as _time
                result["observed_epoch"] = _time.time()
            return result
    finally:
        conn.close()

@tool
def get_mysql_setup_actor_instrumentation() -> dict:
    """performance_schema.setup_actors 규칙과 현재 미계측 스레드를 대조합니다 (읽기 전용).

    왜 필요한가: 기존 계측 probe(get_mysql_session_activity 의 집계 비율)는 "전체 중
    몇 %가 INSTRUMENTED=YES" 까지만 알려준다. coverage_state 가 PARTIAL/NONE 일 때
    원인이 (a) setup_instruments 전역 OFF (b) setup_consumers OFF (c) setup_actors
    규칙에 의한 특정 host/user 배제 중 어느 것인지 이 경로 없이는 구분할 수 없다.
    이 도구는 (c)를 설명하되, setup_actors 는 "새로 연결되는" 스레드의 초기값만
    결정하므로(29.12.5) 이미 연결된 스레드에 그 당시 어떤 규칙이 적용됐는지는
    사후 재구성이 불가하다 — 반환값은 **현재 규칙 기준 probable 설명**이다.

    [lead-counterexample 긴급수정 20261025] 공식 문서(docs.oracle.com/cd/E17952_01/
    mysql-8.0-en/performance-schema-setup-actors-table.html) 기준으로 "매칭 없음"
    의 의미를 정정: INSTRUMENTED/HISTORY 모두 NO(미계측)이다. "모든 신규 연결이
    기본 계측된다"는 이전 설명은 틀렸다(초기 기본 '%'/'%' 규칙이 남아있을 때만
    참인 특수케이스였다).

    Returns:
        dict: setup_actors 규칙 목록 요약 + 현재 INSTRUMENTED='NO' 스레드별 가장
              근접한 규칙 매칭(매칭 없음=공식 문서 기준 미계측, '기본 계측'이 아님).
              user/host 미확인(None) 스레드는 identity_unknown=True 로 별도 표시되며
              '%' 와일드카드 매칭과 구분된다. ROLE 컬럼은 매칭에 쓰지 않는다(공식
              문서 기준 미사용). 조회 쿼리는 모두 명시적 LIMIT 로 상한이 걸려있다.
    """
    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "explained",
            "DB 연결 실패 — 설명 불가")

    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute(completeness.build_setup_actors_query())
                actor_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "explained",
                    "setup_actors 조회 실패")

            try:
                cursor.execute(completeness.build_uninstrumented_thread_detail_query())
                thread_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "explained",
                    "미계측 스레드 상세 조회 실패")

            return completeness.explain_uninstrumented_threads(actor_rows, thread_rows)
    finally:
        conn.close()

@tool
def get_mysql_replication_status() -> dict:
    """복제 적용 지연·워커 상태·GTID 요약을 수집합니다 (읽기 전용).

    왜 필요한가: Seconds_Behind_Source 는 단일 값이고 다중 워커에서는 오해를
    낳습니다. 워커별 적용 상태와 원본 커밋 시각 기준 지연이 있어야 '지연이 적용
    병목인지, 수신 중단인지, 의도된 지연 복제인지'를 구분할 수 있습니다.

    Returns:
        dict: channels(워커별 상태·apply_lag) + gtid 요약.
              Aurora 스토리지 복제 지연은 이 경로로 관측되지 않습니다
              (CloudWatch AuroraReplicaLag).
    """
    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "channels",
            "DB 연결 실패 — '복제 정상'이 아니다")

    try:
        with conn.cursor() as cursor:
            # [overhaul-20261025 격리수정] worker 조회 실패 시 즉시 return 하지 않는다.
            # 이전에는 워커 조회 1건이 실패하면 함수가 바로 종료되어 applier/GTID
            # 조회를 전혀 시도하지 않았다 — 워커 실패와 적용기/수신기 실패가 서로
            # 다른 원인(권한, 워커 테이블 미노출, 수신 중단)인데도 항상 같은
            # '복제 전체 조회 실패'로 뭉개졌다. 세 조회를 서로 독립적으로 시도하고
            # worker_error 플래그로 원인을 구분해 normalize_replication 에 넘긴다.
            worker_rows = None
            worker_error = None
            try:
                cursor.execute(completeness.build_replication_worker_query())
                worker_rows = cursor.fetchall()
            except Exception as e:
                worker_error = e

            applier_rows = None
            try:
                cursor.execute(completeness.build_replication_applier_query())
                applier_rows = cursor.fetchall()
            except Exception:
                applier_rows = None

            gtid_rows = None
            try:
                cursor.execute(completeness.build_gtid_query())
                gtid_rows = cursor.fetchall()
            except Exception:
                gtid_rows = None

            result = completeness.normalize_replication(
                worker_rows, applier_rows, gtid_rows, applier_requested=True,
                worker_error=worker_error)
            if worker_error is not None and applier_rows is None and gtid_rows is None:
                # 세 조회가 모두 실패했을 때만 기존처럼 '복제 정상 아님' 오류로 표면화한다.
                # 하나라도 성공했으면 normalize_replication 의 PARTIAL/채널별 상태로
                # 독립 근거를 보존한다(그냥 버리지 않는다).
                return _failed_collection(
                    _permission_status(worker_error), worker_error, "channels",
                    "복제 워커 조회 실패 — '복제 정상'이 아니다")
            return result
    finally:
        conn.close()

@tool
def get_mysql_autoinc_exhaustion(warn_pct: float = 70.0) -> dict:
    """AUTO_INCREMENT 소진 임박 컬럼을 조회합니다 (읽기 전용).

    왜 필요한가: 소진되면 해당 테이블의 신규 INSERT 가 전면 실패(ERROR 1467)하며,
    기존 수집 경로(exporter/CloudWatch)에는 이 선행 지표가 없습니다.

    Args:
        warn_pct: 위험으로 셀 사용률 하한(기본 70%).

    Returns:
        dict: columns(사용률·남은 값) + at_risk 개수.
              사용률은 '다음 발급 값' 기준의 상한 추정입니다.
    """
    validation = _validate_percent_arg(warn_pct, "warn_pct")
    if validation["rejected"]:
        return _rejected_inputs(validation, "columns")
    threshold = validation["warn_pct"]

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "columns",
            "DB 연결 실패 — '소진 위험 없음'이 아니다")

    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute(completeness.build_autoinc_exhaustion_query(),
                               (completeness.AUTOINC_FETCH_LIMIT,))
                rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "columns",
                    "AUTO_INCREMENT 조회 실패 — '소진 위험 없음'이 아니다")
            result = completeness.normalize_autoinc_exhaustion(
                rows, warn_pct=threshold)
            result["input_validation"] = validation
            return result
    finally:
        conn.close()

@tool
def get_mysql_partition_sizes(schema_name: str, table_name: str = "") -> dict:
    """파티션별 크기와 불균형 신호를 조회합니다 (읽기 전용, 범위 지정 필수).

    왜 필요한가: 테이블 합계 크기로는 '특정 파티션만 비대해져 스캔이 느려지는'
    상황을 판정할 수 없습니다.

    Args:
        schema_name: 조회 대상 스키마(필수). 전체 스캔을 막기 위해 범위를 받습니다.
        table_name: 비우면 해당 스키마 전체 파티션.

    Returns:
        dict: partitions(크기·추정 행 수) + max_to_avg_ratio.
              InnoDB 의 행 수/길이는 추정값입니다.
    """
    try:
        completeness.validate_scope_identifier(schema_name, "schema_name")
        if table_name:
            completeness.validate_scope_identifier(table_name, "table_name")
    except ValueError as e:
        return {"status": purge_evidence.STATUS_ERROR, "partitions": [],
                "error_type": type(e).__name__,
                "note": "스키마/테이블 이름 형식 거부 — 조회하지 않았다"}

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "partitions",
            "DB 연결 실패 — '불균형 없음'이 아니다")

    try:
        with conn.cursor() as cursor:
            scoped_table = table_name or None
            try:
                cursor.execute(completeness.build_partition_size_query(),
                               (schema_name, scoped_table, scoped_table,
                                completeness.PARTITION_FETCH_LIMIT))
                rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "partitions",
                    "파티션 조회 실패 — '파티션 없음'이 아니다")

            result = completeness.normalize_partitions(rows)
            result["schema_name"] = schema_name
            result["table_name"] = scoped_table
            return result
    finally:
        conn.close()

@tool
def get_mysql_table_relations(schema_name: str, table_name: str) -> dict:
    """조치 영향 범위 판정용으로 테이블의 FK 관계와 인덱스를 조회합니다 (읽기 전용).

    왜 필요한가: '이 테이블만 건드리는 조치'인지 판정하려면 들어오는/나가는 FK 와
    CASCADE 규칙을 알아야 합니다. 기존 수집 경로에는 스키마 관계 정보가 없습니다.

    Args:
        schema_name: 대상 스키마(필수).
        table_name: 대상 테이블(필수).

    Returns:
        dict: foreign_keys(방향·CASCADE 규칙) + indexes.
              FK 0 건은 '영향 없음'이 아닙니다(애플리케이션 레벨 참조는 보이지 않음).
    """
    try:
        completeness.validate_scope_identifier(schema_name, "schema_name")
        completeness.validate_scope_identifier(table_name, "table_name")
    except ValueError as e:
        return {"status": purge_evidence.STATUS_ERROR, "foreign_keys": [], "indexes": [],
                "error_type": type(e).__name__,
                "note": "스키마/테이블 이름 형식 거부 — 조회하지 않았다"}

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(
            purge_evidence.STATUS_ERROR, e, "foreign_keys",
            "DB 연결 실패 — '관계 없음'이 아니다")

    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute(completeness.build_table_relations_query(),
                               (schema_name, table_name, schema_name, table_name,
                                schema_name, table_name, completeness.RELATION_FETCH_LIMIT))
                fk_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(
                    _permission_status(e), e, "foreign_keys",
                    "FK 조회 실패 — '관계 없음'이 아니다")

            index_rows = None
            try:
                cursor.execute(completeness.build_table_index_query(),
                               (schema_name, table_name, completeness.RELATION_FETCH_LIMIT))
                index_rows = cursor.fetchall()
            except Exception:
                index_rows = None

            result = completeness.normalize_table_relations(fk_rows, index_rows)
            result["schema_name"] = schema_name
            result["table_name"] = table_name
            return result
    finally:
        conn.close()

_MDL_DETAIL_LAST_RUN: dict = {}
# 같은 프로세스 내 동시 실행 차단(비차단 획득). 분산 락이 아니므로 다중 프로세스/파드
# 동시 실행은 막지 못한다 — 이 한계를 응답의 scope 에 그대로 적는다.
_MDL_DETAIL_RUN_LOCK = threading.Lock()

_MDL_ENGINE_FAMILY = {
    "mysql": "mysql", "aurora-mysql": "mysql", "aurora_mysql": "mysql",
    "rds-mysql": "mysql", "mariadb": "mysql",
}

MDL_STATUS_COOLDOWN = "COOLDOWN"

MDL_STATUS_CONCURRENT = "CONCURRENT_RUN"

MDL_STATUS_TARGET_UNVERIFIED = "TARGET_UNVERIFIED"

MDL_STATUS_TARGET_CHANGED = "TARGET_CHANGED"

MDL_STATUS_TIMEOUT_NOT_ENFORCED = "TIMEOUT_NOT_ENFORCED"

def _mdl_engine_family(engine: str) -> str:
    return _MDL_ENGINE_FAMILY.get((engine or "").strip().lower(), "")

def _mdl_current_target():
    """현재 결속된 사건 대상을 조회한다(지연 해석, fail-closed).

    action_guard.current_target 을 모듈 임포트 시점 의존성으로 만들지 않는다. 심볼이
    없거나 조회가 실패하면 None 을 돌려주고, 호출부는 이를 '대상 미검증' 으로 **거부**
    한다 — 엔진/대상을 모른 채 MySQL 전용 쿼리를 실행하는 경로는 만들지 않는다.
    """
    try:
        import security.action_guard as _ag
    except Exception:
        return None
    fn = getattr(_ag, "current_target", None)
    if fn is None:
        return None
    try:
        return fn()
    except Exception:
        return None

def _mdl_check_bound_engine(target) -> dict:
    """bound target 에 engine 이 실제로 들어있고 MySQL 계열인지 확인한다.

    engine 누락(빈 문자열/None)은 "아마 MySQL" 로 통과시키지 않는다 — MySQL 전용 쿼리를
    엔진 미확인 대상에 쏘지 않기 위해 거부한다(전/후 양쪽에서 같은 검사를 한다).
    """
    if not target:
        return {"allowed": False, "reason": "TARGET_NOT_BOUND",
                "bound_engine": None, "engine_family": None}
    engine = target.get("engine")
    if not (engine or "").strip():
        return {"allowed": False, "reason": "BOUND_ENGINE_MISSING",
                "bound_engine": engine, "engine_family": None}
    family = _mdl_engine_family(engine)
    if family != "mysql":
        return {"allowed": False, "reason": "BOUND_ENGINE_NOT_MYSQL",
                "bound_engine": engine, "engine_family": family or None}
    if not (target.get("db_identifier") or "").strip():
        return {"allowed": False, "reason": "TARGET_MISSING",
                "bound_engine": engine, "engine_family": family}
    return {"allowed": True, "reason": "BOUND_ENGINE_OK",
            "bound_engine": engine, "engine_family": family}

def _mdl_blocked(status: str, reason: str, note: str, **extra) -> dict:
    """수집이 성립하지 않은 응답. locks/pairs 는 비어 있지만 '경합 없음' 이 아니다."""
    payload = {
        "status": status,
        "reason": reason,
        "observed_at": None,
        "snapshot_atomic": False,
        "instrumentation": {"status": mdl_detail.STATUS_NOT_OBSERVED,
                            "instrument": mdl_detail.MDL_INSTRUMENT,
                            "enabled": None, "timed": None,
                            "reason": "수집 전 단계에서 중단 — 계측 상태 미확인"},
        "locks": {"status": status, "locks": [], "returned": 0, "truncated": False,
                  "note": "수집 미수행 — 빈 목록을 '경합 없음' 으로 해석하지 말 것"},
        "pairs": [],
        "pairs_status": status,
        "objects_in_contention": None,
        "other_status_rows": [],
        "other_status_count": None,
        "sys_view": None,
        "evidence_level": mdl_detail.EVIDENCE_UNKNOWN_PARTIAL,
        "blocker_determination": mdl_detail.BLOCKER_NOT_DETERMINED,
        "limitations": ["collection:" + status],
        "partial": True,
        "response_truncated_by_byte_cap": False,
        "note": note,
    }
    payload.update(extra)
    return payload

@tool
def get_mysql_metadata_lock_detail(
    incident_id: str = "",
    requested_target: str = "",
    include_sql: bool = False,
    use_sys_view: bool = True,
) -> dict:
    """MDL(메타데이터 락) 경합의 대기자/보유자 **후보** 쌍을 한 스냅샷에서 조회합니다 (읽기 전용).

    기존 경로는 대기 건수/타입 분포(realtime·standard 수집)와 세션 활동까지만 보여주므로
    "어느 세션이 DDL 을 막고 있는가" 를 사람이 추론해야 했습니다. 이 도구는
    performance_schema.metadata_locks ↔ threads ↔ innodb_trx 를 한 번에 연결해 후보 쌍과
    각 후보의 세션/트랜잭션 identity 를 돌려줍니다.

    확정하지 않는 것: blocker 는 항상 NOT_DETERMINED 입니다. MDL 은 타입 호환성과 **요청
    순서**로 결정되지만 performance_schema 에 대기 큐 순서가 없기 때문입니다. GRANTED 가
    하나 보인다는 사실만으로 그 세션을 원인으로 지목하지 않습니다.

    실행하지 않는 것: KILL / DDL / 설정 변경이 없고, sys.schema_table_lock_waits 의
    sql_kill_* 컬럼은 수집하지 않습니다.

    Args:
        incident_id: 사건 식별자(쿨다운 키). 같은 키의 재수집은 30초 이상 간격만 허용합니다.
            생략하면 "unscoped" 버킷을 공유합니다.
        requested_target: 호출자가 의도한 대상 DB 식별자. 지정하면 현재 바인딩된 대상과
            문자열 동일성을 검사하고, 다르면 조회하지 않습니다.
        include_sql: SQL 본문 포함 여부. 기본 False — 기본 경로는 원문 SQL 을 아예
            조회하지도, 반환하지도 않습니다. True 로 올려도 redact 를 통과한 결과만
            담고 실패 시 원문을 반환하지 않습니다(fail-closed).
        use_sys_view: sys.schema_table_lock_waits 교차 관측 사용 여부(기본 True).
            이 뷰는 OBJECT_TYPE='TABLE' 한정이며 일치해도 blocker 확정이 아닙니다.

    Returns:
        dict: instrumentation / locks / pairs / other_status_rows / sys_view / limitations.
              쿨다운·동시 실행·대상 미검증·타임아웃 미적용·권한 부족·미계측은 모두 별도
              상태 코드로 반환되며 "경합 없음"(빈 성공)으로 치환되지 않습니다.
              응답은 공용 transport 한계(96 KiB)에 맞춰 절단되며, 절단 시
              response_truncated_by_byte_cap=True 가 설정됩니다.
    """
    # (0) 인자 검증 — 연결·락 획득보다 먼저. include_sql 이 truthiness 로 뒤집히면
    #     원문 SQL 컬럼을 조회해버리므로 문자열 플래그를 그대로 신뢰하지 않는다.
    validation = _validate_flags({"include_sql": include_sql,
                                  "use_sys_view": use_sys_view})
    if validation["rejected"]:
        return _rejected_inputs(validation, "locks")
    include_sql = validation["flags"]["include_sql"]
    use_sys_view = validation["flags"]["use_sys_view"]

    # (1) 동시 실행 차단 — 비차단 획득. 대기하지 않고 즉시 거절해 중복 스냅샷을 막는다.
    if not _MDL_DETAIL_RUN_LOCK.acquire(blocking=False):
        return _mdl_blocked(
            MDL_STATUS_CONCURRENT, "ALREADY_RUNNING",
            "같은 프로세스에서 MDL 상세 수집이 이미 진행 중이다. 중복 스냅샷을 만들지 않는다.",
            concurrency={"acquired": False,
                         "scope": "in-process threading.Lock — 분산 락이 아니며 "
                                  "다중 프로세스/파드 동시 실행은 막지 못한다"},
        )
    try:
        # (2) 대상 전(before) 검증 — bound engine 누락은 거부한다.
        target_before = _mdl_current_target()
        engine_before = _mdl_check_bound_engine(target_before)
        bind_check = mdl_detail.check_bind_target(
            requested_target or (target_before or {}).get("db_identifier"),
            (target_before or {}).get("db_identifier"),
        )
        if not engine_before["allowed"] or not bind_check["allowed"]:
            return _mdl_blocked(
                MDL_STATUS_TARGET_UNVERIFIED,
                engine_before["reason"] if not engine_before["allowed"] else bind_check["reason"],
                "진단 대상이 검증되지 않았다(엔진 미확인 또는 대상 불일치). MySQL 전용 쿼리를 "
                "실행하지 않는다.",
                target_verification={"before": engine_before, "after": None,
                                     "bind_check": bind_check},
            )

        # (3) 쿨다운 — 같은 사건의 재수집 간격 제한(동시 실행 차단과는 별개 장치).
        cooldown_key = incident_id if (incident_id or "").strip() else "unscoped"
        cooldown = mdl_detail.check_cooldown(
            cooldown_key, time.time(), _MDL_DETAIL_LAST_RUN,
            mdl_detail.MIN_COOLDOWN_SECONDS,
        )
        if not cooldown["allowed"]:
            return _mdl_blocked(
                MDL_STATUS_COOLDOWN, cooldown["reason"],
                "사건당 최소 {}초 간격. 쿨다운은 재수집 빈도 제한이며 동시 실행 차단은 "
                "별도 장치가 담당한다.".format(int(mdl_detail.MIN_COOLDOWN_SECONDS)),
                cooldown=cooldown,
            )
        _MDL_DETAIL_LAST_RUN[cooldown_key] = time.time()

        try:
            conn = _get_mysql_connection("readonly")
        except Exception as e:
            return _mdl_blocked(
                mdl_detail.STATUS_ERROR, "CONNECTION_FAILED",
                "DB 연결 실패로 수집 불가. 정상/무증상으로 해석하지 말 것.",
                error_type=type(e).__name__,
                target_verification={"before": engine_before, "after": None,
                                     "bind_check": bind_check},
                cooldown=cooldown,
            )

        try:
            with conn.cursor() as cursor:
                # (4) 타임아웃 **강제** — 세션 상한을 이 도구 값으로 내리고 재조회로 확인한다.
                #     힌트(MAX_EXECUTION_TIME)만 믿지 않는다. 적용 확인 실패 시 조회하지 않는다.
                timeout_enforced = {"requested_ms": mdl_detail.QUERY_TIMEOUT_MS,
                                    "effective_ms": None, "enforced": False}
                try:
                    cursor.execute("SET SESSION MAX_EXECUTION_TIME=%s",
                                   (mdl_detail.QUERY_TIMEOUT_MS,))
                    cursor.execute("SELECT @@SESSION.max_execution_time AS ms")
                    row = cursor.fetchone()
                    eff = row.get("ms") if isinstance(row, dict) else (row[0] if row else None)
                    eff = int(eff) if eff is not None else None
                    timeout_enforced["effective_ms"] = eff
                    timeout_enforced["enforced"] = (
                        eff is not None and 0 < eff <= mdl_detail.QUERY_TIMEOUT_MS)
                except Exception as e:
                    timeout_enforced["error_type"] = type(e).__name__
                if not timeout_enforced["enforced"]:
                    return _mdl_blocked(
                        MDL_STATUS_TIMEOUT_NOT_ENFORCED, "SESSION_TIMEOUT_NOT_APPLIED",
                        "세션 쿼리 상한을 {}ms 로 적용/확인하지 못했다. 상한 없는 "
                        "performance_schema 조회를 실행하지 않는다.".format(
                            mdl_detail.QUERY_TIMEOUT_MS),
                        timeout=timeout_enforced,
                        target_verification={"before": engine_before, "after": None,
                                             "bind_check": bind_check},
                        cooldown=cooldown,
                    )

                # (5) 계측 전제 — 꺼져 있으면 metadata_locks 는 빈 결과로 '성공' 한다.
                try:
                    cursor.execute(mdl_detail.build_instrumentation_query(),
                                   (mdl_detail.MDL_INSTRUMENT,))
                    instrumentation = mdl_detail.check_instrumentation(cursor.fetchall())
                except Exception as e:
                    instrumentation = mdl_detail.check_instrumentation(None)
                    instrumentation["error_type"] = type(e).__name__
                    instrumentation["status"] = _permission_status(e)

                # (6) 자기 스레드 제외용 THREAD_ID. 못 구하면 제외 없이 진행하고 한계로 남긴다.
                self_thread_id = None
                try:
                    cursor.execute(_fill_sql_template(
                        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ THREAD_ID AS tid "
                        "FROM performance_schema.threads "
                        "WHERE PROCESSLIST_ID = CONNECTION_ID()",
                        timeout=mdl_detail.QUERY_TIMEOUT_MS))
                    row = cursor.fetchone()
                    if row:
                        self_thread_id = row.get("tid") if isinstance(row, dict) else row[0]
                        self_thread_id = int(self_thread_id) if self_thread_id is not None else None
                except Exception:
                    self_thread_id = None

                # (7) sys 뷰 존재 확인 → 교차 관측 가능 여부
                sys_view_present = None
                if use_sys_view:
                    try:
                        cursor.execute(mdl_detail.build_sys_view_presence_query())
                        sys_view_present = bool(cursor.fetchall())
                    except Exception:
                        sys_view_present = None

                # (8) MDL 행 — PENDING 이 있는 객체로 범위를 좁힌 bounded 조회
                try:
                    cursor.execute(mdl_detail.build_mdl_rows_query(include_sql=include_sql),
                                   (self_thread_id if self_thread_id is not None else -1,))
                    lock_rows = cursor.fetchall()
                except Exception as e:
                    _st = _permission_status(e)
                    return _mdl_blocked(
                        _st, "MDL_QUERY_FAILED",
                        "metadata_locks 조회 실패 — '경합 없음' 이 아니다.",
                        error_type=type(e).__name__,
                        instrumentation=instrumentation,
                        timeout=timeout_enforced,
                        target_verification={"before": engine_before, "after": None,
                                             "bind_check": bind_check},
                        cooldown=cooldown,
                    )

                locks_result = mdl_detail.normalize_lock_rows(lock_rows, include_sql=include_sql)
                pairs_result = mdl_detail.pair_waiters_with_holders(locks_result["locks"])

                # (9) sys 뷰 교차 관측(가능할 때만)
                sys_result = None
                if use_sys_view:
                    if sys_view_present is False:
                        sys_result = mdl_detail.correlate_sys_view(pairs_result, None,
                                                                   sys_view_present=False)
                    else:
                        try:
                            cursor.execute(mdl_detail.build_sys_table_lock_waits_query())
                            sys_result = mdl_detail.correlate_sys_view(
                                pairs_result, cursor.fetchall(), sys_view_present=True)
                        except Exception as e:
                            sys_result = mdl_detail.correlate_sys_view(pairs_result, None,
                                                                       sys_view_present=None)
                            sys_result["error_type"] = type(e).__name__

                observed_at = None
                if lock_rows:
                    first = lock_rows[0]
                    if isinstance(first, dict):
                        observed_at = first.get("observed_at")
        finally:
            conn.close()

        # (10) 대상 후(after) 재검증 — 조회 중 재바인딩/엔진 변경이 있었다면 결과를 쓰지 않는다.
        target_after = _mdl_current_target()
        engine_after = _mdl_check_bound_engine(target_after)
        same_target = (bool(target_before) and bool(target_after)
                       and (target_before or {}).get("db_identifier")
                           == (target_after or {}).get("db_identifier")
                       and (target_before or {}).get("engine")
                           == (target_after or {}).get("engine"))
        if not engine_after["allowed"] or not same_target:
            return _mdl_blocked(
                MDL_STATUS_TARGET_CHANGED,
                engine_after["reason"] if not engine_after["allowed"] else "TARGET_REBOUND",
                "수집 전/후의 바인딩 대상이 다르다(또는 수집 후 엔진 확인 실패). 어느 DB 의 "
                "스냅샷인지 단정할 수 없어 결과를 폐기한다.",
                target_verification={"before": engine_before, "after": engine_after,
                                     "bind_check": bind_check,
                                     "db_identifier_before": (target_before or {}).get("db_identifier"),
                                     "db_identifier_after": (target_after or {}).get("db_identifier")},
                cooldown=cooldown,
            )

        report = mdl_detail.build_report(observed_at, instrumentation, locks_result,
                                         pairs_result, sys_result,
                                         byte_cap=mdl_detail.RESPONSE_BYTE_CAP)
        report["status"] = report.get("limitations") and "PARTIAL" or "OK"
        report["incident_id"] = incident_id or None
        report["cooldown"] = cooldown
        report["concurrency"] = {
            "acquired": True,
            "scope": "in-process threading.Lock — 분산 락이 아니며 다중 프로세스/파드 "
                     "동시 실행은 막지 못한다",
        }
        report["timeout"] = timeout_enforced
        report["target_verification"] = {
            "before": engine_before, "after": engine_after, "bind_check": bind_check,
            "db_identifier": (target_after or {}).get("db_identifier"),
            "rebound_during_collection": False,
            "scope": "db_identifier/engine 문자열 동일성 — 같은 엔드포인트의 다른 "
                     "인스턴스/리더 전환을 구분하지 못한다",
        }
        report["self_thread_excluded"] = self_thread_id is not None
        if self_thread_id is None:
            report["limitations"] = list(report.get("limitations") or []) + \
                ["self_thread:NOT_RESOLVED"]
            report["partial"] = True
        report["sql_included"] = bool(include_sql)
        report["response_byte_cap"] = mdl_detail.RESPONSE_BYTE_CAP
        return report
    finally:
        _MDL_DETAIL_RUN_LOCK.release()

_APPROVED_DIAGNOSTIC_ENGINE = "mysql"

def _approved_blocked(reason_code: str, note: str) -> dict:
    """승인 컨텍스트 미충족. 결과 페이로드를 만들지 않고 고정 코드만 돌린다."""
    return {
        "status": "BLOCKED",
        "reason_code": reason_code,
        "queried": False,
        "action_authorized": False,
        "auto_action_eligible": False,
        "raw_error_included": False,
        "note": note,
    }

def _require_approved_diagnostic(tool_name: str, arguments: dict):
    """승인된 진단 실행 컨텍스트를 요구한다. 통과 시 (grant, None).

    실패를 예외로 전파하지 않고 (None, blocked) 로 돌려 호출자가 연결을 열지
    않게 한다. 실패 사유는 workflow 가 정의한 고정 코드만 노출한다.
    """
    try:
        try:
            from tools.diagnostic_workflow import DiagnosticWorkflowError, require_diagnostic_execution
        except ImportError:
            from diagnostic_workflow import DiagnosticWorkflowError, require_diagnostic_execution  # type: ignore
    except Exception:
        return None, _approved_blocked(
            "DIAGNOSTIC_WORKFLOW_UNAVAILABLE",
            "승인 워크플로 모듈을 불러올 수 없어 진단을 수행하지 않는다(fail-closed)")
    try:
        grant = require_diagnostic_execution(tool_name, arguments)
    except DiagnosticWorkflowError as e:
        return None, _approved_blocked(
            str(e), "승인된 진단 실행 범위가 아니다 — 쿼리를 수행하지 않았다")
    except Exception:
        return None, _approved_blocked(
            "APPROVED_WORKFLOW_REQUIRED",
            "승인 컨텍스트 검증 실패 — 쿼리를 수행하지 않았다")
    if not isinstance(grant, dict) or grant.get("engine") != _APPROVED_DIAGNOSTIC_ENGINE:
        return None, _approved_blocked(
            "TOOL_ENGINE_MISMATCH",
            "승인 대상 엔진이 mysql 이 아니다 — 쿼리를 수행하지 않았다")
    if not grant.get("db_identifier") or not grant.get("incident_id"):
        return None, _approved_blocked(
            "NO_BOUND_TARGET",
            "대상 DB/사건 결속이 없다 — 쿼리를 수행하지 않았다")
    return grant, None

def _reconfirm_approved_diagnostic(tool_name: str, arguments: dict, grant: dict):
    """수집 후 재확인. 대상 재바인딩·승인 만료가 있었다면 결과를 폐기한다."""
    after, blocked = _require_approved_diagnostic(tool_name, arguments)
    if blocked is not None:
        return _approved_blocked(
            "TARGET_OR_ADMISSION_CHANGED_DURING_COLLECTION",
            "수집 중 대상 결속 또는 승인 유효기간이 바뀌었다 — 수집 결과를 폐기한다")
    for key in ("db_identifier", "incident_id", "engine"):
        if after.get(key) != grant.get(key):
            return _approved_blocked(
                "TARGET_CHANGED_DURING_COLLECTION",
                "수집 전후의 대상이 다르다 — 어느 DB 의 스냅샷인지 단정할 수 없어 폐기한다")
    return None

def _approved_version_gate(cursor) -> dict:
    """8.0+ 전용 performance_schema 뷰를 쓰기 전에 버전을 확인한다(fail-closed)."""
    try:
        cursor.execute("SELECT /*+ MAX_EXECUTION_TIME(2000) */ VERSION() AS version")
        row = cursor.fetchone() or {}
    except Exception:
        return completeness.parse_server_version(None)
    return completeness.parse_server_version(row.get("version"))

def _approved_target_meta(grant: dict, version: dict) -> dict:
    """결과에 붙는 공통 메타. 승인 범위를 결과에 그대로 남긴다."""
    return {
        "db_identifier": grant.get("db_identifier"),
        "incident_id": grant.get("incident_id"),
        "engine": grant.get("engine"),
        "approval_scope": "DIAGNOSTIC_READ — 조치 권한 아님",
        "server_version": version,
        "read_only_session_guard": "SET SESSION TRANSACTION READ ONLY + MAX_EXECUTION_TIME",
        "sql_text_retained": False,
        "action_authorized": False,
        "auto_action_eligible": False,
        "change_recommendation_allowed": False,
    }

@tool
def get_mysql_target_session_evidence(
    thread_id: int = 0,
    processlist_id: int = 0,
    expected_user: str = "",
    expected_host: str = "",
    include_lock_waits: bool = False,
) -> dict:
    """승인된 사건에서 **지정 세션 한 건**의 트랜잭션 보유량·설정·락 쌍을 조회합니다.

    왜 필요한가: get_mysql_session_activity 는 상위 N 세션 샘플이라 특정 세션을
    합성 identity 로 지목해 (a) 보유 트랜잭션의 변경 행 수·경과(롤백 비용 근거),
    (b) 세션 autocommit, (c) 그 세션이 걸린 락 쌍을 한 묶음으로 확인할 수 없다.
    이 도구가 그 공백만 메운다(MY-TS-002-A01/A02, MY-TS-006-A02, MY-TS-002-A03 부분).

    Args:
        thread_id: performance_schema.threads.THREAD_ID (필수, 양의 정수)
        processlist_id: 같은 행의 PROCESSLIST_ID (필수, 양의 정수)
        expected_user: 알고 있는 사용자명. 주면 불일치 시 결과를 버린다(번호 재사용 방어)
        expected_host: 알고 있는 호스트. 주면 불일치 시 결과를 버린다
        include_lock_waits: True 면 그 세션이 등장하는 락 쌍만 추가 조회(대상 한정)

    Returns:
        dict: identity 판정 + 세션/트랜잭션/변수/락 쌍. SQL 원문은 포함하지 않는다.
              조치(세션 종료 등) 권한이 아니며 별도 조치 승인이 필요하다.
    """
    tool_name = "mysql.get_mysql_target_session_evidence"
    arguments = {"thread_id": thread_id, "processlist_id": processlist_id,
                 "expected_user": expected_user, "expected_host": expected_host,
                 "include_lock_waits": include_lock_waits}
    grant, blocked = _require_approved_diagnostic(tool_name, arguments)
    if blocked is not None:
        return blocked

    try:
        thread_key = completeness.validate_identity_int(thread_id, "thread_id")
        processlist_key = completeness.validate_identity_int(processlist_id, "processlist_id")
        for value, field in ((expected_user, "expected_user"), (expected_host, "expected_host")):
            if value:
                completeness.validate_identity_attribute(value, field)
    except ValueError as e:
        return _approved_blocked(str(e), "식별자 형식 거부 — 쿼리를 수행하지 않았다")
    if not isinstance(include_lock_waits, bool):
        return _approved_blocked("INVALID_INCLUDE_LOCK_WAITS", "불리언이 아닌 플래그 — 거부")

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(purge_evidence.STATUS_ERROR, e, "session",
                                  "DB 연결 실패 — 세션 증거 없음이 '문제 없음' 이 아니다")
    try:
        with conn.cursor() as cursor:
            version = _approved_version_gate(cursor)
            if not version.get("supported"):
                return {"status": purge_evidence.STATUS_NOT_SUPPORTED,
                        "target": _approved_target_meta(grant, version),
                        "session": None,
                        "note": "8.0 미만/확인 불가 — 대상한정 세션 진단 뷰가 없어 조회를 중단했다"}
            try:
                cursor.execute(completeness.build_target_session_identity_query(),
                               (thread_key, processlist_key))
                identity_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(_permission_status(e), e, "session",
                                          "threads/events_statements_current 조회 실패")
            try:
                cursor.execute(completeness.build_target_session_transaction_query(),
                               (processlist_key,))
                trx_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(_permission_status(e), e, "session",
                                          "innodb_trx 조회 실패 — 보유량 판정 불가")
            variables_source_status = purge_evidence.STATUS_OK
            variables_error_type = ""
            try:
                cursor.execute(completeness.build_target_session_variable_query(),
                               (thread_key,))
                variable_rows = cursor.fetchall()
            except Exception as e:
                variable_rows = []
                variables_source_status = _permission_status(e)
                variables_error_type = type(e).__name__
            lock_rows = []
            lock_waits_source_status = (purge_evidence.STATUS_OK if include_lock_waits
                                        else completeness.STATUS_NOT_REQUESTED)
            lock_waits_error_type = ""
            if include_lock_waits:
                try:
                    cursor.execute(completeness.build_target_session_lock_wait_query(),
                                   (processlist_key, processlist_key))
                    lock_rows = cursor.fetchall()
                except Exception as e:
                    lock_rows = []
                    lock_waits_source_status = _permission_status(e)
                    lock_waits_error_type = type(e).__name__
    finally:
        conn.close()

    discarded = _reconfirm_approved_diagnostic(tool_name, arguments, grant)
    if discarded is not None:
        return discarded

    result = completeness.normalize_target_session_evidence(
        identity_rows, trx_rows, variable_rows, lock_rows,
        thread_key, processlist_key,
        expected_user=expected_user, expected_host=expected_host,
        lock_waits_requested=include_lock_waits,
        variables_source_status=variables_source_status,
        lock_waits_source_status=lock_waits_source_status,
        variables_error_type=variables_error_type,
        lock_waits_error_type=lock_waits_error_type)
    result["target"] = _approved_target_meta(grant, version)
    return result

@tool
def get_mysql_target_statement_evidence(
    schema_name: str = "",
    digest: str = "",
    include_histogram: bool = False,
) -> dict:
    """승인된 사건에서 **알려진 digest 한 건**의 실행특성을 정밀 조회합니다.

    왜 필요한가: get_top_queries 는 고정 ORDER BY 상위 N 만 돌려주고 digest
    파라미터가 없어 "이미 알고 있는 digest" 를 지목할 수 없다. 또 응답에
    SUM_SORT_SCAN/SUM_SORT_RANGE/SUM_SORT_ROWS/SUM_CREATED_TMP_TABLES 가 없어
    정렬 원인과 결과집합 크기 원인을 분리하지 못한다(MY-TS-024-A01, MY-TS-011-A02).

    Args:
        schema_name: digest 의 SCHEMA_NAME (필수). 예약 토큰 "(NULL)" 만 "기본 스키마
            없이 실행된 문장(SCHEMA_NAME IS NULL)" 을 명시 지목한다(F6). 빈 문자열은
            미지정으로 거부되므로 생략과 NULL 지정이 섞이지 않는다. 이름으로 못 찾은
            것을 "없음" 으로 접지 않기 위한 입력 규약이며 자유 조회 확대가 아니다
        digest: performance_schema digest 해시 (필수, 32~64 hex)
        include_histogram: True 면 해당 digest 의 지연 분포까지 추가 조회(쿼리 1건 증가)

    Returns:
        dict: 누적 실행특성 + 정렬/임시테이블 원인 후보. DIGEST_TEXT(원문)는 포함하지
              않으며, 인덱스 추가·쿼리 재작성은 별도 조치 승인 사항이다.
    """
    tool_name = "mysql.get_mysql_target_statement_evidence"
    arguments = {"schema_name": schema_name, "digest": digest,
                 "include_histogram": include_histogram}
    grant, blocked = _require_approved_diagnostic(tool_name, arguments)
    if blocked is not None:
        return blocked

    try:
        if not isinstance(schema_name, str) or schema_name == "":
            raise ValueError("INVALID_SCHEMA_NAME")
        if schema_name != completeness.NULL_SCHEMA_TOKEN:
            completeness.validate_scope_identifier(schema_name, "schema_name")
        digest_key = completeness.validate_target_digest(digest)
    except ValueError as e:
        return _approved_blocked(str(e), "schema/digest 형식 거부 — 쿼리를 수행하지 않았다")
    if not isinstance(include_histogram, bool):
        return _approved_blocked("INVALID_INCLUDE_HISTOGRAM", "불리언이 아닌 플래그 — 거부")

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(purge_evidence.STATUS_ERROR, e, "statement",
                                  "DB 연결 실패 — '정상' 이 아니다")
    try:
        with conn.cursor() as cursor:
            version = _approved_version_gate(cursor)
            if not version.get("supported"):
                return {"status": purge_evidence.STATUS_NOT_SUPPORTED,
                        "target": _approved_target_meta(grant, version),
                        "statement": None,
                        "note": "8.0 미만/확인 불가 — 조회를 중단했다"}
            try:
                cursor.execute(completeness.build_target_statement_digest_query(),
                               (schema_name, schema_name, schema_name, digest_key))
                rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(_permission_status(e), e, "statement",
                                          "digest 요약 조회 실패 — statements_digest consumer 확인 필요")
            histogram = None
            if include_histogram:
                try:
                    cursor.execute(completeness.build_digest_latency_histogram_query(),
                                   (schema_name, digest_key))
                    histogram = completeness.derive_latency_percentiles(cursor.fetchall())
                    histogram["report_only"] = True
                    histogram["provenance"] = "unsigned_cumulative_histogram_snapshot"
                except Exception:
                    histogram = {"status": purge_evidence.STATUS_ERROR,
                                 "percentiles": {},
                                 "report_only": True,
                                 "note": "히스토그램 조회 실패 — 분위수 결측이며 '지연 없음' 이 아니다"}
    finally:
        conn.close()

    discarded = _reconfirm_approved_diagnostic(tool_name, arguments, grant)
    if discarded is not None:
        return discarded

    result = completeness.normalize_target_statement_evidence(
        rows, schema_name, digest_key, histogram=histogram)
    result["target"] = _approved_target_meta(grant, version)
    return result

@tool
def get_mysql_instrumentation_coverage(include_instrument_prefixes: bool = True) -> dict:
    """승인된 사건에서 계측·로그 설정 상태를 조회해 '0 vs 미수집'을 가릅니다.

    왜 필요한가: consumer/instrument 가 꺼져 있으면 wait·digest 축의 0 과 빈 결과가
    "문제 없음" 으로 오독된다. 기존 setup_actors 도구는 actors 축만 설명하고
    consumers/instruments/변수 축은 어디서도 반환되지 않는다
    (MY-TS-010-A01, MY-TS-026-A01, MY-TS-027-A01, MY-TS-005-A02, MY-TS-012-A01).

    Args:
        include_instrument_prefixes: True 면 setup_instruments 를 접두 단위로 집계한다

    Returns:
        dict: consumer 상태 + instrument 접두 집계 + 진단 변수 화이트리스트 값과
              축별 신뢰도 판정. 활성화 권고는 설정 변경이며 별도 승인 사항이다.
    """
    tool_name = "mysql.get_mysql_instrumentation_coverage"
    arguments = {"include_instrument_prefixes": include_instrument_prefixes}
    grant, blocked = _require_approved_diagnostic(tool_name, arguments)
    if blocked is not None:
        return blocked
    if not isinstance(include_instrument_prefixes, bool):
        return _approved_blocked("INVALID_INCLUDE_INSTRUMENT_PREFIXES",
                                 "불리언이 아닌 플래그 — 거부")

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _failed_collection(purge_evidence.STATUS_ERROR, e, "consumers",
                                  "DB 연결 실패 — 계측 신뢰도 판정 불가")
    try:
        with conn.cursor() as cursor:
            version = _approved_version_gate(cursor)
            if not version.get("supported"):
                return {"status": purge_evidence.STATUS_NOT_SUPPORTED,
                        "target": _approved_target_meta(grant, version),
                        "consumers": {},
                        "note": "8.0 미만/확인 불가 — 조회를 중단했다"}
            try:
                cursor.execute(completeness.build_instrumentation_consumer_query())
                consumer_rows = cursor.fetchall()
            except Exception as e:
                return _failed_collection(_permission_status(e), e, "consumers",
                                          "setup_consumers 조회 실패")
            prefix_rows = []
            prefixes_source_status = (purge_evidence.STATUS_OK if include_instrument_prefixes
                                      else completeness.STATUS_NOT_REQUESTED)
            prefixes_error_type = ""
            if include_instrument_prefixes:
                try:
                    cursor.execute(completeness.build_instrumentation_prefix_query())
                    prefix_rows = cursor.fetchall()
                except Exception as e:
                    prefix_rows = []
                    prefixes_source_status = _permission_status(e)
                    prefixes_error_type = type(e).__name__
            variables_source_status = purge_evidence.STATUS_OK
            variables_error_type = ""
            try:
                cursor.execute(completeness.build_diagnostic_variable_query())
                variable_rows = cursor.fetchall()
            except Exception as e:
                variable_rows = []
                variables_source_status = _permission_status(e)
                variables_error_type = type(e).__name__
    finally:
        conn.close()

    discarded = _reconfirm_approved_diagnostic(tool_name, arguments, grant)
    if discarded is not None:
        return discarded

    result = completeness.normalize_instrumentation_coverage(
        consumer_rows, prefix_rows, variable_rows,
        prefixes_requested=include_instrument_prefixes,
        prefixes_source_status=prefixes_source_status,
        variables_source_status=variables_source_status,
        prefixes_error_type=prefixes_error_type,
        variables_error_type=variables_error_type)
    result["target"] = _approved_target_meta(grant, version)
    return result

def _account_write_envelope(payload: dict, queried: bool,
                            connection_attempted: bool) -> dict:
    """계정 축 도구의 안전 필드를 모든 반환 경로에서 동일하게 보장한다.

    generic helper(_rejected_inputs/_failed_collection/_approved_blocked)는 다른
    도구도 공유하므로 바꾸지 않고, 이 도구의 반환만 감싼다. 이미 들어 있는 값은
    덮어쓰지 않는다(정상 경로의 정규화 결과가 우선).
    """
    defaults = {
        "accounts": [],
        "queried": queried,
        "connection_attempted": connection_attempted,
        "report_only": True,
        "action_authorized": False,
        "auto_action_eligible": False,
        "change_recommendation_allowed": False,
        "rate_available": False,
        "host_dimension_collected": False,
        "sql_text_collected": False,
        "cumulative_counters": True,
        "freshness_verified": False,
        "historical_instrumentation_coverage":
            completeness.ACCOUNT_WRITE_HISTORICAL_COVERAGE,
        "historical_instrumentation_coverage_note":
            completeness.ACCOUNT_WRITE_HISTORICAL_COVERAGE_NOTE,
        "complete_account_set": False,
        "complete_account_set_scope": completeness.ACCOUNT_WRITE_COMPLETE_SET_SCOPE,
        "limit_semantics": completeness.ACCOUNT_WRITE_LIMIT_SEMANTICS,
        "interpretation_limits": list(completeness.ACCOUNT_WRITE_INTERPRETATION_LIMITS),
    }
    for key, value in defaults.items():
        payload.setdefault(key, value)
    payload.setdefault("returned", len(payload.get("accounts") or []))
    return payload

@tool
def get_mysql_account_write_snapshot(enable_account_write_snapshot: bool = False,
                                     limit: int = 10) -> dict:
    """승인된 사건에서 계정(USER)별 누적 쓰기량 스냅샷을 1회 조회합니다(기본 비활성).

    왜 필요한가: 어떤 로그인 계정이 완료 DML 문장과 영향 행을 얼마나 누적했는지
    돌려주는 읽기 경로가 없다. 기본/확장 exporter 는 계정 차원을 내보내지 않고
    (userstats 는 Percona 전용), CloudWatch/PI 에도 사용자 차원 카운터가 없으며,
    기존 Custom 지표는 연결 수 또는 tmp table 기준 상위 10건만 본다. digest 축은
    여러 계정이 공유하는 digest 를 계정에 귀속시킬 수 없다.

    경계(설계상 보장):
        - enable_account_write_snapshot=True 를 명시하지 않으면 **DB 에 연결하지 않는다**.
        - HOST 와 SQL 원문/digest 를 수집하지 않는다(USER 축만).
        - 누적 스냅샷 1표본이며 구간 rate 를 산출하지 않는다.
        - 계정 통계 비활성/consumer OFF/instrument 비활성/서버 신원 불명/표본 혼합은
          빈 결과가 아니라 사유 코드로 fail-closed 한다.
        - 자동조치·설정 변경 권고의 근거가 아니다(report_only).

    Args:
        enable_account_write_snapshot: 명시적 opt-in. False 면 조회하지 않는다
        limit: 반환할 상위 계정 수(1..10). 범위를 벗어나면 보정하지 않고 거부한다

    Returns:
        dict: 계정별 누적 완료 DML 수/영향 행 수 + 계측·손실·표본시각 메타 +
              제외 이벤트 공시 + 해석 한계. 상위 N 은 총합도, 최근 구간 상위도 아니다.
    """
    tool_name = "mysql.get_mysql_account_write_snapshot"
    arguments = {"enable_account_write_snapshot": enable_account_write_snapshot,
                 "limit": limit}

    flags = _validate_flags({"enable_account_write_snapshot": enable_account_write_snapshot})
    if flags["rejected"]:
        return _account_write_envelope(_rejected_inputs(flags, "accounts"),
                                       queried=False, connection_attempted=False)
    if not flags["flags"].get("enable_account_write_snapshot"):
        return _account_write_envelope({
            "status": completeness.STATUS_NOT_REQUESTED,
            "reason_code": "OPT_IN_REQUIRED",
            "accounts": [],
            "returned": 0,
            "queried": False,
            "connection_attempted": False,
            "report_only": True,
            "auto_action_eligible": False,
            "change_recommendation_allowed": False,
            "note": ("enable_account_write_snapshot=True 를 명시하지 않았다 — DB 연결과 "
                     "조회를 수행하지 않았다. 빈 목록을 '쓰기 없음' 으로 읽으면 안 된다"),
        }, queried=False, connection_attempted=False)

    try:
        report_limit = completeness.validate_account_write_limit(limit)
    except ValueError:
        return _account_write_envelope(
            _rejected_inputs(
                {"rejected": True,
                 "errors": ["limit: 1..%d 범위를 벗어났다(보정하지 않고 거부)"
                            % completeness.ACCOUNT_WRITE_LIMIT_HARD_CAP],
                 "clamped": [], "flags": flags["flags"]},
                "accounts"),
            queried=False, connection_attempted=False)

    grant, blocked = _require_approved_diagnostic(tool_name, arguments)
    if blocked is not None:
        return _account_write_envelope(blocked, queried=False,
                                       connection_attempted=False)

    try:
        conn = _get_mysql_connection("readonly")
    except Exception as e:
        return _account_write_envelope(
            _failed_collection(purge_evidence.STATUS_ERROR, e, "accounts",
                               "DB 연결 실패 — 계정 축 누적값 미수집이며 '쓰기 없음' 이 아니다"),
            queried=False, connection_attempted=True)
    try:
        with conn.cursor() as cursor:
            version = _approved_version_gate(cursor)
            if not version.get("supported"):
                return _account_write_envelope(
                    {"status": purge_evidence.STATUS_NOT_SUPPORTED,
                     "target": _approved_target_meta(grant, version),
                     "note": "8.0 미만/확인 불가 — 계정 축 요약 뷰 조회를 중단했다"},
                    queried=False, connection_attempted=True)
            try:
                cursor.execute(completeness.build_server_identity_query())
                identity_before = cursor.fetchone() or {}
            except Exception as e:
                return _account_write_envelope(_failed_collection(
                    _permission_status(e), e, "accounts",
                    "server_uuid/uptime 조회 실패 — 어느 서버의 누적값인지 귀속할 수 없어 중단"),
                    queried=True, connection_attempted=True)
            try:
                cursor.execute(completeness.build_account_write_instrumentation_query())
                instrumentation_rows = cursor.fetchall()
            except Exception as e:
                return _account_write_envelope(_failed_collection(
                    _permission_status(e), e, "accounts",
                    "계정 통계 활성/손실 상태 조회 실패 — 0 을 '쓰기 없음' 으로 해석할 수 없다"),
                    queried=True, connection_attempted=True)
            try:
                cursor.execute(completeness.build_account_write_consumer_query())
                consumer_rows = cursor.fetchall()
            except Exception as e:
                return _account_write_envelope(_failed_collection(
                    _permission_status(e), e, "accounts",
                    "setup_consumers 조회 실패 — 집계 신뢰도 판정 불가"),
                    queried=True, connection_attempted=True)
            try:
                cursor.execute(completeness.build_account_write_instrument_state_query())
                instrument_rows = cursor.fetchall()
            except Exception as e:
                return _account_write_envelope(_failed_collection(
                    _permission_status(e), e, "accounts",
                    "setup_instruments 조회 실패 — 허용목록 계측 상태 판정 불가"),
                    queried=True, connection_attempted=True)

            rows, rows_status = [], purge_evidence.STATUS_OK
            try:
                cursor.execute(completeness.build_account_write_snapshot_query(report_limit))
                rows = cursor.fetchall()
            except Exception as e:
                rows, rows_status = [], _permission_status(e)
            excluded_rows, excluded_status = [], purge_evidence.STATUS_OK
            try:
                cursor.execute(completeness.build_account_write_excluded_event_query())
                excluded_rows = cursor.fetchall()
            except Exception as e:
                excluded_rows, excluded_status = [], _permission_status(e)
            try:
                cursor.execute(completeness.build_server_identity_query())
                identity_after = cursor.fetchone() or {}
            except Exception:
                identity_after = {}
    finally:
        conn.close()

    discarded = _reconfirm_approved_diagnostic(tool_name, arguments, grant)
    if discarded is not None:
        return _account_write_envelope(discarded, queried=True,
                                       connection_attempted=True)

    result = completeness.normalize_account_write_snapshot(
        rows,
        excluded_rows=excluded_rows,
        instrumentation_rows=instrumentation_rows,
        consumer_rows=consumer_rows,
        instrument_rows=instrument_rows,
        identity_before=identity_before,
        identity_after=identity_after,
        report_limit=report_limit,
        rows_source_status=rows_status,
        excluded_source_status=excluded_status)
    result["target"] = _approved_target_meta(grant, version)
    return _account_write_envelope(result, queried=True, connection_attempted=True)
