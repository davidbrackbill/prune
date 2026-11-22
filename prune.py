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
import time
from collections import Counter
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
REMOVABLE = ("merged", "default", "nochanges")
TRASH = ".prune-trash"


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
    pr_name: str | None = None


def scan_worktree(f: Facts) -> None:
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
    ig = tree.run("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    if ig.returncode:
        f.error = f"git ls-files failed: {(ig.stderr.strip().splitlines() or [''])[0]}"
        return
    f.env_files = [p for p in ig.stdout.split("\0") if p and ENV_FILE.search(p)]
    f.scanned = True


def inventory(wt: Worktree, repo: Git, default_oid: str, cfg: BranchConfig) -> Facts:
    """Commit-level facts only (cheap). The working tree is scanned later, and only if it could be removed."""
    f = Facts(wt)
    if wt.prunable or not wt.path.is_dir():
        f.stale = True
        return f
    tree = Git(wt.path)
    f.not_in_default = repo.count(f"{default_oid}..{wt.head}")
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
    action: str  # stale, merged, default, nochanges or keep
    reason: str


def classify(
    f: Facts,
    prs: list[PR],
    *,
    is_ancestor: Callable[[str, str], bool],
    default_oid: str,
    default: str,
    include_open_prs: bool,
    cwd: Path,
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
    if f.dirty:
        return keep(f"dirty: {f.dirty} modified/untracked path(s)")
    if f.env_files:
        return keep(f"holds ignored local config: {' '.join(f.env_files)}")

    merged = [p for p in prs if p.state == "MERGED"]
    verdict = None
    if wt.branch:
        pr = next((p for p in merged if is_ancestor(wt.head, p.head_oid)), None)
        if pr:
            verdict = Verdict("merged", f"PR #{pr.number} merged and HEAD is in its head")
    if verdict is None and is_ancestor(wt.head, default_oid):
        verdict = Verdict("default", f"HEAD is in origin/{default}")
    if verdict is None and f.unpushed == 0:
        verdict = Verdict("nochanges", f"nothing unpushed vs {f.upstream}")

    if verdict:
        open_prs = [p for p in prs if p.state == "OPEN"]
        if open_prs and not include_open_prs:
            nums = " ".join(f"#{p.number}" for p in open_prs)
            return keep(f"open PR {nums}, clean and pushed (pass --include-open-prs to remove)")
        return verdict

    n = f.not_in_default
    if not wt.branch:
        return keep(f"detached HEAD with {n} commit(s) not in origin/{default}")
    if merged:
        return keep(f"HEAD has commits beyond the merged PR head ({n} not in origin/{default})")
    if f.upstream == "none":
        return keep(f"no upstream; {n} commit(s) not in origin/{default}")
    if f.upstream == "gone":
        return keep(f"upstream gone; {n} commit(s) not in origin/{default}")
    return keep(f"{f.unpushed} commit(s) not pushed to {f.upstream}")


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


def retire(wt: Worktree, repo: Path, trash: Path) -> str | None:
    """Detach a clean worktree and rename it into TRASH. None on success, else why it was kept."""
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
    if st.returncode or st.stdout:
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


def print_table(rows: list[list[str]]) -> None:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    for r in rows:
        print("  ".join([*(c.ljust(w) for c, w in zip(r, widths, strict=False)), r[-1]]))


def pr_desc(prs: list[PR]) -> str:
    return ",".join(f"{p.state.lower()}#{p.number}" for p in prs) or "-"


# ---------------------------------------------------------------- main flow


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

        print(f"== fetch origin ({owner}/{name})")
        fetch = repo.run("fetch", "--prune", "--quiet", "origin")
        if fetch.returncode:
            raise PruneError(f"fetch failed: {fetch.stderr.strip()}")
        default_oid = repo.try_("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default}^{{commit}}")
        if not default_oid:
            raise PruneError(f"origin/{default} not found")
        print(f"== repo {repo_path}, default branch origin/{default}")

        worktrees = parse_worktrees(repo("worktree", "list", "--porcelain"))
        scope = {wt.path: scope_of(wt.path, repo_path, default) for wt in worktrees}
        in_scope = [wt for wt in worktrees if scope[wt.path] == "in"]
        with ThreadPoolExecutor(max_workers=INVENTORY_WORKERS) as scan:
            facts = list(scan.map(lambda wt: inventory(wt, repo, default_oid, cfg), in_scope))

        prs: dict[str, list[PR]] = {}
        for job in pr_jobs:
            prs.update(job.result())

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
    if need:
        print(f"== fetching {len(need)} merged PR head(s) missing locally")
        if repo.run("fetch", "--quiet", "origin", *need).returncode:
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
            include_open_prs=args.include_open_prs,
            cwd=cwd,
        )

    # Classify on commit facts alone (an unscanned tree counts as clean). A tree kept for its commits,
    # a lock or the cwd stays kept whatever its working tree holds, so only trees that look removable
    # get the slow scan, and are then classified again with the result.
    verdicts = [verdict_of(f) for f in facts]
    candidates = [i for i, v in enumerate(verdicts) if v.action in REMOVABLE]
    with ThreadPoolExecutor(max_workers=INVENTORY_WORKERS) as scan:
        list(scan.map(scan_worktree, [facts[i] for i in candidates]))
    for i in candidates:
        verdicts[i] = verdict_of(facts[i])

    # ---- table
    print(f"\n== worktrees in scope ({len(in_scope)})")
    rows = [["WORKTREE", "BRANCH", "HEAD", "DIRTY", "ENV", "UPSTREAM", "UNPUSHED", "NOT-IN-MAIN", "PRS", "CLASS"]]
    for f, v in zip(facts, verdicts, strict=True):
        rows.append(
            [
                str(f.wt.path.relative_to(parent)),
                f.wt.branch or "(detached)",
                f.wt.head[:10],
                str(f.dirty) if f.scanned else "-",
                "yes" if f.env_files else "-",
                f.upstream,
                "-" if f.unpushed is None else str(f.unpushed),
                "-" if f.not_in_default is None else str(f.not_in_default),
                pr_desc(prs_for(f.pr_name)),
                v.action if v.action != "default" else "main",
            ]
        )
    print_table(rows)
    oos = Counter(s for s in scope.values() if s != "in")
    print(
        f"out of scope, untouched: bare repo, {oos['default']} {default} worktree, {oos['tool']} tool-managed "
        f"(~/.tool-a), {oos['scratch']} /private/tmp/claude-*, {oos['elsewhere']} elsewhere"
    )

    # ---- plan
    labels = {"merged": "merged", "default": f"in origin/{default}", "nochanges": "no changes"}
    print("\n== plan")
    for f, v in zip(facts, verdicts, strict=True):
        if v.action == "stale":
            print(f"  prune   {f.wt.path}  ({v.reason})")
        elif v.action in REMOVABLE:
            print(f"  remove  {f.wt.path}  ({labels[v.action]}: {v.reason})")
    for f, v in zip(facts, verdicts, strict=True):
        if v.action == "keep":
            print(f"  keep    {f.wt.path}  ({v.reason})")
    oos_prunable = sum(1 for wt in worktrees if scope[wt.path] not in ("in", "bare") and wt.prunable)
    if oos_prunable:
        print(
            f"  NOTE: {oos_prunable} out-of-scope worktree(s) are prunable; "
            "skipping 'git worktree prune' since it is repo-wide"
        )

    # A branch counts as checked out unless its worktree is planned for removal.
    leaving = {f.wt.path for f, v in zip(facts, verdicts, strict=True) if v.action != "keep"}
    checked_out: dict[str, Path] = {}
    leaving_branch: dict[str, Path] = {}
    for wt in worktrees:
        if wt.branch:
            (leaving_branch if wt.path in leaving else checked_out)[wt.branch] = wt.path

    print(f"\n== branches with a gone upstream ({len(gone)})")
    plans = []
    for branch, sha in gone:
        action, why = branch_action(
            sha,
            prs_for(cfg.pr_name(branch)),
            is_ancestor=repo.is_ancestor,
            default_oid=default_oid,
            default=default,
            not_in_default=lambda sha=sha: repo.count(f"{default_oid}..{sha}"),
        )
        plans.append((branch, sha, action))
        if branch in checked_out:
            print(f"  skip    {branch}  (checked out in {checked_out[branch]}; would {action}: {why})")
            continue
        print(f"  {'delete' if action == 'delete' else 'unset-upstream'}  {branch} {sha[:10]}  ({why})")
        if action == "unset":
            for commit in repo("log", "--oneline", "--no-decorate", "-n", "5", f"{default_oid}..{sha}").splitlines():
                print(f"            {commit}")
        if branch in leaving_branch:
            print(f"            (after removing {leaving_branch[branch]})")

    n = Counter(v.action for v in verdicts)
    acts = Counter("skip" if b in checked_out else a for b, _, a in plans)
    print(
        f"\n== summary: stale {n['stale']}, merged {n['merged']}, in origin/{default} {n['default']}, "
        f"no changes {n['nochanges']}, keep {n['keep']}; gone-upstream branches: delete {acts['delete']}, "
        f"unset-upstream {acts['unset']}, skip (checked out) {acts['skip']}"
    )
    if args.dry_run:
        if args.register:
            print(f"dry run: would register {repo_path} for git maintenance")
        if args.gc:
            print(f"dry run: would run git gc in {repo_path}")
        print("dry run: nothing changed. Run without --dry-run to act.")
        return 0

    # ---- apply
    print("\n== apply")
    trash = parent / TRASH
    for f, v in zip(facts, verdicts, strict=True):
        if v.action in REMOVABLE:
            refused = retire(f.wt, repo_path, trash)
            if refused is None:
                print(f"  removed {f.wt.path}")
            else:
                print(f"  kept {f.wt.path}: {refused}")
    pid = purge(trash)
    if pid:
        print(f"  deleting files in {trash} in the background (pid {pid})")
    if oos_prunable:
        print("  skipped git worktree prune (out-of-scope prunable entries exist)")
    else:
        r = repo.run("worktree", "prune", "--verbose")
        sys.stdout.write(r.stdout + r.stderr)

    now = {wt.branch: wt.path for wt in parse_worktrees(repo("worktree", "list", "--porcelain")) if wt.branch}
    for branch, sha, action in plans:
        if branch in now:
            print(f"  skipped {branch} (checked out in {now[branch]})")
        elif action == "delete":
            r = repo.run("branch", "-D", branch)
            if r.returncode == 0:
                print(f"  deleted {branch} (tip {sha}; restore: git branch {branch} {sha})")
            else:
                print(f"  failed to delete {branch}: {r.stderr.strip()}")
        elif repo.run("branch", "--unset-upstream", branch).returncode == 0:
            print(f"  unset upstream of {branch} (tip {sha} kept)")

    print()
    for line in repo("worktree", "list").splitlines():
        if line.startswith(f"{parent}/") and not line.startswith(f"{repo_path} "):
            print(line)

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
    p.add_argument("--include-open-prs", action="store_true", help="also remove clean, pushed trees with an open PR")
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
