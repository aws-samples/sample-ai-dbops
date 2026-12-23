"""Service boundary tests with a deterministic local file-plan adapter (no live runner)."""
from pathlib import Path
import sys,tempfile,unittest,threading
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dbops_console.service import Service
from dbops_console.store import Store
from dbops_console.errors import ConsoleError
ADMIN={"name":"administrator","role":"admin"}
VIEWER={"name":"reader","role":"viewer"}
EDITOR={"name":"author","role":"editor"}

class ServiceBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.repo=self.root/"repo";self.repo.mkdir()
        self.path=self.repo/"x.yaml";self.path.write_text("old\n")
        self.store=Store(self.root/"state/state.db",self.repo);self.app=Service(self.repo,self.store)
        def plan(section,payload):
            before=self.path.read_text();after=payload["value"]
            return ([{"path":"x.yaml","before_text":before,"after_text":after}] if before!=after else [],{"value":before},{})
        self.plan=patch.object(self.app,"plan",side_effect=plan);self.plan.start();self.addCleanup(self.plan.stop)
    def draft(self):return self.app.draft(ADMIN,{"section":"settings","payload":{"value":"new\n"},"base_revision":self.store.revision(),"reason":"test save"})
    def save(self):
        c=self.draft();self.app.approve(ADMIN,c["id"],{"reason":"reviewed"});self.app.apply(ADMIN,c["id"],{"reason":"save local"});return c
    def test_draft_does_not_write_apply_requires_admin(self):
        c=self.draft();self.assertEqual(self.path.read_text(),"old\n")
        self.app.approve(ADMIN,c["id"],{"reason":"reviewed"})
        with self.assertRaises(ConsoleError):self.app.apply(EDITOR,c["id"],{"reason":"save now"})
        result=self.app.apply(ADMIN,c["id"],{"reason":"save now"})
        self.assertEqual(result["status"],"saved_local");self.assertEqual(result["live_status"],"not_applied")
    def test_viewer_mutations_refused(self):
        for method,args in [(self.app.draft,({"section":"settings","payload":{},"base_revision":0,"reason":"abc"},)),(self.app.approve,("x",{"reason":"abc"})),(self.app.apply,("x",{"reason":"abc"})),(self.app.rollback,("x",{"reason":"abc","base_revision":0})),(self.app.deploy,("x",{"reason":"abc"})),(self.app.refresh,({"reason":"abc"},))]:
            with self.subTest(method=method.__name__),self.assertRaises(ConsoleError):method(VIEWER,*args)
    def test_unknown_top_level_and_payload_types(self):
        docs=[{}, {"section":"bad","payload":{},"base_revision":0,"reason":"abc"},{"section":"settings","payload":[],"base_revision":0,"reason":"abc"},{"section":"settings","payload":{},"base_revision":0,"reason":"a"}]
        for doc in docs:
            with self.subTest(doc=doc),self.assertRaises(ConsoleError):self.app.draft(ADMIN,doc)
    def test_revalidated_plan_must_match_approved_bytes(self):
        c=self.draft();self.app.approve(ADMIN,c["id"],{"reason":"reviewed"})
        with patch.object(self.app,"plan",return_value=([{"path":"x.yaml","before_text":"old\n","after_text":"unexpected\n"}],None,{})):
            with self.assertRaises(ConsoleError):self.app.apply(ADMIN,c["id"],{"reason":"apply now"})
        self.assertEqual(self.path.read_text(),"old\n")
    def test_rollback_is_a_new_draft_not_mutation(self):
        c=self.save();rollback=self.app.rollback(ADMIN,c["id"],{"base_revision":1,"reason":"restore previous"})
        self.assertEqual(rollback["status"],"draft");self.assertEqual(self.path.read_text(),"new\n")
        self.app.approve(ADMIN,rollback["id"],{"reason":"reviewed"});self.app.apply(ADMIN,rollback["id"],{"reason":"restore local"})
        self.assertEqual(self.path.read_text(),"old\n")
    def test_rollback_refuses_external_file_changes(self):
        c=self.save();self.path.write_text("outside change")
        with self.assertRaises(ConsoleError):self.app.rollback(ADMIN,c["id"],{"base_revision":1,"reason":"restore previous"})
    def test_default_deployment_no_execution(self):
        c=self.save()
        with self.assertRaises(ConsoleError) as ctx:self.app.deploy(ADMIN,c["id"],{"reason":"deploy now"})
        self.assertEqual(ctx.exception.code,"live_writes_disabled")
    def test_both_live_flags_required(self):
        app=Service(self.repo,self.store,live_enabled=False,live_writes_enabled=True,runner=lambda *a,**k:self.fail("runner invoked"))
        self.assertFalse(app.live_writes_enabled)
        with self.assertRaises(ConsoleError):app.deploy(ADMIN,"0"*32,{"reason":"deploy now"})
    def test_disabled_refresh_no_reader(self):
        self.app.execution_reader=lambda:self.fail("remote reader invoked")
        with patch.object(self.app,"state",return_value={"test":"ok"}):self.app.refresh(ADMIN,{"reason":"refresh now"})
        self.assertEqual(self.app._usage["status"],"unavailable")
    def test_refresh_busy(self):
        self.app._refresh_lock.acquire()
        try:
            with self.assertRaises(ConsoleError):self.app.refresh(ADMIN,{"reason":"refresh now"})
        finally:self.app._refresh_lock.release()

    def test_connections_never_claim_live_verified(self):
        c=self.save()
        with self.store.transaction() as db:
            change=self.store.get(c["id"],db);change["section"]="connections";self.store.put(db,change)
        self.app.live_enabled=True;self.app.live_writes_enabled=True
        self.app.runner=lambda *a,**k:self.fail("connections must not invoke runner")
        result=self.app.deploy(ADMIN,c["id"],{"reason":"check local connection config"})
        self.assertEqual(result["live_status"],"not_executed")
        self.assertEqual(result["status"],"saved_local")

if __name__=="__main__":unittest.main()
