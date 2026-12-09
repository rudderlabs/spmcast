"""Validate an anchor tag `<component>-<version>` on the default branch (no GitHub Release)."""
from __future__ import annotations

from .config import WorkspaceConfig
from .git_utils import SEMVER_RE, SHA40_RE, git


def validate_anchor(config: WorkspaceConfig, key: str, version: str, sha: str) -> str:
    pkg = config.package(key)
    if key not in config.allowlist:
        raise ValueError(f"Package {key!r} is not in the allowlist")
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Version must be X.Y.Z, got {version!r}")
    if not SHA40_RE.fullmatch(sha):
        raise ValueError(f"SHA must be a full 40-character commit SHA, got {sha!r}")

    default_branch = config.repository.default_branch
    branch_ref = (
        f"origin/{default_branch}"
        if git(config.root, "for-each-ref", f"refs/remotes/origin/{default_branch}")
        else default_branch
    )
    git(config.root, "merge-base", "--is-ancestor", sha, branch_ref)

    vf = pkg.version_check.version_file
    if vf:
        try:
            recorded = git(config.root, "show", f"{sha}:{pkg.path}/{vf}").strip()
        except RuntimeError as error:
            raise ValueError(
                f"{pkg.path}/{vf} does not exist at commit {sha}; cannot anchor {key} {version}"
            ) from error
        if recorded != version:
            raise ValueError(f"{pkg.path}/{vf} at {sha} ({recorded}) differs from anchor version {version}")
    else:
        try:
            obj_type = git(config.root, "cat-file", "-t", f"{sha}:{pkg.path}")
        except RuntimeError as error:
            raise ValueError(f"Package directory {pkg.path} does not exist at commit {sha}") from error
        if obj_type != "tree":
            raise ValueError(
                f"Package path {pkg.path} at commit {sha} is {obj_type!r}, expected a directory ('tree')"
            )

    tag = f"{pkg.component}-{version}"
    if git(config.root, "tag", "--list", tag):
        raise ValueError(f"Anchor tag already exists: {tag}")
    return tag
