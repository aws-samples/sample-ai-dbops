from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console import binding, environment, target_inventory
from dbops_console.server import Handler
from dbops_console.service import Service
from test_engine_monitoring import payload
from test_target_inventory import Fixture, NOW, observation, series


class EngineEnvironmentHandler(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        root = Path(__file__).resolve().parents[2]
        relative = "scripts/lib/dbops_target_exclusions.py"
        self.fx.write(relative, (root / relative).read_text(encoding="utf-8"))
        self.data = payload()
        self.original = deepcopy(self.data)
        self.app = SimpleNamespace(
            repo=self.fx.root, _target_observation=None, checked=Service.checked,
            store=SimpleNamespace(transaction=lambda: nullcontext(None), revision=lambda db: 7),
            refresh_targets=mock.Mock(side_effect=AssertionError("GET must not refresh")))
        self.handler = object.__new__(Handler)
        self.handler.path = "/api/environment"
        self.handler.server = SimpleNamespace(app=self.app)
        self.handler.boundary = mock.Mock()
        self.handler.session = mock.Mock(return_value={"user": {"name": "viewer", "role": "viewer"}})
        self.handler.send = mock.Mock()

    def read(self, cached=None, record=None):
        self.app._target_observation = cached
        before = deepcopy(cached)
        with mock.patch.object(environment, "read", return_value=self.data), \
             mock.patch.object(binding, "read", return_value=record), \
             mock.patch.object(target_inventory.time, "time", return_value=NOW), \
             mock.patch.object(target_inventory.Observer, "read", side_effect=AssertionError("no live queries")):
            self.handler._get()
        self.app.refresh_targets.assert_not_called()
        self.assertEqual(self.data, self.original)
        self.assertEqual(cached, before)
        status, body = self.handler.send.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(body["revision"], 7)
        return body["data"]

    def test_disconnected_cache_is_unknown_not_healthy(self):
        data = self.read()
        self.assertTrue(all(row["observed_status"] == "unknown" for row in data["monitoring"]["engines"]))
        self.assertTrue(all(row["observed_counts"]["up"] is None for row in data["monitoring"]["engines"]))
        self.assertEqual(data["scope"], self.original["scope"])

    def test_fresh_cache_is_forwarded_without_changing_discovery_setting(self):
        data = self.read(observation([series("sql-one", engine="mssql", job="mssql")]))
        row = next(row for row in data["monitoring"]["engines"] if row["engine"] == "sqlserver")
        self.assertEqual(row["observed_status"], "up")
        self.assertEqual(row["observed_counts"], {"up": 1, "down": 0, "unknown": 0})
        self.assertFalse(row["configured"] or row["enabled"] or row["discovery_enabled"])
        self.assertIn("registered_counts", row)

    def test_stale_cache_does_not_report_old_success(self):
        data = self.read(observation([series("sql-one", engine="mssql", job="mssql")], epoch=NOW - 1000))
        row = next(row for row in data["monitoring"]["engines"] if row["engine"] == "sqlserver")
        self.assertEqual(row["observed_status"], "unknown")
        self.assertIsNone(row["observed_counts"]["up"])

    def test_failed_refresh_cache_is_unknown_and_never_reuses_old_success(self):
        # Service.refresh_targets stores this exact dict when the observer raises.
        service_failure = {"status": "unavailable", "items": [],
                           "reason": "운영 대상 조회 실패. 이전 상태를 현재 상태로 표시하지 않습니다."}
        observer_failure = target_inventory.unavailable_observation("query_failed:RuntimeError", now=NOW)
        leftover_series = dict(observation([series("sql-one", engine="mssql", job="mssql")],
                                           status="unavailable"), reason="failed refresh")
        for label, cached in (("service_failure", service_failure), ("observer_failure", observer_failure),
                              ("failed_with_leftover_series", leftover_series)):
            with self.subTest(label):
                data = self.read(cached)
                engines = data["monitoring"]["engines"]
                self.assertTrue(all(row["observed_status"] == "unknown" for row in engines))
                self.assertTrue(all(row["observed_counts"]["up"] is None for row in engines))
                observation_view = data["monitoring"]["observation"]
                self.assertEqual(observation_view["coverage"]["status"], "unavailable")
                source = next(item for item in observation_view["sources"] if item["id"] == "prometheus_up")
                self.assertEqual(source["status"], "unavailable")
                self.assertEqual(source["reason"], cached["reason"])

    def test_installer_read_only_annotation_runs_after_engine_annotation(self):
        data = self.read(record={"bound": False})
        self.assertIs(data["installation"]["bound"], False)
        self.assertIs(data["monitoring"]["supported"], False)
        self.assertTrue(all(row["supported"] is False for row in data["monitoring"]["engines"]))
        self.assertTrue(all("observed_status" in row for row in data["monitoring"]["engines"]))
        # manual_only is derived from the per-engine support seen by the engine annotation.
        # If the installer marked every row read-only first, mysql/postgresql/sqlserver/redis
        # would also become manual_only. Only oracle (unsupported in payload()) may be.
        self.assertEqual({row["engine"]: row["manual_only"] for row in data["monitoring"]["engines"]},
                         {"mysql": False, "postgresql": False, "sqlserver": False,
                          "oracle": True, "redis": False, "dynamodb": False})
