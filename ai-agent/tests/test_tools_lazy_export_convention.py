"""tools._LAZY_EXPORTS 의 **실제 런타임 규약**을 제품 수정 없이 측정한다.

이 파일은 `tools/__init__.py` 와 `test_diagnostic_registry.py` 를 바꾸지 않는다.
측정 대상은 "점 표기(dotted) 값이 공개 런타임 해석에서 성립하는가" 하나이며,
성립하면 레지스트리 단정 쪽이 낡은 것이고 제품 결함이 아니라는 근거가 된다.

오프라인 고정:
- 네트워크/드라이버 호출 없음. 서드파티(strands/numpy/psycopg2/...)만 stub 하고
  제품 모듈은 원본 그대로 import 한다(제품 fake 없음).
- 자식 프로세스 없음. sys.modules 는 테스트마다 스냅샷 복원한다.
"""
import ast
import collections
import importlib
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

_THIRD_PARTY_STUBS = ("numpy", "psycopg2", "pymysql", "redis", "requests")


def _declared_exports():
    """원문 파일을 파싱해서 선언표를 읽는다(모듈 import 부작용 없이)."""
    tree = ast.parse((AGENT_ROOT / "tools" / "__init__.py").read_text(encoding="utf-8"))
    node = next(n.value for n in tree.body
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "_LAZY_EXPORTS" for t in n.targets))
    return ast.literal_eval(node)


class ModulesSandbox(unittest.TestCase):
    """sys.modules / sys.path 를 테스트 단위로 되돌린다."""

    def setUp(self):
        self._modules = dict(sys.modules)
        self._path = list(sys.path)
        self.addCleanup(self._restore)
        self.exported = _declared_exports()
        self.assertTrue(self.exported, "_LAZY_EXPORTS 가 비어 있으면 측정 자체가 무의미하다")

    def _restore(self):
        sys.modules.clear()
        sys.modules.update(self._modules)
        sys.path[:] = self._path

    def _stub_third_party(self):
        """서드파티 의존만 최소 stub 한다. 제품 모듈은 건드리지 않는다."""
        sys.modules.pop("strands", None)
        strands = types.ModuleType("strands")
        strands.tool = lambda fn=None, **kw: (fn if fn is not None else (lambda g: g))
        strands.Agent = object
        sys.modules["strands"] = strands
        sys.modules["strands.tools"] = types.ModuleType("strands.tools")
        for name in _THIRD_PARTY_STUBS:
            if importlib.util.find_spec(name) is None:
                sys.modules.setdefault(name, types.ModuleType(name))

    def _fresh_tools(self):
        for key in [k for k in sys.modules if k == "tools" or k.startswith("tools.")]:
            del sys.modules[key]
        return importlib.import_module("tools")


class LazyExportDeclaredForm(ModulesSandbox):

    def test_every_value_is_a_dotted_path_inside_the_tools_package(self):
        for name, value in sorted(self.exported.items()):
            with self.subTest(export=name):
                self.assertIsInstance(value, str)
                self.assertTrue(value.startswith("tools."),
                                "%s: 선언 값이 tools. 로 시작하지 않는다(%r)" % (name, value))
                self.assertEqual(len(value.split(".")), 2,
                                 "%s: 예상 밖 깊이(%r)" % (name, value))

    def test_declared_dotted_module_is_resolvable_but_the_bare_name_is_not(self):
        """런타임 import 가능 여부가 규약을 정한다: 점 표기만 성립한다."""
        for name, value in sorted(self.exported.items()):
            bare = value.split(".")[-1]
            with self.subTest(export=name):
                self.assertIsNotNone(importlib.util.find_spec(value),
                                     "%s: 점 표기 모듈을 찾을 수 없다" % value)
                try:
                    bare_spec = importlib.util.find_spec(bare)
                except (ImportError, ValueError):
                    bare_spec = None
                self.assertIsNone(bare_spec,
                                  "%s: 평평한 이름이 import 가능하면 규약 판단이 흔들린다" % bare)

    def test_bare_module_value_would_break_public_resolution(self):
        """선언 값을 평평한 이름으로 바꾸면 공개 접근이 깨진다는 것을 직접 보인다."""
        self._stub_third_party()
        tools = self._fresh_tools()
        sample = sorted(self.exported.items())[0]
        bare = sample[1].split(".")[-1]
        with mock.patch.dict(tools._LAZY_EXPORTS,
                             {"_probe_bare_form": bare}, clear=False):
            with self.assertRaises(ModuleNotFoundError):
                getattr(tools, "_probe_bare_form")
        with mock.patch.dict(tools._LAZY_EXPORTS,
                             {"_probe_dotted_form": sample[1]}, clear=False):
            with self.assertRaises(AttributeError):
                getattr(tools, "_probe_dotted_form")  # 모듈은 뜨고 이름만 없다


class LazyExportRuntimeResolution(ModulesSandbox):

    def test_every_public_name_resolves_from_its_declared_dotted_module(self):
        """`from tools import X` 공개 경로를 실제로 통과시켜 규약을 확정한다."""
        self._stub_third_party()
        tools = self._fresh_tools()
        for name, value in sorted(self.exported.items()):
            with self.subTest(export=name):
                resolved = getattr(tools, name)
                self.assertIsNotNone(resolved)
                self.assertIn(value, sys.modules,
                              "%s: 선언된 점 표기 모듈이 적재되지 않았다" % name)
                self.assertEqual(sys.modules[value].__name__, value)
                self.assertIs(resolved, getattr(sys.modules[value], name))

    def test_resolution_is_cached_without_reimport(self):
        self._stub_third_party()
        tools = self._fresh_tools()
        name, value = sorted(self.exported.items())[0]
        first = getattr(tools, name)
        with mock.patch.object(importlib, "import_module",
                               side_effect=AssertionError("재import 발생")):
            self.assertIs(getattr(tools, name), first)

    def test_undeclared_name_fails_closed(self):
        self._stub_third_party()
        tools = self._fresh_tools()
        for bogus in ("drop_table", "_LAZY_EXPORTS_MISSING", "os"):
            with self.subTest(name=bogus):
                if bogus in self.exported or bogus in vars(tools):
                    continue
                with self.assertRaises(AttributeError):
                    getattr(tools, bogus)

    def test_importing_the_package_loads_no_tool_module(self):
        """지연 export 의 목적(엔진/드라이버 격리)이 실제로 지켜지는지."""
        self._stub_third_party()
        tools = self._fresh_tools()
        loaded = sorted(k for k in sys.modules if k.startswith("tools."))
        self.assertEqual(loaded, [], "tools 패키지 import 만으로 하위 모듈이 적재된다")
        self.assertEqual(sorted(set(self.exported) & set(vars(tools))), [])

    def test_declared_names_are_covered_by_dunder_all_or_internal(self):
        tools = self._fresh_tools()
        public = set(getattr(tools, "__all__", []))
        self.assertTrue(public, "__all__ 이 비어 있다")
        self.assertTrue(public.issubset(set(tools._LAZY_EXPORTS) | set(vars(tools))),
                        "__all__ 에 선언표/모듈에 없는 이름이 있다")
        self.assertEqual(sorted(public - set(tools._LAZY_EXPORTS) - set(vars(tools))), [])


class LazyExportVersusRegistry(ModulesSandbox):
    """레지스트리 표기와의 대사. 비교는 **완전 경로**로 한다(절단 없음)."""

    def setUp(self):
        super().setUp()
        from diagnostics.registry import load_registry
        self.registry = load_registry()
        self.modules = collections.defaultdict(set)
        for spec in self.registry.list_tools():
            self.modules[spec.function].add(spec.module)

    def test_registry_modules_are_declared_in_the_same_dotted_form(self):
        for function, candidates in sorted(self.modules.items()):
            for candidate in sorted(candidates):
                with self.subTest(tool=function, module=candidate):
                    self.assertTrue(candidate.startswith("tools."),
                                    "%s: 레지스트리 모듈 표기가 점 표기가 아니다" % function)

    def test_shared_names_agree_on_the_full_module_path(self):
        shared = sorted(set(self.modules) & set(self.exported))
        self.assertTrue(shared, "레지스트리와 지연 export 의 교집합이 비었다")
        for function in shared:
            candidates = self.modules[function]
            if len(candidates) > 1:
                continue
            with self.subTest(tool=function):
                self.assertEqual(self.exported[function], sorted(candidates)[0],
                                 "%s: 완전 경로 비교에서 갈라졌다" % function)

    def test_multi_engine_duplicate_keeps_one_legacy_public_name(self):
        for function, candidates in sorted(self.modules.items()):
            if len(candidates) > 1:
                with self.subTest(tool=function):
                    self.assertIn(function, self.exported)

    def test_registry_only_functions_are_not_reachable_as_flat_tools_names(self):
        """레지스트리 전용 도구는 레지스트리 이름으로만 호출된다(설계 사실 고정)."""
        self._stub_third_party()
        tools = self._fresh_tools()
        registry_only = sorted(f for f, c in self.modules.items()
                               if len(c) == 1 and f not in self.exported)
        self.assertTrue(registry_only,
                        "레지스트리 전용 도구가 하나도 없다면 이 사실 고정은 무의미하다")
        for function in registry_only[:5]:
            with self.subTest(tool=function):
                with self.assertRaises(AttributeError):
                    getattr(tools, function)
        for function in registry_only:
            with self.subTest(tool=function):
                self.assertIsNotNone(self.registry.spec(
                    next(s.name for s in self.registry.list_tools()
                         if s.function == function)))


if __name__ == "__main__":
    unittest.main()
