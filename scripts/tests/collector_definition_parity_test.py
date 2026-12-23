#!/usr/bin/env python3
"""Offline Production/Workshop collector parity, no DB/network/generated writes.
Run: python -B scripts/tests/collector_definition_parity_test.py --peer <other repo>
Without --peer, the sibling AWS_AI_DBOPS_PRODUCTION/WORKSHOP checkout is required.
A missing peer is an error, never a silently passing skipped parity check.
"""
import argparse
import contextlib
import re
import importlib.util
import io
from pathlib import Path
import sys
import yaml

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
SHARED_FILES = (
    "custom-metrics/mysql-nonaws-custom-queries.yaml",
    "custom-metrics/postgresql-custom-queries.yaml",
    "custom-metrics/postgresql-nonaws-custom-queries.yaml",
    "scripts/build-pg-queries.py",
    "scripts/lib/pg_publish_guard.py",
    "scripts/lib/pg_registered_sql.py",
    "scripts/convert-mysql-collectors.py",
    "ai-agent/tools/mysql_innodb_status_parser.py",
)
REQUIRED = {
    "custom-metrics/postgresql/standard.yaml": "pg_std_vacuum_horizon_session_cohort",
    "custom-metrics/mysql/standard.yaml": "mysql_std_open_trx_age_aggregate",
}

class UniqueLoader(yaml.SafeLoader):
    pass

def unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        assert key not in result, f"duplicate YAML key: {key}"
        result[key] = loader.construct_object(value_node, deep=deep)
    return result

UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)

def docs(path):
    return list(yaml.load_all(path.read_text(encoding="utf-8"), Loader=UniqueLoader))

def queries(path):
    result = {}
    for doc in docs(path):
        if not doc:
            continue
        assert not (result.keys() & doc.keys()), f"duplicate query: {path}"
        result.update(doc)
    return result

def snapshot(root):
    paths = set(SHARED_FILES)
    for engine in ("mysql", "postgresql"):
        directory = root / "custom-metrics" / engine
        assert directory.is_dir(), directory
        paths.update(p.relative_to(root).as_posix() for p in directory.rglob("*")
                     if p.is_file() and p.suffix in (".yaml", ".yml", ".sql", ".lua"))
    return {name: (root / name).read_bytes() for name in sorted(paths)}

def sql_tokens(value):
    """Ignore SQL line comments/formatting, never characters inside quoted tokens.

    Kept deliberately conservative: block comments (including hints) are compared.
    Uncommon dollar/Oracle alternative quoting falls back to exact string equality.
    """
    if re.search(r"(?i)\bq'|\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$", value):
        return (value,)
    token = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\[(?:\]\]|[^\]])*\]|`(?:``|[^`])*`|/\*.*?\*/|--[^\n]*|[A-Za-z_0-9$]+|[^\s]", re.DOTALL)
    return tuple(t for t in token.findall(value) if not t.startswith("--"))


def semantic_yaml(value, key=None):
    """Compare collection contracts; only documentation text is excluded.

    Query/request fields allow formatting and SQL line-comment differences.
    Labels, names, Lua and other strings are compared exactly.
    """
    if isinstance(value, dict):
        return {name: semantic_yaml(item, name) for name, item in value.items()
                if name not in ("description", "description_ko", "help", "metricsdesc")}
    if isinstance(value, list):
        return [semantic_yaml(item, key) for item in value]
    if isinstance(value, str) and key in ("query", "request"):
        return sql_tokens(value)
    return value


def semantic_mutation_checks():
    pairs = [
        ({"query": "SELECT 'a--first'"}, {"query": "SELECT 'a--second'"}),
        ({"query": "SELECT 'a  b'"}, {"query": "SELECT 'a b'"}),
        ({"query": 'SELECT "a--first"'}, {"query": 'SELECT "a--second"'}),
        ({"query": "SELECT [a--first]"}, {"query": "SELECT [a--second]"}),
        ({"label": "a--first"}, {"label": "a--second"}),
        ({"metric_name": "a  b"}, {"metric_name": "a b"}),
        ({"query": "SELECT 1 /*+ FIRST */"}, {"query": "SELECT 1 /*+ SECOND */"}),
    ]
    for left, right in pairs:
        assert semantic_yaml(left) != semantic_yaml(right), (left, right)
    assert sql_tokens("SELECT 'a--b' -- comment\nFROM t") == sql_tokens("SELECT 'a--b' FROM t")
    print(f"PASS semantic normalization mutation guards: {len(pairs)}/{len(pairs)} detected")

def other_engines(left, right):
    total = 0
    for engine in ("oracle", "redis", "sqlserver"):
        a = left / "custom-metrics" / engine
        b = right / "custom-metrics" / engine
        assert a.is_dir() and b.is_dir(), (a, b)
        files_a = {p.relative_to(a).as_posix() for p in a.rglob("*")
                   if p.is_file() and p.suffix in (".yaml", ".yml", ".sql", ".lua", ".py")}
        files_b = {p.relative_to(b).as_posix() for p in b.rglob("*")
                   if p.is_file() and p.suffix in (".yaml", ".yml", ".sql", ".lua", ".py")}
        assert_equal(files_a, files_b, f"{engine} source inventory")
        for name in files_a:
            first, second = a / name, b / name
            if first.suffix in (".yaml", ".yml"):
                assert_equal(semantic_yaml(docs(first)), semantic_yaml(docs(second)),
                             f"{engine}/{name} collection semantics")
            else:
                assert_equal(first.read_bytes(), second.read_bytes(), f"{engine}/{name} source")
            total += 1
    print(f"PASS Oracle/Redis/SQL Server functional collector parity: {total} files")

def assert_equal(left, right, label):
    if left == right:
        return
    if isinstance(left, dict) and isinstance(right, dict):
        missing = sorted(left.keys() - right.keys())
        extra = sorted(right.keys() - left.keys())
        changed = sorted(k for k in left.keys() & right.keys() if left[k] != right[k])
        raise AssertionError(f"{label}: missing={missing}, extra={extra}, changed={changed}")
    raise AssertionError(f"{label}: values differ")

def load_module(root, relative, name):
    spec = importlib.util.spec_from_file_location(name, root / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def config(root):
    value = docs(root / "custom-metrics/monitoring-config.yaml")[0]
    namespace = value["deployment"].pop("namespace")
    assert namespace in ("db-monitoring", "observability"), namespace
    return value

def local_contract(root):
    for relative, name in REQUIRED.items():
        source = queries(root / relative)
        assert name in source, f"required existing collector missing: {root}/{name}"
    pg = queries(root / "custom-metrics/postgresql/standard.yaml")[REQUIRED["custom-metrics/postgresql/standard.yaml"]]
    assert pg["master"] is True and pg["cache_seconds"] == 60
    labels = [k for m in pg["metrics"] for k, v in m.items() if v["usage"] == "LABEL"]
    assert labels == ["cohort"], labels
    assert "pid <> pg_backend_pid()" in pg["query"]
    assert "backend_xmin" in pg["query"] and "backend_xid" in pg["query"]
    my = queries(root / "custom-metrics/mysql/standard.yaml")[REQUIRED["custom-metrics/mysql/standard.yaml"]]
    labels = [k for m in my["metrics"] for k, v in m.items() if v["usage"] == "LABEL"]
    assert labels == ["isolation_level", "state"], labels
    assert "MAX_EXECUTION_TIME(2000)" in my["query"] and "LIMIT 20" in my["query"]
    for tier in ("realtime", "standard", "deep", "nonaws"):
        src = "custom-metrics/mysql-nonaws-custom-queries.yaml" if tier == "nonaws" else f"custom-metrics/mysql/{tier}.yaml"
        source = queries(root / src)
        generated = docs(root / f"custom-metrics/mysql/sql-exporter/{tier}.yaml")[0]
        qmap = {q["query_name"]: q["query"] for q in generated.get("queries", [])}
        expected = {}
        for name, body in source.items():
            columns = [(k, v) for metric in body["metrics"] for k, v in metric.items()]
            labels = [k for k, v in columns if v["usage"] == "LABEL"]
            for key, meta in columns:
                if meta["usage"] in ("GAUGE", "COUNTER"):
                    expected[f"{name}_{key}"] = (meta["usage"].lower(), [key], labels, body["query"].strip())
        actual = {}
        for metric in generated["metrics"]:
            name = metric["metric_name"]
            assert name not in actual, f"duplicate metric: {name}"
            sql = metric["query"] if "query" in metric else qmap[metric["query_ref"]]
            actual[name] = (metric["type"], metric["values"], metric.get("key_labels", []), sql.strip())
        assert_equal(expected, actual, f"{root.name} MySQL {tier} source/generated")
        print(f"PASS {root.name} MySQL {tier}: {len(source)} queries / {len(actual)} numeric metrics")

def pg_build_contract(left, right, grades):
    count = 0
    for version in (None, 14, 16, 17):
        for grade, metadata in grades.items():
            with contextlib.redirect_stderr(io.StringIO()):
                a = left.build(tiers=metadata["tiers"], pg_version=version)
                b = right.build(tiers=metadata["tiers"], pg_version=version)
            assert_equal(a, b, f"PG build {grade} version={version}")
            present = "pg_std_vacuum_horizon_session_cohort" in a
            assert present == ("standard" in metadata["tiers"]), (grade, present)
            count += 1
    assert_equal(left.list_optional(), right.list_optional(), "PG optional inventory")
    for optional in left.list_optional():
        with contextlib.redirect_stderr(io.StringIO()):
            a = left.build(optional=[optional], pg_version=17)
            b = right.build(optional=[optional], pg_version=17)
        assert_equal(a, b, f"PG opt-in {optional}")
        count += 1
    print(f"PASS PostgreSQL grade/version/opt-in builds: {count} pairs")

def mutation_checks(base):
    """In-memory mutations only, leave both worktrees unchanged."""
    key = "custom-metrics/postgresql/standard.yaml"
    mutations = []
    removed = dict(base); removed.pop(key); mutations.append(removed)
    added = dict(base); added["custom-metrics/mysql/unreviewed.yaml"] = b"unexpected"; mutations.append(added)
    for old, new in ((b"pg_std_vacuum_horizon_session_cohort", b"removed_cohort"),
                     (b"cache_seconds: 60", b"cache_seconds: 61"),
                     (b'usage: "GAUGE"', b'usage: "COUNTER"'),
                     (b"backend_xid", b"backend_xid_removed")):
        value = dict(base)
        assert old in value[key]
        value[key] = value[key].replace(old, new, 1)
        mutations.append(value)
    for index, changed in enumerate(mutations):
        try:
            assert_equal(base, changed, f"mutation {index}")
        except AssertionError:
            continue
        raise AssertionError(f"missed mutation {index}")
    print(f"PASS parity mutation guards: {len(mutations)}/{len(mutations)} detected")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", type=Path)
    args = parser.parse_args()
    sibling = "AWS_AI_DBOPS_WORKSHOP" if ROOT.name == "AWS_AI_DBOPS_PRODUCTION" else "AWS_AI_DBOPS_PRODUCTION"
    peer = (args.peer or ROOT.parent / sibling).resolve()
    assert peer != ROOT and peer.is_dir(), f"distinct peer checkout required: {peer}"
    left, right = snapshot(ROOT), snapshot(peer)
    assert_equal(left, right, "collector file inventory/content")
    print(f"PASS common MySQL/PostgreSQL collector inputs/tools: {len(left)} files byte-identical")
    semantic_mutation_checks()
    other_engines(ROOT, peer)
    a, b = config(ROOT), config(peer)
    assert_equal(a, b, "monitoring config (namespace value only excepted)")
    local_contract(ROOT)
    local_contract(peer)
    first = load_module(ROOT, "scripts/build-pg-queries.py", "pg_left")
    second = load_module(peer, "scripts/build-pg-queries.py", "pg_right")
    pg_build_contract(first, second, a["grades"])
    mutation_checks(left)
    print("PASS collector definition parity, offline only; no real DB/exporter/scrape validation")

if __name__ == "__main__":
    main()
