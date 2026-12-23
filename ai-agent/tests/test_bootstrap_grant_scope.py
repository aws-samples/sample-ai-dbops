"""Which schemas the bootstrap Lambda lets the agent accounts work in.

Until 2026-12-04 the action account could only work in schemas named workshop_…: an approved action on a customer's own
schema was refused. Now it is every user schema of the database, never the system schemas. No database is contacted here:
the drivers are replaced by recorders.
"""
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

FAKE_RO_PW = "ro-pw"  # 가짜 비밀번호(테스트 픽스처)
FAKE_AC_PW = "ac-pw"
RO = {"username": "shop_ro", "password": FAKE_RO_PW, "host": "db.example.internal", "port": 5432}
AC = {"username": "shop_act", "password": FAKE_AC_PW, "host": "db.example.internal", "port": 5432}
SYSTEM = ("mysql", "sys", "performance_schema", "information_schema")


@pytest.fixture
def bootstrap():
    path = Path(__file__).resolve().parents[1] / "bootstrap/src/bootstrap.py"
    spec = importlib.util.spec_from_file_location("bootstrap_scope_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"):
        spec.loader.exec_module(module)
    return module


class _Text:
    """Stands in for psycopg2.sql.SQL / Identifier: renders to plain text."""

    def __init__(self, text):
        self.text = text

    def format(self, *parts):
        return _Text(self.text.format(*[p.text for p in parts]))


class _Cursor:
    def __init__(self, answers=None, refuse=()):
        self.statements, self.answers, self.refuse, self._rows = [], answers or {}, refuse, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        text = getattr(statement, "text", statement)
        self.statements.append(text)
        if any(marker in text for marker in self.refuse):
            raise RuntimeError("refused")
        self._rows = next((rows for marker, rows in self.answers.items() if marker in text), [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Connection:
    def __init__(self, cursor):
        self._cursor, self.autocommit = cursor, False

    def cursor(self):
        return self._cursor

    def close(self):
        pass


def _postgresql(bootstrap, monkeypatch):
    cursor = _Cursor()
    driver = types.ModuleType("psycopg2")
    driver.connect = lambda **kwargs: _Connection(cursor)
    driver.sql = types.ModuleType("psycopg2.sql")
    driver.sql.SQL = _Text
    driver.sql.Identifier = lambda name: _Text('"' + name + '"')
    monkeypatch.setitem(sys.modules, "psycopg2", driver)
    monkeypatch.setitem(sys.modules, "psycopg2.sql", driver.sql)
    result = bootstrap._bootstrap_postgresql("master", "master-pw", ro=dict(RO), ac=dict(AC))
    return cursor.statements, result


def _mysql(bootstrap, monkeypatch, schemas, partial_revokes=0, refuse=()):
    cursor = _Cursor(answers={"information_schema.SCHEMATA": [(name,) for name in schemas],
                              "@@partial_revokes": [(partial_revokes,)]}, refuse=refuse)
    driver = types.ModuleType("pymysql")
    driver.connect = lambda **kwargs: _Connection(cursor)
    monkeypatch.setitem(sys.modules, "pymysql", driver)
    result = bootstrap._bootstrap_mysql("master", "master-pw", ro=dict(RO, port=3306), ac=dict(AC, port=3306))
    return cursor.statements, result


def _grants(statements, account):
    return [s for s in statements if s.startswith("GRANT") and f"'{account}'@" in s]


def test_postgresql__action_account_can_resolve_tables_in_every_schema(bootstrap, monkeypatch):
    statements, result = _postgresql(bootstrap, monkeypatch)
    assert 'GRANT pg_read_all_data TO "shop_act"' in statements         # USAGE on every schema, also ones made later
    assert 'GRANT pg_maintain TO "shop_act"' in statements and 'GRANT pg_signal_backend TO "shop_act"' in statements
    assert not [s for s in statements if "workshop" in s]               # no schema-name condition is left
    assert not [s for s in statements if "USAGE ON SCHEMA" in s]
    assert result["warnings"] == []


def test_mysql__every_user_schema_and_no_system_schema(bootstrap, monkeypatch):
    statements, result = _mysql(bootstrap, monkeypatch, [*SYSTEM, "orders", "shop_db", "workshop_07"])
    action = _grants(statements, "shop_act")
    for on in ("`orders`.*", "`shop\\_db`.*", "`workshop\\_07`.*"):
        assert f"GRANT SELECT, INSERT, ALTER, INDEX ON {on} TO 'shop_act'@'%'" in action
        assert f"GRANT SELECT, SHOW VIEW ON {on} TO 'shop_ro'@'%'" in statements
    # table work (INSERT, ALTER, INDEX) is never granted on a system schema, on everything (*.*) or by a pattern
    table_work = [s for s in action if "INSERT" in s or "ALTER" in s or "INDEX" in s]
    assert len(table_work) == 3
    for statement in table_work:
        assert " ON *.* " not in statement and "`%`" not in statement
        assert not any(f"`{name}`" in statement for name in SYSTEM)
    assert not [s for s in statements if "workshop\\_%" in s]            # the old pattern grant is gone
    assert result["warnings"] == []


@pytest.mark.parametrize("name, wildcard, literal", [
    ("shop_db", "`shop\\_db`.*", "`shop_db`.*"),            # `_` would also match shopXdb
    ("a%b", "`a\\%b`.*", "`a%b`.*"),
    ("we`ird", "`we``ird`.*", "`we``ird`.*"),
    ("back\\slash", "`back\\\\slash`.*", "`back\\slash`.*"),
    ("plain", "`plain`.*", "`plain`.*"),
])
def test_mysql__a_grant_names_exactly_one_schema(bootstrap, name, wildcard, literal):
    assert bootstrap._mysql_schema_on(name, literal=False) == wildcard
    assert bootstrap._mysql_schema_on(name, literal=True) == literal


def test_mysql__partial_revokes_makes_names_literal(bootstrap, monkeypatch):
    statements, _ = _mysql(bootstrap, monkeypatch, ["shop_db"], partial_revokes=1)
    assert "GRANT SELECT, INSERT, ALTER, INDEX ON `shop_db`.* TO 'shop_act'@'%'" in statements


def test_mysql__one_refused_schema_is_a_warning_and_the_rest_goes_on(bootstrap, monkeypatch):
    statements, result = _mysql(bootstrap, monkeypatch, ["orders", "locked"], refuse=("`locked`",))
    assert "GRANT SELECT, INSERT, ALTER, INDEX ON `orders`.* TO 'shop_act'@'%'" in statements
    assert sorted(result["warnings"]) == ["ac schema locked: RuntimeError", "ro schema locked: RuntimeError"]


def test_mysql__fails_when_no_schema_could_be_granted(bootstrap, monkeypatch):
    with pytest.raises(RuntimeError, match="2개 모두 실패"):
        _mysql(bootstrap, monkeypatch, ["orders", "shop"], refuse=("INSERT, ALTER, INDEX",))


def test_mysql__a_database_with_no_user_schema_is_not_an_error(bootstrap, monkeypatch):
    statements, result = _mysql(bootstrap, monkeypatch, list(SYSTEM))
    assert not [s for s in _grants(statements, "shop_act") if "INSERT" in s]
    assert result["warnings"] == []


def test_the_preview_lists_the_grants_the_bootstrap_really_makes():
    root = Path(__file__).resolve().parents[1]
    source = (root / "bootstrap/src/bootstrap.py").read_text(encoding="utf-8")
    preview = (root / "console/aideploy/plan.py").read_text(encoding="utf-8")
    assert '"GRANT pg_read_all_data"' in preview and "GRANT USAGE ON SCHEMA" not in preview
    assert "GRANT pg_read_all_data TO {}" in source
