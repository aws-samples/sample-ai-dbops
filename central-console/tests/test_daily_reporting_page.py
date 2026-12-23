"""The daily reporting page (peer-web DailyReporting.jsx) against the console's read()/plan(): the
installer record state, the record's storage/topic suggestions, the installation's databases, the
node username and the TLS options. Pure helpers run in a JavaScript runtime; no network, AWS or SNS."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dbops_console import daily_reporting as DR  # noqa: E402
import daily_install_fixture as FX  # noqa: E402
import page_source  # noqa: E402

PAGE = ROOT / "central-console/peer-web/src/pages/DailyReporting.jsx"
SOURCE = page_source.read(PAGE)
HELPERS = ("clone", "SQL_ENGINES", "TLS_ENGINES", "INSTALL_STATES", "NEEDS", "TLS_MODES", "parseOptions", "tlsMode",
           "withOption", "managedTls", "configUsername", "importNodes", "nodePayload")


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def constant(name):
    found = re.findall(r"^const %s=.*;$" % name, SOURCE, re.M)
    if len(found) != 1:
        raise AssertionError("expected one top-level const %s in DailyReporting.jsx" % name)
    return found[0]


class DailyReportingPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node") or shutil.which("bun")
        if not cls.node:
            raise unittest.SkipTest("JavaScript runtime unavailable")
        cls.helpers = "\n".join(constant(name) for name in HELPERS)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        for rel in ("central-console/dbops_console", "ai-agent/daily"):
            shutil.copytree(ROOT / rel, self.repo / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for rel in (DR.CONFIG_REL, DR.LEGACY_REL):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.repo / rel)

    def javascript(self, script, **values):
        prelude = "".join("const %s=%s;\n" % (key, json.dumps(value)) for key, value in values.items())
        result = _run_fixed([self.node, "-"], input=page_source.JS_TEXT + self.helpers + "\n" + prelude + script, executable=self.node,
                                env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_every_installation_state_and_import_need_has_a_label(self):
        states = set(re.findall(r'"state": "(\w+)"', (ROOT / "central-console/dbops_console/daily_reporting.py").read_text(encoding="utf-8")))
        states |= {"enabled", "disabled"}
        self.assertEqual(set(self.javascript("console.log(JSON.stringify(Object.keys(INSTALL_STATES)));")), states)
        needs = set(re.findall(r'needs\.append\("(\w+)"\)', (ROOT / "central-console/dbops_console/daily_reporting.py").read_text(encoding="utf-8")))
        self.assertTrue(needs)
        self.assertLessEqual(needs, set(self.javascript("console.log(JSON.stringify(Object.keys(NEEDS)));")))

    def test_tls_choices_edit_only_their_option_keys(self):
        result = self.javascript(
            'const base=JSON.stringify({schemas:["app"],tls_required:true},null,2);\n'
            'const auto=withOption(base,"tls_required",undefined),off=withOption(base,"tls_required",false);\n'
            'const bundle=withOption(off,"tls_ca_bundle","/etc/ssl/custom.pem"),cleared=withOption(bundle,"tls_ca_bundle",undefined);\n'
            'console.log(JSON.stringify([JSON.parse(auto),tlsMode(JSON.parse(auto)),tlsMode(JSON.parse(base)),tlsMode(JSON.parse(off)),'
            'JSON.parse(bundle),JSON.parse(cleared),withOption("{broken","tls_required",true),tlsMode(null),Object.keys(TLS_MODES),'
            '[managedTls("db-1.abc.ap-northeast-2.rds.amazonaws.com"),managedTls("MASTER.x.apn2.CACHE.amazonaws.com "),'
            'managedTls("db1.internal"),managedTls(""),managedTls("rds.amazonaws.com.evil.example")]]));')
        self.assertEqual(result[0], {"schemas": ["app"]})
        self.assertEqual(result[1:4], ["auto", "on", "off"])
        self.assertEqual(result[4], {"schemas": ["app"], "tls_required": False, "tls_ca_bundle": "/etc/ssl/custom.pem"})
        self.assertEqual(result[5], {"schemas": ["app"], "tls_required": False})
        self.assertEqual(result[6], "{broken")                       # an unparsable JSON stays for the user to fix
        self.assertEqual(result[7], "auto")
        self.assertEqual(result[8], ["auto", "on", "off"])
        self.assertEqual(result[9], [True, True, False, False, False])

    def test_imported_installation_databases_plan_with_the_warnings_the_page_explains(self):
        FX.install(self.repo)
        view = DR.read(self.repo)
        accepts = FX.validator_accepts_username()                           # no before the collector branch, yes after
        self.assertIs(view["capabilities"]["node_username"], accepts)
        result = self.javascript(
            'const first=importNodes([],suggested,false),again=importNodes(first,suggested,false),withUser=importNodes([],suggested,true);\n'
            'const twice=importNodes([],{nodes:[...suggested.nodes,...suggested.nodes]},false);\n'
            'const mysql=(rows,user)=>rows.filter(n=>n.engine==="mysql").map(n=>nodePayload({...n,database:"appdb"},user));\n'
            'const bare=mysql(first,false),page=mysql(importNodes([],suggested,caps),caps);\n'
            'let refused=false;try{nodePayload({...first[0],_options:"[1]"},false);}catch{refused=true;}\n'
            'console.log(JSON.stringify({first,again:again.length,twice:twice.length,withUser,bare,page,refused,'
            'user:configUsername(suggested,suggested.nodes[0].node.secret_id),none:configUsername(suggested,""),'
            'other:configUsername(suggested,"db-monitoring/other")}));', suggested=view["suggested"], caps=accepts)
        first = result["first"]
        self.assertEqual([n["engine"] for n in first], ["mysql", "valkey"])
        self.assertEqual((result["again"], result["twice"]), (2, 2))       # an id already listed is never imported twice
        self.assertTrue(all("username" not in n for n in first))
        self.assertEqual(json.loads(first[1]["_options"]), {"tls_required": False})
        self.assertEqual([n.get("username") for n in result["withUser"]], ["dbmonitor", None])
        self.assertEqual((result["user"], result["none"], result["other"]), ("dbmonitor", "", ""))
        self.assertTrue(result["refused"])
        bare, page = result["bare"], result["page"]
        self.assertEqual(len(bare), 1)
        self.assertNotIn("_options", bare[0])
        self.assertNotIn("username", bare[0])

        def plan(nodes):
            collection = {"kind": "collection", "source_hash": DR.current_hash(self.repo), "enabled": False,
                          "timezone": "Asia/Seoul", "collection_time": "03:00", "report_time": "04:00",
                          "storage": dict(view["suggested"]["storage"], retention_days=30), "nodes": nodes, "schema_groups": []}
            return DR.plan(self.repo, collection)[2]

        # Without a username the plan explains it, and says so when the validator cannot take one yet.
        warnings = plan(bare)["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("username 이 비어 있습니다", warnings[0])
        self.assertIn("[설치 구성 username 채우기]", warnings[0])
        self.assertEqual("username 을 받지 않아" in warnings[0], not accepts)
        # What the page sends for an import: the installer username only once the validator accepts it.
        if accepts:
            self.assertEqual(page[0]["username"], "dbmonitor")
            self.assertNotIn("warnings", plan(page))
        else:
            self.assertEqual(page, bare)

    def test_username_is_sent_only_when_the_runtime_validator_accepts_it(self):
        result = self.javascript(
            'const n={id:"a",engine:"mysql",username:"dbmonitor",_options:"{}",options:{}};\n'
            'console.log(JSON.stringify([nodePayload(n,false),nodePayload(n,true),nodePayload({...n,username:""},true),'
            'nodePayload({...n,engine:"valkey"},true)]));')
        self.assertEqual(result[0], {"id": "a", "engine": "mysql", "options": {}})
        self.assertEqual(result[1], {"id": "a", "engine": "mysql", "username": "dbmonitor", "options": {}})
        self.assertEqual(result[2], {"id": "a", "engine": "mysql", "options": {}})
        self.assertEqual(result[3], {"id": "a", "engine": "valkey", "options": {}})
        self.assertIn("nodePayload(n,caps.node_username===true)", SOURCE)
        self.assertIn("importNodes(doc.nodes,suggested,caps.node_username===true)", SOURCE)

    def test_the_page_names_the_record_actions_and_the_first_day(self):
        for text in ("설치 기록 값으로 채우기", "설치 기본 토픽 채우기", "설치 구성에서 가져오기", "설치 구성 username 채우기",
                     "TLS 필수 (tls_required)", "CA 번들 경로 (tls_ca_bundle)", "tls_ca_missing", "install.first_day",
                     "install.reason", "install.problems", "suggested.storage", "suggested.topic_arn",
                     "/etc/dbops/tls/rds-global-bundle.pem", "/etc/ssl/certs/ca-certificates.crt", "다음 날짜 수집부터",
                     "Secret 의 username 이 우선", "구독을 그대로 두고 필요하면 토픽 소유자와 확인하세요"):
            self.assertIn(text, SOURCE)
        self.assertNotIn("render-daily-reporting.py", SOURCE)        # the collector now comes from the installer add-on
        self.assertNotRegex(SOURCE, "[\u2013\u2014]")
        self.assertNotIn(b"\r", PAGE.read_bytes())


if __name__ == "__main__":
    unittest.main()
