"""실 loopback HTTP로 고정 Prometheus 연결의 경계와 장애 응답을 확인한다."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console.diagnosis import ConfigError, PrometheusQueryClient, TransportError
from dbops_console.platform_health import Health, HealthError, query_catalog


@contextmanager
def prometheus_server(status=200, body=None, location=None):
    requests = []
    content = body if body is not None else json.dumps({
        "status": "success",
        "data": {"resultType": "vector", "result": []},
    }).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path, dict(self.headers)))
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_local_http_uses_fixed_path_without_credentials_or_environment_proxy(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("all_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    with prometheus_server() as (port, requests):
        client = PrometheusQueryClient("db-monitoring", local_port=port)
        result = client.instant('up{cluster="recording-dbmon-eks"}', 1700000000)
    assert result == {"resultType": "vector", "result": []}
    assert len(requests) == 1
    method, path, headers = requests[0]
    assert method == "GET"
    assert urlsplit(path).path == "/api/v1/query"
    assert parse_qs(urlsplit(path).query) == {
        "query": ['up{cluster="recording-dbmon-eks"}'],
        "time": ["1700000000.000"],
    }
    assert headers["Host"] == f"127.0.0.1:{port}"
    assert not any(key.lower() in ("authorization", "x-amz-security-token")
                   for key in headers)
    assert (client.namespace, client.service, client.port) == (
        "db-monitoring", "prometheus-server", 80)


def test_local_http_refuses_redirect_before_contacting_redirect_target():
    with prometheus_server() as (target, received):
        with prometheus_server(
                status=302, location=f"http://127.0.0.1:{target}/api/v1/query") as (
                    port, requests):
            with pytest.raises(TransportError, match="redirect"):
                PrometheusQueryClient("db-monitoring", local_port=port).instant("up")
    assert len(requests) == 1
    assert received == []


def test_local_http_enforces_response_body_cap():
    with prometheus_server(body=b"x" * 129) as (port, requests):
        client = PrometheusQueryClient("db-monitoring", local_port=port, max_body_bytes=128)
        with pytest.raises(TransportError, match="body cap"):
            client.instant("up")
    assert len(requests) == 1


@pytest.mark.parametrize("port", [True, False, 0, -1, 80, 1023, 65536, "19090", 19090.0])
def test_local_port_requires_unprivileged_integer(port):
    with pytest.raises(ConfigError, match="local port"):
        PrometheusQueryClient("db-monitoring", local_port=port)


@pytest.mark.parametrize("url", [
    "http://localhost:19090/api/v1/query",
    "http://169.254.169.254:19090/api/v1/query",
    "https://127.0.0.1:19090/api/v1/query",
    "http://127.0.0.1:19091/api/v1/query",
    "http://user:password@127.0.0.1:19090/api/v1/query",
    "http://127.0.0.1:19090/-/reload",
    "http://127.0.0.1:19090/api/v1/admin/tsdb/delete_series",
    "http://127.0.0.1:19090/api/v1/query#other",
])
def test_local_connection_refuses_host_path_and_port_changes(url):
    client = PrometheusQueryClient("db-monitoring", local_port=19090)
    with pytest.raises(TransportError):
        client._assert_safe_url(url)


def test_default_connection_keeps_kubernetes_service_dns():
    client = PrometheusQueryClient("db-monitoring")
    assert client.endpoint == "http://prometheus-server.db-monitoring.svc.cluster.local"
    client._assert_safe_url(client.endpoint + "/api/v1/query?query=up")
    with pytest.raises(TransportError):
        client._assert_safe_url("http://127.0.0.1:19090/api/v1/query")


def test_health_observation_reports_logical_source_and_failed_local_connection():
    class Unavailable:
        def request(self, method, url, headers, timeout):
            assert urlsplit(url).hostname == "127.0.0.1"
            assert urlsplit(url).port == 19090
            assert 'cluster="recording-dbmon-eks"' in parse_qs(
                urlsplit(url).query)["query"][0]
            raise TransportError("port forward unavailable")

    backend = Health(region="ap-northeast-2", cluster_name="recording-dbmon-eks",
                     prometheus_namespace="db-monitoring", prometheus_local_port=19090,
                     enabled=True, transport=Unavailable())
    result = backend.read()
    assert result["origin"]["connection_kind"] == "loopback_forward"
    assert result["origin"]["prometheus_namespace"] == "db-monitoring"
    assert result["origin"]["prometheus_port"] == 80
    assert result["origin"]["prometheus_local_port"] == 19090
    assert result["origin"]["cluster_name"] == "recording-dbmon-eks"
    assert result["coverage"]["items_ok"] == 0
    assert result["coverage"]["queries_sent"] > 0
    assert result["coverage"]["unknown_reasons"]["query_failed"] > 0
    assert result["status"] != "ok"


@pytest.mark.parametrize("kwargs", [
    {},
    {"workspace_id": "ws-11111111-2222-3333-4444-555555555555"},
    {"prometheus_namespace": "db-monitoring", "workspace_id": "ws-11111111-2222-3333-4444-555555555555"},
])
def test_health_local_connection_requires_exclusive_eks_source(kwargs):
    with pytest.raises(HealthError):
        Health(prometheus_local_port=19090, **kwargs)


def test_single_cluster_catalog_requires_absent_label_without_widening_other_filters():
    original = query_catalog("recording-dbmon-eks")
    local = query_catalog("recording-dbmon-eks", single_cluster_endpoint=True)
    assert len(original) == len(local)
    for default, endpoint in zip(original, local):
        assert endpoint["query_id"] == default["query_id"]
        assert endpoint["value"] == default["value"].replace(
            'cluster="recording-dbmon-eks"', 'cluster=""')
        assert endpoint["observed_from"] == tuple(
            q.replace('cluster="recording-dbmon-eks"', 'cluster=""')
            for q in default["observed_from"])
        assert 'cluster=""' in endpoint["value"]
    default = Health(region="ap-northeast-2", workspace_id="ws-11111111-2222",
                     cluster_name="recording-dbmon-eks", enabled=False)
    assert default.read()["origin"]["scope_basis"] == "exact_cluster_label"


@pytest.mark.parametrize("kwargs", [
    {},
    {"workspace_id": "ws-11111111-2222-3333-4444-555555555555"},
    {"prometheus_namespace": "db-monitoring"},
])
def test_single_cluster_scope_requires_explicit_local_connection(kwargs):
    with pytest.raises(HealthError):
        Health(prometheus_single_cluster=True, **kwargs)


def test_single_cluster_health_exposes_scope_without_fabricating_metric_labels():
    class Sample:
        def request(self, method, url, headers, timeout):
            query = parse_qs(urlsplit(url).query)["query"][0]
            assert 'cluster=""' in query
            data = {"resultType": "vector", "result": []}
            if "prometheus_tsdb_head_series" in query:
                now = 1700000000
                value = now - 30 if "timestamp(" in query else 15234
                data["result"] = [{"metric": {}, "value": [now, str(value)]}]
            return 200, json.dumps({"status": "success", "data": data})

    result = Health(region="ap-northeast-2", cluster_name="recording-dbmon-eks",
                    prometheus_namespace="db-monitoring", prometheus_local_port=19090,
                    prometheus_single_cluster=True, enabled=True, transport=Sample(),
                    clock=lambda: 1700000000).read()
    assert result["origin"]["scope_basis"] == "configured_single_cluster_endpoint"
    assert result["origin"]["cluster_label_value"] == ""
    item = next(row for row in result["items"] if row["query_id"] == "tsdb_head_series")
    assert item["status"] == "ok"
    assert item["value"] == 15234
    assert item["dimensions"] == {}
    assert item["observed_at"] == 1699999970
    checks = next(f for f in result["findings"] if f["id"] == "coverage_gap")["recommended_check"]
    assert "cluster 라벨 없는 계열만 조회" in checks[1]
    assert 'cluster="recording-dbmon-eks"' not in checks[1]
    assert "local TSDB self/remote_write 지표를 조회" in checks[2]


@pytest.mark.parametrize("source,local_self", [
    ({"workspace_id": "ws-11111111-2222"}, False),
    ({"prometheus_namespace": "db-monitoring"}, True),
])
def test_coverage_guidance_matches_selected_metrics_source(source, local_self):
    class NoSamples:
        def request(self, method, url, headers, timeout):
            return 200, json.dumps({
                "status": "success",
                "data": {"resultType": "vector", "result": []},
            })

    result = Health(region="ap-northeast-2", cluster_name="recording-dbmon-eks",
                    enabled=True, transport=NoSamples(), clock=lambda: 1700000000,
                    **source).read()
    checks = next(f for f in result["findings"] if f["id"] == "coverage_gap")["recommended_check"]
    assert 'cluster="recording-dbmon-eks"' in checks[1]
    assert ("local TSDB self/remote_write 지표를 조회" in checks[2]) is local_self
    assert ("AMP 질의 경로" in checks[2]) is not local_self
