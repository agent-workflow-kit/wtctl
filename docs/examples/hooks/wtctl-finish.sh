#!/bin/sh
# Merge a worktree's branch into its base with plain git, in the main checkout.
#
# usage   wtctl-finish.sh <main-checkout> <branch> <base>
#   <main-checkout>  the repository directory (the clone), not the worktree
#   <branch>         the worktree's branch (wtctl's default is wt/<name>)
#   <base>           the branch to merge into (the base the worktree was created for)
# stdout  the merged commit, one line.
# exit    0 merged (or already contained); 1 an error (git older than 2.38, git failed); 2
#         usage; 20 the main tree is not clean, is on another branch, or holds an ignored file
#         the merge would overwrite; 21 the merge is not possible without a person (conflict, or a ref
#         that does not exist).
#
# wtctl has no merge command and keeps no merge record: it judges "merged" by whether the
# original commits are reachable from the base. A fast-forward or a merge commit keeps them
# reachable. A squash merge or a rebase writes new commits and leaves the originals out, so
# the removal check still refuses; this script never does either. It never commits on the
# caller's behalf beyond the merge commit, and it never resolves a conflict: it asks git
# whether the merge would conflict (git merge-tree, git 2.38 or later) before it touches the
# checkout, and exits 21 without changing anything when it would.
set -eu

fail() { # fail <exit> <message>
    printf 'wtctl-finish: %s\n' "$2" >&2
    exit "$1"
}

[ "$#" -eq 3 ] || fail 2 'usage: wtctl-finish.sh <main-checkout> <branch> <base>'
repo=$1 branch=$2 base=$3

case $repo in /*) : ;; *) fail 2 'the main checkout must be an absolute path' ;; esac
for ref in "$branch" "$base"; do
    case $ref in
        '' | [!A-Za-z0-9]* | *[!A-Za-z0-9._/-]*) fail 2 "not a plain branch name: $ref" ;;
    esac
done
[ -d "$repo" ] || fail 2 'the main checkout is not a directory'

# core.fsmonitor is off: a repository's .git/config could name a program to run on git status.
# Other config keys and hooks (for example post-merge, pre-merge-commit) still run; see
# "Safety, repeated" in docs/hooks.md and pass only repositories you own and trust.
git_() { git -C "$repo" -c core.fsmonitor=false "$@"; }

# git merge-tree --write-tree needs git 2.38 (wtctl itself needs 2.34.1): fail closed.
gitver=$(git --version | sed -n 's/^git version \([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2/p')
gitmajor=${gitver%% *} gitminor=${gitver#* }
case $gitver in '' | *[!0-9' ']*) fail 1 'cannot read the git version' ;; esac
if [ "$gitmajor" -lt 2 ] || { [ "$gitmajor" -eq 2 ] && [ "$gitminor" -lt 38 ]; }; then
    fail 1 'needs git 2.38 or newer (wtctl itself needs 2.34.1)'
fi

# Full refs everywhere: a tag or another ref with the same short name must never be used.
branch_ref=refs/heads/$branch base_ref=refs/heads/$base

git_ rev-parse --verify --quiet "$branch_ref^{commit}" >/dev/null ||
    fail 21 "no such local branch: $branch"
git_ rev-parse --verify --quiet "$base_ref^{commit}" >/dev/null ||
    fail 21 "no such local branch: $base"

# The merge runs in the checkout, so it must be on the base, with nothing to lose.
current=$(git_ symbolic-ref --quiet HEAD) || fail 20 'the main checkout has a detached HEAD'
[ "$current" = "$base_ref" ] || fail 20 "the main checkout is on ${current#refs/heads/}, not on $base"
[ -z "$(git_ status --porcelain --untracked-files=all)" ] ||
    fail 20 'the main checkout is not clean: commit, stash or remove the changes first'

# An ignored file is invisible to "git status" but a merge overwrites it without a word. Refuse
# when a path the branch changes exists in the checkout as an ignored file.
difflist=$(mktemp "${TMPDIR:-/tmp}/wtctl-finish.XXXXXX") || fail 1 'cannot make a temporary file'
ignored_list=$(mktemp "${TMPDIR:-/tmp}/wtctl-finish.XXXXXX") || { rm -f -- "$difflist"; fail 1 'cannot make a temporary file'; }
trap 'rm -f -- "$difflist" "$ignored_list"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
git_ diff --no-renames --name-only -z "$base_ref...$branch_ref" >"$difflist" </dev/null ||
    fail 1 'git diff failed'
# Paths are NUL-separated; a newline inside a name cannot be handled line by line, so refuse.
[ "$(tr -d '\000' <"$difflist" | wc -l)" -eq 0 ] ||
    fail 20 'the branch changes a path with a newline in its name: a person merges it'
# check-ignore exits 0 (some ignored) or 1 (none); anything else (for example 128 when a
# directory of the checkout is a symbolic link) is an error, never "nothing is ignored".
ci_out=$(mktemp "${TMPDIR:-/tmp}/wtctl-finish.XXXXXX") || fail 1 'cannot make a temporary file'
ci_err=$(mktemp "${TMPDIR:-/tmp}/wtctl-finish.XXXXXX") || { rm -f -- "$ci_out"; fail 1 'cannot make a temporary file'; }
trap 'rm -f -- "$difflist" "$ignored_list" "$ci_out" "$ci_err"' EXIT
ci=0
git_ check-ignore -z --stdin <"$difflist" >"$ci_out" 2>"$ci_err" || ci=$?
case $ci in
    0 | 1) : ;;
    *) fail 1 "git check-ignore failed (exit $ci): $(head -n 1 "$ci_err")" ;;
esac
tr '\000' '\n' <"$ci_out" |
    while IFS= read -r changed; do
        if [ -e "$repo/$changed" ] || [ -L "$repo/$changed" ]; then
            printf '%s\n' "$changed"
        fi
    done >"$ignored_list"
[ ! -s "$ignored_list" ] ||
    fail 20 "an ignored file of the main checkout would be overwritten by the merge: $(head -n 1 "$ignored_list")"

# A merge that would conflict is left to a person, before the checkout is touched. merge-tree
# exits 1 for a conflict; any other failure is an error, not a conflict.
if ! git_ merge-base --is-ancestor "$base_ref" "$branch_ref" && ! git_ merge-base --is-ancestor "$branch_ref" "$base_ref"; then
    mt=0
    mt_err=$(git_ merge-tree --write-tree "$base_ref" "$branch_ref" 2>&1 >/dev/null </dev/null) || mt=$?
    case $mt in
        0) : ;;
        1) fail 21 "merging $branch into $base would conflict: a person resolves it" ;;
        *) fail 1 "git merge-tree failed (exit $mt): $mt_err" ;;
    esac
fi

# Fast-forward when possible, else a merge commit. --no-edit keeps it non-interactive; no
# --squash, no rebase, ever. A failure here leaves git's own message on stderr and the
# checkout as git left it: look at it before doing anything else.
git_ merge --no-edit "$branch_ref" >&2 </dev/null || fail 21 "git merge of $branch into $base failed"
git_ rev-parse HEAD
