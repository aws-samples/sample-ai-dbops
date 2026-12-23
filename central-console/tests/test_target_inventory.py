"""target_inventory 오프라인 테스트 — 실 AWS/DB/네트워크 호출 0. 가짜 instant 클라이언트와 임시 파일만 쓴다."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "scripts" / "lib"))

from dbops_console import target_inventory as ti, targets
from dbops_console.platform_health import Health

REAL_REPO = ROOT.parent
NOW = 1_800_000_000.0
CLUSTER = "db-monitoring-eks"
ACCOUNT = "111111111111"
OTHER_ACCOUNT = "222222222222"
REGION = "ap-northeast-2"
TMP_BASE = Path(os.environ.get("DBOPS_TEST_TMP") or (Path.home() / ".aki" / "tmp"))

REGISTRY = """version: 1
targets:
  - id: pg-one
    engine: postgresql
    host: 10.0.0.5
    port: 5432
    database: appdb
    secret: {name: manual-pg-cred}
    grade: gold
    labels: {team: data}
    reason: initial
  - id: vk-one
    engine: valkey
    host: 10.0.0.9
    secret: {name: manual-vk-cred}
"""

CONFIG = """aws_region: "ap-northeast-2"
aws_account_id: "111111111111"
eks:
  cluster_name: "db-monitoring-eks"
alerting:
  slack_webhook_url: "https://hooks.example.invalid/SHOULD-NOT-APPEAR"
databases:
  aurora_mysql:
    - name: "prod-mysql"
      endpoint: "prod.cluster-x.ap-northeast-2.rds.amazonaws.com"
      port: 3306
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111111111111:secret:prod-mysql"
      password: "INLINE-SECRET-VALUE"
  aurora_postgresql: []
  dynamodb:
    - table_name: "UserSessions"
"""

DAILY = """daily:
  enabled: false
  targets:
    - id: daily-pg
      engine: postgresql
      host: 10.0.0.5
      port: 5432
      database: appdb
      secret_name: daily-pg-cred
      exporter_deployment: postgres-exporter-pg-one
"""

def series(instance, *, engine="aurora_mysql", job="mysql", value=1.0, stamp=NOW - 10,
           account=ACCOUNT, region=REGION, cluster=CLUSTER, pod="p-0", source=None):
    labels = {"job": job, "db_instance": instance, "instance": instance, "db_engine": engine,
              "pod": pod, "namespace": "db-monitoring", "cluster": cluster}
    if account:
        labels["account_id"] = account
    if region:
        labels["region"] = region
    if source:
        labels["db_source"] = source
    return {"labels": labels, "value": value, "sample_ts": stamp}


def observation(items, *, status="ok", cluster=CLUSTER, epoch=NOW, unscoped=None):
    return {"schema": ti.OBSERVATION_SCHEMA, "status": status, "reason": None,
            "observed_at": "x", "observed_at_epoch": epoch,
            "origin": {"cluster_name": cluster}, "series": items,
            "series_total": len(items),
            "unscoped": unscoped if unscoped is not None else {"status": "ok", "by_job": {}}}


def by_key(result):
    return {row["key"]: row for row in result["items"]}


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def instant(self, promql, at=None):
        self.calls.append((promql, at))
        for needle, answer in self.responses:
            if needle(promql):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError("unexpected query %s" % promql)


def vector(entries):
    return {"resultType": "vector", "result": entries}


def health(client, **kwargs):
    options = dict(region=REGION, workspace_id="ws-12345678-abcd-ef01-2345-6789abcdef01",
                   cluster_name=CLUSTER, enabled=True, clock=lambda: NOW)
    options.update(kwargs)
    backend = Health(**options)
    backend._client = client
    return backend


class Fixture:
    def __init__(self, variant="production"):
        TMP_BASE.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(prefix="ti-", dir=str(TMP_BASE))
        self.root = Path(self._tmp.name).resolve()
        lib = self.root / "scripts" / "lib"
        lib.mkdir(parents=True)
        for name in ("dbops_manual", "dbops_retirement"):
            source = REAL_REPO / "scripts" / "lib" / name
            if source.is_dir():
                shutil.copytree(source, lib / name,
                                ignore=shutil.ignore_patterns("__pycache__"))
        if variant == "production":
            (self.root / "deploy.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            (self.root / "config.yaml").write_text(CONFIG, encoding="utf-8")
        else:
            (self.root / "scripts" / "central-sync.sh").write_text("#!/bin/bash\n",
                                                                   encoding="utf-8")

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def close(self):
        self._tmp.cleanup()


def tearDownModule():
    targets.catalog(str(REAL_REPO))


class ProductionSources(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture("production")
        self.fx.write("central-console/manual-targets/registry.yaml", REGISTRY)
        self.fx.write(ti.DAILY_CONFIG, DAILY)

    def tearDown(self):
        self.fx.close()

    def test_without_observation_nothing_is_called_collected_or_zero(self):
        result = ti.read(self.fx.root)
        self.assertEqual(result["coverage"]["status"], "unavailable")
        self.assertFalse(result["coverage"]["complete"])
        self.assertIn("observation_not_loaded", result["coverage"]["reasons"])
        self.assertIsNone(result["counts"]["observed_groups"])
        self.assertIsNone(result["counts"]["by_source"]["prometheus_up"])
        rows = by_key(result)
        self.assertEqual(rows["manual/pg-one"]["collection"]["status"], "unavailable")
        self.assertIsNone(rows["manual/pg-one"]["collection"]["series_total"])
        self.assertEqual(result["counts"]["by_source"]["manual_registry"], 2)
        self.assertEqual(result["counts"]["by_collection_status"]["up"], 0)

    def test_manual_row_carries_serializable_target_and_exact_engine_selector(self):
        rows = by_key(ti.read(self.fx.root))
        pg = rows["manual/pg-one"]
        self.assertTrue(pg["editable"])
        self.assertNotIn("namespace", pg["manual_target"])
        self.assertEqual(pg["manual_target"]["labels"], {"team": "data"})
        self.assertEqual(pg["manual_target"]["secret"]["name"], "manual-pg-cred")
        self.assertEqual(pg["manual_target"]["secret"]["keys"],
                         {key: key for key in ("password", "username")})   # default key names map to themselves
        self.assertEqual(pg["secret_ref"]["keys"], pg["manual_target"]["secret"]["keys"])
        self.assertEqual(pg["exclusion_selector"],
                         {"source": "manual", "engine": "postgresql", "instance": "pg-one"})
        vk = rows["manual/vk-one"]
        self.assertEqual(vk["engine"], "valkey")
        self.assertEqual(vk["engine_family"], "redis")
        self.assertEqual(vk["exclusion_selector"]["engine"], "valkey")
        self.assertEqual(vk["exclusion_key"], "manual:valkey:vk-one")
        self.assertNotIn("account_id", vk["exclusion_selector"])

    def test_declared_rows_never_echo_credentials(self):
        result = ti.read(self.fx.root)
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("INLINE-SECRET-VALUE", text)
        self.assertNotIn("SHOULD-NOT-APPEAR", text)
        row = by_key(result)["declared/production/aurora_mysql/prod-mysql"]
        self.assertEqual(row["secret_ref"]["kind"], "aws_secretsmanager_arn")
        self.assertIn("inline_credential_field_ignored:password", row["notes"])
        self.assertEqual(row["exclusion_selector"],
                         {"source": "aws", "engine": "mysql", "instance": "prod-mysql",
                          "account_id": ACCOUNT, "region": REGION, "cluster": CLUSTER})
        self.assertEqual(row["exclusion_key"],
                         "aws:%s:%s:%s:mysql:prod-mysql" % (CLUSTER, ACCOUNT, REGION))
        dynamo = by_key(result)["declared/production/dynamodb/UserSessions"]
        self.assertIsNone(dynamo["exclusion_selector"])
        self.assertEqual(dynamo["exclusion_unavailable_reason"], "engine_not_excludable")

    def test_daily_targets_are_listed_but_not_called_collected(self):
        result = ti.read(self.fx.root, observation(
            [series("pg-one", engine="postgresql", job="postgresql-manual",
                    source=ti.MANUAL_DB_SOURCE, account=None, region=None)]), now=NOW)
        row = by_key(result)["declared/daily/daily-pg"]
        self.assertEqual(row["source"], "daily_declared")
        self.assertEqual(row["collection"]["status"], "not_observable")
        self.assertIsNone(row["exclusion_selector"])
        self.assertTrue(any(c.startswith("same_endpoint:") for c in row["conflicts"]))

    def test_config_parse_failure_is_an_error_not_an_empty_list(self):
        self.fx.write("config.yaml", "databases: [unclosed\n")
        result = ti.read(self.fx.root)
        source = {item["id"]: item for item in result["sources"]}["production_config"]
        self.assertEqual(source["status"], "error")
        self.assertIsNone(source["count"])
        self.assertIn("source_error:production_config", result["coverage"]["reasons"])
        self.assertIn("manual/pg-one", by_key(result))

    def test_registry_failure_is_an_error_not_an_empty_list(self):
        self.fx.write("central-console/manual-targets/registry.yaml",
                      "version: 1\ntargets:\n  - id: Bad Id\n    engine: mysql\n")
        result = ti.read(self.fx.root)
        source = {item["id"]: item for item in result["sources"]}["manual_registry"]
        self.assertEqual(source["status"], "error")
        self.assertIsNone(result["counts"]["by_source"]["manual_registry"])
        self.assertIn("source_error:manual_registry", result["coverage"]["reasons"])

    def test_missing_registry_is_reported_as_missing(self):
        (self.fx.root / "central-console/manual-targets/registry.yaml").unlink()
        source = {item["id"]: item for item in ti.read(self.fx.root)["sources"]}[
            "manual_registry"]
        self.assertEqual(source["status"], "missing")

    def test_relative_repo_is_refused(self):
        with self.assertRaises(ValueError):
            ti.read("relative/repo")


class MergeAndFreshness(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture("production")
        self.fx.write("central-console/manual-targets/registry.yaml", REGISTRY)

    def tearDown(self):
        self.fx.close()

    def test_declared_merges_only_exact_scope_and_other_account_stays_separate(self):
        result = ti.read(self.fx.root, observation([
            series("prod-mysql", pod="p-0"), series("prod-mysql", pod="p-1"),
            series("prod-mysql", account=OTHER_ACCOUNT)]), now=NOW)
        rows = by_key(result)
        declared = rows["declared/production/aurora_mysql/prod-mysql"]
        self.assertEqual(declared["collection"]["status"], "up")
        self.assertEqual(declared["collection"]["series_total"], 2)
        self.assertIn("observed", declared["sources"])
        other = "observed/aws/%s/%s/%s/mysql/prod-mysql" % (CLUSTER, OTHER_ACCOUNT, REGION)
        self.assertIn(other, rows)
        self.assertEqual(rows[other]["exclusion_selector"]["account_id"], OTHER_ACCOUNT)
        self.assertIn("same_name:" + other, declared["conflicts"])
        self.assertIn("DB 연결 정상 판정은 아닙니다", declared["collection"]["reason"])

    def test_scope_unknown_declared_is_never_merged_with_two_accounts(self):
        self.fx.write("config.yaml", CONFIG.replace('aws_account_id: "111111111111"',
                                                    'aws_account_id: ""'))
        result = ti.read(self.fx.root, observation([
            series("prod-mysql"), series("prod-mysql", account=OTHER_ACCOUNT)]), now=NOW)
        rows = by_key(result)
        declared = rows["declared/production/aurora_mysql/prod-mysql"]
        self.assertEqual(declared["collection"]["status"], "missing")
        self.assertIn("scope_unknown_not_merged", declared["conflicts"])
        self.assertNotIn("observed", declared["sources"])
        self.assertIsNone(declared["exclusion_selector"])
        self.assertEqual(declared["exclusion_unavailable_reason"], "account_id_unknown")
        observed = [key for key in rows if key.startswith("observed/aws/")]
        self.assertEqual(len(observed), 2)

    def test_scope_unknown_declared_is_not_merged_even_with_one_candidate(self):
        self.fx.write("config.yaml", CONFIG.replace('aws_account_id: "111111111111"',
                                                    'aws_account_id: ""'))
        rows = by_key(ti.read(self.fx.root, observation([series("prod-mysql")]), now=NOW))
        self.assertEqual(rows["declared/production/aurora_mysql/prod-mysql"]["collection"][
            "status"], "missing")

    def test_manual_merge_requires_manual_job_and_source(self):
        result = ti.read(self.fx.root, observation([
            series("pg-one", engine="postgresql", job="postgresql-manual",
                   source=ti.MANUAL_DB_SOURCE, account=None, region=None),
            series("pg-one", engine="aurora_postgresql", job="postgresql")]), now=NOW)
        rows = by_key(result)
        self.assertEqual(rows["manual/pg-one"]["collection"]["status"], "up")
        self.assertEqual(rows["manual/pg-one"]["cluster_observed"], CLUSTER)
        separate = "observed/aws/%s/%s/%s/postgresql/pg-one" % (CLUSTER, ACCOUNT, REGION)
        self.assertIn(separate, rows)
        self.assertIn("same_name:" + separate, rows["manual/pg-one"]["conflicts"])

    def test_unregistered_manual_job_series_keeps_exact_engine(self):
        rows = by_key(ti.read(self.fx.root, observation([
            series("vk-two", engine="valkey", job="redis-manual",
                   source=ti.MANUAL_DB_SOURCE, account=None, region=None)]), now=NOW))
        row = rows["observed/manual/%s/-/-/redis/vk-two" % CLUSTER]
        self.assertEqual(row["exclusion_selector"],
                         {"source": "manual", "engine": "valkey", "instance": "vk-two"})

    def test_freshness_is_reevaluated_at_read_time(self):
        obs = observation([series("prod-mysql")])
        self.assertEqual(by_key(ti.read(self.fx.root, obs, now=NOW))[
            "declared/production/aurora_mysql/prod-mysql"]["collection"]["status"], "up")
        later = ti.read(self.fx.root, obs, now=NOW + 3600)
        self.assertEqual(by_key(later)["declared/production/aurora_mysql/prod-mysql"][
            "collection"]["status"], "stale")
        self.assertIn("observation_old", later["coverage"]["reasons"])

    def test_up0_partial_and_timestamp_missing(self):
        cases = {
            "down": [series("prod-mysql", value=0.0)],
            "partial": [series("prod-mysql", pod="a"), series("prod-mysql", pod="b", value=0.0)],
            "timestamp_missing": [series("prod-mysql", stamp=None)],
            "stale": [series("prod-mysql", stamp=NOW + 3600)],
        }
        for expected, items in cases.items():
            with self.subTest(expected=expected):
                row = by_key(ti.read(self.fx.root, observation(items), now=NOW))[
                    "declared/production/aurora_mysql/prod-mysql"]
                self.assertEqual(row["collection"]["status"], expected)

    def test_no_data_and_missing_are_different(self):
        empty = by_key(ti.read(self.fx.root, observation([]), now=NOW))
        self.assertEqual(empty["manual/pg-one"]["collection"]["status"], "no_data")
        other = by_key(ti.read(self.fx.root, observation([series("x-db")]), now=NOW))
        self.assertEqual(other["manual/pg-one"]["collection"]["status"], "missing")

    def test_out_of_scope_cluster_series_are_skipped(self):
        result = ti.read(self.fx.root, observation([
            series("prod-mysql", cluster="other-eks")]), now=NOW)
        self.assertEqual(result["counts"]["out_of_scope_series"], 1)
        self.assertIn("out_of_scope_series_skipped", result["coverage"]["reasons"])
        self.assertFalse(any(key.startswith("observed/") for key in by_key(result)))

    def test_bad_origin_cluster_fails_closed(self):
        for bad in (None, "", 'x"}or{', "a b"):
            with self.subTest(cluster=bad):
                result = ti.read(self.fx.root, observation([series("prod-mysql")],
                                                           cluster=bad), now=NOW)
                self.assertEqual(result["coverage"]["status"], "unavailable")
                self.assertIsNone(result["counts"]["observed_groups"])

    def test_limit_and_lead_fallback_are_not_zero(self):
        limit = ti.read(self.fx.root, {"status": "limit", "reason": "too_many_series:3>2",
                                       "series": []}, now=NOW)
        self.assertEqual(by_key(limit)["manual/pg-one"]["collection"]["status"], "limit")
        self.assertIsNone(limit["counts"]["observed_groups"])
        fallback = ti.read(self.fx.root, {"status": "unavailable", "items": [],
                                          "reason": "운영 대상 조회 실패"}, now=NOW)
        self.assertEqual(fallback["coverage"]["status"], "unavailable")
        self.assertEqual(by_key(fallback)["manual/pg-one"]["collection"]["status"],
                         "unavailable")
        self.assertIsNone(fallback["counts"]["by_source"]["prometheus_up"])

    def test_successful_observation_is_still_partial_scope(self):
        result = ti.read(self.fx.root, observation([series("prod-mysql")]), now=NOW)
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertFalse(result["coverage"]["complete"])
        self.assertIn("scope_limited_to_prometheus_up", result["coverage"]["reasons"])

    def test_unscoped_series_are_flagged(self):
        result = ti.read(self.fx.root, observation(
            [], unscoped={"status": "ok", "by_job": {"mysql": 2}}), now=NOW)
        self.assertIn("unscoped_series_present", result["coverage"]["reasons"])


def is_ts(q):
    return q.startswith("timestamp(")


def is_unscoped(q):
    return q.startswith("count by (job)")


def is_up(q):
    return q.startswith("up{")


RAW_UP = [{"metric": {"__name__": "up", "job": "mysql", "db_instance": "prod-mysql",
                      "instance": "prod-mysql", "db_engine": "aurora_mysql",
                      "account_id": ACCOUNT, "region": REGION, "cluster": CLUSTER,
                      "pod": "p-0", "namespace": "db-monitoring", "pod_ip": "10.9.9.9"},
           "value": [NOW, "1"]}]
RAW_TS = [{"metric": {k: v for k, v in RAW_UP[0]["metric"].items() if k != "__name__"},
           "value": [NOW, str(NOW - 20)]}]


class ObserverTests(unittest.TestCase):
    def test_single_cluster_connection_preserves_raw_labels_and_excludes_named_clusters(self):
        labels = {k: v for k, v in RAW_UP[0]["metric"].items() if k != "cluster"}
        raw = [{"metric": labels, "value": [NOW, "1"]}]
        stamps = [{"metric": {k: v for k, v in labels.items() if k != "__name__"},
                   "value": [NOW, str(NOW - 20)]}]
        # 서버가 부정확한 응답을 반환하더라도 다른 cluster 계열을 목록에 합치지 않는다.
        raw += RAW_UP
        stamps += RAW_TS
        client = FakeClient([(is_ts, vector(stamps)), (is_unscoped, vector([
            {"metric": {"job": "mysql"}, "value": [NOW, "1"]}])),
                             (is_up, vector(raw))])
        backend = Health(region=REGION, cluster_name=CLUSTER, enabled=True,
                         prometheus_namespace="db-monitoring",
                         prometheus_local_port=19090, prometheus_single_cluster=True,
                         clock=lambda: NOW)
        backend._client = client
        obs = ti.Observer(backend).read()
        self.assertEqual(obs["origin"]["scope_basis"], "configured_single_cluster_endpoint")
        self.assertEqual(obs["unscoped"]["by_job"], {})
        self.assertEqual(obs["unscoped"]["accepted_by_job"], {"mysql": 1})
        self.assertNotIn("cluster", obs["series"][0]["labels"])
        self.assertTrue(all('cluster=""' in query for query, _ in client.calls))
        fx = Fixture("workshop")
        try:
            result = ti.read(fx.root, obs, now=NOW)
            rows = [row for row in result["items"] if row["source"] == "observed"]
            self.assertEqual(result["counts"]["observed_groups"], 1)
            self.assertEqual(result["counts"]["out_of_scope_series"], 1)
            self.assertEqual(rows[0]["cluster"], CLUSTER)
            self.assertEqual(rows[0]["observed_scope_basis"], "configured_single_cluster_endpoint")
            self.assertEqual(rows[0]["collection"]["status"], "up")
            self.assertEqual(rows[0]["exclusion_unavailable_reason"], "cluster_label_missing")
            self.assertIsNone(rows[0]["exclusion_selector"])
            # 로컬 연결 근거가 없으면 라벨 없는 계열을 허용하지 않는다.
            obs["origin"].pop("prometheus_local_port")
            obs["series"] = obs["series"][:1]
            result = ti.read(fx.root, obs, now=NOW)
            self.assertEqual(result["counts"]["observed_groups"], 0)
        finally:
            fx.close()

    def test_fixed_queries_with_cluster_matcher_and_raw_timestamp(self):
        client = FakeClient([(is_ts, vector(RAW_TS)), (is_unscoped, vector([])),
                             (is_up, vector(RAW_UP))])
        obs = ti.Observer(health(client)).read()
        self.assertEqual(obs["status"], "ok")
        self.assertEqual(obs["queries_sent"], 3)
        queries = [call[0] for call in client.calls]
        self.assertTrue(queries[0].startswith('up{cluster="%s",job=~"' % CLUSTER))
        self.assertEqual(queries[1], "timestamp(%s)" % queries[0])
        self.assertIn('cluster=""', queries[2])
        self.assertTrue(all(call[1] == NOW for call in client.calls))
        item = obs["series"][0]
        self.assertEqual(item["sample_ts"], NOW - 20)
        self.assertNotIn("pod_ip", item["labels"])
        self.assertFalse(obs["limits"]["arbitrary_promql"])

    def test_gate_closed_sends_nothing(self):
        client = FakeClient([])
        obs = ti.Observer(health(client, enabled=False)).read()
        self.assertEqual(obs["status"], "unavailable")
        self.assertEqual(client.calls, [])
        self.assertEqual(obs["series"], [])

    def test_invalid_cluster_sends_nothing(self):
        client = FakeClient([])
        obs = ti.Observer(health(client, cluster_name='bad"}')).read()
        self.assertEqual(obs["status"], "unavailable")
        self.assertEqual(client.calls, [])

    def test_query_failure_is_unavailable(self):
        client = FakeClient([(is_up, RuntimeError("boom secret detail"))])
        obs = ti.Observer(health(client)).read()
        self.assertEqual(obs["status"], "unavailable")
        self.assertEqual(obs["reason"], "query_failed:RuntimeError")
        self.assertNotIn("secret detail", json.dumps(obs))

    def test_timestamp_failure_is_partial_and_never_fresh(self):
        client = FakeClient([(is_ts, RuntimeError("x")), (is_unscoped, vector([])),
                             (is_up, vector(RAW_UP))])
        obs = ti.Observer(health(client)).read()
        self.assertEqual(obs["status"], "partial")
        self.assertIsNone(obs["series"][0]["sample_ts"])
        fx = Fixture("production")
        try:
            row = by_key(ti.read(fx.root, obs, now=NOW))[
                "declared/production/aurora_mysql/prod-mysql"]
            self.assertEqual(row["collection"]["status"], "timestamp_missing")
        finally:
            fx.close()

    def test_eval_time_is_not_used_as_sample_time(self):
        client = FakeClient([(is_ts, vector([])), (is_unscoped, vector([])),
                             (is_up, vector(RAW_UP))])
        obs = ti.Observer(health(client)).read()
        self.assertIsNone(obs["series"][0]["sample_ts"])

    def test_duplicate_timestamp_labels_are_not_used(self):
        client = FakeClient([(is_ts, vector(RAW_TS + RAW_TS)), (is_unscoped, vector([])),
                             (is_up, vector(RAW_UP))])
        obs = ti.Observer(health(client)).read()
        self.assertIsNone(obs["series"][0]["sample_ts"])

    def test_series_limit(self):
        client = FakeClient([(is_up, vector(RAW_UP * 3))])
        obs = ti.Observer(health(client), max_series=2).read()
        self.assertEqual(obs["status"], "limit")
        self.assertEqual(obs["series"], [])
        self.assertEqual(obs["series_total"], 3)

    def test_deadline(self):
        ticks = iter([NOW, NOW, NOW + 999, NOW + 999, NOW + 999])
        client = FakeClient([(is_ts, vector(RAW_TS)), (is_unscoped, vector([])),
                             (is_up, vector(RAW_UP))])
        obs = ti.Observer(health(client), clock=lambda: next(ticks)).read()
        self.assertEqual(obs["status"], "partial")
        self.assertIn("timestamp_query_failed:TimeoutError", obs["reason"])

    def test_not_a_vector_is_unavailable(self):
        client = FakeClient([(is_up, {"resultType": "matrix", "result": []})])
        self.assertEqual(ti.Observer(health(client)).read()["status"], "unavailable")

    def test_unavailable_observation_helper(self):
        obs = ti.unavailable_observation("x", now=NOW)
        self.assertEqual(obs["status"], "unavailable")
        self.assertIsNone(obs["series_total"])


class WorkshopSources(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture("workshop")

    def tearDown(self):
        self.fx.close()

    def test_root_without_config_declares_nothing(self):
        result = ti.read(self.fx.root, observation([
            series("integrated-db-monitoring-mysql-writer")]), now=NOW)
        self.assertEqual(result["variant"], "workshop")
        self.assertEqual([k for k in by_key(result) if k.startswith("declared/")], [])
        sources = {item["id"]: item for item in result["sources"]}
        self.assertEqual(sources["declared"]["status"], "empty")
        self.assertEqual(sources["declared"]["count"], 0)
        self.assertEqual(sources["manual_registry"]["status"], "missing")


    def test_target_catalog_loads_without_a_root_deploy_script(self):
        self.assertFalse((self.fx.root / "deploy-all.sh").exists())
        self.assertFalse((self.fx.root / "deploy.sh").exists())
        try:
            catalog = targets.catalog(str(self.fx.root))
        finally:
            targets.catalog(str(REAL_REPO))
        self.assertEqual((catalog["variant"], catalog["namespace"]), ("workshop", "observability"))
        wiring = catalog["scrape"]["wiring"]["mysql"]
        # 이 픽스처에는 installer/deploy.sh 도 없다: 배선 여부는 unknown 이고 wired 로 보이지 않는다.
        self.assertEqual((wiring["file"], wiring["status"], wiring["wired"]),
                         ("installer/deploy.sh", "unknown", False))


class RealCheckoutReadOnly(unittest.TestCase):
    def test_target_catalog_names_the_installer_deploy_script(self):
        if (REAL_REPO / "deploy.sh").exists():
            self.skipTest("root deploy.sh checkout")
        self.assertFalse((REAL_REPO / "deploy-all.sh").exists())
        wiring = targets.catalog(str(REAL_REPO))["scrape"]["wiring"]["mysql"]
        self.assertEqual(wiring["file"], "installer/deploy.sh")
        self.assertFalse(wiring["wired"])
        self.assertIn(wiring["status"], ("absent", "unknown"))

    def test_this_checkout_reads_without_observation(self):
        before = {p: p.stat().st_mtime_ns for p in (REAL_REPO / "central-console").glob("*")
                  if p.is_file()}
        result = ti.read(REAL_REPO)
        self.assertIn(result["variant"], ("production", "workshop"))
        self.assertEqual(result["coverage"]["status"], "unavailable")
        for item in result["sources"][:3]:
            self.assertNotEqual(item["status"], "error", item)
        after = {p: p.stat().st_mtime_ns for p in (REAL_REPO / "central-console").glob("*")
                 if p.is_file()}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
