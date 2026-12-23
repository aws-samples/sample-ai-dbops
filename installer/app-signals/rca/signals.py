"""DB 엔진 증거로 볼 지표 정의.

1순위는 AMP(이 저장소 exporter 지표의 HA 정규 시계열 dbha:*, 알림 규칙·ai-agent와 같은 이름)이고,
AMP가 없거나 해당 인스턴스 시계열이 없으면 CloudWatch 기본 지표로 대신합니다.

family(증거의 종류)
  lock        잠금 경합·차단           scan        전체 스캔·비효율 쿼리
  saturation  연결·스레드·세션 포화     cache       캐시 적중률
  load        처리량(쿼리 수)          io          디스크 읽기·버퍼
  memory      메모리·eviction          latency     DB 쪽 지연(CloudWatch)
better: 값이 커질수록 나쁘면 "lower", 작아질수록 나쁘면 "higher"(적중률·PLE)
"""
import json
import os
import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Signal:
    key: str
    label: str
    family: str
    query: str               # PromQL. __M__ 자리에 인스턴스 라벨 매처('db_instance=~"a|b",')가 들어감
    agg: str = "avg"         # 구간 값을 낼 때: avg | max | min
    better: str = "lower"
    unit: str = ""
    abs_threshold: Optional[float] = None   # 기준 구간이 0에 가까울 때 '나빠짐'으로 볼 절대값


def _g(m):
    """게이지·초당 값 지표: HA 정규 시계열(exporter Pod 2개 중 max) — prometheus/ha/ha-query-map.json"""
    return f"dbha:{m}:max{{__M__}}"


def _r(m, extra=""):
    """카운터: HA 정규 rate 시계열(Pod별 rate 뒤 max, 5m 창)"""
    return f"dbha:{m}:rate5m{{__M__{extra}}}"


_HA_MAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "prometheus", "ha", "ha-query-map.json")


def _replica_labels():
    """HA 중복 제거 때 떼는 라벨 — 저장소 규약(contract.stripped_labels)을 그대로 쓴다"""
    try:
        with open(_HA_MAP, encoding="utf-8") as f:
            return json.load(f)["contract"]["stripped_labels"]
    except (OSError, KeyError, ValueError):
        return ["pod", "node", "container", "endpoint", "pod_template_hash"]


REPLICA_LABELS = ", ".join(_replica_labels())


def _raw_rate(m):
    """정규 시계열이 없는 카운터: 질의 시점에 HA 중복 제거(replica 라벨을 뗀 뒤 max) → 합계"""
    return f"sum(max without({REPLICA_LABELS}) (rate({m}{{__M__}}[5m])))"


# 이 저장소는 exporter를 DB마다 replica 2개로 띄운다. 원시 지표를 sum하면 두 배가 되므로 dbha:* 정규 시계열만 쓴다
# (ai-agent/promql/ha_canonical.yaml 규약: 집계는 max, rate 먼저, sum은 중복 제거 뒤)
ENGINE_SIGNALS = {
    "mysql": [
        Signal("row_lock_waits", "InnoDB 행 잠금 대기", "lock",
               f"sum({_r('mysql_global_status_innodb_row_lock_waits')})", unit="회/s", abs_threshold=0.2),
        Signal("row_lock_current", "현재 행 잠금 대기 수", "lock",
               f"max({_g('mysql_global_status_innodb_row_lock_current_waits')})", agg="max", abs_threshold=1),
        Signal("row_lock_time", "행 잠금 대기 시간", "lock",
               f"sum({_r('mysql_global_status_innodb_row_lock_time')})", unit="ms/s", abs_threshold=100),
        Signal("threads_running", "실행 중 스레드", "saturation",
               f"max({_g('mysql_global_status_threads_running')})", agg="max"),
        Signal("conn_util", "연결 사용률", "saturation",
               f"max(max by (db_instance) ({_g('mysql_global_status_threads_connected')})"
               f" / max by (db_instance) ({_g('mysql_global_variables_max_connections')}))",
               agg="max", unit="ratio", abs_threshold=0.8),
        Signal("slow_queries", "slow query", "scan",
               f"sum({_r('mysql_global_status_slow_queries')})", unit="회/s", abs_threshold=0.5),
        Signal("rows_read", "InnoDB rows read", "scan",
               f"sum({_r('mysql_global_status_innodb_rows_read')})", unit="행/s"),
        Signal("qps", "쿼리 처리량", "load", f"sum({_r('mysql_global_status_queries')})", unit="회/s"),
    ],
    "postgresql": [
        Signal("active", "active 세션", "saturation",
               'sum(dbha:pg_stat_activity_count:max{__M__state="active"})', agg="max"),
        # seq_tup_read·tup_returned는 HA 정규 이름이 없다 → 질의 시점 중복 제거
        Signal("seq_tup_read", "순차 스캔으로 읽은 행", "scan",
               _raw_rate("pg_stat_user_tables_seq_tup_read"), unit="행/s"),
        Signal("seq_scan", "순차 스캔 횟수", "scan", f"sum({_r('pg_stat_user_tables_seq_scan')})", unit="회/s"),
        Signal("tup_returned", "반환 행", "scan", _raw_rate("pg_stat_database_tup_returned"), unit="행/s"),
        Signal("blks_read", "디스크 블록 읽기", "io", f"sum({_r('pg_stat_database_blks_read')})", unit="블록/s"),
        # pg_locks_count는 모든 쿼리의 AccessShareLock까지 세므로 경합이 아니라 동시성 지표로 둔다
        Signal("locks", "보유 잠금 수(동시성)", "saturation", f"sum({_g('pg_locks_count')})", agg="max"),
        Signal("deadlocks", "deadlock", "lock", f"sum({_r('pg_stat_database_deadlocks')})", unit="회/s",
               abs_threshold=0.01),
        Signal("tps", "커밋 처리량", "load", f"sum({_r('pg_stat_database_xact_commit')})", unit="회/s"),
    ],
    "mssql": [
        # 차단·잠금 대기는 custom-metrics(sql_exporter 사이드카) 지표: blocking은 realtime(bronze 이상),
        # wait_stats는 standard(silver 이상, 1분 주기)에서 나온다
        Signal("suspended", "차단된 세션", "lock",
               f"max({_g('sqlserver_rt_blocking_sessions_blocked_count')})", agg="max", abs_threshold=1),
        Signal("lck_wait", "잠금(LCK_M_*) 대기 시간", "lock",
               "sum(" + _r("sqlserver_std_wait_stats_wait_time_ms", 'wait_type=~"LCK_M_.*"') + ")", unit="ms/s",
               abs_threshold=100),
        # mssql_deadlocks·batch_requests는 exporter가 이미 초당 값(gauge)으로 낸다 — rate를 씌우지 않는다
        Signal("deadlocks", "deadlock", "lock", f"sum({_g('mssql_deadlocks')})", unit="회/s", abs_threshold=0.01),
        Signal("batch_requests", "batch requests", "load", f"sum({_g('mssql_batch_requests')})", unit="회/s"),
        Signal("connections", "연결 수", "saturation", f"sum({_g('mssql_connections')})", agg="max"),
        Signal("ple", "page life expectancy", "io", f"min({_g('mssql_page_life_expectancy')})", agg="min",
               better="higher", unit="s"),
    ],
    "redis": [
        Signal("hit_ratio", "캐시 적중률", "cache",
               f"sum({_r('redis_keyspace_hits_total')}) / (sum({_r('redis_keyspace_hits_total')})"
               f" + sum({_r('redis_keyspace_misses_total')}))", better="higher", unit="ratio"),
        Signal("misses", "캐시 미스", "cache", f"sum({_r('redis_keyspace_misses_total')})", unit="회/s"),
        Signal("evictions", "eviction", "memory", f"sum({_r('redis_evicted_keys_total')})", unit="회/s",
               abs_threshold=1),
        Signal("clients", "연결 클라이언트", "saturation", f"max({_g('redis_connected_clients')})", agg="max"),
        Signal("blocked", "blocked 클라이언트", "saturation", f"max({_g('redis_blocked_clients')})", agg="max",
               abs_threshold=1),
        Signal("mem_util", "메모리 사용률", "memory",
               f"max(max by (db_instance) ({_g('redis_memory_used_bytes')})"
               f" / max by (db_instance) ({_g('redis_memory_max_bytes')}))", agg="max", unit="ratio",
               abs_threshold=0.9),
    ],
}


@dataclass(frozen=True)
class CwSignal:
    key: str
    label: str
    family: str
    metric: str
    stat: str = "Average"
    better: str = "lower"
    unit: str = ""


# AMP 대신 쓰는 CloudWatch 기본 지표: (네임스페이스, 차원 이름, 지표 목록)
CW_FALLBACK = {
    "mysql": ("AWS/RDS", "DBInstanceIdentifier", [
        CwSignal("row_lock_time", "행 잠금 시간", "lock", "RowLockTime", unit="ms"),
        CwSignal("blocked_tx", "차단된 트랜잭션", "lock", "BlockedTransactions", unit="회/s"),
        CwSignal("deadlocks", "deadlock", "lock", "Deadlocks", unit="회/s"),
        CwSignal("dml_latency", "DML 지연", "latency", "DMLLatency", unit="ms"),
        CwSignal("select_latency", "SELECT 지연", "latency", "SelectLatency", unit="ms"),
        CwSignal("connections", "연결 수", "saturation", "DatabaseConnections", stat="Maximum"),
        CwSignal("cpu", "CPU", "saturation", "CPUUtilization", unit="%"),
    ]),
    "postgresql": ("AWS/RDS", "DBInstanceIdentifier", [
        CwSignal("deadlocks", "deadlock", "lock", "Deadlocks", unit="회/s"),
        CwSignal("read_iops", "읽기 IOPS", "io", "ReadIOPS"),
        CwSignal("read_latency", "읽기 지연", "latency", "ReadLatency", unit="s"),
        CwSignal("buffer_hit", "버퍼 캐시 적중률", "cache", "BufferCacheHitRatio", better="higher", unit="%"),
        CwSignal("connections", "연결 수", "saturation", "DatabaseConnections", stat="Maximum"),
        CwSignal("cpu", "CPU", "saturation", "CPUUtilization", unit="%"),
    ]),
    "mssql": ("AWS/RDS", "DBInstanceIdentifier", [
        CwSignal("read_latency", "읽기 지연", "latency", "ReadLatency", unit="s"),
        CwSignal("write_latency", "쓰기 지연", "latency", "WriteLatency", unit="s"),
        CwSignal("connections", "연결 수", "saturation", "DatabaseConnections", stat="Maximum"),
        CwSignal("cpu", "CPU", "saturation", "CPUUtilization", unit="%"),
    ]),
    "redis": ("AWS/ElastiCache", "CacheClusterId", [
        CwSignal("hit_rate", "캐시 적중률", "cache", "CacheHitRate", better="higher", unit="%"),
        CwSignal("misses", "캐시 미스", "cache", "CacheMisses", stat="Sum"),
        CwSignal("evictions", "eviction", "memory", "Evictions", stat="Sum"),
        CwSignal("engine_cpu", "엔진 CPU", "saturation", "EngineCPUUtilization", unit="%"),
        CwSignal("connections", "연결 수", "saturation", "CurrConnections", stat="Maximum"),
        CwSignal("mem_util", "메모리 사용률", "memory", "DatabaseMemoryUsagePercentage", unit="%"),
    ]),
}

# Application Signals의 RemoteService(= span의 db.system) → 엔진
ENGINE_ALIASES = {
    "mysql": "mysql", "mariadb": "mysql", "aurora-mysql": "mysql",
    "postgresql": "postgresql", "postgres": "postgresql", "aurora-postgresql": "postgresql",
    "mssql": "mssql", "sqlserver": "mssql", "microsoft.sql_server": "mssql",
    "redis": "redis", "valkey": "redis", "elasticache": "redis",
}

ENGINE_NAMES = {"mysql": "Aurora MySQL", "postgresql": "Aurora PostgreSQL", "mssql": "RDS for SQL Server",
                "redis": "ElastiCache for Valkey"}


def selector(label, values):
    """__M__ 자리에 넣을 매처. 값이 없으면 빈 문자열(엔진 전체)."""
    if not values:
        return ""
    # RE2 이스케이프 후 PromQL 문자열 이스케이프(\\, ")
    alt = "|".join(re.escape(v).replace("\\", "\\\\").replace('"', '\\"') for v in values)
    return f'{label}=~"{alt}",'


def promql(signal, label=None, values=None):
    return signal.query.replace("__M__", selector(label, values) if label else "")
