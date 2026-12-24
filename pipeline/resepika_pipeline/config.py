from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .models import normalize_model_id


DEFAULT_AI_BASE_URL = "https://opencode.ai/inference/go/v1"
DEFAULT_AI_MODEL = "deepseek-v4.1-flash"
DEFAULT_PUBLIC_MEDIA_URL = "https://storage.resepika.com"
DEFAULT_IG_PROFILE = "khairulaming"
DEFAULT_GITHUB_REPOSITORY = "afrieirham/resepika"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_VIDEO_FRAME_COUNT = 6
DEFAULT_VIDEO_FRAME_MAX_WIDTH = 768
DEFAULT_VIDEO_MAX_BYTES = 150 * 1024 * 1024
DEFAULT_VIDEO_DOWNLOAD_TIMEOUT_SECONDS = 30.0
DEFAULT_VIDEO_FFMPEG_TIMEOUT_SECONDS = 30.0
MAX_VIDEO_FRAME_COUNT = 8


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def normalize_public_media_url(value: str) -> str:
    """Normalize PUBLIC_MEDIA_URL to an absolute https base URL without a trailing slash.

    A bare host (e.g. ``storage.resepika.com``) defaults to https://. Explicit
    non-https schemes, credentials, query strings and fragments are rejected so
    uploaded media URLs are always absolute and safe to concatenate.
    """
    raw = (value or "").strip()
    if not raw:
        raise ConfigError("PUBLIC_MEDIA_URL must not be empty")
    if any(char.isspace() for char in raw):
        raise ConfigError(
            f"PUBLIC_MEDIA_URL must not contain whitespace, got {value!r}"
        )
    if raw.startswith("//"):
        raw = f"https:{raw}"
    elif "://" not in raw:
        prefix, separator, rest = raw.partition(":")
        looks_like_scheme_without_slashes = (
            bool(separator)
            and bool(prefix)
            and "." not in prefix
            and prefix.lower() != "localhost"
            and not rest.split("/", 1)[0].isdigit()
        )
        if looks_like_scheme_without_slashes:
            raise ConfigError(
                "PUBLIC_MEDIA_URL must include :// after the scheme or be a "
                f"bare host, got {value!r}"
            )
        raw = f"https://{raw}"

    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ConfigError(f"PUBLIC_MEDIA_URL is not a valid URL: {value!r}") from exc

    if parsed.scheme.lower() != "https":
        raise ConfigError(
            "PUBLIC_MEDIA_URL must be an https:// URL or a bare host, "
            f"got {value!r}"
        )
    if not hostname:
        raise ConfigError(
            f"PUBLIC_MEDIA_URL must include a host, got {value!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(
            f"PUBLIC_MEDIA_URL must not include credentials, got {value!r}"
        )
    if parsed.query or parsed.fragment:
        raise ConfigError(
            f"PUBLIC_MEDIA_URL must not include a query or fragment, got {value!r}"
        )
    return f"https://{parsed.netloc}{parsed.path.rstrip('/')}"


def _clean(env: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    value = env.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _clean(env, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _optional_int(env: Mapping[str, str], name: str) -> int | None:
    raw = _clean(env, name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _clean(env, name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _path(value: str | None, base: Path, default: Path) -> Path:
    if value is None:
        return default
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


@dataclass(frozen=True)
class Settings:
    repo_root: Path
    data_file: Path
    categories_file: Path
    state_dir: Path

    ig_profile: str
    ig_session_file: Path
    ig_max_posts: int | None

    ai_base_url: str
    ai_api_key: str | None
    ai_model: str
    ai_timeout_seconds: float
    ai_max_attempts: int
    ai_backoff_base: float
    ai_min_confidence: float

    media_endpoint_url: str | None
    media_access_key_id: str | None
    media_secret_access_key: str | None
    media_bucket: str
    media_region: str
    public_media_url: str
    thumbnail_max_size: int
    thumbnail_jpeg_quality: int
    video_frame_count: int
    video_frame_max_width: int
    video_max_bytes: int
    video_download_timeout_seconds: float
    video_ffmpeg_timeout_seconds: float

    github_token: str | None
    github_repository: str
    github_api_url: str
    github_base_branch: str
    github_review_branch_prefix: str
    github_max_attempts: int
    github_backoff_base: float

    enrich_limit: int

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> "Settings":
        env = os.environ if env is None else env

        if repo_root is None:
            env_root = _clean(env, "RESEPIKA_REPO_ROOT")
            if env_root:
                repo_root = Path(env_root).expanduser().resolve()
            else:
                repo_root = Path(__file__).resolve().parents[2]

        repo_root = Path(repo_root).resolve()
        state_dir = _path(
            _clean(env, "STATE_DIR"),
            repo_root,
            repo_root / ".pipeline-state",
        )

        settings = cls(
            repo_root=repo_root,
            data_file=_path(
                _clean(env, "RESEPIKA_DATA_FILE"),
                repo_root,
                repo_root / "data" / "recipes.json",
            ),
            categories_file=_path(
                _clean(env, "RESEPIKA_CATEGORIES_FILE"),
                repo_root,
                repo_root / "data" / "categories.json",
            ),
            state_dir=state_dir,
            ig_profile=_clean(env, "IG_PROFILE", DEFAULT_IG_PROFILE) or DEFAULT_IG_PROFILE,
            ig_session_file=_path(
                _clean(env, "IG_SESSION_FILE"),
                repo_root,
                state_dir / "instagram-session",
            ),
            ig_max_posts=_optional_int(env, "IG_MAX_POSTS"),
            ai_base_url=_clean(env, "AI_BASE_URL", DEFAULT_AI_BASE_URL) or DEFAULT_AI_BASE_URL,
            ai_api_key=_clean(env, "AI_API_KEY"),
            ai_model=normalize_model_id(
                _clean(env, "AI_MODEL", DEFAULT_AI_MODEL) or DEFAULT_AI_MODEL
            ),
            ai_timeout_seconds=_float(env, "AI_TIMEOUT_SECONDS", 60.0),
            ai_max_attempts=_int(env, "AI_MAX_ATTEMPTS", 3),
            ai_backoff_base=_float(env, "AI_BACKOFF_BASE_SECONDS", 1.0),
            ai_min_confidence=_float(env, "AI_MIN_RECIPE_CONFIDENCE", 0.5),
            media_endpoint_url=_clean(env, "R2_ENDPOINT_URL")
            or _clean(env, "S3_ENDPOINT_URL"),
            media_access_key_id=_clean(env, "R2_ACCESS_KEY_ID")
            or _clean(env, "S3_ACCESS_KEY_ID"),
            media_secret_access_key=_clean(env, "R2_SECRET_ACCESS_KEY")
            or _clean(env, "S3_SECRET_ACCESS_KEY"),
            media_bucket=_clean(env, "R2_BUCKET")
            or _clean(env, "S3_BUCKET")
            or "resepika-media",
            media_region=_clean(env, "R2_REGION")
            or _clean(env, "S3_REGION")
            or "auto",
            public_media_url=normalize_public_media_url(
                _clean(env, "PUBLIC_MEDIA_URL", DEFAULT_PUBLIC_MEDIA_URL)
                or DEFAULT_PUBLIC_MEDIA_URL
            ),
            thumbnail_max_size=_int(env, "THUMBNAIL_MAX_SIZE", 1080),
            thumbnail_jpeg_quality=_int(env, "THUMBNAIL_JPEG_QUALITY", 82),
            video_frame_count=_int(
                env, "VIDEO_FRAME_COUNT", DEFAULT_VIDEO_FRAME_COUNT
            ),
            video_frame_max_width=_int(
                env, "VIDEO_FRAME_MAX_WIDTH", DEFAULT_VIDEO_FRAME_MAX_WIDTH
            ),
            video_max_bytes=_int(env, "VIDEO_MAX_BYTES", DEFAULT_VIDEO_MAX_BYTES),
            video_download_timeout_seconds=_float(
                env,
                "VIDEO_DOWNLOAD_TIMEOUT_SECONDS",
                DEFAULT_VIDEO_DOWNLOAD_TIMEOUT_SECONDS,
            ),
            video_ffmpeg_timeout_seconds=_float(
                env,
                "VIDEO_FFMPEG_TIMEOUT_SECONDS",
                DEFAULT_VIDEO_FFMPEG_TIMEOUT_SECONDS,
            ),
            github_token=_clean(env, "GITHUB_TOKEN"),
            github_repository=_clean(
                env, "GITHUB_REPOSITORY", DEFAULT_GITHUB_REPOSITORY
            )
            or DEFAULT_GITHUB_REPOSITORY,
            github_api_url=_clean(env, "GITHUB_API_URL", DEFAULT_GITHUB_API_URL)
            or DEFAULT_GITHUB_API_URL,
            github_base_branch=_clean(env, "GITHUB_BASE_BRANCH", "main") or "main",
            github_review_branch_prefix=_clean(
                env, "GITHUB_REVIEW_BRANCH_PREFIX", "pipeline"
            )
            or "pipeline",
            github_max_attempts=_int(env, "GITHUB_MAX_ATTEMPTS", 3),
            github_backoff_base=_float(env, "GITHUB_BACKOFF_BASE_SECONDS", 0.5),
            enrich_limit=_int(env, "ENRICH_LIMIT", 25),
        )
        settings.validate_ranges()
        return settings

    def validate_ranges(self) -> None:
        if self.ig_max_posts is not None and self.ig_max_posts < 0:
            raise ConfigError(
                f"IG_MAX_POSTS must be >= 0 (0/unset = no cap), got {self.ig_max_posts!r}"
            )
        checks = [
            (
                "AI_TIMEOUT_SECONDS",
                self.ai_timeout_seconds,
                self.ai_timeout_seconds > 0,
                "> 0",
            ),
            (
                "AI_MAX_ATTEMPTS",
                self.ai_max_attempts,
                self.ai_max_attempts >= 1,
                ">= 1",
            ),
            (
                "AI_BACKOFF_BASE_SECONDS",
                self.ai_backoff_base,
                self.ai_backoff_base >= 0,
                ">= 0",
            ),
            (
                "AI_MIN_RECIPE_CONFIDENCE",
                self.ai_min_confidence,
                0 <= self.ai_min_confidence <= 1,
                "between 0 and 1",
            ),
            (
                "THUMBNAIL_MAX_SIZE",
                self.thumbnail_max_size,
                self.thumbnail_max_size >= 1,
                ">= 1",
            ),
            (
                "THUMBNAIL_JPEG_QUALITY",
                self.thumbnail_jpeg_quality,
                1 <= self.thumbnail_jpeg_quality <= 95,
                "between 1 and 95",
            ),
            (
                "VIDEO_FRAME_COUNT",
                self.video_frame_count,
                1 <= self.video_frame_count <= MAX_VIDEO_FRAME_COUNT,
                f"between 1 and {MAX_VIDEO_FRAME_COUNT}",
            ),
            (
                "VIDEO_FRAME_MAX_WIDTH",
                self.video_frame_max_width,
                1 <= self.video_frame_max_width <= 4096,
                "between 1 and 4096",
            ),
            (
                "VIDEO_MAX_BYTES",
                self.video_max_bytes,
                self.video_max_bytes >= 1,
                ">= 1",
            ),
            (
                "VIDEO_DOWNLOAD_TIMEOUT_SECONDS",
                self.video_download_timeout_seconds,
                math.isfinite(self.video_download_timeout_seconds)
                and self.video_download_timeout_seconds > 0,
                "a finite number > 0",
            ),
            (
                "VIDEO_FFMPEG_TIMEOUT_SECONDS",
                self.video_ffmpeg_timeout_seconds,
                math.isfinite(self.video_ffmpeg_timeout_seconds)
                and self.video_ffmpeg_timeout_seconds > 0,
                "a finite number > 0",
            ),
            (
                "GITHUB_MAX_ATTEMPTS",
                self.github_max_attempts,
                self.github_max_attempts >= 1,
                ">= 1",
            ),
            (
                "GITHUB_BACKOFF_BASE_SECONDS",
                self.github_backoff_base,
                self.github_backoff_base >= 0,
                ">= 0",
            ),
            ("ENRICH_LIMIT", self.enrich_limit, self.enrich_limit >= 0, ">= 0"),
        ]
        for name, value, valid, expectation in checks:
            if not valid:
                raise ConfigError(
                    f"{name} must be {expectation}, got {value!r}"
                )

    def require_live_config(
        self,
        *,
        need_ai: bool = True,
        need_media: bool = True,
        need_github: bool = True,
    ) -> None:
        missing: list[str] = []
        if need_ai and not self.ai_api_key:
            missing.append("AI_API_KEY")
        if need_media:
            if not self.media_endpoint_url:
                missing.append("R2_ENDPOINT_URL (or S3_ENDPOINT_URL)")
            if not self.media_access_key_id:
                missing.append("R2_ACCESS_KEY_ID (or S3_ACCESS_KEY_ID)")
            if not self.media_secret_access_key:
                missing.append("R2_SECRET_ACCESS_KEY (or S3_SECRET_ACCESS_KEY)")
            if not self.media_bucket:
                missing.append("R2_BUCKET (or S3_BUCKET)")
        if need_github:
            if not self.github_token:
                missing.append("GITHUB_TOKEN")
            if not self.github_repository:
                missing.append("GITHUB_REPOSITORY")
        if missing:
            raise ConfigError(
                "Missing required environment variables for live run: "
                + ", ".join(missing)
            )
