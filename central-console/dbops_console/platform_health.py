"""platform_health.py — EKS/Prometheus 관리 상태 읽기(읽기 전용·보고 전용).

연결
  실제 기본 경로는 기존 ``dbops_console.diagnosis.AmpQueryClient.instant`` 를 재사용한다
  (SigV4 서명, 호스트는 리전에서 직접 구성, 워크스페이스 고정, 응답 크기/타임아웃 상한).
  ``instant()`` 의 반환은 Prometheus ``data`` 객체다(``{"resultType","result"}``).
  bootstrap 의 serve_argv 가 ``--metrics-origin`` 을 넘기지 않으므로 Usage 의 unsigned
  HTTPS 경로는 이 모듈의 기본 연결로 쓰지 않는다. ``origin`` 인자는 호환을 위해 받지만
  지원 경로가 아니며, 그것만 주어지면 ``unavailable`` 로 둔다(조용히 다른 소스로 바꾸지 않는다).

게이트
  ``enabled``(= 콘솔 시작 옵션 --enable-live)가 켜져 있고 region/workspace_id/cluster_name
  이 모두 명시됐을 때만 질의한다. 질의는 이 파일의 고정 카탈로그뿐이며 사용자·모델이
  PromQL 이나 엔드포인트를 넣는 경로가 없다(``arbitrary_promql`` = False).

cluster 라벨
  기본 질의에 ``cluster="<cluster_name>"`` 정확 일치 매처를 넣는다. 같은 AMP 워크스페이스에
  여러 EKS 가 remote_write 하는 환경에서 다른 클러스터 계열이 섞이지 않게 하기 위한
  필수 조건이며, ``cluster_name`` 이 없으면 아무 질의도 하지 않고 ``unavailable`` 이다.
  관리자 확인을 거친 단일 클러스터 로컬 Service 연결만 명시적으로 ``cluster=""`` 계열을
  조회할 수 있다. AMP나 단순 DNS 연결에는 이 모드를 허용하지 않으며 원시 라벨을 만들지 않는다.

수집 전제(없으면 그 그룹은 unknown 이고 0 으로 채우지 않는다)
  - kube-state-metrics: kube_pod_*, kube_node_* 계열
  - cadvisor(kubelet 내장): container_* 계열 — 이 모듈은 사용하지 않지만 전제 구분을 위해 표기
  - kubelet: kubelet_volume_stats_* 계열(PVC used/capacity)
  - prometheus self: prometheus_tsdb_*, prometheus_remote_storage_* 계열
  AMP 는 원격 질의 저장소이므로 remote_write 로 보내지 않는 self 지표는 비어 있을 수 있다.
  클러스터 내 local TSDB 를 직접 보는 경우와 구분해 ``origin.endpoint_kind`` 로 표기한다.

신선도
  instant 질의의 평가 시각(``time=``)은 표본의 원본 시각이 아니다. 따라서 값 계열마다
  원본 스크레이프 시각 질의를 따로 보내 그 시각으로만 나이를 계산한다.

  ``timestamp()`` 는 반드시 원시 selector 에만 적용한다. ``max by``/``sum``/``increase``
  같은 집계 결과에 ``timestamp()`` 를 쓰면 집계 출력 표본의 시각, 즉 질의 평가 시각이
  돌아오므로 신선도 검사가 항상 통과해 버린다. 그래서 시각 질의는
  ``min by (<값과 같은 차원>) (timestamp(<원시 selector>))`` 형태이고, 같은 차원에서
  정확히 한 계열이 일치할 때만 그 시각을 쓴다(다른 라벨 계열의 시각으로 대체하지 않는다).

  node 라벨이 없는 requests 계열은 ``kube_pod_info`` 로 node 를 붙이므로 requests 쪽과
  ``kube_pod_info`` 쪽 원본 시각을 둘 다 받아 같은 node 차원에서 보수적으로 min 한다.
  전역(글로벌) 최소 시각으로 대체하는 경로는 없다. 원본 시각을 못 읽으면 값을 쓰지 않고
  unknown 으로 둔다(fail-closed).

cluster 입력
  ``cluster_name`` 은 라벨 값으로 그대로 들어가므로 보수적 허용 문자 집합으로 검증한다.
  공백·제어문자·따옴표·중괄호 등 PromQL 을 바꿀 수 있는 문자는 거부하고, 그런 값이 오면
  질의를 한 건도 보내지 않는다(unavailable).
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "dbops.console.platform_health/v1"
CLUSTER_LABEL = "cluster"
DEFAULT_FRESHNESS_SECONDS = 180.0
DEFAULT_MAX_QUERIES = 32
#: eks(클러스터 내 Prometheus) 경로는 local TSDB self 지표 7종이 더해져 고정 카탈로그가
#: 42 질의를 쓴다(리드 산정 LEAD_HEALTH_QUERY_BUDGET.json). 상한을 임의로 올리지 않고
#: '카탈로그가 실제로 필요한 수' 만 허용하며, 그마저 이 하드 상한을 넘지 않는다.
#: 질의는 모두 고정 카탈로그의 instant 질의이고 사용자·모델이 추가하는 경로는 없다.
MAX_CATALOG_QUERIES = 64
DEFAULT_DEADLINE_SECONDS = 30.0
MAX_SERIES_PER_QUERY = 200
FUTURE_SKEW_TOLERANCE_SECONDS = 60.0

# 판정 임계(서버 계산, 고정값). 충족은 '추가 확인 대상'이며 원인·조치 확정이 아니다.
RESTART_RECENT_MIN = 1.0
NODE_REQUESTS_RATIO_ATTENTION = 0.90
PVC_USED_RATIO_ATTENTION = 0.85

_UNKNOWN_REASONS = ("not_collected", "stale", "query_failed", "ambiguous_series",
                    "denominator_missing", "timestamp_missing", "skipped_limit", "deadline",
                    "too_many_series", "overflow")

# cluster 라벨 값 허용 집합(EKS 클러스터 이름 범위). 여기서 벗어나면 질의를 한 건도 하지 않는다.
MAX_CLUSTER_NAME_LENGTH = 253
_CLUSTER_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")
_CLUSTER_FORBIDDEN = frozenset("\"'`\\{}(),=~|$*[]<>;&!?%^#@+")


class HealthError(RuntimeError):
    """이 모듈 내부 오류(호출자에게는 unknown/unavailable 로만 노출된다)."""


def validate_cluster(name: Any) -> str:
    """cluster 라벨 값 검증. 통과한 값만 PromQL 에 들어간다(이스케이프에 의존하지 않는다)."""
    if not isinstance(name, str) or not name:
        raise HealthError("cluster 이름이 비었습니다")
    if len(name) > MAX_CLUSTER_NAME_LENGTH:
        raise HealthError(f"cluster 이름이 {MAX_CLUSTER_NAME_LENGTH}자를 넘습니다")
    for char in name:
        code = ord(char)
        if char.isspace() or code < 0x20 or code == 0x7F:
            raise HealthError("cluster 이름에 공백·제어문자를 쓸 수 없습니다")
        if char in _CLUSTER_FORBIDDEN:
            raise HealthError(f"cluster 이름에 쓸 수 없는 문자가 있습니다: {char!r}")
    if not _CLUSTER_RE.match(name):
        raise HealthError("cluster 이름이 허용 문자 집합(영숫자와 . _ : / -)을 벗어났습니다")
    return name


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    text = datetime.fromtimestamp(float(stamp), timezone.utc).isoformat()
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def _selector(metric: str, cluster: str, extra: str = "", *,
              single_cluster_endpoint: bool = False) -> str:
    name = validate_cluster(cluster)
    matchers = f'{CLUSTER_LABEL}="{"" if single_cluster_endpoint else name}"'
    if extra:
        matchers = f"{matchers},{extra}"
    return f"{metric}{{{matchers}}}"


def _group_by(labels: tuple[str, ...]) -> str:
    return ", ".join(labels)


def _stamp(selector: str, labels: tuple[str, ...]) -> str:
    """원본 스크레이프 시각 질의.

    ``timestamp()`` 는 원시 selector 에만 적용하고 값과 같은 차원으로 ``min`` 집계한다.
    집계식(``max by``/``sum``/``increase``)에 ``timestamp()`` 를 씌우면 집계 출력 표본의
    시각(= 질의 평가 시각)이 돌아오므로 쓰지 않는다.
    """
    inner = f"timestamp({selector})"
    return f"min by ({_group_by(labels)}) ({inner})" if labels else f"min ({inner})"


def _stamp_joined_by_node(selector: str, pod_info: str) -> str:
    """node 라벨이 없는 계열의 원본 시각에 kube_pod_info 로 node 를 붙인다.

    값 쪽 join 과 같은 ``on (namespace, pod) group_left (node)`` 를 쓰고 pod_info 의 값은
    ``0 *`` 로 지워 시각만 남긴다. pod_info 자체의 원본 시각은 별도 질의로 받아 호출부에서
    같은 node 차원끼리 보수적으로 min 한다(전역 시각 대체 경로 없음).
    """
    return (f"min by (node) (timestamp({selector})"
            f" + on (namespace, pod) group_left (node) (0 * {pod_info}))")


def query_catalog(cluster: str, *, single_cluster_endpoint: bool = False) -> list[dict[str, Any]]:
    """고정 질의 카탈로그. 기본 selector 는 cluster 이름에 정확 일치한다.

    명시적으로 확인한 단일 클러스터의 로컬 연결은 ``cluster=""`` 계열만 읽는다.
    이름 있는 다른 클러스터 계열은 이 모드에서도 제외한다.

    각 항목의 ``observed_from`` 은 원본 수집 시각 질의 목록이며, ``timestamp()`` 는 원시
    selector 에만 적용된다(집계식에 씌우면 평가 시각이 돌아온다). 시각 질의가 둘인 항목은
    join 양쪽의 원본 시각을 받아 같은 차원에서 보수적으로 min 하기 위한 것이다.

    ``self_only`` 는 클러스터 내 local TSDB 를 직접 봐야 확인되는 항목이다. AMP 질의
    경로에서는 질의하지 않고 unknown 으로 남긴다(별도 로컬 조회는 연결하지 않았다).
    """
    cluster = validate_cluster(cluster)
    out: list[dict[str, Any]] = []

    def select(metric: str, requested_cluster: str, extra: str = "") -> str:
        return _selector(metric, requested_cluster, extra,
                         single_cluster_endpoint=single_cluster_endpoint)

    def add(query_id, group, label, unit, scope, source, labels, value, *,
            observed_from=(), window="instant", nonneg=True, self_only=False):
        out.append({
            "query_id": query_id, "group": group, "label": label, "unit": unit,
            "scope": scope, "source": source, "labels": labels, "value": value,
            "observed_from": tuple(observed_from),
            "window": window, "nonneg": nonneg, "self_only": self_only,
        })

    pod_labels = ("namespace", "pod", "container")
    restarts = select("kube_pod_container_status_restarts_total", cluster)
    restarts_stamp = (_stamp(restarts, pod_labels),)
    add("pod_restarts_total", "pod_restarts", "컨테이너 재시작(누적)", "count", "workload",
        "kube_state_metrics", pod_labels,
        f"max by ({_group_by(pod_labels)}) ({restarts})",
        observed_from=restarts_stamp)
    add("pod_restarts_recent_1h", "pod_restarts", "컨테이너 재시작(최근 1시간 증가분)",
        "count", "workload", "kube_state_metrics", pod_labels,
        f"max by ({_group_by(pod_labels)}) (increase({restarts}[1h]))",
        observed_from=restarts_stamp, window="1h")

    oom = select("kube_pod_container_status_last_terminated_reason", cluster,
                    'reason="OOMKilled"')
    add("pod_oomkilled_last_termination", "pod_problem_states",
        "마지막 종료 사유 OOMKilled", "count", "workload", "kube_state_metrics", pod_labels,
        f"max by ({_group_by(pod_labels)}) ({oom})",
        observed_from=(_stamp(oom, pod_labels),))
    crash = select("kube_pod_container_status_waiting_reason", cluster,
                      'reason="CrashLoopBackOff"')
    add("pod_crashloopbackoff_waiting", "pod_problem_states",
        "대기 사유 CrashLoopBackOff", "count", "workload", "kube_state_metrics", pod_labels,
        f"max by ({_group_by(pod_labels)}) ({crash})",
        observed_from=(_stamp(crash, pod_labels),))
    pending = select("kube_pod_status_phase", cluster, 'phase="Pending"')
    add("pods_pending", "pod_problem_states", "Pending 상태 Pod", "count", "namespace",
        "kube_state_metrics", ("namespace", "pod"), f"max by (namespace, pod) ({pending})",
        observed_from=(_stamp(pending, ("namespace", "pod")),))
    unsched = select("kube_pod_status_unschedulable", cluster)
    add("pods_unschedulable", "pod_problem_states", "스케줄 불가 표시된 Pod", "count",
        "namespace", "kube_state_metrics", ("namespace", "pod"),
        f"max by (namespace, pod) ({unsched})",
        observed_from=(_stamp(unsched, ("namespace", "pod")),))
    cordon = select("kube_node_spec_unschedulable", cluster)
    add("nodes_unschedulable", "pod_problem_states", "스케줄 차단(cordon) 노드", "count",
        "node", "kube_state_metrics", ("node",), f"max by (node) ({cordon})",
        observed_from=(_stamp(cordon, ("node",)),))

    pod_info = select("kube_pod_info", cluster)
    pod_info_stamp = _stamp(pod_info, ("node",))
    for resource, unit in (("cpu", "cores"), ("memory", "bytes")):
        requests = select("kube_pod_container_resource_requests", cluster,
                             f'resource="{resource}"')
        allocatable = select("kube_node_status_allocatable", cluster,
                                f'resource="{resource}"')
        # requests 계열에는 node 라벨이 없을 수 있다. kube_pod_info 로 node 를 붙이고,
        # join 결과가 비면 노드별 합계를 만들지 않는다(글로벌 합산 금지 -> unknown).
        # 시각도 join 양쪽(requests, kube_pod_info)을 같은 node 차원에서 받아 min 한다.
        add(f"node_{resource}_requests", "node_capacity",
            f"노드 {resource} requests 합계(kube_pod_info join)", unit, "node",
            "kube_state_metrics", ("node",),
            f"sum by (node) ({requests} * on (namespace, pod) group_left (node) {pod_info})",
            observed_from=(_stamp_joined_by_node(requests, pod_info), pod_info_stamp))
        add(f"node_{resource}_allocatable", "node_capacity",
            f"노드 {resource} allocatable", unit, "node", "kube_state_metrics", ("node",),
            f"max by (node) ({allocatable})",
            observed_from=(_stamp(allocatable, ("node",)),))

    pvc_labels = ("namespace", "persistentvolumeclaim")
    used = select("kubelet_volume_stats_used_bytes", cluster)
    capacity = select("kubelet_volume_stats_capacity_bytes", cluster)
    add("pvc_used_bytes", "pvc_usage", "PVC 사용량", "bytes", "pvc", "kubelet", pvc_labels,
        f"max by ({_group_by(pvc_labels)}) ({used})",
        observed_from=(_stamp(used, pvc_labels),))
    add("pvc_capacity_bytes", "pvc_usage", "PVC 용량", "bytes", "pvc", "kubelet", pvc_labels,
        f"max by ({_group_by(pvc_labels)}) ({capacity})",
        observed_from=(_stamp(capacity, pvc_labels),))

    head_series = select("prometheus_tsdb_head_series", cluster)
    add("tsdb_head_series", "prometheus_pipeline", "TSDB head 시계열", "series",
        "prometheus", "prometheus_self", (), f"sum ({head_series})",
        observed_from=(_stamp(head_series, ()),), self_only=True)
    wal = select("prometheus_tsdb_wal_corruptions_total", cluster)
    add("tsdb_wal_corruptions_total", "prometheus_pipeline", "WAL 손상(누적)", "count",
        "prometheus", "prometheus_self", (), f"sum ({wal})",
        observed_from=(_stamp(wal, ()),), self_only=True)
    compactions = select("prometheus_tsdb_compactions_failed_total", cluster)
    add("tsdb_compactions_failed_total", "prometheus_pipeline", "컴팩션 실패(누적)", "count",
        "prometheus", "prometheus_self", (), f"sum ({compactions})",
        observed_from=(_stamp(compactions, ()),), self_only=True)
    pending_samples = select("prometheus_remote_storage_samples_pending", cluster)
    add("remote_write_pending_samples", "prometheus_pipeline", "remote_write 대기 샘플",
        "samples", "prometheus", "prometheus_self", (), f"sum ({pending_samples})",
        observed_from=(_stamp(pending_samples, ()),), self_only=True)
    failed = select("prometheus_remote_storage_samples_failed_total", cluster)
    add("remote_write_failed_5m", "prometheus_pipeline", "remote_write 실패(최근 5분)",
        "samples", "prometheus", "prometheus_self", (),
        f"sum (increase({failed}[5m]))", observed_from=(_stamp(failed, ()),), window="5m",
        self_only=True)
    highest = select("prometheus_remote_storage_highest_timestamp_in_seconds", cluster)
    add("remote_write_highest_timestamp", "prometheus_pipeline",
        "remote_write 최신 샘플 시각", "epoch_seconds", "prometheus", "prometheus_self", (),
        f"max ({highest})", observed_from=(_stamp(highest, ()),),
        nonneg=False, self_only=True)
    sent = select("prometheus_remote_storage_queue_highest_sent_timestamp_seconds",
                     cluster)
    add("remote_write_sent_timestamp", "prometheus_pipeline",
        "remote_write 전송 완료 시각", "epoch_seconds", "prometheus", "prometheus_self", (),
        f"max ({sent})", observed_from=(_stamp(sent, ()),),
        nonneg=False, self_only=True)
    up = select("up", cluster)
    add("scrape_targets_down", "prometheus_pipeline", "수집 실패 대상", "count",
        "prometheus", "prometheus_scrape", (), f"sum ({up} == bool 0)",
        observed_from=(_stamp(up, ()),))
    return out


# 파이썬에서 계산하는 파생 항목(질의하지 않는다).
DERIVED = (
    {"query_id": "node_cpu_requests_ratio", "group": "node_capacity",
     "label": "노드 cpu requests / allocatable", "unit": "ratio", "scope": "node",
     "labels": ("node",), "numerator": "node_cpu_requests",
     "denominator": "node_cpu_allocatable"},
    {"query_id": "node_memory_requests_ratio", "group": "node_capacity",
     "label": "노드 memory requests / allocatable", "unit": "ratio", "scope": "node",
     "labels": ("node",), "numerator": "node_memory_requests",
     "denominator": "node_memory_allocatable"},
    {"query_id": "pvc_used_ratio", "group": "pvc_usage", "label": "PVC 사용률",
     "unit": "ratio", "scope": "pvc", "labels": ("namespace", "persistentvolumeclaim"),
     "numerator": "pvc_used_bytes", "denominator": "pvc_capacity_bytes"},
    {"query_id": "remote_write_lag_seconds", "group": "prometheus_pipeline",
     "label": "remote_write 지연(최신-전송완료)", "unit": "seconds", "scope": "prometheus",
     "labels": (), "numerator": "remote_write_highest_timestamp",
     "denominator": "remote_write_sent_timestamp", "operation": "difference"},
)

# 소견 id -> 그 소견이 세는 항목. unknown 을 0 으로 세지 않는지 정적으로 점검하는 데 쓴다.
FINDING_SOURCES = {
    "pod_restarts_recent": ("pod_restarts_recent_1h",),
    "oomkilled_last_termination": ("pod_oomkilled_last_termination",),
    "crashloopbackoff": ("pod_crashloopbackoff_waiting",),
    "pods_pending": ("pods_pending", "pods_unschedulable"),
    "node_requests_pressure": ("node_cpu_requests_ratio", "node_memory_requests_ratio"),
    "pvc_pressure": ("pvc_used_ratio",),
    "scrape_targets_down": ("scrape_targets_down",),
}
UNKNOWN_NOT_ZERO = "미확인"

EXPECTED_SOURCES = ("kube_state_metrics", "kubelet", "prometheus_self", "prometheus_scrape")
GROUPS = ("pod_restarts", "pod_problem_states", "node_capacity", "pvc_usage",
          "prometheus_pipeline")
SOURCE_PREREQUISITES = {
    "kube_state_metrics": "kube-state-metrics 수집이 Prometheus 에 있어야 한다",
    "kubelet": "kubelet(volume stats) 수집이 있어야 한다",
    "prometheus_self": "클러스터 내 local TSDB 직접 조회가 있어야 한다(AMP 경로에서는 unknown)",
    "prometheus_scrape": "선택한 조회 경로에 up 계열이 있어야 한다(AMP는 remote_write로 수집)",
}


def _row(spec: dict[str, Any], dimensions: dict[str, str]) -> dict[str, Any]:
    return {
        "key": spec["query_id"] + ("|" + "|".join(f"{k}={v}" for k, v in sorted(
            dimensions.items())) if dimensions else ""),
        "query_id": spec["query_id"],
        "group": spec["group"],
        "label": spec["label"],
        "unit": spec["unit"],
        "scope": spec["scope"],
        "dimensions": dict(dimensions),
        "status": "unknown",
        "value": None,
        "observed_at": None,
        "observed_at_utc": None,
        "age_seconds": None,
        "window": spec.get("window", "instant"),
        "source": spec.get("source", "derived"),
        "query": spec.get("value"),
        "unknown_reason": "not_collected",
        "notes": [],
    }


def _sort_key(row: dict[str, Any]) -> tuple:
    return (row["group"], row["query_id"], row["key"])


class Health:
    """EKS/Prometheus 관리 상태 읽기. 고정 질의만 실행하고 쓰기 경로가 없다."""

    def __init__(self, *, region: str | None = None, workspace_id: str | None = None,
                 cluster_name: str | None = None, enabled: bool = False,
                 prometheus_namespace: str | None = None,
                 prometheus_service: str = "prometheus-server",
                 prometheus_port: int = 80,
                 prometheus_local_port: int | None = None,
                 prometheus_single_cluster: bool = False,
                 transport: Any = None, session: Any = None, clock: Any = None,
                 freshness_seconds: float = DEFAULT_FRESHNESS_SECONDS,
                 max_queries: int = DEFAULT_MAX_QUERIES,
                 deadline_seconds: float = DEFAULT_DEADLINE_SECONDS) -> None:
        self.region = region or None
        self.workspace_id = workspace_id or None
        self.cluster_name = cluster_name or None
        self.enabled = bool(enabled)
        self._transport = transport
        self._session = session
        self._clock = clock if callable(clock) else time.time
        self.freshness_seconds = float(freshness_seconds)
        self.max_queries = int(max_queries)
        #: 이번 읽기에 실제 적용된 상한(_budget_max 결과). 보고값과 동작을 어긋나지 않게 둔다.
        self._effective_max = int(max_queries)
        self.deadline_seconds = float(deadline_seconds)
        self.prometheus_namespace = prometheus_namespace or None
        self.prometheus_service = prometheus_service
        self.prometheus_port = prometheus_port
        self.prometheus_local_port = prometheus_local_port
        self.prometheus_single_cluster = prometheus_single_cluster
        if not isinstance(prometheus_single_cluster, bool):
            raise HealthError("단일 클러스터 연결 옵션은 참/거짓이어야 합니다.")
        if self.workspace_id and self.prometheus_namespace:
            raise HealthError("상태 조회 출처는 AMP 워크스페이스와 클러스터 내 Prometheus 중 "
                              "하나만 지정할 수 있습니다(두 출처를 섞지 않습니다).")
        if prometheus_local_port is not None:
            if not self.prometheus_namespace:
                raise HealthError("로컬 Prometheus 연결에는 네임스페이스를 지정해야 합니다.")
            if (isinstance(prometheus_local_port, bool)
                    or not isinstance(prometheus_local_port, int)
                    or not 1024 <= prometheus_local_port <= 65535):
                raise HealthError("로컬 Prometheus 포트는 1024~65535 정수여야 합니다.")
        if prometheus_single_cluster and (
                not self.prometheus_namespace or prometheus_local_port is None):
            raise HealthError("단일 클러스터 범위에는 명시적인 Prometheus 로컬 연결이 필요합니다.")
        # 진단(diagnosis.py)의 metrics_backend 와 같은 선택을 그대로 쓴다. 같은 화면의
        # 숫자가 서로 다른 저장소에서 오지 않게 출처는 하나만 둔다.
        self.endpoint_kind = "eks_prometheus" if self.prometheus_namespace else "amp_query"
        self._client: Any = None

    # -- 게이트 -------------------------------------------------------
    def _gate(self) -> str | None:
        if not self.enabled:
            return "콘솔이 --enable-live 없이 실행됐습니다(실제 읽기 비활성)."
        source = self.workspace_id or self.prometheus_namespace
        missing = [name for name, value in (
            ("--health-region", self.region),
            ("--health-workspace-id 또는 --health-prometheus-namespace", source),
            ("--health-cluster-name", self.cluster_name))
            if not value]
        if missing:
            return f"시작 옵션이 비었습니다: {', '.join(missing)}. 추측으로 범위를 넓히지 않습니다."
        try:
            validate_cluster(self.cluster_name)
        except HealthError as exc:
            return (f"--health-cluster-name 값을 쓸 수 없습니다: {exc}. 라벨 매처를 바꿀 수 "
                    "있는 값이라 질의를 한 건도 보내지 않았습니다.")
        return None

    def _budget_max(self, catalog: Any) -> int:
        """이번 읽기에 허용할 질의 수. 고정 카탈로그가 필요한 수까지만 늘린다.

        managed 는 기존 기본값(32)을 그대로 쓴다. eks 는 self 지표가 더해져 기본값으로는
        일부가 skipped_limit 이 되므로, 카탈로그에서 중복 제거한 수만 허용한다.
        호출자가 max_queries 를 '명시적으로' 낮춘 경우에는 그 값을 존중한다(임의 완화 금지).
        """
        if self.endpoint_kind != "eks_prometheus" or self.max_queries != DEFAULT_MAX_QUERIES:
            return self.max_queries
        needed: set[str] = set()
        for spec in catalog:
            needed.add(spec["value"])
            needed.update(spec["observed_from"])
        return min(max(self.max_queries, len(needed)), MAX_CATALOG_QUERIES)

    def _query_client(self) -> Any:
        """고른 출처의 읽기 전용 클라이언트 하나만 만든다(진단 모듈 재사용)."""
        if self._client is None:
            if self.prometheus_namespace:
                from dbops_console.diagnosis import PrometheusQueryClient

                self._client = PrometheusQueryClient(
                    self.prometheus_namespace, self.prometheus_service,
                    port=self.prometheus_port, local_port=self.prometheus_local_port,
                    transport=self._transport)
            else:
                from dbops_console.diagnosis import AmpQueryClient

                self._client = AmpQueryClient(self.region, self.workspace_id,
                                              session=self._session, transport=self._transport)
        return self._client

    # -- 질의 실행 ----------------------------------------------------
    def _run(self, promql: str, now: float, budget: dict[str, Any]) -> dict[str, Any]:
        """instant 질의 1회. 반환은 {status, series|reason}. 예외를 밖으로 내지 않는다."""
        if budget["used"] >= budget["max"]:
            return {"status": "unknown", "reason": "skipped_limit"}
        if float(self._clock()) > budget["deadline"]:
            return {"status": "unknown", "reason": "deadline"}
        budget["used"] += 1
        try:
            data = self._query_client().instant(promql, now)
        except Exception as exc:  # 네트워크/권한/서명/파싱 실패 전부 unknown
            return {"status": "unknown", "reason": "query_failed",
                    "detail": type(exc).__name__}
        if not isinstance(data, dict) or data.get("resultType") != "vector":
            return {"status": "unknown", "reason": "query_failed",
                    "detail": "instant vector 가 아닙니다"}
        result = data.get("result")
        if not isinstance(result, list):
            return {"status": "unknown", "reason": "query_failed",
                    "detail": "result 가 목록이 아닙니다"}
        if len(result) > MAX_SERIES_PER_QUERY:
            return {"status": "unknown", "reason": "too_many_series",
                    "detail": f"{len(result)} 계열(상한 {MAX_SERIES_PER_QUERY})"}
        series: dict[tuple, dict[str, Any]] = {}
        ambiguous = False
        for entry in result:
            if not isinstance(entry, dict):
                continue
            labels = entry.get("metric") if isinstance(entry.get("metric"), dict) else {}
            raw = entry.get("value")
            stamp = number = None
            if isinstance(raw, (list, tuple)) and len(raw) == 2:
                try:
                    stamp = float(raw[0])
                except (TypeError, ValueError):
                    stamp = None
                try:
                    number = float(raw[1])
                except (TypeError, ValueError):
                    number = None
            key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
            if key in series:
                ambiguous = True
                continue
            series[key] = {"labels": {str(k): str(v) for k, v in labels.items()},
                           "eval_at": stamp, "value": number}
        if ambiguous:
            return {"status": "unknown", "reason": "ambiguous_series",
                    "detail": "같은 라벨 조합이 2건 이상입니다(합산하지 않았습니다)"}
        return {"status": "ok", "series": series}

    @staticmethod
    def _stamp_at(dimensions: dict[str, str], labels: tuple[str, ...],
                  stamps: list[dict[str, Any]]) -> tuple[float | None, str]:
        """원본 수집 시각. 같은 차원에서 정확히 한 계열이 일치할 때만 그 시각을 쓴다.

        시각 질의가 여럿이면(join 양쪽) 모두 같은 차원에서 일치해야 하고 그중 가장 이른
        시각을 쓴다(보수적 min). 일치가 없으면 timestamp_missing, 둘 이상이면
        ambiguous_series 다. 다른 라벨 계열의 시각이나 질의 전체 최소값으로 대체하는 경로는
        없다.
        """
        if not stamps:
            return None, "timestamp_missing"
        wanted = set(labels)
        found: list[float] = []
        for result in stamps:
            if result.get("status") != "ok":
                reason = result.get("reason") or "timestamp_missing"
                return None, reason if reason in _UNKNOWN_REASONS else "timestamp_missing"
            matched: list[float] = []
            for entry in result["series"].values():
                entry_labels = entry.get("labels") or {}
                if set(entry_labels) != wanted:
                    continue
                if any(entry_labels[name] != dimensions.get(name) for name in wanted):
                    continue
                value = entry.get("value")
                if value is None or not math.isfinite(value):
                    continue
                matched.append(float(value))
            if not matched:
                return None, "timestamp_missing"
            if len(matched) > 1:
                return None, "ambiguous_series"
            found.append(matched[0])
        if not found:
            return None, "timestamp_missing"
        return min(found), "matched" if len(found) == 1 else "matched_join_min"

    # -- 공개 API -----------------------------------------------------
    def read(self) -> dict[str, Any]:
        now = float(self._clock())
        blocked = self._gate()
        if blocked is not None:
            return self._envelope(now, [], [], queries=0, data_state="gate_blocked",
                                  gate_note=blocked)

        catalog = query_catalog(self.cluster_name,
                                single_cluster_endpoint=self.prometheus_single_cluster)
        self._effective_max = self._budget_max(catalog)
        budget = {"used": 0, "max": self._effective_max,
                  "deadline": now + self.deadline_seconds}
        results: dict[tuple[str, str], dict[str, Any]] = {}
        items: list[dict[str, Any]] = []

        for spec in catalog:
            # self_only 는 '클러스터 내 local TSDB 를 직접 봐야' 확인되는 항목이다.
            # eks 경로는 바로 그 TSDB 를 보므로 건너뛰지 않는다(이전 판은 백엔드와 무관하게
            # 건너뛰어 EKS 에서도 자체 지표 7종이 항상 not_collected 였다).
            if spec["self_only"] and self.endpoint_kind != "eks_prometheus":
                row = _row(spec, {})
                row["unknown_reason"] = "not_collected"
                row["notes"].append(
                    "AMP 질의 경로에서는 local TSDB self/remote_write 상태를 확인하지 "
                    "않습니다(로컬 직접 조회 미연결). AMP 워크스페이스 자체 스토리지가 "
                    "정상이라는 뜻도 아닙니다.")
                items.append(row)
                continue
            value_key = ("value", spec["value"])
            if value_key not in results:
                results[value_key] = self._run(spec["value"], now, budget)
            stamps: list[dict[str, Any]] = []
            for stamp_query in spec["observed_from"]:
                stamp_key = ("stamp", stamp_query)
                if stamp_key not in results:
                    results[stamp_key] = self._run(stamp_query, now, budget)
                stamps.append(results[stamp_key])
            items.extend(self._rows_for(spec, results[value_key], stamps, now))

        items.extend(self._derived(items, now))
        items.sort(key=_sort_key)
        findings = self._findings(items)
        ok_count = sum(1 for row in items if row["status"] == "ok")
        if ok_count == 0:
            data_state = "not_collected"
        elif ok_count == len(items):
            data_state = "complete"
        else:
            data_state = "partial"
        return self._envelope(now, items, findings, queries=budget["used"],
                              data_state=data_state, gate_note=None)

    def _rows_for(self, spec: dict[str, Any], values: dict[str, Any],
                  stamps: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        if values.get("status") != "ok":
            row = _row(spec, {})
            row["unknown_reason"] = values.get("reason", "query_failed")
            detail = values.get("detail")
            row["notes"].append(
                f"질의 결과를 쓰지 못했습니다({row['unknown_reason']}"
                + (f": {detail}" if detail else "") + ").")
            return [row]
        if not values["series"]:
            row = _row(spec, {})
            row["unknown_reason"] = "not_collected"
            row["notes"].append(
                f"계열이 없습니다. {SOURCE_PREREQUISITES.get(spec['source'], '수집 전제 확인 필요')}"
                f", 또는 cluster=\"{self.cluster_name}\" 라벨이 없을 수 있습니다. "
                "데이터 없음은 정상이라는 뜻이 아닙니다.")
            return [row]

        rows: list[dict[str, Any]] = []
        for entry in values["series"].values():
            labels = entry["labels"]
            dimensions = {name: labels[name] for name in spec["labels"] if name in labels}
            row = _row(spec, dimensions)
            missing = [name for name in spec["labels"] if name not in labels]
            if missing:
                row["unknown_reason"] = "ambiguous_series"
                row["notes"].append(f"기대한 차원 라벨이 없습니다: {missing}")
                rows.append(row)
                continue
            value = entry["value"]
            if value is None or not math.isfinite(value):
                row["unknown_reason"] = "query_failed"
                row["notes"].append("값이 숫자가 아니거나 유한하지 않습니다.")
                rows.append(row)
                continue
            if spec["nonneg"] and value < 0:
                row["unknown_reason"] = "query_failed"
                row["notes"].append(f"값 {value} 가 음수라 쓰지 않았습니다.")
                rows.append(row)
                continue
            observed, how = self._stamp_at(dimensions, spec["labels"], stamps)
            if observed is None:
                row["unknown_reason"] = how
                row["notes"].append(
                    "같은 차원에서 원본 수집 시각(timestamp(원시 selector))을 확정하지 못해 "
                    f"값을 쓰지 않았습니다({how}). instant 평가 시각이나 다른 라벨 계열의 "
                    "시각으로 대체하지 않았습니다.")
                rows.append(row)
                continue
            if observed > now + FUTURE_SKEW_TOLERANCE_SECONDS:
                row["unknown_reason"] = "query_failed"
                row["notes"].append("원본 수집 시각이 미래입니다(시계 불일치 의심, 값 거부).")
                rows.append(row)
                continue
            age = round(now - observed, 3)
            row["value"] = value
            row["observed_at"] = observed
            row["observed_at_utc"] = _iso(observed)
            row["age_seconds"] = age
            row["notes"].append(
                f"원본 수집 시각 기준 {age:.0f}s 전(허용 {self.freshness_seconds:.0f}s, UTC "
                f"{_iso(observed)}), 시각 출처 {how}.")
            if age > self.freshness_seconds:
                row["unknown_reason"] = "stale"
                row["value"] = value
                row["notes"].append("허용 나이를 넘겨 판단 근거로 쓰지 않았습니다.")
            else:
                row["status"] = "ok"
                row["unknown_reason"] = None
            rows.append(row)
        return rows

    def _derived(self, items: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        index: dict[tuple, dict[str, Any]] = {}
        for row in items:
            index[(row["query_id"], tuple(sorted(row["dimensions"].items())))] = row
        out: list[dict[str, Any]] = []
        for spec in DERIVED:
            numerators = [row for row in items if row["query_id"] == spec["numerator"]]
            for source_row in numerators or [None]:
                dimensions = dict(source_row["dimensions"]) if source_row else {}
                row = _row({**spec, "value": None, "window": "instant",
                            "source": "derived"}, dimensions)
                row["query"] = None
                row["notes"].append(
                    f"{spec['numerator']} 와 {spec['denominator']} 를 "
                    f"{tuple(spec['labels'])} 기준으로 서버에서 계산했습니다(질의 아님).")
                partner = index.get(
                    (spec["denominator"], tuple(sorted(dimensions.items()))))
                if source_row is None or source_row["status"] != "ok":
                    row["unknown_reason"] = (source_row or {}).get(
                        "unknown_reason") or "not_collected"
                    row["notes"].append(f"{spec['numerator']} 가 unknown 입니다.")
                    out.append(row)
                    continue
                if partner is None or partner["status"] != "ok":
                    row["unknown_reason"] = "denominator_missing"
                    row["notes"].append(
                        f"{spec['denominator']} 를 같은 차원에서 확정하지 못했습니다"
                        "(다른 차원 값으로 대체하지 않았습니다).")
                    out.append(row)
                    continue
                if spec.get("operation") != "difference" and partner["value"] <= 0:
                    row["unknown_reason"] = "denominator_missing"
                    row["notes"].append(f"분모가 {partner['value']} 라 비율을 만들지 않았습니다.")
                    out.append(row)
                    continue
                try:
                    if spec.get("operation") == "difference":
                        value = float(source_row["value"]) - float(partner["value"])
                    else:
                        value = float(source_row["value"]) / float(partner["value"])
                except (ArithmeticError, TypeError, ValueError):
                    value = None
                if value is None or not math.isfinite(value):
                    row["unknown_reason"] = "overflow"
                    row["notes"].append(
                        "계산 결과가 유한한 수가 아니라 값을 쓰지 않았습니다"
                        "(0 이나 근사값으로 채우지 않았습니다).")
                    out.append(row)
                    continue
                if source_row["observed_at"] is None or partner["observed_at"] is None:
                    row["unknown_reason"] = "timestamp_missing"
                    row["notes"].append("양쪽 원본 수집 시각이 모두 있어야 계산값을 씁니다.")
                    out.append(row)
                    continue
                row["value"] = value
                observed = min(source_row["observed_at"], partner["observed_at"])
                row["observed_at"] = observed
                row["observed_at_utc"] = _iso(observed)
                row["age_seconds"] = round(now - observed, 3)
                row["status"] = "ok"
                row["unknown_reason"] = None
                out.append(row)
        return out

    # -- 소견(서버 계산, 모델 없음) ------------------------------------
    def _findings(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        def ok_rows(query_id, predicate):
            return sorted((row for row in items
                           if row["query_id"] == query_id and row["status"] == "ok"
                           and predicate(row["value"])),
                          key=lambda row: (-float(row["value"]), row["key"]))

        def split(query_ids):
            rows = [row for row in items if row["query_id"] in query_ids]
            return ([row for row in rows if row["status"] == "ok"],
                    [row for row in rows if row["status"] != "ok"])

        def term(label, query_id, matched):
            """항목 수 문구. 확인하지 못한 계열을 0 건으로 세지 않는다."""
            confirmed, unknown = split((query_id,))
            if not confirmed:
                return (f"{label} {UNKNOWN_NOT_ZERO}(확인하지 못했습니다. 0 건이라는 "
                        "뜻이 아닙니다)")
            text = f"{label} {len(matched)}건"
            if unknown:
                text += f"(그 밖에 {UNKNOWN_NOT_ZERO} {len(unknown)}건)"
            return text

        def coverage(identifier):
            """소견이 세는 지표 중 unknown 이 있으면 그 사실을 문장에 남긴다."""
            _, unknown = split(FINDING_SOURCES[identifier])
            if not unknown:
                return ""
            reasons = sorted({row["unknown_reason"] for row in unknown
                              if row["unknown_reason"]})
            return (f" 이 소견이 세는 지표 중 {len(unknown)}건은 확인하지 못했습니다"
                    f"({', '.join(reasons)}) — {UNKNOWN_NOT_ZERO}이며 0 으로 세지 "
                    "않았습니다.")

        findings: list[dict[str, Any]] = []

        def add(identifier, severity, title, subject, rows, statement, checks,
                confidence="observed"):
            findings.append({
                "id": identifier,
                "severity": severity,
                "title": title,
                "subject": subject,
                "evidence": [row["key"] for row in rows[:10]],
                "statement": statement,
                "confidence": confidence,
                "recommended_check": checks,
                "not_concluded": ("관측값이 기준을 넘었다는 사실만 보고합니다. 원인·영향·조치 "
                                  "필요성은 확정하지 않았습니다."),
            })

        restarts = ok_rows("pod_restarts_recent_1h", lambda v: v >= RESTART_RECENT_MIN)
        if restarts:
            add("pod_restarts_recent", "attention", "최근 1시간 내 컨테이너 재시작",
                {"kind": "pod", "name": restarts[0]["dimensions"].get("pod", "")}, restarts,
                f"최근 1시간 증가분이 {RESTART_RECENT_MIN:g} 이상인 컨테이너 "
                f"{len(restarts)}건(누적 재시작과는 다른 지표입니다)."
                + coverage("pod_restarts_recent"),
                ["해당 컨테이너의 종료 사유(OOMKilled 여부)와 이벤트 확인",
                 "누적 재시작(pod_restarts_total)과 비교해 이번 1시간에 발생한 것인지 구분",
                 "재시작과 증설은 다른 조치입니다. 노드 증설 근거로 쓰지 마세요"])

        oom = ok_rows("pod_oomkilled_last_termination", lambda v: v > 0)
        if oom:
            add("oomkilled_last_termination", "attention", "마지막 종료 사유가 OOMKilled",
                {"kind": "pod", "name": oom[0]["dimensions"].get("pod", "")}, oom,
                f"마지막 종료 사유가 OOMKilled 인 컨테이너 {len(oom)}건."
                + coverage("oomkilled_last_termination"),
                ["컨테이너 memory requests/limits 와 실제 작업 집합 비교",
                 "같은 Pod 의 재시작 추이(최근 1시간)와 함께 판단",
                 "메모리 한도 조정과 노드 증설은 다른 조치입니다"])

        crash = ok_rows("pod_crashloopbackoff_waiting", lambda v: v > 0)
        if crash:
            add("crashloopbackoff", "attention", "CrashLoopBackOff 대기",
                {"kind": "pod", "name": crash[0]["dimensions"].get("pod", "")}, crash,
                f"CrashLoopBackOff 로 대기 중인 컨테이너 {len(crash)}건."
                + coverage("crashloopbackoff"),
                ["컨테이너 로그·종료 코드 확인", "설정/시크릿/의존 서비스 가용성 확인"])

        pending = ok_rows("pods_pending", lambda v: v > 0)
        unschedulable = ok_rows("pods_unschedulable", lambda v: v > 0)
        if pending or unschedulable:
            rows = pending + unschedulable
            add("pods_pending", "attention", "Pending/스케줄 불가 Pod 존재",
                {"kind": "cluster", "name": self.cluster_name or ""}, rows,
                term("Pending", "pods_pending", pending) + ", "
                + term("스케줄 불가 표시", "pods_unschedulable", unschedulable) + "."
                + coverage("pods_pending"),
                ["Pod 이벤트의 실제 실패 사유 확인(FailedScheduling 메시지)",
                 "taint/toleration, nodeSelector/affinity, topology 제약 확인",
                 "PVC 바인딩 대기(StorageClass/영역 불일치) 확인",
                 "ResourceQuota/LimitRange 거부 여부 확인",
                 "노드별 requests/allocatable(node_*_requests_ratio)와 함께 판단",
                 "Pending·재시작 지표만으로 노드 증설 필요를 확정하지 않습니다"])

        node_ratio = [row for row in items
                      if row["query_id"] in ("node_cpu_requests_ratio",
                                             "node_memory_requests_ratio")
                      and row["status"] == "ok"
                      and row["value"] >= NODE_REQUESTS_RATIO_ATTENTION]
        node_ratio.sort(key=lambda row: (-float(row["value"]), row["key"]))
        if node_ratio:
            add("node_requests_pressure", "attention",
                f"노드 requests/allocatable {NODE_REQUESTS_RATIO_ATTENTION:.0%} 이상",
                {"kind": "node", "name": node_ratio[0]["dimensions"].get("node", "")},
                node_ratio,
                f"예약량(requests) 비율이 기준 이상인 노드 항목 {len(node_ratio)}건. "
                "실제 사용량(usage)이 아니라 예약량입니다."
                + coverage("node_requests_pressure"),
                ["해당 노드의 실제 CPU/메모리 사용량과 분리해서 확인",
                 "requests 과다 설정 여부(사용량 대비) 확인",
                 "증설 판단에는 사용량·Pending 사유·비용 검토가 함께 필요합니다"])

        pvc = [row for row in items if row["query_id"] == "pvc_used_ratio"
               and row["status"] == "ok" and row["value"] >= PVC_USED_RATIO_ATTENTION]
        pvc.sort(key=lambda row: (-float(row["value"]), row["key"]))
        if pvc:
            add("pvc_pressure", "attention",
                f"PVC 사용률 {PVC_USED_RATIO_ATTENTION:.0%} 이상",
                {"kind": "pvc", "name": pvc[0]["dimensions"].get("persistentvolumeclaim", "")},
                pvc, f"사용률이 기준 이상인 PVC {len(pvc)}건"
                "(동일 namespace/pvc 기준 계산)." + coverage("pvc_pressure"),
                ["증가 추세와 보존기간 설정 확인", "StorageClass 확장 가능 여부 확인"])

        down = ok_rows("scrape_targets_down", lambda v: v > 0)
        if down:
            add("scrape_targets_down", "attention", "수집 실패 대상 존재",
                {"kind": "cluster", "name": self.cluster_name or ""}, down,
                f"up == 0 인 대상 합계 {down[0]['value']:g}건."
                + coverage("scrape_targets_down"),
                ["해당 대상의 exporter/Pod 상태 확인",
                 "수집 실패 구간의 다른 지표는 unknown 이며 정상이 아닙니다"])

        unknown_groups = sorted({row["group"] for row in items if row["status"] != "ok"})
        if unknown_groups:
            rows = [row for row in items if row["status"] != "ok"]
            reasons = sorted({row["unknown_reason"] for row in rows if row["unknown_reason"]})
            findings.append({
                "id": "coverage_gap",
                "severity": "unknown",
                "title": "확인하지 못한 항목이 있습니다",
                "subject": {"kind": "cluster", "name": self.cluster_name or ""},
                "evidence": [row["key"] for row in rows[:10]],
                "statement": f"unknown 그룹 {unknown_groups}, 사유 {reasons}.",
                "confidence": "insufficient_data",
                "recommended_check": [
                    "kube-state-metrics/kubelet 수집 배포 상태 확인",
                    ("전용 로컬 연결에서는 cluster 라벨 없는 계열만 조회합니다"
                     " — cluster 라벨이 있는 계열은 조회 범위에 포함되지 않습니다"
                     if self.prometheus_single_cluster else
                     f"모든 질의가 cluster=\"{self.cluster_name}\" 정확 일치를 요구합니다"
                     " — 외부 라벨이 다르면 계열이 비어 보입니다"),
                    ("같은 Prometheus의 local TSDB self/remote_write 지표를 조회합니다"
                     " — 설정되지 않거나 수집되지 않은 항목은 미확인으로 남습니다"
                     if self.prometheus_namespace else
                     "AMP 질의 경로에서는 local TSDB self/remote_write 상태를 확인하지 않습니다"),
                ],
                "not_concluded": "unknown 은 정상이라는 뜻이 아니며 0 으로 채우지 않았습니다.",
            })
        return findings

    # -- 응답 포장 ----------------------------------------------------
    def _envelope(self, now: float, items: list[dict[str, Any]],
                  findings: list[dict[str, Any]], *, queries: int, data_state: str,
                  gate_note: str | None) -> dict[str, Any]:
        ok_count = sum(1 for row in items if row["status"] == "ok")
        status = {"gate_blocked": "unavailable", "not_collected": "unavailable",
                  "partial": "partial", "complete": "ok"}[data_state]
        reasons: dict[str, int] = {}
        for row in items:
            if row["status"] != "ok" and row["unknown_reason"]:
                reasons[row["unknown_reason"]] = reasons.get(row["unknown_reason"], 0) + 1
        groups_ok = {group: any(row["status"] == "ok" for row in items
                                if row["group"] == group) for group in GROUPS}
        sources_ok = {source: any(row["status"] == "ok" for row in items
                                  if row["source"] == source)
                      for source in EXPECTED_SOURCES}
        return {
            "schema_version": SCHEMA_VERSION,
            "status": status,
            "report_only": True,
            "updated_at": _iso(now),
            "origin": {
                "configured": bool(self.region and self.cluster_name
                                   and (self.workspace_id or self.prometheus_namespace)),
                "live_enabled": self.enabled,
                "endpoint_kind": self.endpoint_kind,
                "region": self.region,
                "workspace_id": self.workspace_id,
                "prometheus_namespace": self.prometheus_namespace,
                "prometheus_service": self.prometheus_service if self.prometheus_namespace else None,
                "prometheus_port": self.prometheus_port if self.prometheus_namespace else None,
                "prometheus_local_port": self.prometheus_local_port,
                "connection_kind": ("loopback_forward" if self.prometheus_local_port is not None
                                    else "cluster_dns" if self.prometheus_namespace else "sigv4"),
                "cluster_name": self.cluster_name,
                "cluster_label": CLUSTER_LABEL,
                "cluster_label_value": "" if self.prometheus_single_cluster else self.cluster_name,
                "scope_basis": ("configured_single_cluster_endpoint"
                                if self.prometheus_single_cluster else "exact_cluster_label"),
                "scope_note": (
                    "클러스터 이름은 관리자가 확인한 전용 로컬 연결에서 정했습니다. "
                    "cluster 라벨 없는 계열만 읽으며 원시 라벨에 클러스터 이름을 추가하지 않습니다."
                    if self.prometheus_single_cluster else
                    "설정한 클러스터 이름과 cluster 라벨이 정확히 일치하는 계열만 읽습니다."),
                "note": (((f"관리자가 지정한 Prometheus Service의 로컬 연결 "
                          f"(127.0.0.1:{self.prometheus_local_port})을 사용합니다. "
                          "포트 포워드의 클러스터·네임스페이스·Service가 위 출처와 일치해야 합니다. ")
                         if self.prometheus_local_port is not None else "") +
                         ("기존 진단 모듈의 PrometheusQueryClient(AWS 서명 "
                          "없음, 외부 프록시 미경유) 를 읽기 전용으로 재사용합니다. "
                          "같은 Prometheus 의 local TSDB self/remote_write 지표도 질의합니다 — "
                          "선택한 클러스터 범위의 원시 계열이 없거나 조회에 실패한 항목은 "
                          "unknown 으로 남습니다. 일부 self 지표가 존재한다는 사실만으로 "
                          "Prometheus 자체 스토리지 전체를 정상 판정하지 않습니다.")
                         if self.prometheus_namespace else
                         ("기존 진단 모듈의 AmpQueryClient(SigV4, 리전에서 호스트 구성, "
                          "워크스페이스 고정) 를 읽기 전용으로 재사용합니다. local TSDB 직접 "
                          "조회는 연결하지 않았고, AMP 워크스페이스 자체 스토리지 상태를 "
                          "정상으로 판정하지 않습니다.")),
            },
            "items": items,
            "findings": findings,
            "coverage": {
                "data_state": data_state,
                "gate_note": gate_note,
                "queries_sent": queries,
                "items_total": len(items),
                "items_ok": ok_count,
                "items_unknown": len(items) - ok_count,
                "unknown_reasons": reasons,
                "groups_with_data": groups_ok,
                "sources_with_data": sources_ok,
                "source_prerequisites": dict(SOURCE_PREREQUISITES),
                "complete": data_state == "complete",
                "note": ("미수집(not_collected)과 일부 수집(partial)은 다릅니다. unknown 은 "
                         "정상이 아니며 0 으로 채우지 않았습니다. 이 목록이 클러스터 전체라는 "
                         "뜻도 아닙니다."),
            },
            "limits": {
                # 이번 읽기에 실제로 허용된 상한을 보고한다(eks 는 고정 카탈로그 크기까지 늘어난다).
                "max_queries": self._effective_max,
                "max_series_per_query": MAX_SERIES_PER_QUERY,
                "freshness_seconds": self.freshness_seconds,
                "deadline_seconds": self.deadline_seconds,
                "future_skew_tolerance_seconds": FUTURE_SKEW_TOLERANCE_SECONDS,
                "arbitrary_promql": False,
                "write_path": False,
            },
            "thresholds": {
                "restart_recent_min": RESTART_RECENT_MIN,
                "node_requests_ratio_attention": NODE_REQUESTS_RATIO_ATTENTION,
                "pvc_used_ratio_attention": PVC_USED_RATIO_ATTENTION,
                "note": "임계 비교·분류·정렬은 모두 서버 계산입니다(모델 없음).",
            },
            "verification": {
                "offline_tested": True,
                "live_aws_observed": False,
                "note": ("kube_pod_info node join 과 remote_write 지표 이름/차원은 실제 AWS "
                         "관측으로 검증하지 못했습니다(미검증). 실환경에서 계열이 다르면 "
                         "해당 항목은 unknown 으로 남습니다."),
            },
        }


def unavailable(note: str = "관리 상태 연결 전입니다.") -> dict[str, Any]:
    """백엔드가 주입되지 않았을 때 Service 가 그대로 돌려줄 응답."""
    return Health().read() | {"coverage": Health().read()["coverage"] | {
        "gate_note": note}}


__all__ = ["SCHEMA_VERSION", "CLUSTER_LABEL", "GROUPS", "DERIVED", "EXPECTED_SOURCES",
           "FINDING_SOURCES", "UNKNOWN_NOT_ZERO",
           "SOURCE_PREREQUISITES", "Health", "HealthError", "query_catalog",
           "validate_cluster", "unavailable"]
