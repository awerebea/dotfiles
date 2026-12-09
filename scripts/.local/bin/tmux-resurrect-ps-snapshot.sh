#!/usr/bin/env bash
# tmux-resurrect save command strategy: look up a pane's child commands in a
# process snapshot instead of running a full `ps` per pane.
#
# tmux-resurrect calls its save command strategy once per pane with the pane
# pid, and the stock `ps` strategy scans every process on the machine each
# time. With hundreds of panes that is hundreds of full scans. The caller
# (tmux-resurrect-save.sh) takes ONE snapshot (`ps -ao ppid=,args=`) and
# exports its path in TMUX_RESURRECT_PS_SNAPSHOT; this script then only
# filters that file. Without a snapshot it falls back to a live `ps`, so it
# also works when run on its own.
#
# Output matches the stock strategy: the arguments of every child of PANE_PID,
# one per line. Unlike the stock strategy the pid is matched exactly (the stock
# one matches any pid that merely starts with the same digits).
#
# Plugin callback, not a user command: its interface is fixed by
# tmux-resurrect (one argument, the pane pid), so it has no options.
#
# Usage: tmux-resurrect-ps-snapshot.sh PANE_PID

set -euo pipefail

pane_pid="${1:-}"
if [[ -z "$pane_pid" ]]; then
    exit 0
fi

snapshot="${TMUX_RESURRECT_PS_SNAPSHOT:-}"
if [[ -n "$snapshot" && -r "$snapshot" ]]; then
    input=("$snapshot")
else
    # Same process set as the stock strategy: -a skips session leaders, so
    # the shell itself is not listed, only what runs inside it
    snapshot_file="$(mktemp "${TMPDIR:-/tmp}/tmux-resurrect-ps.XXXXXX")"
    trap 'rm -f "$snapshot_file"' EXIT
    ps -ao ppid=,args= >"$snapshot_file"
    input=("$snapshot_file")
fi

awk -v pid="$pane_pid" '
    $1 == pid {
        sub(/^[ \t]*[0-9]+[ \t]*/, "")
        print
    }
' "${input[@]}"
