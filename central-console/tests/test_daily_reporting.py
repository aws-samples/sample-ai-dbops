"""Console mechanics of the daily_reporting section against a temporary repository whose
ai-agent/daily/reporting_config.py is a small local fake. The real validator is exercised in
test_daily_reporting_http.py. No network, AWS, SNS or DB access.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import json
import os
import shutil
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import daily_reporting as DR  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

FAKE = '''
from .helper import ENGINES
KEYS = {"version", "enabled", "timezone", "collection_time", "report_time", "storage", "nodes", "schema_groups", "recipient_groups"}

def default_document():
    return {"version": 1, "enabled": False, "timezone": "Asia/Seoul", "collection_time": "03:00", "report_time": "04:00",
            "storage": {"bucket": "", "prefix": "", "kms_key_arn": "", "retention_days": 30},
            "nodes": [], "schema_groups": [], "recipient_groups": []}

def validate(doc):
    if not isinstance(doc, dict) or set(doc) != KEYS or doc["version"] != 1:
        raise ValueError("unknown or missing keys")
    nodes = {}
    for node in doc["nodes"]:
        if set(node) - {"id", "engine", "options"}:
            raise ValueError("unsafe node field " + ",".join(sorted(set(node) - {"id", "engine", "options"})) + " value " + json.dumps(node))
        if node["engine"] not in ENGINES:
            raise ValueError("unsupported engine " + str(node["engine"]))
        nodes[node["id"]] = node
    groups = {g["id"] for g in doc["schema_groups"]}
    for group in doc["schema_groups"]:
        if not group["node_ids"] or any(n not in nodes for n in group["node_ids"]):
            raise ValueError("schema group references unknown node")
    for rg in doc["recipient_groups"]:
        for ref in rg["target_ids"]:
            kind, _, ident = ref.partition(":")
            if (kind, ident in (nodes if kind == "node" else groups)) not in {("node", True), ("schema", True)}:
                raise ValueError("unknown target " + ref)
    if doc["enabled"] and not doc["recipient_groups"]:
        raise ValueError("enabled requires recipients")
    return json.loads(json.dumps(doc))
import json
'''
HELPER = 'ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb")\n'
BASE = {"version": 1, "enabled": False, "timezone": "Asia/Seoul", "collection_time": "03:00", "report_time": "04:00",
        "storage": {"bucket": "", "prefix": "", "kms_key_arn": "", "retention_days": 30},
        "nodes": [], "schema_groups": [], "recipient_groups": []}
USER = {"name": "admin", "role": "admin"}
LEAKED_PW_VALUE = "Sup3rSecretValue"   # fake values that validation messages must redact
LEAKED_BEARER_VALUE = "t0k3n-value"


class DailyReportingModule(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        (self.repo / "central-console/dbops_console").mkdir(parents=True)
        shutil.copy(ROOT / DR.CONSOLE_REL, self.repo / DR.CONSOLE_REL)
        self.pkg = self.repo / DR.PACKAGE_REL
        self.pkg.mkdir(parents=True)
        (self.pkg / "__init__.py").write_text('"""daily"""\n', encoding="utf-8")
        (self.pkg / "helper.py").write_text(HELPER, encoding="utf-8")
        (self.pkg / "reporting_config.py").write_text(FAKE, encoding="utf-8")
        (self.repo / "ai-agent/config").mkdir(parents=True)
        self.write(BASE, header="# daily reporting\n# keep this header\n")
        (self.repo / DR.LEGACY_REL).write_text("version: 1\nenabled: false\n", encoding="utf-8")
        self.store = Store(Path(tmp.name) / "state/console.sqlite3", self.repo)
        self.app = Service(self.repo, self.store)

    @property
    def config(self):
        return self.repo / DR.CONFIG_REL

    def write(self, doc, header=""):
        self.config.write_text(header + json.dumps(doc), encoding="utf-8")

    def code(self, call, *args):
        with self.assertRaises(ConsoleError) as ctx:
            call(*args)
        return ctx.exception.code, ctx.exception.status, ctx.exception.message

    def collection(self, **changes):
        data = DR.read(self.repo)
        doc = {k: data["document"][k] for k in DR.KINDS["collection"]}
        doc.update(changes)
        return {"kind": "collection", "source_hash": data["source_hash"], **doc}

    def test_read_contract(self):
        before_path = list(sys.path)
        body = self.app.daily_reporting(USER)
        self.assertEqual(set(body), {"revision", "data"})
        data = body["data"]
        self.assertEqual(data["document"], BASE)
        self.assertRegex(data["source_hash"], "^[0-9a-f]{64}$")
        self.assertIs(data["live_supported"], False)
        self.assertIs(data["capabilities"]["live_supported"], False)
        self.assertEqual(data["capabilities"]["default_engine"], "mysql")
        self.assertEqual(data["capabilities"]["replication"], ["none", "physical"])
        self.assertTrue(data["notes"])
        self.assertEqual(sys.path, before_path)
        self.assertNotIn("daily", sys.modules)
        self.assertEqual(self.code(self.app.daily_reporting, {"name": "x", "role": "nobody"})[1], 403)

    def test_isolated_import_ignores_unrelated_daily_module(self):
        decoy = types.ModuleType("daily")
        decoy.reporting_config = None
        sys.modules["daily"] = decoy
        self.addCleanup(sys.modules.pop, "daily", None)
        self.assertEqual(DR.read(self.repo)["document"], BASE)
        self.assertIs(sys.modules["daily"], decoy)
        bindings = DR._snapshot(self.repo)["bindings"]
        self.assertIn("ai-agent/daily/helper.py", bindings)
        self.assertIn(DR.VALIDATOR_REL, bindings)
        self.assertIn(DR.CONSOLE_REL, bindings)

    def test_missing_and_invalid_sources_fail_closed(self):
        self.config.unlink()
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_unavailable", 503))
        self.config.write_text("version: 1\nversion: 1\n", encoding="utf-8")
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_invalid", 503))
        self.config.write_text("{version: 1, when: 2026-11-12}\n", encoding="utf-8")
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_invalid", 503))
        self.write({**BASE, "enabled": True})
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_invalid", 503))
        self.write(BASE)
        (self.pkg / "reporting_config.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_validator_unavailable", 503))
        (self.pkg / "reporting_config.py").unlink()
        self.assertEqual(self.code(DR.read, self.repo)[:2], ("daily_reporting_validator_unavailable", 503))

    def test_validator_change_reloads_and_changes_hash(self):
        first = DR.current_hash(self.repo)
        (self.pkg / "helper.py").write_text('ENGINES = ("mysql",)\n', encoding="utf-8")
        self.assertNotEqual(DR.current_hash(self.repo), first)
        payload = self.collection(nodes=[{"id": "pg1", "engine": "postgresql"}])
        self.assertEqual(self.code(DR.plan, self.repo, payload)[0], "validation_failed")

    def test_payload_shape_and_stale_hash(self):
        payload = self.collection()
        self.assertEqual(self.code(DR.plan, self.repo, {**payload, "recipient_groups": []})[0], "invalid_daily_reporting")
        self.assertEqual(self.code(DR.plan, self.repo, {**payload, "kind": "all"})[0], "invalid_daily_reporting")
        missing = dict(payload); missing.pop("storage")
        self.assertEqual(self.code(DR.plan, self.repo, missing)[0], "invalid_daily_reporting")
        self.assertEqual(self.code(DR.plan, self.repo, {**payload, "source_hash": "0" * 64})[:2], ("source_changed", 409))
        self.assertEqual(self.code(DR.plan, self.repo, {"kind": "recipients", "source_hash": payload["source_hash"]})[0],
                         "invalid_daily_reporting")

    def test_section_patches_preserve_the_other_part(self):
        nodes = [{"id": "my1", "engine": "mysql"}]
        files, previous, plan = DR.plan(self.repo, self.collection(nodes=nodes))
        self.assertTrue(files[0]["after_text"].startswith("# daily reporting\n# keep this header\n"))
        self.assertEqual(previous["kind"], "collection")
        self.assertEqual(previous["nodes"], [])
        self.assertIs(plan["live_supported"], False)
        self.assertEqual(plan["source_hash"], DR.current_hash(self.repo))
        self.config.write_text(files[0]["after_text"], encoding="utf-8")
        data = DR.read(self.repo)
        groups = [{"id": "dba", "target_ids": ["node:my1"]}]
        files, previous, _ = DR.plan(self.repo, {"kind": "recipients", "source_hash": data["source_hash"], "recipient_groups": groups})
        self.assertEqual(previous, {"kind": "recipients", "recipient_groups": []})
        self.config.write_text(files[0]["after_text"], encoding="utf-8")
        document = DR.read(self.repo)["document"]
        self.assertEqual((document["nodes"], document["recipient_groups"]), (nodes, groups))
        files, _, _ = DR.plan(self.repo, self.collection(enabled=True))
        self.config.write_text(files[0]["after_text"], encoding="utf-8")
        document = DR.read(self.repo)["document"]
        self.assertEqual((document["enabled"], document["nodes"], document["recipient_groups"]), (True, nodes, groups))

    def test_merged_document_references_are_validated(self):
        self.write({**BASE, "nodes": [{"id": "my1", "engine": "mysql"}],
                    "recipient_groups": [{"id": "dba", "target_ids": ["node:my1"]}]})
        code, status, message = self.code(DR.plan, self.repo, self.collection(nodes=[]))
        self.assertEqual((code, status), ("validation_failed", 400))
        self.assertIn("unknown target", message)

    def test_validation_message_redacts_unsafe_values(self):
        payload = self.collection(nodes=[{"id": "my1", "engine": "mysql", "password": LEAKED_PW_VALUE}])
        code, _, message = self.code(DR.plan, self.repo, payload)
        self.assertEqual(code, "validation_failed")
        self.assertNotIn(LEAKED_PW_VALUE, message)
        payload = self.collection(nodes=[{"id": "my1", "engine": "mysql", "options": {"x": "opt-secret-1"}, "token": LEAKED_BEARER_VALUE}])
        message = self.code(DR.plan, self.repo, payload)[2]
        self.assertNotIn(LEAKED_BEARER_VALUE, message)
        self.assertNotIn("opt-secret-1", message)

    def test_all_runtime_files_and_legacy_config_are_bound(self):
        bindings = DR._snapshot(self.repo)["bindings"]
        self.assertIsNone(bindings["ai-agent/daily/reporting_service.py"])
        (self.repo / DR.LEGACY_REL).unlink()
        bindings = DR._snapshot(self.repo)["bindings"]
        self.assertIsNone(bindings[DR.LEGACY_REL])
        first = DR.current_hash(self.repo)
        (self.pkg / "queries").mkdir()
        (self.pkg / "queries/mysql.sql").write_text("SELECT 1;\n", encoding="utf-8")
        second = DR.current_hash(self.repo)
        (self.pkg / "reporting_service.py").write_text("X = 1\n", encoding="utf-8")
        third = DR.current_hash(self.repo)
        (self.repo / DR.LEGACY_REL).write_text("version: 1\nenabled: false\n", encoding="utf-8")
        self.assertEqual(len({first, second, third, DR.current_hash(self.repo)}), 4)

    def test_enabling_requires_legacy_runner_disabled(self):
        self.write({**BASE, "nodes": [{"id": "my1", "engine": "mysql"}],
                    "recipient_groups": [{"id": "dba", "target_ids": ["node:my1"]}]})
        legacy = self.repo / DR.LEGACY_REL
        legacy.unlink()
        self.assertEqual(self.code(DR.plan, self.repo, self.collection(enabled=True))[:2], ("legacy_daily_enabled", 409))
        self.assertTrue(DR.plan(self.repo, self.collection(collection_time="02:00"))[0])
        for text in ("version: 1\nenabled: true\n", "version: 1\n", "enabled: [\n"):
            legacy.write_text(text, encoding="utf-8")
            self.assertEqual(self.code(DR.plan, self.repo, self.collection(enabled=True))[:2], ("legacy_daily_enabled", 409))
        legacy.write_text("version: 1\nenabled: false\n", encoding="utf-8")
        self.assertTrue(DR.plan(self.repo, self.collection(enabled=True))[0])

    def test_stale_aliases_are_released(self):
        DR.read(self.repo)
        (self.pkg / "helper.py").write_text(HELPER + "# edit\n", encoding="utf-8")
        DR.read(self.repo)
        (self.pkg / "helper.py").write_text(HELPER + "# edit 2\n", encoding="utf-8")
        DR.read(self.repo)
        roots = {n.split(".")[0] for n in sys.modules if n.startswith(DR.ALIAS_PREFIX)}
        self.assertIn(DR._LOADED[str(self.repo.resolve())], roots)
        self.assertLessEqual(len(roots), 1 + sum(1 for k in DR._LOADED if k != str(self.repo.resolve())))

    def test_unchanged_payload_is_no_change(self):
        doc = {"section": "daily_reporting", "base_revision": 0, "reason": "no-op test", "payload": self.collection()}
        self.assertEqual(self.code(self.app.draft, USER, doc)[0], "no_change")


if __name__ == "__main__":
    unittest.main()
