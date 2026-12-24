# Recursive Git backup

Create-only backup refs for local Git repositories. Python 3.9+ and Git 2.30+ recommended.

## Install

```sh
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/ORESoftware/backup-script.py/2522246a3822e13a93ef5e235710cafe5c0be84f/git-backup-recursive.py -o ~/.local/bin/git-backup-recursive
chmod 755 ~/.local/bin/git-backup-recursive
export PATH="$HOME/.local/bin:$PATH"
```

## Usage

```sh
git-backup-recursive ~/codes # dry run
git-backup-recursive ~/codes --remote origin --execute # only origin
git-backup-recursive ~/codes --execute # all configured push destinations
```

Review all remote destinations and authorize disclosure of all local objects before executing. Stashes, dangling objects and deleted history can contain secrets. Public remotes make backups public. Test one private repository first. Stop concurrent Git maintenance and synchronization during backup.

Backups use unique `git-backup/` branch and tag namespaces, explicit refspecs, create-only leases and atomic batches. JSONL manifests are stored in `~/.git-backup-manifests/`. Shallow clones, detected partial clones and alternate object stores are rejected. External symlinks are excluded by default.

## Limitations

Not a full filesystem backup: uncommitted working files, exact reflog metadata, Git LFS payloads, configuration and hooks are not preserved. Local pre-push hooks are bypassed. Remote rulesets may reject pushes; backup refs may trigger CI. Atomicity is per batch, not across repositories or remotes. A scan error can stop discovery. Local integration testing is not production qualification; GitHub and macOS behavior still require validation. No automatic scheduling is installed.
