from __future__ import annotations

import http.client
import logging
import math
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Protocol

from .config import MAX_VIDEO_FRAME_COUNT
from .http_utils import BROWSER_USER_AGENT, iter_bounded


JPEG_MAGIC = b"\xff\xd8"
MAX_FRAME_BYTES = 2 * 1024 * 1024
MIN_FRAME_INTERVAL_SECONDS = 0.5
FRAME_START_RATIO = 0.1
FRAME_END_RATIO = 0.9
# ffmpeg mjpeg qscale runs 2 (best) to 31 (worst); 5 is roughly JPEG ~80.
_FFMPEG_JPEG_QSCALE = 5
_DOWNLOAD_CHUNK_SIZE = 64 * 1024
_STDERR_SNIPPET = 200


class VideoFramesError(RuntimeError):
    """Base error for video-frame extraction failures."""


class VideoFramesUnavailableError(VideoFramesError):
    """The video is missing, too short, too large, or unreadable.

    Callers should log a warning and fall back to caption-only triage.
    """


class VideoFramesTransientError(VideoFramesError):
    """The video could not be downloaded due to a transient failure.

    Callers should keep the post retryable (same semantics as other transient
    pipeline errors) instead of marking it rejected or caching a fallback.
    """


class _ToolMissingError(VideoFramesUnavailableError):
    """ffmpeg/ffprobe binary is not available on PATH."""


class FrameExtractor(Protocol):
    def extract(
        self,
        *,
        video_url: str | None = None,
        video_path: str | Path | None = None,
    ) -> list[bytes]: ...


def frame_timestamps(duration_seconds: float, frame_count: int) -> list[float]:
    """Return evenly spaced timestamps between 10% and 90% of the duration.

    Very short clips get fewer frames (minimum spacing 0.5s), and the count is
    capped at ``MAX_VIDEO_FRAME_COUNT`` to bound vision tokens/cost.
    """
    if frame_count < 1:
        raise ValueError("frame_count must be >= 1")
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        raise VideoFramesUnavailableError(
            f"video has invalid duration: {duration_seconds!r}"
        )

    requested = min(int(frame_count), MAX_VIDEO_FRAME_COUNT)
    span = FRAME_END_RATIO - FRAME_START_RATIO
    max_by_spacing = (
        int((span * duration_seconds) / MIN_FRAME_INTERVAL_SECONDS) + 1
    )
    count = min(requested, max(1, max_by_spacing))
    if count == 1:
        return [round(duration_seconds * 0.5, 3)]

    start = FRAME_START_RATIO * duration_seconds
    end = FRAME_END_RATIO * duration_seconds
    step = (end - start) / (count - 1)
    return [round(start + index * step, 3) for index in range(count)]


def _snippet(value: Any) -> str:
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value or "")
    text = " ".join(text.split())
    return text[:_STDERR_SNIPPET]


def _run_command(
    command: list[str],
    *,
    timeout_seconds: float,
    runner: Callable[..., Any],
    tool: str,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return runner(
            command,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError as exc:
        raise _ToolMissingError(
            f"{tool} is not installed or not on PATH"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise VideoFramesUnavailableError(
            f"{tool} timed out after {timeout_seconds:g}s"
        ) from exc
    except OSError as exc:
        raise VideoFramesUnavailableError(f"{tool} failed to start: {exc}") from exc


def probe_duration(
    video_path: Path,
    *,
    timeout_seconds: float,
    runner: Callable[..., Any] = subprocess.run,
) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    completed = _run_command(
        command, timeout_seconds=timeout_seconds, runner=runner, tool="ffprobe"
    )
    stdout = completed.stdout
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    if completed.returncode != 0:
        detail = _snippet(completed.stderr) or f"exit {completed.returncode}"
        raise VideoFramesUnavailableError(f"ffprobe could not read video: {detail}")

    first_line = next(
        (line.strip() for line in str(stdout).splitlines() if line.strip()), ""
    )
    try:
        duration = float(first_line)
    except ValueError as exc:
        raise VideoFramesUnavailableError(
            f"ffprobe returned an invalid duration: {first_line!r}"
        ) from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VideoFramesUnavailableError(
            f"ffprobe returned an invalid duration: {first_line!r}"
        )
    return duration


def build_ffmpeg_frame_command(
    video_path: Path, timestamp: float, max_width: int
) -> list[str]:
    scale_filter = f"scale='min({int(max_width)},iw)':-2"
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{timestamp:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        scale_filter,
        "-q:v",
        str(_FFMPEG_JPEG_QSCALE),
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]


def extract_frames_from_file(
    video_path: Path,
    *,
    frame_count: int,
    max_width: int,
    timeout_seconds: float,
    runner: Callable[..., Any] = subprocess.run,
    logger: logging.Logger | None = None,
) -> list[bytes]:
    """Extract bounded, scaled JPEG frames from a local video file.

    Raises ``VideoFramesUnavailableError`` when the file is unreadable or no
    usable frames can be extracted; per-frame failures are skipped so partial
    extraction still works.
    """
    log = logger or logging.getLogger("resepika_pipeline.video_frames")
    deadline = time.monotonic() + timeout_seconds
    probe_remaining = deadline - time.monotonic()
    if probe_remaining <= 0:
        raise VideoFramesUnavailableError(
            f"video frame extraction timed out after {timeout_seconds:g}s"
        )
    duration = probe_duration(
        video_path, timeout_seconds=probe_remaining, runner=runner
    )
    timestamps = frame_timestamps(duration, frame_count)

    frames: list[bytes] = []
    for timestamp in timestamps:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.warning(
                "Video frame extraction budget exceeded for %s; stopping early",
                video_path,
            )
            break
        command = build_ffmpeg_frame_command(video_path, timestamp, max_width)
        try:
            completed = _run_command(
                command,
                timeout_seconds=remaining,
                runner=runner,
                tool="ffmpeg",
            )
        except _ToolMissingError:
            raise
        except VideoFramesUnavailableError as exc:
            # Timeout/start failure: skip this frame but keep any others.
            log.warning(
                "Skipping video frame at %.3fs for %s: %s",
                timestamp,
                video_path,
                exc,
            )
            continue

        data = completed.stdout if isinstance(completed.stdout, bytes) else b""
        if completed.returncode != 0:
            log.warning(
                "ffmpeg failed for frame at %.3fs of %s: %s",
                timestamp,
                video_path,
                _snippet(completed.stderr) or f"exit {completed.returncode}",
            )
            continue
        if not data.startswith(JPEG_MAGIC):
            log.warning(
                "ffmpeg frame at %.3fs of %s was not a JPEG; skipping",
                timestamp,
                video_path,
            )
            continue
        if len(data) > MAX_FRAME_BYTES:
            log.warning(
                "ffmpeg frame at %.3fs of %s exceeded %d bytes; skipping",
                timestamp,
                video_path,
                MAX_FRAME_BYTES,
            )
            continue
        frames.append(data)

    if not frames:
        raise VideoFramesUnavailableError(
            f"no usable frames could be extracted from {video_path}"
        )
    return frames


def _redact_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def download_video(
    url: str,
    destination: Path,
    *,
    max_bytes: int,
    timeout_seconds: float,
    opener: Callable[..., Any] = urllib.request.urlopen,
    logger: logging.Logger | None = None,
) -> None:
    """Stream a video URL to ``destination`` with a hard size/timeout bound."""
    log = logger or logging.getLogger("resepika_pipeline.video_frames")
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise VideoFramesUnavailableError(f"invalid video URL: {url!r}") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise VideoFramesUnavailableError(
            f"refusing non-http(s) video URL: {url!r}"
        )

    destination = Path(destination)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.5",
        },
    )
    deadline = time.monotonic() + timeout_seconds
    try:
        with opener(request, timeout=timeout_seconds) as response:
            headers = getattr(response, "headers", None)
            content_type = ""
            content_length_raw = None
            if headers is not None:
                content_type = (
                    (headers.get("Content-Type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                content_length_raw = headers.get("Content-Length")
            if content_type and (
                content_type.startswith("text/")
                or content_type.startswith("image/")
                or "json" in content_type
            ):
                raise VideoFramesUnavailableError(
                    f"video response has non-video Content-Type {content_type!r}"
                )
            if content_length_raw is not None:
                try:
                    content_length = int(content_length_raw)
                except (TypeError, ValueError):
                    content_length = None
                if content_length is not None and content_length > max_bytes:
                    raise VideoFramesUnavailableError(
                        f"video Content-Length {content_length} exceeds cap {max_bytes}"
                    )

            total = 0
            with destination.open("wb") as handle:
                try:
                    for chunk in iter_bounded(
                        response, max_bytes, _DOWNLOAD_CHUNK_SIZE
                    ):
                        if time.monotonic() > deadline:
                            raise VideoFramesTransientError(
                                f"exceeded timeout of {timeout_seconds:g}s"
                            )
                        total += len(chunk)
                        handle.write(chunk)
                except ValueError as exc:
                    raise VideoFramesUnavailableError(str(exc)) from exc
            if total == 0:
                raise VideoFramesUnavailableError("video download was empty")
    except VideoFramesError:
        destination.unlink(missing_ok=True)
        raise
    except urllib.error.HTTPError as exc:
        destination.unlink(missing_ok=True)
        if exc.code in {404, 410}:
            log.warning("Video unavailable at %s (HTTP %s)", _redact_url(url), exc.code)
            raise VideoFramesUnavailableError(
                f"video download returned HTTP {exc.code}"
            ) from exc
        raise VideoFramesTransientError(f"HTTP {exc.code}") from exc
    except ValueError as exc:
        destination.unlink(missing_ok=True)
        raise VideoFramesUnavailableError(
            f"invalid video response: {exc}"
        ) from exc
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
    ) as exc:
        destination.unlink(missing_ok=True)
        raise VideoFramesTransientError(str(exc)) from exc


class VideoFrameExtractor:
    """Downloads a video into a temporary directory and extracts JPEG frames.

    Temporary files are always removed immediately after extraction. Videos are
    never persisted to R2 or the repository.
    """

    def __init__(
        self,
        *,
        frame_count: int,
        max_width: int,
        max_video_bytes: int,
        download_timeout_seconds: float,
        ffmpeg_timeout_seconds: float,
        logger: logging.Logger | None = None,
        opener: Callable[..., Any] = urllib.request.urlopen,
        runner: Callable[..., Any] = subprocess.run,
        temp_dir_factory: Callable[..., Any] = tempfile.TemporaryDirectory,
    ) -> None:
        if frame_count < 1:
            raise ValueError("frame_count must be >= 1")
        if max_width < 1:
            raise ValueError("max_width must be >= 1")
        if max_video_bytes < 1:
            raise ValueError("max_video_bytes must be >= 1")
        for name, value in (
            ("download_timeout_seconds", download_timeout_seconds),
            ("ffmpeg_timeout_seconds", ffmpeg_timeout_seconds),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite number > 0")
        self.frame_count = frame_count
        self.max_width = max_width
        self.max_video_bytes = max_video_bytes
        self.download_timeout_seconds = download_timeout_seconds
        self.ffmpeg_timeout_seconds = ffmpeg_timeout_seconds
        self.logger = logger or logging.getLogger("resepika_pipeline.video_frames")
        self.opener = opener
        self.runner = runner
        self.temp_dir_factory = temp_dir_factory

    def extract(
        self,
        *,
        video_url: str | None = None,
        video_path: str | Path | None = None,
    ) -> list[bytes]:
        if video_path:
            path = Path(video_path)
            if not path.is_file():
                raise VideoFramesUnavailableError(
                    f"video file not found: {path}"
                )
            try:
                size = path.stat().st_size
            except OSError as exc:
                raise VideoFramesUnavailableError(
                    f"unable to stat video file {path}: {exc}"
                ) from exc
            if size > self.max_video_bytes:
                raise VideoFramesUnavailableError(
                    f"video file size {size} exceeds cap {self.max_video_bytes} bytes"
                )
            return extract_frames_from_file(
                path,
                frame_count=self.frame_count,
                max_width=self.max_width,
                timeout_seconds=self.ffmpeg_timeout_seconds,
                runner=self.runner,
                logger=self.logger,
            )

        if not video_url:
            raise VideoFramesUnavailableError("video post has no video source")

        with self.temp_dir_factory(prefix="resepika-video-") as tmp_dir:
            temp_video = Path(tmp_dir) / "video.bin"
            try:
                download_video(
                    video_url,
                    temp_video,
                    max_bytes=self.max_video_bytes,
                    timeout_seconds=self.download_timeout_seconds,
                    opener=self.opener,
                    logger=self.logger,
                )
                return extract_frames_from_file(
                    temp_video,
                    frame_count=self.frame_count,
                    max_width=self.max_width,
                    timeout_seconds=self.ffmpeg_timeout_seconds,
                    runner=self.runner,
                    logger=self.logger,
                )
            finally:
                temp_video.unlink(missing_ok=True)
