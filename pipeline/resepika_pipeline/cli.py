from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Sequence

from .ai import AIError
from .config import ConfigError, Settings
from .github_pr import GitHubAPIError
from .models import DataValidationError
from .pipeline import EnrichReport, IngestReport, run_enrich_existing, run_ingest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resepika-pipeline",
        description=(
            "Resepika ingestion/review pipeline: fetch Instagram recipe posts, "
            "AI-triage them, upload thumbnails, and open a review PR."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser(
        "ingest",
        help="Fetch new posts, AI-triage, upload thumbnails, and open a review PR",
    )
    ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline preview only: no network, upload, PR, data or state writes",
    )
    ingest.add_argument(
        "--fixture",
        type=Path,
        help="JSON fixture of posts; implies offline dry-run (no external calls)",
    )
    ingest.add_argument(
        "--max-posts",
        type=int,
        default=None,
        help="Optional raw-feed scan cap for backfill/safety (0/unset = no cap)",
    )
    ingest.add_argument("--profile", default=None)
    ingest.add_argument("--data-file", type=Path, default=None)
    ingest.add_argument("--state-dir", type=Path, default=None)

    enrich = sub.add_parser(
        "enrich-existing",
        help="AI-classify existing recipes missing categories/ingredients and open a review PR",
    )
    enrich.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline preview only: no network, upload, PR, data or state writes",
    )
    enrich.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum recipes to process this run (0 = all; default ENRICH_LIMIT)",
    )
    enrich.add_argument("--data-file", type=Path, default=None)
    enrich.add_argument("--state-dir", type=Path, default=None)

    dry = sub.add_parser(
        "dry-run",
        help="Offline dry-run preview alias for `ingest --dry-run`",
    )
    dry.add_argument(
        "--fixture",
        type=Path,
        default=None,
        help="JSON fixture of posts (defaults to bundled sample fixture)",
    )
    dry.add_argument("--data-file", type=Path, default=None)
    dry.add_argument("--state-dir", type=Path, default=None)

    return parser


def _apply_overrides(
    settings: Settings,
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> Settings:
    env = os.environ if env is None else env
    updates: dict[str, object] = {}
    data_file = getattr(args, "data_file", None)
    if data_file is not None:
        updates["data_file"] = Path(data_file).expanduser().resolve()
    state_dir = getattr(args, "state_dir", None)
    if state_dir is not None:
        resolved_state = Path(state_dir).expanduser().resolve()
        updates["state_dir"] = resolved_state
        if not env.get("IG_SESSION_FILE"):
            updates["ig_session_file"] = resolved_state / "instagram-session"
    profile = getattr(args, "profile", None)
    if profile:
        updates["ig_profile"] = profile
    max_posts = getattr(args, "max_posts", None)
    if max_posts is not None:
        updates["ig_max_posts"] = max_posts
    limit = getattr(args, "limit", None)
    if limit is not None:
        updates["enrich_limit"] = limit
    if not updates:
        return settings
    updated = replace(settings, **updates)
    updated.validate_ranges()
    return updated


def _print_ingest_report(
    report: IngestReport, base_branch: str = "main", out=print
) -> None:
    if report.dry_run:
        out(
            "[dry-run] No external network requests, uploads, PRs, data writes or "
            "state writes were made."
        )
    if report.skipped:
        counts = Counter(reason for reason, _ in report.skipped)
        summary = ", ".join(f"{reason}={count}" for reason, count in sorted(counts.items()))
        out(f"Skipped {len(report.skipped)} post(s): {summary}")
        for reason, shortcode in report.skipped:
            out(f"  - skip [{reason}] {shortcode}")
    if report.rejected:
        out(f"Rejected by AI triage ({len(report.rejected)}):")
        for item in report.rejected:
            out(
                f"  - {item.shortcode} | confidence={item.confidence:.2f} | {item.reason}"
            )
    if report.errors:
        out(f"Errors ({len(report.errors)}):")
        for error in report.errors:
            out(f"  - {error}")
    if report.candidates:
        out(f"{'Candidate' if report.dry_run else 'Added'} recipes ({len(report.candidates)}):")
        for recipe, item in zip(report.candidates, report.candidate_items):
            out(
                f"  - {recipe.id} | {recipe.title} | "
                f"categories={', '.join(recipe.categories) or '-'} | "
                f"confidence={item.confidence:.2f} | {recipe.thumbnailUrl}"
            )
    if report.pr_title:
        if report.pull_request:
            out(
                f"Opened review PR #{report.pull_request.number}: "
                f"{report.pull_request.html_url}"
            )
        out(
            f"{'Planned' if report.dry_run else 'Opened'} review branch: "
            f"{report.branch} -> {base_branch}"
        )
        out(f"PR title: {report.pr_title}")
        if report.dry_run and report.pr_body:
            out("PR body preview:")
            out(report.pr_body)
    elif report.dry_run:
        out("No candidate additions would be proposed.")


def _print_enrich_report(
    report: EnrichReport, base_branch: str = "main", out=print
) -> None:
    if report.dry_run:
        out(
            "[dry-run] No external network requests, uploads, PRs, data writes or "
            "state writes were made."
        )
    if report.skipped:
        counts = Counter(reason for reason, _ in report.skipped)
        summary = ", ".join(f"{reason}={count}" for reason, count in sorted(counts.items()))
        out(f"Skipped {len(report.skipped)} recipe(s): {summary}")
    if report.rejected:
        out(f"Rejected/skipped by AI ({len(report.rejected)}):")
        for item in report.rejected:
            out(
                f"  - {item.shortcode} | confidence={item.confidence:.2f} | {item.reason}"
            )
    if report.errors:
        out(f"Errors ({len(report.errors)}):")
        for error in report.errors:
            out(f"  - {error}")
    if report.updated_recipes:
        out(
            f"{'Would update' if report.dry_run else 'Updated'} recipes "
            f"({len(report.updated_recipes)}):"
        )
        for recipe in report.updated_recipes:
            out(
                f"  - {recipe.id} | {recipe.title} | "
                f"categories={', '.join(recipe.categories) or '-'} | "
                f"ingredients={len(recipe.ingredients)}"
            )
    if report.pr_title:
        if report.pull_request:
            out(
                f"Opened review PR #{report.pull_request.number}: "
                f"{report.pull_request.html_url}"
            )
        out(
            f"{'Planned' if report.dry_run else 'Opened'} review branch: "
            f"{report.branch} -> {base_branch}"
        )
        out(f"PR title: {report.pr_title}")
        if report.dry_run and report.pr_body:
            out("PR body preview:")
            out(report.pr_body)
    elif report.dry_run:
        out("No enrichment updates would be proposed.")


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    out=print,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = logging.getLogger("resepika_pipeline")

    try:
        settings = Settings.from_env(env)
        settings = _apply_overrides(settings, args, env)

        if args.command == "ingest":
            dry_run = bool(args.dry_run or args.fixture is not None)
            report = run_ingest(
                settings,
                dry_run=dry_run,
                fixture_path=args.fixture,
                logger=logger,
            )
            _print_ingest_report(report, settings.github_base_branch, out)
            errors = report.errors if dry_run else report.transient_errors
            return 1 if errors else 0

        if args.command == "dry-run":
            report = run_ingest(
                settings,
                dry_run=True,
                fixture_path=args.fixture,
                logger=logger,
            )
            _print_ingest_report(report, settings.github_base_branch, out)
            return 1 if report.errors else 0

        if args.command == "enrich-existing":
            report = run_enrich_existing(
                settings,
                dry_run=bool(args.dry_run),
                limit=args.limit,
                logger=logger,
            )
            _print_enrich_report(report, settings.github_base_branch, out)
            return 1 if report.errors else 0
    except (ConfigError, DataValidationError, GitHubAPIError, AIError) as exc:
        logger.error("%s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - unexpected CLI failure
        logger.exception("Unexpected pipeline failure")
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run_cli(argv)
