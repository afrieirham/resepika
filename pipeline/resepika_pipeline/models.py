from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
INSTAGRAM_POST_PATH_PATTERN = re.compile(
    r"^/(?:[^/]+/)?(?:p|reels?|tv)/([A-Za-z0-9_-]+)(?:/.*)?$",
    re.IGNORECASE,
)
SAFE_SHORTCODE_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
LEGACY_OPENCODE_GO_MODEL_PREFIX = "opencode-go/"
RECIPE_FIELDS = (
    "id",
    "title",
    "postUrl",
    "thumbnailUrl",
    "caption",
    "createdAt",
    "categories",
    "ingredients",
)


class DataValidationError(ValueError):
    """Raised when recipe/category data does not match the expected schema."""


def normalize_model_id(model: str) -> str:
    """Return the direct-API model id without the legacy OpenCode Go prefix."""
    return model.removeprefix(LEGACY_OPENCODE_GO_MODEL_PREFIX)


def recipe_id_from_post_url(post_url: str) -> str:
    """Return the Instagram shortcode, or a deterministic fallback id."""
    raw_url = post_url or ""
    parsed = urlparse(raw_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() in {"http", "https"} and host in INSTAGRAM_HOSTS:
        match = INSTAGRAM_POST_PATH_PATTERN.match(parsed.path)
        if match:
            return match.group(1)
    digest = hashlib.sha256(raw_url.encode("utf-8")).hexdigest()[:12]
    return f"url-{digest}"


def require_shortcode(shortcode: str) -> str:
    if not isinstance(shortcode, str) or not SAFE_SHORTCODE_PATTERN.fullmatch(
        shortcode
    ):
        raise DataValidationError(f"Invalid Instagram shortcode: {shortcode!r}")
    return shortcode


def caption_hash(caption: str) -> str:
    return hashlib.sha256((caption or "").strip().encode("utf-8")).hexdigest()


def ai_cache_key(
    shortcode: str, caption_digest: str, *, frames_used: bool = False
) -> str:
    key = f"{shortcode}:{caption_digest}"
    if frames_used:
        return f"{key}:frames"
    return key


@dataclass
class Recipe:
    id: str
    title: str
    postUrl: str
    thumbnailUrl: str
    caption: str
    createdAt: str | None = None
    categories: list[str] = field(default_factory=list)
    ingredients: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: Any) -> "Recipe":
        if not isinstance(raw, dict):
            raise DataValidationError("Recipe entry must be a JSON object")
        for key in ("id", "title", "postUrl", "thumbnailUrl", "caption"):
            if key not in raw:
                raise DataValidationError(f"Recipe entry missing required field {key!r}")
            if not isinstance(raw[key], str):
                raise DataValidationError(f"Recipe field {key!r} must be a string")
        if not raw["id"].strip():
            raise DataValidationError("Recipe id must not be empty")

        created_at = raw.get("createdAt")
        if created_at is not None and not isinstance(created_at, str):
            raise DataValidationError("Recipe createdAt must be a string or null")

        categories = raw.get("categories", [])
        if not isinstance(categories, list) or not all(
            isinstance(item, str) for item in categories
        ):
            raise DataValidationError("Recipe categories must be an array of strings")

        ingredients = raw.get("ingredients", [])
        if not isinstance(ingredients, list) or not all(
            isinstance(item, str) for item in ingredients
        ):
            raise DataValidationError("Recipe ingredients must be an array of strings")

        return cls(
            id=raw["id"],
            title=raw["title"],
            postUrl=raw["postUrl"],
            thumbnailUrl=raw["thumbnailUrl"],
            caption=raw["caption"],
            createdAt=created_at,
            categories=list(categories),
            ingredients=list(ingredients),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "postUrl": self.postUrl,
            "thumbnailUrl": self.thumbnailUrl,
            "caption": self.caption,
            "createdAt": self.createdAt,
            "categories": list(self.categories),
            "ingredients": list(self.ingredients),
        }


@dataclass
class AiResult:
    is_recipe: bool
    confidence: float
    reason: str
    title: str
    meal_categories: list[str] = field(default_factory=list)
    ingredients: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_recipe": self.is_recipe,
            "confidence": self.confidence,
            "reason": self.reason,
            "title": self.title,
            "meal_categories": list(self.meal_categories),
            "ingredients": list(self.ingredients),
        }


def load_category_definitions(path: Path) -> list[dict[str, str]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DataValidationError(f"Unable to read categories file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise DataValidationError(f"Invalid JSON in categories file {path}: {exc}") from exc

    if not isinstance(raw, list) or not raw:
        raise DataValidationError("Categories file must contain a non-empty array")

    seen: set[str] = set()
    definitions: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise DataValidationError("Category definition must be an object")
        category_id = entry.get("id")
        label = entry.get("label")
        if not isinstance(category_id, str) or not category_id.strip():
            raise DataValidationError("Category definition requires a string id")
        if not isinstance(label, str) or not label.strip():
            raise DataValidationError(
                f"Category {category_id!r} requires a string label"
            )
        category_id = category_id.strip()
        if category_id in seen:
            raise DataValidationError(f"Duplicate category id {category_id!r}")
        seen.add(category_id)
        definitions.append({"id": category_id, "label": label.strip()})
    return definitions


def parse_recipes_text(text: str) -> list[Recipe]:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DataValidationError(f"Invalid recipes JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise DataValidationError("Recipes file must contain a JSON array")
    recipes = [Recipe.from_dict(entry) for entry in raw]
    ids = [recipe.id for recipe in recipes]
    if len(ids) != len(set(ids)):
        raise DataValidationError("Recipes file contains duplicate ids")
    return recipes


def load_recipes(path: Path) -> list[Recipe]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise DataValidationError(f"Unable to read recipes file {path}: {exc}") from exc
    return parse_recipes_text(text)


def serialize_recipes(recipes: list[Recipe]) -> str:
    return (
        json.dumps(
            [recipe.to_dict() for recipe in recipes],
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def build_candidate_recipe(
    *,
    shortcode: str,
    caption: str,
    ai_result: AiResult,
    thumbnail_url: str,
    created_at: str | None = None,
    post_url: str | None = None,
) -> Recipe:
    shortcode = require_shortcode(shortcode)
    return Recipe(
        id=shortcode,
        title=ai_result.title,
        postUrl=post_url or f"https://www.instagram.com/p/{shortcode}/",
        thumbnailUrl=thumbnail_url,
        caption=caption,
        createdAt=created_at,
        categories=list(ai_result.meal_categories),
        ingredients=list(ai_result.ingredients),
    )
