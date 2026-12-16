"""Shared process, Git, hashing, environment, and file-locking helpers."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Iterable, Mapping

SEMVER_RE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
SHA40_RE = re.compile(r"[0-9a-f]{40}\Z")
IGNORED_TREE_PARTS = {".git", ".build", ".swiftpm", "__pycache__"}


class CommandError(RuntimeError):
    """Raised when an external subprocess exits with a non-zero status."""


def run(
    args: Iterable[str | Path],
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> str:
    cmd = [str(a) for a in args]
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        preview = " ".join(cmd[:4])
        raise CommandError(
            f"Command failed ({result.returncode}): {preview}\n{result.stdout}\n{result.stderr}".strip()
        )
    return result.stdout.strip()


def probe(
    args: Iterable[str | Path],
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        text=True,
        capture_output=True,
    )


def git(repo: Path | str, *args: str | Path, env: Mapping[str, str] | None = None) -> str:
    return run(["git", "-C", str(repo), *args], env=env)


def exact_ref(repo: Path, ref: str) -> str:
    """Resolve a full ref without Git's fallback to similarly named tags."""
    return git(repo, "show-ref", "--verify", "--hash", ref)


def git_probe(repo: Path | str, *args: str | Path, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return probe(["git", "-C", str(repo), *args], env=env)


def ensure_git_identity(
    repo: Path | str,
    *,
    default_name: str = "spmcast[bot]",
    default_email: str = "spmcast@users.noreply.github.com",
    env: Mapping[str, str] | None = None,
) -> None:
    """Configure a repo-local Git identity fallback when no explicit Git identity is configured."""
    base_env = os.environ if env is None else env
    write_env = {k: v for k, v in base_env.items() if k != "GIT_CONFIG"}
    has_name = bool(base_env.get("GIT_AUTHOR_NAME") and base_env.get("GIT_COMMITTER_NAME")) or (
        git_probe(repo, "config", "--get", "user.name", env=env).returncode == 0
    )
    has_email = bool(
        base_env.get("EMAIL") or (base_env.get("GIT_AUTHOR_EMAIL") and base_env.get("GIT_COMMITTER_EMAIL"))
    ) or (git_probe(repo, "config", "--get", "user.email", env=env).returncode == 0)
    if not has_name:
        git(repo, "config", "--local", "user.name", default_name, env=write_env)
    if not has_email:
        git(repo, "config", "--local", "user.email", default_email, env=write_env)


def commit_all(repo: Path | str, message: str, env: Mapping[str, str] | None = None, check_whitespace: bool = True) -> str:
    paths = git(repo, "ls-files", "--modified", "--others", "--exclude-standard", env=env).splitlines()
    if paths:
        git(repo, "add", "--", *paths, env=env)
        if check_whitespace:
            git(repo, "diff", "--cached", "--check", env=env)
        git(repo, "commit", "-m", message, env=env)
    return git(repo, "rev-parse", "HEAD", env=env)


def load_json(path: Path | str) -> dict | list:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path | str, value: object, sort_keys: bool = True) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, indent=2, sort_keys=sort_keys) + "\n", encoding="utf-8")


def file_hashes(root: Path | str, exclude_provenance: bool = True) -> dict[str, str]:
    base = Path(root)
    hashes: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(base)
        if IGNORED_TREE_PARTS.intersection(rel.parts):
            continue
        if exclude_provenance and rel.as_posix() == ".publication.json":
            continue
        hashes[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def tree_hashes(root: Path | str) -> dict[str, str]:
    base = Path(root)
    if not base.is_dir():
        return {}
    return {
        path.relative_to(base).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(base.rglob("*"))
        if path.is_file()
    }


def assert_confined_path(path: Path, root: Path, *, label: str = "file") -> Path:
    """Reject symlinks along any path component inside `root` and any escape outside `root`."""
    resolved_root = root.resolve()
    raw = path if path.is_absolute() else (resolved_root / path)
    rel_parts: tuple[str, ...] | None = None
    walk_base = resolved_root
    for candidate_base in (root, resolved_root):
        try:
            rel = raw.relative_to(candidate_base)
            rel_parts = rel.parts
            walk_base = candidate_base
            break
        except ValueError:
            continue
    if rel_parts is None or ".." in rel_parts:
        raise ValueError(f"Escaping {label} path outside {resolved_root}: {path}")
    current = walk_base
    for part in rel_parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Symlink is not allowed in {label}: {path}")
    resolved = raw.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"Escaping {label} path outside {resolved_root}: {path}")
    return resolved


_SCOPED_CREDENTIAL_HELPER = (
    '!f() { '
    '[ "${1:-}" = "get" ] || return 0; '
    'proto=""; host=""; path=""; '
    'while IFS="=" read -r k v; do '
    '[ -n "$k" ] || break; '
    'case "$k" in '
    'protocol) proto="$v" ;; '
    'host) host="$v" ;; '
    'path) path="$v" ;; '
    'esac; '
    'done; '
    '[ "$proto" = "https" ] || return 0; '
    'lhost="$(printf \'%s\' "$host" | tr \'[:upper:]\' \'[:lower:]\')"; '
    'case ",${SPMCAST_READ_HOSTS:-}," in '
    '*",$lhost,"*) ;; '
    '*) return 0 ;; '
    'esac; '
    'if [ -n "${SPMCAST_READ_REPOS:-}" ]; then '
    'norm="${path#/}"; norm="${norm%.git}"; '
    'norm="$(printf \'%s\' "$norm" | tr \'[:upper:]\' \'[:lower:]\')"; '
    'case ",$SPMCAST_READ_REPOS," in '
    '*",$norm,"*) ;; '
    '*) return 0 ;; '
    'esac; '
    'fi; '
    'printf \'username=x-access-token\\npassword=%s\\n\' "$SPMCAST_READ_TOKEN"; '
    '}; f'
)


def anonymous_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {
        k: v
        for k, v in source.items()
        if k
        not in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "SPMCAST_READ_TOKEN",
            "SPMCAST_READ_HOSTS",
            "SPMCAST_READ_REPOS",
        )
        and not k.startswith("GIT_CONFIG")
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="credential.helper",
        GIT_CONFIG_VALUE_0="",
    )
    return env


def isolated_env(
    authenticated: bool = False,
    base_env: Mapping[str, str] | None = None,
    *,
    read_token: str | None = None,
    allowed_hosts: tuple[str, ...] | list[str] | None = None,
    allowed_repos: tuple[str, ...] | list[str] | None = None,
) -> dict[str, str]:
    """Return a clean environment for SwiftPM/Xcode/Git reads without exposing write tokens."""
    env = anonymous_env(base_env)
    if not authenticated:
        return env
    source = os.environ if base_env is None else base_env
    token = read_token if read_token is not None else source.get("SPMCAST_READ_TOKEN", "")
    if token:
        # Fail closed if an explicit empty allowlist of repos/hosts was provided.
        hosts = [h.lower().strip() for h in (allowed_hosts if allowed_hosts is not None else ("github.com",)) if h.strip()]
        if not hosts:
            return env
        repos_list: list[str] = []
        if allowed_repos is not None:
            repos_list = [r.lower().strip().lstrip("/").removesuffix(".git") for r in allowed_repos if r.strip()]
            if not repos_list:
                return env
        env["SPMCAST_READ_TOKEN"] = token
        env["SPMCAST_READ_HOSTS"] = ",".join(hosts)
        if repos_list:
            env["SPMCAST_READ_REPOS"] = ",".join(repos_list)
        env["GIT_CONFIG_COUNT"] = "2"
        env["GIT_CONFIG_KEY_0"] = "credential.useHttpPath"
        env["GIT_CONFIG_VALUE_0"] = "true"
        env["GIT_CONFIG_KEY_1"] = "credential.helper"
        env["GIT_CONFIG_VALUE_1"] = _SCOPED_CREDENTIAL_HELPER
        return env
    # Fallback for local authenticated developer runs where git credential helper is configured.
    local_env = {
        k: v
        for k, v in source.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN", "SPMCAST_READ_TOKEN", "SPMCAST_READ_HOSTS", "SPMCAST_READ_REPOS")
    }
    local_env["GIT_TERMINAL_PROMPT"] = "0"
    return local_env


def swift_options(state: Path) -> list[str]:
    return [
        "--cache-path",
        str(state / "cache"),
        "--config-path",
        str(state / "config"),
        "--security-path",
        str(state / "security"),
        "--scratch-path",
        str(state / "build"),
        "--disable-dependency-cache",
        "--disable-keychain",
        "--disable-netrc",
    ]


def configure_mirrors(
    package_dir: Path,
    mirror_map: Mapping[str, Path],
    *,
    config_path: Path | None = None,
) -> None:
    extra = ["--config-path", str(config_path)] if config_path is not None else []
    for original_url, local_path in mirror_map.items():
        run(
            [
                "swift",
                "package",
                *extra,
                "config",
                "set-mirror",
                "--original",
                original_url,
                "--mirror",
                local_path.resolve().as_uri(),
            ],
            cwd=package_dir,
        )


@contextlib.contextmanager
def file_lock(lock_path: Path | None):
    if lock_path is None:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"Another publication is already holding lock {lock_path.name}") from error
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def semver_tuple(version: str) -> tuple[int, int, int]:
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Expected stable SemVer X.Y.Z, got {version!r}")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def line_tuple(version: str) -> tuple[int, int]:
    major, minor, _ = semver_tuple(version)
    return major, minor


def write_github_output(values: Mapping[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    # All callers use scalar values or compact JSON. Validate the whole batch before writing.
    for key, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) or "\n" in value or "\r" in value:
            raise ValueError("Expected single-line GitHub outputs with valid names")
    with open(output_path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def append_github_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write(markdown)
