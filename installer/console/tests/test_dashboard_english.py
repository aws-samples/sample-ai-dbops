"""Grafana dashboards are installed in the language of the screen that started the deployment.

Grafana does not switch a dashboard's titles by user, so deploy.sh installs the Korean JSON as it is, or - when the
console noted English (.generated/dashboard-language) or DASHBOARD_LANGUAGE=en is given - replaces every Korean
title and description with the English of <dashboards folder>/i18n/en.json.
"""
import json
import os
from pathlib import Path
import re
import shutil
import functools
import subprocess
import tempfile
import unittest

INSTALLER = Path(__file__).resolve().parents[2]
FOLDERS = ("grafana/dashboards", "dashboards")
HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def korean_texts(dashboard):
    found = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for name, value in node.items():
                walk(value, name)
        elif isinstance(node, list):
            for value in node:
                walk(value, key)
        elif isinstance(node, str) and HANGUL.search(node) and key != "__doc__":      # __doc__ is a note for maintainers
            found.add(node)

    walk(dashboard)
    return found


class DashboardEnglish(unittest.TestCase):
    def test_every_korean_title_and_description_has_english(self):
        total = 0
        for folder in FOLDERS:
            texts = set()
            for path in sorted((INSTALLER / folder).glob("*.json")):
                texts |= korean_texts(json.loads(path.read_text(encoding="utf-8")))
            english = json.loads((INSTALLER / folder / "i18n/en.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(texts - set(english)), [], f"add the English to {folder}/i18n/en.json")
            self.assertEqual(sorted(set(english) - texts), [], f"no longer in a dashboard: remove from {folder}/i18n/en.json")
            self.assertEqual([k for k, v in english.items() if HANGUL.search(v) or not v.strip()], [])
            total += len(texts)
        self.assertGreater(total, 60)

    def test_deploy_script_replaces_the_text_only_for_english(self):
        if not (shutil.which("bash") and shutil.which("jq")):
            self.skipTest("bash and jq are needed")
        script = (INSTALLER / "deploy.sh").read_text(encoding="utf-8")
        functions = "\n".join(re.search(r"^%s\(\) \{.*?^\}$" % name, script, re.S | re.M).group(0)
                              for name in ("dashboard_language", "localize_dashboard"))
        self.assertEqual(script.count('| localize_dashboard "$dash_dir"'), 2)      # the EKS Grafana and the managed Grafana paths
        folder = INSTALLER / "grafana/dashboards"
        source = (folder / "mysql-overview.json").read_text(encoding="utf-8")

        def run(env=None, marker=None):
            with tempfile.TemporaryDirectory() as tmp:
                if marker is not None:
                    (Path(tmp) / ".generated").mkdir()
                    (Path(tmp) / ".generated/dashboard-language").write_text(marker, encoding="utf-8")
                done = _run(["bash", "-c", f'SCRIPT_DIR="{tmp}"\n{functions}\nlocalize_dashboard "{folder}"'], input=source,
                                      env={**{k: v for k, v in os.environ.items() if k != "DASHBOARD_LANGUAGE"}, **(env or {})},
                                      capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)
                return json.loads(done.stdout)

        korean = json.loads(source)
        self.assertEqual(run(), korean)                                         # nothing noted: as written
        self.assertEqual(run(marker="ko\n"), korean)
        for english in (run(env={"DASHBOARD_LANGUAGE": "en"}), run(marker="en\n")):
            self.assertEqual(korean_texts(english), set())
            self.assertEqual(english["uid"], korean["uid"])                     # the same dashboard, other titles
            self.assertIn("Slow Queries", json.dumps(english))
        self.assertEqual(run(env={"DASHBOARD_LANGUAGE": "ko"}, marker="en\n"), korean)      # the variable wins over the note


if __name__ == "__main__":
    unittest.main()
