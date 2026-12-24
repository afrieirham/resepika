import fcntl
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from resepika_pipeline.models import (
    DataValidationError,
    RECIPE_FIELDS,
    Recipe,
    ai_cache_key,
    caption_hash,
    load_category_definitions,
    load_recipes,
    recipe_id_from_post_url,
    require_shortcode,
    serialize_recipes,
)
from resepika_pipeline.state import StateStore, PipelineState

from _support import CATEGORIES_PATH, REAL_DATA_PATH


class DataMigrationTests(unittest.TestCase):
    def test_recipes_json_has_400_complete_recipes(self):
        recipes = load_recipes(REAL_DATA_PATH)
        self.assertEqual(len(recipes), 400)
        self.assertEqual(len({recipe.id for recipe in recipes}), 400)

        raw = json.loads(REAL_DATA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(raw), 400)
        for entry in raw:
            self.assertEqual(set(entry.keys()), set(RECIPE_FIELDS))

        first = recipes[0]
        self.assertEqual(first.id, "DQs-8VdExBg")
        self.assertEqual(
            first.title,
            "Kopi Kampung Tarik, Air Sirap Kenduri Balang, Air Buah Sparkling",
        )
        self.assertEqual(first.postUrl, "https://www.instagram.com/p/DQs-8VdExBg/")
        self.assertEqual(
            first.thumbnailUrl,
            "https://storage.resepika.com/kopi-kampung-tarik-air-sirap-kenduri-balang-air-buah-sparkling.jpg",
        )
        self.assertTrue(first.caption.startswith("Musim kahwin akan tiba"))

        last = recipes[-1]
        self.assertEqual(last.title, "Breakfast Egg Muffin")
        self.assertEqual(last.id, "BfdQiJPhizp")

        for recipe in recipes:
            self.assertIsNone(recipe.createdAt)
            self.assertEqual(recipe.categories, [])
            self.assertEqual(recipe.ingredients, [])

        # Captions (including empty ones) were preserved, never dropped.
        self.assertEqual(sum(1 for recipe in recipes if not recipe.caption), 9)

    def test_category_definitions_match_shared_ids(self):
        definitions = load_category_definitions(CATEGORIES_PATH)
        self.assertEqual(
            [item["id"] for item in definitions],
            ["breakfast", "main", "side", "snack", "dessert", "drink"],
        )
        self.assertTrue(all(item["label"] for item in definitions))

    def test_recipe_id_from_post_url_and_fallback(self):
        self.assertEqual(
            recipe_id_from_post_url("https://www.instagram.com/p/DQs-8VdExBg/"),
            "DQs-8VdExBg",
        )
        self.assertEqual(
            recipe_id_from_post_url(
                "https://www.instagram.com/khairulaming/p/DHVN7aQSBHa/"
            ),
            "DHVN7aQSBHa",
        )
        self.assertEqual(
            recipe_id_from_post_url("https://instagram.com/reel/ABC_def-1/"),
            "ABC_def-1",
        )
        fallback_a = recipe_id_from_post_url("https://example.com/not-instagram")
        fallback_b = recipe_id_from_post_url("https://example.com/not-instagram")
        fallback_c = recipe_id_from_post_url("https://example.com/other")
        self.assertTrue(fallback_a.startswith("url-"))
        self.assertEqual(fallback_a, fallback_b)
        self.assertNotEqual(fallback_a, fallback_c)
        for fake_instagram in (
            "https://notinstagram.com/p/ABC/",
            "https://instagram.com.evil.example/p/ABC/",
            "https://example.com/instagram.com/p/ABC/",
        ):
            with self.subTest(url=fake_instagram):
                self.assertTrue(
                    recipe_id_from_post_url(fake_instagram).startswith("url-")
                )
        with self.assertRaises(DataValidationError):
            require_shortcode("ABC\n")
        self.assertEqual(require_shortcode("ABC_123-x"), "ABC_123-x")

    def test_recipe_validation_and_roundtrip(self):
        recipe = Recipe(
            id="ABC",
            title="Tajuk",
            postUrl="https://www.instagram.com/p/ABC/",
            thumbnailUrl="https://media.test/instagram/ABC.jpg",
            caption="Kapsyen",
            createdAt="2026-01-02T03:04:05Z",
            categories=["main"],
            ingredients=["ayam"],
        )
        again = Recipe.from_dict(json.loads(serialize_recipes([recipe]))[0])
        self.assertEqual(recipe, again)
        with self.assertRaises(DataValidationError):
            Recipe.from_dict({"id": "x"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recipes.json"
            path.write_text(
                serialize_recipes([recipe, Recipe.from_dict(recipe.to_dict())]),
                encoding="utf-8",
            )
            with self.assertRaises(DataValidationError):
                load_recipes(path)


class StateTests(unittest.TestCase):
    def test_rejected_closed_and_pr_opened_are_persisted_and_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state")
            state = store.load()
            state.mark_rejected(
                "REJ1",
                "hash1",
                "promo",
                now="2026-01-01T00:00:00Z",
                kind="ingest",
                confidence=0.2,
            )
            state.mark_closed("CLOSED1", caption_digest="hash2", now="2026-01-01T00:00:00Z")
            state.mark_merged("MERGED1", caption_digest="hash6", now="2026-01-01T00:00:00Z")
            state.mark_pr_opened(
                "PR1",
                "hash3",
                pr_url="https://github.test/pull/1",
                branch="pipeline/ingest-x",
                kind="ingest",
                now="2026-01-01T00:00:00Z",
            )
            state.mark_seen("SEEN1", "hash4", now="2026-01-01T00:00:00Z")
            state.mark_rejected(
                "ENR1",
                "hash5",
                "no enrichment fields",
                now="2026-01-01T00:00:00Z",
                kind="enrich",
            )
            state.put_ai(
                "AI1",
                "Resepi pertama",
                {"is_recipe": True, "title": "Pertama"},
                now="2026-01-01T00:00:00Z",
            )
            state.ingest_cursor = {
                "boundary_shortcode": "SC1",
                "boundary_date_utc": "2026-01-01T00:00:00Z",
                "frontier_shortcodes": ["SC1", "SC0"],
                "pinned_shortcodes": ["PIN1"],
                "profile": "khairulaming",
                "last_successful_scan_at": "2026-01-01T00:00:00Z",
            }
            store.save(state)

            self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
            reloaded = store.load()
            for shortcode in ("REJ1", "CLOSED1", "MERGED1", "PR1", "SEEN1", "ENR1"):
                self.assertTrue(reloaded.is_processed(shortcode), shortcode)
            self.assertEqual(reloaded.decisions["REJ1"]["status"], "rejected")
            self.assertEqual(reloaded.decisions["CLOSED1"]["status"], "closed")
            self.assertEqual(reloaded.decisions["MERGED1"]["status"], "merged")
            self.assertEqual(reloaded.decisions["PR1"]["status"], "pr_opened")
            self.assertEqual(reloaded.decisions["PR1"]["kind"], "ingest")
            self.assertFalse(reloaded.is_processed("NEW1"))

            # Kind-aware checks let enrichment proceed for an ingest decision.
            self.assertTrue(reloaded.is_processed("PR1", "hash3", kind="ingest"))
            self.assertFalse(reloaded.is_processed("PR1", "hash3", kind="enrich"))
            self.assertTrue(reloaded.is_processed("ENR1", "hash5", kind="enrich"))
            self.assertFalse(reloaded.is_processed("ENR1", "hash5", kind="ingest"))
            self.assertFalse(reloaded.is_processed("ENR1", "other", kind="enrich"))

            self.assertTrue(reloaded.is_processed("REJ1", "hash1"))
            self.assertFalse(reloaded.is_processed("REJ1", "different"))
            self.assertIsNotNone(reloaded.get_ai("AI1", "Resepi pertama"))
            self.assertIsNone(reloaded.get_ai("AI1", "Resepi diubah"))

            self.assertEqual(reloaded.ingest_cursor["boundary_shortcode"], "SC1")
            self.assertEqual(reloaded.ingest_cursor["frontier_shortcodes"], ["SC1", "SC0"])
            self.assertEqual(reloaded.ingest_cursor["pinned_shortcodes"], ["PIN1"])

            raw = json.loads(store.path.read_text(encoding="utf-8"))
            self.assertEqual(
                set(raw.keys()),
                {"version", "seen", "decisions", "ai_cache", "ingest_cursor"},
            )

    def test_caption_hash_is_stable_and_sensitive(self):
        self.assertEqual(caption_hash("  abc  "), caption_hash("abc"))
        self.assertNotEqual(caption_hash("abc"), caption_hash("abcd"))

    def test_cache_key_distinguishes_caption_only_and_video_frames(self):
        digest = caption_hash("Kapsyen video")
        self.assertEqual(ai_cache_key("V1", digest), f"V1:{digest}")
        self.assertEqual(
            ai_cache_key("V1", digest, frames_used=True),
            f"V1:{digest}:frames",
        )
        self.assertNotEqual(
            ai_cache_key("V1", digest),
            ai_cache_key("V1", digest, frames_used=True),
        )

    def test_ai_cache_keeps_caption_only_and_vision_entries_separate(self):
        state = PipelineState()
        state.put_ai(
            "V1",
            "Kapsyen video",
            {"is_recipe": True, "title": "Caption Only"},
            now="2026-01-01T00:00:00Z",
        )
        state.put_ai(
            "V1",
            "Kapsyen video",
            {"is_recipe": True, "title": "With Frames"},
            now="2026-01-01T00:00:01Z",
            frames_used=True,
        )
        self.assertEqual(
            state.get_ai("V1", "Kapsyen video")["title"], "Caption Only"
        )
        self.assertEqual(
            state.get_ai("V1", "Kapsyen video", frames_used=True)["title"],
            "With Frames",
        )
        self.assertIsNone(
            state.get_ai("V1", "Kapsyen berubah", frames_used=True)
        )
        digest = caption_hash("Kapsyen video")
        self.assertIn(f"V1:{digest}", state.ai_cache)
        self.assertIn(f"V1:{digest}:frames", state.ai_cache)
        self.assertTrue(state.ai_cache[f"V1:{digest}:frames"]["framesUsed"])
        self.assertFalse(state.ai_cache[f"V1:{digest}"]["framesUsed"])

    def test_corrupt_or_invalid_state_fails_fast_and_preserves_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            for content in (
                "{not json",
                "[]",
                '{"version": "x"}',
                '{"seen": []}',
                '{"decisions": {"A": "bad"}}',
                '{"ai_cache": []}',
                '{"ingest_cursor": []}',
                '{"ingest_cursor": {"frontier_shortcodes": "x"}}',
                '{"ingest_cursor": {"boundary_shortcode": 123}}',
            ):
                store.path.write_text(content, encoding="utf-8")
                with self.assertRaises(DataValidationError):
                    store.load()
                self.assertEqual(store.path.read_text(encoding="utf-8"), content)

    def test_state_without_ingest_cursor_defaults_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            store.path.write_text(
                '{"version": 1, "seen": {}, "decisions": {}, "ai_cache": {}}',
                encoding="utf-8",
            )
            self.assertEqual(store.load().ingest_cursor, {})

    def test_lock_is_exclusive_and_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state")
            with store.lock():
                self.assertTrue(store.lock_path.exists())
                fd = os.open(str(store.lock_path), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            fd = os.open(str(store.lock_path), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
