"""tools/diagnostic_adapters.py 계약 시험 — 네트워크/드라이버/AWS 없이 가짜 도구로만 본다.

보는 것
* 라우트 표가 소비자 계약과 글자 단위로 같은지
* 바인딩 없으면 도구 모듈을 **import 조차** 하지 않고 BLOCKED 인지
* 라우트 없는 체크가 UNSUPPORTED/NO_DIRECT_ADAPTER 인지
* 어댑터가 도구에 인자를 하나도 넘기지 않는지(opt-in 을 켜지 않는다)
* 오류/거부/opt-in 을 빈 성공(0 행 OK)으로 바꾸지 않는지
* 행 상한 초과를 지우지 않고 truncated 로 공시하는지
* source 가 선언값 복사가 아니라 실제 해석된 모듈/함수에서 조립되는지
"""
from __future__ import annotations

import importlib
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
if AGENT_ROOT not in sys.path:
    sys.path.insert(0, AGENT_ROOT)


def _fresh_adapters():
    for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
        del sys.modules[name]
    return importlib.import_module("tools.diagnostic_adapters")


class _FakeGuard(types.ModuleType):
    def __init__(self, target):
        super().__init__("security.action_guard")
        self.current_target = lambda: target


class AdapterContract(unittest.TestCase):
    MYSQL_CHECK = "get_metadata_lock_waits"

    def setUp(self):
        self._saved = dict(sys.modules)
        stub = types.ModuleType("strands")
        stub.tool = lambda f=None, **kw: (f if f else (lambda g: g))
        sys.modules["strands"] = stub
        self.adapters = _fresh_adapters()
        self.calls = []

    def tearDown(self):
        for name in [m for m in list(sys.modules) if m == "tools" or m.startswith("tools.")]:
            del sys.modules[name]
        sys.modules.clear()
        sys.modules.update(self._saved)

    # ── 준비 도구 ────────────────────────────────────────────────────────────
    def _install_fake_tool(self, module_name, function_name, payload):
        module = types.ModuleType("tools.%s" % module_name)

        def fake(*args, **kwargs):
            self.calls.append((module_name, function_name, args, kwargs))
            if isinstance(payload, Exception):
                raise payload
            return payload

        fake.__name__ = function_name
        fake.__module__ = "tools.%s" % module_name
        setattr(module, function_name, fake)
        sys.modules["tools.%s" % module_name] = module
        return module

    def _bind(self, target={"db_identifier": "db-prod-1", "engine": "mysql"}):
        sys.modules["security.action_guard"] = _FakeGuard(target)

    def _unbind(self):
        sys.modules["security.action_guard"] = _FakeGuard(None)

    def _api(self, engine="aurora-mysql"):
        return self.adapters.get_diagnostic_tools(engine, "db-prod-1")

    # ── 라우트 표 ───────────────────────────────────────────────────────────
    def test_mysql_route_is_the_mdl_detail_tool(self):
        self.assertEqual(self.adapters._ROUTES["mysql"][self.MYSQL_CHECK],
                         ("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                          "pairs", False))

    def test_valkey_routes_point_at_the_readonly_evidence_module(self):
        routes = self.adapters._ROUTES["valkey"]
        self.assertEqual(routes["get_memory_info"],
                         ("redis_readonly_evidence", "get_redis_runtime_evidence",
                          "rows", True))
        self.assertEqual(routes["get_replication_status"],
                         ("redis_readonly_evidence", "get_redis_runtime_evidence",
                          "rows", True))
        self.assertEqual(routes["get_client_list"],
                         ("redis_readonly_evidence", "get_redis_client_evidence",
                          "rows", False))

    def test_every_route_target_is_on_the_read_only_allowlist(self):
        for engine, routes in self.adapters._ROUTES.items():
            for check, (module_name, function_name, _rows, _snap) in routes.items():
                with self.subTest(engine=engine, check=check):
                    self.assertIn(function_name,
                                  self.adapters._READ_ONLY_ALLOWLIST.get(module_name, ()))

    def test_route_outside_the_allowlist_is_refused_without_import(self):
        self._bind()
        saved = self.adapters._ROUTES["mysql"][self.MYSQL_CHECK]
        self.adapters._ROUTES["mysql"][self.MYSQL_CHECK] = ("db_action_tools", "kill_session",
                                                            "rows", False)
        try:
            out = getattr(self._api(), self.MYSQL_CHECK)()
        finally:
            self.adapters._ROUTES["mysql"][self.MYSQL_CHECK] = saved
        self.assertEqual(out["status"], "UNSUPPORTED")
        self.assertEqual(out["reason_code"], "MODULE_NOT_ALLOWLISTED")
        self.assertEqual(out["rows"], [])
        self.assertNotIn("tools.db_action_tools", sys.modules)

    # ── 바인딩 ─────────────────────────────────────────────────────────────
    def test_unbound_target_blocks_before_the_tool_module_is_imported(self):
        self._unbind()
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "NO_BOUND_TARGET")
        self.assertEqual(out["rows"], [])
        self.assertNotEqual(out["reason_code"], "NO_DIRECT_ADAPTER")
        self.assertNotIn("tools.mysql_diagnostic_tools", sys.modules)
        self.assertEqual(self.calls, [])

    def test_binding_source_failure_is_not_read_as_no_target(self):
        sys.modules.pop("security.action_guard", None)
        broken = types.ModuleType("security.action_guard")
        sys.modules["security.action_guard"] = broken  # current_target 없음
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "TARGET_BINDING_UNAVAILABLE")
        self.assertEqual(out["rows"], [])

    # ── 라우트 없음 ─────────────────────────────────────────────────────────
    def test_unrouted_check_reports_no_direct_adapter(self):
        self._bind()
        out = self._api("mysql").get_something_not_routed()
        self.assertEqual(out["status"], "UNSUPPORTED")
        self.assertEqual(out["reason_code"], "NO_DIRECT_ADAPTER")
        self.assertEqual(out["rows"], [])
        self.assertIn(self.MYSQL_CHECK, out["detail"]["available_checks"])

    def test_unknown_engine_has_no_checks_and_says_so(self):
        self._bind()
        api = self.adapters.get_diagnostic_tools("cassandra", "db-prod-1")
        self.assertEqual(api.available_checks(), [])
        out = api.get_memory_info()
        self.assertEqual((out["status"], out["reason_code"]),
                         ("UNSUPPORTED", "NO_DIRECT_ADAPTER"))

    # ── 호출 규약 ───────────────────────────────────────────────────────────
    def test_tool_is_called_with_no_arguments_at_all(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "OK", "pairs": [{"waiter_thread_id": 7}],
                                 "observed_at": "2026-11-05T12:00:00+00:00"})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "OK")
        self.assertEqual(self.calls, [("mysql_diagnostic_tools",
                                       "get_mysql_metadata_lock_detail", (), {})])
        self.assertEqual(out["opt_in_arguments_passed"], [])
        self.assertEqual(out["rows"], [{"waiter_thread_id": 7}])
        self.assertEqual(out["source"],
                         "tools.mysql_diagnostic_tools.get_mysql_metadata_lock_detail")

    def test_caller_arguments_are_refused_instead_of_being_forwarded(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "OK", "pairs": []})
        out = getattr(self._api(), self.MYSQL_CHECK)(include_sql=True)
        self.assertEqual(out["status"], "INVALID_ARGUMENT")
        self.assertEqual(out["reason_code"], "ADAPTER_TAKES_NO_ARGUMENTS")
        self.assertEqual(self.calls, [])

    # ── 결측/오류를 0 으로 바꾸지 않는다 ───────────────────────────────────
    def test_opt_in_required_is_passed_through_not_enabled(self):
        self._bind({"db_identifier": "prod-valkey-1", "engine": "valkey"})
        self._install_fake_tool("redis_readonly_evidence", "get_redis_client_evidence",
                                {"status": "OPT_IN_REQUIRED",
                                 "reason_code": "CLIENT_LIST_OPT_IN_REQUIRED",
                                 "rows": [], "count_semantics": "NOT_A_COUNT_METRIC"})
        out = self.adapters.get_diagnostic_tools("valkey", "prod-valkey-1").get_client_list()
        self.assertEqual(out["status"], "OPT_IN_REQUIRED")
        self.assertEqual(out["reason_code"], "CLIENT_LIST_OPT_IN_REQUIRED")
        self.assertEqual(out["rows"], [])
        self.assertEqual(self.calls[0][3], {})

    def test_permission_denied_keeps_its_status_and_reason(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "PERMISSION_DENIED",
                                 "reason_code": "PS_SELECT_DENIED", "pairs": []})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "PERMISSION_DENIED")
        self.assertEqual(out["reason_code"], "PS_SELECT_DENIED")
        self.assertEqual(out["rows"], [])
        self.assertNotEqual(out["count"], 0)

    def test_tool_exception_becomes_error_not_empty_success(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                RuntimeError("boom"))
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "ERROR")
        self.assertEqual(out["reason_code"], "TOOL_RAISED")
        self.assertEqual(out["detail"]["error"], "RuntimeError")
        self.assertEqual(out["rows"], [])

    def test_missing_rows_key_is_an_error_not_zero_rows(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "OK", "locks": []})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "ERROR")
        self.assertEqual(out["reason_code"], "ROWS_KEY_MISSING")
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["detail"]["expected_rows_key"], "pairs")

    def test_non_mapping_payload_and_unknown_status_are_errors(self):
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                ["not", "a", "mapping"])
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual((out["status"], out["reason_code"]),
                         ("ERROR", "PAYLOAD_NOT_A_MAPPING"))
        sys.modules.pop("tools.mysql_diagnostic_tools")
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "GREEN", "pairs": []})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual((out["status"], out["reason_code"]), ("ERROR", "UNKNOWN_STATUS"))

    # ── 상한 ────────────────────────────────────────────────────────────────
    def test_row_cap_is_disclosed_not_silently_dropped(self):
        self._bind()
        rows = [{"i": i} for i in range(self.adapters._MAX_ROWS + 5)]
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "OK", "pairs": rows})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "TRUNCATED")
        self.assertEqual(out["reason_code"], "ROW_CAP_APPLIED")
        self.assertTrue(out["truncated"])
        self.assertEqual(len(out["rows"]), self.adapters._MAX_ROWS)
        self.assertEqual(out["rows_total"], len(rows))
        self.assertEqual(out["detail"]["row_cap"], self.adapters._MAX_ROWS)

    # ── source 정합 ─────────────────────────────────────────────────────────
    def test_source_mismatch_is_reported_instead_of_trusting_the_declaration(self):
        self._bind()
        module = self._install_fake_tool("mysql_diagnostic_tools",
                                         "get_mysql_metadata_lock_detail",
                                         {"status": "OK", "pairs": []})
        getattr(module, "get_mysql_metadata_lock_detail").__name__ = "something_else"
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual((out["status"], out["reason_code"]), ("ERROR", "SOURCE_MISMATCH"))
        self.assertEqual(out["declared_source"],
                         "tools.mysql_diagnostic_tools.get_mysql_metadata_lock_detail")
        self.assertNotEqual(out["source"], out["declared_source"])

    def test_count_semantics_never_fabricates_a_count(self):
        self._bind({"db_identifier": "prod-valkey-1", "engine": "valkey"})
        self._install_fake_tool("redis_readonly_evidence", "get_redis_runtime_evidence",
                                {"status": "OK", "rows": [{"run_id": "abc"}],
                                 "observed_at": "2026-11-05T12:00:00+00:00",
                                 "count_semantics": "NOT_A_COUNT_METRIC"})
        out = self.adapters.get_diagnostic_tools("valkey", "prod-valkey-1").get_memory_info()
        self.assertEqual(out["status"], "OK")
        self.assertIsNone(out["count"])
        self.assertEqual(out["count_semantics"], "NOT_A_COUNT_METRIC")
        self.assertEqual(out["observed_at"], "2026-11-05T12:00:00+00:00")
        self.assertTrue(out["snapshot_only"])
        self.assertEqual(out["source"],
                         "tools.redis_readonly_evidence.get_redis_runtime_evidence")

    def test_unwrap_returns_the_underlying_callable(self):
        def inner():
            return {"status": "OK", "pairs": []}
        inner.__module__ = "tools.mysql_diagnostic_tools"
        wrapper = lambda *a, **k: inner(*a, **k)
        wrapper.__wrapped__ = inner
        self.assertIs(self.adapters._unwrap(wrapper), inner)
        self.assertIs(self.adapters._unwrap(inner), inner)



class ReadOnlyVerificationIsFailClosed(AdapterContract):
    """등록 기준 읽기 전용 대조가 성립하지 않으면 도구를 호출하지 않는다.

    이전 구현은 `read_only is False` 만 막고 None(레지스트리 적재 실패/예외)을 통과시켜
    도구를 실제로 호출했다(fail-open). 아래는 그 회귀를 되살리면 반드시 깨지는 반증 시험이다.
    """

    SENSITIVE = "manifest open failed: password=hunter2 arn:aws:iam::123456789012:role/x"

    def _broken_registry(self, exc):
        module = types.ModuleType("diagnostics")

        def load_registry():
            raise exc

        module.load_registry = load_registry
        sys.modules["diagnostics"] = module

    def test_registry_load_failure_blocks_before_import_and_before_call(self):
        self._bind()
        self._broken_registry(RuntimeError(self.SENSITIVE))
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "READ_ONLY_UNVERIFIED")
        self.assertEqual(out["rows"], [])
        self.assertEqual(self.calls, [], "검증 실패인데 도구가 호출됐다")
        self.assertNotIn("tools.mysql_diagnostic_tools", sys.modules,
                         "검증 실패인데 도구 모듈이 import 됐다")

    def test_verification_failure_detail_names_the_error_type_only(self):
        self._bind()
        self._broken_registry(RuntimeError(self.SENSITIVE))
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual((out.get("detail") or {}).get("registry"), "RuntimeError")
        rendered = repr(out)
        self.assertNotIn("hunter2", rendered)
        self.assertNotIn("arn:aws:iam", rendered)
        self.assertNotIn("password", rendered)

    def test_unregistered_function_is_blocked_not_merely_annotated(self):
        self._bind()
        module = types.ModuleType("diagnostics")
        module.load_registry = lambda: types.SimpleNamespace(list_tools=lambda: [])
        sys.modules["diagnostics"] = module
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "NOT_READ_ONLY")
        self.assertEqual((out.get("detail") or {}).get("registry"), "NOT_REGISTERED")
        self.assertEqual(self.calls, [])
        self.assertNotIn("tools.mysql_diagnostic_tools", sys.modules)

    def test_write_tool_registration_is_blocked(self):
        self._bind()
        spec = types.SimpleNamespace(function="get_mysql_metadata_lock_detail",
                                     module="tools.mysql_diagnostic_tools",
                                     read_only=False)
        module = types.ModuleType("diagnostics")
        module.load_registry = lambda: types.SimpleNamespace(list_tools=lambda: [spec])
        sys.modules["diagnostics"] = module
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["reason_code"], "NOT_READ_ONLY")
        self.assertEqual(self.calls, [])
        self.assertNotIn("tools.mysql_diagnostic_tools", sys.modules)

    def test_verified_read_only_path_still_returns_rows(self):
        """통과 경로는 그대로다 — fail-closed 가 정상 조회를 막지 않는다."""
        self._bind()
        self._install_fake_tool("mysql_diagnostic_tools", "get_mysql_metadata_lock_detail",
                                {"status": "OK", "pairs": [{"waiter": 1}]})
        out = getattr(self._api(), self.MYSQL_CHECK)()
        self.assertEqual(out["status"], "OK")
        self.assertIs(out["read_only_verified"], True)
        self.assertEqual(out["rows"], [{"waiter": 1}])
        self.assertEqual(len(self.calls), 1)

    def test_verification_runs_before_the_tool_module_is_imported(self):
        """검증 호출 시점이 import 보다 앞인지 순서로 고정한다."""
        self._bind()
        order = []
        real_verify = self.adapters._verify_read_only

        def spy(module_name, function_name):
            order.append("verify")
            return real_verify(module_name, function_name)

        self.adapters._verify_read_only = spy
        real_import = self.adapters.importlib.import_module

        def spy_import(name, *a, **kw):
            if name.startswith("tools."):
                order.append("import")
            return real_import(name, *a, **kw)

        self.adapters.importlib = types.SimpleNamespace(import_module=spy_import)
        try:
            self._install_fake_tool("mysql_diagnostic_tools",
                                    "get_mysql_metadata_lock_detail",
                                    {"status": "OK", "pairs": []})
            getattr(self._api(), self.MYSQL_CHECK)()
        finally:
            self.adapters._verify_read_only = real_verify
            self.adapters.importlib = importlib
        self.assertEqual(order[:2], ["verify", "import"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
