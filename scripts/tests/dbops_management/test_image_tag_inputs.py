"""ECR 불변 태그에서 소스/이미지 자산/플랫폼 변경이 충돌하지 않는지 검증."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import support
from dbops_management import deploy
from test_render_manifests import FakeBundle


class BuildTag(unittest.TestCase):
    def tag(self, root, name, assets=None, platform="linux/amd64", bundle_hash=None):
        bundle = FakeBundle()
        if bundle_hash is not None:
            bundle.hash = bundle_hash
        with patch.object(deploy, "IMAGE_DIR", assets or deploy.IMAGE_DIR), \
             patch.object(deploy.image_module, "preflight"), \
             patch.object(deploy.bundle_module, "materialize"), \
             patch.object(deploy.image_module, "ensure_repository", return_value=("example/repo", False)), \
             patch.object(deploy.image_module, "build") as build, \
             patch.object(deploy.image_module, "login"), \
             patch.object(deploy.image_module, "push", return_value="example/repo@sha256:" + "a" * 64) as push:
            result = deploy.do_build_image(object(), support.config(), bundle, root / name, platform)
        self.assertEqual(result, ("example/repo@sha256:" + "a" * 64, False))
        tag = build.call_args.args[2].split(":", 1)[1]
        self.assertEqual(push.call_args.args[3], "example/repo:" + tag)
        self.assertEqual(build.call_args.kwargs["platform"], platform)
        self.assertRegex(tag, r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
        return tag

    def test_identical_inputs_have_identical_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(self.tag(root, "one"), self.tag(root, "two"))

    def test_each_asset_byte_change_changes_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = self.tag(root, "baseline")
            for index, name in enumerate(deploy.IMAGE_ASSETS):
                with self.subTest(asset=name):
                    assets = root / ("assets" + str(index))
                    assets.mkdir()
                    for filename in deploy.IMAGE_ASSETS:
                        shutil.copyfile(deploy.IMAGE_DIR / filename, assets / filename)
                    path = assets / name
                    path.write_bytes(path.read_bytes() + b"\n# asset regression change\n")
                    self.assertNotEqual(expected, self.tag(root, "build" + str(index), assets=assets))

    def test_platform_change_changes_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertNotEqual(self.tag(root, "amd64"), self.tag(root, "arm64", platform="linux/arm64"))

    def test_full_bundle_hash_change_changes_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertNotEqual(self.tag(root, "one", bundle_hash="b" * 64),
                                self.tag(root, "two", bundle_hash="b" * 63 + "c"))

    def test_asset_path_does_not_change_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "same-assets"
            assets.mkdir()
            for filename in deploy.IMAGE_ASSETS:
                shutil.copyfile(deploy.IMAGE_DIR / filename, assets / filename)
            self.assertEqual(self.tag(root, "one"), self.tag(root, "two", assets=assets))
