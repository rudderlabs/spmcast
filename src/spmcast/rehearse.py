"""Offline end-to-end rehearsal lab: real Git, hooks, SwiftPM, and builds with modeled GitHub."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any
from urllib.parse import parse_qsl

from .config import WorkspaceConfig, load_config
from .consumer import verify_consumer
from .export import export_package
from .forge import GitHubForge
from .git_utils import anonymous_env, commit_all, git, load_json, run, write_json
from .maintenance import create_maintenance_branch
from .policy import check_dependency_markers, sync_dependency_policy, sync_shared_markers
from .publish import publish_package, verify_tree
from .queue import discover_queue

PROTECTED_HOOK = """#!/bin/sh
while read old new ref; do
  case "$ref" in
    refs/heads/main)
      echo "main changes only through a reviewed pull request" >&2
      exit 1;;
    refs/heads/release/*)
      [ "$old" = 0000000000000000000000000000000000000000 ] || {
        echo "release branches change only through a reviewed pull request" >&2
        exit 1;
      };;
    refs/tags/*)
      [ "$old" = 0000000000000000000000000000000000000000 ] || {
        echo "tags are immutable" >&2
        exit 1;
      };;
  esac
done
"""


class RehearsalError(RuntimeError):
    """Raised when an offline rehearsal step fails."""


class LocalModeledForge(GitHubForge):
    """In-memory + JSON-backed local forge model for offline end-to-end testing."""

    def __init__(self, state_file: Path, remotes_dir: Path, owner: str, bot_login: str, visibility: str = "PUBLIC"):
        self.state_file = state_file
        self.remotes_dir = remotes_dir
        self.owner = owner
        self.bot_login = bot_login or "spmcast-bot[bot]"
        self.visibility = visibility.upper()
        if not state_file.exists():
            write_json(state_file, {"pulls": {}, "releases": {}, "comments": {}})

    def _load(self) -> dict[str, Any]:
        return load_json(self.state_file)

    def _save(self, state: dict[str, Any]) -> None:
        write_json(self.state_file, state)

    def _bare(self, full_repo: str) -> Path:
        repo_name = full_repo.split("/", 1)[-1]
        folder = self.remotes_dir / f"{repo_name}.git"
        if not folder.is_dir():
            raise ValueError(f"Unknown local bare repository: {full_repo} ({folder})")
        return folder

    def repo_view(self, full_repo: str) -> dict[str, Any]:
        self._bare(full_repo)
        return {"nameWithOwner": full_repo, "visibility": self.visibility, "isArchived": False}

    def list_pulls(self, full_repo: str, head_owner: str, branch: str) -> list[dict[str, Any]]:
        state = self._load()
        bare = self._bare(full_repo)
        result = []
        for pr in state["pulls"].get(full_repo, []):
            if pr["head"]["ref"] == branch:
                if pr["state"] == "open":
                    pr["head"]["sha"] = git(bare, "rev-parse", f"refs/heads/{branch}")
                result.append(pr)
        return result

    def list_issue_comments(self, full_repo: str, number: int) -> list[dict[str, Any]]:
        state = self._load()
        return list(state["comments"].get(f"{full_repo}#{number}", []))

    def create_pull(self, full_repo: str, *, base: str, head: str, title: str, body: str) -> str:
        state = self._load()
        bare = self._bare(full_repo)
        pulls = state["pulls"].setdefault(full_repo, [])
        if any(p["head"]["ref"] == head and p["state"] == "open" for p in pulls):
            raise ValueError(f"Open PR already exists for {head}")
        number = len(pulls) + 1
        ref_repo = {"repo": {"full_name": full_repo}}
        sha = git(bare, "rev-parse", f"refs/heads/{head}")
        pr = {
            "number": number,
            "html_url": f"local-github://{full_repo}/pull/{number}",
            "state": "open",
            "merged": False,
            "merged_at": None,
            "merge_commit_sha": None,
            "user": {"login": self.bot_login},
            "title": title,
            "body": body,
            "base": {"ref": base, **ref_repo},
            "head": {"ref": head, "sha": sha, **ref_repo},
        }
        pulls.append(pr)
        self._save(state)
        return pr["html_url"]

    def comment_pull(self, full_repo: str, number: int, body: str) -> None:
        state = self._load()
        comments = state["comments"].setdefault(f"{full_repo}#{number}", [])
        comments.append({"user": {"login": self.bot_login}, "body": body})
        self._save(state)

    def close_pull(self, full_repo: str, number: int) -> None:
        state = self._load()
        for pr in state["pulls"].get(full_repo, []):
            if pr["number"] == number:
                pr["state"] = "closed"
        self._save(state)

    def patch_pull_body(self, full_repo: str, number: int, body: str) -> None:
        state = self._load()
        for pr in state["pulls"].get(full_repo, []):
            if pr["number"] == number:
                pr["body"] = body
        self._save(state)

    def commit_pulls(self, full_repo: str, sha: str) -> list[dict[str, Any]]:
        state = self._load()
        return [p for p in state["pulls"].get(full_repo, []) if p.get("merge_commit_sha") == sha]

    def list_releases(self, full_repo: str) -> list[dict[str, Any]]:
        state = self._load()
        return list(state["releases"].get(full_repo, []))

    def create_release(self, full_repo: str, *, tag: str, title: str, notes: str, latest: bool = True) -> str:
        bare = self._bare(full_repo)
        if not git(bare, "tag", "--list", tag):
            raise ValueError(f"Release tag is not served: {tag}")
        state = self._load()
        releases = state["releases"].setdefault(full_repo, [])
        if any(r["tag_name"] == tag for r in releases):
            raise ValueError(f"Release already exists: {tag}")
        url = f"local-github://{full_repo}/releases/tag/{tag}"
        releases.append(
            {
                "tag_name": tag,
                "name": title,
                "draft": False,
                "prerelease": False,
                "body": notes,
                "make_latest": "default" if latest else "false",
                "html_url": url,
            }
        )
        self._save(state)
        return url

    def delete_release(self, full_repo: str, tag: str, cleanup_tag: bool = True) -> None:
        state = self._load()
        state["releases"][full_repo] = [r for r in state["releases"].get(full_repo, []) if r["tag_name"] != tag]
        self._save(state)
        if cleanup_tag:
            bare = self._bare(full_repo)
            if git(bare, "tag", "--list", tag):
                git(bare, "tag", "-d", tag)

    def get_pull(self, full_repo: str, number: int) -> dict[str, Any]:
        state = self._load()
        for pr in state["pulls"].get(full_repo, []):
            if pr["number"] == number:
                return pr
        raise ValueError(f"PR #{number} not found in {full_repo}")

    def merge_pull(self, full_repo: str, number: int, work_dir: Path) -> str:
        """Simulate a human reviewer merging a PR into the protected base branch on the bare remote."""
        state = self._load()
        bare = self._bare(full_repo)
        pr = next(p for p in state["pulls"][full_repo] if p["number"] == number)
        if pr["state"] != "open":
            raise ValueError(f"PR #{number} is not open")
        clone = work_dir / f"merge-{full_repo.replace('/', '_')}-{number}"
        if clone.exists():
            shutil.rmtree(clone)
        run(["git", "clone", "--quiet", str(bare), clone])
        git(clone, "config", "user.name", "Human Reviewer")
        git(clone, "config", "user.email", "reviewer@example.com")
        base, head = pr["base"]["ref"], pr["head"]["ref"]
        git(clone, "checkout", base)
        git(clone, "merge", "--no-ff", "-m", f"Merge PR #{number}: {pr['title']}", f"origin/{head}")
        merge_sha = git(clone, "rev-parse", "HEAD")
        # Server-side merge bypasses direct-push hook, just like GitHub's merge button.
        hook_path = bare / "hooks/pre-receive"
        saved_hook = hook_path.read_text(encoding="utf-8") if hook_path.exists() else None
        if hook_path.exists():
            hook_path.unlink()
        try:
            git(clone, "push", "--quiet", "origin", f"HEAD:refs/heads/{base}")
        finally:
            if saved_hook is not None:
                hook_path.write_text(saved_hook, encoding="utf-8")
                hook_path.chmod(0o755)
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-03T00:00:00Z"
        pr["merge_commit_sha"] = merge_sha
        self._save(state)
        return merge_sha

    def add_source_release(self, source_repo: str, tag: str) -> None:
        state = self._load()
        releases = state["releases"].setdefault(source_repo, [])
        releases.append(
            {
                "tag_name": tag,
                "name": tag,
                "draft": False,
                "prerelease": False,
                "body": f"Source intent {tag}",
                "html_url": f"local-github://{source_repo}/releases/tag/{tag}",
            }
        )
        self._save(state)


def _init_bare_remote(path: Path, default_branch: str, *, protect: bool = True, seed_readme: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "init", "--bare", "--quiet", "-b", default_branch, path])
    if seed_readme:
        with tempfile.TemporaryDirectory(prefix="spmcast-seed-") as temp_str:
            seed = Path(temp_str) / "seed"
            run(["git", "clone", "--quiet", str(path), seed])
            git(seed, "config", "user.name", "Repo Setup")
            git(seed, "config", "user.email", "setup@example.com")
            (seed / "README.md").write_text(f"# {path.stem}\n\nInitial repository.\n", encoding="utf-8")
            commit_all(seed, "chore: initial README")
            git(seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{default_branch}")
    if protect:
        hook = path / "hooks/pre-receive"
        hook.write_text(PROTECTED_HOOK, encoding="utf-8")
        hook.chmod(0o755)


def run_rehearsal(
    source_workspace: Path,
    *,
    quick: bool = True,
    keep_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a full offline end-to-end rehearsal against any valid `spmcast` workspace."""
    managed_temp = None
    if keep_dir is not None:
        lab_dir = keep_dir.resolve()
        lab_dir.mkdir(parents=True, exist_ok=True)
    else:
        managed_temp = tempfile.TemporaryDirectory(prefix="spmcast-rehearse-")
        lab_dir = Path(managed_temp.name)

    evidence: dict[str, Any] = {
        "status": "running",
        "workspace": str(source_workspace.resolve()),
        "quick": quick,
        "steps": [],
    }

    @contextlib.contextmanager
    def step(num: int, title: str):
        started = time.monotonic()
        record: dict[str, Any] = {"step": num, "title": title, "checks": []}
        try:
            yield record
        except Exception as error:
            record["status"] = "failed"
            record["error"] = f"{type(error).__name__}: {error}"
            record["seconds"] = round(time.monotonic() - started, 2)
            evidence["steps"].append(record)
            evidence["status"] = "failed"
            write_json(lab_dir / "evidence.json", evidence)
            raise RehearsalError(f"Step {num} ({title}) failed: {error}") from error
        record["status"] = "passed"
        record["seconds"] = round(time.monotonic() - started, 2)
        evidence["steps"].append(record)
        write_json(lab_dir / "evidence.json", evidence)

    try:
        remotes = lab_dir / "remotes"
        work_mono = lab_dir / "monorepo"
        merge_dir = lab_dir / "merges"
        merge_dir.mkdir(parents=True, exist_ok=True)

        # Step 1: Copy workspace into clean Git repository with bare remotes and modeled forge.
        with step(1, "Initialize offline monorepo, bare remotes, and branch-protection hooks") as rec:
            shutil.copytree(
                source_workspace,
                work_mono,
                ignore=shutil.ignore_patterns(".git", ".build", ".swiftpm", "__pycache__", "dist"),
            )
            cfg_initial = load_config(work_mono)
            default_branch = cfg_initial.repository.default_branch
            run(["git", "init", "--quiet", "-b", default_branch, work_mono])
            git(work_mono, "config", "user.name", "Rehearsal Developer")
            git(work_mono, "config", "user.email", "dev@example.com")

            # Sync markers and commit clean baseline.
            sync_dependency_policy(cfg_initial)
            sync_shared_markers(cfg_initial)
            commit_all(work_mono, "chore: initial monorepo snapshot", check_whitespace=False)

            mono_remote = remotes / f"{cfg_initial.repository.name}.git"
            _init_bare_remote(mono_remote, default_branch, protect=False, seed_readme=False)
            git(work_mono, "remote", "add", "origin", str(mono_remote))
            git(work_mono, "push", "--quiet", "-u", "origin", default_branch)

            # Seed one protected bare remote per package.
            for key, pkg in cfg_initial.packages.items():
                _init_bare_remote(remotes / f"{pkg.repo_name()}.git", default_branch, protect=True, seed_readme=True)

            # Also seed one unprotected bare remote for direct-push validation on the root package.
            direct_remotes = lab_dir / "direct-remotes"
            for key, pkg in cfg_initial.packages.items():
                _init_bare_remote(direct_remotes / f"{pkg.repo_name()}.git", default_branch, protect=False, seed_readme=False)

            cfg = load_config(work_mono)
            bot_login = cfg.publication.bot.login or "spmcast-bot[bot]"
            forge = LocalModeledForge(
                lab_dir / "forge.json",
                remotes,
                cfg.repository.owner,
                bot_login,
                visibility=cfg.publication.visibility,
            )
            rec["checks"].append(f"packages={list(cfg.packages)}")
            rec["checks"].append(f"release_waves={cfg.release_waves()}")

        # Configure git URL rewrites so `https://<host>/<owner>/...` resolves to local bare remotes offline!
        bot_gitconfig = lab_dir / "bot.gitconfig"
        bot_email = f"123456+{bot_login}@users.noreply.github.com"
        bot_gitconfig.write_text(
            f"[user]\n\tname = {bot_login}\n\temail = {bot_email}\n"
            f'[url "{remotes.as_uri()}/"]\n\tinsteadOf = https://{cfg.repository.host}/{cfg.repository.owner}/\n',
            encoding="utf-8",
        )
        old_env = dict(os.environ)
        os.environ["GIT_CONFIG_GLOBAL"] = str(bot_gitconfig)
        os.environ["ENABLE_REMOTE_PUBLICATION"] = "true"
        try:
            # Step 2: Verify DAG waves and dependency readiness gate (`awaiting_dependency`).
            waves = cfg.release_waves()
            mirror_map = {
                cfg.package_url(k): remotes / f"{p.repo_name()}.git" for k, p in cfg.packages.items()
            }
            versions = {}
            for key, pkg in cfg.packages.items():
                vf = work_mono / pkg.path / (pkg.version_check.version_file or "version.txt")
                versions[key] = vf.read_text(encoding="utf-8").strip() if vf.is_file() else "1.0.0"

            with step(2, "Verify DAG dependency gate blocks downstream package before upstream tag") as rec:
                if len(waves) > 1:
                    downstream_key = waves[1][0]
                    res = publish_package(
                        cfg,
                        downstream_key,
                        versions[downstream_key],
                        mirror_map=mirror_map,
                        strategy="reviewed-pr",
                        skip_xcodebuild=quick,
                        forge=forge,
                    )
                    if res["status"] != "awaiting_dependency":
                        raise AssertionError(f"Expected awaiting_dependency for {downstream_key}, got {res}")
                    rec["checks"].append(
                        f"{downstream_key} cleanly returned awaiting_dependency on {res['dependency']} {res['minimum']}"
                    )
                else:
                    rec["checks"].append("single-wave workspace (no downstream dependency to gate)")

            # Step 3: Publish every wave through reviewed-PR flow + queue completion.
            with step(3, "Publish all waves via reviewed-PR + human merge + queue completion") as rec:
                for wave_idx, wave in enumerate(waves, start=1):
                    for key in wave:
                        ver = versions[key]
                        # Tag monorepo component release intent.
                        tag_name = f"{cfg.package(key).component}-{ver}"
                        git(work_mono, "tag", tag_name)
                        git(work_mono, "push", "--quiet", "origin", f"refs/tags/{tag_name}")
                        forge.add_source_release(cfg.repository.full_name, tag_name)

                        # Open bootstrap PR.
                        first = publish_package(
                            cfg,
                            key,
                            ver,
                            mirror_map=mirror_map,
                            strategy="reviewed-pr",
                            skip_xcodebuild=quick,
                            forge=forge,
                        )
                        if first["status"] != "awaiting_review":
                            raise AssertionError(f"Expected awaiting_review for {key}, got {first}")

                        # Queue must report awaiting_review (not pending) while PR is open.
                        pending, skipped = discover_queue(cfg, forge=forge, mirror_map=mirror_map)
                        if any(p["package"] == key for p in pending):
                            raise AssertionError(f"Open PR for {key} should not be pending in queue")

                        # Human merges PR.
                        forge.merge_pull(cfg.full_repository(key), int(first["pullRequestNumber"]), merge_dir)

                        # Queue now discovers pending completion!
                        pending, skipped = discover_queue(cfg, forge=forge, mirror_map=mirror_map)
                        if not any(p["package"] == key and p["version"] == ver for p in pending):
                            raise AssertionError(f"Merged PR for {key} was not queued as pending: {pending}, {skipped}")

                        # Complete publication -> creates immutable tag + modeled Release!
                        done = publish_package(
                            cfg,
                            key,
                            ver,
                            mirror_map=mirror_map,
                            strategy="reviewed-pr",
                            skip_xcodebuild=quick,
                            forge=forge,
                        )
                        if done["status"] != "published" or done["tag"] != ver:
                            raise AssertionError(f"Expected published for {key}, got {done}")

                        # Rerun must be idempotent and reuse the existing tag without failing.
                        rerun = publish_package(
                            cfg,
                            key,
                            ver,
                            mirror_map=mirror_map,
                            strategy="reviewed-pr",
                            skip_xcodebuild=quick,
                            forge=forge,
                        )
                        if rerun["status"] != "published" or not rerun["reusedTag"]:
                            raise AssertionError(f"Idempotent rerun failed for {key}: {rerun}")

                        rec["checks"].append(f"wave {wave_idx}: {key} {ver} published & verified idempotent")

            # Step 4: Clean isolated consumer build for every published package!
            with step(4, "Verify clean isolated consumer install for every published package") as rec:
                mirror_map = {
                    cfg.package_url(k): remotes / f"{p.repo_name()}.git" for k, p in cfg.packages.items()
                }
                for key in cfg.topological_order():
                    ver = versions[key]
                    cres = verify_consumer(
                        cfg,
                        key,
                        ver,
                        destination=lab_dir / "consumer-evidence" / key,
                        mirror_map=mirror_map,
                        use_swift_build_only=True,
                    )
                    if cres["status"] != "passed":
                        raise AssertionError(f"Consumer check failed for {key}: {cres}")
                    rec["checks"].append(f"consumer built {key}=={ver} cleanly ({cres['resolved']})")

            # Step 5: Verify direct-push strategy on local bare remotes!
            with step(5, "Verify direct-push strategy across all waves") as rec:
                for key in cfg.topological_order():
                    ver = versions[key]
                    dres = publish_package(
                        cfg,
                        key,
                        ver,
                        mirror_root=direct_remotes,
                        strategy="direct-push",
                        skip_xcodebuild=quick,
                    )
                    if dres["status"] != "published" or dres["strategy"] != "direct-push":
                        raise AssertionError(f"Direct-push failed for {key}: {dres}")
                    rec["checks"].append(f"direct-push published {key} {ver}")

            # Step 6: Verify drift detection catches tampered files on publication checkout.
            with step(6, "Verify provenance drift detection blocks tampered exports") as rec:
                root_key = waves[0][0]
                tamper_dir = lab_dir / "tamper-check"
                run(["git", "clone", "--quiet", str(remotes / f"{cfg.package(root_key).repo_name()}.git"), tamper_dir])
                verify_tree(tamper_dir)  # Clean checkout passes.
                (tamper_dir / "README.md").write_text("TAMPERED\n", encoding="utf-8")
                try:
                    verify_tree(tamper_dir)
                except ValueError as err:
                    if "drift" not in str(err).lower():
                        raise
                    rec["checks"].append(f"drift check rejected tampered README.md ({err})")
                else:
                    raise AssertionError("Expected verify_tree to reject tampered file")

            # Step 7: Verify maintenance branch creation when default branch moves to a newer minor!
            with step(7, "Verify maintenance branch creation on older minor line") as rec:
                root_key = waves[0][0]
                root_pkg = cfg.package(root_key)
                old_ver = versions[root_key]
                maj, minor, _ = map(int, old_ver.split("."))
                next_minor = f"{maj}.{minor + 1}.0"
                # Advance manifest & version.txt on default branch.
                rp_manifest = work_mono / ".release-please-manifest.json"
                if rp_manifest.is_file():
                    mdata = load_json(rp_manifest)
                    mdata[root_pkg.path] = next_minor
                    write_json(rp_manifest, mdata)
                vf = work_mono / root_pkg.path / (root_pkg.version_check.version_file or "version.txt")
                if vf.is_file():
                    vf.write_text(next_minor + "\n", encoding="utf-8")
                commit_all(work_mono, f"chore(release): {root_pkg.component} {next_minor}", check_whitespace=False)
                git(work_mono, "push", "--quiet", "origin", default_branch)

                maint = create_maintenance_branch(cfg, root_key, old_ver)
                expected_branch = f"release/{root_key}-{maj}.{minor}.x"
                if maint["branch"] != expected_branch:
                    raise AssertionError(f"Expected {expected_branch}, got {maint}")
                rec["checks"].append(f"created maintenance branch {expected_branch} from {maint['tag']}")
        finally:
            os.environ.clear()
            os.environ.update(old_env)

        evidence["status"] = "passed"
        write_json(lab_dir / "evidence.json", evidence)
        return evidence
    finally:
        if managed_temp is not None:
            managed_temp.cleanup()
