"""Exercise real cleanup functions with fake AWS calls, without cloud mutations."""
import os
from pathlib import Path
import re
import functools
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'cleanup.sh').read_text()

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function(name):
    return re.search(rf'^{name}\(\) \{{[^\n]*\n.*?^\}}\n', SOURCE, re.M | re.S).group(0)


class CleanupAcceptanceTests(unittest.TestCase):
    def test_amg_deletion_rejoins_and_waits_beyond_old_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            counter = Path(tmp) / "counter"
            counter.write_text("0")
            script = '''
set -euo pipefail
BACKEND=managed DRY_RUN=false DELETE_REUSED=false AMG_WORKSPACE_ID=g-test AWS_REGION=ap-northeast-2
log_step(){ :; }; log_warn(){ :; }; log_error(){ echo "$*"; }
log_info(){ echo "$*"; }; log_detail(){ :; }; log_skip(){ :; }
sleep(){ :; }
run_or_dry(){ echo "UNEXPECTED_DELETE:$*"; return 1; }
aws_lookup_or_gone(){
  n=$(cat "$COUNTER"); n=$((n + 1)); echo "$n" > "$COUNTER"
  if [[ "$n" -gt 32 ]]; then echo DELETED; else echo DELETING; fi
}
''' + function('cleanup_amg') + '\ncleanup_amg\n'
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, "GENERATED_DIR": tmp, "COUNTER": str(counter)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertGreater(int(counter.read_text()), 30)
            self.assertNotIn("UNEXPECTED_DELETE", result.stdout)
            self.assertIn("AMG workspace deleted", result.stdout)

    def test_deleted_peering_is_not_deleted_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "vpc-peering-ids").write_text("pcx-owned\n")
            script = '''
set -euo pipefail
EKS_CLUSTER_NAME=test AWS_REGION=ap-northeast-2
log_step(){ :; }; log_warn(){ :; }; log_error(){ echo "$*"; }
log_info(){ :; }; log_detail(){ :; }; log_skip(){ echo "$*"; }
aws(){ echo sg-test; }
aws_lookup_or_gone(){ echo deleted; }
run_or_dry(){ echo "UNEXPECTED_DELETE:$*"; return 1; }
''' + function('cleanup_network') + '\ncleanup_network\n'
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, "GENERATED_DIR": tmp})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("UNEXPECTED_DELETE", result.stdout)
            self.assertIn("이미 삭제된 VPC 피어링", result.stdout)

    def test_dry_run_summary_lists_only_configured_collectors(self):
        script = '''
set -euo pipefail
CYAN= GREEN= YELLOW= NC= DRY_RUN=true BACKEND=eks KEEP_DATA=false
AMP_MIRROR_ID= EKS_CLUSTER_NAME=test-eks EKS_CLEANUP_RESULT='삭제 예정'
DAILY_REPORTING_RETAINED= LOG_FILE=offline-log KUBE_PINNED=true HAD_GENERATED=false HAD_VPC_PEERING=false
yq(){ case "$1" in *aurora_mysql*) echo 1;; *) echo 0;; esac; }
''' + function("print_summary") + "\nprint_summary\n"
        result = _run(["bash", "-c", script], env={**os.environ, "CONFIG_FILE": "offline-config"},
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("(계획) aurora_mysql 수집기", result.stdout)
        self.assertNotIn("rds_sqlserver 수집기", result.stdout)
        self.assertNotIn("dynamodb 수집기", result.stdout)
        self.assertNotIn("(계획) 이 설치가 만든 VPC 피어링", result.stdout)
        self.assertNotIn("정리 완료!", result.stdout)
        self.assertIn("실제 리소스는 삭제하지 않았습니다", result.stdout)

    def test_noninteractive_confirmation_reads_piped_answer_without_prompt(self):
        script = "FORCE=false YELLOW= NC=\n" + function("confirm") + "\nconfirm '계속하시겠습니까?'\n"
        result = _run(["bash", "-c", script], input="y", text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")

    def test_grafana_remote_command_encodes_script_without_pc_python(self):
        source = (ROOT / "console/host/open-grafana.sh").read_text()
        remote_command = source.split("run_remote() {", 1)[1].split("# 호스트에서 실행할 공통 준비", 1)[0]
        self.assertNotIn("$(python3 -c", remote_command)
        self.assertIn("payload=$(printf", source)
        self.assertIn("base64 -d | bash", source)
        self.assertIn("cmd.exe /c start", source)

    def test_sync_now_returns_job_watcher_result(self):
        source = (ROOT / 'scripts/central-sync.sh').read_text()
        sync = re.search(r'^cmd_sync_now\(\) \{\n.*?^\}\n', source, re.M | re.S).group(0)
        for code in (0, 1):
            script = '''
NAMESPACE=db-monitoring
REPO_DIR="$TEST_REPO"
python3(){ echo "WATCH:$*"; return "$WAIT_CODE"; }
''' + sync + '\ncmd_sync_now\n'
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, 'WAIT_CODE': str(code), 'TEST_REPO': str(ROOT)})
            self.assertEqual(result.returncode, code, result.stdout)
            self.assertIn('run-central-sync.py --namespace db-monitoring', result.stdout)

    def test_ignored_delete_failure_is_still_recorded(self):
        for error, expected in (("AccessDeniedException", 1), ("NoSuchEntity", 0),
                                ("InvalidSecurityGroupRuleId.NotFound", 0)):
            script = '''
CLEANUP_FAILURES=0 DRY_RUN=false
log_error(){ echo "$*"; }; log_skip(){ echo "$*"; }
fail_cmd(){ echo "$TEST_ERROR" >&2; return 1; }
''' + function('run_or_dry') + '''
run_or_dry fail_cmd || true
echo "FAILURES:$CLEANUP_FAILURES"
'''
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, "TEST_ERROR": error})
            self.assertIn(f"FAILURES:{expected}", result.stdout)

    def test_generated_cleanup_removes_only_its_own_kubeconfig(self):
        with tempfile.TemporaryDirectory() as tmp:
            generated = Path(tmp) / "generated"
            generated.mkdir()
            (generated / "cleanup-kubeconfig").write_text("owned")
            caller = Path(tmp) / "caller-kubeconfig"
            caller.write_text("preserve")
            script = '''
set -euo pipefail
log_step(){ :; }; log_info(){ :; }; log_detail(){ :; }
run_or_dry(){ "$@"; }
kubectl(){ echo UNEXPECTED_KUBECONFIG_CHANGE; return 1; }
''' + function("cleanup_generated_files") + "\ncleanup_generated_files\n"
            result = _run(["bash", "-c", script], text=True, capture_output=True,
                                    env={**os.environ, "GENERATED_DIR": str(generated),
                                         "KUBECONFIG": str(caller)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(generated.exists())
            self.assertEqual(caller.read_text(), "preserve")
            self.assertNotIn("UNEXPECTED_KUBECONFIG_CHANGE", result.stdout)

    def test_generated_cleanup_empties_a_linked_state_directory_and_keeps_the_link(self):
        """On the console host .generated links into the persistent state folder: stale records must not survive."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            (state / "eks-rules").mkdir(parents=True)
            for name in ("routes-created", "vpc-peering-ids", "sg-rules-created", "eks-rules/rules.yaml", ".hidden"):
                (state / name).write_text("old record")
            link = Path(tmp) / "generated"
            link.symlink_to(state, target_is_directory=True)
            script = '''
set -euo pipefail
log_step(){ :; }; log_info(){ :; }; log_detail(){ :; }
run_or_dry(){ "$@"; }
''' + function("cleanup_generated_files") + "\ncleanup_generated_files\n"
            result = _run(["bash", "-c", script], text=True, capture_output=True,
                                    env={**os.environ, "GENERATED_DIR": str(link)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(link.is_symlink())
            self.assertTrue(state.is_dir())
            self.assertEqual(list(state.iterdir()), [])

    def run_route_cleanup(self, recorded_peer_state):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "routes-created").write_text("rtb-1|10.0.0.0/16|pcx-old\n")
            script = '''
set -euo pipefail
log_step(){ :; }; log_info(){ :; }; log_detail(){ :; }; log_warn(){ echo "$*"; }
log_error(){ echo "ERROR:$*"; }; log_skip(){ echo "SKIP:$*"; }
run_or_dry(){ echo "MUTATION:$*"; }
aws_lookup_or_gone(){ echo "$PEER_STATE"; }
aws(){ case "$*" in *describe-cluster*) echo sg-eks;; *describe-route-tables*) echo pcx-new;; esac; }
''' + function("cleanup_network") + "\ncleanup_network\n"
            env = {**os.environ, "GENERATED_DIR": tmp, "AWS_REGION": "us-west-2", "EKS_CLUSTER_NAME": "test-eks",
                   "PEER_STATE": recorded_peer_state}
            return _run(["bash", "-c", script], env=env, text=True, capture_output=True)

    def test_stale_route_record_of_a_deleted_peering_is_skipped(self):
        result = self.run_route_cleanup("DELETED")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SKIP:옛 경로 기록 건너뜀", result.stdout)
        self.assertNotIn("delete-route", result.stdout)

    def test_route_changed_while_its_peering_still_exists_stops_cleanup(self):
        result = self.run_route_cleanup("active")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR:경로가 변경되어 보존합니다", result.stdout)
        self.assertNotIn("delete-route", result.stdout)

    def execute(self, name, *, owner=None, lookup_error=None):
        with tempfile.TemporaryDirectory() as tmp:
            if owner:
                (Path(tmp) / 'console-ai-owner').write_text(owner)
            env = {**os.environ, 'GENERATED_DIR': tmp, 'SCRIPT_DIR': str(ROOT),
                   'AWS_ACCOUNT_ID': '123456789012', 'AWS_REGION': 'us-west-2',
                   'PROJECT_NAME': 'test-monitor', 'EKS_CLUSTER_NAME': 'test-eks',
                   'CREATE_VPC_PEERING': 'false', 'DRY_RUN': 'false',
                   'LOOKUP_ERROR': lookup_error or ''}
            script = '''
set -euo pipefail
log_step(){ :; }; log_warn(){ echo "$*"; }; log_error(){ echo "$*"; }
log_info(){ :; }; log_detail(){ :; }; log_skip(){ echo "$*"; }
aws(){ if [[ -n "$LOOKUP_ERROR" ]]; then echo "$LOOKUP_ERROR" >&2; return 1; fi; echo 'sg-existing'; }
run_or_dry(){ echo "MUTATION:$*"; }
''' + function(name) + '\n' + name + '\n'
            return _run(['bash', '-c', script], env=env, text=True, capture_output=True)

    def test_missing_ai_owner_preserves_other_agents(self):
        r = self.execute('cleanup_ai_agent')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('기존 AI 리소스는 보존', r.stdout)

    def test_other_project_ai_owner_is_not_deleted(self):
        r = self.execute('cleanup_ai_agent', owner='123456789012|us-west-2|another-project')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('기존 AI 리소스는 보존', r.stdout)

    def test_no_sg_ledger_preserves_preexisting_rules(self):
        r = self.execute('cleanup_network')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('MUTATION:', r.stdout)
        self.assertIn('기존 규칙은 보존', r.stdout)

    def test_access_denied_is_not_treated_as_missing_eks(self):
        for name in ('pin_kube_context', 'cleanup_eks'):
            with self.subTest(name=name):
                r = self.execute(name, lookup_error='AccessDeniedException')
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn('MUTATION:', r.stdout)

    def test_missing_eks_is_idempotent(self):
        for name in ('pin_kube_context', 'cleanup_eks'):
            with self.subTest(name=name):
                r = self.execute(name, lookup_error='ResourceNotFoundException')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn('MUTATION:', r.stdout)
