"""
웹 콘솔 스택(ai-agent/web/console-web.yaml)과 웹 모드 시작 검사 오프라인 시험. AWS 호출 없음.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_web_stack.py
"""

import ipaddress
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CONSOLE = Path(__file__).resolve().parents[1]
UNSPECIFIED_IPV4 = str(ipaddress.IPv4Address(0))    # "0.0.0.0": 허용 목록에 없는 주소의 한 예
sys.path.insert(0, str(CONSOLE))

import server  # noqa: E402


def _load_safe_yaml(stream, loader_cls):
    """yaml.load(stream, loader_cls) 와 같은 동작. loader_cls 는 yaml.SafeLoader 하위 클래스만 받는다."""
    if not (isinstance(loader_cls, type) and issubclass(loader_cls, yaml.SafeLoader)):
        raise TypeError("loader_cls must be a yaml.SafeLoader subclass")
    loader = loader_cls(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _function_code() -> str:
    class Loader(yaml.SafeLoader):
        pass

    def any_tag(loader, suffix, node):
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node, deep=True)
        return loader.construct_scalar(node)

    Loader.add_multi_constructor("!", any_tag)
    tpl = _load_safe_yaml((CONSOLE.parent / "web" / "console-web.yaml").read_text(), Loader)
    return tpl["Resources"]["IpAllowFunction"]["Properties"]["FunctionCode"][0]


@pytest.mark.skipif(not shutil.which("node"), reason="node 없음")
def test_cloudfront_ip_allow_function(tmp_path):
    code = _function_code().replace("${Cidrs}", '198.51.100.7/32","10.20.0.0/16')
    cases = [("198.51.100.7", True), ("198.51.100.8", False), ("10.20.255.1", True), ("10.21.0.1", False),
             ("2001:db8::1", False), ("", False), ("1.2.3", False), ("999.1.1.1", False), (UNSPECIFIED_IPV4, False)]
    js = code + "\nvar cases = " + json.dumps(cases) + ";\n" + """
var out = cases.map(function (c) { var r = handler({ viewer: { ip: c[0] }, request: { uri: "/" } });
  return [c[0], r.statusCode === undefined]; });
console.log(JSON.stringify(out));
"""
    f = tmp_path / "fn.js"
    f.write_text(js)
    got = dict(json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True, check=True).stdout))
    assert got == dict(cases)


def test_web_stack_ip_wiring_and_no_lab_resources():
    """IP 함수가 viewer-request 에 붙어 있고 IPv6 는 꺼짐 (IPv4 허용 목록만으로 판단). 랩 리소스는 없다."""
    text = (CONSOLE.parent / "web" / "console-web.yaml").read_text()
    assert "EventType: viewer-request" in text and "IPV6Enabled: false" in text
    for gone in ("EnableLab", "LabGroup", "LabOn", "LabAccessEntry", "LabUserGroup", "dbops-lab-console", "lab_enabled", "lab_group"):
        assert gone not in text, gone


def test_console_role_can_ask_harness():
    """후속 질문(InvokeHarness)은 InvokeAgentRuntime 권한도 필요하다. 웹 콘솔 역할과 운영자 역할 둘 다 확인."""
    for f in (CONSOLE.parent / "web" / "console-web.yaml", CONSOLE.parent / "production" / "operator-role.yaml"):
        block = f.read_text().split("Sid: AskHarness\n")[1].split("- Sid:")[0]
        # AWS 는 InvokeAgentRuntime 을 하네스 ARN 에서 검사한다 (런타임 ARN 이 아님)
        assert "bedrock-agentcore:InvokeHarness" in block and "bedrock-agentcore:InvokeAgentRuntime" in block, f.name
        assert "HarnessArn" in block, f.name


def test_console_role_can_read_cloudwatch_metrics():
    """Health Check 그래프가 CloudWatch 원본을 읽는다 (로컬은 Admin 이라 드러나지 않던 권한)."""
    for f in (CONSOLE.parent / "web" / "console-web.yaml", CONSOLE.parent / "production" / "operator-role.yaml"):
        assert "cloudwatch:GetMetricData" in f.read_text(), f.name


def test_web_mode_rejects_a_local_profile(monkeypatch):
    for name in ("WEB", "BE", "MODULES", "AGENT_ERROR", "APPSIG", "APPROUTES"):
        monkeypatch.setattr(server, name, None)
    monkeypatch.setenv("AWS_PROFILE", "fixture")
    monkeypatch.setattr(sys, "argv", ["server.py", "--web"])
    with pytest.raises(SystemExit) as raised:
        server.main()
    assert "AWS_PROFILE" in str(raised.value)
    assert server.WEB is None


def test_the_lab_flag_is_gone(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server.py", "--enable-lab"])
    with pytest.raises(SystemExit) as raised:
        server.main()
    assert raised.value.code == 2 and "--enable-lab" in capsys.readouterr().err
    assert not hasattr(server, "LAB") and not hasattr(server, "LABSETUP")
