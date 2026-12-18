import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
SPEC = importlib.util.spec_from_file_location("promote_chart_under_test", ROOT / "scripts/ci/promote_chart.py")
promote_chart = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(promote_chart)

DIGEST = "sha256:" + "a" * 64
REPOSITORY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/openg2p/farmer-registry/staff-api"
VALUES = """registry:
  staffApi:
    image:
      repository: "%s"
      # pinned by the build
      tag: "develop-1@%s"
  other:
    image:
      repository: openg2p/other
      tag: 1.2.3
""" % (REPOSITORY, DIGEST)
INDEX = """apiVersion: v1
entries:
  openg2p-crop:
  - annotations:
      oan.org/source-commit: ccc
    digest: d3
    name: openg2p-crop
    version: 0.0.0-develop.9
  openg2p-farmer:
  - annotations:
      oan.org/source-commit: aaa
    digest: d1
    name: openg2p-farmer
    version: 0.0.0-develop.9
  - annotations:
      oan.org/source-commit: bbb
    dependencies:
    - name: postgresql
      repository: https://example.org
      version: 1.2.3
    digest: d2
    name: openg2p-farmer
    version: 0.0.0-develop.10
generated: "2026-11-05T00:00:00Z"
"""


class IndexTests(unittest.TestCase):
    def test_only_the_named_chart_is_read_newest_first(self):
        entries = promote_chart.index_entries(INDEX, "openg2p-farmer")
        self.assertEqual([item["version"] for item in entries], ["0.0.0-develop.10", "0.0.0-develop.9"])
        self.assertEqual(entries[0], {"version": "0.0.0-develop.10", "commit": "bbb", "digest": "d2"})

    def test_versions_are_ordered_as_semver_across_the_naming_change(self):
        index = INDEX.replace("    version: 0.0.0-develop.9\n  - annotations", "    version: 1.0.0-develop.3\n  - annotations")
        entries = promote_chart.index_entries(index, "openg2p-farmer")
        self.assertEqual([item["version"] for item in entries], ["1.0.0-develop.3", "0.0.0-develop.10"])

    def test_a_chart_that_is_not_listed_has_no_entries(self):
        self.assertEqual(promote_chart.index_entries(INDEX, "openg2p-da"), [])

    def test_channel_is_read_at_a_commit_and_not_through_the_branch_cache(self):
        real = promote_chart.run
        commands = []
        promote_chart.run = lambda command: commands.append(command) or "abc123\trefs/heads/main\n"
        try:
            self.assertIn("/oan-helm/abc123/repository/develop/", promote_chart.channel())
            self.assertEqual(commands, [["git", "ls-remote", promote_chart.CHART_SOURCE, "refs/heads/main"]])
            self.assertIsInstance(promote_chart.CHART_SOURCE, str)
        finally:
            promote_chart.run = real


class TreeTests(unittest.TestCase):
    ENTRIES = [{"version": "2", "commit": "b"}, {"version": "1", "commit": "a"}]

    def test_the_chart_of_the_same_tree_is_chosen(self):
        entry = promote_chart.built_from_tree(self.ENTRIES, "tree-a", {"a": "tree-a", "b": "tree-b"}.get)
        self.assertEqual(entry["version"], "1")

    def test_a_tree_develop_never_built_is_refused(self):
        with self.assertRaises(ValueError):
            promote_chart.built_from_tree(self.ENTRIES, "tree-c", {"a": "tree-a", "b": "tree-b"}.get)


class SourceTreeTests(unittest.TestCase):
    """A staging checkout holds only the staging branch, shallow: most source commits of the develop charts are absent."""

    def setUp(self):
        start = os.getcwd()
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.addCleanup(os.chdir, start)
        self.origin = Path(self.scratch.name) / "origin"
        self.origin.mkdir()
        self.git(self.origin, "init", "--quiet", "--initial-branch=develop")
        self.develop = [self.commit("one"), self.commit("two")]
        self.trees = [self.git(self.origin, "rev-parse", sha + "^{tree}") for sha in self.develop]
        self.checkout = Path(self.scratch.name) / "checkout"
        subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "develop", self.origin.as_uri(),
                        str(self.checkout)], check=True)
        os.chdir(str(self.checkout))

    @staticmethod
    def git(folder, *command):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
        return subprocess.run(["git", "-C", str(folder)] + list(command), check=True, env=env, stdout=subprocess.PIPE,
                              universal_newlines=True).stdout.strip()

    def commit(self, name):
        (self.origin / "file").write_text(name)
        self.git(self.origin, "add", "file")
        self.git(self.origin, "commit", "--quiet", "-m", name)
        return self.git(self.origin, "rev-parse", "HEAD")

    def test_a_commit_missing_from_the_checkout_is_fetched(self):
        self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", "--quiet", self.develop[0] + "^{commit}"]).returncode, 1)
        self.assertEqual(promote_chart.source_tree(self.develop[0]), self.trees[0])

    def test_a_commit_that_cannot_be_fetched_is_skipped(self):
        self.assertIsNone(promote_chart.source_tree("f" * 40))

    def test_a_malformed_commit_is_skipped_without_calling_git(self):
        for commit in ("--upload-pack=touch /tmp/x", "abc123", self.develop[0][:39], self.develop[0] + "0", ""):
            with self.subTest(commit=commit), mock.patch.object(promote_chart.subprocess, "run") as run:
                self.assertIsNone(promote_chart.source_tree(commit))
                run.assert_not_called()

    def test_the_chart_after_an_unfetchable_commit_is_still_found(self):
        entries = [{"version": "3", "commit": "f" * 40}, {"version": "2", "commit": self.develop[0]}]
        entry = promote_chart.built_from_tree(entries, self.trees[0], promote_chart.source_tree)
        self.assertEqual(entry["version"], "2")


class ImageTests(unittest.TestCase):
    def test_only_images_pinned_to_a_digest_are_listed(self):
        self.assertEqual(promote_chart.pinned_images(VALUES), [(REPOSITORY, "develop-1", DIGEST)])

    def test_a_pinned_tag_without_repository_is_refused(self):
        with self.assertRaises(ValueError):
            promote_chart.pinned_images('tag: "x@%s"\n' % DIGEST)

    def test_the_tag_changes_without_digest(self):
        result = promote_chart.with_version_tag(VALUES, "1.0.0-rc.5")
        self.assertIn('      tag: "1.0.0-rc.5"\n', result)
        self.assertIn("      # pinned by the build\n", result)
        self.assertIn('      tag: "1.0.0-rc.5"\n', result)

    def test_tagged_images_accepts_tag_without_digest(self):
        no_digest = 'app:\n  image:\n    repository: "%s"\n    tag: "0.0.1-develop.5"\n' % REPOSITORY
        self.assertEqual(
            promote_chart.tagged_images(no_digest),
            [(REPOSITORY, "0.0.1-develop.5", None)],
        )
        self.assertEqual(
            promote_chart.with_version_tag(no_digest, "0.0.1-staging.6"),
            'app:\n  image:\n    repository: "%s"\n    tag: "0.0.1-staging.6"\n' % REPOSITORY,
        )

    def test_an_image_outside_ecr_is_not_tagged(self):
        self.assertFalse(promote_chart.add_tag("docker.io/openg2p/other", DIGEST, "staging"))


class StagingVersionTests(unittest.TestCase):
    def test_init_yaml_gives_the_staging_version_and_there_is_no_moving_tag(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "init.yaml").write_text("version: 1.0.0\nrpVersion: 1.2.2-rc.625\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"BUILD_NUMBER": "12"}), \
                    mock.patch.object(sys.modules["package_chart"], "derive_version") as older:
                self.assertEqual(promote_chart.staging_version(folder), "1.0.0-staging.12")
            older.assert_not_called()
        self.assertFalse(hasattr(promote_chart, "MOVING_TAG"))

    def test_a_repository_without_init_yaml_keeps_the_older_version(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(sys.modules["package_chart"], "derive_version", return_value="1.0.0-rc.554") as older:
            self.assertEqual(promote_chart.staging_version(folder), "1.0.0-rc.554")
        older.assert_called_once_with("staging")

    def test_staging_version_from_develop_replaces_develop_tag_without_init_yaml(self):
        with mock.patch.dict(os.environ, {"BUILD_NUMBER": "42"}):
            self.assertEqual(
                promote_chart._staging_version_from_develop("0.0.1-develop.106"),
                "0.0.1-staging.42",
            )


class WaitForTreeTests(unittest.TestCase):
    def _mock_index(self, bodies):
        responses = [mock.MagicMock(read=mock.Mock(return_value=b.encode("utf-8"))) for b in bodies]
        return mock.patch.object(promote_chart.urllib.request, "urlopen", side_effect=responses)

    def test_returns_immediately_when_chart_is_already_published(self):
        with mock.patch.object(promote_chart, "channel", return_value="https://example.test/"), \
                self._mock_index([INDEX]):
            source, entry = promote_chart.wait_for_tree(
                "openg2p-farmer", "tree-a", {"aaa": "tree-a", "bbb": "tree-b"}.get
            )
        self.assertEqual(source, "https://example.test/")
        self.assertEqual(entry["version"], "0.0.0-develop.9")

    def test_polls_until_develop_chart_is_published_when_tree_is_on_develop(self):
        empty_index = "entries:\n  openg2p-farmer: []\n"
        with mock.patch.object(promote_chart, "channel", return_value="https://example.test/"), \
                mock.patch.object(promote_chart, "_tree_on_develop", return_value=True), \
                mock.patch.object(promote_chart.time, "sleep") as sleep, \
                self._mock_index([empty_index, INDEX]):
            _source, entry = promote_chart.wait_for_tree(
                "openg2p-farmer", "tree-a", {"aaa": "tree-a", "bbb": "tree-b"}.get,
                wait_seconds=60, poll_seconds=10,
            )
        self.assertEqual(entry["version"], "0.0.0-develop.9")
        sleep.assert_called_once_with(10)

    def test_fails_immediately_when_tree_is_not_on_develop(self):
        empty_index = "entries:\n  openg2p-farmer: []\n"
        with mock.patch.object(promote_chart, "channel", return_value="https://example.test/"), \
                mock.patch.object(promote_chart, "_tree_on_develop", return_value=False), \
                mock.patch.object(promote_chart.time, "sleep") as sleep, \
                self._mock_index([empty_index]):
            with self.assertRaises(ValueError):
                promote_chart.wait_for_tree(
                    "openg2p-farmer", "tree-c", {"a": "tree-a"}.get,
                    wait_seconds=60, poll_seconds=10,
                )
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
