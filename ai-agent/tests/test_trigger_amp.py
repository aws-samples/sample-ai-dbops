"""trigger/amp.py (AMP 트리거 수집 소스) 오프라인 계약 검증.

네트워크와 AWS 자격증명을 쓰지 않는다 — 가짜 세션이 자격증명 제공자와 HTTP 요청자를
동시에 대신하며, SigV4 서명은 실제 botocore 로 수행하되 예제 키를 쓴다. 가짜 세션에
등록되지 않은 쿼리는 "데이터 없음"으로 돌아오고, /api/v1/query 외의 경로나 DB/CloudWatch
접근은 테스트가 실패시킨다.

검증 대상(모듈이 약속한 계약):
  - 엔드포인트는 해당 리전의 AMP 워크스페이스 URL 만 허용한다(서명 헤더 유출 차단)
  - 프레임 시각은 AMP 가 가진 실제 raw 샘플 시각이며 (after, now] 로 엄격히 걸러진다
  - 결측은 0 이 아니라 None 이고, 소스 시각이 낡거나 확인 불가면 값은 None 이다
  - 메트릭 1 건은 시계열 1 건이어야 하며 다건/불명 타입/AMP error·warning 은 예외다
  - 컨텍스트는 원본 값·원본 시각 그대로이며 음수도 보존하고, 느린 메트릭을 위해
    after 이전까지 seed 범위를 넓히되 그 포인트는 프레임 시각이 되지 않는다
  - 컨텍스트 시계열 한도 초과는 절단이 아니라 예외다
실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import importlib.util
import math
import os
import unittest
from urllib.parse import parse_qs, urlsplit

from botocore.credentials import Credentials

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "trigger_amp", os.path.join(os.path.dirname(_HERE), "trigger", "amp.py"))
amp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(amp)

WS = "https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-12345678-abcd-1234-abcd-1234567890ab"
REGION = "ap-northeast-2"

AFTER = 1767000000.0
NOW = AFTER + 30.0

SELECTOR = '{__name__=~"mysql_.+", instance="db1"}'
M1 = "threads_running"
M2 = "slow_query_rate"
Q1 = 'mysql_threads_running{instance="db1"}'
T1 = 'timestamp(mysql_threads_running{instance="db1"})'
Q2 = 'rate(mysql_slow_queries_total{instance="db1"}[1m])'
T2 = 'timestamp(mysql_slow_queries_total{instance="db1"})'


def target(metrics=None, selector=SELECTOR, **over):
    base = {
        "server_id": "prod-mysql-db1",
        "db_identifier": "db1",
        "context_selector": selector,
        "metrics": metrics if metrics is not None else [
            {"id": M1, "query": Q1, "timestamp_query": T1, "max_age_seconds": 60},
            {"id": M2, "query": Q2, "timestamp_query": T2, "max_age_seconds": 60},
        ],
    }
    base.update(over)
    return base


# ── 응답 빌더 ────────────────────────────────────────────────────────────

def _num(value):
    """Prometheus 는 수치를 문자열로 돌려준다."""
    if value is None:
        return "NaN"
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    if value == float("inf"):
        return "+Inf"
    return repr(float(value))


def matrix(series):
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": labels, "values": [[ts, _num(v)] for ts, v in points]}
        for labels, points in series]}}


def vector(value, labels=None, at=0):
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": labels or {}, "value": [at, _num(value)]}]}}


def empty_vector():
    return {"status": "success", "data": {"resultType": "vector", "result": []}}


def multi_vector(values):
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"shard": str(i)}, "value": [0, _num(v)]} for i, v in enumerate(values)]}}


def scalar(value):
    return {"status": "success", "data": {"resultType": "scalar", "result": [0, _num(value)]}}


def string_result():
    return {"status": "success", "data": {"resultType": "string", "result": [0, "hello"]}}


def amp_error():
    return {"status": "error", "errorType": "bad_data", "error": "parse error"}


def amp_warning():
    return {"status": "success", "warnings": ["results truncated due to limit"],
            "data": {"resultType": "matrix", "result": []}}


# ── 가짜 AMP / 세션 ─────────────────────────────────────────────────────

class FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


class FakeAmp:
    """등록된 PromQL 에만 응답한다. range 벡터 쿼리는 matrix 로 답한다."""

    def __init__(self, series=None, handlers=None, status_code=200, matrix_payload=None):
        self.series = series or []
        self.handlers = handlers or {}
        self.status_code = status_code
        self.matrix_payload = matrix_payload
        self.calls = []          # (promql, time, path)

    def __call__(self, url, headers):
        parts = urlsplit(url)
        if parts.path != urlsplit(WS).path + "/api/v1/query":
            raise AssertionError(f"unexpected AMP path: {parts.path}")
        if parts.netloc != urlsplit(WS).netloc:
            raise AssertionError(f"request sent to foreign host: {parts.netloc}")
        query = parse_qs(parts.query)
        promql = query["query"][0]
        at = float(query["time"][0])
        self.calls.append((promql, at, parts.path))

        if promql.endswith("]"):
            payload = self.matrix_payload if self.matrix_payload is not None else matrix(self.series)
            return FakeResponse(payload, self.status_code, "range")
        handler = self.handlers.get(promql)
        if handler is None:
            return FakeResponse(empty_vector(), self.status_code, "no-data")
        return FakeResponse(handler(at), self.status_code, "instant")

    @property
    def range_queries(self):
        return [c[0] for c in self.calls if c[0].endswith("]")]


class FakeSession:
    """자격증명 제공자 + HTTP 요청자. 외부 자격증명/네트워크를 쓰지 않는다."""

    def __init__(self, amp_backend):
        self.amp = amp_backend
        self.sent = []

    def get_credentials(self):
        return Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/EXAMPLEKEY", "FwoSESSIONTOKEN")

    def request(self, method, url, headers, timeout):
        self.sent.append({"method": method, "url": url, "headers": headers, "timeout": timeout})
        return self.amp(url, headers)


def make_source(amp_backend, **kwargs):
    kwargs.setdefault("endpoint", WS)
    kwargs.setdefault("region", REGION)
    return amp.AmpSource(session=FakeSession(amp_backend), **kwargs)


# ── 기본 픽스처: 느린 메트릭 + 경계 샘플 포함 ────────────────────────────

LBL_FAST = {"__name__": "mysql_threads_running", "instance": "db1", "job": "mysqld"}
LBL_RATE = {"__name__": "mysql_slow_queries_total", "instance": "db1", "job": "mysqld"}
LBL_SLOW = {"__name__": "mysql_table_stats_age_seconds", "instance": "db1", "job": "mysqld"}

DEFAULT_SERIES = [
    # AFTER 는 이미 처리한 샘플(경계 제외), AFTER-5 는 seed, +10/+25 가 새 샘플이다.
    (LBL_FAST, [(AFTER - 5, 3.0), (AFTER, 4.0), (AFTER + 10, 7.0), (AFTER + 25, 9.0)]),
    (LBL_RATE, [(AFTER + 10, 1200.0)]),
    # 느린 메트릭: 구간(30s) 안에는 포인트가 없고 seed 범위에만 있다.
    (LBL_SLOW, [(AFTER - 200, 86400.0)]),
]

DEFAULT_HANDLERS = {
    Q1: lambda t: vector(7.0 if t < AFTER + 20 else 9.0, LBL_FAST, t),
    T1: lambda t: vector(t - 2.0, {}, t),
    Q2: lambda t: vector(0.5, {}, t),
    T2: lambda t: vector(t - 1.0, {}, t),
}


def default_amp(**kw):
    kw.setdefault("series", DEFAULT_SERIES)
    kw.setdefault("handlers", dict(DEFAULT_HANDLERS))
    return FakeAmp(**kw)


class EndpointValidationTest(unittest.TestCase):
    """SigV4 서명 헤더가 임의 호스트로 나가지 못하게 막는다."""

    def _reject(self, endpoint, region=REGION):
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), endpoint=endpoint, region=region)

    def test_accepts_amp_workspace_url_and_normalizes(self):
        src = make_source(default_amp(), endpoint=WS + "/")
        self.assertEqual(src.endpoint, WS)

    def test_accepts_fips_and_api_aws_hosts(self):
        path = urlsplit(WS).path
        for host in (f"aps-workspaces-fips.{REGION}.amazonaws.com",
                     f"aps-workspaces.{REGION}.api.aws"):
            src = make_source(default_amp(), endpoint=f"https://{host}{path}")
            self.assertEqual(src.endpoint, f"https://{host}{path}")

    def test_rejects_plain_http(self):
        self._reject(WS.replace("https://", "http://"))

    def test_rejects_foreign_host(self):
        self._reject("https://evil.example.com/workspaces/ws-12345678-abcd")

    def test_rejects_region_mismatch(self):
        self._reject(WS, region="us-east-1")

    def test_rejects_non_workspace_path(self):
        self._reject("https://aps-workspaces.ap-northeast-2.amazonaws.com/api/v1/query")

    def test_rejects_port_userinfo_query_fragment(self):
        host = f"aps-workspaces.{REGION}.amazonaws.com"
        path = urlsplit(WS).path
        self._reject(f"https://{host}:8443{path}")
        self._reject(f"https://user:pw@{host}{path}")
        self._reject(f"https://{host}{path}?x=1")
        self._reject(f"https://{host}{path}#frag")

    def test_rejects_malformed_region_and_empty_endpoint(self):
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), region="not-a-region")
        self._reject("   ")

    def test_rejects_bad_limits(self):
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), max_context_series=0)
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), seed_lookback_seconds=-1)

    def test_rejects_session_without_credentials(self):
        with self.assertRaises(amp.AmpConfigError):
            amp.AmpSource(WS, REGION, session=object())


class TargetValidationTest(unittest.TestCase):
    def _reject(self, tgt):
        src = make_source(default_amp())
        with self.assertRaises(amp.AmpConfigError):
            src.collect(tgt, AFTER, NOW)

    def test_requires_server_and_db_identifier(self):
        self._reject(target(server_id=""))
        self._reject(target(db_identifier=None))

    def test_selector_must_be_plain_scoped_vector_selector(self):
        self._reject(target(selector='mysql_up{instance="db1"}[5m]'))   # 이미 range
        self._reject(target(selector='mysql_up{instance="db1"} offset 5m'))
        self._reject(target(selector='mysql_up{instance="db1"} @ 1767000000'))
        self._reject(target(selector="mysql_up"))                       # 대상 미지정
        self._reject(target(selector=""))

    def test_metric_definitions_must_be_complete_and_unique(self):
        good = {"id": M1, "query": Q1, "timestamp_query": T1, "max_age_seconds": 60}
        self._reject(target(metrics=[]))
        self._reject(target(metrics=[{**good, "timestamp_query": ""}]))
        self._reject(target(metrics=[{**good, "max_age_seconds": 0}]))
        self._reject(target(metrics=[{**good, "max_age_seconds": "60"}]))
        self._reject(target(metrics=[dict(good), dict(good)]))
        self._reject(target(metrics=[{"query": Q1, "timestamp_query": T1, "max_age_seconds": 60}]))

    def test_rejects_non_finite_window(self):
        src = make_source(default_amp())
        with self.assertRaises(amp.AmpConfigError):
            src.collect(target(), float("nan"), NOW)


class SigV4Test(unittest.TestCase):
    def test_requests_are_signed_for_aps_in_region(self):
        backend = default_amp()
        session = FakeSession(backend)
        src = amp.AmpSource(WS, REGION, session=session)
        src.collect(target(), AFTER, NOW)

        self.assertTrue(session.sent)
        for sent in session.sent:
            auth = sent["headers"]["Authorization"]
            self.assertIn("AWS4-HMAC-SHA256", auth)
            self.assertIn(f"/{REGION}/aps/aws4_request", auth)
            self.assertIn("AKIAIOSFODNN7EXAMPLE", auth)
            self.assertIn("X-Amz-Security-Token", sent["headers"])
            self.assertEqual(sent["method"], "GET")
            self.assertTrue(sent["url"].startswith(WS + "/api/v1/query?"))

    def test_query_string_is_sent_in_sigv4_canonical_form(self):
        """The service rebuilds the canonical query from the decoded values with RFC 3986 encoding
        (space = %20, a literal '+' = %2B). A query string in any other form is signed over different
        bytes than the service checks — every PromQL with a space was refused with HTTP 403."""
        from urllib.parse import quote, unquote, urlsplit
        session = FakeSession(default_amp())
        amp.AmpSource(WS, REGION, session=session).collect(target(), AFTER, NOW)
        self.assertTrue(session.sent)
        spaced = 0
        for sent in session.sent:
            raw = urlsplit(sent["url"]).query
            pairs = sorted(pair.partition("=")[::2] for pair in raw.split("&"))
            canonical = "&".join(f"{quote(unquote(k), safe='-_.~')}={quote(unquote(v), safe='-_.~')}" for k, v in pairs)
            self.assertEqual("&".join(sorted(raw.split("&"))), canonical, sent["url"])
            spaced += "%20" in raw
        self.assertGreater(spaced, 0, "the fixture queries must contain spaces")

    def test_credentials_are_frozen_when_available(self):
        class Frozen:
            def __init__(self):
                self.frozen = 0

            def get_frozen_credentials(self):
                self.frozen += 1
                return Credentials("AKIAIOSFODNN7EXAMPLE", "secret", None)

        tracker = Frozen()

        class S(FakeSession):
            def get_credentials(self):
                return tracker

        src = amp.AmpSource(WS, REGION, session=S(default_amp()))
        src.collect(target(), AFTER, NOW)
        self.assertGreater(tracker.frozen, 0)

    def test_missing_credentials_raise(self):
        class S(FakeSession):
            def get_credentials(self):
                return None

        src = amp.AmpSource(WS, REGION, session=S(default_amp()))
        with self.assertRaises(amp.AmpConfigError):
            src.collect(target(), AFTER, NOW)


class CollectFrameTest(unittest.TestCase):
    def setUp(self):
        self.backend = default_amp()
        self.src = make_source(self.backend)
        self.frames = self.src.collect(target(), AFTER, NOW)

    def test_one_frame_per_real_sample_timestamp_in_order(self):
        self.assertEqual([f["timestamp"] for f in self.frames], [AFTER + 10, AFTER + 25])

    def test_already_processed_boundary_sample_is_excluded(self):
        self.assertNotIn(AFTER, [f["timestamp"] for f in self.frames])

    def test_seed_points_before_after_never_become_frames(self):
        for stamp in (AFTER - 5, AFTER - 200):
            self.assertNotIn(stamp, [f["timestamp"] for f in self.frames])

    def test_frame_shape_and_server_id(self):
        frame = self.frames[0]
        self.assertEqual(set(frame), {"server_id", "timestamp", "values", "observed_at",
                                      "context", "raw_ref"})
        self.assertEqual(frame["server_id"], "prod-mysql-db1")
        self.assertEqual(set(frame["values"]), {M1, M2})
        self.assertEqual(set(frame["observed_at"]), {M1, M2})

    def test_values_come_from_query_evaluated_at_each_sample_time(self):
        self.assertEqual(self.frames[0]["values"][M1], 7.0)
        self.assertEqual(self.frames[1]["values"][M1], 9.0)
        self.assertEqual(self.frames[0]["observed_at"][M1], AFTER + 10 - 2.0)
        self.assertEqual(self.frames[1]["observed_at"][M2], AFTER + 25 - 1.0)

    def test_raw_ref_points_back_to_amp_without_copying_points(self):
        frame = self.frames[1]
        self.assertEqual(frame["raw_ref"]["endpoint"], WS)
        self.assertEqual(frame["raw_ref"]["selector"], SELECTOR)
        self.assertEqual(frame["raw_ref"]["start"], AFTER)
        self.assertEqual(frame["raw_ref"]["end"], AFTER + 25)
        # 컨텍스트는 seed 때문에 start 보다 앞에서 시작한다 — 숨기지 않고 공개한다.
        self.assertEqual(frame["raw_ref"]["context_start"],
                         NOW - amp.DEFAULT_SEED_LOOKBACK_SECONDS)

    def test_context_keeps_original_values_and_timestamps(self):
        ctx = self.frames[0]["context"]
        fast = [v for k, v in ctx.items() if "mysql_threads_running" in k][0]
        self.assertEqual(fast, {"value": 7.0, "timestamp": AFTER + 10})
        # 두 번째 프레임에서는 더 최신 포인트로 갱신된다.
        ctx2 = self.frames[1]["context"]
        fast2 = [v for k, v in ctx2.items() if "mysql_threads_running" in k][0]
        self.assertEqual(fast2, {"value": 9.0, "timestamp": AFTER + 25})

    def test_context_never_includes_points_after_frame_time(self):
        ctx = self.frames[0]["context"]
        for entry in ctx.values():
            self.assertLessEqual(entry["timestamp"], AFTER + 10)

    def test_slow_metric_survives_via_seed_window_with_old_timestamp(self):
        """구간보다 주기가 긴 메트릭을 "없는 신호"로 만들지 않는다."""
        ctx = self.frames[0]["context"]
        slow = [v for k, v in ctx.items() if "mysql_table_stats_age_seconds" in k]
        self.assertEqual(len(slow), 1)
        self.assertEqual(slow[0], {"value": 86400.0, "timestamp": AFTER - 200})

    def test_context_series_key_is_stable_and_label_scoped(self):
        keys = set(self.frames[0]["context"])
        self.assertEqual(keys, set(self.frames[1]["context"]))
        for key in keys:
            self.assertIn('instance="db1"', key)
            self.assertRegex(key, r"#[0-9a-f]{8}$")

    def test_query_cost_is_disclosed_and_uses_only_instant_query_api(self):
        # 1 (컨텍스트 matrix) + 샘플 2 x 메트릭 2 x (값+소스시각) 2 = 9
        self.assertEqual(len(self.backend.calls), 9)
        self.assertEqual(len(self.backend.range_queries), 1)
        for _promql, _at, path in self.backend.calls:
            self.assertTrue(path.endswith("/api/v1/query"))

    def test_context_range_window_is_max_of_page_and_seed(self):
        self.assertEqual(self.backend.range_queries[0], f"{SELECTOR}[300s]")
        self.assertEqual(self.backend.calls[0][1], NOW)

    def test_window_follows_page_length_when_longer_than_seed(self):
        backend = default_amp()
        src = make_source(backend, seed_lookback_seconds=30)
        src.collect(target(), NOW - 90, NOW)
        self.assertEqual(backend.range_queries[0], f"{SELECTOR}[90s]")

    def test_seed_can_be_disabled(self):
        backend = default_amp()
        src = make_source(backend, seed_lookback_seconds=0)
        frames = src.collect(target(), AFTER, NOW)
        self.assertEqual(backend.range_queries[0], f"{SELECTOR}[30s]")
        self.assertEqual([f["timestamp"] for f in frames], [AFTER + 10, AFTER + 25])


class SeriesKeyTest(unittest.TestCase):
    def test_label_order_does_not_change_key(self):
        a = amp._series_key({"__name__": "m", "a": "1", "b": "2"})
        b = amp._series_key({"b": "2", "__name__": "m", "a": "1"})
        self.assertEqual(a, b)

    def test_different_labels_produce_different_keys(self):
        a = amp._series_key({"__name__": "m", "instance": "db1"})
        b = amp._series_key({"__name__": "m", "instance": "db2"})
        self.assertNotEqual(a, b)


class BoundaryTest(unittest.TestCase):
    def test_sample_exactly_at_now_is_included(self):
        series = [(LBL_FAST, [(AFTER, 1.0), (NOW, 2.0)])]
        src = make_source(default_amp(series=series))
        frames = src.collect(target(), AFTER, NOW)
        self.assertEqual([f["timestamp"] for f in frames], [NOW])

    def test_no_new_sample_returns_empty_list(self):
        series = [(LBL_FAST, [(AFTER - 10, 1.0), (AFTER, 2.0)])]
        backend = default_amp(series=series)
        src = make_source(backend)
        self.assertEqual(src.collect(target(), AFTER, NOW), [])
        self.assertEqual(len(backend.calls), 1)   # 메트릭 쿼리는 아예 나가지 않는다

    def test_empty_matrix_returns_empty_list(self):
        src = make_source(default_amp(series=[]))
        self.assertEqual(src.collect(target(), AFTER, NOW), [])

    def test_non_advancing_window_queries_nothing(self):
        backend = default_amp()
        src = make_source(backend)
        self.assertEqual(src.collect(target(), NOW, NOW), [])
        self.assertEqual(src.collect(target(), NOW, NOW - 1), [])
        self.assertEqual(backend.calls, [])

    def test_sub_second_window_still_queries_one_second(self):
        series = [(LBL_FAST, [(AFTER + 0.4, 1.0)])]
        backend = default_amp(series=series)
        src = make_source(backend, seed_lookback_seconds=0)
        frames = src.collect(target(), AFTER, AFTER + 0.5)
        self.assertEqual(backend.range_queries[0], f"{SELECTOR}[1s]")
        self.assertEqual([f["timestamp"] for f in frames], [AFTER + 0.4])


class FreshnessTest(unittest.TestCase):
    def _collect(self, handlers, series=None, metrics=None):
        backend = default_amp(series=series or [(LBL_FAST, [(AFTER + 10, 1.0)])],
                              handlers=handlers)
        src = make_source(backend)
        return backend, src.collect(target(metrics=metrics), AFTER, NOW)

    def test_stale_source_timestamp_drops_value_but_keeps_timestamp(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[T1] = lambda t: vector(t - 600.0, {}, t)   # max_age 60 초과
        _, frames = self._collect(handlers)
        frame = frames[0]
        self.assertIsNone(frame["values"][M1])
        self.assertEqual(frame["observed_at"][M1], AFTER + 10 - 600.0)
        # 다른 메트릭은 영향받지 않는다 — 관련 규칙만 건너뛴다.
        self.assertEqual(frame["values"][M2], 0.5)

    def test_missing_current_value_is_none_not_zero(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: empty_vector()
        _, frames = self._collect(handlers)
        frame = frames[0]
        self.assertIsNone(frame["values"][M1])
        self.assertNotEqual(frame["values"][M1], 0.0)
        self.assertEqual(frame["observed_at"][M1], AFTER + 10 - 2.0)
        self.assertEqual(frame["values"][M2], 0.5)

    def test_missing_source_timestamp_cannot_prove_freshness(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[T1] = lambda t: empty_vector()
        _, frames = self._collect(handlers)
        self.assertIsNone(frames[0]["values"][M1])
        self.assertIsNone(frames[0]["observed_at"][M1])

    def test_non_positive_or_non_finite_source_timestamp_is_rejected(self):
        for bogus in (0.0, -5.0, float("nan")):
            handlers = dict(DEFAULT_HANDLERS)
            handlers[T1] = lambda t, b=bogus: vector(b, {}, t)
            _, frames = self._collect(handlers)
            self.assertIsNone(frames[0]["values"][M1])
            self.assertIsNone(frames[0]["observed_at"][M1])

    def test_future_source_timestamp_drops_value(self):
        """소스 시각이 샘플 시각보다 미래면 현재값으로 인정하지 않는다.

        시계 오차이거나 timestamp_query 가 관측 시각이 아닌 이벤트 시각(다음 실행
        예정/만료 예정)을 돌려준 경우다. 둘 다 신선도를 증명하지 못한다.
        """
        for skew in (0.001, 1.0, 3600.0):
            handlers = dict(DEFAULT_HANDLERS)
            handlers[T1] = lambda t, k=skew: vector(t + k, {}, t)
            _, frames = self._collect(handlers)
            self.assertIsNone(frames[0]["values"][M1], f"skew={skew}")
            self.assertEqual(frames[0]["observed_at"][M1], AFTER + 10 + skew)
            # 다른 메트릭은 영향받지 않는다.
            self.assertEqual(frames[0]["values"][M2], 0.5)

    def test_source_timestamp_equal_to_sample_time_is_fresh(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[T1] = lambda t: vector(t, {}, t)
        _, frames = self._collect(handlers)
        self.assertEqual(frames[0]["values"][M1], 7.0)
        self.assertEqual(frames[0]["observed_at"][M1], AFTER + 10)

    def test_scalar_result_type_is_accepted(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: scalar(42.0)
        handlers[T1] = lambda t: scalar(t - 1.0)
        _, frames = self._collect(handlers)
        self.assertEqual(frames[0]["values"][M1], 42.0)

    def test_nan_target_metric_is_missing_not_zero(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: vector(float("nan"), {}, t)
        _, frames = self._collect(handlers)
        self.assertIsNone(frames[0]["values"][M1])
        self.assertEqual(frames[0]["observed_at"][M1], AFTER + 10 - 2.0)

    def test_zero_is_a_real_value_and_preserved(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: vector(0.0, {}, t)
        _, frames = self._collect(handlers)
        self.assertEqual(frames[0]["values"][M1], 0.0)


class ErrorTest(unittest.TestCase):
    def _src(self, **kw):
        return make_source(default_amp(**kw))

    def test_negative_target_metric_violates_contract(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: vector(-1.0, {}, t)
        src = make_source(default_amp(series=[(LBL_FAST, [(AFTER + 10, 1.0)])],
                                      handlers=handlers))
        with self.assertRaises(amp.AmpValueError):
            src.collect(target(), AFTER, NOW)

    def test_raw_context_preserves_negative_and_zero_values(self):
        """컨텍스트는 해석 없이 전달한다 — 음수가 정상인 신호를 버리지 않는다."""
        lbl = {"__name__": "mysql_replica_lag_delta_seconds", "instance": "db1"}
        series = [(LBL_FAST, [(AFTER + 10, 1.0)]),
                  (lbl, [(AFTER + 5, -3.5), (AFTER + 9, 0.0)])]
        src = make_source(default_amp(series=series))
        frames = src.collect(target(), AFTER, NOW)
        # 이 시계열의 포인트도 실제 샘플이므로 각각 프레임 시각이 된다.
        by_ts = {f["timestamp"]: f for f in frames}
        self.assertEqual(sorted(by_ts), [AFTER + 5, AFTER + 9, AFTER + 10])

        def ctx(frame):
            return {k.split("{")[0]: v for k, v in frame["context"].items()}

        self.assertEqual(ctx(by_ts[AFTER + 5])["mysql_replica_lag_delta_seconds"],
                         {"value": -3.5, "timestamp": AFTER + 5})
        self.assertEqual(ctx(by_ts[AFTER + 10])["mysql_replica_lag_delta_seconds"],
                         {"value": 0.0, "timestamp": AFTER + 9})

    def test_non_numeric_context_point_is_skipped_not_fabricated(self):
        lbl = {"__name__": "mysql_gauge", "instance": "db1"}
        series = [(LBL_FAST, [(AFTER + 10, 1.0)]),
                  (lbl, [(AFTER + 2, 5.0), (AFTER + 8, float("nan"))])]
        src = make_source(default_amp(series=series))
        frames = src.collect(target(), AFTER, NOW)
        values = {k.split("{")[0]: v for k, v in frames[0]["context"].items()}
        self.assertEqual(values["mysql_gauge"], {"value": 5.0, "timestamp": AFTER + 2})

    def test_multiple_series_for_one_metric_id_raises(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: multi_vector([1.0, 2.0])
        src = make_source(default_amp(series=[(LBL_FAST, [(AFTER + 10, 1.0)])],
                                      handlers=handlers))
        with self.assertRaises(amp.AmpSeriesError):
            src.collect(target(), AFTER, NOW)

    def test_unsupported_result_type_for_metric_raises(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: string_result()
        src = make_source(default_amp(series=[(LBL_FAST, [(AFTER + 10, 1.0)])],
                                      handlers=handlers))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)

    def test_amp_error_status_raises(self):
        src = make_source(FakeAmp(matrix_payload=amp_error()))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)

    def test_amp_warnings_raise_instead_of_silent_truncation(self):
        src = make_source(FakeAmp(matrix_payload=amp_warning()))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)

    def test_http_error_raises(self):
        src = make_source(default_amp(status_code=500))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)

    def test_context_query_must_return_matrix(self):
        src = make_source(FakeAmp(matrix_payload=vector(1.0)))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)

    def test_too_many_context_series_raises_instead_of_truncating(self):
        series = [({"__name__": f"m{i}", "instance": "db1"}, [(AFTER + 10, 1.0)])
                  for i in range(3)]
        src = make_source(default_amp(series=series), max_context_series=2)
        with self.assertRaises(amp.AmpContextLimitError):
            src.collect(target(), AFTER, NOW)

    def test_duplicate_context_series_key_raises(self):
        series = [(LBL_FAST, [(AFTER + 10, 1.0)]), (LBL_FAST, [(AFTER + 10, 2.0)])]
        src = make_source(default_amp(series=series))
        with self.assertRaises(amp.AmpSeriesError):
            src.collect(target(), AFTER, NOW)

    def test_malformed_sample_timestamp_raises(self):
        payload = {"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": LBL_FAST, "values": [["not-a-time", "1"]]}]}}
        src = make_source(FakeAmp(matrix_payload=payload))
        with self.assertRaises(amp.AmpResponseError):
            src.collect(target(), AFTER, NOW)


class CursorAndLatenessTest(unittest.TestCase):
    """빈 결과(data gap)와 커서 전진의 의미를 코드로 못박는다.

    이 모듈은 exactly-once 를 약속하지 않는다. 빈 결과는 "샘플이 없었다"가 아니라
    "질의 시점에 AMP 에서 보이지 않았다"일 뿐이며, 복구는 호출자의 명시적 겹침
    재질의로만 가능하다. 아래 테스트는 그 한계를 숨기지 않고 고정한다.
    """

    def test_empty_result_does_not_prove_absence_of_samples(self):
        backend = default_amp(series=[])          # 아직 수집 지연으로 안 보이는 상태
        src = make_source(backend)
        self.assertEqual(src.collect(target(), AFTER, NOW), [])

        # 같은 구간의 샘플이 늦게 도착했다.
        backend.series = [(LBL_FAST, [(AFTER + 10, 7.0)])]
        recovered = src.collect(target(), AFTER, NOW)    # 겹침 재질의
        self.assertEqual([f["timestamp"] for f in recovered], [AFTER + 10])

    def test_advancing_cursor_past_a_late_sample_loses_it(self):
        backend = default_amp(series=[])
        src = make_source(backend)
        self.assertEqual(src.collect(target(), AFTER, NOW), [])

        # 빈 결과만 보고 커서를 now 로 전진시킨 뒤 샘플이 도착하면,
        # 다음 구간 (now, now+30] 에서는 영구히 조회되지 않는다.
        backend.series = [(LBL_FAST, [(AFTER + 10, 7.0)])]
        self.assertEqual(src.collect(target(), NOW, NOW + 30), [])

    def test_overlap_requery_is_idempotent_by_server_id_and_timestamp(self):
        backend = default_amp()
        src = make_source(backend)
        first = src.collect(target(), AFTER, NOW)
        overlapped = src.collect(target(), AFTER + 5, NOW)   # 겹쳐서 다시 질의

        def key(frame):
            return (frame["server_id"], frame["timestamp"])

        self.assertEqual([key(f) for f in first], [key(f) for f in overlapped])
        self.assertEqual([f["values"] for f in first], [f["values"] for f in overlapped])
        self.assertEqual([f["observed_at"] for f in first],
                         [f["observed_at"] for f in overlapped])

    def test_empty_result_still_costs_only_the_context_query(self):
        backend = default_amp(series=[])
        src = make_source(backend)
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(backend.calls), 1)

    def test_gap_in_one_metric_does_not_suppress_the_frame(self):
        """일부 메트릭이 비어도 프레임은 나오고 해당 지표만 None 이다."""
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: empty_vector()
        handlers[T1] = lambda t: empty_vector()
        backend = default_amp(series=[(LBL_FAST, [(AFTER + 10, 1.0)])], handlers=handlers)
        frames = make_source(backend).collect(target(), AFTER, NOW)
        self.assertEqual(len(frames), 1)
        self.assertIsNone(frames[0]["values"][M1])
        self.assertIsNone(frames[0]["observed_at"][M1])
        self.assertEqual(frames[0]["values"][M2], 0.5)


class ReplayCacheTest(unittest.TestCase):
    """겹침 재질의 비용 절감 캐시.

    캐시는 기본 비활성이며 ``cache_prefix_seconds``(메트릭 쿼리가 보는 과거 구간 상한)를
    명시해야 켜진다. 키에는 그 구간의 **원시 포인트 전체** 해시가 들어가므로, 마지막
    포인트보다 앞쪽에 끼어든 지연 샘플도 캐시를 무효화한다(rate/increase 보호).
    """

    HORIZON = 120

    def setUp(self):
        self.backend = default_amp()
        self.src = make_source(self.backend, cache_prefix_seconds=self.HORIZON)

    # ── 기본 비활성 ──────────────────────────────────────────────────

    def test_cache_is_disabled_unless_prefix_horizon_is_declared(self):
        backend = default_amp()
        src = make_source(backend)                      # cache_prefix_seconds 미지정
        self.assertFalse(src.cache_enabled)
        src.collect(target(), AFTER, NOW)
        backend.calls.clear()
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(backend.calls), 9)         # 매번 재질의
        self.assertEqual(len(src._cache), 0)

    def test_cache_can_be_disabled_by_entry_bound(self):
        backend = default_amp()
        src = make_source(backend, cache_prefix_seconds=self.HORIZON, max_cache_entries=0)
        self.assertFalse(src.cache_enabled)
        src.collect(target(), AFTER, NOW)
        backend.calls.clear()
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(backend.calls), 9)

    def test_rejects_invalid_cache_settings(self):
        for bad in (0, -1, float("nan"), float("inf"), "120"):
            with self.assertRaises(amp.AmpConfigError):
                make_source(default_amp(), cache_prefix_seconds=bad)
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), max_cache_entries=-1)
        with self.assertRaises(amp.AmpConfigError):
            make_source(default_amp(), max_cache_entries=1.5)

    # ── 재사용 ──────────────────────────────────────────────────────

    def test_identical_replay_costs_only_the_context_request(self):
        first = self.src.collect(target(), AFTER, NOW)
        self.assertEqual(len(self.backend.calls), 9)      # 1 + 2 x 2 x 2
        self.backend.calls.clear()

        second = self.src.collect(target(), AFTER, NOW)
        self.assertEqual(len(self.backend.calls), 1)
        self.assertTrue(self.backend.calls[0][0].endswith("]"))
        self.assertEqual(first, second)
        self.assertEqual(self.src.cache_hits, 2)

    def test_many_replays_still_issue_one_request_each(self):
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        for _ in range(20):
            self.src.collect(target(), AFTER + 5, NOW)
        self.assertEqual(len(self.backend.calls), 20)
        self.assertEqual(self.src.cache_uncovered, 0)

    def test_new_sample_only_queries_the_new_timestamp(self):
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        self.backend.series = [
            (LBL_FAST, [(AFTER - 5, 3.0), (AFTER, 4.0), (AFTER + 10, 7.0),
                        (AFTER + 25, 9.0), (AFTER + 29, 11.0)]),
            (LBL_RATE, [(AFTER + 10, 1200.0)]),
            (LBL_SLOW, [(AFTER - 200, 86400.0)]),
        ]
        frames = self.src.collect(target(), AFTER, NOW)
        self.assertEqual([f["timestamp"] for f in frames],
                         [AFTER + 10, AFTER + 25, AFTER + 29])
        # 기존 두 시각의 프리픽스는 불변이므로 새 시각만 질의한다(1 + 1 x 2 x 2).
        self.assertEqual(len(self.backend.calls), 5)
        self.assertEqual({c[1] for c in self.backend.calls if not c[0].endswith("]")},
                         {AFTER + 29})

    # ── 무효화(핵심 계약) ───────────────────────────────────────────

    def test_late_sample_inserted_before_latest_point_invalidates(self):
        """rate/increase 보호: 지연 샘플이 최신 포인트보다 앞에 끼어들어도 재질의한다.

        AFTER-3 포인트는 (after, now] 밖이라 새 프레임을 만들지 않고, 각 프레임의
        '최신 스냅샷'(값/시각)도 바꾸지 않는다. 마지막 스냅샷만 해싱했다면 캐시가
        그대로 적중해 낡은 rate 가 재사용된다 — 프리픽스 해시가 이를 막는다.
        """
        before = {f["timestamp"]: f for f in self.src.collect(target(), AFTER, NOW)}
        self.backend.calls.clear()

        self.backend.series = [
            (LBL_FAST, [(AFTER - 5, 3.0), (AFTER, 4.0), (AFTER + 10, 7.0), (AFTER + 25, 9.0)]),
            # 뒤늦게 도착한 과거 샘플: rate(x[1m]) 의 입력이 달라진다.
            (LBL_RATE, [(AFTER - 3, 1100.0), (AFTER + 10, 1200.0)]),
            (LBL_SLOW, [(AFTER - 200, 86400.0)]),
        ]
        self.backend.handlers[Q2] = lambda t: vector(2.5, {}, t)
        after_late = {f["timestamp"]: f for f in self.src.collect(target(), AFTER, NOW)}

        # 프레임 시각 집합과 최신 스냅샷은 그대로다 — 그런데도 무효화되어야 한다.
        self.assertEqual(sorted(after_late), [AFTER + 10, AFTER + 25])
        rate_key = [k for k in before[AFTER + 10]["context"] if "slow_queries_total" in k][0]
        self.assertEqual(before[AFTER + 10]["context"][rate_key],
                         after_late[AFTER + 10]["context"][rate_key])
        # 두 프레임 모두 재질의되었고 새 값이 반영됐다.
        self.assertEqual({c[1] for c in self.backend.calls if not c[0].endswith("]")},
                         {AFTER + 10, AFTER + 25})
        self.assertEqual(after_late[AFTER + 10]["values"][M2], 2.5)
        self.assertEqual(after_late[AFTER + 25]["values"][M2], 2.5)

    def test_changed_point_value_at_same_timestamp_invalidates(self):
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        self.backend.series = [
            (LBL_FAST, [(AFTER - 5, 3.0), (AFTER, 4.0), (AFTER + 10, 7.0), (AFTER + 25, 9.0)]),
            (LBL_RATE, [(AFTER + 10, 1200.5)]),      # 값만 변경
            (LBL_SLOW, [(AFTER - 200, 86400.0)]),
        ]
        self.src.collect(target(), AFTER, NOW)
        self.assertEqual({c[1] for c in self.backend.calls if not c[0].endswith("]")},
                         {AFTER + 10, AFTER + 25})

    def test_point_older_than_horizon_does_not_invalidate(self):
        """프리픽스 밖 포인트는 무효화하지 않는다 — horizon 이 쿼리 조회구간을 덮어야 한다."""
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        self.backend.series = [
            (LBL_FAST, [(AFTER - 5, 3.0), (AFTER, 4.0), (AFTER + 10, 7.0), (AFTER + 25, 9.0)]),
            (LBL_RATE, [(AFTER - 210, 900.0), (AFTER + 10, 1200.0)]),   # horizon(120s) 밖
            (LBL_SLOW, [(AFTER - 200, 86400.0)]),
        ]
        self.src.collect(target(), AFTER, NOW)
        self.assertEqual(len(self.backend.calls), 1)

    def test_metric_input_outside_selector_is_an_uncheckable_premise(self):
        """셀렉터가 메트릭 입력을 포함하지 않으면 캐시는 변화를 감지할 수 없다.

        검증 불가능한 전제(모듈 docstring 경고 4-1)를 숨기지 않고 고정해 둔다.
        이 조건을 보장할 수 없으면 캐시를 켜지 말아야 한다.
        """
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        self.backend.handlers[Q1] = lambda t: vector(999.0, {}, t)   # 원시 matrix 는 불변
        frames = self.src.collect(target(), AFTER, NOW)
        self.assertEqual(frames[0]["values"][M1], 7.0)               # 낡은 값 재사용
        self.assertEqual(len(self.backend.calls), 1)

    # ── 프리픽스 커버리지 ───────────────────────────────────────────

    def test_truncated_prefix_disables_reuse_for_that_frame(self):
        """조회 범위가 [t-horizon, t] 를 못 덮으면 캐시를 읽지도 쓰지도 않는다."""
        backend = default_amp()
        src = make_source(backend, cache_prefix_seconds=300)   # seed 300, 페이지 30 → 부족
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(src._cache), 0)
        self.assertEqual(src.cache_uncovered, 2)
        backend.calls.clear()
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(backend.calls), 9)                # 매번 재질의
        self.assertEqual(src.cache_hits, 0)

    def test_reuse_works_when_seed_covers_page_plus_horizon(self):
        backend = default_amp()
        src = make_source(backend, cache_prefix_seconds=300, seed_lookback_seconds=400)
        src.collect(target(), AFTER, NOW)
        self.assertEqual(src.cache_uncovered, 0)
        backend.calls.clear()
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(backend.calls), 1)

    # ── 경계/상한/정리 ──────────────────────────────────────────────

    def test_changed_metric_config_is_not_reused(self):
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        metrics = [
            {"id": M1, "query": Q1, "timestamp_query": T1, "max_age_seconds": 5},
            {"id": M2, "query": Q2, "timestamp_query": T2, "max_age_seconds": 60},
        ]
        self.src.collect(target(metrics=metrics), AFTER, NOW)
        self.assertEqual(len(self.backend.calls), 9)

    def test_other_server_does_not_share_cache(self):
        self.src.collect(target(), AFTER, NOW)
        self.backend.calls.clear()
        self.src.collect(target(server_id="prod-mysql-db2"), AFTER, NOW)
        self.assertEqual(len(self.backend.calls), 9)

    def test_pruned_entries_are_requeried_not_fabricated(self):
        self.src.collect(target(), AFTER, NOW)
        # 커서를 전진시키면 AFTER+10 항목은 다시 요청될 수 없으므로 정리된다.
        self.src.collect(target(), AFTER + 20, NOW)
        self.assertTrue(all(k[1] > AFTER + 20 for k in self.src._cache))

        self.backend.calls.clear()
        self.backend.handlers[Q1] = lambda t: vector(123.0, {}, t)
        frames = {f["timestamp"]: f for f in self.src.collect(target(), AFTER, NOW)}
        # 정리된 시각은 추정으로 되살리지 않고 AMP 에 다시 물어 현재 응답을 쓴다.
        self.assertEqual(frames[AFTER + 10]["values"][M1], 123.0)
        self.assertEqual({c[1] for c in self.backend.calls if not c[0].endswith("]")},
                         {AFTER + 10})

    def test_cache_is_bounded_by_lru(self):
        backend = default_amp()
        src = make_source(backend, cache_prefix_seconds=self.HORIZON, max_cache_entries=1)
        src.collect(target(), AFTER, NOW)
        self.assertEqual(len(src._cache), 1)
        # 가장 오래된 항목이 쫓겨났으므로 재질의한다(값을 재생성하지 않는다).
        backend.calls.clear()
        src.collect(target(), AFTER, NOW)
        self.assertGreater(len(backend.calls), 1)
        self.assertEqual(len(src._cache), 1)

    def test_frames_are_copies_so_callers_cannot_poison_the_cache(self):
        frames = self.src.collect(target(), AFTER, NOW)
        frames[0]["values"][M1] = 999.0
        frames[0]["observed_at"][M1] = 0.0
        again = self.src.collect(target(), AFTER, NOW)
        self.assertEqual(again[0]["values"][M1], 7.0)
        self.assertEqual(again[0]["observed_at"][M1], AFTER + 10 - 2.0)

    def test_context_is_never_served_from_cache(self):
        self.src.collect(target(), AFTER, NOW)
        # 원시 포인트가 그대로여도 context 는 매번 matrix 로부터 다시 만든다.
        frames = self.src.collect(target(), AFTER, NOW)
        slow = [v for k, v in frames[0]["context"].items() if "table_stats_age" in k][0]
        self.assertEqual(slow, {"value": 86400.0, "timestamp": AFTER - 200})

    def test_errors_are_not_cached(self):
        handlers = dict(DEFAULT_HANDLERS)
        handlers[Q1] = lambda t: multi_vector([1.0, 2.0])
        backend = default_amp(series=[(LBL_FAST, [(AFTER + 10, 1.0)])], handlers=handlers)
        src = make_source(backend, cache_prefix_seconds=self.HORIZON)
        with self.assertRaises(amp.AmpSeriesError):
            src.collect(target(), AFTER, NOW)
        self.assertEqual(len(src._cache), 0)
        backend.handlers[Q1] = lambda t: vector(7.0, {}, t)
        frames = src.collect(target(), AFTER, NOW)
        self.assertEqual(frames[0]["values"][M1], 7.0)


if __name__ == "__main__":
    unittest.main()
