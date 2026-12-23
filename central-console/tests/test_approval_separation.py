from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console.errors import ConsoleError
from dbops_console.store import Store
from dbops_console.service import Service
from unittest.mock import patch


class ApprovalSeparation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.file = self.repo / "config.yaml"
        self.file.write_text("old\n", encoding="utf-8")
        self.store = Store(self.root / "state/console.sqlite3", self.repo)

    def draft(self):
        return self.store.draft("author", "settings", {}, self.store.revision(), "test change", [
            {"path": "config.yaml", "before_text": self.file.read_text(encoding="utf-8"), "after_text": "new\n"}])

    def strict(self):
        return Store(self.store.path, self.repo, require_independent_approval=True)

    def refused(self, callback, *args):
        with self.assertRaises(ConsoleError) as caught:
            callback(*args)
        self.assertEqual((caught.exception.code, caught.exception.status), ("independent_approval_required", 403))

    def test_default_self_approval_preserves_save_but_warns_and_audits(self):
        draft = self.draft()
        self.assertEqual(draft["approval_policy"], "warn")
        result = self.store.approve(draft["id"], "author", "single operator review")
        self.assertTrue(result["self_approved"])
        self.assertIn("독립 검토", result["approval_warning"])
        audit = self.store.audits()[0]
        self.assertEqual(audit["event"], "change_approved")
        self.assertTrue(audit["detail"]["self_approved"])
        self.assertEqual(audit["detail"]["created_by"], "author")
        self.assertEqual(audit["detail"]["approval_policy"], "warn")
        self.store.apply(draft["id"], "author", "save local", lambda _: None)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "new\n")

    def test_strict_refusal_is_durable_and_draft_remains_reviewable(self):
        draft = self.draft()
        strict = self.strict()
        self.refused(strict.approve, draft["id"], "author", "self review refused")
        self.assertEqual(strict.get(draft["id"])["status"], "draft")
        self.assertEqual(strict.revision(), 0)
        audit = Store(self.store.path, self.repo).audits()[0]
        self.assertEqual(audit["event"], "change_approval_refused")
        self.assertEqual(audit["detail"]["approval_policy"], "independent_required")
        result = strict.approve(draft["id"], "reviewer", "independent review")
        self.assertEqual(result["approval_policy"], "independent_required")
        self.assertFalse(result["self_approved"])
        self.assertNotIn("approval_warning", result)
        strict.apply(draft["id"], "operator", "save local", lambda _: None)
        strict.begin_deploy(draft["id"], "operator", "offline deploy journal")
        self.assertEqual(strict.get(draft["id"])["live_status"], "deploying")

    def test_strict_recheck_blocks_old_self_approval_before_file_save(self):
        draft = self.draft()
        self.store.approve(draft["id"], "author", "previous self approval")
        calls = []
        self.refused(self.strict().apply, draft["id"], "operator", "save strict", lambda _: calls.append(True))
        self.assertEqual(calls, [])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "old\n")
        self.assertEqual(self.store.revision(), 0)

    def test_strict_recheck_blocks_old_self_approval_before_deployment(self):
        draft = self.draft()
        self.store.approve(draft["id"], "author", "previous self approval")
        self.store.apply(draft["id"], "operator", "save previous", lambda _: None)
        self.refused(self.strict().begin_deploy, draft["id"], "operator", "strict deploy")
        self.assertEqual(self.store.get(draft["id"])["live_status"], "not_applied")
        self.assertFalse(any(a["event"] == "live_deploy_started" for a in self.store.audits()))

    def test_strict_blocks_missing_identity_proof(self):
        draft = self.draft()
        self.store.approve(draft["id"], "reviewer", "independent review")
        with self.store.transaction() as db:
            change = self.store.get(draft["id"], db)
            del change["approved_by"]
            self.store.put(db, change)
        self.refused(self.strict().apply, draft["id"], "operator", "missing identity", lambda _: None)

    def test_strict_rejects_blank_approver_at_approval_boundary(self):
        draft = self.draft()
        self.refused(self.strict().approve, draft["id"], "", "missing approver")
        self.assertEqual(self.store.get(draft["id"])["status"], "draft")

    def test_strict_blocks_missing_author_proof(self):
        draft = self.draft()
        self.store.approve(draft["id"], "reviewer", "independent review")
        with self.store.transaction() as db:
            change = self.store.get(draft["id"], db)
            del change["created_by"]
            self.store.put(db, change)
        self.refused(self.strict().apply, draft["id"], "operator", "missing author", lambda _: None)

    def test_rollback_is_new_draft_requiring_another_reviewer(self):
        strict = self.strict()
        app = Service(self.repo, strict)
        author = {"name": "author", "role": "admin"}
        reviewer = {"name": "reviewer", "role": "approver"}
        def plan(section, payload):
            return [{"path": "config.yaml", "before_text": self.file.read_text(encoding="utf-8"),
                     "after_text": payload["value"]}], {"value": self.file.read_text(encoding="utf-8")}, {}
        with patch.object(app, "plan", side_effect=plan):
            change = app.draft(author, {"section": "settings", "payload": {"value": "new\n"},
                                       "base_revision": 0, "reason": "create reviewed change"})
            app.approve(reviewer, change["id"], {"reason": "independent review"})
            app.apply(author, change["id"], {"reason": "save reviewed change"})
            restore = app.rollback(author, change["id"], {"reason": "restore reviewed state", "base_revision": 1})
            self.assertEqual(restore["approval_policy"], "independent_required")
            self.refused(app.approve, author, restore["id"], {"reason": "self restore approval"})
            app.approve(reviewer, restore["id"], {"reason": "review restore"})
            app.apply(author, restore["id"], {"reason": "save restore"})
        self.assertEqual(self.file.read_text(encoding="utf-8"), "old\n")

    def test_legacy_self_approval_is_warned_on_read(self):
        draft = self.draft()
        with self.store.transaction() as db:
            change = self.store.get(draft["id"], db)
            change.update(status="approved", approved_by="author")
            self.store.put(db, change)
        public = self.strict().changes()[0]
        self.assertIn("approval_warning", public)
        self.assertEqual(public["approval_policy"], "independent_required")

    def test_review_ui_warns_before_self_approval_and_disables_strict(self):
        source = (Path(__file__).resolve().parents[1] / "peer-web/src/pages/ChangeReview.jsx").read_text(encoding="utf-8")
        self.assertIn("change.created_by===session.user.name", source)
        self.assertIn("change.approval_policy===\"independent_required\"", source)
        self.assertIn("(selfApproval&&independentRequired)", source)
        self.assertIn("change.approval_warning", source)
        self.assertIn("감사 기록에 남습니다", source)


if __name__ == "__main__":
    unittest.main()
