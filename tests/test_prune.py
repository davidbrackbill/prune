import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import prune
from prune import PR, BranchConfig, Facts, Git, Worktree

DEFAULT_OID = "d" * 40
HEAD = "a" * 40
MERGED_HEAD = "b" * 40


def ancestry(*pairs):
    """is_ancestor stub: true only for the given (commit, descendant) pairs."""
    return lambda a, b: (a, b) in pairs


def facts(**kw):
    wt = Worktree(Path("/r/tree"), head=HEAD, branch=kw.pop("branch", "dev/x"), locked=kw.pop("locked", False))
    kw.setdefault("not_in_default", 2)
    return Facts(wt, **kw)


NOW = 1_000_000_000.0
DAY = 86400


def classify(f, prs=(), pairs=(), cwd="/elsewhere", stale_days=0):
    return prune.classify(
        f,
        list(prs),
        is_ancestor=ancestry(*pairs),
        default_oid=DEFAULT_OID,
        default="main",
        cwd=Path(cwd),
        stale_days=stale_days,
        now=NOW,
    )


MERGED = PR(7, "MERGED", MERGED_HEAD)
OPEN = PR(8, "OPEN", "c" * 40)


class ClassifyTest(unittest.TestCase):
    def test_stale_first(self):
        self.assertEqual(classify(facts(stale=True, dirty=3)).action, "stale")

    def test_merged(self):
        v = classify(facts(upstream="gone"), [MERGED], [(HEAD, MERGED_HEAD)])
        self.assertEqual((v.action, v.reason), ("merged", "PR #7 merged and HEAD is in its head"))

    def test_merged_pr_but_local_commits_beyond_it(self):
        v = classify(facts(upstream="gone"), [MERGED])
        self.assertEqual(v.action, "beyond")
        self.assertIn("beyond the merged PR head", v.reason)

    def test_in_default_branch(self):
        self.assertEqual(classify(facts(), pairs=[(HEAD, DEFAULT_OID)]).action, "default")

    def test_no_changes_needs_an_upstream(self):
        self.assertEqual(classify(facts(upstream="origin/dev/x", unpushed=0)).action, "nochanges")
        self.assertEqual(classify(facts(upstream="none")).reason, "no upstream; 2 commit(s) not in origin/main")

    def test_unpushed(self):
        v = classify(facts(upstream="origin/dev/x", unpushed=3))
        self.assertEqual((v.action, v.reason), ("keep", "3 commit(s) not pushed to origin/dev/x"))

    def test_landed_commits_are_removable(self):
        v = classify(facts(landed=True, unpushed=2))
        self.assertEqual((v.action, v.reason), ("landed", "every change is already in origin/main"))

    def test_dirty_tree_with_nothing_committed_beyond_default_is_offered_for_wiping(self):
        v = classify(facts(dirty=3), pairs=[(HEAD, DEFAULT_OID)])
        self.assertEqual(v.action, "wipe")
        self.assertIn("3 uncommitted path(s)", v.reason)

    def test_dirty_tree_with_local_env_files_is_not_wiped(self):
        self.assertEqual(classify(facts(dirty=3, env_files=[".env"]), pairs=[(HEAD, DEFAULT_OID)]).action, "keep")

    def test_dirty_tree_with_commits_beyond_default_is_kept(self):
        self.assertEqual(classify(facts(dirty=3, landed=True)).action, "keep")

    def test_dirty_beats_merged(self):
        v = classify(facts(dirty=2), [MERGED], [(HEAD, MERGED_HEAD)])
        self.assertEqual((v.action, v.reason), ("keep", "dirty: 2 modified/untracked path(s)"))

    def test_ignored_env_file_keeps(self):
        v = classify(facts(env_files=[".env.local"]), pairs=[(HEAD, DEFAULT_OID)])
        self.assertEqual((v.action, v.reason), ("keep", "holds ignored local config: .env.local"))

    def test_locked_and_cwd_keep(self):
        self.assertEqual(classify(facts(locked=True), pairs=[(HEAD, DEFAULT_OID)]).reason, "worktree is locked")
        v = classify(facts(), pairs=[(HEAD, DEFAULT_OID)], cwd="/r/tree/sub")
        self.assertEqual(v.reason, "current directory is inside it")

    def test_clean_pushed_tree_with_open_pr_is_removed(self):
        self.assertEqual(classify(facts(upstream="origin/dev/x", unpushed=0), [OPEN]).action, "nochanges")

    def test_detached_tree_in_a_merged_pr_found_by_commit_is_merged(self):
        v = classify(facts(branch=None, head_pr=83744))
        self.assertEqual((v.action, v.reason), ("merged", "HEAD is in merged PR #83744"))

    def test_dirty_edits_already_in_default_are_offered_for_wiping_when_the_pr_merged(self):
        v = classify(facts(dirty=1, dirty_landed=True), [MERGED])
        self.assertEqual(v.action, "wipe")
        self.assertIn("already in origin/main", v.reason)

    def test_dirty_edits_already_in_default_do_not_free_a_detached_tree_with_unlanded_commits(self):
        self.assertEqual(classify(facts(branch=None, dirty=1, dirty_landed=True)).action, "keep")

    def test_dirty_edits_not_in_default_are_kept(self):
        self.assertEqual(classify(facts(dirty=1), [MERGED]).action, "keep")

    def test_detached(self):
        v = classify(facts(branch=None))
        self.assertEqual(v.reason, "detached HEAD with 2 commit(s) not in origin/main")
        # a detached HEAD is never matched against PRs, even if one contains it
        self.assertEqual(classify(facts(branch=None), [MERGED], [(HEAD, MERGED_HEAD)]).action, "keep")


CLOSED = PR(9, "CLOSED", "e" * 40)


class ClosedAndOldTest(unittest.TestCase):
    def test_closed_pr_with_unpushed_commits_is_prompted(self):
        v = classify(facts(upstream="origin/dev/x", unpushed=3), [CLOSED])
        self.assertEqual(v.action, "closed")
        self.assertIn("PR #9 closed unmerged", v.reason)

    def test_newest_pr_decides(self):
        reopened = PR(10, "OPEN", "f" * 40)
        self.assertEqual(classify(facts(upstream="origin/dev/x", unpushed=3), [CLOSED, reopened]).action, "keep")

    def test_closed_pr_with_dirty_tree_is_kept(self):
        self.assertEqual(classify(facts(dirty=1), [CLOSED]).action, "keep")

    def test_old_with_unpushed_commits_is_prompted(self):
        f = facts(upstream="none", head_time=int(NOW - 61 * DAY))
        v = classify(f, stale_days=60)
        self.assertEqual(v.action, "old")
        self.assertIn("no commits in 61 days", v.reason)

    def test_recent_or_disabled_is_kept(self):
        f = facts(upstream="none", head_time=int(NOW - 59 * DAY))
        self.assertEqual(classify(f, stale_days=60).action, "keep")
        f = facts(upstream="none", head_time=int(NOW - 400 * DAY))
        self.assertEqual(classify(f, stale_days=0).action, "keep")

    def test_old_but_dirty_is_kept(self):
        self.assertEqual(classify(facts(dirty=2, head_time=int(NOW - 90 * DAY)), stale_days=60).action, "keep")


class BranchActionTest(unittest.TestCase):
    def act(self, prs=(), pairs=()):
        return prune.branch_action(
            HEAD,
            list(prs),
            is_ancestor=ancestry(*pairs),
            default_oid=DEFAULT_OID,
            default="main",
            not_in_default=lambda: 4,
        )

    def test_delete_when_in_default_or_merged_pr(self):
        self.assertEqual(self.act(pairs=[(HEAD, DEFAULT_OID)]), ("delete", "tip is in origin/main"))
        self.assertEqual(self.act([MERGED], [(HEAD, MERGED_HEAD)]), ("delete", "tip is in merged PR #7"))

    def test_unset_otherwise(self):
        self.assertEqual(self.act([MERGED, OPEN]), ("unset", "4 commit(s) not in origin/main"))
        # an open PR containing the tip is not enough
        self.assertEqual(self.act([OPEN], [(HEAD, OPEN.head_oid)])[0], "unset")


class ParseTest(unittest.TestCase):
    def test_worktrees(self):
        porcelain = (
            "worktree /r/repo.git\nbare\n\n"
            "worktree /r/a\nHEAD 1111\nbranch refs/heads/dev/a\n\n"
            "worktree /r/b\nHEAD 2222\ndetached\nlocked reason\n\n"
            "worktree /r/c\nHEAD 3333\nbranch refs/heads/c\nprunable gitdir file points to non-existent location\n"
        )
        a, b, c = prune.parse_worktrees(porcelain)[1:]
        self.assertEqual((a.path, a.head, a.branch), (Path("/r/a"), "1111", "dev/a"))
        self.assertTrue(b.locked and b.branch is None)
        self.assertTrue(c.prunable)

    def test_status_counts_renames_once_and_splits_ignored(self):
        z = " M a.go\0R  new.go\0old.go\0?? notes.txt\0!! .env\0!! bin/\0"
        self.assertEqual(prune.parse_status(z), (3, [".env", "bin/"]))
        self.assertEqual(prune.parse_status(""), (0, []))

    def test_scope(self):
        repo = Path("/r/project.git")
        self.assertEqual(prune.scope_of(repo, repo, "main"), "bare")
        self.assertEqual(prune.scope_of(Path("/r/main"), repo, "main"), "default")
        self.assertEqual(prune.scope_of(Path("/r/feature"), repo, "main"), "in")
        self.assertEqual(prune.scope_of(prune.HOME / ".tool-a/t", repo, "main"), "tool")
        self.assertEqual(prune.scope_of(Path("/private/tmp/claude-501/x"), repo, "main"), "scratch")
        self.assertEqual(prune.scope_of(Path("/other/x"), repo, "main"), "elsewhere")

    def test_pr_name(self):
        cfg = BranchConfig(
            "main",
            merge={"pr-412": "refs/heads/someone/fix", "dev/a": "refs/heads/main", "fork": "refs/heads/x"},
            remote={"pr-412": "origin", "dev/a": "origin", "fork": "upstream"},
        )
        self.assertEqual(cfg.pr_name("pr-412"), "someone/fix")
        self.assertEqual(cfg.pr_name("dev/a"), "dev/a")  # tracks the default branch: use the local name
        self.assertEqual(cfg.pr_name("fork"), "fork")  # not on origin
        self.assertEqual(cfg.pr_name("plain"), "plain")

    def test_github_slug(self):
        for url in [
            "https://github.com/example/project.git",
            "git@github.com:example/project",
            "ssh://git@github.com/example/project/",
        ]:
            self.assertEqual(prune.github_slug(url), ("example", "project"), url)

    def test_gc_and_register_flags(self):
        args = prune.parse_args([])
        self.assertFalse(args.gc or args.register)
        args = prune.parse_args(["--gc", "--register"])
        self.assertTrue(args.gc and args.register)

    def test_gql_query_escapes_names(self):
        q = prune.gql_query("o", "r", ['we"ird'])
        self.assertIn('headRefName:"we\\"ird"', q)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class SummaryLineTest(unittest.TestCase):
    def test_counts_what_was_deleted_and_what_was_not(self):
        line = prune.summary_line(done=True, trees=30, branches=5, removed=2, pruned=3, deleted=1, unset=0)
        self.assertEqual(
            line,
            "== removed 2 worktree(s), pruned 3 stale, deleted 1 branch(es); "
            "25 worktree(s) and 4 branch(es) don't apply",
        )

    def test_dry_run_says_would_and_mentions_unset_only_when_any(self):
        line = prune.summary_line(done=False, trees=4, branches=3, removed=0, pruned=0, deleted=1, unset=1)
        self.assertEqual(
            line,
            "== would remove 0 worktree(s), would prune 0 stale, would delete 1 branch(es), "
            "would unset upstream on 1 branch(es); 4 worktree(s) and 1 branch(es) don't apply",
        )


class InventoryTest(unittest.TestCase):
    """Runs real git against a throwaway bare repo with one worktree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        os.environ.update(env)
        self.repo = root / "r.git"
        git("init", "--bare", "-q", "-b", "main", str(self.repo), cwd=root)
        git("worktree", "add", "-q", "--orphan", "-b", "feature", str(root / "feature"), cwd=self.repo)
        self.tree = root / "feature"
        (self.tree / ".gitignore").write_text(".env*\n")
        git("add", ".gitignore", cwd=self.tree)
        git("commit", "-q", "-m", "init", cwd=self.tree)
        self.head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.tree, capture_output=True, text=True
        ).stdout.strip()

    def tearDown(self):
        self.tmp.cleanup()

    def inv(self, scan=True):
        wt = Worktree(self.tree, head=self.head, branch="feature")
        f = prune.inventory(wt, Git(self.repo), self.head, BranchConfig("main"))
        if scan:
            prune.scan_worktree(f)
        return f

    def test_inventory_alone_does_not_scan_the_working_tree(self):
        (self.tree / "notes.txt").write_text("x")
        (self.tree / ".env.local").write_text("SECRET=1")
        f = self.inv(scan=False)
        self.assertEqual((f.scanned, f.dirty, f.env_files), (False, 0, []))
        prune.scan_worktree(f)
        self.assertEqual((f.scanned, f.dirty, f.env_files), (True, 1, [".env.local"]))

    def test_scan_failure_is_an_error_not_a_clean_tree(self):
        f = self.inv(scan=False)
        (self.tree / ".git").unlink()  # a linked worktree's .git is a file; without it git finds no repo
        prune.scan_worktree(f)
        self.assertFalse(f.scanned)
        self.assertTrue(f.error)

    def test_clean_tree_without_upstream(self):
        f = self.inv()
        self.assertEqual((f.dirty, f.env_files, f.upstream, f.unpushed, f.not_in_default), (0, [], "none", None, 0))

    def test_untracked_and_ignored_env(self):
        (self.tree / "notes.txt").write_text("x")
        (self.tree / ".env.local").write_text("SECRET=1")
        f = self.inv()
        self.assertEqual((f.dirty, f.env_files), (1, [".env.local"]))

    def test_ignored_env_in_subdirectory_is_found_and_not_dirty(self):
        (self.tree / "app").mkdir()
        (self.tree / "app" / ".env.production").write_text("SECRET=1")
        f = self.inv()
        self.assertEqual((f.dirty, f.env_files), (0, ["app/.env.production"]))

    def retire(self, head=None):
        wt = Worktree(self.tree, head=head or self.head, branch="feature")
        return prune.retire(wt, self.repo, self.tree.parent / prune.TRASH)

    def worktree_paths(self):
        return [w.path for w in prune.parse_worktrees(Git(self.repo)("worktree", "list", "--porcelain"))]

    def test_retire_clean_tree_detaches_and_trashes_it(self):
        (self.tree / ".env.ignored").write_text("x")
        self.assertIsNone(self.retire())
        self.assertFalse(self.tree.exists())
        self.assertNotIn(self.tree.resolve(), [p.resolve() for p in self.worktree_paths()])
        self.assertFalse((self.repo / "worktrees" / "feature").exists())
        trashed = list((self.tree.parent / prune.TRASH).iterdir())
        self.assertEqual(len(trashed), 1)
        self.assertTrue((trashed[0] / ".gitignore").exists())
        self.assertIsNotNone(prune.purge(self.tree.parent / prune.TRASH))

    def test_retire_keeps_dirty_moved_and_locked_trees(self):
        (self.tree / "notes.txt").write_text("x")
        self.assertEqual(self.retire(), "has modified or untracked files")
        (self.tree / "notes.txt").unlink()
        self.assertEqual(self.retire(head="f" * 40), "HEAD moved since inventory")
        git("worktree", "lock", str(self.tree), cwd=self.repo)
        self.assertEqual(self.retire(), "worktree is locked")
        self.assertTrue(self.tree.is_dir())

    def commit(self, name, text="x"):
        (self.tree / name).write_text(text)
        git("add", name, cwd=self.tree)
        git("commit", "-q", "-m", name, cwd=self.tree)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.tree, capture_output=True, text=True).stdout.strip()

    def squash(self, tip):
        return subprocess.run(
            ["git", "commit-tree", f"{tip}^{{tree}}", "-p", self.head, "-m", "squash"],
            cwd=self.repo, capture_output=True, text=True,
        ).stdout.strip()

    def test_squash_merged_branch_adds_nothing_to_default(self):
        self.commit("a.txt")
        tip = self.commit("b.txt")
        squash = self.squash(tip)
        self.assertTrue(Git(self.repo).adds_nothing_to(squash, tip))
        extra = self.commit("c.txt")
        self.assertFalse(Git(self.repo).adds_nothing_to(squash, extra))

    def test_inventory_marks_squash_merged_branch_as_landed(self):
        tip = self.commit("a.txt")
        squash = self.squash(tip)
        wt = Worktree(self.tree, head=tip, branch="feature")
        self.assertTrue(prune.inventory(wt, Git(self.repo), squash, BranchConfig("main")).landed)
        self.assertFalse(prune.inventory(wt, Git(self.repo), tip, BranchConfig("main")).landed)

    def test_wipe_backs_up_changes_then_retires_the_dirty_tree(self):
        (self.tree / ".gitignore").write_text("changed\n")
        (self.tree / "notes.txt").write_text("keep me")
        wt = Worktree(self.tree, head=self.head, branch="feature")
        backup = prune.back_up(wt, self.tree.parent / prune.BACKUPS)
        self.assertIn("+changed", (backup / "changes.patch").read_text())
        with tarfile.open(backup / "untracked.tar") as tar:
            self.assertEqual(tar.extractfile("notes.txt").read(), b"keep me")
        self.assertIsNone(prune.retire(wt, self.repo, self.tree.parent / prune.TRASH, allow_dirty=True))
        self.assertFalse(self.tree.exists())

    def default_with(self, name, text):
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], input=text, cwd=self.repo, capture_output=True, text=True
        ).stdout.strip()
        tree = subprocess.run(
            ["git", "mktree"], input=f"100644 blob {blob}\t{name}\n", cwd=self.repo, capture_output=True, text=True
        ).stdout.strip()
        return subprocess.run(
            ["git", "commit-tree", tree, "-p", self.head, "-m", "default"], cwd=self.repo, capture_output=True, text=True
        ).stdout.strip()

    def test_edits_already_in_default_reverse_apply_to_its_tree(self):
        self.commit("a.txt", "one\n")
        (self.tree / "a.txt").write_text("two\n")
        self.assertTrue(prune.edits_already_in(Git(self.tree), self.default_with("a.txt", "two\n")))
        self.assertFalse(prune.edits_already_in(Git(self.tree), self.default_with("a.txt", "three\n")))

    def test_scan_marks_dirty_landed_only_without_untracked_files(self):
        self.commit("a.txt", "one\n")
        (self.tree / "a.txt").write_text("two\n")
        default = self.default_with("a.txt", "two\n")
        f = self.inv(scan=False)
        prune.scan_worktree(f, default)
        self.assertTrue(f.dirty_landed)
        (self.tree / "new.txt").write_text("x")
        f = self.inv(scan=False)
        prune.scan_worktree(f, default)
        self.assertFalse(f.dirty_landed)

    def test_purge_of_empty_trash_does_nothing(self):
        self.assertIsNone(prune.purge(self.tree.parent / prune.TRASH))

    def test_missing_directory_is_stale(self):
        wt = Worktree(self.tree.parent / "gone", head=self.head, branch="x")
        self.assertTrue(prune.inventory(wt, Git(self.repo), self.head, BranchConfig("main")).stale)


if __name__ == "__main__":
    unittest.main()
