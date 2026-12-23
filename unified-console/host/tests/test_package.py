"""Package safety plus startup from an extracted real source release; no AWS."""
import functools
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest


def _popen(argv, **kwargs):
    """Start argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


PACKAGE_FILE = Path(__file__).resolve().parents[1] / "package.py"
spec = importlib.util.spec_from_file_location("unified_package", PACKAGE_FILE)
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


class PackageSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        for name in package.REQUIRED:
            self.write(name, b"{}\n")
        self.write(package.DIST + "/index.html", b'<script type="module" src="/assets/app.js"></script>')
        self.write(package.DIST + "/assets/app.js", b"console.log('fixture');\n")

    def write(self, name, data, mode=0o644):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path

    def test_reproducible_archive_and_executable_modes(self):
        script = self.write("scripts/fixture.sh", b"#!/bin/sh\nexit 0\n", 0o755)
        one, manifest = package.package(self.root)
        os.utime(script, (1234567, 1234567))
        two, _ = package.package(self.root)
        self.assertEqual(one, two)
        with tarfile.open(fileobj=io.BytesIO(one), mode="r:gz") as archive:
            self.assertEqual(archive.getmember("scripts/fixture.sh").mode, 0o755)
            self.assertEqual(archive.getmember(package.DIST + "/assets/app.js").mode, 0o644)
            self.assertTrue(all(member.isfile() and member.uid == member.gid == member.mtime == 0
                                for member in archive.getmembers()))
            self.assertEqual(json.load(archive.extractfile(package.MANIFEST_NAME)), manifest)
            for item in manifest["files"]:
                self.assertEqual(hashlib.sha256(archive.extractfile(item["path"]).read()).hexdigest(),
                                 item["sha256"])

    def test_local_state_credentials_tests_and_other_builds_are_excluded(self):
        denied = [
            "config.yaml", "config/management.yaml", "installer/config.yaml",
            "installer/.generated/console-ai-owner", "installer/.console/draft.json",
            "central-console/state/console-settings.json", "ai-agent/config/connections.json",
            "installer/ai-agent/data/action-reports/result.json", "ai-agent/sessions/investigation.json",
            "ai-agent/config/console_action_overrides.yaml", "scripts/credentials.json",
            "scripts/.env", "scripts/run.log", "scripts/result.sqlite3", "scripts/test_secret.pem",
            "scripts/tests/test_runtime.py", "scripts/node_modules/pkg/index.js",
            "installer/ai-agent/trigger/Dockerfile", "ai-agent/web/console-web.yaml",
            "installer/console/web/src/App.jsx", "ai-agent/console/web/src/App.jsx",
        ]
        for name in denied:
            self.write(name, b"private fixture\n")
        self.write("installer/exporters/mysql/secret.yaml", b"stringData:\n  password: ${DB_PASSWORD}\n")
        _, manifest = package.package(self.root)
        names = {item["path"] for item in manifest["files"]}
        self.assertFalse(names.intersection(denied))
        self.assertIn("installer/exporters/mysql/secret.yaml", names)
        self.assertIn("installer/auto-discovery/Dockerfile", names)
        self.assertIn("installer/config.example.yaml", names)
        self.assertIn("scripts/cloudwatch-scope.py", names)
        self.assertIn("installer/scripts/lib/dbops_cloudwatch_scope.py", names)
        self.assertIn("installer/scripts/cloudwatch-scope.py", names)
        self.assertIn("config/management.example.yaml", names)

    def test_credential_shaped_source_aborts_without_disclosing_value(self):
        secret = "AKIA" + "ABCDEFGHIJKLMNOP"
        self.write("scripts/fixture.py", ("credential = '" + secret + "'\n").encode())
        with self.assertRaises(ValueError) as raised:
            package.package(self.root)
        self.assertIn("scripts/fixture.py", str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))

    def test_symlink_and_special_file_are_rejected(self):
        outside = Path(self.tmp.name) / "outside"
        outside.write_text("not source")
        link = self.root / "scripts/fixture.py"
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            package.package(self.root)
        link.unlink()
        os.mkfifo(link)
        with self.assertRaisesRegex(ValueError, "regular file"):
            package._read_regular(self.root, "scripts/fixture.py")

    def test_missing_dependency_or_ui_asset_aborts(self):
        (self.root / package.DIST / "assets/app.js").unlink()
        with self.assertRaisesRegex(ValueError, "missing or nonlocal asset"):
            package.package(self.root)
        self.write(package.DIST + "/assets/app.js", b"// fixture")
        (self.root / "installer/console/lib/ai_ownership.py").unlink()
        with self.assertRaisesRegex(ValueError, "Required runtime"):
            package.package(self.root)

    def test_immutable_artifact_and_external_checksum(self):
        output = Path(self.tmp.name) / "output"
        result = package.build(self.root, output)
        self.assertEqual(result, package.build(self.root, output))
        archive = Path(result["archive"])
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), result["sha256"])
        meta = json.loads(Path(result["manifest"]).read_text())
        self.assertEqual(meta["sha256"], result["sha256"])
        self.assertEqual(meta["size"], archive.stat().st_size)
        archive.write_bytes(b"corrupt fixture")
        with self.assertRaisesRegex(ValueError, "immutable artifact"):
            package.build(self.root, output)


class ActualReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive, cls.manifest = package.package(package.ROOT)

    def test_real_required_files_and_dependency_assets(self):
        names = {item["path"] for item in self.manifest["files"]}
        self.assertTrue(package.REQUIRED.issubset(names))
        for name in ("installer/ai-agent/daily/queries/valkey.allowlist",
                     "installer/multi-account/target-role.guard",
                     "ai-agent/harness-project/catalog/cases_postgresql.json",
                     "ai-agent/daily/reporting_config.py",
                     "workshop-scenarios/load-generator/loadgen-common.sh",
                     "workshop-scenarios/load-generator/load-generator.yaml",
                     "workshop-scenarios/mysql/07_lock_blocking_chain.sql",
                     "workshop-scenarios/postgresql/07_lock_blocking_chain.sql",
                     "unified-console/host/prepare.py",
                     "unified-console/host/runtime-start.py",
                     "ai-agent/daily/Dockerfile",
                     "ai-agent/daily/ca-trust/README.md",
                     "ai-agent/daily/tls/install_rds_ca.py",
                     "ai-agent/daily/reporting-iam-policy.json",
                     "ai-agent/setup/daily-reporting-install.py",
                     "ai-agent/setup/daily-reporting-sync.sh",
                     "ai-agent/setup/render-daily-reporting.py"):
            self.assertIn(name, names)
        for name in names:
            if name.startswith(package.DIST + "/"):
                self.assertTrue(package.eligible(name, built_asset=True), name)
            else:
                self.assertTrue(package.eligible(name), name)

    def test_release_can_build_the_daily_reporting_image(self):
        # The installer console builds it from ai-agent/ with -f ai-agent/daily/Dockerfile.
        names = {item["path"] for item in self.manifest["files"]}
        text = (package.ROOT / "ai-agent/daily/Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
        sources = [s for line in re.findall(r"^COPY (?!--from)(.+)$", text, re.M)
                   for s in line.split()[:-1] if not s.startswith("--")]
        self.assertIn("daily/scoped_capture.py", sources)
        for source in sources:
            path = "ai-agent/" + source
            if source.endswith("/"):
                # .gitkeep is an empty placeholder; the release keeps the folder through its README.
                on_disk = {p.relative_to(package.ROOT).as_posix() for p in (package.ROOT / path).rglob("*")
                           if p.is_file() and "__pycache__" not in p.parts and p.name != ".gitkeep"}
                self.assertTrue(on_disk, source)
                self.assertTrue(on_disk <= package.DAILY_REPORTING_FILES, sorted(on_disk - package.DAILY_REPORTING_FILES))
                self.assertTrue(on_disk <= names, source)
            else:
                self.assertIn(path, package.DAILY_REPORTING_FILES)
                self.assertIn(path, names)

    def test_extracted_release_starts_all_modules_and_reads_central_sections(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            root = base / "app"
            root.mkdir()
            with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
                for member in archive.getmembers():
                    self.assertTrue(member.isfile())
                    target = root / member.name
                    self.assertTrue(target.resolve().is_relative_to(root))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.extractfile(member).read())
                    target.chmod(member.mode)
            # Any accidental boto3 service call fails before it can reach AWS.
            stub = base / "offline"
            stub.mkdir()
            (stub / "sitecustomize.py").write_text(
                "import boto3\n"
                "def denied(*args, **kwargs): raise AssertionError('AWS calls are disabled in the package test')\n"
                "boto3.Session.client = denied\nboto3.Session.resource = denied\n")
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AWS_", "CONSOLE_", "WEB_CONFIG_", "AIOPS_", "DBOPS_", "PYTHONPATH"))}
            env.update(AWS_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true", PYTHONPATH=str(stub),
                       PYTHONUNBUFFERED="1")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            console_argv = [sys.executable, str(root / "unified-console/run.py"), "--skip-agent", "--port", str(port),
                            "--state-dir", str(base / "state")]
            process = _popen(
                console_argv, cwd=root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            lines = queue.Queue()

            def drain():
                for line in process.stdout:
                    lines.put(line)

            worker = threading.Thread(target=drain, daemon=True)
            worker.start()
            token = None
            try:
                until = time.monotonic() + 20
                while token is None and time.monotonic() < until and process.poll() is None:
                    try:
                        line = lines.get(timeout=.2)
                    except queue.Empty:
                        continue
                    match = re.search(r"#token=([A-Za-z0-9_-]+)", line)
                    if match:
                        token = match.group(1)
                self.assertIsNotNone(token, "Extracted unified console failed to start")
                for path in ("/api/config", "/api/installer/jobs", "/api/installer/draft",
                             "/api/central/session", "/api/central/state", "/api/central/environment",
                             "/api/central/activity-policies", "/api/central/daily-reporting",
                             "/api/central/target-inventory"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                    try:
                        conn.request("GET", path, headers={"X-Console-Token": token})
                        response = conn.getresponse()
                        body = response.read()
                        self.assertEqual(response.status, 200, path + ": " + body.decode()[:400])
                    finally:
                        conn.close()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b"/assets/", response.read())
                conn.close()
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)
                worker.join(2)
                process.stdout.close()
            self.assertEqual(process.returncode, 0)


if __name__ == "__main__":
    unittest.main()
