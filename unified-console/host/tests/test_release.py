"""Release publication must preserve immutable artifacts and omit credentials."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("unified_release", HERE / "build-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
publish_spec = importlib.util.spec_from_file_location("unified_publish", HERE / "publish-release.py")
publisher = importlib.util.module_from_spec(publish_spec)
publish_spec.loader.exec_module(publisher)


class ReleaseTests(unittest.TestCase):
    def test_template_changes_get_a_new_release_even_when_code_does_not_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            target = root / "unified-console/host/quick-create.json"
            target.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=fixture",
                            "-c", "user.email=fixture@example.com", "commit", "--allow-empty",
                            "-qm", "fixture"], check=True)
            archive = Path(tmp) / "archive.tgz"
            archive.write_bytes(b"immutable code fixture")
            artifact = {"archive": str(archive), "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                        "size": archive.stat().st_size}
            template = {"Description": "first",
                        "Parameters": {"ArtifactUrl": {"Type": "String"},
                                       "ArtifactSha256": {"Type": "String"}}}
            target.write_text(json.dumps(template))
            with patch.object(release.package, "build", return_value=artifact):
                args = (root, Path(tmp) / "out", "code-release-bucket", "ap-northeast-2",
                        "https://example.cloudfront.net")
                first = release.release(*args)
                repeated = release.release(*args)
                self.assertEqual(first, repeated)
                template["Description"] = "updated CloudFormation behavior"
                target.write_text(json.dumps(template))
                second = release.release(*args)
            self.assertNotEqual(first, second)
            manifest = json.loads((second / "manifest.json").read_text())
            rendered = json.loads((second / "quick-create.json").read_text())
            self.assertEqual(rendered["Parameters"]["ArtifactSha256"]["Default"], artifact["sha256"])
            self.assertIn(manifest["release_id"], rendered["Parameters"]["ArtifactUrl"]["Default"])
            self.assertFalse(manifest["published"])

    def test_invalid_download_origin_is_rejected_before_packaging(self):
        with patch.object(release.package, "build") as build:
            with self.assertRaisesRegex(ValueError, "CloudFront"):
                release.release(Path("/unused"), Path("/unused"), "code-release-bucket",
                                "ap-northeast-2", "http://127.0.0.1/")
            build.assert_not_called()


class PublicationTests(unittest.TestCase):
    def fixture(self, directory):
        manifest = {
            "format": "dbops-unified-quick-create/v1",
            "prefix": "unified-console-releases/" + "a" * 20,
            "download_origin": "https://fixture.cloudfront.net",
            "bucket": "fixture-release-bucket", "bucket_region": "ap-northeast-2",
        }
        for name, field in (("unified-console.tgz", "archive_sha256"),
                            ("quick-create.json", "template_sha256")):
            content = name.encode()
            (directory / name).write_bytes(content)
            manifest[field] = hashlib.sha256(content).hexdigest()
        (directory / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    def session(self, account="123456789012", role="Admin"):
        session, s3 = MagicMock(), MagicMock()
        sts = MagicMock()
        sts.get_caller_identity.return_value = {
            "Account": account, "Arn": f"arn:aws:sts::{account}:assumed-role/{role}/fixture"}
        session.client.side_effect = lambda service: sts if service == "sts" else s3
        return session, s3

    def test_wrong_account_or_role_cannot_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fixture(directory)
            for account, role in (("999999999999", "Admin"), ("123456789012", "Viewer")):
                session, s3 = self.session(account, role)
                with self.subTest(account=account, role=role), \
                        patch.object(publisher.boto3, "Session", return_value=session):
                    with self.assertRaisesRegex(ValueError, "account and Admin"):
                        publisher.publish(directory, "fixture-profile", "123456789012")
                s3.head_bucket.assert_not_called()
                s3.put_object.assert_not_called()

    def test_corrupt_second_artifact_prevents_any_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fixture(directory)
            (directory / "quick-create.json").write_text("changed after review")
            session, s3 = self.session()
            with patch.object(publisher.boto3, "Session", return_value=session) as constructor:
                with self.assertRaisesRegex(ValueError, "changed after review"):
                    publisher.publish(directory, "fixture-profile", "123456789012")
            constructor.assert_called_once_with(
                profile_name="fixture-profile", region_name="ap-northeast-2")
            s3.put_object.assert_not_called()

    def test_published_release_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fixture(directory)
            session, s3 = self.session()
            s3.head_object.return_value = {"Metadata": {"sha256": "different"}}
            with patch.object(publisher.boto3, "Session", return_value=session):
                with self.assertRaisesRegex(ValueError, "Refusing to replace"):
                    publisher.publish(directory, "fixture-profile", "123456789012")
            s3.put_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()
