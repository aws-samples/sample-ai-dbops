import re
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from dbops_redis_scrape import redis_scrape_relabel


class RedisScrapeRelabelTest(unittest.TestCase):
    def test_installer_renderer_is_byte_identical(self):
        self.assertEqual((ROOT / "scripts/lib/dbops_redis_scrape.py").read_bytes(),
                         (ROOT / "installer/scripts/dbops_redis_scrape.py").read_bytes())

    def test_sources_and_valid_bounds(self):
        for source in ("endpoints", "pod"):
            rules = yaml.safe_load(redis_scrape_relabel(source, 8))
            self.assertEqual([r["target_label"] for r in rules], ["__scrape_interval__", "__scrape_timeout__"])
            self.assertEqual([r["replacement"] for r in rules], ["$1", "$2"])
            expected = ["__meta_kubernetes_pod_annotation_dbops_aws_scrape_interval",
                        "__meta_kubernetes_pod_annotation_dbops_aws_scrape_timeout"]
            for idx, rule in enumerate(rules):
                self.assertEqual(rule["source_labels"], expected)
                for pair in ("1s;1s", "7s;5s", "60s;60s"):
                    m = re.fullmatch(rule["regex"], pair)
                    self.assertIsNotNone(m)
                    self.assertEqual(m.group(idx + 1), pair.split(";")[idx])
                for pair in (";", "1s;", ";1s", "01s;1s", "0s;1s", "61s;1s", "1s;61s", "7m;5s", "x;y"):
                    self.assertIsNone(re.fullmatch(rule["regex"], pair), pair)

    def test_only_redis_job_in_manual_values(self):
        values = yaml.safe_load((ROOT / "installer/prometheus/values.yaml").read_text(encoding="utf-8"))
        jobs = yaml.safe_load(values["extraScrapeConfigs"])
        names = {job["job_name"]: job for job in jobs}
        redis_rules = names["redis"]["relabel_configs"]
        self.assertEqual(redis_rules[-2:], yaml.safe_load(redis_scrape_relabel("endpoints", 0)))
        for name in ("mysql", "postgresql", "mssql", "mysql-sqlexporter", "mssql-sqlexporter"):
            self.assertFalse(any(r.get("target_label", "").startswith("__scrape_")
                                 for r in names[name]["relabel_configs"]), name)

    def test_invalid_source_and_indent_fail_closed(self):
        for source, indent in (("service", 8), ("", 8), ("endpoints", -1), ("pod", 25), ("pod", True)):
            with self.assertRaises(ValueError):
                redis_scrape_relabel(source, indent)


if __name__ == "__main__":
    unittest.main()
