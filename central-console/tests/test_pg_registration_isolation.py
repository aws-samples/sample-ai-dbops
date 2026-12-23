"""Offline regression of exporter v0.16 duplicate series; no DB process."""
import copy
import re
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import custom_scripts as CS
from dbops_console import script_registration as SR
from dbops_console.collection import ConfigError

CLOCK = {"engine": "postgresql", "tier": "realtime", "name": "aki_registration_clock",
         "query": "SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS exec_ts",
         "metrics": [{"column": "exec_ts", "usage": "GAUGE", "description": "SQL execution epoch"}],
         "enabled": True}


def payload(**changes):
    spec = copy.deepcopy(CLOCK)
    spec.update(changes)
    return {**spec, "source_hash": SR.read(ROOT)["source_hash"]}


def emitted_keys(block, databases, rows):
    """Model master/LABEL metric identity, not SQL execution."""
    labels = [c for m in block["metrics"] for c, s in m.items() if s["usage"] == "LABEL"]
    numeric = [c for m in block["metrics"] for c, s in m.items() if s["usage"] != "LABEL"]
    out = []
    for master in databases:
        if block.get("master") and not master:
            continue
        for row in rows:
            out.extend((c, tuple("" if row.get(k) is None else str(row[k]) for k in labels)) for c in numeric)
    return out


def test_incident_clock_was_duplicated_across_discovered_databases():
    unsafe = {"query": CLOCK["query"], "metrics": [{"exec_ts": {"usage": "GAUGE"}}]}
    rows = [{"exec_ts": 1796055527.6}]
    before = emitted_keys(unsafe, [True, False, False], rows)
    assert len(before) == 3 and len(set(before)) == 1
    safe = SR._block(CLOCK)[CLOCK["name"]]
    after = emitted_keys(safe, [True, False, False], rows)
    assert len(after) == len(set(after)) == 1
    assert safe["master"] is True


def test_feature7_probe_registers_with_safe_wrapper():
    probe = "SELECT extract(epoch FROM clock_timestamp()) AS exec_ts"
    changes, _, meta = SR.plan(ROOT, payload(query=probe))
    source = next(c for c in changes if c["path"] == "custom-metrics/postgresql/realtime.yaml")
    block = CS.safe_yaml(source["after_text"], "after")[CLOCK["name"]]
    assert "WITH _dbops_source AS MATERIALIZED (\n%s\n)" % probe in block["query"]
    assert block["master"] is True
    assert meta["sql_executed"] is False


def test_full_registration_preserves_old_blocks_and_guards_new_query():
    changes, _, meta = SR.plan(ROOT, payload())
    source = next(c for c in changes if c["path"] == "custom-metrics/postgresql/realtime.yaml")
    before = CS.safe_yaml(source["before_text"], "before")
    after = CS.safe_yaml(source["after_text"], "after")
    assert {k: v for k, v in after.items() if k in before} == before
    block = after[CLOCK["name"]]
    assert block["master"] is True
    assert CLOCK["query"] in block["query"]
    assert "FROM _dbops_rows HAVING COUNT(*) > 1" in block["query"]
    assert "THEN 0 ELSE 1 END AS allowed" in block["query"]
    assert "WHERE g.allowed = 1" in block["query"]
    assert meta["sql_executed"] is False
    assert any("중복" in note for note in meta["notes"])


@pytest.mark.parametrize("label", ["server", "__name__", "__reserved"])
def test_constant_or_reserved_labels_rejected_before_file_change(label):
    spec = payload(query="SELECT 1 AS exec_ts, 2 AS %s" % label,
                   metrics=CLOCK["metrics"] + [{"column": label, "usage": "LABEL", "description": "label"}])
    with pytest.raises(ConfigError, match="LABEL"):
        SR.plan(ROOT, spec)


@pytest.mark.parametrize("labels,rows,valid", [
    ([], [{"exec_ts": 1}], True),
    ([], [{"exec_ts": 1}, {"exec_ts": 2}], False),
    (["database"], [{"database": "a"}, {"database": "b"}], True),
    (["database"], [{"database": "a"}, {"database": "a"}], False),
    (["database"], [{"database": None}, {"database": ""}], False),
    (["database", "role"], [{"database": "a", "role": "x"}, {"database": "a", "role": "y"}], True),
    ([], [], True),
])
def test_duplicate_label_contract_is_fail_closed(labels, rows, valid):
    counts = Counter(tuple("" if row.get(c) is None else str(row[c]) for c in labels) for row in rows)
    assert (not any(n > 1 for n in counts.values())) is valid
    spec = copy.deepcopy(CLOCK)
    spec["metrics"] += [{"column": c, "usage": "LABEL", "description": "label"} for c in labels]
    block = SR._block(spec)[spec["name"]]
    sql = block["query"]
    group = "GROUP BY " + ", ".join(chr(34) + c + chr(34) for c in labels) + " " if labels else ""
    assert "FROM _dbops_rows %sHAVING COUNT(*) > 1" % group in sql
    assert "SELECT DISTINCT" not in sql and "row_number" not in sql.lower()
    assert "_dbops_guard AS MATERIALIZED" in sql
    for c in labels:
        assert "COALESCE(\"%s\"::text," % c in sql
    if valid:
        keys = emitted_keys(block, [True, False], rows)
        assert len(keys) == len(set(keys))


def test_projection_excludes_undeclared_numeric_columns():
    spec = copy.deepcopy(CLOCK)
    spec["query"] = "SELECT 1 AS exec_ts, 2 AS undeclared_value"
    sql = SR._block(spec)[spec["name"]]["query"]
    assert sql.count(spec["query"]) == 1
    assert "SELECT \"exec_ts\" FROM _dbops_source" in sql
    assert "SELECT r.\"exec_ts\" FROM _dbops_rows" in sql
    assert "SELECT *" not in sql
    CS.validate_sql(sql, "postgresql", "guarded", [])


def test_second_registration_of_same_sql_is_still_rejected_after_wrapper():
    from tempfile import TemporaryDirectory
    import shutil
    with TemporaryDirectory() as scratch:
        repo = Path(scratch)
        shutil.copytree(ROOT / "custom-metrics", repo / "custom-metrics")
        shutil.copytree(ROOT / "scripts", repo / "scripts")
        shutil.copytree(ROOT / "central-console/dbops_console", repo / "central-console/dbops_console")
        first = {**copy.deepcopy(CLOCK), "source_hash": SR.read(repo)["source_hash"]}
        changes, _, _ = SR.plan(repo, first)
        for change in changes:
            target = repo / change["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(change["after_text"], encoding="utf-8")
        second = {**copy.deepcopy(CLOCK), "name": "aki_same_sql_other_name",
                  "source_hash": SR.read(repo)["source_hash"]}
        with pytest.raises(ConfigError, match="같은 SQL"):
            SR.plan(repo, second)


def test_other_engines_keep_original_query_without_guard_or_master():
    for engine in ("mysql", "sqlserver", "oracle"):
        spec = {**copy.deepcopy(CLOCK), "engine": engine}
        block = SR._block(spec, "official", {"metrics": []})
        assert "_dbops_source" not in repr(block)
        assert "master" not in repr(block)
        if engine == "mysql":
            assert block[spec["name"]]["query"] == CLOCK["query"] + "\n"


def test_wrapper_only_interpolates_validated_identifiers():
    spec = payload(metrics=[{"column": "exec_ts\" FROM secret --", "usage": "GAUGE", "description": "bad"}])
    with pytest.raises(ConfigError, match="column"):
        SR.plan(ROOT, spec)
    sql = SR._block(CLOCK)[CLOCK["name"]]["query"]
    assert len(re.findall(r"clock_timestamp\(\)", sql)) == 1
