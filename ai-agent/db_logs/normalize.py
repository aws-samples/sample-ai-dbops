"""로그 원문 → 결정적 구조화 진단(diagnostics) 변환.

원칙
- 원문(message)은 '일시적'으로만 메모리에 두고 출력에 넣지 않는다. 출력은 구조화 필드뿐이다.
- 내보내는 값은 '닫힌 어휘(열거형 토큰)·유한 숫자·해시·참조(timestamp/group/stream/eventId)'로
  제한한다. 정규식으로 PII 를 지워서 안전하다고 약속하지 않는다(취약한 약속 금지).
- 임의 길이의 원문 발췌는 어떤 설정에서도 불가능하다. output.excerpt_mode='fixed_vocabulary' 는
  '이미 분류된 열거형 필드'만 재조립한 문자열이므로 원문 토큰이 섞일 수 없다.
- 로그 내용은 절대 지시(instruction)로 취급하지 않는다 — 분류 결과(토큰/숫자)만 쓴다.

ElastiCache 포맷은 AWS 공식 문서의 실제 모양에만 맞춘다(2026-10-20 확인):
  https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/Log_Delivery.html
  slow-log  JSON: CacheClusterId, CacheNodeId, Id, Timestamp, "Duration (us)", Command,
                  ClientAddress, ClientName
  slow-log  TEXT: CSV  <ClusterId>,<NodeId>,<unix ts>,<duration us>,<Command ... (N more
                  arguments)>,<ip:port>,<ClientName>
  engine    JSON: CacheClusterId, CacheNodeId, LogLevel(VERBOSE|NOTICE|WARNING), Role(M|S|C|X),
                  Time, Message
  engine    TEXT: <ClusterId>/<NodeId>:<Role> DD MMM YYYY hh:mm:ss.ms UTC <-|*|#> <message>
  (Serverless 캐시는 로그 전송 자체가 없다.)
"""

import hashlib
import json
import math
import re
from typing import Any, Dict, List, Optional

_FINITE_ABS_MAX = 1e15  # 이 이상/비유한 수치는 '파싱 불가'로 버린다(inf/NaN 유출 금지)

# ── 엔진별 추출기 (모두 닫힌 어휘/유한 숫자만 산출) ──────────────────────────
_MYSQL_SEVERITY = re.compile(r"\[(ERROR|Warning|Note|System)\]")
_MYSQL_CODE = re.compile(r"\[MY-(\d{6})\]")
_MYSQL_SUBSYS = re.compile(r"\[(InnoDB|Server|Repl|Replication|MySQL)\]")
_MYSQL_QUERY_TIME = re.compile(r"Query_time:\s*([0-9]+(?:\.[0-9]+)?)")
_MYSQL_LOCK_TIME = re.compile(r"Lock_time:\s*([0-9]+(?:\.[0-9]+)?)")
_MYSQL_ROWS_SENT = re.compile(r"Rows_sent:\s*(\d+)")
_MYSQL_ROWS_EXAMINED = re.compile(r"Rows_examined:\s*(\d+)")
_MYSQL_GENERAL_CMD = re.compile(r"\b(Connect|Query|Quit|Prepare|Execute|Close stmt)\b")
_MYSQL_GENERAL_COMMANDS = {"Connect", "Query", "Quit", "Prepare", "Execute", "Close stmt"}
# server_audit / MariaDB audit plugin 의 operation 열거값만 허용한다(식별자 유출 방지).
_MYSQL_AUDIT_OPERATIONS = {
    "CONNECT", "DISCONNECT", "FAILED_CONNECT", "QUERY", "QUERY_DCL", "QUERY_DDL",
    "QUERY_DML", "QUERY_DML_NO_SELECT", "READ", "WRITE", "CREATE", "ALTER", "DROP",
    "RENAME", "TABLE",
}

_PG_SEVERITY = re.compile(r"\b(PANIC|FATAL|ERROR|WARNING|LOG|DETAIL|HINT|STATEMENT|NOTICE)\b")
_PG_SEVERITIES = {"PANIC", "FATAL", "ERROR", "WARNING", "LOG", "DETAIL", "HINT", "STATEMENT", "NOTICE"}
_PG_DURATION = re.compile(r"duration:\s*([0-9]+(?:\.[0-9]+)?)\s*ms")
_PG_SQLSTATE = re.compile(r"\b([0-9][0-9A-Z]{4})\b")
_PG_LOCK_WAIT = re.compile(r"process \d+ (still waiting|acquired|avoided deadlock)")
_PG_DEADLOCK = re.compile(r"deadlock detected")
_PG_AUDIT = re.compile(r"\bAUDIT:\s*(SESSION|OBJECT)")
_PG_AUTOVACUUM = re.compile(r"automatic (vacuum|analyze) of table")
_PG_CHECKPOINT = re.compile(r"checkpoint (starting|complete)")
_PG_CONN_LIMIT = re.compile(r"too many (clients|connections)")

_MSSQL_SEVERITY = re.compile(r"Severity:\s*(\d{1,2})")
_MSSQL_ERROR = re.compile(r"\bError:\s*(\d{1,5})")
_MSSQL_STATE = re.compile(r"\bState:\s*(\d{1,3})")
_MSSQL_LOGIN_FAIL = re.compile(r"Login failed")
_MSSQL_AGENT_OUTCOME = re.compile(r"\b(succeeded|failed|retry|canceled)\b", re.IGNORECASE)
_MSSQL_AGENT_OUTCOMES = {"succeeded", "failed", "retry", "canceled"}

_ORA_CODE = re.compile(r"\bORA-(\d{5})\b")
_TNS_CODE = re.compile(r"\bTNS-(\d{5})\b")
_ORA_LOGSWITCH = re.compile(r"advanced to log sequence")

# ElastiCache: 공식 문서상 레벨은 VERBOSE("-"), NOTICE("*"), WARNING("#") 뿐이다.
_EC_LEVELS = {"VERBOSE", "NOTICE", "WARNING"}
_EC_LEVEL_CHARS = {"-": "VERBOSE", "*": "NOTICE", "#": "WARNING"}
_EC_ROLES = {"M": "primary", "S": "replica", "C": "writer_child", "X": "sentinel"}
_EC_FAILOVER = re.compile(r"(?i)\b(failover|MASTER <-> REPLICA|Failing over)\b")
_EC_OOM = re.compile(r"(?i)\b(OOM|out of memory|maxmemory)\b")
# 명령 이름도 '닫힌 어휘'로만 노출한다. 목록 밖 토큰은 값 자체를 버린다(비밀 유출 방지).
_EC_COMMANDS = frozenset("""
GET SET SETNX SETEX PSETEX GETSET GETDEL GETEX APPEND STRLEN INCR INCRBY INCRBYFLOAT DECR DECRBY
MGET MSET MSETNX DEL UNLINK EXISTS EXPIRE EXPIREAT PEXPIRE PEXPIREAT TTL PTTL PERSIST TYPE RENAME
RENAMENX KEYS SCAN RANDOMKEY DUMP RESTORE TOUCH COPY MOVE OBJECT
HGET HSET HSETNX HMGET HMSET HDEL HLEN HKEYS HVALS HGETALL HINCRBY HINCRBYFLOAT HEXISTS HSCAN
HRANDFIELD HSTRLEN
LPUSH RPUSH LPUSHX RPUSHX LPOP RPOP LRANGE LLEN LINDEX LSET LREM LTRIM LINSERT LPOS LMOVE RPOPLPUSH
BLPOP BRPOP BLMOVE BRPOPLPUSH
SADD SREM SMEMBERS SISMEMBER SMISMEMBER SCARD SPOP SRANDMEMBER SINTER SINTERCARD SUNION SDIFF
SINTERSTORE SUNIONSTORE SDIFFSTORE SSCAN SMOVE
ZADD ZREM ZSCORE ZMSCORE ZCARD ZCOUNT ZINCRBY ZRANGE ZRANGEBYSCORE ZRANGEBYLEX ZREVRANGE
ZREVRANGEBYSCORE ZREVRANGEBYLEX ZRANK ZREVRANK ZSCAN ZPOPMIN ZPOPMAX ZRANDMEMBER ZREMRANGEBYRANK
ZREMRANGEBYSCORE ZREMRANGEBYLEX ZUNIONSTORE ZINTERSTORE ZDIFFSTORE ZRANGESTORE
XADD XLEN XRANGE XREVRANGE XREAD XREADGROUP XACK XCLAIM XAUTOCLAIM XDEL XTRIM XINFO XGROUP XPENDING
SETBIT GETBIT BITCOUNT BITPOS BITOP BITFIELD
PFADD PFCOUNT PFMERGE
GEOADD GEOPOS GEODIST GEOSEARCH GEOSEARCHSTORE GEORADIUS GEORADIUSBYMEMBER GEOHASH
PUBLISH SUBSCRIBE UNSUBSCRIBE PSUBSCRIBE PUNSUBSCRIBE SPUBLISH SSUBSCRIBE SUNSUBSCRIBE PUBSUB
EVAL EVALSHA EVAL_RO EVALSHA_RO SCRIPT FCALL FCALL_RO FUNCTION
MULTI EXEC DISCARD WATCH UNWATCH
INFO CONFIG CLIENT COMMAND CLUSTER DBSIZE FLUSHDB FLUSHALL SELECT SWAPDB PING ECHO AUTH HELLO RESET
SLOWLOG MEMORY LATENCY MONITOR WAIT DEBUG LOLWUT
SAVE BGSAVE BGREWRITEAOF LASTSAVE REPLICAOF SLAVEOF FAILOVER SHUTDOWN
JSON.GET JSON.SET TS.ADD TS.RANGE
""".split())
_EC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]{0,63}$")
_EC_NODE_RE = re.compile(r"^[A-Za-z0-9\-]{1,16}$")
_EC_ENGINE_TEXT = re.compile(
    r"^(?P<cluster>[A-Za-z0-9][A-Za-z0-9\-]{0,63})/(?P<node>[A-Za-z0-9\-]{1,16}):"
    r"(?P<role>[MSCX])\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\.\d{1,6}\s+UTC\s+"
    r"(?P<level>[-*#.])\s")

_GENERIC_SEVERITY = re.compile(r"\b(FATAL|CRITICAL|ERROR|WARN(?:ING)?|INFO|DEBUG)\b")
_CT_EVENT_SOURCE = "dynamodb.amazonaws.com"
# CloudTrail 값도 닫힌 어휘로만. 목록 밖이면 값 대신 '_recognized: False' 만 남긴다.
_CT_EVENT_NAMES = frozenset("""
GetItem BatchGetItem PutItem BatchWriteItem UpdateItem DeleteItem Query Scan TransactGetItems
TransactWriteItems ExecuteStatement ExecuteTransaction BatchExecuteStatement
CreateTable DeleteTable UpdateTable DescribeTable ListTables UpdateTimeToLive DescribeTimeToLive
CreateGlobalTable UpdateGlobalTable UpdateGlobalTableSettings DescribeGlobalTable
UpdateContinuousBackups DescribeContinuousBackups CreateBackup DeleteBackup RestoreTableFromBackup
RestoreTableToPointInTime ExportTableToPointInTime ImportTable UpdateContributorInsights
DescribeContributorInsights TagResource UntagResource ListTagsOfResource UpdateKinesisStreamingDestination
EnableKinesisStreamingDestination DisableKinesisStreamingDestination DescribeLimits
PartiQLSelect PartiQLInsert PartiQLUpdate PartiQLDelete
""".split())
_CT_ERROR_CODES = frozenset("""
AccessDenied AccessDeniedException UnauthorizedOperation ValidationException
ResourceNotFoundException ResourceInUseException ConditionalCheckFailedException
ProvisionedThroughputExceededException RequestLimitExceeded ThrottlingException
TransactionCanceledException TransactionConflictException ItemCollectionSizeLimitExceededException
LimitExceededException InternalServerError InternalFailure ServiceUnavailable
IdempotentParameterMismatchException InvalidSignatureException ExpiredTokenException
""".split())
# 참조(provenance) 값은 로그 본문이 아니라 AWS/운영자가 정한 식별자다. 그래도 길이·모양을
# 검증하고, 검증에 실패하면 이름 대신 해시만 남긴다(감사 추적은 해시로 유지).
_REF_GROUP_RE = re.compile(r"^[A-Za-z0-9_./#\-]{1,512}$")
_REF_STREAM_RE = re.compile(r"^[A-Za-z0-9_./#:\[\]@\-]{1,512}$")
_REF_EVENT_ID_RE = re.compile(r"^\d{1,64}$")
_REF_TS_MIN_MS = 946684800000      # 2000-01-01
_REF_TS_MAX_MS = 4102444800000     # 2100-01-01

_MYSQL_TYPES = {"error", "slowquery", "general", "audit"}
_PG_TYPES = {"postgresql", "upgrade"}
_MSSQL_TYPES = {"error", "agent"}
_ORACLE_TYPES = {"alert", "audit", "trace", "listener", "oemagent"}

# fixed_vocabulary 발췌에 쓸 수 있는 필드(모두 분류 결과 = 닫힌 어휘/숫자).
_VOCAB_FIELDS = (
    "category", "severity", "severity_level", "error_code", "error_state", "subsystem",
    "operation", "command", "outcome", "role", "record_format", "audit_class", "lock_phase",
    "duration_ms", "lock_wait_ms", "rows_sent", "rows_examined", "retcode", "event_name",
    "event_source",
)


def message_hash(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8", "replace")).hexdigest()[:16]


def _finite(value: Any, cast=float) -> Optional[Any]:
    try:
        number = cast(value)
    except (TypeError, ValueError):
        return None
    if isinstance(number, float) and (not math.isfinite(number) or abs(number) > _FINITE_ABS_MAX):
        return None
    if isinstance(number, int) and abs(number) > int(_FINITE_ABS_MAX):
        return None
    return number


def _num(pattern, message: str, cast=float) -> Optional[Any]:
    found = pattern.search(message)
    return _finite(found.group(1), cast) if found else None


def _token(pattern, message: str, group: int = 1) -> Optional[str]:
    found = pattern.search(message)
    return found.group(group) if found else None


def _mysql(log_type: str, message: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if log_type == "slowquery":
        seconds = _num(_MYSQL_QUERY_TIME, message)
        if seconds is not None:
            out["duration_ms"] = round(seconds * 1000.0, 3)
        lock = _num(_MYSQL_LOCK_TIME, message)
        if lock is not None:
            out["lock_wait_ms"] = round(lock * 1000.0, 3)
        for key, pattern in (("rows_sent", _MYSQL_ROWS_SENT), ("rows_examined", _MYSQL_ROWS_EXAMINED)):
            value = _num(pattern, message, int)
            if value is not None:
                out[key] = value
        out["category"] = "slow_query"
        return out
    if log_type == "general":
        command = _token(_MYSQL_GENERAL_CMD, message)
        if command in _MYSQL_GENERAL_COMMANDS:
            out["command"] = command
        out["category"] = "connection" if command in ("Connect", "Quit") else "statement"
        return out
    if log_type == "audit":
        # server_audit CSV: ts,serverhost,username,host,connectionid,queryid,operation,db,object,retcode
        # 사용자명/DB/객체명은 쓰지 않는다. operation 은 열거값만, retcode 는 마지막 열이 숫자일 때만.
        fields = message.split(",")
        out["category"] = "audit"
        if len(fields) >= 7:
            operation = fields[6].strip().upper()
            if operation in _MYSQL_AUDIT_OPERATIONS:
                out["operation"] = operation
            else:
                out["operation_recognized"] = False
        if len(fields) >= 10:
            tail = fields[-1].strip()
            if tail.isdigit():
                retcode = _finite(tail, int)
                if retcode is not None:
                    out["retcode"] = retcode
        if out.get("retcode") or out.get("operation") == "FAILED_CONNECT":
            out["category"] = "audit_failure"
        return out
    severity = _token(_MYSQL_SEVERITY, message)
    code = _token(_MYSQL_CODE, message)
    subsystem = _token(_MYSQL_SUBSYS, message)
    if severity:
        out["severity"] = severity.upper()
    if code:
        out["error_code"] = "MY-" + code
    if subsystem:
        out["subsystem"] = subsystem
    out["category"] = {"ERROR": "error", "Warning": "warning"}.get(
        severity, "note" if severity else "uncategorized")
    return out


def _postgresql(message: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    severity = _token(_PG_SEVERITY, message)
    if severity and severity.upper() in _PG_SEVERITIES:
        out["severity"] = severity.upper()
    duration = _num(_PG_DURATION, message)
    if duration is not None:
        out["duration_ms"] = duration
    if _PG_DEADLOCK.search(message):
        out["category"] = "deadlock"
    elif _PG_LOCK_WAIT.search(message):
        out["category"] = "lock_wait"
        out["lock_phase"] = _token(_PG_LOCK_WAIT, message)
    elif _PG_AUDIT.search(message):
        out["category"] = "audit"
        out["audit_class"] = _token(_PG_AUDIT, message)
    elif _PG_CONN_LIMIT.search(message):
        out["category"] = "connection_limit"
    elif duration is not None:
        out["category"] = "slow_query"
    elif _PG_AUTOVACUUM.search(message):
        out["category"] = "autovacuum"
    elif _PG_CHECKPOINT.search(message):
        out["category"] = "checkpoint"
    elif out.get("severity") in ("ERROR", "FATAL", "PANIC"):
        out["category"] = "error"
    elif out.get("severity") == "WARNING":
        out["category"] = "warning"
    else:
        out["category"] = "uncategorized"
    return out


def _sqlserver(log_type: str, message: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if log_type == "agent":
        outcome = (_token(_MSSQL_AGENT_OUTCOME, message) or "").lower()
        if outcome in _MSSQL_AGENT_OUTCOMES:
            out["outcome"] = outcome
        out["category"] = "agent_job_failure" if outcome == "failed" else "agent_job"
        return out
    severity = _num(_MSSQL_SEVERITY, message, int)
    code = _num(_MSSQL_ERROR, message, int)
    state = _num(_MSSQL_STATE, message, int)
    if severity is not None:
        out["severity_level"] = severity
    if code is not None:
        out["error_code"] = str(code)
    if state is not None:
        out["error_state"] = state
    if _MSSQL_LOGIN_FAIL.search(message):
        out["category"] = "auth_failure"
    elif (severity is not None and severity >= 16) or code is not None:
        out["category"] = "error"
    else:
        out["category"] = "uncategorized"
    return out


def _oracle(log_type: str, message: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    ora = _token(_ORA_CODE, message)
    tns = _token(_TNS_CODE, message)
    if ora:
        out["error_code"] = "ORA-" + ora
    if tns:
        out["error_code"] = "TNS-" + tns
    if ora or tns:
        out["category"] = "error"
    elif log_type == "listener":
        out["category"] = "listener"
    elif _ORA_LOGSWITCH.search(message):
        out["category"] = "log_switch"
    elif log_type == "audit":
        out["category"] = "audit"
    else:
        out["category"] = "uncategorized"
    return out


def _safe_json(text: str) -> Optional[Dict[str, Any]]:
    stripped = (text or "").strip()
    if not stripped.startswith("{"):
        return None
    try:
        value = json.loads(stripped)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    """JSON 객체만 파싱한다(배열/스칼라/깨진 입력은 None). 원문은 반환하지 않는다."""
    return _safe_json(text)


def parse_elasticache_record(message: str, log_type: Optional[str] = None) -> Dict[str, Any]:
    """공식 포맷(JSON/TEXT)만 파싱한다. 모양이 다르면 format='unknown' + identity 미확인.

    반환: {"format", "cache_cluster_id", "cache_node_id", "fields"}.
    cache_cluster_id 가 None 이면 호출자는 '귀속 불가'로 보고 해당 이벤트를 제외해야 한다.
    """
    message = message if isinstance(message, str) else ""
    record = _safe_json(message)
    if record is not None:
        cluster = record.get("CacheClusterId")
        node = record.get("CacheNodeId")
        cluster = cluster if isinstance(cluster, str) and _EC_ID_RE.match(cluster) else None
        node = str(node) if isinstance(node, (str, int)) and _EC_NODE_RE.match(str(node)) else None
        return {"format": "json", "cache_cluster_id": cluster, "cache_node_id": node,
                "fields": record}
    if log_type in (None, "slow-log"):
        # CSV: cluster,node,unix_ts,duration_us,command,ip:port,client_name
        fields = message.split(",")
        if len(fields) >= 5:
            cluster, node, timestamp, duration = (f.strip() for f in fields[:4])
            if (_EC_ID_RE.match(cluster) and _EC_NODE_RE.match(node)
                    and timestamp.isdigit() and duration.isdigit()):
                return {"format": "text", "cache_cluster_id": cluster, "cache_node_id": node,
                        "fields": {"Timestamp": timestamp, "Duration (us)": duration,
                                   "Command": fields[4]}}
        if log_type == "slow-log":
            return {"format": "unknown", "cache_cluster_id": None, "cache_node_id": None,
                    "fields": {}}
    matched = _EC_ENGINE_TEXT.match(message)
    if matched:
        return {
            "format": "text",
            "cache_cluster_id": matched.group("cluster"),
            "cache_node_id": matched.group("node"),
            "fields": {
                "Role": matched.group("role"),
                "LogLevel": _EC_LEVEL_CHARS.get(matched.group("level")),
            },
        }
    return {"format": "unknown", "cache_cluster_id": None, "cache_node_id": None, "fields": {}}


def _elasticache(log_type: str, message: str, parsed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    parsed = parsed if parsed is not None else parse_elasticache_record(message, log_type)
    payload = parsed.get("fields") or {}
    out: Dict[str, Any] = {"record_format": parsed.get("format", "unknown")}
    if log_type == "slow-log":
        duration_us = _finite(payload.get("Duration (us)"))
        if duration_us is not None:
            out["duration_ms"] = round(duration_us / 1000.0, 3)
        command = payload.get("Command")
        if isinstance(command, str):
            verb = command.strip().split(" ")[0].upper()[:32]
            if verb in _EC_COMMANDS:
                out["command"] = verb  # 인자는 버린다(ElastiCache 가 치환하더라도 신뢰하지 않는다)
            else:
                out["command_recognized"] = False
        out["category"] = "slow_command"
        return out
    level = payload.get("LogLevel")
    if isinstance(level, str) and level.upper() in _EC_LEVELS:
        out["severity"] = level.upper()
    elif level is not None:
        out["severity_recognized"] = False
    role = payload.get("Role")
    if isinstance(role, str) and role in _EC_ROLES:
        out["role"] = _EC_ROLES[role]
    if _EC_FAILOVER.search(message):
        out["category"] = "failover"
    elif _EC_OOM.search(message):
        out["category"] = "memory_pressure"
    elif out.get("severity") == "WARNING":
        out["category"] = "warning"
    else:
        out["category"] = "engine_event"
    return out


def _cloudtrail(message: str) -> Dict[str, Any]:
    record = _safe_json(message) or {}
    out: Dict[str, Any] = {"category": "control_plane"}
    source = record.get("eventSource")
    if source == _CT_EVENT_SOURCE:
        out["event_source"] = _CT_EVENT_SOURCE
    elif source is not None:
        out["event_source_recognized"] = False
    name = record.get("eventName")
    if isinstance(name, str) and name in _CT_EVENT_NAMES:
        out["event_name"] = name
    elif name is not None:
        out["event_name_recognized"] = False
    code = record.get("errorCode")
    if isinstance(code, str) and code in _CT_ERROR_CODES:
        out["error_code"] = code
        out["category"] = "control_plane_error"
    elif code is not None:
        out["error_code_recognized"] = False
        out["category"] = "control_plane_error"
    return out


def _generic(message: str) -> Dict[str, Any]:
    severity = _token(_GENERIC_SEVERITY, message)
    out: Dict[str, Any] = {"category": "uncategorized"}
    if severity:
        out["severity"] = severity.upper()
        out["category"] = "error" if out["severity"] in ("FATAL", "CRITICAL", "ERROR") else "info"
    return out


def engine_family(engine: Optional[str]) -> str:
    engine = (engine or "").lower()
    if "postgres" in engine:
        return "postgresql"
    if "mysql" in engine or "mariadb" in engine:
        return "mysql"
    if "sqlserver" in engine or engine.startswith("mssql"):
        return "sqlserver"
    if "oracle" in engine:
        return "oracle"
    if engine in ("valkey", "redis"):
        return "valkey"
    if engine == "dynamodb":
        return "dynamodb"
    return "unknown"


def classify(message: str, *, log_type: str, engine: Optional[str] = None,
             service: Optional[str] = None,
             elasticache_record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """원문을 닫힌 어휘/유한 숫자만의 진단으로 바꾼다. 원문은 반환하지 않는다."""
    message = message if isinstance(message, str) else ""
    family = engine_family(engine)
    if log_type == "cloudtrail":
        return _cloudtrail(message)
    if service == "elasticache" or family == "valkey":
        return _elasticache(log_type, message, elasticache_record)
    if family == "mysql" and log_type in _MYSQL_TYPES:
        return _mysql(log_type, message)
    if family == "postgresql" and log_type in _PG_TYPES:
        return _postgresql(message)
    if family == "sqlserver" and log_type in _MSSQL_TYPES:
        return _sqlserver(log_type, message)
    if family == "oracle" and log_type in _ORACLE_TYPES:
        return _oracle(log_type, message)
    return _generic(message)


def vocabulary_excerpt(diagnostic_record: Dict[str, Any]) -> Optional[str]:
    """이미 분류된 닫힌 어휘 필드만 재조립한 문자열. 원문 토큰은 들어갈 수 없다."""
    parts = [
        f"{field}={diagnostic_record[field]}"
        for field in _VOCAB_FIELDS
        if diagnostic_record.get(field) is not None
    ]
    return " ".join(parts) if parts else None


def _safe_ref(value: Any, pattern, label: str, ref: Dict[str, Any]) -> None:
    """모양이 검증된 식별자만 그대로 남기고, 아니면 해시만 남긴다."""
    if isinstance(value, (int,)) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and pattern.match(value):
        ref[label] = value
    elif value is None:
        ref[label] = None
    else:
        ref[label] = None
        ref[label + "_sha256_16"] = message_hash(str(value))
        ref.setdefault("shape_rejected", []).append(label)


def _safe_timestamp(value: Any) -> Optional[int]:
    number = _finite(value, int) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    if number is None or not (_REF_TS_MIN_MS <= number <= _REF_TS_MAX_MS):
        return None
    return number


def diagnostic(event: Dict[str, Any], *, log_group: str, log_type: str,
               engine: Optional[str], service: Optional[str],
               excerpt_mode: str = "structured_only",
               elasticache_record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """CloudWatch 이벤트 1건 → 결정적 진단 레코드(참조 + 분류 + 수치). 원문 본문은 미포함."""
    message = event.get("message") or ""
    ref: Dict[str, Any] = {}
    _safe_ref(log_group, _REF_GROUP_RE, "log_group", ref)
    _safe_ref(event.get("logStreamName"), _REF_STREAM_RE, "log_stream", ref)
    _safe_ref(event.get("eventId"), _REF_EVENT_ID_RE, "event_id", ref)
    ref["timestamp_ms"] = _safe_timestamp(event.get("timestamp"))
    ref["ingestion_time_ms"] = _safe_timestamp(event.get("ingestionTime"))
    record: Dict[str, Any] = {
        "ref": ref,
        "log_type": log_type,
        "message_sha256_16": message_hash(message),
        "message_bytes": len(message.encode("utf-8", "replace")),
    }
    record.update(classify(message, log_type=log_type, engine=engine, service=service,
                           elasticache_record=elasticache_record))
    if excerpt_mode == "fixed_vocabulary":
        excerpt = vocabulary_excerpt(record)
        if excerpt is not None:
            record["excerpt"] = excerpt
            record["excerpt_basis"] = "classified_fields_only_no_raw_text"
    return record


def summarize(diagnostics: List[Dict[str, Any]]) -> Dict[str, Any]:
    """진단 묶음의 결정적 요약(카테고리·에러코드 빈도, 수치 극값, 시간 범위)."""
    categories: Dict[str, int] = {}
    codes: Dict[str, int] = {}
    durations: List[float] = []
    timestamps: List[int] = []
    for item in diagnostics:
        category = item.get("category", "uncategorized")
        categories[category] = categories.get(category, 0) + 1
        code = item.get("error_code")
        if code:
            codes[code] = codes.get(code, 0) + 1
        if isinstance(item.get("duration_ms"), (int, float)):
            durations.append(float(item["duration_ms"]))
        stamp = (item.get("ref") or {}).get("timestamp_ms")
        if isinstance(stamp, int):
            timestamps.append(stamp)
    summary: Dict[str, Any] = {
        "by_category": dict(sorted(categories.items())),
        "by_error_code": dict(sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
    }
    if durations:
        summary["duration_ms"] = {
            "max": max(durations), "min": min(durations),
            "sum": round(sum(durations), 3), "samples": len(durations),
        }
    if timestamps:
        summary["first_event_ms"] = min(timestamps)
        summary["last_event_ms"] = max(timestamps)
    return summary
