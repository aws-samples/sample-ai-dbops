"""Execute real model-settings shell fragments only. No deploy/cloud commands."""
import functools
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Git/bin/bash.exe")

class ModelShellGuards(unittest.TestCase):
    def setUp(self):
        if not Path(BASH).is_file():
            self.skipTest("Bash unavailable")
        self.sources = {name: (AGENT/"setup"/name).read_text(encoding="utf-8")
                        for name in ("deploy.sh", "deploy-trigger.sh")}

    def shell(self, source, grade=None, config=None):
        fragment = source[source.index("_mc() {"):]
        fragment = fragment[:fragment.index("for _m in ")]
        fragment = fragment.replace("python3 -c", '"' + sys.executable.replace("\\", "/") + '" -c')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"model.yaml"
            path.write_text(config if config is not None else (AGENT/"config/model_config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
            program = 'set -euo pipefail\ndie() { echo "$*" >&2; exit 1; }\nMODEL_CFG="' + path.as_posix() + '"\n' + fragment + '\necho GUARD_PASSED\n'
            env = dict(os.environ)
            for key in list(env):
                if key.startswith("CROSS_REVIEW_") or key in ("PRIMARY_MODEL_ID", "DEBATE_MODEL_ID", "REPORT_TAG_KEYS"):
                    env.pop(key)
            if grade is not None:
                env["CROSS_REVIEW_GRADES"] = grade
            env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
            return _run_argv([BASH,"-c",program], capture_output=True, text=True,
                                  encoding="utf-8",errors="replace",env=env,timeout=60)

    def test_valid_grades_reach_end(self):
        for name, source in self.sources.items():
            for value in ("gold", "gold,silver,bronze"):
                with self.subTest(script=name,grade=value):
                    p=self.shell(source,value)
                    self.assertEqual(p.returncode,0,p.stderr)
                    self.assertIn("GUARD_PASSED",p.stdout)

    def test_invalid_grades_fail_before_deployment(self):
        for name, source in self.sources.items():
            for value in ("GOLD", "gold;exit", "gold,", "gold,silver2"):
                with self.subTest(script=name,grade=value):
                    p=self.shell(source,value)
                    self.assertNotEqual(p.returncode,0,p.stdout)
                    self.assertNotIn("GUARD_PASSED",p.stdout)
                    self.assertIn("CROSS_REVIEW_GRADES",p.stderr)

    def test_malformed_config_assignment_aborts_under_errexit(self):
        for name,source in self.sources.items():
            with self.subTest(script=name):
                p=self.shell(source,config="primary_model_id: [unclosed\n")
                self.assertNotEqual(p.returncode,0)
                self.assertNotIn("GUARD_PASSED",p.stdout)
                self.assertTrue(p.stderr)

    def test_mapping_root_failure_aborts_under_errexit(self):
        for name,source in self.sources.items():
            with self.subTest(script=name):
                p=self.shell(source,config="- invalid-root\n")
                self.assertNotEqual(p.returncode,0)
                self.assertNotIn("GUARD_PASSED",p.stdout)
                self.assertIn("YAML mapping",p.stderr)

if __name__ == "__main__":
    unittest.main(verbosity=2)
