"""Clean isolated consumer verification for published SwiftPM tags (public or private)."""
from __future__ import annotations

import json
from pathlib import Path
import platform as sys_platform
import re
import tempfile
from typing import Any

from .config import PackageConfig, WorkspaceConfig
from .git_utils import configure_mirrors, isolated_env, run, swift_options, write_json
from .swiftpm import format_platform

VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?\Z")
XCODE_DESTINATIONS = {
    "iOS": "generic/platform=iOS Simulator",
    "macOS": "generic/platform=macOS",
    "tvOS": "generic/platform=tvOS Simulator",
    "watchOS": "generic/platform=watchOS Simulator",
    "visionOS": "generic/platform=visionOS Simulator",
}


def checked_platform_minimums(pkg: PackageConfig, checked_platforms: tuple[str, ...]) -> dict[str, str]:
    found = dict(value.split(" ", 1) for value in pkg.platforms)
    return {name: found[name] for name in checked_platforms if name in found}


def write_consumer_package(
    folder: Path,
    pkg: PackageConfig,
    url: str,
    version: str,
    checked_platforms: tuple[str, ...],
) -> list[str]:
    """Generate a minimal throwaway consumer Package.swift importing every library product."""
    identity = url.removesuffix(".git").rsplit("/", 1)[-1].lower()
    minimums = checked_platform_minimums(pkg, checked_platforms)
    supported_exprs: list[str] = []
    for name, minimum in minimums.items():
        match = VERSION_RE.fullmatch(minimum)
        if not match:
            raise ValueError(f"Unsupported platform version: {name} {minimum}")
        supported_exprs.append(format_platform(name, *match.groups()))

    product_deps = ", ".join(
        f'.product(name: "{prod.name}", package: "{identity}")' for prod in pkg.products
    )
    platforms_line = f"    platforms: [{', '.join(supported_exprs)}],\n" if supported_exprs else ""

    (folder / "Sources/Consumer").mkdir(parents=True, exist_ok=True)
    (folder / "Package.swift").write_text(
        f"// swift-tools-version: {pkg.tools_version}\n"
        "import PackageDescription\n\n"
        "let package = Package(\n"
        '    name: "Consumer",\n'
        f"{platforms_line}"
        '    products: [.library(name: "Consumer", targets: ["Consumer"])],\n'
        f'    dependencies: [.package(url: "{url}", exact: "{version}")],\n'
        f'    targets: [.target(name: "Consumer", dependencies: [{product_deps}])]\n'
        ")\n",
        encoding="utf-8",
    )
    exposed_targets = list(dict.fromkeys(target for prod in pkg.products for target in prod.targets))
    imports = "\n".join(f"import {target}" for target in exposed_targets) + "\n"
    (folder / "Sources/Consumer/Consumer.swift").write_text(imports, encoding="utf-8")
    return list(minimums)


def build_consumer_xcode(folder: Path, platform_name: str, state: Path, env: dict[str, str]) -> None:
    destination = XCODE_DESTINATIONS[platform_name]
    output = run(
        [
            "xcodebuild",
            "build",
            "-scheme",
            "Consumer",
            "-destination",
            destination,
            "-derivedDataPath",
            state / "derived",
            "-clonedSourcePackagesDirPath",
            state / "packages",
            "-packageCachePath",
            state / "cache",
            "-disablePackageRepositoryCache",
            "-packageFingerprintPolicy",
            "strict",
            "-scmProvider",
            "system",
            "CODE_SIGNING_ALLOWED=NO",
        ],
        cwd=folder,
        env=env,
    )
    if "** BUILD SUCCEEDED **" not in output:
        raise RuntimeError(f"Customer xcodebuild failed for {platform_name}\n{output[-4000:]}")


def build_consumer_swift(folder: Path, state: Path, env: dict[str, str]) -> None:
    run(["swift", "build", *swift_options(state)], cwd=folder, env=env)


def verify_consumer(
    config: WorkspaceConfig,
    key: str,
    version: str,
    destination: Path | None = None,
    *,
    mirror_map: dict[str, Path] | None = None,
    use_swift_build_only: bool = False,
    trusted_config: WorkspaceConfig | None = None,
) -> dict[str, Any]:
    """Verify a fresh consumer resolves exact `version` and compiles cleanly."""
    policy_cfg = trusted_config or config
    pkg = config.package(key)
    url = policy_cfg.trusted_write_url(key) if key in policy_cfg.allowlist else config.package_url(key)
    identity = pkg.package_identity(policy_cfg.repository.host, policy_cfg.repository.owner)
    authenticated = policy_cfg.publication.visibility == "private"
    allowed_repos = (
        policy_cfg.upstream_read_full_repositories(key, dependency_config=config)
        if authenticated
        else None
    )
    env = isolated_env(
        authenticated=authenticated,
        allowed_hosts=(policy_cfg.repository.host,),
        allowed_repos=allowed_repos,
    )

    with tempfile.TemporaryDirectory(prefix="spmcast-consumer-") as temp_dir:
        folder = Path(temp_dir) / "consumer"
        state = Path(temp_dir) / "state"
        checked = write_consumer_package(folder, pkg, url, version, config.ci.checked_consumer_platforms)
        if mirror_map:
            configure_mirrors(folder, mirror_map)
            configure_mirrors(folder, mirror_map, config_path=state / "config")

        built: list[str] = []
        if use_swift_build_only or sys_platform.system() != "Darwin" or not checked:
            build_consumer_swift(folder, state, env)
            built.append("host-swift")
        else:
            for plat in checked:
                if plat == "macOS" and use_swift_build_only:
                    build_consumer_swift(folder, state, env)
                else:
                    build_consumer_xcode(folder, plat, state, env)
                built.append(plat)

        lock = folder / "Package.resolved"
        pins = {
            pin["identity"].lower(): pin["state"].get("version")
            for pin in json.loads(lock.read_text(encoding="utf-8")).get("pins", [])
        }
        if pins.get(identity) != version:
            raise ValueError(f"{identity} resolved to {pins.get(identity)!r}, expected {version!r}")

        result = {
            "status": "passed",
            "package": key,
            "version": version,
            "platforms": built,
            "transport": "authenticated-git" if authenticated else "anonymous-public-git",
            "resolved": pins,
        }
        if destination is not None:
            destination.mkdir(parents=True, exist_ok=True)
            write_json(destination / "customer-result.json", result)
            (destination / "Package.resolved").write_bytes(lock.read_bytes())
        return result
