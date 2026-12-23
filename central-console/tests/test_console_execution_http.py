"""Actual loopback approval HTTP boundary with a fake remote adapter, never AWS."""
from pathlib import Path
import http.client,json,sys,tempfile,threading,unittest
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dbops_console.auth import Auth,password_hash
from dbops_console.store import Store
from dbops_console.service import Service
from dbops_console.server import Server
LOGIN_PW = "Offline-approval-test-password"   # test-only login fixture

class ExecutionApprovalHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.hashed=password_hash("Offline-approval-test-password")
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/"repo";self.repo.mkdir()
        self.store=Store(Path(self.tmp.name)/"state/console.sqlite3",self.repo)
        with self.store.transaction() as db:
            for role in ("admin","approver","editor","viewer"):db.execute("INSERT INTO users VALUES(?,?,?)",(role,role,self.hashed))
        self.backend=Mock();self.backend.approvals.return_value={"status":"ok","items":[{"request_id":"request#one","target":"db1","action":"ANALYZE_TABLE","params_hash":"hash1","approvable":True,"reason":"review query","status":"pending"}]}
        self.backend.approve.return_value={"status":"approved","status_confirmed":True}
        self.backend.deny.return_value={"status":"denied","status_confirmed":True}
        self.app=Service(self.repo,self.store,execution_backend=self.backend)
        self.server=Server(("127.0.0.1",0),self.app,Auth(self.store),self.repo,"http://127.0.0.1")
        self.origin="http://127.0.0.1:"+str(self.server.server_address[1]);self.server.origin=self.origin
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.addCleanup(self.stop)
        self.cookie="";self.csrf="";self.login("admin")
        self.doc={"reason":"review approved","expected_params_hash":"hash1","expected_action":"ANALYZE_TABLE","expected_target":"db1"}
    def stop(self):self.server.shutdown();self.server.server_close();self.thread.join(3)
    def req(self,method,path,doc=None):
        c=http.client.HTTPConnection("127.0.0.1",self.server.server_address[1],timeout=5)
        c.request(method,path,json.dumps(doc) if doc is not None else None,{"Origin":self.origin,"Content-Type":"application/json","Cookie":self.cookie,"X-CSRF-Token":self.csrf})
        r=c.getresponse();body=json.loads(r.read());headers=dict(r.getheaders());code=r.status;c.close();return code,body,headers
    def login(self,role):
        code,body,h=self.req("POST","/api/login",{"username":role,"password":LOGIN_PW})
        self.assertEqual(code,200);self.cookie=h["Set-Cookie"].split(";")[0];self.csrf=body["csrf_token"]
    def enable(self):self.app.live_enabled=True;self.app.live_writes_enabled=True
    def test_default_never_calls_remote(self):
        code,body,_=self.req("GET","/api/execution-approvals");self.assertEqual(code,200);self.assertEqual(body["status"],"unavailable")
        code,_,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,403)
        self.assertEqual(self.backend.mock_calls,[])
    def test_readonly_live_hides_mutation_urls(self):
        self.app.live_enabled=True
        code,body,_=self.req("GET","/api/execution-approvals");self.assertEqual(code,200);self.assertNotIn("approve_url",body["items"][0])
        code,_,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,403);self.backend.approve.assert_not_called()
    def test_bound_approval_and_audit_not_execution(self):
        self.enable();self.login("approver")
        code,body,_=self.req("GET","/api/execution-approvals");self.assertEqual(code,200)
        row=body["items"][0];self.assertIn("%23",row["approve_url"])
        code,body,_=self.req("POST",row["approve_url"],self.doc);self.assertEqual(code,200,body);self.assertFalse(body["approval"]["executed"])
        self.backend.approve.assert_called_once_with(request_id="request#one",actor="approver",actor_role="approver",**self.doc)
        events=[x["event"] for x in self.store.audits()];self.assertIn("execution_decision_requested",events);self.assertIn("execution_decision_confirmed",events)
    def test_deny_and_nonapprovable_urls(self):
        self.enable();self.backend.approvals.return_value["items"][0]["approvable"]=False
        code,body,_=self.req("GET","/api/execution-approvals");self.assertNotIn("approve_url",body["items"][0])
        code,body,_=self.req("POST","/api/execution-approvals/request%23one/deny",self.doc);self.assertEqual(code,200);self.assertEqual(body["approval"]["status"],"denied")
    def test_editor_and_viewer_denied_server_side(self):
        self.enable()
        for role in ("editor","viewer"):
            self.login(role);code,_,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,403)
        self.backend.approve.assert_not_called()
    def test_missing_binding_and_spoofed_actor_denied(self):
        self.enable()
        for doc in ({"reason":"review approved"},{**self.doc,"actor":"someone"},{**self.doc,"expected_params_hash":None}):
            code,_,_=self.req("POST","/api/execution-approvals/request%23one/approve",doc);self.assertEqual(code,400)
        self.backend.approve.assert_not_called()
    def test_csrf_required(self):
        self.enable();self.csrf="wrong";code,_,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,403);self.backend.approve.assert_not_called()
    def test_remote_failure_not_success_or_retry(self):
        self.enable();self.backend.approve.side_effect=ValueError("stale binding")
        code,body,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,400);self.backend.approve.assert_called_once()
        self.assertEqual(self.store.audits()[0]["event"],"execution_decision_unconfirmed")
    def test_unconfirmed_result_never_reported_success(self):
        self.enable();self.backend.approve.return_value={"status":"approved"}
        code,body,_=self.req("POST","/api/execution-approvals/request%23one/approve",self.doc);self.assertEqual(code,409);self.assertEqual(body["error"]["code"],"approval_unconfirmed")
    def test_partial_queue_reported_partial(self):
        self.enable();self.backend.approvals.return_value["truncated"]=True
        code,body,_=self.req("GET","/api/execution-approvals");self.assertEqual(code,200);self.assertEqual(body["status"],"partial")
