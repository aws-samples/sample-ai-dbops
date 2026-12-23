"""
CloudWatch Application Signals MCP 서버 — AgentCore Runtime(MCP 프로토콜) 진입점.

상위 패키지 awslabs.cloudwatch-applicationsignals-mcp-server==0.2.1 의 `mcp` 객체를 그대로 가져와
stateless streamable HTTP (0.0.0.0:8000, POST /mcp) 로 서빙한다. 상위 패키지는 stdio 전용이라
(main() 에 transport='stdio' 고정) 이 진입점이 필요하다. 도구 구현 코드는 고치지 않는다.

이 파일이 하는 일
  1. 리전과 시간대(UTC)를 상위 패키지 import 전에 확정 (상위 패키지는 import 시점에 boto3 클라이언트를 만든다).
  2. 읽기 전용 조사 도구만 남긴다 (tool_policy.py, 이름 단위 fail-closed).
  3. 남긴 도구를 guard 로 감싸 다시 등록: 허용 환경 결속, 필수 인자·시간 해석, 결과 12,000자 상한,
     식별자 가리기, 실패를 MCP isError + 고정 표식으로. 설명은 tool_policy.DESCRIPTIONS 를 쓴다.
  4. list_monitored_services 는 허용 환경의 서비스만 돌려주는 래퍼 함수로 바꾼다.
  5. 보조 도구 find_traces 추가 (X-Ray GetTraceSummaries, trace_finder.py).
  6. 서비스의 제어 API(장애 주입 스위치 등)로 간 요청을 모든 도구 결과에서 뺀다 (operation_filter.py).
  7. GET /ping (AgentCore Runtime 상태 확인).

로컬 실행 (조회 전용 호출만 발생):
  AWS_PROFILE=<profile> APPSIGNALS_REGION=<region> APPSIGNALS_ALLOWED_ENVIRONMENTS=eks:<cluster>/<namespace> \\
    APPSIGNALS_ACCOUNT_ID=<12자리> MCP_HOST=127.0.0.1 python main.py

환경변수
  APPSIGNALS_REGION                조회할 리전. 없으면 AWS_REGION, AWS_DEFAULT_REGION 순. 셋 다 없으면 시작하지
                                   않는다 (상위 패키지의 us-east-1 기본값으로 조용히 떨어지지 않게).
  APPSIGNALS_ALLOWED_ENVIRONMENTS  도구가 다룰 수 있는 Application Signals 환경 (쉼표 구분, 예:
                                   eks:my-cluster/my-namespace). 없으면 시작하지 않는다.
  APPSIGNALS_ACCOUNT_ID            결과에서 가릴 이 계정의 ID (12자리). 없으면 키·ARN 모양으로만 가린다.
  APPSIGNALS_EXCLUDED_OPERATION_PATHS
                                   조사 근거에서 뺄 제어 API 의 URL 경로 접두사 (쉼표 구분). 없으면 /chaos (예제
                                   서비스의 장애 주입 스위치). 그 경로로 간 요청은 오퍼레이션·trace 로 나오지 않는다.
                                   none = 빼지 않음. 형식이 틀리면 시작하지 않는다.
  MAX_RESULT_CHARS                 도구 결과 상한 (기본 12000)
  TOOL_TIMEOUT_SECONDS             도구 1회 실행 상한 (기본 120)
  MCP_HOST / MCP_PORT              기본 0.0.0.0 / 8000 (AgentCore Runtime 계약). 로컬에서는 MCP_HOST=127.0.0.1
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import logging
import os
import sys
import time
from importlib import metadata
from typing import Any

from pydantic import Field

import tool_policy
import trace_finder

log = logging.getLogger("appsignals-mcp")

# build_server() 가 만든 환경 결속 객체 (프로세스에 하나). 시험과 진단에서 캐시를 비울 때 쓴다
SCOPE: tool_policy.Scope | None = None


def configure_environment() -> dict[str, Any]:
    """상위 패키지 import 전에 리전, 시간대, 로그 수준을 정한다. 반환값은 시작 로그용."""
    preset = {name: bool(os.environ.get(name)) for name in ("APPSIGNALS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION")}
    region = (os.environ.get("APPSIGNALS_REGION") or os.environ.get("AWS_REGION")
              or os.environ.get("AWS_DEFAULT_REGION"))
    if not region:
        raise SystemExit("APPSIGNALS_REGION (or AWS_REGION) is not set; refusing to fall back to us-east-1")
    try:
        environments = tool_policy.Scope.parse_environments(os.environ.get(tool_policy.ENV_ALLOWED_ENVIRONMENTS))
    except tool_policy.ScopeConfigError as exc:
        raise SystemExit(str(exc)) from None
    account = os.environ.get(tool_policy.ENV_ACCOUNT_ID, "").strip()
    if account and not (len(account) == 12 and account.isdigit()):
        raise SystemExit(f"{tool_policy.ENV_ACCOUNT_ID} must be a 12-digit account id")
    exclusion = operation_exclusion()
    # 상위 aws_clients._resolve_region 은 AWS_REGION 을 가장 먼저 본다
    os.environ["AWS_REGION"] = region
    # 상위 query_service_metrics 는 데이터포인트 시각을 프로세스의 지역 시간대로 찍는다 → UTC 로 고정
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    # 상위 audit 도구는 INFO 에서 API 응답 전문을 stderr 로 찍는다 → 런타임 로그에 남기지 않는다
    os.environ.setdefault("MCP_CLOUDWATCH_APPLICATION_SIGNALS_LOG_LEVEL", "WARNING")
    return {"region": region, "preset": preset, "allowed_environments": list(environments),
            "account_id_set": bool(account), "excluded_operation_paths": exclusion.setting()}


def operation_exclusion() -> tool_policy.OperationExclusion:
    """APPSIGNALS_EXCLUDED_OPERATION_PATHS → 제어 요청 제외 규칙. 값이 잘못되면 시작하지 않는다 (조용히 끄지 않는다)."""
    try:
        return tool_policy.OperationExclusion.from_setting(os.environ.get(tool_policy.ENV_EXCLUDED_OPERATION_PATHS))
    except tool_policy.ExclusionConfigError as exc:
        raise SystemExit(str(exc)) from None


UPSTREAM_PACKAGE = "awslabs.cloudwatch_applicationsignals_mcp_server"
# 도구 함수의 위치. 기본은 server 모듈의 같은 이름. 상위가 name= 으로 다른 이름을 붙여 등록한 것만 적는다
_UPSTREAM_FUNCTIONS = {"get_endpoint_performance": ("service_events.tools", "get_endpoints")}


def upstream_function(name: str):
    """노출 도구 이름 → 상위 패키지의 도구 함수 (수정 없이 그대로)."""
    module, attribute = _UPSTREAM_FUNCTIONS.get(name, ("server", name))
    return getattr(importlib.import_module(f"{UPSTREAM_PACKAGE}.{module}"), attribute)


def _setting(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    value = float(raw)
    if value < minimum:
        raise SystemExit(f"{name} must be >= {minimum:g}")
    return value


class MarkFailures:
    """tools/call 의 실패 결과(isError)에 고정 표식이 없으면 붙이는 미들웨어.

    guard 가 만든 실패에는 이미 표식이 있다. 인자가 입력 스키마에 맞지 않을 때와 없는 도구를 불렀을 때는
    MCP SDK 가 guard 를 부르기 전에 실패 결과를 만든다. 그 문구에도 표식을 붙여 "실패한 호출은 모두 표식을
    가진다"가 성립하게 한다.
    """

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        result = await call_next(ctx)
        if getattr(ctx, "method", None) != "tools/call" or result is None:
            return result
        if isinstance(result, dict):
            if result.get("isError") or result.get("is_error"):
                for block in result.get("content") or []:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        block["text"] = tool_policy.mark_failure(block["text"])
            return result
        if getattr(result, "is_error", False):
            for block in getattr(result, "content", None) or []:
                if isinstance(getattr(block, "text", None), str):
                    block.text = tool_policy.mark_failure(block.text)
        return result


def build_server(*, max_chars: int | None = None, timeout_seconds: float | None = None):
    """상위 `mcp` 객체에 노출 정책을 적용해 돌려준다. AWS 호출은 하지 않는다 (클라이언트 생성만)."""
    if not (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")):
        raise SystemExit("call configure_environment() before build_server()")
    try:  # 허용 환경이 없으면 계정 전체를 읽을 수 있는 서버가 된다 → 시작하지 않는다
        environments = tool_policy.Scope.parse_environments(os.environ.get(tool_policy.ENV_ALLOWED_ENVIRONMENTS))
    except tool_policy.ScopeConfigError as exc:
        raise SystemExit(str(exc)) from None
    exclusion = operation_exclusion()
    # 상위 패키지는 자기 로그 설정을 하기 전(import 중)에 loguru 기본 핸들러로 DEBUG 를 찍는다
    from loguru import logger as upstream_logger
    upstream_logger.remove()
    from awslabs.cloudwatch_applicationsignals_mcp_server import aws_clients
    from awslabs.cloudwatch_applicationsignals_mcp_server import server as upstream
    from awslabs.cloudwatch_applicationsignals_mcp_server.service_events import state as service_events_state
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    max_chars = int(max_chars if max_chars is not None
                    else _setting("MAX_RESULT_CHARS", tool_policy.DEFAULT_MAX_RESULT_CHARS, 1000))
    timeout_seconds = (timeout_seconds if timeout_seconds is not None
                       else _setting("TOOL_TIMEOUT_SECONDS", tool_policy.DEFAULT_TOOL_TIMEOUT_SECONDS, 1))
    mcp = upstream.mcp  # 상위 서버 객체 그대로
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                                open_world_hint=True)
    # 클라이언트는 호출 시점에 상위 모듈에서 읽는다 (상위 도구와 같은 객체)
    scope = tool_policy.Scope(environments, signals=lambda: aws_clients.applicationsignals_client,
                              xray=lambda: aws_clients.xray_client, exclusion=exclusion)

    def register(name: str, fn) -> None:
        # structured_output=False: 같은 텍스트가 content 와 structuredContent 에 두 번 실리지 않게 한다
        mcp.add_tool(tool_policy.guard(name, fn, error_cls=ToolError, max_chars=max_chars,
                                       timeout_seconds=timeout_seconds,
                                       required=tool_policy.REQUIRED_ARGUMENTS.get(name, ()), scope=scope),
                     name=name, description=tool_policy.DESCRIPTIONS[name], annotations=read_only,
                     structured_output=False)

    def list_monitored_services() -> dict:
        return scope.describe_services()

    def find_traces(
        service_name: str = Field(
            ..., description="Exact service name as shown by list_monitored_services (case-sensitive)."),
        environment: str = Field(
            default="", description="Application Signals environment of the service, for example "
                                    "'eks:my-cluster/my-namespace'. Must be an allowed environment; empty = "
                                    "the allowed environment when only one is configured."),
        start_time: str = Field(
            default="", description="Window start in UTC: ISO-8601, 'YYYY-MM-DD HH:MM:SS' or unix seconds. "
                                    "Empty = 30 minutes before end_time."),
        end_time: str = Field(
            default="", description="Window end in UTC: ISO-8601, 'YYYY-MM-DD HH:MM:SS' or unix seconds. "
                                    "Empty = now. The window can be at most 24 hours."),
        has_fault: bool = Field(
            default=False, description="Only traces where this service had a fault (5xx)."),
        has_error: bool = Field(
            default=False, description="Only traces where this service had an error (4xx). "
                                       "Together with has_fault: fault OR error."),
        min_response_time_seconds: float = Field(
            default=0, description="Only traces where this service took at least this many seconds to respond. "
                                   "0 = no latency filter."),
        max_results: int = Field(
            default=trace_finder.DEFAULT_RESULTS,
            description=f"Number of trace summaries to return, 1 to {trace_finder.MAX_RESULTS}."),
    ) -> str:
        if environment not in scope.environments:  # guard 의 범위 규칙을 거치지 않은 호출은 받지 않는다
            raise tool_policy.ScopeError("environment is not an allowed environment")
        return trace_finder.find_traces(
            aws_clients.xray_client, service_name=service_name, environment=environment, start_time=start_time,
            end_time=end_time, has_fault=has_fault, has_error=has_error,
            min_response_time_seconds=min_response_time_seconds, max_results=max_results, limit_chars=max_chars,
            scrub=tool_policy.redact, exclusion=scope.exclusion)

    wrapper_functions = {"list_monitored_services": list_monitored_services}
    if set(wrapper_functions) != set(tool_policy.WRAPPER_SERVED_TOOLS):
        raise tool_policy.ToolInventoryError("wrapper-served tools differ from tool_policy.WRAPPER_SERVED_TOOLS")
    if set(tool_policy.DESCRIPTIONS) != set(tool_policy.expected_tool_names()):
        raise tool_policy.ToolInventoryError("tool_policy.DESCRIPTIONS must describe exactly the exposed tools")

    listed = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    for name in tool_policy.plan_removals(listed):  # 분류와 다르면 여기서 ToolInventoryError
        mcp.remove_tool(name)
    for name in tool_policy.EXPOSED_UPSTREAM_TOOLS:
        mcp.remove_tool(name)
        register(name, wrapper_functions[name] if name in wrapper_functions else upstream_function(name))
    # 상위 main() 과 같은 설정: get_endpoint_performance 가 Application Signals 경로를 쓴다 (AWS 호출 없음).
    # 상위 main() 의 initialize_env_cache() (시작 시 ListServices) 는 노출 도구에 필요 없어 생략한다
    service_events_state.set_appsignals_enabled(True)
    register(tool_policy.HELPER_TOOL, find_traces)

    final = sorted(tool.name for tool in asyncio.run(mcp.list_tools()))
    if final != tool_policy.expected_tool_names():
        raise tool_policy.ToolInventoryError(f"unexpected exposed tools: {final}")

    mcp.middleware.append(MarkFailures())
    global SCOPE
    SCOPE = scope  # 정책 적용이 끝난 뒤에만 바꾼다 (두 번째 build_server() 는 위에서 실패한다)

    @mcp.custom_route("/ping", methods=["GET"])
    async def ping(_: Request) -> JSONResponse:
        return JSONResponse({"status": "Healthy"})

    return mcp


class _DropPingAccessLog(logging.Filter):
    """AgentCore 가 몇 초마다 부르는 GET /ping 접근 로그는 남기지 않는다."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/ping" not in record.getMessage()


# AgentCore Runtime 컨테이너는 모든 인터페이스(0.0.0.0)에서 받아야 한다 (런타임 MCP 계약). 컨테이너 밖에서 돌릴 때는
# MCP_HOST 로 좁힌다. 값은 IPv4 미지정 주소 그대로다
_CONTAINER_BIND_ALL = str(ipaddress.IPv4Address(0))


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("uvicorn.access").addFilter(_DropPingAccessLog())
    # stateless 모드에서 요청마다 찍히는 "Terminating session: None"
    logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)
    env = configure_environment()
    mcp = build_server()
    log.info("upstream=%s==%s region=%s preset=%s allowed_environments=%s account_id_set=%s tz=%s "
             "rename_error_keys=%s excluded_operation_paths=%s tools=%s",
             tool_policy.UPSTREAM_DISTRIBUTION, metadata.version(tool_policy.UPSTREAM_DISTRIBUTION), env["region"],
             env["preset"], ",".join(env["allowed_environments"]), env["account_id_set"], time.tzname[0],
             tool_policy.RENAME_ERROR_KEYS, env["excluded_operation_paths"],
             ",".join(tool_policy.expected_tool_names()))
    # AgentCore Runtime MCP 계약: 0.0.0.0:8000, /mcp, stateless streamable HTTP
    mcp.run(transport="streamable-http", host=os.environ.get("MCP_HOST", _CONTAINER_BIND_ALL),
            port=int(os.environ.get("MCP_PORT", "8000")), streamable_http_path="/mcp", stateless_http=True)


if __name__ == "__main__":
    main()
