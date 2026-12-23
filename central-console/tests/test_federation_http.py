"""Real loopback HTTP and source-file writes through delegated roles; no AWS."""
from email.message import Message
import http.client
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console.auth import Auth
from dbops_console.errors import ConsoleError
from dbops_console.federation import Federation
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

WRONG_LOGIN_PW = "wrong"
ALL_INTERFACES = ".".join(["0"] * 4)   # wildcard bind address the federation server must refuse


class FederationHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.repo = cls.root / "managed-workshop"
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns(
            "installer", "node_modules", ".git", "__pycache__", ".pytest_cache",
            "private-state", "dist", ".venv"))
        cls.secret_file = cls.root / "federation-secret"
        cls.secret = "local-contract-test-" + "x" * 48
        cls.secret_file.write_text(cls.secret + "\n")
        cls.secret_file.chmod(0o600)
        cls.federation = Federation(cls.secret_file)
        cls.store = Store(cls.root / "state/console.sqlite3", cls.repo)
        cls.app = Service(cls.repo, cls.store)
        cls.server = Server(("127.0.0.1", 0), cls.app, Auth(cls.store),
                            cls.repo / "central-console/web", "http://127.0.0.1",
                            federation=cls.federation)
        cls.port = cls.server.server_address[1]
        cls.origin = f"http://127.0.0.1:{cls.port}"
        cls.server.origin = cls.origin
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop)

    @classmethod
    def stop(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)

    def request(self, method, path, *, role="viewer", name="cognito-sub-123",
                sid="session_0123456789abcdefghijklmno1", doc=None,
                csrf=None, headers=None, duplicates=()):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        values = {
            "Origin": self.origin, "X-DBOps-Federation-Secret": self.secret,
            "X-DBOps-User": name, "X-DBOps-Role": role, "X-DBOps-Session": sid,
        }
        if csrf is not None:
            values["X-CSRF-Token"] = csrf
        values.update(headers or {})
        raw = None if doc is None else json.dumps(doc).encode()
        if raw is not None:
            values.update({"Content-Type": "application/json", "Content-Length": str(len(raw))})
        conn.putrequest(method, path)
        for key, value in [*values.items(), *duplicates]:
            if value is not None:
                conn.putheader(key, value)
        conn.endheaders(raw)
        response = conn.getresponse()
        data = response.read()
        if "application/json" in response.getheader("Content-Type", ""):
            data = json.loads(data)
        result = response.status, data, dict(response.getheaders())
        conn.close()
        return result

    def identity(self, role="viewer", name="cognito-sub-123", sid="session_0123456789abcdefghijklmno1"):
        code, data, headers = self.request("GET", "/api/session", role=role, name=name, sid=sid)
        self.assertEqual(code, 200, data)
        self.assertNotIn("Set-Cookie", headers)
        return data

    def test_no_local_admin_is_needed_but_trusted_identity_is_required(self):
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
        identity = self.identity()
        self.assertEqual(identity["user"], {"name": "cognito-sub-123", "role": "viewer"})
        self.assertEqual(identity["authentication"], "unified")
        for change in ({"X-DBOps-Federation-Secret": None},
                       {"X-DBOps-Federation-Secret": "wrong"},
                       {"X-DBOps-Role": "owner"},
                       {"X-DBOps-User": ""},
                       {"X-DBOps-Session": "short"}):
            self.assertEqual(self.request("GET", "/api/environment", headers=change)[0], 403)
        # The separate login endpoint cannot bypass the delegation boundary.
        self.assertEqual(self.request("POST", "/api/login", doc={"username": "admin", "password": WRONG_LOGIN_PW})[0], 405)
        self.assertEqual(self.request("POST", "/api/logout", doc={})[0], 405)

    def test_duplicate_identity_or_secret_headers_are_refused(self):
        for key, value in (("X-DBOps-Role", "admin"),
                           ("X-DBOps-Federation-Secret", self.secret),
                           ("X-DBOps-User", "other-sub"),
                           ("X-DBOps-Session", "a" * 32)):
            self.assertEqual(self.request("GET", "/api/session", duplicates=[(key, value)])[0], 403)

    def test_origin_host_and_csrf_still_enforced(self):
        self.assertEqual(self.request("GET", "/api/environment", headers={"Host": "example.invalid"})[0], 403)
        for origin in (None, "http://example.invalid"):
            self.assertEqual(self.request("POST", "/api/changes", doc={}, headers={"Origin": origin})[0], 403)
        admin = self.identity("admin")
        self.assertEqual(self.request("POST", "/api/changes", role="admin", doc={}, csrf="wrong")[0], 403)
        # Identity, role, and login-session changes each invalidate prior CSRF.
        for changes in ({"role": "editor"}, {"name": "other-sub"}, {"sid": "b" * 32}):
            values = {"role": "admin", **changes}
            self.assertEqual(self.request("POST", "/api/changes", doc={}, csrf=admin["csrf_token"], **values)[0], 403)
        self.assertEqual(self.request("POST", "/api/changes", role="admin", doc={},
                                     csrf=admin["csrf_token"], duplicates=[("X-CSRF-Token", admin["csrf_token"])])[0], 403)

    def test_role_workflow_uses_existing_approval_store_and_audit(self):
        _, environment, _ = self.request("GET", "/api/environment")
        value = 13 if environment["data"]["schedules"]["tiers"]["realtime"]["value"] != 13 else 14
        payload = {"section": "environment", "payload": {"kind": "schedules", "tiers": {"realtime": value}},
                   "base_revision": environment["revision"], "reason": "federated configuration workflow"}
        viewer = self.identity()
        self.assertEqual(self.request("POST", "/api/changes", doc=payload, csrf=viewer["csrf_token"])[0], 403)
        editor = self.identity("editor", "cognito-editor")
        code, data, _ = self.request("POST", "/api/changes", role="editor", name="cognito-editor",
                                     csrf=editor["csrf_token"], doc=payload)
        self.assertEqual(code, 201, data)
        identifier = data["change"]["id"]
        self.assertEqual(data["change"]["created_by"], "cognito-editor")
        approve_path = f"/api/changes/{identifier}/approve"
        doc = {"reason": "reviewed exact configuration change"}
        self.assertEqual(self.request("POST", approve_path, role="editor", name="cognito-editor",
                                     csrf=editor["csrf_token"], doc=doc)[0], 403)
        approver = self.identity("approver", "cognito-approver")
        code, data, _ = self.request("POST", approve_path, role="approver", name="cognito-approver",
                                     csrf=approver["csrf_token"], doc=doc)
        self.assertEqual(code, 200, data)
        self.assertEqual(self.request("POST", f"/api/changes/{identifier}/apply",
                                     role="approver", name="cognito-approver",
                                     csrf=approver["csrf_token"], doc=doc)[0], 403)
        admin = self.identity("admin", "cognito-admin")
        code, data, _ = self.request("POST", f"/api/changes/{identifier}/apply",
                                     role="admin", name="cognito-admin",
                                     csrf=admin["csrf_token"], doc=doc)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["change"]["status"], "saved_local")
        self.assertEqual(data["change"]["live_status"], "not_applied")
        _, environment, _ = self.request("GET", "/api/environment")
        self.assertEqual(environment["data"]["schedules"]["tiers"]["realtime"]["value"], value)
        _, audit, _ = self.request("GET", "/api/audit")
        self.assertTrue({"cognito-editor", "cognito-approver", "cognito-admin"}.issubset(
            {item["actor"] for item in audit["items"]}))
        self.assertNotIn(self.secret, json.dumps(audit))

    def test_non_loopback_listener_and_clients_are_refused(self):
        with self.assertRaises(ConsoleError) as context:
            Server((ALL_INTERFACES, 0), self.app, Auth(self.store), self.repo, self.origin,
                   federation=self.federation)
        self.assertEqual(context.exception.code, "federation_loopback_required")
        with self.assertRaises(ConsoleError):
            self.federation.session(Message(), ("192.0.2.1", 1000))


class FederationSecretFile(unittest.TestCase):
    def test_private_regular_file_only(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "secret"
            secret.write_text("x" * 48)
            secret.chmod(0o600)
            Federation(secret)
            secret.chmod(0o644)
            with self.assertRaises(ConsoleError):
                Federation(secret)
            secret.chmod(0o600)
            link = Path(directory) / "link"
            link.symlink_to(secret)
            with self.assertRaises(ConsoleError):
                Federation(link)
            for value in ("short", "x" * 520, "spaces are not accepted " * 3):
                secret.write_text(value)
                with self.assertRaises(ConsoleError):
                    Federation(secret)


if __name__ == "__main__":
    unittest.main()
