"""Offline contracts for engine monitoring controls, API envelopes and edit boundaries."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import page_source  # noqa: E402

CONSOLE = Path(__file__).resolve().parents[1]
SOURCE = page_source.read(CONSOLE / "peer-web/src/pages/Settings.jsx")
TARGETS = page_source.read(CONSOLE / "peer-web/src/pages/TargetManagement.jsx")


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function(name):
    start = SOURCE.index("function " + name + "(")
    prefix = SOURCE[SOURCE.rfind("\n", 0, start)+1:start]
    indent = re.match(r" *", prefix).group()
    next_function = re.search(r"\n" + indent + r"(?:async )?function \w+\(", SOURCE[start+1:])
    return SOURCE[start:start+1+next_function.start()] if next_function else SOURCE[start:]


class EngineMonitoringUI(unittest.TestCase):
    def test_installer_bound_targets_are_editable_by_role(self):
        self.assertIn('const editable=["admin","editor"].includes(session.user.role)&&!waiting;', SOURCE)
        self.assertIn('const waiting=installation===false&&', SOURCE)
        self.assertIn('<TargetManagement data={result.data} disabled={!editable||networkBusy}', SOURCE)
        self.assertNotIn('networkBusy||installation===true', SOURCE)
        self.assertNotIn('감시 대상은 설치 마법사에서 관리합니다', SOURCE)

    def test_monitoring_observation_refresh_requires_explicit_button_and_role_gate(self):
        self.assertIn('["targets","monitoring"].includes(section)&&<Button', SOURCE)
        self.assertIn('!config?.target_observation_enabled', SOURCE)
        self.assertIn('!["editor","approver","admin"].includes(session.user.role)', SOURCE)
        self.assertIn('onClick={refreshTargets}>운영 수집 상태 조회', SOURCE)
        refresh = function("refreshTargets")
        self.assertIn('if(!beforeSwitch())return;', refresh)
        self.assertIn('await api("/api/target-inventory/refresh",{method:"POST"', refresh)
        self.assertIn('section==="monitoring"?await api("/api/environment"):data', refresh)
        self.assertLess(refresh.index('/api/target-inventory/refresh'), refresh.index('/api/environment'))
        for forbidden in ('/api/network-check', 'diagnos', 'permission'):
            self.assertNotIn(forbidden, refresh)

    def test_loading_settings_does_not_automatically_refresh_live_observation(self):
        load = SOURCE[SOURCE.index('const load='):SOURCE.index('useEffect(()=>{load();}')]
        self.assertNotIn('/api/target-inventory/refresh', load)
        self.assertNotIn('/api/network-check', load)
        self.assertNotIn('diagnos', load)

    def test_enabled_payload_excludes_unsupported_oracle(self):
        monitoring = function("Monitoring")
        self.assertIn('next.filter(r=>r.enabled&&r.supported!==false).map(r=>r.engine)', monitoring)
        self.assertIn('r.supported===false?<Box>{r.engine==="oracle"||r.manual_supported?"수동/정적 등록 전용":"이 경로 미지원"}</Box>', monitoring)
        self.assertIn('r.engine==="oracle"?(r.enabled?"수동/정적 수집 선택됨"', monitoring)
        self.assertNotIn('observed_status==="up"?', monitoring)
        self.assertIn('r.setting_scope==="discovery_and_scrape"', monitoring)
        self.assertIn("엔진 수집 선택됨", monitoring)


    def js(self, script):
        node = shutil.which("bun") or shutil.which("node")
        if node is None:
            self.fail("A local JS runtime is required for the offline event-handler test")
        run = _run_fixed([node, "-e", page_source.JS_TEXT + script], executable=node, env=os.environ.copy(),
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        return json.loads(run.stdout)

    def test_actual_emit_handler_filters_only_unsupported_rows(self):
        emit = function("emit").split("\n", 1)[0]
        script = """
const rows=[{engine:"mysql",enabled:true,supported:true},
 {engine:"oracle",enabled:true,supported:false},
 {engine:"redis",enabled:false,supported:true}], excluded="";
let draft; function onDraft(value){draft=value;}
""" + emit + """
emit(); const unsupported=draft.payload.engines;
emit([{engine:"oracle",enabled:true,supported:true}]);
console.log(JSON.stringify({unsupported,supported:draft.payload.engines}));
"""
        result = self.js(script)
        self.assertEqual(result, {"unsupported": ["mysql"], "supported": ["oracle"]})

    def test_unselected_engine_label_matches_the_scrape_drop_rule(self):
        # E2E2 F1: an engine that is not selected but carries no OFF flag keeps its registered
        # scrape jobs (exclusion_publication._disabled_engines), so its label must not read as OFF.
        monitoring = function("Monitoring")
        start = monitoring.index('{r.engine==="oracle"?(r.enabled?')
        end = monitoring.index('}</Checkbox>', start)
        expression = monitoring[start+1:end]
        script = """
const label=(r,data)=>(""" + expression + """);
const server=(engine,enabled,flags)=>({engine,enabled,explicit_off:false,legacy_off:false,...flags});
const cases=[];
for (const engine of ["sqlserver","oracle"]) {
  const scope=engine==="oracle"?"manual_static_scrape":"discovery_and_scrape";
  const row=(enabled,flags)=>({...server(engine,enabled,flags),setting_scope:scope});
  const data=(enabled,flags)=>({engines:[server(engine,enabled,flags)]});
  cases.push([engine,"kept",label(row(false,{}),data(false,{}))]);
  cases.push([engine,"explicit",label(row(false,{explicit_off:true}),data(false,{explicit_off:true}))]);
  cases.push([engine,"legacy",label(row(false,{legacy_off:true}),data(false,{legacy_off:true}))]);
  cases.push([engine,"draft_off",label(row(false,{}),data(true,{}))]);
  cases.push([engine,"on",label(row(true,{}),data(true,{}))]);
}
console.log(JSON.stringify(cases));
"""
        got = {(engine, case): text for engine, case, text in self.js(script)}
        self.assertEqual(got[("sqlserver", "kept")], "자동 발견 선택 안 함 · 등록된 job 수집은 유지")
        self.assertEqual(got[("oracle", "kept")], "수동/정적 수집 선택 안 함 · 등록된 job 수집은 유지")
        for case in ("explicit", "legacy", "draft_off"):
            self.assertEqual(got[("sqlserver", case)], "엔진 수집 중단 선택됨", case)
            self.assertEqual(got[("oracle", case)], "수동/정적 수집 중단 선택됨", case)
        self.assertEqual(got[("sqlserver", "on")], "엔진 수집 선택됨")
        self.assertEqual(got[("oracle", "on")], "수동/정적 수집 선택됨")

    def test_identifier_edit_does_not_submit_or_freeze_engine_selection(self):
        emit = function("emit").split("\n", 1)[0]
        script = """
const rows=[{engine:"mysql",enabled:true,supported:true},
 {engine:"redis",enabled:false,supported:true}], excluded="";
let drafts=[]; function onDraft(value){drafts.push(value.payload);}
""" + emit + """
emit(rows,"target-1",false);
emit(rows,"target-1",true);
console.log(JSON.stringify(drafts));
"""
        result = self.js(script)
        self.assertEqual(result[0], {"kind": "monitoring", "excluded_identifiers": ["target-1"]})
        self.assertEqual(result[1]["engines"], ["mysql"])
        self.assertIn("엔진 선택을 처음 변경하면", function("Monitoring"))

    def test_actual_refresh_handler_reloads_environment_after_observation(self):
        refresh = "async " + function("refreshTargets")
        script = """
const section="monitoring",calls=[]; let result,error="",busy=false;
function beforeSwitch(){return true;} function setBusy(v){busy=v;}
function setError(v){error=v;} function setResult(v){result=v;}
async function api(path,options){calls.push([path,options?.method||"GET"]);
 return {path,data:{monitoring:{}}};}
""" + refresh + """
refreshTargets().then(()=>console.log(JSON.stringify({calls,result,error,busy})));
"""
        result = self.js(script)
        self.assertEqual(result["calls"], [["/api/target-inventory/refresh", "POST"],
                                           ["/api/environment", "GET"]])
        self.assertEqual(result["result"]["path"], "/api/environment")
        self.assertEqual(result["error"], "")
        self.assertFalse(result["busy"])

    def test_registration_and_observation_fields_are_rendered_separately(self):
        monitoring = function("Monitoring")
        for field in ('r.registered_counts?.manual', 'r.registered_counts?.static',
                      'r.observed_status', 'r.observed_counts?.unknown',
                      'r.observed_at', 'r.observed_reason', 'r.registration_note'):
            self.assertIn(field, monitoring)
        for label in ('관측 미확인', '관측 시각 없음', 'Redis/Valkey는 up와 redis_up',
                      '자동 발견 / 수집 경로 설정'):
            self.assertIn(label, monitoring)
        self.assertIn('value==null?"미확인":value', monitoring)
        self.assertIn('unknown:["pending","수집 미확인"]', TARGETS)
        self.assertIn('down:["error","수집/연결 실패"]', TARGETS)


if __name__ == "__main__":
    unittest.main()
