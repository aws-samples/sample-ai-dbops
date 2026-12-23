"""
Workshop Project Diagnostic Tools — 추가 케이스 11~14 (MySQL / PostgreSQL, 읽기 전용)

워크샵 장애 케이스 01~10 은 CloudWatch Database Insights + 기본/확장 exporter 로
감지되므로 기존 도구(get_locks / get_table_bloat / get_locking_details 등)로 다룬다.
이 모듈은 그 계층에서 **구분되지 않는** 11~14 만 담당한다.

  11~12  보완형: 같은 증상이 상위 계층에도 보이지만 "원인 구분"이 안 되는 회색지대를
         커스텀 수집 쿼리로 보강한다. 결과는 후보·시간창 증거 상태와 함께 낸다.
  13~14  상세형: 상위 계층에도 관련 간접 신호(대기 이벤트·대기 SQL·집계)는 보이지만,
         객체/세션 귀속 같은 핵심 필드가 없어 상세 조회로 보완한다.

케이스 매핑:
  mysql-11       Lock Amplification        (잠금 수 vs 변경 수 격차)
  mysql-12       Temp Table Attribution    (동일 SQL, 계정별 디스크 임시테이블 귀속)
  mysql-13       MDL Queue                 (메타데이터 락 대기열 — root 보유자 vs 중간 DDL)
  mysql-14       Lock Chain                (연쇄 블로킹 — root blocker vs 중간 고리)
  postgresql-11  Vacuum Horizon A/B        (실제 horizon 보유자 vs 단순 idle 세션)
  postgresql-12  Physical Space            (pgstattuple 실측 vs n_dead_tup 추정, opt-in)
  postgresql-13  Index Drop Safety         (제약·REPLICA IDENTITY·부분 인덱스 보호)
  postgresql-14  TOAST Dead Tuples         (부모 테이블 vs TOAST 보조 테이블 대조)

설계 원칙:
- 수집 SQL 은 이 파일에 복제하지 않는다. custom-metrics/<engine>/*.yaml 의
  canonical collector 정의를 그대로 읽어서 실행한다(단일 출처).
  canonical 집계만으로 조치 대상을 특정할 수 없는 경우에만, 경계가 명확한
  (LIMIT/타임아웃 고정) 네이티브 상세 읽기를 추가한다.
- 연결은 기존 헬퍼(tools.db_diagnostic_tools._get_db_connection /
  tools.mysql_diagnostic_tools._get_mysql_connection)만 사용한다 →
  resolve_credential(대상 결속) + verify_connected_host + read-only 세션 가드를
  그대로 상속한다. 이 모듈은 새 연결 경로·새 정책 우회를 만들지 않는다.
- 쓰기/조치는 하지 않는다. 조치는 "조건부 계획"으로만 반환하며 실행은 기존
  승인 경로(require_action_allowed/approval)를 거치는 기존 action 도구의 책임이다.
- 결측/권한부족/미지원을 "정상"으로 바꾸지 않는다. 모든 소스는 개별 status 를
  가지며, 필수 소스가 OK 가 아니면 판정은 UNKNOWN 이다.

미검증 사항(과장 금지):
- 실 DB / 실 AWS 에서 실행하지 않았다(live_verified=False). 아래 모든 쿼리는 로컬 모킹 테스트만 통과했다.
- 임계값(MY11 1000/100, PG11 XID age 1000, PG12 5%p, PG14 1만건)은 설계값이며 실측 교정 전이다.
- MCP Gateway 선언은 구성 파일일 뿐이며 런타임 handler 동작은 이 저장소에 없다.
"""

import datetime
import hashlib
import math
import os
import re
import threading
import time

import yaml
from strands import tool

from security.action_guard import current_target
from security.sql_validator import (
    validate_identifier,
    validate_identifier_mysql,
    validate_select_only,
    validate_single_read_query,
)

try:  # 런타임: ai-agent 가 sys.path 루트 (tools 패키지)
    from tools.db_diagnostic_tools import _get_db_connection, _jsonable, _mask_sql_literals
except ImportError:  # 오프라인 테스트: tools/ 가 직접 sys.path 에 있음
    from db_diagnostic_tools import _get_db_connection, _jsonable, _mask_sql_literals

try:
    from tools.mysql_diagnostic_tools import _get_mysql_connection
except ImportError:
    from mysql_diagnostic_tools import _get_mysql_connection


_HERE = os.path.dirname(os.path.abspath(__file__))

# ─────────────────────────────────────────────────────────────────────────────
# canonical collector 정의 위치
#   이 모듈은 수집 SQL 을 복제하지 않고 custom-metrics/ 의 정의를 읽는다.
#   컨테이너/레이어 패키징에서 custom-metrics/ 가 빠지면 조용히 폴백하지 않고
#   소스별 status 에 '없다'는 사실과 필요한 패키징 조건을 함께 반환한다.
# ─────────────────────────────────────────────────────────────────────────────
CUSTOM_METRICS_DIR_ENV = "DBOPS_CUSTOM_METRICS_DIR"

PACKAGING_PREREQUISITE = (
    "canonical 수집 SQL 은 저장소의 custom-metrics/<engine>/*.yaml 에서 읽는다. "
    "컨테이너 이미지·Lambda 레이어·AgentCore 패키지에 custom-metrics/ 디렉터리를 "
    "포함하거나, 환경변수 {env} 로 그 경로를 지정해야 한다. 포함되지 않으면 해당 "
    "소스는 'UNAVAILABLE: collector_file_missing' 로 보고되며 이 모듈은 자체 SQL 로 "
    "대체하지 않는다(정의 이중화 금지)."
).format(env=CUSTOM_METRICS_DIR_ENV)

_COLLECTOR_FILES = {
    "mysql_std_scan_overhead_locks": ("mysql", "standard.yaml"),
    "mysql_std_statement_attrib_by_user": ("mysql", "standard.yaml"),
    "mysql_std_mdl_contention_by_type": ("mysql", "standard.yaml"),
    "mysql_rt_metadata_lock_pending": ("mysql", "realtime.yaml"),
    "mysql_rt_lock_wait_edges": ("mysql", "realtime.yaml"),
    "pg_std_vacuum_horizon": ("postgresql", "standard.yaml"),
    "pg_std_vacuum_horizon_session_cohort": ("postgresql", "standard.yaml"),
    "pg_std_toast_dead_tuples": ("postgresql", "standard.yaml"),
    "pg_deep_index_drop_safety": ("postgresql", "deep.yaml"),
    "pg_deep_index_drop_scope": ("postgresql", "deep.yaml"),
    "pg_opt_pgstattuple_bloat": ("postgresql", "optional-pgstattuple-bloat.yaml"),
}

# 상세 네이티브 읽기 경계값 (설계 제한값이며 측정된 부하가 아니다)
_ROW_LIMIT = 40
_PG_STATEMENT_TIMEOUT_MS = 15000


def _pg_statement_timeout_sql(milliseconds) -> str:
    """'SET statement_timeout = <정수 ms>' 문. 값은 int() 로 정수화한 숫자만 들어간다."""
    return "SET statement_timeout = " + str(int(milliseconds))


_MYSQL_MAX_EXEC_MS = 15000
_SQL_CHARS = 200

_yaml_cache = {}


def custom_metrics_dir() -> str:
    """canonical collector YAML 디렉터리 경로 (환경변수 우선)."""
    env = (os.getenv(CUSTOM_METRICS_DIR_ENV) or "").strip()
    if env:
        return os.path.normpath(env)
    return os.path.normpath(os.path.join(_HERE, "..", "..", "custom-metrics"))


def _load_yaml_documents(path: str):
    """multi-document YAML 을 하나의 dict 로 병합한다 (mtime 캐시)."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        raise
    cached = _yaml_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    merged = {}
    with open(path, "r", encoding="utf-8") as fh:
        for doc in yaml.safe_load_all(fh):
            if isinstance(doc, dict):
                merged.update(doc)
    _yaml_cache[path] = (mtime, merged)
    return merged


def _validate_collector_sql(engine_dir: str, sql_text: str) -> dict:
    """
    로드한 canonical SQL 이 단일 읽기 쿼리인지 검증한다 (fail-closed).

    PostgreSQL 은 공식 파서(pglast) 기반 validate_single_read_query 를 쓴다.
    MySQL 쿼리는 PostgreSQL 파서로 파싱되지 않으므로(옵티마이저 힌트·방언)
    _validate_mysql_read_sql 로 판정한다. 둘 중 어느 경로도 실패를 통과로 바꾸지 않는다.
    """
    if engine_dir == "postgresql":
        result = validate_single_read_query(sql_text)
        return {"safe": bool(result.get("safe")), "reason": result.get("reason"),
                "validator": "validate_single_read_query"}
    return _validate_mysql_read_sql(sql_text)


def load_collector_query(collector_name: str) -> dict:
    """
    canonical collector 정의(custom-metrics/<engine>/*.yaml)에서 수집 SQL 을 읽는다.

    반환 dict 는 status 가 "OK" 가 아니면 sql 을 None 으로 둔다 — 호출자가
    실패를 빈 결과나 자체 SQL 로 대체하지 못하게 한다(fail-closed).
    """
    mapping = _COLLECTOR_FILES.get(collector_name)
    if mapping is None:
        return {"collector": collector_name, "status": "UNAVAILABLE: collector_not_registered",
                "sql": None, "fields": [], "path": None, "sql_sha256": None,
                "prerequisite": PACKAGING_PREREQUISITE}

    engine_dir, filename = mapping
    path = os.path.join(custom_metrics_dir(), engine_dir, filename)
    base = {"collector": collector_name, "engine_dir": engine_dir, "file": filename,
            "path": path, "sql": None, "fields": [], "sql_sha256": None,
            "prerequisite": PACKAGING_PREREQUISITE}

    if not os.path.isfile(path):
        base["status"] = "UNAVAILABLE: collector_file_missing: {}".format(path)
        return base

    try:
        definitions = _load_yaml_documents(path)
    except Exception as exc:  # noqa: BLE001 — 원문 대신 예외 종류만 남긴다
        base["status"] = "UNAVAILABLE: collector_file_unreadable: {}".format(type(exc).__name__)
        return base

    entry = definitions.get(collector_name)
    if not isinstance(entry, dict):
        base["status"] = "UNAVAILABLE: collector_not_defined_in_file"
        return base

    sql_text = entry.get("query")
    if not isinstance(sql_text, str) or not sql_text.strip():
        base["status"] = "UNAVAILABLE: collector_query_missing"
        return base

    validation = _validate_collector_sql(engine_dir, sql_text)
    base["validation"] = validation
    if not validation["safe"]:
        if validation.get("reason") == "sql_parser_unavailable_fail_closed":
            # pglast(requirements.txt 선언 의존성)가 없으면 검증 자체가 불가능하다.
            #   SQL 을 '위험'으로 단정하지 않되, 미검증 SQL 을 실행하지도 않는다.
            base["status"] = ("UNAVAILABLE: sql_validator_prerequisite_missing: pglast "
                              "(requirements.txt 의 pglast 필요 — 미검증 SQL 은 실행하지 않는다)")
        else:
            base["status"] = "REJECTED: collector_sql_not_read_only: {}".format(validation["reason"])
        return base

    fields = []
    for metric in entry.get("metrics") or []:
        if isinstance(metric, dict):
            fields.extend(list(metric.keys()))

    base["sql"] = sql_text
    base["fields"] = fields
    base["sql_sha256"] = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()
    base["cache_seconds"] = entry.get("cache_seconds")
    base["status"] = "OK"
    return base


def collector_source_status() -> dict:
    """
    DB 접속 없이 canonical collector 정의 가용성만 점검한다.

    배포·스모크 점검에서 "수집 SQL 파일이 패키지에 들어갔는가"를 먼저 확인하는 용도.
    """
    directory = custom_metrics_dir()
    collectors = {}
    for name in sorted(_COLLECTOR_FILES):
        loaded = load_collector_query(name)
        collectors[name] = {
            "status": loaded["status"],
            "path": loaded.get("path"),
            "sql_sha256": loaded.get("sql_sha256"),
            "fields": loaded.get("fields"),
        }
    ok = sum(1 for v in collectors.values() if v["status"] == "OK")
    return {
        "custom_metrics_dir": directory,
        "custom_metrics_dir_exists": os.path.isdir(directory),
        "env_override": CUSTOM_METRICS_DIR_ENV,
        "collectors_registered": len(collectors),
        "collectors_loadable": ok,
        "all_loadable": ok == len(collectors),
        "collectors": collectors,
        "prerequisite": PACKAGING_PREREQUISITE,
    }


# ─────────────────────────────────────────────────────────────────────────────
# MySQL canonical SQL 검증
#   MySQL 수집 쿼리는 선두에 옵티마이저 힌트(/*+ MAX_EXECUTION_TIME(n) */)를 쓰므로
#   check_injection_patterns 의 '블록 주석' 패턴에 걸린다. 그 검사는 사용자 입력
#   문자열을 위한 것이고, 여기 대상은 저장소가 소유한 수집 정의다. 검사를 끄는 대신
#   '선두 힌트만 제거한 뒤 공용 문장종류 검증 + 변경/부작용 키워드 거부'로 더 좁게 막는다.
# ─────────────────────────────────────────────────────────────────────────────
# 옵티마이저 힌트는 문장 중간(SELECT 직후)에 오므로 위치를 고정하지 않고 제거한다.
_MYSQL_HINT_RE = re.compile(r"/\*\+.*?\*/", re.DOTALL)

# 변경/부작용 키워드. 문자열 리터럴·인용 식별자를 먼저 제거한 뒤에만 적용한다
#   (canonical 쿼리의 LIKE 'UPDATE%' 같은 리터럴을 DML 로 오판하지 않기 위함).
_MYSQL_FORBIDDEN_RE = re.compile(
    r"(?i)\b("
    r"insert|update|delete|replace|merge|drop|alter|truncate|rename|"
    r"grant|revoke|call|lock|unlock|kill|load|handler|into|outfile|dumpfile|"
    r"flush|reset|shutdown|install|uninstall|optimize|repair|"
    r"prepare|execute|deallocate|savepoint|sleep|benchmark"
    r")\b"
)


def _strip_sql_text_literals(text: str):
    """
    문자열 리터럴과 인용 식별자를 '?' 로 치환한다. 인용이 닫히지 않으면 None (fail-closed).

    키워드 검사 전에 리터럴을 지워야 LIKE 'UPDATE%' 같은 값이 DML 로 오판되지 않는다.
    """
    out = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            closed = False
            while i < length:
                cur = text[i]
                if cur == "\\" and quote != "`":
                    i += 2
                    continue
                if cur == quote:
                    if i + 1 < length and text[i + 1] == quote:
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return None
            out.append("?")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _validate_mysql_read_sql(sql_text: str) -> dict:
    """MySQL 수집/상세 SQL 이 단일 읽기 문장인지 검증한다 (fail-closed)."""
    hint_free = _MYSQL_HINT_RE.sub(" ", sql_text or "")
    if "/*" in hint_free or "*/" in hint_free:
        return {"safe": False, "reason": "block_comment_not_optimizer_hint",
                "validator": "_validate_mysql_read_sql"}
    literal_free = _strip_sql_text_literals(hint_free)
    if literal_free is None:
        return {"safe": False, "reason": "unbalanced_quote",
                "validator": "_validate_mysql_read_sql"}
    body = literal_free.strip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    if ";" in body:
        return {"safe": False, "reason": "multiple_statements",
                "validator": "_validate_mysql_read_sql"}
    checked = validate_select_only(body)
    if not checked.get("valid"):
        return {"safe": False, "reason": checked.get("reason"), "validator": "validate_select_only"}
    hit = _MYSQL_FORBIDDEN_RE.search(body)
    if hit:
        return {"safe": False, "reason": "forbidden_keyword:{}".format(hit.group(1).lower()),
                "validator": "_validate_mysql_read_sql"}
    return {"safe": True, "reason": "ok",
            "validator": "validate_select_only+_validate_mysql_read_sql"}


# ─────────────────────────────────────────────────────────────────────────────
# 케이스 카탈로그 (11~14 만. 01~10 은 기존 도구 담당)
# ─────────────────────────────────────────────────────────────────────────────
WORKSHOP_CASES = {
    "mysql-11": {
        "engine": "mysql", "case_id": 11, "title": "Lock Amplification",
        "classification": "complementary_gray_area",
        "upper_layer_sees": "행 잠금 대기 시간/건수, 긴 트랜잭션 존재 (CW DI · 확장 exporter)",
        "gray_area": "변경 1건 대비 잠금 수만 건이라는 '비율' — 넓은 잠금 범위(비선택적 접근 경로 후보)인지 단순 경합인지 구분 불가",
        "canonical_collectors": ["mysql_std_scan_overhead_locks"],
        "native_reads": ["information_schema.innodb_trx + processlist (격리수준/잠금구조, LIMIT 40)"],
        "not_claimed": "MDL·일반 lock wait 를 네이티브 지표 없이 '없다'고 말하지 않는다. 이 케이스는 잠금 과잉 비율만 판정한다. "
                       "잠금/변경 격차는 범위 과다의 후보 증거이며, 인덱스 부재 확정은 EXPLAIN·인덱스 정의·접근 경로 "
                       "확인이 있을 때로 제한한다. 1000건/100배 임계는 미교정이다.",
    },
    "mysql-12": {
        "engine": "mysql", "case_id": 12, "title": "Temp Table Attribution",
        "classification": "complementary_gray_area",
        "upper_layer_sees": "created_tmp_disk_tables 총량 (기본 exporter)",
        "gray_area": "사용자명(USER, 호스트 미구분)별 누적 디스크 임시테이블 분포와 두 호출 사이 증가 후보 — 이 집계에는 "
                     "SQL·digest 축이 없어 어떤 SQL 인지, 같은 SQL 인지 입증하지 않는다",
        "canonical_collectors": ["mysql_std_statement_attrib_by_user"],
        "native_reads": ["performance_schema.variables_by_thread (계정별 tmp_table_size/max_heap_table_size, LIMIT 40)"],
        "not_claimed": "계정 귀속은 누적 통계 기준이며 특정 시간창의 증가분이 아니다. 같은 대상의 직전 스냅샷과 비교한 "
                       "두 호출 사이 증가 후보가 없으면 판정을 UNKNOWN 으로 두고, 증가 후보가 있어도 통계 연속성 미증명이라 현재 사고·원인으로 단정하지 않는다. 현재 접속의 세션 변수는 과거 종료 세션의 "
                       "설정이 아니다. 책임 계정을 단독 증거로 확정하지 않는다.",
    },
    "mysql-13": {
        "engine": "mysql", "case_id": 13, "title": "MDL Queue",
        "classification": "new_diagnostic_custom_only",
        "upper_layer_sees": "MDL wait event(wait/lock/metadata/sql/mdl)와 대기 SQL 은 DI/PI 등 표준 계층에서도 보일 수 있다. "
                            "상시 custom 집계는 COUNT/MAX·락 유형 분포뿐이며 객체 라벨이 없다",
        "gray_area": "같은 객체의 보유(GRANTED)·대기(PENDING) 역할 — PENDING EXCLUSIVE(DDL) 뒤에 줄 선 SELECT 와 "
                     "그 객체의 root 보유 후보 구분. 서로 다른 객체 합계를 한 대기열로 보지 않는다",
        "canonical_collectors": ["mysql_rt_metadata_lock_pending", "mysql_std_mdl_contention_by_type"],
        "native_reads": ["performance_schema.metadata_locks + threads (보유/대기 역할 분류, LIMIT 40)"],
        "not_claimed": "kill_blocking_query 는 행 잠금(data_lock_waits) 재확인을 통과해야 실행되므로 MDL 에는 'skipped' 로 끝난다. "
                       "자동 해소 경로가 있다고 주장하지 않는다. 다중 DDL 의 정확한 순서는 관찰 가능한 SQL·시각 없이 "
                       "재구성하지 않으며, MDL 계측 비활성·상세 절단 시 판정을 유보한다.",
    },
    "mysql-14": {
        "engine": "mysql", "case_id": 14, "title": "Lock Chain",
        "classification": "new_diagnostic_custom_only",
        "upper_layer_sees": "행 잠금 대기 건수/시간 (대기 2건과 연쇄 2건이 동일하게 보인다)",
        "gray_area": "블로커 중 하나가 동시에 다른 트랜잭션의 대기자인지(연쇄) — 영향 범위와 조치 대상이 달라진다",
        "canonical_collectors": ["mysql_rt_lock_wait_edges"],
        "native_reads": ["performance_schema.data_lock_waits + data_locks + innodb_trx (엣지 상세, LIMIT 40)"],
        "not_claimed": "엣지 표본은 조회 순간의 스냅샷이다. 체인 끝이 바뀌는 중간 상태를 '확정 체인'으로 보고하지 않는다. "
                       "chained_blockers 는 hold-and-wait 신호이며 깊이·root 보증이 아니다. 그래프가 절단·단절·순환·"
                       "신원 혼합이면 root 를 확정하지 않고, 그래프만으로 KILL 하지 않는다.",
    },
    "postgresql-11": {
        "engine": "postgresql", "case_id": 11, "title": "Vacuum Horizon A/B",
        "classification": "complementary_gray_area",
        "upper_layer_sees": "dead tuple 증가, idle in transaction 세션 수 (기본 exporter · CW DI)",
        "gray_area": "오래 열린 idle 세션이 실제로 horizon 을 붙잡는지(REPEATABLE READ) 아니면 무해한지(READ COMMITTED SELECT-only)",
        "canonical_collectors": ["pg_std_vacuum_horizon", "pg_std_vacuum_horizon_session_cohort"],
        "native_reads": ["get_pg_vacuum_horizon_sessions() 재사용 (세션 후보·슬롯·prepared, 자체 SQL 복제 없음)"],
        "not_claimed": "보유 후보를 유일 원인으로 확정하지 않는다. 권한 부족으로 NULL 인 xmin/xid 를 '보유자 없음'으로 바꾸지 않는다. "
                       "보유 사실과 심각도(XID age 1000 임계, 미교정)는 분리 출력하며 severity 는 unverified 다.",
    },
    "postgresql-12": {
        "engine": "postgresql", "case_id": 12, "title": "Physical Space vs Logical Estimate",
        "classification": "complementary_gray_area",
        "upper_layer_sees": "pg_stat_user_tables.n_dead_tup 추정 (기본 exporter)",
        "gray_area": "논리 추정이 비슷해 보이는 두 테이블의 물리적 여유공간/dead 길이 차이 — 표준은 dead bytes 와 재사용 "
                     "free bytes 를 직접 분리하지 못하며 pgstattuple 실측으로 유지보수 판단을 가른다",
        "canonical_collectors": ["pg_opt_pgstattuple_bloat"],
        "native_reads": ["pgstattuple 확장/실행권한 사전점검, pg_stat_all_tables 논리 추정 대조 (LIMIT 40)"],
        "opt_in": "include_physical_scan=True 일 때만 실측 스캔. 기본은 미실행(NOT_RUN) 이며 '정상'이 아니다.",
        "not_claimed": "확장 미설치·권한 없음을 '물리 bloat 없음'으로 보고하지 않는다. 확장 설치/권한 부여는 이 도구의 범위가 아니다. "
                       "물리 편차 자체는 모호함 해소가 아니다 — 같은 두 대상의 논리 추정이 비슷하고 유지보수 판단이 "
                       "달라질 때만 판별 조건을 충족한다. free 공간은 파일 반환량이 아니다.",
    },
    "postgresql-13": {
        "engine": "postgresql", "case_id": 13, "title": "Index Drop Safety",
        "classification": "new_diagnostic_custom_only",
        "upper_layer_sees": "idx_scan=0 (미사용 인덱스) 정도 — 삭제 안전성 판정 지표는 없다",
        "gray_area": "제약 보강·REPLICA IDENTITY·부분 인덱스·동일 정의 중복 중 무엇이 삭제 금지인지",
        "canonical_collectors": ["pg_deep_index_drop_safety", "pg_deep_index_drop_scope"],
        "native_reads": ["pg_index/pg_constraint/pg_depend 인덱스별 판정 상세 (canonical 판정 라벨과 동일 규칙, LIMIT 40)"],
        "not_claimed": "이 저장소에는 DROP INDEX 조치 도구가 없다. 자동 삭제 경로가 있다고 주장하지 않으며 blocked 판정은 제안 대상에서 제외한다. "
                       "장애 발견이 아니라 삭제 보호 후보 확인이며, 통계 리셋/관측기간·권한이 불충분하면 미사용 단정·"
                       "삭제 승인을 하지 않는다.",
    },
    "postgresql-14": {
        "engine": "postgresql", "case_id": 14, "title": "TOAST Dead Tuples",
        "classification": "new_diagnostic_custom_only",
        "upper_layer_sees": "부모 테이블 n_dead_tup (pg_stat_user_tables — 구조적으로 pg_toast 제외)",
        "gray_area": "부모는 깨끗한데 TOAST 보조 테이블만 부푼 상태 — get_table_bloat/get_autovacuum_status 는 '정상'으로 본다",
        "canonical_collectors": ["pg_std_toast_dead_tuples"],
        "native_reads": ["pg_class.reltoastrelid 로 부모↔TOAST 1:1 대조 (reloptions 포함, LIMIT 40)"],
        "not_claimed": "DB 전역 집계와 테이블별 대조는 다른 단위다. 전역 합계 하나로 특정 테이블을 확정하지 않는다. "
                       "부모 통계 NULL 은 '깨끗함'이 아니다. n_dead_tup 은 추정값이며 물리 dead bytes 실측이 아니다. "
                       "reloptions 설정만으로 autovacuum 실행/미실행을 보장하지 않는다.",
    },
}

WORKSHOP_CASE_KEYS = tuple(WORKSHOP_CASES)

# 등록 한도에 대한 사실 기록: 케이스마다 @tool 을 만들지 않고 파라미터 1개로 받는다.
#   tools/__init__.py 에서 export 되는 @tool 은 아래 2개뿐이다.
REGISTERED_TOOLS = ("list_workshop_diagnostic_cases", "diagnose_workshop_case")


def _norm_engine_arg(engine: str) -> str:
    from security.action_guard import _norm_engine as _ng  # 엔진 별칭 규칙 재사용
    normalized = _ng(engine or "")
    if normalized in ("pg", "postgre"):
        return "postgresql"
    return normalized


def _case_key(engine: str, case_id) -> str:
    return "{}-{}".format(engine, case_id)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _error_tag(exc) -> str:
    """예외를 민감정보 없는 태그로 축약한다 (SQL 원문·값 비노출)."""
    tag = type(exc).__name__
    state = getattr(exc, "pgcode", None)
    if isinstance(state, str) and state.isalnum() and len(state) <= 5:
        return "{} sqlstate={}".format(tag, state)
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):  # pymysql: (errno, message)
        return "{} errno={}".format(tag, args[0])
    return tag


def _project_row(row: dict) -> dict:
    """행을 JSON 안전 값으로 변환하고 SQL 텍스트 필드는 마스킹한다."""
    out = {}
    for key, value in dict(row).items():
        if isinstance(key, str) and key.endswith("observed_sql"):
            out[key] = _mask_sql_literals(value, _SQL_CHARS)
        else:
            out[key] = _jsonable(value)
    return out


def _read(cur, label: str, sql_text: str, params=None) -> dict:
    """
    읽기 쿼리 1건을 실행하고 소스 엔트리를 만든다.

    실패를 빈 결과로 바꾸지 않는다 — 권한/미지원/타임아웃은 상태로 남는다.
    """
    entry = {"label": label, "status": "OK", "rows": [], "row_count": 0, "truncated": False}
    try:
        cur.execute(sql_text, params) if params else cur.execute(sql_text)
        rows = cur.fetchall() or []
    except Exception as exc:  # noqa: BLE001 — 상태로 보고하기 위해 포괄 처리
        entry["status"] = "UNAVAILABLE: {}: {}".format(label, _error_tag(exc))
        entry["rows"] = None
        entry["row_count"] = None
        return entry
    projected = [_project_row(r) for r in rows]
    entry["truncated"] = len(projected) >= _ROW_LIMIT
    entry["rows"] = projected
    entry["row_count"] = len(projected)
    return entry


def _canonical_source(cur, collector_name: str) -> dict:
    """canonical collector 정의를 읽어 실행하고 출처(path/sha256)를 함께 남긴다."""
    loaded = load_collector_query(collector_name)
    source = {
        "origin": "canonical_collector",
        "collector": collector_name,
        "definition_path": loaded.get("path"),
        "sql_sha256": loaded.get("sql_sha256"),
        "declared_fields": loaded.get("fields"),
        "cache_seconds_in_definition": loaded.get("cache_seconds"),
    }
    if loaded["status"] != "OK":
        source.update({"status": loaded["status"], "rows": None, "row_count": None,
                       "prerequisite": loaded.get("prerequisite")})
        return source
    source.update(_read(cur, "collector:{}".format(collector_name), loaded["sql"]))
    source["origin"] = "canonical_collector"
    if source.get("status") == "OK":
        gate = _required_null_gate(collector_name, source.get("rows") or [])
        source["required_field_gate"] = gate
        if gate["violations"]:
            source["status"] = "DEGRADED: required_field_null_or_non_numeric: {}".format(
                ",".join("{}(rows={})".format(f, n) for f, n in sorted(gate["violations"].items())))
    return source


# 판정에 쓰는 canonical 필드 중 raw NULL/비수치를 0 으로 바꾸면 안 되는 것.
#   여기 없는 필드(예: max_pending_seconds, max_session_seconds)는 계약상 NULL=미관측이며
#   케이스 로직이 None 으로 다룬다. 수집기 SQL 의 COALESCE(…,0) 결과는 raw 0 으로 들어오므로
#   이 게이트로 구분할 수 없다 — 케이스별 가시성 제한 문구로만 남긴다.
_CANONICAL_REQUIRED_FIELDS = {
    "mysql_std_scan_overhead_locks": {"label": ("conn_id",),
                                      "numeric": ("rows_locked", "rows_modified", "scan_overhead_locks")},
    "mysql_std_statement_attrib_by_user": {"label": ("user_name",),
                                           "numeric": ("tmp_disk_tables", "tmp_tables", "statements")},
    "mysql_rt_metadata_lock_pending": {"label": (), "numeric": ("pending_count", "pending_objects")},
    "mysql_std_mdl_contention_by_type": {"label": ("lock_type", "lock_status"), "numeric": ("lock_count",)},
    "mysql_rt_lock_wait_edges": {"label": (), "numeric": ("edge_count", "distinct_blockers",
                                                          "distinct_waiters", "chained_blockers")},
    "pg_std_vacuum_horizon": {"label": ("source",), "numeric": ("max_xid_age",)},
    "pg_std_vacuum_horizon_session_cohort": {"label": ("cohort",), "numeric": ("session_count",)},
    "pg_std_toast_dead_tuples": {"label": (), "numeric": ("toast_relations", "toast_relations_dead_gt_10k",
                                                          "toast_dead_tuples_total")},
    "pg_deep_index_drop_safety": {"label": ("drop_verdict",), "numeric": ("index_count",)},
    "pg_deep_index_drop_scope": {"label": (), "numeric": ("candidate_indexes", "scope_skipped")},
    "pg_opt_pgstattuple_bloat": {"label": ("schema_name", "table_name"),
                                 "numeric": ("table_len", "dead_tuple_len", "free_space")},
}


def _required_null_gate(collector_name: str, rows: list) -> dict:
    spec = _CANONICAL_REQUIRED_FIELDS.get(collector_name, {"label": (), "numeric": ()})
    violations = {}
    for row in rows:
        for field in spec["label"]:
            if row.get(field) is None:
                violations[field] = violations.get(field, 0) + 1
        for field in spec["numeric"]:
            if _opt_num(row.get(field)) is None:
                violations[field] = violations.get(field, 0) + 1
    return {"label_fields": list(spec["label"]), "numeric_fields": list(spec["numeric"]),
            "violations": violations,
            "policy": "raw NULL·비수치·NaN 은 0 으로 보정하지 않고 필수 소스 저하(UNKNOWN)로 올린다"}


def _native_source(cur, label: str, sql_text: str, engine: str, params=None) -> dict:
    """경계가 고정된 네이티브 상세 읽기 (canonical 집계로 조치 대상을 못 고를 때만)."""
    if engine == "mysql":
        validation = _validate_mysql_read_sql(sql_text)
    else:
        # pglast 는 psycopg2 자리표시자(%s)를 파싱하지 못한다. 구조 검증용으로만
        # NULL 로 치환해 파싱하고, 실행은 원본 SQL + 바인드 파라미터로 한다.
        validation = validate_single_read_query(sql_text.replace("%s", "NULL"))
    safe = bool(validation.get("safe"))
    source = {"origin": "native_bounded_read", "label": label,
              "validation": {"safe": safe, "reason": validation.get("reason"),
                             "validator": validation.get("validator", "validate_single_read_query")}}
    if not safe:
        source.update({"status": "REJECTED: native_sql_not_read_only: {}".format(validation.get("reason")),
                       "rows": None, "row_count": None})
        return source
    source.update(_read(cur, label, sql_text, params))
    source["origin"] = "native_bounded_read"
    return source


def _source_statuses(sources: dict) -> dict:
    return {name: entry.get("status") for name, entry in sources.items()}


def _degraded(sources: dict, required: tuple) -> list:
    return [name for name in required
            if sources.get(name, {}).get("status") != "OK"]


def _verdict(detected: bool, required_degraded: list, extra_note: str = "",
             unknown_reason: str = None) -> dict:
    """
    판정 레벨. 필수 소스가 하나라도 OK 가 아니거나, 판별에 필요한 증거(시간창·대조 대상)가
    없으면 '정상'이 아니라 UNKNOWN 이다.
    """
    if required_degraded:
        level = "UNKNOWN"
        reason = "필수 소스 미수집/오류: {}".format(", ".join(required_degraded))
    elif unknown_reason:
        level = "UNKNOWN"
        reason = unknown_reason
    elif detected:
        level = "DETECTED"
        reason = "이 케이스의 고유 판별 조건이 표본에서 충족됨"
    else:
        level = "NOT_DETECTED_IN_SAMPLE"
        reason = ("조회 순간의 표본에서는 판별 조건이 충족되지 않음 — "
                  "'문제 없음'이 아니라 '이 시점 표본에 없음'이다")
    return {"level": level, "reason": reason, "note": extra_note}


def _finding(finding_id: str, severity: str, statement: str, evidence) -> dict:
    return {"id": finding_id, "severity": severity, "statement": statement, "evidence": evidence}


def _num(value, default=0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _opt_num(value):
    """수치로 해석 가능한 값만 float 로, NULL/비수치/NaN/Inf 는 None(미관측)으로 둔다."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ─────────────────────────────────────────────────────────────────────────────
# MySQL 11 — Lock Amplification
# ─────────────────────────────────────────────────────────────────────────────
# canonical(mysql_std_scan_overhead_locks)은 conn_id 별 rows_locked/rows_modified 만 준다.
# 조치를 고르려면 (a) 격리수준(REPEATABLE READ 여부), (b) 계정/스키마, (c) 잠금 구조 수가
# 필요하다 — 그 세 가지만 추가로 읽는다.
_MY11_TRX_DETAIL = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  t.trx_mysql_thread_id AS conn_id,
  t.trx_state AS trx_state,
  t.trx_isolation_level AS trx_isolation_level,
  t.trx_rows_locked AS rows_locked,
  t.trx_rows_modified AS rows_modified,
  GREATEST(t.trx_rows_locked - t.trx_rows_modified, 0) AS scan_overhead_locks,
  t.trx_tables_locked AS tables_locked,
  t.trx_lock_structs AS lock_structs,
  t.trx_operation_state AS operation_state,
  TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS trx_age_seconds,
  p.USER AS conn_user,
  p.DB AS conn_db,
  LEFT(t.trx_query, 200) AS observed_sql
FROM information_schema.innodb_trx t
LEFT JOIN information_schema.processlist p ON p.ID = t.trx_mysql_thread_id
WHERE t.trx_rows_locked > 0
ORDER BY t.trx_rows_locked DESC
LIMIT 40
"""

# 판정 임계값: 잠금 과잉 1000건 이상 + 변경 대비 100배 이상.
#   설계 기준이며 실 DB 로 교정하지 않았다(워크샵 재현값 30만 vs 1 기준). 충족해도
#   '잠금 범위 과다 후보'일 뿐 원인(인덱스 부재) 확정이 아니다.
_MY11_MIN_OVERHEAD = 1000
_MY11_MIN_RATIO = 100
_MY11_THRESHOLDS = {
    "min_scan_overhead_locks": _MY11_MIN_OVERHEAD,
    "min_lock_to_modify_ratio": _MY11_MIN_RATIO,
    "calibrated": False,
    "basis": "설계 기준값(워크샵 재현 30만:1) — 실 DB 교정 전. 후보 판정에만 쓰며 심각도 근거가 아니다",
}
_MY11_CAUSE_CONFIRMATION = (
    "해당 문장의 EXPLAIN(FORMAT=TREE) 접근 경로(type/key/rows)",
    "대상 테이블의 인덱스 정의(SHOW INDEX / information_schema.statistics)",
    "WHERE 조건 컬럼과 인덱스 선두 컬럼의 대응",
)


def _my11_ratio(overhead: float, modified: float):
    return round(overhead / modified, 1) if modified > 0 else None


def _diagnose_mysql_11(cur) -> dict:
    sources = {
        "scan_overhead_locks": _canonical_source(cur, "mysql_std_scan_overhead_locks"),
        "trx_detail": _native_source(cur, "information_schema.innodb_trx", _MY11_TRX_DETAIL, "mysql"),
    }
    required = ("scan_overhead_locks",)
    degraded = _degraded(sources, required)

    canonical_rows = sources["scan_overhead_locks"].get("rows") or []

    def measurable(row):
        return all(_opt_num(row.get(f)) is not None
                   for f in ("rows_locked", "rows_modified", "scan_overhead_locks"))

    detail_rows = sources["trx_detail"].get("rows") or []
    null_detail_rows = [r.get("conn_id") for r in detail_rows if not measurable(r)]
    worst = None
    worst_origin = None
    for row in detail_rows:
        if measurable(row) and (worst is None or _opt_num(row.get("scan_overhead_locks"))
                                > _opt_num(worst.get("scan_overhead_locks"))):
            worst, worst_origin = dict(row), "trx_detail"
    if worst is None:  # canonical 만 OK 인 경우: 집계 행으로 최악값을 잡는다
        for row in canonical_rows:
            if measurable(row) and (worst is None or _opt_num(row.get("scan_overhead_locks"))
                                    > _opt_num(worst.get("scan_overhead_locks"))):
                worst, worst_origin = dict(row), "canonical"

    detected = False
    findings = []
    cause_status = "no_candidate_in_sample"
    ratio = None
    if worst:
        overhead = _opt_num(worst.get("scan_overhead_locks"))
        modified = _opt_num(worst.get("rows_modified"))
        ratio = _my11_ratio(overhead, modified)
        worst["lock_to_modify_ratio"] = ratio
        detected = overhead >= _MY11_MIN_OVERHEAD and (ratio is None or ratio >= _MY11_MIN_RATIO)
        if detected:
            cause_status = "candidate_unconfirmed"
            findings.append(_finding(
                "MY11-SCAN-OVERHEAD", "medium",
                "변경 {:.0f}건에 대해 잠금 {:.0f}건(과잉 {:.0f}건, 비율 {}) — 잠금 범위 과다 후보다. "
                "인덱스 부재·비선택적 접근 경로일 수 있으나 실행계획·인덱스 정의·실제 접근 경로를 "
                "확인하기 전에는 원인으로 확정하지 않는다. 행 잠금 대기 지표만으로는 단순 경합과 "
                "구분되지 않으며, 같은 시간창의 대기자 영향은 이 케이스에서 수집하지 않는다.".format(
                    modified, _opt_num(worst.get("rows_locked")), overhead,
                    "{:.0f}배".format(ratio) if ratio is not None else "정의 불가(rows_modified=0)"),
                {"conn_id": worst.get("conn_id"), "conn_user": worst.get("conn_user"),
                 "conn_db": worst.get("conn_db"),
                 "rows_locked": worst.get("rows_locked"), "rows_modified": worst.get("rows_modified"),
                 "scan_overhead_locks": worst.get("scan_overhead_locks"),
                 "lock_to_modify_ratio": ratio,
                 "lock_structs": worst.get("lock_structs"),
                 "trx_age_seconds": worst.get("trx_age_seconds"),
                 "cause_status": cause_status,
                 "index_absence_confirmed": False,
                 "cause_confirmation_required": list(_MY11_CAUSE_CONFIRMATION),
                 "thresholds": _MY11_THRESHOLDS,
                 "severity_calibration": "unverified"}))
        elif overhead > 0:
            cause_status = "below_uncalibrated_threshold"
        if (worst_origin == "trx_detail"
                and sources["scan_overhead_locks"].get("status") == "OK"
                and worst.get("conn_id") not in {r.get("conn_id") for r in canonical_rows}):
            findings.append(_finding(
                "MY11-CANONICAL-FILTER-GAP", "info",
                "연결 {} 은 상세(innodb_trx)에는 있으나 상시 집계에는 없다. 상시 집계는 trx_query 가 "
                "UPDATE/DELETE 로 시작하는 순간만 포함하므로, 문장 종료 후 열린 트랜잭션이나 다른 문장을 "
                "실행 중인 트랜잭션은 빠질 수 있다 — 상시 지표의 부재를 '잠금 과잉 없음'으로 읽지 않는다.".format(
                    worst.get("conn_id")),
                {"conn_id": worst.get("conn_id"), "canonical_row_count": len(canonical_rows)}))
        isolation = (worst.get("trx_isolation_level") or "").upper()
        if isolation and "REPEATABLE" in isolation:
            findings.append(_finding(
                "MY11-ISOLATION", "info",
                "트랜잭션 격리수준이 REPEATABLE READ 라 스캔 경로에서 잠근 행이 트랜잭션 종료까지 유지될 수 있다. "
                "READ COMMITTED 에서는 불일치 행 잠금이 조기 해제되어 같은 쿼리에서도 격차가 작게 관측될 수 있다.",
                {"trx_isolation_level": worst.get("trx_isolation_level")}))
        elif isolation:
            findings.append(_finding(
                "MY11-ISOLATION", "info",
                "격리수준이 {} 다. 잠금 과잉 격차가 작게 관측될 수 있으므로 격차 수치만으로 "
                "넓은 잠금 범위를 배제하지 않는다(실행계획 확인 필요).".format(worst.get("trx_isolation_level")),
                {"trx_isolation_level": worst.get("trx_isolation_level")}))
    verdict_unknown_reason = None
    if null_detail_rows:
        findings.append(_finding(
            "MY11-DETAIL-NULL-FIELDS", "info",
            "상세 행 {}개에서 rows_locked/rows_modified/scan_overhead_locks 가 NULL 또는 비수치다. 0 으로 바꾸지 않고 "
            "후보 선택에서 제외했다.".format(len(null_detail_rows)),
            {"conn_ids": null_detail_rows[:10]}))
        if not detected:
            verdict_unknown_reason = ("상세 행 일부의 잠금/변경 수치가 NULL — 미관측 행이 있어 '후보 없음'을 말하지 않는다")

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "MY11-SCAN-OVERHEAD 후보가 있고, 실행계획이 풀스캔·비선택적 접근(type=ALL 또는 넓은 range, "
                     "key=NULL)이며 인덱스 정의에도 조건 컬럼 인덱스가 없음이 함께 확인된 경우",
             "action": "WHERE 등치 조건 컬럼에 인덱스 추가",
             "tool": "create_index_online(schema_name, table_name, columns=[<등치 조건 컬럼>])",
             "requires_approval": True,
             "precondition": "get_top_queries() 또는 소유자 제공 원문으로 EXPLAIN(FORMAT=TREE) 확인 — "
                             "이 도구는 SQL 리터럴을 마스킹해 반환하므로 컬럼명을 추측하지 않는다",
             "expected_effect": "같은 UPDATE 에서 rows_locked 가 rows_modified 수준으로 축소"},
            {"when": "같은 시간창에 행 잠금 대기 엣지도 함께 관측되는 경우",
             "action": "케이스 14(연쇄 블로킹) 진단을 먼저 수행해 조치 대상 세션을 구분",
             "tool": "diagnose_workshop_case(engine='mysql', case_id=14)",
             "requires_approval": False},
        ],
        "do_not": [
            "rows_locked - rows_modified 격차만으로 인덱스 부재를 확정하거나 인덱스 생성을 제안하지 않는다(후보 증거).",
            "잠금 과잉만 근거로 해당 세션을 KILL 하지 않는다 — 업무 트랜잭션 롤백 비용이 발생하고 원인은 남는다.",
            "격리수준을 전역으로 낮추는 조치를 이 진단만으로 제안하지 않는다(애플리케이션 정합성 영향).",
            "인덱스 추가는 승인 경로를 통한 create_index_online 으로만 수행한다. 이 도구는 쓰기를 하지 않는다.",
        ],
    }

    before = {"max_scan_overhead_locks": (worst or {}).get("scan_overhead_locks"),
              "rows_modified": (worst or {}).get("rows_modified"),
              "conn_id": (worst or {}).get("conn_id"),
              "cause_status": cause_status}
    after_checks = [
        {"source": "canonical mysql_std_scan_overhead_locks",
         "how": "diagnose_workshop_case(engine='mysql', case_id=11) 재실행",
         "expect": "동일 패턴 문장에서 scan_overhead_locks 가 rows_modified 수준으로 감소"},
        {"source": "information_schema.innodb_trx",
         "how": "같은 도구의 trx_detail",
         "expect": "lock_structs / rows_locked 감소, trx_age_seconds 가 짧아짐"},
    ]
    assessment = {
        "cause_status": cause_status,
        "index_absence_confirmed": False,
        "lock_to_modify_ratio": ratio,
        "thresholds": _MY11_THRESHOLDS,
        "severity_calibration": "unverified",
        "contention_evidence": "not_collected_in_case_11 — 대기자 영향은 케이스 14 / get_locking_details 로 같은 시간창에 확인",
        "null_detail_rows": len(null_detail_rows),
    }
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# MySQL 12 — Temp Table Attribution
# ─────────────────────────────────────────────────────────────────────────────
# canonical(mysql_std_statement_attrib_by_user)은 계정별 누적 tmp_disk_tables 를 준다.
# "왜 그 계정만" 인지는 세션 변수 차이라서, 계정별 tmp_table_size 범위를 함께 읽는다.
_MY12_SESSION_VARS = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  t.PROCESSLIST_USER AS user_name,
  v.VARIABLE_NAME AS variable_name,
  MIN(CAST(v.VARIABLE_VALUE AS UNSIGNED)) AS min_bytes,
  MAX(CAST(v.VARIABLE_VALUE AS UNSIGNED)) AS max_bytes,
  COUNT(*) AS thread_count
FROM performance_schema.variables_by_thread v
JOIN performance_schema.threads t ON t.THREAD_ID = v.THREAD_ID
WHERE v.VARIABLE_NAME IN ('tmp_table_size', 'max_heap_table_size')
  AND t.PROCESSLIST_USER IS NOT NULL
GROUP BY user_name, variable_name
ORDER BY user_name, variable_name
LIMIT 40
"""


# canonical 정의(standard.yaml)의 LIMIT. 행 수가 여기에 닿으면 빠진 계정은 0 이 아니라 미관측이다.
_MY12_CANONICAL_TOP_N = 10
_MY12_COUNTERS = ("tmp_disk_tables", "tmp_tables", "statements")
# 두 호출 사이 증가 후보 계산용 직전 스냅샷. 공개 도구 인자를 늘리지 않기 위해 같은 프로세스의
# 이전 호출 결과를 baseline 으로 재사용한다(재시작·다른 워커에서는 소실 → NO_BASELINE).
_MY12_BASELINE_MAX_TARGETS = 32
_my12_baselines = {}
_my12_baseline_lock = threading.Lock()
_my12_clock = time.monotonic


def _my12_counters(row) -> dict:
    return {name: _opt_num(row.get(name)) for name in _MY12_COUNTERS}


_MY12_ASSUMPTIONS = (
    "통계 연속성은 증명되지 않았다: 카운터 감소는 리셋 '의심' 신호일 뿐이고, 감소가 없어도 두 호출 사이에 "
    "리셋 후 직전 값을 넘어섰을 수 있다(uptime·리셋 시각을 읽지 않는다).",
    "baseline 은 DB 가 보증한 관측이 아니라 같은 프로세스의 직전 호출 수집값이다(호출자 무관). "
    "재시작·다른 워커에서는 없고, 키는 (대상 db_identifier, engine, incident_id, collector SQL sha256) 이다. "
    "failover·인스턴스 재기동·사용자 재생성은 키로 구분하지 못한다.",
    "수집 실패가 나면 그 대상의 baseline 을 버린다(실패 구간을 시간창에 포함하지 않는다).",
    "시간창은 time.monotonic() 차이다. 벽시계(epoch)는 참고용이며 역행해도 창 계산에 쓰지 않는다.",
    "상위 N 밖 사용자는 0 이 아니라 미관측이다.",
)


def _my12_snapshot(rows, now_mono: float, now_epoch: float) -> dict:
    users, duplicates = {}, set()
    for r in rows:
        name = r.get("user_name")
        if name in users:
            duplicates.add(name)
        users[name] = _my12_counters(r)
    return {"observed_monotonic": now_mono, "observed_epoch": now_epoch,
            "users": users, "duplicate_users": sorted(duplicates, key=str)}


def _my12_baseline_valid(previous) -> bool:
    if not isinstance(previous, dict) or not isinstance(previous.get("users"), dict):
        return False
    if _opt_num(previous.get("observed_monotonic")) is None:
        return False
    return all(isinstance(v, dict) and all(c in v for c in _MY12_COUNTERS)
               for v in previous["users"].values())


def _my12_discard_baselines(baseline_target) -> int:
    """수집 실패·권한 실패 뒤 복구된 첫 값을 긴 시간창 증가로 보지 않도록 그 대상 baseline 을 버린다."""
    if not baseline_target:
        return 0
    with _my12_baseline_lock:
        stale = [k for k in _my12_baselines if k[0] == baseline_target]
        for k in stale:
            _my12_baselines.pop(k, None)
    return len(stale)


def _my12_temporal(baseline_key, rows, now_mono: float = None, now_epoch: float = None) -> dict:
    """직전 스냅샷과 비교한 사용자별 증가량. 리셋·상위 N 탈락·결측은 증가 0 으로 바꾸지 않는다."""
    now_mono = _my12_clock() if now_mono is None else now_mono
    now_epoch = time.time() if now_epoch is None else now_epoch
    snapshot = _my12_snapshot(rows, now_mono, now_epoch)
    current = snapshot["users"]
    temporal = {"baseline_scope": "in_process_previous_call", "top_n_limit": _MY12_CANONICAL_TOP_N,
                "top_n_limit_reached": len(rows) >= _MY12_CANONICAL_TOP_N, "per_user": {},
                "statistics_continuity": "unproven", "assumptions": list(_MY12_ASSUMPTIONS),
                "window_seconds": None}
    with _my12_baseline_lock:
        previous = _my12_baselines.get(baseline_key) if baseline_key else None
        if baseline_key:
            if baseline_key not in _my12_baselines and len(_my12_baselines) >= _MY12_BASELINE_MAX_TARGETS:
                _my12_baselines.pop(next(iter(_my12_baselines)))
            _my12_baselines[baseline_key] = snapshot
    if previous is None:
        temporal.update({"status": "NO_BASELINE_CUMULATIVE_ONLY",
                         "note": "이 대상의 직전 스냅샷이 없다. 누적값은 리셋 이후 합계이며 현재 시간창 증가가 아니다. "
                                 "같은 도구를 간격을 두고 다시 호출하면 두 호출 사이 증가 후보를 계산한다(연속성 미증명)"})
        return temporal
    if not _my12_baseline_valid(previous):
        temporal.update({"status": "BASELINE_INVALID",
                         "note": "직전 스냅샷에 관측 필드(시각·카운터)가 없어 비교하지 않는다"})
        return temporal
    elapsed = now_mono - previous["observed_monotonic"]
    temporal["wall_clock_regressed"] = (_opt_num(previous.get("observed_epoch")) is not None
                                        and now_epoch < previous["observed_epoch"])
    if not elapsed > 0:
        temporal.update({"status": "CLOCK_NOT_ADVANCING",
                         "note": "직전 스냅샷과 같은 시각(동시 호출) — 시간창이 없어 증가량을 계산하지 않는다"})
        return temporal
    reset_suspected = False
    duplicates = set(previous.get("duplicate_users") or []) | set(snapshot["duplicate_users"])
    for user in sorted(set(previous["users"]) | set(current), key=str):
        before, now = previous["users"].get(user), current.get(user)
        if user in duplicates:
            entry = {"status": "DUPLICATE_USER_ROWS", "note": "같은 사용자명 행이 둘 이상 — 귀속 불가"}
        elif now is None:
            entry = {"status": "MISSING_NOW", "note": "상위 N 탈락 또는 카운터 리셋 — 0 이 아니라 미관측"}
        elif before is None:
            entry = {"status": "NEW_IN_SAMPLE", "note": "직전 표본에 없던 사용자 — 증가량 계산 불가"}
        elif any(now[c] is None or before[c] is None for c in _MY12_COUNTERS):
            entry = {"status": "COUNTER_MISSING"}
        elif any(now[c] < before[c] for c in _MY12_COUNTERS):
            entry = {"status": "DECREASED_RESET_SUSPECTED",
                     "note": "감소는 리셋 의심일 뿐 확인이 아니다 — 이 구간 증가량을 계산하지 않는다"}
            reset_suspected = True
        else:
            entry = {"status": "OK", "continuity": "unproven"}
            entry.update({"{}_delta".format(c): now[c] - before[c] for c in _MY12_COUNTERS})
        temporal["per_user"][user] = entry
    temporal["window_seconds"] = round(elapsed, 1)
    temporal["status"] = "COUNTER_RESET_SUSPECTED" if reset_suspected else "DELTA_OBSERVED"
    return temporal


def _diagnose_mysql_12(cur, baseline_target=None) -> dict:
    sources = {
        "statement_attrib_by_user": _canonical_source(cur, "mysql_std_statement_attrib_by_user"),
        "session_vars_by_user": _native_source(cur, "performance_schema.variables_by_thread",
                                               _MY12_SESSION_VARS, "mysql"),
    }
    required = ("statement_attrib_by_user",)
    degraded = _degraded(sources, required)

    canonical = sources["statement_attrib_by_user"]
    attrib_rows = canonical.get("rows") or []
    offenders = [r for r in attrib_rows if (_opt_num(r.get("tmp_disk_tables")) or 0) > 0]
    peers = [r for r in attrib_rows
             if (_opt_num(r.get("statements")) or 0) > 0 and _opt_num(r.get("tmp_disk_tables")) == 0]
    offenders.sort(key=lambda r: _num(r.get("tmp_disk_tables")), reverse=True)

    if canonical.get("status") == "OK":
        key = (baseline_target, canonical.get("sql_sha256")) if baseline_target else None
        temporal = _my12_temporal(key, attrib_rows)
    else:
        discarded = _my12_discard_baselines(baseline_target)
        temporal_discard = {"baseline_discarded": discarded}
        temporal = {"status": "UNKNOWN: canonical_not_collected", "per_user": {}, "window_seconds": None,
                    "statistics_continuity": "unproven", "assumptions": list(_MY12_ASSUMPTIONS)}
        temporal.update(temporal_discard)

    var_by_user = {}
    for row in sources["session_vars_by_user"].get("rows") or []:
        var_by_user.setdefault(row.get("user_name"), {})[row.get("variable_name")] = {
            "min_bytes": row.get("min_bytes"), "max_bytes": row.get("max_bytes"),
            "thread_count": row.get("thread_count")}

    window_offenders = sorted(
        [(u, e) for u, e in temporal["per_user"].items()
         if e.get("status") == "OK" and e.get("tmp_disk_tables_delta", 0) > 0],
        key=lambda item: item[1]["tmp_disk_tables_delta"], reverse=True)
    detected = temporal["status"] == "DELTA_OBSERVED" and bool(window_offenders)
    uncomputed = sorted((u for u, e in temporal["per_user"].items() if e.get("status") != "OK"), key=str)
    verdict_unknown_reason = None
    if temporal["status"] != "DELTA_OBSERVED":
        verdict_unknown_reason = (
            "두 호출 사이 증가 증거 없음({}): 누적 카운터>0 은 현재 사고의 증거가 아니고, 누적 0·NULL 도 "
            "현재 정상의 증거가 아니다".format(temporal["status"]))
    elif temporal["status"] == "DELTA_OBSERVED" and not window_offenders and uncomputed:
        verdict_unknown_reason = (
            "증가량 미산출 사용자 {} — 계산된 사용자에 증가가 없다는 것만으로 '증가 없음'을 말하지 않는다".format(
                uncomputed[:10]))

    findings = []
    if offenders:
        top = offenders[0]
        findings.append(_finding(
            "MY12-TMP-DISK-ATTRIB", "info",
            "사용자명 '{}'(USER 기준·호스트 미구분) 의 누적 디스크 임시테이블 {:.0f}건(임시테이블 {:.0f}건, "
            "조사행 {}). 리셋 이후 누적 분포이며 현재 시간창 증가가 아니다. 이 집계에는 SQL·digest 축이 "
            "없어 어떤 SQL 이 만들었는지, 다른 사용자와 같은 SQL 인지 입증하지 않는다 — 사용자명 단위 후보일 뿐이다.".format(
                top.get("user_name"), _num(top.get("tmp_disk_tables")),
                _num(top.get("tmp_tables")),
                "미관측" if _opt_num(top.get("rows_examined")) is None
                else "{:.0f}건".format(_opt_num(top.get("rows_examined")))),
            {"user_name": top.get("user_name"),
             "tmp_disk_tables": top.get("tmp_disk_tables"),
             "tmp_tables": top.get("tmp_tables"),
             "statements": top.get("statements"),
             "counter_semantics": "cumulative_since_reset",
             "current_connection_session_variables": var_by_user.get(top.get("user_name"))}))
    if window_offenders:
        findings.append(_finding(
            "MY12-WINDOW-DELTA", "info",
            "이 프로세스의 직전 호출과 현재 호출 사이({}초) 디스크 임시테이블 카운터가 증가한 사용자명 {}. "
            "두 호출 사이 후보 증가이며 DB 가 보증한 기간 delta 나 현재 사고 원인 확정이 아니다(양의 리셋 미검출, "
            "통계 연속성 미증명). 같은 사용자의 다른 SQL 이 섞일 수 있어 사용자명 귀속까지만 "
            "말한다 — 동일 SQL 실행 여부는 메트릭 밖 실행 로그로 확인한다.".format(
                temporal.get("window_seconds"), [u for u, _ in window_offenders[:3]]),
            {"window_seconds": temporal.get("window_seconds"),
             "statistics_continuity": "unproven",
             "per_user": {u: e for u, e in window_offenders[:10]}}))
    if temporal["status"] == "NO_BASELINE_CUMULATIVE_ONLY":
        findings.append(_finding(
            "MY12-TEMPORAL-EVIDENCE-MISSING", "info",
            "이 대상의 직전 스냅샷이 없어 두 호출 사이 증가 후보를 계산하지 못했다(판정 UNKNOWN). 같은 도구를 일정 간격 후 다시 "
            "호출하면 증가 후보를 계산한다(프로세스 메모리 baseline — 재시작·다른 워커에서는 소실).",
            {"temporal_status": temporal["status"]}))
    if temporal["status"] == "COUNTER_RESET_SUSPECTED":
        findings.append(_finding(
            "MY12-COUNTER-RESET-SUSPECTED", "info",
            "일부 사용자 카운터가 직전 스냅샷보다 작다 — performance_schema 리셋·재시작·요약행 축출 '의심'이며 "
            "리셋 확인은 아니다. 이 구간의 증가량으로 원인을 판정하지 않는다.",
            {u: e for u, e in temporal["per_user"].items() if e.get("status") == "DECREASED_RESET_SUSPECTED"}))
    if temporal.get("top_n_limit_reached") or any(
            e.get("status") == "MISSING_NOW" for e in temporal["per_user"].values()):
        findings.append(_finding(
            "MY12-TOP-N-LIMIT", "info",
            "상시 집계는 상위 {}개 사용자명만 반환한다. 목록에서 빠진 사용자는 0 이 아니라 미관측이다.".format(
                _MY12_CANONICAL_TOP_N),
            {"row_count": len(attrib_rows),
             "missing_now": [u for u, e in temporal["per_user"].items() if e.get("status") == "MISSING_NOW"]}))
    if offenders and peers:
        findings.append(_finding(
            "MY12-CONTROL-ACCOUNT", "info",
            "대조 계정 {} 은 문장을 실행했지만 누적 디스크 임시테이블이 0건이다. 두 계정이 같은 SQL 을 "
            "실행했는지는 이 지표로 알 수 없으므로 '세션 설정 차이' 는 가설로만 둔다.".format(
                [p.get("user_name") for p in peers[:3]]),
            {"peer_users": [{"user_name": p.get("user_name"),
                             "statements": p.get("statements"),
                             "current_connection_session_variables": var_by_user.get(p.get("user_name"))}
                            for p in peers[:3]]}))
    if offenders and sources["session_vars_by_user"].get("status") != "OK":
        findings.append(_finding(
            "MY12-VARS-UNAVAILABLE", "info",
            "계정별 tmp_table_size 비교값을 읽지 못했다({}). 계정 귀속은 남지만 "
            "'세션 설정 차이' 결론은 이 표본만으로 확정하지 않는다.".format(
                sources["session_vars_by_user"].get("status")),
            {"status": sources["session_vars_by_user"].get("status")}))

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "MY12-WINDOW-DELTA 의 계정이 리포트/배치 계정이고, 같은 SQL·당시 세션 설정이 실행 로그로 "
                     "확인됐으며 대조 계정은 두 호출 사이 증가 후보가 없는 경우",
             "action": "해당 계정(또는 그 애플리케이션 커넥션)의 tmp_table_size / max_heap_table_size 를 "
                       "업무 요건에 맞게 조정하거나, 리포트 쿼리를 집계 축소·인덱스 활용으로 수정",
             "tool": None,
             "requires_approval": True,
             "owner": "DB 파라미터·계정 설정 변경은 이 에이전트의 조치 도구 범위 밖(운영자 작업)",
             "expected_effect": "해당 계정의 tmp_disk_tables 증가 중단"},
            {"when": "누적값만 있고 시간창 증가량이 없는 경우",
             "action": "같은 도구를 일정 간격 후 재호출해 두 호출 사이 증가 후보를 확보한 뒤 실행 로그와 함께 판단",
             "tool": "diagnose_workshop_case(engine='mysql', case_id=12)",
             "requires_approval": False},
            {"when": "계정별 세션 변수 값이 모두 동일한 경우",
             "action": "원인을 세션 설정이 아닌 쿼리 형태(ORDER BY/GROUP BY 대상 컬럼 크기, BLOB/TEXT 사용)로 재조사",
             "tool": "get_top_queries()",
             "requires_approval": False},
        ],
        "do_not": [
            "누적 카운터>0 만으로 현재 사고나 책임 계정을 단정하지 않는다.",
            "현재 접속의 세션 변수를 과거 종료 세션의 설정으로 보고하지 않는다.",
            "전역 tmp_table_size 를 일괄 상향하지 않는다 — 동시 세션 수만큼 메모리 사용이 늘어난다.",
            "동일 다이제스트를 근거로 '문제 SQL' 을 지목하지 않는다. 이 케이스의 구분축은 계정이다.",
            "누적 통계값을 특정 시간창의 증가분으로 바꿔 보고하지 않는다.",
        ],
    }

    before = {"top_offender": (offenders[0].get("user_name") if offenders else None),
              "tmp_disk_tables": (offenders[0].get("tmp_disk_tables") if offenders else None),
              "temporal_status": temporal["status"]}
    after_checks = [
        {"source": "canonical mysql_std_statement_attrib_by_user",
         "how": "diagnose_workshop_case(engine='mysql', case_id=12) 재실행",
         "expect": "해당 계정의 tmp_disk_tables_delta 가 0(누적값이므로 '감소'가 아니라 '증가 정지'로 확인)"},
        {"source": "performance_schema.variables_by_thread",
         "how": "같은 도구의 session_vars_by_user",
         "expect": "조정한 계정의 현재 접속 tmp_table_size 가 의도한 값으로 관측됨"},
    ]
    assessment = {"temporal_evidence": temporal,
                  "observed_increase_candidate": detected,
                  "claim_level": "candidate_only" if detected else "none",
                  "current_incident_claimed": False,
                  "root_cause_claimed": False,
                  "same_sql_attribution_proven": False,
                  "attribution_scope": "user_name_only_host_not_distinguished",
                  "statistics_continuity": "unproven",
                  "session_variables_scope": "current_connections_only"}
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# MySQL 13 — MDL Queue (root 보유자 vs 중간 DDL vs 줄 선 읽기)
# ─────────────────────────────────────────────────────────────────────────────
# canonical 두 지표는 pending 수와 락 종류 분포만 준다. "누가 큐를 만들었나"를
# 고르려면 보유/대기 주체(스레드·계정·대기 시간)가 필요하므로 그만 추가로 읽는다.
_MY13_MDL_DETAIL = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  ml.OBJECT_TYPE AS object_type,
  ml.OBJECT_SCHEMA AS object_schema,
  ml.OBJECT_NAME AS object_name,
  ml.LOCK_TYPE AS lock_type,
  ml.LOCK_STATUS AS lock_status,
  ml.LOCK_DURATION AS lock_duration,
  t.PROCESSLIST_ID AS conn_id,
  t.PROCESSLIST_USER AS conn_user,
  t.PROCESSLIST_STATE AS conn_state,
  t.PROCESSLIST_TIME AS conn_seconds,
  LEFT(t.PROCESSLIST_INFO, 200) AS observed_sql
FROM performance_schema.metadata_locks ml
LEFT JOIN performance_schema.threads t ON t.THREAD_ID = ml.OWNER_THREAD_ID
WHERE EXISTS (
  SELECT 1 FROM performance_schema.metadata_locks p
   WHERE p.LOCK_STATUS = 'PENDING'
     AND p.OBJECT_TYPE = ml.OBJECT_TYPE
     AND COALESCE(p.OBJECT_SCHEMA, '') = COALESCE(ml.OBJECT_SCHEMA, '')
     AND COALESCE(p.OBJECT_NAME, '') = COALESCE(ml.OBJECT_NAME, '')
)
ORDER BY CASE WHEN ml.LOCK_STATUS = 'PENDING' THEN 0 ELSE 1 END, t.PROCESSLIST_TIME DESC, t.PROCESSLIST_ID
LIMIT 40
"""

# MDL 계측이 꺼져 있으면 metadata_locks 가 비어 보인다 → '대기 없음'이 아니라 미계측.
_MY13_MDL_INSTRUMENT = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  NAME AS instrument_name,
  ENABLED AS enabled
FROM performance_schema.setup_instruments
WHERE NAME = 'wait/lock/metadata/sql/mdl'
LIMIT 1
"""

# PENDING 으로 요청되면 뒤의 SHARED 요청을 막는 배타 계열 락
_MDL_EXCLUSIVE_TYPES = ("EXCLUSIVE", "SHARED_NO_READ_WRITE", "SHARED_UPGRADABLE")

_MDL_ROLE_BUCKETS = {
    "root_holder_candidate": "root_holder_candidates",
    "pending_ddl_middle": "pending_ddl_middle",
    "queued_waiter": "queued_waiters",
    "owner_unidentified": "owner_unidentified",
    "other": "other",
}


def _mdl_object_label(row) -> str:
    return "{}:{}.{}".format(row.get("object_type"), row.get("object_schema"), row.get("object_name"))


def _classify_mdl_rows(rows):
    """
    MDL 행을 **객체별로** 역할 분류한다. 서로 다른 객체의 행을 하나의 대기열로 섞지 않는다.

    DDL 세션은 같은 객체에 SHARED_UPGRADABLE(GRANTED) 과 EXCLUSIVE(PENDING) 을 동시에 가지므로,
    먼저 그 객체에서 배타 요청을 PENDING 으로 가진 연결을 중간 DDL 로 확정한 뒤에 나머지
    GRANTED 보유자를 root 후보로 본다. 소유 연결을 알 수 없는 행은 어느 역할에도 넣지 않는다.
    """
    by_object = {}
    for row in rows:
        by_object.setdefault(_mdl_object_label(row), []).append(row)

    roles = {bucket: [] for bucket in _MDL_ROLE_BUCKETS.values()}
    objects = []
    for label, obj_rows in by_object.items():
        pending_exclusive, pending_any = set(), set()
        for row in obj_rows:
            if (row.get("lock_status") or "").upper() == "PENDING" and row.get("conn_id") is not None:
                pending_any.add(row.get("conn_id"))
                if (row.get("lock_type") or "").upper() in _MDL_EXCLUSIVE_TYPES:
                    pending_exclusive.add(row.get("conn_id"))
        summary = {"object": label, "holder_candidate_conn_ids": set(), "pending_ddl_conn_ids": set(),
                   "queued_waiter_conn_ids": set(), "owner_unidentified_rows": 0}
        for row in obj_rows:
            status = (row.get("lock_status") or "").upper()
            conn_id = row.get("conn_id")
            if conn_id is None:
                role = "owner_unidentified"
                summary["owner_unidentified_rows"] += 1
            elif conn_id in pending_exclusive:
                role = "pending_ddl_middle"
                summary["pending_ddl_conn_ids"].add(conn_id)
            elif status == "GRANTED" and conn_id not in pending_any:
                role = "root_holder_candidate"
                summary["holder_candidate_conn_ids"].add(conn_id)
            elif status == "PENDING":
                role = "queued_waiter"
                summary["queued_waiter_conn_ids"].add(conn_id)
            else:
                role = "other"
            entry = dict(row)
            entry["role"] = role
            entry["object"] = label
            roles[_MDL_ROLE_BUCKETS[role]].append(entry)
        for key in ("holder_candidate_conn_ids", "pending_ddl_conn_ids", "queued_waiter_conn_ids"):
            summary[key] = sorted(summary[key], key=str)
        summary["ddl_order"] = ("not_reconstructable_without_observed_sql_and_time"
                                if len(summary["pending_ddl_conn_ids"]) > 1 else "single_or_none")
        objects.append(summary)
    roles["objects"] = objects
    return roles


def _diagnose_mysql_13(cur) -> dict:
    sources = {
        "metadata_lock_pending": _canonical_source(cur, "mysql_rt_metadata_lock_pending"),
        "mdl_contention_by_type": _canonical_source(cur, "mysql_std_mdl_contention_by_type"),
        "mdl_instrument": _native_source(cur, "performance_schema.setup_instruments",
                                         _MY13_MDL_INSTRUMENT, "mysql"),
        "mdl_detail": _native_source(cur, "performance_schema.metadata_locks",
                                     _MY13_MDL_DETAIL, "mysql"),
    }
    required = ("metadata_lock_pending",)
    degraded = _degraded(sources, required)

    instrument = sources["mdl_instrument"]
    instrument_rows = instrument.get("rows") or []
    instrument_state = "UNKNOWN"
    if instrument.get("status") == "OK":
        if not instrument_rows:
            instrument_state = "NOT_FOUND"
        elif str(instrument_rows[0].get("enabled") or "").upper() == "YES":
            instrument_state = "ENABLED"
        else:
            instrument_state = "DISABLED"
            degraded = degraded + ["mdl_instrument:disabled"]

    pending_rows = sources["metadata_lock_pending"].get("rows") or []
    pending = pending_rows[0] if pending_rows else {}
    pending_count = _opt_num(pending.get("pending_count"))
    pending_objects = _opt_num(pending.get("pending_objects"))
    max_pending_seconds = _opt_num(pending.get("max_pending_seconds"))

    detail = sources["mdl_detail"]
    detail_rows = detail.get("rows") or []
    roles = _classify_mdl_rows(detail_rows)
    objects = roles.pop("objects")
    detail_complete = detail.get("status") == "OK" and bool(detail_rows) and not detail.get("truncated")
    detected = bool(pending_count) and pending_count > 0
    verdict_unknown_reason = None
    if not degraded and pending_rows and pending_count is None:
        verdict_unknown_reason = "pending_count 미관측(NULL) — 0 으로 바꾸지 않는다"

    findings = []
    if detected:
        findings.append(_finding(
            "MY13-MDL-PENDING", "high",
            "메타데이터 락 PENDING {:.0f}건(객체 {}개). MDL wait event·대기 SQL 은 DI/PI 등 표준 계층에서도 보일 수 "
            "있지만, 같은 객체의 보유·대기 역할은 상시 집계(COUNT/MAX, 객체 라벨 없음)로 알 수 없다. "
            "max_pending_seconds={} 는 PENDING 요청 세션의 PROCESSLIST_TIME 최댓값이며 실제 MDL 대기시간이나 "
            "그 하한을 보증하지 않는다.".format(
                pending_count, "미관측" if pending_objects is None else "{:.0f}".format(pending_objects),
                "미관측" if max_pending_seconds is None else "{:.0f}".format(max_pending_seconds)),
            {"pending_count": pending_count, "pending_objects": pending_objects,
             "max_pending_seconds": max_pending_seconds,
             "max_pending_seconds_semantics": "requester PROCESSLIST_TIME, not MDL wait duration",
             "lock_type_distribution": sources["mdl_contention_by_type"].get("rows")}))
    if instrument_state in ("DISABLED", "NOT_FOUND", "UNKNOWN"):
        findings.append(_finding(
            "MY13-INSTRUMENT-UNCONFIRMED" if instrument_state != "DISABLED" else "MY13-INSTRUMENT-DISABLED",
            "info",
            "MDL 계측(wait/lock/metadata/sql/mdl) 상태: {} ({}). 계측이 꺼져 있으면 metadata_locks 가 비어 보여도 "
            "'대기 없음'이 아니라 미계측이다. 비활성이 확인되면 판정을 유보한다(계측 변경은 이 도구 범위 밖).".format(
                instrument_state, instrument.get("status")),
            {"instrument_state": instrument_state, "rows": instrument_rows}))
    if roles["pending_ddl_middle"]:
        findings.append(_finding(
            "MY13-MIDDLE-DDL", "high",
            "같은 객체에 배타 락을 PENDING 으로 요청한 중간 DDL 연결 {}. 이 요청이 그 객체의 큐 앞을 막아 "
            "뒤에 들어온 평범한 SELECT 까지 대기하게 만든다(중간 고리).".format(
                sorted({r.get("conn_id") for r in roles["pending_ddl_middle"]}, key=str)),
            [{"conn_id": r.get("conn_id"), "conn_user": r.get("conn_user"), "object": r.get("object"),
              "lock_type": r.get("lock_type"), "lock_status": r.get("lock_status"),
              "conn_seconds": r.get("conn_seconds")}
             for r in roles["pending_ddl_middle"][:10]]))
    if roles["root_holder_candidates"]:
        findings.append(_finding(
            "MY13-ROOT-HOLDER", "high" if detail_complete else "info",
            "PENDING 요청이 있는 객체에서 락을 GRANTED 로 보유 중인 root 후보 연결 {}. 객체별로 판단하며, "
            "다른 보유자·표본 절단 가능성이 있으므로 소유자 확인 전에는 단일 원인으로 확정하지 않는다. "
            "중간 DDL 만 제거하고 이 보유가 남으면 같은 증상이 재발할 수 있다.{}".format(
                sorted({r.get("conn_id") for r in roles["root_holder_candidates"]}, key=str),
                "" if detail_complete else " 상세가 절단·미완이라 심각도는 보류한다(severity deferred)."),
            [{"conn_id": r.get("conn_id"), "conn_user": r.get("conn_user"), "object": r.get("object"),
              "lock_type": r.get("lock_type"), "conn_state": r.get("conn_state"),
              "conn_seconds": r.get("conn_seconds"), "observed_sql": r.get("observed_sql")}
             for r in roles["root_holder_candidates"][:10]]))
    if roles["queued_waiters"]:
        findings.append(_finding(
            "MY13-QUEUED-READERS", "medium",
            "DDL 요청 뒤에서 대기 중인 읽기/일반 요청 {}건 — '읽기라서 안전하다'는 통념이 "
            "깨지는 지점이다.".format(len(roles["queued_waiters"])),
            [{"conn_id": r.get("conn_id"), "object": r.get("object"), "lock_type": r.get("lock_type"),
              "conn_seconds": r.get("conn_seconds")} for r in roles["queued_waiters"][:10]]))
    if len(objects) > 1 or (pending_objects or 0) > 1:
        findings.append(_finding(
            "MY13-MULTI-OBJECT", "info",
            "PENDING 이 여러 객체에 걸쳐 있다(상세 {}개, 집계 {}). 객체별 보유·대기 구조를 따로 보고하며 "
            "합계를 한 객체의 복합 대기열로 해석하지 않는다.".format(
                len(objects), "미관측" if pending_objects is None else int(pending_objects)),
            objects[:10]))
    ambiguous_order = [o for o in objects if o["ddl_order"] != "single_or_none"]
    if ambiguous_order:
        findings.append(_finding(
            "MY13-DDL-ORDER-UNKNOWN", "info",
            "한 객체에 PENDING DDL 연결이 여럿이다. 관찰 가능한 SQL 과 시각이 없으면 정확한 순서는 재구성하지 않는다.",
            [{"object": o["object"], "pending_ddl_conn_ids": o["pending_ddl_conn_ids"]}
             for o in ambiguous_order[:10]]))
    if roles["owner_unidentified"]:
        findings.append(_finding(
            "MY13-OWNER-UNIDENTIFIED", "info",
            "소유 연결을 알 수 없는 MDL 행 {}건(threads 조인 실패·백그라운드 스레드). 이 행은 root 후보에서 "
            "제외했으며, 그 객체의 보유 구조는 불완전하다.".format(len(roles["owner_unidentified"])),
            [{"object": r.get("object"), "lock_type": r.get("lock_type"), "lock_status": r.get("lock_status")}
             for r in roles["owner_unidentified"][:10]]))
    if detected and detail.get("status") == "OK" and detail.get("truncated"):
        findings.append(_finding(
            "MY13-DETAIL-TRUNCATED", "info",
            "MDL 상세가 행 상한({})에 닿았다. 보이지 않는 보유자가 있을 수 있어 root 후보 목록은 불완전하다.".format(
                _ROW_LIMIT),
            {"row_count": detail.get("row_count")}))
    if detected and detail.get("status") == "OK" and not detail_rows:
        findings.append(_finding(
            "MY13-DETAIL-EMPTY", "info",
            "집계에서는 PENDING 이 관측됐지만 상세 조회 시점에는 행이 없었다(시점 차이·계측·권한 가능성). "
            "보유자를 지목하지 않는다.",
            {"instrument_state": instrument_state}))
    if detected and detail.get("status") != "OK":
        findings.append(_finding(
            "MY13-DETAIL-UNAVAILABLE", "info",
            "PENDING 은 관측됐지만 보유/대기 주체 상세를 읽지 못했다({}). root 보유자를 "
            "지목할 수 없으므로 조치 대상을 추정하지 않는다.".format(detail.get("status")),
            {"status": detail.get("status")}))

    root_conn_ids = sorted({r.get("conn_id") for r in roles["root_holder_candidates"]}, key=str)
    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "MY13-ROOT-HOLDER 가 있고 상세가 절단·누락 없이 수집된 경우 (객체별 root 후보: {}; 상세 완전성: {})".format(
                [{"object": o["object"], "conn_ids": o["holder_candidate_conn_ids"]}
                 for o in objects if o["holder_candidate_conn_ids"]] or "없음", detail_complete),
             "action": "root 후보 트랜잭션의 소유자를 확인해 COMMIT 또는 ROLLBACK 을 요청(수동). "
                       "root 가 해제되면 중간 DDL 이 진행되고 뒤의 대기도 순차 해소될 수 있다",
             "tool": None,
             "requires_approval": True,
             "manual_only_reason": "kill_blocking_query() 는 실행 직전 performance_schema.data_lock_waits "
                                   "기준으로 '행 잠금을 걸고 있는지'를 재확인한다. MDL 보유자는 그 집합에 "
                                   "없으므로 호출해도 status='skipped' 로 끝난다 — MDL 전용 자동 해소 경로는 없다",
             "expected_effect": "mysql_rt_metadata_lock_pending 의 pending_count 가 0 으로 감소"},
            {"when": "DDL 작업 창을 즉시 포기할 수 있는 경우",
             "action": "중간 DDL 세션을 소유자 확인 후 중단(수동)하여 큐를 먼저 비운다",
             "tool": None,
             "requires_approval": True,
             "caution": "큐만 비워지며 root 의 보유는 남는다. 같은 DDL 을 재시도하면 증상이 재발한다"},
        ],
        "do_not": [
            "중간 DDL 만 제거하고 '해결' 로 보고하지 않는다 — root 보유자가 남아 있으면 재발한다.",
            "서로 다른 객체의 PENDING 합계를 한 객체의 대기열로 설명하지 않는다.",
            "MDL 대기를 행 잠금(InnoDB row lock) 대기로 바꿔 설명하지 않는다. 두 대기는 원인·조치가 다르다.",
            "kill_blocking_query 로 MDL 을 해소할 수 있다고 안내하지 않는다(행 잠금 재확인에서 skip 된다).",
            "MDL 계측이 꺼졌거나 상세가 비었을 때 '대기 없음'으로 보고하지 않는다.",
            "ALTER 재시도를 자동 스케줄하지 않는다 — 같은 큐를 다시 만든다.",
        ],
    }

    before = {"pending_count": pending_count, "pending_objects": pending_objects,
              "max_pending_seconds": max_pending_seconds,
              "root_holder_candidate_conn_ids": root_conn_ids}
    after_checks = [
        {"source": "canonical mysql_rt_metadata_lock_pending",
         "how": "diagnose_workshop_case(engine='mysql', case_id=13) 재실행",
         "expect": "pending_count=0, pending_objects=0"},
        {"source": "performance_schema.metadata_locks 상세",
         "how": "같은 도구의 mdl_detail",
         "expect": "root_holder_candidates 와 queued_waiters 가 비어 있음"},
    ]
    assessment = {"objects": objects, "detail_complete": detail_complete,
                  "instrument_state": instrument_state,
                  "root_status": ("candidate" if root_conn_ids and detail_complete
                                  else "incomplete_candidate_only" if root_conn_ids else "not_identified")}
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks,
            "roles": {k: len(v) for k, v in roles.items()}}

# ─────────────────────────────────────────────────────────────────────────────
# MySQL 14 — Lock Chain (root blocker vs 중간 고리)
# ─────────────────────────────────────────────────────────────────────────────
# canonical(mysql_rt_lock_wait_edges)은 edge_count / chained_blockers 같은 집계만 준다.
# 조치 대상(어느 연결을 풀어야 전체가 풀리는가)은 엣지 상세가 있어야 고를 수 있다.
_MY14_EDGE_DETAIL = """
SELECT /*+ MAX_EXECUTION_TIME(15000) */
  w.REQUESTING_THREAD_ID AS waiter_thread_id,
  w.BLOCKING_THREAD_ID AS blocker_thread_id,
  rt.trx_mysql_thread_id AS waiter_conn_id,
  bt.trx_mysql_thread_id AS blocker_conn_id,
  rq.OBJECT_SCHEMA AS object_schema,
  rq.OBJECT_NAME AS object_name,
  rq.LOCK_TYPE AS lock_type,
  rq.LOCK_MODE AS lock_mode,
  TIMESTAMPDIFF(SECOND, rt.trx_wait_started, NOW()) AS wait_seconds,
  bt.trx_state AS blocker_trx_state,
  bt.trx_rows_locked AS blocker_rows_locked,
  bt.trx_rows_modified AS blocker_rows_modified,
  LEFT(bt.trx_query, 200) AS blocker_observed_sql,
  LEFT(rt.trx_query, 200) AS waiter_observed_sql
FROM performance_schema.data_lock_waits w
LEFT JOIN performance_schema.data_locks rq
  ON rq.ENGINE = w.ENGINE AND rq.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
LEFT JOIN information_schema.innodb_trx rt ON rt.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
LEFT JOIN information_schema.innodb_trx bt ON bt.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
ORDER BY wait_seconds DESC
LIMIT 40
"""


def _edge_node(row, side: str):
    """
    엣지 끝점 식별자. conn_id(processlist ID)와 thread_id(performance_schema THREAD_ID)는 서로 다른
    네임스페이스이므로 섞지 않는다. 0 같은 거짓값도 유효 식별자로 취급한다.
    """
    conn_id = row.get("{}_conn_id".format(side))
    if conn_id is not None:
        return ("conn", conn_id)
    thread_id = row.get("{}_thread_id".format(side))
    if thread_id is not None:
        return ("thread", thread_id)
    return None


def _node_label(node):
    return node[1] if node[0] == "conn" else "thread:{}".format(node[1])


def _chain_shape(rows, truncated: bool = False, expected_edge_rows=None):
    """
    대기자→차단자 엣지 그래프에서 root 후보(아무도 기다리지 않는 블로커)와 중간 고리(블로커이면서
    대기자)를 가른다. 다중 blocker·분기·순환을 모두 따라가며, 그래프가 절단·단절·순환·신원 혼합이면
    root 를 '완전한 결론'이 아니라 후보로만 둔다. 조회 순간의 스냅샷이다.
    """
    edges = set()
    dropped = 0
    self_loops = 0
    for row in rows:
        waiter, blocker = _edge_node(row, "waiter"), _edge_node(row, "blocker")
        if waiter is None or blocker is None:
            dropped += 1
            continue
        if waiter == blocker:
            self_loops += 1
            continue
        edges.add((waiter, blocker))

    blockers_of, waiters_of = {}, {}
    for waiter, blocker in edges:
        blockers_of.setdefault(waiter, set()).add(blocker)
        waiters_of.setdefault(blocker, set()).add(waiter)
    waiters, blockers = set(blockers_of), set(waiters_of)
    nodes = waiters | blockers

    depth, state, stack, cycles = {}, {}, [], []

    def visit(node):
        state[node] = "active"
        stack.append(node)
        best = 0
        for nxt in sorted(blockers_of.get(node, ()), key=str):
            if state.get(nxt) == "active":
                cycles.append([_node_label(n) for n in stack[stack.index(nxt):]])
                continue
            if state.get(nxt) != "done":
                visit(nxt)
            best = max(best, 1 + depth[nxt])
        depth[node] = best
        stack.pop()
        state[node] = "done"

    for node in sorted(nodes, key=str):
        if node not in state:
            visit(node)

    def downstream(root):
        seen, frontier = set(), [root]
        while frontier:
            for waiter in waiters_of.get(frontier.pop(), ()):
                if waiter not in seen:
                    seen.add(waiter)
                    frontier.append(waiter)
        return seen

    parent = {n: n for n in nodes}

    def find(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for waiter, blocker in edges:
        parent[find(waiter)] = find(blocker)
    components = len({find(n) for n in nodes})

    root_nodes = sorted(blockers - waiters, key=str)
    namespaces = {n[0] for n in nodes}
    incomplete = []
    if truncated:
        incomplete.append("detail_row_limit_reached")
    if dropped:
        incomplete.append("edges_with_unresolved_endpoint:{}".format(dropped))
    if "thread" in namespaces:
        incomplete.append("identity_namespace_thread_id_fallback")
    if cycles:
        incomplete.append("cycle_detected")
    if self_loops:
        incomplete.append("self_loop_rows:{}".format(self_loops))
    if expected_edge_rows is not None and expected_edge_rows != len(rows):
        incomplete.append("aggregate_detail_edge_count_mismatch:{}vs{}".format(
            int(expected_edge_rows), len(rows)))
    return {
        "edges": [(_node_label(w), _node_label(b)) for w, b in sorted(edges, key=str)],
        "roots": [_node_label(n) for n in root_nodes],
        "middles": [_node_label(n) for n in sorted(blockers & waiters, key=str)],
        "max_chain_depth": max((depth[w] for w in waiters), default=0),
        "multi_blocker_waiters": {str(_node_label(w)): [_node_label(b) for b in sorted(bs, key=str)]
                                  for w, bs in blockers_of.items() if len(bs) > 1},
        "root_impact": {str(_node_label(r)): len(downstream(r)) for r in root_nodes},
        "cycles": cycles,
        "components": components,
        "graph_complete": bool(edges) and not incomplete,
        "incomplete_reasons": incomplete,
        "actionable_root_conn_ids": ([n[1] for n in root_nodes if n[0] == "conn"]
                                     if edges and not incomplete else []),
    }


def _diagnose_mysql_14(cur) -> dict:
    sources = {
        "lock_wait_edges": _canonical_source(cur, "mysql_rt_lock_wait_edges"),
        "edge_detail": _native_source(cur, "performance_schema.data_lock_waits",
                                      _MY14_EDGE_DETAIL, "mysql"),
    }
    required = ("lock_wait_edges",)
    degraded = _degraded(sources, required)

    agg_rows = sources["lock_wait_edges"].get("rows") or []
    agg = agg_rows[0] if agg_rows else {}
    edge_count = _opt_num(agg.get("edge_count"))
    chained_blockers = _opt_num(agg.get("chained_blockers"))

    detail = sources["edge_detail"]
    detail_ok = detail.get("status") == "OK"
    shape = _chain_shape(detail.get("rows") or [], truncated=bool(detail.get("truncated")),
                         expected_edge_rows=_opt_num(agg.get("edge_count")) if detail_ok else None)
    if not detail_ok:
        shape["graph_complete"] = False
        shape["incomplete_reasons"].append("edge_detail_unavailable")
        shape["actionable_root_conn_ids"] = []
    detected = (chained_blockers or 0) >= 1 or bool(shape["middles"])
    root_status = ("verifiable_candidate" if shape["graph_complete"] and shape["roots"]
                   else "incomplete_graph_candidate_only" if shape["roots"]
                   else "not_identifiable")

    findings = []
    if (edge_count or 0) > 0:
        findings.append(_finding(
            "MY14-LOCK-EDGES", "medium",
            "행 잠금 대기 엣지 {:.0f}건(블로커 {}, 대기자 {}).".format(
                edge_count,
                *["미관측" if v is None else "{:.0f}".format(v)
                  for v in (_opt_num(agg.get("distinct_blockers")), _opt_num(agg.get("distinct_waiters")))]),
            agg))
    if detected:
        findings.append(_finding(
            "MY14-CHAINED-BLOCKING", "high",
            "hold-and-wait 신호 — 집계 chained_blockers={}(블로커이면서 대기자인 스레드 수), 상세 중간 고리 {}. "
            "집계는 깊이·root 를 보증하지 않는다. 상세 그래프 최대 깊이 {}, 그래프 완전성 {}.".format(
                "미관측" if chained_blockers is None else int(chained_blockers),
                shape["middles"] or "미상", shape["max_chain_depth"],
                shape["graph_complete"]),
            {"chained_blockers": agg.get("chained_blockers"),
             "middle_conn_ids": shape["middles"], "root_candidates": shape["roots"],
             "root_status": root_status, "root_impact": shape["root_impact"],
             "max_chain_depth": shape["max_chain_depth"]}))
    elif (edge_count or 0) > 0:
        findings.append(_finding(
            "MY14-INDEPENDENT-WAITS", "info",
            "chained_blockers=0 — 이 표본에서는 블로커가 동시에 대기자인 경우가 없다. 각 블로커를 개별로 평가한다.",
            {"root_candidates": shape["roots"]}))
    if shape["multi_blocker_waiters"]:
        findings.append(_finding(
            "MY14-MULTI-BLOCKER", "info",
            "여러 블로커를 동시에 기다리는 대기자가 있다 — 한 블로커만 풀어도 대기가 끝나지 않을 수 있다.",
            shape["multi_blocker_waiters"]))
    if shape["cycles"]:
        findings.append(_finding(
            "MY14-CYCLE", "info",
            "대기 그래프에 순환이 있다(교착 진행 중이거나 스냅샷 시점 차이). 순환 구간에는 root 가 없으며 "
            "InnoDB 교착 감지 결과와 재조회로 확인한다.",
            shape["cycles"][:5]))
    if (edge_count or 0) > 0 and not shape["graph_complete"]:
        findings.append(_finding(
            "MY14-GRAPH-INCOMPLETE", "info",
            "상세 대기 그래프가 불완전하다({}). root 는 완전한 결론이 아니라 후보로만 표시하며 조치 대상으로 "
            "제시하지 않는다.".format(", ".join(shape["incomplete_reasons"]) or "edge 없음"),
            {"incomplete_reasons": shape["incomplete_reasons"], "components": shape["components"]}))
    if detail.get("status") != "OK" and (edge_count or 0) > 0:
        findings.append(_finding(
            "MY14-DETAIL-UNAVAILABLE", "info",
            "엣지 집계는 있으나 상세를 읽지 못했다({}) — root 연결을 지목하지 않는다.".format(
                detail.get("status")),
            {"status": detail.get("status")}))

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "MY14-CHAINED-BLOCKING 이 있고 절단·단절·순환·신원 혼합 없는 그래프에서 root 후보가 "
                     "식별된 경우 (조치 검토 대상 conn_id: {})".format(shape["actionable_root_conn_ids"] or "없음"),
             "action": "root 트랜잭션 소유자에게 COMMIT/ROLLBACK 요청. 즉시 해소가 필요하면 "
                       "root 연결만 승인 후 종료 검토",
             "tool": "kill_blocking_query(thread_id=<root conn_id>, reason=..., approval_id=...)",
             "requires_approval": True,
             "precondition": "이 그래프만으로 KILL 하지 않는다. kill_blocking_query 의 승인·실행 직전 블로커/신원 "
                             "재확인을 통과해야 하며, 그 확인을 우회하지 않는다",
             "expected_effect": "root 해제 → 중간 고리의 대기 해소 → 체인 해소(다중 블로커 대기자는 예외)"},
            {"when": "그래프가 불완전한 경우 ({})".format(shape["incomplete_reasons"] or "해당 없음"),
             "action": "같은 도구 또는 get_locking_details() 로 재조회해 엣지를 다시 확보한다. root 를 지목하지 않는다",
             "tool": "get_locking_details()",
             "requires_approval": False},
            {"when": "chained_blockers=0 (단순 대기)",
             "action": "각 블로커를 개별 평가. 체인 전제의 일괄 조치를 하지 않는다",
             "tool": "get_locking_details()",
             "requires_approval": False},
        ],
        "do_not": [
            "중간 고리를 먼저 종료하지 않는다 — 그 세션의 작업이 롤백되는데 root 는 그대로 남아 체인이 재형성된다.",
            "엣지 수(edge_count)나 chained_blockers 만으로 연쇄 깊이·root 를 판단하지 않는다.",
            "절단·단절·순환 그래프에서 root 를 확정하지 않는다.",
            "thread_id 와 conn_id 를 같은 식별자로 취급하지 않는다.",
            "스냅샷 1회로 체인을 확정하지 않는다 — 조치 전 동일 도구로 재확인한다.",
        ],
    }

    before = {"edge_count": agg.get("edge_count"), "chained_blockers": agg.get("chained_blockers"),
              "root_conn_ids": shape["roots"], "middle_conn_ids": shape["middles"],
              "max_chain_depth": shape["max_chain_depth"], "root_status": root_status}
    after_checks = [
        {"source": "canonical mysql_rt_lock_wait_edges",
         "how": "diagnose_workshop_case(engine='mysql', case_id=14) 재실행",
         "expect": "edge_count=0 또는 chained_blockers=0"},
        {"source": "performance_schema.data_lock_waits 상세",
         "how": "같은 도구의 edge_detail",
         "expect": "root/중간 고리 목록이 비고 wait_seconds 가 사라짐"},
    ]
    chain = {key: shape[key] for key in ("roots", "middles", "max_chain_depth", "multi_blocker_waiters",
                                         "root_impact", "cycles", "components", "graph_complete",
                                         "incomplete_reasons", "actionable_root_conn_ids")}
    chain["root_status"] = root_status
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected,
            "action_plan": action_plan, "before": before, "after_checks": after_checks,
            "chain": chain}

# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL 11 — Vacuum Horizon (보유자 vs 단순 idle)
# ─────────────────────────────────────────────────────────────────────────────
# 세션 상세는 기존 도구 get_pg_vacuum_horizon_sessions() 를 그대로 재사용한다.
#   (SQL 복제 금지. 그 도구가 마스킹·상한·귀속 수준 판정을 이미 담고 있다.)
_PG11_MIN_XID_AGE = 1000  # 설계 임계값. 실 DB 로 교정하지 않았다.


def _reuse_horizon_session_tool() -> dict:
    try:
        from tools import db_diagnostic_tools as dbt
    except ImportError:
        import db_diagnostic_tools as dbt
    fn = dbt.get_pg_vacuum_horizon_sessions
    fn = getattr(fn, "func", None) or getattr(fn, "__wrapped__", None) or fn
    source = {"origin": "reused_tool", "tool": "get_pg_vacuum_horizon_sessions",
              "note": "자체 read-only 연결을 열며 SQL 정의는 이 모듈에 복제하지 않는다"}
    try:
        detail = fn()
    except Exception as exc:  # noqa: BLE001
        source.update({"status": "UNAVAILABLE: get_pg_vacuum_horizon_sessions: {}".format(
            _error_tag(exc)), "detail": None})
        return source
    collection = (detail or {}).get("collection_status")
    source["status"] = "OK" if collection == "OK" else "DEGRADED: collection_status={}".format(collection)
    source["detail"] = detail
    return source


def _diagnose_pg_11(cur) -> dict:
    sources = {
        "vacuum_horizon": _canonical_source(cur, "pg_std_vacuum_horizon"),
        "horizon_session_cohort": _canonical_source(cur, "pg_std_vacuum_horizon_session_cohort"),
        "horizon_sessions": _reuse_horizon_session_tool(),
    }
    required = ("vacuum_horizon", "horizon_session_cohort")
    degraded = _degraded(sources, required)

    horizon_by_source = {}
    for row in sources["vacuum_horizon"].get("rows") or []:
        if row.get("source") is not None:
            horizon_by_source[row.get("source")] = _opt_num(row.get("max_xid_age"))
    backend_age = horizon_by_source.get("backend")
    non_session_ages = {k: v for k, v in horizon_by_source.items() if k != "backend" and (v or 0) > 0}

    cohorts = {}
    for row in sources["horizon_session_cohort"].get("rows") or []:
        cohorts[row.get("cohort")] = row
    holder_cohorts = {k: v for k, v in cohorts.items() if k != "no_holding_evidence"}
    holder_counts = [_opt_num(v.get("session_count")) for v in holder_cohorts.values()]
    holder_sessions = sum(c for c in holder_counts if c is not None)
    idle_no_evidence = cohorts.get("no_holding_evidence") or {}

    session_source = sources["horizon_sessions"]
    detail = session_source.get("detail") or {}
    attribution = detail.get("attribution") or {}
    non_session = detail.get("non_session_holders") or {}
    detail_non_session = {k: non_session.get(k) for k in
                          ("replication_slots", "prepared_xacts", "replication_feedback") if non_session.get(k)}
    visibility_limited = session_source.get("status") != "OK" or bool(attribution.get("degraded_sources"))

    inspect_candidates, not_action_targets = [], []
    for cand in detail.get("session_candidates") or []:
        summary = {k: cand.get(k) for k in ("pid", "identity_key", "backend_start", "usename", "application_name", "state", "xact_start",
                                            "backend_xmin_age", "backend_xid_age", "holding_cohort")}
        (inspect_candidates if cand.get("holding_evidence_in_sample") else not_action_targets).append(summary)

    mixed_holders = bool(non_session_ages or detail_non_session)
    if degraded or any(c is None for c in holder_counts):
        holding_status = "UNKNOWN"
    elif holder_sessions > 0:
        holding_status = "HOLDER_EVIDENCE_PRESENT"
    elif mixed_holders:
        holding_status = "NON_SESSION_HOLDER_EVIDENCE_PRESENT"
    elif visibility_limited:
        holding_status = "NO_EVIDENCE_VISIBILITY_LIMITED"
    else:
        holding_status = "NO_HOLDING_EVIDENCE_IN_SAMPLE"
    holding_fact = {
        "status": holding_status,
        "holder_sessions": holder_sessions,
        "holder_cohorts": sorted(holder_cohorts),
        "mixed_non_session_holders": mixed_holders,
        "attribution_level": attribution.get("level"),
        "single_pid_root_cause": False,
    }
    threshold_reached = None if backend_age is None else backend_age >= _PG11_MIN_XID_AGE
    severity_assessment = {
        "status": "unverified",
        "threshold_xid_age": _PG11_MIN_XID_AGE,
        "calibrated": False,
        "backend_max_xid_age": backend_age,
        "threshold_reached": threshold_reached,
        "note": "보유 사실 판정과 분리된 심각도 참고값. 임계는 실 DB·부하량으로 교정하지 않았고 "
                "탐지를 만들기 위해 낮추지 않는다",
    }

    # 판별: horizon 보유 '사실'(세션 또는 세션 외 보유자). 심각도는 별개(unverified).
    detected = holding_status in ("HOLDER_EVIDENCE_PRESENT", "NON_SESSION_HOLDER_EVIDENCE_PRESENT")
    findings = []
    if holder_sessions > 0:
        findings.append(_finding(
            "PG11-HOLDER-EVIDENCE", "medium",
            "horizon 보유 증거가 있는 세션 {:.0f}개(cohort {}). 보유 사실은 확인됐지만 심각도는 별개다 — "
            "backend 최대 XID age {} 는 설계 임계 {}(미교정) {}. 보유 증거(backend_xmin/backend_xid)가 있는 "
            "세션은 VACUUM 회수 범위를 제한할 수 있는 후보다.".format(
                holder_sessions, sorted(holder_cohorts),
                "미관측" if backend_age is None else "{:.0f}".format(backend_age), _PG11_MIN_XID_AGE,
                "미관측" if threshold_reached is None else ("도달" if threshold_reached else "미도달")),
            {"cohorts": holder_cohorts, "horizon_by_source": horizon_by_source,
             "holding_fact": holding_fact, "severity_assessment": severity_assessment}))
    if holder_sessions > 0 and threshold_reached is not True:
        findings.append(_finding(
            "PG11-SEVERITY-UNVERIFIED", "info",
            "보유 사실은 있으나 XID age 가 설계 임계에 {} — 심각도는 unverified 로 남긴다. 작은 DB·짧은 부하에서는 "
            "임계 미도달이 정상적으로 나올 수 있으며 임계를 낮춰 탐지로 만들지 않는다.".format(
                "미관측" if threshold_reached is None else "미도달"),
            severity_assessment))
    if idle_no_evidence:
        findings.append(_finding(
            "PG11-IDLE-NO-HOLDING", "info",
            "보유 증거 없는 세션 {:.0f}개(그중 idle in transaction {:.0f}개). 겉모습이 같은 "
            "'오래 열린 idle' 이라도 READ COMMITTED SELECT-only 는 회수를 막지 않을 수 있다 — "
            "오래 열린 세션을 곧 원인으로 단정하는 오판을 막는 대조군이다. 단, 권한 부족으로 "
            "xmin/xid 가 NULL 로 보일 수 있어 '보유자 아님'을 확정하지는 않는다.".format(
                _opt_num(idle_no_evidence.get("session_count")) or 0,
                _opt_num(idle_no_evidence.get("idle_in_transaction_sessions")) or 0),
            idle_no_evidence))
    if inspect_candidates or not_action_targets:
        findings.append(_finding(
            "PG11-SESSION-SPLIT", "info",
            "점검할 보유 후보 {}개와, 보유 증거가 없어 조치 대상으로 삼지 않을 세션 {}개를 분리했다. "
            "후보는 단일 원인이 아니며 PID 를 자동으로 종료하지 않는다.".format(
                len(inspect_candidates), len(not_action_targets)),
            {"inspect_candidates": inspect_candidates[:10], "not_action_targets": not_action_targets[:10],
             "candidate_list_truncated": detail.get("truncated")}))
    if mixed_holders:
        findings.append(_finding(
            "PG11-NON-SESSION-HOLDER", "medium",
            "세션 외 보유자(복제 슬롯 / prepared transaction / standby feedback)가 관측됐다. "
            "세션만 정리해도 horizon 이 풀리지 않을 수 있어 단일 PID 를 원인으로 확정하지 않는다. "
            "이 관측도 보유 사실로 판정에 포함되며, 심각도는 unverified 다.",
            {"canonical_non_backend_xid_age": non_session_ages, "detail": detail_non_session}))
    if visibility_limited:
        findings.append(_finding(
            "PG11-VISIBILITY-LIMITED", "info",
            "세션 상세가 미수집 또는 부분 수집이다({}; degraded={}). 권한 부족 NULL·누락 소스는 '보유자 없음'이 "
            "아니라 unknown 이며 개별 보유자 식별은 후보 수준에 머문다.".format(
                session_source.get("status"), attribution.get("degraded_sources")),
            {"status": session_source.get("status"), "attribution_level": attribution.get("level")}))

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "PG11-HOLDER-EVIDENCE 의 보유 후보가 있고 소유 애플리케이션을 확인한 경우",
             "action": "해당 트랜잭션을 소유자가 COMMIT/ROLLBACK 하도록 요청(수동). 즉시 해소가 "
                       "필요하고 쓰기 롤백 비용을 수용할 수 있을 때만 세션 종료를 별도 승인",
             "tool": "kill_session(pid=<보유 후보 PID>)",
             "requires_approval": True,
             "precondition": "보유 후보는 여러 개일 수 있다. horizon_sessions.attribution.level 이 "
                             "CANDIDATE* 인지 확인하고 단일 PID 를 원인으로 단정하지 않는다. 심각도는 unverified",
             "expected_effect": "pg_std_vacuum_horizon(backend) 의 max_xid_age 감소 후 VACUUM 회수 재개"},
            {"when": "보유 증거 없는 idle 세션만 있는 경우",
             "action": "세션 종료 대상으로 삼지 않는다. 슬롯/prepared transaction/standby feedback 과 "
                       "autovacuum 진행 상태를 먼저 확인",
             "tool": "get_autovacuum_status() / get_pg_vacuum_horizon_sessions()",
             "requires_approval": False},
            {"when": "PG11-NON-SESSION-HOLDER 가 있는 경우",
             "action": "슬롯/prepared transaction 소유 주체와 정리 절차를 운영자와 확인(수동)",
             "tool": None,
             "requires_approval": True,
             "caution": "슬롯 삭제는 복제 구성을 깨뜨릴 수 있어 이 도구의 범위 밖이다"},
        ],
        "do_not": [
            "가장 오래된 xact_start 의 PID 를 자동으로 원인으로 지목하지 않는다(오귀속).",
            "권한 부족으로 NULL 인 xmin/xid 를 '보유자 없음'으로 보고하지 않는다.",
            "보유 사실만으로 심각도를 높게 단정하거나, 탐지를 위해 XID age 임계를 낮추지 않는다.",
            "VACUUM/슬롯 삭제/파라미터 변경을 이 진단 결과만으로 실행하지 않는다.",
        ],
    }

    before = {"backend_max_xid_age": backend_age, "horizon_by_source": horizon_by_source,
              "holder_sessions": holder_sessions,
              "attribution_level": attribution.get("level"),
              "holding_status": holding_status, "severity_status": "unverified"}
    after_checks = [
        {"source": "canonical pg_std_vacuum_horizon",
         "how": "diagnose_workshop_case(engine='postgresql', case_id=11) 재실행",
         "expect": "backend source 의 max_xid_age 가 감소"},
        {"source": "pg_stat_user_tables",
         "how": "get_table_bloat() 로 대상 테이블 n_dead_tup 확인",
         "expect": "VACUUM 후 dead tuple 이 실제로 감소(보유자 해제 전에는 감소하지 않음)"},
    ]
    assessment = {"holding_fact": holding_fact, "severity_assessment": severity_assessment}
    verdict_unknown_reason = None
    if holding_status == "UNKNOWN" and not degraded:
        verdict_unknown_reason = "보유 cohort 의 session_count 미관측 — 0 으로 바꾸지 않는다"
    elif holding_status == "NO_EVIDENCE_VISIBILITY_LIMITED":
        verdict_unknown_reason = ("보유 증거가 표본에 없지만 세션 상세가 미수집/부분 수집이다 — 권한·가시성 제한 "
                                  "상태에서 '보유자 없음'을 말하지 않는다")
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL 12 — Physical Space vs Logical Estimate (opt-in)
# ─────────────────────────────────────────────────────────────────────────────
_PG12_PRECHECK = """
SELECT
  (SELECT installed_version FROM pg_available_extensions WHERE name = 'pgstattuple') AS installed_version,
  (SELECT default_version FROM pg_available_extensions WHERE name = 'pgstattuple') AS default_version,
  to_regprocedure('pgstattuple(regclass)') IS NOT NULL AS function_present,
  CASE WHEN to_regprocedure('pgstattuple(regclass)') IS NOT NULL
       THEN has_function_privilege(current_user, 'pgstattuple(regclass)', 'EXECUTE')
       END AS execute_privilege
"""

_PG12_LOGICAL_CONTRAST = """
SELECT
  schemaname AS schema_name,
  relname AS table_name,
  n_live_tup,
  n_dead_tup,
  CASE WHEN (n_live_tup + n_dead_tup) > 0
       THEN round(100.0 * n_dead_tup / (n_live_tup + n_dead_tup), 2)
       ELSE 0 END AS dead_pct_estimate,
  last_vacuum,
  last_autovacuum,
  pg_relation_size(relid) AS heap_bytes
FROM pg_stat_all_tables
WHERE schemaname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND (%s = '' OR schemaname = %s)
ORDER BY n_dead_tup DESC NULLS LAST
LIMIT 40
"""


# PG12 fixture 두 대상의 같은 시간창 논리 추정. 전체 상위 40 정렬에서 fixture 가 밀려 빠지는 일을 막는다.
_PG12_LOGICAL_FIXTURE = """
SELECT
  schemaname AS schema_name,
  relname AS table_name,
  n_live_tup,
  n_dead_tup,
  CASE WHEN (n_live_tup + n_dead_tup) > 0
       THEN round(100.0 * n_dead_tup / (n_live_tup + n_dead_tup), 2)
       END AS dead_pct_estimate,
  last_vacuum,
  last_autovacuum,
  last_analyze,
  last_autoanalyze,
  pg_relation_size(relid) AS heap_bytes
FROM pg_stat_all_tables
WHERE schemaname = 'workshop_12'
  AND relname IN ('space_a', 'space_b')
ORDER BY relname
LIMIT 40
"""

# 물리/논리 차이와 유지보수 판단의 '의미 있는 차이' 기준(%p). 설계값이며 실측 교정 전이다.
_PG12_MATERIAL_PCT = 5.0
_PG12_FIXTURE = (("workshop_12", "space_a"), ("workshop_12", "space_b"))


def _pg12_maintenance(dead_pct, free_pct) -> str:
    if dead_pct is None or free_pct is None:
        return "unknown"
    if dead_pct >= _PG12_MATERIAL_PCT:
        return "vacuum_reclaim_candidate"
    if free_pct >= _PG12_MATERIAL_PCT:
        return "reusable_free_space_present"
    return "no_space_action_indicated"


def _pg12_assess(phys_rows, logical_rows) -> dict:
    """
    물리 편차 자체는 모호함 해소가 아니다. 같은 두 대상의 논리 추정이 '비슷'하고 물리 기반
    유지보수 판단이 서로 다를 때만 이 케이스의 판별 조건이 충족된다. 결측은 unknown 으로 둔다.
    """
    logical_by_table = {(r.get("schema_name"), r.get("table_name")): r for r in logical_rows}
    tables, missing = [], []
    for row in phys_rows:
        key = (row.get("schema_name"), row.get("table_name"))
        logical = logical_by_table.get(key)
        dead, free = _opt_num(row.get("dead_tuple_percent")), _opt_num(row.get("free_percent"))
        logical_pct = _opt_num((logical or {}).get("dead_pct_estimate"))
        if dead is None or free is None:
            missing.append("physical_fields:{}.{}".format(*key))
        if logical is None:
            missing.append("logical_row:{}.{}".format(*key))
        elif logical_pct is None:
            missing.append("logical_estimate:{}.{}".format(*key))
        tables.append({
            "schema_name": key[0], "table_name": key[1],
            "physical_dead_tuple_percent": dead, "physical_free_percent": free,
            "physical_dead_tuple_len": row.get("dead_tuple_len"),
            "physical_free_space": row.get("free_space"),
            "logical_dead_pct_estimate": logical_pct,
            "logical_n_dead_tup": (logical or {}).get("n_dead_tup"),
            "last_vacuum": (logical or {}).get("last_vacuum"),
            "last_autovacuum": (logical or {}).get("last_autovacuum"),
            "maintenance_decision": _pg12_maintenance(dead, free),
        })

    def spread(values):
        if len(values) < 2 or any(v is None for v in values):
            return None
        return round(max(values) - min(values), 2)

    dead_spread = spread([t["physical_dead_tuple_percent"] for t in tables])
    free_spread = spread([t["physical_free_percent"] for t in tables])
    logical_spread = spread([t["logical_dead_pct_estimate"] for t in tables])
    physical_difference = None if dead_spread is None or free_spread is None else (
        dead_spread >= _PG12_MATERIAL_PCT or free_spread >= _PG12_MATERIAL_PCT)
    if logical_spread is None:
        ambiguity = "unknown"
    elif logical_spread < _PG12_MATERIAL_PCT:
        ambiguity = "standard_estimates_similar"
    else:
        ambiguity = "standard_already_distinguishes"
    decisions = [t["maintenance_decision"] for t in tables]
    if not decisions or "unknown" in decisions:
        decision_state = "unknown"
    else:
        decision_state = "differ" if len(set(decisions)) > 1 else "same"
    return {
        "tables": tables,
        "physical_dead_spread_pct": dead_spread,
        "physical_free_spread_pct": free_spread,
        "logical_dead_spread_pct": logical_spread,
        "physical_difference": physical_difference,
        "standard_ambiguity": ambiguity,
        "maintenance_decisions": decision_state,
        "ambiguity_resolved": bool(physical_difference) and ambiguity == "standard_estimates_similar"
                              and decision_state == "differ",
        "missing_evidence": missing,
        "material_pct": _PG12_MATERIAL_PCT,
        "calibrated": False,
        "measurement_timing": "pgstattuple 과 pg_stat 읽기는 순차 실행이다 — 활성 트래픽에서는 같은 순간값이 아니다",
        "free_space_semantics": "재사용 가능 공간이며 OS 파일 반환량이 아니다",
    }


def _diagnose_pg_12(cur, schema: str = "", include_physical_scan: bool = False) -> dict:
    sources = {
        "pgstattuple_precheck": _native_source(cur, "pg_available_extensions/pgstattuple",
                                               _PG12_PRECHECK, "postgresql"),
        "logical_estimate": _native_source(cur, "pg_stat_all_tables", _PG12_LOGICAL_CONTRAST,
                                           "postgresql", (schema, schema)),
    }

    pre_rows = sources["pgstattuple_precheck"].get("rows") or []
    pre = pre_rows[0] if pre_rows else {}
    installed = pre.get("installed_version")
    function_present = pre.get("function_present")
    privilege = pre.get("execute_privilege")

    physical = {"origin": "canonical_collector", "collector": "pg_opt_pgstattuple_bloat",
                "opt_in_flag": "include_physical_scan"}
    physical_attempted = False
    if sources["pgstattuple_precheck"].get("status") != "OK":
        physical.update({"status": "UNKNOWN: prerequisite_check_failed: {}".format(
            sources["pgstattuple_precheck"].get("status")), "rows": None, "row_count": None})
    elif not installed or not function_present:
        physical.update({"status": "UNAVAILABLE: pgstattuple_extension_not_installed", "rows": None,
                         "row_count": None,
                         "hint": "CREATE EXTENSION pgstattuple; (설치는 이 도구의 범위 밖 — 운영자 승인 작업)"})
    elif privilege is not True:
        physical.update({"status": "UNAVAILABLE: no_execute_privilege_on_pgstattuple"
                         if privilege is False else "UNKNOWN: execute_privilege_unverified",
                         "rows": None, "row_count": None,
                         "hint": "GRANT EXECUTE ON FUNCTION pgstattuple(regclass) TO <readonly 역할>"})
    elif not include_physical_scan:
        physical.update({"status": "NOT_RUN: opt_in_required(include_physical_scan=True)", "rows": None,
                         "row_count": None,
                         "cost_note": "pgstattuple 은 테이블 전체를 물리 스캔한다. canonical 정의는 "
                                      "relpages 상위 5개(1~131072 pages)로 대상을 제한하고 "
                                      "cache_seconds=86400 으로 exporter 재수집을 억제한다(요청 시 직접 읽기는 "
                                      "그 캐시와 별개). 기본 수집에는 포함되지 않는다"})
    else:
        # Workshop exporter uses the same canonical definition restricted to the two PG12
        # fixture tables. Apply the identical fail-closed restriction to this on-demand read.
        physical_attempted = True
        loaded = load_collector_query("pg_opt_pgstattuple_bloat")
        anchor = "AND c.relpages BETWEEN 1 AND 131072"
        raw = loaded.get("sql") or ""
        if loaded.get("status") != "OK" or raw.count(anchor) != 1:
            physical.update({"status": loaded.get("status") if loaded.get("status") != "OK"
                             else "UNAVAILABLE: pg12_candidate_predicate_changed",
                             "rows": None, "row_count": None})
        else:
            narrowed = raw.replace(anchor, "AND n.nspname = 'workshop_12'\n"
                                   "        AND c.relname IN ('space_a', 'space_b')\n"
                                   "        " + anchor)
            physical.update(_read(cur, "collector:pg_opt_pgstattuple_bloat:workshop_12", narrowed))
            if physical.get("status") == "OK":
                actual = {(r.get("schema_name"), r.get("table_name")) for r in physical.get("rows") or []}
                expected = set(_PG12_FIXTURE)
                if actual != expected:
                    physical["status"] = "UNAVAILABLE: pg12_fixture_pair_incomplete"
                    physical["missing_fixture_tables"] = sorted(expected - actual)
            physical.update({"origin": "canonical_collector_workshop_subset",
                             "definition_path": loaded.get("path"),
                             "sql_sha256": hashlib.sha256(narrowed.encode("utf-8")).hexdigest(),
                             "declared_fields": loaded.get("fields"),
                             "cache_seconds_in_definition": loaded.get("cache_seconds"),
                             "note": "on-demand PG12 subset; exporter cache/scrape require independent verification"})
        physical["opt_in_flag"] = "include_physical_scan"
    sources["physical_space_pgstattuple"] = physical

    # 물리 실측이 없으면 이 케이스의 판별축 자체가 없다 → '정상'이 아니라 UNKNOWN.
    required = ("physical_space_pgstattuple", "logical_estimate")
    if physical_attempted:
        sources["logical_estimate_fixture"] = _native_source(
            cur, "pg_stat_all_tables:workshop_12", _PG12_LOGICAL_FIXTURE, "postgresql")
        required = required + ("logical_estimate_fixture",)
    degraded = _degraded(sources, required)

    phys_rows = (physical.get("rows") or []) if physical.get("status") == "OK" else []
    logical_rows = sources["logical_estimate"].get("rows") or []
    fixture_logical = (sources.get("logical_estimate_fixture") or {}).get("rows") or []
    assessment = _pg12_assess(phys_rows, fixture_logical) if phys_rows else None
    detected = bool(assessment and assessment["ambiguity_resolved"])
    verdict_unknown_reason = None
    if assessment and assessment["missing_evidence"]:
        verdict_unknown_reason = "물리/논리 대조 증거 누락: {}".format(", ".join(assessment["missing_evidence"]))
    findings = []

    if assessment:
        findings.append(_finding(
            "PG12-PHYSICAL-MEASURED", "medium" if detected else "info",
            "pgstattuple 실측 {}개 테이블. dead_tuple_percent 편차 {}p, free_percent 편차 {}p, 같은 대상 논리 "
            "추정 편차 {}p. 물리 편차 자체는 모호함 해소가 아니다 — 표준 추정 상태 '{}', 유지보수 판단 '{}'.".format(
                len(phys_rows), assessment["physical_dead_spread_pct"], assessment["physical_free_spread_pct"],
                assessment["logical_dead_spread_pct"], assessment["standard_ambiguity"],
                assessment["maintenance_decisions"]),
            assessment["tables"]))
        if detected:
            findings.append(_finding(
                "PG12-MAINTENANCE-DECISION-DIFFERS", "medium",
                "표준 추정(n_dead_tup)은 비슷하지만 물리 실측 기준 유지보수 판단이 다르다: {}. 표준은 dead bytes 와 "
                "재사용 free bytes 를 직접 분리하지 못한다.".format(
                    {"{}.{}".format(t["schema_name"], t["table_name"]): t["maintenance_decision"]
                     for t in assessment["tables"]}),
                {"standard_ambiguity": assessment["standard_ambiguity"],
                 "maintenance_decisions": [t["maintenance_decision"] for t in assessment["tables"]]}))
        if assessment["missing_evidence"]:
            findings.append(_finding(
                "PG12-EVIDENCE-INCOMPLETE", "info",
                "대조에 필요한 증거가 빠졌다({}). 안전 판정을 보류하며 누락을 0/정상으로 바꾸지 않는다.".format(
                    ", ".join(assessment["missing_evidence"])),
                {"missing_evidence": assessment["missing_evidence"]}))
    else:
        findings.append(_finding(
            "PG12-PHYSICAL-NOT-MEASURED", "info",
            "물리 실측이 수행되지 않았다({}). 논리 추정만으로 '물리 bloat 없음'을 결론내지 않는다.".format(
                physical.get("status")),
            {"status": physical.get("status"), "hint": physical.get("hint"),
             "cost_note": physical.get("cost_note")}))
    if logical_rows:
        findings.append(_finding(
            "PG12-LOGICAL-ESTIMATE", "info",
            "논리 추정 상위 {}개 테이블을 함께 수집했다(대조용). 추정값은 통계 수집 시점에 의존한다.".format(
                len(logical_rows)),
            logical_rows[:5]))

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "물리 실측 판단이 vacuum_reclaim_candidate 인 테이블이 있고 실측 증거 누락이 없는 경우",
             "action": "일반 VACUUM 으로 dead 공간을 재사용 가능 공간으로 회수(파일 축소는 아님). 파일 반환이 "
                       "필요하면 유지보수 창에서 VACUUM FULL 을 별도 승인",
             "tool": "run_vacuum(schema, table)  # full=True 는 REQUIRES_APPROVAL 반환",
             "requires_approval": True,
             "expected_effect": "dead_tuple_len 감소, free_space 증가(= 재사용 가능, OS 반환 아님)"},
            {"when": "물리 실측 판단이 reusable_free_space_present 인 테이블",
             "action": "일반 VACUUM 재실행의 공간 효과는 제한적이다. 파일 크기 반환이 필요한지 운영자와 판단",
             "tool": None,
             "requires_approval": True},
            {"when": "pgstattuple 확장/권한이 없는 경우",
             "action": "확장 설치 또는 EXECUTE 권한 부여를 운영자와 협의(수동). 설치 전까지는 "
                       "'물리 상태 미확인' 으로 보고",
             "tool": None,
             "requires_approval": True},
            {"when": "실측 비용이 부담되는 운영 시간대",
             "action": "include_physical_scan=False 로 두고 논리 추정 추세만 관찰, 유지보수 창에서 실측",
             "tool": "diagnose_workshop_case(engine='postgresql', case_id=12, include_physical_scan=True)",
             "requires_approval": False},
        ],
        "do_not": [
            "pgstattuple 실측을 기본 수집에 넣지 않는다 — 테이블 전체 물리 스캔이다(opt-in 유지).",
            "확장 미설치·권한 없음·필드 누락을 '물리 bloat 없음'으로 바꿔 보고하지 않는다.",
            "물리 편차만으로 '표준 지표가 구분하지 못했다'고 주장하지 않는다(같은 대상 논리 추정과 대조).",
            "free 공간을 파일 반환량으로 표현하지 않는다.",
            "VACUUM FULL 을 비유지보수 시간대에 제안하지 않는다(ACCESS EXCLUSIVE 잠금).",
        ],
    }

    before = {"physical_status": physical.get("status"),
              "physical_rows": len(phys_rows),
              "logical_top": logical_rows[:3],
              "logical_fixture": fixture_logical}
    after_checks = [
        {"source": "canonical pg_opt_pgstattuple_bloat",
         "how": "diagnose_workshop_case(engine='postgresql', case_id=12, include_physical_scan=True) 재실행 "
                "(정의의 cache_seconds=86400 은 exporter 캐시이며 이 on-demand 경로에는 적용되지 않는다)",
         "expect": "VACUUM 한 테이블의 dead_tuple_len 감소 / free_percent 증가"},
        {"source": "pg_stat_all_tables",
         "how": "같은 도구의 logical_estimate_fixture",
         "expect": "n_dead_tup 감소(추정값이므로 실측과 수치가 일치하지 않을 수 있음). VACUUM·ANALYZE 는 표준 지표도 바꾼다"},
    ]
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL 13 — Index Drop Safety (제약·REPLICA IDENTITY·부분 인덱스 보호)
# ─────────────────────────────────────────────────────────────────────────────
# canonical(pg_deep_index_drop_safety)은 판정별 '개수'만 준다. 어느 인덱스를 보호해야
# 하는지는 인덱스 단위 판정이 있어야 고를 수 있다. 판정 CASE 식은 canonical 정의와
# 동일한 규칙을 쓴다 — 집계와 상세가 서로 다른 답을 내지 않게 하기 위함이며,
# 개수의 기준(SSOT)은 canonical 쪽이다.
_PG13_INDEX_DETAIL = """
WITH idx AS (
  SELECT
    i.indexrelid, i.indrelid,
    n.nspname AS schema_name, t.relname AS table_name, ic.relname AS index_name,
    i.indisprimary, i.indisunique, i.indisvalid, i.indisready, i.indisreplident,
    i.indnatts, i.indnkeyatts, ic.relam,
    i.indkey::text AS key_attnums,
    i.indclass::text AS opclass_oids,
    i.indcollation::text AS collation_oids,
    i.indoption::text AS index_options,
    COALESCE(pg_get_expr(i.indpred, i.indrelid), '') AS partial_predicate,
    s.idx_scan AS idx_scan,
    (s.indexrelid IS NOT NULL AND s.idx_scan IS NOT NULL) AS usage_stats_present,
    pg_relation_size(i.indexrelid) AS index_bytes,
    EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid) AS backs_constraint,
    EXISTS (SELECT 1 FROM pg_depend d
             WHERE d.classid = 'pg_class'::regclass
               AND d.objid = i.indexrelid
               AND d.deptype = 'i'
               AND d.refclassid IN ('pg_constraint'::regclass, 'pg_class'::regclass)) AS internal_dependency
  FROM pg_index i
  JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_class t ON t.oid = i.indrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace
  LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = i.indexrelid
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND t.relkind IN ('r', 'm', 'p')
    AND (%s = '' OR n.nspname = %s)
    AND (%s = '' OR t.relname = %s)
), ident AS (
  SELECT idx.*,
    COUNT(*) OVER (PARTITION BY indrelid, relam, key_attnums, opclass_oids,
                                collation_oids, index_options, indnkeyatts, indnatts,
                                partial_predicate) > 1 AS has_identical_peer
  FROM idx
)
SELECT
  schema_name, table_name, index_name, index_bytes, idx_scan, usage_stats_present,
  indisprimary AS is_primary,
  indisunique AS is_unique,
  indisvalid AS is_valid,
  indisready AS is_ready,
  indisreplident AS is_replica_identity,
  backs_constraint,
  internal_dependency,
  has_identical_peer,
  (partial_predicate <> '') AS is_partial,
  partial_predicate,
  CASE
    WHEN indisprimary THEN 'blocked'
    WHEN backs_constraint OR internal_dependency THEN 'blocked'
    WHEN indisreplident THEN 'blocked'
    WHEN NOT indisvalid OR NOT indisready THEN 'needs_review'
    WHEN has_identical_peer AND idx_scan = 0 THEN 'duplicate_candidate'
    WHEN has_identical_peer THEN 'needs_review'
    WHEN indisunique THEN 'needs_review'
    WHEN idx_scan IS NULL OR idx_scan = 0 THEN 'needs_review'
    ELSE 'in_use'
  END AS drop_verdict
FROM ident
ORDER BY CASE WHEN indisprimary OR backs_constraint OR internal_dependency OR indisreplident
              THEN 0 ELSE 1 END, index_bytes DESC, schema_name, table_name, index_name
LIMIT 40
"""


# idx_scan 은 통계 리셋 이후 누적이다. 관측기간을 모르면 '미사용' 근거가 약하다.
_PG13_STATS_WINDOW = """
SELECT
  stats_reset,
  EXTRACT(EPOCH FROM (clock_timestamp() - stats_reset)) AS stats_window_seconds
FROM pg_stat_database
WHERE datname = current_database()
"""


def _pg13_usage(row) -> str:
    if row.get("usage_stats_present") is not True:
        return "unknown"
    return "zero_scans" if _opt_num(row.get("idx_scan")) == 0 else "used"


def _diagnose_pg_13(cur, schema: str = "", table: str = "") -> dict:
    sources = {
        "index_drop_safety": _canonical_source(cur, "pg_deep_index_drop_safety"),
        "index_drop_scope": _canonical_source(cur, "pg_deep_index_drop_scope"),
        "index_detail": _native_source(cur, "pg_index/pg_constraint/pg_depend", _PG13_INDEX_DETAIL,
                                       "postgresql", (schema, schema, table, table)),
        "stats_window": _native_source(cur, "pg_stat_database.stats_reset", _PG13_STATS_WINDOW, "postgresql"),
    }
    required = ("index_drop_safety", "index_detail")
    degraded = _degraded(sources, required)

    rows = sources["index_detail"].get("rows") or []
    blocked = [r for r in rows if r.get("drop_verdict") == "blocked"]
    duplicates = [r for r in rows if r.get("drop_verdict") == "duplicate_candidate"]
    review = [r for r in rows if r.get("drop_verdict") == "needs_review"]
    partial = [r for r in rows if r.get("is_partial")]
    replident = [r for r in rows if r.get("is_replica_identity")]
    invalid = [r for r in rows if r.get("is_valid") is False or r.get("is_ready") is False]

    scope_rows = sources["index_drop_scope"].get("rows") or []
    scope_skipped = bool(scope_rows and _num(scope_rows[0].get("scope_skipped")) == 1)

    window_rows = sources["stats_window"].get("rows") or []
    stats_reset = window_rows[0].get("stats_reset") if window_rows else None
    stats_window_seconds = _opt_num(window_rows[0].get("stats_window_seconds")) if window_rows else None
    usage_unknown = [r for r in rows if _pg13_usage(r) == "unknown"]
    observation = {
        "stats_reset": stats_reset,
        "stats_window_seconds": stats_window_seconds,
        "status": "known" if stats_window_seconds is not None else "unknown",
        "indexes_with_unknown_usage_stats": len(usage_unknown),
        "unused_claim": ("observed_since_stats_reset" if stats_window_seconds is not None and not usage_unknown
                         else "unverified_observation_window_or_usage_stats"),
    }

    def brief(r):
        return {"index_name": r.get("index_name"), "table_name": r.get("table_name"),
                "idx_scan": r.get("idx_scan"), "usage": _pg13_usage(r), "drop_verdict": r.get("drop_verdict")}

    low_usage = [r for r in rows if _pg13_usage(r) != "used"]
    contrast = {
        "protected_keep": [brief(r) for r in low_usage if r.get("drop_verdict") == "blocked"][:10],
        "investigate_further": [brief(r) for r in low_usage
                                if r.get("drop_verdict") in ("duplicate_candidate", "needs_review")][:10],
        "note": "사용량이 낮아 보여도 보호 관계가 있는 인덱스는 DROP 보류, 보호 관계가 없는 인덱스는 추가 조사 "
                "대상일 뿐 삭제 승인이 아니다",
    }

    # 판별 조건: 삭제 시 문제가 생길 수 있는 보호 관계 또는 정의 중복이 상세에서 확인됨(장애 발생 아님).
    detected = bool(blocked or duplicates)
    detail_truncated = bool(sources["index_detail"].get("truncated"))
    peer_usage_unknown = [r for r in rows if r.get("has_identical_peer") and _pg13_usage(r) == "unknown"]
    verdict_unknown_reason = None
    if not detected and (detail_truncated or peer_usage_unknown):
        verdict_unknown_reason = (
            "상세 {}{} — 보호 관계·중복 후보가 표본 밖에 있을 수 있어 '없음'을 말하지 않는다".format(
                "절단(LIMIT {})".format(_ROW_LIMIT) if detail_truncated else "",
                " 동일 정의 쌍의 사용 통계 부재 {}개".format(len(peer_usage_unknown)) if peer_usage_unknown else ""))
    findings = []
    if detail_truncated:
        findings.append(_finding(
            "PG13-DETAIL-TRUNCATED", "info",
            "인덱스 상세가 {}행 상한에 닿았다. 보호 관계 행을 먼저 정렬했지만 상한 밖 인덱스는 판정하지 않았다 — "
            "schema/table 인자로 범위를 좁혀 다시 확인한다.".format(_ROW_LIMIT),
            {"row_limit": _ROW_LIMIT, "row_count": len(rows)}))
    if any(_pg13_usage(r) == "unknown" for r in rows):
        findings.append(_finding(
            "PG13-USAGE-STATS-MISSING", "info",
            "사용 통계(idx_scan)가 없는 인덱스 {}개 — 0 으로 보정하지 않고 needs_review 로 둔다. canonical "
            "pg_deep_index_drop_safety 는 통계 부재를 0 으로 보정하므로 집계의 duplicate_candidate 수가 상세보다 "
            "클 수 있다(집계 정의 교정은 이 도구 범위 밖).".format(len(usage_unknown)),
            [brief(r) for r in usage_unknown[:10]]))
    if blocked:
        findings.append(_finding(
            "PG13-PROTECTED", "medium",
            "삭제 보호 후보 {}개(DROP 보류) — PRIMARY KEY / 제약 보강(UNIQUE·FK) / 내부 의존 / "
            "REPLICA IDENTITY 로 쓰이는 인덱스는 사용량이 낮아도 삭제 대상이 아니다. 장애 발견이 아니라 "
            "삭제하면 문제가 생길 수 있는 관계를 확인한 것이다.".format(len(blocked)),
            [{"index_name": r.get("index_name"), "table_name": r.get("table_name"),
              "is_primary": r.get("is_primary"), "backs_constraint": r.get("backs_constraint"),
              "is_replica_identity": r.get("is_replica_identity"),
              "internal_dependency": r.get("internal_dependency"),
              "idx_scan": r.get("idx_scan"), "usage": _pg13_usage(r)} for r in blocked[:10]]))
    if replident:
        findings.append(_finding(
            "PG13-REPLICA-IDENTITY", "high",
            "REPLICA IDENTITY USING INDEX 로 지정된 인덱스 {}. 삭제하면 논리 복제/CDC 가 "
            "깨질 수 있다. 먼저 REPLICA IDENTITY 를 다른 인덱스나 FULL 로 바꾸는 변경 승인이 필요하다.".format(
                [r.get("index_name") for r in replident[:5]]),
            [{"index_name": r.get("index_name"), "table_name": r.get("table_name")}
             for r in replident[:10]]))
    if contrast["protected_keep"] or contrast["investigate_further"]:
        findings.append(_finding(
            "PG13-LOW-USAGE-CONTRAST", "info",
            "사용량이 낮거나 미확인인 인덱스 중 보호 대상 {}개는 삭제 후보에서 제외, 보호 관계 없는 {}개는 "
            "추가 조사 대상이다.".format(len(contrast["protected_keep"]), len(contrast["investigate_further"])),
            contrast))
    if duplicates:
        findings.append(_finding(
            "PG13-DUPLICATE-CANDIDATE", "medium",
            "정의가 완전히 동일한 중복 후보 {}개(미사용). 추가 조사 후보이며 삭제 승인이 아니다. 둘 중 어느 쪽이 "
            "'원본'인지는 자동 판단 대상이 아니다 — 소유자 확인 후 하나만 제거 검토.".format(len(duplicates)),
            [{"index_name": r.get("index_name"), "table_name": r.get("table_name"),
              "index_bytes": r.get("index_bytes"), "idx_scan": r.get("idx_scan"), "usage": _pg13_usage(r)}
             for r in duplicates[:10]]))
    if partial:
        findings.append(_finding(
            "PG13-PARTIAL-INDEX", "medium",
            "부분 인덱스 {}개. 조건절(predicate) 때문에 idx_scan 통계가 낮게 보일 수 있고, "
            "조건이 바뀌면 역할도 바뀐다. 사용량 수치만으로 삭제 판단하지 않는다.".format(len(partial)),
            [{"index_name": r.get("index_name"), "partial_predicate": r.get("partial_predicate"),
              "idx_scan": r.get("idx_scan")} for r in partial[:10]]))
    if invalid:
        findings.append(_finding(
            "PG13-INVALID-INDEX", "medium",
            "무효/미준비 인덱스 {}개 — 실패한 CREATE INDEX CONCURRENTLY 잔여물일 수 있다. "
            "삭제가 아니라 재생성(REINDEX) 검토 대상이다.".format(len(invalid)),
            [{"index_name": r.get("index_name"), "is_valid": r.get("is_valid"),
              "is_ready": r.get("is_ready")} for r in invalid[:10]]))
    if rows and observation["unused_claim"] != "observed_since_stats_reset":
        findings.append(_finding(
            "PG13-OBSERVATION-WINDOW-UNKNOWN", "info",
            "통계 리셋 시각/관측기간({}) 또는 인덱스별 사용 통계({}개 미확인)를 확인하지 못했다. 'idx_scan=0' 을 "
            "미사용으로 단정하지 않으며 삭제 승인 근거로 쓰지 않는다.".format(
                sources["stats_window"].get("status"), len(usage_unknown)),
            observation))
    if scope_skipped:
        findings.append(_finding(
            "PG13-SCOPE-SKIPPED", "info",
            "canonical 수집은 인덱스 5000개 초과 시 판정을 생략한다(scope_skipped=1). "
            "이 상세 조회는 schema/table 인자로 범위를 좁힌 결과이며 DB 전체 판정이 아니다.",
            scope_rows))
    if review:
        findings.append(_finding(
            "PG13-NEEDS-REVIEW", "info",
            "추가 검토 필요 {}개(미사용·UNIQUE·중복 사용중 등). 이 판정은 삭제 승인이 아니다.".format(
                len(review)), [r.get("index_name") for r in review[:10]]))

    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "PG13-DUPLICATE-CANDIDATE 가 있고 관측기간이 충분하며 소유자가 중복 제거에 동의한 경우",
             "action": "하나만 남기고 제거 — 단, 이 저장소에는 DROP INDEX 조치 도구가 없다. "
                       "운영자가 유지보수 창에서 수동 수행",
             "tool": None,
             "requires_approval": True,
             "precondition": "idx_scan 은 통계 리셋 이후 누적이다(stats_reset={}). 관찰 기간이 짧거나 모르면 "
                             "'미사용' 근거가 약하다".format(stats_reset)},
            {"when": "PG13-INVALID-INDEX 가 있는 경우",
             "action": "무효 인덱스 재생성",
             "tool": "reindex_concurrently(index_name)",
             "requires_approval": True,
             "expected_effect": "is_valid/is_ready 가 true 로 전환"},
            {"when": "PG13-PROTECTED / PG13-REPLICA-IDENTITY",
             "action": "삭제 제안에서 제외(DROP 보류). REPLICA IDENTITY 변경이 선행되지 않으면 어떤 경우에도 제안하지 않는다",
             "tool": None,
             "requires_approval": True},
        ],
        "do_not": [
            "blocked 판정 인덱스를 삭제 후보 목록에 넣지 않는다(PK/제약/REPLICA IDENTITY/내부 의존).",
            "부분 인덱스를 idx_scan 수치만으로 미사용 처리하지 않는다.",
            "관측기간·사용 통계·권한이 불충분할 때 미사용을 단정하거나 삭제를 승인하지 않는다.",
            "중복 후보 중 '어느 쪽이 원본인가'를 자동 선택하지 않는다.",
            "이 도구는 인덱스를 삭제하지 않으며, 저장소에 자동 DROP INDEX 경로도 없다.",
        ],
    }

    before = {"indexes_examined": len(rows), "blocked": len(blocked),
              "duplicate_candidate": len(duplicates), "needs_review": len(review),
              "partial": len(partial), "canonical_verdict_counts": sources["index_drop_safety"].get("rows"),
              "observation_window": observation["status"]}
    after_checks = [
        {"source": "canonical pg_deep_index_drop_safety",
         "how": "diagnose_workshop_case(engine='postgresql', case_id=13, schema=..., table=...) 재실행",
         "expect": "duplicate_candidate 수 감소, blocked 수는 불변(보호 대상이 유지됐다는 확인)"},
        {"source": "pg_index 상세",
         "how": "같은 도구의 index_detail",
         "expect": "제거한 인덱스만 사라지고 REPLICA IDENTITY/제약 인덱스는 그대로 존재"},
    ]
    assessment = {"purpose": "drop_protection_candidates_not_incident", "low_usage_contrast": contrast,
                  "observation_window": observation, "detail_truncated": detail_truncated,
                  "identical_peer_usage_unknown": len(peer_usage_unknown)}
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "verdict_unknown_reason": verdict_unknown_reason,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL 14 — TOAST Dead Tuples (부모 vs TOAST 대조)
# ─────────────────────────────────────────────────────────────────────────────
# canonical(pg_std_toast_dead_tuples)은 DB 전역 합계만 준다 — 어느 부모 테이블의
# TOAST 인지 귀속되지 않는다. 그 귀속만 추가로 읽는다(부모↔TOAST 1:1 대조).
_PG14_TOAST_PAIRS = """
SELECT
  pn.nspname AS parent_schema,
  pc.relname AS parent_table,
  ps.n_live_tup AS parent_live_tup,
  ps.n_dead_tup AS parent_dead_tup,
  CASE WHEN (COALESCE(ps.n_live_tup, 0) + COALESCE(ps.n_dead_tup, 0)) > 0
       THEN round(100.0 * COALESCE(ps.n_dead_tup, 0)
                  / (COALESCE(ps.n_live_tup, 0) + COALESCE(ps.n_dead_tup, 0)), 2)
       ELSE 0 END AS parent_dead_pct,
  ps.last_vacuum AS parent_last_vacuum,
  ps.last_autovacuum AS parent_last_autovacuum,
  (ps.relid IS NOT NULL) AS parent_stats_present,
  pc.reloptions::text AS parent_reloptions,
  tc.relname AS toast_table,
  tc.reloptions::text AS toast_reloptions,
  (ts.relid IS NOT NULL) AS toast_stats_present,
  ts.n_live_tup AS toast_live_tup,
  ts.n_dead_tup AS toast_dead_tup,
  CASE WHEN (COALESCE(ts.n_live_tup, 0) + COALESCE(ts.n_dead_tup, 0)) > 0
       THEN round(100.0 * COALESCE(ts.n_dead_tup, 0)
                  / (COALESCE(ts.n_live_tup, 0) + COALESCE(ts.n_dead_tup, 0)), 2)
       ELSE 0 END AS toast_dead_pct,
  ts.last_vacuum AS toast_last_vacuum,
  ts.last_autovacuum AS toast_last_autovacuum,
  pg_relation_size(tc.oid) AS toast_bytes
FROM pg_class pc
JOIN pg_namespace pn ON pn.oid = pc.relnamespace
JOIN pg_class tc ON tc.oid = pc.reltoastrelid
LEFT JOIN pg_stat_all_tables ps ON ps.relid = pc.oid
LEFT JOIN pg_stat_all_tables ts ON ts.relid = tc.oid
WHERE pc.reltoastrelid <> 0
  AND pn.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND (%s = '' OR pn.nspname = %s)
ORDER BY ts.n_dead_tup DESC NULLS LAST
LIMIT 40
"""

_PG14_TOAST_DEAD_MIN = 10000  # canonical 정의의 dead_gt_10k 기준과 맞춘 설계 임계값
_PG14_PARENT_CLEAN_PCT = 5.0
_RELOPTION_FALSE = ("false", "off", "no", "0")
_RELOPTION_TRUE = ("true", "on", "yes", "1")


def _reloption_bool(reloptions, key: str):
    """'{autovacuum_enabled=false,...}' 형태에서 key 의 명시값을 읽는다. 미지정/해석불가는 None."""
    text = str(reloptions or "").strip().strip("{}")
    for item in text.split(","):
        name, sep, value = item.strip().strip('"').partition("=")
        if sep and name.strip().lower() == key:
            value = value.strip().lower()
            if value in _RELOPTION_FALSE:
                return False
            if value in _RELOPTION_TRUE:
                return True
    return None


def _pg14_parent_state(row) -> str:
    pct = _opt_num(row.get("parent_dead_pct"))
    if (row.get("parent_stats_present") is not True or _opt_num(row.get("parent_live_tup")) is None
            or _opt_num(row.get("parent_dead_tup")) is None or pct is None):
        return "unknown"
    return "clean_looking" if pct < _PG14_PARENT_CLEAN_PCT else "dead_present"


def _pg14_toast_state(row) -> str:
    dead = _opt_num(row.get("toast_dead_tup"))
    if row.get("toast_stats_present") is not True or dead is None:
        return "unknown"
    return "dead_over_threshold" if dead >= _PG14_TOAST_DEAD_MIN else "below_threshold"


def _pg14_autovacuum(row) -> dict:
    parent = _reloption_bool(row.get("parent_reloptions"), "autovacuum_enabled")
    toast = _reloption_bool(row.get("toast_reloptions"), "autovacuum_enabled")
    if toast is not None:
        effective = "toast_explicit_{}".format(str(toast).lower())
    elif parent is False:
        effective = "toast_unset_parent_false_may_apply"
    else:
        effective = "default_or_parent_enabled"
    return {"parent_autovacuum_enabled": parent, "toast_autovacuum_enabled": toast,
            "toast_effective_setting": effective}


def _diagnose_pg_14(cur, schema: str = "") -> dict:
    sources = {
        "toast_dead_tuples_dbwide": _canonical_source(cur, "pg_std_toast_dead_tuples"),
        "toast_parent_pairs": _native_source(cur, "pg_class.reltoastrelid 대조", _PG14_TOAST_PAIRS,
                                             "postgresql", (schema, schema)),
    }
    required = ("toast_dead_tuples_dbwide",)
    degraded = _degraded(sources, required)

    global_rows = sources["toast_dead_tuples_dbwide"].get("rows") or []
    global_agg = global_rows[0] if global_rows else {}
    pairs = sources["toast_parent_pairs"].get("rows") or []

    def pair_view(r):
        view = {"table": "{}.{}".format(r.get("parent_schema"), r.get("parent_table")),
                "parent_state": _pg14_parent_state(r), "toast_state": _pg14_toast_state(r),
                "parent_dead_tup": r.get("parent_dead_tup"), "parent_dead_pct": r.get("parent_dead_pct"),
                "parent_last_vacuum": r.get("parent_last_vacuum"),
                "parent_last_autovacuum": r.get("parent_last_autovacuum"),
                "toast_table": r.get("toast_table"), "toast_dead_tup": r.get("toast_dead_tup"),
                "toast_dead_pct": r.get("toast_dead_pct"), "toast_bytes": r.get("toast_bytes"),
                "toast_last_vacuum": r.get("toast_last_vacuum"),
                "toast_last_autovacuum": r.get("toast_last_autovacuum")}
        view.update(_pg14_autovacuum(r))
        return view

    views = [pair_view(r) for r in pairs]
    mismatched = [v for v in views
                  if v["parent_state"] == "clean_looking" and v["toast_state"] == "dead_over_threshold"]
    unattributed = [v for v in views
                    if v["toast_state"] == "dead_over_threshold" and v["parent_state"] == "unknown"]
    toast_unknown = [v for v in views if v["toast_state"] == "unknown"]
    av_flagged = [v for v in views
                  if v["parent_autovacuum_enabled"] is False or v["toast_autovacuum_enabled"] is False]

    detected = bool(mismatched) or (_opt_num(global_agg.get("toast_relations_dead_gt_10k")) or 0) > 0
    findings = []
    if (_opt_num(global_agg.get("toast_dead_tuples_total")) or 0) > 0:
        findings.append(_finding(
            "PG14-TOAST-DBWIDE", "medium",
            "DB 전역 pg_toast dead tuple 합계 {:.0f}건(관계 {:.0f}개, 1만 초과 {:.0f}개, 최대 비율 {:.2f}%). "
            "pg_stat_user_tables 는 pg_toast 를 구조적으로 제외하므로 get_table_bloat()/"
            "get_autovacuum_status() 는 이 상태를 '정상'으로 보고할 수 있다. "
            "이 값은 DB 전역 집계(n_dead_tup 추정)이며 특정 테이블로 귀속되지 않는다.".format(
                _num(global_agg.get("toast_dead_tuples_total")),
                _num(global_agg.get("toast_relations")),
                _num(global_agg.get("toast_relations_dead_gt_10k")),
                _num(global_agg.get("toast_dead_pct_max"))),
            global_agg))
    if mismatched:
        findings.append(_finding(
            "PG14-PARENT-CLEAN-TOAST-BLOATED", "high",
            "부모 통계가 존재하고 dead {}% 미만으로 보이는데 연결된 TOAST 보조 테이블만 dead tuple {}건 이상인 "
            "테이블 {}개. 값은 n_dead_tup 추정이며 물리 dead bytes 실측이 아니다. VACUUM (PROCESS_TOAST FALSE) "
            "처럼 TOAST 를 건너뛴 정리나 TOAST 쪽 autovacuum 설정이 원인 후보다.".format(
                _PG14_PARENT_CLEAN_PCT, _PG14_TOAST_DEAD_MIN, len(mismatched)),
            mismatched[:10]))
    if unattributed:
        findings.append(_finding(
            "PG14-PARENT-STATS-MISSING", "info",
            "TOAST dead tuple 은 많지만 부모 통계가 없거나 NULL 인 테이블 {}개(통계 미수집·권한 가능성). "
            "부모 NULL 은 '깨끗함'이 아니므로 부모 대비 차이를 판정하지 않는다.".format(len(unattributed)),
            unattributed[:10]))
    if toast_unknown:
        findings.append(_finding(
            "PG14-TOAST-STATS-MISSING", "info",
            "TOAST 통계가 없거나 NULL 인 쌍 {}개 — 'TOAST dead 없음'으로 보지 않는다.".format(len(toast_unknown)),
            [v["table"] for v in toast_unknown[:10]]))
    if av_flagged:
        findings.append(_finding(
            "PG14-AUTOVACUUM-DISABLED", "medium",
            "부모 또는 TOAST 에 autovacuum_enabled=false 가 명시된 테이블 {}개. TOAST 에 toast.autovacuum_enabled 를 "
            "따로 주지 않으면 부모 값이 적용될 수 있다(버전·조건별 확인 필요). wraparound 방지 autovacuum 은 이 설정과 "
            "무관하게 실행될 수 있으므로, 설정만으로 실행/미실행을 보장하지 않는다 — 마지막 vacuum 시각으로 확인한다.".format(
                len(av_flagged)),
            [{"table": v["table"], "parent_autovacuum_enabled": v["parent_autovacuum_enabled"],
              "toast_autovacuum_enabled": v["toast_autovacuum_enabled"],
              "toast_effective_setting": v["toast_effective_setting"],
              "toast_last_autovacuum": v["toast_last_autovacuum"]} for v in av_flagged[:10]]))
    if sources["toast_parent_pairs"].get("status") != "OK":
        findings.append(_finding(
            "PG14-ATTRIBUTION-UNAVAILABLE", "info",
            "부모↔TOAST 대조를 읽지 못했다({}). DB 전역 합계만으로 특정 테이블을 지목하지 않는다.".format(
                sources["toast_parent_pairs"].get("status")),
            {"status": sources["toast_parent_pairs"].get("status")}))
    elif not pairs:
        findings.append(_finding(
            "PG14-NO-TOAST-RELATION", "info",
            "조회 범위에 TOAST 보조 테이블을 가진 테이블이 없다(schema 인자 범위 확인). "
            "'TOAST bloat 없음'과 '대상 없음'은 다른 결론이다.",
            {"schema_filter": schema or "(전체 사용자 스키마)"}))

    targets = [v["table"] for v in mismatched[:5]]
    action_plan = {
        "automatic_writes_performed": False,
        "conditional": [
            {"when": "PG14-PARENT-CLEAN-TOAST-BLOATED 대상이 있는 경우 (대상: {})".format(targets or "없음"),
             "action": "부모 테이블에 일반 VACUUM 실행 — PROCESS_TOAST 기본값(TRUE)이면 TOAST 도 함께 정리된다",
             "tool": "run_vacuum(schema=<parent_schema>, table=<parent_table>)",
             "requires_approval": True,
             "precondition": "같은 시간창의 부모/TOAST 통계와 마지막 vacuum 시각, 장기 트랜잭션(케이스 11) 여부를 먼저 확인",
             "expected_effect": "pg_toast 해당 관계의 n_dead_tup 감소, toast_bytes 재사용 가능 공간 증가"},
            {"when": "autovacuum_enabled=false 가 의도된 설정이 아닌 경우",
             "action": "부모·TOAST 스토리지 파라미터 재검토(운영자 변경 작업)",
             "tool": None,
             "requires_approval": True},
            {"when": "TOAST 물리 크기 반환이 필요한 경우",
             "action": "유지보수 창에서 VACUUM FULL 별도 승인",
             "tool": "run_vacuum(..., full=True)  # REQUIRES_APPROVAL 반환",
             "requires_approval": True,
             "caution": "ACCESS EXCLUSIVE 잠금 — 운영 시간대 금지"},
        ],
        "do_not": [
            "get_table_bloat()/get_autovacuum_status() 의 '정상' 결과만으로 이 케이스를 배제하지 않는다(그 뷰는 pg_toast 제외).",
            "부모 통계 NULL/미수집을 '부모가 깨끗하다'로 해석하지 않는다.",
            "VACUUM (PROCESS_TOAST FALSE) 를 제안하지 않는다 — 이 케이스의 원인 후보 설정이다.",
            "DB 전역 합계를 특정 테이블의 수치로 바꿔 보고하지 않는다.",
            "reloptions 설정만으로 autovacuum 실행/미실행을 단정하지 않는다.",
        ],
    }

    before = {"dbwide": global_agg,
              "mismatched_tables": targets,
              "pairs_examined": len(pairs),
              "parent_stats_unknown": len([v for v in views if v["parent_state"] == "unknown"])}
    after_checks = [
        {"source": "canonical pg_std_toast_dead_tuples",
         "how": "diagnose_workshop_case(engine='postgresql', case_id=14, schema=...) 재실행",
         "expect": "toast_dead_tuples_total / toast_relations_dead_gt_10k 감소"},
        {"source": "부모↔TOAST 대조",
         "how": "같은 도구의 toast_parent_pairs",
         "expect": "대상 테이블의 toast_dead_tup 감소, toast_last_vacuum 갱신"},
    ]
    assessment = {"pairs": views[:10], "parent_clean_toast_bloated": targets,
                  "unattributed_toast_bloat": [v["table"] for v in unattributed[:10]],
                  "dead_tuple_semantics": "n_dead_tup estimate, not physical dead bytes"}
    return {"sources": sources, "required_sources": required, "degraded": degraded,
            "findings": findings, "detected": detected, "assessment": assessment,
            "action_plan": action_plan, "before": before, "after_checks": after_checks}

# ─────────────────────────────────────────────────────────────────────────────
# 디스패치 + @tool
# ─────────────────────────────────────────────────────────────────────────────
_CASE_RUNNERS = {
    "mysql-11": lambda cur, ctx: _diagnose_mysql_11(cur),
    "mysql-12": lambda cur, ctx: _diagnose_mysql_12(cur, ctx.get("baseline_identity")),
    "mysql-13": lambda cur, ctx: _diagnose_mysql_13(cur),
    "mysql-14": lambda cur, ctx: _diagnose_mysql_14(cur),
    "postgresql-11": lambda cur, ctx: _diagnose_pg_11(cur),
    "postgresql-12": lambda cur, ctx: _diagnose_pg_12(cur, ctx["schema"], ctx["include_physical_scan"]),
    "postgresql-13": lambda cur, ctx: _diagnose_pg_13(cur, ctx["schema"], ctx["table"]),
    "postgresql-14": lambda cur, ctx: _diagnose_pg_14(cur, ctx["schema"]),
}


def _validate_scope_args(engine: str, schema: str, table: str):
    """schema/table 인자는 식별자 검증을 통과해야 한다 (값은 바인드 파라미터로만 전달)."""
    checker = validate_identifier_mysql if engine == "mysql" else validate_identifier
    for label, value in (("schema", schema), ("table", table)):
        if value:
            try:
                checker(value)
            except Exception as exc:  # noqa: BLE001
                return {"status": "REJECTED", "reason": "invalid_{}: {}".format(label, _error_tag(exc))}
    return None


@tool
def list_workshop_diagnostic_cases() -> dict:
    """
    워크샵 추가 케이스(11~14) 진단 카탈로그와 수집 정의 가용성을 반환합니다. DB 접속 없음.

    각 케이스가 어떤 회색지대를 해소하는지, 어떤 canonical 수집 정의를 쓰는지,
    무엇을 주장하지 않는지(not_claimed)를 함께 제공합니다.
    """
    return {
        "observed_at": _now_iso(),
        "scope": "workshop cases 11~14 only (01~10 은 CloudWatch DI + 기본/확장 exporter 계층 "
                 "및 기존 진단 도구가 담당)",
        "cases": WORKSHOP_CASES,
        "case_keys": list(WORKSHOP_CASE_KEYS),
        "registered_tools": list(REGISTERED_TOOLS),
        "registration_note": (
            "케이스별로 @tool 을 만들지 않고 diagnose_workshop_case(engine, case_id) 한 개로 "
            "받는다. 등록되는 @tool 은 {} 두 개뿐이며, 이 모듈이 모델에 노출하는 도구 수는 "
            "2 개다. MCP Gateway 선언은 구성일 뿐 런타임 handler 동작은 이 저장소에 없다."
        ).format(", ".join(REGISTERED_TOOLS)),
        "collector_sources": collector_source_status(),
        "limits": {
            "max_rows_per_source": _ROW_LIMIT,
            "pg_statement_timeout_ms": _PG_STATEMENT_TIMEOUT_MS,
            "mysql_max_execution_time_ms": _MYSQL_MAX_EXEC_MS,
            "sql_chars_in_evidence": _SQL_CHARS,
            "note": "설계 제한값이며 측정된 부하가 아니다",
        },
        "safety": {
            "mode": "report_only",
            "performed_writes": False,
            "note": "모든 조회는 읽기 전용이며 조치는 계획으로만 반환된다. 실행은 기존 승인 경로의 "
                    "action 도구가 담당한다. 이 모듈은 새 정책 우회 경로를 만들지 않는다.",
        },
        "verification_status": (
            "로컬 모킹 테스트만 수행했다. 실 DB·실 AWS 에서 실행하거나 검증하지 않았다."
        ),
        "live_verified": False,
        "strict_runtime_requirement_verified": False,
    }


@tool
def diagnose_workshop_case(engine: str, case_id: int, schema: str = "", table: str = "",
                           include_physical_scan: bool = False) -> dict:
    """
    워크샵 추가 케이스(11~14)를 읽기 전용으로 진단합니다.

    canonical 수집 정의(custom-metrics/<engine>/*.yaml)를 그대로 실행하고, 그 집계만으로
    조치 대상을 고를 수 없는 부분만 경계가 고정된 네이티브 상세 읽기로 보완합니다.
    결과에는 구조화된 findings, 원시 메트릭(raw_metrics), 조건부 조치 계획, 조치 전/후
    확인 항목이 포함됩니다. 쓰기·조치는 수행하지 않습니다.

    사전 조건: bind_investigation_target() 으로 대상 DB 가 결속되어 있어야 합니다.

    Args:
        engine: "mysql" | "postgresql" (aurora-mysql / postgres 등 별칭 허용)
        case_id: 11 | 12 | 13 | 14
        schema: 조회 범위를 좁히는 스키마명 (PostgreSQL 12/13/14 에서 사용, 선택)
        table: 조회 범위를 좁히는 테이블명 (PostgreSQL 13 에서 사용, 선택)
        include_physical_scan: PostgreSQL 12 의 pgstattuple 물리 실측 opt-in (기본 False)

    Returns:
        진단 증거 JSON (case / target / raw_metrics / findings / verdict / action_plan /
        before_after_check / limits / safety)
    """
    started = time.time()
    normalized = _norm_engine_arg(engine)
    case_key = _case_key(normalized, case_id)

    if case_key not in _CASE_RUNNERS:
        return {"status": "UNSUPPORTED",
                "reason": "지원하지 않는 조합: engine={}, case_id={}".format(engine, case_id),
                "supported": list(WORKSHOP_CASE_KEYS),
                "note": "케이스 01~10 은 이 도구의 범위가 아니다(기존 진단 도구 사용)."}

    rejected = _validate_scope_args(normalized, schema, table)
    if rejected:
        return rejected

    bound = current_target()
    if not bound or not bound.get("db_identifier"):
        return {"status": "BLOCKED", "reason": "대상 DB 가 결속되지 않았다. "
                                               "bind_investigation_target() 을 먼저 호출한다.",
                "case": case_key}
    bound_engine = _norm_engine_arg(bound.get("engine") or "")
    if bound_engine and bound_engine != normalized:
        return {"status": "BLOCKED",
                "reason": "결속된 대상 엔진({})과 요청 엔진({})이 다르다. 대상 전환은 거부된다.".format(
                    bound.get("engine"), engine),
                "case": case_key}

    case_meta = dict(WORKSHOP_CASES[case_key])
    envelope = {
        "case": {"case_key": case_key, "engine": normalized, "case_id": case_id, **case_meta},
        "target": {"db_identifier": bound.get("db_identifier"),
                   "engine": bound.get("engine"), "grade": bound.get("grade"),
                   "incident_id": bound.get("incident_id")},
        "arguments": {"schema": schema, "table": table,
                      "include_physical_scan": bool(include_physical_scan)},
        "observed_at": _now_iso(),
    }

    conn = None
    connection_status = "OK"
    timeout_status = "NOT_APPLICABLE"
    result = None
    try:
        if normalized == "mysql":
            conn = _get_mysql_connection("readonly")
            cur = conn.cursor()
        else:
            conn = _get_db_connection("readonly")
            import psycopg2.extras  # 지연 import: MySQL 경로에서 불필요한 의존을 만들지 않는다
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            timeout_status = "OK"
            try:
                cur.execute(_pg_statement_timeout_sql(_PG_STATEMENT_TIMEOUT_MS))
            except Exception as exc:  # noqa: BLE001
                timeout_status = "NOT_SET: {}".format(_error_tag(exc))
    except Exception as exc:  # noqa: BLE001
        connection_status = "ERROR: {}".format(_error_tag(exc))

    baseline_identity = ((bound.get("db_identifier"), bound.get("engine") or "", bound.get("incident_id") or "")
                         if bound.get("db_identifier") else None)
    if connection_status == "OK":
        try:
            result = _CASE_RUNNERS[case_key](cur, {"schema": schema, "table": table,
                                                   "include_physical_scan": bool(include_physical_scan),
                                                   "target_key": bound.get("db_identifier"),
                                                   "baseline_identity": baseline_identity})
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    if result is None:
        envelope.update({
            "collection_status": "UNKNOWN",
            "collection_duration_ms": int((time.time() - started) * 1000),
            "source_status": {"connection": connection_status},
            "raw_metrics": {},
            "findings": [],
            "verdict": {"level": "UNKNOWN",
                        "reason": "DB 연결 실패로 어떤 소스도 수집하지 못했다: {}".format(connection_status),
                        "note": "연결 실패를 '정상'으로 바꾸지 않는다"},
            "action_plan": {"automatic_writes_performed": False, "conditional": [],
                            "do_not": ["수집 실패 상태에서 조치를 제안하지 않는다."]},
            "before_after_check": {"before": None, "after_read_checks": [],
                                   "note": "기준선을 수집하지 못했다"},
            "limits": {"max_rows_per_source": _ROW_LIMIT,
                       "pg_statement_timeout_ms": _PG_STATEMENT_TIMEOUT_MS,
                       "statement_timeout_status": timeout_status},
            "safety": {"mode": "report_only", "performed_writes": False},
            "live_verified": False,
            "strict_runtime_requirement_verified": False,
        })
        if case_key == "mysql-12":
            # 연결 실패 구간을 다음 호출의 시간창에 포함하지 않는다.
            envelope["my12_baseline_discarded"] = _my12_discard_baselines(baseline_identity)
        return envelope

    sources = result["sources"]
    degraded = result["degraded"]
    source_status = {"connection": connection_status}
    source_status.update(_source_statuses(sources))

    collection_status = "OK"
    if degraded:
        collection_status = "UNKNOWN"
    elif any(v != "OK" for k, v in source_status.items() if k != "connection"):
        collection_status = "PARTIAL"
    elif any(entry.get("truncated") for entry in sources.values() if isinstance(entry, dict)):
        collection_status = "TRUNCATED"

    envelope.update({
        "collection_status": collection_status,
        "collection_duration_ms": int((time.time() - started) * 1000),
        "source_status": source_status,
        "required_sources": list(result["required_sources"]),
        "degraded_required_sources": degraded,
        "raw_metrics": sources,
        "findings": result["findings"],
        "verdict": _verdict(result["detected"], degraded, case_meta.get("not_claimed", ""),
                            result.get("verdict_unknown_reason")),
        "action_plan": result["action_plan"],
        "before_after_check": {
            "before": result["before"],
            "after_read_checks": result["after_checks"],
            "note": "before 는 이 호출 시점의 읽기 전용 스냅샷이다. 조치 후 같은 도구를 다시 호출해 "
                    "after 를 수집하고, 두 값을 사람이 비교한다. 이 도구는 조치를 실행하지 않으므로 "
                    "after 값이 개선을 '증명'하지는 않는다(동시 변경 가능).",
        },
        "limits": {
            "max_rows_per_source": _ROW_LIMIT,
            "pg_statement_timeout_ms": _PG_STATEMENT_TIMEOUT_MS,
            "statement_timeout_status": timeout_status,
            "mysql_max_execution_time_ms": _MYSQL_MAX_EXEC_MS,
            "sql_chars_in_evidence": _SQL_CHARS,
            "note": "설계 제한값이며 측정된 부하가 아니다. 상한 도달 시 truncated=True 로 표시된다",
        },
        "safety": {
            "mode": "report_only",
            "performed_writes": False,
            "note": "읽기 전용. KILL/VACUUM/인덱스 생성·삭제/파라미터 변경을 수행하지 않으며 "
                    "승인 경로를 우회하지 않는다. SQL 본문은 리터럴 마스킹 후에만 포함된다.",
        },
        "verification_status": "로컬 모킹 테스트만 수행. 실 DB·실 AWS 미검증.",
        "live_verified": False,
        "strict_runtime_requirement_verified": False,
    })
    if result.get("assessment") is not None:
        envelope["case_assessment"] = result["assessment"]
    if "roles" in result:
        envelope["mdl_role_summary"] = result["roles"]
    if "chain" in result:
        envelope["lock_chain_shape"] = result["chain"]
    return envelope
