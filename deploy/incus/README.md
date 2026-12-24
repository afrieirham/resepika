# Resepika pipeline on Incus (Debian/Ubuntu container)

This directory contains the systemd and environment templates for running the
Resepika ingestion pipeline inside a small Incus container named `resepika`.
The pipeline fetches new Instagram posts, triages them with AI, uploads
optimized thumbnails to R2/S3, and **opens a review PR** against `main`.
Nothing changes on the live static site until a human reviews and merges that
PR.

The container runs the service as root and keeps everything under one project
directory on the container rootfs. There is no mounted Incus volume: state is
stored in `/root/resepika/state` and backed up via Incus container snapshots.

```text
/root/resepika/                  # project dir (not a git repo)
├── repo/                        # git clone of afrieirham/resepika
├── config/pipeline.env          # env file, root:root chmod 600
└── state/                       # STATE_DIR: state.json, instagram-session, ig-cache
```

## Files

| File                        | Purpose                                                               |
| --------------------------- | --------------------------------------------------------------------- |
| `resepika-pipeline.service` | systemd oneshot service (root) running `resepika-pipeline ingest`     |
| `resepika-pipeline.timer`   | systemd timer (`Persistent=true`) that runs the service every 2 hours |
| `pipeline.env.example`      | environment template (copy to `/root/resepika/config/pipeline.env`)   |

## 1. Create the container

Run these on the Incus host:

```bash
incus launch images:debian/13 resepika
```

Ubuntu 24.04 images work the same way (`images:ubuntu/24.04`). No extra Incus
storage volume is required; state lives on the container rootfs.

## 2. Install OS packages

```bash
incus exec resepika -- bash -lc '
  apt-get update &&
  apt-get install -y --no-install-recommends \
    git python3 python3-venv python3-pip ca-certificates ffmpeg
'
```

`ffmpeg` (which includes `ffprobe`) is required for video-frame vision triage:
for video posts the pipeline temporarily downloads the video, extracts up to
`VIDEO_FRAME_COUNT` (default 6) evenly spaced JPEG frames with `ffprobe`/`ffmpeg`
and sends them with the caption to the multimodal AI endpoint. If `ffmpeg` is
missing (or a video is unreadable/too short), the pipeline logs a warning and
falls back to caption-only triage instead of failing the post. Verify with
`incus exec resepika -- ffmpeg -version` and `ffprobe -version`.

Outbound HTTPS is required to Instagram/CDN, the OpenCode Go AI endpoint, the
R2/S3 endpoint, and `api.github.com`.

## 3. Install the repository and Python package

The service runs as root inside the container (no dedicated system user) and
only reads `/root/resepika/repo`, writing state to `/root/resepika/state`.

```bash
incus exec resepika -- bash -lc '
  mkdir -p /root/resepika/config /root/resepika/state &&
  chmod 700 /root/resepika /root/resepika/config /root/resepika/state &&
  git clone https://github.com/afrieirham/resepika.git /root/resepika/repo &&
  cd /root/resepika/repo &&
  python3 -m venv pipeline/.venv &&
  pipeline/.venv/bin/pip install --upgrade pip &&
  pipeline/.venv/bin/pip install -r pipeline/requirements.txt &&
  pipeline/.venv/bin/pip install -e ./pipeline
'
```

Verify the CLI is available:

```bash
incus exec resepika -- /root/resepika/repo/pipeline/.venv/bin/resepika-pipeline --help
```

> `/root/resepika/repo` is the git clone and source of `data/recipes.json` used
> to deduplicate posts and enrich existing recipes. After merging a pipeline PR,
> pull the latest `main` in the container
> (`git -C /root/resepika/repo pull --ff-only origin main`) so the next run sees
> the merged data. Site deployment remains a separate static build of the repo.

## 4. Configure secrets (`/root/resepika/config/pipeline.env`)

Copy the example and fill in real values. Keep the file out of git.

```bash
incus file push deploy/incus/pipeline.env.example resepika/root/resepika/config/pipeline.env
# Edit on the host via incus file pull/push, or inside the container, then:
incus exec resepika -- chown root:root /root/resepika/config/pipeline.env
incus exec resepika -- chmod 600 /root/resepika/config/pipeline.env
```

`pipeline.env.example` documents every variable:

- **Paths**: `RESEPIKA_REPO_ROOT=/root/resepika/repo`, optional
  `RESEPIKA_DATA_FILE`/`RESEPIKA_CATEGORIES_FILE` overrides, and
  `STATE_DIR=/root/resepika/state`.
- **OpenCode Go / AI**: `AI_BASE_URL` (default
  `https://opencode.ai/inference/go/v1`), `AI_API_KEY`, `AI_MODEL` (plain API
  model id, default `deepseek-v4.1-flash`; a legacy `opencode-go/` prefix is
  stripped), retry/confidence settings. The pipeline sends the required
  `x-opencode-session` header automatically (stable per client run). If
  upgrading an existing container, update `AI_BASE_URL` and `AI_MODEL` in
  `/root/resepika/config/pipeline.env` to these values (the old `/go/v1` path
  returns HTTP 405).
- **Instagram**: `IG_PROFILE`, `IG_SESSION_FILE`, optional `IG_MAX_POSTS`
  (raw-feed cap for explicit backfill/safety; `0`/unset = no cap — normal runs
  use the incremental state cursor).
- **R2/S3**: `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
  `R2_BUCKET`, `R2_REGION`, `PUBLIC_MEDIA_URL` (plus `S3_*` aliases). Make the
  bucket publicly readable on `PUBLIC_MEDIA_URL`; thumbnails are uploaded to
  the deterministic key `instagram/<shortcode>.jpg`. `PUBLIC_MEDIA_URL` must be
  an `https://` URL (a bare host defaults to `https://`; trailing slashes are
  stripped; non-https schemes fail fast) so candidate thumbnail URLs are always
  absolute.
- **Video-frame triage**: `VIDEO_FRAME_COUNT=6` (max 8), `VIDEO_FRAME_MAX_WIDTH=768`
  (px), `VIDEO_MAX_BYTES=157286400` (150 MiB cap on temporary video download),
  `VIDEO_DOWNLOAD_TIMEOUT_SECONDS=30` (socket timeout plus wall-clock deadline
  checked between streamed chunks; a slow-trickle stream aborts at worst one
  socket read timeout late), `VIDEO_FFMPEG_TIMEOUT_SECONDS=30` (total budget
  for `ffprobe` + all extracted frames for one video).
  Downloaded videos and extracted frames live only in a temporary directory and
  are deleted immediately; they are never uploaded to R2 or committed to the
  repo. Frames are scaled JPEGs (~80 quality) capped at 2 MiB each. If a
  specific video is permanently too slow or too large for these limits, the
  transient failure holds the ingest cursor until you raise the env limit (or
  handle that post in `state.json`).
- **GitHub**: `GITHUB_TOKEN` (fine-grained token with **Contents: Read and
  write** and **Pull requests: Read and write**), `GITHUB_REPOSITORY`
  (`owner/repo`), `GITHUB_BASE_BRANCH=main`, `GITHUB_REVIEW_BRANCH_PREFIX=pipeline`.
- **State**: `STATE_DIR=/root/resepika/state` on the container rootfs.

The environment file is owned by root with mode `600`; systemd loads it
(`EnvironmentFile=`) for the root-run service. To edit it, pull it to your
workstation, change values, push it back, and re-apply `chown root:root` and
`chmod 600`.

Enable branch protection on `main` (require PR review) for defense in depth. The
pipeline code only creates `refs/heads/pipeline/...` review branches via the
GitHub API and never pushes directly to `main`.

### Create the Instagram session (interactive, once)

The Instaloader session is a secret too; store it in `/root/resepika/state` with
mode `600`. This command runs directly as root in the container, prompts for
the Instagram password and 2FA code, then saves the session:

```bash
incus exec resepika -- env \
  IG_PROFILE=khairulaming \
  IG_SESSION_FILE=/root/resepika/state/instagram-session \
  /root/resepika/repo/pipeline/.venv/bin/python -c '
import os, instaloader
loader = instaloader.Instaloader()
loader.interactive_login(os.environ["IG_PROFILE"])
loader.save_session_to_file(os.environ["IG_SESSION_FILE"])
' &&
incus exec resepika -- chmod 600 /root/resepika/state/instagram-session
```

If the session is missing or expired, live runs fail to fetch Instagram posts
and log a warning/error; repeat this step to refresh it. Dry-run/fixture mode
never needs the session.

## 5. Install systemd units and enable the timer

Inside the container, symlink the systemd units from the repo checkout into
`/etc/systemd/system` (instead of copying them) so `git pull` updates the unit
files in place:

```bash
incus exec resepika -- bash -lc '
  ln -sf /root/resepika/repo/deploy/incus/resepika-pipeline.service /etc/systemd/system/resepika-pipeline.service &&
  ln -sf /root/resepika/repo/deploy/incus/resepika-pipeline.timer /etc/systemd/system/resepika-pipeline.timer &&
  systemctl daemon-reload &&
  systemctl enable --now resepika-pipeline.timer
'
incus exec resepika -- systemctl list-timers resepika-pipeline.timer --no-pager
```

Because the units are symlinked into the checkout, run
`systemctl daemon-reload` (e.g.
`incus exec resepika -- systemctl daemon-reload`) after
`git -C /root/resepika/repo pull --ff-only origin main` changes the unit files
so systemd picks up the updated definitions.

The timer uses `Persistent=true`, so a missed run while the container was
stopped is executed when it comes back.

## 6. Run, enrich and inspect logs

The service is `Type=oneshot` and runs as root. Manual run through systemd
(uses `/root/resepika/config/pipeline.env`):

```bash
incus exec resepika -- systemctl start resepika-pipeline.service
incus exec resepika -- systemctl status resepika-pipeline.service --no-pager
incus exec resepika -- journalctl -u resepika-pipeline.service -n 150 --no-pager
incus exec resepika -- journalctl -u resepika-pipeline.timer -n 50 --no-pager
incus exec resepika -- journalctl -u resepika-pipeline.service -f
```

Offline dry-run preview (no network, uploads, PR, data or state writes; uses the
bundled fixture and local image optimization):

```bash
incus exec resepika -- env \
  RESEPIKA_REPO_ROOT=/root/resepika/repo \
  STATE_DIR=/root/resepika/state \
  /root/resepika/repo/pipeline/.venv/bin/resepika-pipeline dry-run
```

Manual enrichment run (opens a separate review PR for existing recipes missing
categories/ingredients; default batch `ENRICH_LIMIT=25`, use `--limit 0` for
all, or `--dry-run` to preview offline):

```bash
incus exec resepika -- systemd-run \
  --unit=resepika-enrich-$(date +%s) --collect \
  --property=WorkingDirectory=/root/resepika/repo \
  --property=EnvironmentFile=/root/resepika/config/pipeline.env \
  /root/resepika/repo/pipeline/.venv/bin/resepika-pipeline enrich-existing --limit 25
incus exec resepika -- journalctl -u 'resepika-enrich-*' -n 100 --no-pager
```

To update the pipeline code or units, pull the repo in `/root/resepika/repo`,
reinstall dependencies if needed
(`/root/resepika/repo/pipeline/.venv/bin/pip install -r /root/resepika/repo/pipeline/requirements.txt -e /root/resepika/repo/pipeline`),
and run `systemctl daemon-reload` if the symlinked unit files changed.

> The first live run with no cursor scans the full feed history and may take
> longer than a normal incremental run; the unit currently has
> `TimeoutStartSec=900`. Each video post can add up to roughly
> `VIDEO_DOWNLOAD_TIMEOUT_SECONDS + VIDEO_FFMPEG_TIMEOUT_SECONDS` (~60s typical,
> ~90s worst-case including one socket read timeout) before AI triage, so a
> modest video backfill can exceed 900s. For a large initial backlog, raise
> `TimeoutStartSec` in the service unit or run the first backfill manually with
> a suitable `IG_MAX_POSTS`/`--max-posts` limit, then unset/raise the cap for a
> complete scan.

## 7. Review PR workflow (publication gate)

1. The timer runs `resepika-pipeline ingest` as root. New image and video posts
   with captions that are not already in `data/recipes.json` and not recorded in
   `/root/resepika/state/state.json` are sent to AI triage. Video posts still use
   their cover/still image for the card thumbnail, and their actual video
   (`post.video_url`) is temporarily downloaded via a bounded HTTP stream (size
   cap `VIDEO_MAX_BYTES`, wall-clock deadline `VIDEO_DOWNLOAD_TIMEOUT_SECONDS`),
   sampled with `ffmpeg` into up to `VIDEO_FRAME_COUNT` (default 6) evenly spaced
   JPEG frames (10%–90% of duration, fewer for very short clips, max
   `VIDEO_FRAME_MAX_WIDTH` (default 768px) wide, ~80 quality), sent with the
   caption to multimodal AI triage, and deleted
   immediately afterward (Instaloader keeps `download_videos=False`; videos are
   never persisted in R2 or the repo). Missing/short/unreadable videos log a
   warning and fall back to caption-only triage; transient video download errors
   keep the post retryable and hold the cursor. An incremental cursor in
   `/root/resepika/state/state.json` (`ingest_cursor`) scans newest-first only
   until the last successful boundary (pinned posts, deleted boundaries and
   profile changes handled; first run scans full history; cursor advances after
   a scan with no transient errors, while deterministic bad-media posts are
   recorded rejected and transient errors retry from the previous boundary).
   `IG_MAX_POSTS`/`--max-posts` is only an optional safety/backfill cap
   (`0`/unset = no cap); a capped partial scan does not advance the cursor.
2. Obvious non-recipes/low-confidence posts are recorded as `rejected` in
   `/root/resepika/state/state.json`; they are skipped on future runs.
3. Accepted posts get an optimized JPEG thumbnail uploaded to
   `instagram/<shortcode>.jpg` (public URL from `PUBLIC_MEDIA_URL`), a candidate
   recipe object matching the static schema, and a new commit on a
   `pipeline/ingest-...` branch.
4. A PR is opened against `main` with a table showing **shortcode / thumbnail /
   title / AI categories / confidence / reason**. Nothing is live yet.
5. Review the PR. Delete any candidate object you reject from
   `data/recipes.json` on that PR branch (and commit), or simply close the PR.
   Merge only when the remaining candidates look right.
6. After merge, pull `main` into `/root/resepika/repo` and deploy the static site
   as usual. Candidates opened/closed in state will not be proposed again unless
   you remove their entries from `/root/resepika/state/state.json` (back it up
   first).

`enrich-existing` follows the same review gate for existing recipes, preserving
any non-empty manual categories/ingredients/title and caching AI results by
shortcode + caption hash (caption-only). Video ingest results use the same key
with a `:frames` modality suffix; video bytes are not hashed, and a caption-only
fallback cannot overwrite a vision-cached result.

## 8. Backup and troubleshooting

- State lives in `/root/resepika/state` on the container rootfs (there is no
  mounted Incus volume). Back up the container before clearing state or
  rebuilding, e.g. `incus snapshot create resepika backup-$(date +%Y%m%d)` (or
  copy `/root/resepika/state` out of the container). Losing state causes old
  rejected posts to be proposed again.
- `journalctl -u resepika-pipeline.service` shows per-post rejections, uploads,
  errors and the opened PR URL.
- If a live run reports missing environment variables, check
  `/root/resepika/config/pipeline.env` values and permissions.
- If image optimization fails, verify Pillow is installed in
  `/root/resepika/repo/pipeline/.venv`
  (`/root/resepika/repo/pipeline/.venv/bin/pip install -r /root/resepika/repo/pipeline/requirements.txt`).
- If logs say video frames are unavailable and triage falls back to caption-only,
  verify `ffmpeg`/`ffprobe` are installed (`apt-get install -y ffmpeg`) and check
  the warning for the specific video (missing URL, too large, short, or
  unreadable); transient download failures are retried automatically on the next
  run because they do not advance the cursor.
- Never commit `/root/resepika/config/pipeline.env`, Instagram session files, or
  AI/R2/GitHub credentials; only `pipeline.env.example` belongs in the repository.
