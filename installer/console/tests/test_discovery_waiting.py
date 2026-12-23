"""Auto-discovery in an account that already has databases (found live on 2026-12-04).

Before: one database without a credentials secret failed the whole discovery run, so "저장된 설정 적용" failed and the
CronJob stayed suspended in any account with other databases. And the console's own account screen stored a secret
under a name discovery does not read. Now such a database is skipped and listed on the card, and the account screen
also stores the secret discovery reads. No AWS and no cluster here: the shell functions run with stand-in commands.
"""
import json
import os
import re
import functools
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from test_console import good_draft, server
import addons
import mkuser

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO, "auto-discovery", "discovery.sh")

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


# 테스트용 가짜 값 (실제 자격 증명 아님)
FAKE_ADMIN_PW = "example-admin-password"
FAKE_MONITOR_PW = "pw-1"
MONITOR_SM_NAME = "db-monitoring/orders-pg/monitor"


def _function(text, name):
    return re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}\n", text, re.S | re.M).group(0)


def _bash(body, stand_ins):
    """Run shell text with stand-in commands on PATH. → (exit code, stdout, the lines the stand-ins recorded)."""
    with tempfile.TemporaryDirectory() as tmp:
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir)
        for name, text in stand_ins.items():
            path = os.path.join(bindir, name)
            with open(path, "w", newline="\n") as f:
                f.write("#!/usr/bin/env bash\n" + text)
            os.chmod(path, 0o755)
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], TMPDIR=tmp, CALLS=os.path.join(tmp, "calls"))
        prelude = ('set -euo pipefail\n'
                   'log_info(){ echo "I:$*" >&2; }; log_warn(){ echo "W:$*" >&2; }; log_error(){ echo "E:$*" >&2; }; log_debug(){ :; }\n'
                   'NAMESPACE=db-monitoring; SECRET_NAME_PATTERN="/db-monitoring/{identifier}/credentials"\n'
                   'WAITING_FILE="$TMPDIR/waiting"; ERROR_FLAG_FILE="$TMPDIR/error"; ERROR_COUNT=0\n')
        r = _run(["bash", "-c", prelude + body], env=env, capture_output=True, text=True)
        calls = open(env["CALLS"], encoding="utf-8").read() if os.path.exists(env["CALLS"]) else ""
        return r.returncode, r.stdout + r.stderr, calls


NOT_FOUND_AWS = ('echo "An error occurred (ResourceNotFoundException) when calling the GetSecretValue operation: '
                 'Secrets Manager can\'t find the specified secret." >&2\nexit 254\n')
DENIED_AWS = 'echo "An error occurred (AccessDeniedException) when calling the GetSecretValue operation" >&2\nexit 254\n'


class DiscoveryScriptTests(unittest.TestCase):
    def setUp(self):
        self.text = open(SCRIPT, encoding="utf-8").read()

    def test_missing_secret_is_its_own_outcome_and_a_warning(self):
        body = _function(self.text, "get_monitoring_credentials") + (
            'rc=0; get_monitoring_credentials orders-pg ap-northeast-2 "" postgresql || rc=$?; echo "RC=$rc"\n')
        code, out, _ = _bash(body, {"aws": NOT_FOUND_AWS})
        self.assertEqual(code, 0, out)
        self.assertIn("RC=10", out)
        self.assertIn("W:자격증명 Secret 없음(instance=orders-pg)", out)
        self.assertIn("/db-monitoring/orders-pg/credentials", out)      # says which secret to make
        self.assertNotIn("E:", out)

    def test_missing_instance_secret_still_falls_back_to_the_cluster_secret_name(self):
        body = _function(self.text, "get_monitoring_credentials") + (
            'rc=0; get_monitoring_credentials orders-aurora-1 ap-northeast-2 orders-aurora postgresql || rc=$?; echo "RC=$rc"\n')
        code, out, _ = _bash(body, {"aws": 'echo "$*" >> "$CALLS"\n' + NOT_FOUND_AWS})
        self.assertIn("RC=10", out)
        self.assertIn("/db-monitoring/orders-aurora/credentials", out)        # the hint names the cluster secret

    def test_a_secret_that_cannot_be_read_is_still_an_error(self):
        body = _function(self.text, "get_monitoring_credentials") + (
            'rc=0; get_monitoring_credentials orders-pg ap-northeast-2 "" postgresql || rc=$?; echo "RC=$rc"\n')
        code, out, _ = _bash(body, {"aws": DENIED_AWS})
        self.assertIn("RC=1", out)
        self.assertIn("E:자격증명 조회 실패", out)

    def test_deploy_skips_and_remembers_without_raising_the_error_flag(self):
        body = _function(self.text, "deploy_exporter")
        start = body.index("credentials_json=$(get_monitoring_credentials")
        skip = body[start:body.index("log_error \"자격증명 조회 실패로 배포 중단", start)]
        self.assertIn('"${_cred_rc}" -eq 10', skip)
        self.assertIn('>> "$WAITING_FILE"', skip)
        self.assertIn("return 3", skip)
        self.assertNotIn("ERROR_FLAG_FILE", skip)
        self.assertNotIn("ERROR_COUNT", skip)

    def test_skipped_databases_are_listed_and_published_and_the_run_is_not_failed(self):
        body = _function(self.text, "publish_waiting_databases") + (
            'printf "postgresql\\torders-pg\\t111122223333\\tap-northeast-2\\n" >> "$WAITING_FILE"\n'
            'printf "mysql\\torders-mysql\\t111122223333\\tap-northeast-2\\n" >> "$WAITING_FILE"\n'
            'printf "postgresql\\torders-pg\\t111122223333\\tap-northeast-2\\n" >> "$WAITING_FILE"\n'      # twice in one run
            'publish_waiting_databases; echo "RC=$?"; [ -f "$ERROR_FLAG_FILE" ] && echo FLAGGED || echo NOT-FLAGGED\n')
        kubectl = ('printf "%q " kubectl "$@" >> "$CALLS"; echo >> "$CALLS"\n'
                   'if [[ " $* " == *" apply "* ]]; then cat > /dev/null; fi\nexit 0\n')
        code, out, calls = _bash(body, {"kubectl": kubectl})
        self.assertEqual(code, 0, out)
        self.assertIn("RC=0", out)
        self.assertIn("NOT-FLAGGED", out)
        self.assertIn("W:자격증명 비밀이 없어 건너뛴 DB: 2개", out)
        self.assertIn("W:  - postgresql/orders-pg", out)
        self.assertIn("W:  - mysql/orders-mysql", out)
        self.assertIn("create configmap db-discovery-status -n db-monitoring", calls)
        self.assertIn("--from-literal=waiting_count=2", calls)

    def test_an_empty_list_is_published_too_so_that_the_card_clears(self):
        body = _function(self.text, "publish_waiting_databases") + 'publish_waiting_databases; echo "RC=$?"\n'
        kubectl = ('printf "%q " kubectl "$@" >> "$CALLS"; echo >> "$CALLS"\n'
                   'if [[ " $* " == *" apply "* ]]; then cat > /dev/null; fi\nexit 0\n')
        code, out, calls = _bash(body, {"kubectl": kubectl})
        self.assertIn("RC=0", out)
        self.assertIn("I:자격증명 비밀이 없어 건너뛴 DB: 없음", out)
        self.assertIn("--from-literal=waiting_count=0", calls)

    def test_a_status_record_that_cannot_be_written_does_not_fail_the_run(self):
        body = _function(self.text, "publish_waiting_databases") + 'publish_waiting_databases; echo "RC=$?"\n'
        code, out, _ = _bash(body, {"kubectl": "cat > /dev/null 2>&1 || true\nexit 1\n"})
        self.assertIn("RC=0", out)
        self.assertIn("W:상태 ConfigMap(db-discovery-status) 갱신 실패", out)

    def test_a_skipped_database_is_not_reported_as_a_failed_deployment(self):
        body = _function(self.text, "note_deploy_result") + (
            'note_deploy_result 3 orders-pg; note_deploy_result 1 orders-mysql; echo "RC=$?"\n')
        code, out, _ = _bash(body, {})
        self.assertEqual(code, 0, out)
        self.assertNotIn("orders-pg", out)
        self.assertIn("W:  ⚠️ Exporter 배포 실패(다음 대상 계속): orders-mysql", out)

    def test_every_caller_uses_the_note_and_the_run_publishes_the_list(self):
        self.assertEqual(self.text.count("Exporter 배포 실패(다음 대상 계속)"), 1)      # only inside note_deploy_result
        self.assertGreaterEqual(self.text.count("note_deploy_result $?"), 7)
        main = _function(self.text, "main")
        self.assertLess(main.index("cleanup_orphan_exporters"), main.index("publish_waiting_databases"))
        self.assertLess(main.index("publish_waiting_databases"), main.index('[ -f "$ERROR_FLAG_FILE" ]'))


class CredentialRefreshTests(unittest.TestCase):
    """A collector's pods read the account and password once, when they start. When the secret changes (a rotated
    password, a database made again under the same name) the stored value has to be rewritten AND the pods restarted:
    live, a rewritten secret alone left the pods signing in with the old password."""

    KUBECTL = ('printf "%q " kubectl "$@" >> "$CALLS"; echo >> "$CALLS"\n'
               'case " $* " in\n'
               '  *secret-version*" patch "*|*" patch "*) exit "${FAKE_PATCH_RC:-0}" ;;\n'
               '  *" get deployment "*secret-version*) printf "%s" "${FAKE_STAMP:-}" ;;\n'
               '  *" get deployment "*) printf "%s" "${FAKE_DEPLOYMENT:-}" ;;\n'
               '  *" get secret "*resourceVersion*) [ -n "${FAKE_K8S_SECRET:-}" ] || exit 1; printf "%s" "${FAKE_VERSION:-}" ;;\n'
               '  *" get secret "*) [ -n "${FAKE_K8S_SECRET:-}" ] || exit 1; printf "%s" "$FAKE_K8S_SECRET" ;;\n'
               'esac\nexit 0\n')
    AWS = 'printf "%s" "$FAKE_SM_SECRET"\n'
    # monitor / old-pw, stored as version 4711
    OLD = '{"metadata":{"resourceVersion":"4711"},"data":{"DATA_SOURCE_USER":"bW9uaXRvcg==","DATA_SOURCE_PASS":"b2xkLXB3"}}'
    NAME = "exporter-orders-pg-1a2b3c4d"

    def _check(self, *, engine="postgresql", deployment=NAME, k8s=OLD, stamp="4711",
               sm='{"username":"monitor","password":"old-pw"}', aws=None):
        text = open(SCRIPT, encoding="utf-8").read()
        body = (_function(text, "get_monitoring_credentials") + _function(text, "collector_credentials_current")
                + f'export FAKE_DEPLOYMENT=\'{deployment}\' FAKE_K8S_SECRET=\'{k8s}\' FAKE_SM_SECRET=\'{sm}\' FAKE_STAMP=\'{stamp}\'\n'
                + f'rc=0; collector_credentials_current orders-pg {engine} ap-northeast-2 "" 111122223333 || rc=$?; echo "RC=$rc"\n')
        code, out, calls = _bash(body, {"kubectl": self.KUBECTL, "aws": aws or self.AWS})
        self.assertEqual(code, 0, out)
        self.assertNotIn(" delete ", calls)                 # the check itself never removes anything
        self.assertNotIn("new-pw", out)                     # values are compared, never printed
        self.assertNotIn("old-pw", out)
        return out

    def test_same_credentials_and_pods_started_from_this_secret_are_current(self):
        self.assertIn("RC=0", self._check())

    def test_a_changed_password_or_account_asks_for_a_new_deployment(self):
        out = self._check(sm='{"username":"monitor","password":"new-pw"}')
        self.assertIn("RC=1", out)
        self.assertIn("I:  모니터링 자격증명이 바뀜", out)
        self.assertIn("RC=1", self._check(sm='{"username":"monitor2","password":"old-pw"}'))

    def test_a_rewritten_secret_whose_pods_were_not_restarted_asks_too(self):
        # what was seen live: the stored value already equals the secret, but the pods started from an older version of it
        out = self._check(stamp="4000")
        self.assertIn("RC=1", out)
        self.assertIn("Pod 가 지금의 자격증명 Secret 으로 뜬 것이 아님", out)

    def test_a_collector_made_before_this_mark_existed_is_deployed_once_more(self):
        self.assertIn("RC=1", self._check(stamp=""))

    def test_mysql_collectors_keep_their_credentials_under_other_keys(self):
        k8s = '{"metadata":{"resourceVersion":"4711"},"data":{"USERNAME":"bW9uaXRvcg==","PASSWORD":"b2xkLXB3"}}'
        self.assertIn("RC=0", self._check(engine="mysql", k8s=k8s))
        self.assertIn("RC=1", self._check(engine="mysql", k8s=k8s, sm='{"username":"monitor","password":"new-pw"}'))

    def test_nothing_is_asked_when_it_cannot_be_decided(self):
        for case in (dict(aws=NOT_FOUND_AWS),                 # the secret is gone
                     dict(aws=DENIED_AWS),                    # the secret cannot be read
                     dict(k8s=""),                            # the collector's own secret cannot be read
                     dict(deployment=""),                     # no collector made by discovery (the base installation collects it)
                     dict(engine="sqlserver", sm='{"username":"monitor","password":"new-pw"}')):
            self.assertIn("RC=0", self._check(**case), case)

    def _stamp(self, *, k8s=OLD, version="4712", patch_rc=0):
        text = open(SCRIPT, encoding="utf-8").read()
        body = ('SECRET_VERSION_ANNOTATION="discovery.db-monitoring/secret-version"\n' + _function(text, "stamp_secret_version")
                + f'export FAKE_K8S_SECRET=\'{k8s}\' FAKE_VERSION=\'{version}\' FAKE_PATCH_RC={patch_rc}\n'
                + f'stamp_secret_version {self.NAME}; echo "RC=$?"\n')
        code, out, calls = _bash(body, {"kubectl": self.KUBECTL})
        self.assertEqual(code, 0, out)
        self.assertIn("RC=0", out)
        return out, calls

    def test_the_deployment_records_which_version_of_the_secret_its_pods_use(self):
        _, calls = self._stamp()
        patch_line = next(line for line in calls.splitlines() if " patch " in line)
        self.assertIn(f"deployment {self.NAME} -n db-monitoring --type merge", patch_line)
        self.assertIn("discovery.db-monitoring/secret-version", patch_line)
        self.assertIn("4712", patch_line)                                   # the secret's version, nothing from its value
        self.assertNotIn("b2xkLXB3", calls)

    def test_a_collector_without_its_own_secret_is_not_marked(self):
        _, calls = self._stamp(k8s="")
        self.assertNotIn(" patch ", calls)

    def test_a_mark_that_cannot_be_written_is_a_warning_not_a_failed_deployment(self):
        out, _ = self._stamp(patch_rc=1)
        self.assertIn("W:  수집기 exporter-orders-pg-1a2b3c4d 에 Secret 버전을 적지 못했습니다", out)

    def test_the_relational_paths_check_before_they_skip_and_every_deployment_is_marked(self):
        text = open(SCRIPT, encoding="utf-8").read()
        self.assertEqual(text.count("&& collector_credentials_current "), 3)        # Aurora members, RDS MySQL, RDS PostgreSQL
        members = _function(text, "discover_cluster_instances")
        self.assertIn('collector_credentials_current "${inst_id}" "${engine}" "${region}" "${cluster_id}"', members)
        deploy = _function(text, "deploy_exporter")
        self.assertLess(deploy.index("kubectl apply -f -"), deploy.index('stamp_secret_version "${exporter_name}"'))


class CardTests(unittest.TestCase):
    def _kube(self, data):
        kube = Mock()
        kube.run.return_value = json.dumps({"data": data}) if data is not None else ""
        return kube

    def test_reads_the_skipped_databases(self):
        kube = self._kube({"checked_at": "2026-12-04T15:00:00Z", "waiting_count": "2",
                           "waiting": "postgresql\torders-pg\t111122223333\tap-northeast-2\nmysql\torders-mysql\t\t"})
        found = addons.discovery_waiting(kube, "eks")
        self.assertEqual(found["checked_at"], "2026-12-04T15:00:00Z")
        self.assertEqual([d["identifier"] for d in found["databases"]], ["orders-pg", "orders-mysql"])
        self.assertEqual(found["databases"][0], {"engine": "postgresql", "identifier": "orders-pg",
                                                 "account": "111122223333", "region": "ap-northeast-2"})
        self.assertIn("db-discovery-status", kube.run.call_args[0][1])

    def test_no_record_and_an_unreadable_record_are_both_nothing(self):
        self.assertIsNone(addons.discovery_waiting(self._kube(None), "eks"))
        broken = Mock()
        broken.run.side_effect = RuntimeError("forbidden")
        self.assertIsNone(addons.discovery_waiting(broken, "eks"))

    def test_an_empty_list_is_a_record_with_no_databases(self):
        found = addons.discovery_waiting(self._kube({"checked_at": "t", "waiting": ""}), "eks")
        self.assertEqual(found, {"checked_at": "t", "databases": []})

    def test_the_card_text_no_longer_says_that_applying_fails(self):
        card = next(a for a in addons.CATALOG if a["id"] == "auto-discovery")
        self.assertNotIn("실패", card["caution"])
        self.assertIn("건너뜁니다", card["caution"])
        self.assertIn("모니터링 계정 만들기", card["caution"])


class AccountScreenTests(unittest.TestCase):
    def _start(self, body):
        seen = []
        with patch.object(server, "load_draft", return_value=good_draft()), \
                patch.object(server.JOBS, "start", side_effect=lambda *a, **k: seen.append((a, k)) or {"id": "x"}):
            server.act_monitoring_user(body)
        return seen[0]

    BODY = {"engine": "aurora-postgresql", "host": "orders-pg.x.rds.amazonaws.com", "admin_user": "dbadmin",
            "admin_password": FAKE_ADMIN_PW, "monitor_user": "monitor", "secret_name": MONITOR_SM_NAME}

    def test_a_chosen_database_also_gets_the_secret_discovery_reads(self):
        args, kw = self._start({**self.BODY, "identifier": "orders-pg"})
        self.assertEqual(kw["env"]["DISCOVERY_SECRET_NAME"], "/db-monitoring/orders-pg/credentials")
        self.assertNotIn(FAKE_ADMIN_PW, json.dumps(args))

    def test_without_an_identifier_nothing_changes(self):
        _, kw = self._start(dict(self.BODY))
        self.assertNotIn("DISCOVERY_SECRET_NAME", kw["env"])

    def test_an_identifier_that_is_not_a_database_name_is_refused(self):
        for bad in ("../x", "a/b", "x" * 64, "-lead", "has space"):
            with self.assertRaises(ValueError):
                self._start({**self.BODY, "identifier": bad})

    def _secrets(self, error=None, tags=None):
        sm = Mock()
        if error:
            sm.create_secret.side_effect = ClientError({"Error": {"Code": error, "Message": "x"}}, "CreateSecret")
        sm.describe_secret.return_value = {"Tags": tags or []}
        return sm

    def test_the_discovery_secret_is_json_with_user_and_password(self):
        sm = self._secrets()
        mkuser.store_discovery_secret(sm, "/db-monitoring/orders-pg/credentials", "monitor", FAKE_MONITOR_PW, "aurora-postgresql", "h")
        kw = sm.create_secret.call_args.kwargs
        self.assertEqual(kw["Name"], "/db-monitoring/orders-pg/credentials")
        self.assertEqual(json.loads(kw["SecretString"]), {"username": "monitor", "password": FAKE_MONITOR_PW})
        self.assertIn(mkuser.OWNER_TAG, kw["Tags"])

    def test_an_existing_secret_of_this_platform_gets_the_new_password(self):
        sm = self._secrets("ResourceExistsException", tags=[mkuser.OWNER_TAG])
        mkuser.store_discovery_secret(sm, "/db-monitoring/orders-pg/credentials", "monitor", "pw-2", "aurora-postgresql", "h")
        self.assertEqual(json.loads(sm.put_secret_value.call_args.kwargs["SecretString"])["password"], "pw-2")

    def test_someone_elses_secret_is_left_alone(self):
        sm = self._secrets("ResourceExistsException", tags=[{"Key": "team", "Value": "payments"}])
        mkuser.store_discovery_secret(sm, "/db-monitoring/orders-pg/credentials", "monitor", "pw-3", "aurora-postgresql", "h")
        sm.put_secret_value.assert_not_called()

    def test_a_refused_secret_is_a_notice_not_a_failure(self):
        sm = self._secrets("AccessDeniedException")
        mkuser.store_discovery_secret(sm, "/db-monitoring/orders-pg/credentials", "monitor", "pw-4", "aurora-postgresql", "h")
        sm.put_secret_value.assert_not_called()


class CleanupSwitchTests(unittest.TestCase):
    """A deleted database's collector is removed unless the card switch is turned off."""

    def _config(self, discovery):
        draft = good_draft()
        draft["addons"] = {"auto-discovery": discovery}
        with patch.object(server, "generated", return_value=None):
            return server.render_config(draft)["monitoring"]["auto_discovery"]

    def test_on_unless_turned_off(self):
        image = "111122223333.dkr.ecr.us-west-2.amazonaws.com/x/discovery-tools@sha256:" + "a" * 64
        self.assertIs(self._config({"enabled": True, "image": image})["auto_cleanup"], True)
        self.assertIs(self._config({"enabled": True, "image": image, "auto_cleanup": True})["auto_cleanup"], True)
        self.assertIs(self._config({"enabled": True, "image": image, "auto_cleanup": False})["auto_cleanup"], False)

    def test_the_value_must_be_true_or_false(self):
        from test_console import configgen
        draft = good_draft()
        draft["addons"] = {"auto-discovery": {"enabled": False, "image": "", "auto_cleanup": "yes"}}
        self.assertIn("addons.auto-discovery.auto_cleanup", [e["field"] for e in configgen.validate(draft)])
        draft["addons"]["auto-discovery"]["auto_cleanup"] = False
        self.assertNotIn("addons.auto-discovery.auto_cleanup", [e["field"] for e in configgen.validate(draft)])

    def test_the_deploy_script_passes_the_switch_to_the_discovery_job(self):
        deploy = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        self.assertIn("'.monitoring.auto_discovery.auto_cleanup'", deploy)
        self.assertIn('--from-literal=auto_cleanup="${AUTO_DISCOVERY_CLEANUP}"', deploy)


if __name__ == "__main__":
    unittest.main()
