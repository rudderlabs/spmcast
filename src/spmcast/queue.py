"""Durable publication completion queue (DAG-ordered) and batch publication status reporting."""
from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any

from .config import WorkspaceConfig
from .forge import GitHubForge
from .git_utils import SEMVER_RE, SHA40_RE, git, isolated_env, load_json, run, semver_tuple
from .maintenance import public_base, source_line
from .publish import abandon_state, find_live_pr, find_prs, is_pr_discarded, verify_tree

FAILURES = (ValueError, RuntimeError, OSError, KeyError)
WAITING_STATES = ("awaiting_review", "awaiting_dependency", "awaiting_takeover")


def release_state(
    config: WorkspaceConfig,
    forge: GitHubForge,
    repo: Path,
    key: str,
    version: str,
    sha: str,
    public_releases: list[dict[str, Any]],
    base: str | None = None,
) -> str | None:
    """Return None when complete, or the pending/waiting state string."""
    if git(repo, "for-each-ref", "--format=%(refname)", f"refs/tags/{version}"):
        git(repo, "checkout", "--detach", f"refs/tags/{version}")
        provenance = verify_tree(repo)
        if provenance["sourceCommit"] != sha or provenance["package"] != key or provenance["version"] != version:
            raise ValueError("Published tag conflicts with source release intent")
        if base:
            git(repo, "merge-base", "--is-ancestor", git(repo, "rev-parse", "HEAD"), f"origin/{base}")
        matches = [r for r in public_releases if r["tag_name"] == version]
        if matches:
            if len(matches) != 1 or matches[0].get("draft"):
                raise ValueError("Existing public Release metadata conflicts")
            return None
        return "pending"

    if base is None:
        return "pending"

    if config.publication.strategy == "direct-push":
        return "pending"

    pr = find_live_pr(config, forge, key, version)
    if pr and pr["state"] == "open":
        return "awaiting_review"
    if not pr and any(
        sha in (p.get("body") or "") for p in find_prs(config, forge, key, version) if is_pr_discarded(config, forge, p)
    ):
        return "abandoned"
    return abandon_state(config, forge, key, version, pr, base) or "pending"


def _discover_source_intents(config: WorkspaceConfig, forge: GitHubForge) -> dict[str, list[tuple[str, str]]]:
    """Return `{package_key: [(tag_name, version), ...]}` from GitHub Releases or local tags."""
    intents: dict[str, list[tuple[str, str]]] = {k: [] for k in config.packages}
    if config.publication.release_provider == "release-please":
        releases = forge.list_releases(config.repository.full_name)
        for key, pkg in config.packages.items():
            prefix = f"{pkg.component}-"
            for rel in releases:
                tag = rel["tag_name"]
                if rel.get("draft") or rel.get("prerelease") or not tag.startswith(prefix):
                    continue
                intents[key].append((tag, tag.removeprefix(prefix)))
    else:
        tags = git(config.root, "tag", "--list").splitlines()
        for key, pkg in config.packages.items():
            prefix = f"{pkg.component}-"
            for tag in tags:
                if tag.startswith(prefix):
                    intents[key].append((tag, tag.removeprefix(prefix)))
    return intents


def discover_queue(
    config: WorkspaceConfig,
    *,
    forge: GitHubForge | None = None,
    mirror_map: dict[str, Path] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Compute pending publications in topological DAG order; broken items are reported and skipped."""
    if config.publication.strategy == "reviewed-pr":
        config.require_bot_login()
    client = forge or GitHubForge()
    raw_intents = _discover_source_intents(config, client)
    pending: list[dict[str, str]] = []
    skipped: list[dict[str, Any]] = []
    authenticated = config.publication.visibility == "private"

    for key in config.topological_order():
        pkg = config.package(key)
        pkg_intents: list[dict[str, str]] = []
        bases: dict[str, str | None] = {}
        lineless: dict[str, str] = {}

        for tag, version in raw_intents.get(key, []):
            try:
                if not SEMVER_RE.fullmatch(version):
                    raise ValueError(f"Malformed component release tag: {tag}")
                sha = git(config.root, "rev-parse", f"refs/tags/{tag}^{{commit}}")
                try:
                    bases[version] = public_base(config, source_line(config, key, sha, version), version)
                except ValueError as error:
                    bases[version], lineless[version] = None, str(error)
                pkg_intents.append({"package": key, "version": version, "source_sha": sha})
            except FAILURES as error:
                skipped.append({"package": key, "version": version, "status": "incomplete", "error": str(error)})

        if not pkg_intents:
            continue

        with tempfile.TemporaryDirectory(prefix=f"spmcast-queue-{key}-") as temp_dir:
            repo = Path(temp_dir) / "publication"
            try:
                canonical = config.trusted_write_url(key)
                remote = str(mirror_map[canonical]) if mirror_map and canonical in mirror_map else canonical
                clone_env = (
                    None
                    if mirror_map
                    else isolated_env(
                        authenticated=authenticated,
                        allowed_hosts=(config.repository.host,),
                        allowed_repos=(config.full_repository(key),),
                    )
                )
                run(["git", "clone", "--no-checkout", remote, repo], env=clone_env)
                public_releases = client.list_releases(config.full_repository(key))
            except FAILURES as error:
                skipped += [{**item, "status": "incomplete", "error": str(error)} for item in pkg_intents]
                continue

            for intent in sorted(pkg_intents, key=lambda item: semver_tuple(item["version"])):
                try:
                    status = release_state(
                        config,
                        client,
                        repo,
                        key,
                        intent["version"],
                        intent["source_sha"],
                        public_releases,
                        bases[intent["version"]],
                    )
                except FAILURES as error:
                    skipped.append({**intent, "status": "incomplete", "error": str(error)})
                    continue
                if status and intent["version"] in lineless:
                    skipped.append({**intent, "status": "incomplete", "error": lineless[intent["version"]]})
                elif status == "pending":
                    pending.append(intent)
                elif status:
                    skipped.append({**intent, "status": status})

    return pending, skipped


def summarize_batch_status(plan: list[dict[str, Any]], jobs: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    """Summarize per-package publication outcomes from collected CI job artifacts."""
    packages: list[dict[str, Any]] = []
    for item in plan:
        key_tuple = (item["package"], item["version"])
        job = jobs.get(key_tuple, {})
        outputs = job.get("outputs", {})
        expected = {"package": item["package"], "version": item.get("version"), "sourceCommit": item.get("sha")}
        verified = (
            job.get("result") == "success"
            and outputs.get("status") == "published"
            and all(outputs.get(field) == value and value for field, value in expected.items())
            and outputs.get("tag") == expected["version"]
            and bool(SHA40_RE.fullmatch(outputs.get("publicationCommit", "")))
        )
        waiting = (
            job.get("result") == "success"
            and outputs.get("status") in WAITING_STATES
            and all(outputs.get(field) == value and value for field, value in expected.items())
        )
        state = "published" if verified else outputs["status"] if waiting else "incomplete"
        packages.append(
            {
                **expected,
                "status": state,
                "jobResult": job.get("result", "missing"),
                "pullRequest": outputs.get("pullRequest") if waiting else None,
                "publicationCommit": outputs.get("publicationCommit") if verified else None,
            }
        )
    overall = (
        "no_release"
        if not packages
        else "incomplete"
        if any(p["status"] == "incomplete" for p in packages)
        else "published"
        if all(p["status"] == "published" for p in packages)
        else "awaiting_publication"
    )
    return {
        "status": overall,
        "packages": packages,
        "note": "Incomplete jobs may already have served a tag; inspect refs before retrying.",
    }


def collect_batch_artifacts(plan: list[dict[str, Any]], download_fn) -> dict[tuple[str, str], dict[str, Any]]:
    jobs: dict[tuple[str, str], dict[str, Any]] = {}
    for item in plan:
        folder = download_fn(f"publication-{item['package']}-{item['version']}")
        if folder is None:
            continue
        job_file, res_file = folder / "publication-job.json", folder / "publication-result.json"
        jobs[(item["package"], item["version"])] = {
            "result": load_json(job_file)["result"] if job_file.exists() else "missing",
            "outputs": load_json(res_file) if res_file.exists() else {},
        }
    return jobs
