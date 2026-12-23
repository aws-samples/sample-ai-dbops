"""Offline backend invariants; real HTTP tests bind only loopback."""
from pathlib import Path
import http.client
from http_boundary_assertions import assert_header_refused
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
LOGIN_PW = "Test-only-password-123"   # test-only login fixture
sys.path.insert(0,str(ROOT))
from dbops_console.auth import Auth,require,password_hash,verify_password
from dbops_console.errors import ConsoleError
from dbops_console.store import Store,safe_path
from dbops_console.server import Server
from dbops_console import connections
from dbops_console.usage import Usage,QUERIES

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/"repo";self.repo.mkdir();self.path=self.repo/"config.yaml";self.path.write_text("x: 1\n")
        self.store=Store(Path(self.tmp.name)/"state/console.sqlite3",self.repo)
    def draft(self):return self.store.draft("admin","test",{},0,"test reason",[{"path":"config.yaml","before_text":"x: 1\n","after_text":"x: 2\n"}])
    def test_apply_requires_approval(self):
        c=self.draft()
        with self.assertRaises(ConsoleError):self.store.apply(c['id'],'admin','apply reason',lambda _:None)
        self.assertEqual(self.path.read_text(),"x: 1\n")
    def test_full_flow_journal_and_readback(self):
        c=self.draft();self.store.approve(c['id'],'approver','reviewed')
        out=self.store.apply(c['id'],'admin','apply now',lambda _:None)
        self.assertEqual(out['status'],'saved_local');self.assertEqual(out['live_status'],'not_applied')
        self.assertEqual(self.path.read_text(),"x: 2\n");self.assertEqual(self.store.revision(),1)
        self.assertEqual(len(self.store.audits()),4)
        self.assertNotIn('files',out);self.assertNotIn('payload',out)
    def test_other_draft_stales_after_apply(self):
        a=self.draft();b=self.draft();self.store.approve(a['id'],'admin','reviewed');self.store.apply(a['id'],'admin','apply now',lambda _:None)
        with self.assertRaises(ConsoleError):self.store.approve(b['id'],'admin','reviewed')
    def test_external_edit_refused_no_overwrite(self):
        c=self.draft();self.store.approve(c['id'],'admin','reviewed');self.path.write_text('external')
        with self.assertRaises(ConsoleError):self.store.apply(c['id'],'admin','apply now',lambda _:None)
        self.assertEqual(self.path.read_text(),'external')
    def test_failed_partial_apply_requires_recovery(self):
        c=self.draft();self.store.approve(c['id'],'admin','reviewed')
        with patch('dbops_console.store.atomic_text',side_effect=OSError('offline failure')):
            with self.assertRaises(ConsoleError):self.store.apply(c['id'],'admin','apply now',lambda _:None)
        self.assertEqual(self.store.get(c['id'])['status'],'recovery_required')
        with self.assertRaises(ConsoleError):self.draft()
        with self.assertRaises(ConsoleError) as refused:self.store.recover(c['id'],'operator')
        self.assertEqual(refused.exception.code,'recovery_ownership_unproven')
        self.assertEqual(self.path.read_text(),'x: 1\n')
        self.assertEqual(self.store.get(c['id'])['status'],'recovery_required')
        with self.assertRaises(ConsoleError):self.draft()
    def test_recovery_refuses_unrelated_external_edit(self):
        c=self.draft()
        with self.store.transaction() as db:
            full=self.store.get(c['id'],db);full['status']='applying';self.store.put(db,full)
        self.path.write_text('not in journal')
        with self.assertRaises(ConsoleError):self.store.recover(c['id'],'operator')
        self.assertEqual(self.path.read_text(),'not in journal')
    def test_paths_and_size(self):
        for path in ('../other','C:/other','/etc/passwd','a/../../bad','.git/config','a\\b'):
            with self.subTest(path=path),self.assertRaises(ConsoleError):safe_path(self.repo,path)
        with self.assertRaises(ConsoleError):self.store.draft('a','test',{},False,'valid',[{'path':'x','before_text':None,'after_text':'ok'}])
    def test_revalidation_required_before_journal(self):
        c=self.draft();self.store.approve(c['id'],'admin','reviewed')
        def refused(_):raise ConsoleError('changed_policy','no')
        with self.assertRaises(ConsoleError):self.store.apply(c['id'],'admin','apply now',refused)
        self.assertEqual(self.store.get(c['id'])['status'],'approved')

    def test_state_directory_bound_to_repository(self):
        other=Path(self.tmp.name)/"other";other.mkdir()
        with self.assertRaises(ConsoleError):Store(self.store.path,other)

    def test_diff_does_not_disclose_adjacent_secret(self):
        self.path.write_text("password: private-secret\nx: 1\n")
        c=self.store.draft("admin","test",{},0,"change x",[{"path":"config.yaml","before_text":self.path.read_text(),"after_text":"password: private-secret\nx: 2\n"}])
        self.assertNotIn("private-secret",json.dumps(c))

    def test_live_execution_journal_and_duplicate_block(self):
        c=self.draft();self.store.approve(c["id"],"admin","approved")
        self.store.apply(c["id"],"admin","save locally",lambda _:None)
        self.store.begin_deploy(c["id"],"admin","approved deployment")
        with self.assertRaises(ConsoleError):self.store.begin_deploy(c["id"],"admin","duplicate deployment")
        with self.assertRaises(ConsoleError):self.store.draft("a","test",{},1,"new change",[{"path":"config.yaml","before_text":"x: 2\n","after_text":"x: 3\n"}])
        result=self.store.finish_deploy(c["id"],"admin",{"status":"verified"})
        self.assertEqual(result["live_status"],"verified")
        with self.assertRaises(ConsoleError):self.store.begin_deploy(c["id"],"admin","repeat deployment")

    def test_partial_readback_remains_partial(self):
        c=self.draft();self.store.approve(c["id"],"approver","reviewed change")
        self.store.apply(c["id"],"admin","save local",lambda c:None)
        self.store.begin_deploy(c["id"],"admin","readback review")
        result=self.store.finish_deploy(c["id"],"admin",{"status":"partial","evidence":{"partial":1,"exact":0}})
        self.assertEqual(result["live_status"],"partial")
        self.assertEqual(result["deploy_result"]["evidence"]["exact"],0)

    def test_unproved_applied_status_is_not_verified(self):
        c=self.draft();self.store.approve(c["id"],"admin","approved")
        self.store.apply(c["id"],"admin","save locally",lambda _:None)
        self.store.begin_deploy(c["id"],"admin","approved deployment")
        result=self.store.finish_deploy(c["id"],"admin",{"status":"applied"})
        self.assertEqual(result["live_status"],"failed")

    def test_two_store_instances_serialize_apply(self):
        c=self.draft();self.store.approve(c["id"],"admin","approved")
        second=Store(self.store.path,self.repo)
        started=threading.Event();proceed=threading.Event();errors=[]
        from dbops_console.store import atomic_text
        def delayed(path,text):
            started.set();self.assertTrue(proceed.wait(3));atomic_text(path,text)
        def apply():
            try:self.store.apply(c["id"],"admin","save locally",lambda _:None)
            except Exception as exc:errors.append(exc)
        with patch("dbops_console.store.atomic_text",side_effect=delayed):
            thread=threading.Thread(target=apply);thread.start()
            self.assertTrue(started.wait(3))
            try:
                with self.assertRaises(ConsoleError):second.apply(c["id"],"admin","duplicate",lambda _:None)
            finally:proceed.set();thread.join(3)
        self.assertEqual(errors,[])


class AuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.hashed=password_hash('Test-only-password-123')
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'state.db',self.tmp.name);self.clock=[1000.0];self.auth=Auth(self.store,clock=lambda:self.clock[0])
        with self.store.transaction() as db:db.execute('INSERT INTO users VALUES(?,?,?)',('admin','admin',self.hashed))
    def test_hash_unique_and_verifies(self):
        self.assertTrue(verify_password('Test-only-password-123',self.hashed));self.assertFalse(verify_password('wrong',self.hashed))
        self.assertNotEqual(self.hashed,password_hash('Test-only-password-123'))
    def test_session_expiry_and_logout(self):
        token,result=self.auth.login('admin','Test-only-password-123','127.0.0.1')
        self.assertEqual(self.auth.session(token)['user']['role'],'admin')
        self.clock[0]+=3601
        with self.assertRaises(ConsoleError):self.auth.session(token)
        token,_=self.auth.login('admin','Test-only-password-123','127.0.0.1');self.auth.logout(token)
        with self.assertRaises(ConsoleError):self.auth.session(token)
    def test_rate_limit(self):
        for _ in range(5):
            with self.assertRaises(ConsoleError) as ctx:self.auth.login('admin','wrong','127.0.0.1')
            self.assertEqual(ctx.exception.status,401)
        with self.assertRaises(ConsoleError) as ctx:self.auth.login('admin','Test-only-password-123','127.0.0.1')
        self.assertEqual(ctx.exception.status,429)
    def test_concurrent_login_attempts_reserved_before_hash(self):
        from concurrent.futures import ThreadPoolExecutor
        gate=threading.Barrier(5)
        def verify(*args):gate.wait(timeout=5);return False
        def login(_):
            try:self.auth.login("admin","wrong","127.0.0.1")
            except ConsoleError as exc:return exc.status
        with patch("dbops_console.auth.verify_password",side_effect=verify):
            with ThreadPoolExecutor(max_workers=12) as pool:codes=list(pool.map(login,range(12)))
        self.assertEqual(codes.count(401),5);self.assertEqual(codes.count(429),7)
        with self.store.transaction() as db:count=db.execute("SELECT failures FROM login_limits").fetchone()[0]
        self.assertEqual(count,5)

    def test_role_permissions(self):
        allowed={'viewer':{'read'},'editor':{'read','draft','refresh'},'approver':{'read','approve','refresh'},'admin':{'read','draft','approve','apply','refresh'}}
        for role in allowed:
            for permission in ('read','draft','approve','apply','refresh'):
                with self.subTest(role=role,permission=permission):
                    if permission in allowed[role]:require({'role':role},permission)
                    else:
                        with self.assertRaises(ConsoleError):require({'role':role},permission)
    def test_credentials_not_audited(self):
        self.auth.login('admin','Test-only-password-123','127.0.0.1')
        self.assertNotIn('Test-only-password',json.dumps(self.store.audits()))

class LinkUsageTests(unittest.TestCase):
    def test_malicious_urls(self):
        for url in ('javascript:alert(1)','http://example.com','https://user:pass@example.com','https://example.com:444','https://example.com/?token=secret','https://example.com\\evil','https://example.com/\nheader'):
            with self.subTest(url=url),self.assertRaises(ConsoleError):connections.checked_url(url)
        with self.assertRaises(ConsoleError):connections.checked_url('https://console.aws.amazon.com.evil.test',True)
    def test_dashboard_target_encoded_and_time(self):
        url=connections.dashboard_link({'url':'https://grafana.example.com/d/known','db_variable':'var-db_instance'},'db-one')
        self.assertIn('var-db_instance=db-one',url)
        with self.assertRaises(ConsoleError):connections.dashboard_link({'url':'https://grafana.example.com'},'bad&target=all')
    def test_usage_no_live_no_calls(self):
        def fail(_):self.fail('network disabled')
        result=Usage('https://metrics.example.com',False,fail).read();self.assertEqual(result['status'],'unavailable');self.assertEqual(result['items'],[])
    def test_usage_valid_zero_distinct_from_missing(self):
        def transport(q):return {'status':'success','data':{'result':[{'value':[time.time(),'0']}]}}
        result=Usage('https://metrics.example.com',True,transport).read()
        self.assertEqual(result['status'],'ok');self.assertTrue(all(i['value']==0 for i in result['items']))
        for result_value in ([],[{'value':[0,'12']}],[{'value':[time.time(),'NaN']}],[{'value':[time.time(),'-1']}]):
            with self.subTest(result=result_value):
                result=Usage('https://metrics.example.com',True,lambda q:{'status':'success','data':{'result':result_value}}).read()
                self.assertEqual(result['status'],'unavailable');self.assertTrue(all(i['value'] is None for i in result['items']))

class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.hashed=password_hash('Test-only-password-123')
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);self.store=Store(root/'state.db',root)
        with self.store.transaction() as db:db.execute('INSERT INTO users VALUES(?,?,?)',('admin','admin',self.hashed))
        for name in ('index.html','app.js','styles.css'):(root/name).write_text('local test')
        class App:
            live_enabled=False
            def state(s,u):return {'project':{'live_enabled':False},'revision':0}
        self.server=Server(('127.0.0.1',0),App(),Auth(self.store),root,'http://127.0.0.1')
        self.port=self.server.server_address[1];self.origin='http://127.0.0.1:'+str(self.port);self.server.origin=self.origin
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.addCleanup(self.stop)
    def stop(self):self.server.shutdown();self.server.server_close();self.thread.join(timeout=3)
    def request(self,method,path,doc=None,headers=None,raw=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        hdr={'Origin':self.origin,'Content-Type':'application/json',**(headers or {})}
        conn.request(method,path,body=raw if raw is not None else json.dumps(doc) if doc is not None else None,headers=hdr)
        r=conn.getresponse();body=r.read();out=(r.status,dict(r.getheaders()),body);conn.close();return out
    def login(self):
        code,hdr,data=self.request('POST','/api/login',{'username':'admin','password':LOGIN_PW})
        self.assertEqual(code,200);return hdr['Set-Cookie'].split(';')[0],json.loads(data)['csrf_token']
    def test_no_auth_state_refused_static_has_security(self):
        self.assertEqual(self.request('GET','/api/state')[0],401)
        code,headers,_=self.request('GET','/');self.assertEqual(code,302);self.assertEqual(headers["Location"],"/peer/");self.assertIn("frame-ancestors 'none'",headers['Content-Security-Policy'])
        self.assertEqual(headers["Cache-Control"],"no-store")
        for path in ('/../state.db','/state.db','/dbops_console/auth.py'):
            self.assertNotEqual(self.request('GET',path)[0],200)
    def test_host_and_origin_refused(self):
        self.assertEqual(self.request('GET','/',headers={'Host':'evil.test'})[0],403)
        assert_header_refused(self, '/api/login', {}, {'Origin': 'https://evil.test'})
    def test_real_login_csrf_logout(self):
        cookie,csrf=self.login()
        self.assertEqual(self.request('GET','/api/state',headers={'Cookie':cookie})[0],200)
        self.assertEqual(self.request('POST','/api/logout',{},headers={'Cookie':cookie})[0],403)
        self.assertEqual(self.request('POST','/api/logout',{},headers={'Cookie':cookie,'X-CSRF-Token':csrf})[0],200)
        self.assertEqual(self.request('GET','/api/state',headers={'Cookie':cookie})[0],401)
    def test_json_duplicate_nan_and_wrong_type(self):
        for raw in ('{"username":"a","username":"b","password":"c"}','{"x":NaN}','[]'):
            self.assertEqual(self.request('POST','/api/login',raw=raw)[0],400)
    def test_cookie_flags(self):
        code,headers,_=self.request('POST','/api/login',{'username':'admin','password':LOGIN_PW})
        self.assertIn('HttpOnly',headers['Set-Cookie']);self.assertIn('SameSite=Strict',headers['Set-Cookie'])

if __name__=='__main__':unittest.main()
