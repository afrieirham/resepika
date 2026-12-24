import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT
from resepika_pipeline.config import (
    ConfigError,
    Settings,
    normalize_public_media_url,
)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings.from_env(env={}, repo_root=root)
            self.assertEqual(settings.data_file, root / "data" / "recipes.json")
            self.assertEqual(settings.categories_file, root / "data" / "categories.json")
            self.assertEqual(settings.state_dir, root / ".pipeline-state")
            self.assertEqual(settings.ig_profile, "khairulaming")
            self.assertIsNone(settings.ig_max_posts)
            self.assertEqual(settings.ig_session_file, root / ".pipeline-state" / "instagram-session")
            self.assertEqual(settings.ai_model, "deepseek-v4.1-flash")
            self.assertEqual(
                settings.ai_base_url, "https://opencode.ai/inference/go/v1"
            )
            self.assertEqual(settings.public_media_url, "https://storage.resepika.com")
            self.assertEqual(settings.media_region, "auto")
            self.assertEqual(settings.github_repository, "afrieirham/resepika")
            self.assertEqual(settings.github_base_branch, "main")
            self.assertEqual(settings.github_review_branch_prefix, "pipeline")
            self.assertEqual(settings.github_max_attempts, 3)
            self.assertEqual(settings.github_backoff_base, 0.5)
            self.assertEqual(settings.enrich_limit, 25)
            self.assertEqual(settings.video_frame_count, 6)
            self.assertEqual(settings.video_frame_max_width, 768)
            self.assertEqual(settings.video_max_bytes, 150 * 1024 * 1024)
            self.assertEqual(settings.video_download_timeout_seconds, 30.0)
            self.assertEqual(settings.video_ffmpeg_timeout_seconds, 30.0)

    def test_env_overrides_and_s3_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "STATE_DIR": "var/state",
                "IG_PROFILE": "chef",
                "IG_SESSION_FILE": "var/session",
                "IG_MAX_POSTS": "5",
                "AI_BASE_URL": "https://ai.example/v1",
                "AI_API_KEY": "key",
                "AI_MODEL": "custom/model",
                "AI_TIMEOUT_SECONDS": "12.5",
                "AI_MAX_ATTEMPTS": "4",
                "AI_BACKOFF_BASE_SECONDS": "0.25",
                "AI_MIN_RECIPE_CONFIDENCE": "0.7",
                "S3_ENDPOINT_URL": "https://s3.example",
                "S3_ACCESS_KEY_ID": "access",
                "S3_SECRET_ACCESS_KEY": "secret",
                "S3_BUCKET": "bucket",
                "S3_REGION": "auto",
                "PUBLIC_MEDIA_URL": "https://cdn.example/",
                "THUMBNAIL_MAX_SIZE": "800",
                "THUMBNAIL_JPEG_QUALITY": "75",
                "GITHUB_TOKEN": "ghp_test",
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_BASE_BRANCH": "main",
                "GITHUB_REVIEW_BRANCH_PREFIX": "review",
                "GITHUB_MAX_ATTEMPTS": "4",
                "GITHUB_BACKOFF_BASE_SECONDS": "0.25",
                "ENRICH_LIMIT": "10",
                "VIDEO_FRAME_COUNT": "4",
                "VIDEO_FRAME_MAX_WIDTH": "512",
                "VIDEO_MAX_BYTES": "5000000",
                "VIDEO_DOWNLOAD_TIMEOUT_SECONDS": "12.5",
                "VIDEO_FFMPEG_TIMEOUT_SECONDS": "8",
            }
            settings = Settings.from_env(env=env, repo_root=root)
            self.assertEqual(settings.state_dir, root / "var" / "state")
            self.assertEqual(settings.ig_session_file, root / "var" / "session")
            self.assertEqual(settings.ig_profile, "chef")
            self.assertEqual(settings.ig_max_posts, 5)
            self.assertEqual(settings.ai_model, "custom/model")
            self.assertEqual(settings.ai_timeout_seconds, 12.5)
            self.assertEqual(settings.ai_max_attempts, 4)
            self.assertEqual(settings.ai_backoff_base, 0.25)
            self.assertEqual(settings.ai_min_confidence, 0.7)
            self.assertEqual(settings.media_endpoint_url, "https://s3.example")
            self.assertEqual(settings.media_access_key_id, "access")
            self.assertEqual(settings.media_secret_access_key, "secret")
            self.assertEqual(settings.media_bucket, "bucket")
            self.assertEqual(settings.public_media_url, "https://cdn.example")
            self.assertEqual(settings.thumbnail_max_size, 800)
            self.assertEqual(settings.thumbnail_jpeg_quality, 75)
            self.assertEqual(settings.github_token, "ghp_test")
            self.assertEqual(settings.github_repository, "owner/repo")
            self.assertEqual(settings.github_review_branch_prefix, "review")
            self.assertEqual(settings.github_max_attempts, 4)
            self.assertEqual(settings.github_backoff_base, 0.25)
            self.assertEqual(settings.enrich_limit, 10)
            self.assertEqual(settings.video_frame_count, 4)
            self.assertEqual(settings.video_frame_max_width, 512)
            self.assertEqual(settings.video_max_bytes, 5000000)
            self.assertEqual(settings.video_download_timeout_seconds, 12.5)
            self.assertEqual(settings.video_ffmpeg_timeout_seconds, 8.0)
            settings.require_live_config()

    def test_public_media_url_is_normalized(self):
        cases = [
            ("storage.resepika.com", "https://storage.resepika.com"),
            ("storage.resepika.com/", "https://storage.resepika.com"),
            ("https://storage.resepika.com", "https://storage.resepika.com"),
            ("https://storage.resepika.com/", "https://storage.resepika.com"),
            ("https://cdn.example/media/", "https://cdn.example/media"),
            ("  storage.resepika.com/media///  ", "https://storage.resepika.com/media"),
            ("//storage.resepika.com/", "https://storage.resepika.com"),
            ("storage.resepika.com:8080/", "https://storage.resepika.com:8080"),
            ("localhost:8080/", "https://localhost:8080"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_public_media_url(raw), expected)
                with tempfile.TemporaryDirectory() as tmp:
                    settings = Settings.from_env(
                        env={"PUBLIC_MEDIA_URL": raw}, repo_root=Path(tmp)
                    )
                    self.assertEqual(settings.public_media_url, expected)

        invalid = [
            "",
            "   ",
            "http://storage.resepika.com",
            "https:storage.resepika.com",
            "ftp://storage.resepika.com",
            "ftp:storage.resepika.com",
            "mailto:media@storage.resepika.com",
            "https://",
            "https://storage.resepika.com:abc",
            "storage.resepika.com:abc",
            "https://[bad",
            "https://user:pass@storage.resepika.com",
            "https://storage.resepika.com/?token=1",
            "https://storage.resepika.com/#frag",
            "storage.resepika.com/a b",
        ]
        for raw in invalid:
            with self.subTest(invalid=raw):
                with self.assertRaises(ConfigError):
                    normalize_public_media_url(raw)
        for raw in invalid:
            if not raw.strip():
                continue
            with self.subTest(env_invalid=raw):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ConfigError):
                        Settings.from_env(
                            env={"PUBLIC_MEDIA_URL": raw}, repo_root=Path(tmp)
                        )

    def test_legacy_opencode_go_model_prefix_is_stripped_in_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings.from_env(
                env={"AI_MODEL": "opencode-go/glm-5.3-flash"},
                repo_root=Path(tmp),
            )
            self.assertEqual(settings.ai_model, "glm-5.3-flash")

    def test_invalid_numeric_ranges_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            invalid = [
                ("IG_MAX_POSTS", "-1"),
                ("AI_TIMEOUT_SECONDS", "0"),
                ("AI_MAX_ATTEMPTS", "0"),
                ("AI_BACKOFF_BASE_SECONDS", "-1"),
                ("AI_MIN_RECIPE_CONFIDENCE", "-0.1"),
                ("AI_MIN_RECIPE_CONFIDENCE", "1.1"),
                ("THUMBNAIL_MAX_SIZE", "0"),
                ("THUMBNAIL_JPEG_QUALITY", "0"),
                ("THUMBNAIL_JPEG_QUALITY", "96"),
                ("GITHUB_MAX_ATTEMPTS", "0"),
                ("GITHUB_BACKOFF_BASE_SECONDS", "-1"),
                ("ENRICH_LIMIT", "-5"),
                ("VIDEO_FRAME_COUNT", "0"),
                ("VIDEO_FRAME_COUNT", "9"),
                ("VIDEO_FRAME_MAX_WIDTH", "0"),
                ("VIDEO_FRAME_MAX_WIDTH", "4097"),
                ("VIDEO_MAX_BYTES", "0"),
                ("VIDEO_DOWNLOAD_TIMEOUT_SECONDS", "0"),
                ("VIDEO_DOWNLOAD_TIMEOUT_SECONDS", "inf"),
                ("VIDEO_FFMPEG_TIMEOUT_SECONDS", "-1"),
                ("VIDEO_FFMPEG_TIMEOUT_SECONDS", "nan"),
            ]
            for name, value in invalid:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ConfigError):
                        Settings.from_env(env={name: value}, repo_root=root)
            valid = Settings.from_env(
                env={
                    "AI_MIN_RECIPE_CONFIDENCE": "1",
                    "THUMBNAIL_JPEG_QUALITY": "95",
                    "ENRICH_LIMIT": "0",
                    "IG_MAX_POSTS": "0",
                    "VIDEO_FRAME_COUNT": "8",
                    "VIDEO_FRAME_MAX_WIDTH": "1024",
                },
                repo_root=root,
            )
            self.assertEqual(valid.ai_min_confidence, 1.0)
            self.assertEqual(valid.thumbnail_jpeg_quality, 95)
            self.assertEqual(valid.enrich_limit, 0)
            self.assertEqual(valid.ig_max_posts, 0)
            self.assertEqual(valid.video_frame_count, 8)
            self.assertEqual(valid.video_frame_max_width, 1024)

    def test_live_config_lists_missing_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings.from_env(env={}, repo_root=Path(tmp))
            with self.assertRaises(ConfigError) as ctx:
                settings.require_live_config()
            message = str(ctx.exception)
            for name in (
                "AI_API_KEY",
                "R2_ENDPOINT_URL",
                "R2_ACCESS_KEY_ID",
                "R2_SECRET_ACCESS_KEY",
                "GITHUB_TOKEN",
            ):
                self.assertIn(name, message)

            with self.assertRaises(ConfigError) as ctx:
                Settings.from_env(env={"IG_MAX_POSTS": "abc"}, repo_root=Path(tmp))
            self.assertIn("IG_MAX_POSTS", str(ctx.exception))


class DeploymentDefaultsTests(unittest.TestCase):
    def test_env_example_matches_go_endpoint_and_plain_model(self):
        example = (REPO_ROOT / "deploy" / "incus" / "pipeline.env.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("AI_BASE_URL=https://opencode.ai/inference/go/v1", example)
        self.assertIn("AI_MODEL=deepseek-v4.1-flash", example)
        self.assertNotIn("https://opencode.ai/go/v1", example)
        self.assertNotIn("opencode-go/deepseek", example)
        self.assertIn("VIDEO_FRAME_COUNT=6", example)
        self.assertIn("VIDEO_FRAME_MAX_WIDTH=768", example)
        self.assertIn("VIDEO_MAX_BYTES=157286400", example)

    def test_docs_reference_go_endpoint_plain_model_and_session_header(self):
        for rel_path in ("README.md", "deploy/incus/README.md"):
            with self.subTest(path=rel_path):
                text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
                self.assertIn("https://opencode.ai/inference/go/v1", text)
                self.assertIn("deepseek-v4.1-flash", text)
                self.assertIn("x-opencode-session", text)
                self.assertNotIn("https://opencode.ai/go/v1", text)
                self.assertNotIn("opencode-go/deepseek", text)
                self.assertIn("ffmpeg", text)
                self.assertIn("VIDEO_FRAME_COUNT", text)
                self.assertIn("VIDEO_FRAME_MAX_WIDTH", text)
                self.assertIn("VIDEO_MAX_BYTES", text)


if __name__ == "__main__":
    unittest.main()
