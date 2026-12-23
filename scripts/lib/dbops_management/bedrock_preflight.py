"""추론 프로파일 사전점검(격리 후보). 읽기 전용 호출만 하고 모델을 호출하지 않는다.

원판 preflight.model 은 model_id 가 ARN 이면 형식만 보고 SKIP 한다 — 프로파일 뒤의
목적지 모델을 확인하지 않으므로 IAM 정책이 맞는지 알 수 없다. 여기서는 AWS 문서가
안내하는 확인 경로(GetInferenceProfile → models[].modelArn)만 쓰고, 확인한 ARN 목록을
provision 으로 넘겨 그 값으로만 정책을 만든다. InvokeModel 은 어떤 경우에도 호출하지 않는다.
"""
from . import bedrock_access
from .errors import DeployError
from .preflight import FAIL, PASS

NAME = "수동 AI 모델"


def _region_of(model_arn):
    matched = bedrock_access.FM_ARN.fullmatch(model_arn)
    return matched.group(1) if matched else "?"


def verify(preflight):
    """manual_ai.enabled=True 경로 전용. 확인된 목적지 모델 ARN 목록 또는 None.

    None 은 '확인하지 못했다'(오프라인/권한/형식 오류) 는 뜻이다. 그 상태에서는
    provision 이 정책을 만들지 못하므로 apply 가 쓰기 0회로 막힌다(fail closed).
    """
    config = preflight.config
    model_id = config["manual_ai"]["model_id"]
    try:
        kind, profile_arn, direct_arn = bedrock_access.classify(config, model_id)
    except DeployError as exc:
        preflight.report.add(NAME, FAIL, exc.message, exc.remedy)
        return None

    if kind == bedrock_access.KIND_FOUNDATION_MODEL:
        identifier = direct_arn.split("foundation-model/", 1)[1]
        document = preflight._json(
            ["aws", "bedrock", "get-foundation-model", "--model-identifier", identifier,
             "--region", config["region"], "--output", "json"],
            NAME,
            "모델 ID 와 리전을 확인하고, 해당 모델 접근 권한(모델 액세스)을 활성화하세요.\n"
            "교차리전 추론 프로파일을 쓰려는 경우라면 프로파일 ARN"
            "(arn:aws:bedrock:<region>:<account>:inference-profile/<id>)을 model_id 에 지정하세요.",
        )
        if document is None:
            return None
        try:
            document = bedrock_access.require_mapping(document, "GetFoundationModel 응답")
        except DeployError as exc:
            preflight.report.add(NAME, FAIL, exc.message, exc.remedy)
            return None
        details = document.get("modelDetails")
        returned = details.get("modelId") if isinstance(details, dict) else None
        if not isinstance(returned, str) or not returned:
            preflight.report.add(
                NAME, FAIL, "GetFoundationModel 응답에 modelDetails.modelId 가 없습니다(모델을 확인하지 못했습니다).",
                "같은 리전에서 aws bedrock get-foundation-model 응답을 확인하세요. 확인되지 않은 모델에는 권한을 만들지 않습니다.",
            )
            return None
        if returned != identifier:
            preflight.report.add(
                NAME, FAIL, "요청한 모델과 응답 modelId 가 다릅니다: 요청 " + identifier + ", 응답 " + returned,
                "model_id 를 응답 값과 일치시키세요.",
            )
            return None
        preflight.report.add(NAME, PASS, returned + " (InvokeModel 은 호출하지 않았습니다)")
        return [direct_arn]

    document = preflight._json(
        ["aws", "bedrock", "get-inference-profile", "--inference-profile-identifier", model_id,
         "--region", config["region"], "--output", "json"],
        NAME,
        "추론 프로파일 ID/ARN 과 호출 리전을 확인하세요. 조회 권한이 없으면 "
        "bedrock:GetInferenceProfile 을 가진 자격증명으로 실행하세요"
        "(목적지 모델을 확인하지 못하면 IAM 정책을 만들지 않습니다 — plan 까지만 진행됩니다).",
    )
    if document is None:
        # _json 이 이미 FAIL(조회 실패) 또는 SKIP(오프라인) 으로 기록했다. 같은 이름으로
        # 한 줄 더 붙이면 FAIL 이 가려지므로 여기서는 아무것도 추가하지 않는다.
        return None
    try:
        verified = bedrock_access.check_profile_document(config, kind, profile_arn, document)
    except DeployError as exc:
        preflight.report.add(NAME, FAIL, exc.message, exc.remedy)
        return None

    regions = sorted({_region_of(arn) for arn in verified})
    preflight.report.add(
        NAME, PASS,
        str(document.get("inferenceProfileId") or model_id) + " — 목적지 리전 " + ", ".join(regions)
        + " 의 모델 " + str(len(verified)) + "개 확인(InvokeModel 은 호출하지 않았습니다)",
    )
    return verified
