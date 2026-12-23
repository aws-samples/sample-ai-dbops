"""Integration tests that run the settings patch against the real `collection`.

test_notification_threshold.py injects a stub `collection` sibling so the
patch logic can be tested in isolation. The stub is deliberately simpler than
the shipped module, so this file repeats a few flows against the edition's
real central-console/dbops_console/collection.py and asserts the contract the
store actually receives:

* file_change() returns None when the rendered text equals the file, so a
  no-op payload yields no change row at all;
* a change row carries path / before_text / after_text / before_sha256
  (the stub only carries path / after);
* safe_repo_path and read_text limits raise ConfigError instead of writing.

No AWS, DB, cluster, kubectl or network call. The module under test and the
real collection are copied into a temporary package; nothing is imported in
place and no repository file is written.
"""
import hashlib
import importlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from test_notification_threshold import (  # noqa: E402  (path set above)
    AI_RULES,
    LAYOUT,
    _make_repo,
)

COLLECTION_REL = Path("central-console/dbops_console/collection.py")


def _resolve_collection():
    """Locate the real collection module for the layout the tests run from."""
    if LAYOUT["mode"] == "patch":
        for repo in LAYOUT["repos"]:
            candidate = repo / COLLECTION_REL
            if candidate.is_file():
                return candidate
        return None
    if LAYOUT["mode"] == "installed":
        candidate = LAYOUT["settings"].parent / "collection.py"
        return candidate if candidate.is_file() else None
    return None


REAL_COLLECTION = _resolve_collection()


def _skip_reason():
    if LAYOUT["mode"] == "unknown":
        return ("settings module not found next to the tests: expected "
                "../settings_patched.py (patch) or ../dbops_console/settings.py (installed)")
    if not LAYOUT["module"].is_dir():
        return "extension package not found: %s" % LAYOUT["module"]
    if REAL_COLLECTION is None:
        return "real collection module not found for the %s layout" % LAYOUT["mode"]
    return None


SKIP = _skip_reason()


class _RealProbe:
    """Temp package: real collection + copied extension + copied settings."""

    tmp = None
    settings = None
    collection = None

    @classmethod
    def start(cls):
        if cls.settings is not None:
            return
        cls.tmp = tempfile.mkdtemp(prefix="dbops-nt-real-")
        pkg = Path(cls.tmp) / "dbops_console_real"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        shutil.copy(REAL_COLLECTION, pkg / "collection.py")
        shutil.copytree(LAYOUT["module"], pkg / "notification_threshold")
        shutil.copy(LAYOUT["settings"], pkg / "settings.py")
        sys.path.insert(0, cls.tmp)
        cls.settings = importlib.import_module("dbops_console_real.settings")
        cls.collection = importlib.import_module("dbops_console_real.collection")

    @classmethod
    def stop(cls):
        if cls.tmp is None:
            return
        if cls.tmp in sys.path:
            sys.path.remove(cls.tmp)
        for name in [key for key in sys.modules if key.startswith("dbops_console_real")]:
            del sys.modules[name]
        shutil.rmtree(cls.tmp, ignore_errors=True)
        cls.tmp = cls.settings = cls.collection = None


@unittest.skipIf(SKIP, SKIP or "")
class TestRealCollectionContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _RealProbe.start()
        cls.settings = _RealProbe.settings
        cls.collection = _RealProbe.collection
        cls.ConfigError = _RealProbe.collection.ConfigError

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dbops-repo-real-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        _make_repo(self.root)
        self.ai_path = self.root / "ai-agent/config/ai-trigger-rules.yaml"

    def test_change_row_carries_before_text_and_sha(self):
        changes = self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 250}})
        self.assertEqual(1, len(changes))
        row = changes[0]
        self.assertEqual({"path", "before_text", "after_text", "before_sha256", "note"},
                         set(row))
        self.assertEqual("ai-agent/config/ai-trigger-rules.yaml", row["path"])
        self.assertEqual(AI_RULES, row["before_text"])
        self.assertEqual(hashlib.sha256(AI_RULES.encode("utf-8")).hexdigest(),
                         row["before_sha256"])
        self.assertIn("min: 250      # keep this trailing note", row["after_text"])
        self.assertIn("저장 != 배포", row["note"])

    def test_no_op_payload_produces_no_change_row(self):
        result = self.settings.validate(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 100}})
        self.assertTrue(result["no_op"])
        self.assertEqual([], self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 100}}))

    def test_build_changes_writes_nothing(self):
        before = self.ai_path.read_text(encoding="utf-8")
        self.settings.build_changes(self.root, {"values": {
            "ai_trigger.targets[0].metrics[0].rule.min": 250}})
        self.assertEqual(before, self.ai_path.read_text(encoding="utf-8"))

    def test_new_state_file_has_no_before_text(self):
        changes = self.settings.build_changes(self.root, {"values": {
            "env.ALERT_EMAIL": "ops@example.com"}})
        self.assertEqual(1, len(changes))
        row = changes[0]
        self.assertEqual("central-console/state/console-settings.json", row["path"])
        self.assertIsNone(row["before_text"])
        self.assertIsNone(row["before_sha256"])
        self.assertEqual("ops@example.com", json.loads(row["after_text"])["ALERT_EMAIL"])

    def test_oversized_source_file_is_refused(self):
        padded = AI_RULES + "# " + "x" * (self.collection.MAX_FILE_BYTES) + "\n"
        self.ai_path.write_text(padded, encoding="utf-8")
        with self.assertRaises(self.ConfigError):
            self.settings.build_changes(self.root, {"values": {
                "ai_trigger.targets[0].metrics[0].rule.min": 250}})

    def test_real_safe_repo_path_rejects_escape(self):
        for bad in ("../outside.yaml", "/etc/passwd", "a/../../b.yaml", ".git/config"):
            with self.assertRaises(self.ConfigError):
                self.collection.safe_repo_path(self.root, bad)

    def test_patch_uses_only_published_collection_helpers(self):
        source = LAYOUT["settings"].read_text(encoding="utf-8")
        start = source.index("from .collection import (")
        names = source[start:source.index(")", start)].split("(", 1)[1]
        imported = {name.strip().rstrip(",") for name in names.split("\n") if name.strip()}
        missing = sorted(name for name in imported if not hasattr(self.collection, name))
        self.assertEqual([], missing)


def tearDownModule():
    _RealProbe.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
