"""오류/거부 → 종료코드 매핑.

원칙: 모르는 reason 은 조용히 0 이 되지 않고 fail closed(6) 로 떨어진다. 운영상 거부는
예외로 올리고 CLI 가 단일 JSON 으로 직렬화한다 — 성공 경로와 거부 경로가 같은 모양을 쓴다.
"""
from __future__ import annotations

EXIT_OK = 0
EXIT_NOTHING = 2
EXIT_DISABLED = 3
EXIT_REFUSED = 4
EXIT_PRECONDITION = 5
EXIT_FAIL_CLOSED = 6

EXIT_BY_REASON = {
    "ok": EXIT_OK,
    "planned": EXIT_OK,
    "applied": EXIT_OK,
    "nothing_to_do": EXIT_NOTHING,
    "already_converged": EXIT_NOTHING,
    "at_max": EXIT_NOTHING,
    "NODEGROUP_AT_MAX": EXIT_NOTHING,
    "disabled": EXIT_DISABLED,
    "approval_required": EXIT_DISABLED,
    # 거부 — 우리가 읽은 세계가 '우리 것' 임을 증명하지 못했다.
    "image_minor_mismatch": EXIT_REFUSED,
    "account_mismatch": EXIT_REFUSED,
    "region_mismatch": EXIT_REFUSED,
    "auto_mode_enabled": EXIT_REFUSED,
    "existing_autoscaler": EXIT_REFUSED,
    "existing_karpenter": EXIT_REFUSED,
    "ownership_unproven": EXIT_REFUSED,
    "foreign_resource": EXIT_REFUSED,
    "oidc_untrusted": EXIT_REFUSED,
    "nodegroup_asg_ambiguous": EXIT_REFUSED,
    "asg_ownership_unproven": EXIT_REFUSED,
    "asg_external_scaling": EXIT_REFUSED,
    "max_below_live_desired": EXIT_REFUSED,
    "capacity_decrease_refused": EXIT_REFUSED,
    "instance_type_unexpected": EXIT_REFUSED,
    "nodegroup_label_mismatch": EXIT_REFUSED,
    "unsupported_partition": EXIT_REFUSED,
    "max_decrease_refused": EXIT_REFUSED,
    "degraded": EXIT_REFUSED,
    "CONFIG_DRIFT": EXIT_REFUSED,
    "CONTROLLER_UNHEALTHY": EXIT_REFUSED,
    # 선행조건 — 살아있는 상태가 우리가 읽은 것과 다르거나 아직 준비되지 않았다.
    "cluster_not_active": EXIT_PRECONDITION,
    "nodegroup_not_active": EXIT_PRECONDITION,
    "oidc_provider_missing": EXIT_PRECONDITION,
    "kube_context_mismatch": EXIT_PRECONDITION,
    "precondition_failed": EXIT_PRECONDITION,
    "live_state_drifted": EXIT_PRECONDITION,
    "rollout_incomplete": EXIT_PRECONDITION,
    # fail closed
    "config_invalid": EXIT_FAIL_CLOSED,
    "identity_unresolved": EXIT_FAIL_CLOSED,
    "api_error": EXIT_FAIL_CLOSED,
    "parse_error": EXIT_FAIL_CLOSED,
    "instance_type_unprovable": EXIT_FAIL_CLOSED,
    "status_unavailable": EXIT_FAIL_CLOSED,
    "unknown": EXIT_FAIL_CLOSED,
    "unexpected_error": EXIT_FAIL_CLOSED,
}


def exit_code(reason: str) -> int:
    return EXIT_BY_REASON.get(reason, EXIT_FAIL_CLOSED)


class AutoscalerError(Exception):
    """단일 오류형. code 가 종료코드와 운영자 판단을 모두 결정한다."""

    def __init__(self, code: str, detail: str = "", **evidence):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.evidence = evidence

    def as_dict(self) -> dict:
        body = {"reason": self.code, "detail": self.detail,
                "exit_code": exit_code(self.code)}
        if self.evidence:
            body["evidence"] = self.evidence
        return body


class ConfigError(AutoscalerError):
    """설정 자체가 계약을 위반했다. 오프라인 단계에서만 발생한다."""

    def __init__(self, detail: str = "", **evidence):
        super().__init__("config_invalid", detail, **evidence)


class ApiError(AutoscalerError):
    """aws/kubectl 호출 실패·타임아웃·비JSON 응답. '없음' 과 절대 섞지 않는다."""

    def __init__(self, detail: str = "", code: str = "api_error", **evidence):
        super().__init__(code, detail, **evidence)


class Refused(AutoscalerError):
    """소유권/충돌/안전장치에 의한 거부. 변경은 일어나지 않았다."""
