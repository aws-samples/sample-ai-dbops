#!/usr/bin/env python3
"""DynamoDB Contributor Insights Top-N 보고서 조회 — 기본 비활성 opt-in(읽기 전용).

분류: Custom D (스크립트 작성 완료, 기본 적용 보류, 사용자 명시 활성화 시에만 실행)

이 스크립트는 **이미 활성화되어 있는** 규칙에서만 Top-N 기여자를 읽는다. 다음을 절대 수행하지 않는다.
  - dynamodb:UpdateContributorInsights (활성화/모드 변경 → 별도 승인형 CLI
    scripts/dynamodb-contributor-insights-enable.py 가 담당하며 그쪽도 기본 dry-run 이다)
  - cloudwatch:PutInsightRule / EnableInsightRules / DeleteInsightRules
DynamoDB 가 만든 규칙은 CloudWatch API 로 수정·삭제할 수 없고(공식 문서), 비활성화는 DynamoDB
쪽에서만 가능하다. 따라서 이 스크립트의 조치 경로는 읽기 전용뿐이다.

대상 규칙 선택은 규칙명 접두사 추측이 아니라 공식 API 응답을 쓴다.
  DescribeContributorInsights(TableName[, IndexName]) -> ContributorInsightsRuleList
접두사 매칭(startswith)은 tbl1 / tbl10 처럼 이름이 겹치는 테이블과 GSI 규칙을 잘못 끌어와
다른 리소스의 키를 노출할 수 있으므로 사용하지 않는다.

키 값 보호: 파티션/정렬 키 값은 기본 마스킹된다. 마스킹은 원문 접두사를 남기지 않고 salt 를 붙인
SHA-256 익명 식별자(sha256:<16hex>)만 출력한다 — 키가 1~2 글자여도 원문이 노출되지 않는다.
단, 해시는 비가역성을 보장하지 않는다. 키 공간이 좁으면(순번, 국가코드 등) 같은 salt 로 전수 대입해
원문을 복원할 수 있으므로 salt 는 기본적으로 실행마다 무작위 생성한다(같은 실행 안에서만 동일 키 비교
가능). 여러 실행을 비교해야 하면 DBOPS_DDB_CI_KEY_SALT 로 고정 salt 를 주되, salt 가 유출되면 좁은
키 공간은 복원 가능하다는 점을 인지해야 한다. 평문이 필요하면 --show-keys 를 명시해야 하며, 그 경우
FGAC 로 보호되는 키까지 표준출력/로그에 평문으로 남는다는 경고를 함께 출력한다.

통계 단위(공식 HowItWorks):
  - Most accessed(PKC/SKC) = ConsumedThroughputUnits
      Provisioned: (3 x consumed write capacity units) + consumed read capacity units
      On-demand:   (3 x write request units) + read request units
    → "요청 건수" 가 아니다.
  - Most throttled(PKT/SKT) = ThrottleCount
      ProvisionedThroughputExceededException / ThrottlingException / RequestLimitExceeded 합
  - GSI 쓰기 용량 부족으로 유발된 기본 테이블 쓰기 스로틀은 집계되지 않는다.
  - DAX 캐시 응답과 PartiQL 요청은 집계 대상이 아니다.
  - GetInsightRuleReport 요청 파라미터는 Stats 가 아니라 **Metrics**(+ OrderBy)다(공식 API 레퍼런스
    GetInsightRuleReport Request Syntax: RuleName/StartTime/EndTime/Period/MaxContributorCount/
    Metrics/OrderBy). DynamoDB 생성 규칙에서 의미 있는 값은 MaxContributorValue / Maximum 이므로
    Metrics=[MaxContributorValue, Maximum], OrderBy=Maximum 을 명시한다.
  - 응답은 AggregateValue 하나가 아니다. MetricDatapoints(요청한 Metrics 별 시계열)와
    Contributors[].Datapoints(기여자별 ApproximateValue 시계열)를 함께 출력해야 의미 있는 통계를
    버리지 않는다. AggregateValue 는 전체 기여자 합(AggregationStatistic 기준)이며 "요청 수" 가 아니다.
  - 기여자 상한은 DynamoDB 규칙 기준 25(API 자체 범위는 1..100).

활성화:   DBOPS_DDB_CI_REPORT=enabled python3 scripts/dynamodb-contributor-insights-report.py --table <t>
비활성화: 환경변수를 지우거나 DBOPS_DDB_CI_REPORT=disabled (기본값: 미설정 = 비활성)

종료 코드: 0 전수 성공 / 1 인자·검증 오류 / 2 기본 비활성(미활성화) / 3 대상에 기능 미활성 또는 규칙 없음
           / 4 조회 실패 또는 전수성 미달(partial/error — 해석 생략된 규칙 skipped, MAX_RULES 절삭
             truncated 가 있으면 0 을 반환하지 않는다)
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import secrets

import boto3
from botocore.config import Config

RULE_PATTERN = re.compile(r"^DynamoDBContributorInsights-(?P<kind>PKC|PKT|SKC|SKT)-(?P<rest>.*)$")
RULE_KINDS = {
    "PKC": {"label": "most accessed partition keys", "metric": "ConsumedThroughputUnits",
            "unit": "(3 x write capacity/request units) + read capacity/request units",
            "modes": ("ACCESSED_AND_THROTTLED_KEYS",)},
    "SKC": {"label": "most accessed partition+sort keys", "metric": "ConsumedThroughputUnits",
            "unit": "(3 x write capacity/request units) + read capacity/request units",
            "modes": ("ACCESSED_AND_THROTTLED_KEYS",)},
    "PKT": {"label": "most throttled partition keys", "metric": "ThrottleCount",
            "unit": "throttle event count (ProvisionedThroughputExceeded/Throttling/RequestLimitExceeded)",
            "modes": ("ACCESSED_AND_THROTTLED_KEYS", "THROTTLED_KEYS")},
    "SKT": {"label": "most throttled partition+sort keys", "metric": "ThrottleCount",
            "unit": "throttle event count (ProvisionedThroughputExceeded/Throttling/RequestLimitExceeded)",
            "modes": ("ACCESSED_AND_THROTTLED_KEYS", "THROTTLED_KEYS")},
}
# 공식 API: 요청 파라미터는 Metrics(+OrderBy). Stats 라는 파라미터는 존재하지 않는다.
REPORT_METRICS = ("MaxContributorValue", "Maximum")
ORDER_BY = "Maximum"
MAX_DATAPOINTS = 288
KEY_SALT_ENV = "DBOPS_DDB_CI_KEY_SALT"
MAX_CONTRIBUTORS = 25
MIN_CONTRIBUTORS = 1
MIN_MINUTES, MAX_MINUTES = 1, 1440
MIN_PERIOD, MAX_PERIOD = 60, 3600
MIN_TIMEOUT, MAX_TIMEOUT = 1, 60
MAX_RULES = 20
ENABLE_ENV = "DBOPS_DDB_CI_REPORT"
AGGREGATION_STATISTICS = ("SUM", "COUNT")
INDEX_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{3,255}$")

COST_NOTE = ("GetInsightRuleReport / DescribeContributorInsights 는 API 요청 과금 대상이다. "
             "규칙 자체는 규칙당 고정 월정액 + 처리 이벤트 수로 과금되며, 모드에 따라 이벤트 수가 다르다"
             "(ACCESSED_AND_THROTTLED_KEYS 는 읽기/쓰기 항목마다 이벤트, THROTTLED_KEYS 는 스로틀된 요청만).")
EXPOSURE_NOTE = ("Contributor Insights 그래프/보고서는 파티션 키와 정렬 키를 평문으로 표시한다. "
                 "CloudWatch 권한만 있으면 FGAC 로 보호된 키도 볼 수 있고, 키 데이터를 KMS(AWS managed/"
                 "customer managed key)로 통제해야 하는 요구가 있으면 공식 문서는 이 기능을 켜지 말라고 안내한다.")


def is_enabled(env=None):
    env = os.environ if env is None else env
    return env.get(ENABLE_ENV, "").strip().lower() == "enabled"


def make_clients(region, timeout_seconds, cloudwatch=None, dynamodb=None):
    """조회 호출이 모니터링 파이프라인을 붙잡지 못하도록 타임아웃·재시도를 제한한다."""
    config = Config(connect_timeout=min(5, timeout_seconds), read_timeout=timeout_seconds,
                    retries={"max_attempts": 1, "mode": "standard"})  # 총 시도 2회
    cw = cloudwatch or boto3.client("cloudwatch", region_name=region, config=config)
    ddb = dynamodb or boto3.client("dynamodb", region_name=region, config=config)
    return cw, ddb


def key_salt(env=None):
    """마스킹 salt. 기본은 실행마다 무작위 — 좁은 키 공간의 전수 대입 복원을 막는다."""
    env = os.environ if env is None else env
    configured = (env.get(KEY_SALT_ENV) or "").strip()
    if configured:
        return configured, "configured"
    return secrets.token_hex(16), "per_run_random"


def mask_key(value, show_keys, salt=""):
    """키 값은 기본 마스킹한다.

    원문 접두사를 남기지 않는다(1~2 글자 키가 전체 노출되는 것을 막는다). 출력은 salt 를 붙인
    SHA-256 익명 식별자뿐이며, 같은 실행(같은 salt) 안에서 동일 키 판별만 가능하다.
    해시는 비가역성을 보장하지 않는다 — salt 가 같거나 알려지면 좁은 키 공간은 복원될 수 있다.
    """
    if show_keys:
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(("%s|%s" % (salt, text)).encode("utf-8")).hexdigest()[:16]
    return "sha256:%s" % digest


def describe_target(ddb, table_name, index_name=None):
    """공식 API 응답으로 대상 규칙·상태·모드를 확정한다(규칙명 추측 금지)."""
    kwargs = {"TableName": table_name}
    if index_name:
        kwargs["IndexName"] = index_name
    resp = ddb.describe_contributor_insights(**kwargs)
    return {
        "table_name": resp.get("TableName", table_name),
        "index_name": resp.get("IndexName", index_name),
        "status": resp.get("ContributorInsightsStatus"),
        "mode": resp.get("ContributorInsightsMode"),
        "rules": list(resp.get("ContributorInsightsRuleList", []))[:MAX_RULES],
        "rule_count_total": len(resp.get("ContributorInsightsRuleList", [])),
        "rules_omitted": max(0, len(resp.get("ContributorInsightsRuleList", [])) - MAX_RULES),
        "failure": resp.get("FailureException"),
    }


def classify_rules(rule_names, mode=None):
    classified = []
    for name in rule_names:
        match = RULE_PATTERN.match(name)
        if not match:
            classified.append({"rule_name": name, "kind": None,
                               "note": "DynamoDB 관리 규칙 명명 규약(PKC/PKT/SKC/SKT)과 다름 — 해석 생략"})
            continue
        kind = match.group("kind")
        info = RULE_KINDS[kind]
        entry = {"rule_name": name, "kind": kind, "kind_label": info["label"],
                 "metric": info["metric"], "value_unit": info["unit"]}
        if mode and mode not in info["modes"]:
            entry["mode_mismatch"] = ("규칙 종류 %s 는 모드 %s 에서는 생성되지 않는다 — 응답 확인 필요" % (kind, mode))
        classified.append(entry)
    return classified


def _metric_datapoints(resp):
    """요청한 Metrics 의 시계열을 보존한다(AggregateValue 하나로 축약하지 않는다)."""
    raw = list(resp.get("MetricDatapoints", []))
    points = []
    for point in raw[:MAX_DATAPOINTS]:
        entry = {"timestamp": point.get("Timestamp")}
        for metric in REPORT_METRICS:
            if metric in point:
                entry[metric] = point[metric]
        unrequested = sorted(set(point) - {"Timestamp"} - set(REPORT_METRICS))
        if unrequested:
            entry["unrequested_metrics_present"] = unrequested
        points.append(entry)
    return points, max(0, len(raw) - MAX_DATAPOINTS)


def _contributor_datapoints(contributor):
    raw = list(contributor.get("Datapoints", []))
    points = [{"timestamp": p.get("Timestamp"), "approximate_value": p.get("ApproximateValue")}
              for p in raw[:MAX_DATAPOINTS]]
    return points, max(0, len(raw) - MAX_DATAPOINTS)


def _unit_check(rule, resp, metric_points):
    """단위·통계 검증: 값의 의미는 규칙 종류에서 오고, 합산 방식은 응답에서 온다."""
    aggregation = resp.get("AggregationStatistic")
    returned = sorted({m for p in metric_points for m in p if m != "timestamp"})
    missing = [m for m in REPORT_METRICS if m not in returned]
    check = {"metrics_requested": list(REPORT_METRICS), "order_by": ORDER_BY,
             "metrics_returned": returned, "aggregation_statistic": aggregation,
             "value_metric": rule.get("metric"), "value_unit": rule.get("value_unit"),
             "verified": bool(aggregation in AGGREGATION_STATISTICS and metric_points and not missing)}
    reasons = []
    if aggregation not in AGGREGATION_STATISTICS:
        reasons.append("응답에 AggregationStatistic(SUM|COUNT)이 없어 합산 방식을 확인하지 못했다")
    if not metric_points:
        reasons.append("MetricDatapoints 가 비어 있다 — 창 안에 데이터가 없거나 Period 가 창보다 크다")
    if missing:
        reasons.append("요청한 Metrics 중 응답에 없는 값: %s" % ", ".join(missing))
    if reasons:
        check["unverified_reasons"] = reasons
    return check


def fetch_reports(cw, rules, start, end, period, max_contributors, show_keys, salt=""):
    reports = []
    for rule in rules:
        if rule.get("kind") is None:
            reports.append(dict(rule, status="skipped",
                                skip_reason="DynamoDB 관리 규칙 명명 규약과 달라 지표·단위를 단정할 수 없다"))
            continue
        try:
            resp = cw.get_insight_rule_report(
                RuleName=rule["rule_name"], StartTime=start, EndTime=end, Period=period,
                MaxContributorCount=max_contributors, Metrics=list(REPORT_METRICS),
                OrderBy=ORDER_BY)
        except Exception as exc:  # 조회 실패를 빈 결과로 숨기지 않는다.
            reports.append(dict(rule, status="error", error="%s: %s" % (type(exc).__name__, exc)))
            continue
        contributors = []
        contributor_points_dropped = 0
        for contributor in resp.get("Contributors", []):
            points, dropped = _contributor_datapoints(contributor)
            contributor_points_dropped += dropped
            contributors.append({
                "keys": [mask_key(k, show_keys, salt) for k in contributor.get("Keys", [])],
                "approximate_aggregate_value": contributor.get("ApproximateAggregateValue"),
                "datapoints": points,
            })
        metric_points, metric_points_dropped = _metric_datapoints(resp)
        entry = dict(rule, status="ok", key_labels=resp.get("KeyLabels", []),
                     aggregation_statistic=resp.get("AggregationStatistic"),
                     aggregate_value=resp.get("AggregateValue"),
                     aggregate_value_note=("전체 기여자 합(AggregationStatistic 기준)이며 요청 수가 아니다. "
                                           "기여자별 추이는 contributors[].datapoints, 지표 시계열은 "
                                           "metric_datapoints 를 봐야 한다."),
                     approximate_unique_count=resp.get("ApproximateUniqueCount"),
                     metric_datapoints=metric_points,
                     contributors=contributors,
                     metrics_requested=list(REPORT_METRICS), order_by=ORDER_BY,
                     keys_masked=not show_keys)
        entry["unit_check"] = _unit_check(rule, resp, metric_points)
        if metric_points_dropped or contributor_points_dropped:
            entry["datapoints_truncated"] = {"metric_datapoints_dropped": metric_points_dropped,
                                             "contributor_datapoints_dropped": contributor_points_dropped,
                                             "cap": MAX_DATAPOINTS}
        reports.append(entry)
    return reports


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table", required=True, help="대상 테이블 이름(필수, 접두사 매칭 아님)")
    parser.add_argument("--index", default=None,
                        help="대상 GSI 이름(선택). 지정하면 그 인덱스의 규칙만 조회한다")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "ap-northeast-2"))
    parser.add_argument("--minutes", type=int, default=30, help="조회 창(분, %d..%d)" % (MIN_MINUTES, MAX_MINUTES))
    parser.add_argument("--period", type=int, default=300, help="보고서 Period(초, %d..%d)" % (MIN_PERIOD, MAX_PERIOD))
    parser.add_argument("--max-contributors", type=int, default=10,
                        help="기여자 수(%d..%d — DynamoDB 규칙 상한, API 범위는 1..100)"
                             % (MIN_CONTRIBUTORS, MAX_CONTRIBUTORS))
    parser.add_argument("--timeout", type=int, default=10,
                        help="API 호출 타임아웃(초, %d..%d)" % (MIN_TIMEOUT, MAX_TIMEOUT))
    parser.add_argument("--show-keys", action="store_true",
                        help="키 값을 평문으로 출력한다(기본은 마스킹). FGAC 보호 키가 로그에 남는다")
    return parser


def validate(args):
    errors = []
    if not args.table.strip():
        errors.append("--table 은 빈 값일 수 없다")
    if args.index is not None and not INDEX_PATTERN.match(args.index):
        errors.append("--index 는 공식 패턴 [a-zA-Z0-9_.-]{3,255} 를 만족해야 한다")
    if not MIN_MINUTES <= args.minutes <= MAX_MINUTES:
        errors.append("--minutes 는 %d..%d 여야 한다" % (MIN_MINUTES, MAX_MINUTES))
    if not MIN_PERIOD <= args.period <= MAX_PERIOD:
        errors.append("--period 는 %d..%d 초여야 한다" % (MIN_PERIOD, MAX_PERIOD))
    if not MIN_CONTRIBUTORS <= args.max_contributors <= MAX_CONTRIBUTORS:
        errors.append("--max-contributors 는 %d..%d 여야 한다(공식 상한 %d)"
                      % (MIN_CONTRIBUTORS, MAX_CONTRIBUTORS, MAX_CONTRIBUTORS))
    if not MIN_TIMEOUT <= args.timeout <= MAX_TIMEOUT:
        errors.append("--timeout 은 %d..%d 초여야 한다" % (MIN_TIMEOUT, MAX_TIMEOUT))
    if args.period > args.minutes * 60:
        errors.append("--period 는 조회 창(--minutes x 60)을 넘을 수 없다")
    return errors


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv=None, cloudwatch=None, dynamodb=None, env=None):
    args = build_parser().parse_args(argv)
    if not is_enabled(env):
        emit({"status": "disabled",
              "reason": "기본 비활성(Custom D). %s=enabled 로 명시 활성화해야 실행된다." % ENABLE_ENV,
              "cost": COST_NOTE, "key_exposure": EXPOSURE_NOTE})
        return 2
    errors = validate(args)
    if errors:
        emit({"status": "invalid_arguments", "errors": errors})
        return 1

    salt, salt_mode = key_salt(env)
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=args.minutes)
    cw, ddb = make_clients(args.region, args.timeout, cloudwatch, dynamodb)

    try:
        target = describe_target(ddb, args.table, args.index)
    except Exception as exc:
        emit({"status": "error", "stage": "describe_contributor_insights",
              "error": "%s: %s" % (type(exc).__name__, exc),
              "note": "대상 상태를 확인하지 못했다 — 규칙명 추측으로 대체하지 않는다."})
        return 4

    base = {"status": None, "region": args.region, "table": args.table, "index": args.index,
            "contributor_insights_status": target["status"], "mode": target["mode"],
            "rule_count": target["rule_count_total"], "read_only": True,
            "cost": COST_NOTE, "key_exposure": EXPOSURE_NOTE}
    if target.get("failure"):
        base["failure_exception"] = target["failure"]

    if target["status"] != "ENABLED" or not target["rules"]:
        payload = dict(base, status="not_enabled",
                       note=("대상에 Contributor Insights 가 활성(ENABLED) 상태가 아니거나 규칙이 없다. "
                             "이 스크립트는 기능을 켜지 않는다 — 켜는 작업은 승인형 CLI "
                             "scripts/dynamodb-contributor-insights-enable.py(기본 dry-run)가 담당한다."))
        emit(payload)
        return 3

    rules = classify_rules(target["rules"], target["mode"])
    reports = fetch_reports(cw, rules, start, end, args.period, args.max_contributors,
                            args.show_keys, salt)
    failed = [r for r in reports if r.get("status") == "error"]
    ok = [r for r in reports if r.get("status") == "ok"]
    skipped = [r for r in reports if r.get("status") == "skipped"]
    omitted = target.get("rules_omitted", 0)
    completeness = {
        "rules_returned_by_api": target["rule_count_total"],
        "rules_examined": len(reports),
        "rules_reported_ok": len(ok),
        "rules_skipped": len(skipped),
        "rules_failed": len(failed),
        "rules_omitted_by_cap": omitted,
        "rule_cap": MAX_RULES,
        "complete": not failed and not skipped and not omitted,
    }
    if skipped:
        completeness["skipped_rule_names"] = [r["rule_name"] for r in skipped]
    if omitted:
        completeness["truncated_note"] = ("규칙 수가 MAX_RULES(%d)를 넘어 일부를 조회하지 않았다 — "
                                          "이 결과는 전수가 아니다." % MAX_RULES)
    if failed and ok:
        status, code = "partial", 4
    elif failed:
        status, code = "error", 4
    elif skipped or omitted:
        status, code = "partial", 4
    else:
        status, code = "ok", 0

    payload = dict(base, status=status, window_minutes=args.minutes, period_seconds=args.period,
                   max_contributors=args.max_contributors, keys_masked=not args.show_keys,
                   key_mask={"algorithm": "sha256(salt|key) 앞 16hex", "salt_mode": salt_mode,
                             "salt_env": KEY_SALT_ENV,
                             "reversibility": ("비가역 보장 없음 — salt 가 같고 키 공간이 좁으면 전수 대입으로 "
                                               "원문 복원이 가능하다. 기본 salt 는 실행마다 무작위이므로 실행 간 "
                                               "동일 키 비교는 되지 않는다.")},
                   failed_rule_count=len(failed), skipped_rule_count=len(skipped),
                   completeness=completeness, reports=reports,
                   statistics_note=("요청 파라미터는 Metrics(+OrderBy)이며 Stats 가 아니다. DynamoDB 생성 "
                                    "규칙에서는 MaxContributorValue/Maximum 외 통계가 공식 문서상 의미 없다. "
                                    "Most accessed 값은 요청 건수가 아니라 ConsumedThroughputUnits"
                                    "((3 x write) + read 용량 단위)이고 Most throttled 값은 ThrottleCount 다. "
                                    "AggregateValue 만으로 요청 수를 단정하지 말고 metric_datapoints 와 "
                                    "contributors[].datapoints 시계열을 함께 해석해야 한다."),
                   coverage_note=("GSI 쓰기 용량 부족이 유발한 기본 테이블 쓰기 스로틀은 집계되지 않는다. "
                                  "DAX 캐시 응답과 PartiQL 요청도 집계 대상이 아니다."))
    if args.show_keys:
        payload["warning"] = ("--show-keys 로 키 값을 평문 출력했다. FGAC 보호 키가 표준출력/로그에 남는다. "
                              + EXPOSURE_NOTE)
    emit(payload)
    return code


if __name__ == "__main__":
    sys.exit(main())
