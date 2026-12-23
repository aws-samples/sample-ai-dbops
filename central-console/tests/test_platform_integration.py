"""Integrated platform UI/HTTP guards, fake backend and loopback only."""
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'central-console'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from dbops_console.auth import Auth
from dbops_console.errors import ConsoleError
from dbops_console.service import Service
from dbops_console.store import Store
from dbops_console import settings
from dbops_console.platform_health import Health
import test_console_diagnosis_http as diagnosis_http

class PlatformServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'console.sqlite3',ROOT)
        self.backend=Mock(); self.backend.read.return_value=Health().read()
        self.app=Service(ROOT,self.store,live_enabled=True,health_backend=self.backend)
        self.user={'username':'viewer','role':'viewer'}
    def test_health_explicit_read_uses_injected_backend(self):
        self.assertEqual(self.app.platform_health(self.user)['schema_version'],'dbops.console.platform_health/v1')
        self.backend.read.assert_called_once_with()
    def test_ordinary_state_does_not_query_health(self):
        self.app.state(self.user);self.backend.read.assert_not_called()
    def test_live_disabled_fails_closed_without_backend_call(self):
        self.app.live_enabled=False
        result=self.app.platform_health(self.user)
        self.assertEqual(result['status'],'unavailable');self.backend.read.assert_not_called()
    def test_missing_backend_is_not_healthy(self):
        self.app.health_backend=None
        self.assertEqual(self.app.platform_health(self.user)['status'],'unavailable')
    def test_exception_does_not_leak_secret(self):
        self.backend.read.side_effect=RuntimeError('secret never to browser')
        result=self.app.platform_health(self.user)
        self.assertEqual(result['status'],'unavailable');self.assertNotIn('secret',json.dumps(result))
    def test_parallel_request_is_bounded(self):
        self.app._health_lock.acquire()
        try:
            with self.assertRaises(ConsoleError) as ctx:self.app.platform_health(self.user)
            self.assertEqual(ctx.exception.status,409);self.backend.read.assert_not_called()
        finally:self.app._health_lock.release()
    def test_stage_settings_are_actual_runtime_modules(self):
        rows=settings.catalog(ROOT)
        self.assertTrue(any(r['key']=='ai_trigger.poll_seconds' for r in rows))
        self.assertFalse(any(r['key'].startswith('ai_trigger.targets[') and r['editable'] for r in rows))
        topic=next(r for r in rows if r['key']=='notifications.report_topic_arn')
        self.assertIn('저장 != 배포/구독',topic['note'])
    def test_286_catalog_is_present(self):
        result=self.app.activities(self.user)
        self.assertEqual(result['status'],'ok');self.assertEqual(len(result['items']),286)
    def test_startup_has_all_health_options_and_no_csp_widening(self):
        from dbops_console import server
        text=Path(server.__file__).read_text(encoding='utf-8')
        for name in ('--health-region','--health-workspace-id','--health-cluster-name'):self.assertIn(name,text)
        self.assertNotIn('frame-src',server.CSP)
        self.assertIn("frame-ancestors 'none'",server.CSP)
        self.assertIn('health_backend=health_backend',text)

class PlatformHTTP(unittest.TestCase):
    setUp=diagnosis_http.DiagnosisHTTP.setUp
    stop=diagnosis_http.DiagnosisHTTP.stop
    request=diagnosis_http.DiagnosisHTTP.request
    login=diagnosis_http.DiagnosisHTTP.login
    def test_viewer_explicit_health_get(self):
        self.login('viewer');health=Mock();health.read.return_value=Health().read();self.app.health_backend=health
        status,body,_=self.request('GET','/api/platform-health')
        self.assertEqual(status,200);self.assertTrue(body['report_only']);health.read.assert_called_once_with()
    def test_query_input_refused(self):
        health=Mock();self.app.health_backend=health
        status,body,_=self.request('GET','/api/platform-health?query=evil')
        self.assertEqual(status,400);health.read.assert_not_called()
    def test_unauthed_request_refused(self):
        self.cookie='';health=Mock();self.app.health_backend=health
        status,body,_=self.request('GET','/api/platform-health')
        self.assertEqual(status,401);health.read.assert_not_called()
    def test_state_get_does_not_read_health(self):
        health=Mock();self.app.health_backend=health
        status,_,_=self.request('GET','/api/state')
        self.assertEqual(status,200);health.read.assert_not_called()

class PlatformUITests(unittest.TestCase):
    def test_health_and_notifications_render_without_markup_sinks(self):
        import ui_behavior_test as ui
        base=Path(ui.APP_JS).read_text(encoding='utf-8')
        inject='window.__platformTest={app:app,render:renderPlatformHealth,settings:renderSettings};'
        modified=base.rsplit('})();',1)[0]+inject+'})();'
        import platform_bounded_tmp
        with platform_bounded_tmp.bounded_tmp(scope=self.id()) as d:
            path=Path(d)/'app.js';path.write_text(modified,encoding='utf-8')
            saved=ui.APP_JS
            try:
                ui.APP_JS=str(path)
                ui.CASES["platform_integration"]=r"""
function RESULT_FN() {
const t=window.__platformTest;
t.app.platformHealth.data={status:'partial',updated_at:'2026-11-05T00:00:00Z',coverage:{note:'unknown is not healthy'},items:[{label:'<img onerror=alert(1)>',status:'unknown',unknown_reason:'stale',value:987654,unit:'count',notes:['stale note']},{label:'good zero',status:'ok',value:0,unit:'count'}],findings:[]};
t.render();
const text=document.getElementById('platform-health-items').textContent;
t.app.state={sections:{settings:[{key:'notifications.report_topic_arn',label:'Topic',type:'sns_arn',editable:true,value:'arn:aws:sns:ap-northeast-2:123456789012:t',note:'저장 != 배포/구독'}]}};
t.settings();
return {text,notes:document.getElementById('settings-list').textContent};
}
"""
                result=ui.run_case("platform_integration")
            finally:ui.APP_JS=saved
        self.assertIn('<img onerror=alert(1)>',result['text'])
        self.assertNotIn('987654',result['text']);self.assertIn('0 count',result['text'])
        self.assertIn('저장 != 배포/구독',result['notes'])
        self.assertIn('AI 발동 조건 편집행이 없습니다',result['notes'])

if __name__=='__main__':unittest.main()
