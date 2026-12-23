"""Offline test of setup/render-daily-reporting.py: no cluster, AWS or network."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("render_daily_reporting", ROOT / "setup/render-daily-reporting.py")
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)
IMAGE = "123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/ai-daily@sha256:" + "a" * 64
ROLE = "arn:aws:iam::123456789012:role/dbops-daily"


class Args:
    def __init__(self, config_dir, **kw):
        self.config_dir, self.image, self.role_arn = config_dir, IMAGE, ROLE
        self.namespace, self.storage_class, self.state_size, self.region, self.allow_disabled = "db-monitoring", "gp3", "1Gi", None, False
        self.__dict__.update(kw)


class RenderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "daily-reporting.yaml").write_text((ROOT / "config/daily-reporting.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        (self.dir / "ai-daily.yaml").write_text("enabled: false\n", encoding="utf-8")

    def test_disabled_config_is_refused_without_flag(self):
        with self.assertRaises(R.RenderError):
            R.render(Args(self.dir, region="ap-northeast-2"))

    def test_render_shape_when_allowed(self):
        objects = R.render(Args(self.dir, region="ap-northeast-2", allow_disabled=True))
        self.assertEqual([o["kind"] for o in objects], ["ServiceAccount", "PersistentVolumeClaim", "ConfigMap", "Deployment"])
        deployment = objects[-1]["spec"]
        self.assertEqual((deployment["replicas"], deployment["strategy"]["type"]), (1, "Recreate"))
        container = deployment["template"]["spec"]["containers"][0]
        self.assertEqual(container["args"][:1], ["run"])
        self.assertEqual(container["command"], ["python3", "-m", "daily.reporting_service"])
        self.assertEqual(set(objects[2]["data"]), {"daily-reporting.yaml", "ai-daily.yaml"})
        yaml.safe_dump_all(objects)

    def test_legacy_must_be_disabled_and_image_pinned(self):
        (self.dir / "ai-daily.yaml").write_text("enabled: true\n", encoding="utf-8")
        with self.assertRaises(R.RenderError):
            R.render(Args(self.dir, region="ap-northeast-2", allow_disabled=True))
        (self.dir / "ai-daily.yaml").write_text("enabled: false\n", encoding="utf-8")
        with self.assertRaises(R.RenderError):
            R.render(Args(self.dir, region="ap-northeast-2", allow_disabled=True, image="repo:latest"))
        (self.dir / "ai-daily.yaml").unlink()
        with self.assertRaises(R.RenderError):
            R.render(Args(self.dir, region="ap-northeast-2", allow_disabled=True))


if __name__ == "__main__":
    unittest.main()
