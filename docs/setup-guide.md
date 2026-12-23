# Guide: moving a project's values into env

This guide walks a project through adopting wtctl's [worktree setup](interface.md#worktree-setup), so that several worktrees of one project can run side by side. It teaches a repeatable pass: find the values that must differ per worktree, move them into an env file, declare them in `.worktree`, write the scripts that seed and tear down what they name, and know what wtctl will refuse. [interface.md](interface.md) is normative; where it differs from this guide, it wins.

Every command and output below was run against the real `wtctl` in a scratch directory (a private `HOME`, a throwaway repository with no remote, no network).

## What setup does

Two worktrees of one project cannot both listen on port 3000 or both use the database `app`. With setup, wtctl:

- **draws** a fresh value for each variable you declare (an integer in a range, or a random identifier) and **reserves** it, so no other worktree of any repo receives the same one;
- **writes** the values into a copy of the main checkout's env file, in the new worktree;
- **runs your scripts**: `post-create` after the worktree is made (create the database, install dependencies), `pre-remove` before it is deleted (drop the database, stop the server);
- **refuses to remove** a worktree whose teardown would be unsafe, and keeps the values reserved until nothing can still be using them.

wtctl owns the values; your project owns what they name. wtctl never creates a database or starts a server: your scripts do, and they read the values from the environment.

## 1. Find the values

Look for anything two running copies of the project would fight over. Search the code, scripts, compose files and config for:

| Kind | Typical places |
|---|---|
| Ports | `3000`, `5432`, `8080` in a dev server config, a compose file, a proxy |
| Database names | a connection string, a migration tool config, a `createdb` call |
| Container, volume and network names | `container_name:`, `--name`, volume mounts in compose or scripts |
| Log, socket and pid paths | a fixed `/tmp/app.log`, a unix socket, a pid file |

```sh
git grep -nE '\b(3000|5432|8080)\b|createdb|container_name|/tmp/' -- . ':!*.lock'
```

Not everything needs to move. A value that may safely be shared (a read-only cache, a log path inside the worktree) can stay. Move what would collide or what a teardown must know about.

wtctl draws two kinds of values:

- `integer`, with a `min` and `max`; `skip_used_ports: true` also skips ports something is listening on right now (it needs `1024 <= min` and `max <= 65535`);
- `identifier`: a lowercase letter followed by letters and digits, at least 8 characters (default 12), at most 63. It suits database, container and volume names. A path is not a value: build it from one (a log file named after the database name).

## 2. Move them into an env file

The values must live in an env file that is **git-ignored** (the file is copied from the main checkout, not from the commit), and the main checkout must **state every name** in it, once. A default hidden in code is invisible to wtctl, so it can never avoid it.

For a project that read `process.env.PORT ?? 3000` and hardcoded the database name `app`, the main checkout's `.env.local` becomes:

```sh
PORT=3000
DB_NAME=app
```

Choose the generated range **outside** the main checkout's values (here 3100 to 3999), because wtctl never issues the main checkout's own value. Then make the code take everything from these names, and derive the rest:

- A connection string such as `postgres://localhost:5432/app` stays in the file only if you drop the database name from it: build the URL in code (or in your script) from `DB_NAME` and `PORT`. Otherwise `wtctl validate` and `create` warn, and that line keeps the main checkout's name in every worktree. `validate` prints the warning with a `warning: <key>:` prefix, as below; `create` and `create --dry-run` print the bare `setup_value_embedded: ...` line:

  ```text
  warning: repos.local/proj.setup.DB_NAME: setup_value_embedded: a line of .env.local other than the assignment of DB_NAME contains its main checkout value; that line keeps it in every worktree
  ```

- A name used in two env files must be renamed in one: each name is declared for exactly one file.
- Line shape matters. An assignment is `NAME=value`, optionally `export NAME=value`, with a value that is unquoted (no blanks, quotes or `#`, no `$` or backtick) or quoted without backslash or inner quote, and an optional trailing `# comment`. A missing name, two lines for one name, a leading byte-order mark or a NUL byte fails the create before anything is made (`create_failed`, `details.cause: env_file`).
- Make sure `.gitignore` in the commit ignores the file itself (`.env.local`), not only a parent directory. `info/exclude` and a global excludes file do not count.

## 3. Write `.worktree`

`.worktree` is committed at the root of the project. It declares the variables and the scripts:

```yaml
version: 1
variables:
  - name: PORT
    file: .env.local
    integer: {min: 3100, max: 3999, skip_used_ports: true}
  - name: DB_NAME
    file: .env.local
    identifier: {min_length: 12}
scripts:
  post-create:
    run: [./scripts/db-setup.sh]
    timeout: 900
  pre-remove:
    run: [./scripts/db-teardown.sh]
```

`run` is an argv list, never a string: there is no shell and no template substitution. A relative `run[0]` containing a `/` names a file of the worktree being created or removed (never the main checkout's). Events are `pre-create`, `post-create`, `pre-remove` and `post-remove`; a `timeout` is in whole seconds (default 600). The full schema is [Declaration](interface.md#declaration) and `schemas/setup.json`.

A repository cannot enable setup for itself. You opt the repo in, in your own config:

```yaml
repos:
  github.com/example/app:
    clone: <path to the main checkout>
    setup: {enabled: true}
```

Enabling trusts every commit checked out in a worktree of that repo: its scripts run unsandboxed with your permissions. Alternatively, put the declaration itself in your config under `repos.<id>.setup.declaration`; it then replaces the committed file entirely and needs no `enabled`.

Check it without creating anything:

```sh
wtctl validate
```

`validate` checks every opted-in repo in your config (not the current directory) that has a `clone`. It reads the declaration and the env files from the main checkout's `HEAD` and working files, runs no script, and exits 2 (`config_invalid`) if either is invalid. An opted-in repo without `clone` is not checked: `validate` prints a `setup_not_checked` warning and still exits 0, so a clean exit then proves nothing. Setup applies only to worktrees that `create` makes while the repo is opted in, not to older worktrees, throwaways or adopted ones.

## 4. Write the scripts

wtctl hands each script a clean environment: the caller's, minus every name the main checkout's env files assign, minus the `GIT_*` variables and every `hosts.*.token_env` variable, with relative `PATH` entries dropped, plus the reserved values under their variable names, plus `WTCTL_EVENT`, `WTCTL_ID`, `WTCTL_REPO`, `WTCTL_PATH` (the worktree) and `WTCTL_MAIN_CHECKOUT`. So a shell that has the main checkout's `.env` loaded does not leak its `DATABASE_URL` into the script. The contract:

1. **Take per-worktree values from the reserved variables** and derive anything else (a URL, a container name) from them. Never read an env file of the main checkout, and never load any env file in a way that overrides the environment (for example `set -a; . .env.local`, which replaces the reserved value with the file's).
2. **Be safe to run twice.** Teardown can run again after a refusal, a failure or a partial removal. Use `mkdir -p`, a check before `createdb`, `dropdb --if-exists`, `rm -f`.
3. **Be self-contained when run from the private directory.** `pre-create` and `post-remove` run in an empty temporary directory that holds only the one script file: no sibling files, no relative arguments. `post-create` runs in the worktree. `pre-remove` runs in the worktree when it is usable, and in the private directory (from a saved copy) when it is not, so write it to work in both.
4. **Never edit the listed env files.** wtctl owns those lines and checks them again at removal.
5. **`pre-remove` must not change tracked files.** It creates no file that is not ignored, and no ignored file that is neither disposable nor created by bootstrap or post-create. The removal checks run again after it, and such a file refuses the removal.

Any non-zero exit, a timeout or a failure to start is a failure. Output is captured (last 64 KiB in a log, last 4096 bytes in the record) with the reserved values masked.

For the example, `scripts/db-setup.sh` stands in for "create the database and seed it" (a real one would run `createdb`, migrations and so on):

```sh
#!/bin/sh
set -eu
: "${PORT:?}" "${DB_NAME:?}"
mkdir -p .data
echo "database $DB_NAME, server on port $PORT" > ".data/$DB_NAME.db"
echo "DATABASE_URL would be postgres://localhost:5432/$DB_NAME"
```

and `scripts/db-teardown.sh` drops it again, tolerating that it is already gone:

```sh
#!/bin/sh
set -eu
: "${DB_NAME:?}"
rm -f ".data/$DB_NAME.db"
echo "dropped $DB_NAME"
```

A real teardown would run `dropdb --if-exists "$DB_NAME"` instead; the `.data/` file is the stand-in.

Both are executable (`chmod +x`), committed, and `.gitignore` lists `.env.local` and `.data/`. Ignored output of `post-create` (installed dependencies, `.data/`) counts as bootstrap-created, so it does not block removal.

## 5. Create, look, remove

```sh
wtctl create --repo github.com/example/app --name two
```

The summary on stderr, and `wtctl show <id|path>`, list what was drawn and run (the shown values are the worktree's, so they differ on each create):

```text
created two on wt/two
setup: ok (scripts on), teardown none
  value DB_NAME = vc7lynq30fhc  [.env.local]
  value PORT = 3562  [.env.local]
  post-create: ./scripts/db-setup.sh (timeout 900s)
  pre-remove: ./scripts/db-teardown.sh (timeout 600s)
  result post-create: exit 0, 1 ms, log <state dir>/setup-logs/wt-rllz25ma/post-create.log
    | DATABASE_URL would be postgres://localhost:5432/***
```

The worktree's `.env.local` is the main checkout's file with only the declared lines rewritten (every other byte and the permissions are kept):

```sh
PORT=3562
DB_NAME=vc7lynq30fhc
```

Note the `***`: reserved values of four or more characters are masked in captured output. `create --dry-run` shows the same summary with the values not drawn yet (`(not drawn)`, `state: pending`); it cannot find an exhausted range or a busy port, only a real create does. `wtctl status <id|path>` shows the same `setup` block plus the checks `remove` would apply; `--json` of `create`, `show`, `list`, `status` and `remove` carries the `setup` member, with the values (see [Output](interface.md#setup-output)). The values never appear in the audit or the log.

Removal runs the teardown:

```sh
wtctl remove <id|path> --yes
```

`--yes` is needed without a terminal. The order is: the usual checks (dirty, unpushed (`unmerged` in local mode), held, ...), the teardown checks, `pre-remove`, the in-use check, deletion, `post-remove`. After a completed teardown the values are released and the record has no `setup` member any more. If you call it from a hook or an agent, pass `--actor auto:<name>`; see [Unattended use](interface.md#unattended).

A worktree left by a failed setup cannot be repaired in place: `wtctl remove <id>` and create again.

## 6. When removal is refused

Before `pre-remove` runs, wtctl checks that the worktree still matches its reservation. A failed check is a refusal with `reason: teardown` (exit 20) and, for every cause except `script_failed`, **no script runs**. For instance, after someone sets `PORT=3000` by hand in the worktree's `.env.local`:

```text
$ wtctl remove <path> --yes
wtctl: refused: wt-rllz25ma: the teardown was refused (env_mismatch: env file .env.local: PORT does not have the reserved value); fix the cause, or a human can pass --skip-teardown (teardown)
$ echo $?
20
```

`details.cause` says which check failed:

| `cause` | Meaning | Fix |
|---|---|---|
| `declaration_missing` | the worktree has no `.worktree` (and no config declaration) now | restore it |
| `declaration_invalid` | the declaration or a script file cannot be read or validated, or changed since the confirmation | fix it |
| `variables_changed` | the declaration names a variable the record has no reserved value for | restore the declaration |
| `env_mismatch` | an env file is missing or does not hold each reserved value exactly once | put the values back |
| `value_in_main` | the main checkout's env file now assigns a listed name the same value as the record | change the main checkout's value |
| `script_failed` | `pre-remove` ran and exited non-zero | fix the cause and remove again |

What overrides what:

- **`--force` overrides none of these.** It exists for `held`, `dirty` and `unpushed` (`unmerged` in local mode), and only for a human. Run with a human actor, a teardown refusal stays (exit 20). Without a human actor `--force` is a usage error (exit 2, `--force needs a human actor`).
- **`--skip-teardown` is human-only.** An `auto` actor (no terminal, or `--actor auto:<name>`) gets exit 2: `--skip-teardown needs a human actor`. A person passes it, from a terminal or with `--actor human:<user>`, after deciding what to clean up by hand. No script runs, the worktree is removed by the usual rules, and the values stay reserved:

  ```text
  $ wtctl remove <path> --yes --skip-teardown --actor human:<user>
  removed two (<path>)
  ```

  `wtctl show <id>` then reports `setup: ok (scripts on), teardown skipped` with the values, and `wtctl reconcile` reports `reservation_held <id>` on every run until the values are released.
- **A refusal is the signal to ask a person.** Do not pass a `human:` actor from a script to get past one.

## 7. `release`

Reserved values stay reserved after a removal that skipped or failed its teardown, after a `gone` or forgotten record, and in other cases where something may still be using them. `wtctl release <full id>` is how a person frees them once whatever they name is cleaned up (the database dropped, the container removed). It runs no script and is human-only (exit 13 without a human actor):

```text
$ wtctl release wt-rllz25ma --actor human:<user>
released the reserved values of wt-rllz25ma (DB_NAME, PORT)
```

It takes the full record id, not a prefix or path. A live record exits 20 (`record_live`: remove or forget it first). A well-formed full id (`wt-` plus 8 characters of `a-z2-7`) with no reservation, such as one already released, exits 10; a prefix, a path or a malformed id exits 2. `--json` prints `{"id", "released", "dry_run"}`.

## 8. Start at the main checkout's HEAD and name the merge target

To work on top of the local commits of the checkout you stand in, and to record the branch the work will be merged into (the base `remove` checks against):

```console
$ cd ~/src/app
$ wtctl create --here --from-head --base release --json | jq -r '.record | "merge into \(.base) (was \(.base_sha))"'
merge into refs/heads/release (was 3f9c...)
```

`--from-head` is the same as `--ref "$(git rev-parse HEAD)"`. Without `--base` it records the branch the checkout has checked out; on a detached `HEAD` it needs `--base` (exit 2 otherwise). `base_sha` is the tip of the base when create ran, not the start commit (`head_at_create`); with a remote and not in local mode it is the remote's (or the mirror's) tip and need not be an ancestor of the start commit. Uncommitted and untracked files of the checkout are not in the worktree and nothing is copied; create adds a line to `warnings` when there are any (changes inside a submodule are not reported). See [`create`](interface.md#create-from-head).

## 9. Add a repo entry: `config suggest`

`create --here` finds a repo through a configured clone, a recorded clone or the `origin` URL. A repo **with** a remote can therefore work with no entry at all; a repo **without** a remote has none of those and needs an entry (`local/<name>`, local mode, `remote: null`) before `create --here` works. `wtctl config suggest` prints that entry, commented, for the repository you stand in. It only prints: it writes no config and no state, enables no `setup`, bootstrap or other feature, and runs no project code. **Adding the entry to the config, and enabling anything in it, is your decision**; an agent should show the text to you instead of editing your config.

A repo with no remote:

```console
$ cd /path/to/notes
$ wtctl config suggest
## wtctl config suggest: REVIEW BEFORE USE.
## This text is a suggestion. wtctl wrote nothing and enabled nothing.
## ...
## The repo has no 'origin' remote, so the entry is a local-mode repo with none.
# repos:
#   local/notes:
#     clone: "/path/to/notes"
#     base: "main"
#     local_mode: true
#     remote: null
```

Read it, then put it in `~/.config/wtctl/config.yaml` (or a file in `config.d/`) without the leading `#` and the space after it, of the lines that have it; lines that start with `##` and a space are notes. `base` is the branch the clone has checked out: change it if work is merged into another branch. `wtctl validate` then checks the file, and `wtctl create --here` works from the clone.

A repo with a remote (`origin` is `https://example.com/team/app.git`):

```console
$ cd /path/to/app
$ wtctl config suggest
## ...
# repos:
#   example.com/team/app:
#     clone: "/path/to/app"
#     base: "main"
```

Here the entry is optional; it pins the clone path and the base. Local mode, `setup` and the rest stay opt-ins you add by hand. When the config already has an entry for the clone or the id, the command exits 0 with a one-line note that starts with `##` and no fragment. On a detached `HEAD` the `base` line is left out with a note (a no-remote repo needs one before the entry is valid). See [`config suggest`](interface.md#config-suggest).

## Checklist

1. Find the ports, names and paths that collide; list them.
2. Move each into one git-ignored env file; the main checkout states each once, outside the generated range; the code reads them from the environment.
3. Remove or rewrite lines that embed a database name or similar (`setup_value_embedded`).
4. Write `.worktree` with the variables and scripts, and opt the repo in with `repos.<id>.setup.enabled: true`.
5. Write the scripts to the contract: reserved variables only, safe twice, self-contained, no env-file edits, a quiet `pre-remove`.
6. `wtctl validate`, then `wtctl create --dry-run`, then a real create and `show`.
7. `wtctl remove` and check that the teardown ran and the values are gone from `show`.
