"""일일 보고 수집기 설치 경로: deploy.sh·cleanup.sh 단계, 설치 콘솔 설정·이미지 준비·카드 상태.

AWS·클러스터·docker 는 부르지 않는다. 셸 함수는 deploy.sh·cleanup.sh 에서 그대로 떼어 와 가짜 명령으로 돌린다.
"""
import json
import os
from pathlib import Path
import re
import functools
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from test_console import good_draft, server
import addons
import configgen
from operations import Operations, rds_ca_bundle_sha256

INSTALLER = Path(__file__).resolve().parents[2]
ROOT = INSTALLER.parent
DEPLOY = (INSTALLER / "deploy.sh").read_text(encoding="utf-8")
CLEANUP = (INSTALLER / "cleanup.sh").read_text(encoding="utf-8")
DOCKERFILE = ROOT / "ai-agent" / "daily" / "Dockerfile"
DIGEST = "a" * 64
REGISTRY = "123456789012.dkr.ecr.us-west-2.amazonaws.com"
IMAGE = f"{REGISTRY}/demo/daily-reporting@sha256:{DIGEST}"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def foreign_images(project="demo"):
    """중앙 콘솔 바인딩 검사가 거부하는 이미지: 이 계정·리전 ECR <project>/daily-reporting digest 가 아닌 값."""
    def image(account="123456789012", region="us-west-2", path=f"{project}/daily-reporting", ref=f"@sha256:{DIGEST}"):
        return f"{account}.dkr.ecr.{region}.amazonaws.com/{path}{ref}"
    return {
        "other account": image(account="210987654321"),
        "other region": image(region="us-east-1"),
        "other repository": image(path=f"{project}/collector"),
        "other project": image(path="other/daily-reporting"),
        "nested repository": image(path=f"{project}/daily-reporting/x"),
        "tag only": image(ref=":latest"),
        "uppercase digest": image(ref="@sha256:" + "A" * 64),
        "short digest": image(ref="@sha256:" + "a" * 63),
        "trailing newline": image() + "\n",
        "public registry": f"public.ecr.aws/{project}/daily-reporting@sha256:{DIGEST}",
        "empty": "",
    }
BUNDLE_SHA256 = "90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b"


def function(text, name):
    return re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}\n", text, re.M | re.S).group(0)


def posix(path):
    return str(path).replace("\\", "/")


def bash_has(command):
    try:
        return _run(["bash", "-c", f"command -v {command}"], capture_output=True).returncode == 0
    except OSError:
        return False


HAS_JQ = bash_has("jq")
NO_JQ = "jq 가 없는 환경 (deploy.sh 실행 환경에는 jq 가 필수)"

DEPLOY_PRELUDE = r'''
set -euo pipefail
PROJECT_NAME=demo AWS_ACCOUNT_ID=123456789012 AWS_REGION=us-west-2 EKS_CLUSTER_NAME=base
NAMESPACE="${NS:-db-monitoring}" CONFIG_FILE="${SCRIPT_DIR}/config.yaml"
DAILY_REPORTING_NAME=ai-daily-reporting DAILY_REPORTING_ENABLED="${ENABLED:-true}"
DAILY_REPORTING_IMAGE="${IMAGE}" DAILY_REPORTING_STORAGE_CLASS=gp3 DAILY_REPORTING_STATE_SIZE=1Gi
log_step(){ echo "STEP $*"; }; log_info(){ echo "INFO $*"; }; log_warn(){ echo "WARN $*"; }
log_error(){ echo "ERROR $*"; }; log_detail(){ echo "DETAIL $*"; }
record(){ printf '%s\n' "$*" >> "$CALLS"; }
python3(){ record "python3 $*"; }
'''

CLEANUP_PRELUDE = r'''
set -euo pipefail
PROJECT_NAME=demo AWS_ACCOUNT_ID=123456789012 AWS_REGION=us-west-2 EKS_CLUSTER_NAME=base NAMESPACE=db-monitoring
KUBE_PINNED="${PINNED:-true}" CLEANUP_FAILURES=0 DAILY_REPORTING_NAME=ai-daily-reporting
log_step(){ :; }; log_info(){ echo "INFO $*"; }; log_warn(){ echo "WARN $*"; }; log_error(){ echo "ERROR $*"; }
log_detail(){ :; }; log_skip(){ echo "SKIP $*"; }
record(){ printf '%s\n' "$*" >> "$CALLS"; }
run_or_dry(){ record "RUN $*"; }
'''


class Shell:
    """installer/ 와 ai-agent/setup/ 이 나란한 임시 릴리스 폴더에서 셸 함수를 돌린다."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script_dir = self.root / "installer"
        (self.script_dir / ".generated").mkdir(parents=True)
        setup = self.root / "ai-agent" / "setup"
        setup.mkdir(parents=True)
        for name in ("daily-reporting-install.py", "render-daily-reporting.py"):
            (setup / name).write_text("", encoding="utf-8")
        self.calls = self.root / "calls"
        self.binding = self.script_dir / ".generated" / "daily-reporting-binding.json"

    def run(self, prelude, source, functions, body, **env):
        script = prelude + "".join(function(source, name) for name in functions) + body
        result = _run(["bash", "-c", script], capture_output=True, encoding="utf-8", errors="replace",
                                env={**os.environ, "SCRIPT_DIR": posix(self.script_dir), "CALLS": posix(self.calls),
                                     "IMAGE": IMAGE, **env})
        calls = self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []
        return result, calls


DEPLOY_STEPS = ["_daily_reporting_image", "_daily_reporting_kms", "_daily_reporting_bucket", "_daily_reporting_topic",
                "_daily_reporting_iam", "_daily_reporting_apply", "_daily_reporting_verify"]


class DeployStepTests(unittest.TestCase):
    def setUp(self):
        self.shell = Shell(self)

    def deploy(self, body, functions=("_daily_reporting_names", "_daily_reporting_fail", "_daily_reporting_disable",
                                       "deploy_daily_reporting"), **env):
        return self.shell.run(DEPLOY_PRELUDE, DEPLOY, functions, body, **env)

    def stubbed_steps(self, failing=None):
        # _daily_reporting_kms 가 성공하면 남기는 값
        return "DAILY_REPORTING_KMS_KEY_ARN=arn:aws:kms:us-west-2:123456789012:key/k\n" + "".join(f'{name}(){{ record "{name}"; {"return 1" if name == failing else ":"}; }}\n'
                       for name in DEPLOY_STEPS)

    def test_main_runs_after_alerting_and_before_dashboards(self):
        main = function(DEPLOY, "main")
        daily = main.index("\n    deploy_daily_reporting\n")
        self.assertLess(main.index("\n    setup_alerting\n"), daily)
        self.assertLess(main.index("\n    deploy_auto_discovery\n"), daily)
        self.assertLess(daily, main.index("apply_eks_rules_and_alerting"))
        self.assertLess(daily, main.index("deploy_grafana_dashboards"))

    def test_enabled_outside_db_monitoring_is_refused_before_any_call(self):
        result, calls = self.deploy("deploy_daily_reporting\n", NS="custom-ns")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("db-monitoring", result.stdout)
        self.assertEqual(calls, [])

    def test_load_config_refuses_bad_values(self):
        block = re.search(r"    # --- 일일 파라미터.*?\n    export DAILY_REPORTING_ENABLED[^\n]*\n", DEPLOY, re.S).group(0)
        prelude = DEPLOY_PRELUDE + function(DEPLOY, "_yq_bool") + r'''
yq(){ case "$1" in
  .monitoring.daily_reporting.enabled) echo "${DR_ENABLED}" ;;
  *image*) echo "${DR_IMAGE}" ;;
  *storage_class*) echo "${DR_CLASS:-gp3}" ;;
  *state_size*) echo "${DR_SIZE:-1Gi}" ;;
esac; }
PROJECT_NAME="${DR_PROJECT:-demo}"
'''
        cases = {
            "no repository": ({"DR_IMAGE": f"repo@sha256:{DIGEST}"}, "형식 오류"),
            # $(yq ...) 가 끝 줄바꿈을 지우므로 "trailing newline" 은 load_config 에 닿지 않는다
            **{f"image {name}": ({"DR_IMAGE": image}, "형식 오류") for name, image in foreign_images().items()
               if name != "trailing newline"},
            "storage class": ({"DR_CLASS": "GP3_X"}, "storage_class"),
            "state size": ({"DR_SIZE": "1Ti"}, "state_size"),
            "bucket name": ({"DR_PROJECT": "p" * 40,
                             "DR_IMAGE": f"{REGISTRY}/{'p' * 40}/daily-reporting@sha256:{DIGEST}"}, "63자"),
            "namespace": ({"NS": "other"}, "db-monitoring"),
            "not boolean": ({"DR_ENABLED": "yes"}, "true/false"),
        }
        for name, (env, message) in cases.items():
            with self.subTest(name):
                result, _ = self.shell.run(prelude, DEPLOY, [], block, **{"DR_ENABLED": "true", "DR_IMAGE": IMAGE, **env})
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stdout)
                if name.startswith("image "):
                    self.assertIn(f"'{REGISTRY}/demo/daily-reporting@sha256:<64 hex>'", result.stdout)
        show = block + 'echo "ENABLED=${DAILY_REPORTING_ENABLED}"\n'
        result, _ = self.shell.run(prelude, DEPLOY, [], show, DR_ENABLED="true", DR_IMAGE=IMAGE)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ENABLED=true", result.stdout)
        result, _ = self.shell.run(prelude, DEPLOY, [], show, DR_ENABLED="null", DR_IMAGE="", NS="other")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ENABLED=false", result.stdout)

    def test_load_config_refuses_enabled_without_the_ai_agent_tools(self):
        block = re.search(r"    # --- 일일 파라미터.*?\n    export DAILY_REPORTING_ENABLED[^\n]*\n", DEPLOY, re.S).group(0)
        prelude = DEPLOY_PRELUDE + function(DEPLOY, "_yq_bool") + r'''
yq(){ case "$1" in
  .monitoring.daily_reporting.enabled) echo "${DR_ENABLED}" ;;
  *image*) echo "${IMAGE}" ;;
  *storage_class*) echo gp3 ;;
  *state_size*) echo 1Gi ;;
esac; }
'''
        for name in ("daily-reporting-install.py", "render-daily-reporting.py"):
            with self.subTest(name):
                tool = self.shell.root / "ai-agent" / "setup" / name
                tool.unlink()
                result, _ = self.shell.run(prelude, DEPLOY, [], block, DR_ENABLED="true")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("통합 릴리스 전용", result.stdout)
                result, _ = self.shell.run(prelude, DEPLOY, [], block, DR_ENABLED="false")
                self.assertEqual(result.returncode, 0, result.stdout)
                tool.write_text("", encoding="utf-8")
        result, _ = self.shell.run(prelude, DEPLOY, [], block, DR_ENABLED="true")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_steps_run_in_design_order_and_binding_is_written_last(self):
        result, calls = self.deploy(self.stubbed_steps() + "deploy_daily_reporting\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[:-1], DEPLOY_STEPS)
        binding = calls[-1]
        self.assertIn("daily-reporting-install.py binding ", binding)
        for part in ("--enabled true", "--namespace db-monitoring", f"--image {IMAGE}",
                     f"--out {posix(self.shell.binding)}", "--cluster base",
                     "--kms-key-arn arn:aws:kms:us-west-2:123456789012:key/k"):
            self.assertIn(part, binding)

    def test_failed_step_stops_and_scales_to_zero_and_disables_binding(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        kubectl = 'kubectl(){ record "kubectl $*"; [[ "$1 $2" == "get deployment" ]] && echo deployment.apps/ai-daily-reporting; return 0; }\n'
        result, calls = self.deploy(kubectl + self.stubbed_steps(failing="_daily_reporting_iam") + "deploy_daily_reporting\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("IAM 역할·정책", result.stdout)
        self.assertNotIn("_daily_reporting_apply", calls)
        self.assertIn("kubectl scale deployment ai-daily-reporting -n db-monitoring --replicas=0", calls)
        disable = [c for c in calls if " disable " in c]
        self.assertEqual(len(disable), 1)
        self.assertIn(f"--out {posix(self.shell.binding)}", disable[0])
        self.assertFalse([c for c in calls if " binding " in c])

    def test_failure_without_deployment_or_binding_changes_nothing_else(self):
        kubectl = 'kubectl(){ record "kubectl $*"; echo "Error from server (NotFound)" >&2; return 1; }\n'
        result, calls = self.deploy(kubectl + self.stubbed_steps(failing="_daily_reporting_image") + "deploy_daily_reporting\n")
        self.assertEqual(result.returncode, 1)
        self.assertFalse([c for c in calls if "scale" in c or c.startswith("python3")])

    NOT_FOUND = 'kubectl(){ record "kubectl $*"; echo \'Error from server (NotFound): deployments.apps "ai-daily-reporting" not found\'; return 1; }\n'
    UNREACHABLE = 'kubectl(){ record "kubectl $*"; echo "Unable to connect to the server"; return 1; }\n'

    def test_disabled_without_deployment_is_noop(self):
        result, calls = self.deploy(self.NOT_FOUND + "deploy_daily_reporting\n", ENABLED="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(calls, ["kubectl get deployment ai-daily-reporting -n db-monitoring -o json"])

    def test_disabled_marks_binding_first_even_without_deployment(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        result, calls = self.deploy(self.NOT_FOUND + "deploy_daily_reporting\n", ENABLED="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(calls), 2, calls)
        self.assertIn(" disable ", calls[0])
        self.assertIn(f"--out {posix(self.shell.binding)}", calls[0])
        self.assertEqual(calls[1], "kubectl get deployment ai-daily-reporting -n db-monitoring -o json")

    OWNED = r'''kubectl(){ record "kubectl $*"
  [[ "$1" == get ]] && echo '{"metadata":{"labels":{"app":"ai-daily-reporting"}},"spec":{"replicas":1}}'
  return 0; }
'''
    FAILING_HELPER = 'python3(){ record "python3 $*"; echo "daily reporting install refused: x" >&2; return 2; }\n'
    SHOW_SUMMARY = 'rc=0; deploy_daily_reporting || rc=$?\necho "SUMMARY=${DAILY_REPORTING_SUMMARY}"\nexit "${rc}"\n'

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_disabled_binding_failure_still_stops_the_owned_deployment(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        result, calls = self.deploy(self.FAILING_HELPER + self.OWNED + self.SHOW_SUMMARY, ENABLED="false")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("enabled:false 로 바꾸지 못했습니다", result.stdout)
        self.assertIn("끄기를 완료로 보고하지 않습니다", result.stdout)
        self.assertIn("SUMMARY=disabled (바인딩 갱신 실패)", result.stdout)
        self.assertEqual(len(calls), 3, calls)
        self.assertIn(" disable ", calls[0])
        self.assertEqual(calls[1:], ["kubectl get deployment ai-daily-reporting -n db-monitoring -o json",
                                     "kubectl scale deployment ai-daily-reporting -n db-monitoring --replicas=0"])

    def test_disabled_binding_failure_without_deployment_still_fails(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        result, calls = self.deploy(self.FAILING_HELPER + self.NOT_FOUND + self.SHOW_SUMMARY, ENABLED="false")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Deployment 없음(noop)", result.stdout)
        self.assertIn("SUMMARY=disabled (바인딩 갱신 실패)", result.stdout)
        self.assertFalse([c for c in calls if "scale" in c])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_disabled_binding_failure_with_unlabelled_deployment_still_fails(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        kubectl = r'''kubectl(){ record "kubectl $*"; [[ "$1" == get ]] && echo '{"metadata":{"labels":{}},"spec":{"replicas":1}}'; return 0; }
'''
        result, calls = self.deploy(self.FAILING_HELPER + kubectl + self.SHOW_SUMMARY, ENABLED="false")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("SUMMARY=disabled (바인딩 갱신 실패)", result.stdout)
        self.assertFalse([c for c in calls if "scale" in c])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_disabled_off_contract_binding_stops_the_deployment_and_keeps_the_file(self):
        # 예전 규칙(<프로젝트>/collector) 이미지나 손으로 망가뜨린 목록의 바인딩은 중앙 콘솔도 거부한다.
        # 도우미는 traceback 없이 파일을 고치지 않고 지우라고 안내한다.
        helper = ROOT / "ai-agent" / "setup" / "daily-reporting-install.py"
        config = self.shell.root / "config.yaml"
        config.write_text("databases: {}\n", encoding="utf-8")
        written = _run(
            [sys.executable, str(helper), "binding", "--project", "demo", "--account", "123456789012",
             "--region", "us-west-2", "--cluster", "base", "--namespace", "db-monitoring", "--enabled", "true",
             "--image", IMAGE, "--kms-key-arn", "arn:aws:kms:us-west-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777",
             "--config", str(config), "--out", str(self.shell.binding)], capture_output=True, encoding="utf-8")
        self.assertEqual(written.returncode, 0, written.stderr)
        good = json.loads(self.shell.binding.read_text(encoding="utf-8"))
        real = f'python3(){{ record "python3 $*"; shift; "{posix(sys.executable)}" "{posix(helper)}" "$@"; }}\n'
        cases = {"legacy collector image": ({"image": f"{REGISTRY}/demo/collector@sha256:{DIGEST}"}, "demo/daily-reporting"),
                 "object in secret_arns": ({"secret_arns": [{"a": 1}]}, "secret_arns")}
        for name, (changes, reason) in cases.items():
            with self.subTest(name):
                self.shell.calls.unlink(missing_ok=True)
                self.shell.binding.write_text(json.dumps(dict(good, **changes), indent=2) + "\n", encoding="utf-8")
                before = self.shell.binding.read_bytes()
                result, calls = self.deploy(real + self.OWNED + self.SHOW_SUMMARY, ENABLED="false")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Delete it and deploy again", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn("SUMMARY=disabled (바인딩 갱신 실패)", result.stdout)
                self.assertIn(" disable ", calls[0])
                self.assertEqual(calls[-1], "kubectl scale deployment ai-daily-reporting -n db-monitoring --replicas=0")
                self.assertEqual(self.shell.binding.read_bytes(), before)

    def test_disabled_lookup_error_without_any_deployment_record_warns_and_continues(self):
        result, calls = self.deploy(self.UNREACHABLE + 'deploy_daily_reporting\necho "SUMMARY=${DAILY_REPORTING_SUMMARY}"\n',
                                    ENABLED="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("WARN", result.stdout)
        self.assertIn("SUMMARY=disabled (Deployment 조회 실패, 미확인)", result.stdout)
        self.assertFalse([c for c in calls if "scale" in c])

    def test_disabled_lookup_error_fails_closed_once_deployed(self):
        manifest = self.shell.script_dir / ".generated" / "daily-reporting-manifest.yaml"
        for record in ("binding", "manifest"):
            with self.subTest(record):
                self.shell.calls.unlink(missing_ok=True)
                (self.shell.binding if record == "binding" else manifest).write_text("{}", encoding="utf-8")
                result, calls = self.deploy(self.UNREACHABLE + "deploy_daily_reporting\n", ENABLED="false")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("중지 완료로 보고하지 않습니다", result.stdout)
                self.assertFalse([c for c in calls if "scale" in c])
                self.assertEqual(bool([c for c in calls if " disable " in c]), record == "binding")
                self.shell.binding.unlink(missing_ok=True)
                manifest.unlink(missing_ok=True)

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_disabled_scales_owned_deployment_and_marks_binding(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        kubectl = r'''kubectl(){ record "kubectl $*"
  [[ "$1" == get ]] && echo '{"metadata":{"labels":{"app":"ai-daily-reporting"}},"spec":{"replicas":1}}'
  return 0; }
'''
        result, calls = self.deploy(kubectl + "deploy_daily_reporting\n", ENABLED="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("kubectl scale deployment ai-daily-reporting -n db-monitoring --replicas=0", calls)
        self.assertTrue([c for c in calls if " disable " in c])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_disabled_leaves_unlabelled_deployment_alone(self):
        self.shell.binding.write_text("{}", encoding="utf-8")
        kubectl = r'''kubectl(){ record "kubectl $*"; [[ "$1" == get ]] && echo '{"metadata":{"labels":{}},"spec":{"replicas":1}}'; return 0; }
'''
        result, calls = self.deploy(kubectl + "deploy_daily_reporting\n", ENABLED="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse([c for c in calls if "scale" in c])
        self.assertIn(" disable ", calls[0])

    PVC_NOT_FOUND = 'echo \'Error from server (NotFound): persistentvolumeclaims "ai-daily-reporting-state" not found\'; return 1'

    def apply(self, configmap_lookup, pvc_lookup=PVC_NOT_FOUND):
        kubectl = r'''kubectl(){ record "kubectl $*"
  if [[ "$1 $2" == "get configmap" ]]; then ''' + configmap_lookup + r'''; fi
  if [[ "$1 $2" == "get pvc" ]]; then ''' + pvc_lookup + r'''; fi
  return 0; }
'''
        return self.deploy(kubectl + "_daily_reporting_names\nDAILY_REPORTING_ROLE_ARN=arn:aws:iam::123456789012:role/r\n"
                           "_daily_reporting_apply\n", functions=("_daily_reporting_names", "_daily_reporting_mib",
                                                                  "_daily_reporting_pvc", "_daily_reporting_apply"))

    @staticmethod
    def pvc(storage_class, size, labels=None):
        doc = json.dumps({"metadata": {"labels": {"app": "ai-daily-reporting"} if labels is None else labels},
                          "spec": {"storageClassName": storage_class, "resources": {"requests": {"storage": size}}}})
        return f"echo '{doc}'; return 0"

    def test_existing_configmap_is_left_out_of_the_manifest(self):
        result, calls = self.apply("echo configmap/ai-daily-reporting-config; return 0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        render = next(c for c in calls if "render-daily-reporting.py" in c)
        self.assertIn("--without-configmap", render)
        self.assertNotIn("--without-pvc", render)
        self.assertIn("kubectl get pvc ai-daily-reporting-state -n db-monitoring -o json", calls)
        self.assertIn("--allow-disabled", render)
        self.assertIn(f"--image {IMAGE}", render)
        self.assertLess(calls.index(render), next(i for i, c in enumerate(calls) if c.startswith("kubectl apply -f ")))
        self.assertEqual(calls[-1], "kubectl scale deployment ai-daily-reporting -n db-monitoring --replicas=1")

    def test_missing_configmap_is_created_from_repository_defaults(self):
        result, calls = self.apply('echo \'Error from server (NotFound): configmaps "ai-daily-reporting-config" not found\'; return 1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        render = next(c for c in calls if "render-daily-reporting.py" in c)
        self.assertNotIn("--without-configmap", render)

    def test_configmap_lookup_error_stops_before_apply(self):
        result, calls = self.apply("echo forbidden; return 1")
        self.assertEqual(result.returncode, 1)
        self.assertFalse([c for c in calls if c.startswith("kubectl apply") or "render-daily-reporting.py" in c])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_existing_state_pvc_is_left_out_of_the_manifest(self):
        for name, size in (("same", "1Gi"), ("same quantity", "1024Mi")):
            with self.subTest(name):
                self.shell.calls.unlink(missing_ok=True)
                result, calls = self.apply("return 0", self.pvc("gp3", size))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("--without-pvc", next(c for c in calls if "render-daily-reporting.py" in c))
                self.assertNotIn("WARN", result.stdout)
                self.assertIn("수집 기록 보존", result.stdout)

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_existing_state_pvc_with_other_values_warns_and_is_not_changed(self):
        for storage_class, size in (("gp2", "1Gi"), ("gp3", "2Gi"), ("gp3", "512Mi")):
            with self.subTest(storage_class=storage_class, size=size):
                self.shell.calls.unlink(missing_ok=True)
                result, calls = self.apply("return 0", self.pvc(storage_class, size))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN   상태 PVC ai-daily-reporting-state 가 이미 있어 그대로 둡니다", result.stdout)
                self.assertIn(f"storage_class={storage_class}, state_size={size}", result.stdout)
                self.assertIn("kubectl patch pvc ai-daily-reporting-state -n db-monitoring", result.stdout)
                self.assertIn("--without-pvc", next(c for c in calls if "render-daily-reporting.py" in c))
                self.assertTrue([c for c in calls if c.startswith("kubectl apply -f ")])
                self.assertFalse([c for c in calls if "patch" in c])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_existing_state_pvc_without_the_app_label_warns_and_is_not_labelled(self):
        # 기존 PVC 는 apply 에서 빠져 라벨이 다시 붙지 않는다. cleanup.sh 의 PVC 보호는 app 라벨로 고른다.
        for name, labels in (("no labels", {}), ("other app", {"app": "something-else"})):
            with self.subTest(name):
                self.shell.calls.unlink(missing_ok=True)
                result, calls = self.apply("return 0", self.pvc("gp3", "1Gi", labels))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                warnings = [line for line in result.stdout.splitlines() if line.startswith("WARN")]
                self.assertEqual(len(warnings), 1, result.stdout)
                self.assertIn("cleanup.sh 의 상태 PVC 보호에서 빠집니다", warnings[0])
                self.assertIn("kubectl label pvc ai-daily-reporting-state -n db-monitoring app=ai-daily-reporting",
                              warnings[0])
                self.assertIn("--without-pvc", next(c for c in calls if "render-daily-reporting.py" in c))
                self.assertFalse([c for c in calls if c.startswith("kubectl label")])

    def test_state_pvc_lookup_error_stops_before_apply(self):
        result, calls = self.apply("return 0", "echo forbidden; return 1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("상태 PVC 조회 실패", result.stdout)
        self.assertFalse([c for c in calls if c.startswith("kubectl apply") or "render-daily-reporting.py" in c])

    def test_kms_alias_failure_keeps_the_new_key_and_explains_manual_cleanup(self):
        key = "arn:aws:kms:us-west-2:123456789012:key/1111aaaa-2222-3333-4444-555566667777"
        aws = r'''aws(){ record "aws $*"
  case "$2" in
    describe-key) echo "An error occurred (NotFoundException) when calling the DescribeKey operation" >&2; return 254 ;;
    create-key) echo "KEY" ;;
    create-alias) echo "An error occurred (AccessDeniedException) when calling the CreateAlias operation" >&2; return 254 ;;
  esac; return 0; }
'''.replace("KEY", key)
        result, calls = self.deploy(aws + "_daily_reporting_names\n_daily_reporting_kms\n",
                                    functions=("_daily_reporting_names", "_daily_reporting_kms"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ID 1111aaaa-2222-3333-4444-555566667777", result.stdout)
        self.assertIn("자동으로 지우지 않습니다", result.stdout)
        self.assertIn(f"aws kms schedule-key-deletion --key-id {key} --pending-window-in-days 30 --region us-west-2",
                      result.stdout)
        self.assertIn(f"aws kms create-alias --alias-name alias/demo-daily-reporting --target-key-id {key}", result.stdout)
        self.assertFalse([c for c in calls if "schedule-key-deletion" in c or "enable-key-rotation" in c])

    def test_new_report_topic_is_encrypted_and_tagged(self):
        aws = r'''aws(){ record "aws $*"
  [[ "$2" == get-topic-attributes ]] && { echo "An error occurred (NotFound) when calling the GetTopicAttributes operation" >&2; return 254; }
  return 0; }
'''
        result, calls = self.deploy(aws + '_daily_reporting_names\n_daily_reporting_topic\necho "TOPIC=${DAILY_REPORTING_TOPIC_ARN}"\n',
                                    functions=("_daily_reporting_names", "_daily_reporting_owned", "_daily_reporting_topic"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        create = next(c for c in calls if " create-topic " in c)
        self.assertIn("--name demo-daily-report", create)
        self.assertIn("--attributes KmsMasterKeyId=alias/aws/sns", create)
        self.assertIn("Key=Project,Value=demo", create)
        self.assertIn("TOPIC=arn:aws:sns:us-west-2:123456789012:demo-daily-report", result.stdout)
        self.assertFalse([c for c in calls if "subscribe" in c.lower()])

    @unittest.skipUnless(HAS_JQ, NO_JQ)
    def test_existing_unencrypted_owned_topic_gets_encryption(self):
        aws = r'''aws(){ record "aws $*"
  case "$2" in
    get-topic-attributes) echo '{"Attributes":{}}' ;;
    list-tags-for-resource) echo '{"Tags":[{"Key":"Project","Value":"demo"},{"Key":"ManagedBy","Value":"db-monitoring-platform"}]}' ;;
  esac; return 0; }
'''
        result, calls = self.deploy(aws + "_daily_reporting_names\n_daily_reporting_topic\n",
                                    functions=("_daily_reporting_names", "_daily_reporting_owned", "_daily_reporting_topic"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue([c for c in calls if "set-topic-attributes" in c and "alias/aws/sns" in c])

    def test_image_is_looked_up_by_digest_in_this_account_ecr(self):
        aws = 'aws(){ record "aws $*"; return 255; }\n'
        result, calls = self.deploy(aws + "_daily_reporting_image\n", functions=("_daily_reporting_image",))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn(f"--repository-name demo/daily-reporting --image-ids imageDigest=sha256:{DIGEST}", calls[0])

    def test_image_outside_this_installation_repository_fails_without_lookup(self):
        aws = 'aws(){ record "aws $*"; return 0; }\n'
        for name, image in foreign_images().items():
            with self.subTest(name):
                self.shell.calls.unlink(missing_ok=True)
                result, calls = self.deploy(aws + "_daily_reporting_image\n", functions=("_daily_reporting_image",),
                                            IMAGE=image)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("ERROR", result.stdout)
                self.assertNotIn("WARN", result.stdout)
                self.assertEqual(calls, [])
        self.shell.calls.unlink(missing_ok=True)
        result, calls = self.deploy(aws + "_daily_reporting_image\n", functions=("_daily_reporting_image",))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(calls), 1)

    def test_static_contract(self):
        body = "".join(function(DEPLOY, name) for name in ["_daily_reporting_names", *DEPLOY_STEPS])
        self.assertIn('DAILY_REPORTING_BINDING="${SCRIPT_DIR}/.generated/daily-reporting-binding.json"', body)
        self.assertIn('"${SCRIPT_DIR}/.generated/amp-workspace-id"', DEPLOY)
        for part in ("python3 -m daily.reporting_service validate --config /config", "rollout status deployment",
                     "enable-key-rotation", "BucketOwnerEnforced", "Status=Enabled", '"aws:SecureTransport": "false"'):
            self.assertIn(part, body)
        self.assertNotIn("sns subscribe", body)


class CleanupTests(unittest.TestCase):
    STAND_INS = r'''
kubectl(){ record "kubectl $*"
  case "$2" in
    deployment/*) echo "${DEPLOYMENT_LABEL:-ai-daily-reporting}"; [[ -z "${DEPLOYMENT_ERROR:-}" ]] || return 1 ;;
    serviceaccount/*) echo someone-else ;;
    configmap/*) echo 'Error from server (NotFound): configmaps "ai-daily-reporting-config" not found'; return 1 ;;
  esac; }
aws(){ record "aws $*"
  case "$*" in
    *"get-policy "*) [[ -z "${POLICY_ERROR:-}" ]] || { echo AccessDenied; return 255; }; echo arn ;;
    *list-policy-tags*Project*) echo demo ;;
    *list-policy-tags*ManagedBy*) echo db-monitoring-platform ;;
    *list-policy-versions*) echo v1 ;;
    *get-role*) echo arn ;;
    *list-role-tags*Project*) echo other-project ;;
    *list-role-tags*ManagedBy*) echo db-monitoring-platform ;;
    *) return 1 ;;
  esac; }
'''

    def setUp(self):
        self.shell = Shell(self)

    def cleanup(self, **env):
        functions = ("_daily_reporting_tagged", "_cleanup_daily_reporting_k8s", "_cleanup_daily_reporting_iam",
                     "cleanup_daily_reporting")
        return self.shell.run(CLEANUP_PRELUDE + self.STAND_INS, CLEANUP, functions,
                              'cleanup_daily_reporting\necho "FAILURES=${CLEANUP_FAILURES}"\n', **env)

    def test_only_labelled_and_tagged_resources_are_deleted_and_data_is_kept(self):
        result, calls = self.cleanup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        policy = "arn:aws:iam::123456789012:policy/demo-base-daily-reporting-policy"
        runs = [c for c in calls if c.startswith("RUN ")]
        self.assertIn("RUN kubectl delete deployment/ai-daily-reporting -n db-monitoring --ignore-not-found", runs)
        self.assertFalse([c for c in runs if "serviceaccount" in c or "configmap" in c])
        self.assertIn(f"RUN aws iam delete-policy --policy-arn {policy}", runs)
        self.assertIn(f"RUN aws iam delete-policy-version --policy-arn {policy} --version-id v1", runs)
        self.assertFalse([c for c in runs if "delete-role" in c])
        self.assertIn("SKIP IAM 역할 보존", result.stdout)
        for kept in ("delete-bucket", "schedule-key-deletion", "delete-alias", "delete-topic", "s3 rm", "delete-object"):
            self.assertFalse([c for c in calls if kept in c], kept)
        for guidance in ("aws s3api delete-bucket --bucket demo-daily-123456789012-us-west-2", "schedule-key-deletion",
                         "aws sns delete-topic --topic-arn arn:aws:sns:us-west-2:123456789012:demo-daily-report"):
            self.assertIn(guidance, result.stdout)
        self.assertIn("FAILURES=0", result.stdout)

    def test_lookup_errors_are_counted_and_nothing_is_deleted(self):
        result, calls = self.cleanup(DEPLOYMENT_ERROR="1", DEPLOYMENT_LABEL="Unable to connect", POLICY_ERROR="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FAILURES=2", result.stdout)
        runs = [c for c in calls if c.startswith("RUN ")]
        self.assertFalse([c for c in runs if "deployment/" in c or "delete-policy" in c])

    def test_unpinned_context_skips_kubernetes(self):
        result, calls = self.cleanup(PINNED="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse([c for c in calls if c.startswith("kubectl ")])

    def test_reporting_state_pvc_blocks_cleanup_like_the_daily_journal(self):
        pin = function(CLEANUP, "pin_kube_context")
        guard = pin.index("kubectl get pvc -A -l app=ai-daily-reporting -o name")
        self.assertLess(pin.index("kubectl get pvc -A -l app=ai-daily -o name"), guard)
        end = pin.index("kubeconfig 고정 완료")
        self.assertLess(guard, end)
        self.assertEqual(pin[guard:end].count("exit 1"), 2)
        self.assertIn("no automatic state deletion", pin[guard:end])

    def test_reporting_pvc_carries_the_guarded_label(self):
        render = (ROOT / "ai-agent" / "setup" / "render-daily-reporting.py").read_text(encoding="utf-8")
        self.assertIn('NAME = "ai-daily-reporting"', render)
        self.assertIn('LABELS = {"app": NAME', render)
        self.assertIn('meta("pvc"', render)

    def test_daily_reporting_is_removed_before_prometheus(self):
        main = function(CLEANUP, "main")
        self.assertLess(main.index("pin_kube_context"), main.index("cleanup_daily_reporting\n"))
        self.assertLess(main.index("cleanup_daily_reporting\n"), main.index("cleanup_prometheus"))
        self.assertLess(main.index("cleanup_iam"), main.index("cleanup_daily_reporting_image"))


class ConsoleConfigTests(unittest.TestCase):
    # good_draft(): 123456789012 / us-west-2 / acme-dbmon
    IMAGE = f"{REGISTRY}/acme-dbmon/daily-reporting@sha256:{DIGEST}"

    def draft(self, **daily):
        d = good_draft()
        d["addons"] = {"daily-reporting": {"enabled": True, "image": self.IMAGE, **daily}}
        return d

    def fields(self, draft):
        return {e["field"] for e in configgen.shape_errors(draft) + configgen.validate(draft)}

    def addon_fields(self, draft):
        return {f for f in self.fields(draft) if f.startswith("addons")}

    def test_digest_image_is_accepted_and_rendered(self):
        d = self.draft()
        self.assertEqual(self.addon_fields(d), set())
        daily = server.render_config(d)["monitoring"]["daily_reporting"]
        self.assertEqual((daily["enabled"], daily["image"]), (True, self.IMAGE))

    def test_only_this_installation_ecr_digest_is_accepted(self):
        for name, image in {**foreign_images("acme-dbmon"), "demo project": IMAGE}.items():
            with self.subTest(name):
                self.assertIn("addons.daily-reporting.image", self.fields(self.draft(image=image)))
        self.assertIn("addons.daily-reporting", self.fields(self.draft(image=123)))
        d = self.draft()
        d["aws_region"] = "ap-northeast-2"
        self.assertIn("addons.daily-reporting.image", self.fields(d))
        message = next(e["message"] for e in configgen.validate(self.draft(image=IMAGE))
                       if e["field"] == "addons.daily-reporting.image")
        self.assertIn(f"{REGISTRY}/acme-dbmon/daily-reporting@sha256:", message)

    def test_settings_api_refuses_a_foreign_image_before_saving(self):
        with tempfile.TemporaryDirectory() as data:
            data = Path(data)
            with patch.multiple(server, DATA=data, DRAFT=data / "draft.json", CONFIG=data / "config.yaml",
                                OWNED_EKS=data / "eks-created-by-console", DEPLOYED=data / "deployed.json",
                                JOBS=Mock(running=Mock(return_value=None)), PUBLIC=None):
                server.save_draft(good_draft())
                before = server.DRAFT.read_bytes()
                handler = object.__new__(server.Handler)
                for image in (IMAGE, foreign_images("acme-dbmon")["other account"]):
                    with self.subTest(image=image), self.assertRaises(ValueError):
                        handler._route("POST", "/api/addons/daily-reporting/settings", {}, {"enabled": True, "image": image})
                    self.assertEqual(server.DRAFT.read_bytes(), before)
                handler._route("POST", "/api/addons/daily-reporting/settings", {}, {"enabled": True, "image": self.IMAGE})
                self.assertEqual(server.load_draft()["addons"]["daily-reporting"], {"enabled": True, "image": self.IMAGE})

    def test_enabling_needs_the_ai_agent_tools_of_the_integrated_release(self):
        with tempfile.TemporaryDirectory() as empty:
            with patch.object(configgen, "DAILY_AGENT_DIR", Path(empty)):
                errors = [e for e in configgen.validate(self.draft()) if e["field"] == "addons.daily-reporting"]
                self.assertEqual(len(errors), 1)
                self.assertIn("통합 릴리스 전용", errors[0]["message"])
                self.assertIn("ai-agent/setup/daily-reporting-install.py", errors[0]["message"])
                self.assertEqual(self.addon_fields(self.draft(enabled=False, image="")), set())
        self.assertEqual(configgen.daily_reporting_missing_tools(), [])

    def test_settings_api_refuses_enabling_without_the_tools(self):
        with tempfile.TemporaryDirectory() as data, tempfile.TemporaryDirectory() as empty:
            data = Path(data)
            with patch.multiple(server, DATA=data, DRAFT=data / "draft.json", CONFIG=data / "config.yaml",
                                OWNED_EKS=data / "eks-created-by-console", DEPLOYED=data / "deployed.json",
                                JOBS=Mock(running=Mock(return_value=None)), PUBLIC=None), \
                    patch.object(configgen, "DAILY_AGENT_DIR", Path(empty)):
                server.save_draft(good_draft())
                handler = object.__new__(server.Handler)
                with self.assertRaises(ValueError) as refused:
                    handler._route("POST", "/api/addons/daily-reporting/settings", {}, {"enabled": True, "image": self.IMAGE})
                self.assertIn("통합 릴리스 전용", str(refused.exception))
                handler._route("POST", "/api/addons/daily-reporting/settings", {}, {"enabled": False, "image": ""})
                self.assertIs(server.load_draft()["addons"]["daily-reporting"]["enabled"], False)

    def test_disabled_needs_no_image(self):
        d = self.draft(enabled=False, image="")
        self.assertEqual(self.addon_fields(d), set())
        self.assertIs(server.render_config(d)["monitoring"]["daily_reporting"]["enabled"], False)

    def test_bad_values_are_rejected(self):
        cases = {
            "tag image": ({"image": f"{REGISTRY}/demo/daily-reporting:latest"}, "addons.daily-reporting.image"),
            "no repository path": ({"image": f"daily@sha256:{DIGEST}"}, "addons.daily-reporting.image"),
            "unknown key": ({"storage_class": "gp3"}, "addons.daily-reporting"),
            "not boolean": ({"enabled": "yes"}, "addons.daily-reporting"),
        }
        for name, (daily, field) in cases.items():
            with self.subTest(name):
                self.assertIn(field, self.fields(self.draft(**daily)))
        d = good_draft()
        d["addons"] = {"daily-reporting-v2": {"enabled": True}}
        self.assertIn("addons", self.fields(d))

    def test_name_length_limits_match_deploy_sh(self):
        d = self.draft()
        d["project_name"] = "p" * 40
        self.assertIn("addons.daily-reporting", self.fields(d))

    def test_auto_discovery_settings_are_still_accepted_alongside(self):
        d = self.draft()
        d["addons"]["auto-discovery"] = {"enabled": False, "image": ""}
        self.assertEqual(self.addon_fields(d), set())

    def test_config_without_the_addon_stays_disabled(self):
        daily = (server.render_config(good_draft()).get("monitoring") or {}).get("daily_reporting") or {}
        self.assertFalse(daily.get("enabled", False))

    def test_example_config_documents_the_keys(self):
        import yaml
        example = yaml.safe_load((INSTALLER / "config.example.yaml").read_text(encoding="utf-8"))
        daily = example["monitoring"]["daily_reporting"]
        self.assertEqual(set(daily), {"enabled", "image", "storage_class", "state_size"})
        self.assertIs(daily["enabled"], False)

    def test_settings_api_saves_only_enabled_and_image(self):
        source = (INSTALLER / "console" / "server.py").read_text(encoding="utf-8")
        self.assertIn('if m.group(1) not in {"auto-discovery", "daily-reporting"}', source)
        self.assertIn('keys = ("enabled", "image") if m.group(1) == "daily-reporting"', source)
        self.assertIn('"daily_reporting_image": read_json(DATA / "daily-reporting-image.json").get("image")', source)

    def test_build_and_apply_actions_start_operations(self):
        with patch.object(server, "start_operation", return_value={"id": "job"}) as start, \
                patch.object(server, "load_draft", return_value=good_draft()), \
                patch.object(server, "confirm"), patch.object(server, "assert_deployment_target"):
            server.act_addon("daily-reporting", "build-image", {})
            server.act_addon("daily-reporting", "apply", {"confirm": True})
        self.assertEqual([c.args[:2] for c in start.call_args_list],
                         [("daily-reporting", "build-image"), ("daily-reporting", "apply")])


class AddonCardTests(unittest.TestCase):
    def test_catalog_entry(self):
        entry = addons.BY_ID["daily-reporting"]
        self.assertEqual(entry["kind"], "config")
        self.assertIn("daily-reporting-binding.json", json.dumps(entry, ensure_ascii=False))

    def deployment(self, replicas=1, ready=1, image=IMAGE, progressing=None):
        conditions = [{"type": "Progressing", "status": "True", "reason": progressing}] if progressing else []
        return {"kind": "Deployment", "metadata": {"name": "ai-daily-reporting", "labels": {"app": "ai-daily-reporting"}},
                "spec": {"replicas": replicas, "template": {"spec": {"containers": [{"image": image}]}}},
                "status": {"readyReplicas": ready, "conditions": conditions}}

    def test_states(self):
        on = {"enabled": True, "image": IMAGE}
        other = f"{REGISTRY}/demo/daily-reporting@sha256:{'b' * 64}"
        cases = [
            (None, {"enabled": False}, None, "off"),
            (self.deployment(replicas=0, ready=0), {"enabled": False}, None, "off"),
            (self.deployment(), {"enabled": False}, None, "configured"),
            (None, on, "t", "missing"),
            (self.deployment(replicas=0, ready=0), on, "t", "degraded"),
            (self.deployment(ready=0, progressing="ReplicaSetUpdated"), on, "t", "pending"),
            (self.deployment(ready=0), on, "t", "degraded"),
            (self.deployment(image=other), on, "t", "configured"),
            (self.deployment(), on, None, "configured"),
            (self.deployment(), on, "t", "on"),
        ]
        for deployment, desired, applied, state in cases:
            with self.subTest(state=state, desired=desired, applied=applied):
                self.assertEqual(addons.daily_reporting_state(deployment, desired, applied)["state"], state)

    def test_status_reads_saved_choice_and_binding(self):
        session = Mock(region_name="us-west-2")
        session.client.return_value.get_function.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, "GetFunction")
        with tempfile.TemporaryDirectory() as repo:
            (Path(repo) / ".generated").mkdir()
            (Path(repo) / ".generated" / "daily-reporting-binding.json").write_text(json.dumps({"enabled": True}))
            config = {"project_name": "demo", "monitoring": {"daily_reporting": {"enabled": True, "image": IMAGE}}}
            jobs = [{"id": "apply-1", "kind": "addon", "status": "succeeded",
                     "meta": {"addon": "daily-reporting", "action": "apply", "project": "demo"}}]
            result = addons.status(session, repo, config, data_dir=repo, jobs=jobs)["daily-reporting"]
        self.assertEqual(result["state"], "configured")
        self.assertIn("켜기 선택", result["detail"])
        self.assertIn("중앙 콘솔 바인딩 켜짐", result["detail"])
        self.assertEqual(result["last_job"]["id"], "apply-1")

    def test_card_marks_the_addon_unavailable_without_the_ai_agent_tools(self):
        session = Mock(region_name="us-west-2")
        session.client.return_value.get_function.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, "GetFunction")
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root) / "installer"
            repo.mkdir()
            result = addons.status(session, str(repo), {}, data_dir=root)["daily-reporting"]
            self.assertIn("통합 릴리스 전용", result["unavailable"])
            for rel in configgen.DAILY_TOOLS:
                tool = Path(root) / "ai-agent" / rel
                tool.parent.mkdir(parents=True, exist_ok=True)
                tool.write_text("", encoding="utf-8")
            self.assertNotIn("unavailable", addons.status(session, str(repo), {}, data_dir=root)["daily-reporting"])

    def test_addons_page_has_the_card_controls(self):
        page = (INSTALLER / "console" / "web" / "src" / "pages" / "Addons.jsx").read_text(encoding="utf-8")
        for part in ("daily_reporting_image", "/api/addons/daily-reporting/settings", "daily-reporting",
                     "st.unavailable", "disabled={!!st.unavailable}", "disabled={!!st.unavailable && !form.dr_enabled}"):
            self.assertIn(part, page)


class DailyImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        session = Mock(region_name="us-west-2")
        clients = {}
        session.client.side_effect = lambda name, **kw: clients.setdefault(name, Mock())
        session.client("sts").get_caller_identity.return_value = {
            "Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/Installer/session"}
        config = {"project_name": "demo", "aws_account_id": "123456789012", "aws_region": "us-west-2",
                  "eks": {"cluster_name": "base"}}
        self.runner = Operations(session, INSTALLER, self.data,
                                 {"config": config, "addon": "daily-reporting", "action": "build-image"}, Mock())
        self.runner.base_ready = Mock(return_value="base")
        self.runner.docker_ready = Mock()
        self.runner.command = Mock()
        self.runner.push_image = Mock()
        self.ecr = session.client("ecr")
        self.ecr.exceptions.RepositoryNotFoundException = type("RepositoryNotFoundException", (Exception,), {})
        self.ecr.describe_repositories.return_value = {"repositories": [{
            "repositoryArn": "arn:aws:ecr:us-west-2:123456789012:repository/demo/daily-reporting",
            "repositoryUri": f"{REGISTRY}/demo/daily-reporting", "imageTagMutability": "IMMUTABLE"}]}
        self.ecr.list_tags_for_resource.return_value = {"tags": [{"Key": "Project", "Value": "demo"}]}
        self.ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": f"sha256:{DIGEST}"}]}

    def probe(self, stdout, returncode=0):
        return patch("operations.subprocess.run", return_value=Mock(returncode=returncode, stdout=stdout, stderr=""))

    def test_dockerfile_pins_the_bundle_digest(self):
        self.assertEqual(rds_ca_bundle_sha256(DOCKERFILE), BUNDLE_SHA256)

    def test_build_uses_repository_ai_agent_context_and_records_digest_and_bundle(self):
        with self.probe(f"{BUNDLE_SHA256} 10001\n") as run:
            result = self.runner.execute()
        self.assertEqual(result["status"], "succeeded")
        build = self.runner.command.call_args_list[0].args[0]
        self.assertEqual(build[:3], ["docker", "build", "-f"])
        self.assertEqual(Path(build[3]), DOCKERFILE)
        self.assertEqual(Path(build[-1]), ROOT / "ai-agent")
        self.assertTrue(build[5].startswith(f"{REGISTRY}/demo/daily-reporting:console-"))
        self.assertIn("--entrypoint", run.call_args.args[0])
        self.runner.push_image.assert_called_once()
        record = json.loads((self.data / "daily-reporting-image.json").read_text())
        self.assertEqual(record["image"], IMAGE)
        self.assertEqual(record["rds_ca_bundle_sha256"], BUNDLE_SHA256)
        self.assertIn("built_at", record)

    def test_wrong_bundle_or_root_user_is_not_pushed(self):
        for stdout in (f"{'0' * 64} 10001\n", f"{BUNDLE_SHA256} 0\n", ""):
            with self.subTest(stdout=stdout), self.probe(stdout):
                with self.assertRaisesRegex(ValueError, "RDS CA"):
                    self.runner.daily_reporting_image()
        self.runner.push_image.assert_not_called()
        self.assertFalse((self.data / "daily-reporting-image.json").exists())

    def test_mutable_repository_stops_before_build(self):
        self.ecr.describe_repositories.return_value["repositories"][0]["imageTagMutability"] = "MUTABLE"
        with self.assertRaisesRegex(ValueError, "IMMUTABLE"):
            self.runner.daily_reporting_image()
        self.runner.command.assert_not_called()

    def test_new_repository_is_immutable_scanned_and_tagged(self):
        self.ecr.describe_repositories.side_effect = self.ecr.exceptions.RepositoryNotFoundException()
        self.ecr.create_repository.return_value = {"repository": {
            "repositoryUri": f"{REGISTRY}/demo/daily-reporting", "imageTagMutability": "IMMUTABLE"}}
        with self.probe(f"{BUNDLE_SHA256} 10001\n"):
            self.runner.daily_reporting_image()
        kwargs = self.ecr.create_repository.call_args.kwargs
        self.assertEqual(kwargs["repositoryName"], "demo/daily-reporting")
        self.assertEqual(kwargs["imageTagMutability"], "IMMUTABLE")
        self.assertEqual(kwargs["imageScanningConfiguration"], {"scanOnPush": True})
        self.assertIn({"Key": "Project", "Value": "demo"}, kwargs["tags"])

    def test_foreign_repository_is_not_used(self):
        self.ecr.list_tags_for_resource.return_value = {"tags": [{"Key": "Project", "Value": "other"}]}
        with self.assertRaisesRegex(ValueError, "소유권"):
            self.runner.daily_reporting_image()
        self.runner.command.assert_not_called()

    def test_dockerfile_copy_sources_exist_in_the_build_context(self):
        text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
        sources = [s for line in re.findall(r"^COPY (?!--from)(.+)$", text, re.M)
                   for s in line.split()[:-1] if not s.startswith("--")]
        self.assertIn("daily/scoped_capture.py", sources)
        for source in sources:
            self.assertTrue((ROOT / "ai-agent" / source).exists(), source)


if __name__ == "__main__":
    unittest.main()
