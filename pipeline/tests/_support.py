from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from resepika_pipeline.config import Settings
from resepika_pipeline.github_pr import NoReviewChangesError, PullRequestResult, ReviewItem
from resepika_pipeline.instaloader_source import RawPost
from resepika_pipeline.models import AiResult, Recipe, serialize_recipes
from resepika_pipeline.storage import StoredMedia


REPO_ROOT = Path(__file__).resolve().parents[2]
CATEGORIES_PATH = REPO_ROOT / "data" / "categories.json"
REAL_DATA_PATH = REPO_ROOT / "data" / "recipes.json"
SAMPLE_FIXTURE_PATH = REPO_ROOT / "pipeline" / "fixtures" / "sample_posts.json"


def null_logger(name: str = "tests.pipeline") -> logging.Logger:
    logger = logging.getLogger(name)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def make_recipe(
    recipe_id: str,
    *,
    title: str | None = None,
    caption: str | None = None,
    categories: list[str] | None = None,
    ingredients: list[str] | None = None,
    post_url: str | None = None,
    thumbnail_url: str | None = None,
    created_at: str | None = None,
) -> Recipe:
    return Recipe(
        id=recipe_id,
        title=title if title is not None else f"Recipe {recipe_id}",
        postUrl=post_url or f"https://www.instagram.com/p/{recipe_id}/",
        thumbnailUrl=thumbnail_url
        or f"https://storage.resepika.com/{recipe_id.lower()}.jpg",
        caption=caption if caption is not None else f"Caption for {recipe_id}",
        createdAt=created_at,
        categories=list(categories or []),
        ingredients=list(ingredients or []),
    )


def make_repo_settings(
    repo_dir: Path,
    recipes: list[Recipe],
    env_extra: dict[str, str] | None = None,
) -> tuple[Settings, dict[str, str]]:
    repo_dir = Path(repo_dir)
    data_dir = repo_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "recipes.json").write_text(
        serialize_recipes(recipes), encoding="utf-8"
    )
    shutil.copyfile(CATEGORIES_PATH, data_dir / "categories.json")
    env = {
        "RESEPIKA_REPO_ROOT": str(repo_dir),
        "RESEPIKA_DATA_FILE": str(data_dir / "recipes.json"),
        "RESEPIKA_CATEGORIES_FILE": str(data_dir / "categories.json"),
        "STATE_DIR": str(repo_dir / "state"),
        "IG_SESSION_FILE": str(repo_dir / "state" / "instagram-session"),
        "PUBLIC_MEDIA_URL": "https://media.test",
        "IG_PROFILE": "testprofile",
        "AI_MODEL": "test-model",
    }
    if env_extra:
        env.update(env_extra)
    settings = Settings.from_env(env=env, repo_root=repo_dir)
    return settings, env


class FakeSource:
    def __init__(
        self,
        posts: list[RawPost],
        images: dict[str, bytes] | None = None,
        scan_cursor: dict[str, Any] | None = None,
    ) -> None:
        self.posts = posts
        self.images = images or {}
        self.scan_cursor = scan_cursor
        self.fetch_calls: list[str] = []
        self.received_cursors: list[dict[str, Any] | None] = []
        self.last_scan_cursor: dict[str, Any] | None = None

    def iter_posts(self, cursor=None):
        self.received_cursors.append(dict(cursor) if isinstance(cursor, dict) else cursor)
        self.last_scan_cursor = (
            dict(self.scan_cursor) if isinstance(self.scan_cursor, dict) else None
        )
        return iter(self.posts)

    def fetch_image(self, post: RawPost) -> bytes | None:
        self.fetch_calls.append(post.shortcode)
        if post.image_bytes is not None:
            return post.image_bytes
        return self.images.get(post.shortcode)


class FakeAI:
    def __init__(self, results: dict[str, AiResult | Exception]) -> None:
        self.results = results
        self.calls: list[dict[str, Any]] = []

    def triage(
        self,
        caption: str,
        *,
        shortcode: str = "",
        existing_title: str | None = None,
        images: list[bytes] | None = None,
    ) -> AiResult:
        self.calls.append(
            {
                "caption": caption,
                "shortcode": shortcode,
                "existing_title": existing_title,
                "images": list(images) if images else [],
            }
        )
        if shortcode not in self.results:
            raise AssertionError(f"Unexpected AI triage call for {shortcode}")
        result = self.results[shortcode]
        if isinstance(result, Exception):
            raise result
        return result


class FakeFrameExtractor:
    def __init__(
        self,
        frames: list[bytes] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.frames = list(frames or [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def extract(
        self,
        *,
        video_url: str | None = None,
        video_path: str | None = None,
    ) -> list[bytes]:
        self.calls.append({"video_url": video_url, "video_path": video_path})
        if self.error is not None:
            raise self.error
        return list(self.frames)


class FakeMedia:
    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.uploads: list[dict[str, Any]] = []
        self.fail_for = fail_for or set()

    def upload(self, shortcode: str, image_bytes: bytes) -> StoredMedia:
        if shortcode in self.fail_for:
            raise RuntimeError(f"upload failed for {shortcode}")
        self.uploads.append({"shortcode": shortcode, "bytes": image_bytes})
        key = f"instagram/{shortcode}.jpg"
        return StoredMedia(
            key=key,
            url=f"https://media.test/{key}",
            content=b"optimized",
            uploaded=True,
        )


class FakePublisher:
    def __init__(
        self,
        remote_content: str | None = None,
        pr_statuses: dict[int, str] | None = None,
        rebase_content: str | None = None,
        no_changes: bool = False,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.remote_content = remote_content
        self.rebase_content = rebase_content
        self.no_changes = no_changes
        self.pr_statuses = pr_statuses or {}
        self.fetch_calls: list[tuple[str, str | None]] = []
        self.pr_status_calls: list[int] = []

    def fetch_file_content(self, path: str, ref: str | None = None) -> str | None:
        self.fetch_calls.append((path, ref))
        return self.remote_content

    def get_pr_status(self, number: int) -> str:
        self.pr_status_calls.append(number)
        return self.pr_statuses.get(number, "open")

    def open_review_pr(self, **kwargs: Any) -> PullRequestResult:
        rebase_files = kwargs.pop("rebase_files", None)
        render_review = kwargs.pop("render_review", None)
        files = kwargs.get("files")
        if rebase_files is not None:
            content = (
                self.rebase_content
                if self.rebase_content is not None
                else self.remote_content
            )
            files = rebase_files(lambda path: content)
            kwargs["files"] = files
        if render_review is not None:
            commit_message, pr_title, pr_body = render_review(files)
            kwargs["commit_message"] = commit_message
            kwargs["pr_title"] = pr_title
            kwargs["pr_body"] = pr_body
        if self.no_changes:
            raise NoReviewChangesError("Proposed files produce no diff against base")
        self.calls.append(kwargs)
        return PullRequestResult(
            number=7,
            html_url="https://github.test/owner/repo/pull/7",
            branch=kwargs["branch_name"],
            commit_sha="deadbeef",
            base_branch=kwargs["base_branch"],
        )


def make_review_item(
    shortcode: str = "ABC123",
    *,
    title: str = "Nasi Ayam",
    categories: list[str] | None = None,
    ingredients: list[str] | None = None,
    confidence: float = 0.92,
    reason: str = "Ada bahan dan langkah.",
) -> ReviewItem:
    return ReviewItem(
        shortcode=shortcode,
        title=title,
        thumbnail_url=f"https://media.test/instagram/{shortcode}.jpg",
        categories=categories if categories is not None else ["main"],
        ingredients=ingredients if ingredients is not None else ["ayam", "beras"],
        confidence=confidence,
        reason=reason,
        post_url=f"https://www.instagram.com/p/{shortcode}/",
    )
