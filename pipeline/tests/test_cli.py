import json
import tempfile
import unittest
from pathlib import Path

from resepika_pipeline.cli import build_parser, run_cli
from resepika_pipeline.state import StateStore

from _support import SAMPLE_FIXTURE_PATH, make_recipe, make_repo_settings


class CliTests(unittest.TestCase):
    def test_parser_exposes_required_commands(self):
        parser = build_parser()
        for command in ("ingest", "enrich-existing", "dry-run"):
            args = parser.parse_args([command])
            self.assertEqual(args.command, command)
        args = parser.parse_args(["ingest", "--fixture", "posts.json"])
        self.assertEqual(str(args.fixture), "posts.json")
        args = parser.parse_args(["enrich-existing", "--limit", "5", "--dry-run"])
        self.assertEqual(args.limit, 5)
        self.assertTrue(args.dry_run)

    def test_dry_run_command_uses_bundled_fixture_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            recipes = [
                make_recipe(
                    "DQs-8VdExBg",
                    title="Existing",
                    caption="Existing caption",
                )
            ]
            settings, env = make_repo_settings(Path(tmp), recipes)
            env["GITHUB_BASE_BRANCH"] = "release"
            data_before = settings.data_file.read_text(encoding="utf-8")
            lines = []
            code = run_cli(["dry-run"], env=env, out=lines.append)
            output = "\n".join(lines)
            self.assertEqual(code, 0)
            self.assertIn("[dry-run]", output)
            self.assertIn("SAMPLE001", output)
            self.assertIn("PR body preview:", output)
            self.assertIn("Planned review branch:", output)
            self.assertIn("-> release", output)
            self.assertEqual(settings.data_file.read_text(encoding="utf-8"), data_before)
            self.assertFalse(StateStore(settings.state_dir).path.exists())

    def test_ingest_fixture_implies_offline_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, env = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            lines = []
            code = run_cli(
                ["ingest", "--fixture", str(SAMPLE_FIXTURE_PATH)],
                env=env,
                out=lines.append,
            )
            output = "\n".join(lines)
            self.assertEqual(code, 0)
            self.assertIn("[dry-run]", output)
            self.assertIn("SAMPLE001", output)
            self.assertFalse(StateStore(settings.state_dir).path.exists())

    def test_invalid_cli_overrides_fail_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, env = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            for argv in (
                ["enrich-existing", "--limit=-1", "--dry-run"],
                ["ingest", "--max-posts=-1", "--dry-run"],
            ):
                with self.subTest(argv=argv):
                    code = run_cli(argv, env=env, out=lambda *_: None)
                    self.assertEqual(code, 2)
            self.assertFalse(StateStore(settings.state_dir).path.exists())

    def test_live_ingest_without_credentials_fails_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, env = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            # No AI/R2/GitHub credentials in env; run_cli should report missing config.
            code = run_cli(["ingest"], env=env, out=lambda *_: None)
            self.assertEqual(code, 2)
            self.assertFalse(StateStore(settings.state_dir).path.exists())

    def test_dry_run_exit_code_consistent_for_ingest_and_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, env = make_repo_settings(Path(tmp), [make_recipe("OLD1")])
            fixture = Path(tmp) / "bad.mp4.json"
            fixture.write_text(
                json.dumps(
                    [
                        {
                            "shortcode": "BAD1",
                            "caption": "Video mp4",
                            "is_video": True,
                            "image_url": "https://cdn.test/clip.mp4",
                            "ai_result": {
                                "is_recipe": True,
                                "confidence": 0.9,
                                "reason": "ok",
                                "title": "Bad",
                                "meal_categories": ["main"],
                                "ingredients": ["ayam"],
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )
            for argv in (
                ["ingest", "--dry-run", "--fixture", str(fixture)],
                ["dry-run", "--fixture", str(fixture)],
            ):
                with self.subTest(argv=argv):
                    code = run_cli(argv, env=env, out=lambda *_: None)
                    self.assertEqual(code, 1)
            self.assertFalse(StateStore(settings.state_dir).path.exists())

    def test_enrich_dry_run_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings, env = make_repo_settings(
                Path(tmp),
                [make_recipe("A1", title="Nasi Ayam", caption="Resepi nasi ayam")],
            )
            lines = []
            code = run_cli(
                ["enrich-existing", "--dry-run", "--limit", "1"],
                env=env,
                out=lines.append,
            )
            output = "\n".join(lines)
            self.assertEqual(code, 0)
            self.assertIn("[dry-run]", output)
            self.assertIn("A1", output)
            self.assertFalse(StateStore(settings.state_dir).path.exists())


if __name__ == "__main__":
    unittest.main()
