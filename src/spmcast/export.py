"""Deterministic standalone SwiftPM package export with SHA-256 provenance."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any

from . import __version__
from .config import PackageConfig, PolicySpec, WorkspaceConfig
from .git_utils import SEMVER_RE, anonymous_env, assert_confined_path, file_hashes, git, load_json, write_json
from .policy import check_dependency_markers
from .swiftpm import (
    RESOURCE_RULES,
    describe_package,
    dump_package,
    extract_swift_settings,
    format_platforms,
    render_package_swift,
    render_requirement,
    strip_imports,
    wide_access_lines,
)

TRANSFORMS = ("copy", "vendored-strip-import", "vendored-target", "generated")


def resolve_closure(
    owned_targets: tuple[str, ...],
    graph_targets: dict[str, dict[str, Any]],
    policies: dict[str, PolicySpec],
) -> list[str]:
    """Walk the SwiftPM target graph from `owned_targets`, enforcing explicit export policies."""
    owned_set = set(owned_targets)
    result: list[str] = []

    def visit(current: str, stack: list[str]) -> None:
        if current in stack:
            raise ValueError(f"Target dependency cycle detected involving {current}")
        if current in result:
            return
        if current not in graph_targets:
            raise ValueError(f"Target {current!r} not found in SwiftPM graph")
        if current not in owned_set:
            policy = policies.get(current)
            if policy is None or policy.mode not in ("vendor", "external"):
                raise ValueError(f"Missing or rejected publication policy for target: {current}")
            if policy.mode == "external":
                result.append(current)
                return
        for dep in graph_targets[current].get("target_dependencies", []):
            visit(dep, stack + [current])
        result.append(current)

    for target in owned_targets:
        visit(target, [])

    non_owned = set(result) - owned_set
    if set(policies) != non_owned:
        extra = sorted(set(policies) - non_owned)
        missing = sorted(non_owned - set(policies))
        raise ValueError(
            f"Publication policies differ from SwiftPM target graph (extra={extra}, missing={missing})"
        )
    return result


def _verify_version_checks(config: WorkspaceConfig, pkg: PackageConfig, version: str, preview: bool) -> None:
    vc = pkg.version_check
    if vc.version_file:
        vf_path = config.root / pkg.path / vc.version_file
        if vf_path.exists() or vf_path.is_symlink():
            safe_vf = _assert_safe_source_path(vf_path, config.root / pkg.path, config.root, label="version file")
            actual = safe_vf.read_text(encoding="utf-8").strip()
            if actual != version:
                raise ValueError(f"{pkg.key}: requested version {version} differs from {vc.version_file} ({actual})")
        elif vc.version_file != "version.txt":
            raise ValueError(f"{pkg.key}: configured versionFile {vc.version_file} does not exist")

    should_check_rp = vc.check_release_please_manifest
    if should_check_rp is None:
        should_check_rp = config.publication.release_provider == "release-please"
    if not preview and should_check_rp:
        manifest_path = config.root / ".release-please-manifest.json"
        if manifest_path.exists() or manifest_path.is_symlink():
            safe_manifest = assert_confined_path(manifest_path, config.root, label="release-please manifest")
        else:
            raise ValueError("Missing .release-please-manifest.json")
        if not safe_manifest.is_file():
            raise ValueError("Missing .release-please-manifest.json")
        manifest_ver = load_json(safe_manifest).get(pkg.path)
        if manifest_ver != version:
            raise ValueError(
                f"{pkg.key}: .release-please-manifest.json version ({manifest_ver!r}) differs from {version!r}"
            )

    if vc.swift_version_file:
        sv_path = config.root / pkg.path / vc.swift_version_file
        if sv_path.exists() or sv_path.is_symlink():
            safe_sv = _assert_safe_source_path(sv_path, config.root / pkg.path, config.root, label="swift version file")
        else:
            raise ValueError(f"{pkg.key}: configured swiftVersionFile {vc.swift_version_file} does not exist")
        if not safe_sv.is_file():
            raise ValueError(f"{pkg.key}: configured swiftVersionFile {vc.swift_version_file} does not exist")
        expected_snippet = vc.swift_version_pattern.format(version=version)
        if expected_snippet not in safe_sv.read_text(encoding="utf-8"):
            raise ValueError(f"{pkg.key}: {vc.swift_version_file} does not contain {expected_snippet!r}")


def _assert_safe_source_path(
    source: Path,
    allowed_root: Path,
    workspace_root: Path,
    label: str = "file",
) -> Path:
    """Reject symlinks anywhere between `source` and `workspace_root`, and any escape outside `allowed_root`."""
    assert_confined_path(source, workspace_root, label=label)
    return assert_confined_path(source, allowed_root, label=label)


def _assert_supported_target_manifest(target_name: str, declared_target: dict[str, Any]) -> None:
    if declared_target.get("sources") is not None:
        raise ValueError(f"Explicit target sources on {target_name!r} are not supported for export")
    if declared_target.get("pluginUsages") or declared_target.get("plugins"):
        raise ValueError(f"Target plugins on {target_name!r} are not supported for export")
    for dep in declared_target.get("dependencies") or []:
        for kind, items in dep.items():
            if isinstance(items, list):
                if kind == "product" and len(items) > 2 and items[2] is not None:
                    raise ValueError(
                        f"Product dependency moduleAliases on target {target_name!r} ({dep}) are not supported for export"
                    )
                cond = items[3] if kind == "product" and len(items) > 3 else (items[1] if len(items) > 1 else None)
                if cond is not None:
                    raise ValueError(
                        f"Conditional dependency on target {target_name!r} ({dep}) is not supported for export"
                    )


def _copy_target_resources(
    *,
    root: Path,
    destination: Path,
    pkg: PackageConfig,
    target_name: str,
    entry: dict[str, Any],
    declared_target: dict[str, Any],
    copied: list[dict[str, Any]],
) -> list[str]:
    rules = {Path(r["path"]).as_posix(): r["rule"] for r in declared_target.get("resources") or []}
    declared = list(pkg.resources.get(target_name, ()))
    if sorted(declared) != sorted(rules):
        raise ValueError(
            f"{pkg.key}/{target_name}: resources {sorted(rules)} differ from explicit config inventory {sorted(declared)}"
        )
    base = root / entry["path"]
    rendered_resources: list[str] = []
    for relative in declared:
        if rules[relative] not in RESOURCE_RULES:
            raise ValueError(f"Unsupported resource rule for {target_name}/{relative}: {rules[relative]}")
        source = base / relative
        _assert_safe_source_path(source, base, root, label="resource")
        if source.is_dir():
            items = sorted(p for p in source.rglob("*") if not p.is_dir() or p.is_symlink())
        else:
            items = [source]
        for item in items:
            _assert_safe_source_path(item, base, root, label="resource")
            if not item.is_file():
                continue
            output = Path("Sources") / target_name / item.relative_to(base)
            (destination / output).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, destination / output)
            copied.append(
                {
                    "source": item.relative_to(root).as_posix(),
                    "output": output.as_posix(),
                    "transform": "copy",
                }
            )
        rule_kind = next(iter(rules[relative]))
        rendered_resources.append(f'.{rule_kind}("{relative}")')
    return rendered_resources


def export_package(
    config: WorkspaceConfig,
    key: str,
    version: str,
    destination: Path,
    *,
    preview: bool = False,
    allow_dirty: bool = False,
) -> dict[str, Any]:
    """Export one package from the monorepo into an empty destination directory with provenance."""
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Releases accept stable X.Y.Z versions only, got {version!r}")

    pkg = config.package(key)
    _verify_version_checks(config, pkg, version, preview=preview)
    tools, platform_args = format_platforms(pkg.platforms, pkg.tools_version)

    # A manifest can read the process environment. Keep job-specific inputs
    # out of both SwiftPM commands so a fresh export uses the same settings.
    keys = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "DEVELOPER_DIR", "SDKROOT", "TOOLCHAINS")
    manifest_env = anonymous_env({k: os.environ[k] for k in keys if k in os.environ})
    dump_data = dump_package(config.root, env=manifest_env)
    if dump_data.get("swiftLanguageVersions"):
        raise ValueError(
            f"Root Package.swift declares swiftLanguageVersions ({dump_data['swiftLanguageVersions']}), "
            "which is not supported for automatic export"
        )
    check_dependency_markers(config, check=True, dump_data=dump_data)

    if not allow_dirty and git(config.root, "status", "--porcelain"):
        raise ValueError("Working tree is dirty; commit changes before exporting an auditable release")

    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"Export destination must be empty: {destination}")

    graph_targets = describe_package(config.root, env=manifest_env)
    declared_targets = {t["name"]: t for t in dump_data.get("targets", [])}
    for owned in pkg.targets:
        if owned in declared_targets:
            _assert_supported_target_manifest(owned, declared_targets[owned])
    selected = resolve_closure(pkg.targets, graph_targets, pkg.policies)
    owned_set = set(pkg.targets)
    vendored_names = [n for n in selected if n in pkg.policies and pkg.policies[n].mode == "vendor"]
    multi_target = len(pkg.targets) > 1

    destination.mkdir(parents=True, exist_ok=True)
    copied: list[dict[str, Any]] = []

    # Collect package-level external dependencies (deduplicated by package identity).
    external_package_lines: dict[str, str] = {}
    external_target_map: dict[str, tuple[str, str]] = {}

    for name in selected:
        policy = pkg.policies.get(name)
        if policy and policy.mode == "external":
            assert policy.package is not None and policy.requirement is not None
            dep_pkg = config.package(policy.package)
            dep_url = config.package_url(policy.package)
            dep_identity = dep_pkg.package_identity(config.repository.host, config.repository.owner)
            dep_line = f'.package(url: "{dep_url}", {render_requirement(policy.requirement)})'
            if dep_identity in external_package_lines and external_package_lines[dep_identity] != dep_line:
                raise ValueError(f"{key}: conflicting requirements for external package {policy.package}")
            external_package_lines[dep_identity] = dep_line
            external_target_map[name] = (policy.product or name, dep_identity)

    vendor_by_identity: dict[str, list[dict[str, Any]]] = {}
    for vendor in pkg.vendors:
        vendor_by_identity.setdefault(vendor["identity"], []).append(vendor)
    for identity, items in sorted(vendor_by_identity.items()):
        external_package_lines[identity] = (
            f'.package(url: "{items[0]["url"]}", {render_requirement(items[0]["requirement"])})'
        )
    vendor_product_to_identity = {
        v["product"]: v["identity"] for items in vendor_by_identity.values() for v in items
    }

    # Copy sources & resources and construct target definitions for Package.swift.
    target_specs: list[dict[str, Any]] = []

    # Validate all non-external targets in the closure.
    all_vendor_products_seen: set[str] = set()
    vendored_set = set(vendored_names)
    for name in selected:
        policy = pkg.policies.get(name)
        if policy and policy.mode == "external":
            continue
        entry = graph_targets[name]
        declared = declared_targets[name]
        _assert_supported_target_manifest(name, declared)
        if entry.get("type") != "library" or entry.get("module_type") != "SwiftTarget":
            raise ValueError(f"Unsupported target shape: {name} (type={entry.get('type')}, module={entry.get('module_type')})")
        entry_vendors = entry.get("product_dependencies", [])
        if name in owned_set:
            all_vendor_products_seen.update(entry_vendors)
        else:
            if entry.get("resources") or entry_vendors:
                raise ValueError(f"Vendored target {name!r} must contain Swift source only (no resources or vendor deps)")
            if declared.get("settings") or declared.get("exclude"):
                raise ValueError(f"Vendored target {name!r} must not declare custom settings or exclude rules")
            non_vendor_deps = [d for d in entry.get("target_dependencies", []) if d not in vendored_set]
            if non_vendor_deps:
                raise ValueError(
                    f"Vendored target {name!r} may depend only on other vendored targets, not {', '.join(non_vendor_deps)}"
                )

    if all_vendor_products_seen != set(pkg.vendor_products):
        raise ValueError(
            f"{key}: external vendor products {sorted(all_vendor_products_seen)} differ from inventory "
            f"{sorted(pkg.vendor_products)}"
        )

    # Copy vendored targets:
    # - Single owned target: inline into Sources/<primaryTarget>/Vendored/<name>/ and strip imports.
    # - Multiple owned targets: emit separate non-product `.target(name: "<name>", path: "Sources/Vendored/<name>")`
    #   so all owned targets share `package`-scoped symbols cleanly.
    if multi_target:
        for vname in vendored_names:
            entry = graph_targets[vname]
            vbase = config.root / entry["path"]
            for relative in entry.get("sources", []):
                source = vbase / relative
                if source.suffix != ".swift":
                    raise ValueError(f"Unsupported non-Swift source file: {source}")
                _assert_safe_source_path(source, vbase, config.root, label="source")
                original = source.read_bytes().decode("utf-8")
                if wide_access_lines(original):
                    raise ValueError(f"Vendored code must use package/internal access, not public/open: {relative}")
                output = Path("Sources/Vendored") / vname / relative
                (destination / output).parent.mkdir(parents=True, exist_ok=True)
                (destination / output).write_bytes(original.encode("utf-8"))
                copied.append(
                    {
                        "source": source.relative_to(config.root).as_posix(),
                        "output": output.as_posix(),
                        "transform": "vendored-target",
                    }
                )
            v_deps = [
                f'"{dep}"'
                for dep in entry.get("target_dependencies", [])
                if dep in vendored_names
            ]
            target_specs.append({"name": vname, "dependencies": v_deps, "path": f"Sources/Vendored/{vname}"})

    for target_name in pkg.targets:
        entry = graph_targets[target_name]
        declared_target = declared_targets[target_name]
        tbase = config.root / entry["path"]
        for relative in entry.get("sources", []):
            source = tbase / relative
            if source.suffix != ".swift":
                raise ValueError(f"Unsupported non-Swift source file: {source}")
            _assert_safe_source_path(source, tbase, config.root, label="source")
            original = source.read_bytes().decode("utf-8")
            content = original if multi_target else strip_imports(original, vendored_names)
            output = Path("Sources") / target_name / relative
            (destination / output).parent.mkdir(parents=True, exist_ok=True)
            (destination / output).write_bytes(content.encode("utf-8"))
            transform = "copy" if content == original else "vendored-strip-import"
            copied.append(
                {
                    "source": source.relative_to(config.root).as_posix(),
                    "output": output.as_posix(),
                    "transform": transform,
                }
            )

        if not multi_target:
            for vname in vendored_names:
                ventry = graph_targets[vname]
                vbase = config.root / ventry["path"]
                for relative in ventry.get("sources", []):
                    source = vbase / relative
                    if source.suffix != ".swift":
                        raise ValueError(f"Unsupported non-Swift source file: {source}")
                    _assert_safe_source_path(source, vbase, config.root, label="source")
                    original = source.read_bytes().decode("utf-8")
                    if wide_access_lines(original):
                        raise ValueError(
                            f"Vendored code must use package/internal access, not public/open: {relative}"
                        )
                    content = strip_imports(original, vendored_names)
                    output = Path("Sources") / target_name / "Vendored" / vname / relative
                    (destination / output).parent.mkdir(parents=True, exist_ok=True)
                    (destination / output).write_bytes(content.encode("utf-8"))
                    copied.append(
                        {
                            "source": source.relative_to(config.root).as_posix(),
                            "output": output.as_posix(),
                            "transform": "vendored-strip-import",
                        }
                    )

        resources = _copy_target_resources(
            root=config.root,
            destination=destination,
            pkg=pkg,
            target_name=target_name,
            entry=entry,
            declared_target=declared_target,
            copied=copied,
        )
        swift_settings = extract_swift_settings(declared_target)

        # Build target dependencies list in deterministic order.
        t_deps: list[str] = []
        for dep in entry.get("target_dependencies", []):
            if dep in owned_set:
                t_deps.append(f'"{dep}"')
            elif dep in external_target_map:
                prod_name, pkg_id = external_target_map[dep]
                t_deps.append(f'.product(name: "{prod_name}", package: "{pkg_id}")')
            elif dep in vendored_names and multi_target:
                t_deps.append(f'"{dep}"')
        for vprod in sorted(entry.get("product_dependencies", [])):
            t_deps.append(f'.product(name: "{vprod}", package: "{vendor_product_to_identity[vprod]}")')

        target_specs.append(
            {
                "name": target_name,
                "dependencies": t_deps,
                "resources": resources,
                "swift_settings": swift_settings,
            }
        )

    package_name = str(pkg.raw.get("packageName") or pkg.products[0].name)
    manifest_text = render_package_swift(
        package_name=package_name,
        tools_version=tools,
        platform_args=platform_args,
        products=pkg.products,
        package_dependencies=[external_package_lines[k] for k in sorted(external_package_lines)],
        target_specs=target_specs,
        forbidden_substrings=(config.repository.name,),
    )
    (destination / "Package.swift").write_text(manifest_text, encoding="utf-8")

    # Package metadata files (README, CHANGELOG, LICENSE, VERSION, .gitignore, governance files).
    pkg_dir = config.root / pkg.path
    readme_src = pkg_dir / "README.md"
    if readme_src.exists() or readme_src.is_symlink():
        _assert_safe_source_path(readme_src, pkg_dir, config.root, label="metadata")
        readme_body = readme_src.read_text(encoding="utf-8").rstrip("\n") + "\n"
        if config.publication.include_readme_block:
            readme_body += config.render_template("README-block.md", key)
        (destination / "README.md").write_text(readme_body, encoding="utf-8")
        copied.append(
            {
                "source": readme_src.relative_to(config.root).as_posix(),
                "output": "README.md",
                "transform": "generated" if config.publication.include_readme_block else "copy",
            }
        )

    for src_path, allowed_root, out_name in (
        (pkg_dir / "CHANGELOG.md", pkg_dir, "CHANGELOG.md"),
        (config.root / "LICENSE", config.root, "LICENSE"),
    ):
        if src_path.exists() or src_path.is_symlink():
            _assert_safe_source_path(src_path, allowed_root, config.root, label="metadata")
            shutil.copyfile(src_path, destination / out_name)
            copied.append(
                {
                    "source": src_path.relative_to(config.root).as_posix(),
                    "output": out_name,
                    "transform": "copy",
                }
            )

    (destination / "VERSION").write_text(version + "\n", encoding="utf-8")
    (destination / ".gitignore").write_text(".build/\n.swiftpm/\nPackage.resolved\n.DS_Store\n", encoding="utf-8")

    if config.publication.include_contributing:
        (destination / "CONTRIBUTING.md").write_text(
            config.render_template("CONTRIBUTING.md", key), encoding="utf-8"
        )
    if config.publication.include_codeowners:
        (destination / ".github").mkdir(exist_ok=True)
        (destination / ".github/CODEOWNERS").write_text(
            config.render_template("CODEOWNERS", key), encoding="utf-8"
        )

    listed_outputs = {item["output"] for item in copied}
    all_hashes = file_hashes(destination)
    for rel_path in sorted(all_hashes):
        if rel_path not in listed_outputs:
            copied.append({"source": None, "output": rel_path, "transform": "generated"})

    source_sha = git(config.root, "rev-parse", "HEAD") if (config.root / ".git").exists() else "0" * 40
    provenance = {
        "schemaVersion": 1,
        "tool": "spmcast",
        "toolVersion": __version__,
        "package": key,
        "version": version,
        "sourceCommit": source_sha,
        "sourceRepository": config.repository.full_name,
        "products": [
            {"name": p.name, "targets": list(p.targets), **({"libraryType": p.library_type} if p.library_type else {})}
            for p in pkg.products
        ],
        "targetClosure": selected,
        "policies": {k: v.to_dict() for k, v in pkg.policies.items()},
        "copiedFiles": copied,
        "fileHashes": all_hashes,
    }
    write_json(destination / ".publication.json", provenance)
    return provenance
