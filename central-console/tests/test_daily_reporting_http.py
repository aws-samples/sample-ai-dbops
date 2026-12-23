"""Localhost HTTP login->GET->draft->approve->apply->readback for /api/daily-reporting with the real
runtime validator (ai-agent/daily/reporting_config.py) on a temporary copy. Only loopback sockets are
used; external name resolution fails the test. No AWS, SNS, DB or deployment.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import http.client
from http_boundary_assertions import assert_header_refused
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import daily_reporting as DR  # noqa: E402
from dbops_console.auth import Auth, password_hash  # noqa: E402
from dbops_console.server import Server  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

COPY_DIRS = ("central-console/dbops_console", "central-console/web", "ai-agent/daily")
COPY_FILES = (DR.CONFIG_REL, DR.LEGACY_REL)
LOGIN_PW = "Local-test-password-123"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DB_CRED_ARN = "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:dbops/my1"
TOPIC = "arn:aws:sns:ap-northeast-2:111122223333:dbops-daily-dba"
KMS = "arn:aws:kms:ap-northeast-2:111122223333:key/0000aaaa-bb11-cc22-dd33-eeeeffff0000"


def node(identifier, engine="mysql", **extra):
    port = {"mysql": 3306, "postgresql": 5432}.get(engine, 1433)
    return {"id": identifier, "name": identifier, "engine": engine, "region": "ap-northeast-2",
            "endpoint": {"host": identifier + ".db.internal", "port": port}, "secret_id": DB_CRED_ARN,
            "database": extra.pop("database", "appdb"), "options": {}, "parameters_enabled": True,
            "accessible": True, "unavailable_reason": "", "deployment": "self_managed", **extra}


def group(identifier, node_ids, engine="postgresql", mode="primary_only", **extra):
    return {"id": identifier, "name": identifier, "engine": engine, "database": "appdb", "node_ids": node_ids,
            "enabled": True, "mode": mode, "replication": "physical" if mode == "primary_only" else "none", **extra}


def recipients(targets, **extra):
    return {"id": "dba", "name": "DBA", "enabled": True, "topic_arn": TOPIC, "emails": ["dba@example.com"],
            "target_ids": targets, **extra}


NODES = [node("my1"), node("pg1", "postgresql"), node("pg2", "postgresql")]
GROUPS = [group("pg-app", ["pg1", "pg2"]), group("my-app", ["my1"], "mysql", "standalone")]


class DailyReportingHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.external = []
        real_getaddrinfo = socket.getaddrinfo

        def guarded(host, *args, **kwargs):
            if str(host) not in LOOPBACK:
                cls.external.append(str(host))
                raise OSError("external name resolution is forbidden in this test")
            return real_getaddrinfo(host, *args, **kwargs)
        guard = patch("socket.getaddrinfo", guarded)
        guard.start()
        cls.addClassCleanup(guard.stop)
        cls.real_bytes = (ROOT / DR.CONFIG_REL).read_bytes()
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        for rel in COPY_DIRS:
            shutil.copytree(ROOT / rel, cls.repo / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for rel in COPY_FILES:
            (cls.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, cls.repo / rel)
        cls.default_bytes = (cls.repo / DR.CONFIG_REL).read_bytes()
        cls.store = Store(cls.root / "state/console.sqlite3", cls.repo)
        hashed = password_hash(LOGIN_PW)
        with cls.store.transaction() as db:
            for role in ("admin", "viewer", "editor", "approver"):
                db.execute("INSERT INTO users VALUES(?,?,?)", (role, role, hashed))
        cls.app = Service(cls.repo, cls.store)
        cls.server = Server(("127.0.0.1", 0), cls.app, Auth(cls.store), cls.repo / "central-console/web", "http://127.0.0.1")
        cls.port = cls.server.server_address[1]
        cls.origin = "http://127.0.0.1:" + str(cls.port)
        cls.server.origin = cls.origin
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop)
        cls.sessions = {}

    @classmethod
    def stop(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)

    @property
    def config(self):
        return self.repo / DR.CONFIG_REL

    def setUp(self):
        self.cookie, self.csrf = "", ""
        self.config.write_bytes(self.default_bytes)
        self.login("admin")

    def tearDown(self):
        self.assertEqual(self.external, [])
        self.assertEqual((ROOT / DR.CONFIG_REL).read_bytes(), self.real_bytes)

    def request(self, method, path, doc=None, overrides=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {"Origin": self.origin, "Content-Type": "application/json", "Cookie": self.cookie, "X-CSRF-Token": self.csrf}
        headers.update(overrides or {})
        headers = {k: v for k, v in headers.items() if v is not None}
        conn.request(method, path, json.dumps(doc) if doc is not None else None, headers)
        res = conn.getresponse(); status = res.status; hdr = dict(res.getheaders()); data = res.read(); conn.close()
        if "application/json" in hdr.get("Content-Type", ""):
            data = json.loads(data)
        return status, data, hdr

    def refused(self, doc, overrides=None, *, header_boundary=False, error_code='forbidden'):
        """Require the real rejection status/code and unchanged state; transport errors fail."""
        if header_boundary:
            assert_header_refused(self, '/api/changes', doc, overrides, unchanged_paths=(self.config,))
            return
        before = (self.store.revision(), self.store.changes(), self.store.audits(), self.config.read_bytes())
        status, body, _ = self.request('POST', '/api/changes', doc, overrides)
        self.assertEqual((status, body['error']['code']), (403, error_code))
        self.assertEqual((self.store.revision(), self.store.changes(), self.store.audits(), self.config.read_bytes()), before)

    def login(self, role):
        if role not in self.sessions:
            status, result, headers = self.request("POST", "/api/login", {"username": role, "password": LOGIN_PW},
                                                   {"Cookie": None, "X-CSRF-Token": None})
            self.assertEqual(status, 200, result)
            self.sessions[role] = (headers["Set-Cookie"].split(";")[0], result["csrf_token"])
        self.cookie, self.csrf = self.sessions[role]

    def get(self):
        status, body, _ = self.request("GET", "/api/daily-reporting")
        self.assertEqual(status, 200, body)
        return body

    def change_doc(self, kind, source_hash=None, **fields):
        current = self.get()
        document = current["data"]["document"]
        payload = {"kind": kind, "source_hash": current["data"]["source_hash"] if source_hash is None else source_hash}
        payload.update({k: document[k] for k in DR.KINDS[kind]})
        payload.update(fields)
        return {"section": "daily_reporting", "base_revision": current["revision"], "reason": "localhost daily test",
                "payload": payload}

    def draft(self, kind, expected=201, **fields):
        doc = self.change_doc(kind, **fields)
        self.login("editor")
        status, body, _ = self.request("POST", "/api/changes", doc)
        self.login("admin")
        self.assertEqual(status, expected, body)
        return body.get("change") or body

    def step(self, role, change, action, expected=200):
        self.login(role)
        status, body, _ = self.request("POST", "/api/changes/%s/%s" % (change["id"], action), {"reason": "reviewed localhost test"})
        self.login("admin")
        self.assertEqual(status, expected, body)
        return body

    def save(self, kind, **fields):
        change = self.draft(kind, **fields)
        self.step("approver", change, "approve")
        return self.step("admin", change, "apply")["change"]

    def error(self, kind, expected, **fields):
        body = self.draft(kind, **fields, expected=expected)
        self.assertEqual(set(body), {"error"})
        return body["error"]

    def test_default_read_contract_and_boundary(self):
        self.login("viewer")
        body = self.get()
        self.assertEqual(set(body), {"revision", "data"})
        data = body["data"]
        self.assertTrue({"document", "source_hash", "capabilities", "notes"} <= set(data))
        self.assertEqual(data["document"], DR.read(self.repo)["document"])
        self.assertIs(data["document"]["enabled"], False)
        self.assertEqual(data["document"]["recipient_groups"], [])
        self.assertIs(data["live_supported"], False)
        self.assertIs(data["capabilities"]["live_supported"], False)
        self.assertEqual(data["capabilities"]["default_engine"], "mysql")
        self.assertEqual(data["capabilities"]["mode_replication"], {"standalone": "none", "primary_only": "physical"})
        self.assertRegex(data["source_hash"], "^[0-9a-f]{64}$")
        self.assertEqual(self.request("GET", "/api/daily-reporting?x=1")[0], 400)
        self.assertEqual(self.request("GET", "/api/daily-reporting", overrides={"Cookie": ""})[0], 401)
        self.assertEqual(self.request("GET", "/api/daily-reporting", overrides={"Origin": "http://evil.invalid"})[0], 403)
        status, body, _ = self.request('PUT', '/api/daily-reporting')
        self.assertEqual((status, body['error']['code']), (405, 'method_not_allowed'))
        self.assertNotIn("daily", sys.modules)

    def test_admin_save_readback_and_section_patches_preserve_other_settings(self):
        result = self.save("collection", nodes=NODES, schema_groups=GROUPS, collection_time="02:30")
        self.assertEqual((result["status"], result["live_status"]), ("saved_local", "not_applied"))
        self.assertIs(result["plan"]["live_supported"], False)
        self.assertEqual(result["plan"]["kind"], "collection")
        self.assertIn(DR.VALIDATOR_REL, result["plan"]["bindings"])
        self.assertTrue(self.config.read_text(encoding="utf-8").startswith("# Grouped daily"))
        groups = [recipients(["node:my1", "node:pg1", "node:pg2", "schema:pg-app", "schema:my-app"])]
        self.save("recipients", recipient_groups=groups)
        document = self.get()["data"]["document"]
        self.assertEqual(document["collection_time"], "02:30")
        self.assertEqual([n["id"] for n in document["nodes"]], ["my1", "pg1", "pg2"])
        self.assertEqual(document["recipient_groups"][0]["target_ids"], groups[0]["target_ids"])
        storage = {"bucket": "dbops-daily-test", "prefix": "daily", "kms_key_arn": KMS, "retention_days": 30}
        self.save("collection", enabled=True, storage=storage)
        document = self.get()["data"]["document"]
        self.assertIs(document["enabled"], True)
        self.assertEqual(document["recipient_groups"][0]["emails"], ["dba@example.com"])
        self.assertEqual(document["schema_groups"][0]["node_ids"], ["pg1", "pg2"])
        self.assertEqual(DR._parse(self.config.read_text(encoding="utf-8")), document)
        self.assertNotIn("password", self.config.read_text(encoding="utf-8"))

    def test_inaccessible_rds_sqlserver_standby_save_and_readback(self):
        standby = node("ms2", "sqlserver", deployment="rds_sqlserver", accessible=False,
                       unavailable_reason="RDS Multi-AZ standby is not reachable")
        nodes = [node("ms1", "sqlserver", deployment="rds_sqlserver"), standby]
        self.save("collection", nodes=nodes, schema_groups=[group("ms-app", ["ms1", "ms2"], "sqlserver")])
        document = self.get()["data"]["document"]
        saved = next(n for n in document["nodes"] if n["id"] == "ms2")
        self.assertEqual((saved["accessible"], saved["unavailable_reason"]), (False, "RDS Multi-AZ standby is not reachable"))
        self.assertEqual(document["schema_groups"][0]["node_ids"], ["ms1", "ms2"])
        self.assertEqual(self.error("collection", 400, nodes=[node("ms3", "sqlserver", accessible=False)])["code"],
                         "validation_failed")

    def test_capabilities_follow_runtime_metadata(self):
        runtime = DR._snapshot(self.repo)["module"].capabilities()
        caps = self.get()["data"]["capabilities"]
        for key, value in runtime.items():
            if key != "live_supported":
                self.assertEqual(caps[key], value, key)
        self.assertIs(caps["live_supported"], False)
        self.assertEqual(caps["sql_schema_engines"], runtime["schema_group_engines"])

    def test_enable_requires_explicitly_disabled_legacy_runner(self):
        self.save("collection", nodes=[node("my1")])
        self.save("recipients", recipient_groups=[recipients(["node:my1"])])
        storage = {"bucket": "dbops-daily-test", "prefix": "daily", "kms_key_arn": KMS, "retention_days": 30}
        legacy = self.repo / DR.LEGACY_REL
        original = legacy.read_bytes()
        try:
            legacy.unlink()
            self.assertEqual(self.error("collection", 409, enabled=True, storage=storage)["code"], "legacy_daily_enabled")
            legacy.write_text("version: 1\nenabled: true\n", encoding="utf-8")
            self.assertEqual(self.error("collection", 409, enabled=True, storage=storage)["code"], "legacy_daily_enabled")
            self.save("collection", collection_time="02:00")
        finally:
            legacy.write_bytes(original)
        self.assertIs(self.get()["data"]["document"]["enabled"], False)

    def test_roles_csrf_and_origin(self):
        doc = self.change_doc("collection", collection_time="02:00")
        self.login("viewer")
        self.refused(doc)
        self.login("editor")
        self.refused(doc, {"X-CSRF-Token": "wrong"}, error_code="csrf_refused")
        self.refused(doc, {"Origin": None}, header_boundary=True)
        self.refused(doc, {"Origin": "http://evil.invalid"}, header_boundary=True)
        change = self.draft("collection", collection_time="02:00")
        self.assertEqual(self.config.read_bytes(), self.default_bytes)
        self.step("viewer", change, "approve", 403)
        self.step("editor", change, "approve", 403)
        self.step("approver", change, "approve")
        self.step("editor", change, "apply", 403)
        self.step("approver", change, "apply", 403)
        self.step("admin", change, "apply")
        self.step("admin", change, "deploy", 403)
        self.assertEqual(self.get()["data"]["document"]["collection_time"], "02:00")

    def test_stale_source_and_revision(self):
        self.assertEqual(self.error("collection", 409, source_hash="0" * 64)["code"], "source_changed")
        first = self.draft("collection", collection_time="02:00")
        second = self.draft("collection", report_time="05:00")
        self.step("approver", first, "approve")
        self.step("admin", first, "apply")
        self.assertEqual(self.step("approver", second, "approve", 409)["error"]["code"], "revision_conflict")
        third = self.draft("collection", report_time="05:00")
        self.config.write_bytes(self.config.read_bytes() + b"# external edit\n")
        self.assertEqual(self.step("approver", third, "approve", 409)["error"]["code"], "source_changed")
        fourth = self.draft("collection", report_time="06:00")
        self.step("approver", fourth, "approve")
        validator = self.repo / DR.VALIDATOR_REL
        original = validator.read_bytes()
        try:
            validator.write_bytes(original + b"\n# validator edit after approval\n")
            self.assertEqual(self.step("admin", fourth, "apply", 409)["error"]["code"], "source_changed")
        finally:
            validator.write_bytes(original)
        self.assertEqual(self.get()["data"]["document"]["report_time"], "04:00")

    def test_invalid_engine_group_recipient_and_reference(self):
        cases = [
            ("collection", {"nodes": [node("x1", "mongodb")]}),
            ("collection", {"nodes": NODES, "schema_groups": [group("bad", ["pg1", "pg2"], mode="standalone")]}),
            ("collection", {"nodes": NODES, "schema_groups": [group("bad", ["pg1"], replication="logical")]}),
            ("collection", {"nodes": NODES, "schema_groups": [group("bad", ["my1"])]}),
            ("collection", {"nodes": [node("v1", "valkey")], "schema_groups": [group("bad", ["v1"], "valkey", "standalone")]}),
            ("recipients", {"recipient_groups": [recipients(["node:missing"])]}),
            ("recipients", {"recipient_groups": [recipients([], topic_arn=TOPIC + ".fifo")]}),
            ("recipients", {"recipient_groups": [recipients([], emails=["not-an-email"])]}),
        ]
        for kind, fields in cases:
            with self.subTest(kind=kind, fields=list(fields)):
                self.assertEqual(self.error(kind, 400, **fields)["code"], "validation_failed")
        self.save("collection", nodes=NODES)
        self.save("recipients", recipient_groups=[recipients(["node:pg1"])])
        error = self.error("collection", 400, nodes=[node("my1")])
        self.assertEqual(error["code"], "validation_failed")
        self.assertEqual([n["id"] for n in self.get()["data"]["document"]["nodes"]], ["my1", "pg1", "pg2"])
        for kind, fields in (("collection", {"recipient_groups": []}), ("recipients", {"nodes": []}), ("everything", {})):
            with self.subTest(kind=kind):
                doc = self.change_doc("collection" if kind == "everything" else kind, **fields)
                if kind == "everything":
                    doc["payload"]["kind"] = "everything"
                self.login("editor")
                status, body, _ = self.request("POST", "/api/changes", doc)
                self.login("admin")
                self.assertEqual((status, body["error"]["code"]), (400, "invalid_daily_reporting"))

    def test_credentials_rejected_without_echo(self):
        leaked = "Pl41n-Passw0rd-Value"
        error = self.error("collection", 400, nodes=[node("my1", password=leaked)])
        self.assertEqual(error["code"], "validation_failed")
        error = self.error("collection", 400, nodes=[node("my1", options={"db_password": leaked})])
        self.assertNotIn(leaked, json.dumps(error))
        self.assertNotIn(leaked, json.dumps(self.app.store.audits()))

    def test_missing_or_corrupt_source_fails_closed(self):
        self.config.unlink()
        status, body, _ = self.request("GET", "/api/daily-reporting")
        self.assertEqual((status, body["error"]["code"]), (503, "daily_reporting_unavailable"))
        self.config.write_text("version: 1\nenabled: false\nenabled: true\n", encoding="utf-8")
        status, body, _ = self.request("GET", "/api/daily-reporting")
        self.assertEqual((status, body["error"]["code"]), (503, "daily_reporting_invalid"))
        self.config.write_text("version: 1\nenabled: false\nnodes: [{id: x}]\n", encoding="utf-8")
        status, body, _ = self.request("GET", "/api/daily-reporting")
        self.assertEqual((status, body["error"]["code"]), (503, "daily_reporting_invalid"))
        self.assertNotIn(str(self.repo), json.dumps(body, ensure_ascii=False))

    def test_rollback_draft_restores_previous_part(self):
        change = self.save("collection", collection_time="01:00")
        self.login("editor")
        status, body, _ = self.request("POST", "/api/changes/%s/rollback" % change["id"],
                                       {"reason": "restore localhost", "base_revision": self.get()["revision"]})
        self.login("admin")
        self.assertEqual(status, 200, body)
        restore = body["change"]
        self.step("approver", restore, "approve")
        self.step("admin", restore, "apply")
        self.assertEqual(self.get()["data"]["document"]["collection_time"], "03:00")


if __name__ == "__main__":
    unittest.main()
