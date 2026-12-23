"""Redis DB connectivity must not be inferred from the exporter HTTP up metric."""
import unittest

from test_target_inventory import (ti, NOW, CLUSTER, FakeClient, Fixture, health, vector,
                                   is_up, is_unscoped)


class RedisObserver(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        self.labels = {"job": "redis", "db_instance": "cache-one", "db_engine": "valkey",
                       "instance": "exporter:9121", "cluster": CLUSTER, "pod": "p-1",
                       "namespace": "db-monitoring", "account_id": "111111111111",
                       "region": "ap-northeast-2"}

    def entry(self, name, value, labels=None):
        return {"metric": {"__name__": name, **(labels or self.labels)}, "value": [NOW, str(value)]}

    def read(self, *, connection=1, connection_stamp=NOW-10, labels=None,
             duplicate=False, duplicate_ts=False, failure=None, up=1, raw_extra=None):
        values = [] if connection is None else [self.entry("redis_up", connection, labels)]
        stamps = [] if connection_stamp is None else [self.entry("", connection_stamp, labels)]
        if duplicate:
            values *= 2
        if duplicate_ts:
            stamps *= 2
        client = FakeClient([
            (lambda q: q.startswith("timestamp(redis_up{"), failure or vector(stamps)),
            (lambda q: q.startswith("redis_up{"), vector(values)),
            (lambda q: q.startswith("timestamp(up{"), vector([self.entry("", NOW-10)])),
            (is_unscoped, vector([])),
            (is_up, vector([self.entry("up", up)] + (raw_extra or []))),
        ])
        obs = ti.Observer(health(client)).read()
        rows = ti.read(self.fx.root, obs, now=NOW)["items"]
        row = next(row for row in rows if row["id"] == "cache-one")
        return obs, row, client

    def test_fixed_redis_queries_include_scope_and_raw_timestamp(self):
        obs, row, client = self.read()
        self.assertEqual(obs["queries_sent"], 5)
        self.assertEqual(obs["status"], "ok")
        queries = [q for q, _ in client.calls]
        self.assertEqual(queries[3], 'redis_up{cluster="%s",job=~"redis|redis-manual"}' % CLUSTER)
        self.assertEqual(queries[4], "timestamp(%s)" % queries[3])
        self.assertEqual(row["collection"]["status"], "up")
        self.assertEqual(row["collection"]["connection_metric"], "redis_up")
        self.assertTrue(all(at == NOW for _, at in client.calls))

    def test_exporter_up_connection_down_is_down(self):
        _, row, _ = self.read(connection=0)
        self.assertEqual(row["collection"]["status"], "down")
        self.assertIn("redis_up=0", row["collection"]["reason"])

    def test_missing_connection_does_not_mean_up(self):
        _, row, _ = self.read(connection=None)
        self.assertEqual(row["collection"]["status"], "unknown")

    def test_stale_missing_future_timestamp_and_nonfinite_connection_are_unknown(self):
        for kwargs in ({"connection_stamp": None}, {"connection_stamp": NOW-999},
                       {"connection_stamp": NOW+999}, {"connection": "NaN"},
                       {"connection": "Inf"}, {"connection": 2}):
            with self.subTest(kwargs=kwargs):
                _, row, _ = self.read(**kwargs)
                self.assertEqual(row["collection"]["status"], "unknown")

    def test_different_raw_labels_are_not_joined_even_when_display_labels_match(self):
        labels = dict(self.labels, arbitrary_label="other")
        _, row, _ = self.read(labels=labels)
        self.assertEqual(row["collection"]["status"], "unknown")

    def test_different_cluster_or_account_is_not_joined(self):
        for labels in (dict(self.labels, cluster="other-eks"),
                       dict(self.labels, account_id="222222222222")):
            _, row, _ = self.read(labels=labels)
            self.assertEqual(row["collection"]["status"], "unknown")

    def test_duplicate_connection_value_or_timestamp_is_unknown(self):
        for kwargs in ({"duplicate": True}, {"duplicate_ts": True}):
            _, row, _ = self.read(**kwargs)
            self.assertEqual(row["collection"]["status"], "unknown")

    def test_timestamp_query_failure_is_partial_not_healthy(self):
        obs, row, _ = self.read(failure=RuntimeError("secret detail"))
        self.assertEqual(obs["status"], "partial")
        self.assertIn("redis_up_query_failed:RuntimeError", obs["reason"])
        self.assertNotIn("secret detail", obs["reason"])
        self.assertEqual(row["collection"]["status"], "unknown")

    def test_up_zero_does_not_need_connection_evidence_to_show_failure(self):
        _, row, _ = self.read(up=0, connection=None)
        self.assertEqual(row["collection"]["status"], "down")

    def test_duplicate_up_same_raw_label_is_unknown_even_if_first_is_up(self):
        obs, row, _ = self.read(connection=1, raw_extra=[self.entry("up", 1)])
        self.assertEqual(obs["status"], "partial")
        self.assertEqual(row["collection"]["status"], "unknown")
        self.assertTrue(obs["series"][0]["duplicate_series"])
        self.assertIsNone(obs["series"][0]["sample_ts"])

    def test_duplicate_up_does_not_shift_raw_label_join(self):
        extra = [self.entry("up", 1), self.entry("up", 1, dict(self.labels, db_instance="other"))]
        obs, row, _ = self.read(connection=0, raw_extra=extra)
        self.assertEqual(row["collection"]["status"], "unknown")
        self.assertTrue(obs["series"][0]["duplicate_series"])
        other = next(item for item in obs["series"] if item["labels"]["db_instance"] == "other")
        self.assertIsNone(other["redis_up"]["value"])


    def test_malformed_cached_connection_stays_unknown(self):
        obs, _, _ = self.read()
        obs["series"][0]["redis_up"] = "not-a-metric"
        row = next(row for row in ti.read(self.fx.root, obs, now=NOW)["items"]
                   if row["id"] == "cache-one")
        self.assertEqual(row["collection"]["status"], "unknown")

    def test_stored_observation_reages_connection_timestamp(self):
        obs, _, _ = self.read()
        row = next(row for row in ti.read(self.fx.root, obs, now=NOW+999)["items"]
                   if row["id"] == "cache-one")
        self.assertEqual(row["collection"]["status"], "stale")


if __name__ == "__main__":
    unittest.main()
