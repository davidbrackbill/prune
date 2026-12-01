# prune

Removes finished worktrees of a bare git repo whose worktrees sit beside it (`~/src/project/project.git` with
`~/src/project/<tree>`), then cleans up local branches whose upstream is gone.

```
prune [DIR] [--repo BARE] [-n|--dry-run] [--include-open-prs] [--stale-days N] [--approve NAMES] [--register] [--gc]
```

Run it from the directory holding the bare repo, or from any of its worktrees. It acts by default;
`--dry-run` prints the table and plan only. `--register` adds the bare repo to scheduled `git maintenance`, and `--gc` runs `git gc` on it, both after applying.

A worktree is removed when it is clean (no modified, untracked, or ignored `.env*` files) and either a
merged PR's head contains its HEAD, the default branch contains it, or nothing is unpushed to its upstream.
Clean, pushed trees with an open PR are kept unless `--include-open-prs` is passed, or the tree is stale (below). Everything else is kept,
with the reason printed. A gone-upstream branch is deleted only if its tip is in the default branch or in a
merged PR's head; otherwise only its upstream setting is cleared. Deleted tips are printed for
`git branch <name> <sha>`. It never uses `--force` and never touches remote branches.

Output is one line per deletion (worktrees removed, stale entries pruned, branches deleted, with the tip
SHA to restore from) and a closing summary line counting the worktrees and branches left alone. Kept
trees are not listed or explained. Warnings still print when a planned removal is refused or fails.

Checking a working tree for changes is the slow part on large repos, so it only happens for trees that
would otherwise be removed. A tree kept because of its commits (unpushed work, no upstream, and so on)
is not scanned at all, even if it is also dirty.

Two kinds of clean tree are removed only when approved, and are listed as `needs approval`: a branch whose
newest PR was closed unmerged (approving also deletes the local branch and prints its tip SHA), and a tree with
no commit in `--stale-days` days (default 60, 0 disables) that still holds commits no remote has. Approve with
`--approve name1,name2`, or answer the y/N prompt when run at a terminal. A clean, pushed tree past
`--stale-days` is removed without asking, open PR or not. Dirty trees are never removed.

Out of scope: the bare repo, the worktree named after the default branch, `~/.tool-a`, `~/.tool-b`,
and `/private/tmp/claude-*`.

## Install

```
uv tool install --editable ~/src/prune
```

## Develop

```
uv run python -m unittest discover tests
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
