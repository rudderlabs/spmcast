"""Generic importer for bringing existing standalone SwiftPM repositories into a spmcast workspace."""
from __future__ import annotations

from fnmatch import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from .config import WorkspaceConfig, load_config, save_raw_config
from .git_utils import SEMVER_RE, assert_confined_path, git, git_probe, run, write_json
from .policy import sync_dependency_policy, sync_shared_markers
from .swiftpm import (
    PLATFORM_RE,
    TOOLS_RE,
    dump_package,
    extract_canonical_dependencies,
    extract_swift_settings,
    package_identity_from_url,
    parse_dumped_platform,
    quote,
    render_requirement,
)

IMPORT_MODES = ("history", "snapshot")
REMOVE_PATTERNS = (
    "Package.swift",
    "Package@swift-*.swift",
    "Package.resolved",
    ".swiftpm",
    ".github",
    "LICENSE",
    "LICENSE.md",
    "CODEOWNERS",
    "*.xcodeproj",
    "*.xcworkspace",
)
NON_CODE_PATTERNS = ("*.md", "LICENSE*", "CODEOWNERS", ".github/*", "docs/*", ".gitignore")
MANIFEST_PATTERNS = ("Package.swift", "Package@swift-*.swift")
SEMANTIC_KEYS = ("products", "targets", "dependencies", "platforms", "toolsVersion")
LOCAL_PACKAGE_RE = re.compile(r'(isa = XCLocalSwiftPackageReference;\s*relativePath = )("?)([^";\n]*)\2;')
LOCAL_COMMENT_RE = re.compile(r'(XCLocalSwiftPackageReference ")([^"]*)(")')
PACKAGE_URL_RE = re.compile(r'\.package\(\s*url:\s*"([^"]+)"')
ROOT_PLATFORMS_RE = re.compile(r"^(\s*platforms:\s*\[)([^\]\n]*)(\],?)$", re.M)
ROOT_PLATFORM_RE = re.compile(r"\.(iOS|macOS|macCatalyst|tvOS|watchOS|visionOS)\(\.v([0-9]+)(?:_([0-9]+))?\)")
SECTIONS = ("products", "dependencies", "targets")


def _tools_short(value: str) -> str:
    return value[:-2] if value.count(".") == 2 and value.endswith(".0") else value


def _resource_expr(resource: dict[str, Any]) -> str:
    kind = next(iter(resource["rule"]))
    if kind not in ("process", "copy") or resource["rule"][kind]:
        raise ValueError(f"Unsupported resource rule for {resource['path']}: use process or copy")
    return f".{kind}({quote(resource['path'])})"


def _target_lines(
    name: str,
    deps: list[str],
    path: str,
    *,
    test: bool = False,
    resources: list[str] = (),
    exclude: list[str] = (),
    swift_settings: list[str] = (),
) -> list[str]:
    call = ".testTarget(" if test else ".target("
    parts = [f"name: {quote(name)}", f"dependencies: [{', '.join(deps)}]", f"path: {quote(path)}"]
    if exclude:
        parts.append(f"exclude: [{', '.join(quote(e) for e in exclude)}]")
    if resources:
        parts.append(f"resources: [{', '.join(resources)}]")
    if swift_settings:
        parts.append(f"swiftSettings: [{', '.join(swift_settings)}]")
    pad = " " * len(call)
    return [call + parts[0] + ","] + [pad + p + "," for p in parts[1:-1]] + [pad + parts[-1] + "),"]


def _merge_root_platforms(text: str, platforms: list[str]) -> str:
    match = ROOT_PLATFORMS_RE.search(text)
    if not match or not platforms:
        return text
    current = {m[1]: (m[1], int(m[2]), int(m[3] or 0)) for m in ROOT_PLATFORM_RE.finditer(match[2])}
    for value in platforms:
        parsed = PLATFORM_RE.fullmatch(value)
        if not parsed:
            raise ValueError(f"Invalid platform {value!r}")
        item = (parsed[1], int(parsed[2]), int(parsed[3] or 0))
        if item[0] not in current or item[1:] > current[item[0]][1:]:
            current[item[0]] = item
    order = ["iOS", "macOS", "macCatalyst", "tvOS", "watchOS", "visionOS"]
    rendered = [
        f".{name}(.v{maj}{'_' + str(minor) if minor else ''})"
        for name, maj, minor in sorted(current.values(), key=lambda p: order.index(p[0]))
    ]
    return text[: match.start(2)] + ", ".join(rendered) + text[match.end(2) :]


def _code_part(line: str) -> str:
    code = line.rstrip()
    comment = code.find("//", code.rfind('"') + 1)
    return code[:comment].rstrip() if comment >= 0 else code


def insert_into_root_manifest(root: Path, lines: dict[str, list[str]], platforms: list[str]) -> str:
    manifest_path = root / "Package.swift"
    if manifest_path.exists() or manifest_path.is_symlink():
        manifest_path = assert_confined_path(manifest_path, root, label="Package.swift")
    if not manifest_path.is_file():
        raise ValueError(f"Missing root Package.swift at {manifest_path}")
    text = _merge_root_platforms(manifest_path.read_text(encoding="utf-8"), platforms)
    existing_urls = {package_identity_from_url(u) for u in PACKAGE_URL_RE.findall(text)}
    filtered_deps = [
        line
        for line in lines.get("dependencies", [])
        if (m := PACKAGE_URL_RE.search(line)) and package_identity_from_url(m[1]) not in existing_urls
    ]
    lines = {**lines, "dependencies": filtered_deps}

    rows = text.split("\n")
    for section in SECTIONS:
        new_lines = lines.get(section)
        if not new_lines:
            continue
        markers = [f"// @spmcast-{section}", f"// @packages-{section}", f"// @integrations-{section}"]
        found = [i for i, row in enumerate(rows) if row.strip() in markers]
        if len(found) != 1:
            raise ValueError(f"Package.swift needs exactly one `// @spmcast-{section}` anchor comment")
        anchor_idx = found[0]
        indent = rows[anchor_idx][: len(rows[anchor_idx]) - len(rows[anchor_idx].lstrip())]
        close_idx = next((i for i in range(anchor_idx + 1, len(rows)) if rows[i].strip().startswith("]")), None)
        if close_idx is None:
            raise ValueError(f"No closing `]` after anchor for {section}")
        prev = max((i for i in range(close_idx) if rows[i].strip() and not rows[i].strip().startswith("//")), default=None)
        if prev is not None:
            code = _code_part(rows[prev])
            if code and not code.endswith((",", "[", "(")):
                rows[prev] = code + "," + rows[prev].rstrip()[len(code) :]
        rows[close_idx:close_idx] = [indent + row for row in new_lines]
    return "\n".join(rows)


def _describe_imported(
    config: WorkspaceConfig,
    dump_data: dict[str, Any],
    key: str,
    dest: str,
    repository: str,
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    if dump_data.get("swiftLanguageVersions"):
        raise ValueError(
            f"Imported package declares swiftLanguageVersions ({dump_data['swiftLanguageVersions']}), "
            "which is not supported for automatic import"
        )
    libraries = [p for p in dump_data.get("products", []) if "library" in p.get("type", {})]
    if not libraries:
        raise ValueError("Imported package defines no library products")
    targets_by_name = {t["name"]: t for t in dump_data.get("targets", [])}
    regular_targets = [t["name"] for t in dump_data.get("targets", []) if t.get("type") == "regular"]
    if not regular_targets:
        raise ValueError("Imported package defines no regular Swift targets")

    vendors = extract_canonical_dependencies(dump_data)
    # Match any dependency that points to another package already in this monorepo.
    internal_by_identity = {
        pkg.package_identity(config.repository.host, config.repository.owner): pkg
        for pkg in config.packages.values()
    }
    policies: dict[str, dict[str, Any]] = {}
    external_identities: dict[str, tuple[str, dict[str, Any]]] = {}
    for identity in list(vendors):
        if identity in internal_by_identity:
            internal_pkg = internal_by_identity[identity]
            external_identities[identity] = (internal_pkg.key, vendors.pop(identity)["requirement"])

    def library_type(product_entry: dict[str, Any]) -> str | None:
        raw_lib = (product_entry.get("type") or {}).get("library") or []
        if not raw_lib or raw_lib[0] == "automatic":
            return None
        if raw_lib[0] in ("static", "dynamic"):
            return str(raw_lib[0])
        raise ValueError(f"Unsupported library product type on {product_entry['name']}: {raw_lib!r}")

    def translate_deps(target_entry: dict[str, Any]) -> list[str]:
        rendered: list[str] = []
        for dep in target_entry.get("dependencies", []):
            if "product" in dep:
                items = dep["product"]
                if len(items) > 2 and items[2] is not None:
                    raise ValueError(
                        f"Product dependency moduleAliases on {target_entry['name']} ({items[0]}) are not supported"
                    )
                if len(items) > 3 and items[3] is not None:
                    raise ValueError(
                        f"Conditional product dependency on {target_entry['name']} ({items[0]}) is not supported"
                    )
                product_name, pkg_id = items[:2]
                id_lower = str(pkg_id).lower()
                if id_lower in external_identities:
                    dep_key, req = external_identities[id_lower]
                    dep_pkg = config.package(dep_key)
                    # Map external product to its target in the monorepo.
                    matched_target = next(
                        (p.targets[0] for p in dep_pkg.products if p.name == product_name),
                        dep_pkg.primary_target,
                    )
                    policies[matched_target] = {
                        "mode": "external",
                        "package": dep_key,
                        **({"product": product_name} if product_name != matched_target else {}),
                        "requirement": req,
                    }
                    rendered.append(quote(matched_target))
                else:
                    rendered.append(f".product(name: {quote(product_name)}, package: {quote(pkg_id)})")
            else:
                raw_items = dep.get("target") or dep.get("byName")
                if not raw_items:
                    raise ValueError(f"Unsupported dependency on {target_entry['name']}: {dep!r}")
                if len(raw_items) > 1 and raw_items[1] is not None:
                    raise ValueError(
                        f"Conditional target dependency on {target_entry['name']} ({raw_items[0]}) is not supported"
                    )
                rendered.append(quote(raw_items[0]))
        return rendered

    product_specs_raw: list[dict[str, Any]] = []
    product_lines: list[str] = []
    for prod in libraries:
        ltype = library_type(prod)
        type_expr = f", type: .{ltype}" if ltype else ""
        product_lines.append(
            f".library(name: {quote(prod['name'])}{type_expr}, targets: [{', '.join(quote(t) for t in prod['targets'])}]),"
        )
        spec: dict[str, Any] = {"name": prod["name"], "targets": list(prod["targets"])}
        if ltype:
            spec["libraryType"] = ltype
        product_specs_raw.append(spec)

    lines: dict[str, list[str]] = {
        "products": product_lines,
        "dependencies": [
            f".package(url: {quote(v['url'])}, {render_requirement(v['requirement'])}),"
            for _, v in sorted(vendors.items())
        ],
        "targets": [],
    }
    resources_map: dict[str, list[str]] = {}
    ordered_targets = regular_targets + [
        t["name"] for t in dump_data.get("targets", []) if t.get("type") == "test"
    ]
    for name in ordered_targets:
        entry = targets_by_name[name]
        is_test = entry.get("type") == "test"
        if entry.get("sources") is not None:
            raise ValueError(f"Explicit target sources on {name!r} are not supported for automatic import")
        if entry.get("pluginUsages") or entry.get("plugins"):
            raise ValueError(f"Target plugins on {name!r} are not supported for automatic import")
        relative = entry.get("path") or f"{'Tests' if is_test else 'Sources'}/{name}"
        res_exprs = [_resource_expr(r) for r in entry.get("resources") or []]
        swift_settings = extract_swift_settings(entry)
        if not is_test and entry.get("resources"):
            resources_map[name] = [r["path"] for r in entry["resources"]]
        lines["targets"] += _target_lines(
            name,
            translate_deps(entry),
            f"{dest}/{relative}",
            test=is_test,
            resources=res_exprs,
            exclude=entry.get("exclude") or [],
            swift_settings=swift_settings,
        )

    platforms = [parse_dumped_platform(p) for p in dump_data.get("platforms", [])]
    tools = _tools_short(dump_data["toolsVersion"]["_version"])
    if not TOOLS_RE.fullmatch(tools):
        raise ValueError(f"Unsupported Swift tools version: {tools!r}")

    entry: dict[str, Any] = {
        "path": dest,
        "repository": repository,
        "component": key,
        "toolsVersion": tools,
        "platforms": platforms,
        "policies": policies,
    }
    if (
        len(product_specs_raw) == 1
        and len(regular_targets) == 1
        and product_specs_raw[0]["name"] == regular_targets[0]
        and "libraryType" not in product_specs_raw[0]
    ):
        entry["target"] = regular_targets[0]
    else:
        entry["products"] = product_specs_raw
        entry["targets"] = regular_targets
    if resources_map:
        entry["resources"] = (
            next(iter(resources_map.values()))
            if len(regular_targets) == 1 and regular_targets[0] in resources_map
            else resources_map
        )
    return lines, entry


def _resolve_ref(clone: Path, ref: str) -> str:
    for candidate in (f"refs/remotes/origin/{ref}", ref):
        result = git_probe(clone, "rev-parse", "--quiet", "--verify", f"{candidate}^{{commit}}")
        if result.returncode == 0:
            return result.stdout.strip()
    raise ValueError(f"Ref {ref!r} not found in source repository")


def _manifest_semantics(clone: Path, sha: str, temp: Path) -> dict[str, Any]:
    folder = temp / f"sem-{sha[:12]}"
    folder.mkdir(exist_ok=True)
    for name in git(clone, "ls-tree", "--name-only", sha).splitlines():
        if any(fnmatch(name, pat) for pat in MANIFEST_PATTERNS):
            (folder / name).write_text(git(clone, "show", f"{sha}:{name}") + "\n", encoding="utf-8")
    data = dump_package(folder, isolated=True)
    return {k: data.get(k) for k in SEMANTIC_KEYS}


def _check_non_code_ref(clone: Path, tag: str, tag_sha: str, ref: str, commit_sha: str, temp: Path) -> list[str]:
    if git_probe(clone, "merge-base", "--is-ancestor", tag_sha, commit_sha).returncode != 0:
        raise ValueError(f"Tag {tag} is not an ancestor of {ref} ({commit_sha})")
    changed = [p for p in git(clone, "diff", "--no-renames", "--name-only", "-z", tag_sha, commit_sha).split("\0") if p]
    manifests = [p for p in changed if any(fnmatch(p, m) for m in MANIFEST_PATTERNS)]
    code = [
        p
        for p in changed
        if p not in manifests and (p.startswith("Sources/") or not any(fnmatch(p, pat) for pat in NON_CODE_PATTERNS))
    ]
    if manifests and _manifest_semantics(clone, tag_sha, temp) != _manifest_semantics(clone, commit_sha, temp):
        code += [f"{p} (manifest semantics changed)" for p in manifests]
    if code:
        raise ValueError(f"{ref} ({commit_sha}) changes code since {tag}: " + ", ".join(sorted(code)))
    return sorted(changed)


def _normalize_dest_path(root: Path, dest_path: str) -> str:
    raw = Path(dest_path)
    if raw.is_absolute() or ".." in raw.parts or not dest_path.strip():
        raise ValueError(f"Import destination must be a relative path inside the workspace: {dest_path!r}")
    resolved_root = root.resolve()
    current = resolved_root
    for part in raw.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Import destination traverses a symlink: {dest_path!r}")
    resolved_dest = (resolved_root / raw).resolve()
    if resolved_dest == resolved_root or not resolved_dest.is_relative_to(resolved_root):
        raise ValueError(f"Import destination escapes workspace root: {dest_path!r}")
    return resolved_dest.relative_to(resolved_root).as_posix()


def _reject_git_symlinks(repo: Path, tree_ref: str, *, prefix: str | None = None) -> None:
    """Fail if the Git tree at `tree_ref` (optionally under `prefix`) contains any symlink entry (mode 120000)."""
    cmd = ["ls-tree", "-r", "-z", tree_ref]
    if prefix:
        cmd += ["--", prefix]
    raw = git(repo, *cmd)
    symlinks: list[str] = []
    for record in raw.split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode = meta.split(" ", 1)[0]
        if mode == "120000":
            symlinks.append(path)
    if symlinks:
        raise ValueError(
            "Imported repository contains symlink(s), which are not allowed: " + ", ".join(sorted(symlinks)[:10])
        )


def _reject_tree_symlinks(directory: Path, workspace_root: Path) -> None:
    assert_confined_path(directory, workspace_root, label="import destination")
    for item in sorted(directory.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"Imported tree contains symlink, which is not allowed: {item}")


def import_repository(
    config: WorkspaceConfig,
    *,
    source_repo: str,
    tag: str,
    key: str,
    dest_path: str,
    mode: str = "snapshot",
    ref: str | None = None,
) -> dict[str, Any]:
    """Import an existing standalone SwiftPM repository at `tag` into the monorepo without committing."""
    if mode not in IMPORT_MODES:
        raise ValueError(f"mode must be one of {IMPORT_MODES}")
    if not SEMVER_RE.fullmatch(tag):
        raise ValueError(f"tag must be X.Y.Z, got {tag!r}")
    dest_path = _normalize_dest_path(config.root, dest_path)
    if key in config.packages or (config.root / dest_path).exists():
        raise ValueError(f"Package {key!r} or destination {dest_path!r} already exists")
    if key not in config.allowlist:
        raise ValueError(f"Add {key!r} to the allowlist before importing")
    if git(config.root, "status", "--porcelain"):
        raise ValueError("Start import from a clean working tree")

    repository = config.allowlist[key]
    clone_source = (
        source_repo
        if "/" in source_repo or ":" in source_repo
        else f"https://{config.repository.host}/{config.repository.owner}/{source_repo}.git"
    )

    with tempfile.TemporaryDirectory(prefix="spmcast-import-") as temp_str:
        temp = Path(temp_str)
        clone = temp / "source"
        run(["git", "clone", "--quiet", "--no-local", "--", clone_source, clone])
        if git(clone, "tag", "--list", tag).splitlines() != [tag]:
            raise ValueError(f"Tag {tag!r} not found in {clone_source}")
        tag_sha = git(clone, "rev-parse", f"refs/tags/{tag}^{{commit}}")
        commit_sha = _resolve_ref(clone, ref) if ref else tag_sha
        non_code = _check_non_code_ref(clone, tag, tag_sha, ref, commit_sha, temp) if ref else []

        legacy_tags: list[str] = []
        rewritten_sha: str | None = None
        if mode == "history":
            _reject_git_symlinks(clone, commit_sha)
            git(clone, "filter-repo", "--quiet", "--to-subdirectory-filter", dest_path, "--tag-rename", f":legacy/{key}/")
            commit_map = dict(
                line.split()[:2] for line in (clone / ".git/filter-repo/commit-map").read_text().splitlines()[1:]
            )
            rewritten_sha = commit_map[commit_sha]
            _reject_git_symlinks(clone, rewritten_sha, prefix=dest_path)
            git(clone, "branch", f"import/{key}", rewritten_sha)
            git(clone, "checkout", "--quiet", f"import/{key}")
            legacy_tags = git(clone, "tag", "--list", f"legacy/{key}/*").splitlines()
            checkout = clone / dest_path
        else:
            _reject_git_symlinks(clone, commit_sha)
            git(clone, "checkout", "--quiet", "--detach", commit_sha)
            checkout = clone

        lines, entry = _describe_imported(config, dump_package(checkout, isolated=True), key, dest_path, repository)
        updated_manifest = insert_into_root_manifest(config.root, lines, entry["platforms"])

        if mode == "history":
            assert rewritten_sha is not None
            git(config.root, "fetch", "--quiet", "--no-tags", clone, f"refs/heads/import/{key}")
            if legacy_tags:
                git(
                    config.root,
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    clone,
                    f"refs/tags/legacy/{key}/*:refs/tags/legacy/{key}/*",
                )
                present = set(git(config.root, "tag", "--list", f"legacy/{key}/*").splitlines())
                missing_tags = sorted(set(legacy_tags) - present)
                if missing_tags:
                    raise RuntimeError(f"Failed to fetch legacy tags into monorepo: {', '.join(missing_tags)}")
            if git(config.root, "rev-parse", "--verify", f"{rewritten_sha}^{{commit}}") != rewritten_sha:
                raise RuntimeError(f"Rewritten import commit {rewritten_sha} was not fetched into monorepo")
            git(config.root, "merge", "--quiet", "--no-ff", "--no-commit", "--allow-unrelated-histories", rewritten_sha)
            if git(config.root, "diff", "--name-only", rewritten_sha, "--", dest_path):
                raise RuntimeError(f"Merged tree under {dest_path} differs from rewritten import commit {rewritten_sha}")
        else:
            for relative in git(clone, "ls-files", "-z").split("\0"):
                if relative:
                    src = clone / relative
                    if src.is_symlink():
                        raise ValueError(f"Imported repository contains symlink, which is not allowed: {relative}")
                    target = config.root / dest_path / relative
                    assert_confined_path(target, config.root, label="import destination")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target, follow_symlinks=False)

    pkg_dir = config.root / dest_path
    _reject_tree_symlinks(pkg_dir, config.root)
    removed: list[str] = []
    for path in sorted({p for pat in REMOVE_PATTERNS for p in pkg_dir.glob(pat)}):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
        removed.append(path.relative_to(pkg_dir).as_posix())

    version_file = assert_confined_path(pkg_dir / "version.txt", config.root, label="import version.txt")
    version_file.write_text(tag + "\n", encoding="utf-8")
    changelog_file = assert_confined_path(pkg_dir / "CHANGELOG.md", config.root, label="import CHANGELOG.md")
    if not changelog_file.exists():
        releases_url = f"https://{config.repository.host}/{config.full_repository(key)}/releases"
        changelog_file.write_text(
            f"# Changelog\n\n## {tag} and earlier\n\nReleases up to {tag} are listed at {releases_url}.\n",
            encoding="utf-8",
        )
    readme_file = assert_confined_path(pkg_dir / "README.md", config.root, label="import README.md")
    if not readme_file.exists():
        readme_file.write_text(f"# {key}\n\nImported from {repository} {tag}.\n", encoding="utf-8")

    manifest_file = assert_confined_path(config.root / "Package.swift", config.root, label="Package.swift")
    manifest_file.write_text(updated_manifest, encoding="utf-8")
    cfg_file = assert_confined_path(config.config_path, config.root, label="configuration")
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    raw["packages"][key] = entry
    save_raw_config(config, raw)

    reloaded = load_config(config.root, config.config_path)
    sync_dependency_policy(reloaded)
    sync_shared_markers(reloaded)
    git(config.root, "add", "--all")

    return {
        "package": key,
        "mode": mode,
        "source": clone_source,
        "tag": tag,
        "sha": commit_sha,
        "path": dest_path,
        "repository": repository,
        "nonCode": non_code,
        "removed": removed,
        "legacyTags": legacy_tags,
    }
