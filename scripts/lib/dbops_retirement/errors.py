"""오류 → 종료코드 매핑. 운영 거부는 예외가 아니라 결과 dict 로 흐르고, 예외는 배선 오류용이다."""
from __future__ import annotations

EXIT_OK = 0
EXIT_NOTHING = 2
EXIT_DISABLED = 3
EXIT_REFUSED = 4
EXIT_PRECONDITION = 5
EXIT_FAIL_CLOSED = 6

# code -> exit code. 모르는 code 는 fail closed(6) 로 떨어진다 — 조용히 0 이 되지 않는다.
EXIT_BY_REASON = {
    "ok": EXIT_OK,
    "nothing_to_do": EXIT_NOTHING,
    "already_retired": EXIT_NOTHING,
    "grace_pending": EXIT_NOTHING,
    "target_absent": EXIT_NOTHING,
    "target_exists": EXIT_NOTHING,
    "not_enabled": EXIT_DISABLED,
    "disabled": EXIT_DISABLED,
    "confirmation_required": EXIT_DISABLED,
    "report_only": EXIT_DISABLED,
    "ownership_unproven": EXIT_REFUSED,
    "foreign_resource": EXIT_REFUSED,
    "protected_resource": EXIT_REFUSED,
    "manual_target": EXIT_REFUSED,
    "account_region_mismatch": EXIT_REFUSED,
    "adoption_required": EXIT_REFUSED,
    "uid_mismatch": EXIT_PRECONDITION,
    "precondition_failed": EXIT_PRECONDITION,
    "lock_held": EXIT_PRECONDITION,
    "lock_unavailable": EXIT_PRECONDITION,
    "delete_failed": EXIT_PRECONDITION,
    "partial_cleanup": EXIT_PRECONDITION,
    "replacement_present": EXIT_PRECONDITION,
    "collection_unconfirmed": EXIT_PRECONDITION,
    "marker_unreadable": EXIT_FAIL_CLOSED,
    "coordination_unconfigured": EXIT_FAIL_CLOSED,
    "probe_unknown": EXIT_FAIL_CLOSED,
    "api_error": EXIT_FAIL_CLOSED,
    "invalid_marker": EXIT_FAIL_CLOSED,
    "identity_unresolved": EXIT_FAIL_CLOSED,
}


def exit_code(reason: str) -> int:
    return EXIT_BY_REASON.get(reason, EXIT_FAIL_CLOSED)


class RetirementError(Exception):
    """배선/프로그래머 오류. 운영상 거부에는 쓰지 않는다."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail

    def as_dict(self) -> dict:
        return {"code": self.code, "detail": self.detail}


class ApiError(RetirementError):
    """kubectl / AWS CLI 호출 실패. 성공/NotFound 와 구분되는 '판단 불가'."""


class PreconditionFailed(RetirementError):
    """resourceVersion/UID 선행조건 불일치 — 우리가 읽은 상태가 더 이상 유효하지 않다."""
