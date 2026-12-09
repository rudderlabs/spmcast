"""Forge adapter interface and default GitHub CLI (`gh`) implementation."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from .git_utils import run


class GitHubForge:
    """Interact with GitHub repositories, PRs, releases, and artifacts via `gh`."""

    def repo_view(self, full_repo: str) -> dict[str, Any]:
        return json.loads(
            run(["gh", "repo", "view", full_repo, "--json", "nameWithOwner,visibility,isArchived"])
        )

    def api(self, endpoint: str, *, paginate: bool = False) -> Any:
        cmd = ["gh", "api"]
        if paginate:
            cmd += ["--paginate", "--slurp"]
        cmd.append(endpoint)
        return json.loads(run(cmd))

    def list_pulls(self, full_repo: str, head_owner: str, branch: str) -> list[dict[str, Any]]:
        pages = self.api(
            f"repos/{full_repo}/pulls?state=all&head={head_owner}:{branch}&per_page=100",
            paginate=True,
        )
        numbers = sorted(p["number"] for page in pages for p in page)
        return [self.api(f"repos/{full_repo}/pulls/{num}") for num in numbers]

    def list_issue_comments(self, full_repo: str, number: int) -> list[dict[str, Any]]:
        pages = self.api(f"repos/{full_repo}/issues/{number}/comments?per_page=100", paginate=True)
        return [c for page in pages for c in page]

    def create_pull(
        self,
        full_repo: str,
        *,
        base: str,
        head: str,
        title: str,
        body: str,
    ) -> str:
        with tempfile.TemporaryDirectory(prefix="spmcast-pr-") as temp_dir:
            body_file = Path(temp_dir) / "body.md"
            body_file.write_text(body, encoding="utf-8")
            return run(
                [
                    "gh",
                    "pr",
                    "create",
                    "--repo",
                    full_repo,
                    "--base",
                    base,
                    "--head",
                    head,
                    "--title",
                    title,
                    "--body-file",
                    body_file,
                ]
            )

    def comment_pull(self, full_repo: str, number: int, body: str) -> None:
        run(["gh", "pr", "comment", str(number), "--repo", full_repo, "--body", body])

    def close_pull(self, full_repo: str, number: int) -> None:
        run(["gh", "pr", "close", str(number), "--repo", full_repo])

    def patch_pull_body(self, full_repo: str, number: int, body: str) -> None:
        run(["gh", "api", "-X", "PATCH", f"repos/{full_repo}/pulls/{number}", "-f", f"body={body}"])

    def commit_pulls(self, full_repo: str, sha: str) -> list[dict[str, Any]]:
        return self.api(f"repos/{full_repo}/commits/{sha}/pulls")

    def list_releases(self, full_repo: str) -> list[dict[str, Any]]:
        pages = self.api(f"repos/{full_repo}/releases?per_page=100", paginate=True)
        return [r for page in pages for r in page]

    def create_release(
        self,
        full_repo: str,
        *,
        tag: str,
        title: str,
        notes: str,
        latest: bool = True,
    ) -> str:
        with tempfile.TemporaryDirectory(prefix="spmcast-rel-") as temp_dir:
            notes_file = Path(temp_dir) / "release.md"
            notes_file.write_text(notes, encoding="utf-8")
            return run(
                [
                    "gh",
                    "release",
                    "create",
                    tag,
                    "--repo",
                    full_repo,
                    "--verify-tag",
                    "--title",
                    title,
                    "--notes-file",
                    notes_file,
                    *([] if latest else ["--latest=false"]),
                ]
            )

    def delete_release(self, full_repo: str, tag: str, cleanup_tag: bool = True) -> None:
        cmd = ["gh", "release", "delete", tag, "--repo", full_repo, "--yes"]
        if cleanup_tag:
            cmd.append("--cleanup-tag")
        run(cmd)

    def get_pull(self, full_repo: str, number: int) -> dict[str, Any]:
        return self.api(f"repos/{full_repo}/pulls/{number}")

    def download_run_artifact(self, full_repo: str, run_id: str, name: str, destination: Path) -> Path | None:
        try:
            run(
                [
                    "gh",
                    "run",
                    "download",
                    run_id,
                    "--repo",
                    full_repo,
                    "--name",
                    name,
                    "--dir",
                    destination,
                ]
            )
        except RuntimeError:
            return None
        return destination
