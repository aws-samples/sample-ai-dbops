"""daily.scoped_capture: selective components, same-session role/identity, fail-closed primary.

Mocked clients only (client_factory injection); sockets are blocked for the whole module.
"""
from __future__ import annotations

import copy
import os
import re
import socket
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from daily import adapters, collectors, engine, queries  # noqa: E402
from daily.collectors import CaptureConfigError, CaptureFailed  # noqa: E402
from daily.scoped_capture import (  # noqa: E402
    NOT_COLLECTED_PREFIX,
    ScopedCaptureRejected,
    ScopedCaptureUnsupported,
    capture_component,
    probe_node,
)

LEAK_LITERAL = "Sup3rSecret!Passw0rd"
SM_REF = "ref/x"  # Secrets Manager 참조 이름(자격증명 아님)


@pytest.fixture(autouse=True)
def _deny_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("network access attempted in a mocked test")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


PARAMETER_QUERIES = {"parameters", "system_parameters"}
PROBE_QUERIES = {"identity", "aurora_identity", "aurora_writer", "group_replication_member",
                 "group_replication_mode", "replication_channels", "role_probe", "system_identifier",
                 "database_role"}


class Sequence:
    """Per-call responses: the n-th call uses item n, the last item repeats."""

    def __init__(self, *items):
        self.items = items


class FakeSql:
    def __init__(self, eng, responses):
        self.engine = eng
        self.responses = responses
        self.calls: list[tuple] = []
        self.counts: dict[str, int] = {}
        self.closed = False
        self._by_text = {self._norm(t): n for n, t in queries.load(eng).items()}

    @staticmethod
    def _norm(text):
        return re.sub(r"\[[^\]]+\]\.sys\.", "[{db}].sys.", text).strip()

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        name = self._by_text.get(self._norm(sql))
        assert name, f"undeclared SQL: {sql[:60]!r}"
        self.calls.append((name, params, database))
        n = self.counts.get(name, 0)
        self.counts[name] = n + 1
        value = self.responses.get(name, [])
        if isinstance(value, Sequence):
            value = value.items[min(n, len(value.items) - 1)]
        if isinstance(value, BaseException):
            raise value
        return [dict(r) for r in value]

    def names(self):
        return [c[0] for c in self.calls]

    def close(self):
        self.closed = True


VALKEY_CONFIG = {"maxmemory-policy": "allkeys-lru", "requirepass": LEAK_LITERAL}


class FakeValkey:
    source = "redis_protocol"

    def __init__(self, run_ids=("r1",), role="master"):
        self.run_ids, self.role, self.n, self.calls = list(run_ids), role, 0, []

    def config_get(self, pattern):
        self.calls.append(("config_get", pattern))
        return {pattern: VALKEY_CONFIG[pattern]} if pattern in VALKEY_CONFIG else {}

    def info(self, section):
        self.calls.append(("info", section))
        if section == "server":
            rid = self.run_ids[min(self.n, len(self.run_ids) - 1)]
            self.n += 1
            return {"run_id": rid, "redis_version": "7.2"}
        if section == "replication":
            return {"role": self.role}
        return {}

    def acl_users(self):
        raise AssertionError("ACL must not be queried by the parameters component")

    def module_list(self):
        raise AssertionError("modules must not be queried by the parameters component")

    def close(self):
        pass


def factory_for(client, seen=None):
    def factory(eng, target, options):
        if seen is not None:
            seen.append((eng, copy.deepcopy(target), dict(options)))
        return client
    return factory


def node(eng, **kw):
    base = {"id": f"{eng}-1", "name": f"{eng} one", "engine": eng, "region": "ap-northeast-2",
            "endpoint": {"host": f"{eng}.example.internal", "port": 1234}, "secret_id": SM_REF,
            "database": "app", "options": {}, "parameters_enabled": True, "accessible": True,
            "unavailable_reason": "", "deployment": "self_managed"}
    base.update(kw)
    return base


def mysql_responses(**over):
    r = {
        "identity": [{"server_uuid": "uuid-a", "hostname": "h1", "port": 3306}],
        "group_replication_member": [{"member_id": "uuid-a", "member_role": "PRIMARY", "member_state": "ONLINE"}],
        "group_replication_mode": [{"variable_value": "ON"}],
        "replication_channels": [],
        "parameters": [{"variable_name": "max_connections", "value": "500"},
                       {"variable_name": "admin_password", "value": LEAK_LITERAL}],
        "visibility": [{"grants": "GRANT SELECT ON *.* TO `ro`@`%`"}],
        "schemata": [{"schema_name": "app", "default_character_set_name": "utf8mb4",
                      "default_collation_name": "utf8mb4_0900_ai_ci"}],
        "tables": [{"table_name": "t1", "table_type": "BASE TABLE", "engine": "InnoDB"}],
    }
    r.update(over)
    return r


MYSQL_SCHEMA_QUERIES = {"visibility", "schemata", "tables", "columns", "statistics", "table_constraints",
                        "referential_constraints", "partitions", "views", "routines", "triggers", "events",
                        "schema_privileges", "table_privileges", "users", "user_privileges"}


# ─────────────────────────────────────────────────────────────────────────────
# MySQL
# ─────────────────────────────────────────────────────────────────────────────
def test_mysql_parameters_runs_no_schema_queries_and_is_legacy_valid():
    client = FakeSql("mysql", mysql_responses())
    out = capture_component(node("mysql"), "parameters", client_factory=factory_for(client))
    assert set(client.names()) & MYSQL_SCHEMA_QUERIES == set()
    assert "parameters" in client.names()
    snap = out["snapshot"]
    assert set(snap["coverage"]) == {"parameters"} and snap["coverage"]["parameters"]["complete"]
    assert snap["objects"] == {}
    assert snap["parameters"]["max_connections"] == "500"
    assert LEAK_LITERAL not in repr(out)
    assert out["identity"] == "mysql:server_uuid=uuid-a" and out["role"] == "primary"
    engine.validate_snapshot(snap, "mysql")
    assert client.closed


def test_mysql_schema_runs_no_parameter_or_instance_queries():
    client = FakeSql("mysql", mysql_responses())
    out = capture_component(node("mysql"), "schema", require_primary=True, client_factory=factory_for(client))
    names = set(client.names())
    assert not names & PARAMETER_QUERIES
    assert not names & {"users", "user_privileges"}
    cov = out["snapshot"]["coverage"]
    assert set(cov) == {"parameters", "database=app"}
    assert cov["database=app"]["complete"] is True
    assert cov["parameters"]["complete"] is False
    assert cov["parameters"]["error"].startswith(NOT_COLLECTED_PREFIX + "schema")
    assert {o["scope"] for o in out["snapshot"]["objects"].values()} == {"database=app"}
    assert any("instance-level" in n for n in out["limitations"])
    engine.validate_snapshot(out["snapshot"], "mysql")


def test_mysql_role_probes_run_before_and_after_on_same_client():
    client = FakeSql("mysql", mysql_responses())
    capture_component(node("mysql"), "schema", require_primary=True, client_factory=factory_for(client))
    names = client.names()
    assert names[0] == "identity" and names.count("identity") == 2
    last_identity = len(names) - 1 - names[::-1].index("identity")
    assert 0 < names.index("visibility") < names.index("tables") < last_identity


def test_mysql_self_managed_async_is_unknown_and_never_primary():
    resp = mysql_responses(group_replication_member=[], replication_channels=[])
    probed = probe_node(node("mysql"), client_factory=factory_for(FakeSql("mysql", resp)))
    assert probed["role"] == "unknown"
    assert any("read_only" in n and "not treated as authority" in n for n in probed["limitations"])
    client = FakeSql("mysql", resp)
    with pytest.raises(ScopedCaptureRejected) as exc:
        capture_component(node("mysql"), "schema", require_primary=True, client_factory=factory_for(client))
    assert exc.value.code.startswith("not_primary: role=unknown")
    assert not set(client.names()) & MYSQL_SCHEMA_QUERIES  # rejected before any catalog query


def test_mysql_async_replica_channel_is_secondary():
    on = mysql_responses(group_replication_member=[], replication_channels=[{"channel_name": "", "service_state": "ON"}])
    assert probe_node(node("mysql"), client_factory=factory_for(FakeSql("mysql", on)))["role"] == "secondary"
    off = mysql_responses(group_replication_member=[], replication_channels=[{"channel_name": "", "service_state": "OFF"}])
    assert probe_node(node("mysql"), client_factory=factory_for(FakeSql("mysql", off)))["role"] == "unknown"


def test_mysql_group_replication_secondary_multi_primary_and_bad_state():
    def role(**over):
        return probe_node(node("mysql"), client_factory=factory_for(FakeSql("mysql", mysql_responses(**over))))["role"]
    assert role(group_replication_member=[{"member_id": "uuid-a", "member_role": "SECONDARY",
                                            "member_state": "ONLINE"}]) == "secondary"
    assert role(group_replication_mode=[{"variable_value": "OFF"}]) == "unknown"
    assert role(group_replication_mode=[]) == "unknown"
    assert role(group_replication_member=[{"member_id": "uuid-a", "member_role": "PRIMARY",
                                            "member_state": "RECOVERING"}]) == "unknown"


def test_mysql_standalone_deployment():
    out = capture_component(node("mysql", deployment="standalone"), "schema", client_factory=factory_for(
        FakeSql("mysql", mysql_responses(group_replication_member=[]))))
    assert out["role"] == "standalone"
    with pytest.raises(ScopedCaptureRejected):
        capture_component(node("mysql", deployment="standalone"), "schema", require_primary=True,
                          client_factory=factory_for(FakeSql("mysql", mysql_responses(group_replication_member=[]))))


def test_aurora_mysql_writer_reader_and_disagreement():
    def run(ro, session):
        resp = mysql_responses(aurora_identity=[{"aurora_server_id": "db-inst-1", "innodb_read_only": ro}],
                               aurora_writer=[{"server_id": "db-inst-1", "session_id": session}])
        client = FakeSql("mysql", resp)
        res = probe_node(node("mysql", deployment="aurora"), client_factory=factory_for(client))
        assert "identity" not in client.names()  # aurora identity is the instance id, not hostname/uuid
        assert ("aurora_writer", ("db-inst-1",), None) in client.calls
        return res
    assert run(0, "MASTER_SESSION_ID") == {"identity": "aurora-mysql:instance=db-inst-1", "role": "primary",
                                           "limitations": []}
    assert run(1, "abcd-1234")["role"] == "secondary"
    assert run(0, "abcd-1234")["role"] == "unknown"


def test_failover_during_capture_identity_changes_rejects():
    for component, primary in (("parameters", False), ("schema", True)):
        ident = Sequence([{"server_uuid": "uuid-a"}], [{"server_uuid": "uuid-b"}])
        client = FakeSql("mysql", mysql_responses(identity=ident))
        with pytest.raises(ScopedCaptureRejected) as exc:
            capture_component(node("mysql"), component, require_primary=primary, client_factory=factory_for(client))
        assert exc.value.code.startswith("identity_changed")
        assert client.closed


def test_role_flip_after_primary_capture_rejects():
    def flip():
        return Sequence([{"member_id": "uuid-a", "member_role": "PRIMARY", "member_state": "ONLINE"}],
                        [{"member_id": "uuid-a", "member_role": "SECONDARY", "member_state": "ONLINE"}])
    client = FakeSql("mysql", mysql_responses(group_replication_member=flip()))
    with pytest.raises(ScopedCaptureRejected) as exc:
        capture_component(node("mysql"), "schema", require_primary=True, client_factory=factory_for(client))
    assert exc.value.code == "not_primary: role=secondary after capture"
    assert "tables" in client.names()  # flip detected after the catalog queries ran
    out = capture_component(node("mysql"), "parameters", client_factory=factory_for(
        FakeSql("mysql", mysql_responses(group_replication_member=flip()))))
    assert out["role"] == "secondary"
    assert "role changed during capture: primary -> secondary" in out["limitations"]


def test_permission_denied_on_role_and_identity():
    def denied():
        return RuntimeError(f"(1142) SELECT command denied for ro near {LEAK_LITERAL}")
    probed = probe_node(node("mysql"), client_factory=factory_for(
        FakeSql("mysql", mysql_responses(group_replication_member=denied()))))
    assert probed == {"identity": "mysql:server_uuid=uuid-a", "role": "unknown",
                      "limitations": ["role: permission_denied"]}
    with pytest.raises(ScopedCaptureRejected):
        capture_component(node("mysql"), "schema", require_primary=True, client_factory=factory_for(
            FakeSql("mysql", mysql_responses(group_replication_member=denied()))))
    client = FakeSql("mysql", mysql_responses(identity=denied()))
    with pytest.raises(ScopedCaptureRejected) as exc:
        capture_component(node("mysql"), "parameters", client_factory=factory_for(client))
    assert exc.value.code.startswith("identity_unknown")
    assert LEAK_LITERAL not in str(exc.value)
    assert "parameters" not in client.names()


def test_connect_failure_is_classified_without_secret():
    def boom(*_a):
        raise RuntimeError(f"Access denied for user 'ro' (using password: {LEAK_LITERAL}) (1045)")
    with pytest.raises(CaptureFailed) as exc:
        capture_component(node("mysql"), "parameters", client_factory=boom)
    assert LEAK_LITERAL not in str(exc.value) and "auth_failed" in str(exc.value)
    probed = probe_node(node("mysql"), client_factory=boom)
    assert probed["role"] == "unknown" and LEAK_LITERAL not in repr(probed)


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL
# ─────────────────────────────────────────────────────────────────────────────
def pg_settings(pending=False, timeout="60000"):
    return [
        {"name": "shared_buffers", "setting": "16384", "unit": "8kB", "source": "configuration file",
         "pending_restart": pending, "context": "postmaster"},
        {"name": "statement_timeout", "setting": timeout, "unit": "ms", "source": "client",
         "pending_restart": False, "context": "user"},
        {"name": "work_mem", "setting": "8192", "unit": "kB", "source": "user", "pending_restart": False},
        {"name": "max_connections", "setting": "200", "unit": None, "source": "configuration file"},
    ]


def pg_responses(**over):
    r = {"role_probe": [{"in_recovery": False, "server_addr": "10.0.0.5", "server_port": 5432}],
         "system_identifier": [{"system_identifier": "7300000000000000001"}],
         "visibility": [{"is_superuser": False, "read_all_settings": True}],
         "parameters": pg_settings()}
    r.update(over)
    return r


def test_postgresql_parameters_applied_values_and_observer_overrides():
    client = FakeSql("postgresql", pg_responses())
    seen = []
    out = capture_component(node("postgresql"), "parameters", client_factory=factory_for(client, seen))
    params = out["snapshot"]["parameters"]
    assert params["shared_buffers"] == {"value": "16384", "unit": "8kB"}
    assert params["max_connections"] == "200"
    assert params["statement_timeout"] == "<not_observable:session_scoped>"
    assert params["work_mem"] == "<not_observable:session_scoped>"
    assert any("statement_timeout" in n and "work_mem" in n for n in out["limitations"])
    assert out["identity"] == "postgresql:sysid=7300000000000000001;addr=10.0.0.5;port=5432"
    assert out["role"] == "primary"
    assert seen[0][1]["options"]["parameters_database"] == "app"
    assert {c[2] for c in client.calls if c[0] in PROBE_QUERIES} == {"app"}
    assert not set(client.names()) & {"roles", "databases", "relations", "columns", "schemas"}


def test_postgresql_pending_restart_or_observer_timeout_change_is_not_an_applied_diff():
    a = capture_component(node("postgresql"), "parameters",
                          client_factory=factory_for(FakeSql("postgresql", pg_responses())))
    b = capture_component(node("postgresql"), "parameters", client_factory=factory_for(
        FakeSql("postgresql", pg_responses(parameters=pg_settings(pending=True, timeout="120000")))))
    assert a["snapshot"]["parameters"] == b["snapshot"]["parameters"]


def test_postgresql_schema_primary_same_database_session():
    client = FakeSql("postgresql", pg_responses())
    out = capture_component(node("postgresql"), "schema", require_primary=True, client_factory=factory_for(client))
    assert not set(client.names()) & ({"visibility", "roles", "databases"} | PARAMETER_QUERIES)
    assert {c[2] for c in client.calls} == {"app"}
    assert out["snapshot"]["coverage"]["database=app"]["complete"]


def test_postgresql_standby_and_identity_denied():
    standby = pg_responses(role_probe=[{"in_recovery": True, "server_addr": "10.0.0.6", "server_port": 5432}])
    with pytest.raises(ScopedCaptureRejected) as exc:
        capture_component(node("postgresql"), "schema", require_primary=True,
                          client_factory=factory_for(FakeSql("postgresql", standby)))
    assert exc.value.code.startswith("not_primary: role=secondary")
    no_sysid = pg_responses(system_identifier=RuntimeError("permission denied for function pg_control_system"))
    probed = probe_node(node("postgresql"), client_factory=factory_for(FakeSql("postgresql", no_sysid)))
    assert probed["identity"] is None and probed["role"] == "primary"
    with pytest.raises(ScopedCaptureRejected):
        capture_component(node("postgresql"), "parameters",
                          client_factory=factory_for(FakeSql("postgresql", no_sysid)))


def test_aurora_postgresql_identity_and_writer():
    resp = pg_responses(aurora_identity=[{"instance_id": "apg-1"}],
                        aurora_writer=[{"server_id": "apg-1", "session_id": "MASTER_SESSION_ID"}])
    n = node("postgresql", deployment="aurora")
    assert probe_node(n, client_factory=factory_for(FakeSql("postgresql", resp))) == {
        "identity": "aurora-postgresql:instance=apg-1", "role": "primary", "limitations": []}
    resp["role_probe"] = [{"in_recovery": True, "server_addr": "x", "server_port": 5432}]
    assert probe_node(n, client_factory=factory_for(FakeSql("postgresql", resp)))["role"] == "unknown"


def test_postgresql_parameters_database_cannot_divert():
    with pytest.raises(CaptureConfigError):
        capture_component(node("postgresql", options={"parameters_database": "other"}), "parameters",
                          client_factory=factory_for(FakeSql("postgresql", pg_responses())))


# ─────────────────────────────────────────────────────────────────────────────
# SQL Server
# ─────────────────────────────────────────────────────────────────────────────
DB_ROLE = {"name": "app", "state_desc": "ONLINE", "replica_id": "rep-1", "mirroring_guid": None,
           "mirroring_role_desc": None, "hadr_role": "PRIMARY"}


def ss_responses(**over):
    r = {"identity": [{"server_name": "EC2AMAZ-A", "physical_host": "EC2AMAZ-A", "hadr_enabled": 1}],
         "database_role": [DB_ROLE],
         "visibility": [{"is_sysadmin": 0, "view_any_definition": 1}],
         "parameters": [{"name": "max degree of parallelism", "value": 8, "value_in_use": 4,
                         "is_dynamic": True, "is_advanced": True}],
         "db_objects": [{"schema_name": "dbo", "object_name": "t1", "type_desc": "USER_TABLE"}]}
    r.update(over)
    return r


def test_sqlserver_roles_per_database():
    def role(**db):
        resp = ss_responses(database_role=[dict(DB_ROLE, **db)])
        return probe_node(node("sqlserver", deployment="rds_sqlserver"),
                          client_factory=factory_for(FakeSql("sqlserver", resp)))["role"]
    assert role() == "primary"
    assert role(hadr_role="SECONDARY") == "secondary"
    assert role(hadr_role=None) == "unknown"
    assert role(hadr_role="RESOLVING") == "unknown"
    assert role(replica_id=None, mirroring_guid="g", mirroring_role_desc="PRINCIPAL") == "primary"
    assert role(replica_id=None, mirroring_guid="g", mirroring_role_desc="MIRROR") == "secondary"
    assert role(replica_id=None) == "standalone"
    assert role(state_desc="RESTORING") == "unknown"


def test_sqlserver_schema_primary_and_standalone_rejected_for_primary_only():
    client = FakeSql("sqlserver", ss_responses())
    out = capture_component(node("sqlserver", deployment="rds_sqlserver"), "schema", require_primary=True,
                            client_factory=factory_for(client))
    assert not set(client.names()) & (PARAMETER_QUERIES | {"server_principals", "databases"})
    assert ("database_role", ("app",), None) in client.calls
    assert out["identity"] == "sqlserver:server=EC2AMAZ-A;host=EC2AMAZ-A"
    assert set(out["snapshot"]["coverage"]) == {"parameters", "database=app"}
    standalone = ss_responses(database_role=[dict(DB_ROLE, replica_id=None)])
    with pytest.raises(ScopedCaptureRejected):
        capture_component(node("sqlserver"), "schema", require_primary=True,
                          client_factory=factory_for(FakeSql("sqlserver", standalone)))
    out = capture_component(node("sqlserver", deployment="standalone"), "schema",
                            client_factory=factory_for(FakeSql("sqlserver", standalone)))
    assert out["role"] == "standalone"


def test_sqlserver_configured_only_change_is_not_an_applied_diff():
    a = capture_component(node("sqlserver"), "parameters",
                          client_factory=factory_for(FakeSql("sqlserver", ss_responses())))
    changed = ss_responses(parameters=[{"name": "max degree of parallelism", "value": 2, "value_in_use": 4,
                                        "is_dynamic": False, "is_advanced": True}])
    b = capture_component(node("sqlserver"), "parameters", client_factory=factory_for(FakeSql("sqlserver", changed)))
    assert a["snapshot"]["parameters"] == b["snapshot"]["parameters"] == {"max degree of parallelism": 4}
    client = FakeSql("sqlserver", ss_responses())
    capture_component(node("sqlserver"), "parameters", client_factory=factory_for(client))
    assert not set(client.names()) & {"visibility", "db_objects", "server_principals"}


def test_sqlserver_inaccessible_rds_standby_reports_limitation_without_connecting():
    n = node("sqlserver", deployment="rds_sqlserver", accessible=False,
             unavailable_reason="RDS Multi-AZ standby is not reachable")

    def never(*_a):
        raise AssertionError("must not connect to an inaccessible node")
    out = capture_component(n, "parameters", client_factory=never)
    cov = out["snapshot"]["coverage"]["parameters"]
    assert cov["complete"] is False and cov["error"].startswith("node_inaccessible: RDS Multi-AZ standby")
    assert out["identity"] is None and out["role"] == "unknown"
    assert any("node_inaccessible" in item for item in out["limitations"])
    engine.validate_snapshot(out["snapshot"], "sqlserver")
    with pytest.raises(ScopedCaptureRejected):
        capture_component(n, "schema", require_primary=True, client_factory=never)
    assert probe_node(n, client_factory=never)["role"] == "unknown"


# ─────────────────────────────────────────────────────────────────────────────
# Oracle
# ─────────────────────────────────────────────────────────────────────────────
ORA_ROLE = {"dbid": 123, "db_unique_name": "ORCL_A", "database_role": "PRIMARY", "open_mode": "READ WRITE",
            "instance_name": "ORCL1", "instance_number": 1}


def ora_responses(**over):
    r = {"role_probe": [ORA_ROLE],
         "visibility": [{"grant_name": "SELECT ANY DICTIONARY"}],
         "system_parameters": [{"name": "processes", "value": "300", "display_value": "300",
                                "isdefault": "FALSE", "ismodified": "FALSE"}],
         "parameters": AssertionError("session-level v$parameter must not be used"),
         "tables": [{"table_name": "T1"}]}
    r.update(over)
    return r


def ora_node(**kw):
    return node("oracle", database="ORCLPDB", options={"schemas": ["APP"]}, **kw)


def test_oracle_parameters_use_system_parameters_only():
    client = FakeSql("oracle", ora_responses())
    out = capture_component(ora_node(), "parameters", client_factory=factory_for(client))
    assert out["snapshot"]["parameters"] == {"processes": "300"}
    assert "parameters" not in client.names()
    assert not set(client.names()) & {"users", "tables", "tab_columns"}
    assert out["identity"] == "oracle:db_unique_name=ORCL_A;instance=ORCL1;dbid=123"


def test_oracle_schema_primary_standby_and_open_mode():
    client = FakeSql("oracle", ora_responses())
    out = capture_component(ora_node(), "schema", require_primary=True, client_factory=factory_for(client))
    assert not set(client.names()) & (PARAMETER_QUERIES | {"users", "profiles"})
    assert set(out["snapshot"]["coverage"]) == {"parameters", "schema=APP"}
    standby = ora_responses(role_probe=[dict(ORA_ROLE, database_role="PHYSICAL STANDBY",
                                             open_mode="READ ONLY WITH APPLY")])
    with pytest.raises(ScopedCaptureRejected):
        capture_component(ora_node(), "schema", require_primary=True,
                          client_factory=factory_for(FakeSql("oracle", standby)))
    mounted = ora_responses(role_probe=[dict(ORA_ROLE, open_mode="MOUNTED")])
    assert probe_node(ora_node(), client_factory=factory_for(FakeSql("oracle", mounted)))["role"] == "unknown"


def test_oracle_schema_requires_explicit_schemas():
    with pytest.raises(CaptureConfigError):
        capture_component(node("oracle"), "schema", client_factory=factory_for(FakeSql("oracle", ora_responses())))


# ─────────────────────────────────────────────────────────────────────────────
# Valkey / DynamoDB
# ─────────────────────────────────────────────────────────────────────────────
def test_valkey_parameters_identity_run_id_and_restart_rejects():
    client = FakeValkey()
    out = capture_component(node("valkey", database=None), "parameters", client_factory=factory_for(client))
    assert out["identity"] == "valkey:endpoint=valkey.example.internal:1234;run_id=r1"
    assert out["snapshot"]["parameters"]["maxmemory-policy"] == "allkeys-lru"
    assert LEAK_LITERAL not in repr(out)
    assert any("run_id" in item for item in out["limitations"])
    with pytest.raises(ScopedCaptureRejected) as exc:
        capture_component(node("valkey", database=None), "parameters",
                          client_factory=factory_for(FakeValkey(run_ids=("r1", "r2"))))
    assert exc.value.code.startswith("identity_changed")


def test_unsupported_paths_are_explicit():
    with pytest.raises(ScopedCaptureUnsupported):
        capture_component(node("valkey"), "schema", client_factory=factory_for(FakeValkey()))
    with pytest.raises(ScopedCaptureUnsupported) as exc:
        capture_component(node("valkey", options={"valkey_source": "elasticache", "elasticache_cluster_id": "c1"}),
                          "parameters", client_factory=factory_for(FakeValkey()))
    assert "not proven applied" in exc.value.code
    for component in ("parameters", "schema"):
        with pytest.raises(ScopedCaptureUnsupported):
            capture_component(node("dynamodb"), component, client_factory=factory_for(None))
    assert probe_node(node("dynamodb"), client_factory=factory_for(None))["role"] == "unknown"


# ─────────────────────────────────────────────────────────────────────────────
# config guards / collectors backwards compatibility
# ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("options", [{"databases": ["other"]}, {"capture_scopes": "all"},
                                     {"applied_parameters_only": True}, {"unknown_key": 1}])
def test_node_option_guards(options):
    with pytest.raises(CaptureConfigError):
        capture_component(node("mysql", options=options), "schema",
                          client_factory=factory_for(FakeSql("mysql", mysql_responses())))


def test_deployment_engine_mismatch_and_bad_component():
    with pytest.raises(CaptureConfigError):
        capture_component(node("mysql", deployment="rds_sqlserver"), "parameters", client_factory=factory_for(None))
    with pytest.raises(CaptureConfigError):
        capture_component(node("mysql"), "everything", client_factory=factory_for(None))


def test_node_timeout_moves_to_target_and_matching_databases_allowed():
    seen = []
    capture_component(node("mysql", options={"timeout_seconds": 30, "databases": ["app"]}), "parameters",
                      client_factory=factory_for(FakeSql("mysql", mysql_responses()), seen))
    target, opts = seen[0][1], seen[0][2]
    assert target["timeout_seconds"] == 30 and opts["databases"] == [] and opts["capture_scopes"] == "parameters"


def test_legacy_capture_target_default_still_full():
    client = FakeSql("mysql", mysql_responses())
    snap = collectors.capture_target({"server_id": "s", "engine": "mysql", "options": {"databases": ["app"]}},
                                     client_factory=factory_for(client))
    assert {"parameters", "instance", "database=app"} <= set(snap["coverage"])
    assert "users" in client.names() and "identity" not in client.names()


def test_collectors_capture_scopes_validation():
    with pytest.raises(CaptureConfigError):
        collectors.validate_options("mysql", {"capture_scopes": "parameters", "databases": ["app"]})
    with pytest.raises(CaptureConfigError):
        collectors.validate_options("valkey", {"capture_scopes": "schema"})
    with pytest.raises(CaptureConfigError):
        collectors.validate_options("mysql", {"capture_scopes": "bogus"})
    assert collectors.validate_options("mysql", {"capture_scopes": "parameters"})["databases"] == []


def test_probe_queries_are_read_only_declared():
    for eng, names in {"mysql": ("identity", "aurora_identity", "aurora_writer", "group_replication_member",
                                 "group_replication_mode", "replication_channels"),
                       "postgresql": ("role_probe", "system_identifier", "aurora_identity", "aurora_writer"),
                       "sqlserver": ("identity", "database_role"),
                       "oracle": ("role_probe", "system_parameters")}.items():
        for name in names:
            assert re.match(r"(?is)^(select|with|show)\b", queries.get(eng, name))


def test_adapter_classify_hides_secret():
    assert LEAK_LITERAL not in adapters.classify(RuntimeError(f"password={LEAK_LITERAL}"))
