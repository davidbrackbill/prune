#!/usr/bin/env python3
"""Prune finished worktrees of a bare git repo, and local branches whose upstream is gone.

Layout: a bare repo with its worktrees beside it, e.g. ~/src/project/project.git and ~/src/project/<tree>.
Acts by default; --dry-run prints the plan only. Never forces, never deletes remote branches,
and keeps anything holding work that exists nowhere else.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
TOOL_DIRS = (HOME / ".tool-a", HOME / ".tool-b")  # trees other tools own
SCRATCH_PREFIXES = ("/private/tmp/claude-", "/tmp/claude-")  # trees other Claude sessions own
GQL_CHUNK = 20  # branch names per GraphQL request; requests run in parallel
INVENTORY_WORKERS = 4
ENV_FILE = re.compile(r"(^|/)\.env")
REMOVABLE = ("merged", "default", "landed", "nochanges")
PROMPTED = ("closed", "old", "wipe", "beyond")  # removed only when approved: --approve NAME, or y at the terminal prompt
STALE_DAYS = 60
TRASH = ".prune-trash"
BACKUPS = ".prune-backups"


class PruneError(Exception):
    pass


# ---------------------------------------------------------------- git and gh plumbing


def run(*cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True)


@dataclass(frozen=True)
class Git:
    dir: Path

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run("git", "-C", str(self.dir), *args)

    def __call__(self, *args: str) -> str:
        r = self.run(*args)
        if r.returncode:
            raise PruneError(f"git {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout.rstrip("\n")

    def try_(self, *args: str) -> str | None:
        """Output on success, None on a nonzero exit. The exit code decides, never the text."""
        r = self.run(*args)
        return r.stdout.rstrip("\n") if r.returncode == 0 else None

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.run("merge-base", "--is-ancestor", a, b).returncode == 0

    def adds_nothing_to(self, base: str, head: str) -> bool:
        """Whether merging head into base would leave base's tree unchanged: head's content already landed."""
        merged = self.run("merge-tree", "--write-tree", base, head)
        return merged.returncode == 0 and merged.stdout.split()[:1] == [self("rev-parse", f"{base}^{{tree}}")]

    def count(self, rev_range: str) -> int:
        return int(self("rev-list", "--count", rev_range))


@dataclass(frozen=True)
class PR:
    number: int
    state: str  # OPEN, MERGED or CLOSED
    head_oid: str  # full SHA


def gql_query(owner: str, name: str, branches: list[str]) -> str:
    fields = " ".join(
        f"b{i}:pullRequests(headRefName:{json.dumps(b)},states:[OPEN,MERGED,CLOSED],first:20)"
        "{nodes{number state headRefOid isCrossRepository}}"
        for i, b in enumerate(branches)
    )
    return f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{fields}}}}}"


def lookup_prs(owner: str, name: str, branches: list[str]) -> dict[str, list[PR]]:
    """PRs by head branch name, in one GraphQL request. PRs from forks are ignored."""
    r = run("gh", "api", "graphql", "-f", f"query={gql_query(owner, name, branches)}")
    if r.returncode:
        raise PruneError(f"gh PR lookup failed: {r.stderr.strip()}")
    data = json.loads(r.stdout)["data"]["repository"]
    return {
        b: [PR(n["number"], n["state"], n["headRefOid"]) for n in data[f"b{i}"]["nodes"] if not n["isCrossRepository"]]
        for i, b in enumerate(branches)
    }


def lookup_commit_pr(owner: str, name: str, sha: str) -> int | None:
    """Number of a merged PR that contains the commit, per GitHub; None if there is none or the lookup fails."""
    r = run("gh", "api", f"repos/{owner}/{name}/commits/{sha}/pulls", "--jq", "[.[] | select(.merged_at != null) | .number] | first")
    out = r.stdout.strip()
    return int(out) if r.returncode == 0 and out.isdigit() else None


# ---------------------------------------------------------------- repo discovery and config


def find_repo(start: Path) -> Path:
    """The bare repo for START: the common dir of a worktree, or the one bare repo inside START."""
    common = Git(start).try_("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common:
        return Path(common)
    candidates = [*sorted(start.glob("*.git")), start / ".bare"]
    found = [c for c in candidates if c.is_dir() and Git(c).try_("rev-parse", "--is-bare-repository") == "true"]
    if len(found) != 1:
        listed = f": {' '.join(map(str, found))}" if found else ""
        raise PruneError(f"expected one bare repo in {start}, found {len(found)}{listed}; use --repo")
    return found[0]


def github_slug(url: str) -> tuple[str, str]:
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$", url)
    if not m:
        raise PruneError(f"cannot read a GitHub owner/repo from origin's url {url!r}")
    return m[1], m[2]


def default_branch(repo: Git) -> str:
    head = repo.try_("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if head:
        return head.removeprefix("origin/")
    m = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", repo.try_("ls-remote", "--symref", "origin", "HEAD") or "", re.M)
    return m[1] if m else "main"


@dataclass
class BranchConfig:
    default: str
    merge: dict[str, str] = field(default_factory=dict)
    remote: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, repo: Git, default: str) -> BranchConfig:
        cfg = cls(default)
        for line in (repo.try_("config", "--get-regexp", r"^branch\..*\.(merge|remote)$") or "").splitlines():
            key, _, value = line.partition(" ")
            branch, _, var = key.removeprefix("branch.").rpartition(".")
            (cfg.merge if var == "merge" else cfg.remote)[branch] = value
        return cfg

    def pr_name(self, branch: str) -> str:
        """Name to look PRs up by: the upstream branch on origin if set (and not the default), else the local name."""
        upstream = self.merge.get(branch, "").removeprefix("refs/heads/")
        if upstream and self.remote.get(branch) == "origin" and upstream != self.default:
            return upstream
        return branch


# ---------------------------------------------------------------- worktrees


@dataclass
class Worktree:
    path: Path
    head: str = ""
    branch: str | None = None
    bare: bool = False
    locked: bool = False
    prunable: bool = False


def parse_worktrees(porcelain: str) -> list[Worktree]:
    trees: list[Worktree] = []
    cur: Worktree | None = None
    for line in [*porcelain.splitlines(), ""]:
        if line.startswith("worktree "):
            cur = Worktree(Path(line.removeprefix("worktree ")))
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur.head = line.removeprefix("HEAD ")
        elif line.startswith("branch "):
            cur.branch = line.removeprefix("branch ").removeprefix("refs/heads/")
        elif line == "bare":
            cur.bare = True
        elif line.startswith("locked"):
            cur.locked = True
        elif line.startswith("prunable"):
            cur.prunable = True
        elif line == "":
            trees.append(cur)
            cur = None
    return trees


def scope_of(path: Path, repo: Path, default: str) -> str:
    """'in' for trees we manage; otherwise why not: 'bare', 'default', 'tool', 'scratch' or 'elsewhere'."""
    if path == repo:
        return "bare"
    if path == repo.parent / default:
        return "default"
    if any(path.is_relative_to(d) for d in TOOL_DIRS):
        return "tool"
    if str(path).startswith(SCRATCH_PREFIXES):
        return "scratch"
    if path.is_relative_to(repo.parent):
        return "in"
    return "elsewhere"


def parse_status(z: str) -> tuple[int, list[str]]:
    """(modified + untracked count, ignored paths) from `git status --porcelain -z --ignored`."""
    dirty, ignored = 0, []
    entries = iter(z.split("\0"))
    for entry in entries:
        if not entry:
            continue
        xy, path = entry[:2], entry[3:]
        if xy == "!!":
            ignored.append(path)
        else:
            dirty += 1
            if xy[0] in "RC":  # renames and copies carry the source path as an extra entry
                next(entries, None)
    return dirty, ignored


@dataclass
class Facts:
    wt: Worktree
    stale: bool = False
    error: str | None = None
    scanned: bool = False  # whether dirty and env_files were measured (see scan_worktree)
    dirty: int = 0
    env_files: list[str] = field(default_factory=list)
    upstream: str = "none"  # upstream ref name, "none", or "gone"
    unpushed: int | None = None  # commits not on the upstream; None without one
    not_in_default: int | None = None
    landed: bool = False  # commits ahead of the default branch whose content it already holds (squash merges)
    head_time: int | None = None  # HEAD commit time, epoch seconds
    pr_name: str | None = None
    head_pr: int | None = None  # a merged PR that contains HEAD, found by commit
    dirty_landed: bool = False  # tracked edits that origin/<default> already holds, and no untracked files


def scan_worktree(f: Facts, default_oid: str | None = None) -> None:
    """Measure dirty and env_files. This is the slow part: it walks the whole working tree.

    Two cheap calls instead of `status --ignored`, which costs several times as much on a large
    tree: --ignored defeats the untracked cache and fsmonitor shortcuts, while plain status uses them
    and `ls-files --directory` lists ignored paths without descending into ignored directories.
    """
    tree = Git(f.wt.path)
    st = tree.run("status", "--porcelain", "-z", "--untracked-files=normal")
    if st.returncode:
        f.error = f"git status failed: {(st.stderr.strip().splitlines() or [''])[0]}"
        return
    f.dirty, _ = parse_status(st.stdout)
    if f.dirty and default_oid and not any(e.startswith("??") for e in st.stdout.split("\0")):
        f.dirty_landed = edits_already_in(tree, default_oid)
    ig = tree.run("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    if ig.returncode:
        f.error = f"git ls-files failed: {(ig.stderr.strip().splitlines() or [''])[0]}"
        return
    f.env_files = [p for p in ig.stdout.split("\0") if p and ENV_FILE.search(p)]
    f.scanned = True


def edits_already_in(tree: Git, default_oid: str) -> bool:
    """Whether reverse-applying the tree's uncommitted diff to the default branch's tree succeeds: main holds the edits."""
    diff = tree.run("diff", "HEAD", "--binary")
    if diff.returncode or not diff.stdout:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        read = subprocess.run(["git", "-C", str(tree.dir), "read-tree", default_oid], env=env, capture_output=True)
        check = subprocess.run(
            ["git", "-C", str(tree.dir), "apply", "--cached", "-R", "--check"],
            input=diff.stdout, env=env, capture_output=True, text=True,
        )
    return read.returncode == 0 and check.returncode == 0


def inventory(wt: Worktree, repo: Git, default_oid: str, cfg: BranchConfig) -> Facts:
    """Commit-level facts only (cheap). The working tree is scanned later, and only if it could be removed."""
    f = Facts(wt)
    if wt.prunable or not wt.path.is_dir():
        f.stale = True
        return f
    tree = Git(wt.path)
    f.not_in_default = repo.count(f"{default_oid}..{wt.head}")
    f.landed = bool(f.not_in_default) and repo.adds_nothing_to(default_oid, wt.head)
    f.head_time = int(repo("log", "-1", "--format=%ct", wt.head))
    if wt.branch:
        up_oid = tree.try_("rev-parse", "--verify", "--quiet", "@{u}^{commit}")
        if up_oid is not None:
            f.upstream = tree("rev-parse", "--abbrev-ref", "@{u}")
            f.unpushed = repo.count(f"{up_oid}..{wt.head}")
        elif cfg.merge.get(wt.branch):
            f.upstream = "gone"
        f.pr_name = cfg.pr_name(wt.branch)
    return f


# ---------------------------------------------------------------- decisions (pure; see tests)


@dataclass(frozen=True)
class Verdict:
    action: str  # stale, merged, default, nochanges, closed, old or keep
    reason: str


def classify(
    f: Facts,
    prs: list[PR],
    *,
    is_ancestor: Callable[[str, str], bool],
    default_oid: str,
    default: str,
    cwd: Path,
    stale_days: int = 0,
    now: float = 0.0,
) -> Verdict:
    wt = f.wt
    if f.stale:
        return Verdict("stale", "directory missing or prunable")

    def keep(reason: str) -> Verdict:
        return Verdict("keep", reason)

    if wt.locked:
        return keep("worktree is locked")
    if cwd == wt.path or wt.path in cwd.parents:
        return keep("current directory is inside it")
    if f.error:
        return keep(f.error)
    merged = [p for p in prs if p.state == "MERGED"]
    verdict = None
    if wt.branch:
        pr = next((p for p in merged if is_ancestor(wt.head, p.head_oid)), None)
        if pr:
            verdict = Verdict("merged", f"PR #{pr.number} merged and HEAD is in its head")
    if verdict is None and f.head_pr:
        verdict = Verdict("merged", f"HEAD is in merged PR #{f.head_pr}")
    if verdict is None and is_ancestor(wt.head, default_oid):
        verdict = Verdict("default", f"HEAD is in origin/{default}")
    if verdict is None and f.landed:
        verdict = Verdict("landed", f"every change is already in origin/{default}")
    if verdict is None and f.unpushed == 0:
        verdict = Verdict("nochanges", f"nothing unpushed vs {f.upstream}")

    if f.dirty:
        dirty = keep(f"dirty: {f.dirty} modified/untracked path(s)")
        if f.env_files:
            return dirty
        if is_ancestor(wt.head, default_oid):
            return Verdict("wipe", f"nothing committed beyond origin/{default}; {f.dirty} uncommitted path(s) get backed up, then discarded")
        if f.dirty_landed and (verdict or (wt.branch and merged)):
            return Verdict("wipe", f"its {f.dirty} uncommitted path(s) are already in origin/{default}; they get backed up, then discarded")
        return dirty
    if f.env_files:
        return keep(f"holds ignored local config: {' '.join(f.env_files)}")

    age = int((now - f.head_time) // 86400) if f.head_time is not None else 0
    old = bool(stale_days) and age >= stale_days
    if verdict:
        return verdict

    n = f.not_in_default
    if not wt.branch:
        why = f"detached HEAD with {n} commit(s) not in origin/{default}"
    elif merged:
        why = f"HEAD has commits beyond the merged PR head ({n} not in origin/{default})"
    elif f.upstream == "none":
        why = f"no upstream; {n} commit(s) not in origin/{default}"
    elif f.upstream == "gone":
        why = f"upstream gone; {n} commit(s) not in origin/{default}"
    else:
        why = f"{f.unpushed} commit(s) not pushed to {f.upstream}"
    if old:
        return Verdict("old", f"no commits in {age} days; {why}")
    if merged and wt.branch:
        return Verdict("beyond", why)
    latest = max(prs, key=lambda p: p.number, default=None)
    if wt.branch and not merged and latest and latest.state == "CLOSED":
        return Verdict("closed", f"PR #{latest.number} closed unmerged; {why}")
    return keep(why)


def branch_action(
    tip: str,
    prs: list[PR],
    *,
    is_ancestor: Callable[[str, str], bool],
    default_oid: str,
    default: str,
    not_in_default: Callable[[], int],
) -> tuple[str, str]:
    """('delete' | 'unset', reason) for a local branch whose upstream is gone."""
    if is_ancestor(tip, default_oid):
        return "delete", f"tip is in origin/{default}"
    pr = next((p for p in prs if p.state == "MERGED" and is_ancestor(tip, p.head_oid)), None)
    if pr:
        return "delete", f"tip is in merged PR #{pr.number}"
    return "unset", f"{not_in_default()} commit(s) not in origin/{default}"


# ---------------------------------------------------------------- removal


def back_up(wt: Worktree, backups: Path) -> Path:
    """Save a tree's uncommitted diff and untracked files under BACKUPS; the directory written."""
    dest = backups / f"{wt.path.name}-{time.time_ns()}"
    dest.mkdir(parents=True)
    tree = Git(wt.path)
    (dest / "changes.patch").write_text(tree.run("diff", "HEAD", "--binary").stdout)
    untracked = [p for p in tree("ls-files", "-z", "--others", "--exclude-standard").split("\0") if p]
    if untracked:
        with tarfile.open(dest / "untracked.tar", "w") as tar:
            for rel in untracked:
                tar.add(wt.path / rel, arcname=rel, recursive=False)
    return dest


def retire(wt: Worktree, repo: Path, trash: Path, allow_dirty: bool = False) -> str | None:
    """Detach a worktree and rename it into TRASH. None on success, else why it was kept.

    A tree with uncommitted files is refused unless allow_dirty (its changes must be backed up first)."""
    tree = Git(wt.path)
    admin = tree.try_("rev-parse", "--absolute-git-dir")
    if not admin or Path(admin).resolve().parent != (repo / "worktrees").resolve():
        return f"not a linked worktree of {repo}"
    admin_dir = Path(admin).resolve()
    if (admin_dir / "locked").exists():
        return "worktree is locked"
    if tree.try_("rev-parse", "HEAD") != wt.head:
        return "HEAD moved since inventory"
    st = tree.run("status", "--porcelain", "-z", "--untracked-files=normal", "--ignore-submodules=none")
    if st.returncode or (st.stdout and not allow_dirty):
        return "has modified or untracked files"
    tree.run("fsmonitor--daemon", "stop")
    trash.mkdir(exist_ok=True)
    dest = trash / f"{wt.path.name}-{time.time_ns()}"
    os.rename(wt.path, dest)
    shutil.rmtree(admin_dir)
    return None


def purge(trash: Path) -> int | None:
    """Delete everything in TRASH in a detached background process; its pid, or None if empty."""
    if not trash.is_dir() or not any(trash.iterdir()):
        return None
    p = subprocess.Popen(
        ["rm", "-rf", str(trash)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return p.pid


# ---------------------------------------------------------------- output


# ---------------------------------------------------------------- main flow


def summary_line(*, done: bool, trees: int, branches: int, removed: int, pruned: int, deleted: int, unset: int) -> str:
    """One line: what was (or would be) deleted, and how many in-scope worktrees and gone-upstream branches were not."""
    v = (
        ("removed", "pruned", "deleted", "unset upstream on")
        if done
        else ("would remove", "would prune", "would delete", "would unset upstream on")
    )
    parts = [f"{v[0]} {removed} worktree(s)", f"{v[1]} {pruned} stale", f"{v[2]} {deleted} branch(es)"]
    if unset:
        parts.append(f"{v[3]} {unset} branch(es)")
    rest = f"{trees - removed - pruned} worktree(s) and {branches - deleted - unset} branch(es) don't apply"
    return f"== {', '.join(parts)}; {rest}"


def print_waiting(waiting: list[tuple[Facts, Verdict]]) -> None:
    for f, v in waiting:
        print(f"  needs approval  {f.wt.path}  ({v.action}: {v.reason})")
    if waiting:
        names = ",".join(f.wt.path.name for f, _ in waiting)
        print(f"  approve with: prune --approve {names}")


def prune(args: argparse.Namespace) -> int:
    start = Path(args.repo) if args.repo else find_repo(Path(args.dir or os.getcwd()))
    if Git(start).try_("rev-parse", "--is-bare-repository") != "true":
        raise PruneError(f"{start} is not a bare git repo")
    repo_path = Path(Git(start)("rev-parse", "--absolute-git-dir"))
    repo = Git(repo_path)
    parent = repo_path.parent
    owner, name = github_slug(repo.try_("config", "remote.origin.url") or "")
    default = default_branch(repo)
    cfg = BranchConfig.load(repo, default)
    cwd = Path(os.environ.get("PWD") or os.getcwd())

    local = repo("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines()
    pr_names = sorted({cfg.pr_name(b) for b in local})

    with ThreadPoolExecutor(max_workers=max(8, os.cpu_count() or 8)) as pool:
        # PR lookups for every local branch run while we fetch and inventory.
        pr_jobs = [
            pool.submit(lookup_prs, owner, name, pr_names[i : i + GQL_CHUNK])
            for i in range(0, len(pr_names), GQL_CHUNK)
        ]

        fetch = repo.run("fetch", "--prune", "--quiet", "origin")
        if fetch.returncode:
            raise PruneError(f"fetch failed: {fetch.stderr.strip()}")
        default_oid = repo.try_("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default}^{{commit}}")
        if not default_oid:
            raise PruneError(f"origin/{default} not found")

        worktrees = parse_worktrees(repo("worktree", "list", "--porcelain"))
        scope = {wt.path: scope_of(wt.path, repo_path, default) for wt in worktrees}
        in_scope = [wt for wt in worktrees if scope[wt.path] == "in"]
        with ThreadPoolExecutor(max_workers=INVENTORY_WORKERS) as scan:
            facts = list(scan.map(lambda wt: inventory(wt, repo, default_oid, cfg), in_scope))

        prs: dict[str, list[PR]] = {}
        for job in pr_jobs:
            prs.update(job.result())

        ahead = [f for f in facts if f.not_in_default]
        for f, number in zip(ahead, pool.map(lambda f: lookup_commit_pr(owner, name, f.wt.head), ahead), strict=True):
            f.head_pr = number

    gone = []
    refs = repo("for-each-ref", "--format=%(refname:lstrip=2)%09%(objectname)%09%(upstream:track)", "refs/heads")
    for line in refs.splitlines():
        branch, sha, track = line.split("\t")
        if track == "[gone]":
            gone.append((branch, sha))

    # Merged PR heads the local repo lacks (e.g. force-pushed away): fetch them by PR ref, in one call.
    used = {f.pr_name for f in facts if f.pr_name} | {cfg.pr_name(b) for b, _ in gone}
    need = [
        f"refs/pull/{p.number}/head"
        for n in used
        for p in prs.get(n, [])
        if p.state == "MERGED" and repo.run("cat-file", "-e", f"{p.head_oid}^{{commit}}").returncode
    ]
    if need and repo.run("fetch", "--quiet", "origin", *need).returncode:
        print("warning: could not fetch some PR heads; those PRs will not count as merged", file=sys.stderr)

    def prs_for(n: str | None) -> list[PR]:
        return prs.get(n, []) if n else []

    def verdict_of(f: Facts) -> Verdict:
        return classify(
            f,
            prs_for(f.pr_name),
            is_ancestor=repo.is_ancestor,
            default_oid=default_oid,
            default=default,
            cwd=cwd,
            stale_days=args.stale_days,
            now=time.time(),
        )

    # Classify on commit facts alone (an unscanned tree counts as clean). A tree kept for its commits,
    # a lock or the cwd stays kept whatever its working tree holds, so only trees that look removable
    # get the slow scan, and are then classified again with the result.
    verdicts = [verdict_of(f) for f in facts]
    candidates = [i for i, v in enumerate(verdicts) if v.action in REMOVABLE + PROMPTED]
    with ThreadPoolExecutor(max_workers=INVENTORY_WORKERS) as scan:
        list(scan.map(lambda f: scan_worktree(f, default_oid), [facts[i] for i in candidates]))
    for i in candidates:
        verdicts[i] = verdict_of(facts[i])

    oos_prunable = sum(1 for wt in worktrees if scope[wt.path] not in ("in", "bare") and wt.prunable)

    # Prompted trees (closed PR, inactive) leave only when approved: by --approve, or y at a terminal prompt.
    asked = [(f, v) for f, v in zip(facts, verdicts, strict=True) if v.action in PROMPTED]
    approved_names = {n for a in args.approve for n in a.split(",") if n}
    approved = [(f, v) for f, v in asked if f.wt.path.name in approved_names]
    if not args.dry_run and sys.stdin.isatty():
        for f, v in asked:
            if (f, v) not in approved and input(f"remove {f.wt.path.name} ({v.reason})? [y/N] ").strip().lower() == "y":
                approved.append((f, v))
    waiting = [(f, v) for f, v in asked if (f, v) not in approved]

    # A branch counts as checked out unless its worktree is planned for removal.
    leaving = {f.wt.path for f, v in zip(facts, verdicts, strict=True) if v.action in REMOVABLE}
    leaving |= {f.wt.path for f, _ in approved}
    checked_out = {wt.branch: wt.path for wt in worktrees if wt.branch and wt.path not in leaving}

    branch_plans = []  # (branch, tip, action, why) for gone-upstream branches that are not checked out
    for branch, sha in gone:
        if branch in checked_out:
            continue
        action, why = branch_action(
            sha,
            prs_for(cfg.pr_name(branch)),
            is_ancestor=repo.is_ancestor,
            default_oid=default_oid,
            default=default,
            not_in_default=lambda sha=sha: repo.count(f"{default_oid}..{sha}"),
        )
        branch_plans.append((branch, sha, action, why))

    labels = {"merged": "merged", "default": f"in origin/{default}", "landed": "landed", "nochanges": "no changes"}
    pairs = list(zip(facts, verdicts, strict=True))
    removals = [(f, v) for f, v in pairs if v.action in REMOVABLE] + approved
    stale = [(f, v) for f, v in pairs if v.action == "stale"]
    prune_stale = bool(stale) and not oos_prunable  # `git worktree prune` is repo-wide
    deletions = [(b, sha, why) for b, sha, a, why in branch_plans if a == "delete"]
    unsets = [b for b, _, a, _ in branch_plans if a == "unset"]
    skipped_prune = (
        f"  NOTE: {oos_prunable} out-of-scope worktree(s) are prunable; skipped 'git worktree prune' (repo-wide)"
        if stale and oos_prunable
        else None
    )

    if args.dry_run:
        for f, v in removals:
            print(f"  would remove  {f.wt.path}  ({labels.get(v.action, v.action)}: {v.reason})")
        for f, v in stale if prune_stale else []:
            print(f"  would prune   {f.wt.path}  ({v.reason})")
        for b, sha, why in deletions:
            print(f"  would delete  {b} {sha[:10]}  ({why})")
        if skipped_prune:
            print(skipped_prune)
        print_waiting(waiting)
        print(
            summary_line(
                done=False,
                trees=len(in_scope),
                branches=len(gone),
                removed=len(removals),
                pruned=len(stale) if prune_stale else 0,
                deleted=len(deletions),
                unset=len(unsets),
            )
        )
        if args.register:
            print(f"dry run: would register {repo_path} for git maintenance")
        if args.gc:
            print(f"dry run: would run git gc in {repo_path}")
        print("dry run: nothing changed. Run without --dry-run to act.")
        return 0

    # ---- apply
    trash = parent / TRASH
    removed = 0
    for f, v in removals:
        wiping = v.action == "wipe"
        backup = back_up(f.wt, parent / BACKUPS) if wiping else None
        refused = retire(f.wt, repo_path, trash, allow_dirty=wiping)
        if refused is None:
            removed += 1
            print(f"  removed  {f.wt.path}" + (f" (uncommitted changes saved in {backup})" if backup else ""))
            if v.action == "closed" and f.wt.branch:
                r = repo.run("branch", "-D", f.wt.branch)
                if r.returncode == 0:
                    print(f"  deleted  {f.wt.branch} (tip {f.wt.head}; restore: git branch {f.wt.branch} {f.wt.head})")
                else:
                    print(f"  failed to delete {f.wt.branch}: {r.stderr.strip()}")
        else:
            print(f"  kept     {f.wt.path}: {refused}")
    purge(trash)
    if prune_stale:
        r = repo.run("worktree", "prune")
        if r.returncode:
            print(f"  git worktree prune failed: {r.stderr.strip()}", file=sys.stderr)
    elif skipped_prune:
        print(skipped_prune)

    after = parse_worktrees(repo("worktree", "list", "--porcelain"))
    present = {wt.path for wt in after}
    pruned = 0
    for f, _ in stale:
        if f.wt.path not in present:
            pruned += 1
            print(f"  pruned   {f.wt.path}")

    checked_out_now = {wt.branch for wt in after if wt.branch}
    deleted = unset = 0
    for branch, sha, action, _ in branch_plans:
        if branch in checked_out_now:
            continue
        if action == "delete":
            r = repo.run("branch", "-D", branch)
            if r.returncode == 0:
                deleted += 1
                print(f"  deleted  {branch} (tip {sha}; restore: git branch {branch} {sha})")
            else:
                print(f"  failed to delete {branch}: {r.stderr.strip()}")
        elif repo.run("branch", "--unset-upstream", branch).returncode == 0:
            unset += 1
    print_waiting(waiting)
    print(
        summary_line(
            done=True,
            trees=len(in_scope),
            branches=len(gone),
            removed=removed,
            pruned=pruned,
            deleted=deleted,
            unset=unset,
        )
    )

    if args.register:
        print(f"\n== register {repo_path} for git maintenance")
        r = repo.run("maintenance", "register")
        if r.returncode:
            print(f"  git maintenance register failed: {r.stderr.strip()}", file=sys.stderr)
            return r.returncode
        print("  registered; scheduled maintenance (git maintenance start) now covers it")

    if args.gc:
        print(f"\n== gc {repo_path}")
        sys.stdout.flush()
        t = time.monotonic()
        r = subprocess.run(["git", "-C", str(repo_path), "gc"])
        if r.returncode:
            print(f"  git gc failed (exit {r.returncode})", file=sys.stderr)
            return r.returncode
        print(f"  done in {time.monotonic() - t:.0f}s")
    return 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="prune",
        description="Remove finished worktrees of a bare git repo and clean up local branches whose upstream is gone.",
    )
    p.add_argument("dir", nargs="?", help="a worktree, or the directory holding the bare repo (default: cwd)")
    p.add_argument("--repo", help="the bare repo, instead of finding it from DIR")
    p.add_argument("-n", "--dry-run", action="store_true", help="print the plan; change nothing")
    p.add_argument("--include-open-prs", action="store_true", help=argparse.SUPPRESS)  # old flag; open-PR trees go by default
    p.add_argument(
        "--stale-days",
        type=int,
        default=STALE_DAYS,
        metavar="N",
        help=f"trees with no commit in N days are removable (default {STALE_DAYS}; 0 disables). Clean, pushed ones go "
        "without asking; the rest need approval",
    )
    p.add_argument(
        "--approve",
        action="append",
        default=[],
        metavar="NAMES",
        help="comma-separated tree names to remove from the needs-approval list (closed-PR, stale and uncommitted-only trees); "
        "at a terminal you are asked instead",
    )
    p.add_argument("--register", action="store_true", help="register the bare repo for scheduled git maintenance")
    p.add_argument("--gc", action="store_true", help="run git gc on the bare repo after applying")
    p.add_argument("--apply", action="store_true", help=argparse.SUPPRESS)  # old flag; acting is the default now
    args = p.parse_args(argv)
    if args.dir and not Path(args.dir).is_dir():
        p.error(f"not a directory: {args.dir}")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        return prune(parse_args(argv))
    except PruneError as e:
        print(f"prune: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
