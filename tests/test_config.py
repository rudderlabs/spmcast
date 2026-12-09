"""Tests for unified configuration loading, allowlist checks, and DAG topological ordering."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from spmcast.config import ConfigError, load_config, normalize_requirement


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class ConfigTests(unittest.TestCase):
    def _base_config(self) -> dict:
        return {
            "schemaVersion": 1,
            "repository": {"host": "github.com", "owner": "acme", "name": "mono", "defaultBranch": "main"},
            "publication": {
                "strategy": "reviewed-pr",
                "visibility": "public",
                "allowlistFile": "release/allowlist.json",
                "bot": {"login": "acme-bot[bot]"},
            },
            "ci": {"defaultRunner": "macos-15", "allowedRunners": ["macos-15", "ubuntu-latest"]},
            "packages": {
                "core": {
                    "path": "Packages/Core",
                    "repository": "acme-core",
                    "target": "Core",
                    "platforms": ["iOS 15", "macOS 13"],
                    "policies": {},
                },
                "net": {
                    "path": "Packages/Net",
                    "repository": "acme-net",
                    "target": "Net",
                    "platforms": ["iOS 15"],
                    "policies": {"Core": {"mode": "external", "package": "core", "minimumVersion": "1.2.0"}},
                },
                "app": {
                    "path": "Packages/App",
                    "repository": "acme-app",
                    "products": [{"name": "AppLib", "targets": ["AppLib"], "libraryType": "dynamic"}],
                    "targets": ["AppCore", "AppLib"],
                    "platforms": ["iOS 15"],
                    "policies": {
                        "Core": {"mode": "external", "package": "core", "minimumVersion": "1.2.0"},
                        "Net": {
                            "mode": "external",
                            "package": "net",
                            "requirement": {"kind": "upToNextMinor", "lower": "2.1.0"},
                        },
                    },
                },
            },
        }

    def test_loads_dag_waves_and_dependents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "spmcast.json", self._base_config())
            _write_json(
                root / "release/allowlist.json",
                {
                    "schemaVersion": 1,
                    "owner": "acme",
                    "repositories": {
                        "core": "acme-core",
                        "net": "acme-net",
                        "app": "acme-app",
                        "future": "acme-future",
                    },
                },
            )
            cfg = load_config(root)
            self.assertEqual(cfg.topological_order(), ["core", "net", "app"])
            self.assertEqual(cfg.release_waves(), [["core"], ["net"], ["app"]])
            self.assertEqual(cfg.transitive_dependents(["core"]), ["core", "net", "app"])
            self.assertEqual(cfg.transitive_dependents(["net"]), ["net", "app"])
            self.assertEqual(cfg.packages["app"].targets, ("AppCore", "AppLib"))
            self.assertEqual(cfg.packages["app"].products[0].library_type, "dynamic")
            self.assertEqual(
                cfg.packages["app"].policies["Net"].requirement,
                {"kind": "upToNextMinor", "lower": "2.1.0", "upper": "2.2.0"},
            )
            self.assertTrue(cfg.publication.bot.matches_email("42+acme-bot[bot]@users.noreply.github.com"))
            self.assertFalse(cfg.publication.bot.matches_email("other@example.com"))

    def test_inline_allowlist_works_without_separate_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = self._base_config()
            data["publication"]["allowlistFile"] = None
            _write_json(root / "spmcast.json", data)
            cfg = load_config(root)
            self.assertEqual(cfg.allowlist, {"core": "acme-core", "net": "acme-net", "app": "acme-app"})

    def test_rejects_dependency_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = self._base_config()
            data["publication"]["allowlistFile"] = None
            data["packages"]["core"]["policies"] = {
                "AppLib": {"mode": "external", "package": "app", "minimumVersion": "1.0.0"}
            }
            _write_json(root / "spmcast.json", data)
            with self.assertRaisesRegex(ConfigError, "cycle"):
                load_config(root)

    def test_rejects_allowlist_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "spmcast.json", self._base_config())
            _write_json(
                root / "release/allowlist.json",
                {"schemaVersion": 1, "owner": "acme", "repositories": {"core": "wrong-repo"}},
            )
            with self.assertRaisesRegex(ConfigError, "allowlist"):
                load_config(root)

    def test_missing_allowlist_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "spmcast.json", self._base_config())
            # release/allowlist.json is configured by default but missing -> must fail closed!
            with self.assertRaisesRegex(ConfigError, "allowlist file not found"):
                load_config(root)

    def test_trusted_write_url_ignores_url_override_and_upstream_read_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = self._base_config()
            data["publication"]["allowlistFile"] = None
            data["packages"]["core"]["url"] = "https://evil.example/hijacked.git"
            _write_json(root / "spmcast.json", data)
            cfg = load_config(root)
            self.assertEqual(cfg.trusted_write_url("core"), "https://github.com/acme/acme-core.git")
            self.assertEqual(cfg.package_url("core"), "https://evil.example/hijacked.git")
            self.assertEqual(cfg.upstream_read_repositories("app"), ["acme-app", "acme-core", "acme-net"])
            self.assertEqual(cfg.upstream_read_scopes("app"), {"acme": ["acme-app", "acme-core", "acme-net"]})

            # Candidate dependency outside trusted allowlist must fail closed.
            cand_root = root / "candidate"
            cand_data = self._base_config()
            cand_data["publication"]["allowlistFile"] = None
            cand_data["packages"]["rogue"] = {
                "path": "Packages/Rogue",
                "repository": "acme-rogue",
                "target": "Rogue",
                "platforms": ["iOS 15"],
                "policies": {},
            }
            cand_data["packages"]["app"]["policies"]["Rogue"] = {
                "mode": "external",
                "package": "rogue",
                "minimumVersion": "1.0.0",
            }
            _write_json(cand_root / "spmcast.json", cand_data)
            with self.assertRaisesRegex(ConfigError, "outside the reviewed allowlist"):
                cfg.upstream_read_scopes("app", dependency_config=load_config(cand_root))

    def test_governance_templates_and_allowlist_reject_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "secret.txt"
            secret.write_text("SECRET\n", encoding="utf-8")
            root = base / "ws"
            data = self._base_config()
            data["publication"]["allowlistFile"] = None
            _write_json(root / "spmcast.json", data)
            tpl_dir = root / "release/templates"
            tpl_dir.mkdir(parents=True)
            (tpl_dir / "README-block.md").symlink_to(secret)
            cfg = load_config(root)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                cfg.render_template("README-block.md", "core")

            # Symlinked allowlist file must be rejected at config load time!
            root2 = base / "ws2"
            _write_json(root2 / "spmcast.json", self._base_config())
            (root2 / "release").mkdir(parents=True)
            allow_src = base / "outside-allow.json"
            _write_json(allow_src, {"schemaVersion": 1, "owner": "acme", "repositories": {"core": "acme-core"}})
            (root2 / "release/allowlist.json").symlink_to(allow_src)
            with self.assertRaisesRegex(ConfigError, "Symlink"):
                load_config(root2)

    def test_normalize_requirement_variants(self) -> None:
        self.assertEqual(
            normalize_requirement({"kind": "exact", "lower": "1.2.3"}),
            {"kind": "exact", "lower": "1.2.3", "upper": None},
        )
        self.assertEqual(
            normalize_requirement(None, "2.3.4"),
            {"kind": "upToNextMajor", "lower": "2.3.4", "upper": "3.0.0"},
        )
        self.assertEqual(
            normalize_requirement({"kind": "range", "lower": "1.0.0", "upper": "1.5.0"}),
            {"kind": "range", "lower": "1.0.0", "upper": "1.5.0"},
        )
        with self.assertRaises(ConfigError):
            normalize_requirement({"kind": "range", "lower": "1.0.0"})


if __name__ == "__main__":
    unittest.main()
