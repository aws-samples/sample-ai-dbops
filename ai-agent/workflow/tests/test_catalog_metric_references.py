import json
from pathlib import Path
import re

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]
METRIC_TOKEN = re.compile(r"\b(?:mysql|pg)_(?:rt|std|deep)_[A-Za-z0-9_]+")


def collection_names(engine):
    names = set()
    directory = ROOT / "custom-metrics" / engine
    for path in directory.glob("*.yaml"):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if isinstance(doc, dict):
                names.update(key for key in doc if METRIC_TOKEN.fullmatch(key))
    for path in (directory / "sql-exporter").glob("*.yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        names.update(metric["metric_name"] for metric in doc.get("metrics", []))
    return names


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
def test_catalog_metric_tokens_are_defined_by_collectors(engine):
    path = ROOT / "ai-agent/harness-project/catalog" / f"cases_{engine}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    tokens = set(METRIC_TOKEN.findall(json.dumps(doc, ensure_ascii=False)))
    assert tokens
    assert not tokens - collection_names(engine), sorted(tokens - collection_names(engine))


@pytest.mark.parametrize("token", [
    "mysql_std_r eadview_holder", "mysql_std_statement _attrib_by_user",
    "mysql_std_full_table_s can_queries", "mysql_rt_global_co unters",
    "mysql_std_p s_instrument_disabled_ratio", "pg_deep_extended_st …",
    "mysql_deep_unused",
])
def test_split_or_truncated_metric_tokens_are_not_collection_names(token):
    names = collection_names("postgresql" if token.startswith("pg_") else "mysql")
    assert set(METRIC_TOKEN.findall(token)) - names
