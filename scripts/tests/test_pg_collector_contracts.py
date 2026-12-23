"""Static contracts of the PostgreSQL custom collectors and the exporter chart defaults.

No database, AWS or kubectl access: every assertion is derived from the files in this repository.
"""
import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COLLECTORS = ROOT / "custom-metrics/postgresql"


def test_collector_builder_preserves_optional_off_and_tier_names():
    spec = importlib.util.spec_from_file_location("pg_query_builder_under_test", ROOT / "scripts/build-pg-queries.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    normal = module.build()
    assert 'pg_opt_pgstattuple_bloat' not in normal
    for key in ['pg_std_vacuum_horizon', 'pg_std_toast_dead_tuples', 'pg_deep_index_drop_safety', 'pg_deep_index_drop_scope']:
        assert key in normal
    optional = module.build(optional=['pgstattuple-bloat'])
    assert optional['pg_opt_pgstattuple_bloat']['cache_seconds'] == 86400
    assert 'LIMIT 5' in optional['pg_opt_pgstattuple_bloat']['query']


def test_builtin_exporter_auto_discovers_databases():
    values = yaml.safe_load((ROOT / "helm-charts/postgres-exporter/values.yaml").read_text(encoding="utf-8"))
    assert "autoDiscoverDatabases" not in values["config"]  # chart 6.5 ignores this key
    envs = {entry["name"]: entry["value"] for entry in values["extraEnvs"]}
    assert envs["PG_EXPORTER_AUTO_DISCOVER_DATABASES"] == "true"
    assert values["config"]["disableCollectorDatabase"] is False


def test_horizon_collector_is_instance_wide():
    block = (COLLECTORS / "standard.yaml").read_text(encoding="utf-8").split("pg_std_vacuum_horizon:", 1)[1]
    backend = block.split("UNION ALL", 1)[0]
    assert "MAX(age(backend_xmin))" in backend
    assert "datname" not in backend


def test_index_drop_collector_checks_constraints_before_replica_identity():
    """A constraint-backed index never reaches the indisreplident rule."""
    deep = (COLLECTORS / "deep.yaml").read_text(encoding="utf-8")
    verdicts = deep.split("), verdicts AS (", 1)[1].split("FROM ident", 1)[0]
    assert verdicts.index("backs_constraint OR internal_dependency") < verdicts.index("WHEN indisreplident")
