"""Durable ownership, atomic pipeline commits and the notice outbox."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily import admin
from daily.store import Store

SERVER = "acct/region/db-1"
SNAPSHOT = {"key": "daily/db-1/2026-10-18/job.json", "digest": "d" * 64, "bytes": 10}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "daily.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def claim(self, owner="owner-a", date="2026-10-18", now=1000, lease=1800):
        return self.store.claim(SERVER, date, "job-1", owner, now, lease)

    def test_one_run_per_server_and_day(self):
        self.assertIsNotNone(self.claim())
        self.assertIsNone(self.claim(owner="owner-b"))
        self.assertIsNotNone(self.claim())  # Same owner resumes its own row.
        self.assertEqual(len(self.store.open_runs(SERVER)), 1)

    def test_expired_lease_is_taken_over_without_resetting_phase(self):
        self.claim()
        self.store.commit(SERVER, "2026-10-18", "owner-a", "captured", 1100, body={"snapshot": SNAPSHOT})
        self.assertIsNone(self.claim(owner="owner-b", now=1200))
        taken = self.claim(owner="owner-b", now=1000 + 1801)
        self.assertEqual(taken["phase"], "captured")
        self.assertEqual(taken["body"]["snapshot"], SNAPSHOT)

    def test_terminal_run_is_never_reclaimed(self):
        self.claim()
        for phase in ("done", "failed"):
            self.store.commit(SERVER, "2026-10-18", "owner-a", phase, 1100)
            self.assertIsNone(self.claim(now=2000))
            self.assertIsNone(self.claim(owner="owner-b", now=99999))

    def test_commit_requires_ownership(self):
        self.claim()
        with self.assertRaises(ValueError):
            self.store.commit(SERVER, "2026-10-18", "owner-b", "captured", 1100)
        with self.assertRaises(ValueError):
            self.store.commit(SERVER, "2026-10-19", "owner-a", "captured", 1100)
        self.assertEqual(self.store.get_run(SERVER, "2026-10-18")["phase"], "claimed")

    def test_commit_is_atomic_across_phase_state_outbox_and_index(self):
        self.claim()

        def mutate(state):
            state["scope_baselines"]["parameters"] = {"date": "2026-10-18", "key": SNAPSHOT["key"],
                                                      "digest": SNAPSHOT["digest"]}
            state["last_success_date"] = "2026-10-18"

        original = self.store.db
        calls = {"n": 0}

        class FailOnCommit:
            """Fault injection between the writes and the COMMIT of one pipeline step."""

            def execute(self, sql, *args):
                if sql == "COMMIT":
                    calls["n"] += 1
                    raise sqlite3.OperationalError("disk I/O error")
                return original.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(original, name)

        self.store.db = FailOnCommit()
        with self.assertRaises(sqlite3.OperationalError):
            self.store.commit(SERVER, "2026-10-18", "owner-a", "compared", 1200, body={"changed": True},
                              state_mutator=mutate, snapshot_record=SNAPSHOT,
                              outbox=[{"kind": "daily_changes", "server_id": SERVER}],
                              reports=[("compared", {"changed": True})])
        self.store.db = original
        self.assertEqual(calls["n"], 1)
        # Nothing moved: no baseline, no outbox row, no index entry, phase unchanged.
        self.assertEqual(self.store.read(SERVER)["scope_baselines"], {})
        self.assertIsNone(self.store.read(SERVER)["last_success_date"])
        self.assertEqual(self.store.outbox_rows(SERVER), [])
        self.assertEqual(self.store.list_snapshots(SERVER), [])
        self.assertEqual(self.store.get_run(SERVER, "2026-10-18")["phase"], "claimed")
        # Retrying the same step commits everything together.
        self.store.commit(SERVER, "2026-10-18", "owner-a", "compared", 1300, body={"changed": True},
                          state_mutator=mutate, snapshot_record=SNAPSHOT,
                          outbox=[{"kind": "daily_changes", "server_id": SERVER}],
                          reports=[("compared", {"changed": True})])
        self.assertEqual(self.store.read(SERVER)["last_success_date"], "2026-10-18")
        self.assertEqual(len(self.store.outbox_rows(SERVER)), 1)
        self.assertEqual(self.store.list_snapshots(SERVER)[0]["key"], SNAPSHOT["key"])
        self.assertEqual(self.store.get_run(SERVER, "2026-10-18")["phase"], "compared")

    def test_outbox_pending_ordering_and_settlement(self):
        self.store.enqueue(SERVER, "2026-10-18", {"kind": "a", "server_id": SERVER}, 1000)
        self.store.enqueue(SERVER, "2026-10-18", {"kind": "b", "server_id": SERVER}, 1001)
        pending = self.store.pending_notices(SERVER, 1002)
        self.assertEqual([row["kind"] for row in pending], ["a", "b"])
        self.store.settle_notice(pending[0]["id"], "pending", 1002, attempts=1, next_at=1500)
        self.assertEqual([row["kind"] for row in self.store.pending_notices(SERVER, 1100)], ["b"])
        self.assertEqual([row["kind"] for row in self.store.pending_notices(SERVER, 1600)], ["a", "b"])
        self.store.settle_notice(pending[1]["id"], "sent", 1700, attempts=1)
        self.assertEqual([row["kind"] for row in self.store.outbox_rows(SERVER, "sent")], ["b"])

    def test_retry_notices_rearms_only_exhausted(self):
        self.store.enqueue(SERVER, "2026-10-18", {"kind": "a", "server_id": SERVER}, 1000)
        self.store.enqueue(SERVER, "2026-10-18", {"kind": "b", "server_id": SERVER}, 1000)
        rows = self.store.outbox_rows(SERVER)
        self.store.settle_notice(rows[0]["id"], "exhausted", 1100, attempts=5, next_at=1100)
        self.store.settle_notice(rows[1]["id"], "sent", 1100, attempts=1)
        self.assertEqual(self.store.retry_notices(SERVER, 1200), 1)
        self.assertEqual([row["kind"] for row in self.store.pending_notices(SERVER, 1200)], ["a"])

    def test_operator_reset_reopens_for_recapture_only(self):
        self.claim()
        self.store.commit(SERVER, "2026-10-18", "owner-a", "failed", 1100, body={"stage": "capture"})
        with self.assertRaises(ValueError):
            self.store.operator_reset(SERVER, "2026-10-18", "compared", 1200)
        with self.assertRaises(ValueError):
            self.store.operator_reset(SERVER, "2026-10-17", "claimed", 1200)
        self.store.operator_reset(SERVER, "2026-10-18", "claimed", 1200)
        run = self.store.get_run(SERVER, "2026-10-18")
        self.assertEqual((run["phase"], run["owner"]), ("claimed", ""))
        self.assertIsNotNone(self.claim(owner="owner-b", now=1300))
        self.assertEqual([r["status"] for r in self.store.reports_of(SERVER)], ["operator_reset"])

    def test_state_defaults_and_reserve_notice_interval(self):
        state = self.store.read(SERVER)
        self.assertEqual(state["scope_baselines"], {})
        self.assertEqual(state["baseline_gap"], {})
        self.assertTrue(self.store.reserve_notice(SERVER, "daily_pass_failed", 1000, 3600))
        self.assertFalse(self.store.reserve_notice(SERVER, "daily_pass_failed", 2000, 3600))
        self.assertTrue(self.store.reserve_notice(SERVER, "daily_pass_failed", 4601, 3600))

    def test_snapshot_index_lifecycle(self):
        self.claim()
        self.store.commit(SERVER, "2026-10-18", "owner-a", "captured", 1100, snapshot_record=SNAPSHOT)
        self.assertEqual(len(self.store.list_snapshots(SERVER)), 1)
        self.store.delete_snapshot(SERVER, "2026-10-18")
        self.assertEqual(self.store.list_snapshots(SERVER), [])

    def test_journal_never_holds_a_snapshot_payload(self):
        self.claim()
        self.store.commit(SERVER, "2026-10-18", "owner-a", "captured", 1100, snapshot_record=SNAPSHOT,
                          body={"snapshot": SNAPSHOT})
        rows = self.store.db.execute("SELECT body FROM runs").fetchall()
        self.assertNotIn("parameters", rows[0]["body"])


class AdminTests(unittest.TestCase):
    """daily.admin is journal-only: it never captures, never calls AWS, never invents a missed day."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "daily.db")
        self.store.claim(SERVER, "2026-10-18", "job-1", "owner-a", 1000, 1800)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_inspect_reports_state_runs_and_snapshots(self):
        self.store.commit(SERVER, "2026-10-18", "owner-a", "captured", 1100, snapshot_record=SNAPSHOT)
        out = admin.inspect(self.store, SERVER)
        self.assertEqual(out["server_id"], SERVER)
        self.assertEqual([r["phase"] for r in out["open_runs"]], ["captured"])
        self.assertEqual(len(out["snapshots"]), 1)
        self.assertEqual(out["outbox"], [])

    def test_reopen_requires_acknowledgement_and_reopens_once(self):
        with self.assertRaises(ValueError):
            admin.reopen(self.store, SERVER, "2026-10-18", False, now=1200)
        self.store.commit(SERVER, "2026-10-18", "owner-a", "done", 1100)
        admin.reopen(self.store, SERVER, "2026-10-18", True, now=1200)
        self.assertEqual(self.store.get_run(SERVER, "2026-10-18")["phase"], "claimed")

    def test_reopen_rejects_a_day_that_was_never_recorded(self):
        with self.assertRaises(ValueError):
            admin.reopen(self.store, SERVER, "2026-10-01", True, now=1200)

    def test_retry_notices_rearms_only_exhausted_rows(self):
        self.store.commit(SERVER, "2026-10-18", "owner-a", "captured", 1100,
                          outbox=[{"notice_id": "n-1", "kind": "daily_changes", "subject": "s",
                                   "body": "b", "next_at": 1100}])
        row = self.store.outbox_rows(SERVER)[0]
        self.store.settle_notice(row["id"], "exhausted", 1200, 3, 0)
        with self.assertRaises(ValueError):
            admin.retry_notices(self.store, SERVER, False, now=1300)
        self.assertEqual(admin.retry_notices(self.store, SERVER, True, now=1300), 1)
        again = self.store.outbox_rows(SERVER)[0]
        self.assertEqual((again["status"], again["attempts"], again["next_at"]), ("pending", 0, 1300))
        self.assertEqual(admin.retry_notices(self.store, SERVER, True, now=1400), 0)


if __name__ == "__main__":
    unittest.main()
