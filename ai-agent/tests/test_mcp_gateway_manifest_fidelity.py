"""MCP Gateway 선언이 manifest/소스와 **의미상** 맞는지 본다.

기존 McpGatewayParity(test_diagnostic_registry.py) 는 이름 집합·read_only·
bound target/opt-in 플래그 일치를 고정한다. 이 파일은 그 위에 다음만 더한다.

- source 가 실제 파일이고 그 파일이 그 이름의 함수를 **정의**하는가(명목 고정 금지)
- description/source 가 manifest 원문과 같은가(자체 창작 문구 금지)
- 선언이 놓인 섹션이 등록 엔진과 맞는가
- 쓰기(action) 도구가 섞여 들어오지 않는가
- opt_in_parameters 가 manifest 파라미터에서 파생된 것인가(임의 추가 금지)

오프라인: 네트워크/드라이버/자식 프로세스 없음. 파일 읽기와 레지스트리 적재만.
"""
import ast
import os
import sys
import unittest
from pathlib import Path

AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

_ALLOWED_KEYS = {"name", "description", "source", "read_only",
                 "requires_bound_target", "opt_in_parameters"}
_SECTION_FOR_ENGINE = {"valkey_redis": "elasticache", "workshop": "common"}
_PLACEHOLDER = ("TODO", "TBD", "FIXME", "example.com", "placeholder", "XXX")

# 복구(2026-11-05) 이전부터 수작성 문구를 쓰던 선언들. manifest 원문과 글자가 다르다.
# 문구를 임의로 덮어쓰지 않고(소유 범위 밖 기존 표현 보존) 신규 선언만 원문과 일치하도록
# 고정한다. 이 집합은 늘어나서는 안 되는 ratchet 이다(edition 합집합).
_LEGACY_WORDING = frozenset({
    "analyze_log_error_trend", "diagnose_workshop_case",
    "get_dynamodb_contributor_insights", "get_dynamodb_gsi_metrics",
    "get_dynamodb_table_metrics", "get_elasticache_cloudwatch_metrics",
    "get_elasticache_engine_log", "get_elasticache_node_metrics",
    "get_elasticache_slow_log", "get_innodb_status_summary",
    "get_largest_tables", "get_locking_details", "get_locks",
    "get_mysql_error_log", "get_mysql_purge_session_evidence",
    "get_mysql_slow_query_log", "get_odb_vm_cluster_metrics",
    "get_oracle_alert_log", "get_oracle_cloudwatch_metrics",
    "get_oracle_db_load", "get_oracle_top_sql", "get_pg_stat_activity",
    "get_pg_stat_statements", "get_pg_vacuum_horizon_sessions",
    "get_postgresql_lock_log", "get_postgresql_slow_query_log",
    "get_sqlserver_cloudwatch_metrics", "get_sqlserver_db_load",
    "get_sqlserver_error_log", "get_sqlserver_top_sql",
    "get_sqlserver_wait_events", "get_top_queries", "get_unused_indexes",
    "list_dynamodb_tables", "list_elasticache_clusters", "list_mysql_instances",
    "list_odb_instances", "list_rds_oracle_instances",
    "list_rds_sqlserver_instances", "list_workshop_diagnostic_cases",
})


def _manifest_source(spec):
    """manifest 의 source 는 repo 기준 경로다. edition 접두어만 벗긴다."""
    source = spec.source
    for prefix in ("ai-agent/", "ai-agent\\"):
        if source.startswith(prefix):
            return source[len(prefix):]
    return source


class GatewayManifestFidelity(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        try:
            import yaml
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("PyYAML 없음")
        path = AGENT_ROOT / "mcp-gateway" / "mcp_gateway_config.yaml"
        if not path.is_file():
            raise unittest.SkipTest("mcp_gateway_config.yaml 없음")
        from diagnostics.registry import load_registry
        cls.gateway = yaml.safe_load(path.read_text(encoding="utf-8"))["gateway"]
        cls.sections = cls.gateway["tools"]
        cls.entries = [(section, entry)
                       for section, items in cls.sections.items() for entry in items]
        cls.registry = load_registry()
        cls.specs = cls.registry.list_tools()
        cls.by_function = {}
        for spec in cls.specs:
            cls.by_function.setdefault(spec.function, []).append(spec)
        cls._defs = {}

    def _definitions(self, relpath):
        """소스 파일에서 최상위/클래스 내부 def 이름 집합을 AST 로 모은다."""
        if relpath not in self._defs:
            path = AGENT_ROOT / relpath
            names = set()
            if path.is_file():
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        names.add(node.name)
            self._defs[relpath] = (path.is_file(), names)
        return self._defs[relpath]

    def test_entry_shape_is_restricted_and_typed(self):
        for section, entry in self.entries:
            with self.subTest(section=section, tool=entry.get("name")):
                self.assertLessEqual(set(entry), _ALLOWED_KEYS,
                                     "선언에 허용되지 않은 키가 있다")
                for key in ("name", "description", "source"):
                    self.assertIsInstance(entry.get(key), str)
                    self.assertTrue(entry[key].strip(), "%s 가 비었다" % key)
                self.assertIs(entry.get("read_only"), True)
                if "requires_bound_target" in entry:
                    self.assertIs(entry["requires_bound_target"], True,
                                  "False 는 선언하지 않는다(없음=False)")
                if "opt_in_parameters" in entry:
                    self.assertIsInstance(entry["opt_in_parameters"], list)
                    self.assertTrue(entry["opt_in_parameters"],
                                    "빈 목록은 선언하지 않는다")

    def test_source_file_exists_and_defines_the_declared_function(self):
        for section, entry in self.entries:
            with self.subTest(tool=entry["name"]):
                exists, names = self._definitions(entry["source"])
                self.assertTrue(exists, "%s: source 파일이 없다(%s)"
                                % (entry["name"], entry["source"]))
                self.assertIn(entry["name"], names,
                              "%s: source 파일이 그 이름의 함수를 정의하지 않는다"
                              % entry["name"])

    def test_source_points_at_a_registered_source_of_that_function(self):
        for section, entry in self.entries:
            specs = self.by_function.get(entry["name"])
            with self.subTest(tool=entry["name"]):
                self.assertTrue(specs, "등록되지 않은 선언")
                self.assertIn(entry["source"], {_manifest_source(s) for s in specs},
                              "source 가 manifest 등록 소스와 다르다")

    def test_single_engine_tools_pin_their_only_registered_source(self):
        for section, entry in self.entries:
            specs = self.by_function[entry["name"]]
            if len({_manifest_source(s) for s in specs}) != 1:
                continue
            with self.subTest(tool=entry["name"]):
                self.assertEqual(entry["source"], _manifest_source(specs[0]))

    def test_new_declarations_quote_the_manifest_description_verbatim(self):
        """복구로 추가된 선언은 manifest 문구를 그대로 쓴다(창작 금지)."""
        for section, entry in self.entries:
            if entry["name"] in _LEGACY_WORDING:
                continue
            specs = self.by_function[entry["name"]]
            with self.subTest(tool=entry["name"]):
                self.assertIn(entry["description"], {s.description for s in specs},
                              "description 이 manifest 원문이 아니다")

    def test_hand_written_wording_does_not_spread(self):
        """manifest 와 글자가 다른 선언은 기존 목록을 넘지 않는다(ratchet)."""
        diverged = sorted(entry["name"] for _, entry in self.entries
                          if entry["description"] not in
                          {s.description for s in self.by_function[entry["name"]]})
        self.assertEqual(sorted(set(diverged) - _LEGACY_WORDING), [],
                         "새 선언이 manifest 와 다른 문구를 쓴다")
        for name in diverged:
            with self.subTest(tool=name):
                self.assertTrue(name in _LEGACY_WORDING)

    def test_multi_engine_duplicates_expose_only_one_variant(self):
        """평평한 이름 공간의 한계를 사실로 고정한다(엔진별 변종은 레지스트리 이름으로 호출).

        한 함수 이름이 두 엔진에 등록되어 있으면 게이트웨이는 그중 하나만 선언할 수
        있다. 선언되지 않은 변종은 MCP 로 노출되지 않는다는 점이 드러나야 한다.
        """
        declared = {}
        for section, entry in self.entries:
            declared.setdefault(entry["name"], []).append((section, entry))
        for function, specs in sorted(self.by_function.items()):
            sources = {_manifest_source(s) for s in specs}
            if len(sources) < 2:
                continue
            with self.subTest(tool=function):
                self.assertEqual(len(declared[function]), 1,
                                 "같은 이름을 두 번 선언하면 이름 충돌이다")
                section, entry = declared[function][0]
                covered = {s.name for s in specs
                           if _manifest_source(s) == entry["source"]}
                uncovered = sorted({s.name for s in specs} - covered)
                self.assertTrue(covered, "선언된 source 에 해당하는 등록이 없다")
                self.assertTrue(uncovered,
                                "변종이 둘 이상인데 미노출이 없다면 이 사실 고정이 낡았다")

    def test_descriptions_carry_no_placeholder_text(self):
        for section, entry in self.entries:
            with self.subTest(tool=entry["name"]):
                for marker in _PLACEHOLDER:
                    self.assertNotIn(marker.lower(), entry["description"].lower())

    def test_each_declaration_sits_in_its_engine_bucket_or_common(self):
        """엔진 버킷이 맞거나, 기존처럼 공용(common) 묶음에 있어야 한다.

        common 은 교차 엔진 탐색(list_*) 선언이 원래 모여 있던 자리이므로 허용한다.
        그 밖의 엔진 버킷에 다른 엔진 도구가 들어가는 것은 오분류다.
        """
        for section, entry in self.entries:
            engines = {s.engine for s in self.by_function[entry["name"]]}
            expected = {_SECTION_FOR_ENGINE.get(e, e) for e in engines} | {"common"}
            with self.subTest(tool=entry["name"], section=section):
                self.assertIn(section, expected,
                              "%s: 섹션(%s)과 등록 엔진(%s)이 어긋난다"
                              % (entry["name"], section, sorted(engines)))

    def test_engine_buckets_hold_only_that_engine(self):
        for section, entry in self.entries:
            if section == "common":
                continue
            engines = {_SECTION_FOR_ENGINE.get(s.engine, s.engine)
                       for s in self.by_function[entry["name"]]}
            with self.subTest(tool=entry["name"], section=section):
                self.assertIn(section, engines)

    def test_every_section_is_a_known_engine_bucket(self):
        known = {_SECTION_FOR_ENGINE.get(s.engine, s.engine) for s in self.specs}
        self.assertEqual(sorted(set(self.sections) - known), [],
                         "등록 엔진에 대응하지 않는 섹션")

    def test_no_action_or_write_tool_is_declared(self):
        declared = {entry["name"] for _, entry in self.entries}
        _, action_names = self._definitions("tools/db_action_tools.py")
        self.assertEqual(sorted(declared & action_names), [],
                         "쓰기(action) 함수가 게이트웨이에 노출됐다")
        for section, entry in self.entries:
            with self.subTest(tool=entry["name"]):
                for spec in self.by_function[entry["name"]]:
                    self.assertIs(spec.read_only, True,
                                  "manifest 쪽이 read_only 가 아니다")

    def test_opt_in_parameters_are_derived_from_manifest_parameters(self):
        for section, entry in self.entries:
            listed = entry.get("opt_in_parameters") or []
            if not listed:
                continue
            with self.subTest(tool=entry["name"]):
                for spec in self.by_function[entry["name"]]:
                    declared = {p.name for p in spec.parameters
                                if getattr(p, "opt_in", False)}
                    self.assertEqual(sorted(listed), sorted(declared),
                                     "%s: opt-in 목록이 manifest 파라미터 파생이 아니다"
                                     % entry["name"])

    def test_tools_requiring_opt_in_declare_it(self):
        by_name = {entry["name"]: entry for _, entry in self.entries}
        for spec in self.specs:
            declared = {p.name for p in spec.parameters if getattr(p, "opt_in", False)}
            if not declared:
                continue
            with self.subTest(tool=spec.name):
                self.assertEqual(sorted(by_name[spec.function].get("opt_in_parameters") or []),
                                 sorted(declared))

    def test_security_block_keeps_action_exposure_closed(self):
        security = self.gateway["security"]
        self.assertIs(security["expose_action_tools"], False)
        principals = security.get("allowed_principals") or []
        self.assertTrue(principals, "allowed_principals 가 비었다")
        for principal in principals:
            with self.subTest(principal=principal):
                self.assertIsInstance(principal, str)
                self.assertTrue(principal.startswith("arn:aws:iam::"))
                self.assertNotEqual(principal.strip(), "*")

    def test_declaration_count_equals_registered_function_count(self):
        names = [entry["name"] for _, entry in self.entries]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(sorted(set(names)), sorted(self.by_function))

    def test_pg_unused_index_alias_is_declared_apart_from_the_mysql_name(self):
        """PG 전용 alias 선언이 MySQL 원래 이름과 다른 소스를 가리키는지 본다.

        한 이름(get_unused_indexes)이 두 엔진에 걸쳐 있던 탓에 PostgreSQL 쪽
        조회는 게이트웨이에서 가려져 있었다. alias 가 PG 섹션에 자기 이름으로
        서 있고, 두 선언의 source 가 실제로 다른 모듈이어야 한다.
        """
        by_name = {entry["name"]: (section, entry) for section, entry in self.entries}
        self.assertIn("get_pg_unused_indexes", by_name,
                      "PG 전용 미사용 인덱스 도구가 선언되지 않았다")
        alias_section, alias = by_name["get_pg_unused_indexes"]
        self.assertEqual(alias_section, "postgresql")
        self.assertEqual({s.engine for s in self.by_function["get_pg_unused_indexes"]},
                         {"postgresql"})
        self.assertNotIn("opt_in_parameters", alias,
                         "min_age_days 는 opt-in 파라미터가 아니다")

        self.assertIn("get_unused_indexes", by_name, "MySQL 쪽 기존 선언이 사라졌다")
        mysql_section, mysql = by_name["get_unused_indexes"]
        self.assertEqual(mysql_section, "mysql")
        self.assertNotEqual(alias["source"], mysql["source"],
                            "alias 와 원래 이름이 같은 모듈을 가리킨다(별개 조회가 아니다)")
        for name, entry in (("get_pg_unused_indexes", alias),
                            ("get_unused_indexes", mysql)):
            with self.subTest(tool=name):
                exists, defs = self._definitions(entry["source"])
                self.assertTrue(exists)
                self.assertIn(name, defs,
                              "%s: 선언한 source 에 그 이름의 def 가 없다" % name)
                sources = {_manifest_source(s) for s in self.by_function[name]}
                self.assertIn(entry["source"], sources)


if __name__ == "__main__":
    unittest.main()
