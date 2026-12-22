"""Tests for Stage 3 reusable workflows, Stage 2 ejected workflow generator, and CLI commands."""
from __future__ import annotations

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml

from spmcast.cli import main as cli_main
from spmcast.config import DEFAULT_WORKFLOW_SHA, ConfigError, load_config
from spmcast.git_utils import commit_all, git, run, write_github_output
from spmcast.github_gen import MANAGED_WORKFLOWS, stale_github_files, sync_github_files, write_workflow_files
from spmcast.notes import render_whats_changed
from spmcast.policy import PINNED_RE, unpinned_actions

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github/workflows"
TEMPLATE_DIR = REPO_ROOT / "template"
ASSETS_DIR = REPO_ROOT / "src/spmcast/assets"


def _iter_steps(workflow_data: dict):
    for job_name, job in (workflow_data.get("jobs") or {}).items():
        for step in (job.get("steps") or []):
            yield job_name, step


def _checkout(steps: list[dict], path: str | None = None) -> dict:
    return next(
        s for s in steps
        if (s.get("uses") or "").startswith("actions/checkout@")
        and (path is None or (s.get("with") or {}).get("path") == path)
    )


class WorkflowsAndCLITests(unittest.TestCase):
    def _assert_workflow_hardening(self, label: str, data: dict) -> None:
        # 1. Never allow `secrets.*` inside any job or step `if:` expression (GitHub rejects before job start).
        for job_name, job in (data.get("jobs") or {}).items():
            job_if = job.get("if")
            if isinstance(job_if, str):
                self.assertNotIn(
                    "secrets.",
                    job_if,
                    f"{label} job {job_name!r} references secrets.* inside job if: expression",
                )
            for step in job.get("steps") or []:
                step_if = step.get("if")
                if isinstance(step_if, str):
                    self.assertNotIn(
                        "secrets.",
                        step_if,
                        f"{label} job {job_name!r} step {step.get('name')!r} references secrets.* inside if: expression",
                    )
        # 2. Never allow GitHub Actions `${{ ... }}` interpolation inside shell `run:` scripts, validate bash syntax,
        #    and require isolated mode (`python3 -I`) for any inline Python snippet in CI/release workflows.
        for job_name, step in _iter_steps(data):
            run_body = step.get("run")
            if isinstance(run_body, str):
                self.assertNotIn(
                    "${{",
                    run_body,
                    f"{label} job {job_name!r} interpolates expression inside run: script",
                )
                self.assertNotIn(
                    "python3 -c",
                    run_body,
                    f"{label} job {job_name!r} invokes non-isolated python3 -c",
                )
                if "python3 - " in run_body or "python3 -<<" in run_body:
                    self.assertIn(
                        "python3 -I",
                        run_body,
                        f"{label} job {job_name!r} invokes python3 stdin script without -I isolated mode",
                    )
                chk = subprocess.run(["bash", "-n"], input=run_body, text=True, capture_output=True)
                self.assertEqual(chk.returncode, 0, f"{label} job {job_name!r} bash -n failed: {chk.stderr}")
            # 3. Every external step action must be pinned to a full 40-char commit SHA, and
            #    create-github-app-token must use the pinned v3 commit supporting `client-id`.
            uses = step.get("uses") or ""
            if uses and not uses.startswith("./"):
                self.assertRegex(
                    uses,
                    PINNED_RE,
                    f"{label} job {job_name!r} uses unpinned action {uses!r}",
                )
            if uses.startswith("actions/create-github-app-token@"):
                self.assertEqual(
                    uses,
                    "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc",
                    f"{label} job {job_name!r} uses {uses!r} instead of pinned v3 create-github-app-token SHA",
                )
                with_map = step.get("with") or {}
                self.assertIn("client-id", with_map, f"{label} job {job_name!r} missing client-id")
                self.assertIn("repositories", with_map, f"{label} job {job_name!r} missing scoped repositories")

    def _assert_wave_and_publish_contracts(self, label: str, rp: dict, pub: dict, ci: dict, ab: dict) -> None:
        # Release waves must never allow skipped earlier waves when a later wave runs.
        for idx, prev_waves in [(2, ["wave1"]), (3, ["wave1", "wave2"]), (4, ["wave1", "wave2", "wave3"])]:
            job = rp["jobs"][f"wave{idx}"]
            for prev in prev_waves:
                self.assertIn(prev, job["needs"], f"{label} wave{idx} must depend on {prev}")
                self.assertIn(f"needs.{prev}.result == 'success'", job["if"], f"{label} wave{idx} must require {prev} success")
            self.assertNotIn("skipped", job["if"], f"{label} wave{idx} must not accept skipped preceding waves")
        # Release Please intent must use disjoint sibling checkouts, validate caller repo via CLI --assert-repo,
        # check out trusted default branch before minting token, and plan from work checkout with --trusted-root.
        intent_steps = rp["jobs"]["intent"]["steps"]
        checkout_paths = [
            (s.get("with") or {}).get("path")
            for s in intent_steps
            if (s.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertEqual(checkout_paths, [".spmcast/work", ".spmcast/trusted"])
        trusted_idx = next(
            (i for i, s in enumerate(intent_steps) if (s.get("with") or {}).get("path") == ".spmcast/trusted"), None
        )
        token_idx = next(
            (i for i, s in enumerate(intent_steps) if (s.get("uses") or "").startswith("actions/create-github-app-token@")),
            None,
        )
        self.assertIsNotNone(trusted_idx, f"{label} release-please intent missing trusted policy checkout")
        self.assertIsNotNone(token_idx, f"{label} release-please intent missing token step")
        self.assertLess(trusted_idx, token_idx, f"{label} must validate trusted policy before minting token")
        intent_runs = "\n".join(s.get("run", "") for s in intent_steps)
        self.assertIn("repo-meta --assert-repo", intent_runs)
        self.assertIn("--root .spmcast/work --config \"$CONFIG_PATH\" release-plan --trusted-root .spmcast/trusted", intent_runs)
        # Release Please batch status must upload artifact.
        status_uses = [s.get("uses") or "" for s in rp["jobs"]["publication-status"]["steps"]]
        self.assertTrue(any(u.startswith("actions/upload-artifact@") for u in status_uses))
        # Publish must separate trusted and release-source into disjoint sibling directories, pin trusted_sha,
        # guard private read_repositories, and upload consumer evidence.
        self.assertEqual(pub["jobs"]["preflight"]["outputs"].get("trusted_sha"), "${{ steps.meta.outputs.trusted_sha }}")
        for job_name in ("preflight", "publish"):
            pub_checkouts = [
                (s.get("with") or {}).get("path")
                for s in pub["jobs"][job_name]["steps"]
                if (s.get("uses") or "").startswith("actions/checkout@")
            ]
            self.assertEqual(pub_checkouts, [".spmcast/trusted", ".spmcast/release-source"])
        pub_steps = pub["jobs"]["publish"]["steps"]
        self.assertEqual(_checkout(pub_steps, ".spmcast/trusted")["with"].get("ref"), "${{ needs.preflight.outputs.trusted_sha }}")
        pub_xcode = next(s for s in pub_steps if "xcode" in str(s.get("run", "")))
        self.assertIn("--root .spmcast/trusted", pub_xcode["run"])
        self.assertNotIn("--root .spmcast/release-source", pub_xcode["run"])
        read_step = next(s for s in pub_steps if s.get("id") == "read_token")
        self.assertIn("read_repositories != ''", read_step["if"])
        self.assertTrue(
            any(
                (s.get("uses") or "").startswith("actions/upload-artifact@")
                and "customer-" in str((s.get("with") or {}).get("name", ""))
                for s in pub_steps
            ),
            f"{label} publish missing consumer evidence upload",
        )
        # CI must validate policy_runner via plan output, include lint job on policy_runner, run Xcode selection,
        # use disjoint sibling checkouts in plan/export, and mint per-package private read tokens via dedicated read App.
        self.assertEqual(ci["jobs"]["policy"]["runs-on"], "${{ needs.plan.outputs.policy_runner }}")
        self.assertEqual(ci["jobs"]["policy"]["timeout-minutes"], 20)
        self.assertIn("lint", ci["jobs"], f"{label} CI missing optional lint job")
        self.assertEqual(ci["jobs"]["lint"]["runs-on"], "${{ needs.plan.outputs.policy_runner }}")
        self.assertIn("plan", ci["jobs"]["lint"]["needs"])
        self.assertEqual(ci["jobs"]["plan"]["outputs"].get("trusted_sha"), "${{ steps.plan.outputs.trusted_sha }}")
        self.assertEqual(ci["jobs"]["plan"]["outputs"].get("read_scopes"), "${{ steps.plan.outputs.read_scopes }}")
        for job_name in ("plan", "export"):
            ci_checkouts = [
                (s.get("with") or {}).get("path")
                for s in ci["jobs"][job_name]["steps"]
                if (s.get("uses") or "").startswith("actions/checkout@")
            ]
            self.assertEqual(ci_checkouts, [".spmcast/work", ".spmcast/trusted"])
        export_steps = ci["jobs"]["export"]["steps"]
        self.assertEqual(_checkout(export_steps, ".spmcast/trusted")["with"].get("ref"), "${{ needs.plan.outputs.trusted_sha }}")
        ci_read_step = next(s for s in export_steps if s.get("id") == "read_token")
        self.assertIn("vars.PRIVATE_CI_READ_APP_CLIENT_ID != ''", ci_read_step["if"])
        self.assertIn("fromJSON(needs.plan.outputs.read_scopes)[matrix.package].repositories != ''", ci_read_step["if"])
        self.assertEqual(ci_read_step["with"]["client-id"], "${{ vars.PRIVATE_CI_READ_APP_CLIENT_ID }}")
        self.assertEqual(ci_read_step["with"]["private-key"], "${{ secrets.PRIVATE_READ_PRIVATE_KEY }}")
        export_runs = "\n".join(s.get("run", "") for s in export_steps)
        export_xcode = next(s for s in export_steps if "xcode" in str(s.get("run", "")))
        self.assertIn("--root .spmcast/trusted", export_xcode["run"])
        self.assertNotIn("--root .spmcast/work", export_xcode["run"])
        self.assertIn("--trusted-root .spmcast/trusted", export_runs)
        self.assertIn("::notice::", export_runs)
        for job_name in ("policy", "test", "export"):
            runs = " ".join(s.get("run", "") for s in ci["jobs"][job_name]["steps"])
            self.assertIn("xcode", runs, f"{label} CI job {job_name} missing xcode selection")
        # Abandon must hold workflow-level package lock, mint private read_token, and set fallback git identity.
        self.assertEqual(ab["concurrency"]["group"], "publication-${{ inputs.package }}")
        for job_name in ("public", "rollback"):
            job_steps = ab["jobs"][job_name]["steps"]
            self.assertTrue(any(s.get("id") == "read_token" for s in job_steps), f"{label} abandon {job_name} missing read_token")
            runs = " ".join(s.get("run", "") for s in job_steps)
            self.assertIn('user.name "spmcast[bot]"', runs, f"{label} abandon {job_name} missing fallback bot identity")

    def _assert_completion_toolchains(self, workflow: dict) -> None:
        jobs = workflow["jobs"]
        planner = jobs["toolchains"]["steps"]
        plan = next(step["run"] for step in planner if step.get("id") == "plan")
        self.assertIn('queue --plan-runners --plan-file "$RUNNER_TEMP/queue-plan.json"', plan)
        self.assertEqual(planner[-1]["with"]["name"], "queue-plan-${{ github.run_attempt }}")
        self.assertEqual(planner[-1]["with"]["path"], "${{ runner.temp }}/queue-plan.json")
        self.assertNotIn("QUEUE_GROUP", json.dumps(workflow))
        inspect = jobs["inspect"]
        self.assertEqual(inspect["runs-on"], "${{ matrix.runner }}")
        self.assertEqual(inspect["strategy"]["matrix"], "${{ fromJSON(needs.toolchains.outputs.groups) }}")
        for job in (inspect, jobs["pending"]):
            self.assertEqual(_checkout(job["steps"])["with"].get("ref"), "${{ needs.toolchains.outputs.trusted_sha }}")
        commands = [s.get("run", "") for s in inspect["steps"]]
        select = next(i for i, cmd in enumerate(commands) if 'xcode --package "$PACKAGE"' in cmd)
        check = next(i for i, cmd in enumerate(commands) if "queue --group-output" in cmd)
        self.assertLess(select, check)
        self.assertEqual(inspect["steps"][select]["env"]["PACKAGE"], "${{ matrix.package }}")
        self.assertEqual(inspect["env"]["GROUP_INDEX"], "${{ matrix.index }}")
        self.assertIn('--group-index "$GROUP_INDEX"', commands[check])
        for job, mode in ((inspect, "--group-output"), (jobs["pending"], "--collect")):
            steps = job["steps"]
            download = next(
                i for i, step in enumerate(steps)
                if step.get("with", {}).get("name") == "queue-plan-${{ needs.toolchains.outputs.attempt }}"
            )
            self.assertTrue(steps[download]["uses"].startswith("actions/download-artifact@"))
            self.assertEqual(steps[download]["with"]["path"], "${{ runner.temp }}")
            command = next(step["run"] for step in steps[download + 1:] if "queue " + mode in step.get("run", ""))
            self.assertIn('--plan-file "$RUNNER_TEMP/queue-plan.json"', command)
        self.assertEqual(jobs["complete"]["needs"], "pending")

    def test_large_queue_plan_stays_out_of_the_matrix_and_environment(self) -> None:
        items = [{"package": "core", "version": f"1.0.{i}", "source_sha": "a" * 40} for i in range(2000)]
        groups = [{"runner": "macos-15", "package": "core", "items": items}]
        self.assertGreater(len(json.dumps(groups, separators=(",", ":"))), 128 * 1024)
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stdout", new_callable=io.StringIO):
            plan = Path(tmp) / "queue-plan.json"
            output = Path(tmp) / "output"
            result = Path(tmp) / "queue-0.json"
            cmd = ["--root", str(TEMPLATE_DIR), "queue", "--plan-file", str(plan)]
            with (
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}, clear=True),
                patch("spmcast.cli.queue_groups", return_value=groups),
                patch("spmcast.cli.git", return_value="b" * 40),
            ):
                self.assertEqual(cli_main(cmd + ["--plan-runners"]), 0)
                self.assertEqual(json.loads(plan.read_text()), groups)
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(json.loads(values["groups"]), {
                    "include": [{"index": 0, "package": "core", "runner": "macos-15"}]
                })
                check = cmd + ["--group-output", str(result), "--group-index"]
                with patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(cli_main(check + ["-1"]), 1)
                with patch("spmcast.cli.discover_queue", return_value=([items[-1]], [])) as discover:
                    self.assertEqual(cli_main(check + ["0"]), 0)
                    self.assertEqual(discover.call_args.kwargs["group"], groups[0])
                self.assertEqual(cli_main(cmd + ["--collect", tmp]), 0)
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(json.loads(values["matrix"]), {"include": [items[-1]]})

    def test_all_reusable_workflows_are_valid_yaml_with_workflow_call(self) -> None:
        reusable_files = sorted(WORKFLOWS_DIR.glob("reusable-*.yml"))
        self.assertGreaterEqual(len(reusable_files), 7)
        reusable_by_name = {}
        for path in reusable_files:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict, f"{path.name} did not parse to dict")
            triggers = data.get(True) or data.get("on")
            self.assertIn("workflow_call", triggers, f"{path.name} missing workflow_call trigger")
            self.assertIn("jobs", data, f"{path.name} missing jobs")
            self._assert_workflow_hardening(path.name, data)
            reusable_by_name[path.name] = data

        self._assert_completion_toolchains(reusable_by_name["reusable-complete.yml"])
        self._assert_wave_and_publish_contracts(
            "reusable",
            reusable_by_name["reusable-release-please.yml"],
            reusable_by_name["reusable-publish.yml"],
            reusable_by_name["reusable-ci.yml"],
            reusable_by_name["reusable-abandon.yml"],
        )

        # Verify reusable-anchor has RELEASES_ENABLED & default_branch guard (#13).
        anchor_if = reusable_by_name["reusable-anchor.yml"]["jobs"]["anchor"]["if"]
        self.assertIn("RELEASES_ENABLED", anchor_if)
        self.assertIn("default_branch", anchor_if)

        # Verify reusable-release-please intent job shares release-please-* concurrency lock with abandon rollback (#18).
        rp_conc = reusable_by_name["reusable-release-please.yml"]["jobs"]["intent"]["concurrency"]["group"]
        ab_conc = reusable_by_name["reusable-abandon.yml"]["jobs"]["rollback"]["concurrency"]["group"]
        self.assertTrue(rp_conc.startswith("release-please-"))
        self.assertTrue(ab_conc.startswith("release-please-"))

        # Verify tool-ci installs dev dependencies (including pyyaml) on BOTH jobs (#19) and passes hardening.
        tool_ci = yaml.safe_load((WORKFLOWS_DIR / "tool-ci.yml").read_text(encoding="utf-8"))
        self._assert_workflow_hardening("tool-ci.yml", tool_ci)
        self.assertIn("unit-tests", tool_ci["jobs"])
        self.assertIn("swift-rehearsal", tool_ci["jobs"])
        for job_name in ("unit-tests", "swift-rehearsal"):
            runs = " ".join(s.get("run", "") for s in tool_ci["jobs"][job_name]["steps"])
            self.assertIn(".[dev]", runs, f"tool-ci.yml job {job_name} must install .[dev] (pyyaml)")

        # Verify repo security workflows (CodeQL + secret-scan) parse, pass hardening, and zero unpinned actions exist.
        for sec_name in ("codeql.yml", "secret-scan.yml"):
            sec_data = yaml.safe_load((WORKFLOWS_DIR / sec_name).read_text(encoding="utf-8"))
            self.assertIsInstance(sec_data, dict, f"{sec_name} did not parse to dict")
            self._assert_workflow_hardening(sec_name, sec_data)
        self.assertEqual(unpinned_actions(REPO_ROOT), [])

        # Verify template caller workflows parse, satisfy callee permissions (#6), and pass hardening.
        template_workflows = sorted((TEMPLATE_DIR / ".github/workflows").glob("*.yml"))
        self.assertEqual([p.name for p in template_workflows], sorted(MANAGED_WORKFLOWS))
        for path in template_workflows:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict, f"template {path.name} did not parse to dict")
            self._assert_workflow_hardening(f"template/{path.name}", data)
            if path.name == "abandon-publication.yml":
                # Caller must NOT duplicate reusable-abandon's top-level concurrency group (avoids GHA deadlock).
                self.assertNotIn("concurrency", data)
            caller_perms = data.get("permissions") or {}
            caller_group = (data.get("concurrency") or {}).get("group")
            for job in (data.get("jobs") or {}).values():
                uses = job.get("uses") or ""
                if "/reusable-" in uses:
                    reusable_name = uses.split("/")[-1].split("@")[0]
                    callee = reusable_by_name[reusable_name]
                    callee_group = (callee.get("concurrency") or {}).get("group")
                    if caller_group and callee_group:
                        self.assertNotEqual(
                            caller_group,
                            callee_group,
                            f"Caller {path.name} and {reusable_name} share top-level concurrency group {caller_group!r}",
                        )
                    callee_perms = callee.get("permissions") or {}
                    for perm, level in callee_perms.items():
                        self.assertEqual(
                            caller_perms.get(perm),
                            level,
                            f"Caller {path.name} missing permission {perm}: {level} required by {reusable_name}",
                        )

        # Verify texts.json does not reference nonexistent `spmcast complete` (#20).
        texts = json.loads((ASSETS_DIR / "texts.json").read_text(encoding="utf-8"))
        self.assertNotIn("spmcast complete", json.dumps(texts))

    def test_source_build_matches_the_release_backend(self) -> None:
        constraints = (REPO_ROOT / ".github/build-constraints.txt").read_text().splitlines()
        backend, = [line for line in constraints if line.startswith("setuptools")]
        self.assertRegex(backend, r"^setuptools==[0-9]+\.[0-9]+\.[0-9]+$")
        build_system = (REPO_ROOT / "pyproject.toml").read_text().split("[project]")[0]
        self.assertIn(f'requires = ["{backend}"]', build_system.splitlines())

    def test_hosted_workflows_install_from_the_defining_commit(self) -> None:
        for path in WORKFLOWS_DIR.glob("reusable-*.yml"):
            data = yaml.safe_load(path.read_text())
            self.assertNotIn("spmcast_version", data[True]["workflow_call"]["inputs"])
            installs = [s for _, s in _iter_steps(data) if "pip install" in s.get("run", "")]
            self.assertTrue(installs, path.name)
            for step in installs:
                self.assertEqual(step["env"]["WORKFLOW_SHA"], "${{ job.workflow_sha }}")
                self.assertEqual(step["env"]["WORKFLOW_REPO"], "${{ job.workflow_repository }}")
                self.assertIn('git+https://github.com/${WORKFLOW_REPO}.git@${WORKFLOW_SHA}', step["run"])
                result = subprocess.run(
                    ["bash", "-ec", step["run"]],
                    env={"WORKFLOW_SHA": "main", "WORKFLOW_REPO": "acme/spmcast"},
                )
                self.assertEqual(result.returncode, 1)
            for job in data["jobs"].values():
                self.assertNotIn("RELEASE_PRIVATE_KEY", job.get("secrets", {}))
                if "secrets.RELEASE_PRIVATE_KEY" in str(job):
                    self.assertEqual(job["environment"], "${{ inputs.environment }}")

    def test_generation_requires_immutable_sources_and_explains_release_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            cfg = load_config(work)
            self.assertRegex(DEFAULT_WORKFLOW_SHA, r"^[0-9a-f]{40}$")
            example = (REPO_ROOT / "docs/workflows-and-security.md").read_text()
            self.assertIn(f"reusable-publish.yml@{DEFAULT_WORKFLOW_SHA}", example)
            for ref in ("main", "v0.1.0", "a" * 39, "a" * 40 + "\n"):
                with self.assertRaisesRegex(ValueError, "commit SHA"):
                    write_workflow_files(cfg, workflow_ref=ref)
            for spec in ("spmcast==0.1.0", "git+https://github.com/acme/spmcast.git@main"):
                with self.assertRaisesRegex(ValueError, "commit SHA"):
                    write_workflow_files(cfg, mode="ejected", cli_spec=spec)
            for mode in ("reusable", "ejected"):
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(cli_main(["--root", str(work), "generate-github", "--mode", mode]), 0)
                    guidance = " ".join(json.loads(output.getvalue())["requiredSetup"])
                self.assertIn("required reviewers on the spm-release", guidance)
                self.assertIn("release/**", guidance)
                self.assertIn("clone the pinned CLI source without release credentials", guidance)
                for name in MANAGED_WORKFLOWS:
                    content = (work / ".github/workflows" / name).read_text()
                    self.assertIn("@" + DEFAULT_WORKFLOW_SHA, content)
                    self.assertNotIn("spmcast==", content)
                    self.assertNotIn("RELEASE_PRIVATE_KEY:", content)
                    self.assertIn("release/** ruleset", content)
                    if mode == "reusable":
                        self.assertEqual(content, (TEMPLATE_DIR / ".github/workflows" / name).read_text())

    def test_generate_reusable_and_ejected_workflows_parse_as_valid_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            work = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            cfg = load_config(work)

            for mode in ("reusable", "ejected"):
                written = write_workflow_files(
                    cfg,
                    mode=mode,
                    workflow_repo="acme/spmcast",
                    workflow_ref="a" * 40,
                )
                self.assertTrue(written)
                wf_files = sorted((work / ".github/workflows").glob("*.yml"))
                self.assertEqual([p.name for p in wf_files], sorted(MANAGED_WORKFLOWS))
                for rel in written:
                    parsed = yaml.safe_load((work / rel).read_text(encoding="utf-8"))
                    self.assertIsInstance(parsed, dict, f"{mode} {rel} failed YAML parse")
                    if rel.startswith(".github/workflows/"):
                        self._assert_workflow_hardening(f"{mode}/{rel}", parsed)

                if mode == "ejected":
                    # No external reusable workflow references remain after ejecting (#7).
                    for wf in wf_files:
                        self.assertNotIn("acme/spmcast/.github/workflows/reusable-", wf.read_text(encoding="utf-8"))
                    # Ejected complete-publication.yml connects queue -> local ./publish.yml (#7)!
                    comp = yaml.safe_load((work / ".github/workflows/complete-publication.yml").read_text(encoding="utf-8"))
                    self._assert_completion_toolchains(comp)
                    self.assertEqual(comp["jobs"]["complete"]["uses"], "./.github/workflows/publish.yml")
                    pub = yaml.safe_load((work / ".github/workflows/publish.yml").read_text(encoding="utf-8"))
                    self.assertIn("workflow_call", pub.get(True) or pub.get("on"))
                    rp = yaml.safe_load((work / ".github/workflows/release-please.yml").read_text(encoding="utf-8"))
                    self.assertEqual(rp["permissions"].get("actions"), "read")
                    self.assertTrue(rp["jobs"]["intent"]["concurrency"]["group"].startswith("release-please-"))
                    ci = yaml.safe_load((work / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
                    ab = yaml.safe_load((work / ".github/workflows/abandon-publication.yml").read_text(encoding="utf-8"))
                    self._assert_wave_and_publish_contracts("ejected", rp, pub, ci, ab)

                self.assertEqual(stale_github_files(cfg), [])

            # Mutating packages in config marks generated dropdowns stale until sync_github_files runs.
            raw = json.loads((work / "spmcast.json").read_text(encoding="utf-8"))
            raw["packages"].pop("analytics")
            (work / "spmcast.json").write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            updated_cfg = load_config(work)
            stale = stale_github_files(updated_cfg)
            self.assertTrue(any("publish.yml" in p for p in stale))
            sync_github_files(updated_cfg)
            self.assertEqual(stale_github_files(updated_cfg), [])

    def test_cli_init_info_runner_and_ci_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            fresh = Path(tmp_str) / "fresh"
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["--root", str(fresh), "init", "--owner", "myorg", "--repo", "my-mono"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertIn("spmcast.json", out["created"])
            self.assertTrue((fresh / "release/allowlist.json").is_file())
            # Default init for reviewed-pr must set a non-empty bot login (#8).
            self.assertEqual(load_config(fresh).publication.bot.login, "myorg-release-bot[bot]")

            # info on starter template
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["--root", str(TEMPLATE_DIR), "info"])
            self.assertEqual(rc, 0)
            info = json.loads(buf.getvalue())
            self.assertEqual(info["releaseWaves"], [["core"], ["networking"], ["analytics"]])

            # runner helper
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["--root", str(TEMPLATE_DIR), "runner", "--package", "core", "--include-repository"])
            self.assertEqual(rc, 0)
            self.assertIn("runner=macos-15", buf.getvalue())
            self.assertIn("repository=acme-core-kit", buf.getvalue())

            # ci-ok passes when all succeeded or skipped, fails on failure
            with patch.dict("os.environ", {"NEEDS": json.dumps({"a": {"result": "success"}, "b": {"result": "skipped"}})}):
                self.assertEqual(cli_main(["ci-ok"]), 0)
            with patch.dict("os.environ", {"NEEDS": json.dumps({"a": {"result": "failure"}})}):
                self.assertEqual(cli_main(["ci-ok"]), 1)

    def test_workflow_values_are_literal_in_both_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mono"
            shutil.copytree(TEMPLATE_DIR, root, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            cfg = load_config(root)
            for mode in ("reusable", "ejected"):
                for bad in (
                    replace(cfg, repository=replace(cfg.repository, owner="invalid owner")),
                    replace(cfg, repository=replace(cfg.repository, default_branch="bad'branch")),
                    replace(cfg, repository=replace(cfg.repository, default_branch="rel+1")),
                    replace(cfg, publication=replace(cfg.publication, environment="line\nbreak")),
                    replace(cfg, ci=replace(cfg.ci, default_runner="${{ runner.name }}")),
                    replace(cfg, config_path=root / "${{ github.ref }}.json"),
                ):
                    with self.assertRaises(ValueError):
                        write_workflow_files(bad, mode=mode)
                custom = replace(cfg, publication=replace(cfg.publication, environment='Release: "Swift" 🌍'))
                write_workflow_files(custom, mode=mode)
                workflow = yaml.safe_load((root / ".github/workflows/publish.yml").read_text())
                job = workflow["jobs"]["publish"]
                self.assertEqual(job.get("with", job)["environment"], custom.publication.environment)

    def test_github_outputs_reject_multiline_batches_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "outputs"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(target)}):
                write_github_output({"branch": "main"})
                for value in ("one\ntwo", "one\rtwo"):
                    with self.assertRaises(ValueError):
                        write_github_output({"first": "ok", "second": value})
                self.assertEqual(target.read_text(), "branch=main\n")

    def test_release_notes_only_fetch_source_pull_requests(self) -> None:
        cfg = load_config(TEMPLATE_DIR)
        block = (
            "[#1](https://github.com/acme/acme-swift-monorepo/pull/1) "
            "[#2](https://github.com/acme/other/pull/2) "
            "[#3](https://example.com/acme/acme-swift-monorepo/pull/3)"
        )
        with patch("spmcast.notes.GitHubForge") as client:
            lookup = client.return_value.get_pull
            lookup.return_value = {"title": "Source PR", "user": {"login": "dev"}, "html_url": "https://example.com"}
            self.assertIn("Source PR", render_whats_changed(cfg, block))
            lookup.assert_called_once_with(cfg.repository.full_name, 1)

    def test_custom_config_path_consistent_and_confined_across_cli_commands(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            work = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            custom = work / "config/custom-mono.json"
            custom.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(work / "spmcast.json", custom)
            run(["git", "init", "--quiet", "-b", "main", work])
            git(work, "config", "user.name", "Dev")
            git(work, "config", "user.email", "dev@example.com")
            git(work, "config", "gc.auto", "0")
            git(work, "config", "maintenance.auto", "false")
            head = commit_all(work, "chore: custom config", check_whitespace=False)

            # preflight-publish and ci-plan load the exact custom config path from both root and source/trusted root.
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    [
                        "--root",
                        str(work),
                        "--config",
                        "config/custom-mono.json",
                        "preflight-publish",
                        "--package",
                        "core",
                        "--version",
                        "1.0.0",
                        "--source-sha",
                        head,
                        "--source-root",
                        str(work),
                    ]
                )
            self.assertEqual(rc, 0)
            pre = json.loads(buf.getvalue())
            self.assertEqual(pre["trustedSha"], head)
            self.assertEqual(pre["repository"], "acme-core-kit")

            # publish uses the same --config path for --source-root (fails on remote-disabled, not missing default config!).
            err = io.StringIO()
            with patch("sys.stderr", err), patch("sys.stdout", io.StringIO()):
                rc = cli_main(
                    [
                        "--root",
                        str(work),
                        "--config",
                        "config/custom-mono.json",
                        "publish",
                        "core",
                        "1.0.0",
                        "--source-root",
                        str(work),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertNotIn("Could not find spmcast.json", err.getvalue())

            # Escaping --config outside --root must be rejected!
            outside = tmp / "evil.json"
            outside.write_text(custom.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "Escaping"):
                load_config(root=work, config_file="../evil.json", confine_to_root=True)
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["--root", str(work), "--config", "../evil.json", "repo-meta"]),
                    1,
                )

            # repo-meta --assert-repo succeeds on match and fails on mismatch.
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    cli_main(
                        [
                            "--root",
                            str(work),
                            "--config",
                            "config/custom-mono.json",
                            "repo-meta",
                            "--assert-repo",
                            "acme/acme-swift-monorepo",
                        ]
                    ),
                    0,
                )
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(
                        [
                            "--root",
                            str(work),
                            "--config",
                            "config/custom-mono.json",
                            "repo-meta",
                            "--assert-repo",
                            "other/wrong-repo",
                        ]
                    ),
                    1,
                )

    def test_reusable_callers_forward_custom_config_policy_runner_and_private_read_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            work = Path(tmp_str) / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            custom = work / "config/custom-mono.json"
            custom.parent.mkdir(parents=True, exist_ok=True)
            raw = json.loads((work / "spmcast.json").read_text(encoding="utf-8"))
            raw["publication"]["visibility"] = "private"
            raw["ci"]["defaultRunner"] = "ubuntu-latest"
            raw["ci"]["allowedRunners"] = ["ubuntu-latest"]
            for pkg_raw in raw["packages"].values():
                pkg_raw["runner"] = "ubuntu-latest"
            custom.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            (work / "spmcast.json").unlink()

            cfg = load_config(work, custom)
            write_workflow_files(cfg, mode="reusable", workflow_repo="acme/spmcast", workflow_ref="a" * 40)
            for wf_name in MANAGED_WORKFLOWS:
                parsed = yaml.safe_load((work / ".github/workflows" / wf_name).read_text(encoding="utf-8"))
                self._assert_workflow_hardening(f"custom-reusable/{wf_name}", parsed)
                job = next(iter(parsed["jobs"].values()))
                self.assertEqual(
                    job["with"].get("config_path"),
                    "config/custom-mono.json",
                    f"{wf_name} missing custom config_path forwarding",
                )
            ci = yaml.safe_load((work / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
            ci_job = ci["jobs"]["ci"]
            self.assertEqual(ci_job["with"].get("policy_runner"), "ubuntu-latest")
            self.assertEqual(
                ci_job["secrets"].get("PRIVATE_READ_PRIVATE_KEY"),
                "${{ secrets.PRIVATE_READ_PRIVATE_KEY }}",
            )
            self.assertNotIn("RELEASE_PRIVATE_KEY", ci_job["secrets"])

    def test_init_preserves_existing_allowlist_and_rejects_symlinks_and_unapproved_xcode_and_coverage_dirs(self) -> None:
        from spmcast.ci import xcode_env_line
        from spmcast.github_gen import init_workspace

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            # 1. init_workspace must preserve an existing release/allowlist.json instead of overwriting it!
            existing = tmp / "existing-repo"
            (existing / "release").mkdir(parents=True)
            preserved = {"schemaVersion": 1, "owner": "acme", "repositories": {"core": "acme-core-kit"}}
            (existing / "release/allowlist.json").write_text(json.dumps(preserved, indent=2) + "\n", encoding="utf-8")
            created = init_workspace(existing, owner="acme", repo_name="acme-mono")
            self.assertIn("spmcast.json", created)
            self.assertNotIn("release/allowlist.json", created)
            self.assertEqual(
                json.loads((existing / "release/allowlist.json").read_text(encoding="utf-8")),
                preserved,
            )

            # 2. init_workspace must reject a symlinked release/allowlist.json BEFORE creating spmcast.json!
            outside = tmp / "outside-allow.json"
            outside.write_text('{"sentinel": true}\n', encoding="utf-8")
            sym_repo = tmp / "sym-repo"
            (sym_repo / "release").mkdir(parents=True)
            (sym_repo / "release/allowlist.json").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                init_workspace(sym_repo, owner="acme", repo_name="acme-mono")
            self.assertFalse((sym_repo / "spmcast.json").exists())
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"sentinel": true}\n')

            # 3. Unapproved developerDirTemplate and escaping coverageDir must be rejected by config and xcode_env_line!
            bad_ws = tmp / "bad-ws"
            shutil.copytree(TEMPLATE_DIR, bad_ws, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            raw = json.loads((bad_ws / "spmcast.json").read_text(encoding="utf-8"))
            raw["ci"]["developerDirTemplate"] = str(tmp / "evil-{}")
            (bad_ws / "spmcast.json").write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "developerDirTemplate"):
                load_config(bad_ws)

            raw = json.loads((TEMPLATE_DIR / "spmcast.json").read_text(encoding="utf-8"))
            raw["ci"]["coverageDir"] = "../outside-cov"
            (bad_ws / "spmcast.json").write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "coverageDir"):
                load_config(bad_ws)

            # Direct xcode_env_line check also blocks non-/Applications/Xcode*.app/Contents/Developer paths!
            cfg = load_config(TEMPLATE_DIR)
            tampered_ci = cfg.ci.__class__(**{**cfg.ci.__dict__, "default_xcode": "16.0", "developer_dir_template": str(tmp) + "/{}"})
            tampered_cfg = cfg.__class__(**{**cfg.__dict__, "ci": tampered_ci})
            (tmp / "16.0").mkdir()
            with self.assertRaisesRegex(ValueError, "not an approved"):
                xcode_env_line(tampered_cfg, "core")

            # 4. temporary_test_scheme and run_package_tests must pass the unique scheme to xcodebuild,
            #    preserve any existing scheme untouched, and reject symlink escapes!
            from spmcast.ci import run_package_tests, temporary_test_scheme

            scheme_ws = tmp / "scheme-ws"
            shutil.copytree(TEMPLATE_DIR, scheme_ws, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            schemes_dir = scheme_ws / ".swiftpm/xcode/xcshareddata/xcschemes"
            schemes_dir.mkdir(parents=True)
            existing_scheme = schemes_dir / "spmcast-ci-core.xcscheme"
            existing_scheme.write_text("<ExistingScheme/>\n", encoding="utf-8")
            seen_cmds: list[list[str]] = []
            seen_exists: list[bool] = []

            def fake_subproc_run(cmd, *args, **kwargs):
                seen_cmds.append(list(cmd))
                scheme_arg = cmd[cmd.index("-scheme") + 1]
                seen_exists.append((schemes_dir / f"{scheme_arg}.xcscheme").is_file())
                return subprocess.CompletedProcess(cmd, 0)

            raw_ios = json.loads((scheme_ws / "spmcast.json").read_text(encoding="utf-8"))
            raw_ios["ci"]["testMode"] = "xcodebuild-ios"
            (scheme_ws / "spmcast.json").write_text(json.dumps(raw_ios, indent=2) + "\n", encoding="utf-8")
            fake_dump = {"targets": [{"name": "CoreKitTests", "type": "test", "path": "Packages/CoreKit/Tests/CoreKitTests", "dependencies": []}]}
            with (
                patch("spmcast.ci.dump_package", return_value=fake_dump),
                patch("spmcast.ci.pick_ios_simulator", return_value="SIM-UDID-1"),
                patch("spmcast.ci.subprocess.run", side_effect=fake_subproc_run),
            ):
                self.assertEqual(run_package_tests(load_config(scheme_ws), ["core"]), ["core"])
            self.assertEqual(len(seen_cmds), 1)
            passed_scheme = seen_cmds[0][seen_cmds[0].index("-scheme") + 1]
            self.assertTrue(passed_scheme.startswith("spmcast-ci-core-"))
            self.assertNotEqual(passed_scheme, "spmcast-ci-core")
            self.assertEqual(seen_exists, [True])
            self.assertFalse((schemes_dir / f"{passed_scheme}.xcscheme").exists())
            self.assertEqual(existing_scheme.read_text(encoding="utf-8"), "<ExistingScheme/>\n")

            outside_dir = tmp / "outside-schemes"
            outside_dir.mkdir()
            sym_ws = tmp / "sym-scheme-ws"
            (sym_ws / ".swiftpm/xcode/xcshareddata").mkdir(parents=True)
            (sym_ws / ".swiftpm/xcode/xcshareddata/xcschemes").symlink_to(outside_dir)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                with temporary_test_scheme(sym_ws, "core", ["CoreKitTests"]):
                    pass
            self.assertEqual(list(outside_dir.iterdir()), [])

    def test_ensure_git_identity_sets_fallback_without_overwriting_existing(self) -> None:
        from spmcast.git_utils import ensure_git_identity, git, run

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            clean_env = {
                **os.environ,
                "HOME": str(tmp / "empty-home"),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            }
            (tmp / "empty-home").mkdir()

            repo_unset = tmp / "unset"
            run(["git", "init", "--quiet", "-b", "main", repo_unset], env=clean_env)
            ensure_git_identity(repo_unset, env=clean_env)
            self.assertEqual(git(repo_unset, "config", "--get", "user.name", env=clean_env), "spmcast[bot]")
            self.assertEqual(
                git(repo_unset, "config", "--get", "user.email", env=clean_env),
                "spmcast@users.noreply.github.com",
            )

            repo_custom = tmp / "custom"
            run(["git", "init", "--quiet", "-b", "main", repo_custom], env=clean_env)
            git(repo_custom, "config", "user.name", "Custom Bot", env=clean_env)
            git(repo_custom, "config", "user.email", "custom@example.com", env=clean_env)
            ensure_git_identity(repo_custom, env=clean_env)
            self.assertEqual(git(repo_custom, "config", "--get", "user.name", env=clean_env), "Custom Bot")
            self.assertEqual(git(repo_custom, "config", "--get", "user.email", env=clean_env), "custom@example.com")

            # Respect explicit env-resolved email (user.name + EMAIL) without overwriting user.email.
            repo_env = tmp / "env-email"
            run(["git", "init", "--quiet", "-b", "main", repo_env], env=clean_env)
            git(repo_env, "config", "user.name", "Release", env=clean_env)
            email_env = {**clean_env, "EMAIL": "release@example.com"}
            ensure_git_identity(repo_env, env=email_env)
            self.assertEqual(git(repo_env, "config", "--get", "user.name", env=email_env), "Release")
            self.assertIn("Release <release@example.com>", git(repo_env, "var", "GIT_COMMITTER_IDENT", env=email_env))

            # Exported GIT_CONFIG must not receive fallback writes; writes stay repo-local.
            ext_cfg = tmp / "external-git.cfg"
            ext_cfg.write_text("", encoding="utf-8")
            repo_local = tmp / "repo-local"
            run(["git", "init", "--quiet", "-b", "main", repo_local], env=clean_env)
            ensure_git_identity(repo_local, env={**clean_env, "GIT_CONFIG": str(ext_cfg)})
            self.assertEqual(ext_cfg.read_text(encoding="utf-8"), "")
            self.assertEqual(git(repo_local, "config", "--local", "--get", "user.name", env=clean_env), "spmcast[bot]")


if __name__ == "__main__":
    unittest.main()
