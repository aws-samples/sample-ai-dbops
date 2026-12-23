"""AI stack deployment screen in the host release: required files, the built UI, start-up; no AWS.

Run after `cd ai-agent/console/web && npm ci && npm run build`: the release packages
whatever is in `dist`, and a bundle built before the screen existed must not pass.
"""
import functools
import http.client
import importlib.abc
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


HERE = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package = load("aideploy_host_package", "package.py")

AIDEPLOY = "ai-agent/console/aideploy/"
# Written out here on purpose: the test must notice a name that disappears from package.py.
SCREEN_FILES = {AIDEPLOY + name for name in (
    "__init__.py", "contract.py", "entry.py", "link.py", "app.py", "routes.py", "policy_bundle.py", "jobs.py",
    "model.py", "plan.py", "store.py", "discovery.py", "preflight.py", "cfn.py", "runner.py",
    "workspace.py", "aws_shim.py", "shasum_shim.py", "deployer-stack.yaml", "requirements-build.txt")}
# The unmodified deploy scripts, templates and build files the job runs.
DRIVEN_FILES = {
    "ai-agent/deploy-common.sh",
    "ai-agent/bootstrap/deploy.sh", "ai-agent/bootstrap/template.yaml", "ai-agent/bootstrap/build.py",
    "ai-agent/bootstrap/extra_targets.py",
    "ai-agent/gateway/deploy.sh", "ai-agent/gateway/template.yaml", "ai-agent/gateway/build.py",
    "ai-agent/harness-project/deploy.sh", "ai-agent/harness-project/template.yaml",
    "ai-agent/executor/deploy.sh", "ai-agent/executor/template.yaml", "ai-agent/executor/build.py",
    "ai-agent/workflow/deploy.sh", "ai-agent/workflow/template.yaml", "ai-agent/workflow/build.py",
}
AI_DEPLOY_FILES = SCREEN_FILES | DRIVEN_FILES
# Service investigation tool: the optional stack the job builds and deploys when the wizard option is on.
SERVICE_TOOL = "ai-agent/appsignals-mcp/"
SERVICE_TOOL_FILES = {SERVICE_TOOL + name for name in (
    "deploy-console.sh", "template.yaml", "build.py", "requirements.txt", "main.py", "tool_policy.py",
    "trace_finder.py", "operation_filter.py", "smoke.py", "console_calls.py")}
# Tracked files of that folder that stay on the workstation (the tests folder is skipped as a whole).
SERVICE_TOOL_KEPT_OUT = [SERVICE_TOOL + "calls-sample.json", SERVICE_TOOL + "deploy.sh"]
API_PREFIX = b"/api/ai-deploy/"
WORKSTATION_ONLY = "ai-agent/appsignals-mcp/"


def directories(name):
    return set(name.split("/")[:-1])


def bundle_names(archive_bytes):
    """Built JavaScript assets of the archive that call the deployment API."""
    found = []
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.name.startswith(package.DIST + "/assets/") and member.name.endswith(".js") \
                    and API_PREFIX in archive.extractfile(member).read():
                found.append(member.name)
    return found


class TrustedPolicyReleaseRulesTests(unittest.TestCase):
    def test_package__trusted_policy_validator_is_required_and_included_in_source(self):
        trusted = {
            "central-console/dbops_console/__init__.py",
            "central-console/dbops_console/activity_policies.py",
            "central-console/dbops_console/ai_bridge.py",
            "ai-agent/security/console_policy.py",
        }
        self.assertTrue(trusted.issubset(package.REQUIRED))
        self.assertTrue(trusted.issubset(package._source_names(package.ROOT)))
        for name in trusted:
            self.assertTrue(package.eligible(name))
            self.assertTrue((package.ROOT / name).is_file())


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_NONBLOCK"),
                     "packaging requires Linux secure open flags")
class PackagingRuleTests(unittest.TestCase):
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

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_package__screen_and_driven_files_are_required_and_eligible(self):
        self.assertEqual(len(SCREEN_FILES), 20)
        self.assertEqual(len(DRIVEN_FILES), 16)
        self.assertEqual(package.AI_DEPLOY_FILES, AI_DEPLOY_FILES)
        self.assertTrue(AI_DEPLOY_FILES.issubset(package.REQUIRED))
        self.assertEqual(package.SERVICE_TOOL_FILES, SERVICE_TOOL_FILES)
        self.assertEqual(len(SERVICE_TOOL_FILES), 10)
        self.assertTrue(SERVICE_TOOL_FILES.issubset(package.REQUIRED))
        self.assertFalse(SERVICE_TOOL_FILES & AI_DEPLOY_FILES)
        for name in sorted(AI_DEPLOY_FILES):
            with self.subTest(name=name):
                self.assertTrue(package.eligible(name))
        _, manifest = package.package(self.root)
        self.assertTrue(AI_DEPLOY_FILES.issubset({item["path"] for item in manifest["files"]}))

    def test_package__removing_one_file_fails_packaging(self):
        for name in sorted(AI_DEPLOY_FILES):
            with self.subTest(missing=name):
                path = self.root / name
                saved = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Required runtime files are missing: " + re.escape(name)):
                    package.package(self.root)
                path.write_bytes(saved)
        package.package(self.root)

    def test_package__tests_fixtures_and_job_state_never_ship(self):
        kept_out = [
            "ai-agent/console/tests/test_aideploy_app.py",
            "ai-agent/console/tests/fixtures_aideploy/handler-permissions.json",
            AIDEPLOY + "tests/test_local.py", AIDEPLOY + "draft.json", AIDEPLOY + "state/deployment.json",
            AIDEPLOY + "build/package.zip", AIDEPLOY + "__pycache__/app.cpython-311.pyc",
            AIDEPLOY + "run.log", "ai-agent/AI_STACK_DEPLOYER_ko.md",
            # Of the service investigation tool only the files the console job needs ship.
            WORKSTATION_ONLY + "deploy.sh", WORKSTATION_ONLY + "calls-sample.json", WORKSTATION_ONLY + "README.md",
            WORKSTATION_ONLY + "tests/test_template.py", WORKSTATION_ONLY + "build/appsignals-mcp.zip",
        ]
        for name in kept_out:
            self.write(name, b"fixture\n")
            with self.subTest(name=name):
                self.assertFalse(package.eligible(name))
        self.write(AIDEPLOY + "deployer-stack.guard", b"fixture\n")
        _, manifest = package.package(self.root)
        names = {item["path"] for item in manifest["files"]}
        self.assertFalse(names.intersection(kept_out))
        self.assertIn(AIDEPLOY + "deployer-stack.guard", names)

    def test_package__stale_bundle_is_told_apart(self):
        # The packager itself accepts any bundle; this is the check the real release must pass.
        archive, _ = package.package(self.root)
        self.assertEqual(bundle_names(archive), [])
        self.write(package.DIST + "/assets/app.js", b'fetch("/api/ai-deploy/status");\n')
        archive, _ = package.package(self.root)
        self.assertEqual(bundle_names(archive), [package.DIST + "/assets/app.js"])


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_NONBLOCK"),
                     "actual release packaging requires Linux secure open flags")
class ActualReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive, cls.manifest = package.package(package.ROOT)
        cls.names = {item["path"] for item in cls.manifest["files"]}

    def test_package__real_release_contains_trusted_policy_validator(self):
        trusted = {
            "central-console/dbops_console/__init__.py",
            "central-console/dbops_console/activity_policies.py",
            "central-console/dbops_console/ai_bridge.py",
            "ai-agent/security/console_policy.py",
        }
        self.assertEqual(sorted(trusted - self.names), [])
        with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
            self.assertTrue(trusted.issubset(archive.getnames()))

    def test_package__real_release_contains_the_screen_and_the_scripts_it_drives(self):
        self.assertEqual(sorted(AI_DEPLOY_FILES - self.names), [])
        sizes = {item["path"]: item["size"] for item in self.manifest["files"]}
        for name in sorted(AI_DEPLOY_FILES):
            with self.subTest(name=name):
                self.assertTrue(package.eligible(name))
                # __init__.py is empty by specification; everything else has content.
                self.assertEqual(sizes[name] > 0, not name.endswith("/__init__.py"))
        with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
            members = set(archive.getnames())
            self.assertTrue(AI_DEPLOY_FILES.issubset(members))
            for name in sorted(DRIVEN_FILES):
                if name.endswith("/deploy.sh"):
                    with self.subTest(executable=name):
                        self.assertEqual(archive.getmember(name).mode, 0o755)
            contract_text = archive.extractfile(AIDEPLOY + "contract.py").read().decode("utf-8")
        # The private source copy of a job is made from the release tree: what
        # the runner copies must have been shipped.
        contract = vars(_load_source_module("aideploy_contract_shipped", contract_text, "contract.py"))
        self.assertEqual({contract["SCRIPTS"][key] for key in contract["STACK_KEYS"]},
                         {name for name in DRIVEN_FILES if name.endswith("/deploy.sh")})
        # The optional stack of the "service investigation" option: its console script and what it calls.
        tool_script = contract["SCRIPTS"][contract["APPSIGNALS_KEY"]]
        self.assertEqual(tool_script, SERVICE_TOOL + "deploy-console.sh")
        self.assertTrue(SERVICE_TOOL_FILES.issubset(self.names))
        self.assertEqual({name for name in self.names if name.startswith(SERVICE_TOOL)}, SERVICE_TOOL_FILES)
        self.assertIn(contract["APP_SERVICES_FILE"], self.names)
        with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
            self.assertEqual(archive.getmember(tool_script).mode, 0o755)
            script_text = archive.extractfile(tool_script).read().decode("utf-8")
        for called in ("build.py", "console_calls.py", "smoke.py", "template.yaml"):
            with self.subTest(called=called):
                self.assertIn(called, script_text)
                self.assertIn(SERVICE_TOOL + called, self.names)
        for name in contract["COPY_FILES"]:
            with self.subTest(copied_file=name):
                self.assertIn(name, self.names)
        for directory in contract["COPY_DIRS"]:
            with self.subTest(copied_directory=directory):
                self.assertTrue([name for name in self.names if name.startswith(directory + "/")])
        # ... and completely: a build on the host must see the files a checkout
        # has. Only documentation and ignore files stay behind.
        listed = subprocess.check_output(
            ["git", "-C", str(package.ROOT), "ls-files", "-z", "--", *contract["COPY_DIRS"]]).decode().split("\0")
        skipped = set(contract["COPY_SKIP_DIRS"])
        left_behind = [name for name in listed
                       if name and not directories(name) & skipped and name not in self.names]
        # ... and the workstation-only script of the service investigation tool with its sample call list.
        self.assertEqual(sorted(name for name in left_behind if not name.endswith((".md", "/.gitignore"))),
                         SERVICE_TOOL_KEPT_OUT)

    def test_package__real_release_ships_no_test_fixture_guide_or_workstation_tooling(self):
        shipped = sorted(name for name in self.names if name.startswith(AIDEPLOY))
        self.assertEqual([name for name in shipped if directories(name) & {"tests", "__pycache__", "build", "state"}], [])
        self.assertEqual([name for name in shipped
                          if not name.endswith((".py", ".yaml", ".guard", "requirements-build.txt"))], [])
        self.assertEqual([name for name in self.names if "fixtures_aideploy" in name or "test_aideploy" in name], [])
        self.assertNotIn("ai-agent/AI_STACK_DEPLOYER_ko.md", self.names)
        tool = sorted(name for name in self.names if name.startswith(WORKSTATION_ONLY))
        self.assertEqual(tool, sorted(SERVICE_TOOL_FILES))
        self.assertEqual([name for name in tool if directories(name) & {"tests", "__pycache__", "build", ".venv"}], [])
        for name in SERVICE_TOOL_KEPT_OUT + [WORKSTATION_ONLY + "README.md"]:
            self.assertNotIn(name, self.names)

    def test_package__packaged_ui_bundle_calls_the_deploy_api(self):
        self.assertTrue(
            bundle_names(self.archive),
            "The packaged UI does not contain /api/ai-deploy/: rebuild it first "
            "(cd ai-agent/console/web && npm ci && npm run build)")

    def test_package__extracted_release_answers_jobs_without_aws_or_state(self):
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
            # Any boto3 service call fails before it can reach AWS.
            stub = base / "offline"
            stub.mkdir()
            (stub / "sitecustomize.py").write_text(
                "import boto3\n"
                "def denied(*args, **kwargs): raise AssertionError('AWS calls are disabled in the package test')\n"
                "boto3.Session.client = denied\nboto3.Session.resource = denied\n")
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AWS_", "CONSOLE_", "WEB_CONFIG_", "AIOPS_", "DBOPS_", "PYTHONPATH"))}
            env.update(AWS_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true", PYTHONPATH=str(stub),
                       PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
            state = base / "state"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            console_argv = [sys.executable, str(root / "unified-console/run.py"), "--skip-agent", "--port", str(port),
                            "--state-dir", str(state)]
            process = _popen(
                console_argv, cwd=root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            lines, seen = queue.Queue(), []

            def drain():
                for line in process.stdout:
                    lines.put(line)

            worker = threading.Thread(target=drain, daemon=True)
            worker.start()
            token = None

            def request(path):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                try:
                    conn.request("GET", path, headers={"X-Console-Token": token})
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            try:
                until = time.monotonic() + 30
                while token is None and time.monotonic() < until and process.poll() is None:
                    try:
                        line = lines.get(timeout=.2)
                    except queue.Empty:
                        continue
                    seen.append(line)
                    match = re.search(r"#token=([A-Za-z0-9_-]+)", line)
                    if match:
                        token = match.group(1)
                started = "".join(seen)
                self.assertIsNotNone(token, "Extracted unified console failed to start: " + started[-800:])
                # A failed load prints this line and leaves the routes out.
                self.assertNotIn("AI stack deployment screen unavailable", started)
                status, body = request("/api/ai-deploy/jobs")
                self.assertEqual(status, 200, body.decode("utf-8", "replace")[:400])
                self.assertEqual(json.loads(body), {"jobs": []})
                # A path the screen does not know is still answered by the screen, not by the AI backend's 503.
                status, body = request("/api/ai-deploy/no-such-route")
                self.assertEqual(status, 404, body.decode("utf-8", "replace")[:400])
                # The rest of the console is as before: no AI backend with --skip-agent.
                status, body = request("/api/fleet")
                self.assertEqual(status, 503, body.decode("utf-8", "replace")[:400])
                status, body = request("/api/config")
                self.assertEqual(status, 200, body.decode("utf-8", "replace")[:400])
                # Start-up and read-only requests create nothing for this screen.
                self.assertEqual(sorted(str(path.relative_to(state)) for path in state.rglob("*")
                                        if "ai-deploy" in path.name), [])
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
