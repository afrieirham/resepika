import unittest
from datetime import datetime, timezone

from resepika_pipeline.github_pr import (
    GitHubClient,
    ReviewPublisher,
    build_enrich_pr_body,
    build_ingest_pr_body,
    build_review_branch,
    validate_review_branch,
)

from _support import make_review_item


class FakeGitHubAPI:
    def __init__(self):
        self.calls = []
        self.blob_count = 0

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and "/git/ref/heads/" in path:
            return {"object": {"sha": "base-commit-sha"}}
        if method == "GET" and "/git/commits/" in path:
            return {"tree": {"sha": "base-tree-sha"}}
        if method == "POST" and path.endswith("/git/blobs"):
            self.blob_count += 1
            return {"sha": f"blob-sha-{self.blob_count}"}
        if method == "POST" and path.endswith("/git/trees"):
            return {"sha": "new-tree-sha"}
        if method == "POST" and path.endswith("/git/commits"):
            return {"sha": "new-commit-sha"}
        if method == "POST" and path.endswith("/git/refs"):
            return {"ref": payload["ref"], "object": {"sha": payload["sha"]}}
        if method == "POST" and path.endswith("/pulls"):
            return {
                "number": 12,
                "html_url": "https://github.com/owner/repo/pull/12",
            }
        raise AssertionError(f"Unexpected GitHub API call: {method} {path}")


class GitHubPublisherTests(unittest.TestCase):
    def test_review_publisher_creates_branch_commit_and_pr_without_touching_main(self):
        api = FakeGitHubAPI()
        publisher = ReviewPublisher(api, "owner/repo")
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name="pipeline/ingest-20260101-000000-abcdef1",
            commit_message="feat(pipeline): add 1 candidate recipe",
            pr_title="feat(pipeline): add 1 candidate recipe",
            pr_body="review body",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.number, 12)
        self.assertEqual(result.html_url, "https://github.com/owner/repo/pull/12")
        self.assertEqual(result.branch, "pipeline/ingest-20260101-000000-abcdef1")
        self.assertEqual(result.commit_sha, "new-commit-sha")
        self.assertEqual(result.base_branch, "main")

        paths = [(method, path) for method, path, _ in api.calls]
        self.assertEqual(
            paths,
            [
                ("GET", "/repos/owner/repo/git/ref/heads/main"),
                ("GET", "/repos/owner/repo/git/commits/base-commit-sha"),
                ("POST", "/repos/owner/repo/git/blobs"),
                ("POST", "/repos/owner/repo/git/trees"),
                ("POST", "/repos/owner/repo/git/commits"),
                ("POST", "/repos/owner/repo/git/refs"),
                ("POST", "/repos/owner/repo/pulls"),
            ],
        )

        payloads = {path: payload for _, path, payload in api.calls if payload}
        self.assertEqual(
            payloads["/repos/owner/repo/git/blobs"],
            {"content": "[]\n", "encoding": "utf-8"},
        )
        self.assertEqual(
            payloads["/repos/owner/repo/git/trees"],
            {
                "base_tree": "base-tree-sha",
                "tree": [
                    {
                        "path": "data/recipes.json",
                        "mode": "100644",
                        "type": "blob",
                        "sha": "blob-sha-1",
                    }
                ],
            },
        )
        self.assertEqual(
            payloads["/repos/owner/repo/git/commits"],
            {
                "message": "feat(pipeline): add 1 candidate recipe",
                "tree": "new-tree-sha",
                "parents": ["base-commit-sha"],
            },
        )
        self.assertEqual(
            payloads["/repos/owner/repo/git/refs"],
            {"ref": "refs/heads/pipeline/ingest-20260101-000000-abcdef1", "sha": "new-commit-sha"},
        )
        self.assertEqual(
            payloads["/repos/owner/repo/pulls"],
            {
                "title": "feat(pipeline): add 1 candidate recipe",
                "head": "pipeline/ingest-20260101-000000-abcdef1",
                "base": "main",
                "body": "review body",
            },
        )
        # Only branch creation is ever requested; main is never updated.
        self.assertFalse(any(method == "PATCH" for method, _, _ in api.calls))
        self.assertEqual(api.blob_count, 1)

    def test_refuses_to_push_directly_to_main_or_base_branch(self):
        for branch in ("main", "master", "refs/heads/main", "base"):
            api = FakeGitHubAPI()
            publisher = ReviewPublisher(api, "owner/repo")
            with self.assertRaises(ValueError):
                publisher.open_review_pr(
                    base_branch="base",
                    branch_name=branch,
                    commit_message="m",
                    pr_title="t",
                    pr_body="b",
                    files={"data/recipes.json": "[]\n"},
                )
            self.assertEqual(api.calls, [])
        with self.assertRaises(ValueError):
            validate_review_branch("", "pipeline/x")
        with self.assertRaises(ValueError):
            validate_review_branch("main", "")
        self.assertEqual(
            validate_review_branch("main", "refs/heads/pipeline/x"),
            "pipeline/x",
        )

    def test_review_branch_is_deterministic_and_content_addressed(self):
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        branch_a = build_review_branch("pipeline", "ingest", "[]\n", now)
        branch_b = build_review_branch("pipeline", "ingest", "[]\n", now)
        branch_c = build_review_branch("pipeline", "ingest", "[1]\n", now)
        self.assertEqual(branch_a, branch_b)
        self.assertNotEqual(branch_a, branch_c)
        self.assertTrue(branch_a.startswith("pipeline/ingest-20260102-030405-"))

    def test_ingest_pr_body_has_required_table_columns_and_escaping(self):
        item = make_review_item(
            "SC1",
            title="Ayam | Bakar\nSpesial",
            categories=["main", "snack"],
            confidence=0.87,
            reason="Ada bahan | langkah\njelas.",
        )
        item.thumbnail_url = "https://media.test/instagram/SC1.jpg?x=1&y=2"
        body = build_ingest_pr_body([item], profile="khairulaming")
        self.assertIn("| Shortcode | Thumbnail | Title | AI categories | Confidence | Reason |", body)
        self.assertIn("[`SC1`](https://www.instagram.com/p/SC1/)", body)
        self.assertIn('src="https://media.test/instagram/SC1.jpg?x=1&amp;y=2"', body)
        self.assertIn("Ayam \\| Bakar<br>Spesial", body)
        self.assertIn("main, snack", body)
        self.assertIn("87%", body)
        self.assertIn("Ada bahan \\| langkah<br>jelas.", body)
        self.assertIn("Nothing is published until this PR is reviewed and merged", body)
        self.assertIn("Delete any rejected candidate", body)
        self.assertIn("`data/recipes.json`", body)

    def test_enrich_pr_body_has_ingredients_and_manual_override_note(self):
        item = make_review_item(
            "SC2",
            title="Kek",
            categories=["dessert"],
            ingredients=["gula", "tepung"],
            confidence=0.91,
            reason="Kek coklat.",
        )
        body = build_enrich_pr_body([item], data_file="data/recipes.json")
        self.assertIn(
            "| Shortcode | Thumbnail | Title | AI categories | Ingredients | Confidence | Reason |",
            body,
        )
        self.assertIn("gula, tepung", body)
        self.assertIn("Existing non-empty categories, ingredients and titles", body)
        self.assertIn("Nothing is published until this PR is reviewed and merged", body)

    def test_github_client_validates_inputs(self):
        with self.assertRaises(ValueError):
            GitHubClient(token="", repository="owner/repo")
        with self.assertRaises(ValueError):
            GitHubClient(token="token", repository="invalid")


if __name__ == "__main__":
    unittest.main()
