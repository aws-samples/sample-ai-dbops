"""AI 스택 배포·제거 작업 하나를 실행하는 프로세스.

  python -m aideploy.runner --request <state>/requests/<요청 id>.json      (작업 디렉터리 = ai-agent/console)

하는 일: 요청 파일 검사 → 실행 잠금(<state>/run.lock) → 단계 실행 → 결과 파일(<state>/results/<요청 id>.json).
배포는 guard → deployer → workspace → 고정 스크립트 다섯 개(수정 없이, 개인 사본에서) → verify,
제거는 guard → claim → 다섯 스택을 역순으로 삭제 → 배포 스택 삭제 → finalize.
서비스 조사 도구 스택(<ENV>-appsignals-mcp)은 요청에 그 단계가 있을 때만 다룬다 (contract.deploy_steps / remove_steps):
배포에서는 workflow 앞에서 만들거나 고치고(mode deploy), 옵션을 끈 배포에서는 workflow 뒤에서 지운다(mode remove).
제거에서는 맨 먼저 지운다. 이 콘솔이 만든 스택(배포 전용 역할 + 기록)이 아니면 건드리지 않는다.

지키는 것
- 요청 파일의 모든 경로는 요청 파일 자신의 위치에서 계산한 한 자리와 같아야 한다 (다른 디렉터리를 지우게 할 수 없다)
- 스크립트의 환경은 허용 목록으로 새로 만든다. 서버(부모)의 환경은 넘기지 않는다
- 스크립트는 자기 세션에서 돈다. 취소·시간 초과 때 그 프로세스 그룹에 TERM, 15초 뒤 KILL
- 실행 잠금의 디스크립터를 모든 자식에게 물려준다: 러너가 죽어도 스크립트가 살아 있는 동안 잠금이 유지된다
- 결과 파일은 단계를 시작하기 전에 "running" 으로 먼저 쓴다 (중단된 단계가 디스크에 남는다)
- 소유 판정과 상태 묶음은 contract.ownership / contract.status_group 만 쓴다
- 요청 내용과 환경을 출력하지 않는다. AWS 오류는 작업 이름과 코드만 출력한다

종료 코드: 0 성공, 1 실패, 2 잘못된 요청, 3 실행 잠금을 잡지 못함, 143 취소.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import contract, workspace
from .plan import DEPLOYER_TEMPLATE          # 요청을 만드는 쪽과 같은 값 하나 (요청의 템플릿 경로를 이 값과 대조한다)

EXIT_OK, EXIT_FAILED, EXIT_BAD_REQUEST, EXIT_LOCK_BUSY, EXIT_CANCELLED = 0, 1, 2, 3, 143

LOCK_WAIT_S = 5.0            # 실행 잠금을 기다리는 시간
KILL_AFTER_S = 15.0          # TERM 뒤 KILL 까지
POLL_S = 0.2                 # 자식 프로세스를 살피는 간격
WATCH_S = 30.0               # 스크립트가 도는 동안 스택이 되돌려지기 시작했는지 보는 간격
SETTLE_POLL_S = 10.0         # 진행 중인 스택을 다시 보는 간격
SETTLE_WAIT_S = 600.0        # guard 가 진행 중인 스택을 기다리는 시간
ROLE_GAP_S = 30.0            # 방금 만든 역할을 쓰기 전에 두는 간격
JOB_CAP_S = 7200.0           # 작업 전체 상한
RECHECK_S = 3.0              # 방금 건 스택 작업이 describe 에 아직 보이지 않을 때 다시 보는 간격
RECHECKS = 5                 # … 그리고 횟수
TIMEOUTS = {"guard": 900, "deployer": 600, "workspace": 900, "verify": 120, "claim": 300, "finalize": 120}
TIMEOUT_RANGE = (60, 3600)
BUCKET_LOGICAL_ID = "ArtifactsBucket"
# 엔진별로 부트스트랩이 만드는 DB 계정 = bootstrap 스택의 파라미터 이름. SQL Server 에는 읽기 전용 계정(로그인)만 만든다
# (ai-agent/bootstrap/src/bootstrap.py 의 _bootstrap_sqlserver 는 조치 계정을 만들지 않는다)
ACCOUNT_PARAMETERS = {
    "postgresql": ("ReadonlyUsername", "ActionUsername"),
    "mysql": ("ReadonlyUsername", "ActionUsername"),
    "sqlserver": ("ReadonlyUsername",),
}

TARGETS_KEY = "config/targets.json"             # 기반 스택의 버킷 안, 조사 대상 목록의 자리 (plan.TARGETS_KEY)
TARGETS_SCHEMA = "dbops.ai.targets/v1"
TOP_KEYS = {"schema", "request_id", "action", "deployment_id", "requested_by", "requested_at", "plan_digest",
            "env_name", "region", "infra_prefix", "expect", "aws", "paths"}
ACTION_KEYS = {"deploy": {"deployer_stack", "steps", "verify"}, "remove": {"stacks"}}
STEP_KEYS = {"id", "title", "stack", "script", "timeout_s", "env"}
OPTIONAL_STEP_KEYS = STEP_KEYS | {"mode"}          # 서비스 조사 도구 단계에만 있다: deploy | remove
REMOVE_STACK_KEYS = {"key", "name", "stack_id", "timeout_s"}
PATH_KEYS = {"release_root", "work_dir", "venv_root", "pip_cache", "result", "lock"}
REMOVE_ORDER = tuple(contract.REMOVE_STEPS[2:8])          # workflow … bootstrap, deployer
OPTIONAL = contract.APPSIGNALS_KEY

_REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}", re.ASCII)
_ACCOUNT_RE = re.compile(r"[0-9]{12}", re.ASCII)
_CALLER_ROLE_RE = re.compile(r"[A-Za-z0-9+=,.@_-]{1,64}", re.ASCII)      # IAM 역할 이름 (승인자 목록과 달리 쉼표도 된다)
_PARAM_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}", re.ASCII)
_TAG_KEY_RE = re.compile(r"[A-Za-z0-9:_.-]{1,128}", re.ASCII)
_TEXT_RE = re.compile(r"[^\x00-\x1f\x7f]{0,512}")

HINTS = (
    ("belongs to another installation", "힌트: DB 계정 이름이 다른 설치에 속해 있습니다. 새 DB 사용자 이름을 고르거나 "
                                        "기존 계정을 삭제한 뒤 다시 실행하세요."),
    ("AccessDenied", "힌트: 배포 전용 역할(StackOperationRole)에 필요한 권한이 없습니다. 이벤트에 나온 작업을 "
                     "역할 정책에 추가해야 합니다."),
    ("not authorized", "힌트: 배포 전용 역할(StackOperationRole)에 필요한 권한이 없습니다. 이벤트에 나온 작업을 "
                       "역할 정책에 추가해야 합니다."),
    ("cannot be assumed", "힌트: 방금 만든 역할을 아직 쓸 수 없습니다. '다시 실행'을 누르세요."),
)
ROLLING_BACK = ("스택이 실패해 CloudFormation 이 되돌리는 중입니다 ({status}). 원인은 아래 실패 이벤트입니다. 이 단계는 "
                "되돌리기가 끝나야 실패로 끝납니다. 스택을 처음 만드는 중이었다면 VPC 안의 Lambda 를 지우느라 20분쯤 걸릴 수 "
                "있습니다. 원인을 고친 뒤 '다시 실행'을 누르세요.")
HINT_ROLE_NEW = "힌트: 배포 전용 역할을 방금 만들었다면 아직 쓸 수 없는 상태일 수 있습니다. '다시 실행'을 누르세요."
# 같은 엔진에 더 고른 DB 의 계정 시크릿 (부트스트랩 Lambda 가 CloudFormation 밖에서 만든다):
# <환경 이름>/db/<DB 식별자>/<readonly|action>, 태그 dbops:env = 환경 이름, dbops:target = DB 식별자
_EXTRA_ACCOUNT_NAME_RE = r"([A-Za-z][A-Za-z0-9-]{0,62})/(readonly|action)"

RETAINED_NOTES = (
    "아티팩트 버킷은 모든 객체 버전과 함께 남습니다. 비우고 삭제하는 일은 수동입니다.",
    "DB 계정과 권한은 계정을 만든 DB 에 그대로 남습니다. 필요하면 직접 삭제하세요.",
    "AgentCore 서비스가 스스로 만든 로그 그룹은 남을 수 있습니다.",
)


class LockBusy(Exception):
    """실행 잠금을 잡지 못했다 (다른 작업이나 그 스크립트가 아직 살아 있다)."""

    def __init__(self, result=None):
        super().__init__("run lock busy")
        self.result = result


class Cancelled(BaseException):
    """취소 요청(SIGTERM, 끊긴 출력 파이프). 다른 모듈의 `except Exception` 에 삼켜지지 않게 BaseException 이다."""


class StepFailed(Exception):
    def __init__(self, detail: str, events=None):
        super().__init__(detail)
        self.detail = detail
        self.events = list(events or [])


class NotLaunched(StepFailed):
    """스크립트를 띄우지 않고 멈췄다: 그 이름으로 있는 스택이 이 콘솔의 것이 아니다.

    작업은 이 단계에서 실패로 끝나지만 단계 자체는 "skipped" 로 적는다. 서버는 pending·skipped 가 아닌 단계를
    "이 콘솔이 그 스택을 만들기 시작했다" 로 읽고 (SPEC 13.6), 그 기록은 역할이 보이지 않는 스택
    (변경 세트만 있는 스택)의 유일한 소유 근거다. 남의 스택 앞에서 멈춘 단계를 "failed" 로 남기면
    다음 실행이 그 스택을 자기 것으로 보고 지운다.
    """


class Cancel:
    """취소 표시. main() 의 신호 처리기가 세운다."""

    def __init__(self):
        self.requested = False
        self.reason = ""

    def set(self, reason: str) -> None:
        if not self.requested:
            self.requested, self.reason = True, reason


# ───────────────────────────── 요청 검사 ─────────────────────────────

def _fail(what: str):
    raise ValueError(what)             # 항목 이름만 담는다. 값은 담지 않는다


def _value(v, what: str, *, empty: bool = True) -> str:
    if not isinstance(v, str) or not contract.VALUE_RE.fullmatch(v) or (not empty and not v):
        _fail(what)
    return v


def _keys(obj, required: set, what: str, *, optional: set = frozenset()) -> dict:
    if not isinstance(obj, dict):
        _fail(what)
    keys = set(obj)
    if keys - required - optional or required - keys:
        _fail(f"{what} keys")
    return obj


def _timeout(v, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not TIMEOUT_RANGE[0] <= v <= TIMEOUT_RANGE[1]:
        _fail(what)
    return v


def _stack_id(v, name: str, what: str):
    """기록된 스택 id: 없거나, 바로 그 이름의 스택 id (…:stack/<이름>/<uuid>)."""
    if v is None:
        return None
    _value(v, what, empty=False)
    if f":stack/{name}/" not in v:
        _fail(what)
    return v


def state_dir_of(request_path) -> Path:
    """<state> = 요청 파일의 부모의 부모 (요청 파일은 <state>/requests/<요청 id>.json)."""
    return Path(request_path).resolve().parent.parent


def allowed_paths(request: dict, request_path) -> dict:
    """요청의 각 경로가 있어야 하는 단 한 자리 (resolve 한 Path)."""
    state = state_dir_of(request_path)
    return {
        "work_dir": state / "work" / request["deployment_id"],
        "venv_root": state / "venv",
        "pip_cache": state / "pip-cache",
        "result": state / "results" / f"{request['request_id']}.json",
        "lock": state / "run.lock",
    }


def _validate_paths(request: dict, request_path) -> None:
    paths = _keys(request["paths"], PATH_KEYS, "paths")
    resolved_request = Path(request_path).resolve()
    if resolved_request.name != f"{request['request_id']}.json" or resolved_request.parent.name != "requests":
        _fail("request file location")
    state = resolved_request.parent.parent
    for name, value in paths.items():
        if not isinstance(value, str) or not value or "\0" in value or not os.path.isabs(value):
            _fail(f"paths.{name}")
    try:
        if os.path.islink(state / "work"):
            _fail("paths.work_dir (work is a symlink)")
        for name, expected in allowed_paths(request, request_path).items():
            if Path(paths[name]).resolve() != expected:
                _fail(f"paths.{name}")
        release = Path(paths["release_root"])
        if not release.is_dir() or not (release / "ai-agent" / "deploy-common.sh").is_file():
            _fail("paths.release_root")
    except OSError:
        _fail("paths")


def _validate_expect(request: dict) -> None:
    env_name, action = request["env_name"], request["action"]
    expect = request["expect"]
    if not isinstance(expect, dict):
        _fail("expect")
    required = {"account_id", "role_name", "infra_mode", "base_exports", "stack_ids", "started", "tokens"}
    if action == "remove":
        required |= {"role_arn", "alarm_rule", "state_machine_arn"}
    if required - set(expect):
        _fail("expect keys")
    if not isinstance(expect["account_id"], str) or not _ACCOUNT_RE.fullmatch(expect["account_id"]):
        _fail("expect.account_id")
    role = expect["role_name"]
    if role is not None and (not isinstance(role, str) or not _CALLER_ROLE_RE.fullmatch(role)):
        _fail("expect.role_name")
    if expect["infra_mode"] not in contract.INFRA_MODES:
        _fail("expect.infra_mode")
    exports = expect["base_exports"]
    if not isinstance(exports, dict):
        _fail("expect.base_exports")
    for name, value in exports.items():
        _value(name, "expect.base_exports", empty=False)
        _value(value, "expect.base_exports")
    # 이 배포가 쓰는 엔진 (없으면 세 엔진: 엔진을 고르기 전의 요청 모양). 순서가 정해진 부분 집합이어야 한다.
    # 빈 목록도 받는다: 모니터링하는 DB 를 진단만 하는 배포는 에이전트 계정을 만들 엔진이 없다 (그 배포의 제거 요청도 같다).
    # 엔진 없이 배포해도 되는지는 여기서 정하지 않는다: 접두사 방식이면 기반 스택의 규칙(AtLeastOneEngine)이 막는다
    engines = expect.get("engines", list(contract.ENGINES))
    if not isinstance(engines, list) or engines != [e for e in contract.ENGINES if e in engines]:
        _fail("expect.engines")
    ids = expect["stack_ids"]
    if not isinstance(ids, dict) or set(ids) - set(contract.TRACKED_KEYS):
        _fail("expect.stack_ids")
    for key, value in ids.items():
        _stack_id(value, contract.stack_name(env_name, key), "expect.stack_ids")
    started = expect["started"]
    if not isinstance(started, list) or any(s not in contract.TRACKED_KEYS for s in started):
        _fail("expect.started")
    tokens = expect["tokens"]
    if not isinstance(tokens, list) or any(not isinstance(t, str) or not contract.REQUEST_ID_RE.fullmatch(t)
                                           for t in tokens):
        _fail("expect.tokens")
    if request["request_id"] not in tokens:
        _fail("expect.tokens (this request id is not listed)")
    if action == "remove":
        for name in ("role_arn", "alarm_rule", "state_machine_arn"):
            if expect[name] is not None:
                _value(expect[name], f"expect.{name}", empty=False)


def _validate_deploy(request: dict) -> None:
    env_name = request["env_name"]
    stack = _keys(request["deployer_stack"], {"name", "template", "parameters", "tags"}, "deployer_stack")
    if stack["name"] != contract.stack_name(env_name, contract.DEPLOYER_KEY):
        _fail("deployer_stack.name")
    if stack["template"] != DEPLOYER_TEMPLATE:
        _fail("deployer_stack.template")
    parameters, tags = stack["parameters"], stack["tags"]
    if not isinstance(parameters, dict) or not isinstance(tags, dict):
        _fail("deployer_stack")
    for name, value in parameters.items():
        if not isinstance(name, str) or not _PARAM_NAME_RE.fullmatch(name):
            _fail("deployer_stack.parameters")
        _value(value, "deployer_stack.parameters")
    for name, value in tags.items():
        if not isinstance(name, str) or not _TAG_KEY_RE.fullmatch(name):
            _fail("deployer_stack.tags")
        _value(value, "deployer_stack.tags")
    if parameters.get(contract.PARAM_JOB_TOKEN) != request["request_id"]:
        _fail("deployer_stack.parameters.JobToken")
    # 역할의 리소스 범위(EnvName), 게시하는 Export 이름(InfraPrefix), 가져오기에 쓰는 배포 id 는 요청 머리와 같아야 한다
    for name, expected in (("EnvName", env_name), ("InfraPrefix", request["infra_prefix"]),
                           ("DeploymentId", request["deployment_id"])):
        if parameters.get(name) != expected:
            _fail(f"deployer_stack.parameters.{name}")
    if tags.get(contract.TAG_MANAGED_BY) != contract.MANAGED_BY or tags.get(contract.TAG_CONSOLE_ENV) != env_name:
        _fail("deployer_stack.tags (ownership tags)")

    steps = request["steps"]
    if not isinstance(steps, list) or len(steps) not in (len(contract.STACK_KEYS), len(contract.STACK_KEYS) + 1):
        _fail("steps")
    order = optional_order(steps)
    for key, step in zip(order, steps):
        _keys(step, OPTIONAL_STEP_KEYS if key == OPTIONAL else STEP_KEYS, "step")
        if step["id"] != key:
            _fail("step.id")
        if not isinstance(step["title"], str) or not _TEXT_RE.fullmatch(step["title"]):
            _fail("step.title")
        if step["stack"] != contract.stack_name(env_name, key):
            _fail("step.stack")
        if step["script"] not in contract.SCRIPTS.values() or step["script"] != contract.SCRIPTS[key]:
            _fail("step.script")
        _timeout(step["timeout_s"], "step.timeout_s")
        env = step["env"]
        if not isinstance(env, dict):
            _fail("step.env")
        allowed = set(contract.STEP_ENV[key]) | set(contract.COMMON_STEP_ENV)
        for name, value in env.items():
            if name not in allowed:
                _fail("step.env (variable not allowed for this step)")
            _value(value, "step.env (value)")
        if env.get("ENV_NAME", env_name) != env_name or env.get("INFRA_PREFIX", request["infra_prefix"]) \
                != request["infra_prefix"]:
            _fail("step.env (ENV_NAME / INFRA_PREFIX)")
    _validate_optional_step(steps, order)

    verify = _keys(request["verify"], {"exports"}, "verify")
    wanted = {env_name + suffix for suffix in contract.VERIFY_EXPORT_SUFFIXES}
    if not isinstance(verify["exports"], list) or any(not isinstance(e, str) for e in verify["exports"]) \
            or set(verify["exports"]) != wanted:
        _fail("verify.exports")


def optional_order(steps) -> tuple:
    """배포 요청의 스택 단계가 따라야 하는 순서. 서비스 조사 도구 단계가 있으면 그 mode 가 자리를 정한다."""
    found = [step for step in steps if isinstance(step, dict) and step.get("id") == OPTIONAL]
    if not found:
        if len(steps) != len(contract.STACK_KEYS):
            _fail("steps")
        return contract.STACK_KEYS
    mode = found[0].get("mode")
    if len(found) != 1 or len(steps) != len(contract.STACK_KEYS) + 1 or not isinstance(mode, str) \
            or mode not in contract.OPTIONAL_MODES:
        _fail("steps (service investigation step)")
    return contract.deploy_steps(mode)[3:-1]


def app_services_of(env: dict):
    """서비스 조사 도구 단계의 변수 → (환경, 네임스페이스, 서비스 이름 목록). 모양이 틀리면 ValueError."""
    environment, joined = env.get("APP_SIGNALS_ENVIRONMENT"), env.get("APP_SIGNALS_SERVICES")
    if not isinstance(environment, str) or not contract.APP_ENVIRONMENT_RE.fullmatch(environment):
        _fail("step.env (APP_SIGNALS_ENVIRONMENT)")
    names = joined.split(",") if isinstance(joined, str) and joined else []
    if not 1 <= len(names) <= contract.MAX_APP_SERVICES or len(set(names)) != len(names) \
            or any(not contract.SERVICE_NAME_RE.fullmatch(name) for name in names):
        _fail("step.env (APP_SIGNALS_SERVICES)")
    return environment, environment.split("/", 1)[1], names


def _validate_optional_step(steps: list, order: tuple) -> None:
    """서비스 조사 도구 단계와 workflow 단계가 같은 환경을 가리키는지.

    deploy: 도구의 허용 환경 = 워크플로의 APP_SIGNALS_ENVIRONMENT (분기가 붙는다).
    remove: 도구 단계는 변수를 받지 않고, 워크플로에는 환경을 넘기지 않는다 (분기를 뺀 뒤에 도구를 지운다).
    단계가 없으면 워크플로의 환경은 예전 규칙(다른 방법으로 켠 분기를 지키는 값)대로 둔다.
    """
    if OPTIONAL not in order:
        return
    by_id = {step["id"]: step for step in steps}
    step, workflow = by_id[OPTIONAL], by_id["workflow"]["env"]
    if step["mode"] == "deploy":
        environment, _, _ = app_services_of(step["env"])
        if workflow.get("APP_SIGNALS_ENVIRONMENT") != environment:
            _fail("step.env (workflow APP_SIGNALS_ENVIRONMENT differs from the service investigation step)")
    else:
        if set(step["env"]) - set(contract.COMMON_STEP_ENV) or "APP_SIGNALS_ENVIRONMENT" in workflow:
            _fail("step.env (service investigation removal carries no environment)")


def remove_order(stacks) -> tuple:
    """제거 요청의 스택 순서. 서비스 조사 도구 스택이 있으면 맨 앞이다."""
    first = stacks[0] if isinstance(stacks, list) and stacks and isinstance(stacks[0], dict) else {}
    return (OPTIONAL, *REMOVE_ORDER) if first.get("key") == OPTIONAL else REMOVE_ORDER


def _validate_remove(request: dict) -> None:
    env_name = request["env_name"]
    stacks = request["stacks"]
    order = remove_order(stacks)
    if not isinstance(stacks, list) or len(stacks) != len(order):
        _fail("stacks")
    for key, entry in zip(order, stacks):
        _keys(entry, REMOVE_STACK_KEYS, "stack entry")
        if entry["key"] != key:
            _fail("stacks (order)")
        name = contract.stack_name(env_name, key)
        if entry["name"] != name:
            _fail("stacks.name")
        _stack_id(entry["stack_id"], name, "stacks.stack_id")
        recorded = request["expect"]["stack_ids"].get(key)
        if entry["stack_id"] and recorded and entry["stack_id"] != recorded:
            _fail("stacks.stack_id (differs from expect.stack_ids)")
        _timeout(entry["timeout_s"], "stacks.timeout_s")


def validate_request(request: dict, request_path: str) -> None:
    """요청 파일의 모양·값·경로 검사 (SPEC 13.7). 문제가 있으면 ValueError (항목 이름만 담는다)."""
    if not isinstance(request, dict):
        _fail("request")
    action = request.get("action")
    if not isinstance(action, str) or action not in ACTION_KEYS:
        _fail("action")
    _keys(request, TOP_KEYS | ACTION_KEYS[action], "request",
          optional={"activity_policy", "targets"} if action == "deploy" else frozenset())
    if request["schema"] != contract.SCHEMA or isinstance(request["schema"], bool):
        _fail("schema")
    if not isinstance(request["request_id"], str) or not contract.REQUEST_ID_RE.fullmatch(request["request_id"]):
        _fail("request_id")
    if not isinstance(request["deployment_id"], str) or not contract.JOB_ID_RE.fullmatch(request["deployment_id"]):
        _fail("deployment_id")
    if not isinstance(request["env_name"], str) or not contract.ENV_NAME_RE.fullmatch(request["env_name"]):
        _fail("env_name")
    if not isinstance(request["region"], str) or not _REGION_RE.fullmatch(request["region"]):
        _fail("region")
    _value(request["infra_prefix"], "infra_prefix", empty=False)
    _value(request["plan_digest"], "plan_digest")
    for name in ("requested_by", "requested_at"):
        if not isinstance(request[name], str) or not _TEXT_RE.fullmatch(request[name]):
            _fail(name)
    aws = _keys(request["aws"], {"mode", "profile"}, "aws")
    if aws["mode"] == "web":
        if aws["profile"] != contract.WEB_PROFILE:
            _fail("aws.profile")
    elif aws["mode"] == "local":
        _value(aws["profile"], "aws.profile", empty=False)
    else:
        _fail("aws.mode")
    _validate_expect(request)
    if action == "deploy":
        _validate_deploy(request)
    else:
        _validate_remove(request)
    _validate_paths(request, request_path)
    if action == "deploy" and "activity_policy" in request:
        policy = _keys(request["activity_policy"], {"sha256"}, "activity_policy")
        if not isinstance(policy["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", policy["sha256"]):
            _fail("activity_policy.sha256")
    if action == "deploy" and "targets" in request:
        # 조사 대상 목록 (모니터링하는 DB 를 조사하는 배포): bootstrap 단계 뒤에 그 스택의 버킷에 올린다
        spec = _keys(request["targets"], {"key", "doc"}, "targets")
        doc = spec["doc"]
        if spec["key"] != TARGETS_KEY or not isinstance(doc, dict) or doc.get("schema") != TARGETS_SCHEMA \
                or not isinstance(doc.get("targets"), dict) or not doc["targets"] \
                or len(json.dumps(doc, ensure_ascii=False)) > 1_000_000:
            _fail("targets")


# ───────────────────────────── 작은 도구 ─────────────────────────────

def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def write_json_atomic(path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def safe_error(error: BaseException) -> str:
    """오류를 로그·결과에 적을 때의 문장: AWS 오류는 "<작업>: <코드>", 나머지는 예외 종류 이름만."""
    if isinstance(error, (StepFailed, workspace.WorkspaceError)):
        return str(error)
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "Error")
        return f"{getattr(error, 'operation_name', 'aws')}: {code}"[:200]
    if isinstance(getattr(error, "operation", None), str) and isinstance(getattr(error, "code", None), str):
        return f"{error.operation}: {error.code}"[:200]
    if type(error).__name__ == "CfnTimeout":
        return "timeout"
    return type(error).__name__


def _error_code(error: BaseException) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return str(getattr(error, "code", "") or "")


def take_lock(lock_path, *, clock=time.time, sleep=time.sleep, wait_s: float | None = None) -> int:
    """실행 잠금(배타 flock). → 디스크립터 (자식에게 pass_fds 로 넘긴다). 못 잡으면 LockBusy."""
    path = Path(lock_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = clock() + (LOCK_WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                os.close(fd)
                raise
        if clock() >= deadline:
            os.close(fd)
            raise LockBusy()
        sleep(0.1)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_process_group(proc) -> None:
    """스크립트의 프로세스 그룹을 멈춘다: TERM, KILL_AFTER_S 뒤에도 남아 있으면 KILL, 그리고 기다린다."""
    pgid = proc.pid
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + KILL_AFTER_S
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _group_alive(pgid):
            break
        time.sleep(0.05)
    else:
        _signal_group(pgid, signal.SIGKILL)
    proc.wait()


def _status(info) -> str | None:
    return (info or {}).get("status")


def _group(info) -> str:
    return contract.status_group(_status(info))


# ───────────────────────────── 작업 ─────────────────────────────

class _Job:
    """작업 하나의 상태와 단계. 공통 부분만 여기 있고, 배포·제거 단계는 아래 두 클래스에 있다."""

    step_ids: tuple = ()

    def __init__(self, request, request_path, *, cfn, sts, events, sfn, popen, clock, sleep, out, cancel, s3=None,
                 secrets=None):
        self.s3 = s3
        self.secrets = secrets          # Secrets Manager: 제거 작업이 남은 계정 시크릿을 지울 때만 쓴다 (값은 읽지 않는다)
        self.request = request
        self.action = request["action"]
        self.env_name = request["env_name"]
        self.request_id = request["request_id"]
        self.expect = request["expect"]
        self.paths = allowed_paths(request, request_path)
        self.release_root = Path(request["paths"]["release_root"]).resolve()
        self.cfn, self.sts, self.events, self.sfn = cfn, sts, events, sfn
        self.popen, self.clock, self.sleep = popen, clock, sleep
        self.out = sys.stdout if out is None else out
        self.out_broken = False
        self.cancel = cancel or Cancel()
        self.environ = dict(os.environ)
        self.names = {key: contract.stack_name(self.env_name, key) for key in contract.TRACKED_KEYS}
        # 이 작업이 서비스 조사 도구 스택을 다루는 방식: None (다루지 않는다) | "deploy" | "remove"
        self.optional_mode = self._optional_mode(request)
        self.step_ids = self._step_ids()
        # 이 작업이 살피는 스택: 반드시 있는 여섯, 그리고 서비스 조사 도구 스택 (요청에 그 단계가 있을 때만)
        self.keys = (*contract.MANAGED_KEYS, *((OPTIONAL,) if self.optional_mode else ()))
        # 소유 판정에 쓰는 작업 기록: 요청의 expect 에서 시작해 작업이 진행되는 대로 고친다
        self.record = {"stack_ids": {key: self.expect["stack_ids"].get(key) for key in contract.TRACKED_KEYS},
                       "started": list(self.expect["started"]), "tokens": list(self.expect["tokens"])}
        # 제거 요청이 스택별로 적은 id: 스택을 찾아가는 주소로만 쓴다. 소유 판정의 기록(self.record)에는 넣지 않는다
        self.addresses = {entry["key"]: entry["stack_id"] for entry in request.get("stacks") or []}
        self.lock_fd = None
        self.role_arn = self.expect.get("role_arn")
        self.role_ready_at = None
        self.token_expected = None
        self.ws = None
        self.step = None
        self.step_started = 0.0
        self.deadline = 0.0
        self.job_deadline = 0.0
        self.result = {
            "schema": contract.SCHEMA, "request_id": self.request_id, "action": self.action, "status": "running",
            "summary": "", "failed_step": None, "source_digest": None, "started": None, "ended": None,
            "steps": [self._new_step(step_id) for step_id in self.step_ids],
            "role_arn": self.role_arn, "retained_buckets": [], "retained": None,
        }

    @staticmethod
    def _optional_mode(request: dict):
        return None

    def _step_ids(self) -> tuple:
        raise NotImplementedError

    # ── 결과 ──
    def _title(self, step_id: str) -> str:
        return contract.STEP_TITLES[step_id]

    def _new_step(self, step_id: str) -> dict:
        stack = None
        if step_id in contract.TRACKED_KEYS:
            stack = {"name": self.names[step_id], "stack_id": self.record["stack_ids"].get(step_id), "status": None}
        return {"id": step_id, "title": self._title(step_id), "status": "pending", "started": None, "ended": None,
                "detail": "", "stack": stack, "events": []}

    def _entry(self, key: str) -> dict:
        return next(step for step in self.result["steps"] if step["id"] == key)["stack"]

    def _write(self) -> None:
        write_json_atomic(self.paths["result"], self.result)

    def _finish(self, status: str, summary: str, failed_step) -> None:
        self.result.update(status=status, summary=summary, failed_step=failed_step, ended=_iso(self.clock()))
        self._write()

    def _note(self, key: str, info) -> None:
        """describe 결과의 상태를 결과 파일의 스택 항목에 적는다 (id 는 소유가 확인된 때에만 따로 적는다)."""
        self._entry(key)["status"] = _status(info)

    def _record_id(self, key: str, stack_id) -> None:
        self.record["stack_ids"][key] = stack_id
        self._entry(key)["stack_id"] = stack_id

    def _mark_started(self, key: str) -> None:
        if key not in self.record["started"]:
            self.record["started"].append(key)

    def _role_users_left(self) -> list:
        """배포 전용 역할을 쓰는 스택 가운데 아직 남아 있는 것의 이름. 이것들이 있는 동안 배포 스택(역할)을 지우지 않는다.

        서비스 조사 도구 스택은 그 역할로 만든 것(이 콘솔의 것)만 센다: 다른 방법으로 만든 같은 이름의 스택은 이 역할을
        쓰지 않는다.
        """
        left = [self.names[k] for k in contract.STACK_KEYS if _group(self.cfn.describe(self.names[k])) != "absent"]
        extra = self.cfn.describe(self.names[OPTIONAL])
        role = extra.get("role_arn") if _group(extra) != "absent" else None
        if role and self.role_arn in (None, role):       # 우리 역할을 아직 모르면 서비스 역할이 붙은 스택은 모두 센다
            left.append(self.names[OPTIONAL])
        return left

    # ── 출력 ──
    def _say(self, text: str) -> None:
        if self.out_broken:
            return
        try:
            self.out.write(text + "\n")
            self.out.flush()
        except (OSError, ValueError):
            # 로그를 받던 서버가 사라졌다: 취소와 같이 처리한다. 남은 출력은 버린다.
            self.out_broken = True
            self.cancel.set("pipe")
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
                os.dup2(devnull, self.out.fileno())
                os.close(devnull)
            except (OSError, ValueError, AttributeError):
                pass

    def _scrub(self, text: str) -> str:
        return text.replace(self.expect["account_id"], "***")

    # ── 취소·시간 ──
    def _check_cancel(self) -> None:
        if self.cancel.requested:
            raise Cancelled()

    def _on_poll(self, *_args, **_kwargs) -> None:
        self._check_cancel()

    def _sleep(self, seconds: float) -> None:
        remaining = float(seconds)
        while remaining > 0:
            self._check_cancel()
            chunk = min(remaining, 1.0)
            self.sleep(chunk)
            remaining -= chunk
        self._check_cancel()

    def _timeout_of(self, step_id: str) -> float:
        return TIMEOUTS[step_id]

    # ── 자식 프로세스 ──
    def _run_cmd(self, argv, env, cwd, watch=None) -> int:
        """명령 하나를 자기 세션에서 실행하고 끝날 때까지 기다린다. 시간 초과 → StepFailed, 취소 → Cancelled.

        watch: 명령이 도는 동안 WATCH_S 마다 부르는 함수 (알리기만 한다: 여기서 난 오류는 명령에 영향을 주지 않는다).
        """
        self._check_cancel()
        try:
            self.out.flush()
        except (OSError, ValueError):
            pass
        stdout = None
        if self.out is not sys.stdout:
            try:
                self.out.fileno()
                stdout = self.out
            except (OSError, ValueError, AttributeError):
                stdout = None
        proc = self.popen(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
                          stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(self.lock_fd,))
        next_watch = self.clock() + WATCH_S
        while True:
            try:
                return proc.wait(timeout=POLL_S)
            except subprocess.TimeoutExpired:
                pass
            if watch is not None and self.clock() >= next_watch:
                next_watch = self.clock() + WATCH_S
                try:
                    watch()
                except Exception as error:      # noqa: BLE001 — 살피다 난 오류로 배포를 멈추지 않는다
                    self._say(f"  스택 상태를 살피지 못했습니다: {safe_error(error)}")
            if self.cancel.requested:
                self._say("  취소 요청: 실행 중인 명령을 멈춥니다")
                stop_process_group(proc)
                raise Cancelled()
            if self.clock() >= self.deadline:
                self._say("  시간 초과: 실행 중인 명령을 멈춥니다")
                stop_process_group(proc)
                raise StepFailed("timeout")

    # ── CloudFormation ──
    def _wait(self, stack_id: str):
        try:
            return self.cfn.wait(stack_id, timeout_s=max(1, int(self.deadline - self.clock())), on_poll=self._on_poll)
        except Exception as error:
            if type(error).__name__ == "CfnTimeout":
                raise StepFailed("timeout") from None
            raise

    def _wait_change(self, stack_id: str, before, done):
        """스택 작업을 건 뒤에 기다린다. → 마지막 StackInfo.

        describe 가 방금 받아들여진 작업을 아직 보여 주지 않으면 (상태가 작업 전 그대로이고 결과도 아니면) 몇 번 다시 본다.
        """
        info = self._wait(stack_id)
        for _ in range(RECHECKS):
            if done(info) or _status(info) != before:
                break
            self._sleep(RECHECK_S)
            info = self._wait(stack_id)
        return info

    def _settle_one(self, ref: str):
        """스택 하나가 진행 중이면 단계 시간 안에서 끝나기를 기다린다. → 마지막 StackInfo."""
        info = self.cfn.describe(ref)
        while _group(info) == "in_progress":
            if self.clock() >= self.deadline:
                raise StepFailed("timeout")
            self._say(f"  진행 중인 스택 작업이 끝나기를 기다립니다 ({_status(info)})")
            self._sleep(SETTLE_POLL_S)
            info = self.cfn.describe(ref)
        return info

    def _settle_all(self) -> dict:
        """이 작업이 살피는 스택(self.keys)을 읽는다. 진행 중인 것이 있으면 최대 SETTLE_WAIT_S 기다린다."""
        begun = self.clock()
        while True:
            stacks = {key: self.cfn.describe(self.names[key]) for key in self.keys}
            for key, info in stacks.items():
                self._note(key, info)
            busy = [self.names[key] for key in self.keys if _group(stacks[key]) == "in_progress"]
            if not busy:
                return stacks
            if self.clock() - begun >= SETTLE_WAIT_S or self.clock() >= self.deadline:
                raise StepFailed("스택 작업이 아직 진행 중입니다: " + ", ".join(busy))
            self._say("  진행 중인 스택 작업이 끝나기를 기다립니다: " + ", ".join(busy))
            self._sleep(SETTLE_POLL_S)

    def _events(self, stack_id) -> list:
        """단계 시작 뒤의 실패 이벤트 (최대 10개) 를 출력하고 결과에 넣을 모양으로 돌려준다."""
        if not stack_id:
            return []
        try:
            raw = self.cfn.failed_events(stack_id, since=self.step_started, limit=10) or []
        except Exception as error:      # noqa: BLE001 — 이벤트를 못 읽어도 실패 보고는 계속한다
            self._say(f"  스택 이벤트를 읽지 못했습니다: {safe_error(error)}")
            return []
        events = [{"logical_id": str(e.get("logical_id") or "")[:128], "type": str(e.get("type") or "")[:128],
                   "status": str(e.get("status") or "")[:64], "reason": self._scrub(str(e.get("reason") or ""))[:600]}
                  for e in list(raw)[:10]]
        hints = []
        for event in events:
            self._say(f"  실패 이벤트: {event['logical_id']} ({event['type']}) {event['status']}: {event['reason']}")
            for needle, hint in HINTS:
                if needle in event["reason"] and hint not in hints:
                    hints.append(hint)
        for hint in hints:
            self._say("  " + hint)
        return events

    def _delete_and_wait(self, stack: dict) -> None:
        """스택 id 로 삭제하고 끝날 때까지 기다린다 (id 는 같은 이름의 다른 스택을 가리킬 수 없다)."""
        stack_id = stack["stack_id"]
        self.cfn.delete(stack_id)
        info = self._wait_change(stack_id, _status(stack), lambda i: _group(i) == "absent")
        if _group(info) != "absent":
            raise StepFailed(f"스택 삭제가 끝나지 않았습니다 ({_status(info)})", self._events(stack_id))

    def _claimed(self, deployer) -> bool:
        """배포 스택이 완료 상태이고 JobToken 이 이 요청 id 인지."""
        token = ((deployer or {}).get("parameters") or {}).get(contract.PARAM_JOB_TOKEN)
        return _group(deployer) == "complete" and token == self.request_id

    def _owned(self, key: str, stack, deployer) -> bool:
        return contract.ownership(key, stack, deployer, self.env_name, self.record) == contract.OWNED

    def _check_token(self):
        """배포 스택을 다시 읽고 JobToken 이 기대한 값이 아니면 멈춘다. → 배포 스택의 StackInfo."""
        deployer = self.cfn.describe(self.record["stack_ids"].get(contract.DEPLOYER_KEY)
                                     or self.names[contract.DEPLOYER_KEY])
        token = None
        if _group(deployer) != "absent":
            token = (deployer.get("parameters") or {}).get(contract.PARAM_JOB_TOKEN) or ""
        if token != self.token_expected:
            raise StepFailed("다른 콘솔이 작업을 시작했습니다 (배포 스택의 작업 표시가 바뀌었습니다).")
        return deployer

    def _identity(self) -> None:
        identity = self.sts.get_caller_identity()
        if identity.get("Account") != self.expect["account_id"]:
            raise StepFailed("AWS 계정이 요청과 다릅니다.")
        role = self.expect.get("role_name")
        if role and f":assumed-role/{role}/" not in str(identity.get("Arn") or ""):
            raise StepFailed("AWS 역할이 요청과 다릅니다.")

    def _check_owners(self, stacks: dict) -> None:
        owners = contract.owners(stacks, self.env_name, self.record)
        if self.optional_mode:
            owners[OPTIONAL] = contract.optional_owner(stacks, self.env_name, self.record)
        foreign = [f"{self.names[key]} ({owners[key]})" for key in self.keys
                   if owners[key] not in (contract.OWNED, contract.ABSENT)]
        if foreign:
            raise StepFailed("이 콘솔이 배포한 것으로 확인되지 않는 스택이 있습니다: " + ", ".join(foreign))
        manual = [f"{self.names[key]} ({_status(stacks[key])})" for key in self.keys
                  if _group(stacks[key]) == "manual"]
        if manual:
            raise StepFailed("사람이 먼저 복구해야 하는 상태의 스택이 있습니다: " + ", ".join(manual))

    # ── 실행 ──
    def handler(self, step_id: str):
        raise NotImplementedError

    def execute(self) -> dict:
        begun = self.clock()
        self.job_deadline = begun + JOB_CAP_S
        self.result["started"] = _iso(begun)
        try:
            self.lock_fd = take_lock(self.paths["lock"], clock=self.clock, sleep=self.sleep)
        except LockBusy:
            for step in self.result["steps"]:
                step["status"] = "skipped"
            self._finish("failed", "다른 작업이 아직 실행 중이어서 시작하지 못했습니다.", None)
            raise LockBusy(self.result) from None
        try:
            self._write()
            self._run_steps()
        finally:
            os.close(self.lock_fd)
            self.lock_fd = None
        return self.result

    def _run_steps(self) -> None:
        steps = self.result["steps"]
        outcome = None                     # (status, summary, failed_step)
        for index, step in enumerate(steps):
            if outcome:
                step["status"] = "skipped"
                continue
            if self.cancel.requested:
                step["status"] = "skipped"
                outcome = ("cancelled", "작업을 취소했습니다.", None)
                continue
            self.step = step
            self.step_started = self.clock()
            self.deadline = min(self.step_started + self._timeout_of(step["id"]), self.job_deadline)
            step.update(status="running", started=_iso(self.step_started))
            self._write()                  # 단계를 시작하기 전에 "running" 을 디스크에 남긴다
            self._say(f"[{index + 1}/{len(steps)}] {step['title']}")
            try:
                if self.step_started >= self.job_deadline:
                    raise StepFailed("timeout")           # 작업 전체 상한을 넘겼다: 이 단계는 시작하지 않는다
                step["status"] = self.handler(step["id"]) or "succeeded"
            except Cancelled:
                self.cancel.set("cancel")
                step.update(status="failed", detail="cancelled")
                outcome = ("cancelled", f"{step['title']} 단계에서 취소했습니다.", step["id"])
            except StepFailed as error:
                status = "skipped" if isinstance(error, NotLaunched) else "failed"
                # 되돌리기를 살피다 단계에 먼저 적어 둔 원인 (_watch_rollback) 은, 마지막 오류가 이벤트를 가져오지 못했을 때
                # (되돌리기를 기다리다 난 시간 초과 등) 지우지 않는다
                kept = step.get("events") or []
                detail = error.detail
                if kept and not error.events and step.get("detail"):
                    detail = f"{error.detail} — {step['detail']}"
                step.update(status=status, detail=detail[:600], events=error.events or kept)
                outcome = ("failed", f"{step['title']} 단계에서 실패했습니다.", step["id"])
            except Exception as error:      # noqa: BLE001 — 어떤 오류든 결과 파일에 남기고 끝낸다
                step.update(status="failed", detail=safe_error(error)[:600])
                outcome = ("failed", f"{step['title']} 단계에서 실패했습니다.", step["id"])
            step["ended"] = _iso(self.clock())
            if outcome:
                self._say(f"  실패: {step['detail']}")
                if outcome[0] == "failed" and self.cancel.requested:
                    # 취소 요청이나 끊긴 출력 파이프가 먼저다: 출력하던 스크립트는 러너가 알아채기 전에 SIGPIPE 로 죽는다.
                    # 단계의 사정(detail, events)은 그대로 두고 작업은 취소로 적는다.
                    outcome = ("cancelled", f"{step['title']} 단계에서 취소했습니다.", step["id"])
            self._write()
        if not outcome:
            done = "AI 스택 배포를 마쳤습니다." if self.action == "deploy" else "AI 스택 제거를 마쳤습니다."
            outcome = ("succeeded", done, None)
        self._finish(*outcome)
        self._say(outcome[1])


class _DeployJob(_Job):
    @staticmethod
    def _optional_mode(request: dict):
        return next((step["mode"] for step in request["steps"] if step["id"] == OPTIONAL), None)

    def _step_ids(self) -> tuple:
        return contract.deploy_steps(self.optional_mode)

    def _title(self, step_id: str) -> str:
        title = contract.STEP_TITLES[step_id]
        return f"{title} 삭제" if step_id == OPTIONAL and self.optional_mode == "remove" else title

    def _timeout_of(self, step_id: str) -> float:
        if step_id in contract.STACK_KEYS or step_id == OPTIONAL:
            return self._step_spec(step_id)["timeout_s"]
        return TIMEOUTS[step_id]

    def _step_spec(self, key: str) -> dict:
        return next(step for step in self.request["steps"] if step["id"] == key)

    def handler(self, step_id: str):
        if step_id == OPTIONAL and self.optional_mode == "remove":
            return self._remove_optional()
        if step_id in contract.STACK_KEYS or step_id == OPTIONAL:
            return self._script(step_id)
        return getattr(self, "_" + step_id)()

    # 1. guard
    def _guard(self):
        self._identity()
        stacks = self._settle_all()
        self._check_owners(stacks)
        if self.request.get("activity_policy") is None and (stacks.get("executor") or {}).get("parameters", {}).get("ActivityPolicyBundled") == "yes":
            raise StepFailed("기존 실행기 정책 번들을 제거하는 배포를 거부합니다.")
        self._check_base_exports(stacks.get(contract.DEPLOYER_KEY))

    def _check_base_exports(self, deployer) -> None:
        exports = self.cfn.exports()
        expected = self.expect["base_exports"]
        # 이 배포가 쓰는 엔진의 Export 만 본다: 쓰지 않는 엔진의 endpoint 는 없어도 되고, 누가 내고 있어도 상관없다
        # 요청에 엔진 목록이 없으면 (엔진을 고르기 전의 모양) 세 엔진이고, 빈 목록이면 엔진의 endpoint Export 를 보지 않는다
        engines = self.expect["engines"] if isinstance(self.expect.get("engines"), list) else contract.ENGINES
        standard = [self.request["infra_prefix"] + suffix for suffix in contract.base_export_suffixes(engines)]
        if self.expect["infra_mode"] == "existing":
            missing = [name for name in standard if name not in exports]
            if missing:
                raise StepFailed("기반 Export 가 없습니다: " + ", ".join(missing))
            changed = [name for name, value in expected.items() if (exports.get(name) or {}).get("value") != value]
            if changed:
                raise StepFailed("기반 Export 가 미리보기와 다릅니다: " + ", ".join(sorted(changed)))
            return
        deployer_id = deployer.get("stack_id") if _group(deployer) != "absent" else None
        for name in sorted(set(standard) | set(expected)):
            export = exports.get(name)
            if not export:
                continue
            if not deployer_id or export.get("stack_id") != deployer_id:
                raise StepFailed("다른 스택이 같은 이름의 Export 를 이미 게시하고 있습니다: " + name)
            if name in expected and export.get("value") != expected[name]:
                raise StepFailed("게시된 Export 가 미리보기와 다릅니다: " + name)

    # 2. deployer
    def _deployer(self):
        key = contract.DEPLOYER_KEY
        name = self.names[key]
        stack = self._settle_one(name)
        self._note(key, stack)
        if _group(stack) != "absent":
            if not self._owned(key, stack, stack):
                raise StepFailed("배포 스택이 이 콘솔의 것으로 확인되지 않습니다.")
            if _group(stack) == "manual":
                raise StepFailed(f"배포 스택을 사람이 먼저 복구해야 합니다 ({_status(stack)}).")
            if _group(stack) == "recreate":
                left = self._role_users_left()
                if left:
                    raise StepFailed("AI 스택이 남아 있어 배포 스택을 다시 만들 수 없습니다: " + ", ".join(left))
                self._say(f"  완료되지 않은 배포 스택을 삭제하고 다시 만듭니다 ({_status(stack)})")
                self._delete_and_wait(stack)
                self._record_id(key, None)
                self._note(key, None)
                self._write()
        self._mark_started(key)
        spec = self.request["deployer_stack"]
        body = (self.release_root / spec["template"]).read_text(encoding="utf-8")
        done = self.cfn.create_or_update(name, body, dict(spec["parameters"]), dict(spec["tags"]))
        stack_id, operation = done["stack_id"], done.get("operation")
        self._record_id(key, stack_id)
        self._write()
        if operation == "none":
            info = self.cfn.describe(stack_id)
        else:
            before = contract.GONE if operation == "create" else _status(stack)
            info = self._wait_change(stack_id, before, self._claimed)
        self._note(key, info)
        if not self._claimed(info):
            raise StepFailed(f"배포 스택 작업이 적용되지 않았습니다 ({_status(info)})", self._events(stack_id))
        role = ((info.get("outputs") or {}).get(contract.OUT_ROLE_ARN)) or ""
        if not role:
            raise StepFailed("배포 스택에 역할 출력(StackOperationRoleArn)이 없습니다.")
        self.role_arn = role
        self.result["role_arn"] = role
        self.token_expected = self.request_id
        if operation == "create":
            self.role_ready_at = self.clock() + ROLE_GAP_S      # 새 역할은 몇 초 동안 맡을 수 없을 수 있다

    # 3. workspace
    def _workspace(self):
        self._check_token()
        aws = self.request["aws"]
        self.ws = workspace.prepare(
            release_root=self.release_root, work_dir=self.paths["work_dir"], venv_root=self.paths["venv_root"],
            pip_cache=self.paths["pip_cache"], mode=aws["mode"], profile=aws["profile"],
            region=self.request["region"], environ=self.environ, run_cmd=self._run_cmd, python=sys.executable,
            say=lambda text: self._say("  " + text))
        self.result["source_digest"] = self.ws["source_digest"]
        policy = self.request.get("activity_policy")
        if policy is not None:
            source = self.paths["work_dir"].parent.parent / "policy-requests" / f"{self.request_id}.json"
            if source.is_symlink() or not source.is_file():
                raise StepFailed("승인 정책 스냅샷을 읽을 수 없습니다.")
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != policy["sha256"]:
                raise StepFailed("승인 정책 스냅샷 해시가 다릅니다.")
            target = Path(self.ws["work_dir"]) / "activity-policy.json"
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            self.activity_policy_file = target
        if self.optional_mode == "deploy":
            self._write_app_services()

    def _write_app_services(self) -> None:
        """작업 사본의 workflow/app_services.json 을 이번 요청의 서비스 목록으로 바꾼다 (릴리스 폴더는 건드리지 않는다).

        워크플로 빌드가 이 파일의 서비스를 조사 대상(svc-<이름>)으로 넣는다. 서비스 사이의 호출 관계(depends_on)와
        저장소(stores)는 비워 둔다: 조사 때 Application Signals 의 의존성 조회로 읽는다.
        """
        _, namespace, names = app_services_of(self._step_spec(OPTIONAL)["env"])
        target = Path(self.ws["src"]) / contract.APP_SERVICES_FILE
        if target.is_symlink() or not target.parent.is_dir():
            raise StepFailed("작업 사본에 워크플로 폴더가 없습니다.")
        write_json_atomic(target, {"version": 1, "namespace": namespace, "target_prefix": contract.SERVICE_TARGET_PREFIX,
                                   "services": [{"name": name, "depends_on": [], "stores": []} for name in names]})
        self._say(f"  조사 대상 서비스 {len(names)}개를 작업 사본에 적었습니다 (네임스페이스 {namespace})")

    # 4–8. 고정 스크립트
    def script_env(self, key: str) -> dict:
        """스크립트 하나의 환경: 허용 목록으로 새로 만든다 (SPEC 5.2)."""
        ws, aws, region = self.ws, self.request["aws"], self.request["region"]
        local = aws["mode"] == "local"
        env = workspace.base_env(self.environ, local=local)
        env.update({
            "PATH": os.pathsep.join([ws["bin"], str(Path(ws["venv"]) / "bin"),
                                     self.environ.get("PATH") or "/usr/bin:/bin"]),
            "AWS_PROFILE": aws["profile"], "AWS_REGION": region, "AWS_DEFAULT_REGION": region, "AWS_PAGER": "",
            "EXPECTED_AWS_ACCOUNT": self.expect["account_id"],
            "BUILD_PYTHON": ws["venv_python"], "PIP_CACHE_DIR": str(self.paths["pip_cache"]),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
            "AI_DEPLOY_PYTHON": ws["python"], "AI_DEPLOY_LIBEXEC": ws["libexec"],
            "AI_DEPLOY_REAL_AWS": ws["real_aws"], "AI_DEPLOY_CFN_ROLE_ARN": self.role_arn,
            # 배포 전용 역할을 붙여 줄 스택 이름. 서비스 조사 도구 스택은 이번 작업이 그것을 배포할 때만 넣는다
            "AI_DEPLOY_STACKS": ",".join(self.names[k] for k in (
                *contract.STACK_KEYS, *((OPTIONAL,) if self.optional_mode == "deploy" else ()))),
        })
        if not local:
            env["AWS_CONFIG_FILE"] = ws["aws_config"]
            env["AWS_SHARED_CREDENTIALS_FILE"] = ws["aws_credentials"]
        if self.expect.get("role_name"):
            env["EXPECTED_AWS_ROLE"] = self.expect["role_name"]
        step_env = self._step_spec(key)["env"]
        for name, value in step_env.items():
            if value != "":                # 빈 값은 보내지 않는다: 스크립트의 "기존 값 유지" 규칙이 적용된다
                env[name] = value
        env["ENV_NAME"] = self.env_name
        env["INFRA_PREFIX"] = self.request["infra_prefix"]
        if key == "executor" and self.request.get("activity_policy") is not None:
            env["AI_DEPLOY_REQUEST_ID"] = self.request_id
            env["ACTIVITY_POLICY_FILE"] = str(self.activity_policy_file)
        if key == "gateway" and not step_env.get("AMP_WORKSPACE_ID"):
            env["AI_DEPLOY_AMP_NONE"] = "1"
        return env

    def _remember_bucket(self, stack: dict) -> None:
        """bootstrap 스택을 지우기 전에 남게 될 아티팩트 버킷(DeletionPolicy: Retain)의 이름을 적어 둔다."""
        bucket = self.cfn.resource_physical_id(stack["stack_id"], BUCKET_LOGICAL_ID)
        if bucket and bucket not in self.result["retained_buckets"]:
            self.result["retained_buckets"].append(bucket)
            self._write()
            self._say(f"  남는 아티팩트 버킷을 기록했습니다: {bucket}")

    def _script(self, key: str):
        deployer = self._check_token()
        name = self.names[key]
        stack = self._settle_one(name)
        self._note(key, stack)
        if key == "executor" and self.request.get("activity_policy") is None and stack is not None:
            if (stack.get("parameters") or {}).get("ActivityPolicyBundled") == "yes":
                raise StepFailed("기존 실행기 정책 번들을 제거하는 배포를 거부합니다.")
        if _group(stack) == "absent":
            if self.record["stack_ids"].get(key):
                self._record_id(key, None)          # 기록된 id 의 스택은 이미 없다
        else:
            if not self._owned(key, stack, deployer):
                raise NotLaunched("이 콘솔이 배포한 스택으로 확인되지 않아 실행하지 않습니다.")
            if _group(stack) == "manual":
                raise StepFailed(f"스택을 사람이 먼저 복구해야 합니다 ({_status(stack)}).")
            if _group(stack) == "recreate":
                if key == "bootstrap":
                    self._remember_bucket(stack)
                self._say(f"  완료되지 않은 스택을 삭제하고 다시 만듭니다 ({_status(stack)})")
                self._delete_and_wait(stack)
                self._record_id(key, None)
                self._note(key, None)
                self._write()
        if key == "bootstrap" and self.role_ready_at is not None:
            gap = self.role_ready_at - self.clock()
            if gap > 0:
                self._say(f"  방금 만든 배포 전용 역할을 쓸 수 있을 때까지 {int(gap + 0.999)}초 기다립니다")
                self._sleep(gap)
        if key == "executor" and self.request.get("activity_policy") is not None:
            source = self.activity_policy_file
            if source.is_symlink() or not source.is_file() or \
                    hashlib.sha256(source.read_bytes()).hexdigest() != self.request["activity_policy"]["sha256"]:
                raise StepFailed("빌드 직전 승인 정책 스냅샷 해시가 다릅니다.")
        self._mark_started(key)
        self._write()
        script = Path(self.ws["src"]) / self._step_spec(key)["script"]
        self.rollback_told = False
        try:
            code = self._run_cmd(["bash", str(script)], self.script_env(key), str(script.parent),
                                 watch=lambda: self._watch_rollback(key))
        except (Cancelled, StepFailed):
            self._after_script(key)         # 멈춘 경우에도 만들어진 스택의 id 는 남긴다
            raise
        after = self._after_script(key)
        if code != 0:
            events = self._events((after or {}).get("stack_id"))
            if _group(after) == "absent" and self.role_ready_at is not None:
                self._say("  " + HINT_ROLE_NEW)
            raise StepFailed(f"exit {code}", events)
        if _group(after) != "complete":
            raise StepFailed(f"스크립트는 끝났지만 스택이 완료 상태가 아닙니다 ({_status(after)})",
                             self._events((after or {}).get("stack_id")))
        if after.get("role_arn") != self.role_arn:
            raise StepFailed("서비스 역할이 적용되지 않았습니다.")
        if key == "bootstrap" and self.request.get("targets") is not None:
            self._publish_targets(after)
        if key == "executor" and self.request.get("activity_policy") is not None:
            parameters = after.get("parameters") or {}
            code_key = parameters.get("CodeKey")
            expected = rf"executor/code/dbops-executor-{self.request_id}-[0-9a-f]{{12}}\.zip"
            if parameters.get("ActivityPolicyBundled") != "yes" or not isinstance(code_key, str) or not re.fullmatch(expected, code_key):
                raise StepFailed("실행기 스택의 정책 번들과 코드 키를 확인하지 못했습니다.")
            self.result["activity_policy_bundle"] = {"sha256": self.request["activity_policy"]["sha256"],
                                                     "code_key": code_key}
            self._write()

    def _watch_rollback(self, key: str) -> None:
        """스크립트가 도는 동안 스택이 되돌려지기 시작했으면 원인을 바로 알린다 (한 번만).

        스크립트는 되돌리기가 끝나야 끝난다. 처음 만드는 기반 스택은 VPC 안의 부트스트랩 Lambda 를 지우는 데 20분쯤 걸려,
        실패한 지 한참 뒤에야 화면에 실패가 나왔다. 단계의 결과는 스크립트가 끝난 뒤에 전과 같이 정한다.
        """
        if self.rollback_told:
            return
        info = self.cfn.describe(self.names[key])
        status = _status(info)
        if not contract.rolling_back(status):
            return
        self.rollback_told = True
        self._note(key, info)
        text = ROLLING_BACK.format(status=status)
        self._say("  " + text)
        self.step.update(detail=text[:600], events=self._events(info.get("stack_id")))
        self._write()

    def _publish_targets(self, stack: dict) -> None:
        """조사 대상 목록을 기반 스택의 버킷에 올린다. 뒤에 만드는 진단 · 조사 흐름 Lambda 가 실행 중에 이 파일을 읽는다."""
        spec = self.request["targets"]
        bucket = self.cfn.resource_physical_id(stack["stack_id"], BUCKET_LOGICAL_ID)
        if not bucket or self.s3 is None:
            raise StepFailed("아티팩트 버킷을 확인하지 못해 조사 대상 목록을 올리지 못했습니다.")
        try:
            self.s3.put_object(Bucket=bucket, Key=spec["key"], ContentType="application/json",
                               Body=json.dumps(spec["doc"], ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception as error:      # noqa: BLE001
            raise StepFailed("조사 대상 목록을 올리지 못했습니다: " + safe_error(error)[:300]) from None
        self._say(f"  조사 대상 목록을 올렸습니다 (대상 {len(spec['doc']['targets'])}개)")

    def _after_script(self, key: str):
        try:
            after = self.cfn.describe(self.names[key])
        except Exception as error:      # noqa: BLE001
            self._say(f"  스택 상태를 읽지 못했습니다: {safe_error(error)}")
            return None
        self._note(key, after)
        if _group(after) != "absent":
            self._record_id(key, after.get("stack_id"))
        return after

    # 서비스 조사 옵션을 끈 배포: 분기를 뺀 워크플로가 배포된 뒤에 도구 스택을 지운다
    def _remove_optional(self):
        key = OPTIONAL
        deployer = self._check_token()
        stack = self._settle_one(self.record["stack_ids"].get(key) or self.names[key])
        self._note(key, stack)
        if _group(stack) == "absent":
            self._say("  이미 없습니다")
            self._record_id(key, None)
            return "skipped"
        if not self._owned(key, stack, deployer):
            raise NotLaunched("이 콘솔이 배포한 스택으로 확인되지 않아 삭제하지 않습니다.")
        if _group(stack) == "manual":
            raise StepFailed(f"스택을 사람이 먼저 복구해야 합니다 ({_status(stack)}).")
        self._record_id(key, stack["stack_id"])
        self._say(f"  스택을 삭제합니다: {self.names[key]}")
        self._delete_and_wait(stack)
        self._record_id(key, None)          # 지운 스택의 id 는 기록에서 뺀다 (결과 파일의 stack_id 가 None 이 된다)
        self._note(key, {"status": contract.GONE})
        return None

    # 9. verify
    def _verify(self):
        deployer = self._check_token()
        stacks = {contract.DEPLOYER_KEY: deployer}
        for key in contract.STACK_KEYS:
            stacks[key] = self.cfn.describe(self.names[key])
            self._note(key, stacks[key])
        owners = contract.owners(stacks, self.env_name, self.record)
        checked = list(contract.STACK_KEYS)
        if self.optional_mode:
            stacks[OPTIONAL] = self.cfn.describe(self.names[OPTIONAL])
            self._note(OPTIONAL, stacks[OPTIONAL])
            if self.optional_mode == "deploy":
                owners[OPTIONAL] = contract.optional_owner(stacks, self.env_name, self.record)
                checked.append(OPTIONAL)
            elif _group(stacks[OPTIONAL]) != "absent":
                raise StepFailed("서비스 조사 도구 스택이 아직 남아 있습니다: " + self.names[OPTIONAL])
        bad = [self.names[key] for key in checked
               if _group(stacks[key]) != "complete" or owners[key] != contract.OWNED]
        if bad:
            raise StepFailed("완료 상태가 아니거나 소유가 확인되지 않는 스택이 있습니다: " + ", ".join(bad))
        exports = self.cfn.exports()
        missing = [name for name in self.request["verify"]["exports"] if name not in exports]
        if missing:
            raise StepFailed("콘솔이 쓰는 Export 가 없습니다: " + ", ".join(sorted(missing)))
        outcome = (stacks["bootstrap"].get("outputs") or {}).get("BootstrapResult")
        if outcome:
            self._say(f"  BootstrapResult: {self._scrub(str(outcome))[:400]}")


class _RemoveJob(_Job):
    @staticmethod
    def _optional_mode(request: dict):
        return "remove" if any(entry["key"] == OPTIONAL for entry in request["stacks"]) else None

    def _step_ids(self) -> tuple:
        return contract.remove_steps(bool(self.optional_mode))

    def _title(self, step_id: str) -> str:
        title = contract.STEP_TITLES[step_id]
        return f"{title} 삭제" if step_id in contract.TRACKED_KEYS else title

    def _timeout_of(self, step_id: str) -> float:
        if step_id in contract.TRACKED_KEYS:
            return next(s for s in self.request["stacks"] if s["key"] == step_id)["timeout_s"]
        return TIMEOUTS[step_id]

    def handler(self, step_id: str):
        if step_id in contract.STACK_KEYS or step_id == OPTIONAL:
            return self._remove_stack(step_id)
        return getattr(self, "_" + step_id)()

    # R02
    def _no_running_executions(self) -> None:
        arn = self.expect.get("state_machine_arn")
        if not arn:
            return
        try:
            response = self.sfn.list_executions(stateMachineArn=arn, statusFilter="RUNNING", maxResults=1)
        except Exception as error:
            if _error_code(error) == "StateMachineDoesNotExist":
                return
            raise
        if response.get("executions"):
            raise StepFailed("실행 중인 조사가 있습니다. 끝난 뒤에 다시 실행하세요.")

    # R06
    def _alarm_rule_off(self) -> None:
        rule = self.expect.get("alarm_rule")
        if not rule:
            return
        try:
            response = self.events.describe_rule(Name=rule)
        except Exception as error:
            if _error_code(error) == "ResourceNotFoundException":
                return
            raise
        if response.get("State") != "DISABLED":
            raise StepFailed("알람 규칙이 켜져 있습니다. 알람 트리거를 끄고 다시 배포한 뒤 제거하세요.")

    # R03
    def _no_outside_importers(self, stacks: dict, exports: dict) -> None:
        ours = {info["stack_id"] for info in stacks.values() if _group(info) != "absent"}
        inside = {self.names[key] for key in self.keys}      # 이번 제거가 지우는 스택. 그 밖의 스택이 가져가면 멈춘다
        for name in sorted(exports):
            if (exports[name] or {}).get("stack_id") not in ours:
                continue
            outside = [importer for importer in self.cfn.importers(name) if importer not in inside]
            if outside:
                raise StepFailed(f"다른 스택이 Export 를 쓰고 있습니다: {name} ← " + ", ".join(sorted(outside)))

    def _collect_retained(self, stacks: dict, exports: dict) -> None:
        """제거 뒤에도 남는 것: 아티팩트 버킷, DB 계정 (bootstrap 스택이 있을 때 읽을 수 있다)."""
        buckets, users = [], []
        bootstrap = stacks.get("bootstrap")
        if _group(bootstrap) != "absent":
            bucket = None
            try:
                bucket = self.cfn.resource_physical_id(bootstrap["stack_id"], BUCKET_LOGICAL_ID)
            except Exception as error:      # noqa: BLE001 — 출력값으로 대신한다
                self._say(f"  버킷 이름을 스택 리소스에서 읽지 못했습니다: {safe_error(error)}")
            bucket = bucket or (bootstrap.get("outputs") or {}).get(BUCKET_LOGICAL_ID)
            if bucket:
                buckets.append(bucket)
            parameters = bootstrap.get("parameters") or {}
            prefix = self.request["infra_prefix"]
            for engine in contract.ENGINES:
                if parameters.get(contract.ENABLE_PARAMETER[engine]) == "false":
                    continue        # 이 스택이 쓰지 않은 엔진: 계정을 만든 적이 없다
                # 고정된 부트스트랩이 그 엔진에 실제로 만드는 계정만 적는다 (미리보기 plan.retained_resources 와 같다)
                names = [parameters[p] for p in ACCOUNT_PARAMETERS[engine] if parameters.get(p)]
                if names:
                    suffix = contract.ENDPOINT_EXPORT_SUFFIX[engine]
                    endpoint = (exports.get(prefix + suffix) or {}).get("value") or ""
                    users.append({"engine": engine, "endpoint": endpoint, "users": names})
        self.result["retained"] = {"buckets": buckets, "db_users": users, "notes": list(RETAINED_NOTES)}

    # 1. guard
    def _guard(self):
        self._identity()
        stacks = self._settle_all()
        self._check_owners(stacks)
        self._no_running_executions()
        self._alarm_rule_off()
        exports = self.cfn.exports()
        self._no_outside_importers(stacks, exports)
        deployer = stacks[contract.DEPLOYER_KEY]
        if _group(deployer) != "absent":
            self.token_expected = (deployer.get("parameters") or {}).get(contract.PARAM_JOB_TOKEN) or ""
            self._record_id(contract.DEPLOYER_KEY, deployer["stack_id"])
        self._collect_retained(stacks, exports)

    # 2. claim
    def _claim(self):
        deployer = self._check_token()
        self._note(contract.DEPLOYER_KEY, deployer)
        if _group(deployer) != "complete":
            self._say("  배포 스택이 완료 상태가 아니어서 작업 표시를 건너뜁니다")
            return "skipped"
        if not self._owned(contract.DEPLOYER_KEY, deployer, deployer):
            raise StepFailed("배포 스택이 이 콘솔의 것으로 확인되지 않습니다.")
        stack_id = deployer["stack_id"]
        self.cfn.set_parameter(stack_id, contract.PARAM_JOB_TOKEN, self.request_id)
        info = self._wait_change(stack_id, _status(deployer), self._claimed)
        self._note(contract.DEPLOYER_KEY, info)
        if not self._claimed(info):
            raise StepFailed(f"작업 표시를 쓰지 못했습니다 ({_status(info)})", self._events(stack_id))
        self.token_expected = self.request_id
        return None

    # 3–7. 다섯 스택 (역순)
    def _remove_stack(self, key: str):
        deployer = self._check_token()
        stack = self._settle_one(self.record["stack_ids"].get(key) or self.addresses.get(key) or self.names[key])
        self._note(key, stack)
        if _group(stack) == "absent":
            self._say("  이미 없습니다")
            # 기반 스택이 없어도 끝까지 성공하지 못한 배포가 만든 계정 시크릿은 남아 있을 수 있다
            return None if key == "bootstrap" and self._sweep_account_secrets() else "skipped"
        if not self._owned(key, stack, deployer):
            raise StepFailed("이 콘솔이 배포한 스택으로 확인되지 않아 삭제하지 않습니다.")
        if _group(stack) == "manual":
            raise StepFailed(f"스택을 사람이 먼저 복구해야 합니다 ({_status(stack)}).")
        if key == "workflow":
            self._no_running_executions()          # 상태 머신과 Journal 을 지우기 직전에 한 번 더
        self._record_id(key, stack["stack_id"])
        self._say(f"  스택을 삭제합니다: {self.names[key]}")
        self._delete_and_wait(stack)
        self._note(key, {"status": contract.GONE})
        if key == "bootstrap":
            self._sweep_account_secrets()
        return None

    def _leftover_account_secrets(self) -> list[str]:
        """부트스트랩 Lambda 가 만든 계정 시크릿 가운데 아직 남은 것의 이름. 값은 읽지 않는다.

        이름이 <환경 이름>/db/<DB 식별자>/<readonly|action> 이고, 태그 dbops:env 가 이 환경 이름, dbops:target 이 이름
        속의 DB 식별자와 같은 것만 고른다 (이름만 같은 남의 시크릿은 건드리지 않는다).
        """
        prefix = f"{self.env_name}/db/"
        pattern = re.compile(re.escape(prefix) + _EXTRA_ACCOUNT_NAME_RE, re.ASCII)
        names, token = [], None
        for _ in range(20):                          # 한 환경에 많아야 수십 개다: 끝없이 넘기지 않는다
            kwargs = {"Filters": [{"Key": "name", "Values": [prefix]}], "MaxResults": 100}
            if token:
                kwargs["NextToken"] = token
            page = self.secrets.list_secrets(**kwargs)
            for item in page.get("SecretList") or []:
                name = str(item.get("Name") or "")
                match = pattern.fullmatch(name)
                tags = {tag.get("Key"): tag.get("Value") for tag in item.get("Tags") or [] if isinstance(tag, dict)}
                if match and tags.get("dbops:env") == self.env_name and tags.get("dbops:target") == match.group(1) \
                        and name not in names:
                    names.append(name)
            token = page.get("NextToken")
            if not token:
                break
        return sorted(names)

    def _sweep_account_secrets(self) -> int:
        """기반 스택이 없어진 뒤에 남은 계정 시크릿을 복구 기간 없이 지운다. → 지운 개수.

        스택을 지울 때 부트스트랩 Lambda 가 스택이 아는 DB 의 것을 지운다. 끝까지 성공하지 못한 배포가 만든 것은 스택이
        모르므로 여기서 지운다. 지우지 못해도 제거 작업을 실패로 만들지 않는다 (스택은 이미 없다): 남은 이름을 결과의
        "남는 것" 에 적는다.
        """
        if self.secrets is None:
            return 0
        where = f"Secrets Manager 에서 {self.env_name}/db/ 로 시작하는 시크릿을 확인하고 직접 지우세요."
        try:
            names = self._leftover_account_secrets()
        except Exception as error:      # noqa: BLE001 — 권한이 없거나 조회가 실패했다: 사람에게 넘긴다
            self._retained_note(f"남은 계정 시크릿이 있는지 확인하지 못했습니다 ({safe_error(error)}). {where}")
            return 0
        deleted, failed = 0, []
        for name in names:
            try:
                self.secrets.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
            except Exception as error:      # noqa: BLE001
                if _error_code(error) == "ResourceNotFoundException":
                    continue                # 부트스트랩 Lambda 가 방금 지웠다
                failed.append(name)
                self._say(f"  계정 시크릿을 지우지 못했습니다: {name} ({safe_error(error)})")
                continue
            deleted += 1
            self._say(f"  남아 있던 계정 시크릿을 지웠습니다: {name}")
        if failed:
            self._retained_note("지우지 못한 계정 시크릿이 있습니다. 직접 지우세요: " + ", ".join(failed))
        return deleted

    def _retained_note(self, text: str) -> None:
        self._say("  " + text)
        retained = self.result.get("retained")
        if isinstance(retained, dict):
            retained["notes"] = [*(retained.get("notes") or []), text]

    # 8. 배포 스택: 다섯 스택이 모두 없을 때만
    def _deployer(self):
        key = contract.DEPLOYER_KEY
        left = self._role_users_left()
        if left:
            raise StepFailed("AI 스택이 남아 있어 배포 스택을 지우지 않습니다: " + ", ".join(left))
        deployer = self._check_token()
        deployer = self._settle_one(deployer["stack_id"]) if _group(deployer) == "in_progress" else deployer
        self._note(key, deployer)
        if _group(deployer) == "absent":
            self._say("  이미 없습니다")
            return "skipped"
        if not self._owned(key, deployer, deployer):
            raise StepFailed("배포 스택이 이 콘솔의 것으로 확인되지 않아 삭제하지 않습니다.")
        if _group(deployer) == "manual":
            raise StepFailed(f"배포 스택을 사람이 먼저 복구해야 합니다 ({_status(deployer)}).")
        self._say(f"  스택을 삭제합니다: {self.names[key]}")
        self._delete_and_wait(deployer)
        self._note(key, {"status": contract.GONE})
        return None

    # 9. finalize
    def _finalize(self):
        retained = self.result.get("retained") or {}
        for bucket in retained.get("buckets") or []:
            self._say(f"  남은 버킷: {bucket}")
        for item in retained.get("db_users") or []:
            self._say(f"  남은 DB 계정 ({item['engine']}): " + ", ".join(item["users"]))
        for note in retained.get("notes") or []:
            self._say("  " + note)


# ───────────────────────────── 진입점 ─────────────────────────────

def default_deps(request: dict, cancel: Cancel | None = None) -> dict:
    """실제 AWS 클라이언트. 웹 모드는 프로세스의 자격 증명(인스턴스 역할), 로컬 모드는 작업자의 프로파일."""
    import boto3

    from . import cfn as cfn_module

    kwargs = {"region_name": request["region"]}
    if request["aws"]["mode"] == "local":
        kwargs["profile_name"] = request["aws"]["profile"]
    session = boto3.session.Session(**kwargs)

    def sleep(seconds: float) -> None:
        remaining = float(seconds)
        while remaining > 0:
            if cancel is not None and cancel.requested:
                raise Cancelled()
            chunk = min(remaining, 1.0)
            time.sleep(chunk)
            remaining -= chunk

    return {"cfn": cfn_module.Cfn(session.client("cloudformation"), sleep=sleep),
            "sts": session.client("sts"), "events": session.client("events"),
            "sfn": session.client("stepfunctions"), "s3": session.client("s3"),
            "secrets": session.client("secretsmanager")}


def run(request: dict, request_path: str, *, cfn=None, sts=None, events=None, sfn=None, s3=None, secrets=None,
        popen=subprocess.Popen, clock=time.time, sleep=time.sleep, out=None, _cancel: Cancel | None = None) -> dict:
    """작업을 실행하고 결과를 돌려준다 (같은 내용이 결과 파일에도 있다).

    ValueError: 요청이 올바르지 않다. LockBusy: 실행 잠금을 잡지 못했다 (.result 에 결과).
    """
    validate_request(request, request_path)
    cancel = _cancel or Cancel()
    if cfn is None or sts is None or events is None or sfn is None:
        deps = default_deps(request, cancel)
        cfn, sts = cfn or deps["cfn"], sts or deps["sts"]
        events, sfn = events or deps["events"], sfn or deps["sfn"]
        s3 = s3 or deps.get("s3")
        secrets = secrets or deps.get("secrets")
    job_class = _DeployJob if request["action"] == "deploy" else _RemoveJob
    job = job_class(request, request_path, cfn=cfn, sts=sts, events=events, sfn=sfn, popen=popen, clock=clock,
                    sleep=sleep, out=out, cancel=cancel, s3=s3, secrets=secrets)
    return job.execute()


def _result_path_for(request_path) -> Path | None:
    """요청 파일 위치에서 계산한 결과 파일 자리. 요청 파일이 제자리에 있지 않으면 None."""
    path = Path(request_path).resolve()
    if path.suffix != ".json" or not contract.REQUEST_ID_RE.fullmatch(path.stem) or path.parent.name != "requests":
        return None
    results = path.parent.parent / "results"
    return None if os.path.islink(results) else results / path.name


def _write_start_failure(request_path, request, summary: str) -> None:
    """단계를 시작하기 전에 끝난 작업의 결과. 이미 결과 파일이 있으면 건드리지 않는다."""
    try:
        target = _result_path_for(request_path)
        if target is None or target.exists():
            return
        action = request.get("action") if isinstance(request, dict) else None
        action = action if isinstance(action, str) and action in ACTION_KEYS else None
        now = _iso(time.time())
        write_json_atomic(target, {
            "schema": contract.SCHEMA, "request_id": target.stem, "action": action,
            "status": "failed", "summary": summary, "failed_step": None, "source_digest": None, "started": now,
            "ended": now, "steps": [], "role_arn": None, "retained_buckets": [], "retained": None})
    except OSError:
        pass


def main(argv=None, *, factory=None) -> int:
    """python -m aideploy.runner --request <파일>. factory(request, cancel) → run() 의 협력 객체 (시험용)."""
    parser = argparse.ArgumentParser(prog="aideploy.runner")
    parser.add_argument("--request", required=True)
    args = parser.parse_args(argv)

    def say(text: str) -> None:
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass

    try:
        request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        say("요청 파일을 읽지 못했습니다.")
        _write_start_failure(args.request, None, "작업 요청 파일을 읽지 못했습니다.")
        return EXIT_BAD_REQUEST
    try:
        validate_request(request, args.request)
    except ValueError as error:
        say(f"요청 파일이 올바르지 않습니다: {error}")
        _write_start_failure(args.request, request, "작업 요청 파일이 올바르지 않습니다.")
        return EXIT_BAD_REQUEST
    if allowed_paths(request, args.request)["result"].exists():
        say("이미 실행한 요청입니다. 요청 파일 하나는 한 번만 실행합니다.")
        return EXIT_BAD_REQUEST

    cancel = Cancel()
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous[signum] = signal.signal(signum, lambda number, _frame: cancel.set(signal.Signals(number).name))
    try:
        deps = (factory or default_deps)(request, cancel)
        result = run(request, args.request, _cancel=cancel, **deps)
    except LockBusy:
        say("다른 작업이 아직 실행 중이어서 시작하지 못했습니다.")
        return EXIT_LOCK_BUSY
    except Exception as error:      # noqa: BLE001 — 시작도 못 한 경우: 종류만 남긴다
        say(f"작업을 시작하지 못했습니다: {safe_error(error)}")
        _write_start_failure(args.request, request, "작업을 시작하지 못했습니다.")
        return EXIT_FAILED
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return {"succeeded": EXIT_OK, "cancelled": EXIT_CANCELLED}.get(result.get("status"), EXIT_FAILED)


if __name__ == "__main__":
    sys.exit(main())
