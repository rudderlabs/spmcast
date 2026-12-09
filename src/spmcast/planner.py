"""Affected-package discovery, CI planning, and DAG wave release planning."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ConfigError, WorkspaceConfig
from .git_utils import SEMVER_RE, SHA40_RE, git
from .policy import compute_package_requirements, vendored_target_paths
from .swiftpm import dump_package

BUILD_PATTERNS = ("Package.swift", "Package.resolved", ".swiftlint.yml", ".github/workflows/ci.yml")
EXPORT_PATTERNS = ("LICENSE", "release/templates/", "release/texts.json")
POLICY_PATTERNS = (
    "spmcast.json",
    "release/",
    ".github/",
    "Makefile",
    "Package.swift",
    "Package.resolved",
    ".release-please-manifest.json",
    "release-please-config.json",
)
POLICY_FILENAMES = ("dependency-requirements.json", "shared-source.json")


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(path == pat or (pat.endswith("/") and path.startswith(pat)) for pat in patterns)


def base_commit(config: WorkspaceConfig, base_ref: str) -> str:
    return git(config.root, "merge-base", base_ref, "HEAD")


def changed_paths(config: WorkspaceConfig, base_ref: str) -> list[str]:
    merge_base = base_commit(config, base_ref)
    output = git(config.root, "diff", "--name-only", merge_base, "HEAD")
    return [line for line in output.splitlines() if line]


def affected_packages(
    config: WorkspaceConfig,
    paths: list[str],
    base_ref: str = "HEAD",
) -> list[str]:
    """Identify packages directly affected by `paths` (own paths, vendored sources, or dependency changes)."""
    config_rel = config.config_path.relative_to(config.root).as_posix()
    dependency_changes: set[str] = set()
    dump_data: dict[str, Any] | None = None

    if {"Package.swift", config_rel}.intersection(paths):
        dump_data = dump_package(config.root)
        expected = compute_package_requirements(config, dump_data)
        for key, pkg in config.packages.items():
            marker = f"{pkg.path}/dependency-requirements.json"
            try:
                before = json.loads(git(config.root, "show", f"{base_ref}:{marker}"))
            except RuntimeError:
                dependency_changes.add(key)
                continue
            if before != expected[key]:
                dependency_changes.add(key)

    vendored_dirs = vendored_target_paths(config, dump_data=dump_data)
    result: list[str] = []
    for key, pkg in config.packages.items():
        prefixes = tuple(d.rstrip("/") + "/" for d in [pkg.path, *vendored_dirs.get(key, [])])
        if any(path.startswith(prefixes) for path in paths) or key in dependency_changes:
            result.append(key)
    return result


def changed_config_entries(config: WorkspaceConfig, base_ref: str) -> set[str] | None:
    """Return package keys whose entry in spmcast.json changed, or None if global config changed."""
    config_rel = config.config_path.relative_to(config.root).as_posix()
    try:
        before = json.loads(git(config.root, "show", f"{base_ref}:{config_rel}"))
        old_pkgs = before.pop("packages")
    except (RuntimeError, ValueError, KeyError, AttributeError):
        return None
    after = json.loads(git(config.root, "show", f"HEAD:{config_rel}"))
    new_pkgs = after.pop("packages")
    if before != after:
        return None
    return {k for k in old_pkgs.keys() | new_pkgs.keys() if old_pkgs.get(k) != new_pkgs.get(k)}


def compute_ci_plan(
    config: WorkspaceConfig,
    paths: list[str] | None,
    *,
    base_ref: str = "HEAD",
    with_dependents: bool = True,
    full_test_matrix: bool = False,
    trusted_config: WorkspaceConfig | None = None,
    policy_runner: str | None = None,
) -> dict[str, Any]:
    """Compute CI matrices (`test`, `export`, `policy`, `runners`, `policy_runner`) for a PR or push."""
    every = list(config.packages)
    runner_policy = trusted_config or config
    validated_policy_runner = runner_policy.validate_runner(
        policy_runner or runner_policy.ci.default_runner, context="policy"
    )
    runners = {
        key: runner_policy.validate_runner(config.package(key).runner or runner_policy.ci.default_runner, context=key)
        for key in every
    }
    read_scopes: dict[str, dict[str, str]] = {}
    for key in every:
        if key in runner_policy.allowlist:
            try:
                scopes = runner_policy.upstream_read_scopes(key, dependency_config=config)
            except ConfigError:
                scopes = {}
        else:
            scopes = {}
        if len(scopes) == 1:
            scope_owner, scope_repos = next(iter(scopes.items()))
            read_scopes[key] = {"owner": scope_owner, "repositories": ",".join(scope_repos)}
        else:
            read_scopes[key] = {"owner": "", "repositories": ""}
    trusted_sha = (
        git(runner_policy.root, "rev-parse", "HEAD") if (runner_policy.root / ".git").exists() else ""
    )
    meta = {
        "runners": runners,
        "policy_runner": validated_policy_runner,
        "visibility": runner_policy.publication.visibility,
        "trusted_sha": trusted_sha,
        "read_scopes": read_scopes,
    }
    if paths is None:
        return {"test": every, "export": every, "policy": True, **meta}

    config_rel = config.config_path.relative_to(config.root).as_posix()
    shared_patterns = tuple(d.rstrip("/") + "/" for d in config.ci.shared_directories)
    allowlist_patterns = (config.publication.allowlist_file,) if config.publication.allowlist_file else ()
    extra_export: list[str] = []
    if config.publication.templates_dir:
        extra_export.append(config.publication.templates_dir.rstrip("/") + "/")
    if config.publication.texts_file:
        extra_export.append(config.publication.texts_file)
    export_patterns = EXPORT_PATTERNS + tuple(extra_export)
    policy_patterns = POLICY_PATTERNS + shared_patterns + (config_rel,) + tuple(extra_export)
    build_patterns = BUILD_PATTERNS + allowlist_patterns

    policy_needed = any(_matches(p, policy_patterns) or p.rsplit("/", 1)[-1] in POLICY_FILENAMES for p in paths)
    entries = changed_config_entries(config, base_ref) if config_rel in paths else set()

    if entries is None or any(_matches(p, build_patterns) for p in paths):
        return {"test": every, "export": every, "policy": policy_needed, **meta}

    # Package-owned README.md / CHANGELOG.md are exported artifacts: changing/deleting them requires export-check.
    package_export_docs: set[str] = set()
    for key, pkg in config.packages.items():
        for doc_name in ("README.md", "CHANGELOG.md"):
            if f"{pkg.path}/{doc_name}" in paths:
                package_export_docs.add(key)

    code_paths = [
        p
        for p in paths
        if p != config_rel
        and not _matches(p, export_patterns)
        and not p.endswith(".md")
        and not p.startswith("docs/")
    ]
    direct = list(affected_packages(config, code_paths, base_ref=base_ref)) if code_paths else []
    for key in every:
        if key in entries and key not in direct:
            direct.append(key)

    test_keys = config.transitive_dependents(direct) if with_dependents else direct
    if full_test_matrix and test_keys:
        test_keys = every
    export_set = set(every) if any(_matches(p, export_patterns) for p in paths) else set(direct) | package_export_docs
    return {
        "test": [k for k in every if k in test_keys],
        "export": [k for k in every if k in export_set],
        "policy": policy_needed,
        **meta,
    }


def push_ci_plan(
    config: WorkspaceConfig,
    before_sha: str,
    *,
    full_test_matrix: bool = False,
    trusted_config: WorkspaceConfig | None = None,
    policy_runner: str | None = None,
) -> dict[str, Any]:
    if not before_sha or before_sha == "0" * 40:
        return compute_ci_plan(
            config,
            None,
            full_test_matrix=full_test_matrix,
            trusted_config=trusted_config,
            policy_runner=policy_runner,
        )
    try:
        merge_base = base_commit(config, before_sha)
    except RuntimeError:
        return compute_ci_plan(
            config,
            None,
            full_test_matrix=full_test_matrix,
            trusted_config=trusted_config,
            policy_runner=policy_runner,
        )
    return compute_ci_plan(
        config,
        changed_paths(config, merge_base),
        base_ref=merge_base,
        full_test_matrix=full_test_matrix,
        trusted_config=trusted_config,
        policy_runner=policy_runner,
    )


def plan_from_release_please_outputs(
    config: WorkspaceConfig,
    outputs: dict[str, Any],
    *,
    trusted_config: WorkspaceConfig | None = None,
) -> dict[str, Any]:
    """Build topologically ordered release plan and parallel waves from Release Please step outputs."""
    by_path = {pkg.path: key for key, pkg in config.packages.items()}
    released: dict[str, dict[str, str]] = {}
    unmapped: set[str] = set()

    def _record(pkg_path: str, version_key: str, sha_key: str) -> None:
        key = by_path.get(pkg_path)
        if key is None:
            unmapped.add(pkg_path)
            return
        if trusted_config is not None and key not in trusted_config.allowlist:
            raise ValueError(f"Released package {key!r} ({pkg_path}) is outside the trusted allowlist")
        version = str(outputs.get(version_key, ""))
        sha = str(outputs.get(sha_key, ""))
        if not SEMVER_RE.fullmatch(version) or not SHA40_RE.fullmatch(sha):
            raise ValueError(f"Invalid Release Please output for {key}: version={version!r}, sha={sha!r}")
        released[key] = {"package": key, "version": version, "sha": sha}

    # Prefixed path outputs (`<path>--release_created`).
    for out_key, out_val in sorted(outputs.items()):
        if not out_key.endswith("--release_created") or str(out_val).lower() != "true":
            continue
        pkg_path = out_key.removesuffix("--release_created")
        _record(pkg_path, f"{pkg_path}--version", f"{pkg_path}--sha")

    # Release Please v4 root-component output (`release_created` without prefix maps to `.`).
    if str(outputs.get("release_created", "")).lower() == "true":
        _record(".", "version", "sha")

    # Cross-check `paths_released` (JSON list emitted by Release Please v4) so no released path can disappear.
    raw_paths_released = outputs.get("paths_released")
    if raw_paths_released not in (None, "", []):
        try:
            parsed_paths = (
                json.loads(raw_paths_released) if isinstance(raw_paths_released, str) else raw_paths_released
            )
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid Release Please paths_released JSON: {raw_paths_released!r}") from error
        if not isinstance(parsed_paths, list) or not all(isinstance(p, str) for p in parsed_paths):
            raise ValueError(f"Invalid Release Please paths_released value: {raw_paths_released!r}")
        for rel_path in parsed_paths:
            key = by_path.get(rel_path)
            if key is None:
                unmapped.add(rel_path)
            elif key not in released:
                raise ValueError(
                    f"Release Please reported paths_released entry {rel_path!r} ({key}) without release outputs"
                )

    if unmapped:
        raise ValueError(
            "Release Please created release(s) for unmapped package path(s): " + ", ".join(sorted(unmapped))
        )

    ordered_keys = config.topological_order(list(released))
    waves_keys = config.release_waves(list(released))
    plan = [released[k] for k in ordered_keys]
    waves = [[released[k] for k in wave] for wave in waves_keys]
    return {"plan": plan, "waves": waves}
