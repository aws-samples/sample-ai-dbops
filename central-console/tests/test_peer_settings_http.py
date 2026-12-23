"""Actual localhost auth->draft->approve->write->readback. No AWS or service DB."""
from pathlib import Path
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
LOGIN_PW = "Local-test-password-123"   # test-only login fixture
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

class SettingsHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP'))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns('node_modules','.git','__pycache__','.pytest_cache','private-state','dist'))
        web=cls.repo/'central-console/peer-web/dist'
        web.mkdir(parents=True,exist_ok=True)
        (web/'index.html').write_text('<html>peer test</html>',encoding='utf-8')
        cls.store=Store(cls.root/'state/console.sqlite3',cls.repo)
        hashed=password_hash('Local-test-password-123')
        with cls.store.transaction() as db:
            for role in ('admin','viewer','editor','approver'): db.execute('INSERT INTO users VALUES(?,?,?)',(role,role,hashed))
        cls.app=Service(cls.repo,cls.store)
        cls.server=Server(('127.0.0.1',0),cls.app,Auth(cls.store),cls.repo/'central-console/web','http://127.0.0.1')
        cls.port=cls.server.server_address[1]
        cls.origin='http://127.0.0.1:'+str(cls.port)
        cls.server.origin=cls.origin
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()
        cls.addClassCleanup(cls.stop)
    @classmethod
    def stop(cls):
        cls.server.shutdown();cls.server.server_close();cls.thread.join(3)
    def setUp(self):
        self.cookie='';self.csrf='';self.login('admin')
    def request(self,method,path,doc=None,overrides=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=20)
        headers={'Origin':self.origin,'Content-Type':'application/json','Cookie':self.cookie,'X-CSRF-Token':self.csrf}
        headers.update(overrides or {})
        conn.request(method,path,json.dumps(doc) if doc is not None else None,headers)
        res=conn.getresponse();status=res.status;hdr=dict(res.getheaders());body=res.read();conn.close()
        if 'application/json' in hdr.get('Content-Type',''):body=json.loads(body)
        return status,body,hdr
    def assert_origin_refused_before_body(self, doc, origin):
        """Require a real 403 before sending the declared body, avoiding Windows unread-body resets."""
        before = self.store.changes()
        revision = self.read()['revision']
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        headers = {'Content-Type': 'application/json', 'Cookie': self.cookie,
                   'X-CSRF-Token': self.csrf,
                   'Content-Length': str(len(json.dumps(doc).encode('utf-8')))}
        if origin is not None:
            headers['Origin'] = origin
        try:
            conn.putrequest('POST', '/api/changes')
            for key, value in headers.items():
                conn.putheader(key, value)
            # Boundary checks must reject headers without waiting for request-body bytes.
            conn.endheaders()
            response = conn.getresponse()
            body = json.loads(response.read())
            self.assertEqual(response.status, 403, body)
            self.assertEqual(body['error']['code'], 'origin_refused')
        finally:
            conn.close()
        self.assertEqual(self.store.changes(), before)
        self.assertEqual(self.read()['revision'], revision)
    def login(self,role):
        status,result,headers=self.request('POST','/api/login',{'username':role,'password':LOGIN_PW})
        self.assertEqual(status,200,result);self.cookie=headers['Set-Cookie'].split(';')[0];self.csrf=result['csrf_token']
    def read(self,path='/api/environment'):
        status,data,_=self.request('GET',path);self.assertEqual(status,200,data);return data
    def draft(self,section,payload):
        revision=self.read()['revision']
        status,result,_=self.request('POST','/api/changes',{'section':section,'payload':payload,'base_revision':revision,'reason':'actual localhost integration test'})
        self.assertEqual(status,201,result);return result['change']
    def save(self,change):
        for step in ('approve','apply'):
            status,result,_=self.request('POST',f'/api/changes/{change["id"]}/{step}',{'reason':'reviewed localhost integration test'})
            self.assertEqual(status,200,result)
        self.assertEqual(result['change']['status'],'saved_local');self.assertEqual(result['change']['live_status'],'not_applied')
        return result['change']
    def test_01_static_authenticated_read_and_no_sample(self):
        for path in ('/api/environment','/api/policies','/api/scripts','/api/settings-changes','/api/config'):
            self.assertEqual(self.request('GET',path)[0],200,path)
        config=self.read('/api/config');self.assertFalse(config['live_enabled']);self.assertFalse(config['incidents_enabled'])
        self.assertEqual(self.request('GET','/api/fleet')[0],503)
        self.cookie='';self.assertEqual(self.request('GET','/api/environment')[0],401)
        code,body,hdr=self.request('GET','/peer/');self.assertEqual(code,200);self.assertIn(b'peer test',body);self.assertIn("font-src 'self' data:",hdr['Content-Security-Policy'])
        self.assertEqual(self.request('GET','/peer/../../../config.yaml')[0],404)
    def test_02_auth_csrf_origin_and_viewer_refused(self):
        doc={'section':'environment','payload':{'kind':'monitoring','engines':['mysql']},'base_revision':self.read()['revision'],'reason':'security boundary test'}
        self.assertEqual(self.request('POST','/api/changes',doc,{'X-CSRF-Token':'wrong'})[0],403)
        self.assert_origin_refused_before_body(doc, 'http://untrusted.invalid')
        self.assertEqual(self.request('GET','/api/environment',overrides={'Host':'untrusted.invalid'})[0],403)
        self.login('viewer');self.assertEqual(self.request('POST','/api/changes',doc)[0],403)
    def test_02b_missing_origin_refused_before_body(self):
        doc={'section':'environment','payload':{'kind':'monitoring','engines':['mysql']},'base_revision':self.read()['revision'],'reason':'missing origin boundary test'}
        self.assert_origin_refused_before_body(doc, None)
    def test_03_global_schedule_save_readback_and_conflict(self):
        env=self.read();value=12 if env['data']['schedules']['tiers']['realtime']['value']!=12 else 13
        c=self.draft('environment',{'kind':'schedules','tiers':{'realtime':value,'standard':2,'deep':2}})
        self.save(c);self.assertEqual(self.read()['data']['schedules']['tiers']['realtime']['value'],value)
        status,body,_=self.request('POST','/api/changes',{'section':'environment','payload':{'kind':'schedules','tiers':{'realtime':14,'standard':2,'deep':2}},'base_revision':c['base_revision'],'reason':'old revision must fail'})
        self.assertEqual(status,409,body)
        persisted=Store(self.root/'state/console.sqlite3',self.repo)
        self.assertEqual(persisted.get(c['id'])['status'],'saved_local')
    def test_04_policy_manual_report_is_stored(self):
        rows=self.read('/api/policies')['data']['items']
        row=next(x for x in rows if 'report_only' in x['allowed_modes'] and 'approval' in x['allowed_modes'])
        if row['mode']=='report_only':
            self.save(self.draft('policies',{'engine':row['engine'],'action':row['action'],'mode':'approval'}))
        c=self.draft('policies',{'engine':row['engine'],'action':row['action'],'mode':'report_only'})
        self.save(c)
        actual=next(x for x in self.read('/api/policies')['data']['items'] if (x['engine'],x['action'])==(row['engine'],row['action']))
        self.assertEqual(actual['mode'],'report_only')
        locked=next(x for x in rows if not x['allowed_modes'])
        code,body,_=self.request('POST','/api/changes',{'section':'policies','payload':{'engine':locked['engine'],'action':locked['action'],'mode':'auto'},'base_revision':self.read()['revision'],'reason':'human only must reject'})
        self.assertEqual(code,400,body)
    def test_05_invalid_intervals_never_save(self):
        for value in (0,61,True,1.5,'oops'):
            code,body,_=self.request('POST','/api/changes',{'section':'environment','payload':{'kind':'schedules','tiers':{'realtime':value}},'base_revision':self.read()['revision'],'reason':'range validation test'})
            self.assertEqual(code,400,body)
    def test_06_script_source_read_and_save(self):
        row=next(x for x in self.read('/api/scripts')['data']['items'] if x['editable'] and x['engine']=='mysql')
        text=row['content']+'\n# settings HTTP readback test\n'
        c=self.draft('scripts',{'path':row['path'],'content':text});self.save(c)
        self.assertEqual((self.repo/row['path']).read_text(encoding='utf-8'),text)
    def test_07_approval_and_source_drift_rejected(self):
        c=self.draft('environment',{'kind':'schedules','tiers':{'realtime':15,'standard':2,'deep':2}})
        code,body,_=self.request('POST',f'/api/changes/{c["id"]}/apply',{'reason':'must approve first'});self.assertEqual(code,409,body)
        self.request('POST',f'/api/changes/{c["id"]}/approve',{'reason':'approve initial bytes'})
        p=self.repo/'custom-metrics/monitoring-config.yaml';original=p.read_bytes();p.write_bytes(original+b'\n# concurrent source edit\n')
        try:
            code,body,_=self.request('POST',f'/api/changes/{c["id"]}/apply',{'reason':'reject concurrent drift'});self.assertEqual(code,409,body)
        finally:p.write_bytes(original)
    def test_08_live_operations_disabled(self):
        code,body,_=self.request('POST','/api/changes/'+'0'*32+'/deploy',{'reason':'no real writes allowed'});self.assertEqual(code,403,body)
        code,body,_=self.request('POST','/api/incidents',{'target_id':'test-db','symptom':'not a real call'});self.assertEqual(code,403,body);self.assertEqual(body['error']['code'],'live_writes_required')

if __name__=='__main__':unittest.main(verbosity=2)
