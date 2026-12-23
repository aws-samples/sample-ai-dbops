"""ElastiCache 식별자 입력계약 (오프라인, 드라이버/네트워크/AWS 없음).

manifest 선언이 실제 모듈의 거부 규칙보다 느슨하면, 레지스트리 사전검사를 통과한
잘못된 식별자가 도구까지 도달해 `_validate_id` 가 invalid_target 으로 되돌려준다.
도구가 막아주므로 조회 사고는 없지만, 거부 지점이 두 군데로 갈라져 호출자는 같은
오류를 서로 다른 형태(ArgumentError 예외 / invalid_target 반환)로 보게 된다.
여기서는 manifest 패턴을 모듈 리터럴과 동일하게 고정한다. 이는 기능 범위 축소가
아니라, 이미 도구가 거부하는 값을 레지스트리 단계에서 같은 기준으로 거부하도록
사전검사를 맞추는 것이다(허용 집합은 모듈 기준 그대로).

대상은 ElastiCache 모듈(tools.elasticache_diagnostic_tools)이 받는 식별자뿐이다.
같은 이름을 쓰는 tools.log_analysis_tools 계열은 별도 계약이므로 건드리지 않고,
여기서 그 분리를 함께 고정한다.

모듈 import 는 하지 않는다(boto3 없음). DynamoDbResourceNameRules 와 같은 방식으로
소스의 정규식 리터럴을 읽어 비교하고, 호출 경로는 import 를 수행하지 않는 importer
spy 로 확인한다.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from diagnostics import load_registry  # noqa: E402
from diagnostics.registry import ArgumentError  # noqa: E402

EC_MODULE = "tools.elasticache_diagnostic_tools"
LOG_MODULE = "tools.log_analysis_tools"
ID_PARAMS = ("cache_cluster_id", "replication_group_id")

# 모듈 리터럴이 허용하는 값(영문자 시작, 영숫자/하이픈, 1~50자).
ACCEPTED = ("a", "my-redis-01", "Prod", "r" + "e" * 49)
# 모듈 리터럴이 거부하는 값. 이전 선언(^[A-Za-z0-9][A-Za-z0-9._:-]{0,254}$)은
# 앞 네 개를 통과시켰다 — 그 간극이 이 수리의 대상이다.
REJECTED_BY_BOTH = ("", "bad id", "naïve", "x" * 256)
REJECTED_ONLY_BY_MODULE = ("0redis", "my.redis", "my_redis", "ns:redis", "c" * 51)


class _NoImportImporter:
    """import 를 실제로 수행하지 않고 요청만 기록하는 spy."""

    def __init__(self):
        self.requested = []

    def __call__(self, name):
        self.requested.append(name)
        raise ImportError("import deliberately not performed in this test")


def _module_id_pattern():
    source = (AGENT_ROOT / "tools" / "elasticache_diagnostic_tools.py").read_text(
        encoding="utf-8")
    match = re.search(r'_ID_PATTERN\s*=\s*re\.compile\(\s*r?"([^"]+)"', source)
    assert match, "_ID_PATTERN 리터럴을 소스에서 찾지 못했다"
    return match.group(1)


def _filler(spec, skip):
    """해당 식별자만 검사하도록 나머지 필수 인자를 규격에 맞는 값으로 채운다."""
    out = {}
    for param in spec.parameters:
        if param.name in skip or not param.required:
            continue
        if param.enum:
            out[param.name] = param.enum[0]
        elif param.type == "bool":
            out[param.name] = False
        elif param.type in ("int", "float"):
            base = param.minimum if param.minimum is not None else 1
            out[param.name] = int(base) if param.type == "int" else float(base)
        else:
            out[param.name] = "x"
    return out


class ElastiCacheIdDeclarationMatchesTheModule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()
        cls.manifest = json.loads(
            (AGENT_ROOT / "diagnostics" / "registry_manifest.json").read_text(encoding="utf-8"))
        cls.module_pattern = _module_id_pattern()

    def _raw_tools(self, module):
        out = []
        for engine in self.manifest["engines"].values():
            for tool in engine["tools"]:
                if tool.get("module") == module:
                    out.append(tool)
        return out

    def _ec_id_params(self):
        for tool in self._raw_tools(EC_MODULE):
            for param in tool.get("parameters", []):
                if param["name"] in ID_PARAMS:
                    yield tool, param

    def test_module_pattern_literal_is_the_documented_aws_rule(self):
        self.assertEqual(self.module_pattern, r"^[A-Za-z][A-Za-z0-9\-]{0,49}$")

    def test_every_elasticache_module_id_declares_the_module_pattern(self):
        checked = 0
        for tool, param in self._ec_id_params():
            checked += 1
            with self.subTest(tool=tool["name"], parameter=param["name"]):
                self.assertEqual(param["pattern"], self.module_pattern)
                self.assertEqual(param["max_length"], 50)
                self.assertEqual(param["type"], "str")
        self.assertEqual(checked, 3, "EC 모듈 식별자 선언 수가 바뀌었다")

    def test_log_analysis_ids_keep_their_own_contract(self):
        """같은 이름이라도 로그 도구는 별개 계약이다 — 전역 치환되지 않았음을 고정한다."""
        checked = 0
        for tool in self._raw_tools(LOG_MODULE):
            for param in tool.get("parameters", []):
                if param["name"] not in ID_PARAMS:
                    continue
                checked += 1
                with self.subTest(tool=tool["name"], parameter=param["name"]):
                    self.assertNotEqual(param["pattern"], self.module_pattern)
                    self.assertEqual(param["max_length"], 255)
        self.assertEqual(checked, 2, "로그 도구 식별자 선언 수가 바뀌었다")

    def test_resolve_dimensions_stays_undeclared_with_its_skip_record(self):
        """소스 기본값을 쓰는 파라미터는 선언하지 않는다(생성원 skipped 기록 유지)."""
        skipped = {entry["name"] for entry in self.manifest["skipped"]}
        self.assertIn(
            "tools.elasticache_diagnostic_tools.get_elasticache_cloudwatch_metrics"
            ".resolve_dimensions", skipped)
        spec = self.registry.spec("valkey_redis.get_elasticache_cloudwatch_metrics")
        self.assertNotIn("resolve_dimensions", [p.name for p in spec.parameters])


class ElastiCacheIdValidationAgreesWithTheModule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()
        cls.module_rx = re.compile(_module_id_pattern())
        cls.specs = [spec for spec in cls.registry.list_tools()
                     if spec.module == EC_MODULE
                     and any(p.name in ID_PARAMS for p in spec.parameters)]
        assert len(cls.specs) == 3, "EC 모듈 식별자 도구 수가 바뀌었다"

    def _args(self, spec, value):
        names = [p.name for p in spec.parameters if p.name in ID_PARAMS]
        args = {name: value for name in names}
        args.update(_filler(spec, skip=set(names)))
        return args

    def test_real_elasticache_ids_are_accepted(self):
        for spec in self.specs:
            for value in ACCEPTED:
                with self.subTest(tool=spec.name, value=value[:20]):
                    self.assertIsNotNone(self.module_rx.match(value))
                    self.registry.validate_arguments(spec.name, self._args(spec, value),
                                                     allow_opt_in=True)

    def test_values_the_module_rejects_are_rejected_by_the_registry(self):
        for value in REJECTED_BY_BOTH + REJECTED_ONLY_BY_MODULE:
            self.assertIsNone(self.module_rx.match(value), value[:20])
            for spec in self.specs:
                with self.subTest(tool=spec.name, value=value[:20]):
                    with self.assertRaises(ArgumentError):
                        self.registry.validate_arguments(spec.name, self._args(spec, value),
                                                         allow_opt_in=True)

    def test_registry_and_module_agree_on_every_probe(self):
        """두 판정이 일치한다 — 레지스트리가 모듈보다 느슨하지도 엄격하지도 않다."""
        for value in ACCEPTED + REJECTED_BY_BOTH + REJECTED_ONLY_BY_MODULE:
            module_ok = self.module_rx.match(value) is not None
            for spec in self.specs:
                try:
                    self.registry.validate_arguments(spec.name, self._args(spec, value),
                                                     allow_opt_in=True)
                    registry_ok = True
                except ArgumentError:
                    registry_ok = False
                with self.subTest(tool=spec.name, value=value[:20]):
                    self.assertEqual(registry_ok, module_ok)

    def test_region_wide_listing_still_works_by_omitting_the_id(self):
        """빈 문자열 센티넬은 생략으로 표현한다(registry.py:260 의 기존 규칙).

        명시적 "" 는 이전 선언에서도 거부됐으므로, 패턴 교체로 줄어든 기능은 없다.
        """
        spec = self.registry.spec("valkey_redis.list_elasticache_published_metrics")
        param = next(p for p in spec.parameters if p.name == "cache_cluster_id")
        self.assertFalse(param.required)
        self.assertEqual(param.default, "")
        self.assertEqual(self.registry.validate_arguments(spec.name, {}, allow_opt_in=True), {})
        with self.assertRaises(ArgumentError):
            self.registry.validate_arguments(spec.name, {"cache_cluster_id": ""},
                                             allow_opt_in=True)


class BadIdIsRejectedBeforeAnyImport(unittest.TestCase):
    """불량 식별자는 모듈 import 전에 거부된다(드라이버 없이도 성립)."""

    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()

    def _specs(self):
        return [spec for spec in self.registry.list_tools()
                if spec.module == EC_MODULE and any(p.name in ID_PARAMS for p in spec.parameters)]

    def test_invalid_id_does_not_reach_the_importer(self):
        for spec in self._specs():
            names = [p.name for p in spec.parameters if p.name in ID_PARAMS]
            for value in ("0redis", "my.redis", "c" * 51):
                spy = _NoImportImporter()
                args = {name: value for name in names}
                args.update(_filler(spec, skip=set(names)))
                with self.subTest(tool=spec.name, value=value[:20]):
                    with self.assertRaises(ArgumentError):
                        self.registry.call(spec.name, args, allow_opt_in=True, importer=spy)
                    self.assertEqual(spy.requested, [])

    def test_valid_id_reaches_the_importer_with_validated_arguments(self):
        for spec in self._specs():
            names = [p.name for p in spec.parameters if p.name in ID_PARAMS]
            spy = _NoImportImporter()
            args = {name: "my-redis-01" for name in names}
            args.update(_filler(spec, skip=set(names)))
            with self.subTest(tool=spec.name):
                with self.assertRaises(ImportError):
                    self.registry.call(spec.name, args, allow_opt_in=True, importer=spy)
                self.assertEqual(spy.requested, [EC_MODULE])

    def test_validated_arguments_are_passed_through_unchanged(self):
        calls = []

        def importer(name):
            calls.append(name)

            def get_elasticache_node_metrics(**kwargs):
                calls.append(kwargs)
                return {"status": "ok"}

            module = type(sys)("fake_" + name.replace(".", "_"))
            module.get_elasticache_node_metrics = get_elasticache_node_metrics
            return module

        out = self.registry.call("valkey_redis.get_elasticache_node_metrics",
                                 {"replication_group_id": "my-redis-01", "period_minutes": 5},
                                 allow_opt_in=True, importer=importer)
        self.assertEqual(out, {"status": "ok"})
        self.assertEqual(calls, [EC_MODULE,
                                 {"replication_group_id": "my-redis-01", "period_minutes": 5}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
