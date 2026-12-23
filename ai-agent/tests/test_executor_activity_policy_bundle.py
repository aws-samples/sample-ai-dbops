"""No AWS: the executor package carries the activity policy only when asked, and the template says so honestly."""
import functools
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml
import subprocess


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(AGENT), str(AGENT / "gateway" / "src")]


def _build():
    spec = importlib.util.spec_from_file_location("executor_build_tested", AGENT / "executor" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: {"!" + suffix: _raw(loader, node)})


def _load_template(text):
    """yaml.load(text, Loader=_Loader) 와 같다. _Loader 는 SafeLoader 하위 클래스다."""
    loader = _Loader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _raw(loader, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


def _stub_psycopg(monkeypatch):
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        from unittest import mock
        stub = mock.MagicMock()
        monkeypatch.setitem(sys.modules, "psycopg2", stub)
        monkeypatch.setitem(sys.modules, "psycopg2.sql", stub.sql)


def test_not_bundled_without_a_source(tmp_path):
    assert _build().bundle_activity_policy(tmp_path, None) == "not_bundled"
    assert not (tmp_path / "config").exists()


def test_invalid_policy_fails_the_build(tmp_path, monkeypatch):
    _stub_psycopg(monkeypatch)
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(Exception) as caught:
        _build().bundle_activity_policy(tmp_path / "pkg", str(bad))
    assert "psycopg2" not in str(caught.value)
    assert not (tmp_path / "pkg" / "config" / "activity-policies.json").exists()


def test_valid_policy_is_copied(tmp_path, monkeypatch):
    _stub_psycopg(monkeypatch)
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"schema": "dbops.console.activity_policies/v1", "items": []}), encoding="utf-8")
    assert _build().bundle_activity_policy(tmp_path / "pkg", str(good)) == "bundled"
    assert (tmp_path / "pkg" / "config" / "activity-policies.json").read_bytes() == good.read_bytes()


def test_template_injects_env_only_when_bundled():
    doc = _load_template((AGENT / "executor" / "template.yaml").read_text(encoding="utf-8"))
    assert doc["Parameters"]["ActivityPolicyBundled"]["Default"] == "no"
    env = doc["Resources"]["ExecutorFunction"]["Properties"]["Environment"]["Variables"]
    assert "ActivityPolicy" in str(env["AIOPS_ACTIVITY_POLICY_FILE"])
    assert "/var/task/config/activity-policies.json" in str(env["AIOPS_ACTIVITY_POLICY_FILE"])



def _deploy_shell(tmp_path, *, previous="no", policy=False, request_id="a" * 32, env_name="example-env", base_engines="Pg Mysql SqlServer"):
    import subprocess

    bash = shutil.which("bash")
    if os.name == "nt":
        candidates = [
            Path.home() / "AppData/Local/Programs/Git/bin/bash.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Git/bin/bash.exe",
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Git/bin/bash.exe",
            Path(bash) if bash else None,
        ]
        bash = next((str(path) for path in candidates if path and path.is_file()
                     and "git" in (part.lower() for part in path.parts)), None)
    if bash is None or not Path(bash).is_file():
        pytest.skip("Bash unavailable")
    log = tmp_path / "calls.log"
    build = tmp_path / "build-stub"
    build.write_text('#!/bin/sh\nprintf "build\\n" >> "$STUB_LOG"\n', encoding="utf-8", newline="\n")
    build.chmod(0o755)
    policy_file = tmp_path / "policy.json"
    if policy:
        policy_file.write_text('{"schema":"dbops.console.activity_policies/v1","items":[]}', encoding="utf-8")
    fake = r'''
command() {
  [ "$1" = aws ] || exit 96
  shift
  fake_aws "$@"
}
fake_aws() {
  while [[ "$1" == --profile || "$1" == --region ]]; do shift 2; done
  printf '%s\n' "$*" >> "$STUB_LOG"
  case "$1:$2" in
    sts:get-caller-identity) printf '111122223333\tarn:aws:sts::111122223333:assumed-role/fake/session\n';;
    cloudformation:describe-stacks)
      case "$*" in
        *Outputs*) :;;
        *) [[ "${AWS_CLI_ERROR_FORMAT:-}" == legacy ]] || return 94;;
      esac
      case "$*" in
        *Outputs*) :;;
        *) case "$STUB_PREVIOUS" in
             yes|no|None) printf '%s\n' "$STUB_PREVIOUS";;
             missing_parameter) :;;
             absent|absent_crlf|absent_single_line|absent_v2|absent_v2_crlf|absent_enhanced|other_stack|wrong_code|throttled|empty_error|extra_detail)
               local detail='An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id example-env-executor does not exist'
               case "$STUB_PREVIOUS" in
                 absent) printf '\n%s\n' "$detail" >&2;;
                 absent_crlf) printf '\r\n%s\r\n' "$detail" >&2;;
                 absent_single_line) printf '%s\n' "$detail" >&2;;
                 absent_v2) printf 'aws: [ERROR]: %s\n' "$detail" >&2;;
                 absent_v2_crlf) printf '\r\naws: [ERROR]: %s\r\n' "$detail" >&2;;
                 absent_enhanced) printf 'aws: [ERROR]: %s\nAdditional error details: unknown\n' "$detail" >&2;;
                 other_stack) printf '\nAn error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id other-executor does not exist\n' >&2;;
                 wrong_code) printf '\nAn error occurred (AccessDenied) when calling the DescribeStacks operation: Stack with id example-env-executor does not exist\n' >&2;;
                 throttled) printf '\nAn error occurred (Throttling) when calling the DescribeStacks operation: Stack with id example-env-executor does not exist\n' >&2;;
                 empty_error) :;;
                 extra_detail) printf '\n%s\nAdditional error details: ambiguous\n' "$detail" >&2;;
               esac
               return 255;;
             error) printf 'AccessDenied: no permission\n' >&2; return 255;;
             noisy_yes) printf 'deprecated option\n' >&2; printf 'yes\n';;
             noisy_no) printf 'deprecated option\n' >&2; printf 'no\n';;
           esac;;
      esac;;
    cloudformation:list-exports)
      # 기반 스택이 켠 엔진의 읽기 전용 시크릿만 Export 가 있다 (STUB_BASE_ENGINES). 그 밖의 조회는 버킷 이름을 돌려준다
      case "$*" in
        *ReadonlySecretArn*)
          for key in $STUB_BASE_ENGINES; do
            case "$*" in *"-${key}ReadonlySecretArn'"*) printf 'example-secret\n';; esac
          done;;
        *) printf 'offline-bucket\n';;
      esac;;
    cloudformation:deploy|s3:cp) :;;
    *) return 95;;
  esac
}
shasum() { printf '%064d  %s\n' 0 "$3"; }
source "$STUB_SCRIPT"
'''
    env = dict(os.environ, PATH=os.pathsep.join([str(tmp_path), str(Path(bash).parent), os.environ.get("PATH", "")]),
               TMPDIR=str(tmp_path),
               STUB_LOG=str(log), STUB_PREVIOUS=previous, STUB_BASE_ENGINES=base_engines,
               STUB_SCRIPT=str(AGENT / "executor/deploy.sh"), BUILD_PYTHON=str(build),
               AWS_PROFILE="offline", AWS_REGION="us-east-1", ENV_NAME=env_name,
               ACTIVITY_POLICY_FILE=str(policy_file) if policy else "", AI_DEPLOY_REQUEST_ID=request_id)
    result = _run_argv([str(bash), "-c", fake], capture_output=True, text=True, env=env)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_unbundled_deploy_keeps_original_code_key_and_parameters(tmp_path):
    result, calls = _deploy_shell(tmp_path)
    assert result.returncode == 0, result.stderr
    deployment = next(line for line in calls if line.startswith("cloudformation deploy "))
    assert "CodeKey=executor/code/dbops-executor-000000000000.zip" in deployment
    assert "ActivityPolicyBundled" not in deployment
    assert "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" not in deployment
    # 엔진 파라미터는 기반 스택을 따른다: 세 엔진을 켠 기반 스택에서는 둘 다 true 이고, 그 밖의 파라미터는 예전과 같다
    assert "--parameter-overrides EnvName=example-env InfraPrefix=integrated-db-monitoring " \
           "CodeKey=executor/code/dbops-executor-000000000000.zip EnablePostgreSQL=true EnableMySQL=true " \
           "--capabilities" in deployment
    assert any(line.startswith("s3 cp ") for line in calls)


@pytest.mark.parametrize("base, expected", [("Mysql", "EnablePostgreSQL=false EnableMySQL=true"),
                                            ("Pg SqlServer", "EnablePostgreSQL=true EnableMySQL=false"),
                                            ("SqlServer", "EnablePostgreSQL=false EnableMySQL=false")])
def test_deploy_reads_only_the_action_secrets_of_the_engines_the_base_stack_enabled(tmp_path, base, expected):
    """기반 스택이 켜지 않은 엔진의 조치 시크릿 Export 는 없다: 실행기 스택이 그것을 가져오지 않게 파라미터를 끈다."""
    result, calls = _deploy_shell(tmp_path, base_engines=base)
    assert result.returncode == 0, result.stderr
    deployment = next(line for line in calls if line.startswith("cloudformation deploy "))
    assert f"CodeKey=executor/code/dbops-executor-000000000000.zip {expected} --capabilities" in deployment


@pytest.mark.parametrize("targets, expected", [
    ("postgresql:aurora_cluster:shop-pg,mysql:aurora_cluster:shop-my", "ExtraAccountSecrets=false"),
    ("postgresql:aurora_cluster:shop-pg,mysql:aurora_cluster:shop-my,mysql:rds_instance:shop-my2", "ExtraAccountSecrets=true"),
    ("", "ExtraAccountSecrets=false")])
def test_deploy_for_monitored_targets_says_whether_extra_action_secrets_are_read(tmp_path, monkeypatch, targets, expected):
    """모니터링 대상 방식의 배포는 이 파라미터를 늘 넘긴다 (false 도): 넘기지 않으면 CloudFormation 이 스택의 이전 값을 써서,
    같은 엔진에 더 고른 DB 를 모두 뺀 배포가 그 DB 들의 조치 계정 시크릿을 읽는 권한을 그대로 둔다."""
    monkeypatch.setenv("TARGET_SOURCE", "monitoring")
    monkeypatch.setenv("ACTION_TARGETS", targets)
    result, calls = _deploy_shell(tmp_path)
    assert result.returncode == 0, result.stderr
    deployment = next(line for line in calls if line.startswith("cloudformation deploy "))
    assert f"EnablePostgreSQL=true EnableMySQL=true {expected} --capabilities" in deployment


@pytest.mark.parametrize("previous", ["yes", "error"])
def test_unbundled_deploy_rejects_unsafe_previous_stack_before_build_or_upload(tmp_path, previous):
    result, calls = _deploy_shell(tmp_path, previous=previous)
    assert result.returncode != 0
    assert not any(line == "build" or line.startswith(("s3 cp ", "cloudformation deploy ")) for line in calls)


def test_bundled_deploy_marks_stack_and_uses_request_specific_code_key(tmp_path):
    result, calls = _deploy_shell(tmp_path, previous="yes", policy=True)
    assert result.returncode == 0, result.stderr
    deployment = next(line for line in calls if line.startswith("cloudformation deploy "))
    assert "ActivityPolicyBundled=yes" in deployment
    assert "CodeKey=executor/code/dbops-executor-" + "a" * 32 + "-000000000000.zip" in deployment


@pytest.mark.parametrize("previous", ["absent", "absent_crlf", "absent_single_line", "absent_v2", "absent_v2_crlf", "missing_parameter", "None"])
def test_unbundled_deploy_allows_first_or_old_unbundled_stack(tmp_path, previous):
    result, calls = _deploy_shell(tmp_path, previous=previous)
    assert result.returncode == 0, result.stderr
    assert "ActivityPolicyBundled" not in next(line for line in calls if line.startswith("cloudformation deploy "))


@pytest.mark.parametrize("env_name", ["-bad", "bad_name", "bad space", "a" * 130])
def test_unbundled_deploy_rejects_invalid_stack_name_before_any_aws_or_build(tmp_path, env_name):
    result, calls = _deploy_shell(tmp_path, previous="absent_v2_crlf", env_name=env_name)
    assert result.returncode != 0
    assert not any(line == "build" or line.startswith(("sts ", "s3 ", "cloudformation ")) for line in calls)


def test_unbundled_deploy_rejects_cli_warning_with_previous_yes_before_build(tmp_path):
    result, calls = _deploy_shell(tmp_path, previous="noisy_yes")
    assert result.returncode != 0
    assert not any(line == "build" or line.startswith(("s3 cp ", "cloudformation deploy ")) for line in calls)


def test_bundled_deploy_rejects_invalid_request_id_before_upload(tmp_path):
    result, calls = _deploy_shell(tmp_path, previous="no", policy=True, request_id="not-a-request-id")
    assert result.returncode != 0
    assert not any(line.startswith(("s3 cp ", "cloudformation deploy ")) for line in calls)


def test_unbundled_deploy_ignores_cli_stderr_warning_if_stdout_is_no(tmp_path):
    result, calls = _deploy_shell(tmp_path, previous="noisy_no")
    assert result.returncode == 0, result.stderr
    assert "ActivityPolicyBundled" not in next(line for line in calls if line.startswith("cloudformation deploy "))


@pytest.mark.parametrize("previous", ["other_stack", "wrong_code", "throttled", "empty_error", "extra_detail", "absent_enhanced"])
def test_unbundled_deploy_rejects_unverifiable_stack_absence_before_build(tmp_path, previous):
    result, calls = _deploy_shell(tmp_path, previous=previous)
    assert result.returncode != 0
    assert not any(line == "build" or line.startswith(("s3 cp ", "cloudformation deploy ")) for line in calls)


def test_bundled_deploy_rejects_symlink_policy_before_build(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows symlink privilege unavailable; run this case on Linux")
    target = tmp_path / "real-policy.json"
    target.write_text('{"schema":"dbops.console.activity_policies/v1","items":[]}', encoding="utf-8")
    (tmp_path / "policy.json").symlink_to(target)
    result, calls = _deploy_shell(tmp_path, policy=True)
    assert result.returncode != 0
    assert not any(line.startswith(("s3 cp ", "cloudformation deploy ")) for line in calls)
