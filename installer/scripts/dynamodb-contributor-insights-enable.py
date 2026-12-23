#!/usr/bin/env python3
"""DynamoDB Contributor Insights 활성화/비활성화 — 승인형 CLI(기본 dry-run).

분류: Custom D (스크립트 작성 완료, 기본 적용 보류, 사용자 명시 승인 시에만 실제 호출)

왜 필요한가:
  공식 완화 가이드 "Key range throughput exceeded (hot partitions)" 는 Table/Index x Read/Write
  4종 KeyRangeThroughputExceeded 시나리오 모두에서 "Identify your hot keys: Use Identifying hot
  keys using CloudWatch Contributor Insights" 를 조치 절차로 지시한다. 즉 원인별 스로틀 지표
  (Read/WriteKeyRangeThroughputThrottleEvents)로 "파티션 한도 초과" 까지는 알 수 있지만,
  "어느 키" 인지는 Contributor Insights 없이는 알 수 없다.

무엇을 하는가:
  dynamodb:UpdateContributorInsights (ContributorInsightsAction=ENABLE|DISABLE,
  ContributorInsightsMode=ACCESSED_AND_THROTTLED_KEYS|THROTTLED_KEYS) 호출 계획을 만들고,
  **기본은 계획만 출력하는 dry-run** 이다. 실제 호출은 다음 두 조건을 모두 만족할 때만 한다.
     1) 환경변수 DBOPS_DDB_CI_ENABLE=approved
     2) 명시 플래그 --apply
  둘 중 하나라도 없으면 어떤 변경 API 도 호출하지 않는다(종료 코드 2).

비용(공식 문서):
  규칙당 고정 월정액 + 처리된 DynamoDB 이벤트 수. 모드별로 이벤트 수가 크게 다르다.
    - ACCESSED_AND_THROTTLED_KEYS: 데이터플레인으로 읽거나 쓴 **모든 항목**이 1 이벤트
      (정렬 키가 있으면 항목당 2 이벤트: PK 전용 시계열 + PK+SK 시계열). 성공/스로틀 무관.
    - THROTTLED_KEYS: 스로틀된 요청만 이벤트(정렬 키가 있으면 2 이벤트).
  Query 는 반환 항목 수와 무관하게 항상 1 이벤트. 용량 모드/읽기·쓰기 종류/항목 크기는 과금에
  영향을 주지 않는다.

키 노출 위험(공식 문서):
  그래프와 보고서는 파티션 키·정렬 키를 **평문**으로 표시한다. CloudWatch 권한만 있으면
  FGAC(세분화된 액세스 제어)로 보호되는 키도 볼 수 있다. 키 데이터를 KMS(AWS managed key /
  customer managed key)로 통제해야 하는 요구가 있으면 **이 테이블에는 켜지 말아야 한다**
  (UpdateContributorInsights API 문서의 명시 경고).

필요 권한:
  dynamodb:DescribeContributorInsights, dynamodb:UpdateContributorInsights(변경 시),
  cloudwatch:DescribeInsightRules / cloudwatch:GetInsightRuleReport(보고서 조회 시),
  최초 활성화 시 Contributor Insights 서비스 연결 역할 생성 권한(iam:CreateServiceLinkedRole).
  권한 부족이면 DescribeContributorInsights 응답의 FailureException 에 AccessDeniedException 으로 보고된다.

롤백:
  --action disable (ENABLE 과 동일한 승인 절차) 로 되돌린다. 비활성화하면 DynamoDB 가 만든
  규칙이 자동 삭제되고 과금도 멈춘다. 이미 CloudWatch 에 발행된 과거 기여자 데이터는
  CloudWatch 보존 정책에 따라 남는다. 모드 전환(ACCESSED_AND_THROTTLED_KEYS -> THROTTLED_KEYS)
  시에는 accessed 규칙이 삭제되고 throttled 규칙만 유지되며 과금은 즉시 새 모드로 바뀐다.

상태 확인 실패 시 동작(fail-closed):
  DescribeContributorInsights 가 실패하거나 ContributorInsightsStatus 가 없음(None)/알 수 없는 값이면
  "꺼져 있다" 고 추정하지 않는다. DISABLE 도 no_op 로 성공 처리하지 않고(상태 미확인이므로 실제로는
  켜져 있을 수 있다), ENABLE 도 변경 API 를 호출하지 않고 종료 코드 3 으로 중단한다.
  전이 상태(ENABLING/DISABLING)에서는 --apply 를 거부한다 — 전이 중 중복 호출은 경쟁 상태다.

종료 코드: 0 성공(또는 dry-run 계획 출력) / 1 인자·검증 오류 / 2 승인 미충족(변경 미수행)
           / 3 대상 상태 확인 실패·상태 미확인·전이 중(변경 미수행) / 4 변경 API 호출 실패
"""

import argparse
import json
import os
import re
import sys

import boto3
from botocore.config import Config

APPROVAL_ENV = "DBOPS_DDB_CI_ENABLE"
APPROVAL_VALUE = "approved"
MODES = ("ACCESSED_AND_THROTTLED_KEYS", "THROTTLED_KEYS")
ACTIONS = {"enable": "ENABLE", "disable": "DISABLE"}
INDEX_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{3,255}$")
MIN_TIMEOUT, MAX_TIMEOUT = 1, 60
KNOWN_STATUSES = ("ENABLING", "ENABLED", "DISABLING", "DISABLED", "FAILED")
TRANSITIONAL_STATUSES = ("ENABLING", "DISABLING")

COST_BY_MODE = {
    "ACCESSED_AND_THROTTLED_KEYS": ("규칙 고정 월정액 x 규칙 수 + 데이터플레인으로 읽거나 쓴 모든 항목당 "
                                    "1 이벤트(정렬 키가 있으면 2 이벤트). 성공·스로틀 모두 과금 이벤트."),
    "THROTTLED_KEYS": ("규칙 고정 월정액 x 규칙 수 + 스로틀된 요청만 이벤트(정렬 키가 있으면 2 이벤트). "
                       "스로틀이 없으면 이벤트 과금이 사실상 0 이지만 규칙 월정액은 계속 발생."),
}
KEY_EXPOSURE_WARNING = ("파티션 키·정렬 키가 평문으로 CloudWatch 에 표시된다. CloudWatch 권한만 있으면 FGAC "
                        "보호 키도 열람 가능하며, 키 데이터를 KMS 로 통제해야 하는 요구가 있으면 공식 문서는 "
                        "이 테이블에 기능을 켜지 말라고 명시한다.")
RULES_BY_MODE = {
    "ACCESSED_AND_THROTTLED_KEYS": ["DynamoDBContributorInsights-PKC-...(most accessed partition keys)",
                                    "DynamoDBContributorInsights-PKT-...(most throttled partition keys)",
                                    "정렬 키가 있으면 SKC/SKT 규칙 2개가 추가로 생성된다"],
    "THROTTLED_KEYS": ["DynamoDBContributorInsights-PKT-...(most throttled partition keys)",
                       "정렬 키가 있으면 SKT 규칙이 추가로 생성된다"],
}


def is_approved(env=None):
    env = os.environ if env is None else env
    return env.get(APPROVAL_ENV, "").strip().lower() == APPROVAL_VALUE


def make_client(region, timeout_seconds, dynamodb=None):
    config = Config(connect_timeout=min(5, timeout_seconds), read_timeout=timeout_seconds,
                    retries={"max_attempts": 1, "mode": "standard"})
    return dynamodb or boto3.client("dynamodb", region_name=region, config=config)


def describe(ddb, table_name, index_name=None):
    kwargs = {"TableName": table_name}
    if index_name:
        kwargs["IndexName"] = index_name
    resp = ddb.describe_contributor_insights(**kwargs)
    return {"status": resp.get("ContributorInsightsStatus"),
            "mode": resp.get("ContributorInsightsMode"),
            "rules": list(resp.get("ContributorInsightsRuleList", [])),
            "failure": resp.get("FailureException")}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table", required=True, help="대상 테이블 이름(필수)")
    parser.add_argument("--index", default=None, help="대상 GSI 이름(선택)")
    parser.add_argument("--action", choices=sorted(ACTIONS), default="enable")
    parser.add_argument("--mode", choices=MODES, default=None,
                        help="enable 시 수집 모드. 미지정이면 API 기본값에 맡기지 않고 검증 오류로 처리한다")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "ap-northeast-2"))
    parser.add_argument("--timeout", type=int, default=10,
                        help="API 호출 타임아웃(초, %d..%d)" % (MIN_TIMEOUT, MAX_TIMEOUT))
    parser.add_argument("--apply", action="store_true",
                        help="실제 UpdateContributorInsights 호출(환경변수 %s=%s 와 함께 필요)"
                             % (APPROVAL_ENV, APPROVAL_VALUE))
    return parser


def validate(args):
    errors = []
    if not args.table.strip():
        errors.append("--table 은 빈 값일 수 없다")
    if args.index is not None and not INDEX_PATTERN.match(args.index):
        errors.append("--index 는 공식 패턴 [a-zA-Z0-9_.-]{3,255} 를 만족해야 한다")
    if not MIN_TIMEOUT <= args.timeout <= MAX_TIMEOUT:
        errors.append("--timeout 은 %d..%d 초여야 한다" % (MIN_TIMEOUT, MAX_TIMEOUT))
    if args.action == "enable" and args.mode is None:
        errors.append("enable 에는 --mode 를 명시해야 한다(%s). 모드가 과금과 수집 범위를 결정한다"
                      % " | ".join(MODES))
    if args.action == "disable" and args.mode is not None:
        errors.append("disable 에는 --mode 를 지정할 수 없다(공식 API 는 DISABLE 에 모드를 쓰지 않는다)")
    return errors


def plan(args, current):
    action = ACTIONS[args.action]
    request = {"TableName": args.table, "ContributorInsightsAction": action}
    if args.index:
        request["IndexName"] = args.index
    if args.mode:
        request["ContributorInsightsMode"] = args.mode
    entry = {
        "api": "dynamodb:UpdateContributorInsights",
        "request": request,
        "current_status": current.get("status"),
        "current_mode": current.get("mode"),
        "current_rules": current.get("rules"),
        "expected_rules": RULES_BY_MODE.get(args.mode, []) if action == "ENABLE" else
                          ["비활성화 시 DynamoDB 가 만든 규칙은 자동 삭제된다"],
        "cost_model": COST_BY_MODE.get(args.mode) if action == "ENABLE" else
                      "비활성화하면 규칙 월정액과 이벤트 과금이 멈춘다",
        "key_exposure_warning": KEY_EXPOSURE_WARNING if action == "ENABLE" else "해당 없음(비활성화)",
        "required_permissions": ["dynamodb:DescribeContributorInsights",
                                 "dynamodb:UpdateContributorInsights",
                                 "iam:CreateServiceLinkedRole(최초 활성화 시)",
                                 "cloudwatch:GetInsightRuleReport(보고서 조회 시)"],
        "rollback": ("--action disable 로 되돌린다(같은 승인 절차 필요). 이미 발행된 기여자 데이터는 "
                     "CloudWatch 보존 정책에 따라 남는다."),
    }
    status = current.get("status")
    if status not in KNOWN_STATUSES:
        # fail-closed: 상태 미확인을 "꺼져 있음" 으로 해석하지 않는다.
        entry["state_unknown_reason"] = (
            "ContributorInsightsStatus 가 %r 로 공식 상태값(%s) 중 어느 것도 아니다. 상태를 모른 채 "
            "DISABLE 을 no_op 로 성공 처리하면 실제로 켜져 있어도 꺼진 것으로 오판하고, ENABLE 역시 "
            "현재 모드를 모른 채 변경하게 되므로 어떤 변경도 수행하지 않는다."
            % (status, " | ".join(KNOWN_STATUSES)))
        return entry
    if action == "ENABLE" and status == "ENABLED" and current.get("mode") == args.mode:
        entry["no_op_reason"] = "이미 같은 모드로 ENABLED 상태 — 호출 불필요"
    if action == "ENABLE" and status == "ENABLED" and not current.get("mode"):
        entry["state_unknown_reason"] = ("ENABLED 이지만 ContributorInsightsMode 가 응답에 없다 — 현재 모드를 "
                                         "모른 채 모드 변경을 수행하지 않는다(모드가 과금과 수집 범위를 결정).")
        return entry
    if action == "DISABLE" and status == "DISABLED":
        entry["no_op_reason"] = "이미 DISABLED 상태 — 호출 불필요"
    if status in TRANSITIONAL_STATUSES:
        entry["in_transition_reason"] = ("현재 상태가 %s 로 전이 중이다. 전이 완료(ENABLED/DISABLED)를 "
                                         "DescribeContributorInsights 로 확인한 뒤 다시 실행하라." % status)
    if (action == "ENABLE" and current.get("status") == "ENABLED"
            and current.get("mode") and current.get("mode") != args.mode):
        entry["mode_switch_note"] = ("모드 전환이다. ACCESSED_AND_THROTTLED_KEYS -> THROTTLED_KEYS 전환 시 "
                                     "accessed 규칙이 삭제되고 throttled 규칙만 남으며 과금은 즉시 새 모드로 바뀐다.")
    return entry


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv=None, dynamodb=None, env=None):
    args = build_parser().parse_args(argv)
    errors = validate(args)
    if errors:
        emit({"status": "invalid_arguments", "errors": errors})
        return 1

    ddb = make_client(args.region, args.timeout, dynamodb)
    try:
        current = describe(ddb, args.table, args.index)
    except Exception as exc:
        emit({"status": "error", "stage": "describe_contributor_insights",
              "error": "%s: %s" % (type(exc).__name__, exc),
              "note": "현재 상태를 모른 채 변경 API 를 호출하지 않는다."})
        return 3

    proposal = plan(args, current)
    approved = is_approved(env)
    base = {"region": args.region, "table": args.table, "index": args.index,
            "action": ACTIONS[args.action], "mode": args.mode, "plan": proposal}
    if current.get("failure"):
        base["failure_exception"] = current["failure"]

    if "state_unknown_reason" in proposal:
        emit(dict(base, status="state_unknown", applied=False, note=proposal["state_unknown_reason"],
                  observed_status=current.get("status"), observed_mode=current.get("mode")))
        return 3

    if "no_op_reason" in proposal:
        emit(dict(base, status="no_op", applied=False, note=proposal["no_op_reason"]))
        return 0

    if "in_transition_reason" in proposal and args.apply:
        emit(dict(base, status="in_transition", applied=False, note=proposal["in_transition_reason"],
                  observed_status=current.get("status")))
        return 3

    if not (args.apply and approved):
        emit(dict(base, status="dry_run", applied=False,
                  approval={"env_required": "%s=%s" % (APPROVAL_ENV, APPROVAL_VALUE),
                            "env_satisfied": approved, "apply_flag": args.apply},
                  note=("기본 dry-run — 변경 API 를 호출하지 않았다. 실제 적용은 환경변수 승인과 --apply 를 "
                        "함께 지정해야 한다.")))
        return 0 if not args.apply else 2

    try:
        kwargs = dict(proposal["request"])
        resp = ddb.update_contributor_insights(**kwargs)
    except Exception as exc:
        emit(dict(base, status="error", applied=False, stage="update_contributor_insights",
                  error="%s: %s" % (type(exc).__name__, exc)))
        return 4

    result = {"ContributorInsightsStatus": resp.get("ContributorInsightsStatus"),
              "ContributorInsightsMode": resp.get("ContributorInsightsMode"),
              "TableName": resp.get("TableName"), "IndexName": resp.get("IndexName")}
    emit(dict(base, status="applied", applied=True, response=result,
              note=("상태는 ENABLING/DISABLING 을 거쳐 전이된다. DescribeContributorInsights 로 "
                    "ENABLED/DISABLED 전이를 확인하라.")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
