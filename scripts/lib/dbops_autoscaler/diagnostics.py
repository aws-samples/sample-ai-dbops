"""EKS 노드그룹 오토스케일러 **읽기 전용** 진단. 쓰기/조치 경로는 이 파일에 존재하지 않는다.

설계 규칙
- I/O 는 ``collect_status()`` 하나뿐이고, 판정은 전부 순수 함수(``assess()`` 이하)다. 그래서
  모든 판정 분기를 클러스터 없이 fixture 로 재현할 수 있다.
- **모르는 것을 건강하다고 말하지 않는다.** 조회가 하나라도 실패하거나 응답이 부분 목록
  (continue 토큰)이거나 크기를 못 읽으면 그 사실이 ``unknowns`` 에 남고 health 는 ``unknown``
  이 된다. rc!=0 을 '없음' 으로 해석하는 경로는 없다.
- 상한(at max)은 **대상 노드그룹의 노드만** 보고 판정한다. 클러스터 전체 노드 수는 상한 판정에
  쓰지 않는다(다른 노드그룹이 커서 상한이 아닌 것처럼 보이는 오판을 막는다).
- 현재 용량은 **검증된 ASG** 의 DesiredCapacity/InService 로 읽는다. EKS DescribeNodegroup 의
  ``desiredSize`` 는 오토스케일러가 ASG 를 직접 움직인 직후 지연될 수 있으므로 min/max 경계
  비교에만 쓴다.
- Pending 파드의 사유를 **하나로 뭉치지 않는다.** 메시지에 섞여 있는 모든 사유 코드를 보존하고,
  용량 외 사유나 미분류 조각이 하나라도 있으면 '상한이 단독 원인' 이라고 선언하지 않는다.
- 단계는 서로 다른 사실이다: 오토스케일러 Deployment 가 떠 있는 것 != 현재 AWS 용량이 목표와
  같은 것 != 새 노드 Ready != exporter Running/Ready != 실제 스크레이프 수집 성공. 마지막
  단계는 이 경로에 Prometheus/AMP 증거원이 없으므로 **항상 ``unverified``** 다. 또한 어떤
  단계도 '스케일 이벤트가 일어났다' 고 주장하지 않는다 — 우리가 보는 것은 현재 상태뿐이다.
- 비밀값은 읽지 않는다. Secret GET 을 하지 않고, 컨테이너 env 는 이름조차 보고하지 않는다.

호출 측(core)이 신원/계정·리전/kube 컨텍스트를 이미 검증한 뒤 runner 를 주입한다. 이 파일은
``--context``/``--kubeconfig``/``--server`` 를 절대 붙이지 않는다(주변 환경을 스스로 고르는
불안전한 선택을 중복하지 않는다).
"""
from __future__ import annotations

import calendar
import json
import re
import time

SCHEMA_VERSION = "1"

# --------------------------------------------------------------------------- health
HEALTH_OK = "ok"
HEALTH_AT_MAX = "at_max"
HEALTH_DEGRADED = "degraded"
HEALTH_UNKNOWN = "unknown"

EXIT_BY_HEALTH = {HEALTH_OK: 0, HEALTH_AT_MAX: 2, HEALTH_DEGRADED: 4, HEALTH_UNKNOWN: 6}
HEALTH_SEVERITY = {HEALTH_OK: 0, HEALTH_AT_MAX: 1, HEALTH_DEGRADED: 2, HEALTH_UNKNOWN: 3}

# --------------------------------------------------------------------------- reasons
REASON_AT_MAX = "NODEGROUP_AT_MAX"
REASON_PENDING_CPU = "PENDING_INSUFFICIENT_CPU"
REASON_PENDING_MEMORY = "PENDING_INSUFFICIENT_MEMORY"
REASON_PENDING_POD_LIMIT = "PENDING_POD_LIMIT"
REASON_PENDING_ANTI_AFFINITY = "PENDING_POD_ANTI_AFFINITY"
REASON_PENDING_AFFINITY = "PENDING_NODE_AFFINITY"
REASON_PENDING_TAINT = "PENDING_TAINT_TOLERATION"
REASON_PENDING_VOLUME = "PENDING_VOLUME_PVC"
REASON_PENDING_QUOTA = "PENDING_SERVICE_QUOTA"
REASON_PENDING_IP = "PENDING_IP_EXHAUSTION"
REASON_PENDING_PROVISIONING = "PENDING_PROVISIONING"
REASON_PENDING_UNKNOWN = "PENDING_UNKNOWN"
REASON_PENDING_MIXED = "PENDING_MIXED_CAUSES"
REASON_CONFIG_DRIFT = "CONFIG_DRIFT"
REASON_CONTROLLER_UNHEALTHY = "CONTROLLER_UNHEALTHY"
REASON_NODES_NOT_READY = "TARGET_NODES_NOT_READY"
REASON_NODEGROUP_UNHEALTHY = "NODEGROUP_HEALTH_ISSUE"
REASON_DISABLED = "AUTOSCALER_DISABLED"
REASON_API_ERROR = "api_error"

# 노드를 **더 붙이면 풀릴 수 있는** 사유. pod anti-affinity 는 토폴로지 키가 노드/AZ 인 경우
# 노드 추가로 배치가 가능해지므로 여기에 속한다(스펙 자체가 틀린 경우는 아래 '단독 귀속' 조건이
# 걸러낸다).
CAP_ATTRIBUTABLE = (REASON_PENDING_CPU, REASON_PENDING_MEMORY, REASON_PENDING_POD_LIMIT,
                    REASON_PENDING_ANTI_AFFINITY)
# 노드 수 자체와는 인과가 약한 사유. 다만 '절대 안 풀린다' 고 단정하지는 않는다(예: 볼륨 AZ 에
# 노드가 생기면 풀릴 수 있다). 상한 단독 원인으로 귀속만 하지 않는다.
CAP_UNRELATED = (REASON_PENDING_AFFINITY, REASON_PENDING_TAINT, REASON_PENDING_VOLUME,
                 REASON_PENDING_QUOTA, REASON_PENDING_IP)

DEGRADING_REASONS = (REASON_PENDING_AFFINITY, REASON_PENDING_TAINT, REASON_PENDING_VOLUME,
                     REASON_PENDING_QUOTA, REASON_PENDING_IP, REASON_PENDING_MIXED,
                     REASON_CONFIG_DRIFT, REASON_CONTROLLER_UNHEALTHY,
                     REASON_NODES_NOT_READY, REASON_NODEGROUP_UNHEALTHY)

# --------------------------------------------------------------------------- 라벨 계약
NODEGROUP_LABEL = "eks.amazonaws.com/nodegroup"

# 두 리포지터리의 **실제** exporter 라벨. 이름 추측(``*-exporter``)은 하지 않는다 — 공유 수집
# 경로(prometheus/yace/grafana)를 끌어들이기 때문이다. 세 계약을 모두 인식해야 한다.
#   1. PRODUCTION: auto-discovery/templates/* 와 최초 배포 deploy.sh 가 둘 다 파드 템플릿에
#      ``component: database-exporter`` 를 붙인다(``managed-by`` 는 auto-discovery / deploy-sh
#      로 갈리므로 셀렉터에 넣으면 최초 배포분을 놓친다).
#   2. WORKSHOP auto-discovery/exporter-templates/*: ``db-discovery/managed-by: auto-discovery``.
#   3. WORKSHOP helm-charts/*-exporter: 차트 selectorLabels 가 ``app.kubernetes.io/name`` 에
#      차트 이름을 넣는다(``component`` 라벨이 없다).
# 차트 이름은 두 갈래다: 리포 자체 차트(helm-charts/<name>)와 WORKSHOP 배포가 설치하던
# prometheus-community 업스트림 차트(``prometheus-<engine>-exporter``, 예:
# ``svc/mysql-exporter-prometheus-mysql-exporter``). 둘 다 열거해야 최초 Helm 배포분을 놓치지
# 않는다. 파드 **이름**은 근거로 쓰지 않는다(아무 이름이나 exporter 소유로 보이게 된다).
_EXPORTER_ENGINES = ("mysql", "postgres", "postgresql", "mssql", "sqlserver", "oracle",
                     "redis", "valkey")
EXPORTER_CHART_NAMES = tuple(
    ["%s-exporter" % engine for engine in _EXPORTER_ENGINES]
    + ["prometheus-%s-exporter" % engine for engine in _EXPORTER_ENGINES])

EXPORTER_SELECTORS = (
    {"match": {"component": "database-exporter"}},
    {"match": {"db-discovery/managed-by": "auto-discovery"}},
    {"in": ("app.kubernetes.io/name", EXPORTER_CHART_NAMES)},
)

# --------------------------------------------------------------------------- Pending 분류
# 순서가 의미를 가진다.
#  - 'volume node affinity conflict' 는 'node affinity' 를 포함하므로 볼륨이 먼저 와야 한다.
#  - pod anti-affinity 메시지도 'affinity' 를 포함하므로 node affinity 보다 먼저 와야 한다.
# 하나의 메시지에 여러 패턴이 맞을 수 있고, 그 경우 **전부** 보존한다.
PENDING_PATTERNS = (
    (re.compile(r"volume node affinity conflict", re.I), REASON_PENDING_VOLUME),
    (re.compile(r"unbound immediate PersistentVolumeClaim", re.I), REASON_PENDING_VOLUME),
    (re.compile(r"persistentvolumeclaim\b[^.]*not found", re.I), REASON_PENDING_VOLUME),
    (re.compile(r"FailedAttachVolume|FailedMount|AttachVolume\.Attach failed", re.I),
     REASON_PENDING_VOLUME),
    (re.compile(r"waiting for (first consumer|a volume to be created)", re.I),
     REASON_PENDING_VOLUME),
    (re.compile(r"anti-affinity", re.I), REASON_PENDING_ANTI_AFFINITY),
    (re.compile(r"Insufficient cpu", re.I), REASON_PENDING_CPU),
    (re.compile(r"Insufficient memory", re.I), REASON_PENDING_MEMORY),
    (re.compile(r"Insufficient pods|Too many pods|maximum number of pods", re.I),
     REASON_PENDING_POD_LIMIT),
    (re.compile(r"untolerated taint|had taint[^.]*that the pod didn't tolerate", re.I),
     REASON_PENDING_TAINT),
    (re.compile(r"(?<!volume )node affinity|didn't match Pod's node (affinity|selector)|"
                r"didn't match node selector", re.I), REASON_PENDING_AFFINITY),
    (re.compile(r"VcpuLimitExceeded|InstanceLimitExceeded|MaxSpotInstanceCountExceeded|"
                r"requested more vCPU capacity|LimitExceeded", re.I), REASON_PENDING_QUOTA),
    (re.compile(r"InsufficientFreeAddressesInSubnet|no available IP addresses|"
                r"failed to assign an IP address|insufficient[^.]*IP", re.I),
     REASON_PENDING_IP),
    (re.compile(r"TriggeredScaleUp|ScalingUp|pod triggered scale-up|"
                r"waiting for [^.]*node [^.]*to (be|become) ready", re.I),
     REASON_PENDING_PROVISIONING),
)

# 클러스터 오토스케일러가 '노드그룹 상한이라 못 늘린다' 고 말할 때의 문구. 이것이 있으면 상한
# 관련성은 추론이 아니라 컨트롤러 자신의 진술이 된다(그래도 다른 사유를 지우지는 않는다).
CAP_MESSAGE_RE = re.compile(r"max node group size reached|max size reached|"
                            r"not(Trigger)?ScaleUp[^.]*max", re.I)

GUIDANCE_KO = {
    REASON_AT_MAX: "노드그룹이 max 에 도달했습니다. 상한을 올리기 전에 아래 Pending 사유가 "
                   "실제로 노드 용량 문제인지 확인하세요. 자동 조치는 하지 않습니다.",
    REASON_PENDING_CPU: "CPU 요청량을 만족하는 노드가 없습니다. 상한 상향 또는 requests 재산정을 "
                        "검토하세요.",
    REASON_PENDING_MEMORY: "메모리 요청량을 만족하는 노드가 없습니다. 상한 상향 또는 requests "
                           "재산정을 검토하세요.",
    REASON_PENDING_POD_LIMIT: "노드당 파드 수 상한(ENI/max-pods)에 걸렸습니다. 노드 증설 또는 "
                              "인스턴스 타입/prefix delegation 을 검토하세요.",
    REASON_PENDING_ANTI_AFFINITY: "파드 안티어피니티(분산 제약)로 배치할 노드가 없습니다. "
                                  "topologyKey 가 노드/AZ 라면 노드 증설로 풀릴 수 있고, 제약 "
                                  "자체가 과도하면 스펙 조정이 필요합니다.",
    REASON_PENDING_AFFINITY: "affinity/nodeSelector 조건에 맞는 노드가 없습니다. 같은 조건의 "
                             "노드가 늘어나지 않으면 노드 수만 늘려서는 풀리지 않을 수 "
                             "있습니다 — 셀렉터와 노드 라벨을 함께 확인하세요.",
    REASON_PENDING_TAINT: "노드 taint 를 톨러레이트하지 못합니다. 같은 taint 의 노드만 늘면 "
                          "해결되지 않을 수 있습니다 — tolerations 를 확인하세요.",
    REASON_PENDING_VOLUME: "PVC/볼륨 바인딩 또는 볼륨 AZ 제약 문제입니다. 볼륨과 같은 AZ 에 "
                           "노드가 생기면 풀릴 수 있으나, 먼저 StorageClass·AZ·PVC 상태를 "
                           "확인하세요.",
    REASON_PENDING_QUOTA: "AWS 서비스 쿼터(vCPU/인스턴스 한도)에 걸렸습니다. max 를 올려도 "
                          "쿼터가 먼저 막습니다.",
    REASON_PENDING_IP: "서브넷 가용 IP 가 부족합니다. max 를 올려도 IP 가 먼저 막힐 수 있습니다.",
    REASON_PENDING_PROVISIONING: "증설이 진행 중입니다. 아직 실패가 아닙니다.",
    REASON_PENDING_UNKNOWN: "Pending 사유를 분류하지 못했습니다. 정상으로 간주하지 말고 "
                            "kubectl describe pod 로 직접 확인하세요.",
    REASON_PENDING_MIXED: "하나의 파드에 용량 외 사유나 미분류 조각이 섞여 있습니다. 상한을 "
                          "단독 원인으로 결론내지 마세요.",
    REASON_CONFIG_DRIFT: "선언한 min/max 와 AWS 실제 scalingConfig 가 다릅니다(desired 는 "
                         "오토스케일러가 움직이므로 비교 대상이 아닙니다).",
    REASON_CONTROLLER_UNHEALTHY: "오토스케일러 Deployment 가 ready 가 아닙니다. 증설 자체가 "
                                 "시도되지 않을 수 있습니다.",
    REASON_NODES_NOT_READY: "대상 노드그룹에 Ready 가 아니거나 cordon 된 노드가 있습니다.",
    REASON_NODEGROUP_UNHEALTHY: "EKS 노드그룹 health issue 가 보고되었습니다.",
    REASON_DISABLED: "설정상 오토스케일러가 비활성(enabled=false)입니다. 컨트롤러 부재는 "
                     "이 경우 결함이 아닙니다.",
    REASON_API_ERROR: "조회가 실패했습니다. 판정 불가이며 healthy 로 보고하지 않습니다.",
}

STAGE_CA_RUNNING = "ca_deployment_running"
STAGE_AWS_CAPACITY = "aws_capacity_at_desired"
STAGE_NODES_READY = "node_registered_ready"
STAGE_EXPORTERS_READY = "exporter_running_ready"
STAGE_SCRAPE = "scrape_metrics_confirmed"

STATE_CONFIRMED = "confirmed"
STATE_NOT_CONFIRMED = "not_confirmed"
STATE_ABSENT = "absent"
STATE_EXPECTED_ABSENT = "expected_absent"
STATE_UNKNOWN = "unknown"
STATE_UNVERIFIED = "unverified"

TARGETING_TARGETS = "targets"
TARGETING_UNCONSTRAINED = "unconstrained"
TARGETING_EXCLUDED = "excluded"
TARGETING_UNKNOWN = "unknown"


DEFAULTS = {
    "enabled": False,
    "cluster_name": "",
    "nodegroup_name": "",
    "region": "",
    "account_id": "",
    "min_nodes": 3,
    "desired_nodes": 3,
    "max_nodes": 5,
    "image_tag": "v1.35.0",
    "namespace": "kube-system",
}

CONFIG_FIELDS = tuple(sorted(DEFAULTS))

# core 가 렌더한 컨트롤러 Deployment 이름을 넘겨 줄 수 있는 키들. 하나도 없으면 관용 이름으로
# 조회하되, 그 조회가 '없음' 으로 나오면 **absent 가 아니라 unknown** 으로 둔다(우리가 엉뚱한
# 이름을 본 것일 수 있다).
CONTROLLER_NAME_KEYS = ("autoscaler_deployment_name", "autoscaler_name", "deployment_name",
                        "controller_name")
CONTROLLER_NAME_FALLBACK = "cluster-autoscaler"

# 이벤트 타임스탬프가 now 보다 이만큼 이상 미래면 신뢰하지 않는다(시계 왜곡/조작된 fixture 를
# '최근 증거' 로 승격시키지 않는다).
CLOCK_SKEW_SECONDS = 120


def config_value(config, name, default=None):
    """core 의 Config 가 클래스든 dict 든 같은 방식으로 읽는다. 검증은 core 책임이다."""
    fallback = DEFAULTS.get(name) if default is None else default
    if isinstance(config, dict):
        value = config.get(name, fallback)
    else:
        value = getattr(config, name, fallback)
    return fallback if value is None else value


def _config_int(config, name):
    try:
        return int(config_value(config, name))
    except (TypeError, ValueError):
        return None


def config_snapshot(config) -> dict:
    """출력에 그대로 싣는 설정 에코. 비밀값에 해당하는 필드는 애초에 없다."""
    snapshot = {}
    for name in CONFIG_FIELDS:
        value = config_value(config, name)
        if name in ("min_nodes", "desired_nodes", "max_nodes"):
            value = _config_int(config, name)
        elif name == "enabled":
            value = bool(value)
        else:
            value = str(value)
        snapshot[name] = value
    return snapshot


def controller_name(config) -> tuple:
    """(이름, 출처). core 가 이름을 주면 그것을 쓰고, 없으면 관용 이름 + ``fallback`` 표시."""
    for key in CONTROLLER_NAME_KEYS:
        value = str(config_value(config, key, "") or "").strip()
        if value:
            return value, "config:%s" % key
    return CONTROLLER_NAME_FALLBACK, "fallback_convention"


# --------------------------------------------------------------------------- 시간
_TZ_SUFFIX_RE = re.compile(r"(Z|[+-][0-9]{2}:?[0-9]{2})\Z")


def parse_rfc3339(value):
    """RFC3339 → epoch seconds. 파싱 불가는 ``None`` 이며 '최근' 으로 취급하지 않는다."""
    text = str(value or "").strip()
    if not text:
        return None
    match = _TZ_SUFFIX_RE.search(text)
    offset = 0
    if match:
        suffix = match.group(1)
        text = text[:match.start()]
        if suffix != "Z":
            sign = 1 if suffix[0] == "+" else -1
            digits = suffix[1:].replace(":", "")
            try:
                offset = sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
            except ValueError:
                return None
    if "." in text:
        text = text.split(".", 1)[0]
    try:
        parsed = time.strptime(text, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return calendar.timegm(parsed) - offset


EVENT_TIME_KEYS = ("lastTimestamp", "deprecatedLastTimestamp", "eventTime",
                   "firstTimestamp", "deprecatedFirstTimestamp")


def event_timestamp(event: dict):
    """이벤트의 가장 최근 관측 시각. series.lastObservedTime 까지 본다."""
    event = event or {}
    series = event.get("series") or {}
    candidates = [series.get("lastObservedTime")]
    candidates.extend(event.get(key) for key in EVENT_TIME_KEYS)
    for candidate in candidates:
        stamp = parse_rfc3339(candidate)
        if stamp is not None:
            return stamp
    return None


def _message_of(event: dict) -> str:
    event = event or {}
    return str(event.get("message") or event.get("note") or "")


def correlate_events(events, *, uid, now, window_seconds=1800, include_stale=False,
                     clock_skew_seconds=CLOCK_SKEW_SECONDS) -> list:
    """**UID 로만** 상관시키고 window 안의 것만 돌려준다.

    이름으로 맞추지 않는다 — 같은 이름의 재생성 파드 이벤트를 현재 파드의 증거로 쓰면 이미
    사라진 원인을 지금의 원인으로 오보고하게 된다.

    시각을 못 읽은 이벤트, 그리고 허용 시계 왜곡을 넘는 **미래** 시각 이벤트는 '최근' 이 아니다.
    과거 나이만 보고 ``max(0, now-stamp)`` 로 뭉개면 미래 타임스탬프가 age 0 이 되어 가장 강한
    증거로 승격된다 — fail closed 로 제외한다.
    """
    matched = []
    for event in events or []:
        involved = (event or {}).get("involvedObject") or (event or {}).get("regarding") or {}
        if not uid or str(involved.get("uid") or "") != str(uid):
            continue
        stamp = event_timestamp(event)
        age = None if stamp is None else int(now - stamp)
        # age < 0 은 미래 시각이다. 허용 왜곡 이내면 '지금' 으로 보고, 넘으면 신뢰하지 않는다.
        future = age is not None and age < -int(clock_skew_seconds)
        recent = age is not None and not future and age <= int(window_seconds)
        if not recent and not include_stale:
            continue
        matched.append({
            "reason": str(event.get("reason") or ""),
            "type": str(event.get("type") or ""),
            "message": _message_of(event)[:400],
            "count": int(event.get("count") or (event.get("series") or {}).get("count") or 1),
            "timestamp": None if stamp is None else int(stamp),
            "age_seconds": age,
            "recent": bool(recent),
            "future_beyond_skew": bool(future),
            "source": "kube_event",
        })
    matched.sort(key=lambda row: (row["timestamp"] is None, -(row["timestamp"] or 0)))
    return matched


# --------------------------------------------------------------------------- Pending 분류
def classify_pending_reasons(message: str) -> list:
    """스케줄러 메시지 → **모든** 사유 코드. 하나로 뭉치지 않는다.

    'Insufficient cpu' 와 'didn't match Pod's node affinity' 가 같은 메시지에 섞여 있으면 둘 다
    돌려준다. 첫 매칭만 쓰면 CPU 단독 원인으로 오보고하고, 상한 상향이 해결책이라는 잘못된
    결론으로 이어진다.
    """
    text = str(message or "")
    if not text.strip():
        return []
    found = []
    for pattern, reason in PENDING_PATTERNS:
        if pattern.search(text) and reason not in found:
            found.append(reason)
    return found


def classify_pending_reason(message: str) -> str:
    """단일 코드가 필요한 호출자를 위한 대표 사유. 매칭 실패는 ``PENDING_UNKNOWN``."""
    found = classify_pending_reasons(message)
    return found[0] if found else REASON_PENDING_UNKNOWN


def cap_message_seen(messages) -> bool:
    """오토스케일러가 '노드그룹 상한' 을 직접 말했는지. 추론보다 강한 증거다."""
    for message in messages or []:
        if CAP_MESSAGE_RE.search(str(message or "")):
            return True
    return False


def _nodegroup_expression_verdict(expression, nodegroup_name):
    """하나의 matchExpression 이 대상 노드그룹을 ``allow``/``deny``/``n/a`` 하는지."""
    if str((expression or {}).get("key") or "") != NODEGROUP_LABEL:
        return "n/a"
    operator = str(expression.get("operator") or "")
    values = [str(value) for value in expression.get("values") or []]
    name = str(nodegroup_name)
    if operator == "In":
        return "allow" if name in values else "deny"
    if operator == "NotIn":
        return "deny" if name in values else "allow"
    if operator == "Exists":
        return "allow"
    if operator == "DoesNotExist":
        return "deny"
    return "unknown"


def pod_nodegroup_targeting(pod: dict, nodegroup_name: str) -> str:
    """``targets`` / ``unconstrained`` / ``excluded`` / ``unknown``.

    Kubernetes 의 semantics 를 그대로 따른다: ``nodeSelectorTerms`` 는 **OR**, 한 term 안의
    ``matchExpressions`` 는 **AND** 다. 그래서 term 하나가 맞았다고 즉시 끝내거나 표현식 하나가
    맞았다고 term 전체를 통과시키면 안 된다.

    증명할 수 없는 조합(알 수 없는 연산자 등)은 ``unknown`` 이며, unknown 은 상한 단독 귀속의
    근거가 되지 않는다.
    """
    spec = (pod or {}).get("spec") or {}
    selector = spec.get("nodeSelector") or {}
    if NODEGROUP_LABEL in selector:
        if str(selector[NODEGROUP_LABEL]) != str(nodegroup_name):
            return TARGETING_EXCLUDED
        explicit_selector = True
    else:
        explicit_selector = False

    affinity = (spec.get("affinity") or {}).get("nodeAffinity") or {}
    required = affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    terms = required.get("nodeSelectorTerms")
    if not terms:
        return TARGETING_TARGETS if explicit_selector else TARGETING_UNCONSTRAINED

    term_verdicts = []
    for term in terms:
        verdicts = [_nodegroup_expression_verdict(expression, nodegroup_name)
                    for expression in (term or {}).get("matchExpressions") or []]
        relevant = [verdict for verdict in verdicts if verdict != "n/a"]
        if not relevant:
            # 이 term 은 노드그룹 라벨을 제약하지 않는다 → 노드그룹 기준으로는 허용.
            term_verdicts.append("allow_unconstrained")
        elif "unknown" in relevant:
            term_verdicts.append("unknown")
        elif "deny" in relevant:
            term_verdicts.append("deny")
        else:
            term_verdicts.append("allow")

    if "allow" in term_verdicts:
        return TARGETING_TARGETS
    if "allow_unconstrained" in term_verdicts:
        return TARGETING_TARGETS if explicit_selector else TARGETING_UNCONSTRAINED
    if "unknown" in term_verdicts:
        return TARGETING_UNKNOWN
    return TARGETING_EXCLUDED


def _pod_unschedulable_messages(pod: dict) -> list:
    messages = []
    status = (pod or {}).get("status") or {}
    for condition in status.get("conditions") or []:
        if str((condition or {}).get("type") or "") != "PodScheduled":
            continue
        if str(condition.get("status") or "") == "True":
            continue
        message = str(condition.get("message") or "")
        if message:
            messages.append(message)
    return messages


def classify_pending_pod(pod: dict, events=None, *, now=None, window_seconds=1800,
                         nodegroup_name="") -> dict:
    """한 Pending 파드의 **모든** 사유 + 증거. 증거는 PodScheduled condition 과 UID 상관 이벤트뿐.

    ``reasons`` 에 분류된 사유 전부가 들어가고, 분류되지 않은 메시지 조각이 있으면
    ``unclassified_messages`` 에 남는다. 이 두 정보가 '상한 단독 원인' 선언을 막는다.
    """
    now = time.time() if now is None else now
    metadata = (pod or {}).get("metadata") or {}
    uid = str(metadata.get("uid") or "")
    condition_messages = _pod_unschedulable_messages(pod)
    matched_events = correlate_events(events, uid=uid, now=now, window_seconds=window_seconds)
    evidence = [{"source": "pod_condition", "type": "PodScheduled", "message": message[:400]}
                for message in condition_messages]
    evidence.extend(matched_events)
    messages = list(condition_messages) + [row["message"] for row in matched_events]

    reasons, unclassified = [], []
    for message in messages:
        found = classify_pending_reasons(message)
        if not found:
            if CAP_MESSAGE_RE.search(str(message or "")):
                # 컨트롤러가 '노드그룹 상한' 이라고 직접 말한 문장이다. 분류된 사유는 없지만
                # 설명되지 않은 조각도 아니므로 미분류로 세지 않는다.
                continue
            unclassified.append(message[:400])
            continue
        for reason in found:
            if reason not in reasons:
                reasons.append(reason)
    if not messages:
        unclassified.append("")
    return {
        "namespace": str(metadata.get("namespace") or ""),
        "name": str(metadata.get("name") or ""),
        "uid": uid,
        "reasons": reasons or [REASON_PENDING_UNKNOWN],
        "reason": reasons[0] if reasons else REASON_PENDING_UNKNOWN,
        "unclassified_messages": unclassified,
        "has_unclassified": bool(unclassified),
        "nodegroup_targeting": pod_nodegroup_targeting(pod, nodegroup_name),
        "cap_message_seen": cap_message_seen(messages),
        "evidence": evidence,
        "has_evidence": bool(evidence),
        "created_at": str(metadata.get("creationTimestamp") or ""),
    }


# --------------------------------------------------------------------------- 용량/노드
def capacity_state(nodegroup_json, config, asg=None) -> dict:
    """경계(min/max)는 EKS 에서, **현재 용량은 검증된 ASG** 에서 읽는다.

    EKS ``DescribeNodegroup`` 의 ``desiredSize`` 는 클러스터 오토스케일러가 ASG 의
    ``DesiredCapacity`` 를 직접 바꾼 직후 지연될 수 있다. 그 값을 현재 용량으로 쓰면 이미 끝난
    증설을 '미달' 로, 또는 아직 안 올라간 상한을 'at max' 로 오보고한다. 그래서
    ``at_max``/현재 목표 비교는 ASG 값을 쓰고, EKS 값은 경계 비교와 참고용으로만 둔다.
    ASG 를 못 읽으면 현재 용량은 **unknown** 이며 at_max 를 선언하지 않는다.

    ``desired`` 는 오토스케일러가 움직이는 동적 값이라 드리프트 비교에 넣지 않는다.
    """
    nodegroup = (nodegroup_json or {}).get("nodegroup") or nodegroup_json or {}
    scaling = nodegroup.get("scalingConfig") or {}

    def _int_or_none(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    eks_min = _int_or_none(scaling.get("minSize"))
    eks_desired = _int_or_none(scaling.get("desiredSize"))
    eks_max = _int_or_none(scaling.get("maxSize"))
    declared_min = _config_int(config, "min_nodes")
    declared_max = _config_int(config, "max_nodes")

    drift = []
    if eks_min is not None and declared_min is not None and eks_min != declared_min:
        drift.append({"field": "min_nodes", "declared": declared_min, "aws": eks_min})
    if eks_max is not None and declared_max is not None and eks_max != declared_max:
        drift.append({"field": "max_nodes", "declared": declared_max, "aws": eks_max})

    declared_asgs = [str((group or {}).get("name") or "")
                     for group in ((nodegroup.get("resources") or {})
                                   .get("autoScalingGroups") or [])]
    declared_asgs = [name for name in declared_asgs if name]

    asg = asg or {}
    asg_name = str(asg.get("name") or "")
    # ASG 는 **노드그룹이 선언한 이름과 일치할 때만** 신뢰한다. 같은 이름의 ASG 를 다른
    # 노드그룹/클러스터에서 집어오는 사고를 막는다.
    asg_verified = bool(asg_name and asg_name in declared_asgs)
    asg_desired = _int_or_none(asg.get("desired_capacity")) if asg_verified else None
    asg_min = _int_or_none(asg.get("min_size")) if asg_verified else None
    asg_max = _int_or_none(asg.get("max_size")) if asg_verified else None
    asg_instance_ids = sorted(str(value) for value in (asg.get("instance_ids") or [])) \
        if asg_verified else []

    current_desired = asg_desired
    current_max = asg_max if asg_max is not None else eks_max
    at_max = (current_desired is not None and current_max is not None
              and current_desired >= current_max)
    health_issues = [str((issue or {}).get("code") or "")
                     for issue in ((nodegroup.get("health") or {}).get("issues") or [])]
    return {
        "nodegroup_name": str(nodegroup.get("nodegroupName")
                              or config_value(config, "nodegroup_name")),
        "cluster_name": str(nodegroup.get("clusterName")
                            or config_value(config, "cluster_name")),
        "eks_min": eks_min,
        "eks_desired": eks_desired,
        "eks_max": eks_max,
        "asg_name": asg_name,
        "asg_verified": asg_verified,
        "asg_min": asg_min,
        "asg_desired": asg_desired,
        "asg_max": asg_max,
        "asg_instance_ids": asg_instance_ids,
        "declared_autoscaling_groups": declared_asgs,
        "current_desired": current_desired,
        "current_max": current_max,
        "declared_min": declared_min,
        "declared_desired": _config_int(config, "desired_nodes"),
        "declared_max": declared_max,
        "at_max": bool(at_max),
        "headroom": None if (current_max is None or current_desired is None)
                    else current_max - current_desired,
        # 현재 목표를 모르면 'at max 아님' 이 아니라 '모름' 이다.
        "sizes_known": current_desired is not None and current_max is not None,
        "bounds_known": eks_min is not None and eks_max is not None,
        "eks_asg_desired_mismatch": (eks_desired is not None and asg_desired is not None
                                     and eks_desired != asg_desired),
        "status": str(nodegroup.get("status") or ""),
        "health_issues": [code for code in health_issues if code],
        "config_drift": drift,
    }


def _node_ready(node: dict) -> str:
    """``True`` / ``False`` / ``Unknown`` 을 그대로 돌려준다. Unknown 을 False 로 뭉개지 않는다."""
    for condition in ((node or {}).get("status") or {}).get("conditions") or []:
        if str((condition or {}).get("type") or "") == "Ready":
            return str(condition.get("status") or "Unknown")
    return "Unknown"


def target_group_nodes(nodes, config) -> dict:
    """대상 노드그룹 노드만 분리한다. 상한/Ready 판정은 이 목록으로만 한다."""
    nodegroup_name = str(config_value(config, "nodegroup_name"))
    target, other = [], []
    for node in nodes or []:
        metadata = (node or {}).get("metadata") or {}
        labels = metadata.get("labels") or {}
        row = {
            "name": str(metadata.get("name") or ""),
            "uid": str(metadata.get("uid") or ""),
            "nodegroup": str(labels.get(NODEGROUP_LABEL) or ""),
            "ready": _node_ready(node),
            "unschedulable": bool(((node or {}).get("spec") or {}).get("unschedulable")),
            "created_at": str(metadata.get("creationTimestamp") or ""),
            "instance_type": str(labels.get("node.kubernetes.io/instance-type") or ""),
        }
        (target if row["nodegroup"] == nodegroup_name else other).append(row)
    ready = [row for row in target if row["ready"] == "True" and not row["unschedulable"]]
    return {
        "nodegroup_name": nodegroup_name,
        "target_nodes": target,
        "target_total": len(target),
        "target_ready": len(ready),
        "target_not_ready": [row for row in target if row["ready"] != "True"],
        "target_unschedulable": [row for row in target if row["unschedulable"]],
        # 클러스터 전체는 **참고용**이다. 상한 판정에는 쓰지 않는다.
        "cluster_total": len(target) + len(other),
        "other_nodegroup_total": len(other),
    }


# --------------------------------------------------------------------------- exporter
def exporter_label_selectors() -> list:
    """kubectl ``-l`` 문자열. 순수 함수이므로 테스트에서 그대로 비교한다."""
    selectors = []
    for selector in EXPORTER_SELECTORS:
        if "match" in selector:
            pairs = selector["match"]
            selectors.append(",".join("%s=%s" % (key, pairs[key]) for key in sorted(pairs)))
        else:
            key, values = selector["in"]
            selectors.append("%s in (%s)" % (key, ",".join(values)))
    return selectors


def _matches_selector(labels: dict, selector: dict) -> bool:
    labels = labels or {}
    if "match" in selector:
        for key, value in selector["match"].items():
            if str(labels.get(key, "")) != str(value):
                return False
        return True
    key, values = selector["in"]
    return str(labels.get(key, "")) in values


def select_exporter_pods(pods, *, namespace=None) -> list:
    """**라벨 계약으로만** 관련 워크로드를 고른다. 이름 추측(``*-exporter``)은 하지 않는다.

    세 계약(PRODUCTION auto-discovery/deploy.sh 의 ``component``, WORKSHOP auto-discovery 의
    ``db-discovery/managed-by``, WORKSHOP Helm 차트의 ``app.kubernetes.io/name``)을 모두
    인식한다. 네임스페이스는 리포마다 다르므로(PRODUCTION ``db-monitoring``, WORKSHOP
    ``observability``) 하드코딩하지 않고 호출자가 필터를 줄 때만 적용한다.
    """
    selected = []
    for pod in pods or []:
        metadata = (pod or {}).get("metadata") or {}
        labels = metadata.get("labels") or {}
        if not any(_matches_selector(labels, selector) for selector in EXPORTER_SELECTORS):
            continue
        if namespace and str(metadata.get("namespace") or "") != str(namespace):
            continue
        status = (pod or {}).get("status") or {}
        container_statuses = status.get("containerStatuses") or []
        ready_flags = [bool((entry or {}).get("ready")) for entry in container_statuses]
        pod_ready = "Unknown"
        for condition in status.get("conditions") or []:
            if str((condition or {}).get("type") or "") == "Ready":
                pod_ready = str(condition.get("status") or "Unknown")
        selected.append({
            "namespace": str(metadata.get("namespace") or ""),
            "name": str(metadata.get("name") or ""),
            "uid": str(metadata.get("uid") or ""),
            "node": str(((pod or {}).get("spec") or {}).get("nodeName") or ""),
            "phase": str(status.get("phase") or ""),
            "ready_condition": pod_ready,
            "containers_ready": bool(ready_flags) and all(ready_flags),
            "container_count": len(container_statuses),
            "restarts": sum(int((entry or {}).get("restartCount") or 0)
                            for entry in container_statuses),
            "exporter_type": str(labels.get("exporter-type")
                                 or labels.get("db-discovery/exporter-type")
                                 or labels.get("app.kubernetes.io/name") or ""),
            "deployment": str(labels.get("dbops-deployment") or labels.get("app")
                              or labels.get("app.kubernetes.io/instance") or ""),
        })
    selected.sort(key=lambda row: (row["namespace"], row["name"]))
    return selected


def controller_health(deployment, *, enabled: bool, name_source="") -> dict:
    """우리 오토스케일러 Deployment 의 ready 상태.

    부재 판정은 조심스럽다. core 가 이름을 알려 준 경우(``name_source`` 가 config)만 '없다' 고
    말하고, 관용 이름으로 추측해서 찾지 못한 경우는 **absent 가 아니라 unknown** 이다 — 이름이
    다를 뿐 실제로는 떠 있을 수 있다.
    """
    name_known = str(name_source or "").startswith("config:")
    if deployment is None:
        return {"present": False, "ready": False, "ready_replicas": 0, "replicas": 0,
                "image_tags": [], "expected_absent": not enabled, "observed": True,
                "name_source": name_source,
                "absence_proven": bool(name_known or not enabled)}
    metadata = deployment.get("metadata") or {}
    status = deployment.get("status") or {}
    spec = deployment.get("spec") or {}
    containers = (((spec.get("template") or {}).get("spec") or {}).get("containers") or [])
    # 이미지 **태그만** 본다. env/envFrom 은 비밀값 경로이므로 읽지도 보고하지도 않는다.
    tags = []
    for container in containers:
        image = str((container or {}).get("image") or "")
        tags.append(image.rsplit(":", 1)[-1] if ":" in image.rsplit("/", 1)[-1] else "")
    ready_replicas = int(status.get("readyReplicas") or 0)
    replicas = int(spec.get("replicas") if spec.get("replicas") is not None else
                   status.get("replicas") or 0)
    return {
        "present": True,
        "observed": True,
        "absence_proven": True,
        "name": str(metadata.get("name") or ""),
        "namespace": str(metadata.get("namespace") or ""),
        "name_source": name_source,
        "ready": ready_replicas >= 1 and (replicas == 0 or ready_replicas >= replicas),
        "ready_replicas": ready_replicas,
        "replicas": replicas,
        "unavailable_replicas": int(status.get("unavailableReplicas") or 0),
        "image_tags": [tag for tag in tags if tag],
        "expected_absent": False,
    }


# --------------------------------------------------------------------------- 단계 사다리
def stage_ladder(sections) -> list:
    """서로 다른 사실을 **한 줄로 뭉치지 않는다**.

    ``sections`` 는 ``assess()`` 가 만든 {capacity, nodes, exporters, controller, instances,
    enabled} 매핑이다. 어떤 단계도 '스케일 이벤트가 발생했다' 고 주장하지 않는다 — 우리가 읽는
    것은 현재 상태(현재 목표 용량, 현재 인스턴스, 현재 Ready)뿐이다. 마지막 단계는 이 읽기
    경로에 Prometheus/AMP 증거원이 없으므로 항상 ``unverified`` 이며, 어떤 경우에도 '메트릭 수집
    성공' 으로 보고하지 않는다.
    """
    sections = sections or {}
    capacity = sections.get("capacity") or {}
    nodes = sections.get("nodes") or {}
    exporters = sections.get("exporters") or {}
    controller = sections.get("controller") or {}
    instances = sections.get("instances") or {}
    enabled = bool(sections.get("enabled"))
    stages = []

    if not controller.get("observed"):
        state, evidence = STATE_UNKNOWN, "autoscaler Deployment could not be read"
    elif not controller.get("present"):
        if not enabled:
            state = STATE_EXPECTED_ABSENT
            evidence = "config enabled=false, controller absence is not a defect"
        elif not controller.get("absence_proven"):
            state = STATE_UNKNOWN
            evidence = ("no Deployment under the conventional name %r and the caller did not "
                        "supply the rendered name; absence is not proven"
                        % CONTROLLER_NAME_FALLBACK)
        else:
            state = STATE_ABSENT
            evidence = "autoscaler Deployment is absent in the configured namespace"
    elif controller.get("ready"):
        state = STATE_CONFIRMED
        evidence = "readyReplicas=%s/%s" % (controller.get("ready_replicas"),
                                            controller.get("replicas"))
    else:
        state = STATE_NOT_CONFIRMED
        evidence = "readyReplicas=%s/%s" % (controller.get("ready_replicas"),
                                            controller.get("replicas"))
    stages.append({"stage": STAGE_CA_RUNNING, "state": state, "evidence": evidence,
                   "means": "controller pods are running right now; it does NOT mean AWS "
                            "capacity changed"})

    desired = capacity.get("current_desired")
    if not capacity.get("asg_verified"):
        state = STATE_UNKNOWN
        evidence = ("the nodegroup's Auto Scaling group could not be read and verified against "
                    "nodegroup.resources.autoScalingGroups")
    elif not capacity.get("sizes_known"):
        state, evidence = STATE_UNKNOWN, "current desired/max capacity could not be read"
    elif not instances.get("observed"):
        state, evidence = STATE_UNKNOWN, "EC2 instance list could not be read"
    else:
        running = int(instances.get("running") or 0)
        state = STATE_CONFIRMED if running >= int(desired or 0) else STATE_NOT_CONFIRMED
        evidence = ("ASG %s running=%d pending=%d vs DesiredCapacity=%s (current state, not a "
                    "scale event)" % (capacity.get("asg_name"), running,
                                      int(instances.get("pending") or 0), desired))
    stages.append({"stage": STAGE_AWS_CAPACITY, "state": state, "evidence": evidence,
                   "means": "current AWS capacity matches the current desired capacity; it "
                            "does NOT mean nodes are Ready"})

    if not nodes.get("observed"):
        state, evidence = STATE_UNKNOWN, "node list could not be read"
    elif not capacity.get("sizes_known"):
        state, evidence = STATE_UNKNOWN, "desired capacity unknown, Ready count cannot be judged"
    else:
        ready = int(nodes.get("target_ready") or 0)
        state = STATE_CONFIRMED if ready >= int(desired or 0) else STATE_NOT_CONFIRMED
        evidence = "target-nodegroup Ready nodes=%d vs desired=%s (cluster-wide total=%s)" % (
            ready, desired, nodes.get("cluster_total"))
    stages.append({"stage": STAGE_NODES_READY, "state": state, "evidence": evidence,
                   "means": "nodes joined and are Ready; it does NOT mean exporters are Ready"})

    if not exporters.get("observed"):
        state, evidence = STATE_UNKNOWN, "exporter pod list could not be read"
    elif not exporters.get("total"):
        state = STATE_NOT_CONFIRMED
        evidence = "no pod matched the repository exporter label contracts (%s)" % (
            " | ".join(exporter_label_selectors()))
    elif int(exporters.get("ready") or 0) == int(exporters.get("total") or 0):
        state = STATE_CONFIRMED
        evidence = "exporter pods Running+Ready=%s/%s" % (exporters.get("ready"),
                                                          exporters.get("total"))
    else:
        state = STATE_NOT_CONFIRMED
        evidence = "exporter pods Running+Ready=%s/%s" % (exporters.get("ready"),
                                                          exporters.get("total"))
    stages.append({"stage": STAGE_EXPORTERS_READY, "state": state, "evidence": evidence,
                   "means": "exporter containers are Ready; it does NOT mean any metric was "
                            "scraped or stored"})

    stages.append({
        "stage": STAGE_SCRAPE,
        "state": STATE_UNVERIFIED,
        "evidence": "no Prometheus/AMP query evidence is available in this read-only path",
        "means": "metric collection success cannot be asserted here; verify separately with a "
                 "Prometheus or AMP query against the exporter targets",
    })
    return stages


# --------------------------------------------------------------------------- 판정
def _attribute_pending(pods, capacity) -> dict:
    """Pending 파드를 상한 귀속/비귀속/혼재/진행중/미분류로 나눈다.

    상한을 **단독 원인**으로 선언하는 조건은 좁다: 상한에 도달해 있고, 파드가 이 노드그룹을
    대상으로 할 수 있고, 분류된 사유가 모두 '노드 추가로 풀릴 수 있는' 것이고, 미분류 조각이
    없어야 한다. 하나라도 어긋나면 ``mixed`` 로 남겨 사람이 판단하게 한다.
    """
    at_max = bool(capacity.get("at_max"))
    attributed, unrelated, mixed, unclassified, in_flight = [], [], [], [], []
    by_reason = {}
    for pod in pods:
        reasons = list(pod["reasons"])
        for reason in reasons:
            by_reason[reason] = by_reason.get(reason, 0) + 1
        targeting = pod["nodegroup_targeting"]
        in_scope = targeting in (TARGETING_TARGETS, TARGETING_UNCONSTRAINED)
        capacity_shaped = [reason for reason in reasons if reason in CAP_ATTRIBUTABLE]
        other_reasons = [reason for reason in reasons
                         if reason not in CAP_ATTRIBUTABLE
                         and reason != REASON_PENDING_PROVISIONING]
        clean = bool(capacity_shaped) and not other_reasons and not pod["has_unclassified"]
        row = dict(pod)
        row["capacity_shaped_reasons"] = capacity_shaped
        row["other_reasons"] = other_reasons
        row["cap_related"] = bool(at_max and in_scope and clean)
        row["cap_sole_cause"] = row["cap_related"]

        if row["cap_related"]:
            row["explanation"] = ("nodegroup is at its maximum and every classified reason for "
                                  "this pod is one that an additional node could satisfy")
            attributed.append(row)
        elif at_max and in_scope and capacity_shaped:
            row["explanation"] = ("capacity-shaped reasons %s are mixed with %s; the cap is a "
                                  "candidate but NOT proven to be the sole cause"
                                  % (capacity_shaped,
                                     other_reasons or ["unclassified scheduler text"]))
            mixed.append(row)
        elif reasons == [REASON_PENDING_PROVISIONING]:
            row["explanation"] = "scale-out is in flight; not a failure yet"
            in_flight.append(row)
        elif reasons == [REASON_PENDING_UNKNOWN] or (pod["has_unclassified"]
                                                     and not capacity_shaped
                                                     and not other_reasons):
            row["explanation"] = ("the Pending reason could not be classified; this is NOT "
                                  "treated as healthy")
            unclassified.append(row)
        elif targeting == TARGETING_UNKNOWN:
            row["explanation"] = ("the pod's node affinity could not be evaluated against this "
                                  "nodegroup, so no cap attribution is made")
            mixed.append(row)
        else:
            if not at_max:
                row["explanation"] = ("the nodegroup is below its maximum, so the cap is not the "
                                      "cause (targeting=%s)" % targeting)
            elif not in_scope:
                row["explanation"] = ("the pod's own constraints exclude this nodegroup "
                                      "(targeting=%s), so our cap is not the cause" % targeting)
            else:
                row["explanation"] = ("blocked for scheduling/infrastructure reasons %s; raising "
                                      "the maximum alone is unlikely to schedule this pod"
                                      % reasons)
            unrelated.append(row)
    return {
        "total": len(pods),
        "by_reason": by_reason,
        "cap_attributed": attributed,
        "cap_attributed_total": len(attributed),
        "cap_unrelated": unrelated,
        "cap_unrelated_total": len(unrelated),
        "mixed_causes": mixed,
        "mixed_causes_total": len(mixed),
        "provisioning_in_flight": in_flight,
        "unclassified": unclassified,
        "unclassified_total": len(unclassified),
    }


def _section(observation, key) -> dict:
    return (observation or {}).get(key) or {}


def assess(observation, config, *, now=None) -> dict:
    """순수 판정. 네트워크/파일/subprocess 접근이 없다 — fixture 로 모든 분기를 재현한다."""
    now = time.time() if now is None else now
    enabled = bool(config_value(config, "enabled"))
    unknowns = list((observation or {}).get("unknowns") or [])

    nodegroup_section = _section(observation, "nodegroup")
    asg_section = _section(observation, "asg")
    capacity = capacity_state(nodegroup_section.get("data"), config,
                              asg=asg_section.get("data") if asg_section.get("ok") else None)
    capacity["observed"] = bool(nodegroup_section.get("ok"))
    capacity["asg_observed"] = bool(asg_section.get("ok"))
    if not nodegroup_section.get("ok"):
        capacity["at_max"] = False
        capacity["sizes_known"] = False
        capacity["bounds_known"] = False
        capacity["config_drift"] = []

    nodes_section = _section(observation, "nodes")
    nodes = target_group_nodes(nodes_section.get("items"), config)
    nodes["observed"] = bool(nodes_section.get("ok"))

    instances_section = _section(observation, "instances")
    instances = {
        "observed": bool(instances_section.get("ok")),
        "running": int(instances_section.get("running") or 0),
        "pending": int(instances_section.get("pending") or 0),
        "ids": list(instances_section.get("ids") or []),
        "unverified_ids": list(instances_section.get("unverified_ids") or []),
    }

    events_section = _section(observation, "events")
    events = events_section.get("items") or []
    window = int((observation or {}).get("event_window_seconds") or 1800)
    pending_section = _section(observation, "pending_pods")
    classified = [classify_pending_pod(pod, events, now=now, window_seconds=window,
                                       nodegroup_name=config_value(config, "nodegroup_name"))
                  for pod in (pending_section.get("items") or [])]
    pending = _attribute_pending(classified, capacity)
    pending["observed"] = bool(pending_section.get("ok"))
    pending["event_window_seconds"] = window
    pending["events_observed"] = bool(events_section.get("ok"))

    exporter_section = _section(observation, "exporter_pods")
    exporter_pods = select_exporter_pods(exporter_section.get("items"))
    ready_pods = [pod for pod in exporter_pods
                  if pod["phase"] == "Running" and pod["ready_condition"] == "True"
                  and pod["containers_ready"]]
    ready_uids = set(pod["uid"] for pod in ready_pods)
    exporters = {
        "observed": bool(exporter_section.get("ok")),
        "selectors": exporter_label_selectors(),
        "total": len(exporter_pods),
        "ready": len(ready_pods),
        "pods": exporter_pods,
        "not_ready": [pod for pod in exporter_pods if pod["uid"] not in ready_uids],
        "scrape_verified": False,
    }

    controller_section = _section(observation, "controller_deployment")
    name, name_source = controller_name(config)
    if not controller_section.get("ok"):
        controller = {"present": False, "observed": False, "ready": False, "ready_replicas": 0,
                      "replicas": 0, "image_tags": [], "expected_absent": False,
                      "absence_proven": False, "name_source": name_source}
    else:
        controller = controller_health(controller_section.get("data"), enabled=enabled,
                                      name_source=name_source)
    controller["queried_name"] = name
    controller["configmap_present"] = bool(_section(observation,
                                                    "controller_configmap").get("present"))
    controller["status_configmap_present"] = bool(
        _section(observation, "controller_status_configmap").get("present"))
    controller["status_summary"] = _section(observation,
                                            "controller_status_configmap").get("summary") or ""
    logs = _section(observation, "controller_logs")
    controller["log_lines"] = list(logs.get("lines") or [])
    controller["log_requested"] = bool(logs.get("requested"))
    controller["log_observed"] = bool(logs.get("ok"))
    controller["declared_image_tag"] = str(config_value(config, "image_tag"))

    sections = {"capacity": capacity, "nodes": nodes, "exporters": exporters,
                "controller": controller, "instances": instances, "enabled": enabled}
    stages = stage_ladder(sections)

    reasons = []
    if not enabled:
        reasons.append(REASON_DISABLED)
    if capacity.get("at_max"):
        reasons.append(REASON_AT_MAX)
    if capacity.get("config_drift"):
        reasons.append(REASON_CONFIG_DRIFT)
    if capacity.get("health_issues"):
        reasons.append(REASON_NODEGROUP_UNHEALTHY)
    if controller.get("observed") and not controller.get("ready") \
            and not controller.get("expected_absent") and controller.get("absence_proven"):
        reasons.append(REASON_CONTROLLER_UNHEALTHY)
    if nodes.get("observed") and (nodes.get("target_not_ready")
                                  or nodes.get("target_unschedulable")):
        reasons.append(REASON_NODES_NOT_READY)
    if pending.get("mixed_causes_total"):
        reasons.append(REASON_PENDING_MIXED)
    for reason in sorted(pending["by_reason"]):
        if reason not in reasons:
            reasons.append(reason)
    if pending.get("unclassified_total") and REASON_PENDING_UNKNOWN not in reasons:
        reasons.append(REASON_PENDING_UNKNOWN)
    if unknowns and REASON_API_ERROR not in reasons:
        reasons.append(REASON_API_ERROR)

    health = HEALTH_OK

    def _raise_to(level, current):
        return level if HEALTH_SEVERITY[level] > HEALTH_SEVERITY[current] else current

    if capacity.get("at_max"):
        health = _raise_to(HEALTH_AT_MAX, health)
    for reason in reasons:
        if reason in DEGRADING_REASONS or reason == REASON_PENDING_UNKNOWN:
            health = _raise_to(HEALTH_DEGRADED, health)
    # 상한이 아닌데 용량형 Pending 이 남아 있으면 증설이 수요를 못 따라간 것이다.
    if not capacity.get("at_max"):
        for reason in CAP_ATTRIBUTABLE:
            if pending["by_reason"].get(reason):
                health = _raise_to(HEALTH_DEGRADED, health)
    # 모르는 것은 절대 healthy 가 아니다. 미관측 섹션과 '크기를 못 읽은' 경우도 unknown 이다.
    unknown_triggers = [
        ("unknowns", bool(unknowns)),
        ("nodegroup_unreadable", not capacity.get("observed")),
        ("asg_unverified", not capacity.get("asg_verified")),
        ("capacity_sizes_unknown", not capacity.get("sizes_known")),
        ("instances_unreadable", not instances.get("observed")),
        ("nodes_unreadable", not nodes.get("observed")),
        ("pending_unreadable", not pending.get("observed")),
        ("events_unreadable", not pending.get("events_observed")),
        ("exporters_unreadable", not exporters.get("observed")),
        ("controller_unreadable", not controller.get("observed")),
        ("controller_absence_unproven", controller.get("observed")
         and not controller.get("present") and not controller.get("absence_proven")),
    ]
    blocking = [name for name, triggered in unknown_triggers if triggered]
    if blocking:
        health = _raise_to(HEALTH_UNKNOWN, health)
        if REASON_API_ERROR not in reasons and ("unknowns" in blocking
                                                or any(name.endswith("unreadable")
                                                       for name in blocking)):
            reasons.append(REASON_API_ERROR)

    report = {
        "schema_version": SCHEMA_VERSION,
        "command": "status",
        "read_only": True,
        "actions_taken": [],
        "health": health,
        "exit_code": EXIT_BY_HEALTH[health],
        "reasons": reasons,
        "enabled": enabled,
        "config": config_snapshot(config),
        "capacity": capacity,
        "nodes": nodes,
        "instances": instances,
        "pending": pending,
        "exporters": exporters,
        "controller": controller,
        "stages": stages,
        "unknowns": unknowns,
        "unknown_triggers": blocking,
        "observed_at": int(now),
    }
    report["evidence"] = _evidence_rows(report)
    report["guidance_ko"] = guidance_ko(report)
    return report


def _evidence_rows(report) -> list:
    """사람이 결론을 되짚을 수 있는 최소 증거행. 결론만 적고 근거를 빼지 않는다."""
    rows = []
    capacity = report["capacity"]
    if capacity.get("observed"):
        rows.append({"topic": "capacity",
                     "fact": "EKS nodegroup %s bounds min/max = %s/%s (eks desiredSize=%s, "
                             "used only as a reference)" % (
                                 capacity.get("nodegroup_name"), capacity.get("eks_min"),
                                 capacity.get("eks_max"), capacity.get("eks_desired")),
                     "source": "eks describe-nodegroup"})
    if capacity.get("asg_verified"):
        rows.append({"topic": "capacity_current",
                     "fact": "verified ASG %s DesiredCapacity=%s max=%s" % (
                         capacity.get("asg_name"), capacity.get("asg_desired"),
                         capacity.get("asg_max")),
                     "source": "autoscaling describe-auto-scaling-groups"})
    else:
        rows.append({"topic": "capacity_current",
                     "fact": "the nodegroup's ASG was not read and verified, so the current "
                             "desired capacity and at-max state are unknown",
                     "source": "autoscaling describe-auto-scaling-groups"})
    if capacity.get("eks_asg_desired_mismatch"):
        rows.append({"topic": "capacity_lag",
                     "fact": "EKS desiredSize=%s differs from ASG DesiredCapacity=%s; the ASG "
                             "value is authoritative for current capacity" % (
                                 capacity.get("eks_desired"), capacity.get("asg_desired")),
                     "source": "eks vs autoscaling"})
    for drift in capacity.get("config_drift") or []:
        rows.append({"topic": "config_drift",
                     "fact": "%s declared=%s aws=%s" % (drift["field"], drift["declared"],
                                                        drift["aws"]),
                     "source": "config vs eks describe-nodegroup"})
    nodes = report["nodes"]
    if nodes.get("observed"):
        rows.append({"topic": "nodes",
                     "fact": "target nodegroup Ready %s/%s (cluster-wide nodes %s are NOT used "
                             "for the at-max judgement)" % (
                                 nodes.get("target_ready"), nodes.get("target_total"),
                                 nodes.get("cluster_total")),
                     "source": "kubectl get nodes"})
    buckets = (("pending_cap_attributed", "cap_attributed"),
               ("pending_mixed_causes", "mixed_causes"),
               ("pending_not_caused_by_cap", "cap_unrelated"),
               ("pending_unclassified", "unclassified"),
               ("pending_provisioning", "provisioning_in_flight"))
    for topic, key in buckets:
        for pod in report["pending"].get(key) or []:
            rows.append({"topic": topic,
                         "fact": "%s/%s reasons=%s targeting=%s" % (
                             pod["namespace"], pod["name"], pod["reasons"],
                             pod["nodegroup_targeting"]),
                         "explanation": pod["explanation"],
                         "evidence": pod["evidence"],
                         "source": "pod condition + UID-correlated recent events"})
    for name in report.get("unknown_triggers") or []:
        rows.append({"topic": "unknown", "fact": name, "source": "assess"})
    for unknown in report.get("unknowns") or []:
        rows.append({"topic": "unknown", "fact": unknown.get("detail", ""),
                     "source": unknown.get("probe", "")})
    return rows


def guidance_ko(report) -> list:
    """운영자용 한국어 안내(선택적 표시). 자동 조치는 하지 않는다 — 안내만 한다."""
    lines = []
    for reason in report.get("reasons") or []:
        text = GUIDANCE_KO.get(reason)
        if text and text not in lines:
            lines.append("[%s] %s" % (reason, text))
    pending = report.get("pending") or {}
    capacity = report.get("capacity") or {}
    if capacity.get("at_max") and not pending.get("cap_attributed_total") \
            and not pending.get("mixed_causes_total") and pending.get("total"):
        lines.append("[NODEGROUP_AT_MAX] 상한에 도달했지만 현재 Pending 파드의 사유는 상한과 "
                     "직접 연결되지 않습니다(affinity/taint/PVC/quota 등). 상한만 올려서는 "
                     "해결되지 않을 수 있습니다.")
    if pending.get("mixed_causes_total"):
        lines.append("[PENDING_MIXED_CAUSES] 용량 사유와 그 외 사유가 섞인 파드가 "
                     "%d건 있습니다. 상한을 단독 원인으로 결론내지 말고 describe pod 로 "
                     "확인하세요." % pending.get("mixed_causes_total"))
    if report.get("health") == HEALTH_UNKNOWN:
        lines.append("[unknown] 일부 조회가 실패했거나 확인되지 않은 항목(%s)이 있습니다. 이 "
                     "결과를 정상으로 해석하지 마세요."
                     % ", ".join(report.get("unknown_triggers") or []))
    lines.append("[scrape] exporter 가 Ready 라는 사실은 메트릭 수집 성공의 증거가 아닙니다. "
                 "Prometheus/AMP 에서 별도로 확인하세요.")
    return lines


# --------------------------------------------------------------------------- I/O (읽기 전용)
# 이 모듈이 낼 수 있는 kubectl 동사 전체. 이 allowlist 밖의 동사는 조립되지 않는다(쓰기 경로가
# 버그로도 생기지 않게 한다).
KUBE_READ_VERBS = ("get", "logs")
AWS_READ_OPERATIONS = (("eks", "describe-nodegroup"),
                       ("autoscaling", "describe-auto-scaling-groups"),
                       ("ec2", "describe-instances"))

MAX_ERROR_CHARS = 300
CONTROLLER_STATUS_CONFIGMAP = "cluster-autoscaler-status"


class ReadOnlyViolation(Exception):
    """진단이 읽기 전용 allowlist 밖을 호출하려 한 배선 오류. 운영 사유가 아니다."""


def _unknown(probe, detail) -> dict:
    return {"probe": probe, "detail": str(detail)[:MAX_ERROR_CHARS]}


def _run_kube(kube_runner, argv, *, timeout, unknowns, probe):
    if not argv or argv[0] not in KUBE_READ_VERBS:
        raise ReadOnlyViolation("kubectl verb %r is not in the read-only allowlist" % (
            argv[0] if argv else ""))
    for argument in argv:
        if str(argument).startswith(("--context", "--kubeconfig", "--server", "--token",
                                     "--as", "--username", "--password")):
            # 신원/컨텍스트 선택은 core 가 검증해서 runner 에 묶어 준다. 여기서 다시 고르면
            # 검증되지 않은 주변 환경을 쓰게 된다.
            raise ReadOnlyViolation("identity/context flags are owned by the caller's runner")
    try:
        rc, out, err = kube_runner(list(argv), stdin=None, timeout=timeout)
    except Exception as exc:
        unknowns.append(_unknown(probe, "%s: %s" % (type(exc).__name__, exc)))
        return None, None
    if rc != 0:
        # rc!=0 을 '없음' 으로 읽지 않는다. 판정 불가로 남긴다.
        unknowns.append(_unknown(probe, "kubectl rc=%s: %s" % (rc, (err or out or "").strip())))
        return None, None
    return out, err


def _kube_json(kube_runner, argv, *, timeout, unknowns, probe, allow_absent=False):
    out, _ = _run_kube(kube_runner, list(argv) + ["-o", "json"], timeout=timeout,
                       unknowns=unknowns, probe=probe)
    if out is None:
        return {"ok": False, "items": [], "data": None, "present": False}
    text = (out or "").strip()
    if not text:
        if allow_absent:
            return {"ok": True, "items": [], "data": None, "present": False}
        unknowns.append(_unknown(probe, "empty response body"))
        return {"ok": False, "items": [], "data": None, "present": False}
    try:
        body = json.loads(text)
    except ValueError as exc:
        unknowns.append(_unknown(probe, "unparsable JSON: %s" % exc))
        return {"ok": False, "items": [], "data": None, "present": False}
    if isinstance(body, dict) and body.get("kind") == "Status":
        unknowns.append(_unknown(probe, "API Status reason=%s" % (body.get("reason") or "")))
        return {"ok": False, "items": [], "data": None, "present": False}
    if isinstance(body, dict) and "items" in body:
        if (body.get("metadata") or {}).get("continue"):
            # 부분 목록으로 '없다' 고 결론내면 거짓 healthy 가 된다.
            unknowns.append(_unknown(probe, "partial list (continue token present)"))
            return {"ok": False, "items": [], "data": None, "present": False}
        return {"ok": True, "items": list(body.get("items") or []), "data": body,
                "present": True}
    return {"ok": True, "items": [], "data": body, "present": True}


def _run_aws(aws_runner, argv, *, timeout, unknowns, probe):
    if len(argv) < 2 or (argv[0], argv[1]) not in AWS_READ_OPERATIONS:
        raise ReadOnlyViolation("aws operation %s is not in the read-only allowlist"
                                % " ".join(argv[:2]))
    try:
        rc, out, err = aws_runner(list(argv), stdin=None, timeout=timeout)
    except Exception as exc:
        unknowns.append(_unknown(probe, "%s: %s" % (type(exc).__name__, exc)))
        return None
    if rc != 0:
        unknowns.append(_unknown(probe, "aws rc=%s: %s" % (rc, (err or out or "").strip())))
        return None
    try:
        return json.loads((out or "").strip() or "null")
    except ValueError as exc:
        unknowns.append(_unknown(probe, "unparsable JSON: %s" % exc))
        return None


def _status_configmap_summary(configmap) -> str:
    """CA status ConfigMap 의 요약 문자열만 꺼낸다. 전체 본문을 로그에 싣지 않는다."""
    data = ((configmap or {}).get("data") or {})
    for key in ("status", "cluster-autoscaler-status"):
        text = str(data.get(key) or "")
        if text:
            return text[:600]
    return ""


def _declared_asg_names(nodegroup_json) -> list:
    nodegroup = (nodegroup_json or {}).get("nodegroup") or nodegroup_json or {}
    names = [str((group or {}).get("name") or "")
             for group in ((nodegroup.get("resources") or {}).get("autoScalingGroups") or [])]
    return [name for name in names if name]


def collect_status(config, *, kube_runner, aws_runner, now=None, include_logs=False,
                   log_tail_lines=50, event_window_seconds=1800, timeout=30) -> dict:
    """유일한 I/O 함수. 읽기만 하고, 실패를 성공이나 부재로 바꾸지 않는다.

    호출자(core)가 신원/계정·리전/kube 컨텍스트를 검증한 runner 를 넘긴다. Secret 은 조회하지
    않는다. 로그는 선택이고 줄 수가 제한된다.
    """
    now = time.time() if now is None else now
    unknowns = []
    namespace = str(config_value(config, "namespace"))
    cluster_name = str(config_value(config, "cluster_name"))
    nodegroup_name = str(config_value(config, "nodegroup_name"))

    nodegroup_json = _run_aws(aws_runner,
                              ["eks", "describe-nodegroup", "--cluster-name", cluster_name,
                               "--nodegroup-name", nodegroup_name, "--output", "json"],
                              timeout=timeout, unknowns=unknowns, probe="eks_describe_nodegroup")
    nodegroup = {"ok": nodegroup_json is not None, "data": nodegroup_json}

    # 노드그룹이 선언한 ASG 이름만 조회한다. 이름을 우리가 짓지 않으므로 같은 이름의 다른
    # 클러스터 ASG 를 집어올 수 없다. 1개가 아니면 현재 용량을 단정하지 않는다.
    declared_asgs = _declared_asg_names(nodegroup_json)
    asg = {"ok": False, "data": None}
    if len(declared_asgs) == 1:
        payload = _run_aws(aws_runner,
                           ["autoscaling", "describe-auto-scaling-groups",
                            "--auto-scaling-group-names", declared_asgs[0],
                            "--output", "json"],
                           timeout=timeout, unknowns=unknowns,
                           probe="autoscaling_describe_auto_scaling_groups")
        groups = (payload or {}).get("AutoScalingGroups") or []
        match = None
        for group in groups:
            if str((group or {}).get("AutoScalingGroupName") or "") == declared_asgs[0]:
                match = group
                break
        if match is None:
            if payload is not None:
                unknowns.append(_unknown("autoscaling_describe_auto_scaling_groups",
                                         "declared ASG %s was not returned" % declared_asgs[0]))
        else:
            asg = {"ok": True, "data": {
                "name": str(match.get("AutoScalingGroupName") or ""),
                "desired_capacity": match.get("DesiredCapacity"),
                "min_size": match.get("MinSize"),
                "max_size": match.get("MaxSize"),
                "instance_ids": [str((entry or {}).get("InstanceId") or "")
                                 for entry in match.get("Instances") or []
                                 if (entry or {}).get("InstanceId")],
                "instance_lifecycle_states": sorted(set(
                    str((entry or {}).get("LifecycleState") or "")
                    for entry in match.get("Instances") or [])),
            }}
    elif nodegroup_json is not None:
        unknowns.append(_unknown("autoscaling_describe_auto_scaling_groups",
                                 "nodegroup declares %d Auto Scaling groups; current capacity "
                                 "is not asserted" % len(declared_asgs)))

    # EC2 는 **클러스터 태그와 노드그룹 태그를 함께** 걸어 같은 이름의 다른 클러스터 관리형
    # 노드그룹이 섞이지 않게 한다. 그 위에 검증된 ASG 멤버십으로 한 번 더 교차 검증한다.
    instances_json = _run_aws(
        aws_runner,
        ["ec2", "describe-instances",
         "--filters", "Name=tag:eks:cluster-name,Values=%s" % cluster_name,
         "Name=tag:eks:nodegroup-name,Values=%s" % nodegroup_name,
         "Name=instance-state-name,Values=pending,running",
         "--output", "json"],
        timeout=timeout, unknowns=unknowns, probe="ec2_describe_instances")
    asg_member_ids = set((asg.get("data") or {}).get("instance_ids") or [])
    running, pending_instances, unverified = [], [], []
    if instances_json is not None:
        for reservation in instances_json.get("Reservations") or []:
            for instance in (reservation or {}).get("Instances") or []:
                identifier = str((instance or {}).get("InstanceId") or "")
                if not identifier:
                    continue
                state = str(((instance or {}).get("State") or {}).get("Name") or "")
                if asg["ok"] and identifier not in asg_member_ids:
                    # 태그는 맞지만 검증된 ASG 멤버가 아니다 → 집계에 넣지 않고 드러낸다.
                    unverified.append(identifier)
                    continue
                if not asg["ok"]:
                    unverified.append(identifier)
                    continue
                if state == "running":
                    running.append(identifier)
                elif state == "pending":
                    pending_instances.append(identifier)
                else:
                    unverified.append(identifier)
    instances = {"ok": instances_json is not None and asg["ok"],
                 "ids": sorted(running + pending_instances),
                 "running": len(running),
                 "pending": len(pending_instances),
                 "unverified_ids": sorted(unverified)}

    # 노드는 한 번만 가져와서 대상 노드그룹과 나머지를 **클라이언트에서** 나눈다. 상한 판정이
    # 클러스터 전체 노드 수에 오염되지 않게 하려면 두 수를 모두 알아야 한다.
    nodes = _kube_json(kube_runner, ["get", "nodes"], timeout=timeout, unknowns=unknowns,
                       probe="kube_get_nodes")

    pending_pods = _kube_json(kube_runner,
                              ["get", "pods", "--all-namespaces",
                               "--field-selector", "status.phase=Pending"],
                              timeout=timeout, unknowns=unknowns, probe="kube_get_pending_pods")

    events = _kube_json(kube_runner, ["get", "events", "--all-namespaces"], timeout=timeout,
                        unknowns=unknowns, probe="kube_get_events")

    exporter_items = []
    exporter_ok = True
    for index, selector in enumerate(exporter_label_selectors()):
        result = _kube_json(kube_runner,
                            ["get", "pods", "--all-namespaces", "-l", selector],
                            timeout=timeout, unknowns=unknowns,
                            probe="kube_get_exporter_pods[%d]" % index)
        if not result["ok"]:
            exporter_ok = False
            continue
        exporter_items.extend(result["items"])
    seen = set()
    deduped = []
    for pod in exporter_items:
        uid = str(((pod or {}).get("metadata") or {}).get("uid") or "")
        key = uid or json.dumps(pod, sort_keys=True)[:200]
        if key in seen:
            continue
        seen.add(key)
        deduped.append(pod)
    exporter_pods = {"ok": exporter_ok, "items": deduped}

    name, name_source = controller_name(config)
    controller_deployment = _kube_json(
        kube_runner, ["get", "deployment", name, "-n", namespace, "--ignore-not-found"],
        timeout=timeout, unknowns=unknowns, probe="kube_get_autoscaler_deployment",
        allow_absent=True)
    controller_configmap = _kube_json(
        kube_runner, ["get", "configmap", name, "-n", namespace, "--ignore-not-found"],
        timeout=timeout, unknowns=unknowns, probe="kube_get_autoscaler_configmap",
        allow_absent=True)
    status_configmap = _kube_json(
        kube_runner, ["get", "configmap", CONTROLLER_STATUS_CONFIGMAP, "-n", namespace,
                      "--ignore-not-found"],
        timeout=timeout, unknowns=unknowns, probe="kube_get_autoscaler_status_configmap",
        allow_absent=True)
    status_configmap["summary"] = _status_configmap_summary(status_configmap.get("data"))

    logs = {"requested": bool(include_logs), "ok": False, "lines": []}
    if include_logs:
        tail = max(1, min(int(log_tail_lines or 50), 200))
        out, _ = _run_kube(kube_runner,
                           ["logs", "deployment/%s" % name, "-n", namespace,
                            "--tail=%d" % tail],
                           timeout=timeout, unknowns=unknowns, probe="kube_autoscaler_logs")
        if out is not None:
            logs["ok"] = True
            logs["lines"] = [line[:400] for line in (out or "").splitlines()[-tail:]]

    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": int(now),
        "event_window_seconds": int(event_window_seconds),
        "controller_queried_name": name,
        "controller_name_source": name_source,
        "nodegroup": nodegroup,
        "asg": asg,
        "instances": instances,
        "nodes": nodes,
        "pending_pods": pending_pods,
        "events": events,
        "exporter_pods": exporter_pods,
        "controller_deployment": controller_deployment,
        "controller_configmap": controller_configmap,
        "controller_status_configmap": status_configmap,
        "controller_logs": logs,
        "unknowns": unknowns,
    }


def status_report(config, *, kube_runner, aws_runner, now=None, include_logs=False,
                  log_tail_lines=50, event_window_seconds=1800, timeout=30) -> dict:
    """core 의 ``status`` 서브커맨드가 호출하는 단일 진입점. 조회 실패로 예외를 올리지 않는다.

    실패는 ``unknowns`` 에 남고 health 는 ``unknown``(exit 6) 이 된다. 배선 오류
    (``ReadOnlyViolation``)만 예외로 올린다 — 조용히 감추면 읽기 전용 보장이 사라진다.
    """
    now = time.time() if now is None else now
    observation = collect_status(config, kube_runner=kube_runner, aws_runner=aws_runner,
                                 now=now, include_logs=include_logs,
                                 log_tail_lines=log_tail_lines,
                                 event_window_seconds=event_window_seconds, timeout=timeout)
    return assess(observation, config, now=now)

