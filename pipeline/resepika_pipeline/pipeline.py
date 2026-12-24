from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ai import (
    AIClient,
    AIError,
    AIResponseError,
    HeuristicAI,
    validate_ai_result,
)
from .config import ConfigError, MAX_VIDEO_FRAME_COUNT, Settings
from .github_pr import (
    GitHubClient,
    NoReviewChangesError,
    PullRequestResult,
    ReviewItem,
    ReviewPublisher,
    build_enrich_pr_body,
    build_ingest_pr_body,
    build_review_branch,
)
from .instaloader_source import (
    CoverImageUnavailableError,
    FixtureSource,
    InstaloaderSource,
    PostSource,
    RawPost,
    default_fixture_path,
    looks_like_video_url,
)
from .models import (
    DataValidationError,
    Recipe,
    build_candidate_recipe,
    caption_hash as compute_caption_hash,
    load_category_definitions,
    load_recipes,
    parse_recipes_text,
    serialize_recipes,
)
from .state import StateStore
from .storage import (
    DryRunMediaStore,
    ImageDependencyError,
    ImageProcessingError,
    MediaUploader,
    StoredMedia,
    build_image_key,
    build_public_url,
)
from .video_frames import (
    JPEG_MAGIC,
    MAX_FRAME_BYTES,
    FrameExtractor,
    VideoFrameExtractor,
    VideoFramesTransientError,
    VideoFramesUnavailableError,
)


@dataclass
class RejectedItem:
    shortcode: str
    title: str
    confidence: float
    reason: str


@dataclass
class IngestReport:
    dry_run: bool
    skipped: list[tuple[str, str]] = field(default_factory=list)
    rejected: list[RejectedItem] = field(default_factory=list)
    candidates: list[Recipe] = field(default_factory=list)
    candidate_items: list[ReviewItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    transient_errors: list[str] = field(default_factory=list)
    pr_title: str | None = None
    pr_body: str | None = None
    branch: str | None = None
    pull_request: PullRequestResult | None = None
    planned_content: str | None = None


@dataclass
class EnrichReport:
    dry_run: bool
    updated_recipes: list[Recipe] = field(default_factory=list)
    items: list[ReviewItem] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    rejected: list[RejectedItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    pr_title: str | None = None
    pr_body: str | None = None
    branch: str | None = None
    pull_request: PullRequestResult | None = None
    planned_content: str | None = None


def _iso_now(now: datetime | None) -> tuple[datetime, str]:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    return current, current.isoformat(timespec="seconds").replace("+00:00", "Z")


def _data_path_for_pr(settings: Settings) -> str:
    try:
        return (
            settings.data_file.resolve()
            .relative_to(settings.repo_root.resolve())
            .as_posix()
        )
    except ValueError as exc:
        raise ConfigError(
            f"Recipe data file {settings.data_file} must be inside repo root "
            f"{settings.repo_root} so review PRs can update it"
        ) from exc


def _merge_override_recipe(base_recipe: Recipe, proposed: Recipe) -> Recipe:
    """Fill only empty title/categories/ingredients from proposed values."""
    return replace(
        base_recipe,
        title=base_recipe.title if base_recipe.title.strip() else proposed.title,
        categories=(
            list(base_recipe.categories)
            if base_recipe.categories
            else list(proposed.categories)
        ),
        ingredients=(
            list(base_recipe.ingredients)
            if base_recipe.ingredients
            else list(proposed.ingredients)
        ),
    )


def _save_live(state_store: StateStore, state: Any, dry_run: bool) -> None:
    if not dry_run:
        state_store.save(state)


def _rejection_reason(ai_result: Any, settings: Settings) -> str | None:
    if not ai_result.is_recipe:
        return ai_result.reason or "AI menandakan kandungan bukan resepi"
    if ai_result.confidence < settings.ai_min_confidence:
        reason = (
            f"Keyakinan AI {ai_result.confidence:.2f} di bawah ambang "
            f"{settings.ai_min_confidence:.2f}"
        )
        if ai_result.reason:
            reason = f"{reason}: {ai_result.reason}"
        return reason
    return None


def _reconcile_closed_prs(
    state: Any,
    publisher: Any | None,
    state_store: StateStore,
    *,
    dry_run: bool,
    now_iso: str,
    logger: logging.Logger,
) -> None:
    """Persist closed decisions when a previously opened review PR was closed."""
    if dry_run or publisher is None:
        return
    get_status = getattr(publisher, "get_pr_status", None)
    if not callable(get_status):
        return
    changed = False
    for shortcode, decision in list(state.decisions.items()):
        if not isinstance(decision, dict) or decision.get("status") != "pr_opened":
            continue
        pr_number = decision.get("prNumber")
        if not isinstance(pr_number, int):
            continue
        try:
            status = get_status(pr_number)
        except Exception as exc:
            logger.warning(
                "Unable to reconcile review PR #%s for %s: %s",
                pr_number,
                shortcode,
                exc,
            )
            continue
        if status == "closed":
            state.mark_closed(
                shortcode,
                caption_digest=decision.get("captionHash"),
                now=now_iso,
            )
            changed = True
            logger.info(
                "Marked %s closed (review PR #%s closed without merge)",
                shortcode,
                pr_number,
            )
        elif status == "merged":
            state.mark_merged(
                shortcode,
                caption_digest=decision.get("captionHash"),
                now=now_iso,
            )
            changed = True
            logger.info(
                "Marked %s merged (review PR #%s merged; no more status polling)",
                shortcode,
                pr_number,
            )
    if changed:
        state_store.save(state)


def _base_recipes_for_publish(
    settings: Settings,
    local_recipes: list[Recipe],
    publisher: Any | None,
    *,
    dry_run: bool,
    logger: logging.Logger,
) -> list[Recipe]:
    """Use the latest base-branch recipe data so stale checkouts never overwrite main.

    Falls back to the local file for dry-run/injected publishers or an empty repo.
    """
    if dry_run or publisher is None:
        return local_recipes
    fetch = getattr(publisher, "fetch_file_content", None)
    if not callable(fetch):
        return local_recipes
    data_path = _data_path_for_pr(settings)
    content = fetch(data_path, ref=settings.github_base_branch)
    if content is None:
        return local_recipes
    try:
        remote_recipes = parse_recipes_text(content)
    except DataValidationError as exc:
        raise DataValidationError(
            f"Remote {data_path} on {settings.github_base_branch} is invalid: {exc}"
        ) from exc
    logger.info(
        "Loaded %d recipe(s) from %s/%s as review base",
        len(remote_recipes),
        settings.github_base_branch,
        data_path,
    )
    return remote_recipes


def _build_live_inputs(
    settings: Settings,
    *,
    category_definitions: list[dict[str, str]],
    dry_run: bool,
    ai: Any | None,
    media: Any | None,
    publisher: ReviewPublisher | None,
    need_media: bool,
) -> tuple[Any, Any, ReviewPublisher | None]:
    if not dry_run:
        settings.require_live_config(
            need_ai=ai is None,
            need_media=need_media and media is None,
            need_github=publisher is None,
        )
    if ai is None:
        if dry_run:
            ai = HeuristicAI(category_definitions)
        else:
            ai = AIClient(
                base_url=settings.ai_base_url,
                api_key=settings.ai_api_key or "",
                model=settings.ai_model,
                category_definitions=category_definitions,
                timeout_seconds=settings.ai_timeout_seconds,
                max_attempts=settings.ai_max_attempts,
                backoff_base=settings.ai_backoff_base,
            )
    if need_media and media is None:
        if dry_run:
            media = DryRunMediaStore(
                public_media_url=settings.public_media_url,
                max_size=settings.thumbnail_max_size,
                quality=settings.thumbnail_jpeg_quality,
            )
        else:
            media = MediaUploader(
                bucket=settings.media_bucket,
                endpoint_url=settings.media_endpoint_url or "",
                access_key_id=settings.media_access_key_id or "",
                secret_access_key=settings.media_secret_access_key or "",
                region=settings.media_region,
                public_media_url=settings.public_media_url,
                max_size=settings.thumbnail_max_size,
                quality=settings.thumbnail_jpeg_quality,
            )
    if publisher is None and not dry_run:
        publisher = ReviewPublisher(
            GitHubClient(
                token=settings.github_token or "",
                repository=settings.github_repository,
                api_url=settings.github_api_url,
                max_attempts=settings.github_max_attempts,
                backoff_base=settings.github_backoff_base,
            ),
            settings.github_repository,
        )
    return ai, media, publisher


def _resolve_cached_ai(
    state: Any,
    shortcode: str,
    caption: str,
    category_definitions: list[dict[str, str]],
    logger: logging.Logger,
    *,
    frames_used: bool = False,
) -> Any | None:
    cached = state.get_ai(shortcode, caption, frames_used=frames_used)
    if cached is None:
        return None
    try:
        return validate_ai_result(cached, category_definitions)
    except AIResponseError as exc:
        logger.warning("Ignoring invalid AI cache for %s: %s", shortcode, exc)
        return None


def _collect_video_frames(
    post: RawPost,
    shortcode: str,
    settings: Settings,
    frame_extractor: FrameExtractor,
    logger: logging.Logger,
) -> tuple[list[bytes], str | None]:
    """Return ``(images, transient_error)`` for a video post.

    Unavailable/short/unreadable videos and invalid frames are logged as
    warnings and return an empty list (caption-only fallback). Transient
    download failures return an error message so the caller can keep the post
    retryable. Frame count/size/JPEG-magic caps are re-enforced at this
    boundary even if the extractor misbehaves.
    """
    if not post.is_video:
        return [], None
    if not (post.video_url or post.video_path):
        logger.warning(
            "%s: video post has no video source; falling back to caption-only triage",
            shortcode,
        )
        return [], None
    try:
        extracted = frame_extractor.extract(
            video_url=post.video_url,
            video_path=post.video_path,
        )
    except VideoFramesTransientError as exc:
        return [], f"{shortcode}: video download failed: {exc}"
    except VideoFramesUnavailableError as exc:
        logger.warning(
            "%s: video frames unavailable, falling back to caption-only triage: %s",
            shortcode,
            exc,
        )
        return [], None
    except Exception as exc:
        return [], f"{shortcode}: video frame extraction failed: {exc}"

    max_frames = min(max(1, settings.video_frame_count), MAX_VIDEO_FRAME_COUNT)
    images: list[bytes] = []
    dropped = 0
    for index, frame in enumerate(extracted):
        if len(images) >= max_frames:
            dropped += len(extracted) - index
            break
        if not isinstance(frame, (bytes, bytearray)) or not frame:
            dropped += 1
            continue
        raw = bytes(frame)
        if len(raw) > MAX_FRAME_BYTES or not raw.startswith(JPEG_MAGIC):
            dropped += 1
            continue
        images.append(raw)
    if dropped:
        logger.warning(
            "%s: dropped %d unusable/oversized/capped video frame(s)",
            shortcode,
            dropped,
        )
    if not images:
        logger.warning(
            "%s: no usable video frames extracted, falling back to caption-only triage",
            shortcode,
        )
    return images, None


def run_ingest(
    settings: Settings,
    *,
    dry_run: bool = False,
    fixture_path: Path | None = None,
    source: PostSource | None = None,
    ai: Any | None = None,
    media: Any | None = None,
    publisher: ReviewPublisher | None = None,
    state_store: StateStore | None = None,
    frame_extractor: FrameExtractor | None = None,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> IngestReport:
    effective_dry_run = dry_run or fixture_path is not None
    if effective_dry_run:
        return _run_ingest_inner(
            settings,
            dry_run=dry_run,
            fixture_path=fixture_path,
            source=source,
            ai=ai,
            media=media,
            publisher=publisher,
            state_store=state_store,
            frame_extractor=frame_extractor,
            now=now,
            logger=logger,
        )
    store = state_store or StateStore(settings.state_dir)
    with store.lock():
        return _run_ingest_inner(
            settings,
            dry_run=False,
            fixture_path=None,
            source=source,
            ai=ai,
            media=media,
            publisher=publisher,
            state_store=store,
            frame_extractor=frame_extractor,
            now=now,
            logger=logger,
        )


def _run_ingest_inner(
    settings: Settings,
    *,
    dry_run: bool = False,
    fixture_path: Path | None = None,
    source: PostSource | None = None,
    ai: Any | None = None,
    media: Any | None = None,
    publisher: ReviewPublisher | None = None,
    state_store: StateStore | None = None,
    frame_extractor: FrameExtractor | None = None,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> IngestReport:
    logger = logger or logging.getLogger("resepika_pipeline")
    _, now_iso = _iso_now(now)

    if fixture_path is not None:
        # Fixture mode is always an offline preview: no network/PR/upload.
        dry_run = True

    recipes = load_recipes(settings.data_file)
    category_definitions = load_category_definitions(settings.categories_file)
    state_store = state_store or StateStore(settings.state_dir)
    state = state_store.load()

    if source is None:
        if dry_run:
            selected_fixture = fixture_path or default_fixture_path()
            logger.info("Dry-run: using offline fixture %s", selected_fixture)
            source = FixtureSource(selected_fixture)
        else:
            source = InstaloaderSource(
                profile=settings.ig_profile,
                session_file=settings.ig_session_file,
                max_posts=settings.ig_max_posts,
                state_dir=settings.state_dir,
                logger=logger,
            )

    ai_client, media_store, publisher = _build_live_inputs(
        settings,
        category_definitions=category_definitions,
        dry_run=dry_run,
        ai=ai,
        media=media,
        publisher=publisher,
        need_media=True,
    )
    if frame_extractor is None:
        frame_extractor = VideoFrameExtractor(
            frame_count=settings.video_frame_count,
            max_width=settings.video_frame_max_width,
            max_video_bytes=settings.video_max_bytes,
            download_timeout_seconds=settings.video_download_timeout_seconds,
            ffmpeg_timeout_seconds=settings.video_ffmpeg_timeout_seconds,
            logger=logger,
        )
    _reconcile_closed_prs(
        state,
        publisher,
        state_store,
        dry_run=dry_run,
        now_iso=now_iso,
        logger=logger,
    )
    recipes = _base_recipes_for_publish(
        settings, recipes, publisher, dry_run=dry_run, logger=logger
    )

    report = IngestReport(dry_run=dry_run)
    cursor = state.ingest_cursor if isinstance(state.ingest_cursor, dict) else {}
    existing_ids = {recipe.id for recipe in recipes}
    handled: set[str] = set(existing_ids)
    candidate_digests: dict[str, str] = {}

    for post in source.iter_posts(cursor=cursor):
        shortcode = post.shortcode
        caption = (post.caption or "").strip()
        if not caption:
            report.skipped.append(("empty_caption", shortcode))
            continue
        if shortcode in existing_ids:
            report.skipped.append(("existing", shortcode))
            continue
        if shortcode in handled:
            report.skipped.append(("duplicate", shortcode))
            continue
        if state.is_processed(shortcode):
            report.skipped.append(("state", shortcode))
            continue
        handled.add(shortcode)

        digest = compute_caption_hash(caption)
        images: list[bytes] = []
        frames_used = False
        has_video_source = bool(
            post.is_video and (post.video_url or post.video_path)
        )
        ai_result = None
        if has_video_source:
            # A vision cache hit avoids downloading/extracting the video again.
            ai_result = _resolve_cached_ai(
                state,
                shortcode,
                caption,
                category_definitions,
                logger,
                frames_used=True,
            )
        if ai_result is None:
            if post.is_video:
                images, transient_message = _collect_video_frames(
                    post, shortcode, settings, frame_extractor, logger
                )
                if transient_message is not None:
                    logger.error(transient_message)
                    report.errors.append(transient_message)
                    report.transient_errors.append(transient_message)
                    continue
                frames_used = bool(images)
            if not frames_used:
                ai_result = _resolve_cached_ai(
                    state,
                    shortcode,
                    caption,
                    category_definitions,
                    logger,
                    frames_used=False,
                )
        if ai_result is None and post.ai_result is not None:
            try:
                ai_result = validate_ai_result(post.ai_result, category_definitions)
            except AIResponseError as exc:
                message = f"{shortcode}: invalid fixture AI result: {exc}"
                logger.error(message)
                report.errors.append(message)
                continue
        if ai_result is None:
            try:
                ai_result = ai_client.triage(
                    caption,
                    shortcode=shortcode,
                    images=images or None,
                )
            except AIError as exc:
                message = f"{shortcode}: AI triage failed: {exc}"
                logger.error(message)
                report.errors.append(message)
                report.transient_errors.append(message)
                continue
            state.put_ai(
                shortcode,
                caption,
                ai_result.to_dict(),
                now=now_iso,
                frames_used=frames_used,
            )
            _save_live(state_store, state, dry_run)

        reject_reason = _rejection_reason(ai_result, settings)

        if reject_reason:
            report.rejected.append(
                RejectedItem(
                    shortcode=shortcode,
                    title=ai_result.title,
                    confidence=ai_result.confidence,
                    reason=reject_reason,
                )
            )
            logger.info("Rejected %s: %s", shortcode, reject_reason)
            if not dry_run:
                state.mark_rejected(
                    shortcode,
                    digest,
                    reject_reason,
                    now=now_iso,
                    kind="ingest",
                    confidence=ai_result.confidence,
                )
                state_store.save(state)
            continue

        image_bytes = post.image_bytes
        if image_bytes is None:
            if post.image_url and looks_like_video_url(post.image_url):
                message = f"{shortcode}: cover URL is a video file; skipping"
                logger.error(message)
                report.errors.append(message)
                if not dry_run:
                    state.mark_rejected(
                        shortcode,
                        digest,
                        message,
                        now=now_iso,
                        kind="ingest",
                        confidence=ai_result.confidence,
                    )
                    state_store.save(state)
                continue
            try:
                image_bytes = source.fetch_image(post)
            except CoverImageUnavailableError as exc:
                message = f"{shortcode}: cover/image unavailable: {exc}"
                logger.error(message)
                report.errors.append(message)
                if not dry_run:
                    state.mark_rejected(
                        shortcode,
                        digest,
                        message,
                        now=now_iso,
                        kind="ingest",
                        confidence=ai_result.confidence,
                    )
                    state_store.save(state)
                continue
            except Exception as exc:
                message = f"{shortcode}: cover/image fetch failed: {exc}"
                logger.warning(message)
                report.errors.append(message)
                report.transient_errors.append(message)
                continue
        stored: StoredMedia
        if image_bytes is None:
            if dry_run and post.image_url and not looks_like_video_url(
                post.image_url
            ):
                plan = getattr(media_store, "plan", None)
                if callable(plan):
                    stored = plan(shortcode)
                else:
                    key = build_image_key(shortcode)
                    stored = StoredMedia(
                        key=key,
                        url=build_public_url(settings.public_media_url, key),
                        content=b"",
                        uploaded=False,
                    )
            else:
                deterministic_missing = not post.image_url or looks_like_video_url(
                    post.image_url
                )
                message = f"{shortcode}: no cover/image available; skipping"
                logger.error(message)
                report.errors.append(message)
                if not deterministic_missing:
                    report.transient_errors.append(message)
                if not dry_run and deterministic_missing:
                    state.mark_rejected(
                        shortcode,
                        digest,
                        message,
                        now=now_iso,
                        kind="ingest",
                        confidence=ai_result.confidence,
                    )
                    state_store.save(state)
                continue
        else:
            try:
                stored = media_store.upload(shortcode, image_bytes)
            except ImageDependencyError as exc:
                message = f"{shortcode}: image processor unavailable: {exc}"
                logger.error(message)
                report.errors.append(message)
                report.transient_errors.append(message)
                continue
            except ImageProcessingError as exc:
                message = f"{shortcode}: media image invalid: {exc}"
                logger.error(message)
                report.errors.append(message)
                if not dry_run:
                    state.mark_rejected(
                        shortcode,
                        digest,
                        message,
                        now=now_iso,
                        kind="ingest",
                        confidence=ai_result.confidence,
                    )
                    state_store.save(state)
                continue
            except Exception as exc:
                message = f"{shortcode}: media upload failed: {exc}"
                logger.error(message)
                report.errors.append(message)
                report.transient_errors.append(message)
                continue

        recipe = build_candidate_recipe(
            shortcode=shortcode,
            caption=caption,
            ai_result=ai_result,
            thumbnail_url=stored.url,
            created_at=post.date_utc,
        )
        item = ReviewItem(
            shortcode=shortcode,
            title=recipe.title,
            thumbnail_url=recipe.thumbnailUrl,
            categories=list(recipe.categories),
            ingredients=list(recipe.ingredients),
            confidence=ai_result.confidence,
            reason=ai_result.reason,
            post_url=recipe.postUrl,
        )
        report.candidates.append(recipe)
        report.candidate_items.append(item)
        candidate_digests[shortcode] = digest
        logger.info(
            "%s %s -> %s (%s)",
            "Would add" if dry_run else "Prepared",
            shortcode,
            recipe.title,
            ", ".join(recipe.categories) or "no category",
        )

    if report.candidates:
        new_recipes = report.candidates + recipes
        new_content = serialize_recipes(new_recipes)
        data_path = _data_path_for_pr(settings)
        pr_title = f"feat(pipeline): add {len(report.candidates)} candidate recipe(s)"
        pr_body = build_ingest_pr_body(
            report.candidate_items,
            profile=settings.ig_profile,
            data_file=data_path,
        )
        branch = build_review_branch(
            settings.github_review_branch_prefix, "ingest", new_content
        )
        report.pr_title = pr_title
        report.pr_body = pr_body
        report.branch = branch

        if dry_run:
            report.planned_content = new_content
        else:
            original_candidate_items = list(report.candidate_items)
            included_candidate_ids: list[set[str]] = [
                {recipe.id for recipe in report.candidates}
            ]
            rendered_metadata: dict[str, str] = {}

            def rebase_ingest(
                read_base_file,
                *,
                _data_path: str = data_path,
                _candidates: list[Recipe] = list(report.candidates),
                _fallback_recipes: list[Recipe] = recipes,
            ) -> dict[str, str]:
                remote_text = read_base_file(_data_path)
                base_recipes = (
                    parse_recipes_text(remote_text)
                    if remote_text is not None
                    else _fallback_recipes
                )
                present_ids = {base_recipe.id for base_recipe in base_recipes}
                additions = [
                    candidate
                    for candidate in _candidates
                    if candidate.id not in present_ids
                ]
                included_candidate_ids[0] = {
                    candidate.id for candidate in additions
                }
                return {_data_path: serialize_recipes(additions + base_recipes)}

            def render_ingest(final_files: dict[str, str]) -> tuple[str, str, str]:
                included = included_candidate_ids[0]
                items = [
                    item
                    for item in original_candidate_items
                    if item.shortcode in included
                ]
                title = f"feat(pipeline): add {len(items)} candidate recipe(s)"
                body = build_ingest_pr_body(
                    items,
                    profile=settings.ig_profile,
                    data_file=data_path,
                )
                rendered_metadata["title"] = title
                rendered_metadata["body"] = body
                return title, title, body

            try:
                result = publisher.open_review_pr(
                    base_branch=settings.github_base_branch,
                    branch_name=branch,
                    commit_message=pr_title,
                    pr_title=pr_title,
                    pr_body=pr_body,
                    files={data_path: new_content},
                    rebase_files=rebase_ingest,
                    render_review=render_ingest,
                )
            except NoReviewChangesError as exc:
                logger.info("Review PR not needed for ingest: %s", exc)
                report.candidates.clear()
                report.candidate_items.clear()
                report.pr_title = None
                report.pr_body = None
                report.branch = None
            else:
                report.pull_request = result
                report.branch = result.branch
                if rendered_metadata:
                    report.pr_title = rendered_metadata.get("title", pr_title)
                    report.pr_body = rendered_metadata.get("body", pr_body)
                included_ids = included_candidate_ids[0]
                report.candidates = [
                    recipe
                    for recipe in report.candidates
                    if recipe.id in included_ids
                ]
                included_shortcodes = {
                    recipe.id for recipe in report.candidates
                }
                report.candidate_items = [
                    item
                    for item in report.candidate_items
                    if item.shortcode in included_shortcodes
                ]
                for recipe in report.candidates:
                    state.mark_pr_opened(
                        recipe.id,
                        candidate_digests[recipe.id],
                        pr_url=result.html_url,
                        branch=result.branch,
                        kind="ingest",
                        now=now_iso,
                        pr_number=result.number,
                    )
                state_store.save(state)
                logger.info(
                    "Opened review PR #%s: %s", result.number, result.html_url
                )

    if not dry_run and not report.transient_errors:
        scan_cursor = getattr(source, "last_scan_cursor", None)
        if isinstance(scan_cursor, dict):
            state.ingest_cursor = {
                **state.ingest_cursor,
                **scan_cursor,
                "profile": settings.ig_profile,
                "last_successful_scan_at": now_iso,
            }
            state_store.save(state)

    return report


def run_enrich_existing(
    settings: Settings,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    ai: Any | None = None,
    publisher: ReviewPublisher | None = None,
    state_store: StateStore | None = None,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> EnrichReport:
    if dry_run:
        return _run_enrich_existing_inner(
            settings,
            dry_run=True,
            limit=limit,
            ai=ai,
            publisher=publisher,
            state_store=state_store,
            now=now,
            logger=logger,
        )
    store = state_store or StateStore(settings.state_dir)
    with store.lock():
        return _run_enrich_existing_inner(
            settings,
            dry_run=False,
            limit=limit,
            ai=ai,
            publisher=publisher,
            state_store=store,
            now=now,
            logger=logger,
        )


def _run_enrich_existing_inner(
    settings: Settings,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    ai: Any | None = None,
    publisher: ReviewPublisher | None = None,
    state_store: StateStore | None = None,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> EnrichReport:
    logger = logger or logging.getLogger("resepika_pipeline")
    _, now_iso = _iso_now(now)

    recipes = load_recipes(settings.data_file)
    category_definitions = load_category_definitions(settings.categories_file)
    state_store = state_store or StateStore(settings.state_dir)
    state = state_store.load()

    ai_client, _, publisher = _build_live_inputs(
        settings,
        category_definitions=category_definitions,
        dry_run=dry_run,
        ai=ai,
        media=None,
        publisher=publisher,
        need_media=False,
    )
    _reconcile_closed_prs(
        state,
        publisher,
        state_store,
        dry_run=dry_run,
        now_iso=now_iso,
        logger=logger,
    )
    recipes = _base_recipes_for_publish(
        settings, recipes, publisher, dry_run=dry_run, logger=logger
    )

    limit_value = settings.enrich_limit if limit is None else limit
    max_items = limit_value if limit_value and limit_value > 0 else None

    report = EnrichReport(dry_run=dry_run)
    changed: dict[str, Recipe] = {}
    changed_digests: dict[str, str] = {}
    changed_order: list[str] = []
    considered = 0

    for recipe in recipes:
        needs_title = not recipe.title.strip()
        needs_categories = not recipe.categories
        needs_ingredients = not recipe.ingredients
        if not (needs_title or needs_categories or needs_ingredients):
            continue
        caption = recipe.caption.strip()
        if not caption:
            report.skipped.append(("empty_caption", recipe.id))
            continue
        digest = compute_caption_hash(caption)
        if state.is_processed(recipe.id, digest, kind="enrich"):
            report.skipped.append(("state", recipe.id))
            continue

        if max_items is not None and considered >= max_items:
            break
        considered += 1

        ai_result = _resolve_cached_ai(
            state, recipe.id, caption, category_definitions, logger
        )
        if ai_result is None:
            try:
                ai_result = ai_client.triage(
                    caption, shortcode=recipe.id, existing_title=recipe.title
                )
            except AIError as exc:
                message = f"{recipe.id}: AI enrichment failed: {exc}"
                logger.error(message)
                report.errors.append(message)
                continue
            state.put_ai(recipe.id, caption, ai_result.to_dict(), now=now_iso)
            _save_live(state_store, state, dry_run)

        reject_reason = _rejection_reason(ai_result, settings)

        if reject_reason:
            report.rejected.append(
                RejectedItem(
                    shortcode=recipe.id,
                    title=recipe.title,
                    confidence=ai_result.confidence,
                    reason=reject_reason,
                )
            )
            if not dry_run:
                state.mark_rejected(
                    recipe.id,
                    digest,
                    reject_reason,
                    now=now_iso,
                    kind="enrich",
                    confidence=ai_result.confidence,
                )
                state_store.save(state)
            continue

        proposed = replace(
            recipe,
            title=ai_result.title,
            categories=list(ai_result.meal_categories),
            ingredients=list(ai_result.ingredients),
        )
        updated = _merge_override_recipe(recipe, proposed)
        if updated == recipe:
            reject_reason = "AI tidak menghasilkan kategori atau bahan baharu"
            report.rejected.append(
                RejectedItem(
                    shortcode=recipe.id,
                    title=recipe.title,
                    confidence=ai_result.confidence,
                    reason=reject_reason,
                )
            )
            if not dry_run:
                state.mark_rejected(
                    recipe.id,
                    digest,
                    reject_reason,
                    now=now_iso,
                    kind="enrich",
                    confidence=ai_result.confidence,
                )
                state_store.save(state)
            continue

        changed[recipe.id] = updated
        changed_digests[recipe.id] = digest
        changed_order.append(recipe.id)
        report.items.append(
            ReviewItem(
                shortcode=recipe.id,
                title=updated.title,
                thumbnail_url=updated.thumbnailUrl,
                categories=list(updated.categories),
                ingredients=list(updated.ingredients),
                confidence=ai_result.confidence,
                reason=ai_result.reason,
                post_url=updated.postUrl,
            )
        )
        logger.info(
            "%s %s -> categories=%s ingredients=%d",
            "Would enrich" if dry_run else "Prepared enrichment",
            recipe.id,
            ", ".join(updated.categories) or "-",
            len(updated.ingredients),
        )

    report.updated_recipes = [changed[recipe_id] for recipe_id in changed_order]
    if changed_order:
        new_recipes = [changed.get(recipe.id, recipe) for recipe in recipes]
        new_content = serialize_recipes(new_recipes)
        data_path = _data_path_for_pr(settings)
        pr_title = f"chore(pipeline): enrich {len(changed_order)} existing recipe(s)"
        pr_body = build_enrich_pr_body(report.items, data_file=data_path)
        branch = build_review_branch(
            settings.github_review_branch_prefix, "enrich", new_content
        )
        report.pr_title = pr_title
        report.pr_body = pr_body
        report.branch = branch

        if dry_run:
            report.planned_content = new_content
        else:
            updated_by_id = {recipe.id: recipe for recipe in report.updated_recipes}
            original_items_by_id = {item.shortcode: item for item in report.items}
            included_enrich_ids: list[set[str]] = [set(changed_order)]
            included_enrich_recipes: list[dict[str, Recipe]] = [{}]
            rendered_metadata: dict[str, str] = {}
            rendered_items: list[list[ReviewItem]] = []

            def rebase_enrich(
                read_base_file,
                *,
                _data_path: str = data_path,
                _updated_by_id: dict[str, Recipe] = updated_by_id,
                _fallback_recipes: list[Recipe] = recipes,
            ) -> dict[str, str]:
                remote_text = read_base_file(_data_path)
                base_recipes = (
                    parse_recipes_text(remote_text)
                    if remote_text is not None
                    else _fallback_recipes
                )
                merged_recipes: list[Recipe] = []
                included: set[str] = set()
                included_merged: dict[str, Recipe] = {}
                for base_recipe in base_recipes:
                    proposed = _updated_by_id.get(base_recipe.id)
                    if proposed is None:
                        merged_recipes.append(base_recipe)
                        continue
                    merged = _merge_override_recipe(base_recipe, proposed)
                    if merged != base_recipe:
                        included.add(base_recipe.id)
                        included_merged[base_recipe.id] = merged
                    merged_recipes.append(merged)
                included_enrich_ids[0] = included
                included_enrich_recipes[0] = included_merged
                return {_data_path: serialize_recipes(merged_recipes)}

            def render_enrich(final_files: dict[str, str]) -> tuple[str, str, str]:
                included = included_enrich_ids[0]
                merged_map = included_enrich_recipes[0]
                items: list[ReviewItem] = []
                for recipe_id in changed_order:
                    if recipe_id not in included:
                        continue
                    recipe = merged_map.get(recipe_id)
                    original_item = original_items_by_id.get(recipe_id)
                    if recipe is None or original_item is None:
                        continue
                    items.append(
                        ReviewItem(
                            shortcode=recipe_id,
                            title=recipe.title,
                            thumbnail_url=recipe.thumbnailUrl,
                            categories=list(recipe.categories),
                            ingredients=list(recipe.ingredients),
                            confidence=original_item.confidence,
                            reason=original_item.reason,
                            post_url=recipe.postUrl,
                        )
                    )
                title = f"chore(pipeline): enrich {len(items)} existing recipe(s)"
                body = build_enrich_pr_body(items, data_file=data_path)
                rendered_metadata["title"] = title
                rendered_metadata["body"] = body
                rendered_items[:] = [items]
                return title, title, body

            try:
                result = publisher.open_review_pr(
                    base_branch=settings.github_base_branch,
                    branch_name=branch,
                    commit_message=pr_title,
                    pr_title=pr_title,
                    pr_body=pr_body,
                    files={data_path: new_content},
                    rebase_files=rebase_enrich,
                    render_review=render_enrich,
                )
            except NoReviewChangesError as exc:
                logger.info("Review PR not needed for enrichment: %s", exc)
                report.updated_recipes.clear()
                report.items.clear()
                report.pr_title = None
                report.pr_body = None
                report.branch = None
            else:
                report.pull_request = result
                report.branch = result.branch
                if rendered_metadata:
                    report.pr_title = rendered_metadata.get("title", pr_title)
                    report.pr_body = rendered_metadata.get("body", pr_body)
                included_ids = included_enrich_ids[0]
                merged_map = included_enrich_recipes[0]
                if merged_map:
                    report.updated_recipes = [
                        merged_map[recipe_id]
                        for recipe_id in changed_order
                        if recipe_id in included_ids and recipe_id in merged_map
                    ]
                else:
                    report.updated_recipes = [
                        recipe
                        for recipe in report.updated_recipes
                        if recipe.id in included_ids
                    ]
                included_shortcodes = {
                    recipe.id for recipe in report.updated_recipes
                }
                if rendered_items:
                    report.items = rendered_items[0]
                else:
                    report.items = [
                        item
                        for item in report.items
                        if item.shortcode in included_shortcodes
                    ]
                for recipe_id in changed_order:
                    if recipe_id not in included_ids:
                        continue
                    state.mark_pr_opened(
                        recipe_id,
                        changed_digests[recipe_id],
                        pr_url=result.html_url,
                        branch=result.branch,
                        kind="enrich",
                        now=now_iso,
                        pr_number=result.number,
                    )
                state_store.save(state)
                logger.info(
                    "Opened enrichment PR #%s: %s", result.number, result.html_url
                )

    return report
