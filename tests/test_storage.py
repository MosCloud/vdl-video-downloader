"""空间不足、目录冲突和断点保护。限制查询结果，不实际占满磁盘。"""

from contextlib import redirect_stdout
import errno
from io import BytesIO, StringIO
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vdl
from vdl_core import engine, storage, task


def free_bytes(size):
    return patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(free=size))


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.output = self.folder / "video.ts"
        self.url = "https://example.invalid/video"
        self.args = vdl.build_parser().parse_args(["-o", str(self.output), "--no-verify", self.url])
        self.client = Mock()
        self.client.get_response.return_value = vdl.FetchResponse(b"data", 200, {}, self.url)
        self.track = vdl.TrackJob("muxed", [vdl.Segment(0, self.url)], duration=8, label="main")
        self.plan = vdl.DownloadPlan("hls", [self.track], 8, self.url, output_path=str(self.output))
        self.request = vdl.DownloadRequest(self.url)
        self.log = StringIO()

    def download(self):
        with redirect_stdout(self.log):
            return vdl.download_native(self.plan, self.request, self.args, None, None,
                                       self.client, "native")

    def direct(self, total, etag='"v1"'):
        self.plan.kind = "direct"
        self.plan.direct_source = vdl.DirectSource(total, True, etag)

    def test_missing_directory_is_only_inspected_and_space_can_be_unknown(self):
        nested = self.folder / "one" / "two"
        self.track.segments[0].byterange = (0, 4)
        self.client.get_response.return_value = vdl.FetchResponse(
            b"data", 206, {"Content-Range": "bytes 0-3/4"}, self.url
        )
        with patch.object(storage.shutil, "disk_usage", side_effect=OSError):
            self.assertIsNone(storage.directory_space(str(nested)).free)
            self.assertEqual(self.download().exit_code, 0)
        self.assertFalse(nested.exists())
        self.assertEqual(self.output.read_bytes(), b"data")

    def test_invalid_output_or_workdir_stops_before_transfer(self):
        occupied = self.folder / "occupied"
        occupied.write_bytes(b"keep")
        self.args.workdir = str(occupied)
        with self.assertRaisesRegex(vdl.OutputError, "不可写"):
            self.download()
        self.args.workdir = None
        with patch.object(storage.os, "access", return_value=False):
            with self.assertRaisesRegex(vdl.OutputError, "不可写"):
                self.download()
        self.client.get_response.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [occupied])
        self.assertEqual(occupied.read_bytes(), b"keep")

    def test_direct_does_not_count_previous_output_or_unrelated_parts(self):
        self.direct(10)
        self.output.write_bytes(b"previous")
        parts = Path(str(self.output) + ".parts")
        parts.mkdir()
        legacy = parts / "media.part"
        legacy.write_bytes(b"unrelated")
        with free_bytes(9), self.assertRaisesRegex(vdl.OutputError, "空间不足"):
            self.download()
        self.client.open_stream.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertEqual(legacy.read_bytes(), b"unrelated")
        self.assertEqual(set(self.folder.iterdir()), {self.output, parts})

    def test_direct_resume_requires_only_remaining_bytes(self):
        self.direct(10)
        source = self.plan.direct_source
        workdir = vdl.get_workdir(str(self.output), self.plan, self.args, source)
        Path(workdir, "media.part").write_bytes(b"01234567")
        response = BytesIO(b"89")
        response.status = 206
        response.headers = {"Content-Range": "bytes 8-9/10", "ETag": source.etag}
        self.client.open_stream.return_value = response
        with free_bytes(2):
            self.assertEqual(self.download().exit_code, 0)
        self.assertEqual(self.client.open_stream.call_args.args[1]["Range"], "bytes=8-")
        self.assertEqual(self.output.read_bytes(), b"0123456789")

    def test_app_fast_direct_does_not_keep_small_reads_for_entire_file(self):
        data = bytes(range(256)) * 8192
        self.direct(len(data))
        response = BytesIO(data)
        response.status = 200
        response.headers = {"Content-Length": str(len(data)), "ETag": self.plan.direct_source.etag}
        response.read = Mock(wraps=response.read)
        self.client.open_stream.return_value = response
        progress = []
        self.request.on_progress = progress.append
        self.assertEqual(self.download().exit_code, 0)
        self.assertEqual(self.output.read_bytes(), data)
        self.assertEqual(progress[-1].received, len(data))
        # 浏览器每次读取都需要一次进程往返。2 MiB 只需 4 次小块、7 次大块及 EOF。
        self.assertLessEqual(response.read.call_count, 12)

    def test_direct_late_content_length_stops_before_read(self):
        self.direct(None, etag=None)
        response = BytesIO(b"data")
        response.read = Mock()
        response.status = 200
        response.headers = {"Content-Length": "4"}
        self.client.open_stream.return_value = response
        with free_bytes(3), self.assertRaisesRegex(vdl.OutputError, "空间不足"):
            self.download()
        response.read.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_parallel_direct_includes_merged_copy(self):
        total = 8 * 1024 * 1024
        self.direct(total)
        with free_bytes(2 * total - 1), self.assertRaisesRegex(vdl.OutputError, "空间不足"):
            self.download()
        self.client.open_stream.assert_not_called()
        self.assertFalse(list(self.folder.iterdir()))

    def test_preview_tracks_duration_and_selected_audio(self):
        self.assertEqual(vdl.preview_size(self.plan), "未知")
        self.plan.selected_video = vdl.Variant(self.url, bandwidth=800)
        self.assertEqual(vdl.preview_size(self.plan), "约 800B")
        self.track.segments[0].byterange = (10, 40)
        self.track.init_url, self.track.init_byterange = self.url, (0, 10)
        self.assertEqual(vdl.preview_size(self.plan), "50B")
        video = vdl.DashTrack("video", "v", 800, "avc", duration=8)
        audio = vdl.DashTrack("audio", "a", 80, "aac", duration=4)
        discovery = vdl.DiscoveredMedia("dash", self.url, dash_tracks=(video, audio))
        with redirect_stdout(self.log):
            plan = vdl.plan_media(self.client, discovery, "best")
        self.assertEqual(vdl.preview_size(plan), "约 840B")
        self.assertFalse(self.client.mock_calls)

    def test_estimate_warns_without_rejecting(self):
        self.plan.selected_video = vdl.Variant(self.url, bandwidth=800)
        with free_bytes(100):
            self.assertEqual(self.download().exit_code, 0)
        self.assertIn("空间可能不足", self.log.getvalue())
        self.client.get_response.assert_called_once()
        self.assertEqual(self.output.read_bytes(), b"data")

    def test_known_ranges_charge_each_volume_separately(self):
        self.track.segments[0].byterange = (0, 100)
        self.args.workdir = str(self.folder / "scratch")
        for destination, parts, problem in (
            (storage.Space(1, 199), storage.Space(1, 199), "下载与合并"),
            (storage.Space(1, 100), storage.Space(2, 99), "分片目录"),
            (storage.Space(1, 99), storage.Space(2, 100), "合并目录"),
        ):
            with self.subTest(problem=problem), patch.object(
                storage, "directory_space", side_effect=[destination, parts]
            ), self.assertRaisesRegex(vdl.OutputError, problem):
                self.download()
        self.client.get_response.assert_not_called()
        self.assertFalse(list(self.folder.iterdir()))

    def test_unknown_size_rechecked_before_merge_preserves_parts(self):
        self.output.write_bytes(b"previous")
        with free_bytes(3), self.assertRaisesRegex(vdl.OutputError, "合并目录空间不足"):
            self.download()
        part = Path(str(self.output) + ".parts", "main", "seg_000000.ts")
        self.assertEqual(part.read_bytes(), b"data")
        self.assertEqual(self.output.read_bytes(), b"previous")

    def test_write_failure_cannot_be_published_as_partial(self):
        self.args.allow_partial = True
        self.args.concurrency = 1
        self.track.segments.append(vdl.Segment(1, self.url))
        self.output.write_bytes(b"previous")
        write = engine._write_atomic

        def write_first(path, data):
            if "seg_000001" in path:
                raise OSError(errno.ENOSPC, "No space left on device")
            write(path, data)

        with patch.object(engine, "_write_atomic", side_effect=write_first):
            with self.assertRaisesRegex(vdl.OutputError, "释放空间"):
                self.download()
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertFalse(self.output.with_name("video.partial.ts").exists())
        self.assertEqual(Path(str(self.output) + ".parts", "main", "seg_000000.ts").read_bytes(), b"data")

    def test_yt_dlp_known_size_stops_after_metadata(self):
        self.request.reviewer = vdl.TerminalReviewer()
        metadata = {"url": self.url, "format_id": "video", "filesize": 100}
        with patch.object(task, "run_ytdlp", return_value=metadata) as run, free_bytes(99), \
                patch("builtins.input", return_value=""), redirect_stdout(self.log), \
                self.assertRaisesRegex(vdl.OutputError, "空间不足"):
            vdl.process_ytdlp(self.url, self.args, None, None, self.request)
        run.assert_called_once()
        self.assertTrue(run.call_args.kwargs["metadata_only"])
        self.assertFalse(list(self.folder.iterdir()))

    def test_yt_dlp_estimate_includes_audio_and_is_advisory(self):
        self.request.reviewer = vdl.TerminalReviewer()
        metadata = {"formats": [
            {"format_id": "v", "url": self.url, "acodec": "none", "filesize": 90},
            {"format_id": "a", "url": self.url, "vcodec": "none", "acodec": "aac", "filesize_approx": 10},
        ]}

        def download(url, workdir, *args, **kwargs):
            if kwargs.get("metadata_only"):
                return metadata
            candidate = Path(workdir, "result.ts")
            candidate.write_bytes(b"data")
            return str(candidate)

        with patch.object(task, "run_ytdlp", side_effect=download), free_bytes(99), \
                patch("builtins.input", return_value=""), redirect_stdout(self.log):
            result = vdl.process_ytdlp(self.url, self.args, None, None, self.request)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("大小 约 100B", self.log.getvalue())
        self.assertIn("空间可能不足", self.log.getvalue())
        self.assertEqual(self.output.read_bytes(), b"data")

    def test_ffmpeg_disk_full_does_not_retry_other_flags(self):
        with patch.object(engine, "run_cmd", return_value=(1, "", "No space left on device")) as run:
            with self.assertRaisesRegex(vdl.OutputError, "释放空间"):
                vdl.remux("ffmpeg", ["input.ts"], str(self.output))
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
