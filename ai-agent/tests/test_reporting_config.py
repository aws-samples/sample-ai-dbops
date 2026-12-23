"""Pure validation of daily-reporting.yaml. No network, no AWS, no database."""
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
from daily import reporting_config as rc  # noqa: E402

# 테스트 픽스처: 오류 메시지에 되울리면 안 되는 가짜 값
LEAK_VALUE = "Hunter2Secret!"
SPACED_REF_WITH_LEAK = "pass word with spaces Hunter2Secret!"
EMPTY = ""

KMS = "arn:aws:kms:ap-northeast-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777"
TOPIC = "arn:aws:sns:ap-northeast-2:123456789012:dbops-daily-dba"


def node(node_id, **overrides):
    base = {"id": node_id, "name": f"Node {node_id}", "engine": "mysql", "region": "ap-northeast-2",
            "endpoint": {"host": f"{node_id}.db.internal", "port": 3306}, "secret_id": f"dbops/{node_id}",
            "database": "appdb", "options": {}, "parameters_enabled": True, "accessible": True,
            "unavailable_reason": "", "deployment": "self_managed"}
    base.update(overrides)
    return base


def full_document():
    doc = rc.default_document()
    doc.update(enabled=True, storage={"bucket": "dbops-daily-bkt", "prefix": "daily-reporting",
                                      "kms_key_arn": KMS, "retention_days": 30})
    doc["nodes"] = [node("my-a", deployment="aurora"), node("my-b", deployment="aurora")]
    doc["schema_groups"] = [{"id": "app", "name": "App", "engine": "mysql", "database": "appdb",
                             "node_ids": ["my-a", "my-b"], "enabled": True, "mode": "primary_only",
                             "replication": "physical"}]
    doc["recipient_groups"] = [{"id": "dba", "name": "DBA 팀", "enabled": True, "topic_arn": TOPIC,
                                "emails": ["dba1@example.com", "dba2@example.com"],
                                "target_ids": ["node:my-a", "node:my-b", "schema:app"]}]
    return doc


class ConfigTests(unittest.TestCase):
    def rejects(self, doc, fragment=None, forbidden=None):
        with self.assertRaises(ValueError) as ctx:
            rc.validate(doc)
        if fragment:
            self.assertIn(fragment, str(ctx.exception))
        if forbidden:
            self.assertNotIn(forbidden, str(ctx.exception))
        return str(ctx.exception)

    def test_default_document_is_disabled_and_valid_and_matches_shipped_file(self):
        doc = rc.default_document()
        self.assertFalse(doc["enabled"])
        self.assertEqual(rc.validate(doc), doc)
        self.assertEqual(rc.load(AGENT / "config"), doc)

    def test_validate_is_idempotent_and_json_compatible(self):
        first = rc.validate(full_document())
        self.assertEqual(rc.validate(first), first)
        self.assertEqual(json.loads(json.dumps(first)), first)

    def test_loads_by_file_path_without_daily_package(self):
        spec = importlib.util.spec_from_file_location("isolated_reporting_config", AGENT / "daily" / "reporting_config.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.validate(full_document()), rc.validate(full_document()))
        source = (AGENT / "daily" / "reporting_config.py").read_text(encoding="utf-8")
        self.assertNotIn("from .", source)
        self.assertNotIn("import daily", source)

    def test_partial_disabled_setup_without_recipients(self):
        doc = full_document()
        doc.update(enabled=False, recipient_groups=[], storage=rc.default_document()["storage"])
        self.assertEqual(rc.validate(doc)["recipient_groups"], [])

    def test_enabled_readiness(self):
        doc = full_document(); doc["storage"]["kms_key_arn"] = ""
        self.rejects(doc, "storage.kms_key_arn")
        doc = full_document(); doc["recipient_groups"] = []
        self.rejects(doc, "enabled recipient group")
        doc = full_document(); doc["recipient_groups"][0]["target_ids"] = ["node:my-a"]
        self.rejects(doc, "targets without an enabled recipient group")
        doc = full_document(); doc["nodes"][0]["parameters_enabled"] = False; doc["nodes"][1]["parameters_enabled"] = False
        doc["schema_groups"][0]["enabled"] = False; doc["recipient_groups"] = []
        self.rejects(doc, "at least one node")

    def test_unknown_and_credential_fields_are_rejected_without_echo(self):
        doc = full_document(); doc["nodes"][0]["password"] = LEAK_VALUE
        self.rejects(doc, "credential-like", forbidden="Hunter2Secret!")
        doc = full_document(); doc["nodes"][0]["Hunter2Secret!"] = 1
        self.rejects(doc, "credential-like", forbidden="Hunter2Secret!")
        doc = full_document(); doc["nodes"][0]["XyzzyRawKey"] = 1
        self.rejects(doc, "unknown field", forbidden="XyzzyRawKey")
        doc = full_document(); doc["surprise"] = True
        self.rejects(doc, "unknown field")
        doc = full_document(); doc["nodes"][0]["options"] = {"db_password": LEAK_VALUE}
        self.rejects(doc, "credential-like", forbidden="Hunter2Secret!")
        doc = full_document(); doc["nodes"][0]["secret_id"] = SPACED_REF_WITH_LEAK
        self.rejects(doc, "secret_id", forbidden="Hunter2Secret!")
        doc = full_document(); doc["recipient_groups"][0]["subscriptions"] = []
        self.rejects(doc, "unknown field")

    def test_version_and_malformed_lists_raise_value_error(self):
        doc = full_document(); doc["version"] = True
        self.rejects(doc, "version")
        doc = full_document(); doc["schema_groups"][0]["node_ids"] = [["my-a"]]
        self.rejects(doc, "node_ids")
        doc = full_document(); doc["recipient_groups"][0]["target_ids"] = [{"x": 1}]
        self.rejects(doc, "target_ids")
        doc = full_document(); doc["recipient_groups"][0]["emails"] = [["a@example.com"]]
        self.rejects(doc, "emails")
        self.rejects(None, "empty")
        self.rejects([], "mapping")

    def test_times(self):
        doc = full_document(); doc["report_time"] = "03:00"
        self.rejects(doc, "report_time must be later")
        doc = full_document(); doc["collection_time"] = "3:00"
        self.rejects(doc, "collection_time")
        doc = full_document(); doc["timezone"] = "Mars/Base"
        self.rejects(doc, "timezone")

    def test_inaccessible_standby_without_endpoint_or_secret(self):
        doc = full_document()
        doc["nodes"].append(node("sql-standby", engine="sqlserver", deployment="rds_sqlserver", accessible=False,
                                 unavailable_reason="RDS Multi-AZ standby is not reachable", secret_id=EMPTY,
                                 endpoint={"host": "", "port": None}, parameters_enabled=False))
        out = rc.validate(doc)
        standby = out["nodes"][-1]
        self.assertEqual(standby["unavailable_reason"], "RDS Multi-AZ standby is not reachable")
        self.assertEqual(standby["endpoint"], {"host": "", "port": None})
        self.assertEqual(rc.validate(out), out)
        doc["nodes"][-1]["unavailable_reason"] = ""
        self.rejects(doc, "unavailable_reason is required")
        doc = full_document(); doc["nodes"][0]["unavailable_reason"] = "x"
        self.rejects(doc, "must be empty")
        doc = full_document(); doc["nodes"][0]["endpoint"] = {"host": "", "port": 3306}
        self.rejects(doc, "endpoint.host is required")
        doc = full_document(); doc["nodes"][0]["secret_id"] = EMPTY
        self.rejects(doc, "secret_id is required")

    def test_sql_database_required_and_options(self):
        doc = full_document(); doc["nodes"][0]["database"] = ""
        self.rejects(doc, "database")
        doc = full_document(); doc["nodes"][0]["options"] = {"databases": ["appdb", "otherdb"]}
        self.rejects(doc, "exactly [database]")
        doc = full_document(); doc["nodes"][0]["options"] = {"databases": ["appdb"], "tls_required": True}
        self.assertEqual(rc.validate(doc)["nodes"][0]["options"]["databases"], ["appdb"])
        doc = full_document(); doc["nodes"][0]["options"] = {"capture_scopes": "all"}
        self.rejects(doc, "unsupported option")
        doc = full_document(); doc["nodes"][0]["options"] = {"max_bytes": rc.MAX_SNAPSHOT_BYTES + 1}
        self.rejects(doc, "max_bytes")
        doc = full_document(); doc["nodes"][0]["options"] = {"tls_required": "yes"}
        self.rejects(doc, "tls_required")
        doc = full_document(); doc["nodes"][0]["options"] = {"odbc_driver": "x"}
        self.rejects(doc, "does not apply")
        pg = node("pg-a", engine="postgresql", options={"parameters_database": "postgres"})
        doc = full_document(); doc["nodes"].append(pg); doc["recipient_groups"][0]["target_ids"].append("node:pg-a")
        self.rejects(doc, "parameters_database")

    def test_option_spec_mirrors_collectors_and_snapshot_limit(self):
        from daily import collectors, runtime
        self.assertEqual(rc.MAX_SNAPSHOT_BYTES, runtime.MAX_SNAPSHOT_BYTES)
        self.assertLessEqual(set(rc.OPTION_SPEC) - {"timeout_seconds"}, set(collectors._OPTION_SPEC))
        for internal in ("capture_scopes", "applied_parameters_only"):
            self.assertNotIn(internal, rc.OPTION_SPEC)

    def test_unsupported_capabilities_block(self):
        doc = full_document(); doc["nodes"].append(node("ddb", engine="dynamodb", secret_id=EMPTY, database="",
                                                         endpoint={"host": "", "port": None}))
        self.rejects(doc, "parameter collection is unsupported")
        doc["nodes"][-1]["parameters_enabled"] = False
        rc.validate(doc)
        doc = full_document(); doc["nodes"].append(node("vk", engine="valkey", secret_id=EMPTY, database="",
                                                         options={"valkey_source": "elasticache"}))
        self.rejects(doc, "parameter collection is unsupported")
        doc = full_document(); doc["nodes"].append(node("vk", engine="valkey", database="", parameters_enabled=False))
        doc["schema_groups"].append({"id": "vk", "name": "VK", "engine": "valkey", "database": "0",
                                     "node_ids": ["vk"], "mode": "standalone", "replication": "none"})
        self.rejects(doc, "unsupported for engine valkey")
        self.assertNotIn("dynamodb", rc.capabilities()["parameter_engines"])
        self.assertFalse(rc.capabilities()["live_supported"])

    def test_schema_group_rules(self):
        doc = full_document(); doc["schema_groups"][0]["replication"] = "logical"
        self.rejects(doc, "logical replication")
        doc = full_document(); doc["schema_groups"][0].update(mode="standalone", replication="none")
        self.rejects(doc, "exactly one node")
        doc = full_document(); doc["schema_groups"][0].update(mode="standalone", replication="none", node_ids=["my-a"])
        self.assertEqual(rc.validate(doc)["schema_groups"][0]["replication"], "none")
        doc = full_document(); doc["schema_groups"][0].update(mode="standalone", replication="physical", node_ids=["my-a"])
        self.rejects(doc, "replication must be 'none'")
        doc = full_document(); doc["nodes"][1]["database"] = "other"
        self.rejects(doc, "database must equal")
        doc = full_document(); doc["nodes"][1]["options"] = {"include_routine_source": False}
        self.rejects(doc, "identical schema options")
        doc = full_document(); doc["schema_groups"].append(dict(doc["schema_groups"][0], id="app2", name="App2"))
        doc["recipient_groups"][0]["target_ids"].append("schema:app2")
        self.rejects(doc, "already belongs")
        doc = full_document(); doc["nodes"][1]["engine"] = "postgresql"
        self.rejects(doc, "engine does not match")
        ora = [node(f"ora-{x}", engine="oracle", database="ORCL", options={"service_name": "ORCL"}) for x in "ab"]
        doc = full_document(); doc["nodes"] += ora
        doc["schema_groups"].append({"id": "ora", "name": "Oracle", "engine": "oracle", "database": "ORCL",
                                     "node_ids": ["ora-a", "ora-b"], "mode": "primary_only", "replication": "physical"})
        doc["recipient_groups"][0]["target_ids"] += ["node:ora-a", "node:ora-b", "schema:ora"]
        self.rejects(doc, "options.schemas")
        for item in ora:
            item["options"]["schemas"] = ["APP"]
        self.assertEqual(rc.validate(doc)["nodes"][-1]["database"], "ORCL")
        doc = full_document(); doc["schema_groups"][0]["node_ids"] = ["my-a", "missing"]
        self.rejects(doc, "unknown node")

    def test_recipient_rules(self):
        doc = full_document(); doc["recipient_groups"][0]["topic_arn"] = TOPIC + ".fifo"
        self.rejects(doc, "standard SNS")
        doc = full_document(); doc["recipient_groups"][0]["topic_arn"] = TOPIC + "_fifo"
        rc.validate(doc)
        doc = full_document()
        doc["recipient_groups"].append(dict(doc["recipient_groups"][0], id="ops", name="Ops", emails=["o@example.com"]))
        self.rejects(doc, "cannot share")
        doc = full_document(); doc["recipient_groups"][0]["emails"].append("DBA1@example.com")
        self.rejects(doc, "duplicates")
        doc = full_document(); doc["recipient_groups"][0]["emails"] = ["not-an-email"]
        self.rejects(doc, "emails[0]", forbidden="not-an-email")
        doc = full_document(); doc["recipient_groups"][0]["target_ids"].append("node:ghost")
        self.rejects(doc, "unknown node")
        doc = full_document(); doc["schema_groups"][0]["enabled"] = False
        self.rejects(doc, "disabled")
        doc = full_document(); doc["recipient_groups"][0]["emails"] = []
        self.rejects(doc, "at least one address")
        doc = full_document(); doc["recipient_groups"][0]["target_ids"] = []
        self.rejects(doc, "no implicit broadcast")

    def test_yaml_duplicate_keys_and_size(self):
        with self.assertRaises(ValueError):
            rc.parse_yaml("version: 1\nenabled: false\nenabled: true\n")
        with self.assertRaises(ValueError):
            rc.parse_yaml("a: '" + "x" * (rc.MAX_FILE_BYTES + 1) + "'\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / rc.CONFIG_FILENAME
            path.write_text("version: 1\nenabled: [unclosed\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                rc.load(tmp)
            with self.assertRaises(ValueError):
                rc.load(Path(tmp) / "missing.yaml")


if __name__ == "__main__":
    unittest.main()
