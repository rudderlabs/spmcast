"""Maintenance lines: patch an older X.Y line of one package while the default branch advances."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
from typing import Any

from .config import WorkspaceConfig
from .git_utils import SEMVER_RE, commit_all, git, line_tuple, semver_tuple

MAINTENANCE_BRANCH_RE = re.compile(r"release/([a-z][a-z0-9-]*)-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.x\Z")


def branch_name(key: str, version: str) -> str:
    major, minor = line_tuple(version)
    return f"release/{key}-{major}.{minor}.x"


def public_base(config: WorkspaceConfig, source_branch: str, version: str) -> str:
    default_branch = config.repository.default_branch
    if source_branch == default_branch:
        return default_branch
    major, minor = line_tuple(version)
    return f"release/{major}.{minor}.x"


def branch_ref(root: Path, branch: str) -> str:
    """Prefer the remote branch, falling back to a local branch for offline work."""
    remote = f"refs/remotes/origin/{branch}"
    local = f"refs/heads/{branch}"
    tags = {f"refs/tags/{branch}", f"refs/tags/origin/{branch}"}
    refs = set(git(root, "for-each-ref", "--format=%(refname)", remote, local, *tags).splitlines())
    if refs & tags:
        raise ValueError(f"Tag conflicts with branch {branch}")
    return remote if remote in refs else local


def _is_ancestor(root: Path, sha: str, ref: str) -> bool:
    try:
        tip = git(root, "show-ref", "--verify", "--hash", ref)
        git(root, "merge-base", "--is-ancestor", sha, tip)
        return True
    except RuntimeError:
        return False


def source_line(
    config: WorkspaceConfig,
    key: str,
    sha: str,
    version: str,
    *,
    git_root: Path | None = None,
) -> str:
    repo = git_root or config.root
    default_branch = config.repository.default_branch
    for branch in (default_branch, branch_name(key, version)):
        if _is_ancestor(repo, sha, branch_ref(repo, branch)):
            return branch
    raise ValueError(f"Source commit {sha} is on neither {default_branch} nor {branch}")


def validate_target_branch(config: WorkspaceConfig, ref_name: str) -> str:
    default_branch = config.repository.default_branch
    if ref_name == default_branch:
        return ref_name
    match = MAINTENANCE_BRANCH_RE.fullmatch(ref_name)
    if not match or match[1] not in config.packages:
        raise ValueError(f"Not {default_branch} or a valid maintenance branch release/<key>-X.Y.x: {ref_name}")
    return ref_name


def single_package_patch_config(rp_config: dict[str, Any], package_path: str) -> dict[str, Any]:
    if package_path not in rp_config.get("packages", {}):
        raise ValueError(f"release-please-config.json has no package {package_path!r}")
    return {
        **rp_config,
        "packages": {
            package_path: {
                **rp_config["packages"][package_path],
                "versioning": "always-bump-patch",
            }
        },
    }


def create_maintenance_branch(
    config: WorkspaceConfig,
    key: str,
    version: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    pkg = config.package(key)
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Version must be X.Y.Z, got {version!r}")

    tag = f"{pkg.component}-{version}"
    branch = branch_name(key, version)
    try:
        sha = git(config.root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    except RuntimeError:
        raise ValueError(f"Monorepo tag {tag} is missing") from None

    prefix = re.compile(re.escape(pkg.component) + r"-(.+)\Z")
    all_versions = [
        m[1]
        for t in git(config.root, "tag", "--list").split()
        if (m := prefix.match(t)) and SEMVER_RE.fullmatch(m[1])
    ]
    same_line = [v for v in all_versions if line_tuple(v) == line_tuple(version)]
    latest = max(same_line, key=semver_tuple)
    if latest != version:
        major, minor = line_tuple(version)
        raise ValueError(f"{version} is not the latest {major}.{minor} patch; use {latest}")

    default_branch = config.repository.default_branch
    if config.publication.release_provider == "release-please":
        manifest_ref = branch_ref(config.root, default_branch)
        main_ver = json.loads(git(config.root, "show", f"{manifest_ref}:.release-please-manifest.json"))[pkg.path]
        if line_tuple(main_ver) <= line_tuple(version):
            raise ValueError(f"{default_branch} is still on {main_ver}; release the fix from {default_branch}")

    if git(config.root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
        raise ValueError(f"Branch {branch} already exists on origin")

    rp_patch_cfg = None
    if config.publication.release_provider == "release-please":
        rp_patch_cfg = single_package_patch_config(
            json.loads(git(config.root, "show", f"{sha}:release-please-config.json")),
            pkg.path,
        )

    major, minor = line_tuple(version)
    message = f"chore({key}): start {major}.{minor}.x maintenance line"
    plan: dict[str, Any] = {
        "branch": branch,
        "tag": tag,
        "from": sha,
        "message": message,
        "dryRun": dry_run,
    }
    if dry_run:
        return plan

    with tempfile.TemporaryDirectory(prefix="spmcast-maint-") as temp_dir:
        work = Path(temp_dir) / "branch"
        git(config.root, "worktree", "add", "--quiet", "--detach", work, sha)
        try:
            if rp_patch_cfg is not None:
                (work / "release-please-config.json").write_text(
                    json.dumps(rp_patch_cfg, indent=2) + "\n",
                    encoding="utf-8",
                )
                plan["commit"] = commit_all(work, message)
            else:
                plan["commit"] = sha
            git(work, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        finally:
            git(config.root, "worktree", "remove", "--force", work)
    return plan
