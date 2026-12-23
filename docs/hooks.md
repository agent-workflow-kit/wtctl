# Hooks cookbook: wtctl for non-interactive callers

Copy-ready scripts for a caller with no terminal (a worktree hook of an AI coding tool, cron, CI) that creates and removes worktrees through wtctl. The rules are in [Unattended use](interface.md#unattended) and the [Hook contract](interface.md#hook-contract); this page puts them in working scripts so that an integrator does not have to infer the flags and the exit mapping.

The scripts are in [`docs/examples/hooks/`](examples/hooks/) and are run end to end by `tests/test_hooks_cookbook.py` against scratch repositories, with stdin from stand-in payloads (no caller is involved). They were written for, and tested with, wtctl 2.1.0: they rely on the [hook contract](interface.md#hook-contract) (stderr error line, `outcome`), `create --from-head`, `--lease-wait`, per-repo `worktree_path` and `config suggest`, all of which are in that release. A setup that gives them the wrong wtctl fails closed (a usage error or `error`).

| File | What it is |
|---|---|
| [`wtctl-create.sh`](examples/hooks/wtctl-create.sh) | create script: payload on stdin, the path alone on stdout |
| [`wtctl-remove.sh`](examples/hooks/wtctl-remove.sh) | remove script: one outcome word on stdout |
| [`wtctl-finish.sh`](examples/hooks/wtctl-finish.sh) | the merge step, plain git only |
| [`config-local.yaml`](examples/hooks/config-local.yaml), [`config-remote.yaml`](examples/hooks/config-remote.yaml) | minimal user config |
| [`settings.example.json`](examples/hooks/settings.example.json) | registering the two scripts with a caller |
| [`payloads/`](examples/hooks/payloads/) | the stand-in payloads of the tests |

## Safety, repeated

- `.worktree` setup scripts and bootstrap steps run project code, unsandboxed, as the user. Keep both opt-in per repo. Only a person enables setup for a repo (`repos.<id>.setup.enabled` in the user's own config); `config suggest` never does.
- The create script always passes `--no-bootstrap`: a hook creates worktrees at commits the caller did not write, and bootstrap runs the project's own commands from that commit (it also disables the record's setup scripts). Run a bootstrap yourself, in your own time, if you want one.
- The actor is always `auto:<caller>`. An `auto` actor can never use `--force`, `--skip-teardown` or `--override-escalation`. Do not pass a `human:` actor to get past a refusal: a refusal is the signal to ask a person.
- `in_use` is never overridable. Never kill processes by name (`pkill`, `killall`) to clear it; a person looks at the processes the error names.
- Treat the payload and every name in it as untrusted. The scripts validate the name against wtctl's grammar `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` before it reaches a command line, parse JSON with `python3 -I` with the field name as `sys.argv` (never spliced into code), quote every expansion and never use `eval`. They are `/bin/sh` scripts with `set -eu`.

## Create

```sh
printf '%s' '{"name": "feature-auth", "cwd": "/path/to/repo"}' | /path/to/hooks/wtctl-create.sh
```

The script reads `name` (required) and `cwd` (the repository directory; the current directory when absent) from the JSON object on stdin, changes into `cwd` and runs:

```sh
wtctl create --here --name <name> --holder <caller> --actor auto:<caller> \
    --lease-wait 20s --no-bootstrap [--from-head] [--base <branch>]
```

`<caller>` is `WTCTL_HOOK_CALLER` (default `hook`). The caller is the holder, so the remove script can name the same holder without knowing the worktree's name. Without `--from-head` the worktree starts at the base branch's tip. To start at the checked-out commit of the main checkout, local unpushed commits included, set `WTCTL_HOOK_FROM_HEAD=1` and, to name the merge target (required when `HEAD` is detached), `WTCTL_HOOK_BASE=<branch>`; that is [`create --from-head`](interface.md#create-from-head) and records the base the finish step merges into. Uncommitted work in the main checkout is not copied; wtctl adds a warning about it on stderr, which the script discards on success (run `wtctl create` by hand to see it).

| | stdout | stderr | exit |
|---|---|---|---|
| success | the absolute path, one line, nothing else | empty | 0 |
| failure | empty | one line: `wtctl: <code>: <message> (<reason>)` | wtctl's exit code; 2 for a payload or setting the script rejects |

On failure the script drops everything wtctl wrote on stdout. That matters for one case: after `bootstrap_failed`, or `create_failed` of an env-file write or a `post-create` script, wtctl exits 12 with the kept worktree's path on stdout. This script passes `--no-bootstrap` and never enables setup, so it does not hit that case, but if you change that, read the path from `wtctl list` and remove the kept worktree deliberately. The same name and the same holder twice return the first call's worktree (a retry after a crash is safe); the same name with another holder is `path_exists` (exit 20).

## Remove

```sh
printf '%s' '{"worktree_path": "/path/to/worktrees/app-feature-auth"}' | /path/to/hooks/wtctl-remove.sh
```

The script reads `worktree_path` from the payload (absolute, no newline) and runs, once:

```sh
wtctl remove <path> --holder <caller> --actor auto:<caller> --yes \
    --wait-idle 10s --lease-wait 20s --json
```

`WTCTL_HOOK_WAIT_IDLE` (at most `10m`) and `WTCTL_HOOK_LEASE_WAIT` set the two waits; keep their sum below the caller's own timeout. `--wait-idle` waits for processes with their working directory in the worktree to leave; it never signals them. The script prints one outcome word on stdout, the first line of wtctl's error on stderr (unless the outcome is `removed`), and exits 0 only for `removed`; otherwise with wtctl's exit code.

| Outcome | wtctl exit | `reason` | What the caller does |
|---|---|---|---|
| `removed` | 0 | | nothing; the worktree is gone |
| `refused_unmerged` | 20 | `unmerged` in a local-mode repo, `unpushed` in a repo with a remote | merge with git ([finish](#finish-plain-git)) and run the remove script **once more**, or stop and report. Never loop |
| `refused_in_use` | 20 | `in_use`, `held`, `locked`, `dirty`, `teardown` | wait, release the holder, commit or clean, or ask a person. `dirty` and `teardown` do not clear by themselves |
| `refused_other` | 20 | every other reason | a person decides |
| `busy` | 12 | `busy` | another process holds a lease past the wait: run it again later |
| `error` | any other | any other code | read stderr; the call failed or needs a person |

Notes:

- **`unmerged` and `unpushed`.** In a repo in [local mode](interface.md#local-mode) the refusal is `unmerged` (the work is not contained in the local base); a repo with a remote keeps `unpushed` (commits not pushed). Both are `refused_unmerged`. A caller that matches the reason text must match `unmerged` for local-mode repos.
- **The outcome comes from the JSON.** The script reads the `outcome` member of the success object or of the `error` object; an absent, unknown or non-JSON answer is `error`, and a `removed` next to a non-zero exit is also `error`.
- **A run ended by a signal or by the caller's timeout** writes no error line and has no outcome ([Runs ended without the line](interface.md#runs-ended-without-the-line)). The caller treats it as `error`; running the script again is safe.
- **No blind retries.** A refusal is an answer: nothing was deleted and nothing changed, so the same call gives the same answer. The scripts never retry; a caller that wants a retry does so deliberately, once, after it has done what the refusal says.
- **A rerun after success** exits 10 (`error`: the record is a tombstone). A caller that wants an idempotent remove treats `error` with an already-missing directory as done.

## Finish: plain git

wtctl has no merge command and keeps no merge record, on purpose: it judges "merged" by whether the original commits are reachable from the base. [`wtctl-finish.sh`](examples/hooks/wtctl-finish.sh) is an example of the step, in plain git only:

```sh
/path/to/hooks/wtctl-finish.sh /path/to/repo wt/feature-auth main
```

In the main checkout it checks that the base branch is checked out and that the tree is clean (`git status --porcelain`, untracked files included), asks `git merge-tree --write-tree` whether the merge would conflict, and then runs `git merge --no-edit <branch>`: a fast-forward when the base has not moved, a merge commit when it has. It prints the resulting commit. It exits 20 for a dirty tree or the wrong branch and 21 for a conflict or a missing ref, in both cases having changed nothing, and 2 for a bad argument. It never resolves a conflict.

**Never squash and never rebase.** A squash merge or a rebase writes new commits and leaves the original ones outside the base, so `remove` still refuses (`unmerged`) and, for a repo with a remote, the commits count as unpushed. This is by design: the script uses neither, and the tests include a squash merge that is still refused. After a successful finish, run the remove script once.

A merge commit needs the user's git identity (`user.name`, `user.email`); the script does not set one.

## Config

wtctl needs a `repos.<id>` entry for a repo before a hook can use it. Start from `wtctl config suggest`, run in the repository: it only prints a commented fragment (no file is written, nothing is enabled), and a person reads it and copies it into `~/.config/wtctl/config.yaml` or a file of `config.d/`.

No remote ([`local/app`](examples/hooks/config-local.yaml)); the suggestion has `clone`, `base`, `local_mode: true` and `remote: null`:

```yaml
worktree_root: /path/to/worktrees
repos:
  local/app:
    clone: /path/to/repo
    base: main
    local_mode: true
    remote: null
    worktree_path: "{root}/app-{name}"
```

With a remote ([`github.com/example/app`](examples/hooks/config-remote.yaml)); the suggestion has `clone` and `base` only. Local mode is an opt-in that stays the user's choice:

```yaml
worktree_root: /path/to/worktrees
repos:
  github.com/example/app:
    clone: /path/to/repo
    base: main
    worktree_path: "{root}/app-{name}"
```

`worktree_path` is the only line the suggestion does not give. The default `{root}/{host}/{path}/{name}` is three or four levels below the worktree root (`local/app/<name>`, `github.com/example/app/<name>`); `{root}/app-{name}` puts every worktree of the repo one level below `{root}` (here `/path/to/worktrees/app-feature-auth`). That suits a caller that accepts worktrees only a fixed depth below one root. Give each repo its own literal prefix, or two repos with the same name collide ([Layout and depth](interface.md#layout-and-depth)). The remove script needs no knowledge of the layout: it takes the path from the payload.

## Registering the two scripts

A caller registers one command for "create a worktree" and one for "remove it". [`settings.example.json`](examples/hooks/settings.example.json) shows it in the shape Claude Code's settings use:

```json
{
  "hooks": {
    "WorktreeCreate": [
      { "hooks": [{ "type": "command", "command": "/path/to/hooks/wtctl-create.sh" }] }
    ],
    "WorktreeRemove": [
      { "hooks": [{ "type": "command", "command": "/path/to/hooks/wtctl-remove.sh" }] }
    ]
  }
}
```

Set `WTCTL_HOOK_CALLER` in the environment the caller gives the commands if you want an actor other than `auto:hook`. Both scripts read the payload from stdin; the tests use stand-ins with the same field names (`name` and `cwd` for create, `worktree_path` for remove).

**What was checked about the caller.** Claude Code's hook documentation (<https://code.claude.com/docs/en/hooks>, the `WorktreeCreate` and `WorktreeRemove` sections and the decision-control table, read on 2026-12-23) says the following. This page does not run Claude Code; the tests do not cover these facts, and the caller can change them.

- `WorktreeCreate` replaces Claude Code's own `git worktree` step. The stdin object has the common fields (`session_id`, `transcript_path`, `cwd`, `hook_event_name`) and `name`, a slug "either specified by the user or auto-generated". A command hook prints the path as the last non-empty line of stdout (ANSI codes stripped); other output belongs on stderr. A non-zero exit, or no path, fails the creation. A relative path is resolved against the hook's directory; an absolute path with `.` or `..` segments, or one that passes through a symlink below the repository root, is refused.
- `WorktreeRemove` receives the common fields and `worktree_path`, "the absolute path to the worktree being removed". It has no decision control: its JSON output is discarded. It does not stop the removal as such: a non-zero exit makes the removal fail only "if the directory at `worktree_path` still exists afterward" (the worktree then stays on disk, with no git fallback); a hook that deleted the directory and then exited non-zero counts as removed; after exit 0 a directory that is still there is left, since Claude Code "doesn't fall back to git". So a refusing script exits non-zero and leaves the directory, which keeps the worktree. It fires only for worktrees a `WorktreeCreate` hook made, and not when a subagent or a workflow agent finishes (that worktree is kept). Claude Code never deletes the branch of a hook-created worktree; `wtctl remove` deletes it (`remove.delete_branch`, default true) once it is merged.
- The documentation warns that the hook should check for uncommitted work before it deletes a directory; `wtctl remove` does (`dirty`) and refuses.

**UNVERIFIED** (not stated in the documentation sections read, or only in general terms), so do not rely on them without checking the caller's current documentation:

- the hook timeout for these two events. The page lists no event-specific default; a general default of 600 seconds for command hooks was reported when the page was read, but it was not confirmed for `WorktreeCreate` and `WorktreeRemove`. Keep the waits above well below whatever limit applies.
- whether `cwd` of a `WorktreeCreate` payload is always the main checkout. `wtctl create --here` accepts a subdirectory of the main checkout and exits 2 from inside a linked worktree.
- that the caller shows a refused removal's stderr to a person (the documentation says it quotes the start of a hook's stderr for a deleted background session, which is why the error line is the first line).
- anything about versions of the caller other than the one the page described on that date.

## Running the tests

```sh
uv run pytest tests/test_hooks_cookbook.py
```

The test drives each script with a private `HOME` and XDG tree, a scratch repository and stdin from a payload or `/dev/null`: create (path-only stdout, the failure line, hostile payloads and settings, `--from-head`), remove (every outcome class: `removed`, `refused_unmerged` in a local-mode repo, `refused_in_use` with a live process and with a dirty tree, `busy` with a held lease, `error`), the finish snippet (fast-forward, merge commit, dirty tree, conflict, a squash merge that stays refused), and the config examples (`wtctl validate`). `shellcheck` runs over the scripts when it is installed.
