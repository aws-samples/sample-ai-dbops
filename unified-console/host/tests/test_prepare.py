"""Execute bootstrap against a temporary filesystem; AWS/services are mocked."""
import importlib.util
import json
import os
from pathlib import Path
import runpy
import stat
import tempfile
import types
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("host_prepare_tested", HOST / "prepare.py")
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)
FIXTURE_ORIGIN_ARN = "fixture-origin"


class Client:
    class exceptions:
        class ParameterNotFound(Exception):
            pass

    def get_parameter(self, **kwargs):
        return {"Parameter": {"Value": json.dumps({
            "account_id": "123456789012", "public_host": "fixture.cloudfront.net",
            "origin_secret_arn": FIXTURE_ORIGIN_ARN, "central_options": [],
        })}}

    def get_caller_identity(self):
        return {"Account": "123456789012"}

    def get_secret_value(self, **kwargs):
        return {"SecretString": "A" * 48}


class PrepareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.state = self.base / "app", self.base / "state"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config/management.example.yaml").write_text("automatic_analysis:\n  enabled: false\n")
        (self.root / "custom-metrics").mkdir()
        (self.root / "custom-metrics/monitoring-config.yaml").write_text("interval: 60\n")
        (self.root / "installer").mkdir()
        self.configs, self.calls = {}, []
        self.owner = types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())

    def configured(self, *, use_local_config=False, client=None, zip_available=True):
        original = prepare.private_file

        def write(path, content, owner=None):
            if str(path).startswith("/etc/"):
                self.configs[str(path)] = content
            else:
                original(path, content, owner)

        session = types.SimpleNamespace(client=lambda *a, **kw: client or Client())
        with patch.object(prepare, "ROOT", self.root), patch.object(prepare, "STATE", self.state), \
                patch.object(prepare, "run", lambda *a: self.calls.append(a)), \
                patch.object(prepare, "private_file", write), \
                patch.object(prepare.boto3, "Session", lambda **kw: session), \
                patch.object(prepare.pwd, "getpwnam", lambda name: self.owner), \
                patch.object(prepare.shutil, "which", return_value="/usr/bin/zip" if zip_available else None), \
                patch.object(prepare.os, "chown"), patch.object(prepare.shutil, "chown"):
            prepare.configure("us-east-1", "fixture", "fixture-infra", use_local_config=use_local_config)

    def test_client_install_runs_before_service_restarts_on_first_and_existing_hosts(self):
        self.configured()
        install = (prepare.PYTHON, str(self.root / "unified-console/host/install-mysql-client.py"),
                   "--app", str(self.root))
        self.assertEqual(self.calls.count(install), 1)
        self.assertLess(self.calls.index(install),
                        self.calls.index(("systemctl", "restart", "nginx", "docker", "dbops-unified")))
        self.calls.clear()
        self.configured(use_local_config=True)
        self.assertEqual(self.calls.count(install), 0)

    def test_failed_client_install_does_not_start_services(self):
        def fail(*args):
            self.calls.append(args)
            if args[1:2] == (str(self.root / "unified-console/host/install-mysql-client.py"),):
                raise RuntimeError("pinned client install failed")
        with patch.object(prepare, "run", fail), patch.object(prepare, "ROOT", self.root), \
                patch.object(prepare, "STATE", self.state), \
                patch.object(prepare.boto3, "Session", lambda **kw: types.SimpleNamespace(
                    client=lambda *a, **kw: Client())), \
                patch.object(prepare.pwd, "getpwnam", lambda name: self.owner):
            with self.assertRaisesRegex(RuntimeError, "pinned client install failed"):
                prepare.configure("us-east-1", "fixture", "fixture-infra")
        self.assertFalse(any(call[:2] == ("systemctl", "restart") for call in self.calls))

    def test_missing_zip_is_installed_before_services_start(self):
        self.configured(zip_available=False)
        self.assertEqual(self.calls.count(("dnf", "install", "-y", "zip")), 1)
        self.assertLess(self.calls.index(("dnf", "install", "-y", "zip")),
                        self.calls.index(("systemctl", "restart", "nginx", "docker", "dbops-unified")))

    def test_existing_zip_is_not_reinstalled(self):
        self.configured()
        self.assertFalse(any(call[0] == "dnf" for call in self.calls))

    def test_new_stack_prefills_actual_network_and_keeps_edited_draft(self):
        configgen = self.root / "installer/console/lib/configgen.py"
        configgen.parent.mkdir(parents=True)
        configgen.write_text((HOST.parents[1] / "installer/console/lib/configgen.py").read_text())

        class NetworkClient(Client):
            def get_parameter(self, **kwargs):
                result = super().get_parameter(**kwargs)
                cfg = json.loads(result["Parameter"]["Value"])
                cfg.update(vpc_id="vpc-0123456789abcdef0",
                           private_subnet_ids=["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"])
                return {"Parameter": {"Value": json.dumps(cfg)}}

        self.configured(client=NetworkClient())
        path = self.state / "modules/installer/draft.json"
        value = json.loads(path.read_text())
        self.assertEqual(value["aws_account_id"], "123456789012")
        self.assertEqual(value["aws_region"], "us-east-1")
        self.assertEqual(value["eks"]["vpc_id"], "vpc-0123456789abcdef0")
        self.assertEqual(len(value["eks"]["subnet_ids"]), 2)
        self.assertEqual(value["databases"], [])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        value["project_name"] = "my-saved-project"
        path.write_text(json.dumps(value))
        self.configured(client=NetworkClient())
        self.assertEqual(json.loads(path.read_text())["project_name"], "my-saved-project")

    def test_existing_deployment_without_seed_network_is_unchanged(self):
        self.configured()
        self.assertFalse((self.state / "modules/installer/draft.json").exists())

    def test_local_snapshot_does_not_fetch_failed_ssm_configuration(self):
        self.configured()
        old = (self.state / "host.json").read_bytes()

        class FailedNewSettings(Client):
            def get_parameter(self, **kwargs):
                raise AssertionError("Rollback must not read the new SSM settings")

        self.configured(use_local_config=True, client=FailedNewSettings())
        self.assertEqual((self.state / "host.json").read_bytes(), old)
        self.assertIn("Host fixture.cloudfront.net", self.configs["/etc/nginx/conf.d/unified-console.conf"])

    def test_custom_domain_is_the_public_host_and_unsafe_names_are_refused(self):
        def client_for(host):
            class Domain(Client):
                def get_parameter(self, **kwargs):
                    value = json.loads(super().get_parameter()["Parameter"]["Value"])
                    return {"Parameter": {"Value": json.dumps({**value, "public_host": host})}}
            return Domain()

        self.configured(client=client_for("console.example.com"))
        nginx = self.configs["/etc/nginx/conf.d/unified-console.conf"]
        self.assertEqual(nginx.count("proxy_set_header Host console.example.com;"), 2)
        for host in ("console.example.com;", "evil.example.com\n", "Console.example.com", "a..example.com",
                     "*.example.com", "example", "", 7):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "Invalid public host"):
                self.configured(client=client_for(host))

    def test_api_key_and_origin_secret_never_reach_the_application(self):
        self.configured()
        nginx = self.configs["/etc/nginx/conf.d/unified-console.conf"]
        application = nginx.split("location / {", 1)[1]
        self.assertIn('if ($http_x_dbops_origin != "' + "A" * 48 + '") { return 403; }', application)
        self.assertIn('proxy_set_header X-DBOps-Origin "";', application)
        self.assertIn('proxy_set_header X-Api-Key "";', application)

    def test_local_snapshot_rejects_other_installation_and_symlink(self):
        self.configured()
        path = self.state / "host.json"
        cfg = json.loads(path.read_text())
        cfg["env_name"] = "other-installation"
        path.write_text(json.dumps(cfg))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.configured(use_local_config=True)
        saved = self.state / "other.json"
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises(OSError):
            self.configured(use_local_config=True)

    def test_restoring_without_metrics_stops_forwarder_enabled_by_failed_release(self):
        self.configured()
        unit = self.base / "dbops-metrics-forward.service"
        unit.write_text("failed release metrics source")
        with patch.object(prepare, "METRICS_UNIT", unit):
            self.configured(use_local_config=True)
        self.assertIn(("systemctl", "disable", "--now", "dbops-metrics-forward"), self.calls)

    def test_metrics_reconfigure_restarts_forwarder_with_current_arguments(self):
        class MetricsClient(Client):
            def get_parameter(self, **kwargs):
                result = super().get_parameter(**kwargs)
                cfg = json.loads(result["Parameter"]["Value"])
                cfg["metrics_source"] = {
                    "cluster": "fixture-cluster", "namespace": "db-monitoring",
                    "service": "prometheus", "local_port": 19090, "service_port": 9090,
                }
                return {"Parameter": {"Value": json.dumps(cfg)}}

            def describe_cluster(self, **kwargs):
                return {"cluster": {"name": "fixture-cluster", "endpoint": "https://eks.invalid",
                                    "certificateAuthority": {"data": "fixture-ca"}}}

        self.configured(client=MetricsClient())
        self.assertIn(("systemctl", "enable", "dbops-metrics-forward"), self.calls)
        self.assertIn(("systemctl", "restart", "dbops-metrics-forward"), self.calls)

    def test_private_file_replaces_contents_and_keeps_owner_only_mode(self):
        target = self.base / "private.json"
        prepare.private_file(target, "first")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        prepare.private_file(target, "second")
        self.assertEqual(target.read_text(), "second")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertFalse(target.with_name(target.name + ".new").exists())

    def test_configure_twice_preserves_central_sources_and_generated_state(self):
        self.configured()
        # The central workspace belongs to the service (central_workspace.py assembles it at start);
        # configuring the host neither creates it nor touches what the console saved there.
        source = self.state / "central-source"
        self.assertFalse(source.exists())
        setting = source / "custom-metrics/monitoring-config.yaml"
        setting.parent.mkdir(parents=True)
        setting.write_text("interval: 42\n")
        state_file = self.state / "installer-generated/fixture.json"
        state_file.write_text('{"keep":true}')
        self.configured()
        self.assertEqual(setting.read_text(), "interval: 42\n")
        self.assertEqual(sorted(path.name for path in source.iterdir()), ["custom-metrics"])
        self.assertEqual(state_file.read_text(), '{"keep":true}')
        self.assertEqual((self.root / "installer/.generated").resolve(), self.state / "installer-generated")
        self.assertEqual((self.root / ".generated").resolve(), self.state / "generated")
        nginx = self.configs["/etc/nginx/conf.d/unified-console.conf"]
        self.assertIn("rewrite ^/console$ / break;", nginx)
        self.assertIn("rewrite ^/console/(.*)$ /$1 break;", nginx)
        self.assertIn("proxy_set_header Host fixture.cloudfront.net;", nginx)
        self.assertIn("systemctl", self.calls[-1])

    def test_existing_generated_directory_is_preserved_and_refused(self):
        (self.root / "installer/.generated").mkdir()
        marker = self.root / "installer/.generated/keep.txt"
        marker.write_text("keep")
        with self.assertRaisesRegex(RuntimeError, "Refusing to replace"):
            self.configured()
        self.assertEqual(marker.read_text(), "keep")
        self.assertFalse(any(call[:2] == ("systemctl", "restart") for call in self.calls))

    def test_runtime_uses_persistent_source_and_state_paths(self):
        self.state.mkdir()
        (self.state / "host.json").write_text(json.dumps({
            "region": "us-east-1", "env_name": "fixture", "infra_prefix": "infra",
            "parameter": "/fixture/console-web/config",
            # written by an earlier release: the lab switch is ignored now
            "lab_enabled": True, "eks_cluster_name": "fixture-eks",
        }))
        real_path, commands = Path, []

        def mapped(value):
            return self.state if str(value) == "/var/lib/dbops-unified" else real_path(value)

        def execute(binary, args):
            commands.append((binary, args))
            raise RuntimeError("intercepted exec")

        with patch("pathlib.Path", mapped), patch("os.execv", execute), patch.dict(os.environ):
            with self.assertRaisesRegex(RuntimeError, "intercepted exec"):
                runpy.run_path(str(HOST / "runtime-start.py"), run_name="__main__")
        args = commands[0][1]
        self.assertEqual(args[args.index("--central-repo") + 1], str(self.state / "central-source"))
        self.assertIn("--central-bind-installer", args)
        self.assertNotIn("--metrics-source", args)
        self.assertNotIn("--enable-lab", args)
        self.assertNotIn("DBOPS_EKS_CLUSTER", os.environ)
        self.assertNotIn("--trigger-metrics-url", args)

    def test_runtime_tells_the_launcher_about_the_stack_managed_forward(self):
        source = {"cluster": "fixture-cluster", "namespace": "db-monitoring", "service": "prometheus-server",
                  "local_port": 19090, "service_port": 80}
        self.state.mkdir()
        (self.state / "host.json").write_text(json.dumps({
            "region": "us-east-1", "env_name": "fixture", "infra_prefix": "infra",
            "parameter": "/fixture/console-web/config", "lab_enabled": False, "metrics_source": source,
        }))
        real_path, commands = Path, []

        def mapped(value):
            return self.state if str(value) == "/var/lib/dbops-unified" else real_path(value)

        def execute(binary, args):
            commands.append((binary, args))
            raise RuntimeError("intercepted exec")

        with patch("pathlib.Path", mapped), patch("os.execv", execute), patch.dict(os.environ):
            with self.assertRaisesRegex(RuntimeError, "intercepted exec"):
                runpy.run_path(str(HOST / "runtime-start.py"), run_name="__main__")
        args = commands[0][1]
        self.assertEqual(json.loads(args[args.index("--metrics-source") + 1]), source)
        self.assertEqual(args[args.index("--state-dir") + 1], str(self.state / "modules"))

    def test_runtime_hands_the_metrics_forward_and_account_to_the_threshold_trigger(self):
        self.state.mkdir()
        (self.state / "host.json").write_text(json.dumps({
            "region": "us-east-1", "env_name": "fixture", "infra_prefix": "infra", "account_id": "123456789012",
            "parameter": "/fixture/console-web/config", "lab_enabled": False,
            "metrics_source": {"cluster": "eks", "namespace": "db-monitoring", "service": "prometheus-server",
                               "service_port": 80, "local_port": 19090},
        }))
        real_path, commands, seen = Path, [], {}

        def mapped(value):
            return self.state if str(value) == "/var/lib/dbops-unified" else real_path(value)

        def execute(binary, args):
            commands.append((binary, args))
            seen["account"] = os.environ.get("DBOPS_ACCOUNT_ID")
            raise RuntimeError("intercepted exec")

        with patch("pathlib.Path", mapped), patch("os.execv", execute), patch.dict(os.environ):
            with self.assertRaisesRegex(RuntimeError, "intercepted exec"):
                runpy.run_path(str(HOST / "runtime-start.py"), run_name="__main__")
        args = commands[0][1]
        self.assertEqual(args[args.index("--trigger-metrics-url") + 1], "http://127.0.0.1:19090")
        self.assertEqual(seen["account"], "123456789012")


if __name__ == "__main__":
    unittest.main()
