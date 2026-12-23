"""진단 레지스트리 공용 계약 테스트 (오프라인, 드라이버/네트워크/DB 없음).

검증 범위
  - 체크인 manifest 가 유효하고 6개 엔진(+공통)을 모두 포함한다.
  - manifest 항목이 소스에 실제로 존재한다(AST 검사, import 없음).
  - tools 패키지와 diagnostics 레지스트리가 엔진 드라이버를 import 하지 않는다(격리).
  - 레거시 공개 이름(tools.__all__)이 보존된다.
  - 인자 검증이 fail-closed 이고, 비용 큰 경로는 명시적 opt-in 없이는 거부된다.
  - 변경/액션/EXPLAIN ANALYZE 계열은 manifest 에 들어와도 로드 자체가 거부된다.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import os
import re
import sys
import types
import unittest
from pathlib import Path

AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from diagnostics import load_registry  # noqa: E402
from diagnostics.registry import (  # noqa: E402
    ArgumentError,
    ManifestError,
    OptInRequired,
    Registry,
    ToolNotRegistered,
)

REQUIRED_ENGINES = {"mysql", "postgresql", "sqlserver", "oracle", "valkey_redis", "dynamodb"}
DRIVER_MODULES = ("psycopg2", "pymysql", "boto3", "strands", "numpy", "requests", "redis",
                  "oracledb", "pyodbc", "structlog", "yaml")


class _ImportBlocker:
    """지정한 top-level 패키지의 import 를 차단하고 요청 내역을 기록한다."""

    def __init__(self, blocked):
        self.blocked = set(blocked)
        self.requested = []

    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split(".")[0]
        if root in self.blocked:
            self.requested.append(fullname)
            raise ImportError(f"blocked for isolation test: {fullname}")
        return None


class _RecordingImporter:
    def __init__(self):
        self.requested = []

    def __call__(self, name):
        self.requested.append(name)
        raise ImportError("import deliberately not performed in this test")


def _stub_manifest(**tool_overrides):
    tool = {
        "name": "mysql.get_stub_metrics",
        "module": "tools.registry_stub_module",
        "function": "get_stub_metrics",
        "description": "테스트 전용 stub",
        "collection_mode": "on_demand",
        "read_only": True,
        "tool_decorated": True,
        "source": "ai-agent/tools/registry_stub_module.py",
        "parameters": [
            {"name": "limit", "type": "int", "required": False, "default": 10, "min": 1, "max": 50},
            {"name": "table_name", "type": "str", "required": True,
             "pattern": r"^[A-Za-z0-9_]{1,64}$", "max_length": 64},
            {"name": "sort_by", "type": "enum", "required": False, "default": "calls",
             "enum": ["calls", "latency"]},
            {"name": "include_engine_details", "type": "bool", "required": False,
             "default": False, "opt_in": True},
        ],
    }
    tool.update(tool_overrides)
    return {
        "schema_version": 1,
        "repo": "TEST",
        "required_config": [],
        "engines": {"mysql": {"description": "stub", "tools": [tool]}},
    }


class ManifestContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()

    def test_six_engines_registered(self):
        self.assertTrue(REQUIRED_ENGINES.issubset(set(self.registry.engines())),
                        f"missing engines: {REQUIRED_ENGINES - set(self.registry.engines())}")
        for engine in sorted(REQUIRED_ENGINES):
            with self.subTest(engine=engine):
                self.assertGreater(len(self.registry.tool_names(engine)), 0)

    def test_every_tool_is_read_only_and_source_backed(self):
        for spec in self.registry.list_tools():
            with self.subTest(tool=spec.name):
                self.assertTrue(spec.read_only)
                self.assertTrue(spec.module.startswith("tools."))
                self.assertTrue((AGENT_ROOT / spec.module.replace(".", "/")).with_suffix(".py").is_file())
                self.assertIn(spec.collection_mode, ("default", "on_demand", "opt_in"))
                self.assertIn(spec.credential, ("none", "readonly"))

    def test_no_action_or_explain_analyze_tool_registered(self):
        names = set(self.registry.tool_names())
        functions = {spec.function for spec in self.registry.list_tools()}
        modules = {spec.module for spec in self.registry.list_tools()}
        for forbidden in ("explain_analyze_query", "explain_query", "kill_session",
                          "kill_blocking_query", "create_index", "create_index_online",
                          "run_vacuum", "run_analyze", "reindex_concurrently", "optimize_table",
                          "analyze_table", "request_approval", "bind_investigation_target"):
            self.assertNotIn(forbidden, functions, f"{forbidden} must not be registered")
        self.assertNotIn("tools.db_action_tools", modules)
        self.assertNotIn("tools.mysql_action_tools", modules)
        self.assertNotIn("tools.approval", modules)
        self.assertEqual(len(names), len(self.registry.list_tools()), "tool names must be unique")

    def test_source_verification_passes(self):
        report = self.registry.verify_sources(AGENT_ROOT.parent)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["ok"])
        self.assertGreater(report["checked_tools"], 0)
        self.assertIn("휴리스틱", report["heuristic_only"])

    def test_manifest_file_is_checked_in_and_deterministic_json(self):
        path = AGENT_ROOT / "diagnostics" / "registry_manifest.json"
        self.assertTrue(path.is_file())
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(json.dumps(data, ensure_ascii=False, indent=2) + "\n", raw,
                         "manifest must stay canonically formatted (sync script output)")

    def test_catalog_is_json_serializable(self):
        payload = json.dumps(self.registry.catalog(), ensure_ascii=False)
        self.assertIn("\"engines\"", payload)


class DriverIsolation(unittest.TestCase):
    def _reload_isolated(self, blocked):
        blocker = _ImportBlocker(blocked)
        saved = {name: sys.modules.pop(name) for name in list(sys.modules)
                 if name == "tools" or name.startswith("tools.")
                 or name == "diagnostics" or name.startswith("diagnostics.")
                 or name.split(".")[0] in blocked}
        sys.meta_path.insert(0, blocker)
        try:
            tools = importlib.import_module("tools")
            diagnostics = importlib.import_module("diagnostics")
            registry = diagnostics.load_registry()
            names = registry.tool_names()
            report = registry.verify_sources(AGENT_ROOT.parent)
            loaded = [m for m in sys.modules if m.split(".")[0] in blocked]
            return tools, registry, names, report, loaded, blocker
        finally:
            sys.meta_path.remove(blocker)
            for name in list(sys.modules):
                if name == "tools" or name.startswith("tools.") or name == "diagnostics" \
                        or name.startswith("diagnostics."):
                    del sys.modules[name]
            sys.modules.update(saved)

    def test_tools_and_registry_import_without_any_driver(self):
        tools, registry, names, report, loaded, _ = self._reload_isolated(DRIVER_MODULES)
        self.assertEqual(loaded, [], f"drivers were imported: {loaded}")
        self.assertGreater(len(names), 0)
        self.assertTrue(report["ok"], report["errors"][:3])
        self.assertTrue(hasattr(tools, "__all__"))

    def test_legacy_public_names_are_preserved(self):
        tools, _registry, _names, _report, _loaded, _ = self._reload_isolated(DRIVER_MODULES)
        lazy = getattr(tools, "_LAZY_EXPORTS")
        self.assertTrue(set(tools.__all__).issubset(set(lazy)),
                        "every legacy __all__ name must stay resolvable")
        for legacy in ("get_locks", "get_pg_stat_activity", "capture_baseline",
                       "check_approval_status", "kill_session"):
            self.assertIn(legacy, lazy, f"legacy export {legacy} disappeared")
        self.assertEqual(len(set(tools.__all__)), len(tools.__all__), "__all__ has duplicates")

    def test_unknown_attribute_still_fails_closed(self):
        tools, _r, _n, _rep, _l, _b = self._reload_isolated(DRIVER_MODULES)
        with self.assertRaises(AttributeError):
            getattr(tools, "definitely_not_a_tool")

    def test_resolve_touches_only_the_declared_module(self):
        registry = load_registry()
        importer = _RecordingImporter()
        spec = registry.spec("mysql.get_locking_details")
        with self.assertRaises(ImportError):
            registry.resolve(spec.name, importer=importer)
        self.assertEqual(importer.requested, [spec.module])

    def test_validation_failure_happens_before_any_import(self):
        registry = load_registry()
        importer = _RecordingImporter()
        with self.assertRaises(ArgumentError):
            registry.call("mysql.get_largest_tables", {"limit": "many"}, importer=importer)
        self.assertEqual(importer.requested, [])


def _placeholder_value(param):
    """필수 인자 자리를 메우는 최소 유효값. opt-in 거부만 확인하기 위한 값이다."""
    if param.enum:
        return param.enum[0]
    if param.type == "bool":
        return False
    if param.type in ("int", "float"):
        base = param.minimum if param.minimum is not None else 1
        return int(base) if param.type == "int" else float(base)
    for candidate in ("x", "test", "db-1", "mysql", "public", "evidence.jsonl"):
        if param.pattern is None or re.match(param.pattern, candidate):
            return candidate
    raise AssertionError(f"{param.name}: 유효한 placeholder 문자열을 만들 수 없다")


class ArgumentFailClosed(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(_stub_manifest(), agent_root=AGENT_ROOT)
        self.name = "mysql.get_stub_metrics"

    def test_unknown_argument_rejected(self):
        with self.assertRaises(ArgumentError):
            self.registry.validate_arguments(self.name, {"table_name": "t", "evil": 1})

    def test_missing_required_argument_rejected(self):
        with self.assertRaises(ArgumentError):
            self.registry.validate_arguments(self.name, {"limit": 5})

    def test_type_and_range_and_pattern_enforced(self):
        bad_cases = [
            {"table_name": "t", "limit": "5"},
            {"table_name": "t", "limit": True},
            {"table_name": "t", "limit": 0},
            {"table_name": "t", "limit": 999},
            {"table_name": "bad table"},
            {"table_name": "x" * 65},
            {"table_name": "t", "sort_by": "rows"},
            {"table_name": None},
            {"table_name": "t\x00"},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(ArgumentError):
                    self.registry.validate_arguments(self.name, case)

    def test_valid_arguments_pass_through(self):
        validated = self.registry.validate_arguments(self.name, {"table_name": "orders", "limit": 20})
        self.assertEqual(validated, {"table_name": "orders", "limit": 20})

    def test_unregistered_tool_name_rejected(self):
        for name in ("mysql.kill_session", "tools.db_action_tools.kill_session", "", None, 1):
            with self.subTest(name=name):
                with self.assertRaises(ToolNotRegistered):
                    self.registry.describe(name)

    def test_opt_in_parameter_requires_explicit_flag(self):
        with self.assertRaises(OptInRequired):
            self.registry.validate_arguments(self.name, {"table_name": "t", "include_engine_details": True})
        allowed = self.registry.validate_arguments(
            self.name, {"table_name": "t", "include_engine_details": True}, allow_opt_in=True)
        self.assertTrue(allowed["include_engine_details"])
        off = self.registry.validate_arguments(self.name, {"table_name": "t", "include_engine_details": False})
        self.assertFalse(off["include_engine_details"])

    def test_opt_in_collection_mode_requires_flag(self):
        registry = Registry(_stub_manifest(collection_mode="opt_in"), agent_root=AGENT_ROOT)
        with self.assertRaises(OptInRequired):
            registry.validate_arguments(self.name, {"table_name": "t"})
        self.assertEqual(
            registry.validate_arguments(self.name, {"table_name": "t"}, allow_opt_in=True),
            {"table_name": "t"},
        )

    def test_real_opt_in_tools_are_declared(self):
        real = load_registry()
        opt_in_tools = {spec.name: spec.opt_in_parameters for spec in real.list_tools()
                        if spec.opt_in_parameters}
        self.assertTrue(opt_in_tools, "비용 큰 선택 경로가 하나도 표시되지 않았다")
        for name, params in opt_in_tools.items():
            spec = real.spec(name)
            required = {p.name: _placeholder_value(p) for p in spec.parameters
                        if p.required and p.name not in params}
            with self.subTest(tool=name):
                for param in params:
                    with self.assertRaises(OptInRequired):
                        real.validate_arguments(name, dict(required, **{param: True}))


class UnsafeManifestRejected(unittest.TestCase):
    def _assert_rejected(self, **overrides):
        with self.assertRaises(ManifestError):
            Registry(_stub_manifest(**overrides), agent_root=AGENT_ROOT)

    def test_action_module_rejected(self):
        self._assert_rejected(module="tools.db_action_tools", function="get_stub_metrics")

    def test_mutation_function_names_rejected(self):
        for name in ("kill_session", "create_index", "run_vacuum", "explain_analyze_query",
                     "set_parameter", "get_locks_and_kill", "bind_target"):
            with self.subTest(function=name):
                self._assert_rejected(name=f"mysql.{name}", function=name)

    def test_non_tools_module_rejected(self):
        self._assert_rejected(module="os", function="get_stub_metrics")
        self._assert_rejected(module="security.action_guard", function="get_stub_metrics")

    def test_read_only_must_be_true(self):
        for value in (False, "true", 1, None):
            with self.subTest(value=value):
                self._assert_rejected(read_only=value)

    def test_unknown_keys_and_bad_parameters_rejected(self):
        with self.assertRaises(ManifestError):
            Registry(_stub_manifest(unexpected_key=1), agent_root=AGENT_ROOT)
        with self.assertRaises(ManifestError):
            Registry(_stub_manifest(parameters=[{"name": "limit", "type": "object"}]), agent_root=AGENT_ROOT)
        with self.assertRaises(ManifestError):
            Registry(_stub_manifest(parameters=[{"name": "limit", "type": "enum", "enum": []}]),
                     agent_root=AGENT_ROOT)
        with self.assertRaises(ManifestError):
            Registry(_stub_manifest(source="ai-agent/tools/stub.txt"), agent_root=AGENT_ROOT)


class StubbedCallPath(unittest.TestCase):
    """실제 호출 경로(call)를 stub 모듈로 끝까지 검증한다. DB/AWS 접근 없음."""

    def setUp(self):
        self.calls = []

        def get_stub_metrics(table_name, limit=10, sort_by="calls", include_engine_details=False):
            self.calls.append({"table_name": table_name, "limit": limit, "sort_by": sort_by,
                               "include_engine_details": include_engine_details})
            return {"status": "OK", "rows": [], "table_name": table_name, "limit": limit}

        module = types.ModuleType("tools.registry_stub_module")
        module.get_stub_metrics = get_stub_metrics
        self.module = module
        self.registry = Registry(_stub_manifest(), agent_root=AGENT_ROOT)
        self.importer = lambda name: module if name == "tools.registry_stub_module" else None

    def test_call_passes_validated_arguments_only(self):
        result = self.registry.call("mysql.get_stub_metrics", {"table_name": "orders"},
                                    importer=self.importer)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(self.calls, [{"table_name": "orders", "limit": 10, "sort_by": "calls",
                                       "include_engine_details": False}])

    def test_call_omits_absent_optional_arguments(self):
        self.registry.call("mysql.get_stub_metrics", {"table_name": "orders", "limit": 30},
                           importer=self.importer)
        self.assertEqual(self.calls[0]["limit"], 30)

    def test_call_rejects_opt_in_without_flag_and_allows_with_flag(self):
        with self.assertRaises(OptInRequired):
            self.registry.call("mysql.get_stub_metrics",
                               {"table_name": "t", "include_engine_details": True},
                               importer=self.importer)
        self.assertEqual(self.calls, [])
        self.registry.call("mysql.get_stub_metrics",
                           {"table_name": "t", "include_engine_details": True},
                           allow_opt_in=True, importer=self.importer)
        self.assertTrue(self.calls[0]["include_engine_details"])

    def test_resolve_unwraps_tool_decorated_object(self):
        inner = self.module.get_stub_metrics

        class FakeDecoratedTool:
            def __init__(self, target):
                self.__wrapped__ = target

        self.module.get_stub_metrics = FakeDecoratedTool(inner)
        try:
            func = self.registry.resolve("mysql.get_stub_metrics", importer=self.importer)
            self.assertIs(func, inner)
        finally:
            self.module.get_stub_metrics = inner

    def test_missing_function_in_module_fails_closed(self):
        del self.module.get_stub_metrics
        with self.assertRaises(Exception):
            self.registry.resolve("mysql.get_stub_metrics", importer=self.importer)


class RealModuleStubInvocation(unittest.TestCase):
    """실제 소스 모듈을 지연 import 하여 레지스트리로 **호출까지** 수행한다.

    외부 SDK 는 stub 으로 대체하므로 네트워크/AWS/DB 접근이 없다. 이 테스트는
    "소스에 함수가 있다"가 아니라 "레지스트리 경로로 실제 함수가 실행된다"를 확인한다.
    """

    ENGINE_TOOL = "valkey_redis.list_elasticache_clusters"

    def setUp(self):
        self.calls = []

        class _Paginator:
            def __init__(self, outer):
                self.outer = outer

            def paginate(self, **kwargs):
                self.outer.calls.append(("paginate", kwargs))
                return [{
                    "ReplicationGroups": [{
                        "ReplicationGroupId": "stub-rg",
                        "Status": "available",
                        "Description": "stub",
                        "Engine": "valkey",
                        "CacheNodeType": "cache.t4g.small",
                        "NodeGroups": [{"NodeGroupMembers": [{"CacheClusterId": "stub-001"}],
                                        "PrimaryEndpoint": {"Address": "stub.local"}}],
                    }]
                }]

        class _Client:
            def __init__(self, outer):
                self.outer = outer

            def get_paginator(self, name):
                self.outer.calls.append(("get_paginator", name))
                return _Paginator(self.outer)

        outer = self

        boto3_stub = types.ModuleType("boto3")
        boto3_stub.client = lambda service, **kwargs: _Client(outer)
        strands_stub = types.ModuleType("strands")
        strands_stub.tool = lambda f=None, **kw: (f if f else (lambda g: g))

        self._saved = {}
        for name, stub in (("boto3", boto3_stub), ("strands", strands_stub)):
            self._saved[name] = sys.modules.get(name)
            sys.modules[name] = stub
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            self._saved.setdefault(name, sys.modules[name])
            del sys.modules[name]
        # 이 격리 검증은 "이 호출이 PG 드라이버를 끌어오는가"이므로, 앞선 픽스처가
        # psycopg2 를 이미 올려 두었는지와 무관해야 한다. 직접 내려 두고 tearDown 에서
        # 같은 객체를 되돌린다(psycopg2 는 되돌리지 않아도 재import 가능하지만,
        # 불필요한 재초기화를 피하려고 객체를 보존한다).
        self._pg_saved = {name: module for name, module in sys.modules.items()
                          if name == "psycopg2" or name.startswith("psycopg2.")}
        for name in sorted(self._pg_saved, key=len, reverse=True):
            sys.modules.pop(name, None)

    def tearDown(self):
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for name in [m for m in list(sys.modules)
                     if m == "psycopg2" or m.startswith("psycopg2.")]:
            sys.modules.pop(name, None)
        sys.modules.update(self._pg_saved)

    def test_registry_executes_real_tool_with_stubbed_sdk(self):
        registry = load_registry()
        result = registry.call(self.ENGINE_TOOL)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["clusters"][0]["replication_group_id"], "stub-rg")
        self.assertIn(("get_paginator", "describe_replication_groups"), self.calls)
        self.assertNotIn("psycopg2", sys.modules, "ElastiCache 호출이 PostgreSQL 드라이버를 끌어오면 격리 실패")

    def test_registry_rejects_bad_arguments_on_real_tool(self):
        registry = load_registry()
        with self.assertRaises(ArgumentError):
            registry.call("valkey_redis.get_elasticache_cloudwatch_metrics",
                          {"cache_cluster_id": "ok", "period_minutes": 99999})
        with self.assertRaises(ArgumentError):
            registry.call("valkey_redis.get_elasticache_cloudwatch_metrics",
                          {"cache_cluster_id": "bad id with spaces"})
        self.assertEqual(self.calls, [], "검증 실패 시 SDK 호출이 일어나면 안 된다")


class McpGatewayParity(unittest.TestCase):
    """MCP Gateway 선언이 체크인된 manifest 와 1:1 인지 본다(배포 여부와 무관)."""

    @classmethod
    def setUpClass(cls):
        try:
            import yaml
        except ImportError:  # pragma: no cover - 런타임 이미지에는 PyYAML 이 있다
            raise unittest.SkipTest("PyYAML 없음")
        path = AGENT_ROOT / "mcp-gateway" / "mcp_gateway_config.yaml"
        if not path.is_file():
            raise unittest.SkipTest("mcp_gateway_config.yaml 없음")
        cls.gateway = yaml.safe_load(path.read_text(encoding="utf-8"))["gateway"]
        cls.entries = [entry for section in cls.gateway["tools"].values() for entry in section]
        cls.registry = load_registry()

    def test_every_registered_tool_is_declared(self):
        declared = {entry["name"] for entry in self.entries}
        missing = sorted({spec.function for spec in self.registry.list_tools()} - declared)
        self.assertEqual(missing, [], "manifest 에 있으나 게이트웨이 선언에 없는 도구")

    def test_no_declaration_without_a_registered_source(self):
        registered = {spec.function for spec in self.registry.list_tools()}
        extra = sorted({entry["name"] for entry in self.entries} - registered)
        self.assertEqual(extra, [], "게이트웨이에만 있는 선언(소스/등록 근거 없음)")

    def test_declarations_are_read_only_and_unique(self):
        names = [entry["name"] for entry in self.entries]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(entry.get("read_only") is True for entry in self.entries))
        self.assertIs(self.gateway["security"]["expose_action_tools"], False)

    def test_bound_target_and_opt_in_flags_match_the_manifest(self):
        by_name = {entry["name"]: entry for entry in self.entries}
        for spec in self.registry.list_tools():
            entry = by_name[spec.function]
            with self.subTest(tool=spec.name):
                self.assertEqual(bool(entry.get("requires_bound_target")),
                                 bool(spec.requires_bound_target))
                self.assertEqual(set(entry.get("opt_in_parameters") or ()),
                                 set(spec.opt_in_parameters))


class _StubAny:
    """어떤 속성 접근/호출도 받아 주는 stub. import 가능성만 확인할 때 쓴다."""

    def __init__(self, label):
        self._label = label

    def __getattr__(self, name):
        return _StubAny(f"{self._label}.{name}")

    def __call__(self, *args, **kwargs):
        return _StubAny(f"{self._label}()")


class _StubFinder:
    """설치되지 않은 외부 패키지만 stub 으로 공급한다(설치본은 건드리지 않는다)."""

    def __init__(self, roots):
        self.roots = tuple(roots)
        self.created = []

    def find_module(self, fullname, path=None):  # pragma: no cover - 구 API 호환
        return None

    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split(".")[0]
        if root not in self.roots:
            return None
        return importlib.util.spec_from_loader(fullname, _StubLoader(self))


class _StubLoader:
    def __init__(self, finder):
        self.finder = finder

    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__path__ = []
        module.__getattr__ = lambda attribute, _name=spec.name: _StubAny(f"{_name}.{attribute}")
        if spec.name == "strands":
            module.tool = lambda f=None, **kw: (f if f else (lambda g: g))
        self.finder.created.append(spec.name)
        return module

    def exec_module(self, module):
        return None


def _is_real_loaded_module(module):
    """True when `module` is a genuinely imported module, not a test stub.

    A stub created by `_StubFinder` / `types.ModuleType` has no loader and no
    origin on disk.
    """
    spec = getattr(module, "__spec__", None)
    return bool(spec is not None and spec.loader is not None and spec.origin)


def _real_root_names(names):
    """Names belonging to a root whose top module is a genuinely imported one."""
    real_roots = set()
    for name in names:
        root = name.split(".")[0]
        if root in real_roots:
            continue
        if _is_real_loaded_module(sys.modules.get(root)):
            real_roots.add(root)
    return {name for name in names if name.split(".")[0] in real_roots}


def _unload_isolated_modules(names, keep_roots=("tools",)):
    """Drop test-owned modules from sys.modules; report the ones left in place.

    Stubs and the product modules under isolation (`keep_roots`, pure Python and
    safely re-importable) are always dropped, so the "no driver was imported"
    checks keep their detection power.

    A genuinely imported driver is left loaded, root and submodules together.
    Removing one is not reversible in this process: a single-phase-init C
    extension underneath it (numpy -> numpy._core._multiarray_umath) refuses to
    initialise twice and every later import of the root dies with "cannot load
    module more than once per process". An earlier revision popped every driver
    name unconditionally, which is what produced the 4 numpy errors in the
    2026-10-25 regression run. The decision is made from the module objects
    present, never by unloading anything to find out.
    """
    kept = []
    protected = _real_root_names([name for name in names
                                  if name.split(".")[0] not in keep_roots])
    for name in sorted(names, key=len, reverse=True):
        if sys.modules.get(name) is None:
            continue
        if name in protected:
            kept.append(name)
            continue
        sys.modules.pop(name, None)
    return kept


class EveryToolDispatchFixture(unittest.TestCase):
    """등록된 **모든** Tool 에 대해 실제 모듈을 지연 import 하고 디스패치 대상까지 확인한다.

    외부 SDK/드라이버(boto3, strands, psycopg2, pymysql, redis, oracledb, pyodbc, requests,
    numpy, pglast 등)는 stub 으로 대체하므로 네트워크/AWS/DB 접근이 없다. 실제 함수를
    실행하지는 않고, (1) 선언된 모듈이 import 되는지 (2) 선언된 함수가 존재하고 호출
    가능한지 (3) manifest 가 선언한 인자 이름이 실제 시그니처에 있는지 (4) 필수 인자를
    manifest 가 빠뜨리지 않았는지를 본다.
    """

    STUB_MODULES = ("boto3", "botocore", "strands", "psycopg2", "pymysql", "redis",
                    "oracledb", "pyodbc", "requests", "numpy", "pglast", "structlog",
                    "requests_aws4auth", "pandas")

    def setUp(self):
        missing = []
        for name in self.STUB_MODULES:
            if name in sys.modules:
                continue
            try:
                if importlib.util.find_spec(name) is None:
                    missing.append(name)
            except (ImportError, ValueError):
                missing.append(name)
        self._finder = _StubFinder(missing)
        sys.meta_path.insert(0, self._finder)
        self._saved = {}
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            self._saved[name] = sys.modules[name]
            del sys.modules[name]
        self._module_snapshot = set(sys.modules)

    def tearDown(self):
        # 이 테스트가 끌어온 stub 드라이버와 도구 모듈은 되돌린다. 남겨 두면 다른
        # 테스트의 "드라이버가 import 되지 않았다" 검증을 오염시킨다. 실제로 설치된
        # 확장 모듈(numpy 등)은 sys.modules 에서 지우면 같은 프로세스에서 다시
        # import 할 수 없으므로 그대로 둔다 -- _unload_isolated_modules 설명 참고.
        candidates = [name for name in set(sys.modules) - self._module_snapshot
                      if name.split(".")[0] == "tools"
                      or name.split(".")[0] in self.STUB_MODULES]
        self.kept_real_modules = _unload_isolated_modules(candidates,
                                                          keep_roots=("tools",))
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        for name, module in self._saved.items():
            sys.modules[name] = module
        sys.meta_path.remove(self._finder)
        for name in self._finder.created:
            sys.modules.pop(name, None)

    def test_every_registered_tool_resolves_and_matches_its_signature(self):
        registry = load_registry()
        specs = registry.list_tools()
        self.assertGreater(len(specs), 60, "등록 도구 수가 비정상적으로 적다")
        for spec in specs:
            with self.subTest(tool=spec.name):
                function = registry.resolve(spec.name)
                self.assertTrue(callable(function))
                signature = inspect.signature(function)
                names = set(signature.parameters)
                declared = {param.name for param in spec.parameters}
                self.assertTrue(declared <= names,
                                f"manifest 인자가 시그니처에 없다: {sorted(declared - names)}")
                required = {
                    name for name, param in signature.parameters.items()
                    if param.default is inspect.Parameter.empty
                    and param.kind not in (inspect.Parameter.VAR_POSITIONAL,
                                           inspect.Parameter.VAR_KEYWORD)
                }
                declared_required = {param.name for param in spec.parameters if param.required}
                self.assertEqual(required - declared_required, set(),
                                 "소스의 필수 인자가 manifest 에 선언되지 않았다")

    def test_dispatch_does_not_need_any_real_driver_installed(self):
        registry = load_registry()
        for spec in registry.list_tools():
            registry.resolve(spec.name)
        for name in ("oracledb", "pyodbc", "redis"):
            module = sys.modules.get(name)
            self.assertTrue(module is None or isinstance(module, types.ModuleType))
        self.assertNotIn("_real_driver_loaded", dir(sys.modules.get("tools", types.ModuleType("x"))))

    def test_teardown_keeps_real_drivers_and_drops_stubs_and_tools(self):
        """The unload decision is pinned on synthetic modules, deterministically.

        Nothing real is unloaded here: a real driver is represented by a module
        with a loader and an on-disk origin, a stub by a bare ModuleType. The
        real numpy integration path stays covered by LabelMetricConsumption,
        which imports and uses the installed numpy.
        """
        real_root = "_fx_real_driver"
        real_child = real_root + ".sub"
        stub_root = "_fx_stub_driver"
        tools_child = "tools._fx_product_module"
        origin = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "_fx_real_driver.py")
        added = {}
        for name in (real_root, real_child):
            module = types.ModuleType(name)
            module.__file__ = origin
            module.__spec__ = importlib.util.spec_from_loader(
                name, importlib.machinery.SourceFileLoader(name, origin), origin=origin)
            added[name] = module
        added[stub_root] = types.ModuleType(stub_root)
        added[tools_child] = types.ModuleType(tools_child)
        for name, module in added.items():
            sys.modules[name] = module
        try:
            self.assertTrue(_is_real_loaded_module(added[real_root]))
            self.assertFalse(_is_real_loaded_module(added[stub_root]))
            kept = _unload_isolated_modules(list(added), keep_roots=("tools",))
            self.assertEqual(sorted(kept), sorted([real_root, real_child]))
            self.assertIs(sys.modules.get(real_root), added[real_root])
            self.assertIs(sys.modules.get(real_child), added[real_child])
            self.assertNotIn(stub_root, sys.modules)
            self.assertNotIn(tools_child, sys.modules)
        finally:
            for name in added:
                sys.modules.pop(name, None)

    def test_an_installed_driver_stays_importable_after_this_fixture(self):
        """Dispatch keeps working: no tool loses its module because of teardown."""
        registry = load_registry()
        names = [spec.name for spec in registry.list_tools()]
        self.assertGreater(len(names), 60)
        for name in names:
            with self.subTest(tool=name):
                self.assertTrue(callable(registry.resolve(name)))
        candidates = [name for name in set(sys.modules) - self._module_snapshot
                      if name.split(".")[0] == "tools"
                      or name.split(".")[0] in self.STUB_MODULES]
        kept = _unload_isolated_modules(candidates, keep_roots=("tools",))
        for name in kept:
            self.assertIsNotNone(sys.modules.get(name), name)
            self.assertTrue(_is_real_loaded_module(sys.modules[name]), name)
        for name in candidates:
            if name not in kept:
                self.assertNotIn(name, sys.modules, name)
        registry = load_registry()
        for name in names:
            with self.subTest(tool=name, phase="after_teardown_rule"):
                self.assertTrue(callable(registry.resolve(name)))


class CommonDegradedStatusContract(unittest.TestCase):
    """공통 transport/consumer 가 낮은 status 를 OK 로 승격하거나 결측을 0 으로 접지 않는지.

    배경: elasticache_diagnostic_tools (EC-C07) 는 status(ok/partial/error/access_denied)
    외에 data_status(has_data/no_data/unknown) 와 coverage({status: full|partial}) 를
    별도 필드로 공시한다(_roll_status/_data_status/_coverage_status). native runtime
    evidence 도구는 또 다른 status 어휘를 쓴다. 공통 소비 계층
    (tools/diagnostic_observation.py: source_status/observation/normalize_rows) 이 이
    상태들을 어떻게 접는지를 여기서 고정한다. 이 테스트는 공통 계층 읽기 전용 검증이며
    엔진 도구 쪽 소스를 바꾸지 않는다.
    """

    @classmethod
    def setUpClass(cls):
        from tools.diagnostic_observation import (  # noqa: WPS433
            normalize_rows,
            observation,
            source_status,
        )
        cls.source_status = staticmethod(source_status)
        cls.observation = staticmethod(observation)
        cls.normalize_rows = staticmethod(normalize_rows)

    def test_degraded_top_level_status_never_reads_as_ok(self):
        for status in ("access_denied", "partial", "error", "invalid_data", "no_data",
                       "timeout", "unsupported", "cooldown", "opt_in_required"):
            with self.subTest(status=status):
                self.assertNotEqual(type(self).source_status({"status": status}), "OK")

    def test_empty_payload_is_no_data_not_zero(self):
        self.assertEqual(type(self).source_status({}), "NO_DATA")
        self.assertEqual(type(self).source_status(None), "NO_DATA")

    def test_missing_metric_value_stays_none(self):
        raw = {"status": "ok",
               "metrics": {"EngineCPUUtilization": {"status": "no_data", "value": None,
                                                    "datapoints": 0}}}
        data = type(self).observation(raw, "elasticache", None, None)["data"]
        self.assertIsNone(data["metrics"]["EngineCPUUtilization"]["value"])
        self.assertEqual(data["metrics"]["EngineCPUUtilization"]["datapoints"], 0)

    def test_denied_rows_do_not_become_a_complete_zero_count(self):
        out = type(self).normalize_rows({"status": "access_denied", "nodes": []},
                                        "nodes", "elasticache")
        self.assertNotEqual(out["status"], "OK")
        self.assertIsNone(out["count"])
        self.assertIsNone(out["complete_input_count"])
        self.assertEqual(out["input_completeness"], "UNKNOWN")

    def test_data_status_is_consumed_separately_from_status(self):
        """status 와 분리 공시된 data_status 가 OK 로 승격되지 않는다.

        tools/diagnostic_observation.py:53 (오판 경로 차단). has_data 만 OK 를 허용하고
        no_data/unknown/access_denied 는 각각 낮은 상태로 남긴다.
        """
        source_status = type(self).source_status
        self.assertEqual(source_status({"status": "ok", "data_status": "no_data"}), "NO_DATA")
        self.assertEqual(source_status({"status": "ok", "data_status": "unknown"}), "UNKNOWN")
        self.assertEqual(source_status({"status": "ok", "data_status": "access_denied"}),
                         "UNKNOWN")
        self.assertEqual(source_status({"status": "ok", "data_status": "has_data"}), "OK")

    def test_partial_window_coverage_is_not_promoted_to_ok(self):
        """coverage={"status": partial} 은 PARTIAL 로 남고 full 만 OK 를 허용한다.

        prometheus_tools 가 같은 키를 데이터 출처 라벨(recorded/query_time/mixed/none)
        문자열로 쓰므로 dict+status 모양에서만 완결성 신호로 읽는다
        (tools/diagnostic_observation.py:58).
        """
        source_status = type(self).source_status
        self.assertEqual(
            source_status({"status": "ok",
                           "coverage": {"status": "partial",
                                        "partial_metrics": ["CPUUtilization"]}}),
            "PARTIAL")
        self.assertEqual(
            source_status({"status": "ok", "coverage": {"status": "full",
                                                        "partial_metrics": []}}), "OK")
        self.assertEqual(source_status({"status": "ok", "coverage": "recorded"}), "OK")
        self.assertEqual(source_status({"status": "ok", "coverage": "query_time"}), "OK")

    def test_row_level_denied_status_is_rolled_up(self):
        """EC 노드 행의 거부 status 가 공통 계층에서 거짓 OK 로 읽히지 않는다.

        이전에는 계약 공백(expectedFailure)이었다. 일반 재귀 rollup 은 여전히 금지다 —
        행의 "status" 는 DB 세션 상태(active/idle)처럼 전송 상태가 아닐 수 있어 전 엔진에
        접으면 거짓 강등이 생긴다. 그래서 확인된 생산자 모양
        (source="elasticache" + rows_key="nodes" + cache_node_id 보유 dict 행)에 한정해
        알려진 사유(access_denied/error/partial/unresolved_target/
        unresolved_node_dimension)만 강등한다
        (tools/diagnostic_observation.py#_ec_node_row_contract, 반증은
        tests/test_ec_node_observation_contract.py).
        """
        out = type(self).normalize_rows(
            {"status": "ok", "nodes": [{"cache_node_id": "0001", "status": "access_denied"}]},
            "nodes", "elasticache")
        self.assertNotEqual(out["status"], "OK")

    def test_row_level_rollup_stays_limited_to_the_confirmed_shape(self):
        """다른 엔진/다른 rows_key 의 행 "status" 는 전송 상태로 접지 않는다."""
        normalize_rows = type(self).normalize_rows
        session = {"status": "ok", "rows": [{"pid": 1, "status": "active"},
                                            {"pid": 2, "status": "idle"}]}
        for source in ("postgresql", "mysql"):
            with self.subTest(source=source):
                out = normalize_rows(session, "rows", source)
                self.assertEqual(out["status"], "OK")
                self.assertEqual(out["count"], 2)
                self.assertIsNone(out["row_status_contract"])
        other_key = normalize_rows(
            {"status": "ok", "rows": [{"cache_node_id": "0001", "status": "access_denied"}]},
            "rows", "elasticache")
        self.assertEqual(other_key["status"], "OK")
        self.assertIsNone(other_key["row_status_contract"])


class DynamoDbResourceNameRules(unittest.TestCase):
    """DynamoDB 테이블/인덱스 이름은 SQL 식별자 규칙이 아니라 AWS 리소스 이름 규칙이다.

    실제 모듈(tools/dynamodb_diagnostic_tools.py#_NAME_PATTERN)이 쓰는 정규식과 manifest
    선언이 어긋나면, 하이픈이 든 실제 테이블 이름이 레지스트리 단계에서 거부되어 호출이
    도달하지 못한다. manifest 는 모듈 리터럴을 그대로 쓰도록 생성한다
    (scripts/diagnostics-registry-sync.py#PARAM_RULE_OVERRIDES pattern_from).
    """

    NAME_PARAMS = ("table_name", "index_name")

    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()
        source = (AGENT_ROOT / "tools" / "dynamodb_diagnostic_tools.py").read_text(
            encoding="utf-8")
        match = re.search(r'_NAME_PATTERN\s*=\s*re\.compile\(\s*r?"([^"]+)"', source)
        assert match, "_NAME_PATTERN 리터럴을 소스에서 찾지 못했다"
        cls.module_pattern = match.group(1)

    def _ddb_specs(self):
        return [spec for spec in self.registry.list_tools()
                if spec.name.startswith("dynamodb.")]

    def test_manifest_uses_the_module_pattern_for_every_name_parameter(self):
        checked = 0
        for spec in self._ddb_specs():
            for param in spec.parameters:
                if param.name not in self.NAME_PARAMS:
                    continue
                checked += 1
                with self.subTest(tool=spec.name, parameter=param.name):
                    self.assertEqual(param.pattern, self.module_pattern)
                    self.assertEqual(param.max_length, 255)
        self.assertGreaterEqual(checked, 6, "DDB 이름 파라미터가 예상보다 적게 선언되었다")

    def test_real_dynamodb_names_are_accepted(self):
        accepted = ("orders-prod-2026", "a.b-c_d", "abc", "x" * 255)
        for spec in self._ddb_specs():
            names = [p.name for p in spec.parameters if p.name in self.NAME_PARAMS]
            if not names:
                continue
            for value in accepted:
                args = {name: value for name in names}
                args.update(_required_filler(spec, skip=set(names)))
                with self.subTest(tool=spec.name, value=value[:16]):
                    self.registry.validate_arguments(spec.name, args, allow_opt_in=True)

    def test_invalid_dynamodb_names_are_rejected(self):
        rejected = ("ab", "", "bad name", "tab!e", "x" * 256, "naïve")
        for spec in self._ddb_specs():
            names = [p.name for p in spec.parameters if p.name in self.NAME_PARAMS]
            if not names:
                continue
            for value in rejected:
                args = {name: value for name in names}
                args.update(_required_filler(spec, skip=set(names)))
                with self.subTest(tool=spec.name, value=value[:16]):
                    with self.assertRaises(ArgumentError):
                        self.registry.validate_arguments(spec.name, args,
                                                         allow_opt_in=True)


class DynamoDbSdkEvidenceOptIn(unittest.TestCase):
    """SDK 근거 리더는 기본 비활성 opt-in 이며 파일명 규격이 모듈과 같아야 한다.

    모듈(tools/dynamodb_sdk_evidence.py)은 BASENAME 을 fullmatch 로 검사하지만
    레지스트리는 re.match 로 검사하므로, manifest 패턴에 앵커가 없으면 접두 일치만으로
    통과해 모듈보다 느슨해진다. 여기서 그 등가성을 고정한다.
    """

    TOOL = "dynamodb.get_dynamodb_sdk_evidence"
    HELPER_MODULE = "tools.dynamodb_sdk_evidence"

    @classmethod
    def setUpClass(cls):
        cls.registry = load_registry()
        cls.manifest = json.loads(
            (AGENT_ROOT / "diagnostics" / "registry_manifest.json").read_text(encoding="utf-8"))

    def _raw(self):
        for engine in self.manifest["engines"].values():
            for tool in engine["tools"]:
                if tool["name"] == self.TOOL:
                    return tool
        self.fail("%s 가 manifest 에 없다" % self.TOOL)

    def test_tool_is_registered_as_default_off_opt_in(self):
        raw = self._raw()
        self.assertEqual(raw["collection_mode"], "opt_in")
        self.assertTrue(raw["read_only"])
        self.assertFalse(raw["requires_bound_target"])
        self.assertEqual(raw["credential"], "none")
        notes = " ".join(raw.get("notes") or [])
        for guard in ("DBOPS_DDB_SDK_EVIDENCE", "DBOPS_DDB_SDK_EVIDENCE_DIR",
                      "DBOPS_DDB_SDK_TABLE_ARN"):
            self.assertIn(guard, notes, "관리자 가드 %s 가 명시되지 않았다" % guard)

    def test_helper_module_is_not_exposed_as_a_tool(self):
        exposed = [tool["name"] for engine in self.manifest["engines"].values()
                   for tool in engine["tools"] if tool["module"] == self.HELPER_MODULE]
        self.assertEqual(exposed, [], "data-read-wrapper 헬퍼가 도구로 노출되었다")

    def test_filename_pattern_matches_the_module_literal(self):
        spec = self.registry.spec(self.TOOL)
        param = {p.name: p for p in spec.parameters}["evidence_file"]
        source = (AGENT_ROOT / "tools" / "dynamodb_sdk_evidence.py").read_text(encoding="utf-8")
        literal = re.search(r'^BASENAME = re\.compile\(r"([^"]+)"\)', source, re.M).group(1)
        self.assertEqual(param.pattern, "^(?:%s)$" % literal)
        self.assertEqual(param.max_length, 86)
        module_rule = re.compile(literal)
        for value in ("evidence.jsonl", "sdk-2026_01.jsonl", "a.jsonl", "A1.jsonl",
                      "x" * 80 + ".jsonl"):
            with self.subTest(accept=value):
                self.assertIsNotNone(module_rule.fullmatch(value))
                self.registry.validate_arguments(
                    self.TOOL, {"table_name": "orders-prod", "evidence_file": value},
                    allow_opt_in=True)
        for value in ("", ".jsonl", "_bad.jsonl", "evidence.txt", "a/b.jsonl",
                      "../evidence.jsonl", "ev idence.jsonl", "evidence.jsonl.bak",
                      "x" * 81 + ".jsonl", "evidence.JSONL"):
            with self.subTest(reject=value):
                self.assertIsNone(module_rule.fullmatch(value))
                with self.assertRaises(ArgumentError):
                    self.registry.validate_arguments(
                        self.TOOL, {"table_name": "orders-prod", "evidence_file": value},
                        allow_opt_in=True)

    def test_window_bounds_match_the_module(self):
        for bad in (0, 1441):
            with self.subTest(period=bad):
                with self.assertRaises(ArgumentError):
                    self.registry.validate_arguments(
                        self.TOOL, {"table_name": "orders-prod",
                                    "evidence_file": "evidence.jsonl",
                                    "period_minutes": bad}, allow_opt_in=True)
        self.assertEqual(
            self.registry.validate_arguments(
                self.TOOL, {"table_name": "orders-prod", "evidence_file": "evidence.jsonl",
                            "period_minutes": 1440},
                allow_opt_in=True)["period_minutes"], 1440)


class DynamoDbSdkEvidenceDispatch(unittest.TestCase):
    """레지스트리 경로로 실제 함수를 호출한다 — 가드 미설정이면 수집하지 않고 disabled."""

    TOOL = "dynamodb.get_dynamodb_sdk_evidence"
    GUARDS = ("DBOPS_DDB_SDK_EVIDENCE", "DBOPS_DDB_SDK_EVIDENCE_DIR", "DBOPS_DDB_SDK_TABLE_ARN")

    STUB_MODULES = ("boto3", "botocore", "strands")

    def setUp(self):
        self.saved = {k: os.environ.pop(k, None) for k in self.GUARDS}
        missing = []
        for name in self.STUB_MODULES:
            if name in sys.modules:
                continue
            try:
                if importlib.util.find_spec(name) is None:
                    missing.append(name)
            except (ImportError, ValueError):
                missing.append(name)
        self._finder = _StubFinder(missing)
        sys.meta_path.insert(0, self._finder)
        self._saved_modules = {}
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            self._saved_modules[name] = sys.modules.pop(name)
        self._snapshot = set(sys.modules)
        self.registry = load_registry()

    def tearDown(self):
        candidates = [name for name in set(sys.modules) - self._snapshot
                      if name.split(".")[0] == "tools"
                      or name.split(".")[0] in self.STUB_MODULES]
        _unload_isolated_modules(candidates, keep_roots=("tools",))
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        sys.modules.update(self._saved_modules)
        sys.meta_path.remove(self._finder)
        for name in self._finder.created:
            sys.modules.pop(name, None)
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_call_requires_explicit_opt_in_flag(self):
        with self.assertRaises(OptInRequired):
            self.registry.call(self.TOOL, {"table_name": "orders-prod",
                                           "evidence_file": "evidence.jsonl"})

    def test_disabled_without_the_admin_guard(self):
        result = self.registry.call(
            self.TOOL, {"table_name": "orders-prod", "evidence_file": "evidence.jsonl"},
            allow_opt_in=True)
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["rows"], [])
        self.assertFalse(result["execution_supported"])

    def test_enabled_without_root_does_not_read_anything(self):
        os.environ["DBOPS_DDB_SDK_EVIDENCE"] = "enabled"
        result = self.registry.call(
            self.TOOL, {"table_name": "orders-prod", "evidence_file": "evidence.jsonl"},
            allow_opt_in=True)
        self.assertNotEqual(result["status"], "ok")
        self.assertEqual(result["rows"], [])
        self.assertFalse(result["complete"])

    def test_bad_filename_is_refused_before_the_module_runs(self):
        os.environ["DBOPS_DDB_SDK_EVIDENCE"] = "enabled"
        for value in ("../evidence.jsonl", "nested/evidence.jsonl", "evidence.txt"):
            with self.subTest(value=value):
                with self.assertRaises(ArgumentError):
                    self.registry.call(self.TOOL, {"table_name": "orders-prod",
                                                   "evidence_file": value},
                                       allow_opt_in=True)


class DynamoDbBoundParity(unittest.TestCase):
    """레지스트리 계약이 모듈 가드와 같은 값을 말하는지 확인한다.

    드리프트가 있으면 에이전트는 '통과한다'고 믿은 값을 보내고 모듈에서
    invalid_argument 로 떨어진다(사용자 보고: max_tables 레지스트리 500 vs
    모듈 _MAX_TABLES_CAP 200, max_indexes 기본값 null vs 실제 10).
    """

    MODULE = AGENT_ROOT / "tools" / "dynamodb_diagnostic_tools.py"

    @classmethod
    def setUpClass(cls):
        import ast
        tree = ast.parse(cls.MODULE.read_text(encoding="utf-8"))
        cls.constants = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        cls.constants[target.id] = node.value.value
        cls.registry = load_registry()

    def _param(self, tool, name):
        spec = self.registry.spec(tool)
        for param in spec.parameters:
            if param.name == name:
                return param
        self.fail("%s: %s 파라미터가 선언되지 않았다" % (tool, name))

    def test_max_tables_bound_follows_module_cap(self):
        cap = self.constants["_MAX_TABLES_CAP"]
        param = self._param("dynamodb.list_dynamodb_tables", "max_tables")
        self.assertEqual(param.maximum, cap)
        self.assertEqual(param.minimum, 1)

    def test_max_indexes_default_and_bound_follow_module_constant(self):
        cap = self.constants["_MAX_GSI_PER_CALL"]
        param = self._param("dynamodb.get_dynamodb_gsi_metrics", "max_indexes")
        self.assertEqual(param.default, cap, "소스 기본값이 상수여도 manifest 는 실제 값을 말해야 한다")
        self.assertEqual(param.maximum, cap)

    def test_out_of_bound_values_are_rejected(self):
        cap = self.constants["_MAX_TABLES_CAP"]
        for value in (cap + 1, 0, -1, 501):
            with self.subTest(max_tables=value):
                with self.assertRaises(ArgumentError):
                    self.registry.validate_arguments("dynamodb.list_dynamodb_tables",
                                                     {"max_tables": value})
        accepted = self.registry.validate_arguments("dynamodb.list_dynamodb_tables",
                                                    {"max_tables": cap})
        self.assertEqual(accepted["max_tables"], cap)
        gsi_cap = self.constants["_MAX_GSI_PER_CALL"]
        for value in (gsi_cap + 1, 0, 50):
            with self.subTest(max_indexes=value):
                with self.assertRaises(ArgumentError):
                    self.registry.validate_arguments("dynamodb.get_dynamodb_gsi_metrics",
                                                     {"table_name": "orders-prod",
                                                      "max_indexes": value})

    def test_registry_bounds_are_never_looser_than_module_guards(self):
        """선언 상한이 모듈 상한보다 크면 계약이 거짓이 된다."""
        pairs = [("dynamodb.list_dynamodb_tables", "max_tables", "_MAX_TABLES_CAP"),
                 ("dynamodb.get_dynamodb_gsi_metrics", "max_indexes", "_MAX_GSI_PER_CALL")]
        for tool, name, const in pairs:
            with self.subTest(tool=tool):
                self.assertLessEqual(self._param(tool, name).maximum, self.constants[const])

    def test_registry_paths_and_legacy_public_names_stay_consistent(self):
        """레지스트리 전체 경로와 기존 평평한 공개 이름의 계약을 각각 보존한다.

        신규 등록 도구는 엔진별 레지스트리 이름으로 해석한다. 기존 tools.__all__
        보존은 DriverIsolation과 런타임 export 회귀가 검증한다. 모든 신규 도구를
        평평한 공개 이름에 추가하면 동명 엔진 도구를 구분할 수 없다.
        """
        import collections
        import ast
        tools_init = (AGENT_ROOT / "tools" / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(tools_init)
        exports_node = next(n.value for n in tree.body if isinstance(n, ast.Assign)
                            and any(isinstance(t, ast.Name) and t.id == "_LAZY_EXPORTS" for t in n.targets))
        exported = ast.literal_eval(exports_node)
        modules = collections.defaultdict(set)
        for spec in self.registry.list_tools():
            modules[spec.function].add(spec.module)
            with self.subTest(tool=spec.name):
                source = (AGENT_ROOT / spec.module.replace(".", "/")).with_suffix(".py")
                definitions = {node.name for node in ast.parse(
                    source.read_text(encoding="utf-8")).body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
                self.assertIn(spec.function, definitions, "등록된 모듈에 함수 정의가 없다")
                importer = _RecordingImporter()
                with self.assertRaises(ImportError):
                    self.registry.resolve(spec.name, importer=importer)
                self.assertEqual(importer.requested, [spec.module],
                                 "레지스트리는 엔진별 전체 모듈 경로를 해석해야 한다")
        for function, candidates in sorted(modules.items()):
            if function in exported:
                self.assertIn(exported[function], candidates,
                              "%s: 공개 이름이 등록 모듈과 다르다" % function)
            if len(candidates) > 1:
                self.assertIn(function, exported,
                              "동명 도구라도 기존 레거시 이름은 보존해야 한다")
        self.assertEqual(exported["get_unused_indexes"], "tools.db_diagnostic_tools",
                         "기존 PG 공개 이름을 MySQL 변종으로 바꾸면 안 된다")

    def test_usage_quota_tool_declares_its_env_guard(self):
        spec = self.registry.spec("dynamodb.get_dynamodb_usage_quota_metrics")
        self.assertEqual(spec.collection_mode, "opt_in")
        notes = " ".join(getattr(spec, "notes", []) or [])
        self.assertIn("DBOPS_DDB_USAGE_METRICS", notes,
                      "함수 내부 환경 가드가 레지스트리 표기에 드러나야 한다")
        with self.assertRaises(OptInRequired):
            self.registry.validate_arguments("dynamodb.get_dynamodb_usage_quota_metrics", {})
        self.assertEqual(
            self.registry.validate_arguments("dynamodb.get_dynamodb_usage_quota_metrics",
                                             {}, allow_opt_in=True), {})

    def test_module_constant_defaults_are_resolved_for_every_tool(self):
        """어떤 도구든 '소스 기본값은 있는데 manifest default 가 null' 이면 드리프트다."""
        from diagnostics import source_verify
        for spec in self.registry.list_tools():
            rel = spec.source.replace("ai-agent/", "", 1)
            path = AGENT_ROOT / rel
            if not path.is_file():
                continue
            functions = source_verify.module_functions(path)
            info = functions.get(spec.function)
            if info is None:
                continue
            source_defaults = {p["name"]: p for p in info["params"]}
            for param in spec.parameters:
                sparam = source_defaults.get(param.name)
                if sparam is None or not sparam["has_default"]:
                    continue
                if sparam["default"] is None or param.default is not None:
                    continue
                self.fail("%s.%s: 소스 기본값 %r 이 manifest 에서 null 이다"
                          % (spec.name, param.name, sparam["default"]))

# >>> generated by work/add_label_consumer_tests.py — label_metrics 소비 dispatch >>>
class LabelMetricConsumption(unittest.TestCase):
    """레지스트리 경로로 get_engine_label_metrics 를 **실제 실행**한다(AMP 는 가짜).

    확인 의도: 이미 수집 중인 라벨 차원 지표가 차원을 잃지 않고 AI 에 도달하는지,
    그리고 상한/비유한값/신선도/라벨 프라이버시 가드가 모두 fail-closed 인지.
    네트워크·AWS·DB 접근은 없다(SDK stub).
    """

    TOOL = "common.get_engine_label_metrics"
    ENGINE = "sqlserver"
    METRIC = "active_sessions_by_wait_type"
    INSTANCE = "db-prod-1"
    NOW = 1_780_000_000.0

    def setUp(self):
        stubs = {}
        boto3_stub = types.ModuleType("boto3")
        boto3_stub.client = lambda *a, **k: None
        boto3_stub.Session = lambda *a, **k: None
        stubs["boto3"] = boto3_stub
        strands_stub = types.ModuleType("strands")
        strands_stub.tool = lambda f=None, **kw: (f if f else (lambda g: g))
        stubs["strands"] = strands_stub
        for name, attrs in (("numpy", {"array": lambda *a, **k: None, "ndarray": object}),
                            ("requests", {"request": lambda *a, **k: None, "Response": object})):
            try:
                importlib.import_module(name)
                continue
            except ImportError:
                module = types.ModuleType(name)
                for key, value in attrs.items():
                    setattr(module, key, value)
                stubs[name] = module
        self._saved = {}
        for name, stub in stubs.items():
            self._saved[name] = sys.modules.get(name)
            sys.modules[name] = stub
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            self._saved.setdefault(name, sys.modules[name])
            del sys.modules[name]
        self.registry = load_registry()
        self.registry.resolve(self.TOOL)
        self.pt = sys.modules["tools.prometheus_tools"]
        self._real_query_amp = self.pt.query_amp
        self.queries = []

    def tearDown(self):
        self.pt.query_amp = self._real_query_amp
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    # ── 가짜 AMP ────────────────────────────────────────────────────────
    def _install_amp(self, series=None, total=None, observed=None, eval_ts=None,
                     value_error=None, value_status="success", count_status="success",
                     ts_status="success"):
        when = self.NOW if eval_ts is None else eval_ts

        def fake(promql, amp_endpoint=None, region=None):
            self.queries.append(promql)
            if promql.startswith("count("):
                if total is None:
                    return {"status": count_status, "result": []}
                return {"status": count_status,
                        "result": [{"metric": {}, "value": [when, str(total)]}]}
            if promql.startswith("min("):
                if observed is None:
                    return {"status": ts_status, "result": []}
                return {"status": ts_status,
                        "result": [{"metric": {}, "value": [when, str(observed)]}]}
            if value_error:
                return {"error": value_error}
            return {"status": value_status, "result": list(series or [])}

        self.pt.query_amp = fake

    def _sample(self, wait_type, value, extra=None):
        labels = {"instance": self.INSTANCE, "wait_type": wait_type}
        labels.update(extra or {})
        return {"metric": labels, "value": [self.NOW, value]}

    def _call(self, **overrides):
        args = {"engine": self.ENGINE, "instance": self.INSTANCE, "metric": self.METRIC}
        args.update(overrides)
        return self.registry.call(self.TOOL, args)

    # ── 차원 보존 ───────────────────────────────────────────────────────
    def test_labels_are_preserved_and_unexpected_keys_dropped(self):
        long_value = "W" * 300
        self._install_amp(series=[
            self._sample("PAGEIOLATCH_SH", "4", {"pod": "exp-0", "sql_text": "SELECT 1",
                                                 "login_name": "svc"}),
            self._sample(long_value, "9"),
        ], total=2, observed=self.NOW - 5)
        out = self._call(top_n=5)
        # 라벨 값이 절단됐으므로 OK 가 아니라 PARTIAL 로 드러나야 한다.
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("label_values_truncated", out["partial_reasons"])
        self.assertEqual([s["value"] for s in out["series"]], [9.0, 4.0],
                         "top 방향 정렬이 깨졌다")
        first, second = out["series"]
        self.assertEqual(first["labels"]["wait_type"],
                         long_value[:self.pt.LABEL_VALUE_MAX_CHARS])
        self.assertEqual(second["labels"]["wait_type"], "PAGEIOLATCH_SH")
        self.assertEqual(second["labels"]["instance"], self.INSTANCE,
                         "HA 신원 라벨이 사라지면 어느 인스턴스인지 알 수 없다")
        self.assertNotIn("pod", second["labels"])
        self.assertNotIn("sql_text", second["labels"])
        self.assertNotIn("login_name", second["labels"])
        self.assertEqual(out["dropped_label_keys"], ["login_name", "pod", "sql_text"])
        self.assertEqual(out["truncated_label_values"], ["wait_type"])
        self.assertEqual(out["preserve_labels"], ["wait_type"])
        self.assertIs(out["free_promql_allowed"], False)

    def test_query_is_bounded_topk_and_never_free_form(self):
        self._install_amp(series=[self._sample("CXPACKET", "1")], total=1,
                          observed=self.NOW - 1)
        out = self._call(top_n=3)
        self.assertTrue(out["query"].startswith("topk(3,"), out["query"])
        self.assertTrue(any(q.startswith("count(") for q in self.queries))
        self.assertTrue(any(q.startswith("min(") for q in self.queries))
        for query in self.queries:
            self.assertIn("sqlserver_rt_active_sessions_by_wait_session_count", query)

    def test_direction_and_max_age_are_not_in_the_registry_surface(self):
        """방향·신선도 허용치는 엔트리 선언값만 쓴다(호출자가 흔들 수 없다)."""
        self._install_amp(series=[], total=0, observed=self.NOW)
        for extra in ({"direction": "bottom"}, {"max_age_seconds": 86_400},
                      {"amp_endpoint": "http://x"}, {"region": "ap-northeast-2"},
                      {"account_id": "1"}, {"region_label": "ap-northeast-2"}):
            with self.subTest(**extra):
                with self.assertRaises(ArgumentError):
                    self._call(**extra)
        self.assertEqual(self.queries, [])

    def test_bottom_direction_sorts_ascending_on_the_real_function(self):
        """bottom 선언 엔트리는 bottomk 로 질의하고 오름차순으로 돌려준다."""
        self._install_amp(series=[self._sample("A", "7"), self._sample("B", "2")],
                          total=2, observed=self.NOW - 1)
        out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE, self.METRIC,
                                               top_n=2, direction="bottom")
        self.assertTrue(out["query"].startswith("bottomk(2,"), out["query"])
        self.assertEqual([s["value"] for s in out["series"]], [2.0, 7.0])

    # ── 비유한값 / 샘플 유효성 ─────────────────────────────────────────
    def test_non_finite_samples_are_excluded_not_zeroed(self):
        self._install_amp(series=[
            self._sample("A", "NaN"), self._sample("B", "+Inf"),
            self._sample("C", "-Inf"), self._sample("D", ""),
            self._sample("E", None), self._sample("F", "3"),
        ], total=6, observed=self.NOW - 5)
        out = self._call(top_n=6)
        self.assertEqual(out["non_finite_excluded"], 5)
        self.assertEqual([s["value"] for s in out["series"]], [3.0])
        self.assertTrue(out["truncated"], "제외로 줄어든 것도 전체 계열 수로 드러나야 한다")
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("non_finite_excluded", out["partial_reasons"])

    def test_all_non_finite_is_no_data_with_reason(self):
        self._install_amp(series=[self._sample("A", "NaN")], total=1,
                          observed=self.NOW - 5)
        out = self._call()
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "all_values_non_finite")
        self.assertEqual(out["series"], [])

    def test_amp_error_on_value_query_is_reported(self):
        self._install_amp(value_error="403 from AMP")
        out = self._call()
        self.assertEqual(out["status"], "ERROR")
        self.assertEqual(out["series"], [])

    # ── truncation / count 유효성 ──────────────────────────────────────
    def test_truncation_is_disclosed_with_series_total(self):
        self._install_amp(series=[self._sample("W%d" % i, str(i)) for i in range(3)],
                          total=42, observed=self.NOW - 5)
        out = self._call(top_n=3)
        self.assertEqual(out["series_total"], 42)
        self.assertTrue(out["truncated"])
        self.assertIn("정상", out["truncation_note"])

    def test_corrupt_count_is_demoted_and_truncation_stays_conservative(self):
        for bad in ("2.5", "-1", "NaN", str(10 ** 12)):
            with self.subTest(total=bad):
                self.queries = []
                self._install_amp(series=[self._sample("A", "1")], total=bad,
                                  observed=self.NOW - 5)
                out = self._call(top_n=1)
                self.assertIsNone(out["series_total"], bad)
                self.assertTrue(out["truncated"], "전체 계열 수 미확인이면 보수적으로 켜져야 한다")
                if bad != "NaN":
                    self.assertIn("series_total_invalid", out)

    # ── 신선도 ─────────────────────────────────────────────────────────
    def test_stale_source_timestamp_returns_no_values(self):
        self._install_amp(series=[self._sample("A", "5")], total=1,
                          observed=self.NOW - 100_000)
        out = self._call()
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "stale_source_timestamp")
        self.assertEqual(out["series"], [])
        self.assertGreater(out["age_seconds"], out["max_age_seconds"])

    def test_future_source_timestamp_returns_no_values(self):
        self._install_amp(series=[self._sample("A", "5")], total=1,
                          observed=self.NOW + 10_000)
        out = self._call()
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "source_timestamp_in_future")

    def test_implausible_timestamp_is_rejected(self):
        for observed in ("0", "-1", "99999999999999"):
            with self.subTest(observed=observed):
                self._install_amp(series=[self._sample("A", "5")], total=1,
                                  observed=observed)
                out = self._call()
                self.assertEqual(out["status"], "NO_DATA")
                self.assertEqual(out["reason"], "implausible_source_timestamp")
                self.assertEqual(out["series"], [])

    def test_unverifiable_timestamp_is_not_treated_as_fresh(self):
        self._install_amp(series=[self._sample("A", "5")], total=1, observed=None)
        out = self._call()
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "unverifiable_source_timestamp")

    def test_nan_eval_timestamp_does_not_disable_staleness(self):
        """평가 시각이 NaN 이면 비교가 모두 False 가 되어 stale 이 통과할 수 있다."""
        self._install_amp(series=[self._sample("A", "5")], total=1,
                          observed=self.NOW - 100_000, eval_ts=float("nan"))
        out = self._call()
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "stale_source_timestamp")
        self.assertIn("eval_timestamp_rejected", out)

    def test_fresh_sample_is_returned_with_age(self):
        self._install_amp(series=[self._sample("A", "5")], total=1,
                          observed=self.NOW - 5)
        out = self._call()
        self.assertEqual(out["status"], "OK")
        self.assertAlmostEqual(out["age_seconds"], 5.0, places=3)
        self.assertEqual(out["max_age_seconds"], 90.0)

    # ── 상한 fail-closed ───────────────────────────────────────────────
    def test_top_n_above_hard_cap_is_rejected_by_manifest(self):
        self._install_amp(series=[], total=0, observed=self.NOW)
        for bad in (self.pt.LABEL_METRIC_HARD_CAP + 1, 99_999, 0, -5):
            with self.subTest(top_n=bad):
                with self.assertRaises(ArgumentError):
                    self._call(top_n=bad)
        self.assertEqual(self.queries, [], "인자 거부 경로에서 AMP 를 호출했다")

    def test_top_n_above_entry_max_is_rejected_by_tool(self):
        self._install_amp(series=[], total=0, observed=self.NOW)
        entry_max = 15
        out = self._call(top_n=entry_max + 1)
        self.assertEqual(out["status"], "INVALID_TOP_N")
        self.assertEqual(self.queries, [])

    def test_unknown_or_malformed_metric_never_reaches_amp(self):
        self._install_amp(series=[], total=0, observed=self.NOW)
        out = self._call(metric="not_in_allowlist")
        self.assertEqual(out["status"], "UNKNOWN_LABEL_METRIC")
        self.assertIn(self.METRIC, out["available_metrics"])
        for bad in ("Bad-Metric!", "a" * 65, 'x"} or up{', ""):
            with self.subTest(metric=bad):
                with self.assertRaises(ArgumentError):
                    self._call(metric=bad)
        self.assertEqual(self.queries, [])

    def test_invalid_max_age_is_rejected_before_amp(self):
        """내부 호출자(어댑터)가 허용치를 넘겨도 NaN/Inf/0/음수/과대값은 거부한다."""
        self._install_amp(series=[self._sample("A", "5")], total=1, observed=self.NOW)
        for bad in (0, -1, 10 ** 9, float("nan"), float("inf"), True, "60"):
            with self.subTest(max_age_seconds=bad):
                out = self.pt.get_engine_label_metrics(
                    self.ENGINE, self.INSTANCE, self.METRIC, max_age_seconds=bad)
                self.assertEqual(out["status"], "INVALID_MAX_AGE_SECONDS")
        self.assertEqual(self.queries, [])

    def test_unsupported_engine_is_rejected(self):
        self._install_amp(series=[], total=0, observed=self.NOW)
        out = self._call(engine="memcached")
        self.assertEqual(out["status"], "UNSUPPORTED_ENGINE")
        redis = self._call(engine="redis", metric="not_in_allowlist")
        self.assertEqual(redis["status"], "UNKNOWN_LABEL_METRIC")
        self.assertIn("commands_calls_per_sec_by_cmd", redis["available_metrics"])
        self.assertEqual(self.queries, [])

    def test_engine_aliases_resolve_to_the_same_catalog(self):
        self._install_amp(series=[{"metric": {"instance": self.INSTANCE,
                                              "wait_event": "DataFileRead",
                                              "wait_event_type": "IO"},
                                   "value": [self.NOW, "2"]}],
                          total=1, observed=self.NOW - 1)
        out = self.registry.call(self.TOOL, {"engine": "aurora-postgresql",
                                             "instance": self.INSTANCE,
                                             "metric": "active_sessions_by_wait_event"})
        self.assertEqual(out["status"], "OK", out)
        self.assertEqual(out["engine_key"], "postgresql")
        self.assertEqual(out["series"][0]["labels"]["wait_event"], "DataFileRead")

    # ── 출력 안전성 ────────────────────────────────────────────────────
    def test_result_survives_safe_payload_with_labels_intact(self):
        self._install_amp(series=[self._sample("PAGEIOLATCH_SH", "4")], total=1,
                          observed=self.NOW - 5)
        out = self._call()
        observation = importlib.import_module("tools.diagnostic_observation")
        payload, info = observation.safe_payload(out)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["series"][0]["labels"]["wait_type"], "PAGEIOLATCH_SH")
        self.assertEqual(payload["series"][0]["value"], 4.0)
        self.assertEqual(info["unsupported_values"], 0)
        # PromQL 본문은 _PRIVATE_KEY("query") 규칙으로 걷힌다 — 라벨/값만 남는다.
        self.assertNotIn("query", payload)

    # ── AMP 응답 fail-closed ───────────────────────────────────────────
    def test_non_success_status_never_uses_result_data(self):
        """status!=success 면 남아 있는 result 를 쓰지 않는다(부분 응답 오판 금지)."""
        self._install_amp(series=[self._sample("A", "9")], total=1, observed=self.NOW - 1,
                          value_status="error")
        out = self._call()
        self.assertEqual(out["status"], "ERROR", out)
        self.assertEqual(out["series"], [])
        self.assertIn("status", out["error"])

    def test_missing_status_is_also_rejected(self):
        self._install_amp(series=[self._sample("A", "9")], total=1, observed=self.NOW - 1,
                          value_status=None)
        out = self._call()
        self.assertEqual(out["status"], "ERROR", out)
        self.assertEqual(out["series"], [])

    def test_failed_count_query_leaves_total_unverified_and_partial(self):
        self._install_amp(series=[self._sample("A", "9")], total=42, observed=self.NOW - 1,
                          count_status="error")
        out = self._call(top_n=1)
        self.assertIsNone(out["series_total"], out)
        self.assertIn("series_total_unverified", out)
        self.assertTrue(out["truncated"], "전체 계열 수 미확인이면 보수적으로 켜져야 한다")
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("series_total_unverified", out["partial_reasons"])

    def test_failed_timestamp_query_is_error_not_fresh(self):
        self._install_amp(series=[self._sample("A", "9")], total=1, observed=self.NOW - 1,
                          ts_status="error")
        out = self._call()
        self.assertEqual(out["status"], "ERROR", out)
        self.assertEqual(out["series"], [])

    def test_corrupt_count_value_is_also_a_partial_reason(self):
        self._install_amp(series=[self._sample("A", "1")], total="2.5", observed=self.NOW - 1)
        out = self._call(top_n=1)
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("series_total_invalid", out["partial_reasons"])

    # ── 클라이언트 상한(서버 topk 신뢰 금지) ──────────────────────────
    def test_server_overshoot_is_bounded_on_the_client(self):
        """topk 를 서버가 지켰다고 가정하지 않는다 — 요청 상한으로 다시 자른다."""
        self._install_amp(series=[self._sample("W%03d" % i, str(i)) for i in range(40)],
                          total=40, observed=self.NOW - 1)
        out = self._call(top_n=5)
        self.assertEqual(len(out["series"]), 5, out.get("client_bounded_dropped"))
        self.assertEqual(out["raw_series_returned"], 40)
        self.assertEqual(out["client_bounded_dropped"], 35)
        self.assertEqual([s["value"] for s in out["series"]], [39.0, 38.0, 37.0, 36.0, 35.0])
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("client_bounded_dropped", out["partial_reasons"])

    def test_oversized_response_scan_is_capped_and_disclosed(self):
        size = self.pt.LABEL_RAW_SERIES_SCAN_MAX + 100
        self._install_amp(series=[self._sample("W%04d" % i, str(i)) for i in range(size)],
                          total=size, observed=self.NOW - 1)
        out = self._call(top_n=5)
        self.assertEqual(out["raw_series_returned"], size)
        self.assertEqual(out["response_scan_truncated"], 100)
        self.assertEqual(len(out["series"]), 5)
        self.assertIn("response_scan_truncated", out["partial_reasons"])

    def test_series_payload_is_byte_capped(self):
        original = self.pt.LABEL_SERIES_PAYLOAD_MAX_BYTES
        self.addCleanup(setattr, self.pt, "LABEL_SERIES_PAYLOAD_MAX_BYTES", original)
        self.pt.LABEL_SERIES_PAYLOAD_MAX_BYTES = 200
        self._install_amp(series=[self._sample("W" * 100 + "%02d" % i, str(i))
                                  for i in range(10)],
                          total=10, observed=self.NOW - 1)
        out = self._call(top_n=10)
        self.assertGreater(out["payload_bytes_dropped"], 0, out)
        self.assertLessEqual(out["series_payload_bytes"], 200)
        self.assertEqual(out["payload_bytes_cap_scope"], "series_only")
        self.assertIn("payload_bytes_dropped", out["partial_reasons"])

    def test_byte_cap_exhaustion_is_not_reported_as_empty_result(self):
        original = self.pt.LABEL_SERIES_PAYLOAD_MAX_BYTES
        self.addCleanup(setattr, self.pt, "LABEL_SERIES_PAYLOAD_MAX_BYTES", original)
        self.pt.LABEL_SERIES_PAYLOAD_MAX_BYTES = 1
        self._install_amp(series=[self._sample("A", "1")], total=1, observed=self.NOW - 1)
        out = self._call(top_n=1)
        self.assertEqual(out["status"], "NO_DATA", out)
        self.assertEqual(out["reason"], "payload_bytes_exhausted")
        self.assertTrue(out["partial"])

    # ── 손상 표본 ──────────────────────────────────────────────────────
    def test_malformed_samples_are_excluded_without_raising(self):
        self._install_amp(series=[
            "not-a-dict",
            {"metric": {"instance": self.INSTANCE, "wait_type": "A"}, "value": 5},
            {"metric": "oops", "value": [self.NOW, "2"]},
            self._sample("GOOD", "7"),
        ], total=4, observed=self.NOW - 1)
        out = self._call(top_n=4)
        self.assertEqual(out["malformed_samples_excluded"], 3, out)
        self.assertEqual([s["labels"]["wait_type"] for s in out["series"]], ["GOOD"])
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("malformed_samples_excluded", out["partial_reasons"])

    # ── count / timestamp 혼합 상태 ───────────────────────────────────
    def test_empty_or_ambiguous_count_is_unverified_not_silently_ok(self):
        """0 건/AMBIGUOUS/NaN count 도 미확인이다 — 사유 없이 OK 로 끝나면 안 된다."""
        series = [self._sample("A", "1")]
        cases = {
            "empty": [],
            "ambiguous": [{"metric": {"instance": "a"}, "value": [self.NOW, "3"]},
                          {"metric": {"instance": "b"}, "value": [self.NOW, "4"]}],
            "nan": [{"metric": {}, "value": [self.NOW, "NaN"]}],
        }
        for label, rows in cases.items():
            with self.subTest(case=label):
                self.pt.query_amp = lambda promql, amp_endpoint=None, region=None, rows=rows: (
                    {"status": "success", "result": rows} if promql.startswith("count(")
                    else {"status": "success",
                          "result": [{"metric": {}, "value": [self.NOW, str(self.NOW - 1)]}]}
                    if promql.startswith("min(")
                    else {"status": "success", "result": series})
                out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE,
                                                       self.METRIC, top_n=5)
                self.assertIsNone(out["series_total"], out)
                self.assertIn("series_total_unverified", out)
                self.assertEqual(out["status"], "PARTIAL", out)
                self.assertIn("series_total_unverified", out["partial_reasons"])

    def test_partly_malformed_count_rows_are_disclosed_even_with_a_valid_row(self):
        series = [self._sample("A", "1")]
        rows = ["junk", {"metric": {}, "value": [self.NOW, "9"]}]
        self.pt.query_amp = lambda promql, amp_endpoint=None, region=None: (
            {"status": "success", "result": rows} if promql.startswith("count(")
            else {"status": "success",
                  "result": [{"metric": {}, "value": [self.NOW, str(self.NOW - 1)]}]}
            if promql.startswith("min(")
            else {"status": "success", "result": series})
        out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE, self.METRIC, top_n=5)
        self.assertEqual(out["series_total"], 9)
        self.assertEqual(out["series_total_malformed_rows"], 1)
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("series_total_malformed_rows", out["partial_reasons"])

    def test_partly_malformed_timestamp_rows_are_disclosed_even_when_fresh(self):
        series = [self._sample("A", "1")]
        ts_rows = [{"metric": {}, "value": "broken"},
                   {"metric": {}, "value": [self.NOW, str(self.NOW - 1)]}]
        self.pt.query_amp = lambda promql, amp_endpoint=None, region=None: (
            {"status": "success", "result": [{"metric": {}, "value": [self.NOW, "1"]}]}
            if promql.startswith("count(")
            else {"status": "success", "result": ts_rows} if promql.startswith("min(")
            else {"status": "success", "result": series})
        out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE, self.METRIC, top_n=5)
        self.assertEqual(out["observed_at_malformed_rows"], 1, out)
        self.assertIsNotNone(out["observed_at"])
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("observed_at_malformed_rows", out["partial_reasons"])

    def test_value_pair_length_boundaries_are_malformed_not_exceptions(self):
        """[ts, value] 는 정확히 2 원소다 — 길이 0/1/3 은 예외가 아니라 손상이다."""
        for pair in ([], [self.NOW], [self.NOW, "1", "extra"]):
            with self.subTest(length=len(pair)):
                self.queries = []
                self._install_amp(series=[{"metric": {"instance": self.INSTANCE,
                                                      "wait_type": "A"}, "value": pair},
                                          self._sample("GOOD", "7")],
                                  total=2, observed=self.NOW - 1)
                out = self._call(top_n=2)
                self.assertEqual(out["malformed_samples_excluded"], 1, out)
                self.assertEqual([s["labels"]["wait_type"] for s in out["series"]], ["GOOD"])
                self.assertIn("malformed_samples_excluded", out["partial_reasons"])

    def test_single_value_row_length_boundaries_do_not_raise(self):
        """count/timestamp 단일값 행도 길이 1/3 이면 미확인으로 떨어진다(IndexError 금지)."""
        series = [self._sample("A", "1")]
        for pair in ([self.NOW], [self.NOW, "1", "x"]):
            with self.subTest(length=len(pair)):
                self.pt.query_amp = (
                    lambda promql, amp_endpoint=None, region=None, pair=pair: (
                        {"status": "success", "result": [{"metric": {}, "value": pair}]}
                        if promql.startswith("count(")
                        else {"status": "success",
                              "result": [{"metric": {}, "value": [self.NOW,
                                                                  str(self.NOW - 1)]}]}
                        if promql.startswith("min(")
                        else {"status": "success", "result": series}))
                out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE,
                                                       self.METRIC, top_n=1)
                self.assertEqual(out["series_total_malformed_rows"], 1, out)
                self.assertIsNone(out["series_total"])
                self.assertIn("series_total_unverified", out)
                self.assertEqual(out["status"], "PARTIAL", out)
        for pair in ([self.NOW], [self.NOW, str(self.NOW - 1), "x"]):
            with self.subTest(ts_length=len(pair)):
                self.pt.query_amp = (
                    lambda promql, amp_endpoint=None, region=None, pair=pair: (
                        {"status": "success",
                         "result": [{"metric": {}, "value": [self.NOW, "1"]}]}
                        if promql.startswith("count(")
                        else {"status": "success",
                              "result": [{"metric": {}, "value": pair}]}
                        if promql.startswith("min(")
                        else {"status": "success", "result": series}))
                out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE,
                                                       self.METRIC, top_n=1)
                self.assertEqual(out["observed_at_malformed_rows"], 1, out)
                self.assertEqual(out["status"], "NO_DATA")
                self.assertEqual(out["reason"], "unverifiable_source_timestamp")

    # ── 라벨 키/값 경계 ───────────────────────────────────────────────
    def test_mixed_type_label_keys_do_not_raise_and_are_counted(self):
        """섞인 타입 키로 sorted 가 터지지 않고, 미지의 키 이름을 싣지 않는다."""
        self._install_amp(series=[{
            "metric": {"instance": self.INSTANCE, "wait_type": "A", 7: "x",
                       "bad-key!": "y", "": "z"},
            "value": [self.NOW, "3"],
        }], total=1, observed=self.NOW - 1)
        out = self._call(top_n=1)
        self.assertEqual(out["malformed_label_keys"], 3, out)
        self.assertNotIn("bad-key!", out["dropped_label_keys"])
        self.assertEqual(out["series"][0]["labels"]["wait_type"], "A")
        self.assertIn("malformed_label_keys", out["partial_reasons"])

    def test_container_and_boolean_label_values_are_not_stringified(self):
        for bad in ({"nested": "secret"}, ["a", "b"], True, object()):
            with self.subTest(value=type(bad).__name__):
                self.queries = []
                self._install_amp(series=[{
                    "metric": {"instance": self.INSTANCE, "wait_type": bad},
                    "value": [self.NOW, "3"],
                }], total=1, observed=self.NOW - 1)
                out = self._call(top_n=1)
                self.assertEqual(out["malformed_label_values"], 1, out)
                self.assertNotIn("wait_type", out["series"][0]["labels"])
                self.assertIn("malformed_label_values", out["partial_reasons"])
                self.assertNotIn("secret", json.dumps(out, default=str))

    def test_dropped_key_metadata_is_bounded(self):
        extra = {"junk_%03d" % i: "v" for i in range(60)}
        self._install_amp(series=[self._sample("A", "1", extra)],
                          total=1, observed=self.NOW - 1)
        out = self._call(top_n=1)
        cap = self.pt.LABEL_METADATA_KEYS_MAX
        self.assertEqual(len(out["dropped_label_keys"]), cap, out["dropped_label_keys_total"])
        self.assertEqual(out["dropped_label_keys_total"], 60)
        self.assertEqual(out["dropped_label_keys_capped"], 60 - cap)
        self.assertIn("dropped_label_keys_capped", out["partial_reasons"])

    # ── 단일값 응답 손상 ──────────────────────────────────────────────
    def test_malformed_count_rows_do_not_raise_and_stay_unverified(self):
        series = [self._sample("A", "1")]
        self.pt.query_amp = lambda promql, amp_endpoint=None, region=None: (
            {"status": "success", "result": ["nope", {"metric": {}, "value": 5}]}
            if promql.startswith("count(")
            else {"status": "success",
                  "result": [{"metric": {}, "value": [self.NOW, str(self.NOW - 1)]}]}
            if promql.startswith("min(")
            else {"status": "success", "result": series})
        out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE, self.METRIC, top_n=1)
        self.assertEqual(out["series_total_malformed_rows"], 2, out)
        self.assertIsNone(out["series_total"])
        self.assertIn("series_total_unverified", out)
        self.assertEqual(out["status"], "PARTIAL", out)

    def test_malformed_timestamp_rows_are_not_treated_as_fresh(self):
        series = [self._sample("A", "1")]
        self.pt.query_amp = lambda promql, amp_endpoint=None, region=None: (
            {"status": "success", "result": [{"metric": {}, "value": [self.NOW, "1"]}]}
            if promql.startswith("count(")
            else {"status": "success", "result": [{"metric": {}, "value": "broken"}]}
            if promql.startswith("min(")
            else {"status": "success", "result": series})
        out = self.pt.get_engine_label_metrics(self.ENGINE, self.INSTANCE, self.METRIC, top_n=1)
        self.assertEqual(out["observed_at_malformed_rows"], 1, out)
        self.assertEqual(out["status"], "NO_DATA")
        self.assertEqual(out["reason"], "unverifiable_source_timestamp")
        self.assertEqual(out["series"], [])

    def test_early_return_without_exporter_leaf_still_discloses_partial(self):
        """소스 시각 질의가 없는 경로도 부분성 계산을 우회하지 않는다."""
        real_to_canonical = self.pt.to_canonical
        self.addCleanup(setattr, self.pt, "to_canonical", real_to_canonical)
        self.addCleanup(setattr, self.pt, "build_observed_at_query",
                        self.pt.build_observed_at_query)

        def fake_to_canonical(expr, **kwargs):
            canonical, _info = real_to_canonical(expr, **kwargs)
            return canonical, {"leaves": []}

        self.pt.to_canonical = fake_to_canonical
        self.pt.build_observed_at_query = lambda *a, **k: None
        self._install_amp(series=[self._sample("W" * 300, "3")], total=99,
                          observed=self.NOW - 1)
        out = self._call(top_n=1)
        self.assertEqual(out["source_proof"], "not_applicable_no_exporter_leaf")
        self.assertEqual(out["status"], "PARTIAL", out)
        self.assertIn("label_values_truncated", out["partial_reasons"])
        self.assertIn("truncated", out["partial_reasons"])

    def test_registered_surface_exposes_no_endpoint_or_credential_arguments(self):
        spec = self.registry.spec(self.TOOL) if hasattr(self.registry, "spec") else None
        names = {p.name for p in spec.parameters} if spec else None
        if names is None:
            self.skipTest("registry.spec 미제공")
        self.assertEqual(names & {"amp_endpoint", "region", "account_id"}, set(),
                         "읽기 소비 경로에 엔드포인트/계정 인자를 노출하면 안 된다")


class MysqlMdlAdapterRoute(unittest.TestCase):
    """MDL 상세 증거가 어댑터 소비자(evidence/baseline)에서도 닿는지 확인한다.

    레지스트리/MCP 등록만으로는 diagnostic_adapters 를 쓰는 소비자가 같은 증거를
    얻을 수 없었다. DB/드라이버 접근 없이 라우팅과 fail-closed 만 본다.
    """

    CHECK = "get_metadata_lock_waits"

    def setUp(self):
        stubs = {"strands": types.ModuleType("strands")}
        stubs["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
        self._saved = {}
        for name, stub in stubs.items():
            self._saved[name] = sys.modules.get(name)
            sys.modules[name] = stub
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            self._saved.setdefault(name, sys.modules[name])
            del sys.modules[name]
        self.adapters = importlib.import_module("tools.diagnostic_adapters")

    def tearDown(self):
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def test_mysql_route_points_at_the_mdl_detail_tool(self):
        route = self.adapters._ROUTES["mysql"].get(self.CHECK)
        self.assertIsNotNone(route, "MDL 상세 어댑터 라우트가 없다")
        module_name, function_name, rows_key, snapshot_only = route
        self.assertEqual((module_name, function_name, rows_key, snapshot_only),
                         ("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                          "pairs", False))

    def test_routed_function_is_importable_and_callable_without_arguments(self):
        module = importlib.import_module("tools.mysql_diagnostic_tools")
        fn = self.adapters._unwrap(getattr(module, "get_mysql_metadata_lock_detail"))
        self.assertTrue(callable(fn))
        required = [name for name, param in inspect.signature(fn).parameters.items()
                    if param.default is inspect.Parameter.empty]
        self.assertEqual(required, [], "어댑터는 인자 없이 호출한다")

    def test_rows_key_matches_the_tool_payload(self):
        detail = importlib.import_module("tools.mysql_mdl_detail")
        report = detail.build_report(
            None,
            {"status": detail.STATUS_NOT_OBSERVED},
            {"status": detail.STATUS_NOT_OBSERVED, "locks": [], "returned": 0},
            {"status": detail.STATUS_NOT_OBSERVED, "pairs": [], "returned": 0})
        self.assertIn("pairs", report)
        self.assertIsInstance(report["pairs"], list)
        self.assertEqual(report["blocker_determination"], detail.BLOCKER_NOT_DETERMINED)

    def test_adapter_is_fail_closed_without_a_bound_target(self):
        tools_pkg = self.adapters
        api = tools_pkg.get_diagnostic_tools("aurora-mysql", "db-prod-1")
        out = getattr(api, self.CHECK)()
        self.assertIn(out["status"], ("BLOCKED", "ERROR"), out)
        self.assertNotEqual(out.get("reason_code"), "NO_DIRECT_ADAPTER")
        self.assertEqual(out["rows"], [])

    def test_unrouted_check_still_reports_no_direct_adapter(self):
        api = self.adapters.get_diagnostic_tools("mysql", "db-prod-1")
        out = api.get_something_not_routed()
        self.assertEqual(out["status"], "UNSUPPORTED")
        self.assertEqual(out["reason_code"], "NO_DIRECT_ADAPTER")

# <<< end generated (work/add_label_consumer_tests.py) <<<


def _required_filler(spec, skip=frozenset()):
    """해당 파라미터만 검사하도록 나머지 필수 인자를 규격에 맞는 값으로 채운다."""
    out = {}
    for param in spec.parameters:
        if param.name in skip or not param.required:
            continue
        out[param.name] = _placeholder_value(param)
    return out


if __name__ == "__main__":
    unittest.main(verbosity=2)
