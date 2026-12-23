"""Oracle 진단 도구: 클라이언트 시간제한과 단독 로드 계약 (2026-11-05 재개 수리 전용).

AWS 를 호출하지 않는다 — boto3.client 자체를 기록용 가짜로 치환하므로 네트워크/자격증명
경로가 전혀 열리지 않는다. strands 는 런타임 전용이라 더미로 주입한다.

검증 대상(이번 수리의 계약):
  - 모든 boto3 클라이언트 getter 가 botocore Config 를 넘긴다 = connect/read 시간제한과
    재시도 상한이 명시된다. 시간제한 없는 호출은 '응답 없음' 을 무한 대기로 바꿔
    진단 자체를 멈추게 하므로, 새 getter 가 추가돼도 누락되면 실패하도록 이름으로 발견한다.
  - 시간제한/재시도 상수가 유한한 양수이고 서로 모순되지 않는다.
  - tools 패키지가 선점(스텁)된 단독 로드에서도 모듈이 import 되고, tools/__init__ 전체
    초기화를 유발하지 않는다. 과거 fallback 은 except 안에서도 tools. 경유로 재시도해
    같은 오염에 다시 걸려 수집오류가 났다.
실행: python -m pytest tests/test_oracle_client_timeout_and_standalone_load.py   (ai-agent 디렉터리에서)
"""

import importlib.util
import os
import re
import sys
import types
import unittest

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_AI_AGENT = os.path.dirname(_HERE)
_TOOLS = os.path.join(_AI_AGENT, "tools")
_ORACLE_PATH = os.path.join(_TOOLS, "oracle_diagnostic_tools.py")

if "strands" not in sys.modules:
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("oracle_tools_timeout", _ORACLE_PATH)
ora = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ora)

_CLIENT_GETTER = re.compile(r"_get_[a-z0-9]+_client")


def _client_getters():
    names = sorted(n for n in dir(ora) if _CLIENT_GETTER.fullmatch(n))
    assert names, "클라이언트 getter 를 하나도 못 찾았다 — 이름 규칙이 바뀌었는지 확인"
    return names


class _Recorder:
    """boto3 모듈 대역 — client 생성 인자만 기록하고 세션/엔드포인트를 만들지 않는다."""

    def __init__(self):
        self.calls = []

    def client(self, service_name, **kwargs):
        self.calls.append((service_name, kwargs))
        return object()


class _BotoPatch(unittest.TestCase):
    def record(self):
        recorder = _Recorder()
        original = ora.boto3
        ora.boto3 = recorder
        self.addCleanup(setattr, ora, "boto3", original)
        return recorder


class TestClientTimeoutContract(_BotoPatch):
    def test_every_client_getter_passes_explicit_timeouts_and_retries(self):
        recorder = self.record()
        for name in _client_getters():
            getattr(ora, name)()
        self.assertEqual(len(recorder.calls), len(_client_getters()))
        for service, kwargs in recorder.calls:
            config = kwargs.get("config")
            self.assertIsNotNone(
                config, f"{service} 클라이언트에 config 가 없다 = 무제한 대기")
            self.assertEqual(config.connect_timeout, ora.CONNECT_TIMEOUT_SECONDS, service)
            self.assertEqual(config.read_timeout, ora.READ_TIMEOUT_SECONDS, service)
            self.assertEqual(
                config.retries,
                {"max_attempts": ora.MAX_RETRY_ATTEMPTS, "mode": "standard"},
                service)

    def test_expected_services_are_covered(self):
        recorder = self.record()
        for name in _client_getters():
            getattr(ora, name)()
        services = {service for service, _kwargs in recorder.calls}
        for expected in ("pi", "cloudwatch", "rds", "odb", "logs"):
            self.assertIn(expected, services, f"{expected} getter 가 사라졌다")

    def test_region_is_explicit_and_from_environment(self):
        recorder = self.record()
        original = os.environ.get("AWS_REGION")
        os.environ["AWS_REGION"] = "eu-west-1"
        self.addCleanup(
            lambda: os.environ.__setitem__("AWS_REGION", original)
            if original is not None else os.environ.pop("AWS_REGION", None))
        for name in _client_getters():
            getattr(ora, name)()
        for service, kwargs in recorder.calls:
            self.assertEqual(kwargs.get("region_name"), "eu-west-1", service)

    def test_timeout_constants_are_finite_positive_and_ordered(self):
        for name in ("CONNECT_TIMEOUT_SECONDS", "READ_TIMEOUT_SECONDS",
                     "MAX_RETRY_ATTEMPTS"):
            value = getattr(ora, name)
            self.assertIsInstance(value, int, name)
            self.assertFalse(isinstance(value, bool), name)
            self.assertGreater(value, 0, name)
        self.assertLessEqual(ora.CONNECT_TIMEOUT_SECONDS, ora.READ_TIMEOUT_SECONDS)
        self.assertLessEqual(ora.MAX_RETRY_ATTEMPTS, 5,
                             "재시도 상한이 크면 스로틀 상황에서 부하를 키운다")

    def test_client_config_is_a_fresh_object_per_call(self):
        first, second = ora._client_config(), ora._client_config()
        self.assertIsNot(first, second,
                         "공유 Config 를 돌려주면 호출자 변조가 전역에 번진다")


class TestStandaloneLoad(unittest.TestCase):
    """tools 패키지 경유 없이도 로드되는지 — 수집오류 후보의 회귀 가드."""

    def _preempt_tools_package(self):
        """tools 선점 상황을 결정적으로 만들고 끝나면 원래 sys.modules 로 되돌린다.

        이미 적재된 tools.* 항목이 남아 있으면 `from tools.X import` 가 부모 검증 없이
        성공해 fallback 경로를 전혀 밟지 않는다 — 그래서 먼저 비운다.
        """
        saved = dict(sys.modules)

        def restore():
            for key in set(sys.modules) - set(saved):
                del sys.modules[key]
            sys.modules.update(saved)

        self.addCleanup(restore)
        for key in [k for k in sys.modules
                    if k == "tools" or k.startswith("tools.")]:
            del sys.modules[key]
        stub = types.ModuleType("tools")
        stub.__path__ = []
        sys.modules["tools"] = stub
        return stub

    def _load(self, name):
        spec = importlib.util.spec_from_file_location(name, _ORACLE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_loads_when_tools_package_is_preempted_by_a_stub(self):
        stub = self._preempt_tools_package()
        module = self._load("oracle_tools_stubbed")
        for helper in ("bounded_identifier", "fetch_pi_pages", "finite",
                       "normalize_datapoints", "validate_window"):
            self.assertTrue(callable(getattr(module, helper)), helper)
        self.assertIs(sys.modules["tools"], stub,
                      "스텁이 교체됐다 = 전역 tools 초기화가 일어났다")

    def test_standalone_load_does_not_initialize_the_tools_package(self):
        self._preempt_tools_package()
        before = set(sys.modules)
        self._load("oracle_tools_nopkg")
        added = sorted(n for n in set(sys.modules) - before
                       if n.startswith(("tools.", "security.", "psycopg2", "pymysql")))
        self.assertEqual(added, [],
                         f"단독 로드가 전역 초기화를 끌어왔다: {added}")

    def test_imported_helpers_are_the_real_ones_not_stubs(self):
        self.assertEqual(ora.validate_window(30, 300), None)
        with self.assertRaises(ValueError):
            ora.validate_window(0, 300)
        self.assertIsNone(ora.finite(float("nan")))
        self.assertEqual(ora.finite(1.5), 1.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
