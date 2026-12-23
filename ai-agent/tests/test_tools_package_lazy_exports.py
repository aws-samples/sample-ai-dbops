"""tools 패키지 공개 export 의 지연 해석(PEP 562) 계약 — 오프라인 mock 전용.

배경: 이전 __init__ 은 모든 tool 모듈을 즉시 import 했고, 그래서 `tools` 를 건드리는
것만으로 모든 엔진 드라이버와 쓰기(action) 모듈이 적재됐다. 이 시험은 그 격리 회귀를
고정한다.

이 시험이 보장하는 것
  1. 패키지 import 만으로는 어떤 엔진/드라이버/action 모듈도 적재되지 않는다.
  2. 공개 이름 집합(__all__)과 선언 모듈 매핑(_LAZY_EXPORTS)이 서로 정확히 일치하고,
     중복이 없고, dir() 로 보인다.
  3. 각 공개 이름은 **선언된 모듈 소스에 실제로 정의**되어 있다(ast 로만 확인, import 없음).
  4. 이름 해석은 선언 모듈 **하나만** 건드린다(가짜 모듈 sentinel 로 확인).
  5. registry 기본 importer 경로로 PostgreSQL tool 을 resolve 하면 그 대상 모듈만
     적재되고 action/다른 엔진 모듈은 적재되지 않는다.
  6. 기존 호출부 형태(`from tools import <이름>`, `from tools import <서브모듈>`)가
     동일하게 동작하고, 미선언 이름은 AttributeError 로 닫힌다.
  7. 패키지는 모듈 수준에서 어떤 tool 함수도 호출하지 않고, action 이름은 여전히
     action 모듈로만 해석되며 그 모듈의 security.action_guard 사용은 그대로다.

이 시험이 보장하지 않는 것: 실제 tool 함수 동작·실 DB/AWS 접근(호출하지 않는다),
action 실행 승인 경로의 런타임 동작, 미설치 의존(numpy/requests 등)의 실제 import.
"""

import ast
import contextlib
import importlib
import json
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _AGENT_ROOT not in sys.path:
    sys.path.insert(0, _AGENT_ROOT)

DRIVER_ROOTS = ("psycopg2", "pymysql", "boto3", "botocore", "numpy", "requests",
                "redis", "valkey", "oracledb", "cx_Oracle", "pyodbc", "strands")
PACKAGE_MODULES = ("tools", "diagnostics")


class _ImportRecorder:
    """드라이버 import 시도를 기록하고 거부한다(설치 여부와 무관하게 동일 결과)."""

    def __init__(self, blocked):
        self.blocked = tuple(blocked)
        self.attempts = []

    def find_module(self, fullname, path=None):  # pragma: no cover - 구버전 호환
        return self.find_spec(fullname, path)

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self.blocked:
            self.attempts.append(fullname)
            raise ImportError("blocked by offline driver isolation test: %s" % fullname)
        return None


def _drop_package_modules():
    dropped = {}
    for name in list(sys.modules):
        root = name.split(".")[0]
        if root in PACKAGE_MODULES:
            dropped[name] = sys.modules.pop(name)
    return dropped


@contextlib.contextmanager
def _fresh_packages(blocked=(), injected=None):
    """tools/diagnostics 를 깨끗한 상태로 다시 import 할 수 있게 한다."""
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    recorder = _ImportRecorder(blocked)
    _drop_package_modules()
    if blocked:
        sys.meta_path.insert(0, recorder)
    for name, module in (injected or {}).items():
        sys.modules[name] = module
    try:
        yield recorder
    finally:
        if blocked and recorder in sys.meta_path:
            sys.meta_path.remove(recorder)
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path


def _loaded_tool_submodules():
    return sorted(n for n in sys.modules if n.startswith("tools."))


def _module_source_path(module_name):
    return os.path.join(_AGENT_ROOT, *module_name.split(".")) + ".py"


def _toplevel_names(path):
    tree = ast.parse(open(path, "r", encoding="utf-8").read(), filename=path)
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


def _declared_tool_imports(module_name, seen=None):
    """소스가 선언한 tools.* 의존을 ast 로만 따라간다(import 없음).

    같은 엔진의 helper 모듈(예: db_diagnostic_tools -> pg_native_bounded)은 대상 모듈이
    스스로 선언한 의존이므로 '대상 범위'에 든다. 다른 엔진이나 action 모듈이 끌려오는
    것과는 구분해야 한다.
    """
    seen = set() if seen is None else seen
    if module_name in seen:
        return seen
    seen.add(module_name)
    path = _module_source_path(module_name)
    if not os.path.isfile(path):
        return seen
    tree = ast.parse(open(path, "r", encoding="utf-8").read(), filename=path)
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Import):
            targets = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "tools":
                targets = ["tools." + a.name for a in node.names]
            else:
                targets = [node.module]
        for target in targets:
            if target.startswith("tools.") and os.path.isfile(_module_source_path(target)):
                _declared_tool_imports(target, seen)
    return seen


def _install_driver_stubs():
    """드라이버/보안 모듈 스텁. 실제 연결·자격증명 경로를 쓰지 않기 위한 것."""
    for name in ("boto3", "psycopg2", "strands"):
        sys.modules.setdefault(name, types.ModuleType(name))
    pg = sys.modules["psycopg2"]
    if not hasattr(pg, "extensions"):
        ext = types.ModuleType("psycopg2.extensions")
        ext.connection = type("_Conn", (), {})
        pg.extensions = ext
        sys.modules["psycopg2.extensions"] = ext
    if not hasattr(pg, "extras"):
        extras = types.ModuleType("psycopg2.extras")
        extras.RealDictCursor = object
        pg.extras = extras
        sys.modules["psycopg2.extras"] = extras
    if not hasattr(pg, "sql"):
        pgsql = types.ModuleType("psycopg2.sql")
        pgsql.SQL = pgsql.Identifier = lambda *a, **kw: None
        pg.sql = pgsql
        sys.modules["psycopg2.sql"] = pgsql
    if not hasattr(pg, "connect"):
        pg.connect = lambda *a, **kw: None
    if not hasattr(pg, "Error"):
        pg.Error = type("Error", (Exception,), {})
    if not hasattr(sys.modules["strands"], "tool"):
        sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
    for pkg, attrs in (
        ("security", []),
        ("security.sql_validator", ["check_sql_injection", "validate_identifier",
                                    "validate_single_read_query"]),
        ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                                   "resolve_credential", "verify_connected_host"]),
    ):
        module = sys.modules.get(pkg) or types.ModuleType(pkg)
        for attr in attrs:
            if not hasattr(module, attr):
                setattr(module, attr, (lambda *a, **kw: None) if attr[0].islower()
                        else type(attr, (Exception,), {}))
        sys.modules[pkg] = module
        if "." in pkg:
            parent, child = pkg.rsplit(".", 1)
            setattr(sys.modules[parent], child, module)


class PackageImportIsEngineFree(unittest.TestCase):
    def test_importing_tools_loads_no_driver_and_no_tool_module(self):
        with _fresh_packages(blocked=DRIVER_ROOTS) as recorder:
            tools = importlib.import_module("tools")
            self.assertEqual(recorder.attempts, [],
                             "패키지 import 가 드라이버를 건드렸다: %s" % recorder.attempts)
            self.assertEqual(_loaded_tool_submodules(), [],
                             "패키지 import 가 tool 모듈을 적재했다")
            self.assertTrue(hasattr(tools, "__all__"))
            self.assertTrue(hasattr(tools, "_LAZY_EXPORTS"))

    def test_public_name_set_is_unchanged_and_fully_mapped(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            tools = importlib.import_module("tools")
            exports = list(tools.__all__)
            lazy = dict(tools._LAZY_EXPORTS)
            self.assertEqual(len(set(exports)), len(exports), "__all__ 에 중복이 있다")
            self.assertEqual(set(exports), set(lazy),
                             "공개 이름 집합이 지연 매핑과 다르다")
            self.assertTrue(set(exports).issubset(set(dir(tools))))
            for name, module_name in lazy.items():
                self.assertTrue(module_name.startswith("tools."), (name, module_name))
                self.assertTrue(os.path.isfile(_module_source_path(module_name)),
                                (name, module_name))

    def test_module_level_body_calls_no_tool_function(self):
        path = _module_source_path("tools.__init__")
        tree = ast.parse(open(path, "r", encoding="utf-8").read(), filename=path)
        allowed = (ast.Expr, ast.Assign, ast.FunctionDef)
        for node in tree.body:
            self.assertIsInstance(node, allowed, ast.dump(node)[:120])
            if isinstance(node, ast.Expr):
                self.assertIsInstance(node.value, ast.Constant, "docstring 외 표현식이 있다")
            if isinstance(node, ast.Assign):
                for sub in ast.walk(node.value):
                    self.assertNotIsInstance(sub, ast.Call, "패키지 본문에서 호출이 일어난다")


class LazyNamesResolveFromTheDeclaredModule(unittest.TestCase):
    def test_every_export_is_defined_in_its_declared_module_source(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            lazy = dict(importlib.import_module("tools")._LAZY_EXPORTS)
        missing = []
        for name, module_name in sorted(lazy.items()):
            if name not in _toplevel_names(_module_source_path(module_name)):
                missing.append("%s: %s" % (module_name, name))
        self.assertEqual(missing, [], "선언 모듈 소스에 없는 공개 이름")

    def test_resolution_touches_only_the_declared_module(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            lazy = dict(importlib.import_module("tools")._LAZY_EXPORTS)
        for name, module_name in sorted(lazy.items()):
            sentinel = object()
            fake = types.ModuleType(module_name)
            setattr(fake, name, sentinel)
            with _fresh_packages(blocked=DRIVER_ROOTS, injected={module_name: fake}):
                tools = importlib.import_module("tools")
                self.assertIs(getattr(tools, name), sentinel, name)
                self.assertEqual(_loaded_tool_submodules(), [module_name], name)
                self.assertIs(getattr(tools, name), sentinel, name)

    def test_unknown_attribute_fails_closed(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            tools = importlib.import_module("tools")
            for bogus in ("definitely_not_a_tool", "kill_everything", "_secret"):
                with self.assertRaises(AttributeError):
                    getattr(tools, bogus)

    def test_missing_dependency_is_not_swallowed(self):
        with _fresh_packages(blocked=DRIVER_ROOTS) as recorder:
            tools = importlib.import_module("tools")
            name, module_name = sorted(tools._LAZY_EXPORTS.items())[0]
            recorder.blocked = recorder.blocked + (module_name.split(".")[0],)
            with self.assertRaises(ImportError):
                getattr(tools, name)


class RegistryDefaultImporterStaysOnTarget(unittest.TestCase):
    def test_resolve_loads_only_the_manifest_module(self):
        with _fresh_packages():
            _install_driver_stubs()
            registry = importlib.import_module("diagnostics").load_registry()
            func = registry.resolve("postgresql.get_index_bloat")
            self.assertTrue(callable(func))
            self.assertEqual(getattr(func, "__name__", ""), "get_index_bloat")
            loaded = _loaded_tool_submodules()
            target = "tools.db_diagnostic_tools"
            self.assertIn(target, loaded)
            allowed = _declared_tool_imports(target)
            self.assertEqual([m for m in loaded if m not in allowed], [], loaded)
            self.assertNotIn("tools.db_action_tools", loaded)

    def test_second_engine_module_is_not_pulled_in(self):
        with _fresh_packages():
            _install_driver_stubs()
            registry = importlib.import_module("diagnostics").load_registry()
            registry.resolve("postgresql.get_pg_stat_activity")
            for forbidden in ("tools.db_action_tools", "tools.prometheus_tools",
                              "tools.mysql_diagnostic_tools", "tools.cloudwatch_tools",
                              "tools.dynamodb_diagnostic_tools", "tools.oracle_diagnostic_tools"):
                self.assertNotIn(forbidden, sys.modules, forbidden)


def _legacy_from_tools_import_public_names():
    """레거시 호출부와 같은 `from tools import ...` 문을 실제로 실행해 이름공간으로 돌려준다."""
    from tools import get_index_bloat, get_pg_stat_activity
    return {"get_index_bloat": get_index_bloat, "get_pg_stat_activity": get_pg_stat_activity}


def _legacy_from_tools_import_submodule():
    """`from tools import <submodule>` 문을 그대로 실행한다."""
    from tools import diagnostic_observation
    return {"diagnostic_observation": diagnostic_observation}


class LegacyCallSitesKeepWorking(unittest.TestCase):
    def test_from_tools_import_public_name(self):
        with _fresh_packages():
            _install_driver_stubs()
            namespace = _legacy_from_tools_import_public_names()
            direct = importlib.import_module("tools.db_diagnostic_tools")
            self.assertIs(namespace["get_index_bloat"], direct.get_index_bloat)
            self.assertIs(namespace["get_pg_stat_activity"], direct.get_pg_stat_activity)
            self.assertNotIn("tools.db_action_tools", sys.modules)

    def test_from_tools_import_submodule_still_resolves(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            namespace = _legacy_from_tools_import_submodule()
            self.assertTrue(hasattr(namespace["diagnostic_observation"], "__file__"))
            self.assertEqual(_loaded_tool_submodules(), ["tools.diagnostic_observation"])


class ActionPathIsNotWidened(unittest.TestCase):
    ACTION_MODULE = "tools.db_action_tools"

    def test_action_names_still_map_to_the_action_module_only(self):
        with _fresh_packages(blocked=DRIVER_ROOTS):
            lazy = dict(importlib.import_module("tools")._LAZY_EXPORTS)
        for name in ("create_index", "run_analyze", "run_vacuum",
                     "reindex_concurrently", "kill_session"):
            self.assertEqual(lazy.get(name), self.ACTION_MODULE, name)
        self.assertEqual(sorted(n for n, m in lazy.items() if m == self.ACTION_MODULE),
                         ["create_index", "kill_session", "reindex_concurrently",
                          "run_analyze", "run_vacuum"])

    def test_action_module_still_imports_its_guard(self):
        source = open(_module_source_path(self.ACTION_MODULE), "r", encoding="utf-8").read()
        self.assertIn("security.action_guard", source)

    def test_package_code_never_touches_security_or_action_modules(self):
        """주석이 아니라 **실행되는 코드**에 가드/액션 참조가 없음을 ast 로 확인한다."""
        path = _module_source_path("tools.__init__")
        tree = ast.parse(open(path, "r", encoding="utf-8").read(), filename=path)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertEqual([m for m in imported if m.split(".")[0] in ("security", "tools")], [],
                         "패키지 코드가 가드/도구 모듈을 직접 import 한다: %s" % imported)
        self.assertEqual(sorted(set(imported)), ["importlib"], imported)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Name, ast.Attribute)):
                rendered = ast.unparse(node)
                self.assertNotIn("action_guard", rendered)
                self.assertNotIn("require_approval", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
