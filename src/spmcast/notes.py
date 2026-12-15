"""Parse package CHANGELOG.md sections and render public release notes."""
from __future__ import annotations

import re
from typing import Any

from .config import PackageConfig, WorkspaceConfig
from .forge import GitHubForge
from .git_utils import SEMVER_RE, semver_tuple

SECTION_ORDER = (
    "⚠ BREAKING CHANGES",
    "Features",
    "Bug Fixes",
    "Performance Improvements",
    "Reverts",
    "Code Refactoring",
    "Documentation",
    "Styles",
    "Tests",
    "Build System",
    "Continuous Integration",
    "Chores",
    "Miscellaneous Chores",
    "Dependencies",
)
HEADING_RE = re.compile(r"#{1,2} ")
VERSION_HEADING_RE = re.compile(r"#{1,2} \[?v?(\d+\.\d+\.\d+)\b")
SCOPE_RE = re.compile(r"^\*\*[^*\n]+:\*\* ")
COMMIT_LINK_RE = re.compile(r"\s*\(\[[0-9a-f]*\]\(https://[^)\s]+/commit/[0-9a-f]+\)\)")
CLOSES_RE = re.compile(r",? closes \[#\d+\]\([^)]*\)(?:, \[#\d+\]\([^)]*\))*\s*$")
REFERENCE_RE = re.compile(r"\[#(\d+)\]\(https://([^/\s]+)/([\w.-]+/[\w.-]+)/(?:issues|pull)/\1\)")


def format_entry(line: str) -> str:
    value = SCOPE_RE.sub("", line[2:].strip())
    value = CLOSES_RE.sub("", COMMIT_LINK_RE.sub("", value)).rstrip()
    return "- " + REFERENCE_RE.sub(lambda m: f"[#{m[1]}](https://{m[2]}/{m[3]}/pull/{m[1]})", value)


def extract_sections(changelog: str, version: str) -> dict[str, list[str]]:
    found, current = False, ""
    result: dict[str, list[str]] = {}
    for line in changelog.splitlines():
        if HEADING_RE.match(line):
            match = VERSION_HEADING_RE.match(line)
            if found:
                break
            found = bool(match and match[1] == version)
            continue
        if not found:
            continue
        if line.startswith("### "):
            current = line[4:].strip()
            result.setdefault(current, [])
        elif line.startswith(("* ", "- ")):
            result.setdefault(current, []).append(format_entry(line))
        elif line.strip() and line[:1].isspace() and result.get(current):
            result[current][-1] += "\n" + line.rstrip()
        elif line.strip():
            result.setdefault(current, []).append(line.rstrip())
    return {name: lines for name, lines in result.items() if lines}


def render_notes(config: WorkspaceConfig, pkg: PackageConfig, version: str, changelog: str) -> str:
    found = extract_sections(changelog, version)
    names = [n for n in SECTION_ORDER if n in found] + [n for n in found if n not in SECTION_ORDER and n]
    lines = [config.render_text("notesHeading", title=pkg.title, version=version), ""]
    if found.get(""):
        lines += found[""] + [""]
    for name in names:
        lines += ["## " + name, *found[name]]
    return "\n".join(lines).rstrip("\n") + "\n"


def pull_references(config: WorkspaceConfig, block: str) -> list[tuple[str, int]]:
    seen: list[tuple[str, int]] = []
    for match in REFERENCE_RE.finditer(block):
        # Keep external links in the notes, but only fetch metadata for this monorepo.
        if match[2].casefold() != config.repository.host.casefold():
            continue
        if match[3].casefold() != config.repository.full_name.casefold():
            continue
        item = (config.repository.full_name, int(match[1]))
        if item not in seen:
            seen.append(item)
    return seen


def render_whats_changed(config: WorkspaceConfig, block: str, forge: GitHubForge | None = None) -> str:
    client = forge or GitHubForge()
    try:
        lines: list[str] = []
        for repo, number in pull_references(config, block):
            pr = client.get_pull(repo, number)
            lines.append(
                config.render_text(
                    "pullRequestLine",
                    title=pr["title"],
                    author=pr["user"]["login"],
                    url=pr["html_url"],
                )
            )
    except (RuntimeError, ValueError, KeyError, TypeError, OSError):
        return ""
    return "\n".join([config.render_text("whatsChanged"), *lines]) + "\n" if lines else ""


def previous_semver_tag(tags: list[str], version: str) -> str | None:
    target = semver_tuple(version)
    older = [t for t in tags if SEMVER_RE.fullmatch(t) and semver_tuple(t) < target]
    return max(older, key=semver_tuple) if older else None


def render_release_body(
    config: WorkspaceConfig,
    pkg: PackageConfig,
    version: str,
    changelog: str,
    provenance: dict[str, Any],
    *,
    previous: str | None = None,
    online: bool = True,
    forge: GitHubForge | None = None,
) -> str:
    block = render_notes(config, pkg, version, changelog)
    parts = [block, render_whats_changed(config, block, forge=forge) if online else ""]
    if previous:
        parts.append(
            config.render_text(
                "fullChangelog",
                host=config.repository.host,
                repository=pkg.full_repository(config.repository.owner),
                previous=previous,
                version=version,
            )
        )
    parts.append(
        config.render_text(
            "releaseFooter",
            host=config.repository.host,
            repository=provenance.get("sourceRepository", config.repository.full_name),
            source=provenance["sourceCommit"],
        )
    )
    return "\n\n".join(part.rstrip("\n") for part in parts if part) + "\n"
