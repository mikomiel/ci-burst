"""Release metadata agreement for the release-please boundary; no network.

release-please owns the version, ``CHANGELOG.md`` and the release tag. It
updates ``pyproject.toml``, ``ci_burst/__init__.py``, ``uv.lock``, the changelog
and the manifest in one release pull request, so those five must agree before and
after that pull request. This test fails when a hand edit makes one of them
describe a different version.

The test does not prove a release, a tag, a deployment or runtime behaviour.
"""

import fnmatch
import json
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CONFIG = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
POLICY = tomllib.loads((ROOT / ".github" / "merge-guard.toml").read_text(encoding="utf-8"))
MANIFEST = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
LOCK = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
INIT = (ROOT / "ci_burst" / "__init__.py").read_text(encoding="utf-8")

PACKAGE = "ci-burst"
VERSION = r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)"
RELEASED_HEADING = re.compile(rf"^## \[{VERSION}\]", re.MULTILINE)
PACKAGE_VERSION = re.compile(rf'^__version__ = "{VERSION}"$', re.MULTILINE)


class ReleaseConfigTests(unittest.TestCase):
    def test_one_python_package_is_released_from_the_repository_root(self):
        self.assertEqual(CONFIG["release-type"], "python")
        self.assertIs(CONFIG["include-v-in-tag"], True)
        self.assertIs(CONFIG["include-component-in-tag"], False)
        self.assertIs(CONFIG["bump-minor-pre-major"], True)
        self.assertNotIn(True, (CONFIG.get("skip-changelog"), CONFIG.get("skip-github-release")))
        self.assertEqual(list(CONFIG["packages"]), ["."])
        self.assertEqual(CONFIG["packages"]["."]["package-name"], PACKAGE)
        self.assertEqual(PYPROJECT["project"]["name"], PACKAGE)

    def test_readme_links_work_on_the_package_page(self):
        # PyPI shows README.md outside the repository, where a relative link is broken.
        readme = (ROOT / PYPROJECT["project"]["readme"]).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\]\((?!https://)[^)]*\)", readme), [])

    def test_a_release_starts_as_a_draft_with_its_tag(self):
        # release.yml starts from the tag and publishes the draft last.
        self.assertIs(CONFIG["draft"], True)
        self.assertIs(CONFIG["force-tag-creation"], True)

    def test_extra_files_are_limited_to_the_lockfile_and_release_stays_sensitive(self):
        """release-please updates only uv.lock beyond its built-in files; release PRs stay sensitive."""
        extra = {item["path"] for item in CONFIG["packages"]["."]["extra-files"]}
        self.assertEqual(extra, {"uv.lock"})
        ordinary = POLICY["paths"]["ordinary"]
        release_sensitive = extra | {
            "pyproject.toml",
            "ci_burst/__init__.py",
            "release-please-config.json",
            ".release-please-manifest.json",
        }
        for path in sorted(release_sensitive):
            with self.subTest(path=path):
                path_parts = path.split("/")
                self.assertFalse(
                    any(
                        len(path_parts) == len(pattern.split("/"))
                        and all(
                            fnmatch.fnmatchcase(part, pat)
                            for part, pat in zip(path_parts, pattern.split("/"), strict=True)
                        )
                        for pattern in ordinary
                    ),
                    path,
                )

    def test_only_release_relevant_sections_are_visible(self):
        """release-please releases only when its changelog entry is non-empty.

        A visible ``docs`` or ``ci`` section would therefore let a
        documentation-only merge open a patch release, contradicting
        ``CONTRIBUTING.md``. Only ``feat``, ``fix`` and ``perf`` may be visible.
        """
        sections = {
            section["type"]: section
            for section in CONFIG["packages"]["."]["changelog-sections"]
        }
        for commit_type, heading in (
            ("feat", "Added"),
            ("fix", "Fixed"),
            ("perf", "Performance"),
        ):
            with self.subTest(commit_type=commit_type):
                self.assertEqual(sections[commit_type]["section"], heading)
                self.assertFalse(sections[commit_type].get("hidden", False))
        visible = {
            commit_type
            for commit_type, section in sections.items()
            if not section.get("hidden", False)
        }
        self.assertEqual(visible, {"feat", "fix", "perf"})
        for commit_type in ("docs", "ci", "chore", "test", "refactor", "build"):
            with self.subTest(commit_type=commit_type):
                self.assertIs(sections[commit_type]["hidden"], True)


class VersionAgreementTests(unittest.TestCase):
    def test_manifest_holds_one_release_version(self):
        self.assertEqual(list(MANIFEST), ["."])
        self.assertRegex(MANIFEST["."], rf"^{VERSION}$")

    def test_manifest_project_package_and_latest_section_agree(self):
        version = MANIFEST["."]
        self.assertEqual(PYPROJECT["project"]["version"], version)
        (locked,) = [item["version"] for item in LOCK["package"] if item["name"] == PACKAGE]
        self.assertEqual(locked, version)
        match = PACKAGE_VERSION.search(INIT)
        self.assertIsNotNone(match, "ci_burst/__init__.py has no __version__ assignment")
        self.assertEqual(match["version"], version)
        headings = RELEASED_HEADING.findall(CHANGELOG)
        self.assertTrue(headings, "CHANGELOG.md has no released section")
        self.assertEqual(headings[0], version)


if __name__ == "__main__":
    unittest.main()
