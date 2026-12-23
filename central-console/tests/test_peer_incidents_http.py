"""Lead router contract over real loopback HTTP: central login/CSRF/roles in front of PeerIncidents. Backend() is faked."""
from pathlib import Path
import http.client,json,shutil,sys,tempfile,threading,unittest
sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).resolve().parents[1]));sys.path.insert(0,str(Path(__file__).resolve().parent))
ROOT=Path(__file__).resolve().parents[2]
from dbops_console.auth import Auth,password_hash
from dbops_console.store import Store
from dbops_console.service import Service
from dbops_console.server import Server
from dbops_console.peer_incidents import PeerIncidents
from test_peer_incidents import FakeBackend,INC,HAS_SOURCE,isolated_aws_env
LOGIN_PW="Local-test-password-123"
NEEDS_SOURCE=unittest.skipUnless(HAS_SOURCE,"Production 에는 ai-agent/console 원본이 없습니다")

class PeerHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.hashed=password_hash(LOGIN_PW)
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/ROOT.name;self.repo.mkdir()
        for folder in ("custom-metrics","scripts","ai-agent/security","ai-agent/config","ai-agent/policies","ai-agent/policy","ai-agent/tools","central-console"):
            if (ROOT/folder).is_dir():shutil.copytree(ROOT/folder,self.repo/folder,dirs_exist_ok=True,ignore=shutil.ignore_patterns("__pycache__","node_modules","*.sqlite3","private-state"))
        for name in ("config.yaml","deploy.sh"):
            if (ROOT/name).is_file():shutil.copy2(ROOT/name,self.repo/name)
        self.store=Store(Path(self.tmp.name)/"state/console.sqlite3",self.repo)
        with self.store.transaction() as db:
            for role in ("admin","viewer","editor","approver"):db.execute("INSERT INTO users VALUES(?,?,?)",(role,role,self.hashed))
        self.app=Service(self.repo,self.store)
        self.server=Server(("127.0.0.1",0),self.app,Auth(self.store),self.repo/"central-console/web","http://127.0.0.1")
        self.port=self.server.server_address[1];self.origin="http://127.0.0.1:"+str(self.port);self.server.origin=self.origin
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.addCleanup(self.stop)
        self.cookie="";self.csrf=""
    def stop(self):self.server.shutdown();self.server.server_close();self.thread.join(3)
    def attach(self,writes=True):
        self.be=FakeBackend();env=isolated_aws_env(self.tmp.name);env.start();self.addCleanup(env.stop)
        self.app.peer_backend=PeerIncidents(ROOT,enable_live=True,enable_live_writes=writes,backend_factory=lambda module:self.be)
    def request(self,method,path,doc=None,csrf=True):
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=15)
        headers={"Origin":self.origin,"Content-Type":"application/json","Cookie":self.cookie}
        if csrf:headers["X-CSRF-Token"]=self.csrf
        conn.request(method,path,json.dumps(doc) if doc is not None else None,headers)
        response=conn.getresponse();raw=response.read();hdr=dict(response.getheaders());conn.close()
        return response.status,raw,hdr
    def json(self,method,path,doc=None,**kw):
        status,raw,_=self.request(method,path,doc,**kw);return status,json.loads(raw)
    def login(self,role):
        status,raw,headers=self.request("POST","/api/login",{"username":role,"password":LOGIN_PW},csrf=False)
        self.assertEqual(status,200,raw);self.cookie=headers["Set-Cookie"].split(";")[0];self.csrf=json.loads(raw)["csrf_token"]
    def audits(self):
        with self.store.transaction() as db:return [(r[0],r[1]) for r in db.execute("SELECT event,detail FROM audit WHERE event LIKE 'peer_%' ORDER BY rowid")]
    def assertError(self,status,result,code,expected_status):
        self.assertEqual((status,result["error"]["code"]),(expected_status,code),result)

    def test_requires_login(self):
        self.assertError(*self.json("GET","/api/fleet"),"unauthorized",401)
    def test_without_peer_is_503_and_config_says_disabled(self):
        self.login("viewer")
        self.assertError(*self.json("GET","/api/fleet"),"peer_unavailable",503)
        self.assertError(*self.json("GET",f"/api/incidents/{INC}"),"peer_unavailable",503)
        self.assertError(*self.json("GET","/api/lab/status"),"not_found",404)
        status,cfg=self.json("GET","/api/config");self.assertEqual(status,200)
        self.assertFalse(cfg["incidents_enabled"]);self.assertEqual(cfg["peer_status"]["state"],"disabled")
    def test_without_peer_write_refused_and_audit_has_no_content(self):
        self.login("editor")
        self.assertError(*self.json("POST","/api/incidents",{"target_id":"secret-target","symptom":"비밀 증상"}),"live_writes_required",403)
        events=self.audits();self.assertEqual([e for e,_ in events],["peer_request_received","peer_request_unconfirmed"])
        dumped=json.dumps(events,ensure_ascii=False);self.assertNotIn("비밀",dumped);self.assertNotIn("secret-target",dumped)
    def test_unknown_post_does_not_emit_peer_audit(self):
        self.login("admin")
        before = self.audits()
        self.assertError(*self.json("POST", "/api/activities/MY-TS-001-A01", {}), "not_found", 404)
        self.assertError(*self.json("POST", "/api/incidents/x/steer/extra", {"text": "x"}), "not_found", 404)
        self.assertEqual(self.audits(), before)
    def test_forbidden_known_post_does_not_emit_received(self):
        self.login("viewer")
        before = self.audits()
        self.assertError(*self.json("POST", "/api/incidents", {"target_id": "test"}), "forbidden", 403)
        self.assertEqual(self.audits(), before)
    def test_source_state_reported(self):
        self.app.peer_backend=PeerIncidents(ROOT,enable_live=True);self.login("viewer")
        status,cfg=self.json("GET","/api/config")
        self.assertEqual(cfg["peer_status"]["state"],"not_connected" if HAS_SOURCE else "source_missing")
        if not HAS_SOURCE:self.assertError(*self.json("GET","/api/fleet"),"peer_unavailable",503)
    @NEEDS_SOURCE
    def test_reads_through_router(self):
        self.attach();self.login("viewer")
        status,fleet=self.json("GET","/api/fleet");self.assertEqual(status,200);self.assertEqual(fleet[0]["target_id"],"idm-postgresql-cluster")
        status,health=self.json("GET","/api/targets/idm-postgresql-cluster/health");self.assertEqual(status,200);self.assertIsNone(health["checks"][0]["value"])
        status,series=self.json("GET",f"/api/incidents/{INC}/metrics?check=HC-PG-CPU");self.assertEqual((status,series["query"]),(200,"up"))
        self.assertError(*self.json("GET",f"/api/incidents/{INC}/metrics?check="),"invalid_query",400)
        self.assertError(*self.json("GET",f"/api/incidents/{INC}/stream"),"peer_stream_unsupported",501)
        self.assertEqual(self.json("GET",f"/api/incidents/{INC}")[1]["incident_id"],INC)
    @NEEDS_SOURCE
    def test_triage_viewer_no_backend_call(self):
        self.attach(writes=False);self.login("viewer")
        status,out=self.json("POST","/api/triage",{"text":"postgres 느림"});self.assertEqual(status,200)
        self.assertEqual(out["target_id"],"idm-postgresql-cluster");self.assertEqual(self.be.calls,[])
    @NEEDS_SOURCE
    def test_start_csrf_role_and_202(self):
        self.attach();self.login("editor")
        doc={"target_id":"idm-postgresql-cluster","symptom":"느림"}
        self.assertError(*self.json("POST","/api/incidents",doc,csrf=False),"csrf_refused",403)
        self.assertEqual(self.be.calls,[])
        status,out=self.json("POST","/api/incidents",doc);self.assertEqual((status,out["outcome"]),(202,"STARTED"))
        self.login("viewer");self.assertError(*self.json("POST","/api/incidents",doc),"forbidden",403)
        self.assertEqual([c for c in self.be.calls if c[0]=="start"],[("start","idm-postgresql-cluster","느림",self.be.me["Arn"])])
    @NEEDS_SOURCE
    def test_writes_flag_off_blocks_before_backend(self):
        self.attach(writes=False);self.login("admin")
        self.assertError(*self.json("POST",f"/api/incidents/{INC}/steer",{"text":"락"}),"live_writes_required",403)
        self.assertError(*self.json("POST",f"/api/incidents/{INC}/approval",{"decisions":{"S1":"approve"}}),"live_writes_required",403)
        self.assertEqual(self.be.calls,[])
    @NEEDS_SOURCE
    def test_ask_buffered_sse(self):
        self.attach();self.login("editor")
        status,raw,hdr=self.request("POST",f"/api/incidents/{INC}/ask",{"question":"왜?"})
        self.assertEqual(status,200);self.assertTrue(hdr["Content-Type"].startswith("text/event-stream"))
        events=[(b.split("\n")[0][7:],json.loads(b.split("\n")[1][6:])) for b in raw.decode().split("\n\n") if b]
        self.assertEqual(events,[("delta",{"text":"답"}),("done",{"question":"왜?"})])
    @NEEDS_SOURCE
    def test_approval_requires_approve_role(self):
        self.attach();path=f"/api/incidents/{INC}/approval";doc={"decisions":{"S1":"approve"},"comment":"확인메모"}
        self.login("editor");self.assertError(*self.json("POST",path,doc),"forbidden",403)
        self.login("approver");status,out=self.json("POST",path,doc);self.assertEqual((status,out["ok"]),(200,True))
        events=self.audits();self.assertIn("peer_request_returned",[e for e,_ in events]);self.assertNotIn("확인메모",json.dumps(events,ensure_ascii=False))

if __name__=="__main__":unittest.main()
