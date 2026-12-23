"""test_completeness_native_redis.py — tools/redis_readonly_evidence.py 오프라인 검증.

AWS/DB/네트워크를 호출하지 않는다. redis 드라이버와 Secrets Manager 는 스텁이고,
소켓을 여는 경로는 전부 가짜 드라이버에서 끝난다(프로젝트 오프라인 러너가
socket.* 감사 훅으로 네트워크 시도를 거부한다).

검증 축
  1) 경계: 바인딩 필수, credential 결속, host 화이트리스트, TLS 강제/검증, 명령 allowlist,
     호출자 접속·명령·상한 인자 부재, 수집 중 대상 변경 차단
  2) 상태 구분: 드라이버 미설치=UNSUPPORTED, 권한거부=PERMISSION_DENIED, 부분실패=PARTIAL,
     타임아웃=TIMEOUT, 옵트인 미지정=OPT_IN_REQUIRED — "정상 0" 으로 바꾸지 않는다
  3) 값 보존: run_id/uptime/role/memory/maxmemory/evictions/섹션별 sampled_at,
     모르는 값은 None + unknown_fields
  4) CLIENT LIST: 기본 미실행, 예산 초과 시 미실행, 행/바이트 상한과 truncated 표시,
     IP/name/ACL username 비노출, 상한이 서버 비용을 줄인다고 주장하지 않음
  5) 게이트: 동시 수집 1건(BUSY), 재호출 최소 간격(COOLDOWN), 실패 후 정리
  6) 전송 호환: tools/diagnostic_observation.normalize_rows 통과 후에도 핵심 필드 생존
실행: python ../run_offline_file.py ai-agent/tests/test_completeness_native_redis.py
"""

import ast
import importlib.util
import inspect
import io
import json
import os
import re
import sys
import types
import unittest

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT = os.path.dirname(_HERE)
_TOOLS = os.path.join(_AGENT, "tools")
_MODULE_PATH = os.path.join(_TOOLS, "redis_readonly_evidence.py")
if _AGENT not in sys.path:
    sys.path.insert(0, _AGENT)

if "strands" not in sys.modules:   # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub


def _load_module(name="redis_readonly_evidence_under_test"):
    spec = importlib.util.spec_from_file_location(name, _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rre = _load_module()
from security.action_guard import GuardError   # noqa: E402  (실제 가드 예외 타입)

# 테스트 픽스처: 시크릿 ARN(참조)과 가짜 비밀번호/금지 키 값 — 실제 자격증명이 아니다.
REDIS_RO_ARN = "arn:aws:secretsmanager:ap-northeast-2:1:secret:redis-ro"
FAKE_REDIS_PW = "secret-value"
FORBIDDEN_P = "p"
FORBIDDEN_S = "s"


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class FakeConnection:
    """execute_command 수준 스텁. 응답/예외를 명령 단위로 고정하고 호출을 기록한다."""

    def __init__(self, replies=None, raises=None):
        self.replies = replies or {}
        self.raises = raises or {}
        self.commands = []
        self.close_calls = 0

    def execute_command(self, *argv):
        key = tuple(str(part).upper() for part in argv)
        self.commands.append(" ".join(key))
        if key in self.raises:
            raise self.raises[key]
        if key not in self.replies:
            raise AssertionError("unstubbed command: %s" % (key,))
        return self.replies[key]

    def close(self):
        self.close_calls += 1


class FakeDriver:
    def __init__(self, connection=None, error=None):
        self.connection = connection
        self.error = error
        self.kwargs = None
        self.calls = 0

    def Redis(self, **kwargs):      # noqa: N802  (redis-py 공개 이름과 동일)
        self.calls += 1
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return self.connection


class RedisTimeoutError(Exception):
    pass


class RedisConnectionError(Exception):
    pass


class NoPermissionError(Exception):
    pass


def info_text(pairs, header="Section"):
    lines = ["# " + header]
    for key, value in pairs:
        lines.append("%s:%s" % (key, value))
    return "\r\n".join(lines) + "\r\n"


SERVER_PAIRS = [("redis_version", "7.1.0"), ("valkey_version", "8.0.1"),
                ("redis_mode", "standalone"), ("run_id", "e3f1a9c4bd2077"),
                ("uptime_in_seconds", "86400"), ("uptime_in_days", "1"),
                ("process_id", "1"), ("server_time_usec", "1793000000000000"),
                ("io_threads_active", "0"), ("arch_bits", "64"),
                ("executable", "/usr/bin/valkey-server"), ("config_file", "/etc/x.conf")]
MEMORY_PAIRS = [("used_memory", "1000"), ("used_memory_rss", "1500"),
                ("used_memory_peak", "1800"), ("maxmemory", "2000"),
                ("maxmemory_policy", "allkeys-lru"), ("mem_fragmentation_ratio", "1.5"),
                ("mem_allocator", "jemalloc-5.3.0"), ("mem_clients_normal", "128")]
CLIENTS_PAIRS = [("connected_clients", "10"), ("blocked_clients", "1"),
                 ("maxclients", "65000"), ("tracking_clients", "0"),
                 ("client_recent_max_input_buffer", "20480"),
                 ("client_recent_max_output_buffer", "0")]
REPLICATION_PAIRS = [("role", "master"), ("connected_slaves", "2"),
                     ("master_failover_state", "no-failover"),
                     ("master_repl_offset", "999"),
                     ("slave0", "ip=10.0.0.1,port=6379,state=online,offset=990,lag=1"),
                     ("slave1", "ip=10.0.0.2,port=6379,state=online,offset=980,lag=3"),
                     ("repl_backlog_size", "1048576")]
STATS_PAIRS = [("total_connections_received", "500"), ("total_commands_processed", "90000"),
               ("instantaneous_ops_per_sec", "12"), ("expired_keys", "7"),
               ("evicted_keys", "5"), ("keyspace_hits", "100"), ("keyspace_misses", "20"),
               ("rejected_connections", "0"), ("latest_fork_usec", "1200"),
               ("total_error_replies", "3")]

PERSISTENCE_PAIRS = [("loading", "0"), ("async_loading", "0"),
                     ("rdb_bgsave_in_progress", "1"),
                     ("rdb_last_bgsave_status", "ok"),
                     ("rdb_last_save_time", "1760000000"),
                     ("rdb_changes_since_last_save", "4210"),
                     ("rdb_last_bgsave_time_sec", "3"),
                     ("rdb_last_cow_size", "2097152"),
                     ("aof_enabled", "0"), ("aof_rewrite_in_progress", "0"),
                     ("aof_rewrite_scheduled", "0"),
                     ("aof_last_bgrewrite_status", "ok"),
                     ("aof_last_write_status", "ok"),
                     ("aof_last_cow_size", "0"),
                     ("current_fork_perc", "42.50"),
                     ("current_cow_size", "1048576"),
                     ("current_cow_peak", "1572864"),
                     ("current_cow_size_age", "2"),
                     ("current_save_keys_processed", "1200"),
                     ("current_save_keys_total", "3000"),
                     ("total_forks", "88")]

HEALTHY_REPLIES = {
    ("INFO", "SERVER"): info_text(SERVER_PAIRS, "Server"),
    ("INFO", "MEMORY"): info_text(MEMORY_PAIRS, "Memory"),
    ("INFO", "CLIENTS"): info_text(CLIENTS_PAIRS, "Clients"),
    ("INFO", "REPLICATION"): info_text(REPLICATION_PAIRS, "Replication"),
    ("INFO", "STATS"): info_text(STATS_PAIRS, "Stats"),
    ("INFO", "PERSISTENCE"): info_text(PERSISTENCE_PAIRS, "Persistence"),
    ("ROLE",): ["master", 999, [["10.0.0.1", "6379", "990"], ["10.0.0.2", "6379", "980"]]],
}


def client_line(client_id=4, **over):
    fields = {"id": client_id, "addr": "10.1.2.3:51234", "laddr": "10.0.0.5:6379",
              "fd": 8, "name": "payments-worker-7", "age": 120, "idle": 3, "flags": "N",
              "db": 0, "sub": 0, "psub": 0, "ssub": 0, "multi": -1, "watch": 0,
              "qbuf": 26, "qbuf-free": 20448, "argv-mem": 10, "multi-mem": 0,
              "tot-net-in": 4096, "tot-net-out": 8192, "rbs": 1024, "rbp": 0,
              "obl": 0, "oll": 0, "omem": 2048, "tot-mem": 20512, "events": "r",
              "cmd": "client|list", "user": "default", "redir": -1, "resp": 2,
              "lib-name": "redis-py", "lib-ver": "5.0.1"}
    fields.update(over)
    return " ".join("%s=%s" % (key, value) for key, value in fields.items())


class Base(unittest.TestCase):
    """공통 스텁. 실제 verify_connected_host(가드)는 패치하지 않고 그대로 쓴다."""

    maxDiff = None

    def setUp(self):
        self._saved = {name: getattr(rre, name) for name in
                       ("current_target", "resolve_credential", "_load_driver",
                        "_fetch_secret", "_monotonic")}
        self._saved_env = {}
        for var in ("AIOPS_REDIS_ALLOW_PLAINTEXT", "AIOPS_REDIS_CA_BUNDLE",
                    "AIOPS_REDIS_CLIENT_LIST_MAX_CLIENTS"):
            self._saved_env[var] = os.environ.pop(var, None)
        self.addCleanup(self._restore)
        rre._reset_rate_gate()
        self.clock = Clock()
        rre._monotonic = self.clock
        self.target = {"db_identifier": "prod-valkey-1", "engine": "valkey",
                       "grade": "gold", "incident_id": "inc-1"}
        self.config_engine = "redis"
        self.cred = {"secret_arn": REDIS_RO_ARN,
                     "db_identifier": "prod-valkey-1",
                     "endpoints": ["prod-valkey-1.cache.example.internal"]}
        self.secret = {"host": "prod-valkey-1.cache.example.internal", "port": 6379,
                       "username": "diag_readonly", "password": FAKE_REDIS_PW}
        self.resolve_calls = []
        self.secret_calls = []
        self.connection = FakeConnection(dict(HEALTHY_REPLIES))
        self.driver = FakeDriver(self.connection)
        self.target_sequence = None
        rre.current_target = self._current_target
        rre.resolve_credential = self._resolve_credential
        rre._load_driver = lambda: self.driver
        rre._fetch_secret = self._fetch_secret

    def _restore(self):
        for name, value in self._saved.items():
            setattr(rre, name, value)
        for var, value in self._saved_env.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
        rre._reset_rate_gate()

    def _current_target(self):
        if self.target_sequence:
            return self.target_sequence.pop(0)
        return dict(self.target) if self.target else None

    def _resolve_credential(self, engine, role, db_identifier=None):
        self.resolve_calls.append((engine, role, db_identifier))
        if role != "readonly":
            raise AssertionError("readonly 외 역할을 요청했다: %s" % role)
        if engine != self.config_engine:
            raise GuardError("ENGINE_MISMATCH", "engine mismatch", db_identifier=db_identifier)
        return dict(self.cred)

    def _fetch_secret(self, secret_arn):
        self.secret_calls.append(secret_arn)
        return dict(self.secret)

    def runtime(self):
        return rre.get_redis_runtime_evidence()

    def clients(self, allow=True):
        return rre.get_redis_client_evidence(allow_client_list=allow)


class TestStaticContract(Base):
    def test_module_imports_no_driver_at_module_level(self):
        tree = ast.parse(io.open(_MODULE_PATH, encoding="utf-8").read())
        top = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top.add(node.module.split(".")[0])
        self.assertNotIn("redis", top)
        self.assertNotIn("boto3", top)
        self.assertIn("security", top)
        self.assertIn("strands", top)

    def test_tool_signatures_have_no_connection_or_command_arguments(self):
        runtime_sig = inspect.signature(rre.get_redis_runtime_evidence)
        self.assertEqual(list(runtime_sig.parameters), [])
        client_sig = inspect.signature(rre.get_redis_client_evidence)
        self.assertEqual(list(client_sig.parameters), ["allow_client_list"])
        self.assertIs(client_sig.parameters["allow_client_list"].default, False)
        forbidden = ("host", "port", "password", "user", "username", "tls", "ssl",
                     "command", "cmd", "sql", "query", "timeout", "limit", "rows",
                     "section", "args")
        for name in list(runtime_sig.parameters) + list(client_sig.parameters):
            for token in forbidden:
                self.assertNotIn(token, name)

    def test_command_allowlist_is_exactly_the_reviewed_set(self):
        self.assertEqual(rre._ALLOWED_COMMANDS, {
            ("INFO", "SERVER"), ("INFO", "MEMORY"), ("INFO", "CLIENTS"),
            ("INFO", "REPLICATION"), ("INFO", "STATS"), ("INFO", "PERSISTENCE"),
            ("ROLE",), ("CLIENT", "LIST")})

    def test_execute_refuses_non_allowlisted_commands(self):
        connection = FakeConnection({})
        for argv in (("SCAN", "0"), ("KEYS", "*"), ("MONITOR",), ("SLOWLOG", "GET"),
                     ("CONFIG", "GET"), ("CLIENT", "KILL"), ("DEBUG", "SLEEP"),
                     ("LATENCY", "LATEST"), ("ACL", "LOG"), ("INFO", "KEYSPACE"),
                     ("FLUSHALL",), ("COMMANDLOG", "GET")):
            with self.subTest(command=argv):
                with self.assertRaises(rre._EvidenceError) as ctx:
                    rre._execute(connection, *argv)
                self.assertEqual(ctx.exception.status, "BLOCKED")
                self.assertEqual(ctx.exception.reason_code, "COMMAND_NOT_ALLOWLISTED")
        self.assertEqual(connection.commands, [])

    def test_client_field_map_excludes_identity_fields(self):
        for dropped in ("addr", "laddr", "name", "user", "lib-name", "lib-ver"):
            self.assertNotIn(dropped, rre._CLIENT_FIELDS)
        self.assertIn("id", rre._CLIENT_FIELDS)
        self.assertIn("flags", rre._CLIENT_FIELDS)

    def test_cost_note_does_not_claim_client_cap_limits_server_work(self):
        note = rre.CLIENT_LIST_COST_NOTE
        self.assertIn("O(N)", note)
        self.assertIn("서버 비용은 줄이지 못한다", note)
        self.assertFalse(rre._limits({"client_cap_limits_server_cost": False})
                         ["client_cap_limits_server_cost"])


class TestBoundaries(Base):
    def test_no_bound_target_blocks_before_any_connection(self):
        self.target = None
        for name, result in (("runtime", self.runtime()), ("clients", self.clients())):
            with self.subTest(tool=name):
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["reason_code"], "NO_BOUND_TARGET")
                self.assertEqual(result["rows"], [])
        self.assertEqual(self.driver.calls, 0)
        self.assertEqual(self.secret_calls, [])

    def test_non_redis_bound_engine_is_refused(self):
        self.target = {"db_identifier": "prod-pg-1", "engine": "postgresql"}
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "BOUND_TARGET_NOT_REDIS_FAMILY")
        self.assertEqual(self.driver.calls, 0)

    def test_unknown_target_guard_error_is_surfaced_not_swallowed(self):
        def deny(engine, role, db_identifier=None):
            raise GuardError("UNKNOWN_TARGET", "not in targets", db_identifier=db_identifier)
        rre.resolve_credential = deny
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "UNKNOWN_TARGET")
        self.assertEqual(self.driver.calls, 0)
        self.assertEqual(self.secret_calls, [])

    def test_engine_label_alias_retry_is_module_local_and_bounded(self):
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertTrue(result["target"]["engine_declared_at_bind"])
        self.assertEqual([call[0] for call in self.resolve_calls], ["valkey", "redis"])
        self.assertEqual(result["target"]["engine_label_resolved_from_config"], "redis")

    def test_all_engine_labels_mismatch_blocks(self):
        self.config_engine = "memcached"
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "ENGINE_MISMATCH")
        self.assertEqual([call[0] for call in self.resolve_calls],
                         ["valkey", "redis", "elasticache", "elasticache_redis"])
        self.assertEqual(self.driver.calls, 0)

    def test_missing_driver_reports_unsupported_before_secret_fetch(self):
        rre._load_driver = lambda: None
        result = self.runtime()
        self.assertEqual(result["status"], "UNSUPPORTED")
        self.assertEqual(result["reason_code"], "OPTIONAL_DEPENDENCY_UNAVAILABLE")
        self.assertFalse(result["implemented"])
        self.assertEqual(result["detail"]["required_dependency"], "redis>=5.0.0")
        self.assertEqual(self.secret_calls, [])
        self.assertEqual(result["rows"], [])

    def test_real_driver_absence_is_reported_not_faked(self):
        rre._load_driver = self._saved["_load_driver"]
        try:
            import redis   # noqa: F401
            self.skipTest("이 환경에 redis 드라이버가 설치되어 있어 미설치 경로를 볼 수 없다")
        except ImportError:
            pass
        result = self.runtime()
        self.assertEqual(result["status"], "UNSUPPORTED")
        self.assertEqual(result["reason_code"], "OPTIONAL_DEPENDENCY_UNAVAILABLE")

    def test_secret_host_outside_target_endpoints_is_blocked(self):
        self.secret["host"] = "attacker-cache.example.net"
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "HOST_MISMATCH")
        self.assertEqual(self.driver.calls, 0)

    def test_invalid_secret_host_and_port_are_refused(self):
        cases = [({"host": "bad host;rm -rf"}, "SECRET_HOST_INVALID"),
                 ({"host": ""}, "SECRET_HOST_INVALID"),
                 ({"host": 1234}, "SECRET_HOST_INVALID"),
                 ({"port": 0}, "SECRET_PORT_INVALID"),
                 ({"port": 99999}, "SECRET_PORT_INVALID"),
                 ({"port": "six"}, "SECRET_PORT_INVALID"),
                 ({"port": True}, "SECRET_PORT_INVALID")]
        for patch, expected in cases:
            with self.subTest(patch=patch):
                rre._reset_rate_gate()
                self.secret = {"host": "prod-valkey-1.cache.example.internal", "port": 6379}
                self.secret.update(patch)
                result = self.runtime()
                self.assertIn(result["status"], ("INVALID_INPUT", "BLOCKED"))
                self.assertEqual(result["reason_code"], expected)
                self.assertEqual(self.driver.calls, 0)

    def test_tls_is_enabled_with_certificate_verification_by_default(self):
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertTrue(self.driver.kwargs["ssl"])
        self.assertEqual(self.driver.kwargs["ssl_cert_reqs"], "required")
        self.assertTrue(self.driver.kwargs["ssl_check_hostname"])
        self.assertEqual(self.driver.kwargs["socket_connect_timeout"], rre.CONNECT_TIMEOUT_SEC)
        self.assertEqual(self.driver.kwargs["socket_timeout"], rre.SOCKET_TIMEOUT_SEC)
        self.assertFalse(self.driver.kwargs["retry_on_timeout"])
        self.assertEqual(result["target"]["tls"],
                         {"enabled": True, "certificate_verification": True,
                          "hostname_check": True, "ca_bundle_configured": False})

    def test_plaintext_secret_is_blocked_unless_operator_allows_it(self):
        self.secret["tls"] = False
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TLS_REQUIRED")
        self.assertEqual(self.driver.calls, 0)
        rre._reset_rate_gate()
        os.environ["AIOPS_REDIS_ALLOW_PLAINTEXT"] = "true"
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertNotIn("ssl", self.driver.kwargs)
        self.assertFalse(result["target"]["tls"]["certificate_verification"])

    def test_secret_cannot_disable_certificate_verification(self):
        for value in ("none", "NONE", "optional", ""):
            with self.subTest(value=value):
                rre._reset_rate_gate()
                self.secret = {"host": "prod-valkey-1.cache.example.internal",
                               "port": 6379, "ssl_cert_reqs": value}
                result = self.runtime()
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["reason_code"], "TLS_VERIFICATION_DISABLED_REQUEST")
                self.assertEqual(self.driver.calls, 0)

    def test_missing_ca_bundle_file_blocks_instead_of_silently_trusting(self):
        os.environ["AIOPS_REDIS_CA_BUNDLE"] = os.path.join(_HERE, "no-such-ca-bundle.pem")
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TLS_CA_BUNDLE_MISSING")
        self.assertEqual(self.driver.calls, 0)

    def test_connection_failure_is_classified_without_leaking_text(self):
        self.driver = FakeDriver(error=RedisConnectionError(
            "Error connecting to prod-valkey-1.cache.example.internal:6379 as diag_readonly"))
        result = self.runtime()
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason_code"], "CONNECTION_FAILED")
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("diag_readonly", blob)
        self.assertNotIn("cache.example.internal:6379", blob)

    def test_target_change_during_collection_discards_evidence(self):
        bound = dict(self.target)
        self.target_sequence = [bound, {"db_identifier": "other-valkey", "engine": "valkey"}]
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TARGET_CHANGED_DURING_COLLECTION")
        self.assertEqual(result["rows"], [])
        self.assertEqual(self.connection.close_calls, 1)


class TestRuntimeEvidence(Base):
    def test_healthy_snapshot_preserves_the_fields_cloudwatch_cannot_give(self):
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertIsNone(result["reason_code"])
        self.assertTrue(result["implemented"])
        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        self.assertEqual(row["run_id"], "e3f1a9c4bd2077")
        self.assertEqual(row["uptime_seconds"], 86400)
        self.assertEqual(row["node_role"], "master")
        self.assertEqual(row["node_role_from_role_command"], "master")
        self.assertTrue(row["node_role_sources_agree"])
        self.assertEqual(row["engine_version"], "8.0.1")
        self.assertEqual(row["server_mode"], "standalone")
        self.assertEqual(row["used_memory_bytes"], 1000)
        self.assertEqual(row["maxmemory_bytes"], 2000)
        self.assertEqual(row["maxmemory_policy"], "allkeys-lru")
        self.assertEqual(row["maxmemory_semantics"], "LIMIT_CONFIGURED")
        self.assertEqual(row["memory_used_ratio"], 0.5)
        self.assertEqual(row["memory_fragmentation_ratio"], 1.5)
        self.assertEqual(row["evicted_keys_total"], 5)
        self.assertEqual(row["expired_keys_total"], 7)
        self.assertEqual(row["keyspace_hits_total"], 100)
        self.assertEqual(row["connected_clients"], 10)
        self.assertEqual(row["blocked_clients"], 1)
        self.assertEqual(row["connected_replicas_reported"], 2)
        self.assertEqual(row["master_repl_offset"], 999)
        self.assertEqual(row["replica_rows_in_sample"], 2)
        self.assertEqual(row["replica_lines_seen"], 2)
        self.assertFalse(row["replica_sample_truncated"])
        self.assertEqual(row["replica_lag_seconds_max_in_sample"], 3)
        self.assertTrue(row["server_time_utc"].startswith("2026-"))
        self.assertEqual(result["observed_at"], row["server_time_utc"])

    def test_commands_are_only_the_allowlisted_reads(self):
        self.runtime()
        self.assertEqual(self.connection.commands,
                         ["INFO SERVER", "INFO MEMORY", "INFO CLIENTS",
                          "INFO REPLICATION", "INFO STATS", "INFO PERSISTENCE",
                          "ROLE"])
        self.assertEqual(self.connection.close_calls, 1)

    def test_resolve_credential_is_the_only_credential_source(self):
        self.runtime()
        self.assertEqual(self.resolve_calls[-1], ("redis", "readonly", "prod-valkey-1"))
        self.assertEqual(self.secret_calls, [self.cred["secret_arn"]])

    def test_every_section_records_its_own_sample_time_and_status(self):
        result = self.runtime()
        for name in ("server", "memory", "clients", "replication", "stats",
                     "persistence", "role_command"):
            with self.subTest(section=name):
                self.assertEqual(result["sections"][name]["status"], "OK")
                self.assertIsNotNone(result["sections"][name]["sampled_at"])
                self.assertEqual(result["source_status"][name]["status"], "OK")
        self.assertTrue(result["sections"]["role_command"]["optional"])
        self.assertFalse(result["observation"]["atomic_snapshot"])
        self.assertEqual(set(result["observation"]["sampled_at_by_section"]),
                         set(result["sections"]))

    def test_replica_rows_keep_relationship_numbers_and_drop_addresses(self):
        result = self.runtime()
        self.assertEqual(len(result["replicas"]), 2)
        first = result["replicas"][0]
        self.assertEqual(first["replica_index"], 0)
        self.assertEqual(first["state"], "online")
        self.assertEqual(first["offset"], 990)
        self.assertEqual(first["lag_seconds"], 1)
        self.assertFalse(first["address_disclosed"])
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("10.0.0.1", blob)
        self.assertNotIn("10.0.0.2", blob)
        self.assertNotIn("6379", json.dumps(result["replicas"]))

    def test_role_command_reports_offsets_without_replica_addresses(self):
        result = self.runtime()
        role = result["role_command"]
        self.assertEqual(role["role"], "master")
        self.assertEqual(role["replica_count"], 2)
        self.assertTrue(role["replica_count_received"])
        self.assertEqual(role["master_offset"], 999)
        self.assertEqual(role["replica_offsets"], [990, 980])
        self.assertFalse(role["address_disclosed"])

    def test_partial_section_failure_is_partial_not_ok_and_keeps_the_rest(self):
        self.connection.raises[("INFO", "MEMORY")] = RedisTimeoutError("Timeout reading")
        result = self.runtime()
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["reason_code"], "SOME_SECTIONS_FAILED")
        self.assertEqual(result["sections"]["memory"]["status"], "TIMEOUT")
        self.assertEqual(result["sections"]["memory"]["reason_code"], "COMMAND_TIMEOUT")
        self.assertEqual(result["sections"]["server"]["status"], "OK")
        row = result["rows"][0]
        self.assertEqual(row["run_id"], "e3f1a9c4bd2077")
        self.assertIsNone(row["used_memory_bytes"])
        self.assertIsNone(row["maxmemory_bytes"])
        self.assertIsNone(row["memory_used_ratio"])
        self.assertIsNone(row["maxmemory_semantics"])
        self.assertEqual(row["section_status"]["memory"], "TIMEOUT")

    def test_privilege_refusal_on_every_section_is_permission_denied_not_empty_ok(self):
        for name in ("SERVER", "MEMORY", "CLIENTS", "REPLICATION", "STATS",
                     "PERSISTENCE"):
            self.connection.raises[("INFO", name)] = NoPermissionError(
                "NOPERM User diag_readonly has no permissions to run the 'info' command")
        self.connection.raises[("ROLE",)] = NoPermissionError("NOPERM no permissions")
        result = self.runtime()
        self.assertEqual(result["status"], "PERMISSION_DENIED")
        self.assertEqual(result["reason_code"], "ALL_SECTIONS_REFUSED_PRIVILEGE")
        self.assertEqual(result["rows"][0]["run_id"], None)
        self.assertEqual(result["sections"]["server"]["reason_code"],
                         "SERVER_REFUSED_PRIVILEGE")
        self.assertEqual(result["sections"]["server"]["server_reason_prefix"], "NOPERM")
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("diag_readonly", blob)
        self.assertNotIn("no permissions", blob)

    def test_unsupported_command_on_deployment_is_not_reported_as_zero(self):
        for name in ("SERVER", "MEMORY", "CLIENTS", "REPLICATION", "STATS",
                     "PERSISTENCE"):
            self.connection.raises[("INFO", name)] = Exception(
                "ERR unknown command 'INFO', with args beginning with:")
        self.connection.raises[("ROLE",)] = Exception("ERR unknown command 'ROLE'")
        result = self.runtime()
        self.assertEqual(result["status"], "UNSUPPORTED")
        self.assertEqual(result["reason_code"], "ALL_SECTIONS_UNSUPPORTED")

    def test_optional_role_failure_degrades_to_partial_not_ok(self):
        self.connection.raises[("ROLE",)] = Exception("ERR something odd")
        result = self.runtime()
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["reason_code"], "OPTIONAL_SECTION_DEGRADED")
        self.assertIsNone(result["rows"][0]["node_role_from_role_command"])
        self.assertIsNone(result["rows"][0]["node_role_sources_agree"])
        self.assertEqual(result["source_status"]["role_command"]["status"], "ERROR")


class TestValueFidelity(Base):
    def test_unparsable_values_become_none_with_unknown_fields_not_zero(self):
        pairs = [("run_id", "e3f1a9c4bd2077"), ("uptime_in_seconds", "not-a-number"),
                 ("redis_version", "7.1.0"), ("process_id", "1.5"),
                 ("arch_bits", "-64"), ("io_threads_active", "")]
        self.connection.replies[("INFO", "SERVER")] = info_text(pairs, "Server")
        result = self.runtime()
        row = result["rows"][0]
        self.assertIsNone(row["uptime_seconds"])
        self.assertIsNone(row["process_id"])
        self.assertEqual(row["run_id"], "e3f1a9c4bd2077")
        reasons = {item["field"]: item["reason_code"] for item in result["unknown_fields"]}
        self.assertEqual(reasons["uptime_in_seconds"], "VALUE_NOT_INTEGER")
        self.assertEqual(reasons["process_id"], "VALUE_NOT_INTEGER")
        self.assertEqual(reasons["arch_bits"], "VALUE_NEGATIVE_NOT_PLAUSIBLE")
        self.assertEqual(reasons["io_threads_active"], "VALUE_EMPTY")
        self.assertEqual(result["sections"]["server"]["status"], "PARTIAL")
        self.assertEqual(result["sections"]["server"]["reason_code"],
                         "REQUIRED_FIELD_MISSING_OR_MALFORMED")
        self.assertEqual(result["status"], "PARTIAL")

    def test_coerce_rejects_bools_and_fractional_integers(self):
        unknowns = []
        self.assertIsNone(rre._coerce("count", True, "f", unknowns))
        self.assertIsNone(rre._coerce("int", False, "f", unknowns))
        self.assertIsNone(rre._coerce("count", "1.9", "f", unknowns))
        self.assertIsNone(rre._coerce("int", "-1.0", "f", unknowns))
        self.assertIsNone(rre._coerce("count", "1e3", "f", unknowns))
        self.assertEqual([item["reason_code"] for item in unknowns],
                         ["VALUE_TYPE_UNEXPECTED", "VALUE_TYPE_UNEXPECTED",
                          "VALUE_NOT_INTEGER", "VALUE_NOT_INTEGER", "VALUE_NOT_INTEGER"])

    def test_count_rejects_negative_but_int_keeps_engine_sentinels(self):
        unknowns = []
        self.assertIsNone(rre._coerce("count", "-1", "evicted_keys", unknowns))
        self.assertEqual(unknowns[-1]["reason_code"], "VALUE_NEGATIVE_NOT_PLAUSIBLE")
        self.assertEqual(rre._coerce("int", "-1", "master_last_io_seconds_ago", unknowns), -1)
        self.assertEqual(rre._coerce("int", "-1", "second_repl_offset", unknowns), -1)

    def test_oversized_and_malicious_values_are_bounded(self):
        pairs = [("run_id", "A" * 600), ("uptime_in_seconds", "9" * 200),
                 ("redis_version", "7.1.0; DROP TABLE x"),
                 ("maxmemory_policy", "allkeys-lru\r\nINJECTED:1")]
        self.connection.replies[("INFO", "SERVER")] = info_text(pairs, "Server")
        result = self.runtime()
        reasons = [item["reason_code"] for item in result["unknown_fields"]]
        self.assertIn("VALUE_TRUNCATED", reasons)
        self.assertIn("VALUE_NOT_TOKEN", reasons)
        self.assertIsNone(result["rows"][0]["engine_version"])
        self.assertIsNone(result["rows"][0]["uptime_seconds"])
        self.assertNotIn("DROP TABLE", json.dumps(result, ensure_ascii=False))

    def test_unknown_info_fields_are_counted_not_echoed(self):
        pairs = list(SERVER_PAIRS) + [("secret_backdoor", "hunter2"),
                                      ("a" * 200, "x"), ("bad key!", "y")]
        self.connection.replies[("INFO", "SERVER")] = info_text(pairs, "Server")
        result = self.runtime()
        self.assertEqual(result["sections"]["server"]["status"], "OK")
        self.assertEqual(result["sections"]["server"]["fields_ignored_not_allowlisted"], 5)
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("hunter2", blob)
        self.assertNotIn("secret_backdoor", blob)

    def test_zero_is_kept_as_a_measured_zero(self):
        pairs = [(key, "0" if key in ("evicted_keys", "keyspace_hits", "keyspace_misses")
                  else value) for key, value in STATS_PAIRS]
        self.connection.replies[("INFO", "STATS")] = info_text(pairs, "Stats")
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["rows"][0]["evicted_keys_total"], 0)
        self.assertEqual(result["rows"][0]["keyspace_hits_total"], 0)
        self.assertEqual(result["sections"]["stats"]["status"], "OK")

    def test_maxmemory_zero_is_reported_as_no_limit_not_unknown(self):
        pairs = [(key, "0" if key == "maxmemory" else value) for key, value in MEMORY_PAIRS]
        self.connection.replies[("INFO", "MEMORY")] = info_text(pairs, "Memory")
        result = self.runtime()
        row = result["rows"][0]
        self.assertEqual(row["maxmemory_bytes"], 0)
        self.assertEqual(row["maxmemory_semantics"], "NO_LIMIT_CONFIGURED")
        self.assertIsNone(row["memory_used_ratio"])

    def test_replica_sample_is_capped_and_named_as_sample_max(self):
        pairs = [("role", "master"), ("connected_slaves", "40"),
                 ("master_repl_offset", "999")]
        pairs += [("slave%d" % index,
                   "ip=10.0.0.%d,port=6379,state=online,offset=900,lag=%d"
                   % (index + 1, index))
                  for index in range(40)]
        self.connection.replies[("INFO", "REPLICATION")] = info_text(pairs, "Replication")
        result = self.runtime()
        section = result["sections"]["replication"]
        self.assertEqual(section["status"], "TRUNCATED")
        self.assertTrue(section["replica_sample_truncated"])
        self.assertEqual(section["replica_lines_seen"], 40)
        self.assertEqual(section["replica_rows_kept"], rre.MAX_REPLICAS)
        row = result["rows"][0]
        self.assertEqual(row["replica_rows_in_sample"], rre.MAX_REPLICAS)
        self.assertEqual(row["replica_lines_seen"], 40)
        self.assertTrue(row["replica_sample_truncated"])
        self.assertEqual(row["replica_lag_seconds_max_in_sample"], rre.MAX_REPLICAS - 1)
        self.assertIn("in_sample", "".join(key for key in row if "lag" in key))
        self.assertEqual(result["status"], "TRUNCATED")

    def test_info_line_cap_marks_section_truncated(self):
        pairs = list(SERVER_PAIRS) + [("pad_%d" % index, index)
                                      for index in range(rre.MAX_INFO_LINES + 10)]
        self.connection.replies[("INFO", "SERVER")] = info_text(pairs, "Server")
        result = self.runtime()
        self.assertTrue(result["sections"]["server"]["reply_truncated"])
        self.assertEqual(result["sections"]["server"]["status"], "TRUNCATED")
        self.assertIn(result["status"], ("TRUNCATED", "PARTIAL"))


class TestSectionStatusRegressions(Base):
    """리드가 지적한 결함에 대한 회귀 고정 — 예전 구현은 모두 OK 로 통과시켰다."""

    def test_empty_info_reply_is_no_data_not_ok(self):
        self.connection.replies[("INFO", "MEMORY")] = "# Memory\r\n"
        result = self.runtime()
        self.assertEqual(result["sections"]["memory"]["status"], "NO_DATA")
        self.assertEqual(result["sections"]["memory"]["reason_code"], "EMPTY_REPLY")
        self.assertEqual(result["sections"]["memory"]["fields_seen"], 0)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIsNone(result["rows"][0]["used_memory_bytes"])

    def test_all_sections_empty_is_no_data_not_ok(self):
        for name in ("SERVER", "MEMORY", "CLIENTS", "REPLICATION", "STATS",
                     "PERSISTENCE"):
            self.connection.replies[("INFO", name)] = ""
        self.connection.replies[("ROLE",)] = []
        result = self.runtime()
        self.assertEqual(result["status"], "NO_DATA")
        self.assertEqual(result["reason_code"], "ALL_SECTION_REPLIES_EMPTY")

    def test_required_field_absent_promotes_section_to_partial(self):
        pairs = [(key, value) for key, value in MEMORY_PAIRS if key != "maxmemory"]
        self.connection.replies[("INFO", "MEMORY")] = info_text(pairs, "Memory")
        result = self.runtime()
        section = result["sections"]["memory"]
        self.assertEqual(section["status"], "PARTIAL")
        self.assertEqual(section["reason_code"], "REQUIRED_FIELD_MISSING_OR_MALFORMED")
        self.assertEqual(section["required_fields_missing"], ["maxmemory"])
        self.assertEqual(result["status"], "PARTIAL")

    def test_required_field_malformed_promotes_section_to_partial(self):
        pairs = [(key, "garbage" if key == "used_memory" else value)
                 for key, value in MEMORY_PAIRS]
        self.connection.replies[("INFO", "MEMORY")] = info_text(pairs, "Memory")
        result = self.runtime()
        self.assertEqual(result["sections"]["memory"]["status"], "PARTIAL")
        self.assertEqual(result["sections"]["memory"]["required_fields_missing"],
                         ["used_memory"])

    def test_optional_field_absence_does_not_degrade_the_section(self):
        pairs = [("used_memory", "1000"), ("maxmemory", "2000"),
                 ("maxmemory_policy", "noeviction")]
        self.connection.replies[("INFO", "MEMORY")] = info_text(pairs, "Memory")
        result = self.runtime()
        section = result["sections"]["memory"]
        self.assertEqual(section["status"], "OK")
        self.assertEqual(section["required_fields_missing"], [])
        self.assertGreater(section["optional_fields_absent"], 0)
        self.assertEqual(result["status"], "OK")
        self.assertIsNone(result["rows"][0]["used_memory_rss_bytes"])

    def test_duplicate_fields_in_reply_promote_section_to_partial(self):
        pairs = list(MEMORY_PAIRS) + [("used_memory", "999999")]
        self.connection.replies[("INFO", "MEMORY")] = info_text(pairs, "Memory")
        result = self.runtime()
        section = result["sections"]["memory"]
        self.assertEqual(section["duplicate_fields"], 1)
        self.assertEqual(section["status"], "PARTIAL")
        self.assertEqual(section["reason_code"], "DUPLICATE_FIELDS_IN_REPLY")
        self.assertEqual(result["rows"][0]["used_memory_bytes"], 1000)
        self.assertEqual(result["status"], "PARTIAL")

    def test_role_master_without_peer_array_does_not_claim_zero_replicas(self):
        self.connection.replies[("ROLE",)] = ["master"]
        result = self.runtime()
        role = result["role_command"]
        self.assertEqual(role["role"], "master")
        self.assertIsNone(role["replica_count"])
        self.assertFalse(role["replica_count_received"])
        reasons = {item["field"]: item["reason_code"] for item in result["unknown_fields"]}
        self.assertEqual(reasons["role_command_replicas"], "REPLICA_ARRAY_NOT_RECEIVED")

    def test_role_replica_reply_keeps_link_state_without_master_address(self):
        self.connection.replies[("ROLE",)] = ["slave", "10.0.0.9", 6379, "connected", 990]
        result = self.runtime()
        role = result["role_command"]
        self.assertEqual(role["role"], "slave")
        self.assertEqual(role["link_state"], "connected")
        self.assertEqual(role["master_offset"], 990)
        self.assertNotIn("10.0.0.9", json.dumps(result, ensure_ascii=False))

    def test_role_unexpected_reply_is_no_data_not_fabricated(self):
        self.connection.replies[("ROLE",)] = "master"
        result = self.runtime()
        self.assertEqual(result["sections"]["role_command"]["status"], "NO_DATA")
        self.assertEqual(result["sections"]["role_command"]["reason_code"],
                         "ROLE_REPLY_UNEXPECTED")
        self.assertIsNone(result["role_command"])
        self.assertEqual(result["status"], "PARTIAL")

    def test_info_reply_of_unexpected_type_is_an_error_section(self):
        self.connection.replies[("INFO", "STATS")] = 12345
        result = self.runtime()
        self.assertEqual(result["sections"]["stats"]["status"], "ERROR")
        self.assertEqual(result["sections"]["stats"]["reason_code"],
                         "INFO_REPLY_TYPE_UNEXPECTED")
        self.assertEqual(result["status"], "PARTIAL")

    def test_dict_shaped_info_reply_is_accepted(self):
        self.connection.replies[("INFO", "CLIENTS")] = dict(CLIENTS_PAIRS)
        result = self.runtime()
        self.assertEqual(result["sections"]["clients"]["status"], "OK")
        self.assertEqual(result["rows"][0]["connected_clients"], 10)


class TestTargetBinding(Base):
    def test_bound_target_without_engine_is_flagged_not_silently_trusted(self):
        self.target = {"db_identifier": "prod-valkey-1"}
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertFalse(result["target"]["engine_declared_at_bind"])
        self.assertEqual(result["target"]["engine_label_resolved_from_config"], "redis")
        self.assertEqual([call[0] for call in self.resolve_calls], ["redis"])

    def test_bound_target_snapshot_is_immune_to_mutation_of_the_guard_dict(self):
        live = {"db_identifier": "prod-valkey-1", "engine": "valkey", "nested": {"a": 1}}
        rre.current_target = lambda: live
        snapshot, declared = rre._bound_target()
        self.assertTrue(declared)
        live["nested"]["a"] = 2
        live["db_identifier"] = "other"
        self.assertEqual(snapshot["nested"]["a"], 1)
        self.assertEqual(snapshot["db_identifier"], "prod-valkey-1")

    def test_engine_drift_during_collection_is_detected(self):
        bound = {"db_identifier": "prod-valkey-1", "engine": "valkey"}
        drifted = {"db_identifier": "prod-valkey-1", "engine": "postgresql"}
        self.target_sequence = [bound, drifted]
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TARGET_CHANGED_DURING_COLLECTION")
        self.assertEqual(result["rows"], [])

    def test_target_identity_check_compares_identifier_and_engine(self):
        bound = {"db_identifier": "x", "engine": "valkey"}
        rre.current_target = lambda: {"db_identifier": "x", "engine": "VALKEY"}
        self.assertTrue(rre._target_identity_unchanged(bound))
        rre.current_target = lambda: {"db_identifier": "x", "engine": "redis"}
        self.assertFalse(rre._target_identity_unchanged(bound))
        rre.current_target = lambda: {"db_identifier": "y", "engine": "valkey"}
        self.assertFalse(rre._target_identity_unchanged(bound))
        rre.current_target = lambda: None
        self.assertFalse(rre._target_identity_unchanged(bound))

    def test_unbinding_during_collection_is_blocked(self):
        self.target_sequence = [dict(self.target), None]
        result = self.runtime()
        self.assertEqual(result["reason_code"], "TARGET_CHANGED_DURING_COLLECTION")


class ClientBase(Base):
    def setUp(self):
        super().setUp()
        self.client_lines = [client_line(client_id=index + 1) for index in range(3)]
        self.connection.replies[("CLIENT", "LIST")] = "\n".join(self.client_lines)


class TestClientEvidenceOptIn(ClientBase):
    def test_default_call_does_not_run_client_list(self):
        result = rre.get_redis_client_evidence()
        self.assertEqual(result["status"], "OPT_IN_REQUIRED")
        self.assertEqual(result["reason_code"], "CLIENT_LIST_NOT_OPTED_IN")
        self.assertTrue(result["implemented"])
        self.assertEqual(result["opt_in_parameter"], "allow_client_list")
        self.assertEqual(result["rows"], [])
        self.assertIsNone(result["aggregates"])
        self.assertEqual(self.connection.commands, [])
        self.assertEqual(self.driver.calls, 0)
        self.assertEqual(self.secret_calls, [])

    def test_adapter_style_explicit_false_also_returns_opt_in_required(self):
        for value in (False, None, 0, "true", 1, "yes"):
            with self.subTest(value=value):
                rre._reset_rate_gate()
                result = rre.get_redis_client_evidence(allow_client_list=value)
                self.assertEqual(result["status"], "OPT_IN_REQUIRED")
                self.assertEqual(self.connection.commands, [])

    def test_opt_in_runs_only_info_clients_and_client_list(self):
        result = self.clients()
        self.assertEqual(result["status"], "OK")
        self.assertEqual(self.connection.commands, ["INFO CLIENTS", "CLIENT LIST"])
        self.assertEqual(result["budget"]["decision"], "ALLOWED_WITHIN_BUDGET")
        self.assertEqual(result["budget"]["observed_connected_clients"], 10)
        self.assertEqual(len(result["rows"]), 3)
        self.assertEqual(self.connection.close_calls, 1)

    def test_rows_keep_numeric_relationship_fields_only(self):
        result = self.clients()
        row = result["rows"][0]
        self.assertEqual(row["client_id"], 1)
        self.assertEqual(row["age_seconds"], 120)
        self.assertEqual(row["idle_seconds"], 3)
        self.assertEqual(row["output_memory_bytes"], 2048)
        self.assertEqual(row["tot_mem_bytes"], 20512)
        self.assertEqual(row["flags"], "N")
        self.assertEqual(row["events"], "r")
        self.assertEqual(row["last_command_name"], "client|list")
        self.assertEqual(row["tracking_redirect_client_id"], -1)
        self.assertEqual(row["multi_commands"], -1)
        for dropped in ("addr", "laddr", "name", "user", "lib_name", "lib-name"):
            self.assertNotIn(dropped, row)
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("10.1.2.3", blob)
        self.assertNotIn("payments-worker-7", blob)
        self.assertNotIn("default", blob)
        self.assertNotIn("51234", blob)
        self.assertEqual(result["excluded_fields"],
                         list(rre._CLIENT_DROPPED_FIELDS))

    def test_aggregates_are_scoped_to_the_received_reply(self):
        result = self.clients()
        aggregates = result["aggregates"]
        self.assertEqual(aggregates["rows_scanned"], 3)
        self.assertEqual(aggregates["scope"], "SCANNED_REPLY_LINES_ONLY")
        self.assertEqual(aggregates["output_memory_bytes_sum"], 2048 * 3)
        self.assertEqual(aggregates["output_memory_bytes_max"], 2048)
        self.assertEqual(aggregates["oldest_age_seconds"], 120)
        self.assertEqual(result["aggregate_scope"], "RECEIVED_REPLY_ONLY_NOT_SERVER_TOTAL")
        self.assertEqual(result["count_semantics"], "RECEIVED_REPLY_ONLY_NOT_SERVER_TOTAL")

    def test_budget_refuses_client_list_on_large_nodes(self):
        pairs = [(key, "4000" if key == "connected_clients" else value)
                 for key, value in CLIENTS_PAIRS]
        self.connection.replies[("INFO", "CLIENTS")] = info_text(pairs, "Clients")
        result = self.clients()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "CLIENT_COUNT_BUDGET_EXCEEDED")
        self.assertEqual(result["budget"]["decision"], "REFUSED_OVER_BUDGET")
        self.assertEqual(result["budget"]["observed_connected_clients"], 4000)
        self.assertEqual(self.connection.commands, ["INFO CLIENTS"])
        self.assertEqual(result["rows"], [])
        self.assertIsNone(result["aggregates"])

    def test_unknown_client_count_refuses_instead_of_assuming_zero(self):
        self.connection.replies[("INFO", "CLIENTS")] = info_text(
            [("blocked_clients", "1")], "Clients")
        result = self.clients()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"],
                         "CLIENT_COUNT_UNKNOWN_BUDGET_NOT_VERIFIABLE")
        self.assertEqual(result["budget"]["decision"], "REFUSED_UNKNOWN_CLIENT_COUNT")
        self.assertIsNone(result["budget"]["observed_connected_clients"])
        self.assertEqual(self.connection.commands, ["INFO CLIENTS"])

    def test_negative_client_count_is_not_treated_as_within_budget(self):
        pairs = [(key, "-5" if key == "connected_clients" else value)
                 for key, value in CLIENTS_PAIRS]
        self.connection.replies[("INFO", "CLIENTS")] = info_text(pairs, "Clients")
        result = self.clients()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"],
                         "CLIENT_COUNT_UNKNOWN_BUDGET_NOT_VERIFIABLE")
        self.assertEqual(result["budget"]["decision"], "REFUSED_UNKNOWN_CLIENT_COUNT")
        self.assertEqual(self.connection.commands, ["INFO CLIENTS"])

    def test_privilege_refusal_on_info_clients_is_not_blocked_as_unknown(self):
        self.connection.raises[("INFO", "CLIENTS")] = NoPermissionError(
            "NOPERM this user has no permissions to run the 'info' command")
        result = self.clients()
        self.assertEqual(result["status"], "PERMISSION_DENIED")
        self.assertEqual(result["reason_code"],
                         "CLIENT_COUNT_UNKNOWN_BUDGET_NOT_VERIFIABLE")
        self.assertEqual(self.connection.commands, ["INFO CLIENTS"])

    def test_client_list_privilege_refusal_is_reported(self):
        self.connection.raises[("CLIENT", "LIST")] = NoPermissionError(
            "NOPERM no permissions to run the 'client|list' command")
        result = self.clients()
        self.assertEqual(result["status"], "PERMISSION_DENIED")
        self.assertEqual(result["reason_code"], "SERVER_REFUSED_PRIVILEGE")
        self.assertEqual(result["rows"], [])
        self.assertIsNone(result["aggregates"])
        self.assertEqual(result["sections"]["client_list"]["server_reason_prefix"], "NOPERM")

    def test_env_budget_override_is_clamped_to_the_hard_maximum(self):
        os.environ["AIOPS_REDIS_CLIENT_LIST_MAX_CLIENTS"] = "900000"
        result = self.clients()
        self.assertEqual(result["budget"]["max_connected_clients"],
                         rre.CLIENT_COUNT_BUDGET_HARD_MAX)
        self.assertEqual(result["budget"]["env_note"], "ENV_VALUE_CLAMPED_TO_HARD_MAX")

    def test_invalid_env_budget_falls_back_to_the_default(self):
        for value in ("abc", "0", "-1"):
            with self.subTest(value=value):
                rre._reset_rate_gate()
                os.environ["AIOPS_REDIS_CLIENT_LIST_MAX_CLIENTS"] = value
                result = self.clients()
                self.assertEqual(result["budget"]["max_connected_clients"],
                                 rre.CLIENT_COUNT_BUDGET_DEFAULT)
                self.assertEqual(result["budget"]["env_note"],
                                 "INVALID_ENV_VALUE_DEFAULT_APPLIED")

    def test_row_cap_truncates_output_and_says_so(self):
        count = rre.MAX_CLIENT_ROWS + 1
        self.connection.replies[("CLIENT", "LIST")] = "\n".join(
            client_line(client_id=index + 1, omem=index) for index in range(count))
        result = self.clients()
        self.assertEqual(len(result["rows"]), rre.MAX_CLIENT_ROWS)
        section = result["sections"]["client_list"]
        self.assertTrue(section["truncated"])
        self.assertEqual(section["rows_scanned_before_row_cap"], count)
        self.assertEqual(section["rows_returned"], rre.MAX_CLIENT_ROWS)
        self.assertEqual(result["status"], "TRUNCATED")
        self.assertEqual(result["reason_code"], "OUTPUT_CAPPED")
        self.assertEqual(result["aggregates"]["rows_scanned"], count)
        self.assertEqual(result["aggregates"]["output_memory_bytes_max"], count - 1)

    def test_reply_byte_cap_is_applied_before_parsing(self):
        line = client_line()
        repeat = (rre.MAX_CLIENT_REPLY_BYTES // len(line)) + 50
        self.connection.replies[("CLIENT", "LIST")] = "\n".join([line] * repeat)
        result = self.clients()
        section = result["sections"]["client_list"]
        self.assertTrue(section["byte_cap_applied"])
        self.assertTrue(section["truncated"])
        self.assertEqual(result["status"], "TRUNCATED")

    def test_malformed_client_lines_are_counted_not_echoed(self):
        self.connection.replies[("CLIENT", "LIST")] = "\n".join([
            client_line(client_id=1),
            "id=notanumber age=abc flags=!!! events=zz cmd=DROP%20TABLE omem=-5",
            "", "no-equals-sign-here"])
        result = self.clients()
        self.assertEqual(len(result["rows"]), 2)
        bad = result["rows"][1]
        self.assertIsNone(bad["client_id"])
        self.assertIsNone(bad["age_seconds"])
        self.assertIsNone(bad["flags"])
        self.assertIsNone(bad["events"])
        self.assertIsNone(bad["output_memory_bytes"])
        self.assertEqual(bad["last_command_name"], "other")
        self.assertEqual(result["aggregates"]["rows_with_unparsable_fields"], 1)
        self.assertNotIn("DROP", json.dumps(result, ensure_ascii=False))

    def test_client_list_reply_of_unexpected_type_is_an_error(self):
        self.connection.replies[("CLIENT", "LIST")] = 42
        result = self.clients()
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason_code"], "CLIENT_LIST_REPLY_TYPE_UNEXPECTED")
        self.assertEqual(result["rows"], [])

    def test_limits_do_not_claim_the_client_cap_reduces_server_cost(self):
        result = self.clients()
        limits = result["limits"]
        self.assertFalse(limits["client_cap_limits_server_cost"])
        self.assertEqual(limits["min_interval_seconds"], rre.CLIENT_MIN_INTERVAL_SEC)
        self.assertEqual(limits["max_client_rows_returned"], rre.MAX_CLIENT_ROWS)
        self.assertIn("서버 비용은 줄이지 못한다", result["cost_note"])

    def test_degraded_info_clients_section_prevents_a_plain_ok(self):
        pairs = list(CLIENTS_PAIRS) + [("connected_clients", "10")]
        self.connection.replies[("INFO", "CLIENTS")] = info_text(pairs, "Clients")
        result = self.clients()
        self.assertEqual(result["sections"]["clients"]["status"], "PARTIAL")
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["reason_code"], "CHILD_SECTION_DEGRADED")
        self.assertEqual(len(result["rows"]), 3)

    def test_metric_label_policy_warns_against_high_cardinality_labels(self):
        result = self.clients()
        self.assertEqual(result["metric_label_policy"], "EVIDENCE_PAYLOAD_NOT_AMP_LABELS")
        self.assertIn("라벨로 승격하지 않는다", result["metric_label_note"])


class TestGatesAndTimeBounds(ClientBase):
    def test_repeated_runtime_calls_are_rate_limited_with_retry_after(self):
        first = self.runtime()
        self.assertEqual(first["status"], "OK")
        second = self.runtime()
        self.assertEqual(second["status"], "COOLDOWN")
        self.assertEqual(second["reason_code"], "MIN_INTERVAL_NOT_ELAPSED")
        self.assertEqual(second["detail"]["min_interval_seconds"],
                         rre.RUNTIME_MIN_INTERVAL_SEC)
        self.assertEqual(second["detail"]["retry_after_seconds"],
                         rre.RUNTIME_MIN_INTERVAL_SEC)
        self.assertEqual(second["rows"], [])
        self.assertEqual(self.driver.calls, 1)
        self.clock.advance(rre.RUNTIME_MIN_INTERVAL_SEC)
        self.assertEqual(self.runtime()["status"], "OK")
        self.assertEqual(self.driver.calls, 2)

    def test_client_list_recall_interval_is_much_longer_than_runtime(self):
        self.assertEqual(self.clients()["status"], "OK")
        self.clock.advance(rre.RUNTIME_MIN_INTERVAL_SEC)
        again = self.clients()
        self.assertEqual(again["status"], "COOLDOWN")
        self.assertIsNone(again["aggregates"])
        self.assertIsNone(again["budget"])
        self.assertIn("서버 비용은 줄이지 못한다", again["cost_note"])
        self.clock.advance(rre.CLIENT_MIN_INTERVAL_SEC)
        self.assertEqual(self.clients()["status"], "OK")

    def test_concurrent_collection_is_refused_as_busy(self):
        results = []

        def reenter(*argv):
            if argv[:2] == ("INFO", "server"):
                results.append(rre.get_redis_runtime_evidence())
                results.append(rre.get_redis_client_evidence(allow_client_list=True))
            return HEALTHY_REPLIES[tuple(str(part).upper() for part in argv)]

        self.connection.execute_command = reenter
        outer = self.runtime()
        self.assertEqual(outer["status"], "OK")
        self.assertEqual(len(results), 2)
        for inner in results:
            self.assertEqual(inner["status"], "BUSY")
            self.assertEqual(inner["reason_code"], "COLLECTION_ALREADY_IN_FLIGHT")
            self.assertEqual(inner["detail"]["max_concurrent_collections"], 1)
        self.assertEqual(self.driver.calls, 1)

    def test_gate_is_released_after_a_failure_so_the_next_call_can_run(self):
        self.driver = FakeDriver(error=RedisConnectionError("Error connecting"))
        self.assertEqual(self.runtime()["status"], "ERROR")
        self.clock.advance(rre.RUNTIME_MIN_INTERVAL_SEC)
        self.driver = FakeDriver(self.connection)
        self.assertEqual(self.runtime()["status"], "OK")

    def test_gate_is_released_even_when_a_section_raises(self):
        self.connection.raises[("INFO", "SERVER")] = RedisTimeoutError("Timeout")
        self.assertEqual(self.runtime()["status"], "PARTIAL")
        self.clock.advance(rre.RUNTIME_MIN_INTERVAL_SEC)
        self.connection = FakeConnection(dict(HEALTHY_REPLIES))
        self.driver = FakeDriver(self.connection)
        self.assertEqual(self.runtime()["status"], "OK")

    def test_connection_is_closed_on_every_path(self):
        cases = ("ok", "section_error")
        for case in cases:
            with self.subTest(case=case):
                rre._reset_rate_gate()
                self.connection = FakeConnection(dict(HEALTHY_REPLIES))
                if case == "section_error":
                    self.connection.raises[("INFO", "STATS")] = Exception("ERR boom")
                self.driver = FakeDriver(self.connection)
                self.runtime()
                self.assertEqual(self.connection.close_calls, 1)

    def test_admission_deadline_stops_issuing_further_commands(self):
        slow = {"count": 0}
        replies = dict(HEALTHY_REPLIES)

        def crawl(*argv):
            slow["count"] += 1
            self.clock.advance(rre.ADMISSION_DEADLINE_SEC / 2.0)
            return replies[tuple(str(part).upper() for part in argv)]

        self.connection.execute_command = crawl
        result = self.runtime()
        self.assertEqual(slow["count"], 2)
        self.assertEqual(result["sections"]["server"]["status"], "OK")
        self.assertEqual(result["sections"]["clients"]["status"], "TIMEOUT")
        self.assertEqual(result["sections"]["clients"]["reason_code"],
                         "ADMISSION_DEADLINE_EXCEEDED")
        self.assertEqual(result["sections"]["role_command"]["reason_code"],
                         "ADMISSION_DEADLINE_EXCEEDED")
        self.assertEqual(result["status"], "PARTIAL")

    def test_admission_deadline_is_checked_before_client_list_too(self):
        def crawl(*argv):
            self.clock.advance(rre.ADMISSION_DEADLINE_SEC + 1.0)
            return self.connection.replies[tuple(str(part).upper() for part in argv)]

        self.connection.execute_command = crawl
        result = self.clients()
        self.assertEqual(result["sections"]["clients"]["status"], "OK")
        self.assertEqual(result["sections"]["client_list"]["status"], "TIMEOUT")
        self.assertEqual(result["sections"]["client_list"]["reason_code"],
                         "ADMISSION_DEADLINE_EXCEEDED")
        self.assertEqual(result["budget"]["decision"], "REFUSED_ADMISSION_DEADLINE")
        self.assertEqual(result["status"], "TIMEOUT")
        self.assertEqual(result["rows"], [])

    def test_admission_deadline_is_documented_as_soft_not_a_wall_clock_guarantee(self):
        limits = self.runtime()["limits"]
        self.assertTrue(limits["admission_deadline_is_soft"])
        self.assertFalse(limits["wall_clock_bound_guaranteed"])
        self.assertEqual(limits["admission_deadline_seconds"], rre.ADMISSION_DEADLINE_SEC)
        self.assertEqual(limits["connect_timeout_seconds"], rre.CONNECT_TIMEOUT_SEC)
        self.assertEqual(limits["socket_timeout_seconds"], rre.SOCKET_TIMEOUT_SEC)
        self.assertEqual(limits["sm_api_connect_timeout_seconds"],
                         rre.SECRETS_CONNECT_TIMEOUT_SEC)
        self.assertEqual(limits["sm_api_read_timeout_seconds"],
                         rre.SECRETS_READ_TIMEOUT_SEC)
        self.assertEqual(limits["sm_api_max_attempts"], 1)
        self.assertIn("벽시계 시간을 보장하지 않는다", limits["time_bound_note"])
        self.assertFalse(limits["caller_supplied_connection_fields"])
        self.assertFalse(limits["caller_supplied_commands"])
        self.assertEqual(limits["allowlisted_commands"],
                         sorted(["INFO SERVER", "INFO MEMORY", "INFO CLIENTS",
                                 "INFO REPLICATION", "INFO STATS", "INFO PERSISTENCE",
                                 "ROLE", "CLIENT LIST"]))

    def test_driver_that_rejects_timeout_arguments_is_refused(self):
        self.driver = FakeDriver(error=TypeError("unexpected keyword 'socket_timeout'"))
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TIMEOUT_CONFIGURATION_REJECTED_BY_DRIVER")

    def test_timeouts_not_actually_applied_by_the_driver_is_refused(self):
        self.connection.connection_kwargs = {"socket_timeout": None,
                                             "socket_connect_timeout": None}
        result = self.runtime()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "TIMEOUT_CONFIGURATION_NOT_APPLIED")
        self.assertEqual(self.connection.close_calls, 1)
        self.assertEqual(self.connection.commands, [])

    def test_applied_timeouts_are_reported_as_verified(self):
        self.connection.connection_kwargs = {
            "socket_timeout": rre.SOCKET_TIMEOUT_SEC,
            "socket_connect_timeout": rre.CONNECT_TIMEOUT_SEC}
        result = self.runtime()
        self.assertEqual(result["status"], "OK")
        self.assertTrue(result["target"]["endpoint"]["timeout_configuration_verified"])

    def test_unverifiable_timeout_configuration_is_reported_as_unknown(self):
        result = self.runtime()
        self.assertIsNone(result["target"]["endpoint"]["timeout_configuration_verified"])


class TestTransportContract(ClientBase):
    """어댑터를 거치지 않고 직접 등록되는 경우에도 공통 수집 계약을 스스로 만족한다."""

    def _results(self):
        out = [("runtime_ok", self.runtime())]
        rre._reset_rate_gate()
        out.append(("client_opt_in", self.clients()))
        rre._reset_rate_gate()
        out.append(("client_default", rre.get_redis_client_evidence()))
        rre._reset_rate_gate()
        self.target = None
        out.append(("blocked", self.runtime()))
        return out

    def test_every_result_is_strict_json_serializable(self):
        for name, result in self._results():
            with self.subTest(case=name):
                json.dumps(result, ensure_ascii=False, allow_nan=False)
                self.assertFalse(result["output"]["json_strict_allow_nan"])
                self.assertLessEqual(result["output"]["payload_bytes"],
                                     rre.MAX_RESULT_BYTES)

    def test_every_result_has_the_minimum_contract_keys(self):
        for name, result in self._results():
            with self.subTest(case=name):
                for key in ("status", "reason_code", "implemented", "rows", "observed_at",
                            "limits", "observation", "output", "tool", "commands_executed"):
                    self.assertIn(key, result)
                self.assertIsInstance(result["rows"], list)
                self.assertIsInstance(result["commands_executed"], list)
                self.assertIn(result["status"], rre._TRANSPORT_STATUSES)

    def test_no_result_exposes_raw_exception_command_key_or_password_fields(self):
        forbidden = re.compile(
            r"password|passwd|secret|credential|authorization|connection_string|dsn|"
            r"private_key|sql_text|query_text|statement_text|bind_values|exception|traceback",
            re.I)

        def walk(node, path):
            if isinstance(node, dict):
                for key, value in node.items():
                    self.assertIsNone(forbidden.search(key),
                                      "금지 키 %s (%s)" % (key, path))
                    walk(value, path + "." + key)
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    walk(item, "%s[%d]" % (path, index))

        for name, result in self._results():
            with self.subTest(case=name):
                walk(result, name)
                blob = json.dumps(result, ensure_ascii=False)
                self.assertNotIn("secret-value", blob)
                self.assertNotIn(self.cred["secret_arn"], blob)

    def test_forbidden_keys_are_dropped_by_the_serializer(self):
        info = {"nonfinite_sanitized": 0, "nonserializable_dropped": 0,
                "forbidden_keys_dropped": 0, "depth_truncated": 0}
        cleaned = rre._json_safe(
            {"keep": 1, "password": FORBIDDEN_P, "db_secret": FORBIDDEN_S, "connection_string": "c",
             "nested": {"private_key": "k", "ok": 2}}, info)
        self.assertEqual(cleaned, {"keep": 1, "nested": {"ok": 2}})
        self.assertEqual(info["forbidden_keys_dropped"], 4)

    def test_non_finite_and_huge_values_are_sanitized_not_zeroed(self):
        info = {"nonfinite_sanitized": 0, "nonserializable_dropped": 0,
                "forbidden_keys_dropped": 0, "depth_truncated": 0}
        cleaned = rre._json_safe(
            {"nan": float("nan"), "inf": float("inf"), "big": 10 ** 200,
             "obj": object(), "ok": 1.25}, info)
        self.assertIsNone(cleaned["nan"])
        self.assertIsNone(cleaned["inf"])
        self.assertIsNone(cleaned["big"])
        self.assertIsNone(cleaned["obj"])
        self.assertEqual(cleaned["ok"], 1.25)
        self.assertEqual(info["nonfinite_sanitized"], 2)
        self.assertEqual(info["nonserializable_dropped"], 2)

    def test_non_finite_values_demote_an_ok_result_to_partial(self):
        result = rre._finalize({"status": "OK", "reason_code": None, "rows": [],
                                "metrics": {"memory": {"ratio": float("nan")}}})
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["reason_code"], "OUTPUT_VALUES_NOT_SERIALIZABLE")
        self.assertEqual(result["output"]["nonfinite_sanitized"], 1)

    def test_total_byte_cap_covers_nested_details_and_demotes_status(self):
        result = rre._finalize({
            "status": "OK", "reason_code": None,
            "rows": [{"filler": "x" * 2000} for _ in range(60)],
            "unknown_fields": [{"field": "f%d" % index, "reason_code": "VALUE_EMPTY"}
                               for index in range(500)],
            "sections": {"server": {"status": "OK", "reason_code": None,
                                    "sampled_at": "t", "pad": "y" * 5000}},
            "metrics": {"big": "z" * 20000}})
        self.assertLessEqual(result["output"]["payload_bytes"], rre.MAX_RESULT_BYTES)
        self.assertTrue(result["output"]["truncated"])
        self.assertTrue(result["output"]["shed_fields"])
        self.assertEqual(result["status"], "TRUNCATED")
        self.assertEqual(result["reason_code"], "OUTPUT_BYTE_CAP_APPLIED")
        json.dumps(result, allow_nan=False)

    def test_oversized_client_payload_stays_inside_the_byte_cap(self):
        self.connection.replies[("CLIENT", "LIST")] = "\n".join(
            client_line(client_id=index + 1, name="n" * 200)
            for index in range(rre.MAX_CLIENT_ROWS))
        result = self.clients()
        self.assertLessEqual(result["output"]["payload_bytes"], rre.MAX_RESULT_BYTES)
        json.dumps(result, ensure_ascii=False, allow_nan=False)

    def test_child_section_failure_is_visible_in_source_status(self):
        self.connection.raises[("INFO", "STATS")] = RedisTimeoutError("Timeout")
        result = self.runtime()
        self.assertEqual(result["source_status"]["stats"]["status"], "TIMEOUT")
        self.assertEqual(result["source_status"]["server"]["status"], "OK")
        self.assertTrue(result["source_status"]["role_command"]["optional"])


class TestDiagnosticObservationCompatibility(ClientBase):
    """tools/diagnostic_observation.py 와 어댑터를 통과한 뒤에도 사실이 보존되는지."""

    def setUp(self):
        super().setUp()
        from tools import diagnostic_observation
        self.obs = diagnostic_observation

    def test_normalize_rows_keeps_the_snapshot_row_and_reports_ok(self):
        normalized = self.obs.normalize_rows(self.runtime(), "rows",
                                             "tools.redis_readonly_evidence")
        self.assertEqual(normalized["status"], "OK")
        self.assertEqual(normalized["observation"]["source_status"], "OK")
        self.assertEqual(len(normalized["rows"]), 1)
        row = normalized["rows"][0]
        self.assertEqual(row["run_id"], "e3f1a9c4bd2077")
        self.assertEqual(row["maxmemory_bytes"], 2000)
        self.assertEqual(row["evicted_keys_total"], 5)
        self.assertEqual(row["node_role"], "master")

    def test_degraded_status_survives_the_transport_as_not_ok(self):
        self.connection.raises[("INFO", "MEMORY")] = RedisTimeoutError("Timeout")
        normalized = self.obs.normalize_rows(self.runtime(), "rows", "redis")
        self.assertEqual(normalized["status"], "PARTIAL")
        self.assertIsNone(normalized["count"])
        self.assertIsNone(normalized["complete_input_count"])
        self.assertEqual(normalized["input_completeness"], "UNKNOWN")

    def test_opt_in_required_is_a_known_transport_status(self):
        normalized = self.obs.normalize_rows(rre.get_redis_client_evidence(), "rows",
                                             "redis")
        self.assertEqual(normalized["status"], "OPT_IN_REQUIRED")
        self.assertEqual(normalized["rows"], [])
        self.assertIsNone(normalized["count"])

    def test_statuses_are_all_inside_the_transport_known_set(self):
        self.assertTrue(rre._TRANSPORT_STATUSES.issubset(
            self.obs._OK | self.obs._BAD))

    def test_transport_does_not_redact_any_metric_key_we_emit(self):
        for name, result in (("runtime", self.runtime()),
                             ("clients", (rre._reset_rate_gate(), self.clients())[1])):
            with self.subTest(case=name):
                safe_rows, _info = self.obs.safe_payload(result["rows"])
                for original, kept in zip(result["rows"], safe_rows):
                    self.assertEqual(set(original), set(kept),
                                     "전송 계층이 지운 키: %s"
                                     % sorted(set(original) - set(kept)))

    def test_no_emitted_key_is_redacted_by_the_transport_filter(self):
        """결과 키 이름이 전송 계층의 비밀 후보 패턴에 걸리면 사실이 조용히 사라진다."""
        private = self.obs._PRIVATE_KEY
        safe = self.obs._SAFE_IDENTIFIER

        def walk(node, path, bad):
            if isinstance(node, dict):
                for key, value in node.items():
                    if private.search(key) and not safe.fullmatch(key):
                        bad.append(path + "." + key)
                    walk(value, path + "." + key, bad)
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    walk(item, "%s[%d]" % (path, index), bad)
            return bad

        cases = [("runtime", self.runtime())]
        rre._reset_rate_gate()
        cases.append(("clients", self.clients()))
        rre._reset_rate_gate()
        cases.append(("opt_in_required", rre.get_redis_client_evidence()))
        for name, result in cases:
            with self.subTest(case=name):
                self.assertEqual(walk(result, name, []), [])


class TestAdapterIntegration(unittest.TestCase):
    """리드의 tools/diagnostic_adapters.py 경로에서 본 모듈이 계약대로 동작하는지."""

    def setUp(self):
        import security.action_guard as guard
        from tools import diagnostic_adapters
        import tools.redis_readonly_evidence as live
        self.guard = guard
        self.adapters = diagnostic_adapters
        self.live = live
        self._saved_guard = guard.current_target
        self._saved = {name: getattr(live, name) for name in
                       ("current_target", "resolve_credential", "_load_driver",
                        "_fetch_secret", "_monotonic")}
        self.addCleanup(self._restore)
        live._reset_rate_gate()
        self.clock = Clock()
        live._monotonic = self.clock
        self.target = {"db_identifier": "prod-valkey-1", "engine": "valkey"}
        guard.current_target = lambda: dict(self.target) if self.target else None
        live.current_target = guard.current_target
        live.resolve_credential = lambda engine, role, db_identifier=None: {
            "secret_arn": REDIS_RO_ARN,
            "db_identifier": "prod-valkey-1",
            "endpoints": ["prod-valkey-1.cache.example.internal"]}
        live._fetch_secret = lambda arn: {
            "host": "prod-valkey-1.cache.example.internal", "port": 6379}
        self.connection = FakeConnection(dict(HEALTHY_REPLIES))
        self.connection.replies[("CLIENT", "LIST")] = client_line()
        live._load_driver = lambda: FakeDriver(self.connection)

    def _restore(self):
        self.guard.current_target = self._saved_guard
        for name, value in self._saved.items():
            setattr(self.live, name, value)
        self.live._reset_rate_gate()

    def _tools(self):
        return self.adapters.get_diagnostic_tools("valkey", "prod-valkey-1")

    def test_memory_info_route_returns_rows_status_and_observed_at(self):
        out = self._tools().get_memory_info()
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["source"], "tools.redis_readonly_evidence."
                                        "get_redis_runtime_evidence")
        self.assertEqual(len(out["rows"]), 1)
        self.assertEqual(out["rows"][0]["run_id"], "e3f1a9c4bd2077")
        self.assertIsNotNone(out["observed_at"])
        self.assertIsNone(out["count"])
        self.assertEqual(out["count_semantics"], "NOT_A_COUNT_METRIC")

    def test_replication_status_route_uses_the_same_snapshot_tool(self):
        out = self._tools().get_replication_status()
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["rows"][0]["node_role"], "master")
        self.assertEqual(out["rows"][0]["replica_rows_in_sample"], 2)
        self.assertIsNone(out["count"])

    def test_client_list_route_returns_opt_in_required_without_silent_enable(self):
        out = self._tools().get_client_list()
        self.assertEqual(out["status"], "OPT_IN_REQUIRED")
        self.assertEqual(out["rows"], [])
        self.assertEqual(self.connection.commands, [])

    def test_unbound_target_is_blocked_by_the_adapter_before_the_tool_runs(self):
        self.target = None
        out = self._tools().get_memory_info()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "NO_BOUND_TARGET")
        self.assertEqual(self.connection.commands, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
