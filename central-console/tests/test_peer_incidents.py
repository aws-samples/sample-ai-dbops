"""Peer incident bridge: routing, permission/flag gates and honest 503s. Never constructs the real Backend."""
from pathlib import Path
import json,os,sys,tempfile,unittest
sys.dont_write_bytecode=True
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dbops_console.peer_incidents import PeerIncidents,SseBody,SOURCES,RETRY_SECONDS
from dbops_console.errors import ConsoleError
REPO=Path(__file__).resolve().parents[2]
HAS_SOURCE=all((REPO/p).is_file() for p in SOURCES)
VIEWER={"name":"view1","role":"viewer"};EDITOR={"name":"edit1","role":"editor"}
APPROVER={"name":"appr1","role":"approver"};ADMIN={"name":"admin1","role":"admin"}
INC="INC-20261111T010203Z-0123abcd"

import functools
import subprocess


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def no_factory(module):raise AssertionError("backend must not be created")

class FakeAgent:
    def __init__(self,calls):self.calls=calls
    def live_health(self,target,engine,ctx):self.calls.append(("live_health",target,engine,ctx));return {"target_id":target,"checks":[{"value":float("nan")}]}
    def metric_series(self,data,check):self.calls.append(("metrics",check));return {"query":"up","series":[]}
    def add_steer(self,iid,text,by):self.calls.append(("steer",iid,text,by));return {"text":text,"by":by}
    def ask(self,data,question,by):
        self.calls.append(("ask",question,by));yield "delta",{"text":"답"};yield "done",{"question":question}

class FakeBackend:
    def __init__(self):
        self.calls=[];self.agent=FakeAgent(self.calls);self.journal=object()
        self.me={"Account":"111122223333","Arn":"arn:aws:sts::111122223333:assumed-role/r/u"}
        self.state_machine="arn:aws:states:us-east-1:111122223333:stateMachine:dbops-agent"
        self.targets=[{"target_id":"idm-postgresql-cluster","engine":"postgresql","kind":"cluster"}]
    def fleet(self):return [dict(t,warnings=[]) for t in self.targets]
    def incidents(self):return [{"incident_id":INC}]
    def incident(self,iid):self.calls.append(("incident",iid));return {"incident_id":iid,"meta":{}} if iid==INC else {}
    def health_ctx(self,target):return "postgresql",{"C":target}
    def start(self,target,symptom,requested_by):self.calls.append(("start",target,symptom,requested_by));return {"incident_id":INC,"outcome":"STARTED"}
    def approve(self,iid,decisions,comment):self.calls.append(("approve",iid,decisions,comment));return {"ok":True,"approved":["S1"],"rejected":[]}

class Gates(unittest.TestCase):
    def peer(self,**kw):return PeerIncidents(REPO,backend_factory=no_factory,**kw)
    def code(self,fn,*args):
        with self.assertRaises(ConsoleError) as cm:fn(*args)
        return cm.exception.status,cm.exception.code
    def test_disabled_is_503_without_loading(self):
        peer=self.peer()
        self.assertEqual(peer.status()["state"],"disabled")
        for path in ("/api/config","/api/fleet","/api/incidents",f"/api/incidents/{INC}"):
            self.assertEqual(self.code(peer.dispatch_get,path,{},VIEWER),(503,"peer_unavailable"))
        self.assertEqual(self.code(peer.dispatch_post,"/api/triage",{"text":"pg"},VIEWER),(503,"peer_unavailable"))
    def test_unknown_routes_are_404_even_when_disabled(self):
        peer=self.peer()
        for path in ("/api/lab/status","/api/lab/scenarios","/api/state","/api/fleet/x","/api/targets/a_b/health"):
            self.assertEqual(self.code(peer.dispatch_get,path,{},VIEWER),(404,"not_found"))
        for path in ("/api/lab/inject","/api/incidents/x/delete","/api/fleet"):
            self.assertEqual(self.code(peer.dispatch_post,path,{},ADMIN),(404,"not_found"))
    def test_stream_is_explicitly_unsupported(self):
        self.assertEqual(self.code(self.peer(enable_live=True).dispatch_get,f"/api/incidents/{INC}/stream",{},VIEWER),(501,"peer_stream_unsupported"))
    def test_read_requires_session_role(self):
        self.assertEqual(self.code(self.peer().dispatch_get,"/api/fleet",{},None),(403,"forbidden"))
    def test_write_permissions_checked_before_backend(self):
        peer=self.peer(enable_live=True,enable_live_writes=True)
        for path,doc in (("/api/incidents",{"target_id":"t"}),(f"/api/incidents/{INC}/steer",{"text":"x"}),(f"/api/incidents/{INC}/ask",{"question":"q"})):
            self.assertEqual(self.code(peer.dispatch_post,path,doc,VIEWER),(403,"forbidden"))
        for user in (VIEWER,EDITOR):
            self.assertEqual(self.code(peer.dispatch_post,f"/api/incidents/{INC}/approval",{"decisions":{"S1":"approve"}},user),(403,"forbidden"))
    def test_operational_writes_need_both_flags(self):
        for kw in ({"enable_live":True},{"enable_live_writes":True},{}):
            peer=self.peer(**kw)
            self.assertFalse(peer.status()["writes_enabled"])
            for path,doc,user in (("/api/incidents",{"target_id":"t"},EDITOR),(f"/api/incidents/{INC}/steer",{"text":"x"},EDITOR),
                                  (f"/api/incidents/{INC}/ask",{"question":"q"},EDITOR),(f"/api/incidents/{INC}/approval",{"decisions":{}},APPROVER)):
                self.assertEqual(self.code(peer.dispatch_post,path,doc,user),(403,"live_writes_required"))
    def test_missing_source_is_503_not_substitute(self):
        with tempfile.TemporaryDirectory() as tmp:
            peer=PeerIncidents(tmp,enable_live=True,backend_factory=no_factory)
            self.assertEqual(peer.status()["state"],"source_missing")
            status,code=self.code(peer.dispatch_get,"/api/fleet",{},VIEWER)
            self.assertEqual((status,code),(503,"peer_unavailable"))
    def test_this_repository_source_state(self):
        state=PeerIncidents(REPO,enable_live=True).status()["state"]
        self.assertEqual(state,"not_connected" if HAS_SOURCE else "source_missing")
    def test_status_codes(self):
        peer=self.peer()
        self.assertEqual(peer.status_for("/api/incidents","POST"),202)
        self.assertEqual(peer.status_for(f"/api/incidents/{INC}/approval","POST"),200)
        self.assertEqual(peer.status_for("/api/incidents"),200)

def isolated_aws_env(tmp):
    empty=str(Path(tmp)/"empty");Path(empty).write_text("")
    env={k:v for k,v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_CONFIG_FILE=empty,AWS_SHARED_CREDENTIALS_FILE=empty,AWS_REGION="us-east-1",AWS_EC2_METADATA_DISABLED="true")
    return patch.dict(os.environ,env,clear=True)

@unittest.skipUnless(HAS_SOURCE,"이 저장소에는 ai-agent/console 백엔드 원본이 없습니다(Production)")
class ReusesWorkshopConsole(unittest.TestCase):
    """Imports the unmodified ai-agent/console/server.py; only Backend() is replaced by a fake."""
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();cls.env=isolated_aws_env(cls.tmp.name);cls.env.start()
    @classmethod
    def tearDownClass(cls):cls.env.stop();cls.tmp.cleanup()
    def setUp(self):
        self.be=FakeBackend();self.modules=[]
        def factory(module):self.modules.append(module);return self.be
        self.peer=PeerIncidents(REPO,enable_live=True,enable_live_writes=True,backend_factory=factory)
    def code(self,fn,*args):
        with self.assertRaises(ConsoleError) as cm:fn(*args)
        return cm.exception.status,cm.exception.code
    def test_loads_original_module_once(self):
        self.peer.dispatch_get("/api/fleet",{},VIEWER);self.peer.dispatch_get("/api/incidents",{},VIEWER)
        self.assertEqual(len(self.modules),1)
        module=self.modules[0]
        self.assertEqual(Path(module.__file__).resolve(),(REPO/"ai-agent/console/server.py").resolve())
        self.assertTrue(hasattr(module,"Backend") and hasattr(module.agent_api,"triage"))
        self.assertEqual(self.peer.status()["state"],"connected")
    def test_config_matches_original_keys(self):
        cfg=self.peer.dispatch_get("/api/config",{},VIEWER)
        self.assertEqual(cfg,{"region":"us-east-1","account":"111122223333","caller":self.be.me["Arn"],"state_machine":"dbops-agent","lab_enabled":False})
    def test_reads(self):
        self.assertEqual(self.peer.dispatch_get("/api/fleet",{},VIEWER)[0]["target_id"],"idm-postgresql-cluster")
        self.assertEqual(self.code(self.peer.dispatch_get,"/api/prevention",{},VIEWER)[0],404)
        self.assertEqual(self.peer.dispatch_get(f"/api/incidents/{INC}",{},VIEWER)["incident_id"],INC)
        self.assertEqual(self.code(self.peer.dispatch_get,"/api/incidents/INC-20261111T010203Z-ffffffff",{},VIEWER),(404,"not_found"))
        self.assertEqual(self.code(self.peer.dispatch_get,"/api/incidents/not-an-id",{},VIEWER),(404,"not_found"))
    def test_health_known_target_and_nan(self):
        out=self.peer.dispatch_get("/api/targets/idm-postgresql-cluster/health",{},VIEWER)
        self.assertIsNone(out["checks"][0]["value"])
        json.dumps(out,allow_nan=False)
        self.assertEqual(self.code(self.peer.dispatch_get,"/api/targets/other-db/health",{},VIEWER),(404,"not_found"))
    def test_metrics_query_validation(self):
        path=f"/api/incidents/{INC}/metrics"
        self.assertEqual(self.peer.dispatch_get(path,{"check":["HC-PG-CPU"]},VIEWER)["query"],"up")
        for q in ({},{"check":["bad"]},{"check":["HC-A1","HC-B2"]}):
            self.assertEqual(self.code(self.peer.dispatch_get,path,q,VIEWER),(400,"invalid_query"))
    def test_triage_is_read_only(self):
        out=self.peer.dispatch_post("/api/triage",{"text":"postgres 가 느려요"},VIEWER)
        self.assertEqual(out["target_id"],"idm-postgresql-cluster")
        self.assertEqual(self.be.calls,[])
    def test_start_investigation(self):
        out=self.peer.dispatch_post("/api/incidents",{"target_id":"idm-postgresql-cluster","symptom":" 느림 "},EDITOR)
        self.assertEqual(out["outcome"],"STARTED");self.assertIn(("start","idm-postgresql-cluster","느림",self.be.me["Arn"]),self.be.calls)
        self.assertEqual(self.code(self.peer.dispatch_post,"/api/incidents",{"target_id":"other"},EDITOR),(400,"invalid_request"))
        self.assertEqual(self.code(self.peer.dispatch_post,"/api/incidents",{"target_id":"idm-postgresql-cluster","extra":1},EDITOR),(400,"invalid_request"))
    def test_steer_and_ask(self):
        self.assertEqual(self.peer.dispatch_post(f"/api/incidents/{INC}/steer",{"text":" 락 확인 "},EDITOR)["text"],"락 확인")
        self.assertEqual(self.code(self.peer.dispatch_post,f"/api/incidents/{INC}/steer",{"text":"x"*1001},EDITOR),(400,"invalid_request"))
        self.assertEqual(self.code(self.peer.dispatch_post,f"/api/incidents/{INC}/steer",{"text":"  "},EDITOR),(400,"invalid_request"))
        body=self.peer.dispatch_post(f"/api/incidents/{INC}/ask",{"question":"왜?"},EDITOR)
        self.assertIsInstance(body,SseBody)
        self.assertEqual(body.data.decode(),'event: delta\ndata: {"text": "답"}\n\nevent: done\ndata: {"question": "왜?"}\n\n')
        self.assertEqual(self.code(self.peer.dispatch_post,"/api/incidents/INC-20261111T010203Z-ffffffff/ask",{"question":"q"},EDITOR),(404,"not_found"))
    def test_approval(self):
        path=f"/api/incidents/{INC}/approval"
        out=self.peer.dispatch_post(path,{"decisions":{"S1":"approve","S2":"reject"},"comment":"ok"},APPROVER)
        self.assertTrue(out["ok"]);self.assertIn(("approve",INC,{"S1":"approve","S2":"reject"},"ok"),self.be.calls)
        for bad in ({"decisions":{"X1":"approve"}},{"decisions":{"S1":"yes"}},{"decisions":[]},{"decisions":{f"S{i}":"reject" for i in range(1,10)}|{"S0":"reject"}}):
            self.assertEqual(self.code(self.peer.dispatch_post,path,bad,APPROVER),(400,"invalid_request"))
    def test_fake_matches_original_backend_signatures(self):
        import inspect
        module=self.peer._load_module()
        for name in ("start","approve","health_ctx","incident"):
            original=inspect.signature(getattr(module.Backend,name))
            fake=[p for p in inspect.signature(getattr(FakeBackend,name)).parameters if p!="self"]
            required=[p for p,v in original.parameters.items() if p!="self" and v.default is inspect.Parameter.empty]
            self.assertEqual(len(fake),len(required),(name,fake,required))
    def test_original_siblings_load_by_path(self):
        module=self.peer._load_module()
        for name in ("agent_api","tool_view","web_auth","module_gateway"):
            self.assertEqual(Path(sys.modules[name].__file__).resolve(),(REPO/"ai-agent/console"/(name+".py")).resolve())
            self.assertIs(getattr(module,name),sys.modules[name])
    def test_backend_errors_are_502(self):
        self.be.fleet=lambda:(_ for _ in ()).throw(RuntimeError("AccessDenied"))
        self.assertEqual(self.code(self.peer.dispatch_get,"/api/fleet",{},VIEWER),(502,"peer_backend_error"))

@unittest.skipUnless(HAS_SOURCE,"이 저장소에는 ai-agent/console 백엔드 원본이 없습니다(Production)")
class ConnectFailure(unittest.TestCase):
    def test_failure_is_503_and_retried_after_backoff(self):
        now=[0.0];calls=[]
        def factory(module):calls.append(1);raise SystemExit("에이전트 스택 Export 가 없습니다")
        with tempfile.TemporaryDirectory() as tmp,isolated_aws_env(tmp):
            peer=PeerIncidents(REPO,enable_live=True,backend_factory=factory,clock=lambda:now[0])
            for _ in range(2):
                with self.assertRaises(ConsoleError) as cm:peer.dispatch_get("/api/fleet",{},VIEWER)
                self.assertEqual(cm.exception.status,503)
            self.assertEqual(len(calls),1);self.assertEqual(peer.status()["state"],"failed")
            now[0]+=RETRY_SECONDS+1
            with self.assertRaises(ConsoleError):peer.dispatch_get("/api/fleet",{},VIEWER)
            self.assertEqual(len(calls),2)

LEAK_MARKER="AKIAEXAMPLESECRET password=hunter2-very-secret"

@unittest.skipUnless(HAS_SOURCE,"이 저장소에는 ai-agent/console 백엔드 원본이 없습니다(Production)")
class MasksRawExceptions(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=isolated_aws_env(self.tmp.name);env.start();self.addCleanup(env.stop)
    def caught(self,fn,*args):
        with self.assertRaises(ConsoleError) as cm:fn(*args)
        self.assertNotIn("hunter2",cm.exception.message);self.assertNotIn("AKIA",cm.exception.message)
        return cm.exception
    def test_connect_failure_shows_type_only(self):
        def factory(module):raise SystemExit(LEAK_MARKER)
        peer=PeerIncidents(REPO,enable_live=True,backend_factory=factory)
        self.assertIn("SystemExit",self.caught(peer.dispatch_get,"/api/fleet",{},VIEWER).message)
        self.assertIn("SystemExit",self.caught(peer.dispatch_get,"/api/fleet",{},VIEWER).message)
        self.assertNotIn("hunter2",json.dumps(peer.status(),ensure_ascii=False))
    def test_call_failures_show_type_only(self):
        be=FakeBackend();peer=PeerIncidents(REPO,enable_live=True,enable_live_writes=True,backend_factory=lambda m:be)
        def boom(exc):
            def f(*a):raise exc
            return f
        be.fleet=boom(RuntimeError(LEAK_MARKER));e=self.caught(peer.dispatch_get,"/api/fleet",{},VIEWER)
        self.assertEqual((e.status,e.code),(502,"peer_backend_error"));self.assertIn("RuntimeError",e.message)
        be.incidents=boom(ValueError(LEAK_MARKER));e=self.caught(peer.dispatch_get,"/api/incidents",{},VIEWER)
        self.assertEqual((e.status,e.code),(400,"invalid_request"))
        be.approve=boom(RuntimeError(LEAK_MARKER));self.caught(peer.dispatch_post,f"/api/incidents/{INC}/approval",{"decisions":{"S1":"approve"}},APPROVER)
    def test_ask_error_event_masked(self):
        be=FakeBackend();peer=PeerIncidents(REPO,enable_live=True,enable_live_writes=True,backend_factory=lambda m:be)
        def ask(data,question,by):
            yield "tool",{"name":"x"};yield "error",{"error":"ClientError: "+LEAK_MARKER}
        be.agent.ask=ask
        body=peer.dispatch_post(f"/api/incidents/{INC}/ask",{"question":"q"},EDITOR)
        self.assertEqual(body.events,[("tool",{"name":"x"}),("error",{"error":"후속 질문 실패(ClientError)."})])
        self.assertNotIn(b"hunter2",body.data)
        be.agent.ask=lambda d,q,b:iter([("error",{"error":"Harness Export 가 없습니다 "+LEAK_MARKER})])
        self.assertEqual(peer.dispatch_post(f"/api/incidents/{INC}/ask",{"question":"q"},EDITOR).events,[("error",{"error":"후속 질문 실패."})])

class NoClientWithoutLive(unittest.TestCase):
    """Fresh interpreter: inspection and every route without --enable-live must not import boto3 or the peer sources."""
    def test_no_import_or_client(self):
        import subprocess
        script=r"""
import sys,json
sys.path.insert(0,sys.argv[1])
from dbops_console.peer_incidents import PeerIncidents
from dbops_console.errors import ConsoleError
inc="INC-20261111T010203Z-0123abcd";admin={"name":"admin1","role":"admin"}
codes=[]
for live in (False,):
    peer=PeerIncidents(sys.argv[2],enable_live=live,enable_live_writes=True)
    peer.status()
    for p in ("/api/config","/api/fleet","/api/incidents","/api/targets/a-1/health","/api/incidents/"+inc,"/api/incidents/"+inc+"/metrics","/api/incidents/"+inc+"/stream"):
        try:peer.dispatch_get(p,{"check":["HC-A1"]},admin)
        except ConsoleError as e:codes.append(e.status)
    for p,d in (("/api/triage",{"text":"x"}),("/api/incidents",{"target_id":"t"}),("/api/incidents/"+inc+"/steer",{"text":"x"}),("/api/incidents/"+inc+"/ask",{"question":"q"}),("/api/incidents/"+inc+"/approval",{"decisions":{}})):
        try:peer.dispatch_post(p,d,admin)
        except ConsoleError as e:codes.append(e.status)
PeerIncidents(sys.argv[2],enable_live=True).status()
loaded=sorted(m for m in sys.modules if m.split(".")[0] in {"boto3","botocore","agent_api","tool_view","web_auth","cognito_jwt","dbops_peer_incident_server"})
print(json.dumps({"codes":codes,"loaded":loaded}))
"""
        out=_run_fixed([sys.executable,"-c",script,str(Path(__file__).resolve().parents[1]),str(REPO)],capture_output=True,text=True,timeout=60)
        self.assertEqual(out.returncode,0,out.stderr)
        result=json.loads(out.stdout)
        self.assertEqual(result["loaded"],[])
        self.assertEqual(result["codes"],[503]*6+[501]+[503]+[403]*4)

if __name__=="__main__":unittest.main()
