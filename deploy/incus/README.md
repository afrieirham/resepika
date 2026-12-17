# Resepika pipeline on Incus (Debian/Ubuntu container)

This directory contains the systemd and environment templates for running the
Resepika ingestion pipeline inside a small Incus container. The pipeline fetches
new Instagram posts, triages them with AI, uploads optimized thumbnails to R2/S3,
and **opens a review PR** against `main`. Nothing changes on the live static site
until a human reviews and merges that PR.

The container is stateless except for one persistent Incus volume mounted at
`/var/lib/resepika-pipeline` (`STATE_DIR`). That volume holds `state.json`
(seen/rejected items, review-PR decisions and the AI cache) and the Instaloader
session file.

## Files

| File                        | Purpose                                                               |
| --------------------------- | --------------------------------------------------------------------- |
| `resepika-pipeline.service` | systemd oneshot service running `resepika-pipeline ingest`            |
| `resepika-pipeline.timer`   | systemd timer (`Persistent=true`) that runs the service every 2 hours |
| `pipeline.env.example`      | environment file template (copy to `/etc/resepika/pipeline.env`)      |

## 1. Create the container and persistent state volume

Run these on the Incus host (swap names/pool as needed):

```bash
incus launch images:debian/13 resepika-pipeline
incus storage volume create default resepika-pipeline-state
incus config device add resepika-pipeline state disk \
  pool=default source=resepika-pipeline-state path=/var/lib/resepika-pipeline
incus config device show resepika-pipeline
```

Ubuntu 24.04 images work the same way (`images:ubuntu/24.04`).

## 2. Install OS packages

```bash
incus exec resepika-pipeline -- bash -lc '
  apt-get update &&
  apt-get install -y --no-install-recommends \
    git python3 python3-venv python3-pip ca-certificates
'
```

Outbound HTTPS is required to Instagram/CDN, the OpenCode Go AI endpoint, the
R2/S3 endpoint, and `api.github.com`.

## 3. Install the repository and Python package

The pipeline runs as the unprivileged `resepika` system user. It only reads the
repository and writes to the persistent state volume.

```bash
incus exec resepika-pipeline -- bash -lc '
  useradd --system --create-home --shell /usr/sbin/nologin resepika &&
  chown -R resepika:resepika /var/lib/resepika-pipeline &&
  chmod 700 /var/lib/resepika-pipeline &&
  git clone https://github.com/afrieirham/resepika.git /opt/resepika &&
  cd /opt/resepika &&
  python3 -m venv pipeline/.venv &&
  pipeline/.venv/bin/pip install --upgrade pip &&
  pipeline/.venv/bin/pip install -r pipeline/requirements.txt &&
  pipeline/.venv/bin/pip install -e ./pipeline &&
  chmod -R a+rX /opt/resepika
'
```

Verify the CLI is available:

```bash
incus exec resepika-pipeline -- /opt/resepika/pipeline/.venv/bin/resepika-pipeline --help
```

> The repository checkout at `/opt/resepika` is the source of
> `data/recipes.json` used to deduplicate posts and enrich existing recipes.
> After merging a pipeline PR, pull the latest `main` in the container
> (`git -C /opt/resepika pull --ff-only origin main`) so the next run sees the
> merged data. Site deployment remains a separate static build of the repo.

## 4. Configure secrets (`/etc/resepika/pipeline.env`)

Copy the example and fill in real values. Keep the file out of git.

```bash
incus exec resepika-pipeline -- mkdir -p /etc/resepika
incus file push deploy/incus/pipeline.env.example resepika-pipeline/etc/resepika/pipeline.env
# Edit on the host via incus file pull/push, or inside the container, then:
incus exec resepika-pipeline -- chown root:root /etc/resepika/pipeline.env
incus exec resepika-pipeline -- chmod 600 /etc/resepika/pipeline.env
```

`pipeline.env.example` documents every variable:

- **Paths**: `RESEPIKA_REPO_ROOT`, optional `RESEPIKA_DATA_FILE` and
  `RESEPIKA_CATEGORIES_FILE` overrides, and `STATE_DIR`.
- **OpenCode Go / AI**: `AI_BASE_URL`, `AI_API_KEY`, `AI_MODEL`
  (default `opencode-go/deepseek-v4.1-flash`), retry/confidence settings.
- **Instagram**: `IG_PROFILE`, `IG_SESSION_FILE`, `IG_MAX_POSTS`.
- **R2/S3**: `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
  `R2_BUCKET`, `R2_REGION`, `PUBLIC_MEDIA_URL` (plus `S3_*` aliases). Make the
  bucket publicly readable on `PUBLIC_MEDIA_URL`; thumbnails are uploaded to
  the deterministic key `instagram/<shortcode>.jpg`.
- **GitHub**: `GITHUB_TOKEN` (fine-grained token with **Contents: Read and
  write** and **Pull requests: Read and write**), `GITHUB_REPOSITORY`
  (`owner/repo`), `GITHUB_BASE_BRANCH=main`, `GITHUB_REVIEW_BRANCH_PREFIX=pipeline`.
- **State**: `STATE_DIR=/var/lib/resepika-pipeline`.

The environment file is readable only by root (`600`). systemd loads it
(`EnvironmentFile=`) before dropping privileges to `resepika`, so the service
can use the secrets without exposing them to the service user's shell. To edit
it, pull it to your workstation, change values, push it back and re-apply
`chmod 600`/`chown root:root`.

Enable branch protection on `main` (require PR review) for defense in depth. The
pipeline code only creates `refs/heads/pipeline/...` review branches via the
GitHub API and never pushes directly to `main`.

### Create the Instagram session (interactive, once)

The Instaloader session is a secret too; store it on the persistent volume with
mode `600` owned by `resepika`. This command prompts for the Instagram password
and 2FA code, then saves the session:

```bash
incus exec resepika-pipeline -- runuser -u resepika -- env \
  IG_PROFILE=khairulaming \
  IG_SESSION_FILE=/var/lib/resepika-pipeline/instagram-session \
  /opt/resepika/pipeline/.venv/bin/python -c '
import os, instaloader
loader = instaloader.Instaloader(quiet=True)
loader.interactive_login(os.environ["IG_PROFILE"])
loader.save_session_to_file(os.environ["IG_SESSION_FILE"])
' &&
incus exec resepika-pipeline -- chmod 600 /var/lib/resepika-pipeline/instagram-session
```

If the session is missing or expired, live runs fail to fetch Instagram posts
and log a warning/error; repeat this step to refresh it. Dry-run/fixture mode
never needs the session.

## 5. Install systemd units and enable the timer

From the repository root on the Incus host:

```bash
incus file push deploy/incus/resepika-pipeline.service \
  resepika-pipeline/etc/systemd/system/resepika-pipeline.service
incus file push deploy/incus/resepika-pipeline.timer \
  resepika-pipeline/etc/systemd/system/resepika-pipeline.timer
incus exec resepika-pipeline -- systemctl daemon-reload
incus exec resepika-pipeline -- systemctl enable --now resepika-pipeline.timer
incus exec resepika-pipeline -- systemctl list-timers resepika-pipeline.timer --no-pager
```

The timer uses `Persistent=true`, so a missed run while the container was
stopped is executed when it comes back.

## 6. Run, enrich and inspect logs

The service is `Type=oneshot`. Manual run through systemd (uses the env file):

```bash
incus exec resepika-pipeline -- systemctl start resepika-pipeline.service
incus exec resepika-pipeline -- systemctl status resepika-pipeline.service --no-pager
incus exec resepika-pipeline -- journalctl -u resepika-pipeline.service -n 150 --no-pager
incus exec resepika-pipeline -- journalctl -u resepika-pipeline.timer -n 50 --no-pager
incus exec resepika-pipeline -- journalctl -u resepika-pipeline.service -f
```

Offline dry-run preview (no network, uploads, PR, data or state writes; uses the
bundled fixture and local image optimization):

```bash
incus exec resepika-pipeline -- runuser -u resepika -- env \
  RESEPIKA_REPO_ROOT=/opt/resepika \
  /opt/resepika/pipeline/.venv/bin/resepika-pipeline dry-run
```

Manual enrichment run (opens a separate review PR for existing recipes missing
categories/ingredients; default batch `ENRICH_LIMIT=25`, use `--limit 0` for
all, or `--dry-run` to preview offline):

```bash
incus exec resepika-pipeline -- systemd-run \
  --unit=resepika-enrich-$(date +%s) --collect \
  --property=User=resepika --property=Group=resepika \
  --property=WorkingDirectory=/opt/resepika \
  --property=EnvironmentFile=/etc/resepika/pipeline.env \
  /opt/resepika/pipeline/.venv/bin/resepika-pipeline enrich-existing --limit 25
incus exec resepika-pipeline -- journalctl -u 'resepika-enrich-*' -n 100 --no-pager
```

To update the pipeline code or units, pull the repo in `/opt/resepika`, reinstall
dependencies if needed (`pipeline/.venv/bin/pip install -r pipeline/requirements.txt
-e ./pipeline`), and `systemctl daemon-reload` if units changed.

## 7. Review PR workflow (publication gate)

1. The timer runs `resepika-pipeline ingest`. New non-video posts with captions
   that are not already in `data/recipes.json` and not recorded in
   `/var/lib/resepika-pipeline/state.json` are sent to AI triage.
2. Obvious non-recipes/low-confidence posts are recorded as `rejected` in
   `state.json`; they are skipped on future runs.
3. Accepted posts get an optimized JPEG thumbnail uploaded to
   `instagram/<shortcode>.jpg` (public URL from `PUBLIC_MEDIA_URL`), a candidate
   recipe object matching the static schema, and a new commit on a
   `pipeline/ingest-...` branch.
4. A PR is opened against `main` with a table showing **shortcode / thumbnail /
   title / AI categories / confidence / reason**. Nothing is live yet.
5. Review the PR. Delete any candidate object you reject from
   `data/recipes.json` on that PR branch (and commit), or simply close the PR.
   Merge only when the remaining candidates look right.
6. After merge, pull `main` into `/opt/resepika` and deploy the static site as
   usual. Candidates opened/closed in state will not be proposed again unless
   you remove their entries from `state.json` (back it up first).

`enrich-existing` follows the same review gate for existing recipes, preserving
any non-empty manual categories/ingredients/title and caching AI results by
shortcode + caption hash.

## 8. Backup and troubleshooting

- Back up the Incus volume / `state.json` before clearing state or rebuilding
  the container; losing state causes old rejected posts to be proposed again.
- `journalctl -u resepika-pipeline.service` shows per-post rejections, uploads,
  errors and the opened PR URL.
- If a live run reports missing environment variables, check
  `/etc/resepika/pipeline.env` values and permissions.
- If image optimization fails, verify Pillow is installed in
  `/opt/resepika/pipeline/.venv` (`pip install -r pipeline/requirements.txt`).
- Never commit `/etc/resepika/pipeline.env`, Instagram session files, or AI/R2/
  GitHub credentials; only `pipeline.env.example` belongs in the repository.
