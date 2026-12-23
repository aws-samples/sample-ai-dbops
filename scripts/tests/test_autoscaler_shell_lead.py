"""Execute the actual shared Bash helper with a stub, never AWS/Kubernetes."""
from pathlib import Path
import os
import shutil
import subprocess
import unittest

ROOT=Path(__file__).resolve().parents[2]

def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def bash_path():
    found=shutil.which('bash')
    if found: return found
    git=shutil.which('git')
    candidate=Path(git).parents[1]/'bin/bash.exe' if git else Path('/nonexistent')
    if candidate.exists(): return str(candidate)
    raise AssertionError('Bash required for shared deployment execution tests')

# M1 repair: 분기 입력(TEST_ROOT/ACTION/FAIL_STEP)을 환경변수가 아니라 `-c` 뒤 위치인자로
# 넘긴다. argv 가 동작별로 유일해지므로 리뷰된 child 정책을 '스크립트 1개 승인'이 아니라
# '동작 1개 승인'(엔트리당 max_calls=1)으로 좁힐 수 있다.
HARNESS=r"""
set -eu
TEST_ROOT="$1"
ACTION="$2"
FAIL_STEP="$3"
SCRIPT_DIR="$TEST_ROOT"
DBOPS_CA_ENABLED=false
DBOPS_CA_CLUSTER=test-cluster
DBOPS_CA_NODEGROUP=monitoring-nodes
DBOPS_CA_REGION=ap-northeast-2
DBOPS_CA_ACCOUNT=123456789012
DBOPS_CA_MIN=3
DBOPS_CA_DESIRED=3
DBOPS_CA_MAX=5
DBOPS_CA_IMAGE_TAG=v1.32.0
DBOPS_CA_CONFIG="$TEST_ROOT/.generated/autoscaler-test config.json"
python3() {
    printf 'CALL'
    for arg in "$@"; do printf '|<%s>' "$arg"; done
    printf '\n'
    if [ "$FAIL_STEP" = render ] && [[ "$1" == */render-autoscaler-config.py ]]; then return 17; fi
    if [ "$FAIL_STEP" = validate ] && [ "${2:-}" = validate ]; then return 19; fi
    if [ "$FAIL_STEP" = apply ] && [ "${2:-}" = apply ]; then return 23; fi
    if [ "$FAIL_STEP" = status ] && [ "${2:-}" = status ]; then return 29; fi
}
source "$TEST_ROOT/scripts/autoscaler-deploy.sh"
if [ "$ACTION" = source_only ]; then exit 0; fi
"$ACTION"
"""

# M3 repair: 부모 환경을 그대로 상속하지 않고 화이트리스트로만 구성한다. 이 구성 방식 자체가
# BASH_ENV/ENV/SHELLOPTS/BASHOPTS/CDPATH/BASH_FUNC_* 를 전부 배제한다(아래에서 재확인).
ENV_WHITELIST=('SystemRoot','WINDIR','PATH','TEMP','TMP','TMPDIR')
ENV_FORBIDDEN=('BASH_ENV','ENV','SHELLOPTS','BASHOPTS','CDPATH','GLOBIGNORE','IFS','BASH_XTRACEFD')
# $0 자리. 실제로 실행되지 않는 표시용 이름이다.
ARGV0='dbops-autoscaler-harness'

def minimal_env():
    env={name:os.environ[name] for name in ENV_WHITELIST if name in os.environ}
    assert not any(name in env for name in ENV_FORBIDDEN)
    assert not any(name.startswith('BASH_FUNC_') for name in env)
    return env

def bash_argv(test_root,action,fail_step,harness=None):
    # -p: $BASH_ENV/$ENV 를 읽지 않고, 환경의 셸 함수를 상속하지 않으며,
    #     SHELLOPTS/BASHOPTS/CDPATH/GLOBIGNORE 를 무시한다(--noprofile/--norc 로는 부족).
    return [bash_path(),'--noprofile','--norc','-p','-c',HARNESS if harness is None else harness,
            ARGV0,test_root,action,fail_step]

class ShellExecutionTests(unittest.TestCase):
    def run_helper(self,action,fail=''):
        return _run_argv(bash_argv(ROOT.as_posix(),action,fail),env=minimal_env(),capture_output=True,text=True,timeout=15)
    def test_source_only_has_zero_operations(self):
        p=self.run_helper('source_only');self.assertEqual((p.returncode,p.stdout),(0,''),p.stderr)
    def test_prepare_preserves_false_and_quoted_path(self):
        p=self.run_helper('dbops_autoscaler_prepare')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(p.stdout.count('CALL'),2)
        self.assertIn('|<--enabled>|<false>',p.stdout)
        self.assertIn('|<--max-nodes>|<5>',p.stdout)
        self.assertIn('|<validate>|<--config>|<'+ROOT.as_posix()+'/.generated/autoscaler-test config.json>',p.stdout)
    def test_render_failure_stops_before_validate(self):
        p=self.run_helper('dbops_autoscaler_prepare','render')
        self.assertEqual(p.returncode,17,p.stderr);self.assertEqual(p.stdout.count('CALL'),1)
    def test_validation_failure_propagates(self):
        p=self.run_helper('dbops_autoscaler_prepare','validate');self.assertEqual(p.returncode,19,p.stderr)
    def test_apply_is_explicit_and_propagates_failure(self):
        p=self.run_helper('dbops_autoscaler_apply','apply')
        self.assertEqual(p.returncode,23,p.stderr)
        self.assertEqual(p.stdout.count('CALL'),1);self.assertIn('|<apply>|<--config>',p.stdout);self.assertIn('|<--approve>',p.stdout)
    def test_status_failure_not_masked(self):
        p=self.run_helper('dbops_autoscaler_status','status')
        self.assertEqual(p.returncode,29,p.stderr);self.assertIn('|<status>|<--config>',p.stdout);self.assertNotIn('--approve',p.stdout)

if __name__=='__main__': unittest.main()
