"""삭제 후보 감지 → 계정/리전 재확인 → 수집·복구 제외 → 전용 자원 정리.

이 모듈이 전 과정의 유일한 결정 지점이다. 설계상 양보하지 않는 것들:

* **증거 없이 지우지 않는다.** AWS 가 서로 다른 두 실행에서 구조적 NotFound 를 보고하고
  그 사이에 유예시간이 지나야만 정리가 시작된다. ``unknown`` 은 증거가 아니라 리셋이다.
* **기본값은 보고 전용이다.** ``DBOPS_RETIREMENT_ENABLED=true`` + ``--apply`` + 실제 공유
  리스가 모두 있어야 쓰기가 일어난다. 하나라도 없으면 계획만 출력한다.
* **공유 자원은 지우지 않는다.** 보호 이름, 다른 워크로드가 참조하는 객체, 복제그룹 공용
  Secret, 양성 결속 증명이 없는 객체는 모두 보존되고 '정리 완료' 로 보고되지 않는다.
* **리스는 파괴적 호출 직전마다 재확인한다.** 여유(margin)는 '남은 전체 작업' 이 아니라
  '다음 한 단계의 최악 소요' 로 계산한다(전체로 잡으면 기본값에서도 늘 거부된다).
"""
from __future__ import annotations

import calendar
import time

from . import identity as ident
from . import locks as locks_mod
from . import marker as marker_mod
from . import target as target_mod
from .config import require_write_coordination
from .errors import ApiError, PreconditionFailed, RetirementError, exit_code

SCHEMA_VERSION = ident.SCHEMA_VERSION

# Service 를 먼저 지워 Endpoints 기반 발견에서 대상을 떨어뜨리고, PDB 를 치워 축소를 막지
# 않게 한 뒤 Deployment 를 Foreground 로 지운다. Pod 주석(prometheus.io/scrape)이 살아 있는
# 템플릿에서는 Pod 가 전부 사라진 뒤에야 수집이 멈추므로, 그 확인 전에는 완료라고 말하지 않는다.
# ConfigMap/Secret 은 그것을 읽던 Pod 가 사라진 다음에만 지운다.
DELETE_ORDER = ("services", "poddisruptionbudgets", "deployments", "configmaps", "secrets")

DECISION_PLANNED = "planned"
DECISION_APPLIED = "applied"
DECISION_REFUSED = "refused"
DECISION_SKIPPED = "skipped"
DECISION_BLOCKED = "blocked"

ACTION_DELETE = "delete"
ACTION_PRESERVE = "preserve"

OUTCOME_PLANNED = "planned"
OUTCOME_DELETED = "deleted"
OUTCOME_ALREADY_ABSENT = "already_absent"
OUTCOME_PRESERVED = "preserved"
OUTCOME_FAILED = "failed"
OUTCOME_REPLACED = "replaced"
OUTCOME_DELETING = "deleting"
OUTCOME_DEFERRED = "deferred"

RFC3339 = "%Y-%m-%dT%H:%M:%SZ"


def rfc3339(epoch: float) -> str:
    return time.strftime(RFC3339, time.gmtime(int(epoch)))


def parse_rfc3339(text: str) -> int:
    """RFC3339 UTC 전용. ``fromisoformat`` 은 3.7 에서 'Z' 를 읽지 못해 쓰지 않는다."""
    if not ident.RFC3339_RE.fullmatch(str(text or "")):
        raise RetirementError("invalid_marker", "a timestamp is not RFC3339 UTC: " + repr(text))
    return calendar.timegm(time.strptime(text, RFC3339))


def step_margin_seconds(kube, config) -> int:
    """다음 **한 단계**(삭제 1건 + 부재확인 + marker 기록)의 최악 소요 상한."""
    timeout = int(getattr(kube, "_timeout", 60) or 60)
    retries = max(1, int(getattr(kube, "delete_retries", config.delete_retries)))
    backoff = 0.0
    delay = 1.0
    for _ in range(retries - 1):
        backoff += delay
        delay *= float(getattr(kube, "_backoff", 2.0) or 2.0)
    return int(retries * timeout + backoff + 2 * timeout + 5)


class Controller(object):
    """kubectl/aws 호출은 전부 주입된 어댑터를 통해서만 한다(테스트가 실제 호출 없이 전 경로를 돈다)."""

    def __init__(self, kube, probe, config, *, lease=None, clock=time.time, run_id: str = ""):
        self.kube = kube
        self.probe = probe
        self.config = config
        self.lease = lease
        self.clock = clock
        self.run_id = run_id or ("run-" + str(int(clock())))
        self.namespace = config.namespace

    # ---------------------------------------------------------------- 공통 유틸
    @property
    def owner(self) -> str:
        return str(self.config.operator) + "/" + self.run_id

    def _base(self, command: str, deployment: str, apply_requested: bool) -> dict:
        return {"schema_version": SCHEMA_VERSION, "command": command,
                "namespace": self.namespace, "deployment": deployment,
                "source": "", "state": ident.STATE_ACTIVE,
                "apply": bool(apply_requested), "enabled": bool(self.config.enabled),
                "decision": DECISION_PLANNED, "reason": "", "detail": "",
                "exit_code": exit_code(""), "identity": {}, "probe": {}, "resources": [],
                "marker": None, "lock": None, "collection_removed": False, "notes": []}

    @staticmethod
    def _finish(result: dict, decision: str, reason: str, detail: str = "") -> dict:
        result["decision"] = decision
        result["reason"] = reason
        if detail:
            result["detail"] = detail
        result["exit_code"] = exit_code(reason) if reason else (
            0 if decision in (DECISION_APPLIED, DECISION_PLANNED) else 2)
        return result

    def _writes_allowed(self, result: dict):
        """쓰기 가능 여부. (허용, 사유) — 사유가 있으면 호출자가 그대로 보고하고 멈춘다."""
        if not self.config.enabled:
            return False, "disabled"
        if not result["apply"]:
            return False, "report_only"
        return True, ""

    # ---------------------------------------------------------------- 읽기
    def read_marker(self, deployment: str):
        """marker 읽기. 깨끗한 부재만 None 이고, 읽기/해석 실패는 전부 예외다(fail closed)."""
        name = ident.marker_name(self.namespace, deployment)
        obj = self.kube.get("configmaps", name, self.namespace)
        if obj is None:
            return None
        return marker_mod.parse(obj)

    def _get_deployment(self, deployment: str):
        return self.kube.get("deployments", deployment, self.namespace)

    def _context(self, deployment: str) -> dict:
        """후보 계산에 필요한 주변 객체. 목록이 잘리면 ApiError 로 올라간다(부분 목록 금지).

        ``workloads`` 는 Deployment 만이 아니라 pod 스펙을 가진 모든 워크로드다. 한 종류라도
        읽지 못하면 ``exclusive_proof`` 가 False 가 되고, 그때는 배타성을 증명할 수 없으므로
        참조형 자원(Secret/ConfigMap)을 **지우지 않는다**.
        """
        workloads = self.kube.list_workloads(self.namespace)
        return {"deployments": self.kube.list_deployments(self.namespace),
                "services": self.kube.list_services(self.namespace),
                "pdbs": self.kube.list_pod_disruption_budgets(self.namespace),
                "workloads": workloads["items"],
                "exclusive_proof": bool(workloads["complete"]),
                "workload_errors": list(workloads["errors"])}

    def candidates(self, deployment_obj: dict, resolved: dict, context: dict) -> list:
        """후보 + 각 후보의 action/사유. 여기서 보존 판정을 모두 끝낸다."""
        deployment = resolved["deployment"]
        pod_labels = resolved["pod_labels"]
        others = self._other_workloads(context["workloads"], deployment,
                                       resolved["deployment_uid"])
        rows = []
        seen = set()
        raw = target_mod.dedicated_candidates(deployment_obj, services=context["services"],
                                              pdbs=context["pdbs"])
        for entry in raw:
            key = (entry["kind"], entry["name"])
            if not entry["name"] or key in seen:
                continue
            seen.add(key)
            rows.append(self._judge(entry, resolved=resolved, pod_labels=pod_labels,
                                    others=others, context=context))
        order = dict((kind, index) for index, kind in enumerate(DELETE_ORDER))
        rows.sort(key=lambda row: (order.get(row["kind"], 99), row["name"]))
        return rows

    @staticmethod
    def _other_workloads(workloads: list, deployment: str, deployment_uid: str) -> list:
        """'다른 워크로드' 집합. 자기 소유 ReplicaSet/Pod 만 ownerReferences **UID 사슬**로 제외한다.

        이름 접두사로 제외하면 ``<deployment>-something`` 이라는 이름을 가진 **남의** Pod 이
        같은 Secret 을 참조해도 공유 판정에서 빠진다. ownerReferences 가 없는 객체는 소유를
        증명할 수 없으므로 보수적으로 '다른 워크로드' 로 남긴다(= 참조 자원을 보존한다).
        """
        def owner_uids(obj):
            meta = obj.get("metadata") or {}
            return set(str(ref.get("uid") or "") for ref in (meta.get("ownerReferences") or [])
                       if ref.get("uid"))

        owned = set()
        if ident.UID_RE.fullmatch(str(deployment_uid or "")):
            owned.add(str(deployment_uid))
        for _ in range(2):  # Deployment -> ReplicaSet -> Pod (사슬 깊이는 둘이면 충분하다)
            for obj in workloads:
                uid = str((obj.get("metadata") or {}).get("uid") or "")
                if uid and owner_uids(obj) & owned:
                    owned.add(uid)
        others = []
        for obj in workloads:
            meta = obj.get("metadata") or {}
            kind = str(meta.get("dbops_workload_kind") or "deployments")
            uid = str(meta.get("uid") or "")
            name = str(meta.get("name") or "")
            if kind == "deployments" and name == deployment:
                continue
            if uid and uid in owned:
                continue
            others.append(obj)
        return others

    def _judge(self, entry: dict, *, resolved: dict, pod_labels: dict, others: list,
               context: dict) -> dict:
        kind, name = entry["kind"], entry["name"]
        row = {"kind": kind, "name": name, "evidence": entry.get("evidence", ""),
               "action": ACTION_DELETE, "outcome": OUTCOME_PLANNED, "detail": "", "uid": "",
               "resource_version": ""}
        protected = ident.protected_reason(name)
        if protected:
            row["action"] = ACTION_PRESERVE
            row["detail"] = protected
            return row
        if kind not in ident.DELETABLE_KINDS:
            row["action"] = ACTION_PRESERVE
            row["detail"] = "kind " + repr(kind) + " is not deletable by this engine"
            return row
        if not context.get("exclusive_proof", False) \
                and not (kind == "deployments" and name == resolved["deployment"]):
            # Service/PDB 의 '공유' 판정도 같은 워크로드 목록에서 나온다 → 목록이 불완전하면
            # 참조형(Secret/ConfigMap)뿐 아니라 셀렉터형(Service/PDB)도 배타성을 증명할 수 없다.
            # 대상 Deployment 자신만 예외다(그것이 바로 은퇴 대상이다).
            row["action"] = ACTION_PRESERVE
            row["detail"] = ("exclusivity is unprovable: some workload listings could not be read ("
                             + "; ".join(context.get("workload_errors") or ["unknown"])
                             + "), so a shared reference or selector cannot be ruled out")
            return row
        live = self.kube.get(kind, name, self.namespace)
        if live is None:
            row["action"] = ACTION_PRESERVE
            row["outcome"] = OUTCOME_ALREADY_ABSENT
            row["detail"] = "the object is already absent"
            return row
        meta = live.get("metadata") or {}
        row["uid"] = str(meta.get("uid") or "")
        row["resource_version"] = str(meta.get("resourceVersion") or "")
        shared = target_mod.shared_reason(live)
        if shared:
            row["action"] = ACTION_PRESERVE
            row["detail"] = shared
            return row
        by_reference = target_mod.shared_by_reference(
            kind, name, deployment=resolved["deployment"], other_workloads=others,
            selector_objects=(context["services"] if kind == "services" else context["pdbs"]),
            pod_label_values=pod_labels)
        if by_reference:
            row["action"] = ACTION_PRESERVE
            row["detail"] = by_reference
            return row
        binding = target_mod.binding_failure(
            live, deployment=resolved["deployment"], pod_label_values=pod_labels,
            db_identity=resolved["db_identity"], account_id=resolved["account_id"],
            region=resolved["region"])
        if binding:
            row["action"] = ACTION_PRESERVE
            row["detail"] = "ownership is not provable: " + binding
            return row
        if not ident.UID_RE.fullmatch(row["uid"]) or not row["resource_version"].isdigit():
            row["action"] = ACTION_PRESERVE
            row["detail"] = "the live object has no readable uid/resourceVersion; a precondition delete is impossible"
        return row

    # ---------------------------------------------------------------- 평가(판정)
    def evaluate(self, deployment: str, *, apply: bool = False) -> dict:
        """읽기 전용 판정. 아무것도 쓰지 않는다 — gate/sweep/retire 가 모두 이걸 먼저 쓴다."""
        result = self._base("evaluate", deployment, apply)
        try:
            existing = self.read_marker(deployment)
        except RetirementError as error:
            result["marker"] = None
            return self._finish(result, DECISION_BLOCKED, "marker_unreadable",
                                "the retirement marker exists but cannot be trusted: "
                                + str(error.detail or error.code)
                                + "; no automatic action is taken on this target")
        result["marker"] = marker_mod.summary(existing)
        if existing is not None:
            result["state"] = existing["state"]
            result["source"] = existing["source"]
        deployment_obj = self._get_deployment(deployment)
        if deployment_obj is None:
            result["notes"].append("the Deployment is absent")
            if existing is None:
                return self._finish(result, DECISION_SKIPPED, "target_absent",
                                    "there is no such exporter Deployment and no marker")
            return self._finish(result, DECISION_PLANNED, "",
                                "the Deployment is already gone; an interrupted retirement can be "
                                "finalised from the marker")
        resolved = target_mod.resolve(deployment_obj, namespace=self.namespace)
        result["identity"] = self._identity_view(resolved)
        result["source"] = (ident.SOURCE_MANUAL if resolved["classification"] == target_mod.CLASS_MANUAL
                            else ident.SOURCE_AWS)
        if existing is not None and existing["deployment_uid"] != resolved["deployment_uid"]:
            return self._finish(result, DECISION_REFUSED, "uid_mismatch",
                                "the live Deployment is a different object (uid "
                                + resolved["deployment_uid"] + ") than the one the marker retired ("
                                + existing["deployment_uid"] + "); a human must reconcile this")
        if resolved["blocked"]:
            return self._finish(result, DECISION_BLOCKED, resolved["block_reason"],
                                resolved["block_detail"])
        return self._finish(result, DECISION_PLANNED, "",
                            "identity is provable; AWS existence can be probed")

    def _identity_view(self, resolved: dict) -> dict:
        return {"classification": resolved["classification"],
                "identity_source": resolved["identity_source"],
                "account_id": resolved["account_id"], "region": resolved["region"],
                "engine": resolved["engine"], "db_identity": resolved["db_identity"],
                "resource_kind": resolved["resource_kind"],
                "deployment_uid": resolved["deployment_uid"],
                "adoptable": resolved["adoptable"]}

    # ---------------------------------------------------------------- AWS 증거
    def _aws_verdict(self, resolved: dict) -> dict:
        verdict = self.probe.account_region_verdict(label_account=resolved["account_id"],
                                                    label_region=resolved["region"])
        if not verdict.get("ok"):
            return {"ok": False, "reason": verdict.get("reason") or "account_region_mismatch",
                    "detail": verdict.get("detail") or "", "verdict": verdict, "probe": {}}
        probe = self.probe.probe(engine=resolved["engine"], db_identity=resolved["db_identity"],
                                 region=resolved["region"],
                                 resource_kind=resolved["resource_kind"])
        return {"ok": True, "reason": "", "detail": probe.get("detail") or "",
                "verdict": verdict, "probe": probe}

    # ---------------------------------------------------------------- 은퇴
    def retire(self, deployment: str, *, reason: str = "", apply: bool = False,
               delete: bool = True, requested_by: str = "") -> dict:
        """예외를 결과 dict 로 바꾸는 유일한 경계. 호출자는 try/except 를 쓰지 않는다."""
        result = self._base("retire" if delete else "mark-retired", deployment, apply)
        try:
            return self._retire(deployment, result, reason=reason, apply=apply, delete=delete,
                                requested_by=requested_by)
        except RetirementError as error:
            return self._from_error(result, error)

    def _from_error(self, result: dict, error: RetirementError) -> dict:
        code = getattr(error, "code", "api_error") or "api_error"
        detail = getattr(error, "detail", "") or str(error)
        decision = DECISION_BLOCKED if exit_code(code) == 6 else DECISION_REFUSED
        return self._finish(result, decision, code, detail)

    def _retire(self, deployment: str, result: dict, *, reason: str, apply: bool,
                delete: bool, requested_by: str) -> dict:
        """후보 1건의 전체 수명주기.

        단계가 두 개이고, **둘을 섞어 말하지 않는다**:

        1. *후보(candidate)* — NotFound 1회로 들어간다. Deployment 에 주석
           ``discovery.db-monitoring/notfound-since`` 만 남긴다. **marker 는 쓰지 않는다** →
           자가복구는 억제되지 않고, 수집도 그대로다. 확인은 1회뿐이며 2회를 주장하지 않는다.
           존재/판정불가로 바뀌면 이 주석만 지워지고 대상은 완전히 정상으로 돌아간다.
        2. *확정(confirmed)* — **다른 실행**의 NotFound 2회 + 유예 경과 뒤에만, 공유 리스를 잡고
           marker(state=retiring)를 쓴다. 이 순간이 수집·복구 제외의 시작이다. 이어서 전용 자원
           삭제, Pod 부재 확인, 그리고 모두 증명됐을 때만 state=retired 로 넘어간다.

        ``delete=False`` (mark-retired)는 1단계의 억제만 남기고 2단계를 하지 않는다 → 수집은
        계속된다. 그래도 증거 요건은 삭제와 동일하다(우회 경로를 만들지 않는다).
        """
        requested_by = requested_by or self.owner
        try:
            existing = self.read_marker(deployment)
        except RetirementError as error:
            return self._finish(result, DECISION_BLOCKED, "marker_unreadable",
                                str(error.detail or error.code))
        result["marker"] = marker_mod.summary(existing)
        if existing is not None:
            result["state"] = existing["state"]
            result["source"] = existing["source"]

        deployment_obj = self._get_deployment(deployment)
        if deployment_obj is None:
            return self._finalize_absent(result, deployment, existing, apply=apply)
        resolved = target_mod.resolve(deployment_obj, namespace=self.namespace)
        result["identity"] = self._identity_view(resolved)
        if existing is not None and existing["deployment_uid"] != resolved["deployment_uid"]:
            return self._finish(result, DECISION_REFUSED, "uid_mismatch",
                                "the marker retired a different object; refusing to act")
        if resolved["blocked"]:
            return self._finish(result, DECISION_BLOCKED, resolved["block_reason"],
                                resolved["block_detail"])
        result["source"] = ident.SOURCE_AWS
        if existing is not None and existing["state"] == ident.STATE_RETIRED:
            result["state"] = ident.STATE_RETIRED
            return self._finish(result, DECISION_SKIPPED, "already_retired",
                                "this target is already retired; `reactivate` is the only way back")

        evidence = self._aws_verdict(resolved)
        result["probe"] = {"verdict": evidence["verdict"], "result": evidence["probe"]}
        if not evidence["ok"]:
            # 계정/리전 판정 실패도 '없음' 의 증거가 아니다 → 과거 후보 표시를 지운다.
            return self._reset_candidate(result, deployment, existing,
                                         reason=evidence["reason"], detail=evidence["detail"],
                                         apply=apply)
        state = (evidence["probe"].get("state") or "unknown")
        if state != "notfound":
            return self._reset_candidate(
                result, deployment, existing,
                reason="target_exists" if state == "exists" else "probe_unknown",
                detail=evidence["detail"], apply=apply)

        now = int(self.clock())
        if existing is None:
            return self._candidate_phase(result, deployment_obj, resolved, reason=reason,
                                         requested_by=requested_by, apply=apply, now=now,
                                         delete=delete)
        # marker 가 이미 있다 = 2회 확인을 마치고 제외 단계에 들어간 대상이다. 이번 실행의
        # NotFound 는 그 판정을 재확인했을 뿐이므로, 중단된 정리를 이어서 끝낸다.
        if existing["state"] != ident.STATE_RETIRING:
            return self._finish(result, DECISION_REFUSED, "invalid_marker",
                                "unexpected marker state " + repr(existing["state"]))
        if not existing["probe_notfound_first_at"] or not existing["probe_notfound_second_at"]:
            return self._finish(result, DECISION_REFUSED, "invalid_marker",
                                "a marker is only ever written after two independent NotFound "
                                "observations; this one carries fewer and is not trusted")
        if not delete:
            result["collection_removed"] = False
            result["notes"].append(
                "suppression only: recovery/self-healing stops acting on this target, but the "
                "exporter Pods keep running and Prometheus keeps scraping them (the pod templates "
                "carry prometheus.io/scrape), so collection is NOT removed")
            return self._finish(result, DECISION_SKIPPED, "already_retired",
                                "the suppression marker already exists; cleanup needs retire")
        return self._run_cleanup(result, deployment, deployment_obj, resolved, existing,
                                 apply=apply)

    # ---------------------------------------------------------------- 리스
    def _lease_context(self, deployment: str):
        """파괴적/마커 쓰기 전 공유 리스 확보. 구성이 없으면 **아무것도 쓰지 않는다**."""
        require_write_coordination(self.config)
        if self.lease is None:
            raise RetirementError("coordination_unconfigured",
                                  "no shared lease adapter was supplied; writes are refused")
        margin = step_margin_seconds(self.kube, self.config)
        if margin >= self.config.lease_seconds:
            raise RetirementError(
                "coordination_unconfigured",
                "one worst-case step needs " + str(margin) + "s but the lease is only "
                + str(self.config.lease_seconds) + "s; raise DBOPS_RETIREMENT_LEASE_SECONDS or "
                "lower DBOPS_RETIREMENT_DELETE_RETRIES before any write is attempted")
        key = locks_mod.deployment_lock_key(self.namespace, deployment)
        info = self.lease.acquire(key, owner=self.owner,
                                  target_key=self.namespace + "/" + deployment,
                                  ttl_seconds=self.config.lease_seconds)
        info = dict(info)
        info["step_margin_seconds"] = margin
        return key, info, margin

    def _annotate_under_lease(self, deployment: str, *, resource_version: str,
                              annotations: dict) -> dict:
        """주석 변경도 쓰기다 → 같은 공유 리스 아래에서만 한다.

        후보 표시/해제가 리스 밖에서 일어나면 '모든 쓰기는 공유 리스 아래' 라는 계약이
        거짓이 되고, 자가복구/발견 작업과의 경쟁에서 서로 다른 세대를 덮어쓸 수 있다.
        """
        key, info, margin = self._lease_context(deployment)
        try:
            self._guard(key, margin)
            self.kube.annotate_cas("deployments", deployment, self.namespace,
                                   resource_version=resource_version, annotations=annotations)
            return info
        finally:
            self._release(key)

    def _guard(self, key: str, margin: int) -> None:
        self.lease.verify(key, owner=self.owner, margin_seconds=margin)

    def _release(self, key: str) -> None:
        try:
            self.lease.release(key, owner=self.owner)
        except RetirementError:
            # 반납 실패는 TTL 로 회수된다. 강제 삭제는 하지 않는다.
            pass

    # ---------------------------------------------------------------- 1단계: 후보
    def _candidate_phase(self, result: dict, deployment_obj: dict, resolved: dict, *,
                         reason: str, requested_by: str, apply: bool, now: int,
                         delete: bool) -> dict:
        """NotFound 1회 = **후보 표시만** 한다. marker 를 쓰지 않으므로 자가복구를 막지 않는다."""
        deployment = resolved["deployment"]
        since = str(resolved["annotations"].get(ident.ANNOTATION_NOTFOUND_SINCE) or "").strip()
        if since and not ident.RFC3339_RE.fullmatch(since):
            result["notes"].append("the existing notfound-since annotation " + repr(since)
                                   + " is not RFC3339 and is treated as absent")
            since = ""
        if not since:
            allowed, why = self._writes_allowed(result)
            stamp = rfc3339(now)
            result["notes"].append("candidate phase: this is the FIRST NotFound observation; "
                                   "recovery is NOT suppressed and nothing is deleted")
            if not allowed:
                return self._finish(result, DECISION_PLANNED if why == "report_only"
                                    else DECISION_SKIPPED, "grace_pending" if why == "report_only"
                                    else why,
                                    "the first NotFound would be recorded on the Deployment as "
                                    + ident.ANNOTATION_NOTFOUND_SINCE + "=" + stamp)
            result["lock"] = self._annotate_under_lease(
                deployment, resource_version=resolved["resource_version"],
                annotations={ident.ANNOTATION_NOTFOUND_SINCE: stamp})
            return self._finish(result, DECISION_APPLIED, "grace_pending",
                                "recorded the first NotFound at " + stamp + "; a second "
                                "independent observation after "
                                + str(self.config.grace_seconds) + "s of grace is required before "
                                "anything is excluded or deleted")
        waited = now - parse_rfc3339(since)
        if waited < self.config.grace_seconds:
            result["notes"].append("grace: " + str(max(0, waited)) + "s of "
                                   + str(self.config.grace_seconds) + "s elapsed since " + since)
            return self._finish(result, DECISION_SKIPPED, "grace_pending",
                                "the candidate is still inside its grace window")
        # 2단계: 다른 실행의 NotFound 2회 + 유예 경과. 여기서 처음으로 제외가 일어난다.
        allowed, why = self._writes_allowed(result)
        if not allowed:
            return self._finish(result, DECISION_PLANNED if why == "report_only"
                                else DECISION_SKIPPED, "" if why == "report_only" else why,
                                "two independent NotFound observations and the grace window are "
                                "satisfied; exclusion and cleanup would start now")
        return self._confirmed_phase(result, deployment_obj, resolved, first_at=since,
                                     second_at=rfc3339(now), reason=reason,
                                     requested_by=requested_by, apply=apply, delete=delete)

    def _reset_candidate(self, result: dict, deployment: str, existing, *, reason: str,
                         detail: str, apply: bool) -> dict:
        """AWS 증거가 '없음' 이 아니다 → 후보 표시를 **지운다**. tombstone 은 건드리지 않는다.

        존재(exists), 판정불가(unknown), 계정/리전 판정 실패를 모두 같게 처리한다. 불확정
        스캔이 지나간 뒤 과거의 첫 관측이 살아남으면, 유예만 지나도 삭제가 시작될 수 있다.
        """
        if existing is not None:
            # 이미 제외 단계에 들어간 대상을 자동으로 되살리지 않는다. 사람의 reactivate 만이
            # marker 를 지운다 — 자동 복귀 경로는 '지웠다가 되살리는' 왕복을 만든다.
            result["notes"].append("a retirement marker exists; it is NEVER removed automatically")
            return self._finish(result, DECISION_REFUSED, "partial_cleanup",
                                "AWS no longer reports NotFound for a target that is already "
                                "excluded (marker state " + existing["state"] + "): " + detail
                                + "; an operator must run reactivate after reviewing what was "
                                "already deleted")
        deployment_obj = self._get_deployment(deployment)
        annotations = ((deployment_obj or {}).get("metadata") or {}).get("annotations") or {}
        if not str(annotations.get(ident.ANNOTATION_NOTFOUND_SINCE) or "").strip():
            return self._finish(result, DECISION_SKIPPED, reason, detail)
        allowed, why = self._writes_allowed(result)
        if not allowed:
            result["notes"].append("the stale candidate annotation would be cleared")
            return self._finish(result, DECISION_PLANNED if why == "report_only"
                                else DECISION_SKIPPED, reason, detail)
        resource_version = str(((deployment_obj or {}).get("metadata") or {})
                               .get("resourceVersion") or "")
        result["lock"] = self._annotate_under_lease(
            deployment, resource_version=resource_version,
            annotations={ident.ANNOTATION_NOTFOUND_SINCE + "-": ""})
        result["notes"].append("cleared the candidate annotation; the target is fully normal again")
        return self._finish(result, DECISION_APPLIED, reason, detail)

    # ---------------------------------------------------------------- 중단된 정리 마무리
    def _pods_remaining(self, deployment: str, pod_labels: dict) -> list:
        """남아있는 Pod. 라벨 셀렉터와 **보수적인 이름 접두사**를 모두 본다.

        여기서의 과다 매칭은 '완료라고 말하지 않음' 쪽으로만 틀린다 → 안전한 방향이다.
        """
        names = []
        selector = ",".join(key + "=" + str(pod_labels[key]) for key in sorted(pod_labels)
                            if key != "pod-template-hash")
        if selector:
            for pod in self.kube.list_pods(self.namespace, selector):
                names.append(str((pod.get("metadata") or {}).get("name") or ""))
        workloads = self.kube.list_workloads(self.namespace)
        if not workloads["complete"]:
            names.append("<pod listing incomplete: " + "; ".join(workloads["errors"]) + ">")
        for obj in workloads["items"]:
            meta = obj.get("metadata") or {}
            if str(meta.get("dbops_workload_kind") or "") != "pods":
                continue
            name = str(meta.get("name") or "")
            if name.startswith(deployment + "-") and name not in names:
                names.append(name)
        return names

    def _finalize_absent(self, result, deployment, existing, *, apply):
        if existing is None:
            return self._finish(result, DECISION_SKIPPED, "target_absent", "no Deployment or marker")
        result["state"] = existing["state"]
        result["source"] = existing["source"]
        if existing["state"] == ident.STATE_RETIRED:
            return self.verify(deployment)
        inventory = existing.get("cleanup_inventory_object") or {}
        if not inventory:
            return self._finish(result, DECISION_REFUSED, "partial_cleanup",
                                "legacy marker has no resource inventory; residual resources require human review")
        resolved = dict(inventory["resolved"])
        evidence = self._aws_verdict(resolved)
        result["probe"] = evidence
        if not evidence["ok"] or evidence["probe"].get("state") != "notfound":
            return self._finish(result, DECISION_REFUSED, "partial_cleanup",
                                "fresh account/region-specific AWS absence is not confirmed; preserve residual resources")
        allowed, why = self._writes_allowed(result)
        if not allowed:
            result["resources"] = inventory["resources"]
            return self._finish(result, DECISION_PLANNED, why, "saved inventory would be revalidated before cleanup")
        key, info, margin = self._lease_context(deployment)
        result["lock"] = info
        try:
            fresh = self.read_marker(deployment)
            if fresh is None or fresh["state"] != ident.STATE_RETIRING or fresh["deployment_uid"] != resolved["deployment_uid"]:
                return self._finish(result, DECISION_REFUSED, "precondition_failed", "marker changed during lease acquisition")
            if self._get_deployment(deployment) is not None:
                return self._finish(result, DECISION_REFUSED, "replacement_present", "Deployment reappeared; preserve resources")
            return self._cleanup_locked(result, deployment, None, resolved, fresh, key, margin)
        finally:
            self._release(key)

    def _rebuild(self, fresh: dict, **changes) -> dict:
        fields = {"source": fresh["source"], "state": fresh["state"],
                  "namespace": fresh["namespace"], "deployment": fresh["deployment"],
                  "deployment_uid": fresh["deployment_uid"], "engine": fresh["engine"],
                  "db_identity": fresh["db_identity"], "requested_by": fresh["requested_by"],
                  "requested_at": fresh["requested_at"], "reason": fresh["reason"],
                  "coordination": fresh["coordination"], "target_id": fresh["target_id"],
                  "target_key": fresh["target_key"], "account_id": fresh["account_id"],
                  "region": fresh["region"],
                  "probe_notfound_first_at": fresh["probe_notfound_first_at"],
                  "probe_notfound_second_at": fresh["probe_notfound_second_at"],
                  "retired_at": fresh["retired_at"],
                  "deleted_resources": list(fresh["deleted_resources_list"]),
                  "delete_attempts": fresh["delete_attempts_int"],
                  "cleanup_inventory": fresh.get("cleanup_inventory_object") or {}}
        fields.update(changes)
        return marker_mod.build(**fields)

    # ---------------------------------------------------------------- 2단계: 제외 + 정리
    def _marker_view(self, name: str, uid: str, resource_version: str, data: dict):
        return marker_mod.summary(marker_mod.parse(
            {"metadata": {"name": name, "namespace": self.namespace, "uid": uid,
                          "resourceVersion": resource_version}, "data": data}))

    def _confirmed_phase(self, result: dict, deployment_obj: dict, resolved: dict, *,
                         first_at: str, second_at: str, reason: str, requested_by: str,
                         apply: bool, delete: bool) -> dict:
        deployment = resolved["deployment"]
        key, info, margin = self._lease_context(deployment)
        result["lock"] = info
        try:
            self._guard(key, margin)
            existing = self.read_marker(deployment)   # 락 안에서 다시 읽는다
            if existing is None:
                data = marker_mod.build(
                    source=ident.SOURCE_AWS, state=ident.STATE_RETIRING,
                    namespace=self.namespace, deployment=deployment,
                    deployment_uid=resolved["deployment_uid"], engine=resolved["engine"],
                    db_identity=resolved["db_identity"], requested_by=requested_by,
                    requested_at=rfc3339(int(self.clock())),
                    reason=reason or "the AWS resource reported NotFound twice",
                    coordination=self.config.coordination, target_id=deployment,
                    target_key=self.namespace + "/" + deployment,
                    account_id=resolved["account_id"], region=resolved["region"],
                    probe_notfound_first_at=first_at, probe_notfound_second_at=second_at)
                created = self.kube.create_configmap(marker_mod.manifest(data))
                existing = marker_mod.parse(created) if created else self.read_marker(deployment)
            else:
                result["notes"].append("a concurrent run had already created the marker")
            if existing is None:
                return self._finish(result, DECISION_REFUSED, "precondition_failed",
                                    "the marker could not be read back after creation")
            result["marker"] = marker_mod.summary(existing)
            result["state"] = existing["state"]
            if not delete:
                result["collection_removed"] = False
                result["notes"].append(
                    "suppression only: recovery stops acting on this target, but the Pods keep "
                    "running and Prometheus keeps scraping them")
                return self._finish(result, DECISION_APPLIED, "",
                                    "the target is excluded from recovery; nothing was deleted")
            return self._cleanup_locked(result, deployment, deployment_obj, resolved, existing,
                                        key, margin)
        finally:
            self._release(key)

    def _run_cleanup(self, result: dict, deployment: str, deployment_obj: dict, resolved: dict,
                     existing: dict, *, apply: bool) -> dict:
        """중단된 정리를 이어서 끝낸다(marker 가 이미 있는 경로)."""
        context_rows = None
        allowed, why = self._writes_allowed(result)
        if not allowed:
            context_rows = self.candidates(deployment_obj, resolved, self._context(deployment))
            result["resources"] = [self._row_view(row) for row in context_rows]
            return self._finish(result, DECISION_PLANNED if why == "report_only"
                                else DECISION_SKIPPED, "" if why == "report_only" else why,
                                "the listed dedicated resources would be deleted")
        key, info, margin = self._lease_context(deployment)
        result["lock"] = info
        try:
            self._guard(key, margin)
            fresh = self.read_marker(deployment)
            if fresh is None or fresh["state"] != ident.STATE_RETIRING:
                return self._finish(result, DECISION_REFUSED, "precondition_failed",
                                    "the marker changed after the lease was taken")
            if fresh["deployment_uid"] != resolved["deployment_uid"]:
                return self._finish(result, DECISION_REFUSED, "uid_mismatch",
                                    "the live Deployment is not the object the marker retired")
            return self._cleanup_locked(result, deployment, deployment_obj, resolved, fresh,
                                        key, margin)
        finally:
            self._release(key)

    @staticmethod
    def _row_view(row: dict) -> dict:
        return {"kind": row["kind"], "name": row["name"], "action": row["action"],
                "outcome": row["outcome"], "detail": row["detail"]}

    def _cleanup_locked(self, result: dict, deployment: str, deployment_obj: dict, resolved: dict,
                        existing: dict, key: str, margin: int) -> dict:
        """리스를 **들고 있는 상태**에서만 호출된다. 파괴적 호출 직전마다 리스를 재확인한다."""
        context = self._context(deployment)
        inventory = existing.get("cleanup_inventory_object") or {}
        if inventory:
            rows = self._inventory_rows(inventory, resolved, context)
        else:
            if deployment_obj is None:
                return self._finish(result, DECISION_REFUSED, "partial_cleanup", "missing cleanup inventory")
            rows = self.candidates(deployment_obj, resolved, context)
        deleted = list(existing["deleted_resources_list"])
        attempts = existing["delete_attempts_int"]
        if attempts >= 100:
            return self._finish(result, DECISION_REFUSED, "partial_cleanup", "100 resource deletion attempts reached; human review required")
        if deployment_obj is not None:
            self._guard(key, margin)
            patched = self.kube.annotate_cas("deployments", deployment, self.namespace,
                       resource_version=resolved["resource_version"],
                       annotations={ident.ANNOTATION_RETIRING: existing["marker_name"]})
            if not isinstance(patched, dict) or (patched.get("metadata") or {}).get("uid") != resolved["deployment_uid"]:
                return self._finish(result, DECISION_REFUSED, "uid_mismatch", "annotation response does not match original Deployment")
            for row in rows:
                if row["kind"] == "deployments" and row["name"] == deployment:
                    row["resource_version"] = str(patched["metadata"].get("resourceVersion") or "")
        if not inventory:
            inventory = {"version": 1,
                         "resolved": {k: resolved[k] for k in ("namespace", "deployment", "deployment_uid", "engine", "db_identity", "account_id", "region", "resource_kind", "pod_labels", "labels")},
                         "resources": rows}
            data = self._rebuild(existing, cleanup_inventory=inventory)
            self._guard(key, margin)
            saved = self.kube.patch_configmap_cas(self.namespace, existing["marker_name"],
                        resource_version=existing["resource_version"], uid=existing["uid"], values=data,
                        labels={ident.LABEL_STATE: ident.STATE_RETIRING})
            existing = marker_mod.parse(saved)
        # Persist inventory before the first deletion so restarts retain original resource UIDs.
        failures, replacements, pending, deferred = [], [], [], []
        dependency_kinds = ("configmaps", "secrets")
        stop_dependencies = ""
        for row in rows:
            if row["action"] != ACTION_DELETE:
                if row["outcome"] == OUTCOME_PLANNED:
                    row["outcome"] = OUTCOME_PRESERVED
                continue
            if row["kind"] in dependency_kinds:
                # ConfigMap/Secret 은 그것을 읽던 Pod 가 **전부 사라진 뒤에만** 지운다. 아직
                # Pod 가 있으면 살아있는 컨테이너의 마운트/환경변수를 깨뜨린다.
                if not stop_dependencies:
                    stop_dependencies = self._dependency_block(deployment, resolved)
                if stop_dependencies:
                    row["outcome"] = OUTCOME_DEFERRED
                    row["detail"] = ("deferred until the exporter Pods are gone: "
                                     + stop_dependencies)
                    deferred.append(row["kind"] + "/" + row["name"])
                    continue
            self._guard(key, margin)
            attempts += 1
            try:
                outcome = self.kube.delete_precondition(
                    row["kind"], row["name"], self.namespace, uid=row["uid"],
                    resource_version=(row["resource_version"] or None),
                    propagation="Foreground")
            except RetirementError as error:
                row["outcome"] = OUTCOME_FAILED
                row["detail"] = str(getattr(error, "detail", "") or error)
                failures.append(row["kind"] + "/" + row["name"])
                continue
            try:
                confirm = self.kube.confirm_absent(row["kind"], row["name"], self.namespace,
                                                   uid=row["uid"])
            except RetirementError as error:
                # 확인 호출이 실패했다고 진행 상황을 버리지 않는다. 이 자원은 '확인 불가' 로
                # 남기고 나머지 행과 marker 기록을 계속한다(다음 실행이 확인한다).
                row["outcome"] = OUTCOME_FAILED
                row["detail"] = ("the delete was accepted but absence could not be confirmed: "
                                 + str(getattr(error, "detail", "") or error))
                failures.append(row["kind"] + "/" + row["name"])
                continue
            if confirm["replacement_present"]:
                row["outcome"] = OUTCOME_REPLACED
                row["detail"] = ("a different object with the same name now exists (uid "
                                 + confirm["live_uid"] + "); cleanup is NOT complete")
                replacements.append(row["kind"] + "/" + row["name"])
            elif confirm["absent"]:
                row["outcome"] = OUTCOME_DELETED if outcome == "deleted" else OUTCOME_ALREADY_ABSENT
                entry = {"kind": row["kind"], "name": row["name"]}
                if entry not in deleted:
                    deleted.append(entry)
            else:
                row["outcome"] = OUTCOME_DELETING
                row["detail"] = ("the apiserver accepted the Foreground delete but the object is "
                                 "still finalising; the next run confirms it")
                pending.append(row["kind"] + "/" + row["name"])
        result["resources"] = [self._row_view(row) for row in rows]
        remaining = self._pods_remaining(deployment, resolved["pod_labels"])
        if remaining:
            result["notes"].append("Pods still present: " + ", ".join(remaining[:10]))
        live_deployment = self.kube.get("deployments", deployment, self.namespace)
        # 수집 제거의 증거는 '삭제 호출이 성공했다' 가 아니라 **대상 Pod 가 하나도 없다** 는
        # 것이다(템플릿이 Pod 주석으로 수집되므로 Service 삭제만으로는 멈추지 않는다).
        collection_removed = (live_deployment is None and not remaining)
        residual = [row["kind"] + "/" + row["name"] for row in rows
                    if row["action"] == ACTION_PRESERVE
                    and row["outcome"] in (OUTCOME_PRESERVED, OUTCOME_DEFERRED, OUTCOME_REPLACED)]
        cleanup_complete = (not failures and not replacements and not pending and not deferred
                            and not residual)
        if residual:
            result["notes"].append("dedicated candidates deliberately preserved (NOT deleted): "
                                   + ", ".join(residual[:10]))
        complete = cleanup_complete and collection_removed
        self._guard(key, margin)
        fresh = self.read_marker(deployment)
        if fresh is None:
            return self._finish(result, DECISION_REFUSED, "precondition_failed",
                                "the marker disappeared mid-cleanup; a human must reconcile")
        state = ident.STATE_RETIRED if complete else ident.STATE_RETIRING
        data = self._rebuild(fresh, state=state, deleted_resources=deleted,
                             delete_attempts=attempts,
                             retired_at=rfc3339(int(self.clock())) if complete
                             else fresh["retired_at"])
        self.kube.patch_configmap_cas(self.namespace, fresh["marker_name"],
                                      resource_version=fresh["resource_version"],
                                      uid=fresh["uid"], values=data,
                                      labels={ident.LABEL_STATE: state})
        result["marker"] = self._marker_view(fresh["marker_name"], fresh["uid"],
                                             fresh["resource_version"], data)
        result["state"] = state
        result["collection_removed"] = collection_removed
        result["cleanup_complete"] = complete
        if complete:
            return self._finish(result, DECISION_APPLIED, "",
                                "every dedicated resource this engine may delete is gone, the "
                                "Deployment is absent and no Pod of this target remains, so "
                                "collection is removed and the marker is retired")
        return self._finish(
            result,
            DECISION_REFUSED if (replacements or failures) else DECISION_SKIPPED,
            "replacement_present" if replacements else
            "delete_failed" if failures else "collection_unconfirmed",
            "the marker stays retiring: replaced=" + str(replacements) + " failed="
            + str(failures) + " finalising=" + str(pending) + " deferred=" + str(deferred)
            + " preserved=" + str(residual) + " pods=" + str(len(remaining))
            + " collection_removed=" + str(collection_removed))

    def _inventory_rows(self, inventory, resolved, context):
        others = self._other_workloads(context["workloads"], resolved["deployment"], resolved["deployment_uid"])
        rows=[]
        for saved in inventory["resources"]:
            entry={"kind":saved["kind"], "name":saved["name"], "evidence":"persisted pre-delete inventory"}
            if saved["action"] == ACTION_PRESERVE:
                row=dict(saved)
                if row.get("outcome") == OUTCOME_ALREADY_ABSENT:
                    if self.kube.get(saved["kind"], saved["name"], self.namespace) is not None:
                        row.update(outcome=OUTCOME_REPLACED, detail="previously absent candidate now exists; preserve replacement")
                else:
                    row["outcome"]=OUTCOME_PRESERVED
                rows.append(row)
                continue
            live=self.kube.get(saved["kind"], saved["name"], self.namespace)
            if live is not None and str((live.get("metadata") or {}).get("uid") or "") != saved["uid"]:
                row=dict(saved, action=ACTION_PRESERVE, outcome=OUTCOME_REPLACED, detail="original resource UID was replaced; never delete replacement")
                rows.append(row)
                continue
            row=self._judge(entry,resolved=resolved,pod_labels=resolved["pod_labels"],others=others,context=context)
            # _judge reads again: a replacement may appear between the two reads.
            # Keep the original persisted UID as authority, never the new generation's UID.
            if row["action"] == ACTION_DELETE and row["uid"] != saved["uid"]:
                row.update(action=ACTION_PRESERVE, outcome=OUTCOME_REPLACED,
                           detail="resource changed generation during revalidation; preserve replacement")
            rows.append(row)
        order={kind:index for index,kind in enumerate(DELETE_ORDER)}
        return sorted(rows,key=lambda row:(order[row["kind"]],row["name"]))

    def _dependency_block(self, deployment: str, resolved: dict) -> str:
        """ConfigMap/Secret 삭제를 막는 사유. 빈 문자열이면 의존 자원을 지워도 안전하다."""
        if self.kube.get("deployments", deployment, self.namespace) is not None:
            return "the exporter Deployment still exists"
        remaining = self._pods_remaining(deployment, resolved["pod_labels"])
        if remaining:
            return str(len(remaining)) + " Pod(s) of this target still exist"
        return ""

    # ---------------------------------------------------------------- 되살리기 / 확인 / 입양
    def reactivate(self, deployment: str, *, reason: str = "", apply: bool = False,
                   requested_by: str = "") -> dict:
        """marker 를 지우는 **유일한** 경로. 자동 호출자는 없다 — 사람이 명시적으로 부른다."""
        result = self._base("reactivate", deployment, apply)
        try:
            existing = self.read_marker(deployment)
        except RetirementError as error:
            return self._from_error(result, error)
        result["marker"] = marker_mod.summary(existing)
        if existing is None:
            return self._finish(result, DECISION_SKIPPED, "nothing_to_do",
                                "there is no retirement marker for this target")
        result["state"] = existing["state"]
        result["source"] = existing["source"]
        if existing["deleted_resources_list"]:
            result["notes"].append(
                "WARNING: this retirement already deleted " + str(existing["deleted_resources_list"])
                + "; removing the marker does NOT recreate them - discovery must redeploy the "
                "exporter after the marker is gone")
        allowed, why = self._writes_allowed(result)
        if not allowed:
            return self._finish(result, DECISION_PLANNED if why == "report_only"
                                else DECISION_SKIPPED, "" if why == "report_only" else why,
                                "the marker would be deleted and the target would become eligible "
                                "for discovery again")
        try:
            key, info, margin = self._lease_context(deployment)
        except RetirementError as error:
            return self._from_error(result, error)
        result["lock"] = info
        try:
            self._guard(key, margin)
            fresh = self.read_marker(deployment)
            if fresh is None:
                return self._finish(result, DECISION_SKIPPED, "nothing_to_do",
                                    "the marker vanished before we could delete it")
            if not ident.UID_RE.fullmatch(fresh["uid"]):
                return self._finish(result, DECISION_REFUSED, "precondition_failed",
                                    "the marker has no readable uid")
            self._guard(key, margin)
            self.kube.delete_precondition("configmaps", fresh["marker_name"], self.namespace,
                                          uid=fresh["uid"], resource_version=fresh["resource_version"], propagation="Background")
            confirm=self.kube.confirm_absent("configmaps",fresh["marker_name"],self.namespace,uid=fresh["uid"])
            if not confirm["absent"] or confirm["replacement_present"]:
                return self._finish(result, DECISION_REFUSED, "precondition_failed", "marker deletion not confirmed; target remains suppressed")
            result["resources"].append({"kind": "configmaps", "name": fresh["marker_name"],
                                        "action": ACTION_DELETE, "outcome": OUTCOME_DELETED,
                                        "detail": "retirement marker removed by an operator"})
            deployment_obj = self._get_deployment(deployment)
            if deployment_obj is not None:
                resource_version = str(((deployment_obj.get("metadata") or {})
                                        .get("resourceVersion")) or "")
                self._guard(key, margin)
                self.kube.annotate_cas(
                    "deployments", deployment, self.namespace,
                    resource_version=resource_version,
                    annotations={ident.ANNOTATION_RETIRING + "-": "",
                                 ident.ANNOTATION_NOTFOUND_SINCE + "-": ""})
                result["notes"].append("cleared the retiring and candidate annotations")
            result["state"] = ident.STATE_ACTIVE
            result["marker"] = None
            return self._finish(result, DECISION_APPLIED, "",
                                "the target is eligible again; reason: " + (reason or "operator request"))
        except RetirementError as error:
            return self._from_error(result, error)
        finally:
            self._release(key)

    def verify(self, deployment: str) -> dict:
        """읽기 전용 사후 확인. 아무것도 쓰지 않는다."""
        result = self._base("verify", deployment, False)
        try:
            existing = self.read_marker(deployment)
        except RetirementError as error:
            return self._from_error(result, error)
        result["marker"] = marker_mod.summary(existing)
        if existing is None:
            return self._finish(result, DECISION_SKIPPED, "nothing_to_do",
                                "there is no marker to verify")
        result["state"] = existing["state"]
        result["source"] = existing["source"]
        unexpected = []
        try:
            inventory = existing.get("cleanup_inventory_object") or {}
            entries = inventory.get("resources", existing["deleted_resources_list"])
            for entry in entries:
                live = self.kube.get(entry["kind"], entry["name"], self.namespace)
                present = live is not None
                result["resources"].append(
                    {"kind": entry["kind"], "name": entry["name"], "action": ACTION_PRESERVE,
                     "outcome": OUTCOME_REPLACED if present else OUTCOME_DELETED,
                     "detail": "recreated after the retirement" if present
                               else "still absent, as recorded"})
                if present:
                    unexpected.append(entry["kind"] + "/" + entry["name"])
            deployment_obj = self._get_deployment(deployment)
            pod_labels = target_mod.pod_labels(deployment_obj) if deployment_obj else ((existing.get("cleanup_inventory_object") or {}).get("resolved") or {}).get("pod_labels", {})
            remaining = self._pods_remaining(deployment, pod_labels)
        except RetirementError as error:
            return self._from_error(result, error)
        if deployment_obj is not None:
            result["notes"].append("the Deployment exists again (uid "
                                   + str((deployment_obj.get("metadata") or {}).get("uid") or "")
                                   + ")")
        if remaining:
            result["notes"].append("Pods still present: " + ", ".join(remaining[:10]))
        result["collection_removed"] = (not remaining and deployment_obj is None
                                        and existing["state"] == ident.STATE_RETIRED)
        if unexpected or remaining or deployment_obj is not None:
            return self._finish(result, DECISION_REFUSED, "collection_unconfirmed",
                                "the retirement is not holding: recreated=" + str(unexpected)
                                + " pods=" + str(len(remaining)))
        if existing["state"] != ident.STATE_RETIRED:
            return self._finish(result, DECISION_REFUSED, "partial_cleanup", "collection is stopped but dedicated resource cleanup is still incomplete")
        return self._finish(result, DECISION_PLANNED, "",
                            "the retirement is intact and collection is removed")

    def adopt(self, deployment: str, *, account_id: str, region: str, db_identity: str,
              engine: str, resource_kind: str = "", apply: bool = False,
              operator: str = "") -> dict:
        """정체성만 기록한다(주석). 아무것도 지우지 않고, 은퇴를 시작하지도 않는다."""
        result = self._base("adopt", deployment, apply)
        deployment_obj = self._get_deployment(deployment)
        if deployment_obj is None:
            return self._finish(result, DECISION_SKIPPED, "target_absent",
                                "there is no such exporter Deployment")
        resolved = target_mod.resolve(deployment_obj, namespace=self.namespace)
        result["identity"] = self._identity_view(resolved)
        if resolved["classification"] != target_mod.CLASS_AWS:
            return self._finish(result, DECISION_BLOCKED,
                                "manual_target" if resolved["classification"] == target_mod.CLASS_MANUAL
                                else "foreign_resource",
                                "only auto-discovery owned exporters can be adopted; this one is "
                                + resolved["classification"])
        if not resolved["adoptable"] and not resolved["blocked"]:
            return self._finish(result, DECISION_SKIPPED, "nothing_to_do",
                                "this exporter already carries a provable identity")
        if not resolved["adoptable"]:
            return self._finish(result, DECISION_BLOCKED, resolved["block_reason"],
                                resolved["block_detail"])
        if not ident.ACCOUNT_ID_RE.fullmatch(account_id or ""):
            return self._finish(result, DECISION_REFUSED, "identity_unresolved",
                                "a 12-digit account id is required")
        if not ident.REGION_RE.fullmatch(region or ""):
            return self._finish(result, DECISION_REFUSED, "identity_unresolved",
                                "a valid AWS region is required")
        if not db_identity or not target_mod.normalize_engine(engine):
            return self._finish(result, DECISION_REFUSED, "identity_unresolved",
                                "both a db identifier and a known engine are required")
        if resource_kind and resource_kind not in target_mod.RESOURCE_KINDS:
            return self._finish(result, DECISION_REFUSED, "identity_unresolved",
                                "resource-kind " + repr(resource_kind) + " is not a known kind")
        verdict = self.probe.account_region_verdict(label_account=account_id, label_region=region)
        result["probe"] = {"verdict": verdict, "result": {}}
        if not verdict.get("ok"):
            return self._finish(result, DECISION_REFUSED,
                                verdict.get("reason") or "account_region_mismatch",
                                "adoption records an identity this engine could never probe: "
                                + str(verdict.get("detail") or ""))
        annotations = target_mod.identity_annotations(
            account_id=account_id, region=region, db_identity=db_identity, engine=engine,
            resource_kind=resource_kind, adopted_by=(operator or self.owner),
            adopted_at=rfc3339(int(self.clock())))
        result["notes"].append("adoption records identity only; it deletes nothing and starts no "
                               "retirement")
        allowed, why = self._writes_allowed(result)
        if not allowed:
            result["identity"]["would_record"] = annotations
            return self._finish(result, DECISION_PLANNED if why == "report_only"
                                else DECISION_SKIPPED, "" if why == "report_only" else why,
                                "the reviewed identity would be recorded on the Deployment")
        try:
            result["lock"] = self._annotate_under_lease(
                deployment, resource_version=resolved["resource_version"],
                annotations=annotations)
        except RetirementError as error:
            return self._from_error(result, error)
        return self._finish(result, DECISION_APPLIED, "", "the identity is now recorded")

    # ---------------------------------------------------------------- 게이트 / 전체 훑기
    def gate(self, deployment: str) -> dict:
        """배포 직전 게이트. exit 0 = marker 있음(배포하지 말 것), 2 = 없음(진행), 6 = 판독 불가."""
        result = self._base("gate", deployment, False)
        try:
            existing = self.read_marker(deployment)
        except RetirementError as error:
            result["decision"] = DECISION_BLOCKED
            result["reason"] = "marker_unreadable"
            result["detail"] = ("the marker cannot be read or trusted: "
                                + str(getattr(error, "detail", "") or error)
                                + "; skip this target instead of deploying it")
            result["exit_code"] = 6
            return result
        result["marker"] = marker_mod.summary(existing)
        if existing is None:
            result["decision"] = DECISION_SKIPPED
            result["reason"] = "nothing_to_do"
            result["detail"] = "no retirement marker: this target may be deployed"
            result["exit_code"] = 2
            return result
        result["state"] = existing["state"]
        result["source"] = existing["source"]
        result["decision"] = DECISION_BLOCKED
        result["reason"] = "already_retired"
        result["detail"] = ("a retirement marker exists (state " + existing["state"]
                            + ", requested by " + existing["requested_by"]
                            + "): do NOT deploy or recreate this target")
        result["exit_code"] = 0
        return result

    def sweep(self, *, apply: bool = False, reason: str = "", delete: bool = True) -> dict:
        """네임스페이스 전체 훑기: 살아있는 Deployment + marker 만 남은 중단건을 모두 본다."""
        summary = {"schema_version": SCHEMA_VERSION, "command": "sweep",
                   "namespace": self.namespace, "apply": bool(apply),
                   "enabled": bool(self.config.enabled), "items": [], "notes": [],
                   "decision": DECISION_PLANNED, "reason": "", "exit_code": 0}
        try:
            deployments = [str((obj.get("metadata") or {}).get("name") or "")
                           for obj in self.kube.list_deployments(self.namespace)]
            markers = self.kube.list_markers(self.namespace)
        except RetirementError as error:
            summary["decision"] = DECISION_BLOCKED
            summary["reason"] = getattr(error, "code", "api_error")
            summary["notes"].append(str(getattr(error, "detail", "") or error))
            summary["exit_code"] = 6
            return summary
        names = []
        for name in deployments:
            if name and name not in names:
                names.append(name)
        for obj in markers:
            # Deployment 가 이미 사라진 중단건도 반드시 훑는다 — 그러지 않으면 영원히 retiring 이다.
            data = (obj.get("data") or {})
            name = str(data.get("deployment") or "")
            if name and name not in names:
                names.append(name)
                summary["notes"].append("resuming " + name + " from its marker alone")
        for name in sorted(names):
            summary["items"].append(self.retire(name, reason=reason, apply=apply, delete=delete))
        codes = [item["exit_code"] for item in summary["items"]]
        for worst in (6, 5, 4, 3):
            if worst in codes:
                summary["exit_code"] = worst
                summary["decision"] = DECISION_REFUSED if worst in (4, 5) else DECISION_BLOCKED
                summary["reason"] = "see items"
                return summary
        if 0 in codes:
            summary["decision"] = DECISION_APPLIED if apply else DECISION_PLANNED
            summary["exit_code"] = 0
            return summary
        summary["decision"] = DECISION_SKIPPED
        summary["reason"] = "nothing_to_do"
        summary["exit_code"] = 2
        return summary


def make_controller(config, *, run_id: str = "", kube=None, probe=None, lease=None) -> Controller:
    """실제 어댑터를 붙인 Controller. 조정(coordination)이 없으면 리스는 None 이고 쓰기가 거부된다."""
    from .awsprobe import AwsProbe
    from .kube import KubectlClient
    from .locks import DeploymentLease
    if kube is None:
        kube = KubectlClient(delete_retries=config.delete_retries)
    if probe is None:
        probe = AwsProbe()
    if lease is None and config.coordination == ident.COORDINATION_DDB and config.state_table \
            and config.lease_region:
        lease = DeploymentLease(config.state_table, config.lease_region)
    return Controller(kube, probe, config, lease=lease, run_id=run_id)
