use anyhow::Result;
use std::{env, fs, os::unix::fs::PermissionsExt, path::PathBuf};
use xshell::{Shell, cmd};

fn sandbox(test: impl FnOnce(&Shell, &str) -> Result<()>) -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let root = tmp.path().canonicalize()?;
    let sh = Shell::new()?;
    sh.change_dir(&root);
    sh.set_var("HOME", &root);
    sh.set_var("XDG_CONFIG_HOME", &root);
    sh.set_var("GIT_CONFIG_NOSYSTEM", "1");
    sh.set_var("GIT_CONFIG_GLOBAL", "/dev/null");
    sh.set_var("GIT_ALLOW_PROTOCOL", "file");
    sh.set_var("PATH", format!("{}:{}", root.display(), env::var("PATH")?));
    sh.set_var("PWD", &root);
    for key in ["AUTHOR", "COMMITTER"] {
        sh.set_var(format!("GIT_{key}_NAME"), "Tester");
        sh.set_var(format!("GIT_{key}_EMAIL"), "test@example.org");
    }
    sh.write_file(
        "gh",
        r#"#!/bin/sh
if [ "$2" = graphql ]; then
  printf '{"data":{"repository":{'
  for i in $(seq 0 19); do
    [ "$i" = 0 ] || printf ','
    printf '"b%s":{"nodes":[%s]}' "$i" "$PRS"
  done
  echo '}}}'
else
  echo "$MERGED"
fi
"#,
    )?;
    fs::set_permissions(root.join("gh"), fs::Permissions::from_mode(0o755))?;
    cmd!(sh, "git init -q -b main seed").read()?;
    sh.write_file("seed/file", "base\n")?;
    sh.write_file("seed/.gitignore", ".env*\n")?;
    cmd!(sh, "git -C seed add .").read()?;
    cmd!(sh, "git -C seed commit -qm initial").read()?;
    cmd!(sh, "git clone -q --bare seed repo.git").read()?;
    cmd!(sh, "git -C repo.git config remote.origin.fetch +refs/heads/*:refs/remotes/origin/*").read()?;
    cmd!(sh, "git -C repo.git config wt.prefix dev/").read()?;
    let rewrite = format!("url.{}.insteadOf", root.join("seed").display());
    cmd!(sh, "git -C repo.git config {rewrite} https://github.com/test/seed").read()?;
    cmd!(sh, "git -C repo.git config remote.origin.url https://github.com/test/seed").read()?;
    let wt = env::var("TEST_WT").unwrap_or_else(|_| env!("CARGO_BIN_EXE_wt").into());
    test(&sh, &wt)
}

#[test]
fn add_resume_and_track() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "git -C seed commit --allow-empty -qm latest").read()?;
        let path = cmd!(sh, "{wt} add x").read()?;
        assert_eq!(PathBuf::from(path), sh.current_dir().join("x"));
        assert_eq!(cmd!(sh, "git -C x log -1 --format=%s").read()?, "latest");
        assert_eq!(cmd!(sh, "git -C x branch --show-current").read()?, "dev/x");
        let up = "@{u}";
        assert!(cmd!(sh, "git -C x rev-parse {up}").read().is_err());
        cmd!(sh, "git -C repo.git worktree remove ../x").read()?;
        cmd!(sh, "{wt} add x").read()?;
        cmd!(sh, "git -C seed branch dev/y").read()?;
        cmd!(sh, "{wt} add y").read()?;
        assert_eq!(cmd!(sh, "git -C y rev-parse --abbrev-ref {up}").read()?, "origin/dev/y");
        sh.change_dir("x");
        sh.set_var("PWD", sh.current_dir());
        cmd!(sh, "{wt} rm").read()?;
        assert!(!sh.current_dir().exists());
        Ok(())
    })
}

fn commit(sh: &Shell, dir: &str) -> Result<()> {
    sh.write_file(format!("{dir}/file"), "edit\n")?;
    cmd!(sh, "git -C {dir} commit -qam edit").read()?;
    Ok(())
}

#[test]
fn safety_and_pushed_open() -> Result<()> {
    sandbox(|sh, wt| {
        for name in ["dirty", "env", "locked", "pushed", "local", "clean", "missing"] {
            cmd!(sh, "{wt} add {name}").read()?;
        }
        sh.write_file("dirty/notes", "save")?;
        sh.write_file("env/.env.local", "secret")?;
        cmd!(sh, "git -C repo.git worktree lock ../locked").read()?;
        sh.remove_path("missing")?;
        commit(sh, "local")?;
        commit(sh, "pushed")?;
        cmd!(sh, "git -C pushed push -qu origin HEAD").read()?;
        sh.set_var("PRS", r#"{"number":1,"state":"OPEN","headRefOid":"abc","isCrossRepository":false}"#);
        for name in ["dirty", "env", "locked", "local"] {
            assert!(cmd!(sh, "{wt} rm {name}").read().is_err());
        }
        cmd!(sh, "{wt} prune -n").read()?;
        assert!(sh.path_exists("clean"));
        cmd!(sh, "{wt} prune").read()?;
        for name in ["dirty", "env", "locked", "local"] {
            assert!(sh.path_exists(name), "{name}");
        }
        for name in ["pushed", "clean"] {
            assert!(!sh.path_exists(name), "{name}");
        }
        for branch in ["dev/pushed", "dev/clean", "dev/missing"] {
            cmd!(sh, "git -C repo.git show-ref --verify refs/heads/{branch}").read()?;
        }
        assert!(!cmd!(sh, "git -C repo.git worktree list").read()?.contains("missing"));
        Ok(())
    })
}

#[test]
fn stale_and_backups() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add old").read()?;
        sh.set_var("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z");
        commit(sh, "old")?;
        cmd!(sh, "{wt} add dirty").read()?;
        sh.write_file("dirty/file", "changed\n")?;
        sh.write_file("dirty/notes", "save")?;
        cmd!(sh, "{wt} prune --stale-days 0 --approve old").read()?;
        assert!(sh.path_exists("old"));
        assert!(sh.path_exists("dirty"));
        cmd!(sh, "{wt} prune --approve old,dirty").read()?;
        assert!(!sh.path_exists("old") && !sh.path_exists("dirty"));
        assert_eq!(cmd!(sh, "git -C repo.git show refs/wt-backup/dev/dirty:file").read()?, "changed");
        assert_eq!(cmd!(sh, "git -C repo.git show refs/wt-backup/dev/dirty:notes").read()?, "save");
        let backup = &sh.read_dir(".prune-backups")?[0];
        assert!(sh.read_file(backup.join("changes.patch"))?.contains("+changed"));
        let tar = backup.join("untracked.tar");
        assert_eq!(cmd!(sh, "tar -xOf {tar} notes").read()?, "save");
        Ok(())
    })
}

#[test]
fn squash_and_current_tree() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add squash").read()?;
        cmd!(sh, "{wt} add current").read()?;
        commit(sh, "squash")?;
        sh.write_file("seed/file", "edit\n")?;
        cmd!(sh, "git -C seed commit -qam squash").read()?;
        sh.change_dir("current");
        sh.set_var("PWD", sh.current_dir());
        cmd!(sh, "{wt} prune").read()?;
        assert!(!sh.path_exists("../squash"));
        assert!(sh.path_exists("file"));
        Ok(())
    })
}

#[test]
fn gone_upstreams() -> Result<()> {
    sandbox(|sh, wt| {
        for n in ["safe", "keep"] {
            cmd!(sh, "{wt} add {n}").read()?;
            if n == "keep" {
                commit(sh, n)?;
            }
            cmd!(sh, "git -C {n} push -qu origin HEAD").read()?;
            cmd!(sh, "git -C repo.git worktree remove ../{n}").read()?;
            cmd!(sh, "git -C seed branch -D dev/{n}").read()?;
        }
        cmd!(sh, "{wt} prune").read()?;
        assert_eq!(cmd!(sh, "git -C repo.git branch --list dev/*").read()?.trim(), "dev/keep");
        assert!(cmd!(sh, "git -C repo.git config branch.dev/keep.remote").read().is_err());
        Ok(())
    })
}

#[test]
fn closed_requires_approval() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add closed").read()?;
        commit(sh, "closed")?;
        sh.set_var("PRS", r#"{"number":2,"state":"CLOSED","headRefOid":"abc","isCrossRepository":false}"#);
        cmd!(sh, "{wt} prune").read()?;
        assert!(sh.path_exists("closed"));
        cmd!(sh, "{wt} prune --approve closed").read()?;
        assert!(!sh.path_exists("closed"));
        assert!(cmd!(sh, "git -C repo.git branch --list dev/closed").read()?.is_empty());
        Ok(())
    })
}

#[test]
fn merged_and_beyond() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add merged").read()?;
        commit(sh, "merged")?;
        let oid = cmd!(sh, "git -C merged rev-parse HEAD").read()?;
        cmd!(sh, "git -C repo.git branch dev/beyond {oid}").read()?;
        cmd!(sh, "{wt} add beyond").read()?;
        cmd!(sh, "git -C beyond commit --allow-empty -qm more").read()?;
        sh.set_var(
            "PRS",
            serde_json::json!({"number":4,"state":"MERGED","headRefOid":oid,"isCrossRepository":false}).to_string(),
        );
        cmd!(sh, "{wt} prune").read()?;
        assert!(!sh.path_exists("merged"));
        assert!(sh.path_exists("beyond"));
        cmd!(sh, "{wt} prune --approve beyond").read()?;
        assert!(!sh.path_exists("beyond"));
        Ok(())
    })
}

#[test]
fn commit_pr_and_fork() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add x").read()?;
        commit(sh, "x")?;
        let oid = cmd!(sh, "git -C x rev-parse HEAD").read()?;
        sh.set_var(
            "PRS",
            serde_json::json!({"number":4,"state":"MERGED","headRefOid":oid,"isCrossRepository":true}).to_string(),
        );
        cmd!(sh, "{wt} prune").read()?;
        assert!(sh.path_exists("x"));
        sh.set_var("MERGED", "5");
        cmd!(sh, "{wt} prune").read()?;
        assert!(!sh.path_exists("x"));
        Ok(())
    })
}

#[test]
fn passthrough() -> Result<()> {
    sandbox(|sh, wt| {
        sh.set_var("WORKTRUNK_BIN", "/bin/echo");
        assert_eq!(cmd!(sh, "{wt} step prune --dry-run").read()?, "step prune --dry-run");
        assert_eq!(cmd!(sh, "{wt} -C repo list").read()?, "-C repo list");
        Ok(())
    })
}

#[test]
fn github_and_backup_failure_leave_files_intact() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add dirty").read()?;
        sh.write_file("dirty/notes", "original")?;
        sh.write_file(".prune-backups", "blocked")?;
        assert!(cmd!(sh, "{wt} prune --approve dirty").output().is_err());
        assert_eq!(sh.read_file("dirty/notes")?, "original");
        cmd!(sh, "{wt} add clean").read()?;
        sh.write_file("gh", "#!/bin/sh\nexit 1\n")?;
        assert!(cmd!(sh, "{wt} prune").output().is_err());
        assert!(sh.path_exists("clean/file"));
        Ok(())
    })
}

#[test]
fn reverse_apply_and_untracked_guard() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add patch").read()?;
        commit(sh, "patch")?;
        let oid = cmd!(sh, "git -C patch rev-parse HEAD").read()?;
        sh.set_var(
            "PRS",
            serde_json::json!({"number":8,"state":"MERGED","headRefOid":oid,"isCrossRepository":false}).to_string(),
        );
        sh.write_file("patch/file", "base\n")?;
        sh.write_file("patch/untracked", "stay")?;
        cmd!(sh, "{wt} prune --approve patch").read()?;
        assert!(sh.path_exists("patch/untracked"));
        sh.remove_path("patch/untracked")?;
        cmd!(sh, "{wt} prune --approve patch").read()?;
        assert!(!sh.path_exists("patch"));
        Ok(())
    })
}

#[test]
fn default_and_maintenance_preview() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "git -C repo.git worktree add ../main main").read()?;
        cmd!(sh, "{wt} add secondary").read()?;
        let plan = cmd!(sh, "{wt} prune --repo repo.git -n --register --gc").read()?;
        assert!(plan.contains("secondary") && plan.contains("register") && plan.contains("gc"));
        cmd!(sh, "{wt} prune").read()?;
        assert!(sh.path_exists("main/file"));
        assert!(!sh.path_exists("secondary"));
        Ok(())
    })
}

#[test]
fn local_commands_in_help() -> Result<()> {
    sandbox(|sh, wt| {
        for args in [vec![], vec!["-h"], vec!["--help"]] {
            let text = sh.cmd(wt).args(args).read()?;
            let list = text.split_once("Commands:\n").unwrap().1.split_once("\nOptions:").unwrap().0;
            for name in ["add", "rm", "prune", "switch", "list"] {
                assert!(list.lines().any(|l| l.split_whitespace().next() == Some(name)), "{text}");
            }
        }
        Ok(())
    })
}

#[test]
fn local_commit_422_is_quiet_but_other_errors_are_visible() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add local").read()?;
        commit(sh, "local")?;
        let head = cmd!(sh, "git -C local rev-parse HEAD").read()?;
        let script = sh.read_file("gh")?.replace("echo \"$MERGED\"", "echo \"$FAILURE\" >&2; exit 1");
        sh.write_file("gh", script)?;
        for (error, quiet) in [
            (format!("gh: No commit found for SHA: {head} (HTTP 422)"), true),
            ("gh: Validation failed (HTTP 422)".into(), false),
            ("gh: authentication failed (HTTP 401)".into(), false),
        ] {
            let out = cmd!(sh, "{wt} prune").env("FAILURE", &error).output()?;
            let stderr = String::from_utf8(out.stderr)?;
            assert_eq!(stderr.is_empty(), quiet, "{stderr}");
            if !quiet {
                assert!(stderr.contains(&error));
            }
            assert!(sh.path_exists("local/file"));
            assert!(String::from_utf8(out.stdout)?.contains("1 kept"));
        }
        Ok(())
    })
}

#[test]
fn unpublished_local_main_does_not_prove_integration() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add local").read()?;
        commit(sh, "local")?;
        cmd!(sh, "git -C repo.git update-ref refs/heads/main refs/heads/dev/local").read()?;
        cmd!(sh, "{wt} prune").read()?;
        assert!(sh.path_exists("local/file"));
        Ok(())
    })
}

#[test]
fn matching_default_detects_squash_and_retains_branch() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add squashed").read()?;
        commit(sh, "squashed")?;
        sh.write_file("seed/file", "edit\n")?;
        cmd!(sh, "git -C seed commit -qam squashed").read()?;
        cmd!(sh, "git -C repo.git fetch origin").read()?;
        cmd!(sh, "git -C repo.git update-ref refs/heads/main refs/remotes/origin/main").read()?;
        let plan = cmd!(sh, "{wt} prune -n").read()?;
        assert!(plan.contains("(landed)"), "{plan}");
        cmd!(sh, "{wt} prune").read()?;
        assert!(!sh.path_exists("squashed"));
        cmd!(sh, "git -C repo.git show-ref --verify refs/heads/dev/squashed").read()?;
        Ok(())
    })
}

#[test]
fn add_from_worktree_preserves_nested_name_and_remote_tip() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add first").read()?;
        cmd!(sh, "git -C seed switch -qc dev/topic/nested").read()?;
        commit(sh, "seed")?;
        let remote = cmd!(sh, "git -C seed rev-parse HEAD").read()?;
        cmd!(sh, "git -C seed switch -q main").read()?;
        let expected = sh.current_dir().join("topic/nested");
        sh.change_dir("first");
        let path = cmd!(sh, "{wt} add topic/nested").read()?;
        assert_eq!(PathBuf::from(path), expected);
        assert_eq!(cmd!(sh, "git -C {expected} rev-parse HEAD").read()?, remote);
        let up = "@{u}";
        assert_eq!(cmd!(sh, "git -C {expected} rev-parse --abbrev-ref {up}").read()?, "origin/dev/topic/nested");
        Ok(())
    })
}

#[test]
fn single_remove_pushed_branch_preserves_remote() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "git -C repo.git config wt.prefix dev-").read()?;
        cmd!(sh, "{wt} add pushed").read()?;
        commit(sh, "pushed")?;
        cmd!(sh, "git -C pushed push -qu origin HEAD").read()?;
        cmd!(sh, "{wt} rm pushed").read()?;
        assert!(!sh.path_exists("pushed"));
        assert!(cmd!(sh, "git -C repo.git branch --list dev-pushed").read()?.is_empty());
        cmd!(sh, "git -C seed show-ref --verify refs/heads/dev-pushed").read()?;
        Ok(())
    })
}

#[test]
fn ordinary_clone_protects_primary_even_from_a_linked_worktree() -> Result<()> {
    sandbox(|sh, wt| {
        let root = sh.current_dir();
        cmd!(sh, "git clone -q seed project").read()?;
        sh.change_dir("project");
        cmd!(sh, "git switch -qc feature").read()?;
        cmd!(sh, "git config wt.prefix dev/").read()?;
        let path = cmd!(sh, "{wt} add linked").read()?;
        assert_eq!(PathBuf::from(path), root.join("linked"));
        let plan = cmd!(sh, "{wt} prune -n").read()?;
        assert!(plan.contains("linked") && !plan.contains("project"), "{plan}");
        assert!(cmd!(sh, "{wt} rm").output().is_err());
        sh.change_dir(root.join("linked"));
        assert!(cmd!(sh, "{wt} rm feature").output().is_err());
        cmd!(sh, "{wt} add another").read()?;
        cmd!(sh, "{wt} prune").read()?;
        assert!(!root.join("another").exists());
        assert!(root.join("linked/file").exists());
        assert!(root.join("project/file").exists());
        cmd!(sh, "{wt} rm").read()?;
        assert!(!root.join("linked").exists());
        assert!(root.join("project/file").exists());
        Ok(())
    })
}

#[test]
fn ordinary_clone_prune_from_subdirectory_and_explicit_repo() -> Result<()> {
    sandbox(|sh, wt| {
        let root = sh.current_dir();
        cmd!(sh, "git clone -q seed project").read()?;
        sh.create_dir("project/sub")?;
        sh.change_dir("project/sub");
        cmd!(sh, "{wt} add finished").read()?;
        cmd!(sh, "{wt} add dirty").read()?;
        sh.write_file(root.join("dirty/notes"), "save me")?;
        cmd!(sh, "{wt} prune").read()?;
        assert!(!root.join("finished").exists());
        assert!(root.join("dirty/notes").exists());
        sh.change_dir(&root);
        cmd!(sh, "{wt} prune --repo project --approve dirty").read()?;
        assert!(!sh.path_exists("dirty"));
        assert!(sh.path_exists("project/.git"));
        assert!(sh.read_dir(".prune-backups")?[0].join("untracked.tar").exists());
        Ok(())
    })
}

#[test]
fn standalone_branches_with_and_without_live_upstreams() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "git clone -q seed project").read()?;
        sh.change_dir("project");
        cmd!(sh, "git branch ancestor").read()?;
        cmd!(sh, "git switch -qc topic").read()?;
        commit(sh, ".")?;
        cmd!(sh, "git branch tracked").read()?;
        cmd!(sh, "git push -qu origin tracked").read()?;
        cmd!(sh, "git switch -q main").read()?;
        sh.write_file("../seed/file", "edit\n")?;
        cmd!(sh, "git -C ../seed commit -qam squash").read()?;
        sh.write_file("../seed/file", "later edit on main\n")?;
        cmd!(sh, "git -C ../seed commit -qam later").read()?;
        cmd!(sh, "git switch -qc unique").read()?;
        sh.write_file("file", "keep me\n")?;
        cmd!(sh, "git commit -qam unique").read()?;
        cmd!(sh, "git push -qu origin unique").read()?;
        cmd!(sh, "git switch -q main").read()?;
        let plan = cmd!(sh, "{wt} prune -n").read()?;
        for name in ["ancestor", "topic", "tracked"] {
            assert!(plan.contains(&format!("would delete  {name} ")), "{plan}");
            cmd!(sh, "git show-ref --verify refs/heads/{name}").read()?;
        }
        cmd!(sh, "{wt} prune").read()?;
        assert_eq!(cmd!(sh, "git branch --format=%(refname:short)").read()?, "main\nunique");
        assert_eq!(cmd!(sh, "git config branch.unique.remote").read()?, "origin");
        cmd!(sh, "git -C ../seed show-ref --verify refs/heads/tracked").read()?;
        Ok(())
    })
}

#[test]
fn standalone_squash_with_deleted_upstream_and_reverted_patch() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "{wt} add squash").read()?;
        commit(sh, "squash")?;
        let tip = cmd!(sh, "git -C squash rev-parse HEAD").read()?;
        cmd!(sh, "git -C squash push -qu origin HEAD").read()?;
        cmd!(sh, "git -C repo.git worktree remove ../squash").read()?;
        cmd!(sh, "git -C seed branch -D dev/squash").read()?;
        sh.write_file("seed/file", "edit\n")?;
        cmd!(sh, "git -C seed commit -qam squash").read()?;
        cmd!(sh, "{wt} prune").read()?;
        assert!(cmd!(sh, "git -C repo.git branch --list dev/squash").read()?.is_empty());
        cmd!(sh, "git -C repo.git branch reverted {tip}").read()?;
        cmd!(sh, "git -C seed revert --no-edit HEAD").read()?;
        cmd!(sh, "{wt} prune").read()?;
        assert_eq!(cmd!(sh, "git -C repo.git rev-parse refs/heads/reverted").read()?, tip);
        Ok(())
    })
}

#[test]
fn hidden_home_worktrees_are_not_standalone_branches() -> Result<()> {
    sandbox(|sh, wt| {
        cmd!(sh, "git -C repo.git worktree add -b managed ../.tool/managed main").read()?;
        cmd!(sh, "{wt} prune").read()?;
        assert!(sh.path_exists(".tool/managed/file"));
        cmd!(sh, "git -C repo.git show-ref --verify refs/heads/managed").read()?;
        Ok(())
    })
}
