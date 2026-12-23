"""
워크플로 단계 Lambda 진입점. Step Functions 가 {"step": "<이름>", ...} 로 호출한다.
"""

import json
import logging

import context
import finalize
import healthcheck
import intake
import mitigation
import reasoning

logger = logging.getLogger()
logger.setLevel(logging.INFO)

STEPS = {
    "intake": intake.handler,
    "hc_check": healthcheck.run_check,
    "hc_summarize": healthcheck.summarize,
    "context": context.collect,
    "hypothesize_input": reasoning.hypothesize_input,
    "parse_hypotheses": reasoning.parse_hypotheses,
    "verify_valid": reasoning.verify_valid,
    "reverify_check": reasoning.reverify_check,
    "reverify_merge": reasoning.reverify_merge,
    "judge_input": reasoning.judge_input,
    "parse": finalize.parse,
    "gate": mitigation.gate,
    "register_approval": mitigation.register_approval,
    "expire_approval": mitigation.expire_approval,
    "action_check": mitigation.action_check,
    "postcheck_input": mitigation.postcheck_input,
    "verify": mitigation.verify,
    "report": finalize.report,
    "fail": finalize.fail,
}


def lambda_handler(event: dict, context) -> dict:
    step = event.get("step", "")
    logger.info(json.dumps({"step": step, "incident_id": event.get("incident_id")}))
    fn = STEPS.get(step)
    if not fn:
        raise ValueError(f"알 수 없는 단계: {step}")
    return fn(event)
