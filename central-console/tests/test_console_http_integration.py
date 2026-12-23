"""Real loopback HTTP and repository-file integration. No cloud/DB clients or live writes."""
from pathlib import Path
import http.client,json,shutil,sys,tempfile,threading,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
ROOT=Path(__file__).resolve().parents[2]
LOGIN_PW = "Local-test-password-123"   # test-only login fixture
PG_CRED_REF = "manual-http-pg"   # Secrets Manager secret NAME (reference only, no secret value)
sys.path.insert(0,str(ROOT/"scripts/lib"))
from dbops_console.auth import Auth,password_hash
from dbops_console.store import Store
from dbops_console.service import Service
from dbops_console.server import Server
from dbops_console import targets


def tearDownModule():
    """Each test copies scripts/lib (dbops_manual/dbops_retirement) into a deleted-after-test
    temp repo and drives it through Service, which calls targets.* on that temp path. Re-bind to
    the real checkout afterward so a later suite that imports dbops_manual/dbops_retirement
    directly does not inherit a stale, deleted-directory module (see test_console_targets.py's
    setUpModule/tearDownModule for the same guard)."""
    targets.catalog(str(ROOT))

class RealHTTPIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.hashed=password_hash("Local-test-password-123")
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/ROOT.name;self.repo.mkdir()
        for folder in ("custom-metrics","scripts","ai-agent/security","ai-agent/config","ai-agent/policies","ai-agent/policy","ai-agent/tools","central-console"):
            source=ROOT/folder
            # Backend fixtures need source/configuration, not installed frontend
            # dependencies or Vite output. Copying node_modules for every HTTP
            # case makes a normal developer checkout needlessly slow.
            if source.is_dir():shutil.copytree(source,self.repo/folder,dirs_exist_ok=True,ignore=shutil.ignore_patterns("__pycache__",".pytest_cache","*.sqlite3","private-state","node_modules","dist"))
        for name in ("config.yaml","deploy.sh"):
            if (ROOT/name).is_file():shutil.copy2(ROOT/name,self.repo/name)
        self.store=Store(Path(self.tmp.name)/"state/console.sqlite3",self.repo)
        with self.store.transaction() as db:
            for role in ("admin","viewer","editor","approver"):db.execute("INSERT INTO users VALUES(?,?,?)",(role,role,self.hashed))
        self.app=Service(self.repo,self.store)
        self.server=Server(("127.0.0.1",0),self.app,Auth(self.store),self.repo/"central-console/web","http://127.0.0.1")
        self.port=self.server.server_address[1];self.origin="http://127.0.0.1:"+str(self.port);self.server.origin=self.origin
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.addCleanup(self.stop)
        self.cookie="";self.csrf="";self.login("admin")
    def stop(self):self.server.shutdown();self.server.server_close();self.thread.join(3)
    def request(self,method,path,doc=None):
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=15)
        headers={"Origin":self.origin,"Content-Type":"application/json","Cookie":self.cookie,"X-CSRF-Token":self.csrf}
        conn.request(method,path,json.dumps(doc) if doc is not None else None,headers)
        response=conn.getresponse();raw=response.read();status=response.status;hdr=dict(response.getheaders());conn.close()
        return status,json.loads(raw),hdr
    def login(self,role):
        status,result,headers=self.request("POST","/api/login",{"username":role,"password":LOGIN_PW})
        self.assertEqual(status,200,result);self.cookie=headers["Set-Cookie"].split(";")[0];self.csrf=result["csrf_token"]
    def state(self):
        status,result,_=self.request("GET","/api/state");self.assertEqual(status,200,result);return result
    def draft(self,section,payload):
        state=self.state();status,result,_=self.request("POST","/api/changes",{"section":section,"payload":payload,"base_revision":state["revision"],"reason":"local HTTP verification"})
        self.assertEqual(status,201,result);return result["change"]
    def save(self,change):
        for action in ("approve","apply"):
            status,result,_=self.request("POST","/api/changes/"+change["id"]+"/"+action,{"reason":"local HTTP verification"})
            self.assertEqual(status,200,result)
        self.assertEqual(result["change"]["status"],"saved_local");self.assertEqual(result["change"]["live_status"],"not_applied")
        return result["change"]
    def test_real_state_no_fictional_runtime(self):
        state=self.state();self.assertEqual(set(state["sections"]),{"intervals","scripts","targets","settings","policies","connections"})
        self.assertFalse(state["project"]["live_enabled"]);self.assertFalse(state["project"]["live_writes_enabled"])
        self.assertEqual(state["usage"]["status"],"unavailable");self.assertEqual(state["executions"]["items"],[])
    def test_interval_approve_save_readback_and_rollback(self):
        before=self.state()["sections"]["intervals"]
        payload={k:before[k] for k in ("realtime","standard","deep","daily")};payload["realtime"]=11 if before["realtime"]!=11 else 12
        c=self.draft("intervals",payload);self.assertEqual(self.state()["sections"]["intervals"]["realtime"],before["realtime"])
        self.save(c);self.assertEqual(self.state()["sections"]["intervals"]["realtime"],payload["realtime"])
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/deploy",{"reason":"must not run cloud"});self.assertEqual(status,403,result)
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/rollback",{"base_revision":1,"reason":"restore local configuration"})
        self.assertEqual(status,200,result);self.save(result["change"])
        self.assertEqual(self.state()["sections"]["intervals"]["realtime"],before["realtime"])
    def test_custom_original_comment_edit_and_invalid_query(self):
        row=next(x for x in self.state()["sections"]["scripts"] if x["editable"] and x["engine"]=="mysql")
        self.save(self.draft("scripts",{"path":row["path"],"content":row["content"]+"\n# local HTTP read-only review\n"}))
        self.assertTrue((self.repo/row["path"]).read_text(encoding="utf8").endswith("# local HTTP read-only review\n"))
        status,result,_=self.request("POST","/api/changes",{"section":"scripts","payload":{"path":"../outside","content":"SELECT 1"},"base_revision":1,"reason":"invalid path regression"})
        self.assertEqual(status,400,result)
    def test_connections_and_dashboard_query(self):
        payload=self.state()["sections"]["connections"]
        payload.update(grafana_url="https://grafana.example.test",grafana_dashboards=[{"title":"Explicit test dashboard","url":"https://grafana.example.test/d/local-test","db_variable":"var-db_instance"}])
        self.save(self.draft("connections",payload))
        status,result,_=self.request("GET","/api/dashboard-link?index=0&target=db-one&from=now-6h&to=now")
        self.assertEqual(status,200,result);self.assertIn("var-db_instance=db-one",result["url"])
    def test_role_and_stale_revision_over_http(self):
        before=self.state()["sections"]["intervals"];payload={k:before[k] for k in ("realtime","standard","deep","daily")};payload["realtime"]=12
        c=self.draft("intervals",payload)
        self.login("viewer");status,result,_=self.request("POST","/api/changes/"+c["id"]+"/approve",{"reason":"viewer cannot approve"});self.assertEqual(status,403,result)
        self.login("approver");status,result,_=self.request("POST","/api/changes/"+c["id"]+"/approve",{"reason":"review approved"});self.assertEqual(status,200,result)
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/apply",{"reason":"approver cannot apply"});self.assertEqual(status,403,result)
        self.login("admin");status,result,_=self.request("POST","/api/changes/"+c["id"]+"/apply",{"reason":"apply local files"});self.assertEqual(status,200,result)
        payload["realtime"]=13
        status,result,_=self.request("POST","/api/changes",{"section":"intervals","payload":payload,"base_revision":0,"reason":"stale revision regression"});self.assertEqual(status,409,result)

    def test_manual_target_register_remove_restore(self):
        target={"id":"onprem-http-pg","engine":"postgresql","host":"10.25.0.10","port":5432,"database":"postgres","secret_name":PG_CRED_REF,"grade":"gold"}
        c=self.draft("targets",{"operation":"register","target":target})
        self.assertFalse(c["plan"].get("live_supported",False))
        self.save(c);rows=self.state()["sections"]["targets"]
        self.assertEqual([x["id"] for x in rows],[target["id"]]);self.assertEqual(rows[0]["status"],"registered_local")
        removal=self.draft("targets",{"operation":"remove","id":target["id"]})
        self.assertTrue(all(r["action"]=="preserve" for r in removal["plan"]["resources"] if r["kind"]=="secrets"))
        self.save(removal);self.assertEqual(self.state()["sections"]["targets"],[])
        status,result,_=self.request("POST","/api/changes/"+removal["id"]+"/rollback",{"base_revision":2,"reason":"restore local target"})
        self.assertEqual(status,200,result);self.save(result["change"])
        self.assertEqual(self.state()["sections"]["targets"][0]["id"],target["id"])
    def test_platform_typed_setting_roundtrip(self):
        # ai_trigger.* rows are editable only when their reader (ai-agent/trigger/config.py) is in the repo.
        (self.repo/"ai-agent/trigger").mkdir(parents=True,exist_ok=True)
        shutil.copy2(ROOT/"ai-agent/trigger/config.py",self.repo/"ai-agent/trigger/config.py")
        rows=self.state()["sections"]["settings"]
        row=next(x for x in rows if x["editable"] and x["type"] in ("boolean","bool"))
        value=not row["value"]
        self.save(self.draft("settings",{"values":{row["key"]:value}}))
        actual=next(x for x in self.state()["sections"]["settings"] if x["key"]==row["key"])
        self.assertEqual(actual["value"],value)
    def test_policy_overlay_roundtrip_and_human_only(self):
        rows=self.state()["sections"]["policies"]
        row=next(x for x in rows if "report_only" in x["allowed_modes"] and x["mode"]!="report_only")
        self.save(self.draft("policies",{"engine":row["engine"],"action":row["action"],"mode":"report_only"}))
        actual=next(x for x in self.state()["sections"]["policies"] if x["engine"]==row["engine"] and x["action"]==row["action"])
        self.assertEqual(actual["mode"],"report_only")
        locked=next(x for x in rows if not x["allowed_modes"])
        status,result,_=self.request("POST","/api/changes",{"section":"policies","payload":{"engine":locked["engine"],"action":locked["action"],"mode":"auto"},"base_revision":1,"reason":"forbidden action regression"})
        self.assertEqual(status,400,result)
    def test_out_of_range_and_daily_enable_blocked(self):
        before=self.state()["sections"]["intervals"]
        for patch in ({"realtime":0},{"realtime":61},{"standard":61},{"deep":25},{"daily":{**before["daily"],"enabled":True}}):
            payload={k:before[k] for k in ("realtime","standard","deep","daily")};payload.update(patch)
            status,result,_=self.request("POST","/api/changes",{"section":"intervals","payload":payload,"base_revision":0,"reason":"invalid interval regression"})
            self.assertEqual(status,400,result)
    def test_explicit_deployment_uses_readback_not_command_exit(self):
        from unittest.mock import patch
        c=self.save(self.draft("intervals",{"realtime":12}))
        self.app.live_enabled=True;self.app.live_writes_enabled=True;self.app.runner=lambda *a,**kw:{"returncode":0,"stdout":"","stderr":""}
        with patch("dbops_console.apply_config.execute",return_value={"status":"failed","steps":[{"stdout_tail":"secret remote data","stderr_tail":"PRIVATE_REMOTE_STDERR_SENTINEL"}],"readback":[{"stdout_tail":"secret readback data","stderr_tail":"PRIVATE_READBACK_STDERR_SENTINEL"}]}):
            status,result,_=self.request("POST","/api/changes/"+c["id"]+"/deploy",{"reason":"injected mock failure"})
        self.assertEqual(status,200,result);self.assertEqual(result["change"]["live_status"],"failed")
        for private_output in ("secret remote data","secret readback data","PRIVATE_REMOTE_STDERR_SENTINEL","PRIVATE_READBACK_STDERR_SENTINEL"):
            self.assertNotIn(private_output,json.dumps(result))
        self.assertEqual(result["change"]["deploy_result"],{"status":"failed","steps":[{}],"readback":[{}]})
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/deploy",{"reason":"no duplicate deploy"})
        self.assertEqual(status,409,result)

    def script_draft(self):
        row=next(x for x in self.state()["sections"]["scripts"] if x["editable"] and x["engine"]=="mysql")
        return self.draft("scripts",{"path":row["path"],"content":row["content"]+"\n# approved whole-engine publish\n"})
    def drift_other_tier(self,change):
        other=next(p for p in change["plan"]["source_bindings"] if p.startswith("custom-metrics/mysql/") and p!=self.store.get(change["id"])["payload"]["path"] and "/sql-exporter/" not in p)
        path=self.repo/other;path.write_text(path.read_text(encoding="utf8")+"\n# unapproved concurrent source\n",encoding="utf8")
    def test_script_whole_engine_drift_before_save_is_refused(self):
        c=self.script_draft();self.drift_other_tier(c)
        status,_,_=self.request("POST","/api/changes/"+c["id"]+"/approve",{"reason":"reviewed original plan"});self.assertEqual(status,200)
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/apply",{"reason":"must reject source drift"})
        self.assertEqual(status,409,result);self.assertEqual(result["error"]["code"],"plan_changed")
    def test_script_whole_engine_drift_after_save_is_refused(self):
        c=self.save(self.script_draft());self.drift_other_tier(c)
        self.app.live_enabled=True;self.app.live_writes_enabled=True;self.app.runner=lambda *a,**k:self.fail("drift reached runner")
        status,result,_=self.request("POST","/api/changes/"+c["id"]+"/deploy",{"reason":"must reject source drift"})
        self.assertEqual(status,409,result);self.assertEqual(result["error"]["code"],"plan_changed")
        self.assertEqual(self.store.get(c["id"])["live_status"],"not_applied")
    def test_script_publish_uses_approved_plan_and_stays_pending(self):
        from unittest.mock import patch
        c=self.save(self.script_draft());self.app.live_enabled=True;self.app.live_writes_enabled=True
        self.app.runner=lambda *a,**k:self.fail("mock execution only")
        with patch("dbops_console.apply_config.execute",return_value={"status":"published_pending","readback":[]}) as execute:
            status,result,_=self.request("POST","/api/changes/"+c["id"]+"/deploy",{"reason":"mock publish boundary"})
        self.assertEqual(status,200,result);self.assertEqual(result["change"]["live_status"],"published_pending")
        self.assertEqual(execute.call_args.args[0],self.store.get(c["id"])["plan"])
        self.assertEqual(result["change"]["status"],"saved_local")

if __name__=="__main__":unittest.main()
