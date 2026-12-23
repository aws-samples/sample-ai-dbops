"""백로그 회귀 고정(2026-10-18) — 생성본 최신성 오프라인 검증.

E02(MySQL standard: source 69 / generated 67) 의 원인은 `custom-metrics/mysql/{tier}.yaml`
수정 후 `scripts/convert-mysql-collectors.py` 재실행 누락이었다. 기존
`scripts/tests/test_collector_matrix_sync.py` 는 메트릭 매핑 drift 만 보므로, 여기서는
"생성본이 실제 변환기 출력과 바이트 동일한가"를 직접 고정한다(help/주석/포맷 drift 포함).

DB·네트워크·배포 없음. 저장소 파일을 수정하지 않는다(임시 디렉터리에서만 생성).
실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import functools
import os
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

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, "..", ".."))
_CONVERTER = os.path.join(_REPO, "scripts", "convert-mysql-collectors.py")
_MYSQL = os.path.join(_REPO, "custom-metrics", "mysql")
_TIERS = ("realtime", "standard", "deep", "nonaws")


class TestGeneratedMysqlCollectorsAreCurrent(unittest.TestCase):
    """생성본 == 변환기 출력. 다르면 원본 수정 후 변환기 재실행이 누락된 것이다."""

    def test_generated_files_match_converter_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(_MYSQL, os.path.join(tmp, "custom-metrics", "mysql"))
            shutil.copy(os.path.join(_REPO, "custom-metrics", "mysql-nonaws-custom-queries.yaml"),
                        os.path.join(tmp, "custom-metrics", "mysql-nonaws-custom-queries.yaml"))
            os.makedirs(os.path.join(tmp, "scripts"))
            converter = os.path.join(tmp, "scripts", "convert-mysql-collectors.py")
            shutil.copy(_CONVERTER, converter)
            proc = _run_argv([sys.executable, converter], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for tier in _TIERS:
                rel = os.path.join("custom-metrics", "mysql", "sql-exporter", tier + ".yaml")
                with open(os.path.join(_REPO, rel), "rb") as f:
                    committed = f.read()
                with open(os.path.join(tmp, rel), "rb") as f:
                    regenerated = f.read()
                self.assertEqual(
                    committed, regenerated,
                    rel + ": 생성본이 변환기 출력과 다름 — "
                    "custom-metrics/mysql 원본 수정 후 scripts/convert-mysql-collectors.py 재실행 필요")


if __name__ == "__main__":
    unittest.main(verbosity=2)
