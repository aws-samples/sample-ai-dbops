#!/usr/bin/env python3
"""Offline schema/regression tests for the monitoring-matrix collector sync.
No database, network, deployment, Git mutation or generated-file writes.
Requires PyYAML. Lua execution is covered by test_redis_lua_metrics.py.
"""
from pathlib import Path
import importlib.util
import re
import yaml

ROOT = Path(__file__).resolve().parents[2]
CM = ROOT / "custom-metrics"


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    out = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        assert key not in out, f"duplicate YAML key: {key}"
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def docs(path):
    return [x for x in yaml.load_all(path.read_text(encoding="utf-8"), Loader=UniqueLoader) if x]


def one(path):
    result = docs(path)
    assert len(result) == 1, f"{path}: exporter requires one YAML document"
    assert isinstance(result[0], dict), path
    return result[0]


def unique(items, label):
    assert len(items) == len(set(items)), f"duplicate {label}"


def source_queries(path):
    out = {}
    for doc in docs(path):
        for name, spec in doc.items():
            assert name not in out, f"{path}: duplicate query {name}"
            assert isinstance(spec.get("query"), str), (path, name)
            cols = [k for m in spec["metrics"] for k in m]
            unique(cols, f"{path}/{name} columns")
            for m in spec["metrics"]:
                assert len(m) == 1, (name, m)
                for meta in m.values():
                    assert meta["usage"] in ("LABEL", "GAUGE", "COUNTER", "DISCARD"), meta
            out[name] = spec
    return out


def sql_exporter(path):
    d = one(path)
    assert set(d) <= {"collector_name", "min_interval", "queries", "metrics"}, path
    assert d.get("collector_name") and d.get("metrics"), path
    queries = d.get("queries", [])
    unique([q["query_name"] for q in queries], f"{path} queries")
    qmap = {q["query_name"]: q["query"] for q in queries}
    unique([m["metric_name"] for m in d["metrics"]], f"{path} metrics")
    for m in d["metrics"]:
        assert set(m) <= {"metric_name", "type", "help", "key_labels", "static_labels", "value_label", "values", "query", "query_ref", "timestamp_value"}, (path, m)
        assert m["type"] in ("counter", "gauge"), (path, m)
        assert m.get("help") and m.get("values"), (path, m)
        assert len(m["values"]) == 1 or m.get("value_label"), (path, m["metric_name"], "multiple values need value_label")
        assert bool(m.get("query")) != bool(m.get("query_ref")), (path, m)
        if m.get("query_ref"):
            assert m["query_ref"] in qmap, (path, m)
        unique(m.get("key_labels", []), f"{path} labels")
    return d


def mysql_parity(tier):
    src = CM / ("mysql-nonaws-custom-queries.yaml" if tier == "nonaws" else f"mysql/{tier}.yaml")
    d = sql_exporter(CM / f"mysql/sql-exporter/{tier}.yaml")
    qmap = {q["query_name"]: q["query"] for q in d.get("queries", [])}
    expected = {}
    for name, body in source_queries(src).items():
        columns = [(k, v) for m in body["metrics"] for k, v in m.items()]
        labels = [k for k, v in columns if v["usage"] == "LABEL"]
        for key, meta in columns:
            if meta["usage"] not in ("GAUGE", "COUNTER"):
                continue
            expected[name + "_" + key] = (meta["usage"].lower(), [key], labels, body["query"].strip())
    actual = {}
    for m in d["metrics"]:
        sql = m["query"] if "query" in m else qmap[m["query_ref"]]
        actual[m["metric_name"]] = (m["type"], m["values"], m.get("key_labels", []), sql.strip())
    assert expected == actual, f"MySQL {tier}: source/generated mapping drift"
    print(f"PASS MySQL {tier}: {len(actual)} source/generated metric mappings")


def oracle(path, official=False):
    d = one(path)
    assert set(d) == {"metrics"}, path
    unique([m["context"] for m in d["metrics"]], f"{path} contexts")
    for m in d["metrics"]:
        assert m.get("request") and m.get("metricsdesc"), (path, m)
        assert isinstance(m["metricsdesc"], dict), (path, m)
        assert isinstance(m.get("labels", []), list), (path, m)
        assert set(m.get("metricstype", {})) <= set(m["metricsdesc"]), (path, m)
        unique(m.get("labels", []), f"{path} labels")
        if official:
            assert m.get("scrapeinterval") and m.get("querytimeout"), (path, m["context"])
        assert not re.search(r"(?:g?v\$active_session_history|dba_hist_|dbms_workload_repository)", m["request"], re.I), (path, "licensed source in default tier")
    return d


ORACLE_D_OPT_IN_CONTEXTS = {
    "gapc_archive_log_generation",
    "gapc_archive_gap",
    "gapc_literal_sql_variants",
    "gapc_session_wait_params",
    "gapc_session_stats_extended",
}
ORACLE_PACK_LICENSED_CONTEXTS_PREFIX = "gapc_ash"


def oracle_default_tiers_exclude_opt_in(default_tier_paths):
    for path, d in default_tier_paths:
        names = {m["context"] for m in d["metrics"]}
        leaked_d = names & ORACLE_D_OPT_IN_CONTEXTS
        assert not leaked_d, (path, "Custom-D opt-in context leaked into default tier", leaked_d)
        leaked_pack = {n for n in names if n.startswith(ORACLE_PACK_LICENSED_CONTEXTS_PREFIX)}
        assert not leaked_pack, (path, "Pack-licensed context leaked into default tier", leaked_pack)


def oracle_opt_in_file_matches_d_contexts(path):
    d = one(path)
    names = {m["context"] for m in d["metrics"]}
    assert names == ORACLE_D_OPT_IN_CONTEXTS, (path, "opt-in file context set drift", names)
    return d


def main():
    for tier in ("realtime", "standard", "deep", "nonaws"):
        mysql_parity(tier)
    for p in sorted((CM / "sqlserver").glob("*.yaml")) + [CM / "mssql-nonaws-custom-collectors.yaml"]:
        d = sql_exporter(p)
        print(f"PASS sql_exporter {p.relative_to(ROOT)}: {len(d['metrics'])} metrics")
    oracle_default_loaded = []
    for tier in ("realtime", "standard", "deep"):
        for folder in ("oracle", "oracle/official"):
            p = CM / folder / f"{tier}.yaml"
            d = oracle(p, official=folder.endswith("official"))
            oracle_default_loaded.append((p, d))
            print(f"PASS Oracle {folder}/{tier}: {len(d['metrics'])} contexts")
    community_nonaws = oracle(CM / "oracle-nonaws-custom-metrics.yaml")
    official_nonaws = oracle(CM / "oracle/official/nonaws.yaml", official=True)
    oracle_default_loaded.append((CM / "oracle-nonaws-custom-metrics.yaml", community_nonaws))
    oracle_default_loaded.append((CM / "oracle/official/nonaws.yaml", official_nonaws))
    assert len(community_nonaws["metrics"]) == len(official_nonaws["metrics"]) == 11
    for community, official in zip(community_nonaws["metrics"], official_nonaws["metrics"]):
        for key in ("context", "request", "labels", "metricsdesc", "metricstype"):
            assert community.get(key) == official.get(key), (key, community["context"])
    print("PASS Oracle nonaws: 11 community/official contexts and SQL in parity; Pack sources excluded")
    oracle_default_tiers_exclude_opt_in(oracle_default_loaded)
    oracle_opt_in_file_matches_d_contexts(CM / "oracle/optional-gap-completion-20261015.yaml")
    print(f"PASS Oracle opt-in hard gate: {len(ORACLE_D_OPT_IN_CONTEXTS)} Custom-D contexts confined to "
          f"optional-gap-completion-20261015.yaml, absent from all {len(oracle_default_loaded)} default-rendered files")
    spec = importlib.util.spec_from_file_location("pg_build", ROOT / "scripts/build-pg-queries.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    full = mod.build()
    bronze = mod.build(tiers=["realtime"])
    for f in [CM / "postgresql-nonaws-custom-queries.yaml"] + list((CM / "postgresql").glob("*.yaml")):
        source_queries(f)
    pg_sql = "\n".join(q["query"] for q in full.values())
    for name, q in full.items():
        sql = re.sub(r"--[^\n]*", "", q["query"])
        outside_strings = re.sub(r"'(?:''|[^'])*'", "''", sql)
        assert "pg_stat_checkpointer" not in outside_strings, (name, "PG17-only relation referenced unconditionally")
        if "pg_stat_checkpointer" in sql:
            assert "server_version_num" in sql and "query_to_xml" in sql, name
    assert "pg_get_backend_memory_contexts" not in pg_sql, "memory SRF loaded as scalar/remote diagnostic"
    assert "pg_blocking_chain" not in full, "duplicate-name legacy chain reintroduced"
    assert "pg_database_counters" not in full and "pg_checkpointer_stats" not in full, "legacy counters duplicate realtime collectors"
    print(f"PASS PostgreSQL build: {len(full)} full / {len(bronze)} bronze queries")
    nonaws = source_queries(CM / "mysql-nonaws-custom-queries.yaml")
    for name in ("mysql_active_sessions_by_state", "mysql_active_sessions_total", "mysql_current_waits"):
        assert "CONNECTION_ID()" in nonaws[name]["query"], name
    for q in nonaws.values():
        labels = [k for m in q["metrics"] for k, v in m.items() if v["usage"] == "LABEL"]
        assert not set(labels) & {"session_id", "sql_text", "current_sql", "thread_id", "user", "host"}, labels
    assert "END_EVENT_ID IS NULL" in nonaws["mysql_current_waits"]["query"]
    print("PASS MySQL self-managed: scrape-session exclusion, incomplete waits, no raw-session labels")
    print("PASS collector sync offline tests (no live DB/exporter deployment)")


if __name__ == "__main__":
    main()
