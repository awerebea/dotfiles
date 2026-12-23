#!/usr/bin/env python3
"""Update GitHub Actions in workflow files to their latest major versions.

Tracks a built-in list of actions (plus extra ones from -a/--action, the
environment or the config file), resolves the latest major version of each
from the GitHub tags API (every page, so the number of tags does not
matter), optionally caches the result with a TTL, and rewrites
`uses: owner/repo[/path]@vN[.N[.N]]` references, sub-actions included, in
workflow and composite action files. A version is only ever raised, never
lowered. Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import locale
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# Semantic version: MAJOR for breaking CLI or behavior changes, MINOR for new
# features, PATCH for fixes. Bump it with every change to this script.
__version__ = "3.2.0"

# Canonical program name for the version output (GNU: a constant, never
# derived from argv[0]); usage and error messages use the invoked name (PROG).
PROG_NAME = "update-actions"
PROG = Path(sys.argv[0]).name
# Short options that take a value. Used to enforce GNU rules that argparse does
# not: `-T=x` is rejected instead of silently meaning `-T x`.
SHORT_VALUE_OPTS = "TatKcL"

# Settings: environment variable names double as config file keys
ENV_CACHE = "UPDATE_ACTIONS_CACHE"
ENV_CACHE_TTL = "UPDATE_ACTIONS_CACHE_TTL"
ENV_CACHE_FILE = "UPDATE_ACTIONS_CACHE_FILE"
ENV_EXTRA = "UPDATE_ACTIONS_EXTRA"
ENV_LOG_LEVEL = "UPDATE_ACTIONS_LOG_LEVEL"
ENV_COLOR = "UPDATE_ACTIONS_COLOR"
ENV_API_URL = "UPDATE_ACTIONS_API_URL"
ENV_CONFIG = "UPDATE_ACTIONS_CONFIG"
ENV_TOKEN = "GITHUB_PAT"
ENV_TOKEN_FILE = f"FILE__{ENV_TOKEN}"
# Read from the environment only, after everything else (1.x and 2.x setups)
ENV_LEGACY_TOKEN = "GITHUB_TOKEN"
ENV_LEGACY_TOKEN_FILE = f"FILE__{ENV_LEGACY_TOKEN}"
CONFIG_KEYS = {
    ENV_CACHE,
    ENV_CACHE_TTL,
    ENV_CACHE_FILE,
    ENV_EXTRA,
    ENV_LOG_LEVEL,
    ENV_COLOR,
    ENV_API_URL,
    ENV_TOKEN,
    ENV_TOKEN_FILE,
}

# Actions that are always tracked; more can be added with -a/--action or
# UPDATE_ACTIONS_EXTRA
BUILTIN_ACTIONS = (
    "BrightMLS/github-action.deployment-config-selector",
    "BrightMLS/github-action.security-validation",
    "BrightMLS/github-action.slack-notification",
    "BrightMLS/github-action.terraform-action",
    "BrightMLS/github-action.terraform-code-validation",
    "actions/cache",
    "actions/checkout",
    "actions/download-artifact",
    "actions/setup-dotnet",
    "actions/setup-java",
    "actions/setup-node",
    "actions/setup-python",
    "actions/upload-artifact",
    "aws-actions/configure-aws-credentials",
    "dorny/test-reporter",
    "hashicorp/setup-terraform",
    "microsoft/setup-msbuild",
    "nuget/setup-nuget",
    "stefanzweifel/git-auto-commit-action",
    "terraform-linters/setup-tflint",
    "webfactory/ssh-agent",
)

DEFAULT_API_URL = "https://api.github.com"
# Tags per page, and the most pages read for one action: reaching the limit
# is an error, never a silently truncated result
PER_PAGE = 100
MAX_PAGES = 100
HTTP_TIMEOUT = 30
# Actions fetched at the same time
MAX_WORKERS = 8

ACTION_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TAG_RE = re.compile(r"v([0-9]+)(?:\.[0-9]+)*")
# A `uses:` reference with a version tag, optionally quoted, not followed by
# another tag character (v4-beta, v4.x are left alone)
USES_RE = re.compile(
    r"""(?P<prefix>uses:[ \t]*["']?)"""
    r"""(?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"""
    r"""(?P<sub>/[^@\s"']+)?"""
    r"""@(?P<version>v(?P<major>[0-9]+)(?:\.[0-9]+)*)"""
    r"""(?![A-Za-z0-9_.-])"""
)
NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
DURATION_RE = re.compile(r"([0-9]+)([smhd]?)")
DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
ACTION_FILES = ("action.yml", "action.yaml")
YAML_SUFFIXES = (".yml", ".yaml")

TRUE_VALUES = ("1", "true", "yes", "on")
FALSE_VALUES = ("0", "false", "no", "off")
COLOR_MODES = ("auto", "always", "never")
# --log-level: what the log messages on stderr include; every level also
# includes the more severe ones
LOG_LEVELS = ("error", "warning", "info", "debug")
DEFAULT_LOG_LEVEL = "warning"


log = logging.getLogger(PROG_NAME)


class AppError(Exception):
    """An expected failure, reported as 'Error: <message>' with exit code 1."""


class FetchError(Exception):
    """The latest version of one action could not be fetched."""


# --------------------------------------------------------------------------
# Terminal output: UTF-8 where the terminal supports it, ASCII otherwise.
# The source stays ASCII: non-ASCII characters are written as escapes, with
# the rendered character in a comment.
# --------------------------------------------------------------------------

BAR_FULL = "\u2588"  # full block (█)
BAR_EMPTY = "\u2591"  # light shade (░)
ARROW = "\u2192"  # right arrow (→)
CHECK = "\u2713"  # check mark (✓)


def unicode_ok(stream: Any = None) -> bool:
    """Whether the stream's encoding (the locale's when it has none) can show
    the characters this script draws."""
    stream = stream or sys.stderr
    encoding = getattr(stream, "encoding", None) or locale.getpreferredencoding(False)
    try:
        (BAR_FULL + BAR_EMPTY + ARROW + CHECK).encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def render_bar(share: float, unicode: bool, width: int) -> str:
    """A progress bar for a share from 0 to 1: whole blocks where the terminal
    can show them (no partial blocks), otherwise [====>   ] in ASCII."""
    whole = round(min(max(share, 0.0), 1.0) * width)
    if not unicode:
        head = ">" if 0 < whole < width else ""
        return f"[{'=' * whole}{head}{' ' * (width - whole - len(head))}]"
    return BAR_FULL * whole + BAR_EMPTY * (width - whole)


class StatusLine:
    """
    One progress line on stderr, drawn only in a terminal and at every log
    level: log messages start on a clean line and the line is drawn again
    after them.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tasks: dict[str, tuple[int, int]] = {}
        self.visible = False

    def update(self, label: str, done: int, total: int) -> None:
        with self.lock:
            self.tasks[label] = (done, total)
            self.draw()

    def finish(self, label: str) -> None:
        with self.lock:
            self.tasks.pop(label, None)
            self.draw()

    def render(self, columns: int) -> str:
        """The line for the running tasks, cut to the terminal width:
        bar, percentage, counters and what they count."""
        unicode = unicode_ok(sys.stderr)
        width = 20 if len(self.tasks) == 1 else 10
        parts = []
        for label, (done, total) in self.tasks.items():
            share = done / total if total else 1.0
            percent = int(share * 100)
            parts.append(f"{render_bar(share, unicode, width)} {percent}% {done}/{total} {label}")
        return "  ".join(parts)[: max(columns - 1, 1)]

    def draw(self) -> None:
        with self.lock:
            if not sys.stderr.isatty():
                return
            if not self.tasks:
                self.clear()
                return
            columns = shutil.get_terminal_size((80, 24)).columns
            sys.stderr.write(f"\r\033[K{self.render(columns)}")
            sys.stderr.flush()
            self.visible = True

    def clear(self) -> None:
        """Erase the line, so that other output starts on a clean one."""
        with self.lock:
            if self.visible:
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
                self.visible = False


STATUS = StatusLine()


class Progress:
    """A task of the status line: `with Progress(label, total) as bar:` and
    `bar.advance()` for every finished item, in the worker that finished it
    (not while reading ordered results, or one slow item freezes the count).
    The label says what is counted, e.g. 'actions checked'."""

    def __init__(self, label: str, total: int) -> None:
        self.label = label
        self.total = total
        self.done = 0

    def __enter__(self) -> Progress:
        STATUS.update(self.label, 0, self.total)
        return self

    def __exit__(self, *exc: object) -> None:
        STATUS.finish(self.label)

    def advance(self, count: int = 1) -> None:
        with STATUS.lock:
            self.done += count
            STATUS.update(self.label, self.done, self.total)


class StatusHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Log messages start on a clean line, and the status line is drawn again
    after them."""

    def emit(self, record: logging.LogRecord) -> None:
        with STATUS.lock:
            STATUS.clear()
            super().emit(record)
            STATUS.draw()


class MessageFormatter(logging.Formatter):
    """Plain messages; warnings start with 'Warning: '."""

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if record.levelno == logging.WARNING:
            return f"Warning: {message}"
        return message


def configure_logging(level: str) -> None:
    """Send log messages of the given level (see LOG_LEVELS) and above to stderr."""
    handler = StatusHandler(sys.stderr)
    handler.setFormatter(MessageFormatter("%(message)s"))
    log.handlers = [handler]
    log.propagate = False
    log.setLevel(level.upper())


@dataclass(frozen=True)
class Style:
    """Colors (empty unless colored output is on) and symbols (ASCII unless
    stdout can show UTF-8) of the reports on stdout."""

    bold: str = ""
    dim: str = ""
    red: str = ""
    green: str = ""
    yellow: str = ""
    cyan: str = ""
    blue: str = ""
    reset: str = ""
    arrow: str = "->"
    check: str = ""


def make_style(color: bool, unicode: bool) -> Style:
    symbols = {"arrow": ARROW, "check": f"{CHECK} "} if unicode else {}
    if not color:
        return Style(**symbols)
    return Style(
        bold="\033[1m",
        dim="\033[2m",
        red="\033[0;31m",
        green="\033[0;32m",
        yellow="\033[1;33m",
        cyan="\033[0;36m",
        blue="\033[0;34m",
        reset="\033[0m",
        **symbols,
    )


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / PROG_NAME / f"{PROG_NAME}.conf"


def default_cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / PROG_NAME / "versions.json"


EPILOG = f"""\
Settings (environment variable or config file key, same name):
  {ENV_CACHE}       true or false (update: -l/--cache, --no-cache)
  {ENV_CACHE_TTL}   see -T/--cache-ttl
  {ENV_CACHE_FILE}  default: ${{XDG_CACHE_HOME:-~/.cache}}/{PROG_NAME}/versions.json
  {ENV_EXTRA}       extra actions, separated by commas or spaces
  {ENV_LOG_LEVEL}   see -L/--log-level
  {ENV_COLOR}       see --color
  {ENV_API_URL}     GitHub API URL (default: {DEFAULT_API_URL})
  {ENV_TOKEN_FILE}           path of a file holding the GitHub token
  {ENV_TOKEN}                 the GitHub token

Precedence: command line > environment > config file > default.
Token: -K/--token-file or -t/--token > {ENV_TOKEN_FILE} > {ENV_TOKEN}
(environment, then config file) > {ENV_LEGACY_TOKEN_FILE} > {ENV_LEGACY_TOKEN}
(environment only, a fallback). Without a token the API is used
anonymously (60 requests per hour).

Config file: {ENV_CONFIG} or -c/--config, default
${{XDG_CONFIG_HOME:-~/.config}}/{PROG_NAME}/{PROG_NAME}.conf (KEY=VALUE lines).

Examples:
  {PROG} update
  {PROG} update -l ../repo1 ../repo2/.github/workflows
  {PROG} update -n src/app
  {PROG} fetch -K ~/.config/pr-manager/github_token
  gh auth token | {PROG} fetch -K -
  {PROG} list -T 12h
  {PROG} config
  {PROG} update -l src/app --show-config
"""


def build_parser() -> argparse.ArgumentParser:
    # Options shared by all commands, accepted after the command name
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument(
        "-T",
        "--cache-ttl",
        metavar="DURATION",
        help=(
            "how long a cached version stays valid: a number with an optional unit "
            "s, m, h or d (a bare number is seconds), e.g. 30m, 12h, 1d; 0 or 'never' "
            f"means it never expires (env: {ENV_CACHE_TTL}, default: 0)"
        ),
    )
    common.add_argument(
        "-a",
        "--action",
        dest="actions",
        action="append",
        metavar="OWNER/REPO",
        help=(
            "track an extra action; repeatable, also comma-separated. Replaces "
            f"{ENV_EXTRA} from the environment or the config file for this run"
        ),
    )
    token = common.add_mutually_exclusive_group()
    token.add_argument(
        "-K",
        "--token-file",
        metavar="FILE",
        help="read the GitHub token from FILE ('-' = stdin)",
    )
    token.add_argument(
        "-t",
        "--token",
        metavar="TOKEN",
        help=(
            "GitHub token. Deprecated: visible in 'ps' and the shell history; "
            f"prefer -K/--token-file or {ENV_TOKEN}"
        ),
    )
    common.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help=f"config file (env: {ENV_CONFIG}, default: {default_config_path()})",
    )
    common.add_argument(
        "-L",
        "--log-level",
        choices=LOG_LEVELS,
        metavar="LEVEL",
        help=(
            f"what to log on stderr: {', '.join(LOG_LEVELS)} "
            f"(env: {ENV_LOG_LEVEL}, default: {DEFAULT_LOG_LEVEL})"
        ),
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="same as --log-level info (unless a more detailed level is set)",
    )
    common.add_argument(
        "--color",
        choices=COLOR_MODES,
        metavar="WHEN",
        help=f"colored output: auto, always or never (env: {ENV_COLOR}, default: auto; "
        "NO_COLOR is honored)",
    )
    common.add_argument(
        "--version",
        action="version",
        version=f"{PROG_NAME} {__version__}",
        help="show the version and exit",
    )

    # --show-config, for the commands that do the work (`config` always
    # shows the settings)
    show = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    show.add_argument(
        "--show-config",
        dest="show_config",
        action="store_true",
        help=(
            "show the settings this command line resolves to and where each one "
            "comes from, then exit; nothing is contacted or changed"
        ),
    )

    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Update GitHub Actions in workflow files to their latest major versions."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROG_NAME} {__version__}",
        help="show the version and exit",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    update = commands.add_parser(
        "update",
        parents=[common, show],
        allow_abbrev=False,
        help="update the workflow files of repositories",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Update the workflow and composite action files of the repositories or\n"
            "single files given as PATH (default: .). A directory is used when it has\n"
            ".github/workflows or an action.yml; a .github or .github/workflows\n"
            "directory stands for its repository; any other directory stands for the\n"
            "root of the git repository it is in. Only the tracked actions used in\n"
            "those files are looked up."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    update.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="show what would change without writing",
    )
    update.add_argument(
        "-l",
        "--cache",
        "--local",
        dest="cache",
        action="store_true",
        default=None,
        help=f"use the version cache; --local is an alias (env: {ENV_CACHE}, default: false)",
    )
    update.add_argument(
        "--no-cache",
        dest="cache",
        action="store_false",
        default=None,
        help="do not use the version cache",
    )
    update.add_argument("paths", nargs="*", metavar="PATH", help="repository, directory or file")

    # Like `git fetch`: get the latest versions into the cache, change no
    # repository; `update` applies them
    fetch = commands.add_parser(
        "fetch",
        parents=[common, show],
        allow_abbrev=False,
        help="fetch the latest versions into the cache",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Fetch the latest version of every tracked action (or of the ones given)\n"
            "and write the cache, ignoring the TTL, then report what changed.\n"
            "Changes no repository."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fetch.add_argument("fetch_actions", nargs="*", metavar="ACTION", help="tracked action")

    commands.add_parser(
        "list",
        parents=[common, show],
        allow_abbrev=False,
        help="show the cached versions",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Show the tracked actions with their cached version, fetch time and\n"
            "whether the entry has expired. Makes no API calls."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands.add_parser(
        "config",
        parents=[common],
        allow_abbrev=False,
        help="show the settings and where each one comes from",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Show every setting a run would use, including those only some commands\n"
            "use, and where each one comes from (command line, environment, config\n"
            "file with its line number, or default), then the token source, the\n"
            "cache and the tracked actions. Nothing is contacted or changed. Append\n"
            "--show-config to update, fetch or list to check a whole command line."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands.add_parser("version", help="show the version and exit")
    commands.add_parser("help", help="show this help and exit")
    return parser


def reject_short_equals(argv: Sequence[str]) -> None:
    """Reject `-T=value`: under GNU rules only long options take `=`."""
    take_value = False
    for arg in argv:
        if arg == "--":
            return
        if take_value:
            take_value = False
            continue
        if not arg.startswith("-") or arg.startswith("--") or arg == "-":
            continue
        chars = arg[1:]
        for i, char in enumerate(chars):
            if char in SHORT_VALUE_OPTS:
                rest = chars[i + 1 :]
                if rest.startswith("="):
                    raise AppError(
                        f"'-{char}=...' is not supported; use '-{char} VALUE', "
                        f"'-{char}VALUE' or the long form with '='"
                    )
                take_value = not rest
                break


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def expand_tilde(value: str) -> str:
    if value == "~" or value.startswith("~/"):
        return str(Path.home()) + value[1:]
    return value


def load_config(path: Path, explicit: bool, lines: dict[str, int] | None = None) -> dict[str, str]:
    """
    Read a KEY=VALUE config file as data (it is never executed).

    Blank lines and `#` comments are skipped, an `export ` prefix is allowed,
    one layer of matching quotes is removed, a leading `~/` is expanded and
    unknown keys are warned about. An explicitly given file must exist.
    `lines`, when given, receives the line number of each known key.
    """
    if not path.exists():
        if explicit:
            raise AppError(f"Config file not found: {path}")
        log.debug("No config file at %s", path)
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AppError(f"Cannot read config file {path}: {exc.strerror}") from exc
    log.info("Config file: %s", path)
    config: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^export\s+", "", line)
        key, sep, value = line.partition("=")
        if not sep:
            raise AppError(f"Malformed line {number} in {path}: expected KEY=VALUE")
        key, value = key.strip(), value.strip()
        if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        if key not in CONFIG_KEYS:
            log.warning("Unknown key '%s' on line %d of %s", key, number, path)
            continue
        config[key] = expand_tilde(value)
        if lines is not None:
            lines[key] = number
    return config


def resolve(cli: str | None, env_name: str, config: dict[str, str], default: str = "") -> str:
    """Precedence: command line > environment > config file > default."""
    for value in (cli, os.environ.get(env_name), config.get(env_name)):
        if value:
            return value
    return default


def parse_bool(value: str, name: str) -> bool:
    lowered = value.lower()
    if lowered in TRUE_VALUES:
        return True
    if lowered in FALSE_VALUES:
        return False
    raise AppError(f"Invalid value for {name}: '{value}' (use true or false)")


def parse_duration(value: str, name: str) -> int:
    """Seconds of N[s|m|h|d] (a bare number is seconds); 0 or 'never' is 0,
    meaning no expiry."""
    lowered = value.strip().lower()
    if lowered == "never":
        return 0
    match = DURATION_RE.fullmatch(lowered)
    if not match:
        raise AppError(
            f"Invalid value for {name}: '{value}' (use a number with an optional unit "
            "s, m, h or d, e.g. 12h, or 0/never)"
        )
    return int(match.group(1)) * DURATION_UNITS[match.group(2)]


def format_duration(seconds: int) -> str:
    """A number of seconds in the largest whole unit (12h, 90m, 1d)."""
    if seconds == 0:
        return "never expires"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def split_actions(values: Iterable[str]) -> list[str]:
    """Action names from values separated by commas or whitespace (action
    names hold neither)."""
    return [part for value in values for part in re.split(r"[,\s]+", value) if part]


@dataclass(frozen=True)
class Settings:
    cache: bool
    cache_ttl: int
    cache_file: Path
    color: bool
    api_url: str
    # Tracked actions, built-in first, as written; and by lower-case name
    tracked: tuple[str, ...]
    tracked_lc: dict[str, str]
    extra_count: int
    config: dict[str, str]


def config_location(args: argparse.Namespace) -> tuple[Path, bool]:
    """The config file and whether it was given explicitly (-c/--config or
    UPDATE_ACTIONS_CONFIG; an explicit file must exist)."""
    explicit = args.config or os.environ.get(ENV_CONFIG)
    if explicit:
        return Path(expand_tilde(explicit)), True
    return default_config_path(), False


def resolve_settings(args: argparse.Namespace) -> Settings:
    """Read the config file, configure logging and resolve every setting."""
    # The log level is applied before the config file is read (so its
    # messages honor -L and the environment) and again after
    early = args.log_level or os.environ.get(ENV_LOG_LEVEL) or DEFAULT_LOG_LEVEL
    configure_logging(early if early in LOG_LEVELS else DEFAULT_LOG_LEVEL)

    config_file, explicit = config_location(args)
    config = load_config(config_file, explicit)

    level = resolve(args.log_level, ENV_LOG_LEVEL, config, DEFAULT_LOG_LEVEL)
    if level not in LOG_LEVELS:
        raise AppError(f"Invalid log level: '{level}' (use {', '.join(LOG_LEVELS)})")
    if args.verbose and LOG_LEVELS.index(level) < LOG_LEVELS.index("info"):
        level = "info"
    configure_logging(level)

    cli_cache = getattr(args, "cache", None)
    cache = (
        cli_cache
        if cli_cache is not None
        else parse_bool(resolve(None, ENV_CACHE, config, "false"), "cache")
    )
    ttl = parse_duration(resolve(args.cache_ttl, ENV_CACHE_TTL, config, "0"), "cache TTL")
    cache_file = Path(
        expand_tilde(resolve(None, ENV_CACHE_FILE, config, str(default_cache_path())))
    )

    mode = resolve(args.color, ENV_COLOR, config, "auto")
    if mode not in COLOR_MODES:
        raise AppError(f"Invalid color mode: '{mode}' (use auto, always or never)")
    color = mode == "always" or (
        mode == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    )

    api_url = resolve(None, ENV_API_URL, config, DEFAULT_API_URL).rstrip("/")

    extras = (
        split_actions(args.actions)
        if args.actions
        else split_actions([resolve(None, ENV_EXTRA, config)])
    )
    tracked: list[str] = []
    tracked_lc: dict[str, str] = {}
    for action in (*BUILTIN_ACTIONS, *extras):
        if not ACTION_RE.fullmatch(action):
            raise AppError(f"Invalid action name: '{action}' (expected OWNER/REPO)")
        if action.lower() not in tracked_lc:
            tracked.append(action)
            tracked_lc[action.lower()] = action

    settings = Settings(
        cache=cache,
        cache_ttl=ttl,
        cache_file=cache_file,
        color=color,
        api_url=api_url,
        tracked=tuple(tracked),
        tracked_lc=tracked_lc,
        extra_count=len(extras),
        config=config,
    )
    log.info(
        "Cache file: %s (TTL: %s, used by update: %s)",
        cache_file,
        format_duration(ttl),
        str(cache).lower(),
    )
    log.info("Tracked actions: %d (%d extra)", len(tracked), len(extras))
    return settings


def read_secret_file(path: str, label: str) -> str:
    """The secret in file `path` ('-' = stdin), whitespace removed."""
    if path == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(expand_tilde(path)).read_text(encoding="utf-8")
        except OSError as exc:
            raise AppError(f"Cannot read {label} file {path}: {exc.strerror}") from exc
    secret = "".join(text.split())
    if not secret:
        raise AppError(f"Empty {label} in: {path}")
    return secret


def resolve_token(args: argparse.Namespace, config: dict[str, str]) -> str:
    """
    The GitHub token, or '' to use the API anonymously.

    Precedence: -K/--token-file or -t/--token > FILE__GITHUB_PAT > GITHUB_PAT
    (environment, then config file) > FILE__GITHUB_TOKEN > GITHUB_TOKEN
    (environment only, a fallback).
    """
    label = "GitHub token"
    token, source = "", ""
    if args.token:
        log.warning(
            "-t/--token exposes the token in the process list and shell history; "
            "prefer -K/--token-file, %s or %s",
            ENV_TOKEN_FILE,
            ENV_TOKEN,
        )
        token, source = args.token, "-t/--token"
    elif args.token_file:
        token, source = read_secret_file(args.token_file, label), "-K/--token-file"
    else:
        candidates = (
            (os.environ, ENV_TOKEN_FILE, "environment"),
            (os.environ, ENV_TOKEN, "environment"),
            (config, ENV_TOKEN_FILE, "config file"),
            (config, ENV_TOKEN, "config file"),
            (os.environ, ENV_LEGACY_TOKEN_FILE, "environment"),
            (os.environ, ENV_LEGACY_TOKEN, "environment"),
        )
        for values, key, origin in candidates:
            value = values.get(key)
            if value:
                token = read_secret_file(value, label) if key.startswith("FILE__") else value
                source = f"{key} ({origin})"
                break
    if token:
        log.info("GitHub token from %s", source)
    else:
        log.info("No GitHub token: using the API anonymously (60 requests per hour)")
    return token


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------


class Cache:
    """
    Latest versions by action: {"owner/repo": {"version": "v5",
    "fetched_at": EPOCH}}. Entries of the 1.x format (a plain "v5") have no
    fetch time (0). Entries of actions no longer tracked are kept.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, tuple[str, int]] = {}
        self.dirty = False

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable cache file %s: %s", self.path, exc)
            return
        for key, value in data.items():
            if isinstance(value, dict):
                version, fetched = value.get("version"), value.get("fetched_at", 0)
            else:
                version, fetched = value, 0
            if not isinstance(version, str) or not re.fullmatch(r"v[0-9]+", version):
                continue
            self.entries[key] = (version, fetched if isinstance(fetched, int) else 0)
        log.debug("Loaded %d cache entries from %s", len(self.entries), self.path)

    def version(self, action: str) -> str:
        return self.entries.get(action, ("", 0))[0]

    def fetched_at(self, action: str) -> int:
        return self.entries.get(action, ("", 0))[1]

    def fresh(self, action: str, ttl: int, now: int) -> bool:
        if action not in self.entries:
            return False
        return ttl == 0 or now - self.fetched_at(action) < ttl

    def set(self, action: str, version: str, now: int) -> None:
        self.entries[action] = (version, now)
        self.dirty = True

    def save(self) -> None:
        """Write the cache atomically."""
        data = {
            key: {"version": version, "fetched_at": fetched}
            for key, (version, fetched) in sorted(self.entries.items(), key=lambda e: e[0].lower())
        }
        tmp = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f"{self.path.name}.", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, self.path)
        except OSError as exc:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            raise AppError(f"Cannot write cache file {self.path}: {exc.strerror}") from exc
        self.dirty = False
        log.info("Saved %d entries to %s", len(data), self.path)


def time_text(epoch: int) -> str:
    return "-" if epoch == 0 else datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------


def next_page_url(link: str) -> str:
    """The rel="next" URL of a Link header, or ''."""
    for part in link.split(","):
        match = NEXT_LINK_RE.search(part)
        if match:
            return match.group(1)
    return ""


def fetch_latest_major(action: str, api_url: str, token: str) -> str:
    """
    The latest major version (vN) of `action`. Every page of the tags API is
    read and the highest major is taken numerically, so the result does not
    depend on the number of tags or the order the API lists them in.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{PROG_NAME}/{__version__}",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{api_url}/repos/{action}/tags?per_page={PER_PAGE}"
    names: list[str] = []
    for _page in range(MAX_PAGES):
        log.debug("GET %s", url)
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read()
                link = response.headers.get("Link", "")
        except urllib.error.HTTPError as exc:
            message = ""
            # The error is also the response: close it once its body is read
            with exc, contextlib.suppress(ValueError, OSError, AttributeError):
                message = str(json.loads(exc.read()).get("message", ""))
            error = f"HTTP {exc.code}" + (f": {message}" if message else "")
            if exc.code in (403, 429) and not token:
                error += " (set a GitHub token for higher rate limits)"
            raise FetchError(error) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise FetchError(str(reason)) from exc
        log.debug("HTTP 200 for %s", url)
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise FetchError("unexpected API response") from exc
        if not isinstance(data, list):
            raise FetchError("unexpected API response")
        names.extend(str(item.get("name", "")) for item in data if isinstance(item, dict))
        url = next_page_url(link)
        if not url:
            break
    else:
        raise FetchError(f"more than {MAX_PAGES} pages of tags")
    log.debug("%s: %d tags", action, len(names))
    majors = [int(match.group(1)) for name in names if (match := TAG_RE.fullmatch(name))]
    if not majors:
        raise FetchError("no version tags (vN[.N...]) found")
    return f"v{max(majors)}"


@dataclass
class Resolved:
    """Versions by lower-case action name, and the actions whose fetch
    failed (a stale cached version may still be in `latest`)."""

    latest: dict[str, str]
    failed: set[str]


def resolve_versions(
    actions: Sequence[str],
    settings: Settings,
    cache: Cache,
    token: str,
    *,
    fetch: bool,
) -> Resolved:
    """
    The latest version of every action. `update` (fetch false) reads fresh
    entries from the cache and writes fetched versions back when the cache
    is on; `fetch` fetches everything and always writes. Fetching runs in
    parallel. When the cache is written, a failed fetch falls back to the
    cached version, if any.
    """
    use_cache = settings.cache and not fetch
    write_cache = settings.cache or fetch
    now = int(time.time())
    result = Resolved({}, set())
    to_fetch: list[str] = []
    for action in actions:
        if use_cache and cache.fresh(action, settings.cache_ttl, now):
            result.latest[action.lower()] = cache.version(action)
            log.info("%s: %s (cache)", action, cache.version(action))
        else:
            to_fetch.append(action)

    fetched: dict[str, str | FetchError] = {}
    if to_fetch:
        with Progress("actions checked", len(actions)) as bar:
            bar.advance(len(actions) - len(to_fetch))

            def work(action: str) -> tuple[str, str | FetchError]:
                try:
                    return action, fetch_latest_major(action, settings.api_url, token)
                except FetchError as exc:
                    return action, exc
                finally:
                    bar.advance()

            with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(to_fetch))) as pool:
                try:
                    for future in as_completed([pool.submit(work, a) for a in to_fetch]):
                        action, value = future.result()
                        fetched[action] = value
                except KeyboardInterrupt:
                    # Nothing is written yet; do not wait for running requests
                    STATUS.clear()
                    print("Interrupted", file=sys.stderr)
                    os._exit(130)

    for action in to_fetch:
        value = fetched[action]
        if isinstance(value, str):
            result.latest[action.lower()] = value
            log.info("%s: %s (GitHub)", action, value)
            if write_cache:
                cache.set(action, value, now)
            continue
        result.failed.add(action.lower())
        if write_cache and cache.version(action):
            result.latest[action.lower()] = cache.version(action)
            log.warning(
                "Could not fetch %s: %s; keeping cached %s from %s",
                action,
                value,
                cache.version(action),
                time_text(cache.fetched_at(action)),
            )
        else:
            log.warning("Could not fetch %s: %s", action, value)
    if cache.dirty:
        cache.save()
    return result


# --------------------------------------------------------------------------
# Workflow files
# --------------------------------------------------------------------------


def is_root(directory: Path) -> bool:
    """Whether `directory` is a repository root: it has .github/workflows or
    an action.yml / action.yaml (a repository that is itself an action)."""
    return (directory / ".github" / "workflows").is_dir() or any(
        (directory / name).is_file() for name in ACTION_FILES
    )


def git_toplevel(directory: Path) -> Path:
    """The root of the git worktree that contains `directory`."""
    git = shutil.which("git")
    if not git:
        raise AppError(
            f"'{directory}' has no .github/workflows or action.yml, and git is needed "
            "to find the root of its repository"
        )
    try:
        completed = subprocess.run(
            [git, "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AppError(f"Cannot run git in '{directory}': {exc}") from exc
    if completed.returncode != 0 or not completed.stdout.strip():
        raise AppError(
            f"'{directory}' has no .github/workflows or action.yml and is not in a git repository"
        )
    return Path(completed.stdout.strip())


def find_root(directory: Path) -> Path:
    """
    The repository root a directory stands for:

    1. the directory itself when it has .github/workflows or an action.yml;
    2. for a .github/workflows or a .github directory, the directory above
       .github (no git needed);
    3. otherwise the root of the git worktree it is in.

    The root found in 2 or 3 must have .github/workflows or an action.yml.
    """
    if is_root(directory):
        return directory
    absolute = directory.resolve()
    if absolute.name == "workflows" and absolute.parent.name == ".github":
        root = absolute.parent.parent
    elif absolute.name == ".github":
        root = absolute.parent
    else:
        root = git_toplevel(directory)
    if not is_root(root):
        raise AppError(
            f"Repository root '{root}' (from '{directory}') has no .github/workflows or action.yml"
        )
    log.info("Using repository root %s for %s", root, directory)
    return root


def root_files(root: Path) -> list[Path]:
    """Workflow files (.github/workflows/*.y(a)ml) and composite actions
    (action.y(a)ml at the root and under .github/actions) of a root."""
    files: list[Path] = []
    workflows = root / ".github" / "workflows"
    if workflows.is_dir():
        files += sorted(
            p for p in workflows.rglob("*") if p.is_file() and p.suffix in YAML_SUFFIXES
        )
    actions = root / ".github" / "actions"
    if actions.is_dir():
        files += sorted(p for p in actions.rglob("*") if p.is_file() and p.name in ACTION_FILES)
    files += [root / name for name in ACTION_FILES if (root / name).is_file()]
    return files


def collect_files(paths: Sequence[str]) -> list[Path]:
    """The files of every PATH, each once (by its real location), after
    checking all of them."""
    files: list[Path] = []
    seen: set[Path] = set()
    for arg in paths:
        path = Path(arg)
        if not path.exists():
            raise AppError(f"Path does not exist: {arg}")
        if path.is_file():
            found = [path]
        elif path.is_dir():
            found = root_files(find_root(path))
        else:
            raise AppError(f"Not a file or directory: {arg}")
        for file in found:
            key = file.resolve()
            if key not in seen:
                seen.add(key)
                files.append(file)
    return files


@dataclass(frozen=True)
class Change:
    ref: str
    old: str
    new: str


def read_text_exact(path: Path) -> str:
    """The file's text, byte for byte (no newline translation; bytes that
    are not UTF-8 survive a round trip)."""
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError as exc:
        raise AppError(f"Cannot read {path}: {exc.strerror}") from exc


def used_actions(text: str, tracked_lc: dict[str, str]) -> set[str]:
    """Lower-case names of the tracked actions `text` references."""
    return {
        match.group("action").lower()
        for match in USES_RE.finditer(text)
        if match.group("action").lower() in tracked_lc
    }


def rewrite(
    text: str, tracked_lc: dict[str, str], latest: dict[str, str]
) -> tuple[str, list[Change]]:
    """`text` with every outdated tracked version raised to the latest major
    (never lowered; a reference on the latest major is kept)."""
    changes: list[Change] = []

    def replace(match: re.Match[str]) -> str:
        lc = match.group("action").lower()
        new = latest.get(lc)
        if lc not in tracked_lc or not new:
            return match.group(0)
        ref = match.group("action") + (match.group("sub") or "")
        old = match.group("version")
        major, latest_major = int(match.group("major")), int(new[1:])
        if latest_major > major:
            changes.append(Change(ref, old, new))
            return f"{match.group('prefix')}{ref}@{new}"
        if latest_major < major:
            log.info(
                "Keeping %s@%s: newer than the latest known %s (stale cache? run 'fetch')",
                ref,
                old,
                new,
            )
        return match.group(0)

    return USES_RE.sub(replace, text), changes


# --------------------------------------------------------------------------
# Settings report: the config command and --show-config
# --------------------------------------------------------------------------

WORK_COMMANDS = ("update", "fetch", "list")


def show_bool(raw: str) -> str:
    return "true" if parse_bool(raw, "this setting") else "false"


def show_ttl(raw: str) -> str:
    return format_duration(parse_duration(raw, "the cache TTL"))


def show_text(raw: str) -> str:
    return expand_tilde(raw) or "(empty)"


def show_actions(raw: str) -> str:
    actions = split_actions([raw])
    for action in actions:
        if not ACTION_RE.fullmatch(action):
            raise AppError(f"Invalid action name: '{action}' (expected OWNER/REPO)")
    return ", ".join(actions) or "(none)"


def show_choice(choices: tuple[str, ...]) -> Callable[[str], str]:
    def show(raw: str) -> str:
        if raw not in choices:
            raise AppError(f"Invalid value: '{raw}' (use {', '.join(choices)})")
        return raw

    return show


@dataclass(frozen=True)
class Setting:
    """A setting of the report: its key (environment variable and config file
    key), command line options, the commands that use it, its default, and
    how its value is shown (raising AppError when it is invalid)."""

    key: str
    option: str
    commands: tuple[str, ...]
    default: Callable[[], str]
    show: Callable[[str], str]


SETTINGS = (
    Setting(ENV_CACHE, "-l/--cache, --no-cache", ("update",), lambda: "false", show_bool),
    Setting(ENV_CACHE_TTL, "-T/--cache-ttl", ("update", "list"), lambda: "0", show_ttl),
    Setting(ENV_CACHE_FILE, "", WORK_COMMANDS, lambda: str(default_cache_path()), show_text),
    Setting(ENV_EXTRA, "-a/--action", WORK_COMMANDS, lambda: "", show_actions),
    Setting(
        ENV_LOG_LEVEL,
        "-L/--log-level",
        WORK_COMMANDS,
        lambda: DEFAULT_LOG_LEVEL,
        show_choice(LOG_LEVELS),
    ),
    Setting(ENV_COLOR, "--color", WORK_COMMANDS, lambda: "auto", show_choice(COLOR_MODES)),
    Setting(ENV_API_URL, "", ("update", "fetch"), lambda: DEFAULT_API_URL, show_text),
)


def cli_value(key: str, args: argparse.Namespace) -> str | None:
    """The value of a setting given on the command line, or None."""
    if key == ENV_CACHE:
        cache = getattr(args, "cache", None)
        return None if cache is None else str(cache).lower()
    if key == ENV_EXTRA:
        return ",".join(args.actions) if args.actions else None
    values = {ENV_CACHE_TTL: args.cache_ttl, ENV_LOG_LEVEL: args.log_level, ENV_COLOR: args.color}
    value: str | None = values.get(key)
    return value


def setting_row(
    setting: Setting,
    args: argparse.Namespace,
    config: dict[str, str],
    where: Callable[[str], str],
) -> tuple[str, str, str, bool]:
    """(key, value as shown, where it comes from, whether it is valid),
    following resolve_settings()."""
    cli = cli_value(setting.key, args)
    if cli is not None:
        option = setting.option
        if setting.key == ENV_CACHE:
            option = "-l/--cache" if cli == "true" else "--no-cache"
        raw, source = cli, f"command line ({option})"
    elif os.environ.get(setting.key):
        raw, source = os.environ[setting.key], "environment"
    elif config.get(setting.key):
        raw, source = config[setting.key], where(setting.key)
    else:
        raw, source = setting.default(), "default"
    try:
        value = setting.show(raw)
    except AppError as exc:
        return setting.key, raw or "(empty)", f"{source}; {exc}", False
    if (
        setting.key == ENV_LOG_LEVEL
        and args.verbose
        and LOG_LEVELS.index(value) < LOG_LEVELS.index("info")
    ):
        value, source = "info", f"{source}, raised to info by -v"
    return setting.key, value, source, True


def token_report(
    args: argparse.Namespace, config: dict[str, str], where: Callable[[str], str]
) -> str:
    """Where the token comes from, as resolve_token() looks for it; never
    the token itself."""
    if args.token:
        return "command line (-t/--token, deprecated)"
    if args.token_file:
        if args.token_file == "-":
            return "command line (-K/--token-file, stdin)"
        return f"command line (-K/--token-file {readable(args.token_file)})"
    candidates = (
        (os.environ, ENV_TOKEN_FILE, "environment"),
        (os.environ, ENV_TOKEN, "environment"),
        (config, ENV_TOKEN_FILE, ""),
        (config, ENV_TOKEN, ""),
        (os.environ, ENV_LEGACY_TOKEN_FILE, "environment, fallback"),
        (os.environ, ENV_LEGACY_TOKEN, "environment, fallback"),
    )
    for values, key, origin in candidates:
        value = values.get(key)
        if not value:
            continue
        source = f"{origin} ({key})" if origin else f"{where(key)[:-1]}, {key})"
        if key.startswith("FILE__"):
            source += f": {readable(value)}"
        return source
    return "not set: the API is used anonymously (60 requests per hour)"


def readable(path: str) -> str:
    file = Path(expand_tilde(path))
    return (
        f"{file} ({'readable' if os.access(file, os.R_OK) and file.is_file() else 'not readable'})"
    )


def cache_report(path: Path) -> str:
    if not path.exists():
        return f"{path} (not found)"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        return f"{path} (unreadable: {exc})"
    return f"{path} (found, {len(data)} entries)"


def actions_report(raw_extra: str) -> str:
    extras: list[str] = []
    with contextlib.suppress(AppError):
        if show_actions(raw_extra) != "(none)":
            extras = split_actions([raw_extra])
    names = {action.lower() for action in (*BUILTIN_ACTIONS, *extras)}
    return f"{len(names)} tracked ({len(BUILTIN_ACTIONS)} built-in, {len(extras)} extra)"


def path_report(arg: str) -> str:
    """What an update PATH resolves to (see collect_files), or why it fails."""
    path = Path(arg)
    try:
        if not path.exists():
            raise AppError("does not exist")
        if path.is_file():
            return "file"
        if not path.is_dir():
            raise AppError("not a file or directory")
        root = find_root(path)
    except AppError as exc:
        return f"error: {exc}"
    count = len(root_files(root))
    return f"{root} ({count} file{'' if count == 1 else 's'})"


def show_config(args: argparse.Namespace) -> int:
    """
    The report of the `config` command (every setting) and of --show-config
    (the settings of the command it is appended to): each value and where it
    comes from, then the runtime (token source, cache, tracked actions and,
    for update, what each PATH resolves to). Nothing is contacted or changed.
    """
    early = args.log_level or os.environ.get(ENV_LOG_LEVEL) or DEFAULT_LOG_LEVEL
    configure_logging(early if early in LOG_LEVELS else DEFAULT_LOG_LEVEL)
    config_file, explicit = config_location(args)
    lines: dict[str, int] = {}
    config = load_config(config_file, explicit, lines)

    def where(key: str) -> str:
        return f"config file ({config_file.name}:{lines.get(key, '?')})"

    command = args.command
    rows = [
        setting_row(setting, args, config, where)
        for setting in SETTINGS
        if command == "config" or command in setting.commands
    ]
    values = {key: value for key, value, _, _ in rows}
    mode = next(
        (
            m
            for m in (args.color, os.environ.get(ENV_COLOR), config.get(ENV_COLOR))
            if m in COLOR_MODES
        ),
        "auto",
    )
    color = mode == "always" or (
        mode == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    )
    style = make_style(color, unicode_ok(sys.stdout))

    found = "found" if config_file.is_file() else "not found"
    print(f"{PROG_NAME} {__version__}")
    print(f"Config file: {config_file} ({found})")
    print(f"\n{style.bold}Settings{f' ({command})' if command != 'config' else ''}{style.reset}")
    key_width = max(len(key) for key, _, _, _ in rows)
    value_width = max(len(value) for _, value, _, _ in rows)
    for key, value, source, ok in rows:
        tint = style.blue if ok else style.red
        print(f"  {key:<{key_width}}  {value:<{value_width}}  {tint}{source}{style.reset}")

    cache_file = values.get(ENV_CACHE_FILE) or show_text(
        resolve(None, ENV_CACHE_FILE, config, str(default_cache_path()))
    )
    raw_extra = cli_value(ENV_EXTRA, args) or resolve(None, ENV_EXTRA, config)
    runtime = [("python", f"{sys.version.split()[0]} ({sys.executable})")]
    if command in ("config", "update"):
        runtime.append(
            ("git", shutil.which("git") or "not found (needed for directories that are not a root)")
        )
    if command in ("config", "update", "fetch"):
        runtime.append(("token", token_report(args, config, where)))
    runtime.append(("cache", cache_report(Path(cache_file))))
    runtime.append(("actions", actions_report(raw_extra)))
    print(f"\n{style.bold}Runtime{style.reset}")
    width = max(len(name) for name, _ in runtime)
    for name, value in runtime:
        print(f"  {name:<{width}}  {value}")

    if command == "update":
        paths = args.paths or ["."]
        print(f"\n{style.bold}Paths{style.reset}")
        width = max(len(arg) for arg in paths)
        for arg in paths:
            print(f"  {arg:<{width}}  {path_report(arg)}")
    return 0


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_update(args: argparse.Namespace, settings: Settings) -> int:
    paths = args.paths or ["."]
    files = collect_files(paths)
    if not files:
        print(f"No workflow files found in {' '.join(paths)}")
        return 0
    log.info("Workflow files: %d", len(files))

    texts = {file: read_text_exact(file) for file in files}
    used: set[str] = set()
    for text in texts.values():
        used |= used_actions(text, settings.tracked_lc)
    needed = [action for action in settings.tracked if action.lower() in used]
    if not needed:
        print("No tracked actions used, no updates required")
        return 0

    token = resolve_token(args, settings.config)
    cache = Cache(settings.cache_file)
    if settings.cache:
        cache.load()
    resolved = resolve_versions(needed, settings, cache, token, fetch=False)
    missing = [action for action in needed if action.lower() not in resolved.latest]

    style = make_style(settings.color, unicode_ok(sys.stdout))
    verb = "Would update" if args.dry_run else "Updating"
    total = changed_files = 0
    for file, text in texts.items():
        new_text, changes = rewrite(text, settings.tracked_lc, resolved.latest)
        if not changes:
            continue
        if not args.dry_run:
            try:
                # Write through the existing file to keep its permissions
                file.write_bytes(new_text.encode("utf-8", "surrogateescape"))
            except OSError as exc:
                raise AppError(f"Cannot write {file}: {exc.strerror}") from exc
        changed_files += 1
        print(f"{style.green}{verb} file: {file}{style.reset}")
        for change in changes:
            print(
                f"  {style.yellow}{change.ref}{style.reset} {style.dim}{change.old}{style.reset} "
                f"{style.arrow} {style.green}{change.new}{style.reset}"
            )
            total += 1

    if total == 0:
        print("No updates required")
    elif args.dry_run:
        print(
            f"{style.green}Would update {total} action(s) in {changed_files} file(s){style.reset}"
        )
    else:
        print(
            f"{style.green}{style.check}Updated {total} action(s) in {changed_files} file(s)"
            f"{style.reset}"
        )
    return 1 if missing else 0


def cmd_fetch(args: argparse.Namespace, settings: Settings) -> int:
    actions: list[str] = []
    for name in args.fetch_actions:
        if not ACTION_RE.fullmatch(name):
            raise AppError(f"Invalid action name: '{name}' (expected OWNER/REPO)")
        if name.lower() not in settings.tracked_lc:
            raise AppError(
                f"Not a tracked action: '{name}' (add it with -a/--action or {ENV_EXTRA})"
            )
        actions.append(settings.tracked_lc[name.lower()])
    actions = actions or list(settings.tracked)

    token = resolve_token(args, settings.config)
    cache = Cache(settings.cache_file)
    cache.load()
    before = {action: cache.version(action) for action in actions}
    resolved = resolve_versions(actions, settings, cache, token, fetch=True)
    print_fetch_report(
        actions, before, resolved, make_style(settings.color, unicode_ok(sys.stdout))
    )
    return 1 if resolved.failed else 0


def print_fetch_report(
    actions: Sequence[str], before: dict[str, str], resolved: Resolved, style: Style
) -> None:
    """
    What fetch did for every action, compared with the version cached
    before: updated (v6 -> v8), lowered (the latest major went down, e.g. a
    tag was deleted), new (not cached before), unchanged or failed (the
    cached version, if any, is kept). Then a summary line.
    """
    width = max(6, *(len(action) for action in actions))
    print(f"{style.bold}{'ACTION':<{width}}  {'STATUS':<9}  VERSION{style.reset}")
    counts = {"updated": 0, "new": 0, "unchanged": 0, "lowered": 0, "failed": 0}
    for action in actions:
        old, new = before[action], resolved.latest.get(action.lower(), "")
        if action.lower() in resolved.failed:
            status, color = "failed", style.red
            versions = f"{old} (kept)" if old else "-"
        elif not old:
            status, color, versions = "new", style.cyan, new
        elif old == new:
            status, color, versions = "unchanged", style.dim, new
        elif int(new[1:]) > int(old[1:]):
            status, color, versions = "updated", style.green, f"{old} {style.arrow} {new}"
        else:
            status, color, versions = "lowered", style.yellow, f"{old} {style.arrow} {new}"
        counts[status] += 1
        print(f"{action:<{width}}  {color}{status:<9}  {versions}{style.reset}")

    summary = f"{counts['updated']} updated, {counts['new']} new, {counts['unchanged']} unchanged"
    if counts["lowered"]:
        summary += f", {counts['lowered']} lowered"
    if counts["failed"]:
        line = f"{style.red}Fetched {len(actions)} action(s): {summary}, {counts['failed']} failed"
    elif counts["updated"] + counts["new"] + counts["lowered"]:
        line = f"{style.green}{style.check}Fetched {len(actions)} action(s): {summary}"
    else:
        line = f"{style.dim}{style.check}Fetched {len(actions)} action(s): {summary}"
    print(f"\n{line}{style.reset}")


def cmd_list(_args: argparse.Namespace, settings: Settings) -> int:
    cache = Cache(settings.cache_file)
    cache.load()
    now = int(time.time())
    width = max(6, *(len(action) for action in settings.tracked))
    print(f"Cache file: {settings.cache_file}")
    print(f"TTL: {format_duration(settings.cache_ttl)}\n")
    print(f"{'ACTION':<{width}}  {'VERSION':<7}  {'FETCHED':<16}  STATUS")
    for action in settings.tracked:
        if not cache.version(action):
            status = "not cached"
        elif cache.fresh(action, settings.cache_ttl, now):
            status = "fresh"
        else:
            status = "expired"
        version = cache.version(action) or "-"
        fetched = time_text(cache.fetched_at(action)) if cache.version(action) else "-"
        print(f"{action:<{width}}  {version:<7}  {fetched:<16}  {status}")
    return 0


COMMANDS = {"update": cmd_update, "fetch": cmd_fetch, "list": cmd_list}


def run(args: argparse.Namespace) -> int:
    """Show the settings (config, --show-config) or run the command."""
    if args.command == "config" or getattr(args, "show_config", False):
        return show_config(args)
    settings = resolve_settings(args)
    return COMMANDS[args.command](args, settings)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()

    # `version` and `help` as the first argument win over everything else
    if argv[:1] == ["version"]:
        print(f"{PROG_NAME} {__version__}")
        return 0
    if argv[:1] == ["help"]:
        parser.print_help()
        return 0

    try:
        reject_short_equals(argv)
    except AppError as exc:
        parser.error(str(exc))
    args = parser.parse_args(argv)

    try:
        return run(args)
    except AppError as exc:
        STATUS.clear()
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        STATUS.clear()
        print(file=sys.stderr)
        return 130
    except BrokenPipeError:
        # Output piped into a command that exited early (e.g. `| head`)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 1


if __name__ == "__main__":
    sys.exit(main())
