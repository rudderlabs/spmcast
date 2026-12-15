"""Unified `spmcast` command-line interface."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from . import __version__
from .abandon import check_abandon, discard_public_side, rollback_monorepo_side
from .anchor import validate_anchor
from .ci import (
    export_check,
    failed_needs,
    lint_swift,
    run_package_tests,
    scope_warnings,
    xcode_env_line,
)
from .config import ConfigError, load_config
from .consumer import verify_consumer
from .export import export_package
from .forge import GitHubForge
from .git_utils import (
    append_github_summary,
    git,
    load_json,
    run,
    write_github_output,
    write_json,
)
from .github_gen import init_workspace, stale_github_files, sync_github_files, write_workflow_files
from .importer import IMPORT_MODES, import_repository
from .maintenance import create_maintenance_branch, validate_target_branch
from .planner import (
    affected_packages,
    base_commit,
    changed_paths,
    compute_ci_plan,
    plan_from_release_please_outputs,
    push_ci_plan,
)
from .policy import (
    check_dependency_markers,
    inventory_problems,
    sync_dependency_policy,
    sync_shared_markers,
)
from .publish import MODES as PUBLISH_MODES, preflight_publish, publish_package, takeover_check
from .queue import collect_batch_artifacts, collect_queue, discover_queue, queue_groups, summarize_batch_status
from .rehearse import run_rehearsal


def _emit(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _load(args: argparse.Namespace):
    return load_config(root=args.root, config_file=args.config, confine_to_root=args.root is not None)


def _load_checkout_config(checkout_root: Path, base_config, config_arg: Path | None):
    """Load the same root-relative configuration file from a separate trusted or candidate checkout."""
    if config_arg is not None:
        raw_cfg = Path(config_arg)
        if raw_cfg.is_absolute():
            try:
                rel_cfg: Path | None = raw_cfg.resolve().relative_to(base_config.root)
            except ValueError as error:
                raise ConfigError(
                    f"--config {config_arg} is outside workspace root {base_config.root}; "
                    "pass a root-relative path when using --source-root or --trusted-root"
                ) from error
        else:
            rel_cfg = raw_cfg
    else:
        rel_cfg = base_config.config_path.relative_to(base_config.root)
    return load_config(root=checkout_root, config_file=rel_cfg, confine_to_root=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spmcast",
        description="Develop SwiftPM packages in one monorepo and publish each to its own versioned Git repository.",
    )
    parser.add_argument("--version", action="version", version=f"spmcast {__version__}")
    parser.add_argument("--root", type=Path, default=None, help="Monorepo root directory (defaults to searching upward)")
    parser.add_argument("--config", type=Path, default=None, help="Path to spmcast.json")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize spmcast.json and baseline release config")
    p_init.add_argument("--owner", required=True, help="Git host organization or user")
    p_init.add_argument("--repo", required=True, help="Monorepo repository name")
    p_init.add_argument("--host", default="github.com", help="Git host (default: github.com)")
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--strategy", choices=("reviewed-pr", "direct-push"), default="reviewed-pr")
    p_init.add_argument("--visibility", choices=("public", "private"), default="public")
    p_init.add_argument("--bot-login", default="", help="Bot login for reviewed-pr mode")
    p_init.add_argument("--inline-allowlist", action="store_true", help="Omit separate release/allowlist.json")

    # info
    sub.add_parser("info", help="Print resolved workspace summary, package DAG, and release waves")

    # sync
    p_sync = sub.add_parser("sync", help="Sync vendor metadata, dependency/shared markers, and GitHub dropdowns")
    p_sync.add_argument("--skip-github", action="store_true", help="Do not update .github issue forms/dropdowns")

    # check
    p_check = sub.add_parser("check", help="Validate inventory, dependency/shared markers, and generated GitHub files")
    p_check.add_argument("--skip-github", action="store_true", help="Skip GitHub issue form and dropdown staleness check")

    # affected
    p_aff = sub.add_parser("affected", help="List packages directly changed since a Git base ref")
    p_aff.add_argument("--base", default="origin/main")

    # ci-plan
    p_ci = sub.add_parser("ci-plan", help="Compute CI matrices (test, export, policy, runners)")
    grp = p_ci.add_mutually_exclusive_group(required=True)
    grp.add_argument("--base", help="PR base ref")
    grp.add_argument("--before", help="Push previous commit SHA")
    grp.add_argument("--all", action="store_true", help="Select every package")
    p_ci.add_argument("--no-dependents", action="store_true", help="Exclude transitive dependents from test list")
    p_ci.add_argument("--full-test-matrix", action="store_true", help="Run all tests when any package tests run")
    p_ci.add_argument(
        "--trusted-root",
        type=Path,
        default=None,
        help="Trusted default-branch checkout used to restrict allowed CI runners on PRs",
    )
    p_ci.add_argument(
        "--policy-runner",
        default=None,
        help="Requested runner for policy and lint jobs (validated against trusted allowedRunners)",
    )

    # release-plan
    p_rplan = sub.add_parser("release-plan", help="Order Release Please outputs into DAG release waves")
    p_rplan.add_argument("--outputs-json", help="JSON string (defaults to $RELEASE_PLEASE_OUTPUTS)")
    p_rplan.add_argument(
        "--trusted-root",
        type=Path,
        default=None,
        help="Trusted default-branch checkout used to verify allowlisted package keys",
    )

    # test
    p_test = sub.add_parser("test", help="Run package unit tests (swift test or isolated iOS Simulator schemes)")
    p_test.add_argument("--package", action="append", help="Package key(s) to test (defaults to all)")

    # lint
    p_lint = sub.add_parser("lint", help="Run SwiftLint on changed or all Swift files")
    p_lint.add_argument("--base", default="origin/main")
    p_lint.add_argument("--all", action="store_true")
    p_lint.add_argument("--strict", action="store_true")
    p_lint.add_argument("--reporter")

    # export
    p_exp = sub.add_parser("export", help="Export one standalone package with .publication.json provenance")
    p_exp.add_argument("package")
    p_exp.add_argument("version")
    p_exp.add_argument("destination", type=Path)
    p_exp.add_argument("--preview", action="store_true", help="Skip Release Please manifest match check")
    p_exp.add_argument("--allow-dirty", action="store_true", help="Allow exporting from an uncommitted working tree")

    # export-check
    p_ec = sub.add_parser("export-check", help="Export to a temp directory, check manifest, and build")
    p_ec.add_argument("--package", required=True)
    p_ec.add_argument("--version", default=None)
    p_ec.add_argument("--no-build", action="store_true", help="Validate manifest only without building")
    p_ec.add_argument("--allow-dirty", action="store_true")
    p_ec.add_argument(
        "--trusted-root",
        type=Path,
        default=None,
        help="Trusted default-branch checkout used to scope private build credentials",
    )

    # verify-takeover
    p_vt = sub.add_parser("verify-takeover", help="Verify byte-identical Sources/ and semantic Package.swift equality")
    p_vt.add_argument("package")
    p_vt.add_argument("baseline", type=Path)
    p_vt.add_argument("staged", type=Path)

    # verify-consumer
    p_vc = sub.add_parser("verify-consumer", help="Verify a clean consumer install for a published tag")
    p_vc.add_argument("package")
    p_vc.add_argument("version")
    p_vc.add_argument("--output-dir", type=Path, default=None)
    p_vc.add_argument("--source-root", type=Path, default=None)
    p_vc.add_argument("--swift-build-only", action="store_true")

    # publish
    p_pub = sub.add_parser("publish", help="Publish one package release (reviewed-pr or direct-push)")
    p_pub.add_argument("package")
    p_pub.add_argument("version")
    p_pub.add_argument("--mode", choices=PUBLISH_MODES, default="normal")
    p_pub.add_argument("--strategy", choices=("reviewed-pr", "direct-push"), default=None)
    p_pub.add_argument("--local-remotes", type=Path, default=None)
    p_pub.add_argument("--source-root", type=Path, default=None)
    p_pub.add_argument("--result-file", type=Path, default=None)
    p_pub.add_argument("--interrupt", choices=("after-commit", "after-tag"), default=None)
    p_pub.add_argument("--skip-xcodebuild", action="store_true")

    # queue
    p_queue = sub.add_parser("queue", help="Discover pending publications in DAG order")
    p_queue.add_argument("--plan-file", type=Path, help="Release groups shared by the queue jobs")
    p_queue.add_argument("--group-index", type=int, help="Zero-based group in the plan to inspect")
    modes = p_queue.add_mutually_exclusive_group()
    modes.add_argument("--plan-runners", action="store_true", help="Group releases by publish toolchain")
    modes.add_argument("--group-output", type=Path, help="Save the selected group result")
    modes.add_argument("--collect", type=Path, help="Combine group results against the original plan")

    # batch-status
    p_bs = sub.add_parser("batch-status", help="Summarize batch publication job artifacts")
    p_bs.add_argument("--plan-json", default=None, help="JSON release plan (defaults to $RELEASE_PLAN)")
    p_bs.add_argument("--output-file", type=Path, default=None)

    # abandon
    p_ab = sub.add_parser("abandon", help="Discard an unpublished release version")
    p_ab.add_argument("step", choices=("public", "rollback"))
    p_ab.add_argument("package")
    p_ab.add_argument("version")

    # anchor
    p_anc = sub.add_parser("anchor", help="Validate an anchor tag for an imported package")
    p_anc.add_argument("package")
    p_anc.add_argument("version")
    p_anc.add_argument("sha")

    # maintenance
    p_mnt = sub.add_parser("maintenance", help="Create or validate maintenance release branches")
    m_sub = p_mnt.add_subparsers(dest="maint_command", required=True)
    m_cr = m_sub.add_parser("create", help="Create release/<key>-X.Y.x branch from latest X.Y.Z tag")
    m_cr.add_argument("package")
    m_cr.add_argument("version")
    m_cr.add_argument("--dry-run", action="store_true")
    m_tg = m_sub.add_parser("target", help="Validate a Release Please target branch")
    m_tg.add_argument("--ref", required=True)

    # import
    p_imp = sub.add_parser("import", help="Import an existing standalone SwiftPM repository at a tag")
    p_imp.add_argument("repo", help="Repository name, URL, or local path")
    p_imp.add_argument("tag", help="Existing SemVer tag X.Y.Z")
    p_imp.add_argument("--key", required=True, help="Package key in spmcast.json")
    p_imp.add_argument("--dest", required=True, help="Destination path inside monorepo (e.g. Packages/MyKit)")
    p_imp.add_argument("--mode", choices=IMPORT_MODES, default="snapshot")
    p_imp.add_argument("--ref", default=None, help="Optional descendant ref with non-code changes only")

    # generate-github
    p_gg = sub.add_parser("generate-github", help="Generate Stage-3 reusable callers or Stage-2 ejected workflows")
    p_gg.add_argument("--mode", choices=("reusable", "ejected"), default="reusable")
    p_gg.add_argument("--workflow-repo", default=None, help="Owner/repo hosting reusable workflows (reusable mode)")
    p_gg.add_argument("--workflow-ref", default=None, help="Full commit SHA of reusable workflows")
    p_gg.add_argument("--cli-spec", default=None, help="GitHub git+https URL with a full commit SHA for ejected workflows")
    p_gg.add_argument("--no-issue-forms", action="store_true")

    # CI helpers
    p_xc = sub.add_parser("xcode", help="Print DEVELOPER_DIR=... for a package or default Xcode")
    p_xc.add_argument("--package", default=None)

    p_run = sub.add_parser("runner", help="Print runner=<image> (and optionally repository=<name>) for CI")
    p_run.add_argument("--package", required=True)
    p_run.add_argument("--include-repository", action="store_true")

    p_pre = sub.add_parser("preflight-publish", help="Validate publish inputs against trusted config and emit CI outputs")
    p_pre.add_argument("--package", required=True)
    p_pre.add_argument("--version", required=True)
    p_pre.add_argument("--source-sha", required=True)
    p_pre.add_argument("--source-root", type=Path, required=True)
    p_pre.add_argument("--mode", choices=PUBLISH_MODES, default="normal")
    p_pre.add_argument("--caller-repo", default=None)
    p_pre.add_argument("--dispatch-ref", default=None)

    p_meta = sub.add_parser("repo-meta", help="Emit trusted workspace metadata for CI workflows")
    p_meta.add_argument("--package", default=None)
    p_meta.add_argument(
        "--require-single-owner",
        action="store_true",
        help="Fail on private workspaces whose allowlist spans multiple owners",
    )
    p_meta.add_argument(
        "--assert-repo",
        default=None,
        help="Fail if configured full repository name does not match this owner/repo",
    )

    p_sh = sub.add_parser("scope-hint", help="Warn if PR title scope names an untouched package")
    p_sh.add_argument("--title", required=True)
    p_sh.add_argument("--base", required=True)
    p_sh.add_argument("--head", required=True)

    sub.add_parser("ci-ok", help="Fail unless every job in $NEEDS succeeded or was skipped")

    # rehearse
    p_reh = sub.add_parser("rehearse", help="Run a full offline end-to-end rehearsal lab on this workspace")
    p_reh.add_argument("--full-xcodebuild", action="store_true", help="Run full xcodebuild platform builds too")
    p_reh.add_argument("--keep-dir", type=Path, default=None, help="Keep rehearsal artifacts in this directory")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (ConfigError, ValueError, RuntimeError, OSError, InterruptedError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    cmd = args.command

    if cmd == "init":
        target = (args.root or Path.cwd()).resolve()
        created = init_workspace(
            target,
            owner=args.owner,
            repo_name=args.repo,
            host=args.host,
            default_branch=args.default_branch,
            strategy=args.strategy,
            visibility=args.visibility,
            bot_login=args.bot_login,
            separate_allowlist=not args.inline_allowlist,
        )
        _emit({"root": str(target), "created": created})
        return 0

    if cmd == "ci-ok":
        needs = json.loads(os.environ.get("NEEDS", "{}"))
        for name, value in sorted(needs.items()):
            print(f"{name}: {value.get('result')}")
        failed = failed_needs(needs)
        if failed:
            print("::error::Required jobs did not pass: " + ", ".join(failed))
            return 1
        return 0

    config = _load(args)

    if cmd == "info":
        _emit(
            {
                "version": __version__,
                "root": str(config.root),
                "repository": config.repository.full_name,
                "strategy": config.publication.strategy,
                "visibility": config.publication.visibility,
                "releaseProvider": config.publication.release_provider,
                "packages": list(config.packages),
                "topologicalOrder": config.topological_order(),
                "releaseWaves": config.release_waves(),
                "reservedAllowlist": sorted(set(config.allowlist) - set(config.packages)),
            }
        )
        return 0

    if cmd == "sync":
        deps_changed = sync_dependency_policy(config)
        reloaded = _load(args)
        shared_changed = sync_shared_markers(reloaded)
        gh_changed = [] if args.skip_github else sync_github_files(reloaded)
        _emit({"dependencies": deps_changed, "shared": shared_changed, "github": gh_changed})
        return 0

    if cmd == "check":
        sync_shared_markers(config, check=True)
        check_dependency_markers(config, check=True)
        stale_fn = None if args.skip_github else stale_github_files
        problems = inventory_problems(config, check_github_stale_fn=stale_fn)
        if problems:
            raise ValueError("Inventory check failed:\n" + "\n".join(problems))
        _emit(
            {
                "status": "ok",
                "packages": list(config.packages),
                "releaseWaves": config.release_waves(),
                "reserved": sorted(set(config.allowlist) - set(config.packages)),
            }
        )
        return 0

    if cmd == "affected":
        paths = changed_paths(config, args.base)
        base = base_commit(config, args.base)
        _emit(affected_packages(config, paths, base_ref=base))
        return 0

    if cmd == "ci-plan":
        trusted_cfg = _load_checkout_config(args.trusted_root, config, args.config) if args.trusted_root else None
        if args.all:
            plan = compute_ci_plan(
                config,
                None,
                full_test_matrix=args.full_test_matrix,
                trusted_config=trusted_cfg,
                policy_runner=args.policy_runner,
            )
        elif args.before is not None:
            plan = push_ci_plan(
                config,
                args.before,
                full_test_matrix=args.full_test_matrix,
                trusted_config=trusted_cfg,
                policy_runner=args.policy_runner,
            )
        else:
            base = base_commit(config, args.base)
            plan = compute_ci_plan(
                config,
                changed_paths(config, args.base),
                base_ref=base,
                with_dependents=not args.no_dependents,
                full_test_matrix=args.full_test_matrix,
                trusted_config=trusted_cfg,
                policy_runner=args.policy_runner,
            )
        write_github_output(
            {
                k: (v if isinstance(v, str) else json.dumps(v, separators=(",", ":")))
                for k, v in plan.items()
            }
        )
        _emit(plan)
        return 0

    if cmd == "release-plan":
        trusted_cfg = _load_checkout_config(args.trusted_root, config, args.config) if args.trusted_root else None
        raw_outputs = args.outputs_json or os.environ.get("RELEASE_PLEASE_OUTPUTS", "{}")
        result = plan_from_release_please_outputs(config, json.loads(raw_outputs), trusted_config=trusted_cfg)
        write_github_output({k: json.dumps(v, separators=(",", ":")) for k, v in result.items()})
        _emit(result)
        return 0

    if cmd == "test":
        passed = run_package_tests(config, args.package)
        _emit({"status": "passed", "tested": passed})
        return 0

    if cmd == "lint":
        if args.all:
            swift_paths = None
        else:
            paths = set(changed_paths(config, args.base))
            paths |= set(git(config.root, "ls-files", "--others", "--exclude-standard").splitlines())
            swift_paths = sorted(p for p in paths if p.endswith(".swift") and (config.root / p).is_file())
        return lint_swift(config, swift_paths, strict=args.strict, reporter=args.reporter)

    if cmd == "export":
        provenance = export_package(
            config,
            args.package,
            args.version,
            args.destination,
            preview=args.preview,
            allow_dirty=args.allow_dirty,
        )
        _emit(provenance)
        return 0

    if cmd == "export-check":
        trusted_cfg = _load_checkout_config(args.trusted_root, config, args.config) if args.trusted_root else None
        result = export_check(
            config,
            args.package,
            version=args.version,
            build=not args.no_build,
            allow_dirty=args.allow_dirty,
            trusted_config=trusted_cfg,
        )
        _emit(result)
        return 0

    if cmd == "verify-takeover":
        takeover_check(args.baseline, args.staged, config.package(args.package))
        _emit({"status": "passed", "package": args.package})
        return 0

    if cmd == "verify-consumer":
        src_cfg = _load_checkout_config(args.source_root, config, args.config) if args.source_root else config
        result = verify_consumer(
            src_cfg,
            args.package,
            args.version,
            destination=args.output_dir,
            use_swift_build_only=args.swift_build_only,
            trusted_config=config,
        )
        _emit(result)
        return 0

    if cmd == "publish":
        src_cfg = _load_checkout_config(args.source_root, config, args.config) if args.source_root else config
        try:
            result = publish_package(
                config,
                args.package,
                args.version,
                source_config=src_cfg,
                mirror_root=args.local_remotes,
                mode=args.mode,
                strategy=args.strategy,
                interrupt=args.interrupt,
                skip_xcodebuild=args.skip_xcodebuild,
            )
        except (ValueError, RuntimeError, OSError, InterruptedError) as error:
            failed = {
                "status": "incomplete",
                "package": args.package,
                "version": args.version,
                "error": str(error),
                "note": "A public tag may already exist; inspect refs before retrying.",
            }
            if args.result_file:
                write_json(args.result_file, failed)
            _emit(failed)
            return 1
        if args.result_file:
            write_json(args.result_file, result)
        write_github_output(
            {
                "status": str(result.get("status", "")),
                "package": str(result.get("package", "")),
                "version": str(result.get("version", "")),
                "tag": str(result.get("tag", "")),
                "sourceCommit": str(result.get("sourceCommit", "")),
                "publicationCommit": str(result.get("publicationCommit", "")),
                "pullRequest": str(result.get("pullRequest", "")),
                "takeover": str(result.get("takeover", False)).lower(),
            }
        )
        _emit(result)
        return 0

    if cmd == "queue":
        if (args.plan_runners or args.group_output or args.collect) and not args.plan_file:
            raise ValueError("Grouped queue operations require --plan-file")
        if args.plan_runners:
            groups = queue_groups(config, GitHubForge())
            write_json(args.plan_file, groups)
            # Only scheduling data belongs in the Actions matrix. Release history can be large.
            matrix = [
                {"index": index, "runner": group["runner"], "package": group.get("package", "")}
                for index, group in enumerate(groups)
            ]
            write_github_output({
                "groups": json.dumps({"include": matrix}, separators=(",", ":")),
                "trusted_sha": git(config.root, "rev-parse", "HEAD"),
            })
            _emit(matrix)
            return 0
        if args.group_output or args.collect:
            groups = load_json(args.plan_file)
            if not isinstance(groups, list) or not groups:
                raise ValueError("Expected a non-empty queue plan")
            if args.group_output:
                if args.group_index is None or not 0 <= args.group_index < len(groups):
                    raise ValueError("Expected a valid --group-index for the queue plan")
                pending, skipped = discover_queue(config, group=groups[args.group_index])
                write_json(args.group_output, {"pending": pending, "skipped": skipped})
                return 0
            pending, skipped = collect_queue(config, args.collect, groups)
        else:
            pending, skipped = discover_queue(config)
        broken = [s for s in skipped if s.get("status") == "incomplete"]
        matrix = json.dumps({"include": pending}, separators=(",", ":"))
        write_github_output(
            {
                "pending": str(bool(pending)).lower(),
                "matrix": matrix,
                "broken": str(bool(broken)).lower(),
                "broken_items": json.dumps(
                    [{k: i.get(k, "") for k in ("package", "version", "error")} for i in broken],
                    separators=(",", ":"),
                ),
            }
        )
        append_github_summary(
            "Publication queue\n\n```json\n"
            + json.dumps({"pending": pending, "skipped": skipped}, indent=2)
            + "\n```\n"
        )
        _emit({"pending": pending, "skipped": skipped})
        return 0

    if cmd == "batch-status":
        plan = json.loads(args.plan_json or os.environ.get("RELEASE_PLAN", "[]"))
        forge = GitHubForge()
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        repo_full = os.environ.get("GITHUB_REPOSITORY", config.repository.full_name)
        with tempfile.TemporaryDirectory(prefix="spmcast-status-") as temp_str:
            temp = Path(temp_str)
            jobs = collect_batch_artifacts(
                plan,
                lambda name: forge.download_run_artifact(repo_full, run_id, name, temp / name) if run_id else None,
            )
            summary = summarize_batch_status(plan, jobs)
        if args.output_file:
            write_json(args.output_file, summary)
        append_github_summary(
            f"Customer publication: **{summary['status']}**\n\n```json\n"
            + json.dumps(summary, indent=2)
            + "\n```\n"
        )
        _emit(summary)
        return 1 if summary["status"] == "incomplete" else 0

    if cmd == "abandon":
        forge = GitHubForge()
        env = os.environ
        run_url = (
            f"{env.get('GITHUB_SERVER_URL')}/{env.get('GITHUB_REPOSITORY')}/actions/runs/{env.get('GITHUB_RUN_ID')}"
            if env.get("GITHUB_RUN_ID")
            else "local-cli"
        )
        plan = check_abandon(config, forge, args.package, args.version)
        outputs: dict[str, str] = {"proceed": "false"}
        if plan is None:
            _emit({"status": "already_discarded", "package": args.package, "version": args.version})
        elif args.step == "public":
            with tempfile.TemporaryDirectory(prefix="spmcast-abandon-") as temp_str:
                clone = Path(temp_str) / "publication"
                run(["git", "clone", "--quiet", "--no-checkout", config.trusted_write_url(args.package), clone])
                waiting = discard_public_side(config, forge, args.package, args.version, clone, plan["base"], run_url)
            if waiting:
                _emit({"status": waiting[0], "revertPullRequest": waiting[1]["html_url"]})
            else:
                outputs = {"proceed": "true", "branch": plan["branch"]}
                _emit({"status": "public_discarded", "branch": plan["branch"]})
        else:
            pr_num = rollback_monorepo_side(config, forge, args.package, args.version, plan, run_url=run_url)
            _emit({"status": "rolled_back", "rollbackPullRequestNumber": pr_num})
        write_github_output(outputs)
        return 0

    if cmd == "anchor":
        tag = validate_anchor(config, args.package, args.version, args.sha)
        write_github_output({"tag": tag})
        print(tag)
        return 0

    if cmd == "maintenance":
        if args.maint_command == "create":
            res = create_maintenance_branch(config, args.package, args.version, dry_run=args.dry_run)
        else:
            res = {"branch": validate_target_branch(config, args.ref)}
        write_github_output({"branch": res["branch"]})
        _emit(res)
        return 0

    if cmd == "import":
        res = import_repository(
            config,
            source_repo=args.repo,
            tag=args.tag,
            key=args.key,
            dest_path=args.dest,
            mode=args.mode,
            ref=args.ref,
        )
        _emit(res)
        return 0

    if cmd == "generate-github":
        written = write_workflow_files(
            config,
            mode=args.mode,
            workflow_repo=args.workflow_repo,
            workflow_ref=args.workflow_ref,
            cli_spec=args.cli_spec,
            include_issue_forms=not args.no_issue_forms,
        )
        _emit({
            "mode": args.mode,
            "written": written,
            "requiredSetup": [
                "Verify that all runners can clone the pinned CLI source without release credentials.",
                f"Configure required reviewers on the {config.publication.environment} environment.",
                "Restrict creation and updates of release/** branches to release maintainers with a ruleset.",
            ],
        })
        return 0

    if cmd == "xcode":
        line = xcode_env_line(config, args.package)
        if line:
            print(line)
        return 0

    if cmd == "runner":
        print(f"runner={config.runner_for(args.package)}")
        if args.include_repository:
            print(f"repository={config.package(args.package).repo_name()}")
        return 0

    if cmd == "preflight-publish":
        src_cfg = _load_checkout_config(args.source_root, config, args.config)
        result = preflight_publish(
            config,
            src_cfg,
            args.package,
            args.version,
            args.source_sha,
            mode=args.mode,
            caller_repo=args.caller_repo,
            dispatch_ref=args.dispatch_ref,
        )
        write_github_output(
            {
                "runner": result["runner"],
                "owner": result["owner"],
                "repository": result["repository"],
                "read_owner": result["readOwner"],
                "read_repositories": result["readRepositories"],
                "trusted_sha": result["trustedSha"],
                "bot_login": result["botLogin"],
                "visibility": result["visibility"],
                "strategy": result["strategy"],
                "source_line": result["sourceLine"],
            }
        )
        _emit(result)
        return 0

    if cmd == "repo-meta":
        if args.assert_repo and args.assert_repo != config.repository.full_name:
            raise ValueError(
                f"Caller repository {args.assert_repo!r} does not match configured {config.repository.full_name!r}"
            )
        allow_repos: list[str] = [config.repository.name]
        other_owners: set[str] = set()
        for repo in config.allowlist.values():
            owner = repo.split("/", 1)[0] if "/" in repo else config.repository.owner
            name = repo.split("/", 1)[-1]
            if owner == config.repository.owner:
                if name not in allow_repos:
                    allow_repos.append(name)
            else:
                other_owners.add(owner)
        if args.require_single_owner and config.publication.visibility == "private" and other_owners:
            raise ConfigError(
                f"Private workspace allowlist spans multiple owners ({config.repository.owner}, "
                f"{', '.join(sorted(other_owners))}); single-owner queue read token cannot cover all repositories"
            )
        meta: dict[str, Any] = {
            "owner": config.repository.owner,
            "repository": config.repository.name,
            "fullRepository": config.repository.full_name,
            "defaultBranch": config.repository.default_branch,
            "botLogin": config.publication.bot.login,
            "visibility": config.publication.visibility,
            "strategy": config.publication.strategy,
            "allowlistRepositories": ",".join(allow_repos),
        }
        gh_out: dict[str, str] = {
            "owner": meta["owner"],
            "repository": meta["repository"],
            "full_repository": meta["fullRepository"],
            "default_branch": meta["defaultBranch"],
            "bot_login": meta["botLogin"],
            "visibility": meta["visibility"],
            "strategy": meta["strategy"],
            "allowlist_repositories": meta["allowlistRepositories"],
        }
        if args.package:
            pkg_owner, pkg_repo = config.allowlisted_owner_repo(args.package)
            meta["packageOwner"] = pkg_owner
            meta["packageRepository"] = pkg_repo
            gh_out["package_owner"] = pkg_owner
            gh_out["package_repository"] = pkg_repo
        write_github_output(gh_out)
        _emit(meta)
        return 0

    if cmd == "scope-hint":
        paths = git(config.root, "diff", "--name-only", f"{args.base}...{args.head}").splitlines()
        for warning in scope_warnings(args.title, paths, config):
            print("::warning title=PR title scope::" + warning)
        return 0

    if cmd == "rehearse":
        evidence = run_rehearsal(config.root, quick=not args.full_xcodebuild, keep_dir=args.keep_dir)
        _emit(evidence)
        return 0

    raise ValueError(f"Unhandled command: {cmd}")
