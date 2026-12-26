"""批量输入的行号、内容保留和错误提示。"""

import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vdl_core.batch import read_batch_file, select_batch_lines


class BatchFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "urls.txt"

    def test_file_preserves_line_numbers_order_and_duplicates(self):
        first = "https://example.com/课程?id=1&part=2#start"
        second = r"http://localhost:8080\?a\=1\&b\=2"
        self.path.write_bytes(f"\ufeff  # 课程\r\n {first} \r\n\t\r\n{second}\n{first}".encode())
        self.assertEqual(read_batch_file(str(self.path)), [(2, first), (4, second), (5, first)])

    def test_select_original_lines_in_requested_order(self):
        first = "https://example.com/a"
        second = "https://example.com/b"
        self.path.write_text(f"# 课程\n{first}\n\n{second}\n{first}", encoding="utf-8")
        entries = read_batch_file(str(self.path))
        self.assertEqual(select_batch_lines(entries, ()), [(2, first), (4, second), (5, first)])
        self.assertEqual(select_batch_lines(entries, 4), [(4, second)])
        self.assertEqual(select_batch_lines(entries, (5, 2, range(4, 6), 2)),
                         [(5, first), (2, first), (4, second)])

    def test_select_stops_at_first_missing_line(self):
        entries = [(2, "https://example.com/a"), (4, "https://example.com/b")]
        for selection, missing in ((1, 1), ((range(2, 5),), 3), ((4, 6), 6), ((range(4, 10**30),), 5)):
            with self.subTest(selection=selection):
                with self.assertRaisesRegex(ValueError, f"清单第 {missing} 行"):
                    select_batch_lines(entries, selection)

    def test_stdin_stays_open(self):
        with patch("sys.stdin", io.StringIO("\ufeffhttps://example.com/a\n")) as stream:
            self.assertEqual(read_batch_file("-"), [(1, "https://example.com/a")])
            self.assertFalse(stream.closed)

    def test_bad_address_after_valid_entry_reports_only_line(self):
        for bad in ("ftp://example.com/private", "https:///private", "https://" + "[private",
                    "http://localhost:99999/private", "https://example.com/ private"):
            with self.subTest(bad=bad):
                self.path.write_text(f"https://example.com/a\n# comment\n{bad}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "第 3 行") as error:
                    read_batch_file(str(self.path))
                self.assertNotIn("private", str(error.exception))

    def test_invalid_utf8_reports_line(self):
        self.path.write_bytes(b"# comment\n\xffprivate")
        with self.assertRaisesRegex(ValueError, "第 2 行.*UTF-8") as error:
            read_batch_file(str(self.path))
        self.assertNotIn("private", str(error.exception))

    def test_missing_and_empty_file(self):
        with self.assertRaisesRegex(ValueError, "无法读取"):
            read_batch_file(str(self.path))
        self.path.write_text("\n   # comment\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "没有"):
            read_batch_file(str(self.path))


if __name__ == "__main__":
    unittest.main()
