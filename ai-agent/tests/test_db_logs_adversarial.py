"""Lead review regressions: official formats and structured-only safety, no network."""
import json
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db_logs.config import validate_config, ConfigError
from db_logs.normalize import classify, diagnostic, parse_elasticache_record


class StructuredEvidenceReviewTests(unittest.TestCase):
    def test_arbitrary_excerpts_cannot_be_enabled(self):
        with self.assertRaises(ConfigError):
            validate_config({"output": {"include_excerpts": True}})

    def test_official_slow_json_duration_microseconds(self):
        message = json.dumps({"CacheClusterId": "cache-a", "CacheNodeId": "0001",
                              "Duration (us)": 1200, "Command": "GET ... (1 more arguments)"})
        result = classify(message, log_type="slow-log", engine="valkey", service="elasticache")
        self.assertEqual(result["duration_ms"], 1.2)
        self.assertEqual(result["command"], "GET")

    def test_official_slow_text_target_and_duration(self):
        message = "cache-a,0001,1605631822,30,GET ... (1 more arguments),192.168.12.104:55452,client-sensitive"
        record = parse_elasticache_record(message, "slow-log")
        self.assertEqual(record["cache_cluster_id"], "cache-a")
        result = classify(message, log_type="slow-log", engine="valkey", service="elasticache")
        self.assertAlmostEqual(result["duration_ms"], 0.03)
        self.assertNotIn("client-sensitive", json.dumps(result))
        self.assertNotIn("192.168.12.104", json.dumps(result))

    def test_official_engine_text_target_and_level(self):
        message = "cache-a/0001:M 29 Oct 2020 20:12:20.499 UTC * Replica is waiting for next BGSAVE"
        record = parse_elasticache_record(message, "engine-log")
        self.assertEqual(record["cache_cluster_id"], "cache-a")
        result = classify(message, log_type="engine-log", engine="valkey", service="elasticache")
        self.assertEqual(result["severity"], "NOTICE")

    def test_engine_level_not_arbitrary_body(self):
        leak = "private-token-do-not-return"
        result = classify(json.dumps({"CacheClusterId": "cache-a", "LogLevel": leak}),
                          log_type="engine-log", engine="valkey", service="elasticache")
        self.assertNotIn(leak.upper(), json.dumps(result))
        self.assertNotIn(leak, json.dumps(result))

    def test_numbers_always_valid_finite_json(self):
        cases = [("slowquery", "mysql", "Query_time: " + "9" * 500 + ".0 Lock_time: 0"),
                 ("slow-log", "valkey", json.dumps({"Duration (us)": "Infinity"})),
                 ("slow-log", "valkey", json.dumps({"Duration (us)": "NaN"}))]
        for log_type, engine, message in cases:
            with self.subTest(log_type=log_type, engine=engine):
                result = classify(message, log_type=log_type, engine=engine)
                json.dumps(result, allow_nan=False)
                for value in result.values():
                    if isinstance(value, float):
                        self.assertTrue(math.isfinite(value))

    def test_arbitrary_audit_tokens_are_not_diagnostics(self):
        leak = "Privatesensitive"
        message = "time,server,user,host,conn,queryid," + leak + ",database,object,0"
        result = classify(message, log_type="audit", engine="mysql")
        self.assertNotIn(leak.upper(), json.dumps(result))
        self.assertNotIn(leak, json.dumps(result))

    def test_arbitrary_command_and_control_plane_tokens_are_not_evidence(self):
        secrets = ("PRIVATETOKEN", "PrivateName", "PrivateSource")
        slow = json.dumps({"CacheClusterId": "cache-a", "Duration (us)": 400,
                           "Command": secrets[0] + " redacted-arguments"})
        control = json.dumps({"eventName": secrets[1], "eventSource": secrets[2],
                              "errorCode": secrets[0]})
        for message, log_type, engine in ((slow, "slow-log", "valkey"),
                                          (control, "cloudtrail", "dynamodb")):
            result = classify(message, log_type=log_type, engine=engine)
            encoded = json.dumps(result, ensure_ascii=False)
            for leak in secrets:
                self.assertNotIn(leak, encoded)

    def test_untrusted_event_refs_are_bounded_and_not_forwarded(self):
        leak = "password=hunter2--untrusted-instructions"
        message = "[ERROR] [MY-010000] [Server] server restart"
        result = diagnostic({"message": message, "timestamp": 1000,
                             "eventId": leak, "logStreamName": leak},
                            log_group="/aws/rds/instance/db-a/error", log_type="error",
                            engine="mysql", service="rds")
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(leak, encoded)
        self.assertIn("ref", result)

    def test_raw_message_never_returned(self):
        leak = "private-person@example.invalid"
        message = "[ERROR] [MY-010000] [Server] " + leak + " password=private-password"
        result = diagnostic({"message": message, "timestamp": 1000, "ingestionTime": 1010,
                             "eventId": "id-1", "logStreamName": "db-a"},
                            log_group="/aws/rds/instance/db-a/error", log_type="error",
                            engine="mysql", service="rds", excerpt_mode="structured_only")
        encoded = json.dumps(result)
        self.assertNotIn(leak, encoded)
        self.assertNotIn("private-password", encoded)
        self.assertEqual(result["error_code"], "MY-010000")
        self.assertIn("ref", result)


if __name__ == "__main__":
    unittest.main()
