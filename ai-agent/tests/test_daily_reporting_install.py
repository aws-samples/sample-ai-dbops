"""Install path of the bundled daily reporting collector (daily.reporting_service).

Secret and TLS rules of the adapters, the runner's wait mode, the image contract (Dockerfile, RDS CA
installer) and the offline install helper (policy render, binding contract). Offline: fake boto3 and
drivers, sockets blocked; no AWS, cluster, docker or network call.
"""
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

import yaml

AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))
from daily import adapters  # noqa: E402
from daily import reporting_config as rc  # noqa: E402
from daily import reporting_service as rs  # noqa: E402
from daily import scoped_capture  # noqa: E402
from test_reporting_service import config, setUpModule, tearDownModule  # noqa: E402,F401

# 테스트 픽스처: 가짜 비밀번호와 Secrets Manager 이름 참조 — 실제 자격증명이 아니다.
FAKE_PW = "pw"
FAKE_LEAK_PW = "hunter2"
EMPTY = ""
MY_A_SM_NAME = "db-monitoring/my-a"


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, AGENT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INSTALL = _load("daily_reporting_install_under_test", "setup/daily-reporting-install.py")
RENDER = _load("render_daily_reporting_under_test", "setup/render-daily-reporting.py")
CA = _load("install_rds_ca_under_test", "daily/tls/install_rds_ca.py")

ACCOUNT, REGION, PROJECT, CLUSTER = "123456789012", "ap-northeast-2", "dbops-s1", "dbops-s1-eks"
KMS_KEY = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1111aaaa-2222-3333-4444-555566667777"
IMAGE = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}/daily-reporting@sha256:" + "b" * 64
RDS_HOST = "app.cluster-abc123.ap-northeast-2.rds.amazonaws.com"
CACHE_HOST = "master.app-valkey.abc123.apn2.cache.amazonaws.com"
PLAIN = "pl;ain}pw=hunter2"


class FakeSecrets:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.calls = payload, error, []

    def get_secret_value(self, SecretId):
        self.calls.append(SecretId)
        if self.error:
            raise self.error
        return {"SecretString": self.payload}


def fake_boto3(client):
    module = types.ModuleType("boto3")
    module.client = lambda service, region_name=None: client
    return mock.patch.dict(sys.modules, {"boto3": module})


def target(**overrides):
    base = {"server_id": "my-a", "engine": "mysql", "region": REGION, "secret_id": MY_A_SM_NAME,
            "endpoint": {"host": RDS_HOST, "port": 3306}, "options": {}}
    base.update(overrides)
    return base


class SecretRuleTests(unittest.TestCase):
    """adapters._secret follows installer/scripts/secret-password.py (plain text or JSON password)."""

    def secret(self, payload, **overrides):
        with fake_boto3(FakeSecrets(payload)):
            return adapters._secret(target(**overrides))

    def refused(self, payload, **overrides):
        with fake_boto3(FakeSecrets(payload)), self.assertRaises(adapters.AdapterError) as raised:
            adapters._secret(target(**overrides))
        return raised.exception

    def test_json_username_wins_over_node_username(self):
        value = self.secret(json.dumps({"username": "secret_user", "password": FAKE_PW}), username="node_user")
        self.assertEqual((value["username"], value["password"]), ("secret_user", "pw"))

    def test_json_without_username_uses_node_username(self):
        value = self.secret(json.dumps({"password": FAKE_PW, "host": RDS_HOST}), username="dbmonitor")
        self.assertEqual((value["username"], value["password"], value["host"]), ("dbmonitor", "pw", RDS_HOST))

    def test_json_without_any_username_or_password_is_invalid_without_values(self):
        error = self.refused(json.dumps({"password": FAKE_LEAK_PW}))
        self.assertEqual(error.code, "secret_invalid")
        for payload in ({"username": "u", "password": EMPTY}, {"user": "u", "pass": FAKE_LEAK_PW},
                        {"username": 5, "password": FAKE_LEAK_PW}):
            error = self.refused(json.dumps(payload), username="dbmonitor")
            self.assertEqual(error.code, "secret_invalid")
            self.assertNotIn("hunter2", str(error))

    def test_plain_text_secret_is_the_password_and_needs_the_node_username(self):
        value = self.secret(PLAIN, username="dbmonitor")
        self.assertEqual(value, {"username": "dbmonitor", "password": PLAIN})
        error = self.refused(PLAIN)
        self.assertEqual(error.code, "secret_invalid")
        self.assertIn("plain-text secret needs the node username", str(error))
        self.assertNotIn("hunter2", str(error))

    def test_valkey_accepts_a_password_only_secret(self):
        """ElastiCache AUTH tokens and requirepass are usually a plain-text secret with no user."""
        for payload, password in ((PLAIN, PLAIN), (json.dumps({"password": FAKE_PW}), "pw")):
            with self.subTest(payload=payload):
                with fake_boto3(FakeSecrets(payload)):
                    value = adapters._secret(target(engine="valkey"), username_optional=True)
                self.assertEqual((value["username"], value["password"]), ("", password))
                with fake_boto3(FakeSecrets(payload)):
                    value = adapters._secret(target(engine="valkey", username="monitor"), username_optional=True)
                self.assertEqual(value["username"], "monitor")
        for payload in ("", json.dumps({"username": "monitor"}), json.dumps({"password": EMPTY})):
            with self.subTest(refused=payload):
                with fake_boto3(FakeSecrets(payload)), self.assertRaises(adapters.AdapterError) as raised:
                    adapters._secret(target(engine="valkey"), username_optional=True)
                self.assertEqual(raised.exception.code, "secret_invalid")

    def valkey_connect(self, payload, **overrides):
        seen = {}
        redis = types.ModuleType("redis")

        class Redis:
            def __init__(self, **kw):
                seen.update(kw)

            def ping(self):
                return True
        redis.Redis = Redis
        with mock.patch.dict(sys.modules, {"redis": redis}), fake_boto3(FakeSecrets(payload)):
            adapters.ValkeyAdapter(target(engine="valkey", endpoint={"host": CACHE_HOST, "port": 6379}, **overrides),
                                   {"tls_required": False})
        return seen

    def test_valkey_adapter_sends_password_only_auth_without_a_username(self):
        seen = self.valkey_connect(PLAIN)
        self.assertEqual(seen["password"], PLAIN)
        self.assertNotIn("username", seen)
        seen = self.valkey_connect(PLAIN, username="monitor")
        self.assertEqual((seen["username"], seen["password"]), ("monitor", PLAIN))

    def test_sql_engines_still_need_a_username(self):
        pymysql = types.ModuleType("pymysql")
        pymysql.cursors = types.SimpleNamespace(DictCursor=object)
        pymysql.connect = lambda **kw: self.fail("connected without a username")
        psycopg2 = types.ModuleType("psycopg2")
        psycopg2.extras = types.ModuleType("psycopg2.extras")
        psycopg2.connect = lambda **kw: self.fail("connected without a username")
        oracledb = types.ModuleType("oracledb")
        oracledb.connect = lambda **kw: self.fail("connected without a username")
        pyodbc = types.ModuleType("pyodbc")
        pyodbc.drivers = lambda: ["ODBC Driver 18 for SQL Server"]
        pyodbc.connect = lambda *a, **kw: self.fail("connected without a username")
        modules = {"pymysql": pymysql, "psycopg2": psycopg2, "psycopg2.extras": psycopg2.extras, "oracledb": oracledb,
                   "pyodbc": pyodbc}
        cases = ((adapters.MySqlAdapter, "mysql"), (adapters.PostgresAdapter, "postgresql"),
                 (adapters.SqlServerAdapter, "sqlserver"), (adapters.OracleAdapter, "oracle"))
        for payload in (PLAIN, json.dumps({"password": FAKE_PW})):
            for adapter, engine in cases:
                with self.subTest(engine=engine, payload=payload):
                    with mock.patch.dict(sys.modules, modules), fake_boto3(FakeSecrets(payload)), \
                            self.assertRaises(adapters.AdapterError) as raised:
                        adapter(target(engine=engine), {})
                    self.assertEqual(raised.exception.code, "secret_invalid")
        source = Path(adapters.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("username_optional=True"), 1)
        self.assertLess(source.index("class ValkeyAdapter"), source.index("username_optional=True"))
        self.assertLess(source.index("username_optional=True"), source.index("class ElastiCacheAdapter"))

    def test_non_object_json_is_treated_as_plain_text(self):
        for payload in ('"quoted-hunter2"', "12345", '["hunter2"]'):
            self.assertEqual(self.secret(payload, username="dbmonitor"),
                             {"username": "dbmonitor", "password": payload})
            self.assertNotIn("hunter2", str(self.refused(payload)))

    def test_lookup_failure_never_carries_the_message(self):
        with fake_boto3(FakeSecrets(error=RuntimeError("SecretString=hunter2"))), \
                self.assertRaises(adapters.AdapterError) as raised:
            adapters._secret(target(username="dbmonitor"))
        self.assertEqual(raised.exception.code, "secret_unavailable")
        self.assertNotIn("hunter2", str(raised.exception))

    def test_secret_host_is_compared_only_for_json_secrets(self):
        json_secret = self.secret(json.dumps({"password": FAKE_PW, "host": "other.example.com"}), username="u")
        with self.assertRaises(adapters.AdapterError) as raised:
            adapters._endpoint(target(), json_secret, 3306)
        self.assertEqual(raised.exception.code, "endpoint_mismatch")
        plain_secret = self.secret(PLAIN, username="u")
        self.assertEqual(adapters._endpoint(target(), plain_secret, 3306), (RDS_HOST, 3306))

    def test_node_username_is_validated_and_reaches_the_capture_target(self):
        doc = copy.deepcopy(config())
        doc["nodes"][0]["username"] = "dbmonitor"
        cfg = rc.validate(doc)
        self.assertEqual(cfg["nodes"][0]["username"], "dbmonitor")
        self.assertNotIn("username", cfg["nodes"][1])
        for bad in ("bad user", "x" * 129, "1starts-with-digit", 7):
            broken = copy.deepcopy(doc)
            broken["nodes"][0]["username"] = bad
            with self.assertRaises(ValueError):
                rc.validate(broken)
        seen = []

        def factory(engine, built, options):
            seen.append(built)
            raise adapters.AdapterError("network", "fake")
        scoped_capture.probe_node(cfg["nodes"][0], client_factory=factory)
        self.assertEqual(seen[0]["username"], "dbmonitor")


class AutoCaTests(unittest.TestCase):
    """tls_required without tls_ca_bundle picks the image bundle only for AWS managed endpoints."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rds = Path(tmp.name) / "rds-global-bundle.pem"
        self.system = Path(tmp.name) / "ca-certificates.crt"
        for path in (self.rds, self.system):
            path.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        patcher = mock.patch.object(adapters, "AUTO_CA_BUNDLES", ((".rds.amazonaws.com", str(self.rds)),
                                                                  (".cache.amazonaws.com", str(self.system))))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_image_paths_are_the_dockerfile_paths(self):
        dockerfile = (AGENT / "daily" / "Dockerfile").read_text(encoding="utf-8")
        self.assertEqual(adapters.RDS_CA_BUNDLE, "/etc/dbops/tls/rds-global-bundle.pem")
        self.assertIn("--bundle " + adapters.RDS_CA_BUNDLE, dockerfile)
        self.assertEqual(adapters.SYSTEM_CA_BUNDLE, "/etc/ssl/certs/ca-certificates.crt")

    def test_rds_and_elasticache_hosts_use_the_image_bundles(self):
        self.assertEqual(adapters._tls({}, "mysql", RDS_HOST), {"required": True, "ca": str(self.rds), "auto": True})
        self.assertEqual(adapters._tls({}, "postgresql", RDS_HOST.upper() + ".")["ca"], str(self.rds))
        self.assertEqual(adapters._tls({}, "valkey", CACHE_HOST)["ca"], str(self.system))

    def test_other_hosts_still_need_an_explicit_bundle(self):
        for host in ("db.internal", "rds.amazonaws.com.evil.example", "evilrds.amazonaws.com", ""):
            with self.assertRaises(adapters.AdapterError) as raised:
                adapters._tls({}, "mysql", host)
            self.assertEqual(raised.exception.code, "tls_ca_missing")
            self.assertIn("requires options.tls_ca_bundle", str(raised.exception))

    def test_missing_automatic_bundle_fails_closed_with_the_path(self):
        self.rds.unlink()
        with self.assertRaises(adapters.AdapterError) as raised:
            adapters._tls({}, "mysql", RDS_HOST)
        self.assertEqual(raised.exception.code, "tls_ca_missing")
        self.assertIn(str(self.rds), str(raised.exception))

    def test_explicit_bundle_and_tls_off_are_unchanged(self):
        self.assertEqual(adapters._tls({"tls_ca_bundle": "/config/ca.pem"}, "mysql", RDS_HOST),
                         {"required": True, "ca": "/config/ca.pem", "auto": False})
        self.assertEqual(adapters._tls({"tls_required": False}, "mysql", RDS_HOST),
                         {"required": False, "ca": None, "auto": False})
        with self.assertRaises(adapters.AdapterError):
            adapters._tls({"tls_required": "yes"}, "mysql", RDS_HOST)

    def test_mysql_postgres_and_valkey_adapters_pass_the_automatic_bundle(self):
        seen = {}
        pymysql = types.ModuleType("pymysql")
        pymysql.cursors = types.SimpleNamespace(DictCursor=object)
        pymysql.connect = lambda **kw: seen.setdefault("mysql", kw)
        psycopg2 = types.ModuleType("psycopg2")
        psycopg2.extras = types.ModuleType("psycopg2.extras")

        class PgConnection:
            closed = 0

            def set_session(self, **_):
                pass
        psycopg2.connect = lambda **kw: seen.setdefault("postgresql", kw) and PgConnection()
        redis = types.ModuleType("redis")

        class Redis:
            def __init__(self, **kw):
                seen["valkey"] = kw

            def ping(self):
                return True
        redis.Redis = Redis
        modules = {"pymysql": pymysql, "psycopg2": psycopg2, "psycopg2.extras": psycopg2.extras, "redis": redis}
        payload = json.dumps({"password": FAKE_PW, "host": RDS_HOST})
        with mock.patch.dict(sys.modules, modules), fake_boto3(FakeSecrets(payload)):
            adapters.MySqlAdapter(target(endpoint={}, username="dbmonitor"), {})
            adapters.PostgresAdapter(target(engine="postgresql", endpoint={}, username="dbmonitor"), {})
        with mock.patch.dict(sys.modules, modules):
            adapters.ValkeyAdapter(target(engine="valkey", secret_id=None,
                                          endpoint={"host": CACHE_HOST, "port": 6379}), {})
        self.assertEqual(seen["mysql"]["ssl"], {"ca": str(self.rds), "check_hostname": True})
        self.assertEqual((seen["postgresql"]["sslmode"], seen["postgresql"]["sslrootcert"]), ("verify-full", str(self.rds)))
        self.assertEqual((seen["valkey"]["ssl_ca_certs"], seen["valkey"]["ssl_check_hostname"]), (str(self.system), True))


class Stop:
    """stop.wait stand-in: runs one scripted step per poll; True stops the runner."""

    def __init__(self, *steps):
        self.steps, self.waits = list(steps), []

    def wait(self, seconds):
        self.waits.append(seconds)
        step = self.steps.pop(0) if self.steps else None
        return True if step is None else bool(step())

    def set(self):
        pass


class FakeService:
    def __init__(self):
        self.ticks = 0

    def tick(self, cfg):
        self.ticks += 1


class FakeStore:
    closed = False

    def close(self):
        self.closed = True

    def outbox_rows(self):
        return []


class WaitModeTests(unittest.TestCase):
    """D8: run waits (no AWS client, no state lock) while disabled, invalid or opposed by the legacy runner."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cfgdir, self.state = self.dir / "config", self.dir / "state"
        self.cfgdir.mkdir()
        self.write(enabled=False)
        self.legacy(False)
        self.service, self.store, self.built = FakeService(), FakeStore(), []

        def build(cfg, state_dir, *rest):
            self.built.append(cfg["enabled"])
            return self.service, self.store
        patcher = mock.patch.object(rs, "build", build)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, enabled=True, text=None):
        doc = copy.deepcopy(config())
        doc["enabled"] = enabled
        (self.cfgdir / rc.CONFIG_FILENAME).write_text(text if text is not None else json.dumps(doc), encoding="utf-8")

    def legacy(self, enabled):
        (self.cfgdir / "ai-daily.yaml").write_text(f"enabled: {str(enabled).lower()}\n", encoding="utf-8")

    def run_cli(self, *argv, stop=None):
        out = io.StringIO()
        code = rs.main([*argv, "--config", str(self.cfgdir), "--state", str(self.state)],
                       factories={"stdout": out, "stop": stop or Stop()})
        return code, out.getvalue()

    def status(self):
        return json.loads((self.state / rs.STATUS_FILENAME).read_text(encoding="utf-8"))

    def test_disabled_run_waits_without_clients_or_lock_and_records_status(self):
        stop = Stop()
        code, _ = self.run_cli("run", stop=stop)
        self.assertEqual(code, 0)
        self.assertEqual(self.built, [])
        self.assertEqual(stop.waits, [rs.POLL_SECONDS])
        self.assertEqual(self.status()["state"], "waiting")
        self.assertIn("disabled", self.status()["reason"])
        self.assertRegex(self.status()["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertTrue((self.state / "heartbeat").is_file())
        self.assertFalse((self.state / "daily-reporting.lock").exists())
        self.assertNotIn("dbops-daily-bkt", (self.state / rs.STATUS_FILENAME).read_text(encoding="utf-8"))

    def test_waiting_runner_starts_when_the_config_is_enabled(self):
        stop = Stop(lambda: self.write(enabled=True), lambda: True)
        code, _ = self.run_cli("run", stop=stop)
        self.assertEqual(code, 0)
        self.assertEqual(self.built, [True])
        self.assertEqual(self.service.ticks, 1)
        self.assertTrue(self.store.closed)
        self.assertEqual(self.status()["state"], "running")

    def test_legacy_conflict_waits_then_clears(self):
        self.write(enabled=True)
        self.legacy(True)
        seen = []
        stop = Stop(lambda: seen.append(self.status()) or self.legacy(False), lambda: True)
        self.assertEqual(self.run_cli("run", stop=stop)[0], 0)
        self.assertEqual(seen[0]["state"], "waiting")
        self.assertIn("ai-daily.yaml", seen[0]["reason"])
        self.assertEqual(self.built, [True])

    def test_invalid_config_waits_in_run_but_fails_in_validate_and_once(self):
        self.write(text="{not valid")
        stop = Stop(lambda: self.write(enabled=True), lambda: True)
        self.assertEqual(self.run_cli("run", stop=stop)[0], 0)
        self.assertEqual(self.built, [True])
        self.write(text="{not valid")
        self.assertEqual(self.run_cli("validate")[0], 2)
        self.assertEqual(self.run_cli("once")[0], 2)

    def test_validate_and_once_keep_their_exit_codes(self):
        self.assertEqual(self.run_cli("validate")[0], 0)
        code, out = self.run_cli("once")
        self.assertEqual(code, 3)
        self.assertIn("disabled", json.loads(out)["refused"])
        self.write(enabled=True)
        self.legacy(True)
        self.assertEqual(self.run_cli("validate")[0], 2)
        self.assertEqual(self.run_cli("once")[0], 3)
        self.assertEqual(self.built, [])


class ImageContractTests(unittest.TestCase):
    """D6 and D10: the bundled runner is the image default and the RDS CA bundle is pinned."""

    def setUp(self):
        self.dockerfile = (AGENT / "daily" / "Dockerfile").read_text(encoding="utf-8")

    def test_default_entrypoint_is_the_bundled_runner_and_legacy_names_its_command(self):
        self.assertIn('ENTRYPOINT ["python3", "-m", "daily.reporting_service"]', self.dockerfile)
        self.assertIn('CMD ["run", "--config", "/config", "--state", "/state"]', self.dockerfile)
        self.assertIn("USER 10001:10001", self.dockerfile)
        legacy = [doc for doc in yaml.safe_load_all((AGENT / "daily" / "deployment.yaml").read_text(encoding="utf-8"))
                  if doc and doc.get("kind") == "Deployment"]
        self.assertTrue(legacy)
        for doc in legacy:
            for container in doc["spec"]["template"]["spec"]["containers"]:
                self.assertEqual(container["command"], ["python3", "-m", "daily.service"])

    def test_rds_ca_layer_is_pinned_and_keeps_the_private_ca_layer(self):
        self.assertIn("ARG RDS_CA_BUNDLE_URL=https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem",
                      self.dockerfile)
        self.assertIn("ARG RDS_CA_BUNDLE_SHA256=90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b",
                      self.dockerfile)
        self.assertIn("COPY daily/tls/install_rds_ca.py /tmp/install_rds_ca.py", self.dockerfile)
        self.assertIn("--trust-dir /usr/local/share/ca-certificates", self.dockerfile)
        self.assertIn("update-ca-certificates", self.dockerfile.split("2.6단계", 1)[1])
        self.assertIn("ARG TLS_CA_FILE=", self.dockerfile)
        self.assertLess(self.dockerfile.index("2.6단계"), self.dockerfile.index("USER 10001:10001"))
        self.assertEqual(list((AGENT / "daily").rglob("*.pem")), [])

    def test_every_copy_source_exists_in_the_ai_agent_context(self):
        joined = self.dockerfile.replace("\\\n", " ")
        for line in joined.splitlines():
            if line.strip().startswith("COPY "):
                for source in [t for t in line.split()[1:] if not t.startswith("--")][:-1]:
                    self.assertTrue((AGENT / source).exists(), source)


class RdsCaInstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        block = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
        self.data = (block + block.replace("QUJD", "REVG")).encode()

    def test_mismatch_stops_the_build_with_both_values_and_the_update_steps(self):
        with self.assertRaises(SystemExit) as raised:
            CA.verify(self.data, "0" * 64)
        message = str(raised.exception)
        self.assertIn("0" * 64, message)
        self.assertIn(hashlib.sha256(self.data).hexdigest(), message)
        self.assertIn("RDS_CA_BUNDLE_SHA256", message)
        with self.assertRaises(SystemExit):
            CA.verify(self.data, "not-a-sha")
        with self.assertRaises(SystemExit):
            CA.fetch("http://truststore.pki.rds.amazonaws.com/global/global-bundle.pem")

    def test_install_writes_the_bundle_and_one_trust_file_per_certificate(self):
        bundle, trust = self.dir / "etc" / "dbops" / "tls" / "rds-global-bundle.pem", self.dir / "trust"
        trust.mkdir()
        (trust / "rds-global-999.crt").write_text("stale", encoding="utf-8")
        (trust / "other.crt").write_text("keep", encoding="utf-8")
        digest = CA.verify(self.data, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(CA.install(self.data, str(bundle), str(trust)), 2)
        self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), digest)
        self.assertEqual(sorted(p.name for p in trust.iterdir()), ["other.crt", "rds-global-001.crt", "rds-global-002.crt"])
        self.assertIn(b"REVG", (trust / "rds-global-002.crt").read_bytes())
        with self.assertRaises(SystemExit):
            CA.install(b"no certificates", str(bundle), str(trust))


def installer_config(**databases):
    return {"databases": databases or {"aurora_mysql": [{
        "name": "app", "password_secret_arn": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:db-monitoring/dbops-s1/aurora-mysql/dbmonitor-AbC123"}]}}


class InstallHelperTests(unittest.TestCase):
    """daily-reporting-install.py: IAM policy render and the binding contract the central console reads."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bucket = INSTALL.names(PROJECT, ACCOUNT, REGION, CLUSTER)["bucket"]

    def policy(self, config_doc=None):
        return INSTALL.render_policy(PROJECT, ACCOUNT, REGION, CLUSTER, self.bucket, KMS_KEY,
                                     config_doc if config_doc is not None else installer_config())

    def statement(self, policy, sid):
        return next(s for s in policy["Statement"] if s["Sid"] == sid)

    def test_policy_render_scopes_s3_to_the_prefix_and_has_no_subscribe(self):
        policy = self.policy()
        text = json.dumps(policy)
        self.assertNotIn("RENDER_", text)
        self.assertNotIn("_comment", text)
        actions = {a.lower() for s in policy["Statement"] for a in s["Action"]}
        self.assertNotIn("sns:subscribe", actions)
        self.assertNotIn("sns:unsubscribe", actions)
        self.assertEqual(self.statement(policy, "SnapshotObjectReadDelete")["Resource"],
                         f"arn:aws:s3:::{self.bucket}/daily-reporting/*")
        listing = self.statement(policy, "SnapshotListPrefix")
        self.assertEqual(listing["Condition"]["StringLike"]["s3:prefix"], ["daily-reporting/*"])
        put = self.statement(policy, "SnapshotPutSseKmsOnly")["Condition"]["StringEquals"]
        self.assertEqual(put["s3:x-amz-server-side-encryption-aws-kms-key-id"], KMS_KEY)

    def test_sns_kms_permission_is_bound_to_sns_and_this_account(self):
        statement = self.statement(self.policy(), "ReportTopicKmsViaSns")
        self.assertEqual(sorted(statement["Action"]), ["kms:Decrypt", "kms:GenerateDataKey*"])
        self.assertEqual(statement["Resource"], "*")
        self.assertEqual(statement["Condition"], {"StringEquals": {
            "kms:ViaService": f"sns.{REGION}.amazonaws.com", "kms:CallerAccount": ACCOUNT}})
        topics = self.statement(self.policy(), "ReportTopics")
        self.assertEqual(topics["Resource"], f"arn:aws:sns:{REGION}:{ACCOUNT}:{PROJECT}-daily-*")

    def test_secret_scope_keeps_same_account_region_arns_only(self):
        doc = installer_config(aurora_postgresql=[
            {"password_secret_arn": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pgreader"},
            {"password_secret_arn": f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:team/pg-other-AbC123"},
            {"password_secret_arn": f"arn:aws:secretsmanager:{REGION}:210987654321:secret:team/pg-x-AbC123"}])
        resources = self.statement(self.policy(doc), "DbSecretRead")["Resource"]
        self.assertEqual(resources, [
            f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:db-monitoring/*",
            f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pgreader",
            f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pgreader-??????"])
        self.assertEqual(INSTALL.secret_arns(doc, ACCOUNT, REGION)[1], 2)

    def test_elasticache_auth_token_secret_is_in_scope(self):
        # The central console imports a Valkey node with its auth_token_secret_arn as the secret.
        token = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:cache/app-token-AbC123"
        doc = installer_config(elasticache_redis=[
            {"name": "c", "auth_token_secret_arn": token},
            {"name": "d", "auth_token_secret_arn": f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:cache/x-AbC123"},
            {"name": "e", "auth_token_secret_arn": EMPTY}])
        self.assertEqual(INSTALL.secret_arns(doc, ACCOUNT, REGION), ([token], 1))
        self.assertIn(token, self.statement(self.policy(doc), "DbSecretRead")["Resource"])
        binding = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY, doc)
        self.assertEqual(binding["secret_arns"], [token])

    def test_name_ending_in_six_character_segment_is_treated_as_full_arn(self):
        # Ambiguous names fail closed: no extra wildcard that could match other secrets.
        doc = installer_config(aurora_postgresql=[
            {"password_secret_arn": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pg-reader"}])
        resources = self.statement(self.policy(doc), "DbSecretRead")["Resource"]
        self.assertIn(f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pg-reader", resources)
        self.assertNotIn(f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:team/pg-reader-??????", resources)

    def test_optional_statements_follow_the_installer_config(self):
        sids = {s["Sid"] for s in self.policy()["Statement"]}
        self.assertFalse(sids & {"ElastiCacheValkeyDescribe", "DynamoDbAccountMetadata", "DynamoDbMetadataDescribe"})
        doc = installer_config(elasticache_redis=[{"name": "c"}], dynamodb=[{"table_name": "orders"}])
        sids = {s["Sid"] for s in self.policy(doc)["Statement"]}
        self.assertTrue({"ElastiCacheValkeyDescribe", "DynamoDbAccountMetadata", "DynamoDbMetadataDescribe"} <= sids)

    def test_policy_refuses_foreign_bucket_or_key(self):
        with self.assertRaises(INSTALL.InstallError):
            INSTALL.render_policy(PROJECT, ACCOUNT, REGION, CLUSTER, "other-bucket", KMS_KEY, installer_config())
        with self.assertRaises(INSTALL.InstallError):
            INSTALL.render_policy(PROJECT, ACCOUNT, REGION, CLUSTER, self.bucket,
                                  KMS_KEY.replace(ACCOUNT, "210987654321"), installer_config())

    def test_binding_contract_storage_validates_and_file_is_private(self):
        config_file = self.dir / "config.yaml"
        config_file.write_text(yaml.safe_dump(installer_config()), encoding="utf-8")
        out = self.dir / "generated" / INSTALL.BINDING_FILENAME
        code = INSTALL.main(["binding", "--project", PROJECT, "--account", ACCOUNT, "--region", REGION,
                             "--cluster", CLUSTER, "--namespace", "db-monitoring", "--enabled", "true",
                             "--image", IMAGE, "--kms-key-arn", KMS_KEY, "--config", str(config_file),
                             "--out", str(out)])
        self.assertEqual(code, 0)
        binding = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(set(binding), {"schema", "project", "region", "account_id", "cluster", "namespace", "enabled",
                                        "image", "role_arn", "storage", "default_topic_arn", "topic_name_prefix",
                                        "secret_name_prefixes", "secret_arns", "deployment", "configmap", "written_at"})
        self.assertEqual(binding["schema"], "dbops.daily-reporting.binding/v1")
        self.assertEqual(binding["storage"], {"bucket": f"{PROJECT}-daily-{ACCOUNT}-{REGION}",
                                              "prefix": "daily-reporting", "kms_key_arn": KMS_KEY})
        self.assertEqual(binding["role_arn"], f"arn:aws:iam::{ACCOUNT}:role/{PROJECT}-{CLUSTER}-daily-reporting-role")
        self.assertEqual(binding["default_topic_arn"], f"arn:aws:sns:{REGION}:{ACCOUNT}:{PROJECT}-daily-report")
        self.assertEqual(binding["topic_name_prefix"], f"{PROJECT}-daily-")
        self.assertEqual(binding["secret_name_prefixes"], ["db-monitoring/"])
        self.assertEqual((binding["deployment"], binding["configmap"]), ("ai-daily-reporting", "ai-daily-reporting-config"))
        self.assertRegex(binding["written_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        document = rc.default_document()
        document["storage"].update(binding["storage"])
        self.assertEqual(rc.validate(document)["storage"]["prefix"], "daily-reporting")
        if os.name == "posix":
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in out.parent.iterdir()], [INSTALL.BINDING_FILENAME])

    def test_disable_keeps_the_binding_of_this_installation_only(self):
        out = self.dir / INSTALL.BINDING_FILENAME
        INSTALL.write_binding(out, INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True,
                                                         IMAGE, KMS_KEY, installer_config()))
        with self.assertRaises(INSTALL.InstallError):
            INSTALL.disable_binding(out, "other", ACCOUNT, REGION, CLUSTER)
        self.assertTrue(json.loads(out.read_text(encoding="utf-8"))["enabled"])
        INSTALL.disable_binding(out, PROJECT, ACCOUNT, REGION, CLUSTER)
        disabled = json.loads(out.read_text(encoding="utf-8"))
        self.assertIs(disabled["enabled"], False)
        self.assertEqual(disabled["storage"]["prefix"], "daily-reporting")
        self.assertIsNone(INSTALL.disable_binding(self.dir / "absent.json", PROJECT, ACCOUNT, REGION, CLUSTER))

    def stale_binding(self, **changes):
        out = self.dir / INSTALL.BINDING_FILENAME
        good = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY,
                                     installer_config())
        out.write_text(json.dumps(dict(good, **changes), indent=2) + "\n", encoding="utf-8")
        return out

    def test_disable_leaves_a_legacy_image_binding_unchanged_and_says_to_delete_it(self):
        # Bindings written before the <project>/daily-reporting rule used the <project>/collector repository.
        legacy = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}/collector@sha256:" + "b" * 64
        out = self.stale_binding(image=legacy)
        before = out.read_bytes()
        with self.assertRaises(INSTALL.InstallError) as refused:
            INSTALL.disable_binding(out, PROJECT, ACCOUNT, REGION, CLUSTER)
        message = str(refused.exception)
        self.assertIn("left unchanged", message)
        self.assertIn("Delete it and deploy again", message)
        self.assertIn(f"{PROJECT}/daily-reporting", message)
        self.assertEqual(out.read_bytes(), before)
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            code = INSTALL.main(["disable", "--project", PROJECT, "--account", ACCOUNT, "--region", REGION,
                                 "--cluster", CLUSTER, "--out", str(out)])
        self.assertEqual(code, 2)
        self.assertIn("Delete it and deploy again", err.getvalue())
        self.assertIn("image must be", err.getvalue())
        self.assertEqual(out.read_bytes(), before)

    def test_disable_refuses_another_installation_before_the_contract_check(self):
        legacy = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/other/collector@sha256:" + "b" * 64
        for field, value in (("project", "other"), ("account_id", "210987654321"), ("region", "us-east-1"),
                             ("cluster", "other-eks")):
            with self.subTest(field):
                out = self.stale_binding(image=legacy, **{field: value})
                before = out.read_bytes()
                with self.assertRaises(INSTALL.InstallError) as refused:
                    INSTALL.disable_binding(out, PROJECT, ACCOUNT, REGION, CLUSTER)
                self.assertIn("another installation", str(refused.exception))
                self.assertNotIn("Delete it", str(refused.exception))
                self.assertEqual(out.read_bytes(), before)

    def test_disable_of_an_unreadable_or_off_contract_binding_says_to_delete_it(self):
        out = self.dir / INSTALL.BINDING_FILENAME
        for name, text in (("not json", "{not json"), ("not a mapping", "[]\n"), ("empty mapping", "{}\n"),
                           ("other namespace", None)):
            with self.subTest(name):
                if text is None:
                    self.stale_binding(namespace="custom-ns")
                else:
                    out.write_text(text, encoding="utf-8")
                before = out.read_bytes()
                with self.assertRaises(INSTALL.InstallError) as refused:
                    INSTALL.disable_binding(out, PROJECT, ACCOUNT, REGION, CLUSTER)
                self.assertIn("Delete it and deploy again", str(refused.exception))
                self.assertEqual(out.read_bytes(), before)

    def test_disable_of_a_binding_with_non_string_list_items_says_to_delete_it(self):
        out = self.dir / INSTALL.BINDING_FILENAME
        for items in ([{"a": 1}], [f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:db-monitoring/x-AbC123", 1], [[]]):
            with self.subTest(items=items):
                self.stale_binding(secret_arns=items)
                before = out.read_bytes()
                with self.assertRaises(INSTALL.InstallError) as refused:
                    INSTALL.disable_binding(out, PROJECT, ACCOUNT, REGION, CLUSTER)
                self.assertIn("Delete it and deploy again", str(refused.exception))
                self.assertIn("secret_arns must be a sorted list of strings", str(refused.exception))
                err = io.StringIO()
                with mock.patch.object(sys, "stderr", err):
                    code = INSTALL.main(["disable", "--project", PROJECT, "--account", ACCOUNT, "--region", REGION,
                                         "--cluster", CLUSTER, "--out", str(out)])
                self.assertEqual(code, 2)
                self.assertIn("Delete it and deploy again", err.getvalue())
                self.assertEqual(out.read_bytes(), before)

    def test_binding_with_a_wrong_typed_value_is_refused_not_crashed(self):
        # A hand-edited file must end in the contract refusal, never in TypeError or AttributeError.
        good = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY,
                                     installer_config())
        wrong = (None, 1, 1.5, True, "x", [], {}, [{"a": 1}], [1], ["x", 1], [[]], {"a": 1})
        fields = [(key,) for key in good] + [("storage", key) for key in good["storage"]]
        for field in fields:
            for value in wrong:
                with self.subTest(field=field, value=value):
                    doc = copy.deepcopy(good)
                    target = doc if len(field) == 1 else doc["storage"]
                    target[field[-1]] = value
                    if doc == good:
                        continue
                    try:
                        INSTALL.check_binding(doc)
                    except (INSTALL.InstallError, ValueError):
                        continue
                    # The only accepted replacement: an installation without any listed secret ARN.
                    self.assertEqual((field, value), (("secret_arns",), []))

    def test_binding_namespace_must_be_db_monitoring(self):
        with self.assertRaises(INSTALL.InstallError) as refused:
            INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "custom-ns", True, IMAGE, KMS_KEY,
                                  installer_config())
        self.assertIn("db-monitoring", str(refused.exception))

    def test_binding_rejects_contract_drift(self):
        good = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY,
                                     installer_config())
        for key, value in (("storage", dict(good["storage"], prefix="daily-reporting/")),
                           ("image", IMAGE.split("@")[0] + ":latest"), ("written_at", "2026-12-06 10:00:00"),
                           ("secret_arns", ["arn:aws:secretsmanager:us-east-1:123456789012:secret:x-AbC123"])):
            with self.assertRaises((INSTALL.InstallError, ValueError)):
                INSTALL.check_binding(dict(good, **{key: value}))
        with self.assertRaises(INSTALL.InstallError):
            INSTALL.names("a" * 32, ACCOUNT, REGION, CLUSTER)

    def test_binding_image_must_be_this_installation_ecr_digest(self):
        """The central console accepts only <account>.dkr.ecr.<region>.amazonaws.com/<project>/daily-reporting@sha256:<64 hex>."""
        prefix = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}/daily-reporting@sha256:"
        self.assertEqual(INSTALL.names(PROJECT, ACCOUNT, REGION, CLUSTER)["image_prefix"], prefix)
        good = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY,
                                     installer_config())
        self.assertEqual(good["image"], IMAGE)
        registry = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
        digest = "b" * 64
        foreign = {
            "other account": IMAGE.replace(ACCOUNT, "210987654321", 1),
            "other region": IMAGE.replace(REGION, "us-west-2", 1),
            "other repository": f"{registry}/{PROJECT}/collector@sha256:{digest}",
            "other project": f"{registry}/other/daily-reporting@sha256:{digest}",
            "nested repository": f"{registry}/{PROJECT}/daily-reporting/x@sha256:{digest}",
            "tag only": f"{registry}/{PROJECT}/daily-reporting:latest",
            "uppercase digest": prefix + "B" * 64,
            "short digest": prefix + "b" * 63,
            "trailing newline": IMAGE + "\n",
            "public registry": f"public.ecr.aws/{PROJECT}/daily-reporting@sha256:{digest}",
            "not a string": None,
        }
        for name, image in foreign.items():
            with self.subTest(name):
                with self.assertRaises(INSTALL.InstallError) as refused:
                    INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, image, KMS_KEY,
                                          installer_config())
                self.assertIn(prefix, str(refused.exception))
                with self.assertRaises(INSTALL.InstallError):
                    INSTALL.check_binding(dict(good, image=image))


CENTRAL_BINDING = AGENT.parent / "central-console" / "dbops_console" / "daily_binding.py"
CENTRAL_ABSENT = ("A-B cross check not run: central-console/dbops_console/daily_binding.py (the central console's "
                  "binding reader) is not in this checkout; it runs where the installer helper and the central console "
                  "are both present")


@unittest.skipUnless(CENTRAL_BINDING.is_file(), CENTRAL_ABSENT)
class CentralConsoleReadsInstallerBindingTests(unittest.TestCase):
    """The binding the installer helper writes is one the central console accepts, and the images the console
    refuses are refused when the binding is written."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("central_daily_binding_under_test", CENTRAL_BINDING)
        cls.central = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.central)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.config_file = self.dir / "config.yaml"
        self.config_file.write_text(yaml.safe_dump(installer_config()), encoding="utf-8")
        self.out = self.dir / INSTALL.BINDING_FILENAME
        self.expected = {"project": PROJECT, "region": REGION, "account_id": ACCOUNT, "cluster": CLUSTER}

    def write(self, enabled, image=IMAGE):
        return INSTALL.main(["binding", "--project", PROJECT, "--account", ACCOUNT, "--region", REGION,
                             "--cluster", CLUSTER, "--namespace", "db-monitoring", "--enabled", enabled,
                             "--image", image, "--kms-key-arn", KMS_KEY, "--config", str(self.config_file),
                             "--out", str(self.out)])

    def test_written_and_disabled_bindings_are_accepted(self):
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.write(enabled), 0)
                doc, refusal = self.central.parse(self.out.read_bytes(), self.expected)
                self.assertEqual(refusal, "")
                self.assertIs(doc["enabled"], enabled == "true")
                self.assertEqual(doc["image"], IMAGE)
                self.assertTrue(self.central.topic_allowed(doc, doc["default_topic_arn"]))
                self.assertTrue(self.central.secret_allowed(doc, installer_config()["databases"]["aurora_mysql"][0]
                                                            ["password_secret_arn"], REGION))
        self.assertEqual(self.write("true"), 0)
        INSTALL.disable_binding(self.out, PROJECT, ACCOUNT, REGION, CLUSTER)
        doc, refusal = self.central.parse(self.out.read_bytes(), self.expected)
        self.assertEqual((refusal, doc["enabled"]), ("", False))
        _doc, refusal = self.central.parse(self.out.read_bytes(), dict(self.expected, cluster="other-eks"))
        self.assertEqual(refusal, "daily_binding_other_installation")

    def test_legacy_image_binding_is_refused_even_disabled_so_disable_keeps_it_for_deletion(self):
        # Rewriting only enabled:false would still leave a file the central console refuses.
        self.assertEqual(self.write("true"), 0)
        legacy = json.loads(self.out.read_text(encoding="utf-8"))
        legacy["image"] = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}/collector@sha256:" + "b" * 64
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.out.write_text(json.dumps(dict(legacy, enabled=enabled), indent=2) + "\n", encoding="utf-8")
                _doc, refusal = self.central.parse(self.out.read_bytes(), self.expected)
                self.assertNotEqual(refusal, "")
        before = self.out.read_bytes()
        with self.assertRaises(INSTALL.InstallError) as refused:
            INSTALL.disable_binding(self.out, PROJECT, ACCOUNT, REGION, CLUSTER)
        self.assertIn("Delete it and deploy again", str(refused.exception))
        self.assertEqual(self.out.read_bytes(), before)

    def test_central_console_accepts_the_valkey_auth_token_secret(self):
        token = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:cache/app-token-AbC123"
        doc = installer_config(elasticache_redis=[{"name": "c", "auth_token_secret_arn": token}])
        self.config_file.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.assertEqual(self.write("true"), 0)
        record, refusal = self.central.parse(self.out.read_bytes(), self.expected)
        self.assertEqual(refusal, "")
        self.assertTrue(self.central.secret_allowed(record, token, REGION))
        self.assertFalse(self.central.secret_allowed(
            record, f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:cache/other-token-AbC123", REGION))

    def test_images_the_central_console_refuses_are_refused_when_writing(self):
        good = INSTALL.build_binding(PROJECT, ACCOUNT, REGION, CLUSTER, "db-monitoring", True, IMAGE, KMS_KEY,
                                     installer_config())
        registry = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
        digest = "@sha256:" + "b" * 64
        cases = {
            "other repository name": f"{registry}/dbops/daily-reporting{digest}",
            "other repository": f"{registry}/{PROJECT}/collector{digest}",
            "other account": f"111122223333.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}/daily-reporting{digest}",
            "other region": f"{ACCOUNT}.dkr.ecr.us-west-2.amazonaws.com/{PROJECT}/daily-reporting{digest}",
            "tag and digest": f"{registry}/{PROJECT}/daily-reporting:v1{digest}",
            "tag only": f"{registry}/{PROJECT}/daily-reporting:v1",
            "public registry": f"public.ecr.aws/{PROJECT}/daily-reporting{digest}",
        }
        for name, image in cases.items():
            with self.subTest(name):
                doc, refusal = self.central.check(json.loads(json.dumps(dict(good, image=image))), self.expected)
                self.assertEqual((doc, refusal), (None, "daily_binding_invalid"))
                self.assertEqual(self.write("true", image), 2)
                self.assertFalse(self.out.exists())


class RendererPreserveTests(unittest.TestCase):
    """deploy.sh keeps the published ConfigMap (--without-configmap) and an existing state PVC (--without-pvc)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "daily-reporting.yaml").write_text((AGENT / "config/daily-reporting.yaml").read_text(encoding="utf-8"),
                                                       encoding="utf-8")
        (self.dir / "ai-daily.yaml").write_text("enabled: false\n", encoding="utf-8")

    def render(self, *extra):
        out = io.StringIO()
        argv = ["--config-dir", str(self.dir), "--image", IMAGE, "--role-arn",
                f"arn:aws:iam::{ACCOUNT}:role/{PROJECT}-{CLUSTER}-daily-reporting-role",
                "--region", REGION, "--allow-disabled", *extra]
        with mock.patch.object(sys, "stdout", out):
            code = RENDER.main(argv)
        self.assertIn(code, (0, None))
        return [doc for doc in yaml.safe_load_all(out.getvalue()) if doc]

    def test_without_configmap_renders_everything_but_the_configmap(self):
        full = self.render()
        kept = self.render("--without-configmap")
        self.assertEqual([o["kind"] for o in full], ["ServiceAccount", "PersistentVolumeClaim", "ConfigMap", "Deployment"])
        self.assertEqual([o["kind"] for o in kept], ["ServiceAccount", "PersistentVolumeClaim", "Deployment"])
        for doc in kept:
            self.assertEqual(doc["metadata"]["labels"]["app"], "ai-daily-reporting")
        volumes = kept[-1]["spec"]["template"]["spec"]["volumes"]
        self.assertIn("ai-daily-reporting-config", json.dumps(volumes))

    def test_without_pvc_leaves_the_state_volume_to_the_existing_claim(self):
        self.assertEqual([o["kind"] for o in self.render("--without-pvc")], ["ServiceAccount", "ConfigMap", "Deployment"])
        kept = self.render("--without-configmap", "--without-pvc")
        self.assertEqual([o["kind"] for o in kept], ["ServiceAccount", "Deployment"])
        volumes = kept[-1]["spec"]["template"]["spec"]["volumes"]
        self.assertIn({"name": "state", "persistentVolumeClaim": {"claimName": "ai-daily-reporting-state"}}, volumes)


if __name__ == "__main__":
    unittest.main()
