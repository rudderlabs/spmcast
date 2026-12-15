"""Unified configuration schema, validation, allowlist handling, and package DAG helpers."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from .git_utils import SEMVER_RE, assert_confined_path, load_json, write_json

DEFAULT_CONFIG_FILENAME = "spmcast.json"
KEY_RE = re.compile(r"[a-z][a-z0-9-]*\Z")
REPO_RE = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)?[A-Za-z0-9][A-Za-z0-9._-]*\Z")
XCODE_RE = re.compile(r"[1-9][0-9]*(?:\.[0-9]+){0,2}\Z")

STRATEGIES = ("reviewed-pr", "direct-push")
VISIBILITIES = ("public", "private")
RELEASE_PROVIDERS = ("release-please", "manual")
TEST_MODES = ("auto", "swift-test", "xcodebuild-ios")
POLICY_MODES = ("external", "vendor", "reject")
REQUIREMENT_KINDS = ("exact", "upToNextMajor", "upToNextMinor", "range")

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
# Source installs ship a fixed baseline. Release builds pin their own approved commit.
DEFAULT_WORKFLOW_SHA = (ASSETS_DIR / "workflow-sha.txt").read_text(encoding="ascii").strip()


class ConfigError(ValueError):
    """Raised when `spmcast.json` or its allowlist is invalid."""


def _next_major(version: str) -> str:
    major = int(version.split(".")[0])
    return f"{major + 1}.0.0"


def _next_minor(version: str) -> str:
    major, minor = map(int, version.split(".")[:2])
    return f"{major}.{minor + 1}.0"


def normalize_requirement(value: dict[str, Any] | None, minimum_version: str | None = None) -> dict[str, Any]:
    if value is not None:
        kind = value.get("kind")
        lower = value.get("lower")
        upper = value.get("upper")
        if kind not in REQUIREMENT_KINDS or not isinstance(lower, str) or not SEMVER_RE.fullmatch(lower):
            raise ConfigError(f"Invalid dependency requirement: {value!r}")
        if kind == "exact":
            return {"kind": "exact", "lower": lower, "upper": None}
        if kind == "upToNextMajor":
            return {"kind": "upToNextMajor", "lower": lower, "upper": upper or _next_major(lower)}
        if kind == "upToNextMinor":
            return {"kind": "upToNextMinor", "lower": lower, "upper": upper or _next_minor(lower)}
        if not isinstance(upper, str) or not SEMVER_RE.fullmatch(upper):
            raise ConfigError(f"Range requirement needs valid SemVer upper bound: {value!r}")
        return {"kind": "range", "lower": lower, "upper": upper}
    if minimum_version is not None:
        if not isinstance(minimum_version, str) or not SEMVER_RE.fullmatch(minimum_version):
            raise ConfigError(f"minimumVersion must be X.Y.Z, got {minimum_version!r}")
        return {"kind": "upToNextMajor", "lower": minimum_version, "upper": _next_major(minimum_version)}
    raise ConfigError("External policy requires either `requirement` or `minimumVersion`")


@dataclass(frozen=True)
class RepositoryConfig:
    host: str
    owner: str
    name: str
    default_branch: str = "main"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def clone_url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.name}.git"


@dataclass(frozen=True)
class BotConfig:
    login: str = ""
    email_pattern: str = ""

    def matches_email(self, email: str) -> bool:
        if self.email_pattern:
            return bool(re.fullmatch(self.email_pattern, email))
        if self.login:
            pattern = r"[1-9][0-9]*\+" + re.escape(self.login) + r"@users\.noreply\.github\.com\Z"
            return bool(re.fullmatch(pattern, email))
        return bool(email)


@dataclass(frozen=True)
class PublicationConfig:
    strategy: str = "reviewed-pr"
    visibility: str = "public"
    bot: BotConfig = field(default_factory=BotConfig)
    allowlist_file: str | None = "release/allowlist.json"
    texts_file: str | None = "release/texts.json"
    templates_dir: str | None = "release/templates"
    release_provider: str = "release-please"
    environment: str = "spm-release"
    codeowners_team: str = "maintainers"
    require_pinned_actions: bool = False
    include_codeowners: bool = True
    include_contributing: bool = True
    include_readme_block: bool = True


@dataclass(frozen=True)
class CIConfig:
    default_runner: str = "macos-15"
    allowed_runners: tuple[str, ...] = ("macos-15", "macos-26", "ubuntu-latest")
    default_xcode: str | None = None
    test_mode: str = "auto"
    shared_directories: tuple[str, ...] = ("Shared",)
    checked_consumer_platforms: tuple[str, ...] = ("iOS", "macOS")
    coverage_dir: str = ".build/coverage"
    developer_dir_template: str = "/Applications/Xcode_{}.app/Contents/Developer"
    workflow_repo: str = ""
    workflow_ref: str = DEFAULT_WORKFLOW_SHA


@dataclass(frozen=True)
class ProductSpec:
    name: str
    targets: tuple[str, ...]
    library_type: str | None = None  # None | "static" | "dynamic"


@dataclass(frozen=True)
class PolicySpec:
    target: str
    mode: str
    package: str | None = None
    product: str | None = None
    requirement: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"mode": self.mode}
        if self.package is not None:
            data["package"] = self.package
        if self.product is not None and self.product != self.target:
            data["product"] = self.product
        if self.requirement is not None:
            data["requirement"] = self.requirement
        return data


@dataclass(frozen=True)
class VersionCheckSpec:
    version_file: str | None = "version.txt"
    swift_version_file: str | None = None
    swift_version_pattern: str = 'current = "{version}"'
    check_release_please_manifest: bool | None = None


@dataclass(frozen=True)
class PackageConfig:
    key: str
    path: str
    repository: str
    component: str
    title: str
    tools_version: str
    platforms: tuple[str, ...]
    products: tuple[ProductSpec, ...]
    targets: tuple[str, ...]
    policies: dict[str, PolicySpec]
    resources: dict[str, tuple[str, ...]]
    vendors: tuple[dict[str, Any], ...]
    vendor_products: tuple[str, ...]
    version_check: VersionCheckSpec
    url_override: str | None = None
    runner: str | None = None
    xcode: str | None = None
    test_mode: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def primary_target(self) -> str:
        return self.targets[0]

    def full_repository(self, default_owner: str) -> str:
        return self.repository if "/" in self.repository else f"{default_owner}/{self.repository}"

    def repo_name(self) -> str:
        return self.repository.split("/", 1)[-1]

    def repo_owner(self, default_owner: str) -> str:
        return self.repository.split("/", 1)[0] if "/" in self.repository else default_owner

    def clone_url(self, host: str, default_owner: str) -> str:
        if self.url_override:
            return self.url_override
        return f"https://{host}/{self.full_repository(default_owner)}.git"

    def package_identity(self, host: str, default_owner: str) -> str:
        raw_url = self.clone_url(host, default_owner)
        name = raw_url.rstrip("/").rsplit("/", 1)[-1].lower()
        return name[:-4] if name.endswith(".git") else name


@dataclass(frozen=True)
class WorkspaceConfig:
    root: Path
    config_path: Path
    schema_version: int
    repository: RepositoryConfig
    publication: PublicationConfig
    ci: CIConfig
    packages: dict[str, PackageConfig]
    allowlist: dict[str, str]
    raw: dict[str, Any]

    def package(self, key: str) -> PackageConfig:
        if key not in self.packages:
            known = ", ".join(self.packages) or "none"
            raise ConfigError(f"Unknown package: {key!r} (known: {known})")
        return self.packages[key]

    def package_url(self, key: str) -> str:
        """Consumer-facing SwiftPM package URL (may use per-package `url` override)."""
        if key in self.packages:
            return self.packages[key].clone_url(self.repository.host, self.repository.owner)
        if key in self.allowlist:
            repo = self.allowlist[key]
            full = repo if "/" in repo else f"{self.repository.owner}/{repo}"
            return f"https://{self.repository.host}/{full}.git"
        raise ConfigError(f"Package {key!r} is not in packages or allowlist")

    def trusted_write_url(self, key: str) -> str:
        """Canonical Git write URL derived strictly from the reviewed allowlist (never `url` override)."""
        if key not in self.allowlist:
            raise ConfigError(f"Package {key!r} is not in the reviewed allowlist")
        repo = self.allowlist[key]
        full = repo if "/" in repo else f"{self.repository.owner}/{repo}"
        return f"https://{self.repository.host}/{full}.git"

    def full_repository(self, key: str) -> str:
        if key in self.allowlist:
            repo = self.allowlist[key]
            return repo if "/" in repo else f"{self.repository.owner}/{repo}"
        if key in self.packages:
            return self.packages[key].full_repository(self.repository.owner)
        raise ConfigError(f"Package {key!r} is not allowlisted")

    def validate_runner(self, runner_name: str, context: str = "package") -> str:
        if self.ci.allowed_runners and runner_name not in self.ci.allowed_runners:
            raise ConfigError(
                f"{context}: runner {runner_name!r} not in allowedRunners ({', '.join(self.ci.allowed_runners)})"
            )
        return runner_name

    def runner_for(self, key: str, requested_runner: str | None = None) -> str:
        selected = requested_runner or self.package(key).runner or self.ci.default_runner
        return self.validate_runner(selected, context=key)

    def require_bot_login(self) -> str:
        login = self.publication.bot.login.strip()
        if not login:
            raise ConfigError(
                "publication.bot.login must be configured when using reviewed-pr publication"
            )
        return login

    def allowlisted_owner_repo(self, key: str) -> tuple[str, str]:
        """Resolve `(owner, repo_name)` strictly from the reviewed allowlist."""
        if key not in self.allowlist:
            raise ConfigError(f"Package {key!r} is not in the reviewed allowlist")
        repo = self.allowlist[key]
        if "/" in repo:
            owner, name = repo.split("/", 1)
            return owner, name
        return self.repository.owner, repo

    def upstream_read_scopes(
        self,
        key: str,
        *,
        dependency_config: WorkspaceConfig | None = None,
        enforce_trusted_graph: bool = True,
    ) -> dict[str, list[str]]:
        """Group allowlisted upstream repository names by owner for `key`.

        When `enforce_trusted_graph` is True (required for private read-token scoping), the closure is
        strictly bounded to `self`'s trusted dependency graph so a candidate checkout cannot expand access
        even to another globally allowlisted repository. When False (used for public repository identity
        checks on maintenance branches), every candidate dependency must still be allowlisted and untampered.
        """
        if key not in self.allowlist:
            raise ConfigError(f"Package {key!r} is not in the reviewed allowlist")
        # Compute closure strictly from `self` (the trusted default-branch configuration).
        trusted_visited: set[str] = set()
        stack = [key]
        while stack:
            current = stack.pop()
            if current in trusted_visited:
                continue
            trusted_visited.add(current)
            if current in self.packages:
                for dep in self.internal_dependencies(current):
                    if dep not in trusted_visited:
                        stack.append(dep)
        visited = set(trusted_visited)
        # Validate candidate `dependency_config` dependencies against allowlist (and trusted graph when enforced).
        if dependency_config is not None and dependency_config is not self:
            cand_visited: set[str] = set()
            cand_stack = [key]
            while cand_stack:
                current = cand_stack.pop()
                if current in cand_visited:
                    continue
                cand_visited.add(current)
                if current in dependency_config.packages:
                    for dep in dependency_config.internal_dependencies(current):
                        if dep not in self.allowlist:
                            raise ConfigError(
                                f"Upstream dependency {dep!r} for {key!r} is outside the reviewed allowlist"
                            )
                        if enforce_trusted_graph and dep not in trusted_visited:
                            raise ConfigError(
                                f"Candidate dependency {dep!r} for {key!r} exceeds trusted dependency graph "
                                f"({', '.join(sorted(trusted_visited))})"
                            )
                        if dep not in cand_visited:
                            cand_stack.append(dep)
            if not enforce_trusted_graph:
                visited |= cand_visited
        scopes: dict[str, set[str]] = {}
        for item in sorted(visited):
            if item not in self.allowlist:
                raise ConfigError(f"Upstream dependency {item!r} for {key!r} is outside the reviewed allowlist")
            if dependency_config is not None and item in dependency_config.packages:
                dep_pkg = dependency_config.packages[item]
                if dep_pkg.repository != self.allowlist[item]:
                    raise ConfigError(
                        f"Upstream dependency {item!r} repository {dep_pkg.repository!r} "
                        f"differs from allowlist entry {self.allowlist[item]!r}"
                    )
                if dep_pkg.url_override and dep_pkg.url_override != self.trusted_write_url(item):
                    raise ConfigError(
                        f"Upstream dependency {item!r} url override {dep_pkg.url_override!r} "
                        "differs from trusted allowlist URL"
                    )
            owner, name = self.allowlisted_owner_repo(item)
            scopes.setdefault(owner, set()).add(name)
        return {owner: sorted(names) for owner, names in sorted(scopes.items())}

    def upstream_read_full_repositories(
        self,
        key: str,
        *,
        dependency_config: WorkspaceConfig | None = None,
    ) -> tuple[str, ...]:
        scopes = self.upstream_read_scopes(key, dependency_config=dependency_config)
        return tuple(f"{owner}/{name}" for owner, names in scopes.items() for name in names)

    def upstream_read_repositories(
        self,
        key: str,
        *,
        owner: str | None = None,
        dependency_config: WorkspaceConfig | None = None,
    ) -> list[str]:
        """Return unique allowlisted repo names under `owner` (defaults to destination owner) needed for `key`."""
        target_owner = owner or self.allowlisted_owner_repo(key)[0]
        return list(self.upstream_read_scopes(key, dependency_config=dependency_config).get(target_owner, []))

    def xcode_for(self, key: str | None = None) -> str | None:
        if key is None or key not in self.packages:
            return self.ci.default_xcode
        return self.package(key).xcode or self.ci.default_xcode

    def test_mode_for(self, key: str) -> str:
        return self.package(key).test_mode or self.ci.test_mode

    def texts(self) -> dict[str, Any]:
        base = load_json(ASSETS_DIR / "texts.json")
        if self.publication.texts_file:
            override_path = self.root / self.publication.texts_file
            if override_path.exists() or override_path.is_symlink():
                safe = assert_confined_path(override_path, self.root, label="publication texts")
                if safe.is_file():
                    base.update(load_json(safe))
        return base

    def render_text(self, name: str, **values: Any) -> str:
        catalog = self.texts()
        if name not in catalog:
            raise ConfigError(f"Missing text template: {name}")
        return str(catalog[name]).format(**values)

    def render_template(self, filename: str, key: str) -> str:
        template_path = None
        if self.publication.templates_dir:
            candidate = self.root / self.publication.templates_dir / filename
            if candidate.exists() or candidate.is_symlink():
                safe = assert_confined_path(candidate, self.root, label="publication template")
                if safe.is_file():
                    template_path = safe
        if template_path is None:
            template_path = ASSETS_DIR / filename
        if not template_path.is_file():
            raise ConfigError(f"Missing publication template: {filename}")
        return template_path.read_text(encoding="utf-8").format(
            package=key,
            host=self.repository.host,
            owner=self.repository.owner,
            source=self.repository.name,
            codeowners_team=self.publication.codeowners_team,
            issues=f"https://{self.repository.host}/{self.repository.full_name}/issues/new/choose",
        )

    def internal_dependencies(self, key: str) -> set[str]:
        pkg = self.package(key)
        return {
            policy.package
            for policy in pkg.policies.values()
            if policy.mode == "external" and policy.package is not None
        }

    def topological_order(self, keys: list[str] | set[str] | None = None) -> list[str]:
        selected = list(self.packages) if keys is None else [k for k in self.packages if k in keys]
        selected_set = set(selected)
        in_degree: dict[str, int] = {k: 0 for k in selected}
        dependents: dict[str, list[str]] = {k: [] for k in selected}
        for key in selected:
            for dep in self.internal_dependencies(key):
                if dep in selected_set:
                    in_degree[key] += 1
                    dependents[dep].append(key)
        queue: deque[str] = deque(k for k in selected if in_degree[k] == 0)
        ordered: list[str] = []
        while queue:
            current = queue.popleft()
            ordered.append(current)
            for child in dependents[current]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)
        if len(ordered) != len(selected):
            remaining = sorted(selected_set - set(ordered))
            raise ConfigError(f"Package dependency cycle detected among: {', '.join(remaining)}")
        return ordered

    def release_waves(self, keys: list[str] | set[str] | None = None) -> list[list[str]]:
        selected = list(self.packages) if keys is None else [k for k in self.packages if k in keys]
        selected_set = set(selected)
        in_degree: dict[str, int] = {k: 0 for k in selected}
        dependents: dict[str, list[str]] = {k: [] for k in selected}
        for key in selected:
            for dep in self.internal_dependencies(key):
                if dep in selected_set:
                    in_degree[key] += 1
                    dependents[dep].append(key)
        waves: list[list[str]] = []
        ready = [k for k in selected if in_degree[k] == 0]
        visited = 0
        while ready:
            waves.append(ready)
            visited += len(ready)
            next_ready: list[str] = []
            for current in ready:
                for child in dependents[current]:
                    in_degree[child] -= 1
                    if in_degree[child] == 0:
                        next_ready.append(child)
            ready = [k for k in selected if k in next_ready]
        if visited != len(selected):
            raise ConfigError("Package dependency cycle detected while computing release waves")
        return waves

    def transitive_dependents(self, keys: list[str] | set[str]) -> list[str]:
        result = set(keys)
        while True:
            more = {
                k
                for k in self.packages
                if k not in result and self.internal_dependencies(k).intersection(result)
            }
            if not more:
                return [k for k in self.packages if k in result]
            result |= more


def find_config_path(
    root: Path | str | None = None,
    config_file: Path | str | None = None,
    *,
    confine_to_root: bool = False,
) -> Path:
    if config_file is not None:
        path = Path(config_file)
        if confine_to_root:
            if root is None:
                raise ConfigError("confine_to_root requires an explicit workspace root")
            base_root = Path(root).resolve()
            if path.is_absolute():
                try:
                    assert_confined_path(path, base_root, label="configuration")
                except ValueError as error:
                    raise ConfigError(str(error)) from error
            else:
                path = base_root / path
                try:
                    assert_confined_path(path, base_root, label="configuration")
                except ValueError as error:
                    raise ConfigError(str(error)) from error
        elif not path.is_absolute() and root is not None:
            path = Path(root) / path
        if not path.is_file():
            raise ConfigError(f"Configuration file not found: {path}")
        return path.resolve()
    start = Path(root).resolve() if root is not None else Path.cwd().resolve()
    candidate = start / DEFAULT_CONFIG_FILENAME
    if confine_to_root and (candidate.exists() or candidate.is_symlink()):
        try:
            assert_confined_path(candidate, start, label="configuration")
        except ValueError as error:
            raise ConfigError(str(error)) from error
    if candidate.is_file():
        return candidate
    if root is None:
        for parent in start.parents:
            probe_path = parent / DEFAULT_CONFIG_FILENAME
            if probe_path.is_file():
                return probe_path
    raise ConfigError(f"Could not find {DEFAULT_CONFIG_FILENAME} in {start}")


def _parse_allowlist(root: Path, pub_raw: dict[str, Any], repo_owner: str, packages_raw: dict[str, Any]) -> dict[str, str]:
    has_explicit_key = "allowlistFile" in pub_raw
    allowlist_file = pub_raw.get("allowlistFile", "release/allowlist.json")
    if allowlist_file is not None:
        if not isinstance(allowlist_file, str) or not allowlist_file.strip():
            raise ConfigError("publication.allowlistFile must be a non-empty path or null")
        path = root / allowlist_file
        if path.exists() or path.is_symlink():
            try:
                assert_confined_path(path, root, label="allowlist")
            except ValueError as error:
                raise ConfigError(str(error)) from error
        elif Path(allowlist_file).is_absolute() or ".." in Path(allowlist_file).parts:
            raise ConfigError(f"publication.allowlistFile must stay inside workspace root: {allowlist_file!r}")
        if not path.is_file():
            # Fail closed whenever an allowlist file is explicitly configured (or default file is absent with allowlist enabled).
            if has_explicit_key or path.parent.exists():
                raise ConfigError(
                    f"Configured allowlist file not found: {allowlist_file} "
                    "(create it or explicitly set publication.allowlistFile to null)"
                )
            raise ConfigError(
                f"Default allowlist file not found: {allowlist_file} "
                "(create it or explicitly set publication.allowlistFile to null)"
            )
        data = load_json(path)
        if data.get("schemaVersion") != 1:
            raise ConfigError(f"{allowlist_file}: schemaVersion must be 1")
        if data.get("owner") and data.get("owner") != repo_owner:
            raise ConfigError(f"{allowlist_file}: owner {data.get('owner')!r} differs from repository.owner {repo_owner!r}")
        repos = data.get("repositories")
        if not isinstance(repos, dict):
            raise ConfigError(f"{allowlist_file}: repositories must be an object")
        seen_full: set[str] = set()
        for key, repo in repos.items():
            if not isinstance(key, str) or not KEY_RE.match(key):
                raise ConfigError(f"{allowlist_file}: invalid package key {key!r}")
            if not isinstance(repo, str) or not REPO_RE.match(repo):
                raise ConfigError(f"{allowlist_file}: invalid repository {repo!r}")
            full = repo if "/" in repo else f"{repo_owner}/{repo}"
            if full in seen_full:
                raise ConfigError(f"{allowlist_file}: duplicate repository {full!r}")
            seen_full.add(full)
        return dict(repos)
    # Only derive inline allowlist when publication.allowlistFile is explicitly null.
    derived: dict[str, str] = {}
    seen_full = set()
    for key, pkg in packages_raw.items():
        repo = pkg.get("repository")
        if not isinstance(repo, str) or not REPO_RE.match(repo):
            raise ConfigError(f"Package {key!r} has invalid repository {repo!r}")
        full = repo if "/" in repo else f"{repo_owner}/{repo}"
        if full in seen_full:
            raise ConfigError(f"Duplicate publication repository {full!r}")
        seen_full.add(full)
        derived[key] = repo
    return derived


def _parse_products_and_targets(key: str, raw: dict[str, Any]) -> tuple[tuple[ProductSpec, ...], tuple[str, ...]]:
    raw_products = raw.get("products")
    raw_targets = raw.get("targets")
    shorthand_target = raw.get("target")

    if raw_products is None:
        if not isinstance(shorthand_target, str) or not shorthand_target.strip():
            raise ConfigError(f"{key}: specify either `target` or `products`")
        products = (ProductSpec(name=shorthand_target, targets=(shorthand_target,)),)
    else:
        if not isinstance(raw_products, list) or not raw_products:
            raise ConfigError(f"{key}: `products` must be a non-empty list")
        parsed_products: list[ProductSpec] = []
        for item in raw_products:
            name = item.get("name")
            targets = item.get("targets")
            lib_type = item.get("libraryType")
            if not isinstance(name, str) or not name.strip():
                raise ConfigError(f"{key}: product needs a non-empty `name`")
            if not isinstance(targets, list) or not targets or not all(isinstance(t, str) and t.strip() for t in targets):
                raise ConfigError(f"{key}: product {name!r} needs a non-empty list of target names")
            if lib_type not in (None, "static", "dynamic"):
                raise ConfigError(f"{key}: product {name!r} libraryType must be static, dynamic, or omitted")
            parsed_products.append(ProductSpec(name=name, targets=tuple(targets), library_type=lib_type))
        products = tuple(parsed_products)

    if raw_targets is None:
        ordered: list[str] = []
        if shorthand_target and shorthand_target not in ordered:
            ordered.append(shorthand_target)
        for prod in products:
            for target in prod.targets:
                if target not in ordered:
                    ordered.append(target)
        targets = tuple(ordered)
    else:
        if not isinstance(raw_targets, list) or not raw_targets or not all(isinstance(t, str) and t.strip() for t in raw_targets):
            raise ConfigError(f"{key}: `targets` must be a non-empty list of target names")
        targets = tuple(raw_targets)
        for prod in products:
            missing = [t for t in prod.targets if t not in targets]
            if missing:
                raise ConfigError(f"{key}: product {prod.name!r} references target(s) not in `targets`: {', '.join(missing)}")

    return products, targets


def _parse_resources(key: str, raw: dict[str, Any], primary_target: str, targets: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    value = raw.get("resources")
    if value is None:
        return {}
    if isinstance(value, list):
        return {primary_target: tuple(Path(r).as_posix() for r in value)}
    if isinstance(value, dict):
        result: dict[str, tuple[str, ...]] = {}
        for target_name, items in value.items():
            if target_name not in targets:
                raise ConfigError(f"{key}: resources references unknown target {target_name!r}")
            if not isinstance(items, list):
                raise ConfigError(f"{key}: resources for {target_name!r} must be a list")
            result[target_name] = tuple(Path(r).as_posix() for r in items)
        return result
    raise ConfigError(f"{key}: `resources` must be a list or target-name object")


def _parse_policies(key: str, raw: dict[str, Any]) -> dict[str, PolicySpec]:
    raw_policies = raw.get("policies", {})
    if not isinstance(raw_policies, dict):
        raise ConfigError(f"{key}: `policies` must be an object")
    legacy_sdk_min = raw.get("sdkMinimum")
    parsed: dict[str, PolicySpec] = {}
    for target_name, entry in raw_policies.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"{key}: policy for {target_name!r} must be an object")
        mode = entry.get("mode")
        if mode not in POLICY_MODES:
            raise ConfigError(f"{key}: policy mode for {target_name!r} must be one of {POLICY_MODES}")
        if mode == "external":
            dep_pkg = entry.get("package")
            if not isinstance(dep_pkg, str) or not KEY_RE.match(dep_pkg):
                raise ConfigError(f"{key}: external policy for {target_name!r} needs a valid `package` key")
            req = normalize_requirement(entry.get("requirement"), entry.get("minimumVersion", legacy_sdk_min))
            product = entry.get("product") or target_name
            parsed[target_name] = PolicySpec(
                target=target_name,
                mode=mode,
                package=dep_pkg,
                product=product,
                requirement=req,
            )
        else:
            parsed[target_name] = PolicySpec(target=target_name, mode=mode)
    return parsed


def load_config(
    root: Path | str | None = None,
    config_file: Path | str | None = None,
    *,
    confine_to_root: bool = False,
) -> WorkspaceConfig:
    config_path = find_config_path(root, config_file, confine_to_root=confine_to_root)
    repo_root = Path(root).resolve() if root is not None else config_path.parent.resolve()
    raw = load_json(config_path)
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise ConfigError(f"{config_path}: schemaVersion must be 1")

    repo_raw = raw.get("repository")
    if not isinstance(repo_raw, dict):
        raise ConfigError("Missing `repository` section in configuration")
    owner = repo_raw.get("owner")
    name = repo_raw.get("name")
    if not isinstance(owner, str) or not owner.strip() or not isinstance(name, str) or not name.strip():
        raise ConfigError("`repository.owner` and `repository.name` are required")
    repository = RepositoryConfig(
        host=str(repo_raw.get("host") or "github.com").strip(),
        owner=owner.strip(),
        name=name.strip(),
        default_branch=str(repo_raw.get("defaultBranch") or "main").strip(),
    )

    pub_raw = raw.get("publication") or {}
    strategy = pub_raw.get("strategy", "reviewed-pr")
    visibility = pub_raw.get("visibility", "public")
    release_provider = pub_raw.get("releaseProvider", "release-please")
    if strategy not in STRATEGIES:
        raise ConfigError(f"publication.strategy must be one of {STRATEGIES}, got {strategy!r}")
    if visibility not in VISIBILITIES:
        raise ConfigError(f"publication.visibility must be one of {VISIBILITIES}, got {visibility!r}")
    if release_provider not in RELEASE_PROVIDERS:
        raise ConfigError(f"publication.releaseProvider must be one of {RELEASE_PROVIDERS}, got {release_provider!r}")

    bot_raw = pub_raw.get("bot") or {}
    bot = BotConfig(
        login=str(bot_raw.get("login") or ""),
        email_pattern=str(bot_raw.get("emailPattern") or ""),
    )
    publication = PublicationConfig(
        strategy=strategy,
        visibility=visibility,
        bot=bot,
        allowlist_file=pub_raw.get("allowlistFile", "release/allowlist.json"),
        texts_file=pub_raw.get("textsFile", "release/texts.json"),
        templates_dir=pub_raw.get("templatesDir", "release/templates"),
        release_provider=release_provider,
        environment=str(pub_raw.get("environment") or "spm-release"),
        codeowners_team=str(pub_raw.get("codeownersTeam") or "maintainers"),
        require_pinned_actions=bool(pub_raw.get("requirePinnedActions", False)),
        include_codeowners=bool(pub_raw.get("includeCodeowners", True)),
        include_contributing=bool(pub_raw.get("includeContributing", True)),
        include_readme_block=bool(pub_raw.get("includeReadmeBlock", True)),
    )

    ci_raw = raw.get("ci") or {}
    test_mode = ci_raw.get("testMode", "auto")
    if test_mode not in TEST_MODES:
        raise ConfigError(f"ci.testMode must be one of {TEST_MODES}, got {test_mode!r}")
    allowed_runners = tuple(ci_raw.get("allowedRunners") or ("macos-15", "macos-26", "ubuntu-latest"))
    default_runner = str(ci_raw.get("defaultRunner") or allowed_runners[0])
    default_xcode = ci_raw.get("defaultXcode")
    if default_xcode is not None and not (isinstance(default_xcode, str) and XCODE_RE.fullmatch(default_xcode)):
        raise ConfigError(f"ci.defaultXcode must be a version like '26.2', got {default_xcode!r}")
    coverage_dir = str(ci_raw.get("coverageDir") or ".build/coverage").strip()
    cov_path = Path(coverage_dir)
    if not coverage_dir or cov_path.is_absolute() or ".." in cov_path.parts:
        raise ConfigError(f"ci.coverageDir must be a relative path inside the workspace, got {coverage_dir!r}")
    developer_dir_template = str(
        ci_raw.get("developerDirTemplate") or "/Applications/Xcode_{}.app/Contents/Developer"
    )
    try:
        sample_dev_dir = developer_dir_template.format("26.2")
    except (IndexError, KeyError, ValueError) as error:
        raise ConfigError(f"Invalid ci.developerDirTemplate {developer_dir_template!r}: {error}") from error
    if not re.fullmatch(r"/Applications/Xcode[^/\r\n]*\.app/Contents/Developer", sample_dev_dir):
        raise ConfigError(
            f"ci.developerDirTemplate must resolve under /Applications/Xcode*.app/Contents/Developer, "
            f"got {developer_dir_template!r}"
        )
    ci = CIConfig(
        default_runner=default_runner,
        allowed_runners=allowed_runners,
        default_xcode=default_xcode,
        test_mode=test_mode,
        shared_directories=tuple(ci_raw.get("sharedDirectories") or ("Shared",)),
        checked_consumer_platforms=tuple(ci_raw.get("checkedConsumerPlatforms") or ("iOS", "macOS")),
        coverage_dir=coverage_dir,
        developer_dir_template=developer_dir_template,
        workflow_repo=str(ci_raw.get("workflowRepo") or ""),
        workflow_ref=str(ci_raw.get("workflowRef") or DEFAULT_WORKFLOW_SHA),
    )

    packages_raw = raw.get("packages")
    if not isinstance(packages_raw, dict):
        raise ConfigError("`packages` must be an object")

    allowlist = _parse_allowlist(repo_root, pub_raw, repository.owner, packages_raw)

    parsed_packages: dict[str, PackageConfig] = {}
    seen_paths: set[str] = set()
    seen_components: set[str] = set()
    ordered_keys = [k for k in allowlist if k in packages_raw] + [k for k in packages_raw if k not in allowlist]

    for key in ordered_keys:
        pkg_raw = packages_raw[key]
        if not KEY_RE.match(key):
            raise ConfigError(f"Invalid package key: {key!r}")
        if not isinstance(pkg_raw, dict):
            raise ConfigError(f"Package {key!r} must be an object")
        path = pkg_raw.get("path")
        repo = pkg_raw.get("repository")
        if not isinstance(path, str) or not path.strip():
            raise ConfigError(f"{key}: missing `path`")
        if not isinstance(repo, str) or not REPO_RE.match(repo):
            raise ConfigError(f"{key}: missing or invalid `repository`")
        if allowlist.get(key) != repo:
            raise ConfigError(
                f"{key}: repository {repo!r} does not match allowlist entry {allowlist.get(key)!r}"
            )
        component = str(pkg_raw.get("component") or key)
        if path in seen_paths:
            raise ConfigError(f"Duplicate package path: {path!r}")
        if component in seen_components:
            raise ConfigError(f"Duplicate package component: {component!r}")
        seen_paths.add(path)
        seen_components.add(component)

        products, targets = _parse_products_and_targets(key, pkg_raw)
        resources = _parse_resources(key, pkg_raw, targets[0], targets)
        policies = _parse_policies(key, pkg_raw)
        tools_version = str(pkg_raw.get("toolsVersion") or "5.9")
        platforms = tuple(pkg_raw.get("platforms") or ())
        title = str(pkg_raw.get("title") or products[0].name)

        pkg_xcode = pkg_raw.get("xcode")
        if pkg_xcode is not None and not (isinstance(pkg_xcode, str) and XCODE_RE.fullmatch(pkg_xcode)):
            raise ConfigError(f"{key}: invalid xcode version {pkg_xcode!r}")
        pkg_runner = pkg_raw.get("runner")
        if pkg_runner is not None and ci.allowed_runners and pkg_runner not in ci.allowed_runners:
            raise ConfigError(f"{key}: runner {pkg_runner!r} not in allowedRunners")
        pkg_test_mode = pkg_raw.get("testMode")
        if pkg_test_mode is not None and pkg_test_mode not in TEST_MODES:
            raise ConfigError(f"{key}: testMode must be one of {TEST_MODES}")

        vc_raw = pkg_raw.get("versionCheck")
        if vc_raw is False:
            vc = VersionCheckSpec(version_file=None, swift_version_file=None, check_release_please_manifest=False)
        elif isinstance(vc_raw, dict):
            vc = VersionCheckSpec(
                version_file=vc_raw.get("versionFile", "version.txt"),
                swift_version_file=vc_raw.get("swiftVersionFile"),
                swift_version_pattern=str(vc_raw.get("swiftVersionPattern") or 'current = "{version}"'),
                check_release_please_manifest=vc_raw.get("checkReleasePleaseManifest"),
            )
        else:
            vc = VersionCheckSpec()

        parsed_packages[key] = PackageConfig(
            key=key,
            path=path.rstrip("/"),
            repository=repo,
            component=component,
            title=title,
            tools_version=tools_version,
            platforms=platforms,
            products=products,
            targets=targets,
            policies=policies,
            resources=resources,
            vendors=tuple(pkg_raw.get("vendors") or ()),
            vendor_products=tuple(pkg_raw.get("vendorProducts") or ()),
            version_check=vc,
            url_override=pkg_raw.get("url"),
            runner=pkg_runner,
            xcode=pkg_xcode,
            test_mode=pkg_test_mode,
            raw=pkg_raw,
        )

    # Validate external policy references point to declared packages and form a DAG.
    for key, pkg in parsed_packages.items():
        for target_name, policy in pkg.policies.items():
            if policy.mode == "external":
                if policy.package not in parsed_packages:
                    raise ConfigError(
                        f"{key}: external policy for {target_name!r} references unknown package {policy.package!r}"
                    )
                if policy.package == key:
                    raise ConfigError(f"{key}: package cannot depend externally on itself")

    workspace = WorkspaceConfig(
        root=repo_root,
        config_path=config_path,
        schema_version=1,
        repository=repository,
        publication=publication,
        ci=ci,
        packages=parsed_packages,
        allowlist=allowlist,
        raw=raw,
    )
    # Fail fast if a cycle exists in internal externalized dependencies.
    workspace.topological_order()
    return workspace


def save_raw_config(config: WorkspaceConfig, raw: dict[str, Any]) -> None:
    safe_cfg = assert_confined_path(config.config_path, config.root, label="configuration")
    write_json(safe_cfg, raw, sort_keys=False)
