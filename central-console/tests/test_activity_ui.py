"""문서 전체 활동 화면의 실 app.js 검증. 네트워크 없이 DOM/fetch 스텁 사용."""
import json
import unittest
from unittest.mock import patch
from pathlib import Path
import test_policy_engine_ui as harness
from dbops_console import diagnostic_catalog
REPO=Path(__file__).resolve().parents[2]
BASE=harness.state_doc
JS=r"""
function kids(node) { var out=[node]; node.childNodes.forEach(function(c){out=out.concat(kids(c));});return out; }
function buttons() { return kids(byId('activity-list')).filter(function(n){return n.className.indexOf('activity-open')>=0;}); }
function activityPick(engine) {byId('activity-engine').value=engine;fire(byId('activity-engine'),'change');}
async function RESULT_FN(){
 var out={view:document.body.getAttribute('data-view'),total:buttons().length,summary:byId('activity-summary').textContent};
 out.engines={}; ['mysql','postgresql','redis','sqlserver','oracle','dynamodb'].forEach(function(e){activityPick(e);out.engines[e]=buttons().length;});
 activityPick('postgresql');
 byId('activity-search').value='PG-TS-028-A01';fire(byId('activity-search'),'input');
 out.search=buttons().map(function(b){return b.textContent;});
 if(buttons().length){fire(buttons()[0],'click');await flush();}
 out.detail=byId('activity-detail').textContent;
 out.detailHTML=kids(byId('activity-detail')).filter(function(n){return ['IMG','SCRIPT'].indexOf(n.tagName)>=0;}).length;
 selectEngine('mysql');fire(byId('policy-activities-link'),'click');
 out.crossEngine=byId('activity-engine').value;out.crossCount=buttons().length;
 byId('activity-search').value='not-an-activity-id';fire(byId('activity-search'),'input');out.empty=buttons().length;
 out.calls=__calls;
 return out;
}
"""
class ActivityUITests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  def state(policies,revision=7):
   doc=BASE(policies,revision);doc['diagnostic_catalog']=diagnostic_catalog.state_section(REPO);return doc
  item=diagnostic_catalog.detail(REPO,'PG-TS-028-A01')
  item=json.loads(json.dumps(item));item['activity']['reason']='<img src=x onerror=alert(1)>'
  routes=harness.ROUTES.replace('if (path === "/api/session") {','if (path === "/api/activities/PG-TS-028-A01") {return {status:200,body:'+json.dumps(item,ensure_ascii=False)+'};}\n  if (path === "/api/session") {')
  with patch.object(harness,'state_doc',state),patch.object(harness,'ROUTES',routes):cls.out=harness.run_ui(JS,role='viewer')
 def test_boot(self):self.assertEqual(self.out['view'],'console')
 def test_no_omission(self):self.assertEqual(self.out['total'],286)
 def test_all_engines(self):
  expected={key:len(diagnostic_catalog.summary(REPO,engine=key)) for key in self.out['engines']}
  self.assertEqual(self.out['engines'],expected)
 def test_exact_id_search(self):self.assertEqual(self.out['search'],['PG-TS-028-A01'])
 def test_detail_retrieved(self):self.assertIn('PG-TS-028-A01',self.out['detail'])
 def test_readonly_warning(self):self.assertIn('조치를 실행하지 않습니다',self.out['detail'])
 def test_evidence_sections(self):
  for text in ['수집 지표와 스크립트','실행 경로와 현재 정책 연결','사례 근거 전체']:self.assertIn(text,self.out['detail'])
 def test_xss_is_text(self):self.assertIn('<img src=x onerror=alert(1)>',self.out['detail']);self.assertEqual(self.out['detailHTML'],0)
 def test_policy_cross_link(self):self.assertEqual(self.out['crossEngine'],'mysql');self.assertEqual(self.out['crossCount'],len(diagnostic_catalog.summary(REPO,engine='mysql')))
 def test_no_execution_or_write(self):self.assertTrue(all(c['method']=='GET' for c in self.out['calls']))
 def test_empty_search(self):self.assertEqual(self.out['empty'],0)
 def test_historical_not_live_claim(self):self.assertIn('문서 기준 전체',self.out['summary'])
