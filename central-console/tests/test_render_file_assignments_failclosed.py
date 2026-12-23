import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "scripts" / "lib"
sys.path.insert(0, str(LIB))
import dbops_intervals.render  # noqa: E402
render = sys.modules['dbops_intervals.render']
from dbops_intervals.config import IntervalConfigError  # noqa: E402


class RenderFileFailClosed(unittest.TestCase):
    def _src(self, d):
        p = Path(d) / "x.yaml"
        p.write_text("a: 1\n", encoding="utf-8")
        return str(p)

    def test_missing_module_raises(self):
        orig = importlib.util.spec_from_file_location
        importlib.util.spec_from_file_location = lambda *a, **k: orig("_x", str(LIB / "no_such_module.py"))
        try:
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaises(IntervalConfigError):
                    render.render_file("mysql", "standard", self._src(d))
        finally:
            importlib.util.spec_from_file_location = orig

    def test_no_config_keeps_identity(self):
        with tempfile.TemporaryDirectory() as d:
            src = self._src(d)
            self.assertEqual(render.render_file("redis", "standard", src), "a: 1\n")


if __name__ == "__main__":
    unittest.main()
