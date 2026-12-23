"""번들 허용목록 경계 테스트(파일시스템만, 네트워크·AWS 없음).

ALLOW 의 glob 은 디렉터리별 비재귀 매칭이다. 테스트·관리 설치기 라이브러리는
제외하되 publication이 적재하는 installer의 scope helper 한 파일만 정확히 허용한다. 데이터 파일은 '임의 JSON 전체 허용' 없이
정확히 세 파일만 허용한다: central-console/data/diagnostic_action_catalog.json,
central-console/peer-web/package.json, central-console/peer-web/package-lock.json
(뒤의 둘은 이미지 빌드의 npm ci 입력). 이 경계가 깨지면 비밀 파일이 섞이거나
UI 가 카탈로그 unavailable 로 떨어진다.

dbops_console/notification_threshold/ 도 같은 이유로 와일드카드 없이 파일명 3개만
정확히 허용하며, 빠지면 bundle_incomplete 로 fail-closed 되어야 한다.

ai-agent/setup/deploy-trigger.sh 은 설정 화면의 notifications.report_topic_arn 행이
소비 근거로 읽는 리더다. setup 디렉터리에는 다른 배포 스크립트와 IAM 문서가 함께
있으므로 디렉터리 전체가 아니라 이 파일명만 허용돼야 하고, 빠지면 이미지 안에서
SNS 보고 토픽 설정이 UNWIRED 로 잠긴다.
"""
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

import support

from dbops_management import bundle as bundle_module

CATALOG_REL = bundle_module.CATALOG_REL
HEALTH_REL = bundle_module.HEALTH_REL
NOTIFICATION_DIR = bundle_module.NOTIFICATION_DIR
NOTIFICATION_RELS = bundle_module.NOTIFICATION_RELS
TRIGGER_SETUP_REL = bundle_module.TRIGGER_SETUP_REL
PEER_PKG_REL = "central-console/peer-web/package.json"
PEER_LOCK_REL = "central-console/peer-web/package-lock.json"
SETUP_DIR = "ai-agent/setup"
REPORT_TOPIC_MARKER = "REPORT_TOPIC_ARN"
SETTINGS_REL = "central-console/dbops_console/settings.py"
#: settings.SOURCE_REFS 의 (리더 경로, 토큰) 쌍에서 리더 경로만 뽑는다.
READER_RE = r'\(\s*"([^"]+\.(?:sh|py|yaml|json))"\s*,'
CATALOG_ITEMS = 286
CATALOG_MIN_BYTES = 6 * 1024 * 1024  # 실제 파일 약 6.4MiB — 크기 때문에 탈락하지 않아야 한다

DECOYS = (
    "scripts/tests/dbops_management/test_plan_pending.py",
    "scripts/tests/dbops_management/support.py",
    "scripts/lib/dbops_management/deploy.py",
    "scripts/lib/dbops_management/bundle.py",
    "installer/scripts/lib/other.py",
    "installer/scripts/lib/dbops_cloudwatch_scope.backup.py",
    "installer/scripts/lib/tests/test_scope.py",
    "installer/scripts/cloudwatch-scope.py",
    "central-console/catalog-full286.json",
    "central-console/dbops_console/catalog-full286.json",
    "central-console/examples/diagnosis-config.example.json",
    "central-console/data/diagnostic_action_catalog.backup.json",
    "central-console/peer-web/credentials.json",
    "central-console/peer-web/package.backup.json",
    "central-console/peer-web/nested/package.json",
    "central-console/data/connections.json",
    "central-console/data/db-credentials.json",
    "central-console/data/admin-password.json",
    NOTIFICATION_DIR + "/experimental_sink.py",
    NOTIFICATION_DIR + "/notification-secret.yaml",
    NOTIFICATION_DIR + "/tests/test_specs.py",
    # setup 디렉터리 전체가 열리면 함께 들어가 버리는 파일들.
    SETUP_DIR + "/deploy.sh",
    SETUP_DIR + "/deploy-daily.sh",
    SETUP_DIR + "/cleanup.sh",
    SETUP_DIR + "/trigger-cleanup-guard.sh",
    SETUP_DIR + "/daily-cleanup-guard.sh",
    SETUP_DIR + "/iam_policy.json",
    SETUP_DIR + "/create_db_users.sql",
    SETUP_DIR + "/IAM_NOTES.md",
)


def write(root, relative, text="x\n"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def catalog_text(items=CATALOG_ITEMS, pad_to=CATALOG_MIN_BYTES):
    document = {
        "schema": "dbops.ui.diagnostic_action_catalog/v1",
        "items": [{"action_id": "a%04d" % index, "engine": "postgresql"} for index in range(items)],
    }
    text = json.dumps(document, ensure_ascii=False)
    if pad_to and len(text.encode("utf-8")) < pad_to:
        document["notes"] = {"pad": "." * (pad_to - len(text.encode("utf-8")))}
        text = json.dumps(document, ensure_ascii=False)
    return text


def trigger_setup_text():
    """리더가 실제로 들고 있어야 하는 토큰을 담은 최소 본문(네트워크·AWS 호출 없음)."""
    return "\n".join((
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'REPORT_TOPIC_ARN="${REPORT_TOPIC_ARN:-}"',
        '[ -n "$REPORT_TOPIC_ARN" ] || { echo "REPORT_TOPIC_ARN 필수" >&2; exit 2; }',
    )) + "\n"


def seed_tree(root, with_catalog=True, with_health=True, with_notification=True,
              with_trigger_setup=True):
    skip = set()
    if not with_catalog:
        skip.add(CATALOG_REL)
    if not with_health:
        skip.add(HEALTH_REL)
    if not with_notification:
        skip.update(NOTIFICATION_RELS)
    if not with_trigger_setup:
        skip.add(TRIGGER_SETUP_REL)
    for relative in bundle_module.REQUIRED_COMMON:
        if relative in skip or relative in (CATALOG_REL, TRIGGER_SETUP_REL):
            continue
        write(root, relative)
    if with_trigger_setup:
        write(root, TRIGGER_SETUP_REL, trigger_setup_text())
    for relative in bundle_module.REQUIRED_BY_EDITION["workshop"]:
        write(root, relative)
    write(root, bundle_module.DIAGNOSIS_REL)
    if with_catalog:
        write(root, CATALOG_REL, catalog_text())
    write(root, PEER_LOCK_REL, "{}\n")
    for relative in DECOYS:
        write(root, relative)
    return root


class AllowlistBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = seed_tree(Path(tempfile.mkdtemp(prefix="dbops-allow-")))
        cls.bundle = bundle_module.collect(cls.root, "workshop", require_diagnosis=True)
        cls.paths = set(cls.bundle.paths())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_required_files_are_bundled(self):
        for relative in bundle_module.REQUIRED_COMMON + bundle_module.REQUIRED_BY_EDITION["workshop"]:
            with self.subTest(relative=relative):
                self.assertIn(relative, self.paths)

    def test_tests_and_unlisted_installer_files_are_not_bundled(self):
        for relative in DECOYS:
            with self.subTest(relative=relative):
                self.assertNotIn(relative, self.paths)

    def test_no_allow_entry_targets_tests_or_management_library(self):
        for directory, pattern in bundle_module.ALLOW:
            with self.subTest(entry=directory + "/" + pattern):
                self.assertNotIn("tests", directory.split("/"))
                self.assertNotEqual(directory, "scripts/lib/dbops_management")

    def test_only_the_single_scope_helper_is_allowed_from_installer(self):
        relative = "installer/scripts/lib/dbops_cloudwatch_scope.py"
        allowed = [entry for entry in bundle_module.ALLOW if entry[0].startswith("installer")]
        self.assertEqual(allowed, [("installer/scripts/lib", "dbops_cloudwatch_scope.py")])
        self.assertIn(relative, bundle_module.REQUIRED_COMMON)
        self.assertIn(relative, self.paths)

    def test_missing_scope_helper_fails_closed_in_both_editions(self):
        relative = "installer/scripts/lib/dbops_cloudwatch_scope.py"
        for edition in ("production", "workshop"):
            with self.subTest(edition=edition), tempfile.TemporaryDirectory() as temporary:
                root = seed_tree(Path(temporary))
                for name in bundle_module.REQUIRED_BY_EDITION[edition]:
                    write(root, name)
                (root / relative).unlink(missing_ok=True)
                with self.assertRaises(Exception) as caught:
                    bundle_module.collect(root, edition, require_diagnosis=True)
                self.assertEqual(getattr(caught.exception, "code", None), "bundle_incomplete")
                self.assertIn(relative, str(caught.exception))

    def test_only_exact_json_files_are_allowed(self):
        """JSON 은 와일드카드 없이 정확한 3개 파일만: 카탈로그 + peer-web 빌드 입력(package.json,
        package-lock.json). image/Dockerfile 이 두 파일을 COPY 해 `npm ci` 를 돌린다."""
        json_entries = [entry for entry in bundle_module.ALLOW if "json" in entry[1]]
        self.assertEqual(sorted(json_entries), [
            ("central-console/data", "diagnostic_action_catalog.json"),
            ("central-console/peer-web", "package-lock.json"),
            ("central-console/peer-web", "package.json"),
        ])
        self.assertFalse([entry for entry in json_entries if "*" in entry[1]])
        allowed_json = {PEER_PKG_REL, PEER_LOCK_REL, CATALOG_REL}
        bundled_json = {path for path in self.paths if path.endswith(".json")}
        self.assertEqual(bundled_json, allowed_json)

    def test_large_catalog_is_bundled_and_copied_intact(self):
        source = self.root / CATALOG_REL
        self.assertGreaterEqual(source.stat().st_size, CATALOG_MIN_BYTES)
        self.assertIn(CATALOG_REL, self.paths)
        work = Path(tempfile.mkdtemp(prefix="dbops-allow-ctx-"))
        try:
            target = bundle_module.materialize(self.bundle, work)
            copied = target / CATALOG_REL
            self.assertEqual(copied.read_bytes(), source.read_bytes())
            document = json.loads(copied.read_text(encoding="utf-8"))
            self.assertEqual(len(document["items"]), CATALOG_ITEMS)
            listed = sorted(item.relative_to(target).as_posix() for item in target.rglob("*") if item.is_file())
            self.assertEqual(listed, sorted(self.paths))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_health_module_is_covered_by_existing_glob(self):
        """platform_health.py 는 dbops_console/*.py 항목으로 이미 커버된다(새 ALLOW 항목 불필요)."""
        self.assertIn(("central-console/dbops_console", "*.py"), bundle_module.ALLOW)
        self.assertIn(HEALTH_REL, self.paths)
        self.assertIn(HEALTH_REL, bundle_module.REQUIRED_COMMON)

    def test_missing_health_module_fails_closed(self):
        root = seed_tree(Path(tempfile.mkdtemp(prefix="dbops-allow-nohealth-")), with_health=False)
        try:
            with self.assertRaises(Exception) as caught:
                bundle_module.collect(root, "workshop", require_diagnosis=True)
            self.assertEqual(getattr(caught.exception, "code", None), "bundle_incomplete")
            self.assertIn(HEALTH_REL, str(caught.exception))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_notification_threshold_package_is_bundled_exactly(self):
        """하위 패키지는 비재귀 glob 에 걸리지 않으므로 파일명 3개를 정확히 허용한다."""
        allowed = [entry for entry in bundle_module.ALLOW if entry[0] == NOTIFICATION_DIR]
        self.assertEqual(sorted(allowed), [(NOTIFICATION_DIR, "__init__.py"),
                                           (NOTIFICATION_DIR, "addressing.py"),
                                           (NOTIFICATION_DIR, "specs.py")])
        self.assertFalse([entry for entry in allowed if "*" in entry[1]])
        for relative in NOTIFICATION_RELS:
            with self.subTest(relative=relative):
                self.assertIn(relative, self.paths)
                self.assertIn(relative, bundle_module.REQUIRED_COMMON)

    def test_unlisted_notification_files_are_not_bundled(self):
        for relative in (NOTIFICATION_DIR + "/experimental_sink.py",
                         NOTIFICATION_DIR + "/notification-secret.yaml",
                         NOTIFICATION_DIR + "/tests/test_specs.py"):
            with self.subTest(relative=relative):
                self.assertNotIn(relative, self.paths)

    def test_missing_notification_module_fails_closed(self):
        root = seed_tree(Path(tempfile.mkdtemp(prefix="dbops-allow-nonotify-")), with_notification=False)
        try:
            with self.assertRaises(Exception) as caught:
                bundle_module.collect(root, "workshop", require_diagnosis=True)
            self.assertEqual(getattr(caught.exception, "code", None), "bundle_incomplete")
            for relative in NOTIFICATION_RELS:
                self.assertIn(relative, str(caught.exception))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_trigger_setup_reader_is_bundled_exactly(self):
        """setup 은 디렉터리 전체가 아니라 리더 파일 1건만 정확히 허용돼야 한다."""
        allowed = [entry for entry in bundle_module.ALLOW if entry[0] == SETUP_DIR]
        self.assertEqual(allowed, [(SETUP_DIR, "deploy-trigger.sh")])
        self.assertFalse([entry for entry in allowed if "*" in entry[1]])
        self.assertIn(TRIGGER_SETUP_REL, self.paths)
        self.assertIn(TRIGGER_SETUP_REL, bundle_module.REQUIRED_COMMON)

    def test_unlisted_setup_files_are_not_bundled(self):
        for relative in [decoy for decoy in DECOYS if decoy.startswith(SETUP_DIR + "/")]:
            with self.subTest(relative=relative):
                self.assertNotIn(relative, self.paths)
        self.assertEqual([path for path in self.paths if path.startswith(SETUP_DIR + "/")],
                         [TRIGGER_SETUP_REL])

    def test_missing_trigger_setup_fails_closed(self):
        root = seed_tree(Path(tempfile.mkdtemp(prefix="dbops-allow-nosns-")),
                         with_trigger_setup=False)
        try:
            with self.assertRaises(Exception) as caught:
                bundle_module.collect(root, "workshop", require_diagnosis=True)
            self.assertEqual(getattr(caught.exception, "code", None), "bundle_incomplete")
            self.assertIn(TRIGGER_SETUP_REL, str(caught.exception))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_materialized_bundle_exposes_report_topic_reader(self):
        """실제 collect+materialize 를 임시 디렉터리에 수행한다(이미지·패키지 빌드 아님)."""
        work = Path(tempfile.mkdtemp(prefix="dbops-allow-sns-ctx-"))
        try:
            target = bundle_module.materialize(self.bundle, work)
            copied = target / TRIGGER_SETUP_REL
            self.assertTrue(copied.is_file())
            self.assertEqual(copied.read_bytes(), (self.root / TRIGGER_SETUP_REL).read_bytes())
            self.assertIn(REPORT_TOPIC_MARKER, copied.read_text(encoding="utf-8"))
            listed = sorted(item.relative_to(target).as_posix()
                            for item in target.rglob("*") if item.is_file())
            self.assertEqual([path for path in listed if path.startswith(SETUP_DIR + "/")],
                             [TRIGGER_SETUP_REL])
            manifest = (work / "SOURCE_MANIFEST.sha256").read_text(encoding="utf-8")
            self.assertIn(TRIGGER_SETUP_REL, manifest)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_missing_catalog_fails_closed(self):
        root = seed_tree(Path(tempfile.mkdtemp(prefix="dbops-allow-nocat-")), with_catalog=False)
        try:
            with self.assertRaises(Exception) as caught:
                bundle_module.collect(root, "workshop", require_diagnosis=True)
            self.assertEqual(getattr(caught.exception, "code", None), "bundle_incomplete")
            self.assertIn(CATALOG_REL, str(caught.exception))
        finally:
            shutil.rmtree(root, ignore_errors=True)


@unittest.skipUnless((support.SOURCE / CATALOG_REL).is_file() and (support.SOURCE / HEALTH_REL).is_file(),
                     "스테이징 트리에 카탈로그 또는 platform_health.py 가 없음")
class StagedCatalog(unittest.TestCase):
    def setUp(self):
        self.path = support.SOURCE / CATALOG_REL

    def test_staged_catalog_has_286_items_and_matching_counts(self):
        document = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "dbops.ui.diagnostic_action_catalog/v1")
        self.assertEqual(len(document["items"]), CATALOG_ITEMS)

    def test_staged_catalog_is_bundled(self):
        bundle = bundle_module.collect(support.SOURCE, support.EDITION, require_diagnosis=True)
        self.assertTrue(bundle.has(CATALOG_REL))



@unittest.skipUnless(all((support.SOURCE / relative).is_file()
                         for relative in (CATALOG_REL, HEALTH_REL) + NOTIFICATION_RELS),
                     "스테이징 트리가 아직 완성되지 않음(카탈로그/platform_health.py/notification_threshold)")
class StagedNotificationThreshold(unittest.TestCase):
    """실 스테이징 트리 검사. collect() 는 REQUIRED_COMMON 전체를 요구하므로
    notification_threshold 뿐 아니라 카탈로그·platform_health.py 가 모두 반영된 뒤에만 의미가 있다.
    """

    def test_staged_notification_threshold_is_bundled(self):
        bundle = bundle_module.collect(support.SOURCE, support.EDITION, require_diagnosis=True)
        for relative in NOTIFICATION_RELS:
            with self.subTest(relative=relative):
                self.assertTrue(bundle.has(relative))


@unittest.skipUnless(all((support.SOURCE / relative).is_file()
                         for relative in (CATALOG_REL, HEALTH_REL, TRIGGER_SETUP_REL,
                                          SETTINGS_REL) + NOTIFICATION_RELS),
                     "스테이징 트리가 아직 완성되지 않음(카탈로그/health/notification/SNS 리더/settings)")
class StagedSettingsReaderExposure(unittest.TestCase):
    """설정 화면이 '소비 근거' 로 읽는 리더 파일이 이미지 번들에 실제로 드러나는지 본다.

    settings.SOURCE_REFS 의 (리더 경로, 토큰) 쌍 중 스테이징 트리에 존재하는 경로는
    전부 번들에 있어야 한다. 하나라도 빠지면 그 설정 행은 이미지 안에서 UNWIRED 로 잠긴다.
    """

    @classmethod
    def setUpClass(cls):
        cls.bundle = bundle_module.collect(support.SOURCE, support.EDITION, require_diagnosis=True)
        text = (support.SOURCE / SETTINGS_REL).read_text(encoding="utf-8")
        cls.readers = sorted(set(re.findall(READER_RE, text)))

    def test_report_topic_reader_is_in_bundle_with_token(self):
        self.assertIn(TRIGGER_SETUP_REL, self.readers)
        self.assertTrue(self.bundle.has(TRIGGER_SETUP_REL))
        text = (support.SOURCE / TRIGGER_SETUP_REL).read_text(encoding="utf-8", errors="replace")
        self.assertIn(REPORT_TOPIC_MARKER, text)

    def test_every_present_reader_is_bundled(self):
        missing = [relative for relative in self.readers
                   if (support.SOURCE / relative).is_file() and not self.bundle.has(relative)]
        self.assertEqual(missing, [], "설정 리더가 번들에 없습니다(UNWIRED): %s" % missing)

    def test_materialized_stage_bundle_keeps_report_topic_reader(self):
        work = Path(tempfile.mkdtemp(prefix="dbops-stage-sns-ctx-"))
        try:
            target = bundle_module.materialize(self.bundle, work)
            copied = target / TRIGGER_SETUP_REL
            self.assertEqual(copied.read_bytes(), (support.SOURCE / TRIGGER_SETUP_REL).read_bytes())
            self.assertIn(REPORT_TOPIC_MARKER, copied.read_text(encoding="utf-8", errors="replace"))
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
