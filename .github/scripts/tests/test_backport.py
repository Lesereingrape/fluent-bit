"""Guard the label-driven backport: label parsing, commit selection and cherry-picking."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".github/scripts"))

import backport  # noqa: E402


class Repository:
    """A throwaway repository with a `master` and a `5.2` branch behind an `origin` remote."""

    def __init__(self, directory):
        self.path = str(Path(directory) / "work")
        upstream = str(Path(directory) / "upstream.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", upstream], check=True)
        subprocess.run(["git", "clone", "-q", upstream, self.path], check=True,
                       capture_output=True)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("checkout", "-q", "-b", "master")
        self.commit("core: add base", "base.c", "base\n")
        self.git("branch", "5.2")
        self.git("push", "-q", "origin", "master", "5.2")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, check=True, text=True,
                              capture_output=True).stdout.strip()

    def commit(self, subject, path, content):
        Path(self.path, path).write_text(content)
        self.git("add", path)
        self.git("commit", "-q", "-s", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def publish(self):
        self.git("push", "-q", "origin", "master", "5.2")
        self.git("fetch", "-q", "origin")


class LabelTest(unittest.TestCase):
    def test_backport_labels_name_a_release_branch(self):
        self.assertEqual(backport.target_from_label("backport-5.2"), "5.2")
        self.assertEqual(backport.target_from_label("backport-10.11"), "10.11")

    def test_other_labels_are_ignored(self):
        for label in ("docs-required", "backport to v5.1.x", "backport-master", "backport-5.2.1",
                      "backport-5.2; rm -rf /", "backport-", "", None):
            self.assertIsNone(backport.target_from_label(label), label)

    def test_title_gets_the_marker_once_and_at_the_end(self):
        title = backport.backport_title("in_tail: fix rotation", "5.2")
        self.assertEqual(title, "in_tail: fix rotation [Backport to 5.2]")
        self.assertEqual(backport.backport_title(title, "5.2"), title)

    def test_branch_name(self):
        self.assertEqual(backport.backport_branch("5.2", 123), "backport/5.2/pr-123")


class CommitSelectionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Repository(self.directory.name)

    def test_rebase_merge_returns_every_commit_in_order(self):
        first = self.repo.commit("in_tail: fix rotation", "tail.c", "one\n")
        second = self.repo.commit("tests: runtime: cover rotation", "test.c", "two\n")
        commits = backport.merged_commits(self.repo.path, second,
                                          ["in_tail: fix rotation",
                                           "tests: runtime: cover rotation"])
        self.assertEqual(commits, [first, second])

    def test_squash_merge_returns_the_single_commit(self):
        self.repo.commit("out_http: unrelated", "http.c", "x\n")
        squashed = self.repo.commit("in_tail: fix rotation (#1)", "tail.c", "one\n")
        commits = backport.merged_commits(self.repo.path, squashed,
                                          ["in_tail: fix rotation", "fixup", "more fixup"])
        self.assertEqual(commits, [squashed])

    def test_merge_commit_is_refused(self):
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit("in_tail: fix rotation", "tail.c", "one\n")
        self.repo.git("checkout", "-q", "master")
        self.repo.commit("out_http: unrelated", "http.c", "x\n")
        self.repo.git("merge", "-q", "--no-ff", "-m", "Merge pull request #1", "feature")
        merge = self.repo.git("rev-parse", "HEAD")

        with self.assertRaises(backport.BackportError) as raised:
            backport.merged_commits(self.repo.path, merge, ["in_tail: fix rotation"])
        self.assertIn("by hand", str(raised.exception))

    def test_single_commit_pull_request(self):
        only = self.repo.commit("in_tail: fix rotation", "tail.c", "one\n")
        self.assertEqual(backport.merged_commits(self.repo.path, only, ["in_tail: fix rotation"]),
                         [only])


class CherryPickTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Repository(self.directory.name)

    def test_commits_land_on_the_release_branch_with_their_origin(self):
        first = self.repo.commit("in_tail: fix rotation", "tail.c", "one\n")
        second = self.repo.commit("tests: runtime: cover rotation", "test.c", "two\n")
        self.repo.publish()

        applied = backport.cherry_pick(self.repo.path, "origin/5.2", "backport/5.2/pr-1",
                                       [first, second])

        self.assertEqual(applied, [first, second])
        self.assertEqual(self.repo.git("log", "--format=%s", "origin/5.2..backport/5.2/pr-1"),
                         "tests: runtime: cover rotation\nin_tail: fix rotation")
        message = self.repo.git("log", "-1", "--format=%B", "backport/5.2/pr-1")
        self.assertIn(f"(cherry picked from commit {second})", message)
        self.assertIn("Signed-off-by: Test <test@example.invalid>", message)
        self.assertEqual(self.repo.git("log", "-1", "--format=%an", "backport/5.2/pr-1"), "Test")

    def test_commit_already_in_the_release_branch_is_skipped(self):
        first = self.repo.commit("in_tail: fix rotation", "tail.c", "one\n")
        second = self.repo.commit("tests: runtime: cover rotation", "test.c", "two\n")
        self.repo.git("checkout", "-q", "5.2")
        self.repo.git("cherry-pick", first)
        self.repo.git("checkout", "-q", "master")
        self.repo.publish()

        applied = backport.cherry_pick(self.repo.path, "origin/5.2", "backport/5.2/pr-1",
                                       [first, second])

        self.assertEqual(applied, [second])
        self.assertEqual(self.repo.git("status", "--porcelain"), "")

    def test_conflict_leaves_a_clean_tree_and_names_the_commit(self):
        self.repo.git("checkout", "-q", "5.2")
        self.repo.commit("core: diverge", "base.c", "release\n")
        self.repo.git("checkout", "-q", "master")
        conflicting = self.repo.commit("core: change base", "base.c", "development\n")
        self.repo.publish()

        with self.assertRaises(backport.BackportError) as raised:
            backport.cherry_pick(self.repo.path, "origin/5.2", "backport/5.2/pr-1", [conflicting])

        self.assertIn(conflicting[:12], str(raised.exception))
        self.assertIn("`base.c`", str(raised.exception))
        self.assertIn("`5.2`", str(raised.exception))
        self.assertEqual(self.repo.git("status", "--porcelain"), "")
        self.assertEqual(self.repo.git("rev-parse", "HEAD"), self.repo.git("rev-parse",
                                                                           "origin/5.2"))

    def test_manual_steps_list_every_commit(self):
        steps = backport.manual_steps("5.2", "backport/5.2/pr-1", ["a" * 40, "b" * 40])
        self.assertIn("git checkout -b backport/5.2/pr-1 origin/5.2", steps)
        self.assertIn("git cherry-pick -x aaaaaaaaaaaa bbbbbbbbbbbb", steps)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / ".github/workflows/pr-backport.yaml").read_text())
        self.job = self.workflow["jobs"]["backport"]

    def test_runs_only_for_merged_pull_requests(self):
        self.assertIn("github.event.pull_request.merged == true", self.job["if"])

    def test_never_checks_out_the_pull_request(self):
        checkout = self.job["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ github.event.repository.default_branch }}")
        text = (ROOT / ".github/workflows/pr-backport.yaml").read_text()
        self.assertNotIn("pull_request.head", text)

    def test_event_data_reaches_the_shell_through_the_environment_only(self):
        for step in self.job["steps"]:
            self.assertNotIn("${{", step.get("run", ""), step.get("name"))

    def test_write_access_is_limited_to_the_job(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "write", "pull-requests": "write"})


if __name__ == "__main__":
    unittest.main()
