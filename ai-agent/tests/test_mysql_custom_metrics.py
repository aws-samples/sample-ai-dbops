"""
MySQL custom-metrics 추가 쿼리의 오프라인 구조·안전 규약 테스트.

DB 에 접속하지 않는다. YAML 정의와 생성된 sql_exporter collector 파일만 검사하므로
**SQL 이 실제 MySQL 에서 실행 가능한지, 반환 컬럼이 일치하는지는 검증하지 않는다.**

실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import io
import os
import re
import unittest

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, "..", ".."))
_MYSQL = os.path.join(_REPO, "custom-metrics", "mysql")

# 이번 작업으로 추가한 쿼리 (티어 -> 쿼리명)
NEW_QUERIES = {
    "realtime": ["mysql_rt_lock_wait_edges", "mysql_rt_metadata_lock_pending"],
    "standard": ["mysql_std_lock_wait_objects", "mysql_std_mdl_contention_by_type",
                 "mysql_std_statement_attrib_by_user",
                 "mysql_std_binlog_commit_sync_waits"],
}

# 문장 선두(줄 시작 또는 세미콜론 뒤)에 오는 쓰기 키워드만 본다.
# 컬럼명(SUM_CREATED_TMP_DISK_TABLES 등)에 포함된 부분문자열은 오탐이다.
WRITE_STMT_RE = re.compile(
    r"(?:^|;)\s*(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|KILL|GRANT|REVOKE|"
    r"SET|CALL|LOCK|UNLOCK|FLUSH|OPTIMIZE|REPLACE|RENAME|HANDLER)\b",
    re.IGNORECASE | re.MULTILINE)

# 라벨이 CASE 식의 고정 열거값에서만 나오는 쿼리 — 카디널리티가 SQL 자체로 상한된다.
FIXED_ENUM_LABEL_QUERIES = {"mysql_std_binlog_commit_sync_waits"}


def _load_tier(tier: str) -> dict:
    path = os.path.join(_MYSQL, f"{tier}.yaml")
    out = {}
    with io.open(path, encoding="utf-8") as f:
        for doc in yaml.safe_load_all(f):
            if isinstance(doc, dict):
                for k, v in doc.items():
                    assert k not in out, f"duplicate query key {k} in {tier}"
                    out[k] = v
    return out


TIERS = {t: _load_tier(t) for t in ("realtime", "standard", "deep")}


class TestNewQueriesExist(unittest.TestCase):
    def test_all_new_queries_present(self):
        for tier, names in NEW_QUERIES.items():
            for n in names:
                self.assertIn(n, TIERS[tier], f"{n} missing from {tier}.yaml")

    def test_no_duplicate_query_names_across_tiers(self):
        seen = {}
        for tier, queries in TIERS.items():
            for name in queries:
                self.assertNotIn(name, seen,
                                 f"{name} duplicated in {tier} and {seen.get(name)}")
                seen[name] = tier


class TestSafetyContract(unittest.TestCase):
    """read-only / 비용 상한 / 저카디널리티 규약 — 추가 쿼리에만 적용."""

    def _new_specs(self):
        for tier, names in NEW_QUERIES.items():
            for n in names:
                yield tier, n, TIERS[tier][n]

    def test_read_only_select_only(self):
        for tier, name, spec in self._new_specs():
            sql = spec["query"].strip().upper()
            self.assertTrue(sql.startswith("SELECT") or sql.startswith("WITH"),
                            f"{name}: SELECT/WITH 로 시작하지 않음")
            m = WRITE_STMT_RE.search(spec["query"])
            self.assertIsNone(m, f"{name}: 쓰기 문장 가능성 {m.group(1) if m else ''!r}")
            self.assertNotIn(";", spec["query"].strip().rstrip(";"),
                             f"{name}: 다중 문장(;) 금지")

    def test_execution_time_hint_present(self):
        for tier, name, spec in self._new_specs():
            self.assertRegex(spec["query"], r"MAX_EXECUTION_TIME\(\d+\)",
                             f"{name}: MAX_EXECUTION_TIME 힌트 없음")

    def test_hint_budget_matches_tier(self):
        """realtime 은 1초 이하, standard 는 2초 이하 예산."""
        budget = {"realtime": 1000, "standard": 2000}
        for tier, name, spec in self._new_specs():
            ms = int(re.search(r"MAX_EXECUTION_TIME\((\d+)\)", spec["query"]).group(1))
            self.assertLessEqual(ms, budget[tier], f"{name}: 힌트 {ms}ms 가 티어 예산 초과")

    def test_no_row_dump(self):
        for tier, name, spec in self._new_specs():
            self.assertNotIn("SELECT *", spec["query"].upper(), f"{name}: 전체 컬럼 dump")

    def test_label_cardinality_bounded(self):
        """라벨이 있으면 LIMIT 으로 상한을 둔다. 라벨 수는 3개 이하."""
        for tier, name, spec in self._new_specs():
            labels = [list(m.keys())[0] for m in spec["metrics"]
                      if list(m.values())[0].get("usage") == "LABEL"]
            self.assertLessEqual(len(labels), 3, f"{name}: 라벨 {labels} 과다")
            if labels and name not in FIXED_ENUM_LABEL_QUERIES:
                self.assertRegex(spec["query"], r"LIMIT\s+\d+",
                                 f"{name}: 라벨이 있는데 LIMIT 없음")
                # [FullScan3x B4-S24] 첫 LIMIT 만 보면 서브쿼리 LIMIT 1000 후 외부 LIMIT 5 처럼 우회 가능.
                #   쿼리에 등장하는 모든 LIMIT 을 검사해 전부 10 이하인지 확인한다.
                all_limits = [int(x) for x in re.findall(r"LIMIT\s+(\d+)", spec["query"])]
                self.assertTrue(all_limits, f"{name}: LIMIT 숫자 파싱 실패")
                for _lim in all_limits:
                    self.assertLessEqual(_lim, 10, f"{name}: LIMIT {_lim} 이 10 초과 (all={all_limits})")
            elif labels:
                # CASE 열거 라벨: WHEN 분기 수 + ELSE 로 상한이 고정되는지 확인
                branches = len(re.findall(r"\bWHEN\b", spec["query"], re.IGNORECASE)) + 1
                self.assertLessEqual(branches, 6,
                                     f"{name}: CASE 라벨 분기 {branches} 과다")

    def test_no_session_identifier_labels(self):
        """세션/스레드/연결 식별자는 라벨로 쓰지 않는다(카디널리티·PII)."""
        banned = ("conn_id", "thread_id", "processlist_id", "trx_id", "pid", "session_id",
                  "host", "client_addr")
        for tier, name, spec in self._new_specs():
            labels = [list(m.keys())[0].lower() for m in spec["metrics"]
                      if list(m.values())[0].get("usage") == "LABEL"]
            for b in banned:
                self.assertNotIn(b, labels, f"{name}: 금지 라벨 {b}")

    def test_metrics_have_usage_and_description(self):
        for tier, name, spec in self._new_specs():
            for m in spec["metrics"]:
                col, meta = list(m.items())[0]
                self.assertIn(meta.get("usage"), ("LABEL", "GAUGE", "COUNTER"),
                              f"{name}.{col}: usage 누락/오류")
                self.assertTrue((meta.get("description") or "").strip(),
                                f"{name}.{col}: description 누락")

    def test_value_columns_are_selected(self):
        """선언한 모든 컬럼이 SQL 의 alias 로 존재해야 한다(생성기 입력 정합성)."""
        for tier, name, spec in self._new_specs():
            sql = spec["query"]
            for m in spec["metrics"]:
                col = list(m.keys())[0]
                self.assertRegex(sql, rf"AS\s+{col}\b",
                                 f"{name}: {col} 를 SQL 에서 alias 로 찾을 수 없음")


class TestGeneratedCollectorSync(unittest.TestCase):
    """SSOT -> sql_exporter 생성물 동기화 확인 (스크립트 재실행 결과가 반영됐는지)."""

    def _generated(self, tier):
        p = os.path.join(_MYSQL, "sql-exporter", f"{tier}.yaml")
        with io.open(p, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_new_metrics_present_in_generated_files(self):
        for tier, names in NEW_QUERIES.items():
            gen = self._generated(tier)
            exported = {m["metric_name"] for m in gen["metrics"]}
            for name in names:
                spec = TIERS[tier][name]
                for m in spec["metrics"]:
                    col, meta = list(m.items())[0]
                    if meta["usage"] == "LABEL":
                        continue
                    self.assertIn(f"{name}_{col}", exported,
                                  f"{name}_{col} 가 생성물에 없음 — 변환 스크립트 재실행 필요")

    def test_generated_labels_match_ssot(self):
        for tier, names in NEW_QUERIES.items():
            gen = self._generated(tier)
            by_name = {m["metric_name"]: m for m in gen["metrics"]}
            for name in names:
                spec = TIERS[tier][name]
                labels = [list(m.keys())[0] for m in spec["metrics"]
                          if list(m.values())[0].get("usage") == "LABEL"]
                for m in spec["metrics"]:
                    col, meta = list(m.items())[0]
                    if meta["usage"] == "LABEL":
                        continue
                    got = by_name[f"{name}_{col}"].get("key_labels") or []
                    self.assertEqual(sorted(got), sorted(labels),
                                     f"{name}_{col}: key_labels 불일치")

    def test_min_interval_per_tier(self):
        self.assertEqual(self._generated("realtime")["min_interval"], "10s")
        self.assertEqual(self._generated("standard")["min_interval"], "60s")
        self.assertEqual(self._generated("deep")["min_interval"], "3600s")


class TestCrossCloneParity(unittest.TestCase):
    """두 격리 클론의 추가 쿼리가 동일해야 한다(sibling 이 없으면 skip)."""

    def test_parity_of_new_queries(self):
        sibling_root = os.path.abspath(os.path.join(_REPO, ".."))
        # 실제 클론 디렉터리명은 AWS_AI_DBOPS_PRODUCTION / AWS_AI_DBOPS_WORKSHOP 이다.
        # 고정 이름 ("workshop", "production") 만 보던 기존 조건은 어떤 환경에서도 성립하지
        # 않아 이 패리티 검사가 항상 skip 되었다(검증 공백). 형제 클론을 실제로 탐색한다.
        try:
            candidates = sorted(os.listdir(sibling_root))
        except OSError:
            candidates = []
        others = [d for d in candidates
                  if os.path.isdir(os.path.join(sibling_root, d, "custom-metrics", "mysql"))
                  and os.path.abspath(os.path.join(sibling_root, d)) != _REPO]
        if not others:
            self.skipTest("형제 클론이 없어 parity 검사를 건너뜀(단독 체크아웃)")
        for other in others:
            for tier, names in NEW_QUERIES.items():
                path = os.path.join(sibling_root, other, "custom-metrics", "mysql",
                                    f"{tier}.yaml")
                merged = {}
                with io.open(path, encoding="utf-8") as f:
                    for doc in yaml.safe_load_all(f):
                        if isinstance(doc, dict):
                            merged.update(doc)
                for name in names:
                    self.assertIn(name, merged, f"{other}/{tier}: {name} 누락")
                    self.assertEqual(merged[name]["query"], TIERS[tier][name]["query"],
                                     f"{other}/{tier}/{name}: SQL 불일치")
                    self.assertEqual(merged[name]["metrics"],
                                     TIERS[tier][name]["metrics"],
                                     f"{other}/{tier}/{name}: metrics 정의 불일치")


if __name__ == "__main__":
    unittest.main(verbosity=2)
