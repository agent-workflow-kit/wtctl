#!/bin/sh
# Remove a worktree for a non-interactive caller and report one outcome class.
#
# stdin   a JSON object: "worktree_path" (the absolute path of the worktree). Untrusted.
# stdout  exactly one word, the outcome: removed, refused_unmerged, refused_in_use,
#         refused_other, busy or error (docs/interface.md, Hook contract).
# stderr  on any outcome but removed, one line: "wtctl: <code>: <message> (<reason>)".
# exit    0 only for removed; otherwise the exit code of wtctl (20 for the three refusals, 12
#         for busy), or 1 when wtctl ended without a usable answer or exited 0 with an
#         outcome other than removed (fail closed); 2 for a usage error here.
#
# The script runs wtctl once and never retries. A refusal is an answer, not a transient error:
#   refused_unmerged  merge the branch with git (see wtctl-finish.sh) and run this script
#                     once more, or stop and report
#   refused_in_use    wait, release, commit or clean, or ask a person; dirty and teardown do
#                     not clear by themselves
#   refused_other     a person decides
#   busy              another process holds a lease: run it again later
#   error             read stderr
# Nothing here overrides a refusal: there is no --force, and the actor is always auto:.
# in_use is never overridable; do not kill processes by name to clear it.
#
# Environment (all optional):
#   WTCTL_HOOK_CALLER      name used in the actor auto:<caller> and as the holder; use the same
#                          value as the create script (default: hook)
#   WTCTL_HOOK_WAIT_IDLE   remove --wait-idle, at most 10m (default: 10s)
#   WTCTL_HOOK_LEASE_WAIT  how long to wait for a held lease (default: 20s)
#   WTCTL_BIN              the wtctl command (default: wtctl)
set -eu

fail() { # fail <exit> <outcome> <code> <message>
    printf '%s\n' "$2"
    printf 'wtctl: %s: %s\n' "$3" "$4" >&2
    exit "$1"
}

duration() { # duration <value>: DURATION is ^[1-9][0-9]*[smhdw]$
    case $1 in
        [1-9]*[smhdw]) : ;;
        *) return 1 ;;
    esac
    case ${1%?} in *[!0-9]*) return 1 ;; esac
}

caller=${WTCTL_HOOK_CALLER:-hook}
case $caller in
    '' | *[!A-Za-z0-9._@-]*) fail 2 error usage 'WTCTL_HOOK_CALLER must match [A-Za-z0-9._@-]{1,64}' ;;
esac
[ "${#caller}" -le 64 ] || fail 2 error usage 'WTCTL_HOOK_CALLER is longer than 64 characters'
idle=${WTCTL_HOOK_WAIT_IDLE:-10s}
duration "$idle" || fail 2 error usage 'WTCTL_HOOK_WAIT_IDLE must be a duration such as 10s'
wait=${WTCTL_HOOK_LEASE_WAIT:-20s}
duration "$wait" || fail 2 error usage 'WTCTL_HOOK_LEASE_WAIT must be a duration such as 20s'

payload=$(cat) || fail 2 error usage 'cannot read the payload'
# The single-quoted text below is Python source (a comment in it mentions "$(...)"), not shell.
# shellcheck disable=SC2016
path=$(printf '%s' "$payload" | python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        raise ValueError
except (ValueError, RecursionError):
    sys.exit(3)
value = data.get(sys.argv[1])
if isinstance(value, str):
    # "$(...)" would trim a trailing newline: refuse a newline or NUL anywhere in the value
    if "\n" in value or "\0" in value:
        sys.exit(4)
    try:
        sys.stdout.write(value)
    except UnicodeEncodeError:
        sys.exit(6)
' worktree_path 2>/dev/null) || case $? in
    3) fail 2 error usage 'the payload is not a JSON object' ;;
    4) fail 2 error usage 'the payload "worktree_path" holds a newline or NUL' ;;
    6) fail 2 error usage 'the payload "worktree_path" is not valid text' ;;
    *) fail 2 error usage 'cannot parse the payload' ;;
esac

# An absolute path with no newline: a relative one could be read as an option or resolved
# against the wrong directory.
case $path in
    /*) : ;;
    *) fail 2 error usage 'the payload "worktree_path" is missing or not an absolute path' ;;
esac
case $path in
    *'
'*) fail 2 error usage 'the payload "worktree_path" holds a newline' ;;
esac

outfile=$(mktemp "${TMPDIR:-/tmp}/wtctl-remove.XXXXXX") || fail 1 error internal 'cannot make a temporary file'
errfile=$(mktemp "${TMPDIR:-/tmp}/wtctl-remove.XXXXXX") || fail 1 error internal 'cannot make a temporary file'
trap 'rm -f -- "$outfile" "$errfile"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP

status=0
"${WTCTL_BIN:-wtctl}" remove "$path" --holder "$caller" --actor "auto:$caller" --yes \
    --wait-idle "$idle" --lease-wait "$wait" --json >"$outfile" 2>"$errfile" </dev/null || status=$?

# The outcome member (of the success object, or of the error object) is the class; an absent or unknown one means error. Success is the exit
# code and the member together, so a stray "removed" next to a non-zero exit is still an error.
outcome=$(python3 -I -c '
import json, sys
KNOWN = {"removed", "refused_unmerged", "refused_in_use", "refused_other", "busy", "error"}
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
    # success: {"outcome": ...}; failure: {"error": {"outcome": ...}}
    holder = data.get("error", data) if isinstance(data, dict) else None
    value = holder.get("outcome") if isinstance(holder, dict) else None
except (OSError, ValueError, TypeError, RecursionError):
    value = None
# a non-string outcome (a list, a number) is "error", never a crash
sys.stdout.write(value if isinstance(value, str) and value in KNOWN else "error")
' "$outfile" 2>/dev/null) || outcome=error

if [ "$status" -eq 0 ] && [ "$outcome" = removed ]; then
    printf 'removed\n'
    exit 0
fi
[ "$outcome" != removed ] || outcome=error
[ "$status" -ne 0 ] || status=1

# One line, with control characters (escape sequences, NUL, DEL) removed before it is echoed.
line=$(head -n 1 "$errfile" | tr -d '\000-\037\177')
case $line in
    'wtctl: '*) : ;;
    *) line="wtctl: error: remove ended with exit $status and no error line" ;;
esac
printf '%s\n' "$outcome"
printf '%s\n' "$line" >&2
exit "$status"
