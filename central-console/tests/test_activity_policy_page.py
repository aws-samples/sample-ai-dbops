from pathlib import Path
import json, os, re, shutil, subprocess, sys, unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from dbops_console import activity_policies
import page_source

ROOT=Path(__file__).resolve().parents[2]
SOURCE=page_source.read(ROOT/"central-console/peer-web/src/pages/ActivityPolicies.jsx")


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class ActivityPolicyPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node=shutil.which("node") or shutil.which("bun")
        if not cls.node:raise unittest.SkipTest("JavaScript runtime unavailable")
        cls.data=activity_policies.read(ROOT)
        cls.constants="\n".join(re.findall(r"^const (?:ENGINES|MODES|RUNTIME) = .*;$",SOURCE,re.M))

    def javascript(self,script):
        result=_run_fixed([self.node,"-"],input=page_source.JS_TEXT+self.constants+"\n"+script,executable=self.node,
                              env=os.environ.copy(),capture_output=True,text=True,encoding="utf-8",timeout=20)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)

    def test_real_catalog_and_each_supported_runtime_status_render(self):
        expression=re.search(r"^  const valid = (.*);$",SOURCE,re.M).group(1)
        script="const data="+json.dumps(self.data)+"; const items=data.items;\n"
        script+="const valid=()=>!!("+expression+"); const results=[valid()];\n"
        script+='for(const status of ["env_injection_required","not_applicable","legacy_unbound","connected","unknown"]){items[0].policy.runtime_status=status;results.push(valid());}\nconsole.log(JSON.stringify(results));'
        self.assertEqual(self.javascript(script),[True,True,True,True,False,False])

    def test_default_is_only_available_for_configured_records_and_emits_revert(self):
        options=re.search(r"^  const options = (.*);$",SOURCE,re.M).group(1)
        emit=re.search(r"  function emit\(value\) \{[\s\S]*?\n  \}",SOURCE).group(0)
        script='let policy={configured:false,allowed_modes:["report_only"]}; const build=()=>'+options+';\n'
        script+='const noRecord=build().find(o=>o.value==="default").disabled; policy.configured=true;const options=build();\n'
        script+='const selected={action_id:"MY-TS-002-A02",engine_key:"mysql"},data={source_hash:"test-hash"},detail={},disabled=false;let mode="report_only",draft=null;const setMode=v=>{mode=v;},onDraft=v=>{draft=v;};\n'
        script+=emit+'\nemit("default"); console.log(JSON.stringify([noRecord,options.find(o=>o.value==="default").disabled,mode,draft]));'
        result=self.javascript(script)
        self.assertEqual(result[:3],[True,False,"default"])
        self.assertEqual(result[3]["payload"]["mode"],"default")
        self.assertEqual(result[3]["section"],"activity_policies")

    def test_orphan_cleanup_button_uses_full_reviewed_draft_only(self):
        ids = re.search(r"^  const orphanIds = (.*);$", SOURCE, re.M).group(1)
        allowed = re.search(r"^  const canCleanOrphans = (.*);$", SOURCE, re.M).group(1)
        submit = re.search(r"onClick=\{\(\)=>(onDraft\([^\n]*\))\}>전체 orphan 정리 초안 만들기", SOURCE).group(1)
        script = "function check(orphans,disabled,saving,hash){const data={source_hash:hash};\n"
        script += "const orphanIds = " + ids + "; const canCleanOrphans = " + allowed + ";\n"
        script += "let draft=null;const onDraft=value=>{draft=value};if(canCleanOrphans){" + submit + ";}return [canCleanOrphans,draft];}\n"
        script += "const valid=[{action_id:'OUTSIDE_A'},{action_id:'OUTSIDE_B'}];const hash='a'.repeat(64);\n"
        script += "console.log(JSON.stringify([check(valid,false,false,hash),check(valid,true,false,hash),check(valid,false,true,hash),check(valid,false,false,'bad'),check([valid[0],valid[0]],false,false,hash),check([],false,false,hash)]));"
        result = self.javascript(script)
        self.assertEqual(result[0], [True, {"section": "activity_policies", "payload": {
            "remove_orphans": True, "action_ids": ["OUTSIDE_A", "OUTSIDE_B"], "source_hash": "a" * 64}}])
        self.assertEqual(result[1:], [[False, None]] * 5)

    def test_orphan_cleanup_keeps_full_legacy_ids_and_has_an_explicit_full_id_view(self):
        ids = re.search(r"^  const orphanIds = (.*);$", SOURCE, re.M).group(1)
        allowed = re.search(r"^  const canCleanOrphans = (.*);$", SOURCE, re.M).group(1)
        submit = re.search(r"onClick=\{\(\)=>(onDraft\([^\n]*\))\}>전체 orphan 정리 초안 만들기", SOURCE).group(1)
        prefix = "OUTSIDE_" + "x" * 142
        originals = [prefix + "A", prefix + "B", "오래된 활동 ID", "OUTSIDE with spaces"]
        script = "const orphans=" + json.dumps([{"action_id": value, "display_id": value[:100] + ("…" if len(value) > 100 else "")} for value in originals], ensure_ascii=False) + ";"
        script += "const disabled=false,saving=false,data={source_hash:String.fromCharCode(97).repeat(64)};"
        script += "const orphanIds=" + ids + "; const canCleanOrphans=" + allowed + ";"
        script += "let draft=null;const onDraft=value=>{draft=value};if(canCleanOrphans){" + submit + ";}console.log(JSON.stringify([canCleanOrphans,draft,orphans.map(o=>o.display_id)]));"
        allowed_now, draft, displayed = self.javascript(script)
        self.assertTrue(allowed_now)
        self.assertEqual(draft["payload"]["action_ids"], originals)
        self.assertEqual(displayed[0], displayed[1])
        self.assertIn("<summary>원본 액션 ID 전체 확인</summary>", SOURCE)
        self.assertIn("{o.action_id}</code>", SOURCE)

    def test_unverified_executor_and_orphan_effects_are_conditional(self):
        self.assertIn('env_injection_required:"실행기 정책 주입·제한 적용 미확인"', SOURCE)
        self.assertNotIn('connected:"설정 파일 연결 경로 확인', SOURCE)
        self.assertIn('정책 파일이 실행기에 실제 주입된 경우에만 적용되며, 미주입이면 적용되지 않습니다.', SOURCE)
        self.assertIn('원격 주입·실행 여부는 확인되지 않았습니다.', SOURCE)
        expression = re.search(r"^  const orphanEffect = (.*);$", SOURCE, re.M).group(1)
        result = self.javascript('const effects=' + expression + ';console.log(JSON.stringify(effects));')
        self.assertEqual(result, {
            'all_auto_report_only_for_engine': '해당 엔진의 자동 실행만 보고 전용으로 제한',
            'policy_file_unreadable_all_actions_blocked': '정책 파일 무효 · 모든 조치 판단 차단',
            'linked_action_report_only': '검토된 연결 조치를 보고 전용으로 제한',
            'linked_action_approval_cap': '검토된 연결 조치의 자동 실행을 승인 필수로 제한',
            'none_beyond_report_only': '추가 제한 없음',
        })

    def test_independent_review_page_renders_policy_plan_warnings(self):
        review = page_source.read(ROOT / "central-console/peer-web/src/pages/ChangeReview.jsx")
        expression = re.search(r"\{(\[\.\.\.new Set\(.*?\)\])\.map\(\(note,i\)", review).group(1)
        warnings = activity_policies._removal_warnings([
            {"runtime_effect": "all_auto_report_only_for_engine"},
            {"runtime_effect": "linked_action_report_only"},
        ])
        script = "const change=" + json.dumps({"plan": {"warnings": warnings}}) + ";"
        self.assertEqual(self.javascript(script + "console.log(JSON.stringify(" + expression + "));"), warnings)
        self.assertIn('type="warning">{note}</Alert>', review)

    def test_page_displays_notes_and_shared_execution_constraints(self):
        self.assertIn("Array.isArray(data.notes)",SOURCE)
        self.assertIn("RUNTIME[policy.runtime_status]",SOURCE)
        self.assertIn("가장 제한적인 설정을 함께 적용",SOURCE)
        self.assertNotIn('runtime_status==="not_connected"',SOURCE)
        self.assertNotIn("이 파일은 기존 실행 경로를 켜거나 끄지 않습니다",SOURCE)


if __name__=="__main__":unittest.main()
