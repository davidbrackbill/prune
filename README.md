# [Worktrunk](https://github.com/max-sixty/worktrunk) extensions

- `wt add NAME` creates or resumes a worktree beside the bare repo, applies `wt.prefix` to the branch name, and prints the path.
- `wt rm [NAME]` removes a worktree and its branch after safety checks. Defaults to the current worktree.
- `wt prune` removes finished or fully pushed worktrees and cleans up branches with deleted upstreams. Use `--dry-run` to preview and `--approve NAMES` to approve flagged removals.
