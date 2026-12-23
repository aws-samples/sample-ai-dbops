"""Actual localhost auth->draft->approve->write->readback. No AWS or service DB."""
from pathlib import Path
import http.client
from http_boundary_assertions import assert_header_refused
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
LOGIN_PW = "Local-test-password-123"   # test-only login fixture
PG_CRED_REF = "http-pg-secret"      # secret NAME references (no secret values)
EVIL_CRED_REF = "test"
INLINE_PW_FIXTURE = "secret"        # inline credential the console must refuse
VK_AUTH_KEY_NAME = "custom_auth_token"   # JSON key name inside the Valkey secret
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

class TargetManagementHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP',str(Path.home()/'.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns('node_modules','.git','__pycache__','.pytest_cache','private-state','dist'))
        # installer/deploy.sh carries the exclusion-apply step. test_09 needs a consumer without
        # it, so the unwired copy drops each executed command that names the step together with
        # its backslash-continued argument lines; the console must then refuse to save
        # exclusions. The other tests keep the real script bytes.
        from dbops_console.target_exclusions import HOOK_TOKEN, _hook_present
        cls.consumer=cls.repo/'installer/deploy.sh'
        wired=cls.consumer.read_bytes()
        kept,skipping=[],False
        for line in wired.splitlines(keepends=True):
            if not skipping and HOOK_TOKEN.encode() in line and not line.lstrip().startswith(b'#'):
                skipping=True
            if skipping:
                skipping=line.rstrip(b'\r\n').endswith(b'\\')
                continue
            kept.append(line)
        cls.unwired_consumer=b''.join(kept)
        assert _hook_present(wired) and not _hook_present(cls.unwired_consumer), 'exclusion-apply fixture'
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
    def login(self,role):
        status,result,headers=self.request('POST','/api/login',{'username':role,'password':LOGIN_PW})
        self.assertEqual(status,200,result);self.cookie=headers['Set-Cookie'].split(';')[0];self.csrf=result['csrf_token']
    def read(self,path='/api/target-inventory'):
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
    def test_01_inventory_is_authenticated_and_not_total_when_disconnected(self):
        data=self.read()['data'];self.assertFalse(data['coverage']['complete'])
        self.assertIn('catalog',data);self.assertIn('exclusions',data)
        self.assertFalse(self.read('/api/config')['target_observation_enabled'])
        self.assertEqual(self.request('GET','/api/target-inventory?query=up')[0],400)
        self.cookie='';self.assertEqual(self.request('GET','/api/target-inventory')[0],401)
    def test_02_register_update_exclude_include_and_reload(self):
        target={'id':'http-self-pg','engine':'postgresql','host':'local-db.example.invalid','port':5432,'database':'postgres','secret_name':PG_CRED_REF,'grade':'silver'}
        c=self.draft('target_registration',{'operation':'create','target':target});self.save(c)
        row=next(r for r in self.read()['data']['items'] if (r.get('manual_target') or {}).get('id')==target['id'])
        self.assertNotEqual(row['collection']['status'],'collecting');self.assertEqual(row['host'],target['host'])
        edited={**row['manual_target'],'host':'changed-db.example.invalid'}
        self.save(self.draft('target_registration',{'operation':'update','target':edited}))
        row=next(r for r in self.read()['data']['items'] if (r.get('manual_target') or {}).get('id')==target['id'])
        self.assertEqual(row['host'],edited['host']);selector=row['exclusion_selector'];self.assertIsNotNone(selector)
        self.assertEqual(selector['source'],'manual')
        for operation,excluded in (('exclude',True),('include',False)):
            change=self.draft('target_exclusions',{'operation':operation,'selector':selector})
            self.save(change)
            row=next(r for r in self.read()['data']['items'] if (r.get('manual_target') or {}).get('id')==target['id'])
            self.assertEqual(row['excluded'],excluded)
            self.assertEqual(row['host'],edited['host'])
        self.assertTrue((self.repo/'central-console/manual-targets/registry.yaml').is_file())
    def test_03_privilege_csrf_live_and_unsafe_registration(self):
        doc={'section':'target_registration','payload':{'operation':'create','target':{'id':'evil','engine':'postgresql','host':'example.invalid','secret_name':EVIL_CRED_REF,'password':INLINE_PW_FIXTURE}},'base_revision':self.read()['revision'],'reason':'must never write inline credentials'}
        self.assertEqual(self.request('POST','/api/changes',doc)[0],400)
        self.assertEqual(self.request('POST','/api/changes',doc,{'X-CSRF-Token':'wrong'})[0],403)
        assert_header_refused(self, '/api/changes', doc, {'Origin': 'http://evil.invalid'})
        self.login('viewer');self.assertEqual(self.request('POST','/api/changes',doc)[0],403)
        self.assertEqual(self.request('POST','/api/target-inventory/refresh',{'reason':'cannot refresh as viewer'})[0],403)
        self.login('admin');self.assertEqual(self.request('POST','/api/target-inventory/refresh',{'reason':'not connected'})[0],503)
    def test_04_exclusion_tampering_scope_drift_and_bad_config(self):
        selector={'source':'aws','engine':'mysql','instance':'sample','account_id':'111111111111','region':'ap-northeast-2'}
        doc={'section':'target_exclusions','payload':{'operation':'exclude','selector':selector},'base_revision':self.read()['revision'],'reason':'missing cluster must reject'}
        self.assertEqual(self.request('POST','/api/changes',doc)[0],400)
        selector={'source':'manual','engine':'postgresql','instance':'http-self-pg'}
        c=self.draft('target_exclusions',{'operation':'exclude','selector':selector})
        self.request('POST',f'/api/changes/{c["id"]}/approve',{'reason':'reviewed scope'})
        p=self.repo/'central-console/target-exclusions.yaml';before=p.read_bytes();p.write_bytes(before+b'\n# external source drift\n')
        try:self.assertEqual(self.request('POST',f'/api/changes/{c["id"]}/apply',{'reason':'must block drift'})[0],409)
        finally:p.write_bytes(before)
        p.write_text('invalid: [not-closed',encoding='utf-8')
        try:
            data=self.read()['data'];self.assertEqual(data['exclusions']['status'],'invalid')
            self.assertTrue(all(r['excluded'] is None for r in data['items']))
            self.assertTrue(all(r['exclusion_selector'] is None for r in data['items']))
        finally:p.write_bytes(before)
    def test_05_orphaned_exclusion_is_selectable_and_refresh_failure_is_honest(self):
        from unittest.mock import patch
        selector={'source':'aws','engine':'mysql','instance':'only-observed','account_id':'111111111111','region':'ap-northeast-2','cluster':'test-cluster'}
        with patch('dbops_console.target_exclusions.read',return_value={'status':'ok','entries':[{'key':'orphan-test','selector':selector}]}):
            item=next(r for r in self.read()['data']['items'] if r['key']=='exclusion/orphan-test')
            self.assertTrue(item['excluded']);self.assertEqual(item['exclusion_selector'],selector)
            self.assertEqual(item['collection']['status'],'unknown')
        class FailingObserver:
            def read(self):raise RuntimeError('do not disclose secret or endpoint')
        old_live=self.app.live_enabled;old_observer=self.app.target_observer
        self.app.live_enabled=True;self.app.target_observer=FailingObserver()
        try:
            code,body,_=self.request('POST','/api/target-inventory/refresh',{'reason':'fake observer failure test'})
            self.assertEqual(code,200,body);self.assertFalse(body['data']['coverage']['complete'])
            self.assertNotIn('do not disclose',json.dumps(body))
            self.assertTrue(any(a['event']=='target_inventory_refreshed' for a in self.store.audits()))
        finally:self.app.live_enabled=old_live;self.app.target_observer=old_observer
    def test_07_valkey_exclusion_roundtrip_and_advanced_secret_preserved(self):
        target={'id':'http-self-valkey','engine':'valkey','host':'vk.example.invalid',
                'secret':{'name':'vk-secret','keys':{'auth_token':VK_AUTH_KEY_NAME}},'labels':{'team':'dbops'}}
        self.save(self.draft('target_registration',{'operation':'create','target':target}))
        def selected():
            rows=[r for r in self.read()['data']['items'] if r['id']==target['id']]
            self.assertEqual(len(rows),1,rows)
            return rows[0]
        row=selected();self.assertEqual(row['manual_target']['secret']['keys']['auth_token'],'custom_auth_token')
        self.assertEqual(row['exclusion_selector']['engine'],'valkey')
        for operation,excluded in (('exclude',True),('include',False)):
            self.save(self.draft('target_exclusions',{'operation':operation,'selector':row['exclusion_selector']}))
            row=selected();self.assertEqual(row['excluded'],excluded)
            self.assertEqual(row['manual_target']['secret']['keys']['auth_token'],'custom_auth_token')
    def test_08_exclusion_consumer_source_change_blocks_approved_save(self):
        selector={'source':'manual','engine':'postgresql','instance':'http-self-pg'}
        c=self.draft('target_exclusions',{'operation':'exclude','selector':selector})
        self.assertEqual(self.request('POST',f'/api/changes/{c["id"]}/approve',{'reason':'reviewed consumer binding'})[0],200)
        script=self.consumer
        before=script.read_bytes();script.write_bytes(before+b'\n# consumer changed after approval\n')
        try:
            code,body,_=self.request('POST',f'/api/changes/{c["id"]}/apply',{'reason':'must reject changed consumer'})
            self.assertEqual(code,409,body)
        finally:script.write_bytes(before)
    def test_09_exclusion_is_refused_when_the_deploy_script_has_no_apply_step(self):
        selector={'source':'manual','engine':'postgresql','instance':'http-self-pg'}
        wired=self.consumer.read_bytes();self.consumer.write_bytes(self.unwired_consumer)
        try:
            binding=self.read()['data']['exclusions']['consumer']
            self.assertEqual((binding['deploy_script'],binding['wired']),('installer/deploy.sh',False))
            doc={'section':'target_exclusions','payload':{'operation':'exclude','selector':selector},'base_revision':self.read()['revision'],'reason':'no consumer must reject'}
            code,body,_=self.request('POST','/api/changes',doc)
            self.assertEqual(code,409,body);self.assertIn('installer/deploy.sh',json.dumps(body,ensure_ascii=False))
        finally:self.consumer.write_bytes(wired)
        self.assertTrue(self.read()['data']['exclusions']['consumer']['wired'])
    def test_10_target_catalog_loads_without_a_root_deploy_script(self):
        for name in ('deploy-all.sh','deploy.sh'):self.assertFalse((self.repo/name).exists(),name)
        catalog=self.read()['data']['catalog']
        self.assertEqual(catalog['namespace'],'observability')
        self.assertTrue(catalog['engines'])
    def test_06_registered_source_read_does_not_refresh_or_modify_audits(self):
        revision=self.store.revision();count=len(self.store.audits())
        for _ in range(2):self.read()
        self.assertEqual(revision,self.store.revision());self.assertEqual(count,len(self.store.audits()))

if __name__=='__main__':unittest.main(verbosity=2)
