"""진단 레지스트리 manifest 동기화/검증 (오프라인, 소스 AST 기반).

용도
  --check            : 체크인된 manifest 가 현재 소스와 일치하는지 검사(드리프트 시 exit 1)
  --emit PATH        : 소스에서 유도한 manifest 를 PATH 에 기록(검토용, 체크인 전)
  --write            : 체크인 manifest 자체를 갱신(사람이 의도적으로 실행)
  --wiring-dir DIR   : reviews/<Engine>-wiring.json 을 읽어 아직 등록되지 않은 tool 후보 보고

이 스크립트는 네트워크/DB/AWS 호출을 하지 않으며, 대상 모듈을 import 하지도 않는다
(ast 로만 읽는다). 런타임 레지스트리는 이 스크립트가 만든 manifest 만 신뢰하고,
실행 시점에 소스를 reflection 하여 tool 을 자동 등록하지 않는다.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_ROOT = REPO_ROOT / "ai-agent"
sys.path.insert(0, str(AGENT_ROOT))

from diagnostics import load_registry  # noqa: E402
from diagnostics import source_verify  # noqa: E402
from diagnostics.registry import SCHEMA_VERSION  # noqa: E402

MANIFEST_PATH = AGENT_ROOT / "diagnostics" / "registry_manifest.json"

ENGINE_BY_MODULE = {
    "tools.mysql_diagnostic_tools": "mysql",
    "tools.db_diagnostic_tools": "postgresql",
    "tools.postgresql_target_diagnostics": "postgresql",
    "tools.sqlserver_diagnostic_tools": "sqlserver",
    "tools.oracle_diagnostic_tools": "oracle",
    "tools.elasticache_diagnostic_tools": "valkey_redis",
    "tools.dynamodb_diagnostic_tools": "dynamodb",
    "tools.workshop_diagnostic_tools": "workshop",
    # 아래 3개는 담당자 구현 완료 후 등록될 신규 bounded 직접 진단 모듈이다.
    # 파일이 없으면 유도 과정에서 자동으로 건너뛴다(선언만으로 등록되지 않는다).
    "tools.sqlserver_readonly_evidence": "sqlserver",
    "tools.oracle_readonly_evidence": "oracle",
    "tools.redis_readonly_evidence": "valkey_redis",
    "tools.cloudwatch_tools": "common",
    "tools.prometheus_tools": "common",
    "tools.log_analysis_tools": None,  # 함수명으로 엔진 결정
}

LOG_ENGINE_BY_PREFIX = (
    ("get_mysql_", "mysql"),
    ("get_postgresql_", "postgresql"),
    ("get_sqlserver_", "sqlserver"),
    ("get_oracle_", "oracle"),
    ("get_elasticache_", "valkey_redis"),
    ("analyze_log_", "common"),
)

ENGINE_DESCRIPTIONS = {
    "mysql": "Aurora/RDS MySQL 읽기 전용 상세 진단",
    "postgresql": "Aurora/RDS PostgreSQL 읽기 전용 상세 진단",
    "sqlserver": "RDS SQL Server 읽기 전용 진단(CloudWatch/Performance Insights)",
    "oracle": "RDS Oracle / Oracle Database@AWS 읽기 전용 진단",
    "valkey_redis": "ElastiCache(Valkey/Redis) 읽기 전용 진단",
    "dynamodb": "DynamoDB 읽기 전용 진단(CloudWatch/Control plane)",
    "workshop": "Workshop 시나리오 전용 읽기 전용 진단(Workshop 저장소에만 존재)",
    "common": "엔진 공통 읽기 전용 수집(CloudWatch/AMP/로그 추세)",
}

#: 등록 제외 대상과 이유(감사 기록용).
EXCLUDED = {
    "tools.db_diagnostic_tools.explain_query": "임의 SQL 입력 경로이며 레지스트리는 자유 SQL 실행을 허용하지 않는다",
    "tools.db_diagnostic_tools.explain_analyze_query": "EXPLAIN ANALYZE 는 실제 실행이므로 읽기 전용 레지스트리에서 제외",
    "tools.db_diagnostic_tools.bind_investigation_target": "조사 대상 바인딩은 상태 변경이므로 기존 Tool 경로로만 수행",
    "tools.db_action_tools.*": "DB 액션(쓰기) 모듈 전체 제외",
    "tools.mysql_action_tools.*": "MySQL 액션(쓰기) 모듈 전체 제외",
    "tools.approval.*": "승인(HITL) 경로는 진단 레지스트리 범위 밖",
    "tools.evidence_chain.*": "증거 체인 오케스트레이션은 리드 소유 공용 경로",
    "tools.baseline_verify.*": "before/after 검증 오케스트레이션은 리드 소유 공용 경로",
    "tools.prometheus_tools.query_amp": "임의 PromQL 입력 경로",
    "tools.prometheus_tools.query_amp_range": "임의 PromQL 입력 경로",
    "tools.prometheus_tools.query_amp_canonical": "임의 PromQL 입력 경로",
}

#: 레지스트리에 등록할 함수 허용 목록(모듈별). 소스에 없으면 건너뛰고, 여기에 없으면 등록하지 않는다.
INCLUDE = {
    "tools.cloudwatch_tools": [
        "get_metric_statistics", "get_db_instance_metrics", "get_performance_insights",
        "get_database_insight_metrics", "get_top_sql", "get_wait_events", "get_os_metrics",
    ],
    # get_engine_label_metrics: 라벨 차원 지표의 bounded top-N 읽기 경로(허용목록 전용).
    "tools.prometheus_tools": ["get_engine_metrics", "get_engine_label_metrics"],
}

#: DB 직접 연결 모듈(readonly 자격증명 + bind_target 가드 경로).
DB_DIRECT_MODULES = {
    "tools.db_diagnostic_tools",
    "tools.postgresql_target_diagnostics",
    "tools.mysql_diagnostic_tools",
    "tools.workshop_diagnostic_tools",
    "tools.sqlserver_readonly_evidence",
    "tools.oracle_readonly_evidence",
    "tools.redis_readonly_evidence",
}

#: 명시적 opt-in 이 필요한 비용 큰 파라미터.
OPT_IN_PARAMS = {
    "include_lock_waits": "승인된 단일 세션이 포함된 락 쌍 추가 조회; 기본 OFF",
    "include_histogram": "승인된 단일 digest의 누적 히스토그램 추가 조회; 기본 OFF, 자동조치 근거 아님",
    "include_engine_details": "SHOW ENGINE INNODB STATUS 추가 수집(부하/출력량 증가)",
    "include_innodb_status": "SHOW ENGINE INNODB STATUS 추가 수집(부하/출력량 증가)",
    "run_native_diag": "추가 네이티브 진단 쿼리 실행(부하 증가)",
    "enable_account_write_snapshot": "계정(USER) 축 누적 완료 DML 수/영향 행 수 1회 조회; 기본 OFF, 미지정 시 DB 연결 없음. 누적 스냅샷이며 구간 rate/HOST/SQL 원문이 아니고 자동조치 근거가 아니다",
    "include_physical_scan": "물리 스캔 계열 쿼리(테이블/인덱스 전수 접근 가능)",
    "allow_client_list": "CLIENT LIST(서버측 O(N), 상한 없음) 실행 — 기본 OFF",
    "include_memory": "세션별 메모리 집계 추가 수집(performance_schema 비용 증가)",
    "physical_scan": "운영자 환경설정과 호출 승인이 모두 필요한 단일 B-tree 물리 밀도 조회",
    "include_process_memory": "운영자 환경설정과 호출 승인이 모두 필요한 프로세스 PGA 상세 조회",
    "include_raw_buckets": "누적 히스토그램 버킷과 서버 식별 근거 추가 수집; 구간 차분은 별도 검증 필요",
    "include_autoscaling_config": "자동 확장 구성 읽기: DescribeScalableTargets 최대 5페이지 + 대상 보유 리소스별 DescribeScalingPolicies 최대 4리소스x2페이지, 최악 상한 13회(SDK 내부 재시도 별도; 실제 수행 횟수는 autoscaling_config.api_calls 에 기록); 기본 OFF, 별도 읽기 권한 필요",
    "include_kinesis_destination": "Kinesis Data Streams 연동 상태 읽기: DescribeKinesisStreamingDestination 정확히 1회(읽기 전용, 페이지네이션 없음); 기본 OFF, 별도 읽기 권한 필요",
}

CAPABILITY_ENVS = {
    "tools.db_diagnostic_tools.get_index_bloat.physical_scan": "AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED",
    "tools.oracle_readonly_evidence.get_oracle_session_evidence.include_process_memory": "AIOPS_ORACLE_PROCESS_MEMORY_ENABLED",
}

IDENT = r"^[A-Za-z0-9_$]{1,64}$"
QUALIFIED_IDENT = r"^[A-Za-z0-9_$]{1,64}(\.[A-Za-z0-9_$]{1,64})?$"
RESOURCE_ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,254}$"
FILTER_TEXT = r"^[A-Za-z0-9 _.:%|/-]{0,64}$"

#: 파라미터 이름별 검증 규칙(fail-closed). 소스 기본값보다 느슨해지지 않게 유지한다.
PARAM_RULES = {
    "limit": {"type": "int", "min": 1, "max": 200},
    "max_tables": {"type": "int", "min": 1, "max": 500},
    "max_results": {"type": "int", "min": 1, "max": 100},
    "period": {"type": "int", "min": 60, "max": 86400},
    "period_minutes": {"type": "int", "min": 1, "max": 1440},
    "bin_minutes": {"type": "int", "min": 1, "max": 1440},
    "minutes_back": {"type": "int", "min": 1, "max": 1440},
    "min_bloat_pct": {"type": "int", "min": 0, "max": 100},
    "min_age_days": {"type": "int", "min": 0, "max": 3650},
    "min_free_mb": {"type": "float", "min": 0, "max": 1048576},
    "min_query_time_sec": {"type": "float", "min": 0, "max": 3600},
    "case_id": {"type": "int", "min": 1, "max": 100},
    "schema": {"type": "str", "pattern": IDENT, "max_length": 64},
    "table": {"type": "str", "pattern": IDENT, "max_length": 64},
    "schema_name": {"type": "str", "pattern": IDENT, "max_length": 64},
    "table_name": {"type": "str", "pattern": QUALIFIED_IDENT, "max_length": 129},
    "index_name": {"type": "str", "pattern": IDENT, "max_length": 64},
    "metric_name": {"type": "str", "pattern": r"^[A-Za-z0-9_]{1,64}$", "max_length": 64},
    "namespace": {"type": "str", "pattern": r"^[A-Za-z0-9/_.-]{1,64}$", "max_length": 64},
    "engine": {"type": "str", "pattern": r"^[a-z0-9-]{1,32}$", "max_length": 32},
    "instance": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "instance_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "db_identifier": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "db_instance_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "cluster_or_instance_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "cache_cluster_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "replication_group_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "vm_cluster_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "container_db_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "pluggable_db_id": {"type": "str", "pattern": RESOURCE_ID, "max_length": 255},
    "dbi_resource_id": {"type": "str", "pattern": r"^[A-Za-z0-9-]{1,128}$", "max_length": 128},
    "resource_arn": {"type": "str", "pattern": r"^arn:aws[a-z-]*:[A-Za-z0-9-]+:[a-z0-9-]*:[0-9]{12}:.{1,480}$",
                     "max_length": 512},
    "log_group": {"type": "str", "pattern": r"^[A-Za-z0-9_./#:-]{1,512}$", "max_length": 512},
    "incident_id": {"type": "str", "pattern": r"^[A-Za-z0-9_.:-]{0,64}$", "max_length": 64},
    "queryid": {"type": "str", "pattern": r"^-?[0-9]{1,20}$", "max_length": 20},
    "sql_id": {"type": "str", "pattern": r"^[0-9a-zA-Z]{1,64}$", "max_length": 64},
    "query_hash": {"type": "str", "pattern": r"^(0x)?[0-9a-fA-F]{1,64}$", "max_length": 66},
    "digest": {"type": "str", "pattern": r"^[0-9a-f]{1,64}$", "max_length": 64},
    "error_pattern": {"type": "str", "pattern": FILTER_TEXT, "max_length": 64},
    "severity": {"type": "str", "pattern": FILTER_TEXT, "max_length": 64},
    "severity_filter": {"type": "str", "pattern": FILTER_TEXT, "max_length": 64},
    "event_filter": {"type": "str", "pattern": FILTER_TEXT, "max_length": 64},
    "max_indexes": {"type": "int", "min": 1, "max": 10},
    "is_cluster": {"type": "bool"},
    "include_background": {"type": "bool"},
    "include_limits": {"type": "bool"},
    "include_table_context": {"type": "bool"},
    "include_autoscaling_config": {"type": "bool"},
    "include_kinesis_destination": {"type": "bool"},
    "include_ttl": {"type": "bool"},
    "include_statement_history": {"type": "bool"},
    "include_engine_details": {"type": "bool"},
    "include_innodb_status": {"type": "bool"},
    "run_native_diag": {"type": "bool"},
    "enable_account_write_snapshot": {"type": "bool"},
    "include_physical_scan": {"type": "bool"},
    "sort_by": {"type": "enum"},
    "metric_group": {"type": "enum"},
    "group": {"type": "enum"},
    # CloudWatch 메트릭 그룹 선택(쉼표 구분). 그룹 이름 자체는 소스가 다시 검증한다.
    "metric_groups": {"type": "str", "pattern": r"^[a-z_]{1,24}(,[a-z_]{1,24}){0,9}$",
                      "max_length": 255},
    "max_metrics": {"type": "int", "min": 1, "max": 1000},
    "max_nodes": {"type": "int", "min": 1, "max": 30},
    "top_n": {"type": "int", "min": 1, "max": 50},
    "warn_pct": {"type": "float", "min": 0, "max": 100},
    "min_duration_seconds": {"type": "int", "min": 0, "max": 86400},
    "include_standalone": {"type": "bool"},
    "include_serverless": {"type": "bool"},
    "include_waits": {"type": "bool"},
    "include_memory": {"type": "bool"},
    "partition_by_wait": {"type": "bool"},
    "allow_client_list": {"type": "bool"},
    "physical_scan": {"type": "bool"},
    "include_process_memory": {"type": "bool"},
    "include_raw_buckets": {"type": "bool"},
    "target_index_oid": {"type": "int", "min": 0, "max": 4294967295},
    "target_relation_oid": {"type": "int", "min": 1, "max": 4294967295},
    "max_index_bytes": {"type": "int", "min": 1, "max": 268435456},
    "duration_ms": {"type": "int", "min": 1, "max": 5000},
    "lock_timeout_ms": {"type": "int", "min": 1, "max": 1000},
    "dbid": {"type": "int", "min": 0, "max": 4294967295},
    "userid": {"type": "int", "min": 0, "max": 4294967295},
    "toplevel": {"type": "str", "pattern": r"\A(?:true|false)?\Z", "max_length": 5},
}

#: 모듈별 상한이 공용 규칙보다 엄격한 경우. 소스가 조용히 절삭하는 값을 레지스트리가 먼저 거른다.
#: pattern_from=(모듈경로, 상수명) 은 공용 SQL 식별자 규칙 대신 그 모듈이 실제로 쓰는
#: 정규식 리터럴을 AST 로 읽어 그대로 쓴다. 손으로 베껴 적은 패턴이 모듈과 어긋나는 것을
#: 막기 위한 것이며, 불일치/부재 시 manifest 생성이 실패한다.
PARAM_RULE_OVERRIDES = {
    "tools.sqlserver_readonly_evidence.limit": {"type": "int", "min": 1, "max": 100},
    # 상한/기본값은 모듈 상수에서 읽는다(손으로 적으면 소스 가드와 갈라진다).
    "tools.dynamodb_diagnostic_tools.max_tables": {
        "type": "int", "min": 1,
        "max_from": ("tools/dynamodb_diagnostic_tools.py", "_MAX_TABLES_CAP")},
    "tools.dynamodb_diagnostic_tools.max_indexes": {
        "type": "int", "min": 1,
        "max_from": ("tools/dynamodb_diagnostic_tools.py", "_MAX_GSI_PER_CALL")},
    "tools.oracle_readonly_evidence.limit": {"type": "int", "min": 1, "max": 100},
    # top_n 상한은 모듈 하드 캡 상수에서 읽는다(엔트리별 max_top_n 은 런타임에서 더 조인다).
    "tools.prometheus_tools.top_n": {
        "type": "int", "min": 1,
        "max_from": ("tools/prometheus_tools.py", "LABEL_METRIC_HARD_CAP")},
    # metric 은 promql/{engine}_queries.yaml label_metrics 허용목록 키다. 자유 PromQL 이
    # 아니며 목록 밖 값은 런타임에서 UNKNOWN_LABEL_METRIC 으로 거부된다.
    "tools.prometheus_tools.metric": {
        "type": "str", "pattern": r"^[a-z0-9_]{1,64}$", "max_length": 64},
    # DynamoDB 테이블/인덱스 이름은 SQL 식별자가 아니라 AWS 리소스 이름 규칙이다
    # (하이픈/점 허용, 3~255자). 공용 table_name/index_name 규칙을 쓰면 실제 이름이 거부된다.
    "tools.dynamodb_diagnostic_tools.table_name": {
        "type": "str", "pattern_from": ("tools/dynamodb_diagnostic_tools.py", "_NAME_PATTERN"),
        "max_length": 255},
    "tools.dynamodb_diagnostic_tools.index_name": {
        "type": "str", "pattern_from": ("tools/dynamodb_diagnostic_tools.py", "_NAME_PATTERN"),
        "max_length": 255},
    # SDK 근거 파일은 관리자 디렉터리 안의 단순 basename 만 허용한다. 모듈이 BASENAME 을
    # fullmatch 로 검사하므로 레지스트리 패턴도 앵커를 붙여 같은 엄격도를 유지한다.
    # ElastiCache 캐시 클러스터/복제 그룹 식별자는 공용 RESOURCE_ID 가 아니라 모듈이 조회 전
    # 거부 기준으로 쓰는 _ID_PATTERN(영문자 시작, 영숫자/하이픈, 1~50자)이다. 공용 규칙을 쓰면
    # 레지스트리가 모듈보다 느슨해져 같은 오류가 두 형태(ArgumentError / invalid_target)로 갈린다.
    "tools.elasticache_diagnostic_tools.cache_cluster_id": {
        "type": "str",
        "pattern_from": ("tools/elasticache_diagnostic_tools.py", "_ID_PATTERN"),
        "max_length": 50},
    "tools.elasticache_diagnostic_tools.replication_group_id": {
        "type": "str",
        "pattern_from": ("tools/elasticache_diagnostic_tools.py", "_ID_PATTERN"),
        "max_length": 50},
    "tools.dynamodb_diagnostic_tools.evidence_file": {
        "type": "str", "pattern_from": ("tools/dynamodb_sdk_evidence.py", "BASENAME"),
        "anchor": True, "max_length": 86},
    # 노드 ID 는 숫자로 시작할 수 있고(0001), 길이 상한은 소스 bounded_identifier 와 같다.
    "tools.cloudwatch_tools.cache_node_id": {
        "type": "str", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$",
        "max_length": 256, "description": "ElastiCache 노드 1개만 조회할 때의 노드 ID. 생략하면 확인된 노드 전체를 노드별로 조회한다(노드 간 합산 없음). 숫자로 시작하는 ID('0001')를 허용하고 길이 상한은 소스 bounded_identifier(MAX_IDENTIFIER_LENGTH=256)와 같다. 대상 토폴로지에 없으면 소스가 거부한다."},
}

#: 기본 수집이 아니라 관리자 환경변수 가드가 모두 켜져야만 동작하는 도구.
#: 값은 (collection_mode, notes) 이며 registry.COLLECTION_MODES 안에서만 쓴다.
TOOL_MODE_OVERRIDES = {
    'tools.cloudwatch_tools.get_metric_statistics': ('on_demand', ["ElastiCache 는 노드 차원으로만 조회한다 — CacheClusterId 단독은 그룹 합산으로 읽힌다.", "노드가 2개 이상이면 평면 datapoints 는 비고 노드별 계열은 nodes[] 에만 있다(status=PARTIAL, issues=MULTI_NODE_PER_NODE_SERIES_ONLY). 노드 지정은 cache_node_id 로 한다.", "노드 선택은 cache_node_id 로 호출자가 한다. 토폴로지를 확인할 수 없거나 대상이 맞지 않으면 소스가 ValueError 로 거부한다 — 추측도, 그룹 합산도 하지 않는다.", "결측 통계는 0 이 아니라 키 부재로 표시되고, 수집이 없으면 status 는 NO_DATA 다."]),
    'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),
    'tools.mysql_diagnostic_tools.get_mysql_target_statement_evidence': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),
    'tools.mysql_diagnostic_tools.get_mysql_instrumentation_coverage': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),
    'tools.postgresql_target_diagnostics.get_pg_target_lock_graph': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),
    'tools.postgresql_target_diagnostics.get_pg_target_statement_stats': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),
    'tools.postgresql_target_diagnostics.get_pg_target_object_metadata': ('on_demand', ['승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록, opt-in bool, 운영자 환경변수만으로 실행 불가.', '사건·대상·인자·배포지문·만료에 결합된 1회성 진단승인 전용. 변경조치 권한 아님.', '실환경 미검증; 로컬 read-only 호출 계약만 검증. 원격 AgentCore 승인 전달은 검증되지 않음.']),

    "tools.mysql_diagnostic_tools.get_mysql_account_write_snapshot": (
        "on_demand",
        ["승인 필수: tools.diagnostic_workflow 실행 컨텍스트를 도구 내부에서 확인한다. registry 등록과 opt-in bool 만으로 실행 불가.",
         "기본 OFF opt-in: enable_account_write_snapshot=True 를 명시하지 않으면 DB 연결과 조회를 수행하지 않는다.",
         "계정(USER) 축 누적 완료 DML 문장 수/영향 행 수의 1표본 스냅샷이다. 구간 rate 를 산출하지 않으며 상위 N 은 총합도 최근 구간 상위도 아니다.",
         "HOST 와 SQL 원문/digest 를 수집하지 않는다 — 애플리케이션·배치 작업 식별이나 책임 귀속 근거가 아니다.",
         "LIMIT 은 반환 행 수 상한이며 서버 스캔 범위 상한이 아니다(GROUP BY 는 요약 행 전체를 집계).",
         "계정 통계 비활성/consumer OFF/instrument 비활성/server_uuid·uptime 불명/표본 혼합은 빈 결과가 아니라 사유 코드로 fail-closed 한다.",
         "실환경 미검증; 로컬 read-only 호출 계약만 오프라인으로 검증했다."],
    ),
    "tools.dynamodb_diagnostic_tools.get_dynamodb_sdk_evidence": (
        "opt_in",
        ["기본 비활성 opt-in: DBOPS_DDB_SDK_EVIDENCE=enabled, DBOPS_DDB_SDK_EVIDENCE_DIR, "
         "DBOPS_DDB_SDK_TABLE_ARN 3개 관리자 가드가 모두 설정되어야 동작한다.",
         "로컬 파일 리더 전용 — DynamoDB 데이터 API 호출이나 네트워크 접근을 하지 않는다.",
         "evidence_file 은 관리자 디렉터리 안의 .jsonl basename 만 허용하며 경로 입력이 아니다.",
         "SDK 래퍼 계측 배포는 애플리케이션 소유자 책임이며 이 도구가 수행하지 않는다."],
    ),
    "tools.prometheus_tools.get_engine_label_metrics": (
        "on_demand",
        ["라벨 차원 Custom 지표를 라벨째로 돌려주는 유일한 읽기 경로다. 질의는 "
         "promql/{engine}_queries.yaml 의 label_metrics 허용목록에만 있고 호출자는 키만 고른다 "
         "— 자유 PromQL 입력 경로가 아니다.",
         "sqlserver/oracle/mysql/postgresql/redis 및 aurora-, valkey, elasticache 별칭 "
         "지원(LABEL_ENGINE_ALIASES). elasticache_redis 별칭은 모듈 직접 호출에서만 통한다 — 레지스트리 engine "
         "인자 패턴 ^[a-z0-9-]{1,32}$ 가 underscore 를 허용하지 않기 때문이고, manifest engine 키 패턴 "
         "^[a-z][a-z0-9_]{0,31}$ 은 underscore 를 허용한다(실제 키 valkey_redis). label_metrics "
         "섹션이 없는 엔진은 UNSUPPORTED_ENGINE.",
         "direction 은 레지스트리 파라미터로 노출하지 않는다 — 엔트리 선언값을 쓴다(상한/방향을 "
         "호출자가 흔들지 못하게 한다).",
         "top_n 은 엔트리 max_top_n 과 모듈 하드 캡(LABEL_METRIC_HARD_CAP) 중 작은 값까지만 "
         "허용하고, 벗어나면 INVALID_TOP_N 으로 거부한다.",
         "HA 레플리카 중복은 to_canonical 로 먼저 접은 뒤 topk 하며, NaN/Inf 는 제외하고 "
         "원본 소스 시각이 엔트리 max_age_seconds 를 넘으면 값을 돌려주지 않는다.",
         "반환 라벨은 preserve_labels + HA 신원 라벨로 제한하고 나머지는 폐기한다. 값은 "
         "길이 상한에서 절단하며 SQL 전문/자격증명 류 키는 차단한다."],
    ),
    "tools.dynamodb_diagnostic_tools.get_dynamodb_usage_quota_metrics": (
        "opt_in",
        ["기본 비활성 opt-in: 함수 진입부가 DBOPS_DDB_USAGE_METRICS=enabled 가 아니면 "
         "status=disabled 로 즉시 반환한다(파라미터 가드가 아니라 환경 가드).",
         "활성화 시 ServiceQuotas ListServiceQuotas 와 CloudWatch ListMetrics 를 추가 호출하므로 "
         "상시 실행 대상이 아니다(API 요청 과금).",
         "공식 문서가 Usage metrics 의 네임스페이스/차원을 명시하지 않아 두 응답에서 확인되지 "
         "않으면 unknown 으로 돌려주고 0 으로 단정하지 않는다."],
    ),
}

#: 스키마가 지원하지 않거나(리스트/객체) 호출자가 지정해서는 안 되는 파라미터는 선언하지 않는다.
#: 소스 기본값이 그대로 적용되며, 필수 파라미터가 여기 있으면 manifest 생성이 실패한다.
_NO_APPROVAL_IN_REGISTRY = "승인 토큰은 진단 레지스트리 경로에 존재하지 않는다"
SKIP_PARAMS = {
    "sql": "자유 SQL 입력은 레지스트리가 제공하지 않는다(queryid 등 식별자 경로만 허용)",
    "region": "리전은 배포 환경/환경변수가 정한다",
    "statistics": "list 타입은 스키마 미지원",
    "amp_endpoint": "엔드포인트는 config/prometheus_config.yaml 가 정한다",
    "account_id": "HA 라벨 범위는 설정이 정한다",
    "region_label": "HA 라벨 범위는 설정이 정한다",
    "canonical": "HA 정규화 여부는 설정 기본값을 사용한다",
    "scope_aggregations": "HA 정규화 세부 옵션은 설정 기본값을 사용한다",
    "max_age_seconds": "신선도 허용치는 ha_canonical.yaml 기본값을 사용한다",
    "auto_compress": "응답 압축 여부는 기본값을 사용한다",
    "approval_id": "승인 토큰은 진단 레지스트리 경로에 존재하지 않는다",
    "approval_token": _NO_APPROVAL_IN_REGISTRY,
    "context": "dict 타입은 스키마 미지원",
    "params": "dict 타입은 스키마 미지원",
    "grade": "대상 등급은 바인딩 경로가 정한다",
}

#: 레지스트리 Tool 들이 런타임에 상대경로로 읽는 설정 파일(저장소에 실제로 있는 것만 등록).
CONFIG_CANDIDATES = {
    "config/db_config.yaml": "DB 직접 연결 Tool 의 엔드포인트/시크릿 ARN 해석",
    "config/prometheus_config.yaml": "common.get_engine_metrics 의 AMP 엔드포인트/리전",
    "config/thresholds.yaml": "진단 판정 임계값",
}

NOTES = [
    "모든 항목은 읽기 전용 수집 경로이며, 변경/액션/EXPLAIN ANALYZE 계열은 구조적으로 등록 불가다.",
    "manifest 는 체크인 산출물이다. 런타임은 소스 reflection 으로 tool 을 자동 등록하지 않는다.",
    "지원하지 않는 타입(list/dict)이나 호출자가 지정하면 안 되는 인자는 선언하지 않으며 소스 기본값이 쓰인다.",
    "opt_in 파라미터는 호출자가 allow_opt_in=True 를 명시하지 않으면 거부된다.",
    "AgentCore 호스팅 런타임 등록/배포는 이 파일로 수행되지 않는다(미배포).",
]



def module_regex_literal(source_file: str, const_name: str, anchor: bool = False) -> str:
    """모듈이 실제로 쓰는 re.compile 패턴 리터럴을 AST 로 읽는다(import 없음).

    anchor=True 는 모듈이 fullmatch 로 검증하는 패턴에 쓴다. 레지스트리는 re.match 로
    검사하므로 앵커가 없으면 접두 일치만으로 통과해 모듈보다 느슨해진다.
    """
    path = AGENT_ROOT / source_file
    if not path.is_file():
        raise SystemExit(f"{source_file}: pattern_from source not found")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if const_name not in targets:
            continue
        value = node.value
        literal_text = None
        if isinstance(value, ast.Call) and value.args:
            literal = value.args[0]
            if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                literal_text = literal.value
        if literal_text is None and isinstance(value, ast.Constant) and isinstance(value.value, str):
            literal_text = value.value
        if literal_text is not None:
            if anchor and not (literal_text.startswith("^") and literal_text.endswith("$")):
                return "^(?:%s)$" % literal_text
            return literal_text
        raise SystemExit(f"{source_file}#{const_name}: not a plain regex literal")
    raise SystemExit(f"{source_file}#{const_name}: constant not found")

def module_int_literal(source_file: str, const_name: str) -> int:
    """모듈이 실제로 강제하는 상한 상수를 AST 로 읽는다(import 없음).

    레지스트리 상한을 손으로 적으면 소스 가드와 갈라진다 — max_tables 는
    레지스트리 500, 모듈 _MAX_TABLES_CAP 200 으로 드리프트해 호출자가
    통과했다고 믿은 값이 모듈에서 invalid_argument 로 떨어졌다(사용자 보고).
    """
    path = AGENT_ROOT / source_file
    if not path.is_file():
        raise SystemExit(f"{source_file}: bound_from source not found")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if const_name not in [t.id for t in node.targets if isinstance(t, ast.Name)]:
            continue
        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, int) \
                and not isinstance(value.value, bool):
            return value.value
        raise SystemExit(f"{source_file}#{const_name}: not a plain int literal")
    raise SystemExit(f"{source_file}#{const_name}: constant not found")


def _engine_for(module: str, function: str) -> str | None:
    engine = ENGINE_BY_MODULE.get(module, "__unknown__")
    if engine == "__unknown__":
        return None
    if engine is not None:
        return engine
    for prefix, mapped in LOG_ENGINE_BY_PREFIX:
        if function.startswith(prefix):
            return mapped
    return None


FUNCTION_PARAM_RULE_OVERRIDES = {
 'tools.cloudwatch_tools.get_metric_statistics.period': {'type': 'int', 'min': 1,
                                                         'max': 86400,
                                                         'description': "1/5/10/20/30초(고해상도) 또는 60초의 배수, 최대 86400. 실제 허용 집합과 1440 datapoint 제약은 소스 validate_window 가 최종 검증한다. 레지스트리 경로는 정수만 받는다 — 정수값 float(예: 60.0) 허용은 모듈 직접 호출 범위다."},
 'tools.mysql_diagnostic_tools.get_mysql_instrumentation_coverage.include_instrument_prefixes': {'type': 'bool'},
 'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence.expected_host': {'max_length': 255,
                                                                                  'pattern': '^[A-Za-z0-9_$.:%-]{0,255}$',
                                                                                  'type': 'str'},
 'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence.expected_user': {'max_length': 255,
                                                                                  'pattern': '^[A-Za-z0-9_$.:%-]{0,255}$',
                                                                                  'type': 'str'},
 'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence.include_lock_waits': {'type': 'bool'},
 'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence.processlist_id': {'max': 9223372036854775807,
                                                                                   'min': 0,
                                                                                   'type': 'int'},
 'tools.mysql_diagnostic_tools.get_mysql_target_session_evidence.thread_id': {'max': 9223372036854775807,
                                                                              'min': 0,
                                                                              'type': 'int'},
 'tools.mysql_diagnostic_tools.get_mysql_target_statement_evidence.digest': {'max_length': 64,
                                                                             'pattern': '^[0-9a-f]{32,64}$',
                                                                             'type': 'str'},
 'tools.mysql_diagnostic_tools.get_mysql_target_statement_evidence.include_histogram': {'type': 'bool'},
 # schema_name 은 SQL 식별자 외에 예약 토큰 "(NULL)" 을 허용한다 — 소스 docstring(F6)이
 # SCHEMA_NAME IS NULL 을 명시 지목하는 유일한 입력으로 규정하므로 공용 식별자 규칙으로
 # 좁히면 그 지목 경로가 레지스트리에서 거부된다. \Z 는 모듈과 같은 엄격도(개행 불허)다.
 'tools.mysql_diagnostic_tools.get_mysql_target_statement_evidence.schema_name': {'max_length': 64,
                                                                                  'pattern': "^(?:[A-Za-z0-9_$]{0,64}|\\(NULL\\))\\Z",
                                                                                  'type': 'str'},
 # 계정 스냅샷 limit 은 소스가 1..10 을 보정 없이 거부한다(공용 max 200 은 더 느슨하다).
 'tools.mysql_diagnostic_tools.get_mysql_account_write_snapshot.limit': {'max': 10,
                                                                         'min': 1,
                                                                         'type': 'int'},
 # 소스가 security.sql_validator.validate_identifier(63자, 선행 숫자 불가)로 다시 검증한다.
 # 빈 문자열은 '범위 미지정' 기본값이라 허용하고, 위험 예약어 거부는 소스에 남긴다.
 'tools.mysql_diagnostic_tools.get_metadata_lock_detail.object_name': {'max_length': 63,
                                                                       'pattern': '^(?:[A-Za-z_][A-Za-z0-9_$]{0,62})?\\Z',
                                                                       'type': 'str'},
 'tools.mysql_diagnostic_tools.get_metadata_lock_detail.object_schema': {'max_length': 63,
                                                                         'pattern': '^(?:[A-Za-z_][A-Za-z0-9_$]{0,62})?\\Z',
                                                                         'type': 'str'},
 # Preserve the already registered LAST_SEEN filter; omitted means the source default None.
 'tools.mysql_diagnostic_tools.get_top_queries.lookback_minutes': {'max': 10080,
                                                                 'min': 1,
                                                                 'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_lock_graph.max_depth': {'max': 16,
                                                                            'min': 1,
                                                                            'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_lock_graph.target_backend_start': {'max_length': 64,
                                                                                       'pattern': '^[0-9TtZz:+. '
                                                                                                  '-]{0,64}$',
                                                                                       'type': 'str'},
 'tools.postgresql_target_diagnostics.get_pg_target_lock_graph.target_pid': {'max': 2147483647,
                                                                             'min': 0,
                                                                             'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_object_metadata.aspect': {'max_length': 24,
                                                                              'pattern': '^(extended_statistics|fk_support|index_equivalence)$',
                                                                              'type': 'str'},
 'tools.postgresql_target_diagnostics.get_pg_target_object_metadata.index_oid_a': {'max': 4294967295,
                                                                                   'min': 0,
                                                                                   'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_object_metadata.index_oid_b': {'max': 4294967295,
                                                                                   'min': 0,
                                                                                   'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_object_metadata.target_constraint_oid': {'max': 4294967295,
                                                                                             'min': 0,
                                                                                             'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_object_metadata.target_relation_oid': {'max': 4294967295,
                                                                                           'min': 0,
                                                                                           'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_statement_stats.dbid': {'max': 4294967295,
                                                                            'min': 0,
                                                                            'type': 'int'},
 'tools.postgresql_target_diagnostics.get_pg_target_statement_stats.queryid': {'max_length': 21,
                                                                               'pattern': '^-?[0-9]{1,20}$',
                                                                               'type': 'str'},
 'tools.postgresql_target_diagnostics.get_pg_target_statement_stats.toplevel': {'max_length': 5,
                                                                                'pattern': '^(?:true|false)?$',
                                                                                'type': 'str'},
 'tools.postgresql_target_diagnostics.get_pg_target_statement_stats.userid': {'max': 4294967295,
                                                                              'min': 0,
                                                                              'type': 'int'}}


def _parameter_entry(module: str, function: str, sparam: dict, skipped: list) -> dict | None:
    name = sparam["name"]
    if name in SKIP_PARAMS:
        if not sparam["has_default"]:
            raise SystemExit(f"{module}.{function}: required parameter {name!r} is in SKIP_PARAMS")
        skipped.append({"name": f"{module}.{function}.{name}", "reason": SKIP_PARAMS[name]})
        return None
    rule = (FUNCTION_PARAM_RULE_OVERRIDES.get(f"{module}.{function}.{name}")
            or PARAM_RULE_OVERRIDES.get(f"{module}.{name}") or PARAM_RULES.get(name))
    if rule is not None and "pattern_from" in rule:
        rule = dict(rule)
        source_file, const_name = rule.pop("pattern_from")
        rule["pattern"] = module_regex_literal(source_file, const_name,
                                               anchor=bool(rule.pop("anchor", False)))
    if rule is not None and "max_from" in rule:
        rule = dict(rule)
        source_file, const_name = rule.pop("max_from")
        rule["max"] = module_int_literal(source_file, const_name)
    if rule is None:
        if not sparam["has_default"]:
            raise SystemExit(
                f"{module}.{function}: required parameter {name!r} has no PARAM_RULES entry; "
                "add an explicit validation rule before registering"
            )
        skipped.append({"name": f"{module}.{function}.{name}",
                        "reason": "PARAM_RULES 미정의 — 선언하지 않으며 소스 기본값을 사용한다"})
        return None
    entry: dict = {"name": name, "type": rule["type"]}
    if rule["type"] == "enum":
        enum = sparam.get("enum")
        if not enum:
            raise SystemExit(f"{module}.{function}.{name}: enum rule requires a Literal annotation in source")
        entry["enum"] = list(enum)
    required = not sparam["has_default"]
    entry["required"] = required
    if not required:
        default = sparam["default"]
        if isinstance(default, (str, int, float, bool)) or default is None:
            entry["default"] = default
        else:
            entry["default"] = None
    for key in ("min", "max", "pattern", "max_length", "description"):
        if key in rule:
            entry[key] = rule[key]
    if name in OPT_IN_PARAMS:
        entry["opt_in"] = True
        entry["description"] = OPT_IN_PARAMS[name]
    capability_env = CAPABILITY_ENVS.get(f"{module}.{function}.{name}")
    if capability_env:
        entry["capability_env"] = capability_env
    return entry


def derive(agent_root: Path, repo_label: str) -> dict:
    modules = [m for m in ENGINE_BY_MODULE]
    engines: dict[str, dict] = {}
    skipped: list[dict] = []
    candidates = source_verify.source_tool_candidates(agent_root, modules)
    for key in sorted(candidates):
        info = candidates[key]
        module, function = info["module"], info["function"]
        if f"{module}.{function}" in EXCLUDED or f"{module}.*" in EXCLUDED:
            continue
        allowed = INCLUDE.get(module)
        if allowed is not None and function not in allowed:
            continue
        if allowed is None and not info["tool_decorated"]:
            continue
        engine = _engine_for(module, function)
        if engine is None:
            skipped.append({"name": key, "reason": "엔진 매핑 없음"})
            continue
        if info["write_pattern_hits"]:
            skipped.append({"name": key, "reason": f"쓰기/종료 패턴 감지 {info['write_pattern_hits']}"})
            continue
        params = []
        for sparam in info["params"]:
            entry = _parameter_entry(module, function, sparam, skipped)
            if entry is not None:
                params.append(entry)
        tool = {
            "name": f"{engine}.{function}",
            "module": module,
            "function": function,
            "description": info["doc"] or f"{function} (읽기 전용)",
            "collection_mode": "on_demand",
            "read_only": True,
            "tool_decorated": info["tool_decorated"],
            "requires_bound_target": module in DB_DIRECT_MODULES,
            "credential": "readonly" if module in DB_DIRECT_MODULES else "none",
            "source": "ai-agent/" + module.replace(".", "/") + ".py",
            "parameters": params,
        }
        override = TOOL_MODE_OVERRIDES.get(f"{module}.{function}")
        if override is not None:
            mode, notes = override
            tool["collection_mode"] = mode
            tool["notes"] = list(notes)
        engines.setdefault(engine, {"description": ENGINE_DESCRIPTIONS.get(engine, ""), "tools": []})
        engines[engine]["tools"].append(tool)
    for block in engines.values():
        block["tools"].sort(key=lambda t: t["name"])
    required_config = [rel for rel in sorted(CONFIG_CANDIDATES) if (agent_root / rel).is_file()]
    config_gaps = [
        {"path": rel, "used_for": CONFIG_CANDIDATES[rel],
         "impact": "파일이 없으면 해당 Tool 은 설정 기본값/빈 설정으로 동작한다(미배선 상태)"}
        for rel in sorted(CONFIG_CANDIDATES) if rel not in required_config
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "repo": repo_label,
        "generated_by": "scripts/diagnostics-registry-sync.py (ast only, offline)",
        "required_config": required_config,
        "config_gaps": config_gaps,
        "engines": {k: engines[k] for k in sorted(engines)},
        "excluded": [{"name": k, "reason": v} for k, v in sorted(EXCLUDED.items())],
        "skipped": skipped,
        "notes": list(NOTES),
    }


def dumps(manifest: dict) -> str:
    return json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"


def wiring_pending(agent_root: Path, wiring_dir: Path, manifest: dict) -> dict:
    """reviews/<Engine>-wiring.json 선언 중 아직 manifest 에 없는 항목을 보고한다."""
    registered = {
        (tool["module"], tool["function"])
        for block in manifest["engines"].values()
        for tool in block["tools"]
    }
    source = source_verify.source_tool_candidates(agent_root, [m for m in ENGINE_BY_MODULE])
    pending: list[dict] = []
    missing_source: list[dict] = []
    if not wiring_dir.is_dir():
        return {"wiring_dir": str(wiring_dir), "exists": False, "pending": [], "missing_source": []}
    for path in sorted(wiring_dir.glob("*-wiring.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            missing_source.append({"file": path.name, "error": str(exc)})
            continue
        for tool in data.get("tools", []) or []:
            module = str(tool.get("module", ""))
            function = str(tool.get("function", ""))
            if not module.startswith("tools."):
                module = "tools." + module.replace(".py", "").replace("/", ".").split("tools.")[-1]
            key = (module, function)
            if key in registered:
                continue
            record = {
                "engine": data.get("engine", path.stem.split("-")[0]),
                "module": module,
                "function": function,
                "declared_collection_mode": tool.get("collection_mode", ""),
                "source_present": f"{module}.{function}" in source,
            }
            if record["source_present"]:
                record["source_params"] = [p["name"] for p in source[f"{module}.{function}"]["params"]]
                record["write_pattern_hits"] = source[f"{module}.{function}"]["write_pattern_hits"]
                pending.append(record)
            else:
                missing_source.append(record)
    return {"wiring_dir": str(wiring_dir), "exists": True, "pending": pending, "missing_source": missing_source}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="체크인 manifest 와 소스 정합성 검사")
    parser.add_argument("--emit", type=Path, help="유도된 manifest 를 파일로 기록(검토용)")
    parser.add_argument("--write", action="store_true", help="체크인 manifest 갱신")
    parser.add_argument("--wiring-dir", type=Path, help="reviews/<Engine>-wiring.json 디렉터리")
    parser.add_argument("--repo-label", default=REPO_ROOT.name)
    args = parser.parse_args(argv)

    derived = derive(AGENT_ROOT, args.repo_label)
    result: dict = {
        "repo": args.repo_label,
        "manifest_path": str(MANIFEST_PATH),
        "derived_tools": sum(len(b["tools"]) for b in derived["engines"].values()),
        "derived_engines": sorted(derived["engines"]),
        "skipped": derived["skipped"],
    }

    if args.emit:
        args.emit.parent.mkdir(parents=True, exist_ok=True)
        args.emit.write_text(dumps(derived), encoding="utf-8")
        result["emitted"] = str(args.emit)

    if args.write:
        MANIFEST_PATH.write_text(dumps(derived), encoding="utf-8")
        result["written"] = True

    drift: list[str] = []
    if MANIFEST_PATH.is_file():
        checked_in = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        current = {k: v for k, v in checked_in.items() if k != "skipped"}
        expected = {k: v for k, v in derived.items() if k != "skipped"}
        if current != expected:
            for engine in sorted(set(expected["engines"]) | set(current.get("engines", {}))):
                cur = {t["name"] for t in current.get("engines", {}).get(engine, {}).get("tools", [])}
                exp = {t["name"] for t in expected["engines"].get(engine, {}).get("tools", [])}
                for name in sorted(exp - cur):
                    drift.append(f"missing in manifest: {name}")
                for name in sorted(cur - exp):
                    drift.append(f"not derivable from source: {name}")
            if not drift:
                drift.append("manifest content differs from source-derived manifest (metadata/parameters)")
    else:
        drift.append(f"manifest file is absent: {MANIFEST_PATH}")
    result["drift"] = drift

    registry_report = None
    if MANIFEST_PATH.is_file():
        registry = load_registry(MANIFEST_PATH)
        registry_report = registry.verify_sources(REPO_ROOT)
        result["verify_sources"] = {
            "ok": registry_report["ok"],
            "checked_tools": registry_report["checked_tools"],
            "errors": registry_report["errors"],
            "warnings": registry_report["warnings"],
        }

    if args.wiring_dir:
        result["wiring"] = wiring_pending(AGENT_ROOT, args.wiring_dir, derived)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.check:
        failed = bool(drift) or (registry_report is not None and not registry_report["ok"])
        return 1 if failed else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
