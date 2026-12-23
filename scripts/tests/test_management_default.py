"""Default management deployment gates; shell commands are local stubs only."""
from pathlib import Path
import os
import subprocess
import pytest
ROOT=Path(__file__).resolve().parents[2]
BASH=Path.home()/"AppData/Local/Programs/Git/bin/bash.exe"
if not BASH.is_file():
 import shutil
 BASH=shutil.which("bash")
def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def run(tmp_path,body,config=True):
 if not BASH:pytest.skip("GNU Bash unavailable")
 (tmp_path/"scripts").mkdir()
 (tmp_path/"scripts/deploy-management.sh").write_text("#!/bin/bash\nprintf '%s %s\\n' \"$1\" \"${MANAGEMENT_OFFLINE:-}\" >> \"$TRACE\"\nexit \"${STUB_RC:-0}\"\n",encoding="utf-8")
 if config:(tmp_path/"management.yaml").write_text("edition: workshop\n",encoding="utf-8")
 env=dict(os.environ,SCRIPT_DIR=str(tmp_path),TRACE=str(tmp_path/"trace.log"))
 env.pop("MANAGEMENT_CONFIG",None)
 env.pop("ENABLE_MANAGEMENT_CONSOLE",None)
 r=_run_argv([str(BASH),"--noprofile","--norc","-c",'source "$1"; '+body,"test",str(ROOT/"scripts/lib/management-default.sh")],env=env,capture_output=True,text=True,encoding="utf-8",timeout=10)
 trace=(tmp_path/"trace.log").read_text() if (tmp_path/"trace.log").exists() else ""
 return r,trace
def test_default_enabled_preflight_is_offline(tmp_path):
 r,trace=run(tmp_path,"dbops_management_preflight")
 assert r.returncode==0,r.stderr
 assert trace.strip()=="plan true"
def test_missing_config_stops_without_external_command(tmp_path):
 r,trace=run(tmp_path,"dbops_management_preflight",config=False)
 assert r.returncode==20
 assert not trace
def test_disable_is_incomplete_not_success(tmp_path):
 r,trace=run(tmp_path,"ENABLE_MANAGEMENT_CONSOLE=false; dbops_management_preflight")
 assert r.returncode==60
 assert not trace
def test_apply_failure_does_not_run_status(tmp_path):
 r,trace=run(tmp_path,"export STUB_RC=50; dbops_management_apply")
 assert r.returncode==50
 assert trace.strip()=="apply false"
def test_apply_and_status_share_wrapper(tmp_path):
 r,trace=run(tmp_path,"dbops_management_apply")
 assert r.returncode==0,r.stderr
 assert trace.splitlines()==["apply false","status false"]
