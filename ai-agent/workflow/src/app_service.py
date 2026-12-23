"""
애플리케이션 서비스 대상(kind=app_service, engine=application)의 워크플로 로직.

공유 단계 모듈(intake·context)은 대상이 app_service 일 때만 이 모듈을 불러 쓴다 (함수 안에서 import).
DB 대상 경로는 이 모듈을 불러오지 않는다.

  resolve         : targets.json 항목 → 조사 대상의 고정 필드와 도구 인자(tool_args). AWS 조회 없음
  app_window      : 조사 시간창을 anchor - 10분부터로 좁힌다 (기준선은 그 직전 60분)
  check_ctx       : Health Check 치환 값 {SVC, ENV}  (checks.APPLICATION 의 CloudWatch 차원)
  collect_context : 컨텍스트 단계. 선언된 의존 관계 + 알람 + 과거 조사. 새 AWS API 를 쓰지 않는다

대상 목록은 빌드가 workflow/app_services.json 과 APP_SIGNALS_ENVIRONMENT 로 만든다 (build.app_targets).
"""

import json
import time
from datetime import timedelta

from window import BASELINE_MINUTES, fmt, parse_ts

KIND = "app_service"
# 조사 구간 시작 = 증상 시각 - 10분. 기본 30분이면 직전 시나리오(콘솔 쿨다운 15분)의 장애가 같은 창에 들어온다.
APP_PRE_MINUTES = 10
PAST_DAYS = 30          # context.PAST_DAYS 와 같은 값 (_past_incidents 가 보는 기간)
WINDOW_NOTE = f"application window: anchor-{APP_PRE_MINUTES}m"
TOPOLOGY_NOTE = "declared in app_services.json, not measured; confirm with a tool before citing"
CHANGE_GAP = {"area": "application change events",
              "reason": "not collected by the workflow; use appsignals___list_change_events"}


def resolve(spec: dict) -> dict:
    """targets.json 항목 → live 필드 (intake 가 target 에 합친다). 실제 리소스를 조회하지 않는다."""
    service, environment = spec["service"], spec["environment"]
    key_attributes = {"Type": "Service", "Name": service, "Environment": environment}
    return {
        "service": service, "environment": environment, "namespace": spec.get("namespace", ""),
        "depends_on": list(spec.get("depends_on") or []), "stores": list(spec.get("stores") or []),
        "role": "service", "status": "n/a",
        # 도구 호출에 그대로 붙여 넣는 값. service_targets 는 audit_* 도구가 받는 JSON 문자열이다
        "tool_args": {
            "service_name": service, "environment": environment,
            "service_key_attributes": key_attributes,
            "service_targets": json.dumps([{"Type": "service", "Data": {"Service": key_attributes}}],
                                          ensure_ascii=False, separators=(",", ":")),
        },
    }


def app_window(window: dict) -> dict:
    """window.build_window 결과 → 애플리케이션 조사 창. anchor·end 는 그대로 두고 시작과 기준선만 다시 계산한다."""
    anchor, end = parse_ts(window.get("anchor")), parse_ts(window.get("end"))
    if anchor is None or end is None:
        return window
    start = anchor - timedelta(minutes=APP_PRE_MINUTES)
    base_start = start - timedelta(minutes=BASELINE_MINUTES)
    note = "; ".join(n for n in (window.get("note") or "", WINDOW_NOTE) if n)
    return {**window, "start": fmt(start), "baseline_start": fmt(base_start), "baseline_end": fmt(start),
            "minutes": int((end - start).total_seconds() // 60), "note": note}


def check_ctx(target: dict) -> dict:
    """Health Check 치환 값. checks.APPLICATION 의 dims 가 {ENV}, {SVC} 를 쓴다."""
    return {"SVC": target["service"], "ENV": target["environment"]}


def collect_context(event: dict, alarms_fn, past_fn) -> dict:
    """컨텍스트 단계 (context.collect 가 application 대상일 때 넘긴다).

    alarms_fn = context._alarms(members, gaps), past_fn = context._past_incidents(target_id, incident_id, gaps).
    의존 관계는 app_services.json 에 적힌 선언일 뿐 측정값이 아니다. 변경 이벤트는 워크플로가 수집하지 않는다.
    """
    from common import journal_put, s3_put_json, step_log  # noqa: PLC0415  (AWS 클라이언트 생성은 호출 시점에만)

    started = time.time()
    incident_id, t = event["incident_id"], event["target"]
    gaps: list[dict] = [dict(CHANGE_GAP)]
    ctx = {
        "topology": {"kind": KIND, "service": t.get("service"), "environment": t.get("environment"),
                     "declared_dependencies": list(t.get("depends_on") or []),
                     "declared_stores": list(t.get("stores") or []),
                     "note": TOPOLOGY_NOTE},
        "runtime_clients": [],
        "recent_changes": [],
        "alarms": alarms_fn([t.get("service")], gaps),
        "past_incidents": past_fn(t["target_id"], incident_id, gaps),
        "gaps": gaps,
        "window": {"changes_hours": 0, "past_days": PAST_DAYS},
    }
    ref = s3_put_json(f"journal/{incident_id}/context.json", ctx)
    journal_put(incident_id, "CONTEXT", {**ctx, "raw_ref": ref})
    step_log(incident_id, "context", started, changes=0, alarms=len(ctx["alarms"]), past=len(ctx["past_incidents"]))
    return {"context": ctx}
