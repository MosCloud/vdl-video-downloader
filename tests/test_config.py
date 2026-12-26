"""用户默认值及显式参数覆盖。"""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vdl
from vdl_core.config import config_path, init_config, load_config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.file = self.home / "Library/Application Support/vdl/config.json"
        self.notices = []
        env = patch.dict(os.environ, HOME=home.name, VDL_CONFIG="", VDL_DOWNLOAD_DIR="")
        env.start()
        self.addCleanup(env.stop)

    def parse(self, *options):
        parser = vdl.build_parser()
        parser.set_defaults(**load_config(self.notices.append))
        return parser.parse_args(["URL", *options])

    def write(self, **values):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(values), encoding="utf-8")

    def test_no_file_uses_defaults_without_creating_it(self):
        args = self.parse()
        self.assertEqual(args.concurrency, 16)
        self.assertEqual((args.quality, args.verify), ("best", "full"))
        self.assertIsNone(args.output)
        self.assertIn("未找到", self.notices[0])
        self.assertIn("vdl --init-config", self.notices[0])
        self.assertFalse(self.file.parent.exists())

    def test_init_uses_builtin_values_without_creating_download_directory(self):
        self.assertEqual(config_path(), str(self.file))
        with patch.dict(os.environ, VDL_DOWNLOAD_DIR=str(self.home / "Movies")):
            self.assertEqual(init_config(), str(self.file))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")),
                         {"download_dir": "~/Downloads", "concurrency": 16,
                          "quality": "best", "verify": "full"})
        self.assertFalse((self.home / "Downloads").exists())

    def test_init_and_load_share_custom_path(self):
        os.environ["VDL_CONFIG"] = "~/settings/vdl.json"
        target = self.home / "settings/vdl.json"
        self.assertEqual(init_config(), str(target))
        self.assertEqual(Path(self.parse().output), self.home / "Downloads")
        self.assertFalse(self.file.exists())
        self.assertFalse(self.notices)

    def test_init_preserves_existing_file(self):
        self.write(concurrency=2)
        original = self.file.read_bytes()
        with self.assertRaises(FileExistsError):
            init_config()
        self.assertEqual(self.file.read_bytes(), original)

    def test_init_does_not_follow_symlinks(self):
        self.file.parent.mkdir(parents=True)
        target = self.home / "target"
        self.file.symlink_to(target)
        with self.assertRaises(FileExistsError):
            init_config()
        self.assertFalse(target.exists())
        target.write_bytes(b"previous")
        with self.assertRaises(FileExistsError):
            init_config()
        self.assertTrue(self.file.is_symlink())
        self.assertEqual(target.read_bytes(), b"previous")

    def test_file_and_explicit_overrides(self):
        self.write(download_dir="~/Movies 1.0", concurrency=3)
        args = self.parse()
        self.assertEqual(args.concurrency, 3)
        path = vdl.resolve_output(args.output, "https://example.com/lesson.mp4", "mp4")
        self.assertEqual(Path(path), self.home / "Movies 1.0/lesson.mp4")
        self.assertFalse(Path(path).parent.exists())
        args = self.parse("-o", "other.mp4", "-c", "48")
        self.assertEqual((args.output, args.concurrency), ("other.mp4", 48))
        self.assertFalse(self.notices)

    def test_quality_and_verification_can_be_overridden(self):
        for quality in ("best", "worst", "720p", "1080", 480):
            with self.subTest(quality=quality):
                self.write(quality=quality, verify="deep")
                args = self.parse()
                self.assertEqual((args.quality, args.verify), (str(quality), "deep"))
                args = self.parse("-q", "360", "--verify", "quick")
                self.assertEqual((args.quality, args.verify), ("360", "quick"))
                self.assertTrue(self.parse("--no-verify").no_verify)
        self.assertFalse(self.notices)

    def test_bad_download_preference_only_falls_back_for_that_field(self):
        for bad in (True, 0, -1, 1.5, None, [], "auto", "0p", "secret-720"):
            with self.subTest(bad=bad):
                self.write(quality=bad, verify="quick", concurrency=2)
                args = self.parse()
                self.assertEqual((args.quality, args.verify, args.concurrency), ("best", "quick", 2))
                self.assertIn("quality", self.notices[-1])
        self.write(quality="worst", verify="secret-skip")
        args = self.parse()
        self.assertEqual((args.quality, args.verify, args.no_verify), ("worst", "full", False))
        self.assertIn("verify", self.notices[-1])
        self.assertNotIn("secret", str(self.notices))

    def test_bad_file_never_echoes_contents(self):
        self.file.parent.mkdir(parents=True)
        for raw in (b'{"private":', b'[]', b'null', b'\xff'):
            with self.subTest(raw=raw):
                self.file.write_bytes(raw)
                self.notices.clear()
                self.assertEqual(load_config(self.notices.append), {})
                self.assertEqual(len(self.notices), 1)
                self.assertNotIn("private", self.notices[0])
                self.assertEqual(self.file.read_bytes(), raw)

    def test_invalid_concurrency_keeps_directory(self):
        for number in (0, -1, 33, "3", 1.5, True, None):
            with self.subTest(number=number):
                self.write(download_dir=str(self.home), concurrency=number)
                args = self.parse()
                self.assertEqual(args.concurrency, 16)
                self.assertEqual(Path(args.output), self.home)
                self.assertIn("concurrency", self.notices[-1])

    def test_invalid_directory_keeps_concurrency(self):
        for directory in ([], " ", "relative", "bad\0path", str(self.file)):
            with self.subTest(directory=directory):
                self.write(download_dir=directory, concurrency=1)
                args = self.parse()
                self.assertIsNone(args.output)
                self.assertEqual(args.concurrency, 1)
                self.assertIn("download_dir", self.notices[-1])

    def test_only_supported_settings_can_change(self):
        self.write(concurrency=32, engine="browser", no_verify=True, cookie="private")
        args = self.parse()
        self.assertEqual(args.concurrency, 32)
        self.assertEqual(args.engine, "auto")
        self.assertFalse(args.no_verify)
        self.assertIsNone(args.cookie)
        self.assertNotIn("private", str(self.notices))


if __name__ == "__main__":
    unittest.main()
