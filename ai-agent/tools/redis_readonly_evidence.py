"""redis_readonly_evidence.py — Valkey/Redis 네이티브 읽기전용 증거 수집 (COMPLETENESS-2026-10-25)

왜 이 모듈이 필요한가
---------------------
tools/elasticache_diagnostic_tools.py 는 CloudWatch 만 본다. CloudWatch/DI 와
redis_exporter 기본·확장 수집은 "노드 단위 집계값"은 주지만 다음을 주지 못한다.
  * run_id — 재시작/페일오버로 카운터가 리셋됐는지. 누적 카운터만으로는
    "증가가 멈춤"과 "노드가 교체됨"을 구분할 수 없다.
  * maxmemory / maxmemory-policy 와 used_memory 의 관계 — Evictions>0 의 원인이
    정책(allkeys-lru)인지 한도 미설정(maxmemory=0)인지.
  * master_link_status / master_last_io_seconds_ago — ReplicationLag 수치가
    "지연"인지 "링크 끊김"인지.
  * 관측 시각(server_time_usec)과 수집기 시각의 차이.
이 모듈은 그 공백만 메우는 읽기전용 증거 수집기다. 조치/변경/권한확대는 하지 않는다.

경계 (모두 문구가 아니라 코드로 강제)
--------------------------------------
* 대상 결속 필수: security.action_guard.current_target() 이 없으면 소켓을 열지 않는다.
  credential 은 resolve_credential('redis','readonly') 로만 얻고, Secret 의 host 는
  verify_connected_host 로 대상 엔드포인트 화이트리스트와 대조한다. fallback 없음.
* 호출자 입력 0: 도구 인자에 host/port/user/password/TLS/명령/타임아웃/상한이 없다.
  get_redis_client_evidence 의 allow_client_list(bool) 하나만 받는다.
* TLS 기본 필수 + 인증서 검증 필수. Secret 이 ssl_cert_reqs=none/optional 을 요구하면
  그 요구를 따르지 않고 차단한다(검증 비활성화 요청은 수용하지 않는다).
* 명령 allowlist: INFO <memory|stats|clients|replication|server>, ROLE, CLIENT LIST 뿐.
  SCAN/KEYS/MONITOR/SLOWLOG/COMMANDLOG/CONFIG/DEBUG/LATENCY/ACL 은 전송 자체를 거부한다.
  (SLOWLOG/COMMANDLOG/LATENCY/CONFIG/ACL LOG 는 Lua 수집기와 옵트인 D 수집기
   custom-metrics/redis/optional-external-diagnostics/valkey_external_diag.py 담당 — 중복 구현하지 않는다.)
* 고정 타임아웃(연결/읽기)과 1회 실행 전체 데드라인, 동시 수집 1건, 재호출 최소 간격.
* 원문 비노출: 키 이름/값, 클라이언트 IP(addr/laddr), 클라이언트 name, ACL username,
  드라이버 예외 원문을 결과에 담지 않는다. 엔진이 정의한 열거값(명령명/플래그/상태)과
  수치·식별자(client id, run_id)만 남긴다.

CLIENT LIST 비용 (기본 OFF 인 이유)
-----------------------------------
CLIENT LIST 는 서버에서 전체 클라이언트를 순회하는 O(N) 명령이고, 서버측 LIMIT/페이지네이션이
없다(TYPE/ID 필터만 있고 "앞 N건만" 이라는 서버측 절삭이 없다). 따라서
클라이언트측 행/바이트 상한은 서버 비용을 줄이지 못한다 — 응답을 다 만든 뒤 우리가 버리는 것뿐이다.
유일한 실질 보호는 (1) 기본 미수집, (2) 호출 전 connected_clients 예산 검사로 큰 노드에서는
아예 실행하지 않기, (3) 재호출 간격 제한이다. 이 모듈은 셋 다 구현한다.

반환 계약 (tools/diagnostic_observation.normalize_rows 호환)
-------------------------------------------------------------
  {"status": OK|PARTIAL|ERROR|PERMISSION_DENIED|UNSUPPORTED|BLOCKED|OPT_IN_REQUIRED|
             BUSY|COOLDOWN|TIMEOUT|INVALID_INPUT|NO_DATA|TRUNCATED,
   "reason_code": <상세 코드>, "implemented": bool, "observed_at": ISO8601,
   "rows": [ {타입이 있는 지표 1행 = 스냅샷} ],  # client 도구는 클라이언트 행 목록
   "sections": {...}, "metrics": {...}, "unknown_fields": [...], "observation": {...},
   "limits": {...}, "target": {...}, "commands_executed": [...]}
status 가 OK 가 아니어도 rows 는 항상 list 이며, 모르는 값은 0 이 아니라 None + unknown_fields 다.
count 류 필드를 만들어내지 않는다(수신한 응답에 대한 사실만 기록).

검증: ai-agent/tests/test_completeness_native_redis.py (오프라인, 드라이버/Secrets Manager 스텁).
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from strands import tool

from security.action_guard import (
    GuardError,
    current_target,
    resolve_credential,
    verify_connected_host,
)

COLLECTOR_REVISION = "20261025"

# 고정 상한 (호출자가 바꿀 수 없다)
CONNECT_TIMEOUT_SEC = 3.0
SOCKET_TIMEOUT_SEC = 3.0
ADMISSION_DEADLINE_SEC = 10.0     # 각 명령 '발행 전' 검사하는 soft 입장 한도 (벽시계 보장 아님)
SECRETS_CONNECT_TIMEOUT_SEC = 2.0
SECRETS_READ_TIMEOUT_SEC = 3.0
RUNTIME_MIN_INTERVAL_SEC = 15.0   # 동일 대상 재호출 최소 간격(런타임 스냅샷)
CLIENT_MIN_INTERVAL_SEC = 300.0   # 동일 대상 재호출 최소 간격(CLIENT LIST)
MAX_INFO_LINES = 4000             # INFO 응답 파싱 라인 상한
MAX_FIELD_CHARS = 256             # 값 문자열 상한
MAX_UNKNOWN_FIELDS_REPORTED = 200
MAX_REPLICAS = 32                 # replication slaveN 파싱 상한
MAX_CLIENT_ROWS = 50              # 인코딩해서 내보내는 클라이언트 행 상한
MAX_CLIENT_SCAN_LINES = 5000      # CLIENT LIST 파싱 라인 상한(집계 포함)
MAX_CLIENT_REPLY_BYTES = 1 << 20  # 파싱하는 CLIENT LIST 응답 바이트 상한
CLIENT_COUNT_BUDGET_DEFAULT = 2000
CLIENT_COUNT_BUDGET_HARD_MAX = 5000
MAX_INT_BITS = 256                # 전송 계층이 버리는 거대 정수는 여기서 unknown 으로 남긴다
MAX_RESULT_BYTES = 98304          # 결과 전체(중첩 detail 포함) UTF-8 바이트 상한

# ElastiCache/Valkey/Redis 를 같은 엔진 계열로 보는 모듈 로컬 별칭.
# security/action_guard.py 는 수정하지 않는다. 후보는 모두 redis 계열이므로
# 이 재시도는 "엔진 이름 표기 차이 해소"이고 대상/credential/host 검증을 완화하지 않는다.
ENGINE_CANDIDATES = ("redis", "valkey", "elasticache", "elasticache_redis")

_ALLOWED_COMMANDS = {
    ("INFO", "SERVER"), ("INFO", "MEMORY"), ("INFO", "CLIENTS"),
    ("INFO", "REPLICATION"), ("INFO", "STATS"), ("INFO", "PERSISTENCE"),
    ("ROLE",),
    ("CLIENT", "LIST"),
}

# GAP-FIX 20261025: persistence 섹션 추가. 기존 5개 섹션만 읽어서, 지연/쓰기거부 사건에서
#   '지금 RDB/AOF 작업이나 fork 가 진행 중인가' 를 이 도구만으로는 확인할 수 없었다.
#   수집기 Lua 는 이미 INFO persistence 파생을 노출하는데(custom-metrics/redis/
#   redis-custom-metrics.lua 12절) AI 의 사건 시점 증거 경로에는 없던 비대칭을 닫는다.
#   current_fork_perc / current_cow_size / current_save_keys_* / async_loading 은
#   Lua 주석 기준 E0 exporter·CW 모두 제공하지 않는 진행 중 상태다. rdb/aof 상태 필드는
#   E0 에도 있으나 같은 스냅샷 안에서 진행률을 해석하려면 함께 필요하다(중복 수집이 아니라
#   on-demand 1회 조회의 해석 문맥). KEYSPACE 는 추가하지 않는다 — db별 keys/expires/
#   avg_ttl 은 E0(redis_db_keys / redis_db_avg_ttl_seconds)가 이미 제공하므로 E0 우선이다.
_INFO_SECTIONS = ("server", "memory", "clients", "replication", "stats", "persistence")

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._\-]{0,253})$")
_INFO_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
_CMD_NAME_RE = re.compile(r"^[a-z][a-z0-9|._\-]{0,31}$")
_FLAGS_RE = re.compile(r"^[A-Za-z]{1,16}$")
_EVENTS_RE = re.compile(r"^[rw]{0,2}$")
_SLAVE_KEY_RE = re.compile(r"^slave(\d{1,3})$")

# INFO 필드 allowlist. (결과 키, 타입) — 목록에 없는 필드는 개수만 센다.
#   타입 'count' = 음수가 될 수 없는 개수/바이트 (음수면 값으로 믹지 않고 unknown).
#   타입 'int'   = 엔진이 -1 등 sentinel 을 쓰는 부호 있는 값(offset/last_io/multi).
#   INFO stats 의 total_error_replies 는 전송 계층이 'error' 포함 키를 비밀 후보로 제거하므로
#   total_err_replies 로 저장한다(원 필드명은 INFO_FIELD_ORIGIN 에 기록).
_INFO_FIELDS = {
    "server": {
        "redis_version": ("redis_version", "token"),
        "valkey_version": ("valkey_version", "token"),
        "redis_mode": ("redis_mode", "token"),
        "run_id": ("run_id", "token"),
        "uptime_in_seconds": ("uptime_in_seconds", "count"),
        "uptime_in_days": ("uptime_in_days", "count"),
        "process_id": ("process_id", "count"),
        "server_time_usec": ("server_time_usec", "count"),
        "io_threads_active": ("io_threads_active", "count"),
        "arch_bits": ("arch_bits", "count"),
    },
    "memory": {
        "used_memory": ("used_memory", "count"),
        "used_memory_rss": ("used_memory_rss", "count"),
        "used_memory_peak": ("used_memory_peak", "count"),
        "used_memory_dataset": ("used_memory_dataset", "count"),
        "used_memory_lua": ("used_memory_lua", "count"),
        "used_memory_scripts": ("used_memory_scripts", "count"),
        "number_of_cached_scripts": ("number_of_cached_scripts", "count"),
        "maxmemory": ("maxmemory", "count"),
        "maxmemory_policy": ("maxmemory_policy", "token"),
        "mem_fragmentation_ratio": ("mem_fragmentation_ratio", "float"),
        "mem_fragmentation_bytes": ("mem_fragmentation_bytes", "int"),
        "allocator_frag_ratio": ("allocator_frag_ratio", "float"),
        "mem_clients_normal": ("mem_clients_normal", "count"),
        "mem_clients_slaves": ("mem_clients_replicas", "count"),
        "mem_replication_backlog": ("mem_replication_backlog", "count"),
        "mem_not_counted_for_evict": ("mem_not_counted_for_evict", "count"),
        "mem_allocator": ("mem_allocator", "token"),
    },
    "persistence": {
        "loading": ("loading", "count"),
        "async_loading": ("async_loading", "count"),
        "rdb_bgsave_in_progress": ("rdb_bgsave_in_progress", "count"),
        "rdb_last_bgsave_status": ("rdb_last_bgsave_status", "token"),
        "rdb_last_save_time": ("rdb_last_save_time", "count"),
        "rdb_changes_since_last_save": ("rdb_changes_since_last_save", "count"),
        "rdb_last_bgsave_time_sec": ("rdb_last_bgsave_time_sec", "int"),
        "rdb_last_cow_size": ("rdb_last_cow_size", "count"),
        "aof_enabled": ("aof_enabled", "count"),
        "aof_rewrite_in_progress": ("aof_rewrite_in_progress", "count"),
        "aof_rewrite_scheduled": ("aof_rewrite_scheduled", "count"),
        "aof_last_bgrewrite_status": ("aof_last_bgrewrite_status", "token"),
        "aof_last_write_status": ("aof_last_write_status", "token"),
        "aof_last_cow_size": ("aof_last_cow_size", "count"),
        "current_fork_perc": ("current_fork_perc", "float"),
        "current_cow_size": ("current_cow_size", "count"),
        "current_cow_peak": ("current_cow_peak", "count"),
        "current_cow_size_age": ("current_cow_size_age", "count"),
        "current_save_keys_processed": ("current_save_keys_processed", "count"),
        "current_save_keys_total": ("current_save_keys_total", "count"),
        "total_forks": ("total_forks", "count"),
    },
    "clients": {
        "connected_clients": ("connected_clients", "count"),
        "cluster_connections": ("cluster_connections", "count"),
        "maxclients": ("maxclients", "count"),
        "blocked_clients": ("blocked_clients", "count"),
        "tracking_clients": ("tracking_clients", "count"),
        "pubsub_clients": ("pubsub_clients", "count"),
        "watching_clients": ("watching_clients", "count"),
        "clients_in_timeout_table": ("clients_in_timeout_table", "count"),
        "total_watched_keys": ("total_watched_keys", "count"),
        "total_blocking_keys": ("total_blocking_keys", "count"),
        "client_recent_max_input_buffer": ("client_recent_max_input_buffer", "count"),
        "client_recent_max_output_buffer": ("client_recent_max_output_buffer", "count"),
    },
    "replication": {
        "role": ("role", "token"),
        "connected_slaves": ("connected_replicas", "count"),
        "master_failover_state": ("master_failover_state", "token"),
        "master_replid": ("master_replid", "token"),
        "master_repl_offset": ("master_repl_offset", "count"),
        "master_link_status": ("master_link_status", "token"),
        "master_last_io_seconds_ago": ("master_last_io_seconds_ago", "int"),
        "master_sync_in_progress": ("master_sync_in_progress", "count"),
        "slave_read_repl_offset": ("replica_read_repl_offset", "count"),
        "slave_repl_offset": ("replica_repl_offset", "count"),
        "slave_priority": ("replica_priority", "count"),
        "slave_read_only": ("replica_read_only", "count"),
        "repl_backlog_active": ("repl_backlog_active", "count"),
        "repl_backlog_size": ("repl_backlog_size", "count"),
        "repl_backlog_histlen": ("repl_backlog_histlen", "count"),
        "second_repl_offset": ("second_repl_offset", "int"),
    },
    "stats": {
        "total_connections_received": ("total_connections_received", "count"),
        "total_commands_processed": ("total_commands_processed", "count"),
        "instantaneous_ops_per_sec": ("instantaneous_ops_per_sec", "count"),
        "total_net_input_bytes": ("total_net_input_bytes", "count"),
        "total_net_output_bytes": ("total_net_output_bytes", "count"),
        "instantaneous_input_kbps": ("instantaneous_input_kbps", "float"),
        "instantaneous_output_kbps": ("instantaneous_output_kbps", "float"),
        "rejected_connections": ("rejected_connections", "count"),
        "sync_full": ("sync_full", "count"),
        "sync_partial_ok": ("sync_partial_ok", "count"),
        "sync_partial_err": ("sync_partial_err", "count"),
        "expired_keys": ("expired_keys", "count"),
        "expired_subkeys": ("expired_subkeys", "count"),
        "evicted_keys": ("evicted_keys", "count"),
        "evicted_clients": ("evicted_clients", "count"),
        "keyspace_hits": ("keyspace_hits", "count"),
        "keyspace_misses": ("keyspace_misses", "count"),
        "pubsub_channels": ("pubsub_channels", "count"),
        "latest_fork_usec": ("latest_fork_usec", "count"),
        "total_forks": ("total_forks", "count"),
        "total_reads_processed": ("total_reads_processed", "count"),
        "total_writes_processed": ("total_writes_processed", "count"),
        "total_error_replies": ("total_err_replies", "count"),
        "unexpected_error_replies": ("unexpected_err_replies", "count"),
    },
}

# 섹션별 '핵심 필수' 키. 하나라도 없거나 값이 해석 불가면 섹션을 OK 로 두지 않는다.
# 각 항목은 대체 가능 그룹(버전에 따라 이름이 다른 경우)이고, 그룹 중 하나는 반드시 있어야 한다.
# 여기 없는 필드의 부재는 '엔진/배포 버전에 따른 optional 부재'로 따로 센다(상태 승격 안 함).
_REQUIRED_FIELDS = {
    "server": (("run_id",), ("uptime_in_seconds",), ("redis_version", "valkey_version")),
    "memory": (("used_memory",), ("maxmemory",), ("maxmemory_policy",)),
    "clients": (("connected_clients",),),
    "replication": (("role",),),
    "stats": (("evicted_keys",), ("keyspace_hits",), ("keyspace_misses",)),
    "persistence": (("loading",), ("rdb_bgsave_in_progress",)),
}

INFO_FIELD_ORIGIN = {
    "total_err_replies": "INFO stats total_error_replies",
    "unexpected_err_replies": "INFO stats unexpected_error_replies",
    "connected_replicas": "INFO replication connected_slaves",
    "replica_repl_offset": "INFO replication slave_repl_offset",
    "replica_read_repl_offset": "INFO replication slave_read_repl_offset",
    "replica_priority": "INFO replication slave_priority",
    "replica_read_only": "INFO replication slave_read_only",
    "mem_clients_replicas": "INFO memory mem_clients_slaves",
}

# CLIENT LIST 필드 중 내보내는 것만. addr/laddr(IP), name, user(ACL), lib-name/lib-ver 는 제외.
_CLIENT_FIELDS = {
    "id": ("client_id", "count"),
    "fd": ("fd", "count"),
    "age": ("age_seconds", "count"),
    "idle": ("idle_seconds", "count"),
    "db": ("db_index", "count"),
    "sub": ("sub_channels", "count"),
    "psub": ("psub_patterns", "count"),
    "ssub": ("ssub_channels", "count"),
    "multi": ("multi_commands", "int"),
    "watch": ("watch_keys", "count"),
    "qbuf": ("qbuf_bytes", "count"),
    "qbuf-free": ("qbuf_free_bytes", "count"),
    "argv-mem": ("argv_mem_bytes", "count"),
    "multi-mem": ("multi_mem_bytes", "count"),
    "tot-net-in": ("tot_net_in_bytes", "count"),
    "tot-net-out": ("tot_net_out_bytes", "count"),
    "rbs": ("read_buffer_size_bytes", "count"),
    "rbp": ("read_buffer_peak_bytes", "count"),
    "obl": ("output_buffer_length", "count"),
    "oll": ("output_list_length", "count"),
    "omem": ("output_memory_bytes", "count"),
    "tot-mem": ("tot_mem_bytes", "count"),
    "redir": ("tracking_redirect_client_id", "int"),
    "resp": ("resp_protocol", "count"),
    "flags": ("flags", "flags"),
    "events": ("events", "events"),
    "cmd": ("last_command_name", "command"),
}

_CLIENT_DROPPED_FIELDS = ("addr", "laddr", "name", "user", "lib-name", "lib-ver")

CLIENT_LIST_COST_NOTE = (
    "CLIENT LIST 는 서버에서 전체 클라이언트를 순회하는 O(N) 명령이며 서버측 LIMIT 이 없다. "
    "이 도구의 행/바이트 상한은 전송량과 출력 크기만 제한하고 서버 비용은 줄이지 못한다. "
    "실질 보호는 기본 미수집, 호출 전 connected_clients 예산 검사, 재호출 간격 제한이다."
)

TIME_BOUND_NOTE = (
    "개별 I/O 는 소켓 connect/read 타임아웃으로 실제 강제되고, Secrets Manager 호출은 "
    "botocore connect/read 타임아웃과 재시도 1회로 묶는다. ADMISSION_DEADLINE_SEC 은 "
    "'다음 명령을 발행할지' 판단하는 soft 입장 한도이며 진행 중인 I/O 를 중단하지 않으므로 "
    "1회 호출의 전체 벽시계 시간을 보장하지 않는다."
)

METRIC_LABEL_POLICY = "EVIDENCE_PAYLOAD_NOT_AMP_LABELS"

_LABEL_POLICY_NOTE = (
    "client_id/run_id/flags 는 증거 payload 전용이다. 고카디널리티 값이므로 "
    "Prometheus/AMP 메트릭 라벨로 승격하지 않는다(집계는 aggregates 필드 사용)."
)

ATOMICITY_NOTE = (
    "INFO 섹션별 호출과 ROLE/CLIENT LIST 는 서로 다른 시점의 왕복이므로 한 결과는 "
    "원자적 스냅샷이 아니다. 섹션별 sampled_at 으로 시간차를 남긴다."
)

# 이 모듈이 낼 수 있는 status 전체. tools/diagnostic_observation.py 가 아는 집합 안에만 둔다
# (직접 등록되어 adapter 를 거치지 않아도 전송 계층이 UNKNOWN 으로 접지 않게).
_TRANSPORT_STATUSES = frozenset({
    "OK", "PARTIAL", "TRUNCATED", "NO_DATA", "ERROR", "BLOCKED", "UNSUPPORTED",
    "PERMISSION_DENIED", "TIMEOUT", "INVALID_INPUT", "BUSY", "COOLDOWN",
    "OPT_IN_REQUIRED"})

# 테스트에서 주입 가능한 시계 (고정 상한 자체는 바뀌지 않는다)
_monotonic = time.monotonic


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


class _EvidenceError(Exception):
    """수집 중단 사유. status 는 전송 계층이 아는 값만 쓴다."""

    def __init__(self, status, reason_code, **detail):
        super().__init__(reason_code)
        self.status = status
        self.reason_code = reason_code
        self.detail = detail


# 동시성/재호출 게이트
_gate_lock = threading.Lock()
_gate_inflight = set()
_gate_last_finished = {}


def _reset_rate_gate():
    """테스트 지원 — 게이트 상태 초기화. 런타임 경로에서는 호출하지 않는다."""
    with _gate_lock:
        _gate_inflight.clear()
        _gate_last_finished.clear()


def _acquire_gate(scope, target, min_interval):
    key = (scope, target)
    with _gate_lock:
        if _gate_inflight:
            raise _EvidenceError("BUSY", "COLLECTION_ALREADY_IN_FLIGHT",
                                 max_concurrent_collections=1)
        last = _gate_last_finished.get(key)
        now = _monotonic()
        if last is not None and (now - last) < min_interval:
            raise _EvidenceError("COOLDOWN", "MIN_INTERVAL_NOT_ELAPSED",
                                 min_interval_seconds=min_interval,
                                 retry_after_seconds=round(min_interval - (now - last), 3))
        _gate_inflight.add(key)
    return key


def _release_gate(key):
    with _gate_lock:
        _gate_inflight.discard(key)
        _gate_last_finished[key] = _monotonic()


class _AdmissionDeadline:
    """명령 발행 전에만 검사하는 soft 한도. 진행 중 I/O 를 중단하지 않는다(TIME_BOUND_NOTE)."""

    def __init__(self, budget=ADMISSION_DEADLINE_SEC):
        self.budget = float(budget)
        self.start = _monotonic()

    def remaining(self):
        return self.budget - (_monotonic() - self.start)

    def expired(self):
        return self.remaining() <= 0


# 선택 의존성 / Secrets Manager
def _load_driver():
    """redis-py(valkey 호환) 드라이버. 미설치면 None — 0 이나 빈 결과로 위장하지 않는다."""
    try:
        import redis  # noqa: F401  (선택 의존성 — 모듈 import 시점에는 로드하지 않는다)
    except Exception:
        return None
    return redis


def _secrets_client():
    """botocore 기본 타임아웃(연결 60s/읽기 60s, 재시도 다회)은 너무 길다 — 명시적으로 묶는다."""
    import boto3
    from botocore.config import Config
    config = Config(connect_timeout=SECRETS_CONNECT_TIMEOUT_SEC,
                    read_timeout=SECRETS_READ_TIMEOUT_SEC,
                    retries={"max_attempts": 1, "mode": "standard"})
    return boto3.client("secretsmanager",
                        region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=config)


def _fetch_secret(secret_arn):
    client = _secrets_client()
    response = client.get_secret_value(SecretId=secret_arn)
    payload = response.get("SecretString")
    if not isinstance(payload, str):
        raise _EvidenceError("BLOCKED", "SECRET_NOT_STRING")
    try:
        data = json.loads(payload)
    except ValueError:
        raise _EvidenceError("BLOCKED", "SECRET_NOT_JSON")
    if not isinstance(data, dict):
        raise _EvidenceError("BLOCKED", "SECRET_NOT_OBJECT")
    return data


def _env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default, hard_max):
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default, "INVALID_ENV_VALUE_DEFAULT_APPLIED"
    if value < 1:
        return default, "INVALID_ENV_VALUE_DEFAULT_APPLIED"
    if value > hard_max:
        return hard_max, "ENV_VALUE_CLAMPED_TO_HARD_MAX"
    return value, None


# 대상 결속 / credential
def _bound_target():
    """결속 대상 스냅샷(deepcopy)과 '엔진 표기가 bind 시점에 있었는지'를 돌려준다.

    engine 이 비어 있으면 bind 단계에서는 엔진을 검증할 수 없다. 그 사실을 삼키지 않고
    engine_declared=False 로 남기고, 실제 엔진 확인은 db_config.yaml targets 항목의
    engine 과 대조하는 resolve_credential 결과(권위 있는 서버측 설정)로 수행한다.
    """
    target = current_target()
    if not isinstance(target, dict) or not target.get("db_identifier"):
        raise _EvidenceError("BLOCKED", "NO_BOUND_TARGET")
    snapshot = copy.deepcopy(target)
    engine = str(snapshot.get("engine") or "").strip().lower()
    if engine and engine not in ENGINE_CANDIDATES:
        raise _EvidenceError("BLOCKED", "BOUND_TARGET_NOT_REDIS_FAMILY",
                             bound_engine_label=engine if _TOKEN_RE.match(engine) else "invalid")
    return snapshot, bool(engine)


def _resolve_redis_credential(db_identifier, declared_engine):
    """engine 표기(redis/valkey/elasticache)만 바꿔 재시도한다. 다른 GuardError 는 즉시 전파."""
    order = [declared_engine] if declared_engine in ENGINE_CANDIDATES else []
    order += [name for name in ENGINE_CANDIDATES if name not in order]
    mismatches = []
    for name in order:
        try:
            cred = resolve_credential(name, "readonly", db_identifier)
        except GuardError as exc:
            if getattr(exc, "code", "") == "ENGINE_MISMATCH":
                mismatches.append(name)
                continue
            raise
        return cred, name
    raise _EvidenceError("BLOCKED", "ENGINE_MISMATCH", attempted_engine_labels=mismatches)


# TLS / 연결
def _tls_options(secret):
    requested = secret.get("ssl_cert_reqs", secret.get("tls_cert_reqs"))
    if isinstance(requested, str) and requested.strip().lower() in ("none", "optional", ""):
        # 검증 비활성화 요청은 수용하지 않는다(Secret 내용으로 중간자 방어를 끌 수 없다).
        raise _EvidenceError("BLOCKED", "TLS_VERIFICATION_DISABLED_REQUEST")
    enabled = secret.get("tls", secret.get("ssl", True))
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        if not _env_bool("AIOPS_REDIS_ALLOW_PLAINTEXT", False):
            raise _EvidenceError("BLOCKED", "TLS_REQUIRED")
        return {}, {"enabled": False, "certificate_verification": False,
                    "plaintext_allowed_by": "AIOPS_REDIS_ALLOW_PLAINTEXT"}
    kwargs = {"ssl": True, "ssl_cert_reqs": "required", "ssl_check_hostname": True}
    bundle = (os.environ.get("AIOPS_REDIS_CA_BUNDLE") or "").strip()
    if bundle:
        if not os.path.isfile(bundle):
            raise _EvidenceError("BLOCKED", "TLS_CA_BUNDLE_MISSING")
        kwargs["ssl_ca_certs"] = bundle
    return kwargs, {"enabled": True, "certificate_verification": True,
                    "hostname_check": True, "ca_bundle_configured": bool(bundle)}


def _applied_connection_kwargs(connection):
    """드라이버가 실제로 보관한 연결 인자. 확인할 수 없으면 None(= 확인 불가)."""
    for attr in ("connection_kwargs",):
        value = getattr(connection, attr, None)
        if isinstance(value, dict):
            return value
    pool = getattr(connection, "connection_pool", None)
    value = getattr(pool, "connection_kwargs", None)
    if isinstance(value, dict):
        return value
    return None


def _verify_timeouts(connection):
    """타임아웃이 실제로 적용됐는지 확인. True/False/None(확인 불가)."""
    applied = _applied_connection_kwargs(connection)
    if applied is None:
        return None
    return (applied.get("socket_timeout") == SOCKET_TIMEOUT_SEC
            and applied.get("socket_connect_timeout") == CONNECT_TIMEOUT_SEC)


def _connect(driver, secret, cred):
    host = secret.get("host") or secret.get("endpoint") or ""
    if not isinstance(host, str) or not _HOST_RE.match(host):
        raise _EvidenceError("INVALID_INPUT", "SECRET_HOST_INVALID")
    # 화이트리스트 대조 — 대상 엔드포인트 목록에 없는 host 로는 접속하지 않는다.
    verify_connected_host(cred, host)
    port = secret.get("port", 6379)
    if isinstance(port, str) and port.isdigit():
        port = int(port)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise _EvidenceError("INVALID_INPUT", "SECRET_PORT_INVALID")
    tls_kwargs, tls_info = _tls_options(secret)
    username = secret.get("username")
    password = secret.get("password")
    kwargs = {
        "host": host, "port": port,
        "socket_connect_timeout": CONNECT_TIMEOUT_SEC,
        "socket_timeout": SOCKET_TIMEOUT_SEC,
        "retry_on_timeout": False,
        "socket_keepalive": False,
        "decode_responses": True,
        "single_connection_client": True,
        "health_check_interval": 0,
    }
    if isinstance(username, str) and username:
        kwargs["username"] = username
    if isinstance(password, str) and password:
        kwargs["password"] = password
    kwargs.update(tls_kwargs)
    try:
        connection = driver.Redis(**kwargs)
    except TypeError:
        # 타임아웃/TLS 인자를 받지 못하는 드라이버로는 상한 없이 접속하지 않는다.
        raise _EvidenceError("BLOCKED", "TIMEOUT_CONFIGURATION_REJECTED_BY_DRIVER")
    verified = _verify_timeouts(connection)
    if verified is False:
        _close(connection)
        raise _EvidenceError("BLOCKED", "TIMEOUT_CONFIGURATION_NOT_APPLIED")
    endpoint_info = {"host_verified_against_target_endpoints": True, "port": port,
                     "timeout_configuration_verified": verified,
                     "connect_timeout_seconds": CONNECT_TIMEOUT_SEC,
                     "socket_timeout_seconds": SOCKET_TIMEOUT_SEC}
    return connection, tls_info, endpoint_info


def _close(connection):
    for name in ("close", "disconnect", "quit"):
        closer = getattr(connection, name, None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass
            return


# 명령 실행 (allowlist)
def _execute(connection, *argv):
    key = tuple(str(part).upper() for part in argv)
    if key not in _ALLOWED_COMMANDS:
        raise _EvidenceError("BLOCKED", "COMMAND_NOT_ALLOWLISTED",
                             attempted_command=" ".join(key[:2])[:32])
    return connection.execute_command(*argv)


_PERMISSION_TOKENS = ("NOPERM", "NOAUTH", "WRONGPASS", "DENIED")
_UNSUPPORTED_TOKENS = ("UNKNOWN COMMAND", "NOT ALLOWED", "DISABLED", "UNSUPPORTED",
                       "RESTRICTED", "NOSCRIPT")


def _server_reason_token(text):
    """서버/드라이버 메시지에서 엔진 오류 접두 토큰만 남긴다(원문·호스트·자격증명 비노출)."""
    head = re.match(r"^[A-Z][A-Z0-9_]{1,23}", (text or "").strip())
    return head.group(0) if head else None


def _classify(exc):
    name = type(exc).__name__.lower()
    text = str(exc or "")
    upper = text.upper()
    token = _server_reason_token(text)
    if "timeout" in name or "TIMEOUT" in upper:
        return "TIMEOUT", "COMMAND_TIMEOUT", token
    if "noperm" in name or "authentication" in name or "authorization" in name or \
            any(item in upper for item in _PERMISSION_TOKENS):
        return "PERMISSION_DENIED", "SERVER_REFUSED_PRIVILEGE", token
    if any(item in upper for item in _UNSUPPORTED_TOKENS):
        return "UNSUPPORTED", "COMMAND_NOT_SUPPORTED_BY_DEPLOYMENT", token
    if "connection" in name:
        return "ERROR", "CONNECTION_FAILED", token
    return "ERROR", "COMMAND_FAILED", token


# INFO 파싱
def _info_lines(payload):
    if isinstance(payload, dict):
        items = list(payload.items())
        return [(str(k), v) for k, v in items[:MAX_INFO_LINES]], len(items) > MAX_INFO_LINES
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if not isinstance(payload, str):
        raise _EvidenceError("ERROR", "INFO_REPLY_TYPE_UNEXPECTED")
    out = []
    truncated = False
    for index, line in enumerate(payload.splitlines()):
        if index >= MAX_INFO_LINES:
            truncated = True
            break
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _sep, value = line.partition(":")
        out.append((key.strip(), value))
    return out, truncated


def _unknown(field, reason_code, unknowns):
    unknowns.append({"field": field, "reason_code": reason_code})
    return None


def _coerce(kind, value, field, unknowns):
    """문자열 → 타입 값. 해석 못 하면 0 으로 바꾸지 않고 None + unknown 으로 남긴다.

    bool 은 엔진 응답에 없는 타입이므로 정수로 통과시키지 않는다. 정수 필드에 '1.5' 가
    오면 잘라서 정상 처리하지 않는다(절삭은 사실 왜곡). count 는 음수를 값으로 받지 않고,
    -1 같은 엔진 sentinel 이 정당한 필드만 int 로 선언한다.
    """
    text = value
    if isinstance(text, bool):
        return _unknown(field, "VALUE_TYPE_UNEXPECTED", unknowns)
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", "replace")
    elif isinstance(text, int):
        text = str(text)
    elif isinstance(text, float):
        text = repr(text)
    if not isinstance(text, str):
        return _unknown(field, "VALUE_TYPE_UNEXPECTED", unknowns)
    text = text.strip()
    if len(text) > MAX_FIELD_CHARS:
        text = text[:MAX_FIELD_CHARS]
        unknowns.append({"field": field, "reason_code": "VALUE_TRUNCATED"})
    if text == "":
        return _unknown(field, "VALUE_EMPTY", unknowns)
    if kind == "token":
        return text if _TOKEN_RE.match(text) else _unknown(field, "VALUE_NOT_TOKEN", unknowns)
    if kind == "flags":
        return text if _FLAGS_RE.match(text) else _unknown(field, "VALUE_NOT_FLAGS", unknowns)
    if kind == "events":
        return text if _EVENTS_RE.match(text) else _unknown(field, "VALUE_NOT_EVENTS", unknowns)
    if kind == "command":
        lowered = text.lower()
        return lowered if _CMD_NAME_RE.match(lowered) else "other"
    if kind in ("int", "count"):
        if not re.match(r"^[+-]?\d+$", text):
            return _unknown(field, "VALUE_NOT_INTEGER", unknowns)
        number = int(text, 10)
        if number.bit_length() > MAX_INT_BITS:
            return _unknown(field, "VALUE_OUT_OF_RANGE", unknowns)
        if kind == "count" and number < 0:
            return _unknown(field, "VALUE_NEGATIVE_NOT_PLAUSIBLE", unknowns)
        return number
    if kind == "float":
        try:
            number = float(text)
        except ValueError:
            return _unknown(field, "VALUE_NOT_NUMERIC", unknowns)
        if number != number or number in (float("inf"), float("-inf")):
            return _unknown(field, "VALUE_OUT_OF_RANGE", unknowns)
        return number
    return _unknown(field, "UNKNOWN_FIELD_KIND", unknowns)


def _parse_replica(key, value, unknowns):
    """slaveN:ip=..,port=..,state=online,offset=..,lag=.. → IP/port 는 버리고 관계 수치만."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str):
        return None
    index_match = _SLAVE_KEY_RE.match(key or "")
    parts = {}
    for item in value.split(",")[:16]:
        name, _sep, raw = item.partition("=")
        parts[name.strip().lower()] = raw
    return {"replica_index": int(index_match.group(1)) if index_match else None,
            "state": _coerce("token", parts["state"], "replica_state", unknowns)
            if "state" in parts else None,
            "offset": _coerce("count", parts["offset"], "replica_offset", unknowns)
            if "offset" in parts else None,
            "lag_seconds": _coerce("int", parts["lag"], "replica_lag_seconds", unknowns)
            if "lag" in parts else None,
            "address_disclosed": False}


def _required_missing(section, fields):
    missing = []
    for group in _REQUIRED_FIELDS.get(section, ()):
        aliases = [_INFO_FIELDS[section][name][0] for name in group
                   if name in _INFO_FIELDS[section]]
        if not any(fields.get(alias) is not None for alias in aliases):
            missing.append("|".join(aliases))
    return missing


def _parse_info_section(section, payload, unknowns):
    spec = _INFO_FIELDS[section]
    pairs, truncated = _info_lines(payload)
    fields = {}
    replicas = []
    seen = 0
    ignored = 0
    duplicates = 0
    replica_lines = 0
    replica_sample_truncated = False
    for key, value in pairs:
        seen += 1
        if section == "replication" and _SLAVE_KEY_RE.match(key or ""):
            replica_lines += 1
            if len(replicas) < MAX_REPLICAS:
                entry = _parse_replica(key, value, unknowns)
                if entry is not None:
                    replicas.append(entry)
            else:
                replica_sample_truncated = True
            continue
        if not _INFO_KEY_RE.match(key or ""):
            ignored += 1
            continue
        target = spec.get(key)
        if target is None:
            ignored += 1
            continue
        name, kind = target
        if name in fields:
            duplicates += 1
            continue
        fields[name] = _coerce(kind, value, name, unknowns)
    optional_absent = []
    required_aliases = {alias for group in _REQUIRED_FIELDS.get(section, ())
                        for name in group if name in spec
                        for alias in (spec[name][0],)}
    for _key, (name, _kind) in spec.items():
        if name not in fields:
            fields[name] = None
            if name in required_aliases:
                unknowns.append({"field": name, "reason_code": "REQUIRED_FIELD_ABSENT"})
            else:
                optional_absent.append(name)
    missing = _required_missing(section, fields)
    meta = {"fields_seen": seen,
            "fields_kept": len([v for v in fields.values() if v is not None]),
            "fields_ignored_not_allowlisted": ignored,
            "duplicate_fields": duplicates,
            "required_fields_missing": missing,
            "optional_fields_absent": len(optional_absent),
            "optional_fields_absent_sample": sorted(optional_absent)[:12],
            "reply_truncated": truncated,
            "replica_lines_seen": replica_lines,
            "replica_rows_kept": len(replicas),
            "replica_sample_truncated": replica_sample_truncated}
    return fields, replicas, meta


def _section_status(meta):
    """'값 0' 과 '못 모았음', '버전에 따른 optional 부재' 를 구분해 상태를 정한다."""
    if meta["fields_seen"] == 0:
        return "NO_DATA", "EMPTY_REPLY"
    if meta["required_fields_missing"]:
        return "PARTIAL", "REQUIRED_FIELD_MISSING_OR_MALFORMED"
    if meta["duplicate_fields"]:
        return "PARTIAL", "DUPLICATE_FIELDS_IN_REPLY"
    if meta["reply_truncated"] or meta["replica_sample_truncated"]:
        return "TRUNCATED", "SECTION_REPLY_TRUNCATED"
    return "OK", None


def _parse_role(payload, unknowns):
    """ROLE 응답에서 역할/오프셋/복제본 수만. 복제본 IP/port 는 보존하지 않는다.

    'master' 만 오고 peers 배열이 없으면 복제본 수를 0 으로 단정하지 않는다(미수신).
    """
    if not isinstance(payload, (list, tuple)) or not payload:
        return None
    role = _coerce("token", payload[0], "role_command_role", unknowns)
    out = {"role": role, "replica_count": None, "replica_count_received": False,
           "master_offset": None, "replica_offsets": [],
           "replica_offsets_truncated": False, "address_disclosed": False}
    if role == "master":
        if len(payload) > 1:
            out["master_offset"] = _coerce("count", payload[1], "role_master_offset", unknowns)
        if len(payload) > 2 and isinstance(payload[2], (list, tuple)):
            peers = list(payload[2])
            out["replica_count"] = len(peers)
            out["replica_count_received"] = True
            out["replica_offsets_truncated"] = len(peers) > MAX_REPLICAS
            for peer in peers[:MAX_REPLICAS]:
                if isinstance(peer, (list, tuple)) and len(peer) >= 3:
                    out["replica_offsets"].append(
                        _coerce("count", peer[2], "role_replica_offset", unknowns))
        else:
            unknowns.append({"field": "role_command_replicas",
                             "reason_code": "REPLICA_ARRAY_NOT_RECEIVED"})
    elif role in ("slave", "replica"):
        if len(payload) > 3:
            out["link_state"] = _coerce("token", payload[3], "role_link_state", unknowns)
        if len(payload) > 4:
            out["master_offset"] = _coerce("count", payload[4], "role_replica_offset", unknowns)
    return out


# CLIENT LIST 파싱
def _parse_client_line(line, unknowns, keep=True):
    values = {}
    bad = False
    for item in line.split(" ")[:64]:
        name, sep, raw = item.partition("=")
        if not sep:
            continue
        values[name.strip().lower()] = raw
    row = {}
    for source, (name, kind) in _CLIENT_FIELDS.items():
        if source not in values:
            row[name] = None
            continue
        local = []
        row[name] = _coerce(kind, values[source], name, local)
        if local:
            bad = True
            if keep:
                unknowns.extend(local[:4])
    row["address_disclosed"] = False
    row["client_name_disclosed"] = False
    row["acl_user_disclosed"] = False
    return row, bad


def _accumulate_client(aggregate, row):
    if row is None:
        return
    omem = row.get("output_memory_bytes")
    if isinstance(omem, int):
        aggregate["output_memory_bytes_sum"] += omem
        aggregate["output_memory_bytes_max"] = max(aggregate["output_memory_bytes_max"], omem)
    tot = row.get("tot_mem_bytes")
    if isinstance(tot, int):
        aggregate["tot_mem_bytes_sum"] += tot
    qbuf = row.get("qbuf_bytes")
    if isinstance(qbuf, int):
        aggregate["qbuf_bytes_max"] = max(aggregate["qbuf_bytes_max"], qbuf)
    age = row.get("age_seconds")
    if isinstance(age, int):
        current = aggregate["oldest_age_seconds"]
        aggregate["oldest_age_seconds"] = age if current is None else max(current, age)
    idle = row.get("idle_seconds")
    if isinstance(idle, int):
        current = aggregate["max_idle_seconds"]
        aggregate["max_idle_seconds"] = idle if current is None else max(current, idle)
    flags = row.get("flags") or ""
    if "b" in flags:
        aggregate["blocked_flag_clients"] += 1
    if "t" in flags or "T" in flags:
        aggregate["tracking_flag_clients"] += 1
    if "S" in flags:
        aggregate["replica_flag_clients"] += 1


def _parse_client_list(payload, unknowns):
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, (list, tuple)):
        payload = "\n".join(str(item) for item in payload[:MAX_CLIENT_SCAN_LINES])
    if not isinstance(payload, str):
        raise _EvidenceError("ERROR", "CLIENT_LIST_REPLY_TYPE_UNEXPECTED")
    byte_capped = False
    encoded = payload.encode("utf-8", "replace")
    if len(encoded) > MAX_CLIENT_REPLY_BYTES:
        payload = encoded[:MAX_CLIENT_REPLY_BYTES].decode("utf-8", "ignore")
        byte_capped = True
    rows = []
    rows_seen = 0
    line_capped = False
    aggregate = {"output_memory_bytes_sum": 0, "output_memory_bytes_max": 0,
                 "tot_mem_bytes_sum": 0, "qbuf_bytes_max": 0,
                 "oldest_age_seconds": None, "max_idle_seconds": None,
                 "blocked_flag_clients": 0, "tracking_flag_clients": 0,
                 "replica_flag_clients": 0, "rows_with_unparsable_fields": 0}
    for line in payload.splitlines():
        if rows_seen >= MAX_CLIENT_SCAN_LINES:
            line_capped = True
            break
        line = line.strip()
        if not line or "=" not in line:
            continue
        rows_seen += 1
        keep = len(rows) < MAX_CLIENT_ROWS
        row, row_bad = _parse_client_line(line, unknowns, keep=keep)
        if row_bad:
            aggregate["rows_with_unparsable_fields"] += 1
        _accumulate_client(aggregate, row)
        if keep:
            rows.append(row)
    truncated = line_capped or byte_capped or rows_seen > len(rows)
    aggregate["rows_scanned"] = rows_seen
    aggregate["scope"] = "SCANNED_REPLY_LINES_ONLY"
    return rows, aggregate, {"truncated": truncated, "byte_cap_applied": byte_capped,
                             "line_cap_applied": line_capped,
                             "rows_scanned_before_row_cap": rows_seen,
                             "rows_returned": len(rows)}


# 결과 직렬화 경계 (직접 등록되어 adapter 를 거치지 않는 경우에도 동일 계약)
_FORBIDDEN_KEY_RE = re.compile(
    r"(?:password|passwd|secret|credential|authorization|connection_string|dsn|private_key)",
    re.I)


def _json_safe(value, info, depth=0):
    """JSON strict(allow_nan=False) 로 직렬화 가능한 형태로만 남긴다.

    NaN/Inf 는 0 으로 바꾸지 않고 None + 카운트로 남기고, 직렬화 불가 객체는 문자열로
    만들어 내보내지 않는다(예외 원문·커넥션 객체 유출 차단).
    """
    if depth > 12:
        info["depth_truncated"] += 1
        return None
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        if value.bit_length() > MAX_INT_BITS:
            info["nonserializable_dropped"] += 1
            return None
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            info["nonfinite_sanitized"] += 1
            return None
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                info["nonserializable_dropped"] += 1
                continue
            if _FORBIDDEN_KEY_RE.search(key):
                info["forbidden_keys_dropped"] += 1
                continue
            out[key] = _json_safe(item, info, depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=repr) if isinstance(value, (set, frozenset)) else list(value)
        return [_json_safe(item, info, depth + 1) for item in items]
    info["nonserializable_dropped"] += 1
    return None


def _encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _compact_sections(result):
    sections = result.get("sections")
    if not isinstance(sections, dict):
        return False
    changed = False
    for name, entry in list(sections.items()):
        if isinstance(entry, dict) and len(entry) > 4:
            sections[name] = {key: entry.get(key) for key in
                              ("status", "reason_code", "sampled_at")}
            changed = True
    return changed


def _shrink_list(result, key, size):
    items = result.get(key)
    if isinstance(items, list) and len(items) > size:
        result[key] = items[:size]
        return True
    return False


def _finalize(result):
    """직렬화 가능성과 전체 바이트 상한을 결과 자체에서 보장한다(중첩 detail 포함)."""
    info = {"nonfinite_sanitized": 0, "nonserializable_dropped": 0,
            "forbidden_keys_dropped": 0, "depth_truncated": 0}
    result = _json_safe(result, info)
    shed = []
    size = _encoded_size(result)
    steps = (
        ("unknown_fields", lambda r: _shrink_list(r, "unknown_fields", 20)),
        ("replicas", lambda r: _shrink_list(r, "replicas", 8)),
        ("info_field_origin", lambda r: r.pop("info_field_origin", None) is not None),
        ("sections_detail", _compact_sections),
        ("rows", lambda r: _shrink_list(r, "rows", 10)),
        ("metrics", lambda r: r.pop("metrics", None) is not None),
        ("unknown_fields_all", lambda r: _shrink_list(r, "unknown_fields", 0)),
        ("rows_all", lambda r: _shrink_list(r, "rows", 1)),
        ("detail", lambda r: r.pop("detail", None) is not None),
    )
    for name, action in steps:
        if size <= MAX_RESULT_BYTES:
            break
        if action(result):
            shed.append(name)
            size = _encoded_size(result)
    truncated = bool(shed) or size > MAX_RESULT_BYTES
    result["output"] = {"payload_bytes": size, "max_bytes": MAX_RESULT_BYTES,
                        "truncated": truncated, "shed_fields": shed,
                        "json_strict_allow_nan": False,
                        "nonfinite_sanitized": info["nonfinite_sanitized"],
                        "nonserializable_dropped": info["nonserializable_dropped"],
                        "forbidden_keys_dropped": info["forbidden_keys_dropped"],
                        "depth_truncated": info["depth_truncated"]}
    if truncated and result.get("status") == "OK":
        result["status"] = "TRUNCATED"
        result["reason_code"] = "OUTPUT_BYTE_CAP_APPLIED"
    if info["nonfinite_sanitized"] or info["nonserializable_dropped"]:
        if result.get("status") == "OK":
            result["status"] = "PARTIAL"
            result["reason_code"] = "OUTPUT_VALUES_NOT_SERIALIZABLE"
    return result


# 공통 결과 조립
def _limits(extra=None):
    out = {"connect_timeout_seconds": CONNECT_TIMEOUT_SEC,
           "socket_timeout_seconds": SOCKET_TIMEOUT_SEC,
           "admission_deadline_seconds": ADMISSION_DEADLINE_SEC,
           "admission_deadline_is_soft": True,
           "wall_clock_bound_guaranteed": False,
           "time_bound_note": TIME_BOUND_NOTE,
           # 키 이름에 'secret' 을 쓰지 않는다 — 전송 계층이 비밀 후보 키로 보고 지운다.
           "sm_api_connect_timeout_seconds": SECRETS_CONNECT_TIMEOUT_SEC,
           "sm_api_read_timeout_seconds": SECRETS_READ_TIMEOUT_SEC,
           "sm_api_max_attempts": 1,
           "max_concurrent_collections": 1,
           "max_info_lines": MAX_INFO_LINES,
           "max_field_chars": MAX_FIELD_CHARS,
           "max_result_bytes": MAX_RESULT_BYTES,
           "caller_supplied_connection_fields": False,
           "caller_supplied_commands": False,
           "allowlisted_commands": sorted(" ".join(cmd) for cmd in _ALLOWED_COMMANDS)}
    if extra:
        out.update(extra)
    return out


def _failure(status, reason_code, source, started, detail=None):
    return _finalize({
        "status": status, "reason_code": reason_code,
        "implemented": status != "UNSUPPORTED",
        "rows": [], "observed_at": None,
        "tool": source,
        "observation": {"started_at": started, "ended_at": _utc_now_iso(),
                        "atomic_snapshot": False, "atomicity_note": ATOMICITY_NOTE,
                        "sampled_at_by_section": {},
                        "collector_revision": COLLECTOR_REVISION},
        "limits": _limits(),
        "metric_label_policy": METRIC_LABEL_POLICY,
        "count_semantics": "NOT_A_COUNT_METRIC",
        "sections": {}, "source_status": {}, "metrics": {}, "unknown_fields": [],
        "commands_executed": [],
        "detail": detail or {}})


def _guard_failure(exc, source, started):
    detail = {key: value for key, value in (getattr(exc, "detail", None) or {}).items()
              if key in ("db_identifier",)}
    return _failure("BLOCKED", getattr(exc, "code", "GUARD_REJECTED"), source, started, detail)


def _prepare(scope, source, min_interval):
    """게이트 → 대상 → 드라이버 → credential → Secret → 연결. 실패는 (None, 결과)."""
    started = _utc_now_iso()
    try:
        target, engine_declared = _bound_target()
    except _EvidenceError as exc:
        return None, _failure(exc.status, exc.reason_code, source, started, exc.detail)
    try:
        gate_key = _acquire_gate(scope, target["db_identifier"], min_interval)
    except _EvidenceError as exc:
        return None, _failure(exc.status, exc.reason_code, source, started, exc.detail)
    try:
        driver = _load_driver()
        if driver is None:
            raise _EvidenceError("UNSUPPORTED", "OPTIONAL_DEPENDENCY_UNAVAILABLE",
                                 required_dependency="redis>=5.0.0")
        cred, engine_label = _resolve_redis_credential(
            target["db_identifier"], str(target.get("engine") or "").strip().lower())
        secret = _fetch_secret(cred["secret_arn"])
        connection, tls_info, endpoint_info = _connect(driver, secret, cred)
    except _EvidenceError as exc:
        _release_gate(gate_key)
        return None, _failure(exc.status, exc.reason_code, source, started, exc.detail)
    except GuardError as exc:
        _release_gate(gate_key)
        return None, _guard_failure(exc, source, started)
    except Exception as exc:
        _release_gate(gate_key)
        status, reason, prefix = _classify(exc)
        return None, _failure(status, reason, source, started,
                              {"server_reason_prefix": prefix} if prefix else None)
    context = {"started": started, "gate_key": gate_key, "connection": connection,
               "target": target, "engine_declared_at_bind": engine_declared,
               "engine_label": engine_label, "tls": tls_info,
               "endpoint": endpoint_info, "deadline": _AdmissionDeadline()}
    return context, None


def _target_identity_unchanged(target):
    """수집 전/후 대상 동일성 — 식별자와 엔진 표기를 모두 비교한다(엔진 drift 검출)."""
    current = current_target()
    if not isinstance(current, dict):
        return False
    if current.get("db_identifier") != target.get("db_identifier"):
        return False
    return str(current.get("engine") or "").strip().lower() == \
        str(target.get("engine") or "").strip().lower()


def _target_info(context):
    return {"db_identifier": context["target"]["db_identifier"],
            "engine_label_resolved_from_config": context["engine_label"],
            "engine_declared_at_bind": context["engine_declared_at_bind"],
            "endpoint": context["endpoint"],
            "tls": context["tls"]}


def _empty_section_metrics(section):
    return {alias: None for alias, _kind in _INFO_FIELDS[section].values()}


def _rollup_status(sections, required, optional=()):
    """자식 섹션이 하나라도 degrade 하면 전체를 OK 로 보고하지 않는다."""
    required_statuses = [sections.get(name, {}).get("status") for name in required]
    required_statuses = [item for item in required_statuses if item]
    optional_bad = [sections.get(name, {}).get("status") for name in optional
                    if sections.get(name, {}).get("status") not in (None, "OK")]
    if not required_statuses:
        return "NO_DATA", "NO_SECTION_COLLECTED"
    ok = [item for item in required_statuses if item in ("OK", "TRUNCATED")]
    bad = [item for item in required_statuses if item not in ("OK", "TRUNCATED")]
    if not bad:
        if "TRUNCATED" in required_statuses:
            return "TRUNCATED", "SECTION_REPLY_TRUNCATED"
        if optional_bad:
            return "PARTIAL", "OPTIONAL_SECTION_DEGRADED"
        return "OK", None
    if not ok:
        unique = set(bad)
        if unique == {"PERMISSION_DENIED"}:
            return "PERMISSION_DENIED", "ALL_SECTIONS_REFUSED_PRIVILEGE"
        if unique == {"UNSUPPORTED"}:
            return "UNSUPPORTED", "ALL_SECTIONS_UNSUPPORTED"
        if unique == {"TIMEOUT"}:
            return "TIMEOUT", "ALL_SECTIONS_TIMED_OUT"
        if unique == {"BLOCKED"}:
            return "BLOCKED", "ALL_SECTIONS_BLOCKED"
        if unique == {"NO_DATA"}:
            return "NO_DATA", "ALL_SECTION_REPLIES_EMPTY"
        return "ERROR", "ALL_SECTIONS_FAILED"
    return "PARTIAL", "SOME_SECTIONS_FAILED"


# GAP-FIX 20261025 (2회차 교정): persistence 필드를 조치로 번역할 때 과장을 막는
#   판정 helper. 1회 INFO 스냅샷에서 할 수 있는 말과 할 수 없는 말을 코드로 고정한다.
#   - current_cow_size 는 한 시점 값이므로 "증가 중"을 판정할 수 없다. 증가 판정은
#     2회 이상 샘플이 필요하며 여기서는 growth_undetermined 로만 표기한다.
#   - fork/save 진행과 지연의 동시 관측은 상관이지 인과가 아니다. 앱/쿼리 측 원인을
#     배제하지 않는다(exclusive 분기 금지).
#   - rdb_last_bgsave_status 는 3상태로 분리한다: 필드 결측(unknown) / ok /
#     비-ok. 비-ok 는 "이전 주기" 결과이며, 지금 bgsave 가 진행 중이면 현재 실패가
#     아니다. "ok 가 아니면 실패" 식의 단순 부등 비교는 이 셋을 혼동시키므로 쓰지 않는다.
# GAP-FIX 20261025 (후속): fork 귀속·COW 는 "한 스냅샷에서 같이 관측된 상태"까지만
#   말한다. 어느 작업이 fork 를 유발했는지의 귀속은 두 플래그가 동시에 1 이면 만들 수
#   없고, total_forks 가 늘었다는 말도 2회 이상 표본 없이는 할 수 없다. 그 경계를
#   문장이 아니라 코드로 고정한다.
FORK_OBSERVED_UNDETERMINED = "undetermined"
FORK_OBSERVED_NONE = "no_fork_flag_observed"
FORK_OBSERVED_RDB = "rdb_bgsave_only"          # 다른 플래그가 0 으로 확인된 경우만
FORK_OBSERVED_AOF = "aof_rewrite_only"         # 다른 플래그가 0 으로 확인된 경우만
FORK_OBSERVED_PARTIAL = "flag_on_other_flag_unknown"
FORK_OBSERVED_BOTH = "both_flags_on_not_attributable"

# current_fork_perc 는 fork 진행률(퍼센트)이다. 기존 필드 계약은 count=음수 불가,
# float=유한까지만 막으므로 소비 경계에서 퍼센트 상한을 한 번 더 확인한다.
FORK_PERC_OBSERVED_MAX = 100.0

PERSISTENCE_VERDICT_INSUFFICIENT = "insufficient_evidence"
PERSISTENCE_VERDICT_IDLE = "no_persistence_activity_observed"
PERSISTENCE_VERDICT_FORK = "candidate_fork_or_save_in_progress"
PERSISTENCE_VERDICT_LOADING = "candidate_dataset_loading_in_progress"

_PERSISTENCE_REQUIRED = ("loading", "rdb_bgsave_in_progress")
_PERSISTENCE_FLAGS = ("loading", "async_loading", "rdb_bgsave_in_progress",
                      "aof_rewrite_in_progress", "aof_rewrite_scheduled")


def _flag_state(fields, name):
    """0/1 플래그를 (True/False/None) 로 읽는다. 결측·비정수·0/1 밖 값은 None(미확인).

    INFO 플래그는 규격상 0 또는 1 뿐이다. 2 같은 범위 밖 정수나 NaN/Inf 는
    파서 상류가 깨졌다는 신호이므로 True 로 승격하지 않고 미확인으로 닫는다
    (int(NaN) 은 예외를 던지므로 변환 전에 값으로 걸러낸다).
    """
    if name not in fields:
        return None
    value = fields.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != 0 and value != 1:
        return None
    return value == 1


def _last_status_state(fields, name, in_progress):
    """last_*_status 를 3상태로 분리한다 — 결측/ok/이전주기 비-ok."""
    if name not in fields:
        return {"field": name, "state": "unknown",
                "note": "필드가 없다 — 정상(ok)으로도, 실패로도 해석하지 않는다."}
    value = fields.get(name)
    if not isinstance(value, str) or not value:
        return {"field": name, "state": "unknown",
                "note": "값이 문자열 토큰이 아니다 — 판정하지 않는다."}
    if value.lower() == "ok":
        return {"field": name, "state": "ok",
                "note": "마지막으로 끝난 주기가 성공이다(현재 진행 중 작업의 결과는 아니다)."}
    note = "마지막으로 끝난 주기가 성공이 아니다."
    if in_progress is True:
        note += " 지금 작업이 진행 중이므로 현재 주기의 실패가 아니라 이전 주기 결과다."
    elif in_progress is None:
        note += " 진행 플래그가 미확인이라 시점을 특정할 수 없다."
    return {"field": name, "state": "prior_cycle_not_ok", "note": note}


def _fork_observed(rdb_running, aof_running) -> dict:
    """같은 스냅샷에서 어느 진행 플래그가 켜져 있었는지만 적는다(귀속 단정 금지).

    두 플래그가 동시에 1 이면 fork 를 어느 쪽이 냈는지 이 응답으로 가를 수 없다.
    total_forks 는 누적값이라 "늘었다"는 2회 이상 표본이 있어야 하므로 여기서
    쓰지 않는다.
    """
    flags_on = [name for name, value in (("rdb_bgsave_in_progress", rdb_running),
                                         ("aof_rewrite_in_progress", aof_running))
                if value is True]
    if rdb_running is None and aof_running is None:
        return {"state": FORK_OBSERVED_UNDETERMINED, "flags_on": flags_on,
                "note": "두 진행 플래그 모두 미확인이다 — 귀속하지 않는다."}
    if len(flags_on) == 2:
        return {"state": FORK_OBSERVED_BOTH, "flags_on": flags_on,
                "note": ("RDB 저장과 AOF 재작성이 동시에 진행 중으로 관측됐다 — 어느 쪽의 "
                         "fork 인지 이 스냅샷으로 귀속할 수 없다.")}
    if flags_on:
        if None in (rdb_running, aof_running):
            # 한쪽만 켜져 보여도 다른 플래그를 못 봤으면 "단독"이 아니다. 상태값 자체를
            # unknown-other 로 둬서 기계 판정이 *_only 로 읽지 못하게 한다.
            return {"state": FORK_OBSERVED_PARTIAL, "flags_on": flags_on,
                    "note": ("한 플래그만 켜진 것으로 관측됐고 다른 플래그는 미확인이다 — "
                             "단독 진행으로 읽지 않는다.")}
        state = (FORK_OBSERVED_RDB if flags_on[0] == "rdb_bgsave_in_progress"
                 else FORK_OBSERVED_AOF)
        return {"state": state, "flags_on": flags_on,
                "note": "이 플래그만 켜진 상태로 관측됐다 — 동시 관측이고 원인 확정이 아니다."}
    if None in (rdb_running, aof_running):
        return {"state": FORK_OBSERVED_UNDETERMINED, "flags_on": flags_on,
                "note": "한쪽 플래그가 미확인이라 '진행 중 작업 없음'으로 읽지 않는다."}
    return {"state": FORK_OBSERVED_NONE, "flags_on": flags_on,
            "note": "스냅샷 시점에 RDB/AOF 진행 플래그가 모두 0 이었다."}


def _cow_number(name, value):
    """소비 경계에서 기존 필드 계약(count=음수 불가, float=유한)을 다시 확인한다.

    통과하지 못한 값은 키를 만들지 않고 사유만 남긴다 — 0 으로 메우면 '여유 있음'으로
    읽히고, 조용히 버리면 '측정 없음'으로 읽힌다.
    """
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, "value_not_numeric"
    if isinstance(value, float) and (value != value
                                     or value in (float("inf"), float("-inf"))):
        return None, "value_out_of_range"
    if value < 0:
        return None, "value_negative_not_plausible"
    if name == "current_fork_perc" and value > FORK_PERC_OBSERVED_MAX:
        return None, "value_above_percent_max"
    return value, None


def _cow_observed(fields) -> dict:
    """COW 관련 필드를 같은 스냅샷 묶음으로만 돌려준다(증가 판정은 하지 않는다).

    비교는 peak 와 현재값의 관계(이번 주기 안)까지만이다.
    """
    out = {}
    dropped = {}
    for name in ("current_cow_size", "current_cow_peak", "current_cow_size_age",
                 "current_fork_perc"):
        value, reason = _cow_number(name, fields.get(name))
        if reason is not None:
            dropped[name] = reason
        elif value is not None:
            out[name] = value
    if not out:
        return {"dropped_fields": dropped} if dropped else {}
    out["interpretation_scope"] = ("같은 스냅샷에서 함께 관측된 값이다. 증가 추세는 이 "
                                  "응답으로 판정하지 않는다(cow_growth=growth_undetermined).")
    if dropped:
        out["dropped_fields"] = dropped
    size, peak = out.get("current_cow_size"), out.get("current_cow_peak")
    if size is not None and peak is not None:
        out["peak_relation"] = ("current_peak_at_or_above_current"
                                if peak >= size else "reported_peak_below_current")
    return out


def assess_persistence(fields) -> dict:
    """INFO persistence 필드에서 fail-closed 판정을 만든다. 임계값·인과 확정 없음."""
    fields = fields if isinstance(fields, dict) else {}
    assessment = {"verdict": PERSISTENCE_VERDICT_INSUFFICIENT, "candidates": [],
                  "reasons": [], "flags": {}, "last_status": [],
                  "cow_growth": "growth_undetermined",
                  "fork_observed": {"state": FORK_OBSERVED_UNDETERMINED,
                                    "flags_on": [],
                                    "note": ("진행 플래그를 검증하지 못했다 — 어느 작업의 "
                                             "fork 인지 귀속하지 않는다.")},
                  "cow_observed": {},
                  "evidence_scope": "single_snapshot",
                  "excludes_application_causes": False}
    missing = [name for name in _PERSISTENCE_REQUIRED if name not in fields]
    if missing:
        assessment["reasons"].append(
            "필수 진행 플래그가 없다(%s) — 활동 없음으로 해석하지 않고 보류한다."
            % ", ".join(missing))
        return assessment
    for name in _PERSISTENCE_FLAGS:
        assessment["flags"][name] = _flag_state(fields, name)
    unknown_flags = [name for name in _PERSISTENCE_REQUIRED
                     if assessment["flags"].get(name) is None]
    if unknown_flags:
        assessment["reasons"].append(
            "진행 플래그 값이 0/1 로 검증되지 않았다(%s) — 보류한다."
            % ", ".join(unknown_flags))
        return assessment
    rdb_running = assessment["flags"].get("rdb_bgsave_in_progress")
    aof_running = assessment["flags"].get("aof_rewrite_in_progress")
    loading = assessment["flags"].get("loading")
    async_loading = assessment["flags"].get("async_loading")
    in_progress = bool(rdb_running) or bool(aof_running)
    assessment["last_status"].append(
        _last_status_state(fields, "rdb_last_bgsave_status", rdb_running))
    assessment["last_status"].append(
        _last_status_state(fields, "aof_last_bgrewrite_status", aof_running))
    assessment["last_status"].append(
        _last_status_state(fields, "aof_last_write_status", None))
    assessment["fork_observed"] = _fork_observed(rdb_running, aof_running)
    assessment["cow_observed"] = _cow_observed(fields)
    if "current_cow_size" in fields:
        assessment["reasons"].append(
            "current_cow_size 는 단일 스냅샷 값이라 증가 여부를 판정할 수 없다 — "
            "증가 판정에는 2회 이상 샘플이 필요하다.")
    if loading or async_loading:
        assessment["verdict"] = PERSISTENCE_VERDICT_LOADING
        assessment["candidates"].append("dataset_loading_in_progress")
        assessment["reasons"].append(
            "loading/async_loading 이 1 이다 — 적재 중 상태이며 지연의 원인 후보다.")
    elif in_progress:
        assessment["verdict"] = PERSISTENCE_VERDICT_FORK
        assessment["candidates"].append("persistence_fork_in_progress")
        assessment["reasons"].append(
            "rdb_bgsave 또는 aof_rewrite 가 진행 중이다 — 지연과 동시에 관측되면 "
            "상관이지 인과 확정이 아니다.")
    else:
        # 켜진 플래그가 없다고 곧바로 idle 이라고 쓰면, 확인하지 못한 플래그(async_loading /
        # aof_rewrite_*)를 0 으로 읽는 것이다. 필수 집합을 넓혀 전체를 버리지는 않고,
        # 확인된 플래그가 전부 0 일 때만 idle 로 둔다.
        unverified = [name for name in _PERSISTENCE_FLAGS
                      if assessment["flags"].get(name) is None]
        if unverified:
            assessment["verdict"] = PERSISTENCE_VERDICT_INSUFFICIENT
            assessment["reasons"].append(
                "확인된 진행 플래그는 0 이지만 %s 를 0/1 로 확인하지 못했다 — 미확인을 0 으로 "
                "읽지 않고 보류한다(진행 중 작업 없음으로 해석하지 않는다)."
                % ", ".join(unverified))
        else:
            assessment["verdict"] = PERSISTENCE_VERDICT_IDLE
            assessment["reasons"].append(
                "스냅샷 시점에 적재·fork·rewrite 진행 플래그가 모두 0 이다.")
    if any(entry["state"] == "prior_cycle_not_ok" for entry in assessment["last_status"]):
        assessment["candidates"].append("prior_persistence_cycle_not_ok")
    assessment["reasons"].append(
        "이 판정은 앱/쿼리 측 원인을 배제하지 않는다 — 배타 분기 없이 후보만 제시한다.")
    return assessment


def _runtime_row(metrics, replicas, role_command, sections, replica_meta):
    server = metrics.get("server", {})
    memory = metrics.get("memory", {})
    clients = metrics.get("clients", {})
    replication = metrics.get("replication", {})
    stats = metrics.get("stats", {})
    maxmemory = memory.get("maxmemory")
    used = memory.get("used_memory")
    server_time_usec = server.get("server_time_usec")
    server_time_utc = None
    if isinstance(server_time_usec, int) and 0 < server_time_usec < 10 ** 19:
        try:
            server_time_utc = datetime.fromtimestamp(
                server_time_usec / 1000000.0, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            server_time_utc = None
    lags = [item.get("lag_seconds") for item in replicas
            if isinstance(item.get("lag_seconds"), int)]
    role_info = replication.get("role")
    role_from_command = (role_command or {}).get("role")
    return {
        "run_id": server.get("run_id"),
        "node_role": role_info,
        "node_role_from_role_command": role_from_command,
        "node_role_sources_agree": (role_info == role_from_command)
        if (role_info and role_from_command) else None,
        "engine_version": server.get("valkey_version") or server.get("redis_version"),
        "server_mode": server.get("redis_mode"),
        "process_id": server.get("process_id"),
        "uptime_seconds": server.get("uptime_in_seconds"),
        "server_time_utc": server_time_utc,
        "used_memory_bytes": used,
        "used_memory_rss_bytes": memory.get("used_memory_rss"),
        "used_memory_peak_bytes": memory.get("used_memory_peak"),
        "maxmemory_bytes": maxmemory,
        "maxmemory_policy": memory.get("maxmemory_policy"),
        "maxmemory_semantics": None if maxmemory is None
        else ("NO_LIMIT_CONFIGURED" if maxmemory == 0 else "LIMIT_CONFIGURED"),
        "memory_used_ratio": round(used / maxmemory, 6)
        if isinstance(used, int) and isinstance(maxmemory, int) and maxmemory > 0 else None,
        "memory_fragmentation_ratio": memory.get("mem_fragmentation_ratio"),
        "evicted_keys_total": stats.get("evicted_keys"),
        "expired_keys_total": stats.get("expired_keys"),
        "keyspace_hits_total": stats.get("keyspace_hits"),
        "keyspace_misses_total": stats.get("keyspace_misses"),
        "rejected_connections_total": stats.get("rejected_connections"),
        "total_commands_processed": stats.get("total_commands_processed"),
        "instantaneous_ops_per_sec": stats.get("instantaneous_ops_per_sec"),
        "latest_fork_usec": stats.get("latest_fork_usec"),
        "connected_clients": clients.get("connected_clients"),
        "blocked_clients": clients.get("blocked_clients"),
        "maxclients": clients.get("maxclients"),
        "connected_replicas_reported": replication.get("connected_replicas"),
        "master_link_status": replication.get("master_link_status"),
        "master_last_io_seconds_ago": replication.get("master_last_io_seconds_ago"),
        "master_repl_offset": replication.get("master_repl_offset"),
        "replica_repl_offset": replication.get("replica_repl_offset"),
        # 상한으로 잘릴 수 있으므로 '표본 최대'임을 이름에 남긴다(전체 최대가 아니다).
        "replica_lag_seconds_max_in_sample": max(lags) if lags else None,
        "replica_rows_in_sample": len(replicas),
        "replica_lines_seen": replica_meta.get("replica_lines_seen"),
        "replica_sample_truncated": bool(replica_meta.get("replica_sample_truncated")),
        "section_status": {name: entry.get("status") for name, entry in sections.items()},
        "metric_label_policy": METRIC_LABEL_POLICY,
    }


def _section_failure_entry(exc, sampled_at, optional=False):
    """예외를 전송 계층이 아는 status 로만 환원한다(raw 메시지/명령/키 비노출)."""
    if isinstance(exc, _EvidenceError):
        entry = {"status": exc.status, "reason_code": exc.reason_code, "sampled_at": sampled_at}
    else:
        status, reason, prefix = _classify(exc)
        entry = {"status": status, "reason_code": reason, "sampled_at": sampled_at}
        if prefix:
            entry["server_reason_prefix"] = prefix
    if optional:
        entry["optional"] = True
    return entry


def _child_source_status(sections):
    """자식 섹션 상태를 그대로 노출한다 — 실패/절단을 OK 로 감추지 않는다."""
    return {name: {"status": entry.get("status"),
                   "reason_code": entry.get("reason_code"),
                   "optional": bool(entry.get("optional")),
                   "observed_at": entry.get("sampled_at")}
            for name, entry in sections.items()}


# 도구 1: 런타임 스냅샷
@tool
def get_redis_runtime_evidence() -> dict:
    """Valkey/Redis 노드의 읽기전용 런타임 증거(INFO 5섹션 + ROLE)를 수집합니다.

    CloudWatch/exporter 집계로는 구분되지 않는 run_id(재시작/페일오버), maxmemory 와
    maxmemory-policy, 복제 링크 상태, 서버 시각을 함께 남겨 "0 인지 못 모았는지"와
    "지연인지 끊김인지"를 구분할 수 있게 합니다.

    대상은 bind_target 으로 결속된 DB 만 사용하고, credential 은 Secrets Manager
    (readonly)에서만 얻습니다. 호출자는 접속정보/명령/상한을 지정할 수 없습니다.
    SCAN/KEYS/MONITOR/SLOWLOG/CONFIG 는 전송 자체를 거부합니다. 키 이름/값/클라이언트
    IP 는 수집하지 않습니다.

    Returns:
        {"status", "reason_code", "rows":[타입 지표 1행], "observed_at", "sections",
         "source_status", "metrics", "replicas", "role_command", "unknown_fields",
         "observation", "limits", "output", "target", "commands_executed"}
    """
    source = "tools.redis_readonly_evidence.get_redis_runtime_evidence"
    context, failure = _prepare("runtime", source, RUNTIME_MIN_INTERVAL_SEC)
    if failure is not None:
        return failure
    connection = context["connection"]
    deadline = context["deadline"]
    unknowns = []
    sections = {}
    metrics = {}
    replicas = []
    replica_meta = {}
    role_command = None
    executed = []
    try:
        for name in _INFO_SECTIONS:
            if deadline.expired():
                sections[name] = {"status": "TIMEOUT",
                                  "reason_code": "ADMISSION_DEADLINE_EXCEEDED",
                                  "sampled_at": None}
                metrics[name] = _empty_section_metrics(name)
                continue
            sampled_at = _utc_now_iso()
            try:
                payload = _execute(connection, "INFO", name)
                executed.append("INFO " + name)
                fields, section_replicas, meta = _parse_info_section(name, payload, unknowns)
            except Exception as exc:
                sections[name] = _section_failure_entry(exc, sampled_at)
                metrics[name] = _empty_section_metrics(name)
                continue
            metrics[name] = fields
            if name == "replication":
                replicas = section_replicas
                replica_meta = meta
            status, reason_code = _section_status(meta)
            sections[name] = dict({"status": status, "reason_code": reason_code,
                                   "sampled_at": sampled_at}, **meta)
        # ROLE 은 O(1) 추가 왕복. INFO replication 의 role 과 교차검증하며 실패는 치명적이지 않다.
        if deadline.expired():
            sections["role_command"] = {"status": "TIMEOUT",
                                        "reason_code": "ADMISSION_DEADLINE_EXCEEDED",
                                        "sampled_at": None, "optional": True}
        else:
            sampled_at = _utc_now_iso()
            try:
                role_payload = _execute(connection, "ROLE")
                executed.append("ROLE")
                role_command = _parse_role(role_payload, unknowns)
                sections["role_command"] = {
                    "status": "OK" if role_command else "NO_DATA",
                    "reason_code": None if role_command else "ROLE_REPLY_UNEXPECTED",
                    "sampled_at": sampled_at, "optional": True}
            except Exception as exc:
                sections["role_command"] = _section_failure_entry(exc, sampled_at, optional=True)
    finally:
        _close(connection)
        _release_gate(context["gate_key"])
    if not _target_identity_unchanged(context["target"]):
        return _failure("BLOCKED", "TARGET_CHANGED_DURING_COLLECTION", source,
                        context["started"])

    row = _runtime_row(metrics, replicas, role_command, sections, replica_meta)
    if (sections.get("persistence") or {}).get("status") == "OK":
        persistence_assessment = assess_persistence(metrics.get("persistence"))
    else:
        persistence_assessment = {
            "verdict": PERSISTENCE_VERDICT_INSUFFICIENT, "candidates": [], "flags": {},
            "last_status": [], "cow_growth": "growth_undetermined",
            "evidence_scope": "single_snapshot", "excludes_application_causes": False,
            "reasons": ["persistence 섹션이 OK 가 아니므로 판정하지 않는다."]}
    status, reason_code = _rollup_status(sections, _INFO_SECTIONS, optional=("role_command",))
    ended = _utc_now_iso()
    return _finalize({
        "status": status, "reason_code": reason_code, "implemented": True,
        "observed_at": row.get("server_time_utc") or ended,
        "rows": [row],
        "sections": sections,
        "source_status": _child_source_status(sections),
        "metrics": metrics,
        "replicas": replicas,
        "role_command": role_command,
        "unknown_fields": unknowns[:MAX_UNKNOWN_FIELDS_REPORTED],
        "unknown_field_count": len(unknowns),
        "info_field_origin": INFO_FIELD_ORIGIN,
        "persistence_assessment": persistence_assessment,
        "observation": {"started_at": context["started"], "ended_at": ended,
                        "atomic_snapshot": False, "atomicity_note": ATOMICITY_NOTE,
                        "sampled_at_by_section": {name: entry.get("sampled_at")
                                                  for name, entry in sections.items()},
                        "collector_revision": COLLECTOR_REVISION},
        "limits": _limits({"min_interval_seconds": RUNTIME_MIN_INTERVAL_SEC}),
        "metric_label_policy": METRIC_LABEL_POLICY,
        "metric_label_note": _LABEL_POLICY_NOTE,
        "count_semantics": "NOT_A_COUNT_METRIC",
        "target": _target_info(context),
        "commands_executed": executed,
        "tool": source,
    })


# 도구 2: CLIENT LIST (옵트인)
@tool
def get_redis_client_evidence(allow_client_list: bool = False) -> dict:
    """(옵트인) CLIENT LIST 기반 클라이언트 점유 증거를 제한적으로 수집합니다.

    기본값은 수집하지 않음(OPT_IN_REQUIRED)입니다. CLIENT LIST 는 서버에서 전체
    클라이언트를 순회하는 O(N) 명령이고 서버측 LIMIT 이 없으므로, 클라이언트측 상한은
    서버 비용을 줄이지 못합니다. 따라서 (1) 기본 OFF (2) 호출 전 connected_clients 예산
    검사 (3) 재호출 최소 간격 (4) 출력 행/바이트 상한을 모두 적용합니다.

    클라이언트 IP(addr/laddr)/클라이언트 name/ACL username 은 수집하지 않고, client id,
    age/idle, 버퍼/메모리, flags, redirect 대상 id 같은 관계/수치 필드만 남깁니다.

    Args:
        allow_client_list: True 일 때만 CLIENT LIST 를 실행합니다(명시적 옵트인).

    Returns:
        {"status", "reason_code", "rows":[클라이언트 행], "observed_at", "aggregates",
         "budget", "cost_note", "sections", "source_status", "observation", "limits",
         "output", "target", "commands_executed"}
    """
    source = "tools.redis_readonly_evidence.get_redis_client_evidence"
    client_limits = {"max_client_rows_returned": MAX_CLIENT_ROWS,
                     "max_client_scan_lines": MAX_CLIENT_SCAN_LINES,
                     "max_client_reply_bytes": MAX_CLIENT_REPLY_BYTES,
                     "client_cap_limits_server_cost": False,
                     "min_interval_seconds": CLIENT_MIN_INTERVAL_SEC}
    if allow_client_list is not True:
        # 어댑터가 기본값으로 호출해도 조용히 활성화되지 않는다.
        out = _failure("OPT_IN_REQUIRED", "CLIENT_LIST_NOT_OPTED_IN", source, _utc_now_iso())
        out["implemented"] = True
        out["cost_note"] = CLIENT_LIST_COST_NOTE
        out["opt_in_parameter"] = "allow_client_list"
        out["aggregates"] = None
        out["budget"] = None
        out["limits"] = _limits(client_limits)
        return _finalize(out)
    context, failure = _prepare("client_list", source, CLIENT_MIN_INTERVAL_SEC)
    if failure is not None:
        failure["cost_note"] = CLIENT_LIST_COST_NOTE
        failure["aggregates"] = None
        failure["budget"] = None
        failure["limits"] = _limits(client_limits)
        return _finalize(failure)
    connection = context["connection"]
    deadline = context["deadline"]
    unknowns = []
    sections = {}
    executed = []
    rows = []
    aggregates = None
    budget_max, budget_note = _env_int("AIOPS_REDIS_CLIENT_LIST_MAX_CLIENTS",
                                       CLIENT_COUNT_BUDGET_DEFAULT,
                                       CLIENT_COUNT_BUDGET_HARD_MAX)
    budget = {"max_connected_clients": budget_max,
              "hard_max": CLIENT_COUNT_BUDGET_HARD_MAX,
              "observed_connected_clients": None,
              "decision": None, "env_note": budget_note}
    status, reason_code = "ERROR", "CLIENT_LIST_NOT_ATTEMPTED"
    clients_status = None
    try:
        fields = {}
        sampled_at = _utc_now_iso()
        if deadline.expired():
            sections["clients"] = {"status": "TIMEOUT",
                                   "reason_code": "ADMISSION_DEADLINE_EXCEEDED",
                                   "sampled_at": None}
        else:
            try:
                payload = _execute(connection, "INFO", "clients")
                executed.append("INFO clients")
                fields, _replicas, meta = _parse_info_section("clients", payload, unknowns)
                section_status, section_reason = _section_status(meta)
                sections["clients"] = dict({"status": section_status,
                                            "reason_code": section_reason,
                                            "sampled_at": sampled_at}, **meta)
            except Exception as exc:
                sections["clients"] = _section_failure_entry(exc, sampled_at)
        observed = fields.get("connected_clients")
        budget["observed_connected_clients"] = observed
        clients_status = sections["clients"].get("status")
        if not isinstance(observed, int) or observed < 0:
            # 예산을 확인할 수 없으면 O(N) 명령을 실행하지 않는다(모름을 0 으로 읽지 않는다).
            budget["decision"] = "REFUSED_UNKNOWN_CLIENT_COUNT"
            status = clients_status if clients_status in (
                "PERMISSION_DENIED", "UNSUPPORTED", "TIMEOUT") else "BLOCKED"
            reason_code = "CLIENT_COUNT_UNKNOWN_BUDGET_NOT_VERIFIABLE"
        elif observed > budget_max:
            budget["decision"] = "REFUSED_OVER_BUDGET"
            status, reason_code = "BLOCKED", "CLIENT_COUNT_BUDGET_EXCEEDED"
        elif deadline.expired():
            budget["decision"] = "REFUSED_ADMISSION_DEADLINE"
            sections["client_list"] = {"status": "TIMEOUT",
                                       "reason_code": "ADMISSION_DEADLINE_EXCEEDED",
                                       "sampled_at": None}
            status, reason_code = "TIMEOUT", "ADMISSION_DEADLINE_EXCEEDED"
        else:
            budget["decision"] = "ALLOWED_WITHIN_BUDGET"
            sampled_at = _utc_now_iso()
            try:
                payload = _execute(connection, "CLIENT", "LIST")
                executed.append("CLIENT LIST")
                rows, aggregates, parse_meta = _parse_client_list(payload, unknowns)
                section_status = "TRUNCATED" if parse_meta.get("truncated") else "OK"
                section_reason = "OUTPUT_CAPPED" if parse_meta.get("truncated") else None
                sections["client_list"] = dict({"status": section_status,
                                                "reason_code": section_reason,
                                                "sampled_at": sampled_at}, **parse_meta)
                status, reason_code = section_status, section_reason
            except Exception as exc:
                entry = _section_failure_entry(exc, sampled_at)
                sections["client_list"] = entry
                status, reason_code = entry["status"], entry["reason_code"]
    finally:
        _close(connection)
        _release_gate(context["gate_key"])
    if not _target_identity_unchanged(context["target"]):
        out = _failure("BLOCKED", "TARGET_CHANGED_DURING_COLLECTION", source,
                       context["started"])
        out["cost_note"] = CLIENT_LIST_COST_NOTE
        out["aggregates"] = None
        out["budget"] = None
        out["limits"] = _limits(client_limits)
        return _finalize(out)
    if status in ("OK", "TRUNCATED") and clients_status not in ("OK", None):
        # 자식(INFO clients)이 degrade 했으면 전체를 OK 로 보고하지 않는다.
        status = "TRUNCATED" if clients_status == "TRUNCATED" and status == "TRUNCATED" \
            else "PARTIAL"
        reason_code = "CHILD_SECTION_DEGRADED"
    ended = _utc_now_iso()
    return _finalize({
        "status": status, "reason_code": reason_code, "implemented": True,
        "observed_at": (sections.get("client_list") or {}).get("sampled_at")
        or (sections.get("clients") or {}).get("sampled_at") or ended,
        "rows": rows,
        "aggregates": aggregates,
        "aggregate_scope": "RECEIVED_REPLY_ONLY_NOT_SERVER_TOTAL",
        "budget": budget,
        "cost_note": CLIENT_LIST_COST_NOTE,
        "sections": sections,
        "source_status": _child_source_status(sections),
        "metrics": {},
        "unknown_fields": unknowns[:MAX_UNKNOWN_FIELDS_REPORTED],
        "unknown_field_count": len(unknowns),
        "excluded_fields": list(_CLIENT_DROPPED_FIELDS),
        "observation": {"started_at": context["started"], "ended_at": ended,
                        "atomic_snapshot": False, "atomicity_note": ATOMICITY_NOTE,
                        "sampled_at_by_section": {name: entry.get("sampled_at")
                                                  for name, entry in sections.items()},
                        "collector_revision": COLLECTOR_REVISION},
        "limits": _limits(client_limits),
        "metric_label_policy": METRIC_LABEL_POLICY,
        "metric_label_note": _LABEL_POLICY_NOTE,
        "count_semantics": "RECEIVED_REPLY_ONLY_NOT_SERVER_TOTAL",
        "target": _target_info(context),
        "commands_executed": executed,
        "tool": source,
    })
