from __future__ import annotations

import base64
import http.client
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Protocol

from .http_utils import read_limited
from .models import require_shortcode


_VIDEO_URL_EXTENSIONS = (".mp4", ".m4v", ".mov", ".webm")
CURSOR_FRONTIER_LIMIT = 25
CURSOR_LOOKAHEAD = 5


class CoverImageUnavailableError(RuntimeError):
    """Raised when a post has no usable still/cover image (deterministic)."""


def looks_like_video_url(url: str) -> bool:
    try:
        path = urllib.parse.urlparse(url).path.lower()
    except ValueError:
        return False
    return path.endswith(_VIDEO_URL_EXTENSIONS)


# Backwards-compatible private alias for internal callers/tests.
_looks_like_video_url = looks_like_video_url


def _cover_image_url(post: Any) -> str | None:
    """Return the still/cover image URL for an image or video post.

    Instaloader's ``Post.url`` is documented as the picture/video-thumbnail
    URL (the node's ``display_url``/``display_src``), while ``video_url`` is
    the actual video file. Guard against ever treating a video file URL as the
    cover image and fall back to node thumbnail fields when needed.
    """
    try:
        url = getattr(post, "url", None)
    except Exception:
        url = None
    if isinstance(url, str) and url and not looks_like_video_url(url):
        return url

    node = getattr(post, "_node", None)
    if isinstance(node, dict):
        for key in ("display_url", "display_src", "thumbnail_src"):
            candidate = node.get(key)
            if (
                isinstance(candidate, str)
                and candidate
                and not looks_like_video_url(candidate)
            ):
                return candidate
    return None


@dataclass
class RawPost:
    shortcode: str
    caption: str
    is_video: bool = False
    date_utc: str | None = None
    image_url: str | None = None
    image_bytes: bytes | None = None
    ai_result: dict[str, Any] | None = None
    image_path: str | None = None
    video_url: str | None = None
    video_path: str | None = None


def _video_url(post: Any, is_video: bool) -> str | None:
    """Return the post's video URL for video posts, defensively."""
    if not is_video:
        return None
    try:
        url = getattr(post, "video_url", None)
    except Exception:
        return None
    if isinstance(url, str) and url.strip():
        return url.strip()
    return None


class PostSource(Protocol):
    def iter_posts(
        self, cursor: dict[str, Any] | None = None
    ) -> Iterator[RawPost]: ...
    def fetch_image(self, post: RawPost) -> bytes | None: ...


def default_fixture_path() -> Path:
    return Path(__file__).resolve().parents[1] / "fixtures" / "sample_posts.json"


def _post_date_utc(post: Any) -> str | None:
    try:
        return _format_date_utc(getattr(post, "date_utc", None))
    except Exception:
        return None


def _format_date_utc(value: Any) -> str | None:
    if value is None:
        return None
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return value
    else:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (
        parsed.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class FixtureSource:
    """Offline posts source backed by a JSON fixture file (for dry-run/tests)."""

    def __init__(self, fixture_path: Path) -> None:
        self.fixture_path = Path(fixture_path).resolve()
        raw = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw_posts = raw.get("posts")
        else:
            raw_posts = raw
        if not isinstance(raw_posts, list):
            raise ValueError("Fixture must be a JSON array or an object with a 'posts' array")
        self._posts = raw_posts
        self.last_scan_cursor: dict[str, Any] | None = None

    def iter_posts(
        self, cursor: dict[str, Any] | None = None
    ) -> Iterator[RawPost]:
        self.last_scan_cursor = None
        for item in self._posts:
            if not isinstance(item, dict):
                raise ValueError("Each fixture post must be a JSON object")
            shortcode = require_shortcode(str(item.get("shortcode", "")))
            image_bytes = None
            image_path_value = None
            image_path = item.get("image_path")
            if isinstance(image_path, str) and image_path:
                path = Path(image_path)
                if not path.is_absolute():
                    path = self.fixture_path.parent / path
                # Read lazily in fetch_image() so a missing fixture image
                # becomes a per-post error instead of aborting the whole run.
                image_path_value = str(path)
            elif isinstance(item.get("image_base64"), str):
                image_bytes = base64.b64decode(item["image_base64"])
            video_path_value = None
            video_path = item.get("video_path")
            if isinstance(video_path, str) and video_path:
                path = Path(video_path)
                if not path.is_absolute():
                    path = self.fixture_path.parent / path
                # Local fixture videos are read only by offline frame extraction;
                # fixture ``video_url`` values are intentionally ignored so
                # dry-run/fixture mode never downloads from the network.
                video_path_value = str(path)

            ai_result = item.get("ai_result")
            yield RawPost(
                shortcode=shortcode,
                caption=str(item.get("caption") or ""),
                is_video=bool(item.get("is_video", False)),
                date_utc=_format_date_utc(item.get("date_utc")),
                image_url=item.get("image_url"),
                image_bytes=image_bytes,
                ai_result=ai_result if isinstance(ai_result, dict) else None,
                image_path=image_path_value,
                video_path=video_path_value,
            )

    def fetch_image(self, post: RawPost) -> bytes | None:
        if post.image_bytes is not None:
            return post.image_bytes
        if post.image_path:
            return Path(post.image_path).read_bytes()
        return None


class InstaloaderSource:
    """Fetches the latest profile posts using Instaloader.

    Network access only happens when iter_posts()/fetch_image() are called.
    """

    def __init__(
        self,
        *,
        profile: str,
        session_file: Path,
        max_posts: int | None = None,
        state_dir: Path | None = None,
        loader: Any | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.profile = profile
        self.session_file = Path(session_file)
        self.max_posts = (
            max_posts if max_posts is not None and max_posts > 0 else None
        )
        self.state_dir = Path(state_dir) if state_dir else self.session_file.parent
        self._loader = loader
        self.logger = logger or logging.getLogger("resepika_pipeline.instaloader")
        self.last_scan_cursor: dict[str, Any] | None = None

    def _create_loader(self) -> Any:
        try:
            import instaloader
        except ImportError as exc:  # pragma: no cover - exercised in deployment
            raise RuntimeError(
                "instaloader is required for live ingestion; install pipeline/requirements.txt"
            ) from exc

        loader = instaloader.Instaloader(
            download_pictures=False,
            download_videos=False,
            download_video_thumbnails=False,
            download_comments=False,
            save_metadata=False,
            download_geotags=False,
            quiet=True,
            dirname_pattern=str(self.state_dir / "ig-cache"),
            filename_pattern="{shortcode}",
        )
        if self.session_file.exists():
            try:
                loader.load_session_from_file(self.profile, str(self.session_file))
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to load Instagram session from {self.session_file}: {exc}"
                ) from exc
        else:
            self.logger.warning(
                "Instagram session file %s not found; attempting anonymous access. "
                "Create a session with instaloader --login=%s --sessionfile=%s",
                self.session_file,
                self.profile,
                self.session_file,
            )
        return loader

    def _get_loader(self) -> Any:
        if self._loader is None:
            self._loader = self._create_loader()
        return self._loader

    def _load_profile(self, loader: Any) -> Any:
        import instaloader

        return instaloader.Profile.from_username(loader.context, self.profile)

    @staticmethod
    def _build_scan_cursor(
        records: list[dict[str, Any]],
        yielded_records: list[dict[str, Any]],
        previous_cursor: dict[str, Any] | None,
    ) -> dict[str, Any]:
        previous = previous_cursor if isinstance(previous_cursor, dict) else {}

        frontier: list[str] = []
        for record in records:
            code = record["shortcode"]
            if code not in frontier and len(frontier) < CURSOR_FRONTIER_LIMIT:
                frontier.append(code)
        for code in previous.get("frontier_shortcodes") or []:
            if (
                isinstance(code, str)
                and code not in frontier
                and len(frontier) < CURSOR_FRONTIER_LIMIT
            ):
                frontier.append(code)

        pinned_shortcodes: list[str] = []
        for code in previous.get("pinned_shortcodes") or []:
            if isinstance(code, str) and code not in pinned_shortcodes:
                pinned_shortcodes.append(code)
        for record in records:
            if record.get("pinned") and record["shortcode"] not in pinned_shortcodes:
                pinned_shortcodes.append(record["shortcode"])

        dated = [
            (index, record)
            for index, record in enumerate(yielded_records)
            if isinstance(record.get("date_utc"), str) and record["date_utc"]
        ]
        if dated:
            _, boundary_record = max(
                dated, key=lambda item: (item[1]["date_utc"], -item[0])
            )
            boundary_date = boundary_record["date_utc"]
            boundary_shortcode = boundary_record["shortcode"]
        elif previous.get("boundary_shortcode") or previous.get("boundary_date_utc"):
            boundary_shortcode = previous.get("boundary_shortcode")
            boundary_date = previous.get("boundary_date_utc")
        elif yielded_records:
            boundary_shortcode = yielded_records[0]["shortcode"]
            boundary_date = None
        else:
            boundary_shortcode = None
            boundary_date = None

        return {
            "boundary_shortcode": boundary_shortcode,
            "boundary_date_utc": boundary_date,
            "frontier_shortcodes": frontier,
            "pinned_shortcodes": pinned_shortcodes,
        }

    def iter_posts(
        self, cursor: dict[str, Any] | None = None
    ) -> Iterator[RawPost]:
        loader = self._get_loader()
        profile = self._load_profile(loader)
        self.last_scan_cursor = None
        cursor = dict(cursor) if isinstance(cursor, dict) else {}

        cursor_profile = cursor.get("profile")
        if (
            isinstance(cursor_profile, str)
            and cursor_profile
            and cursor_profile != self.profile
        ):
            self.logger.info(
                "Ignoring ingest cursor for profile %s while scanning profile %s",
                cursor_profile,
                self.profile,
            )
            cursor = {}

        raw_boundary_shortcode = cursor.get("boundary_shortcode")
        boundary_shortcode = (
            raw_boundary_shortcode
            if isinstance(raw_boundary_shortcode, str) and raw_boundary_shortcode
            else None
        )
        raw_boundary_date = cursor.get("boundary_date_utc")
        boundary_date = (
            raw_boundary_date
            if isinstance(raw_boundary_date, str) and raw_boundary_date
            else None
        )
        raw_frontier = cursor.get("frontier_shortcodes")
        frontier = (
            {item for item in raw_frontier if isinstance(item, str)}
            if isinstance(raw_frontier, list)
            else set()
        )
        raw_pinned = cursor.get("pinned_shortcodes")
        pinned = (
            {item for item in raw_pinned if isinstance(item, str)}
            if isinstance(raw_pinned, list)
            else set()
        )
        has_cursor = bool(boundary_shortcode or boundary_date)

        records: list[dict[str, Any]] = []
        yielded_records: list[dict[str, Any]] = []
        scanned_raw = 0
        capped = False

        raw_iter = iter(profile.get_posts())
        pending: deque[Any] = deque()

        def fill_lookahead() -> None:
            while len(pending) < CURSOR_LOOKAHEAD + 1:
                try:
                    pending.append(next(raw_iter))
                except StopIteration:
                    break

        fill_lookahead()
        while pending:
            if self.max_posts is not None and scanned_raw >= self.max_posts:
                capped = True
                break
            post = pending.popleft()
            fill_lookahead()
            scanned_raw += 1

            try:
                shortcode = require_shortcode(str(getattr(post, "shortcode")))
                caption = str(getattr(post, "caption", None) or "")
            except Exception as exc:
                self.logger.warning(
                    "Skipping malformed post from feed (item %d): %s",
                    scanned_raw,
                    exc,
                )
                continue
            try:
                is_video = bool(getattr(post, "is_video", False))
            except Exception:
                is_video = False
            try:
                date_utc = _post_date_utc(post)
            except Exception:
                date_utc = None

            lookahead_dates = []
            for look_post in pending:
                look_date = _post_date_utc(look_post)
                if isinstance(look_date, str) and look_date:
                    lookahead_dates.append(look_date)
            is_out_of_order = bool(
                isinstance(date_utc, str)
                and date_utc
                and any(later_date > date_utc for later_date in lookahead_dates)
            )
            is_old_pinned = has_cursor and (
                shortcode in pinned
                or (
                    is_out_of_order
                    and (
                        boundary_date is None
                        or (
                            isinstance(date_utc, str)
                            and isinstance(boundary_date, str)
                            and date_utc <= boundary_date
                        )
                    )
                )
            )
            record = {
                "shortcode": shortcode,
                "date_utc": date_utc,
                "pinned": is_old_pinned,
            }
            if len(records) < CURSOR_FRONTIER_LIMIT:
                records.append(record)

            if has_cursor:
                # Old pinned/out-of-order posts older than the boundary never
                # define the boundary and must not stop the scan before newer
                # posts below them. Newer out-of-order posts are still yielded.
                if is_old_pinned:
                    continue
                if boundary_shortcode and shortcode == boundary_shortcode:
                    break
                if isinstance(boundary_date, str) and isinstance(date_utc, str):
                    if date_utc < boundary_date:
                        if shortcode in frontier:
                            break
                        # If boundary/frontier were deleted, fall through and
                        # yield old posts for normal state skip gates instead
                        # of silently skipping them and advancing the cursor.
                    elif date_utc == boundary_date and shortcode in frontier:
                        break
                elif boundary_shortcode and shortcode in frontier:
                    # No usable dates: fall back to known frontier shortcodes.
                    break

            image_url = _cover_image_url(post)
            video_url = _video_url(post, is_video)
            if len(yielded_records) < CURSOR_FRONTIER_LIMIT:
                yielded_records.append(record)
            yield RawPost(
                shortcode=shortcode,
                caption=caption,
                is_video=is_video,
                date_utc=date_utc,
                image_url=image_url,
                video_url=video_url,
            )

        if not capped:
            self.last_scan_cursor = self._build_scan_cursor(
                records, yielded_records, cursor
            )

    def fetch_image(self, post: RawPost) -> bytes | None:
        if not post.image_url:
            return None
        if looks_like_video_url(post.image_url):
            self.logger.warning(
                "Refusing to download video URL as cover image for %s: %s",
                post.shortcode,
                post.image_url,
            )
            raise CoverImageUnavailableError(
                f"cover URL for {post.shortcode} is a video file"
            )
        try:
            parsed_url = urllib.parse.urlparse(post.image_url)
            hostname = parsed_url.hostname
        except ValueError as exc:
            raise CoverImageUnavailableError(
                f"cover URL for {post.shortcode} is malformed"
            ) from exc
        if parsed_url.scheme.lower() not in {"http", "https"} or not hostname:
            self.logger.warning(
                "Refusing non-http(s) cover URL for %s: %s",
                post.shortcode,
                post.image_url,
            )
            raise CoverImageUnavailableError(
                f"cover URL for {post.shortcode} is not http(s)"
            )
        try:
            request = urllib.request.Request(
                post.image_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
                    ),
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                final_url = (
                    response.geturl() if hasattr(response, "geturl") else post.image_url
                )
                if final_url and looks_like_video_url(final_url):
                    self.logger.warning(
                        "Refusing to download redirected video URL as cover image for %s: %s",
                        post.shortcode,
                        final_url,
                    )
                    raise CoverImageUnavailableError(
                        f"cover URL for {post.shortcode} redirects to a video file"
                    )
                headers = getattr(response, "headers", None)
                content_type = ""
                if headers is not None:
                    content_type = (
                        (headers.get("Content-Type") or "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                if content_type and not content_type.startswith("image/"):
                    self.logger.warning(
                        "Refusing non-image cover response for %s (Content-Type: %s)",
                        post.shortcode,
                        content_type,
                    )
                    raise CoverImageUnavailableError(
                        f"cover response for {post.shortcode} is not an image "
                        f"({content_type})"
                    )
                data = read_limited(response, 25 * 1024 * 1024)
        except CoverImageUnavailableError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 410}:
                self.logger.warning(
                    "Cover image unavailable for %s (HTTP %s)", post.shortcode, exc.code
                )
                raise CoverImageUnavailableError(
                    f"cover image for {post.shortcode} returned HTTP {exc.code}"
                ) from exc
            self.logger.warning(
                "Unable to download thumbnail for %s: %s", post.shortcode, exc
            )
            return None
        except ValueError as exc:
            self.logger.warning(
                "Cover image for %s is unusable/too large: %s", post.shortcode, exc
            )
            raise CoverImageUnavailableError(
                f"cover image for {post.shortcode} is unusable: {exc}"
            ) from exc
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
        ) as exc:
            self.logger.warning("Unable to download thumbnail for %s: %s", post.shortcode, exc)
            return None
        return data or None
