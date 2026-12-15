"""Publication state machine: reviewed-PR and direct-push publication, takeover, bootstrap, and drift safety."""
from __future__ import annotations

from fnmatch import fnmatch
import os
from pathlib import Path
import platform as sys_platform
import re
import shutil
import tempfile
from typing import Any

from .config import PackageConfig, WorkspaceConfig, load_config
from .export import export_package
from .forge import GitHubForge
from .git_utils import (
    SEMVER_RE,
    SHA40_RE,
    anonymous_env,
    commit_all,
    configure_mirrors,
    ensure_git_identity,
    exact_ref,
    file_hashes,
    file_lock,
    git,
    git_probe,
    isolated_env,
    line_tuple,
    load_json,
    run,
    semver_tuple,
    swift_options,
    tree_hashes,
    write_json,
)
from .maintenance import branch_name, public_base, source_line
from .notes import previous_semver_tag, render_notes, render_release_body
from .swiftpm import manifest_summary, platform_builds

MODES = ("normal", "takeover", "bootstrap")
README_ONLY_RE = re.compile(r"(?:README|LICENSE)[^/]*\Z|\.gitignore\Z", re.I)
WORKFLOWS_BLOCK_REASON = "Remove .github/workflows by PR before takeover"
ABANDON_PREFIX = "abandon"
DISCARDED_MARKER = "<!-- discarded -->"
ROLL_FORWARD_MSG = "{version} is already public and is never discarded; roll forward with a new release instead"


class AbandonedError(ValueError):
    """Raised when a version was discarded before its public tag."""


def branch_for(key: str, version: str, mode: str = "normal") -> str:
    prefix = mode if mode in ("takeover", ABANDON_PREFIX) else "publication"
    return f"{prefix}/{key}/{version}"


def verify_tree(repo: Path) -> dict[str, Any]:
    provenance_path = repo / ".publication.json"
    if not provenance_path.is_file():
        raise ValueError("Publication repository is missing .publication.json")
    provenance = load_json(provenance_path)
    published = provenance["fileHashes"]
    current = file_hashes(repo)
    if any(published.get(p) != current.get(p) for p in published.keys() | current.keys()):
        raise ValueError("Publication repository contains manual drift")
    return provenance


def verify_merged(
    repo: Path, source: WorkspaceConfig, key: str, version: str, source_sha: str
) -> dict[str, Any]:
    provenance = verify_tree(repo)
    if (provenance.get("package"), provenance.get("version"), provenance.get("sourceCommit")) != (
        key,
        version,
        source_sha,
    ):
        raise ValueError("Merged publication differs from the approved release intent")
    # The destination controls both the files and their recorded hashes. Rebuild
    # from the approved commit, even if the caller's working tree has changed.
    with tempfile.TemporaryDirectory(prefix="spmcast-verify-") as tmp:
        checkout = Path(tmp) / "source"
        git(source.root, "worktree", "add", "--quiet", "--detach", checkout, source_sha)
        try:
            config_path = source.config_path.relative_to(source.root)
            snapshot = load_config(checkout, config_path, confine_to_root=True)
            expected = export_package(snapshot, key, version, Path(tmp) / "export")
            if expected["fileHashes"] != provenance["fileHashes"]:
                raise ValueError("Publication differs from fresh source export")
        finally:
            git(source.root, "worktree", "remove", "--force", checkout)
    return provenance


def repo_layout(repo: Path) -> str:
    """Classify a publication checkout as `generated`, `readme-only`, or `foreign`."""
    if (repo / ".publication.json").exists():
        return "generated"
    files = git(repo, "ls-files").splitlines()
    if not files:
        return "readme-only"
    has_readme = any(f.upper().startswith("README") for f in files)
    return "readme-only" if has_readme and all(README_ONLY_RE.match(f) for f in files) else "foreign"


def tag_exists(repo: Path, version: str) -> bool:
    return f"refs/tags/{version}" in git(repo, "for-each-ref", "--format=%(refname)", "refs/tags").splitlines()


def semver_tags(repo: Path) -> list[str]:
    return [
        t
        for t in git(repo, "for-each-ref", "--format=%(refname:short)", "refs/tags").splitlines()
        if SEMVER_RE.fullmatch(t)
    ]


def maintenance_base_start(repo: Path, version: str) -> str:
    older = [t for t in semver_tags(repo) if line_tuple(t) == line_tuple(version) and semver_tuple(t) < semver_tuple(version)]
    if not older:
        major, minor = line_tuple(version)
        raise ValueError(f"No public {major}.{minor}.* tag found to start maintenance branch from")
    return git(repo, "rev-parse", f"refs/tags/{max(older, key=semver_tuple)}^{{commit}}")


def takeover_check(baseline: Path, stage: Path, pkg: PackageConfig) -> None:
    """Verify Sources/ is byte-identical to baseline tag and Package.swift is semantically identical."""
    old = tree_hashes(baseline / "Sources")
    new = tree_hashes(stage / "Sources")
    allowed_added: set[str] = set()
    if pkg.version_check.swift_version_file:
        rel = Path(pkg.version_check.swift_version_file)
        if rel.parts and rel.parts[0] == "Sources":
            allowed_added.add(Path(*rel.parts[1:]).as_posix())
    else:
        allowed_added.add(f"{pkg.primary_target}/Version.swift")

    added = set(new) - set(old) - allowed_added
    changed = sorted(added | {p for p in old if new.get(p) != old[p]})
    if changed:
        raise ValueError("Takeover Sources/ differ from baseline tag: " + ", ".join(changed[:20]))
    before, after = manifest_summary(baseline), manifest_summary(stage)
    differences = [k for k in after if before[k] != after[k]]
    if differences:
        raise ValueError("Takeover Package.swift differs semantically: " + ", ".join(differences))


def validate_exported_stage(
    config: WorkspaceConfig,
    stage: Path,
    state: Path,
    pkg: PackageConfig,
    mirror_map: dict[str, Path] | None = None,
    *,
    skip_xcodebuild: bool = False,
    dependency_config: WorkspaceConfig | None = None,
) -> None:
    if mirror_map:
        configure_mirrors(stage, mirror_map)
        configure_mirrors(stage, mirror_map, config_path=state / "config")
    authenticated = config.publication.visibility == "private"
    allowed_hosts = (config.repository.host,)
    allowed_repos = (
        config.upstream_read_full_repositories(pkg.key, dependency_config=dependency_config)
        if authenticated
        else None
    )
    env = isolated_env(
        authenticated=authenticated,
        allowed_hosts=allowed_hosts,
        allowed_repos=allowed_repos,
    )
    plat_names = [p.split()[0] for p in pkg.platforms]
    if not plat_names or "macOS" in plat_names or sys_platform.system() != "Darwin":
        run(["swift", "build", *swift_options(state)], cwd=stage, env=env)
    if not skip_xcodebuild and sys_platform.system() == "Darwin" and pkg.platforms:
        platform_builds(
            stage,
            pkg.targets,
            pkg.platforms,
            state,
            authenticated=authenticated,
            allowed_hosts=allowed_hosts,
            allowed_repos=allowed_repos,
        )
    shutil.rmtree(stage / ".swiftpm", ignore_errors=True)
    (stage / "Package.resolved").unlink(missing_ok=True)


def check_bot_identity(config: WorkspaceConfig, repo: Path) -> None:
    bot = config.publication.bot
    if config.publication.strategy == "reviewed-pr":
        config.require_bot_login()
    if not bot.login:
        return
    name = git(repo, "config", "user.name")
    email = git(repo, "config", "user.email")
    if name != bot.login or not bot.matches_email(email):
        raise ValueError(f"Publication commits require configured bot identity {bot.login!r}, got {name!r} <{email}>")


def find_prs(config: WorkspaceConfig, forge: GitHubForge, key: str, version: str, mode: str = "normal") -> list[dict[str, Any]]:
    branch = branch_for(key, version, mode)
    full_repo = config.full_repository(key)
    head_owner = config.package(key).repo_owner(config.repository.owner)
    return forge.list_pulls(full_repo, head_owner, branch)


def is_pr_marked_discarded(config: WorkspaceConfig, forge: GitHubForge, pr: dict[str, Any]) -> bool:
    bot_login = config.require_bot_login()
    if pr["user"]["login"] != bot_login:
        return False
    full_repo = pr["base"]["repo"]["full_name"]
    comments = forge.list_issue_comments(full_repo, int(pr["number"]))
    return any(
        c["user"]["login"] == bot_login and DISCARDED_MARKER in (c.get("body") or "")
        for c in comments
    )


def is_pr_discarded(config: WorkspaceConfig, forge: GitHubForge, pr: dict[str, Any]) -> bool:
    return pr["state"] == "closed" and is_pr_marked_discarded(config, forge, pr)


def find_live_pr(config: WorkspaceConfig, forge: GitHubForge, key: str, version: str, mode: str = "normal") -> dict[str, Any] | None:
    prs = [p for p in find_prs(config, forge, key, version, mode) if not is_pr_discarded(config, forge, p)]
    if len(prs) > 1:
        raise ValueError(f"Multiple live publication PRs match {key} {version} ({mode})")
    return prs[0] if prs else None


def mark_pr_discarded(config: WorkspaceConfig, forge: GitHubForge, pr: dict[str, Any], run_url: str) -> None:
    full_repo, number = pr["base"]["repo"]["full_name"], int(pr["number"])
    if not is_pr_marked_discarded(config, forge, pr):
        forge.comment_pull(full_repo, number, config.render_text("discardedComment", run=run_url))
    if pr["state"] == "open":
        forge.close_pull(full_repo, number)


def delete_remote_branch(repo: Path, branch: str) -> None:
    if git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
        git(repo, "push", "origin", f":refs/heads/{branch}")


def validate_pr_identity(
    config: WorkspaceConfig,
    pr: dict[str, Any],
    key: str,
    version: str,
    mode: str = "normal",
    base: str | None = None,
) -> None:
    expected_base = base or config.repository.default_branch
    full_repo = config.full_repository(key)
    bot_login = config.require_bot_login()
    if (
        pr["base"]["ref"] != expected_base
        or pr["base"]["repo"]["full_name"] != full_repo
        or pr["head"]["ref"] != branch_for(key, version, mode)
        or (pr["head"].get("repo") or {}).get("full_name") != full_repo
        or pr["user"]["login"] != bot_login
    ):
        raise ValueError("Publication PR identity, branch, or destination differs")


def abandon_state(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    pr: dict[str, Any] | None,
    base: str | None = None,
) -> str | None:
    expected_base = base or config.repository.default_branch
    if not pr or pr["state"] != "closed":
        return None
    validate_pr_identity(config, pr, key, version, base=expected_base)
    if not pr["merged"]:
        return "abandoned" if is_pr_discarded(config, forge, pr) else None
    revert = find_live_pr(config, forge, key, version, ABANDON_PREFIX)
    if not revert:
        return None
    validate_pr_identity(config, revert, key, version, ABANDON_PREFIX, expected_base)
    return "abandoned" if revert["merged"] else "abandoning" if revert["state"] == "open" else None


def _replace_working_tree(repo: Path, stage: Path) -> None:
    for child in repo.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(stage, repo, dirs_exist_ok=True)


def _check_external_dependencies_ready(
    config: WorkspaceConfig,
    pkg: PackageConfig,
    mirror_map: dict[str, Path] | None = None,
    *,
    dependency_config: WorkspaceConfig | None = None,
) -> dict[str, str] | None:
    """Return missing external internal dependency details, or None if all dependencies are tagged."""
    authenticated = config.publication.visibility == "private"
    allowed_repos = (
        config.upstream_read_full_repositories(pkg.key, dependency_config=dependency_config)
        if authenticated
        else None
    )
    env = isolated_env(
        authenticated=authenticated,
        allowed_hosts=(config.repository.host,),
        allowed_repos=allowed_repos,
    )
    for policy in pkg.policies.values():
        if policy.mode == "external" and policy.package and policy.requirement:
            dep_key = policy.package
            minimum = policy.requirement["lower"]
            dep_url = config.trusted_write_url(dep_key)
            remote = str(mirror_map[dep_url]) if mirror_map and dep_url in mirror_map else dep_url
            found = run(["git", "ls-remote", remote, f"refs/tags/{minimum}"], env=env)
            if not found:
                return {"dependency": dep_key, "minimum": minimum}
    return None


def _ensure_release(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    sha: str,
    mirror_root: Path | None,
    render_body,
    latest: bool = True,
) -> str:
    repo_name = config.package(key).repo_name()
    if mirror_root is not None:
        record = mirror_root.parent / "modeled-releases" / repo_name / f"{version}.json"
        kind = "local-model-not-github"
        if record.exists():
            existing = load_json(record)
            if (existing.get("tag"), existing.get("commit"), existing.get("kind")) != (version, sha, kind):
                raise ValueError("Modeled release metadata conflicts")
            return str(record)
        write_json(
            record,
            {
                "tag": version,
                "commit": sha,
                "title": config.render_text("releaseTitle", version=version),
                "body": render_body(),
                "latest": latest,
                "kind": kind,
            },
        )
        return str(record)

    full_repo = config.full_repository(key)
    releases = forge.list_releases(full_repo)
    found = [r for r in releases if r["tag_name"] == version]
    if found:
        if len(found) != 1 or found[0].get("draft"):
            raise ValueError("Existing GitHub Release metadata differs or is draft")
        return str(found[0]["html_url"])
    return forge.create_release(
        full_repo,
        tag=version,
        title=config.render_text("releaseTitle", version=version),
        notes=render_body(),
        latest=latest,
    )


def _reviewed_commit(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    source_sha: str,
    source_config: WorkspaceConfig,
    repo: Path,
    stage: Path,
    prepare,
    mode: str,
    pkg: PackageConfig,
    base: str,
) -> tuple[str | None, dict[str, Any]]:
    branch = branch_for(key, version, mode)
    pr = find_live_pr(config, forge, key, version, mode)
    if pr:
        validate_pr_identity(config, pr, key, version, mode, base)
        if mode != "takeover":
            ab_status = abandon_state(config, forge, key, version, pr, base)
            if ab_status:
                raise AbandonedError(f"{version} is {ab_status}; it is never tagged")
        if pr["state"] == "closed" and not pr["merged"]:
            raise ValueError(
                "Publication PR was closed without merging; review required or run `spmcast abandon`"
            )
        sha = pr["merge_commit_sha"] if pr["merged"] else pr["head"]["sha"]
        if not SHA40_RE.fullmatch(sha or ""):
            raise ValueError("Publication PR commit SHA is missing")
        git(repo, "fetch", "--no-tags", "origin", sha)
        git(repo, "checkout", "--detach", sha)
        if pr["merged"]:
            verify_merged(repo, source_config, key, version, source_sha)
            git(repo, "merge-base", "--is-ancestor", sha, exact_ref(repo, f"refs/remotes/origin/{base}"))
            return sha, pr
        if verify_tree(repo) != prepare(False):
            raise ValueError("Open publication PR differs from approved export")
        return None, pr

    remote_ref = f"refs/remotes/origin/{branch}"
    if git(repo, "for-each-ref", "--format=%(refname)", remote_ref):
        git(repo, "checkout", "--detach", remote_ref)
        if verify_tree(repo) != prepare(False):
            raise ValueError("Existing publication branch conflicts with approved export")
    else:
        check_bot_identity(config, repo)
        prepare(True)
        git(repo, "checkout", "-b", branch, f"refs/remotes/origin/{base}")
        if (repo / ".publication.json").exists():
            previous = load_json(repo / ".publication.json")
            if semver_tuple(previous["version"]) >= semver_tuple(version):
                raise ValueError("New publication version must strictly increase")
        elif mode == "normal":
            raise ValueError("Publication base branch has no provenance; run takeover or bootstrap first")
        _replace_working_tree(repo, stage)
        commit_msg = config.render_text("takeoverCommit" if mode == "takeover" else "commit", version=version)
        commit_all(repo, commit_msg)
        git(repo, "push", "origin", f"HEAD:refs/heads/{branch}")

    removed = git(repo, "diff", "--name-only", "--diff-filter=D", f"refs/remotes/origin/{base}", "HEAD").splitlines()
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8") if (repo / "CHANGELOG.md").is_file() else ""
    body_template = {"takeover": "takeoverPullRequestBody", "bootstrap": "bootstrapPullRequestBody"}.get(
        mode, "pullRequestBody"
    )
    removed_block = (
        config.render_text("removedFiles", files="\n".join(f"- `{f}`" for f in removed)) if removed else ""
    )
    body = config.render_text(
        body_template,
        version=version,
        source=source_sha,
        title=pkg.title,
        notes=render_notes(config, pkg, version, changelog),
        platforms=", ".join(pkg.platforms) or "default SwiftPM platforms",
        removed=removed_block,
    )
    title = config.render_text(
        "takeoverPullRequestTitle" if mode == "takeover" else "pullRequestTitle",
        version=version,
    )
    forge.create_pull(config.full_repository(key), base=base, head=branch, title=title, body=body)
    pr = find_live_pr(config, forge, key, version, mode)
    if not pr:
        raise ValueError("Created publication PR could not be verified")
    validate_pr_identity(config, pr, key, version, mode, base)
    if pr["head"]["sha"] != git(repo, "rev-parse", "HEAD"):
        raise ValueError("Created publication PR head SHA differs from pushed commit")
    return None, pr


def preflight_publish(
    trusted_config: WorkspaceConfig,
    source_config: WorkspaceConfig,
    key: str,
    version: str,
    source_sha: str,
    *,
    mode: str = "normal",
    caller_repo: str | None = None,
    dispatch_ref: str | None = None,
) -> dict[str, Any]:
    """Validate release inputs, ancestry, allowlist, and runner strictly against trusted policy."""
    if mode not in MODES:
        raise ValueError(f"Invalid publication mode: {mode!r}")
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Version must be stable X.Y.Z, got {version!r}")
    if not SHA40_RE.fullmatch(source_sha):
        raise ValueError(f"source_sha must be a full 40-character commit SHA, got {source_sha!r}")
    if caller_repo and caller_repo != trusted_config.repository.full_name:
        raise ValueError(
            f"Caller repository {caller_repo!r} does not match configured {trusted_config.repository.full_name!r}"
        )

    if trusted_config.publication.strategy == "reviewed-pr":
        trusted_config.require_bot_login()

    allowed_repo = trusted_config.allowlist.get(key)
    src_pkg = source_config.package(key)
    if not allowed_repo or src_pkg.repository != allowed_repo:
        raise ValueError(f"{key}: repository {src_pkg.repository!r} is outside the trusted allowlist")
    if src_pkg.url_override and src_pkg.url_override != trusted_config.trusted_write_url(key):
        raise ValueError(f"{key}: package url override {src_pkg.url_override!r} differs from trusted allowlist URL")

    # Validate ancestry strictly against trusted default_branch (never source_config's default_branch).
    line = source_line(trusted_config, key, source_sha, version, git_root=source_config.root)
    if line != trusted_config.repository.default_branch and mode != "normal":
        raise ValueError("Maintenance line publication supports mode=normal only")

    default_ref = f"refs/heads/{trusted_config.repository.default_branch}"
    expected_maint_branch = branch_name(key, version)
    if dispatch_ref:
        if dispatch_ref == default_ref:
            pass
        elif dispatch_ref == f"refs/heads/{expected_maint_branch}" and line == expected_maint_branch:
            pass
        else:
            raise ValueError(
                f"Dispatch ref {dispatch_ref!r} does not match allowed line for {key} {version} "
                f"(expected {default_ref!r} or refs/heads/{expected_maint_branch!r} matching resolved line {line!r})"
            )

    # Validate runner requested by source snapshot strictly against trusted allowedRunners.
    requested_runner = src_pkg.runner or trusted_config.ci.default_runner
    runner = trusted_config.validate_runner(requested_runner, context=key)

    dest_owner, dest_repo = trusted_config.allowlisted_owner_repo(key)
    if trusted_config.publication.visibility == "private":
        scopes = trusted_config.upstream_read_scopes(
            key,
            dependency_config=source_config,
            enforce_trusted_graph=True,
        )
        if len(scopes) != 1 or dest_owner not in scopes or not scopes[dest_owner]:
            owners_desc = ", ".join(sorted(scopes)) or "none"
            raise ValueError(
                f"Private read token for {key} cannot be scoped cleanly to owner {dest_owner!r} "
                f"(resolved dependency owners: {owners_desc})"
            )
        read_repos = scopes[dest_owner]
    else:
        scopes = trusted_config.upstream_read_scopes(
            key,
            dependency_config=source_config,
            enforce_trusted_graph=False,
        )
        read_repos = scopes.get(dest_owner, [])

    trusted_sha = git(trusted_config.root, "rev-parse", "HEAD") if (trusted_config.root / ".git").exists() else ""
    return {
        "package": key,
        "version": version,
        "sourceSha": source_sha,
        "trustedSha": trusted_sha,
        "sourceLine": line,
        "runner": runner,
        "owner": dest_owner,
        "repository": dest_repo,
        "readOwner": dest_owner,
        "readRepositories": ",".join(read_repos),
        "botLogin": trusted_config.publication.bot.login,
        "visibility": trusted_config.publication.visibility,
        "strategy": trusted_config.publication.strategy,
    }


def _handle_direct_takeover(
    trusted_config: WorkspaceConfig,
    key: str,
    version: str,
    source_sha: str,
    source_config: WorkspaceConfig,
    repo: Path,
    stage: Path,
    prepare,
    state: str | None,
    existing: bool,
    has_branch: bool,
    base: str,
    mirror_root: Path | None,
    src_pkg: PackageConfig,
) -> dict[str, Any]:
    if state == "readme-only":
        raise ValueError("A README-only publication repository uses mode=bootstrap, not takeover")
    if not existing:
        raise ValueError(f"Takeover requires existing baseline tag {version} in the publication repository")
    if state == "generated":
        try:
            verify_merged(repo, source_config, key, version, source_sha)
        except ValueError as error:
            raise ValueError("The publication repository is already taken over; use mode=normal") from error
        sha = git(repo, "rev-parse", "HEAD")
        return {
            "status": "published",
            "package": key,
            "version": version,
            "sourceCommit": source_sha,
            "publicationCommit": sha,
            "tag": version,
            "takeover": True,
            "reusedTakeover": True,
            "branch": base,
            "strategy": "direct-push",
            "transport": "local-git" if mirror_root is not None else "github",
        }
    if (repo / ".github/workflows").exists():
        return {
            "status": "awaiting_takeover",
            "package": key,
            "version": version,
            "sourceCommit": source_sha,
            "reason": WORKFLOWS_BLOCK_REASON,
        }
    if not has_branch:
        raise ValueError(
            f"Direct takeover requires existing destination branch {base} containing baseline tag {version}"
        )
    prepare(True)
    if git_probe(repo, "merge-base", "--is-ancestor", f"refs/tags/{version}", "HEAD").returncode != 0:
        raise ValueError(
            f"Baseline tag {version} is not an ancestor of destination branch {base}; "
            "reconcile branch history before direct takeover"
        )
    post_tag_changed = [
        p
        for p in git(repo, "diff", "--no-renames", "--name-only", "-z", f"refs/tags/{version}", "HEAD").split("\0")
        if p
    ]
    if post_tag_changed:
        non_code_pats = ("*.md", "LICENSE*", "CODEOWNERS", ".gitignore", "docs/*", ".github/*")
        disallowed = [
            p
            for p in post_tag_changed
            if p.startswith("Sources/") or not any(fnmatch(p, pat) for pat in non_code_pats)
        ]
        if disallowed:
            raise ValueError(
                f"Destination branch {base} contains unapproved changes after baseline tag {version}: "
                + ", ".join(sorted(disallowed)[:20])
            )
        takeover_check(repo, stage, src_pkg)
    _replace_working_tree(repo, stage)
    sha = commit_all(repo, trusted_config.render_text("takeoverCommit", version=version))
    git(repo, "push", "origin", f"HEAD:refs/heads/{base}")
    return {
        "status": "published",
        "package": key,
        "version": version,
        "sourceCommit": source_sha,
        "publicationCommit": sha,
        "tag": version,
        "takeover": True,
        "branch": base,
        "strategy": "direct-push",
        "transport": "local-git" if mirror_root is not None else "github",
    }


def publish_package(
    trusted_config: WorkspaceConfig,
    key: str,
    version: str,
    *,
    source_config: WorkspaceConfig | None = None,
    mirror_root: Path | None = None,
    mirror_map: dict[str, Path] | None = None,
    mode: str = "normal",
    strategy: str | None = None,
    interrupt: str | None = None,
    skip_xcodebuild: bool = False,
    forge: GitHubForge | None = None,
) -> dict[str, Any]:
    """Publish one version of `key` via `reviewed-pr` or `direct-push`, with idempotent resume."""
    src_cfg = source_config or trusted_config
    if mode not in MODES:
        raise ValueError(f"Unknown publication mode: {mode!r}")

    allowed_repo = trusted_config.allowlist.get(key)
    src_pkg = src_cfg.package(key)
    if not allowed_repo or src_pkg.repository != allowed_repo:
        raise ValueError(f"{key}: destination {src_pkg.repository!r} is outside the reviewed allowlist")

    effective_strategy = strategy or ("direct-push" if mirror_root is not None else trusted_config.publication.strategy)
    if effective_strategy == "reviewed-pr":
        trusted_config.require_bot_login()

    client = forge or GitHubForge()
    default_branch = trusted_config.repository.default_branch
    effective_mirrors: dict[str, Path] | None = dict(mirror_map) if mirror_map else None

    if mirror_root is not None:
        mirror_root = mirror_root.resolve()
        remote_path = mirror_root / f"{src_pkg.repo_name()}.git"
        if not remote_path.is_dir() or git(remote_path, "rev-parse", "--is-bare-repository") != "true":
            raise ValueError(f"Local bare publication repository is missing: {remote_path}")
        remote = str(remote_path)
        effective_mirrors = {
            trusted_config.trusted_write_url(k): mirror_root / f"{r.split('/', 1)[-1]}.git"
            for k, r in trusted_config.allowlist.items()
            if (mirror_root / f"{r.split('/', 1)[-1]}.git").is_dir()
        }
    else:
        if os.environ.get("ENABLE_REMOTE_PUBLICATION") != "true":
            raise ValueError("Remote publication is disabled (set ENABLE_REMOTE_PUBLICATION=true to publish)")
        canonical_remote = trusted_config.trusted_write_url(key)
        if src_pkg.url_override and src_pkg.url_override != canonical_remote:
            raise ValueError(
                f"{key}: package url override {src_pkg.url_override!r} differs from allowlisted remote {canonical_remote!r}"
            )
        remote = (
            str(effective_mirrors[canonical_remote])
            if effective_mirrors and canonical_remote in effective_mirrors
            else canonical_remote
        )
        expected_vis = trusted_config.publication.visibility.upper()
        full_repo = trusted_config.full_repository(key)
        details = client.repo_view(full_repo)
        if (
            details.get("nameWithOwner") != full_repo
            or str(details.get("visibility", "")).upper() != expected_vis
            or details.get("isArchived") is not False
        ):
            raise ValueError(
                f"Publication repository identity, visibility (expected {expected_vis}), or archive state differs: {details}"
            )

    lock_path = (mirror_root / f"{src_pkg.repo_name()}.lock") if mirror_root is not None else None
    with file_lock(lock_path), tempfile.TemporaryDirectory(prefix=f"spmcast-pub-{key}-") as temp_str:
        temp = Path(temp_str)
        stage, repo = temp / "export", temp / "publication"
        source_sha = git(src_cfg.root, "rev-parse", "HEAD")
        base = (
            default_branch
            if mirror_root is not None and effective_strategy == "direct-push"
            else public_base(
                trusted_config,
                source_line(trusted_config, key, source_sha, version, git_root=src_cfg.root),
                version,
            )
        )
        if base != default_branch and mode != "normal":
            raise ValueError("A maintenance line publishes in mode=normal only")

        def prepare(full: bool) -> dict[str, Any]:
            if stage.exists():
                shutil.rmtree(stage)
            expected = export_package(src_cfg, key, version, stage)
            if full:
                if mode == "takeover":
                    baseline = temp / "baseline"
                    git(repo, "worktree", "add", "--detach", baseline, f"refs/tags/{version}")
                    takeover_check(baseline, stage, src_pkg)
                else:
                    validate_exported_stage(
                        trusted_config,
                        stage,
                        temp / "validation",
                        src_pkg,
                        mirror_map=effective_mirrors,
                        skip_xcodebuild=skip_xcodebuild,
                        dependency_config=src_cfg,
                    )
            return expected

        run(["git", "clone", "--no-checkout", remote, repo])
        if effective_strategy == "direct-push":
            ensure_git_identity(repo)
        existing = tag_exists(repo, version)
        pub_ref = f"refs/remotes/origin/{base}"
        has_branch = pub_ref in git(repo, "for-each-ref", "--format=%(refname)", pub_ref).splitlines()
        start = maintenance_base_start(repo, version) if not (has_branch or existing) and base != default_branch else None
        state: str | None = None
        if has_branch or start:
            git(repo, "checkout", "-B", base, start or pub_ref)
            state = repo_layout(repo)
            if state == "generated":
                verify_tree(repo)

        # Layout & takeover routing BEFORE existing-tag recovery so legacy tags can be taken over cleanly.
        if effective_strategy == "reviewed-pr":
            if not (has_branch or start):
                raise ValueError(f"Reviewed publication requires a seeded {base} branch")
            if base != default_branch and state != "generated":
                raise ValueError(f"Maintenance base {base} has no provenance")
            if state == "foreign" and mode != "takeover":
                if mode == "bootstrap":
                    raise ValueError("Bootstrap needs a README-only or empty publication repository")
                return {
                    "status": "awaiting_takeover",
                    "package": key,
                    "version": version,
                    "sourceCommit": source_sha,
                    "reason": "The publication repository is not taken over yet; run with --mode takeover",
                }
            if mode == "takeover":
                return _handle_reviewed_takeover(
                    trusted_config, client, key, version, source_sha, src_cfg, repo, stage, prepare, state, existing, src_pkg
                )
        elif mode == "takeover":
            return _handle_direct_takeover(
                trusted_config,
                key,
                version,
                source_sha,
                src_cfg,
                repo,
                stage,
                prepare,
                state,
                existing,
                has_branch,
                base,
                mirror_root,
                src_pkg,
            )

        if existing:
            git(repo, "checkout", "--detach", f"refs/tags/{version}")
            try:
                expected = verify_merged(repo, src_cfg, key, version, source_sha)
            except ValueError as error:
                raise ValueError("Existing tag conflicts with source, version, or file hashes") from error
            sha = git(repo, "rev-parse", "HEAD")
            if effective_strategy == "reviewed-pr":
                git(repo, "merge-base", "--is-ancestor", sha, exact_ref(repo, f"refs/remotes/origin/{base}"))
        elif effective_strategy == "reviewed-pr":
            missing_dep = _check_external_dependencies_ready(
                trusted_config, src_pkg, mirror_map=effective_mirrors, dependency_config=src_cfg
            )
            if missing_dep is not None:
                return {
                    "status": "awaiting_dependency",
                    "package": key,
                    "version": version,
                    "sourceCommit": source_sha,
                    **missing_dep,
                }
            if start:
                git(repo, "push", "origin", f"{start}:refs/heads/{base}")
                git(repo, "fetch", "--no-tags", "origin", f"+refs/heads/{base}:{pub_ref}")
            kind = "bootstrap" if state == "readme-only" else "normal"
            try:
                sha, pr = _reviewed_commit(
                    trusted_config, client, key, version, source_sha, src_cfg, repo, stage, prepare, kind, src_pkg, base
                )
            except AbandonedError:
                return {"status": "abandoned", "package": key, "version": version, "sourceCommit": source_sha}
            if sha is None:
                return {
                    "status": "awaiting_review",
                    "package": key,
                    "version": version,
                    "sourceCommit": source_sha,
                    "pullRequest": pr["html_url"],
                    "pullRequestNumber": pr["number"],
                    "branch": pr["head"]["ref"],
                    "mode": kind,
                    "base": base,
                }
            expected = load_json(repo / ".publication.json")
            if interrupt == "after-commit":
                raise InterruptedError("Injected interruption after verified PR merge")
            git(repo, "tag", version, sha)
            git(repo, "push", "origin", f"refs/tags/{version}")
        else:
            # Direct-push publication (works for both local mirror_root and direct-push GitHub remotes).
            missing_dep = _check_external_dependencies_ready(
                trusted_config, src_pkg, mirror_map=effective_mirrors, dependency_config=src_cfg
            )
            if missing_dep is not None:
                return {
                    "status": "awaiting_dependency",
                    "package": key,
                    "version": version,
                    "sourceCommit": source_sha,
                    **missing_dep,
                }
            if state == "foreign" and mode != "takeover":
                return {
                    "status": "awaiting_takeover",
                    "package": key,
                    "version": version,
                    "sourceCommit": source_sha,
                    "reason": "Publication repository has foreign content; run with --mode takeover",
                }
            expected = prepare(True)
            if has_branch and (repo / ".publication.json").exists() and load_json(repo / ".publication.json") == expected:
                sha = git(repo, "rev-parse", "HEAD")
            else:
                if has_branch and (repo / ".publication.json").exists():
                    previous = load_json(repo / ".publication.json")
                    if semver_tuple(previous["version"]) >= semver_tuple(version):
                        raise ValueError("New publication version must strictly increase")
                if not has_branch and not start:
                    git(repo, "symbolic-ref", "HEAD", f"refs/heads/{base}")
                _replace_working_tree(repo, stage)
                commit_msg = trusted_config.render_text(
                    "takeoverCommit" if mode == "takeover" else "commit", version=version
                )
                sha = commit_all(repo, commit_msg)
                git(repo, "push", "origin", f"HEAD:refs/heads/{base}")
            if interrupt == "after-commit":
                raise InterruptedError("Injected interruption after direct push")
            git(repo, "tag", version, sha)
            git(repo, "push", "origin", f"refs/tags/{version}")

        served = run(["git", "ls-remote", remote, f"refs/tags/{version}"])
        if not served or served.split()[0] != sha:
            raise ValueError("Served publication tag differs from validated commit")
        if interrupt == "after-tag":
            raise InterruptedError("Injected interruption after tag push")

        latest = base == default_branch or not any(semver_tuple(t) > semver_tuple(version) for t in semver_tags(repo))

        def make_notes() -> str:
            try:
                changelog = git(repo, "show", f"{sha}:CHANGELOG.md")
            except RuntimeError:
                changelog = ""
            prev = previous_semver_tag(semver_tags(repo), version)
            return render_release_body(
                trusted_config,
                src_pkg,
                version,
                changelog,
                expected,
                previous=prev,
                online=mirror_root is None,
                forge=client,
            )

        release_url = _ensure_release(
            trusted_config, client, key, version, sha, mirror_root, make_notes, latest=latest
        )
        return {
            "status": "published",
            "package": key,
            "version": version,
            "sourceCommit": expected["sourceCommit"],
            "publicationCommit": sha,
            "tag": version,
            "release": release_url,
            "reusedTag": existing,
            "branch": base,
            "strategy": effective_strategy,
            "transport": "local-git" if mirror_root is not None else "github",
        }


def _handle_reviewed_takeover(
    config: WorkspaceConfig,
    forge: GitHubForge,
    key: str,
    version: str,
    source_sha: str,
    source_config: WorkspaceConfig,
    repo: Path,
    stage: Path,
    prepare,
    state: str | None,
    existing: bool,
    pkg: PackageConfig,
) -> dict[str, Any]:
    if state == "readme-only":
        raise ValueError("A README-only publication repository uses mode=bootstrap, not takeover")
    if state == "generated":
        pr = find_live_pr(config, forge, key, version, "takeover")
        if not (pr and pr["merged"]):
            raise ValueError("The publication repository is already taken over; use mode=normal")
    elif (repo / ".github/workflows").exists():
        return {
            "status": "awaiting_takeover",
            "package": key,
            "version": version,
            "sourceCommit": source_sha,
            "reason": WORKFLOWS_BLOCK_REASON,
        }
    if not existing:
        raise ValueError(f"Takeover requires existing baseline tag {version} in the publication repository")
    sha, pr = _reviewed_commit(
        config, forge, key, version, source_sha, source_config, repo, stage, prepare, "takeover", pkg, config.repository.default_branch
    )
    if sha is None:
        return {
            "status": "awaiting_review",
            "package": key,
            "version": version,
            "sourceCommit": source_sha,
            "pullRequest": pr["html_url"],
            "pullRequestNumber": pr["number"],
            "branch": pr["head"]["ref"],
            "mode": "takeover",
        }
    return {
        "status": "published",
        "package": key,
        "version": version,
        "sourceCommit": source_sha,
        "publicationCommit": sha,
        "tag": version,
        "takeover": True,
        "pullRequest": pr["html_url"],
        "branch": config.repository.default_branch,
        "transport": "github",
    }
