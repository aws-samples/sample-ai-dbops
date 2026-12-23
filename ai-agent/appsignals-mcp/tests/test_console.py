"""통합 콘솔의 AI 스택 배포가 쓰는 두 파일의 시험 (AWS 호출 없음).

  console_calls.py    사용자가 고른 서비스로 점검 호출 목록(smoke.py 의 --calls)을 만든다
  deploy-console.sh   콘솔 작업용 배포 스크립트. 여기서는 글로 읽어 검사한다: 실제로 돌려 보는 시험은 작업의 aws 문과 함께
                      ai-agent/console/tests/test_aideploy_shims.py 에 있다 (가짜 aws, 가짜 빌드 인터프리터)

앞쪽 시험은 표준 라이브러리만 쓴다. 마지막 시험은 만든 호출 목록 전체를 프로세스 안의 서버에 보내 본다
(상위 패키지가 설치된 환경에서만 실행하고 없으면 SKIP, 가짜 AWS 클라이언트).
"""

import functools
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import console_calls
import shapes
import smoke
import tool_policy

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "deploy-console.sh").read_text(encoding="utf-8")
TEMPLATE = (ROOT / "template.yaml").read_text(encoding="utf-8")
SAMPLE = json.loads((ROOT / "calls-sample.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 11, 17, 11, 45, tzinfo=timezone.utc)
SERVICES = ["order-api", "payment-service", "inventory-service"]


def code_lines(text: str) -> str:
    """주석 줄을 뺀 스크립트 본문 (줄 이음은 한 줄로)."""
    return "\n".join(line for line in text.replace("\\\n", " ").splitlines() if not line.lstrip().startswith("#"))


# ───────────────────────────── console_calls.py: 서비스 이름 ─────────────────────────────

def test_services_come_from_a_comma_separated_list():
    assert console_calls.parse_services("shop-web") == ["shop-web"]
    assert console_calls.parse_services("shop-web,shop-api,A1") == ["shop-web", "shop-api", "A1"]
    assert console_calls.parse_services("x" * 59) == ["x" * 59]


@pytest.mark.parametrize("raw", [None, "", ",", "shop.web", "shop_web", "shop web", "-shop", "shop-web,shop-web",
                                 "x" * 60, "shop-web,sh*p", 'shop" OR service("x")', "서비스", "a;b", "a/b"])
def test_service_names_that_cannot_be_targets_are_refused(raw):
    with pytest.raises(ValueError) as caught:
        console_calls.parse_services(raw)
    assert "APP_SIGNALS_SERVICES" in str(caught.value)
    if raw and len(raw) > 3:
        assert raw not in str(caught.value)                         # 문장에 값을 싣지 않는다


def test_service_name_rule_is_the_one_the_console_and_the_script_use():
    """콘솔(aideploy/contract.py 의 SERVICE_NAME_RE), 이 모듈, deploy-console.sh 가 같은 식으로 본다."""
    contract = (ROOT.parent / "console" / "aideploy" / "contract.py").read_text(encoding="utf-8")
    pattern = console_calls.SERVICE_RE.pattern
    assert f'SERVICE_NAME_RE = re.compile(r"{pattern}"' in contract
    assert f"^{pattern}(,{pattern}){{0,19}}$" in SCRIPT


# ───────────────────────────── console_calls.py: 호출 목록 ─────────────────────────────

def test_calls_check_each_chosen_service_and_every_scope_rule():
    calls = console_calls.build_calls(SERVICES)
    json.dumps(calls)                                               # 파일로 쓸 수 있다
    exposed = set(tool_policy.expected_tool_names())
    assert {c["name"] for c in calls} - exposed == {"create_instrumentation"}       # 제거한 도구는 부를 수 없다
    assert calls[0] == {"name": "list_monitored_services", "arguments": {}, "expect_text": '"allowed_environments"'}
    allowed = [c for c in calls if not c.get("expect_error")]
    refused = [c for c in calls if c.get("expect_error")]
    # 고른 서비스마다: 트레이스 찾기, 오퍼레이션별 성능. 둘 다 환경을 함께 넘긴다
    for name in SERVICES:
        mine = [c for c in allowed if c["arguments"].get("service_name") == name]
        assert [c["name"] for c in mine] == ["find_traces", "get_endpoint_performance"], name
        assert mine[0]["arguments"]["environment"] == "{{environment}}" and mine[0]["expect_text"] == '"root_cause_summary"'
        assert mine[1]["arguments"] == {"service_name": name, "environment": "{{environment}}", "hours": 1}
    assert {c["name"] for c in allowed} == {"list_monitored_services", "find_traces", "get_endpoint_performance",
                                            "get_group_dependencies", "list_slos"}
    # 이름만으로 서비스를 찾는 도구는 성공을 기대하는 호출에 없다. 같은 이름의 서비스가 다른 클러스터에도 있으면 서버가
    # 그 호출을 거절하는 것이 맞는 동작이다 (실환경 2026-12-01 에 점검이 그 거절에서 멈췄다). 거절을 기대하는 호출에는 남아 있다
    assert all("environment" in c["arguments"] for c in allowed if "service_name" in c["arguments"])
    assert "query_service_metrics" in {c["name"] for c in refused}
    # 범위 밖 요청: 모두 실패를 기대하고, 무엇 때문에 거절되는지(expect_text)가 적혀 있다
    assert len(refused) >= 14 and all(c["expect_error"] is True and c.get("expect_text") for c in refused)
    rules = {c["expect_text"] for c in refused}
    assert {"is not an allowed environment", "wildcards are not accepted", "is not a service of the allowed environment",
            "is not an SLO of an allowed service", "this server excludes", "Unknown tool"} <= rules
    # 모든 호출이 점검 실패를 막는다: 결과가 기대와 다르면 Gateway 에 붙이지 않는다 (blocking·optional 을 쓰지 않는다)
    assert not [c for c in calls if "blocking" in c or "optional" in c]
    # 환경은 자리표시자로만 쓴다 (거부 시험용 가짜 환경 값 하나는 예외). 계정·클러스터 이름이 없다
    text = json.dumps(calls)
    assert set(re.findall(r"eks:[A-Za-z0-9_-]+/[a-z0-9-]+", text)) == {console_calls.FOREIGN_ENVIRONMENT}
    assert tool_policy.find_identifiers(text) == [] and "arn:aws" not in text
    assert smoke.needs_environment(calls) is True


def test_calls_use_only_shapes_the_workstation_list_already_uses():
    """calls-sample.json 은 워크스테이션 절차에서 실제 런타임으로 확인한 목록이다. 콘솔의 목록은 같은 종류의 호출을
    고른 서비스 이름으로 만든 것이어야 한다: 같은 도구, 같은 인자 이름, 같은 거절 사유."""
    calls = console_calls.build_calls(SERVICES)
    sample_refusals = {(c["name"], c["expect_text"]) for c in SAMPLE if c.get("expect_error")}
    for call in calls:
        if call.get("expect_error"):
            assert (call["name"], call["expect_text"]) in sample_refusals, call
        else:
            shapes_in_sample = [set(c["arguments"]) for c in SAMPLE if c["name"] == call["name"] and not c.get("expect_error")]
            assert shapes_in_sample, call["name"]
            assert any(set(call["arguments"]) <= shape for shape in shapes_in_sample), call
            expected = {c.get("expect_text") for c in SAMPLE if c["name"] == call["name"] and not c.get("expect_error")}
            assert call.get("expect_text") in expected | {None}, call


def test_placeholders_in_the_calls_are_ones_the_smoke_client_fills():
    context = {"now": NOW, "environment": shapes.ENVIRONMENT, "trace_ids": [], "foreign_trace_id": ""}
    for call in console_calls.build_calls(SERVICES):
        filled = smoke.resolve(call["arguments"], context)          # 모르는 자리표시자면 ValueError, 채울 값이 없으면 Skip
        assert "{{" not in json.dumps(filled), call


def test_only_the_first_services_are_called_and_the_first_one_carries_the_refusals():
    many = [f"svc-{i}" for i in range(console_calls.MAX_SERVICES + 3)]
    calls = console_calls.build_calls(many)
    positive = [c["arguments"]["service_name"] for c in calls
                if not c.get("expect_error") and "service_name" in c["arguments"]]
    assert sorted(set(positive)) == many[:console_calls.MAX_SERVICES] and len(positive) == 2 * console_calls.MAX_SERVICES
    assert console_calls.MAX_SERVICES == 5
    named = {c["arguments"].get("service_name") for c in calls if c.get("expect_error")}
    assert named <= {many[0], "*", many[0] + '" OR service("x")', console_calls.UNKNOWN_SERVICE, None}
    one = console_calls.build_calls(["shop-web"])
    assert len(one) == len(calls) - 2 * (console_calls.MAX_SERVICES - 1)


def test_a_well_behaved_runtime_passes_and_a_runtime_that_answers_out_of_scope_fails():
    """smoke.py 의 판정으로 본다: 거절해야 할 호출에 답한 런타임(범위가 묶이지 않은 서버)은 점검을 통과하지 못한다."""
    calls = console_calls.build_calls(["shop-web"])

    class Runtime:
        def __init__(self, refuse=True):
            self.refuse, self.count = refuse, {}

        def rpc(self, label, method, params=None, *, version=None):
            if method == "tools/list":
                return {"tools": [{"name": name, "inputSchema": {}} for name in tool_policy.expected_tool_names()]}
            if method != "tools/call":
                return {}
            index = self.count.get(params["name"], 0)
            self.count[params["name"]] = index + 1
            call = [c for c in calls if c["name"] == params["name"]][index]
            if call.get("expect_error") and self.refuse:
                text = f"Error executing tool {call['name']}: {tool_policy.MARKER}: {call['expect_text']}"
                return {"content": [{"type": "text", "text": text}], "isError": True}
            if call["name"] == "find_traces":
                text = json.dumps({"service_name": "shop-web", "root_cause_summary": [], "traces": []})
            else:
                text = call.get("expect_text") or "ok"
            return {"content": [{"type": "text", "text": text}]}

    good = smoke.run_checks(Runtime(), calls, environment=shapes.ENVIRONMENT, clock=lambda: NOW)
    assert [row["label"] for row in good["calls"]][:2] == ["call-list_monitored_services-1", "call-find_traces-1"]
    assert good["skipped"] == [] and len(good["calls"]) == len(calls)
    # find_traces 의 계약(키 순서·요약 위치)은 서버의 것으로 따로 본다: 여기서는 범위 규칙의 판정만 본다
    assert [f for f in good["failures"] if "find_traces" not in f] == [], good["failures"]
    open_runtime = smoke.run_checks(Runtime(refuse=False), calls, environment=shapes.ENVIRONMENT, clock=lambda: NOW)
    refused = [c for c in calls if c.get("expect_error")]
    assert len([f for f in open_runtime["failures"] if "expected True" in f]) == len(refused)


# ───────────────────────────── console_calls.py: 명령으로 ─────────────────────────────

def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def run_module(*args, env=None):
    return _run_argv([sys.executable, str(ROOT / "console_calls.py"), *args], capture_output=True, text=True,
                     timeout=60, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})})


def test_command_prints_the_call_list_for_the_services_in_the_environment():
    done = run_module(env={"APP_SIGNALS_SERVICES": "shop-web,shop-api"})
    assert done.returncode == 0 and done.stderr == ""
    assert json.loads(done.stdout) == console_calls.build_calls(["shop-web", "shop-api"])
    for bad in ({}, {"APP_SIGNALS_SERVICES": ""}, {"APP_SIGNALS_SERVICES": "shop.web"}):
        refused = run_module(env=bad)
        assert refused.returncode == 2 and refused.stdout == "" and "APP_SIGNALS_SERVICES" in refused.stderr


def test_summary_is_one_line_and_never_carries_result_text(tmp_path):
    secret_text = "result text that must not be printed " + shapes.ACCOUNT
    summary = {"tools": {"count": 13, "matches_policy": True, "names": ["find_traces"]},
               "calls": [{"label": "call-find_traces-1", "text_head": secret_text}] * 4,
               "failures": ["call-find_traces-1: isError=True, expected False"], "warnings": ["w1", "w2"],
               "requests": [{"label": "initialize", "http_status": 200}]}
    assert console_calls.summarize(summary) == \
        "tools 13 (policy match: True), calls 4, failures 1, warnings 2"
    assert console_calls.summarize({}) == "tools None (policy match: False), calls 0, failures 0, warnings 0"
    path = tmp_path / "result.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    done = run_module("--summary", str(path))
    assert done.returncode == 0
    assert done.stdout.splitlines() == ["smoke summary: tools 13 (policy match: True), calls 4, failures 1, warnings 2",
                                        "  failure: call-find_traces-1: isError=True, expected False"]
    assert secret_text not in done.stdout and shapes.ACCOUNT not in done.stdout
    # 실패 사유는 20줄, 한 줄 300자까지
    summary["failures"] = [f"call-x-{i}: " + "y" * 400 for i in range(30)]
    path.write_text(json.dumps(summary), encoding="utf-8")
    lines = run_module("--summary", str(path)).stdout.splitlines()
    assert len(lines) == 21 and all(len(line) <= len("  failure: ") + 300 for line in lines[1:])
    # 읽을 수 없는 결과 (점검이 요약을 내기 전에 죽었다)
    for broken in ("", "not json"):
        path.write_text(broken, encoding="utf-8")
        done = run_module("--summary", str(path))
        assert done.returncode == 1 and done.stdout == "smoke summary: unreadable\n"
    assert run_module("--summary", str(tmp_path / "missing.json")).returncode == 1
    assert run_module("--summary").returncode == 1


# ───────────────────────────── deploy-console.sh ─────────────────────────────

def test_console_script_passes_bash_n_and_stops_on_errors():
    done = subprocess.run(["bash", "-n"], input=SCRIPT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    code = code_lines(SCRIPT)
    assert code.splitlines()[0] == "set -euo pipefail" or "\nset -euo pipefail\n" in "\n" + code + "\n"
    assert "read -r" not in code and "read -p" not in code          # 묻지 않는다 (작업에는 입력이 없다)
    assert 'source "${DIR}/../deploy-common.sh"' in code            # 프로파일·리전·계정 확인은 다섯 스크립트와 같다
    assert (ROOT / "deploy-console.sh").stat().st_mode & 0o111      # 실행 파일로 배포본에 들어간다


def test_console_script_changes_the_stack_only_with_cloudformation_deploy():
    """콘솔 작업의 aws 는 cloudformation deploy 에만 배포 전용 역할(--role-arn)을 붙이고, 스택을 바꾸는 다른
    CloudFormation 작업은 거절한다 (ai-agent/console/aideploy/aws_shim.py). 워크스테이션용 deploy.sh 는 변경 세트를
    직접 만들고 스택을 지우므로 그 작업에서 쓸 수 없다."""
    operations = set(re.findall(r"(?<![\w./-])aws\s+cloudformation\s+([a-z][a-z-]+)", code_lines(SCRIPT)))
    assert operations == {"deploy", "describe-stacks", "list-exports"}
    code = code_lines(SCRIPT)
    for banned in ("create-change-set", "execute-change-set", "delete-change-set", "create-stack", "update-stack",
                   "delete-stack", "--role-arn", "CAPABILITY_NAMED_IAM", "cleanup"):
        assert banned not in code, banned
    workstation = set(re.findall(r"(?<![\w./-])aws\s+cloudformation\s+([a-z][a-z-]+)",
                                 code_lines((ROOT / "deploy.sh").read_text(encoding="utf-8"))))
    assert {"create-change-set", "execute-change-set", "delete-stack"} <= workstation       # 그래서 스크립트가 따로 있다
    # 그 밖에 부르는 것: 읽기(Export, Gateway 역할 이름, 패키지가 이미 있는지), 패키지 올리기, 대상 다시 동기화
    others = set(re.findall(r"(?<![\w./-])aws\s+([a-z0-9-]+)\s+([a-z][a-z0-9-]+)", code)) - {
        ("cloudformation", op) for op in operations}
    assert others == {("bedrock-agentcore-control", "get-gateway"), ("bedrock-agentcore-control", "synchronize-gateway-targets"),
                      ("s3api", "head-object"), ("s3", "cp")}


def test_console_script_passes_the_template_parameters_it_decides():
    parameters = re.findall(r"^  ([A-Za-z]+):\n    Type: String", TEMPLATE.split("\nConditions:")[0], re.MULTILINE)
    assert parameters == ["EnvName", "CodeKey", "EnableGatewayTarget", "GatewayRoleName", "AllowedEnvironments",
                          "ExcludedOperationPaths"]
    body = re.search(r"deploy_stack\(\) \{.*?\n\}", SCRIPT, re.DOTALL).group(0)
    passed = re.findall(r'"([A-Za-z]+)=', code_lines(body))
    # 여섯 가운데 다섯을 넘긴다. ExcludedOperationPaths 는 넘기지 않는다: 새 스택은 템플릿의 기본값(/chaos), 있는 스택은
    # 현재 값이 유지된다 (aws cloudformation deploy 는 넘기지 않은 파라미터의 이전 값을 쓴다)
    assert passed == ["EnvName", "CodeKey", "EnableGatewayTarget", "GatewayRoleName", "AllowedEnvironments"]
    assert set(parameters) - set(passed) == {"ExcludedOperationPaths"}
    assert 'Default: "/chaos"' in TEMPLATE
    assert '"EnvName=${ENV_NAME}"' in body and '"CodeKey=${CODE_KEY}"' in body and '"EnableGatewayTarget=$1"' in body
    assert '"GatewayRoleName=${GATEWAY_ROLE_NAME}"' in body and '"AllowedEnvironments=${APP_SIGNALS_ENVIRONMENT}"' in body
    assert "--capabilities CAPABILITY_IAM" in body and "--no-fail-on-empty-changeset" in body
    assert "--tags Project=ai-dbops-workshop Component=dbops-agent" in body
    assert '--stack-name "$STACK_NAME"' in body and 'STACK_NAME="${ENV_NAME}-appsignals-mcp"' in SCRIPT
    # 패키지 키는 템플릿이 받는 모양이다 (내용 해시 12자)
    assert 'CODE_KEY="appsignals-mcp/code/appsignals-mcp-$(shasum -a 256' in SCRIPT and "cut -c1-12).zip" in SCRIPT
    pattern = re.search(r'AllowedPattern: "(\^appsignals-mcp/code/[^"]+)"', TEMPLATE).group(1).replace("\\\\", "\\")
    assert re.fullmatch(pattern.strip("^$"), "appsignals-mcp/code/appsignals-mcp-0a1b2c3d4e5f.zip")


def test_console_script_accepts_exactly_one_environment():
    """템플릿의 AllowedEnvironments 는 여러 환경을 받지만 콘솔은 하나만 넘긴다 (워크플로의 분기도 환경 하나를 받는다)."""
    allowed = re.search(r'AllowedEnvironments:\n    Type: String\n    AllowedPattern: "\^([^"]+)\$"', TEMPLATE).group(1)
    single = allowed.split("(,")[0]
    assert allowed == f"{single}(,{single})*"
    assert f'=~ ^{single}$ ]]' in SCRIPT
    for required in ("ENV_NAME", "AWS_PROFILE", "AWS_REGION", "BUILD_PYTHON", "APP_SIGNALS_ENVIRONMENT",
                     "APP_SIGNALS_SERVICES"):
        assert f': "${{{required}:?' in SCRIPT, required


def test_console_script_attaches_the_gateway_target_only_after_the_check():
    code = code_lines(SCRIPT)
    fresh = code.split("else\n", 1)[-1] if 'if [[ "$TARGET_NOW" == "true" ]]; then' in code else ""
    fresh = code[code.index('if [[ "$TARGET_NOW" == "true" ]]; then'):]
    attached, new = fresh.split("\nelse\n", 1)
    # 새 스택(또는 대상이 꺼진 스택): 대상을 끈 배포 → 점검 → 통과했을 때만 대상을 켠 배포
    order = [new.index("deploy_stack false"), new.index("smoke ||"), new.index("deploy_stack true")]
    assert order == sorted(order) and "exit 1" in new[order[1]:order[2]]
    assert new.count("deploy_stack") == 2
    # 이미 대상이 켜진 스택: 끄지 않고 고친 뒤 점검한다. 런타임이 바뀌었으면 대상을 다시 동기화한다
    assert attached.count("deploy_stack") == 1 and "deploy_stack true" in attached and "deploy_stack false" not in attached
    assert attached.index("deploy_stack true") < attached.index("synchronize-gateway-targets") < attached.index("smoke ||")
    assert '"$CODE_KEY_NOW" != "$CODE_KEY"' in attached and '"$ENVIRONMENT_NOW" != "$APP_SIGNALS_ENVIRONMENT"' in attached
    # 점검: 사본의 폴더에서 smoke.py 를 --stack 으로, 고른 서비스의 호출 목록으로. 결과의 글은 출력하지 않는다
    body = re.search(r"smoke\(\) \{.*?\n\}", SCRIPT, re.DOTALL).group(0)
    assert '"$PY" "${DIR}/console_calls.py" > "${out}/calls.json"' in body
    assert 'smoke.py --stack --calls "${out}/calls.json" > "${out}/result.json" 2> "${out}/stderr.txt"' in body
    assert '--summary "${out}/result.json"' in body and "cat " not in code_lines(body)
    assert "SMOKE_ATTEMPTS" in body and "SMOKE_RETRY_SECONDS" in body
    assert 'SMOKE_ATTEMPTS="${SMOKE_ATTEMPTS:-4}"' in SCRIPT and 'SMOKE_RETRY_SECONDS="${SMOKE_RETRY_SECONDS:-30}"' in SCRIPT


def test_console_files_name_no_account_or_endpoint():
    for name in ("deploy-console.sh", "console_calls.py"):
        raw = (ROOT / name).read_text(encoding="utf-8")
        assert tool_policy.find_identifiers(raw) == [], name
        assert "arn:aws" not in raw, name


# ───────────────────────────── 프로세스 안의 서버로 ─────────────────────────────

def test_console_calls_pass_against_the_server_in_process(server, monkeypatch):
    """만든 호출 목록 전체를 정책을 적용한 서버에 보낸다 (test_smoke.py 의 calls-sample.json 시험과 같은 방법)."""
    from starlette.testclient import TestClient

    import main

    reference = [{"MetricName": name, "Namespace": "ApplicationSignals", "MetricType": name.upper(),
                  "Dimensions": [{"Name": "Environment", "Value": shapes.ENVIRONMENT}]}
                 for name in ("Latency", "Fault", "Error")]
    signals = shapes.FakeSignals(responses={
        "get_service": {"Service": {"MetricReferences": reference}},
        "list_service_operations": {"ServiceOperations": [{"Name": "POST /orders", "MetricReferences": reference}]},
        "list_entity_events": shapes.change_events(3),
        "list_service_dependencies": {"ServiceDependencies": []},
        "list_audit_findings": {"AuditFindings": []},
        "list_service_dependents": {"ServiceDependents": []},
    })
    shapes.install_clients(monkeypatch, signals=signals, xray=shapes.FakeXRay(), cloudwatch=shapes.FakeCloudWatch())
    main.SCOPE.clear_cache()

    class LocalClient:
        def __init__(self, http):
            self.http, self.sent = http, []

        def rpc(self, label, method, params=None, *, version=None):
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
            if version and method != "initialize":
                headers["MCP-Protocol-Version"] = version
            self.sent.append((label, params))
            response = self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": len(self.sent),
                                                                     "method": method, "params": params or {}})
            assert response.status_code == 200, response.text
            data = next(line[5:] for line in response.text.splitlines() if line.startswith("data:")) \
                if "text/event-stream" in response.headers["content-type"] else response.text
            return json.loads(data).get("result") or {}

    calls = console_calls.build_calls(list(shapes.SERVICES))
    app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, host=shapes.ALL_INTERFACES)
    with TestClient(app, base_url="http://runtime.test") as http:
        summary = smoke.run_checks(LocalClient(http), calls, environment=shapes.ENVIRONMENT, clock=lambda: NOW)
    main.SCOPE.clear_cache()
    assert summary["failures"] == [] and summary["warnings"] == [], (summary["failures"], summary["warnings"])
    assert summary["skipped"] == [] and len(summary["calls"]) == len(calls)
    assert console_calls.summarize(summary).endswith(f"calls {len(calls)}, failures 0, warnings 0")
