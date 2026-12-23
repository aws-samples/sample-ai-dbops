"""번들 → 실제 콘솔 통합 테스트(네트워크·AWS 호출 없음).

설치기가 이미지에 넣는 파일 목록만으로 콘솔이 동작해야 한다. 파일 하나가 빠지면
파드는 뜨고 UI 만 깨지므로, 여기서 materialize 한 번들을 그대로 repo 로 써서
Service.state / targets / settings / diagnosis_state 를 호출한다.
"""
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support

from dbops_management import bundle as bundle_module, render

SOURCE = support.SOURCE
ADMIN = {"name": "admin", "role": "admin"}


def load_console_package(repo):
    """materialize 된 번들의 dbops_console 패키지를 import 한다(설치 환경과 같은 배치)."""
    package_root = repo / "central-console"
    if str(package_root) not in sys.path:
        sys.path.insert(0, str(package_root))
    for name in [key for key in list(sys.modules) if key.startswith("dbops_console")]:
        del sys.modules[name]
    return importlib.import_module("dbops_console.service"), importlib.import_module("dbops_console.store")


@unittest.skipUnless((SOURCE / "central-console" / "console.py").is_file()
                     and (SOURCE / bundle_module.HEALTH_REL).is_file(),
                     "콘솔 소스 또는 platform_health.py 가 스테이징되지 않음")
class BundleRunsConsole(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix="dbops-bundle-"))
        cls.bundle = bundle_module.collect(SOURCE, support.EDITION, require_diagnosis=True)
        cls.repo = bundle_module.materialize(cls.bundle, cls.work)
        cls.config = support.config()
        cls.state_dir = cls.work / "state"
        cls.state_dir.mkdir(parents=True, exist_ok=True)
        (cls.state_dir / "diagnosis.json").write_text(render.diagnosis_json(cls.config), encoding="utf-8")
        service_module, store_module = load_console_package(cls.repo)
        cls.service_module = service_module
        cls.store = store_module.Store(cls.state_dir / "console.sqlite3", cls.repo)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def build(self, with_diagnosis=True, live=True):
        backend = None
        if with_diagnosis:
            diagnosis = importlib.import_module("dbops_console.diagnosis")
            backend = diagnosis.DiagnosisService(render.diagnosis_document(self.config))
        return self.service_module.Service(self.repo, self.store, diagnosis_backend=backend, live_enabled=live)

    def test_bundle_contains_backend_and_web_assets(self):
        for required in (bundle_module.DIAGNOSIS_REL, "central-console/console.py",
                         "central-console/web/app.js", "ai-agent/tools/execution_journal.py",
                         "ai-agent/security/console_policy.py", "ai-agent/security/human_only_guard.py",
                         "custom-metrics/monitoring-config.yaml"):
            with self.subTest(required=required):
                self.assertTrue(self.bundle.has(required), required)

    def test_state_sections_render(self):
        state = self.build().state(ADMIN)
        self.assertEqual(state["project"]["variant"], support.EDITION)
        for section in ("intervals", "scripts", "settings", "targets", "policies", "connections"):
            self.assertIn(section, state["sections"])
        self.assertTrue(state["sections"]["settings"])
        self.assertIn("targets", state["capabilities"])

    def test_diagnosis_state_configured_only_with_backend_and_live(self):
        self.assertTrue(self.build().diagnosis_state(ADMIN)["configured"])
        self.assertFalse(self.build(with_diagnosis=False).diagnosis_state(ADMIN)["configured"])
        # --enable-live 없이는 진단이 구성된 것으로 보고되지 않는다(server.py 계약과 동일)
        self.assertFalse(self.build(live=False).diagnosis_state(ADMIN)["configured"])

    def test_diagnosis_targets_match_installed_config(self):
        targets = self.build().diagnosis_state(ADMIN)["targets"]
        self.assertEqual([item["id"] for item in targets], ["workshop-pg"])
        self.assertEqual(targets[0]["source"], "amp")
        self.assertTrue(targets[0]["catalog_metric_ids"])

    def test_execution_history_unavailable_without_reader(self):
        state = self.build().state(ADMIN)
        self.assertIn("executions", state)
        self.assertEqual(state["executions"]["approvals_endpoint"], "/api/execution-approvals")


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless((support.INSTALL_ROOT / "unified-console/central_workspace.py").is_file()
                     and (SOURCE / "installer/scripts/lib/dbops_cloudwatch_scope.py").is_file(),
                     "통합 릴리스와 scope helper가 스테이징되지 않음")
class CloudWatchPublicationBundle(unittest.TestCase):
    def setUp(self):
        self.saved_path = list(sys.path)
        self.saved_modules = {name: module for name, module in sys.modules.items() if name.startswith("dbops_console")}

    def tearDown(self):
        sys.path[:] = self.saved_path
        for name in [key for key in sys.modules if key.startswith("dbops_console")]:
            del sys.modules[name]
        sys.modules.update(self.saved_modules)

    def test_real_workshop_and_production_workspace_bundle_sync_and_attach(self):
        workspace = load_file("scope_bundle_workspace", support.INSTALL_ROOT / "unified-console/central_workspace.py")
        bootstrap = load_file("scope_bundle_bootstrap", support.IMAGE_DIR / "bootstrap.py")
        scope_rel = "installer/scripts/lib/dbops_cloudwatch_scope.py"
        for edition in ("workshop", "production"):
            with self.subTest(edition=edition), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                source = SOURCE
                if edition == "production":
                    source = base / "production"
                    for relative, content in workspace.release_view(SOURCE).items():
                        path = source / relative
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(content)
                    config = {"project_name": "fixture", "aws_region": "ap-northeast-2",
                              "aws_account_id": "111122223333", "eks": {"cluster_name": "fixture-eks"}}
                    (source / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
                context = base / "context"
                context.mkdir()
                bundle = bundle_module.collect(source, edition, require_diagnosis=True)
                repo = bundle_module.materialize(bundle, context)
                self.assertEqual((repo / scope_rel).read_bytes(), (SOURCE / scope_rel).read_bytes())
                self.assertEqual([name for name in bundle.paths() if name.startswith("installer/")], [scope_rel])
                synced = base / "synced"
                with patch.dict("os.environ", {"DBOPS_IMAGE_BUNDLE": str(repo)}):
                    self.assertEqual(bootstrap.sync_repo(SimpleNamespace(repo=str(synced), manifest=None)), 0)
                self.assertEqual((synced / scope_rel).read_bytes(), (SOURCE / scope_rel).read_bytes())
                load_console_package(synced)
                adapter = importlib.import_module("dbops_console.exclusion_publication")
                publication = adapter._library(synced)
                self.assertEqual(Path(publication.cloudwatch_scope.__file__), synced / scope_rel)
                files = [{"path": publication.exclusions.OVERLAY_RELPATH,
                          "after_text": "schema: dbops-target-exclusions/1\nexclusions: []\n"}]
                offline = publication.PublicationError("offline_kube_binding_unavailable")
                with patch.object(adapter, "_library", return_value=publication), \
                        patch.object(publication, "kube_binding", side_effect=offline) as kube:
                    plan = adapter.attach(synced, {"operation": "exclude"}, files, {"notes": []})
                self.assertEqual(kube.call_count, 1 if edition == "production" else 0)
                if edition == "production":
                    self.assertIs(plan["live_supported"], False)
                    self.assertIs(plan["requires_redeploy"], True)
                else:
                    self.assertEqual(plan, {"notes": []})


if __name__ == "__main__":
    unittest.main()
