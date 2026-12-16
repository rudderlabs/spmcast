"""SwiftPM inspection, Swift source lexing, and multi-target Package.swift rendering."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
from typing import Any

from .config import ProductSpec
from .git_utils import anonymous_env, isolated_env, run, swift_options

PLATFORM_RE = re.compile(r"(iOS|macOS|macCatalyst|tvOS|watchOS|visionOS) ([1-9][0-9]*)(?:\.([0-9]+))?\Z")
TOOLS_RE = re.compile(r"[1-9][0-9]*\.[0-9]+(?:\.[0-9]+)?\Z")
RESOURCE_RULES = ({"process": {}}, {"copy": {}})
PLATFORM_NAMES = {
    "ios": "iOS",
    "macos": "macOS",
    "maccatalyst": "macCatalyst",
    "tvos": "tvOS",
    "watchos": "watchOS",
    "visionos": "visionOS",
}
DESTINATIONS = {
    "iOS": "iOS",
    "macOS": "macOS",
    "macCatalyst": "macOS,variant=Mac Catalyst",
    "tvOS": "tvOS",
    "watchOS": "watchOS",
    "visionOS": "visionOS",
}

# Swift lexer regexes for comment/string-aware scanning.
LEXEME_RE = re.compile(r'//[^\n]*|/\*|(#*)("""|")')
BLOCK_RE = re.compile(r"/\*|\*/")
WIDE_ACCESS_RE = re.compile(
    r"(?<![\w`.])(?:public\b|open(?:\s*\(set\))?(?=\s+(?:@|(?:class|func|var|let|subscript|"
    r"static|final|override|required|convenience|dynamic|lazy|weak|unowned|nonisolated|"
    r"public|open|package|internal)\b)))"
)
IMPORT_KIND = r"(?:(?:typealias|struct|class|enum|protocol|let|var|func)[ \t]+)?"


def quote(value: str) -> str:
    return json.dumps(value)


def package_identity_from_url(location: str) -> str:
    name = location.rstrip("/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".git") else name


def _non_code_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted half-open `(start, end)` spans for all Swift comments and string literals."""
    spans: list[tuple[int, int]] = []
    index = 0
    while match := LEXEME_RE.search(text, index):
        if match[0] == "/*":
            depth, end = 1, match.end()
            while depth and (inner := BLOCK_RE.search(text, end)):
                depth += 1 if inner[0] == "/*" else -1
                end = inner.end()
            end = len(text) if depth else end
        elif match[0].startswith("//"):
            end = match.end()
        else:
            hashes, quote_str = match[1], match[2]
            closing = quote_str + hashes
            escape = "\\" + hashes
            end = match.end()
            while end < len(text):
                if text.startswith(closing, end):
                    end += len(closing)
                    break
                if text.startswith(escape, end):
                    end = min(len(text), end + len(escape) + 1)
                else:
                    end += 1
        spans.append((match.start(), end))
        index = end
    return spans


def code_only(text: str) -> str:
    """Replace comments and string literals with spaces while preserving line numbers."""
    parts: list[str] = []
    index = 0
    for start, end in _non_code_spans(text):
        parts.append(text[index:start])
        parts.append(re.sub(r"[^\n]", " ", text[start:end]))
        index = end
    return "".join(parts) + text[index:]


def wide_access_lines(text: str) -> list[int]:
    """Return 1-based line numbers of `public` or `open` declarations outside comments/strings."""
    code = code_only(text)
    return [code.count("\n", 0, match.start()) + 1 for match in WIDE_ACCESS_RE.finditer(code)]


IMPORT_CONT_TOKEN_RE = re.compile(
    r"(?:@\w+(?:\([^)\r\n]*\))?|public|package|internal|import|"
    r"typealias|struct|class|enum|protocol|let|var|func)\Z"
)


def _import_scan_mask(content: str, non_code: list[tuple[int, int]]) -> str:
    """Mask comments/strings as spaces while flattening newlines inside block comments embedded in import headers."""
    chars = list(code_only(content))
    for start, end in non_code:
        if not content.startswith("/*", start) or "\n" not in content[start:end]:
            continue
        # Find the start of the current masked line (after flattening any earlier embedded block comments).
        line_start = start
        while line_start > 0 and chars[line_start - 1] != "\n":
            line_start -= 1
        prefix = "".join(chars[line_start:start]).rstrip(" \t")
        if prefix and IMPORT_CONT_TOKEN_RE.search(prefix):
            for idx in range(start, end):
                if chars[idx] in ("\n", "\r"):
                    chars[idx] = " "
    return "".join(chars)


def strip_imports(content: str, modules: list[str]) -> str:
    """Remove real `import <module>` statements outside comments and string literals without breaking comment delimiters."""
    if not modules:
        return content
    non_code = _non_code_spans(content)
    masked = _import_scan_mask(content, non_code)
    removals: list[tuple[int, int]] = []
    for module in modules:
        pattern = re.compile(
            rf"(?P<prefix>^[ \t]*)(?P<stmt>(?:@\w+(?:\([^)\r\n]*\))?[ \t]+)*(?:(?:public|package|internal)[ \t]+)?"
            rf"import[ \t]+{IMPORT_KIND}{re.escape(module)}(?:\.[\w.]+)?)(?P<trail>[ \t]*)(?P<eol>\r?\n|\Z)",
            flags=re.M,
        )
        for match in pattern.finditer(masked):
            line_start = match.start("prefix")
            stmt_start = match.start("stmt")
            stmt_end = match.end("stmt")
            line_end = match.end("trail")
            full_end = match.end("eol")
            raw_prefix = content[line_start:stmt_start]
            raw_trail = content[stmt_end:line_end]
            inner_comments = [(s, e) for s, e in non_code if stmt_start <= s and e <= stmt_end]
            # Check if a multiline comment/string starts in the trailing part and crosses the newline.
            trail_crosses_eol = any(
                stmt_end <= s < line_end and e > line_end for s, e in non_code
            )
            prefix_has_comment = bool(raw_prefix.strip())
            trail_has_non_line_comment = bool(raw_trail.strip()) and (
                trail_crosses_eol or not raw_trail.lstrip().startswith("//")
            )
            if inner_comments:
                # Preserve every comment embedded between import tokens; strip only the import code segments.
                seg_cursor = stmt_start
                for c_start, c_end in sorted(inner_comments):
                    if c_start > seg_cursor:
                        removals.append((seg_cursor, c_start))
                    seg_cursor = max(seg_cursor, c_end)
                if stmt_end > seg_cursor:
                    removals.append((seg_cursor, stmt_end))
            elif not prefix_has_comment and not trail_has_non_line_comment:
                # Safe to remove the entire line (including any single-line `//` trailing comment).
                removals.append((line_start, full_end))
            else:
                # Preserve surrounding comment delimiters (`*/`, `/* ... */`, etc.); strip only the import tokens.
                cut_start = stmt_start
                while cut_start > line_start and content[cut_start - 1] in (" ", "\t") and raw_prefix.strip():
                    # Collapse whitespace separating a leading comment delimiter from the import when line ends here.
                    if not raw_trail.strip():
                        cut_start -= 1
                    else:
                        break
                cut_end = line_end if not raw_trail.strip() else stmt_end
                removals.append((cut_start, cut_end))
    if not removals:
        return content
    removals.sort()
    merged: list[tuple[int, int]] = []
    for start, end in removals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    cursor = 0
    for start, end in merged:
        out.append(content[cursor:start])
        cursor = end
    out.append(content[cursor:])
    return "".join(out)


def describe_package(root: Path, env: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    data = json.loads(
        run(["swift", "package", "describe", "--type", "json"], cwd=root, env=env or anonymous_env())
    )
    return {target["name"]: target for target in data.get("targets", [])}


def dump_package(root: Path, env: dict[str, str] | None = None, isolated: bool = False) -> dict[str, Any]:
    if isolated:
        with tempfile.TemporaryDirectory(prefix="spmcast-dump-") as state_dir:
            return json.loads(
                run(
                    ["swift", "package", *swift_options(Path(state_dir)), "dump-package"],
                    cwd=root,
                    env=env or anonymous_env(),
                )
            )
    return json.loads(run(["swift", "package", "dump-package"], cwd=root, env=env or anonymous_env()))


def format_platform(name: str, major: str, minor: str | None = None) -> str:
    return f'.{name}("{major}.{minor}")' if minor and minor != "0" else f".{name}(.v{major})"


def format_platforms(platforms: tuple[str, ...] | list[str], tools_version: str) -> tuple[str, list[str]]:
    if not TOOLS_RE.fullmatch(tools_version):
        raise ValueError(f"Invalid toolsVersion {tools_version!r} (expected e.g. '5.9')")
    if not platforms:
        return tools_version, []
    matches = [PLATFORM_RE.fullmatch(value) for value in platforms]
    if not all(matches):
        raise ValueError(f"Invalid platform declaration in {platforms!r} (expected e.g. 'iOS 15')")
    seen = {m[1] for m in matches if m is not None}
    if len(seen) != len(matches):
        raise ValueError(f"Duplicate platform in {platforms!r}")
    return tools_version, [format_platform(*m.groups()) for m in matches if m is not None]


def parse_dumped_platform(entry: dict[str, Any]) -> str:
    raw_name = str(entry["platformName"]).lower()
    if raw_name not in PLATFORM_NAMES:
        raise ValueError(f"Unsupported SwiftPM platform: {raw_name!r}")
    major, minor = (str(entry["version"]).split(".") + ["0"])[:2]
    return f"{PLATFORM_NAMES[raw_name]} {major if minor == '0' else major + '.' + minor}"


def parse_requirement(identity: str, value: dict[str, Any]) -> dict[str, Any]:
    """Convert `swift package dump-package` requirement JSON into `{kind, lower, upper}`."""
    if len(value.get("exact", [])) == 1:
        return {"kind": "exact", "lower": value["exact"][0], "upper": None}
    if len(value.get("range", [])) == 1:
        lower = value["range"][0]["lowerBound"]
        upper = value["range"][0]["upperBound"]
        kind = "range"
        match = re.fullmatch(r"(\d+)\.(\d+)\.\d+", lower)
        if match:
            major, minor = map(int, match.groups())
            kind = {f"{major + 1}.0.0": "upToNextMajor", f"{major}.{minor + 1}.0": "upToNextMinor"}.get(upper, kind)
        return {"kind": kind, "lower": lower, "upper": upper}
    raise ValueError(
        f"Unsupported vendor requirement {'/'.join(sorted(value))} for {identity}: "
        "use exact, from/upToNextMajor, upToNextMinor, or a version range"
    )


def render_requirement(value: dict[str, Any]) -> str:
    kind, lower, upper = value["kind"], value["lower"], value.get("upper")
    forms = {
        "exact": f'exact: "{lower}"',
        "upToNextMajor": f'.upToNextMajor(from: "{lower}")',
        "upToNextMinor": f'.upToNextMinor(from: "{lower}")',
        "range": f'"{lower}"..<"{upper}"',
    }
    if kind not in forms:
        raise ValueError(f"Unsupported requirement kind: {kind!r}")
    return forms[kind]


def extract_canonical_dependencies(dump_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract canonical Git dependencies keyed by lowercase SwiftPM package identity."""
    result: dict[str, dict[str, Any]] = {}
    for dependency in dump_data.get("dependencies", []):
        sources = dependency.get("sourceControl", [])
        if len(sources) != 1:
            raise ValueError("Only Git sourceControl package dependencies are supported in canonical manifests")
        source = sources[0]
        remote = source["location"].get("remote", [])
        if len(remote) != 1:
            raise ValueError("Only remote Git package dependencies are supported in canonical manifests")
        identity = str(source["identity"]).lower()
        if identity in result:
            raise ValueError(f"Duplicate canonical dependency identity: {identity}")
        result[identity] = {
            "url": remote[0]["urlString"],
            "requirement": parse_requirement(identity, source["requirement"]),
        }
    return result


def extract_swift_settings(declared_target: dict[str, Any]) -> list[str]:
    """Translate simple Swift settings from dump-package JSON into Package.swift expressions."""
    rendered: list[str] = []
    for setting in declared_target.get("settings") or []:
        tool = setting.get("tool")
        if tool != "swift":
            raise ValueError(f"Unsupported target setting tool {tool!r} on target {declared_target['name']}")
        if setting.get("condition"):
            raise ValueError(f"Conditional target settings are not yet supported on {declared_target['name']}")
        kind = setting.get("kind") or {}
        if "define" in kind:
            val = kind["define"]
            name = val.get("_0") if isinstance(val, dict) else (val[0] if isinstance(val, list) else val)
            rendered.append(f".define({quote(str(name))})")
        elif "enableUpcomingFeature" in kind:
            val = kind["enableUpcomingFeature"]
            name = val.get("_0") if isinstance(val, dict) else (val[0] if isinstance(val, list) else val)
            rendered.append(f".enableUpcomingFeature({quote(str(name))})")
        elif "enableExperimentalFeature" in kind:
            val = kind["enableExperimentalFeature"]
            name = val.get("_0") if isinstance(val, dict) else (val[0] if isinstance(val, list) else val)
            rendered.append(f".enableExperimentalFeature({quote(str(name))})")
        else:
            raise ValueError(f"Unsupported swiftSetting {kind!r} on target {declared_target['name']}")
    return rendered


def manifest_summary(path: Path) -> dict[str, Any]:
    """Consumer-visible semantic shape of a package manifest; formatting and test targets are ignored."""
    data = dump_package(path, isolated=True)
    local_targets = {t["name"] for t in data.get("targets", []) if t.get("type") != "test"}

    def location(spec: dict[str, Any]) -> str:
        remote = (spec.get("location") or {}).get("remote") or [spec.get("path", "")]
        value = remote[0]["urlString"] if isinstance(remote[0], dict) else str(remote[0])
        return value.lower().removesuffix(".git")

    def normalize_target_deps(deps: list[dict[str, Any]]) -> list[Any]:
        normalized: list[Any] = []
        for dep in deps:
            if "product" in dep:
                items = dep["product"]
                product_name = items[0]
                pkg_id = str(items[1]).lower() if len(items) > 1 and items[1] is not None else None
                module_aliases = items[2] if len(items) > 2 else None
                condition = items[3] if len(items) > 3 else None
                normalized.append(["product", product_name, pkg_id, module_aliases, condition])
            elif "target" in dep:
                items = dep["target"]
                condition = items[1] if len(items) > 1 else None
                normalized.append(["local-target", items[0], condition])
            elif "byName" in dep:
                items = dep["byName"]
                condition = items[1] if len(items) > 1 else None
                kind = "local-target" if items[0] in local_targets else "byName"
                normalized.append([kind, items[0], condition])
            else:
                normalized.append(["other", json.dumps(dep, sort_keys=True)])
        return sorted(normalized, key=lambda x: json.dumps(x, sort_keys=True))

    def normalize_settings(settings: list[dict[str, Any]] | None) -> list[Any]:
        items = [
            [s.get("tool"), s.get("kind"), s.get("condition")]
            for s in (settings or [])
        ]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True))

    def normalize_plugins(plugins: list[dict[str, Any]] | None) -> list[Any]:
        return sorted((plugins or []), key=lambda x: json.dumps(x, sort_keys=True))

    tools_ver = (data.get("toolsVersion") or {}).get("_version")
    return {
        "toolsVersion": tools_ver,
        "swiftLanguageVersions": list(data.get("swiftLanguageVersions") or []),
        "products": sorted([p["name"], p["type"], sorted(p["targets"])] for p in data.get("products", [])),
        "targets": sorted(
            [
                t["name"],
                t["type"],
                normalize_target_deps(t.get("dependencies", [])),
                sorted([r["path"], r["rule"]] for r in t.get("resources") or []),
                normalize_settings(t.get("settings")),
                sorted(t["sources"]) if t.get("sources") is not None else None,
                normalize_plugins(t.get("pluginUsages") or t.get("plugins")),
            ]
            for t in data.get("targets", [])
            if t.get("type") != "test"
        ),
        "platforms": sorted([p["platformName"], p["version"]] for p in data.get("platforms", [])),
        "dependencies": sorted(
            [location(spec), spec.get("requirement")]
            for d in data.get("dependencies", [])
            for specs in d.values()
            for spec in specs
        ),
    }


def render_package_swift(
    *,
    package_name: str,
    tools_version: str,
    platform_args: list[str],
    products: tuple[ProductSpec, ...],
    package_dependencies: list[str],
    target_specs: list[dict[str, Any]],
    forbidden_substrings: tuple[str, ...] = (),
) -> str:
    """Render a clean, deterministic standalone Package.swift supporting multiple products and targets."""
    product_lines: list[str] = []
    for prod in products:
        targets_expr = ", ".join(quote(t) for t in prod.targets)
        type_expr = f", type: .{prod.library_type}" if prod.library_type else ""
        product_lines.append(f"        .library(name: {quote(prod.name)}{type_expr}, targets: [{targets_expr}]),")

    dep_block = ""
    if package_dependencies:
        dep_lines = "\n".join(f"        {dep}," for dep in package_dependencies)
        dep_block = f"[\n{dep_lines}\n    ]"
    else:
        dep_block = "[]"

    target_blocks: list[str] = []
    for spec in target_specs:
        fields = [f"name: {quote(spec['name'])}"]
        deps = spec.get("dependencies") or []
        fields.append(f"dependencies: [{', '.join(deps)}]")
        if spec.get("path"):
            fields.append(f"path: {quote(spec['path'])}")
        if spec.get("exclude"):
            excl = ", ".join(quote(e) for e in spec["exclude"])
            fields.append(f"exclude: [{excl}]")
        if spec.get("resources"):
            fields.append(f"resources: [{', '.join(spec['resources'])}]")
        if spec.get("swift_settings"):
            fields.append(f"swiftSettings: [{', '.join(spec['swift_settings'])}]")
        inner = ",\n            ".join(fields)
        target_blocks.append(f"        .target(\n            {inner}\n        ),")

    sections = [
        f"// swift-tools-version: {tools_version}",
        "import PackageDescription",
        "",
        "let package = Package(",
        f"    name: {quote(package_name)},",
    ]
    if platform_args:
        sections.append(f"    platforms: [{', '.join(platform_args)}],")
    sections.append("    products: [")
    sections.extend(product_lines)
    sections.append("    ],")
    sections.append(f"    dependencies: {dep_block},")
    sections.append("    targets: [")
    sections.extend(target_blocks)
    sections.append("    ]")
    sections.append(")")
    text = "\n".join(sections) + "\n"

    if ".package(path:" in text:
        raise ValueError("Generated Package.swift must not contain local path dependencies")
    for forbidden in forbidden_substrings:
        if forbidden and forbidden in text:
            raise ValueError(f"Generated Package.swift leaks private monorepo reference: {forbidden}")
    return text


def platform_builds(
    stage: Path,
    target_names: tuple[str, ...],
    platforms: tuple[str, ...],
    state: Path,
    *,
    authenticated: bool = False,
    allowed_hosts: tuple[str, ...] | list[str] | None = None,
    allowed_repos: tuple[str, ...] | list[str] | None = None,
) -> None:
    """Build exported targets on generic Apple device destinations with xcodebuild."""
    env = isolated_env(
        authenticated=authenticated,
        allowed_hosts=allowed_hosts,
        allowed_repos=allowed_repos,
    )
    for plat in platforms:
        plat_name = plat.split()[0]
        if plat_name not in DESTINATIONS:
            raise ValueError(f"Unsupported Apple platform for xcodebuild: {plat_name!r}")
        destination = "generic/platform=" + DESTINATIONS[plat_name]
        for target in target_names:
            try:
                run(
                    [
                        "xcodebuild",
                        "build",
                        "-quiet",
                        "-scheme",
                        target,
                        "-destination",
                        destination,
                        "-scmProvider",
                        "system",
                        "-disablePackageRepositoryCache",
                        "-clonedSourcePackagesDirPath",
                        state / "xcode-packages",
                        "-packageCachePath",
                        state / "xcode-cache",
                        "-derivedDataPath",
                        state / "xcode-build",
                        "CODE_SIGNING_ALLOWED=NO",
                    ],
                    cwd=stage,
                    env=env,
                )
            except RuntimeError as error:
                raise RuntimeError(f"Release build failed for {target} on {plat} ({destination})\n{error}") from error
