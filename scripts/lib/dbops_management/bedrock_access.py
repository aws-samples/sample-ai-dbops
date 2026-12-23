"""Bedrock 모델 호출 권한 해석(격리 후보). 추측으로 권한을 넓히지 않는다.

문제(원판 provision.permission_policy):
  - model_id 가 ARN 이면 그 ARN 하나만 Resource 로 준다. 추론 프로파일 ARN 이면
    프로파일 뒤의 '목적지 리전 파운데이션 모델' 권한이 빠져 InvokeModel/Converse 가
    AccessDenied 로 실패한다(AWS 문서: "When you specify an inference profile in the
    Resource field in the first statement, you must also specify the foundation model
    in each Region associated with it.").
  - model_id 가 문자열이면 foundation-model/<id> 와 inference-profile/<id> 두 ARN 을
    '추정' 해서 넣는다. us./eu./apac. 같은 지역 접두 ID 는 파운데이션 모델 ID 가 아니므로
    그 foundation-model ARN 은 실재하지 않고, 실제로 필요한 목적지 리전 ARN 은 여전히 없다.

해결 원칙(fail-closed):
  - 입력은 기존 manual_ai.model_id 하나뿐이다(새 설정 키를 만들지 않는다).
  - 목적지 모델 ARN 은 추측하지 않는다. 리전 표를 코드에 박지 않고, 사전점검이 온라인에서
    GetInferenceProfile(읽기 전용) 로 받은 models[].modelArn 만 쓴다 — AWS 문서가 안내하는
    확인 경로다. 확인하지 못하면 정책을 만들지 않고 적용을 막는다.
  - Action 은 코드에 고정한다(bedrock:InvokeModel / InvokeModelWithResponseStream).
    설정 값으로 Action 이나 리소스 '종류' 를 바꿀 수 없다 → 임의 AWS 행위 허용 불가.
  - Resource 에 와일드카드를 만들지 않는다. 파티션·리전·계정이 설정과 다르면 거부한다.
  - 파운데이션 모델 statement 에는 bedrock:InferenceProfileArn 조건을 붙여, 그 프로파일을
    경유하지 않는 직접 모델 호출은 허용하지 않는다(AWS 문서가 제시하는 least privilege 방식).
"""
import re

from .errors import DeployError

#: Converse/ConverseStream 도 bedrock:InvokeModel 권한으로 인가된다(API 레퍼런스 명시).
INVOKE_ACTIONS = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
SID_DIRECT = "BedrockInvokeSelectedModelOnly"
SID_PROFILE = "BedrockInvokeSelectedInferenceProfileOnly"
SID_PROFILE_MODELS = "BedrockInvokeProfileDestinationModelsOnly"

KIND_FOUNDATION_MODEL = "foundation-model"
KIND_SYSTEM_PROFILE = "inference-profile"
KIND_APPLICATION_PROFILE = "application-inference-profile"

#: '맨 ID' 가 교차리전 프로파일인지 알아보는 '불완전한' 보조 접두 목록이다. AWS 가 새 지역
#: 접두를 추가할 수 있으므로 완전한 목록이라고 주장하지 않는다. 목록에 없는 접두는 파운데이션
#: 모델로 보고 GetFoundationModel 로 검증되며, 거기서 실패하면 FAIL 로 막힌다(권한이 넓어지는
#: 방향으로는 틀리지 않는다). 확실한 경로는 프로파일 ARN 을 그대로 지정하는 것이다 —
#: ARN 입력은 접두 목록과 무관하게 항상 프로파일로 인식된다.
GEO_PREFIX_HINTS = ("us", "eu", "apac", "jp", "au", "ca", "sa", "mx", "global")
MAX_DESTINATION_MODELS = 32

_REGION = r"[a-z]{2}(?:-[a-z]+)+-\d"
_MODEL_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,190}"
FM_ARN = re.compile(r"arn:aws:bedrock:(" + _REGION + r")::foundation-model/(" + _MODEL_SEGMENT + r")")
SYSTEM_PROFILE_ARN = re.compile(r"arn:aws:bedrock:(" + _REGION + r"):(\d{12}):inference-profile/(" + _MODEL_SEGMENT + r")")
APP_PROFILE_ARN = re.compile(r"arn:aws:bedrock:(" + _REGION + r"):(\d{12}):application-inference-profile/([A-Za-z0-9]{1,64})")
UNSAFE = re.compile(r"[*?\s]")


class ModelAccess:
    """해석 결과. kind 가 프로파일이면 목적지 모델이 확인된 경우에만 만들어진다."""

    def __init__(self, kind, statements, model_id, profile_arn=None, model_arns=(), notes=()):
        self.kind = kind
        self.statements = statements
        self.model_id = model_id
        self.profile_arn = profile_arn
        self.model_arns = list(model_arns)
        self.notes = list(notes)

    @property
    def uses_inference_profile(self):
        return self.kind != KIND_FOUNDATION_MODEL

    @property
    def resources(self):
        values = []
        for statement in self.statements:
            resource = statement["Resource"]
            values.extend(resource if isinstance(resource, list) else [resource])
        return values


def _fail(code, message, remedy=""):
    raise DeployError(code, message, remedy)


def _reject_unsafe(value, label):
    text = str(value)
    if UNSAFE.search(text):
        _fail(
            "bedrock_model_wildcard",
            label + " 에 와일드카드/공백을 쓸 수 없습니다: " + text[:120],
            "모델 ID 또는 추론 프로파일 ARN 을 정확히 하나만 지정하세요(권한을 * 로 넓히지 않습니다).",
        )
    if text.startswith("arn:") and not text.startswith("arn:aws:"):
        _fail(
            "bedrock_partition_unsupported",
            "arn:aws 파티션만 지원합니다: " + text[:120],
            "이 설치기는 aws 파티션 기준으로만 정책을 만듭니다. 다른 파티션에서는 관리자가 검증한 "
            "최소권한 정책을 직접 준비해 역할에 붙이고 --create-iam 없이 실행하세요"
            "(이 도구는 이미 붙어 있는 정책의 내용을 확인하지 않습니다).",
        )
    return text


def classify(config, model_id=None):
    """manual_ai.model_id → (kind, profile_arn, foundation_model_arn). 알 수 없는 형식은 거부한다."""
    if model_id is None:
        model_id = config["manual_ai"]["model_id"]
    model_id = _reject_unsafe(model_id, "manual_ai.model_id")
    region, account = config["region"], config["account_id"]
    if model_id.startswith("arn:"):
        matched = FM_ARN.fullmatch(model_id)
        if matched:
            if matched.group(1) != region:
                _fail(
                    "bedrock_model_region_mismatch",
                    "model_id 의 리전(" + matched.group(1) + ")이 배포 리전(" + region + ")과 다릅니다.",
                    "콘솔은 배포 리전에서 Bedrock 을 호출합니다. 같은 리전의 모델 ARN 을 지정하거나 교차리전 추론 프로파일을 쓰세요.",
                )
            return KIND_FOUNDATION_MODEL, None, model_id
        for pattern, kind in ((SYSTEM_PROFILE_ARN, KIND_SYSTEM_PROFILE), (APP_PROFILE_ARN, KIND_APPLICATION_PROFILE)):
            matched = pattern.fullmatch(model_id)
            if not matched:
                continue
            if matched.group(1) != region:
                _fail(
                    "bedrock_profile_region_mismatch",
                    "추론 프로파일 ARN 의 리전(" + matched.group(1) + ")이 배포 리전(" + region + ")과 다릅니다.",
                    "콘솔이 호출하는 리전(소스 리전)의 프로파일 ARN 을 지정하세요.",
                )
            if matched.group(2) != account:
                _fail(
                    "bedrock_profile_account_mismatch",
                    "추론 프로파일 ARN 의 계정(" + matched.group(2) + ")이 account_id 와 다릅니다.",
                    "다른 계정 리소스에 권한을 주지 않습니다. 같은 계정의 프로파일을 지정하세요.",
                )
            return kind, model_id, None
        _fail(
            "bedrock_model_arn_unsupported",
            "지원하지 않는 Bedrock ARN 형식입니다: " + model_id[:160],
            "foundation-model / inference-profile / application-inference-profile ARN 만 허용합니다"
            "(프롬프트·프로비저닝 처리량 등 다른 리소스 종류로 권한을 넓히지 않습니다).",
        )
    if "." in model_id and model_id.split(".")[0] in GEO_PREFIX_HINTS:
        return KIND_SYSTEM_PROFILE, "arn:aws:bedrock:" + region + ":" + account + ":inference-profile/" + model_id, None
    return KIND_FOUNDATION_MODEL, None, "arn:aws:bedrock:" + region + "::foundation-model/" + model_id


def require_mapping(document, label):
    """CLI 응답은 JSON 객체여야 한다. 목록·문자열·None 을 관대하게 받아들이지 않는다."""
    if not isinstance(document, dict):
        _fail(
            "bedrock_profile_response_invalid",
            label + " 이 JSON 객체가 아닙니다(형식: " + type(document).__name__ + ").",
            "같은 리전에서 응답을 직접 확인하세요. 계약과 다른 응답으로는 권한을 만들지 않습니다.",
        )
    return document


def _require_text(document, key, label):
    """계약상 필수인 문자열 필드. 누락·null·빈값·타입오류를 모두 거부한다."""
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        _fail(
            "bedrock_profile_response_incomplete",
            label + " 응답의 " + key + " 가 없거나 비어 있습니다(값: " + repr(value)[:60] + ").",
            "AWS 문서의 응답 계약(status/type/inferenceProfileArn/models)을 만족하는 응답에서만 권한을 만듭니다.",
        )
    return value


def validate_model_arns(values, source):
    """GetInferenceProfile 응답의 models[].modelArn 검증. 느슨하게 받아들이지 않는다."""
    if not isinstance(values, (list, tuple)) or not values:
        _fail(
            "bedrock_profile_models_invalid",
            source + " 가 비어 있습니다(목적지 파운데이션 모델을 확인할 수 없음).",
            "aws bedrock get-inference-profile 응답의 models[].modelArn 을 확인하세요.",
        )
    if len(values) > MAX_DESTINATION_MODELS:
        _fail(
            "bedrock_profile_models_too_many",
            source + " 항목이 " + str(len(values)) + "개로 상한(" + str(MAX_DESTINATION_MODELS) + ")을 넘습니다.",
            "목적지 리전이 이보다 많은 프로파일(예: Global)은 이 설치기가 자동으로 정책을 만들지 않습니다. "
            "지역(US/EU/APAC 등) 프로파일을 쓰거나, 관리자가 검증한 최소권한 정책을 직접 준비해 "
            "역할에 붙이고 --create-iam 없이 실행하세요"
            "(이 도구는 이미 붙어 있는 정책의 내용을 확인하지 않습니다).",
        )
    cleaned = []
    for item in values:
        if not isinstance(item, str):
            _fail("bedrock_profile_models_invalid", source + " 에 문자열이 아닌 값이 있습니다.", "모델 ARN 문자열만 허용합니다.")
        text = _reject_unsafe(item, source)
        if not FM_ARN.fullmatch(text):
            _fail(
                "bedrock_profile_models_invalid",
                source + " 항목이 파운데이션 모델 ARN 형식이 아닙니다: " + text[:160],
                "arn:aws:bedrock:<region>::foundation-model/<model-id> 형식만 허용합니다.",
            )
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


def check_profile_document(config, kind, profile_arn, document):
    """GetInferenceProfile 응답이 '우리가 물어본 그 프로파일' 인지 확인하고 목적지 ARN 을 돌려준다.

    status/type/inferenceProfileArn 은 계약상 필수다 — 누락·null·빈값·타입오류를 '확인됨' 으로
    취급하지 않는다(누락을 허용하면 검증을 건너뛴 응답으로 정책이 만들어진다).
    """
    label = "GetInferenceProfile"
    document = require_mapping(document, label + " 응답")
    status = _require_text(document, "status", label)
    if status != "ACTIVE":
        _fail(
            "bedrock_profile_not_active",
            "추론 프로파일 상태가 ACTIVE 가 아닙니다: " + status,
            "ACTIVE 인 프로파일을 지정하세요(상태 미확인 상태로는 권한을 만들지 않습니다).",
        )
    expected_type = {KIND_SYSTEM_PROFILE: "SYSTEM_DEFINED", KIND_APPLICATION_PROFILE: "APPLICATION"}[kind]
    actual_type = _require_text(document, "type", label)
    if actual_type != expected_type:
        _fail(
            "bedrock_profile_type_mismatch",
            "추론 프로파일 종류가 ARN 형식과 다릅니다: 응답 " + actual_type + ", 기대 " + expected_type + ".",
            "system-defined 프로파일은 inference-profile/, 애플리케이션 프로파일은 application-inference-profile/ ARN 으로 지정하세요.",
        )
    answered = _require_text(document, "inferenceProfileArn", label)
    pattern = SYSTEM_PROFILE_ARN if kind == KIND_SYSTEM_PROFILE else APP_PROFILE_ARN
    matched = pattern.fullmatch(answered)
    if not matched:
        _fail(
            "bedrock_profile_identity_mismatch",
            "응답의 inferenceProfileArn 형식을 인정할 수 없습니다: " + answered[:160],
            "같은 리전·계정의 추론 프로파일인지 확인하세요.",
        )
    if (matched.group(1), matched.group(2)) != (config["region"], config["account_id"]):
        _fail(
            "bedrock_profile_identity_mismatch",
            "응답의 프로파일 리전/계정이 배포 설정과 다릅니다: " + answered[:160],
            "배포 리전(" + config["region"] + ")·계정(" + config["account_id"] + ") 의 프로파일을 지정하세요.",
        )
    if answered != profile_arn:
        _fail(
            "bedrock_profile_identity_mismatch",
            "요청한 프로파일과 응답 ARN 이 다릅니다: 요청 " + profile_arn + ", 응답 " + answered,
            "model_id 를 응답 ARN 과 일치시키세요(다른 프로파일에 권한을 주지 않습니다).",
        )
    models = document.get("models")
    if models is None:
        models = []
    if not isinstance(models, list):
        _fail(
            "bedrock_profile_response_invalid",
            label + " 응답의 models 가 목록이 아닙니다(형식: " + type(models).__name__ + ").",
            "models 는 모델 객체의 목록이어야 합니다(AWS 응답 계약).",
        )
    arns = []
    for entry in models:
        if not isinstance(entry, dict):
            _fail(
                "bedrock_profile_response_invalid",
                label + " 응답의 models 항목이 객체가 아닙니다(형식: " + type(entry).__name__ + ").",
                "models[].modelArn 구조를 가진 응답에서만 권한을 만듭니다.",
            )
        arns.append(entry.get("modelArn"))
    return validate_model_arns(arns, label + " models[].modelArn")


def _profile_statements(profile_arn, model_arns):
    return [
        {"Sid": SID_PROFILE, "Effect": "Allow", "Action": list(INVOKE_ACTIONS), "Resource": [profile_arn]},
        {
            "Sid": SID_PROFILE_MODELS,
            "Effect": "Allow",
            "Action": list(INVOKE_ACTIONS),
            "Resource": sorted(model_arns),
            "Condition": {"StringEquals": {"bedrock:InferenceProfileArn": profile_arn}},
        },
    ]


def resolve(config, verified_model_arns=None):
    """manual_ai 설정(+사전점검이 확인한 목적지 ARN) → ModelAccess.

    프로파일인데 목적지가 확인되지 않았으면 DeployError 로 막는다(조용한 성공 금지).
    manual_ai.enabled=False 면 None(= Bedrock 권한 없음).
    """
    if not config.manual_ai_enabled:
        return None
    model_id = config["manual_ai"]["model_id"]
    kind, profile_arn, direct_arn = classify(config, model_id)
    if kind == KIND_FOUNDATION_MODEL:
        return ModelAccess(
            kind,
            [{"Sid": SID_DIRECT, "Effect": "Allow", "Action": list(INVOKE_ACTIONS), "Resource": [direct_arn]}],
            model_id,
            model_arns=[direct_arn],
            notes=["직접 파운데이션 모델 호출 — 추론 프로파일을 경유하지 않습니다."],
        )
    if not verified_model_arns:
        _fail(
            "bedrock_profile_models_unresolved",
            "추론 프로파일(" + kind + ")의 목적지 파운데이션 모델이 확인되지 않아 권한을 만들 수 없습니다: " + str(model_id)[:120],
            "프로파일 호출에는 목적지 리전 모델 권한도 필요합니다(이 설치기는 리전을 추측하지 않습니다).\n"
            "클라우드 접근이 가능한 환경에서 --offline 없이 실행하면 사전점검이 다음을 읽어 자동으로 반영합니다:\n"
            "  aws bedrock get-inference-profile --inference-profile-identifier "
            + str(model_id) + " --region " + config["region"] + " --query 'models[].modelArn'\n"
            "해당 자격증명에 bedrock:GetInferenceProfile 권한이 필요합니다.",
        )
    verified = validate_model_arns(verified_model_arns, "확인된 목적지 모델 ARN")
    return ModelAccess(
        kind, _profile_statements(profile_arn, verified), model_id,
        profile_arn=profile_arn, model_arns=verified,
        notes=["목적지 모델 " + str(len(verified)) + "개를 GetInferenceProfile 로 확인했습니다."],
    )
