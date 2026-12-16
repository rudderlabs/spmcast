"""Tests for SwiftPM lexing, manifest rendering, target closure, and real SwiftPM export."""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from spmcast.config import PolicySpec, ProductSpec, load_config
from spmcast.export import export_package, resolve_closure
from spmcast.git_utils import commit_all, file_hashes, git, load_json, run
from spmcast.policy import sync_dependency_policy, sync_shared_markers
from spmcast.swiftpm import (
    code_only,
    dump_package,
    format_platforms,
    parse_requirement,
    render_package_swift,
    render_requirement,
    strip_imports,
    wide_access_lines,
)

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "template"


class SwiftPMHelperTests(unittest.TestCase):
    def test_wide_access_ignores_comments_and_strings(self) -> None:
        source = '''
        // public func ignoredComment() {}
        /* open class Nested /* public var inner = 1 */ */
        let text = "public struct NotCode {}"
        let raw = #"""
        open func stillAString() {}
        """#
        package struct Allowed {}
        public func leaked() {}
        open class AlsoLeaked {}
        '''
        lines = wide_access_lines(source)
        self.assertEqual(len(lines), 2)

    def test_string_scanner_handles_escapes_and_unterminated_literals(self) -> None:
        for literal in (r'"a\"b"', r'#"a\#"b"#', '##"""a\nb"""##', '"unfinished\\', r'"a\" public struct X {}'):
            with self.subTest(literal=literal):
                self.assertEqual(code_only(literal), "".join("\n" if c == "\n" else " " for c in literal))
        self.assertEqual(wide_access_lines('let s = "ok"\npublic struct Visible {}'), [2])

    def test_strip_imports_removes_only_vendored_modules(self) -> None:
        source = (
            "import Foundation\n"
            "@_implementationOnly import SharedHelpers\n"
            "package import SharedHelpers.Sub // comment\n"
            "/* block header\n"
            "*/ import SharedHelpers\n"
            "import SharedHelpers /* trailing\n"
            "multiline comment */\n"
            "import CoreKit\n"
            'let doc = """\n'
            "import SharedHelpers\n"
            '"""\n'
        )
        stripped = strip_imports(source, ["SharedHelpers"])
        self.assertIn("import Foundation", stripped)
        self.assertIn("import CoreKit", stripped)
        # Real import lines removed, multiline string literal preserved verbatim, and comment delimiters intact!
        self.assertNotIn("@_implementationOnly import SharedHelpers", stripped)
        self.assertNotIn("package import SharedHelpers.Sub", stripped)
        self.assertIn("/* block header\n*/\n", stripped)
        self.assertIn("/* trailing\nmultiline comment */\n", stripped)
        self.assertIn('let doc = """\nimport SharedHelpers\n"""', stripped)
        # Comments embedded between `import` and module name (single-line and multi-line) must be preserved!
        self.assertEqual(strip_imports("import /* keep this */ SharedHelpers", ["SharedHelpers"]), "/* keep this */")
        self.assertEqual(
            strip_imports("import /* keep this */ SharedHelpers\nlet x = 1\n", ["SharedHelpers"]),
            "/* keep this */\nlet x = 1\n",
        )
        self.assertEqual(
            strip_imports("import /* line 1\nline 2 */ SharedHelpers\nlet x = 1\n", ["SharedHelpers"]),
            "/* line 1\nline 2 */\nlet x = 1\n",
        )
        multi = strip_imports("package /* a\nb */ import /* c\nd */ SharedHelpers\nlet y = 2\n", ["SharedHelpers"])
        self.assertNotIn("SharedHelpers", multi)
        self.assertIn("/* a\nb */", multi)
        self.assertIn("/* c\nd */", multi)
        self.assertIn("let y = 2\n", multi)

    def test_requirement_roundtrip_and_branch_rejection(self) -> None:
        for raw, expected in [
            ({"exact": ["1.2.3"]}, {"kind": "exact", "lower": "1.2.3", "upper": None}),
            (
                {"range": [{"lowerBound": "1.4.0", "upperBound": "2.0.0"}]},
                {"kind": "upToNextMajor", "lower": "1.4.0", "upper": "2.0.0"},
            ),
            (
                {"range": [{"lowerBound": "1.4.0", "upperBound": "1.5.0"}]},
                {"kind": "upToNextMinor", "lower": "1.4.0", "upper": "1.5.0"},
            ),
            (
                {"range": [{"lowerBound": "1.4.0", "upperBound": "1.9.0"}]},
                {"kind": "range", "lower": "1.4.0", "upper": "1.9.0"},
            ),
        ]:
            parsed = parse_requirement("demo", raw)
            self.assertEqual(parsed, expected)
            self.assertTrue(render_requirement(parsed))

        with self.assertRaisesRegex(ValueError, "Unsupported vendor requirement"):
            parse_requirement("demo", {"branch": ["main"]})

    def test_render_package_swift_supports_platform_agnostic_and_blocks_leaks(self) -> None:
        manifest = render_package_swift(
            package_name="PureSwift",
            tools_version="5.9",
            platform_args=[],
            products=(ProductSpec("PureSwift", ("PureSwift",)),),
            package_dependencies=[],
            target_specs=[{"name": "PureSwift", "dependencies": []}],
            forbidden_substrings=("my-private-mono",),
        )
        self.assertNotIn("platforms:", manifest)
        with self.assertRaisesRegex(ValueError, "local path"):
            render_package_swift(
                package_name="Bad",
                tools_version="5.9",
                platform_args=[],
                products=(ProductSpec("Bad", ("Bad",)),),
                package_dependencies=['.package(path: "../local")'],
                target_specs=[{"name": "Bad", "dependencies": []}],
            )
        with self.assertRaisesRegex(ValueError, "leaks private monorepo"):
            render_package_swift(
                package_name="Bad",
                tools_version="5.9",
                platform_args=[],
                products=(ProductSpec("Bad", ("Bad",)),),
                package_dependencies=['.package(url: "https://github.com/org/my-private-mono.git", from: "1.0.0")'],
                target_specs=[{"name": "Bad", "dependencies": []}],
                forbidden_substrings=("my-private-mono",),
            )

    def test_resolve_closure_multi_target_and_policy_enforcement(self) -> None:
        graph = {
            "AppKit": {"target_dependencies": ["AppCore", "CoreKit"]},
            "AppCore": {"target_dependencies": ["SharedA"]},
            "SharedA": {"target_dependencies": ["SharedB"]},
            "SharedB": {"target_dependencies": []},
            "CoreKit": {"target_dependencies": ["SharedB"]},
        }
        policies = {
            "CoreKit": PolicySpec("CoreKit", "external", package="core"),
            "SharedA": PolicySpec("SharedA", "vendor"),
            "SharedB": PolicySpec("SharedB", "vendor"),
        }
        closed = resolve_closure(("AppCore", "AppKit"), graph, policies)
        self.assertEqual(set(closed), {"AppCore", "AppKit", "CoreKit", "SharedA", "SharedB"})

        with self.assertRaisesRegex(ValueError, "Missing or rejected"):
            resolve_closure(("AppCore", "AppKit"), graph, {"CoreKit": PolicySpec("CoreKit", "reject")})

    def test_format_platforms(self) -> None:
        tools, exprs = format_platforms(["iOS 15", "macOS 13.4"], "5.9")
        self.assertEqual(tools, "5.9")
        self.assertEqual(exprs, [".iOS(.v15)", '.macOS("13.4")'])

    def test_real_swiftpm_exports_for_template_dag(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            run(["git", "init", "--quiet", "-b", "main", work])
            git(work, "config", "user.name", "Test")
            git(work, "config", "user.email", "test@example.com")
            cfg = load_config(work)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(work, "chore: init", check_whitespace=False)

            cfg = load_config(work)
            # 1. Single-target export with vendored helper + resource folder.
            core_out = Path(tmp) / "out-core"
            core_prov = export_package(cfg, "core", "1.0.0", core_out)
            self.assertTrue((core_out / "Sources/CoreKit/Vendored/SharedHelpers/StringNormalizer.swift").is_file())
            self.assertTrue((core_out / "Sources/CoreKit/Resources/defaults.json").is_file())
            self.assertNotIn("import SharedHelpers", (core_out / "Sources/CoreKit/EventRecord.swift").read_text())
            self.assertEqual(core_prov["fileHashes"], file_hashes(core_out))
            core_dump = dump_package(core_out, isolated=True)
            self.assertEqual(core_dump["name"], "CoreKit")

            # 2. Multi-target export with 2 external packages + separate internal vendored target!
            analytics_out = Path(tmp) / "out-analytics"
            analytics_prov = export_package(cfg, "analytics", "1.0.0", analytics_out)
            self.assertTrue((analytics_out / "Sources/Vendored/SharedHelpers/StringNormalizer.swift").is_file())
            self.assertTrue((analytics_out / "Sources/AnalyticsCore/AnalyticsFormatter.swift").is_file())
            self.assertTrue((analytics_out / "Sources/AnalyticsKit/AnalyticsClient.swift").is_file())
            self.assertEqual(load_json(analytics_out / ".publication.json")["fileHashes"], file_hashes(analytics_out))
            analytics_dump = dump_package(analytics_out, isolated=True)
            target_names = [t["name"] for t in analytics_dump["targets"]]
            self.assertEqual(set(target_names), {"SharedHelpers", "AnalyticsCore", "AnalyticsKit"})
            dep_ids = sorted(d["sourceControl"][0]["identity"] for d in analytics_dump["dependencies"])
            self.assertEqual(dep_ids, ["acme-core-kit", "acme-networking-kit"])
            self.assertEqual(len(analytics_prov["products"]), 1)

    def test_export_rejects_resource_and_metadata_symlinks(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "outside-secret.txt"
            secret.write_text("TOP_SECRET\n", encoding="utf-8")
            work = root / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            run(["git", "init", "--quiet", "-b", "main", work])
            git(work, "config", "user.name", "Test")
            git(work, "config", "user.email", "test@example.com")
            cfg = load_config(work)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)

            # 1. Symlink inside Resources/ must be rejected!
            link = work / "Packages/CoreKit/Sources/CoreKit/Resources/escape.txt"
            link.symlink_to(secret)
            commit_all(work, "chore: symlink resource", check_whitespace=False)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                export_package(load_config(work), "core", "1.0.0", root / "out-res")

            # 2. Remove resource symlink, symlink README.md -> must also be rejected!
            link.unlink()
            readme = work / "Packages/CoreKit/README.md"
            readme.unlink()
            readme.symlink_to(secret)
            commit_all(work, "chore: symlink readme", check_whitespace=False)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                export_package(load_config(work), "core", "1.0.0", root / "out-meta")

            # 3. Restore README, symlink ancestor directory Packages/CoreKit -> must also be rejected (#7)!
            readme.unlink()
            shutil.copyfile(TEMPLATE_DIR / "Packages/CoreKit/README.md", readme)
            moved_core = root / "external-core"
            shutil.move(work / "Packages/CoreKit", moved_core)
            (work / "Packages/CoreKit").symlink_to(moved_core)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                export_package(load_config(work), "core", "1.0.0", root / "out-anc", allow_dirty=True)

    def test_manifest_summary_normalizes_local_target_and_catches_aliases_lang_and_sources(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        from spmcast.swiftpm import manifest_summary

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "a", root / "b"
            for folder, dep_expr in (
                (a, '.target(name: "Sub")'),
                (b, '"Sub"'),
            ):
                (folder / "Sources/Sub").mkdir(parents=True)
                (folder / "Sources/Sub/Sub.swift").write_text("package let s = 1\n", encoding="utf-8")
                (folder / "Sources/Main").mkdir(parents=True)
                (folder / "Sources/Main/Main.swift").write_text("import Sub\npublic let m = s\n", encoding="utf-8")
                (folder / "Package.swift").write_text(
                    '// swift-tools-version: 5.9\n'
                    'import PackageDescription\n'
                    'let package = Package(\n'
                    '    name: "Demo",\n'
                    '    products: [.library(name: "Main", targets: ["Main"])],\n'
                    f'    targets: [.target(name: "Sub"), .target(name: "Main", dependencies: [{dep_expr}])]\n'
                    ')\n',
                    encoding="utf-8",
                )
            # Explicit .target(name:) and byName "Sub" refer to the same local target -> must compare equal!
            self.assertEqual(manifest_summary(a), manifest_summary(b))

            # Adding swiftLanguageVersions or explicit target sources must compare unequal!
            c = root / "c"
            shutil.copytree(b, c)
            (c / "Package.swift").write_text(
                (b / "Package.swift").read_text(encoding="utf-8").replace(
                    ')\n', '    , swiftLanguageVersions: [.v5]\n)\n'
                ),
                encoding="utf-8",
            )
            self.assertNotEqual(manifest_summary(b), manifest_summary(c))

            d = root / "d"
            shutil.copytree(b, d)
            (d / "Package.swift").write_text(
                (b / "Package.swift").read_text(encoding="utf-8").replace(
                    '.target(name: "Sub")', '.target(name: "Sub", sources: ["Sub.swift"])'
                ),
                encoding="utf-8",
            )
            self.assertNotEqual(manifest_summary(b), manifest_summary(d))

            # Adding SwiftPM target pluginUsages (`plugins: [.plugin(...)]`) must compare unequal!
            e = root / "e"
            shutil.copytree(b, e)
            (e / "Plugins/DemoPlugin").mkdir(parents=True)
            (e / "Plugins/DemoPlugin/Plugin.swift").write_text(
                "import PackagePlugin\n@main struct DemoPlugin: BuildToolPlugin {\n"
                "    func createBuildCommands(context: PluginContext, target: Target) async throws -> [Command] { [] }\n"
                "}\n",
                encoding="utf-8",
            )
            (e / "Package.swift").write_text(
                '// swift-tools-version: 5.9\n'
                'import PackageDescription\n'
                'let package = Package(\n'
                '    name: "Demo",\n'
                '    products: [.library(name: "Main", targets: ["Main"])],\n'
                '    targets: [\n'
                '        .plugin(name: "DemoPlugin", capability: .buildTool()),\n'
                '        .target(name: "Sub"),\n'
                '        .target(name: "Main", dependencies: ["Sub"], plugins: [.plugin(name: "DemoPlugin")]),\n'
                '    ]\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertNotEqual(manifest_summary(b), manifest_summary(e))

    def test_export_rejects_plugin_usages_root_swift_language_versions_and_export_check_symlinks(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        from spmcast.ci import export_check

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            run(["git", "init", "--quiet", "-b", "main", work])
            git(work, "config", "user.name", "Test")
            git(work, "config", "user.email", "test@example.com")
            cfg = load_config(work)
            sync_dependency_policy(cfg)
            sync_shared_markers(cfg)
            commit_all(work, "chore: init", check_whitespace=False)

            # 1. Symlinked version.txt must be rejected by export_check before reading!
            outside = root / "outside-ver.txt"
            outside.write_text("9.9.9\n", encoding="utf-8")
            vf = work / "Packages/CoreKit/version.txt"
            orig_ver = vf.read_text(encoding="utf-8")
            vf.unlink()
            vf.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                export_check(load_config(work), "core", build=False, allow_dirty=True)
            vf.unlink()
            vf.write_text(orig_ver, encoding="utf-8")

            # 2. Root Package.swift declaring swiftLanguageVersions must be rejected on export!
            orig_manifest = (work / "Package.swift").read_text(encoding="utf-8")
            (work / "Package.swift").write_text(
                orig_manifest.rstrip()[:-1] + ",\n    swiftLanguageVersions: [.v5]\n)\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "swiftLanguageVersions"):
                export_package(load_config(work), "core", "1.0.0", root / "out-lang", allow_dirty=True)
            (work / "Package.swift").write_text(orig_manifest, encoding="utf-8")

            # 3. Target declaring SwiftPM pluginUsages (`plugins: [...]`) must be rejected on export!
            (work / "Plugins/GenPlugin").mkdir(parents=True)
            (work / "Plugins/GenPlugin/Plugin.swift").write_text(
                "import PackagePlugin\n@main struct GenPlugin: BuildToolPlugin {\n"
                "    func createBuildCommands(context: PluginContext, target: Target) async throws -> [Command] { [] }\n"
                "}\n",
                encoding="utf-8",
            )
            plugged = orig_manifest.replace(
                '            resources: [.process("Resources")]\n        ),',
                '            resources: [.process("Resources")],\n            plugins: [.plugin(name: "GenPlugin")]\n        ),\n'
                '        .plugin(name: "GenPlugin", capability: .buildTool()),',
            )
            (work / "Package.swift").write_text(plugged, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Target plugins"):
                export_package(load_config(work), "core", "1.0.0", root / "out-plug", allow_dirty=True)

    def test_starter_template_passes_after_version_bump_to_1_0_1(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "mono"
            shutil.copytree(TEMPLATE_DIR, work, ignore=shutil.ignore_patterns(".build", ".swiftpm"))
            (work / "Packages/CoreKit/version.txt").write_text("1.0.1\n", encoding="utf-8")
            (work / "Packages/CoreKit/Sources/CoreKit/Version.swift").write_text(
                'public enum CoreKitVersion {\n    public static let current = "1.0.1"\n}\n',
                encoding="utf-8",
            )
            run(["swift", "test", "--filter", "CoreKitTests"], cwd=work)


if __name__ == "__main__":
    unittest.main()
