"""Daily 메타데이터 수집기(:mod:`daily.collectors`) 단위 테스트.

DB/AWS 접속 없음. ``client_factory`` 주입으로 full / partial / error / secrets 경로를
엔진 6종(mysql, postgresql, sqlserver, oracle, valkey, dynamodb)에 대해 검증한다.

실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from daily import adapters, queries  # noqa: E402
from daily.collectors import (  # noqa: E402
    CaptureConfigError,
    CaptureFailed,
    PARAMETERS_SCOPE,
    REDACTED_NAME,
    REDACTED_VALUE,
    _Deadline,
    body_definition,
    capture_target,
    validate_options,
    complete_scopes,
    column_default,
    mask_literals,
    sanitize_parameter,
    sanitize_value,
)

LEAK_LITERAL = "Sup3rSecret!Passw0rd"  # 유출되면 안 되는 가짜 값(테스트 픽스처)
FIXTURE_SM_NAME_REF = "aiops/daily/readonly"  # Secrets Manager 이름 참조, 자격증명 아님
FLAG_N = "N"
NULL = None
FAKE_USER_PW = "abcdef"


def _fixture_sql(*parts):
    """픽스처 행에 담을 SQL 본문 텍스트를 조각으로 잇는다(실행하지 않는 데이터)."""
    return "".join(parts)


def fingerprint(value):
    """D-11 contract: stable value fingerprint, never secret plaintext."""
    if value is None or str(value) == "":
        return REDACTED_NAME
    return f"<redacted:secret-name:sha256={hashlib.sha256(str(value).encode('utf-8')).hexdigest()[:16]}>"


class FakeSqlClient:
    """선언된 쿼리 이름으로만 응답하는 가짜 SQL 어댑터."""

    def __init__(self, engine, responses):
        self.engine = engine
        self.responses = responses
        self.calls = []
        self.closed = False
        self._by_text = {self._norm(text): name for name, text in queries.load(engine).items()}

    @staticmethod
    def _norm(text):
        return re.sub(r"\[[^\]]+\]\.sys\.", "[{db}].sys.", text).strip()

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        name = self._by_text.get(self._norm(sql))
        assert name, f"collector used undeclared SQL: {sql[:80]!r}"
        self.calls.append((name, params, database))
        value = self.responses.get(name, [])
        if isinstance(value, BaseException):
            raise value
        if len(value) > max_rows:
            raise adapters.RowLimitExceeded(max_rows)
        return [dict(row) for row in value]

    def close(self):
        self.closed = True


class FakeValkeyClient:
    source = "redis_protocol"

    def __init__(self, config, acl, info, modules=()):
        self._config, self._acl, self._info = config, acl, info
        self._modules = list(modules)
        self.calls = []

    def config_get(self, pattern):
        self.calls.append(("config_get", pattern))
        return {pattern: self._config[pattern]} if pattern in self._config else {}

    def info(self, section):
        self.calls.append(("info", section))
        return dict(self._info)

    def acl_users(self):
        self.calls.append(("acl_list", None))
        return list(self._acl)

    def acl_getuser(self, username):
        self.calls.append(("acl_getuser", username))
        return dict(self._acl[username])

    def module_list(self):
        return list(self._modules)

    def close(self):
        pass


class FakeElastiCacheClient:
    source = "elasticache"

    def __init__(self, cluster, parameters, users=(), user_groups=()):
        self._cluster, self._parameters = cluster, parameters
        self._users, self._groups = list(users), list(user_groups)
        self.calls = []

    def describe_cluster(self):
        self.calls.append("describe_cluster")
        if isinstance(self._cluster, BaseException):
            raise self._cluster
        return dict(self._cluster)

    def describe_parameters(self, group_name):
        self.calls.append(f"describe_parameters:{group_name}")
        if isinstance(self._parameters, BaseException):
            raise self._parameters
        return list(self._parameters)

    def describe_users(self):
        return list(self._users)

    def describe_user_groups(self):
        return list(self._groups)

    def close(self):
        pass


class FakeDynamoClient:
    def __init__(self, tables, *, limits=None, listing=None, ttl=None, backups=None, tags=None):
        self._tables, self._listing = tables, listing
        self._limits = limits or {"AccountMaxReadCapacityUnits": 40000,
                                  "AccountMaxWriteCapacityUnits": 40000,
                                  "TableMaxReadCapacityUnits": 40000,
                                  "TableMaxWriteCapacityUnits": 40000}
        self._ttl, self._backups, self._tags = ttl or {}, backups or {}, tags or {}
        self.calls = []

    def describe_limits(self):
        self.calls.append("describe_limits")
        return dict(self._limits)

    def list_tables(self, limit):
        self.calls.append(f"list_tables:{limit}")
        if self._listing is None:
            return list(self._tables), False
        if isinstance(self._listing, BaseException):
            raise self._listing
        return self._listing

    def describe_table(self, name):
        self.calls.append(f"describe_table:{name}")
        value = self._tables[name]
        if isinstance(value, BaseException):
            raise value
        return dict(value)

    def describe_time_to_live(self, name):
        self.calls.append(f"describe_ttl:{name}")
        return dict(self._ttl.get(name, {}))

    def describe_continuous_backups(self, name):
        self.calls.append(f"describe_backups:{name}")
        return dict(self._backups.get(name, {}))

    def list_tags(self, arn):
        self.calls.append(f"list_tags:{arn}")
        return list(self._tags.get(arn, []))

    def close(self):
        pass


def target(engine, **options):
    return {
        "server_id": f"acct/region/{engine}-1",
        "db_identifier": f"{engine}-1",
        "engine": engine,
        "region": "ap-northeast-2",
        "secret_id": FIXTURE_SM_NAME_REF,
        "endpoint": {"host": "db.example.internal", "port": 1234},
        "timeout_seconds": 60,
        "options": options,
    }


def factory(client):
    def _factory(engine, tgt, options):
        return client
    return _factory


def assert_contract(case, snapshot):
    """core 와 고정한 반환 계약을 검증한다."""
    case.assertEqual(1, snapshot["schema_version"])
    case.assertRegex(snapshot["captured_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    case.assertIsInstance(snapshot["parameters"], dict)
    case.assertIsInstance(snapshot["objects"], dict)
    case.assertIsInstance(snapshot["errors"], list)
    case.assertTrue(all(isinstance(e, str) for e in snapshot["errors"]))
    case.assertIn(PARAMETERS_SCOPE, snapshot["coverage"])
    for key, record in snapshot["objects"].items():
        case.assertIn("scope", record, f"object {key} must carry a scope")
        case.assertIn(record["scope"], snapshot["coverage"], f"object {key} scope must be in coverage")
    for scope, entry in snapshot["coverage"].items():
        case.assertIsInstance(entry["complete"], bool)
        if entry["complete"]:
            case.assertNotIn("error", entry)
        else:
            case.assertIsInstance(entry["error"], str)
            case.assertTrue(entry["error"])


# ─────────────────────────────────────────────────────────────────────────────
# MySQL
# ─────────────────────────────────────────────────────────────────────────────
MYSQL_FULL = {
    "parameters": [
        {"variable_name": "max_connections", "value": "500"},
        {"variable_name": "innodb_buffer_pool_size", "value": "8589934592"},
        {"variable_name": "caching_sha2_password_private_key_path", "value": "/etc/mysql/private_key.pem"},
        {"variable_name": "master_password", "value": LEAK_LITERAL},
        {"variable_name": "report_host", "value": f"mysql://admin:{LEAK_LITERAL}@db.internal"},
    ],
    "visibility": [{"Grants for agent@%": "GRANT SELECT, PROCESS ON *.* TO `agent`@`%`"}],
    "users": [{"user": "agent", "host": "%", "plugin": "caching_sha2_password", "account_locked": "N",
               "password_expired": FLAG_N, "password_lifetime": NULL, "password_require_current": NULL,
               "max_questions": 0, "max_updates": 0, "max_connections": 0, "max_user_connections": 0}],
    "user_privileges": [{"grantee": "'agent'@'%'", "privilege_type": "SELECT", "is_grantable": "NO"},
                        {"grantee": "'agent'@'%'", "privilege_type": "PROCESS", "is_grantable": "NO"}],
    "schemata": [{"schema_name": "appdb", "default_character_set_name": "utf8mb4",
                  "default_collation_name": "utf8mb4_0900_ai_ci"}],
    "tables": [{"table_name": "orders", "table_type": "BASE TABLE", "engine": "InnoDB",
                "row_format": "Dynamic", "table_collation": "utf8mb4_0900_ai_ci",
                "create_options": ""}],
    "columns": [{"table_name": "orders", "column_name": "id", "ordinal_position": 1,
                 "column_type": "bigint", "is_nullable": "NO", "column_default": None,
                 "character_set_name": None, "collation_name": None, "extra": "auto_increment",
                 "generation_expression": ""},
                {"table_name": "orders", "column_name": "api_token", "ordinal_position": 2,
                 "column_type": "varchar(64)", "is_nullable": "YES",
                 "column_default": f"token={LEAK_LITERAL}", "character_set_name": "utf8mb4",
                 "collation_name": "utf8mb4_0900_ai_ci", "extra": "", "generation_expression": ""}],
    "statistics": [{"table_name": "orders", "index_name": "PRIMARY", "seq_in_index": 1,
                    "column_name": "id", "non_unique": 0, "index_type": "BTREE",
                    "nullable": "", "collation": "A", "sub_part": None, "expression": None}],
    "table_constraints": [{"table_name": "orders", "constraint_name": "PRIMARY",
                           "constraint_type": "PRIMARY KEY", "enforced": "YES"}],
    "referential_constraints": [],
    "partitions": [],
    "views": [{"table_name": "v_orders", "check_option": "NONE", "is_updatable": "YES",
               "definer": "agent@%", "security_type": "DEFINER", "character_set_client": "utf8mb4",
               "collation_connection": "utf8mb4_0900_ai_ci",
               "view_definition": _fixture_sql("select * from appdb.orders where token = '", LEAK_LITERAL, "'")}],
    "routines": [{"routine_name": "sp_rotate", "routine_type": "PROCEDURE", "data_type": None,
                  "is_deterministic": "NO", "sql_data_access": "MODIFIES SQL DATA",
                  "security_type": "DEFINER", "definer": "agent@%", "parameter_style": "SQL",
                  "routine_definition": f"BEGIN SET @p = '{LEAK_LITERAL}'; END"}],
    "triggers": [{"trigger_name": "trg_orders", "event_object_table": "orders",
                  "action_timing": "BEFORE", "event_manipulation": "INSERT",
                  "action_orientation": "ROW", "definer": "agent@%",
                  "action_statement": "BEGIN SET NEW.created_at = NOW(); END"}],
    "events": [],
    "schema_privileges": [{"grantee": "'agent'@'%'", "table_schema": "appdb",
                           "privilege_type": "SELECT", "is_grantable": "NO"}],
    "table_privileges": [{"grantee": "'agent'@'%'", "table_schema": "appdb", "table_name": "orders",
                          "privilege_type": "SELECT", "is_grantable": "NO"}],
}


class TestMySql(unittest.TestCase):
    def capture(self, responses, **options):
        client = FakeSqlClient("mysql", responses)
        opts = {"databases": ["appdb"]}
        opts.update(options)
        return capture_target(target("mysql", **opts), client_factory=factory(client)), client

    def test_full_capture_marks_every_scope_complete(self):
        snapshot, client = self.capture(MYSQL_FULL)
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance", "database=appdb"}, set(snapshot["coverage"]))
        self.assertEqual({"parameters", "instance", "database=appdb"}, complete_scopes(snapshot))
        self.assertEqual([], snapshot["errors"])
        self.assertTrue(client.closed)
        self.assertEqual("500", snapshot["parameters"]["max_connections"])
        table = snapshot["objects"]["table:appdb.orders"]
        self.assertEqual("database=appdb", table["scope"])
        self.assertEqual(["id", "api_token"], [c["name"] for c in table["columns"]])
        self.assertEqual(["PRIMARY"], list(table["indexes"]))
        self.assertEqual("instance", snapshot["objects"]["user:agent@%"]["scope"])

    def test_bare_column_defaults_are_fingerprinted_not_stored(self):
        responses = dict(MYSQL_FULL)
        responses["columns"] = [
            {"table_name": "orders", "column_name": "note", "ordinal_position": 1,
             "column_type": "varchar(64)", "is_nullable": "YES",
             "column_default": LEAK_LITERAL,  # MySQL I_S 는 따옴표 없는 날값을 준다
             "character_set_name": "utf8mb4", "collation_name": None, "extra": "",
             "generation_expression": ""},
            {"table_name": "orders", "column_name": "password_hash", "ordinal_position": 2,
             "column_type": "varchar(64)", "is_nullable": "YES", "column_default": "abcdef",
             "character_set_name": "utf8mb4", "collation_name": None, "extra": "",
             "generation_expression": ""},
            {"table_name": "orders", "column_name": "qty", "ordinal_position": 3,
             "column_type": "int", "is_nullable": "NO", "column_default": "0",
             "character_set_name": None, "collation_name": None, "extra": "",
             "generation_expression": ""},
        ]
        snapshot, _ = self.capture(responses)
        columns = {c["name"]: c["default"] for c in snapshot["objects"]["table:appdb.orders"]["columns"]}
        self.assertRegex(columns["note"], r"^<expr:sha256=[0-9a-f]{16}>$")
        self.assertRegex(columns["password_hash"], r"^<redacted:secret-name:sha256=[0-9a-f]{16}>$")
        self.assertEqual("0", columns["qty"])  # 안전 식 allowlist 는 평문 유지
        serialized = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn(LEAK_LITERAL, serialized)
        self.assertNotIn("abcdef", serialized)

    def test_masked_defaults_opt_in_keeps_no_literal(self):
        responses = dict(MYSQL_FULL)
        snapshot, _ = self.capture(responses, include_masked_definitions=True)
        default = snapshot["objects"]["table:appdb.orders"]["columns"][1]["default"]
        self.assertRegex(default, r"^<redacted:secret-name:sha256=[0-9a-f]{16}>$")
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))

    def test_defaults_are_hash_only_even_with_masking_opt_in(self):
        responses = dict(MYSQL_FULL)
        responses["columns"] = [
            {"table_name": "orders", "column_name": "note", "ordinal_position": 1,
             "column_type": "varchar(64)", "is_nullable": "YES",
             "column_default": f"concat('{LEAK_LITERAL}', id)",
             "character_set_name": "utf8mb4", "collation_name": None, "extra": "",
             "generation_expression": ""}]
        for opt_in in (False, True):
            snapshot, _ = self.capture(responses, include_masked_definitions=opt_in)
            default = snapshot["objects"]["table:appdb.orders"]["columns"][0]["default"]
            self.assertRegex(default, r"^<expr:sha256=[0-9a-f]{16}>$")
            self.assertNotIn("concat", json.dumps(snapshot, ensure_ascii=False))
            self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))

    def test_opt_in_capture_never_exposes_bare_default_literal(self):
        # 따옴표 없는 날값(MySQL I_S) 도 옵트인에서 지문만 남는다.
        responses = dict(MYSQL_FULL)
        responses["columns"] = [
            {"table_name": "orders", "column_name": "note", "ordinal_position": 1,
             "column_type": "varchar(64)", "is_nullable": "YES", "column_default": LEAK_LITERAL,
             "character_set_name": "utf8mb4", "collation_name": None, "extra": "",
             "generation_expression": ""}]
        snapshot, _ = self.capture(responses, include_masked_definitions=True)
        default = snapshot["objects"]["table:appdb.orders"]["columns"][0]["default"]
        self.assertRegex(default, r"^<expr:sha256=[0-9a-f]{16}>$")
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))

    def test_secrets_never_reach_the_snapshot(self):
        snapshot, _ = self.capture(MYSQL_FULL)
        serialized = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn(LEAK_LITERAL, serialized)
        self.assertEqual(fingerprint(LEAK_LITERAL), snapshot["parameters"]["master_password"])
        self.assertEqual(fingerprint("/etc/mysql/private_key.pem"), snapshot["parameters"]["caching_sha2_password_private_key_path"])
        self.assertEqual(REDACTED_VALUE, snapshot["parameters"]["report_host"])
        default = snapshot["objects"]["table:appdb.orders"]["columns"][1]["default"]
        self.assertRegex(default, r"^<redacted:secret-name:sha256=[0-9a-f]{16}>$")
        view = snapshot["objects"]["view:appdb.v_orders"]
        self.assertNotIn("definition_masked", view)
        self.assertRegex(view["definition_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("definition_masked", snapshot["objects"]["procedure:appdb.sp_rotate"])

    def test_masked_definitions_are_opt_in_and_literal_free(self):
        snapshot, _ = self.capture(MYSQL_FULL, include_masked_definitions=True)
        view = snapshot["objects"]["view:appdb.v_orders"]
        self.assertIn("definition_masked", view)
        self.assertIn("?", view["definition_masked"])
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))

    def test_partial_visibility_blocks_completeness_but_keeps_data(self):
        responses = dict(MYSQL_FULL)
        responses["visibility"] = [{"Grants for agent@%": "GRANT SELECT ON `appdb`.* TO `agent`@`%`"}]
        snapshot, _ = self.capture(responses)
        assert_contract(self, snapshot)
        self.assertTrue(snapshot["coverage"]["parameters"]["complete"])
        self.assertFalse(snapshot["coverage"]["instance"]["complete"])
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertIn("permission_denied", snapshot["coverage"]["database=appdb"]["error"])
        self.assertIn("table:appdb.orders", snapshot["objects"])
        self.assertEqual({"parameters"}, complete_scopes(snapshot))

    def test_scope_query_error_is_not_raised_and_not_deletion(self):
        responses = dict(MYSQL_FULL)
        responses["tables"] = Exception("SELECT command denied to user 'agent'@'%' for table 'orders'")
        snapshot, _ = self.capture(responses)
        assert_contract(self, snapshot)
        self.assertEqual("permission_denied", snapshot["coverage"]["database=appdb"]["error"])
        self.assertTrue(snapshot["coverage"]["instance"]["complete"])
        self.assertTrue(any("database=appdb" in e for e in snapshot["errors"]))

    def test_truncated_scope_is_never_complete(self):
        responses = dict(MYSQL_FULL)
        responses["columns"] = [dict(MYSQL_FULL["columns"][0], column_name=f"c{i}") for i in range(5)]
        snapshot, _ = self.capture(responses, max_rows_per_query=2)
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertIn("truncated", snapshot["coverage"]["database=appdb"]["error"])

    def test_object_budget_truncation(self):
        responses = dict(MYSQL_FULL)
        responses["tables"] = [dict(MYSQL_FULL["tables"][0], table_name=f"t{i}") for i in range(10)]
        snapshot, _ = self.capture(responses, max_objects_per_scope=3)
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertIn("truncated", snapshot["coverage"]["database=appdb"]["error"])

    def test_visibility_probe_failure_keeps_scopes_incomplete(self):
        responses = dict(MYSQL_FULL)
        responses["visibility"] = Exception("Lost connection to MySQL server during query")
        snapshot, _ = self.capture(responses)
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertTrue(any("visibility probe failed" in e for e in snapshot["errors"]))


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL
# ─────────────────────────────────────────────────────────────────────────────
PG_FULL = {
    "visibility": [{"role_name": "dbagent", "is_superuser": False, "read_all_settings": True,
                    "read_all_stats": True, "can_connect": True}],
    "parameters": [
        {"name": "shared_buffers", "setting": "2097152", "unit": "8kB", "source": "configuration file",
         "boot_val": "16384", "reset_val": "2097152", "pending_restart": False, "context": "postmaster"},
        {"name": "ssl_key_file", "setting": "/rdsdbdata/certs/server.key", "unit": None,
         "source": "default", "boot_val": "server.key", "reset_val": "server.key",
         "pending_restart": False, "context": "postmaster"},
    ],
    "roles": [{"rolname": "dbagent", "rolsuper": False, "rolinherit": True, "rolcreaterole": False,
               "rolcreatedb": False, "rolcanlogin": True, "rolreplication": False,
               "rolbypassrls": False, "rolconnlimit": -1, "rolvaliduntil": None}],
    "role_members": [{"role_name": "dbagent", "member_name": "app", "admin_option": False}],
    "databases": [{"datname": "appdb", "encoding": "UTF8", "datcollate": "en_US.UTF-8",
                   "datctype": "en_US.UTF-8", "datallowconn": True, "datconnlimit": -1,
                   "datistemplate": False, "owner": "dbagent"}],
    "extensions": [{"extname": "pg_stat_statements", "extversion": "1.10", "schema_name": "public",
                    "extrelocatable": False}],
    "schemas": [{"nspname": "public", "owner": "dbagent", "acl": "{dbagent=UC/dbagent}"}],
    "relations": [{"nspname": "public", "relname": "orders", "relkind": "r", "relpersistence": "p",
                   "relrowsecurity": False, "relreplident": "d", "relispartition": False,
                   "access_method": "heap", "owner": "dbagent", "options": None,
                   "acl": "{dbagent=arwdDxt/dbagent}"}],
    "columns": [{"nspname": "public", "relname": "orders", "attname": "id", "attnum": 1,
                 "data_type": "bigint", "attnotnull": True, "attidentity": "a", "attgenerated": "",
                 "attstorage": "p", "attcompression": "", "collation_name": None,
                 "column_default": None}],
    "indexes": [{"schemaname": "public", "tablename": "orders", "indexname": "orders_pkey",
                 "tablespace": None,
                 "indexdef": f"CREATE UNIQUE INDEX orders_pkey ON public.orders USING btree (id) "
                             f"WHERE token = '{LEAK_LITERAL}'"}],
    "constraints": [{"nspname": "public", "relname": "orders", "conname": "orders_pkey",
                     "contype": "p", "condeferrable": False, "convalidated": True,
                     "definition": "PRIMARY KEY (id)"}],
    "views": [{"nspname": "public", "relname": "v_orders", "relkind": "v",
               "definition": _fixture_sql("SELECT * FROM orders WHERE token = '", LEAK_LITERAL, "'")}],
    "routines": [{"nspname": "public", "proname": "f_rotate", "arguments": "p_id bigint",
                  "language": "plpgsql", "prokind": "f", "provolatile": "v", "proparallel": "u",
                  "prosecdef": True, "config": None,
                  "definition": f"BEGIN PERFORM set_config('x', '{LEAK_LITERAL}', false); END"}],
    "triggers": [{"nspname": "public", "relname": "orders", "tgname": "trg_orders", "tgenabled": "O",
                  "definition": "CREATE TRIGGER trg_orders BEFORE INSERT ON public.orders "
                                "FOR EACH ROW EXECUTE FUNCTION f_touch()"}],
    "publications": [{"pubname": "pub_all", "puballtables": True, "pubinsert": True,
                      "pubupdate": True, "pubdelete": True, "pubtruncate": False}],
}


class TestPostgreSql(unittest.TestCase):
    def capture(self, responses, **options):
        client = FakeSqlClient("postgresql", responses)
        opts = {"databases": ["appdb"]}
        opts.update(options)
        return capture_target(target("postgresql", **opts), client_factory=factory(client)), client

    def test_full_capture(self):
        snapshot, client = self.capture(PG_FULL)
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance", "database=appdb"}, complete_scopes(snapshot))
        self.assertEqual("2097152", snapshot["parameters"]["shared_buffers"]["value"])
        self.assertEqual("configuration file", snapshot["parameters"]["shared_buffers"]["source"])
        relation = snapshot["objects"]["relation:appdb.public.orders"]
        self.assertEqual("database=appdb", relation["scope"])
        self.assertEqual(["id"], [c["name"] for c in relation["columns"]])
        self.assertIn("orders_pkey", relation["indexes"])
        self.assertIn(("relations", None, "appdb"), client.calls)

    def test_index_definitions_are_literal_masked(self):
        snapshot, _ = self.capture(PG_FULL)
        index = snapshot["objects"]["relation:appdb.public.orders"]["indexes"]["orders_pkey"]
        self.assertNotIn(LEAK_LITERAL, index["definition_masked"])
        self.assertIn("WHERE token = ?", index["definition_masked"])
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))
        self.assertEqual(fingerprint("/rdsdbdata/certs/server.key"), snapshot["parameters"]["ssl_key_file"]["value"])

    def test_missing_pg_read_all_settings_marks_parameters_incomplete(self):
        responses = dict(PG_FULL)
        responses["visibility"] = [{"role_name": "dbagent", "is_superuser": False,
                                    "read_all_settings": False, "read_all_stats": False,
                                    "can_connect": True}]
        snapshot, _ = self.capture(responses)
        self.assertFalse(snapshot["coverage"]["parameters"]["complete"])
        self.assertIn("pg_read_all_settings", snapshot["coverage"]["parameters"]["error"])
        self.assertTrue(snapshot["coverage"]["database=appdb"]["complete"])

    def test_per_database_failure_is_isolated(self):
        responses = dict(PG_FULL)
        responses["relations"] = adapters.AdapterError("permission_denied", "missing SELECT on pg_class")
        snapshot, _ = self.capture(responses, databases=["appdb", "otherdb"])
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertFalse(snapshot["coverage"]["database=otherdb"]["complete"])
        self.assertTrue(snapshot["coverage"]["instance"]["complete"])


# ─────────────────────────────────────────────────────────────────────────────
# SQL Server
# ─────────────────────────────────────────────────────────────────────────────
MSSQL_FULL = {
    "visibility": [{"is_sysadmin": 1, "view_any_database": 1, "view_any_definition": 1,
                    "view_server_state": 1}],
    "parameters": [{"name": "max degree of parallelism", "value": 0, "value_in_use": 4,
                    "minimum": 0, "maximum": 32767, "is_dynamic": True, "is_advanced": True}],
    "server_principals": [{"name": "dbagent", "type_desc": "SQL_LOGIN", "is_disabled": 0,
                           "default_database_name": "master", "default_language_name": "English"}],
    "server_role_members": [{"role_name": "dbagent", "member_name": "sysadmin"}],
    "server_permissions": [{"grantee": "dbagent", "class_desc": "SERVER",
                            "permission_name": "VIEW ANY DEFINITION", "state_desc": "GRANT"}],
    "databases": [{"name": "appdb", "state_desc": "ONLINE", "recovery_model_desc": "FULL",
                   "compatibility_level": 160, "collation_name": "Korean_Wansung_CI_AS",
                   "is_read_committed_snapshot_on": 0, "snapshot_isolation_state_desc": "OFF",
                   "is_auto_create_stats_on": 1, "is_auto_update_stats_on": 1, "is_auto_shrink_on": 0,
                   "page_verify_option_desc": "CHECKSUM", "is_encrypted": 0, "is_query_store_on": 1,
                   "delayed_durability_desc": "DISABLED"}],
    "db_objects": [{"schema_name": "dbo", "object_name": "Orders", "type_desc": "USER_TABLE"},
                   {"schema_name": "dbo", "object_name": "spRotate", "type_desc": "SQL_STORED_PROCEDURE"}],
    "db_columns": [{"schema_name": "dbo", "object_name": "Orders", "column_name": "Id", "column_id": 1,
                    "type_name": "bigint", "max_length": 8, "precision": 19, "scale": 0,
                    "is_nullable": 0, "is_identity": 1, "is_computed": 0, "collation_name": None,
                    "default_definition": f"('{LEAK_LITERAL}')"}],
    "db_indexes": [{"schema_name": "dbo", "object_name": "Orders", "index_name": "PK_Orders",
                    "type_desc": "CLUSTERED", "is_unique": 1, "is_primary_key": 1,
                    "is_unique_constraint": 0, "has_filter": 0, "filter_definition": None,
                    "fill_factor": 0, "is_padded": 0, "is_disabled": 0}],
    "db_index_columns": [{"schema_name": "dbo", "object_name": "Orders", "index_name": "PK_Orders",
                          "column_name": "Id", "key_ordinal": 1, "is_descending_key": 0,
                          "is_included_column": 0}],
    "db_modules": [{"schema_name": "dbo", "object_name": "spRotate", "type_desc": "SQL_STORED_PROCEDURE",
                    "uses_ansi_nulls": 1, "uses_quoted_identifier": 1, "is_schema_bound": 0,
                    "definition": f"CREATE PROCEDURE dbo.spRotate AS SELECT '{LEAK_LITERAL}'"}],
    "db_foreign_keys": [],
    "db_principals": [{"name": "app_user", "type_desc": "SQL_USER", "default_schema_name": "dbo",
                       "authentication_type_desc": "INSTANCE"}],
    "db_role_members": [{"role_name": "app_user", "member_name": "db_datareader"}],
    "db_permissions": [{"grantee": "app_user", "class_desc": "OBJECT_OR_COLUMN",
                        "permission_name": "SELECT", "state_desc": "GRANT",
                        "major_id": 100, "minor_id": 0}],
}


class TestSqlServer(unittest.TestCase):
    def capture(self, responses, **options):
        client = FakeSqlClient("sqlserver", responses)
        opts = {"databases": ["appdb"]}
        opts.update(options)
        return capture_target(target("sqlserver", **opts), client_factory=factory(client)), client

    def test_full_capture_uses_value_in_use(self):
        snapshot, _ = self.capture(MSSQL_FULL)
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance", "database=appdb"}, complete_scopes(snapshot))
        mdop = snapshot["parameters"]["max degree of parallelism"]
        self.assertEqual(4, mdop["value"])
        self.assertEqual(0, mdop["configured_value"])
        table = snapshot["objects"]["object:appdb.dbo.Orders"]
        self.assertEqual("database=appdb", table["scope"])
        self.assertEqual("user_table", table["kind"])
        self.assertEqual(["Id"], [c["column"] for c in table["indexes"]["PK_Orders"]["columns"]])
        proc = snapshot["objects"]["object:appdb.dbo.spRotate"]
        self.assertIn("module", proc)
        self.assertNotIn("definition_masked", proc["module"])

    def test_definition_and_default_literals_are_removed(self):
        snapshot, _ = self.capture(MSSQL_FULL)
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))
        self.assertRegex(snapshot["objects"]["object:appdb.dbo.Orders"]["columns"][0]["default"],
                         r"^<expr:sha256=[0-9a-f]{16}>$")

    def test_metadata_visibility_gate(self):
        responses = dict(MSSQL_FULL)
        responses["visibility"] = [{"is_sysadmin": 0, "view_any_database": 0,
                                    "view_any_definition": 0, "view_server_state": 1}]
        snapshot, _ = self.capture(responses)
        self.assertFalse(snapshot["coverage"]["database=appdb"]["complete"])
        self.assertIn("VIEW ANY DEFINITION", snapshot["coverage"]["database=appdb"]["error"])
        self.assertIn("object:appdb.dbo.Orders", snapshot["objects"])

    def test_three_part_names_target_the_requested_catalog_only(self):
        rendered = queries.get("sqlserver", "db_objects").replace("{db}", "appdb")
        self.assertIn("[appdb].sys.objects", rendered)
        self.assertNotIn("{db}", rendered)

    def test_unsafe_catalog_name_is_rejected_before_connecting(self):
        with self.assertRaises(CaptureConfigError):
            capture_target(target("sqlserver", databases=["appdb]; DROP"]),
                           client_factory=factory(FakeSqlClient("sqlserver", MSSQL_FULL)))


# ─────────────────────────────────────────────────────────────────────────────
# Oracle
# ─────────────────────────────────────────────────────────────────────────────
ORACLE_FULL = {
    "visibility": [{"grant_name": "SELECT ANY DICTIONARY"}, {"grant_name": "CREATE SESSION"}],
    "parameters": [{"name": "sga_target", "value": "8589934592", "display_value": "8G",
                    "isdefault": "FALSE", "ismodified": "MODIFIED", "isadjusted": "FALSE"}],
    "users": [{"username": "APPUSER", "account_status": "OPEN", "default_tablespace": "USERS",
               "temporary_tablespace": "TEMP", "profile": "DEFAULT",
               "authentication_type": "PASSWORD", "oracle_maintained": "N", "common": "NO",
               "editions_enabled": "N"}],
    "sys_privileges": [{"grantee": "APPUSER", "privilege": "CREATE SESSION",
                        "admin_option": "NO", "common": "NO"}],
    "role_privileges": [{"grantee": "APPUSER", "granted_role": "CONNECT",
                         "admin_option": "NO", "default_role": "YES", "common": "NO"}],
    "profiles": [{"profile": "DEFAULT", "resource_name": "PASSWORD_LIFE_TIME",
                  "resource_type": "PASSWORD", "limit": "180"}],
    "schema_objects": [{"object_name": "PKG_ORDERS", "subobject_name": None, "object_type": "PACKAGE",
                        "status": "VALID", "temporary": "N", "generated": "N", "secondary": "N"},
                       {"object_name": "ORDERS", "subobject_name": None, "object_type": "TABLE",
                        "status": "VALID", "temporary": "N", "generated": "N", "secondary": "N"}],
    "tables": [{"table_name": "ORDERS", "tablespace_name": "USERS", "partitioned": "NO",
                "temporary": "N", "logging": "YES", "compression": "DISABLED", "compress_for": None,
                "iot_type": None, "cluster_name": None, "status": "VALID", "read_only": "NO"}],
    "tab_columns": [{"table_name": "ORDERS", "column_name": "ID", "column_id": 1,
                     "data_type": "NUMBER", "data_length": 22, "data_precision": 19, "data_scale": 0,
                     "nullable": "N", "character_set_name": None, "virtual_column": "NO",
                     "identity_column": "YES", "default_on_null": "NO", "hidden_column": "NO",
                     "data_default": f"'{LEAK_LITERAL}'"}],
    "indexes": [{"index_name": "PK_ORDERS", "table_name": "ORDERS", "index_type": "NORMAL",
                 "uniqueness": "UNIQUE", "compression": "DISABLED", "partitioned": "NO",
                 "status": "VALID", "tablespace_name": "USERS", "visibility": "VISIBLE",
                 "funcidx_status": None}],
    "index_columns": [{"index_name": "PK_ORDERS", "table_name": "ORDERS", "column_name": "ID",
                       "column_position": 1, "descend": "ASC"}],
    "constraints": [{"constraint_name": "PK_ORDERS", "table_name": "ORDERS", "constraint_type": "P",
                     "status": "ENABLED", "validated": "VALIDATED", "deferrable": "NOT DEFERRABLE",
                     "deferred": "IMMEDIATE", "r_owner": None, "r_constraint_name": None,
                     "delete_rule": None, "search_condition_vc": None}],
    "views": [{"view_name": "V_ORDERS", "read_only": "N",
               "text_vc": _fixture_sql("SELECT * FROM ORDERS WHERE TOKEN = '", LEAK_LITERAL, "'")}],
    "sequences": [{"sequence_name": "SEQ_ORDERS", "min_value": 1, "max_value": 999999,
                   "increment_by": 1, "cycle_flag": "N", "order_flag": "N", "cache_size": 20}],
    "triggers": [{"trigger_name": "TRG_ORDERS", "trigger_type": "BEFORE EACH ROW",
                  "triggering_event": "INSERT", "table_owner": "APPUSER", "table_name": "ORDERS",
                  "base_object_type": "TABLE", "status": "ENABLED", "action_type": "PL/SQL",
                  "when_clause": f"NEW.TOKEN = '{LEAK_LITERAL}'"}],
    "tab_privileges": [{"grantee": "REPORTER", "owner": "APPUSER", "table_name": "ORDERS",
                        "grantor": "APPUSER", "privilege": "SELECT", "grantable": "NO",
                        "hierarchy": "NO"}],
    "source_lines": [{"name": "PKG_ORDERS", "type": "PACKAGE", "line": 1,
                      "text": f"PACKAGE PKG_ORDERS AS c CONSTANT VARCHAR2(64) := '{LEAK_LITERAL}';"}],
}


class TestOracle(unittest.TestCase):
    def capture(self, responses, **options):
        client = FakeSqlClient("oracle", responses)
        opts = {"schemas": ["APPUSER"], "service_name": "ORCL"}
        opts.update(options)
        return capture_target(target("oracle", **opts), client_factory=factory(client)), client

    def test_full_capture(self):
        snapshot, client = self.capture(ORACLE_FULL)
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance", "schema=APPUSER"}, complete_scopes(snapshot))
        self.assertEqual("8G", snapshot["parameters"]["sga_target"]["value"])
        table = snapshot["objects"]["table:APPUSER.ORDERS"]
        self.assertEqual("schema=APPUSER", table["scope"])
        self.assertIn("PK_ORDERS", table["indexes"])
        self.assertIn("package:APPUSER.PKG_ORDERS", snapshot["objects"])
        self.assertIn("user:APPUSER", snapshot["objects"])
        self.assertTrue(all(p == {"owner": "APPUSER"} for _n, p, _d in client.calls if p))

    def test_package_source_is_hashed_not_stored(self):
        snapshot, _ = self.capture(ORACLE_FULL)
        package = snapshot["objects"]["package:APPUSER.PKG_ORDERS"]
        self.assertRegex(package["definition_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("definition_masked", package)
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))
        self.assertRegex(snapshot["objects"]["table:APPUSER.ORDERS"]["columns"][0]["default"],
                         r"^<expr:sha256=[0-9a-f]{16}>$")

    def test_dictionary_privilege_missing_marks_all_scopes_incomplete(self):
        responses = dict(ORACLE_FULL)
        responses["visibility"] = [{"grant_name": "CREATE SESSION"}]
        snapshot, _ = self.capture(responses)
        self.assertEqual(set(), complete_scopes(snapshot))
        for scope in ("parameters", "instance", "schema=APPUSER"):
            self.assertIn("SELECT ANY DICTIONARY", snapshot["coverage"][scope]["error"])

    def test_pre_12c_missing_column_keeps_scope_incomplete(self):
        responses = dict(ORACLE_FULL)
        responses["views"] = Exception('ORA-00904: "TEXT_VC": invalid identifier')
        snapshot, _ = self.capture(responses)
        self.assertFalse(snapshot["coverage"]["schema=APPUSER"]["complete"])
        self.assertIn("catalog_unavailable", snapshot["coverage"]["schema=APPUSER"]["error"])

    def test_routine_source_can_be_disabled(self):
        snapshot, client = self.capture(ORACLE_FULL, include_routine_source=False)
        self.assertNotIn("source_lines", {name for name, _p, _d in client.calls})
        self.assertNotIn("definition_sha256", snapshot["objects"]["package:APPUSER.PKG_ORDERS"])


# ─────────────────────────────────────────────────────────────────────────────
# Valkey / Redis + ElastiCache
# ─────────────────────────────────────────────────────────────────────────────
class TestValkey(unittest.TestCase):
    def client(self, **overrides):
        kwargs = {
            "config": {"maxmemory": "6871947673", "maxmemory-policy": "allkeys-lru",
                       "appendonly": "no", "requirepass": LEAK_LITERAL,
                       "masterauth": LEAK_LITERAL, "tls-key-file": "/etc/valkey/tls.key"},
            "acl": {"default": {"flags": ["on", "allkeys", "allcommands"],
                                "passwords": [f"#{'a' * 64}", f"#{'b' * 64}"],
                                "commands": "+@all", "keys": "~*", "channels": "&*",
                                "selectors": []}},
            "info": {"redis_version": "7.2.5", "redis_mode": "standalone", "role": "master",
                     "aof_enabled": 0, "cluster_enabled": 0, "used_memory": 123456},
            "modules": [{"name": "search", "ver": 20811}],
        }
        kwargs.update(overrides)
        return FakeValkeyClient(**kwargs)

    def test_allowlist_only_and_no_secret_config(self):
        client = self.client()
        snapshot = capture_target(target("valkey"), client_factory=factory(client))
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance"}, complete_scopes(snapshot))
        self.assertIn("maxmemory", snapshot["parameters"])
        self.assertNotIn("requirepass", snapshot["parameters"])
        self.assertNotIn("masterauth", snapshot["parameters"])
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))
        requested = {pattern for call, pattern in client.calls if call == "config_get"}
        self.assertTrue(requested.issubset(set(queries.allowlist("valkey"))))
        self.assertNotIn("*", requested)

    def test_acl_hashes_are_replaced_by_counts(self):
        snapshot = capture_target(target("valkey"), client_factory=factory(self.client()))
        acl = snapshot["objects"]["acl_user:default"]
        self.assertEqual("instance", acl["scope"])
        self.assertEqual(2, acl["password_count"])
        self.assertNotIn("passwords", acl)
        self.assertNotIn("a" * 64, json.dumps(snapshot))

    def test_no_business_key_commands_are_used(self):
        client = self.client()
        capture_target(target("valkey"), client_factory=factory(client))
        self.assertEqual({"config_get", "info", "acl_list", "acl_getuser"},
                         {call for call, _arg in client.calls})

    def test_blocked_config_reports_managed_path(self):
        snapshot = capture_target(target("valkey"), client_factory=factory(self.client(config={})))
        self.assertFalse(snapshot["coverage"]["parameters"]["complete"])
        self.assertIn("valkey_source=elasticache", snapshot["coverage"]["parameters"]["error"])

    def test_empty_acl_never_counts_as_complete(self):
        snapshot = capture_target(target("valkey"), client_factory=factory(self.client(acl={})))
        self.assertFalse(snapshot["coverage"]["instance"]["complete"])

    def test_elasticache_control_plane_capture(self):
        client = FakeElastiCacheClient(
            cluster={"CacheClusterId": "valkey-prod", "Engine": "valkey", "EngineVersion": "7.2",
                     "CacheNodeType": "cache.r7g.large", "TransitEncryptionEnabled": True,
                     "AtRestEncryptionEnabled": True, "AuthTokenEnabled": True,
                     "CacheParameterGroup": {"CacheParameterGroupName": "pg-valkey-7",
                                             "ParameterApplyStatus": "in-sync"}},
            parameters=[{"ParameterName": "maxmemory-policy", "ParameterValue": "volatile-lru",
                         "Source": "user", "IsModifiable": True, "MinimumEngineVersion": "7.0"},
                        {"ParameterName": "requirepass", "ParameterValue": LEAK_LITERAL,
                         "Source": "user", "IsModifiable": True, "MinimumEngineVersion": "7.0"}],
            users=[{"UserId": "app", "UserName": "app", "Status": "active", "Engine": "valkey",
                    "AccessString": "on ~app:* +@read",
                    "Authentication": {"Type": "password", "PasswordCount": 1},
                    "UserGroupIds": ["ug-prod"]}],
            user_groups=[{"UserGroupId": "ug-prod", "Status": "active", "Engine": "valkey",
                          "UserIds": ["app"]}])
        snapshot = capture_target(target("valkey", valkey_source="elasticache",
                                         elasticache_cluster_id="valkey-prod"),
                                  client_factory=factory(client))
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance"}, complete_scopes(snapshot))
        self.assertEqual("volatile-lru", snapshot["parameters"]["maxmemory-policy"]["value"])
        self.assertNotIn("requirepass", snapshot["parameters"])
        self.assertNotIn(LEAK_LITERAL, json.dumps(snapshot, ensure_ascii=False))
        self.assertEqual("in-sync", snapshot["objects"]["cluster:valkey-prod"]["parameter_apply_status"])
        self.assertEqual(1, snapshot["objects"]["user:app"]["password_count"])

    def test_elasticache_describe_failure_is_partial_not_raise(self):
        client = FakeElastiCacheClient(cluster=Exception("AccessDenied: not authorized"), parameters=[])
        snapshot = capture_target(target("valkey", valkey_source="elasticache",
                                         elasticache_replication_group_id="rg-prod"),
                                  client_factory=factory(client))
        assert_contract(self, snapshot)
        self.assertEqual(set(), complete_scopes(snapshot))
        self.assertTrue(snapshot["errors"])


# ─────────────────────────────────────────────────────────────────────────────
# DynamoDB
# ─────────────────────────────────────────────────────────────────────────────
DDB_TABLE = {
    "TableName": "orders", "TableStatus": "ACTIVE",
    "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
    "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}],
    "BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"},
    "ProvisionedThroughput": {"ReadCapacityUnits": 0, "WriteCapacityUnits": 0,
                              "NumberOfDecreasesToday": 3, "LastIncreaseDateTime": "2026-10-17"},
    "TableClassSummary": {"TableClass": "STANDARD"},
    "DeletionProtectionEnabled": True,
    "StreamSpecification": {"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"},
    "SSEDescription": {"Status": "ENABLED", "SSEType": "KMS",
                       "KMSMasterKeyArn": "arn:aws:kms:ap-northeast-2:1:key/abc"},
    "GlobalSecondaryIndexes": [{"IndexName": "gsi_status", "IndexStatus": "ACTIVE",
                                "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
                                "Projection": {"ProjectionType": "ALL"},
                                "ProvisionedThroughput": {"ReadCapacityUnits": 0,
                                                          "WriteCapacityUnits": 0}}],
    "ItemCount": 1234567, "TableSizeBytes": 98765432,
    "TableArn": "arn:aws:dynamodb:ap-northeast-2:1:table/orders",
}


def ddb_target(**options):
    tgt = target("dynamodb", **options)
    tgt["secret_id"] = None
    return tgt


class TestDynamoDb(unittest.TestCase):
    def test_describe_only_capture(self):
        client = FakeDynamoClient(
            {"orders": DDB_TABLE},
            ttl={"orders": {"TimeToLiveStatus": "ENABLED", "AttributeName": "expires_at"}},
            backups={"orders": {"ContinuousBackupsStatus": "ENABLED",
                                "PointInTimeRecoveryDescription": {
                                    "PointInTimeRecoveryStatus": "ENABLED",
                                    "RecoveryPeriodInDays": 35}}})
        snapshot = capture_target(ddb_target(tables=["orders"]), client_factory=factory(client))
        assert_contract(self, snapshot)
        self.assertEqual({"parameters", "instance", "table=orders"}, complete_scopes(snapshot))
        self.assertEqual(40000, snapshot["parameters"]["account_max_read_capacity_units"])
        table = snapshot["objects"]["table:orders"]
        self.assertEqual("table=orders", table["scope"])
        self.assertEqual("PAY_PER_REQUEST", table["billing_mode"])
        self.assertEqual("ENABLED", table["time_to_live"]["status"])
        self.assertEqual("ENABLED", table["continuous_backups"]["pitr_status"])
        self.assertEqual(["gsi_status"], [g["name"] for g in table["global_secondary_indexes"]])
        self.assertTrue(all(call.startswith(("describe_", "list_tables", "list_tags"))
                            for call in client.calls))

    def test_volatile_counters_are_excluded(self):
        client = FakeDynamoClient({"orders": DDB_TABLE})
        snapshot = capture_target(ddb_target(tables=["orders"]), client_factory=factory(client))
        serialized = json.dumps(snapshot)
        for volatile in ("ItemCount", "TableSizeBytes", "NumberOfDecreasesToday",
                         "LastIncreaseDateTime", "1234567", "98765432"):
            self.assertNotIn(volatile, serialized)

    def test_table_listing_truncation_marks_instance_incomplete(self):
        client = FakeDynamoClient({"orders": DDB_TABLE}, listing=(["orders"], True))
        snapshot = capture_target(ddb_target(), client_factory=factory(client))
        self.assertFalse(snapshot["coverage"]["instance"]["complete"])
        self.assertIn("truncated", snapshot["coverage"]["instance"]["error"])
        self.assertTrue(snapshot["coverage"]["table=orders"]["complete"])

    def test_per_table_failure_isolated(self):
        client = FakeDynamoClient({"orders": DDB_TABLE,
                                   "ledger": Exception("AccessDeniedException: not authorized")})
        snapshot = capture_target(ddb_target(tables=["orders", "ledger"]),
                                  client_factory=factory(client))
        self.assertTrue(snapshot["coverage"]["table=orders"]["complete"])
        self.assertFalse(snapshot["coverage"]["table=ledger"]["complete"])
        self.assertIn("table:orders", snapshot["objects"])

    def test_tag_values_are_key_aware_sanitized(self):
        arn = DDB_TABLE["TableArn"]
        client = FakeDynamoClient(
            {"orders": DDB_TABLE},
            tags={arn: [{"Key": "token", "Value": LEAK_LITERAL},
                        {"Key": "db_password", "Value": "abcdef"},
                        {"Key": "owner", "Value": "dbops"}]})
        snapshot = capture_target(ddb_target(tables=["orders"], dynamodb_include_tags=True),
                                  client_factory=factory(client))
        tags = snapshot["objects"]["table:orders"]["tags"]
        self.assertEqual(fingerprint(LEAK_LITERAL), tags["token"])
        self.assertEqual(fingerprint("abcdef"), tags["db_password"])
        self.assertEqual("dbops", tags["owner"])
        serialized = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn(LEAK_LITERAL, serialized)
        self.assertNotIn("abcdef", serialized)

    def test_complete_discovery_records_per_table_membership(self):
        client = FakeDynamoClient({"orders": DDB_TABLE, "ledger": dict(DDB_TABLE, TableName="ledger")})
        snapshot = capture_target(ddb_target(), client_factory=factory(client))
        membership = {key: entry for key, entry in snapshot["objects"].items()
                      if entry["kind"] == "table_membership"}
        self.assertEqual({"catalog_table:ledger", "catalog_table:orders"}, set(membership))
        self.assertEqual({"instance"}, {entry["scope"] for entry in membership.values()})
        self.assertEqual("orders", membership["catalog_table:orders"]["name"])
        self.assertTrue(snapshot["coverage"]["instance"]["complete"])
        # 상세 스코프는 그대로 유지된다.
        self.assertEqual("table=orders", snapshot["objects"]["table:orders"]["scope"])

    def test_explicit_tables_record_no_membership(self):
        client = FakeDynamoClient({"orders": DDB_TABLE})
        snapshot = capture_target(ddb_target(tables=["orders"]), client_factory=factory(client))
        self.assertFalse([key for key in snapshot["objects"] if key.startswith("catalog_table:")])
        self.assertFalse([c for c in client.calls if c.startswith("list_tables")])

    def test_deleted_table_is_an_exact_removed_membership_key(self):
        before = capture_target(
            ddb_target(),
            client_factory=factory(FakeDynamoClient(
                {"orders": DDB_TABLE, "ledger": dict(DDB_TABLE, TableName="ledger")})))
        after = capture_target(ddb_target(),
                               client_factory=factory(FakeDynamoClient({"orders": DDB_TABLE})))
        before_keys = {key for key in before["objects"] if key.startswith("catalog_table:")}
        after_keys = {key for key in after["objects"] if key.startswith("catalog_table:")}
        self.assertEqual({"catalog_table:ledger"}, before_keys - after_keys)
        self.assertTrue(after["coverage"]["instance"]["complete"])
        self.assertNotIn("table=ledger", after["coverage"])

    def test_partial_enumeration_is_never_membership_evidence(self):
        truncated = capture_target(
            ddb_target(dynamodb_max_tables=1),
            client_factory=factory(FakeDynamoClient(
                {"orders": DDB_TABLE}, listing=(["orders"], True))))
        self.assertFalse([key for key in truncated["objects"] if key.startswith("catalog_table:")])
        self.assertFalse(truncated["coverage"]["instance"]["complete"])
        self.assertIn("dynamodb_max_tables", truncated["coverage"]["instance"]["error"])

        failed = capture_target(
            ddb_target(),
            client_factory=factory(FakeDynamoClient(
                {}, listing=Exception("AccessDeniedException: not authorized to ListTables"))))
        self.assertFalse([key for key in failed["objects"] if key.startswith("catalog_table:")])
        self.assertFalse(failed["coverage"]["instance"]["complete"])

    def test_membership_over_object_budget_marks_instance_incomplete(self):
        tables = {f"t{index:03d}": dict(DDB_TABLE, TableName=f"t{index:03d}") for index in range(5)}
        snapshot = capture_target(ddb_target(max_objects_per_scope=3),
                                  client_factory=factory(FakeDynamoClient(tables)))
        self.assertFalse(snapshot["coverage"]["instance"]["complete"])
        self.assertIn("truncated", snapshot["coverage"]["instance"]["error"])
        kept = [key for key in snapshot["objects"] if key.startswith("catalog_table:")]
        self.assertLess(len(kept), len(tables))  # 부분 멤버십은 남지만 스코프는 incomplete

    def test_tags_are_opt_in(self):
        client = FakeDynamoClient({"orders": DDB_TABLE})
        snapshot = capture_target(ddb_target(tables=["orders"]), client_factory=factory(client))
        self.assertNotIn("tags", snapshot["objects"]["table:orders"])
        self.assertFalse([c for c in client.calls if c.startswith("list_tags")])


# ─────────────────────────────────────────────────────────────────────────────
# 계약 / 설정 / 보안 공통
# ─────────────────────────────────────────────────────────────────────────────
class TestTagPagination(unittest.TestCase):
    """list_tags 의 NextToken 루프가 협조적 마감시한을 존중하는지 (boto3 없이 루프만 시험)."""

    class FakeBoto:
        def __init__(self):
            self.pages = 0

        def list_tags_of_resource(self, **kwargs):
            self.pages += 1
            return {"Tags": [{"Key": f"k{self.pages}", "Value": "v"}],
                    "NextToken": "t" if self.pages < 3 else None}

    def adapter(self, check):
        instance = object.__new__(adapters.DynamoDbAdapter)
        instance._deadline_check = check
        instance._client = self.FakeBoto()
        return instance

    def test_expired_deadline_stops_before_first_page(self):
        def expired():
            raise adapters.AdapterError("timeout", "capture deadline exceeded")

        instance = self.adapter(expired)
        with self.assertRaises(adapters.AdapterError):
            instance.list_tags("arn:aws:dynamodb:ap-northeast-2:1:table/orders")
        self.assertEqual(0, instance._client.pages)

    def test_live_deadline_follows_all_pages(self):
        instance = self.adapter(lambda: None)
        tags = instance.list_tags("arn:aws:dynamodb:ap-northeast-2:1:table/orders")
        self.assertEqual(3, instance._client.pages)
        self.assertEqual(["k1", "k2", "k3"], [tag["Key"] for tag in tags])


class TestContractAndConfig(unittest.TestCase):
    def test_validate_options_public_api(self):
        resolved = validate_options("mysql", {"databases": ["appdb"]})
        self.assertEqual(["appdb"], list(resolved["databases"]))
        self.assertEqual(5000, resolved["max_objects_per_scope"])
        self.assertTrue(resolved["tls_required"])
        self.assertEqual(validate_options("valkey"), validate_options("valkey", {}))
        with self.assertRaises(CaptureConfigError):
            validate_options("mysql", {"databse": ["appdb"]})
        with self.assertRaises(CaptureConfigError):
            validate_options("cassandra", {})

    def test_mysql_tables_query_uses_only_existing_information_schema_columns(self):
        # MySQL 8.0 I_S.TABLES 공식 컬럼 집합(upstream sql/dd/impl/system_views/tables.h).
        # TABLESPACE_NAME 은 PARTITIONS/FILES 에만 있고 TABLES 에는 없다.
        is_tables_columns = {
            "table_catalog", "table_schema", "table_name", "table_type", "engine", "version",
            "row_format", "table_rows", "avg_row_length", "data_length", "max_data_length",
            "index_length", "data_free", "auto_increment", "create_time", "update_time",
            "check_time", "table_collation", "checksum", "create_options", "table_comment",
        }
        sql = queries.get("mysql", "tables")
        selected = re.search(r"SELECT (.+?) FROM", sql, re.S).group(1)
        projected = {c.strip().lower() for c in selected.split(",")}
        self.assertTrue(projected, sql)
        self.assertEqual(set(), projected - is_tables_columns)

    def test_sanitize_value_recurses_nested_keyed_structures(self):
        cleaned = sanitize_value({
            "users": [{"name": "app", "password": FAKE_USER_PW, "auth_string": "zzz"}],
            "nested": {"outer": {"api_key": "abcdef", "note": "plain"}},
        })
        self.assertEqual(fingerprint("abcdef"), cleaned["users"][0]["password"])
        self.assertEqual(fingerprint("zzz"), cleaned["users"][0]["auth_string"])
        self.assertEqual(fingerprint("abcdef"), cleaned["nested"]["outer"]["api_key"])
        self.assertEqual("plain", cleaned["nested"]["outer"]["note"])
        self.assertNotIn("abcdef", json.dumps(cleaned))

    def test_column_default_rules(self):
        options = {"include_masked_definitions": False, "max_definition_chars": 2000}
        self.assertIsNone(column_default("qty", None, options))
        self.assertIsNone(column_default("qty", "   ", options))
        self.assertEqual("NULL", column_default("qty", "NULL", options))
        self.assertEqual("CURRENT_TIMESTAMP(6)", column_default("ts", "CURRENT_TIMESTAMP(6)", options))
        self.assertRegex(column_default("note", "abcdef", options), r"^<expr:sha256=")
        self.assertRegex(column_default("token", "abcdef", options), r"^<redacted:secret-name:sha256=")
        # 마스킹 옵트인에서도 안전식 밖 DEFAULT 는 지문만 남는다(임의 식 문자열 미노출).
        masked = column_default("note", "('abcdef')",
                                {"include_masked_definitions": True, "max_definition_chars": 2000})
        self.assertNotIn("abcdef", masked)
        self.assertRegex(masked, r"^<expr:sha256=[0-9a-f]{16}>$")
        self.assertNotEqual(column_default("note", "a", options), column_default("note", "b", options))

    def test_unknown_engine_and_option_fail_closed(self):
        with self.assertRaises(CaptureConfigError):
            capture_target(target("cassandra"), client_factory=factory(None))
        with self.assertRaises(CaptureConfigError):
            capture_target(target("mysql", databases=["appdb"], turbo=True),
                           client_factory=factory(None))

    def test_sql_engines_require_explicit_scopes(self):
        for engine, option in (("mysql", "databases"), ("postgresql", "databases"),
                               ("sqlserver", "databases"), ("oracle", "schemas")):
            with self.subTest(engine=engine):
                with self.assertRaises(CaptureConfigError) as ctx:
                    capture_target(target(engine), client_factory=factory(None))
                self.assertIn(option, str(ctx.exception))

    def test_scope_count_is_bounded(self):
        with self.assertRaises(CaptureConfigError):
            capture_target(target("mysql", databases=[f"db{i}" for i in range(5)], max_databases=3),
                           client_factory=factory(None))

    def test_connection_failure_raises_sanitized_classification(self):
        def failing(engine, tgt, options):
            raise adapters.AdapterError("auth_failed", "mysql connect")

        with self.assertRaises(CaptureFailed) as ctx:
            capture_target(target("mysql", databases=["appdb"]), client_factory=failing)
        self.assertIn("auth_failed", str(ctx.exception))

    def test_raised_failure_carries_no_driver_text(self):
        def failing(engine, tgt, options):
            raise Exception(f"Access denied for user 'agent'@'10.0.0.1' (password: {LEAK_LITERAL})")

        with self.assertRaises(CaptureFailed) as ctx:
            capture_target(target("mysql", databases=["appdb"]), client_factory=failing)
        self.assertEqual("auth_failed", str(ctx.exception))
        self.assertNotIn(LEAK_LITERAL, str(ctx.exception))

    def test_deadline_is_total_not_per_query(self):
        deadline = _Deadline(60)
        deadline._expires -= 61
        with self.assertRaises(adapters.AdapterError) as ctx:
            deadline.check()
        self.assertEqual("timeout", ctx.exception.code)
        self.assertIn("60s", ctx.exception.detail)

    def test_timeout_bounds_are_enforced(self):
        for value in (0, -1, 601, True, "60"):
            with self.subTest(value=value):
                tgt = dict(target("mysql", databases=["appdb"]), timeout_seconds=value)
                with self.assertRaises(adapters.AdapterError):
                    capture_target(tgt, client_factory=factory(FakeSqlClient("mysql", MYSQL_FULL)))

    def test_sanitize_helpers(self):
        first = sanitize_parameter("admin_password", LEAK_LITERAL)[1]
        self.assertEqual(first, sanitize_parameter("admin_password", LEAK_LITERAL)[1])
        self.assertNotEqual(first, sanitize_parameter("admin_password", "different-secret")[1])
        self.assertNotIn(LEAK_LITERAL, first)
        self.assertEqual(REDACTED_NAME, sanitize_parameter("admin_password", None)[1])
        self.assertEqual(REDACTED_NAME, sanitize_parameter("admin_password", "")[1])
        self.assertEqual(("max_connections", "500"), sanitize_parameter("max_connections", "500"))
        self.assertEqual(fingerprint(LEAK_LITERAL), sanitize_parameter("admin_password", LEAK_LITERAL)[1])
        self.assertEqual(REDACTED_VALUE,
                         sanitize_parameter("report_host", f"redis://u:{LEAK_LITERAL}@h:6379")[1])
        self.assertEqual('WHERE a = ? AND b = ?', mask_literals("WHERE a = 'x' AND b = \"y\""))
        self.assertEqual("$$?$$", mask_literals("$body$ secret $body$"))
        body = body_definition(f"SELECT '{LEAK_LITERAL}'",
                               {"include_masked_definitions": False, "max_definition_chars": 2000})
        self.assertNotIn(LEAK_LITERAL, json.dumps(body))
        self.assertEqual(len(f"SELECT '{LEAK_LITERAL}'"), body["definition_chars"])

    def test_queries_are_read_only_by_construction(self):
        for engine in ("mysql", "postgresql", "sqlserver", "oracle"):
            for name, sql in queries.load(engine).items():
                with self.subTest(engine=engine, query=name):
                    self.assertRegex(sql.strip(), r"(?is)^(select|with|show)\b")
                    self.assertNotIn(";", sql)

    def test_collectors_never_write_files(self):
        root = os.path.join(os.path.dirname(__file__), "..", "daily")
        for module in ("collectors.py", "adapters.py"):
            with open(os.path.join(root, module), encoding="utf-8") as handle:
                source = handle.read()
            with self.subTest(module=module):
                for forbidden in ("open(", "write_text", "os.remove", "shutil", "tempfile"):
                    self.assertNotIn(forbidden, source)

    def test_probe_driver_reports_unavailable_engines(self):
        self.assertIn("available", adapters.probe_driver("mysql"))
        self.assertFalse(adapters.probe_driver("cassandra")["available"])


if __name__ == "__main__":
    unittest.main()
