"""AmpSource -> Service -> Runtime 까지의 HA 정규 경로 통합 검증(오프라인).

이 테스트의 숫자는 임의로 고른 값이 아니다. `tests/ha/ha_liveness_gate_tests.yaml`
(실제 PromQL 엔진 promtool 로 검증되는 fixture) 의 `exp_samples` 를 읽어, 같은 값이
AMP 응답 → AmpSource 프레임 → 엔진 요약 → Runtime 페이로드까지 변형 없이 흐르는지
확인한다. 즉 "게이트가 맞다"는 것은 promtool 이, "그 값이 AI 입력까지 간다"는 것은
여기서 각각 증명한다.

시나리오: 한쪽 생존(양방향) / 양쪽 사망 / 평가시각 신선도 가면 금지 / raw opt-out 유지.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trigger import amp
from trigger.amp import AmpConfigError, AmpSeriesError, AmpSource
from trigger.service import Service
from trigger.store import Store
from test_trigger_service import Runtime

WS = "https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-12345678-1234-1234-1234-123456789012"
REGION = "ap-northeast-2"
IDENTITY = ("account_id", "region", "namespace", "job", "instance", "db_instance", "db_engine")
LABELS = {"account_id": "123456789012", "region": REGION, "namespace": "dbops",
          "job": "mysqld", "instance": "db1", "db_instance": "db1", "db_engine": "mysql"}
GATE_FIXTURE = Path(__file__).parent / "ha" / "ha_liveness_gate_tests.yaml"

SURVIVOR_VALUE = 10.0      # promtool: 죽은 레플리카 500 이 게이트되고 남는 생존값
DEAD_HIGH_VALUE = 500.0    # promtool: 게이트가 없을 때 올라오는 죽은 레플리카의 옛 값
OBSERVED_AT = 240.0        # promtool: 생존 레플리카의 원본 샘플 시각
FRAME_TS = 300.0


def fixture_expectations():
    """게이트 fixture 에서 (gated 생존값, ungated 죽은값, gated 소스시각) 을 읽는다."""
    text = GATE_FIXTURE.read_text(encoding="utf-8")
    values = [float(line.split("value:")[1].strip())
              for line in text.splitlines() if "value:" in line]
    stamps = [v for v in values if v in (120.0, 240.0)]
    return {"survivor": SURVIVOR_VALUE in values,
            "dead_high": DEAD_HIGH_VALUE in values,
            "observed_at": OBSERVED_AT in stamps}


def vector(value, labels=None, name="dbha:mysql_threads:max"):
    metric = dict(LABELS, __name__=name)
    metric.update(labels or {})
    return {"status": "success",
            "data": {"resultType": "vector",
                     "result": [{"metric": metric, "value": [FRAME_TS, str(value)]}]}}


def empty_vector():
    return {"status": "success", "data": {"resultType": "vector", "result": []}}


def matrix(points, labels=None, name="dbha:mysql_threads:max"):
    metric = dict(LABELS, __name__=name)
    metric.update(labels or {})
    return {"status": "success",
            "data": {"resultType": "matrix",
                     "result": [{"metric": metric,
                                 "values": [[t, str(v)] for t, v in points]}]}}


def empty_matrix():
    return {"status": "success", "data": {"resultType": "matrix", "result": []}}


class Response:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class Backend:
    """range(`selector[Ns]`) 와 instant 쿼리를 구분해 응답한다. 네트워크를 쓰지 않는다."""

    def __init__(self, value, observed_at, context=None):
        self.value, self.observed_at, self.context = value, observed_at, context
        self.queries = []

    def __call__(self, url, headers):
        from urllib.parse import parse_qs, urlsplit
        parts = urlsplit(url)
        if not parts.path.endswith("/api/v1/query"):
            raise AssertionError(f"unexpected AMP path: {parts.path}")
        params = parse_qs(parts.query)
        promql = params.get("query", [""])[0]
        self.queries.append(promql)
        if promql.endswith("]"):
            body = self.context if self.context is not None else empty_matrix()
        elif ":observed_at" in promql:
            body = empty_vector() if self.observed_at is None else vector(
                self.observed_at, name="dbha:mysql_threads:observed_at")
        else:
            body = empty_vector() if self.value is None else vector(self.value)
        return Response(body)


class FakeSession:
    def __init__(self, backend):
        self.amp = backend

    def get_credentials(self):
        from botocore.credentials import Credentials
        return Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/EXAMPLEKEY", "FwoSESSIONTOKEN")

    def request(self, method, url, headers, timeout):
        return self.amp(url, headers)


def ha_target(**over):
    target = {
        "server_id": "123456789012/ap-northeast-2/db1",
        "db_identifier": "db1",
        "ha_canonical": True,
        "context_selector": '{__name__=~"dbha:.*:max",instance="db1"}',
        "metrics": [{
            "id": "threads",
            "query": f'max by ({", ".join(IDENTITY)}) (dbha:mysql_threads:max{{instance="db1"}})',
            "timestamp_query": 'min by (account_id, region, instance) '
                               '(dbha:mysql_threads:observed_at{instance="db1"})',
            "max_age_seconds": 120,
            "comparison": "previous_sample",
            "rule": {"min": 1, "absolute": 400, "max": 400},
        }],
    }
    target.update(over)
    return target


class FixtureLinkTests(unittest.TestCase):
    """이 테스트가 쓰는 숫자가 promtool fixture 에서 온 값임을 고정한다."""

    def test_numbers_come_from_the_promtool_gate_fixture(self):
        self.assertTrue(GATE_FIXTURE.exists())
        found = fixture_expectations()
        self.assertTrue(found["survivor"], "생존값 10 이 fixture 에 없다")
        self.assertTrue(found["dead_high"], "죽은 레플리카 값 500 이 fixture 에 없다")
        self.assertTrue(found["observed_at"], "생존 소스시각 240 이 fixture 에 없다")


class CollectTests(unittest.TestCase):
    def source(self, backend):
        return AmpSource(WS, REGION, session=FakeSession(backend))

    def _frames(self, value, observed_at, context_points=((240.0, SURVIVOR_VALUE),)):
        backend = Backend(value, observed_at,
                          context=matrix(context_points) if context_points else empty_matrix())
        frames = self.source(backend).collect(ha_target(), 60.0, 600.0)
        return frames, backend

    def test_survivor_b_value_reaches_the_frame_with_source_time(self):
        frames, backend = self._frames(SURVIVOR_VALUE, OBSERVED_AT)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["values"]["threads"], SURVIVOR_VALUE)
        self.assertEqual(frames[0]["observed_at"]["threads"], OBSERVED_AT)
        # 프레임 시각(컨텍스트 샘플 시각)과 소스 시각이 분리되어 남는다.
        self.assertEqual(frames[0]["timestamp"], 240.0)
        self.assertTrue(any(":observed_at" in q for q in backend.queries))

    def test_other_survivor_direction_is_symmetric(self):
        # 반대 방향: 살아남은 쪽이 높은 값일 때도 같은 경로로 그대로 전달된다.
        frames, _ = self._frames(DEAD_HIGH_VALUE, OBSERVED_AT)
        self.assertEqual(frames[0]["values"]["threads"], DEAD_HIGH_VALUE)
        self.assertEqual(frames[0]["observed_at"]["threads"], OBSERVED_AT)

    def test_both_dead_is_no_value_not_zero(self):
        frames, _ = self._frames(None, None)
        self.assertEqual(len(frames), 1)
        self.assertIsNone(frames[0]["values"]["threads"])
        self.assertIsNone(frames[0]["observed_at"]["threads"])

    def test_both_dead_without_context_yields_no_frame_at_all(self):
        frames, _ = self._frames(None, None, context_points=None)
        self.assertEqual(frames, [])

    def test_stale_source_time_drops_the_value_and_keeps_the_time(self):
        # 소스 시각이 max_age_seconds(120) 보다 낡으면 값은 쓰지 않는다.
        frames, _ = self._frames(DEAD_HIGH_VALUE, 10.0, context_points=((240.0, SURVIVOR_VALUE),))
        self.assertIsNone(frames[0]["values"]["threads"])
        self.assertEqual(frames[0]["observed_at"]["threads"], 10.0)

    def test_replica_labelled_context_series_is_rejected_not_silently_merged(self):
        backend = Backend(SURVIVOR_VALUE, OBSERVED_AT,
                          context=matrix(((240.0, SURVIVOR_VALUE),), labels={"pod": "a"}))
        with self.assertRaises(AmpSeriesError):
            self.source(backend).collect(ha_target(), 60.0, 600.0)


class OptInTests(unittest.TestCase):
    """opt-in 이 아닌 대상의 의미는 바뀌지 않고, 켠 대상은 fail-closed 다."""

    def test_raw_queries_are_rejected_only_when_ha_is_enabled(self):
        raw = ha_target(metrics=[{
            "id": "threads",
            "query": 'sum(rate(mysql_threads{instance="db1"}[1m]))',
            "timestamp_query": 'min(timestamp(mysql_threads{instance="db1"}))',
            "max_age_seconds": 120, "rule": {"min": 1, "max": 400}}])
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(raw)
        legacy = dict(raw, ha_canonical=False)
        self.assertFalse(amp.ha_validate_target(legacy))   # 기존 의미 유지, 검증 생략

    def test_evaluation_time_cannot_masquerade_as_source_time(self):
        masked = ha_target(metrics=[{
            "id": "threads",
            "query": f'max by ({", ".join(IDENTITY)}) (dbha:mysql_threads:max{{instance="db1"}})',
            "timestamp_query": 'time()',
            "max_age_seconds": 120, "rule": {"min": 1, "max": 400}}])
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(masked)

    def test_bare_aggregation_dropping_identity_is_rejected(self):
        bare = ha_target(metrics=[{
            "id": "threads",
            "query": 'max(dbha:mysql_threads:max{instance="db1"})',
            "timestamp_query": 'min by (account_id, region, instance) '
                               '(dbha:mysql_threads:observed_at{instance="db1"})',
            "max_age_seconds": 120, "rule": {"min": 1, "max": 400}}])
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(bare)

    def test_raw_context_selector_is_rejected(self):
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(ha_target(context_selector='{instance="db1"}'))

    def test_selector_without_name_matcher_is_rejected_even_if_dbha_appears(self):
        # 라벨 *값* 에 dbha: 가 들어 있을 뿐 __name__ 제약이 없으면 원시 계열이 섞인다.
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(ha_target(
                context_selector='{job="dbha:collector",instance="db1"}'))

    def test_negative_name_matcher_is_rejected(self):
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(ha_target(
                context_selector='{__name__!~"dbha:.*",instance="db1"}'))

    def test_name_matcher_not_anchored_to_dbha_is_rejected(self):
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(ha_target(
                context_selector='{__name__=~".*dbha:.*:max",instance="db1"}'))

    def test_grouping_without_a_db_axis_is_rejected(self):
        # account/region 만 남기면 같은 계정·리전의 서로 다른 DB 가 한 값으로 접힌다.
        no_db_axis = ha_target(metrics=[{
            "id": "threads",
            "query": 'max by (account_id, region) (dbha:mysql_threads:max{instance="db1"})',
            "timestamp_query": 'min by (account_id, region, instance) '
                               '(dbha:mysql_threads:observed_at{instance="db1"})',
            "max_age_seconds": 120, "rule": {"min": 1, "max": 400}}])
        with self.assertRaises(AmpConfigError):
            amp.ha_validate_target(no_db_axis)

    def test_shipped_config_example_passes_validation(self):
        """config/ai-trigger-rules.yaml 의 주석 예시가 실제로 검증을 통과한다."""
        import yaml
        text = (Path(__file__).resolve().parents[1] / "config" / "ai-trigger-rules.yaml"
                ).read_text(encoding="utf-8")
        lines = text.splitlines()
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "# targets:")
        block = ["targets:"]
        for ln in lines[start + 1:]:
            if not ln.startswith("#   "):
                break             # 예시 블록은 2 칸 이상 들여쓴 주석만으로 이뤄진다
            body = ln[1:]
            if body.lstrip().startswith("#"):
                continue          # 예시 안의 설명 주석
            block.append(body)
        example = yaml.safe_load("\n".join(block))
        targets = example["targets"]
        self.assertTrue(targets)
        for target in targets:
            self.assertTrue(amp.ha_validate_target(target))
            for label in ("account_id", "region"):
                self.assertIn(label, target["context_selector"])


class RuntimePayloadTests(unittest.TestCase):
    """AmpSource 프레임이 엔진 요약을 거쳐 Runtime 페이로드까지 간다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.db")
        self.runtime = Runtime()
        self.now = 400.0
        self.target = ha_target()
        cfg = {"targets": [self.target], "max_workers": 1, "max_prompt_signals": 100,
               "ingestion_delay_seconds": 0, "backlog_seconds": 3000, "replay_seconds": 120}
        empty = {"timezone": "UTC", "servers": []}
        self.service = Service(cfg, empty, empty, self.store, None, self.runtime,
                               clock=lambda: self.now)

    def tearDown(self):
        self.runtime.release.set()
        self.service.close()
        self.store.close()
        self.tmp.cleanup()

    def _run(self, value, observed_at, context_points):
        backend = Backend(value, observed_at, context=matrix(context_points))
        self.service.source = AmpSource(WS, REGION, session=FakeSession(backend))
        self.service.tick()
        for future in list(self.service.running.values()):
            future.result(timeout=5)
        # [N-02] MAX 경보는 영속 대기열로 가고 drain 이 발송한다(서버 단위).
        self.service.drain_outbox(self.target["server_id"])
        return backend

    def test_survivor_high_value_reaches_the_runtime_max_notice(self):
        # 생존 레플리카가 높은 값(500 >= max 400)이면 Runtime 에 max 경보가 전달된다.
        self.now = 300.0
        self._run(DEAD_HIGH_VALUE, 240.0, ((240.0, DEAD_HIGH_VALUE),))
        kinds = [n["kind"] for n in self.runtime.notices]
        self.assertIn("max", kinds)
        notice = next(n for n in self.runtime.notices if n["kind"] == "max")
        self.assertEqual(notice["value"], DEAD_HIGH_VALUE)
        self.assertEqual(notice["server_id"], self.target["server_id"])

    def test_survivor_low_value_raises_no_max_notice(self):
        # 같은 경로에서 생존값이 낮으면(10) 경보가 없다 — 죽은 레플리카의 500 이
        # 끼어들 수 없다는 것이 게이트 fixture 로 증명된 전제다.
        self.now = 300.0
        self._run(SURVIVOR_VALUE, 240.0, ((240.0, SURVIVOR_VALUE),))
        self.assertEqual([n["kind"] for n in self.runtime.notices], [])
        self.assertEqual(self.runtime.calls, [])

    def test_both_dead_yields_judgability_gap_not_zero_and_no_llm(self):
        # 양쪽 사망: 값이 0 으로 대체되지 않고 '판정 불가' 로 드러난다. max 경보도,
        # LLM 호출도 없다.
        self.now = 300.0
        self._run(None, None, ((240.0, SURVIVOR_VALUE),))
        kinds = [n["kind"] for n in self.runtime.notices]
        self.assertEqual(kinds, ["judgability_gap"])
        self.assertEqual(self.runtime.calls, [])


if __name__ == "__main__":
    unittest.main()
