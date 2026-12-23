"""deploy.sh: exporter rollouts never surge, and a failed collector check names the cause."""
import json
import os
import re
import shutil
import stat
import functools
import subprocess
import tempfile
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy.sh"
SOURCE = DEPLOY.read_text(encoding="utf-8")

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function_text(name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", SOURCE, re.S | re.M)
    assert match, name
    return match.group(0)


class ExporterRolloutStrategyTests(unittest.TestCase):
    def test_every_exporter_deployment_replaces_pods_without_surge(self):
        blocks = re.findall(r"  replicas: \$\{EXPORTER_REPLICAS\}\n(?:  #[^\n]*\n)*  strategy:\n    type: RollingUpdate\n"
                            r"    rollingUpdate:\n      maxSurge: 0\n      maxUnavailable: 1\n", SOURCE)
        self.assertEqual(len(blocks), 5)
        self.assertEqual(SOURCE.count("replicas: ${EXPORTER_REPLICAS}"), 5)

    def test_failed_rollout_calls_the_diagnosis(self):
        body = function_text("verify_pipeline")
        failed = body.index("수집기 준비 실패")
        self.assertLess(failed, body.index("explain_unready_collectors"))
        self.assertLess(body.index("explain_unready_collectors"), body.index("return 0", failed))


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class PausedCollectorRestartTests(unittest.TestCase):
    """The central sync CronJob pauses a collector while it swaps settings; the restart must wait it out."""

    def run_restart(self, paused_answers: list, restart_codes: list) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "paused").write_text("\n".join(paused_answers) + "\n", encoding="utf-8")
            (tmp / "codes").write_text("\n".join(str(code) for code in restart_codes) + "\n", encoding="utf-8")
            kubectl = tmp / "kubectl"
            kubectl.write_text(
                "#!/bin/bash\n"
                'pop() { local f="$FAKE/$1" line; line=$(head -n1 "$f"); sed -i.bak 1d "$f"; printf "%s" "$line"; }\n'
                'if [[ "$1" == get ]]; then pop paused; exit 0; fi\n'
                'if [[ "$1 $2" == "rollout restart" ]]; then echo restart >> "$FAKE/calls"; exit "$(pop codes)"; fi\n'
                "exit 1\n", encoding="utf-8")
            kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
            script = ('log_info() { echo "INFO $1"; }\nlog_warn() { echo "WARN $1"; }\nsleep() { :; }\n'
                      + function_text("paused_collectors") + function_text("restart_collectors")
                      + 'NAMESPACE=db-monitoring\nrestart_collectors; echo "rc=$?"\n')
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "FAKE": str(tmp)}
            done = _run(["bash", "-c", script], capture_output=True, text=True, env=env, check=True)
            calls = (tmp / "calls").read_text(encoding="utf-8").split() if (tmp / "calls").exists() else []
            return done.stdout, len(calls)

    def test_waits_until_the_pause_is_released_then_restarts_once(self):
        out, restarts = self.run_restart(["pg-exporter-a ", "pg-exporter-a ", ""], [0])
        self.assertIn("rc=0", out)
        self.assertEqual(restarts, 1)
        self.assertEqual(out.count("중앙 동기화가 수집기를 갱신하는 중입니다 (pg-exporter-a)"), 1)

    def test_retries_when_the_restart_itself_hits_a_pause(self):
        out, restarts = self.run_restart(["", "", ""], [1, 0])
        self.assertIn("rc=0", out)
        self.assertEqual(restarts, 2)
        self.assertIn("수집기 재시작 실패 (1/3)", out)

    def test_gives_up_after_three_failed_restarts(self):
        out, restarts = self.run_restart(["", "", ""], [1, 1, 1])
        self.assertIn("rc=1", out)
        self.assertEqual(restarts, 3)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs bash and jq")
class UnreadyCollectorDiagnosisTests(unittest.TestCase):
    def run_diagnosis(self, pods: dict, logs: dict) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "pods.json").write_text(json.dumps(pods), encoding="utf-8")
            for key, text in logs.items():
                (tmp / f"log-{key}").write_text(text, encoding="utf-8")
            kubectl = tmp / "kubectl"
            kubectl.write_text(
                "#!/bin/bash\n"
                'if [[ "$1" == get ]]; then cat "$FAKE/pods.json"; exit 0; fi\n'
                'if [[ "$1" == logs ]]; then pod="$4"; c="$6"; cat "$FAKE/log-$pod-$c" 2>/dev/null; exit 0; fi\n'
                "exit 1\n", encoding="utf-8")
            kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
            script = (function_text("explain_unready_collectors")
                      + 'NAMESPACE=db-monitoring\nVERIFY_RESULTS=()\nexplain_unready_collectors\n'
                        'printf "%s\\n" "${VERIFY_RESULTS[@]}"\n')
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "FAKE": str(tmp)}
            done = _run(["bash", "-c", script], capture_output=True, text=True, env=env, check=True)
            return [line for line in done.stdout.splitlines() if line.strip()]

    @staticmethod
    def pod(name, statuses=None, conditions=None, phase="Running"):
        return {"metadata": {"name": name}, "status": {"phase": phase, "containerStatuses": statuses or [],
                                                         "conditions": conditions or []}}

    def test_connection_limit_is_named_and_credentials_are_masked(self):
        pods = {"items": [
            self.pod("mysql-exporter-a", [{"name": "mysqld-exporter", "ready": True, "state": {"running": {}}},
                                          {"name": "sql-exporter", "ready": False, "state": {"running": {}}}]),
            self.pod("mysql-exporter-b", [{"name": "mysqld-exporter", "ready": True, "state": {"running": {}}},
                                          {"name": "sql-exporter", "ready": True, "state": {"running": {}}}]),
        ]}
        log = ('level=info msg="starting"\n'
               'level=error msg="Error gathering metrics: mysql://exporter:S3cretValue@db.example.internal:3306/ '
               "Error 1226 (42000): User 'exporter' has exceeded the 'max_user_connections' resource (current value: 5)\"\n")
        lines = self.run_diagnosis(pods, {"mysql-exporter-a-sql-exporter": log})
        text = "\n".join(lines)
        self.assertIn("mysql-exporter-a / sql-exporter", text)
        self.assertNotIn("mysql-exporter-b", text)
        self.assertIn("max_user_connections", text)
        self.assertIn("동시 접속 한도", text)
        self.assertIn("모니터링 계정 만들기", text)
        self.assertNotIn("S3cretValue", text)
        self.assertIn("mysql://***@", text)

    def test_unschedulable_pod_and_network_failure(self):
        pods = {"items": [
            self.pod("pg-exporter-a", [], [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}], "Pending"),
            self.pod("pg-exporter-b", [{"name": "postgres-exporter", "ready": False,
                                        "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]),
        ]}
        lines = self.run_diagnosis(pods, {"pg-exporter-b-postgres-exporter": "ts=1 level=error err=\"dial tcp db.example.internal:5432: i/o timeout\"\n"})
        text = "\n".join(lines)
        self.assertIn("pg-exporter-a / -: Unschedulable", text)
        self.assertIn("pg-exporter-b / postgres-exporter: CrashLoopBackOff", text)
        self.assertIn("보안 그룹과 VPC 피어링", text)
        self.assertNotIn("동시 접속 한도", text)

    def test_all_ready_adds_nothing(self):
        pods = {"items": [self.pod("redis-exporter-a", [{"name": "redis-exporter", "ready": True, "state": {"running": {}}}])]}
        self.assertEqual(self.run_diagnosis(pods, {}), [])


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class CloudWatchNoticeTests(unittest.TestCase):
    """The deployment summary explains the CloudWatch storage scope only where CloudWatch metrics are collected.

    With collection off (the console wizard's default) nothing is stored, so the notice does not apply; it used to be the
    last three lines of every successful deployment log (seen while following the workshop, 2026-12-05).
    """

    NOTICE = "CloudWatch scope 기본값 변경"

    def summary(self, exporter_expected: bool, dynamodb_tables: int) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            yq = Path(tmp) / "yq"
            yq.write_text(f"#!/bin/bash\necho {dynamodb_tables}\n", encoding="utf-8")
            yq.chmod(yq.stat().st_mode | stat.S_IEXEC)
            script = (f"cloudwatch_exporter_expected() {{ return {0 if exporter_expected else 1}; }}\n"
                      + function_text("print_summary")
                      + 'BACKEND=eks CONFIG_FILE=/dev/null VERIFY_RESULTS=("✅ postgresql: pg_up (2 series, 모두 최신)")\nprint_summary\n')
            env = {"PATH": f"{tmp}:{os.environ['PATH']}"}
            return _run(["bash", "-c", script], capture_output=True, text=True, env=env, check=True).stdout

    def test_no_notice_when_cloudwatch_collection_is_off(self):
        out = self.summary(exporter_expected=False, dynamodb_tables=0)
        self.assertNotIn(self.NOTICE, out)
        self.assertNotIn("YACE", out)
        self.assertTrue(out.rstrip().endswith("(2 series, 모두 최신)"), out[-200:])      # 검증 줄이 로그의 끝이다

    def test_notice_when_the_cloudwatch_exporter_is_deployed(self):
        out = self.summary(exporter_expected=True, dynamodb_tables=0)
        self.assertIn(self.NOTICE, out)
        self.assertIn("monitoring.cloudwatch.scope", out)

    def test_notice_when_dynamodb_tables_are_collected(self):
        self.assertIn(self.NOTICE, self.summary(exporter_expected=False, dynamodb_tables=2))


if __name__ == "__main__":
    unittest.main()
