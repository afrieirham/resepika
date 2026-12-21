import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from resepika_pipeline.http_utils import read_limited
from resepika_pipeline.instaloader_source import (
    FixtureSource,
    InstaloaderSource,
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
    ):
        self.shortcode = shortcode
        self.caption = caption
        self.is_video = is_video
        self.date_utc = date_utc
        self.url = url
        self._node = node or {}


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

    def test_video_posts_use_cover_image_url_with_fallback_and_mp4_guard(self):
        posts = [
            FakePost(
                "VID1",
                "Video resepi satu",
                is_video=True,
                url="https://cdn.test/cover.jpg",
            ),
            FakePost(
                "VID2",
                "Video resepi dua",
                is_video=True,
                url="https://cdn.test/video.mp4",
                node={"display_url": "https://cdn.test/fallback.webp"},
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
        self.assertIsNone(source.fetch_image(raw_posts[2]))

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
