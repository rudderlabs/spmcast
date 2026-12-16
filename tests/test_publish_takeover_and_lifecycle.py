"""Tests for publication (reviewed-PR + direct-push), takeover, abandon, anchor, maintenance, and notes."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from spmcast.abandon import check_abandon, discard_public_side, rollback_monorepo_side
from spmcast.anchor import validate_anchor
from spmcast.ci import unpublished_external_dependencies
from spmcast.config import ConfigError, load_config
from spmcast.git_utils import commit_all, file_hashes, git, isolated_env, load_json, run, write_json
from spmcast.maintenance import create_maintenance_branch, source_line, validate_target_branch
from spmcast.notes import previous_semver_tag, render_release_body
from spmcast.policy import inventory_problems, sync_dependency_policy, sync_shared_markers
from spmcast.publish import (
    is_pr_marked_discarded,
    preflight_publish,
    publish_package,
    takeover_check,
    validate_pr_identity,
    verify_merged,
    verify_tree,
)
from spmcast.queue import collect_queue, discover_queue, queue_groups, release_state, summarize_batch_status
from spmcast.rehearse import LocalModeledForge, _init_bare_remote

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "template"


class PublicationAndLifecycleTests(unittest.TestCase):
    def _setup_workspace(self, tmp: Path):
        work = tmp / "mono"
        remotes = tmp / "remotes"
        shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
        run(["git", "init", "--quiet", "-b", "main", work])
        git(work, "config", "user.name", "Dev")
        git(work, "config", "user.email", "dev@example.com")
        cfg = load_config(work)
        sync_dependency_policy(cfg)
        sync_shared_markers(cfg)
        commit_all(work, "chore: init", check_whitespace=False)
        mono_remote = remotes / "acme-swift-monorepo.git"
        _init_bare_remote(mono_remote, "main", protect=False, seed_readme=False)
        git(work, "remote", "add", "origin", str(mono_remote))
        git(work, "push", "--quiet", "-u", "origin", "main")
        for key, pkg in cfg.packages.items():
            _init_bare_remote(remotes / f"{pkg.repo_name()}.git", "main", protect=True, seed_readme=True)
        cfg = load_config(work)
        forge = LocalModeledForge(tmp / "forge.json", remotes, "acme", "acme-release-bot[bot]")
        mirror_map = {cfg.package_url(k): remotes / f"{p.repo_name()}.git" for k, p in cfg.packages.items()}
        return work, remotes, cfg, forge, mirror_map

    def test_release_ancestry_rejects_tag_collisions_and_unpushed_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _, cfg, _, _ = self._setup_workspace(Path(tmp))
            main = git(work, "rev-parse", "HEAD")
            self.assertEqual(source_line(cfg, "core", main, "1.0.0"), "main")
            git(work, "commit", "--allow-empty", "-m", "unpublished change")
            other = git(work, "rev-parse", "HEAD")
            with self.assertRaisesRegex(ValueError, "neither"):
                source_line(cfg, "core", other, "1.0.0")
            for tag in ("origin/main", "main"):
                git(work, "tag", tag, other)
                with self.assertRaisesRegex(ValueError, "Tag conflicts"):
                    source_line(cfg, "core", other, "1.0.0")
                with self.assertRaisesRegex(ValueError, "Tag conflicts"):
                    validate_anchor(cfg, "core", "1.0.0", main)

    def test_queue_requires_the_exact_destination_tracking_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("spmcast.queue.verify_merged") as verify:
            work, _, cfg, forge, _ = self._setup_workspace(Path(tmp))
            git(work, "commit", "--allow-empty", "-m", "unmerged publication")
            sha = git(work, "rev-parse", "HEAD")
            git(work, "tag", "1.0.0", sha)
            git(work, "tag", "origin/main", sha)

            def state():
                return release_state(cfg, forge, work, "core", "1.0.0", sha, [{"tag_name": "1.0.0"}], "main")

            # A tag named origin/main cannot replace a branch that lacks the publication.
            with self.assertRaises(RuntimeError):
                state()
            git(work, "update-ref", "-d", "refs/remotes/origin/main")
            git(work, "tag", "refs/remotes/origin/main", sha)
            with self.assertRaises(RuntimeError):
                state()
            verify.assert_not_called()

            git(work, "update-ref", "refs/remotes/origin/main", sha)
            self.assertIsNone(state())
            verify.assert_called_once_with(work, cfg, "core", "1.0.0", sha)

    def test_queue_groups_follow_release_runners_and_trusted_xcode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, _, cfg, forge, mirrors = self._setup_workspace(root)
            self.assertEqual(queue_groups(cfg, forge)[0]["items"], [])
            raw = load_json(cfg.config_path)
            raw["packages"]["core"]["runner"] = "macos-26"
            raw["packages"]["networking"]["runner"] = "macos-26"
            write_json(cfg.config_path, raw)
            commit_all(work, "release on macos-26")
            for key in cfg.packages:
                tag = cfg.package(key).component + "-1.0.0"
                git(work, "tag", tag)
                forge.add_source_release(cfg.repository.full_name, tag)
            del raw["packages"]["core"]["runner"]
            raw["packages"]["networking"]["xcode"] = "26.2"
            write_json(cfg.config_path, raw)
            commit_all(work, "change current runner and Xcode")
            git(work, "push", "--quiet", "origin", "main")
            cfg = load_config(work)
            groups = queue_groups(cfg, forge)
            self.assertEqual(
                {g["package"]: g["runner"] for g in groups},
                {"core": "macos-26", "networking": "macos-26", "analytics": "macos-15"},
            )
            groups.reverse()
            for index, group in enumerate(groups):
                pending, skipped = discover_queue(cfg, forge=forge, mirror_map=mirrors, group=group)
                self.assertEqual(skipped, [])
                write_json(root / f"queue-{index}.json", {"pending": pending, "skipped": skipped})
            pending, skipped = collect_queue(cfg, root, groups)
            self.assertEqual([i["package"] for i in pending], list(cfg.topological_order()))
            with self.assertRaises(FileNotFoundError):
                collect_queue(cfg, root, groups + [groups[0]])
            with self.assertRaisesRegex(ValueError, "Unexpected or duplicate"):
                collect_queue(cfg, root, list(reversed(groups)))

            # A historical runner loses eligibility when the trusted allowlist changes.
            raw["ci"]["allowedRunners"] = ["macos-15"]
            del raw["packages"]["networking"]["runner"]
            write_json(cfg.config_path, raw)
            restricted = queue_groups(load_config(work), forge)
            self.assertEqual([g["runner"] for g in restricted], ["macos-15"])
            self.assertEqual({e["package"] for e in restricted[0]["errors"]}, {"core", "networking"})

            git(work, "tag", "-f", "core-kit-1.0.0")
            core = next(g for g in groups if g["package"] == "core")
            pending, skipped = discover_queue(cfg, forge=forge, mirror_map=mirrors, group=core)
            self.assertEqual(pending, [])
            self.assertIn("changed after queue planning", skipped[0]["error"])

    @unittest.skipUnless(shutil.which("swift"), "swift toolchain not installed")
    def test_export_is_independent_of_job_environment(self) -> None:
        from spmcast.export import export_package

        with tempfile.TemporaryDirectory() as tmp:
            work, _, cfg, _, _ = self._setup_workspace(Path(tmp))
            manifest = work / "Package.swift"
            text = manifest.read_text().replace("import PackageDescription", "import PackageDescription\nimport Foundation")
            text = text.replace('resources: [.process("Resources")]', 'resources: [.process("Resources")], '
                                'swiftSettings: [.define(ProcessInfo.processInfo.environment["JOB_SETTING"] ?? "STABLE")]')
            manifest.write_text(text)
            commit_all(work, "read a job-specific manifest setting")
            sha = git(work, "rev-parse", "HEAD")
            dest = Path(tmp) / "export"
            with patch.dict(os.environ, JOB_SETTING="PUBLISH"):
                provenance = export_package(cfg, "core", "1.0.0", dest)
            self.assertIn("STABLE", (dest / "Package.swift").read_text())
            with patch.dict(os.environ, JOB_SETTING="COMPLETE"):
                self.assertEqual(verify_merged(dest, cfg, "core", "1.0.0", sha), provenance)

    @unittest.skipUnless(shutil.which("swift"), "swift toolchain not installed")
    def test_rejects_self_consistent_publication_against_original_commit(self) -> None:
        from spmcast.export import export_package

        with tempfile.TemporaryDirectory() as tmp:
            work, remotes, cfg, forge, mirrors = self._setup_workspace(Path(tmp))
            sha = git(work, "rev-parse", "HEAD")
            git(work, "tag", "core-kit-1.0.0")
            forge.add_source_release(cfg.repository.full_name, "core-kit-1.0.0")
            dest = Path(tmp) / "export"
            provenance = export_package(cfg, "core", "1.0.0", dest)
            (work / "LICENSE").write_text("uncommitted change")
            self.assertEqual(verify_merged(dest, cfg, "core", "1.0.0", sha), provenance)
            (dest / "LICENSE").write_text("uncommitted change")
            provenance["fileHashes"] = file_hashes(dest)
            write_json(dest / ".publication.json", provenance)
            self.assertEqual(verify_tree(dest), provenance)
            with self.assertRaisesRegex(ValueError, "fresh source export"):
                verify_merged(dest, cfg, "core", "1.0.0", sha)
            self.assertEqual(git(work, "worktree", "list", "--porcelain").count("worktree "), 1)

            run(["git", "init", "--quiet", "-b", "main", dest])
            git(dest, "config", "user.name", "Dev")
            git(dest, "config", "user.email", "dev@example.com")
            commit_all(dest, "publish edited tree")
            git(dest, "tag", "1.0.0")
            bare = remotes / "acme-core-kit.git"
            # Local fixture with an existing tag and matching destination metadata.
            git(bare, "fetch", str(dest), "+refs/heads/main:refs/heads/main", "refs/tags/1.0.0:refs/tags/1.0.0")
            with self.assertRaisesRegex(ValueError, "Existing tag conflicts"):
                publish_package(cfg, "core", "1.0.0", mirror_root=remotes)
            pending, skipped = discover_queue(cfg, forge=forge, mirror_map=mirrors)
            self.assertEqual(pending, [])
            self.assertIn("fresh source export", skipped[0]["error"])

    def test_takeover_blocks_workflows_then_succeeds_with_byte_identical_sources(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, remotes, cfg, forge, mirror_map = self._setup_workspace(tmp)

            # Replace acme-core-kit bare remote with a legacy pre-monorepo repository at tag 1.0.0!
            core_bare = remotes / "acme-core-kit.git"
            shutil.rmtree(core_bare)
            _init_bare_remote(core_bare, "main", protect=False, seed_readme=False)
            legacy = tmp / "legacy-core"
            run(["git", "clone", "--quiet", str(core_bare), legacy])
            git(legacy, "config", "user.name", "Legacy Maintainer")
            git(legacy, "config", "user.email", "legacy@example.com")

            # Seed identical Sources/ (with vendored SharedHelpers already in place as exported)
            # plus legacy Tests/ and .github/workflows/ci.yml.
            from spmcast.export import export_package

            staged = tmp / "staged-core"
            export_package(cfg, "core", "1.0.0", staged)
            shutil.copytree(staged / "Sources", legacy / "Sources")
            (legacy / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n// Legacy formatted manifest\nimport PackageDescription\n'
                'let package = Package(\n'
                '    name: "acme-core-kit",\n'
                '    platforms: [.iOS(.v15), .macOS(.v13)],\n'
                '    products: [.library(name: "CoreKit", targets: ["CoreKit"])],\n'
                '    targets: [\n'
                '        .target(name: "CoreKit", resources: [.process("Resources")]),\n'
                '        .testTarget(name: "CoreKitTests", dependencies: ["CoreKit"])\n'
                '    ]\n'
                ')\n',
                encoding="utf-8",
            )
            (legacy / "Tests/CoreKitTests").mkdir(parents=True)
            (legacy / "Tests/CoreKitTests/OldTests.swift").write_text("import XCTest\n", encoding="utf-8")
            (legacy / ".github/workflows").mkdir(parents=True)
            (legacy / ".github/workflows/ci.yml").write_text("name: old\n", encoding="utf-8")
            commit_all(legacy, "chore: legacy 1.0.0", check_whitespace=False)
            git(legacy, "tag", "1.0.0")
            git(legacy, "push", "--quiet", "origin", "main", "refs/tags/1.0.0")

            # First check: takeover_check passes on exact Sources + semantically equal Package.swift!
            takeover_check(legacy, staged, cfg.package("core"))

            # Tamper Sources/ -> takeover_check must fail!
            bad_stage = tmp / "bad-stage"
            shutil.copytree(staged, bad_stage)
            (bad_stage / "Sources/CoreKit/EventRecord.swift").write_text("// changed\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Sources/ differ"):
                takeover_check(legacy, bad_stage, cfg.package("core"))

            # Publish takeover while .github/workflows exists -> awaiting_takeover!
            old_env = dict(os.environ)
            bot_cfg = tmp / "bot.gitconfig"
            bot_cfg.write_text(
                "[user]\n\tname = acme-release-bot[bot]\n\temail = 123+acme-release-bot[bot]@users.noreply.github.com\n",
                encoding="utf-8",
            )
            os.environ["GIT_CONFIG_GLOBAL"] = str(bot_cfg)
            os.environ["ENABLE_REMOTE_PUBLICATION"] = "true"
            try:
                blocked = publish_package(
                    cfg, "core", "1.0.0", mirror_map=mirror_map, mode="takeover", skip_xcodebuild=True, forge=forge
                )
                self.assertEqual(blocked["status"], "awaiting_takeover")
                self.assertIn(".github/workflows", blocked["reason"])

                # Remove workflows and push to legacy repo -> takeover PR opens and succeeds!
                shutil.rmtree(legacy / ".github")
                git(legacy, "add", "-A")
                git(legacy, "commit", "-m", "chore: remove legacy workflows")
                git(legacy, "push", "--quiet", "origin", "main")

                opened = publish_package(
                    cfg, "core", "1.0.0", mirror_map=mirror_map, mode="takeover", skip_xcodebuild=True, forge=forge
                )
                self.assertEqual(opened["status"], "awaiting_review")
                self.assertEqual(opened["mode"], "takeover")

                forge.merge_pull("acme/acme-core-kit", int(opened["pullRequestNumber"]), tmp / "merges")
                done = publish_package(
                    cfg, "core", "1.0.0", mirror_map=mirror_map, mode="takeover", skip_xcodebuild=True, forge=forge
                )
                self.assertEqual(done["status"], "published")
                self.assertTrue(done["takeover"])
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_rollback_reuses_pushed_revert_after_pr_creation_fails(self) -> None:
        self._check_rollback_retry(with_trailers=False)

    def test_rollback_reuses_revert_with_commit_hook_trailers(self) -> None:
        self._check_rollback_retry(with_trailers=True)

    def _check_rollback_retry(self, *, with_trailers: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, remotes, cfg, forge, mirrors = self._setup_workspace(Path(tmp))
            cfg = replace(cfg, publication=replace(cfg.publication, release_provider="manual"))
            (work / "Packages/CoreKit/version.txt").write_text("1.0.1\n")
            commit_all(work, "chore: release 1.0.1")
            tag = "refs/tags/core-kit-1.0.1"
            git(work, "tag", "core-kit-1.0.1")
            git(work, "push", "--quiet", "origin", "main", tag)
            plan = check_abandon(cfg, forge, "core", "1.0.1", mirror_map=mirrors)
            if with_trailers:
                hooks = Path(tmp) / "hooks"
                hooks.mkdir()
                hook = hooks / "commit-msg"
                hook.write_text(
                    "#!/bin/sh\n"
                    "git interpret-trailers --in-place --trailer 'Signed-off-by: Dev <dev@example.com>' "
                    "--trailer 'Scanned-by: local-check' \"$1\"\n"
                )
                hook.chmod(0o755)
                git(work, "config", "core.hooksPath", str(hooks))
            with patch.object(forge, "create_pull", side_effect=RuntimeError("PR creation failed")):
                with self.assertRaisesRegex(RuntimeError, "PR creation failed"):
                    rollback_monorepo_side(cfg, forge, "core", "1.0.1", plan, mirror_map=mirrors)
            ref = "refs/heads/discard/core/1.0.1"
            pushed = git(work, "ls-remote", "origin", ref).split()[0]
            if with_trailers:
                body = git(work, "show", "-s", "--format=%B", pushed)
                self.assertIn("Signed-off-by: Dev <dev@example.com>\nScanned-by: local-check", body)
            self.assertTrue(git(work, "ls-remote", "origin", tag))

            # Retry from a fresh clone of main without the discard commit.
            (work / "README.md").write_text("Unrelated change\n")
            commit_all(work, "docs: update readme")
            git(work, "push", "--quiet", "origin", "main")
            fresh = Path(tmp) / "retry"
            remote = remotes / "acme-swift-monorepo.git"
            run(["git", "clone", "--quiet", "--single-branch", "--no-local", remote, fresh])
            cfg = replace(load_config(fresh), publication=cfg.publication)
            retry = check_abandon(cfg, forge, "core", "1.0.1", mirror_map=mirrors)
            number = rollback_monorepo_side(cfg, forge, "core", "1.0.1", retry, mirror_map=mirrors)
            self.assertEqual(forge.get_pull(cfg.repository.full_name, number)["head"]["sha"], pushed)
            self.assertEqual(git(work, "ls-remote", "origin", ref).split()[0], pushed)
            self.assertFalse(git(work, "ls-remote", "origin", tag))

    def test_rollback_preserves_divergent_discard_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _, cfg, forge, mirrors = self._setup_workspace(Path(tmp))
            (work / "CHANGELOG.md").write_text("Release 1.0.1\n")
            sha = commit_all(work, "chore: release 1.0.1")
            git(work, "push", "--quiet", "origin", "main")
            ref = "refs/heads/discard/core/1.0.1"
            message = cfg.render_text("discardCommit", key="core", component="core-kit", version="1.0.1", sha=sha)
            plan = {"branch": "main", "component": "core-kit", "tag": "core-kit-1.0.1", "sha": sha, "rollback": None}
            original = git(work, "rev-parse", "HEAD^")
            git(work, "commit", "--allow-empty", "-m", "unrelated work outside main")
            for case, tree, parent, body in (
                ("wrong tree", "HEAD^{tree}", sha, message),
                ("wrong release", f"{original}^{{tree}}", sha, message.replace(sha, original)),
                ("wrong parent", f"{original}^{{tree}}", "HEAD", message),
                ("changed body", f"{original}^{{tree}}", sha, message + " edited\n\nScanned-by: local-check"),
                ("extra prose", f"{original}^{{tree}}", sha, message + "\n\nScanned-by: local-check\nOther work"),
                ("other trailer", f"{original}^{{tree}}", sha, message + "\n\nRelease-As: 2.0.0"),
            ):
                with self.subTest(case=case):
                    tip = git(work, "commit-tree", tree, "-p", parent, "-m", body)
                    git(work, "push", "--quiet", "origin", f"{tip}:{ref}")
                    with self.assertRaisesRegex(ValueError, "discard/core/1.0.1"):
                        rollback_monorepo_side(cfg, forge, "core", "1.0.1", plan, mirror_map=mirrors)
                    self.assertEqual(git(work, "ls-remote", "origin", ref).split()[0], tip)
                    self.assertEqual(forge.list_pulls(cfg.repository.full_name, "acme", "discard/core/1.0.1"), [])
                    git(work, "push", "--quiet", "origin", f":{ref}")

    def test_abandon_discards_unpublished_version_and_refuses_tagged_version(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, remotes, cfg, forge, mirror_map = self._setup_workspace(tmp)

            # Simulate a release commit on main that changes only Release Please files for core 1.0.1.
            (work / "Packages/CoreKit/version.txt").write_text("1.0.1\n", encoding="utf-8")
            (work / "Packages/CoreKit/Sources/CoreKit/Version.swift").write_text(
                'public enum CoreKitVersion {\n    public static let current = "1.0.1"\n}\n',
                encoding="utf-8",
            )
            (work / "Packages/CoreKit/CHANGELOG.md").write_text("# Changelog\n\n## 1.0.1\n\n* fix\n", encoding="utf-8")
            mdata = load_json(work / ".release-please-manifest.json")
            mdata["Packages/CoreKit"] = "1.0.1"
            write_json(work / ".release-please-manifest.json", mdata)
            rel_sha = commit_all(work, "chore(release): core-kit 1.0.1", check_whitespace=False)
            git(work, "tag", "core-kit-1.0.1")
            git(work, "push", "--quiet", "origin", "main", "refs/tags/core-kit-1.0.1")
            forge.add_source_release("acme/acme-swift-monorepo", "core-kit-1.0.1")
            # Record merged release PR in modeled forge for commit_pulls lookup.
            state = load_json(tmp / "forge.json")
            state["pulls"].setdefault("acme/acme-swift-monorepo", []).append(
                {
                    "number": 1,
                    "state": "closed",
                    "merged": True,
                    "merge_commit_sha": rel_sha,
                    "body": "Release PR for core-kit 1.0.1",
                    "user": {"login": "acme-release-bot[bot]"},
                    "head": {"ref": "release-please--branches--main"},
                    "base": {"ref": "main"},
                }
            )
            write_json(tmp / "forge.json", state)

            bot_cfg = tmp / "bot.gitconfig"
            bot_cfg.write_text(
                "[user]\n\tname = acme-release-bot[bot]\n\temail = 123+acme-release-bot[bot]@users.noreply.github.com\n"
                f'[url "{remotes.as_uri()}/"]\n\tinsteadOf = https://github.com/acme/\n',
                encoding="utf-8",
            )
            old_env = dict(os.environ)
            os.environ["GIT_CONFIG_GLOBAL"] = str(bot_cfg)
            os.environ["ENABLE_REMOTE_PUBLICATION"] = "true"
            try:
                cfg = load_config(work)
                opened = publish_package(
                    cfg, "core", "1.0.1", mirror_map=mirror_map, skip_xcodebuild=True, forge=forge
                )
                self.assertEqual(opened["status"], "awaiting_review")

                # Abandon step 1: check + discard open public PR.
                plan = check_abandon(cfg, forge, "core", "1.0.1", mirror_map=mirror_map)
                self.assertIsNotNone(plan)
                clone = tmp / "pub-clone"
                run(["git", "clone", "--quiet", "--no-checkout", str(remotes / "acme-core-kit.git"), clone])
                waiting = discard_public_side(cfg, forge, "core", "1.0.1", clone, plan["base"], "run://1")
                self.assertIsNone(waiting)

                # Abandon step 2: rollback monorepo side -> opens PR, adds BEGIN_COMMIT_OVERRIDE, deletes tag!
                rollback_num = rollback_monorepo_side(
                    cfg, forge, "core", "1.0.1", plan, run_url="run://1", mirror_map=mirror_map
                )
                self.assertGreater(rollback_num, 0)
                rel_pr = forge.get_pull("acme/acme-swift-monorepo", 1)
                self.assertIn("BEGIN_COMMIT_OVERRIDE", rel_pr["body"])
                self.assertEqual(forge.list_releases("acme/acme-swift-monorepo"), [])

                # Concurrent publication race: if a destination tag appears before rollback deletes source, abort!
                (work / "Packages/CoreKit/version.txt").write_text("1.0.2\n", encoding="utf-8")
                (work / "Packages/CoreKit/Sources/CoreKit/Version.swift").write_text(
                    'public enum CoreKitVersion {\n    public static let current = "1.0.2"\n}\n',
                    encoding="utf-8",
                )
                mdata = load_json(work / ".release-please-manifest.json")
                mdata["Packages/CoreKit"] = "1.0.2"
                write_json(work / ".release-please-manifest.json", mdata)
                rel2_sha = commit_all(work, "chore(release): core-kit 1.0.2", check_whitespace=False)
                git(work, "tag", "core-kit-1.0.2")
                git(work, "push", "--quiet", "origin", "main", "refs/tags/core-kit-1.0.2")
                forge.add_source_release("acme/acme-swift-monorepo", "core-kit-1.0.2")
                state = load_json(tmp / "forge.json")
                state["pulls"]["acme/acme-swift-monorepo"].append(
                    {
                        "number": 2,
                        "state": "closed",
                        "merged": True,
                        "merge_commit_sha": rel2_sha,
                        "body": "Release PR for core-kit 1.0.2",
                        "user": {"login": "acme-release-bot[bot]"},
                        "head": {"ref": "release-please--branches--main"},
                        "base": {"ref": "main"},
                    }
                )
                write_json(tmp / "forge.json", state)
                plan2 = check_abandon(cfg, forge, "core", "1.0.2", mirror_map=mirror_map)
                self.assertIsNotNone(plan2)
                # Simulate a concurrent publisher pushing tag 1.0.2 on destination before rollback runs!
                race_clone = tmp / "race-clone"
                run(["git", "clone", "--quiet", str(remotes / "acme-core-kit.git"), race_clone])
                git(race_clone, "tag", "1.0.2")
                git(race_clone, "push", "--quiet", "origin", "refs/tags/1.0.2")
                with self.assertRaisesRegex(ValueError, "already public"):
                    rollback_monorepo_side(cfg, forge, "core", "1.0.2", plan2, run_url="run://2", mirror_map=mirror_map)
                # Source release must still exist because rollback aborted before deleting it!
                self.assertTrue(any(r["tag_name"] == "core-kit-1.0.2" for r in forge.list_releases("acme/acme-swift-monorepo")))
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_anchor_maintenance_notes_and_batch_status(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            work, _, cfg, _, _ = self._setup_workspace(tmp)
            head = git(work, "rev-parse", "HEAD")
            self.assertEqual(validate_anchor(cfg, "core", "1.0.0", head), "core-kit-1.0.0")
            with self.assertRaisesRegex(ValueError, "differs"):
                validate_anchor(cfg, "core", "2.0.0", head)

            self.assertEqual(validate_target_branch(cfg, "main"), "main")
            self.assertEqual(validate_target_branch(cfg, "release/core-1.0.x"), "release/core-1.0.x")
            with self.assertRaises(ValueError):
                validate_target_branch(cfg, "feature/random")

            # Maintenance dry-run refuses when main is still on 1.0.x.
            git(work, "tag", "core-kit-1.0.0")
            with self.assertRaisesRegex(ValueError, "still on 1.0.0"):
                create_maintenance_branch(cfg, "core", "1.0.0", dry_run=True)

            # Release notes & previous_semver_tag
            self.assertEqual(previous_semver_tag(["0.9.0", "1.0.0", "1.1.0", "beta"], "1.1.0"), "1.0.0")
            body = render_release_body(
                cfg,
                cfg.package("core"),
                "1.0.0",
                "# Changelog\n\n## 1.0.0\n\n### Features\n\n* **core:** add record ([#5](https://github.com/acme/acme-swift-monorepo/issues/5))\n",
                {"sourceCommit": head, "sourceRepository": "acme/acme-swift-monorepo"},
                previous="0.9.0",
                online=False,
            )
            self.assertIn("# Acme CoreKit 1.0.0", body)
            self.assertIn("## Features", body)
            self.assertIn("compare/0.9.0...1.0.0", body)

            # Batch status aggregation
            summary = summarize_batch_status(
                [{"package": "core", "version": "1.0.0", "sha": head}],
                {
                    ("core", "1.0.0"): {
                        "result": "success",
                        "outputs": {
                            "status": "published",
                            "package": "core",
                            "version": "1.0.0",
                            "sourceCommit": head,
                            "tag": "1.0.0",
                            "publicationCommit": "b" * 40,
                        },
                    }
                },
            )
            self.assertEqual(summary["status"], "published")
            self.assertEqual(summarize_batch_status([], {})["status"], "no_release")

            # Anchor must reject an earlier commit where version.txt did not exist (#13)!
            early_work = tmp / "early-repo"
            early_work.mkdir()
            run(["git", "init", "--quiet", "-b", "main", early_work])
            git(early_work, "config", "user.name", "Dev")
            git(early_work, "config", "user.email", "dev@example.com")
            git(early_work, "config", "gc.auto", "0")
            git(early_work, "config", "maintenance.auto", "false")
            (early_work / "README.md").write_text("# empty\n", encoding="utf-8")
            early_sha = commit_all(early_work, "chore: before packages", check_whitespace=False)
            shutil.copytree(TEMPLATE_DIR, early_work, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            commit_all(early_work, "feat: add packages", check_whitespace=False)
            with self.assertRaisesRegex(ValueError, "does not exist at commit"):
                validate_anchor(load_config(early_work), "core", "1.0.0", early_sha)

            # Anchor with versionCheck: false must require a directory ('tree'), not a regular file ('blob') (#15)!
            blob_work = tmp / "blob-repo"
            blob_work.mkdir()
            run(["git", "init", "--quiet", "-b", "main", blob_work])
            git(blob_work, "config", "user.name", "Dev")
            git(blob_work, "config", "user.email", "dev@example.com")
            git(blob_work, "config", "gc.auto", "0")
            git(blob_work, "config", "maintenance.auto", "false")
            (blob_work / "Packages").mkdir()
            (blob_work / "Packages/CoreKit").write_text("not a dir\n", encoding="utf-8")
            blob_sha = commit_all(blob_work, "chore: file at package path", check_whitespace=False)
            (blob_work / "Packages/CoreKit").unlink()
            shutil.copytree(TEMPLATE_DIR, blob_work, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            raw_blob = load_json(blob_work / "spmcast.json")
            raw_blob["packages"]["core"]["versionCheck"] = False
            write_json(blob_work / "spmcast.json", raw_blob)
            commit_all(blob_work, "feat: add real dir", check_whitespace=False)
            with self.assertRaisesRegex(ValueError, "expected a directory"):
                validate_anchor(load_config(blob_work), "core", "1.0.0", blob_sha)

    def test_preflight_blocks_untrusted_runner_caller_ref_and_url_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, _, trusted, _, _ = self._setup_workspace(tmp)
            head = git(work, "rev-parse", "HEAD")

            # Clean preflight succeeds and returns readRepositories for downstream package.
            ok = preflight_publish(
                trusted,
                trusted,
                "analytics",
                "1.0.0",
                head,
                caller_repo="acme/acme-swift-monorepo",
                dispatch_ref="refs/heads/main",
            )
            self.assertEqual(ok["repository"], "acme-analytics-kit")
            self.assertEqual(ok["readRepositories"], "acme-analytics-kit,acme-core-kit,acme-networking-kit")

            # Source snapshot trying to escalate runner to self-hosted must be blocked by trusted allowedRunners!
            tampered = tmp / "tampered-src"
            shutil.copytree(work, tampered)
            raw = load_json(tampered / "spmcast.json")
            raw["ci"]["allowedRunners"].append("self-hosted-pwn")
            raw["packages"]["core"]["runner"] = "self-hosted-pwn"
            write_json(tampered / "spmcast.json", raw)
            with self.assertRaisesRegex(ConfigError, "allowedRunners"):
                preflight_publish(trusted, load_config(tampered), "core", "1.0.0", head)

            # Wrong caller repository or untrusted branch ref (including wrong release/* line!) must fail!
            with self.assertRaisesRegex(ValueError, "Caller repository"):
                preflight_publish(trusted, trusted, "core", "1.0.0", head, caller_repo="attacker/fork")
            with self.assertRaisesRegex(ValueError, "Dispatch ref"):
                preflight_publish(trusted, trusted, "core", "1.0.0", head, dispatch_ref="refs/heads/feat/evil")
            with self.assertRaisesRegex(ValueError, "Dispatch ref"):
                preflight_publish(
                    trusted, trusted, "core", "1.0.0", head, dispatch_ref="refs/heads/release/networking-1.0.x"
                )
            with self.assertRaisesRegex(ValueError, "Dispatch ref"):
                preflight_publish(
                    trusted, trusted, "core", "1.0.0", head, dispatch_ref="refs/heads/release/core-1.0.x"
                )

            # Private cross-owner allowlist mismatch must fail closed instead of emitting empty readRepositories!
            cross_work = tmp / "cross-owner"
            shutil.copytree(work, cross_work)
            raw_cross = load_json(cross_work / "spmcast.json")
            raw_cross["publication"]["visibility"] = "private"
            raw_cross["packages"]["networking"]["repository"] = "otherorg/acme-networking-kit"
            write_json(cross_work / "spmcast.json", raw_cross)
            allow_cross = load_json(cross_work / "release/allowlist.json")
            allow_cross["repositories"]["networking"] = "otherorg/acme-networking-kit"
            write_json(cross_work / "release/allowlist.json", allow_cross)
            cross_cfg = load_config(cross_work)
            with self.assertRaisesRegex(ValueError, "cannot be scoped cleanly"):
                preflight_publish(cross_cfg, cross_cfg, "networking", "1.0.0", head)

            # URL override disagreeing with allowlisted write URL must fail!
            raw2 = load_json(tampered / "spmcast.json")
            raw2["packages"]["core"]["runner"] = "macos-15"
            raw2["packages"]["core"]["url"] = "https://evil.example/hijack.git"
            write_json(tampered / "spmcast.json", raw2)
            with self.assertRaisesRegex(ValueError, "url override"):
                preflight_publish(trusted, load_config(tampered), "core", "1.0.0", head)

            # Public maintenance release succeeds when `main` dropped an allowlisted dependency that maintenance still needs,
            # while private mode still blocks expanding beyond the trusted dependency graph!
            dropped_main = tmp / "dropped-main"
            shutil.copytree(work, dropped_main, ignore=shutil.ignore_patterns(".git"))
            raw_drop = load_json(dropped_main / "spmcast.json")
            raw_drop["packages"]["networking"]["policies"].pop("CoreKit", None)
            write_json(dropped_main / "spmcast.json", raw_drop)
            pub_res = preflight_publish(
                load_config(dropped_main),
                trusted,
                "networking",
                "1.0.0",
                head,
                caller_repo="acme/acme-swift-monorepo",
                dispatch_ref="refs/heads/main",
            )
            self.assertEqual(pub_res["repository"], "acme-networking-kit")
            self.assertEqual(pub_res["readRepositories"], "acme-core-kit,acme-networking-kit")

            raw_drop["publication"]["visibility"] = "private"
            write_json(dropped_main / "spmcast.json", raw_drop)
            with self.assertRaisesRegex(ConfigError, "exceeds trusted dependency graph"):
                preflight_publish(
                    load_config(dropped_main),
                    trusted,
                    "networking",
                    "1.0.0",
                    head,
                    caller_repo="acme/acme-swift-monorepo",
                    dispatch_ref="refs/heads/main",
                )

    def test_private_read_token_isolation_and_empty_bot_login_rejected(self) -> None:
        import subprocess
        from spmcast.git_utils import anonymous_env

        # anonymous_env must strip BOTH write tokens AND SPMCAST_READ_TOKEN (#5).
        anon = anonymous_env(
            {"PATH": "/usr/bin", "GH_TOKEN": "WRITE_SECRET", "SPMCAST_READ_TOKEN": "READ_ONLY"}
        )
        self.assertNotIn("GH_TOKEN", anon)
        self.assertNotIn("SPMCAST_READ_TOKEN", anon)

        # isolated_env strips write GH_TOKEN and scopes SPMCAST_READ_TOKEN via real `git credential` (#5).
        env = isolated_env(
            authenticated=True,
            base_env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GH_TOKEN": "WRITE_SECRET",
                "SPMCAST_READ_TOKEN": "READ_ONLY",
            },
            allowed_hosts=("github.com",),
            allowed_repos=("acme/acme-core-kit",),
        )
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(env["SPMCAST_READ_TOKEN"], "READ_ONLY")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.useHttpPath")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "true")
        # Allowed https + host + repo + fill(get) -> emits token.
        ok_res = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\npath=acme/acme-core-kit.git\n\n",
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        self.assertIn("password=READ_ONLY", ok_res.stdout)
        # Wrong host, wrong repo, or http protocol -> rejected with no leaked token!
        for payload in [
            "protocol=http\nhost=github.com\npath=acme/acme-core-kit.git\n\n",
            "protocol=https\nhost=evil.example\npath=acme/acme-core-kit.git\n\n",
            "protocol=https\nhost=github.com\npath=acme/other-repo.git\n\n",
        ]:
            denied = subprocess.run(
                ["git", "credential", "fill"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertNotEqual(denied.returncode, 0, f"Credential helper unexpectedly succeeded for {payload!r}")
            self.assertNotIn("READ_ONLY", denied.stdout)
        # Non-get operation (`approve` / `store`) -> emits nothing!
        approve = subprocess.run(
            ["git", "credential", "approve"],
            input="protocol=https\nhost=github.com\npath=acme/acme-core-kit.git\nusername=u\npassword=p\n\n",
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(approve.returncode, 0)
        self.assertEqual(approve.stdout.strip(), "")

        # Empty bot.login in reviewed-pr mode is rejected everywhere (#8).
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, _, cfg, forge, _ = self._setup_workspace(tmp)
            raw = load_json(work / "spmcast.json")
            raw["publication"]["bot"]["login"] = ""
            write_json(work / "spmcast.json", raw)
            bad_cfg = load_config(work)
            self.assertTrue(any("bot.login" in e for e in inventory_problems(bad_cfg)))
            fake_pr = {
                "number": 1,
                "user": {"login": "attacker"},
                "base": {"ref": "main", "repo": {"full_name": "acme/acme-core-kit"}},
                "head": {"ref": "publication/core/1.0.0", "repo": {"full_name": "acme/acme-core-kit"}},
            }
            with self.assertRaisesRegex(ConfigError, "bot.login"):
                validate_pr_identity(bad_cfg, fake_pr, "core", "1.0.0")
            with self.assertRaisesRegex(ConfigError, "bot.login"):
                is_pr_marked_discarded(bad_cfg, forge, fake_pr)
            with self.assertRaisesRegex(ConfigError, "bot.login"):
                discover_queue(bad_cfg, forge=forge)

    def test_direct_push_takeover_and_partial_direct_push_abandon_and_manual_guard(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        from spmcast.export import export_package
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, remotes, cfg, forge, mirror_map = self._setup_workspace(tmp)

            # 1. Direct-push takeover on a legacy repo with existing tag 1.0.0 (#17).
            direct_bare = tmp / "direct-remotes"
            core_bare = direct_bare / "acme-core-kit.git"
            _init_bare_remote(core_bare, "main", protect=False, seed_readme=False)
            legacy = tmp / "legacy-direct"
            run(["git", "clone", "--quiet", str(core_bare), legacy])
            git(legacy, "config", "user.name", "Legacy")
            git(legacy, "config", "user.email", "legacy@example.com")
            staged = tmp / "staged-direct"
            export_package(cfg, "core", "1.0.0", staged)
            shutil.copytree(staged / "Sources", legacy / "Sources")
            (legacy / "Package.swift").write_text((staged / "Package.swift").read_text(encoding="utf-8"), encoding="utf-8")
            commit_all(legacy, "chore: legacy 1.0.0", check_whitespace=False)
            git(legacy, "tag", "1.0.0")
            orig_tag_sha = git(legacy, "rev-parse", "refs/tags/1.0.0")
            git(legacy, "push", "--quiet", "origin", "main", "refs/tags/1.0.0")

            res = publish_package(
                cfg, "core", "1.0.0", mirror_root=direct_bare, mode="takeover", strategy="direct-push", skip_xcodebuild=True
            )
            self.assertEqual(res["status"], "published")
            self.assertTrue(res["takeover"])
            # Existing tag must NOT have moved!
            self.assertEqual(git(core_bare, "rev-parse", "refs/tags/1.0.0"), orig_tag_sha)

            # Retrying direct takeover at the same sourceCommit must succeed idempotently (#9)!
            retry = publish_package(
                cfg, "core", "1.0.0", mirror_root=direct_bare, mode="takeover", strategy="direct-push", skip_xcodebuild=True
            )
            self.assertEqual(retry["status"], "published")
            self.assertTrue(retry["takeover"])
            self.assertTrue(retry.get("reusedTakeover"))

            # Direct takeover must refuse clobbering unapproved post-tag source edits on destination branch (#9)!
            dirty_bare = tmp / "dirty-remotes"
            dirty_core = dirty_bare / "acme-core-kit.git"
            _init_bare_remote(dirty_core, "main", protect=False, seed_readme=False)
            dirty_leg = tmp / "legacy-dirty"
            run(["git", "clone", "--quiet", str(dirty_core), dirty_leg])
            git(dirty_leg, "config", "user.name", "Legacy")
            git(dirty_leg, "config", "user.email", "legacy@example.com")
            shutil.copytree(staged / "Sources", dirty_leg / "Sources")
            (dirty_leg / "Package.swift").write_text((staged / "Package.swift").read_text(encoding="utf-8"), encoding="utf-8")
            commit_all(dirty_leg, "chore: legacy 1.0.0", check_whitespace=False)
            git(dirty_leg, "tag", "1.0.0")
            (dirty_leg / "Sources/CoreKit/PostTagWork.swift").write_text("public let postTag = true\n", encoding="utf-8")
            commit_all(dirty_leg, "feat: post-tag work", check_whitespace=False)
            git(dirty_leg, "push", "--quiet", "origin", "main", "refs/tags/1.0.0")
            with self.assertRaisesRegex(ValueError, "unapproved changes after baseline tag"):
                publish_package(
                    cfg, "core", "1.0.0", mirror_root=dirty_bare, mode="takeover", strategy="direct-push", skip_xcodebuild=True
                )

            # Direct takeover must refuse when configured destination branch (`main`) does not exist (legacy on `master`)!
            master_bare = tmp / "master-remotes"
            master_core = master_bare / "acme-core-kit.git"
            _init_bare_remote(master_core, "master", protect=False, seed_readme=False)
            master_leg = tmp / "legacy-master"
            run(["git", "clone", "--quiet", str(master_core), master_leg])
            git(master_leg, "config", "user.name", "Legacy")
            git(master_leg, "config", "user.email", "legacy@example.com")
            shutil.copytree(staged / "Sources", master_leg / "Sources")
            (master_leg / "Package.swift").write_text((staged / "Package.swift").read_text(encoding="utf-8"), encoding="utf-8")
            commit_all(master_leg, "chore: legacy 1.0.0 on master", check_whitespace=False)
            git(master_leg, "tag", "1.0.0")
            git(master_leg, "push", "--quiet", "origin", "master", "refs/tags/1.0.0")
            with self.assertRaisesRegex(ValueError, "requires existing destination branch main"):
                publish_package(
                    cfg, "core", "1.0.0", mirror_root=master_bare, mode="takeover", strategy="direct-push", skip_xcodebuild=True
                )
            self.assertEqual(git(master_core, "branch", "--list", "main"), "")

            # 2. Direct-push partial failure (interrupted after-commit on 1.0.1) -> abandon reverts destination (#9)!
            raw = load_json(work / "spmcast.json")
            raw["publication"]["strategy"] = "direct-push"
            write_json(work / "spmcast.json", raw)
            commit_all(work, "chore: switch to direct-push", check_whitespace=False)
            (work / "Packages/CoreKit/version.txt").write_text("1.0.1\n", encoding="utf-8")
            (work / "Packages/CoreKit/Sources/CoreKit/Version.swift").write_text(
                'public enum CoreKitVersion {\n    public static let current = "1.0.1"\n}\n', encoding="utf-8"
            )
            mdata = load_json(work / ".release-please-manifest.json")
            mdata["Packages/CoreKit"] = "1.0.1"
            write_json(work / ".release-please-manifest.json", mdata)
            commit_all(work, "chore(release): core-kit 1.0.1", check_whitespace=False)
            git(work, "tag", "core-kit-1.0.1")
            direct_cfg = load_config(work)
            with self.assertRaises(InterruptedError):
                publish_package(
                    direct_cfg, "core", "1.0.1", mirror_root=direct_bare, strategy="direct-push",
                    interrupt="after-commit", skip_xcodebuild=True
                )
            # Abandon public step reverts the stranded untagged 1.0.1 commit on destination main!
            ab_clone = tmp / "abandon-direct-clone"
            run(["git", "clone", "--quiet", "--no-checkout", str(core_bare), ab_clone])
            self.assertIsNone(discard_public_side(direct_cfg, forge, "core", "1.0.1", ab_clone, "main", "run://2"))
            # Now destination main is back to 1.0.0 provenance, so 1.0.1 can publish cleanly!
            retried = publish_package(
                direct_cfg, "core", "1.0.1", mirror_root=direct_bare, strategy="direct-push", skip_xcodebuild=True
            )
            self.assertEqual(retried["status"], "published")

            # 3. Manual provider abandon must refuse reverting a commit that changed Swift implementation code (#9)!
            raw["publication"]["releaseProvider"] = "manual"
            write_json(work / "spmcast.json", raw)
            commit_all(work, "chore: manual provider", check_whitespace=False)
            (work / "Packages/CoreKit/Sources/CoreKit/EventRecord.swift").write_text("// code edit\n", encoding="utf-8")
            commit_all(work, "feat: code + tag together", check_whitespace=False)
            git(work, "tag", "core-kit-1.0.2")
            git(work, "push", "--quiet", "origin", "main")
            manual_cfg = load_config(work)
            direct_mirrors = {manual_cfg.trusted_write_url("core"): core_bare}
            with self.assertRaisesRegex(ValueError, "non-release files"):
                check_abandon(manual_cfg, forge, "core", "1.0.2", mirror_map=direct_mirrors)

    def test_unpublished_dependency_propagates_ls_remote_transport_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work, _, _, _, _ = self._setup_workspace(tmp)
            raw = load_json(work / "spmcast.json")
            raw["repository"]["host"] = "invalid.host.test"
            write_json(work / "spmcast.json", raw)
            bad_host_cfg = load_config(work)
            with self.assertRaises(RuntimeError):
                unpublished_external_dependencies(bad_host_cfg, bad_host_cfg.package("networking"))


if __name__ == "__main__":
    unittest.main()
