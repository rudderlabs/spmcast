"""Check the Python CLI release independently of the Swift package workflows."""
import json
from pathlib import Path
import sys
import unittest

import yaml

from spmcast import __version__

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


class CliReleaseTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 11), "tomllib requires Python 3.11")
    def test_release_matches_package_and_cli(self):
        import tomllib

        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        config = json.loads((ROOT / "release-please-config.json").read_text())
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
        self.assertEqual(config["release-type"], "python")
        self.assertEqual(list(config["packages"]), ["."])
        self.assertEqual(config["packages"]["."]["package-name"], project["name"])
        self.assertFalse(config["include-component-in-tag"])
        # Before the first release, the Python strategy starts at 0.1.0.
        expected = "0.1.0" if manifest["."] == "0.0.0" else manifest["."]
        self.assertEqual(project["version"], expected)
        self.assertEqual(__version__, expected)

    def test_release_hands_off_to_protected_pypi_workflow(self):
        release = yaml.load((WORKFLOWS / "release-please.yml").read_text(), Loader=yaml.BaseLoader)
        publish = yaml.load((WORKFLOWS / "publish-pypi.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(release["on"]["push"]["branches"], ["main"])
        self.assertEqual(release["permissions"], {"contents": "read"})
        job = release["jobs"]["release"]
        self.assertIn("github.repository == 'rudderlabs/spmcast'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("vars.SPMCAST_RELEASES_ENABLED == 'true'", job["if"])
        self.assertEqual(job["environment"], "release")
        self.assertNotIn("permissions", job)
        steps = {step["uses"].split("@")[0]: step for step in job["steps"]}
        app = steps["actions/create-github-app-token"]
        self.assertEqual(app["with"]["client-id"], "${{ vars.RELEASE_APP_CLIENT_ID }}")
        self.assertEqual(app["with"]["private-key"], "${{ secrets.SPMCAST_RELEASE_APP_PRIVATE_KEY }}")
        inputs = steps["googleapis/release-please-action"]["with"]
        self.assertEqual(inputs["token"], "${{ steps." + app["id"] + ".outputs.token }}")
        self.assertEqual(inputs["target-branch"], "main")
        self.assertEqual(inputs["config-file"], "release-please-config.json")
        self.assertEqual(inputs["manifest-file"], ".release-please-manifest.json")
        self.assertEqual(publish["on"], {"release": {"types": ["published"]}})
        self.assertEqual(publish["jobs"]["publish"]["environment"]["name"], "pypi")
