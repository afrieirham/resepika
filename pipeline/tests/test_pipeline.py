import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from resepika_pipeline.ai import AIClientError
from resepika_pipeline.config import ConfigError
from resepika_pipeline.models import (
    AiResult,
    caption_hash,
    load_recipes,
    serialize_recipes,
)
from resepika_pipeline.instaloader_source import RawPost
from resepika_pipeline.pipeline import run_enrich_existing, run_ingest
from resepika_pipeline.state import PipelineState, StateStore
from resepika_pipeline.storage import ImageDependencyError
from resepika_pipeline.video_frames import (
    MAX_FRAME_BYTES,
    VideoFramesTransientError,
    VideoFramesUnavailableError,
)

from _support import (
    SAMPLE_FIXTURE_PATH,
    FakeAI,
    FakeFrameExtractor,
    FakeMedia,
    FakePublisher,
    FakeSource,
    make_recipe,
    make_repo_settings,
    null_logger,
)

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class IngestPipelineTests(unittest.TestCase):
    def test_ingest_opens_review_pr_updates_state_and_skips_non_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = make_recipe(
                "OLD1",
                title="Old Recipe",
                caption="Old caption",
                categories=["main"],
                ingredients=["old"],
            )
            settings, _ = make_repo_settings(Path(tmp), [existing])
            state_store = StateStore(settings.state_dir)
            source = FakeSource(
                [
                    RawPost(
                        "NEW1",
                        "Resepi Nasi Lemak\nBahan: beras, sambal",
                        date_utc="2026-01-01T00:00:00Z",
                    ),
                    RawPost("PROMO1", "Promosi produk botol air"),
                    RawPost(
                        "VID1",
                        "Resepi dalam video",
                        is_video=True,
                        date_utc="2026-01-02T00:00:00Z",
                        image_bytes=b"video-cover-bytes",
                    ),
                    RawPost("EMPTY1", "   "),
                    RawPost("OLD1", "Kapsyen lama berubah"),
                ],
                images={"NEW1": b"fake-image-bytes"},
            )
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True,
                        0.9,
                        "Ada bahan dan langkah.",
                        "Nasi Lemak",
                        ["breakfast", "main"],
                        ["beras", "sambal"],
                    ),
                    "PROMO1": AiResult(False, 0.1, "Promosi produk.", "", [], []),
                    "VID1": AiResult(
                        True,
                        0.85,
                        "Video resepi; kapsyen mengumumkan resepi dalam video.",
                        "Resepi Dalam Video",
                        ["main"],
                        [],
                    ),
                }
            )
            media = FakeMedia()
            publisher = FakePublisher()

            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=media,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )

            self.assertFalse(report.dry_run)
            self.assertEqual(
                [recipe.id for recipe in report.candidates], ["NEW1", "VID1"]
            )
            self.assertEqual(report.candidates[0].createdAt, "2026-01-01T00:00:00Z")
            self.assertEqual(report.candidates[0].categories, ["breakfast", "main"])
            self.assertEqual(report.candidates[0].ingredients, ["beras", "sambal"])
            self.assertEqual(report.candidates[0].thumbnailUrl, "https://media.test/instagram/NEW1.jpg")
            self.assertEqual(report.candidates[1].title, "Resepi Dalam Video")
            self.assertEqual(report.candidates[1].ingredients, [])
            self.assertEqual(report.candidates[1].createdAt, "2026-01-02T00:00:00Z")
            self.assertEqual(report.candidates[1].thumbnailUrl, "https://media.test/instagram/VID1.jpg")
            self.assertEqual([item.shortcode for item in report.rejected], ["PROMO1"])
            self.assertEqual(report.errors, [])
            skipped = {(reason, shortcode) for reason, shortcode in report.skipped}
            self.assertIn(("empty_caption", "EMPTY1"), skipped)
            self.assertIn(("existing", "OLD1"), skipped)
            self.assertNotIn(("video", "VID1"), skipped)
            self.assertEqual(
                [call["shortcode"] for call in ai.calls], ["NEW1", "PROMO1", "VID1"]
            )
            self.assertEqual(
                [upload["shortcode"] for upload in media.uploads], ["NEW1", "VID1"]
            )
            self.assertEqual(source.fetch_calls, ["NEW1"])

            self.assertEqual(len(publisher.calls), 1)
            call = publisher.calls[0]
            self.assertEqual(call["base_branch"], "main")
            self.assertTrue(call["branch_name"].startswith("pipeline/ingest-"))
            self.assertNotEqual(call["branch_name"], "main")
            self.assertEqual(list(call["files"].keys()), ["data/recipes.json"])
            content = json.loads(call["files"]["data/recipes.json"])
            self.assertEqual(
                [entry["id"] for entry in content], ["NEW1", "VID1", "OLD1"]
            )
            self.assertEqual(content[0]["title"], "Nasi Lemak")
            self.assertEqual(content[0]["categories"], ["breakfast", "main"])
            self.assertEqual(content[1]["title"], "Resepi Dalam Video")
            self.assertEqual(content[2], existing.to_dict())
            self.assertIn("| Shortcode | Thumbnail | Title | AI categories | Confidence | Reason |", call["pr_body"])
            self.assertIn("NEW1", call["pr_body"])
            self.assertIn("VID1", call["pr_body"])
            self.assertIn("https://media.test/instagram/NEW1.jpg", call["pr_body"])
            self.assertIn("https://media.test/instagram/VID1.jpg", call["pr_body"])
            self.assertIn("90%", call["pr_body"])
            self.assertIn("85%", call["pr_body"])
            self.assertIn("Nothing is published until this PR is reviewed and merged", call["pr_body"])
            self.assertIsNotNone(report.pull_request)
            self.assertEqual(report.pull_request.html_url, "https://github.test/owner/repo/pull/7")
            self.assertEqual(report.pr_title, "feat(pipeline): add 2 candidate recipe(s)")
            self.assertRegex(report.branch, r"^pipeline/ingest-[0-9a-f]{7}$")

            # Nothing is published until merge: local main data file is untouched.
            self.assertEqual([recipe.id for recipe in load_recipes(settings.data_file)], ["OLD1"])

            state = StateStore(settings.state_dir).load()
            self.assertTrue(state.is_processed("NEW1"))
            self.assertTrue(state.is_processed("VID1"))
            self.assertTrue(state.is_processed("PROMO1"))
            self.assertEqual(state.decisions["NEW1"]["status"], "pr_opened")
            self.assertEqual(state.decisions["NEW1"]["kind"], "ingest")
            self.assertEqual(
                state.decisions["NEW1"]["prUrl"],
                "https://github.test/owner/repo/pull/7",
            )
            self.assertEqual(state.decisions["PROMO1"]["status"], "rejected")
            self.assertIsNotNone(state.get_ai("NEW1", "Resepi Nasi Lemak\nBahan: beras, sambal"))

    def test_reconciles_closed_review_pr_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            state = PipelineState()
            state.mark_pr_opened(
                "PR1",
                "hash1",
                pr_url="https://github.test/owner/repo/pull/7",
                branch="pipeline/ingest-abc1234",
                kind="ingest",
                now="2026-01-01T00:00:00Z",
                pr_number=7,
            )
            state_store.save(state)
            publisher = FakePublisher(pr_statuses={7: "closed"})
            source = FakeSource([RawPost("PR1", "Resepi yang PR ditutup", image_bytes=b"img")])
            ai = FakeAI({})
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(publisher.pr_status_calls, [7])
            self.assertEqual(publisher.calls, [])
            self.assertEqual(ai.calls, [])
            self.assertEqual(report.candidates, [])
            self.assertIn(("state", "PR1"), report.skipped)
            reloaded = state_store.load()
            self.assertEqual(reloaded.decisions["PR1"]["status"], "closed")
            self.assertTrue(reloaded.is_processed("PR1"))

    def test_no_op_rebase_clears_report_without_opening_pr_or_marking_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            publisher = FakePublisher(no_changes=True)
            source = FakeSource(
                [RawPost("NEW1", "Resepi baru", image_bytes=b"img")]
            )
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.errors, [])
            self.assertEqual(report.candidates, [])
            self.assertEqual(report.candidate_items, [])
            self.assertIsNone(report.pr_title)
            self.assertIsNone(report.pr_body)
            self.assertIsNone(report.branch)
            self.assertIsNone(report.pull_request)
            self.assertEqual(publisher.calls, [])
            state = state_store.load()
            self.assertFalse(state.is_processed("NEW1"))
            self.assertIsNotNone(
                state.get_ai("NEW1", "Resepi baru")
            )

    def test_reconciles_merged_pr_and_stops_future_status_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            state = PipelineState()
            state.mark_pr_opened(
                "PRM",
                "hashm",
                pr_url="https://github.test/owner/repo/pull/8",
                branch="pipeline/ingest-abc1234",
                kind="ingest",
                now="2026-01-01T00:00:00Z",
                pr_number=8,
            )
            state_store.save(state)
            publisher = FakePublisher(pr_statuses={8: "merged"})
            run_ingest(
                settings,
                source=FakeSource([]),
                ai=FakeAI({}),
                media=FakeMedia(),
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(publisher.pr_status_calls, [8])
            reloaded = state_store.load()
            self.assertEqual(reloaded.decisions["PRM"]["status"], "merged")
            self.assertTrue(reloaded.is_processed("PRM"))

            publisher_second = FakePublisher()
            run_ingest(
                settings,
                source=FakeSource([]),
                ai=FakeAI({}),
                media=FakeMedia(),
                publisher=publisher_second,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(publisher_second.pr_status_calls, [])

    def test_ingest_uses_remote_base_data_to_preserve_newer_recipes(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_recipes = [make_recipe("OLD1", title="Old Local")]
            settings, _ = make_repo_settings(Path(tmp), local_recipes)
            remote_recipes = [
                make_recipe("REMOTE1", title="Remote Newer"),
                make_recipe("OLD1", title="Old Local"),
            ]
            publisher = FakePublisher(remote_content=serialize_recipes(remote_recipes))
            source = FakeSource(
                [
                    RawPost("REMOTE1", "Resepi remote", image_bytes=b"img"),
                    RawPost("NEW1", "Resepi baru", image_bytes=b"img"),
                ]
            )
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=StateStore(settings.state_dir),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(publisher.fetch_calls, [("data/recipes.json", "main")])
            self.assertEqual([call["shortcode"] for call in ai.calls], ["NEW1"])
            self.assertIn(("existing", "REMOTE1"), report.skipped)
            content = json.loads(
                publisher.calls[0]["files"]["data/recipes.json"]
            )
            self.assertEqual(
                [entry["id"] for entry in content], ["NEW1", "REMOTE1", "OLD1"]
            )
            self.assertEqual(content[1]["title"], "Remote Newer")
            self.assertEqual(content[2]["title"], "Old Local")

    def test_ingest_rebases_against_latest_base_content_at_commit_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            concurrent = make_recipe("CONCURRENT", title="Merged During Run")
            publisher = FakePublisher(
                remote_content=serialize_recipes([make_recipe("OLD1")]),
                rebase_content=serialize_recipes([concurrent, make_recipe("OLD1")]),
            )
            source = FakeSource([RawPost("NEW1", "Resepi baru", image_bytes=b"img")])
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=StateStore(settings.state_dir),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([recipe.id for recipe in report.candidates], ["NEW1"])
            content = json.loads(
                publisher.calls[0]["files"]["data/recipes.json"]
            )
            self.assertEqual(
                [entry["id"] for entry in content], ["NEW1", "CONCURRENT", "OLD1"]
            )
            self.assertEqual(content[1]["title"], "Merged During Run")

    def test_missing_fixture_image_records_error_even_in_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "MISS1",
                            "caption": "Ayam masak",
                            "image_path": "missing.jpg",
                            "ai_result": {
                                "is_recipe": True,
                                "confidence": 0.9,
                                "reason": "ok",
                                "title": "Ayam Masak",
                                "meal_categories": ["main"],
                                "ingredients": ["ayam"],
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )
            report = run_ingest(
                settings,
                fixture_path=fixture,
                now=NOW,
                logger=null_logger(),
            )
            self.assertTrue(report.dry_run)
            self.assertEqual(report.candidates, [])
            self.assertEqual(len(report.errors), 1)
            self.assertIn("MISS1", report.errors[0])
            self.assertIn("image fetch failed", report.errors[0])

    def test_data_file_outside_repo_fails_fast(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            outside_file = Path(outside) / "recipes.json"
            outside_file.write_text(
                serialize_recipes([make_recipe("OLD1")]), encoding="utf-8"
            )
            bad_settings = replace(settings, data_file=outside_file)
            source = FakeSource([RawPost("NEW1", "Resepi baru", image_bytes=b"img")])
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            with self.assertRaises(ConfigError):
                run_ingest(
                    bad_settings,
                    dry_run=True,
                    source=source,
                    ai=ai,
                    media=FakeMedia(),
                    logger=null_logger(),
                )

    def test_rebase_excludes_already_merged_candidate_from_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            remote_initial = serialize_recipes([make_recipe("OLD1")])
            merged_new1 = make_recipe(
                "NEW1",
                title="Resepi Satu",
                caption="Resepi satu",
                categories=["main"],
                ingredients=["ayam"],
            )
            remote_rebase = serialize_recipes([merged_new1, make_recipe("OLD1")])
            publisher = FakePublisher(
                remote_content=remote_initial,
                rebase_content=remote_rebase,
            )
            source = FakeSource(
                [
                    RawPost("NEW1", "Resepi satu", image_bytes=b"img"),
                    RawPost("NEW2", "Resepi dua", image_bytes=b"img"),
                ]
            )
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Satu", ["main"], ["ayam"]
                    ),
                    "NEW2": AiResult(
                        True, 0.9, "ok", "Resepi Dua", ["main"], ["ayam"]
                    ),
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([recipe.id for recipe in report.candidates], ["NEW2"])
            self.assertEqual(
                [item.shortcode for item in report.candidate_items], ["NEW2"]
            )
            content = json.loads(
                publisher.calls[0]["files"]["data/recipes.json"]
            )
            self.assertEqual(
                [entry["id"] for entry in content], ["NEW2", "NEW1", "OLD1"]
            )
            call = publisher.calls[0]
            self.assertEqual(
                call["pr_title"], "feat(pipeline): add 1 candidate recipe(s)"
            )
            self.assertIn("NEW2", call["pr_body"])
            self.assertNotIn("NEW1", call["pr_body"])
            self.assertEqual(
                report.pr_title, "feat(pipeline): add 1 candidate recipe(s)"
            )
            state = state_store.load()
            self.assertIn("NEW2", state.decisions)
            self.assertNotIn("NEW1", state.decisions)

    def test_dry_run_fixture_with_cover_url_only_previews_planned_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "URL1",
                            "caption": "Video resepi dengan cover jauh",
                            "is_video": True,
                            "date_utc": "2026-01-20T00:00:00Z",
                            "image_url": "https://cdn.test/cover.webp",
                            "ai_result": {
                                "is_recipe": True,
                                "confidence": 0.9,
                                "reason": "ok",
                                "title": "Video Cover Jauh",
                                "meal_categories": ["main"],
                                "ingredients": ["ayam"],
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )
            report = run_ingest(
                settings,
                fixture_path=fixture,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.errors, [])
            self.assertEqual([recipe.id for recipe in report.candidates], ["URL1"])
            self.assertEqual(
                report.candidates[0].thumbnailUrl,
                "https://media.test/instagram/URL1.jpg",
            )

    def test_ingest_persists_cursor_after_success_and_passes_it_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            scan_cursor = {
                "boundary_shortcode": "NEW1",
                "boundary_date_utc": "2026-01-01T00:00:00Z",
                "frontier_shortcodes": ["NEW1", "OLD1"],
                "pinned_shortcodes": [],
            }
            source = FakeSource(
                [RawPost("NEW1", "Resepi baru", image_bytes=b"img")],
                scan_cursor=scan_cursor,
            )
            ai = FakeAI(
                {
                    "NEW1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(source.received_cursors, [{}])
            saved = state_store.load()
            self.assertEqual(saved.ingest_cursor["boundary_shortcode"], "NEW1")
            self.assertEqual(
                saved.ingest_cursor["frontier_shortcodes"], ["NEW1", "OLD1"]
            )
            self.assertEqual(saved.ingest_cursor["profile"], "testprofile")
            self.assertEqual(
                saved.ingest_cursor["last_successful_scan_at"],
                "2026-01-02T03:04:05Z",
            )

            source2 = FakeSource([], scan_cursor=scan_cursor)
            run_ingest(
                settings,
                source=source2,
                ai=FakeAI({}),
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(
                source2.received_cursors[0]["boundary_shortcode"], "NEW1"
            )

    def test_failed_scan_does_not_advance_cursor_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            old_cursor = {
                "boundary_shortcode": "OLD1",
                "boundary_date_utc": "2025-12-31T00:00:00Z",
                "frontier_shortcodes": ["OLD1"],
                "pinned_shortcodes": [],
                "profile": "testprofile",
                "last_successful_scan_at": "2026-01-01T00:00:00Z",
            }
            state = PipelineState(ingest_cursor=old_cursor)
            state_store.save(state)
            new_cursor = {
                "boundary_shortcode": "NEW1",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["NEW1", "OLD1"],
                "pinned_shortcodes": [],
            }
            source = FakeSource(
                [RawPost("ERR1", "Resepi telur", image_bytes=b"img")],
                scan_cursor=new_cursor,
            )
            ai_fail = FakeAI({"ERR1": AIClientError("timeout")})
            report_fail = run_ingest(
                settings,
                source=source,
                ai=ai_fail,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertTrue(report_fail.errors)
            self.assertEqual(source.received_cursors[0]["boundary_shortcode"], "OLD1")
            after_fail = state_store.load()
            self.assertEqual(after_fail.ingest_cursor["boundary_shortcode"], "OLD1")
            self.assertNotIn("ERR1", after_fail.decisions)

            source_retry = FakeSource(
                [RawPost("ERR1", "Resepi telur", image_bytes=b"img")],
                scan_cursor={
                    **new_cursor,
                    "boundary_shortcode": "ERR1",
                },
            )
            ai_ok = FakeAI(
                {
                    "ERR1": AiResult(
                        True, 0.9, "ok", "Telur Goreng", ["breakfast"], ["telur"]
                    )
                }
            )
            report_ok = run_ingest(
                settings,
                source=source_retry,
                ai=ai_ok,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report_ok.errors, [])
            self.assertEqual(
                source_retry.received_cursors[0]["boundary_shortcode"], "OLD1"
            )
            after_ok = state_store.load()
            self.assertEqual(after_ok.ingest_cursor["boundary_shortcode"], "ERR1")
            self.assertIn("ERR1", after_ok.decisions)

    def test_dry_run_fixture_with_mp4_cover_url_records_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "MP41",
                            "caption": "Video resepi mp4",
                            "is_video": True,
                            "date_utc": "2026-01-20T00:00:00Z",
                            "image_url": "https://cdn.test/clip.mp4",
                            "ai_result": {
                                "is_recipe": True,
                                "confidence": 0.9,
                                "reason": "ok",
                                "title": "Video MP4",
                                "meal_categories": ["main"],
                                "ingredients": ["ayam"],
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )
            report = run_ingest(
                settings,
                fixture_path=fixture,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.candidates, [])
            self.assertEqual(len(report.errors), 1)
            self.assertIn("MP41", report.errors[0])
            self.assertIn("video file", report.errors[0])

    def test_live_video_without_cover_is_rejected_and_next_run_advances_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            new_cursor = {
                "boundary_shortcode": "NOCOVER",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["NOCOVER", "OLD1"],
                "pinned_shortcodes": [],
            }
            post = RawPost(
                "NOCOVER",
                "Video tanpa cover",
                is_video=True,
                date_utc="2026-01-02T00:00:00Z",
            )
            ai = FakeAI(
                {
                    "NOCOVER": AiResult(
                        True, 0.9, "ok", "Video Tanpa Cover", ["main"], ["ayam"]
                    )
                }
            )
            source = FakeSource([post], scan_cursor=new_cursor)
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.candidates, [])
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(report.transient_errors, [])
            state = state_store.load()
            self.assertEqual(state.decisions["NOCOVER"]["status"], "rejected")
            self.assertEqual(
                state.ingest_cursor["boundary_shortcode"], "NOCOVER"
            )

            source_retry = FakeSource([post], scan_cursor=new_cursor)
            report_retry = run_ingest(
                settings,
                source=source_retry,
                ai=FakeAI({}),
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report_retry.errors, [])
            self.assertIn(("state", "NOCOVER"), report_retry.skipped)
            self.assertEqual(
                state_store.load().ingest_cursor["boundary_shortcode"], "NOCOVER"
            )

    def test_transient_cover_fetch_failure_holds_cursor_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            new_cursor = {
                "boundary_shortcode": "TRANS1",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["TRANS1"],
                "pinned_shortcodes": [],
            }
            source = FakeSource(
                [
                    RawPost(
                        "TRANS1",
                        "Resepi baru",
                        image_url="https://cdn.test/cover.jpg",
                    )
                ],
                scan_cursor=new_cursor,
            )
            ai = FakeAI(
                {
                    "TRANS1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.candidates, [])
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(len(report.transient_errors), 1)
            state = state_store.load()
            self.assertNotIn("TRANS1", state.decisions)
            self.assertNotIn("boundary_shortcode", state.ingest_cursor)

    def test_image_dependency_error_is_transient_not_rejected(self):
        class DependencyFailMedia(FakeMedia):
            def upload(self, shortcode: str, image_bytes: bytes):
                raise ImageDependencyError("Pillow missing")

        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            new_cursor = {
                "boundary_shortcode": "DEP1",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["DEP1"],
                "pinned_shortcodes": [],
            }
            source = FakeSource(
                [RawPost("DEP1", "Resepi baru", image_bytes=b"img")],
                scan_cursor=new_cursor,
            )
            ai = FakeAI(
                {
                    "DEP1": AiResult(
                        True, 0.9, "ok", "Resepi Baru", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=DependencyFailMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(len(report.transient_errors), 1)
            state = state_store.load()
            self.assertNotIn("DEP1", state.decisions)
            self.assertNotIn("boundary_shortcode", state.ingest_cursor)

    def test_video_without_cover_image_records_error_and_no_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            source = FakeSource(
                [RawPost("NOCOVER", "Video resepi", is_video=True)]
            )
            ai = FakeAI(
                {
                    "NOCOVER": AiResult(
                        True, 0.9, "ok", "Video Resepi", ["main"], ["ayam"]
                    )
                }
            )
            report = run_ingest(
                settings,
                dry_run=True,
                source=source,
                ai=ai,
                media=FakeMedia(),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.candidates, [])
            self.assertEqual(len(report.errors), 1)
            self.assertIn("NOCOVER", report.errors[0])
            self.assertIn("no cover/image", report.errors[0])
            self.assertNotIn(("video", "NOCOVER"), report.skipped)

    def test_seen_rejected_and_closed_posts_do_not_reappear(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            state = PipelineState()
            state.mark_rejected("REJ1", "h1", "promo", now="2026-01-01T00:00:00Z")
            state.mark_closed("CLOSED1", caption_digest="h2", now="2026-01-01T00:00:00Z")
            state.mark_seen("SEEN1", "h3", now="2026-01-01T00:00:00Z")
            state_store.save(state)

            source = FakeSource(
                [
                    RawPost("REJ1", "Resepi yang ditolak"),
                    RawPost("CLOSED1", "Resepi yang PR ditutup"),
                    RawPost("SEEN1", "Resepi yang sudah dilihat"),
                ],
                images={"REJ1": b"x", "CLOSED1": b"x", "SEEN1": b"x"},
            )
            ai = FakeAI({})  # Any call is an assertion failure.
            publisher = FakePublisher()
            report = run_ingest(
                settings,
                source=source,
                ai=ai,
                media=FakeMedia(),
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.candidates, [])
            self.assertEqual(ai.calls, [])
            self.assertEqual(publisher.calls, [])
            self.assertIsNone(report.pr_title)
            skipped = {(reason, shortcode) for reason, shortcode in report.skipped}
            self.assertEqual(
                skipped,
                {
                    ("state", "REJ1"),
                    ("state", "CLOSED1"),
                    ("state", "SEEN1"),
                },
            )

    def test_dry_run_fixture_is_fully_offline_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe(
                    "DQs-8VdExBg",
                    title="Existing Recipe",
                    caption="Existing caption",
                )
            ]
            settings, _ = make_repo_settings(Path(tmp), recipes)
            data_before = settings.data_file.read_text(encoding="utf-8")
            state_store = StateStore(settings.state_dir)

            report = run_ingest(
                settings,
                fixture_path=SAMPLE_FIXTURE_PATH,
                now=NOW,
                logger=null_logger(),
            )

            self.assertTrue(report.dry_run)
            self.assertEqual(
                [recipe.id for recipe in report.candidates],
                ["SAMPLE001", "SAMPLE003"],
            )
            self.assertEqual(report.candidates[0].title, "Nasi Ayam Kampung")
            self.assertEqual(report.candidates[0].categories, ["main"])
            self.assertEqual(
                report.candidates[0].thumbnailUrl,
                "https://media.test/instagram/SAMPLE001.jpg",
            )
            self.assertEqual(report.candidates[0].createdAt, "2026-01-15T09:30:00Z")
            self.assertEqual(report.candidates[1].title, "Rendang Ayam Cepat")
            self.assertEqual(report.candidates[1].ingredients, [])
            self.assertEqual(
                report.candidates[1].thumbnailUrl,
                "https://media.test/instagram/SAMPLE003.jpg",
            )
            self.assertEqual(report.candidates[1].createdAt, "2026-01-13T07:15:00Z")
            self.assertEqual([item.shortcode for item in report.rejected], ["SAMPLE002"])
            skipped = {(reason, shortcode) for reason, shortcode in report.skipped}
            self.assertNotIn(("video", "SAMPLE003"), skipped)
            self.assertIn(("empty_caption", "SAMPLE004"), skipped)
            self.assertIn(("existing", "DQs-8VdExBg"), skipped)
            self.assertEqual(report.errors, [])
            self.assertIsNotNone(report.pr_body)
            self.assertIn("SAMPLE001", report.pr_body)
            self.assertIn("SAMPLE003", report.pr_body)
            self.assertIn("94%", report.pr_body)
            self.assertIn("88%", report.pr_body)
            self.assertIn("main", report.pr_body)
            self.assertRegex(report.branch, r"^pipeline/ingest-[0-9a-f]{7}$")
            planned = json.loads(report.planned_content)
            self.assertEqual(
                [entry["id"] for entry in planned],
                ["SAMPLE001", "SAMPLE003", "DQs-8VdExBg"],
            )
            self.assertEqual(planned[0]["thumbnailUrl"], "https://media.test/instagram/SAMPLE001.jpg")
            self.assertEqual(planned[1]["thumbnailUrl"], "https://media.test/instagram/SAMPLE003.jpg")

            # Dry-run never mutates data or state files.
            self.assertEqual(settings.data_file.read_text(encoding="utf-8"), data_before)
            self.assertFalse(state_store.path.exists())

    def test_dry_run_normalizes_scheme_less_public_media_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(
                Path(tmp),
                [make_recipe("OLD1")],
                env_extra={"PUBLIC_MEDIA_URL": "storage.resepika.com/"},
            )
            self.assertEqual(
                settings.public_media_url, "https://storage.resepika.com"
            )
            report = run_ingest(
                settings,
                fixture_path=SAMPLE_FIXTURE_PATH,
                now=NOW,
                logger=null_logger(),
            )
            self.assertTrue(report.dry_run)
            self.assertEqual(report.errors, [])
            planned = json.loads(report.planned_content)
            candidates = [entry for entry in planned if entry["id"] != "OLD1"]
            self.assertEqual(len(candidates), 2)
            for entry in candidates:
                self.assertEqual(
                    entry["thumbnailUrl"],
                    f"https://storage.resepika.com/instagram/{entry['id']}.jpg",
                )
                self.assertIn(
                    f"https://storage.resepika.com/instagram/{entry['id']}.jpg",
                    report.pr_body,
                )

    def test_ai_error_does_not_mark_seen_and_low_confidence_rejects(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            source = FakeSource(
                [
                    RawPost("ERR1", "Resepi telur", image_bytes=b"img"),
                    RawPost("LOW1", "Resepi ragu", image_bytes=b"img"),
                    RawPost("REJ1", "Promo", image_bytes=b"img"),
                ]
            )
            ai_first = FakeAI(
                {
                    "ERR1": AIClientError("timeout"),
                    "LOW1": AiResult(True, 0.2, "ragu", "Resepi Ragu", ["main"], ["telur"]),
                    "REJ1": AiResult(False, 0.9, "promo", "", [], []),
                }
            )
            media = FakeMedia()
            publisher = FakePublisher()
            report_first = run_ingest(
                settings,
                source=source,
                ai=ai_first,
                media=media,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report_first.candidates, [])
            self.assertEqual(len(report_first.errors), 1)
            self.assertIn("ERR1", report_first.errors[0])
            self.assertEqual(
                [item.shortcode for item in report_first.rejected], ["LOW1", "REJ1"]
            )
            self.assertIn("ambang", report_first.rejected[0].reason)
            self.assertEqual(publisher.calls, [])
            self.assertEqual(media.uploads, [])
            state_after_first = state_store.load()
            self.assertFalse(state_after_first.is_processed("ERR1"))
            self.assertTrue(state_after_first.is_processed("LOW1"))
            self.assertTrue(state_after_first.is_processed("REJ1"))

            ai_second = FakeAI(
                {
                    "ERR1": AiResult(
                        True, 0.9, "Ada bahan.", "Telur Goreng", ["breakfast"], ["telur"]
                    )
                }
            )
            report_second = run_ingest(
                settings,
                source=source,
                ai=ai_second,
                media=media,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([call["shortcode"] for call in ai_second.calls], ["ERR1"])
            self.assertEqual([recipe.id for recipe in report_second.candidates], ["ERR1"])
            self.assertEqual(len(publisher.calls), 1)
            self.assertEqual([upload["shortcode"] for upload in media.uploads], ["ERR1"])
            skipped = {(reason, shortcode) for reason, shortcode in report_second.skipped}
            self.assertIn(("state", "LOW1"), skipped)
            self.assertIn(("state", "REJ1"), skipped)


class VideoFrameTriageTests(unittest.TestCase):
    CAPTION = "Video resepi nasi lemak, resepi penuh dalam video!"
    JPEG_FRAMES = [b"\xff\xd8\xffframe-one", b"\xff\xd8\xffframe-two"]

    def test_video_frames_are_sent_to_ai_and_cached_separately_from_caption_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            post = RawPost(
                "VID1",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/video.mp4",
            )
            extractor = FakeFrameExtractor(frames=self.JPEG_FRAMES)
            ai = FakeAI(
                {
                    "VID1": AiResult(
                        True,
                        0.9,
                        "Bahan kelihatan dalam video.",
                        "Nasi Lemak Video",
                        ["main"],
                        ["beras", "sambal"],
                    )
                }
            )
            report = run_ingest(
                settings,
                source=FakeSource([post]),
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=extractor,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.errors, [])
            self.assertEqual([recipe.id for recipe in report.candidates], ["VID1"])
            self.assertEqual(
                extractor.calls,
                [{"video_url": "https://cdn.test/video.mp4", "video_path": None}],
            )
            self.assertEqual(ai.calls[0]["images"], self.JPEG_FRAMES)
            state = state_store.load()
            self.assertIsNotNone(state.get_ai("VID1", self.CAPTION, frames_used=True))
            self.assertIsNone(state.get_ai("VID1", self.CAPTION))
            cache_entry = next(iter(state.ai_cache.values()))
            self.assertTrue(cache_entry["framesUsed"])

            # Clearing decisions reuses the vision cache without re-downloading.
            state_store.save(
                PipelineState(ai_cache=state.ai_cache, seen={}, decisions={})
            )
            ai_cached = FakeAI({})
            extractor_cached = FakeFrameExtractor(
                error=AssertionError("cache hit must not download/extract")
            )
            report_cached = run_ingest(
                settings,
                source=FakeSource([post]),
                ai=ai_cached,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=extractor_cached,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report_cached.errors, [])
            self.assertEqual(ai_cached.calls, [])
            self.assertEqual(extractor_cached.calls, [])
            self.assertEqual(
                [recipe.id for recipe in report_cached.candidates], ["VID1"]
            )

    def test_caption_only_cache_is_not_reused_when_video_frames_are_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            state = PipelineState()
            state.put_ai(
                "VID2",
                self.CAPTION,
                AiResult(
                    True, 0.6, "Caption only", "Caption Only Title", [], []
                ).to_dict(),
                now="2026-01-01T00:00:00Z",
                frames_used=False,
            )
            state_store.save(state)
            post = RawPost(
                "VID2",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/video2.mp4",
            )
            ai = FakeAI(
                {
                    "VID2": AiResult(
                        True,
                        0.92,
                        "Resepi dalam frame video.",
                        "Nasi Lemak Frame",
                        ["main"],
                        ["beras"],
                    )
                }
            )
            report = run_ingest(
                settings,
                source=FakeSource([post]),
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=FakeFrameExtractor(frames=self.JPEG_FRAMES),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.errors, [])
            self.assertEqual(len(ai.calls), 1)
            self.assertEqual(ai.calls[0]["images"], self.JPEG_FRAMES)
            reloaded = state_store.load()
            self.assertEqual(
                reloaded.get_ai("VID2", self.CAPTION, frames_used=True)["title"],
                "Nasi Lemak Frame",
            )
            self.assertEqual(
                reloaded.get_ai("VID2", self.CAPTION)["title"],
                "Caption Only Title",
            )

    def test_extraction_failure_falls_back_to_caption_only_and_cursor_advances(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            scan_cursor = {
                "boundary_shortcode": "VIDBAD",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["VIDBAD", "OLD1"],
                "pinned_shortcodes": [],
            }
            post = RawPost(
                "VIDBAD",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/broken.mp4",
            )
            ai = FakeAI(
                {
                    "VIDBAD": AiResult(
                        True, 0.8, "Kapsyen resepi.", "Nasi Lemak Caption", ["main"], []
                    )
                }
            )
            logger = null_logger("tests.pipeline.fallback")
            with self.assertLogs(logger, level="WARNING") as logs:
                report = run_ingest(
                    settings,
                    source=FakeSource([post], scan_cursor=scan_cursor),
                    ai=ai,
                    media=FakeMedia(),
                    publisher=FakePublisher(),
                    state_store=state_store,
                    frame_extractor=FakeFrameExtractor(
                        error=VideoFramesUnavailableError("video unreadable")
                    ),
                    now=NOW,
                    logger=logger,
                )
            self.assertEqual(report.errors, [])
            self.assertEqual(report.transient_errors, [])
            self.assertEqual([recipe.id for recipe in report.candidates], ["VIDBAD"])
            self.assertEqual(ai.calls[0]["images"], [])
            self.assertTrue(
                any("caption-only" in line.lower() for line in logs.output)
            )
            state = state_store.load()
            self.assertIsNotNone(state.get_ai("VIDBAD", self.CAPTION))
            self.assertIsNone(state.get_ai("VIDBAD", self.CAPTION, frames_used=True))
            self.assertEqual(state.ingest_cursor["boundary_shortcode"], "VIDBAD")

    def test_transient_video_download_error_holds_cursor_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            new_cursor = {
                "boundary_shortcode": "VIDTRANS",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["VIDTRANS", "OLD1"],
                "pinned_shortcodes": [],
            }
            post = RawPost(
                "VIDTRANS",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/flaky.mp4",
            )
            ai_fail = FakeAI({})
            report_fail = run_ingest(
                settings,
                source=FakeSource([post], scan_cursor=new_cursor),
                ai=ai_fail,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=FakeFrameExtractor(
                    error=VideoFramesTransientError("HTTP 503")
                ),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(ai_fail.calls, [])
            self.assertEqual(len(report_fail.errors), 1)
            self.assertEqual(len(report_fail.transient_errors), 1)
            self.assertIn("VIDTRANS", report_fail.errors[0])
            state_after_fail = state_store.load()
            self.assertNotIn("VIDTRANS", state_after_fail.decisions)
            self.assertNotIn("boundary_shortcode", state_after_fail.ingest_cursor)
            self.assertIsNone(state_after_fail.get_ai("VIDTRANS", self.CAPTION))

            ai_retry = FakeAI(
                {
                    "VIDTRANS": AiResult(
                        True, 0.9, "Berjaya selepas retry.", "Nasi Lemak Retry", ["main"], []
                    )
                }
            )
            extractor_retry = FakeFrameExtractor(frames=self.JPEG_FRAMES)
            report_retry = run_ingest(
                settings,
                source=FakeSource([post], scan_cursor=new_cursor),
                ai=ai_retry,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=extractor_retry,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report_retry.errors, [])
            self.assertEqual(
                [recipe.id for recipe in report_retry.candidates], ["VIDTRANS"]
            )
            self.assertEqual(ai_retry.calls[0]["images"], self.JPEG_FRAMES)
            self.assertEqual(
                state_store.load().ingest_cursor["boundary_shortcode"], "VIDTRANS"
            )

    def test_pipeline_enforces_frame_count_size_and_jpeg_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(
                Path(tmp),
                [make_recipe("OLD1")],
                env_extra={"VIDEO_FRAME_COUNT": "3"},
            )
            post = RawPost(
                "VIDCAP",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/video.mp4",
            )
            oversized = b"\xff\xd8" + b"x" * MAX_FRAME_BYTES
            frames = [
                b"\xff\xd8frame1",
                b"not-a-jpeg",
                oversized,
                b"\xff\xd8frame2",
                b"\xff\xd8frame3",
                b"\xff\xd8frame4-extra",
            ]
            ai = FakeAI(
                {
                    "VIDCAP": AiResult(
                        True, 0.9, "ok", "Nasi Lemak Caps", ["main"], []
                    )
                }
            )
            logger = null_logger("tests.pipeline.framecaps")
            with self.assertLogs(logger, level="WARNING") as logs:
                report = run_ingest(
                    settings,
                    source=FakeSource([post]),
                    ai=ai,
                    media=FakeMedia(),
                    publisher=FakePublisher(),
                    state_store=StateStore(settings.state_dir),
                    frame_extractor=FakeFrameExtractor(frames=frames),
                    now=NOW,
                    logger=logger,
                )
            self.assertEqual(report.errors, [])
            self.assertEqual(
                ai.calls[0]["images"],
                [b"\xff\xd8frame1", b"\xff\xd8frame2", b"\xff\xd8frame3"],
            )
            self.assertTrue(
                any("dropped 3" in line for line in logs.output), logs.output
            )

    def test_unexpected_extractor_error_is_per_post_transient(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            state_store = StateStore(settings.state_dir)
            new_cursor = {
                "boundary_shortcode": "VIDBOOM",
                "boundary_date_utc": "2026-01-02T00:00:00Z",
                "frontier_shortcodes": ["VIDBOOM"],
                "pinned_shortcodes": [],
            }
            post = RawPost(
                "VIDBOOM",
                self.CAPTION,
                is_video=True,
                image_bytes=b"video-cover",
                video_url="https://cdn.test/boom.mp4",
            )
            ai = FakeAI({})
            report = run_ingest(
                settings,
                source=FakeSource([post], scan_cursor=new_cursor),
                ai=ai,
                media=FakeMedia(),
                publisher=FakePublisher(),
                state_store=state_store,
                frame_extractor=FakeFrameExtractor(error=RuntimeError("boom")),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(ai.calls, [])
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(len(report.transient_errors), 1)
            self.assertIn("video frame extraction failed", report.errors[0])
            state = state_store.load()
            self.assertNotIn("VIDBOOM", state.decisions)
            self.assertNotIn("boundary_shortcode", state.ingest_cursor)

    def test_fixture_video_path_is_extracted_offline_and_sent_to_ai(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, _ = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"fixture-video-bytes")
            thumb = Path(tmp) / "thumb.jpg"
            thumb.write_bytes(
                (SAMPLE_FIXTURE_PATH.parent / "sample-thumb.jpg").read_bytes()
            )
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "VIDFIX",
                            "caption": self.CAPTION,
                            "is_video": True,
                            "video_path": "clip.mp4",
                            "image_path": "thumb.jpg",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            extractor = FakeFrameExtractor(frames=self.JPEG_FRAMES)
            ai = FakeAI(
                {
                    "VIDFIX": AiResult(
                        True, 0.9, "Frame video menunjukkan bahan.", "Nasi Lemak Fixture", ["main"], ["beras"]
                    )
                }
            )
            report = run_ingest(
                settings,
                fixture_path=fixture,
                ai=ai,
                frame_extractor=extractor,
                now=NOW,
                logger=null_logger(),
            )
            self.assertTrue(report.dry_run)
            self.assertEqual(report.errors, [])
            self.assertEqual(
                extractor.calls,
                [{"video_url": None, "video_path": str(clip.resolve())}],
            )
            self.assertEqual(ai.calls[0]["images"], self.JPEG_FRAMES)
            self.assertEqual([recipe.id for recipe in report.candidates], ["VIDFIX"])
            self.assertFalse(StateStore(settings.state_dir).path.exists())


class EnrichPipelineTests(unittest.TestCase):
    def test_enrich_preserves_manual_overrides_uses_cache_and_opens_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe("A1", title="Resepi A", caption="Ayam masak", categories=[], ingredients=[]),
                make_recipe(
                    "B1",
                    title="Manual",
                    caption="Kek",
                    categories=["dessert"],
                    ingredients=["gula"],
                ),
                make_recipe(
                    "C1",
                    title="Minuman C",
                    caption="Air sejuk",
                    categories=["drink"],
                    ingredients=[],
                ),
                make_recipe("D1", title="Kosong", caption="   ", categories=[], ingredients=[]),
            ]
            settings, _ = make_repo_settings(Path(tmp), recipes)
            data_before = settings.data_file.read_text(encoding="utf-8")
            state_store = StateStore(settings.state_dir)
            ai = FakeAI(
                {
                    "A1": AiResult(
                        True,
                        0.85,
                        "Ada bahan ayam.",
                        "Ayam Masak",
                        ["main", "breakfast"],
                        ["ayam", "garam"],
                    ),
                    "C1": AiResult(
                        True,
                        0.8,
                        "Minuman sejuk.",
                        "Air Sejuk",
                        ["snack", "main"],
                        ["air", "gula"],
                    ),
                }
            )
            publisher = FakePublisher()
            report = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([call["shortcode"] for call in ai.calls], ["A1", "C1"])
            self.assertEqual([recipe.id for recipe in report.updated_recipes], ["A1", "C1"])
            by_id = {recipe.id: recipe for recipe in report.updated_recipes}
            self.assertEqual(by_id["A1"].title, "Resepi A")
            self.assertEqual(by_id["A1"].categories, ["main", "breakfast"])
            self.assertEqual(by_id["A1"].ingredients, ["ayam", "garam"])
            # Existing manual categories are preserved; only empty fields are filled.
            self.assertEqual(by_id["C1"].categories, ["drink"])
            self.assertEqual(by_id["C1"].ingredients, ["air", "gula"])
            self.assertEqual(report.skipped, [("empty_caption", "D1")])
            self.assertEqual(len(publisher.calls), 1)
            call = publisher.calls[0]
            self.assertTrue(call["branch_name"].startswith("pipeline/enrich-"))
            content = json.loads(call["files"]["data/recipes.json"])
            content_by_id = {entry["id"]: entry for entry in content}
            self.assertEqual([entry["id"] for entry in content], ["A1", "B1", "C1", "D1"])
            self.assertEqual(content_by_id["A1"]["categories"], ["main", "breakfast"])
            self.assertEqual(content_by_id["B1"]["categories"], ["dessert"])
            self.assertEqual(content_by_id["C1"]["categories"], ["drink"])
            self.assertEqual(content_by_id["C1"]["ingredients"], ["air", "gula"])
            self.assertEqual(content_by_id["D1"]["categories"], [])
            self.assertIn("| Shortcode | Thumbnail | Title | AI categories | Ingredients | Confidence | Reason |", call["pr_body"])
            self.assertIn("A1", call["pr_body"])
            self.assertIn("C1", call["pr_body"])
            self.assertIn("ayam, garam", call["pr_body"])
            self.assertIn("Existing non-empty categories, ingredients and titles", call["pr_body"])
            self.assertIn("Nothing is published until this PR is reviewed and merged", call["pr_body"])
            self.assertEqual(settings.data_file.read_text(encoding="utf-8"), data_before)

            state = state_store.load()
            self.assertEqual(state.decisions["A1"]["status"], "pr_opened")
            self.assertEqual(state.decisions["A1"]["kind"], "enrich")
            self.assertTrue(state.is_processed("A1", caption_hash("Ayam masak")))
            self.assertIsNotNone(state.get_ai("A1", "Ayam masak"))

            # Same caption + state decision skips without calling AI or opening another PR.
            ai_skip = FakeAI({})
            report_second = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai_skip,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(ai_skip.calls, [])
            self.assertEqual(report_second.updated_recipes, [])
            self.assertEqual(len(publisher.calls), 1)
            skipped = {(reason, shortcode) for reason, shortcode in report_second.skipped}
            self.assertIn(("state", "A1"), skipped)
            self.assertIn(("state", "C1"), skipped)

            # Cache is keyed by shortcode + caption hash: reuse cached result if decisions are cleared.
            cache_only = PipelineState(ai_cache=state.ai_cache, seen={}, decisions={})
            state_store.save(cache_only)
            ai_cache = FakeAI({})
            publisher_cached = FakePublisher()
            report_cached = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai_cache,
                publisher=publisher_cached,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(ai_cache.calls, [])
            self.assertEqual([recipe.id for recipe in report_cached.updated_recipes], ["A1", "C1"])
            self.assertEqual(len(publisher_cached.calls), 1)

    def test_enrich_respects_limit_and_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe("R1", caption="Promo satu"),
                make_recipe("R2", caption="Resepi dua"),
                make_recipe("R3", caption="Resepi tiga"),
            ]
            settings, _ = make_repo_settings(Path(tmp), recipes)
            state_store = StateStore(settings.state_dir)
            ai = FakeAI(
                {
                    "R1": AiResult(False, 0.1, "promo", "", [], []),
                    "R2": AiResult(True, 0.9, "ok", "Ignored Title", ["main"], ["ayam"]),
                }
            )
            publisher = FakePublisher()
            report = run_enrich_existing(
                settings,
                dry_run=False,
                limit=2,
                ai=ai,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([call["shortcode"] for call in ai.calls], ["R1", "R2"])
            self.assertEqual([item.shortcode for item in report.rejected], ["R1"])
            self.assertEqual([recipe.id for recipe in report.updated_recipes], ["R2"])
            self.assertEqual(len(publisher.calls), 1)
            state = state_store.load()
            self.assertTrue(state.is_processed("R1"))
            self.assertTrue(state.is_processed("R2"))
            self.assertFalse(state.is_processed("R3"))
            # Existing title preserved even when AI returns another title.
            self.assertEqual(report.updated_recipes[0].title, "Recipe R2")

    def test_enrich_runs_for_recipe_with_ingest_pr_opened_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe(
                    "I1",
                    title="Ingested Recipe",
                    caption="Ayam masak",
                    categories=[],
                    ingredients=[],
                )
            ]
            settings, _ = make_repo_settings(Path(tmp), recipes)
            state_store = StateStore(settings.state_dir)
            state = PipelineState()
            state.mark_pr_opened(
                "I1",
                caption_hash("Ayam masak"),
                pr_url="https://github.test/owner/repo/pull/8",
                branch="pipeline/ingest-abc1234",
                kind="ingest",
                now="2026-01-01T00:00:00Z",
                pr_number=8,
            )
            state_store.save(state)
            ai = FakeAI(
                {
                    "I1": AiResult(
                        True, 0.9, "ok", "Ingested Recipe", ["main"], ["ayam"]
                    )
                }
            )
            publisher = FakePublisher()
            report = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual([call["shortcode"] for call in ai.calls], ["I1"])
            self.assertEqual([recipe.id for recipe in report.updated_recipes], ["I1"])
            self.assertEqual(report.updated_recipes[0].categories, ["main"])
            self.assertEqual(report.updated_recipes[0].ingredients, ["ayam"])
            self.assertEqual(len(publisher.calls), 1)

    def test_enrich_uses_remote_base_data_and_preserves_manual_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_recipes = [
                make_recipe(
                    "A1",
                    title="Resepi A",
                    caption="Ayam masak",
                    categories=[],
                    ingredients=[],
                )
            ]
            settings, _ = make_repo_settings(Path(tmp), local_recipes)
            remote_recipes = [
                make_recipe(
                    "A1",
                    title="Resepi A",
                    caption="Ayam masak",
                    categories=["manual"],
                    ingredients=[],
                ),
                make_recipe(
                    "REMOTE1",
                    title="Remote Newer",
                    categories=["main"],
                    ingredients=["beras"],
                ),
            ]
            publisher = FakePublisher(remote_content=serialize_recipes(remote_recipes))
            ai = FakeAI(
                {
                    "A1": AiResult(
                        True, 0.8, "ok", "Ignored Title", ["main"], ["ayam"]
                    )
                }
            )
            report = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai,
                publisher=publisher,
                state_store=StateStore(settings.state_dir),
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(publisher.fetch_calls, [("data/recipes.json", "main")])
            self.assertEqual([recipe.id for recipe in report.updated_recipes], ["A1"])
            updated = report.updated_recipes[0]
            self.assertEqual(updated.categories, ["manual"])
            self.assertEqual(updated.ingredients, ["ayam"])
            content = json.loads(
                publisher.calls[0]["files"]["data/recipes.json"]
            )
            self.assertEqual([entry["id"] for entry in content], ["A1", "REMOTE1"])
            self.assertEqual(content[0]["categories"], ["manual"])
            self.assertEqual(content[0]["ingredients"], ["ayam"])
            self.assertEqual(content[1]["title"], "Remote Newer")

    def test_enrich_rebases_preserving_concurrent_manual_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_recipes = [
                make_recipe(
                    "A1",
                    title="Resepi A",
                    caption="Ayam masak",
                    categories=[],
                    ingredients=[],
                )
            ]
            settings, _ = make_repo_settings(Path(tmp), local_recipes)
            remote_initial = serialize_recipes(
                [
                    make_recipe(
                        "A1",
                        title="Resepi A",
                        caption="Ayam masak",
                        categories=[],
                        ingredients=[],
                    ),
                    make_recipe(
                        "REMOTE1",
                        title="Remote Newer",
                        categories=["main"],
                        ingredients=["beras"],
                    ),
                ]
            )
            concurrent_a1 = make_recipe(
                "A1",
                title="Resepi A",
                caption="Ayam masak",
                categories=["concurrent"],
                ingredients=["manual ing"],
            )
            remote_rebase = serialize_recipes(
                [
                    concurrent_a1,
                    make_recipe(
                        "REMOTE1",
                        title="Remote Newer",
                        categories=["main"],
                        ingredients=["beras"],
                    ),
                ]
            )
            publisher = FakePublisher(
                remote_content=remote_initial,
                rebase_content=remote_rebase,
            )
            ai = FakeAI(
                {
                    "A1": AiResult(
                        True, 0.8, "ok", "Ignored Title", ["main"], ["ayam"]
                    )
                }
            )
            state_store = StateStore(settings.state_dir)
            report = run_enrich_existing(
                settings,
                dry_run=False,
                limit=10,
                ai=ai,
                publisher=publisher,
                state_store=state_store,
                now=NOW,
                logger=null_logger(),
            )
            self.assertEqual(report.updated_recipes, [])
            content = json.loads(
                publisher.calls[0]["files"]["data/recipes.json"]
            )
            by_id = {entry["id"]: entry for entry in content}
            self.assertEqual(by_id["A1"]["categories"], ["concurrent"])
            self.assertEqual(by_id["A1"]["ingredients"], ["manual ing"])
            self.assertIn("REMOTE1", by_id)
            self.assertNotIn("A1", state_store.load().decisions)

    def test_enrich_dry_run_is_offline_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe(
                    "A1",
                    title="Nasi Ayam",
                    caption="Resepi nasi ayam mudah",
                    categories=[],
                    ingredients=[],
                )
            ]
            settings, _ = make_repo_settings(Path(tmp), recipes)
            data_before = settings.data_file.read_text(encoding="utf-8")
            state_store = StateStore(settings.state_dir)
            report = run_enrich_existing(
                settings,
                dry_run=True,
                limit=1,
                logger=null_logger(),
            )
            self.assertTrue(report.dry_run)
            self.assertEqual([recipe.id for recipe in report.updated_recipes], ["A1"])
            self.assertIn("main", report.updated_recipes[0].categories)
            self.assertIsNotNone(report.pr_body)
            self.assertIn("A1", report.pr_body)
            self.assertIsNone(report.pull_request)
            self.assertEqual(settings.data_file.read_text(encoding="utf-8"), data_before)
            self.assertFalse(state_store.path.exists())
            planned = json.loads(report.planned_content)
            self.assertEqual(planned[0]["categories"], report.updated_recipes[0].categories)


if __name__ == "__main__":
    unittest.main()
