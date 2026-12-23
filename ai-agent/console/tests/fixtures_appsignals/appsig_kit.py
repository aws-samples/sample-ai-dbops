"""
Application Signals 화면 시험의 공통 도구: 합성 AWS 응답, 가짜 boto3 세션·클라이언트, 식별자 검사기.

실제 계정에서 가져온 값은 없다. 계정 ID 는 자리표시자 111122223333 이고, ARN·사설 IP·RDS/ElastiCache 호스트 이름처럼
저장소에 그대로 두면 안 되는 모양은 이 파일이 실행 시점에 조각을 이어 만든다 (aws.json 의 @...@ 토큰).
"""

import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parents[1]
ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
CLUSTER = "example-eks"
ENV = f"eks:{CLUSTER}/shop"
NOW = datetime(2026, 11, 18, 2, 0, 5, tzinfo=timezone.utc).timestamp()
TRACE_ID = "1-691bd0a4-0123456789abcdef01234567"

ARN_PREFIX = ":".join(["arn", "aws"])
PRIVATE_IP = ".".join(["10", "20", "30", "47"])
MORE_PRIVATE = [".".join(["172", "20", "1", "9"]), ".".join(["192", "168", "0", "4"])]
NOT_PRIVATE = [".".join(["172", "32", "0", "1"]), "8.8.8.8"]
OTHER_ACCOUNT = "4444" + "5555" + "6666"      # 설정에 없는 계정 (자리표시자가 아닌 12자리)
RDS_SUFFIX = ".cluster-c0ffee0example." + REGION + "." + "rds" + ".amazonaws" + ".com"
CACHE_SUFFIX = ".abc123.apn2." + "cache" + ".amazonaws" + ".com"
TOKENS = {"@ACCOUNT@": ACCOUNT, "@ARN@": ARN_PREFIX, "@IP@": PRIVATE_IP, "@RDS@": RDS_SUFFIX, "@CACHE@": CACHE_SUFFIX}

# 응답에 남으면 안 되는 모양 (화면·브라우저로 나가는 JSON 문자열에 대해 검사한다)
ANCHORED_ACCOUNT = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")
PRIVATE_IPV4 = re.compile(r"(?<![0-9.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![0-9])")


def leaks(value) -> list[str]:
    """JSON 으로 직렬화한 응답에 남은 식별자 종류. 비어 있어야 통과."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    found = []
    if ACCOUNT in text:
        found.append("account_literal")
    if ANCHORED_ACCOUNT.search(text):
        found.append("account_pattern")
    if "arn:" in text:
        found.append("arn")
    if "amazonaws.com" in text:
        found.append("aws_host")
    if PRIVATE_IPV4.search(text):
        found.append("private_ip")
    return found


def load_module(name: str, relpath: str):
    """콘솔 모듈을 server.py 와 같은 방식(파일 경로)으로 불러온다."""
    spec = importlib.util.spec_from_file_location(name, CONSOLE / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture() -> dict:
    text = (HERE / "aws.json").read_text(encoding="utf-8")
    for token, value in TOKENS.items():
        text = text.replace(token, value)
    return json.loads(text)


def client_error(operation: str, code: str = "AccessDeniedException") -> ClientError:
    """botocore 오류. 문장에는 실제처럼 역할 ARN 을 넣는다 (응답에 나오면 안 된다)."""
    message = (f"User: {ARN_PREFIX}:sts::{ACCOUNT}:assumed-role/example-console-web/i-0abc is not authorized to perform "
               f"this action on resource {ARN_PREFIX}:application-signals:{REGION}:{ACCOUNT}:service/*")
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeClient:
    """boto3 클라이언트 대역. 준비하지 않은 연산을 부르면 시험이 실패한다."""

    def __init__(self, name: str, **handlers):
        self._name, self.calls, self.handlers = name, [], dict(handlers)

    def __getattr__(self, operation):
        if operation.startswith("_"):
            raise AttributeError(operation)

        def call(**kwargs):
            self.calls.append((operation, kwargs))
            handler = self.handlers.get(operation)
            if handler is None:
                raise AssertionError(f"unexpected AWS call {self._name}.{operation}")
            if isinstance(handler, Exception):
                raise handler
            return handler(**kwargs) if callable(handler) else handler
        return call

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeSession:
    region_name = REGION

    def __init__(self, **clients):
        self.clients, self.created = clients, []

    def client(self, name, **kwargs):
        self.created.append((name, kwargs))
        key = name.replace("-", "_")
        if key not in self.clients:
            raise AssertionError(f"unexpected boto3 client {name}")
        return self.clients[key]


def paged(pages: list):
    """NextToken 으로 이어지는 응답 목록."""
    def handler(**kwargs):
        index = int(kwargs["NextToken"].rsplit("-", 1)[-1]) - 1 if kwargs.get("NextToken") else 0
        return pages[index]
    return handler


def metric_data(values):
    """get_metric_data 대역. values(dims dict, metric, stat) → [(지금으로부터 몇 분 전, 값)] 또는 None(데이터 없음)."""
    def handler(**kwargs):
        results = []
        for query in kwargs["MetricDataQueries"]:
            stat = query["MetricStat"]
            metric = stat["Metric"]
            dims = {d["Name"]: d["Value"] for d in metric["Dimensions"]}
            assert metric["Namespace"] == "ApplicationSignals"
            points = values(dims, metric["MetricName"], stat["Stat"]) or []
            points = sorted(points, reverse=True)       # 오래된 것부터
            results.append({"Id": query["Id"], "StatusCode": "Complete",
                            "Timestamps": [datetime.fromtimestamp(NOW - 60 * ago, timezone.utc) for ago, _ in points],
                            "Values": [value for _, value in points]})
        return {"MetricDataResults": results}
    return handler


def golden(dims, metric, stat):
    """overview·service 시험의 기본 지표. order-api 는 5xx 가 있고, payment-service 는 Fault·Error 를 보고하지 않는다."""
    service, operation, remote = dims.get("Service"), dims.get("Operation"), dims.get("RemoteService")
    if remote or operation:
        if (metric, stat) == ("Latency", "SampleCount"):
            return [(3, 100.0), (2, 110.0)]
        if (metric, stat) == ("Latency", "p99"):
            return [(3, 38.0), (2, 4978.4)]
        if (metric, stat) == ("Fault", "Sum"):
            return [(3, 0.0), (2, 7.0)]
        return [(3, 1.0)] if (metric, stat) == ("Error", "Sum") else None
    if service == "order-api":
        return {("Latency", "SampleCount"): [(3, 300.0), (2, 298.0), (1, 302.0)],
                ("Latency", "p99"): [(3, 201.2), (2, 5012.4), (1, 212.44)],
                ("Fault", "Sum"): [(3, 0.0), (2, 45.0), (1, 0.0)],
                ("Error", "Sum"): [(3, 1.0), (2, 2.0), (1, 0.0)]}.get((metric, stat))
    if service == "payment-service":
        return {("Latency", "SampleCount"): [(2, 50.0)], ("Latency", "p99"): [(2, 40.0)]}.get((metric, stat))
    return None


def trace_summaries(data: dict) -> list:
    rows = []
    for row in data["trace_summaries"]:
        row = dict(row)
        row["StartTime"] = datetime.fromtimestamp(NOW, timezone.utc) + timedelta(seconds=row.pop("StartOffsetSeconds"))
        rows.append(row)
    return rows


def trace_response(data: dict, trace_id: str = TRACE_ID, documents: list | None = None) -> dict:
    documents = data["trace_documents"] if documents is None else documents
    return {"Traces": [{"Id": trace_id, "Duration": 5.012, "LimitExceeded": False,
                        "Segments": [{"Id": doc["id"], "Document": json.dumps(doc)} for doc in documents]}],
            "UnprocessedTraceIds": []}


def clients(data: dict | None = None, **overrides) -> dict:
    """세 서비스의 가짜 클라이언트 (application-signals, cloudwatch, xray). overrides 로 연산 하나를 바꾼다."""
    data = data or fixture()
    appsignals = FakeClient(
        "application-signals",
        list_services=paged(data["list_services"]),
        list_service_operations=data["list_service_operations"],
        list_service_dependencies=data["list_service_dependencies"],
        list_service_dependents=data["list_service_dependents"],
        list_service_level_objectives=data["list_service_level_objectives"],
        batch_get_service_level_objective_budget_report=data["budget_report"])
    cloudwatch = FakeClient("cloudwatch", get_metric_data=metric_data(golden))
    xray = FakeClient("xray", get_trace_summaries={"TraceSummaries": trace_summaries(data)},
                      batch_get_traces=trace_response(data))
    out = {"application_signals": appsignals, "cloudwatch": cloudwatch, "xray": xray}
    for name, handler in overrides.items():
        client, operation = name.split("__", 1)
        out[client].handlers[operation] = handler
    return out


def make_api(module, cluster: str = CLUSTER, account: str = ACCOUNT, services_path=None, **overrides):
    """AppSignalsApi + 가짜 세션. 시계는 NOW 로 고정한다."""
    fakes = clients(**overrides)
    session = FakeSession(**fakes)
    api = module.AppSignalsApi(session, REGION, cluster, account, services_path or HERE / "app_services.json")
    api._clock = lambda: NOW
    return api, session, fakes
