"""CI and developer commands: isolated package testing, export verification, linting, Xcode selection."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import platform as sys_platform
import re
import secrets
import subprocess
import sys
import tempfile
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr

from .config import PackageConfig, WorkspaceConfig
from .export import export_package
from .git_utils import anonymous_env, assert_confined_path, git, isolated_env, run, swift_options
from .swiftpm import PLATFORM_RE, dump_package, platform_builds

CONVENTIONAL_TYPES = "feat|fix|refactor|perf|style|test|docs|chore|build|ci|revert"
PR_TITLE_RE = re.compile(rf"(?:{CONVENTIONAL_TYPES})\((?P<scope>[^)]*)\)!?: ")
SCHEME_PREFIX = "spmcast-ci-{}"
COVERAGE_ENV = "SPMCAST_COVERAGE"


def test_targets_for(dump_data: dict[str, Any], pkg: PackageConfig) -> list[str]:
    """Find test targets under the package folder or depending on any owned target."""
    tests = [t for t in dump_data.get("targets", []) if t.get("type") == "test"]
    own = [
        t["name"]
        for t in tests
        if (t.get("path") or f"Tests/{t['name']}").startswith(pkg.path + "/")
    ]
    if own:
        return own
    owned_set = set(pkg.targets)
    return [
        t["name"]
        for t in tests
        if any(
            (d.get("byName") or d.get("target") or [None])[0] in owned_set
            for d in t.get("dependencies", [])
        )
    ]


def render_test_scheme_xml(targets: list[str]) -> str:
    def ref(name: str) -> str:
        quoted = quoteattr(name)
        return (
            f'<BuildableReference BuildableIdentifier="primary" BlueprintIdentifier={quoted} '
            f'BuildableName={quoted} BlueprintName={quoted} ReferencedContainer="container:"/>'
        )

    build = "".join(
        f'<BuildActionEntry buildForTesting="YES" buildForRunning="NO" buildForProfiling="NO" '
        f'buildForArchiving="NO" buildForAnalyzing="NO">{ref(t)}</BuildActionEntry>'
        for t in targets
    )
    testables = "".join(f'<TestableReference skipped="NO">{ref(t)}</TestableReference>' for t in targets)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Scheme version="1.7">'
        f'<BuildAction parallelizeBuildables="YES" buildImplicitDependencies="YES">'
        f"<BuildActionEntries>{build}</BuildActionEntries></BuildAction>"
        '<TestAction buildConfiguration="Debug" shouldUseLaunchSchemeArgsEnv="YES">'
        f"<Testables>{testables}</Testables></TestAction></Scheme>\n"
    )


@contextlib.contextmanager
def temporary_test_scheme(root: Path, key: str, targets: list[str]):
    base_root = root.resolve()
    schemes_dir = assert_confined_path(
        base_root / ".swiftpm/xcode/xcshareddata/xcschemes",
        base_root,
        label="Xcode schemes directory",
    )
    schemes_dir.mkdir(parents=True, exist_ok=True)
    assert_confined_path(schemes_dir, base_root, label="Xcode schemes directory")
    xml_bytes = render_test_scheme_xml(targets).encode("utf-8")
    created_path: Path | None = None
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(16):
        candidate = assert_confined_path(
            schemes_dir / f"{SCHEME_PREFIX.format(key)}-{secrets.token_hex(6)}.xcscheme",
            base_root,
            label="Xcode test scheme",
        )
        try:
            fd = os.open(candidate, open_flags, 0o600)
        except FileExistsError:
            continue
        try:
            os.write(fd, xml_bytes)
        finally:
            os.close(fd)
        created_path = candidate
        break
    if created_path is None:
        raise RuntimeError(f"Could not allocate unique temporary Xcode scheme for {key}")
    try:
        yield created_path.stem
    finally:
        created_path.unlink(missing_ok=True)


def pick_ios_simulator() -> str:
    """Pick the first available iPhone simulator UDID from the newest installed iOS runtime."""
    data = json.loads(run(["xcrun", "simctl", "list", "--json", "devices", "available"]))
    devices_map = data.get("devices", {})
    ios_runtimes = [k for k in devices_map if "SimRuntime.iOS-" in k]

    def version_key(runtime_id: str) -> tuple[int, ...]:
        suffix = runtime_id.split("SimRuntime.iOS-")[-1]
        return tuple(int(part) for part in suffix.split("-") if part.isdigit())

    for runtime in sorted(ios_runtimes, key=version_key, reverse=True):
        iphones = [
            d
            for d in devices_map[runtime]
            if d.get("isAvailable", True) and "iPhone" in d.get("name", "")
        ]
        if iphones:
            return str(iphones[0]["udid"])
    raise RuntimeError("No available iOS Simulator iPhone device found via `xcrun simctl list`")


def resolve_test_mode(config: WorkspaceConfig, key: str) -> str:
    mode = config.test_mode_for(key)
    if mode != "auto":
        return mode
    pkg = config.package(key)
    plat_names = {p.split()[0] for p in pkg.platforms}
    if sys_platform.system() != "Darwin":
        return "swift-test"
    if not plat_names or "macOS" in plat_names:
        return "swift-test"
    if "iOS" in plat_names:
        return "xcodebuild-ios"
    return "swift-test"


def run_package_tests(
    config: WorkspaceConfig,
    keys: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Run tests for selected packages (or all packages) using swift test or isolated xcodebuild schemes."""
    if not (config.root / "Package.swift").is_file():
        if keys:
            raise ValueError("No root Package.swift exists; cannot run package tests")
        return []

    target_keys = keys if keys else list(config.packages)
    for key in target_keys:
        config.package(key)

    dump_data = dump_package(config.root)
    active_env = dict(os.environ if env is None else env)
    simulator: str | None = None
    passed: list[str] = []

    for key in target_keys:
        pkg = config.package(key)
        targets = test_targets_for(dump_data, pkg)
        if not targets:
            raise ValueError(f"{key}: no test target found under {pkg.path}/Tests or depending on {pkg.targets}")
        mode = resolve_test_mode(config, key)
        measure = active_env.get(COVERAGE_ENV) == "1"

        if mode == "swift-test":
            for test_target in targets:
                cmd = ["swift", "test", "--filter", test_target]
                if measure:
                    cmd.append("--enable-code-coverage")
                result = subprocess.run(cmd, cwd=config.root, env=active_env)
                if result.returncode != 0:
                    raise SystemExit(f"test ({key}/{test_target}) failed")
            passed.append(key)
            continue

        if simulator is None:
            simulator = pick_ios_simulator()
        with tempfile.TemporaryDirectory(prefix=f"spmcast-test-{key}-") as temp_dir:
            results = Path(temp_dir) / "results.xcresult"
            with temporary_test_scheme(config.root, key, targets) as scheme_name:
                cmd = [
                    "xcodebuild",
                    "test",
                    "-quiet",
                    "-collect-test-diagnostics",
                    "never",
                    "-parallel-testing-enabled",
                    "NO",
                    "-test-timeouts-enabled",
                    "YES",
                    "-default-test-execution-time-allowance",
                    "120",
                    *(["-enableCodeCoverage", "YES"] if measure else []),
                    "-scheme",
                    scheme_name,
                    "-destination",
                    f"platform=iOS Simulator,id={simulator}",
                    "-resultBundlePath",
                    str(results),
                    *[f"-only-testing:{name}" for name in targets],
                ]
                failed = subprocess.run(cmd, cwd=config.root, env=active_env).returncode
            if failed:
                raise SystemExit(f"test ({key}) failed on iOS Simulator")
            if measure:
                _write_coverage_summary(results, key, pkg, config)
        passed.append(key)
    return passed


def _write_coverage_summary(results: Path, key: str, pkg: PackageConfig, config: WorkspaceConfig) -> None:
    try:
        report = json.loads(run(["xcrun", "xccov", "view", "--report", "--json", results]))
    except (RuntimeError, ValueError):
        return
    sources = str((config.root / pkg.path / "Sources").resolve()) + os.sep
    files = {
        f["path"]: f
        for t in report.get("targets", [])
        for f in t.get("files", [])
        if str(Path(f.get("path", "")).resolve()).startswith(sources)
    }
    executable = sum(f.get("executableLines", 0) for f in files.values())
    if not executable:
        return
    covered = sum(f.get("coveredLines", 0) for f in files.values())
    cov_dir = assert_confined_path(config.root / config.ci.coverage_dir, config.root, label="coverage directory")
    cov_dir.mkdir(parents=True, exist_ok=True)
    json_out = assert_confined_path(cov_dir / f"{key}.json", config.root, label="coverage report")
    json_out.write_text(
        json.dumps({"package": key, "coveredLines": covered, "executableLines": executable}) + "\n",
        encoding="utf-8",
    )
    # Also write generic XML coverage report for coverage tools (e.g. SonarCloud).
    root_el = ElementTree.Element("coverage", version="1")
    current_file = None
    try:
        archive = run(["xcrun", "xccov", "view", "--archive", results], cwd=config.root)
    except RuntimeError:
        return
    for line in archive.splitlines():
        if line.startswith("/") and line.endswith(":"):
            source = Path(line[:-1]).resolve()
            current_file = None
            if source.is_relative_to((config.root / pkg.path / "Sources").resolve()) and source.suffix == ".swift":
                current_file = ElementTree.SubElement(
                    root_el, "file", path=source.relative_to(config.root.resolve()).as_posix()
                )
        elif current_file is not None:
            match = re.match(r"\s*(\d+):\s+(\d+)(?:\s|$)", line)
            if match:
                number, hits = match.groups()
                ElementTree.SubElement(
                    current_file,
                    "lineToCover",
                    lineNumber=number,
                    covered="true" if int(hits) else "false",
                )
    if root_el.find(".//lineToCover") is not None:
        xml_out = assert_confined_path(cov_dir / f"{key}.xml", config.root, label="coverage report")
        ElementTree.ElementTree(root_el).write(xml_out, encoding="utf-8", xml_declaration=True)


def exported_manifest_problems(data: dict[str, Any], pkg: PackageConfig, config: WorkspaceConfig) -> list[str]:
    """Validate that an exported Package.swift matches the configured platforms and remote dependencies."""
    problems: list[str] = []
    expected_platforms: list[tuple[str, str]] = []
    for value in pkg.platforms:
        match = PLATFORM_RE.fullmatch(value)
        if not match:
            problems.append(f"invalid platform in config: {value!r}")
            continue
        name, major, minor = match.groups()
        expected_platforms.append((name.lower(), f"{major}.{minor or 0}"))
    actual_platforms = [(p["platformName"].lower(), p["version"]) for p in data.get("platforms") or []]
    if sorted(actual_platforms) != sorted(expected_platforms):
        problems.append(f"platforms {actual_platforms} differ from config {expected_platforms}")

    identities: list[str] = []
    for dependency in data.get("dependencies", []):
        if "sourceControl" not in dependency:
            problems.append(f"non-Git package dependency (local path?): {sorted(dependency)}")
            continue
        source = dependency["sourceControl"][0]
        identities.append(str(source["identity"]).lower())
        if not source["location"].get("remote"):
            problems.append(f"{source['identity']} is not a remote URL")

    wanted = sorted(
        {v["identity"].lower() for v in pkg.vendors}
        | {
            config.package(policy.package).package_identity(config.repository.host, config.repository.owner)
            for policy in pkg.policies.values()
            if policy.mode == "external" and policy.package is not None
        }
    )
    if sorted(identities) != wanted:
        problems.append(f"package dependencies {sorted(identities)} differ from expected {wanted}")
    return problems


def unpublished_external_dependencies(
    config: WorkspaceConfig,
    pkg: PackageConfig,
    *,
    trusted_config: WorkspaceConfig | None = None,
) -> list[str]:
    """Check whether any internal externalized dependency's required lower tag is not yet published.

    Transport, repository, and authentication failures raise instead of being treated as unpublished.
    """
    policy_cfg = trusted_config or config
    missing: list[str] = []
    authenticated = policy_cfg.publication.visibility == "private"
    allowed_repos = (
        policy_cfg.upstream_read_full_repositories(pkg.key, dependency_config=config) if authenticated else None
    )
    env = isolated_env(
        authenticated=authenticated,
        allowed_hosts=(policy_cfg.repository.host,),
        allowed_repos=allowed_repos,
    )
    for policy in pkg.policies.values():
        if policy.mode == "external" and policy.package and policy.requirement:
            lower = policy.requirement["lower"]
            tag = f"refs/tags/{lower}"
            dep_url = policy_cfg.trusted_write_url(policy.package)
            found = run(["git", "ls-remote", "--tags", dep_url, tag], env=env)
            if not found:
                missing.append(f"{policy.package} {lower}")
    return missing


def export_check(
    config: WorkspaceConfig,
    key: str,
    *,
    version: str | None = None,
    build: bool = True,
    allow_dirty: bool = False,
    trusted_config: WorkspaceConfig | None = None,
) -> dict[str, Any]:
    """Export to a temporary folder, validate Package.swift via dump-package, and optionally build."""
    policy_cfg = trusted_config or config
    pkg = config.package(key)
    resolved_version = version
    if resolved_version is None:
        vf = pkg.version_check.version_file or "version.txt"
        vf_path = config.root / pkg.path / vf
        if vf_path.exists() or vf_path.is_symlink():
            safe_vf = assert_confined_path(vf_path, config.root, label="version file")
            resolved_version = safe_vf.read_text(encoding="utf-8").strip() if safe_vf.is_file() else "0.0.1"
        else:
            resolved_version = "0.0.1"

    with tempfile.TemporaryDirectory(prefix=f"spmcast-export-check-{key}-") as temp_dir:
        stage = Path(temp_dir) / "export"
        provenance = export_package(config, key, resolved_version, stage, preview=True, allow_dirty=allow_dirty)
        data = dump_package(stage, isolated=True)
        problems = exported_manifest_problems(data, pkg, config)
        if problems:
            raise ValueError(f"export-check ({key}) manifest errors:\n" + "\n".join(problems))

        built = False
        skipped_reason: str | None = None
        if build:
            waiting = unpublished_external_dependencies(config, pkg, trusted_config=policy_cfg)
            if waiting:
                skipped_reason = f"waiting for unpublished dependencies: {', '.join(waiting)}"
                print(f"::warning::export-check ({key}): deferred build ({skipped_reason})", file=sys.stderr)
            else:
                plat_names = [p.split()[0] for p in pkg.platforms]
                state = Path(temp_dir) / "state"
                authenticated = policy_cfg.publication.visibility == "private"
                allowed_hosts = (policy_cfg.repository.host,)
                allowed_repos = (
                    policy_cfg.upstream_read_full_repositories(key, dependency_config=config)
                    if authenticated
                    else None
                )
                if not plat_names or "macOS" in plat_names or sys_platform.system() != "Darwin":
                    run(
                        ["swift", "build", *swift_options(state)],
                        cwd=stage,
                        env=isolated_env(
                            authenticated=authenticated,
                            allowed_hosts=allowed_hosts,
                            allowed_repos=allowed_repos,
                        ),
                    )
                else:
                    ios = tuple(p for p in pkg.platforms if p.split()[0] == "iOS")
                    platform_builds(
                        stage,
                        pkg.targets,
                        ios or pkg.platforms[:1],
                        state,
                        authenticated=authenticated,
                        allowed_hosts=allowed_hosts,
                        allowed_repos=allowed_repos,
                    )
                built = True

        return {
            "status": "deferred" if skipped_reason else "passed",
            "package": key,
            "version": resolved_version,
            "built": built,
            "skippedBuildReason": skipped_reason,
            "fileCount": len(provenance["fileHashes"]),
        }


APPROVED_DEVELOPER_DIR_RE = re.compile(r"\A/Applications/Xcode[^/\r\n]*\.app/Contents/Developer\Z")


def xcode_env_line(config: WorkspaceConfig, key: str | None = None) -> str:
    version = config.xcode_for(key)
    if version is None:
        return ""
    raw_path = config.ci.developer_dir_template.format(version)
    if not APPROVED_DEVELOPER_DIR_RE.fullmatch(raw_path):
        raise ValueError(
            f"{key or 'default'}: Xcode path {raw_path!r} is not an approved /Applications/Xcode*.app/Contents/Developer path"
        )
    resolved = Path(raw_path).resolve()
    if not resolved.is_dir() or not APPROVED_DEVELOPER_DIR_RE.fullmatch(resolved.as_posix()):
        raise ValueError(f"{key or 'default'}: Xcode {version} is not an approved installation at {raw_path}")
    return f"DEVELOPER_DIR={resolved.as_posix()}"


def lint_swift(
    config: WorkspaceConfig,
    paths: list[str] | None = None,
    *,
    strict: bool = False,
    reporter: str | None = None,
) -> int:
    if paths is not None and not paths:
        return 0
    cmd = [
        "swiftlint",
        "lint",
        "--quiet",
        *(["--strict"] if strict else []),
        *(["--reporter", reporter] if reporter else []),
        *(["--force-exclude", *paths] if paths else []),
    ]
    try:
        result = subprocess.run(cmd, cwd=config.root, text=True, capture_output=True)
    except FileNotFoundError:
        raise SystemExit("SwiftLint is not installed")
    if result.returncode and "No lintable files found" in result.stdout + result.stderr:
        return 0
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


def scope_warnings(title: str, paths: list[str], config: WorkspaceConfig) -> list[str]:
    match = PR_TITLE_RE.match(title)
    if not match:
        return []
    warnings: list[str] = []
    for scope in (s.strip() for s in match["scope"].split(",")):
        if scope in config.packages:
            pkg_path = config.packages[scope].path
            if not any(p.startswith(pkg_path + "/") for p in paths):
                warnings.append(
                    f"PR title scope ({scope}) names package {scope}, but no files under {pkg_path}/ changed."
                )
    return warnings


def failed_needs(needs: dict[str, dict[str, Any]]) -> list[str]:
    return sorted(name for name, value in needs.items() if value.get("result") not in ("success", "skipped"))
