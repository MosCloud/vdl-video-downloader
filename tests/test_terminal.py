"""进度刷新、终端宽度与日志兼容性。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vdl_core import terminal


class TTY(StringIO):
    def isatty(self):
        return True


class TerminalTests(unittest.TestCase):
    def test_ordinary_and_narrow_line_use_available_columns(self):
        for columns in (20, 36, 60, 80, 120):
            with self.subTest(columns=columns):
                line = terminal.progress_line(382, 500, 8.6 * 1024**2, 14,
                                              segments=True, columns=columns)
                self.assertLess(terminal.cells(line), columns)
                self.assertIn("76.4%", line)
                self.assertEqual("█" in line, columns >= 60)
                if columns >= 36:
                    self.assertIn("8.6MiB/s", line)
                if columns >= 80:
                    self.assertIn("382/500", line)
                    self.assertIn("ETA 00:14", line)

    def test_partial_cells_show_movement_without_color(self):
        with patch.object(terminal, "_USE_COLOR", False):
            for done, expected in (
                (0, "░" * 20),
                (1, "▏" + "░" * 19),
                (60, "█" * 12 + "░" * 8),
                (64, "█" * 12 + "▊" + "░" * 7),
                (99, "█" * 19 + "▊"),
                (100, "█" * 20),
            ):
                line = terminal.progress_line(done, 100, 0, None, segments=True, columns=80)
                self.assertIn(f"  {expected}  {done}.0%", line)
                self.assertNotIn("\x1b", line)

    def test_color_does_not_change_layout_or_signal_completion_early(self):
        for width in (36, 52, 72, 80, 120):
            for done in (64, 100):
                with self.subTest(width=width, done=done):
                    with patch.object(terminal, "_USE_COLOR", False):
                        plain = terminal.progress_line(done, 100, 512, 8, segments=False, columns=width)
                    with patch.object(terminal, "_USE_COLOR", True):
                        colored = terminal.progress_line(done, 100, 512, 8, segments=False, columns=width)
                    self.assertEqual(re.sub(r"\033\[\d+m", "", colored), plain)
                    self.assertEqual(terminal.cells(colored), terminal.cells(plain))
                    self.assertLess(terminal.cells(colored), width)
                    self.assertIn("\x1b[1m", colored)
                    self.assertEqual("\x1b[32m" in colored, done == 100)
                    if width >= 80 and done == 100:
                        self.assertIn("\x1b[32m" + "█" * 20, colored)
                    if width >= 52 and done < 100:
                        self.assertIn("\x1b[36m█", colored)
                        self.assertIn("\x1b[90m░", colored)
                    self.assertIn(f"{done}.0%\x1b[0m  ", colored)

    def test_unknown_size_has_no_percent_or_eta(self):
        with redirect_stdout(TTY()) as log, patch.object(terminal.time, "monotonic", side_effect=(1, 3, 4)):
            progress = terminal.ByteProgress("direct", None)
            progress.advance(1024)
            progress.finish()
        self.assertIn("1.0KiB", log.getvalue())
        self.assertNotIn("ETA", log.getvalue())
        self.assertNotIn("%", log.getvalue())

    def test_resumed_bytes_do_not_inflate_rate_or_force_completion(self):
        with redirect_stdout(TTY()) as log, patch.object(terminal.time, "monotonic", return_value=10) as now:
            progress = terminal.ByteProgress("direct", 1024**2)
            progress.advance(1024**2 - 1025, reused=True)
            now.return_value = 11
            progress.advance(1024)
            progress.finish()
        self.assertIn("1.0KiB/s", log.getvalue())
        self.assertNotIn("100.0%", log.getvalue())

    def test_warning_stays_readable_and_updates_are_throttled(self):
        with redirect_stdout(TTY()) as log, patch.object(terminal.time, "monotonic", return_value=1) as now:
            progress = terminal.TrackProgress("main", 4)
            now.return_value = 2
            progress.tick(0)
            progress.tick(60)
            terminal.warn("保留这条告警")
            now.return_value = 3
            progress.tick(60)
            progress.tick(60)
            progress.finish()
        text = log.getvalue()
        self.assertIn("保留这条告警\n", text)
        self.assertIn("25.0%", text)
        self.assertNotIn("50.0%", text)
        self.assertIn("75.0%", text)
        self.assertEqual(text.count("100.0%"), 1)
        self.assertTrue(text.endswith("\n"))

    def test_redirect_and_quiet_never_draw(self):
        for output, quiet in ((StringIO(), False), (TTY(), True)):
            with redirect_stdout(output):
                progress = terminal.ByteProgress("direct", 100, quiet=quiet)
                progress.advance(42)
                progress.finish()
            self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
