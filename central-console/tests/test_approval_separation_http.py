from pathlib import Path
import sys, http.client, json, tempfile, threading, unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store


class IndependentApprovalHTTP(unittest.TestCase):
    def test_authenticated_server_refuses_author_then_allows_other_reviewer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            repo=root/"repo"
            repo.mkdir()
            target=repo/"x.yaml"
            target.write_text("old\n", encoding="utf-8")
            store=Store(root/"state/console.sqlite3",repo,require_independent_approval=True)
            login_pw="Local-test-password-123"
            hashed=password_hash(login_pw)
            with store.transaction() as db:
                for name,role in (("author","admin"),("reviewer","approver")):
                    db.execute("INSERT INTO users VALUES(?,?,?)",(name,role,hashed))
            app=Service(repo,store)
            def plan(section,payload):
                before=target.read_text(encoding="utf-8")
                return [{"path":"x.yaml","before_text":before,"after_text":payload["value"]}],{"value":before},{}
            with patch.object(app,"plan",side_effect=plan):
                server=Server(("127.0.0.1",0),app,Auth(store),repo,"http://127.0.0.1")
                origin="http://127.0.0.1:"+str(server.server_address[1])
                server.origin=origin
                thread=threading.Thread(target=server.serve_forever,daemon=True)
                thread.start()
                cookie,csrf="",""
                def request(path,doc):
                    connection=http.client.HTTPConnection("127.0.0.1",server.server_address[1],timeout=10)
                    try:
                        connection.request("POST",path,json.dumps(doc),{"Origin":origin,"Content-Type":"application/json","Cookie":cookie,"X-CSRF-Token":csrf})
                        response=connection.getresponse()
                        return response.status,json.loads(response.read()),dict(response.getheaders())
                    finally:
                        connection.close()
                def login(name):
                    status,body,headers=request("/api/login",{"username":name,"password":login_pw})
                    self.assertEqual(status,200,body)
                    return headers["Set-Cookie"].split(";")[0],body["csrf_token"]
                try:
                    cookie,csrf=login("author")
                    status,body,_=request("/api/changes",{"section":"settings","payload":{"value":"new\n"},"base_revision":0,"reason":"HTTP change review"})
                    self.assertEqual(status,201,body)
                    change=body["change"]
                    self.assertEqual(change["approval_policy"],"independent_required")
                    url="/api/changes/"+change["id"]
                    status,body,_=request(url+"/approve",{"reason":"author cannot approve"})
                    self.assertEqual((status,body["error"]["code"]),(403,"independent_approval_required"))
                    self.assertEqual(target.read_text(encoding="utf-8"),"old\n")
                    cookie,csrf=login("reviewer")
                    status,body,_=request(url+"/approve",{"reason":"other reviewer approved"})
                    self.assertEqual(status,200,body)
                    self.assertEqual(body["change"]["approved_by"],"reviewer")
                    cookie,csrf=login("author")
                    status,body,_=request(url+"/apply",{"reason":"save independently approved"})
                    self.assertEqual(status,200,body)
                    self.assertEqual(target.read_text(encoding="utf-8"),"new\n")
                    self.assertIn("change_approval_refused",[a["event"] for a in store.audits()])
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(3)


if __name__=="__main__":
    unittest.main()
