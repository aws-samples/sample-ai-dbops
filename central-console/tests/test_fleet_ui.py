"""Fleet UI tests, local DOM only. No HTTP, AWS or DB."""
import importlib.util
import json

import fixture_paths
from pathlib import Path
import shutil
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fleet_ui_base", HERE / "ui_behavior_test.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
base.NODE = shutil.which("bun") or base.NODE

FLEET = {
    "scope": "fleet", "status": "partial",
    "criteria": {"title": "RDS CPU 사용률", "operator": ">", "threshold": 30, "unit": "percent", "semantic": "5분 평균"},
    "counts": {"evaluated": 3, "truncated": True},
    "coverage": {"inventory_total": 5, "registered_targets": 4, "unregistered": [{"id": "unwired", "engine": "mysql", "reason": "not_in_diagnosis_config"}], "complete": False},
    "candidates": [{"target_id": "busy-mysql", "engine": "mysql", "value": 31, "unit": "percent", "observed_at": 1700000000, "status": "ok", "recommendation": "원인 확인 필요"}],
    "not_candidates": [{"target_id": "equal-threshold", "engine": "mysql", "value": 30, "unit": "percent", "observed_at": 1700000000, "status": "ok"}],
    "undetermined": [{"target_id": "stale-pg", "engine": "postgresql", "value": None, "status": "stale", "notes": ["<img src=x onerror=alert(1)>"]}],
    "excluded": [{"target_id": "unmapped", "engine": "mysql", "status": "identifier_unmapped"}],
    "summary": {"model_called": False, "answer": None, "reason": "모델 미호출"}, "notes": []
}
base.CASES["fleet_record"] = """
function RESULT_FN() {
  const node = document.createElement("div");
  window.__dbopsConsole.renderDiagnosisRecord(node, {target_id:null, at:"2026-11-05", question:"CPU 30% 초과", result: __FLEET__});
  function walk(n) { return [n].concat(n.childNodes.flatMap(walk)); }
  const nodes = walk(node);
  return {text:node.textContent, tables:nodes.filter(n=>n.tagName==="TABLE").length,
    cells:nodes.filter(n=>n.tagName==="TD").map(n=>n.textContent),
    unsafe:nodes.filter(n=>["IMG","SCRIPT"].includes(n.tagName)).length};
}
""".replace("__FLEET__", json.dumps(FLEET))
base.CASES["fleet_clarify"] = """
function RESULT_FN() {
 const node=document.createElement("div");
 window.__dbopsConsole.renderDiagnosisRecord(node, {result:{scope:"fleet",status:"clarification_needed",clarification:{message:"조건을 명확히 입력하세요",supported:[{example_question:"CPU 30% 초과 서버"}]}}});
 return {text:node.textContent};
}
"""

import functools
import subprocess


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class FleetRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.result = base.run_case("fleet_record")
    def test_all_groups_visible(self):
        for name in ("조건 충족 서버", "판정 불가·미검사 서버", "조건 적용 제외 서버", "관리 대상 중 진단 미연결", "조건 미충족"):
            self.assertIn(name, self.result["text"])
        self.assertEqual(self.result["tables"], 5)
    def test_value_and_timestamp(self):
        self.assertIn("31 %", self.result["cells"])
        self.assertIn("2023-11-14T22:13:20.000Z", self.result["cells"])
    def test_missing_is_not_zero(self): self.assertIn("판정 불가", self.result["cells"])
    def test_partial_and_limit_are_not_healthy(self):
        self.assertIn("전체 모집단 또는 수집 근거 확인이 완료되지 않았습니다", self.result["text"])
        self.assertIn("조회 상한", self.result["text"])
    def test_model_not_called(self): self.assertIn("모델 미호출", self.result["text"])
    def test_xss_is_text_only(self):
        self.assertEqual(self.result["unsafe"], 0)
        self.assertIn("<img src=x onerror=alert(1)>", self.result["text"])
    def test_no_threshold_action_claim(self): self.assertIn("조치 검토 후보", self.result["text"])
    def test_clarification_does_not_claim_zero_candidates(self):
        r=base.run_case("fleet_clarify")
        self.assertIn("조건을 명확히 입력하세요", r["text"])
        self.assertIn("CPU 30% 초과 서버", r["text"])
        self.assertNotIn("조건 충족 서버", r["text"])

class FleetWiringTests(unittest.TestCase):
    def test_single_request_is_preserved(self):
        src=Path(base.APP_JS).read_text(encoding="utf-8")
        self.assertIn("{target_id:target,question:question}",src)
    def test_backend_contract_fields_are_rendered(self):
        src=Path(base.APP_JS).read_text(encoding="utf-8")
        for field in ("result.criteria", "result.counts", "result.candidates", "result.not_candidates", "result.undetermined", "result.excluded", "coverage.unregistered"):
            self.assertIn(field,src)
    def test_no_browser_generated_promql(self):
        src=Path(base.APP_JS).read_text(encoding="utf-8")
        block=src.split("function wireDiagnosis()",1)[1].split("전체 렌더",1)[0]
        self.assertNotIn("PromQL",block)
        self.assertNotIn("execute_sql",block)
    def test_scope_examples_do_not_submit(self):
        src=Path(base.APP_JS).read_text(encoding="utf-8")
        block=src.split("function example(engine, question)",1)[1].split("form.addEventListener",1)[0]
        self.assertNotIn("api.post",block)
        self.assertNotIn(".submit(",block)
    def test_inflight_and_role_guard(self):
        src=Path(base.APP_JS).read_text(encoding="utf-8")
        self.assertIn("if (app.diagnosisBusy || !canRefresh()) { return; }",src)
        self.assertIn("app.diagnosisBusy = false; renderDiagnosis();",src)


def run_interaction():
    import subprocess
    import tempfile
    source=Path(base.APP_JS).read_text(encoding="utf-8")
    source=source.replace("  if (document.readyState ===", "  window.__fleetTest={app:app,session:session,renderDiagnosis:renderDiagnosis,wireDiagnosis:wireDiagnosis,scopeState:diagnosisScopeState,api:api};\n  if (document.readyState ===")
    source=source.replace("} else { boot(); }", "} else { /* boot disabled for isolated test */ }")
    js="""
function RESULT_FN() {
 const T=window.__fleetTest;
 const get=id=>document.getElementById(id);
 ["diagnosis-scope","diagnosis-target","diagnosis-engine"].forEach(id=>{get(id).tagName="SELECT";});
 ["single","fleet"].forEach(v=>{const n=document.createElement("option");n.value=v;get("diagnosis-scope").appendChild(n);});
 T.session.user={name:"tester",role:"admin"};
 T.app.state={diagnosis:{configured:true,targets:[{id:"m1",engine:"mysql"},{id:"p1",engine:"postgresql"}],history:[]}};
 T.renderDiagnosis(); T.wireDiagnosis();
 const out={initial:{scope:get("diagnosis-scope").value,target:get("diagnosis-target").value,disabled:get("diagnosis-submit").disabled}};
 function click(id){get(id)._listeners.click[0]({preventDefault(){}});}
 const calls=[]; T.api.post=(path,payload)=>{calls.push({path,payload});return new Promise(()=>{});};
 click("diagnosis-example-cpu");
 out.cpu={scope:get("diagnosis-scope").value,engine:get("diagnosis-engine").value,question:get("diagnosis-question").value,calls:calls.length,targetDisabled:get("diagnosis-target").disabled};
 click("diagnosis-example-slow"); T.renderDiagnosis();
 out.slow={scope:get("diagnosis-scope").value,engine:get("diagnosis-engine").value,question:get("diagnosis-question").value,calls:calls.length};
 get("diagnosis-form")._listeners.submit[0]({preventDefault(){}});
 get("diagnosis-form")._listeners.submit[0]({preventDefault(){}});
 out.calls=calls.slice();out.busy={disabled:get("diagnosis-submit").disabled,scopeDisabled:get("diagnosis-scope").disabled};
 T.app.diagnosisBusy=false;get("diagnosis-scope").value="single";T.scopeState();
 get("diagnosis-form")._listeners.submit[0]({preventDefault(){}});
 out.single=calls[calls.length-1];
 T.app.diagnosisBusy=false;T.session.user.role="viewer";T.scopeState();
 const count=calls.length;get("diagnosis-form")._listeners.submit[0]({preventDefault(){}});
 out.viewer={disabled:get("diagnosis-submit").disabled,additionalCalls:calls.length-count};
 T.session.user.role="admin";get("diagnosis-scope").value="fleet";get("diagnosis-engine").value="oracle";T.scopeState();
 out.emptyEngineDisabled=get("diagnosis-submit").disabled;
 return out;
}
"""
    script=js+base.HARNESS.replace("__SRC__",source)
    wrapper="const vm=require(\"vm\");const ctx=vm.createContext({console,URL,Promise,JSON,require,process});process.stdout.write(vm.runInContext("+json.dumps(script)+",ctx));"
    folder=fixture_paths.temp_dir("fleet", scope="fleet_interaction")
    try:
        path=Path(folder)/"fleet.cjs";path.write_text(wrapper,encoding="utf-8")
        result=_run_fixed([base.NODE,str(path)],capture_output=True,text=True,encoding="utf-8",timeout=20)
        if result.returncode: raise AssertionError(result.stderr)
        return json.loads(result.stdout)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

class FleetInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.data=run_interaction()
    def test_initial_single_scope(self):self.assertEqual(self.data["initial"],{"scope":"single","target":"m1","disabled":False})
    def test_cpu_example_sets_all_scope_without_calling(self):
        d=self.data["cpu"];self.assertEqual((d["scope"],d["engine"],d["calls"]),("fleet","all",0));self.assertTrue(d["targetDisabled"]);self.assertIn("30% 넘는",d["question"])
    def test_slow_example_survives_reload(self):
        d=self.data["slow"];self.assertEqual((d["scope"],d["engine"],d["calls"]),("fleet","mysql",0));self.assertIn("초당 1개 이상",d["question"])
    def test_exact_fleet_payload_and_duplicate_block(self):
        self.assertEqual(len(self.data["calls"]),1)
        d=self.data["calls"][0];self.assertEqual(d["path"],"/api/diagnoses");self.assertEqual(d["payload"],{"scope":"fleet","engine":"mysql","question":self.data["slow"]["question"]})
        self.assertTrue(self.data["busy"]["disabled"]);self.assertTrue(self.data["busy"]["scopeDisabled"])
    def test_exact_single_payload(self):self.assertEqual(set(self.data["single"]["payload"]),{"target_id","question"})
    def test_viewer_cannot_submit(self):self.assertEqual(self.data["viewer"],{"disabled":True,"additionalCalls":0})
    def test_engine_without_targets_disabled(self):self.assertTrue(self.data["emptyEngineDisabled"])


if __name__ == "__main__": unittest.main()

