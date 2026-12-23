"""신규 모듈만 import, 원제품은 텍스트로 읽기. 외부 명령/네트워크/DB 호출 없음."""
import copy
import importlib.util
import json
import re
import sys
import textwrap
import unittest
import io
import contextlib
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
PRODUCT = SCRIPTS.parent
spec = importlib.util.spec_from_file_location("db_metrics_contract", SCRIPTS / "db_metrics_contract.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


def fixture_jobs(edition, product=None):
    """원문 here-doc만 읽고 합성값으로 치환, Bash 실행 아님."""
    stored = HERE / "fixtures" / (edition + ".json")
    if product is None and stored.is_file():
        return json.loads(stored.read_text(encoding="utf-8"))
    source = ((product or PRODUCT) / ("deploy.sh" if edition == "production" else "deploy-all.sh")).read_text(encoding="utf-8")
    if edition == "workshop":
        text = source.split("cat > /tmp/prometheus-extra-scrape.yaml <<PROMSIDECAR\n", 1)[1].split("\nPROMSIDECAR", 1)[0]
    else:
        area = source.split("update_prometheus_scrape_config() {", 1)[1].split("# Apply as ConfigMap", 1)[0]
        chunks = re.findall(r'scrape_configs\+="(.*?)"', area, re.S)
        text = "\n".join(chunks)
        for func in ("_exporter_scrape_block", "_sidecar_scrape_block"):
            body = source.split(func + "() {", 1)[1].split("cat <<RELEOF\n", 1)[1].split("\nRELEOF", 1)[0]
            def expand(match):
                val = body
                for index, arg in enumerate(match[1].split(), 1):
                    val = val.replace("${" + str(index) + "}", arg)
                return val
            text = re.sub(r"\$\(" + func + r" ([^)]+)\)", expand, text)
        text = textwrap.dedent(text)
    values = {"NAMESPACE": "observability", "WS_MYSQL_DB_INSTANCE": "fixture-mysql",
              "WS_PG_DB_INSTANCE": "fixture-pg", "WS_MSSQL_DB_INSTANCE": "fixture-mssql",
              "ACCOUNT_ID": "111122223333", "AWS_REGION": "ap-northeast-2",
              "DBOPS_DB_SCRAPE_INTERVAL": "30s", "DBOPS_DB_SCRAPE_TIMEOUT": "25s"}
    for key, value in values.items():
        text = text.replace("${" + key + "}", value)
    if "${" in text:
        raise AssertionError("미치환 fixture 변수")
    document = c.load_yaml(text)
    return c.unpack(document)[0]


def target_job():
    return copy.deepcopy(fixture_jobs("production")[0])


def prepare(jobs, **kw):
    return c.prepare(jobs, cluster="fixture-cluster", inherited_interval="30s", inherited_timeout="25s", **kw)


def snapshot():
    labels = {"job": "mysql-sqlexporter", "cluster": "fixture-cluster", "namespace": "observability",
              "db_instance": "fixture-db", "db_engine": "aurora_mysql"}
    metric = "mysql_std_fixture_gauge"
    query = metric + "{" + ",".join(k + "=" + json.dumps(v) for k, v in sorted(labels.items())) + "}"
    now = 1800000000
    vector, stamps, targets = [], [], []
    for n in (1, 2):
        observed = dict(labels, instance="fixture-db", pod="fixture-pod-" + str(n))
        targets.append({"labels": observed.copy(), "scrapeUrl": "http://10.0.0." + str(n) + ":9399/metrics",
                        "health": "up", "lastError": "", "lastScrape": "2027-01-15T08:00:00Z"})
        vector.append({"metric": dict(observed, __name__=metric), "value": [now, "0"]})
        stamps.append({"metric": observed, "value": [now, str(now)]})
    return {"cluster": "fixture-cluster", "evaluated_at": now, "max_age_seconds": 90,
            "expected": [{"labels": labels, "min_healthy_replicas": 2, "max_replicas": 2, "metrics": [metric]}],
            "targets": {"status": "success", "data": {"activeTargets": targets}},
            "queries": {query: {"timestamp_query": "timestamp(" + query + ")",
                                "response": {"status": "success", "data": {"resultType": "vector", "result": vector}},
                                "timestamp_response": {"status": "success", "data": {"resultType": "vector", "result": stamps}}}}}


def record(s):
    return next(iter(s["queries"].values()))


def verify(s, **kwargs):
    return c.verify_snapshot(s, checked_at=s["evaluated_at"], **kwargs)


class RenderTests(unittest.TestCase):
    def test_actual_production_source(self):
        source = fixture_jobs("production")
        before = copy.deepcopy(source)
        jobs, report = prepare(source)
        self.assertEqual(source, before)
        self.assertEqual(len(jobs), 9)
        self.assertEqual(report["excluded_jobs"], ["dynamodb"])
        for old, new in zip([j for j in source if j["job_name"] in c.DIRECT_JOBS], jobs):
            self.assertEqual(new["relabel_configs"][:-1], old["relabel_configs"])
            self.assertEqual(new["relabel_configs"][-1], {"target_label": "cluster", "replacement": "fixture-cluster"})
            self.assertEqual(new["kubernetes_sd_configs"], old["kubernetes_sd_configs"])
            for k in old:
                if k != "relabel_configs":
                    self.assertEqual(new[k], old[k])

    def test_actual_workshop_source(self):
        jobs, report = prepare(fixture_jobs("workshop"))
        self.assertEqual(len(jobs), 6)
        self.assertEqual(report["excluded_jobs"], [])
        self.assertEqual({j["job_name"] for j in jobs}, {"mysql", "postgresql", "mssql", "redis", "mysql-sqlexporter", "mssql-sqlexporter"})
        self.assertTrue(all(j["scrape_interval"] == "30s" and j["scrape_timeout"] == "25s" for j in jobs))

    def test_idempotent(self):
        jobs, _ = prepare(fixture_jobs("production"))
        self.assertEqual(prepare(jobs)[0], jobs)

    def test_helm_wrapper(self):
        jobs = [target_job()]
        self.assertEqual(prepare({"extraScrapeConfigs": c.yaml.safe_dump(jobs)})[0], prepare(jobs)[0])

    def test_full_config_global_and_backend_not_exported(self):
        document = {"global": {"scrape_interval": "30s", "scrape_timeout": "25s", "external_labels": {"cluster": "fixture-cluster"}},
                    "scrape_configs": [target_job()], "remote_write": [{"url": "https://example.invalid"}]}
        result, _ = prepare(document)
        self.assertEqual(result, prepare([target_job()])[0])
        self.assertNotIn("remote_write", result[0])

    def test_job_cadence_preserved(self):
        job = target_job(); job.update(scrape_interval="60s", scrape_timeout="45s")
        result = prepare([job])[0][0]
        self.assertEqual((result["scrape_interval"], result["scrape_timeout"]), ("60s", "45s"))

    def test_no_cadence_guess(self):
        with self.assertRaises(c.ContractError):
            c.prepare([target_job()], cluster="fixture-cluster")

    def test_no_global_override(self):
        with self.assertRaises(c.ContractError):
            prepare({"global": {"scrape_interval": "60s"}, "scrape_configs": [target_job()]})

    def test_external_cluster_conflict(self):
        with self.assertRaises(c.ContractError):
            prepare({"global": {"external_labels": {"cluster": "wrong"}}, "scrape_configs": [target_job()]})

    def test_duplicate_job(self):
        with self.assertRaises(c.ContractError): prepare([target_job(), target_job()])

    def test_same_cluster_preserved(self):
        job = target_job(); job["relabel_configs"].append({"target_label": "cluster", "replacement": "fixture-cluster"})
        self.assertEqual(prepare([job])[0][0]["relabel_configs"], job["relabel_configs"])

    def test_cluster_conflict(self):
        job = target_job(); job["relabel_configs"].append({"target_label": "cluster", "replacement": "wrong"})
        with self.assertRaises(c.ContractError): prepare([job])

    def test_dynamic_cluster_rejected(self):
        job = target_job(); job["relabel_configs"].append({"source_labels": ["cluster"], "target_label": "cluster", "replacement": "fixture-cluster"})
        with self.assertRaises(c.ContractError): prepare([job])

    def test_missing_identity(self):
        job = target_job(); job["relabel_configs"] = [r for r in job["relabel_configs"] if r.get("target_label") != "pod"]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_honor_labels_true(self):
        job = target_job(); job["honor_labels"] = True
        with self.assertRaises(c.ContractError): prepare([job])

    def test_static_vip_rejected(self):
        job = target_job(); job["static_configs"] = [{"targets": ["exporter:9104"]}]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_namespace_required(self):
        job = target_job(); job["kubernetes_sd_configs"][0].pop("namespaces")
        with self.assertRaises(c.ContractError): prepare([job])

    def test_metric_filters_unchanged_and_warned(self):
        job = target_job(); job["metric_relabel_configs"] = [{"source_labels": ["__name__"], "action": "keep", "regex": "mysql_.*"}]
        result, report = prepare([job])
        self.assertEqual(result[0]["metric_relabel_configs"], job["metric_relabel_configs"])
        self.assertEqual(len(report["warnings"]), 1)

    def test_metric_identity_rewrite_rejected(self):
        job = target_job(); job["metric_relabel_configs"] = [{"target_label": "db_instance", "replacement": "wrong"}]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_labeldrop_rejected(self):
        job = target_job(); job["relabel_configs"].append({"action": "labeldrop", "regex": "pod"})
        with self.assertRaises(c.ContractError): prepare([job])

    def test_bad_duration(self):
        job = target_job(); job.update(scrape_interval="10s", scrape_timeout="25s")
        with self.assertRaises(c.ContractError): prepare([job])

    def test_unrendered_variable(self):
        job = target_job(); job["kubernetes_sd_configs"][0]["namespaces"]["names"] = ["${NAMESPACE}"]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_yaml_duplicate(self):
        with self.assertRaises(c.ContractError): c.load_yaml("a: 1\na: 2")

    def test_yaml_alias(self):
        with self.assertRaises(c.ContractError): c.load_yaml("a: &x [1]\nb: *x")

    def test_unsupported_job_not_silently_successful(self):
        with self.assertRaises(c.ContractError): prepare([{"job_name": "mysql-exporter"}])

    def test_manual_job_contract_preserved(self):
        job = target_job(); job["job_name"] = "mysql-manual"
        job["relabel_configs"].append({"target_label": "db_source", "replacement": "self_managed"})
        self.assertEqual(prepare([job])[0][0]["relabel_configs"][:-1], job["relabel_configs"])


class SnapshotTests(unittest.TestCase):
    def test_two_replica_zero_value_valid(self):
        result = verify(snapshot())
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["checked"][0]["fresh_pods"]), 2)

    def test_missing_targets(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"] = []
        self.assertFalse(verify(s)["ok"])

    def test_one_replica_missing(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"].pop()
        self.assertFalse(verify(s)["ok"])

    def test_target_down(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"][0]["health"] = "down"
        self.assertFalse(verify(s)["ok"])

    def test_old_scrape(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"][0]["lastScrape"] = "2026-01-01T00:00:00Z"
        self.assertFalse(verify(s)["ok"])

    def test_naive_scrape_time(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"][0]["lastScrape"] = "2027-01-15T08:00:00"
        self.assertFalse(verify(s)["ok"])

    def test_cross_job_duplicate(self):
        s = snapshot(); t = copy.deepcopy(s["targets"]["data"]["activeTargets"][0]); t["labels"]["job"] = "kubernetes-pods"
        s["targets"]["data"]["activeTargets"].append(t)
        self.assertFalse(verify(s)["ok"])

    def test_missing_custom_metric(self):
        s = snapshot(); record(s)["response"]["data"]["result"] = []
        self.assertFalse(verify(s)["ok"])

    def test_timestamp_required(self):
        s = snapshot(); record(s)["timestamp_query"] = "time()"
        self.assertFalse(verify(s)["ok"])

    def test_old_raw_sample_not_eval_time(self):
        s = snapshot(); record(s)["timestamp_response"]["data"]["result"][0]["value"][1] = str(s["evaluated_at"] - 1000)
        self.assertFalse(verify(s)["ok"])

    def test_future_sample(self):
        s = snapshot(); record(s)["timestamp_response"]["data"]["result"][0]["value"][1] = str(s["evaluated_at"] + 1000)
        self.assertFalse(verify(s)["ok"])

    def test_wrong_eval_time(self):
        s = snapshot(); record(s)["response"]["data"]["result"][0]["value"][0] -= 1
        self.assertFalse(verify(s)["ok"])

    def test_label_conflict(self):
        s = snapshot(); record(s)["response"]["data"]["result"][0]["metric"]["exported_cluster"] = "wrong"
        self.assertFalse(verify(s)["ok"])

    def test_wrong_db(self):
        s = snapshot(); record(s)["response"]["data"]["result"][0]["metric"]["db_instance"] = "wrong"
        self.assertFalse(verify(s)["ok"])

    def test_duplicate_series(self):
        s = snapshot(); v = record(s)["response"]["data"]["result"]; v.append(copy.deepcopy(v[0]))
        self.assertFalse(verify(s)["ok"])

    def test_extra_timestamp_series(self):
        s = snapshot(); v = copy.deepcopy(record(s)["timestamp_response"]["data"]["result"][0]); v["metric"]["schema"] = "other"
        record(s)["timestamp_response"]["data"]["result"].append(v)
        self.assertFalse(verify(s)["ok"])

    def test_no_expected_inventory(self):
        s = snapshot(); s["expected"] = []
        with self.assertRaises(c.ContractError): verify(s)

    def test_nonfinite(self):
        s = snapshot(); record(s)["response"]["data"]["result"][0]["value"][1] = "NaN"
        with self.assertRaises(c.ContractError): verify(s)

    def test_partial_response(self):
        s = snapshot(); record(s)["response"]["warnings"] = ["partial response"]
        with self.assertRaises(c.ContractError): verify(s)

    def test_nonvector(self):
        s = snapshot(); record(s)["response"]["data"]["resultType"] = "matrix"
        with self.assertRaises(c.ContractError): verify(s)

    def test_empty_metric_inventory(self):
        s = snapshot(); s["expected"][0]["metrics"] = []
        with self.assertRaises(c.ContractError): verify(s)



class ReviewRegressionTests(unittest.TestCase):
    def test_target_job_missing_rejected(self):
        s = snapshot(); s["targets"]["data"]["activeTargets"].append({"labels": {}})
        with self.assertRaises(c.ContractError): verify(s)

    def test_maximum_missing_contract_error(self):
        s = snapshot(); s["expected"][0].pop("max_replicas")
        with self.assertRaises(c.ContractError): verify(s)

    def test_duplicate_endpoints_not_healthy_in_report(self):
        s = snapshot(); targets = s["targets"]["data"]["activeTargets"]
        targets[1]["scrapeUrl"] = targets[0]["scrapeUrl"]
        r = verify(s)
        self.assertFalse(r["ok"])
        self.assertEqual(r["checked"][0]["fresh_pods"], [])

    def test_identical_rule_different_stages_rejected(self):
        job = target_job(); rule = {"target_label": "cluster", "replacement": "fixture-cluster"}
        job["relabel_configs"].append(rule)
        job["metric_relabel_configs"] = [copy.deepcopy(rule)]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_old_snapshot_default_fails(self):
        s = snapshot()
        self.assertFalse(c.verify_snapshot(s, checked_at=s["evaluated_at"] + 3600)["ok"])

    def test_future_snapshot_fails(self):
        s = snapshot()
        self.assertFalse(c.verify_snapshot(s, checked_at=s["evaluated_at"] - 1)["ok"])

    def test_historical_explicit_not_live(self):
        s = snapshot()
        r = c.verify_snapshot(s, historical=True, checked_at=s["evaluated_at"] + 3600)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "historical")
        self.assertFalse(r["live_collection_verified"])

    def test_unexpected_target_not_ignored(self):
        s = snapshot(); target = copy.deepcopy(s["targets"]["data"]["activeTargets"][0])
        target["labels"]["db_instance"] = "other-db"
        s["targets"]["data"]["activeTargets"].append(target)
        self.assertFalse(verify(s)["ok"])

    def test_cluster_missing_target_not_ignored(self):
        s = snapshot(); target = copy.deepcopy(s["targets"]["data"]["activeTargets"][0])
        target["labels"].pop("cluster")
        s["targets"]["data"]["activeTargets"].append(target)
        self.assertFalse(verify(s)["ok"])

    def test_fallback_db_replica_overflow(self):
        s = snapshot(); target = copy.deepcopy(s["targets"]["data"]["activeTargets"][0])
        target["labels"]["pod"] = "third-pod"; target["scrapeUrl"] = "http://10.0.0.3:9399/metrics"
        s["targets"]["data"]["activeTargets"].append(target)
        self.assertFalse(verify(s)["ok"])

    def test_expected_overlap_rejected(self):
        s = snapshot(); e = copy.deepcopy(s["expected"][0]); e["labels"]["instance"] = "fixture-db"
        s["expected"].append(e)
        self.assertFalse(verify(s)["ok"])

    def test_replica_upper_bound_required(self):
        s = snapshot(); s["expected"][0]["max_replicas"] = 1
        with self.assertRaises(c.ContractError): verify(s)

    def test_unknown_metric_relabel_shape(self):
        job = target_job(); job["metric_relabel_configs"] = ["invalid"]
        with self.assertRaises(c.ContractError): prepare([job])

    def test_honor_labels_unset_preserved(self):
        job = target_job(); job.pop("honor_labels", None)
        self.assertNotIn("honor_labels", prepare([job])[0][0])

    def test_placeholder_variants(self):
        for value in ("__DB_INSTANCE__", "$NAMESPACE", "${NAMESPACE}"):
            with self.subTest(value=value):
                job = target_job(); job["relabel_configs"][0]["regex"] = value
                with self.assertRaises(c.ContractError): prepare([job])

    def test_cli_render_success(self):
        with patch.object(c, "_read", return_value=c.yaml.safe_dump([target_job()])), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = c.main(["render", "synthetic", "--cluster", "fixture-cluster", "--inherited-interval", "30s", "--inherited-timeout", "25s"])
        self.assertEqual(rc, 0)
        self.assertEqual(c.load_yaml(out.getvalue())[0]["relabel_configs"][-1]["replacement"], "fixture-cluster")

    def test_cli_snapshot_exit_codes(self):
        for expected_rc, mutate in ((0, False), (1, True)):
            s = snapshot()
            if mutate: s["targets"]["data"]["activeTargets"] = []
            with patch.object(c, "_read", return_value=json.dumps(s)), patch.object(c.time, "time", return_value=s["evaluated_at"]), contextlib.redirect_stdout(io.StringIO()) as out:
                rc = c.main(["verify-snapshot", "synthetic"])
            self.assertEqual(rc, expected_rc)
            self.assertEqual(json.loads(out.getvalue())["live_collection_verified"], False)

    def test_cli_malformed_nonzero(self):
        for text in ("{bad", "[]", "{}", '{"cluster": "fixture-cluster"}'):
            with patch.object(c, "_read", return_value=text), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(c.main(["verify-snapshot", "synthetic"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
