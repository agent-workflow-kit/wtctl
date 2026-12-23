#!/bin/sh
# Merge a worktree's branch into its base with plain git, in the main checkout.
#
# usage   wtctl-finish.sh <main-checkout> <branch> <base>
#   <main-checkout>  the repository directory (the clone), not the worktree
#   <branch>         the worktree's branch (wtctl's default is wt/<name>)
#   <base>           the branch to merge into (the base the worktree was created for)
# stdout  the merged commit, one line.
# exit    0 merged (or already contained); 2 usage; 20 the main tree is not clean or is on
#         another branch; 21 the merge is not possible without a person (conflict, or a ref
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

git_() { git -C "$repo" "$@"; }

git_ rev-parse --verify --quiet "refs/heads/$branch^{commit}" >/dev/null ||
    fail 21 "no such local branch: $branch"
git_ rev-parse --verify --quiet "refs/heads/$base^{commit}" >/dev/null ||
    fail 21 "no such local branch: $base"

# The merge runs in the checkout, so it must be on the base, with nothing to lose.
current=$(git_ symbolic-ref --quiet --short HEAD) || fail 20 'the main checkout has a detached HEAD'
[ "$current" = "$base" ] || fail 20 "the main checkout is on $current, not on $base"
[ -z "$(git_ status --porcelain --untracked-files=all)" ] ||
    fail 20 'the main checkout is not clean: commit, stash or remove the changes first'

# A merge that would conflict is left to a person, before the checkout is touched.
if ! git_ merge-base --is-ancestor "$base" "$branch" && ! git_ merge-base --is-ancestor "$branch" "$base"; then
    git_ merge-tree --write-tree "$base" "$branch" >/dev/null 2>&1 </dev/null ||
        fail 21 "merging $branch into $base would conflict: a person resolves it"
fi

# Fast-forward when possible, else a merge commit. --no-edit keeps it non-interactive; no
# --squash, no rebase, ever. A failure here leaves git's own message on stderr and the
# checkout as git left it: look at it before doing anything else.
git_ merge --no-edit "$branch" >&2 </dev/null || fail 21 "git merge of $branch into $base failed"
git_ rev-parse HEAD
