#!/usr/bin/env bash
# Guarded tmux-resurrect save, safe to run from tmux-continuum on a laptop.
#
# tmux-continuum starts a save whenever 15 minutes have passed since the last
# one, and sleep counts as time passed. With many panes a save takes minutes,
# so saves that are started by short dark wakes freeze when the Mac sleeps
# again and pile up, and all resume together on the next full wake. This
# wrapper makes that harmless:
#
#   - wake guard: skips the save for a grace period after a wake from sleep
#     (macOS kern.waketime) and moves continuum's next attempt to the end of
#     the grace period, so it is not postponed by a full interval
#   - single instance: a lock with the holder's pid; a live holder blocks new
#     saves, a dead one is taken over, one running longer than the timeout is
#     killed first
#   - timeout: a save that runs longer than the timeout (wall clock, so time
#     spent asleep counts) is killed together with its child processes
#   - one process snapshot per save, shared with tmux-resurrect-ps-snapshot.sh
#     through TMUX_RESURRECT_PS_SNAPSHOT, instead of one full `ps` per pane
#
# Wire it up in tmux.conf.local (plugins are loaded before it, so this wins):
#   set -g @resurrect-save-script-path "$HOME/.local/bin/tmux-resurrect-save.sh"
#   set -g @resurrect-save-command-strategy snapshot
#
# Operands are passed through to the real save script (continuum passes
# `quiet`). Compatible with bash 3.2 (the macOS /bin/bash).

set -euo pipefail

# Canonical program name for the version output (GNU: a constant, never
# derived from $0); usage and error messages use the invoked name instead.
readonly PROG_NAME="tmux-resurrect-save"
readonly SCRIPT_NAME="${0##*/}"
# Semantic version: MAJOR for breaking CLI or behavior changes, MINOR for new
# features, PATCH for fixes. Bump it with every change to this script.
readonly VERSION="0.2.0"

# Short options that require a value (see expand_args)
readonly VALUE_OPTS="wtsL"
# Long options that require a value given as a separate argument
readonly -a LONG_VALUE_OPTS=(--wake-grace --timeout --save-script --log-level)

readonly DEFAULT_LOG_LEVEL="warning"
readonly DEFAULT_WAKE_GRACE=300
readonly DEFAULT_TIMEOUT=120
readonly STRATEGY_NAME="snapshot"
readonly STRATEGY_SCRIPT="tmux-resurrect-ps-snapshot.sh"
# Fixed under /tmp (like continuum's own lock) so that every caller, whatever
# its TMPDIR, sees the same lock; the variable is for tests
LOCK_DIR="${TMUX_RESURRECT_SAVE_LOCK_DIR:-/tmp/tmux-resurrect-save-$(id -u).lock}"
readonly LOCK_DIR

log_rank=1

# Command line values (empty means "not set on the command line")
cli_wake_grace=""
cli_timeout=""
cli_save_script=""
cli_log_level=""
force="false"
verbose="false"
# Arrays are expanded with ${arr[@]+"${arr[@]}"}: bash < 4.4 treats an empty
# array as unset under `set -u`
declare -a operands=()
declare -a expanded=()

# Resolved settings and run state
wake_grace=""
timeout_secs=""
save_script=""
tmp_dir=""
lock_held="false"

usage() {
    cat <<EOF
${PROG_NAME} ${VERSION}
Run tmux-resurrect's save guarded against sleep/wake pile-ups.

Usage: ${SCRIPT_NAME} [OPTIONS] [--] [SAVE_ARG...]

SAVE_ARG operands are passed to the real save script (continuum passes 'quiet').

Options:
  -f, --force         Ignore the wake guard (for a manual save); the lock and
                      the timeout still apply
  -w, --wake-grace SECONDS
                      Skip saves for this long after a wake from sleep, 0 to
                      disable (env: TMUX_RESURRECT_SAVE_WAKE_GRACE, default: ${DEFAULT_WAKE_GRACE})
  -t, --timeout SECONDS
                      Kill a save that runs longer than this
                      (env: TMUX_RESURRECT_SAVE_TIMEOUT, default: ${DEFAULT_TIMEOUT})
  -s, --save-script FILE
                      The real tmux-resurrect save script
                      (env: TMUX_RESURRECT_SAVE_SCRIPT, default: the plugin's
                      scripts/save.sh under \$TMUX_PLUGIN_MANAGER_PATH or ~/.tmux/plugins)
  -L, --log-level LEVEL
                      What to log on stderr: error, warning, info or debug
                      (env: TMUX_RESURRECT_SAVE_LOG_LEVEL, default: ${DEFAULT_LOG_LEVEL})
  -v, --verbose       Same as --log-level info (unless a more detailed level is set)
  -h, --help          Show this help and exit
      --version       Show the version and exit

Precedence: command line > environment > default. There is no config file:
the settings are set once in the tmux configuration or the environment.

Exit status: 0 saved or deliberately skipped, 1 error, 124 save timed out,
otherwise the exit status of the save script.
EOF
}

# Rank of a log level name (error 0, warning 1, info 2, debug 3), empty when
# the name is not a level
level_rank() {
    case "$1" in
        error) printf '0' ;;
        warning) printf '1' ;;
        info) printf '2' ;;
        debug) printf '3' ;;
    esac
}

log_msg() {
    local level="$1"
    shift
    if (($(level_rank "$level") <= log_rank)); then
        printf '%s: %s\n' "$SCRIPT_NAME" "$*" >&2
    fi
}

log_info() {
    log_msg info "$*"
}

log_debug() {
    log_msg debug "$*"
}

warn() {
    log_msg warning "Warning: $*"
}

die() {
    printf '%s: Error: %s\n' "$SCRIPT_NAME" "$*" >&2
    exit 1
}

set_log_level() {
    local rank
    rank="$(level_rank "$1")"
    [[ -n "$rank" ]] || die "Invalid log level: '$1' (use error, warning, info or debug)"
    log_rank="$rank"
}

print_version() {
    printf '%s %s\n' "$PROG_NAME" "$VERSION"
}

is_long_value_opt() {
    local opt
    for opt in "${LONG_VALUE_OPTS[@]}"; do
        if [[ "$1" == "$opt" ]]; then
            return 0
        fi
    done
    return 1
}

# Normalize the command line into one token per option: squashed short
# options are split (`-fv` -> `-f -v`, `-w60` -> `-w 60`). Arguments after
# `--` and values of value-taking options are left untouched.
expand_args() {
    local arg chars c i take_value="false"
    expanded=()
    while (($# > 0)); do
        arg="$1"
        shift
        if [[ "$take_value" == "true" ]]; then
            expanded+=("$arg")
            take_value="false"
            continue
        fi
        case "$arg" in
            --)
                expanded+=("$arg" ${@+"$@"})
                break
                ;;
            --*)
                expanded+=("$arg")
                if is_long_value_opt "$arg"; then
                    take_value="true"
                fi
                ;;
            -?*)
                chars="${arg#-}"
                for ((i = 0; i < ${#chars}; i++)); do
                    c="${chars:i:1}"
                    expanded+=("-${c}")
                    if [[ "$VALUE_OPTS" == *"$c"* ]]; then
                        if ((i + 1 < ${#chars})); then
                            expanded+=("${chars:i+1}")
                        else
                            take_value="true"
                        fi
                        break
                    fi
                done
                ;;
            *)
                expanded+=("$arg")
                ;;
        esac
    done
}

# Set opt_value and opt_shift (number of arguments consumed) for the
# value-taking option in $1. Only long options accept `=` (GNU rules), so
# `-w=x` gives the value `=x`.
take_value() {
    if [[ "$1" == --*=* ]]; then
        opt_value="${1#*=}"
        opt_shift=1
    elif (($# >= 2)); then
        opt_value="$2"
        opt_shift=2
    else
        die "Option '${1}' requires a value"
    fi
    [[ -n "$opt_value" ]] || die "Option '${1%%=*}' requires a non-empty value"
}

parse_args() {
    if (($# == 0)); then
        return 0
    fi
    expand_args "$@"
    set -- ${expanded[@]+"${expanded[@]}"}

    local opt_value opt_shift
    while (($# > 0)); do
        case "$1" in
            -h | --help)
                usage
                exit 0
                ;;
            --version)
                print_version
                exit 0
                ;;
            -w | --wake-grace | --wake-grace=*)
                take_value "$@"
                shift "$opt_shift"
                cli_wake_grace="$opt_value"
                continue
                ;;
            -t | --timeout | --timeout=*)
                take_value "$@"
                shift "$opt_shift"
                cli_timeout="$opt_value"
                continue
                ;;
            -s | --save-script | --save-script=*)
                take_value "$@"
                shift "$opt_shift"
                cli_save_script="$opt_value"
                continue
                ;;
            -L | --log-level | --log-level=*)
                take_value "$@"
                shift "$opt_shift"
                cli_log_level="$opt_value"
                continue
                ;;
            -f | --force) force="true" ;;
            -v | --verbose) verbose="true" ;;
            --)
                shift
                operands+=(${@+"$@"})
                break
                ;;
            -*) die "Unknown option: $1 (see '${SCRIPT_NAME} --help')" ;;
            *) operands+=("$1") ;;
        esac
        shift
    done
}

require_seconds() {
    [[ "$2" =~ ^[0-9]+$ ]] || die "Invalid ${1}: '$2' (use a number of seconds)"
}

# Release the lock only when this process took it
release_lock() {
    if [[ "$lock_held" == "true" ]]; then
        rm -rf "$LOCK_DIR"
        lock_held="false"
    fi
}

cleanup() {
    if [[ -n "$tmp_dir" ]]; then
        rm -rf "$tmp_dir"
    fi
    release_lock
}

# Stop, then terminate, a process and everything below it. The process is
# frozen first so that it cannot start new children while the tree is walked.
kill_tree() {
    local pid="$1" child
    kill -STOP "$pid" 2>/dev/null || return 0
    while IFS= read -r child; do
        kill_tree "$child"
    done < <(pgrep -P "$pid" 2>/dev/null || true)
    kill -TERM "$pid" 2>/dev/null || true
    kill -CONT "$pid" 2>/dev/null || true
}

# Epoch seconds of the last wake from sleep (macOS), empty when unknown
last_wake() {
    local out
    out="$(sysctl -n kern.waketime 2>/dev/null)" || return 0
    if [[ "$out" =~ sec\ =\ ([0-9]+) ]]; then
        printf '%s' "${BASH_REMATCH[1]}"
    fi
}

# Move continuum's "last save" stamp so that its next attempt happens in
# $1 seconds instead of a full interval from now
retry_in() {
    local remaining="$1" interval now
    interval="$(tmux show-option -gqv @continuum-save-interval 2>/dev/null || true)"
    if [[ ! "$interval" =~ ^[0-9]+$ ]] || ((interval == 0)); then
        return 0
    fi
    now="$(date +%s)"
    tmux set-option -gq @continuum-save-last-timestamp "$((now - interval * 60 + remaining))" 2>/dev/null || true
    log_debug "continuum will try again in ${remaining}s"
}

# Return 0 when the save should be skipped because the Mac woke up recently
skip_for_wake() {
    local woke now age
    ((wake_grace > 0)) || return 1
    woke="$(last_wake)"
    [[ -n "$woke" ]] || return 1
    now="$(date +%s)"
    age=$((now - woke))
    if ((age >= 0 && age < wake_grace)); then
        log_info "woke ${age}s ago (grace ${wake_grace}s), skipping the save"
        retry_in "$((wake_grace - age))"
        return 0
    fi
    return 1
}

# Take the single-instance lock. Return 1 when a live save holds it.
acquire_lock() {
    local holder="" started=0 now
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        # The pid file appears just after the directory: give a racing
        # holder a moment before calling the lock stale
        for _ in 1 2 3; do
            holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
            [[ -n "$holder" ]] && break
            sleep 1
        done
        started="$(cat "$LOCK_DIR/started" 2>/dev/null || echo 0)"
        now="$(date +%s)"
        if [[ "$holder" =~ ^[0-9]+$ ]] && kill -0 "$holder" 2>/dev/null; then
            if ((now - started <= timeout_secs)); then
                log_info "a save is already running (pid ${holder}), skipping"
                return 1
            fi
            warn "save pid ${holder} ran longer than ${timeout_secs}s, killing it"
            kill_tree "$holder"
        else
            log_debug "taking over a stale lock (holder '${holder}')"
        fi
        rm -rf "$LOCK_DIR"
        mkdir "$LOCK_DIR" 2>/dev/null || {
            log_info "lost the race for the lock, skipping"
            return 1
        }
    fi
    lock_held="true"
    printf '%s\n' "$$" >"${LOCK_DIR}/pid"
    date +%s >"${LOCK_DIR}/started"
}

# Make the snapshot strategy visible to tmux-resurrect, which only looks for
# strategies in its own save_command_strategies directory. Without the link
# tmux-resurrect falls back to its stock `ps` strategy.
ensure_strategy_link() {
    local script_dir target strategies_dir link
    script_dir="$(cd "${0%/*}" && pwd)"
    target="${script_dir}/${STRATEGY_SCRIPT}"
    strategies_dir="$(dirname "$(dirname "$save_script")")/save_command_strategies"
    link="${strategies_dir}/${STRATEGY_NAME}.sh"
    if [[ ! -d "$strategies_dir" || ! -x "$target" ]]; then
        log_debug "no strategy link made (strategies dir or ${target} missing)"
        return 0
    fi
    if [[ "$(readlink "$link" 2>/dev/null || true)" != "$target" ]]; then
        log_info "linking ${link} -> ${target}"
        ln -sfn "$target" "$link" || warn "could not create ${link}"
    fi
}

take_snapshot() {
    if ps -ao ppid=,args= >"${tmp_dir}/ps" 2>/dev/null; then
        export TMUX_RESURRECT_PS_SNAPSHOT="${tmp_dir}/ps"
        log_debug "process snapshot: $(wc -l <"${tmp_dir}/ps" | tr -d ' ') lines"
    else
        warn "could not take a process snapshot, the save will scan per pane"
    fi
}

# Run the save script in the background and kill it when it outlives the
# timeout; the elapsed time is wall clock, so time spent asleep counts
run_save() {
    local started pid rc=0
    started="$(date +%s)"
    log_info "running ${save_script}"
    "$save_script" ${operands[@]+"${operands[@]}"} &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        if (($(date +%s) - started > timeout_secs)); then
            warn "save exceeded ${timeout_secs}s, killing it"
            kill_tree "$pid"
            wait "$pid" 2>/dev/null || true
            return 124
        fi
        sleep 1
    done
    wait "$pid" || rc=$?
    log_info "save finished in $(($(date +%s) - started))s with status ${rc}"
    return "$rc"
}

main() {
    parse_args "$@"

    # Precedence: command line > environment > default; -v means at least info
    local level="${cli_log_level:-${TMUX_RESURRECT_SAVE_LOG_LEVEL:-$DEFAULT_LOG_LEVEL}}"
    if [[ "$verbose" == "true" ]]; then
        local rank
        rank="$(level_rank "$level")"
        if [[ -z "$rank" || "$rank" -lt 2 ]]; then
            level="info"
        fi
    fi
    set_log_level "$level"

    wake_grace="${cli_wake_grace:-${TMUX_RESURRECT_SAVE_WAKE_GRACE:-$DEFAULT_WAKE_GRACE}}"
    timeout_secs="${cli_timeout:-${TMUX_RESURRECT_SAVE_TIMEOUT:-$DEFAULT_TIMEOUT}}"
    save_script="${cli_save_script:-${TMUX_RESURRECT_SAVE_SCRIPT:-${TMUX_PLUGIN_MANAGER_PATH:-$HOME/.tmux/plugins}/tmux-resurrect/scripts/save.sh}}"
    require_seconds "wake grace" "$wake_grace"
    require_seconds "timeout" "$timeout_secs"
    ((timeout_secs > 0)) || die "Invalid timeout: '0' (must be greater than 0)"
    [[ -x "$save_script" ]] || die "Save script is not executable: ${save_script}"
    log_debug "wake grace ${wake_grace}s, timeout ${timeout_secs}s, save script ${save_script}"

    local dep
    for dep in tmux ps awk pgrep; do
        command -v "$dep" >/dev/null 2>&1 || die "'${dep}' is required but not installed"
    done

    if [[ "$force" != "true" ]] && skip_for_wake; then
        exit 0
    fi

    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    acquire_lock || exit 0
    tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/tmux-resurrect-save.XXXXXX")"
    ensure_strategy_link
    take_snapshot
    run_save
}

main "$@"
