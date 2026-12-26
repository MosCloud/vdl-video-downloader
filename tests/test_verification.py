"""MP4 顶层数据长度检查。"""

from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vdl_core.verification import truncated_mdat


class MdatTests(unittest.TestCase):
    def check(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.mp4"
            path.write_bytes(data)
            return truncated_mdat(str(path), len(data))

    def test_only_top_level_boxes_count(self):
        nested = struct.pack(">I4s", 999, b"mdat")
        prefix = struct.pack(">I4s", 16, b"free") + nested
        media = struct.pack(">I4s", 12, b"mdat") + b"data"
        self.assertFalse(self.check(prefix + media))
        self.assertTrue(self.check(prefix + media + media[:-1]))

    def test_extended_length(self):
        media = struct.pack(">I4sQ", 1, b"mdat", 20) + b"data"
        self.assertFalse(self.check(media))
        self.assertTrue(self.check(media[:-1]))
        self.assertTrue(self.check(struct.pack(">I4sQ", 1, b"mdat", 2**32 + 16)))

    def test_unknown_or_invalid_lengths_are_inconclusive(self):
        for data in (
            struct.pack(">I4s", 0, b"mdat") + b"data",
            struct.pack(">I4s", 99, b"moov"),
            struct.pack(">I4s", 7, b"mdat"),
            struct.pack(">I4sQ", 1, b"mdat", 15),
            struct.pack(">I4s", 1, b"mdat") + b"short",
        ):
            with self.subTest(data=data):
                self.assertFalse(self.check(data))


if __name__ == "__main__":
    unittest.main()
