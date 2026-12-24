# Resepika

Koleksi resepi daripada akaun Instagram [@khairulaming](https://instagram.com/khairulaming), dipaparkan dalam laman statik yang pantas.

## Features

- 400+ resepi statik dalam [`data/recipes.json`](data/recipes.json) (dimigrasi daripada `src/data.ts` tanpa kehilangan tajuk, URL, thumbnail atau kapsyen).
- Carian teks penuh di sisi klien menggunakan [MiniSearch](https://github.com/lucaong/minisearch) atas `title`, `caption`, `ingredients` dan `categories` — prefix + fuzzy, field boosting, input didebounce ~300ms.
- Penapis kategori hidangan dan chips "Semua" **belum dipaparkan di UI buat masa ini** (ditangguhkan sehingga kerja frontend seterusnya); model data `categories`, `data/categories.json`, helper carian/penapis dan sokongan pipeline dikekalkan untuk kegunaan kemudian.
- Cuplikan kapsyen pada kad resepi juga **tidak dipaparkan buat masa ini**; kapsyen penuh kekal dalam data dan masih diindeks oleh carian MiniSearch. Kad resepi kekal seperti susun atur asal `main`.
- Laluan penapis statik `/[term]` (cth. `/nasi-ayam`) masih dijana sebagai halaman statik (49 laluan term + index/404; Next melaporkan 52/52 termasuk `_app`) dengan carian MiniSearch yang sama.
- Susun atur senarai, affiliate Shopee dan popunder sedia ada dikekalkan.
- Pipeline ingestion Python (`pipeline/`) dengan AI triage multimodal (kapsyen + bingkai video), upload thumbnail ke R2/S3, gerbang semakan PR GitHub dan mod dry-run offline.
- Data kekal statik: tiada pangkalan data atau backend semasa runtime. `V2.md` disimpan sebagai spesifikasi sejarah dan **tidak** dilaksanakan.

## Tech Stack

- [Next.js 16](https://nextjs.org/) (Pages Router, static export)
- [React 19](https://react.dev/)
- [TypeScript 6](https://www.typescriptlang.org/)
- [Tailwind CSS 4](https://tailwindcss.com/)
- [MiniSearch 7](https://github.com/lucaong/minisearch)
- ESLint 10 with `eslint-config-next`
- Python 3.11+ pipeline: Instaloader, boto3, Pillow, `ffmpeg`/`ffprobe` CLI for video-frame extraction (stdlib `unittest` for tests)

## Requirements

- Node.js `^20.19.0 || ^22.13.0 || >=24.0.0`
- [pnpm](https://pnpm.io/) `12.29.0` (pinned via `packageManager` in `package.json`)
- `ffmpeg` and `ffprobe` on `PATH` for live video-frame vision triage (missing/unreadable videos log a warning and fall back to caption-only triage)

This project uses **pnpm** and commits `pnpm-lock.yaml`. Do not use bun or npm to install dependencies.

## Getting Started

Install dependencies from the frozen lockfile:

```bash
pnpm install --frozen-lockfile
```

Run the development server on [http://localhost:3000](http://localhost:3000):

```bash
pnpm dev
```

## Scripts

```bash
pnpm dev         # start Next.js dev server
pnpm build       # production build and static export to out/
pnpm start       # serve the exported out/ directory
pnpm lint        # run ESLint
pnpm typecheck   # run TypeScript checks (tsc --noEmit)
pnpm audit --audit-level high  # check dependencies for known vulnerabilities
pnpm format      # format files with Prettier
```

The app is configured with `output: "export"` in `next.config.mjs`, so `pnpm build` writes the deployable static site to `out/`.

## Data and search

- [`data/recipes.json`](data/recipes.json) holds the static recipe collection. Each recipe keeps the original `title`, `postUrl`, `thumbnailUrl`, `caption`, plus `id` (derived from the Instagram shortcode, deterministic fallback for non-Instagram URLs), `createdAt` (`null` when unknown for legacy rows), `categories` and `ingredients`.
- [`data/categories.json`](data/categories.json) defines the controlled meal-category ids/labels (`breakfast`, `main`, `side`, `snack`, `dessert`, `drink`) shared by the TypeScript UI (`src/lib/categories.ts`) and Python pipeline validation.
- [`src/data.ts`](src/data.ts) is a typed adapter re-exporting `data/recipes.json`; [`src/types.ts`](src/types.ts) contains `Resepi`/`Recipe` and `MealCategoryId`.
- Full schema, search rules and AI validation contract: [`docs/DATA_SCHEMA.md`](docs/DATA_SCHEMA.md).

## Ingestion pipeline

Python package in [`pipeline/`](pipeline/) (`resepika_pipeline`, CLI `resepika-pipeline`). It keeps the site static by never publishing directly: every run that finds accepted candidates updates `data/recipes.json` on a review branch and opens a PR for human review.

Architecture (modular files under `pipeline/resepika_pipeline/`):

| Module                   | Role                                                                                                                                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `config.py`              | Environment-driven settings (`STATE_DIR`, Instagram, AI, R2/S3, GitHub, thumbnail limits, video-frame limits)                                                                                                       |
| `instaloader_source.py`  | Instaloader feed source (post + cover URL + `video_url`; fixture source supports local `video_path`) + offline JSON fixture source                                                                                  |
| `video_frames.py`        | Bounded temporary video download + `ffprobe`/`ffmpeg` extraction of ~6 evenly spaced scaled JPEG frames; temp files deleted immediately; graceful fallback errors                                                   |
| `ai.py`                  | OpenCode Go/OpenAI-compatible chat-completions client (text or multimodal caption + `image_url` frames), JSON extraction/repair, controlled-category validation, retry/backoff; offline dry-run heuristic           |
| `storage.py`             | Pillow resize/JPEG optimization + boto3 R2/S3 upload with deterministic key `instagram/<shortcode>.jpg` and `PUBLIC_MEDIA_URL`                                                                                      |
| `models.py`              | `Recipe`/`AiResult` schema, recipe id derivation, load/serialize JSON, category defs                                                                                                                                |
| `state.py`               | Persistent `STATE_DIR/state.json` for seen/rejected/closed/pr_opened decisions + AI cache keyed by shortcode+caption hash (plus `:frames` modality marker); exclusive run lock and fail-fast corrupt-state handling |
| `github_pr.py`           | GitHub API publisher (blob/tree/commit/ref/PR), PR table body builders, branch guard that refuses pushing to `main`                                                                                                 |
| `pipeline.py` + `cli.py` | `ingest`, `enrich-existing`, `dry-run` orchestration and CLI                                                                                                                                                        |

### Commands

```bash
cd pipeline
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .

# Offline preview (no network, uploads, PR, data or state writes):
.venv/bin/resepika-pipeline dry-run
.venv/bin/resepika-pipeline ingest --dry-run --fixture fixtures/sample_posts.json
.venv/bin/resepika-pipeline enrich-existing --dry-run --limit 5

# Live runs (need env vars documented below):
.venv/bin/resepika-pipeline ingest
.venv/bin/resepika-pipeline enrich-existing --limit 25
```

Flow and review gate:

1. `ingest` reads new posts via Instaloader (`IG_PROFILE`, `IG_SESSION_FILE`, state on `STATE_DIR`), processes both image and video posts using their cover/still image for the card thumbnail, skips empty captions, existing recipe ids and shortcodes already seen/rejected/closed in state. Instaloader still uses `download_videos=False` / `download_video_thumbnails=False`; for video posts the pipeline temporarily downloads `post.video_url` via a bounded HTTP stream (size cap `VIDEO_MAX_BYTES`, timeout) into a temp directory, extracts `ffprobe`/`ffmpeg` frames, and deletes the temp files immediately (videos are never persisted in R2 or the repo). Missing/short/unreadable videos log a warning and fall back to caption-only triage; transient video download errors follow existing retry semantics (post is retried, cursor is not advanced). An incremental cursor/watermark in `state.json` (`ingest_cursor`: newest boundary shortcode/date + frontier/pinned shortcodes, reset on profile change) makes each run scan newest-first only until the last successful boundary; pinned posts and deleted boundaries are handled, first run (no cursor) scans full feed history, and the cursor advances after a scan with no transient errors (deterministic bad-media posts are recorded as rejected; transient failures keep the previous boundary and retry via state/cache).
2. AI triage accepts posts about a dish/recipe even when the caption only names, presents, teases, or announces the recipe or recipe video without full ingredients or cooking steps (the recipe may be in the video). For video posts, up to `VIDEO_FRAME_COUNT` (default 6) evenly spaced frames from 10%–90% of the clip (fewer for very short clips) are scaled to max `VIDEO_FRAME_MAX_WIDTH` (default 768px) wide JPEG ~80 quality and sent with the full caption as OpenAI-compatible multimodal user content (`text` + `image_url` `data:image/jpeg;base64,...`). The prompt tells the model to use both the caption and frames — recipe text/ingredients/steps often appear in the video — while still rejecting promos, events, personal posts, etc. Title/categories/ingredients are derived from the caption and visible recipe evidence; categories only use allowed ids when identifiable, and ingredients are captured when present (empty otherwise). It still excludes non-recipe content such as product promotions/ads/giveaways/Shopee links, event/class announcements, store/restaurant operations, personal updates/vlogs/greetings, jokes/reflections, and travel recaps even when a dish is mentioned (controlled JSON with `is_recipe`, `confidence`, `reason`, `title`, `meal_categories`, `ingredients`; invalid output is repaired/retried with backoff). Rejections are saved in state so they do not reappear.
3. Accepted posts download the image, optimize to a card-sized JPEG (Pillow), upload via boto3 to R2/S3 at `instagram/<shortcode>.jpg`, and build a candidate matching the static schema.
4. The pipeline opens a review PR against `main` on a `pipeline/ingest-...` branch (via GitHub API; never pushes directly to `main`) with a table of shortcode/thumbnail/title/AI categories/confidence/reason. **Nothing publishes until the PR is merged**; reviewers delete rejects from `data/recipes.json` on the branch or close the PR. Opened/closed/rejected decisions persist in state so posts do not reappear.
5. `enrich-existing` runs AI on existing recipes missing categories/ingredients (caption-only; existing recipes have no video URL), preserves non-empty manual overrides/categories, caches by shortcode + caption hash, and opens a separate review PR with an enrichment table. Video ingest results are cached under the same shortcode+caption hash with a `:frames` suffix so caption-only fallbacks and vision-based results never overwrite each other; the video bytes themselves are not hashed (shortcode+caption is stable for the same video). Before serialising `data/recipes.json`, both commands read the latest base-branch file from GitHub (and re-apply the changes against the exact base commit while building the review commit) so stale checkouts never overwrite newer merged recipes/manual overrides; live runs reconcile previously opened PRs to persist `closed` decisions.

### Configuration

All runtime configuration is environment based (no secrets committed; see [`deploy/incus/pipeline.env.example`](deploy/incus/pipeline.env.example)):

- `STATE_DIR` — persistent state/AI cache/session directory (default `.pipeline-state/`, gitignored).
- Path overrides: `RESEPIKA_DATA_FILE` (default `data/recipes.json`) and `RESEPIKA_CATEGORIES_FILE` (default `data/categories.json`).
- Instagram: `IG_PROFILE`, `IG_SESSION_FILE`, optional `IG_MAX_POSTS` (raw-feed cap for explicit backfill/safety only; `0`/unset = no cap, normal runs use the incremental cursor; `--max-posts` CLI override).
- AI (OpenCode Go, OpenAI-compatible): `AI_BASE_URL` (default `https://opencode.ai/inference/go/v1`; include `/v1`, pipeline appends `/chat/completions`), `AI_API_KEY`, `AI_MODEL` (plain API model id, default `deepseek-v4.1-flash`; a legacy `opencode-go/` prefix is stripped), `AI_MIN_RECIPE_CONFIDENCE`, retry/backoff vars. The pipeline sends the required `x-opencode-session` header automatically (stable per client run).
- Media R2/S3: `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_REGION`, `PUBLIC_MEDIA_URL` (`S3_*` aliases supported), `THUMBNAIL_MAX_SIZE`, `THUMBNAIL_JPEG_QUALITY`. `PUBLIC_MEDIA_URL` is normalized at startup and when building upload URLs: a bare host such as `storage.resepika.com` becomes `https://storage.resepika.com`, trailing slashes are stripped, and non-`https://` schemes, credentials, query strings or fragments fail fast with a `ConfigError`. Uploaded candidate thumbnails are therefore always absolute `https://` URLs.
- Video-frame vision triage (requires `ffmpeg`/`ffprobe` on `PATH`; live captures are temporary and deleted immediately): `VIDEO_FRAME_COUNT` (default `6`, validated `1`–`8`, values above 8 rejected), `VIDEO_FRAME_MAX_WIDTH` (default `768` px), `VIDEO_MAX_BYTES` (default `157286400` = 150 MiB temp download cap), `VIDEO_DOWNLOAD_TIMEOUT_SECONDS` (default `30`; socket timeout plus wall-clock deadline checked between streamed chunks, so a slow-trickle stream aborts after the deadline at worst one socket read timeout late), `VIDEO_FFMPEG_TIMEOUT_SECONDS` (default `30`, total budget for `ffprobe` + all extracted frames for one video). Each extracted JPEG frame is capped at 2 MiB; short clips get fewer frames (10%–90% of duration, min 0.5s spacing). Fixture posts can include an optional local `video_path` for offline frame extraction (`video_url` in fixtures is ignored to keep dry-run offline).
- GitHub: `GITHUB_TOKEN` (Contents + Pull requests read/write), `GITHUB_REPOSITORY`, `GITHUB_BASE_BRANCH=main`, `GITHUB_REVIEW_BRANCH_PREFIX=pipeline`, `GITHUB_MAX_ATTEMPTS`, `GITHUB_BACKOFF_BASE_SECONDS`.
- `ENRICH_LIMIT` — default enrichment batch size (25; `--limit 0` = all).

### Pipeline tests

Tests use Python `unittest` with mocked Instaloader/AI/R2/GitHub/ffmpeg (no real network calls). An ffmpeg integration test is skipped automatically when `ffmpeg`/`ffprobe` are absent:

```bash
cd pipeline
.venv/bin/python -m unittest discover -s tests -v
# or from the repo root:
PYTHONPATH=pipeline pipeline/.venv/bin/python -m unittest discover -s pipeline/tests -v
```

### Incus deployment

See [`deploy/incus/README.md`](deploy/incus/README.md) for the Debian/Ubuntu Incus container runbook (container `resepika`, root-run service, project dir `/root/resepika/{repo,config,state}`, no mounted volume — state on the container rootfs backed up via Incus snapshots): systemd oneshot service + timer (`Persistent=true`, units symlinked from the checkout into `/etc/systemd/system`; run `systemctl daemon-reload` after a pull changes them), OS packages (`git`, Python, `ffmpeg` for video-frame extraction), `pipeline.env` permissions (`chmod 600`), Instaloader session creation, R2/GitHub/OpenCode Go/video env vars, manual run/enrich commands, logs and the PR review workflow.

## Optional Environment Variables

- `NEXT_PUBLIC_UMAMI_WEBSITE_ID` — Umami analytics website ID injected in `src/pages/_document.tsx`.
