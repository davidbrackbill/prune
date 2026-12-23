use anyhow::{Context, Result, bail, ensure};
use clap::Parser;
use rayon::prelude::*;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    env, fs,
    io::{self, IsTerminal, Write},
    os::unix::process::CommandExt,
    path::{Path, PathBuf},
    process::Command,
    time::SystemTime,
};
use xshell::{Shell, cmd};

#[derive(Parser)]
enum Action {
    /// Create or resume a sibling worktree
    Add { name: String },
    /// Remove a safe worktree and its branch (defaults to current)
    Rm { name: Option<String> },
    /// Clean finished worktrees and integrated branches
    Prune(Options),
}
#[derive(Parser, Default)]
struct Options {
    dir: Option<PathBuf>,
    #[arg(long)]
    repo: Option<PathBuf>,
    #[arg(short = 'n', long)]
    dry_run: bool,
    #[arg(long, default_value = "60")]
    stale_days: u64,
    #[arg(long, value_delimiter = ',')]
    approve: Vec<String>,
    #[arg(long)]
    register: bool,
    #[arg(long)]
    gc: bool,
    #[arg(long, hide = true)]
    apply: bool,
    #[arg(long, hide = true)]
    include_open_prs: bool,
}

fn worktrunk_bin() -> Result<PathBuf> {
    let bin = env::var_os("WORKTRUNK_BIN")
        .map(PathBuf::from)
        .or_else(|| {
            ["/opt/homebrew", "/usr/local", "/home/linuxbrew/.linuxbrew"]
                .map(|p| Path::new(p).join("opt/worktrunk/bin/wt"))
                .into_iter()
                .find(|p| p.is_file())
        })
        .unwrap_or_else(|| "worktrunk".into());
    ensure!(bin.canonicalize().ok() != Some(env::current_exe()?), "WORKTRUNK_BIN points to this wrapper");
    Ok(bin)
}

fn main() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let first = args.first().and_then(|s| s.to_str());
    if !matches!(first, Some("add" | "rm" | "prune")) {
        let mut wt = Command::new(worktrunk_bin()?);
        wt.args(&args);
        if args.len() > 1 || !matches!(first, None | Some("--help" | "-h")) {
            return Err(wt.exec()).context("install Worktrunk or set WORKTRUNK_BIN");
        }
        let help = wt.stderr(std::process::Stdio::inherit()).output()?;
        let text = String::from_utf8(help.stdout)?;
        let local = "Commands:\n  add     Create or resume a sibling worktree\n  rm      Remove a safe worktree and its branch\n  prune   Clean finished worktrees and integrated branches";
        print!("{}", text.replacen("Commands:", local, 1));
        io::stdout().flush()?;
        std::process::exit(help.status.code().unwrap_or(1));
    }
    let action = Action::parse();
    let cwd = env::current_dir()?;
    let defaults = Options::default();
    let opt = match &action {
        Action::Prune(o) => o,
        _ => &defaults,
    };
    let sh = Shell::new()?;
    sh.change_dir(opt.repo.as_ref().or(opt.dir.as_ref()).unwrap_or(&cwd));
    let repo =
        if let Ok(common) = cmd!(sh, "git rev-parse --path-format=absolute --git-common-dir").ignore_stderr().read() {
            PathBuf::from(common)
        } else {
            let found: Vec<_> = sh
                .read_dir(".")?
                .into_iter()
                .filter(|p| p.to_string_lossy().ends_with(".git") || p.ends_with(".bare"))
                .filter(|p| cmd!(sh, "git -C {p} rev-parse --is-bare-repository").read().is_ok_and(|v| v == "true"))
                .collect();
            ensure!(found.len() == 1, "expected a Git checkout or one bare repo, found {}; use --repo", found.len());
            found[0].clone()
        }
        .canonicalize()?;
    sh.change_dir(&repo);
    // Git lists the primary checkout first, or the bare directory for bare repositories.
    let entries = cmd!(sh, "git worktree list --porcelain -z").read()?;
    let primary = Path::new(
        entries.split('\0').next().and_then(|s| s.strip_prefix("worktree ")).context("missing primary checkout")?,
    );
    sh.change_dir(primary);
    let root = primary.parent().context("no parent")?;
    cmd!(sh, "git fetch --prune --quiet origin").read()?;
    let default = match cmd!(sh, "git symbolic-ref --quiet --short refs/remotes/origin/HEAD").read() {
        Ok(s) => s.trim_start_matches("origin/").to_owned(),
        Err(_) => cmd!(sh, "git ls-remote --symref origin HEAD")
            .read()?
            .lines()
            .find_map(|s| s.strip_prefix("ref: refs/heads/")?.strip_suffix("\tHEAD"))
            .unwrap_or("main")
            .to_owned(),
    };
    let base = cmd!(sh, "git rev-parse --verify refs/remotes/origin/{default}").read()?;
    let prefix = cmd!(sh, "git config wt.prefix").read().unwrap_or_default();
    if let Action::Add { name } = action {
        ensure!(Path::new(&name).is_relative(), "expected a relative name");
        let path = root.join(&name);
        let branch = format!("{prefix}{name}");
        ensure!(!path.exists() || path.read_dir()?.next().is_none(), "path already in use");
        cmd!(sh, "git check-ref-format --branch {branch}").read()?;
        let wt = worktrunk_bin()?;
        let mut switch = cmd!(sh, "{wt} switch --no-hooks --no-cd");
        if branch.rsplit('/').next() == Some(&name) {
            switch = switch.args(["--config-set", r#"worktree-path="{{ repo_path }}/../{{ branch | basename }}""#]);
        } else {
            // Preserve nested names and prefixes such as "dev-" that aren't directories.
            switch = switch.arg("--path").arg(&path);
        }
        let refs = cmd!(sh, "git for-each-ref refs/heads/{branch} refs/remotes/origin/{branch}").read()?;
        if refs.is_empty() {
            switch = switch.args(["--create", "--base", &format!("origin/{default}")]);
        }
        switch.arg(branch).read()?;
        ensure!(path.join(".git").is_file(), "branch already checked out elsewhere");
        println!("{}", path.display());
        return Ok(());
    }
    let single = matches!(action, Action::Rm { .. });
    let home = PathBuf::from(env::var_os("HOME").context("HOME missing")?);
    // Single removal only needs one tree's status, so skip repository-wide diffs.
    let mut trees = inventory(&sh, (!single).then_some((&default, &base)))?;
    trees.retain(|t| {
        t.path.starts_with(root)
            && t.path != primary
            && t.path != root.join(&default)
            // Leave worktrees managed by tools in hidden home directories alone.
            && !t.path.strip_prefix(&home).is_ok_and(|p| p.as_os_str().as_encoded_bytes().starts_with(b"."))
            && !["/tmp/claude-", "/private/tmp/claude-"].iter().any(|p| t.path.to_string_lossy().starts_with(p))
    });
    if let Action::Rm { name } = &action {
        let index = match name {
            Some(n) => trees
                .iter()
                .position(|t| t.path == root.join(n))
                .or_else(|| trees.iter().position(|t| t.branch == *n || t.branch == format!("{prefix}{n}"))),
            None => trees.iter().position(|t| cwd.starts_with(&t.path)),
        }
        .context("no removable worktree")?;
        trees = vec![trees.swap_remove(index)];
    } else {
        trees.retain(|t| !cwd.starts_with(&t.path) && !t.locked);
    }
    clean(&sh, &trees, &default, &base, opt, single)
}

struct Tree {
    path: PathBuf,
    branch: String,
    head: String,
    locked: bool,
    pushed: Option<bool>,
    integration: Option<String>,
}

fn inventory(sh: &Shell, target: Option<(&str, &str)>) -> Result<Vec<Tree>> {
    let wt = worktrunk_bin()?;
    let mode = if target.is_some() { "--branches" } else { "--minimal" };
    let list = cmd!(sh, "{wt} list {mode} --format=json --config-set list.full=false --config-set list.json-schema=2");
    let data: Value = serde_json::from_str(&list.read()?)?;
    let items = data["items"].as_array().context("expected Worktrunk list schema 2")?;
    // Worktrunk compares against a local branch. Never trust a stale or unpublished base.
    let aligned = target.is_some_and(|(default, base)| {
        data["repo"]["default_branch"] == default
            && items.iter().any(|i| i["branch"] == default && i["head"]["sha"] == base && i["remote"].is_null())
    });
    items
        .iter()
        .filter(|i| !i["worktree"].is_null())
        .map(|i| {
            let tree = &i["worktree"];
            let reason = i["default_branch"]["integration"]["reason"].as_str();
            Ok(Tree {
                path: tree["path"].as_str().context("missing path")?.into(),
                branch: i["branch"].as_str().unwrap_or_default().into(),
                head: i["head"]["sha"].as_str().context("missing HEAD")?.into(),
                locked: !tree["locked"].is_null(),
                pushed: i["upstream"]["ahead"].as_u64().map(|n| n == 0),
                integration: reason.filter(|_| aligned).map(str::to_owned),
            })
        })
        .collect()
}

#[derive(Default)]
struct Branch {
    tip: String,
    remote: String,
    gone: bool,
    standalone: bool,
    prs: Vec<Value>,
}
fn contains(sh: &Shell, tip: &str, base: &str) -> bool {
    cmd!(sh, "git merge-base --is-ancestor {tip} {base}").ignore_stderr().read().is_ok()
}
fn squash_integrated(sh: &Shell, head: &str, base: &str) -> Result<bool> {
    let merge = cmd!(sh, "git merge-tree --write-tree {base} {head}").ignore_status().output()?;
    match merge.status.code() {
        Some(0) => Ok(String::from_utf8(merge.stdout)?.trim() == cmd!(sh, "git log -1 --format=%T {base}").read()?),
        // Later edits to the same files can conflict with a squash. Require the exact
        // snapshot on the default branch since divergence. A clean merge that would
        // reintroduce reverted changes never takes this path.
        Some(1) => {
            let tree = cmd!(sh, "git log -1 --format=%T {head}").read()?;
            let history = cmd!(sh, "git log --first-parent --format=%T {head}..{base}").read()?;
            Ok(history.lines().any(|oid| oid == tree))
        }
        _ => Ok(false),
    }
}

fn merged(sh: &Shell, tip: &str, prs: &[Value]) -> bool {
    prs.iter().any(|p| p["state"] == "MERGED" && p["headRefOid"].as_str().is_some_and(|oid| contains(sh, tip, oid)))
}

fn github(sh: &Shell, branches: &mut HashMap<String, Branch>) -> Result<String> {
    let url = cmd!(sh, "git config remote.origin.url").read()?;
    let Some((_, remote)) = url.split_once("github.com") else { return Ok(String::new()) };
    let slug = remote.trim_matches(['/', ':']).trim_end_matches(".git");
    let (owner, name) = slug.split_once('/').context("invalid GitHub origin")?;
    let mut missing = vec![];
    for batch in branches.values_mut().filter(|b| !b.standalone || b.gone).collect::<Vec<_>>().chunks_mut(20) {
        let mut query = format!("query={{repository(owner:{},name:{}){{", json!(owner), json!(name));
        for (i, b) in batch.iter().enumerate() {
            query +=
                &format!("b{i}:pullRequests(headRefName:{},states:[OPEN,MERGED,CLOSED],first:20)", json!(b.remote));
            query += "{nodes{number state headRefOid isCrossRepository}}";
        }
        query += "}}";
        let data: Value = serde_json::from_str(&cmd!(sh, "gh api graphql -f {query}").read()?)?;
        for (i, b) in batch.iter_mut().enumerate() {
            for p in data["data"]["repository"][format!("b{i}")]["nodes"].as_array().context("missing PR data")? {
                if p["isCrossRepository"] != false {
                    continue;
                }
                if p["state"] == "MERGED" {
                    let oid = p["headRefOid"].as_str().context("missing head")?;
                    if cmd!(sh, "git cat-file -e {oid}").ignore_stderr().read().is_err() {
                        missing.push(format!("refs/pull/{}/head", p["number"]));
                    }
                }
                b.prs.push(p.clone());
            }
        }
    }
    if !missing.is_empty() && cmd!(sh, "git fetch -q origin {missing...}").read().is_err() {
        eprintln!("warning: missing PR heads");
    }
    Ok(slug.into())
}

fn status(sh: &Shell) -> Result<String> {
    let ignored = cmd!(sh, "git ls-files -z --others --ignored --exclude-standard --directory").read()?;
    ensure!(!ignored.split(['\0', '/']).any(|s| s.starts_with(".env")), "ignored .env");
    Ok(cmd!(sh, "git status --porcelain -z --untracked-files=normal --ignore-submodules=none").read()?)
}
fn patch(sh: &Shell) -> Result<Vec<u8>> {
    Ok(cmd!(sh, "git diff HEAD --binary --no-ext-diff").output()?.stdout)
}
fn landed(sh: &Shell, base: &str) -> Result<bool> {
    let dir = tempfile::tempdir()?;
    let index = dir.path().join("index");
    cmd!(sh, "git read-tree {base}").env("GIT_INDEX_FILE", &index).read()?;
    Ok(cmd!(sh, "git apply --cached -R --check")
        .ignore_stderr()
        .env("GIT_INDEX_FILE", index)
        .stdin(patch(sh)?)
        .read()
        .is_ok())
}

fn commit_merged(sh: &Shell, slug: &str, head: &str) -> Result<bool> {
    let filter = "[.[] | select(.merged_at != null) | .number] | first";
    let out = cmd!(sh, "gh api repos/{slug}/commits/{head}/pulls --jq {filter}").ignore_status().output()?;
    if !out.status.success() {
        // GitHub cannot look up a commit that has only existed locally.
        let error = String::from_utf8_lossy(&out.stderr);
        if error.trim() != format!("gh: No commit found for SHA: {head} (HTTP 422)") {
            eprintln!("warning: GitHub lookup for {head} failed: {}", error.trim());
        }
        return Ok(false);
    }
    Ok(String::from_utf8_lossy(&out.stdout).trim().parse::<u64>().is_ok())
}

fn decide(t: &Tree, base: &str, prs: &[Value], slug: &str, days: u64) -> Result<Option<&'static str>> {
    let sh = Shell::new()?;
    let head = &t.head;
    ensure!(!t.locked, "locked");
    if !t.path.try_exists()? {
        return Ok(Some("stale"));
    }
    sh.change_dir(&t.path);
    let pushed = t.pushed.unwrap_or_else(|| contains(&sh, head, "@{u}"));
    let (integrated, merged_tree) = match t.integration.as_deref() {
        Some("same_commit" | "ancestor") => (true, false),
        Some("trees_match" | "no_added_changes" | "merge_adds_nothing") => (false, true),
        // A matching historical patch can have been reverted since. Check the current tree.
        _ => {
            let integrated = contains(&sh, head, base);
            let landed = !integrated && !pushed && squash_integrated(&sh, head, base)?;
            (integrated, landed)
        }
    };
    let beyond = prs.iter().any(|p| p["state"] == "MERGED");
    let action = if integrated {
        "default"
    } else if pushed {
        "pushed"
    } else if merged_tree {
        "landed"
    } else if merged(&sh, head, prs) || (!slug.is_empty() && commit_merged(&sh, slug, head)?) {
        "merged"
    } else if days > 0
        && SystemTime::UNIX_EPOCH
            .elapsed()?
            .as_secs()
            .saturating_sub(cmd!(sh, "git log -1 --format=%ct {head}").read()?.parse()?)
            / 86400
            >= days
    {
        "old"
    } else if beyond {
        "beyond"
    } else if prs.iter().max_by_key(|p| p["number"].as_u64()).is_some_and(|p| p["state"] == "CLOSED") {
        "closed"
    } else {
        return Ok(None);
    };
    let dirty = status(&sh)?;
    if dirty.is_empty() {
        return Ok(Some(action));
    }
    ensure!(
        integrated
            || (!dirty.split('\0').any(|s| s.starts_with("??"))
                && (beyond || matches!(action, "merged" | "landed" | "pushed"))
                && landed(&sh, base)?),
        "dirty"
    );
    Ok(Some("wipe"))
}

fn remove(sh: &Shell, t: &Tree, action: &str) -> Result<()> {
    let path = &t.path;
    let wt = worktrunk_bin()?;
    let mut remove = cmd!(sh, "{wt} remove --foreground --no-delete-branch --no-hooks");
    let tree = Shell::new()?;
    tree.change_dir(path);
    if action != "stale" {
        ensure!(cmd!(tree, "git rev-parse HEAD").read()? == t.head, "HEAD moved");
        let admin = PathBuf::from(cmd!(tree, "git rev-parse --absolute-git-dir").read()?).canonicalize()?;
        let common = cmd!(sh, "git rev-parse --path-format=absolute --git-common-dir").read()?;
        ensure!(
            admin.parent() == Some(&Path::new(&common).join("worktrees")) && !admin.join("locked").exists(),
            "invalid or locked worktree"
        );
        ensure!(
            cmd!(tree, "git symbolic-ref --quiet --short HEAD").read().unwrap_or_default() == t.branch,
            "branch changed"
        );
        let dirty = status(&tree)?;
        if action == "wipe" {
            let backups = sh.current_dir().parent().unwrap().join(".prune-backups");
            fs::create_dir_all(&backups)?;
            let dir = tempfile::Builder::new()
                .prefix(&format!("{}-", path.file_name().unwrap().to_string_lossy()))
                .tempdir_in(backups)?
                .keep();
            fs::write(dir.join("changes.patch"), patch(&tree)?)?;
            let files = cmd!(tree, "git ls-files -z --others --exclude-standard").output()?.stdout;
            if !files.is_empty() {
                let tar = dir.join("untracked.tar");
                cmd!(tree, "tar -cf {tar} --null -T -").stdin(files).read()?;
            }
            println!("backup {}", dir.display());
            ensure!(status(&tree)? == dirty && cmd!(tree, "git rev-parse HEAD").read()? == t.head, "worktree changed");
            remove = remove.arg("--force");
        } else {
            ensure!(dirty.is_empty(), "dirty");
        }
    } else {
        ensure!(!path.try_exists()?, "path reappeared");
    }
    remove.arg(path).read()?;
    Ok(())
}

fn clean(sh: &Shell, trees: &[Tree], default: &str, base: &str, opt: &Options, single: bool) -> Result<()> {
    let mut branches = HashMap::new();
    let format = "--format=%(refname:lstrip=2)%09%(objectname)%09%(upstream)%09%(upstream:track)%09%(if)%(worktreepath)%(then)checked%(end)";
    for line in cmd!(sh, "git for-each-ref {format} refs/heads").env("LC_ALL", "C").read()?.lines() {
        let fields: Vec<_> = line.split('\t').collect();
        let [name, tip, up, track, checkout] = fields[..] else { bail!("invalid branch") };
        // Only consider branches that were already standalone at the start of this run.
        let standalone = checkout.is_empty();
        if !trees.iter().any(|t| t.branch == name) && (single || !standalone || name == default) {
            continue;
        }
        let remote = up.strip_prefix("refs/remotes/origin/").filter(|s| *s != default).unwrap_or(name);
        branches.insert(
            name.to_owned(),
            Branch { remote: remote.into(), tip: tip.into(), gone: track == "[gone]", standalone, prs: vec![] },
        );
    }
    // A single removal often needs no network checks beyond the fetch.
    let local = if single { decide(&trees[0], base, &[], "", 0)? } else { None };
    let plans = if let Some(action) = local {
        vec![Ok(Some(action))]
    } else {
        let slug = github(sh, &mut branches)?;
        trees
            .par_iter()
            .map(|t| decide(t, base, branches.get(&t.branch).map_or(&[], |b| b.prs.as_slice()), &slug, opt.stale_days))
            .collect()
    };
    let mut leaving = vec![];
    let mut delete = HashMap::new();
    let prefix = if opt.dry_run { "would " } else { "" };
    for (t, plan) in trees.iter().zip(plans) {
        let action = match plan {
            Ok(Some(a)) => a,
            Ok(None) if single => bail!("unpushed or no upstream"),
            Ok(None) => continue,
            Err(e) if single => return Err(e),
            Err(e) => {
                if !matches!(e.to_string().as_str(), "dirty" | "ignored .env") {
                    eprintln!("kept {}: {e}", t.path.display());
                }
                continue;
            }
        };
        let path = t.path.display();
        let name = t.path.file_name().unwrap().to_string_lossy();
        if matches!(action, "closed" | "old" | "beyond" | "wipe") {
            ensure!(!single, "kept {path}: {action} requires approval");
            if !opt.approve.iter().any(|n| n == &name) {
                let mut input = String::new();
                if !opt.dry_run && io::stdin().is_terminal() {
                    print!("remove {path} ({action})? [y/N] ");
                    io::stdout().flush()?;
                    io::stdin().read_line(&mut input)?;
                }
                if !input.trim().eq_ignore_ascii_case("y") {
                    println!("needs approval  {path} ({action})  wt prune --approve {name}");
                    continue;
                }
            }
        }
        if !opt.dry_run {
            remove(sh, t, action)?;
        }
        println!("{}  {path} ({action})", if opt.dry_run { "would remove" } else { "removed" });
        leaving.push(&t.path);
        if (single || action == "closed") && !t.branch.is_empty() && t.branch != default {
            delete.insert(&t.branch, &t.head);
        }
    }
    let after = if delete.is_empty() && (single || branches.values().all(|b| !b.gone && !b.standalone)) {
        vec![]
    } else {
        inventory(sh, None)?
    };
    let mut changed = 0;
    for (name, b) in &branches {
        if name == default || after.iter().any(|t| t.branch == *name && !(opt.dry_run && leaving.contains(&&t.path))) {
            continue;
        }
        let explicit = delete.get(name);
        if explicit.is_none() && (single || (!b.gone && !b.standalone)) {
            continue;
        }
        let sha = explicit.copied().unwrap_or(&b.tip);
        ensure!(cmd!(sh, "git rev-parse refs/heads/{name}").read()? == *sha, "branch moved: {name}");
        if explicit.is_some()
            || contains(sh, sha, base)
            || merged(sh, sha, &b.prs)
            || (b.standalone && squash_integrated(sh, sha, base)?)
        {
            if !opt.dry_run {
                cmd!(sh, "git branch -D -- {name}").read()?;
            }
            println!("{prefix}delete  {name} (tip {sha}; restore: git branch {name} {sha})");
        } else if !b.gone {
            continue;
        } else {
            if !opt.dry_run {
                cmd!(sh, "git branch --unset-upstream -- {name}").read()?;
            }
            println!("{prefix}unset upstream  {name}");
        }
        changed += 1;
    }
    println!("{} worktrees selected, {} kept, {changed} branch actions", leaving.len(), trees.len() - leaving.len());
    for (enabled, command) in [(opt.register, "maintenance register"), (opt.gc, "gc")] {
        if enabled {
            println!("{prefix}run git {command}");
            if !opt.dry_run {
                sh.cmd("git").args(command.split_whitespace()).run()?;
            }
        }
    }
    Ok(())
}
