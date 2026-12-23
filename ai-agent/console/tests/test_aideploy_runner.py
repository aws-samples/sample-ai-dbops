"""
AI 스택 배포·제거 러너(aideploy/runner.py) 오프라인 시험.

AWS 는 가짜 객체(tests/fixtures_aideploy/runner_kit.py)이고, 스크립트 실행은 대부분 가짜 popen 이다.
실행 잠금·SIGKILL·SIGTERM·시간 초과는 진짜 프로세스(bash, sleep)로 본다: 그 시험들은 임시 디렉터리의 가짜 릴리스에
든 몇 줄짜리 스크립트를 돌리고, 끝날 때 남은 프로세스가 없는지 확인한다. 실제 aws CLI·venv·네트워크는 쓰지 않는다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_runner.py
"""

import copy
import fcntl
import functools
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import runner_kit as kit  # noqa: E402
from aideploy import contract, runner, workspace  # noqa: E402

# 운영자 셸에서 새어 들어오면 안 되는 값 (모두 가짜 자리표시자)
PLANTED_SK = "planted-secret"
PLANTED_ST = "planted-token"
PLANTED_MARK = "planted"
PLANTED = {"HARNESS_NAME": "planted-harness", "MODEL_ID": "planted-model", "AWS_SECRET_ACCESS_KEY": PLANTED_SK,
           "AWS_ACCESS_KEY_ID": "planted-key", "AWS_SESSION_TOKEN": PLANTED_ST, "WORKSHOP_GRADE": "planted",
           "APP_SIGNALS_ENVIRONMENT": "planted", "MASTER_PASSWORD_SECRET_NAME": PLANTED_MARK, "CONSOLE_TOKEN": PLANTED_MARK,
           "INFERENCE_PROFILE_MODEL_NAME": "planted", "AMP_WORKSPACE_ID": "ws-planted", "NOTIFY_EMAIL": "planted@example.com",
           "AWS_DEFAULT_PROFILE": "planted", "PYTHONPATH": "/planted"}


def _checked_argv(argv, kwargs):
    """list/tuple argv only (never a shell string), shell=True refused."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return list(argv)


def _run(argv, **kwargs):
    """Run a test-built command given as a list argv."""
    return functools.partial(subprocess.run, **kwargs)(_checked_argv(argv, kwargs))


def _popen(argv, **kwargs):
    """Start a test-built command given as a list argv."""
    return functools.partial(subprocess.Popen, **kwargs)(_checked_argv(argv, kwargs))


class Site:
    def __init__(self, tmp_path, monkeypatch, scripts=None):
        self.tmp = tmp_path
        self.release = kit.make_release(tmp_path / "release", scripts)
        self.state = kit.make_state(tmp_path / "state")
        self.bin = kit.fake_bin(tmp_path / "realbin")
        for name in (*workspace.PASS_ENV, *workspace.LOCAL_PASS_ENV, "AWS_PROFILE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("LANG", "C.UTF-8")
        self.snapshots = []
        original = runner.write_json_atomic

        def recording(path, obj):
            self.snapshots.append(copy.deepcopy(obj))
            original(path, obj)

        monkeypatch.setattr(runner, "write_json_atomic", recording)

    def deploy(self, cfn=None, mutate=None, optional=None, **overrides):
        request = kit.deploy_request(self.state, self.release, optional)
        if mutate:
            mutate(request)
        return self.run(request, cfn, **overrides)

    def remove(self, cfn, mutate=None, optional=False, **overrides):
        request = kit.remove_request(self.state, self.release, cfn, optional)
        if mutate:
            mutate(request)
        return self.run(request, cfn, **overrides)

    def run(self, request, cfn=None, **overrides):
        path = kit.write_request(self.state, request)
        out = io.StringIO()
        self.deps = kit.deps(cfn, out=out, **overrides)
        self.cfn, self.popen, self.clock = self.deps["cfn"], self.deps["popen"], self.deps["clock"]
        try:
            self.result = runner.run(request, path, **self.deps)
        finally:
            self.output = out.getvalue()
        return self.result

    def lock_is_free(self) -> bool:
        return lock_is_free(self.state / "run.lock")


def lock_is_free(path) -> bool:
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


@pytest.fixture
def site(tmp_path, monkeypatch):
    return Site(tmp_path, monkeypatch)


def statuses(result) -> dict:
    return {s["id"]: s["status"] for s in result["steps"]}


def owned_deployer(cfn, token=kit.OTHER_REQUEST_ID):
    """이전 작업이 만든 배포 스택이 이미 있는 상태와, 그에 맞는 요청 고치기 함수."""
    deployer = cfn.add("deployer", token=token)

    def mutate(request):
        request["expect"]["stack_ids"]["deployer"] = deployer["stack_id"]
        request["expect"]["started"] = ["deployer"]
        request["expect"]["tokens"] = [token, kit.REQUEST_ID]

    return deployer, mutate


# ───────────────────────────── 요청 검사 ─────────────────────────────

def test_runner__valid_deploy_and_remove_requests_pass(site):
    request = kit.deploy_request(site.state, site.release)
    runner.validate_request(request, kit.write_request(site.state, request))
    cfn = kit.FakeCfn()
    cfn.add_all()
    removal = kit.remove_request(site.state, site.release, cfn)
    runner.validate_request(removal, kit.write_request(site.state, removal))
    bare = kit.remove_request(site.state, site.release)                       # id 가 하나도 기록되지 않은 제거 요청
    runner.validate_request(bare, kit.write_request(site.state, bare))


def _set(path, value):
    def apply(request):
        target = request
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
    return apply


def _drop(path):
    def apply(request):
        target = request
        for part in path[:-1]:
            target = target[part]
        del target[path[-1]]
    return apply


DEPLOY_REJECTIONS = {
    "unknown top-level key": _set(["extra"], 1),
    "missing top-level key": _drop(["plan_digest"]),
    "removal key in a deploy request": _set(["stacks"], []),
    "schema": _set(["schema"], 2),
    "schema as bool": _set(["schema"], True),
    "action": _set(["action"], "cleanup"),
    "request id": _set(["request_id"], "0123456789ABCDEF0123456789abcdef"),
    "deployment id": _set(["deployment_id"], "../../etc"),
    "env name": _set(["env_name"], "Example_Env"),
    "region": _set(["region"], "ap-northeast-2;id"),
    "infra prefix": _set(["infra_prefix"], "example db"),
    "unknown step key": _set(["steps", 0, "argv"], ["rm", "-rf"]),
    "missing step key": _drop(["steps", 0, "timeout_s"]),
    "unknown step": _set(["steps", 0, "id"], "appsignals"),
    "steps out of order": lambda r: r["steps"].reverse(),
    "a step missing": lambda r: r["steps"].pop(),
    "an extra step": lambda r: r["steps"].append(copy.deepcopy(r["steps"][0])),
    "unknown variable": _set(["steps", 0, "env", "MASTER_PASSWORD_SECRET_NAME"], "x"),
    "variable of another step": _set(["steps", 0, "env", "HARNESS_NAME"], "x"),
    "MODEL_ID is never sent": _set(["steps", 2, "env", "MODEL_ID"], "x"),
    "WORKSHOP_GRADE is never sent": _set(["steps", 4, "env", "WORKSHOP_GRADE"], "x"),
    "PATH is not a step variable": _set(["steps", 1, "env", "PATH"], "/tmp"),
    "value with a space": _set(["steps", 0, "env", "READONLY_USERNAME"], "a b"),
    "value with $": _set(["steps", 0, "env", "READONLY_USERNAME"], "$(id)"),
    "value with a backtick": _set(["steps", 0, "env", "READONLY_USERNAME"], "`id`"),
    "value with ;": _set(["steps", 0, "env", "READONLY_USERNAME"], "a;b"),
    "value with a quote": _set(["steps", 0, "env", "READONLY_USERNAME"], "a'b"),
    "value with %": _set(["steps", 4, "env", "NOTIFY_EMAIL"], "a%b@example.com"),
    "value with a newline": _set(["steps", 0, "env", "READONLY_USERNAME"], "a\nb"),
    "value not ASCII": _set(["steps", 0, "env", "READONLY_USERNAME"], "사용자"),
    "value not a string": _set(["steps", 0, "env", "RUN_VERSION"], 1),
    "value too long": _set(["steps", 0, "env", "READONLY_USERNAME"], "a" * 1025),
    "another ENV_NAME in a step": _set(["steps", 0, "env", "ENV_NAME"], "other-env"),
    "another INFRA_PREFIX in a step": _set(["steps", 0, "env", "INFRA_PREFIX"], "other-db"),
    "script outside the five": _set(["steps", 0, "script"], "ai-agent/appsignals-mcp/deploy.sh"),
    "script with a path trick": _set(["steps", 0, "script"], "ai-agent/bootstrap/../../installer/deploy.sh"),
    "script of another step": _set(["steps", 0, "script"], contract.SCRIPTS["gateway"]),
    "absolute script": _set(["steps", 0, "script"], "/tmp/deploy.sh"),
    "stack of another environment": _set(["steps", 0, "stack"], "other-env-bootstrap"),
    "stack of another step": _set(["steps", 0, "stack"], kit.NAMES["gateway"]),
    "timeout too short": _set(["steps", 0, "timeout_s"], 59),
    "timeout too long": _set(["steps", 0, "timeout_s"], 3601),
    "timeout as bool": _set(["steps", 0, "timeout_s"], True),
    "timeout as text": _set(["steps", 0, "timeout_s"], "600"),
    "deployer stack name": _set(["deployer_stack", "name"], f"{kit.ENV}-console"),
    "deployer template elsewhere": _set(["deployer_stack", "template"], "ai-agent/gateway/template.yaml"),
    "deployer unknown key": _set(["deployer_stack", "capabilities"], ["CAPABILITY_NAMED_IAM"]),
    "deployer parameter value": _set(["deployer_stack", "parameters", "VpcId"], "vpc-1 vpc-2"),
    "deployer parameter name": _set(["deployer_stack", "parameters", "Bad Name"], "x"),
    "deployer token of another job": _set(["deployer_stack", "parameters", "JobToken"], kit.OTHER_REQUEST_ID),
    "deployer role scoped to another environment": _set(["deployer_stack", "parameters", "EnvName"], "other-env"),
    "deployer without EnvName": _drop(["deployer_stack", "parameters", "EnvName"]),
    "deployer exports under another prefix": _set(["deployer_stack", "parameters", "InfraPrefix"], "other-db"),
    "deployer of another deployment": _set(["deployer_stack", "parameters", "DeploymentId"], "20261118T031500Z-ffffff"),
    "deployer tag value": _set(["deployer_stack", "tags", "Project"], "a b"),
    "deployer tag for another console": _set(["deployer_stack", "tags", contract.TAG_CONSOLE_ENV], "other-env"),
    "deployer without the managed-by tag": _drop(["deployer_stack", "tags", contract.TAG_MANAGED_BY]),
    "verify exports of another environment": _set(["verify", "exports"], ["other-env-StateMachineArn"]),
    "verify unknown key": _set(["verify", "commands"], []),
    "account id": _set(["expect", "account_id"], "12345"),
    "role name with a slash": _set(["expect", "role_name"], "path/role"),
    "role name with a space": _set(["expect", "role_name"], "a b"),
    "infra mode": _set(["expect", "infra_mode"], "auto"),
    "base export value": _set(["expect", "base_exports", f"{kit.PREFIX}-VpcId"], "vpc 1"),
    "stack id of another stack": _set(["expect", "stack_ids", "gateway"], kit.stack_id(kit.NAMES["bootstrap"])),
    "stack id for an unknown key": _set(["expect", "stack_ids", "appsignals"], None),
    "started with an unknown key": _set(["expect", "started"], ["appsignals"]),
    "tool stack id of another stack": _set(["expect", "stack_ids", kit.TOOL], kit.stack_id(kit.NAMES["gateway"])),
    "tool script in a stack step": _set(["steps", 0, "script"], contract.SCRIPTS[kit.TOOL]),
    "mode on a stack step": _set(["steps", 4, "mode"], "deploy"),
    "tool step in place of a stack step": lambda r: r["steps"].__setitem__(
        4, kit.step(kit.deploy_request(Path(r["paths"]["lock"]).parent, r["paths"]["release_root"], "deploy"), kit.TOOL)),
    "tokens without this request": _set(["expect", "tokens"], [kit.OTHER_REQUEST_ID]),
    "token shape": _set(["expect", "tokens"], [kit.REQUEST_ID, "not-a-token"]),
    "missing expect key": _drop(["expect", "tokens"]),
    "aws mode": _set(["aws", "mode"], "admin"),
    "web mode with another profile": _set(["aws", "profile"], "default"),
    "aws unknown key": _set(["aws", "role_arn"], "x"),
    "local profile with a space": lambda r: r["aws"].update(mode="local", profile="my profile"),
    "paths unknown key": _set(["paths", "extra_dir"], "/tmp"),
    "paths missing key": _drop(["paths", "lock"]),
}


@pytest.mark.parametrize("case", sorted(DEPLOY_REJECTIONS))
def test_runner__schema_rejection(site, case):
    request = kit.deploy_request(site.state, site.release)
    DEPLOY_REJECTIONS[case](request)
    path = kit.write_request(site.state, kit.deploy_request(site.state, site.release))
    with pytest.raises(ValueError) as caught:
        runner.validate_request(request, path)
    assert kit.ACCOUNT not in str(caught.value) and kit.SECRET_ARN not in str(caught.value)      # 값은 담지 않는다
    with pytest.raises(ValueError):                                           # run() 도 시작하지 않는다
        runner.run(request, path, **kit.deps())
    assert not (site.state / "work").exists() and not (site.state / "run.lock").exists()


REMOVE_REJECTIONS = {
    "deploy key in a removal request": _set(["steps"], []),
    "stack entries out of order": lambda r: r["stacks"].reverse(),
    "a stack entry missing": lambda r: r["stacks"].pop(0),
    "deployer not last": lambda r: r["stacks"].insert(0, r["stacks"].pop()),
    "stack entry unknown key": _set(["stacks", 0, "force"], True),
    "stack entry name": _set(["stacks", 0, "name"], "other-env-workflow"),
    "stack entry id of another stack": _set(["stacks", 0, "stack_id"], kit.stack_id(kit.NAMES["gateway"], 7)),
    "stack entry id differs from the record": _set(["stacks", 0, "stack_id"], kit.stack_id(kit.NAMES["workflow"], 77)),
    "stack entry id is a name": _set(["stacks", 0, "stack_id"], kit.NAMES["workflow"]),
    "stack entry timeout": _set(["stacks", 0, "timeout_s"], 7200),
    "missing role_arn in expect": _drop(["expect", "role_arn"]),
    "alarm rule with a space": _set(["expect", "alarm_rule"], "a b"),
}


@pytest.mark.parametrize("case", sorted(REMOVE_REJECTIONS))
def test_runner__schema_rejection_of_a_removal_request(site, case):
    cfn = kit.FakeCfn()
    cfn.add_all()
    request = kit.remove_request(site.state, site.release, cfn)
    path = kit.write_request(site.state, request)
    REMOVE_REJECTIONS[case](request)
    with pytest.raises(ValueError):
        runner.validate_request(request, path)
    with pytest.raises(ValueError):
        runner.run(request, path, **kit.deps(cfn))
    assert cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []


def _places(obj, prefix=()):
    yield prefix
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from _places(value, prefix + (key,))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from _places(value, prefix + (index,))


def test_runner__schema_rejection_of_wrong_types_is_always_a_value_error(site):
    """요청의 어느 자리에 어떤 종류의 값이 와도 ValueError 로만 끝난다 (main 이 2 로 끝내는 유일한 길)."""
    cfn = kit.FakeCfn()
    cfn.add_all()
    bases = [kit.deploy_request(site.state, site.release), kit.remove_request(site.state, site.release, cfn)]
    path = kit.write_request(site.state, bases[0])
    junk = [None, 1, 1.5, True, [], {}, [[]], [{}], {"a": []}, "", "x", ["x"], {"x": {}}]
    accepted = 0
    for base in bases:
        runner.validate_request(copy.deepcopy(base), path)
        for where in _places(base):
            if not where:
                continue
            for value in junk:
                request = copy.deepcopy(base)
                _set(list(where), copy.deepcopy(value))(request)
                try:
                    runner.validate_request(request, path)
                    accepted += 1
                except ValueError:
                    pass                                                      # 그 밖의 예외는 시험 실패다
    for value in junk:
        with pytest.raises(ValueError):
            runner.validate_request(value, path)
    assert accepted < 400                                                     # 거의 다 거절된다 (받는 것: 빈 문자열이 되는 값 등)


def test_runner__main_rejects_an_unhashable_action_with_exit_2(site, capsys):
    request = kit.deploy_request(site.state, site.release)
    request["action"] = ["deploy"]
    code, box = main_with(site, request)
    assert code == 2 and "deps" not in box and "Traceback" not in capsys.readouterr().out
    assert kit.read_result(site.state)["status"] == "failed"


def _wrong_paths(site):
    state, release = site.state, site.release
    work = state / "work" / kit.DEPLOYMENT_ID
    other = site.tmp / "elsewhere"
    other.mkdir()
    return {
        "work_dir is the state directory": ("work_dir", state),
        "work_dir is work/ itself": ("work_dir", state / "work"),
        "work_dir of another deployment": ("work_dir", state / "work" / "20261118T031500Z-ffffff"),
        "work_dir below the allowed one": ("work_dir", work / "src"),
        "work_dir outside the state directory": ("work_dir", other),
        "work_dir is the release": ("work_dir", release),
        "work_dir with a way out": ("work_dir", state / "work" / kit.DEPLOYMENT_ID / ".." / ".." / "requests"),
        "work_dir relative": ("work_dir", f"work/{kit.DEPLOYMENT_ID}"),
        "work_dir empty": ("work_dir", ""),
        "work_dir not a string": ("work_dir", None),
        "venv_root is the state directory": ("venv_root", state),
        "venv_root below venv": ("venv_root", state / "venv" / "x"),
        "venv_root outside": ("venv_root", other),
        "pip_cache is the state directory": ("pip_cache", state),
        "pip_cache is the venv": ("pip_cache", state / "venv"),
        "pip_cache outside": ("pip_cache", other / "pip-cache"),
        "result of another request": ("result", state / "results" / f"{kit.OTHER_REQUEST_ID}.json"),
        "result is the deployment record": ("result", state / "deployment.json"),
        "result outside": ("result", other / f"{kit.REQUEST_ID}.json"),
        "lock is another file": ("lock", state / "deployment.json"),
        "lock outside": ("lock", other / "run.lock"),
        "lock relative": ("lock", "run.lock"),
        "release_root missing": ("release_root", site.tmp / "no-such-release"),
        "release_root without the scripts": ("release_root", other),
        "release_root relative": ("release_root", "release"),
        "release_root is a file": ("release_root", release / "ai-agent" / "deploy-common.sh"),
    }


def test_runner__each_path_not_equal_to_its_allowed_location_is_rejected(site):
    path = kit.write_request(site.state, kit.deploy_request(site.state, site.release))
    cases = _wrong_paths(site)
    assert {name for name, _ in cases.values()} == set(runner.PATH_KEYS)      # 여섯 경로 모두 본다
    for label, (name, value) in cases.items():
        request = kit.deploy_request(site.state, site.release)
        request["paths"][name] = value if not isinstance(value, Path) else str(value)
        with pytest.raises(ValueError) as caught:
            runner.validate_request(request, path)
        assert f"paths.{name}" in str(caught.value), label
    # 같은 자리를 다르게 적은 것은 받는다 (resolve 한 뒤에 비교한다)
    request = kit.deploy_request(site.state, site.release)
    request["paths"]["work_dir"] = str(site.state / "requests" / ".." / "work" / kit.DEPLOYMENT_ID)
    runner.validate_request(request, path)
    assert runner.allowed_paths(request, path)["work_dir"] == site.state.resolve() / "work" / kit.DEPLOYMENT_ID


def test_runner__request_file_must_sit_in_requests_under_its_own_id(site):
    request = kit.deploy_request(site.state, site.release)
    good = kit.write_request(site.state, request)
    renamed = site.state / "requests" / f"{kit.OTHER_REQUEST_ID}.json"
    renamed.write_text(Path(good).read_text(encoding="utf-8"), encoding="utf-8")
    elsewhere = site.state / "inbox" / f"{kit.REQUEST_ID}.json"
    elsewhere.parent.mkdir()
    elsewhere.write_text(Path(good).read_text(encoding="utf-8"), encoding="utf-8")
    for path in (renamed, elsewhere):
        with pytest.raises(ValueError):
            runner.validate_request(request, str(path))
    # 다른 상태 디렉터리에 놓인 같은 요청: 경로들이 그 디렉터리의 자리와 다르므로 거절된다
    other_state = kit.make_state(site.tmp / "other-state")
    with pytest.raises(ValueError):
        runner.validate_request(request, kit.write_request(other_state, request))


def test_runner__symlinked_work_directory_is_rejected(site):
    victim = site.tmp / "victim"
    victim.mkdir()
    (victim / "precious.txt").write_text("keep me", encoding="utf-8")
    os.symlink(victim, site.state / "work")
    request = kit.deploy_request(site.state, site.release)
    path = kit.write_request(site.state, request)
    with pytest.raises(ValueError):
        runner.validate_request(request, path)
    with pytest.raises(ValueError):
        runner.run(request, path, **kit.deps())
    (site.state / "work").unlink()
    (site.state / "work").mkdir()
    os.symlink(victim, site.state / "work" / kit.DEPLOYMENT_ID)               # work/<id> 가 링크여도 마찬가지
    with pytest.raises(ValueError):
        runner.validate_request(request, path)
    assert list(victim.iterdir()) == [victim / "precious.txt"]


def test_runner__rds_managed_secret_arn_is_accepted_and_reaches_the_script(site):
    assert "!" in kit.SECRET_ARN and "rds!cluster-" in kit.SECRET_ARN
    result = site.deploy()
    assert result["status"] == "succeeded"
    env = site.popen.call_of("bootstrap")["env"]
    assert env["POSTGRESQL_MASTER_SECRET_ARN"] == kit.SECRET_ARN


# ───────────────────────────── 배포: 순서, 환경, 결과 파일 ─────────────────────────────

def test_runner__deploy_step_order_is_guard_deployer_workspace_scripts_verify(site):
    result = site.deploy()
    assert [s["id"] for s in result["steps"]] == list(contract.DEPLOY_STEPS) == [
        "guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor", "workflow", "verify"]
    assert result["status"] == "succeeded" and result["failed_step"] is None
    assert set(statuses(result).values()) == {"succeeded"}
    assert site.popen.scripts() == list(contract.STACK_KEYS)
    work = site.state.resolve() / "work" / kit.DEPLOYMENT_ID
    for key in contract.STACK_KEYS:
        call = site.popen.call_of(key)
        script = work / "src" / contract.SCRIPTS[key]
        assert call["argv"] == ["bash", str(script)] and script.is_file()      # 인자 없음 = 배포 모드, 사본의 스크립트
        assert call["cwd"] == str(script.parent)
        assert call["kwargs"]["start_new_session"] is True                    # 스크립트마다 자기 세션
        assert call["kwargs"]["stdin"] == subprocess.DEVNULL
    # 진행 표시: 설치 콘솔의 Jobs 가 단계로 읽는 모양
    titles = [line for line in site.output.splitlines() if line.startswith("[")]
    assert titles == [f"[{i + 1}/9] {contract.STEP_TITLES[s]}" for i, s in enumerate(contract.DEPLOY_STEPS)]
    # 배포 스택은 스크립트보다 먼저, 작업 공간은 그 사이
    order = [c[0] for c in site.cfn.calls if c[0] == "create_or_update"] + ["venv"]
    venv_at = next(i for i, c in enumerate(site.popen.calls) if c["argv"][1:3] == ["-m", "venv"])
    assert order == ["create_or_update", "venv"] and venv_at < site.popen.calls.index(site.popen.call_of("bootstrap"))
    assert site.lock_is_free()


def test_runner__result_file_follows_the_contract(site):
    result = site.deploy()
    on_disk = kit.read_result(site.state)
    assert on_disk == result
    assert set(result) == {"schema", "request_id", "action", "status", "summary", "failed_step", "source_digest",
                           "started", "ended", "steps", "role_arn", "retained_buckets", "retained"}
    assert result["schema"] == 1 and result["request_id"] == kit.REQUEST_ID and result["action"] == "deploy"
    assert result["role_arn"] == kit.SERVICE_ROLE and result["retained_buckets"] == [] and result["retained"] is None
    assert len(result["source_digest"]) == 64 and result["summary"] == "AI 스택 배포를 마쳤습니다."
    for item in result["steps"]:
        assert set(item) == {"id", "title", "status", "started", "ended", "detail", "stack", "events"}
        assert item["title"] == contract.STEP_TITLES[item["id"]] and item["events"] == []
    ids = site.cfn.ids()
    for key in contract.MANAGED_KEYS:                                         # 서버가 stack_ids 로 읽는 자리
        stack = kit.step(result, key)["stack"]
        assert stack == {"name": kit.NAMES[key], "stack_id": ids[key], "status": stack["status"]} and ids[key]
        assert contract.status_group(stack["status"]) == "complete"
    for step_id in ("guard", "workspace", "verify"):
        assert kit.step(result, step_id)["stack"] is None
    assert oct((site.state / "results" / f"{kit.REQUEST_ID}.json").stat().st_mode & 0o777) == oct(0o600)
    assert not list((site.state / "results").glob(".*"))                      # 임시 파일이 남지 않는다


def test_runner__result_is_written_before_the_first_step_and_running_before_each_step(site):
    seen = {}

    def during(key):
        def hook(env):
            seen[key] = kit.read_result(site.state)
        return hook

    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    for key in contract.STACK_KEYS:
        popen.hooks[key] = during(key)
    site.deploy(cfn, popen=popen)
    first = site.snapshots[0]
    assert first["status"] == "running" and set(statuses(first).values()) == {"pending"}      # 첫 단계 전에
    for key in contract.STACK_KEYS:                                           # 스크립트가 도는 동안 디스크에 있는 것
        on_disk = seen[key]
        mine = kit.step(on_disk, key)
        assert on_disk["status"] == "running" and mine["status"] == "running" and mine["started"]
        index = contract.DEPLOY_STEPS.index(key)
        assert [s["status"] for s in on_disk["steps"][:index]] == ["succeeded"] * index
        assert {s["status"] for s in on_disk["steps"][index + 1:]} == {"pending"}
    # 모든 단계: "running" 으로 쓴 것이 그 단계의 끝 상태를 쓴 것보다 먼저다
    for step_id in contract.DEPLOY_STEPS:
        states = [kit.step(snapshot, step_id)["status"] for snapshot in site.snapshots]
        assert states.index("running") < states.index("succeeded")
        assert "running" not in states[states.index("succeeded"):]


def expected_env_names(key, mode="web"):
    names = {"PATH", "HOME", "LANG", "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PAGER", "ENV_NAME",
             "INFRA_PREFIX", "EXPECTED_AWS_ACCOUNT", "EXPECTED_AWS_ROLE", "BUILD_PYTHON", "PIP_CACHE_DIR",
             "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_NO_INPUT", "PYTHONDONTWRITEBYTECODE", "NO_COLOR", "AI_DEPLOY_PYTHON",
             "AI_DEPLOY_LIBEXEC", "AI_DEPLOY_REAL_AWS", "AI_DEPLOY_CFN_ROLE_ARN", "AI_DEPLOY_STACKS"}
    if mode == "web":
        names |= {"AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"}
    names |= {name for name, value in kit.STEP_ENV[key].items() if value}
    if key == "gateway":
        names.add("AI_DEPLOY_AMP_NONE")
    return names


def test_runner__script_environment_is_the_allow_list(site, monkeypatch):
    for name, value in PLANTED.items():                                       # 서버(부모) 환경에 심은 값
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.internal:3128")
    result = site.deploy()
    assert result["status"] == "succeeded"
    work = site.state.resolve() / "work" / kit.DEPLOYMENT_ID
    venv = site.state.resolve() / "venv" / workspace.venv_key(sys.executable)
    for key in contract.STACK_KEYS:
        env = site.popen.call_of(key)["env"]
        assert set(env) == expected_env_names(key) | {"HTTPS_PROXY"}, key
        for name, value in PLANTED.items():                                   # 심은 값은 어느 것도 가지 않는다
            assert env.get(name) != value, (key, name)
        assert not {"AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "AWS_SESSION_TOKEN", "MODEL_ID", "WORKSHOP_GRADE",
                    "MASTER_PASSWORD_SECRET_NAME", "INFERENCE_PROFILE_MODEL_NAME", "CONSOLE_TOKEN", "PYTHONPATH"} & set(env)
        assert env["PATH"].split(os.pathsep) == [str(work / "bin"), str(venv / "bin"), str(site.bin), "/usr/bin", "/bin"]
        assert env["AWS_PROFILE"] == contract.WEB_PROFILE and env["AWS_REGION"] == env["AWS_DEFAULT_REGION"] == kit.REGION
        assert env["AWS_CONFIG_FILE"] == str(work / "aws-config")
        assert env["AWS_SHARED_CREDENTIALS_FILE"] == str(work / "aws-credentials")
        assert env["AWS_PAGER"] == "" and env["NO_COLOR"] == "1" and env["PIP_NO_INPUT"] == "1"
        assert env["ENV_NAME"] == kit.ENV and env["INFRA_PREFIX"] == kit.PREFIX
        assert env["EXPECTED_AWS_ACCOUNT"] == kit.ACCOUNT and env["EXPECTED_AWS_ROLE"] == kit.ROLE_NAME
        assert env["BUILD_PYTHON"] == str(venv / "bin" / "python") and env["PIP_CACHE_DIR"] == str(site.state.resolve() / "pip-cache")
        assert env["AI_DEPLOY_PYTHON"] == sys.executable and env["AI_DEPLOY_LIBEXEC"] == str(work / "libexec")
        assert env["AI_DEPLOY_REAL_AWS"] == str(site.bin / "aws")
        assert env["AI_DEPLOY_CFN_ROLE_ARN"] == kit.SERVICE_ROLE
        assert env["AI_DEPLOY_STACKS"] == ",".join(kit.STACK_NAMES)
        for name, value in kit.STEP_ENV[key].items():
            assert (env[name] == value) if value else (name not in env)       # 빈 값은 보내지 않는다
    assert site.popen.call_of("harness")["env"]["HARNESS_NAME"] == "example_env_harness"       # 요청의 값이지 심은 값이 아니다
    assert "HARNESS_NAME" not in site.popen.call_of("gateway")["env"]
    assert site.popen.call_of("workflow")["env"]["ALARM_TRIGGER_STATE"] == "DISABLED"
    assert "MASTER_USERNAME" not in site.popen.call_of("bootstrap")["env"]
    assert "NOTIFY_EMAIL" not in site.popen.call_of("workflow")["env"]
    for call in site.popen.calls:                                             # venv·pip 도 마찬가지
        assert not set(PLANTED) & set(call["env"]) - {"HARNESS_NAME"} or call.get("key") == "harness"


def test_runner__amp_none_flag_only_for_the_gateway_step_without_a_workspace(site):
    site.deploy()
    flagged = [key for key in contract.STACK_KEYS if "AI_DEPLOY_AMP_NONE" in site.popen.call_of(key)["env"]]
    assert flagged == ["gateway"] and site.popen.call_of("gateway")["env"]["AI_DEPLOY_AMP_NONE"] == "1"


def test_runner__amp_none_flag_is_absent_when_a_workspace_is_attached(tmp_path, monkeypatch):
    site = Site(tmp_path, monkeypatch)
    site.deploy(mutate=_set(["steps", 1, "env", "AMP_WORKSPACE_ID"], "ws-0a1b2c3d-example"))
    env = site.popen.call_of("gateway")["env"]
    assert env["AMP_WORKSPACE_ID"] == "ws-0a1b2c3d-example" and "AI_DEPLOY_AMP_NONE" not in env


def test_runner__local_mode_passes_the_operators_profile_through(site, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "operator-profile")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/home/operator/.aws/config")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "planted-secret")

    def local(request):
        request["aws"] = {"mode": "local", "profile": "operator-profile"}
        request["expect"]["role_name"] = None

    result = site.deploy(mutate=local, sts=kit.FakeSts(caller=kit.arn("iam", "user/operator", region="")))
    assert result["status"] == "succeeded"
    env = site.popen.call_of("workflow")["env"]
    assert set(env) == (expected_env_names("workflow", "local") | {"AWS_CONFIG_FILE"}) - {"EXPECTED_AWS_ROLE"}
    assert env["AWS_PROFILE"] == "operator-profile" and env["AWS_CONFIG_FILE"] == "/home/operator/.aws/config"
    assert "AWS_SECRET_ACCESS_KEY" not in env
    work = site.state / "work" / kit.DEPLOYMENT_ID
    assert not (work / "aws-config").exists() and not (work / "aws-credentials").exists()


def test_runner__never_prints_the_request_or_an_environment(site, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "planted-secret")
    site.deploy()
    for secret in (kit.SECRET_ARN, "example_env_ro", "planted-secret", kit.REQUEST_ID, "operator@example.com",
                   "exampleclientid", kit.ACCOUNT, "AWS_PROFILE", "EXPECTED_AWS_ACCOUNT"):
        assert secret not in site.output, secret


# ───────────────────────────── 배포: 실패와 중단 ─────────────────────────────

def test_runner__stops_at_the_first_failure(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.codes["gateway"] = 255
    popen.script_status["gateway"] = "ROLLBACK_COMPLETE"
    arn_text = kit.arn("lambda", f"function:{kit.ENV}-diag")
    popen.hooks["gateway"] = lambda env: None
    result_holder = {}

    def events_for(stack_id_, *, since=None, limit=10):
        result_holder["since"] = since
        return [{"logical_id": "DiagFunction", "type": "AWS::Lambda::Function", "status": "CREATE_FAILED",
                 "reason": f"User in account {kit.ACCOUNT} is not authorized: AccessDenied on {arn_text}"}
                for _ in range(14)][:limit]

    cfn.failed_events = events_for
    result = site.deploy(cfn, popen=popen)
    assert result["status"] == "failed" and result["failed_step"] == "gateway"
    assert result["summary"] == f"{contract.STEP_TITLES['gateway']} 단계에서 실패했습니다."
    assert statuses(result) == {"guard": "succeeded", "deployer": "succeeded", "workspace": "succeeded",
                                "bootstrap": "succeeded", "gateway": "failed", "harness": "skipped",
                                "executor": "skipped", "workflow": "skipped", "verify": "skipped"}
    assert popen.scripts() == ["bootstrap", "gateway"]                        # 뒤 단계는 실행하지 않는다
    failed = kit.step(result, "gateway")
    assert failed["detail"] == "exit 255"
    assert failed["stack"]["status"] == "ROLLBACK_COMPLETE" and failed["stack"]["stack_id"] == cfn.ids()["gateway"]
    assert len(failed["events"]) == 10                                        # 최대 열 개
    assert failed["events"][0]["logical_id"] == "DiagFunction"
    assert kit.ACCOUNT not in json.dumps(failed["events"]) and "***" in failed["events"][0]["reason"]
    assert result_holder["since"] is not None                                 # 단계 시작 뒤의 이벤트만
    assert site.output.count("실패 이벤트: DiagFunction (AWS::Lambda::Function) CREATE_FAILED") == 10
    assert "StackOperationRole" in site.output and kit.ACCOUNT not in site.output      # AccessDenied 힌트, 계정 ID 없음
    assert kit.read_result(site.state) == result and site.lock_is_free()


def test_runner__known_failure_reasons_get_a_hint(site):
    for reason, needle in (("role x belongs to another installation", "새 DB 사용자 이름"),
                           ("Role is invalid or cannot be assumed", "다시 실행")):
        cfn = kit.FakeCfn()
        popen = kit.FakePopen(cfn)
        popen.codes["bootstrap"] = 1
        popen.script_status["bootstrap"] = "ROLLBACK_COMPLETE"
        cfn.failed_events = lambda stack_id_, *, since=None, limit=10, reason=reason: [
            {"logical_id": "DbAgentAccounts", "type": "Custom::DbAgentAccounts", "status": "CREATE_FAILED", "reason": reason}]
        site.deploy(cfn, popen=popen)
        assert needle in site.output and "힌트" in site.output
        for leftover in (site.state / "results").iterdir():
            leftover.unlink()


def test_runner__aws_errors_are_reported_as_operation_and_code_only(site):
    cfn = kit.FakeCfn()

    def boom():
        raise kit.FakeError("ListExports", "AccessDenied")

    cfn.exports = boom
    result = site.deploy(cfn)
    assert result["status"] == "failed" and result["failed_step"] == "guard"
    assert kit.step(result, "guard")["detail"] == "ListExports: AccessDenied"
    assert "ListExports: AccessDenied" in site.output
    for leak in (kit.ACCOUNT, "arn:", "assumed-role", "An error occurred"):
        assert leak not in site.output and leak not in json.dumps(result), leak
    assert site.popen.calls == [] and cfn.names_called("create_or_update") == []      # 아무것도 바꾸지 않았다


def test_runner__unexpected_errors_are_reported_by_type_only(site):
    cfn = kit.FakeCfn()

    def boom(*args, **kwargs):
        raise RuntimeError(f"secret detail {kit.ACCOUNT}")

    cfn.create_or_update = boom
    result = site.deploy(cfn)
    assert kit.step(result, "deployer")["detail"] == "RuntimeError" and "secret detail" not in site.output


def test_runner__token_changed_between_steps_stops_the_job(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)

    def another_console_starts(env):                                          # gateway 스크립트가 도는 동안
        cfn.stacks[kit.NAMES["deployer"]]["parameters"][contract.PARAM_JOB_TOKEN] = kit.OTHER_REQUEST_ID

    popen.hooks["gateway"] = another_console_starts
    result = site.deploy(cfn, popen=popen)
    assert result["status"] == "failed" and result["failed_step"] == "harness"
    assert "다른 콘솔이 작업을 시작했습니다" in kit.step(result, "harness")["detail"]
    assert popen.scripts() == ["bootstrap", "gateway"]                        # harness 부터는 실행하지 않는다
    assert statuses(result)["gateway"] == "succeeded" and statuses(result)["verify"] == "skipped"


def test_runner__token_is_checked_before_workspace_and_before_every_script(site):
    for step_id in ("workspace", "bootstrap", "executor", "verify"):
        cfn = kit.FakeCfn()
        popen = kit.FakePopen(cfn)
        box = {"armed": False}

        def flip(ref, cfn=cfn, step_id=step_id, box=box):
            running = [s["id"] for s in kit.read_result(site.state)["steps"] if s["status"] == "running"]
            deployer = cfn.stacks.get(kit.NAMES["deployer"])
            if running == [step_id] and deployer and not box["armed"]:
                box["armed"] = True
                deployer["parameters"][contract.PARAM_JOB_TOKEN] = kit.OTHER_REQUEST_ID

        cfn.on_describe = flip
        result = site.deploy(cfn, popen=popen)
        assert result["failed_step"] == step_id, step_id
        assert step_id not in popen.scripts()
        if step_id == "workspace":
            assert popen.calls == [] and not (site.state / "work").exists()   # 작업 공간도 만들지 않는다
        for leftover in (site.state / "results").iterdir():
            leftover.unlink()


def test_runner__deployer_stack_deleted_by_someone_else_stops_the_job(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["bootstrap"] = lambda env: cfn.delete(cfn.ids()["deployer"])
    result = site.deploy(cfn, popen=popen)
    assert result["failed_step"] == "gateway" and popen.scripts() == ["bootstrap"]


def test_runner__not_owned_stack_means_no_script_is_run(site):
    # (1) 워크스테이션에서 배포한 스택 (서비스 역할 없음): guard 에서 멈추고 아무것도 바꾸지 않는다
    cfn = kit.FakeCfn()
    cfn.add("gateway", role=None)
    result = site.deploy(cfn)
    assert result["failed_step"] == "guard" and "external" in kit.step(result, "guard")["detail"]
    assert site.popen.calls == [] and cfn.names_called("create_or_update") == [] and cfn.names_called("delete") == []
    assert kit.step(result, "gateway")["stack"]["stack_id"] is None           # 남의 스택 id 를 기록하지 않는다

    # (2) 역할은 같지만 이 콘솔의 기록에 없는 스택 (다른 콘솔이 배포): unclaimed → 역시 멈춘다
    cfn = kit.FakeCfn()
    _, mutate = owned_deployer(cfn)
    cfn.add("harness")
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "guard" and "unclaimed" in kit.step(result, "guard")["detail"]
    assert site.popen.calls == [] and cfn.names_called("create_or_update") == []

    # (3) guard 뒤에 나타난 남의 스택: 그 단계에서 스크립트를 실행하지 않고 멈춘다
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["bootstrap"] = lambda env: cfn.add("gateway", role=None)
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    result = site.deploy(cfn, popen=popen)
    assert result["failed_step"] == "gateway" and popen.scripts() == ["bootstrap"]
    assert "실행하지 않습니다" in kit.step(result, "gateway")["detail"]
    assert cfn.names_called("delete") == []
    # 작업은 이 단계에서 실패했지만 단계는 "skipped" 다: 서버가 "여기서 만들기 시작했다" 로 세지 않는다
    assert result["status"] == "failed" and statuses(result)["gateway"] == "skipped"
    assert kit.step(result, "gateway")["stack"]["stack_id"] is None and "실패: " in site.output


def started_as_the_server_reads_it(result) -> list:
    """SPEC 13.6: pending · skipped 가 아닌 스택 단계 = 이 콘솔이 만들기 시작한 스택."""
    return [s["id"] for s in result["steps"] if s["id"] in contract.MANAGED_KEYS and s["status"] not in ("pending", "skipped")]


@pytest.mark.parametrize("foreign_status", ["REVIEW_IN_PROGRESS", "CREATE_COMPLETE", "ROLLBACK_COMPLETE"])
def test_runner__foreign_stack_that_appeared_mid_job_is_not_adopted_by_the_next_run(site, foreign_status):
    """guard 뒤에 나타난 남의 스택 앞에서 멈춘 작업의 결과로 다음 작업의 기록을 만들어도, 그 스택은 지워지지 않는다.

    변경 세트만 있는 스택(REVIEW_IN_PROGRESS)은 역할이 보이지 않아서 "여기서 시작했다" 는 기록만으로 소유가 된다.
    """
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    foreign = {}
    popen.hooks["bootstrap"] = lambda env: foreign.update(cfn.add("gateway", foreign_status, role=None))
    first = site.deploy(cfn, popen=popen)
    assert first["failed_step"] == "gateway" and popen.scripts() == ["bootstrap"]
    started = started_as_the_server_reads_it(first)
    assert started == ["deployer", "bootstrap"]                               # gateway 는 시작한 적이 없다
    ids = {key: (kit.step(first, key)["stack"]["stack_id"] if key in started else None) for key in contract.MANAGED_KEYS}

    def next_request(request):                                                # 서버가 결과를 합쳐 만든 다음 요청
        request["request_id"] = kit.OTHER_REQUEST_ID
        request["deployer_stack"]["parameters"]["JobToken"] = kit.OTHER_REQUEST_ID
        request["paths"]["result"] = str(site.state / "results" / f"{kit.OTHER_REQUEST_ID}.json")
        request["expect"].update(stack_ids=ids, started=started, tokens=[kit.REQUEST_ID, kit.OTHER_REQUEST_ID])

    second = site.deploy(cfn, mutate=next_request)
    assert second["status"] == "failed" and second["failed_step"] == "guard" and "external" in kit.step(second, "guard")["detail"]
    assert cfn.names_called("delete") == [] and site.popen.calls == []
    assert cfn.stacks[kit.NAMES["gateway"]]["stack_id"] == foreign["stack_id"]      # 남의 스택은 그대로 있다


def test_runner__foreign_deployer_stack_is_never_updated(site):
    cfn = kit.FakeCfn()
    cfn.add("deployer", tags={"Project": "someone-else"})
    result = site.deploy(cfn)
    assert result["failed_step"] == "guard"
    assert cfn.names_called("create_or_update") == [] and cfn.names_called("delete") == []


def test_runner__recreate_group_owned_stack_bucket_recorded_deleted_then_run(site):
    cfn = kit.FakeCfn()
    _, mutate_deployer = owned_deployer(cfn)
    old = cfn.add("bootstrap", "ROLLBACK_COMPLETE")
    cfn.resources[old["stack_id"]] = {"ArtifactsBucket": f"{kit.ENV}-bootstrap-artifactsbucket-old"}
    popen = kit.FakePopen(cfn)
    at_script = {}
    popen.hooks["bootstrap"] = lambda env: at_script.update(
        calls=[c[0] for c in cfn.calls], on_disk=kit.read_result(site.state))

    def mutate(request):
        mutate_deployer(request)
        request["expect"]["stack_ids"]["bootstrap"] = old["stack_id"]
        request["expect"]["started"].append("bootstrap")

    result = site.deploy(cfn, mutate=mutate, popen=popen)
    assert result["status"] == "succeeded"
    assert result["retained_buckets"] == [f"{kit.ENV}-bootstrap-artifactsbucket-old"]
    calls = at_script["calls"]                                                # 스크립트가 시작될 때까지의 순서
    assert calls.index("resource_physical_id") < calls.index("delete")        # 버킷 이름을 먼저 적고 지운다
    assert ("delete", old["stack_id"]) in cfn.calls and ("resource_physical_id", old["stack_id"], "ArtifactsBucket") in cfn.calls
    on_disk = at_script["on_disk"]                                            # 지운 뒤, 스크립트 전: id 가 비어 있다
    assert kit.step(on_disk, "bootstrap")["stack"]["stack_id"] is None
    assert on_disk["retained_buckets"] == [f"{kit.ENV}-bootstrap-artifactsbucket-old"]
    new_id = kit.step(result, "bootstrap")["stack"]["stack_id"]
    assert new_id and new_id != old["stack_id"] and new_id == cfn.ids()["bootstrap"]
    # 지운 것은 그 스택 하나뿐이고, id 로 지웠다
    assert cfn.names_called("delete") == [old["stack_id"]]


@pytest.mark.parametrize("status", sorted(contract.RECREATE - {"REVIEW_IN_PROGRESS"}))
def test_runner__recreate_group_of_another_stack_is_deleted_without_a_bucket_lookup(site, status):
    cfn = kit.FakeCfn()
    _, mutate_deployer = owned_deployer(cfn)
    old = cfn.add("executor", status)

    def mutate(request):
        mutate_deployer(request)
        request["expect"]["stack_ids"]["executor"] = old["stack_id"]

    result = site.deploy(cfn, mutate=mutate)
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [old["stack_id"]]
    assert cfn.names_called("resource_physical_id") == []


def test_runner__review_in_progress_stack_started_here_is_recreated(site):
    """killed `aws cloudformation deploy` 가 남긴 스택: 역할이 보이지 않아도 '여기서 시작했다'는 기록으로 소유다."""
    cfn = kit.FakeCfn()
    _, mutate_deployer = owned_deployer(cfn)
    old = cfn.add("gateway", "REVIEW_IN_PROGRESS", role=None)

    def mutate(request):
        mutate_deployer(request)
        request["expect"]["started"].append("gateway")                        # id 는 기록되지 못했다

    result = site.deploy(cfn, mutate=mutate)
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [old["stack_id"]]
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()                                                       # 기록이 없으면 건드리지 않는다
    _, mutate_deployer = owned_deployer(cfn)
    cfn.add("gateway", "REVIEW_IN_PROGRESS", role=None)
    result = site.deploy(cfn, mutate=mutate_deployer)
    assert result["failed_step"] == "guard" and cfn.names_called("delete") == []


def test_runner__failed_delete_of_a_recreate_stack_stops_before_the_script(site):
    cfn = kit.FakeCfn()
    _, mutate_deployer = owned_deployer(cfn)
    old = cfn.add("bootstrap", "ROLLBACK_COMPLETE")
    cfn.delete_fails.add(kit.NAMES["bootstrap"])

    def mutate(request):
        mutate_deployer(request)
        request["expect"]["stack_ids"]["bootstrap"] = old["stack_id"]

    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "bootstrap" and site.popen.scripts() == []
    assert "DELETE_FAILED" in kit.step(result, "bootstrap")["detail"]


def test_runner__manual_group_stack_is_left_alone(site):
    cfn = kit.FakeCfn()
    _, mutate_deployer = owned_deployer(cfn)
    broken = cfn.add("workflow", "UPDATE_ROLLBACK_FAILED")

    def mutate(request):
        mutate_deployer(request)
        request["expect"]["stack_ids"]["workflow"] = broken["stack_id"]

    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "guard" and "UPDATE_ROLLBACK_FAILED" in kit.step(result, "guard")["detail"]
    assert site.popen.calls == [] and cfn.names_called("delete") == [] and cfn.names_called("create_or_update") == []


def test_runner__service_role_missing_after_a_step_is_a_failure(site):
    for role in (None, kit.arn("iam", "role/another-role", region="")):
        cfn = kit.FakeCfn()
        popen = kit.FakePopen(cfn)
        popen.script_role["gateway"] = role
        result = site.deploy(cfn, popen=popen)
        assert result["failed_step"] == "gateway"
        assert kit.step(result, "gateway")["detail"] == "서비스 역할이 적용되지 않았습니다."
        assert popen.scripts() == ["bootstrap", "gateway"]
        (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()


def test_runner__script_that_exits_zero_without_a_complete_stack_is_a_failure(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.script_status["executor"] = None                                    # 스택을 만들지 않고 0 으로 끝났다
    result = site.deploy(cfn, popen=popen)
    assert result["failed_step"] == "executor" and popen.scripts() == ["bootstrap", "gateway", "harness", "executor"]


def test_runner__bootstrap_starts_no_earlier_than_30s_after_a_created_role(site):
    cfn = kit.FakeCfn()
    clock = kit.FakeClock()
    popen = kit.FakePopen(cfn, clock)
    times = {}
    popen.hooks["bootstrap"] = lambda env: times.update(bootstrap=clock.now)
    original = cfn.create_or_update

    def created(*args, **kwargs):
        done = original(*args, **kwargs)
        times["deployer_done"] = clock.now
        return done

    cfn.create_or_update = created
    result = site.deploy(cfn, clock=clock, popen=popen)
    assert result["status"] == "succeeded"
    assert times["bootstrap"] - times["deployer_done"] >= runner.ROLE_GAP_S == 30.0
    assert sum(clock.sleeps) == pytest.approx(30.0)                           # 주입한 sleep 으로 기다렸다
    assert "역할을 쓸 수 있을 때까지" in site.output


def test_runner__whole_job_cap_stops_before_the_next_step(site):
    cfn = kit.FakeCfn()
    clock = kit.FakeClock()
    popen = kit.FakePopen(cfn, clock)
    popen.hooks["bootstrap"] = lambda env: clock.sleep(runner.JOB_CAP_S)      # 첫 스크립트가 두 시간을 다 썼다
    result = site.deploy(cfn, clock=clock, popen=popen)
    assert result["failed_step"] == "gateway" and kit.step(result, "gateway")["detail"] == "timeout"
    assert popen.scripts() == ["bootstrap"] and runner.JOB_CAP_S == 7200


def test_runner__no_gap_when_the_role_already_existed(site):
    cfn = kit.FakeCfn()
    _, mutate = owned_deployer(cfn)
    clock = kit.FakeClock()
    result = site.deploy(cfn, mutate=mutate, clock=clock)
    assert result["status"] == "succeeded" and clock.sleeps == []
    assert cfn.stacks[kit.NAMES["deployer"]]["parameters"][contract.PARAM_JOB_TOKEN] == kit.REQUEST_ID      # 토큰만 바뀐 업데이트


# ───────────────────────────── 배포: guard, deployer, workspace, verify ─────────────────────────────

def test_runner__guard_refuses_another_account_or_role(site):
    for sts in (kit.FakeSts(account="000000000000"),
                kit.FakeSts(caller=kit.arn("sts", "assumed-role/another-role/session", region=""))):
        result = site.deploy(sts=sts)
        assert result["failed_step"] == "guard" and "요청과 다릅니다" in kit.step(result, "guard")["detail"]
        assert site.cfn.calls == [] and site.popen.calls == []
        (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()


def test_runner__guard_waits_for_a_stack_in_progress_to_settle(site):
    cfn = kit.FakeCfn()
    deployer, mutate = owned_deployer(cfn)
    deployer["status"] = "UPDATE_IN_PROGRESS"
    clock = kit.FakeClock()

    def settle(ref):
        if clock.now - 1_795_000_000.0 >= 30:
            cfn.stacks[kit.NAMES["deployer"]]["status"] = "UPDATE_COMPLETE"

    cfn.on_describe = settle
    result = site.deploy(cfn, mutate=mutate, clock=clock)
    assert result["status"] == "succeeded" and sum(clock.sleeps) >= 30
    assert "진행 중인 스택 작업이 끝나기를 기다립니다" in site.output


def test_runner__guard_gives_up_after_ten_minutes_of_progress(site):
    cfn = kit.FakeCfn()
    deployer, mutate = owned_deployer(cfn)
    deployer["status"] = "UPDATE_IN_PROGRESS"
    clock = kit.FakeClock()
    result = site.deploy(cfn, mutate=mutate, clock=clock)
    assert result["failed_step"] == "guard" and "진행 중" in kit.step(result, "guard")["detail"]
    assert 600 <= sum(clock.sleeps) <= 620 and cfn.names_called("create_or_update") == []


def test_runner__guard_checks_the_base_exports(site):
    def fresh():
        for leftover in (site.state / "results").glob("*.json"):
            leftover.unlink()
        return kit.FakeCfn()

    cfn = fresh()                                                             # 값이 미리보기와 다르다
    cfn.exports_map[f"{kit.PREFIX}-VpcId"]["value"] = "vpc-0ffffffffffffffff"
    result = site.deploy(cfn)
    assert result["failed_step"] == "guard" and f"{kit.PREFIX}-VpcId" in kit.step(result, "guard")["detail"]

    cfn = fresh()                                                             # 하나가 없어졌다
    del cfn.exports_map[f"{kit.PREFIX}-sqlserver-endpoint"]
    result = site.deploy(cfn)
    assert result["failed_step"] == "guard" and "sqlserver-endpoint" in kit.step(result, "guard")["detail"]

    published = _set(["expect", "infra_mode"], "published")
    cfn = fresh()                                                             # 게시 모드인데 남이 같은 이름을 쓰고 있다
    result = site.deploy(cfn, mutate=published)
    assert result["failed_step"] == "guard" and "이미 게시" in kit.step(result, "guard")["detail"]
    assert cfn.names_called("create_or_update") == []

    cfn = fresh()                                                             # 게시 모드, 아직 아무 Export 도 없다
    cfn.exports_map.clear()
    assert site.deploy(cfn, mutate=published)["status"] == "succeeded"

    cfn = fresh()                                                             # 게시 모드 재실행: 우리 배포 스택이 게시한 것
    deployer, mutate_deployer = owned_deployer(cfn)
    for export in cfn.exports_map.values():
        export["stack_id"] = deployer["stack_id"]

    def both(request):
        mutate_deployer(request)
        published(request)

    assert site.deploy(cfn, mutate=both)["status"] == "succeeded"


def test_runner__deployer_step_creates_the_stack_from_the_request(site):
    result = site.deploy()
    created = [c for c in site.cfn.calls if c[0] == "create_or_update"]
    request = kit.deploy_request(site.state, site.release)
    assert created == [("create_or_update", kit.NAMES["deployer"], "Resources: {}\n",
                        request["deployer_stack"]["parameters"], request["deployer_stack"]["tags"])]
    assert created[0][3][contract.PARAM_JOB_TOKEN] == kit.REQUEST_ID
    assert result["role_arn"] == kit.SERVICE_ROLE
    waits = [c for c in site.cfn.calls if c[0] == "wait"]
    assert waits[0][1] == site.cfn.ids()["deployer"] and 0 < waits[0][2] <= 600


def test_runner__deployer_update_that_did_not_apply_is_a_failure(site):
    cfn = kit.FakeCfn()
    deployer, mutate = owned_deployer(cfn)

    def rolled_back(name, body, parameters, tags):                            # 업데이트가 롤백됐다: 토큰이 그대로다
        cfn.stacks[name]["status"] = "UPDATE_ROLLBACK_COMPLETE"
        return {"operation": "update", "stack_id": deployer["stack_id"]}

    cfn.create_or_update = rolled_back
    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "deployer" and site.popen.calls == []


def test_runner__recreate_group_deployer_is_deleted_first_only_without_ai_stacks(site):
    cfn = kit.FakeCfn()
    old, mutate = owned_deployer(cfn)
    old["status"] = "ROLLBACK_COMPLETE"
    result = site.deploy(cfn, mutate=mutate)
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [old["stack_id"]]
    assert cfn.ids()["deployer"] != old["stack_id"]
    assert sum(site.clock.sleeps) == pytest.approx(30.0)                      # 새로 만든 역할이므로 간격을 둔다


def test_runner__cfn_timeout_is_reported_as_timeout(site):
    cfn = kit.FakeCfn()
    deployer, mutate = owned_deployer(cfn)
    cfn.wait_raises[deployer["stack_id"]] = kit.CfnTimeout("waited too long")
    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "deployer" and kit.step(result, "deployer")["detail"] == "timeout"


def test_runner__workspace_failure_stops_before_any_script(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.pip_code = 1
    result = site.deploy(cfn, popen=popen)
    assert result["failed_step"] == "workspace" and "pip install" in kit.step(result, "workspace")["detail"]
    assert popen.scripts() == [] and result["source_digest"] is None
    assert not list((site.state / "venv").glob("*/.complete"))


def test_runner__verify_requires_the_backend_exports_and_owned_complete_stacks(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["workflow"] = lambda env: cfn.exports_map.pop(f"{kit.ENV}-JournalTable")
    result = site.deploy(cfn, popen=popen)
    assert result["failed_step"] == "verify" and f"{kit.ENV}-JournalTable" in kit.step(result, "verify")["detail"]
    assert "BootstrapResult" not in site.output

    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    result = site.deploy()
    assert result["status"] == "succeeded" and "BootstrapResult: ok=3 warnings=0" in site.output


# ───────────────────────────── 제거 ─────────────────────────────

def previous_token(request):
    request["expect"]["tokens"] = [kit.OTHER_REQUEST_ID, kit.REQUEST_ID]


def deployed():
    cfn = kit.FakeCfn()
    cfn.add_all(token=kit.OTHER_REQUEST_ID)
    return cfn


def test_runner__removal_order_claim_and_result(site):
    cfn = deployed()
    ids = cfn.ids()
    result = site.remove(cfn, mutate=previous_token)
    assert [s["id"] for s in result["steps"]] == list(contract.REMOVE_STEPS) == [
        "guard", "claim", "workflow", "executor", "harness", "gateway", "bootstrap", "deployer", "finalize"]
    assert result["status"] == "succeeded" and set(statuses(result).values()) == {"succeeded"}
    # 역순으로, 스택 id 로 삭제한다. 배포 스택이 마지막이다
    assert cfn.names_called("delete") == [ids[k] for k in ("workflow", "executor", "harness", "gateway", "bootstrap", "deployer")]
    assert all(ref.startswith(kit.ARN) for ref in cfn.names_called("delete"))
    # claim: 첫 삭제보다 먼저 이 요청 id 를 JobToken 에 쓴다
    kinds = [c[0] for c in cfn.calls]
    assert ("set_parameter", ids["deployer"], contract.PARAM_JOB_TOKEN, kit.REQUEST_ID) in cfn.calls
    assert kinds.index("set_parameter") < kinds.index("delete") and kinds.count("set_parameter") == 1
    assert cfn.stacks == {} and site.popen.calls == []                        # 스크립트의 cleanup 모드는 쓰지 않는다
    for key in contract.MANAGED_KEYS:
        assert kit.step(result, key)["stack"] == {"name": kit.NAMES[key], "stack_id": ids[key], "status": "DELETE_COMPLETE"}
    assert result["retained"] == {
        "buckets": [f"{kit.ENV}-bootstrap-artifactsbucket-abc"],
        "db_users": [{"engine": engine, "endpoint": kit.BASE_EXPORTS[f"{kit.PREFIX}-{engine}{'-cluster' if engine != 'sqlserver' else ''}-endpoint"],
                      # SQL Server 에는 진단 계정만 만들어진다 (고정된 부트스트랩)
                      "users": ["example_env_ro", "example_env_act"] if engine != "sqlserver" else ["example_env_ro"]}
                     for engine in contract.ENGINES],
        "notes": list(runner.RETAINED_NOTES)}
    titles = [line for line in site.output.splitlines() if line.startswith("[")]
    assert titles[0] == "[1/9] 사전 확인" and titles[2] == f"[3/9] {contract.STEP_TITLES['workflow']} 삭제"
    assert f"남은 버킷: {kit.ENV}-bootstrap-artifactsbucket-abc" in site.output
    assert kit.read_result(site.state) == result and site.lock_is_free()


def test_runner__claim_is_skipped_when_the_deployer_stack_is_not_complete(site):
    cfn = kit.FakeCfn()
    cfn.add("deployer", "ROLLBACK_COMPLETE", token=kit.OTHER_REQUEST_ID)      # 역할을 만들지 못했다: AI 스택이 있을 수 없다
    old = cfn.ids()["deployer"]
    result = site.remove(cfn, mutate=previous_token)
    assert result["status"] == "succeeded"
    assert statuses(result) == {"guard": "succeeded", "claim": "skipped", "workflow": "skipped", "executor": "skipped",
                                "harness": "skipped", "gateway": "skipped", "bootstrap": "skipped",
                                "deployer": "succeeded", "finalize": "succeeded"}
    assert cfn.names_called("set_parameter") == [] and cfn.names_called("delete") == [old]


def test_runner__removal_of_nothing_succeeds_without_a_mutation(site):
    cfn = kit.FakeCfn()
    result = site.remove(cfn)
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []
    assert result["retained"]["buckets"] == [] and result["retained"]["db_users"] == []


def test_runner__r02_is_repeated_immediately_before_the_workflow_delete(site):
    cfn = deployed()
    sfn = kit.FakeSfn()
    at_call = []
    sfn.on_call = lambda n: at_call.append([c[0] for c in cfn.calls if c[0] in ("set_parameter", "delete")])
    result = site.remove(cfn, mutate=previous_token, sfn=sfn)
    assert result["status"] == "succeeded"
    assert at_call == [[], ["set_parameter"]]                                 # guard 에서 한 번, claim 뒤·첫 삭제 직전에 한 번
    assert sfn.calls == [{"stateMachineArn": kit.STATE_MACHINE, "statusFilter": "RUNNING", "maxResults": 1}] * 2
    last_describe = max(i for i, c in enumerate(cfn.calls) if c[0] == "describe" and i < [c[0] for c in cfn.calls].index("delete"))
    assert cfn.calls[last_describe][1] == cfn.gone[cfn.names_called("delete")[0]]["stack_id"]   # workflow 를 본 바로 뒤

    cfn = deployed()                                                          # 그 사이에 조사가 시작됐다
    sfn = kit.FakeSfn()
    sfn.on_call = lambda n: setattr(sfn, "running", 1 if n >= 2 else 0)
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    result = site.remove(cfn, mutate=previous_token, sfn=sfn)
    assert result["failed_step"] == "workflow" and "실행 중인 조사" in kit.step(result, "workflow")["detail"]
    assert cfn.names_called("delete") == [] and len(cfn.stacks) == 6          # 아무것도 지우지 않았다


def test_runner__removal_guard_repeats_r01_to_r06(site):
    def attempt(prepare=None, **overrides):
        for leftover in (site.state / "results").glob("*.json"):
            leftover.unlink()
        cfn = deployed()
        mutate = previous_token
        if prepare:
            mutate = prepare(cfn) or previous_token
        result = site.remove(cfn, mutate=mutate, **overrides)
        assert result["failed_step"] == "guard", result["summary"]
        assert cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []
        assert set(statuses(result).values()) == {"failed", "skipped"}
        return kit.step(result, "guard")["detail"]

    # R01: 하나라도 이 콘솔의 것이 아니면 전체를 거절한다
    assert "external" in attempt(lambda cfn: cfn.stacks[kit.NAMES["executor"]].update(role_arn=None))
    assert "unclaimed" in attempt(lambda cfn: cfn.stacks[kit.NAMES["deployer"]]["parameters"].update(
        JobToken="0" * 32))                                                   # 다른 콘솔이 쓴 토큰
    # R02 / R06
    assert "실행 중인 조사" in attempt(sfn=kit.FakeSfn(running=2))
    assert "알람 규칙" in attempt(events=kit.FakeEvents("ENABLED"))
    # R03: 제거 대상 밖의 스택이 Export 를 쓰고 있다
    detail = attempt(lambda cfn: cfn.importers_map.update({f"{kit.ENV}-ArtifactsBucket": [f"{kit.ENV}-appsignals-mcp"]}))
    assert f"{kit.ENV}-appsignals-mcp" in detail and f"{kit.ENV}-ArtifactsBucket" in detail
    # R04 / R05
    assert "진행 중" in attempt(lambda cfn: cfn.stacks[kit.NAMES["gateway"]].update(status="UPDATE_IN_PROGRESS"))
    assert "UPDATE_ROLLBACK_FAILED" in attempt(lambda cfn: cfn.stacks[kit.NAMES["harness"]].update(status="UPDATE_ROLLBACK_FAILED"))
    # 계정
    assert "요청과 다릅니다" in attempt(sts=kit.FakeSts(account="000000000000"))


def test_runner__removal_guard_accepts_what_is_allowed(site):
    cfn = deployed()                                                          # 규칙·상태 머신이 없어도, 안쪽 importer 가 있어도 된다
    cfn.importers_map[f"{kit.ENV}-ArtifactsBucket"] = [kit.NAMES["gateway"], kit.NAMES["workflow"]]
    sfn = kit.FakeSfn()
    sfn.missing = True
    result = site.remove(cfn, mutate=previous_token, sfn=sfn, events=kit.FakeEvents(None))
    assert result["status"] == "succeeded"
    assert site.deps["events"].calls == [{"Name": f"{kit.ENV}-alarm-to-incident"}]


def test_runner__per_stack_ownership_is_rechecked_before_each_delete(site):
    cfn = deployed()
    ids = cfn.ids()
    original = cfn.delete

    def delete(stack_id_):
        original(stack_id_)
        if stack_id_ == ids["executor"]:                                      # 그 사이 harness 의 역할이 바뀌었다
            cfn.stacks[kit.NAMES["harness"]]["role_arn"] = None

    cfn.delete = delete
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "harness" and "삭제하지 않습니다" in kit.step(result, "harness")["detail"]
    assert cfn.names_called("delete") == [ids["workflow"], ids["executor"]]
    assert set(cfn.stacks) == {kit.NAMES[k] for k in ("harness", "gateway", "bootstrap", "deployer")}
    assert statuses(result)["deployer"] == "skipped"                          # 배포 스택은 남는다


def test_runner__stack_recreated_under_the_same_name_is_never_deleted(site):
    cfn = deployed()
    request_cfn_ids = cfn.ids()

    def mutate(request):
        previous_token(request)

    # 요청이 만들어진 뒤, gateway 가 지워지고 같은 이름으로 다른 스택이 생겼다 (id 가 다르다)
    def replace_gateway(env=None):
        cfn.delete(request_cfn_ids["gateway"])
        cfn.calls.pop()
        cfn.add("gateway")

    request = kit.remove_request(site.state, site.release, cfn)
    mutate(request)
    replace_gateway()
    newcomer = cfn.ids()["gateway"]
    result = site.run(request, cfn)
    assert newcomer != request_cfn_ids["gateway"] and newcomer not in cfn.names_called("delete")
    assert kit.NAMES["gateway"] in cfn.stacks                                 # 새 스택은 그대로 있다
    assert result["status"] == "failed" and result["failed_step"] == "guard"  # 기록에 없는 스택(unclaimed)이 있어 전체를 거절한다
    assert cfn.names_called("delete") == []


def test_runner__deployer_stack_is_kept_while_any_of_the_five_remains(site):
    cfn = deployed()
    ids = cfn.ids()
    cfn.delete_fails.add(kit.NAMES["gateway"])
    cfn.events[ids["gateway"]] = [{"logical_id": "Gateway", "type": "AWS::BedrockAgentCore::Gateway",
                                   "status": "DELETE_FAILED", "reason": "resource is in use"}]
    result = site.remove(cfn, mutate=previous_token)
    assert result["status"] == "failed" and result["failed_step"] == "gateway"
    assert kit.step(result, "gateway")["events"][0]["logical_id"] == "Gateway"
    assert "실패 이벤트: Gateway" in site.output
    assert cfn.names_called("delete") == [ids["workflow"], ids["executor"], ids["harness"], ids["gateway"]]
    assert ids["deployer"] not in cfn.names_called("delete") and ids["bootstrap"] not in cfn.names_called("delete")
    assert statuses(result)["bootstrap"] == "skipped" and statuses(result)["deployer"] == "skipped"

    # 다시 실행: 이미 지운 것은 건너뛰고 이어서 한다. gateway 는 DELETE_FAILED(다시 지울 수 있다)
    cfn.delete_fails.clear()
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    before = len(cfn.names_called("delete"))
    request = kit.remove_request(site.state, site.release)
    request["expect"].update(stack_ids=dict(ids), started=list(contract.MANAGED_KEYS),
                             tokens=[kit.OTHER_REQUEST_ID, "1" * 32, kit.REQUEST_ID])
    for entry in request["stacks"]:
        entry["stack_id"] = ids[entry["key"]]
    cfn.stacks[kit.NAMES["deployer"]]["parameters"][contract.PARAM_JOB_TOKEN] = "1" * 32      # 앞 작업의 요청 id
    result = site.run(request, cfn)
    assert result["status"] == "succeeded"
    assert statuses(result)["workflow"] == statuses(result)["executor"] == statuses(result)["harness"] == "skipped"
    assert cfn.names_called("delete")[before:] == [ids["gateway"], ids["bootstrap"], ids["deployer"]]
    assert cfn.stacks == {}


def test_runner__deployer_stack_is_not_deleted_when_a_stack_reappears(site):
    cfn = deployed()
    ids = cfn.ids()
    original = cfn.delete

    def delete(stack_id_):
        original(stack_id_)
        if stack_id_ == ids["bootstrap"]:                                     # 마지막 순간에 누군가 같은 이름으로 배포했다
            cfn.add("executor", role=None)

    cfn.delete = delete
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "deployer" and kit.NAMES["executor"] in kit.step(result, "deployer")["detail"]
    assert ids["deployer"] not in cfn.names_called("delete") and kit.NAMES["deployer"] in cfn.stacks
    assert kit.NAMES["executor"] in cfn.stacks                                # 남의 스택도 그대로다


def test_runner__token_changed_before_a_deletion_stops_the_removal(site):
    cfn = deployed()
    ids = cfn.ids()
    original = cfn.delete

    def delete(stack_id_):
        original(stack_id_)
        if stack_id_ == ids["workflow"]:                                      # 다른 콘솔이 작업을 시작했다
            cfn.stacks[kit.NAMES["deployer"]]["parameters"][contract.PARAM_JOB_TOKEN] = "2" * 32

    cfn.delete = delete
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "executor" and "다른 콘솔" in kit.step(result, "executor")["detail"]
    assert cfn.names_called("delete") == [ids["workflow"]]


def test_runner__claim_that_does_not_apply_stops_the_removal(site):
    cfn = deployed()

    def refused(stack_id_, name, value):
        cfn.calls.append(("set_parameter", stack_id_, name, value))
        cfn.stacks[kit.NAMES["deployer"]]["status"] = "UPDATE_ROLLBACK_COMPLETE"       # 토큰이 그대로다
        return {"operation": "update", "stack_id": stack_id_}

    cfn.set_parameter = refused
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "claim" and cfn.names_called("delete") == []


def test_runner__removal_request_id_is_an_address_not_a_proof_of_ownership(site):
    """요청이 스택 id 를 적어 줘도 (기록에 id 가 없던 스택) 소유는 기록으로만 판정한다."""
    cfn = deployed()
    ids = cfn.ids()

    def unrecorded_executor(request):
        previous_token(request)
        request["expect"]["stack_ids"]["executor"] = None                     # 기록에 id 가 없고
        request["expect"]["started"].remove("executor")                       # 만들기 시작했다는 기록도 없다
        assert request["stacks"][1]["stack_id"] == ids["executor"]            # 요청에는 지금 있는 스택의 id 가 적혀 있다

    result = site.remove(cfn, mutate=unrecorded_executor)
    assert result["failed_step"] == "guard" and cfn.names_called("delete") == []

    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = deployed()
    ids = cfn.ids()

    def started_without_id(request):                                          # 만들기 시작했고 id 를 못 적은 스택: 소유다
        previous_token(request)
        request["expect"]["stack_ids"]["executor"] = None

    result = site.remove(cfn, mutate=started_without_id)
    assert result["status"] == "succeeded" and ids["executor"] in cfn.names_called("delete")


def test_runner__describe_that_lags_behind_an_accepted_operation_is_read_again(site):
    """delete 를 받아들인 직후 describe 가 아직 이전 상태를 보여 주는 경우: 실패로 보지 않고 다시 본다."""
    cfn = deployed()
    ids = cfn.ids()
    lag = {"left": 0, "stale": None}
    original_delete, original_wait = cfn.delete, cfn.wait

    def delete(stack_id_):
        lag.update(left=1, stale=copy.deepcopy(cfn._by_id(stack_id_)))
        original_delete(stack_id_)

    def wait(stack_id_, *, timeout_s, on_poll=None):
        if lag["left"] and lag["stale"]["stack_id"] == stack_id_:
            lag["left"] -= 1
            return copy.deepcopy(lag["stale"])                                # 지우기 전 상태 그대로
        return original_wait(stack_id_, timeout_s=timeout_s, on_poll=on_poll)

    cfn.delete, cfn.wait = delete, wait
    result = site.remove(cfn, mutate=previous_token)
    assert result["status"] == "succeeded" and cfn.stacks == {}
    assert sum(site.clock.sleeps) == pytest.approx(6 * runner.RECHECK_S)      # 스택마다 한 번씩 다시 봤다
    assert cfn.names_called("delete") == [ids[k] for k in ("workflow", "executor", "harness", "gateway", "bootstrap", "deployer")]


# ───────────────────────────── 서비스 조사 도구 스택 (선택 단계) ─────────────────────────────

TOOL = kit.TOOL
TOOL_NAME = kit.NAMES[TOOL]
SERVICE_LIST = {"version": 1, "namespace": "shop", "target_prefix": "svc-",
                "services": [{"name": "shop-web", "depends_on": [], "stores": []},
                             {"name": "shop-api", "depends_on": [], "stores": []}]}


def redeploy(cfn):
    """이미 배포된 스택 위에서 다시 실행하는 요청으로 고치는 함수: 기록이 지금 있는 스택들을 가리킨다.
    서비스 조사 도구 스택은 배포 전용 역할로 만든 것(이 콘솔의 것)만 기록에 있다."""
    ids = cfn.ids()

    def mutate(request):
        request["expect"].update(stack_ids=dict(ids), started=[key for key in contract.MANAGED_KEYS if ids[key]],
                                 tokens=[kit.OTHER_REQUEST_ID, kit.REQUEST_ID])
        if (cfn.stacks.get(TOOL_NAME) or {}).get("role_arn"):
            kit.knows_tool(request, cfn)

    return mutate


def _tool(request):
    return kit.step(request, TOOL)


def _workflow_env(request):
    return kit.step(request, "workflow")["env"]


def _both(value):
    """도구 단계와 workflow 단계의 환경을 같은 값으로 바꾼다 (둘이 달라서가 아니라 값 자체가 틀려서 거절되는지 본다)."""
    def apply(request):
        _tool(request)["env"]["APP_SIGNALS_ENVIRONMENT"] = value
        _workflow_env(request)["APP_SIGNALS_ENVIRONMENT"] = value
    return apply


def test_runner__requests_with_the_tool_step_pass(site):
    for optional in ("deploy", "remove"):
        request = kit.deploy_request(site.state, site.release, optional)
        runner.validate_request(request, kit.write_request(site.state, request))
        assert runner.optional_order(request["steps"]) == contract.deploy_steps(optional)[3:-1]
    plain = kit.deploy_request(site.state, site.release)
    assert runner.optional_order(plain["steps"]) == contract.STACK_KEYS
    cfn = deployed()
    cfn.add_tool()
    request = kit.deploy_request(site.state, site.release, "deploy")
    redeploy(cfn)(request)                                                    # 기록이 도구 스택을 가리킨다
    assert request["expect"]["stack_ids"][TOOL] and TOOL in request["expect"]["started"]
    runner.validate_request(request, kit.write_request(site.state, request))
    removal = kit.remove_request(site.state, site.release, cfn, optional=True)
    runner.validate_request(removal, kit.write_request(site.state, removal))
    assert runner.remove_order(removal["stacks"]) == (TOOL, *runner.REMOVE_ORDER)
    bare = kit.remove_request(site.state, site.release, optional=True)        # id 가 기록되지 않은 도구 스택
    runner.validate_request(bare, kit.write_request(site.state, bare))
    assert runner.remove_order(kit.remove_request(site.state, site.release)["stacks"]) == runner.REMOVE_ORDER


TOOL_REJECTIONS = {
    # 이름: (요청의 도구 단계 모드, 고치는 함수)
    "after the workflow in deploy mode": ("deploy", lambda r: r["steps"].append(r["steps"].pop(4))),
    "before the workflow in remove mode": ("remove", lambda r: r["steps"].insert(4, r["steps"].pop())),
    "first of the stack steps": ("deploy", lambda r: r["steps"].insert(0, r["steps"].pop(4))),
    "mode unknown": ("deploy", lambda r: _tool(r).__setitem__("mode", "update")),
    "mode missing": ("deploy", lambda r: _tool(r).pop("mode")),
    "mode as bool": ("deploy", lambda r: _tool(r).__setitem__("mode", True)),
    "mode as list": ("deploy", lambda r: _tool(r).__setitem__("mode", ["deploy"])),
    "mode remove with the deploy position": ("deploy", lambda r: _tool(r).__setitem__("mode", "remove")),
    "twice": ("deploy", lambda r: r["steps"].insert(4, copy.deepcopy(_tool(r)))),
    "without the workflow step": ("deploy", lambda r: r["steps"].pop()),
    "unknown key": ("deploy", lambda r: _tool(r).__setitem__("target", "on")),
    "workstation script": ("deploy", lambda r: _tool(r).__setitem__("script", "ai-agent/appsignals-mcp/deploy.sh")),
    "script of a stack step": ("deploy", lambda r: _tool(r).__setitem__("script", contract.SCRIPTS["workflow"])),
    "stack of another environment": ("deploy", lambda r: _tool(r).__setitem__("stack", "other-env-appsignals-mcp")),
    "stack of a stack step": ("deploy", lambda r: _tool(r).__setitem__("stack", kit.NAMES["workflow"])),
    "timeout too long": ("deploy", lambda r: _tool(r).__setitem__("timeout_s", 3601)),
    "environment differs from the workflow": ("deploy", lambda r: _workflow_env(r).__setitem__(
        "APP_SIGNALS_ENVIRONMENT", "eks:example-eks/pay")),
    "workflow without the environment": ("deploy", lambda r: _workflow_env(r).pop("APP_SIGNALS_ENVIRONMENT")),
    "two environments": ("deploy", _both("eks:example-eks/shop,eks:example-eks/pay")),
    "environment shape": ("deploy", _both("shop")),
    "environment of no namespace": ("deploy", _both("eks:example-eks/")),
    "no environment": ("deploy", lambda r: _tool(r)["env"].pop("APP_SIGNALS_ENVIRONMENT")),
    "no services": ("deploy", lambda r: _tool(r)["env"].pop("APP_SIGNALS_SERVICES")),
    "empty services": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "")),
    "service with a dot": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop.web")),
    "service with an underscore": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop_web")),
    "service twice": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop-web,shop-web")),
    "trailing comma": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop-web,")),
    "too many services": ("deploy", lambda r: _tool(r)["env"].__setitem__(
        "APP_SIGNALS_SERVICES", ",".join(f"s{i}" for i in range(contract.MAX_APP_SERVICES + 1)))),
    "services with a space": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop web")),
    "services not text": ("deploy", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", ["shop-web"])),
    "variable of another step": ("deploy", lambda r: _tool(r)["env"].__setitem__("AMP_WORKSPACE_ID", "ws-1")),
    "another ENV_NAME": ("deploy", lambda r: _tool(r)["env"].__setitem__("ENV_NAME", "other-env")),
    "removal with an environment": ("remove", lambda r: _tool(r)["env"].__setitem__(
        "APP_SIGNALS_ENVIRONMENT", kit.APP_ENVIRONMENT)),
    "removal with services": ("remove", lambda r: _tool(r)["env"].__setitem__("APP_SIGNALS_SERVICES", "shop-web")),
    "removal while the workflow keeps the branch": ("remove", lambda r: _workflow_env(r).__setitem__(
        "APP_SIGNALS_ENVIRONMENT", kit.APP_ENVIRONMENT)),
    "removal with the deploy mode": ("remove", lambda r: _tool(r).__setitem__("mode", "deploy")),
}


@pytest.mark.parametrize("case", sorted(TOOL_REJECTIONS))
def test_runner__schema_rejection_of_the_tool_step(site, case):
    optional, change = TOOL_REJECTIONS[case]
    request = kit.deploy_request(site.state, site.release, optional)
    path = kit.write_request(site.state, request)
    runner.validate_request(request, path)                                    # 고치기 전에는 통과한다
    change(request)
    with pytest.raises(ValueError) as caught:
        runner.validate_request(request, path)
    assert kit.APP_ENVIRONMENT not in str(caught.value) and "shop-web" not in str(caught.value)      # 값은 담지 않는다
    with pytest.raises(ValueError):
        runner.run(request, path, **kit.deps())
    assert not (site.state / "work").exists() and not (site.state / "run.lock").exists()


TOOL_REMOVE_REJECTIONS = {
    "not first": lambda r: r["stacks"].insert(1, r["stacks"].pop(0)),
    "last": lambda r: r["stacks"].append(r["stacks"].pop(0)),
    "twice": lambda r: r["stacks"].insert(0, copy.deepcopy(r["stacks"][0])),
    "in place of the workflow": lambda r: r["stacks"].pop(1),
    "name": _set(["stacks", 0, "name"], "other-env-appsignals-mcp"),
    "id of another stack": _set(["stacks", 0, "stack_id"], kit.stack_id(kit.NAMES["gateway"], 9)),
    "id differs from the record": _set(["stacks", 0, "stack_id"], kit.stack_id(TOOL_NAME, 77)),
    "unknown key": _set(["stacks", 0, "mode"], "remove"),
    "timeout": _set(["stacks", 0, "timeout_s"], 30),
}


@pytest.mark.parametrize("case", sorted(TOOL_REMOVE_REJECTIONS))
def test_runner__schema_rejection_of_the_tool_stack_in_a_removal_request(site, case):
    cfn = deployed()
    cfn.add_tool()
    request = kit.remove_request(site.state, site.release, cfn, optional=True)
    path = kit.write_request(site.state, request)
    runner.validate_request(request, path)
    TOOL_REMOVE_REJECTIONS[case](request)
    with pytest.raises(ValueError):
        runner.validate_request(request, path)
    with pytest.raises(ValueError):
        runner.run(request, path, **kit.deps(cfn))
    assert cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []


def test_runner__tool_step_runs_before_the_workflow_with_the_service_list_in_the_working_copy(site):
    before = kit.tree(site.release)
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    work = site.state.resolve() / "work" / kit.DEPLOYMENT_ID
    listed = work / "src" / contract.APP_SERVICES_FILE
    seen = {}
    popen.hooks["bootstrap"] = lambda env: seen.update(at_first_script=json.loads(listed.read_text(encoding="utf-8")))
    popen.hooks[TOOL] = lambda env: seen.update(before_tool=sorted(cfn.stacks))
    popen.hooks["workflow"] = lambda env: seen.update(tool_at_workflow=copy.deepcopy(cfn.stacks[TOOL_NAME]),
                                                      on_disk=kit.read_result(site.state))
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert [s["id"] for s in result["steps"]] == list(contract.deploy_steps("deploy")) == [
        "guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor", TOOL, "workflow", "verify"]
    assert result["status"] == "succeeded" and set(statuses(result).values()) == {"succeeded"}
    assert popen.scripts() == ["bootstrap", "gateway", "harness", "executor", TOOL, "workflow"]
    call = popen.call_of(TOOL)
    script = work / "src" / contract.SCRIPTS[TOOL]
    assert call["argv"] == ["bash", str(script)] and call["cwd"] == str(script.parent) and script.is_file()
    assert script.name == "deploy-console.sh"                                 # 워크스테이션용 deploy.sh 가 아니다
    titles = [line for line in site.output.splitlines() if line.startswith("[")]
    assert titles == [f"[{i + 1}/10] {contract.STEP_TITLES[s]}" for i, s in enumerate(contract.deploy_steps("deploy"))]
    # 조사 대상 서비스 목록: 작업 공간을 만든 직후에 작업 사본에만 쓴다. 릴리스 폴더는 그대로다
    assert seen["at_first_script"] == json.loads(listed.read_text(encoding="utf-8")) == SERVICE_LIST
    assert kit.tree(site.release) == before and not (site.release / contract.APP_SERVICES_FILE).exists()
    assert "조사 대상 서비스 2개" in site.output and "네임스페이스 shop" in site.output
    # 도구는 workflow 보다 먼저 완료되고, 그 단계의 결과가 디스크에 있다
    assert TOOL_NAME not in seen["before_tool"] and kit.NAMES["executor"] in seen["before_tool"]
    assert seen["tool_at_workflow"]["status"] == "CREATE_COMPLETE"
    assert kit.step(seen["on_disk"], TOOL)["status"] == "succeeded" and kit.step(seen["on_disk"], "workflow")["status"] == "running"
    # 환경: 도구와 workflow 가 같은 환경을 받고, 배포 전용 역할을 붙여 줄 이름에 도구 스택이 들어 있다
    env = call["env"]
    assert set(env) == expected_env_names(TOOL)
    assert env["APP_SIGNALS_ENVIRONMENT"] == kit.APP_ENVIRONMENT and env["APP_SIGNALS_SERVICES"] == "shop-web,shop-api"
    assert popen.call_of("workflow")["env"]["APP_SIGNALS_ENVIRONMENT"] == kit.APP_ENVIRONMENT
    assert "APP_SIGNALS_SERVICES" not in popen.call_of("workflow")["env"]
    for key in (*contract.STACK_KEYS, TOOL):
        assert popen.call_of(key)["env"]["AI_DEPLOY_STACKS"] == ",".join([*kit.STACK_NAMES, TOOL_NAME])
        assert popen.call_of(key)["env"]["AI_DEPLOY_CFN_ROLE_ARN"] == kit.SERVICE_ROLE
    # 결과 파일: 서버가 그 스택의 id 를 기록으로 읽는 자리
    made = cfn.stacks[TOOL_NAME]
    assert kit.step(result, TOOL)["stack"] == {"name": TOOL_NAME, "stack_id": made["stack_id"], "status": "CREATE_COMPLETE"}
    assert made["role_arn"] == kit.SERVICE_ROLE and kit.step(result, TOOL)["title"] == contract.STEP_TITLES[TOOL]
    assert kit.read_result(site.state) == result and site.lock_is_free()


def test_runner__a_deployment_without_the_option_never_writes_a_service_list(site):
    result = site.deploy()
    work = site.state.resolve() / "work" / kit.DEPLOYMENT_ID
    assert result["status"] == "succeeded" and not (work / "src" / contract.APP_SERVICES_FILE).exists()
    assert TOOL not in [s["id"] for s in result["steps"]] and TOOL not in site.popen.scripts()
    assert TOOL_NAME not in site.popen.call_of("workflow")["env"]["AI_DEPLOY_STACKS"]
    assert TOOL_NAME not in site.cfn.names_called("describe")                 # 다루지 않는 스택은 보지도 않는다


def test_runner__tool_step_failure_stops_before_the_workflow(site):
    # (1) 스택을 만들기 전에 실패했다
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.codes[TOOL] = 1
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["status"] == "failed" and result["failed_step"] == TOOL and kit.step(result, TOOL)["detail"] == "exit 1"
    assert popen.scripts()[-1] == TOOL and statuses(result)["workflow"] == "skipped" and statuses(result)["verify"] == "skipped"
    assert kit.step(result, TOOL)["stack"]["stack_id"] is None and statuses(result)[TOOL] == "failed"
    # (2) 점검에 실패해 스크립트가 1 로 끝났지만 런타임 스택은 만들어졌다 (Gateway 에 붙지 않았다): id 가 결과에 남는다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.codes[TOOL], popen.script_status[TOOL] = 1, "CREATE_COMPLETE"
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["failed_step"] == TOOL and "workflow" not in popen.scripts()
    assert kit.step(result, TOOL)["stack"]["stack_id"] == cfn.stacks[TOOL_NAME]["stack_id"]
    # (3) 스크립트는 끝났는데 배포 전용 역할이 붙지 않았다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.script_role[TOOL] = None
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["failed_step"] == TOOL and "서비스 역할" in kit.step(result, TOOL)["detail"]
    assert "workflow" not in popen.scripts()


def tracked_started(result) -> list:
    """서버(store.merge_result)가 "만들기 시작했다" 로 읽는 스택 단계: pending · skipped 가 아닌 것."""
    return [s["id"] for s in result["steps"] if s["id"] in contract.TRACKED_KEYS and s["status"] not in ("pending", "skipped")]


def test_runner__a_tool_stack_made_elsewhere_is_never_touched(site):
    # (1) 작업을 시작할 때 이미 있다 (서비스 역할 없음): guard 에서 멈추고 아무것도 바꾸지 않는다
    cfn = kit.FakeCfn()
    foreign = copy.deepcopy(cfn.add_tool(role=None))
    result = site.deploy(cfn, optional="deploy")
    detail = kit.step(result, "guard")["detail"]
    assert result["failed_step"] == "guard" and TOOL_NAME in detail and "external" in detail
    assert site.popen.calls == [] and cfn.names_called("create_or_update") == [] and cfn.names_called("delete") == []
    assert kit.step(result, TOOL)["stack"]["stack_id"] is None and cfn.stacks[TOOL_NAME] == foreign

    # (2) 역할은 같지만 이 콘솔의 기록에 없다 (다른 콘솔이 만든 것): unclaimed → 역시 멈춘다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    _, mutate = owned_deployer(cfn)
    cfn.add_tool()
    result = site.deploy(cfn, mutate=mutate, optional="deploy")
    assert result["failed_step"] == "guard" and "unclaimed" in kit.step(result, "guard")["detail"]
    assert site.popen.calls == [] and cfn.names_called("create_or_update") == []

    # (3) guard 뒤에 나타났다: 그 단계에서 스크립트를 실행하지 않는다. 단계는 skipped 다 (만들기 시작한 것으로 세지 않는다)
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["executor"] = lambda env: cfn.add_tool(role=None)
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["status"] == "failed" and result["failed_step"] == TOOL
    assert statuses(result)[TOOL] == "skipped" and statuses(result)["workflow"] == "skipped"
    assert popen.scripts() == ["bootstrap", "gateway", "harness", "executor"]
    assert "실행하지 않습니다" in kit.step(result, TOOL)["detail"] and kit.step(result, TOOL)["stack"]["stack_id"] is None
    assert cfn.names_called("delete") == [] and TOOL not in tracked_started(result)

    # (4) 서비스 조사를 다루지 않는 배포는 그 스택을 보지도 않는다 (예전 방식으로 켠 설치는 그대로 돈다)
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    foreign = copy.deepcopy(cfn.add_tool(role=None))
    result = site.deploy(cfn)
    assert result["status"] == "succeeded" and cfn.stacks[TOOL_NAME] == foreign
    assert TOOL_NAME not in cfn.names_called("describe")


def test_runner__a_rolled_back_tool_stack_of_this_console_is_recreated_and_an_existing_one_is_updated(site):
    cfn = deployed()
    old = cfn.add_tool("ROLLBACK_COMPLETE")
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="deploy")
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [old["stack_id"]]
    new_id = kit.step(result, TOOL)["stack"]["stack_id"]
    assert new_id and new_id != old["stack_id"] and new_id == cfn.stacks[TOOL_NAME]["stack_id"]
    assert cfn.names_called("resource_physical_id") == []                     # 버킷을 적어 두는 것은 bootstrap 뿐이다
    # 완료 상태의 도구 스택은 지우지 않고 스크립트가 고친다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = deployed()
    kept = cfn.add_tool()
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="deploy")
    assert result["status"] == "succeeded" and cfn.names_called("delete") == []
    assert kit.step(result, TOOL)["stack"] == {"name": TOOL_NAME, "stack_id": kept["stack_id"], "status": "UPDATE_COMPLETE"}


@pytest.mark.parametrize("status", ["UPDATE_ROLLBACK_FAILED", "UPDATE_FAILED"])
def test_runner__a_tool_stack_that_needs_manual_recovery_is_left_alone(site, status):
    cfn = deployed()
    broken = cfn.add_tool(status)
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="deploy")
    assert result["failed_step"] == "guard" and TOOL_NAME in kit.step(result, "guard")["detail"]
    assert site.popen.calls == [] and cfn.names_called("delete") == [] and cfn.stacks[TOOL_NAME]["status"] == status
    assert broken["stack_id"] == cfn.stacks[TOOL_NAME]["stack_id"]


def test_runner__verify_covers_the_tool_stack(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["workflow"] = lambda env: cfn.stacks[TOOL_NAME].update(status="UPDATE_ROLLBACK_FAILED")
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["failed_step"] == "verify" and TOOL_NAME in kit.step(result, "verify")["detail"]
    # 역할이 떨어진 도구 스택도 확인을 통과하지 못한다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    popen.hooks["workflow"] = lambda env: cfn.stacks[TOOL_NAME].update(role_arn=None)
    result = site.deploy(cfn, optional="deploy", popen=popen)
    assert result["failed_step"] == "verify" and TOOL_NAME in kit.step(result, "verify")["detail"]


def test_runner__switching_the_option_off_deletes_the_tool_stack_after_the_workflow(site):
    cfn = deployed()
    tool = cfn.add_tool()
    popen = kit.FakePopen(cfn)
    at_workflow = {}
    popen.hooks["workflow"] = lambda env: at_workflow.update(deleted=list(cfn.names_called("delete")), env=dict(env),
                                                             tool=TOOL_NAME in cfn.stacks)
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="remove", popen=popen)
    assert [s["id"] for s in result["steps"]] == list(contract.deploy_steps("remove")) == [
        "guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor", "workflow", TOOL, "verify"]
    assert result["status"] == "succeeded" and set(statuses(result).values()) == {"succeeded"}
    assert popen.scripts() == list(contract.STACK_KEYS)                        # 도구의 스크립트는 실행하지 않는다
    # 분기를 뺀 워크플로가 배포된 뒤에 지운다. 스택 id 로 지운다
    assert at_workflow["deleted"] == [] and at_workflow["tool"] is True
    assert cfn.names_called("delete") == [tool["stack_id"]] and TOOL_NAME not in cfn.stacks
    assert "APP_SIGNALS_ENVIRONMENT" not in at_workflow["env"]
    assert at_workflow["env"]["AI_DEPLOY_STACKS"] == ",".join(kit.STACK_NAMES)       # 지우는 작업은 그 이름에 역할을 붙이지 않는다
    entry = kit.step(result, TOOL)
    assert entry["title"] == contract.STEP_TITLES[TOOL] + " 삭제"
    # 지운 스택의 id 는 결과에서 비운다: 서버가 그 스택을 기록에서 뺀다
    assert entry["stack"]["stack_id"] is None and contract.status_group(entry["stack"]["status"]) == "absent"
    titles = [line for line in site.output.splitlines() if line.startswith("[")]
    assert titles[8] == f"[9/10] {contract.STEP_TITLES[TOOL]} 삭제" and f"스택을 삭제합니다: {TOOL_NAME}" in site.output
    work = site.state.resolve() / "work" / kit.DEPLOYMENT_ID
    assert not (work / "src" / contract.APP_SERVICES_FILE).exists()
    assert kit.read_result(site.state) == result and site.lock_is_free()


def test_runner__switching_the_option_off_when_the_tool_stack_is_already_gone_succeeds(site):
    cfn = deployed()
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="remove")
    assert result["status"] == "succeeded" and statuses(result)[TOOL] == "skipped" and cfn.names_called("delete") == []
    assert "이미 없습니다" in site.output


def test_runner__switching_the_option_off_never_deletes_a_stack_this_console_does_not_own(site):
    # (1) 작업을 시작할 때 이미 남의 스택이다: guard 에서 멈춘다
    cfn = deployed()
    cfn.add_tool(role=None)
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="remove")
    assert result["failed_step"] == "guard" and TOOL_NAME in kit.step(result, "guard")["detail"]
    assert cfn.names_called("delete") == [] and site.popen.calls == []

    # (2) guard 뒤에 역할이 바뀌었다: 지우지 않는다. 단계는 skipped, 작업은 실패
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = deployed()
    cfn.add_tool()
    popen = kit.FakePopen(cfn)
    popen.hooks["workflow"] = lambda env: cfn.stacks[TOOL_NAME].update(role_arn=None)
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="remove", popen=popen)
    assert result["status"] == "failed" and result["failed_step"] == TOOL and statuses(result)[TOOL] == "skipped"
    assert "삭제하지 않습니다" in kit.step(result, TOOL)["detail"]
    assert cfn.names_called("delete") == [] and TOOL_NAME in cfn.stacks and statuses(result)["verify"] == "skipped"

    # (3) 기록된 스택은 사라지고 같은 이름으로 다른 스택이 생겼다: 지우지 않고, 확인에서 남아 있다고 알린다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = deployed()
    recorded = cfn.add_tool()
    mutate = redeploy(cfn)
    popen = kit.FakePopen(cfn)

    def replace(env):
        cfn.delete(recorded["stack_id"])
        cfn.calls.pop()
        cfn.add_tool(role=None)

    popen.hooks["workflow"] = replace
    result = site.deploy(cfn, mutate=mutate, optional="remove", popen=popen)
    newcomer = cfn.stacks[TOOL_NAME]["stack_id"]
    assert newcomer != recorded["stack_id"] and cfn.names_called("delete") == []
    assert statuses(result)[TOOL] == "skipped" and result["failed_step"] == "verify"
    assert "남아 있습니다" in kit.step(result, "verify")["detail"] and TOOL_NAME in kit.step(result, "verify")["detail"]


def test_runner__a_failed_delete_of_the_tool_stack_keeps_its_id_in_the_result(site):
    cfn = deployed()
    tool = cfn.add_tool()
    cfn.delete_fails.add(TOOL_NAME)
    cfn.events[tool["stack_id"]] = [{"logical_id": "AppSignalsTarget", "type": "AWS::BedrockAgentCore::GatewayTarget",
                                     "status": "DELETE_FAILED", "reason": "target is in use"}]
    result = site.deploy(cfn, mutate=redeploy(cfn), optional="remove")
    assert result["status"] == "failed" and result["failed_step"] == TOOL and statuses(result)[TOOL] == "failed"
    assert kit.step(result, TOOL)["stack"]["stack_id"] == tool["stack_id"]      # 스택이 아직 있다: 기록에 남는다
    assert kit.step(result, TOOL)["events"][0]["logical_id"] == "AppSignalsTarget"
    assert cfn.names_called("delete") == [tool["stack_id"]] and TOOL in tracked_started(result)


def test_runner__removal_deletes_the_tool_stack_first(site):
    cfn = deployed()
    tool = cfn.add_tool()
    ids = cfn.ids()
    # 도구 스택은 gateway 와 bootstrap 의 Export 를 가져간다: 이번 제거가 지우는 스택이므로 막지 않는다
    cfn.importers_map[f"{kit.ENV}-ArtifactsBucket"] = [TOOL_NAME, kit.NAMES["gateway"]]
    result = site.remove(cfn, mutate=previous_token, optional=True)
    assert [s["id"] for s in result["steps"]] == list(contract.remove_steps(True)) == [
        "guard", "claim", TOOL, "workflow", "executor", "harness", "gateway", "bootstrap", "deployer", "finalize"]
    assert result["status"] == "succeeded" and set(statuses(result).values()) == {"succeeded"}
    assert cfn.names_called("delete") == [tool["stack_id"], *(ids[k] for k in (
        "workflow", "executor", "harness", "gateway", "bootstrap", "deployer"))]
    kinds = [c[0] for c in cfn.calls]
    assert kinds.index("set_parameter") < kinds.index("delete")               # 작업 표시가 첫 삭제보다 먼저다
    assert kit.step(result, TOOL)["stack"] == {"name": TOOL_NAME, "stack_id": tool["stack_id"], "status": "DELETE_COMPLETE"}
    titles = [line for line in site.output.splitlines() if line.startswith("[")]
    assert titles[2] == f"[3/10] {contract.STEP_TITLES[TOOL]} 삭제" and titles[-1].startswith("[10/10]")
    assert cfn.stacks == {} and site.popen.calls == [] and site.lock_is_free()


def test_runner__removal_with_a_tool_entry_whose_stack_is_gone_skips_it(site):
    cfn = deployed()
    result = site.remove(cfn, mutate=previous_token, optional=True)
    assert result["status"] == "succeeded" and statuses(result)[TOOL] == "skipped" and cfn.stacks == {}


def test_runner__removal_rechecks_the_tool_stack_before_deleting_it(site):
    # 요청이 만들어진 뒤 역할이 바뀐 도구 스택: guard 에서 전체를 거절한다
    cfn = deployed()
    cfn.add_tool()
    request = kit.remove_request(site.state, site.release, cfn, optional=True)
    previous_token(request)
    cfn.stacks[TOOL_NAME]["role_arn"] = None
    result = site.run(request, cfn)
    assert result["failed_step"] == "guard" and TOOL_NAME in kit.step(result, "guard")["detail"]
    assert cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []
    # 작업 표시를 쓴 뒤에 역할이 바뀌었다: 그 단계에서 멈추고 아무것도 지우지 않는다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = deployed()
    cfn.add_tool()
    original = cfn.set_parameter

    def set_parameter(stack_id_, name, value):
        cfn.stacks[TOOL_NAME]["role_arn"] = None
        return original(stack_id_, name, value)

    cfn.set_parameter = set_parameter
    result = site.remove(cfn, mutate=previous_token, optional=True)
    assert result["failed_step"] == TOOL and "삭제하지 않습니다" in kit.step(result, TOOL)["detail"]
    assert cfn.names_called("delete") == [] and len(cfn.stacks) == 7


def test_runner__a_tool_stack_outside_the_removal_request_blocks_the_removal_when_it_imports(site):
    """요청에 없는 도구 스택(다른 방법으로 만든 것)이 Export 를 가져간다: 지울 스택의 밖에 있는 스택이다."""
    cfn = deployed()
    cfn.add_tool(role=None)
    cfn.importers_map[f"{kit.ENV}-ArtifactsBucket"] = [TOOL_NAME]
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "guard" and TOOL_NAME in kit.step(result, "guard")["detail"]
    assert cfn.names_called("delete") == [] and cfn.names_called("set_parameter") == []


def test_runner__deployer_stack_is_kept_while_a_tool_stack_still_uses_its_role(site):
    cfn = deployed()
    tool = cfn.add_tool()                                                     # 배포 전용 역할로 만든 스택이 요청에 없다
    ids = cfn.ids()
    result = site.remove(cfn, mutate=previous_token)
    assert result["failed_step"] == "deployer" and TOOL_NAME in kit.step(result, "deployer")["detail"]
    assert ids["deployer"] not in cfn.names_called("delete") and tool["stack_id"] not in cfn.names_called("delete")
    assert set(cfn.stacks) == {kit.NAMES["deployer"], TOOL_NAME}              # 역할을 지우면 그 스택을 지울 수 없게 된다
    # 다른 방법으로 만든 스택(서비스 역할 없음)이나 다른 역할의 스택은 이 역할을 쓰지 않는다: 배포 스택을 지운다
    for role in (None, kit.SERVICE_ROLE + "-of-another-console"):
        (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
        cfn = deployed()
        cfn.add_tool(role=role)
        result = site.remove(cfn, mutate=previous_token)
        assert result["status"] == "succeeded" and set(cfn.stacks) == {TOOL_NAME}


def test_runner__recreate_group_deployer_is_kept_while_a_tool_stack_carries_a_service_role(site):
    """배포 스택을 지우고 다시 만들면 역할이 바뀐다: 그 역할로 만든 스택이 남아 있으면 하지 않는다."""
    cfn = kit.FakeCfn()
    old, mutate = owned_deployer(cfn)
    old["status"] = "DELETE_FAILED"
    cfn.add_tool()
    result = site.deploy(cfn, mutate=mutate)
    assert result["failed_step"] == "deployer" and TOOL_NAME in kit.step(result, "deployer")["detail"]
    assert cfn.names_called("delete") == [] and site.popen.calls == []
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    old, mutate = owned_deployer(cfn)
    old["status"] = "DELETE_FAILED"
    cfn.add_tool(role=None)                                                   # 서비스 역할이 없는 스택은 세지 않는다
    result = site.deploy(cfn, mutate=mutate)
    assert result["status"] == "succeeded" and cfn.names_called("delete") == [old["stack_id"]]


# ───────────────────────────── 실행 잠금 ─────────────────────────────

def test_runner__second_runner_cannot_take_the_lock(site, capsys):
    holder = os.open(site.state / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)                                        # 다른 작업(또는 그 스크립트)이 잡고 있다
    try:
        with pytest.raises(runner.LockBusy) as caught:
            site.deploy()
        assert 4.9 < sum(site.clock.sleeps) < 5.3                             # 5초까지 다시 시도한다
        result = caught.value.result
        assert result["status"] == "failed" and set(statuses(result).values()) == {"skipped"}
        assert kit.read_result(site.state) == result
        assert site.cfn.calls == [] and site.popen.calls == [] and site.deps["sts"].calls == 0
        # 명령으로 실행하면 종료 코드 3
        (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
        path = kit.write_request(site.state, kit.deploy_request(site.state, site.release))
        code = runner.main(["--request", path], factory=lambda request, cancel: {**kit.deps(), "out": None})
        assert code == 3 == runner.EXIT_LOCK_BUSY
    finally:
        os.close(holder)
    assert site.lock_is_free()
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    assert site.deploy()["status"] == "succeeded"                             # 풀리면 된다


def test_runner__lock_is_taken_before_the_first_step_and_passed_to_every_child(site):
    lock = site.state / "run.lock"
    seen = {"children": []}

    class Sts(kit.FakeSts):
        def get_caller_identity(self):
            seen["held_at_guard"] = not lock_is_free(lock)
            return super().get_caller_identity()

    cfn = kit.FakeCfn()

    class Popen(kit.FakePopen):
        def __call__(self, argv, **kwargs):
            (fd,) = kwargs["pass_fds"]
            seen["children"].append(os.fstat(fd).st_ino == os.stat(lock).st_ino and not lock_is_free(lock))
            return super().__call__(argv, **kwargs)

    result = site.deploy(cfn, sts=Sts(), popen=Popen(cfn))
    assert result["status"] == "succeeded" and seen["held_at_guard"] is True
    assert seen["children"] == [True] * 7                                     # venv, pip, 스크립트 다섯 개
    assert site.lock_is_free()                                                # 끝나면 풀린다


# ───────────────────────────── 진짜 프로세스: SIGKILL, SIGTERM, 시간 초과 ─────────────────────────────

SLEEPER = """#!/usr/bin/env bash
DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
{trap}
sleep {seconds} &
echo "$$ $!" > "$DIR/pids"
wait
"""


def sleeper(seconds, stubborn=False):
    return SLEEPER.format(seconds=seconds, trap="trap '' TERM" if stubborn else ":")


def is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")


def wait_until(condition, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


class Live:
    """가짜 AWS 를 붙인 러너를 진짜 프로세스로 띄운다 (runner_kit.py 를 직접 실행)."""

    def __init__(self, site, **driver_env):
        self.site = site
        kit.fake_venv(site.state)
        self.pids_file = site.state / "work" / kit.DEPLOYMENT_ID / "src" / "ai-agent" / "bootstrap" / "pids"
        self.procs = []
        self.driver_env = driver_env

    def start(self, request=None, **extra):
        request = request or kit.deploy_request(self.site.state, self.site.release)
        path = kit.write_request(self.site.state, request)
        env = kit.driver_env([self.site.bin], **PLANTED, **self.driver_env, **extra)
        proc = _popen(kit.driver_argv(path), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True, start_new_session=True)
        self.procs.append(proc)
        return proc

    def script_pids(self) -> list:
        assert wait_until(self.pids_file.exists), "스크립트가 시작되지 않았다"
        assert wait_until(lambda: len(self.pids_file.read_text().split()) == 2)
        return [int(p) for p in self.pids_file.read_text().split()]

    def cleanup(self):
        pids = [int(p) for p in self.pids_file.read_text().split()] if self.pids_file.exists() else []
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stdout:
                proc.stdout.close()
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        assert wait_until(lambda: not any(is_alive(pid) for pid in pids), 10), "프로세스가 남았다"


@pytest.fixture
def live(tmp_path, monkeypatch, request):
    scripts = {"bootstrap": sleeper(*request.param)} if hasattr(request, "param") else None
    box = Live(Site(tmp_path, monkeypatch, scripts))
    yield box
    box.cleanup()


@pytest.mark.parametrize("live", [(3,)], indirect=True)
def test_runner__sigkill_of_the_runner_leaves_the_lock_held_until_the_script_ends(live):
    site = live.site
    first = live.start()
    script, child = live.script_pids()
    assert not site.lock_is_free()
    os.killpg(first.pid, signal.SIGKILL)                                      # 콘솔 종료가 러너를 죽인 경우
    first.wait()
    assert first.returncode == -signal.SIGKILL
    assert is_alive(script) and is_alive(child)                               # 스크립트는 자기 세션에서 계속 돈다
    assert not site.lock_is_free()                                            # 그래서 잠금도 아직 잡혀 있다
    on_disk = kit.read_result(site.state)                                     # 결과 파일은 "running" 그대로다
    assert on_disk["status"] == "running" and on_disk["ended"] is None
    assert statuses(on_disk)["bootstrap"] == "running" and statuses(on_disk)["gateway"] == "pending"

    # 두 번째 러너는 잠금을 잡지 못하고 3 으로 끝난다. 아무 단계도 시작하지 않는다
    second_request = kit.deploy_request(site.state, site.release)
    second_request["request_id"] = kit.OTHER_REQUEST_ID
    second_request["expect"]["tokens"] = [kit.OTHER_REQUEST_ID]
    second_request["deployer_stack"]["parameters"]["JobToken"] = kit.OTHER_REQUEST_ID
    second_request["paths"]["result"] = str(site.state / "results" / f"{kit.OTHER_REQUEST_ID}.json")
    second = live.start(second_request, RUNNER_KIT_LOCK_WAIT="0.5")
    assert second.wait(timeout=30) == 3
    blocked = kit.read_result(site.state, kit.OTHER_REQUEST_ID)
    assert blocked["status"] == "failed" and set(statuses(blocked).values()) == {"skipped"}
    assert kit.read_result(site.state)["status"] == "running"                 # 첫 작업의 결과는 건드리지 않았다
    assert is_alive(script)                                                   # 스크립트도 건드리지 않았다

    assert wait_until(lambda: not is_alive(script) and not is_alive(child), 15)
    assert wait_until(site.lock_is_free, 5)                                   # 스크립트가 끝나면 커널이 잠금을 푼다
    assert kit.read_result(site.state)["status"] == "running"                 # 여전히 "running": 서버가 '중단됨'으로 읽는다


@pytest.mark.parametrize("live", [(60,)], indirect=True)
def test_runner__sigterm_stops_the_scripts_own_process_group_and_writes_the_result(live):
    site = live.site
    proc = live.start()
    script, child = live.script_pids()
    assert os.getpgid(script) == script != os.getpgid(proc.pid)               # 스크립트는 러너와 다른 프로세스 그룹이다
    assert os.getpgid(child) == script
    os.killpg(proc.pid, signal.SIGTERM)                                       # Jobs.cancel 이 하는 일: 러너의 그룹에 TERM
    output, _ = proc.communicate(timeout=30)
    assert proc.returncode == 143 == runner.EXIT_CANCELLED
    assert wait_until(lambda: not is_alive(script) and not is_alive(child), 5)
    result = kit.read_result(site.state)
    assert result["status"] == "cancelled" and result["failed_step"] == "bootstrap" and result["ended"]
    assert kit.step(result, "bootstrap")["status"] == "failed" and kit.step(result, "bootstrap")["detail"] == "cancelled"
    assert {statuses(result)[k] for k in ("gateway", "harness", "executor", "workflow", "verify")} == {"skipped"}
    assert "취소 요청" in output and "[4/9]" in output
    assert site.lock_is_free()


@pytest.mark.parametrize("live", [(60, True)], indirect=True)
def test_runner__script_that_ignores_sigterm_is_killed_after_the_grace_period(live):
    proc = live.start(RUNNER_KIT_KILL_AFTER="0.5")
    script, child = live.script_pids()
    begun = time.monotonic()
    os.killpg(proc.pid, signal.SIGTERM)
    proc.communicate(timeout=30)
    assert proc.returncode == 143 and time.monotonic() - begun >= 0.5
    assert wait_until(lambda: not is_alive(script) and not is_alive(child), 5)        # KILL 로 끝났다
    assert kit.read_result(live.site.state)["status"] == "cancelled" and live.site.lock_is_free()


@pytest.mark.parametrize("live", [(1,)], indirect=True)
def test_runner__parent_environment_does_not_reach_a_real_script(live):
    """진짜 프로세스로도 본다: 스크립트가 본 환경을 파일로 남기게 하고, 심은 값이 없는지 확인한다."""
    site = live.site
    script = site.release / contract.SCRIPTS["bootstrap"]
    script.write_text('#!/usr/bin/env bash\nDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nenv > "$DIR/seen-env"\n'
                      'echo "$$ $$" > "$DIR/pids"\n', encoding="utf-8")
    proc = live.start()
    proc.communicate(timeout=30)
    seen = (live.pids_file.parent / "seen-env").read_text(encoding="utf-8")
    names = {line.split("=", 1)[0] for line in seen.splitlines() if "=" in line}
    for name, value in PLANTED.items():
        assert value not in seen, name
    assert not {"AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "AWS_SESSION_TOKEN", "MODEL_ID", "HARNESS_NAME",
                "AWS_EC2_METADATA_DISABLED", "PYTHONPATH"} & names
    assert {"AWS_PROFILE", "AWS_REGION", "ENV_NAME", "INFRA_PREFIX", "BUILD_PYTHON", "AI_DEPLOY_REAL_AWS"} <= names
    # LC_CTYPE: 로캘이 없는 환경에서 Python 이 스스로 넣는 값 (PEP 538). 허용 목록에 있는 이름이다
    assert names - {"PWD", "SHLVL", "_", "OLDPWD"} <= expected_env_names("bootstrap") | {"TMPDIR", "LC_CTYPE"}
    assert proc.returncode == 1                                               # 가짜 AWS 에 스택이 없으므로 실패로 끝난다


def test_runner__sigterm_while_waiting_for_cloudformation_cancels(live):
    site = live.site
    proc = live.start(RUNNER_KIT_CFN_BUSY="1", RUNNER_KIT_POLL="0.2")
    assert wait_until(lambda: (site.state / "results" / f"{kit.REQUEST_ID}.json").exists()
                      and statuses(kit.read_result(site.state))["guard"] == "running")
    os.killpg(proc.pid, signal.SIGTERM)
    proc.communicate(timeout=30)
    assert proc.returncode == 143
    result = kit.read_result(site.state)
    assert result["status"] == "cancelled" and result["failed_step"] == "guard"
    assert not (site.state / "work").exists() and site.lock_is_free()


def test_runner__broken_stdout_pipe_is_handled_like_cancel(live):
    site = live.site
    proc = live.start(RUNNER_KIT_CFN_BUSY="1", RUNNER_KIT_POLL="0.2")
    assert proc.stdout.readline().startswith("[1/9]")
    proc.stdout.close()                                                       # 로그를 받던 서버가 사라졌다
    assert proc.wait(timeout=30) == 143
    result = kit.read_result(site.state)
    assert result["status"] == "cancelled" and result["failed_step"] == "guard" and site.lock_is_free()


CHATTY = """#!/usr/bin/env bash
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "$$ $$" > "$DIR/pids"
for i in $(seq 1 1200); do echo "line $i"; sleep 0.05; done
"""


def test_runner__broken_stdout_pipe_while_a_script_is_printing_is_cancel_not_failure(tmp_path, monkeypatch):
    """서버가 사라지면 출력하던 스크립트가 러너보다 먼저 (SIGPIPE 로) 죽는다. 그 실패도 취소로 적는다."""
    box = Live(Site(tmp_path, monkeypatch, {"bootstrap": CHATTY}))
    try:
        proc = box.start()
        (script, _) = box.script_pids()
        proc.stdout.close()                                                   # 로그를 받던 서버가 사라졌다
        assert proc.wait(timeout=30) == 143
        assert wait_until(lambda: not is_alive(script), 5)
        result = kit.read_result(box.site.state)
        assert result["status"] == "cancelled" and result["failed_step"] == "bootstrap" and result["ended"]
        assert kit.step(result, "bootstrap")["status"] == "failed"
        assert statuses(result)["gateway"] == "skipped" and box.site.lock_is_free()
    finally:
        box.cleanup()


def test_runner__failure_of_a_step_after_a_cancel_request_is_recorded_as_cancelled(site):
    cfn = kit.FakeCfn()
    popen = kit.FakePopen(cfn)
    cancel = runner.Cancel()
    popen.codes["bootstrap"] = 1
    popen.script_status["bootstrap"] = None
    popen.hooks["bootstrap"] = lambda env: cancel.set("SIGTERM")              # 스크립트가 도는 동안 취소 요청이 왔고, 스크립트는 스스로 실패했다
    request = kit.deploy_request(site.state, site.release)
    path = kit.write_request(site.state, request)
    result = runner.run(request, path, _cancel=cancel, **kit.deps(cfn, popen=popen, out=io.StringIO()))
    assert result["status"] == "cancelled" and result["failed_step"] == "bootstrap"
    assert kit.step(result, "bootstrap")["detail"] == "exit 1"                # 단계의 사정은 그대로 남는다
    assert popen.scripts() == ["bootstrap"] and kit.read_result(site.state) == result


def test_runner__broken_stdout_before_a_script_means_the_script_is_not_started(site):
    class Out(io.StringIO):
        def write(self, text):
            if text.startswith("[4/9]"):
                raise BrokenPipeError()
            return super().write(text)

    request = kit.deploy_request(site.state, site.release)
    path = kit.write_request(site.state, request)
    deps = kit.deps(out=Out())
    result = runner.run(request, path, **deps)
    assert result["status"] == "cancelled" and result["failed_step"] == "bootstrap"
    assert deps["popen"].scripts() == [] and kit.read_result(site.state) == result


@pytest.mark.parametrize("live", [(60,)], indirect=True)
def test_runner__timeout_stops_the_scripts_own_process_group_and_writes_the_result(live, monkeypatch):
    site = live.site
    cfn = kit.FakeCfn()
    _, mutate = owned_deployer(cfn)                                           # 역할이 이미 있다: 30초 간격 없음
    request = kit.deploy_request(site.state, site.release)
    mutate(request)
    path = kit.write_request(site.state, request)
    pids_file = site.state.resolve() / "work" / kit.DEPLOYMENT_ID / "src" / "ai-agent" / "bootstrap" / "pids"

    def clock():                                                              # 스크립트가 시작되면 시계가 한 시간 넘게 뛴다
        return time.time() + (4000 if pids_file.exists() and len(pids_file.read_text().split()) == 2 else 0)

    out = io.StringIO()
    result = runner.run(request, path, cfn=cfn, sts=kit.FakeSts(), events=kit.FakeEvents(), sfn=kit.FakeSfn(),
                        popen=subprocess.Popen, clock=clock, sleep=time.sleep, out=out)
    script, child = [int(p) for p in pids_file.read_text().split()]
    assert wait_until(lambda: not is_alive(script) and not is_alive(child), 5)
    assert result["status"] == "failed" and result["failed_step"] == "bootstrap"
    assert kit.step(result, "bootstrap")["detail"] == "timeout"
    assert statuses(result)["gateway"] == "skipped" and "시간 초과" in out.getvalue()
    assert kit.read_result(site.state) == result and site.lock_is_free()


# ───────────────────────────── 명령으로 실행 ─────────────────────────────

def main_with(site, request, cfn=None):
    path = kit.write_request(site.state, request)
    box = {}

    def factory(req, cancel):
        box["deps"] = {**kit.deps(cfn), "out": None}
        return box["deps"]

    return runner.main(["--request", path], factory=factory), box


def test_runner__main_exit_codes(site, capsys):
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    code, box = main_with(site, kit.deploy_request(site.state, site.release))
    assert code == 0 == runner.EXIT_OK and kit.read_result(site.state)["status"] == "succeeded"
    assert "[9/9]" in capsys.readouterr().out
    assert {s: signal.getsignal(s) for s in handlers} == handlers             # 신호 처리기를 되돌려 놓는다

    code, _ = main_with(site, kit.deploy_request(site.state, site.release))   # 같은 요청을 다시: 실행하지 않는다
    assert code == 2 and "이미 실행한 요청" in capsys.readouterr().out
    assert kit.read_result(site.state)["status"] == "succeeded"

    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    cfn.add("gateway", role=None)
    code, _ = main_with(site, kit.deploy_request(site.state, site.release), cfn)
    assert code == 1 == runner.EXIT_FAILED and kit.read_result(site.state)["status"] == "failed"


def test_runner__main_rejects_a_bad_request_with_exit_2_and_a_failed_result(site, capsys):
    request = kit.deploy_request(site.state, site.release)
    request["paths"]["work_dir"] = str(site.state)
    request["steps"][0]["env"]["READONLY_USERNAME"] = "$(touch /tmp/x)"
    code, box = main_with(site, request)
    printed = capsys.readouterr().out
    assert code == 2 == runner.EXIT_BAD_REQUEST and "deps" not in box         # AWS 클라이언트를 만들기도 전이다
    assert "요청 파일이 올바르지 않습니다" in printed and "touch" not in printed and str(site.state) not in printed
    result = kit.read_result(site.state)
    assert result["status"] == "failed" and result["steps"] == [] and result["action"] == "deploy"
    assert sorted(p.name for p in site.state.iterdir()) == ["requests", "results"]    # 그 밖에는 아무것도 만들지 않았다

    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    broken = site.state / "requests" / f"{kit.REQUEST_ID}.json"
    broken.write_text("{not json", encoding="utf-8")
    assert runner.main(["--request", str(broken)]) == 2
    assert kit.read_result(site.state)["status"] == "failed"
    stray = site.tmp / "stray.json"                                           # 제자리에 없는 요청: 결과 파일도 쓰지 않는다
    stray.write_text("{}", encoding="utf-8")
    assert runner.main(["--request", str(stray)]) == 2
    assert not (site.tmp / "results").exists()


def test_runner__main_reports_a_start_failure_by_type_only(site, capsys):
    path = kit.write_request(site.state, kit.deploy_request(site.state, site.release))

    def factory(request, cancel):
        raise RuntimeError(f"cannot build clients for {kit.ACCOUNT}")

    assert runner.main(["--request", path], factory=factory) == 1
    printed = capsys.readouterr().out
    assert "RuntimeError" in printed and kit.ACCOUNT not in printed
    assert kit.read_result(site.state)["status"] == "failed"


def test_runner__module_start_builds_no_aws_client():
    """`python -m aideploy.runner` 를 불러오는 것만으로는 boto3 도 aideploy.cfn 도 불러오지 않는다 (main 안에서 만든다)."""
    code = ("import sys; import aideploy.runner as r; "
            "assert 'boto3' not in sys.modules and 'aideploy.cfn' not in sys.modules; "
            "sys.exit(r.main(['--request', sys.argv[1]]))")
    done = _run([sys.executable, "-c", code, "/nonexistent/requests/x.json"], cwd=CONSOLE,
                capture_output=True, text=True, timeout=60,
                env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 2, done.stderr
    usage = _run([sys.executable, "-m", "aideploy.runner"], cwd=CONSOLE, capture_output=True, text=True,
                 timeout=60, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    assert usage.returncode == 2 and "--request" in usage.stderr


def test_runner__ownership_and_status_groups_come_from_the_contract():
    """러너는 소유 판정을 다시 구현하지 않는다: contract.ownership / status_group 만 쓴다."""
    source = (CONSOLE / "aideploy" / "runner.py").read_text(encoding="utf-8")
    assert "contract.ownership(" in source and "contract.owners(" in source and "contract.status_group(" in source
    for literal in ("dbops:managed-by", "dbops:console-env", "ROLLBACK_COMPLETE", "REVIEW_IN_PROGRESS", "_IN_PROGRESS",
                    "CREATE_COMPLETE"):
        assert literal not in source, literal
    # 단계 목록도 contract 가 정한다 (서비스 조사 도구 단계가 있고 없고에 따라 달라진다)
    assert "contract.deploy_steps(" in source and "contract.remove_steps(" in source
    assert "contract.optional_owner(" in source and "appsignals" not in source.replace("<ENV>-appsignals-mcp", "")


# ───────────────────────────── 쓰는 엔진만 ─────────────────────────────

def _engines(engines):
    """요청을 engines 만 쓰는 배포로 바꾼다: 그 엔진의 기반 Export 만 기대한다."""
    def apply(request):
        request["expect"]["engines"] = list(engines)
        wanted = {kit.PREFIX + suffix for suffix in contract.base_export_suffixes(engines)}
        request["expect"]["base_exports"] = {name: value for name, value in request["expect"]["base_exports"].items()
                                             if name in wanted}
    return apply


def test_runner__guard_checks_only_the_base_exports_of_the_engines_in_use(site):
    def fresh():
        for leftover in (site.state / "results").glob("*.json"):
            leftover.unlink()
        return kit.FakeCfn()

    # PostgreSQL 과 MySQL 만 쓴다: SQL Server 의 endpoint Export 는 없어도 된다 (그 엔진이 없는 계정)
    cfn = fresh()
    del cfn.exports_map[f"{kit.PREFIX}-sqlserver-endpoint"]
    assert site.deploy(cfn, mutate=_engines(("postgresql", "mysql")))["status"] == "succeeded"
    # 같은 계정에서 세 엔진을 쓰는 요청은 예전처럼 막힌다
    cfn = fresh()
    del cfn.exports_map[f"{kit.PREFIX}-sqlserver-endpoint"]
    result = site.deploy(cfn)
    assert result["failed_step"] == "guard" and "sqlserver-endpoint" in kit.step(result, "guard")["detail"]
    # 쓰는 엔진의 Export 는 여전히 있어야 한다
    cfn = fresh()
    del cfn.exports_map[f"{kit.PREFIX}-mysql-cluster-endpoint"]
    result = site.deploy(cfn, mutate=_engines(("postgresql", "mysql")))
    assert result["failed_step"] == "guard" and "mysql-cluster-endpoint" in kit.step(result, "guard")["detail"]
    # 게시 방식: 쓰지 않는 엔진의 endpoint 를 다른 스택이 같은 접두사로 내고 있어도 이 배포와 상관없다
    cfn = fresh()
    for name in list(cfn.exports_map):
        if not name.endswith("-sqlserver-endpoint"):
            del cfn.exports_map[name]

    def published_two(request):
        _engines(("postgresql", "mysql"))(request)
        request["expect"]["infra_mode"] = "published"
        request["expect"]["base_exports"] = {}
    assert site.deploy(cfn, mutate=published_two)["status"] == "succeeded"


@pytest.mark.parametrize("bad", [["oracle"], ["mysql", "postgresql"], ["mysql", "mysql"], "mysql", None,
                                 ["postgresql", "mysql", "sqlserver", "valkey"]])
def test_runner__request_with_a_wrong_engine_list_is_refused(site, bad):
    request = kit.deploy_request(site.state, site.release)
    request["expect"]["engines"] = bad
    with pytest.raises(ValueError, match="expect.engines"):
        runner.validate_request(request, kit.write_request(site.state, request))


def test_runner__a_deployment_without_engines_checks_only_the_network_exports(site):
    """진단만 하는 배포 (모니터링하는 DB 를 조사, 에이전트 계정 없음): 엔진 목록이 비어 있다. 실환경에서 이 요청이
    "expect.engines" 로 거부됐다 (2026-12-03). 빈 목록은 "세 엔진" 이 아니다: 엔진의 endpoint Export 를 보지 않는다."""
    request = kit.deploy_request(site.state, site.release)
    request["expect"]["engines"] = []
    runner.validate_request(request, kit.write_request(site.state, request))

    def nothing(request):
        _engines(())(request)
        request["expect"]["infra_mode"] = "published"
        request["expect"]["base_exports"] = {}
    # 게시 방식: 다른 스택이 같은 접두사로 엔진의 endpoint 를 내고 있어도 이 배포와 상관없다
    cfn = kit.FakeCfn()
    for name in list(cfn.exports_map):
        if name.endswith(("-VpcId", "-PrivateSubnets")):
            del cfn.exports_map[name]
    assert site.deploy(cfn, mutate=nothing)["status"] == "succeeded"
    # 기존 Export 방식: 네트워크 Export 둘만 있으면 된다
    for leftover in (site.state / "results").glob("*.json"):
        leftover.unlink()
    cfn = kit.FakeCfn()
    for name in list(cfn.exports_map):
        if name.endswith("-endpoint"):
            del cfn.exports_map[name]
    assert site.deploy(cfn, mutate=_engines(()))["status"] == "succeeded"


def test_runner__request_without_an_engine_list_means_all_three(site):
    """엔진을 고르기 전의 요청 모양 (expect.engines 없음): 세 엔진의 Export 다섯 개를 기대한다."""
    request = kit.deploy_request(site.state, site.release)
    assert "engines" not in request["expect"]
    runner.validate_request(request, kit.write_request(site.state, request))
    for engines in (["mysql"], ["postgresql", "sqlserver"], list(contract.ENGINES)):
        request = kit.deploy_request(site.state, site.release)
        request["expect"]["engines"] = engines
        runner.validate_request(request, kit.write_request(site.state, request))


def test_runner__removal_reports_accounts_only_for_the_engines_the_base_stack_enabled(site):
    cfn = deployed()
    parameters = cfn.stacks[kit.NAMES["bootstrap"]]["parameters"]
    parameters.update(EnablePostgreSQL="false", EnableMySQL="true", EnableSQLServer="false")
    result = site.remove(cfn, mutate=previous_token)
    assert result["status"] == "succeeded", result["summary"]
    assert [(row["engine"], row["users"]) for row in result["retained"]["db_users"]] == \
        [("mysql", [parameters["ReadonlyUsername"], parameters["ActionUsername"]])]


# ───────────────────────────── 끝까지 성공하지 못한 배포가 남긴 계정 시크릿 ─────────────────────────────
# 실환경(2026-12-04): 더 고른 DB 의 마스터 시크릿이 틀려 첫 배포가 실패한 뒤 그대로 제거하면, 부트스트랩 Lambda 가 만든
# 계정 시크릿 4개가 남았다 (기반 스택은 되돌려져서 그 DB 들을 모른다).

def _secret(name, env=kit.ENV, target=None):
    target = name.split("/")[2] if target is None else target
    return {"Name": name, "Tags": [{"Key": "dbops:env", "Value": env}, {"Key": "dbops:target", "Value": target}]}


def test_runner__removal_deletes_the_account_secrets_the_base_stack_does_not_know(site):
    ours = [f"{kit.ENV}/db/shop-pg17/readonly", f"{kit.ENV}/db/shop-pg17/action", f"{kit.ENV}/db/shop-mysql/action"]
    others = [
        _secret(f"{kit.ENV}/db/shop-pg17/owner"),                                  # 역할 이름이 다르다
        _secret(f"{kit.ENV}/db/shop-pg17/action/old"),                             # 이름이 더 길다
        _secret(f"{kit.ENV}/db/other-db/action", env="another-env"),               # 다른 환경의 태그
        _secret(f"{kit.ENV}/db/renamed-db/action", target="shop-pg17"),            # 태그의 DB 가 이름과 다르다
        {"Name": f"{kit.ENV}/db/untagged/readonly"},                               # 태그가 없다 (사람이 만든 것)
        _secret(f"{kit.ENV}2/db/shop-pg17/action", env=f"{kit.ENV}2"),             # 이름이 비슷한 다른 환경
    ]
    secrets = kit.FakeSecrets([*(_secret(name) for name in ours), *others], page=2)
    cfn = deployed()
    result = site.remove(cfn, mutate=previous_token, secrets=secrets)
    assert result["status"] == "succeeded", result["summary"]
    assert secrets.deleted == sorted(ours)
    assert [item["Name"] for item in secrets.items] == [item["Name"] for item in others]
    # 기반 스택을 지운 뒤에 본다 (스택을 지울 때 부트스트랩 Lambda 가 자기가 아는 것을 먼저 지운다)
    assert all(call[1]["Filters"] == [{"Key": "name", "Values": [f"{kit.ENV}/db/"]}]
               for call in secrets.calls if call[0] == "list")
    assert kit.NAMES["bootstrap"] not in cfn.stacks
    for name in ours:
        assert f"남아 있던 계정 시크릿을 지웠습니다: {name}" in site.output
    assert result["retained"]["notes"] == list(runner.RETAINED_NOTES)             # 남는 것이 늘지 않았다


def test_runner__removal_looks_for_left_secrets_even_when_the_base_stack_is_already_gone(site):
    """첫 배포가 실패해 기반 스택이 되돌려져 없어진 뒤의 제거: 지울 스택은 없어도 시크릿은 남아 있다."""
    name = f"{kit.ENV}/db/shop-pg17/action"
    cfn = kit.FakeCfn()
    cfn.add("deployer", token=kit.OTHER_REQUEST_ID)

    def mutate(request):
        previous_token(request)
        request["expect"]["stack_ids"]["deployer"] = cfn.ids()["deployer"]
        request["expect"]["started"] = ["deployer"]

    secrets = kit.FakeSecrets([_secret(name)])
    result = site.remove(cfn, mutate=mutate, secrets=secrets)
    assert result["status"] == "succeeded", result["summary"]
    assert secrets.deleted == [name]
    assert statuses(result)["bootstrap"] == "succeeded" and statuses(result)["gateway"] == "skipped"
    # 남은 것이 없으면 그 단계는 전처럼 건너뛴 것으로 남는다
    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    cfn = kit.FakeCfn()
    secrets = kit.FakeSecrets([])
    result = site.remove(cfn, secrets=secrets)
    assert result["status"] == "succeeded" and statuses(result)["bootstrap"] == "skipped" and secrets.deleted == []


def test_runner__a_secret_that_cannot_be_listed_or_deleted_is_reported_and_does_not_fail_the_removal(site):
    kept, gone = f"{kit.ENV}/db/shop-pg17/action", f"{kit.ENV}/db/shop-pg17/readonly"
    secrets = kit.FakeSecrets([_secret(kept), _secret(gone)], delete_errors={
        kept: kit.FakeError("DeleteSecret", "AccessDeniedException"),
        gone: kit.FakeError("DeleteSecret", "ResourceNotFoundException")})         # Lambda 가 방금 지운 것: 문제가 아니다
    result = site.remove(deployed(), mutate=previous_token, secrets=secrets)
    assert result["status"] == "succeeded", result["summary"]
    assert result["retained"]["notes"] == [*runner.RETAINED_NOTES, f"지우지 못한 계정 시크릿이 있습니다. 직접 지우세요: {kept}"]
    assert kit.ACCOUNT not in site.output and "DeleteSecret: AccessDeniedException" in site.output

    (site.state / "results" / f"{kit.REQUEST_ID}.json").unlink()
    secrets = kit.FakeSecrets([_secret(kept)], list_error=kit.FakeError("ListSecrets", "AccessDeniedException"))
    result = site.remove(deployed(), mutate=previous_token, secrets=secrets)
    assert result["status"] == "succeeded", result["summary"]
    note = result["retained"]["notes"][-1]
    assert "확인하지 못했습니다 (ListSecrets: AccessDeniedException)" in note and f"{kit.ENV}/db/ 로 시작하는" in note
    assert secrets.deleted == [] and kit.ACCOUNT not in note and kit.ACCOUNT not in site.output


def test_runner__secrets_stay_when_the_base_stack_could_not_be_deleted(site):
    """기반 스택이 남아 있는 동안에는 그 스택의 계정 시크릿을 지우지 않는다 (다시 배포하면 그대로 쓴다)."""
    name = f"{kit.ENV}/db/shop-pg17/action"
    secrets = kit.FakeSecrets([_secret(name)])
    cfn = deployed()
    cfn.stacks[kit.NAMES["bootstrap"]]["status"] = "UPDATE_ROLLBACK_FAILED"       # 사람이 먼저 복구해야 하는 상태
    result = site.remove(cfn, mutate=previous_token, secrets=secrets)
    assert result["status"] == "failed" and secrets.calls == []
    assert kit.NAMES["bootstrap"] in cfn.stacks


def test_runner__the_real_clients_include_secrets_manager(monkeypatch):
    made = []

    class Session:
        def __init__(self, **kwargs):
            pass

        def client(self, name):
            made.append(name)
            return object()

    import boto3
    monkeypatch.setattr(boto3.session, "Session", Session)
    deps = runner.default_deps({"region": "ap-northeast-2", "aws": {"mode": "web", "profile": contract.WEB_PROFILE}})
    assert "secretsmanager" in made and deps["secrets"] is not None


# ───────────────────────────── 되돌리기가 시작되면 원인을 바로 알린다 ─────────────────────────────
# 실환경(2026-12-04): 첫 배포에서 계정 만들기가 5분 만에 실패했는데 화면에는 25분 43초 뒤에야 실패가 나왔다
# (스크립트가 되돌리기를 기다리고, 되돌리기는 VPC 안의 Lambda 를 지우는 데 20분쯤 걸린다).

class _SlowProc:
    """끝나기 전에 몇 번 "아직 도는 중" 이라고 답하는 프로세스. 답할 때마다 가짜 시계를 민다."""

    pid = None

    def __init__(self, code, clock, ticks, on_tick=None, step=20.0):
        self.code, self.clock, self.ticks, self.on_tick, self.step = code, clock, ticks, on_tick, step

    def wait(self, timeout=None):
        if self.ticks <= 0:
            return self.code
        self.ticks -= 1
        self.clock.now += self.step
        if self.on_tick:
            self.on_tick(self.ticks)
        raise subprocess.TimeoutExpired("bash", timeout)

    def poll(self):
        return None if self.ticks > 0 else self.code


def _slow_bootstrap(site, cfn, *, code, ticks, on_tick=None, final=None):
    """bootstrap 스크립트만 느리게 도는 Popen. 스크립트가 끝날 때 스택 상태를 final 로 둔다."""
    clock = kit.FakeClock()
    inner = kit.FakePopen(cfn, clock)
    inner.codes["bootstrap"] = code
    if final:
        inner.script_status["bootstrap"] = final

    def popen(argv, **kwargs):
        proc = inner(argv, **kwargs)
        if inner.calls[-1].get("key") != "bootstrap":
            return proc
        return _SlowProc(proc.code, clock, ticks, on_tick)

    popen.calls = inner.calls
    return clock, popen


def test_runner__the_cause_is_told_as_soon_as_the_stack_starts_rolling_back(site):
    cfn = kit.FakeCfn()
    name = kit.NAMES["bootstrap"]
    seen = []

    def on_tick(left):
        if left == 6:                              # 스크립트가 스택을 만들기 시작했다
            cfn.add("bootstrap", "CREATE_IN_PROGRESS")
        if left == 4:                              # 계정 만들기가 실패했다: 되돌리기 시작
            cfn.stacks[name]["status"] = "ROLLBACK_IN_PROGRESS"
            cfn.events[cfn.stacks[name]["stack_id"]] = [
                {"logical_id": "DbAccounts", "type": "Custom::DbAgentAccounts", "status": "CREATE_FAILED",
                 "reason": "RuntimeError: shop-pg17: OperationalError: password authentication failed"}]
        result = kit.read_result(site.state)
        seen.append((left, kit.step(result, "bootstrap")["status"], kit.step(result, "bootstrap")["detail"],
                     len(kit.step(result, "bootstrap")["events"])))

    clock, popen = _slow_bootstrap(site, cfn, code=1, ticks=8, on_tick=on_tick, final="ROLLBACK_COMPLETE")
    result = site.deploy(cfn, clock=clock, popen=popen)
    # 되돌리기가 시작된 뒤 첫 확인(30초 간격)에서 알린다: 단계는 아직 도는 중이고, 원인이 결과 파일에 이미 있다
    told = [row for row in seen if row[2]]
    assert told and told[0][1] == "running" and "되돌리는 중입니다 (ROLLBACK_IN_PROGRESS)" in told[0][2] and told[0][3] == 1
    assert told[0][0] >= 2                                                    # 스크립트가 끝나기 전이다
    assert site.output.count("CloudFormation 이 되돌리는 중입니다") == 1          # 한 번만 알린다
    assert "실패 이벤트: DbAccounts (Custom::DbAgentAccounts) CREATE_FAILED" in site.output
    # 스크립트가 끝난 뒤의 결과는 전과 같다
    step = kit.step(result, "bootstrap")
    assert result["status"] == "failed" and result["failed_step"] == "bootstrap" and step["detail"] == "exit 1"
    assert [event["logical_id"] for event in step["events"]] == ["DbAccounts"]


def test_runner__a_script_that_runs_long_without_a_rollback_changes_nothing(site):
    cfn = kit.FakeCfn()
    clock, popen = _slow_bootstrap(site, cfn, code=0, ticks=8)
    result = site.deploy(cfn, clock=clock, popen=popen)
    assert result["status"] == "succeeded", result["summary"]
    assert "되돌리는 중" not in site.output and kit.step(result, "bootstrap")["detail"] == ""
    # 살피는 호출은 읽기뿐이다
    assert not [call for call in cfn.calls if call[0] in ("delete", "set_parameter") and kit.NAMES["bootstrap"] in str(call)]


def test_runner__a_failing_status_check_does_not_stop_the_script(site):
    cfn = kit.FakeCfn()
    state = {"script": False}

    def on_tick(left):
        state["script"] = True

    def on_describe(ref):
        if state["script"] and ref == kit.NAMES["bootstrap"]:
            state["script"] = False                                              # 스크립트가 도는 동안의 확인만 실패한다
            raise kit.FakeError("DescribeStacks", "Throttling")

    cfn.on_describe = on_describe
    clock, popen = _slow_bootstrap(site, cfn, code=0, ticks=4, on_tick=on_tick)
    result = site.deploy(cfn, clock=clock, popen=popen)
    assert result["status"] == "succeeded", result["summary"]
    assert "스택 상태를 살피지 못했습니다: DescribeStacks: Throttling" in site.output and kit.ACCOUNT not in site.output


def test_runner__the_cleanup_after_an_update_rollback_is_recognised_and_a_timeout_keeps_the_cause(site, monkeypatch):
    """검토에서 나온 것 (2026-12-04). 기반 스택은 Lambda 없이 만든 뒤 업데이트로 계정 생성을 더한다: 첫 배포의 실패는
    업데이트의 되돌리기이고, 20분은 UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS 로 보낸다. 그 사이에 단계 시간이 다
    가도 먼저 적어 둔 원인은 남는다."""
    monkeypatch.setattr(runner, "stop_process_group", lambda proc: None)             # 가짜 프로세스에는 신호를 보낼 수 없다
    cfn = kit.FakeCfn()
    name = kit.NAMES["bootstrap"]

    def on_tick(left):
        if left == 495:
            cfn.add("bootstrap", "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS")      # 몇 초짜리 UPDATE_ROLLBACK_IN_PROGRESS 는 못 봤다
            cfn.events[cfn.stacks[name]["stack_id"]] = [
                {"logical_id": "DbAccounts", "type": "Custom::DbAgentAccounts", "status": "CREATE_FAILED",
                 "reason": "RuntimeError: shop-pg17: OperationalError: password authentication failed"}]

    clock, popen = _slow_bootstrap(site, cfn, code=1, ticks=500, on_tick=on_tick)          # 스크립트가 끝나기 전에 단계 시간이 다 간다
    result = site.deploy(cfn, clock=clock, popen=popen)
    step = kit.step(result, "bootstrap")
    assert result["status"] == "failed" and result["failed_step"] == "bootstrap"
    assert "되돌리는 중입니다 (UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS)" in site.output
    assert step["detail"].startswith("timeout — 스택이 실패해 CloudFormation 이 되돌리는 중입니다")
    assert [event["logical_id"] for event in step["events"]] == ["DbAccounts"]
