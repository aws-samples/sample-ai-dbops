"""
AI 스택 배포 러너(aideploy/runner.py, workspace.py, 두 shim) 시험의 공통 도구.

실제 AWS, 실제 aws CLI, 실제 venv 는 쓰지 않는다. 계정 ID 는 자리표시자이고 ARN 은 실행 시점에 조각을 이어 만든다.
릴리스 트리, 상태 디렉터리, 가짜 aws, 가짜 빌드 인터프리터는 모두 시험의 임시 디렉터리에 만든다.

이 파일을 직접 실행하면 (python runner_kit.py --request <파일>) 가짜 AWS 를 붙인 러너 프로세스가 된다:
실제 프로세스가 필요한 시험(실행 잠금, SIGKILL, SIGTERM)이 쓴다.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parents[1]
REPO = CONSOLE.parents[1]
if str(CONSOLE) not in sys.path:
    sys.path.insert(0, str(CONSOLE))

from aideploy import contract, workspace  # noqa: E402

ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
ENV = "example-env"
PREFIX = "example-db"
REQUEST_ID = "0123456789abcdef0123456789abcdef"
OTHER_REQUEST_ID = "fedcba9876543210fedcba9876543210"
DEPLOYMENT_ID = "20261118T031500Z-1a2b3c"
ROLE_NAME = f"{ENV}-console-web"
ARN = ":".join(["arn", "aws"])
TOOL = contract.APPSIGNALS_KEY          # 서비스 조사 도구 스택 (선택): 요청에 그 단계가 있을 때만 러너가 다룬다
NAMES = {key: contract.stack_name(ENV, key) for key in contract.TRACKED_KEYS}
STACK_NAMES = [NAMES[key] for key in contract.STACK_KEYS]
KEY_OF_SCRIPT = {script: key for key, script in contract.SCRIPTS.items()}


def arn(service: str, resource: str, region: str = REGION, account: str = ACCOUNT) -> str:
    return f"{ARN}:{service}:{region}:{account}:{resource}"


def stack_id(name: str, n: int = 1) -> str:
    return arn("cloudformation", f"stack/{name}/00000000-0000-4000-8000-{n:012x}")


SERVICE_ROLE = arn("iam", f"role/{ENV}-ai-deployer-StackOperationRole-EXAMPLE", region="")
CALLER_ARN = arn("sts", f"assumed-role/{ROLE_NAME}/i-0example", region="")
SECRET_ARN = arn("secretsmanager", "secret:rds!cluster-0a1b2c3d-example-AbCdEf")      # RDS 가 관리하는 시크릿 모양
STATE_MACHINE = arn("states", f"stateMachine:{ENV}-incident")
BASE_EXPORTS = {
    f"{PREFIX}-VpcId": "vpc-0a1b2c3d4e5f60718",
    f"{PREFIX}-PrivateSubnets": "subnet-0aaa0aaa0aaa0aaa0,subnet-0bbb0bbb0bbb0bbb0",
    f"{PREFIX}-postgresql-cluster-endpoint": "example-db-postgresql.cluster-x.example.internal",
    f"{PREFIX}-mysql-cluster-endpoint": "example-db-mysql.cluster-x.example.internal",
    f"{PREFIX}-sqlserver-endpoint": "example-db-sqlserver.x.example.internal",
}
VERIFY_EXPORTS = [ENV + suffix for suffix in contract.VERIFY_EXPORT_SUFFIXES]
DEPLOYER_TAGS = {**contract.FIXED_TAGS, contract.TAG_MANAGED_BY: contract.MANAGED_BY, contract.TAG_CONSOLE_ENV: ENV,
                 contract.TAG_DEPLOYMENT_ID: DEPLOYMENT_ID}

STEP_ENV = {
    "bootstrap": {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "VPC_CIDR": "100.64.0.0/16",
                  "POSTGRESQL_MASTER_SECRET_ARN": SECRET_ARN, "MYSQL_MASTER_SECRET_ARN": SECRET_ARN,
                  "SQLSERVER_MASTER_SECRET_ARN": SECRET_ARN, "READONLY_USERNAME": "example_env_ro",
                  "ACTION_USERNAME": "example_env_act", "RUN_VERSION": "1", "MASTER_USERNAME": ""},
    "gateway": {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX},
    "harness": {"ENV_NAME": ENV, "HARNESS_NAME": "example_env_harness"},
    "executor": {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX},
    "workflow": {"ENV_NAME": ENV, "ALARM_TRIGGER_STATE": "DISABLED",
                 "ALLOWED_APPROVER_PREFIXES": arn("sts", "assumed-role/example-approver/", region=""),
                 "AMP_LABEL_MODE": "auto", "REDIS_JOB": "redis", "COGNITO_USER_POOL_ID": f"{REGION}_EXAMPLE",
                 "COGNITO_CLIENT_ID": "exampleclientid", "COGNITO_APPROVER_GROUP": "dbops-approver",
                 "NOTIFY_EMAIL": ""},
}
APP_ENVIRONMENT = "eks:example-eks/shop"
APP_SERVICES = ["shop-web", "shop-api"]
STEP_ENV[TOOL] = {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "APP_SIGNALS_ENVIRONMENT": APP_ENVIRONMENT,
                  "APP_SIGNALS_SERVICES": ",".join(APP_SERVICES)}
STEP_TIMEOUTS = {"bootstrap": 1800, "gateway": 1500, "harness": 900, "executor": 1200, "workflow": 1500, TOOL: 1800}
REMOVE_TIMEOUTS = {"workflow": 1200, "executor": 1500, "harness": 900, "gateway": 1800, "bootstrap": 2700,
                   "deployer": 600, TOOL: 1200}


# ───────────────────────────── 디렉터리 ─────────────────────────────

DEFAULT_SCRIPT = "#!/usr/bin/env bash\nset -euo pipefail\necho \"fake $(basename \"$(dirname \"$0\")\")\"\n"


def make_release(root: Path, scripts: dict | None = None) -> Path:
    """가짜 릴리스 트리: 복사 대상 디렉터리·파일, 건너뛸 디렉터리, 밖을 가리키는 링크, 배포 스택 템플릿."""
    root = Path(root)
    for rel in contract.COPY_DIRS:
        base = root / rel
        (base / "src").mkdir(parents=True)
        (base / "template.yaml").write_text(f"# {rel}\nResources: {{}}\n", encoding="utf-8")
        (base / "src" / "module.py").write_text(f"NAME = '{rel}'\n", encoding="utf-8")
        for skipped in contract.COPY_SKIP_DIRS:
            (base / skipped).mkdir()
            (base / skipped / "left-out.txt").write_text("must not be copied\n", encoding="utf-8")
    for key, rel in contract.SCRIPTS.items():
        path = root / rel
        path.write_text((scripts or {}).get(key, DEFAULT_SCRIPT), encoding="utf-8")
        path.chmod(0o755)
    (root / "ai-agent" / "deploy-common.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "custom-metrics").mkdir()
    (root / "custom-metrics" / "monitoring-config.yaml").write_text("targets: []\n", encoding="utf-8")
    (root / "custom-metrics" / "not-copied.yaml").write_text("x: 1\n", encoding="utf-8")
    template = root / "ai-agent" / "console" / "aideploy" / "deployer-stack.yaml"
    template.parent.mkdir(parents=True)
    template.write_text("Resources: {}\n", encoding="utf-8")
    outside = root.parent / "outside-of-release.txt"
    outside.write_text("outside\n", encoding="utf-8")
    os.symlink(outside, root / "ai-agent" / "tools" / "link-to-outside.txt")
    os.symlink(root.parent, root / "ai-agent" / "tools" / "link-dir")
    return root


def make_state(root: Path) -> Path:
    state = Path(root)
    (state / "requests").mkdir(parents=True, mode=0o700)
    return state


def fake_bin(root: Path, log: Path | None = None) -> Path:
    """가짜 aws 가 든 디렉터리 (PATH 에 넣는다). 받은 인자를 log 에 한 줄씩(JSON) 적는다."""
    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True)
    aws = directory / "aws"
    log_line = f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n" if log else ""
    aws.write_text(f"#!{sys.executable}\nimport json, sys\n{log_line}print('fake-aws ' + ' '.join(sys.argv[1:]))\n",
                   encoding="utf-8")
    aws.chmod(0o755)
    return directory


def fake_venv(state: Path, python: str = sys.executable) -> Path:
    """이미 완성된 빌드 venv 처럼 보이는 디렉터리 (실제 venv 를 만들지 않는다)."""
    venv = Path(state) / "venv" / workspace.venv_key(python)
    (venv / "bin").mkdir(parents=True)
    for name in ("python", "python3"):
        os.symlink(python, venv / "bin" / name)
    (venv / workspace.COMPLETE_MARK).write_text("fake\n", encoding="utf-8")
    return venv


def tree(root: Path) -> dict:
    """디렉터리의 지문: 상대 경로 → (종류, 내용 또는 링크 대상). 바뀌지 않았는지 비교하는 데 쓴다."""
    out = {}
    root = Path(root)
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(current, name)
            rel = path.relative_to(root).as_posix()
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                out[rel] = ("link", os.readlink(path))
            elif stat.S_ISDIR(mode):
                out[rel] = ("dir", "")
            else:
                out[rel] = ("file", path.read_bytes())
    return out


# ───────────────────────────── 요청 ─────────────────────────────

def base_request(state: Path, release: Path, action: str) -> dict:
    state, release = Path(state), Path(release)
    return {
        "schema": 1, "request_id": REQUEST_ID, "action": action, "deployment_id": DEPLOYMENT_ID,
        "requested_by": "cognito:operator@example.com#0a1b2c3d", "requested_at": "2026-11-18T03:15:00Z",
        "plan_digest": "9f2c0a", "env_name": ENV, "region": REGION, "infra_prefix": PREFIX,
        "expect": {"account_id": ACCOUNT, "role_name": ROLE_NAME, "infra_mode": "existing",
                   "base_exports": dict(BASE_EXPORTS),
                   "stack_ids": {key: None for key in contract.MANAGED_KEYS}, "started": [],
                   "tokens": [REQUEST_ID]},
        "aws": {"mode": "web", "profile": contract.WEB_PROFILE},
        "paths": {"release_root": str(release), "work_dir": str(state / "work" / DEPLOYMENT_ID),
                  "venv_root": str(state / "venv"), "pip_cache": str(state / "pip-cache"),
                  "result": str(state / "results" / f"{REQUEST_ID}.json"), "lock": str(state / "run.lock")},
    }


def deploy_request(state: Path, release: Path, optional: str | None = None) -> dict:
    """배포 요청. optional: 서비스 조사 도구 단계 — None (없음) | "deploy" (workflow 앞에서 배포) | "remove" (뒤에서 삭제)."""
    request = base_request(state, release, "deploy")
    request["deployer_stack"] = {
        "name": NAMES["deployer"], "template": "ai-agent/console/aideploy/deployer-stack.yaml",
        "parameters": {"EnvName": ENV, "DeploymentId": DEPLOYMENT_ID, "JobToken": REQUEST_ID, "InfraPrefix": PREFIX,
                       "PublishInfraExports": "false", "VpcId": "", "PrivateSubnetIds": "", "PostgreSQLEndpoint": "",
                       "MySQLEndpoint": "", "SQLServerEndpoint": ""},
        "tags": dict(DEPLOYER_TAGS)}
    request["steps"] = [{"id": key, "title": contract.STEP_TITLES[key], "stack": NAMES[key],
                         "script": contract.SCRIPTS[key], "timeout_s": STEP_TIMEOUTS[key],
                         "env": dict(STEP_ENV[key])} for key in contract.deploy_steps(optional)[3:-1]]
    if optional:
        tool = step(request, TOOL)
        tool["mode"] = optional
        if optional == "deploy":          # 워크플로는 도구와 같은 환경을 받는다 (분기가 붙는다)
            step(request, "workflow")["env"]["APP_SIGNALS_ENVIRONMENT"] = APP_ENVIRONMENT
        else:                             # 지우기만 한다: 공통 변수 말고는 넘기지 않는다
            tool.update(env={"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}, timeout_s=REMOVE_TIMEOUTS[TOOL])
    request["verify"] = {"exports": list(VERIFY_EXPORTS)}
    return request


def knows_tool(request: dict, cfn: "FakeCfn") -> dict:
    """요청의 기록(expect)이 지금 있는 서비스 조사 도구 스택을 가리키게 한다 (이 콘솔이 만든 스택)."""
    request["expect"]["stack_ids"][TOOL] = cfn.stacks[NAMES[TOOL]]["stack_id"]
    if TOOL not in request["expect"]["started"]:
        request["expect"]["started"].append(TOOL)
    return request


def remove_request(state: Path, release: Path, cfn: "FakeCfn | None" = None, optional: bool = False) -> dict:
    """제거 요청. cfn 을 주면 그 안의 스택 id 를 기록된 id 로 쓴다 (이 콘솔이 배포한 상태).
    optional: 서비스 조사 도구 스택을 맨 먼저 지우는 요청 (그 스택이 이 콘솔의 것일 때 서버가 만드는 모양)."""
    request = base_request(state, release, "remove")
    ids = {key: ((cfn.stacks.get(NAMES[key]) or {}).get("stack_id") if cfn else None) for key in contract.MANAGED_KEYS}
    request["expect"].update(stack_ids=dict(ids), started=[key for key in contract.MANAGED_KEYS if ids[key]],
                             role_arn=SERVICE_ROLE, alarm_rule=f"{ENV}-alarm-to-incident",
                             state_machine_arn=STATE_MACHINE)
    request["stacks"] = [{"key": key, "name": NAMES[key], "stack_id": ids[key], "timeout_s": REMOVE_TIMEOUTS[key]}
                         for key in contract.REMOVE_STEPS[2:8]]
    if optional:
        tool_id = (cfn.stacks.get(NAMES[TOOL]) or {}).get("stack_id") if cfn else None
        request["stacks"].insert(0, {"key": TOOL, "name": NAMES[TOOL], "stack_id": tool_id,
                                     "timeout_s": REMOVE_TIMEOUTS[TOOL]})
        if tool_id:
            request["expect"]["stack_ids"][TOOL] = tool_id
            request["expect"]["started"].append(TOOL)
    return request


def write_request(state: Path, request: dict) -> str:
    path = Path(state) / "requests" / f"{request['request_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    return str(path)


def read_result(state: Path, request_id: str = REQUEST_ID) -> dict:
    return json.loads((Path(state) / "results" / f"{request_id}.json").read_text(encoding="utf-8"))


def step(result: dict, step_id: str) -> dict:
    return next(s for s in result["steps"] if s["id"] == step_id)


# ───────────────────────────── 가짜 AWS ─────────────────────────────

class FakeError(Exception):
    """botocore ClientError 와 같은 모양. 문장에는 계정 ID 와 ARN 이 들어 있다 (출력에 나오면 안 된다)."""

    def __init__(self, operation: str, code: str):
        super().__init__(f"An error occurred ({code}) when calling {operation}: user {CALLER_ARN} in {ACCOUNT}")
        self.operation_name = operation
        self.response = {"Error": {"Code": code, "Message": str(self)}}


class CfnTimeout(Exception):
    pass


class FakeCfn:
    """aideploy.cfn.Cfn 의 대역 (SPEC 13.9 의 메서드). 스택은 이름으로 들고, 지운 스택은 id 로 남긴다."""

    def __init__(self):
        self.stacks = {}            # 이름 → StackInfo
        self.gone = {}              # 스택 id → 마지막 StackInfo (DELETE_COMPLETE)
        self.calls = []             # (메서드, 인자…)
        self.exports_map = {name: {"value": value, "stack_id": stack_id("base-infra", 99)}
                            for name, value in BASE_EXPORTS.items()}
        self.importers_map = {}
        self.resources = {}         # 스택 id → {논리 id: 물리 id}
        self.events = {}            # 스택 id → 실패 이벤트
        self.delete_fails = set()   # 삭제가 DELETE_FAILED 로 끝나는 스택 이름
        self.wait_raises = {}       # 스택 id → 예외
        self.on_describe = None     # describe 때마다 부르는 함수 (상태를 바꿔 끼우는 데 쓴다)
        self.counter = 0

    # ── 시험이 상태를 준비하는 데 쓰는 것 ──
    def add(self, key: str, status: str = "CREATE_COMPLETE", *, role=SERVICE_ROLE, parameters=None, outputs=None,
            tags=None, token: str = REQUEST_ID) -> dict:
        name = NAMES.get(key, key)
        self.counter += 1
        info = {"name": name, "stack_id": stack_id(name, self.counter), "status": status, "role_arn": role,
                "created": "2026-11-18T03:16:10Z", "updated": None, "parameters": dict(parameters or {}),
                "outputs": dict(outputs or {}), "tags": dict(tags or {"Project": "ai-dbops-workshop"})}
        if key == contract.DEPLOYER_KEY:
            info["role_arn"] = None
            info["tags"] = dict(tags or DEPLOYER_TAGS)
            info["parameters"].setdefault(contract.PARAM_JOB_TOKEN, token)
            info["outputs"].setdefault(contract.OUT_ROLE_ARN, SERVICE_ROLE)
        self.stacks[name] = info
        return info

    def add_all(self, token: str = REQUEST_ID) -> None:
        self.add("deployer", token=token)
        for key in contract.STACK_KEYS:
            self.add(key)
        boot = self.stacks[NAMES["bootstrap"]]
        boot["parameters"].update(ReadonlyUsername="example_env_ro", ActionUsername="example_env_act")
        boot["outputs"].update(ArtifactsBucket=f"{ENV}-bootstrap-artifactsbucket-abc", BootstrapResult="ok=3 warnings=0")
        self.resources[boot["stack_id"]] = {"ArtifactsBucket": f"{ENV}-bootstrap-artifactsbucket-abc"}
        for name in VERIFY_EXPORTS:
            self.exports_map[name] = {"value": "x", "stack_id": boot["stack_id"]}

    def add_tool(self, status: str = "CREATE_COMPLETE", *, role=SERVICE_ROLE) -> dict:
        """서비스 조사 도구 스택. role=None 이면 다른 방법(워크스테이션)으로 만든 스택이다."""
        return self.add(TOOL, status, role=role, parameters={
            "EnvName": ENV, "EnableGatewayTarget": "true", "AllowedEnvironments": APP_ENVIRONMENT})

    def ids(self) -> dict:
        return {key: (self.stacks.get(NAMES[key]) or {}).get("stack_id") for key in contract.MANAGED_KEYS}

    def names_called(self, method: str) -> list:
        return [call[1] for call in self.calls if call[0] == method]

    def _by_id(self, ref: str):
        return next((info for info in self.stacks.values() if info["stack_id"] == ref), None)

    # ── Cfn 인터페이스 ──
    def describe(self, name_or_id: str):
        self.calls.append(("describe", name_or_id))
        if self.on_describe:
            self.on_describe(name_or_id)
        if name_or_id.startswith(ARN):
            info = self._by_id(name_or_id) or self.gone.get(name_or_id)
        else:
            info = self.stacks.get(name_or_id)
        return copy.deepcopy(info)

    def exports(self) -> dict:
        self.calls.append(("exports",))
        return copy.deepcopy(self.exports_map)

    def importers(self, export_name: str) -> list:
        self.calls.append(("importers", export_name))
        return list(self.importers_map.get(export_name, []))

    def create_or_update(self, name: str, template_body: str, parameters: dict, tags: dict) -> dict:
        self.calls.append(("create_or_update", name, template_body, dict(parameters), dict(tags)))
        info = self.stacks.get(name)
        if info is None:
            self.counter += 1
            self.stacks[name] = {"name": name, "stack_id": stack_id(name, self.counter), "status": "CREATE_COMPLETE",
                                 "role_arn": None, "created": "2026-11-18T03:16:10Z", "updated": None,
                                 "parameters": dict(parameters), "tags": dict(tags),
                                 "outputs": {contract.OUT_ROLE_ARN: SERVICE_ROLE}}
            return {"operation": "create", "stack_id": self.stacks[name]["stack_id"]}
        if info["parameters"] == parameters:
            return {"operation": "none", "stack_id": info["stack_id"]}
        info.update(parameters=dict(parameters), status="UPDATE_COMPLETE")
        return {"operation": "update", "stack_id": info["stack_id"]}

    def set_parameter(self, stack_id_: str, name: str, value: str) -> dict:
        self.calls.append(("set_parameter", stack_id_, name, value))
        info = self._by_id(stack_id_)
        info["parameters"][name] = value
        info["status"] = "UPDATE_COMPLETE"
        return {"operation": "update", "stack_id": stack_id_}

    def wait(self, stack_id_: str, *, timeout_s: int, on_poll=None):
        self.calls.append(("wait", stack_id_, timeout_s))
        if stack_id_ in self.wait_raises:
            raise self.wait_raises[stack_id_]
        info = self._by_id(stack_id_) or self.gone.get(stack_id_)
        if on_poll:
            on_poll(copy.deepcopy(info))
        return copy.deepcopy(info)

    def delete(self, stack_id_: str) -> None:
        self.calls.append(("delete", stack_id_))
        info = self._by_id(stack_id_)
        if info is None:
            return
        if info["name"] in self.delete_fails:
            info["status"] = "DELETE_FAILED"
            return
        del self.stacks[info["name"]]
        info["status"] = "DELETE_COMPLETE"
        self.gone[stack_id_] = info
        self.exports_map = {n: e for n, e in self.exports_map.items() if e["stack_id"] != stack_id_}

    def resource_physical_id(self, stack_id_: str, logical_id: str):
        self.calls.append(("resource_physical_id", stack_id_, logical_id))
        return (self.resources.get(stack_id_) or {}).get(logical_id)

    def failed_events(self, stack_id_: str, *, since=None, limit: int = 10) -> list:
        self.calls.append(("failed_events", stack_id_, since, limit))
        return copy.deepcopy(self.events.get(stack_id_, []))[:limit]


class FakeSts:
    def __init__(self, account: str = ACCOUNT, caller: str = CALLER_ARN):
        self.account, self.caller, self.calls = account, caller, 0

    def get_caller_identity(self):
        self.calls += 1
        return {"Account": self.account, "Arn": self.caller, "UserId": "AROAEXAMPLE:i-0example"}


class FakeEvents:
    def __init__(self, state: str | None = "DISABLED"):
        self.state, self.calls = state, []

    def describe_rule(self, **kwargs):
        self.calls.append(kwargs)
        if self.state is None:
            raise FakeError("DescribeRule", "ResourceNotFoundException")
        return {"Name": kwargs["Name"], "State": self.state}


class FakeSfn:
    def __init__(self, running: int = 0):
        self.running, self.calls, self.missing = running, [], False
        self.on_call = None

    def list_executions(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call:
            self.on_call(len(self.calls))
        if self.missing:
            raise FakeError("ListExecutions", "StateMachineDoesNotExist")
        return {"executions": [{"name": f"run-{i}", "status": "RUNNING"} for i in range(self.running)]}


class FakeClock:
    """주입하는 시계와 sleep. sleep 이 시계를 민다."""

    def __init__(self, start: float = 1_795_000_000.0):
        self.now, self.sleeps = start, []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProc:
    pid = None                      # 진짜 pid 가 아니다: 신호를 보낼 수 없다

    def __init__(self, code: int):
        self.code = code

    def wait(self, timeout=None):
        return self.code

    def poll(self):
        return self.code


class FakePopen:
    """subprocess.Popen 대역. bash <사본>/…/deploy.sh 는 가짜 CloudFormation 에 스택을 만들고 0 을 돌려준다."""

    def __init__(self, cfn: FakeCfn, clock: FakeClock | None = None):
        self.cfn, self.clock = cfn, clock
        self.calls = []             # {"argv", "env", "cwd", "kwargs"}
        self.codes = {}             # 키 → 종료 코드
        self.hooks = {}             # 키 → 함수(env) : 스크립트가 도는 동안 일어나는 일
        self.script_status = {}     # 키 → 스크립트가 남기는 스택 상태
        self.script_role = {}       # 키 → 스택에 붙는 역할 (기본: 환경의 AI_DEPLOY_CFN_ROLE_ARN)
        self.venv_code = 0
        self.pip_code = 0

    def scripts(self) -> list:
        return [call["key"] for call in self.calls if call.get("key")]

    def call_of(self, key: str) -> dict:
        return next(call for call in self.calls if call.get("key") == key)

    def __call__(self, argv, **kwargs):
        call = {"argv": list(argv), "env": dict(kwargs.get("env") or {}), "cwd": kwargs.get("cwd"), "kwargs": kwargs}
        self.calls.append(call)
        if argv[1:3] == ["-m", "venv"]:
            if self.venv_code == 0:
                (Path(argv[3]) / "bin").mkdir(parents=True)
                os.symlink(sys.executable, Path(argv[3]) / "bin" / "python")
            return FakeProc(self.venv_code)
        if argv[1:4] == ["-m", "pip", "install"]:
            return FakeProc(self.pip_code)
        if argv[0] == "bash":
            rel = Path(argv[1]).as_posix().split("/src/", 1)[1]
            key = KEY_OF_SCRIPT[rel]
            call["key"] = key
            if key in self.hooks:
                self.hooks[key](call["env"])
            code = self.codes.get(key, 0)
            status = self.script_status.get(key, "CREATE_COMPLETE" if code == 0 else None)
            if status:
                name = NAMES[key]
                existing = self.cfn.stacks.get(name)
                role = self.script_role.get(key, call["env"].get("AI_DEPLOY_CFN_ROLE_ARN"))
                if existing:
                    existing.update(status="UPDATE_COMPLETE" if status == "CREATE_COMPLETE" else status, role_arn=role)
                else:
                    self.cfn.add(key, status, role=role)
                if key == "bootstrap" and code == 0:
                    boot = self.cfn.stacks[name]
                    boot["outputs"]["BootstrapResult"] = "ok=3 warnings=0"
                    for export in VERIFY_EXPORTS:
                        self.cfn.exports_map[export] = {"value": "x", "stack_id": boot["stack_id"]}
            return FakeProc(code)
        raise AssertionError(f"unexpected command: {argv[:3]}")


class FakeSecrets:
    """Secrets Manager 의 목록 · 삭제만. 값은 없다 (러너는 값을 읽지 않는다)."""

    def __init__(self, items=(), *, page=100, list_error=None, delete_errors=None):
        self.items = [dict(item) for item in items]          # {"Name", "Tags": [{"Key", "Value"}]}
        self.page, self.list_error, self.delete_errors = page, list_error, dict(delete_errors or {})
        self.calls, self.deleted = [], []

    def list_secrets(self, **kwargs):
        self.calls.append(("list", kwargs))
        if self.list_error:
            raise self.list_error
        prefix = kwargs["Filters"][0]["Values"][0]
        assert kwargs["Filters"] == [{"Key": "name", "Values": [prefix]}]
        matching = [item for item in self.items if item["Name"].startswith(prefix)]
        start = int(kwargs.get("NextToken") or 0)
        chunk = matching[start:start + self.page]
        more = start + self.page < len(matching)
        return {"SecretList": chunk, **({"NextToken": str(start + self.page)} if more else {})}

    def delete_secret(self, **kwargs):
        self.calls.append(("delete", kwargs))
        assert kwargs.get("ForceDeleteWithoutRecovery") is True
        name = kwargs["SecretId"]
        if name in self.delete_errors:
            raise self.delete_errors[name]
        self.items = [item for item in self.items if item["Name"] != name]
        self.deleted.append(name)
        return {}

    def __getattr__(self, name):          # 그 밖의 호출 (값 읽기 등) 은 없어야 한다
        raise AssertionError("unexpected Secrets Manager call: " + name)


def deps(cfn: FakeCfn | None = None, *, clock: FakeClock | None = None, popen=None, sts=None, events=None, sfn=None,
         out=None, secrets=None) -> dict:
    """runner.run() 에 넘길 협력 객체 한 벌."""
    cfn = cfn or FakeCfn()
    clock = clock or FakeClock()
    return {"cfn": cfn, "sts": sts or FakeSts(), "events": events or FakeEvents(), "sfn": sfn or FakeSfn(),
            "popen": popen or FakePopen(cfn, clock), "clock": clock, "sleep": clock.sleep, "out": out,
            **({"secrets": secrets} if secrets is not None else {})}


# ───────────────────────────── 실제 프로세스로 도는 러너 ─────────────────────────────

def driver_argv(request_path: str) -> list:
    return [sys.executable, "-u", str(Path(__file__).resolve()), "--request", request_path]


def driver_env(path_dirs: list, **extra) -> dict:
    """러너 프로세스의 환경. 시험이 심은 값(extra)이 스크립트까지 가지 않는다는 것도 이걸로 본다."""
    env = {"PATH": os.pathsep.join([*map(str, path_dirs), "/usr/bin", "/bin"]), "HOME": os.environ.get("HOME", "/"),
           "PYTHONDONTWRITEBYTECODE": "1", "AWS_EC2_METADATA_DISABLED": "true", "AWS_REGION": "us-east-1"}
    if os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    env.update(extra)
    return env


def _driver_main() -> int:
    """가짜 AWS 를 붙인 러너. 스크립트와 프로세스는 진짜다 (popen = subprocess.Popen)."""
    from aideploy import runner

    runner.ROLE_GAP_S = float(os.environ.get("RUNNER_KIT_ROLE_GAP", "0"))     # 진짜 sleep 으로 30초를 기다리지 않는다
    if os.environ.get("RUNNER_KIT_KILL_AFTER"):
        runner.KILL_AFTER_S = float(os.environ["RUNNER_KIT_KILL_AFTER"])
    if os.environ.get("RUNNER_KIT_POLL"):
        runner.SETTLE_POLL_S = float(os.environ["RUNNER_KIT_POLL"])
    if os.environ.get("RUNNER_KIT_LOCK_WAIT"):
        runner.LOCK_WAIT_S = float(os.environ["RUNNER_KIT_LOCK_WAIT"])

    def factory(request, cancel):
        cfn = FakeCfn()
        if os.environ.get("RUNNER_KIT_CFN_BUSY"):      # 스택 하나가 계속 진행 중: 러너가 CloudFormation 을 기다린다
            cfn.add("deployer", "UPDATE_IN_PROGRESS")
        return {"cfn": cfn, "sts": FakeSts(), "events": FakeEvents(), "sfn": FakeSfn(), "popen": subprocess.Popen}

    return runner.main(sys.argv[1:], factory=factory)


if __name__ == "__main__":
    sys.exit(_driver_main())
