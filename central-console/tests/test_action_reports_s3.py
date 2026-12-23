"""S3 reader of action reports and the diagnosis local-port key. No AWS/DB; fake clients only."""
from pathlib import Path
import io, json, sys, unittest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dbops_console.action_reports import ActionReports, SCHEMA
from dbops_console.errors import ConsoleError
FAKE_REPORT_PW = "x"
from dbops_console.diagnosis import DiagnosisConfig, ConfigError


class FakeS3:
    def __init__(self, objects):
        self.objects, self.calls = objects, []

    def list_objects_v2(self, **kwargs):
        self.calls.append(("list", kwargs))
        return {"Contents": [{"Key": k} for k in self.objects if k.startswith(kwargs["Prefix"])], "IsTruncated": False}

    def get_object(self, Bucket, Key):
        self.calls.append(("get", Key))
        if Key not in self.objects:
            error = Exception("missing")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return {"Body": io.BytesIO(self.objects[Key])}


def report(identifier, **fields):
    return json.dumps({"schema": SCHEMA, "report_id": identifier, "engine": "mysql", "status": "executed",
                       "complete": True, "opened_at": "2026-12-01T00:00:00Z", **fields}).encode()


class S3ReaderTests(unittest.TestCase):
    A, B = "a" * 32, "b" * 32

    def reader(self, objects):
        return ActionReports(s3_uri="s3://bkt/action-reports/", s3_client=FakeS3(objects))

    def test_lists_and_reads_valid_reports_only(self):
        objects = {f"action-reports/{self.A}.json": report(self.A),
                   f"action-reports/{self.B}.json": b"not json",
                   "action-reports/readme.txt": b"x"}
        reader = self.reader(objects)
        listing = reader.list()
        self.assertEqual([i["report_id"] for i in listing["items"]], [self.A])
        self.assertEqual(listing["unreadable"], 1)
        self.assertEqual(listing["source"]["source"], "s3_action_reports")
        self.assertEqual(reader.read(self.A)["report"]["report_id"], self.A)

    def test_report_id_mismatch_and_missing(self):
        reader = self.reader({f"action-reports/{self.A}.json": report(self.B)})
        with self.assertRaises(ConsoleError) as c:
            reader.read(self.A)
        self.assertEqual(c.exception.status, 503)
        with self.assertRaises(ConsoleError) as c:
            reader.read(self.B)
        self.assertEqual(c.exception.status, 404)

    def test_secrets_are_redacted(self):
        reader = self.reader({f"action-reports/{self.A}.json": report(self.A, password=FAKE_REPORT_PW, note="token=abc")})
        doc = reader.read(self.A)["report"]
        self.assertEqual(doc["password"], "<redacted>")
        self.assertIn("<redacted>", doc["note"])

    def test_bad_uri_is_never_read_and_says_so(self):
        reader = ActionReports(s3_uri="http://x/y/")
        self.assertEqual(reader.status()["state"], "invalid")
        with self.assertRaises(ConsoleError):
            reader.list()

    def test_default_is_unchanged(self):
        self.assertEqual(ActionReports().status()["state"], "not_connected")
        self.assertEqual(ActionReports().status()["source"], "local_action_reports")

    def test_list_failure_is_503_not_empty(self):
        class Broken:
            def list_objects_v2(self, **_):
                raise RuntimeError("denied")
        with self.assertRaises(ConsoleError) as c:
            ActionReports(s3_uri="s3://bkt/p/", s3_client=Broken()).list()
        self.assertEqual(c.exception.status, 503)


def eks(**extra):
    return {"schema_version": 1, "account_id": "123456789012", "region": "ap-northeast-2", "model_id": "m",
            "metrics_backend": "eks", "prometheus_namespace": "db-monitoring", "targets": [
                {"id": "t1", "engine": "mysql", "labels": {"db_instance": "db1"}}],
            "label_allowlist": {"db_instance": ["db1"]}, **extra}


class DiagnosisLocalPortTests(unittest.TestCase):
    def test_local_port_changes_the_endpoint_only_when_given(self):
        self.assertEqual(DiagnosisConfig(eks()).prometheus_endpoint,
                         "http://prometheus-server.db-monitoring.svc.cluster.local")
        config = DiagnosisConfig(eks(prometheus_local_port=19191))
        self.assertEqual(config.prometheus_endpoint, "http://127.0.0.1:19191")
        self.assertEqual(config.safe_summary()["prometheus_local_port"], 19191)
        self.assertNotIn("prometheus_local_port", DiagnosisConfig(eks()).safe_summary())

    def test_local_port_is_rejected_for_managed_and_out_of_range(self):
        managed = {k: v for k, v in eks().items() if k not in ("metrics_backend", "prometheus_namespace")}
        with self.assertRaises(ConfigError):
            DiagnosisConfig({**managed, "amp_workspace_id": "ws-12345678", "prometheus_local_port": 19191})
        for bad in (80, 70000, True, "1"):
            with self.assertRaises(ConfigError):
                DiagnosisConfig(eks(prometheus_local_port=bad))


if __name__ == "__main__":
    unittest.main()
