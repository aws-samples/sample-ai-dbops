"""
AWS·네트워크 없이 도는 시험 공통 설정.

  cd ai-agent/appsignals-mcp && <python> -m pytest -q tests

test_tool_policy.py, test_trace_finder.py, test_scope.py, test_redaction.py, test_template.py 는 표준 라이브러리만
쓴다 (pytest 만 있으면 된다). test_server.py 는 requirements.txt 의 패키지가 설치된 환경에서만 돈다 (없으면
SKIP 으로 표시). 입력은 tests/shapes.py 와 tests/fixtures/ 의 합성 데이터다.
"""

import os
import sys
from pathlib import Path

# AWS 호출 없이 모듈만 불러오도록 더미 자격 증명/리전 (상위 패키지가 import 시점에 클라이언트를 만든다).
# 허용 환경과 계정 ID 는 런타임이 template.yaml 에서 받는 값의 시험용 대역이다 (tests/shapes.py 와 같은 값)
FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                   "AWS_EC2_METADATA_DISABLED": "true",
                   "MCP_CLOUDWATCH_APPLICATION_SIGNALS_LOG_LEVEL": "CRITICAL",
                   "APPSIGNALS_ALLOWED_ENVIRONMENTS": "eks:shop-cluster/shop",
                   "APPSIGNALS_ACCOUNT_ID": "1111" + "2222" + "3333"})
for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "APPSIGNALS_REGION", "AWS_DEFAULT_REGION",
             "MAX_RESULT_CHARS", "TOOL_TIMEOUT_SECONDS"):
    os.environ.pop(name, None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def upstream_snapshot():
    """정책 적용 전 상위 서버의 모습: 도구 정의(이름 → dict)와 등록된 함수 (SDK 내부 속성은 이 대조에만 쓴다)."""
    import asyncio

    pytest.importorskip("awslabs.cloudwatch_applicationsignals_mcp_server",
                        reason="requirements.txt 의 패키지가 설치된 환경에서만 실행")
    pytest.importorskip("starlette.testclient")
    from awslabs.cloudwatch_applicationsignals_mcp_server import server as upstream

    import tool_policy
    tools = {t.name: t.model_dump(by_alias=True, exclude_none=True) for t in asyncio.run(upstream.mcp.list_tools())}
    functions = {name: upstream.mcp._tool_manager.get_tool(name).fn for name in tool_policy.EXPOSED_UPSTREAM_TOOLS}
    return {"tools": tools, "functions": functions}


@pytest.fixture(scope="session")
def server(upstream_snapshot):
    """정책을 적용한 서버. 프로세스당 한 번만 적용할 수 있어 시험 파일들이 함께 쓴다."""
    import main
    main.configure_environment()
    return main.build_server(max_chars=12000, timeout_seconds=30)
