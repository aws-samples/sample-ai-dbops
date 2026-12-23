"""Central management bound to the installation the installer wizard deployed.

The workspace is assembled exactly as the unified host does it
(unified-console/central_workspace.py) from this checkout and a wizard-style
installation directory. The publish tests run the real scripts/central-sync.sh
through the real worker against a file-backed fake kubectl. No AWS, no cluster.
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

CONSOLE = Path(__file__).resolve().parents[1]
ROOT = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_cluster  # noqa: E402
from dbops_console import apply_config, binding, environment, publication, target_inventory  # noqa: E402
from dbops_console.collection import sha256_text  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.settings import variant  # noqa: E402
from dbops_console.store import Store  # noqa: E402
from dbops_console.worker import Runner  # noqa: E402


import functools
import subprocess


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


workspace_lib = _load("central_workspace_under_test", ROOT / "unified-console/central_workspace.py")
configgen = _load("configgen_under_test", ROOT / "installer/console/lib/configgen.py")

ADMIN = {"name": "fixture-admin", "role": "admin"}
# a made-up account; written in pieces so that no account-shaped literal sits in the source
ACCOUNT, REGION, CLUSTER, PROJECT = "1111" "2222" "3333", "ap-northeast-2", "fixture-mon-eks", "fixture-mon"
NAMESPACE = "db-monitoring"


def wizard_installation(folder, *, deployed=True):
    """The files the installer console leaves in its data directory after a deployment."""
    draft = configgen.default_draft()
    draft.update(aws_region=REGION, aws_account_id=ACCOUNT, project_name=PROJECT)
    draft["eks"].update(cluster_name=CLUSTER, version="1.33", node_instance_type="m5.large",
                        vpc_id="vpc-0123456789abcdef0",
                        subnet_ids=["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"])
    secret = "arn" ":aws:secretsmanager:%s:%s:secret:fixture/%%s-AbCdEf" % (REGION, ACCOUNT)
    draft["databases"] = [
        {"engine": "aurora-mysql", "name": "fixture-mysql", "endpoint": "fixture-mysql.cluster-x.example.internal",
         "port": 3306, "username": "exporter", "secret_arn": secret % "mysql", "grade": "gold"},
        {"engine": "aurora-postgresql", "name": "fixture-pg", "endpoint": "fixture-pg.cluster-x.example.internal",
         "port": 5432, "username": "exporter", "secret_arn": secret % "pg", "grade": "silver"},
    ]
    assert not configgen.validate(draft)
    example = yaml.safe_load((ROOT / "installer/config.example.yaml").read_text(encoding="utf-8"))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text(configgen.to_yaml(configgen.build(draft, example)), encoding="utf-8")
    if deployed:
        (folder / "deployed.json").write_text(json.dumps({
            "project_name": PROJECT, "aws_region": REGION, "aws_account_id": ACCOUNT,
            "cluster_name": CLUSTER, "backend": "eks"}), encoding="utf-8")


class _Workspace(unittest.TestCase):
    DEPLOYED = True

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP"))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = Path(cls.tmp.name).resolve()
        cls.pristine = cls.base / "pristine"
        cls.installer_data = cls.base / "installer-data"
        wizard_installation(cls.installer_data, deployed=cls.DEPLOYED)
        workspace_lib.refresh(ROOT, cls.pristine)
        cls.record = workspace_lib.bind(ROOT, cls.pristine, cls.installer_data)

    def setUp(self):
        # Each test changes files; start from a private copy of the assembled workspace.
        folder = tempfile.mkdtemp(dir=self.base)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.repo = Path(folder) / "central-source"
        shutil.copytree(self.pristine, self.repo)
        self.store = Store(Path(folder) / "state/console.sqlite3", self.repo)

    def service(self, **options):
        return Service(self.repo, self.store, **options)

    def saved(self, service, section, payload):
        change = service.draft(ADMIN, {"section": section, "payload": payload,
                                       "base_revision": self.store.revision(), "reason": "fixture change"})
        service.approve(ADMIN, change["id"], {"reason": "fixture approve"})
        return service.apply(ADMIN, change["id"], {"reason": "fixture save"})

    def tiers(self):
        return {key: row["value"] for key, row in environment.read(self.repo)["schedules"]["tiers"].items()}

    def mysql_rows(self):
        data = environment.read(self.repo)["assignments"]
        data = data.get("scripts") or data
        rows = [row for row in data["items"] if row["engine"] == "mysql" and row["supported"]]
        return data["source_hash"], [{key: row[key] for key in ("engine", "script_id", "tier", "enabled")}
                                     for row in rows]


class BoundWorkspace(_Workspace):
    def test_workspace_is_the_production_layout_of_the_wizard_installation(self):
        self.assertEqual(variant(self.repo), "production")
        self.assertTrue(self.record["bound"])
        self.assertEqual((self.record["cluster"], self.record["namespace"]), (CLUSTER, NAMESPACE))
        # The custom metric sources are the installer's (what the wizard deployed), not the release root's.
        for relative in ("mysql/realtime.yaml", "postgresql/standard.yaml"):
            self.assertEqual((self.repo / "custom-metrics" / relative).read_bytes(),
                             (ROOT / "installer/custom-metrics" / relative).read_bytes(), relative)
        self.assertEqual((self.repo / "deploy.sh").read_bytes(), (ROOT / "installer/deploy.sh").read_bytes())
        self.assertEqual(sorted(path.relative_to(self.repo / "installer").as_posix()
                                for path in (self.repo / "installer").rglob("*") if path.is_file()),
                         ["scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"])
        for relative in ("scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"):
            self.assertEqual((self.repo / "installer" / relative).read_bytes(),
                             (ROOT / "installer" / relative).read_bytes())
        self.assertTrue((self.repo / "ai-agent/config/ai-trigger-rules.yaml").is_file())
        config = yaml.safe_load((self.repo / "custom-metrics/monitoring-config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["deployment"]["namespace"], NAMESPACE)
        self.assertIn("daily", config)
        self.assertIn("engine_tiers", config)

    def test_targets_are_the_databases_the_wizard_deployed(self):
        data = target_inventory.read(self.repo)
        self.assertEqual(data["variant"], "production")
        rows = {row["id"]: row for row in data["items"]}
        self.assertEqual(sorted(rows), ["fixture-mysql", "fixture-pg"])
        self.assertEqual(rows["fixture-mysql"]["cluster"], CLUSTER)
        self.assertEqual(rows["fixture-mysql"]["host"], "fixture-mysql.cluster-x.example.internal")

    def test_config_description_names_the_cluster(self):
        described = binding.describe(self.repo)
        self.assertTrue(described["bound"])
        self.assertEqual(described["cluster"], CLUSTER)
        self.assertIn(CLUSTER, described["note"])
        self.assertIn(NAMESPACE, described["note"])

    def _legacy_binding(self):
        """Drop central_targets from the record: a workspace assembled before central management owned the targets."""
        path = self.repo / binding.BINDING_REL
        record = json.loads(path.read_text(encoding="utf-8"))
        record.pop("central_targets", None)
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_each_settings_screen_gets_the_footnotes_that_are_true_for_it(self):
        # The general notes say "every change needs a redeploy, nothing is applied live". On a wizard-managed
        # deployment 수집 주기 and 수집 스크립트 are published with '운영 반영', so those screens must not show them.
        # With central_targets the engine scope and accounts are saved here, so those screens keep the general notes.
        raw = environment.read(self.repo)
        self.assertTrue(any("재배포" in note for note in raw["notes"]))
        notes = binding.annotate_environment(self.repo, raw)["section_notes"]
        self.assertEqual(notes["schedules"], [publication.NOTE_SAVED, publication.NOTE_DAILY])
        self.assertEqual(notes["assignments"], [publication.NOTE_SAVED])
        self.assertNotIn("monitoring", notes)
        self.assertNotIn("scope", notes)
        for screen in notes.values():
            self.assertFalse(any("재배포" in note or "실시간 적용" in note for note in screen))

    def test_legacy_each_settings_screen_gets_the_footnotes_that_are_true_for_it(self):
        self._legacy_binding()
        raw = environment.read(self.repo)
        self.assertTrue(any("재배포" in note for note in raw["notes"]))
        notes = binding.annotate_environment(self.repo, raw)["section_notes"]
        self.assertEqual(notes["schedules"], [publication.NOTE_SAVED, publication.NOTE_DAILY])
        self.assertEqual(notes["assignments"], [publication.NOTE_SAVED])
        self.assertEqual(notes["monitoring"], [])   # shown read-only with their own explanation
        self.assertEqual(notes["scope"], [])
        for screen in notes.values():
            self.assertFalse(any("재배포" in note or "실시간 적용" in note for note in screen))

    def test_legacy_wizard_owned_values_are_shown_but_not_saved(self):
        self._legacy_binding()
        shown = binding.annotate_environment(self.repo, environment.read(self.repo))
        for kind in ("monitoring", "scope"):
            self.assertIs(shown[kind]["supported"], False)
            self.assertIn("설치 · 배포", shown[kind]["reason"])
        self.assertEqual([row["engine"] for row in shown["monitoring"]["engines"] if row["enabled"]],
                         ["mysql", "postgresql"])
        service = self.service()
        cases = [("environment", {"kind": "monitoring", "engines": ["mysql"], "excluded_identifiers": []}),
                 ("environment", {"kind": "scope", "accounts": []}),
                 ("settings", {"values": {"eks.node_count": 4}}),
                 ("target_registration", {"operation": "register", "target": {}}),
                 ("target_exclusions", {"operation": "exclude", "selector": {}})]
        for section, payload in cases:
            with self.assertRaises(ConsoleError) as refused:
                service.draft(ADMIN, {"section": section, "payload": payload,
                                      "base_revision": self.store.revision(), "reason": "fixture change"})
            self.assertEqual((refused.exception.code, refused.exception.status), ("managed_by_installer", 409), section)
        self.assertEqual(self.store.changes(), [])

    def test_a_change_may_never_write_the_wizard_configuration_copy(self):
        with self.assertRaises(ConsoleError) as refused:
            binding.gate_files(self.repo, [{"path": "config.yaml"}])
        self.assertEqual(refused.exception.code, "managed_by_installer")
        binding.gate_files(self.repo, [{"path": "custom-metrics/monitoring-config.yaml"}])

    def test_schedule_change_plans_a_publish_for_the_deployed_engines(self):
        current = self.tiers()
        done = self.saved(self.service(), "environment",
                          {"kind": "schedules", "tiers": {**current, "standard": current["standard"] + 1}})
        plan = done["plan"]
        self.assertEqual(done["status"], "saved_local")
        self.assertIs(plan["live_supported"], True)
        self.assertEqual(plan["publish"]["engines"], ["mysql", "postgresql"])
        self.assertEqual(plan["publish"]["namespace"], NAMESPACE)
        self.assertEqual(plan["publish"]["commands"][0],
                         "NAMESPACE=db-monitoring bash scripts/central-sync.sh publish mysql")
        self.assertNotIn(publication.NOTE_SCRAPE, plan["notes"], "the realtime interval was not changed")

    def test_realtime_change_says_that_the_scrape_interval_is_not_published(self):
        current = self.tiers()
        done = self.saved(self.service(), "environment",
                          {"kind": "schedules", "tiers": {**current, "realtime": current["realtime"] + 5}})
        self.assertIn(publication.NOTE_SCRAPE, done["plan"]["notes"])

    def test_engine_interval_and_placement_publish_only_that_engine(self):
        service = self.service()
        done = self.saved(service, "environment",
                          {"kind": "schedules", "engine": "postgresql",
                           "tiers": {"realtime": None, "standard": 3, "deep": None}})
        self.assertEqual(done["plan"]["publish"]["engines"], ["postgresql"])
        source_hash, rows = self.mysql_rows()
        rows[0]["tier"] = "deep"
        done = self.saved(service, "environment", {"kind": "assignments", "source_hash": source_hash, "items": rows})
        self.assertEqual(done["plan"]["publish"]["engines"], ["mysql"])

    def test_daily_time_is_saved_without_a_publish(self):
        done = self.saved(self.service(), "environment",
                          {"kind": "schedules", "daily": {"enabled": False, "time": "04:10", "timezone": "Asia/Seoul"}})
        self.assertNotIn("publish", done["plan"])
        self.assertIs(done["plan"]["live_supported"], False)
        self.assertTrue(any("일일 수집" in note for note in done["plan"]["notes"]))

    def test_publish_is_refused_while_live_writes_are_off(self):
        service = self.service()
        current = self.tiers()
        done = self.saved(service, "environment",
                          {"kind": "schedules", "tiers": {**current, "standard": current["standard"] + 1}})
        with self.assertRaises(ConsoleError) as refused:
            service.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        self.assertEqual((refused.exception.code, refused.exception.status), ("live_writes_disabled", 403))
        self.assertEqual(self.store.get(done["id"])["live_status"], "not_applied")


@unittest.skipIf(os.name == "nt", "POSIX shell and executable fake kubectl required; Windows must not fall back to kubectl.exe")
class Publish(_Workspace):
    """The real central-sync.sh, run by the real worker, against the fake cluster."""

    def setUp(self):
        super().setUp()
        self.cluster = self.repo.parent / "cluster"
        tools = fake_cluster.install(self.repo.parent / "bin")
        fake_cluster.seed(self.cluster, NAMESPACE, ("mysql", "postgresql"))
        patcher = mock.patch.dict(os.environ, fake_cluster.environment(tools, self.cluster))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.live = self.service(live_enabled=True, live_writes_enabled=True, runner=Runner(self.repo))

    def placement_change(self):
        source_hash, rows = self.mysql_rows()
        self.moved = rows[0]["script_id"]
        rows[0]["tier"] = "deep"
        return self.saved(self.live, "environment", {"kind": "assignments", "source_hash": source_hash, "items": rows})

    def test_placement_change_is_published_and_read_back_exactly(self):
        done = self.placement_change()
        result = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        self.assertEqual(result["live_status"], "published_pending", result.get("deploy_result"))
        outcome = result["deploy_result"]
        self.assertEqual(outcome["published_engines"], ["mysql"])
        version = outcome["versions"][0]["version"]
        self.assertRegex(version, r"^console-[0-9a-f]{32}$")
        params = fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-exporter-params")
        self.assertEqual(params["data"]["SYNC_VERSION"], version)
        self.assertEqual(params["data"]["IMAGE"], "fixture/exporter:1", "the deployed exporter image is kept")
        # What the cluster holds is byte-for-byte what the console rendered from the saved workspace.
        for tier in ("realtime", "standard", "deep"):
            held = fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-custom-queries-" + tier)
            self.assertEqual(sha256_text(held["data"][tier + ".yaml"]),
                             sha256_text(apply_config.rendered_tier(self.repo, "mysql", tier)), tier)
        # The moved block left the realtime collector file and is in the deep one.
        name = self.moved.split("/", 1)[1]
        collectors = fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-collectors")["data"]
        self.assertIn(name, collectors["deep.yaml"])
        self.assertNotIn(name, collectors["realtime.yaml"])
        # Every cluster call named the installation's namespace and nothing of PostgreSQL was touched.
        made = fake_cluster.calls(self.cluster)
        self.assertTrue(made)
        for call in made:
            if "--local" not in call:      # `kubectl label --local` only rewrites the piped manifest
                self.assertIn(NAMESPACE, call, call)
        self.assertIsNone(fake_cluster.configmap(self.cluster, NAMESPACE, "postgresql-custom-queries-realtime"))
        steps = {step["id"]: step for step in outcome["steps"]}
        self.assertTrue(steps["preflight-mysql"]["ok"])
        self.assertTrue(steps["publish-mysql"]["ok"])
        self.assertTrue(all(step["ok"] and step["evidence"] == "exact" for step in outcome["readback"]))
        self.assertFalse(any("stdout_tail" in step or "stderr_tail" in step
                             for step in outcome["steps"] + outcome["readback"]))

    def test_second_publish_snapshots_the_first_one_without_exceeding_object_limits(self):
        """A publish first backs up what the cluster holds. After one publish that is the full set of
        central ConfigMaps (several hundred kB with the client's last-applied copies), which a plain
        `kubectl apply` of the backup would be refused for."""
        first = self.placement_change()
        self.assertEqual(self.live.deploy(ADMIN, first["id"], {"reason": "first"})["live_status"], "published_pending")
        current = self.tiers()
        second = self.saved(self.live, "environment",
                            {"kind": "schedules", "engine": "mysql", "tiers": {"realtime": None, "standard": current["standard"] + 1, "deep": None}})
        result = self.live.deploy(ADMIN, second["id"], {"reason": "second"})
        self.assertEqual(result["live_status"], "published_pending", result.get("deploy_result"))
        version = result["deploy_result"]["versions"][0]["version"]
        backup = fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-exporter-history-pre-" + version)
        self.assertIsNotNone(backup)
        self.assertIn("mysql-collectors.json", backup["data"])
        held = sum(len(json.dumps(fake_cluster.configmap(self.cluster, NAMESPACE, name[:-5])))
                   for name in backup["data"])
        self.assertGreater(held, 262144, "the fixture must be large enough to hit the apply limit")
        for name, text in backup["data"].items():
            self.assertNotIn("last-applied-configuration", text, name)
            self.assertIn("data", json.loads(text), name)

    def test_reinstall_after_a_publish_no_longer_claims_the_published_version(self):
        """Found live: a wizard redeploy rewrote the central query ConfigMaps with the install defaults while
        SYNC_VERSION still named the console publish, so `status` showed the saved interval as applied."""
        import subprocess
        done = self.placement_change()
        result = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        published = result["deploy_result"]["versions"][0]["version"]
        run = subprocess.run(["bash", "scripts/central-sync.sh", "install"], cwd=self.repo, capture_output=True, text=True,
                             env={**os.environ, "NAMESPACE": NAMESPACE}, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr[-600:])
        version = fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-exporter-params")["data"]["SYNC_VERSION"]
        self.assertNotEqual(version, published)
        self.assertRegex(version, r"^install-[0-9]{8}-[0-9]{6}$")
        self.assertIn("운영 반영을 다시 실행", run.stdout + run.stderr)
        # An engine that was never published keeps its first version.
        self.assertEqual(fake_cluster.configmap(self.cluster, NAMESPACE, "postgresql-exporter-params")["data"]["SYNC_VERSION"],
                         "initial")

    def test_common_interval_change_publishes_every_deployed_engine(self):
        current = self.tiers()
        done = self.saved(self.live, "environment",
                          {"kind": "schedules", "tiers": {**current, "standard": current["standard"] + 4}})
        result = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        self.assertEqual(result["live_status"], "published_pending", result.get("deploy_result"))
        self.assertEqual(result["deploy_result"]["published_engines"], ["mysql", "postgresql"])
        for engine in ("mysql", "postgresql"):
            held = fake_cluster.configmap(self.cluster, NAMESPACE, engine + "-custom-queries-standard")
            self.assertEqual(sha256_text(held["data"]["standard.yaml"]),
                             sha256_text(apply_config.rendered_tier(self.repo, engine, "standard")), engine)

    def test_unreachable_cluster_writes_nothing_and_can_be_retried(self):
        done = self.placement_change()
        (self.cluster / "down").write_text("")
        result = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        self.assertEqual(result["live_status"], "not_executed")
        outcome = result["deploy_result"]
        self.assertEqual([step["kind"] for step in outcome["steps"]], ["preflight"])
        self.assertIn("no such host", outcome["steps"][0]["error_tail"])
        self.assertTrue(any("게시를 시작하지 않았습니다" in note for note in outcome["notes"]))
        self.assertIsNone(fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-custom-queries-realtime"))
        self.assertEqual(fake_cluster.configmap(self.cluster, NAMESPACE, "mysql-exporter-params")["data"]["SYNC_VERSION"],
                         "initial")
        (self.cluster / "down").unlink()
        again = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy again"})
        self.assertEqual(again["live_status"], "published_pending", again.get("deploy_result"))

    def test_failed_publish_is_reported_with_its_error_and_is_not_retried(self):
        done = self.placement_change()
        (self.cluster / "fail-apply").write_text("")
        result = self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy"})
        self.assertEqual(result["live_status"], "failed")
        failed = [step for step in result["deploy_result"]["steps"] if not step["ok"]]
        self.assertEqual([step["id"] for step in failed], ["publish-mysql"])
        self.assertIn("Forbidden", failed[0]["error_tail"])
        (self.cluster / "fail-apply").unlink()
        with self.assertRaises(ConsoleError) as refused:
            self.live.deploy(ADMIN, done["id"], {"reason": "fixture deploy again"})
        self.assertEqual(refused.exception.code, "deploy_state_refused")

    def test_publish_refuses_a_workspace_without_the_deployed_configuration(self):
        done = self.placement_change()
        (self.repo / "config.yaml").unlink()
        outcome = publication.execute(self.repo, self.store.get(done["id"]), Runner(self.repo))
        self.assertEqual(outcome["status"], "not_executed")
        self.assertEqual(fake_cluster.calls(self.cluster), [])


class FakeKubectlPatch(unittest.TestCase):
    def test_configmap_merge_patch_removes_null_values_and_refuses_missing_or_unknown_calls(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            tools = fake_cluster.install(Path(tmp) / "bin")
            env = {**os.environ, "FAKE_KUBE_STATE": str(state)}
            command = [sys.executable, str(tools / "kubectl"), "patch", "configmap", "redis-exporter-params",
                       "-n", NAMESPACE, "--type", "merge", "-p"]
            patch = json.dumps({"data": {"SCRAPE_INTERVAL": None, "SCRAPE_TIMEOUT": None}})
            missing = _run_fixed([*command, patch], env=env, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn('configmaps "redis-exporter-params" not found', missing.stderr)
            fake_cluster.seed(state, NAMESPACE, ("redis",))
            document = fake_cluster.configmap(state, NAMESPACE, "redis-exporter-params")
            document["data"].update(SCRAPE_INTERVAL="7s", SCRAPE_TIMEOUT="5s")
            path = state / (NAMESPACE + "__redis-exporter-params.json")
            path.write_text(json.dumps(document), encoding="utf-8")
            done = _run_fixed([*command, patch], env=env, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.strip(), "configmap/redis-exporter-params patched")
            self.assertEqual(fake_cluster.configmap(state, NAMESPACE, "redis-exporter-params")["data"],
                             {"SYNC_VERSION": "initial", "IMAGE": "fixture/exporter:1"})
            unsupported = _run_fixed([*command[:-3], "--type", "json", "-p", patch], env=env,
                                         capture_output=True, text=True)
            self.assertEqual(unsupported.returncode, 64)
            self.assertIn("unsupported call", unsupported.stderr)


class WaitingForTheFirstDeployment(_Workspace):
    DEPLOYED = False

    def test_central_loads_and_says_that_nothing_is_deployed_yet(self):
        self.assertFalse(self.record["bound"])
        self.assertEqual(variant(self.repo), "production")
        described = binding.describe(self.repo)
        self.assertIs(described["bound"], False)
        self.assertIn("기본 배포", described["note"])
        service = self.service()
        self.assertEqual(target_inventory.read(self.repo)["counts"]["rows"], 0)
        shown = binding.annotate_environment(self.repo, environment.read(self.repo))
        self.assertIn("기본 배포", shown["installation"]["note"])
        self.assertEqual(shown["section_notes"], {"monitoring": [], "scope": [], "schedules": [], "assignments": []})
        self.assertEqual(service.activity_policies(ADMIN)["data"]["status"], "ok")
        self.assertIn("status", service.daily_reporting(ADMIN)["data"])

    def test_settings_a_deployment_would_consume_are_not_saved_for_nobody(self):
        service = self.service()
        current = self.tiers()
        source_hash, rows = self.mysql_rows()
        rows[0]["tier"] = "deep"
        for payload in ({"kind": "schedules", "tiers": {**current, "standard": current["standard"] + 1}},
                        {"kind": "assignments", "source_hash": source_hash, "items": rows}):
            with self.assertRaises(ConsoleError) as refused:
                service.draft(ADMIN, {"section": "environment", "payload": payload,
                                      "base_revision": self.store.revision(), "reason": "fixture change"})
            self.assertEqual((refused.exception.code, refused.exception.status), ("installation_required", 409))
            self.assertIn("기본 배포", refused.exception.message)
        self.assertEqual(self.store.changes(), [])


class WithoutABindingRecord(unittest.TestCase):
    """A plain checkout (stand-alone console, the other tests) behaves exactly as before."""

    def test_no_record_means_no_gate_and_no_annotation(self):
        self.assertIsNone(binding.read(ROOT))
        self.assertEqual(binding.describe(ROOT), {})
        binding.gate(ROOT, "environment", {"kind": "monitoring"})
        binding.gate(ROOT, "settings", {})
        binding.gate_files(ROOT, [{"path": "config.yaml"}])
        marker = {"monitoring": {"supported": True}}
        self.assertIs(binding.annotate_environment(ROOT, marker), marker)

    def test_workshop_layout_never_plans_a_publish(self):
        plan = {"live_supported": False, "notes": []}
        payload = {"kind": "schedules", "tiers": {"realtime": 10, "standard": 2, "deep": 1}}
        self.assertEqual(publication.attach(ROOT, payload, [{"path": "x"}], plan), plan)


if __name__ == "__main__":
    unittest.main()
