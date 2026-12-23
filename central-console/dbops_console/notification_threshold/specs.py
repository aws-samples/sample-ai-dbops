"""Spec rows and validators for the settings the alert/trigger runtime reads.

Only values with a proven consumer are editable. Each builder reads the real
document and emits a row per declared key, so an empty ``targets: []`` yields
zero rows: no sample target and no invented default is ever written.
"""
from __future__ import annotations

import math
import re

AI_RULES_REL = "ai-agent/config/ai-trigger-rules.yaml"
MANAGEMENT_REL = "management.yaml"
WORKSHOP_ALERT_REL = "alerting/amp-alert-rules-complete.yaml"
PROD_CONFIG_REL = "config.yaml"

#: ai-agent/trigger/rules.py validate_rule — the complete allowlist.
RULE_KEYS = ("min", "absolute", "increase_percent", "decrease_percent",
             "cooldown_seconds", "max")
#: increase/decrease are ratios that must be strictly positive (rules.py).
RULE_POSITIVE = ("increase_percent", "decrease_percent")
#: ai-agent/setup/deploy-trigger.sh L98 REPORT_TOPIC_ARN format check.
SNS_ARN_RE = re.compile(r"^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:.+$")
#: Prometheus/AMP duration as used by alerting/amp-alert-rules-complete.yaml.
DURATION_RE = re.compile(r"^(?:[0-9]+[smh])+$")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

SAVED_NOT_SUBSCRIBED = ("저장 != 배포/구독: 저장은 설정 파일만 바꾼다. SNS 토픽 생성·구독·발행은 "
                        "이 경로가 실행하지 않고, 배포를 사람이 실행할 때 일어난다.")
LOCKED_EXPR = ("경보 임계치가 PromQL 식 문자열 안의 리터럴이다. 숫자만 바꿔도 식 구조가 깨질 수 있고 "
               "annotations.threshold 표기와 어긋나므로 콘솔에서 편집하지 않는다. 지속시간(for)만 편집한다.")
LOCKED_ANNOTATION = ("annotations 는 사람이 읽는 표기이며 판정에 쓰이지 않는다. expr 리터럴과 함께 "
                     "바꿔야 일관되므로 콘솔에서 편집하지 않는다.")
ABSENT_MGMT = ("management.yaml 이 저장소에 없다. config/management.example.yaml 을 복사해 만든 뒤 "
               "automatic_analysis.report_topic_arn 을 선언하면 편집 대상이 된다.")


class SpecError(ValueError):
    pass


def _row(key, label, description, kind, target, **extra):
    row = {"key": key, "label": label, "description": description, "type": kind,
           "target": target, "min": extra.pop("min", None), "max": extra.pop("max", None),
           "options": None, "apply_mode": extra.pop("apply_mode", "restart"),
           "editable": True, "noneditable_reason": None, "default": None}
    row.update(extra)
    return row


def _locked(key, label, description, reason, target=None):
    row = _row(key, label, description, "locked", target)
    row.update({"editable": False, "noneditable_reason": reason, "apply_mode": "none"})
    return row


def _finite_number(raw):
    return (not isinstance(raw, bool) and isinstance(raw, (int, float))
            and math.isfinite(raw))


def check_number(key, raw, *, positive=False):
    if not _finite_number(raw):
        raise SpecError("%s must be a finite number (boolean is rejected)" % key)
    if raw < 0:
        raise SpecError("%s must not be negative" % key)
    if positive and raw == 0:
        raise SpecError("%s must be greater than 0" % key)
    return raw


def check_sns_arn(key, raw):
    if not isinstance(raw, str) or not SNS_ARN_RE.match(raw.strip()):
        raise SpecError("%s must be a full SNS topic ARN "
                        "(arn:aws:sns:<region>:<12-digit-account>:<name>)" % key)
    return raw.strip()


def check_duration(key, raw):
    if not isinstance(raw, str) or not DURATION_RE.match(raw.strip()):
        raise SpecError("%s must be a Prometheus duration such as 30s, 5m, 1h" % key)
    return raw.strip()


def check_email(key, raw):
    if not isinstance(raw, str) or not EMAIL_RE.match(raw.strip()):
        raise SpecError("%s must be a single email address" % key)
    return raw.strip()


def check_email_list(key, raw):
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list):
        items = [part.strip() if isinstance(part, str) else part for part in raw]
    else:
        raise SpecError("%s must be a list or comma separated string" % key)
    for item in items:
        check_email(key, item)
    if len(set(items)) != len(items):
        raise SpecError("%s must not repeat an address" % key)
    return items


CHECKS = {"number": check_number, "sns_arn": check_sns_arn, "duration": check_duration,
          "email": check_email, "email_list": check_email_list}


def check_value(row, raw):
    kind = row["type"]
    check = CHECKS.get(kind)
    if check is None:
        raise SpecError("%s is not an editable setting" % row["key"])
    if kind == "number":
        return check(row["key"], raw, positive=bool(row.get("positive")))
    return check(row["key"], raw)


def ai_rule_specs(ai_doc) -> list:
    """Rows for thresholds declared under targets[i].metrics[j].rule.

    Empty or missing ``targets`` returns []. Keys absent from the file are not
    emitted, because the writer replaces declared lines and never inserts keys.
    """
    rows = []
    targets = (ai_doc or {}).get("targets")
    if not isinstance(targets, list):
        return rows
    for i, target in enumerate(targets):
        if not isinstance(target, dict):
            continue
        name = target.get("db_identifier") or target.get("server_id") or "target %d" % i
        metrics = target.get("metrics")
        if not isinstance(metrics, list):
            continue
        for j, metric in enumerate(metrics):
            if not isinstance(metric, dict):
                continue
            mid = metric.get("id") or "metric %d" % j
            rule = metric.get("rule")
            if not isinstance(rule, dict):
                continue
            unknown = sorted(set(rule) - set(RULE_KEYS))
            if unknown:
                raise SpecError("ai-trigger-rules.yaml targets[%d].metrics[%d].rule has keys the "
                                "runtime rejects: %s" % (i, j, ", ".join(unknown)))
            base = "targets[%d].metrics[%d].rule" % (i, j)
            for name_key in RULE_KEYS:
                if name_key not in rule:
                    continue
                rows.append(_row(
                    "ai_trigger.%s.%s" % (base, name_key),
                    "%s / %s / %s" % (name, mid, name_key),
                    "AI 트리거 발동 조건. rules.py validate_rule 이 읽는 값이다.",
                    "number", ("yaml", AI_RULES_REL, "%s.%s" % (base, name_key)),
                    positive=name_key in RULE_POSITIVE))
            for locked_key in ("query", "timestamp_query"):
                if locked_key in metric:
                    rows.append(_locked(
                        "ai_trigger.targets[%d].metrics[%d].%s" % (i, j, locked_key),
                        "%s / %s / %s" % (name, mid, locked_key),
                        "이 메트릭이 읽는 PromQL.",
                        "질의는 계정/리전/인스턴스 한정과 dbha 정규 계열 규약에 묶여 있어 자유 편집 대상이 "
                        "아니다(config.py 가 적재 시점에 검증한다).",
                        ("yaml", AI_RULES_REL,
                         "targets[%d].metrics[%d].%s" % (i, j, locked_key))))
    return rows


def workshop_alert_specs(rules_doc) -> list:
    """Rows for alerting/amp-alert-rules-complete.yaml: ``for`` only is editable.

    deploy-all.sh uploads this file verbatim to AMP, so ``for`` reaches the
    deployed rule group as written. expr literals and annotations stay locked.
    """
    rows = []
    groups = (rules_doc or {}).get("groups")
    if not isinstance(groups, list):
        return rows
    for i, group in enumerate(groups):
        if not isinstance(group, dict) or not isinstance(group.get("rules"), list):
            continue
        for j, rule in enumerate(group["rules"]):
            if not isinstance(rule, dict):
                continue
            alert = rule.get("alert") or "rule %d" % j
            base = "groups[%d].rules[%d]" % (i, j)
            if "for" in rule:
                rows.append(_row(
                    "alert_rules.%s.for" % base, "%s / 지속시간(for)" % alert,
                    "경보가 발동하기까지 조건이 연속 유지돼야 하는 시간. AMP 룰 그룹에 그대로 업로드된다.",
                    "duration", ("yaml", WORKSHOP_ALERT_REL, "%s.for" % base),
                    apply_mode="redeploy"))
            if "expr" in rule:
                rows.append(_locked(
                    "alert_rules.%s.expr" % base, "%s / 조건식(expr)" % alert,
                    "경보 조건 PromQL.", LOCKED_EXPR,
                    ("yaml", WORKSHOP_ALERT_REL, "%s.expr" % base)))
            threshold = (rule.get("annotations") or {}) if isinstance(rule.get("annotations"), dict) else {}
            if "threshold" in threshold:
                rows.append(_locked(
                    "alert_rules.%s.annotations.threshold" % base, "%s / 임계치 표기" % alert,
                    "사람이 읽는 임계치 표기.", LOCKED_ANNOTATION,
                    ("yaml", WORKSHOP_ALERT_REL, "%s.annotations.threshold" % base)))
    return rows


def notification_specs(variant, mgmt_doc, mgmt_present, prod_doc) -> list:
    """SNS report topic (both editions) and the subscription inputs per edition."""
    rows = []
    block = (mgmt_doc or {}).get("automatic_analysis") if isinstance(mgmt_doc, dict) else None
    declared = isinstance(block, dict) and "report_topic_arn" in block
    if mgmt_present and declared:
        rows.append(_row(
            "notifications.report_topic_arn", "AI 리포트 SNS 토픽 ARN",
            "임계치 자동분석 리포트를 발행하는 SNS 토픽. deploy-trigger.sh 가 REPORT_TOPIC_ARN "
            "으로 주입하고 trigger/runtime.py 가 publish 한다.",
            "sns_arn", ("yaml", MANAGEMENT_REL, "automatic_analysis.report_topic_arn"),
            apply_mode="redeploy"))
    else:
        rows.append(_locked(
            "notifications.report_topic_arn", "AI 리포트 SNS 토픽 ARN",
            "임계치 자동분석 리포트 발행 토픽.", ABSENT_MGMT,
            ("yaml", MANAGEMENT_REL, "automatic_analysis.report_topic_arn")))
    if variant == "production":
        endpoints = (prod_doc or {}).get("alerting") if isinstance(prod_doc, dict) else None
        if isinstance(endpoints, dict) and "email_endpoints" in endpoints:
            rows.append(_row(
                "alerting.email_endpoints", "알림 구독 이메일",
                "deploy.sh 가 SNS 토픽에 email 프로토콜로 구독시키는 주소 목록.",
                "email_list", ("yaml", PROD_CONFIG_REL, "alerting.email_endpoints"),
                apply_mode="redeploy"))
    else:
        rows.append(_row(
            "env.ALERT_EMAIL", "알림 구독 이메일(워크숍)",
            "deploy-all.sh 가 SNS 토픽 CFN 스택의 AlertEmailEndpoint/CriticalEmailEndpoint 로 넘기는 주소. "
            "비어 있으면 Alertmanager 가 등록되지 않는다.",
            "email", ("env", "ALERT_EMAIL"), apply_mode="redeploy"))
    for row in rows:
        row["note"] = SAVED_NOT_SUBSCRIBED
    return rows
