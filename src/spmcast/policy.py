"""Dependency policies, shared-source access guards, release markers, and inventory checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .config import WorkspaceConfig, save_raw_config
from .git_utils import assert_confined_path, load_json, write_json
from .swiftpm import dump_package, extract_canonical_dependencies, wide_access_lines

USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^\s'\"#]+)", re.M)
PINNED_RE = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}\Z")


def vendored_target_paths(config: WorkspaceConfig, dump_data: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Return monorepo-relative source directories of vendored targets per package."""
    names = {
        key: [name for name, policy in pkg.policies.items() if policy.mode == "vendor"]
        for key, pkg in config.packages.items()
    }
    if not any(names.values()):
        return names
    data = dump_data or dump_package(config.root)
    targets = {t["name"]: t for t in data.get("targets", [])}
    result: dict[str, list[str]] = {}
    for key, vendored_names in names.items():
        paths: list[str] = []
        for target_name in vendored_names:
            if target_name not in targets:
                raise ValueError(f"{key}: vendored target {target_name!r} not found in root Package.swift")
            target_path = targets[target_name].get("path") or f"Sources/{target_name}"
            paths.append(Path(target_path).as_posix())
        result[key] = paths
    return result


def check_shared_access(config: WorkspaceConfig, dump_data: dict[str, Any] | None = None) -> None:
    """Verify vendored shared code does not expose `public` or `open` declarations."""
    scan_dirs: set[Path] = set()
    for rel in config.ci.shared_directories:
        candidate = config.root / rel
        if candidate.exists() or candidate.is_symlink():
            safe_dir = assert_confined_path(candidate, config.root, label="shared directory")
            if safe_dir.is_dir():
                scan_dirs.add(safe_dir)
    if any(any(p.mode == "vendor" for p in pkg.policies.values()) for pkg in config.packages.values()):
        for paths in vendored_target_paths(config, dump_data).values():
            for rel in paths:
                candidate = config.root / rel
                if candidate.exists() or candidate.is_symlink():
                    safe_dir = assert_confined_path(candidate, config.root, label="vendored directory")
                    if safe_dir.is_dir():
                        scan_dirs.add(safe_dir)

    violations: list[str] = []
    seen_files: set[Path] = set()
    for directory in sorted(scan_dirs):
        for swift_file in sorted(directory.rglob("*.swift")):
            resolved = assert_confined_path(swift_file, config.root, label="shared source")
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            for line in wide_access_lines(resolved.read_bytes().decode("utf-8")):
                violations.append(f"{resolved.relative_to(config.root.resolve()).as_posix()}:{line}")
    if violations:
        raise ValueError(
            "Shared/vendored code must use `package` or `internal` access, not public/open: "
            + ", ".join(violations)
        )


def sync_shared_markers(
    config: WorkspaceConfig,
    check: bool = False,
    dump_data: dict[str, Any] | None = None,
) -> list[str]:
    """Update or verify `<package>/shared-source.json` markers for packages with vendored targets."""
    check_shared_access(config, dump_data=dump_data)
    changed: list[str] = []
    for key, paths in vendored_target_paths(config, dump_data=dump_data).items():
        if not paths:
            continue
        fingerprints = {}
        for rel in paths:
            base_dir = assert_confined_path(config.root / rel, config.root, label="vendored directory")
            for file_path in sorted(base_dir.rglob("*.swift")):
                safe_src = assert_confined_path(file_path, config.root, label="vendored source")
                fingerprints[safe_src.relative_to(config.root.resolve()).as_posix()] = hashlib.sha256(
                    safe_src.read_bytes()
                ).hexdigest()
        marker_path = assert_confined_path(
            config.root / config.packages[key].path / "shared-source.json",
            config.root,
            label="shared marker",
        )
        if not marker_path.exists() or load_json(marker_path) != fingerprints:
            changed.append(key)
            if not check:
                write_json(marker_path, fingerprints)
    if check and changed:
        raise ValueError(
            "Run `spmcast sync` and commit updated shared-source.json markers: " + ", ".join(changed)
        )
    return changed


def compute_package_requirements(config: WorkspaceConfig, dump_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Compute canonical vendor and external internal dependency markers for each package."""
    canonical = extract_canonical_dependencies(dump_data)
    targets = {t["name"]: t for t in dump_data.get("targets", [])}
    result: dict[str, dict[str, Any]] = {}

    for key, pkg in config.packages.items():
        products: dict[tuple[str, str], dict[str, Any]] = {}
        visited: set[str] = set()

        def visit(name: str) -> None:
            if name in visited:
                return
            visited.add(name)
            if name not in targets:
                raise ValueError(f"{key}: target {name!r} not found in root Package.swift")
            for dep in targets[name].get("dependencies", []):
                if "product" in dep:
                    product, identity = dep["product"][:2]
                    identity_lower = str(identity).lower()
                    if identity_lower not in canonical:
                        raise ValueError(
                            f"{key}: vendor product {product!r} (package {identity!r}) has no canonical Git requirement"
                        )
                    products[(product, identity_lower)] = {
                        "product": product,
                        "identity": identity_lower,
                        **canonical[identity_lower],
                    }
                else:
                    target_ref = dep.get("target") or dep.get("byName") or []
                    if not target_ref or target_ref[0] not in targets:
                        raise ValueError(f"{key}: unclassified target dependency {dep!r} on {name}")
                    dep_name = target_ref[0]
                    policy = pkg.policies.get(dep_name)
                    if policy is None or policy.mode != "external":
                        visit(dep_name)

        for owned in pkg.targets:
            visit(owned)

        internal_externals = {
            target_name: {
                "package": policy.package,
                "product": policy.product or target_name,
                "requirement": policy.requirement,
            }
            for target_name, policy in sorted(pkg.policies.items())
            if policy.mode == "external"
        }
        result[key] = {
            "schemaVersion": 2,
            "vendors": [products[p] for p in sorted(products)],
            "internalDependencies": internal_externals,
        }
    return result


def check_vendor_inventory(expected: dict[str, dict[str, Any]], config: WorkspaceConfig) -> None:
    for key, value in expected.items():
        pkg = config.packages[key]
        actual = sorted(pkg.vendors, key=lambda v: (v["product"], v["identity"]))
        if actual != value["vendors"]:
            raise ValueError(f"Canonical manifest and config vendor metadata differ: {key}")
        if sorted(pkg.vendor_products) != sorted(v["product"] for v in actual):
            raise ValueError(f"Vendor product inventory differs: {key}")


def check_dependency_markers(
    config: WorkspaceConfig,
    check: bool = False,
    dump_data: dict[str, Any] | None = None,
) -> list[str]:
    if not config.packages:
        return []
    data = dump_data or dump_package(config.root)
    expected = compute_package_requirements(config, data)
    check_vendor_inventory(expected, config)
    changed: list[str] = []
    for key, value in expected.items():
        marker_path = assert_confined_path(
            config.root / config.packages[key].path / "dependency-requirements.json",
            config.root,
            label="dependency marker",
        )
        if not marker_path.exists() or load_json(marker_path) != value:
            changed.append(key)
            if not check:
                write_json(marker_path, value)
    if check and changed:
        raise ValueError(
            "Run `spmcast sync` and commit updated dependency-requirements.json markers: " + ", ".join(changed)
        )
    return changed


def sync_dependency_policy(config: WorkspaceConfig, dump_data: dict[str, Any] | None = None) -> list[str]:
    """Copy canonical vendor metadata from Package.swift into spmcast.json and write markers."""
    if not config.packages:
        return []
    data = dump_data or dump_package(config.root)
    expected = compute_package_requirements(config, data)
    cfg_file = assert_confined_path(config.config_path, config.root, label="configuration")
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    for key, value in expected.items():
        entry = raw["packages"][key]
        if value["vendors"] or "vendors" in entry:
            entry["vendors"] = value["vendors"]
            entry["vendorProducts"] = [v["product"] for v in value["vendors"]]
    save_raw_config(config, raw)
    # Reload in-memory view of markers directly against expected.
    changed: list[str] = []
    for key, value in expected.items():
        marker_path = assert_confined_path(
            config.root / config.packages[key].path / "dependency-requirements.json",
            config.root,
            label="dependency marker",
        )
        if not marker_path.exists() or load_json(marker_path) != value:
            changed.append(key)
            write_json(marker_path, value)
    return changed


def unpinned_actions(root: Path) -> list[str]:
    base_root = root.resolve()
    files: list[Path] = []
    wf_dir = base_root / ".github/workflows"
    if wf_dir.exists() or wf_dir.is_symlink():
        safe_wf = assert_confined_path(wf_dir, base_root, label="workflows directory")
        if safe_wf.is_dir():
            files.extend(sorted(safe_wf.glob("*.y*ml")))
    act_dir = base_root / ".github/actions"
    if act_dir.exists() or act_dir.is_symlink():
        safe_act = assert_confined_path(act_dir, base_root, label="actions directory")
        if safe_act.is_dir():
            files.extend(sorted(safe_act.glob("*/action.y*ml")))
    found: list[str] = []
    for path in files:
        if not (path.exists() or path.is_symlink()):
            continue
        safe_path = assert_confined_path(path, base_root, label="workflow file")
        if not safe_path.is_file():
            continue
        rel = safe_path.relative_to(base_root).as_posix()
        for ref in USES_RE.findall(safe_path.read_text(encoding="utf-8")):
            if not ref.startswith("./") and not PINNED_RE.match(ref):
                found.append(f"{rel}: {ref}")
    return found


def inventory_problems(config: WorkspaceConfig, check_github_stale_fn=None) -> list[str]:
    """Validate cross-file consistency across config, Release Please, and GitHub workflows."""
    errors: list[str] = []
    if config.publication.strategy == "reviewed-pr" and not config.publication.bot.login.strip():
        errors.append("publication.bot.login is required when publication.strategy is 'reviewed-pr'")

    if config.publication.release_provider == "release-please":
        rp_path = config.root / "release-please-config.json"
        if rp_path.exists() or rp_path.is_symlink():
            safe_rp = assert_confined_path(rp_path, config.root, label="release-please config")
            if safe_rp.is_file():
                rp = load_json(safe_rp)
                by_path = {pkg.path: pkg for pkg in config.packages.values()}
                for path, entry in sorted((rp.get("packages") or {}).items()):
                    if path not in by_path or entry.get("component") != by_path[path].component:
                        errors.append(
                            f"release-please-config.json package {path!r} does not match any package with component "
                            f"{entry.get('component')!r}"
                        )

    if config.publication.require_pinned_actions:
        errors += [f"Action not pinned to a 40-character SHA: {ref}" for ref in unpinned_actions(config.root)]

    if check_github_stale_fn is not None and not errors:
        try:
            errors += [f"Stale generated GitHub file (run `spmcast sync`): {p}" for p in check_github_stale_fn(config)]
        except ValueError as error:
            errors.append(str(error))

    return errors
