#!/bin/sh
# Create a worktree for a non-interactive caller (a hook, cron, CI).
#
# stdin   a JSON object: "name" (the worktree name) and optionally "cwd" (the repository
#         directory). Both are untrusted. Field names are those of the stand-in payloads in
#         payloads/; see docs/hooks.md for what is verified about a real caller.
# stdout  the absolute path of the new worktree, one line, and nothing else.
# stderr  on failure, one line: "wtctl: <code>: <message> (<reason>)".
# exit    0, or the exit code of wtctl (see "Exit codes" in docs/interface.md); 2 for a usage
#         error found here.
#
# Environment (all optional):
#   WTCTL_HOOK_CALLER      name used in the actor auto:<caller> and as the holder (default: hook)
#   WTCTL_HOOK_FROM_HEAD   set to 1 to start at the HEAD of the main checkout (--from-head)
#   WTCTL_HOOK_BASE        branch name to merge back into (--base); with WTCTL_HOOK_FROM_HEAD
#                          a detached HEAD needs it
#   WTCTL_HOOK_LEASE_WAIT  how long to wait for a held lease, e.g. 20s (default: 20s)
#   WTCTL_BIN              the wtctl command (default: wtctl)
set -eu

fail() { # fail <exit> <code> <message>
    printf 'wtctl: %s: %s\n' "$2" "$3" >&2
    exit "$1"
}

# Print one string member of the JSON object on stdin. Exit 3: not a JSON object; 4: the value
# holds a newline or NUL (which "$(...)" would silently trim); 5: the second argument is "must"
# and the member is present but not a non-empty string; 6: the value is not valid text (a lone
# surrogate escape such as \ud800 cannot be written out). An absent member prints nothing.
# The payload is data: it is only parsed, never run, and no value is spliced into code.
json_member() { # json_member <member> [must]
    python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        raise ValueError
except (ValueError, RecursionError):
    sys.exit(3)
if sys.argv[1] not in data:
    sys.exit(0)
value = data[sys.argv[1]]
if not isinstance(value, str) or (value == "" and sys.argv[2] == "must"):
    sys.exit(5 if sys.argv[2] == "must" else 0)
if "\n" in value or "\0" in value:
    sys.exit(4)
try:
    sys.stdout.write(value)
except UnicodeEncodeError:
    sys.exit(6)
' "$1" "${2:-}" 2>/dev/null
}

bad_member() { # bad_member <status> <member>
    case $1 in
        3) fail 2 usage 'the payload is not a JSON object' ;;
        4) fail 2 usage "the payload \"$2\" holds a newline or NUL" ;;
        6) fail 2 usage "the payload \"$2\" is not valid text" ;;
        *) fail 2 usage "the payload \"$2\" is not a non-empty string" ;;
    esac
}

caller=${WTCTL_HOOK_CALLER:-hook}
case $caller in
    '' | *[!A-Za-z0-9._@-]*) fail 2 usage 'WTCTL_HOOK_CALLER must match [A-Za-z0-9._@-]{1,64}' ;;
esac
[ "${#caller}" -le 64 ] || fail 2 usage 'WTCTL_HOOK_CALLER is longer than 64 characters'

wait=${WTCTL_HOOK_LEASE_WAIT:-20s}
case $wait in
    [1-9]*[smhdw]) : ;;
    *) fail 2 usage 'WTCTL_HOOK_LEASE_WAIT must be a duration such as 20s' ;;
esac
case ${wait%?} in *[!0-9]*) fail 2 usage 'WTCTL_HOOK_LEASE_WAIT must be a duration such as 20s' ;; esac

payload=$(cat) || fail 2 usage 'cannot read the payload'
name=$(printf '%s' "$payload" | json_member name) || bad_member $? name
cwd=$(printf '%s' "$payload" | json_member cwd must) || bad_member $? cwd

# wtctl's name grammar: ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ (checked here so a bad name never
# reaches a command line, and so the message is the same for every caller).
case $name in
    '' | [!A-Za-z0-9]* | *[!A-Za-z0-9._-]*) fail 2 usage 'the payload "name" is missing or not a valid worktree name' ;;
esac
[ "${#name}" -le 64 ] || fail 2 usage 'the payload "name" is longer than 64 characters'

if [ -n "$cwd" ]; then
    case $cwd in
        /*) : ;;
        *) fail 2 usage 'the payload "cwd" is not an absolute path' ;;
    esac
    cd -- "$cwd" 2>/dev/null || fail 10 not_found 'the payload "cwd" is not a directory'
fi

start=
if [ "${WTCTL_HOOK_FROM_HEAD:-}" = 1 ]; then
    start=--from-head
fi
base=${WTCTL_HOOK_BASE:-}
if [ -n "$base" ]; then
    case $base in
        [!A-Za-z0-9]* | *[!A-Za-z0-9._/-]*) fail 2 usage 'WTCTL_HOOK_BASE is not a plain branch name' ;;
    esac
fi

errfile=$(mktemp "${TMPDIR:-/tmp}/wtctl-create.XXXXXX") || fail 1 internal 'cannot make a temporary file'
trap 'rm -f -- "$errfile"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP

# --no-bootstrap: the commit was not written by the caller, so no project command runs.
# Every optional flag is added by "set --" so that nothing is word-split.
set -- create --here --name "$name" --holder "$caller" --actor "auto:$caller" \
    --lease-wait "$wait" --no-bootstrap
[ -z "$start" ] || set -- "$@" --from-head
[ -z "$base" ] || set -- "$@" --base "$base"

status=0
out=$("${WTCTL_BIN:-wtctl}" "$@" 2>"$errfile" </dev/null) || status=$?

if [ "$status" -ne 0 ]; then
    # Empty stdout, whatever wtctl printed. After exit 12 wtctl may have kept a worktree and
    # printed its path; this script drops it (read it from "wtctl list").
    line=$(head -n 1 "$errfile")
    case $line in
        'wtctl: '*) printf '%s\n' "$line" >&2 ;;
        *) printf 'wtctl: error: create ended with exit %s and no error line\n' "$status" >&2 ;;
    esac
    exit "$status"
fi

# Success is exactly one line: an absolute path.
case $out in
    /*) : ;;
    *) fail 1 internal 'wtctl printed no absolute path' ;;
esac
case $out in
    *'
'*) fail 1 internal 'wtctl printed more than one line' ;;
esac
printf '%s\n' "$out"
