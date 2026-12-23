"""RCA 엔진 지표가 이 저장소에 실제로 정의된 이름만 쓰는지 (AWS 호출 없음).

- dbha:* 는 prometheus/recording-rules-ha-canonical.yaml 의 record 로 정의돼 있어야 한다
- 원시 지표를 쓰는 신호는 HA 중복 제거(max without(pod, node))를 거쳐야 한다 (exporter replica 2)
- config.yaml 수동 등록 DB 는 엔드포인트 → name 으로 매핑된다

    python3 -m unittest discover -s app-signals/rca/tests -v
"""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))

import json  # noqa: E402

from analysis import config_db_names  # noqa: E402
from signals import ENGINE_SIGNALS, promql, selector  # noqa: E402

RECORD = re.compile(r"^\s*-?\s*record:\s*(\S+)\s*$", re.M)
DBHA = re.compile(r"dbha:[A-Za-z0-9_]+:(?:max|rate5m)")
RAW_RATE = re.compile(r"rate\(([a-z_]+)\{")


def defined_records():
    names = set()
    for f in os.listdir(os.path.join(REPO, "prometheus")):
        if f.startswith("recording-rules") and f.endswith(".yaml"):
            with open(os.path.join(REPO, "prometheus", f), encoding="utf-8") as fh:
                names |= set(RECORD.findall(fh.read()))
    return names


class RepoSignalTests(unittest.TestCase):
    def test_dbha_series_are_defined(self):
        defined = defined_records()
        self.assertGreater(len(defined), 100)
        missing = sorted({(e, s.key, m) for e, sigs in ENGINE_SIGNALS.items() for s in sigs
                          for m in DBHA.findall(s.query) if m not in defined})
        self.assertEqual(missing, [])

    def test_raw_series_are_deduplicated(self):
        # 저장소 규약(contract.stripped_labels)과 같은 라벨을 떼야 rolling update 중 옛·새 Pod가 2배로 세지지 않는다
        with open(os.path.join(REPO, "prometheus", "ha", "ha-query-map.json"), encoding="utf-8") as f:
            stripped = json.load(f)["contract"]["stripped_labels"]
        want = "max without(" + ", ".join(stripped) + ")"
        raw = 0
        for engine, sigs in ENGINE_SIGNALS.items():
            for s in sigs:
                if RAW_RATE.search(s.query):
                    raw += 1
                    self.assertIn(want, s.query, f"{engine}.{s.key}")
        self.assertGreater(raw, 0)

    def test_selector_escapes(self):
        self.assertEqual(selector("db_instance", ['a"b', "x.y+z"]), 'db_instance=~"a\\"b|x\\\\.y\\\\+z",')

    def test_sqlserver_per_second_gauges_not_rated(self):
        # exporter가 이미 초당 값으로 내는 지표 (prometheus/ha/ha-metric-spec.yaml kind=gauge)
        for s in ENGINE_SIGNALS["mssql"]:
            if s.key in ("deadlocks", "batch_requests"):
                self.assertNotIn("rate", s.query)

    def test_matcher_renders(self):
        q = promql(ENGINE_SIGNALS["postgresql"][0], "db_instance", ["prod.pg"])
        self.assertIn('db_instance=~"prod\\\\.pg",state="active"', q)
        self.assertEqual(promql(ENGINE_SIGNALS["mysql"][0]), "sum(dbha:mysql_global_status_innodb_row_lock_waits:rate5m{})")


class ConfigMappingTests(unittest.TestCase):
    def test_config_names(self):
        cfg = {"databases": {
            "aurora_mysql": [{"name": "production-mysql", "endpoint": "My-Cluster.cluster-x.ap-northeast-2.rds.amazonaws.com."}],
            "elasticache_redis": [{"name": "session-cache", "endpoint": "master.r.x.apn2.cache.amazonaws.com"}],
            "rds_oracle": [{"name": "ora", "endpoint": "ora.x.rds.amazonaws.com"}],
            "aurora_postgresql": []}}
        self.assertEqual(config_db_names(cfg), {
            ("mysql", "my-cluster.cluster-x.ap-northeast-2.rds.amazonaws.com"): "production-mysql",
            ("redis", "master.r.x.apn2.cache.amazonaws.com"): "session-cache"})
        self.assertEqual(config_db_names(None), {})

    def test_repo_example_config_parses(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML 없음")
        with open(os.path.join(REPO, "config.example.yaml"), encoding="utf-8") as f:
            self.assertEqual(config_db_names(yaml.safe_load(f)), {})   # 예시는 전부 주석


if __name__ == "__main__":
    unittest.main()
