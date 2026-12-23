"""Manual central synchronization follows the real Job, including a prior timeout."""
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("central_wait", ROOT / "scripts/run-central-sync.py")
WAIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WAIT)


class CentralJobWait(unittest.TestCase):
    def fixture(self, outcome):
        job = {"metadata": {"name": "custom-metrics-propagate-manual-old"},
               "spec": {"activeDeadlineSeconds": 1800}, "status": {}}
        calls = []

        def call(namespace, *args):
            calls.append(args)
            if args[:2] == ("get", "cronjob"):
                return json.dumps({"metadata": {"uid": "cron-uid"}})
            if args[:2] == ("get", "jobs"):
                return json.dumps({"items": [job]})
            if args[:2] == ("get", "job"):
                return json.dumps({**job, "status": {"conditions": [{
                    "type": outcome, "status": "True", "reason": "TestOutcome"}]}})
            if args[:2] == ("get", "pods"):
                return '{"items":[]}'
            self.fail("Unexpected Kubernetes call: " + repr(args))
        return call, calls

    def test_rejoin_existing_job_without_duplicate(self):
        call, calls = self.fixture("Complete")
        result = WAIT.run("db-monitoring", call=call, sleep=lambda _: self.fail("Unexpected wait"))
        self.assertEqual(result, "custom-metrics-propagate-manual-old")
        self.assertFalse(any(args[0] == "create" for args in calls))

    def test_failed_job_returns_error_immediately(self):
        call, _ = self.fixture("Failed")
        with self.assertRaisesRegex(RuntimeError, "TestOutcome"):
            WAIT.run("db-monitoring", call=call, sleep=lambda _: self.fail("Failure must not wait"))


if __name__ == "__main__":
    unittest.main()
