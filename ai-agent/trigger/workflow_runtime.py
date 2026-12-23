"""임계치 충족 시 인시던트 워크플로를 시작하는 런타임 (콘솔 호스트 구성).

trigger/runtime.py 의 Runtime 은 AgentCore Runtime 을 직접 부른다. 콘솔이 배포하는 AI 스택은
AgentCore Harness 와 Step Functions 인시던트 워크플로이므로, 이 런타임은 워크플로의 T1 진입점
(ai-agent/workflow/ENTRYPOINTS.md 2절)으로 StartExecution 한 번만 보낸다. Bedrock 호출·조사·승인은
워크플로가 맡고, 트리거는 실행이 시작된 것을 확인하면 끝낸다(조사가 끝나기를 기다리지 않는다).

실패 분류 (Service.work 의 예외 계약을 그대로 쓴다)
  - PolicyBlockedError : 대상·권한·입력이 바뀌기 전까지 같은 결과가 되는 거부. 재시도하지 않는다.
  - PreDispatchError   : 일시 실패(스로틀·네트워크). 실행 이름이 job_id 로 고정이라, 요청이 실제로는
                         도달했더라도 재시도는 ExecutionAlreadyExists 가 되고 그것을 '시작됨'으로 본다.
"""
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .runtime import PolicyBlockedError, PreDispatchError, parse_server_id

log = logging.getLogger(__name__)

SOURCE = "t1"
REQUESTED_BY = "ai-threshold-trigger"
LAST_TRIGGER_FILE = "last-trigger.json"
LAST_NOTICE_FILE = "last-notice.json"
# 서버(대상)별 마지막 트리거. last-trigger.json 은 '가장 최근 1건'(호환용)이라 대상이 여럿이면 1건만 보였다.
LAST_TRIGGERS_FILE = "last-triggers.json"
MAX_TRACKED_TARGETS = 100
_SYMPTOM_MAX = 1200
_ARN_RE = re.compile(r"^arn:(aws[a-z-]*):states:([a-z0-9-]+):([0-9]{12}):stateMachine:([A-Za-z0-9_-]{1,80})$")
_REASON_TEXT = {"absolute": "절대 임계치 이상", "increase": "증가율 임계치 이상", "decrease": "감소율 임계치 이상"}
# 설정·권한이 바뀌기 전까지 다시 보내도 같은 결과가 되는 오류
_PERMANENT_CODES = {
    "AccessDeniedException", "AccessDenied", "UnauthorizedOperation", "StateMachineDoesNotExist",
    "StateMachineDeleting", "InvalidArn", "InvalidExecutionInput", "InvalidName", "ValidationException",
    "KmsAccessDeniedException", "KmsInvalidStateException",
}


def _iso(ts):
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    return f"{value:.4g}"


def build_symptom(target, summary):
    """어떤 지표가 어떤 임계치를 넘었는지 한국어 한 문단으로. 값은 수집 구간 통계에서만 가져온다."""
    rules = {m["id"]: m.get("rule") or {} for m in target.get("metrics") or []}
    stats = summary.get("stats") or {}
    parts = []
    for metric_id, reason in sorted((summary.get("reasons") or {}).items()):
        stat = stats.get("rule:" + metric_id) or {}
        rule = rules.get(metric_id, {})
        why = []
        for kind in reason.get("types") or []:
            threshold = {"absolute": rule.get("absolute"), "increase": rule.get("increase_percent"),
                         "decrease": rule.get("decrease_percent")}.get(kind)
            unit = "%" if kind in ("increase", "decrease") else ""
            why.append(f"{_REASON_TEXT.get(kind, kind)}({_num(threshold)}{unit})")
        parts.append(f"{metric_id}: 최근값 {_num(stat.get('last'))}, 구간 최대 {_num(stat.get('max'))}, "
                     f"최소 {_num(stat.get('min'))} — {', '.join(why) or '판정 사유 미상'}, "
                     f"충족 {reason.get('count', 0)}회")
    head = f"임계치 자동 분석: {target['db_identifier']}"
    if not parts:
        body = "정해진 심층 분석 시간대의 정기 분석 요청(임계치 충족 지표 없음)"
    else:
        body = "; ".join(parts)
    window = ""
    if summary.get("start") is not None and summary.get("end") is not None:
        window = f" · 수집 구간 {_iso(summary['start'])} ~ {_iso(summary['end'])}"
    return (f"{head} — {body}{window}")[:_SYMPTOM_MAX]


def _write_json(path, payload):
    path = Path(path)
    # 작업 스레드가 여럿이라 고정 임시 이름(.new)을 쓰면 서로 덮어쓰거나 replace 가 실패한다. 호출마다 고유 이름을 쓴다.
    handle, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".new", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, default=str))
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


class WorkflowRuntime:
    def __init__(self, state_machine_arn=None, region=None, topic_arn=None, state_dir=None,
                 sfn=None, sns=None, clock=time.time):
        self.state_machine_arn = state_machine_arn or os.environ.get("INCIDENT_STATE_MACHINE_ARN", "")
        match = _ARN_RE.fullmatch(self.state_machine_arn)
        if not match:
            raise ValueError("INCIDENT_STATE_MACHINE_ARN must be a Step Functions state machine ARN")
        self.partition, self.region, self.account, self.machine_name = match.groups()
        if region and region != self.region:
            raise ValueError("AWS_REGION does not match the incident state machine region")
        self.topic = topic_arn if topic_arn is not None else os.environ.get("REPORT_TOPIC_ARN", "")
        self.state_dir = Path(state_dir or os.environ.get("TRIGGER_STATE_DIR", "/state"))
        self.clock = clock
        self._sfn, self._sns = sfn, sns
        self._record_lock = threading.Lock()

    # 클라이언트는 처음 쓸 때 만든다. 알림 주제가 없으면 SNS 클라이언트를 만들지 않는다.
    def _client(self, name):
        import boto3
        from botocore.config import Config
        return boto3.client(name, region_name=self.region,
                            config=Config(retries={"total_max_attempts": 2}, connect_timeout=5, read_timeout=20))

    @property
    def sfn(self):
        if self._sfn is None:
            self._sfn = self._client("stepfunctions")
        return self._sfn

    @property
    def sns(self):
        if self._sns is None:
            self._sns = self._client("sns")
        return self._sns

    def execution_input(self, target, summary):
        """워크플로 T1 진입점 입력 (ENTRYPOINTS.md 2절). 계약에 없는 키는 넣지 않는다."""
        sid = parse_server_id(target["server_id"])
        if not sid["account"] or not sid["region"] or not sid["identifier"]:
            raise PolicyBlockedError(f"TARGET_UNRESOLVED: server_id must be account/region/identifier: {target['server_id']}")
        if sid["identifier"] != target["db_identifier"]:
            raise PolicyBlockedError(
                f"TARGET_MISMATCH: server_id identifier={sid['identifier']} != db_identifier={target['db_identifier']}")
        if (sid["account"], sid["region"]) != (self.account, self.region):
            raise PolicyBlockedError(
                "TARGET_MISMATCH: server_id account/region differ from the incident workflow's account/region")
        reasons = summary.get("reasons") or {}
        seen = [r.get("last") for r in reasons.values() if isinstance(r.get("last"), (int, float))]
        anchor = max(seen) if seen else summary.get("end")
        span = max(1, int(round(float(summary.get("end", 0)) - float(summary.get("start", 0)))))
        payload = {"server_id": target["server_id"], "db_identifier": target["db_identifier"],
                   "collection_interval": str(span), "mode": "report_only",
                   "symptom": build_symptom(target, summary), "source": SOURCE, "requested_by": REQUESTED_BY}
        if anchor is not None:
            payload["incident_time"] = _iso(anchor)
        return payload

    def analyze(self, target, summary):
        try:
            payload = self.execution_input(target, summary)
            name = "t1-" + hashlib.sha256(str(summary["job_id"]).encode()).hexdigest()[:40]
            body = json.dumps(payload, ensure_ascii=False)
        except PolicyBlockedError as exc:
            self._record(target, summary, error=str(exc))
            raise
        except Exception as exc:
            self._record(target, summary, error=f"입력 구성 실패: {exc}")
            raise PreDispatchError(str(exc)) from exc
        try:
            response = self.sfn.start_execution(stateMachineArn=self.state_machine_arn, name=name, input=body)
            execution_arn = response["executionArn"]
        except Exception as exc:
            code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")
            if code == "ExecutionAlreadyExists":
                # 같은 job 을 다시 보낸 것이다(앞선 요청이 도달했다). 이름으로 실행 ARN 을 만든다.
                execution_arn = (f"arn:{self.partition}:states:{self.region}:{self.account}:"
                                 f"execution:{self.machine_name}:{name}")
            elif code in _PERMANENT_CODES:
                self._record(target, summary, error=f"워크플로 시작 거부({code})")
                raise PolicyBlockedError(f"WORKFLOW_START_REJECTED: {code}: {str(exc)[:300]}") from exc
            else:
                self._record(target, summary, error=f"워크플로 시작 실패({code or type(exc).__name__}), 다시 시도합니다")
                raise PreDispatchError(f"StartExecution failed ({code or type(exc).__name__}): {str(exc)[:300]}") from exc
        self._record(target, summary, execution_arn=execution_arn, symptom=payload["symptom"])
        log.info("Incident workflow started for %s: %s", target["server_id"], execution_arn)
        # 조사 결과는 워크플로(인시던트 Journal)에 남는다. 트리거는 '시작됨'만 기록하고, 통지할
        # finding 이 없는 정상 리포트 형태로 돌려준다(Service.work 가 요약·변경 통지를 만들지 않는다).
        return {"job_id": summary["job_id"], "mode": "workflow", "execution_arn": execution_arn,
                "state_machine": self.machine_name, "symptom": payload["symptom"], "input": payload,
                "interval": summary, "findings": [], "effective_findings": [],
                "review_outcome": {"status": "dispatched", "needs_action": None, "unsettled": False,
                                   "cross_reviewed": False},
                "fingerprint": hashlib.sha256(f"workflow-dispatch:{target['server_id']}".encode()).hexdigest()}

    def _record(self, target, summary, execution_arn=None, symptom=None, error=None):
        """중앙 화면의 '마지막 트리거' 표시용. 실패해도 분석 흐름을 막지 않는다."""
        try:
            reasons = summary.get("reasons") or {}
            entry = {
                "at": _iso(self.clock()), "server_id": target.get("server_id"),
                "db_identifier": target.get("db_identifier"),
                "metrics": [{"id": k, "types": v.get("types") or []} for k, v in sorted(reasons.items())],
                "execution_arn": execution_arn, "symptom": symptom, "error": error}
            with self._record_lock:
                _write_json(self.state_dir / LAST_TRIGGER_FILE, entry)
                path = self.state_dir / LAST_TRIGGERS_FILE
                try:
                    table = json.loads(path.read_text(encoding="utf-8"))
                    table = table if isinstance(table, dict) else {}
                except (OSError, ValueError):
                    table = {}
                table[str(entry["server_id"])] = entry
                if len(table) > MAX_TRACKED_TARGETS:   # 오래된 것부터 버린다(상태 파일 크기 상한)
                    for key in sorted(table, key=lambda k: str(table[k].get("at")))[:len(table) - MAX_TRACKED_TARGETS]:
                        del table[key]
                _write_json(path, table)
        except Exception:
            log.exception("Could not record the last trigger")

    def notify(self, notice):
        try:
            _write_json(self.state_dir / LAST_NOTICE_FILE, {
                "at": _iso(self.clock()), "kind": notice.get("kind"), "server_id": notice.get("server_id"),
                "message": str(notice.get("message") or "")[:600],
                "metric": notice.get("metric"), "value": notice.get("value")})
        except Exception:
            log.exception("Could not record the last notice")
        log.warning("notice %s %s: %s", notice.get("kind"), notice.get("server_id"),
                    str(notice.get("message") or notice.get("metric") or "")[:400])
        if not self.topic:
            return None   # 알림 주제가 없으면 기록·로그만 남긴다(전송 실패로 다루지 않는다)
        body = json.dumps(notice, ensure_ascii=False, default=str)
        if len(body.encode("utf-8")) > 240000:
            body = json.dumps({"kind": notice["kind"], "server_id": notice["server_id"],
                               "message": "Notice exceeds SNS payload limit; full record retained in the trigger state directory.",
                               "job_id": notice.get("job_id")}, ensure_ascii=False)
        return self.sns.publish(TopicArn=self.topic,
                                Subject=f"[AI DBOps][{notice['kind']}] {notice['server_id']}"[:100], Message=body)
