"""
AI 스택 배포(aideploy) 통합 시험: 실제 모듈을 한데 묶어 처음부터 끝까지 돌린다. AWS·네트워크·실제 스크립트 실행 없음.

실제로 도는 것
  server.py 의 Backend 와 _load_sibling, aideploy 의 entry · app · routes · link · model · plan · store · discovery ·
  preflight · cfn · runner · workspace, 그리고 고정된 템플릿 다섯 개와 deployer-stack.yaml (읽기만 한다)
대역인 것
  boto3 세션 (fixtures_aideploy/aws_fakes.World + 아래의 Cloud: 상태를 가진 CloudFormation 클라이언트),
  작업 실행기 (app_kit.FakeJobs: 시험이 러너를 같은 프로세스에서 돌린 뒤 종료 콜백을 부른다.
              시험 하나만 실제 JobRunner 로 실제 러너 프로세스를 띄운다 — 그 프로세스는 boto3 를 쓸 수 없게 해 둔다),
  subprocess.Popen (ScriptPopen: 고정 스크립트가 `aws cloudformation deploy --role-arn …` 로 했을 일을 Cloud 에 반영한다)

Cloud 는 CloudFormation 이 실제로 막는 두 가지를 흉내 낸다. 그래서 순서나 이름이 틀리면 이 시험이 실패한다.
  - 템플릿이 Fn::ImportValue 로 읽는 Export 가 없으면 스택을 만들지 못한다 (고정 템플릿에서 읽은 이름 그대로)
  - 다른 스택이 가져다 쓰는 Export 를 가진 스택은 지우지 못한다

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_integration.py
"""

import ast
import copy
import io
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from botocore.exceptions import ClientError

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
TESTS = Path(__file__).resolve().parent
for _entry in (str(TESTS / "fixtures_aideploy"), str(TESTS), str(CONSOLE)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import server  # noqa: E402
import app_kit  # noqa: E402
import aws_fakes as aws  # noqa: E402
from cfn_resolve import (_TemplateLoader, conditions_of, evaluate, imports_of, load_safe_yaml, prune,  # noqa: E402
                         template_of)
import runner_kit  # noqa: E402
from aideploy import cfn as cfn_mod, contract, jobs as jobs_mod, preflight, runner  # noqa: E402

ENV, REGION, ACCOUNT, PREFIX = aws.ENV, aws.REGION, aws.ACCOUNT, aws.PREFIX
CONSOLE_PREFIX = "dbops-monitoring"            # 스택 하나로 설치한 콘솔의 기본 접두사: 어떤 DB 와도 맞지 않는다
BASE_STACK = PREFIX + "-base"
ROLE_ARN = aws.role_arn(f"{ENV}-ai-deployer-StackOperationRole-EXAMPLE")
STATE_MACHINE_ARN = aws.arn("states", f"stateMachine:{ENV}-incident")
BUCKET = f"{ENV}-bootstrap-artifactsbucket-example"
NAMES = {key: contract.stack_name(ENV, key) for key in contract.MANAGED_KEYS}
FROZEN_DIR = {key: script.rsplit("/", 1)[0] for key, script in contract.SCRIPTS.items()}
KEY_OF_SCRIPT = {script: key for key, script in contract.SCRIPTS.items()}
AGENT_SECRETS = [f"{ENV}/{engine}/{kind}" for engine, kind in (
    ("postgresql", "readonly"), ("postgresql", "action"), ("mysql", "readonly"), ("mysql", "action"),
    ("sqlserver", "readonly"))]
WEB_CONFIG = {"user_pool_id": REGION + "_EXAMPLE", "client_id": "exampleclientid", "approver_group": "dbops-approver"}
NEVER_IN_A_SCRIPT = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "MODEL_ID",
                     "INFERENCE_PROFILE_MODEL_NAME", "WORKSHOP_GRADE", "MASTER_PASSWORD_SECRET_NAME")

# SPEC 10.1 의 표: 모듈 → 그 행을 증명하는 시험 이름의 접두사. "행을 다룬다" = 이 접두사로 시작하는 시험이 있다.
REQUIRED_PREFIXES = (
    "test_contract__", "test_model__", "test_plan__", "test_store__", "test_discovery__", "test_preflight__",
    "test_cfn__", "test_stack__", "test_shim__", "test_workspace__", "test_runner__", "test_jobs__", "test_link__",
    "test_app__", "test_routes__", "test_server__", "test_package__", "test_integration__", "test_secrecy__",
    "test_guide__",
)
CHECK_IDS = [f"P{n:02d}" for n in range(1, 23)] + [f"R{n:02d}" for n in range(1, 7)]
STACK_RULES = range(1, 9)                      # SPEC 2.5 의 규칙 1~7, 그리고 규칙 8 (서비스 조사 도구 스택용 정책)
HOST_TEST = REPO / "unified-console" / "host" / "tests" / "test_aideploy_package.py"


# ───────────────────────────── CloudFormation 템플릿 읽기 ─────────────────────────────

def validation_error(operation: str, message: str) -> ClientError:
    return ClientError({"Error": {"Code": "ValidationError", "Message": message}}, operation)


# ───────────────────────────── 상태를 가진 CloudFormation 대역 ─────────────────────────────

class Cloud:
    """boto3 CloudFormation 클라이언트 대역. aideploy.cfn.Cfn 이 부르는 연산만 있다. 계정의 나머지는 aws_fakes.World."""

    def __init__(self, world, clock, describe_type):
        self.world, self.clock, self.describe_type = world, clock, describe_type
        self.live, self.dead = {}, {}        # 이름 → 스택, 스택 id → 지워진 스택
        self.mutations = []                  # (연산, 스택 이름): 만들기·바꾸기·지우기만
        self.buckets = set()                 # 스택이 지워져도 남는 버킷 (DeletionPolicy: Retain)
        self.failures = {}                   # 스택 키 → 다음 배포 한 번을 실패시키는 리소스 오류 문장
        self.serial = 0

    # ── 시험이 상태를 준비하는 데 쓰는 것 ──
    def _now(self):
        return datetime.fromtimestamp(self.clock(), timezone.utc)

    def _add(self, name, *, parameters, outputs, exports, imports, role=None, tags=None, body=None, resources=None):
        self.serial += 1
        stack = {"StackName": name, "StackId": aws.stack_id(name, self.serial), "StackStatus": "CREATE_COMPLETE",
                 "CreationTime": self._now(), "parameters": dict(parameters), "outputs": dict(outputs),
                 "exports": dict(exports), "imports": set(imports), "role": role, "tags": dict(tags or {}),
                 "body": body, "resources": dict(resources or {}), "events": []}
        self.live[name] = stack
        return stack

    def seed_base_exports(self) -> None:
        """기존 인프라 스택이 낸 기반 Export 다섯 개 ("기존 인프라 Export 사용" 방식의 환경)."""
        values = {name: export["value"] for name, export in aws.base_exports().items()}
        self._add(BASE_STACK, parameters={}, outputs={}, exports=values, imports=())

    def export_values(self) -> dict:
        return {name: value for stack in self.live.values() for name, value in stack["exports"].items()}

    def importers(self, stack: dict) -> list:
        return sorted(other["StackName"] for other in self.live.values()
                      if other is not stack and other["imports"] & set(stack["exports"]))

    def _fail_event(self, stack, logical_id, kind, status, reason) -> None:
        stack["events"].insert(0, {"Timestamp": self._now(), "LogicalResourceId": logical_id, "ResourceType": kind,
                                   "ResourceStatus": status, "ResourceStatusReason": reason})

    # ── 고정 스크립트 하나가 한 일 (aws cloudformation deploy --role-arn …) ──
    def deploy_frozen(self, key: str, env: dict) -> int:
        """→ 스크립트의 종료 코드. 템플릿이 읽는 Export 가 없거나 리소스가 실패하면 스택은 롤백되고 255."""
        name = contract.stack_name(env["ENV_NAME"], key)
        template = template_of(REPO / FROZEN_DIR[key] / "template.yaml")
        values = {"EnvName": env["ENV_NAME"], "InfraPrefix": env["INFRA_PREFIX"]}
        # 쓰는 엔진: 기반 스택은 스크립트가 받은 DB_ENGINES (deploy-common.sh 의 engine_selected), 그 뒤의 스택은 기반 스택이
        # 그 엔진의 읽기 전용 시크릿을 Export 하는지 (engine_in_base_stack) 로 Enable* 파라미터를 정한다
        chosen = (env.get("DB_ENGINES") or ",".join(contract.ENGINES)).split(",")
        base_key = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}
        for engine, parameter in contract.ENABLE_PARAMETER.items():
            if parameter not in template["Parameters"]:
                continue
            if key == "bootstrap":
                enabled = engine in chosen
            else:
                enabled = f"{env['ENV_NAME']}-{base_key[engine]}ReadonlySecretArn" in self.export_values()
            values[parameter] = "true" if enabled else "false"
        for rule_name, rule in (template.get("Rules") or {}).items():
            assert all(evaluate(assertion["Assert"], values) for assertion in rule["Assertions"]), rule_name
        if any(parameter in values for parameter in contract.ENABLE_PARAMETER.values()):
            # 엔진을 켜고 끄는 템플릿만 조건을 푼다 (나머지 템플릿의 조건은 이 대역이 넘기지 않는 파라미터에 달려 있다)
            template = prune(template, conditions_of(template, {**{name_: spec.get("Default", "") for name_, spec in
                                                                    template["Parameters"].items()}, **values}))
        imports = imports_of(template, values)
        # Export 이름은 고정 템플릿의 Outputs 에서 읽는다. 값은 합성하고, 콘솔이 값까지 쓰는 둘만 정해 둔다
        known = {f"{env['ENV_NAME']}-ArtifactsBucket": BUCKET, f"{env['ENV_NAME']}-StateMachineArn": STATE_MACHINE_ARN}
        exports, outputs, resources, parameters = {}, {}, {}, dict(values)
        for logical, output in template["Outputs"].items():
            if "Export" in output:
                export = evaluate(output["Export"]["Name"], values)
                outputs[logical] = exports[export] = known.get(export, f"example-{logical}")
        if key == "bootstrap":
            parameters.update(ReadonlyUsername=env["READONLY_USERNAME"], ActionUsername=env["ACTION_USERNAME"],
                              RunVersion=env.get("RUN_VERSION", "1"))
            outputs["BootstrapResult"] = f"ok={len(chosen)} warnings=0"
            resources["ArtifactsBucket"] = BUCKET
        missing = sorted(imports - set(self.export_values()))
        stack = self.live.get(name)
        self.mutations.append(("deploy", name))
        failure = self.failures.pop(key, None)
        if missing:
            failure = ("Stack", "AWS::CloudFormation::Stack", "No export named " + missing[0] + " found")
        if failure:
            if stack is None:
                stack = self._add(name, parameters=parameters, outputs={}, exports={}, imports=(),
                                  role=env.get("AI_DEPLOY_CFN_ROLE_ARN"))
                stack["StackStatus"] = "ROLLBACK_COMPLETE"
            else:
                stack.update(StackStatus="UPDATE_ROLLBACK_COMPLETE", LastUpdatedTime=self._now())
            self._fail_event(stack, failure[0], failure[1], "UPDATE_FAILED" if stack["outputs"] else "CREATE_FAILED",
                             failure[2])
            return 255
        if stack is None:
            stack = self._add(name, parameters=parameters, outputs=outputs, exports=exports, imports=imports,
                              role=env.get("AI_DEPLOY_CFN_ROLE_ARN"), tags={"Project": "ai-dbops-workshop"},
                              resources=resources)
        else:
            stack.update(StackStatus="UPDATE_COMPLETE", LastUpdatedTime=self._now(), parameters=parameters,
                         outputs=outputs, exports=exports, imports=imports)
            if env.get("AI_DEPLOY_CFN_ROLE_ARN"):
                stack["role"] = env["AI_DEPLOY_CFN_ROLE_ARN"]
        if key == "bootstrap":
            self.buckets.add(BUCKET)
            known = {row["Name"] for row in self.world.secrets}
            self.world.secrets += [aws.secret(secret) for secret in AGENT_SECRETS
                                   if secret not in known and secret.split("/")[1] in chosen]
        if key == "workflow":
            rule = env["ENV_NAME"] + "-alarm-to-incident"
            self.world.rules = [row for row in self.world.rules if row["Name"] != rule]
            self.world.rules.append({"Name": rule, "State": env["ALARM_TRIGGER_STATE"]})
            self.world.executions = []
            # 고정된 빌드처럼: 이 변수가 있을 때만 상태 머신에 애플리케이션 분기가 들어간다
            self.world.definition = aws.state_machine(app_branch=bool(env.get("APP_SIGNALS_ENVIRONMENT")))
        return 0

    # ── 배포 스택 (콘솔이 템플릿 본문으로 직접 만든다) ──
    def _from_body(self, name: str, body: str, given: dict, operation: str) -> dict:
        template = load_safe_yaml(body, _TemplateLoader)
        declared = template["Parameters"]
        unknown = sorted(set(given) - set(declared))
        if unknown:
            raise validation_error(operation, "Parameters: " + ", ".join(unknown) + " do not exist in the template")
        values = {}
        for key, spec in declared.items():
            if key not in given and "Default" not in spec:
                raise validation_error(operation, f"Parameters: [{key}] must have values")
            values[key] = given.get(key, spec.get("Default"))
            if not re.fullmatch(spec.get("AllowedPattern", ".*"), values[key]):
                raise validation_error(operation, f"Parameter {key} failed to satisfy constraint: AllowedPattern")
        for rule_name, rule in (template.get("Rules") or {}).items():
            if evaluate(rule.get("RuleCondition", True), values):
                for assertion in rule["Assertions"]:
                    if not evaluate(assertion["Assert"], values):
                        raise validation_error(operation, f"Template rule {rule_name} failed")
        conditions = conditions_of(template, values)
        scope = {**values, "StackOperationRole.Arn": aws.role_arn(f"{name}-StackOperationRole-EXAMPLE")}
        outputs, exports = {}, {}
        for logical, output in template["Outputs"].items():
            if "Condition" in output and not conditions[output["Condition"]]:
                continue
            outputs[logical] = evaluate(output["Value"], scope, conditions)
            if "Export" in output:
                exports[evaluate(output["Export"]["Name"], scope, conditions)] = outputs[logical]
        return {"parameters": values, "outputs": outputs, "exports": exports}

    # ── boto3 연산 ──
    def _find(self, ref: str, operation: str) -> dict:
        stack = self.live.get(ref) or next((s for s in self.live.values() if s["StackId"] == ref), None)
        stack = stack or self.dead.get(ref)
        if stack is None:
            raise validation_error(operation, f"Stack with id {ref} does not exist")
        return stack

    def describe_stacks(self, *, StackName):
        stack = self._find(StackName, "DescribeStacks")
        shown = {key: stack[key] for key in ("StackName", "StackId", "StackStatus", "CreationTime", "LastUpdatedTime")
                 if key in stack}
        shown["Parameters"] = [{"ParameterKey": key, "ParameterValue": value}
                               for key, value in stack["parameters"].items()]
        shown["Outputs"] = [{"OutputKey": key, "OutputValue": value} for key, value in stack["outputs"].items()]
        shown["Tags"] = [{"Key": key, "Value": value} for key, value in stack["tags"].items()]
        if stack["role"]:
            shown["RoleARN"] = stack["role"]
        return {"Stacks": [shown]}

    def list_exports(self, **kwargs):
        assert set(kwargs) <= {"NextToken"}
        return {"Exports": [{"Name": name, "Value": value, "ExportingStackId": stack["StackId"]}
                            for stack in self.live.values() for name, value in stack["exports"].items()]}

    def get_paginator(self, operation):          # server.Backend 가 쓰는 길
        assert operation == "list_exports"
        return type("Paginator", (), {"paginate": lambda _self: [self.list_exports()]})()

    def list_imports(self, *, ExportName, **kwargs):
        users = sorted(stack["StackName"] for stack in self.live.values() if ExportName in stack["imports"])
        if not users:
            raise validation_error("ListImports", f"Export '{ExportName}' is not imported by any stack.")
        return {"Imports": users}

    def list_stack_resources(self, *, StackName, **kwargs):
        stack = self._find(StackName, "ListStackResources")
        return {"StackResourceSummaries": [{"LogicalResourceId": key, "PhysicalResourceId": value}
                                           for key, value in stack["resources"].items()]}

    def describe_stack_events(self, *, StackName, **kwargs):
        return {"StackEvents": list(self._find(StackName, "DescribeStackEvents")["events"])}

    def create_stack(self, *, StackName, TemplateBody, Parameters, Capabilities, Tags):
        assert Capabilities == ["CAPABILITY_IAM"]
        assert StackName not in self.live
        built = self._from_body(StackName, TemplateBody, {p["ParameterKey"]: p["ParameterValue"] for p in Parameters},
                                "CreateStack")
        self.mutations.append(("create", StackName))
        stack = self._add(StackName, imports=(), tags={t["Key"]: t["Value"] for t in Tags}, body=TemplateBody, **built)
        return {"StackId": stack["StackId"]}

    def update_stack(self, *, StackName, Capabilities, Parameters, TemplateBody=None, UsePreviousTemplate=False):
        assert Capabilities == ["CAPABILITY_IAM"]
        stack = self._find(StackName, "UpdateStack")
        assert stack["StackName"] in self.live and stack["body"], "이 대역은 템플릿 본문으로 만든 스택만 바꾼다"
        assert (TemplateBody is None) == bool(UsePreviousTemplate)
        given = {}
        for parameter in Parameters:
            key = parameter["ParameterKey"]
            given[key] = stack["parameters"][key] if parameter.get("UsePreviousValue") else parameter["ParameterValue"]
        body = TemplateBody or stack["body"]
        built = self._from_body(stack["StackName"], body, given, "UpdateStack")
        if body == stack["body"] and built["parameters"] == stack["parameters"]:
            raise validation_error("UpdateStack", "No updates are to be performed.")
        gone = set(stack["exports"]) - set(built["exports"])
        in_use = sorted(other["StackName"] for other in self.live.values() if other["imports"] & gone)
        assert not in_use, f"다른 스택이 쓰는 Export 를 없애는 변경: {in_use}"
        self.mutations.append(("update", stack["StackName"]))
        stack.update(StackStatus="UPDATE_COMPLETE", LastUpdatedTime=self._now(), body=body, **built)
        return {"StackId": stack["StackId"]}

    def delete_stack(self, *, StackName):
        assert StackName.startswith("arn:"), "삭제는 스택 id 로만 한다"
        stack = next((s for s in self.live.values() if s["StackId"] == StackName), None)
        if stack is None:
            return {}
        name = stack["StackName"]
        self.mutations.append(("delete", name))
        users = self.importers(stack)
        if users:
            stack["StackStatus"] = "DELETE_FAILED"
            self._fail_event(stack, name, "AWS::CloudFormation::Stack", "DELETE_FAILED",
                             "Export cannot be deleted as it is in use by " + ", ".join(users))
            return {}
        del self.live[name]
        stack.update(StackStatus="DELETE_COMPLETE", exports={}, imports=set())
        self.dead[stack["StackId"]] = stack
        if name == NAMES["bootstrap"]:
            self.world.secrets = [row for row in self.world.secrets if row["Name"] not in AGENT_SECRETS]
        if name == NAMES["workflow"]:
            self.world.rules = [row for row in self.world.rules if row["Name"] != ENV + "-alarm-to-incident"]
            self.world.executions = None
            self.world.definition = None
        return {}


class Session:
    """boto3 세션 대역: aws_fakes.World 의 클라이언트 + Cloud + server.Backend 가 만들기만 하는 클라이언트."""

    region_name = REGION

    def __init__(self, world, clock):
        self.clients = world.clients()
        self.cloud = Cloud(world, clock, self.clients["cloudformation"].describe_type)
        self.clients["cloudformation"] = self.cloud
        for name in ("s3", "bedrock-agentcore"):
            self.clients[name] = aws.FakeClient(name)          # 어떤 연산이든 부르면 시험이 실패한다

    def client(self, name, **kwargs):
        if name not in self.clients:
            raise AssertionError(f"unexpected boto3 client {name}")
        return self.clients[name]

    def resource(self, name):
        assert name == "dynamodb"
        return type("Dynamo", (), {"Table": staticmethod(lambda table: {"table": table})})()


class ScriptPopen:
    """subprocess.Popen 대역. venv·pip 는 흉내만 내고, bash <사본>/…/deploy.sh 는 Cloud 에 스택을 만든다."""

    def __init__(self, cloud: Cloud):
        self.cloud, self.calls = cloud, []

    def scripts(self) -> list:
        return [call for call in self.calls if "key" in call]

    def __call__(self, argv, **kwargs):
        call = {"argv": list(argv), "env": dict(kwargs.get("env") or {}), "cwd": kwargs.get("cwd"), "kwargs": kwargs}
        self.calls.append(call)
        if argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
            os.symlink(sys.executable, Path(argv[3]) / "bin" / "python")
            return runner_kit.FakeProc(0)
        if argv[1:4] == ["-m", "pip", "install"]:
            return runner_kit.FakeProc(0)
        assert argv[0] == "bash" and len(argv) == 2, argv[:3]
        script = Path(argv[1])
        assert script.is_file(), "스크립트의 개인 사본이 없다"
        call["key"] = KEY_OF_SCRIPT[script.as_posix().split("/src/", 1)[1]]
        return runner_kit.FakeProc(self.cloud.deploy_frozen(call["key"], call["env"]))


# ───────────────────────────── 콘솔 한 벌 ─────────────────────────────

class Console:
    """entry.configure 로 만든 실제 App 과 그 주변. server 의 전역은 monkeypatch 가 시험 뒤에 되돌린다."""

    def __init__(self, tmp_path, monkeypatch, infra: str):
        self.clock = runner_kit.FakeClock()
        self.world = aws.World()
        self.session = Session(self.world, self.clock)
        self.cloud = self.session.cloud
        if infra == "existing":
            self.cloud.seed_base_exports()
        self.state_dir = tmp_path / "state" / "ai-deploy"
        self.responses, self.logs = [], []
        monkeypatch.setenv("INFRA_PREFIX", CONSOLE_PREFIX)        # Link 가 바꾼 값을 시험 뒤에 되돌린다
        monkeypatch.delenv("DBOPS_AI_DEPLOY_STATE_DIR", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setenv("PATH", str(runner_kit.fake_bin(tmp_path / "bin")) + os.pathsep + os.environ["PATH"])
        # 서버 환경에 있더라도 스크립트까지 가면 안 되는 값
        for name in NEVER_IN_A_SCRIPT:
            monkeypatch.setenv(name, "planted-in-the-server-environment")
        monkeypatch.setenv("HARNESS_NAME", "planted_harness")
        monkeypatch.setattr(sys, "path", list(sys.path))
        for name, value in (("SESSION", self.session), ("REGION", REGION), ("ENV_NAME", ENV),
                            ("INFRA_PREFIX", CONSOLE_PREFIX), ("BE", None), ("AGENT_ERROR", "AI 인프라 연결에 실패했습니다."),
                            ("MODULES", app_kit.SpyModules()), ("WEB", app_kit.FakeWeb()),
                            ("AIDEPLOY", None)):
            monkeypatch.setattr(server, name, value)
        entry = server._load_sibling("aideploy_entry", "aideploy/entry.py")
        self.app = entry.configure(state=vars(server), web_config=dict(WEB_CONFIG),
                                   modules_config=tmp_path / "state" / "gateway-test" / "modules.json",
                                   skip_agent=False)
        # 호스트를 들여다보는 부분만 대역으로: 도구 확인, PyPI 연결 (릴리스의 고정 파일 확인은 실제 저장소를 본다)
        self.app.probes = preflight.DefaultProbes(
            self.app.cfn, str(REPO), which=lambda name: "/usr/bin/" + name,
            run=lambda *args, **kwargs: type("Done", (), {"stdout": "aws-cli/2.15.30 Python/3.11.8", "stderr": ""})(),
            urlopen=lambda request, timeout=None: _Reachable(), find_spec=lambda name: object())
        self.jobs = app_kit.FakeJobs()
        self.app.attach_jobs(self.jobs)

    def call(self, method: str, path: str, body=None, claims=app_kit.INSTALLER):
        handler = app_kit.FakeHandler(method, path, body, sess={"claims": claims},
                                      origin=app_kit.FakeWeb.origin if method == "POST" else None)
        route = path.split("?", 1)[0]
        (self.app.handle_post if method == "POST" else self.app.handle_get)(handler, route)
        assert len(handler.sent) == 1 and handler.close_connection is False
        self.responses.append((method, route, *handler.sent[0]))
        return handler.sent[0]

    def get(self, name: str, claims=app_kit.INSTALLER):
        status, body = self.call("GET", "/api/ai-deploy/" + name, claims=claims)
        assert status == 200, body
        return body

    def post(self, name: str, body: dict, expect: int = 200):
        status, payload = self.call("POST", "/api/ai-deploy/" + name, body)
        assert status == expect, payload
        return payload

    def run_job(self):
        """대기 중인 작업을 러너로 돌리고 (같은 프로세스, 대역 AWS) 종료 콜백을 부른다. → (결과, popen, 출력)."""
        job = self.jobs.records[0]
        argv = job["argv"]
        assert argv[:5] == [sys.executable, "-u", "-m", "aideploy.runner", "--request"] and len(argv) == 6
        request = json.loads(Path(argv[5]).read_text(encoding="utf-8"))
        popen, out = ScriptPopen(self.cloud), io.StringIO()
        result = runner.run(request, argv[5], cfn=cfn_mod.Cfn(self.cloud, sleep=self.clock.sleep, clock=self.clock),
                            sts=self.session.client("sts"), events=self.session.client("events"),
                            sfn=self.session.client("stepfunctions"), popen=popen, clock=self.clock,
                            sleep=self.clock.sleep, out=out)
        code = {"succeeded": runner.EXIT_OK, "cancelled": runner.EXIT_CANCELLED}.get(result["status"],
                                                                                     runner.EXIT_FAILED)
        self.logs.append((job, out.getvalue()))
        self.jobs.finish(code)
        return result, popen, out.getvalue()

    def files(self) -> dict:
        """상태 디렉터리의 파일: 상대 경로 → 내용 (작업용 소스 사본과 venv 는 뺀다)."""
        skipped = ("work", "venv", "pip-cache")
        return {path.relative_to(self.state_dir).as_posix(): path.read_text(encoding="utf-8")
                for path in sorted(self.state_dir.rglob("*"))
                if path.is_file() and path.relative_to(self.state_dir).parts[0] not in skipped}


class _Reachable:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def console(tmp_path, monkeypatch):
    return lambda infra="existing": Console(tmp_path, monkeypatch, infra)


def steps_of(result: dict) -> dict:
    return {step["id"]: step["status"] for step in result["steps"]}


def stack_rows(status: dict) -> dict:
    return {row["key"]: row for row in status["stacks"]}


def errors_of(preview: dict) -> list:
    return [(check["id"], check["detail"]) for check in preview["checks"] if check["severity"] == "error"]


def assert_responses_leak_nothing(c: Console) -> None:
    """브라우저로 간 모든 응답: 계정 ID 도, 계정이 든 ARN 도, 시크릿 ARN 도 없다."""
    assert c.responses
    for method, route, status, body in c.responses:
        text = json.dumps(body, ensure_ascii=False)
        assert app_kit.leaks(body) == [], (method, route, status)
        assert ":secret:" not in text and "SecretString" not in text, (method, route)


def assert_nothing_leaks(c: Console) -> dict:
    """응답에 더해 작업 기록, 작업 로그, 상태 디렉터리까지. → 상태 디렉터리의 파일."""
    assert_responses_leak_nothing(c)
    redact = jobs_mod.load_installer_jobs(str(REPO / "installer/console/lib/jobs.py")).redact
    for job, output in c.logs:
        assert output
        assert ":secret:" not in output                 # 러너는 요청 파일과 환경을 출력하지 않는다
        assert ACCOUNT in job["secret_values"]          # 설치 콘솔의 Jobs 가 이 값을 로그에서 지운다
        written = "".join(redact(line, job["secret_values"]) for line in output.splitlines(True))
        assert app_kit.leaks(written) == []
        assert ":secret:" not in json.dumps(job["meta"]) and app_kit.leaks(job["meta"]) == []
    files = c.files()
    for name, text in files.items():
        mode = stat.S_IMODE((c.state_dir / name).stat().st_mode)
        assert mode == 0o600, (name, oct(mode))
        assert "SecretString" not in text and "password" not in text.lower(), name
        # 마스터 시크릿의 ARN 은 작업 요청 파일에만 있다. 초안·기록·이력·결과에는 이름만 있다
        assert (":secret:" in text) <= name.startswith("requests/"), name
    assert stat.S_IMODE(c.state_dir.stat().st_mode) == 0o700
    return files


# ───────────────────────────── 처음부터 끝까지 ─────────────────────────────

@pytest.mark.parametrize("infra", ["existing", "published"])
def test_integration__draft_plan_deploy_rerun_remove(console, infra):
    c = console(infra)
    hint = "'AI 장애 대응 › AI 스택 배포' 화면에서 배포 상태를 확인하세요."
    assert server.AGENT_ERROR.endswith(hint) and server.BE is None

    # 1. 아무것도 없는 상태. 읽기만 하는 요청은 상태 디렉터리를 만들지 않는다
    status = c.get("status", claims=app_kit.VIEWER)
    assert (status["state"], status["can_deploy"], status["actions"]["deploy"]) == ("not_deployed", False, False)
    status = c.get("status")
    assert (status["state"], status["can_deploy"], status["actions"]["deploy"]) == ("not_deployed", True, True)
    assert status["env_name"] == ENV and status["console_infra_prefix"] == CONSOLE_PREFIX
    assert all(not row["exists"] for row in status["stacks"])
    assert c.get("jobs") == {"jobs": []}
    inventory = c.get("inventory")
    assert {engine: [db["identifier"] for db in rows] for engine, rows in inventory["databases"].items()} == \
        {engine: [aws.IDENTIFIERS[engine]] for engine in aws.ENGINES}
    assert {engine: [s["name"] for s in rows] for engine, rows in inventory["master_secret_candidates"].items()} == \
        {engine: [f"{PREFIX}/{engine}/master"] for engine in aws.ENGINES}
    proposed = c.get("draft")
    assert proposed["errors"] == []
    assert not c.state_dir.exists()

    # 2. 마법사: 제안된 초안을 그대로 저장한다
    draft = proposed["draft"]
    assert draft["infra_mode"] == infra and draft["infra_prefix"] == PREFIX
    assert draft["databases"] == aws.IDENTIFIERS
    assert draft["network"]["subnet_ids"] == ([] if infra == "existing" else [aws.SUBNET_A, aws.SUBNET_B])
    assert draft["alarm_trigger"] == "DISABLED" and draft["approval"]["iam_role_names"] == []
    saved = c.post("draft", {"draft": draft})
    assert saved["errors"] == [] and saved["derived"]["infra_mode"] == infra
    assert saved["derived"]["immutable"] == []

    # 3. 미리보기: 막는 확인 항목이 없고, 만들 것과 남을 것을 보여 준다
    preview = c.get("plan")
    assert errors_of(preview) == [] and preview["blocking"] is False
    assert re.fullmatch(r"[0-9a-f]{64}", preview["digest"])
    plan = preview["plan"]
    assert (plan["action"], plan["env_name"], plan["infra_prefix"], plan["infra_mode"]) == ("deploy", ENV, PREFIX, infra)
    assert [row["name"] for row in plan["stacks"]] == [NAMES[key] for key in contract.MANAGED_KEYS]
    assert plan["confirm_text"] == ENV and plan["retained_on_removal"]
    assert [row["name"] for row in plan["master_secrets"]] == [f"{PREFIX}/{engine}/master" for engine in aws.ENGINES]
    assert "MODEL_ID" not in json.dumps(plan["parameters"])
    assert {check["id"] for check in preview["checks"]} >= {f"P{n:02d}" for n in range(1, 23)}
    assert c.get("plan")["digest"] == preview["digest"]            # 같은 상태에서는 같은 값

    # 4. 배포: 확인 문구와 미리보기에 묶여 있다. 틀리면 아무것도 시작하지 않는다
    assert c.post("deploy", {"confirm": ENV + "x", "digest": preview["digest"]}, 400)["code"] == "confirm_mismatch"
    assert c.post("deploy", {"confirm": ENV, "digest": "0" * 64}, 409)["code"] == "plan_changed"
    assert c.jobs.records == [] and c.cloud.mutations == [] and "deployment.json" not in c.files()
    started = c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    deployment_id = started["deployment_id"]
    assert contract.JOB_ID_RE.fullmatch(deployment_id) and started["job_id"] == c.jobs.records[0]["id"]
    assert c.get("status")["state"] == "deploying"
    assert c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 409)["code"] == "job_running"
    job = c.jobs.records[0]
    assert job["kind"] == contract.JOB_KINDS["deploy"]
    assert job["meta"]["by"] == app_kit.FakeWeb.who(app_kit.INSTALLER)
    assert c.cloud.mutations == [] and server.BE is None           # 요청만으로는 아무것도 바뀌지 않는다

    # 5. 작업: 배포 스택 → 작업 공간 → 고정 스크립트 다섯 개 → 확인
    result, popen, output = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.DEPLOY_STEPS}
    assert [name for _, name in c.cloud.mutations] == [NAMES[key] for key in contract.MANAGED_KEYS]
    assert c.cloud.mutations[0] == ("create", NAMES["deployer"])
    scripts = popen.scripts()
    assert [call["key"] for call in scripts] == list(contract.STACK_KEYS)
    work = c.state_dir / "work" / deployment_id
    for call in scripts:
        env, key = call["env"], call["key"]
        # 스크립트는 릴리스 트리가 아니라 작업용 사본에서 돈다
        assert Path(call["cwd"]) == work / "src" / FROZEN_DIR[key] and Path(call["argv"][1]).parent == Path(call["cwd"])
        assert call["kwargs"]["start_new_session"] is True and call["kwargs"]["pass_fds"]
        assert env["PATH"].split(os.pathsep)[0] == str(work / "bin")
        assert (env["ENV_NAME"], env["INFRA_PREFIX"], env["AWS_PROFILE"]) == (ENV, PREFIX, contract.WEB_PROFILE)
        assert env["AI_DEPLOY_CFN_ROLE_ARN"] == ROLE_ARN and env["EXPECTED_AWS_ACCOUNT"] == ACCOUNT
        assert env["AI_DEPLOY_STACKS"] == ",".join(NAMES[k] for k in contract.STACK_KEYS)
        assert Path(env["AWS_CONFIG_FILE"]).read_text(encoding="utf-8").split("\n") == \
            [f"[profile {contract.WEB_PROFILE}]", f"region = {REGION}", ""]       # 리전만 있다: 자격 증명은 인스턴스 역할
        assert Path(env["AWS_SHARED_CREDENTIALS_FILE"]).read_text(encoding="utf-8") == ""
        assert [name for name in NEVER_IN_A_SCRIPT if name in env] == []
        assert "planted" not in json.dumps(env)
        allowed = set(contract.STEP_ENV[key]) | set(contract.COMMON_STEP_ENV)
        assert {name for name in env if name in {v for names in contract.STEP_ENV.values() for v in names}} <= allowed
    by_key = {call["key"]: call["env"] for call in scripts}
    for engine, variable in (("postgresql", "POSTGRESQL_MASTER_SECRET_ARN"), ("mysql", "MYSQL_MASTER_SECRET_ARN"),
                             ("sqlserver", "SQLSERVER_MASTER_SECRET_ARN")):
        assert by_key["bootstrap"][variable] == aws.secret_arn(f"{PREFIX}/{engine}/master")
    assert by_key["bootstrap"]["VPC_CIDR"] == aws.VPC_CIDR
    assert (by_key["bootstrap"]["READONLY_USERNAME"], by_key["bootstrap"]["ACTION_USERNAME"]) == \
        (draft["db_users"]["readonly"], draft["db_users"]["action"])
    assert by_key["gateway"]["AMP_WORKSPACE_ID"] == aws.WORKSPACE and "AI_DEPLOY_AMP_NONE" not in by_key["gateway"]
    assert by_key["harness"]["HARNESS_NAME"] == "example_env"
    assert by_key["workflow"]["ALARM_TRIGGER_STATE"] == "DISABLED"
    assert by_key["workflow"]["ALLOWED_APPROVER_PREFIXES"] == aws.approver_prefix(aws.HOST_ROLE)
    assert by_key["workflow"]["COGNITO_USER_POOL_ID"] == WEB_CONFIG["user_pool_id"]
    # 다섯 스택은 CloudFormation 전용 역할로 만들어졌고, 배포 스택은 이 콘솔의 표시를 달고 있다
    assert {c.cloud.live[NAMES[key]]["role"] for key in contract.STACK_KEYS} == {ROLE_ARN}
    deployer = c.cloud.live[NAMES["deployer"]]
    assert deployer["role"] is None
    assert deployer["tags"][contract.TAG_MANAGED_BY] == contract.MANAGED_BY
    assert deployer["tags"][contract.TAG_CONSOLE_ENV] == ENV
    assert deployer["parameters"][contract.PARAM_JOB_TOKEN] == job["meta"]["request_id"]
    published = {PREFIX + suffix for suffix in contract.BASE_EXPORT_SUFFIXES}
    assert set(deployer["exports"]) == (published if infra == "published" else set())
    if infra == "published":
        assert deployer["exports"][PREFIX + "-PrivateSubnets"] == f"{aws.SUBNET_A},{aws.SUBNET_B}"
        assert deployer["exports"][PREFIX + "-postgresql-cluster-endpoint"] == aws.ENDPOINTS["postgresql"]
    assert f"[1/{len(contract.DEPLOY_STEPS)}] " in output and "BootstrapResult: ok=3" in output

    # 6. 성공하면 콘솔이 그 자리에서 AI 연결을 만든다 (접두사는 배포한 것으로 바뀐다)
    assert server.BE is not None and server.AGENT_ERROR is None
    assert server.INFRA_PREFIX == PREFIX and os.environ["INFRA_PREFIX"] == PREFIX
    assert server.BE.state_machine == STATE_MACHINE_ARN and server.BE.bucket == BUCKET
    status = c.get("status")
    assert status["state"] == "deployed" and status["infra_prefix"] == PREFIX and status["prefix_differs"] is True
    assert {key: (row["exists"], row["ownership"]) for key, row in stack_rows(status).items()
            if key != contract.APPSIGNALS_KEY} == {key: (True, "owned") for key in contract.MANAGED_KEYS}
    assert status["deployment"]["id"] == deployment_id and status["deployment"]["phase"] == "deployed"
    assert status["deployment"]["infra_mode"] == infra and status["deployment"]["has_inputs"] is True
    assert status["connection"]["ready"] is True and status["connection"]["targets"] == 4
    assert status["connection"]["amp"] is True
    assert status["job"]["current"] is None and status["job"]["last"]["status"] == "succeeded"
    assert status["actions"]["deploy"] and status["actions"]["remove"] and status["actions"]["reconnect"]
    shown = c.get("jobs/" + started["job_id"])
    assert shown["result"]["status"] == "succeeded" and "role_arn" not in shown["result"]
    # 작업이 끝난 바로 뒤에도 마법사는 스택이 있다는 것을 안다 (조회 결과를 5초 동안 다시 쓰는 틈이 없다)
    after_job = c.get("draft")["derived"]
    assert after_job["prefix_locked"] is True
    assert set(after_job["immutable"]) == {"engines", "databases", "infra_mode", "infra_prefix", "master_secrets", "db_users",
                                           "network"}
    # 스택이 있는 동안 바꿀 수 없는 입력(DB 계정 이름)을 바꾸면 미리보기가 막힌다
    c.post("draft", {"draft": {**draft, "db_users": {"readonly": "other_ro", "action": "other_act"}}})
    code, changed = c.call("GET", "/api/ai-deploy/plan")
    if code == 200:          # 사전 확인 P20 으로 막는다
        assert changed["blocking"] is True and "P20" in [check_id for check_id, _ in errors_of(changed)]
    else:                    # 또는 입력 항목 오류로 막는다
        assert code == 400 and changed["errors"]
    c.post("draft", {"draft": draft})

    # 7. 다시 실행: 같은 입력이면 같은 스택이 그대로 남는다 (배포 스택은 작업 표시만 바뀐다)
    ids = {name: stack["StackId"] for name, stack in c.cloud.live.items()}
    again = c.get("plan")
    assert errors_of(again) == [] and again["digest"] != preview["digest"]
    second = c.post("deploy", {"confirm": ENV, "digest": again["digest"]}, 202)
    assert second["deployment_id"] == deployment_id
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded", result["summary"]
    assert {name: stack["StackId"] for name, stack in c.cloud.live.items()} == ids
    assert c.cloud.mutations[6:] == [("update", NAMES["deployer"])] + [("deploy", NAMES[k]) for k in contract.STACK_KEYS]
    assert c.cloud.live[NAMES["deployer"]]["parameters"][contract.PARAM_JOB_TOKEN] == \
        c.jobs.records[0]["meta"]["request_id"] != job["meta"]["request_id"]
    assert [call["argv"][1:3] for call in popen.calls if "key" not in call] == []     # 빌드 환경은 다시 쓴다
    assert c.get("status")["state"] == "deployed"
    record = json.loads(c.files()["deployment.json"])
    assert len(record["tokens"]) == 2 and record["phase"] == "deployed" and record["generation"] == 1

    # 8. 제거 미리보기와 제거
    removal = c.get("removal-plan")
    assert errors_of(removal) == [] and removal["plan"]["action"] == "remove"
    assert removal["plan"]["confirm_text"] == "delete " + ENV
    order = [NAMES[key] for key in contract.REMOVE_STEPS if key in contract.MANAGED_KEYS]
    assert [row["name"] for row in removal["plan"]["stacks"]] == order
    assert {check["id"] for check in removal["checks"]} >= {f"R{n:02d}" for n in range(1, 7)}
    assert c.post("remove", {"confirm": ENV, "digest": removal["digest"]}, 400)["code"] == "confirm_mismatch"
    before = len(c.cloud.mutations)
    c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 202)
    assert server.BE is None                         # 스택이 사라지는 동안 이 콘솔은 조사를 시작하지 않는다
    assert c.get("status")["state"] == "removing" and len(c.cloud.mutations) == before
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.REMOVE_STEPS}
    assert c.cloud.mutations[before:] == [("update", NAMES["deployer"])] + [("delete", name) for name in order]
    assert set(c.cloud.live) == ({BASE_STACK} if infra == "existing" else set())
    users = [draft["db_users"]["readonly"], draft["db_users"]["action"]]
    assert result["retained"]["buckets"] == [BUCKET]
    # SQL Server 에는 진단 계정(로그인)만 만들어진다: 결과와 미리보기가 같은 목록을 낸다
    assert result["retained"]["db_users"] == [
        {"engine": engine, "endpoint": aws.ENDPOINTS[engine], "users": users if engine != "sqlserver" else users[:1]}
        for engine in aws.ENGINES]
    # 미리보기(브라우저로 나간 것)는 같은 계정을 DB 식별자로 적는다: 호스트 이름은 디스크의 결과 파일에만 있다
    shown = [{"engine": engine, "identifier": draft["databases"][engine], "users": users if engine != "sqlserver" else users[:1]}
             for engine in aws.ENGINES]
    assert removal["plan"]["retained"]["db_users"] == shown
    assert removal["plan"]["retained"]["buckets"] == result["retained"]["buckets"]
    job = c.get("jobs/" + c.jobs.records[0]["id"])
    assert job["result"]["retained"]["db_users"] == shown and job["result"]["retained"]["buckets"] == [BUCKET]

    # 9. 제거 뒤: 배포되지 않은 상태로 돌아가고, 남은 것을 보여 준다
    assert server.BE is None and server.AGENT_ERROR.endswith(hint)
    assert server.INFRA_PREFIX == CONSOLE_PREFIX and os.environ["INFRA_PREFIX"] == CONSOLE_PREFIX
    status = c.get("status")
    assert status["state"] == "not_deployed" and status["deployment"] is None
    assert status["infra_prefix"] == CONSOLE_PREFIX and status["prefix_differs"] is False
    assert status["retained"] == {"buckets": [BUCKET], "db_users": shown}
    archived_users = json.loads((c.state_dir / "history" / f"{deployment_id}.json").read_text())["retained"]["db_users"]
    assert archived_users == result["retained"]["db_users"]      # 디스크에는 엔드포인트가 남는다 (다음 배포의 이름 확인에 쓴다)
    assert BUCKET in c.cloud.buckets                 # 버킷은 스택과 함께 지워지지 않는다
    assert status["connection"]["ready"] is False and status["actions"]["remove"] is False
    files = assert_nothing_leaks(c)
    assert "deployment.json" not in files and list(name for name in files if name.startswith("history/")) == \
        [f"history/{deployment_id}.json"]
    archived = json.loads(files[f"history/{deployment_id}.json"])
    assert archived["removed"]["by"] == app_kit.FakeWeb.who(app_kit.INSTALLER)
    assert len([name for name in files if name.startswith("requests/")]) == 3
    assert len([name for name in files if name.startswith("results/")]) == 3

    # 10. 같은 DB 에 다시 배포할 때: 남은 계정 이름은 쓸 수 없고, 다음 세대의 이름이 제안된다
    next_users = {"readonly": users[0] + "_g2", "action": users[1] + "_g2"}
    assert c.get("inventory")["defaults"]["db_users"] == next_users
    c.post("draft", {"draft": draft})                # 지난 배포의 계정 이름을 그대로 다시 쓰면
    code, blocked = c.call("GET", "/api/ai-deploy/plan")
    if code == 200:          # 사전 확인 P12 로 막는다
        assert blocked["blocking"] is True and "P12" in [check_id for check_id, _ in errors_of(blocked)]
    else:                    # 또는 입력 항목 오류로 막는다
        assert code == 400 and blocked["errors"]
        assert {error["field"] for error in blocked["errors"]} <= {"db_users.readonly", "db_users.action"}
    c.post("draft", {"draft": {**draft, "db_users": next_users}})
    fresh = c.get("plan")
    assert errors_of(fresh) == [] and fresh["plan"]["infra_mode"] == infra
    assert_responses_leak_nothing(c)


# ───────────────────────────── 쓰는 엔진만 ─────────────────────────────

ENGINE_SETS = [("mysql",), ("postgresql",), ("sqlserver",), ("postgresql", "mysql"), ("mysql", "sqlserver"),
               ("postgresql", "sqlserver")]
MASTER_VARIABLE = {"postgresql": "POSTGRESQL_MASTER_SECRET_ARN", "mysql": "MYSQL_MASTER_SECRET_ARN",
                   "sqlserver": "SQLSERVER_MASTER_SECRET_ARN"}
BASE_KEY = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}


def without_engines(c: Console, unused, infra: str) -> None:
    """쓰지 않는 엔진이 아예 없는 계정: 그 엔진의 DB · 마스터 시크릿 · (기존 인프라의) endpoint Export 가 없다."""
    raw = {"postgresql": "aurora-postgresql", "mysql": "aurora-mysql"}
    c.world.clusters = [row for row in c.world.clusters
                        if row["Engine"] not in [raw[e] for e in unused if e in raw]]
    kept = {row["DBClusterIdentifier"] for row in c.world.clusters}
    c.world.instances = [row for row in c.world.instances
                         if not (row["Engine"].startswith("sqlserver") and "sqlserver" in unused)
                         and row.get("DBClusterIdentifier", next(iter(kept), None)) in kept | {None}]
    c.world.secrets = [row for row in c.world.secrets
                       if row["Name"] not in [f"{PREFIX}/{engine}/master" for engine in unused]]
    if infra == "existing":
        exports = c.cloud.live[BASE_STACK]["exports"]
        for engine in unused:
            exports.pop(PREFIX + contract.ENDPOINT_EXPORT_SUFFIX[engine])


@pytest.mark.parametrize("others", ["absent", "present"])
@pytest.mark.parametrize("infra", ["existing", "published"])
@pytest.mark.parametrize("engines", ENGINE_SETS, ids="+".join)
def test_integration__only_the_selected_engines_are_deployed_rerun_and_removed(console, engines, infra, others):
    """엔진을 골라 배포한다: 고른 엔진의 Export · 계정 시크릿 · DB 계정 · 권한만 만들고, 고르지 않은 엔진 때문에
    점검 · 스택 · 부트스트랩이 실패하지 않는다. others: 고르지 않은 엔진의 DB 가 계정에 없다 / 같은 접두사로 있다."""
    c = console(infra)
    unused = [engine for engine in aws.ENGINES if engine not in engines]
    if others == "absent":
        without_engines(c, unused, infra)
    proposed = c.get("draft")
    draft = proposed["draft"]
    if others == "absent":
        # DB 가 하나도 없는 엔진은 "사용 안 함" 으로 시작하고, 나머지는 그대로 제안된다
        assert proposed["errors"] == []
        assert draft["engines"] == {engine: engine in engines for engine in aws.ENGINES}
    else:
        # 세 엔진이 모두 제안된다: 운영자가 쓰지 않는 엔진을 끈다 (DB · 시크릿을 비우고, 접두사와 방식은 다시 정하게 둔다)
        assert draft["engines"] == {engine: True for engine in aws.ENGINES}
        draft["engines"] = {engine: engine in engines for engine in aws.ENGINES}
        for engine in unused:
            draft["databases"][engine] = draft["master_secrets"][engine] = ""
    assert {engine: draft["databases"][engine] for engine in aws.ENGINES} == \
        {engine: (aws.IDENTIFIERS[engine] if engine in engines else "") for engine in aws.ENGINES}
    assert all(draft["master_secrets"][engine] == "" for engine in unused)
    saved = c.post("draft", {"draft": draft})
    assert saved["errors"] == [] and saved["derived"]["infra_mode"] == infra
    prefix = saved["derived"]["infra_prefix"]
    assert all(aws.IDENTIFIERS[engine].startswith(prefix) for engine in engines)

    # 미리보기: 고른 엔진만 나오고, 막는 점검이 없다
    preview = c.get("plan")
    assert errors_of(preview) == [] and preview["blocking"] is False
    plan = preview["plan"]
    assert [row["engine"] for row in plan["databases"]] == list(engines)
    assert [row["engine"] for row in plan["master_secrets"]] == list(engines)
    names = [prefix + suffix for suffix in contract.base_export_suffixes(engines)]
    assert plan["base_exports"] == {"published": infra == "published", "names": names}
    variables = plan["parameters"]["bootstrap"]
    assert variables["DB_ENGINES"] == ",".join(engines)
    assert {name for name in variables if name.endswith("_MASTER_SECRET_ARN")} == {MASTER_VARIABLE[e] for e in engines}
    secrets = sum(2 if engine != "sqlserver" else 1 for engine in engines)
    bootstrap_row = next(row for row in plan["stacks"] if row["key"] == "bootstrap")
    assert f"Secrets Manager 시크릿 {secrets}개" in " ".join(bootstrap_row["creates"])
    if infra == "published":
        deployer_row = next(row for row in plan["stacks"] if row["key"] == "deployer")
        assert f"기반 Export {len(names)}개" in " ".join(deployer_row["creates"])
    # 고르지 않은 엔진의 DB 는 접두사가 같아도 조사 대상으로 적지 않는다
    assert not [name for name in plan["extra_targets"] if name in [aws.IDENTIFIERS[engine] for engine in unused]]

    # 배포
    c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, output = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.DEPLOY_STEPS}
    by_key = {call["key"]: call["env"] for call in popen.scripts()}
    assert by_key["bootstrap"]["DB_ENGINES"] == ",".join(engines)
    for engine in aws.ENGINES:
        if engine in engines:
            assert by_key["bootstrap"][MASTER_VARIABLE[engine]] == aws.secret_arn(f"{PREFIX}/{engine}/master")
        else:
            assert MASTER_VARIABLE[engine] not in by_key["bootstrap"]
    assert "DB_ENGINES" not in by_key["gateway"] and "DB_ENGINES" not in by_key["executor"]     # 뒤의 스택은 기반 스택을 따른다
    # 배포 스택: 게시 방식이면 네트워크 둘과 고른 엔진의 endpoint 만 게시한다
    deployer = c.cloud.live[NAMES["deployer"]]
    assert set(deployer["exports"]) == (set(names) if infra == "published" else set())
    for engine, parameter in (("postgresql", "PostgreSQLEndpoint"), ("mysql", "MySQLEndpoint"), ("sqlserver", "SQLServerEndpoint")):
        expected = aws.ENDPOINTS[engine] if infra == "published" and engine in engines else ""
        assert deployer["parameters"][parameter] == expected
    # 기반 스택: 고른 엔진의 계정 시크릿만 만들고 내보낸다. 그 엔진의 endpoint 만 가져온다
    bootstrap = c.cloud.live[NAMES["bootstrap"]]
    kinds = {"postgresql": ("Readonly", "Action"), "mysql": ("Readonly", "Action"), "sqlserver": ("Readonly",)}
    assert {name for name in bootstrap["exports"] if name.endswith("SecretArn")} == \
        {f"{ENV}-{BASE_KEY[engine]}{kind}SecretArn" for engine in engines for kind in kinds[engine]}
    assert {name for name in bootstrap["imports"] if "endpoint" in name} == \
        {prefix + contract.ENDPOINT_EXPORT_SUFFIX[engine] for engine in engines}
    assert {engine: bootstrap["parameters"][contract.ENABLE_PARAMETER[engine]] for engine in aws.ENGINES} == \
        {engine: "true" if engine in engines else "false" for engine in aws.ENGINES}
    created = {row["Name"] for row in c.world.secrets if row["Name"].startswith(ENV + "/")}
    assert created == {f"{ENV}/{engine}/{kind.lower()}" for engine in engines for kind in kinds[engine]}
    # Gateway 는 고른 엔진의 읽기 전용 시크릿만, 실행기는 고른 엔진(PostgreSQL · MySQL)의 조치 시크릿만 읽는다
    gateway, executor = c.cloud.live[NAMES["gateway"]], c.cloud.live[NAMES["executor"]]
    assert {name for name in gateway["imports"] if name.endswith("ReadonlySecretArn")} == \
        {f"{ENV}-{BASE_KEY[engine]}ReadonlySecretArn" for engine in engines}
    assert {name for name in executor["imports"] if name.endswith("ActionSecretArn")} == \
        {f"{ENV}-{BASE_KEY[engine]}ActionSecretArn" for engine in engines if engine != "sqlserver"}
    assert f"BootstrapResult: ok={len(engines)}" in output
    status = c.get("status")
    assert status["state"] == "deployed" and status["connection"]["ready"] is True
    # 조사 대상: 고른 엔진의 DB 와, 접두사가 같은 캐시뿐이다 (고르지 않은 엔진의 DB 는 접두사가 같아도 들어가지 않는다).
    # (엔진 하나만 있는 계정에서 새로 게시하면 기본 접두사가 그 DB 의 식별자 전체라서, 이름이 다른 캐시는 걸리지 않는다)
    cache = ["valkey"] if (PREFIX + "-valkey").startswith(prefix) else []
    assert sorted(target["engine"] for target in server.BE.targets) == sorted([*engines, *cache])
    if len(engines) == 1 and infra == "published" and others == "absent":
        assert prefix == aws.IDENTIFIERS[engines[0]] and not cache
    else:
        assert prefix == PREFIX and cache

    # 스택이 있는 동안에는 쓰는 엔진을 바꿀 수 없다 (더하는 것도, 빼는 것도)
    if others == "present" and unused:
        more = copy.deepcopy(draft)
        more["engines"][unused[0]] = True
        more["databases"][unused[0]] = aws.IDENTIFIERS[unused[0]]
        more["master_secrets"][unused[0]] = f"{PREFIX}/{unused[0]}/master"
        c.post("draft", {"draft": more})
        code, changed = c.call("GET", "/api/ai-deploy/plan")
        if code == 200:
            assert changed["blocking"] is True and "P20" in [check_id for check_id, _ in errors_of(changed)]
        else:
            assert code == 400 and {error["field"] for error in changed["errors"]} >= {f"engines.{unused[0]}"}
        c.post("draft", {"draft": draft})

    # 다시 실행: 같은 입력이면 같은 스택이 그대로 남는다
    ids = {name: stack["StackId"] for name, stack in c.cloud.live.items()}
    again = c.get("plan")
    assert errors_of(again) == []
    c.post("deploy", {"confirm": ENV, "digest": again["digest"]}, 202)
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded", result["summary"]
    assert {name: stack["StackId"] for name, stack in c.cloud.live.items()} == ids

    # 제거: 남는 DB 계정은 고른 엔진의 것뿐이다
    removal = c.get("removal-plan")
    assert errors_of(removal) == []
    users = [draft["db_users"]["readonly"], draft["db_users"]["action"]]
    shown = [{"engine": engine, "identifier": aws.IDENTIFIERS[engine], "users": users if engine != "sqlserver" else users[:1]}
             for engine in engines]
    assert removal["plan"]["retained"]["db_users"] == shown
    assert f"에이전트 계정 시크릿 {secrets}개 (복구 기간 없이 삭제)" in removal["plan"]["deletes"]
    if infra == "published":
        assert f"이 콘솔이 게시한 기반 Export {len(names)}개" in removal["plan"]["deletes"]
    c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 202)
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert result["retained"]["db_users"] == [
        {"engine": engine, "endpoint": aws.ENDPOINTS[engine], "users": users if engine != "sqlserver" else users[:1]}
        for engine in engines]
    assert set(c.cloud.live) == ({BASE_STACK} if infra == "existing" else set())
    status = c.get("status")
    assert status["state"] == "not_deployed" and status["retained"]["db_users"] == shown
    assert_nothing_leaks(c)


def test_integration__stacks_deployed_elsewhere_are_never_touched(console):
    """워크스테이션에서 배포한 스택(서비스 역할 없음, 배포 스택 없음)은 읽기 전용이다: 배포도 제거도 가져오기도 없다."""
    c = console("existing")
    workstation = {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "READONLY_USERNAME": "dbagent_readonly",
                   "ACTION_USERNAME": "dbagent_action", "ALARM_TRIGGER_STATE": "DISABLED"}
    for key in contract.STACK_KEYS:
        assert c.cloud.deploy_frozen(key, workstation) == 0
    before = list(c.cloud.mutations)
    status = c.get("status")
    assert status["state"] == "external" and status["deployment"] is None
    assert {row["ownership"] for row in status["stacks"] if row["exists"]} == {"external"}
    assert [name for name in ("deploy", "remove", "reconnect", "recover") if status["actions"][name]] == []
    draft = c.get("draft")["draft"]
    c.post("draft", {"draft": draft})
    preview = c.get("plan")
    assert preview["blocking"] is True and "P04" in [check_id for check_id, _ in errors_of(preview)]
    refused = c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 409)
    assert refused["code"] in ("state_conflict", "preflight_failed")
    assert c.call("GET", "/api/ai-deploy/removal-plan")[0] == 409
    assert c.post("remove", {"confirm": "delete " + ENV, "digest": "0" * 64}, 409)["code"] == "state_conflict"
    assert c.post("recover", {"confirm": ENV}, 409)["code"] == "state_conflict"
    assert c.cloud.mutations == before and c.jobs.records == []
    assert set(c.cloud.live) == {BASE_STACK, *(NAMES[key] for key in contract.STACK_KEYS)}
    assert "deployment.json" not in c.files() and server.BE is None
    assert_responses_leak_nothing(c)


def test_integration__failed_step_stops_the_job_and_rerun_recreates_the_rolled_back_stack(console):
    """실패한 단계에서 멈추고 이유를 보여 준다. '다시 실행' 은 롤백된 스택을 지우고 다시 만들어 끝까지 간다."""
    c = console("published")
    c.post("draft", {"draft": c.get("draft")["draft"]})
    started = c.post("deploy", {"confirm": ENV, "digest": c.get("plan")["digest"]}, 202)
    # 실제 오류 문장처럼 호출자 ARN 과 계정 ID 가 들어 있다: 결과·로그·응답으로 새면 안 된다
    reason = (f"Resource handler returned message: User: {ROLE_ARN} is not authorized to perform: "
              f"lambda:CreateFunction in account {ACCOUNT} (AccessDenied)")
    c.cloud.failures["gateway"] = ("DiagFunction", "AWS::Lambda::Function", reason)
    result, popen, output = c.run_job()
    assert (result["status"], result["failed_step"]) == ("failed", "gateway")
    assert steps_of(result) == {"guard": "succeeded", "deployer": "succeeded", "workspace": "succeeded",
                                "bootstrap": "succeeded", "gateway": "failed", "harness": "skipped",
                                "executor": "skipped", "workflow": "skipped", "verify": "skipped"}
    assert [call["key"] for call in popen.scripts()] == ["bootstrap", "gateway"]
    failed = next(step for step in result["steps"] if step["id"] == "gateway")
    assert failed["stack"]["status"] == "ROLLBACK_COMPLETE"
    assert [(event["logical_id"], event["status"]) for event in failed["events"]] == [("DiagFunction", "CREATE_FAILED")]
    shown_reason = failed["events"][0]["reason"]      # 결과 파일의 이벤트 문장은 계정 ID 를 가린 것이다
    assert ACCOUNT not in shown_reason and "***" in shown_reason and "AccessDenied" in shown_reason
    assert "StackOperationRole" in output            # 권한이 모자란 경우의 안내
    status = c.get("status")
    assert status["state"] == "incomplete" and status["job"]["last"]["status"] == "failed"
    rows = stack_rows(status)
    assert (rows["gateway"]["status"], rows["gateway"]["ownership"]) == ("ROLLBACK_COMPLETE", "owned")
    assert rows["bootstrap"]["ownership"] == "owned" and rows["harness"]["exists"] is False
    assert status["actions"]["deploy"] and status["actions"]["remove"] and not status["actions"]["reconnect"]
    assert server.BE is None
    shown = c.get("jobs/" + started["job_id"])
    assert shown["result"]["failed_step"] == "gateway" and shown["result"]["steps"][4]["events"]
    # 다시 실행: 롤백된 gateway 스택은 이 콘솔 것이므로 지우고 다시 만든다. 나머지는 그대로 이어 간다
    rolled_back = c.cloud.live[NAMES["gateway"]]["StackId"]
    kept = c.cloud.live[NAMES["bootstrap"]]["StackId"]
    again = c.get("plan")
    assert errors_of(again) == []
    before = len(c.cloud.mutations)
    c.post("deploy", {"confirm": ENV, "digest": again["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert c.cloud.mutations[before:] == [
        ("update", NAMES["deployer"]), ("deploy", NAMES["bootstrap"]), ("delete", NAMES["gateway"]),
        *(("deploy", NAMES[key]) for key in contract.STACK_KEYS[1:])]
    assert c.cloud.dead[rolled_back]["StackStatus"] == "DELETE_COMPLETE"
    assert c.cloud.live[NAMES["gateway"]]["StackId"] != rolled_back
    assert c.cloud.live[NAMES["bootstrap"]]["StackId"] == kept
    status = c.get("status")
    assert status["state"] == "deployed" and status["connection"]["ready"] is True and server.BE is not None
    record = json.loads(c.files()["deployment.json"])
    assert record["started"] == list(contract.MANAGED_KEYS) and len(record["tokens"]) == 2
    assert record["stack_ids"]["gateway"] == c.cloud.live[NAMES["gateway"]]["StackId"]
    assert_nothing_leaks(c)


@pytest.mark.parametrize("infra", ["existing", "published"])
def test_integration__lost_state_must_be_adopted_before_anything_can_be_removed(console, infra):
    """상태 디렉터리를 잃은 콘솔(호스트 교체): 스택은 이 기능이 만든 것이지만 이 콘솔의 기록이 없다.
    '이 콘솔로 가져오기' 를 확인 문구와 함께 실행하기 전에는 배포도 제거도 하지 못하고, 가져온 뒤에는 제거할 수 있다."""
    c = console(infra)
    c.post("draft", {"draft": c.get("draft")["draft"]})
    c.post("deploy", {"confirm": ENV, "digest": c.get("plan")["digest"]}, 202)
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded" and c.get("status")["state"] == "deployed"
    shutil.rmtree(c.state_dir)
    c.jobs = app_kit.FakeJobs()
    c.app.attach_jobs(c.jobs)
    before = list(c.cloud.mutations)
    # 기록이 없으면 여섯 스택 모두 "이 콘솔 기록 없음" 이다. 가져오기 말고는 아무것도 할 수 없다
    status = c.get("status")
    assert status["state"] == "recoverable" and status["deployment"] is None
    assert {row["ownership"] for row in status["stacks"] if row["exists"]} == {"unclaimed"}
    assert [name for name in ("deploy", "remove", "reconnect", "recover") if status["actions"][name]] == ["recover"]
    viewer = c.get("status", claims=app_kit.VIEWER)
    assert [name for name in ("deploy", "remove", "reconnect", "recover") if viewer["actions"][name]] == []
    assert c.call("GET", "/api/ai-deploy/removal-plan")[0] == 409
    assert c.post("remove", {"confirm": "delete " + ENV, "digest": "0" * 64}, 409)["code"] == "state_conflict"
    assert c.post("recover", {"confirm": "delete " + ENV}, 400)["code"] == "confirm_mismatch"
    assert c.call("POST", "/api/ai-deploy/recover", {"confirm": ENV}, claims=app_kit.VIEWER)[0] == 403
    assert not c.state_dir.exists()
    # 마법사로 초안을 다시 저장해도 배포는 시작되지 않는다 (기록 없는 스택 위에 덮어쓰지 않는다)
    proposed = c.get("draft")
    # 기록이 없어도 기본 초안은 배포 스택이 적어 둔 방식·접두사·서브넷을 낸다 (그 스택이 게시한 Export 를
    # "기존 인프라" 로 잘못 읽지 않는다)
    assert (proposed["draft"]["infra_mode"], proposed["draft"]["infra_prefix"]) == (infra, PREFIX)
    assert proposed["draft"]["network"]["subnet_ids"] == ([] if infra == "existing" else [aws.SUBNET_A, aws.SUBNET_B])
    assert proposed["errors"] == [] and proposed["derived"]["prefix_locked"] is True
    c.post("draft", {"draft": proposed["draft"]})
    code, preview = c.call("GET", "/api/ai-deploy/plan")
    assert code in (200, 409) and (code == 409 or preview["blocking"] is True)
    refused = c.post("deploy", {"confirm": ENV, "digest": preview["digest"] if code == 200 else "0" * 64}, 409)
    assert refused["code"] in ("state_conflict", "preflight_failed")
    assert c.jobs.records == [] and c.cloud.mutations == before and "deployment.json" not in c.files()
    # 가져오기: AWS 는 바꾸지 않고 기록만 만든다. 입력 기록이 없으므로 다시 실행은 못 하고, 다시 연결과 제거는 된다
    adopted = c.post("recover", {"confirm": ENV})
    assert adopted["state"] == "deployed" and adopted["deployment"]["recovered"] is True
    assert adopted["deployment"]["has_inputs"] is False and adopted["deployment"]["infra_mode"] == infra
    assert {row["ownership"] for row in adopted["stacks"] if row["exists"]} == {"owned"}
    assert c.cloud.mutations == before and c.jobs.records == []
    assert server.BE is not None and server.INFRA_PREFIX == PREFIX and adopted["connection"]["targets"] == 4
    status = c.get("status")
    assert (status["actions"]["deploy"], status["actions"]["remove"], status["actions"]["recover"]) == (False, True, False)
    assert c.call("GET", "/api/ai-deploy/plan")[0] == 409
    removal = c.get("removal-plan")
    assert errors_of(removal) == []
    c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 202)
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert set(c.cloud.live) == ({BASE_STACK} if infra == "existing" else set())
    # DB 계정 이름은 bootstrap 스택의 파라미터에서 읽어 남은 것으로 기록한다
    status = c.get("status")
    assert status["state"] == "not_deployed" and status["retained"]["buckets"] == [BUCKET]
    assert {name for row in status["retained"]["db_users"] for name in row["users"]} == \
        {"example_env_ro", "example_env_act"}
    assert_nothing_leaks(c)


def test_integration__real_job_process_fails_closed_when_it_cannot_reach_aws(console, tmp_path, monkeypatch):
    """대역이 아닌 작업 실행기와 러너 프로세스. App 이 쓴 요청 파일로 `python -m aideploy.runner` 가 실제로 뜨고,
    AWS 클라이언트를 만들지 못하면 아무것도 바꾸지 않은 채 실패를 기록하며, 종료 콜백이 그 결과를 배포 기록에 남긴다."""
    c = console("published")
    # 러너 프로세스 안에서만: boto3 클라이언트를 만들면 계정 ID 와 ARN 이 든 문장으로 실패한다 (AWS 에 닿지 않는다)
    offline = tmp_path / "offline"
    offline.mkdir()
    (offline / "sitecustomize.py").write_text(
        "import boto3\n"
        f"def denied(*args, **kwargs): raise AssertionError('AWS is disabled for {ROLE_ARN} in account {ACCOUNT}')\n"
        "boto3.Session.client = denied\nboto3.Session.resource = denied\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(offline))
    c.app.attach_jobs(None)                          # 첫 POST deploy 가 실제 JobRunner 를 만든다
    threads = set(threading.enumerate())
    c.post("draft", {"draft": c.get("draft")["draft"]})
    assert not (c.state_dir / "jobs").exists()
    started = c.post("deploy", {"confirm": ENV, "digest": c.get("plan")["digest"]}, 202)
    assert contract.JOB_ID_RE.fullmatch(started["job_id"])
    until, job = time.monotonic() + 60, {}
    while time.monotonic() < until:
        job = c.get("jobs/" + started["job_id"])
        if job["status"] != "running" and c.get("status")["job"]["current"] is None:
            break
        time.sleep(0.05)
    assert (job["status"], job["exit_code"]) == ("failed", runner.EXIT_FAILED), job
    assert job["kind"] == contract.JOB_KINDS["deploy"] and job["by"] == app_kit.FakeWeb.who(app_kit.INSTALLER)
    assert (job["result"]["status"], job["result"]["steps"], job["result"]["failed_step"]) == ("failed", [], None)
    while time.monotonic() < until and not set(threading.enumerate()) <= threads:
        time.sleep(0.05)
    assert set(threading.enumerate()) <= threads             # 로그를 옮기던 스레드가 남지 않는다
    # 로그에는 오류의 종류만 있다: 문장(계정 ID, ARN)은 없다
    log = c.get(f"jobs/{started['job_id']}/log?offset=0")["text"]
    assert "-m aideploy.runner --request " in log and "AssertionError" in log
    assert "AWS is disabled" not in log and ACCOUNT not in log and ":role/" not in log
    # 아무것도 바뀌지 않았고, 실패가 기록됐고, 다시 실행할 수 있다
    assert c.cloud.mutations == [] and server.BE is None
    assert not jobs_mod.lock_held(c.app.store.path("lock"))
    status = c.get("status")
    assert status["state"] == "not_deployed" and status["deployment"]["phase"] == "failed"
    assert status["job"]["orphan"] is False and status["job"]["last"]["status"] == "failed"
    assert status["actions"]["deploy"] is True and errors_of(c.get("plan")) == []
    files = assert_nothing_leaks(c)
    record = json.loads(files["deployment.json"])
    assert record["phase"] == "failed" and record["last_job"] == started["job_id"]     # 종료 콜백이 디스크에 남긴 것
    request_id = record["last_request"]
    assert {f"requests/{request_id}.json", f"results/{request_id}.json", f"jobs/{started['job_id']}.json",
            f"jobs/{started['job_id']}.log"} <= set(files)


# ───────────────────────────── 계획이 만든 요청과 러너의 검사 ─────────────────────────────

@pytest.mark.parametrize("infra", ["existing", "published"])
def test_integration__request_built_by_the_plan_passes_the_runner_validation(console, infra):
    c = console(infra)
    app = c.app
    facts = app.discovery.facts(ENV, PREFIX, refresh=True)
    draft, errors = app.model.validate_draft(app.model.default_draft(app.ctx, facts, []), app.ctx)
    assert errors == []
    inputs, errors = app.model.resolve(draft, facts, app.ctx, None, [])
    assert errors == [] and inputs["resolved"]["infra_mode"] == infra
    plan = app.plan.build_plan(inputs, facts, app.ctx, None)
    request_id = "0123456789abcdef0123456789abcdef"
    starting = {"deployment_id": "20261118T031500Z-1a2b3c", "tokens": [request_id]}      # 첫 배포의 기록 (서버가 만든다)
    request = app.plan.build_request(plan, inputs, facts, app.ctx, starting, request_id=request_id,
                                     requested_by="cognito:operator@example.com#0a1b2c3d", now="2026-11-18T03:15:00Z")
    assert request["expect"]["tokens"] == [request_id]
    assert [step["id"] for step in request["steps"]] == list(contract.STACK_KEYS)
    assert request["deployer_stack"]["parameters"]["PublishInfraExports"] == ("true" if infra == "published" else "false")
    path = app.store.write_request(request)
    runner.validate_request(request, path)
    runner.validate_request(json.loads(Path(path).read_text(encoding="utf-8")), path)      # 디스크에 쓴 그대로도
    # 러너의 검사가 실제로 보고 있다는 확인: 같은 요청을 한 군데씩 망가뜨리면 거부한다
    for damage in (lambda r: r["paths"].update(work_dir=str(c.state_dir)),
                   lambda r: r["steps"][0]["env"].update(MODEL_ID="example"),
                   lambda r: r["steps"][0]["env"].update(VPC_CIDR="100.64.0.0/16; true"),
                   lambda r: r["steps"][1].update(script="ai-agent/appsignals-mcp/deploy.sh"),
                   lambda r: r["deployer_stack"].update(name=ENV + "-console"),
                   lambda r: r["expect"].update(tokens=[])):
        broken = copy.deepcopy(request)
        damage(broken)
        with pytest.raises(ValueError):
            runner.validate_request(broken, path)
    # 배포 스택 템플릿이 선언한 파라미터와 요청이 보내는 파라미터가 같고, 값이 템플릿의 패턴을 지킨다
    declared = template_of(REPO / request["deployer_stack"]["template"])["Parameters"]
    assert set(request["deployer_stack"]["parameters"]) == set(declared)
    for name, value in request["deployer_stack"]["parameters"].items():
        assert re.fullmatch(declared[name]["AllowedPattern"], value), name


# ───────────────────────────── 검토에서 나온 경우들 ─────────────────────────────

RECORD_KEYS = {"schema", "deployment_id", "generation", "env_name", "region", "account_id", "infra_prefix",
               "infra_mode", "phase", "inputs", "run_version", "plan_digest", "created", "updated", "stack_ids",
               "started", "tokens", "role_arn", "last_job", "last_request", "retained_buckets", "connection",
               "recovered"}
APP_ENVIRONMENT = "eks:example-eks/shop"


def deploy_once(c: Console, draft: dict | None = None):
    """저장된(또는 제안된) 초안으로 배포 작업 하나를 끝까지 돌린다. → (POST deploy 의 응답, 결과, popen)."""
    c.post("draft", {"draft": draft or c.get("draft")["draft"]})
    preview = c.get("plan")
    assert errors_of(preview) == [], errors_of(preview)
    started = c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    return started, result, popen


def check_of(preview: dict, check_id: str) -> dict:
    return next(check for check in preview["checks"] if check["id"] == check_id)


def test_integration__the_record_written_at_deploy_has_the_specified_shape_and_a_rerun_continues_it(console):
    """배포 기록(SPEC 13.8)은 서버가 POST deploy 에서 한 곳에서만 만든다."""
    c = console("existing")
    c.post("draft", {"draft": c.get("draft")["draft"]})
    started = c.post("deploy", {"confirm": ENV, "digest": c.get("plan")["digest"]}, 202)
    first = json.loads((c.state_dir / "deployment.json").read_text())
    assert set(first) == RECORD_KEYS
    assert first["deployment_id"] == started["deployment_id"] and contract.JOB_ID_RE.fullmatch(first["deployment_id"])
    assert (first["phase"], first["generation"], first["run_version"], first["recovered"]) == ("deploying", 1, 1, False)
    assert first["tokens"] == [first["last_request"]] and first["started"] == []
    assert first["stack_ids"] == {key: None for key in contract.MANAGED_KEYS}
    assert first["created"] == first["updated"] and "resolved" not in first["inputs"]
    assert ":secret:" not in json.dumps(first)                    # 시크릿 ARN 은 기록하지 않는다 (이름만)
    request = json.loads((c.state_dir / "requests" / (first["last_request"] + ".json")).read_text())
    assert request["deployment_id"] == first["deployment_id"] and request["expect"]["tokens"] == first["tokens"]
    c.run_job()
    again = c.post("deploy", {"confirm": ENV, "digest": c.get("plan")["digest"]}, 202)
    second = json.loads((c.state_dir / "deployment.json").read_text())
    assert set(second) >= RECORD_KEYS and again["deployment_id"] == first["deployment_id"]
    assert second["created"] == first["created"] and second["tokens"] == [first["last_request"], second["last_request"]]
    assert second["generation"] == 1 and all(second["stack_ids"].values())
    c.run_job()


def test_integration__a_rerun_follows_the_deployed_workflow_and_never_switches_the_application_branch_by_itself(console):
    """다른 팀이 워크스테이션에서 Application Signals MCP 스택을 배포한 환경. 그쪽 절차에는 "Gateway 대상은 켰지만
    워크플로에는 아직(또는 더는) 분기가 없어야 하는" 구간이 있다. 이 화면의 다시 실행은 알림 이메일이나 알람 스위치를
    바꾸는 보통의 방법이므로, 그때 MCP 스택의 파라미터만 보고 분기를 켜면 그쪽의 게이트를 거치지 않게 된다."""
    c = console("existing")
    deploy_once(c)
    assert c.world.definition == aws.state_machine(app_branch=False)
    plain = c.get("plan")
    assert check_of(plain, "P17")["severity"] == "ok" and plain["plan"]["appsignals"]["mcp_stack"] is False
    reads = lambda: [op for op, _ in c.session.clients["stepfunctions"].calls if op == "describe_state_machine"]  # noqa: E731
    assert reads() == []                                            # MCP 스택이 없으면 상태 머신 정의를 읽지 않는다

    # (1) 대상을 켠 뒤, 워크플로를 배포하기 전: 분기는 아직 없다 → 넘기지 않는다
    c.cloud._add(ENV + "-appsignals-mcp", parameters={"EnvName": ENV, "EnableGatewayTarget": "true",
                                                      "AllowedEnvironments": APP_ENVIRONMENT},
                 outputs={}, exports={}, imports={ENV + "-GatewayId"})
    preview = c.get("plan")
    check = check_of(preview, "P17")
    assert check["severity"] == "warning" and "분기가 없습니다" in check["detail"] and "다시 빌드" in check["detail"]
    assert preview["blocking"] is False
    assert preview["plan"]["appsignals"] == {"mcp_stack": True, "preserved_environment": None, "blocked": False}
    assert "APP_SIGNALS_ENVIRONMENT" not in preview["plan"]["parameters"]["workflow"]
    c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded"
    workflow = next(call for call in popen.scripts() if call["key"] == "workflow")
    assert "APP_SIGNALS_ENVIRONMENT" not in workflow["env"]
    assert c.world.definition == aws.state_machine(app_branch=False)          # 분기는 켜지지 않았다

    # (2) 그쪽이 워크플로에 분기를 넣었다 (워크스테이션, 그쪽의 게이트를 거쳐): 다시 실행은 그대로 둔다
    workstation = {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "ALARM_TRIGGER_STATE": "DISABLED"}
    assert c.cloud.deploy_frozen("workflow", {**workstation, "APP_SIGNALS_ENVIRONMENT": APP_ENVIRONMENT}) == 0
    preview = c.get("plan")
    check = check_of(preview, "P17")
    assert check["severity"] == "warning" and "APP_SIGNALS_ENVIRONMENT=" + APP_ENVIRONMENT in check["detail"]
    assert "이 콘솔 릴리스의 소스로 다시 빌드" in check["detail"] and preview["blocking"] is False
    assert preview["plan"]["appsignals"] == {"mcp_stack": True, "preserved_environment": APP_ENVIRONMENT, "blocked": False}
    c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, _ = c.run_job()
    workflow = next(call for call in popen.scripts() if call["key"] == "workflow")
    assert result["status"] == "succeeded" and workflow["env"]["APP_SIGNALS_ENVIRONMENT"] == APP_ENVIRONMENT
    assert c.world.definition == aws.state_machine(app_branch=True)

    # (3) 그쪽이 워크플로를 되돌렸다 (분기 없음), MCP 는 아직 되돌리기 전: 다시 실행이 분기를 되살리지 않는다
    assert c.cloud.deploy_frozen("workflow", workstation) == 0
    preview = c.get("plan")
    assert check_of(preview, "P17")["severity"] == "warning" and preview["blocking"] is False
    assert "APP_SIGNALS_ENVIRONMENT" not in preview["plan"]["parameters"]["workflow"]
    c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded" and c.world.definition == aws.state_machine(app_branch=False)

    # (4) 분기가 있는데 지킬 수 없다 (대상이 꺼졌다), 또는 분기가 있는지 읽지 못했다: 막는다
    assert c.cloud.deploy_frozen("workflow", {**workstation, "APP_SIGNALS_ENVIRONMENT": APP_ENVIRONMENT}) == 0
    c.cloud.live[ENV + "-appsignals-mcp"]["parameters"]["EnableGatewayTarget"] = "false"
    for definition in (c.world.definition, "not a definition"):
        c.world.definition = definition
        preview = c.get("plan")
        assert preview["blocking"] is True and "P17" in [check_id for check_id, _ in errors_of(preview)]
        assert "워크스테이션" in check_of(preview, "P17")["detail"]
        refused = c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 409)
        assert refused["code"] == "preflight_failed"
    assert len(c.jobs.records) == 4 and reads()
    # 제거는 그 스택이 있는 동안 막힌다 (gateway 의 Export 를 가져간다)
    removal = c.get("removal-plan")
    assert removal["blocking"] is True and "R03" in [check_id for check_id, _ in errors_of(removal)]
    assert_nothing_leaks(c)


# ───────────────────────────── 서비스 조사 (선택 스택) ─────────────────────────────

TOOL = contract.APPSIGNALS_KEY
TOOL_NAME = contract.stack_name(ENV, TOOL)
APP_NAMES = ["shop-web", "shop-api"]


def reporting_console(console, tmp_path, monkeypatch) -> Console:
    """설치 마법사가 EKS 를 배포했고 그 클러스터의 서비스 둘이 Application Signals 에 보고하는 콘솔."""
    aws.install_cluster(monkeypatch, tmp_path)
    c = console("existing")
    c.world.app_summaries = [aws.service_summary(name, APP_ENVIRONMENT) for name in APP_NAMES] + [
        aws.service_summary("coredns", "eks:example-eks/kube-system", metrics=False),      # 계측되지 않은 워크로드
        aws.service_summary("other-web", "eks:other-eks/shop")]                            # 다른 클러스터
    monkeypatch.setattr(server, "APP_SERVICES_STATE", c.state_dir / "app_services.json")   # main() 이 정하는 자리
    return c


def with_services(draft: dict, enabled: bool = True, services=None) -> dict:
    return {**draft, "app_services": {"enabled": enabled, "environment": APP_ENVIRONMENT,
                                      "services": list(APP_NAMES if services is None else services)}}


def test_integration__service_investigation_is_deployed_checked_into_the_workflow_switched_off_and_removed(
        console, tmp_path, monkeypatch):
    c = reporting_console(console, tmp_path, monkeypatch)
    release_list = CONSOLE.parent / "workflow" / "app_services.json"
    listed = c.state_dir / "app_services.json"

    # 1. 마법사: 보고된 서비스가 후보로 나온다 (자동 발견만 된 워크로드와 다른 클러스터의 서비스는 없다)
    inventory = c.get("inventory")["app_services"]
    assert inventory == {"cluster": "example-eks", "readable": True, "error": None, "stack": "absent",
                         "stack_name": TOOL_NAME, "max_services": contract.MAX_APP_SERVICES,
                         "candidates": [{"environment": APP_ENVIRONMENT, "namespace": "shop",
                                         "services": sorted(APP_NAMES)}]}
    proposed = c.get("draft")["draft"]
    assert proposed["app_services"] == {"enabled": False, "environment": "", "services": []}       # 기본은 꺼져 있다
    draft = with_services(proposed)
    saved = c.post("draft", {"draft": draft})
    assert saved["errors"] == [] and saved["derived"]["app_services_mode"] == "deploy"

    # 2. 미리보기: 도구 스택이 workflow 앞에 있고, 무엇을 하는지 P17 이 말한다
    preview = c.get("plan")
    assert errors_of(preview) == [] and preview["blocking"] is False
    assert [row["key"] for row in preview["plan"]["stacks"]] == ["deployer", "bootstrap", "gateway", "harness", "executor",
                                                                 TOOL, "workflow"]
    assert preview["plan"]["app_services"] == {"mode": "deploy", "environment": APP_ENVIRONMENT, "namespace": "shop",
                                               "services": APP_NAMES}
    check = check_of(preview, "P17")
    assert check["severity"] == "ok" and TOOL_NAME in check["detail"] and "서비스 2개" in check["detail"]

    # 3. 배포: 다섯 스택 + 도구 스택. 도구는 gateway 뒤, workflow 앞에서 배포 전용 역할로 만들어진다
    started = c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, output = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.deploy_steps("deploy")}
    order = ["bootstrap", "gateway", "harness", "executor", TOOL, "workflow"]
    assert [call["key"] for call in popen.scripts()] == order
    assert c.cloud.mutations == [("create", NAMES["deployer"])] + [
        ("deploy", contract.stack_name(ENV, key)) for key in order]
    by_key = {call["key"]: call for call in popen.scripts()}
    tool_env = by_key[TOOL]["env"]
    assert (tool_env["APP_SIGNALS_ENVIRONMENT"], tool_env["APP_SIGNALS_SERVICES"]) == (APP_ENVIRONMENT, "shop-web,shop-api")
    assert by_key["workflow"]["env"]["APP_SIGNALS_ENVIRONMENT"] == APP_ENVIRONMENT
    for call in popen.scripts():
        assert call["env"]["AI_DEPLOY_STACKS"] == ",".join([*(NAMES[k] for k in contract.STACK_KEYS), TOOL_NAME])
        assert "planted" not in json.dumps(call["env"])
    work = c.state_dir / "work" / started["deployment_id"]
    assert Path(by_key[TOOL]["argv"][1]) == work / "src" / contract.SCRIPTS[TOOL]
    tool = c.cloud.live[TOOL_NAME]
    assert tool["role"] == ROLE_ARN and tool["imports"] == {ENV + "-ArtifactsBucket", ENV + "-GatewayId"}
    assert f"[1/{len(contract.deploy_steps('deploy'))}] " in output and "조사 대상 서비스 2개" in output
    # 워크플로 빌드가 읽는 서비스 목록은 작업 사본에만 쓴다 (릴리스 폴더의 기본값은 그대로다)
    in_copy = json.loads((work / "src" / contract.APP_SERVICES_FILE).read_text(encoding="utf-8"))
    assert (in_copy["namespace"], [s["name"] for s in in_copy["services"]]) == ("shop", APP_NAMES)
    assert json.loads(release_list.read_text(encoding="utf-8"))["services"] == []
    assert c.world.definition == aws.state_machine(app_branch=True)           # 애플리케이션 분기가 들어갔다

    # 4. 배포 뒤: 조사 대상 서비스 목록이 상태 디렉터리에 있고, 콘솔은 그 파일을 읽는다. 도구 스택은 이 콘솔의 것이다
    assert json.loads(listed.read_text(encoding="utf-8")) == in_copy and server.app_services_path() == listed
    status = c.get("status")
    assert status["state"] == "deployed"
    row = stack_rows(status)[TOOL]
    assert (row["exists"], row["ownership"], row["managed"]) == (True, "owned", True)
    record = json.loads(c.files()["deployment.json"])
    assert record["stack_ids"][TOOL] == tool["StackId"] and record["started"] == [*contract.MANAGED_KEYS, TOOL]
    assert record["inputs"]["app_services"] == draft["app_services"]
    assert c.get("inventory")["app_services"]["stack"] == "owned"

    # 5. 다시 실행: 같은 스택을 고친다. 그 사이 보고가 끊긴 서비스도 그대로 둘 수 있다
    c.world.app_summaries = []
    assert c.get("inventory")["app_services"]["candidates"] == [
        {"environment": APP_ENVIRONMENT, "namespace": "shop", "services": sorted(APP_NAMES)}]
    again = c.get("plan")
    assert errors_of(again) == [] and "고치고" in check_of(again, "P17")["detail"]
    assert next(r for r in again["plan"]["stacks"] if r["key"] == TOOL)["operation"] == "update"
    before = len(c.cloud.mutations)
    c.post("deploy", {"confirm": ENV, "digest": again["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded", result["summary"]
    assert c.cloud.mutations[before:] == [("update", NAMES["deployer"])] + [
        ("deploy", contract.stack_name(ENV, key)) for key in order]
    assert c.cloud.live[TOOL_NAME]["StackId"] == tool["StackId"] and listed.is_file()

    # 6. 옵션을 끈다: 분기를 뺀 workflow 를 배포한 뒤에 도구 스택을 지운다
    saved = c.post("draft", {"draft": with_services(draft, enabled=False)})
    assert saved["errors"] == [] and saved["derived"]["app_services_mode"] == "remove"
    off = c.get("plan")
    assert errors_of(off) == [] and check_of(off, "P17")["severity"] == "warning"
    assert [(r["key"], r["operation"]) for r in off["plan"]["stacks"]][-2:] == [("workflow", "update"), (TOOL, "delete")]
    before = len(c.cloud.mutations)
    c.post("deploy", {"confirm": ENV, "digest": off["digest"]}, 202)
    result, popen, output = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.deploy_steps("remove")}
    assert [call["key"] for call in popen.scripts()] == list(contract.STACK_KEYS)          # 도구의 스크립트는 돌지 않는다
    assert c.cloud.mutations[before:] == [("update", NAMES["deployer"])] + [
        ("deploy", NAMES[k]) for k in contract.STACK_KEYS] + [("delete", TOOL_NAME)]
    workflow_env = next(call for call in popen.scripts() if call["key"] == "workflow")["env"]
    assert "APP_SIGNALS_ENVIRONMENT" not in workflow_env and TOOL_NAME not in workflow_env["AI_DEPLOY_STACKS"]
    assert TOOL_NAME not in c.cloud.live and c.world.definition == aws.state_machine(app_branch=False)
    assert not listed.exists() and server.app_services_path() == release_list
    record = json.loads(c.files()["deployment.json"])
    assert TOOL not in record["stack_ids"] and TOOL not in record["started"] and record["phase"] == "deployed"
    row = stack_rows(c.get("status"))[TOOL]
    assert (row["exists"], row["ownership"], row["managed"]) == (False, "absent", False)
    assert c.get("status")["state"] == "deployed"

    # 7. 다시 켠 뒤 전체 제거: 도구 스택을 맨 먼저 지운다 (gateway · bootstrap 의 Export 를 가져가는 쪽이다)
    c.world.app_summaries = [aws.service_summary(name, APP_ENVIRONMENT) for name in APP_NAMES]
    deploy_once(c, with_services(draft, services=["shop-web"]))
    assert json.loads(listed.read_text(encoding="utf-8"))["services"] == [{"name": "shop-web", "depends_on": [], "stores": []}]
    removal = c.get("removal-plan")
    assert errors_of(removal) == [] and check_of(removal, "R03")["severity"] == "ok"
    expected = [TOOL_NAME, *(NAMES[key] for key in contract.REMOVE_STEPS if key in contract.MANAGED_KEYS)]
    assert [r["name"] for r in removal["plan"]["stacks"]] == expected
    before = len(c.cloud.mutations)
    c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 202)
    result, _, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert steps_of(result) == {step: "succeeded" for step in contract.remove_steps(True)}
    assert c.cloud.mutations[before:] == [("update", NAMES["deployer"])] + [("delete", name) for name in expected]
    assert set(c.cloud.live) == {BASE_STACK} and not listed.exists()
    assert c.get("status")["state"] == "not_deployed"
    files = assert_nothing_leaks(c)
    assert "app_services.json" not in files


def test_integration__a_tool_stack_made_elsewhere_blocks_the_option_and_is_never_touched(console, tmp_path, monkeypatch):
    """워크스테이션에서 만든 같은 이름의 스택(서비스 역할 없음)이 있으면 서비스 조사를 켤 수 없다. 꺼 둔 배포는 예전처럼
    그 스택을 읽기만 하고, 제거는 그 스택이 있는 동안 막힌다."""
    c = reporting_console(console, tmp_path, monkeypatch)
    _, _, _ = deploy_once(c)
    elsewhere = c.cloud._add(TOOL_NAME, parameters={"EnvName": ENV, "EnableGatewayTarget": "true",
                                                    "AllowedEnvironments": APP_ENVIRONMENT},
                             outputs={}, exports={}, imports={ENV + "-GatewayId", ENV + "-ArtifactsBucket"})
    before = copy.deepcopy(elsewhere)
    assert c.get("inventory")["app_services"]["stack"] == "external"
    row = stack_rows(c.get("status"))[TOOL]
    assert (row["exists"], row["ownership"], row["managed"]) == (True, "external", False)
    draft = c.get("draft")["draft"]
    refused = c.post("draft", {"draft": with_services(draft)})
    assert [e["field"] for e in refused["errors"]] == ["app_services.enabled"] and TOOL_NAME in refused["errors"][0]["message"]
    assert refused["derived"]["app_services_mode"] is None
    code, body = c.call("GET", "/api/ai-deploy/plan")
    assert code == 400 and [e["field"] for e in body["errors"]] == ["app_services.enabled"]
    jobs = len(c.jobs.records)
    # 꺼 둔 배포: 그 스택을 다루는 단계가 없고, 스택은 그대로다
    started, result, popen = deploy_once(c, with_services(draft, enabled=False))
    assert steps_of(result) == {step: "succeeded" for step in contract.DEPLOY_STEPS}
    assert TOOL not in [call["key"] for call in popen.scripts()] and len(c.jobs.records) == jobs + 1
    assert c.cloud.live[TOOL_NAME] == before and ("delete", TOOL_NAME) not in c.cloud.mutations
    assert not (c.state_dir / "app_services.json").exists()
    removal = c.get("removal-plan")
    assert removal["blocking"] is True and "R03" in [check_id for check_id, _ in errors_of(removal)]
    assert TOOL_NAME not in [r["name"] for r in removal["plan"]["stacks"]]
    assert c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 409)["code"] == "preflight_failed"
    assert c.cloud.live[TOOL_NAME] == before
    assert_nothing_leaks(c)


def test_integration__a_failed_check_of_the_tool_leaves_the_workflow_untouched_and_a_rerun_continues(
        console, tmp_path, monkeypatch):
    """도구 단계가 실패하면 (런타임 점검 실패 등) workflow 는 배포하지 않는다: 분기가 도구 없이 켜지지 않는다."""
    c = reporting_console(console, tmp_path, monkeypatch)
    deploy_once(c)                                                             # 서비스 조사 없이 배포돼 있다
    draft = with_services(c.get("draft")["draft"])
    c.post("draft", {"draft": draft})
    preview = c.get("plan")
    assert errors_of(preview) == []
    c.cloud.failures[TOOL] = ("McpRuntime", "AWS::BedrockAgentCore::Runtime", "Resource handler returned message: denied")
    c.post("deploy", {"confirm": ENV, "digest": preview["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "failed" and result["failed_step"] == TOOL
    assert [call["key"] for call in popen.scripts()][-1] == TOOL               # workflow 스크립트는 돌지 않았다
    assert c.world.definition == aws.state_machine(app_branch=False)
    assert c.cloud.live[TOOL_NAME]["StackStatus"] == "ROLLBACK_COMPLETE"
    assert not (c.state_dir / "app_services.json").exists()                    # 끝나지 않은 배포는 목록을 적지 않는다
    status = c.get("status")
    row = stack_rows(status)[TOOL]
    assert (row["ownership"], row["managed"]) == ("owned", True)               # 만들기 시작한 것은 이 콘솔의 것이다
    # 다시 실행: 롤백된 도구 스택을 지우고 다시 만든 뒤 workflow 까지 간다
    again = c.get("plan")
    assert errors_of(again) == [] and next(r for r in again["plan"]["stacks"] if r["key"] == TOOL)["operation"] == "recreate"
    before = len(c.cloud.mutations)
    c.post("deploy", {"confirm": ENV, "digest": again["digest"]}, 202)
    result, popen, _ = c.run_job()
    assert result["status"] == "succeeded", (result["summary"], [s for s in result["steps"] if s["detail"]])
    assert ("delete", TOOL_NAME) in c.cloud.mutations[before:] and c.cloud.live[TOOL_NAME]["StackStatus"] == "CREATE_COMPLETE"
    assert c.world.definition == aws.state_machine(app_branch=True) and (c.state_dir / "app_services.json").is_file()


def finish_without_callback(c: Console) -> dict:
    """러너는 끝까지 돌았지만 서버의 종료 콜백은 돌지 못했다 (마지막 삭제 중에 콘솔이 멈췄다가 다시 켜진 경우)."""
    job = c.jobs.records[0]
    request = json.loads(Path(job["argv"][5]).read_text(encoding="utf-8"))
    out = io.StringIO()
    result = runner.run(request, job["argv"][5], cfn=cfn_mod.Cfn(c.cloud, sleep=c.clock.sleep, clock=c.clock),
                        sts=c.session.client("sts"), events=c.session.client("events"),
                        sfn=c.session.client("stepfunctions"), popen=ScriptPopen(c.cloud), clock=c.clock,
                        sleep=c.clock.sleep, out=out)
    c.logs.append((job, out.getvalue()))
    c.jobs.callbacks.pop(job["id"])
    job.update(status="interrupted", ended="2026-11-18T03:27:05Z")
    c.jobs.current = None
    return result


@pytest.mark.parametrize("how", ["callback_lost", "deleted_outside"])
def test_integration__db_accounts_left_behind_are_remembered_even_when_the_removal_was_never_recorded(console, how):
    """제거가 끝났는데 종료 콜백이 기록을 history/ 로 옮기지 못했거나, 스택을 콘솔 밖에서 지웠다. DB 계정은 DB 에 남아 있다:
    고정된 부트스트랩은 남아 있는 계정의 비밀번호를 바꾸지 않고 실패하므로, 다음 배포가 같은 이름을 쓰면 안 된다."""
    c = console("existing")
    started, _, _ = deploy_once(c)
    draft = c.get("draft")["draft"]
    users = [draft["db_users"]["readonly"], draft["db_users"]["action"]]
    if how == "callback_lost":
        removal = c.get("removal-plan")
        c.post("remove", {"confirm": "delete " + ENV, "digest": removal["digest"]}, 202)
        assert finish_without_callback(c)["status"] == "succeeded"
    else:
        for key in [key for key in contract.REMOVE_STEPS if key in contract.MANAGED_KEYS]:
            c.cloud.delete_stack(StackName=c.cloud.live[NAMES[key]]["StackId"])
        # 콘솔은 스택 조회를 2초, 그 밖의 조회를 5초 동안 기억한다. 시험은 기다리지 않고 다음 조회를 새로 읽게 한다
        c.app._stacks_cache, c.app._facts_stale = None, True      # noqa: SLF001
    assert set(c.cloud.live) == {BASE_STACK}
    assert (c.state_dir / "deployment.json").exists() and not (c.state_dir / "history").exists()
    before = app_kit.tree(c.state_dir)

    # 상태: 배포되지 않음. 남은 계정은 DB 식별자와 함께 보인다 (설치 권한이 있는 사용자에게만)
    status = c.get("status")
    assert status["state"] == "not_deployed" and status["deployment"] is None and status["actions"]["deploy"] is True
    assert status["actions"]["remove"] is False
    assert status["retained"]["db_users"] == [
        {"engine": engine, "identifier": aws.IDENTIFIERS[engine], "users": users if engine != "sqlserver" else users[:1]}
        for engine in aws.ENGINES]
    assert c.get("status", claims=app_kit.VIEWER)["retained"] is None
    # 저장된 초안은 지난 배포의 계정 이름을 쓰고 있다: 입력 오류로 알려 주고, 미리보기는 만들어지지 않는다
    shown = c.get("draft")
    assert {error["field"] for error in shown["errors"]} == {"db_users.readonly", "db_users.action"}
    assert all("남긴 계정" in error["message"] for error in shown["errors"])
    code, blocked = c.call("GET", "/api/ai-deploy/plan")
    assert code == 400 and {error["field"] for error in blocked["errors"]} == {"db_users.readonly", "db_users.action"}
    next_users = {"readonly": users[0] + "_g2", "action": users[1] + "_g2"}
    assert c.get("inventory")["defaults"]["db_users"] == next_users
    assert app_kit.tree(c.state_dir) == before                    # 읽기만 했다: 아무것도 쓰지 않았다

    # 다음 배포: 기록을 history/ 로 옮기고 새 배포(다음 세대)로 시작한다
    again, _, _ = deploy_once(c, {**draft, "db_users": next_users})
    assert again["deployment_id"] != started["deployment_id"]
    archived = json.loads((c.state_dir / "history" / f"{started['deployment_id']}.json").read_text())
    assert [(row["engine"], row["users"]) for row in archived["retained"]["db_users"]] == [
        (engine, users if engine != "sqlserver" else users[:1]) for engine in aws.ENGINES]
    assert archived["removed"]["found"] == "stacks_absent" and archived["inputs"]["db_users"] == draft["db_users"]
    record = json.loads((c.state_dir / "deployment.json").read_text())
    assert record["generation"] == 2 and record["inputs"]["db_users"] == next_users
    status = c.get("status")
    assert status["state"] == "deployed" and status["deployment"]["generation"] == 2
    assert_nothing_leaks(c)


def test_integration__model_and_preflight_agree_on_what_a_security_group_admits():
    """기본 서브넷 제안(model.default_subnets)과 사전 확인 P10 이 같은 규칙 하나(model.admits)로 판단한다.
    둘이 어긋나면 마법사가 골라 준 서브넷을 미리보기가 막는다."""
    from aideploy import model as model_mod
    assert preflight.admits is model_mod.admits

    def rule(protocol, low, high, *cidrs, groups=()):
        return {"protocol": protocol, "from": low, "to": high, "cidrs": list(cidrs), "groups": list(groups)}

    subnet = "100.64.11.0/24"
    cases = [
        ([], 5432, subnet, False),
        ([rule("tcp", 5432, 5432, subnet)], 5432, subnet, True),
        ([rule("tcp", 5432, 5432, subnet)], 3306, subnet, False),                       # 다른 포트
        ([rule("tcp", 1024, 2048, "100.64.0.0/16")], 1433, subnet, True),               # 포트 범위, 더 넓은 CIDR
        ([rule("tcp", 1024, 2048, "100.64.0.0/16")], 5432, subnet, False),
        ([rule("all", None, None, subnet)], 3306, subnet, True),                        # 모든 프로토콜은 포트를 가리지 않는다
        ([rule("udp", 5432, 5432, "100.64.0.0/16")], 5432, subnet, False),
        ([rule("tcp", 5432, 5432, "100.64.11.0/25"), rule("tcp", 5432, 5432, "100.64.11.128/25")], 5432, subnet, True),
        ([rule("tcp", 5432, 5432, "100.64.11.0/25")], 5432, subnet, False),             # 절반만 받는다
        ([rule("tcp", 5432, 5432, groups=("sg-0ccc0ccc0ccc0ccc0",))], 5432, subnet, False),      # 그룹 참조는 세지 않는다
        ([rule("tcp", None, None, "100.64.0.0/16")], 5432, subnet, False),              # 포트 범위가 없는 tcp 규칙
        ([rule("tcp", 5432, 5432, "not-a-cidr", "2001:db8::/32")], 5432, subnet, False),
        ([rule("-1", None, None, "100.64.0.0/16")], 5432, subnet, False),               # Facts 는 "all" 로 적는다
        ([rule("tcp", 5432, 5432, subnet)], 5432, "100.64.11.7/32", True),
        ([rule("tcp", 5432, 5432, subnet)], 5432, "100.64.11.0/23", False),             # 서브넷이 규칙보다 넓다
        ([rule("tcp", 5432, 5432, subnet)], 5432, "bad", False),
        ([rule("tcp", 5432, 5432, "2001:db8::/32")], 5432, "2001:db8::/48", False),     # IPv4 만 본다
    ]
    for rules, port, cidr, expected in cases:
        assert preflight.admits(rules, port, cidr) is expected, (rules, port, cidr)


def test_integration__published_mode_suggests_subnets_the_preview_accepts(console):
    """서버가 제안한 기본 서브넷(inventory.defaults.subnet_ids)을 그대로 쓰면 P10 이 통과한다. 보안 그룹이 받아 주지
    않는 서브넷이 섞여 있으면 제안에서 빠지고, 그것을 굳이 고르면 미리보기가 막는다."""
    c = console("published")
    extra = "subnet-0eee0eee0eee0eee0"
    c.world.subnets.append({"SubnetId": extra, "VpcId": aws.VPC, "AvailabilityZone": REGION + "c",
                            "CidrBlock": "100.64.31.0/24"})
    c.world.route_tables[0]["Associations"].append({"SubnetId": extra, "Main": False})      # NAT 경로가 있는 프라이빗 서브넷
    c.world.security_groups[0]["IpPermissions"] = [aws.permission("tcp", 5432, cidrs=(aws.CIDR_A, aws.CIDR_B))]
    network = c.get("inventory/network?vpc_id=" + aws.VPC)
    assert [s["id"] for s in network["subnets"] if s["selectable"]] == [aws.SUBNET_A, aws.SUBNET_B, extra]
    inventory = c.get("inventory")
    assert inventory["defaults"]["subnet_ids"] == [aws.SUBNET_A, aws.SUBNET_B]
    draft = c.get("draft")["draft"]
    assert draft["infra_mode"] == "published" and draft["network"]["subnet_ids"] == [aws.SUBNET_A, aws.SUBNET_B]
    c.post("draft", {"draft": draft})
    assert errors_of(c.get("plan")) == []
    draft["network"]["subnet_ids"] = [aws.SUBNET_A, aws.SUBNET_B, extra]
    c.post("draft", {"draft": draft})
    blocked = c.get("plan")
    assert [check_id for check_id, _ in errors_of(blocked)] == ["P10"] and "100.64.31.0/24" in errors_of(blocked)[0][1]


def test_integration__runner_and_plan_name_the_same_accounts_as_the_frozen_bootstrap():
    """제거 결과(러너)와 제거 미리보기(계획)가 "남는 DB 계정" 을 같은 규칙으로 적는다: 고정된 부트스트랩이
    그 엔진에 실제로 만드는 계정만. SQL Server 에는 진단 계정(로그인)만 만든다."""
    from aideploy import plan as plan_mod
    source = (REPO / "ai-agent/bootstrap/src/bootstrap.py").read_text(encoding="utf-8")
    created = {}
    for engine in contract.ENGINES:
        lines = [line for line in source.splitlines() if line.startswith('    return {"engine": "%s", ' % engine)]
        assert len(lines) == 1 and 'ro["username"]' in lines[0], engine
        created[engine] = ("ReadonlyUsername", "ActionUsername") if 'ac["username"]' in lines[0] \
            else ("ReadonlyUsername",)
    assert created == {"postgresql": ("ReadonlyUsername", "ActionUsername"),
                       "mysql": ("ReadonlyUsername", "ActionUsername"), "sqlserver": ("ReadonlyUsername",)}
    assert runner.ACCOUNT_PARAMETERS == created
    assert {engine: ("ReadonlyUsername", "ActionUsername") if "action" in grants else ("ReadonlyUsername",)
            for engine, grants in plan_mod.GRANTS.items()} == created


# ───────────────────────────── 시험 이름 접두사 표 ─────────────────────────────

def _test_names(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")]


def _all_test_names() -> dict:
    files = sorted(TESTS.glob("test_aideploy_*.py")) + [HOST_TEST]
    return {path.name: _test_names(path) for path in files if path.is_file()}


def test_integration__required_test_name_prefixes_exist():
    names = [name for listed in _all_test_names().values() for name in listed]
    missing = [prefix for prefix in REQUIRED_PREFIXES if not any(name.startswith(prefix) for name in names)]
    assert missing == []


def test_integration__every_check_and_every_stack_rule_has_its_named_tests():
    names = _all_test_names()
    checks = [name.lower() for name in names.get("test_aideploy_preflight.py", [])]
    missing = [f"test_preflight__{check_id}_{outcome}" for check_id in CHECK_IDS for outcome in ("passes", "fails")
               if not any(name.startswith(f"test_preflight__{check_id.lower()}_{outcome}") for name in checks)]
    assert missing == []
    rules = names.get("test_aideploy_stack_template.py", [])
    assert [n for n in STACK_RULES if not any(re.match(rf"test_stack__rule{n}(?!\d)", name) for name in rules)] == []
