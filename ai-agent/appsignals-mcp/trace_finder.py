"""
보조 도구 find_traces 의 본체 — X-Ray GetTraceSummaries 로 trace id 를 찾는다 (읽기 전용).

상위 서버 0.2.1 에는 trace id 를 찾는 도구가 없다. get_xray_trace 는 id 를 받아야 하고
search_transaction_spans 는 Transaction Search 가 켜져 있어야 한다. 계정 설정을 바꾸지 않고
"어느 trace 를 볼지"를 정할 수 있게 요약만 돌려준다. 상세는 get_xray_trace 로 본다.

결과 JSON 의 키 순서는 계약이다 (RESULT_KEY_ORDER). 워크플로의 검증 세션은 이 결과의 앞부분
(미리보기 1,200자)만 넘겨받으므로, 훑은 trace 전체를 요약한 response_time_s 와 root_cause_summary 를
traces 보다 앞에 두고 root_cause_summary 가 그 미리보기 안에서 끝나게 길이를 맞춘다.

제어 요청 제외 (exclusion, operation_filter.OperationExclusion): 서비스의 제어 API(장애 주입 스위치 등)로 간 요청의
trace 는 조사 근거가 아니다. X-Ray 로 보내는 필터식에 제외 조건을 덧붙이고, 돌아온 요약도 한 건씩 다시 걸러
건수·응답 시간·root_cause_summary·traces 어디에도 들어가지 않게 한다. 결과의 filter_expression 에는 덧붙인 조건을
적지 않는다 (제외 경로의 이름이 결과를 읽는 모델에게 가지 않게 한다).

표준 라이브러리만 사용한다. X-Ray 클라이언트는 호출자가 넘긴다 (시험에서는 가짜 객체).
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

MAX_RESULTS = 30                 # 한 번에 돌려주는 요약 수 상한
DEFAULT_RESULTS = 20
DEFAULT_WINDOW = timedelta(minutes=30)
MAX_WINDOW = timedelta(hours=24)  # GetTraceSummaries 의 API 상한 ("Time range cannot be longer than 24 hours")
SCAN_LIMIT = 500                 # 순위를 매기려고 모으는 요약 수 상한
MAX_PAGES = 60                   # 빈 페이지 + NextToken 이 이어지는 API 라 페이지 수도 묶는다
SCAN_SECONDS = 25.0
DEFAULT_LIMIT_CHARS = 12000

# 결과 키 순서 (계약). environment, omitted_for_size 는 해당할 때만 들어간다. filter_expression 은 안의
# 큰따옴표가 미리보기에서 두 번 이스케이프되어 길어지므로 맨 끝에 둔다. 값은 호출 인자에서 만든 식이다
# (서버가 덧붙이는 제어 요청 제외 조건은 여기에 적지 않는다)
RESULT_KEY_ORDER = ("service_name", "environment", "window_utc", "matched_traces_scanned", "scan_complete",
                    "matched_counts", "response_time_s", "root_cause_summary", "returned", "traces",
                    "omitted_for_size", "order", "note", "filter_expression")
ROOT_CAUSE_KINDS = (("fault", "FaultRootCauses"), ("error", "ErrorRootCauses"), ("slow", "ResponseTimeRootCauses"))
SUMMARY_GROUPS = 3               # root_cause_summary 항목 수 상한
SUMMARY_TEXT_CHARS = 80          # root_cause_summary 의 path, exception 길이 상한
SUMMARY_TEXT_FLOOR = 24          # 미리보기에 맞추려고 더 줄일 때의 하한
# Harness hook 은 도구 결과를 {"status", "toolUseId", "content": [{"text": <결과>}]} 로 감싼 JSON 을 저장하고
# (결과 안의 따옴표는 이스케이프된다) 검증 세션은 그 앞 1,200자를 받는다. 감싼 부분의 앞머리가 91자다.
PREVIEW_PREFIX_CHARS = len('{"status": "success", "toolUseId": "tooluse_' + "x" * 22 + '", "content": [{"text": "')
PREVIEW_SUMMARY_END = 1100       # 미리보기에서 root_cause_summary 의 닫는 대괄호가 있어야 하는 위치 상한

# FilterExpression 의 큰따옴표 문자열 안에 그대로 넣으므로 따옴표·역슬래시·제어문자를 허용하지 않는다
_SAFE_VALUE = re.compile(r"[A-Za-z0-9 _.:/@#=+\-]{1,255}")
_DATETIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M")


class InvalidArgument(ValueError):
    """호출 인자가 잘못됨. tool_message 는 모델이 읽고 고칠 수 있는 설명이다."""

    def __init__(self, message: str):
        super().__init__(message)
        self.tool_message = f"Invalid argument: {message}"


def _safe(label: str, value: Any, *, required: bool) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise InvalidArgument(f"{label} is required")
        return ""
    if not isinstance(value, str) or not _SAFE_VALUE.fullmatch(value.strip()):
        raise InvalidArgument(f"{label} may only contain letters, digits, space and _ . : / @ # = + - (max 255)")
    return value.strip()


def is_safe_value(value: Any) -> bool:
    """X-Ray 필터식의 큰따옴표 문자열 안에 그대로 넣어도 되는 값인지 (서비스 이름, 환경 값)."""
    return isinstance(value, str) and _SAFE_VALUE.fullmatch(value) is not None


def parse_time(label: str, value: Any) -> datetime | None:
    """ISO 8601, 'YYYY-MM-DD HH:MM:SS'(UTC), unix 초 → aware datetime (UTC). 빈 값은 None.

    해석하지 못하면 InvalidArgument. 상위 도구처럼 조용히 기본 구간으로 바꾸지 않는다.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise InvalidArgument(f"{label} must be ISO-8601, 'YYYY-MM-DD HH:MM:SS' (UTC) or unix seconds")
    if isinstance(value, (int, float)):
        text = repr(value)
    else:
        text = str(value).strip()
    if re.fullmatch(r"\d{9,11}(\.\d+)?", text):
        return datetime.fromtimestamp(float(text), tz=timezone.utc)
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(iso, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        raise InvalidArgument(f"{label} must be ISO-8601, 'YYYY-MM-DD HH:MM:SS' (UTC) or unix seconds, "
                              f"got {text[:40]!r}") from None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def resolve_window(start_time: Any, end_time: Any, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    end = parse_time("end_time", end_time) or now
    start = parse_time("start_time", start_time) or end - DEFAULT_WINDOW
    if end <= start:
        raise InvalidArgument("end_time must be greater than start_time")
    if end - start > MAX_WINDOW:
        raise InvalidArgument("the time window cannot be longer than 24 hours (X-Ray limit); narrow it")
    return start, end


def _number(label: str, value: Any, *, integer: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise InvalidArgument(f"{label} must be a number")
    if integer and int(value) != value:
        raise InvalidArgument(f"{label} must be an integer")
    return value


def build_filter_expression(service_name: str, environment: str = "", *, has_fault: bool = False,
                            has_error: bool = False, min_response_time_seconds: float = 0) -> str:
    """X-Ray filter expression. 상태·지연 조건은 그 서비스 노드 자체의 값으로 건다 (service(...) {...})."""
    conditions = []
    status = [word for word, wanted in (("fault", has_fault), ("error", has_error)) if wanted]
    if status:
        conditions.append(status[0] if len(status) == 1 else "(" + " OR ".join(status) + ")")
    # 고정 소수점으로 쓴다. X-Ray 필터식은 지수 표기를 받지 않는다 ('1e-05' → InvalidRequestException,
    # 2026-11-17 런타임에서 확인). 1마이크로초 미만은 0 이 되어 조건을 붙이지 않는다
    seconds = f"{min_response_time_seconds:.6f}".rstrip("0").rstrip(".")
    if min_response_time_seconds > 0 and seconds != "0":
        conditions.append(f"responsetime >= {seconds}")
    expression = f'service("{service_name}")'
    if conditions:
        expression += " { " + " AND ".join(conditions) + " }"
    if environment:
        # Application Signals 계측(ADOT)이 붙이는 annotation. 계측되지 않은 서비스의 trace 에는 없다.
        expression += f' AND annotation[aws.local.environment] = "{environment}"'
    return expression


def _annotation(summary: dict, key: str) -> list[str]:
    values = []
    for item in (summary.get("Annotations") or {}).get(key) or []:
        value = (item.get("AnnotationValue") or {}).get("StringValue")
        if value and value not in values:
            values.append(value)
    return values


def _root_cause(causes: list | None, scrub: Callable[[str], str] | None = None) -> dict | None:
    """Fault/Error/ResponseTime RootCauses 의 첫 항목을 {service, path, exception} 으로 요약한다.

    서비스가 하나면 그 서비스의 EntityPath 그대로다 (path 는 이름을 ' > ' 로 이은 것, exception 은 가장 깊은
    엔터티의 것). 한 원인에 서비스가 여러 개면 나열된 순서대로 경로를 잇고(이웃한 같은 이름은 한 번만),
    service 는 마지막 서비스, exception 은 가장 뒤에서 찾은 것을 쓴다.
    scrub 이 있으면 path 와 exception 을 자르기 전에 적용한다 (식별자를 가린 뒤의 글로 길이를 맞추려고).
    """
    clean = scrub or (lambda text: text)
    for cause in causes or []:
        services = [s for s in cause.get("Services") or [] if isinstance(s, dict)]
        if not services:
            continue
        names: list[str] = []
        exception, has_path = "", False
        for service in services:
            entities = service.get("EntityPath") or []
            has_path = has_path or bool(entities)
            for name in [str(e.get("Name")) for e in entities] or [str(service.get("Name"))]:
                if not names or names[-1] != name:
                    names.append(name)
            for entity in entities:
                for exc in entity.get("Exceptions") or []:
                    text = ": ".join(str(x) for x in (exc.get("Name"), exc.get("Message")) if x)
                    if text:
                        exception = text
                        break
        out: dict[str, Any] = {"service": services[-1].get("Name")}
        if has_path or len(services) > 1:
            out["path"] = clean(" > ".join(names))[:300]
        if exception:
            out["exception"] = clean(exception)[:300]
        return out
    return None


def _keep_head(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _keep_tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "..." + text[-(limit - 3):]


def response_time_stats(summaries: list[dict]) -> dict:
    """훑은 trace 전체의 응답 시간(초) p50 / p95 / max (nearest-rank). trace 가 없으면 모두 null."""
    values = sorted(float(s["ResponseTime"]) for s in summaries
                    if isinstance(s.get("ResponseTime"), (int, float)) and not isinstance(s.get("ResponseTime"), bool))
    if not values:
        return {"p50": None, "p95": None, "max": None}

    def rank(q: float) -> float:
        return round(values[max(0, math.ceil(q * len(values)) - 1)], 3)
    return {"p50": rank(0.50), "p95": rank(0.95), "max": round(values[-1], 3)}


def root_cause_summary(summaries: list[dict], limit: int = SUMMARY_GROUPS,
                       scrub: Callable[[str], str] | None = None) -> list[dict]:
    """훑은 trace 전체를 (kind, service, path, exception) 으로 묶어 trace 수가 많은 순으로 limit 개.

    kind: fault(5xx) | error(4xx) | slow(응답 시간). 한 trace 가 여러 kind 에 들어갈 수 있다. path 는 뒤쪽(원인에
    가까운 쪽), exception 은 앞쪽을 남겨 각각 SUMMARY_TEXT_CHARS 자로 자른다. 항목마다 키 다섯 개가 항상 있다.
    """
    groups: dict[tuple[str, str, str, str], int] = {}
    for summary in summaries:
        for kind, field in ROOT_CAUSE_KINDS:
            cause = _root_cause(summary.get(field), scrub)
            if not cause:
                continue
            key = (kind, _keep_head(str(cause.get("service") or ""), SUMMARY_TEXT_CHARS),
                   _keep_tail(str(cause.get("path") or ""), SUMMARY_TEXT_CHARS),
                   _keep_head(str(cause.get("exception") or ""), SUMMARY_TEXT_CHARS))
            groups[key] = groups.get(key, 0) + 1
    order = {kind: index for index, (kind, _) in enumerate(ROOT_CAUSE_KINDS)}
    ranked = sorted(groups.items(), key=lambda item: (-item[1], order[item[0][0]], item[0][1:]))
    return [{"kind": key[0], "service": key[1], "path": key[2], "exception": key[3], "traces": count}
            for key, count in ranked[:limit]]


def summary_end_in_preview(text: str) -> int | None:
    """find_traces 결과 text 를 hook 이 저장하는 모양으로 감쌌을 때 root_cause_summary 의 닫는 대괄호 위치.

    결과에 root_cause_summary 가 없으면 None. 시험과 배포 후 점검이 같은 계산을 쓴다.
    """
    start = text.find('"root_cause_summary":[')
    if start < 0:
        return None
    depth, in_string, escaped = 0, False, False
    for index in range(start + len('"root_cause_summary":'), len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return PREVIEW_PREFIX_CHARS + len(json.dumps(text[: index + 1], ensure_ascii=False)) - 3
    return None


def _fit_summary(head: dict) -> None:
    """root_cause_summary 가 미리보기(PREVIEW_SUMMARY_END) 안에서 끝날 때까지 가장 긴 path/exception 을 줄인다.

    head 는 결과의 앞부분(service_name … root_cause_summary)이다. SUMMARY_TEXT_FLOOR 아래로는 줄이지 않는다.
    서버가 error 키를 client_error 로 바꿔 내보내는 경우(tool_policy.RENAME_ERROR_KEYS)에도 넘지 않도록
    matched_counts 의 error 키와 kind 가 error 인 항목마다 그만큼 여유를 둔다.
    """
    entries = head["root_cause_summary"]
    limit = PREVIEW_SUMMARY_END - len("client_") * (1 + sum(1 for entry in entries if entry["kind"] == "error"))
    originals = {(index, field): entry[field] for index, entry in enumerate(entries)
                 for field in ("path", "exception")}
    limits = {key: len(text) for key, text in originals.items()}
    while limits:
        end = summary_end_in_preview(_dump(head))
        if end is None or end <= limit:
            return
        size, (index, field) = max((size, key) for key, size in limits.items())
        if size <= SUMMARY_TEXT_FLOOR:
            return
        limits[(index, field)] = max(SUMMARY_TEXT_FLOOR, size - min(8, end - limit))
        cut = _keep_tail if field == "path" else _keep_head
        entries[index][field] = cut(originals[(index, field)], limits[(index, field)])


def compact_summary(summary: dict, scrub: Callable[[str], str] | None = None) -> dict:
    """TraceSummary 한 건을 조사에 필요한 필드만 남긴 작은 dict 로."""
    started = summary.get("StartTime")
    if isinstance(started, datetime):
        started = started.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict[str, Any] = {
        "trace_id": summary.get("Id"),
        "start_time": started,
        "response_time_s": summary.get("ResponseTime"),
        "duration_s": summary.get("Duration"),
        "fault": bool(summary.get("HasFault")),
        "error": bool(summary.get("HasError")),
        "throttle": bool(summary.get("HasThrottle")),
    }
    if summary.get("IsPartial"):
        out["partial"] = True
    http = summary.get("Http") or {}
    url = http.get("HttpURL") or ""
    request = {k: v for k, v in (("method", http.get("HttpMethod")), ("status", http.get("HttpStatus")),
                                 ("url", (scrub(url) if scrub else url)[:200])) if v}
    if request:
        out["http"] = request
    entry = (summary.get("EntryPoint") or {}).get("Name")
    if entry:
        out["entry_point"] = entry
    operations = _annotation(summary, "aws.local.operation")
    if operations:
        out["operations"] = [op[:120] for op in operations[:4]]
    services = []
    for sid in summary.get("ServiceIds") or []:
        label = f"{sid.get('Name')} ({sid.get('Type')})" if sid.get("Type") else str(sid.get("Name"))
        if sid.get("Type") != "client" and label not in services:
            services.append(label[:120])
    if services:
        out["services"] = services[:8]
    for key, field in (("fault_root_cause", "FaultRootCauses"), ("error_root_cause", "ErrorRootCauses"),
                       ("slow_root_cause", "ResponseTimeRootCauses")):
        cause = _root_cause(summary.get(field), scrub)
        if cause:
            out[key] = cause
    return out


def is_excluded_summary(summary: Any, exclusion: Any) -> bool:
    """TraceSummary 한 건이 제어 요청의 trace 인가.

    요약 전체(진입 URL, 오퍼레이션 annotation, 원인 경로의 구간 이름 …)를 글로 만들어 제외 경로가 하나라도 있으면
    제어 요청으로 본다. 업무 요청은 제어 API 를 부르지 않으므로 일부만 걸치는 trace 를 따로 가리지 않는다.
    """
    return bool(exclusion) and exclusion.matches(_dump(summary))


def _rank(summary: dict) -> tuple:
    """조사에 쓸모 있는 순서: fault → error → throttle → 응답 시간이 긴 것."""
    return (not summary.get("HasFault"), not summary.get("HasError"), not summary.get("HasThrottle"),
            -(summary.get("ResponseTime") or 0), str(summary.get("Id")))


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def find_traces(xray: Any, *, service_name: Any, environment: Any = "", start_time: Any = "", end_time: Any = "",
                has_fault: Any = False, has_error: Any = False, min_response_time_seconds: Any = 0,
                max_results: Any = DEFAULT_RESULTS, limit_chars: int = DEFAULT_LIMIT_CHARS,
                now: datetime | None = None, clock=time.monotonic,
                scrub: Callable[[str], str] | None = None, exclusion: Any = None) -> str:
    """service_name 을 지나는 trace 요약을 찾아 JSON 텍스트로 돌려준다. 인자 오류는 InvalidArgument.

    scrub: root cause 의 path / exception 을 자르기 전에 적용할 함수 (서버는 tool_policy.redact 를 넘긴다).
    exclusion: 제어 요청 제외 규칙 (filter_clauses(), matches(text) 를 가진 객체). 없으면 아무것도 빼지 않는다.
    """
    service = _safe("service_name", service_name, required=True)
    env = _safe("environment", environment, required=False)
    for label, flag in (("has_fault", has_fault), ("has_error", has_error)):
        if not isinstance(flag, bool):
            raise InvalidArgument(f"{label} must be true or false")
    min_rt = _number("min_response_time_seconds", min_response_time_seconds, integer=False)
    if not 0 <= min_rt <= 900:
        raise InvalidArgument("min_response_time_seconds must be between 0 and 900")
    wanted = int(_number("max_results", max_results, integer=True))
    if not 1 <= wanted <= MAX_RESULTS:
        raise InvalidArgument(f"max_results must be between 1 and {MAX_RESULTS}")
    start, end = resolve_window(start_time, end_time, now)
    expression = build_filter_expression(service, env, has_fault=has_fault, has_error=has_error,
                                         min_response_time_seconds=min_rt)
    # 제외 조건은 환경 조건이 있을 때만 덧붙인다: 그때 걸리는 trace 는 모두 계측된 것이라 오퍼레이션 annotation 을
    # 갖는다 (annotation 이 없는 trace 에 != 조건이 어떻게 적용되는지는 문서에 없다)
    sent = " AND ".join([expression, *exclusion.filter_clauses()]) if exclusion and env else expression

    summaries: list[dict] = []
    token, pages, complete, deadline = None, 0, False, clock() + SCAN_SECONDS
    while True:
        request = {"StartTime": start, "EndTime": end, "Sampling": False, "FilterExpression": sent}
        if token:
            request["NextToken"] = token
        response = xray.get_trace_summaries(**request)
        pages += 1
        # 필터식이 놓친 제어 요청(라우트 변수가 붙은 오퍼레이션 등)은 여기서 뺀다. 아래의 모든 집계는 남은 것만 본다
        summaries.extend(summary for summary in response.get("TraceSummaries") or []
                         if not is_excluded_summary(summary, exclusion))
        token = response.get("NextToken")
        if not token:
            complete = True
            break
        if len(summaries) >= SCAN_LIMIT or pages >= MAX_PAGES or clock() >= deadline:
            break

    chosen = [compact_summary(s, scrub) for s in sorted(summaries, key=_rank)[:wanted]]
    # 키 순서는 RESULT_KEY_ORDER. 앞부분(head)은 훑은 trace 전체의 요약이다
    head: dict[str, Any] = {"service_name": service}
    if env:
        head["environment"] = env
    head.update({
        "window_utc": {"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "matched_traces_scanned": len(summaries),
        "scan_complete": complete,
        "matched_counts": {"fault": sum(1 for s in summaries if s.get("HasFault")),
                           "error": sum(1 for s in summaries if s.get("HasError")),
                           "throttle": sum(1 for s in summaries if s.get("HasThrottle"))},
        "response_time_s": response_time_stats(summaries),
        "root_cause_summary": root_cause_summary(summaries, scrub=scrub),
    })
    _fit_summary(head)
    note = ("Only traces that X-Ray stored (sampled) are listed; this is not a request count. "
            "root_cause_summary groups all scanned traces; traces[] lists the top ones. "
            "Pass trace_id values to get_xray_trace (max 5 per call) for segment details.")
    if not complete:
        note += " The scan stopped early; narrow the time window for a complete scan."
    if not summaries:
        note += (" No trace matched: check the exact service name with list_monitored_services, "
                 "widen the window, or drop the filters.")

    def assemble(omitted: int) -> dict[str, Any]:
        result = {**head, "returned": len(chosen), "traces": chosen}
        if omitted:
            result["omitted_for_size"] = omitted
        result.update({"order": "fault, error, throttle first, then longest response time", "note": note,
                       "filter_expression": expression})
        return result

    # 상한을 넘으면 JSON 이 깨지지 않게 뒤쪽(덜 중요한) 요약부터 뺀다
    omitted = 0
    while len(_dump(assemble(omitted))) > limit_chars and chosen:
        chosen.pop()
        omitted += 1
    return _dump(assemble(omitted))
