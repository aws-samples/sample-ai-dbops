"""Validate archives and exercise activation/rollback without AWS or systemd."""
from contextlib import nullcontext
import hashlib
import importlib.abc
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


class _InMemorySourceLoader(importlib.abc.InspectLoader):
    """Loads a module from source text compiled exactly as compile(source, filename, "exec")."""

    def __init__(self, source, filename):
        self._source, self._filename = source, filename

    def get_source(self, fullname):
        return self._source

    def get_code(self, fullname):
        return compile(self._source, self._filename, "exec")


def _load_source_module(name, source, filename):
    """Run fixed fixture/rendered source as a fresh module and return it (importlib, not exec())."""
    loader = _InMemorySourceLoader(source, filename)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module

HOST = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("host_updater_tested", HOST / "updater.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def archive_bytes(*, extra=None, bad_hash=False, more=None):
    files = {name: b"new release\n" for name in updater.REQUIRED}
    files.update(more or {})
    entries = []
    for name, data in sorted(files.items()):
        entries.append({"path": name, "sha256": hashlib.sha256(data).hexdigest(),
                        "mode": "0755" if name.endswith(".sh") else "0644", "size": len(data)})
    if bad_hash:
        entries[0]["sha256"] = "0" * 64
    files[updater.MANIFEST] = json.dumps({
        "format": "dbops-unified-console/v1", "entrypoint": "unified-console/run.py",
        "python_requirements": "unified-console/requirements.txt", "files": entries,
    }).encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as bundle:
        for name, data in files.items():
            item = tarfile.TarInfo(name)
            item.mode, item.size = (0o755 if name.endswith(".sh") else 0o644), len(data)
            bundle.addfile(item, io.BytesIO(data))
        if extra:
            bundle.addfile(extra, io.BytesIO(b"bad") if extra.isfile() else None)
    return out.getvalue()


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.state = self.base / "state"
        self.state.mkdir()
        self.app = self.base / "app"
        (self.app / "installer").mkdir(parents=True)
        (self.app / "version.txt").write_text("old release")
        (self.app / "installer/config.yaml").write_text("project: keep-installed\n")
        self.bundle = archive_bytes()
        self.digest = hashlib.sha256(self.bundle).hexdigest()
        self.local = {
            "account_id": "123456789012", "env_name": "fixture", "region": "us-east-1",
            "infra_prefix": "infra", "parameter": "/fixture/console-web/config",
            "code_bucket": "fixture-bucket", "code_sha256": "0" * 64,
        }
        (self.state / "host.json").write_text(json.dumps(self.local))
        (self.state / "central-source").mkdir()
        (self.state / "central-source/settings.yaml").write_text("unchanged")
        self.cfg = {**self.local, "code_sha256": self.digest, "code_key": f"unified-console/{self.digest}.tgz"}
        self.calls = []
        self.mysql_client = self.base / "bin/dbops-mysql"
        self.mysql_client.parent.mkdir()

    def write_archive(self, data=None):
        target = self.base / "fixture.tgz"
        target.write_bytes(data or self.bundle)
        return target

    def run_update(self, *, fail_prepare=False, bad_download=False, fail_new_config=False,
                   fail_mysql_install=False, tested_updater=updater):
        def download(session, cfg, archive):
            if bad_download:
                raise updater.UpdateError("Release archive checksum does not match")
            archive.write_bytes(self.bundle)

        def prepare(app, local, *, use_local_config=False):
            self.calls.append(("prepare", use_local_config))
            if use_local_config:
                self.assertEqual(json.loads((self.state / "host.json").read_text()), self.local)
                self.running_config = json.loads((self.state / "host.json").read_text())
                return
            (self.state / "host.json").write_text(json.dumps(self.cfg))
            self.running_config = self.cfg.copy()
            if fail_new_config or (fail_prepare and not (app / "version.txt").exists()):
                raise updater.UpdateError("fixture new release failed")

        def prepare_with_client(app, local, *, use_local_config=False):
            if not use_local_config:
                self.assertTrue((app / "unified-console/host/prepare.py").is_file())
                self.calls.append(("mysql_client", str(app)))
                if fail_mysql_install:
                    raise updater.UpdateError("fixture mysql client install failed")
                self.mysql_client.write_bytes(b"fixture new mysql client")
                self.mysql_client.chmod(0o755)
            prepare(app, local, use_local_config=use_local_config)

        # Windows shims exercise rollback flow, not Linux secure-open or ownership guarantees.
        original_no_follow = getattr(os, "O_NOFOLLOW", None)
        original_nonblock = getattr(os, "O_NONBLOCK", None)
        windows = os.name == "nt"
        with patch.object(tested_updater, "BASE", self.base), patch.object(tested_updater, "STATE", self.state), \
                (patch.object(os, "O_NOFOLLOW", 0, create=True) if windows else nullcontext()), \
                (patch.object(os, "O_NONBLOCK", 0, create=True) if windows else nullcontext()), \
                patch.object(os, "geteuid", return_value=0, create=True), \
                patch.object(os, "chown", create=windows), patch.object(tested_updater.boto3, "Session"), \
                patch.object(tested_updater, "trusted_release", return_value=self.cfg), \
                patch.object(tested_updater, "download", download), \
                patch.object(tested_updater, "prepare", prepare_with_client), \
                patch.object(tested_updater, "healthy", lambda: self.calls.append(("healthy",))), \
                patch.object(tested_updater, "command", lambda *a, **kw: self.calls.append(a)):
            self.assertEqual(os.geteuid(), 0)
            if windows:
                self.assertEqual((os.O_NOFOLLOW, os.O_NONBLOCK), (0, 0))
            else:
                self.assertEqual((os.O_NOFOLLOW, os.O_NONBLOCK), (original_no_follow, original_nonblock))
            if tested_updater is updater:
                with patch.object(updater, "MYSQL_CLIENT", self.mysql_client):
                    return tested_updater.update()
            return tested_updater.update()

    def test_platform_api_shims_are_scoped_to_update(self):
        originals = {name: getattr(os, name, None) for name in ("geteuid", "O_NOFOLLOW", "O_NONBLOCK", "chown")}
        self.cfg = self.local.copy()
        self.assertEqual(self.run_update()["status"], "unchanged")
        for name, original in originals.items():
            self.assertIs(getattr(os, name, None), original)

    def load_previous_updater(self):
        fixture = HOST / "tests/fixtures/updater-bdf1f3f.py.txt"
        source = fixture.read_bytes()
        self.assertEqual(hashlib.sha256(source).hexdigest(),
                         "74b20dc84a0ab58a037157cb8abdf8a111bb56943f3d0c27a54eb5e581def896")
        return _load_source_module("previous_host_updater_tested", source, str(fixture))

    def test_previous_updater_first_upgrade_runs_new_prepare_install(self):
        previous = self.load_previous_updater()
        self.assertNotIn("unified-console/host/install-mysql-client.py", previous.REQUIRED)
        self.assertEqual(self.run_update(tested_updater=previous)["status"], "updated")
        self.assertEqual(self.mysql_client.read_bytes(), b"fixture new mysql client")
        self.assertTrue((self.base / "previous/version.txt").is_file())
        self.assertEqual([call[0] for call in self.calls].count("mysql_client"), 1)
        self.assertLess(next(i for i, call in enumerate(self.calls) if call[0] == "mysql_client"),
                        next(i for i, call in enumerate(self.calls) if call[0] == "healthy"))

    def test_previous_updater_first_upgrade_reports_new_helper_failure_and_restores_old_app(self):
        previous = self.load_previous_updater()
        with self.assertRaisesRegex(previous.UpdateError, "previous application was restored"):
            self.run_update(fail_mysql_install=True, tested_updater=previous)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")
        self.assertFalse((self.state / "installed-release.json").exists())
        self.assertFalse(self.mysql_client.exists())
        self.assertTrue(any(call[0] == "mysql_client" for call in self.calls))

    def test_previous_updater_late_failure_restores_old_app_but_leaves_new_client(self):
        previous = self.load_previous_updater()
        with self.assertRaisesRegex(previous.UpdateError, "previous application was restored"):
            self.run_update(fail_prepare=True, tested_updater=previous)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")
        self.assertEqual(self.mysql_client.read_bytes(), b"fixture new mysql client")

    def test_verified_archive_preserves_execute_modes(self):
        destination = self.base / "extracted"
        updater.safe_extract(self.write_archive(), destination)
        self.assertEqual(stat.S_IMODE((destination / "installer/deploy.sh").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((destination / "unified-console/run.py").stat().st_mode), 0o644)

    def test_unsafe_members_and_manifest_corruption_are_rejected(self):
        for label in ("traversal", "symlink", "hardlink", "fifo", "duplicate", "bad-hash"):
            with self.subTest(label=label):
                member = None
                if label != "bad-hash":
                    member = tarfile.TarInfo("../outside" if label == "traversal" else
                                             "installer/deploy.sh" if label == "duplicate" else label)
                    member.mode = 0o644
                    if label in ("traversal", "duplicate"):
                        member.size = 3
                    else:
                        member.type = {"symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
                                       "fifo": tarfile.FIFOTYPE}[label]
                        member.linkname = "/tmp/never-follow"
                destination = self.base / "extracted"
                bundle = archive_bytes(extra=member, bad_hash=label == "bad-hash")
                with self.assertRaises(updater.UpdateError):
                    updater.safe_extract(self.write_archive(bundle), destination)
                self.assertFalse(destination.exists())
                self.assertFalse((self.base.parent / "outside").exists())

    def test_successful_update_keeps_previous_and_runtime_state(self):
        result = self.run_update()
        self.assertEqual(result["status"], "updated")
        self.assertTrue((self.base / "previous/version.txt").is_file())
        self.assertEqual(self.mysql_client.read_bytes(), b"fixture new mysql client")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.mysql_client.stat().st_mode), 0o755)
        self.assertEqual((self.app / "installer/config.yaml").read_text(), "project: keep-installed\n")
        self.assertEqual((self.state / "central-source/settings.yaml").read_text(), "unchanged")
        self.assertFalse((self.base / "next").exists())
        self.assertEqual(self.calls[0], ("systemctl", "stop", "dbops-unified"))
        self.assertLess(next(i for i, call in enumerate(self.calls) if call[0] == "mysql_client"),
                        next(i for i, call in enumerate(self.calls) if call[0] == "prepare"))
        self.assertEqual(json.loads((self.state / "installed-release.json").read_text())["sha256"], self.digest)

    def test_existing_mysql_client_is_restored_after_activation_failure(self):
        self.mysql_client.write_bytes(b"fixture old mysql client")
        self.mysql_client.chmod(0o700)
        with self.assertRaisesRegex(updater.UpdateError, "previous application was restored"):
            self.run_update(fail_prepare=True)
        self.assertEqual(self.mysql_client.read_bytes(), b"fixture old mysql client")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.mysql_client.stat().st_mode), 0o700)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")

    def test_mysql_client_install_failure_restores_app_config_and_previous_binary(self):
        self.mysql_client.write_bytes(b"fixture old mysql client")
        original = (self.state / "host.json").read_bytes()
        with self.assertRaisesRegex(updater.UpdateError, "previous application was restored"):
            self.run_update(fail_mysql_install=True)
        self.assertEqual(self.mysql_client.read_bytes(), b"fixture old mysql client")
        self.assertFalse((self.base / "next").exists())
        self.assertEqual((self.state / "host.json").read_bytes(), original)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")
        self.assertFalse((self.state / "installed-release.json").exists())

    def test_missing_mysql_client_is_removed_after_later_activation_failure(self):
        with self.assertRaisesRegex(updater.UpdateError, "previous application was restored"):
            self.run_update(fail_prepare=True)
        self.assertFalse(self.mysql_client.exists())

    def test_operator_service_list_survives_the_update(self):
        filled = json.dumps({"version": 1, "namespace": "shop", "target_prefix": "svc-",
                             "services": [{"name": "shop-web", "depends_on": [], "stores": []}]})
        (self.app / "ai-agent/workflow").mkdir(parents=True)
        (self.app / "ai-agent/workflow/app_services.json").write_text(filled)
        self.bundle = archive_bytes(more={"ai-agent/workflow/app_services.json":
                                          b'{"version": 1, "namespace": "", "target_prefix": "svc-", "services": []}'})
        self.digest = hashlib.sha256(self.bundle).hexdigest()
        self.cfg = {**self.local, "code_sha256": self.digest, "code_key": f"unified-console/{self.digest}.tgz"}
        self.assertEqual(self.run_update()["status"], "updated")
        self.assertEqual((self.app / "ai-agent/workflow/app_services.json").read_text(), filled)

    def test_default_or_broken_service_list_is_not_carried(self):
        for label, content in (("empty", '{"version": 1, "namespace": "", "services": []}'), ("broken", "{not json"), ("list", "[1]")):
            with self.subTest(label=label):
                (self.app / "ai-agent/workflow").mkdir(parents=True, exist_ok=True)
                (self.app / "ai-agent/workflow/app_services.json").write_text(content)
                self.assertIsNone(updater.operator_services(self.app))
        self.assertIsNone(updater.operator_services(self.base / "missing"))

    def test_failed_activation_restores_old_app_and_host_config(self):
        original = (self.state / "host.json").read_bytes()
        with self.assertRaisesRegex(updater.UpdateError, "previous application was restored"):
            self.run_update(fail_prepare=True)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")
        self.assertEqual((self.state / "host.json").read_bytes(), original)
        self.assertEqual((self.state / "central-source/settings.yaml").read_text(), "unchanged")
        self.assertFalse((self.state / "installed-release.json").exists())
        self.assertTrue(list(self.base.glob("failed-*")))
        self.assertEqual(self.running_config, self.local)
        self.assertEqual([call for call in self.calls if call[0] == "prepare"],
                         [("prepare", False), ("prepare", True)])

    def test_failed_new_settings_are_not_reused_during_release_rollback(self):
        self.cfg["central_options"] = ["--invalid-new-setting"]
        with self.assertRaisesRegex(updater.UpdateError, "previous application was restored"):
            self.run_update(fail_new_config=True)
        self.assertEqual(self.running_config, self.local)
        self.assertEqual((self.app / "version.txt").read_text(), "old release")

    def test_same_release_configuration_failure_restores_previous_running_settings(self):
        self.mysql_client.write_bytes(b"old mysql client")
        self.local["code_sha256"] = self.digest
        (self.state / "host.json").write_text(json.dumps(self.local))
        self.cfg["central_options"] = ["--invalid-new-setting"]
        with self.assertRaisesRegex(updater.UpdateError, "previous configuration was restored"):
            self.run_update(fail_new_config=True)
        self.assertEqual(self.running_config, self.local)
        self.assertEqual(self.mysql_client.read_bytes(), b"old mysql client")
        self.assertEqual(json.loads((self.state / "host.json").read_text()), self.local)
        self.assertFalse((self.base / "previous").exists())

    def test_restore_command_uses_only_the_fixed_local_snapshot_option(self):
        calls = []
        with patch.object(updater, "command", lambda *args, **kwargs: calls.append(args)):
            updater.prepare(self.app, self.local, use_local_config=True)
        self.assertEqual(calls[0][-1], "--use-local-config")
        self.assertNotIn(str(self.state / "host.json"), calls[0])

    def test_bad_download_does_not_stop_or_change_running_app(self):
        with self.assertRaisesRegex(updater.UpdateError, "checksum"):
            self.run_update(bad_download=True)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.app / "version.txt").read_text(), "old release")

    def test_same_digest_is_health_checked_without_replacing_files(self):
        (self.state / "host.json").write_text(json.dumps(self.cfg))
        self.assertEqual(self.run_update()["status"], "unchanged")
        self.assertEqual(self.calls, [("healthy",)])
        self.assertFalse((self.base / "previous").exists())

    def test_account_role_bucket_key_validation(self):
        class Client:
            def get_caller_identity(self):
                return {"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/fixture-console-web/i-fixture"}
            def get_parameter(client, **kwargs):
                return {"Parameter": {"Value": json.dumps(self.cfg)}}
        class Session:
            def client(self, name):
                return Client()
        self.assertEqual(updater.trusted_release(Session(), self.local)["code_sha256"], self.digest)
        for field, value in (("account_id", "999999999999"), ("code_bucket", "other-bucket"),
                             ("code_key", "unified-console/untrusted.tgz"), ("code_sha256", None)):
            with self.subTest(field=field):
                old = self.cfg[field]
                self.cfg[field] = value
                with self.assertRaises(updater.UpdateError):
                    updater.trusted_release(Session(), self.local)
                self.cfg[field] = old

    def test_download_verifies_owner_size_and_sha_before_activation(self):
        fixture = self

        class S3:
            corrupt = False

            def head_object(self, **kwargs):
                fixture.assertEqual(kwargs["ExpectedBucketOwner"], fixture.local["account_id"])
                return {"ContentLength": len(fixture.bundle)}

            def download_file(self, bucket, key, target, ExtraArgs):
                fixture.assertEqual(ExtraArgs["ExpectedBucketOwner"], fixture.local["account_id"])
                Path(target).write_bytes(b"changed" if self.corrupt else fixture.bundle)

        s3 = S3()

        class Session:
            def client(self, name, **kwargs):
                fixture.assertEqual(name, "s3")
                return s3

        archive = self.base / "download.tgz"
        updater.download(Session(), self.cfg, archive)
        self.assertEqual(archive.read_bytes(), self.bundle)
        s3.corrupt = True
        with self.assertRaisesRegex(updater.UpdateError, "checksum"):
            updater.download(Session(), self.cfg, archive)

    def test_real_source_package_satisfies_update_manifest_contract(self):
        package_spec = importlib.util.spec_from_file_location("updater_real_package", HOST / "package.py")
        package = importlib.util.module_from_spec(package_spec)
        package_spec.loader.exec_module(package)
        data, manifest = package.package(package.ROOT)
        extracted = updater.safe_extract(self.write_archive(data), self.base / "real-release")
        self.assertEqual(extracted, manifest)


if __name__ == "__main__":
    unittest.main()
