"""Offline publish-gate regression for both PostgreSQL builder layouts."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "central-console"))
from dbops_console import script_registration as SR


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



@pytest.fixture(params=["", "installer/"])
def sandbox(request, monkeypatch):
    source = ROOT / request.param
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        for name, filename in (("KUBECONFIG", "empty-kubeconfig"),
                               ("AWS_CONFIG_FILE", "empty-aws-config"),
                               ("AWS_SHARED_CREDENTIALS_FILE", "empty-aws-credentials")):
            path = repo / filename
            path.touch()
            monkeypatch.setenv(name, str(path))
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID",
                     "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        assert Path(os.environ["KUBECONFIG"]).name == "empty-kubeconfig"
        assert Path(os.environ["KUBECONFIG"]).stat().st_size == 0
        contract = json.loads((source / "custom-metrics/postgresql/publish-contract.json").read_text(encoding="utf-8"))
        for rel in contract["source_files"] + ["postgresql/publish-contract.json", "monitoring-config.yaml"]:
            src = source / "custom-metrics" / rel
            dest = repo / "custom-metrics" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        scripts = ["scripts/build-pg-queries.py", "scripts/lib/pg_publish_guard.py", "scripts/lib/pg_registered_sql.py"]
        if not request.param:
            scripts.append("scripts/lib/dbops_assignments.py")
        for rel in scripts:
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, dest)
        yield repo


def run_builder(repo, tiers=""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG_") and k != "DBOPS_INTERVAL_CONFIG"}
    env["PYTHONUTF8"] = "1"
    return _run_argv([sys.executable, "-B", str(repo / "scripts/build-pg-queries.py"),
                           "-", "--tiers", tiers], cwd=repo, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=90)


def append_block(repo, name="aki_publish_safe", column="value", query=None):
    spec = {"engine": "postgresql", "name": name, "query": query or "SELECT 1 AS %s" % column,
            "metrics": [{"column": column, "usage": "GAUGE", "description": "value"}]}
    block = SR._block(spec)[name]
    path = repo / "custom-metrics/postgresql/standard.yaml"
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n" + yaml.safe_dump({name: block}, allow_unicode=True, sort_keys=False))
    return path


def replace_block(path, name, mutate):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(doc[name])
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def expect_refusal(repo, pattern):
    result = run_builder(repo, "")
    assert result.returncode != 0, "unsafe source produced a publishable query file"
    assert pattern in result.stderr, result.stderr[-1200:]
    assert not result.stdout, "invalid source must not emit a partial query file"


def test_feature7_probe_survives_wrapping_and_builder(sandbox):
    probe = "SELECT extract(epoch FROM clock_timestamp()) AS exec_ts"
    append_block(sandbox, name="aki_feature7_probe", column="exec_ts", query=probe)
    result = run_builder(sandbox, "realtime,standard,deep")
    assert result.returncode == 0, result.stderr[-1000:]
    block = yaml.safe_load(result.stdout)["aki_feature7_probe"]
    assert block["master"] is True
    assert "WITH _dbops_source AS MATERIALIZED (\n%s\n)" % probe in block["query"]
    assert "_dbops_guard AS MATERIALIZED" in block["query"]


def test_approved_sources_and_new_safe_registration(sandbox):
    original = run_builder(sandbox, "realtime,standard,deep")
    assert original.returncode == 0, original.stderr[-1000:]
    append_block(sandbox)
    current = run_builder(sandbox, "realtime,standard,deep")
    assert current.returncode == 0, current.stderr[-1000:]
    before, after = yaml.safe_load(original.stdout), yaml.safe_load(current.stdout)
    assert after.pop("aki_publish_safe")["master"] is True
    assert before == after


@pytest.mark.parametrize("damage,pattern", [
    ("no_master", "master:true"),
    ("tamper_guard", "wrapper"),
    ("reserved_label", "수집 컬럼/라벨 충돌"),
    ("duplicate_column", "수집 컬럼/라벨 충돌"),
    ("duplicate_yaml_key", "YAML 중복 키"),
    ("missing_contract", "PG 게시 사전 검증"),
    ("raw_query", "wrapper"),
    ("built_in_name", "블록명 중복"),
    ("emitted_clash", "합성명 충돌"),
    ("tamper_builtin", "기본/선택 원본 변조"),
    ("remove_builtin", "블록이 삭제"),
    ("new_optional", "optional PG 원본"),
    ("removed_optional", "optional PG 원본"),
    ("rename_builtin", "wrapper"),
    ("disabled_unsafe", "master:true"),
])
def test_publisher_refuses_unsafe_or_unapproved_source(sandbox, damage, pattern):
    path = sandbox / "custom-metrics/postgresql/standard.yaml"
    if damage in ("no_master", "tamper_guard", "raw_query", "disabled_unsafe", "reserved_label", "duplicate_column", "duplicate_yaml_key"):
        path = append_block(sandbox)
        if damage == "no_master" or damage == "disabled_unsafe":
            replace_block(path, "aki_publish_safe", lambda doc: doc.pop("master"))
        elif damage == "reserved_label":
            replace_block(path, "aki_publish_safe", lambda doc: doc["metrics"].append(
                {"server": {"usage": "LABEL", "description": "reserved"}}))
        elif damage == "duplicate_column":
            replace_block(path, "aki_publish_safe", lambda doc: doc["metrics"].append(doc["metrics"][0]))
        elif damage == "duplicate_yaml_key":
            with path.open("a", encoding="utf-8") as fh:
                fh.write("\naki_publish_safe:\n  master: false\n")
        elif damage == "tamper_guard":
            replace_block(path, "aki_publish_safe", lambda doc: doc.update(
                query=doc["query"].replace("_dbops_guard AS MATERIALIZED", "_dbops_guard AS NOT MATERIALIZED")))
        else:
            replace_block(path, "aki_publish_safe", lambda doc: doc.update(query="SELECT 1 AS value"))
        if damage == "disabled_unsafe":
            (sandbox / "custom-metrics/script-assignments.yaml").write_text(yaml.safe_dump({
                "version": 1, "engines": {"postgresql": {
                    "standard/aki_publish_safe": {"tier": "standard", "enabled": False}}}},
                sort_keys=False), encoding="utf-8")
    elif damage == "built_in_name":
        append_block(sandbox, "pg_rt_sessions_summary")
    elif damage == "emitted_clash":
        append_block(sandbox, "aki_read_value", "x")
        append_block(sandbox, "aki_read", "value_x")
    elif damage in ("tamper_builtin", "remove_builtin", "rename_builtin"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        name = next(iter(doc))
        if damage == "tamper_builtin":
            doc[name]["query"] += "\n-- edited without contract review"
        elif damage == "rename_builtin":
            doc["aki_renamed_builtin"] = doc.pop(name)
        else:
            del doc[name]
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    elif damage == "missing_contract":
        (sandbox / "custom-metrics/postgresql/publish-contract.json").unlink()
    elif damage == "new_optional":
        (sandbox / "custom-metrics/postgresql/optional-unreviewed.yaml").write_text("{}\n", encoding="utf-8")
    elif damage == "removed_optional":
        (sandbox / "custom-metrics/postgresql/optional-pg-visibility.yaml").unlink()
    expect_refusal(sandbox, pattern)


@pytest.mark.parametrize("unsafe_sql", [
    "SELECT 1 AS value), d AS MATERIALIZED (DELETE FROM public.victim RETURNING 1 AS value",
    "SELECT passwd AS value FROM \"pg_shadow\"",
    "SELECT rolpassword AS value FROM pg_catalog.\"pg_authid\"",
    "SELECT setting AS value FROM \"pg_settings\"",
    "SELECT query AS value FROM \"pg_stat_activity\"",
    "SELECT nextval('public.sequence') AS value",
    "SELECT pg_notify('channel', 'message') AS value",
    "SELECT 1 AS value WHERE EXISTS (DELETE FROM public.victim RETURNING 1)",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_notify('channel', 'message'))",
    "SELECT s.value AS value FROM (SELECT nextval('public.sequence') AS value) s",
    "SELECT 1 AS value WHERE 1=1 AND (set_config('x','y',true) IS NULL)",
    "SELECT 1 AS value WHERE EXISTS (SELECT passwd AS value FROM \"pg_shadow\")",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1; SELECT 2)",
])
def test_raw_sql_inside_valid_wrapper_must_be_read_only(sandbox, unsafe_sql):
    append_block(sandbox, query=unsafe_sql)
    expect_refusal(sandbox, "PG 등록 SQL")


@pytest.mark.parametrize("unsafe_sql", [
    "SELECT 'a\\' x ' AS c1, (SELECT passwd FROM pg_shadow LIMIT 1) AS c2 -- '",
    "SELECT 1 AS value, 'a\\' x ' ) , d AS MATERIALIZED (DELETE FROM public.victim RETURNING 1 AS value -- '",
    "SELECT subconninfo AS value FROM pg_subscription",
    "SELECT current_setting('primary_conninfo') AS value",
    "SELECT setting AS value FROM pg_settings",
    "SELECT umoptions::text AS value FROM pg_user_mapping",
    "SELECT option_value AS value FROM information_schema.user_mapping_options",
    "SELECT option_value AS value FROM information_schema.foreign_server_options",
    "SELECT setconfig::text AS value FROM pg_db_role_setting",
    "WITH RECURSIVE t AS (SELECT 1 AS value UNION ALL SELECT value+1 FROM t) SELECT count(*) AS value FROM t",
    "SELECT\u00a01 AS value",
])
def test_new_security_boundary_blocks_raw_sql_before_publish(sandbox, unsafe_sql):
    append_block(sandbox, query=unsafe_sql)
    expect_refusal(sandbox, "PG 등록 SQL")


def test_contract_all_70(sandbox, request):
    from importlib.util import spec_from_file_location, module_from_spec
    p = sandbox / "scripts/lib/pg_publish_guard.py"
    module = module_from_spec(spec_from_file_location("pg_contract_test", p))
    module.__spec__.loader.exec_module(module)
    contract = json.loads((sandbox / "custom-metrics/postgresql/publish-contract.json").read_text(encoding="utf-8"))
    sources = module.check_sources(str(sandbox / "custom-metrics"), lambda *_: None)
    # installer/ 는 70개에 pg_stat_user_tables(서버의 모든 데이터베이스에서 모으는 테이블 지표) 하나가 더 있다. 루트 트리는 70개 그대로다.
    extra = {"pg_stat_user_tables"} if request.node.callspec.params["sandbox"] == "installer/" else set()
    assert extra <= set(contract["spec_hashes"]) and (extra or "pg_stat_user_tables" not in contract["spec_hashes"])
    assert len(contract["spec_hashes"]) == 70 + len(extra)
    assert len(contract["source_of"]) == 70 + len(extra)
    assert len(contract["sql_hashes"]) == 70 + len(extra)
    assert set(contract["spec_hashes"]) == {name for blocks in sources.values() for name in blocks}
    for name, source in contract["source_of"].items():
        assert module._spec_hash(sources[source][name]) == contract["spec_hashes"][name]
        assert module.pg_registered_sql.normalized_hash(sources[source][name]["query"]) == contract["sql_hashes"][name]


def test_original_single_character_mutation_refused(sandbox):
    path = sandbox / "custom-metrics/postgresql/standard.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc[next(iter(doc))]["query"] += "x"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    expect_refusal(sandbox, "기본/선택 원본 변조")


def test_original_copy_under_aki_name_not_exempt(sandbox):
    path = sandbox / "custom-metrics/postgresql/standard.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    query = next(value["query"] for value in doc.values() if "query_to_xml" in value["query"])
    append_block(sandbox, query=query)
    expect_refusal(sandbox, "PG 등록 SQL")


def test_registered_sql_module_parity():
    relative = "scripts/lib/pg_registered_sql.py"
    assert (ROOT / relative).read_bytes() == (ROOT / "installer" / relative).read_bytes()
