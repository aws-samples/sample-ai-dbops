"""Optional S3 copy of a closed action report. Fake client only; the local file stays authoritative."""
import importlib.util, json, os, sys, unittest

AI = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_spec = importlib.util.spec_from_file_location("_action_report_mirror_test", os.path.join(AI, "security", "action_report.py"))
ar = importlib.util.module_from_spec(_spec); sys.modules[_spec.name] = ar; _spec.loader.exec_module(ar)


class Client:
    def __init__(self, fail=False):
        self.puts, self.fail = [], fail

    def put_object(self, **kwargs):
        if self.fail:
            raise PermissionError("denied")
        self.puts.append(kwargs)


class MirrorTests(unittest.TestCase):
    doc = {"report_id": "c" * 32, "status": "executed"}

    def test_disabled_without_configuration_and_no_aws_call(self):
        old = os.environ.pop(ar.S3_MIRROR_ENV, None)
        self.addCleanup(lambda: old is None or os.environ.__setitem__(ar.S3_MIRROR_ENV, old))
        self.assertEqual(ar.mirror_s3(self.doc, client=Client()), "disabled")

    def test_writes_encrypted_copy_under_the_prefix(self):
        client = Client()
        self.assertEqual(ar.mirror_s3(self.doc, "s3://bkt/action-reports/", client), "mirrored")
        put = client.puts[0]
        self.assertEqual((put["Bucket"], put["Key"]), ("bkt", "action-reports/" + "c" * 32 + ".json"))
        self.assertEqual(put["ServerSideEncryption"], "AES256")
        self.assertEqual(json.loads(put["Body"])["report_id"], "c" * 32)

    def test_invalid_uri_and_failures_never_raise(self):
        self.assertEqual(ar.mirror_s3(self.doc, "https://x/", Client()), "invalid_uri")
        self.assertEqual(ar.mirror_s3(self.doc, "s3://bkt/p/", Client(fail=True)), "failed:PermissionError")


if __name__ == "__main__":
    unittest.main()
