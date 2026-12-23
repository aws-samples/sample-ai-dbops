from pathlib import Path
import sys, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dbops_console import daily_reporting as DR
from dbops_console.errors import ConsoleError
from dbops_console.service import Service
from dbops_console.store import Store

ADMIN={"name":"author","role":"admin","verified_email":"operator@example.com"}


class DailyReportingDeploy(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo=Path(temporary.name)/"repo"
        self.repo.mkdir()
        self.path=self.repo/"report.json"
        self.path.write_text("old\n",encoding="utf-8")
        (self.repo / DR.CONFIG_REL).parent.mkdir(parents=True)
        (self.repo / DR.CONFIG_REL).write_text("version: 1\n",encoding="utf-8")
        self.store=Store(self.repo/"state.sqlite3",self.repo)
        self.app=Service(self.repo,self.store,live_enabled=True,live_writes_enabled=True,
                         runner=lambda *args,**kwargs:self.fail("SNS deploy must not run shell commands"))
        self.plan={"live_supported":True,"sns":{"subscribe":[{"subscribe":["operator@example.com"]}],"unsubscribe_managed":[]},
                   "bindings":DR._source_bytes(self.repo)["bindings"]}
        self.change=self.store.draft(ADMIN["name"],"daily_reporting",{},0,"daily recipients",
            [{"path":"report.json","before_text":"old\n","after_text":"new\n"}],{},self.plan)
        self.identifier=self.change["id"]
        self.execute=patch("dbops_console.daily_reporting.execute",return_value={"status":"published_pending","notes":["SNS confirmation required"]})
        self.mock_execute=self.execute.start()
        self.addCleanup(self.execute.stop)

    def save(self):
        self.store.approve(self.identifier,"reviewer","review recipients")
        self.store.apply(self.identifier,ADMIN["name"],"save recipients",lambda change:None)

    def deploy(self,user=ADMIN):
        return self.app.deploy(user,self.identifier,{"reason":"publish recipient subscription"})

    def test_verified_identity_reaches_executor_after_journal_start(self):
        self.save()
        def execute(repo,change,*,principal,sns_client_factory=None):
            self.assertEqual(repo,self.repo)
            self.assertEqual(principal,ADMIN["verified_email"])
            self.assertEqual(self.store.get(self.identifier)["live_status"],"deploying")
            return {"status":"published_pending","notes":["SNS confirmation required"]}
        self.mock_execute.side_effect=execute
        result=self.deploy()
        self.assertEqual(result["live_status"],"published_pending")
        self.assertEqual([a["event"] for a in self.store.audits()][:2],["live_deploy_finished","live_deploy_started"])

    def test_local_auth_without_verified_email_is_not_promoted(self):
        self.save()
        self.deploy({"name":"local-admin","role":"admin"})
        self.assertIsNone(self.mock_execute.call_args.kwargs["principal"])

    def test_viewer_cannot_deploy(self):
        self.save()
        with self.assertRaises(ConsoleError):self.deploy({"name":"reader","role":"viewer","verified_email":ADMIN["verified_email"]})
        self.mock_execute.assert_not_called()

    def test_live_writes_must_be_enabled(self):
        self.save()
        self.app.live_writes_enabled=False
        with self.assertRaises(ConsoleError) as caught:self.deploy()
        self.assertEqual(caught.exception.code,"live_writes_disabled")
        self.mock_execute.assert_not_called()

    def test_unsaved_change_cannot_execute(self):
        with self.assertRaises(ConsoleError) as caught:self.deploy()
        self.assertEqual(caught.exception.code,"deploy_state_refused")
        self.mock_execute.assert_not_called()

    def test_saved_file_must_still_match_approved_bytes(self):
        self.save()
        self.path.write_text("unreviewed\n",encoding="utf-8")
        with self.assertRaises(ConsoleError) as caught:self.deploy()
        self.assertEqual(caught.exception.code,"source_changed")
        self.mock_execute.assert_not_called()

    def test_empty_sns_plan_does_not_execute(self):
        self.save()
        with self.store.transaction() as db:
            change=self.store.get(self.identifier,db)
            change["plan"]["sns"]={"subscribe":[],"unsubscribe_managed":[]}
            self.store.put(db,change)
        with self.assertRaises(ConsoleError) as caught:self.deploy()
        self.assertEqual(caught.exception.code,"deployment_plan_required")
        self.mock_execute.assert_not_called()

    def test_managed_unsubscribe_is_an_executable_plan(self):
        self.save()
        with self.store.transaction() as db:
            change=self.store.get(self.identifier,db)
            change["plan"]["sns"]={"subscribe":[],"unsubscribe_managed":[{"subscription_arn":"managed-entry"}]}
            self.store.put(db,change)
        self.deploy()
        self.mock_execute.assert_called_once()

    def test_execution_failure_is_audited_without_sensitive_error(self):
        self.save()
        self.mock_execute.side_effect=RuntimeError("sensitive@example.com")
        result=self.deploy()
        self.assertEqual(result["live_status"],"failed")
        self.assertNotIn("sensitive@example.com",str(result))
        self.assertEqual(self.store.audits()[0]["event"],"live_deploy_finished")


if __name__=="__main__":unittest.main()
