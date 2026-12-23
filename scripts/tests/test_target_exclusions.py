"""Offline tests for scripts/lib/dbops_target_exclusions.py and the deploy-script consumer hook.

Scrape jobs come from the real generators where one exists (deploy_prometheus
via bash with fake helm/yq, dbops_manual.render.scrape_fragment).
A checkout with installer/deploy.sh has a production generator; Workshop roots
without either deploy script use the pod-role-extra-scrape.yaml.tmpl fixture.
A small Prometheus relabel evaluator proves which discovered targets survive.
No cluster, AWS or DB access.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
LIB = REPO / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import dbops_target_exclusions as te  # noqa: E402

DEPLOY = REPO / "deploy.sh"
if not DEPLOY.exists() and (REPO / "installer/deploy.sh").exists():
    DEPLOY = REPO / "installer/deploy.sh"
WORKSHOP = not DEPLOY.exists()
POD_ROLE_VALUES = REPO / "scripts" / "tests" / "fixtures" / "target_exclusions" / "pod-role-extra-scrape.yaml.tmpl"
TMP_ROOT = Path(os.path.expanduser("~/.aki/tmp/target-exclusions-tests"))
ACCT_A, ACCT_B, REGION = "111122223333", "444455556666", "ap-northeast-2"
CLUSTER = "integrated-db-monitoring-eks" if WORKSHOP else "db-monitoring-eks"


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def bash_bin():
    found = os.environ.get("EXPORTER_HA_TEST_BASH") or shutil.which("bash")
    for cand in (found, r"C:/Users/%s/AppData/Local/Programs/Git/bin/bash.exe" % os.environ.get("USERNAME", ""),
                 r"C:/Program Files/Git/bin/bash.exe"):
        if cand and os.path.exists(cand) and "System32" not in cand:
            return cand
    return None


def tmpdir():
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="te-", dir=str(TMP_ROOT)))


# ---------------------------------------------------------------- Prometheus relabel evaluator

def relabel(rules, labels):
    labels = dict(labels)
    for rule in rules:
        action = rule.get("action", "replace")
        regex = re.compile("^(?:%s)$" % rule.get("regex", "(.*)"))
        value = rule.get("separator", ";").join(labels.get(s, "") for s in rule.get("source_labels", []))
        if action == "keep":
            if not regex.match(value):
                return None
        elif action == "drop":
            if regex.match(value):
                return None
        elif action == "replace":
            m = regex.match(value)
            if m:
                rep = re.sub(r"\$\{?(\d+)\}?", lambda g: m.group(int(g.group(1))) or "", rule.get("replacement", "$1"))
                if rep:
                    labels[rule["target_label"]] = rep
                else:
                    labels.pop(rule["target_label"], None)
        elif action == "labeldrop":
            labels = {key: val for key, val in labels.items() if not regex.match(key)}
        else:
            raise AssertionError("unsupported action %s" % action)
    return labels


def endpoint(db, account=ACCT_A, region=REGION, managed_by="deploy-sh", etype="mysql", port="metrics",
             component="database-exporter"):
    meta = {"__address__": "10.0.0.9:9104", "__meta_kubernetes_namespace": "observability",
            "__meta_kubernetes_endpoint_port_name": port, "__meta_kubernetes_endpoint_ready": "true",
            "__meta_kubernetes_pod_name": "p-" + db, "__meta_kubernetes_service_label_component": component,
            "__meta_kubernetes_service_label_managed_by": managed_by,
            "__meta_kubernetes_service_label_exporter_type": etype,
            "__meta_kubernetes_service_label_db_instance": db}
    if account is not None:
        meta["__meta_kubernetes_service_label_account_id"] = account
    if region is not None:
        meta["__meta_kubernetes_service_label_region"] = region
    return meta


def ws_pod(app, port, db=None):
    meta = {"__address__": "10.0.0.7:%s" % port, "__meta_kubernetes_namespace": "observability",
            "__meta_kubernetes_pod_label_app": app, "__meta_kubernetes_pod_container_port_number": str(port),
            "__meta_kubernetes_pod_ready": "true", "__meta_kubernetes_pod_name": "p1"}
    if db:
        meta["__meta_kubernetes_pod_label_db_instance"] = db
    return meta


def aws(instance, account=ACCT_A, engine="mysql", region=REGION, cluster=CLUSTER):
    return {"source": "aws", "engine": engine, "instance": instance, "account_id": account,
            "region": region, "cluster": cluster}


def overlay(*entries):
    return te.render_overlay([te.normalize_selector(e) for e in entries])


NAMESPACE = "observability" if WORKSHOP else "db-monitoring"
VARIANT = "workshop" if WORKSHOP else "production"
MANUAL_RELDIR = "central-console/manual-targets/generated/scrape"


def merge_args(**over):
    args = {"namespace": NAMESPACE, "variant": VARIANT, "interval": "60s", "timeout": "30s"}
    args.update(over)
    return args


def manual_fragments(root, engines_):
    from dbops_manual import render
    frag = root / "scrape"
    frag.mkdir(parents=True, exist_ok=True)
    for engine in engines_:
        write(frag / ("%s.yaml" % render.scrape_job_name(engine)),
              render.scrape_fragment(engine, namespace=NAMESPACE, variant=VARIANT))
    return frag


def manual_meta(engine, target_id):
    from dbops_manual import engines, render
    spec = engines.spec(engine)
    grade = render.SCRAPE_GRADE_KEEP[0]
    if WORKSHOP:
        p = "__meta_kubernetes_pod_label_"
        return {"__address__": "10.0.0.5:%d" % spec["port"], "__meta_kubernetes_namespace": NAMESPACE,
                p + "managed_by": render.MANAGED_BY, p + "dbops_source": render.SOURCE,
                "__meta_kubernetes_pod_container_port_number": str(spec["port"]),
                p + "exporter_type": spec["exporter_type"], "__meta_kubernetes_pod_ready": "true",
                p + "db_instance": target_id, p + "monitoring_grade": grade, "__meta_kubernetes_pod_name": "mp",
                p + "db_engine": spec["db_engine"]}
    p = "__meta_kubernetes_service_label_"
    return {"__address__": "10.0.0.5:%d" % spec["port"], "__meta_kubernetes_namespace": NAMESPACE,
            p + "managed_by": render.MANAGED_BY, p + "dbops_source": render.SOURCE,
            p + "exporter_type": spec["exporter_type"], "__meta_kubernetes_endpoint_port_name": spec["port_name"],
            p + "db_instance": target_id, "__meta_kubernetes_endpoint_ready": "true",
            p + "monitoring_grade": grade, "__meta_kubernetes_pod_name": "mp", p + "db_engine": spec["db_engine"]}


def jobs_by_name(jobs):
    return {j["job_name"]: j for j in jobs}


# ---------------------------------------------------------------- real generators

YQ_STUB = r'''
import sys, yaml
expr, path = sys.argv[1], sys.argv[2]
doc = yaml.safe_load(open(path, encoding="utf-8"))
key = expr.split(".databases.", 1)[1].split(" ", 1)[0].split("|", 1)[0].strip()
print(len((doc.get("databases") or {}).get(key) or []))
'''


def extract_shell_function(text, name):
    start = text.index("%s() {" % name)
    i = text.index("\n", start) + 1
    while True:
        end = text.index("\n", i) + 1
        if text[i:end].rstrip("\n") == "}":
            return text[start:end]
        i = end


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with io.open(str(path), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def copy_manual_lib(root):
    for package in ("dbops_manual",):
        dest = root / "scripts" / "lib" / package
        if not dest.exists():
            shutil.copytree(str(LIB / package), str(dest), ignore=shutil.ignore_patterns("__pycache__"))


def lib_into(root):
    target = root / "scripts" / "lib"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(LIB / "dbops_target_exclusions.py"), str(target / "dbops_target_exclusions.py"))


def run_prod_update(root, overlay_text=None, manual_engines=(), cluster=CLUSTER):
    """Exercise the production first Helm hook with fake external commands."""
    bash = bash_bin()
    if not bash:
        raise unittest.SkipTest("bash 없음")
    (root / ".generated").mkdir(parents=True, exist_ok=True)
    write(root / "yq_stub.py", YQ_STUB)
    write(root / "config.yaml", yaml.safe_dump({"monitoring": {"cloudwatch": {"scope": "account"}}, "databases": {"aurora_mysql": [{"name": "mysql-db1"}],
                                                              "rds_oracle": [], "dynamodb": [{"name": "t"}]}}))
    lib_into(root)
    shutil.copy2(str(DEPLOY.parent / "scripts/cloudwatch-scope.py"), str(root / "scripts/cloudwatch-scope.py"))
    scope_lib = root.parent / "installer/scripts/lib/dbops_cloudwatch_scope.py"
    scope_lib.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(REPO / "installer/scripts/lib/dbops_cloudwatch_scope.py"), str(scope_lib))
    # Valkey merge: deploy_prometheus renders Redis/Valkey relabel rules via ${SCRIPT_DIR}/scripts/dbops_redis_scrape.py.
    redis_cli = DEPLOY.parent / "scripts" / "dbops_redis_scrape.py"
    if redis_cli.is_file():
        shutil.copy2(str(redis_cli), str(root / "scripts" / "dbops_redis_scrape.py"))
        if (LIB / "dbops_redis_scrape.py").is_file():
            shutil.copy2(str(LIB / "dbops_redis_scrape.py"), str(root / "scripts" / "lib" / "dbops_redis_scrape.py"))
    if overlay_text is not None:
        write(root / "central-console" / "target-exclusions.yaml", overlay_text)
    if manual_engines:
        if any(engine in ("redis", "valkey") for engine in manual_engines) and not (LIB / "dbops_redis_scrape.py").is_file():
            raise unittest.SkipTest("Valkey 갈래의 dbops_redis_scrape.py 미병합: 통합 브랜치에서 manual Helm 시험 필요")
        copy_manual_lib(root)
        manual_fragments(root / MANUAL_RELDIR.rsplit("/", 1)[0], manual_engines)
    py = sys.executable.replace("\\", "/")
    r = str(root).replace("\\", "/")
    deploy_text = DEPLOY.read_text(encoding="utf-8")
    names = ("_redeploy_release_paths_safe", "_redeploy_python", "_exporter_scrape_block", "_sidecar_scrape_block",
             "generate_prometheus_scrape_config", "deploy_prometheus")
    funcs = "".join(extract_shell_function(deploy_text, name) for name in names)
    harness = ("set -euo pipefail\nSCRIPT_DIR='%s'\n_redeploy_release='%s'\nNAMESPACE=db-monitoring\nCONFIG_FILE='%s/config.yaml'\n" % (r, REPO.as_posix(), r)
               + "EKS_CLUSTER_NAME='%s'\nSCRAPE_INTERVAL=60s\nSCRAPE_TIMEOUT=30s\n" % cluster
               + "BACKEND=eks\nDBOPS_REDEPLOY_STATE=active\nDBOPS_INSTALLER_DATA='%s/installer'\n" % r
               + "DBOPS_CENTRAL_WORKSPACE='%s'\nDBOPS_REDEPLOY_EXCLUSIONS_CLI='%s'\n" % (r, str(LIB / "dbops_target_exclusions.py").replace("\\", "/"))
               + '_redeploy_release=$(cd -P -- "$_redeploy_release" && pwd)\n'
               + 'DBOPS_REDEPLOY_HELPER="${_redeploy_release}/scripts/lib/dbops_redeploy.py"\n'
               + "PROMETHEUS_ROLE_ARN=offline\nALERTMANAGER_ROLE_ARN=offline\n"
               + "PROM_RETENTION=7d\nEKS_PROM_RETENTION=7d\nEKS_PROM_STORAGE=20Gi\nEKS_ALERTMANAGER_STORAGE=1Gi\n"
               + "ALERTING_ENABLED=false\nAMP_MIRROR_ENABLED=false\nPROM_REQ_CPU=100m\nPROM_REQ_MEM=128Mi\nPROM_LIM_CPU=200m\nPROM_LIM_MEM=256Mi\n"
               + "log_step(){ :; }; log_info(){ :; }; log_warn(){ :; }; log_error(){ echo \"ERR $*\" >&2; }\n"
               + "yq(){ '%s' '%s/yq_stub.py' \"$1\" \"$2\"; }\n" % (py, r)
               + "aws(){ return 82; }; kubectl(){ case \"$1 $2\" in \"get storageclass\"|\"get pods\") return 0;; *) return 82;; esac; };\n"
               + "python3(){ if [[ \"${8:-}\" == \"$DBOPS_REDEPLOY_HELPER\" ]]; then "
               + "[[ \"$1\" == -I && \"$2\" == -B && \"$3\" == -X && \"$4\" == pycache_prefix=* && \"$5\" == -c && \"$7\" == \"$_redeploy_release/scripts/lib\" && \"${9:-}\" == render ]] || return 82; "
               + "cp \"$SCRIPT_DIR/.generated/extra-scrape-candidate.yaml\" \"$SCRIPT_DIR/.generated/extra-scrape-configs.yaml\"; else '%s' -X utf8 \"$@\"; fi; }\n" % py
               + "helm(){ case \"$1\" in repo) return 0;; esac; "
               + "for a in \"$@\"; do case \"$a\" in extraScrapeConfigs=*) cp \"${a#extraScrapeConfigs=}\" '%s/helm-received.yaml';; esac; done; echo \"$*\" > '%s/helm-args.txt'; }\n" % (r, r)
               + funcs + "\ndeploy_prometheus\n")
    write(root / "harness.sh", harness)
    proc = _run_argv([bash, str(root / "harness.sh")], capture_output=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    received = root / "helm-received.yaml"
    return proc, (received.read_text(encoding="utf-8") if received.exists() else None), \
        (root / ".generated" / "extra-scrape-configs.yaml")


WS_ENV = {"WS_MYSQL_DB_INSTANCE": "ws-mysql-writer", "WS_PG_DB_INSTANCE": "ws-pg-writer",
          "WS_MSSQL_DB_INSTANCE": "ws-mssql", "ACCOUNT_ID": ACCT_A, "AWS_REGION": REGION,
          "DBOPS_DB_SCRAPE_INTERVAL": "60s", "DBOPS_DB_SCRAPE_TIMEOUT": "30s"}


def ws_values_text(env=None):
    env = dict(WS_ENV, **(env or {}))
    body = POD_ROLE_VALUES.read_text(encoding="utf-8")
    return re.sub(r"\$\{([A-Z_]+)\}", lambda m: env[m.group(1)], body)


def generated_jobs():
    if WORKSHOP:
        return te._load_jobs(ws_values_text(), "extraScrapeConfigs")
    root = tmpdir()
    proc, received, _ = run_prod_update(root, cluster="")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return yaml.safe_load(received)


# ---------------------------------------------------------------- tests

class SelectorContract(unittest.TestCase):
    def test_exact_aws_scope_required(self):
        good = aws("db1")
        self.assertEqual(te.normalize_selector(good), good)
        for broken in ({k: v for k, v in good.items() if k != "account_id"}, dict(good, extra="x"),
                       dict(good, instance=".*"), dict(good, instance="db1|db2"), dict(good, instance=""),
                       dict(good, account_id="1234"), dict(good, region="all"), dict(good, engine="mongodb"),
                       dict(good, engine="aurora-mysql"), dict(good, source="auto"), dict(good, cluster="*")):
            with self.assertRaises(te.ExclusionError, msg=broken):
                te.normalize_selector(broken)

    def test_cloudwatch_dynamodb_refused_with_reason(self):
        with self.assertRaises(te.ExclusionError) as ctx:
            te.normalize_selector(aws("table1", engine="dynamodb"))
        self.assertIn("API", str(ctx.exception))

    def test_manual_has_no_account_region(self):
        self.assertEqual(te.normalize_selector({"source": "manual", "engine": "valkey", "instance": "vk1"}),
                         {"source": "manual", "engine": "valkey", "instance": "vk1"})
        with self.assertRaises(te.ExclusionError):
            te.normalize_selector({"source": "manual", "engine": "mysql", "instance": "m1", "account_id": ACCT_A})

    def test_overlay_damage_is_not_empty(self):
        self.assertEqual(te.parse_overlay(None), [])
        for bad in ("::", "schema: other\nexclusions: []\n", "exclusions: []\n",
                    "schema: %s\nexclusions: {}\n" % te.SCHEMA,
                    "schema: %s\nexclusions:\n- {source: aws}\n" % te.SCHEMA):
            with self.assertRaises(te.ExclusionError, msg=bad):
                te.parse_overlay(bad)
        dup = overlay(aws("db1")).replace("exclusions:\n", "exclusions:\n", 1)
        doc = yaml.safe_load(dup)
        doc["exclusions"] = doc["exclusions"] * 2
        with self.assertRaises(te.ExclusionError):
            te.parse_overlay(yaml.safe_dump(doc))

    def test_render_is_deterministic_and_sorted(self):
        a, b = aws("db2"), aws("db1")
        self.assertEqual(overlay(a, b), overlay(b, a))
        self.assertEqual([e["instance"] for e in te.parse_overlay(overlay(a, b))], ["db1", "db2"])


class GeneratedJobDrop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = generated_jobs()

    def drop_jobs(self, *entries, cluster=CLUSTER):
        return te.plan_jobs(self.jobs, [te.normalize_selector(e) for e in entries], cluster=cluster)

    def test_scoped_drop_only_hits_exact_target(self):
        target = "ws-mysql-writer" if WORKSHOP else "mysql-db1"
        new, report = self.drop_jobs(aws(target))
        jobs = jobs_by_name(new)
        if WORKSHOP:
            self.assertIsNone(relabel(jobs["mysql"]["relabel_configs"], ws_pod("mysql-exporter", 9104)))
            self.assertIsNotNone(relabel(jobs["mysql"]["relabel_configs"], ws_pod("mysql-exporter", 9104, "other-db")))
            self.assertIsNone(relabel(jobs["mysql"]["relabel_configs"], ws_pod("mysql-exporter", 9104, target)),
                              "자동발견으로 다시 생긴 같은 scope Pod 도 drop 되어야 한다")
            self.assertIsNotNone(relabel(jobs["postgresql"]["relabel_configs"], ws_pod("postgresql-exporter", 9187)))
        else:
            mysql = jobs["mysql"]["relabel_configs"]
            self.assertIsNone(relabel(mysql, endpoint(target)))
            self.assertIsNone(relabel(mysql, endpoint(target, managed_by="auto-discovery")),
                              "재발견(auto-discovery) 같은 scope 도 drop 유지")
            self.assertIsNotNone(relabel(mysql, endpoint(target, account=ACCT_B)), "동명 다른 계정 영향 금지")
            self.assertIsNotNone(relabel(mysql, endpoint(target, region="us-east-1")), "동명 다른 리전 영향 금지")
            self.assertIsNotNone(relabel(mysql, endpoint(target + "x")))
            self.assertIsNotNone(relabel(mysql, endpoint("mysql-db1-ro")))
            self.assertIsNotNone(relabel(mysql, endpoint(target, account=None)),
                                 "account 라벨 없는 동명 대상은 범위 증명 불가이므로 drop 하지 않는다")
            side = jobs["mysql-sqlexporter-autodiscovery"]["relabel_configs"]
            self.assertIsNone(relabel(side, endpoint(target, managed_by="auto-discovery", port="sqlexp",
                                                     component="sql-exporter-sidecar")))
            pg = jobs["postgresql"]["relabel_configs"]
            self.assertIsNotNone(relabel(pg, endpoint(target, etype="postgresql")), "다른 엔진 영향 금지")
            self.assertEqual(set(report["changed_jobs"]),
                             {"mysql", "mysql-sqlexporter", "mysql-sqlexporter-autodiscovery"})

    def test_multi_job_drop_rule_has_no_aliases_or_shared_objects(self):
        prototype = next(job for job in self.jobs if job["job_name"] == "mysql")
        clones = [dict(json.loads(json.dumps(prototype)), job_name="mysql-%s" % index)
                  for index in range(3)]
        new, report = te.plan_jobs(clones, [te.normalize_selector(aws(
            "ws-mysql-writer" if WORKSHOP else "mysql-db1"))], cluster=CLUSTER)
        targets = [job for job in new if job["job_name"] in report["changed_jobs"]]
        self.assertEqual(len(targets), 3)
        rules = [job["relabel_configs"][-1] for job in targets]
        self.assertEqual(rules, [rules[0]] * 3)
        self.assertEqual(len({id(rule) for rule in rules}), 3)
        text = te._dump_jobs(new, None)
        self.assertNotIn("&id", text)
        self.assertNotIn("*id", text)
        self.assertEqual(yaml.safe_load(text), new)
        self.assertEqual(te._dump_jobs(self.jobs, None), yaml.safe_dump(self.jobs, sort_keys=False,
            allow_unicode=True, default_flow_style=False, width=4096))

    def test_original_jobs_preserved(self):
        new, report = self.drop_jobs(aws("ws-mysql-writer" if WORKSHOP else "mysql-db1"))
        for before, after in zip(self.jobs, new):
            n = len(before.get("relabel_configs") or [])
            self.assertEqual(after.get("relabel_configs", [])[:n], before.get("relabel_configs") or [])
            extra = after.get("relabel_configs", [])[n:]
            self.assertTrue(all(r["action"] == "drop" for r in extra))
        self.assertEqual(len(report["applied"]), 1)

    def test_other_cluster_ignored(self):
        new, report = self.drop_jobs(aws("x1", cluster="other-eks"))
        self.assertEqual(new, self.jobs)
        self.assertEqual(report["ignored"][0]["key"].split(":")[1], "other-eks")

    def test_unknown_cluster_fails_closed(self):
        with self.assertRaises(te.ExclusionError):
            self.drop_jobs(aws("x1"), cluster="")

    def test_label_contract_missing_refuses_instead_of_wide_drop(self):
        jobs = json.loads(json.dumps(self.jobs))
        for job in jobs:
            job["relabel_configs"] = [r for r in job.get("relabel_configs", []) if r.get("target_label") != "account_id"]
        with self.assertRaises(te.ExclusionError):
            te.plan_jobs(jobs, [te.normalize_selector(aws("db1"))], cluster=CLUSTER)

    def test_engine_job_absent_is_no_job_not_abort(self):
        jobs = [j for j in self.jobs if j["job_name"] != "oracle"]
        new, report = te.plan_jobs(jobs, [te.normalize_selector(aws("ora1", engine="oracle"))], cluster=CLUSTER)
        self.assertEqual(new, jobs)
        self.assertEqual([r["key"] for r in report["no_job"]], [te.key(te.normalize_selector(aws("ora1", engine="oracle")))])
        self.assertEqual((report["applied"], report["changed_jobs"]), ([], []))
        self.assertIn("제외 완료 아님", report["no_job"][0]["reason"])

    def test_engine_contract_unprovable_still_fails_closed(self):
        base = [j for j in self.jobs if j["job_name"] != "oracle"]
        dynamic = json.loads(json.dumps(base))
        dynamic[0]["relabel_configs"] = [r for r in dynamic[0]["relabel_configs"] if r.get("target_label") != "db_engine"] + \
            [{"source_labels": ["__meta_kubernetes_service_label_db_engine"], "target_label": "db_engine"}]
        static_aws = base + [{"job_name": "static-oracle", "static_configs": [{"targets": ["x:1"],
                                                                                "labels": {"db_engine": "rds_oracle"}}]}]
        unlabelled = base + [{"job_name": "bare", "static_configs": [{"targets": ["x:1"]}]}]
        for jobs in (dynamic, static_aws, unlabelled):
            with self.assertRaises(te.ExclusionError):
                te.plan_jobs(jobs, [te.normalize_selector(aws("ora1", engine="oracle"))], cluster=CLUSTER)

    def test_idempotent(self):
        once, _ = self.drop_jobs(aws("db1"))
        twice, report = te.plan_jobs(once, [te.normalize_selector(aws("db1"))], cluster=CLUSTER)
        self.assertEqual(once, twice)
        self.assertEqual(report["changed_jobs"], [])

    def test_manual_job_from_real_generator(self):
        if not (LIB / "dbops_redis_scrape.py").is_file():
            raise unittest.SkipTest("Valkey 갈래의 dbops_redis_scrape.py 미병합: 통합 브랜치에서 redis-manual 시험 필요")
        frag = manual_fragments(tmpdir(), ("redis", "mysql"))
        jobs, merged = te.merge_manual(self.jobs, str(frag), **merge_args())
        self.assertEqual([m["job"] for m in merged["merged"]], ["mysql-manual", "redis-manual"])
        new, report = te.plan_jobs(jobs, [te.normalize_selector({"source": "manual", "engine": "valkey",
                                                                  "instance": "vk1"})], cluster=CLUSTER)
        self.assertEqual(report["changed_jobs"], ["mysql-manual", "redis-manual"])
        self.assertEqual(new[:len(self.jobs)], self.jobs, "AWS 엔진 job 은 수동 제외에 영향받지 않는다")
        named = jobs_by_name(new)
        # redis-manual 은 redis/valkey 공유 job(render.scrape_job_name) — engine 라벨과 무관하게 id 로 drop
        self.assertIsNone(relabel(named["redis-manual"]["relabel_configs"], manual_meta("redis", "vk1")))
        self.assertIsNotNone(relabel(named["redis-manual"]["relabel_configs"], manual_meta("redis", "rd2")))
        self.assertIsNotNone(relabel(named["mysql-manual"]["relabel_configs"], manual_meta("mysql", "m1")))
        aws_name = "ws-mysql-writer" if WORKSHOP else "vk1"
        if not WORKSHOP:
            self.assertIsNotNone(relabel(named["mysql"]["relabel_configs"], endpoint(aws_name)),
                                 "같은 이름의 AWS 대상은 수동 제외 영향 없음")
        _, report = te.plan_jobs(self.jobs, [te.normalize_selector({"source": "manual", "engine": "mysql",
                                                                     "instance": "m1"})], cluster=CLUSTER)
        self.assertEqual(report["changed_jobs"], [])
        self.assertEqual(report["unverified"][0]["key"], "manual:mysql:m1")


class ClusterLabel(unittest.TestCase):
    def test_conflict_and_empty_refused(self):
        jobs = generated_jobs()
        with self.assertRaises(te.ExclusionError):
            te.add_cluster_label(jobs, "")
        clash = json.loads(json.dumps(jobs))
        clash[0]["relabel_configs"].append({"target_label": "cluster", "replacement": "other"})
        with self.assertRaises(te.ExclusionError):
            te.add_cluster_label(clash, CLUSTER)

    def test_idempotent_and_manual_included(self):
        frag = manual_fragments(tmpdir(), ("mysql",))
        jobs, _ = te.merge_manual(generated_jobs(), str(frag), **merge_args())
        once, report = te.add_cluster_label(jobs, CLUSTER)
        self.assertIn("mysql-manual", report["jobs"])
        twice, _ = te.add_cluster_label(once, CLUSTER)
        self.assertEqual(once, twice)
        out = relabel(jobs_by_name(once)["mysql-manual"]["relabel_configs"], manual_meta("mysql", "m1"))
        self.assertEqual(out["cluster"], CLUSTER)


class ManualMerge(unittest.TestCase):
    def setUp(self):
        self.jobs = generated_jobs()

    def test_empty_or_absent_dir_is_identity(self):
        root = tmpdir()
        self.assertEqual(te.merge_manual(self.jobs, str(root / "absent"), **merge_args())[0], self.jobs)
        (root / "empty").mkdir()
        self.assertEqual(te.merge_manual(self.jobs, str(root / "empty"), **merge_args())[0], self.jobs)

    def test_interval_injected_and_rules_untouched(self):
        frag = manual_fragments(tmpdir(), ("postgresql",))
        jobs, _ = te.merge_manual(self.jobs, str(frag), **merge_args())
        job = jobs[-1]
        self.assertEqual((job["scrape_interval"], job["scrape_timeout"]), ("60s", "30s"))
        original = yaml.safe_load((frag / "postgresql-manual.yaml").read_text(encoding="utf-8"))[0]
        self.assertEqual(job["relabel_configs"], original["relabel_configs"])

    def test_refusals(self):
        cases = []
        frag = manual_fragments(tmpdir(), ("mysql",))
        path = frag / "mysql-manual.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("action: keep", "action: replace", 1), encoding="utf-8")
        cases.append((frag, merge_args()))
        frag = manual_fragments(tmpdir(), ("mysql",))
        write(frag / "notes.txt", "x")
        cases.append((frag, merge_args()))
        frag = manual_fragments(tmpdir(), ("mysql",))
        cases.append((frag, merge_args(namespace="other-ns")))
        cases.append((frag, merge_args(interval="")))
        cases.append((frag, merge_args(timeout="soon")))
        frag = tmpdir()
        write(frag / "mysql-manual.yaml", "- job_name: mysql-manual\n  static_configs: [{targets: ['x:1']}]\n")
        cases.append((frag, merge_args()))
        for directory, kwargs in cases:
            with self.assertRaises(te.ExclusionError, msg=str(directory)):
                te.merge_manual(self.jobs, str(directory), **kwargs)

    def test_duplicate_job_name_refused(self):
        frag = manual_fragments(tmpdir(), ("mysql",))
        jobs = self.jobs + [{"job_name": "mysql-manual"}]
        with self.assertRaises(te.ExclusionError):
            te.merge_manual(jobs, str(frag), **merge_args())

    def test_registry_reports_fragment_include_wiring(self):
        from dbops_manual import registry
        evidence = registry.scrape_wiring_evidence(str(REPO), "mysql-manual",
                                                   fragment_relpath=MANUAL_RELDIR + "/mysql-manual.yaml",
                                                   fragment_pending=True)
        deploy = DEPLOY if not WORKSHOP else REPO / "installer/deploy.sh"
        wired = MANUAL_RELDIR in deploy.read_text(encoding="utf-8") if deploy.exists() else False
        expected = ("fragment_include", "wired_on_write") if wired else ("", "absent")
        self.assertEqual((evidence["mechanism"], evidence["status"]), expected)
        self.assertEqual(evidence["wired"], wired)


@unittest.skipIf(WORKSHOP, "Production deploy.sh 함수 실행")
class ProductionHook(unittest.TestCase):
    def test_helm_receives_dropped_config(self):
        root = tmpdir()
        proc, received, _ = run_prod_update(root, overlay(aws("mysql-db1")))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        jobs = jobs_by_name(yaml.safe_load(received))
        self.assertIsNone(relabel(jobs["mysql"]["relabel_configs"], endpoint("mysql-db1")))
        self.assertIsNotNone(relabel(jobs["mysql"]["relabel_configs"], endpoint("mysql-db1", account=ACCT_B)))
        self.assertIn("dynamodb", jobs, "CloudWatch job 은 그대로 유지")

    def test_manual_jobs_merged_and_excluded_end_to_end(self):
        root = tmpdir()
        sel = {"source": "manual", "engine": "mysql", "instance": "m1"}
        proc, received, _ = run_prod_update(root, overlay(sel), manual_engines=("mysql",))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIn("[감시 제외] 적용 manual:mysql:m1", proc.stdout.decode("utf-8"))
        jobs = jobs_by_name(yaml.safe_load(received))
        self.assertEqual(jobs["mysql-manual"]["scrape_interval"], "60s")
        self.assertIsNone(relabel(jobs["mysql-manual"]["relabel_configs"], manual_meta("mysql", "m1")))
        self.assertIsNotNone(relabel(jobs["mysql-manual"]["relabel_configs"], manual_meta("mysql", "m2")))
        self.assertIsNotNone(relabel(jobs["mysql"]["relabel_configs"], endpoint("m1")))

    def test_ignored_cluster_is_logged(self):
        proc, received, _ = run_prod_update(tmpdir(), overlay(aws("db1", cluster="other-eks")))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("[감시 제외] 무시 aws:other-eks:", proc.stdout.decode("utf-8"))

    def test_no_overlay_keeps_generated_bytes(self):
        a, b = tmpdir(), tmpdir()
        proc_a, rec_a, _ = run_prod_update(a)
        proc_b, rec_b, _ = run_prod_update(b, overlay())
        self.assertEqual((proc_a.returncode, proc_b.returncode), (0, 0))
        self.assertEqual(rec_a, rec_b, "빈 제외 목록은 생성 파일을 바꾸지 않는다")
        self.assertNotIn("action: drop", rec_a)

    def test_damaged_overlay_stops_before_helm(self):
        root = tmpdir()
        proc, received, generated = run_prod_update(root, "schema: broken\n")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(received, "helm 이 호출되면 안 된다")
        self.assertFalse((root / "helm-args.txt").exists())
        clean, rec, _ = run_prod_update(tmpdir(), cluster="")
        self.assertEqual(generated.read_text(encoding="utf-8"), rec, "원본 job 파일 보존")

    def test_first_helm_does_not_invent_cluster_label(self):
        proc, received, generated = run_prod_update(tmpdir())
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertNotIn("[cluster 라벨]", proc.stdout.decode("utf-8"))
        self.assertNotIn("target_label: cluster", received)
        self.assertEqual(received, generated.read_text(encoding="utf-8"))

    def test_absent_engine_job_continues_to_helm(self):
        root = tmpdir()
        proc, received, _ = run_prod_update(root, overlay(aws("ora1", engine="oracle"), aws("mysql-db1")))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIsNotNone(received, "엔진 job 이 없다고 배포 중간에 멈추면 안 된다")
        out = proc.stdout.decode("utf-8")
        self.assertIn("[감시 제외] 미적용 aws:%s:%s:%s:oracle:ora1" % (CLUSTER, ACCT_A, REGION), out)
        self.assertIn("[감시 제외] 범위:", out)
        self.assertIn("readinessProbe", out)
        jobs = jobs_by_name(yaml.safe_load(received))
        self.assertNotIn("oracle", jobs)
        self.assertIsNone(relabel(jobs["mysql"]["relabel_configs"], endpoint("mysql-db1")))

    def test_empty_cluster_adds_no_label(self):
        proc, received, _ = run_prod_update(tmpdir(), cluster="")
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("target_label: cluster", received)


class UserFacingNotes(unittest.TestCase):
    def test_notes_do_not_claim_db_queries_or_other_paths_stop(self):
        text = "\n".join(te.NOTES)
        for needed in ("DB 조회는 멈추지 않습니다", "readinessProbe", "/metrics", "WORKSHOP_AUTO_DISCOVERY=true",
                       "prometheus.io/scrape", "no_job", "제외 완료가 아닙니다"):
            self.assertIn(needed, text)
        self.assertNotIn("DB 조회는 멈추지만", text)
        self.assertNotIn("stops querying the DB for that job", te.__doc__)

    def test_console_read_surfaces_the_notes(self):
        sys.path.insert(0, str(REPO / "central-console"))
        try:
            from dbops_console import target_exclusions as console
        finally:
            sys.path.pop(0)
        root = tmpdir()
        lib_into(root)
        self.assertEqual(console.read(str(root))["notes"], list(te.NOTES))


class Cli(unittest.TestCase):
    def test_validate_and_atomic_failure(self):
        root = tmpdir()
        jobs = root / "jobs.yaml"
        write(jobs, yaml.safe_dump(generated_jobs() if not WORKSHOP else te._load_jobs(ws_values_text(), "extraScrapeConfigs")))
        before = jobs.read_bytes()
        bad = root / "bad.yaml"
        write(bad, "schema: nope\n")
        self.assertEqual(te.main(["validate", "--overlay", str(root / "absent.yaml")]), 0)
        self.assertEqual(te.main(["validate", "--overlay", str(bad)]), 2)
        self.assertEqual(te.main(["apply", "--scrape-file", str(jobs), "--overlay", str(bad), "--cluster", CLUSTER]), 2)
        self.assertEqual(jobs.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
