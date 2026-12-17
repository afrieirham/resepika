from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import ai_cache_key, caption_hash


TERMINAL_STATUSES = {"rejected", "pr_opened", "closed"}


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
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "seen": self.seen,
            "decisions": self.decisions,
            "ai_cache": self.ai_cache,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "PipelineState":
        if not isinstance(raw, dict):
            return cls()
        seen = raw.get("seen")
        decisions = raw.get("decisions")
        ai_cache = raw.get("ai_cache")
        return cls(
            seen=seen if isinstance(seen, dict) else {},
            decisions=decisions if isinstance(decisions, dict) else {},
            ai_cache=ai_cache if isinstance(ai_cache, dict) else {},
            version=int(raw.get("version", 1) or 1),
        )

    # ---- seen / decisions -------------------------------------------------
    def is_processed(self, shortcode: str, caption_digest: str | None = None) -> bool:
        """Return True if a shortcode/decision should be skipped.

        With ``caption_digest=None`` any prior decision or seen record skips
        the post (used by ingestion so posts never reappear). When a digest is
        supplied (used by enrichment), only a record for the same caption
        content skips it, allowing a manually edited caption to be re-analysed.
        """
        decision = self.decisions.get(shortcode)
        seen = self.seen.get(shortcode)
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

    # ---- AI cache ---------------------------------------------------------
    def get_ai(self, shortcode: str, caption: str) -> dict[str, Any] | None:
        digest = caption_hash(caption)
        entry = self.ai_cache.get(ai_cache_key(shortcode, digest))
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
    ) -> None:
        digest = caption_hash(caption)
        self.ai_cache[ai_cache_key(shortcode, digest)] = {
            "shortcode": shortcode,
            "captionHash": digest,
            "result": result,
            "updatedAt": normalize_timestamp(now),
        }


class StateStore:
    def __init__(self, state_dir: Path, filename: str = "state.json") -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / filename

    def load(self) -> PipelineState:
        if not self.path.exists():
            return PipelineState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return PipelineState()
        return PipelineState.from_dict(raw)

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
