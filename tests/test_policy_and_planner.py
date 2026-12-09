"""Tests for shared-access policy, markers, CI planning, and DAG wave release planning."""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from spmcast.config import load_config
from spmcast.git_utils import commit_all, git, run
from spmcast.planner import affected_packages, compute_ci_plan, plan_from_release_please_outputs
from spmcast.policy import (
    check_dependency_markers,
    check_shared_access,
    sync_dependency_policy,
    sync_shared_markers,
    unpinned_actions,
)

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "template"


class PolicyAndPlannerTests(unittest.TestCase):
    def _clone_template(self, root: Path) -> Path:
        work = root / "mono"
        shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
        run(["git", "init", "--quiet", "-b", "main", work])
        git(work, "config", "user.name", "Test")
        git(work, "config", "user.email", "test@example.com")
        git(work, "config", "gc.auto", "0")
        git(work, "config", "maintenance.auto", "false")
        cfg = load_config(work)
        sync_dependency_policy(cfg)
        sync_shared_markers(cfg)
        commit_all(work, "chore: baseline", check_whitespace=False)
        return work

    def test_shared_access_blocks_public_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            cfg = load_config(work)
            check_shared_access(cfg)
            shared_file = work / "Shared/SharedHelpers/Sources/SharedHelpers/StringNormalizer.swift"
            shared_file.write_text("public enum Leaked {}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "public/open"):
                check_shared_access(cfg)

    def test_ci_plan_computes_transitive_dependents_and_docs_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            cfg = load_config(work)
            # Docs-only change runs nothing.
            docs_plan = compute_ci_plan(cfg, ["docs/guide.md"])
            self.assertEqual(docs_plan["test"], [])
            self.assertEqual(docs_plan["export"], [])
            self.assertFalse(docs_plan["policy"])

            # CoreKit change tests Core + Networking + Analytics, exports only Core.
            core_plan = compute_ci_plan(cfg, ["Packages/CoreKit/Sources/CoreKit/EventRecord.swift"])
            self.assertEqual(core_plan["test"], ["core", "networking", "analytics"])
            self.assertEqual(core_plan["export"], ["core"])
            self.assertFalse(core_plan["policy"])

            # With --no-dependents, only Core tests run.
            direct_plan = compute_ci_plan(
                cfg,
                ["Packages/CoreKit/Sources/CoreKit/EventRecord.swift"],
                with_dependents=False,
            )
            self.assertEqual(direct_plan["test"], ["core"])

            # Shared helper change affects all 3 packages and policy!
            shared_plan = compute_ci_plan(
                cfg, ["Shared/SharedHelpers/Sources/SharedHelpers/StringNormalizer.swift"]
            )
            self.assertEqual(shared_plan["test"], ["core", "networking", "analytics"])
            self.assertEqual(shared_plan["export"], ["core", "networking", "analytics"])
            self.assertTrue(shared_plan["policy"])

            # LICENSE change exports all packages.
            lic_plan = compute_ci_plan(cfg, ["LICENSE"])
            self.assertEqual(lic_plan["export"], ["core", "networking", "analytics"])
            self.assertEqual(lic_plan["test"], [])

            # Package README.md change/deletion schedules export check for that package!
            readme_plan = compute_ci_plan(cfg, ["Packages/CoreKit/README.md"])
            self.assertEqual(readme_plan["export"], ["core"])
            self.assertEqual(readme_plan["test"], [])

            # PR cannot escalate runners beyond trusted default branch's allowedRunners!
            pr_work = Path(tmp) / "pr-mono"
            shutil.copytree(work, pr_work)
            import json as _json
            raw = _json.loads((pr_work / "spmcast.json").read_text(encoding="utf-8"))
            raw["ci"]["allowedRunners"].append("self-hosted-evil")
            raw["packages"]["core"]["runner"] = "self-hosted-evil"
            (pr_work / "spmcast.json").write_text(_json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "allowedRunners"):
                compute_ci_plan(load_config(pr_work), None, trusted_config=cfg)
            # Untrusted policy_runner input must also be blocked by trusted allowedRunners!
            with self.assertRaisesRegex(ValueError, "allowedRunners"):
                compute_ci_plan(cfg, None, trusted_config=cfg, policy_runner="self-hosted-evil")
            self.assertEqual(
                compute_ci_plan(cfg, None, trusted_config=cfg, policy_runner="ubuntu-latest")["policy_runner"],
                "ubuntu-latest",
            )

            # Affected helper verifies direct paths.
            self.assertEqual(
                affected_packages(cfg, ["Packages/NetworkingKit/Sources/NetworkingKit/TransportEnvelope.swift"]),
                ["networking"],
            )

    def test_release_plan_orders_dag_waves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            cfg = load_config(work)
            sha = "a" * 40
            outputs = {
                "Packages/AnalyticsKit--release_created": "true",
                "Packages/AnalyticsKit--version": "1.1.0",
                "Packages/AnalyticsKit--sha": sha,
                "Packages/CoreKit--release_created": "true",
                "Packages/CoreKit--version": "1.1.0",
                "Packages/CoreKit--sha": sha,
                "Packages/NetworkingKit--release_created": "true",
                "Packages/NetworkingKit--version": "1.1.0",
                "Packages/NetworkingKit--sha": sha,
            }
            planned = plan_from_release_please_outputs(cfg, outputs)
            self.assertEqual([item["package"] for item in planned["plan"]], ["core", "networking", "analytics"])
            self.assertEqual(
                [[item["package"] for item in wave] for wave in planned["waves"]],
                [["core"], ["networking"], ["analytics"]],
            )

    def test_stale_markers_detected_by_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            cfg = load_config(work)
            check_dependency_markers(cfg, check=True)
            sync_shared_markers(cfg, check=True)
            (work / "Packages/CoreKit/shared-source.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "shared-source.json"):
                sync_shared_markers(cfg, check=True)

    def test_unpinned_action_detector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / ".github/workflows/demo.yml"
            wf.parent.mkdir(parents=True)
            wf.write_text(
                "steps:\n"
                "  - uses: actions/checkout@v4\n"
                "  - uses: actions/checkout@1111111111111111111111111111111111111111\n"
                "  - uses: ./local/action\n",
                encoding="utf-8",
            )
            self.assertEqual(unpinned_actions(root), [".github/workflows/demo.yml: actions/checkout@v4"])

    def test_ci_plan_emits_minimal_per_package_read_scopes_and_trusted_sha(self) -> None:
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            cfg = load_config(work)
            head = git(work, "rev-parse", "HEAD")
            plan = compute_ci_plan(cfg, None, trusted_config=cfg)
            self.assertEqual(plan["trusted_sha"], head)
            self.assertEqual(
                plan["read_scopes"]["core"],
                {"owner": "acme", "repositories": "acme-core-kit"},
            )
            self.assertEqual(
                plan["read_scopes"]["networking"],
                {"owner": "acme", "repositories": "acme-core-kit,acme-networking-kit"},
            )
            self.assertEqual(
                plan["read_scopes"]["analytics"],
                {"owner": "acme", "repositories": "acme-analytics-kit,acme-core-kit,acme-networking-kit"},
            )

            # Multi-owner dependency graph must fail closed to an empty read scope instead of silently dropping owners!
            multi = Path(tmp) / "multi-owner"
            shutil.copytree(work, multi, ignore=shutil.ignore_patterns(".git"))
            allow = _json.loads((multi / "release/allowlist.json").read_text(encoding="utf-8"))
            allow["repositories"]["core"] = "other-org/acme-core-kit"
            (multi / "release/allowlist.json").write_text(_json.dumps(allow, indent=2) + "\n", encoding="utf-8")
            raw = _json.loads((multi / "spmcast.json").read_text(encoding="utf-8"))
            raw["packages"]["core"]["repository"] = "other-org/acme-core-kit"
            (multi / "spmcast.json").write_text(_json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            multi_cfg = load_config(multi)
            multi_plan = compute_ci_plan(multi_cfg, None, trusted_config=multi_cfg)
            self.assertEqual(
                multi_plan["read_scopes"]["core"],
                {"owner": "other-org", "repositories": "acme-core-kit"},
            )
            self.assertEqual(
                multi_plan["read_scopes"]["networking"],
                {"owner": "", "repositories": ""},
            )

            # Candidate dependency graph MUST NOT expand a package's trusted read scope even to allowlisted repos!
            trusted_narrow = Path(tmp) / "trusted-narrow"
            shutil.copytree(work, trusted_narrow, ignore=shutil.ignore_patterns(".git"))
            t_raw = _json.loads((trusted_narrow / "spmcast.json").read_text(encoding="utf-8"))
            t_raw["packages"]["networking"]["policies"].pop("CoreKit", None)
            (trusted_narrow / "spmcast.json").write_text(_json.dumps(t_raw, indent=2) + "\n", encoding="utf-8")
            narrow_trusted_cfg = load_config(trusted_narrow)
            # In trusted config, networking depends only on itself (not core), whereas candidate `cfg` adds CoreKit -> core!
            self.assertEqual(
                narrow_trusted_cfg.upstream_read_scopes("networking"),
                {"acme": ["acme-networking-kit"]},
            )
            with self.assertRaisesRegex(ValueError, "exceeds trusted dependency graph"):
                narrow_trusted_cfg.upstream_read_scopes("networking", dependency_config=cfg)
            narrow_plan = compute_ci_plan(cfg, None, trusted_config=narrow_trusted_cfg)
            self.assertEqual(
                narrow_plan["read_scopes"]["networking"],
                {"owner": "", "repositories": ""},
            )

    def test_release_plan_fails_on_unmapped_or_unallowlisted_paths_and_supports_moved_maintenance_paths(self) -> None:
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            work = self._clone_template(Path(tmp))
            trusted_cfg = load_config(work)
            sha = "a" * 40
            # Unmapped path must raise instead of silently returning an empty release plan!
            with self.assertRaisesRegex(ValueError, "unmapped package path"):
                plan_from_release_please_outputs(
                    trusted_cfg,
                    {
                        "Packages/MovedCore--release_created": "true",
                        "Packages/MovedCore--version": "1.0.1",
                        "Packages/MovedCore--sha": sha,
                    },
                    trusted_config=trusted_cfg,
                )

            # Release Please v4 root-component release (`release_created: "true"` and `paths_released: '["."]'`) must fail!
            with self.assertRaisesRegex(ValueError, "unmapped package path"):
                plan_from_release_please_outputs(
                    trusted_cfg,
                    {
                        "release_created": "true",
                        "version": "1.0.0",
                        "sha": sha,
                        "paths_released": '["."]',
                    },
                    trusted_config=trusted_cfg,
                )
            with self.assertRaisesRegex(ValueError, "unmapped package path"):
                plan_from_release_please_outputs(
                    trusted_cfg,
                    {"paths_released": '["."]'},
                    trusted_config=trusted_cfg,
                )

            # Maintenance checkout with older path succeeds when mapped in work config and allowlisted in trusted_cfg!
            maint = Path(tmp) / "maint"
            shutil.copytree(work, maint, ignore=shutil.ignore_patterns(".git"))
            raw = _json.loads((maint / "spmcast.json").read_text(encoding="utf-8"))
            raw["packages"]["core"]["path"] = "Packages/OldCoreKit"
            (maint / "spmcast.json").write_text(_json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            maint_cfg = load_config(maint)
            planned = plan_from_release_please_outputs(
                maint_cfg,
                {
                    "Packages/OldCoreKit--release_created": "true",
                    "Packages/OldCoreKit--version": "1.0.1",
                    "Packages/OldCoreKit--sha": sha,
                },
                trusted_config=trusted_cfg,
            )
            self.assertEqual(planned["plan"], [{"package": "core", "version": "1.0.1", "sha": sha}])

            # Package present on release branch but NOT in trusted default-branch allowlist must fail closed!
            raw["packages"]["rogue"] = {
                "path": "Packages/RogueKit",
                "component": "rogue-kit",
                "repository": "acme-rogue-kit",
                "target": "RogueKit",
            }
            (maint / "spmcast.json").write_text(_json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            maint_allow = _json.loads((maint / "release/allowlist.json").read_text(encoding="utf-8"))
            maint_allow["repositories"]["rogue"] = "acme-rogue-kit"
            (maint / "release/allowlist.json").write_text(_json.dumps(maint_allow, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside the trusted allowlist"):
                plan_from_release_please_outputs(
                    load_config(maint),
                    {
                        "Packages/RogueKit--release_created": "true",
                        "Packages/RogueKit--version": "1.0.0",
                        "Packages/RogueKit--sha": sha,
                    },
                    trusted_config=trusted_cfg,
                )

    def test_policy_and_github_sync_reject_symlink_escapes(self) -> None:
        from spmcast.github_gen import stale_github_files
        from spmcast.policy import inventory_problems

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text('{"sentinel": true}\n', encoding="utf-8")
            work = self._clone_template(root)
            cfg = load_config(work)

            # 1. Symlinked dependency-requirements.json marker must fail before read/write!
            dep_marker = work / "Packages/CoreKit/dependency-requirements.json"
            dep_marker.unlink()
            dep_marker.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                check_dependency_markers(cfg, check=False)
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"sentinel": true}\n')
            dep_marker.unlink()
            check_dependency_markers(cfg, check=False)

            # 2. Symlinked shared-source.json marker must fail before read/write!
            sh_marker = work / "Packages/CoreKit/shared-source.json"
            sh_marker.unlink()
            sh_marker.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                sync_shared_markers(cfg, check=False)
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"sentinel": true}\n')
            sh_marker.unlink()
            sync_shared_markers(cfg, check=False)

            # 3. Symlinked release-please-config.json must fail in inventory_problems!
            rp_cfg = work / "release-please-config.json"
            rp_cfg.unlink()
            rp_cfg.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                inventory_problems(cfg)
            rp_cfg.unlink()

            # 4. Symlinked workflow file must fail in stale_github_files and unpinned_actions!
            wf = work / ".github/workflows/publish.yml"
            wf.unlink()
            wf.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                stale_github_files(cfg)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                unpinned_actions(work)


if __name__ == "__main__":
    unittest.main()
