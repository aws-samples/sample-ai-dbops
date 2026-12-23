"""설치 빌드 자산과 render→status 실제 형식 회귀. 외부 명령은 모두 mock."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import support
from dbops_management import deploy, render
from dbops_management.errors import DeployError
from dbops_management.status import Status, OK, NOT_READY, INCOMPLETE
from test_render_manifests import FakeBundle

FAKE_INIT_PW = "Changed-test-password-123"
ASSETS = ("Dockerfile", "entrypoint.sh", "requirements.txt", ".dockerignore", "bootstrap.py")


class EditionIsolation(unittest.TestCase):
    def test_installed_tree_does_not_select_sibling_edition(self):
        self.assertEqual(support.SOURCE, support.INSTALL_ROOT)
        expected = "production" if (support.INSTALL_ROOT / "config.yaml").is_file() else "workshop"
        self.assertEqual(support.EDITION, expected)
        self.assertEqual(support.config()["edition"], expected)


class AdminSecretReuse(unittest.TestCase):
    def test_existing_admin_secret_is_not_described_as_password_reset(self):
        import bootstrap
        import contextlib
        import io
        import os
        import sqlite3
        from types import SimpleNamespace

        source = (support.LIB_ROOT / "dbops_management" / "deploy.py").read_text(encoding="utf-8")
        self.assertNotIn("비밀번호를 바꾸려면 Secret 을 삭제한 뒤 다시 실행하세요", source)
        self.assertIn("Secret 을 지워도 비밀번호가 바뀌지 않습니다", source)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "console.sqlite3"
            with contextlib.closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE users (name TEXT, role TEXT, password_hash TEXT)")
                con.execute("INSERT INTO users VALUES (?,?,?)", ("admin", "admin", "existing-hash"))
                con.commit()
            with patch.dict(os.environ, {"DBOPS_CONSOLE_INIT_PASSWORD": FAKE_INIT_PW}), \
                 patch.object(bootstrap.subprocess, "run") as subprocess_run, contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(bootstrap.init_admin(SimpleNamespace(state_dir=tmp)), 0)
            subprocess_run.assert_not_called()
            self.assertEqual(json.loads(output.getvalue())["result"], "skipped_existing_admin")
            with contextlib.closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute("SELECT password_hash FROM users WHERE role=?", ("admin",)).fetchone()[0], "existing-hash")


class BuildContext(unittest.TestCase):
    def run_build(self, asset_dir, out):
        with patch.object(deploy, "IMAGE_DIR", asset_dir), \
             patch.object(deploy.image_module, "preflight") as preflight, \
             patch.object(deploy.bundle_module, "materialize") as materialize, \
             patch.object(deploy.image_module, "ensure_repository", return_value=("example/repo", False)) as ensure, \
             patch.object(deploy.image_module, "build") as build, \
             patch.object(deploy.image_module, "login") as login, \
             patch.object(deploy.image_module, "push", return_value="example/repo@sha256:" + "a" * 64) as push:
            bundle = FakeBundle()
            result = deploy.do_build_image(object(), support.config(), bundle, out, "linux/amd64")
            self.assertEqual(result, ("example/repo@sha256:" + "a" * 64, False))
            preflight.assert_called_once()
            materialize.assert_called_once_with(bundle, out / "build-context")
            ensure.assert_called_once()
            build.assert_called_once()
            login.assert_called_once()
            push.assert_called_once()

    def test_every_docker_asset_copied_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            self.run_build(deploy.IMAGE_DIR, out)
            for name in ASSETS:
                with self.subTest(asset=name):
                    actual = out / "build-context" / name
                    self.assertTrue(actual.is_file(), name)
                    self.assertEqual(actual.read_bytes(), (deploy.IMAGE_DIR / name).read_bytes())

    def test_actual_bundle_and_all_docker_copy_sources_are_present(self):
        import contextlib
        import hashlib
        import io
        import shlex
        from types import SimpleNamespace
        import bootstrap

        bundle = deploy.bundle_module.collect(support.SOURCE, support.EDITION, require_diagnosis=True)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with patch.object(deploy.image_module, "preflight"), \
                 patch.object(deploy.image_module, "ensure_repository", return_value=("example/repo", False)), \
                 patch.object(deploy.image_module, "build") as build, \
                 patch.object(deploy.image_module, "login"), \
                 patch.object(deploy.image_module, "push", return_value="example/repo@sha256:" + "a" * 64):
                deploy.do_build_image(object(), support.config(), bundle, out, "linux/amd64")
            context = out / "build-context"
            build.assert_called_once()
            copies = []
            for line in (context / "Dockerfile").read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("COPY "):
                    copies.extend(shlex.split(line)[1:-1])
            self.assertIn("bootstrap.py", copies)
            for source in copies:
                with self.subTest(copy_source=source):
                    self.assertTrue((context / source).exists(), source)
            for relative, digest in bundle.entries:
                self.assertEqual(hashlib.sha256((context / "bundle" / relative).read_bytes()).hexdigest(), digest)
            self.assertEqual((context / "SOURCE_MANIFEST.sha256").read_text(encoding="utf-8"), bundle.manifest_text)
            self.assertEqual((context / "BUNDLE_HASH").read_text(encoding="utf-8").strip(), bundle.hash)
            target = out / "state-repo"
            with patch.dict("os.environ", {"DBOPS_IMAGE_BUNDLE": str(context / "bundle")}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(bootstrap.sync_repo(SimpleNamespace(repo=str(target), manifest=None)), 0)
                self.assertEqual(bootstrap.sync_repo(SimpleNamespace(repo=str(target), manifest=None)), 0)
            for relative, digest in bundle.entries:
                self.assertEqual(hashlib.sha256((target / relative).read_bytes()).hexdigest(), digest)
            self.assertTrue((target / "central-console/console.py").is_file())

    def test_missing_asset_fails_before_any_external_call(self):
        for absent in ASSETS:
            with self.subTest(absent=absent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                assets = root / "assets"
                assets.mkdir()
                for name in ASSETS:
                    if name != absent:
                        shutil.copyfile(deploy.IMAGE_DIR / name, assets / name)
                with patch.object(deploy, "IMAGE_DIR", assets), \
                     patch.object(deploy.image_module, "preflight") as preflight, \
                     patch.object(deploy.bundle_module, "materialize") as materialize, \
                     patch.object(deploy.image_module, "ensure_repository") as ensure:
                    with self.assertRaises(DeployError) as caught:
                        deploy.do_build_image(object(), support.config(), FakeBundle(), root / "out", "linux/amd64")
                    self.assertEqual(caught.exception.code, "image_asset_missing")
                    self.assertIn(absent, caught.exception.message)
                    preflight.assert_not_called()
                    materialize.assert_not_called()
                    ensure.assert_not_called()


class StatusRoundTrip(unittest.TestCase):
    def payload(self, config=None, backend=True):
        cfg = config or support.config()
        return {"data": {
            "diagnosis.json": render.diagnosis_json(cfg) if cfg.manual_ai_enabled else "",
            "deploy-metadata.json": render.deploy_metadata_json(cfg, FakeBundle(backend), cfg["image"]),
        }}

    def report(self, cm):
        class Kube:
            def get_json(self, name, check=False):
                return {
                    "deployment/dbops-console": {
                        "metadata": {"generation": 2},
                        "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": "test-image"}]}}},
                        "status": {"availableReplicas": 1, "observedGeneration": 2}},
                    "pvc/dbops-console-state": {"status": {"phase": "Bound"}, "spec": {"storageClassName": "gp3"}},
                    "configmap/dbops-console-config": cm,
                }[name]
            def secret_exists(self, name):
                return True
        status = Status(Kube())
        return status, status.collect()

    def check_incomplete(self, cm, intentional=False):
        status, report = self.report(cm)
        code, summary = status.verdict(report)
        self.assertEqual(code, INCOMPLETE)
        self.assertNotIn("수동 AI 진단: 설치 구성됨", summary)
        if intentional:
            self.assertIn("의도적 비활성", summary)
        else:
            self.assertNotIn("의도적 비활성", summary)
        return report["manual_ai"], summary

    def test_real_renderer_is_recognized(self):
        status, report = self.report(self.payload())
        self.assertIs(report["manual_ai"]["enabled"], True)
        self.assertEqual(report["manual_ai"]["model_id"], support.BASE["manual_ai"]["model_id"])
        self.assertIs(report["manual_ai"]["backend_present"], True)
        code, summary = status.verdict(report)
        self.assertEqual(code, OK)
        self.assertIn("실제 진단 실행 성공은 별도 확인 필요", summary)

    def test_explicit_disabled_reason_preserved(self):
        cfg = support.config(manual_ai={"enabled": False, "disabled_reason": "운영자 모델 선정 대기"}, diagnosis={})
        cm = self.payload(cfg)
        metadata = json.loads(cm["data"]["deploy-metadata.json"])
        self.assertEqual(metadata["manual_ai_disabled_reason"], "운영자 모델 선정 대기")
        info, summary = self.check_incomplete(cm, intentional=True)
        self.assertIs(info["enabled"], False)
        self.assertIn("운영자 모델 선정 대기", summary)

    def test_missing_configmap_is_unknown_not_disabled(self):
        self.check_incomplete(None)

    def test_missing_metadata_is_unknown_not_disabled(self):
        cm = self.payload()
        del cm["data"]["deploy-metadata.json"]
        self.check_incomplete(cm)

    def test_invalid_metadata_shapes_do_not_crash_or_claim_disabled(self):
        for raw in ("{bad", "[]", "null", "true", "1", '\"text\"', "{}"):
            with self.subTest(raw=raw):
                cm = self.payload()
                cm["data"]["deploy-metadata.json"] = raw
                self.check_incomplete(cm)

    def test_enabled_requires_json_boolean(self):
        for flag in ("false", "true", 0, 1, None, [], {}):
            with self.subTest(flag=flag):
                cm = self.payload()
                metadata = json.loads(cm["data"]["deploy-metadata.json"])
                metadata["manual_ai_enabled"] = flag
                cm["data"]["deploy-metadata.json"] = json.dumps(metadata)
                self.check_incomplete(cm)

    def test_invalid_diagnosis_shapes_do_not_crash_or_pass(self):
        for raw in ("{bad", "[]", "null", "true", "1", '\"text\"', "{}", ""):
            with self.subTest(raw=raw):
                cm = self.payload()
                cm["data"]["diagnosis.json"] = raw
                self.check_incomplete(cm)

    def test_missing_diagnosis_is_incomplete(self):
        cm = self.payload()
        del cm["data"]["diagnosis.json"]
        self.check_incomplete(cm)

    def test_model_requires_nonblank_string(self):
        for model in (None, "", "   ", 1, True, [], {}):
            with self.subTest(model=model):
                cm = self.payload()
                diagnosis = json.loads(cm["data"]["diagnosis.json"])
                diagnosis["model_id"] = model
                cm["data"]["diagnosis.json"] = json.dumps(diagnosis)
                self.check_incomplete(cm)

    def test_old_nested_model_cannot_mask_missing_flat_key(self):
        cm = self.payload()
        diagnosis = json.loads(cm["data"]["diagnosis.json"])
        diagnosis["model"] = {"model_id": diagnosis.pop("model_id")}
        diagnosis["manual_ai_enabled"] = True
        cm["data"]["diagnosis.json"] = json.dumps(diagnosis)
        self.check_incomplete(cm)

    def test_missing_backend_is_incomplete(self):
        self.check_incomplete(self.payload(backend=False))

    def test_string_backend_flag_is_not_true(self):
        cm = self.payload()
        metadata = json.loads(cm["data"]["deploy-metadata.json"])
        metadata["diagnosis_backend_present"] = "true"
        cm["data"]["deploy-metadata.json"] = json.dumps(metadata)
        self.check_incomplete(cm)

    def test_invalid_schema_is_incomplete(self):
        for version in (None, "1", True, 0, 2):
            with self.subTest(version=version):
                cm = self.payload()
                diagnosis = json.loads(cm["data"]["diagnosis.json"])
                diagnosis["schema_version"] = version
                cm["data"]["diagnosis.json"] = json.dumps(diagnosis)
                self.check_incomplete(cm)

    def test_not_ready_resources_override_valid_configuration(self):
        for field in ("deployment", "pvc", "secrets", "generation"):
            with self.subTest(field=field):
                status, report = self.report(self.payload())
                if field == "deployment":
                    report["deployment"]["ready"] = False
                elif field == "pvc":
                    report["pvc"]["bound"] = False
                elif field == "secrets":
                    report["secrets"]["dbops-console-admin"] = False
                else:
                    report["deployment"]["ready"] = False
                    report["deployment"]["up_to_date"] = False
                self.assertEqual(status.verdict(report)[0], NOT_READY)


if __name__ == "__main__":
    unittest.main()
