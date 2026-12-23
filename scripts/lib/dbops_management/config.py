"""추가 배포 입력 설정. 계정·리전·네임스페이스·클러스터·AMP·모델은 '명시 전용'이다.

암묵적 기본값을 만들지 않는 이유: 이 도구는 이미 운영 중인 Workshop/Production
클러스터에 리소스를 '추가'한다. 추측된 기본값은 다른 환경에 배포될 수 있다.
"""
import re

from .errors import DeployError

EDITIONS = {
    # edition → (기본 네임스페이스, 스테이징 소스 디렉터리)
    "workshop": ("observability", "workshop"),
    "production": ("db-monitoring", "production"),
}

#: 지표(증거) 백엔드 선택 — management.yaml 최상위의 단일 진실원천.
#: 값 이름은 deploy.sh 의 backend.type 과 같게 둔다(managed|eks). 키가 없으면 managed 이므로
#: 이미 운영 중인 설치의 설정 파일과 렌더 결과는 그대로다. 같은 키를 diagnosis 블록에
#: 다시 쓰면 선택이 둘로 갈리므로 거부한다(설치·진단·상태 조회가 한 선택을 따른다).
METRICS_BACKENDS = ("managed", "eks")
DEFAULT_METRICS_BACKEND = "managed"
#: managed 선택에서만 필요한 키. eks 선택에서는 '적으면 실패' 다(빈 값 통과 경로를 두지 않는다).
MANAGED_ONLY_KEYS = ("amp_workspace_id",)

REQUIRED = (
    "edition",
    "account_id",
    "region",
    "namespace",
    "eks_cluster_name",
    "amp_workspace_id",
    "service_account",
    "role_arn",
    "storage_class",
    "state_storage",
)

PATTERNS = {
    "account_id": r"\d{12}",
    "region": r"[a-z]{2}(-[a-z]+)+-\d",
    "namespace": r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?",
    "eks_cluster_name": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}",
    "amp_workspace_id": r"ws-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    "service_account": r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?",
    "storage_class": r"[a-z0-9]([a-z0-9.-]{0,61}[a-z0-9])?",
    "state_storage": r"[1-9]\d{0,3}(Mi|Gi)",
    "ecr_repository": r"[a-z0-9]([a-z0-9._/-]{0,254})",
}

IMAGE_DIGEST = re.compile(r"[0-9A-Za-z._/:-]+@sha256:[0-9a-f]{64}")
ROLE_ARN = re.compile(r"arn:aws(-[a-z]+)*:iam::(\d{12}):role/[\w+=,.@/-]{1,512}")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,255}|arn:aws(-[a-z]+)*:bedrock:[a-z0-9-]+:(\d{12})?:[\w./:-]{1,1024}")


# ── 진단 백엔드(diagnosis.py) 계약 ─────────────────────────────────────
# flat 키만 허용하고, 그 밖의 키는 백엔드가 거부한다(중첩 amp/model/managed_by/manual_ai_enabled 금지).
# 아래 4개는 배포 설정에서 주입되므로 management.yaml 의 diagnosis 블록에는 targets 와 선택 노브만 쓰면 된다.
DIAGNOSIS_INJECTED = ("account_id", "region", "amp_workspace_id", "model_id")
DIAGNOSIS_OPTIONAL = (
    "schema_version",
    "label_allowlist",
    "freshness_seconds",
    "alert_freshness_seconds",
    "max_output_chars",
    "max_tokens",
    "timeout_seconds",
    "max_body_bytes",
    "rate_limit_per_minute",
    "max_question_chars",
    "max_firing_alerts",
    "verify_account",
    "fleet",
    # fleet 백엔드의 평면 선택 노브(기본값은 백엔드가 가짐 — 설치기는 적힌 값만 전달).
    "fleet_max_targets",
    "fleet_max_queries",
    "fleet_rate_weight",
    "fleet_max_evidence_chars",
    "fleet_deadline_seconds",
)
#: 위 노브는 모두 '0 보다 큰 정수' 로만 검증한다(상한은 백엔드 기본값이 결정).
DIAGNOSIS_FLEET_KNOBS = (
    "fleet_max_targets", "fleet_max_queries", "fleet_rate_weight",
    "fleet_max_evidence_chars", "fleet_deadline_seconds",
)
DIAGNOSIS_ENGINES = ("mysql", "postgresql", "redis", "sqlserver", "oracle", "dynamodb")
#: 백엔드 모듈(diagnosis.py)의 _METRICS_BACKENDS 와 같은 값. 선택은 최상위에서만 한다.
DIAGNOSIS_METRICS_BACKENDS = METRICS_BACKENDS
DIAGNOSIS_DEFAULT_METRICS_BACKEND = DEFAULT_METRICS_BACKEND
#: eks 선택에서만 쓰는 클러스터 내 Prometheus 주소 키(managed 에서 적으면 실패).
PROMETHEUS_KEYS = ("prometheus_namespace", "prometheus_service", "prometheus_port")
DIAGNOSIS_PROMETHEUS_KEYS = PROMETHEUS_KEYS
#: Helm 릴리스 prometheus + prometheus-community/prometheus 차트의 Service 와 기본 포트.
DEFAULT_PROMETHEUS_SERVICE = "prometheus-server"
DEFAULT_PROMETHEUS_PORT = 80
DIAGNOSIS_DEFAULT_PROMETHEUS_SERVICE = DEFAULT_PROMETHEUS_SERVICE
DIAGNOSIS_DEFAULT_PROMETHEUS_PORT = DEFAULT_PROMETHEUS_PORT
K8S_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# 라벨 축은 배포가 보장하는 신원 라벨만 허용한다(백엔드 _KNOWN_LABEL_NAMES 와 동일).
# db_identifier 는 ai-agent 설정/리포트 필드이고 메트릭 라벨이 아니므로 DB 축으로 쓰지 않는다.
DIAGNOSIS_LABEL_NAMES = (
    "account_id", "region", "namespace", "job", "instance", "db_instance", "db_engine",
    "table_name",
)
# 레플리카/스케줄링 축 — 고정하면 중복 집계가 되살아나므로 백엔드가 거부한다.
DIAGNOSIS_REPLICA_LABELS = ("pod", "node", "container", "endpoint", "pod_template_hash")
DIAGNOSIS_TARGET_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
#: target 최상위 허용 키. cloudwatch_db_instance_identifier 는 AMP 라벨(db_instance)과 별개로
#: CloudWatch AWS/RDS 차원(DBInstanceIdentifier)을 '명시' 하는 키다 — 설치기가 라벨에서 유추하지 않는다.
DIAGNOSIS_TARGET_KEYS = ("id", "engine", "labels", "cloudwatch_db_instance_identifier")
#: RDS DBInstanceIdentifier 규칙(영문자 시작, 영숫자/하이픈, 연속·끝 하이픈 금지, 1~63자).
RDS_DB_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9]*(-[A-Za-z0-9]+)*")
#: fleet 블록 허용 키(모집단 전달용). inventory 는 [{id, engine}] 목록이다.
DIAGNOSIS_FLEET_KEYS = ("inventory",)
DIAGNOSIS_FLEET_ITEM_KEYS = ("id", "engine")
DIAGNOSIS_LABEL_VALUE = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
#: 설치기가 diagnosis.json 에 '명시적으로' 써 주는 기본값(백엔드 기본값과 같은 값).
DIAGNOSIS_APPLIED_DEFAULTS = {"freshness_seconds": 120, "verify_account": True}
DIAGNOSIS_NUMBER_KEYS = ("freshness_seconds", "alert_freshness_seconds", "timeout_seconds")
DIAGNOSIS_INT_RANGES = {
    "max_output_chars": (200, 200000),
    "max_tokens": (64, 32000),
    "max_body_bytes": (4096, 64 * 1024 * 1024),
    "rate_limit_per_minute": (1, 600),
    "max_question_chars": (10, 20000),
    "max_firing_alerts": (1, 100),
}

# ── 자동 분석/실행 이력 연결(automatic_analysis) ────────────────────────
# 키 집합은 trigger 쪽 설치기가 읽던 것과 같다(그 설치기는 이 저장소에 없다).
# 설치기는 이 중 '콘솔이 실행 이력을 읽는 데 필요한' 3개만 사용하고, 나머지는 그대로 둔다
# (한 파일에서 설정 출처를 모으되, 오타를 은폐하지 않도록 알 수 없는 키는 거부한다).
# trigger_namespace / trigger_config_dir 는 trigger 쪽 설치기만 쓰는 키다 — 여기서는 보관만 한다.
AUTOMATIC_ANALYSIS_KEYS = (
    "aws_region",
    "aiops_approval_table",
    "aiops_execution_journal_log_group",
    "console_execution_region",
    "harness_id",
    "trigger_image",
    "trigger_role_arn",
    "amp_endpoint",
    "report_topic_arn",
    "trigger_cluster_name",
    "trigger_remote_readonly_ack",
    "trigger_namespace",
    "trigger_config_dir",
)
#: ai-agent/tools/execution_journal.py 의 DEFAULT_LOG_GROUP 과 같은 값(저널 기본 로그그룹).
DEFAULT_JOURNAL_LOG_GROUP = "/aiops/action-executions"
APPROVAL_TABLE = re.compile(r"[A-Za-z0-9_.-]{3,255}")
#: ai-agent/setup/deploy-trigger.sh 의 HARNESS_ID 검증식과 같은 AgentCore Runtime ARN 형식.
#: trigger_remote_readonly_ack 는 '원격 report_only 승인' 값으로, 운영자가 지정한 이 ARN
#: 문자열과 글자 그대로 같아야 한다(설치기가 대신 만들어 넣지 않는다).
AGENTCORE_RUNTIME_ARN = re.compile(r"arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:[0-9]{12}:runtime/.+")
LOG_GROUP = re.compile(r"/[A-Za-z0-9_./#-]{1,511}")

DEFERRED = "DEFERRED"
#: 신규 설치(클러스터/AMP/역할/이미지를 아직 만들지 않은 상태)에서만 자리표시자를 허용하는 키.
#: plan(오프라인 사전점검)은 통과하지만 apply 는 실제 값이 들어와야만 진행한다.
DEFERRABLE = ("eks_cluster_name", "amp_workspace_id", "role_arn", "image")


class Config:
    """검증 완료된 배포 입력. 생성 이후 값이 바뀌지 않는다."""

    def __init__(self, values):
        self.values = dict(values)

    def __getitem__(self, key):
        return self.values[key]

    def get(self, key, default=None):
        return self.values.get(key, default)

    @property
    def deferred(self):
        """apply 전에 실제 값으로 치환해야 하는 키 목록(신규 설치 경로)."""
        return [key for key in DEFERRABLE if str(self.values.get(key)) == DEFERRED]

    @property
    def manual_ai_enabled(self):
        return bool(self.values["manual_ai"]["enabled"])

    @property
    def metrics_backend(self):
        """설치·진단·상태 조회가 함께 따르는 지표 백엔드(managed|eks). 적지 않으면 managed.

        diagnosis 블록이 아니라 최상위에서만 읽는다 — manual_ai.enabled: false(UI 만 기동)
        에서도 같은 선택이 적용돼야 하기 때문이다.
        """
        return self.values.get("metrics_backend", DEFAULT_METRICS_BACKEND)

    @property
    def prometheus(self):
        """eks 선택의 클러스터 내 Prometheus 주소 조각(namespace, service, port).

        managed 면 None 이다 — 호출자가 '선택이 무엇인지' 를 보고 분기하게 한다.
        """
        if self.metrics_backend != "eks":
            return None
        return {
            "namespace": self.values["prometheus_namespace"],
            "service": self.values.get(
                "prometheus_service", DEFAULT_PROMETHEUS_SERVICE),
            "port": self.values.get("prometheus_port", DEFAULT_PROMETHEUS_PORT),
        }

    #: 호출부 호환 별칭(선택의 출처는 위 두 프로퍼티 하나뿐이다).
    @property
    def diagnosis_metrics_backend(self):
        return self.metrics_backend

    @property
    def diagnosis_prometheus(self):
        return self.prometheus

    @property
    def diagnosis_query_endpoint(self):
        """진단이 실제로 질의할 주소(표시·요약용). 이름에서만 만든다."""
        prometheus = self.prometheus
        if prometheus is None:
            return self.amp_query_url
        host = "{service}.{namespace}.svc.cluster.local".format(**prometheus)
        if prometheus["port"] == DEFAULT_PROMETHEUS_PORT:
            return "http://" + host
        return "http://" + host + ":" + str(prometheus["port"])

    def _require_managed(self, what):
        """AMP 주소/ARN 요구를 eks 선택에서 막는다(쓰지 않는 자원을 조용히 참조하지 않는다)."""
        if self.metrics_backend != DEFAULT_METRICS_BACKEND:
            _fail(
                "amp_not_selected",
                "metrics_backend: " + self.metrics_backend + " 설치에서 " + what + " 를 요구했습니다.",
                "이 설치는 AMP 를 쓰지 않습니다(워크스페이스 ID 가 없습니다). "
                "AMP 로 읽으려면 최상위 metrics_backend 를 managed 로 두고 amp_workspace_id 를 적으세요.",
            )

    @property
    def amp_workspace_arn(self):
        self._require_managed("amp_workspace_arn")
        return "arn:aws:aps:{region}:{account}:workspace/{ws}".format(
            region=self["region"], account=self["account_id"], ws=self["amp_workspace_id"]
        )

    @property
    def amp_query_url(self):
        self._require_managed("amp_query_url")
        return "https://aps-workspaces.{region}.amazonaws.com/workspaces/{ws}".format(
            region=self["region"], ws=self["amp_workspace_id"]
        )

    @property
    def cluster_arn(self):
        return "arn:aws:eks:{region}:{account}:cluster/{name}".format(
            region=self["region"], account=self["account_id"], name=self["eks_cluster_name"]
        )

    @property
    def ecr_registry(self):
        return "{account}.dkr.ecr.{region}.amazonaws.com".format(account=self["account_id"], region=self["region"])

    @property
    def ownership_tags(self):
        return dict(self.values["ownership_tags"])

    @property
    def cloudwatch_mapped_targets(self):
        """CloudWatch AWS/RDS 차원이 '명시된' 대상 목록 [(id, DBInstanceIdentifier)].

        매핑이 없는 대상은 비워 둔다(설치기가 db_instance 라벨에서 유추하지 않는다 →
        백엔드에서 'unknown' 으로 남는다). 런타임 CloudWatch 권한 조건도 이 목록이다.
        """
        pairs = []
        for target in self.values["diagnosis"].get("targets") or []:
            identifier = target.get("cloudwatch_db_instance_identifier")
            if identifier:
                pairs.append((target["id"], identifier))
        return pairs

    @property
    def fleet_inventory(self):
        """fleet 비교 모집단 [{id, engine}]. 설정하지 않으면 빈 목록(UI 는 '미구성')."""
        fleet = self.values["diagnosis"].get("fleet") or {}
        return [dict(item) for item in (fleet.get("inventory") or [])]

    @property
    def automatic_analysis(self):
        return dict(self.values.get("automatic_analysis") or {})

    @property
    def execution_region(self):
        """실행 이력(저널/승인)을 읽을 리전. console_execution_region 이 우선."""
        block = self.automatic_analysis
        return str(block.get("console_execution_region") or block.get("aws_region") or "")

    @property
    def approval_table(self):
        """승인 테이블 이름. 기본값을 쓰지 않는다(틀린 테이블의 빈 응답 = '승인 없음' 오독)."""
        return str(self.automatic_analysis.get("aiops_approval_table") or "")

    @property
    def journal_log_group(self):
        return str(self.automatic_analysis.get("aiops_execution_journal_log_group") or DEFAULT_JOURNAL_LOG_GROUP)

    @property
    def execution_history_enabled(self):
        """콘솔이 실행 이력을 '읽을 수 있는' 구성인지. 둘 중 하나라도 없으면 UI 는 '확인 불가' 로 표시한다."""
        return bool(self.execution_region and self.approval_table)

    @property
    def source_dir_name(self):
        return EDITIONS[self["edition"]][1]


def _fail(code, message, remedy):
    raise DeployError(code, message, remedy)


def _check_pattern(key, value):
    pattern = PATTERNS.get(key)
    if pattern and not re.fullmatch(pattern, str(value)):
        _fail(
            "invalid_" + key,
            key + " 값의 형식이 올바르지 않습니다: " + repr(value),
            key + " 는 정규식 " + pattern + " 를 만족해야 합니다.",
        )


def load(document):
    """dict(설정 파일 파싱 결과) → Config. 파일 I/O 는 호출자가 한다."""
    if not isinstance(document, dict):
        _fail("invalid_config", "설정 파일의 최상위는 매핑이어야 합니다.", "config/management.example.yaml 를 복사해 수정하세요.")

    values = dict(document)
    # 백엔드 선택을 가장 먼저 본다 — 어떤 키가 '필수' 인지가 이 선택으로 갈린다.
    backend = _validate_metrics_backend(values)
    required = REQUIRED if backend == DEFAULT_METRICS_BACKEND else tuple(
        key for key in REQUIRED if key not in MANAGED_ONLY_KEYS)
    missing = [key for key in required if not values.get(key)]
    if missing:
        _fail(
            "missing_required",
            "필수 설정이 비어 있습니다: " + ", ".join(missing),
            "이 도구는 기본값을 추측하지 않습니다. config 파일에 값을 명시하세요.",
        )

    if values["edition"] not in EDITIONS:
        _fail("invalid_edition", "edition 은 workshop|production 중 하나여야 합니다.", "스테이징된 소스 트리와 네임스페이스 기본값이 여기서 갈립니다.")

    deferred = [key for key in DEFERRABLE if str(values.get(key)) == DEFERRED]
    if deferred and not values.get("bootstrap"):
        _fail(
            "deferred_not_allowed",
            "자리표시자 DEFERRED 를 쓴 키가 있습니다: " + ", ".join(deferred),
            "신규 설치(클러스터/AMP/역할/이미지 미생성) 경로에서만 허용합니다. config 에 bootstrap: true 를 명시하세요.\n"
            "그 경우에도 apply 는 --eks-cluster-name/--amp-workspace-id/--role-arn/--image 로 실제 값을 받아야 진행합니다.",
        )

    for key in PATTERNS:
        if values.get(key) and key not in deferred:
            _check_pattern(key, values[key])

    expected_namespace = EDITIONS[values["edition"]][0]
    if values["namespace"] != expected_namespace and not values.get("allow_foreign_namespace"):
        _fail(
            "namespace_mismatch",
            "{edition} 의 기존 모니터링 네임스페이스는 {expected} 인데 {given} 이 지정되었습니다.".format(
                edition=values["edition"], expected=expected_namespace, given=values["namespace"]
            ),
            "기존 네임스페이스를 쓰려면 namespace: " + expected_namespace + " 로 고치세요.\n"
            "의도적으로 다른 네임스페이스에 배포하려면 allow_foreign_namespace: true 를 명시하세요(네임스페이스는 이 도구가 만들지 않습니다).",
        )

    if "role_arn" in deferred:
        pass
    elif not ROLE_ARN.fullmatch(str(values["role_arn"])):
        _fail("invalid_role_arn", "role_arn 이 IAM 역할 ARN 형식이 아닙니다.", "arn:aws:iam::<account>:role/<name> 형식으로 지정하세요(역할은 이 도구가 만들지 않습니다).")
    elif ROLE_ARN.fullmatch(str(values["role_arn"])).group(2) != values["account_id"]:
        _fail("role_account_mismatch", "role_arn 의 계정이 account_id 와 다릅니다.", "같은 계정의 IRSA 역할을 지정하세요.")

    image = values.get("image")
    if image == DEFERRED and "image" in deferred:
        image = ""
        values["image"] = DEFERRED
    elif image and not IMAGE_DIGEST.fullmatch(str(image)):
        _fail("invalid_image", "image 는 불변 digest 참조여야 합니다: <repo>@sha256:<64hex>", "태그 참조(:latest 등)는 허용하지 않습니다. build-image 로 digest 를 얻거나 digest 를 직접 지정하세요.")
    if not image and values.get("image") != DEFERRED and not values.get("ecr_repository"):
        _fail("missing_image_source", "image(digest) 또는 ecr_repository 중 하나는 필요합니다.", "이미지를 직접 빌드하려면 ecr_repository 를, 이미 푸시된 이미지를 쓰려면 image 를 지정하세요.")

    manual = values.get("manual_ai")
    if not isinstance(manual, dict) or "enabled" not in manual:
        _fail(
            "missing_manual_ai",
            "manual_ai.enabled 를 명시해야 합니다(수동 AI 진단 포함 여부).",
            "manual_ai:\n  enabled: true\n  model_id: <Bedrock 모델 ID 또는 추론 프로파일 ARN>\n"
            "끄려면 enabled: false 와 disabled_reason 을 함께 적으세요. 그때 status 는 '미완료(의도적 비활성)' 로 보고합니다.",
        )
    if manual["enabled"]:
        model_id = manual.get("model_id")
        if not model_id or not MODEL_ID.fullmatch(str(model_id)):
            _fail(
                "missing_model_id",
                "manual_ai.enabled: true 인데 model_id 가 없거나 형식이 올바르지 않습니다.",
                "모델은 기본값을 추측하지 않습니다. Bedrock 모델 ID 또는 추론 프로파일 ARN 을 명시하세요.",
            )
    elif not manual.get("disabled_reason"):
        _fail(
            "missing_disabled_reason",
            "manual_ai.enabled: false 는 disabled_reason 과 함께만 허용합니다.",
            "모델 미선정으로 끄는 경우에도 이유를 남기세요. 이 배포는 '완료' 가 아니라 '수동 AI 미구성' 으로 보고됩니다.",
        )

    tags = values.get("ownership_tags")
    if not isinstance(tags, dict) or not tags.get("dbops.aws/component") or not tags.get("dbops.aws/environment"):
        _fail(
            "missing_ownership_tags",
            "ownership_tags 에 dbops.aws/component 와 dbops.aws/environment 가 필요합니다.",
            "ownership_tags:\n  dbops.aws/component: management-console\n  dbops.aws/environment: " + str(values.get("edition", "workshop")) + "\n"
            "기존 리소스를 갱신할 때 '우리가 만든 리소스' 인지 이 태그로 확인합니다.",
        )

    rds = values.get("verify_rds_identifiers") or []
    if not isinstance(rds, list) or any(not isinstance(item, str) or not item for item in rds):
        _fail("invalid_verify_rds", "verify_rds_identifiers 는 문자열 목록이어야 합니다.", "확인하지 않으려면 빈 목록([])으로 두세요.")

    values["diagnosis"] = _validate_diagnosis(values.get("diagnosis"), values)
    values["automatic_analysis"] = _validate_automatic_analysis(values.get("automatic_analysis"))

    values.setdefault("bootstrap", False)
    values.setdefault("ecr_repository", "")
    values.setdefault("image", "")
    values.setdefault("verify_rds_identifiers", [])
    values.setdefault("allow_foreign_namespace", False)
    values.setdefault("console_port", 8765)
    if values["console_port"] != 8765:
        _fail("invalid_port", "console_port 는 8765 로 고정입니다(포트포워드 안내·Origin 검증과 묶여 있습니다).", "8765 로 두세요.")
    return Config(values)


def _validate_diagnosis(diagnosis, values):
    """진단 백엔드 계약(flat 키 전용)에 맞는지 검사한다.

    배포 도구는 account_id/region/amp_workspace_id/model_id 를 주입하므로
    management.yaml 에는 targets 와 선택 노브만 적는다. 알 수 없는 키는 즉시 실패한다
    (백엔드가 거부하는 설정을 '배포 성공' 으로 넘기지 않기 위해).

    target 은 id/engine/labels 세 키만 받고, id 는 중복 없는 명시 값이어야 한다
    (UI/CLI 가 대상을 id 로 지목하므로 설치기가 임의로 만들어 주지 않는다).
    """
    if diagnosis is None:
        diagnosis = {}
    if not isinstance(diagnosis, dict):
        _fail("invalid_diagnosis_config", "diagnosis 는 매핑이어야 합니다.", "diagnosis: {targets: [...]} 형태로 적으세요.")

    # 선택은 최상위에만 둔다 — 같은 키를 여기에 또 쓰면 두 곳이 갈릴 수 있으므로,
    # '알 수 없는 키' 로 뭉뚱그리지 않고 어디에 적어야 하는지 가리켜 거부한다.
    duplicated = [key for key in ("metrics_backend",) + PROMETHEUS_KEYS if key in diagnosis]
    if duplicated:
        _fail(
            "diagnosis_metrics_backend_duplicate",
            "diagnosis 블록에 지표 백엔드 선택 키가 있습니다: " + ", ".join(duplicated),
            "선택은 설정 파일 최상위 metrics_backend(managed|eks) 와 prometheus_* 에만 적습니다. "
            "두 곳에 적으면 설치·진단·상태 조회가 서로 다른 저장소를 볼 수 있어 거부합니다.",
        )

    allowed = set(DIAGNOSIS_OPTIONAL) | set(DIAGNOSIS_INJECTED) | {"targets"}
    unknown = sorted(set(diagnosis) - allowed)
    if unknown:
        _fail(
            "diagnosis_unknown_keys",
            "진단 설정에 백엔드가 거부하는 키가 있습니다: " + ", ".join(unknown),
            "허용 키는 targets 와 " + ", ".join(DIAGNOSIS_OPTIONAL) + " 뿐입니다(중첩 amp/model/manual_ai_enabled 금지).",
        )
    # eks 선택이면 amp_workspace_id 는 값이 무엇이든(상위 설정과 같든 다르든) 쓰지 않는
    # 키이므로, 주입 일치 검사보다 앞에서 거부해야 메시지가 정확하다.
    if values.get("metrics_backend", DEFAULT_METRICS_BACKEND) != DEFAULT_METRICS_BACKEND and "amp_workspace_id" in diagnosis:
        _fail(
            "diagnosis_amp_unused",
            "metrics_backend: eks 인데 diagnosis.amp_workspace_id 가 있습니다.",
            "클러스터 안 Prometheus 로 읽는 설치에는 워크스페이스 ID 를 쓰지 않습니다(키를 지우세요).",
        )
    # 주입 키를 직접 적었다면 배포 설정과 모순되지 않을 때만 허용한다(사일런트 불일치 금지)
    top_level = {
        "account_id": values.get("account_id"),
        "region": values.get("region"),
        "amp_workspace_id": values.get("amp_workspace_id"),
        "model_id": (values.get("manual_ai") or {}).get("model_id"),
    }
    conflicts = [key for key in DIAGNOSIS_INJECTED if key in diagnosis and str(diagnosis[key]) != str(top_level[key])]
    if conflicts:
        _fail(
            "diagnosis_injected_conflict",
            "diagnosis 의 " + ", ".join(conflicts) + " 값이 배포 설정과 다릅니다.",
            "이 키들은 배포 설정(account_id/region/amp_workspace_id/manual_ai.model_id)에서 주입됩니다. diagnosis 에서 지우세요.",
        )
    if "schema_version" in diagnosis and diagnosis["schema_version"] != 1:
        _fail("diagnosis_schema_version", "schema_version 은 1 이어야 합니다(선택 키).", "값을 1 로 두거나 키를 지우세요.")

    _validate_diagnosis_knobs(diagnosis)
    _validate_diagnosis_fleet(diagnosis.get("fleet"))
    allowlist = _validate_diagnosis_allowlist(diagnosis.get("label_allowlist"))

    manual = values.get("manual_ai") or {}
    targets = diagnosis.get("targets")
    if manual.get("enabled"):
        if not isinstance(targets, list) or not targets:
            _fail(
                "diagnosis_targets_required",
                "manual_ai.enabled: true 면 diagnosis.targets 가 최소 1개 필요합니다.",
                "UI 가 진단할 대상을 id 로 지목합니다:\n"
                "diagnosis:\n  targets:\n    - id: workshop-pg\n      engine: postgresql\n      labels:\n        db_instance: <RDS 식별자>",
            )
        seen = set()
        for index, target in enumerate(targets):
            where = "diagnosis.targets[" + str(index) + "]"
            _validate_diagnosis_target(target, where, seen, allowlist, top_level)
    elif targets:
        _fail(
            "diagnosis_targets_without_model",
            "manual_ai.enabled: false 인데 diagnosis.targets 가 있습니다.",
            "모델 없이 진단 대상만 두면 동작하지 않습니다. 모델을 지정하거나 targets 를 비우세요.",
        )
    return diagnosis


def _validate_diagnosis_target(target, where, seen, allowlist, top_level):
    if not isinstance(target, dict):
        _fail("diagnosis_target_invalid", where + " 는 매핑이어야 합니다.", "id, engine, labels 를 가진 매핑으로 적으세요.")
    extra = sorted(set(target) - set(DIAGNOSIS_TARGET_KEYS))
    if extra:
        _fail(
            "diagnosis_target_unknown_keys",
            where + " 에 백엔드가 거부하는 키가 있습니다: " + ", ".join(extra),
            "target 은 id/engine/labels 세 키만 허용합니다(그 밖의 메모는 설정 주석으로 두세요).",
        )
    target_id = target.get("id")
    if not isinstance(target_id, str) or not DIAGNOSIS_TARGET_ID.fullmatch(target_id):
        _fail(
            "diagnosis_target_id",
            where + ".id 가 없거나 형식이 올바르지 않습니다: " + repr(target_id),
            "영숫자로 시작하는 1~64자(영숫자 . _ -) 이름을 명시하세요. UI/CLI 가 이 id 로 대상을 지목합니다.",
        )
    if target_id in seen:
        _fail("diagnosis_target_id_duplicate", where + ".id 가 중복입니다: " + repr(target_id), "대상마다 서로 다른 id 를 쓰세요.")
    seen.add(target_id)

    engine = target.get("engine")
    if engine not in DIAGNOSIS_ENGINES:
        _fail("diagnosis_target_engine", where + ".engine 이 올바르지 않습니다: " + repr(engine), "허용 엔진: " + ", ".join(DIAGNOSIS_ENGINES))

    identifier = target.get("cloudwatch_db_instance_identifier")
    if identifier is not None and target.get("engine") == "dynamodb":
        _fail(
            "diagnosis_target_cloudwatch_engine",
            where + ": dynamodb 대상에는 cloudwatch_db_instance_identifier 를 쓸 수 없습니다.",
            "DynamoDB 는 table_name 축을 쓰고, 백엔드도 이 조합을 거부합니다(RDS 전용 키).",
        )
    if identifier is not None:
        if not isinstance(identifier, str) or not identifier:
            _fail(
                "diagnosis_target_cloudwatch_identifier",
                where + ".cloudwatch_db_instance_identifier 는 비어 있지 않은 문자열이어야 합니다.",
                "CloudWatch AWS/RDS 차원 DBInstanceIdentifier 를 그대로 적으세요(AMP 라벨 db_instance 와 같다고 가정하지 않습니다).",
            )
        if len(identifier) > 63 or not RDS_DB_IDENTIFIER.fullmatch(identifier):
            _fail(
                "diagnosis_target_cloudwatch_identifier",
                where + ".cloudwatch_db_instance_identifier 가 RDS 식별자 형식이 아닙니다: " + repr(identifier),
                "영문자로 시작하는 1~63자, 영숫자와 하이픈만(연속 하이픈·끝 하이픈 금지).",
            )

    labels = target.get("labels")
    if not isinstance(labels, dict) or not labels:
        _fail("diagnosis_target_labels", where + ".labels 가 필요합니다.", "AMP 메트릭 레이블로 대상을 식별합니다(db_instance 필수, DynamoDB 는 table_name).")
    if any(not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items()):
        _fail("diagnosis_target_label_types", where + ".labels 는 문자열 쌍이어야 합니다.", "숫자/불린은 따옴표로 문자열로 적으세요.")

    for name, value in labels.items():
        if name not in DIAGNOSIS_LABEL_NAMES:
            if name in DIAGNOSIS_REPLICA_LABELS:
                _fail(
                    "diagnosis_target_replica_label",
                    where + ".labels." + name + " 은 레플리카 축이라 백엔드가 거부합니다.",
                    "레플리카를 고정하면 중복 집계가 되살아납니다. db_instance 로 대상을 지목하세요.",
                )
            if name == "db_identifier":
                _fail(
                    "diagnosis_target_db_identifier",
                    where + ".labels.db_identifier 는 메트릭 레이블이 아닙니다.",
                    "db_identifier 는 ai-agent 설정/리포트 필드입니다. 메트릭 축은 db_instance 입니다.",
                )
            _fail(
                "diagnosis_target_label_unknown",
                where + ".labels." + name + " 은 배포 레이블 계약에 없습니다.",
                "허용 레이블: " + ", ".join(DIAGNOSIS_LABEL_NAMES),
            )
        if not DIAGNOSIS_LABEL_VALUE.fullmatch(value):
            _fail(
                "diagnosis_target_label_value",
                where + ".labels." + name + " 값에 허용되지 않는 문자가 있습니다.",
                "따옴표·중괄호·백슬래시·공백은 PromQL 을 깨뜨리므로 금지입니다(허용: 영숫자 _ . : / -, 1~128자).",
            )
        if name in ("account_id", "region") and value != top_level[name]:
            _fail(
                "diagnosis_target_label_conflict",
                where + ".labels." + name + " 값이 배포 설정의 " + name + " 과 다릅니다.",
                "다른 계정/리전 대상을 같은 콘솔에서 진단할 수 없습니다. 레이블을 지우거나 값을 맞추세요.",
            )
        if allowlist is not None:
            permitted = allowlist.get(name)
            if permitted is None or value not in permitted:
                _fail(
                    "diagnosis_allowlist_missing",
                    where + ".labels." + name + "=" + value + " 가 label_allowlist 에 없습니다.",
                    "label_allowlist 를 직접 적으면 targets 가 쓰는 모든 레이블·값을 빠짐없이 넣어야 합니다.\n"
                    "키를 비워 두면 설치기가 targets 에서 자동 생성합니다(권장).",
                )

    required_label = "table_name" if engine == "dynamodb" else "db_instance"
    if not labels.get(required_label):
        _fail(
            "diagnosis_target_label_missing",
            where + ".labels." + required_label + " 가 필요합니다(engine=" + engine + ").",
            "실제 AMP 메트릭 레이블 값과 같아야 합니다. 값이 다르면 UI 가 지표를 찾지 못합니다"
            "(레이블 실제 존재 여부는 클러스터/AMP 질의로 확인해야 합니다 — 이 도구는 형식만 검사합니다).",
        )
    if engine != "dynamodb" and "table_name" in labels:
        _fail(
            "diagnosis_target_label_forbidden",
            where + ".labels.table_name 은 dynamodb 대상에만 쓸 수 있습니다.",
            "엔진이 " + str(engine) + " 이므로 table_name 을 지우고 db_instance 로 지목하세요.",
        )


def _validate_diagnosis_fleet(block):
    """fleet 모집단(선택). 설치기는 검증 후 그대로 전달만 하고 목록을 만들어 주지 않는다."""
    if block is None:
        return None
    if not isinstance(block, dict):
        _fail("diagnosis_fleet_invalid", "diagnosis.fleet 는 매핑이어야 합니다.", "fleet:\n  inventory:\n    - id: <대상 id>\n      engine: <엔진>")
    unknown = sorted(set(block) - set(DIAGNOSIS_FLEET_KEYS))
    if unknown:
        _fail(
            "diagnosis_fleet_unknown_keys",
            "diagnosis.fleet 에 알 수 없는 키가 있습니다: " + ", ".join(unknown),
            "허용 키: " + ", ".join(DIAGNOSIS_FLEET_KEYS) + " (오타를 조용히 무시하지 않습니다).",
        )
    inventory = block.get("inventory")
    if not isinstance(inventory, list) or not inventory:
        _fail(
            "diagnosis_fleet_inventory",
            "diagnosis.fleet.inventory 는 비어 있지 않은 목록이어야 합니다.",
            "fleet 비교의 모집단입니다. 쓰지 않으려면 fleet 키를 지우세요(그 경우 UI 는 모집단을 '미구성' 으로 봅니다).",
        )
    seen = set()
    for index, item in enumerate(inventory):
        where = "diagnosis.fleet.inventory[" + str(index) + "]"
        if not isinstance(item, dict):
            _fail("diagnosis_fleet_item_invalid", where + " 는 매핑이어야 합니다.", "{id, engine} 두 키만 적으세요.")
        extra = sorted(set(item) - set(DIAGNOSIS_FLEET_ITEM_KEYS))
        if extra:
            _fail(
                "diagnosis_fleet_item_unknown_keys",
                where + " 에 알 수 없는 키가 있습니다: " + ", ".join(extra),
                "허용 키: " + ", ".join(DIAGNOSIS_FLEET_ITEM_KEYS) + " 뿐입니다(라벨/식별자는 targets 에 적습니다).",
            )
        item_id = item.get("id")
        if not isinstance(item_id, str) or not DIAGNOSIS_TARGET_ID.fullmatch(item_id):
            _fail("diagnosis_fleet_item_id", where + ".id 가 없거나 형식이 올바르지 않습니다: " + repr(item_id), "영숫자로 시작하는 1~64자(영숫자 . _ -) 이름을 적으세요.")
        if item_id in seen:
            _fail("diagnosis_fleet_item_duplicate", where + ".id 가 중복됩니다: " + item_id, "모집단 항목 id 는 유일해야 합니다.")
        seen.add(item_id)
        engine = item.get("engine")
        if engine not in DIAGNOSIS_ENGINES:
            _fail("diagnosis_fleet_item_engine", where + ".engine 이 올바르지 않습니다: " + repr(engine), "허용 엔진: " + ", ".join(DIAGNOSIS_ENGINES))
    return block


def _validate_diagnosis_allowlist(raw):
    """label_allowlist 는 '이름 → 허용 값 목록' 매핑이다(목록 아님). 비우면 자동 생성한다."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        _fail(
            "diagnosis_allowlist_invalid",
            "label_allowlist 는 '레이블 이름 → 허용 값 목록' 매핑이어야 합니다(목록이 아닙니다).",
            "label_allowlist:\n  db_instance: [workshop-pg]\n또는 키를 지워 설치기가 targets 에서 만들게 하세요.",
        )
    out = {}
    for name, items in raw.items():
        if not isinstance(name, str) or name not in DIAGNOSIS_LABEL_NAMES:
            _fail(
                "diagnosis_allowlist_label",
                "label_allowlist 에 허용되지 않는 레이블 이름이 있습니다: " + repr(name),
                "허용 레이블: " + ", ".join(DIAGNOSIS_LABEL_NAMES) + " (레플리카 축 pod/node/container 등은 거부됩니다).",
            )
        if not isinstance(items, (list, tuple)) or not items:
            _fail("diagnosis_allowlist_values", "label_allowlist." + name + " 은 비어 있지 않은 목록이어야 합니다.", "허용할 값을 목록으로 적으세요: [" + name + "-1]")
        for value in items:
            if not isinstance(value, str) or not DIAGNOSIS_LABEL_VALUE.fullmatch(value):
                _fail(
                    "diagnosis_allowlist_values",
                    "label_allowlist." + name + " 에 허용되지 않는 값이 있습니다: " + repr(value),
                    "허용 문자는 영숫자 _ . : / - 뿐이며 1~128자입니다.",
                )
        out[name] = list(items)
    return out


def _validate_metrics_backend(values):
    """최상위 지표 백엔드 선택 검증. 모드별 '있어야 하는 키'와 '있으면 안 되는 키'를 모두 본다.

    백엔드(diagnosis.py)와 같은 규칙을 설치 시점에 미리 적용한다 — 배포가 성공한 뒤
    콘솔이 기동에 실패하는 순서를 만들지 않기 위해서다. eks 를 고르면 amp_workspace_id 는
    키 자체를 금지한다(빈 값/자리표시자로 통과시키는 경로를 두지 않는다).
    """
    backend = values.get("metrics_backend", DEFAULT_METRICS_BACKEND)
    if not isinstance(backend, str) or backend not in METRICS_BACKENDS:
        _fail(
            "metrics_backend",
            "metrics_backend 는 " + " 또는 ".join(METRICS_BACKENDS) + " 여야 합니다: " + repr(backend),
            "managed = 기존 AWS 관리형 Prometheus(AMP), eks = 클러스터 안 Prometheus 입니다. "
            "키를 지우면 managed 입니다(deploy.sh 의 backend.type 과 같은 값 이름).",
        )
    if backend == DEFAULT_METRICS_BACKEND:
        present = [key for key in PROMETHEUS_KEYS if key in values]
        if present:
            _fail(
                "prometheus_unused",
                "metrics_backend: managed 인데 " + ", ".join(present) + " 가 있습니다.",
                "AMP 경로에서는 쓰지 않는 키입니다. 클러스터 안 Prometheus 로 읽으려면 "
                "metrics_backend: eks 를 명시하세요.",
            )
        return backend
    present = [key for key in MANAGED_ONLY_KEYS if key in values]
    if present:
        _fail(
            "amp_unused",
            "metrics_backend: eks 인데 " + ", ".join(present) + " 가 있습니다.",
            "이 설치는 AMP 를 쓰지 않습니다 — 키를 지우세요(빈 값이나 자리표시자도 허용하지 않습니다). "
            "AMP 로 읽으려면 metrics_backend 를 managed 로 두세요.",
        )
    if "prometheus_namespace" not in values:
        _fail(
            "prometheus_namespace_required",
            "metrics_backend: eks 면 prometheus_namespace 가 필요합니다.",
            "Prometheus Service 가 있는 네임스페이스를 적으세요(예: db-monitoring). "
            "설치기가 네임스페이스를 추측하지 않습니다.",
        )
    for key in ("prometheus_namespace", "prometheus_service"):
        if key in values:
            value = values[key]
            if not isinstance(value, str) or not K8S_NAME.fullmatch(value):
                _fail(
                    "prometheus_name",
                    key + " 는 Kubernetes DNS-1123 이름이어야 합니다: " + repr(value),
                    "소문자/숫자/하이픈 1~63자입니다. 주소는 이름으로만 만들어지므로 "
                    "URL·호스트·포트를 적을 수 없습니다.",
                )
    if "prometheus_port" in values:
        value = values["prometheus_port"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            _fail(
                "prometheus_port",
                "prometheus_port 는 1~65535 범위의 정수여야 합니다: " + repr(value),
                "차트 기본 Service 포트는 " + str(DEFAULT_PROMETHEUS_PORT)
                + " 입니다. 샤딩 구성처럼 다른 포트를 쓰는 경우에만 적으세요(예: 9090).",
            )
    return backend


def _validate_diagnosis_knobs(diagnosis):
    for key in DIAGNOSIS_FLEET_KNOBS:
        if key in diagnosis:
            value = diagnosis[key]
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                _fail(
                    "diagnosis_knob_number", "diagnosis." + key + " 는 0 보다 큰 정수여야 합니다.",
                    "기본값을 쓰려면 키를 지우세요(기본값은 진단 백엔드가 가집니다).",
                )
    for key in DIAGNOSIS_NUMBER_KEYS:
        if key in diagnosis:
            value = diagnosis[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                _fail("diagnosis_knob_number", "diagnosis." + key + " 는 0 보다 큰 수여야 합니다.", "초 단위 값입니다. 기본값을 쓰려면 키를 지우세요.")
    for key, (low, high) in DIAGNOSIS_INT_RANGES.items():
        if key in diagnosis:
            value = diagnosis[key]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                _fail(
                    "diagnosis_knob_range",
                    "diagnosis." + key + " 는 " + str(low) + "~" + str(high) + " 범위의 정수여야 합니다.",
                    "백엔드가 같은 범위를 강제합니다. 기본값을 쓰려면 키를 지우세요.",
                )
    if "verify_account" in diagnosis and not isinstance(diagnosis["verify_account"], bool):
        _fail("diagnosis_knob_bool", "diagnosis.verify_account 는 true/false 여야 합니다.", "STS 계정 확인을 끄려면 false 를 명시하세요(기본 true).")


def diagnosis_label_allowlist(diagnosis):
    """targets 가 실제로 쓰는 레이블에서 최소 allowlist 를 만든다(사용자 지정 값과 합친다).

    백엔드는 targets 의 모든 레이블 이름·값이 allowlist 에 있어야만 설정을 받는다.
    설치기가 자동 생성해 주지 않으면 사용자가 같은 값을 두 번 적어야 하고,
    한쪽만 고치면 '설치는 됐는데 콘솔이 기동하지 않는' 상태가 된다.
    """
    merged = {}
    for name, items in (_validate_diagnosis_allowlist(diagnosis.get("label_allowlist")) or {}).items():
        merged[name] = list(items)
    for target in diagnosis.get("targets") or []:
        for name, value in (target.get("labels") or {}).items():
            values = merged.setdefault(name, [])
            if value not in values:
                values.append(value)
    return {name: sorted(values) for name, values in sorted(merged.items())}


def _validate_automatic_analysis(block):
    """automatic_analysis 블록(선택). 알 수 없는 키는 거부하고, 형식이 계약으로 정해진 값만 검사한다."""
    if block is None:
        return {}
    if not isinstance(block, dict):
        _fail(
            "invalid_automatic_analysis",
            "automatic_analysis 는 매핑이어야 합니다.",
            "자동 분석/실행 이력 값을 쓰지 않으려면 키를 지우세요(그 경우 UI 의 실행 이력은 '확인 불가' 로 표시됩니다).",
        )
    unknown = sorted(set(block) - set(AUTOMATIC_ANALYSIS_KEYS))
    if unknown:
        _fail(
            "automatic_analysis_unknown_keys",
            "automatic_analysis 에 알 수 없는 키가 있습니다: " + ", ".join(unknown),
            "허용 키: " + ", ".join(AUTOMATIC_ANALYSIS_KEYS) + " (오타를 조용히 무시하지 않습니다).",
        )
    for key in ("aws_region", "console_execution_region"):
        value = block.get(key)
        if value and not re.fullmatch(PATTERNS["region"], str(value)):
            _fail("invalid_execution_region", "automatic_analysis." + key + " 가 리전 형식이 아닙니다: " + repr(value), "예: ap-northeast-2")
    table = block.get("aiops_approval_table")
    if table and not APPROVAL_TABLE.fullmatch(str(table)):
        _fail(
            "invalid_approval_table",
            "automatic_analysis.aiops_approval_table 이름 형식이 올바르지 않습니다: " + repr(table),
            "DynamoDB 테이블 이름 규칙(3~255자, 영숫자 _ . -)을 따릅니다.",
        )
    group = block.get("aiops_execution_journal_log_group")
    if group and not LOG_GROUP.fullmatch(str(group)):
        _fail(
            "invalid_journal_log_group",
            "automatic_analysis.aiops_execution_journal_log_group 형식이 올바르지 않습니다: " + repr(group),
            "'/' 로 시작하는 CloudWatch Logs 로그그룹 이름을 쓰세요(기본: " + DEFAULT_JOURNAL_LOG_GROUP + ").",
        )
    for key, value in block.items():
        if value is not None and not isinstance(value, str):
            _fail("invalid_automatic_analysis_value", "automatic_analysis." + key + " 는 문자열이어야 합니다.", "참/거짓·숫자·목록은 허용하지 않습니다(값 하나만 지정).")
    harness = str(block.get("harness_id") or "")
    if harness and not AGENTCORE_RUNTIME_ARN.fullmatch(harness):
        _fail(
            "invalid_harness_id",
            "automatic_analysis.harness_id 가 AgentCore Runtime ARN 형식이 아닙니다: " + repr(harness),
            "예: arn:aws:bedrock-agentcore:ap-northeast-2:111122223333:runtime/<name>",
        )
    ack = block.get("trigger_remote_readonly_ack")
    if ack is not None:
        ack = str(ack)
        if not ack.strip():
            _fail(
                "invalid_readonly_ack",
                "automatic_analysis.trigger_remote_readonly_ack 가 비어 있습니다.",
                "원격 report_only 승인은 대상 AgentCore Runtime ARN 전체를 그대로 적는 방식입니다(빈 값/참거짓 불가).",
            )
        if not AGENTCORE_RUNTIME_ARN.fullmatch(ack):
            _fail(
                "invalid_readonly_ack",
                "automatic_analysis.trigger_remote_readonly_ack 는 Runtime ARN 전체 문자열이어야 합니다: " + repr(ack),
                "ai-agent/setup/deploy-trigger.sh 가 이 값을 HARNESS_ID 와 글자 그대로 비교합니다 "
                "(예: arn:aws:bedrock-agentcore:ap-northeast-2:111122223333:runtime/<name>).",
            )
        if harness and ack != harness:
            _fail(
                "readonly_ack_mismatch",
                "automatic_analysis.trigger_remote_readonly_ack 가 harness_id 와 다릅니다.",
                "두 값은 같은 Runtime ARN 이어야 합니다(승인값을 설치기가 대신 만들지 않습니다).\n"
                "  harness_id : " + harness + "\n  ack        : " + ack,
            )

    region = str(block.get("console_execution_region") or block.get("aws_region") or "")
    if table and not region:
        _fail(
            "execution_region_required",
            "승인 테이블은 지정됐는데 실행 이력 리전이 없습니다.",
            "automatic_analysis.console_execution_region(또는 aws_region)을 함께 지정하세요. "
            "리전이 없으면 콘솔은 --execution-region 없이 기동하고 실행 이력이 '확인 불가' 로 남습니다.",
        )
    if region and not table:
        _fail(
            "approval_table_required",
            "실행 이력 리전은 지정됐는데 승인 테이블 이름이 없습니다.",
            "automatic_analysis.aiops_approval_table 에 실제 테이블 이름을 적으세요(기본값을 쓰지 않습니다 — "
            "틀린 테이블의 빈 응답이 '승인 요청 없음' 으로 오독됩니다).",
        )
    return dict(block)


def diagnosis_engines(config):
    return sorted({target.get("engine") for target in (config["diagnosis"].get("targets") or [])})


def load_file(path, loader):
    """loader(text) → dict. PyYAML 의존성을 호출자가 주입한다(테스트 용이)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail("config_unreadable", "설정 파일을 읽을 수 없습니다: " + str(path), str(exc))
    document = loader(text)
    return load(document)
