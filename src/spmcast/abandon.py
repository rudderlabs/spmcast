"""Abandon Unpublished Version: safely discard an untagged release so the version number can be reused."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from .config import WorkspaceConfig
from .forge import GitHubForge
from .git_utils import (
    SEMVER_RE,
    SHA40_RE,
    commit_all,
    ensure_git_identity,
    exact_ref,
    git,
    git_probe,
    isolated_env,
    load_json,
    run,
    semver_tuple,
)
from .maintenance import branch_ref, public_base, source_line
from .publish import (
    ABANDON_PREFIX,
    ROLL_FORWARD_MSG,
    abandon_state,
    branch_for,
    check_bot_identity,
    delete_remote_branch,
    find_live_pr,
    mark_pr_discarded,
    validate_pr_identity,
    verify_tree,
)

OVERRIDE_MARKER = "BEGIN_COMMIT_OVERRIDE"


def discard_branch(key: str, version: str) -> str:
    return f"discard/{key}/{version}"


def _discard_prs(config: WorkspaceConfig, forge: GitHubForge, key: str, version: str) -> list[dict[str, Any]]:
    bot_login = config.require_bot_login() if config.publication.strategy == "reviewed-pr" else config.publication.bot.login
    prs = forge.list_pulls(config.repository.full_name, config.repository.owner, discard_branch(key, version))
    return [p for p in prs if not bot_login or p["user"]["login"] == bot_login]


def _allowed_release_files(config: WorkspaceConfig, key: str, sha: str) -> set[str]:
    pkg = config.package(key)
    allowed = {".release-please-manifest.json", f"{pkg.path}/CHANGELOG.md", f"{pkg.path}/version.txt"}
    if pkg.version_check.version_file:
        allowed.add(f"{pkg.path}/{pkg.version_check.version_file}")
    if pkg.version_check.swift_version_file:
        allowed.add(f"{pkg.path}/{pkg.version_check.swift_version_file}")
    if config.publication.release_provider == "release-please":
        rp_cfg = json.loads(git(config.root, "show", f"{sha}:release-please-config.json"))["packages"][pkg.path]
        allowed |= {
            f"{pkg.path}/{f if isinstance(f, str) else f['path']}" for f in rp_cfg.get("extra-files", [])
        }
    return allowed


def check_abandon(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    *,
    mirror_map: dict[str, Path] | None = None,
) -> dict[str, Any] | None:
    """Run all safety guards before discarding; returns None if already discarded, else the rollback plan."""
    if config.publication.strategy == "reviewed-pr":
        config.require_bot_login()
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Version must be X.Y.Z, got {version!r}")
    pkg = config.package(key)
    tag = f"{pkg.component}-{version}"
    canonical = config.trusted_write_url(key)
    remote = str(mirror_map[canonical]) if mirror_map and canonical in mirror_map else canonical
    read_env = (
        None
        if mirror_map
        else isolated_env(
            authenticated=(config.publication.visibility == "private"),
            allowed_hosts=(config.repository.host,),
            allowed_repos=(config.full_repository(key),),
        )
    )
    if run(["git", "ls-remote", "--tags", remote, f"refs/tags/{version}"], env=read_env):
        raise ValueError(ROLL_FORWARD_MSG.format(version=version))

    prs = _discard_prs(config, forge, key, version)
    try:
        sha = git(config.root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    except RuntimeError:
        if any(p["state"] == "open" or p.get("merged_at") for p in prs):
            return None
        raise ValueError(f"No monorepo tag {tag}; nothing to discard") from None

    matching = [p for p in prs if sha in (p.get("body") or "")]
    closed = [p for p in matching if p["state"] == "closed" and not p.get("merged_at")]
    if closed:
        raise ValueError(f"Rollback PR #{closed[0]['number']} was closed without merging; reopen it and retry")

    branch = source_line(config, key, sha, version)
    if not matching and config.publication.release_provider == "release-please":
        manifest_ref = branch_ref(config.root, branch)
        released = json.loads(git(config.root, "show", f"{manifest_ref}:.release-please-manifest.json")).get(pkg.path)
        if released != version:
            raise ValueError(
                f"{version} is not the latest released {key} on {branch} (manifest says {released}); fix forward"
            )

    # Guard both release-please and manual providers against reverting implementation commits!
    allowed = _allowed_release_files(config, key, sha)
    other = sorted(set(git(config.root, "diff", "--name-only", f"{sha}^", sha).splitlines()) - allowed)
    if other:
        raise ValueError(
            f"Release commit of {tag} changes non-release files ({', '.join(other)}); fix forward instead of reverting"
        )

    return {
        "tag": tag,
        "sha": sha,
        "component": pkg.component,
        "branch": branch,
        "base": public_base(config, branch, version),
        "rollback": matching[0] if matching else None,
    }


def revert_merged_public_pr(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    repo: Path,
    base: str,
) -> tuple[str, dict[str, Any]]:
    if git(repo, "for-each-ref", "--format=%(refname)", f"refs/tags/{version}"):
        raise ValueError(ROLL_FORWARD_MSG.format(version=version))
    pr = find_live_pr(config, forge, key, version)
    if not pr:
        raise ValueError("No publication PR for this version; nothing to revert")
    status = abandon_state(config, forge, key, version, pr, base)
    if status:
        return status, find_live_pr(config, forge, key, version, ABANDON_PREFIX) or pr
    if not pr["merged"]:
        raise ValueError("Publication PR is not merged; nothing to revert")

    branch = branch_for(key, version, ABANDON_PREFIX)
    if find_live_pr(config, forge, key, version, ABANDON_PREFIX):
        raise ValueError(f"Abandon PR was closed without merging; delete branch {branch} to request it again")

    remote_ref = f"refs/remotes/origin/{branch}"
    pushed = bool(git(repo, "for-each-ref", "--format=%(refname)", remote_ref))
    if pushed:
        git(repo, "checkout", "--detach", remote_ref)
    else:
        check_bot_identity(config, repo)
        sha = pr["merge_commit_sha"]
        if not SHA40_RE.fullmatch(sha or ""):
            raise ValueError("Publication PR merge commit SHA is missing")
        git(repo, "fetch", "--no-tags", "origin", sha)
        git(repo, "merge-base", "--is-ancestor", sha, exact_ref(repo, f"refs/remotes/origin/{base}"))
        git(repo, "checkout", "-b", branch, f"refs/remotes/origin/{base}")
        parents = git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        git(repo, "revert", "--no-edit", *(["-m", "1"] if len(parents) > 1 else []), sha)

    if (repo / ".publication.json").exists():
        previous = verify_tree(repo)
        if semver_tuple(previous["version"]) >= semver_tuple(version):
            raise ValueError("Revert does not restore an earlier verified publication")

    if not pushed:
        git(repo, "push", "origin", f"HEAD:refs/heads/{branch}")

    forge.create_pull(
        config.full_repository(key),
        base=base,
        head=branch,
        title=git(repo, "log", "-1", "--format=%s"),
        body=git(repo, "log", "-1", "--format=%b"),
    )
    revert = find_live_pr(config, forge, key, version, ABANDON_PREFIX)
    if not revert:
        raise ValueError("Created abandon revert PR could not be verified")
    validate_pr_identity(config, revert, key, version, ABANDON_PREFIX, base)
    return "awaiting_review", revert


def discard_public_side(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    repo: Path,
    base: str,
    run_url: str,
) -> tuple[str, dict[str, Any]] | None:
    """Discard untagged public state: close/revert PR in reviewed-pr mode, or revert partial direct-push commit."""
    if config.publication.strategy == "direct-push":
        pub_ref = f"refs/remotes/origin/{base}"
        if git(repo, "for-each-ref", "--format=%(refname)", pub_ref):
            git(repo, "checkout", "-B", base, pub_ref)
            if (repo / ".publication.json").exists():
                prov = verify_tree(repo)
                if prov.get("package") == key and prov.get("version") == version:
                    head_sha = git(repo, "rev-parse", "HEAD")
                    parents = git(repo, "rev-list", "--parents", "-n", "1", head_sha).split()[1:]
                    if not parents:
                        raise ValueError(
                            f"Untagged initial direct-push commit for {key} {version} cannot be reverted automatically; "
                            "finish tagging it or reset the empty destination repository"
                        )
                    ensure_git_identity(repo)
                    git(repo, "revert", "--no-edit", *(["-m", "1"] if len(parents) > 1 else []), head_sha)
                    if (repo / ".publication.json").exists():
                        restored = verify_tree(repo)
                        if semver_tuple(restored["version"]) >= semver_tuple(version):
                            raise ValueError("Direct-push revert did not restore an earlier verified publication")
                    git(repo, "push", "origin", f"HEAD:refs/heads/{base}")
        return None

    config.require_bot_login()
    pr = find_live_pr(config, forge, key, version)
    if pr:
        validate_pr_identity(config, pr, key, version, base=base)
        if pr["merged"]:
            status, revert = revert_merged_public_pr(config, forge, key, version, repo, base)
            if status != "abandoned":
                return status, revert
        mark_pr_discarded(config, forge, pr, run_url)

    revert = find_live_pr(config, forge, key, version, ABANDON_PREFIX)
    if revert and revert["merged"]:
        validate_pr_identity(config, revert, key, version, ABANDON_PREFIX, base)
        mark_pr_discarded(config, forge, revert, run_url)

    for mode in ("normal", ABANDON_PREFIX):
        delete_remote_branch(repo, branch_for(key, version, mode))

    # Guard against any stranded untagged commit matching `version` still on destination `base`.
    pub_ref = f"refs/remotes/origin/{base}"
    if git(repo, "for-each-ref", "--format=%(refname)", pub_ref):
        git(repo, "checkout", "--detach", pub_ref)
        if (repo / ".publication.json").exists():
            prov = load_json(repo / ".publication.json")
            if prov.get("package") == key and prov.get("version") == version:
                raise ValueError(
                    f"Destination branch {base} still contains untagged publication {key} {version}; "
                    "revert it before rolling back source"
                )
    return None


def _verify_destination_clear_before_delete(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    base: str,
    *,
    mirror_map: dict[str, Path] | None = None,
) -> None:
    """Re-verify destination has no tag, live publication PR, or matching untagged commit right before deleting source."""
    canonical = config.trusted_write_url(key)
    remote = str(mirror_map[canonical]) if mirror_map and canonical in mirror_map else canonical
    read_env = (
        None
        if mirror_map
        else isolated_env(
            authenticated=(config.publication.visibility == "private"),
            allowed_hosts=(config.repository.host,),
            allowed_repos=(config.full_repository(key),),
        )
    )
    if run(["git", "ls-remote", "--tags", remote, f"refs/tags/{version}"], env=read_env):
        raise ValueError(ROLL_FORWARD_MSG.format(version=version))
    if config.publication.strategy == "reviewed-pr":
        live_pr = find_live_pr(config, forge, key, version)
        if live_pr is not None:
            raise ValueError(
                f"Concurrent publication PR #{live_pr['number']} appeared for {key} {version}; "
                "aborting source tag deletion"
            )
    with tempfile.TemporaryDirectory(prefix="spmcast-abandon-check-") as temp_dir:
        probe = Path(temp_dir) / "probe"
        run(["git", "clone", "--quiet", "--no-checkout", remote, probe], env=read_env)
        pub_ref = f"refs/remotes/origin/{base}"
        if git(probe, "for-each-ref", "--format=%(refname)", pub_ref):
            git(probe, "checkout", "--quiet", "--detach", pub_ref)
            if (probe / ".publication.json").exists():
                prov = load_json(probe / ".publication.json")
                if prov.get("package") == key and prov.get("version") == version:
                    raise ValueError(
                        f"Destination branch {base} contains untagged publication {key} {version}; "
                        "aborting source tag deletion"
                    )


def _matches_discard_message(body: str, message: str, sha: str) -> bool:
    """Require the rendered revert, allowing only sign-off and scan trailers appended by hooks."""
    expected = message.strip()
    if sha not in expected:
        return False
    if body == expected:
        return True
    if not body.startswith(expected + "\n"):
        return False
    for line in body[len(expected):].lstrip("\n").splitlines():
        key, _, value = line.partition(":")
        if key.lower() not in {"signed-off-by", "scanned-by"} or not value.strip():
            return False
    return True


def _prepare_discard_branch(root: Path, branch: str, head: str, sha: str, message: str) -> str:
    """Push a new revert or verify the one left by a failed PR creation."""
    ref = f"refs/heads/{head}"
    base = exact_ref(root, branch_ref(root, branch))
    refs = git(root, "ls-remote", "--heads", "origin", ref).splitlines()
    tip = next((line.split("\t")[0] for line in refs if line.endswith(f"\t{ref}")), None)
    if tip:
        # Rebuild from the original parent, even if the release branch has advanced.
        git(root, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", tip)
        parent = git(root, "show", "-s", "--format=%P", tip)
        body = git(root, "show", "-s", "--format=%B", tip)
        if not SHA40_RE.fullmatch(parent) or not _matches_discard_message(body, message, sha):
            raise ValueError(f"Existing branch {head} is not the expected revert of {sha}")
        if (
            git_probe(root, "merge-base", "--is-ancestor", sha, parent).returncode
            or git_probe(root, "merge-base", "--is-ancestor", parent, base).returncode
        ):
            raise ValueError(f"Existing branch {head} is not based on {branch} at or after {sha}")
        base = parent

    with tempfile.TemporaryDirectory(prefix="spmcast-discard-") as temp_dir:
        work = Path(temp_dir) / "line"
        git(root, "worktree", "add", "--quiet", "--detach", work, base)
        try:
            parents = git(root, "rev-list", "--parents", "-n", "1", sha).split()[1:]
            git(work, "revert", "--no-commit", *(["-m", "1"] if len(parents) > 1 else []), sha)
            if tip:
                if git(work, "write-tree") != git(work, "rev-parse", f"{tip}^{{tree}}"):
                    raise ValueError(f"Existing branch {head} does not match the revert of {sha}")
                return tip
            git(work, "commit", "--quiet", "-m", message)
            git(work, "push", "--quiet", "origin", f"HEAD:{ref}")
            return git(work, "rev-parse", "HEAD")
        finally:
            git(root, "worktree", "remove", "--force", work)


def rollback_monorepo_side(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    plan: dict[str, Any],
    *,
    run_url: str = "",
    mirror_map: dict[str, Path] | None = None,
) -> int:
    """Open monorepo rollback PR, add Release Please commit override, and delete monorepo tag/release."""
    tag, sha, branch, component = plan["tag"], plan["sha"], plan["branch"], plan["component"]
    pr = plan["rollback"]
    if not pr:
        head = discard_branch(key, version)
        message = config.render_text("discardCommit", key=key, component=component, version=version, sha=sha)
        tip = _prepare_discard_branch(config.root, branch, head, sha, message)

        forge.create_pull(
            config.repository.full_name,
            base=branch,
            head=head,
            title=message.splitlines()[0],
            body=config.render_text(
                "discardPullRequestBody", component=component, version=version, sha=sha, run=run_url
            ),
        )
        pr = next((p for p in _discard_prs(config, forge, key, version) if sha in (p.get("body") or "")), None)
        if not pr or pr["head"]["sha"] != tip:
            raise ValueError("Created rollback PR could not be verified")

    if config.publication.release_provider == "release-please":
        commit_prs = [
            p for p in forge.commit_pulls(config.repository.full_name, sha) if p.get("merge_commit_sha") == sha
        ]
        if len(commit_prs) != 1:
            raise ValueError(f"Expected one merged release PR for {sha}, found {len(commit_prs)}")
        body = commit_prs[0].get("body") or ""
        if OVERRIDE_MARKER not in body:
            override = config.render_text("discardOverride", key=key, component=component, version=version)
            forge.patch_pull_body(
                config.repository.full_name, int(commit_prs[0]["number"]), f"{body.rstrip()}\n\n{override}\n"
            )

    # Re-verify destination state immediately before deleting monorepo release/tag to prevent publish races.
    _verify_destination_clear_before_delete(config, forge, key, version, plan["base"], mirror_map=mirror_map)

    releases = forge.list_releases(config.repository.full_name)
    if any(r["tag_name"] == tag for r in releases):
        forge.delete_release(config.repository.full_name, tag, cleanup_tag=True)
    elif git(config.root, "ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
        git(config.root, "push", "--quiet", "origin", f":refs/tags/{tag}")

    return int(pr["number"])
