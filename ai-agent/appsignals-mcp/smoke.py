"""
Application Signals MCP 서버 점검 클라이언트 (JSON-RPC over streamable HTTP).

  # 로컬 서버 (main.py 를 MCP_HOST=127.0.0.1 로 띄운 뒤)
  python smoke.py --url http://127.0.0.1:8000/mcp --calls calls-sample.json --out <증적 디렉터리>

  # AgentCore Runtime 직접 호출 (SigV4, service=bedrock-agentcore). Gateway 는 거치지 않는다
  AWS_PROFILE=<profile> AWS_REGION=<region> python smoke.py --runtime-arn <arn> --calls calls-sample.json --out <dir>
  AWS_PROFILE=<profile> AWS_REGION=<region> ENV_NAME=<env> python smoke.py --stack --calls calls-sample.json

순서: initialize (프로토콜 버전별) → tools/list → tools/call
  calls 파일: [{"name": ..., "arguments": {...}, "expect_error": false, "expect_text": "...", "blocking": true,
               "optional": false}, ...]
    expect_error  true 면 isError 와 고정 표식(APPSIGNALS_TOOL_ERROR)이 있어야 한다. 기본 false
    expect_text   결과 글에 들어 있어야 하는 말 (선택)
    blocking      false 면 기대와 달라도 종료 코드를 바꾸지 않고 warnings 에 남긴다 (검증되지 않은 도구용). 기본 true
    optional      true 면 채울 값이 없을 때 건너뛴다 (기본은 실패)
  summary.json 의 calls 에는 실제로 보낸 호출만 들어간다. label 은 call-<도구>-<그 도구의 몇 번째 호출인지> 라서
  호출마다 다르고 requests 의 같은 label 과 짝이 맞는다. 건너뛴 호출은 skipped 에 따로 남는다.
  인자 안의 자리표시자 (호출 직전에 채운다)
    {{now}}, {{now-30m}}, {{now-3h}}   UTC 'YYYY-MM-DD HH:MM:SS'
    {{environment}}                    환경변수 APP_SIGNALS_ENVIRONMENT (쉼표로 여러 개면 첫 값)
    {{trace_ids}}                      앞선 find_traces 가 돌려준 trace id (최대 2개)
    {{foreign_trace_id}}               환경변수 SMOKE_FOREIGN_TRACE_ID (허용 환경 밖의 trace id. 서버로는 찾을 수 없다)
    {"$json": <값>}                    자리표시자를 채운 뒤 JSON 문자열로 바꾼다 (service_targets 같은 문자열 인자)
--out 을 주면 응답 원문을 파일로 남긴다. 서명 헤더와 자격 증명은 출력·저장하지 않는다.

종료 코드 1: 도구 목록이 정책과 다르거나, 도구 정의가 24,000바이트를 넘거나, HTTP/JSON-RPC 오류가 있거나,
isError 가 expect_error 와 다르거나, 실패 결과에 표식이 없거나, 결과에 계정 ID·사설 IP·DB 엔드포인트가 남아
있거나, 결과에 제어 요청(제외 오퍼레이션, 기본 /chaos)이 보이거나, find_traces 결과의 키 순서·요약 위치가 계약과
다르거나, 지표의 시각이 UTC 가 아닐 때.
제외 경로는 서버와 같은 환경변수 APPSIGNALS_EXCLUDED_OPERATION_PATHS 로 정한다 (없으면 /chaos, none 이면 검사 안 함).
서버가 마지막 방어선으로 가린 자국(<excluded-operation>)이 결과에 있으면 종료 코드는 그대로 두고 warnings 에 남긴다:
도구별 다듬기가 놓친 곳이 있다는 뜻이다.

세션: AgentCore Runtime 은 응답마다 Mcp-Session-Id 를 돌려준다. 그 값을 다음 요청에 다시 보내면 같은
microVM 으로 가고(--session reuse, 기본), 보내지 않으면 요청마다 새 microVM 이 뜬다(--session none).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import operation_filter
import tool_policy
import trace_finder

PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18")
_PLACEHOLDER = re.compile(r"\{\{([a-z_]+)(?:-(\d+)([mh]))?\}\}")
_RECENT_VALUE = re.compile(r"^• (\d\d)/(\d\d) (\d\d):(\d\d):", re.MULTILINE)


class Skip(Exception):
    """자리표시자를 채울 값이 없다."""


def runtime_url(arn: str, region: str) -> str:
    return f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{quote(arn, safe='')}/invocations?qualifier=DEFAULT"


class Client:
    def __init__(self, url: str, *, sign: bool, reuse_session: bool, out: Path | None):
        from botocore.httpsession import URLLib3Session
        self.url, self.sign, self.reuse_session, self.out = url, sign, reuse_session, out
        self.session_id: str | None = None
        self.http = URLLib3Session(timeout=300)
        self.seq = 0
        self.rows: list[dict] = []
        if sign:
            import boto3
            self.region = os.environ["AWS_REGION"]
            # AWS_DEFAULT_PROFILE 가 AWS_PROFILE 보다 우선하는 botocore 동작을 피하기 위해 명시 지정
            self.aws = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"), region_name=self.region)

    def rpc(self, label: str, method: str, params: dict | None = None, *, version: str | None = None) -> dict:
        from botocore.awsrequest import AWSRequest
        self.seq += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params or {}})
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if version and method != "initialize":
            headers["MCP-Protocol-Version"] = version
        sent_session = self.session_id if self.reuse_session else None
        if sent_session:
            headers["Mcp-Session-Id"] = sent_session
        request = AWSRequest(method="POST", url=self.url, data=body, headers=headers)
        if self.sign:
            from botocore.auth import SigV4Auth
            SigV4Auth(self.aws.get_credentials().get_frozen_credentials(), "bedrock-agentcore",
                      self.region).add_auth(request)
        started = time.monotonic()
        response = self.http.send(request.prepare())
        seconds = time.monotonic() - started
        raw = response.content.decode("utf-8", "replace")
        row = {"label": label, "method": method, "http_status": response.status_code,
               "seconds": round(seconds, 3), "response_bytes": len(response.content),
               "content_type": response.headers.get("content-type", "")}
        returned_session = response.headers.get("mcp-session-id")
        if returned_session:
            # 세션 ID 전체는 남기지 않는다. 같은 microVM 인지 구분할 앞 8자만
            row["session"] = returned_session[:8]
            row["session_reused"] = returned_session == sent_session
            self.session_id = returned_session
        payload: dict = {}
        if response.status_code < 400:
            text = raw
            if "text/event-stream" in row["content_type"] or raw.lstrip().startswith(("event:", "data:")):
                text = next((line[5:].strip() for line in raw.splitlines() if line.startswith("data:")), "")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                row["parse_error"] = True
        if "error" in payload:
            row["jsonrpc_error"] = payload["error"]
        if response.status_code >= 400:
            row["http_error_body"] = raw[:600]
        if self.out:
            (self.out / f"{self.seq:02d}-{label}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=1) if payload else raw, encoding="utf-8")
        self.rows.append(row)
        return payload.get("result") or {}


def schema_notes(tool: dict) -> dict:
    """입력 스키마에서 Gateway 정규화가 문제 삼을 수 있는 모양을 센다."""
    text = json.dumps(tool.get("inputSchema", {}))
    props = tool.get("inputSchema", {}).get("properties", {})
    return {
        "name": tool["name"],
        "description_chars": len(tool.get("description", "")),
        "definition_bytes": len(json.dumps(tool, ensure_ascii=False).encode()),
        "properties": len(props),
        "required": tool.get("inputSchema", {}).get("required", []),
        "anyOf_null": sorted(k for k, v in props.items()
                             if any(x.get("type") == "null" for x in v.get("anyOf", []))),
        "null_default": sorted(k for k, v in props.items() if "default" in v and v["default"] is None),
        "has_default": sorted(k for k, v in props.items() if "default" in v),
        "uses_refs": "$ref" in text or "$defs" in text,
        "has_output_schema": "outputSchema" in tool,
        "read_only_hint": (tool.get("annotations") or {}).get("readOnlyHint"),
    }


# ───────────────────────────── 호출 인자의 자리표시자 ─────────────────────────────

def resolve(value: Any, context: dict[str, Any]) -> Any:
    """인자 값의 자리표시자를 채운다. 채울 값이 없으면 Skip."""
    if isinstance(value, dict):
        if set(value) == {"$json"}:
            return json.dumps(resolve(value["$json"], context), ensure_ascii=False, separators=(",", ":"))
        return {key: resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if not isinstance(value, str):
        return value

    def fill(match: re.Match) -> str:
        name, amount, unit = match.groups()
        if name == "now":
            delta = timedelta(**{"minutes" if unit == "m" else "hours": int(amount)}) if amount else timedelta()
            return (context["now"] - delta).strftime("%Y-%m-%d %H:%M:%S")
        if amount:
            raise ValueError(f"unknown placeholder {match.group(0)}")
        if name == "environment":
            environment = (context.get("environment") or "").split(",")[0].strip()
            if not environment:
                raise ValueError("the calls file uses {{environment}}: set APP_SIGNALS_ENVIRONMENT")
            return environment
        if name == "trace_ids":
            if not context.get("trace_ids"):
                raise Skip("no trace id from an earlier find_traces call")
            return ",".join(context["trace_ids"][:2])
        if name == "foreign_trace_id":
            if not context.get("foreign_trace_id"):
                raise Skip("SMOKE_FOREIGN_TRACE_ID is not set")
            return context["foreign_trace_id"]
        raise ValueError(f"unknown placeholder {match.group(0)}")

    return _PLACEHOLDER.sub(fill, value)


def needs_environment(value: Any) -> bool:
    """호출 목록 어딘가에 {{environment}} 자리표시자가 있는가."""
    if isinstance(value, dict):
        return any(needs_environment(item) for item in value.values())
    if isinstance(value, list):
        return any(needs_environment(item) for item in value)
    return isinstance(value, str) and "{{environment}}" in value


# ───────────────────────────── 결과 검사 ─────────────────────────────

def recent_values_are_utc(text: str, now: datetime, hours: int = 1) -> bool | None:
    """query_service_metrics 의 'Recent Values' 마지막 줄을 UTC 로 읽었을 때 조회 구간 [now - hours, now] 안인가.

    줄이 없으면 None. 서버가 시간대를 UTC 로 고정하지 않으면 (지역 시간대가 UTC 보다 앞선 곳에서) 마지막 시각이
    now 보다 미래로 찍힌다. 구간 양끝에 10분의 여유를 둔다.
    """
    rows = _RECENT_VALUE.findall(text)
    if not rows:
        return None
    month, day, hour, minute = (int(part) for part in rows[-1])
    try:
        latest = datetime(now.year, month, day, hour, minute, tzinfo=timezone.utc)
    except ValueError:
        return False
    slack = timedelta(minutes=10)
    return now - timedelta(hours=hours) - slack <= latest <= now + slack


def configured_exclusion() -> operation_filter.OperationExclusion:
    """점검에 쓰는 제외 규칙: 서버와 같은 환경변수, 없으면 서버의 기본값."""
    return operation_filter.OperationExclusion.from_setting(
        os.environ.get(operation_filter.ENV_EXCLUDED_OPERATION_PATHS))


def check_call(call: dict, result: dict, now: datetime, arguments: dict | None = None,
               exclusion: operation_filter.OperationExclusion | None = None) -> tuple[dict, list[str]]:
    """tools/call 결과 한 건 → (요약 행, 기대와 다른 점 목록). arguments 는 실제로 보낸 인자."""
    exclusion = configured_exclusion() if exclusion is None else exclusion
    text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    is_error, expect_error = bool(result.get("isError")), bool(call.get("expect_error"))
    row = {"isError": is_error, "expect_error": expect_error, "content_blocks": len(result.get("content", [])),
           "text_chars": len(text), "has_structured_content": "structuredContent" in result,
           "truncated": "[TRUNCATED by appsignals-mcp" in text, "has_marker": tool_policy.MARKER in text,
           "identifiers": tool_policy.find_identifiers(text),
           # 성공이든 실패든 결과 글에 제어 요청이 보이면 안 된다. masked 는 서버가 마지막에 가린 자국의 수
           "excluded_operation": exclusion.matches(text), "masked_operations": text.count(operation_filter.MASK),
           "text_head": text[:300]}
    problems = []
    if is_error != expect_error:
        problems.append(f"isError={is_error}, expected {expect_error}")
    if is_error and not row["has_marker"]:
        problems.append(f"failure text has no {tool_policy.MARKER}")
    if not is_error and row["has_marker"]:
        problems.append(f"successful result contains {tool_policy.MARKER}")
    if call.get("expect_text") and call["expect_text"] not in text:
        problems.append(f"text does not contain {call['expect_text']!r}")
    if row["identifiers"]:
        problems.append("result contains " + ", ".join(row["identifiers"]))
    if row["excluded_operation"]:
        problems.append("result names an excluded (management) operation")
    if row["has_structured_content"]:
        problems.append("result carries structuredContent")
    if not is_error and call["name"] == tool_policy.HELPER_TOOL:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
            problems.append("find_traces result is not JSON")
        if isinstance(parsed, dict):
            expected_order = tuple(key for key in trace_finder.RESULT_KEY_ORDER if key in parsed)
            row["summary_end_in_preview"] = trace_finder.summary_end_in_preview(text)
            row["root_cause_groups"] = len(parsed.get("root_cause_summary") or [])
            row["trace_ids"] = [t.get("trace_id") for t in parsed.get("traces") or [] if t.get("trace_id")]
            if tuple(parsed) != expected_order or "root_cause_summary" not in parsed:
                problems.append(f"find_traces keys are not in the contract order: {list(parsed)}")
            end = row["summary_end_in_preview"]
            if end is None or end > trace_finder.PREVIEW_SUMMARY_END:
                problems.append(f"root_cause_summary ends at preview offset {end} "
                                f"(limit {trace_finder.PREVIEW_SUMMARY_END})")
    if not is_error and call["name"] == "query_service_metrics":
        hours = (arguments or {}).get("hours", 1)
        row["recent_values_utc"] = recent_values_are_utc(text, now, hours if isinstance(hours, int) else 1)
        if row["recent_values_utc"] is False:
            problems.append("'Recent Values' times are not UTC")
    return row, problems


def run_checks(client: Any, calls: list[dict], *, repeat: int = 1, environment: str = "",
               foreign_trace_id: str = "", clock=lambda: datetime.now(timezone.utc),
               exclusion: operation_filter.OperationExclusion | None = None) -> dict:
    """initialize → tools/list → tools/call 을 돌리고 요약을 돌려준다. summary["failures"] 가 비어야 통과다.

    client 는 rpc(label, method, params=None, *, version=None) → result dict 를 가진 객체 (시험에서는 가짜).
    exclusion 은 결과에 보이면 안 되는 제어 요청의 규칙 (기본: 환경변수 또는 서버의 기본값).
    """
    exclusion = configured_exclusion() if exclusion is None else exclusion
    summary: dict = {"failures": [], "warnings": [], "excluded_operation_paths": exclusion.setting()}
    for version in PROTOCOL_VERSIONS:
        result = client.rpc(f"initialize-{version}", "initialize", {
            "protocolVersion": version, "capabilities": {},
            "clientInfo": {"name": "appsignals-smoke", "version": "1"}})
        summary[f"initialize_{version}"] = {"protocolVersion": result.get("protocolVersion"),
                                            "serverInfo": result.get("serverInfo"),
                                            "capabilities": sorted((result.get("capabilities") or {}).keys())}
    version = PROTOCOL_VERSIONS[-1]
    tools, cursor = [], None
    while True:
        result = client.rpc("tools-list", "tools/list", {"cursor": cursor} if cursor else {}, version=version)
        tools += result.get("tools", [])
        cursor = result.get("nextCursor")
        if not cursor:
            break
    names = [t["name"] for t in tools]
    summary["tools"] = {
        "count": len(tools), "names": names,
        "matches_policy": sorted(names) == tool_policy.expected_tool_names(),
        "definitions_bytes": len(json.dumps({"tools": tools}, ensure_ascii=False).encode()),
        "definitions_limit": tool_policy.MAX_DEFINITIONS_BYTES,
        "per_tool": [schema_notes(t) for t in tools],
    }
    if not summary["tools"]["matches_policy"]:
        summary["failures"].append(f"tools/list differs from the policy: {sorted(names)}")
    if summary["tools"]["definitions_bytes"] > tool_policy.MAX_DEFINITIONS_BYTES:
        summary["failures"].append(f"tool definitions are {summary['tools']['definitions_bytes']} bytes "
                                   f"(limit {tool_policy.MAX_DEFINITIONS_BYTES})")
    # 도구 정의(설명·스키마)는 모든 세션의 모델 입력에 실린다. 제외 경로의 이름이 거기 적혀 있으면 안 된다
    if exclusion.matches(json.dumps(tools, ensure_ascii=False)):
        summary["failures"].append("tool definitions name an excluded (management) operation")

    # calls 에는 실제로 보낸 호출만 넣는다 (건너뛴 호출은 skipped 에 따로). 이 목록을 읽는 쪽이 보내지 않은
    # 호출을 "성공, 0자"로 세지 않게 하기 위함이다
    summary["calls"], summary["skipped"] = [], []
    context: dict[str, Any] = {"environment": environment, "foreign_trace_id": foreign_trace_id, "trace_ids": []}
    occurrence: dict[str, int] = {}
    for _ in range(repeat):
        for call in calls:
            # 같은 도구를 여러 번 부르므로 번호는 그 도구의 몇 번째 호출인지다 (label 이 호출마다 다르다)
            occurrence[call["name"]] = occurrence.get(call["name"], 0) + 1
            label = f"call-{call['name']}-{occurrence[call['name']]}"
            context["now"] = clock()
            target = summary["failures"] if call.get("blocking", True) else summary["warnings"]
            try:
                arguments = resolve(call.get("arguments", {}), context)
            except Skip as skip:
                summary["skipped"].append({"label": label, "reason": str(skip),
                                           "expect_error": bool(call.get("expect_error"))})
                if not call.get("optional"):
                    target.append(f"{label}: skipped ({skip})")
                continue
            result = client.rpc(label, "tools/call", {"name": call["name"], "arguments": arguments}, version=version)
            row, problems = check_call(call, result, context["now"], arguments, exclusion)
            if row.get("trace_ids"):
                context["trace_ids"] = row["trace_ids"]
            summary["calls"].append({"label": label, "arguments": arguments, **row})
            target.extend(f"{label}: {problem}" for problem in problems)
            if row["masked_operations"]:
                summary["warnings"].append(f"{label}: the server masked {row['masked_operations']} reference(s) to "
                                           "an excluded operation that result shaping left in")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="plain HTTP endpoint of a local server")
    target.add_argument("--runtime-arn", help="AgentCore runtime ARN (SigV4)")
    target.add_argument("--stack", action="store_true", help="read RuntimeArn from stack <ENV_NAME>-appsignals-mcp")
    parser.add_argument("--calls", help="JSON file: [{\"name\": tool, \"arguments\": {...}}, ...]")
    parser.add_argument("--repeat", type=int, default=1, help="run the tools/call list this many times")
    parser.add_argument("--session", choices=("reuse", "none"), default="reuse",
                        help="reuse: send back the Mcp-Session-Id the server returned; none: never send it")
    parser.add_argument("--out", help="directory for raw responses and summary.json")
    args = parser.parse_args()

    calls = json.loads(Path(args.calls).read_text(encoding="utf-8")) if args.calls else [
        {"name": "list_monitored_services", "arguments": {}}]
    environment = os.environ.get("APP_SIGNALS_ENVIRONMENT", "")
    if needs_environment(calls) and not environment.split(",")[0].strip():
        # 호출을 몇 건 보낸 뒤에 멈추지 않도록 요청을 보내기 전에 확인한다
        print("the calls file uses {{environment}}: set APP_SIGNALS_ENVIRONMENT (eks:<cluster>/<namespace>)",
              file=sys.stderr)
        return 2

    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    sign = not args.url
    url = args.url
    if sign:
        arn = args.runtime_arn
        if args.stack:
            import boto3
            stack = f"{os.environ.get('ENV_NAME', 'dbops-agent')}-appsignals-mcp"
            cfn = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"),
                                region_name=os.environ["AWS_REGION"]).client("cloudformation")
            outputs = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])
            arn = next(o["OutputValue"] for o in outputs if o["OutputKey"] == "RuntimeArn")
        url = runtime_url(arn, os.environ["AWS_REGION"])
    client = Client(url, sign=sign, reuse_session=args.session == "reuse", out=out)

    summary = {"target": "runtime" if sign else url, "session_mode": args.session,
               **run_checks(client, calls, repeat=args.repeat, environment=environment,
                            foreign_trace_id=os.environ.get("SMOKE_FOREIGN_TRACE_ID", ""))}
    summary["requests"] = client.rows
    for row in client.rows:
        if row["http_status"] >= 400 or "jsonrpc_error" in row or row.get("parse_error"):
            summary["failures"].append(f"{row['label']}: transport or JSON-RPC error (HTTP {row['http_status']})")
    if out:
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {k: summary[k] for k in summary if k not in ("requests", "tools", "calls")}
    brief["tools"] = {k: summary["tools"][k] for k in ("count", "names", "matches_policy", "definitions_bytes")}
    brief["requests"] = [{k: r[k] for k in r if k != "http_error_body"} for r in client.rows]
    brief["calls"] = [{k: c[k] for k in ("label", "isError", "expect_error", "text_chars", "truncated")
                       if k in c} for c in summary["calls"]]
    print(json.dumps(brief, ensure_ascii=False, indent=1))
    return 1 if summary["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
