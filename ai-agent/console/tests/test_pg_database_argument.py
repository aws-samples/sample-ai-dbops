"""PostgreSQL 은 서버 하나에 데이터베이스가 여럿 있고 한 접속은 그중 하나만 본다 — AI 도구가 데이터베이스를 고르는 경로.

  - gateway/build.py        : PostgreSQL 직접 조회 도구의 입력에 선택 인자 database
  - gateway/src/handler.py  : 그 인자를 꺼내 대상 결속(bind_target)에 넘긴다. 다른 엔진 도구에는 없는 인자다
  - security/action_guard.py: 결속의 database 로 접속하고 (다른 대상에는 쓰지 않는다), 조치의 승인 해시에 넣는다
  - workflow/src/actions.py : PostgreSQL 테이블 · 인덱스 조치의 선택 인자 database, 승인 해시가 가드와 같다

대상 목록(targets.json)에는 데이터베이스가 없다: 대상마다 하나를 정하던 방식(2026-12-05 낮)은 없앴다.

실행: cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_pg_database_argument.py
"""
import importlib.util
import json
import shutil
import sys
import types
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2]
for _path in (str(AGENT / "console"), str(AGENT / "security")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import action_guard  # noqa: E402
import target_registry  # noqa: E402

RDS = "abcdefghijkl.ap-northeast-2.rds.amazonaws.com"
FAKE_DB_PW = "x"                # 시크릿 본문의 가짜 비밀번호


def secret(name: str) -> str:
    return f"arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:{name}-AbCdEf"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSecrets:
    """Secrets Manager 대역: 정해 둔 본문 하나를 돌려준다."""

    def __init__(self, body: str):
        self.body = body

    def get_secret_value(self, SecretId):          # noqa: N803 (boto3 인자 이름)
        return {"SecretString": self.body}


@pytest.fixture
def guard(monkeypatch, tmp_path):
    """꾸러미의 db_config.yaml 에 PostgreSQL 대상 둘(조치 · 읽기 계정)과 MySQL 대상 하나가 있다. 대상 목록은 쓰지 않는다."""
    monkeypatch.delenv(target_registry.ENV_URI, raising=False)
    target_registry.reset()
    baked = {"targets": {
        "shop-apg": {"engine": "postgresql", "endpoints": [f"shop-apg.cluster-{RDS}"], "aliases": ["shop-apg-1"],
                     "readonly": {"secret_arn": secret("example-env/postgresql/readonly")},
                     "action": {"secret_arn": secret("example-env/postgresql/action")}},
        "other-apg": {"engine": "postgresql", "endpoints": [f"other-apg.cluster-{RDS}"], "aliases": [],
                      "readonly": {"secret_arn": secret("example-env/postgresql/readonly2")},
                      "action": {"secret_arn": secret("example-env/postgresql/action2")}},
        "shop-mysql": {"engine": "mysql", "endpoints": [f"shop-mysql.{RDS}"], "aliases": [],
                       "readonly": {"secret_arn": secret("example-env/mysql/readonly")}}}}
    path = tmp_path / "db_config.yaml"
    path.write_text(json.dumps(baked), encoding="utf-8")
    monkeypatch.setattr(action_guard, "_CONFIG_PATH", str(path))
    monkeypatch.setattr(action_guard, "_trusted_grade", lambda passed, db_identifier=None: "gold")
    monkeypatch.setattr(action_guard, "_bound", None)
    monkeypatch.setenv("AIOPS_ALLOW_REBIND", "true")
    return action_guard


# ───────────────────────────── 이름 규칙 ─────────────────────────────

def test_the_name_rule_is_one_rule_in_the_three_places_that_check_it():
    actions = load("pgdb_actions", AGENT / "workflow" / "src" / "actions.py")
    assert actions.DATABASE.pattern == "^" + target_registry.DATABASE_RE.pattern + "$"
    for name in ("appdb", "app_db", "_x", "App$1", "sales-2026", "a" * 63):
        assert target_registry.DATABASE_RE.fullmatch(name) and actions._database(name), name
    for name in ("", "1db", "app db", "app;drop", "app'db", 'a"b', "db/x", "a" * 64, "한글", None, 5):
        assert not actions._database(name), name
        assert not (isinstance(name, str) and target_registry.DATABASE_RE.fullmatch(name)), name


def test_the_target_list_carries_no_database():
    """대상마다 하나를 정하던 키는 읽지 않는다 (예전 콘솔이 올려 둔 파일에 남아 있어도)."""
    entry, problem = target_registry.clean_entry("shop-pg", {
        "engine": "postgresql", "kind": "rds_instance", "endpoint": f"shop-pg.{RDS}", "port": 5432, "role": "single",
        "name": "shop-pg", "metric_label": "shop-pg", "resource_ids": ["shop-pg"], "database": "appdb", "monitoring": None})
    assert problem is None and "database" not in entry


# ───────────────────────────── 접속 ─────────────────────────────

def test_the_binding_decides_the_database_of_that_call_only(guard):
    guard.bind_target("shop-apg", "postgresql")
    assert "dbname" not in guard.resolve_credential("postgresql", "readonly")                    # 없으면 시크릿 · 기본값(postgres)
    guard.bind_target("shop-apg", "postgresql", database="appdb")
    assert guard.resolve_credential("postgresql", "readonly")["dbname"] == "appdb"
    assert guard.resolve_credential("postgresql", "action")["dbname"] == "appdb"
    assert guard.resolve_credential("postgresql", "readonly", "shop-apg-1")["dbname"] == "appdb"  # 구성 인스턴스 이름으로 불러도 같은 대상
    assert "dbname" not in guard.resolve_credential("postgresql", "readonly", "other-apg")        # 다른 대상에는 번지지 않는다
    guard.bind_target("shop-apg", "postgresql")                                                   # 다음 호출: 남아 있지 않다
    assert "dbname" not in guard.resolve_credential("postgresql", "readonly")


def test_a_name_that_is_not_a_database_name_is_refused_before_any_connection(guard):
    for bad in ("app db;--", "appdb'", "a" * 64, "1db"):
        with pytest.raises(guard.GuardError) as refused:
            guard.bind_target("shop-apg", "postgresql", database=bad)
        assert refused.value.code == "BAD_DATABASE" and guard.current_target() is None


def test_the_login_uses_the_chosen_database_over_the_one_in_the_secret(guard, monkeypatch):
    body = json.dumps({"host": f"shop-apg.cluster-{RDS}", "port": 5432, "username": "agent_ro", "password": FAKE_DB_PW, "dbname": "postgres"})
    monkeypatch.setattr("boto3.client", lambda name, **_: FakeSecrets(body))
    guard.bind_target("shop-apg", "postgresql")
    assert guard.open_login(guard.resolve_credential("postgresql", "readonly"), 5432, "postgres")["dbname"] == "postgres"
    guard.bind_target("shop-apg", "postgresql", database="appdb")
    login = guard.open_login(guard.resolve_credential("postgresql", "readonly"), 5432, "postgres")
    assert (login["username"], login["dbname"]) == ("agent_ro", "appdb")


# ───────────────────────────── 조치의 승인 ─────────────────────────────

def test_the_approved_parameters_include_the_database_the_action_runs_in(guard):
    actions = load("pgdb_actions2", AGENT / "workflow" / "src" / "actions.py")
    plain = {"schema": "app", "table": "events"}
    guard.bind_target("shop-apg", "postgresql")
    assert guard.scoped_params("postgresql", plain, "shop-apg") == plain                           # 없으면 전과 같다 (해시도 같다)
    guard.bind_target("shop-apg", "postgresql", database="appdb")
    scoped = guard.scoped_params("postgresql", plain, "shop-apg")
    assert scoped == {"schema": "app", "table": "events", "database": "appdb"} and plain == {"schema": "app", "table": "events"}
    assert guard.scoped_params("postgresql", plain, "other-apg") == plain                          # 결속한 대상의 조치에만
    assert guard.scoped_params("mysql", plain, "shop-apg") == plain
    # 조사 흐름이 승인 레코드에 적는 해시(actions)와 실행할 때 가드가 다시 계산하는 해시가 같다
    spec = actions.ACTIONS["PG_VACUUM_ANALYZE"]
    step = {"schema": "app", "table": "events", "database": "appdb"}
    assert spec["guard_params"](step) == scoped
    approved = actions.params_hash(spec["policy_action"], "shop-apg", spec["guard_params"](step))
    assert approved == guard.params_hash(spec["policy_action"], "shop-apg", scoped)
    # 승인한 뒤 다른 데이터베이스로 바꾸면 (또는 빼면) 해시가 달라져 승인을 쓸 수 없다
    guard.bind_target("shop-apg", "postgresql", database="salesdb")
    assert guard.params_hash(spec["policy_action"], "shop-apg", guard.scoped_params("postgresql", plain, "shop-apg")) != approved
    guard.bind_target("shop-apg", "postgresql")
    assert guard.params_hash(spec["policy_action"], "shop-apg", guard.scoped_params("postgresql", plain, "shop-apg")) != approved
    assert "params = scoped_params(engine, params, tgt)" in Path(guard.__file__).read_text(encoding="utf-8")


def test_the_action_catalog_takes_an_optional_database_for_postgresql_table_and_index_actions():
    actions = load("pgdb_actions3", AGENT / "workflow" / "src" / "actions.py")
    with_database = sorted(name for name, spec in actions.ACTIONS.items() if "database" in spec["params"])
    assert with_database == ["PG_ANALYZE", "PG_REINDEX_CONCURRENTLY", "PG_VACUUM_ANALYZE"]          # 세션 종료 · MySQL 조치에는 없다
    table = {"schema": "app", "table": "events"}
    assert actions.validate_params("PG_VACUUM_ANALYZE", table) == []                               # 없어도 된다 (postgres)
    assert actions.validate_params("PG_VACUUM_ANALYZE", {**table, "database": "appdb"}) == []
    assert actions.validate_params("PG_REINDEX_CONCURRENTLY", {"index_name": "idx_a", "database": "appdb"}) == []
    assert actions.validate_params("PG_VACUUM_ANALYZE", {**table, "database": "app db;--"}) == ["인자 형식 오류: database='app db;--'"]
    assert actions.validate_params("MY_ANALYZE_TABLE", {**table, "database": "appdb"}) == ["허용되지 않는 인자: ['database']"]
    assert actions.validate_params("PG_TERMINATE_BACKEND", {"pid": 7, "database": "appdb"}) == ["허용되지 않는 인자: ['database']"]
    assert actions.validate_params("PG_VACUUM_ANALYZE", {"schema": "app"}) == ["인자 누락: table"]    # 필수 인자는 그대로 필수다
    # 비워 둔 값은 "기본 데이터베이스" 다
    assert actions.normalize_params("PG_VACUUM_ANALYZE", {**table, "database": ""}) == table
    assert actions.normalize_params("PG_VACUUM_ANALYZE", {**table, "database": None}) == table
    # 승인 대상: 없으면 전과 같은 모양, 있으면 포함
    guard_params = actions.ACTIONS["PG_VACUUM_ANALYZE"]["guard_params"]
    assert guard_params(table) == table and guard_params({**table, "database": "appdb"}) == {**table, "database": "appdb"}
    assert actions.ACTIONS["PG_REINDEX_CONCURRENTLY"]["guard_params"]({"index_name": "idx_a", "database": "appdb"}) == {"index_name": "idx_a", "database": "appdb"}
    shown = {row["action"]: row["params"] for row in actions.catalog_for("postgresql")}
    assert "postgres 가 아닐 때만" in shown["PG_VACUUM_ANALYZE"]["database"] and "database" not in shown["PG_TERMINATE_BACKEND"]


# ───────────────────────────── Gateway ─────────────────────────────

@pytest.fixture
def gateway(guard, monkeypatch, tmp_path):
    """handler.py 를 가짜 도구 두 개(PostgreSQL · MySQL)와 함께 불러온다. → (handler 모듈, 부른 기록, context 만들기)"""
    src = tmp_path / "gateway"
    (src / "config").mkdir(parents=True)
    shutil.copy(AGENT / "gateway" / "src" / "handler.py", src / "handler.py")
    (src / "config" / "allowed_resources.json").write_text(json.dumps({
        "resource_ids": ["shop-apg", "shop-mysql"], "db_targets": {"shop-apg": "postgresql", "shop-mysql": "mysql"}}), encoding="utf-8")
    calls = []

    def table_stats(schema: str = "public") -> dict:
        calls.append({"schema": schema, "bound": dict(action_guard.current_target() or {})})
        return {"tables": []}

    def rows() -> list:
        calls.append({"bound": dict(action_guard.current_target() or {})})
        return [{"a": 1}]

    def spec(func, engine):
        return types.SimpleNamespace(module="fake_pg_tools", func=func, engine=engine, label="")

    tools = types.ModuleType("fake_pg_tools")
    tools.table_stats, tools.rows = table_stats, rows
    registry = types.ModuleType("tool_registry")
    registry.TOOLS = {"get_pg_table_stats": spec("table_stats", "postgresql"), "get_pg_rows": spec("rows", "postgresql"),
                      "get_mysql_table_stats": spec("table_stats", "mysql")}
    registry.SCOPE_ARGS, registry.ALLOWED_LOG_GROUP_PREFIXES, registry.hidden_args = (), ("/aws/rds/",), lambda name: ()
    package = types.ModuleType("security")
    package.action_guard, package.target_registry = action_guard, target_registry
    for name, module in (("fake_pg_tools", tools), ("tool_registry", registry), ("security", package)):
        monkeypatch.setitem(sys.modules, name, module)
    handler = load("pgdb_gateway_handler", src / "handler.py")

    def context(tool):
        return types.SimpleNamespace(client_context=types.SimpleNamespace(custom={"bedrockAgentCoreToolName": f"dbops-diag___{tool}"}))

    return handler, calls, context


def test_gateway__a_postgresql_tool_call_connects_to_the_database_it_names(gateway):
    handler, calls, context = gateway
    out = handler.lambda_handler({"db_identifier": "shop-apg", "database": "appdb", "schema": "app"}, context("get_pg_table_stats"))
    assert out == {"tables": [], "database": "appdb"}                                 # 어느 데이터베이스에서 본 결과인지 남는다
    assert calls[-1]["schema"] == "app" and calls[-1]["bound"]["database"] == "appdb"  # 도구 함수에는 database 인자가 가지 않는다
    assert action_guard.current_target() is None                                       # 호출이 끝나면 결속이 남지 않는다
    # 없으면 전과 같다 (postgres)
    out = handler.lambda_handler({"db_identifier": "shop-apg"}, context("get_pg_table_stats"))
    assert out == {"tables": []} and "database" not in calls[-1]["bound"]
    out = handler.lambda_handler({"db_identifier": "shop-apg", "database": ""}, context("get_pg_table_stats"))
    assert out == {"tables": []} and "database" not in calls[-1]["bound"]
    # 목록을 돌려주는 도구의 결과는 모양을 바꾸지 않는다
    assert handler.lambda_handler({"db_identifier": "shop-apg", "database": "appdb"}, context("get_pg_rows")) == [{"a": 1}]


def test_gateway__a_bad_database_name_is_refused_and_other_engines_do_not_take_the_argument(gateway):
    handler, calls, context = gateway
    before = len(calls)
    out = handler.lambda_handler({"db_identifier": "shop-apg", "database": "app db;--"}, context("get_pg_table_stats"))
    assert out["status"] == "BLOCKED" and out["guard_code"] == "BAD_DATABASE" and len(calls) == before
    out = handler.lambda_handler({"db_identifier": "shop-apg", "database": 5}, context("get_pg_table_stats"))
    assert out["guard_code"] == "BAD_DATABASE" and len(calls) == before
    out = handler.lambda_handler({"db_identifier": "shop-mysql", "database": "appdb"}, context("get_mysql_table_stats"))
    assert "지원하지 않는 인자: ['database']" in out["error"] and len(calls) == before
    assert action_guard.current_target() is None


def test_gateway__only_postgresql_direct_tools_show_the_database_argument():
    build = load("pgdb_gateway_build", AGENT / "gateway" / "build.py")

    def table_stats(schema: str = "public") -> dict:
        """테이블 통계를 조회합니다.

        Args:
            schema: 스키마 이름
        """

    def spec(engine):
        return types.SimpleNamespace(engine=engine, label="[직접 조회]")

    pg = build.build_tool_schema("get_pg_table_stats", spec("postgresql"), table_stats, ())["inputSchema"]
    assert list(pg["properties"]) == ["db_identifier", "database", "schema"] and pg["required"] == ["db_identifier"]
    assert pg["properties"]["database"]["type"] == "string"
    for words in ("기본값: postgres", "datname", "get_pg_transaction_id_age"):
        assert words in pg["properties"]["database"]["description"], words
    assert "database" not in build.build_tool_schema("get_mysql_table_stats", spec("mysql"), table_stats, ())["inputSchema"]["properties"]
    assert "database" not in build.build_tool_schema("get_os_metrics", spec(""), table_stats, ())["inputSchema"]["properties"]
