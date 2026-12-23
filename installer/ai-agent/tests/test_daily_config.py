"""Configuration must fail closed: no implicit target, local time, bucket, CMK or topic."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily.config import ConfigError, load, summary, validate

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
DB1_SM_ARN = "arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:dbops/db-1"  # Secrets Manager ARN 참조(자격증명 아님)
SERVER = {"server_id": "123456789012/ap-northeast-2/db-1", "db_identifier": "db-1", "engine": "mysql",
          "enabled": True, "timezone": "Asia/Seoul", "run_at": "02:30", "region": "ap-northeast-2",
          "secret_id": DB1_SM_ARN}
STORAGE = {"bucket": "ai-dbops-daily", "prefix": "daily-snapshots",
           "kms_key_arn": "arn:aws:kms:ap-northeast-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777"}
TOPIC = {"topic_arn": "arn:aws:sns:ap-northeast-2:123456789012:ai-dbops-reports"}


def document(**overrides):
    base = {"version": 1, "enabled": True, "storage": dict(STORAGE), "notifications": dict(TOPIC),
            "servers": [dict(SERVER)]}
    base.update(overrides)
    return base


class ShippedDefaultTests(unittest.TestCase):
    def test_committed_file_validates_and_is_off(self):
        cfg = load(CONFIG_DIR)
        self.assertFalse(cfg["enabled"])
        report = summary(cfg)
        self.assertEqual(report["targets"], 0)
        for key in ("valid", "enabled", "targets", "run_at", "timezone", "servers",
                    "snapshot_bucket", "snapshot_prefix", "snapshot_kms_key_arn", "report_topic_arn"):
            self.assertIn(key, report)
        self.assertIsNone(report["run_at"])
        self.assertIsNone(report["snapshot_bucket"])

    def test_missing_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load(tmp)


class ValidationTests(unittest.TestCase):
    def test_minimal_valid_document(self):
        cfg = validate(document())
        self.assertEqual(cfg["poll_seconds"], 30)
        self.assertEqual(cfg["storage"]["retention_days"], 30)
        self.assertEqual(cfg["servers"][0]["retention_days"], 30)
        self.assertEqual(cfg["servers"][0]["timeout_seconds"], 60)
        self.assertEqual(summary(cfg)["run_at"], "02:30")
        self.assertEqual(summary(cfg)["snapshot_prefix"], "daily-snapshots")

    def test_run_at_and_timezone_are_required(self):
        for field in ("run_at", "timezone", "enabled", "engine", "region"):
            server = dict(SERVER)
            server.pop(field)
            with self.assertRaises(ConfigError):
                validate(document(servers=[server]))

    def test_rejects_unknown_fields_and_bad_values(self):
        cases = [
            document(servers=[dict(SERVER, grade="gold")]),
            document(servers=[dict(SERVER, timezone="KST")]),
            document(servers=[dict(SERVER, run_at="2:30")]),
            document(servers=[dict(SERVER, run_at="24:00")]),
            document(servers=[dict(SERVER, engine="mariadb")]),
            document(servers=[dict(SERVER, timeout_seconds=0)]),
            document(servers=[dict(SERVER, timeout_seconds=601)]),
            document(servers=[dict(SERVER, retention_days=0)]),
            document(servers=[dict(SERVER, enabled="true")]),
            document(version=2),
            document(poll_seconds=120),
            document(poll_seconds=1),
            document(notify_retry_seconds=10),
            document(storage=dict(STORAGE, retention_days=0)),
            document(storage=dict(STORAGE, max_deletes_per_run=5000)),
            document(storage=dict(STORAGE, kms_key_arn="1111aaaa-2222")),
            document(storage=dict(STORAGE, bucket="Not_A_Bucket")),
            document(notifications={"topic_arn": "arn:aws:sqs:ap-northeast-2:123456789012:q"}),
            document(redaction={"sensitive_name_patterns": ["(unclosed"]}),
            document(redaction={"max_value_chars": 1}),
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ConfigError):
                    validate(case)

    def test_storage_and_topic_required_once_servers_exist(self):
        with self.assertRaises(ConfigError):
            validate(document(enabled=False, storage={}, notifications={}))
        off = validate({"version": 1, "enabled": False, "servers": []})
        self.assertIsNone(off["storage"]["bucket"])
        self.assertIsNone(off["notifications"]["topic_arn"])

    def test_enabled_requires_an_enabled_server(self):
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER, enabled=False)]))
        cfg = validate(document(enabled=False, servers=[dict(SERVER, enabled=False)]))
        self.assertEqual(summary(cfg)["targets"], 0)

    def test_duplicate_server_id_rejected(self):
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER), dict(SERVER)]))

    def test_secret_required_except_dynamodb(self):
        server = dict(SERVER)
        server.pop("secret_id")
        with self.assertRaises(ConfigError):
            validate(document(servers=[server]))
        cfg = validate(document(servers=[dict(server, engine="dynamodb")]))
        self.assertIsNone(cfg["servers"][0]["secret_id"])

    def test_options_are_opaque_but_bounded(self):
        cfg = validate(document(servers=[dict(SERVER, options={"include_views": True, "schemas": ["app"]})]))
        self.assertEqual(cfg["servers"][0]["options"]["schemas"], ["app"])
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER, options={"bad key": 1})]))
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER, options={"blob": "x" * 9000})]))

    def test_endpoint_shape(self):
        cfg = validate(document(servers=[dict(SERVER, endpoint={"host": "db", "port": 3306})]))
        self.assertEqual(cfg["servers"][0]["endpoint"], {"host": "db", "port": 3306})
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER, endpoint={"host": "db"})]))
        with self.assertRaises(ConfigError):
            validate(document(servers=[dict(SERVER, endpoint={"host": "db", "port": 70000})]))

    def test_different_run_at_yields_null_top_level_summary(self):
        second = dict(SERVER, server_id="123456789012/ap-northeast-2/db-2", db_identifier="db-2",
                      run_at="03:00", timezone="UTC")
        report = summary(validate(document(servers=[dict(SERVER), second])))
        self.assertEqual(report["targets"], 2)
        self.assertIsNone(report["run_at"])
        self.assertIsNone(report["timezone"])


if __name__ == "__main__":
    unittest.main()
