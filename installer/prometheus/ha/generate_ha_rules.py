#!/usr/bin/env python3
"""Generate the dbha: canonical HA recording rules, legacy aliases and ha-query-map.json.

Two exporter replicas scrape the same DB independently. This generator emits one
logical series per raw metric by stripping only replica-identity labels, after
gating every replica's sample on its own `up` state and sample freshness.

Aggregation is MAX: max of the live gauges, and max of the per-replica rate()
for counters, with rate computed BEFORE the gate is applied. The user accepted
either MAX or average; MAX is kept deliberately to preserve the pre-existing
semantics of every legacy recorded name, and is an implementation choice.
If every source is dead or stale the expression yields an empty vector, i.e.
NO_DATA — never 0 and never a stale carried value.

Usage:
  generate_ha_rules.py --out-dir <repo>/prometheus          # write rules + map
  generate_ha_rules.py --out-dir <repo>/prometheus --check  # fail on drift
  generate_ha_rules.py --inventory <path> [<path> ...]      # report leaves missing from spec
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SPEC = os.path.join(HERE, "ha-metric-spec.yaml")

CANONICAL_FILE = "recording-rules-ha-canonical.yaml"
ALIAS_FILE = "recording-rules-ha-aliases.yaml"
MAP_FILE = os.path.join("ha", "ha-query-map.json")

GENERATED_BANNER = (
    "# GENERATED FILE — do not edit by hand.\n"
    "# Source of truth: prometheus/ha/ha-metric-spec.yaml\n"
    "# Regenerate: python prometheus/ha/generate_ha_rules.py --out-dir prometheus\n"
    "# Verify:     python prometheus/ha/generate_ha_rules.py --out-dir prometheus --check\n"
    "# This file is byte-identical in the production/ and workshop/ repositories\n"
    "# and must be loaded by BOTH environments.\n"
)


class Contract:
    def __init__(self, raw: dict):
        self.prefix = raw["canonical_prefix"]
        self.gauge_suffix = raw["gauge_suffix"]
        self.rate_suffix = raw["rate_suffix"]
        self.observed_suffix = raw["observed_at_suffix"]
        self.aggregator = raw["aggregator"]
        self.rate_window = raw["rate_window"]
        self.freshness = int(raw["freshness_seconds"])
        self.replica_labels = list(raw["replica_labels"])
        self.join_labels = list(raw["join_labels"])
        self.carry_labels = list(raw["carry_labels"])
        self.live_selector = raw["live_selector"]
        self.scrape_duration_selector = raw["scrape_duration_selector"]
        self.interval = raw["rule_interval"]

    @property
    def without_clause(self) -> str:
        return "without(" + ", ".join(self.replica_labels) + ")"

    @property
    def on_clause(self) -> str:
        return "on(" + ", ".join(self.join_labels) + ")"

    def name(self, metric: str, suffix: str) -> str:
        return f"{self.prefix}:{metric}:{suffix}"

    def live_gate(self, indent: str) -> str:
        """Inline per-replica liveness gate.

        Inlined rather than joined against the recorded dbha:exporter_live so the
        gate never lags a rule-group evaluation behind, and so native Prometheus
        staleness (~5m, longer than our budget) can never keep a dead replica
        inside the aggregation.
        """
        return (
            f"{indent}and {self.on_clause} (\n"
            f"{indent}  ({self.live_selector} == 1)\n"
            f"{indent}  and ((time() - timestamp({self.live_selector})) <= {self.freshness})\n"
            f"{indent})"
        )

    def finite(self, expr: str, indent: str) -> str:
        return (
            f"{indent}and ({expr} == {expr})\n"
            f"{indent}and (abs({expr}) != +Inf)"
        )

    def fresh_sample(self, metric: str, indent: str) -> str:
        return f"{indent}and ((time() - timestamp({metric})) <= {self.freshness})"

    def gated_raw(self, metric: str, indent: str) -> str:
        return "\n".join([
            f"{indent}{metric}",
            self.live_gate(indent),
            self.fresh_sample(metric, indent),
            self.finite(metric, indent),
        ])

    def gated_source_timestamp(self, metric: str, indent: str) -> str:
        """Original scrape timestamp of the live sources.

        `timestamp()` must wrap ONLY the raw selector. `timestamp(RAW and <gate>)`
        timestamps the *result of a binary operation*, and a computed sample carries
        the rule evaluation time, so the original scrape time is lost (proved with
        promtool: gate-inside returns the eval time, gate-outside returns the real
        sample time). Therefore the gate is applied OUTSIDE timestamp().
        Matching: the up-gate needs on(<join labels>) because `up` has none of the
        metric's extra dimensions; the RAW-derived gates match on the full label set
        (__name__ is excluded from vector matching), which keeps the filter
        dimension-exact instead of leaking across datname/relname/wait_type.
        """
        return "\n".join([
            f"{indent}timestamp({metric})",
            self.live_gate(indent),
            self.fresh_sample(metric, indent),
            self.finite(metric, indent),
        ])

    def gated_rate(self, metric: str, indent: str) -> str:
        rate = f"rate({metric}[{self.rate_window}])"
        return "\n".join([
            f"{indent}{rate}",
            self.live_gate(indent),
            self.fresh_sample(metric, indent),
            self.finite(rate, indent),
        ])


def leaf_rules(c: Contract, metric: str, kind: str) -> list[dict]:
    """max (gauge value / counter snapshot), rate5m (counters), observed_at."""
    rules: list[dict] = []
    agg = c.aggregator

    snapshot_doc = (
        "# counter snapshot — value only, never wrap in rate()/increase()\n"
        if kind == "counter" else ""
    )
    rules.append({
        "record": c.name(metric, c.gauge_suffix),
        "expr": (
            f"{snapshot_doc}{agg} {c.without_clause} (\n"
            f"{c.gated_raw(metric, '  ')}\n"
            f")\n"
        ),
    })

    if kind == "counter":
        rules.append({
            "record": c.name(metric, c.rate_suffix),
            "expr": (
                f"# rate() per replica FIRST, liveness gate AFTER rate, then {agg}\n"
                f"{agg} {c.without_clause} (\n"
                f"{c.gated_rate(metric, '  ')}\n"
                f")\n"
            ),
        })

    rules.append({
        "record": c.name(metric, c.observed_suffix),
        "expr": (
            "# original raw sample timestamp (unix seconds) of the live sources,\n"
            "# NOT the rule evaluation time. timestamp() wraps the raw selector only;\n"
            "# the liveness/freshness/finite gate is applied OUTSIDE timestamp(),\n"
            "# because timestamping a binary-operation result yields the evaluation\n"
            "# time and destroys the real scrape time.\n"
            f"min {c.without_clause} (\n"
            f"{c.gated_source_timestamp(metric, '  ')}\n"
            f")\n"
        ),
    })
    return rules


def health_rules(c: Contract) -> list[dict]:
    carry = "account_id, region, db_instance, db_engine"
    live = (
        f"({c.live_selector} == 1)\n"
        f"and ((time() - timestamp({c.live_selector})) <= {c.freshness})\n"
    )
    # Explicit 0 while the target still exists but nothing about it is live, so the
    # all-down condition is alertable instead of silently going no-data. Empty only
    # once the target itself disappears from service discovery.
    def zero_floor(by: str) -> str:
        return f"or (0 * max by ({by}) ({c.live_selector}))\n"

    return [
        {
            "record": f"{c.prefix}:exporter_live",
            "expr": (
                "# per-replica liveness marker (value 1): scrape succeeded AND the up\n"
                f"# sample itself is at most {c.freshness}s old. Published for health panels\n"
                "# and AI; the dbha: metric rules inline the same predicate.\n"
                + live
            ),
        },
        {
            "record": f"{c.prefix}:exporter_live_replicas_by_job",
            "expr": (
                "# live replica count PER SCRAPE JOB. A database is normally scraped by\n"
                "# more than one job (base exporter Deployment plus any sidecar/custom\n"
                "# metrics job), so counting every live series per DB would report the\n"
                "# sum of all jobs as if it were the replica count of one Deployment.\n"
                "# This per-job series is the honest replica count and the correct target\n"
                "# for per-Deployment HA alerting.\n"
                f"count by ({carry}, job) ({c.prefix}:exporter_live == 1)\n"
                + zero_floor(f"{carry}, job")
            ),
        },
        {
            "record": "db:exporter_live_replicas",
            "expr": (
                "# per-DB headline replica count = replicas of the DB's largest scrape\n"
                "# job. max (not sum) over job so a sidecar job cannot inflate the count\n"
                "# and make a single-replica exporter look highly available.\n"
                f"max by ({carry}) ({c.prefix}:exporter_live_replicas_by_job)\n"
            ),
        },
        {
            "record": "db:exporter_up_count",
            "expr": (
                "# legacy name. Three defects repaired, name and 'count of healthy\n"
                "# scrapes' meaning kept:\n"
                "#  1. job=\"db-exporters\" never existed in the Workshop scrape pipeline\n"
                "#     (ADOT leftover) -> db_instance!=\"\" is the label contract the\n"
                "#     deployment owner guarantees on DB exporter targets.\n"
                "#  2. count(up == 1) returned EMPTY, not 0, when every replica was down\n"
                "#     -> explicit 0 floor while the target still exists.\n"
                "#  3. counted across scrape jobs -> max over job, like the live count.\n"
                f"max by ({carry}) (\n"
                f"  count by ({carry}, job) ({c.live_selector} == 1)\n"
                f"  {zero_floor(f'{carry}, job').rstrip()}\n"
                f")\n"
            ),
        },
        {
            "record": "db:exporter_available",
            "expr": (
                "# legacy 1/0 availability flag. Previously max(up) un-gated, which kept\n"
                "# reporting 1 for the whole staleness lookback after the last scrape\n"
                f"# stopped. Now derived from the {c.freshness}s-gated live count, so it is 1 only\n"
                "# while at least one replica is genuinely fresh, 0 while the target\n"
                "# exists with nothing live, and empty once the target is gone.\n"
                "clamp_max(db:exporter_live_replicas, 1)\n"
            ),
        },
        {
            "record": "db:exporter_scrape_duration",
            "expr": f"max {c.without_clause} ({c.scrape_duration_selector})\n",
        },
    ]


def build_canonical(spec: dict, c: Contract) -> dict:
    groups = [{
        "name": f"{c.prefix}_source_health",
        "interval": c.interval,
        "rules": health_rules(c),
    }]
    for engine, leaves in spec["leaves"].items():
        rules: list[dict] = []
        for leaf in leaves:
            rules.extend(leaf_rules(c, leaf["name"], leaf["kind"]))
        groups.append({
            "name": f"{c.prefix}_{engine}_raw",
            "interval": c.interval,
            "rules": rules,
        })
    return {"groups": groups}


def build_aliases(spec: dict, c: Contract) -> dict:
    groups = []
    for g in spec["aliases"]:
        rules = []
        for r in g["rules"]:
            expr = r["expr"]
            rules.append({
                "record": r["record"],
                "expr": expr if expr.endswith("\n") else expr + "\n",
                "labels": {"source": "recording_rule"},
            })
        groups.append({"name": g["group"], "interval": c.interval, "rules": rules})
    return {"groups": groups}


def build_map(spec: dict, c: Contract) -> dict:
    metrics: dict[str, dict] = {}
    for engine, leaves in spec["leaves"].items():
        for leaf in leaves:
            m, kind = leaf["name"], leaf["kind"]
            entry = {
                "engine": engine,
                "kind": kind,
                "max": c.name(m, c.gauge_suffix),
                "observed_at": c.name(m, c.observed_suffix),
                "rule_file": CANONICAL_FILE,
                "group": f"{c.prefix}_{engine}_raw",
                "rate_safe": False,
            }
            if kind == "counter":
                entry["rate5m"] = c.name(m, c.rate_suffix)
            metrics[m] = entry

    aliases: dict[str, dict] = {}
    canonical_ref = re.compile(rf"{c.prefix}:[a-zA-Z_][a-zA-Z0-9_]*:(?:{c.gauge_suffix}|{c.rate_suffix})")
    for g in spec["aliases"]:
        for r in g["rules"]:
            aliases[r["record"]] = {
                "expr": " ".join(r["expr"].split()),
                "group": g["group"],
                "rule_file": ALIAS_FILE,
                "reads": sorted(set(canonical_ref.findall(r["expr"]))),
            }

    return {
        "schema_version": 1,
        "spec_version": spec["version"],
        "contract": {
            "aggregator": c.aggregator,
            "gauge_series": f"{c.prefix}:<RAW_METRIC>:{c.gauge_suffix}",
            "counter_rate_series": f"{c.prefix}:<RAW_METRIC>:{c.rate_suffix}",
            "counter_snapshot_series": f"{c.prefix}:<RAW_METRIC>:{c.gauge_suffix}",
            "observed_at_series": f"{c.prefix}:<RAW_METRIC>:{c.observed_suffix}",
            "observed_at_unit": "unix_seconds",
            "observed_at_semantics": "min original raw sample timestamp over live sources, not rule eval time",
            "rate_window": c.rate_window,
            "freshness_seconds": c.freshness,
            "stripped_labels": c.replica_labels,
            "health_join_labels": c.join_labels,
            "consumer_carry_labels": c.carry_labels,
            "preserved_metric_dimensions": "all (datname/relname/schemaname/state/mode/wait_type/database/db/... survive; sum AFTER dedup)",
            "all_sources_dead": "empty vector => NO_DATA (never 0, never stale-held)",
            "live_selector": c.live_selector,
            "cloudwatch_note": "aws_* / rds:* / elasticache:* / dynamodb:* series are NOT gated on DB exporter health and keep their own names",
            "health_series": [
                f"{c.prefix}:exporter_live",
                "db:exporter_live_replicas",
                "db:exporter_up_count",
                "db:exporter_available",
                "db:exporter_scrape_duration",
            ],
        },
        "metrics": dict(sorted(metrics.items())),
        "aliases": dict(sorted(aliases.items())),
    }


class _Dumper(yaml.SafeDumper):
    pass


def _str_presenter(dumper, data):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str_presenter)


def dump_rules(doc: dict, header: str) -> str:
    body = yaml.dump(doc, Dumper=_Dumper, sort_keys=False, width=10000,
                     default_flow_style=False, allow_unicode=True)
    return header + body


CANONICAL_HEADER = GENERATED_BANNER + """#
# dbha: canonical HA layer — one logical series per raw DB exporter metric.
#
#   dbha:<RAW>:max         gauges: max over live replicas
#                          counters: snapshot of the cumulative value (never rate() it)
#   dbha:<RAW>:rate5m      counters: max of per-replica rate(RAW[5m]); rate FIRST, gate AFTER
#   dbha:<RAW>:observed_at min original raw sample timestamp (unix seconds) over live sources
#
# Only replica-identity labels are dropped. db_instance, db_engine, account_id,
# region, namespace, job, instance and every metric-native dimension survive, so
# consumers aggregate dimensions AFTER replica dedup.
#
# Chart and AI read exactly these names. Legacy names are preserved in
# recording-rules-ha-aliases.yaml, defined over this layer.
#
# CloudWatch/YACE (aws_*) is deliberately out of scope here: those series are not
# exporter-replicated and must never be gated on DB exporter health.
"""

ALIAS_HEADER = GENERATED_BANNER + """#
# Legacy recording-rule names, re-based on the dbha: canonical layer.
# Names and MAX semantics are unchanged; only the input changed from raw per-pod
# series to live-gated canonical series. Both namespaces are emitted in both
# environments so dashboards and the AI agent resolve the same names everywhere:
#   <engine>:<metric>:max   (PRODUCTION legacy namespace)
#   db:<metric>             (Workshop legacy namespace)
"""

# Include Oracle prefixes so Oracle chart/AI leaves cannot escape coverage checks.
METRIC_RX = re.compile(r"(?<![a-zA-Z0-9_:])((?:mysql|pg|mssql|sqlserver|redis|oracle|oracledb)_[a-z0-9_]+)")
INVENTORY_EXCLUDE = {
    "mysql_ha_dedup", "mssql_ha_dedup", "redis_ha_dedup", "mysql_recording_rules",
    "sqlserver_recording_rules", "redis_recording_rules", "pg_extend", "pg_ls_waldir",
    "pg_stat_wal", "mysql_exporter", "mssql_exporter", "redis_exporter",
    "mssql_buffer_cache_hit_ratio", "mssql_memory_grants_pending", "mssql_sql_compilations",
    "mssql_lock_waits", "mssql_waitstats", "mssql_database_filesize_bytes",
    "mssql_tempdb_space_used_mb", "mssql_performance_value", "pg_replication_lag_seconds",
    "mysql_global_status_innodb_row_lock_time_avg",
}

# Directories that DEFINE exporter metrics (sql_exporter / sidecar query files) or
# that only exercise them in fixtures. A metric appearing solely here is not consumed
# by any chart or AI query, so it is intentionally not aliased into the HA layer.
INVENTORY_EXCLUDE_DIRS = ("custom-metrics", "tests", "test", "fixtures", "ha")

# Only files that actually contain PromQL are scanned. Python sources are skipped on
# purpose: they are full of SQL identifiers (pg_terminate_backend, pg_stat_statements)
# and module names that match the metric-name shape but are not Prometheus series.
INVENTORY_SCAN_SUFFIXES = (".json", ".yaml", ".yml")
# Paths whose missing leaves BLOCK the HA contract: these are the chart and AI-query
# consumers the canonical/alias layer is contracted to cover.
INVENTORY_BLOCKING_PATHS = ("dashboards", "ai-agent/promql")
# Non-blocking inventory: absence from the recording map alone does not prove
# an HA defect. Alert-only leaves may use query-time liveness gating and dedup.
# Validate those semantics with alerting/tests/ha_alert_rules_test.yaml.
INVENTORY_INFO_PATHS = ("alerting/", "prometheus/")


def inventory(spec: dict, paths: list[str]) -> int:
    known = {leaf["name"] for leaves in spec["leaves"].values() for leaf in leaves}
    seen: dict[str, set[str]] = collections.defaultdict(set)
    for root in paths:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "__pycache__", ".pytest_cache")
                           and d not in INVENTORY_EXCLUDE_DIRS]
            for fn in filenames:
                if not fn.endswith(INVENTORY_SCAN_SUFFIXES):
                    continue
                fp = os.path.join(dirpath, fn)
                rel = fp.replace("\\", "/")
                if CANONICAL_FILE in fn or ALIAS_FILE in fn or fn == os.path.basename(DEFAULT_SPEC):
                    continue
                if not any(sub in rel for sub in INVENTORY_BLOCKING_PATHS + INVENTORY_INFO_PATHS):
                    continue
                with open(fp, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                for m in METRIC_RX.findall(text):
                    if m in known or m in INVENTORY_EXCLUDE:
                        continue
                    # A truncated regex/prefix fragment (e.g. "sqlserver_rt_" used inside a
                    # metric-name matcher) is not a distinct leaf: it already resolves to
                    # covered leaves. Reporting it would be a false positive.
                    if m.endswith("_") or any(k.startswith(m) for k in known):
                        continue
                    # Rule-group names (`name: mysql_alerts`) share the metric-name shape.
                    if m.endswith(("_alerts", "_performance")):
                        continue
                    seen[m].add(fp.replace("\\", "/"))
    blocking, info = {}, {}
    for metric, files in seen.items():
        if any(sub in fp for fp in files for sub in INVENTORY_BLOCKING_PATHS):
            blocking[metric] = files
        else:
            info[metric] = files

    def dump(title: str, found: dict) -> None:
        print(f"inventory: {len(found)} raw leaf/leaves {title}:")
        for metric in sorted(found):
            print(f"  {metric}")
            for fp in sorted(found[metric]):
                print(f"      {fp}")

    if info:
        dump("outside the recording map (informational; query-time HA semantics require alert tests)", info)
    if not blocking:
        print("inventory: OK — every chart/AI-consumed raw leaf is covered by the spec "
              f"({len(known)} leaves)")
        return 0
    dump("consumed by a chart or AI query but MISSING from the spec", blocking)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", default=DEFAULT_SPEC)
    ap.add_argument("--out-dir", help="repository prometheus/ directory")
    ap.add_argument("--check", action="store_true", help="verify on-disk files match, write nothing")
    ap.add_argument("--inventory", nargs="+", metavar="PATH",
                    help="scan PATHs for consumed raw leaves missing from the spec")
    args = ap.parse_args()

    with open(args.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    c = Contract(spec["contract"])

    if args.inventory:
        return inventory(spec, args.inventory)
    if not args.out_dir:
        ap.error("--out-dir is required unless --inventory is used")

    artifacts = {
        CANONICAL_FILE: dump_rules(build_canonical(spec, c), CANONICAL_HEADER),
        ALIAS_FILE: dump_rules(build_aliases(spec, c), ALIAS_HEADER),
        MAP_FILE: json.dumps(build_map(spec, c), indent=2, ensure_ascii=False) + "\n",
    }

    drift = []
    for rel, content in artifacts.items():
        path = os.path.join(args.out_dir, rel)
        if args.check:
            try:
                with open(path, encoding="utf-8") as fh:
                    current = fh.read()
            except FileNotFoundError:
                drift.append(f"{rel}: missing")
                continue
            if current != content:
                drift.append(f"{rel}: differs from generated output")
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        print(f"wrote {path} ({len(content)} bytes)")

    if args.check:
        if drift:
            for d in drift:
                print(f"DRIFT {d}", file=sys.stderr)
            return 1
        print("check: OK — generated artifacts match the spec")
    else:
        n_leaves = sum(len(v) for v in spec["leaves"].values())
        n_alias = sum(len(g["rules"]) for g in spec["aliases"])
        print(f"{n_leaves} raw leaves, {n_alias} legacy aliases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
