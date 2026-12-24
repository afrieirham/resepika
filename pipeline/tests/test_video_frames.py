import http.client
import io
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from resepika_pipeline.config import MAX_VIDEO_FRAME_COUNT
from resepika_pipeline.video_frames import (
    MAX_FRAME_BYTES,
    VideoFrameExtractor,
    VideoFramesTransientError,
    VideoFramesUnavailableError,
    download_video,
    extract_frames_from_file,
    frame_timestamps,
    probe_duration,
)

from _support import null_logger

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


JPEG_A = b"\xff\xd8\xff\xe0frame-a"
JPEG_B = b"\xff\xd8\xff\xe0frame-b"


class FakeCompleted:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class RecordingRunner:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((list(command), dict(kwargs)))
        if not self.responses:
            raise AssertionError(f"Unexpected runner call: {command}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(command, kwargs)
        return response


class FakeDownloadResponse:
    def __init__(
        self,
        chunks=(b"video-bytes",),
        *,
        headers=None,
        final_url="https://cdn.test/clip.mp4",
        read_error=None,
    ):
        self.chunks = list(chunks)
        self.headers = headers if headers is not None else {"Content-Type": "video/mp4"}
        self.final_url = final_url
        self.read_error = read_error
        self.read_sizes = []

    def geturl(self):
        return self.final_url

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.read_error is not None:
            raise self.read_error
        return self.chunks.pop(0) if self.chunks else b""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FrameTimestampTests(unittest.TestCase):
    def test_evenly_spaced_10_to_90_percent(self):
        self.assertEqual(frame_timestamps(10.0, 6), [1.0, 2.6, 4.2, 5.8, 7.4, 9.0])
        self.assertEqual(frame_timestamps(100.0, 2), [10.0, 90.0])

    def test_very_short_clips_get_fewer_frames(self):
        self.assertEqual(frame_timestamps(0.4, 6), [0.2])
        self.assertEqual(frame_timestamps(1.0, 6), [0.1, 0.9])
        self.assertEqual(frame_timestamps(2.0, 6), [0.2, 0.733, 1.267, 1.8])

    def test_frame_count_is_capped_and_invalid_values_rejected(self):
        self.assertEqual(len(frame_timestamps(60.0, 50)), MAX_VIDEO_FRAME_COUNT)
        with self.assertRaises(ValueError):
            frame_timestamps(10.0, 0)
        for bad in (0, -1.0, float("nan"), float("inf"), float("-inf")):
            with self.subTest(duration=bad):
                with self.assertRaises(VideoFramesUnavailableError):
                    frame_timestamps(bad, 6)


class ExtractionCommandTests(unittest.TestCase):
    def test_probe_and_extract_pass_expected_ffmpeg_arguments(self):
        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                FakeCompleted(stdout=JPEG_A),
                FakeCompleted(stdout=JPEG_B),
            ]
        )
        frames = extract_frames_from_file(
            Path("/tmp/clip.mp4"),
            frame_count=2,
            max_width=640,
            timeout_seconds=5,
            runner=runner,
            logger=null_logger(),
        )
        self.assertEqual(frames, [JPEG_A, JPEG_B])
        self.assertEqual(len(runner.calls), 3)
        probe_cmd, probe_kwargs = runner.calls[0]
        self.assertEqual(probe_cmd[0], "ffprobe")
        self.assertIn("/tmp/clip.mp4", probe_cmd)
        self.assertLessEqual(probe_kwargs["timeout"], 5)
        self.assertGreater(probe_kwargs["timeout"], 0)
        self.assertTrue(probe_kwargs["capture_output"])
        for expected_ts, (cmd, kwargs) in zip(
            ["0.200", "1.800"], runner.calls[1:], strict=True
        ):
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIn("-ss", cmd)
            self.assertEqual(cmd[cmd.index("-ss") + 1], expected_ts)
            self.assertEqual(cmd[cmd.index("-i") + 1], "/tmp/clip.mp4")
            self.assertEqual(cmd[cmd.index("-frames:v") + 1], "1")
            vf = cmd[cmd.index("-vf") + 1]
            self.assertIn("640", vf)
            self.assertIn("iw", vf)
            self.assertEqual(cmd[cmd.index("-q:v") + 1], "5")
            self.assertEqual(cmd[-1], "pipe:1")
            self.assertIn("image2pipe", cmd)
            self.assertLessEqual(kwargs["timeout"], 5)
            self.assertGreater(kwargs["timeout"], 0)

    def test_failed_frame_is_skipped_but_other_frames_kept(self):
        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                FakeCompleted(returncode=1, stderr=b"bad seek"),
                FakeCompleted(stdout=JPEG_B),
            ]
        )
        logger = null_logger("tests.video_frames.skip")
        with self.assertLogs(logger, level="WARNING") as logs:
            frames = extract_frames_from_file(
                Path("/tmp/clip.mp4"),
                frame_count=2,
                max_width=640,
                timeout_seconds=5,
                runner=runner,
                logger=logger,
            )
        self.assertEqual(frames, [JPEG_B])
        self.assertTrue(any("frame" in line.lower() for line in logs.output))

    def test_all_failed_or_unreadable_video_raises_unavailable(self):
        cases = [
            [FakeCompleted(returncode=1, stderr=b"bad")],
            [FakeCompleted(stdout=b"not a duration\n")],
            [FakeCompleted(stdout=b"0\n")],
            [FileNotFoundError("ffprobe")],
        ]
        for responses in cases:
            with self.subTest(responses=responses):
                with self.assertRaises(VideoFramesUnavailableError):
                    probe_duration(
                        Path("/tmp/clip.mp4"),
                        timeout_seconds=5,
                        runner=RecordingRunner(responses),
                    )

        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                FakeCompleted(returncode=1, stderr=b"decode error"),
                FakeCompleted(stdout=b"not jpeg"),
            ]
        )
        with self.assertRaises(VideoFramesUnavailableError):
            extract_frames_from_file(
                Path("/tmp/clip.mp4"),
                frame_count=2,
                max_width=640,
                timeout_seconds=5,
                runner=runner,
                logger=null_logger(),
            )

    def test_oversized_frame_is_skipped(self):
        big = b"\xff\xd8\xff" + b"x" * (MAX_FRAME_BYTES + 1)
        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                FakeCompleted(stdout=big),
                FakeCompleted(stdout=JPEG_A),
            ]
        )
        frames = extract_frames_from_file(
            Path("/tmp/clip.mp4"),
            frame_count=2,
            max_width=640,
            timeout_seconds=5,
            runner=runner,
            logger=null_logger(),
        )
        self.assertEqual(frames, [JPEG_A])

    def test_extraction_respects_overall_time_budget(self):
        runner = RecordingRunner([FakeCompleted(stdout=b"10.0\n")])
        with mock.patch(
            "resepika_pipeline.video_frames.time.monotonic",
            side_effect=[0.0, 0.0, 6.0],
        ):
            with self.assertRaises(VideoFramesUnavailableError):
                extract_frames_from_file(
                    Path("/tmp/clip.mp4"),
                    frame_count=6,
                    max_width=640,
                    timeout_seconds=5,
                    runner=runner,
                    logger=null_logger(),
                )
        self.assertEqual(len(runner.calls), 1)  # probe only, no ffmpeg frames

    def test_probe_timeout_or_ffmpeg_timeout_is_unavailable(self):
        runner = RecordingRunner([subprocess.TimeoutExpired(["ffprobe"], 5)])
        with self.assertRaises(VideoFramesUnavailableError):
            probe_duration(Path("/tmp/clip.mp4"), timeout_seconds=5, runner=runner)

        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                subprocess.TimeoutExpired(["ffmpeg"], 5),
                FakeCompleted(stdout=JPEG_A),
            ]
        )
        frames = extract_frames_from_file(
            Path("/tmp/clip.mp4"),
            frame_count=2,
            max_width=640,
            timeout_seconds=5,
            runner=runner,
            logger=null_logger(),
        )
        self.assertEqual(frames, [JPEG_A])


class DownloadVideoTests(unittest.TestCase):
    def test_downloads_streams_with_timeout_and_size_cap(self):
        response = FakeDownloadResponse(chunks=[b"abc", b"def", b""])
        calls = []

        def opener(request, timeout):
            calls.append((request, timeout))
            return response

        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "video.mp4"
            download_video(
                "https://cdn.test/clip.mp4",
                destination,
                max_bytes=6,
                timeout_seconds=12,
                opener=opener,
                logger=null_logger(),
            )
            self.assertEqual(destination.read_bytes(), b"abcdef")
        self.assertEqual(len(calls), 1)
        request, timeout = calls[0]
        self.assertEqual(request.full_url, "https://cdn.test/clip.mp4")
        self.assertEqual(timeout, 12)
        self.assertIn("video", request.headers.get("Accept", "").lower())
        self.assertTrue(request.headers.get("User-agent", request.headers.get("User-Agent")))

    def test_download_enforces_content_length_and_streaming_cap(self):
        for response in (
            FakeDownloadResponse(
                chunks=[b"x"],
                headers={"Content-Type": "video/mp4", "Content-Length": "100"},
            ),
            FakeDownloadResponse(
                chunks=[b"1234", b"5678"],
                headers={"Content-Type": "video/mp4"},
            ),
        ):
            with self.subTest(response=response):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = Path(tmp) / "video.mp4"
                    with self.assertRaises(VideoFramesUnavailableError):
                        download_video(
                            "https://cdn.test/clip.mp4",
                            destination,
                            max_bytes=6,
                            timeout_seconds=5,
                            opener=lambda request, timeout, response=response: response,
                            logger=null_logger(),
                        )
                    self.assertFalse(destination.exists())

    def test_download_rejects_non_http_non_video_and_empty_responses(self):
        for url in ("file:///etc/hostname", "ftp://cdn.test/v.mp4", "http://[bad"):
            with self.subTest(url=url):
                with mock.patch(
                    "urllib.request.urlopen",
                    side_effect=AssertionError("should not request invalid URL"),
                ):
                    with tempfile.TemporaryDirectory() as tmp:
                        with self.assertRaises(VideoFramesUnavailableError):
                            download_video(
                                url,
                                Path(tmp) / "v.mp4",
                                max_bytes=100,
                                timeout_seconds=5,
                                logger=null_logger(),
                            )
        cases = [
            FakeDownloadResponse(
                chunks=[b"<html>"],
                headers={"Content-Type": "text/html"},
            ),
            FakeDownloadResponse(chunks=[], headers={"Content-Type": "video/mp4"}),
            FakeDownloadResponse(
                chunks=[b"not video"],
                headers={"Content-Type": "application/json"},
            ),
        ]
        for response in cases:
            with self.subTest(response=response):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(VideoFramesUnavailableError):
                        download_video(
                            "https://cdn.test/clip.mp4",
                            Path(tmp) / "v.mp4",
                            max_bytes=100,
                            timeout_seconds=5,
                            opener=lambda request, timeout, response=response: response,
                            logger=null_logger(),
                        )

    def test_download_enforces_wall_clock_deadline_against_slow_trickle(self):
        response = FakeDownloadResponse(chunks=[b"a", b"b", b"c"])
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "video.mp4"
            with mock.patch(
                "resepika_pipeline.video_frames.time.monotonic",
                side_effect=[0.0, 31.0],
            ):
                with self.assertRaises(VideoFramesTransientError):
                    download_video(
                        "https://cdn.test/clip.mp4",
                        destination,
                        max_bytes=100,
                        timeout_seconds=30,
                        opener=lambda request, timeout: response,
                        logger=null_logger(),
                    )
            self.assertFalse(destination.exists())

    def test_404_warning_redacts_url_query_tokens(self):
        error = urllib.error.HTTPError(
            "https://cdn.test/clip.mp4?token=SECRET",
            404,
            "nope",
            {},
            io.BytesIO(b"err"),
        )
        logger = null_logger("tests.video_frames.redact")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertLogs(logger, level="WARNING") as logs:
                with self.assertRaises(VideoFramesUnavailableError):
                    download_video(
                        "https://cdn.test/clip.mp4?token=SECRET",
                        Path(tmp) / "v.mp4",
                        max_bytes=100,
                        timeout_seconds=5,
                        opener=lambda request, timeout: (_ for _ in ()).throw(error),
                        logger=logger,
                    )
        joined = "\n".join(logs.output)
        self.assertIn("https://cdn.test/clip.mp4", joined)
        self.assertNotIn("SECRET", joined)
        self.assertNotIn("token=", joined)

    def test_http_404_is_unavailable_but_5xx_and_network_errors_are_transient(self):
        for code, expected in (
            (404, VideoFramesUnavailableError),
            (410, VideoFramesUnavailableError),
            (429, VideoFramesTransientError),
            (503, VideoFramesTransientError),
            (403, VideoFramesTransientError),
        ):
            with self.subTest(code=code):
                error = urllib.error.HTTPError(
                    "https://cdn.test/clip.mp4", code, "nope", {}, io.BytesIO(b"err")
                )
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(expected):
                        download_video(
                            "https://cdn.test/clip.mp4",
                            Path(tmp) / "v.mp4",
                            max_bytes=100,
                            timeout_seconds=5,
                            opener=lambda request, timeout, error=error: (_ for _ in ()).throw(error),
                            logger=null_logger(),
                        )
        for error in (
            urllib.error.URLError("dns"),
            TimeoutError("timed out"),
            http.client.IncompleteRead(b"x"),
        ):
            with self.subTest(error=error):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(VideoFramesTransientError):
                        download_video(
                            "https://cdn.test/clip.mp4",
                            Path(tmp) / "v.mp4",
                            max_bytes=100,
                            timeout_seconds=5,
                            opener=lambda request, timeout, error=error: (_ for _ in ()).throw(error),
                            logger=null_logger(),
                        )


class VideoFrameExtractorTests(unittest.TestCase):
    def test_downloads_to_temp_dir_extracts_and_deletes_temp_dir(self):
        created = []
        real_temp_dir = tempfile.TemporaryDirectory

        def recording_temp_dir(*args, **kwargs):
            directory = real_temp_dir(*args, **kwargs)
            created.append(directory.name)
            return directory

        response = FakeDownloadResponse(chunks=[b"video-data"])
        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"10.0\n"),
                FakeCompleted(stdout=JPEG_A),
                FakeCompleted(stdout=JPEG_B),
            ]
        )
        extractor = VideoFrameExtractor(
            frame_count=2,
            max_width=640,
            max_video_bytes=1024,
            download_timeout_seconds=7,
            ffmpeg_timeout_seconds=9,
            logger=null_logger(),
            opener=lambda request, timeout: response,
            runner=runner,
            temp_dir_factory=recording_temp_dir,
        )
        frames = extractor.extract(video_url="https://cdn.test/clip.mp4")
        self.assertEqual(frames, [JPEG_A, JPEG_B])
        self.assertEqual(len(created), 1)
        self.assertFalse(Path(created[0]).exists())
        # ffmpeg ran against a temporary file, never the repo.
        video_arg = runner.calls[1][0][runner.calls[1][0].index("-i") + 1]
        self.assertIn(created[0], video_arg)

    def test_temp_dir_is_deleted_on_download_error(self):
        created = []
        real_temp_dir = tempfile.TemporaryDirectory

        def recording_temp_dir(*args, **kwargs):
            directory = real_temp_dir(*args, **kwargs)
            created.append(directory.name)
            return directory

        extractor = VideoFrameExtractor(
            frame_count=2,
            max_width=640,
            max_video_bytes=1024,
            download_timeout_seconds=7,
            ffmpeg_timeout_seconds=9,
            logger=null_logger(),
            opener=lambda request, timeout: (_ for _ in ()).throw(
                urllib.error.URLError("offline")
            ),
            runner=RecordingRunner([]),
            temp_dir_factory=recording_temp_dir,
        )
        with self.assertRaises(VideoFramesTransientError):
            extractor.extract(video_url="https://cdn.test/clip.mp4")
        self.assertEqual(len(created), 1)
        self.assertFalse(Path(created[0]).exists())

    def test_local_video_path_does_not_use_temp_or_network(self):
        runner = RecordingRunner(
            [
                FakeCompleted(stdout=b"2.0\n"),
                FakeCompleted(stdout=JPEG_A),
                FakeCompleted(stdout=JPEG_B),
            ]
        )
        extractor = VideoFrameExtractor(
            frame_count=2,
            max_width=640,
            max_video_bytes=1024,
            download_timeout_seconds=7,
            ffmpeg_timeout_seconds=9,
            logger=null_logger(),
            opener=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("local extraction must not download")
            ),
            runner=runner,
            temp_dir_factory=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("local extraction must not create temp dir")
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "local.mp4"
            video.write_bytes(b"local-video")
            frames = extractor.extract(video_path=video)
        self.assertEqual(frames, [JPEG_A, JPEG_B])

    def test_constructor_validates_timeouts_and_local_video_size_cap(self):
        for bad_timeout in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    VideoFrameExtractor(
                        frame_count=2,
                        max_width=640,
                        max_video_bytes=1024,
                        download_timeout_seconds=bad_timeout,
                        ffmpeg_timeout_seconds=5,
                    )
                with self.assertRaises(ValueError):
                    VideoFrameExtractor(
                        frame_count=2,
                        max_width=640,
                        max_video_bytes=1024,
                        download_timeout_seconds=5,
                        ffmpeg_timeout_seconds=bad_timeout,
                    )
        extractor = VideoFrameExtractor(
            frame_count=2,
            max_width=640,
            max_video_bytes=10,
            download_timeout_seconds=5,
            ffmpeg_timeout_seconds=5,
            logger=null_logger(),
            runner=RecordingRunner([]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "too-big.mp4"
            video.write_bytes(b"0123456789X")
            with self.assertRaises(VideoFramesUnavailableError):
                extractor.extract(video_path=video)

    def test_missing_local_video_or_source_is_unavailable(self):
        extractor = VideoFrameExtractor(
            frame_count=2,
            max_width=640,
            max_video_bytes=1024,
            download_timeout_seconds=7,
            ffmpeg_timeout_seconds=9,
            logger=null_logger(),
            runner=RecordingRunner([]),
        )
        with self.assertRaises(VideoFramesUnavailableError):
            extractor.extract(video_path=Path("/tmp/does-not-exist.mp4"))
        with self.assertRaises(VideoFramesUnavailableError):
            extractor.extract()


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg/ffprobe not installed",
)
class RealFfmpegIntegrationTests(unittest.TestCase):
    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_generates_and_extracts_scaled_jpeg_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=1280x720:rate=10:duration=2",
                    "-pix_fmt",
                    "yuv420p",
                    str(video),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            frames = VideoFrameExtractor(
                frame_count=3,
                max_width=320,
                max_video_bytes=10 * 1024 * 1024,
                download_timeout_seconds=5,
                ffmpeg_timeout_seconds=10,
                logger=null_logger(),
            ).extract(video_path=video)
            self.assertGreaterEqual(len(frames), 1)
            self.assertLessEqual(len(frames), 3)
            for frame in frames:
                self.assertTrue(frame.startswith(b"\xff\xd8"))
                self.assertLessEqual(len(frame), MAX_FRAME_BYTES)
                with Image.open(io.BytesIO(frame)) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertLessEqual(image.width, 320)
                    self.assertGreater(image.width, 0)

            bad = Path(tmp) / "broken.mp4"
            bad.write_bytes(b"this is not a video")
            with self.assertRaises(VideoFramesUnavailableError):
                extract_frames_from_file(
                    bad,
                    frame_count=3,
                    max_width=320,
                    timeout_seconds=5,
                    logger=null_logger(),
                )


if __name__ == "__main__":
    unittest.main()
