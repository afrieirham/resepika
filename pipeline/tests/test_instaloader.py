import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from resepika_pipeline.http_utils import read_limited
from resepika_pipeline.instaloader_source import (
    CoverImageUnavailableError,
    FixtureSource,
    InstaloaderSource,
    RawPost,
    default_fixture_path,
)

from _support import SAMPLE_FIXTURE_PATH


class FakePost:
    def __init__(
        self,
        shortcode,
        caption,
        *,
        is_video=False,
        date_utc=None,
        url=None,
        node=None,
        video_url=None,
    ):
        self.shortcode = shortcode
        self.caption = caption
        self.is_video = is_video
        self.date_utc = date_utc
        self.url = url
        self._node = node or {}
        self.video_url = video_url


class FakeProfile:
    def __init__(self, posts):
        self._posts = posts

    def get_posts(self):
        return iter(self._posts)


class FakeLoader:
    def __init__(self, posts):
        self.posts = posts
        self.context = object()
        self.loaded_profiles = []


class FakeProfileClass:
    """Stand-in for instaloader.Profile in the mocked source test."""

    posts: list = []
    loaded_profiles: list[str] = []

    @staticmethod
    def from_username(context, username):
        FakeProfileClass.loaded_profiles.append(username)
        return FakeProfile(FakeProfileClass.posts)


class InstaloaderSourceTests(unittest.TestCase):
    def test_mocked_instaloader_posts_and_max_posts(self):
        posts = [
            FakePost(
                "SC1",
                "Resepi satu",
                date_utc=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
                url="https://cdn.test/1.jpg",
            ),
            FakePost(
                "SC2",
                None,
                is_video=True,
                url="https://cdn.test/cover2.jpg",
            ),
            FakePost("SC3", "Ketiga", url="https://cdn.test/3.jpg"),
        ]
        loader = FakeLoader(posts)
        FakeProfileClass.posts = posts
        FakeProfileClass.loaded_profiles = []
        fake_module = types.ModuleType("instaloader")
        fake_module.Profile = FakeProfileClass
        source = InstaloaderSource(
            profile="khairulaming",
            session_file=Path("/tmp/does-not-matter"),
            max_posts=2,
            loader=loader,
        )
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual(FakeProfileClass.loaded_profiles, ["khairulaming"])
        self.assertEqual([post.shortcode for post in raw_posts], ["SC1", "SC2"])
        self.assertEqual(raw_posts[0].caption, "Resepi satu")
        self.assertEqual(raw_posts[0].date_utc, "2026-01-02T03:04:05Z")
        self.assertEqual(raw_posts[0].image_url, "https://cdn.test/1.jpg")
        self.assertFalse(raw_posts[0].is_video)
        self.assertTrue(raw_posts[1].is_video)
        self.assertEqual(raw_posts[1].caption, "")
        self.assertEqual(raw_posts[1].image_url, "https://cdn.test/cover2.jpg")
        self.assertIsNone(source.last_scan_cursor)  # capped before feed end

    def _source_for_posts(self, posts, max_posts=None):
        loader = FakeLoader(posts)
        FakeProfileClass.posts = posts
        FakeProfileClass.loaded_profiles = []
        fake_module = types.ModuleType("instaloader")
        fake_module.Profile = FakeProfileClass
        source = InstaloaderSource(
            profile="khairulaming",
            session_file=Path("/tmp/does-not-matter"),
            max_posts=max_posts,
            loader=loader,
        )
        return source, fake_module

    def test_first_run_without_cursor_scans_full_history_and_builds_cursor(self):
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        posts = [
            FakePost(
                f"SC{i}",
                f"Caption {i}",
                date_utc=base + timedelta(days=100 - i),
                url=f"https://cdn.test/{i}.jpg",
            )
            for i in range(25)
        ]
        source, fake_module = self._source_for_posts(posts)
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual(len(raw_posts), 25)
        cursor = source.last_scan_cursor
        self.assertIsNotNone(cursor)
        self.assertEqual(cursor["boundary_shortcode"], "SC0")
        self.assertEqual(cursor["boundary_date_utc"], "2026-04-11T00:00:00Z")
        self.assertEqual(cursor["frontier_shortcodes"][0], "SC0")
        self.assertEqual(len(cursor["frontier_shortcodes"]), 25)
        self.assertEqual(cursor["pinned_shortcodes"], [])

    def test_incremental_scan_stops_at_boundary_and_skips_pinned_posts(self):
        posts = [
            FakePost(
                "PIN1",
                "Pinned",
                date_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
                url="https://cdn.test/pin.jpg",
            ),
            FakePost(
                "NEW2",
                "New two",
                date_utc=datetime(2026, 5, 3, tzinfo=timezone.utc),
                url="https://cdn.test/new2.jpg",
            ),
            FakePost(
                "NEW1",
                "New one",
                date_utc=datetime(2026, 5, 2, tzinfo=timezone.utc),
                url="https://cdn.test/new1.jpg",
            ),
            FakePost(
                "SC3",
                "Boundary",
                date_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
                url="https://cdn.test/3.jpg",
            ),
            FakePost(
                "SC4",
                "Old",
                date_utc=datetime(2026, 4, 30, tzinfo=timezone.utc),
                url="https://cdn.test/4.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "SC3",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["PIN1", "SC3", "SC4"],
            "pinned_shortcodes": ["PIN1"],
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual([post.shortcode for post in raw_posts], ["NEW2", "NEW1"])
        new_cursor = source.last_scan_cursor
        self.assertEqual(new_cursor["boundary_shortcode"], "NEW2")
        self.assertEqual(new_cursor["boundary_date_utc"], "2026-05-03T00:00:00Z")
        self.assertEqual(new_cursor["pinned_shortcodes"], ["PIN1"])
        self.assertIn("SC3", new_cursor["frontier_shortcodes"])

    def test_deleted_boundary_falls_back_to_known_frontier(self):
        posts = [
            FakePost(
                "PIN1",
                "Pinned",
                date_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
                url="https://cdn.test/pin.jpg",
            ),
            FakePost(
                "NEW1",
                "New one",
                date_utc=datetime(2026, 5, 2, tzinfo=timezone.utc),
                url="https://cdn.test/new1.jpg",
            ),
            FakePost(
                "OLD1",
                "Old one",
                date_utc=datetime(2026, 4, 30, tzinfo=timezone.utc),
                url="https://cdn.test/old1.jpg",
            ),
            FakePost(
                "OLD2",
                "Old two",
                date_utc=datetime(2026, 4, 29, tzinfo=timezone.utc),
                url="https://cdn.test/old2.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "GONE",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["GONE", "OLD1", "OLD2"],
            "pinned_shortcodes": ["PIN1"],
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual([post.shortcode for post in raw_posts], ["NEW1"])
        self.assertEqual(source.last_scan_cursor["boundary_shortcode"], "NEW1")

    def test_zero_or_unset_max_posts_scans_full_feed(self):
        posts = [
            FakePost(
                f"S{i}",
                f"Caption {i}",
                date_utc=datetime(2026, 1, 20 - i, tzinfo=timezone.utc),
                url=f"https://cdn.test/{i}.jpg",
            )
            for i in range(5)
        ]
        for max_posts in (None, 0):
            with self.subTest(max_posts=max_posts):
                source, fake_module = self._source_for_posts(
                    posts, max_posts=max_posts
                )
                with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
                    raw_posts = list(source.iter_posts())
                self.assertEqual(len(raw_posts), 5)
                self.assertIsNotNone(source.last_scan_cursor)

    def test_newly_pinned_frontier_post_and_pinned_boundary_do_not_stall(self):
        posts = [
            FakePost(
                "PINOLD",
                "Newly pinned old",
                date_utc=datetime(2026, 4, 30, tzinfo=timezone.utc),
                url="https://cdn.test/pinold.jpg",
            ),
            FakePost(
                "BOUND",
                "Pinned boundary",
                date_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
                url="https://cdn.test/bound.jpg",
            ),
            FakePost(
                "NEW",
                "New post",
                date_utc=datetime(2026, 5, 2, tzinfo=timezone.utc),
                url="https://cdn.test/new.jpg",
            ),
            FakePost(
                "OLD1",
                "Old one",
                date_utc=datetime(2026, 4, 29, tzinfo=timezone.utc),
                url="https://cdn.test/old1.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "BOUND",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["PINOLD", "BOUND", "OLD1"],
            "pinned_shortcodes": [],
            "profile": "khairulaming",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual([post.shortcode for post in raw_posts], ["NEW"])
        new_cursor = source.last_scan_cursor
        self.assertEqual(new_cursor["boundary_shortcode"], "NEW")
        self.assertEqual(new_cursor["boundary_date_utc"], "2026-05-02T00:00:00Z")
        self.assertIn("PINOLD", new_cursor["pinned_shortcodes"])
        self.assertIn("OLD1", new_cursor["frontier_shortcodes"])

    def test_pinned_boundary_only_does_not_stall(self):
        posts = [
            FakePost(
                "BOUND",
                "Pinned boundary",
                date_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
                url="https://cdn.test/bound.jpg",
            ),
            FakePost(
                "NEW",
                "New post",
                date_utc=datetime(2026, 5, 2, tzinfo=timezone.utc),
                url="https://cdn.test/new.jpg",
            ),
            FakePost(
                "OLD1",
                "Old one",
                date_utc=datetime(2026, 4, 29, tzinfo=timezone.utc),
                url="https://cdn.test/old1.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "BOUND",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["BOUND", "OLD1"],
            "pinned_shortcodes": [],
            "profile": "khairulaming",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual([post.shortcode for post in raw_posts], ["NEW"])
        self.assertEqual(source.last_scan_cursor["boundary_shortcode"], "NEW")

    def test_new_pinned_post_newer_than_boundary_is_yielded(self):
        posts = [
            FakePost(
                "PINNEW",
                "New pinned post",
                date_utc=datetime(2026, 5, 2, tzinfo=timezone.utc),
                url="https://cdn.test/pinnew.jpg",
            ),
            FakePost(
                "NEWER",
                "Newer post",
                date_utc=datetime(2026, 5, 3, tzinfo=timezone.utc),
                url="https://cdn.test/newer.jpg",
            ),
            FakePost(
                "BOUND",
                "Boundary",
                date_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
                url="https://cdn.test/bound.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "BOUND",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["BOUND"],
            "pinned_shortcodes": [],
            "profile": "khairulaming",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual(
            [post.shortcode for post in raw_posts], ["PINNEW", "NEWER"]
        )
        new_cursor = source.last_scan_cursor
        self.assertEqual(new_cursor["boundary_shortcode"], "NEWER")
        self.assertNotIn("PINNEW", new_cursor["pinned_shortcodes"])

    def test_cursor_is_ignored_when_profile_changes(self):
        posts = [
            FakePost(
                "NEWPROF1",
                "New profile post",
                date_utc=datetime(2026, 4, 1, tzinfo=timezone.utc),
                url="https://cdn.test/p1.jpg",
            ),
            FakePost(
                "NEWPROF2",
                "New profile older",
                date_utc=datetime(2026, 3, 1, tzinfo=timezone.utc),
                url="https://cdn.test/p2.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "OTHER",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["OTHER"],
            "pinned_shortcodes": ["OTHER", "NEWPROF1"],
            "profile": "other-profile",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual(
            [post.shortcode for post in raw_posts], ["NEWPROF1", "NEWPROF2"]
        )
        self.assertEqual(
            source.last_scan_cursor["boundary_shortcode"], "NEWPROF1"
        )

    def test_deleted_boundary_and_frontier_falls_back_to_yielding_posts(self):
        posts = [
            FakePost(
                "OLD1",
                "Old one",
                date_utc=datetime(2026, 4, 30, tzinfo=timezone.utc),
                url="https://cdn.test/old1.jpg",
            ),
            FakePost(
                "OLD2",
                "Old two",
                date_utc=datetime(2026, 4, 29, tzinfo=timezone.utc),
                url="https://cdn.test/old2.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "GONE",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["GONE"],
            "pinned_shortcodes": [],
            "profile": "khairulaming",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual([post.shortcode for post in raw_posts], ["OLD1", "OLD2"])
        self.assertEqual(source.last_scan_cursor["boundary_shortcode"], "OLD1")

    def test_quiet_run_preserves_previous_frontier_window(self):
        posts = [
            FakePost(
                "PIN1",
                "Pinned",
                date_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
                url="https://cdn.test/pin.jpg",
            ),
            FakePost(
                "BOUND",
                "Boundary",
                date_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
                url="https://cdn.test/bound.jpg",
            ),
            FakePost(
                "OLD1",
                "Old one",
                date_utc=datetime(2026, 4, 30, tzinfo=timezone.utc),
                url="https://cdn.test/old1.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        cursor = {
            "boundary_shortcode": "BOUND",
            "boundary_date_utc": "2026-05-01T00:00:00Z",
            "frontier_shortcodes": ["PIN1", "BOUND", "OLD1", "OLD2"],
            "pinned_shortcodes": ["PIN1"],
            "profile": "khairulaming",
        }
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts(cursor=cursor))
        self.assertEqual(raw_posts, [])
        new_cursor = source.last_scan_cursor
        self.assertEqual(new_cursor["boundary_shortcode"], "BOUND")
        self.assertEqual(
            new_cursor["frontier_shortcodes"],
            ["PIN1", "BOUND", "OLD1", "OLD2"],
        )

    def test_fractional_second_dates_are_normalized_before_ordering(self):
        posts = [
            FakePost(
                "FRAC",
                "Fractional",
                date_utc="2026-05-01T00:00:00.500Z",
                url="https://cdn.test/frac.jpg",
            ),
            FakePost(
                "WHOLE",
                "Whole second",
                date_utc="2026-05-01T00:00:00Z",
                url="https://cdn.test/whole.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual(raw_posts[0].date_utc, "2026-05-01T00:00:00Z")
        self.assertEqual(source.last_scan_cursor["boundary_shortcode"], "FRAC")
        self.assertEqual(
            source.last_scan_cursor["boundary_date_utc"],
            "2026-05-01T00:00:00Z",
        )

    def test_malformed_shortcode_post_is_skipped_without_aborting_feed(self):
        class BrokenShortcodePost:
            caption = "Broken"
            date_utc = datetime(2026, 1, 1, tzinfo=timezone.utc)
            url = "https://cdn.test/broken.jpg"

            @property
            def shortcode(self):
                raise KeyError("shortcode")

            @property
            def is_video(self):
                return False

        posts = [
            BrokenShortcodePost(),
            FakePost(
                "GOOD1",
                "Good post",
                date_utc=datetime(2025, 12, 31, tzinfo=timezone.utc),
                url="https://cdn.test/good.jpg",
            ),
        ]
        source, fake_module = self._source_for_posts(posts)
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            with self.assertLogs(source.logger, level="WARNING"):
                raw_posts = list(source.iter_posts())
        self.assertEqual([post.shortcode for post in raw_posts], ["GOOD1"])

    def test_broken_date_and_video_properties_do_not_abort_feed(self):
        class BrokenPost:
            shortcode = "BROKEN1"
            caption = "Resepi tetap"
            url = "https://cdn.test/cover.jpg"

            @property
            def is_video(self):
                raise KeyError("is_video")

            @property
            def date_utc(self):
                raise KeyError("date")

        source, fake_module = self._source_for_posts([BrokenPost()])
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual([post.shortcode for post in raw_posts], ["BROKEN1"])
        self.assertFalse(raw_posts[0].is_video)
        self.assertIsNone(raw_posts[0].date_utc)
        self.assertEqual(raw_posts[0].image_url, "https://cdn.test/cover.jpg")

    def test_fetch_image_rejects_non_http_and_malformed_urls(self):
        source, _ = self._source_for_posts([], max_posts=None)
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("should not request non-http URL"),
        ):
            for bad_url in (
                "file:///etc/hostname",
                "ftp://cdn.test/cover.jpg",
                "http://[bad",
            ):
                with self.subTest(url=bad_url):
                    with self.assertRaises(CoverImageUnavailableError):
                        source.fetch_image(
                            RawPost("BADURL", "video", image_url=bad_url)
                        )

    def test_fetch_image_refuses_video_url_and_non_image_response(self):
        source, _ = self._source_for_posts([], max_posts=None)
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("should not request video URL"),
        ):
            with self.assertRaises(CoverImageUnavailableError):
                source.fetch_image(
                    RawPost(
                        "VID",
                        "video",
                        image_url="https://cdn.test/clip.mp4",
                    )
                )

        class NonImageResponse:
            headers = {"Content-Type": "video/mp4"}

            def geturl(self):
                return "https://cdn.test/cover"

            def read(self, size):
                raise AssertionError("should not read non-image body")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch(
            "urllib.request.urlopen", return_value=NonImageResponse()
        ):
            with self.assertRaises(CoverImageUnavailableError):
                source.fetch_image(
                    RawPost(
                        "VID2",
                        "video",
                        image_url="https://cdn.test/cover",
                    )
                )

        class ImageResponse:
            headers = {"Content-Type": "image/webp"}

            def __init__(self):
                self.chunks = [b"webp-bytes"]

            def geturl(self):
                return "https://cdn.test/cover.webp"

            def read(self, size):
                return self.chunks.pop(0) if self.chunks else b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=ImageResponse()):
            self.assertEqual(
                source.fetch_image(
                    RawPost(
                        "VID3",
                        "video",
                        image_url="https://cdn.test/cover.webp",
                    )
                ),
                b"webp-bytes",
            )

        with mock.patch(
            "resepika_pipeline.instaloader_source.read_limited",
            side_effect=ValueError("Response exceeds limit"),
        ):
            with mock.patch(
                "urllib.request.urlopen", return_value=ImageResponse()
            ):
                with self.assertRaises(CoverImageUnavailableError):
                    source.fetch_image(
                        RawPost(
                            "VID4",
                            "video",
                            image_url="https://cdn.test/huge.webp",
                        )
                    )

    def test_video_posts_use_cover_image_url_with_fallback_and_mp4_guard(self):
        posts = [
            FakePost(
                "VID1",
                "Video resepi satu",
                is_video=True,
                url="https://cdn.test/cover.jpg",
                video_url="https://cdn.test/reel1.mp4",
            ),
            FakePost(
                "VID2",
                "Video resepi dua",
                is_video=True,
                url="https://cdn.test/video.mp4",
                node={"display_url": "https://cdn.test/fallback.webp"},
                video_url="https://cdn.test/reel2.mp4",
            ),
            FakePost(
                "VID3",
                "Video tanpa cover",
                is_video=True,
                url="https://cdn.test/video.mp4",
                node={},
            ),
        ]
        loader = FakeLoader(posts)
        FakeProfileClass.posts = posts
        FakeProfileClass.loaded_profiles = []
        fake_module = types.ModuleType("instaloader")
        fake_module.Profile = FakeProfileClass
        source = InstaloaderSource(
            profile="khairulaming",
            session_file=Path("/tmp/does-not-matter"),
            max_posts=10,
            loader=loader,
        )
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual(
            [post.shortcode for post in raw_posts], ["VID1", "VID2", "VID3"]
        )
        self.assertTrue(all(post.is_video for post in raw_posts))
        self.assertEqual(raw_posts[0].image_url, "https://cdn.test/cover.jpg")
        self.assertEqual(raw_posts[1].image_url, "https://cdn.test/fallback.webp")
        self.assertIsNone(raw_posts[2].image_url)
        self.assertEqual(raw_posts[0].video_url, "https://cdn.test/reel1.mp4")
        self.assertEqual(raw_posts[1].video_url, "https://cdn.test/reel2.mp4")
        self.assertIsNone(raw_posts[2].video_url)
        self.assertIsNone(source.fetch_image(raw_posts[2]))

    def test_video_url_extraction_is_defensive_for_broken_properties(self):
        posts = [
            FakePost(
                "GOODV",
                "Video",
                is_video=True,
                url="https://cdn.test/cover.jpg",
                video_url="  https://cdn.test/reel.mp4  ",
            ),
            FakePost(
                "NONEV",
                "Video",
                is_video=True,
                url="https://cdn.test/cover.jpg",
                video_url=None,
            ),
            FakePost(
                "IMG1",
                "Gambar",
                is_video=False,
                url="https://cdn.test/1.jpg",
                video_url="https://cdn.test/not-a-video-post.mp4",
            ),
        ]
        # Broken video_url property must not abort the feed.
        class BrokenVideoPost:
            shortcode = "BROKENV"
            caption = "Video"
            is_video = True
            date_utc = None
            url = "https://cdn.test/cover.jpg"
            _node = {}

            @property
            def video_url(self):
                raise KeyError("video_url")

        posts.append(BrokenVideoPost())
        source, fake_module = self._source_for_posts(posts, max_posts=10)
        with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
            raw_posts = list(source.iter_posts())
        self.assertEqual(
            [post.shortcode for post in raw_posts],
            ["GOODV", "NONEV", "IMG1", "BROKENV"],
        )
        self.assertEqual(raw_posts[0].video_url, "https://cdn.test/reel.mp4")
        self.assertIsNone(raw_posts[1].video_url)
        self.assertIsNone(raw_posts[2].video_url)
        self.assertIsNone(raw_posts[3].video_url)

    def test_create_loader_loads_session_file_and_disables_downloads(self):
        instances = []

        class FakeInstaloaderClass:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.session_calls = []
                instances.append(self)

            def load_session_from_file(self, username, filename):
                self.session_calls.append((username, filename))

        fake_module = types.ModuleType("instaloader")
        fake_module.Instaloader = FakeInstaloaderClass
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            session_file = tmp_path / "instagram-session"
            session_file.write_text("secret-session", encoding="utf-8")
            with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
                source = InstaloaderSource(
                    profile="chef",
                    session_file=session_file,
                    state_dir=tmp_path,
                )
                loader = source._get_loader()
            self.assertEqual(len(instances), 1)
            self.assertIs(loader, instances[0])
            self.assertFalse(loader.kwargs["download_videos"])
            self.assertFalse(loader.kwargs["download_pictures"])
            self.assertFalse(loader.kwargs["download_video_thumbnails"])
            self.assertEqual(
                loader.session_calls, [("chef", str(session_file))]
            )
            self.assertTrue(loader.kwargs["dirname_pattern"].endswith("ig-cache"))

    def test_create_loader_warns_when_session_missing(self):
        class FakeInstaloaderClass:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        fake_module = types.ModuleType("instaloader")
        fake_module.Instaloader = FakeInstaloaderClass
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with mock.patch.dict(sys.modules, {"instaloader": fake_module}):
                source = InstaloaderSource(
                    profile="chef",
                    session_file=tmp_path / "missing-session",
                    state_dir=tmp_path,
                )
                with self.assertLogs(source.logger, level="WARNING") as logs:
                    loader = source._get_loader()
            self.assertIsNotNone(loader)
            self.assertTrue(
                any("session file" in line and "missing" in line.lower() for line in logs.output)
            )

    def test_fixture_source_reads_local_posts_and_images(self):
        self.assertTrue(default_fixture_path().exists())
        source = FixtureSource(SAMPLE_FIXTURE_PATH)
        posts = list(source.iter_posts())
        self.assertEqual([post.shortcode for post in posts], [
            "SAMPLE001",
            "SAMPLE002",
            "SAMPLE003",
            "SAMPLE004",
            "DQs-8VdExBg",
        ])
        first = posts[0]
        self.assertIsNotNone(first.ai_result)
        self.assertIsNone(first.image_bytes)
        image_bytes = source.fetch_image(first)
        self.assertTrue(image_bytes and image_bytes.startswith(b"\xff\xd8"))
        self.assertEqual(source.fetch_image(first), image_bytes)
        self.assertTrue(posts[2].is_video)
        self.assertIsNotNone(posts[2].ai_result)
        video_cover = source.fetch_image(posts[2])
        self.assertTrue(video_cover and video_cover.startswith(b"\xff\xd8"))
        self.assertIsNone(posts[3].ai_result)

    def test_fixture_source_reads_optional_video_path_and_ignores_video_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "posts.json"
            (Path(tmp) / "clip.mp4").write_bytes(b"fake-video")
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "FVID1",
                            "caption": "Video fixture",
                            "is_video": True,
                            "video_path": "clip.mp4",
                            "video_url": "https://cdn.test/never-fetched-in-offline.json",
                        },
                        {
                            "shortcode": "FURL1",
                            "caption": "URL only",
                            "is_video": True,
                            "video_url": "https://cdn.test/never-fetched.mp4",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            posts = list(FixtureSource(fixture).iter_posts())
            self.assertEqual(
                posts[0].video_path, str((Path(tmp) / "clip.mp4").resolve())
            )
            self.assertIsNone(posts[0].video_url)
            self.assertIsNone(posts[1].video_path)
            self.assertIsNone(posts[1].video_url)

    def test_fixture_missing_image_fails_lazily_per_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "posts.json"
            fixture.write_text(
                '[{"shortcode": "MISS1", "caption": "x", "image_path": "missing.jpg"}]',
                encoding="utf-8",
            )
            source = FixtureSource(fixture)
            posts = list(source.iter_posts())
            self.assertEqual([post.shortcode for post in posts], ["MISS1"])
            with self.assertRaises(OSError):
                source.fetch_image(posts[0])

    def test_fixture_dates_are_normalized_to_utc_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "posts.json"
            fixture.write_text(
                '[{"shortcode": "DATE1", "caption": "x", "date_utc": "2026-01-02T03:04:05.500+00:00"}]',
                encoding="utf-8",
            )
            posts = list(FixtureSource(fixture).iter_posts())
            self.assertEqual(posts[0].date_utc, "2026-01-02T03:04:05Z")

    def test_read_limited_reads_until_eof_and_enforces_cap(self):
        class ChunkedResponse:
            def __init__(self, chunks):
                self.chunks = list(chunks)

            def read(self, size):
                return self.chunks.pop(0) if self.chunks else b""

        self.assertEqual(
            read_limited(ChunkedResponse([b"ab", b"cd", b"ef"]), 6, chunk_size=2),
            b"abcdef",
        )
        with self.assertRaises(ValueError):
            read_limited(ChunkedResponse([b"abc", b"def"]), 5, chunk_size=3)

    def test_fixture_source_rejects_invalid_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"posts": "nope"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                FixtureSource(bad)
            bad.write_text('[{"shortcode": "../escape", "caption": "x"}]', encoding="utf-8")
            source = FixtureSource(bad)
            with self.assertRaises(Exception):
                list(source.iter_posts())


if __name__ == "__main__":
    unittest.main()
