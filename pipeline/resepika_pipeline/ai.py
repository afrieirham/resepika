from __future__ import annotations

import ast
import base64
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

from .http_utils import read_limited
from .models import AiResult, normalize_model_id


class AIError(RuntimeError):
    """Base error for AI triage failures."""


class AIClientError(AIError):
    """Raised when the AI request fails after retries."""


class AIResponseError(AIError):
    """Raised when the AI response is not valid structured JSON."""


class AITransportError(RuntimeError):
    """Low-level transport error (injectable for tests)."""

    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _category_lookup(category_definitions: list[dict[str, str]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for definition in category_definitions:
        category_id = str(definition["id"]).strip()
        label = str(definition.get("label", "")).strip()
        lookup[category_id.casefold()] = category_id
        if label:
            lookup[label.casefold()] = category_id
    return lookup


def normalize_categories(
    raw: Any, category_definitions: list[dict[str, str]]
) -> list[str]:
    """Validate AI categories against the controlled shared list.

    Unknown ids/labels are dropped; ids are deduplicated preserving order.
    Labels from ``data/categories.json`` are accepted and mapped to their id.
    """
    if raw is None:
        return []

    if isinstance(raw, str):
        parts = [part for part in re.split(r"[,\n]", raw)]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise AIResponseError("meal_categories must be an array of category ids")

    lookup = _category_lookup(category_definitions)
    normalized: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        key = _collapse_whitespace(part).casefold()
        if not key:
            continue
        category_id = lookup.get(key)
        if category_id and category_id not in normalized:
            normalized.append(category_id)
    return normalized


def normalize_ingredients(raw: Any) -> list[str]:
    if raw is None:
        return []

    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise AIResponseError("ingredients must be an array of strings")

    bullet_prefix = re.compile(r"^(?:[-*•]+\s*|\d+[.)](?=\s|$)\s*)")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = bullet_prefix.sub("", item.strip())
        cleaned = _collapse_whitespace(cleaned)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
    return normalized


def _repair_json_text(text: str) -> str:
    repaired = text.strip().lstrip("\ufeff")
    repaired = (
        repaired.replace("“", '"')
        .replace("”", '"')
        .replace("„", '"')
        .replace("‘", "'")
        .replace("’", "'")
    )
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    return repaired


def _balanced_object_at(text: str, start: int) -> str | None:
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _balanced_objects(text: str) -> list[str]:
    objects: list[str] = []
    search_from = 0
    while True:
        start = text.find("{", search_from)
        if start == -1:
            break
        candidate = _balanced_object_at(text, start)
        if candidate is None:
            search_from = start + 1
        else:
            objects.append(candidate)
            search_from = start + len(candidate)
    return objects


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from an AI message robustly."""
    if not isinstance(text, str) or not text.strip():
        raise AIResponseError("AI response was empty")

    stripped = text.strip()
    candidates: list[str] = []

    fence = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    if fence:
        fenced = fence.group(1).strip()
        candidates.append(fenced)
        candidates.extend(_balanced_objects(fenced))

    candidates.append(stripped)
    candidates.extend(_balanced_objects(stripped))
    first = stripped.find("{")
    last = stripped.rfind("}")
    if first != -1 and last > first:
        candidates.append(stripped[first : last + 1])

    last_error: Exception | None = None
    seen_candidates: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen_candidates:
            continue
        seen_candidates.add(candidate)
        for attempt in (candidate, _repair_json_text(candidate)):
            try:
                parsed = json.loads(attempt)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError as exc:
                last_error = exc

    for candidate in candidates:
        try:
            parsed = ast.literal_eval(_repair_json_text(candidate))
        except (ValueError, SyntaxError):
            continue
        if isinstance(parsed, dict):
            return parsed

    raise AIResponseError(f"AI response was not valid JSON: {last_error}")


def validate_ai_result(
    payload: Any, category_definitions: list[dict[str, str]]
) -> AiResult:
    if not isinstance(payload, dict):
        raise AIResponseError("AI result must be a JSON object")

    raw_is_recipe = payload.get("is_recipe")
    if isinstance(raw_is_recipe, bool):
        is_recipe = raw_is_recipe
    elif isinstance(raw_is_recipe, str) and raw_is_recipe.strip().lower() in {
        "true",
        "false",
        "yes",
        "no",
    }:
        is_recipe = raw_is_recipe.strip().lower() in {"true", "yes"}
    else:
        raise AIResponseError("is_recipe must be a boolean")

    raw_confidence = payload.get("confidence")
    if isinstance(raw_confidence, bool) or raw_confidence is None:
        raise AIResponseError("confidence must be a number between 0 and 1")
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError) as exc:
        raise AIResponseError("confidence must be a number between 0 and 1") from exc
    if not math.isfinite(confidence):
        raise AIResponseError("confidence must be a finite number between 0 and 1")
    confidence = min(1.0, max(0.0, confidence))

    reason_raw = payload.get("reason", "")
    if reason_raw is not None and not isinstance(reason_raw, str):
        raise AIResponseError("reason must be a string")
    reason = _collapse_whitespace(reason_raw or "")

    title_raw = payload.get("title", "")
    if title_raw is not None and not isinstance(title_raw, str):
        raise AIResponseError("title must be a string")
    title = _collapse_whitespace(title_raw or "")
    if is_recipe and not title:
        raise AIResponseError("title is required when is_recipe is true")

    categories = normalize_categories(
        payload.get("meal_categories", []), category_definitions
    )
    ingredients = normalize_ingredients(payload.get("ingredients", []))

    return AiResult(
        is_recipe=is_recipe,
        confidence=confidence,
        reason=reason,
        title=title,
        meal_categories=categories,
        ingredients=ingredients,
    )


def _system_prompt(category_definitions: list[dict[str, str]]) -> str:
    category_lines = "\n".join(
        f'- "{item["id"]}" ({item["label"]})' for item in category_definitions
    )
    return f"""You are the recipe triage assistant for Resepika, a static Malaysian recipe collection sourced from Instagram (@khairulaming).
Decide whether an Instagram post, based on its caption, is primarily about a dish or recipe. This account often posts recipe videos where the recipe is shown in the video; the caption may only present, name, tease, or announce the dish or recipe video.

Set "is_recipe" to true when the post is primarily about a dish or recipe: the dish or recipe is presented, named, teased, or announced as a recipe or recipe video, or the caption shares ingredients or cooking steps. The caption does NOT need to contain full ingredients or cooking steps for "is_recipe" to be true.

Set "is_recipe" to false when the post is not primarily about a dish or recipe, including product promotions, ads, giveaways, Shopee links, event or cooking class announcements, store/restaurant operations, personal updates/vlogs/greetings, jokes/reflections, travel recaps, and other non-recipe content. Non-recipe exclusions take priority even if a dish or ingredient is mentioned (for example, a cooking class ad or restaurant promo that names a dish is still not a recipe post).

When video frames are attached, use both the caption and the video frames to decide. Recipe text, ingredients, and cooking steps often appear on screen or in the video even when the caption only teases the dish. Treat clearly legible recipe text, ingredients, or steps in the frames as recipe evidence and use them for title, meal_categories, and ingredients (a dish name or title shown in the frames can supply a title when the caption lacks one). However, the non-recipe exclusions above still take priority even if food or a dish appears in the frames (for example, a promo, event clip, or personal vlog showing food is still not a recipe post).

Return ONLY one JSON object (no markdown, no extra text) with exactly these keys:
- "is_recipe": boolean
- "confidence": number from 0 to 1 reflecting confidence that the post is a recipe (high for confident recipe posts, low for non-recipes or uncertain cases)
- "reason": short explanation (one sentence)
- "title": concise dish/recipe title derived from the caption and/or attached video frames; use the dish name if given, or a concise title from the recipe/recipe-video announcement if no dish name is given; required when is_recipe is true, otherwise empty string
- "meal_categories": array using ONLY ids from the allowed list below when identifiable from the dish/recipe (0 or more, no duplicates)
- "ingredients": array of ingredient strings from the caption and/or attached video frames when present; empty array when the caption lists none and no ingredients are legible in the frames or when is_recipe is false

Allowed meal_categories ids:
{category_lines}

Do not invent category ids outside the allowed list. Do not reject a dish/recipe post just because ingredients or steps are missing from the caption."""


def _user_prompt(
    caption: str,
    shortcode: str,
    existing_title: str | None = None,
) -> str:
    lines = []
    if shortcode:
        lines.append(f"Shortcode: {shortcode}")
    if existing_title:
        lines.append(f"Existing recipe title: {existing_title}")
    lines.append("Caption:")
    lines.append(caption)
    return "\n".join(lines)


def _user_content(
    caption: str,
    shortcode: str,
    existing_title: str | None,
    images: list[bytes] | None,
) -> str | list[dict[str, Any]]:
    text = _user_prompt(caption, shortcode, existing_title)
    if not images:
        return text
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for image in images:
        encoded = base64.b64encode(bytes(image)).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            }
        )
    return content


def _extract_message_content(response: Any) -> str:
    if not isinstance(response, dict):
        raise AIResponseError("AI response must be a JSON object")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AIResponseError("AI response missing choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise AIResponseError("AI response missing message")
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise AIResponseError("AI response content was empty")
    return content


def http_transport(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = read_limited(response, 10 * 1024 * 1024).decode(
                "utf-8", errors="replace"
            )
    except urllib.error.HTTPError as exc:
        try:
            error_body = read_limited(exc, 256 * 1024).decode(
                "utf-8", errors="replace"
            )
        except (ValueError, http.client.HTTPException, OSError):
            error_body = ""
        raise AITransportError(exc.code, error_body[:500]) from exc
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
    ) as exc:
        raise AITransportError(None, str(exc)) from exc

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AITransportError(None, f"Invalid JSON from AI endpoint: {body[:200]}") from exc
    if not isinstance(parsed, dict):
        raise AITransportError(None, "AI endpoint response must be a JSON object")
    return parsed


class AIClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        category_definitions: list[dict[str, str]],
        timeout_seconds: float = 60.0,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise AIClientError("AI_API_KEY is required")
        self.base_url = base_url
        self.api_key = api_key
        self.model = normalize_model_id(model)
        self.session_id = str(uuid.uuid4())
        self.category_definitions = category_definitions
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self.transport = transport or http_transport
        self.sleep = sleep_fn

    @property
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "resepika-pipeline/0.1",
            "x-opencode-session": self.session_id,
        }

    def _post_with_retries(self, payload: dict[str, Any]) -> dict[str, Any]:
        last_error: AITransportError | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return self.transport(
                    self.endpoint, self._headers(), payload, self.timeout_seconds
                )
            except AITransportError as exc:
                last_error = exc
                retryable = exc.status is None or exc.status == 429 or exc.status >= 500
                if not retryable or attempt >= self.max_attempts:
                    raise AIClientError(
                        f"AI request failed (status {exc.status}): {exc.message}"
                    ) from exc
                self.sleep(self.backoff_base * (2 ** (attempt - 1)))
        raise AIClientError(f"AI request failed: {last_error}")

    def triage(
        self,
        caption: str,
        *,
        shortcode: str = "",
        existing_title: str | None = None,
        images: list[bytes] | None = None,
    ) -> AiResult:
        base_messages = [
            {"role": "system", "content": _system_prompt(self.category_definitions)},
            {
                "role": "user",
                "content": _user_content(caption, shortcode, existing_title, images),
            },
        ]
        last_error: AIResponseError | None = None
        last_content = ""

        for attempt in range(1, self.max_attempts + 1):
            messages = list(base_messages)
            if last_error is not None:
                messages.append({"role": "assistant", "content": last_content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your previous response was invalid ({last_error}). "
                            "Return ONLY the corrected JSON object matching the schema."
                        ),
                    }
                )

            payload = {
                "model": self.model,
                "temperature": 0,
                "messages": messages,
                "response_format": {"type": "json_object"},
            }
            response = self._post_with_retries(payload)

            content = ""
            try:
                content = _extract_message_content(response)
                parsed = extract_json_object(content)
                return validate_ai_result(parsed, self.category_definitions)
            except AIResponseError as exc:
                last_error = exc
                last_content = content
                if attempt >= self.max_attempts:
                    raise AIClientError(
                        f"AI returned invalid structured output after {self.max_attempts} attempts: {last_error}"
                    ) from exc
                self.sleep(self.backoff_base * (2 ** (attempt - 1)))

        raise AIClientError(f"AI response failed: {last_error}")


_KEYWORD_CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    (
        "drink",
        (
            "kopi",
            "teh",
            "sirap",
            "jus",
            "juice",
            "smoothie",
            "latte",
            "mocktail",
            "cocktail",
            "minuman",
            "milkshake",
            "air ",
        ),
    ),
    (
        "dessert",
        (
            "kek",
            "biskut",
            "puding",
            "crepe",
            "dessert",
            "brownie",
            "ais krim",
            "ice cream",
            "kuih",
            "donut",
            "pastri",
            "tart",
            "coklat",
        ),
    ),
    (
        "breakfast",
        (
            "sarapan",
            "breakfast",
            "omelet",
            "telur",
            "muffin",
            "pancake",
            "roti",
        ),
    ),
    (
        "snack",
        ("snack", "snek", "cucur", "kerepek", "popia", "keropok", "gorengan"),
    ),
    (
        "side",
        ("sambal", "kerabu", "tumis", "sayur", "lauk", "acar"),
    ),
    (
        "main",
        (
            "nasi",
            "mee",
            "pasta",
            "spaghetti",
            "ayam",
            "daging",
            "ikan",
            "udang",
            "kambing",
            "sup",
            "gulai",
            "kari",
            "rendang",
            "bahan",
        ),
    ),
]


class HeuristicAI:
    """Deterministic offline stand-in used only for --dry-run previews.

    It never makes network calls and is clearly marked in the report/PR body.
    """

    def __init__(self, category_definitions: list[dict[str, str]]) -> None:
        self.allowed = {definition["id"] for definition in category_definitions}

    def triage(
        self,
        caption: str,
        *,
        shortcode: str = "",
        existing_title: str | None = None,
        images: list[bytes] | None = None,
    ) -> AiResult:
        # Offline preview heuristic intentionally ignores video frames.
        del images
        text = f"{existing_title or ''} {caption}".lower()
        categories: list[str] = []
        for category_id, keywords in _KEYWORD_CATEGORIES:
            if category_id not in self.allowed:
                continue
            if any(keyword in text for keyword in keywords):
                categories.append(category_id)
        categories = categories[:2]

        if existing_title and existing_title.strip():
            return AiResult(
                is_recipe=True,
                confidence=0.55,
                reason="Heuristik offline dry-run (tiada panggilan AI sebenar)",
                title=_collapse_whitespace(existing_title),
                meal_categories=categories
                or (["main"] if "main" in self.allowed else []),
                ingredients=[],
            )

        looks_like_recipe = bool(categories) and len(caption.strip()) >= 12
        title = ""
        if looks_like_recipe:
            first_line = next(
                (line.strip() for line in caption.splitlines() if line.strip()), ""
            )
            title = _collapse_whitespace(first_line)[:80] or "Resepi tanpa tajuk"
        return AiResult(
            is_recipe=looks_like_recipe,
            confidence=0.55 if looks_like_recipe else 0.1,
            reason="Heuristik offline dry-run (tiada panggilan AI sebenar)",
            title=title,
            meal_categories=categories if looks_like_recipe else [],
            ingredients=[],
        )
