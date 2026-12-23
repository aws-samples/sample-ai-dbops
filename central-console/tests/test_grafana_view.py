"""Isolated Grafana view checks, no live network or browser."""
import html.parser
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS = (ROOT / "central-console/web/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "central-console/web/index.html").read_text(encoding="utf-8")

import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class Elements(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.nav = set()
        self.tags = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get('id'): self.ids.add(a['id'])
        if a.get('data-nav'): self.nav.add(a['data-nav'])
        self.tags.append(tag)

RUNNER = r'''
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const TEST_HELPERS = "window.__grafanaTest={app:app,session:session,render:renderGrafanaView,request:requestGrafanaLink};";
if(!source.trimEnd().endsWith("})();")) throw Error("unexpected app footer");
const modified = source.replace(/\}\)\(\);\s*$/, TEST_HELPERS+"})();");
class FakeNode {
  constructor(tag){this.tagName=tag.toUpperCase();this.childNodes=[];this.attributes={};this._value="";this._text="";this.disabled=false;this._listeners={};this.classList={add(){},remove(){}};}
  get firstChild(){return this.childNodes[0]||null;}
  get textContent(){return this.childNodes.length?this.childNodes.map(n=>n.textContent).join(""):this._text;}
  set textContent(v){this.childNodes=[];this._text=String(v);}
  appendChild(n){this.childNodes.push(n);return n;}
  removeChild(n){this.childNodes.splice(this.childNodes.indexOf(n),1);return n;}
  setAttribute(k,v){this.attributes[k]=String(v);}
  removeAttribute(k){delete this.attributes[k];}
  get value(){if(this.tagName!="SELECT")return this._value;return this._value!==""?this._value:this.options[0]?.value||"";}
  set value(v){this._value=String(v);}
  get options(){return this.childNodes.filter(n=>n.tagName=="OPTION");}
  addEventListener(type,fn){(this._listeners[type]??=[]).push(fn);}
  querySelector(){return null;}
  querySelectorAll(){return [];}
}
const elements={};
const document={readyState:"loading",createElement:t=>new FakeNode(t),getElementById(id){return elements[id]??=new FakeNode(["grafana-dashboard","grafana-target","grafana-period"].includes(id)?"select":"div")},querySelector:()=>null,querySelectorAll:()=>[],addEventListener(){}};
document.body=new FakeNode("body");
const window={location:{hash:""},addEventListener(){}};
let calls=[];let response={url:"https://g.example.test/d/one?from=now-6h&to=now&var-instance=db01"};
let fetch=(url)=>{calls.push(url);return Promise.resolve({ok:true,headers:{get:()=>"application/json"},json:async()=>response})};
const ctx=vm.createContext({document,window,URL,Promise,console,fetch});
vm.runInContext(modified,ctx);
vm.runInContext(`
const t=window.__grafanaTest;t.app.pane="grafana-view";t.session.user={role:"viewer"};
t.app.state={sections:{connections:{grafana_url:"https://g.example.test",grafana_dashboards:[{title:"<img onerror=alert(1)>",url:"https://g.example.test/d/one"}]},targets:[{id:"db01"},{id:"unsafe&target=all"}]}};
t.render();document.getElementById("grafana-target").value="db01";
const period=document.getElementById("grafana-period"); const timeOption=document.createElement("option"); timeOption.value="now-6h"; period.appendChild(timeOption); period.value="now-6h";
`,ctx);
(async()=>{
 const node=elements["grafana-dashboard"];
 const names=node.options.map(n=>n.textContent);
 const targets=elements["grafana-target"].options.map(n=>n.value);
 await ctx.window.__grafanaTest.request();
 const result=elements["grafana-link-result"];
 const good={names,targets,calls:[...calls],label:result.textContent,href:result.firstChild?.href,rel:result.firstChild?.rel, values:[elements["grafana-dashboard"].value,elements["grafana-target"].value,elements["grafana-period"].value],status:elements["grafana-link-status"].textContent};
 calls=[];response={url:"https://evil.test/d/one"};await ctx.window.__grafanaTest.request();
 const evil={count:result.childNodes.length,status:elements["grafana-link-status"].textContent};
  const t=ctx.window.__grafanaTest;
  t.app.state.sections.connections.grafana_url="";
  response={url:"https://g.example.test/d/one?from=now-6h&to=now&var-instance=db01"};
  await t.request();
  const blankOrigin={count:result.childNodes.length,href:result.firstChild?.href};
  const rejected=[];
  for(const url of ["http://g.example.test/d/one", "https://private-user:private-pass@g.example.test/d/one", "https://g.example.test/d/one?token=private", "https://g.example.test:8443/d/one", "https://g.example.test/d/other"]){
    response={url};await t.request();rejected.push(result.childNodes.length);
  }
  t.app.state.sections.connections.grafana_url="https://g.example.test";
  const original=t.app.state.sections.connections.grafana_dashboards[0];
  const second={title:"second",url:"https://g.example.test/d/two"};
  t.app.state.sections.connections.grafana_dashboards=[original,second];t.render();
  elements["grafana-dashboard"].value="1";elements["grafana-target"].value="db01";
  t.app.state.sections.connections.grafana_dashboards=[second,original];t.render();
  const preserved={dashboard:elements["grafana-dashboard"].value,target:elements["grafana-target"].value,period:elements["grafana-period"].value};
  let finish;
  ctx.fetch=()=>new Promise(resolve=>{finish=resolve});
  const pending=t.request();t.render();
  finish({ok:true,headers:{get:()=>"application/json"},json:async()=>({url:"https://g.example.test/d/two"})});
  await pending;
  const staleCount=result.childNodes.length;
  const logoutPending=t.request();t.session.user=null;
  finish({ok:true,headers:{get:()=>"application/json"},json:async()=>({url:"https://g.example.test/d/two"})});
  await logoutPending;
  const logoutCount=result.childNodes.length;
  t.session.user={role:"viewer"};
  t.app.state.sections.connections.grafana_dashboards=[];
 ctx.window.__grafanaTest.render();calls=[];await ctx.window.__grafanaTest.request();
 console.log(JSON.stringify({good,evil,blankOrigin,rejected,preserved,staleCount,logoutCount,empty:{disabled:elements["grafana-link-request"].disabled,calls}}));
})().catch(e=>{console.error(e);process.exitCode=1});
'''

class GrafanaViewTests(unittest.TestCase):
    def test_html_has_separate_view_without_iframe(self):
        p=Elements();p.feed(HTML)
        self.assertIn('grafana-view',p.nav)
        self.assertTrue({'pane-grafana-view','grafana-dashboard','grafana-target','grafana-period','grafana-link-request','grafana-link-result'}<=p.ids)
        self.assertNotIn('iframe',p.tags)
        self.assertIn('차트 데이터는 Grafana 화면에서 표시',HTML)
    def test_link_validation_offline(self):
        # Windows 배치 shim(node.cmd 등)은 PTY 안에서 멈춘다 — 실행 파일만 쓴다.
        runtime=shutil.which('bun.exe') or shutil.which('node.exe')
        if runtime is None:
            candidate=shutil.which('bun') or shutil.which('node')
            if candidate and not candidate.lower().endswith(('.cmd', '.bat', '.ps1')):
                runtime=candidate
        self.assertIsNotNone(runtime, 'node/bun runtime is required for Grafana verification')
        result=_run_fixed([runtime,'-e',RUNNER,str(ROOT/'central-console/web/app.js')],capture_output=True,text=True,encoding="utf-8",timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        r=json.loads(result.stdout)
        self.assertEqual(r['good']['names'],['<img onerror=alert(1)>'])
        self.assertEqual(r['good']['targets'],['','db01'])
        self.assertEqual(len(r['good']['calls']),1)
        self.assertIn('target=db01',r['good']['calls'][0])
        self.assertIn('from=now-6h',r['good']['calls'][0])
        self.assertIn('새 탭',r['good']['label'])
        self.assertEqual(r['good']['rel'],'noopener noreferrer')
        self.assertEqual(r['blankOrigin']['count'],1)
        self.assertTrue(r['blankOrigin']['href'].startswith('https://g.example.test/d/one?'))
        self.assertEqual(r['rejected'],[0,0,0,0,0])
        self.assertEqual(r['evil']['count'],0)
        self.assertIn('검증할 수 없는',r['evil']['status'])
        self.assertTrue(r['empty']['disabled'])
        self.assertEqual(r['empty']['calls'],[])
        self.assertEqual(r['preserved'],{'dashboard':'0','target':'db01','period':'now-6h'})
        self.assertEqual(r['staleCount'],0)
        self.assertEqual(r['logoutCount'],0)
    def test_no_embed_or_browser_redirect(self):
        fragment=JS.split('/* ---------- Grafana 차트 링크:')[1].split('/* ---------- 연결 ---------- */')[0]
        self.assertNotIn('iframe',fragment)
        self.assertNotIn('window.open',fragment)
        self.assertNotIn('innerHTML',fragment)

if __name__=='__main__':unittest.main()
