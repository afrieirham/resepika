# Resepika data schema

The static site ships its recipe data in [`data/recipes.json`](../data/recipes.json)
(400 migrations from the original `src/data.ts` collection). There is no
database or runtime backend: Next.js imports the JSON at build time via
[`src/data.ts`](../src/data.ts) and exports a static site. `V2.md` is kept only
as a historical spec and is not implemented.

## Recipe object

```json
{
  "id": "DQs-8VdExBg",
  "title": "Kopi Kampung Tarik, Air Sirap Kenduri Balang, Air Buah Sparkling",
  "postUrl": "https://www.instagram.com/p/DQs-8VdExBg/",
  "thumbnailUrl": "https://storage.resepika.com/...jpg",
  "caption": "Musim kahwin akan tiba...",
  "createdAt": null,
  "categories": [],
  "ingredients": []
}
```

| Field          | Type           | Required | Notes                                                                                                                                                                                         |
| -------------- | -------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`           | string         | yes      | Stable id. Instagram shortcode parsed from `postUrl` (`/p/`, `/reel/`, `/reels/`, `/tv/`, including `/<username>/p/<shortcode>/` URLs); otherwise deterministic `url-<sha256(postUrl)[:12]>`. |
| `title`        | string         | yes      | Display title (manual/editorial for existing recipes; AI-generated for new candidates).                                                                                                       |
| `postUrl`      | string         | yes      | Original Instagram post URL.                                                                                                                                                                  |
| `thumbnailUrl` | string         | yes      | Absolute `https://` static card image URL. Existing recipes use `https://storage.resepika.com/...`; pipeline uploads deterministic `instagram/<shortcode>.jpg` key below `PUBLIC_MEDIA_URL` (normalized so bare hosts default to `https://`). |
| `caption`      | string         | yes      | Full Instagram caption. May be empty for legacy entries; captions are kept intact and indexed for search.                                                                                     |
| `createdAt`    | string \| null | no       | ISO-8601 UTC timestamp when known (new pipeline candidates from Instaloader `date_utc`); `null` for existing migrated recipes where the date is unknown.                                      |
| `categories`   | string[]       | yes      | Zero or more controlled meal-category ids from `data/categories.json` (see below). Empty for the initial 400 migrated recipes until enrichment runs.                                          |
| `ingredients`  | string[]       | yes      | Ingredient strings (deduplicated, trimmed). Empty for existing migrated recipes until enrichment runs.                                                                                        |

`src/types.ts` defines the matching `Resepi` / `Recipe` TypeScript types and
`MealCategoryId`. The app treats unknown category ids gracefully, while the
pipeline drops ids outside the controlled list.

## Meal categories (shared by TS and Python)

[`data/categories.json`](../data/categories.json) is the single shared source
for category ids and labels. It is imported by `src/lib/categories.ts` and
`src/lib/search.ts` for search/filter helpers (category filter UI is
intentionally hidden for now pending later frontend work) and loaded by the
Python pipeline to validate AI output.

| Id          | Label          | Typical use                                              |
| ----------- | -------------- | -------------------------------------------------------- |
| `breakfast` | Sarapan        | Breakfast dishes                                         |
| `main`      | Hidangan Utama | Main courses (rice, noodles, chicken, meat, fish, soups) |
| `side`      | Lauk Sampingan | Side dishes, sambal, vegetables, kerabu                  |
| `snack`     | Snek           | Snacks, fritters, crackers                               |
| `dessert`   | Pencuci Mulut  | Cakes, kuih, puddings, sweet desserts                    |
| `drink`     | Minuman        | Drinks, coffee, tea, juices                              |

To add a category, update `data/categories.json` (id + label), this document
and the TypeScript union in `src/types.ts`. The pipeline reads ids from the JSON
file and will accept labels case-insensitively, mapping them to ids.

## Search and filter behaviour

- `src/lib/search.ts` builds a MiniSearch index over `title` (boost 4),
  `ingredients` (2), `categories` (2) and `caption` (1), with prefix + fuzzy
  (0.2) matching and AND-combined query terms. Input is debounced by 300 ms.
- Category filter helpers remain in `src/lib/search.ts` (`getAvailableCategoryIds`,
  `filterByCategories`, `hasSelectedCategory`) and category data stays indexed,
  but category pills/chips and caption snippets are intentionally hidden from
  `List.tsx` for now (deferred frontend work); the page keeps the original
  `main` card/list layout while search continues to cover caption, ingredients
  and categories.
- `/[term]` static term routes still pre-render 49 term pages (Next reports
  52/52 static page entries including `_app`; exported HTML is 49 terms +
  index/404) using the same initial query as before (`nasi-ayam` becomes
  `nasi ayam`).

## Pipeline/AI contract

`pipeline/resepika_pipeline/ai.py` requests one JSON object from the OpenAI-
compatible chat completions endpoint:

```json
{
  "is_recipe": true,
  "confidence": 0.94,
  "reason": "Short explanation",
  "title": "Concise recipe title (required when is_recipe=true)",
  "meal_categories": ["main", "side"],
  "ingredients": ["1 ekor ayam", "2 cawan beras"]
}
```

For video posts, the pipeline temporarily downloads the actual video into a
temp directory (bounded HTTP stream with socket timeout and a wall-clock
deadline checked between chunks; `VIDEO_MAX_BYTES` default 150 MiB,
`VIDEO_DOWNLOAD_TIMEOUT_SECONDS` default 30, so slow-trickle streams abort at
worst one socket read timeout past the deadline) and extracts up to
`VIDEO_FRAME_COUNT` (default 6, max 8) evenly spaced JPEG frames from 10% to 90%
of the duration with `ffprobe` + `ffmpeg`
(`VIDEO_FRAME_MAX_WIDTH` default 768px, ~80 JPEG quality, fewer frames for very
short clips, each frame capped at 2 MiB, total extraction budget
`VIDEO_FFMPEG_TIMEOUT_SECONDS` default 30s). The OpenAI-compatible user message
becomes multimodal content: a text part with the full caption/shortcode/context
plus `image_url` parts using `data:image/jpeg;base64,...` data URLs. Temp
video/frame files are deleted immediately and videos are never uploaded to R2 or
committed to the repo. Frame count/size/JPEG-magic caps are re-enforced in the
pipeline before calling AI.
Missing/short/unreadable videos or absent `ffmpeg` log a warning and fall back
to caption-only triage. Transient video download failures (network errors,
HTTP 429/5xx/403, timeouts) are treated as transient pipeline errors: the post
is not rejected or cached and the ingest cursor is held for retry. If a specific
video is permanently too slow or too large for the configured limits, ingestion
stalls on that transient failure until `VIDEO_DOWNLOAD_TIMEOUT_SECONDS`/
`VIDEO_MAX_BYTES` are raised or the post is handled manually in state. Image
posts stay caption-only. Fixtures can provide a local `video_path` for offline
frame extraction; fixture `video_url` values are ignored so dry-run stays
offline.

Triage criteria:

- `is_recipe` is true when the post is about a dish or recipe: the dish/recipe
  is presented, named, teased, or announced as a recipe or recipe video, or the
  caption shares ingredients or cooking steps. The caption does **not** need to
  contain full ingredients or steps (for example when the recipe is in the
  video). When video frames are attached, the prompt tells the model to use both
  the caption and the frames — recipe text/ingredients/steps often appear on
  screen or in the video — while non-recipe exclusions still take priority even
  if food appears in the frames. For accepted recipes, `title` is the concise
  dish/recipe title derived from the caption and/or visible recipe evidence
  (using the dish name when given, or a concise title from the
  recipe/recipe-video announcement when no dish name is given),
  `meal_categories` uses allowed ids only when identifiable, `ingredients` are
  taken from the caption or visible frames when present (empty array otherwise),
  and `confidence` reflects confidence that the post is a recipe (low for
  non-recipes/uncertain cases).
- Non-recipe content stays rejected: product promotions/ads/giveaways/Shopee
  links, event/class announcements, store/restaurant operations, personal
  updates/vlogs/greetings, jokes/reflections, travel recaps, and other
  non-recipe posts. These exclusions take priority even if the post mentions a
  dish or ingredient (e.g. a cooking-class ad or restaurant promo naming a
  dish).

Validation/repair rules:

- The full caption is sent to the AI prompt without truncation (all caption
  text is retained as the recipe signal), with up to 8 capped video frames as
  multimodal `image_url` data URLs for video posts (frame bytes are never sent
  as text and structured JSON output/validation is unchanged).
- Responses are extracted from plain JSON, fenced JSON or surrounding prose;
  trailing commas/smart quotes are repaired when possible; single-quoted
  dict-like output falls back to `ast.literal_eval`.
- Transient HTTP failures are retried with exponential backoff up to
  `AI_MAX_ATTEMPTS`; invalid structured responses get up to `AI_MAX_ATTEMPTS`
  repair attempts (each layer has that cap and can therefore retry up to
  `AI_MAX_ATTEMPTS` times).
- `is_recipe` must be boolean-like; `confidence` is numeric and clamped to
  `0..1`; `title` is required for recipe results and whitespace-collapsed.
- `meal_categories` are validated against `data/categories.json`: labels/case
  are normalized, duplicates removed, unknown ids dropped.
- `ingredients` are normalized (bullet prefixes removed, whitespace collapsed,
  deduped case-insensitively).
- Posts are rejected if `is_recipe` is false or `confidence` is below
  `AI_MIN_RECIPE_CONFIDENCE` (default `0.5`).
- Ingest includes both image and video posts. Video posts use their cover/still
  image for the card thumbnail (Instaloader `Post.url` → `display_url`, with
  `.mp4`/non-image guards). Instaloader keeps `download_videos=False` and
  `download_video_thumbnails=False`; the pipeline itself temporarily fetches
  `Post.video_url` for frame extraction only (bounded temp download, deleted
  immediately, never persisted in R2/repo). A post with no usable cover image is
  surfaced as a per-post error rather than proposing broken media.

## Pipeline state and review gate

Location: `STATE_DIR` (default `.pipeline-state/` locally;
`/root/resepika/state` on the Incus container `resepika`, stored on the
container rootfs and backed up via Incus snapshots). `state.json`:

- Live runs hold an exclusive file lock (`state.lock` in `STATE_DIR`) across
  the run so overlapping timer/manual invocations cannot drop each other's
  decisions.
- A corrupt or structurally invalid `state.json` fails the run with a clear
  error instead of being silently replaced by an empty state.
- `seen[shortcode]` — first/last seen timestamps + caption hash.
- `decisions[shortcode]` — terminal `rejected`, `pr_opened`, `closed` or
  `merged` decisions with reason/PR/branch/caption hash. Live runs reconcile
  `pr_opened` decisions against GitHub PR status and mark unmerged closed PRs
  as `closed` and merged PRs as `merged` (stopping further status polling);
  all terminal statuses keep posts from reappearing on later runs.
- `ai_cache["<shortcode>:<sha256(caption)>"]` — cached normalized caption-only
  AI results (images, caption-only video fallback, enrichment). Video-frame
  vision results use `ai_cache["<shortcode>:<sha256(caption)>:frames"]` with
  `framesUsed: true`, so a caption-only fallback and a vision result never
  overwrite each other. Enrichment/ingest reuse the cache so unchanged captions
  do not re-call AI; editing a caption changes the hash and allows re-analysis.
  Video bytes are not hashed: shortcode + caption hash (+ `:frames` modality) is
  stable for the same video, and cached vision results skip re-downloading the
  video.
- `ingest_cursor` — incremental feed watermark:
  `boundary_shortcode`/`boundary_date_utc` (newest chronological post at the
  last successful scan), `frontier_shortcodes` (top raw feed window for
  deleted-boundary fallback), `pinned_shortcodes` (out-of-order/pinned top
  posts skipped instead of stopping early), `profile`, and
  `last_successful_scan_at`. `profile.get_posts()` is scanned newest-first and
  stops at the saved boundary; pinned/out-of-order old posts are skipped
  without stopping early, a deleted boundary falls back to the known
  frontier/date (or yields old posts for normal state-skip gates if the whole
  frontier is gone), and a cursor for a different `profile` is ignored/reset.
  The cursor advances after a scan with no transient errors. Deterministic
  no-cover/video-URL/invalid-image failures are persisted as `rejected` so the
  cursor can still advance in the same scan; missing/short/unreadable video
  frames fall back to caption-only triage (warning logged, cursor can advance);
  transient video download errors and transient fetch/AI/upload errors
  (including missing Pillow runtime dependency) keep the cursor at the previous
  boundary so the next run retries them. First run with no cursor scans full
  feed history unless the explicit `IG_MAX_POSTS`/`--max-posts` cap is set
  (`0`/unset = no cap); a capped partial scan intentionally does not advance
  the cursor (use the cap as a one-off safety limit and unset/raise it for a
  complete backfill).

The pipeline never pushes to `main`: it creates a content-addressed branch
`pipeline/<ingest|enrich>-<content digest>` via the GitHub API, commits
`data/recipes.json` there and opens a PR against `GITHUB_BASE_BRANCH` (`main`).
Transient GitHub API errors are retried with backoff, an existing open PR for
the same branch (including collision-suffixed branches) is reused, a moved base
branch triggers a commit rebuild, and a failed PR creation cleans up its
just-created branch. Files larger than the Contents API limit are fetched via
the Git blob API, and if a commit-time rebase produces no diff against the base
branch no review PR is opened. Before serialising the proposed file, the pipeline reads
`data/recipes.json` from the base branch and merges additions/enrichment against
that latest snapshot, then re-applies those changes against the exact base
commit's file content while building the review commit (rebuilding if the base
ref moves). A stale local checkout or manual categories added on `main` are
therefore never overwritten. The PR body table shows shortcode, thumbnail,
title, AI categories
(and ingredients for enrichment), confidence and reason. Nothing is published
until a human deletes rejects (if any) and merges the PR. Local `data/recipes.json`
is not modified by the pipeline run itself.
