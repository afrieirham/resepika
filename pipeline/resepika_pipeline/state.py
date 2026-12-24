from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import DataValidationError, ai_cache_key, caption_hash


TERMINAL_STATUSES = {"rejected", "pr_opened", "closed", "merged"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def normalize_timestamp(value: str | None) -> str:
    return value or utc_now_iso()


@dataclass
class PipelineState:
    seen: dict[str, dict[str, Any]] = field(default_factory=dict)
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    ai_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    ingest_cursor: dict[str, Any] = field(default_factory=dict)
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "seen": self.seen,
            "decisions": self.decisions,
            "ai_cache": self.ai_cache,
            "ingest_cursor": self.ingest_cursor,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "PipelineState":
        if not isinstance(raw, dict):
            raise DataValidationError("State file must contain a JSON object")

        version = raw.get("version", 1)
        if isinstance(version, bool) or not isinstance(version, int):
            raise DataValidationError("State version must be an integer")

        def mapping(name: str) -> dict[str, dict[str, Any]]:
            value = raw.get(name, {})
            if not isinstance(value, dict):
                raise DataValidationError(f"State section {name!r} must be an object")
            for key, entry in value.items():
                if not isinstance(key, str) or not isinstance(entry, dict):
                    raise DataValidationError(
                        f"State entry {name}[{key!r}] must be an object"
                    )
            return value

        cursor = raw.get("ingest_cursor", {})
        if not isinstance(cursor, dict):
            raise DataValidationError("State section 'ingest_cursor' must be an object")
        normalized_cursor = dict(cursor) if "ingest_cursor" in raw else {}
        for key in ("boundary_shortcode", "boundary_date_utc", "profile", "last_successful_scan_at"):
            value = normalized_cursor.get(key)
            if value is not None and not isinstance(value, str):
                raise DataValidationError(
                    f"State ingest_cursor.{key} must be a string or null"
                )
        for key in ("frontier_shortcodes", "pinned_shortcodes"):
            value = normalized_cursor.get(key, [])
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise DataValidationError(
                    f"State ingest_cursor.{key} must be an array of strings"
                )
            if normalized_cursor:
                normalized_cursor[key] = value

        return cls(
            seen=mapping("seen"),
            decisions=mapping("decisions"),
            ai_cache=mapping("ai_cache"),
            ingest_cursor=normalized_cursor,
            version=version,
        )

    # ---- seen / decisions -------------------------------------------------
    def is_processed(
        self,
        shortcode: str,
        caption_digest: str | None = None,
        *,
        kind: str | None = None,
    ) -> bool:
        """Return True if a shortcode/decision should be skipped.

        With ``caption_digest=None`` any prior decision or seen record skips
        the post (used by ingestion so posts never reappear). When a digest is
        supplied (used by enrichment), only a record for the same caption
        content skips it, allowing a manually edited caption to be re-analysed.
        When ``kind`` is supplied (e.g. ``"enrich"``), only a terminal decision
        of that kind counts, so an ingestion decision does not block enriching
        the same recipe later.
        """
        decision = self.decisions.get(shortcode)
        seen = self.seen.get(shortcode)

        if kind is not None:
            if not isinstance(decision, dict) or decision.get("kind") != kind:
                return False
            if decision.get("status") not in TERMINAL_STATUSES:
                return False
            if caption_digest is not None:
                return decision.get("captionHash") == caption_digest
            return True

        record = decision or seen
        if not record:
            return False
        if caption_digest is not None:
            return record.get("captionHash") == caption_digest
        if decision is not None:
            return decision.get("status") in TERMINAL_STATUSES or seen is not None
        return seen is not None

    def mark_seen(
        self,
        shortcode: str,
        caption_digest: str,
        *,
        now: str | None = None,
    ) -> None:
        timestamp = normalize_timestamp(now)
        existing = self.seen.get(shortcode, {})
        self.seen[shortcode] = {
            "captionHash": caption_digest,
            "firstSeenAt": existing.get("firstSeenAt", timestamp),
            "lastSeenAt": timestamp,
        }

    def mark_rejected(
        self,
        shortcode: str,
        caption_digest: str,
        reason: str,
        *,
        now: str | None = None,
        kind: str = "ingest",
        confidence: float | None = None,
    ) -> None:
        timestamp = normalize_timestamp(now)
        self.mark_seen(shortcode, caption_digest, now=timestamp)
        decision: dict[str, Any] = {
            "status": "rejected",
            "kind": kind,
            "captionHash": caption_digest,
            "reason": reason,
            "updatedAt": timestamp,
        }
        if confidence is not None:
            decision["confidence"] = confidence
        self.decisions[shortcode] = decision

    def mark_pr_opened(
        self,
        shortcode: str,
        caption_digest: str,
        *,
        pr_url: str,
        branch: str,
        kind: str,
        now: str | None = None,
        pr_number: int | None = None,
    ) -> None:
        timestamp = normalize_timestamp(now)
        self.mark_seen(shortcode, caption_digest, now=timestamp)
        decision: dict[str, Any] = {
            "status": "pr_opened",
            "kind": kind,
            "captionHash": caption_digest,
            "prUrl": pr_url,
            "branch": branch,
            "updatedAt": timestamp,
        }
        if pr_number is not None:
            decision["prNumber"] = pr_number
        self.decisions[shortcode] = decision

    def mark_closed(
        self,
        shortcode: str,
        *,
        caption_digest: str | None = None,
        now: str | None = None,
    ) -> None:
        """Record that a review PR was closed without merging."""
        timestamp = normalize_timestamp(now)
        existing = self.decisions.get(shortcode, {})
        digest = caption_digest or existing.get("captionHash") or ""
        self.mark_seen(shortcode, digest, now=timestamp)
        updated = dict(existing)
        updated.update(
            {
                "status": "closed",
                "captionHash": digest,
                "updatedAt": timestamp,
            }
        )
        self.decisions[shortcode] = updated

    def mark_merged(
        self,
        shortcode: str,
        *,
        caption_digest: str | None = None,
        now: str | None = None,
    ) -> None:
        """Record that a review PR was merged (no further status polling)."""
        timestamp = normalize_timestamp(now)
        existing = self.decisions.get(shortcode, {})
        digest = caption_digest or existing.get("captionHash") or ""
        self.mark_seen(shortcode, digest, now=timestamp)
        updated = dict(existing)
        updated.update(
            {
                "status": "merged",
                "captionHash": digest,
                "updatedAt": timestamp,
            }
        )
        self.decisions[shortcode] = updated

    # ---- AI cache ---------------------------------------------------------
    def get_ai(
        self,
        shortcode: str,
        caption: str,
        *,
        frames_used: bool = False,
    ) -> dict[str, Any] | None:
        digest = caption_hash(caption)
        entry = self.ai_cache.get(
            ai_cache_key(shortcode, digest, frames_used=frames_used)
        )
        if not isinstance(entry, dict):
            return None
        result = entry.get("result")
        return result if isinstance(result, dict) else None

    def put_ai(
        self,
        shortcode: str,
        caption: str,
        result: dict[str, Any],
        *,
        now: str | None = None,
        frames_used: bool = False,
    ) -> None:
        digest = caption_hash(caption)
        self.ai_cache[ai_cache_key(shortcode, digest, frames_used=frames_used)] = {
            "shortcode": shortcode,
            "captionHash": digest,
            "result": result,
            "updatedAt": normalize_timestamp(now),
            "framesUsed": bool(frames_used),
        }


class StateStore:
    def __init__(self, state_dir: Path, filename: str = "state.json") -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / filename
        self.lock_path = self.state_dir / "state.lock"

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Hold an exclusive cross-process lock for a live pipeline run."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.chmod(self.lock_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "r+") as lock_file:
                fd = -1
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            if fd >= 0:
                os.close(fd)

    def load(self) -> PipelineState:
        if not self.path.exists():
            return PipelineState()
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DataValidationError(
                f"Unable to read state file {self.path}: {exc}"
            ) from exc
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DataValidationError(
                f"State file {self.path} is corrupt ({exc}); refusing to overwrite it. "
                "Restore the file or move it aside before retrying."
            ) from exc
        try:
            return PipelineState.from_dict(raw)
        except DataValidationError as exc:
            raise DataValidationError(
                f"State file {self.path} has an invalid shape: {exc}; refusing to overwrite it."
            ) from exc

    def save(self, state: PipelineState) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        tmp_path = self.path.with_suffix(".json.tmp")
        payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.path)
