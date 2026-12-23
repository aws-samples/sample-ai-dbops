"""증설이 DB 부하를 바꾸지 않고, DB 오류를 용량 부족으로 오분류하지 않음을 고정한다.

이 파일은 실 AWS/EKS/DB 를 전혀 호출하지 않는다. 형제 테스트 모듈의 fixture 를 그대로
재사용하고(중복 fixture 가 서로 갈라지는 것을 막는다), 나머지는 소스 정적 불변 단정이다.

고정하는 두 가지 사실:
 1. Running exporter 의 DB 연결/인증/권한 오류는 Pending 스케줄러 사유가 아니므로 상한
    귀속(cap_attributed)에 절대 들어가지 않는다. 노드를 늘려도 DB 오류는 풀리지 않는다.
 2. 증설 경로(plan/apply)는 exporter replica, Prometheus scrape 주기, DB 동시 접속 수를
    읽지도 쓰지도 않는다. 바꾸는 것은 노드그룹 minSize/maxSize 와 우리 소유 객체뿐이다.
"""
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import unittest
from contextlib import redirect_stdout

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts/lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from dbops_autoscaler import diagnostics as diag


def _sibling(module_name, alias):
    """형제 테스트 파일을 fixture 모듈로 로드한다. TestCase 는 가져오지 않는다."""
    spec = importlib.util.spec_from_file_location(
        alias, str(Path(__file__).resolve().parent / (module_name + ".py")))
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


fx = _sibling("test_autoscaler_diagnostics", "autoscaler_diag_fixtures")
live = _sibling("test_autoscaler_runtime_live", "autoscaler_live_fixtures")

# 실제 운영에서 보는 DB 측 실패 문장. 어느 것도 스케줄러의 용량 메시지가 아니다.
DB_ERROR_MESSAGES = (
    "dial tcp 10.0.3.21:3306: connect: connection refused",
    "Access denied for user 'dbops'@'10.0.1.9' (using password: YES)",
    'FATAL: password authentication failed for user "dbops"',
    "FATAL: remaining connection slots are reserved for non-replication superuser connections",
    "pq: too many connections for role \"dbops\"",
    "Error 1045: Access denied; SELECT command denied to user 'dbops' for table 'events_statements_summary_by_digest'",
    "ORA-01017: invalid username/password; logon denied",
    "Login failed for user 'dbops'. Reason: The account is disabled.",
    "NOAUTH Authentication required.",
    "context deadline exceeded while scraping mysql://10.0.3.21:3306",
    "x509: certificate signed by unknown authority",
)


class DbErrorIsNotCapacityTests(unittest.TestCase):
    def test_db_errors_classify_to_no_capacity_reason(self):
        for message in DB_ERROR_MESSAGES:
            with self.subTest(message=message):
                self.assertEqual(diag.classify_pending_reasons(message), [])
                self.assertEqual(diag.classify_pending_reason(message),
                                 diag.REASON_PENDING_UNKNOWN)
                self.assertFalse(diag.cap_message_seen([message]))

    def test_running_exporter_with_db_error_is_never_cap_attributed(self):
        """상한에 도달해 있어도, DB 오류로 not-ready 인 Running exporter 는 용량 사유가 아니다."""
        observation = fx.observation(
            nodegroup={"ok": True, "data": fx.nodegroup_json(minimum=3, desired=5, maximum=5)},
            asg={"ok": True, "data": fx.asg_data(desired=5, minimum=3, maximum=5)},
            instances={"ok": True, "ids": ["i-%d" % i for i in range(5)], "running": 5,
                       "pending": 0, "unverified_ids": []},
            nodes={"ok": True, "items": [fx.node("n%d" % i) for i in range(5)]},
            pending_pods={"ok": True, "items": []},
            exporter_pods={"ok": True, "items": [fx.exporter_pod(ready=False)]})
        report = diag.assess(observation, fx.CONFIG, now=fx.NOW)

        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["by_reason"], {})
        self.assertEqual(report["pending"]["mixed_causes_total"], 0)
        for reason in diag.CAP_ATTRIBUTABLE:
            self.assertNotIn(reason, report["reasons"])
        # 상한 도달 자체는 사실로 보고되지만, exporter 의 not-ready 가 그 원인으로 귀속되지 않는다.
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])
        self.assertEqual((report["exporters"]["ready"], report["exporters"]["total"]), (0, 1))
        scrape = [s for s in report["stages"] if s["stage"] == diag.STAGE_SCRAPE][0]
        self.assertEqual(scrape["state"], diag.STATE_UNVERIFIED)

    def test_pending_pod_carrying_only_db_error_text_stays_unclassified(self):
        """스케줄러 메시지 자리에 DB 오류만 있으면 미분류다 — 조용히 용량으로 승격되지 않는다."""
        pod = fx.pending_pod(message=DB_ERROR_MESSAGES[0])
        observation = fx.observation(
            nodegroup={"ok": True, "data": fx.nodegroup_json(minimum=3, desired=5, maximum=5)},
            asg={"ok": True, "data": fx.asg_data(desired=5, minimum=3, maximum=5)},
            instances={"ok": True, "ids": ["i-%d" % i for i in range(5)], "running": 5,
                       "pending": 0, "unverified_ids": []},
            nodes={"ok": True, "items": [fx.node("n%d" % i) for i in range(5)]},
            pending_pods={"ok": True, "items": [pod]})
        report = diag.assess(observation, fx.CONFIG, now=fx.NOW)
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["unclassified_total"], 1)
        self.assertIn(diag.REASON_PENDING_UNKNOWN, report["reasons"])
        self.assertNotEqual(report["exit_code"], 0)

    def test_positive_control_real_capacity_text_is_attributed(self):
        """위 두 단정이 공허하지 않음을 증명하는 대조군: 스케줄러 용량 메시지는 귀속된다."""
        pod = fx.pending_pod(message="0/5 nodes are available: 5 Insufficient cpu.")
        observation = fx.observation(
            nodegroup={"ok": True, "data": fx.nodegroup_json(minimum=3, desired=5, maximum=5)},
            asg={"ok": True, "data": fx.asg_data(desired=5, minimum=3, maximum=5)},
            instances={"ok": True, "ids": ["i-%d" % i for i in range(5)], "running": 5,
                       "pending": 0, "unverified_ids": []},
            nodes={"ok": True, "items": [fx.node("n%d" % i) for i in range(5)]},
            pending_pods={"ok": True, "items": [pod]})
        report = diag.assess(observation, fx.CONFIG, now=fx.NOW)
        self.assertEqual(report["pending"]["cap_attributed_total"], 1)
        self.assertIn(diag.REASON_PENDING_CPU, report["reasons"])


class ScaleOutLeavesDbLoadAloneTests(unittest.TestCase):
    """증설이 exporter replica / scrape 주기 / DB 동시성 기본값을 올리지 않는다."""

    LIB_FILES = tuple(sorted((LIB / "dbops_autoscaler").glob("*.py")))
    DB_LOAD_TOKENS = ("scrape_interval", "scrape_timeout", "scrape_configs", "max_connections",
                      "DATA_SOURCE", "data_source_name", "MYSQL_PASSWORD", "exporter_ha",
                      "default_replicas", "PG_EXPORTER", "mysqld_exporter", "sql_exporter")

    def test_runtime_sources_contain_no_db_load_knob(self):
        self.assertTrue(self.LIB_FILES)
        for path in self.LIB_FILES:
            text = path.read_text(encoding="utf-8")
            for token in self.DB_LOAD_TOKENS:
                with self.subTest(file=path.name, token=token):
                    self.assertNotIn(token, text)

    def test_only_our_own_deployment_declares_replicas(self):
        """우리 컨트롤러 1 replica 외에 어떤 replica 도 선언/수정하지 않는다."""
        text = (LIB / "dbops_autoscaler/manifests.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'"replicas":\s*([0-9]+)', text), ["1"])
        for path in self.LIB_FILES:
            body = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotIn("kubectl scale", body)
                self.assertNotIn('"scale"', body)

    def test_read_whitelists_cannot_reach_db_or_exporter_config(self):
        self.assertEqual(diag.KUBE_READ_VERBS, ("get", "logs"))
        for service, operation in diag.AWS_READ_OPERATIONS:
            with self.subTest(op=operation):
                self.assertTrue(operation.startswith("describe")
                                or operation.startswith("get")
                                or operation.startswith("list"))
                self.assertNotIn(service, ("rds", "elasticache", "dynamodb", "amp", "secretsmanager"))

    def test_plan_touches_only_nodegroup_bounds_and_owned_objects(self):
        world = live.FakeWorld()
        config = live.write_config(dict(live.CONFIG))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = live.main(["plan", "--config", config], runner=world.runner)
        self.assertEqual(code, 0, buffer.getvalue())
        report = json.loads(buffer.getvalue())
        plan = report["plan"] if "plan" in report else report

        self.assertIs(plan["capacity"]["desired_size_written"], False)
        targets = [action["target"] for action in plan["actions"]]
        for target in targets:
            with self.subTest(target=target):
                self.assertNotIn("exporter", target.lower())
                self.assertNotIn("prometheus", target.lower())
        # 읽기 호출에도 DB/수집기 API 가 섞이지 않는다.
        joined = " ".join(" ".join(call) for call in world.calls)
        for forbidden in ("rds ", "elasticache ", "dynamodb ", "amp ", "secretsmanager ",
                          "configmap/prometheus", "scale "):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, joined)
        self.assertEqual(world.mutations, [])


if __name__ == "__main__":
    unittest.main()
