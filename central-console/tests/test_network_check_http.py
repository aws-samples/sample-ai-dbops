"""Localhost-only network check contract; never resolve/connect real DB addresses."""
from pathlib import Path
from unittest.mock import patch
import http.client
from http_boundary_assertions import assert_header_refused
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT=Path(__file__).resolve().parents[2]
LOGIN_PW = "Local-test-password-123"   # test-only login fixture
sys.path.insert(0,str(ROOT/'central-console'))
from dbops_console.auth import Auth, password_hash
from dbops_console.network_probe import _result
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store


class NetworkCheckHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP',str(Path.home()/'.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.repo=Path(cls.tmp.name)/ROOT.name
        shutil.copytree(ROOT,cls.repo,ignore=shutil.ignore_patterns('node_modules','.git','__pycache__','.pytest_cache','private-state','dist'))
        cls.store=Store(Path(cls.tmp.name)/'state/console.sqlite3',cls.repo)
        hashed=password_hash('Local-test-password-123')
        with cls.store.transaction() as db:
            for role in ('admin','viewer','editor','approver'):
                db.execute('INSERT INTO users VALUES(?,?,?)',(role,role,hashed))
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
        self.cookie='';self.csrf='';self.app.live_enabled=False;self.app.network_probe_backend=None
        self.app.network_probe_cidrs=()
        self.login('admin')
        # HTTPConnection itself uses sockets to reach loopback. Block only DB probe hooks.
        for api in ('system_resolver','system_connector','run_worker'):
            p=patch('dbops_console.network_probe.'+api,side_effect=AssertionError('unexpected DB network'))
            p.start();self.addCleanup(p.stop)
    def request(self,method,path,body=None,overrides=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=12)
        headers={'Origin':self.origin,'Content-Type':'application/json','Cookie':self.cookie,'X-CSRF-Token':self.csrf}
        headers.update(overrides or {})
        conn.request(method,path,json.dumps(body) if body is not None else None,headers)
        res=conn.getresponse();status=res.status;raw=res.read();response=json.loads(raw) if raw else None
        hdr=dict(res.getheaders());conn.close()
        return status,response,hdr
    def login(self,role):
        status,data,headers=self.request('POST','/api/login',{'username':role,'password':LOGIN_PW})
        self.assertEqual(status,200,data);self.cookie=headers['Set-Cookie'].split(';')[0];self.csrf=data['csrf_token']
    def doc(self,key='manual/http-self-pg',revision=None):
        if revision is None:revision=self.store.revision()
        return {'target_key':key,'base_revision':revision,'reason':'오프라인 가짜 점검'}
    def saved_target(self):
        from dbops_console import target_inventory
        target={'id':'http-self-pg','engine':'postgresql','host':'db.example.invalid','port':5432,'secret':{'name':'fake-secret'}}
        # Store a valid target through existing local-only plan/approval path, never DB traffic.
        if not any(r['id']==target['id'] for r in target_inventory.read(self.repo)['items']):
            doc={'section':'target_registration','payload':{'operation':'create','target':target},
                 'base_revision':self.store.revision(),'reason':'HTTP fake target setup'}
            status,response,_=self.request('POST','/api/changes',doc);self.assertEqual(status,201,response)
            identifier=response['change']['id']
            for step in ('approve','apply'):
                status,response,_=self.request('POST',f'/api/changes/{identifier}/{step}',{'reason':'fake setup reviewed'})
                self.assertEqual(status,200,response)
        return self.doc()
    def test_cli_does_not_wire_probe_backend(self):
        from dbops_console import server
        from inspect import getsource
        source=getsource(server.main)
        self.assertIn('app=Service(repo,store,',source)
        self.assertNotIn('network_probe_backend=',source)
        self.assertNotIn('run_worker(',source)
        self.assertNotIn('network_probe_backend',source)

    def test_default_disabled_and_auth_boundary(self):
        self.assertFalse(self.request('GET','/api/config')[1]['network_check_enabled'])
        doc=self.doc()
        status,response,_=self.request('POST','/api/network-check',doc)
        self.assertEqual(status,503,response);self.assertEqual(response['error']['code'],'network_check_unavailable')
        self.assertEqual(self.store.audits()[0]['event'],'network_check_unavailable')
        self.assertNotIn('target_key',json.dumps(self.store.audits()[0]))
        self.app.network_probe_backend=lambda host,port:(_ for _ in ()).throw(AssertionError('must stay off'))
        self.app.network_probe_cidrs=('10.21.0.0/16',)
        self.assertFalse(self.request('GET','/api/config')[1]['network_check_enabled'])
        self.assertEqual(self.request('POST','/api/network-check',doc)[0],503)
        self.app.network_probe_backend=None
        self.assertEqual(self.request('POST','/api/network-check',doc,{'X-CSRF-Token':'bad'})[0],403)
        assert_header_refused(self, '/api/network-check', doc, {'Origin': 'http://bad.invalid'})
        for role in ('viewer','editor','approver'):
            self.login(role);self.assertEqual(self.request('POST','/api/network-check',doc)[0],403)
        self.cookie='';self.assertEqual(self.request('POST','/api/network-check',doc)[0],401)
    def test_backend_cidr_validation_on_construction(self):
        from dbops_console.network_probe import ProbeInputError
        with self.assertRaises(ProbeInputError):
            Service(self.repo,self.store,network_probe_backend=lambda host,port:None,network_probe_cidrs=['0.0.0.0/0'])
        good=Service(self.repo,self.store,network_probe_backend=lambda host,port:None,network_probe_cidrs=['10.21.0.0/16'])
        self.assertEqual(good.network_probe_cidrs,('10.21.0.0/16',))
        self.assertFalse(good.live_enabled)

    def test_fake_worker_scope_revision_and_unverified_result(self):
        self.saved_target()
        seen=[]
        def fake(host,port):
            seen.append((host,port))
            return 0,json.dumps(_result('tcp','TCP_OK','10.21.1.3')).encode('utf-8')
        self.app.live_enabled=True;self.addCleanup(setattr,self.app,'live_enabled',False)
        self.app.network_probe_cidrs=('10.21.0.0/16',);self.app.network_probe_backend=fake
        self.assertTrue(self.request('GET','/api/config')[1]['network_check_enabled'])
        status,out,_=self.request('POST','/api/network-check',self.doc())
        self.assertEqual(status,200,out);self.assertEqual(seen,[('db.example.invalid',5432)])
        self.assertEqual(out['probe']['code'],'TCP_OK');self.assertEqual(out['status'],'unknown')
        self.assertFalse(out['same_as_collector'])
        self.assertEqual(self.request('POST','/api/network-check',self.doc(revision=self.store.revision()+1))[0],409)
        self.assertEqual(self.request('POST','/api/network-check',self.doc(key='observed/fake'))[0],400)
        self.assertEqual(self.request('POST','/api/network-check',self.doc(key='manual/nonexistent'))[0],422)
        self.assertEqual(self.request('POST','/api/network-check',{**self.doc(),'host':'169.254.169.254'})[0],400)
        self.assertEqual(self.request('POST','/api/network-check?host=x',self.doc())[0],400)
        self.assertEqual(len(seen),1)
        self.assertTrue(any(a['event']=='network_check_requested' and a['detail']['host']=='db.example.invalid' and a['detail']['port']==5432 for a in self.store.audits()))
        self.assertTrue(any(a['event']=='network_check_completed' and a['detail']['code']=='TCP_OK' and a['detail']['address']=='10.21.1.3' for a in self.store.audits()))
    def test_fake_errors_and_no_wide_scan(self):
        self.saved_target()
        self.app.live_enabled=True;self.addCleanup(setattr,self.app,'live_enabled',False)
        self.app.network_probe_cidrs=('10.21.0.0/16',)
        self.app.network_probe_backend=lambda host,port:(0,json.dumps(_result('tcp','TCP_OK','169.254.169.254')))
        status,out,_=self.request('POST','/api/network-check',self.doc())
        self.assertEqual(status,200,out);self.assertEqual(out['probe']['code'],'WORKER_ERROR')
        self.app.network_probe_backend=lambda host,port:(1,json.dumps(_result('dns','DNS_NOT_FOUND')))
        status,out,_=self.request('POST','/api/network-check',self.doc())
        self.assertEqual(status,200,out);self.assertEqual(out['probe']['code'],'DNS_NOT_FOUND')
        self.assertIn('DNS',out['probe']['guide']);self.assertEqual(out['status'],'unknown')
        self.app.network_probe_backend=lambda host,port:(_ for _ in ()).throw(RuntimeError('test-secret'))
        status,out,_=self.request('POST','/api/network-check',self.doc())
        self.assertEqual(status,200,out);self.assertEqual(out['probe']['code'],'WORKER_ERROR')
        self.assertNotIn('test-secret',json.dumps(out))
    def test_concurrent_request_rejected(self):
        self.saved_target()
        self.app.live_enabled=True;self.addCleanup(setattr,self.app,'live_enabled',False)
        self.app.network_probe_cidrs=('10.21.0.0/16',)
        self.app.network_probe_backend=lambda host,port:(_ for _ in ()).throw(AssertionError('should not run'))
        self.app._network_probe_lock.acquire()
        try:
            status,out,_=self.request('POST','/api/network-check',self.doc())
            self.assertEqual(status,409,out);self.assertEqual(out['error']['code'],'network_check_busy')
        finally:self.app._network_probe_lock.release()


if __name__=='__main__':unittest.main(verbosity=2)
