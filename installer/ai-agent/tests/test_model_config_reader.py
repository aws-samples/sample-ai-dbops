"""Offline regression for the `_mc` model-config reader embedded in setup/deploy*.sh.

No AWS, no cluster, no deployment: the embedded `python3 -c` snippet is extracted from the
shipped shell scripts and executed directly, so the test guards the real code path rather
than a copy of it.

Covered contracts (all asserted with PYTHONUTF8=0, i.e. UTF-8 mode OFF, because that is the
condition under which the unencoded `open()` used to abort deploy-trigger.sh silently):
  * `open(..., encoding='utf-8')` -- a UTF-8 config holding Korean text parses even when the
    interpreter default encoding is not UTF-8.
  * The config path arrives through `sys.argv[2]`, so a Korean directory path also works.
  * Key lookup: nested dotted keys, list -> comma join, bool -> lowercase, missing -> empty.
  * Rejection with a non-empty stderr (never a silent success) for an empty file, malformed
    YAML, and a non-mapping document root.
  * `_mc` stderr is not discarded by the shell, and both scripts embed the same reader.
"""
import functools
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS = {
    "deploy-trigger.sh": AGENT_DIR / "setup" / "deploy-trigger.sh",
    "deploy.sh": AGENT_DIR / "setup" / "deploy.sh",
}
TIMEOUT = 60

_MC_RE = re.compile(
    r"_mc\(\)\s*\{\s*python3 -c \"(?P<code>.*?)\"\s+\"\$1\"\s+\"\$\{MODEL_CFG\}\";\s*\}",
    re.DOTALL,
)

KOREAN_CONFIG = """\
# 모델 설정 — 한국어 주석과 이모지 ✅ 를 포함한다
primary_model_id: anthropic.claude-sonnet-4-20250514-v1:0
report_tag_keys:
  - owner
  - 서비스
cross_review:
  enabled: true
  max_rounds: 3
  review_model_id: anthropic.claude-opus-4-20250514-v1:0
  note: 교차검증 설정
"""


def _extract_reader(path):
    text = path.read_text(encoding="utf-8")
    match = _MC_RE.search(text)
    if match is None:
        return None, text
    return match.group("code"), text


def _env_without_utf8_mode():
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    env.pop("PYTHONIOENCODING", None)
    env.pop("PYTHONLEGACYWINDOWSSTDIO", None)
    return env


def _run(args, env=None):
    return _run_argv(
        [sys.executable] + list(args),
        capture_output=True,
        timeout=TIMEOUT,
        env=env if env is not None else _env_without_utf8_mode(),
    )


def _text(raw):
    return raw.decode("utf-8", errors="replace")


class ModelConfigReaderTests(unittest.TestCase):
    """The reader snippet is run as-is, with UTF-8 mode disabled."""

    @classmethod
    def setUpClass(cls):
        missing = [name for name, path in SCRIPTS.items() if not path.is_file()]
        if missing:
            raise unittest.SkipTest("script not found: %s" % ", ".join(missing))
        cls.readers = {}
        cls.sources = {}
        for name, path in SCRIPTS.items():
            reader, source = _extract_reader(path)
            if reader is None:
                raise AssertionError("could not extract the _mc reader from %s" % path)
            cls.readers[name] = reader
            cls.sources[name] = source
        cls.reader = cls.readers["deploy-trigger.sh"]
        probe = _run(["-c", "import yaml"])
        if probe.returncode != 0:
            raise unittest.SkipTest("PyYAML unavailable for %s" % sys.executable)

    def _write(self, name, content, encoding="utf-8", subdir=None):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        base = Path(holder.name)
        if subdir:
            base = base / subdir
            base.mkdir(parents=True)
        target = base / name
        target.write_text(content, encoding=encoding)
        return target

    def _read(self, key, cfg_path, reader=None):
        return _run(["-c", reader or self.reader, key, str(cfg_path)])

    # --- environment sanity: the regression condition must really be active -------------
    def test_utf8_mode_is_actually_disabled_in_the_child(self):
        done = _run(["-c", "import sys;print(sys.flags.utf8_mode)"])
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip(), "0",
                         "PYTHONUTF8=0 did not take effect; the encoding regression "
                         "would not be exercised")

    # --- source-level contracts ---------------------------------------------------------
    def test_both_scripts_embed_the_same_reader(self):
        self.assertEqual(self.readers["deploy-trigger.sh"], self.readers["deploy.sh"])

    def test_reader_opens_the_config_with_explicit_utf8(self):
        self.assertIn("encoding='utf-8'", self.reader)

    def test_reader_takes_the_config_path_from_argv(self):
        self.assertIn("sys.argv[2]", self.reader)

    def test_reader_stderr_is_not_discarded(self):
        for name, source in self.sources.items():
            for line in source.splitlines():
                if "_mc" in line and "2>/dev/null" in line:
                    self.fail("%s discards _mc stderr: %s" % (name, line.strip()))

    # --- behaviour with UTF-8 mode off --------------------------------------------------
    def test_korean_utf8_config_parses(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG)
        done = self._read("primary_model_id", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip(),
                         "anthropic.claude-sonnet-4-20250514-v1:0")
        self.assertEqual(_text(done.stderr), "")

    def test_korean_directory_path_parses(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG, subdir="설정_디렉터리")
        done = self._read("cross_review.review_model_id", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip(),
                         "anthropic.claude-opus-4-20250514-v1:0")

    def test_repo_config_parses(self):
        cfg = AGENT_DIR / "config" / "model_config.yaml"
        if not cfg.is_file():
            self.skipTest("config/model_config.yaml not present")
        done = self._read("primary_model_id", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertTrue(_text(done.stdout).strip(),
                        "primary_model_id must resolve from the committed config")

    def test_both_readers_agree_on_the_repo_config(self):
        cfg = AGENT_DIR / "config" / "model_config.yaml"
        if not cfg.is_file():
            self.skipTest("config/model_config.yaml not present")
        results = {name: self._read("primary_model_id", cfg, reader)
                   for name, reader in self.readers.items()}
        for name, done in results.items():
            self.assertEqual(done.returncode, 0, "%s: %s" % (name, _text(done.stderr)))
        self.assertEqual(*[_text(d.stdout) for d in results.values()])

    def test_nested_key_is_resolved(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG)
        done = self._read("cross_review.max_rounds", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip(), "3")

    def test_list_value_is_comma_joined(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG)
        done = self._read("report_tag_keys", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip().split(",")[0], "owner")

    def test_bool_value_is_lowercased_for_shell(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG)
        done = self._read("cross_review.enabled", cfg)
        self.assertEqual(done.returncode, 0, _text(done.stderr))
        self.assertEqual(_text(done.stdout).strip(), "true")

    def test_missing_key_prints_nothing_and_succeeds(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG)
        for key in ("absent_key", "cross_review.absent_key", "absent.nested.key"):
            with self.subTest(key=key):
                done = self._read(key, cfg)
                self.assertEqual(done.returncode, 0, _text(done.stderr))
                self.assertEqual(_text(done.stdout).strip(), "")

    # --- rejection paths: must fail loudly, never silently --------------------------- --
    def _assert_rejected(self, cfg, expect_mapping_message):
        done = self._read("primary_model_id", cfg)
        self.assertNotEqual(done.returncode, 0, "reader accepted an invalid config")
        self.assertTrue(_text(done.stderr).strip(), "rejection produced no stderr")
        if expect_mapping_message:
            self.assertIn("YAML mapping", _text(done.stderr))

    def test_empty_config_is_rejected_with_stderr(self):
        self._assert_rejected(self._write("model_config.yaml", ""), True)

    def test_comment_only_config_is_rejected_with_stderr(self):
        self._assert_rejected(self._write("model_config.yaml", "# 주석만 있는 파일\n"), True)

    def test_sequence_root_is_rejected_with_stderr(self):
        self._assert_rejected(self._write("model_config.yaml", "- 항목1\n- 항목2\n"), True)

    def test_scalar_root_is_rejected_with_stderr(self):
        self._assert_rejected(self._write("model_config.yaml", "그냥 문자열\n"), True)

    def test_malformed_yaml_is_rejected_with_stderr(self):
        broken = "primary_model_id: [unclosed\ncross_review:\n  enabled: true\n"
        self._assert_rejected(self._write("model_config.yaml", broken), False)

    def test_missing_file_is_rejected_with_stderr(self):
        cfg = self._write("model_config.yaml", KOREAN_CONFIG).parent / "absent.yaml"
        self._assert_rejected(cfg, False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
