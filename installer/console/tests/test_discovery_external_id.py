"""Exercise the real AssumeRole shell helper without contacting AWS."""
import json
import os
from pathlib import Path
import re
import functools
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "auto-discovery/discovery.sh").read_text()
ASSUME = re.search(r"^assume_role\(\) \{\n.*?^\}\n", SOURCE, re.M | re.S).group(0)
ROLE = "arn:aws:iam::222222222222:role/DBMonitoringTargetRole"

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class DiscoveryExternalIdTests(unittest.TestCase):
    def test_redis_numeric_shard_is_a_string_in_all_kubernetes_labels(self):
        source = (ROOT / "auto-discovery/templates/redis-exporter-template.yaml").read_text()
        values = {"REDIS_CACHE_SHARD": "0001", "ACCOUNT_ID": "123456789012",
                  "REPLICAS": "2", "DB_PORT": "6379",
                  "REDIS_SCRIPT_ARGS": "", "REDIS_SCRIPT_VOLMOUNT": "", "REDIS_SCRIPT_VOLUME": ""}
        rendered = re.sub(r"\$\{([A-Z_]+)\}", lambda m: values.get(m[1], "fixture"), source)
        documents = list(yaml.safe_load_all(rendered))
        for doc in documents:
            metadata = [doc["metadata"]]
            if doc["kind"] == "Deployment":
                metadata.append(doc["spec"]["template"]["metadata"])
            for md in metadata:
                self.assertEqual(md["labels"]["cache-shard"], "0001")
                self.assertTrue(all(isinstance(v, str) for v in md["labels"].values()))

    def test_secret_name_pattern_keeps_braces_without_duplicate_suffix(self):
        prefix = SOURCE.split("# 통계 카운터")[0]
        for value in (None, "/db-monitoring/{identifier}/credentials", "/custom/{identifier}/login"):
            env = dict(os.environ)
            env.pop("SECRET_NAME_PATTERN", None)
            if value is not None:
                env["SECRET_NAME_PATTERN"] = value
            result = _run(["bash", "-c", prefix + '\nprintf "%s" "$SECRET_NAME_PATTERN"'],
                                    env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, value or "/db-monitoring/{identifier}/credentials")

    def invoke(self, account, denied=False):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "accounts.yaml"
            config.write_text(json.dumps({"accounts": [account]}))
            arguments = Path(tmp) / "argv"
            script = r'''
set -euo pipefail
log_info(){ :; }; log_error(){ :; }
aws(){
  printf '%s\n' "$@" > "$ARGUMENTS"
  [[ "$DENIED" == false ]] || return 1
  printf '%s' '{"Credentials":{"AccessKeyId":"fixture","SecretAccessKey":"fixture","SessionToken":"fixture","Expiration":"fixture"}}'
}
''' + ASSUME + '\nassume_role "$ROLE"\n'
            result = _run(
                ["bash", "-c", script], text=True, capture_output=True,
                env={**os.environ, "CONFIG_FILE": str(config), "ARGUMENTS": str(arguments),
                     "ROLE": ROLE, "DENIED": str(denied).lower()},
            )
            argv = arguments.read_text().splitlines() if arguments.exists() else []
            return result, argv

    def test_template_default_is_sent_to_sts(self):
        result, argv = self.invoke({"role_arn": ROLE})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(argv[argv.index("--external-id") + 1], "db-monitoring-222222222222")
        self.assertNotIn("fixture", result.stdout + result.stderr)

    def test_custom_external_id_is_passed_as_one_argument(self):
        result, argv = self.invoke({"role_arn": ROLE, "external_id": "customer/value+=@_1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(argv[argv.index("--external-id") + 1], "customer/value+=@_1")

    def test_unknown_account_and_invalid_type_do_not_call_sts(self):
        for account in ({}, {"role_arn": ROLE, "external_id": ["wrong"]}):
            result, argv = self.invoke(account)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(argv, [])

    def test_sts_denial_stays_failure(self):
        result, argv = self.invoke({"role_arn": ROLE}, denied=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--external-id", argv)
        self.assertNotIn("fixture", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
