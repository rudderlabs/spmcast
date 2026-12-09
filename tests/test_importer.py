"""Tests for importing existing standalone SwiftPM repositories into a spmcast workspace."""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from spmcast.config import load_config
from spmcast.git_utils import commit_all, git, load_json, run, write_json
from spmcast.importer import import_repository
from spmcast.policy import check_dependency_markers, sync_dependency_policy, sync_shared_markers

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "template"


class ImporterTests(unittest.TestCase):
    def test_snapshot_import_and_non_code_ref_check(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            # 1. Create a standalone SwiftPM repo at tag 1.0.0 depending on acme-core-kit!
            ext = tmp / "acme-logging-kit"
            ext.mkdir()
            run(["git", "init", "--quiet", "-b", "main", ext])
            git(ext, "config", "user.name", "Maintainer")
            git(ext, "config", "user.email", "m@example.com")
            (ext / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "LoggingKit",\n'
                '    platforms: [.iOS(.v15), .macOS(.v13)],\n'
                '    products: [.library(name: "LoggingKit", targets: ["LoggingKit"])],\n'
                '    dependencies: [\n'
                '        .package(url: "https://github.com/acme/acme-core-kit.git", .upToNextMajor(from: "1.0.0")),\n'
                '    ],\n'
                '    targets: [\n'
                '        .target(name: "LoggingKit", dependencies: [.product(name: "CoreKit", package: "acme-core-kit")]),\n'
                '        .testTarget(name: "LoggingKitTests", dependencies: ["LoggingKit"]),\n'
                '    ]\n'
                ')\n',
                encoding="utf-8",
            )
            (ext / "Sources/LoggingKit").mkdir(parents=True)
            (ext / "Sources/LoggingKit/Logger.swift").write_text(
                "import CoreKit\npublic struct Logger { public static func log(_ e: EventRecord) -> String { e.name } }\n",
                encoding="utf-8",
            )
            (ext / "Tests/LoggingKitTests").mkdir(parents=True)
            (ext / "Tests/LoggingKitTests/LoggerTests.swift").write_text(
                "import XCTest\nimport CoreKit\n@testable import LoggingKit\n"
                "final class LoggerTests: XCTestCase { func testLog() { XCTAssertEqual(Logger.log(EventRecord(name: \"Hi\")), \"hi\") } }\n",
                encoding="utf-8",
            )
            (ext / ".github/workflows").mkdir(parents=True)
            (ext / ".github/workflows/ci.yml").write_text("name: old\n", encoding="utf-8")
            commit_all(ext, "feat: initial 1.0.0", check_whitespace=False)
            git(ext, "tag", "1.0.0")

            # Add a non-code README commit after tag 1.0.0.
            (ext / "README.md").write_text("# LoggingKit\nUpdated docs.\n", encoding="utf-8")
            commit_all(ext, "docs: update README", check_whitespace=False)

            # 2. Set up monorepo with `logging` reserved in allowlist.json.
            mono = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, mono, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            allow = load_json(mono / "release/allowlist.json")
            allow["repositories"]["logging"] = "acme-logging-kit"
            write_json(mono / "release/allowlist.json", allow)
            run(["git", "init", "--quiet", "-b", "main", mono])
            git(mono, "config", "user.name", "Dev")
            git(mono, "config", "user.email", "dev@example.com")
            cfg = load_config(mono)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(mono, "chore: reserve logging", check_whitespace=False)

            # 3. Import at 1.0.0 with --ref main (non-code README diff passes!).
            cfg = load_config(mono)
            res = import_repository(
                cfg,
                source_repo=str(ext),
                tag="1.0.0",
                key="logging",
                dest_path="Packages/LoggingKit",
                mode="snapshot",
                ref="main",
            )
            self.assertEqual(res["package"], "logging")
            self.assertEqual(res["nonCode"], ["README.md"])
            self.assertIn("Package.swift", res["removed"])
            self.assertIn(".github", res["removed"])

            reloaded = load_config(mono)
            self.assertIn("logging", reloaded.packages)
            self.assertEqual(reloaded.packages["logging"].policies["CoreKit"].mode, "external")
            self.assertEqual(reloaded.packages["logging"].policies["CoreKit"].package, "core")
            check_dependency_markers(reloaded, check=True)

            # Verify --ref rejects code changes after tag.
            (ext / "Sources/LoggingKit/Logger.swift").write_text("public struct Changed {}\n", encoding="utf-8")
            commit_all(ext, "fix: code change", check_whitespace=False)
            git(mono, "reset", "--hard", "HEAD")
            git(mono, "clean", "-fd")
            with self.assertRaisesRegex(ValueError, "changes code"):
                import_repository(
                    load_config(mono),
                    source_repo=str(ext),
                    tag="1.0.0",
                    key="logging",
                    dest_path="Packages/LoggingKit",
                    mode="snapshot",
                    ref="main",
                )

            # Verify --dest cannot escape the workspace root.
            with self.assertRaisesRegex(ValueError, "relative path"):
                import_repository(
                    load_config(mono),
                    source_repo=str(ext),
                    tag="1.0.0",
                    key="logging",
                    dest_path="../outside",
                    mode="snapshot",
                )
            with self.assertRaisesRegex(ValueError, "relative path"):
                import_repository(
                    load_config(mono),
                    source_repo=str(ext),
                    tag="1.0.0",
                    key="logging",
                    dest_path="/tmp/outside",
                    mode="snapshot",
                )

    def test_import_preserves_dynamic_library_and_swift_settings_and_takeover_catches_define_diff(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        from spmcast.swiftpm import manifest_summary
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ext = tmp / "acme-dyn-kit"
            ext.mkdir()
            run(["git", "init", "--quiet", "-b", "main", ext])
            git(ext, "config", "user.name", "M")
            git(ext, "config", "user.email", "m@example.com")
            (ext / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "DynKit",\n'
                '    platforms: [.macOS(.v13)],\n'
                '    products: [.library(name: "DynKit", type: .dynamic, targets: ["DynKit"])],\n'
                '    targets: [.target(name: "DynKit", swiftSettings: [.define("FEATURE_X")])]\n'
                ')\n',
                encoding="utf-8",
            )
            (ext / "Sources/DynKit").mkdir(parents=True)
            (ext / "Sources/DynKit/Dyn.swift").write_text("public let flag = 1\n", encoding="utf-8")
            commit_all(ext, "feat: dynamic lib with define", check_whitespace=False)
            git(ext, "tag", "1.0.0")

            # Verify manifest_summary detects a change in swiftSettings define!
            alt = tmp / "acme-dyn-alt"
            shutil.copytree(ext, alt, ignore=shutil.ignore_patterns(".git"))
            (alt / "Package.swift").write_text(
                (ext / "Package.swift").read_text(encoding="utf-8").replace("FEATURE_X", "FEATURE_Y"),
                encoding="utf-8",
            )
            self.assertNotEqual(manifest_summary(ext), manifest_summary(alt))

            # Import into monorepo and verify libraryType and swiftSettings are preserved!
            mono = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, mono, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            allow = load_json(mono / "release/allowlist.json")
            allow["repositories"]["dyn"] = "acme-dyn-kit"
            write_json(mono / "release/allowlist.json", allow)
            run(["git", "init", "--quiet", "-b", "main", mono])
            git(mono, "config", "user.name", "Dev")
            git(mono, "config", "user.email", "dev@example.com")
            cfg = load_config(mono)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(mono, "chore: reserve dyn", check_whitespace=False)

            import_repository(
                load_config(mono),
                source_repo=str(ext),
                tag="1.0.0",
                key="dyn",
                dest_path="Packages/DynKit",
                mode="snapshot",
            )
            reloaded = load_config(mono)
            self.assertEqual(reloaded.packages["dyn"].products[0].library_type, "dynamic")
            self.assertIn('.define("FEATURE_X")', (mono / "Package.swift").read_text(encoding="utf-8"))
            self.assertIn("type: .dynamic", (mono / "Package.swift").read_text(encoding="utf-8"))

    def test_import_rejects_symlinks_and_unsupported_manifest_features(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            mono = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, mono, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            allow = load_json(mono / "release/allowlist.json")
            allow["repositories"]["bad"] = "acme-bad-kit"
            write_json(mono / "release/allowlist.json", allow)
            run(["git", "init", "--quiet", "-b", "main", mono])
            git(mono, "config", "user.name", "Dev")
            git(mono, "config", "user.email", "dev@example.com")
            cfg = load_config(mono)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(mono, "chore: reserve bad", check_whitespace=False)

            # 1. Symlinked version.txt inside imported repo must be rejected without writing through it (#7)!
            outside = tmp / "outside-target.txt"
            outside.write_text("UNTOUCHED\n", encoding="utf-8")
            sym_repo = tmp / "acme-sym-kit"
            sym_repo.mkdir()
            run(["git", "init", "--quiet", "-b", "main", sym_repo])
            git(sym_repo, "config", "user.name", "M")
            git(sym_repo, "config", "user.email", "m@example.com")
            (sym_repo / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(name: "Bad", products: [.library(name: "Bad", targets: ["Bad"])], targets: [.target(name: "Bad")])\n',
                encoding="utf-8",
            )
            (sym_repo / "Sources/Bad").mkdir(parents=True)
            (sym_repo / "Sources/Bad/Bad.swift").write_text("public let b = 1\n", encoding="utf-8")
            (sym_repo / "version.txt").symlink_to(outside)
            commit_all(sym_repo, "feat: symlink version.txt", check_whitespace=False)
            git(sym_repo, "tag", "1.0.0")
            with self.assertRaisesRegex(ValueError, "symlink"):
                import_repository(
                    load_config(mono),
                    source_repo=str(sym_repo),
                    tag="1.0.0",
                    key="bad",
                    dest_path="Packages/BadKit",
                    mode="snapshot",
                )
            self.assertEqual(outside.read_text(encoding="utf-8"), "UNTOUCHED\n")

            # 2. Unsupported swiftLanguageVersions and moduleAliases must be rejected (#10)!
            alias_repo = tmp / "acme-alias-kit"
            alias_repo.mkdir()
            run(["git", "init", "--quiet", "-b", "main", alias_repo])
            git(alias_repo, "config", "user.name", "M")
            git(alias_repo, "config", "user.email", "m@example.com")
            (alias_repo / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "Bad",\n'
                '    products: [.library(name: "Bad", targets: ["Bad"])],\n'
                '    dependencies: [.package(url: "https://github.com/acme/acme-core-kit.git", from: "1.0.0")],\n'
                '    targets: [.target(name: "Bad", dependencies: [.product(name: "CoreKit", package: "acme-core-kit", moduleAliases: ["CoreKit": "AliasedCore"])])]\n'
                ')\n',
                encoding="utf-8",
            )
            (alias_repo / "Sources/Bad").mkdir(parents=True)
            (alias_repo / "Sources/Bad/Bad.swift").write_text("public let b = 1\n", encoding="utf-8")
            commit_all(alias_repo, "feat: module alias", check_whitespace=False)
            git(alias_repo, "tag", "1.0.0")
            with self.assertRaisesRegex(ValueError, "moduleAliases"):
                import_repository(
                    load_config(mono),
                    source_repo=str(alias_repo),
                    tag="1.0.0",
                    key="bad",
                    dest_path="Packages/BadKit",
                    mode="snapshot",
                )

            # 3. Target pluginUsages (`plugins: [...]`) must be rejected on import!
            plug_repo = tmp / "acme-plug-kit"
            plug_repo.mkdir()
            run(["git", "init", "--quiet", "-b", "main", plug_repo])
            git(plug_repo, "config", "user.name", "M")
            git(plug_repo, "config", "user.email", "m@example.com")
            (plug_repo / "Plugins/DemoPlugin").mkdir(parents=True)
            (plug_repo / "Plugins/DemoPlugin/Plugin.swift").write_text(
                "import PackagePlugin\n@main struct DemoPlugin: BuildToolPlugin {\n"
                "    func createBuildCommands(context: PluginContext, target: Target) async throws -> [Command] { [] }\n"
                "}\n",
                encoding="utf-8",
            )
            (plug_repo / "Sources/Bad").mkdir(parents=True)
            (plug_repo / "Sources/Bad/Bad.swift").write_text("public let b = 1\n", encoding="utf-8")
            (plug_repo / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "Bad",\n'
                '    products: [.library(name: "Bad", targets: ["Bad"])],\n'
                '    targets: [\n'
                '        .plugin(name: "DemoPlugin", capability: .buildTool()),\n'
                '        .target(name: "Bad", plugins: [.plugin(name: "DemoPlugin")]),\n'
                '    ]\n'
                ')\n',
                encoding="utf-8",
            )
            commit_all(plug_repo, "feat: build plugin", check_whitespace=False)
            git(plug_repo, "tag", "1.0.0")
            with self.assertRaisesRegex(ValueError, "Target plugins"):
                import_repository(
                    load_config(mono),
                    source_repo=str(plug_repo),
                    tag="1.0.0",
                    key="bad",
                    dest_path="Packages/BadKit",
                    mode="snapshot",
                )

            # 3b. Target pluginUsages on a TEST target must also be rejected on import!
            test_plug_repo = tmp / "acme-test-plug-kit"
            test_plug_repo.mkdir()
            run(["git", "init", "--quiet", "-b", "main", test_plug_repo])
            git(test_plug_repo, "config", "user.name", "M")
            git(test_plug_repo, "config", "user.email", "m@example.com")
            (test_plug_repo / "Plugins/DemoPlugin").mkdir(parents=True)
            (test_plug_repo / "Plugins/DemoPlugin/Plugin.swift").write_text(
                "import PackagePlugin\n@main struct DemoPlugin: BuildToolPlugin {\n"
                "    func createBuildCommands(context: PluginContext, target: Target) async throws -> [Command] { [] }\n"
                "}\n",
                encoding="utf-8",
            )
            (test_plug_repo / "Sources/Bad").mkdir(parents=True)
            (test_plug_repo / "Sources/Bad/Bad.swift").write_text("public let b = 1\n", encoding="utf-8")
            (test_plug_repo / "Tests/BadTests").mkdir(parents=True)
            (test_plug_repo / "Tests/BadTests/BadTests.swift").write_text("import XCTest\n", encoding="utf-8")
            (test_plug_repo / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "Bad",\n'
                '    products: [.library(name: "Bad", targets: ["Bad"])],\n'
                '    targets: [\n'
                '        .plugin(name: "DemoPlugin", capability: .buildTool()),\n'
                '        .target(name: "Bad"),\n'
                '        .testTarget(name: "BadTests", dependencies: ["Bad"], plugins: [.plugin(name: "DemoPlugin")]),\n'
                '    ]\n'
                ')\n',
                encoding="utf-8",
            )
            commit_all(test_plug_repo, "feat: test build plugin", check_whitespace=False)
            git(test_plug_repo, "tag", "1.0.0")
            with self.assertRaisesRegex(ValueError, "Target plugins"):
                import_repository(
                    load_config(mono),
                    source_repo=str(test_plug_repo),
                    tag="1.0.0",
                    key="bad",
                    dest_path="Packages/BadKit",
                    mode="snapshot",
                )

            # 4. Symlinked root Package.swift in the monorepo must be rejected without writing through it!
            clean_repo = tmp / "acme-clean-kit"
            clean_repo.mkdir()
            run(["git", "init", "--quiet", "-b", "main", clean_repo])
            git(clean_repo, "config", "user.name", "M")
            git(clean_repo, "config", "user.email", "m@example.com")
            (clean_repo / "Sources/Bad").mkdir(parents=True)
            (clean_repo / "Sources/Bad/Bad.swift").write_text("public let b = 1\n", encoding="utf-8")
            (clean_repo / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(name: "Bad", products: [.library(name: "Bad", targets: ["Bad"])], targets: [.target(name: "Bad")])\n',
                encoding="utf-8",
            )
            commit_all(clean_repo, "feat: clean", check_whitespace=False)
            git(clean_repo, "tag", "1.0.0")
            ext_manifest = tmp / "outside-package.swift"
            ext_manifest.write_text((mono / "Package.swift").read_text(encoding="utf-8"), encoding="utf-8")
            before_ext = ext_manifest.read_text(encoding="utf-8")
            (mono / "Package.swift").unlink()
            (mono / "Package.swift").symlink_to(ext_manifest)
            commit_all(mono, "chore: symlink Package.swift", check_whitespace=False)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                import_repository(
                    load_config(mono),
                    source_repo=str(clean_repo),
                    tag="1.0.0",
                    key="bad",
                    dest_path="Packages/BadKit",
                    mode="snapshot",
                )
            self.assertEqual(ext_manifest.read_text(encoding="utf-8"), before_ext)

    def test_history_import_merges_exact_rewritten_ref_despite_legacy_tag_fetch(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        import os
        import stat
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            # Create a real standalone repo with TWO tags (0.9.0, 1.0.0) and a post-tag README commit on main!
            ext = tmp / "acme-hist-kit"
            ext.mkdir()
            run(["git", "init", "--quiet", "-b", "main", ext])
            git(ext, "config", "user.name", "M")
            git(ext, "config", "user.email", "m@example.com")
            (ext / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "HistKit",\n'
                '    platforms: [.macOS(.v13)],\n'
                '    products: [.library(name: "HistKit", targets: ["HistKit"])],\n'
                '    targets: [.target(name: "HistKit")]\n'
                ')\n',
                encoding="utf-8",
            )
            (ext / "Sources/HistKit").mkdir(parents=True)
            (ext / "Sources/HistKit/Hist.swift").write_text("public let h = 0\n", encoding="utf-8")
            (ext / "README.md").write_text("# HistKit 0.9.0\n", encoding="utf-8")
            commit_all(ext, "feat: 0.9.0", check_whitespace=False)
            git(ext, "tag", "0.9.0")

            (ext / "Sources/HistKit/Hist.swift").write_text("public let h = 1\n", encoding="utf-8")
            (ext / "README.md").write_text("# HistKit 1.0.0\n", encoding="utf-8")
            commit_all(ext, "feat: 1.0.0", check_whitespace=False)
            git(ext, "tag", "1.0.0")

            (ext / "README.md").write_text("# HistKit post-tag docs\n", encoding="utf-8")
            commit_all(ext, "docs: post-tag readme", check_whitespace=False)

            # Lightweight real-Git git-filter-repo shim so history mode runs real git fetch + tag fetch + merge!
            shim_dir = tmp / "bin"
            shim_dir.mkdir()
            shim = shim_dir / "git-filter-repo"
            shim.write_text(
                "#!/usr/bin/env python3\n"
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "subdir = args[args.index('--to-subdirectory-filter') + 1]\n"
                "tag_rename = args[args.index('--tag-rename') + 1].split(':', 1)[1]\n"
                "def g(*a, env=None):\n"
                "    return subprocess.check_output(['git', *a], text=True, env=env).strip()\n"
                "commits = g('rev-list', '--topo-order', '--reverse', '--all').splitlines()\n"
                "cmap = {}\n"
                "for old in commits:\n"
                "    parents = g('rev-list', '--parents', '-n', '1', old).split()[1:]\n"
                "    msg = g('log', '-1', '--format=%B', old)\n"
                "    an, ae, ad, cn, ce, cd = g('log', '-1', '--format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd', old).split('\\0')\n"
                "    idx = Path('.git/tmp-filter-index')\n"
                "    idx.unlink(missing_ok=True)\n"
                "    env = {**os.environ, 'GIT_INDEX_FILE': str(idx)}\n"
                "    g('read-tree', f'--prefix={subdir}/', old, env=env)\n"
                "    tree = g('write-tree', env=env)\n"
                "    idx.unlink(missing_ok=True)\n"
                "    cmd = ['commit-tree', tree]\n"
                "    for p in parents:\n"
                "        cmd += ['-p', cmap[p]]\n"
                "    cenv = {\n"
                "        **os.environ,\n"
                "        'GIT_AUTHOR_NAME': an,\n"
                "        'GIT_AUTHOR_EMAIL': ae,\n"
                "        'GIT_AUTHOR_DATE': ad,\n"
                "        'GIT_COMMITTER_NAME': cn,\n"
                "        'GIT_COMMITTER_EMAIL': ce,\n"
                "        'GIT_COMMITTER_DATE': cd,\n"
                "    }\n"
                "    new = subprocess.check_output(['git', *cmd], input=msg, text=True, env=cenv).strip()\n"
                "    cmap[old] = new\n"
                "for tag in g('tag', '--list').splitlines():\n"
                "    target = g('rev-parse', f'refs/tags/{tag}^{{commit}}')\n"
                "    g('update-ref', f'refs/tags/{tag_rename}{tag}', cmap[target])\n"
                "    g('tag', '-d', tag)\n"
                "g('update-ref', 'refs/heads/main', cmap[commits[-1]])\n"
                "g('checkout', '--force', 'main')\n"
                "out = Path('.git/filter-repo/commit-map')\n"
                "out.parent.mkdir(parents=True, exist_ok=True)\n"
                "out.write_text('old new\\n' + '\\n'.join(f'{k} {v}' for k, v in cmap.items()) + '\\n')\n",
                encoding="utf-8",
            )
            shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

            mono = tmp / "mono"
            shutil.copytree(TEMPLATE_DIR, mono, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            allow = load_json(mono / "release/allowlist.json")
            allow["repositories"]["hist"] = "acme-hist-kit"
            write_json(mono / "release/allowlist.json", allow)
            run(["git", "init", "--quiet", "-b", "main", mono])
            git(mono, "config", "user.name", "Dev")
            git(mono, "config", "user.email", "dev@example.com")
            cfg = load_config(mono)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(mono, "chore: reserve hist", check_whitespace=False)

            with patch.dict(os.environ, {"PATH": f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
                res = import_repository(
                    load_config(mono),
                    source_repo=str(ext),
                    tag="1.0.0",
                    key="hist",
                    dest_path="Packages/HistKit",
                    mode="history",
                    ref="main",
                )
            self.assertEqual(sorted(res["legacyTags"]), ["legacy/hist/0.9.0", "legacy/hist/1.0.0"])
            self.assertEqual(
                sorted(git(mono, "tag", "--list", "legacy/hist/*").splitlines()),
                ["legacy/hist/0.9.0", "legacy/hist/1.0.0"],
            )
            # Merged tree must contain the post-tag README from --ref main, NOT the overwritten tag FETCH_HEAD!
            self.assertEqual((mono / "Packages/HistKit/README.md").read_text(encoding="utf-8"), "# HistKit post-tag docs\n")


if __name__ == "__main__":
    unittest.main()
