import unittest
from unittest import mock
from urllib.parse import unquote

from resepika_pipeline.github_pr import (
    GitHubAPIError,
    GitHubClient,
    ReviewPublisher,
    build_enrich_pr_body,
    build_ingest_pr_body,
    build_review_branch,
    validate_review_branch,
)

from _support import make_review_item


class FakeGitHubAPI:
    def __init__(
        self,
        *,
        open_prs=None,
        base_ref_shas=None,
        existing_refs=None,
        fail_pull_create=False,
        lose_pull_response=False,
    ):
        self.calls = []
        self.blob_count = 0
        self.open_prs = list(open_prs or [])
        self.base_ref_shas = list(base_ref_shas or ["base-commit-sha"])
        self.refs = dict(existing_refs or {})
        self.fail_pull_create = fail_pull_create
        self.lose_pull_response = lose_pull_response

    def _next_base_sha(self):
        if len(self.base_ref_shas) > 1:
            return self.base_ref_shas.pop(0)
        return self.base_ref_shas[0]

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and "/pulls?" in path:
            return list(self.open_prs)
        if method == "GET" and "/git/ref/heads/" in path:
            branch = unquote(path.split("/git/ref/heads/", 1)[1])
            if branch == "main":
                return {"object": {"sha": self._next_base_sha()}}
            if branch in self.refs:
                return {"object": {"sha": self.refs[branch]}}
            raise GitHubAPIError(404, "Not Found", path)
        if method == "GET" and "/git/commits/" in path:
            sha = unquote(path.rsplit("/", 1)[1])
            tree = "base-tree-sha" if sha == "base-commit-sha" else f"tree-{sha}"
            return {"tree": {"sha": tree}}
        if method == "POST" and path.endswith("/git/blobs"):
            self.blob_count += 1
            return {"sha": f"blob-sha-{self.blob_count}"}
        if method == "POST" and path.endswith("/git/trees"):
            return {"sha": "new-tree-sha"}
        if method == "POST" and path.endswith("/git/commits"):
            return {"sha": "new-commit-sha"}
        if method == "POST" and path.endswith("/git/refs"):
            branch = payload["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                raise GitHubAPIError(422, '{"message":"Reference already exists"}', path)
            self.refs[branch] = payload["sha"]
            return {"ref": payload["ref"], "object": {"sha": payload["sha"]}}
        if method == "DELETE" and "/git/refs/heads/" in path:
            branch = unquote(path.split("/git/refs/heads/", 1)[1])
            self.refs.pop(branch, None)
            return {}
        if method == "POST" and path.endswith("/pulls"):
            if self.fail_pull_create:
                raise GitHubAPIError(500, "boom", path)
            pull = {
                "number": 12,
                "html_url": "https://github.com/owner/repo/pull/12",
            }
            if self.lose_pull_response:
                self.open_prs.append(pull)
                raise GitHubAPIError(0, "connection reset", path)
            return pull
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

        self.assertIn("/pulls?", api.calls[0][1])
        self.assertEqual(
            [method for method, _, _ in api.calls],
            ["GET", "GET", "GET", "POST", "POST", "POST", "GET", "POST", "POST"],
        )
        self.assertEqual(api.calls[1][1], "/repos/owner/repo/git/ref/heads/main")
        self.assertEqual(
            api.calls[2][1], "/repos/owner/repo/git/commits/base-commit-sha"
        )
        self.assertEqual(api.calls[3][1], "/repos/owner/repo/git/blobs")
        self.assertEqual(api.calls[4][1], "/repos/owner/repo/git/trees")
        self.assertEqual(api.calls[5][1], "/repos/owner/repo/git/commits")
        self.assertEqual(api.calls[6][1], "/repos/owner/repo/git/ref/heads/main")
        self.assertEqual(api.calls[7][1], "/repos/owner/repo/git/refs")
        self.assertEqual(api.calls[8][1], "/repos/owner/repo/pulls")

        self.assertEqual(
            api.calls[3][2],
            {"content": "[]\n", "encoding": "utf-8"},
        )
        self.assertEqual(
            api.calls[4][2],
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
            api.calls[5][2],
            {
                "message": "feat(pipeline): add 1 candidate recipe",
                "tree": "new-tree-sha",
                "parents": ["base-commit-sha"],
            },
        )
        self.assertEqual(
            api.calls[7][2],
            {
                "ref": "refs/heads/pipeline/ingest-20260101-000000-abcdef1",
                "sha": "new-commit-sha",
            },
        )
        self.assertEqual(
            api.calls[8][2],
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

    def test_reuses_existing_open_pr_for_same_branch_without_new_commit(self):
        head = "pipeline/ingest-20260101-000000-abcdef1"
        api = FakeGitHubAPI(
            open_prs=[
                {
                    "number": 99,
                    "html_url": "https://github.com/owner/repo/pull/99",
                    "head": {"sha": "existing-head-sha"},
                }
            ]
        )
        publisher = ReviewPublisher(api, "owner/repo")
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name=head,
            commit_message="m",
            pr_title="t",
            pr_body="b",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.number, 99)
        self.assertEqual(result.html_url, "https://github.com/owner/repo/pull/99")
        self.assertEqual(result.branch, head)
        self.assertEqual(result.commit_sha, "existing-head-sha")
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][0], "GET")
        self.assertIn("/pulls?", api.calls[0][1])

    def test_rebuilds_commit_when_base_branch_moves_mid_publish(self):
        api = FakeGitHubAPI(
            base_ref_shas=["base-old-sha", "base-new-sha", "base-new-sha"]
        )
        publisher = ReviewPublisher(api, "owner/repo")
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name="pipeline/ingest-20260101-000000-abcdef1",
            commit_message="m",
            pr_title="t",
            pr_body="b",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.number, 12)
        post_commits = [
            payload
            for method, path, payload in api.calls
            if method == "POST" and path.endswith("/git/commits")
        ]
        self.assertEqual(len(post_commits), 2)
        self.assertEqual(post_commits[0]["parents"], ["base-old-sha"])
        self.assertEqual(post_commits[1]["parents"], ["base-new-sha"])
        post_trees = [
            payload
            for method, path, payload in api.calls
            if method == "POST" and path.endswith("/git/trees")
        ]
        self.assertEqual(post_trees[0]["base_tree"], "tree-base-old-sha")
        self.assertEqual(post_trees[1]["base_tree"], "tree-base-new-sha")
        post_refs = [
            payload
            for method, path, payload in api.calls
            if method == "POST" and path.endswith("/git/refs")
        ]
        self.assertEqual(len(post_refs), 1)
        self.assertEqual(post_refs[0]["sha"], "new-commit-sha")

    def test_branch_collision_uses_suffix(self):
        head = "pipeline/ingest-20260101-000000-abcdef1"
        api = FakeGitHubAPI(existing_refs={head: "other-sha"})
        publisher = ReviewPublisher(api, "owner/repo")
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name=head,
            commit_message="m",
            pr_title="t",
            pr_body="b",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.branch, f"{head}-2")
        ref_payloads = [
            payload for method, path, payload in api.calls if path.endswith("/git/refs")
        ]
        self.assertEqual(
            [payload["ref"] for payload in ref_payloads],
            [f"refs/heads/{head}", f"refs/heads/{head}-2"],
        )
        pr_payload = [
            payload for method, path, payload in api.calls if path.endswith("/pulls")
        ][0]
        self.assertEqual(pr_payload["head"], f"{head}-2")

    def test_existing_ref_at_same_commit_is_reused_after_retry(self):
        head = "pipeline/ingest-20260101-000000-abcdef1"
        api = FakeGitHubAPI(existing_refs={head: "new-commit-sha"})
        publisher = ReviewPublisher(api, "owner/repo")
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name=head,
            commit_message="m",
            pr_title="t",
            pr_body="b",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.branch, head)
        ref_payloads = [
            payload for method, path, payload in api.calls if path.endswith("/git/refs")
        ]
        self.assertEqual(len(ref_payloads), 1)

    def test_pr_create_failure_cleans_up_orphan_branch(self):
        api = FakeGitHubAPI(fail_pull_create=True)
        publisher = ReviewPublisher(api, "owner/repo")
        with self.assertRaises(GitHubAPIError):
            publisher.open_review_pr(
                base_branch="main",
                branch_name="pipeline/ingest-20260101-000000-abcdef1",
                commit_message="m",
                pr_title="t",
                pr_body="b",
                files={"data/recipes.json": "[]\n"},
            )
        self.assertNotIn("pipeline/ingest-20260101-000000-abcdef1", api.refs)
        delete_calls = [
            (method, path) for method, path, _ in api.calls if method == "DELETE"
        ]
        self.assertEqual(len(delete_calls), 1)
        self.assertIn(
            "/repos/owner/repo/git/refs/heads/pipeline/ingest-20260101-000000-abcdef1",
            delete_calls[0][1],
        )

    def test_lost_pr_response_is_reconciled_without_deleting_branch(self):
        api = FakeGitHubAPI(lose_pull_response=True)
        publisher = ReviewPublisher(api, "owner/repo")
        branch = "pipeline/ingest-20260101-000000-abcdef1"
        result = publisher.open_review_pr(
            base_branch="main",
            branch_name=branch,
            commit_message="m",
            pr_title="t",
            pr_body="b",
            files={"data/recipes.json": "[]\n"},
        )
        self.assertEqual(result.number, 12)
        self.assertEqual(result.branch, branch)
        self.assertIn(branch, api.refs)
        self.assertFalse(any(method == "DELETE" for method, _, _ in api.calls))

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
        branch_a = build_review_branch("pipeline", "ingest", "[]\n")
        branch_b = build_review_branch("pipeline", "ingest", "[]\n")
        branch_c = build_review_branch("pipeline", "ingest", "[1]\n")
        self.assertEqual(branch_a, branch_b)
        self.assertNotEqual(branch_a, branch_c)
        self.assertRegex(branch_a, r"^pipeline/ingest-[0-9a-f]{7}$")
        self.assertRegex(branch_c, r"^pipeline/ingest-[0-9a-f]{7}$")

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
        self.assertIn(
            "| Shortcode | Thumbnail | Title | AI categories | Confidence | Reason |",
            body,
        )
        self.assertIn("[`SC1`](https://www.instagram.com/p/SC1/)", body)
        self.assertIn(
            'src="https://media.test/instagram/SC1.jpg?x=1&amp;y=2"', body
        )
        self.assertIn("Ayam \\| Bakar<br>Spesial", body)
        self.assertIn("main, snack", body)
        self.assertIn("87%", body)
        self.assertIn("Ada bahan \\| langkah<br>jelas.", body)
        self.assertIn(
            "Nothing is published until this PR is reviewed and merged", body
        )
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
        self.assertIn(
            "Nothing is published until this PR is reviewed and merged", body
        )

    def test_github_client_validates_inputs(self):
        with self.assertRaises(ValueError):
            GitHubClient(token="", repository="owner/repo")
        with self.assertRaises(ValueError):
            GitHubClient(token="token", repository="invalid")

    def test_github_client_retries_transient_errors_with_backoff(self):
        sleeps = []
        client = GitHubClient(
            token="token",
            repository="owner/repo",
            max_attempts=3,
            backoff_base=0.25,
            sleep_fn=sleeps.append,
        )
        with mock.patch.object(
            client,
            "_request_once",
            side_effect=[GitHubAPIError(503, "busy", "/x"), {"ok": True}],
        ) as request_once:
            self.assertEqual(client.request("GET", "/x"), {"ok": True})
            self.assertEqual(request_once.call_count, 2)
        self.assertEqual(sleeps, [0.25])

    def test_github_client_does_not_retry_client_errors(self):
        client = GitHubClient(
            token="token",
            repository="owner/repo",
            max_attempts=3,
            backoff_base=0.25,
            sleep_fn=lambda _: None,
        )
        with mock.patch.object(
            client, "_request_once", side_effect=GitHubAPIError(422, "bad", "/x")
        ) as request_once:
            with self.assertRaises(GitHubAPIError):
                client.request("GET", "/x")
            self.assertEqual(request_once.call_count, 1)

    def test_github_client_does_not_blindly_retry_pull_creation(self):
        client = GitHubClient(
            token="token",
            repository="owner/repo",
            max_attempts=3,
            backoff_base=0.25,
            sleep_fn=lambda _: None,
        )
        with mock.patch.object(
            client,
            "_request_once",
            side_effect=[GitHubAPIError(0, "lost", "/pulls"), {"ok": True}],
        ) as request_once:
            with self.assertRaises(GitHubAPIError):
                client.request("POST", "/repos/owner/repo/pulls", {"title": "x"})
            self.assertEqual(request_once.call_count, 1)


if __name__ == "__main__":
    unittest.main()
