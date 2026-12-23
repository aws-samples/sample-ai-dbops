"""AI 스택 배포(aideploy): CloudFormation 호출을 한곳에 모은 얇은 래퍼.

조회(discovery), 작업 실행기(runner), 서비스(app)가 같은 객체를 쓴다. boto3 는 직접 불러오지 않는다:
주입받은 CloudFormation 클라이언트의 메서드만 부른다. 그래서 시험에서는 기록만 하는 가짜 클라이언트를 넣는다.

  StackInfo (stack_info 가 만드는 dict, 스택이 없으면 None)
    {"name", "stack_id", "status", "role_arn"(없으면 None), "created", "updated"(변경된 적이 없으면 created 와 같다),
     "parameters": {이름: 값}, "outputs": {이름: 값}, "tags": {키: 값}}
  상태 묶음은 contract.status_group 이 정한다.

오류: AWS 가 돌려준 오류는 클라이언트가 던진 그대로 올라간다 (메시지에 계정 ID 나 ARN 이 있을 수 있으므로
호출한 쪽이 화면·기록에 그대로 쓰지 않는다). 이 모듈이 직접 던지는 것은 CfnError 와 CfnTimeout 뿐이고,
그 메시지에는 스택 ID 를 넣지 않는다.
"""
from __future__ import annotations

import time

from . import contract

CAPABILITIES = ["CAPABILITY_IAM"]       # deployer-stack.yaml 은 이름을 정하지 않은 IAM 역할 하나를 만든다
POLL_SECONDS = 5
NO_UPDATES = "No updates are to be performed"
THROTTLE_CODES = frozenset({"Throttling", "ThrottlingException", "RequestLimitExceeded", "TooManyRequestsException"})
# ListImports 는 호출 한도가 낮다. 제거 미리보기와 제거 작업의 사전 확인이 Export 마다 한 번씩, 몇 초 사이에 연달아
# 부르면 Throttling 으로 거절된다 (실환경 2026-12-01: 제거 작업이 사전 확인에서 "ListImports: Throttling" 으로 멈췄다).
# 잠깐 기다렸다가 다시 부른다: 2, 4, 6, 8, 10초 (합쳐 30초)
IMPORT_RETRIES = 5
IMPORT_RETRY_SECONDS = 2
CANCELLED_REASONS = ("Resource creation cancelled", "Resource update cancelled", "Resource deletion cancelled")
REASON_LIMIT = 600
EVENT_PAGES = 20                        # since 없이 부를 때 뒤로 읽는 쪽수 상한


class CfnError(Exception):
    """이 모듈이 스스로 판단해 던지는 오류 (없는 스택, 없는 파라미터, 스택 ID 가 아닌 삭제 대상)."""


class CfnTimeout(CfnError):
    """wait() 가 정해진 시간 안에 스택이 멈추는 것을 보지 못했다."""

    def __init__(self, stack_id: str, status: str | None, timeout_s: int):
        super().__init__(f"stack operation did not settle within {timeout_s}s (last status {status or 'unknown'})")
        self.stack_id = stack_id
        self.status = status
        self.timeout_s = timeout_s


def _iso(value) -> str | None:
    """datetime → "2026-11-18T03:16:10Z". 이미 문자열이면 그대로."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if value.utcoffset() is not None:
        value = value - value.utcoffset()
    return value.replace(tzinfo=None, microsecond=0).isoformat() + "Z"


def _epoch(value) -> float:
    return value.timestamp() if hasattr(value, "timestamp") else float(value)


def _aws_error(error: BaseException) -> tuple[str, str]:
    """botocore ClientError 모양(.response["Error"])에서 (코드, 메시지). 그런 모양이 아니면 ("", "")."""
    detail = (getattr(error, "response", None) or {}).get("Error") or {}
    return str(detail.get("Code") or ""), str(detail.get("Message") or "")


def _is_stack_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith("arn:") and ":stack/" in value


def stack_info(raw: dict) -> dict:
    """DescribeStacks 의 스택 하나 → StackInfo."""
    created = _iso(raw.get("CreationTime"))
    return {
        "name": raw.get("StackName"),
        "stack_id": raw.get("StackId"),
        "status": raw.get("StackStatus"),
        "role_arn": raw.get("RoleARN") or None,
        "created": created,
        "updated": _iso(raw.get("LastUpdatedTime")) or created,
        "parameters": {p["ParameterKey"]: p.get("ParameterValue", "") for p in raw.get("Parameters") or []},
        "outputs": {o["OutputKey"]: o.get("OutputValue", "") for o in raw.get("Outputs") or []},
        "tags": {t["Key"]: t.get("Value", "") for t in raw.get("Tags") or []},
    }


def _gone(name_or_id: str) -> dict:
    """이름으로 본 스택이 사라졌을 때 wait() 가 돌려주는 StackInfo (status_group → "absent")."""
    by_id = _is_stack_id(name_or_id)
    return {"name": None if by_id else name_or_id, "stack_id": name_or_id if by_id else None, "status": contract.GONE,
            "role_arn": None, "created": None, "updated": None, "parameters": {}, "outputs": {}, "tags": {}}


class Cfn:
    def __init__(self, client, *, sleep=time.sleep, clock=time.time):
        self._client = client
        self._sleep = sleep
        self._clock = clock

    # ── 읽기 ──
    def describe(self, name_or_id: str) -> dict | None:
        """StackInfo, 없으면 None. 스택 ID 로 부르면 지워진 스택도 DELETE_COMPLETE 로 돌아온다."""
        try:
            stacks = self._client.describe_stacks(StackName=name_or_id).get("Stacks") or []
        except Exception as error:
            code, message = _aws_error(error)
            if code == "ValidationError" and "does not exist" in message:
                return None
            raise
        return stack_info(stacks[0]) if stacks else None

    def exports(self) -> dict:
        """Export 이름 → {"value", "stack_id"} (계정·리전 전체)."""
        found: dict[str, dict] = {}
        for page in self._pages(self._client.list_exports):
            for item in page.get("Exports") or []:
                found[item["Name"]] = {"value": item.get("Value", ""), "stack_id": item.get("ExportingStackId")}
        return found

    def importers(self, export_name: str) -> list[str]:
        """이 Export 를 가져다 쓰는 스택 이름. 아무도 쓰지 않으면 빈 목록 (AWS 는 이 경우를 오류로 알린다)."""
        for attempt in range(IMPORT_RETRIES + 1):
            names: list[str] = []
            try:
                for page in self._pages(self._client.list_imports, ExportName=export_name):
                    names.extend(page.get("Imports") or [])
                return names
            except Exception as error:
                code, message = _aws_error(error)
                if code == "ValidationError" and "is not imported by any stack" in message:
                    return []
                # 호출 한도에 걸린 것만 다시 부른다. 끝까지 걸리면 그 오류를 그대로 올린다 ("아무도 쓰지 않는다" 로 읽지 않는다)
                if code not in THROTTLE_CODES or attempt == IMPORT_RETRIES:
                    raise
            self._sleep(IMPORT_RETRY_SECONDS * (attempt + 1))
        return []      # 닿지 않는다

    def resource_physical_id(self, stack_id: str, logical_id: str) -> str | None:
        """스택 리소스의 물리 ID. 스택이나 리소스가 없으면 None."""
        try:
            for page in self._pages(self._client.list_stack_resources, StackName=stack_id):
                for item in page.get("StackResourceSummaries") or []:
                    if item.get("LogicalResourceId") == logical_id:
                        return item.get("PhysicalResourceId") or None
        except Exception as error:
            code, message = _aws_error(error)
            if code == "ValidationError" and "does not exist" in message:
                return None
            raise
        return None

    def failed_events(self, stack_id: str, *, since: float | None = None, limit: int = 10) -> list[dict]:
        """실패한 리소스 이벤트 [{"logical_id", "type", "status", "reason"}], 일어난 순서 (원인이 먼저 온다).

        since(초 단위 시각) 이후 것만 본다. 다른 리소스의 실패 때문에 취소된 것("Resource creation cancelled")은
        원인이 따로 있을 때 뺀다.
        """
        failed: list[dict] = []
        pages = 0
        done = False
        for page in self._pages(self._client.describe_stack_events, StackName=stack_id):
            pages += 1
            for event in page.get("StackEvents") or []:          # 최신 것부터 온다
                at = _epoch(event["Timestamp"]) if event.get("Timestamp") is not None else None
                if since is not None and at is not None and at < since:
                    done = True
                    break
                if str(event.get("ResourceStatus") or "").endswith("_FAILED"):
                    failed.append(event)
            if done or (since is None and pages >= EVENT_PAGES):
                break
        failed.reverse()
        causes = [e for e in failed if not str(e.get("ResourceStatusReason") or "").startswith(CANCELLED_REASONS)]
        return [{"logical_id": e.get("LogicalResourceId"), "type": e.get("ResourceType"),
                 "status": e.get("ResourceStatus"), "reason": str(e.get("ResourceStatusReason") or "")[:REASON_LIMIT]}
                for e in (causes or failed)[:max(0, limit)]]

    # ── 변경 ──
    def create_or_update(self, name: str, template_body: str, parameters: dict, tags: dict) -> dict:
        """스택이 없으면 만들고 있으면 바꾼다 → {"operation": "create" | "update" | "none", "stack_id"}.

        태그는 만들 때만 건다 (스택 태그는 소유 증거라서 그 뒤로 바꾸지 않는다). 바꿀 때는 이름이 아니라 방금 본
        스택 ID 를 써서, 그사이 같은 이름으로 다시 만들어진 스택을 건드리지 않는다. 멈춘 상태가 아닌 스택(되돌려진
        생성 등)은 CloudFormation 이 거절한다: 지우고 다시 만드는 판단은 호출한 쪽이 한다.
        """
        values = [{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()]
        existing = self.describe(name)
        if existing is None or contract.status_group(existing["status"]) == "absent":
            created = self._client.create_stack(
                StackName=name, TemplateBody=template_body, Parameters=values, Capabilities=list(CAPABILITIES),
                Tags=[{"Key": key, "Value": value} for key, value in tags.items()])
            return {"operation": "create", "stack_id": created["StackId"]}
        return self._update(existing["stack_id"], TemplateBody=template_body, Parameters=values)

    def set_parameter(self, stack_id: str, name: str, value: str) -> dict:
        """파라미터 하나만 바꾼다: 템플릿과 다른 파라미터 값은 스택에 있는 것을 그대로 쓴다. 반환은 create_or_update 와 같다."""
        existing = self.describe(stack_id)
        if existing is None or contract.status_group(existing["status"]) == "absent":
            raise CfnError("stack does not exist")
        if name not in existing["parameters"]:
            raise CfnError(f"stack has no parameter named {name}")
        values = [{"ParameterKey": key, "ParameterValue": value} if key == name
                  else {"ParameterKey": key, "UsePreviousValue": True} for key in existing["parameters"]]
        return self._update(existing["stack_id"], UsePreviousTemplate=True, Parameters=values)

    def delete(self, stack_id: str) -> None:
        """스택 ID 로만 지운다. 이름은 받지 않는다: ID 는 같은 이름으로 다시 만들어진 다른 스택을 가리킬 수 없다."""
        if not _is_stack_id(stack_id):
            raise CfnError("delete needs a stack id, not a stack name")
        self._client.delete_stack(StackName=stack_id)

    def wait(self, stack_id: str, *, timeout_s: int, on_poll=None) -> dict:
        """진행 중인 작업이 끝날 때까지 기다리고 마지막 StackInfo 를 돌려준다. 시간이 다 되면 CfnTimeout.

        on_poll(info) 는 아직 진행 중일 때마다 불린다. 이름으로 기다리던 스택이 사라지면 상태가 DELETE_COMPLETE 인
        StackInfo 를 돌려준다. REVIEW_IN_PROGRESS 는 진행 중이 아니다 (contract.status_group).
        """
        started = self._clock()
        status = None
        while True:
            try:
                info = self.describe(stack_id)
            except Exception as error:
                if _aws_error(error)[0] not in THROTTLE_CODES:
                    raise
            else:
                if info is None:
                    return _gone(stack_id)
                status = info["status"]
                if contract.status_group(status) != "in_progress":
                    return info
                if on_poll is not None:
                    on_poll(info)
            if self._clock() - started >= timeout_s:
                raise CfnTimeout(stack_id, status, timeout_s)
            self._sleep(POLL_SECONDS)

    # ── 내부 ──
    def _update(self, stack_id: str, **arguments) -> dict:
        try:
            self._client.update_stack(StackName=stack_id, Capabilities=list(CAPABILITIES), **arguments)
        except Exception as error:
            code, message = _aws_error(error)
            if code == "ValidationError" and NO_UPDATES in message:
                return {"operation": "none", "stack_id": stack_id}
            raise
        return {"operation": "update", "stack_id": stack_id}

    @staticmethod
    def _pages(call, **arguments):
        token = None
        while True:
            page = call(**arguments, **({"NextToken": token} if token else {}))
            yield page
            token = page.get("NextToken")
            if not token:
                return
