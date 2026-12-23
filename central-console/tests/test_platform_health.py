"""platform_health 오프라인 테스트 — 실 AWS/DB/외부망 호출 0, transport 주입만 사용한다.

central-console 루트는 하드코딩하지 않고 역탐색/환경변수로 찾는다(test_activity_http.py 와
같은 방식). 실제 dbops_console.diagnosis.AmpQueryClient(SigV4 서명 경로)를 그대로 쓰고,
HTTP 전송만 가짜 transport 로 가로챈다.

대상 모듈은 두 배치 모두에서 import 된다(잘못된 루트로 조용히 넘어가지 않는다).
  - 패치 레이아웃: ``dbops_console_platform.platform_health``
  - 콘솔에 설치된 뒤: ``dbops_console.platform_health``
``DBOPS_PLATFORM_HEALTH_MODULE`` 로 어느 쪽인지 강제 지정할 수 있다.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.dont_write_bytecode = True

ENV_CONSOLE_ROOT = "DBOPS_CONSOLE_ROOT"
ENV_MODULE = "DBOPS_PLATFORM_HEALTH_MODULE"
MODULE_CANDIDATES = ("dbops_console_platform.platform_health",
                     "dbops_console.platform_health")
_MARKERS = ("dbops_console/service.py", "dbops_console/diagnosis.py")


def _is_console_root(candidate: Path) -> bool:
    return all((candidate / rel).is_file() for rel in _MARKERS)


def _resolve_console_root() -> Path:
    here = Path(__file__).resolve()
    override = os.environ.get(ENV_CONSOLE_ROOT)
    if override:
        root = Path(override).expanduser().resolve()
        if not _is_console_root(root):
            raise RuntimeError(f"{ENV_CONSOLE_ROOT} 가 central-console 루트가 아닙니다")
        return root
    for parent in here.parents:
        if _is_console_root(parent):
            return parent
    for parent in here.parents[:6]:
        for candidate in sorted(parent.glob("*/central-console")) + [parent / "central-console"]:
            if _is_console_root(candidate):
                return candidate.resolve()
    raise RuntimeError("central-console 루트를 찾지 못했습니다")


CONSOLE_ROOT = _resolve_console_root()
sys.path.insert(0, str(CONSOLE_ROOT))
PATCH_ROOT = Path(__file__).resolve().parents[1]
if (PATCH_ROOT / "dbops_console_platform" / "platform_health.py").is_file():
    sys.path.insert(0, str(PATCH_ROOT))


def _load_module():
    """패치 패키지와 설치 위치 중 실제로 있는 모듈을 쓴다. 둘 다 없으면 실패시킨다."""
    forced = os.environ.get(ENV_MODULE)
    names = (forced,) if forced else MODULE_CANDIDATES
    failures = {}
    for name in names:
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            failures[name] = f"{type(exc).__name__}: {exc}"
    raise RuntimeError(f"platform_health 모듈을 import 하지 못했습니다: {failures}")


mod = _load_module()
MODULE_NAME = mod.__name__
Health = mod.Health
HealthError = mod.HealthError

REGION = "ap-northeast-2"
WORKSPACE = "ws-11111111-2222-3333-4444-555555555555"
CLUSTER = "dbops-workshop"
NOW = 1_700_000_000.0
FRESH = NOW - 30.0
OLDER = NOW - 120.0
STALE = NOW - 4000.0


def test_module_under_test_is_one_of_the_two_supported_layouts():
    assert MODULE_NAME in MODULE_CANDIDATES, MODULE_NAME
    assert Path(mod.__file__).name == "platform_health.py"


FAKE_SIGNING_KEY = "fake-secret-key-for-signing-only"   # fake SigV4 signing material, never a real key


class FakeCredentials:
    access_key = "AKIAFAKEFAKEFAKEFAKE"
    secret_key = FAKE_SIGNING_KEY
    token = None

    def get_frozen_credentials(self):
        return self


class FakeSession:
    def get_credentials(self):
        return FakeCredentials()


def vector(*samples):
    """samples: (labels, value) — 평가 시각은 NOW 로 고정(원본 시각과 구분하기 위함)."""
    return {"resultType": "vector",
            "result": [{"metric": dict(labels), "value": [NOW, str(value)]}
                       for labels, value in samples]}


EMPTY = {"resultType": "vector", "result": []}


def is_stamp_query(query: str) -> bool:
    """시각 질의 판별은 ``timestamp(`` 로 시작하는지가 아니라 포함하는지로 한다.

    교정 후 시각 질의는 ``min by (...) (timestamp(<원시 selector>))`` 이므로 startswith
    판별은 모든 시각 질의를 값 질의로 오인한다.
    """
    return "timestamp(" in query


class FakeTransport:
    """AMP HTTP 전송만 가로챈다. 규칙은 (부분문자열, data 객체) 목록."""

    def __init__(self, rules=None, default=EMPTY, status=200):
        self.rules = list(rules or [])
        self.default = default
        self.status = status
        self.queries: list[str] = []
        self.urls: list[str] = []
        self.signed: list[bool] = []

    def request(self, method, url, headers, timeout):
        assert method == "GET"
        assert urlsplit(url).hostname == f"aps-workspaces.{REGION}.amazonaws.com"
        self.urls.append(url)
        self.signed.append("Authorization" in headers)
        query = parse_qs(urlsplit(url).query)["query"][0]
        self.queries.append(query)
        is_stamp = is_stamp_query(query)
        for needle, data in self.rules:
            if is_stamp_query(needle) != is_stamp:
                continue                       # 값 규칙이 시각 질의를 가로채지 않게 분리
            if needle in query:
                if isinstance(data, Exception):
                    raise data
                return self.status, json.dumps({"status": "success", "data": data})
        return self.status, json.dumps({"status": "success", "data": self.default})


def health(rules=None, **kwargs):
    transport = kwargs.pop("transport", None) or FakeTransport(rules)
    backend = Health(region=REGION, workspace_id=WORKSPACE, cluster_name=CLUSTER,
                     enabled=True, transport=transport, session=FakeSession(),
                     clock=lambda: NOW, **kwargs)
    return backend, transport


def stamp_rule(selector_prefix, *dimension_sets, at=FRESH):
    """원시 selector 에 timestamp() 를 적용한 시각 질의에만 걸리는 규칙.

    시각 계열은 값과 같은 차원 라벨만 들고 있어야 한다(``min by`` 가 나머지를 지우므로
    cluster 같은 여분 라벨이 남아 있으면 일치로 보지 않는다).
    """
    return (f"timestamp({selector_prefix}",
            vector(*[(dimensions, at) for dimensions in dimension_sets]))


def only(labels, *names):
    return {name: labels[name] for name in names}


POD_A = {"namespace": "dbops", "pod": "mysql-exporter-0", "container": "exporter",
         "cluster": CLUSTER}
POD_B = {"namespace": "dbops", "pod": "pg-exporter-0", "container": "exporter",
         "cluster": CLUSTER}
NODE_A = {"node": "ip-10-0-1-10", "cluster": CLUSTER}
NODE_B = {"node": "ip-10-0-2-20", "cluster": CLUSTER}
PVC_A = {"namespace": "dbops", "persistentvolumeclaim": "prometheus-data", "cluster": CLUSTER}
PENDING_POD = {"namespace": "dbops", "pod": "pending-pod-0"}

POD_A_DIMS = only(POD_A, "namespace", "pod", "container")
POD_B_DIMS = only(POD_B, "namespace", "pod", "container")
NODE_A_DIMS = only(NODE_A, "node")
NODE_B_DIMS = only(NODE_B, "node")
PVC_A_DIMS = only(PVC_A, "namespace", "persistentvolumeclaim")

REQUESTS_CPU = f'kube_pod_container_resource_requests{{cluster="{CLUSTER}",resource="cpu"}}'
REQUESTS_MEMORY = REQUESTS_CPU.replace('resource="cpu"', 'resource="memory"')
ALLOCATABLE_CPU = f'kube_node_status_allocatable{{cluster="{CLUSTER}",resource="cpu"}}'
POD_INFO = f'kube_pod_info{{cluster="{CLUSTER}"}}'


def item(result, query_id, **dimensions):
    rows = [row for row in result["items"] if row["query_id"] == query_id
            and all(row["dimensions"].get(k) == v for k, v in dimensions.items())]
    assert rows, (query_id, dimensions)
    return rows[0]


def finding(result, identifier):
    rows = [row for row in result["findings"] if row["id"] == identifier]
    return rows[0] if rows else None


# ── 시각 질의 원형 검사(문자열/괄호 구조) ──────────────────────────────
RAW_SELECTOR = re.compile(r"\A[a-zA-Z_:][a-zA-Z0-9_:]*\{[^{}]*\}\Z")
BANNED_IN_STAMP = ("max by", "max(", "max (", "sum(", "sum (", "avg", "increase(", "rate(")


def timestamp_arguments(query: str) -> list[str]:
    """질의 안 모든 ``timestamp(...)`` 의 인자를 괄호 균형으로 떼어낸다(원형 확인용)."""
    arguments: list[str] = []
    index = query.find("timestamp(")
    while index != -1:
        start = index + len("timestamp(")
        depth, cursor = 1, start
        while cursor < len(query) and depth:
            if query[cursor] == "(":
                depth += 1
            elif query[cursor] == ")":
                depth -= 1
            cursor += 1
        assert depth == 0, f"괄호가 닫히지 않았습니다: {query}"
        arguments.append(query[start:cursor - 1])
        index = query.find("timestamp(", cursor)
    return arguments


def assert_raw_timestamp(query: str) -> None:
    arguments = timestamp_arguments(query)
    assert arguments, f"시각 질의에 timestamp() 가 없습니다: {query}"
    for argument in arguments:
        assert RAW_SELECTOR.match(argument), (
            "timestamp() 인자가 원시 selector 가 아닙니다(집계 결과면 평가 시각이 "
            f"돌아옵니다): {argument!r} in {query}")
    for banned in BANNED_IN_STAMP:
        assert banned not in query, (banned, query)


# ── 게이트 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kwargs, needle", [
    ({"enabled": False}, "--enable-live"),
    ({"region": None}, "--health-region"),
    ({"workspace_id": None}, "--health-workspace-id"),
    ({"cluster_name": None}, "--health-cluster-name"),
])
def test_gate_blocks_without_explicit_startup_options(kwargs, needle):
    base = {"region": REGION, "workspace_id": WORKSPACE, "cluster_name": CLUSTER,
            "enabled": True, "clock": lambda: NOW}
    transport = FakeTransport()
    backend = Health(**{**base, **kwargs}, transport=transport, session=FakeSession())
    result = backend.read()
    assert result["status"] == "unavailable"
    assert result["coverage"]["data_state"] == "gate_blocked"
    assert needle in result["coverage"]["gate_note"]
    assert result["items"] == [] and result["findings"] == []
    assert result["coverage"]["queries_sent"] == 0
    assert transport.queries == [], "게이트가 막혔으면 질의하지 않는다"


def test_backend_not_injected_is_unavailable_not_healthy():
    result = mod.unavailable()
    assert result["status"] == "unavailable"
    assert result["coverage"]["complete"] is False
    assert result["items"] == []


# ── cluster 입력 검증(PromQL 주입/매처 탈출 차단) ──────────────────────
@pytest.mark.parametrize("bad", [
    'dbops" or up{job="x',
    "dbops-workshop ",
    "dbops workshop",
    "dbops\nworkshop",
    "dbops\tworkshop",
    "dbops\x00workshop",
    'dbops}{cluster=~".*"',
    "dbops,job=x",
    "dbops=~.*",
    "",
    "a" * 300,
])
def test_cluster_name_that_could_change_promql_is_refused(bad):
    with pytest.raises(HealthError):
        mod.query_catalog(bad)
    transport = FakeTransport()
    backend = Health(region=REGION, workspace_id=WORKSPACE, cluster_name=bad,
                     enabled=True, transport=transport, session=FakeSession(),
                     clock=lambda: NOW)
    result = backend.read()
    assert result["status"] == "unavailable"
    assert result["coverage"]["data_state"] == "gate_blocked"
    assert result["coverage"]["queries_sent"] == 0
    assert transport.queries == [], "검증 실패한 cluster 로는 질의하지 않는다"
    assert "--health-cluster-name" in result["coverage"]["gate_note"]


@pytest.mark.parametrize("good", ["dbops-workshop", "prod.eks_01", "a", "ns/cluster:1"])
def test_cluster_name_within_the_allowed_set_passes(good):
    assert mod.validate_cluster(good) == good


# ── 고정 카탈로그 / cluster 정확 일치 ───────────────────────────────────
def test_every_query_pins_the_cluster_label_exactly():
    specs = mod.query_catalog(CLUSTER)
    assert specs, "카탈로그가 비어 있으면 안 된다"
    for spec in specs:
        for query in (spec["value"],) + tuple(spec["observed_from"]):
            assert f'cluster="{CLUSTER}"' in query, spec["query_id"]
            assert "cluster=~" not in query, "느슨한 매처 금지"
            assert "cluster!=" not in query
    assert {spec["group"] for spec in specs} == set(mod.GROUPS)


def test_stamp_queries_apply_timestamp_to_raw_selectors_only():
    """집계식에 timestamp() 를 씌우면 평가 시각이 돌아온다 — 카탈로그 원형으로 막는다."""
    for spec in mod.query_catalog(CLUSTER):
        assert "timestamp(" not in spec["value"], spec["query_id"]
        assert spec["observed_from"], spec["query_id"]
        for query in spec["observed_from"]:
            assert_raw_timestamp(query)
            prefix = (f"min by ({', '.join(spec['labels'])}) ("
                      if spec["labels"] else "min (")
            assert query.startswith(prefix), (spec["query_id"], query)


def test_node_requests_stamp_covers_both_join_sides_on_the_node_dimension():
    specs = {spec["query_id"]: spec for spec in mod.query_catalog(CLUSTER)}
    for query_id, selector in (("node_cpu_requests", REQUESTS_CPU),
                               ("node_memory_requests", REQUESTS_MEMORY)):
        stamps = specs[query_id]["observed_from"]
        assert len(stamps) == 2, stamps
        joined, pod_info_stamp = stamps
        assert f"timestamp({selector})" in joined
        assert "on (namespace, pod) group_left (node)" in joined
        assert joined.startswith("min by (node) (")
        assert pod_info_stamp == f"min by (node) (timestamp({POD_INFO}))"


def test_sent_stamp_queries_are_raw_timestamp_queries_on_the_wire():
    backend, transport = health(full_rules())
    backend.read()
    sent_stamps = [query for query in transport.queries if is_stamp_query(query)]
    assert sent_stamps, "시각 질의를 보내지 않았다"
    for query in sent_stamps:
        assert_raw_timestamp(query)
        assert "timestamp(max" not in query and "timestamp(sum" not in query
        assert "timestamp(increase" not in query
    expected = {query for spec in mod.query_catalog(CLUSTER) if not spec["self_only"]
                for query in spec["observed_from"]}
    assert set(sent_stamps) == expected


def test_query_budget_stays_within_the_agreed_cap():
    backend, transport = health()
    backend.read()
    assert len(transport.queries) <= 32, len(transport.queries)
    assert len(transport.queries) == len(set(transport.queries)), "같은 질의를 두 번 보내지 않는다"
    assert all(transport.signed), "모든 요청이 SigV4 서명된 AMP 호출이어야 한다"
    values = [q for q in transport.queries if not is_stamp_query(q)]
    stamps = [q for q in transport.queries if is_stamp_query(q)]
    assert len(values) == 14, values
    assert len(stamps) == 14, stamps


def test_self_only_series_are_never_queried_on_the_amp_path():
    backend, transport = health()
    result = backend.read()
    for query in transport.queries:
        assert "prometheus_tsdb_" not in query
        assert "prometheus_remote_storage_" not in query
    for query_id in ("tsdb_head_series", "remote_write_pending_samples",
                     "remote_write_failed_5m", "remote_write_lag_seconds"):
        row = item(result, query_id)
        assert row["status"] == "unknown"
        assert row["unknown_reason"] in ("not_collected", "denominator_missing")
    note = " ".join(item(result, "tsdb_head_series")["notes"])
    assert "local TSDB" in note and "미연결" in note
    assert "정상이라는 뜻도 아닙니다" in note
    assert result["origin"]["endpoint_kind"] == "amp_query"


def test_module_exposes_no_write_or_free_input_path():
    result_limits = Health().read()["limits"]
    assert result_limits["arbitrary_promql"] is False
    assert result_limits["write_path"] is False
    for name in dir(Health):
        assert not name.startswith(("write", "apply", "delete", "exec"))


# ── kube-state-metrics 미설치: 미수집과 partial 구별 ────────────────────
def test_kube_state_metrics_absent_is_not_collected_not_zero():
    backend, transport = health()           # 모든 질의가 빈 벡터
    result = backend.read()
    assert result["status"] == "unavailable"
    assert result["coverage"]["data_state"] == "not_collected"
    assert result["coverage"]["items_ok"] == 0
    assert result["coverage"]["groups_with_data"] == {group: False for group in mod.GROUPS}
    for row in result["items"]:
        assert row["status"] == "unknown"
        assert row["value"] is None, "0 으로 채우지 않는다"
    row = item(result, "pods_pending")
    assert row["unknown_reason"] == "not_collected"
    note = " ".join(row["notes"])
    assert "kube-state-metrics" in note and f'cluster="{CLUSTER}"' in note
    assert "데이터 없음은 정상이라는 뜻이 아닙니다" in note
    gap = finding(result, "coverage_gap")
    assert gap and gap["severity"] == "unknown"
    assert gap["confidence"] == "insufficient_data"


def test_partial_is_distinguished_from_not_collected():
    rules = [
        ("kube_pod_status_phase", vector((POD_A, 1))),
        stamp_rule("kube_pod_status_phase", only(POD_A, "namespace", "pod")),
    ]
    backend, _ = health(rules)
    result = backend.read()
    assert result["status"] == "partial"
    assert result["coverage"]["data_state"] == "partial"
    assert result["coverage"]["items_ok"] >= 1
    assert result["coverage"]["items_unknown"] >= 1
    assert result["coverage"]["groups_with_data"]["pod_problem_states"] is True
    assert result["coverage"]["groups_with_data"]["pvc_usage"] is False


def test_all_unknown_reasons_are_declared():
    for rules in ([], full_rules()):
        backend, _ = health(rules)
        for row in backend.read()["items"]:
            if row["unknown_reason"] is not None:
                assert row["unknown_reason"] in mod._UNKNOWN_REASONS, row


# ── 신선도: instant 평가 시각이 아니라 timestamp(원시 selector) ─────────
def test_sample_time_comes_from_timestamp_metric_not_evaluation_time():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        stamp_rule("kube_node_spec_unschedulable", NODE_A_DIMS, at=FRESH),
    ]
    backend, transport = health(rules)
    result = backend.read()
    row = item(result, "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "ok"
    assert row["observed_at"] == FRESH
    assert row["observed_at"] != NOW, "평가 시각을 원본 시각으로 쓰면 안 된다"
    assert row["age_seconds"] == pytest.approx(30.0)
    assert row["observed_at_utc"].endswith("Z"), "샘플 시각은 UTC Z 로 표기"
    assert "+00:00" not in row["observed_at_utc"]
    assert (f'min by (node) (timestamp(kube_node_spec_unschedulable'
            f'{{cluster="{CLUSTER}"}}))') in transport.queries


def test_iso_formats_utc_with_z():
    assert mod._iso(NOW).endswith("Z")
    assert mod._iso(None) is None


def test_stale_sample_is_unknown_even_though_value_exists():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        stamp_rule("kube_node_spec_unschedulable", NODE_A_DIMS, at=STALE),
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "stale"
    assert row["age_seconds"] == pytest.approx(NOW - STALE)


def test_missing_timestamp_series_is_fail_closed():
    rules = [("kube_node_spec_unschedulable", vector((NODE_A, 1)))]   # 시각 질의는 빈 벡터
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "timestamp_missing"
    assert row["value"] is None


def test_timestamp_of_other_labels_is_not_borrowed():
    """다른 라벨 계열의 시각(또는 질의 전체 최소값)으로 대체하면 안 된다."""
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1), (NODE_B, 1))),
        stamp_rule("kube_node_spec_unschedulable", NODE_B_DIMS, at=FRESH),
    ]
    backend, _ = health(rules)
    result = backend.read()
    borrowed = item(result, "nodes_unschedulable", node="ip-10-0-1-10")
    assert borrowed["status"] == "unknown"
    assert borrowed["unknown_reason"] == "timestamp_missing"
    assert borrowed["value"] is None and borrowed["observed_at"] is None
    assert "다른 라벨 계열의" in " ".join(borrowed["notes"])
    matched = item(result, "nodes_unschedulable", node="ip-10-0-2-20")
    assert matched["status"] == "ok" and matched["observed_at"] == FRESH


def test_timestamp_series_with_extra_labels_does_not_match():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        stamp_rule("kube_node_spec_unschedulable", NODE_A, at=FRESH),   # cluster 라벨 잔존
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "timestamp_missing"


def test_duplicate_timestamp_series_is_ambiguous_not_minimised():
    duplicated = {"resultType": "vector", "result": [
        {"metric": dict(NODE_A_DIMS), "value": [NOW, str(FRESH)]},
        {"metric": dict(NODE_A_DIMS), "value": [NOW, str(STALE)]},
    ]}
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        ("timestamp(kube_node_spec_unschedulable", duplicated),
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "ambiguous_series"
    assert row["value"] is None


def test_timestamp_query_failure_is_unknown_not_evaluation_time():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        ("timestamp(kube_node_spec_unschedulable", RuntimeError("boom")),
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "query_failed"
    assert row["observed_at"] is None and row["value"] is None


def test_future_sample_time_is_rejected():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, 1))),
        stamp_rule("kube_node_spec_unschedulable", NODE_A_DIMS, at=NOW + 600.0),
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "query_failed"
    assert "미래" in " ".join(row["notes"])


# ── 차원 동등성(namespace/node/pod/pvc) ────────────────────────────────
def full_rules():
    """KSM/kubelet 이 정상 수집되는 상황(cpu 계열만 채운다)."""
    return [
        ("increase(kube_pod_container_status_restarts_total", vector((POD_A, 3), (POD_B, 0))),
        stamp_rule("kube_pod_container_status_restarts_total", POD_A_DIMS, POD_B_DIMS),
        ("kube_pod_container_status_restarts_total", vector((POD_A, 7), (POD_B, 0))),
        ("kube_pod_status_phase", vector((PENDING_POD | {"cluster": CLUSTER}, 1))),
        stamp_rule("kube_pod_status_phase", PENDING_POD),
        (f"sum by (node) ({REQUESTS_CPU}", vector((NODE_A, 3.6), (NODE_B, 1.0))),
        stamp_rule(REQUESTS_CPU, NODE_A_DIMS, NODE_B_DIMS),
        stamp_rule(POD_INFO, NODE_A_DIMS, NODE_B_DIMS),
        (f"max by (node) ({ALLOCATABLE_CPU}", vector((NODE_A, 4.0), (NODE_B, 4.0))),
        stamp_rule(ALLOCATABLE_CPU, NODE_A_DIMS, NODE_B_DIMS),
        ("kubelet_volume_stats_used_bytes", vector((PVC_A, 9_000_000_000))),
        stamp_rule("kubelet_volume_stats_used_bytes", PVC_A_DIMS),
        ("kubelet_volume_stats_capacity_bytes", vector((PVC_A, 10_000_000_000))),
        stamp_rule("kubelet_volume_stats_capacity_bytes", PVC_A_DIMS),
    ]


def without(rules, needle):
    return [rule for rule in rules if needle not in rule[0]]


def test_dimensions_are_equivalent_across_scopes():
    backend, _ = health(full_rules())
    result = backend.read()
    pod_row = item(result, "pod_restarts_total", pod="mysql-exporter-0")
    node_row = item(result, "node_cpu_allocatable", node="ip-10-0-1-10")
    pvc_row = item(result, "pvc_used_bytes", persistentvolumeclaim="prometheus-data")
    namespace_row = item(result, "pods_pending", pod="pending-pod-0")
    for row in (pod_row, node_row, pvc_row, namespace_row):
        assert set(row) == set(pod_row), "모든 행이 같은 키 집합을 가져야 한다"
        assert row["status"] == "ok", (row["query_id"], row["notes"])
        assert row["observed_at_utc"].endswith("Z")
        assert isinstance(row["dimensions"], dict) and row["dimensions"]
    assert pod_row["dimensions"] == {"namespace": "dbops", "pod": "mysql-exporter-0",
                                     "container": "exporter"}
    assert namespace_row["dimensions"] == {"namespace": "dbops", "pod": "pending-pod-0"}
    assert node_row["dimensions"] == {"node": "ip-10-0-1-10"}
    assert pvc_row["dimensions"] == {"namespace": "dbops",
                                     "persistentvolumeclaim": "prometheus-data"}
    assert pod_row["scope"] == "workload" and namespace_row["scope"] == "namespace"
    assert node_row["scope"] == "node" and pvc_row["scope"] == "pvc"


def test_cumulative_and_recent_restarts_are_separate_items():
    backend, _ = health(full_rules())
    result = backend.read()
    cumulative = item(result, "pod_restarts_total", pod="mysql-exporter-0")
    recent = item(result, "pod_restarts_recent_1h", pod="mysql-exporter-0")
    assert cumulative["value"] == 7.0 and cumulative["window"] == "instant"
    assert recent["value"] == 3.0 and recent["window"] == "1h"
    assert "누적" in cumulative["label"] and "최근 1시간" in recent["label"]
    assert cumulative["key"] != recent["key"]


def test_node_ratio_uses_same_node_dimension_and_is_a_separate_item():
    backend, _ = health(full_rules())
    result = backend.read()
    ratio = item(result, "node_cpu_requests_ratio", node="ip-10-0-1-10")
    assert ratio["status"] == "ok"
    assert ratio["value"] == pytest.approx(3.6 / 4.0)
    assert ratio["unit"] == "ratio" and ratio["source"] == "derived"
    assert ratio["query"] is None, "파생 항목은 질의가 아니다"
    assert "kube_pod_info" in item(result, "node_cpu_requests", node="ip-10-0-1-10")["query"]


def test_node_requests_uses_the_conservative_minimum_of_both_join_sides():
    rules = without(full_rules(), f"timestamp({POD_INFO}")
    rules.append(stamp_rule(POD_INFO, NODE_A_DIMS, NODE_B_DIMS, at=OLDER))
    backend, _ = health(rules)
    row = item(backend.read(), "node_cpu_requests", node="ip-10-0-1-10")
    assert row["status"] == "ok"
    assert row["observed_at"] == OLDER, "두 원본 시각 중 이른 쪽을 써야 한다"
    assert row["age_seconds"] == pytest.approx(NOW - OLDER)


def test_node_requests_is_unknown_when_pod_info_timestamp_is_missing():
    rules = without(full_rules(), f"timestamp({POD_INFO}")
    backend, _ = health(rules)
    result = backend.read()
    row = item(result, "node_cpu_requests", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "timestamp_missing"
    assert row["value"] is None
    assert item(result, "node_cpu_requests_ratio", node="ip-10-0-1-10")["status"] == "unknown"


def test_node_requests_is_unknown_when_pod_info_timestamp_is_stale():
    rules = without(full_rules(), f"timestamp({POD_INFO}")
    rules.append(stamp_rule(POD_INFO, NODE_A_DIMS, NODE_B_DIMS, at=STALE))
    backend, _ = health(rules)
    row = item(backend.read(), "node_cpu_requests", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "stale"


def test_pvc_ratio_joins_namespace_and_pvc():
    backend, _ = health(full_rules())
    ratio = item(backend.read(), "pvc_used_ratio", namespace="dbops",
                 persistentvolumeclaim="prometheus-data")
    assert ratio["status"] == "ok"
    assert ratio["value"] == pytest.approx(0.9)


def test_ratio_is_unknown_when_denominator_is_missing():
    rules = without(full_rules(), "allocatable")
    backend, _ = health(rules)
    result = backend.read()
    ratio = item(result, "node_cpu_requests_ratio", node="ip-10-0-1-10")
    assert ratio["status"] == "unknown"
    assert ratio["unknown_reason"] == "denominator_missing"
    assert ratio["value"] is None
    assert "대체하지 않았습니다" in " ".join(ratio["notes"])


def test_derived_overflow_is_fail_closed():
    rules = without(without(full_rules(), f"sum by (node) ({REQUESTS_CPU}"),
                    f"max by (node) ({ALLOCATABLE_CPU}")
    rules += [
        (f"sum by (node) ({REQUESTS_CPU}", vector((NODE_A, 1e308))),
        (f"max by (node) ({ALLOCATABLE_CPU}", vector((NODE_A, 1e-308))),
    ]
    backend, _ = health(rules)
    result = backend.read()
    assert item(result, "node_cpu_requests", node="ip-10-0-1-10")["status"] == "ok"
    ratio = item(result, "node_cpu_requests_ratio", node="ip-10-0-1-10")
    assert ratio["status"] == "unknown"
    assert ratio["unknown_reason"] == "overflow"
    assert ratio["value"] is None
    assert "유한한 수가 아니라" in " ".join(ratio["notes"])


def test_non_finite_values_are_rejected():
    rules = [
        ("kube_node_spec_unschedulable", vector((NODE_A, "NaN"))),
        stamp_rule("kube_node_spec_unschedulable", NODE_A_DIMS),
    ]
    backend, _ = health(rules)
    row = item(backend.read(), "nodes_unschedulable", node="ip-10-0-1-10")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "query_failed"
    assert row["value"] is None


def test_node_join_absent_leaves_requests_unknown_without_global_sum():
    rules = without(full_rules(), "sum by (node)")
    backend, _ = health(rules)
    result = backend.read()
    requests = item(result, "node_cpu_requests")
    assert requests["status"] == "unknown"
    assert requests["unknown_reason"] == "not_collected"
    assert requests["value"] is None
    ratio = item(result, "node_cpu_requests_ratio")
    assert ratio["status"] == "unknown"


# ── fail-closed: 계열 과다 / 모호 / 질의 실패 ──────────────────────────
def test_too_many_series_is_unknown_not_truncated():
    many = vector(*[({"node": f"node-{index}", "cluster": CLUSTER}, 1)
                    for index in range(mod.MAX_SERIES_PER_QUERY + 1)])
    backend, _ = health([("kube_node_spec_unschedulable", many)])
    row = item(backend.read(), "nodes_unschedulable")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "too_many_series"
    assert str(mod.MAX_SERIES_PER_QUERY) in " ".join(row["notes"])


def test_duplicate_label_sets_are_ambiguous_not_summed():
    duplicated = {"resultType": "vector", "result": [
        {"metric": dict(NODE_A), "value": [NOW, "1"]},
        {"metric": dict(NODE_A), "value": [NOW, "2"]},
    ]}
    backend, _ = health([("kube_node_spec_unschedulable", duplicated)])
    row = item(backend.read(), "nodes_unschedulable")
    assert row["unknown_reason"] == "ambiguous_series"
    assert "합산하지 않았습니다" in " ".join(row["notes"])


def test_transport_failure_is_unknown_and_never_raises():
    backend, _ = health([("kube_node_spec_unschedulable", RuntimeError("boom"))])
    result = backend.read()
    row = item(result, "nodes_unschedulable")
    assert row["status"] == "unknown"
    assert row["unknown_reason"] == "query_failed"
    assert result["status"] in ("unavailable", "partial")


def test_http_error_status_is_unknown():
    transport = FakeTransport([], status=403)
    backend, _ = health(transport=transport)
    result = backend.read()
    assert result["coverage"]["data_state"] == "not_collected"
    assert set(result["coverage"]["unknown_reasons"]) <= {"query_failed", "not_collected"}


# ── 소견: Pending/재시작만으로 증설 확정 금지 ──────────────────────────
def test_pending_finding_does_not_conclude_node_scaling():
    backend, _ = health(full_rules())
    result = backend.read()
    pending = finding(result, "pods_pending")
    assert pending is not None
    assert pending["severity"] == "attention"
    assert pending["confidence"] == "observed"
    checks = " ".join(pending["recommended_check"])
    for needle in ("FailedScheduling", "taint", "PVC", "Quota"):
        assert needle in checks
    assert "증설 필요를 확정하지 않습니다" in checks
    assert "확정하지 않았습니다" in pending["not_concluded"]
    for row in result["findings"]:
        assert row["severity"] in ("info", "attention", "unknown")
        assert "증설" not in row["statement"]


def test_restart_finding_separates_recent_from_cumulative():
    backend, _ = health(full_rules())
    restart = finding(backend.read(), "pod_restarts_recent")
    assert restart and restart["severity"] == "attention"
    assert "누적 재시작과는 다른 지표" in restart["statement"]
    assert any("증설 근거로 쓰지 마세요" in check for check in restart["recommended_check"])


def test_findings_are_deterministic_and_reference_item_keys():
    backend, _ = health(full_rules())
    first = backend.read()
    backend2, _ = health(full_rules())
    second = backend2.read()
    assert first["findings"] == second["findings"]
    assert [row["key"] for row in first["items"]] == [row["key"] for row in second["items"]]
    keys = {row["key"] for row in first["items"]}
    for row in first["findings"]:
        for evidence in row["evidence"]:
            assert evidence in keys


# ── 계약/표기 ──────────────────────────────────────────────────────────
def test_envelope_contract_keys():
    backend, _ = health(full_rules())
    result = backend.read()
    assert result["schema_version"] == mod.SCHEMA_VERSION
    assert set(result) == {"schema_version", "status", "report_only", "updated_at", "origin",
                           "items", "findings", "coverage", "limits", "thresholds",
                           "verification"}
    assert result["report_only"] is True
    assert result["origin"]["cluster_name"] == CLUSTER
    assert result["origin"]["cluster_label"] == "cluster"
    assert result["coverage"]["sources_with_data"]["prometheus_self"] is False
    assert result["limits"]["max_series_per_query"] == mod.MAX_SERIES_PER_QUERY


def test_item_contract_keys_are_unchanged():
    backend, _ = health(full_rules())
    row = item(backend.read(), "pod_restarts_total", pod="mysql-exporter-0")
    assert set(row) == {"key", "query_id", "group", "label", "unit", "scope", "dimensions",
                        "status", "value", "observed_at", "observed_at_utc", "age_seconds",
                        "window", "source", "query", "unknown_reason", "notes"}


def test_live_aws_observation_is_marked_unverified():
    backend, _ = health(full_rules())
    verification = backend.read()["verification"]
    assert verification["live_aws_observed"] is False
    assert verification["offline_tested"] is True
    assert "kube_pod_info" in verification["note"]
    assert "remote_write" in verification["note"] and "미검증" in verification["note"]


# ── 소견 요약이 미수집을 0 으로 세지 않는다 ────────────────────────────
def pending_only_rules(unschedulable=None):
    """Pending 1건만 관측된 상황. unschedulable 은 기본적으로 미수집(빈 벡터)."""
    rules = [
        ("kube_pod_status_phase", vector((PENDING_POD | {"cluster": CLUSTER}, 1))),
        stamp_rule("kube_pod_status_phase", PENDING_POD),
    ]
    if unschedulable is not None:
        rules += [
            ("kube_pod_status_unschedulable",
             vector((PENDING_POD | {"cluster": CLUSTER}, unschedulable))),
            stamp_rule("kube_pod_status_unschedulable", PENDING_POD),
        ]
    return rules


def test_finding_does_not_count_unknown_as_zero():
    """pods_unschedulable 이 unknown 인데 '0건'으로 요약하면 결함이다."""
    backend, _ = health(pending_only_rules())
    result = backend.read()
    assert item(result, "pods_unschedulable")["status"] == "unknown"
    pending = finding(result, "pods_pending")
    assert pending is not None
    assert "스케줄 불가 표시 0건" not in pending["statement"]
    assert mod.UNKNOWN_NOT_ZERO in pending["statement"]
    assert "0 건이라는 뜻이 아닙니다" in pending["statement"]
    assert "Pending 1건" in pending["statement"]


def test_finding_keeps_an_observed_zero():
    """실제로 0 을 관측했으면 0 건으로 보고하고 미확인으로 바꾸지 않는다."""
    backend, _ = health(pending_only_rules(unschedulable=0))
    result = backend.read()
    assert item(result, "pods_unschedulable")["status"] == "ok"
    pending = finding(result, "pods_pending")
    assert "스케줄 불가 표시 0건" in pending["statement"]
    assert mod.UNKNOWN_NOT_ZERO not in pending["statement"]


def test_every_finding_declares_its_sources_and_marks_unknown_coverage():
    """모든 소견이 자기 근거 지표의 unknown 을 문장에 남긴다(누락→0 오해 정적 점검)."""
    for rules in (full_rules(), pending_only_rules(), pending_only_rules(unschedulable=0), []):
        backend, _ = health(rules)
        result = backend.read()
        rows = result["items"]
        for row in result["findings"]:
            if row["id"] == "coverage_gap":
                continue
            assert row["id"] in mod.FINDING_SOURCES, row["id"]
            sources = mod.FINDING_SOURCES[row["id"]]
            unknown = [r for r in rows if r["query_id"] in sources and r["status"] != "ok"]
            if unknown:
                assert mod.UNKNOWN_NOT_ZERO in row["statement"], (row["id"], row["statement"])
            else:
                assert mod.UNKNOWN_NOT_ZERO not in row["statement"], row["id"]


def test_finding_sources_only_name_real_query_ids():
    known = {spec["query_id"] for spec in mod.query_catalog(CLUSTER)}
    known |= {spec["query_id"] for spec in mod.DERIVED}
    for identifier, sources in mod.FINDING_SOURCES.items():
        assert sources, identifier
        for query_id in sources:
            assert query_id in known, (identifier, query_id)
