"""Account secrets the bootstrap Lambda manages for extra targets (more than one DB of an engine)."""
import functools
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import subprocess


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

ENV = {"ENV_NAME": "dbops-t", "READONLY_USERNAME": "dbops_t_ro", "ACTION_USERNAME": "dbops_t_act", "MASTER_USERNAME": "fallback"}
MASTER = "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:db/pg2/master-AbCdEf"
FAKE_MASTER_TWO_PW = "master-two-private"  # 가짜 마스터 비밀번호(유출 검사용)
NON_ARN_REF = "db/master"  # ARN 이 아닌 참조 — 거부돼야 한다
UNUSED_ID = "unused"
TARGET = {"engine": "postgresql", "id": "shop-pg2", "host": "shop-pg2.example.internal", "port": 5432,
          "master_secret_arn": MASTER}
MYSQL_TARGET = {"engine": "mysql", "id": "shop-my2", "host": "shop-my2.example.internal", "port": 3306,
                "master_secret_arn": MASTER.replace("pg2", "my2")}


class NotFound(Exception):
    pass


NotFound.__name__ = "ResourceNotFoundException"


@pytest.fixture
def bootstrap():
    path = Path(__file__).resolve().parents[1] / "bootstrap/src/bootstrap.py"
    spec = importlib.util.spec_from_file_location("bootstrap_extra_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"):
        spec.loader.exec_module(module)
    module._sm.exceptions.ResourceNotFoundException = NotFound
    return module


class Store:
    """An in-memory Secrets Manager: name → JSON string."""

    def __init__(self, bootstrap, values=None):
        self.values = dict(values or {})
        self.created, self.put, self.deleted = [], [], []
        sm = bootstrap._sm
        sm.get_secret_value.side_effect = self.get
        sm.create_secret.side_effect = self.create
        sm.put_secret_value.side_effect = self.update
        sm.delete_secret.side_effect = self.delete

    def get(self, SecretId):
        if SecretId not in self.values:
            raise NotFound(SecretId)
        return {"SecretString": self.values[SecretId]}

    def create(self, Name, SecretString, **kwargs):
        assert Name not in self.values
        self.values[Name] = SecretString
        self.created.append((Name, kwargs))

    def update(self, SecretId, SecretString):
        self.values[SecretId] = SecretString
        self.put.append(SecretId)

    def delete(self, SecretId, ForceDeleteWithoutRecovery):
        assert ForceDeleteWithoutRecovery is True
        if SecretId not in self.values:
            raise NotFound(SecretId)
        del self.values[SecretId]
        self.deleted.append(SecretId)


def test_extra_targets__accepts_only_the_exact_shape(bootstrap):
    assert bootstrap.extra_targets("") == [] and bootstrap.extra_targets("[]") == []
    assert bootstrap.extra_targets(json.dumps([TARGET, MYSQL_TARGET])) == [TARGET, MYSQL_TARGET]
    for broken in ("{", json.dumps({"id": "x"}), json.dumps([TARGET, TARGET]),
                   json.dumps([dict(TARGET, engine="sqlserver")]), json.dumps([dict(TARGET, id="bad id")]),
                   json.dumps([dict(TARGET, host="Bad_Host")]), json.dumps([dict(TARGET, port="5432")]),
                   json.dumps([dict(TARGET, port=True)]), json.dumps([dict(TARGET, master_secret_arn=NON_ARN_REF)]),
                   json.dumps([dict(TARGET, id=f"db{i}") for i in range(bootstrap.MAX_EXTRA_TARGETS + 1)])):
        with pytest.raises(ValueError):
            bootstrap.extra_targets(broken)


def test_extra_secret_name__is_scoped_to_the_environment(bootstrap):
    with patch.dict(os.environ, ENV):
        assert bootstrap.extra_secret_name("shop-pg2", "action") == "dbops-t/db/shop-pg2/action"
        for target_id, role in (("shop/pg2", "action"), ("shop-pg2", "master"), ("../x", "readonly")):
            with pytest.raises(ValueError):
                bootstrap.extra_secret_name(target_id, role)
    with patch.dict(os.environ, {"ENV_NAME": ""}), pytest.raises(ValueError):
        bootstrap.extra_secret_name("shop-pg2", "action")


def test_ensure_extra_secret__creates_a_secret_with_its_own_password(bootstrap):
    store = Store(bootstrap)
    with patch.dict(os.environ, ENV):
        ro = bootstrap._ensure_extra_secret(TARGET, "readonly", "dbops_t_ro")
        ac = bootstrap._ensure_extra_secret(TARGET, "action", "dbops_t_act")
    assert [name for name, _ in store.created] == ["dbops-t/db/shop-pg2/readonly", "dbops-t/db/shop-pg2/action"]
    assert ro["password"] != ac["password"] and bootstrap._PW_RE.match(ro["password"])
    assert json.loads(store.values["dbops-t/db/shop-pg2/action"]) == {
        "username": "dbops_t_act", "engine": "postgres", "host": "shop-pg2.example.internal", "port": 5432,
        "dbname": "postgres", "password": ac["password"]}
    assert {"Key": "dbops:target", "Value": "shop-pg2"} in store.created[0][1]["Tags"]
    assert bootstrap._redact(f"x {ac['password']} y") == "x **** y"      # the new password never reaches a message


def test_ensure_extra_secret__keeps_the_password_and_follows_the_address(bootstrap):
    old = {"username": "dbops_t_act", "engine": "postgres", "host": "old-address.example.internal", "port": 5432,
           "dbname": "postgres", "password": "K" * 20 + "a1B2c3D4e5F6"}
    store = Store(bootstrap, {"dbops-t/db/shop-pg2/action": json.dumps(old)})
    with patch.dict(os.environ, ENV):
        value = bootstrap._ensure_extra_secret(TARGET, "action", "dbops_t_act")
        again = bootstrap._ensure_extra_secret(TARGET, "action", "dbops_t_act")
    assert value["password"] == old["password"] and value["host"] == "shop-pg2.example.internal"
    assert store.put == ["dbops-t/db/shop-pg2/action"] and store.created == [] and again == value   # second run: no write


def test_ensure_extra_secret__does_not_overwrite_another_account(bootstrap):
    other = {"username": "someone_else", "engine": "postgres", "host": "x", "port": 5432, "password": "P" * 32}
    store = Store(bootstrap, {"dbops-t/db/shop-pg2/action": json.dumps(other)})
    with patch.dict(os.environ, ENV), pytest.raises(RuntimeError, match="different username"):
        bootstrap._ensure_extra_secret(TARGET, "action", "dbops_t_act")
    assert store.put == [] and json.loads(store.values["dbops-t/db/shop-pg2/action"]) == other


def test_run__extra_target_uses_its_own_master_and_its_own_secrets(bootstrap):
    store = Store(bootstrap, {MASTER: json.dumps({"username": "root2", "password": FAKE_MASTER_TWO_PW})})
    calls = []

    def fake_pg(user, password, ro=None, ac=None):
        calls.append((user, password, ro, ac))
        return {"engine": "postgresql", "host": ro["host"], "users": [ro["username"], ac["username"]], "warnings": ["w"]}

    with patch.dict(os.environ, {**ENV, "EXTRA_TARGETS": json.dumps([TARGET]), "MASTER_SECRET_ID": UNUSED_ID,
                                 "MASTER_USERNAME": "fallback"}, clear=False), \
            patch.object(bootstrap, "_bootstrap_postgresql", fake_pg):
        for name in ("PG_READONLY_SECRET_ARN", "MYSQL_READONLY_SECRET_ARN", "MSSQL_READONLY_SECRET_ARN"):
            os.environ.pop(name, None)
        summary = bootstrap.run()
    (user, password, ro, ac), = calls
    assert (user, password) == ("root2", "master-two-private")
    assert ro["host"] == ac["host"] == "shop-pg2.example.internal" and ro["username"] == "dbops_t_ro"
    assert summary["extra"] == ["shop-pg2"] and summary["ok"] == [] and summary["warnings"] == {"shop-pg2": ["w"]}
    assert "master-two-private" not in json.dumps(summary)


def test_run__one_failing_extra_target_fails_the_run_without_leaking(bootstrap):
    Store(bootstrap, {MASTER: json.dumps({"username": "root2", "password": FAKE_MASTER_TWO_PW})})

    def failing(user, password, ro=None, ac=None):
        raise RuntimeError(f"cannot connect with {password} / {ac['password']}")

    with patch.dict(os.environ, {**ENV, "EXTRA_TARGETS": json.dumps([TARGET])}), \
            patch.object(bootstrap, "_bootstrap_postgresql", failing), pytest.raises(RuntimeError) as error:
        bootstrap.run()
    assert "shop-pg2" in str(error.value) and "master-two-private" not in str(error.value) and "****" in str(error.value)


def _event(kind, new=None, old=None, retired=None):
    event = {"RequestType": kind, "StackId": "s", "RequestId": "r", "LogicalResourceId": "DbAccounts",
             "ResponseURL": "https://example.invalid/", "ResourceProperties": {"ExtraTargets": json.dumps(new or [])}}
    if retired is not None:
        event["ResourceProperties"]["ExtraRetiredTargets"] = retired
    if old is not None:
        event["OldResourceProperties"] = {"ExtraTargets": json.dumps(old)}
    return event


def test_handler__delete_removes_the_secrets_it_made_and_keeps_going(bootstrap):
    store = Store(bootstrap, {"dbops-t/db/shop-pg2/readonly": "{}", "dbops-t/db/shop-pg2/action": "{}",
                              "dbops-t/postgresql/action": "{}"})
    sent = []
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        bootstrap.lambda_handler(_event("Delete", new=[TARGET, MYSQL_TARGET]), MagicMock())
    assert sorted(store.deleted) == ["dbops-t/db/shop-pg2/action", "dbops-t/db/shop-pg2/readonly"]
    assert "dbops-t/postgresql/action" in store.values                      # the stack's own secrets are not touched
    assert sent[0][0][2] == "SUCCESS" and "accounts retained" in sent[0][0][3]["Summary"]


def test_handler__update_keeps_the_secrets_of_a_target_that_left_the_list(bootstrap):
    """The accounts stay in that database: its secret is what proves they are this stack's when the database comes back."""
    store = Store(bootstrap, {"dbops-t/db/shop-my2/readonly": "{}", "dbops-t/db/shop-my2/action": "{}"})
    sent = []
    summary = {"ok": ["postgresql"], "warnings": {}, "errors": [], "skipped": [], "extra": ["shop-pg2"]}
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "run", lambda extra=None, run_version="": summary), \
            patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        bootstrap.lambda_handler(_event("Update", new=[TARGET], old=[TARGET, MYSQL_TARGET], retired="shop-my2"), MagicMock())
    assert store.deleted == [] and sorted(store.values) == ["dbops-t/db/shop-my2/action", "dbops-t/db/shop-my2/readonly"]
    assert sent[0][0][2] == "SUCCESS" and sent[0][0][3]["Summary"] == "ok=postgresql extra=shop-pg2"


def test_handler__delete_also_removes_the_secrets_of_targets_that_left_the_list(bootstrap):
    store = Store(bootstrap, {"dbops-t/db/shop-pg2/readonly": "{}", "dbops-t/db/shop-pg2/action": "{}",
                              "dbops-t/db/shop-my2/readonly": "{}", "dbops-t/db/shop-my2/action": "{}",
                              "dbops-t/db/other/readonly": "{}"})
    sent = []
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        # one current target, one that left the list earlier, one already gone, and junk that is not an identifier
        bootstrap.lambda_handler(_event("Delete", new=[TARGET], retired="shop-my2,shop-gone, ../x ,shop-pg2"), MagicMock())
    assert sorted(store.deleted) == ["dbops-t/db/shop-my2/action", "dbops-t/db/shop-my2/readonly",
                                     "dbops-t/db/shop-pg2/action", "dbops-t/db/shop-pg2/readonly"]
    assert sorted(store.values) == ["dbops-t/db/other/readonly"]          # nothing outside the two lists is touched
    assert sent[0][0][2] == "SUCCESS" and sent[0][0][3]["Summary"] == "delete: accounts retained"


def test_handler__delete_with_only_retired_targets_still_cleans_up(bootstrap):
    store = Store(bootstrap, {"dbops-t/db/shop-my2/readonly": "{}", "dbops-t/db/shop-my2/action": "{}"})
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "_cfn_respond", lambda *a, **k: None):
        bootstrap.lambda_handler(_event("Delete", retired="shop-my2"), MagicMock())
    assert store.values == {}


def test_retry_denied__waits_for_a_policy_that_was_just_attached(bootstrap):
    class Denied(Exception):
        response = {"Error": {"Code": "AccessDeniedException"}}

    calls, naps = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise Denied()
        return "value"

    with patch.object(bootstrap.time, "sleep", naps.append):
        assert bootstrap._retry_denied(flaky) == "value"
        assert len(calls) == 3 and naps == [5.0, 5.0]
        # anything else is raised at once, and a denial that does not go away is raised after the last attempt
        with pytest.raises(KeyError):
            bootstrap._retry_denied(lambda: {}["missing"])
        calls.clear(), naps.clear()

        def always():
            calls.append(1)
            raise Denied()

        with pytest.raises(Denied):
            bootstrap._retry_denied(always, attempts=4)
        assert len(calls) == 4 and len(naps) == 3


def test_handler__no_extra_targets_behaves_as_before(bootstrap):
    store = Store(bootstrap)
    sent = []
    summary = {"ok": ["postgresql", "mysql", "sqlserver"], "warnings": {}, "errors": [], "skipped": [], "extra": []}
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "run", lambda extra=None, run_version="": summary), \
            patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        bootstrap.lambda_handler(_event("Create"), MagicMock())
        bootstrap.lambda_handler(_event("Delete"), MagicMock())
    assert sent[0][0][3]["Summary"] == "ok=postgresql,mysql,sqlserver"
    assert sent[1][0][3]["Summary"] == "delete: accounts retained" and store.deleted == []


# ───────────────────────────── deploy.sh: 변수 → ExtraTargets 파라미터 ─────────────────────────────

def _converter():
    path = Path(__file__).resolve().parents[1] / "bootstrap/extra_targets.py"
    spec = importlib.util.spec_from_file_location("extra_targets_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_converter__turns_the_two_lists_into_the_json_the_lambda_accepts(bootstrap):
    cli = _converter()
    arn2 = MASTER.replace("pg2", "my2")
    targets = cli.parse("postgresql!rds_instance!shop-pg2!shop-pg2.example.internal!5432,"
                        "mysql!aurora_cluster!shop-my2!shop-my2.example.internal!3306", f"{MASTER},{arn2}")
    assert [t["id"] for t in targets] == ["shop-pg2", "shop-my2"] and targets[0]["port"] == 5432
    assert targets[1]["master_secret_arn"] == arn2 and targets[1]["kind"] == "aurora_cluster"
    # what the converter prints is exactly what the Lambda reads
    assert [t["id"] for t in bootstrap.extra_targets(json.dumps(targets))] == ["shop-pg2", "shop-my2"]
    assert cli.parse("", "") == []


def test_converter__refuses_lists_that_do_not_line_up_or_are_malformed():
    cli = _converter()
    one = "postgresql!rds_instance!shop-pg2!shop-pg2.example.internal!5432"
    for targets, secrets in ((one, ""), ("", MASTER), (one + "," + one, MASTER + "," + MASTER),
                             (one.replace("postgresql", "sqlserver"), MASTER), (one.replace("!5432", "!0"), MASTER),
                             (one.replace("rds_instance", "cluster"), MASTER), (one + "!x", MASTER),
                             (one, "example-db/postgresql/master"), (one.replace("shop-pg2!", "shop pg2!"), MASTER)):
        with pytest.raises(ValueError):
            cli.parse(targets, secrets)


def test_converter__command_prints_one_line_or_fails_with_code_2(tmp_path):
    import subprocess
    import sys

    script = str(Path(__file__).resolve().parents[1] / "bootstrap/extra_targets.py")
    base = {"PATH": os.environ.get("PATH", "")}
    empty = _run_argv([sys.executable, script], env=base, capture_output=True, text=True)
    assert (empty.returncode, empty.stdout) == (0, "[]")
    good = _run_argv([sys.executable, script], capture_output=True, text=True, env={
        **base, "EXTRA_ACTION_TARGETS": "mysql!rds_instance!shop-my2!shop-my2.example.internal!3306",
        "EXTRA_MASTER_SECRET_ARNS": MASTER})
    assert good.returncode == 0 and json.loads(good.stdout)[0]["id"] == "shop-my2" and "\n" not in good.stdout
    bad = _run_argv([sys.executable, script], capture_output=True, text=True, env={
        **base, "EXTRA_ACTION_TARGETS": "mysql!rds_instance!shop-my2!shop-my2.example.internal!3306"})
    assert bad.returncode == 2 and bad.stdout == ""


# ───────────────────────────── 검토에서 나온 것 (2026-12-04) ─────────────────────────────

def test_handler__a_failed_create_keeps_the_secrets_so_that_a_retry_can_prove_ownership(bootstrap):
    """Create 가 실패하면 CloudFormation 이 그 리소스를 지우라고 Delete 를 보낸다. 그때 시크릿을 지우면, 이미 계정이 만들어진
    DB 는 다시 실행할 때 새 비밀번호로 접속이 안 돼 "다른 설치의 계정" 으로 거부된다."""
    store = Store(bootstrap, {"dbops-t/db/shop-pg2/readonly": "{}", "dbops-t/db/shop-pg2/action": "{}"})
    sent = []

    def failing(extra=None):
        raise RuntimeError("shop-my2: OperationalError: cannot connect")

    def respond(event, context, status, data=None, reason="", physical_id=None):
        sent.append({"status": status, "physical_id": physical_id, "data": data, "reason": reason})

    with patch.dict(os.environ, ENV), patch.object(bootstrap, "run", failing), patch.object(bootstrap, "_cfn_respond", respond):
        bootstrap.lambda_handler(_event("Create", new=[TARGET, MYSQL_TARGET]), MagicMock())
        assert sent[-1]["status"] == "FAILED" and sent[-1]["physical_id"] == bootstrap._NOT_CREATED_ID
        # the cleanup that follows carries that id: nothing is deleted
        cleanup = dict(_event("Delete", new=[TARGET, MYSQL_TARGET]), PhysicalResourceId=bootstrap._NOT_CREATED_ID)
        bootstrap.lambda_handler(cleanup, MagicMock())
        assert sent[-1]["status"] == "SUCCESS" and store.deleted == []
        assert sorted(store.values) == ["dbops-t/db/shop-pg2/action", "dbops-t/db/shop-pg2/readonly"]
        # a failed update keeps the resource's id (a new id would make CloudFormation replace the resource)
        update = dict(_event("Update", new=[TARGET], old=[]), PhysicalResourceId=bootstrap._PHYSICAL_ID)
        bootstrap.lambda_handler(update, MagicMock())
        assert sent[-1]["status"] == "FAILED" and sent[-1]["physical_id"] is None
        # the delete of a resource that was created does remove the secrets
        real = dict(_event("Delete", new=[TARGET]), PhysicalResourceId=bootstrap._PHYSICAL_ID)
        bootstrap.lambda_handler(real, MagicMock())
        assert sorted(store.deleted) == ["dbops-t/db/shop-pg2/action", "dbops-t/db/shop-pg2/readonly"]


def test_cfn_respond__uses_the_given_physical_id(bootstrap):
    sent = []

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(request, timeout=0):
        sent.append(json.loads(request.data.decode()))
        return Reply()

    event = {"StackId": "s", "RequestId": "r", "LogicalResourceId": "DbAccounts", "ResponseURL": "https://example.invalid/"}
    with patch.object(bootstrap, "_open_https", urlopen):
        bootstrap._cfn_respond(event, MagicMock(), "FAILED", reason="x", physical_id=bootstrap._NOT_CREATED_ID)
        bootstrap._cfn_respond(event, MagicMock(), "SUCCESS", {"Summary": "ok"})
        bootstrap._cfn_respond(dict(event, PhysicalResourceId="existing"), MagicMock(), "FAILED", reason="x")
    assert [body["PhysicalResourceId"] for body in sent] == [bootstrap._NOT_CREATED_ID, bootstrap._PHYSICAL_ID, "existing"]


def test_ensure_extra_secret__has_the_shape_of_the_stack_made_secrets(bootstrap):
    """The action tools connect to the secret's dbname. Without it the MySQL tools fall back to the mysql schema,
    where the action account has no privilege."""
    store = Store(bootstrap)
    with patch.dict(os.environ, ENV):
        mysql = bootstrap._ensure_extra_secret(MYSQL_TARGET, "action", "dbops_t_act")
        pg = bootstrap._ensure_extra_secret(TARGET, "readonly", "dbops_t_ro")
    assert {key: mysql[key] for key in ("username", "engine", "host", "port", "dbname")} == {
        "username": "dbops_t_act", "engine": "mysql", "host": "shop-my2.example.internal", "port": 3306,
        "dbname": "information_schema"}
    assert pg["dbname"] == "postgres" and pg["engine"] == "postgres"
    assert json.loads(store.values["dbops-t/db/shop-my2/action"])["dbname"] == "information_schema"
    # an earlier secret without the field gets it, and keeps its password
    old = dict(mysql)
    del old["dbname"]
    store.values["dbops-t/db/shop-my2/action"] = json.dumps(old)
    with patch.dict(os.environ, ENV):
        again = bootstrap._ensure_extra_secret(MYSQL_TARGET, "action", "dbops_t_act")
    assert again["dbname"] == "information_schema" and again["password"] == mysql["password"]


def test_handler__a_request_is_about_the_targets_it_names_not_the_ones_in_the_environment(bootstrap):
    """되돌리기(rollback)의 Update 는 이전 속성을 싣고 온다. 그때 함수의 환경 변수는 실패한 새 목록일 수도 있다."""
    Store(bootstrap)
    seen, sent = [], []

    def fake(master_user, master_pw, ro=None, ac=None):
        seen.append(ro["host"])
        return {"engine": "x", "warnings": []}

    stale = {**ENV, "EXTRA_TARGETS": json.dumps([MYSQL_TARGET])}          # the list of the update that failed
    with patch.dict(os.environ, stale), patch.object(bootstrap, "enabled_steps", lambda: []), \
            patch.object(bootstrap, "_master_credentials", lambda engine, secret_id=None: ("admin", "pw")), \
            patch.object(bootstrap, "_bootstrap_postgresql", fake), patch.object(bootstrap, "_bootstrap_mysql", fake), \
            patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        bootstrap.lambda_handler(dict(_event("Update", new=[TARGET], old=[MYSQL_TARGET]),
                                      PhysicalResourceId=bootstrap._PHYSICAL_ID), MagicMock())
        assert seen == ["shop-pg2.example.internal"] and sent[-1][0][2] == "SUCCESS"
        # a direct call (no CloudFormation request) uses the environment
        seen.clear()
        assert bootstrap.lambda_handler({"action": "run"}, MagicMock())["extra"] == ["shop-my2"]
        assert seen == ["shop-my2.example.internal"]


# ───────────────────────────── 전에 계정을 만든 DB 에 연결되지 않을 때 (되돌리기) ─────────────────────────────

def _versioned(kind, targets, version):
    event = _event(kind, new=targets)
    event["ResourceProperties"]["RunVersion"] = version
    return dict(event, PhysicalResourceId="set-by-test")


def _handle(bootstrap, event, fake, reachable=True, master=("admin", "pw")):
    sent = []
    with patch.dict(os.environ, ENV), patch.object(bootstrap, "enabled_steps", lambda: []), \
            patch.object(bootstrap, "_master_credentials", master if callable(master) else (lambda engine, secret_id=None: master)), \
            patch.object(bootstrap, "_bootstrap_postgresql", fake), patch.object(bootstrap, "_bootstrap_mysql", fake), \
            patch.object(bootstrap, "_unreachable", lambda host, port: not reachable), \
            patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
        bootstrap.lambda_handler(event, MagicMock())
    (args, kwargs), = sent
    return args[2], (args[3] or {}).get("Summary", "") if len(args) > 3 else "", kwargs.get("reason", "")


def _ok(master_user, master_pw, ro=None, ac=None):
    return {"engine": "x", "host": ro["host"], "users": [ro["username"], ac["username"]], "warnings": []}


def _down(master_user, master_pw, ro=None, ac=None):
    raise OSError("could not translate host name")


def test_handler__marks_the_secrets_of_a_target_it_applied(bootstrap):
    store = Store(bootstrap)
    status, summary, _ = _handle(bootstrap, _versioned("Create", [TARGET], "3"), _ok)
    assert status == "SUCCESS" and "extra=shop-pg2" in summary and "unreachable" not in summary
    for role in ("readonly", "action"):
        value = json.loads(store.values[f"dbops-t/db/shop-pg2/{role}"])
        assert value["bootstrap_applied"] == "3@shop-pg2.example.internal:5432"
        assert set(value) == {"username", "engine", "host", "port", "dbname", "password", "bootstrap_applied"}
    writes = len(store.put)
    # the same request again: nothing to write, the passwords stay
    before = dict(store.values)
    assert _handle(bootstrap, _versioned("Update", [TARGET], "3"), _ok)[0] == "SUCCESS"
    assert store.values == before and len(store.put) == writes


def test_handler__a_rollback_survives_a_target_that_was_deleted_after_it_was_applied(bootstrap):
    """The failed update sends the previous list again. shop-pg2 was applied with that run version and is gone now."""
    store = Store(bootstrap)
    assert _handle(bootstrap, _versioned("Create", [TARGET, MYSQL_TARGET], "1"), _ok)[0] == "SUCCESS"
    before = dict(store.values)

    def fake(master_user, master_pw, ro=None, ac=None):
        if ro["host"].startswith("shop-pg2"):
            raise OSError("could not translate host name")
        return _ok(master_user, master_pw, ro, ac)

    with patch.object(bootstrap, "_unreachable", lambda host, port: host.startswith("shop-pg2")):
        sent = []
        with patch.dict(os.environ, ENV), patch.object(bootstrap, "enabled_steps", lambda: []), \
                patch.object(bootstrap, "_master_credentials", lambda engine, secret_id=None: ("admin", "pw")), \
                patch.object(bootstrap, "_bootstrap_postgresql", fake), patch.object(bootstrap, "_bootstrap_mysql", fake), \
                patch.object(bootstrap, "_cfn_respond", lambda *a, **k: sent.append((a, k))):
            bootstrap.lambda_handler(_versioned("Update", [TARGET, MYSQL_TARGET], "1"), MagicMock())
    (args, _), = sent
    assert args[2] == "SUCCESS"
    assert "extra=shop-my2" in args[3]["Summary"] and "unreachable=shop-pg2" in args[3]["Summary"]
    assert "not re-checked (OSError)" in args[3]["Summary"]
    assert store.values == before                                             # nothing rewritten, nothing deleted


def test_handler__a_deleted_master_secret_of_an_unreachable_applied_target_is_tolerated_too(bootstrap):
    """RDS deletes the managed master secret together with the database."""
    Store(bootstrap)
    assert _handle(bootstrap, _versioned("Create", [TARGET], "1"), _ok)[0] == "SUCCESS"

    def gone(engine, secret_id=None):
        raise NotFound(secret_id)

    status, summary, _ = _handle(bootstrap, _versioned("Update", [TARGET], "1"), _ok, reachable=False, master=gone)
    assert status == "SUCCESS" and "unreachable=shop-pg2" in summary


@pytest.mark.parametrize("case", ["never applied", "another run version", "reachable", "another address"])
def test_handler__an_unreachable_target_still_fails_when_it_is_not_known_to_be_applied(bootstrap, case):
    store = Store(bootstrap)
    target = dict(TARGET)
    if case != "never applied":
        assert _handle(bootstrap, _versioned("Create", [TARGET], "1"), _ok)[0] == "SUCCESS"
    version = "2" if case == "another run version" else "1"
    if case == "another address":
        target["host"] = "shop-pg2-restored.example.internal"
    status, summary, reason = _handle(bootstrap, _versioned("Update", [target], version), _down,
                                      reachable=(case == "reachable"))
    assert status == "FAILED" and "shop-pg2" in reason and "OSError" in reason
    if case != "never applied":                       # a failed run leaves the earlier mark as it was
        assert json.loads(store.values["dbops-t/db/shop-pg2/action"])["bootstrap_applied"] == "1@shop-pg2.example.internal:5432"


def test_run__a_direct_call_neither_marks_nor_tolerates(bootstrap):
    store = Store(bootstrap, {MASTER: json.dumps({"username": "root2", "password": FAKE_MASTER_TWO_PW})})
    with patch.dict(os.environ, {**ENV, "EXTRA_TARGETS": json.dumps([TARGET])}), \
            patch.object(bootstrap, "enabled_steps", lambda: []), patch.object(bootstrap, "_bootstrap_postgresql", _ok):
        summary = bootstrap.run()
    assert summary["extra"] == ["shop-pg2"] and summary["unreachable"] == []
    assert "bootstrap_applied" not in json.loads(store.values["dbops-t/db/shop-pg2/action"])
    with patch.dict(os.environ, {**ENV, "EXTRA_TARGETS": json.dumps([TARGET])}), \
            patch.object(bootstrap, "enabled_steps", lambda: []), patch.object(bootstrap, "_bootstrap_postgresql", _down), \
            patch.object(bootstrap, "_unreachable", lambda host, port: True), pytest.raises(RuntimeError):
        bootstrap.run()


def test_unreachable__is_a_plain_tcp_connect(bootstrap):
    opened = []

    class Sock:
        def close(self):
            opened.append("closed")

    def connect(address, timeout):
        opened.append((address, timeout))
        if address[0] == "gone.example.internal":
            raise OSError("Name or service not known")
        return Sock()

    with patch.object(bootstrap.socket, "create_connection", connect):
        assert bootstrap._unreachable("gone.example.internal", 5432) is True
        assert bootstrap._unreachable("here.example.internal", "3306") is False
    assert opened == [(("gone.example.internal", 5432), 5), (("here.example.internal", 3306), 5), "closed"]
