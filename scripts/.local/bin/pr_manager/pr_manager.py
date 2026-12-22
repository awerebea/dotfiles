#!/usr/bin/env python3
"""
Pull request manager for a GitHub organization (-O/--org or PR_MANAGER_ORG).

Finds, lists and merges pull requests across all repositories of the
organization, using a local JSON cache so that listing does not need to ask
GitHub about every repository each time.

Commands:
- sync: refresh the cache from GitHub (prune removed repos, scan the rest)
- list: show the cached pull requests that match the filters
- merge: merge the approved and mergeable open pull requests that match
- manage: browse the cached pull requests in fzf and act on them with keys
- config: show the settings and where each one comes from

Requirements:
- A GitHub token that can read the organization's pull requests (and merge
  them, for the merge command): GITHUB_PAT, FILE__GITHUB_PAT, -K/--token-file
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import dataclasses
import html
import json
import locale
import logging
import math
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
import tty
import webbrowser
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# External dependencies (keep in sync with pyproject.toml)
REQUIRED_PACKAGES = ("requests >= 2.32",)
# Guards against re-exec loops when handing over to the script's own venv
_BOOTSTRAP_ENV = "PR_MANAGER_BOOTSTRAPPED"
# Set to a non-empty value to forbid the runtime install of dependencies
_NO_INSTALL_ENV = "PR_MANAGER_NO_AUTO_INSTALL"


def _can_import(python: str, module: str) -> bool:
    """Return True if the given interpreter can import the module."""
    try:
        result = subprocess.run(
            [python, "-c", f"import {module}"],
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _ensure_dependencies() -> None:
    """
    Make sure the external dependencies can be imported.

    Order of attempts: the current environment, the .venv next to the real
    location of this file (re-running the script with its interpreter), then a
    one-time install into a temporary directory that is removed on exit.
    """
    try:
        import requests  # noqa: F401

        return
    except ImportError:
        pass

    script = Path(__file__).resolve()
    venv_python = script.parent / ".venv" / "bin" / "python"
    if not os.environ.get(_BOOTSTRAP_ENV) and _can_import(str(venv_python), "requests"):
        os.environ[_BOOTSTRAP_ENV] = "1"
        os.execv(str(venv_python), [str(venv_python), sys.argv[0], *sys.argv[1:]])

    install = f"pip install {shlex.join(REQUIRED_PACKAGES)}"
    if os.environ.get(_NO_INSTALL_ENV):
        print(
            "Error: required Python packages are missing "
            f"({', '.join(REQUIRED_PACKAGES)}) and {_NO_INSTALL_ENV} is set. "
            f"Install them with: {install}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    target = tempfile.mkdtemp(prefix="pr_manager_deps_")
    atexit.register(shutil.rmtree, target, ignore_errors=True)
    print(
        f"Required packages are missing; installing {', '.join(REQUIRED_PACKAGES)} "
        "into a temporary directory for this run only...",
        file=sys.stderr,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--target",
            target,
            *REQUIRED_PACKAGES,
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        print(
            "Error: could not install the required packages. Install them "
            f"manually: {install}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    sys.path.insert(0, target)
    os.environ["PYTHONPATH"] = os.pathsep.join(
        filter(None, [target, os.environ.get("PYTHONPATH")])
    )


_ensure_dependencies()

import requests

# Semantic version: MAJOR for breaking CLI or behavior changes, MINOR for new
# features, PATCH for fixes. Bump it with every change to this script.
__version__ = "4.3.2"
# Canonical program name for the version output
PROG_NAME = "pr-manager"
# Name the script was invoked as (a symlink may rename it), for usage messages
PROG = Path(sys.argv[0]).name
# Short options that take a value (kept in sync with the parser)
SHORT_VALUE_OPTS = "CcDkKOLwdrtTelaSsmo"
COLOR_MODES = ("auto", "always", "never")
ENV_COLOR = "PR_MANAGER_COLOR"
ENV_CONFIG = "PR_MANAGER_CONFIG"
# --log-level: what the log messages on stderr include; every level also
# includes the more severe ones. -v is the same as --log-level info.
LOG_LEVELS = ("error", "warning", "info", "debug")

GITHUB_API = "https://api.github.com"
GITHUB_TOKEN_ENV = "GITHUB_PAT"
GITHUB_TOKEN_FILE_ENV = f"FILE__{GITHUB_TOKEN_ENV}"
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_SERVER_ERROR = 500
HTTP_TOO_MANY_REQUESTS = 429
# Seconds to wait before each retry of a transient API failure
RETRY_DELAYS = (5, 10, 20)
REQUEST_TIMEOUT = 30
# GitHub's secondary rate limit (too much at once): every request pauses for the
# time GitHub asks for, or else LIMIT_PAUSE seconds doubling each time, then they
# start LIMIT_SPACING seconds apart (doubling too). More than LIMIT_PAUSES pauses,
# or one longer than LIMIT_PAUSE_MAX, give up
LIMIT_PAUSE = 60
LIMIT_PAUSE_MAX = 300
LIMIT_PAUSES = 3
LIMIT_PAUSES_LONG = 10  # for collecting everything, which is worth waiting for
LIMIT_SPACING = 0.5
LIMIT_SPACING_MAX = 8.0
LIMIT_BODY_MAX = 4096  # a refusal is a short answer; larger ones are data
RESUME_WORKERS = 4  # concurrency suggested for continuing a throttled scan
# The cache is saved after this many scanned repositories (and at the end)
SAVE_EVERY = 25
CACHE_SCHEMA = 1
# How much of the cache a list or merge run refreshes first (see --update)
UPDATE_MODES = ("offline", "lazy", "quick", "full")
# Where the info key of manage shows a pull request, in fzf's preview window
# either way: beside the list, or over the whole picker (the prompt and the
# header hidden); the first one is the default
INFO_MODES = ("preview", "fullscreen")
# GitHub search returns at most this many results per query
SEARCH_LIMIT = 1000
# Small pages: GitHub times out on large ones (mergeable is computed per pull
# request), answering 502
SEARCH_PAGE = 25
SEARCH_EPOCH = datetime(2008, 1, 1, tzinfo=timezone.utc)
# An incremental update looks back this much further than the last one: GitHub's
# search index lags behind, and the clocks may differ
INCREMENTAL_OVERLAP = timedelta(hours=1)
SINCE_DATES = ("%Y-%m-%d", "%Y.%m.%d", "%m/%d/%Y")
# Days per unit of --since; months and years are the longest ones, so that a
# period never falls short
SINCE_UNITS = {"d": 1, "w": 7, "mo": 31, "y": 366}
# New repositories are named in the sync summary up to this many
NEW_NAMES_SHOWN = 5
# Pull requests refreshed by number in one GraphQL query
NUMBERS_CHUNK = 50
DEFAULT_WORKERS = 20
DEFAULT_DELAY = 120

PR_STATES = ("open", "closed", "merged")
STATE_ALIASES = {"o": "open", "c": "closed", "m": "merged"}
# Review status filter -> the cached review decisions it accepts
STATUS_FILTERS: dict[str, Callable[[str], bool]] = {
    "approved": lambda s: s == "approved",
    "pending": lambda s: s == "review_required",
    "changes": lambda s: s == "changes_requested",
    "none": lambda s: s == "",
    "not-approved": lambda s: s != "approved",
}
MERGEABLE_FILTERS: dict[str, Callable[[str], bool]] = {
    "mergeable": lambda m: m == "mergeable",
    "conflicting": lambda m: m == "conflicting",
    "unknown": lambda m: m == "unknown",
    "not-mergeable": lambda m: m != "mergeable",
}
SORT_FIELDS = (
    "repo",
    "author",
    "age",
    "status",
    "state",
    "mergeable",
    "behind",
    "checks",
)
# Columns shown only on request (--show-behind, --show-checks), by the dest
# of the setting that shows each
OPTIONAL_COLUMNS = {"behind": "show_behind", "checks": "show_checks"}

COLOR_RESET = "\033[0m"
COLOR_RED = "\033[31m"
COLOR_GREEN = "\033[32m"
COLOR_YELLOW = "\033[33m"
COLOR_BLUE = "\033[34m"
COLOR_DIM = "\033[2m"
COLOR_BOLD = "\033[1m"
COLOR_RED_BOLD = "\033[1;31m"
COLOR_GREEN_BOLD = "\033[1;32m"
COLOR_YELLOW_BOLD = "\033[1;33m"
COLOR_BLUE_BOLD = "\033[1;34m"
COLOR_LINK = "\033[34m"  # blue, for URLs


@dataclass
class ColorSetting:
    """Whether stdout and stderr get colors, resolved once by main()."""

    stdout: bool = False
    stderr: bool = False


COLOR = ColorSetting()


class AppError(Exception):
    """An expected failure, reported as `Error: <message>` without a traceback."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class RateLimitError(AppError):
    """GitHub refuses requests for now (the quota is used up, or too many came
    at once), so the requests still to come would fail too."""


class MissingTokenError(AppError):
    """No GitHub token is configured (commands that can work from the cache go on)."""


def resolve_color(mode: str) -> None:
    """Resolve --color (auto, always, never) into COLOR for both streams."""
    if mode == "always":
        COLOR.stdout = COLOR.stderr = True
    elif mode == "never" or os.environ.get("NO_COLOR"):
        COLOR.stdout = COLOR.stderr = False
    else:
        COLOR.stdout = sys.stdout.isatty()
        COLOR.stderr = sys.stderr.isatty()


def paint(text: str, color: str, stderr: bool = False) -> str:
    """Wrap text in an ANSI color when the target stream is colored."""
    enabled = COLOR.stderr if stderr else COLOR.stdout
    return f"{color}{text}{COLOR_RESET}" if enabled and text and color else text


def report(message: str) -> None:
    """Print an error message to stderr."""
    print(f"{paint('Error:', COLOR_RED_BOLD, stderr=True)} {message}", file=sys.stderr)


def warn(message: str) -> None:
    """Print a warning to stderr."""
    print(
        f"{paint('Warning:', COLOR_YELLOW_BOLD, stderr=True)} {message}",
        file=sys.stderr,
    )


class StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Log to whatever sys.stderr is now (it is replaced when output is captured)."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def configure_logging(level: str) -> None:
    """Send log messages of the given level (see LOG_LEVELS) and above to stderr."""
    handler = StderrHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())


def log_settings(args: argparse.Namespace, config_file: Path) -> None:
    """Log where the settings came from and their resolved values (-v)."""
    if not logging.getLogger().isEnabledFor(logging.INFO):
        return
    if config_file.is_file():
        logging.info("Config file: %s", config_file)
    for setting in SETTINGS:
        if hasattr(args, setting.dest):
            logging.info("Setting %s = %s", setting.key, getattr(args, setting.dest))


def stamp() -> str:
    """The colored [HH:MM:SS] prefix of progress lines."""
    return paint(time.strftime("[%H:%M:%S]"), COLOR_DIM)


# ---------------------------------------------------------------------------
# Settings: command line > environment > config file > default
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    """A setting that can come from the command line, the environment or the
    config file; `key` is the environment variable and the config file key."""

    key: str
    dest: str
    kind: str
    default: Any
    option: str
    choices: tuple[str, ...] = ()


SETTINGS = (
    Setting(ENV_COLOR, "color", "choice", COLOR_MODES[0], "--color", COLOR_MODES),
    Setting(
        "PR_MANAGER_LOG_LEVEL",
        "log_level",
        "choice",
        "warning",
        "--log-level",
        LOG_LEVELS,
    ),
    Setting("PR_MANAGER_UPDATE", "update", "choice", "lazy", "--update", UPDATE_MODES),
    Setting("PR_MANAGER_ORG", "org", "str", "", "--org"),
    Setting("PR_MANAGER_CACHE_FILE", "cache_file", "str", "", "--cache-file"),
    Setting("PR_MANAGER_WORKERS", "workers", "int", DEFAULT_WORKERS, "--workers"),
    Setting("PR_MANAGER_DELAY", "delay", "int", DEFAULT_DELAY, "--delay"),
    Setting("PR_MANAGER_NO_INPUT", "no_input", "bool", False, "--no-input"),
    Setting("PR_MANAGER_IGNORE_CASE", "ignore_case", "bool", False, "--ignore-case"),
    Setting("PR_MANAGER_SAVE_VIEW", "save_view", "bool", False, "--save-view"),
    Setting("PR_MANAGER_SHOW_BEHIND", "show_behind", "bool", False, "--show-behind"),
    Setting("PR_MANAGER_SHOW_CHECKS", "show_checks", "bool", False, "--show-checks"),
    Setting(
        "PR_MANAGER_INFO_MODE",
        "info_mode",
        "choice",
        INFO_MODES[0],
        "--info-mode",
        INFO_MODES,
    ),
    Setting(
        "PR_MANAGER_ALLOW_MERGE_READY",
        "allow_merge_ready",
        "bool",
        False,
        "--allow-merge-ready",
    ),
)


@dataclass(frozen=True)
class KeyAction:
    """A key of the manage picker: its action, default key, the label of
    its hint and the hint line it is shown on (pr, list or view; info: in
    the label of the info window only)."""

    name: str
    default: str
    label: str
    group: str

    @property
    def setting(self) -> str:
        """The environment variable and config file key that sets the key."""
        return f"PR_MANAGER_KEY_{self.name.upper()}"


KEY_ACTIONS = (
    KeyAction("open", "enter", "open", "pr"),
    KeyAction("info", "ctrl-o", "info", "pr"),
    KeyAction("print", "alt-p", "print & quit", "pr"),
    KeyAction("info_mode", "alt-z", "switch info mode", "info"),
    KeyAction("copy", "ctrl-y", "copy URL", "pr"),
    KeyAction("merge", "alt-m", "merge", "pr"),
    KeyAction("approve", "alt-k", "approve", "pr"),
    KeyAction("draft", "alt-w", "draft/ready", "pr"),
    KeyAction("close", "alt-x", "close", "pr"),
    KeyAction("refresh", "ctrl-r", "refresh", "pr"),
    KeyAction("select_all", "ctrl-a", "select all", "list"),
    KeyAction("refresh_shown", "alt-l", "refresh shown", "list"),
    KeyAction("merge_ready", "alt-M", "merge ready shown", "list"),
    KeyAction("quick", "alt-u", "quick update", "list"),
    KeyAction("full", "alt-U", "full update", "list"),
    KeyAction("stats", "alt-i", "stats", "list"),
    KeyAction("settings", "alt-c", "settings", "list"),
    KeyAction("save_view", "alt-S", "save view on exit", "list"),
    KeyAction("sort", "alt-s", "sort", "view"),
    KeyAction("reverse", "alt-r", "reverse", "view"),
    KeyAction("state", "alt-o", "state", "view"),
    KeyAction("status", "alt-v", "status", "view"),
    KeyAction("mergeable", "alt-g", "mergeable", "view"),
    KeyAction("ready", "alt-y", "ready", "view"),
    KeyAction("author", "alt-a", "author", "view"),
    KeyAction("pick_author", "alt-A", "pick author", "view"),
    KeyAction("filters", "alt-t", "filters", "view"),
)
CONFIG_KEYS = (
    {s.key for s in SETTINGS}
    | {GITHUB_TOKEN_ENV, GITHUB_TOKEN_FILE_ENV}
    | {a.setting for a in KEY_ACTIONS}
)
TRUE_VALUES = ("1", "true", "yes", "on")
FALSE_VALUES = ("0", "false", "no", "off")


def config_path(cli_value: str | None) -> tuple[Path, bool]:
    """The config file path and whether it was given explicitly (-c/--config
    or PR_MANAGER_CONFIG; an explicit file must exist)."""
    explicit = cli_value or os.environ.get(ENV_CONFIG)
    if explicit:
        return Path(explicit).expanduser(), True
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / PROG_NAME / f"{PROG_NAME}.conf", False


def load_config(
    path: Path,
    explicit: bool,
    quiet: bool = False,
    lines: dict[str, int] | None = None,
) -> dict[str, str]:
    """
    Read a KEY=VALUE config file as data (it is never executed).

    Blank lines and lines starting with # are ignored, values may be quoted,
    unknown keys are warned about (unless `quiet`), and `lines` receives the
    line number of each known key.

    Raises:
        AppError: If an explicit file is missing, or a file cannot be read
            or has a malformed line
    """
    if not path.is_file():
        if explicit:
            raise AppError(f"Config file not found: {path}")
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AppError(f"Cannot read config file {path}: {exc}") from exc

    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isidentifier():
            raise AppError(f"{path}:{number}: expected KEY=VALUE, got '{line}'")
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in CONFIG_KEYS:
            if not quiet:
                warn(f"{path}:{number}: unknown key {key}")
            continue
        values[key] = value
        if lines is not None:
            lines[key] = number
    return values


def parse_setting(setting: Setting, raw: str, origin: str) -> Any:
    """Convert the text of a setting, naming `origin` in errors."""
    if setting.kind == "bool":
        if raw.lower() in TRUE_VALUES:
            return True
        if raw.lower() in FALSE_VALUES:
            return False
        raise AppError(
            f"Invalid {setting.key} in {origin}: '{raw}' (use true or false)"
        )
    if setting.kind == "int":
        try:
            value = int(raw)
        except ValueError as exc:
            raise AppError(
                f"Invalid {setting.key} in {origin}: '{raw}' (not a number)"
            ) from exc
        if value < 0:
            raise AppError(
                f"Invalid {setting.key} in {origin}: '{raw}' (must not be negative)"
            )
        return value
    if setting.kind == "choice" and raw not in setting.choices:
        raise AppError(
            f"Invalid {setting.key} in {origin}: '{raw}' (use "
            f"{', '.join(setting.choices)})"
        )
    return raw


def resolve_settings(args: argparse.Namespace, config: dict[str, str]) -> None:
    """Fill the settings left unset on the command line: environment variable,
    then config file, then the built-in default. `args.given` names those that
    were set on the command line."""
    args.given = {s.dest for s in SETTINGS if getattr(args, s.dest, None) is not None}
    for setting in SETTINGS:
        if not hasattr(args, setting.dest) or getattr(args, setting.dest) is not None:
            continue
        if setting.key in os.environ:
            value = parse_setting(setting, os.environ[setting.key], "the environment")
        elif setting.key in config:
            value = parse_setting(setting, config[setting.key], "the config file")
        else:
            value = setting.default
        setattr(args, setting.dest, value)


def setting_source(
    setting: Setting,
    args: argparse.Namespace,
    config: dict[str, str],
    lines: dict[str, int],
    config_name: str,
) -> tuple[Any, str]:
    """The resolved value of a setting (the default when an invalid one is
    given) and where it comes from, following resolve_settings()."""
    cli = getattr(args, setting.dest, None)
    if cli is not None:
        return cli, "command line"
    if setting.key in os.environ:
        raw, source = os.environ[setting.key], "environment"
    elif setting.key in config:
        raw, source = (
            config[setting.key],
            f"config file ({config_name}:{lines.get(setting.key, '?')})",
        )
    else:
        return setting.default, "default"
    try:
        return parse_setting(setting, raw, source), source
    except AppError:
        return setting.default, f"{source}, invalid value '{raw}' ignored"


def show_value(value: Any) -> str:
    """A setting value as the report shows it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value) if str(value) else "(empty)"


def token_source(
    args: argparse.Namespace,
    config: dict[str, str],
    lines: dict[str, int],
    config_name: str,
) -> str:
    """Where the token comes from (never the token), as get_github_token()."""
    if getattr(args, "token", None):
        return "command line (-k/--token)"
    if getattr(args, "token_file", None):
        return f"command line (-K/--token-file {args.token_file})"
    for key in (GITHUB_TOKEN_FILE_ENV, GITHUB_TOKEN_ENV):
        if os.environ.get(key):
            return f"environment ({key})"
    for key in (GITHUB_TOKEN_FILE_ENV, GITHUB_TOKEN_ENV):
        if config.get(key):
            return f"config file ({config_name}:{lines.get(key, '?')}, {key})"
    return "not set (every command that uses GitHub needs it)"


def show_config(
    args: argparse.Namespace,
    config_file: Path,
    config: dict[str, str],
    lines: dict[str, int],
) -> int:
    """The report of the `config` command (every setting) and --show-config
    (the settings of the command it is appended to)."""
    rows: list[tuple[str, str, str]] = []
    values: dict[str, Any] = {}
    for setting in SETTINGS:
        if args.command != "config" and not hasattr(args, setting.dest):
            continue
        value, source = setting_source(setting, args, config, lines, config_file.name)
        values[setting.dest] = value
        rows.append((setting.key, show_value(value), source))
    found = "found" if config_file.is_file() else "not found"
    print(f"{PROG_NAME} {__version__}")
    print(f"Config file: {config_file} ({found})")
    print(f"\n{paint('Settings', COLOR_BOLD)}")
    name_width = max(len(name) for name, _, _ in rows)
    value_width = max(len(value) for _, value, _ in rows)
    for name, value, source in rows:
        print(
            f"  {name:<{name_width}}  {value:<{value_width}}  "
            f"{paint(source, COLOR_BLUE)}".rstrip()
        )
    if args.command in ("config", "manage"):
        print(f"\n{paint('Picker keys (manage)', COLOR_BOLD)}")
        keys = resolve_keys(config)
        width = max(len(action.setting) for action, _, _ in keys)
        for action, key, source in keys:
            if source == "config file":
                source = (
                    f"config file ({config_file.name}:{lines.get(action.setting, '?')})"
                )
            if action.name == "merge_ready" and not values.get("allow_merge_ready"):
                source += ", off unless PR_MANAGER_ALLOW_MERGE_READY is true"
            print(
                f"  {action.setting:<{width}}  {key or '(off)':<10}  "
                f"{paint(source, COLOR_BLUE)}  {paint(action.label, COLOR_DIM)}"
            )
    org, cache_file = values.get("org", ""), values.get("cache_file", "")
    where = "none without an organization (-O/--org or PR_MANAGER_ORG)"
    if org or cache_file:
        cache = cache_file_path(cache_file, org)
        where = f"{cache} ({'found' if cache.exists() else 'not found'})"
    print(f"\n{paint('Runtime', COLOR_BOLD)}")
    runtime = [
        ("python", f"{sys.version.split()[0]} ({sys.executable})"),
        ("token", token_source(args, config, lines, config_file.name)),
        ("cache", where),
    ]
    width = max(len(name) for name, _ in runtime)
    for name, value in runtime:
        print(f"  {name:<{width}}  {value}")
    return 0


# ---------------------------------------------------------------------------
# Command line helpers
# ---------------------------------------------------------------------------


def scan_options(argv: Sequence[str], longs: dict[str, str]) -> dict[str, str]:
    """
    Find the values of some options in argv before argparse runs.

    `longs` maps a long option to the short letter that also sets it, e.g.
    {"--color": "C"}. Understands `--opt=v`, `--opt v`, `-Ov`, `-O v` and
    `-xyOv` (the first short option taking a value takes the rest of the word).
    """
    shorts = {short: long for long, short in longs.items()}
    found: dict[str, str] = {}
    args = list(argv)
    for index, arg in enumerate(args):
        if arg == "--":
            break
        name, sep, rest = arg.partition("=")
        following = args[index + 1] if index + 1 < len(args) else ""
        if name in longs:
            found[name] = rest if sep else following
        elif arg.startswith("-") and not arg.startswith("--"):
            for pos, char in enumerate(arg[1:], start=2):
                if char in SHORT_VALUE_OPTS:
                    if char in shorts:
                        found[shorts[char]] = arg[pos:] or following
                    break
    return found


def early_color(argv: Sequence[str]) -> str:
    """
    The color mode for help and usage errors, which argparse prints before
    the arguments are parsed: -C/--color, then PR_MANAGER_COLOR, then the
    config file, then auto. Nothing fails here: an invalid or unreadable
    setting counts as unset (the full run reports it).
    """
    options = scan_options(argv, {"--color": "C", "--config": "c"})
    config: dict[str, str] = {}
    with contextlib.suppress(AppError):
        config = load_config(*config_path(options.get("--config")), quiet=True)
    levels = (options.get("--color"), os.environ.get(ENV_COLOR), config.get(ENV_COLOR))
    return next((mode for mode in levels if mode in COLOR_MODES), COLOR_MODES[0])


def reject_short_equals(
    parser: argparse.ArgumentParser, argv: Sequence[str], short_value_opts: str
) -> None:
    """Reject `-o=value`: under GNU rules only long options take `=`."""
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
            if char in short_value_opts:
                rest = chars[i + 1 :]
                if rest.startswith("="):
                    parser.error(
                        f"'-{char}=...' is not supported; use '-{char} VALUE', "
                        f"'-{char}VALUE' or the long form with '='"
                    )
                take_value = not rest
                break


def parse_states(values: Sequence[str] | None) -> list[str]:
    """
    Turn the -s/--state values (repeated, or separated by commas) into a list
    of PR states; `all` selects every state and none given means open.

    Raises:
        AppError: If a value is not a state
    """
    if not values:
        return ["open"]
    states: list[str] = []
    for chunk in values:
        for item in chunk.split(","):
            word = item.strip().lower()
            if not word:
                continue
            word = STATE_ALIASES.get(word, word)
            if word == "all":
                return list(PR_STATES)
            if word not in PR_STATES:
                raise AppError(
                    f"Invalid state '{word}' (use {', '.join(PR_STATES)}, all, "
                    "or the letters o, c, m)"
                )
            if word not in states:
                states.append(word)
    return states or ["open"]


def parse_since(value: str) -> str:
    """
    The moment (UTC, ISO 8601) a --since value means: a date (2026-11-28,
    2026.11.28 or 11/28/2026; its start in local time) or a period back from
    now (1d, 2w, 3mo, 1y).

    Raises:
        AppError: If it is neither, or in the future
    """
    text = value.strip().lower()
    now = datetime.now(timezone.utc)
    moment: datetime | None = None
    period = re.fullmatch(r"(\d{1,4})(d|w|mo|y)", text)
    if period:
        with contextlib.suppress(OverflowError):
            moment = now - timedelta(days=int(period[1]) * SINCE_UNITS[period[2]])
    for form in SINCE_DATES:
        with contextlib.suppress(ValueError, OverflowError):
            moment = datetime.strptime(text, form).astimezone()
    if moment is None:
        hint = "; months are 'mo'" if re.fullmatch(r"\d+m", text) else ""
        raise AppError(
            f"Invalid --since '{value}' (use a date such as 2026-11-28, 2026.11.28 "
            f"or 11/28/2026, or a period such as 1d, 2w, 3mo or 1y{hint})"
        )
    if moment > now:
        raise AppError(f"--since '{value}' is in the future")
    return iso_z(moment)


def parse_limit(spec: str | None) -> tuple[int, int | None]:
    """
    Parse -l/--limit: N (the first N repositories), N:M (repositories N+1 to
    M) or :M (same as M). Returns the slice bounds.

    Raises:
        AppError: If the value is malformed
    """
    if not spec:
        return 0, None
    start_text, sep, end_text = spec.partition(":")
    start = 0
    end: int | None
    try:
        if sep:
            start = int(start_text) if start_text else 0
            end = int(end_text) if end_text else None
        else:
            end = int(start_text)
    except ValueError as exc:
        raise AppError(f"Invalid --limit '{spec}' (use N, N:M or :M)") from exc
    if start < 0 or (end is not None and end < start):
        raise AppError(f"Invalid --limit '{spec}' (use N, N:M or :M)")
    return start, end


def compile_pattern(
    pattern: str | None, ignore_case: bool, option: str
) -> re.Pattern[str] | None:
    """Compile an extended-regex filter (matched anywhere, like grep -E)."""
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise AppError(f"Invalid {option} pattern '{pattern}': {exc}") from exc


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------


def read_secret_file(path: str, label: str) -> str:
    """Read a secret from a file ('-' for stdin)."""
    try:
        if path == "-":
            value = sys.stdin.read().strip()
        else:
            value = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise AppError(f"Cannot read {label} from {path}: {exc}") from exc
    if not value:
        raise AppError(f"Empty {label} in {path}")
    return value


def get_github_token(
    cli_token: str | None = None,
    token_file: str | None = None,
    config: dict[str, str] | None = None,
) -> str:
    """
    Get the GitHub token.

    Precedence: -k/--token or -K/--token-file, then the environment, then the
    config file; within the environment and the config file FILE__GITHUB_PAT
    (path to a file holding the token) wins over GITHUB_PAT.

    Raises:
        AppError: If there is no token or a token file is unusable
    """
    label = "GitHub token"
    if cli_token:
        warn(
            "-k/--token exposes the token in the process list and shell history; "
            f"prefer -K/--token-file, {GITHUB_TOKEN_FILE_ENV} or {GITHUB_TOKEN_ENV}"
        )
        return cli_token
    if token_file:
        return read_secret_file(token_file, label)
    if os.environ.get(GITHUB_TOKEN_FILE_ENV):
        return read_secret_file(os.environ[GITHUB_TOKEN_FILE_ENV], label)
    if os.environ.get(GITHUB_TOKEN_ENV):
        return os.environ[GITHUB_TOKEN_ENV]
    config = config or {}
    if config.get(GITHUB_TOKEN_FILE_ENV):
        return read_secret_file(config[GITHUB_TOKEN_FILE_ENV], label)
    if config.get(GITHUB_TOKEN_ENV):
        return config[GITHUB_TOKEN_ENV]
    raise MissingTokenError(
        "GitHub token not found. Provide it with -K/--token-file or -k/--token, "
        f"or set {GITHUB_TOKEN_FILE_ENV} or {GITHUB_TOKEN_ENV} in the "
        "environment or the config file."
    )


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------

PR_FIELDS = (
    "number title url state reviewDecision mergeable isDraft createdAt author { login } "
    # True when GitHub offers "Update branch": the head is behind its base
    "viewerCanUpdateBranch"
)
# The CI checks of the latest commit, counted by state without listing them
# (no extra cost); asked for only where open pull requests are read, since
# they are kept for those only
CHECKS_FIELDS = (
    "commits(last: 1) { nodes { commit { statusCheckRollup { contexts { "
    "checkRunCountsByState { state count } "
    "statusContextCountsByState { state count } } } } } }"
)
OPEN_PR_FIELDS = f"{PR_FIELDS} {CHECKS_FIELDS}"


def repo_prs_query(fields: str) -> str:
    """The query of a repository's pull requests in some states, a page at a
    time, with the pull request `fields`."""
    return (
        "query($owner: String!, $name: String!, $cursor: String, "
        "$states: [PullRequestState!]) { repository(owner: $owner, name: $name) { "
        "pullRequests(first: 100, after: $cursor, states: $states) { "
        f"nodes {{ {fields} }} pageInfo {{ hasNextPage endCursor }} }} }} }}"
    )


def search_prs_query(fields: str) -> str:
    """The search query of pull requests, with the pull request `fields`."""
    return (
        "query($q: String!, $first: Int!, $cursor: String) { "
        "search(query: $q, type: ISSUE, first: $first, after: $cursor) { "
        "issueCount pageInfo { hasNextPage endCursor } "
        f"nodes {{ ... on PullRequest {{ {fields} repository {{ name }} }} }} }} }}"
    )


PR_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
    f"{PR_FIELDS} id headRefName "
    "headRepository { nameWithOwner defaultBranchRef { name } } "
    # What GitHub would answer to deleting the branch: refUpdateRule is the
    # part of the branch protection non-admins see, rules the rulesets
    "headRef { refUpdateRule { allowsDeletions } rules(first: 100) { nodes { type } } } "
    "} } }"
)

STATE_QUALIFIERS = {
    "open": "is:open",
    "merged": "is:merged",
    "closed": "is:closed is:unmerged",
}


def rate_limit(response: requests.Response) -> tuple[str, str]:
    """
    Whether a response is a rate limit refusal: "primary" (the quota is used
    up), "secondary" (too many requests at once) or "" (neither), and what
    GitHub says about it. GraphQL may refuse with status 200 too.
    """
    status = response.status_code
    refused = status in (HTTP_FORBIDDEN, HTTP_TOO_MANY_REQUESTS)
    if not refused and (
        status >= HTTP_BAD_REQUEST or len(response.content) > LIMIT_BODY_MAX
    ):
        return "", ""
    body: Any = None
    with contextlib.suppress(ValueError):
        body = response.json()
    body = body if isinstance(body, dict) else {}
    errors = [e for e in body.get("errors") or [] if isinstance(e, dict)]
    texts = [body.get("message"), *(e.get("message") for e in errors)]
    message = "; ".join(str(text) for text in texts if text)
    if (refused or not body.get("data")) and "secondary rate limit" in message.lower():
        return "secondary", message
    if any(e.get("type") == "RATE_LIMITED" for e in errors):
        return "primary", message
    if refused and response.headers.get("X-RateLimit-Remaining") == "0":
        return "primary", message
    if status == HTTP_TOO_MANY_REQUESTS or (
        refused and response.headers.get("Retry-After")
    ):
        return "secondary", message
    return "", message


class Client:
    """A small GitHub API client: REST and GraphQL with retries for transient
    failures. One requests session per thread, so it can be shared by workers;
    a rate limit met by one of them holds back all of them."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.local = threading.local()
        self._login: str | None = None
        self.max_pauses = LIMIT_PAUSES
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.reason = ""  # why it was stopped
        self.pauses = 0
        self.resume_at = 0.0  # no request starts before this monotonic time
        self.next_start = 0.0
        self.spacing = 0.0  # seconds between request starts, once throttled

    def stop(self, reason: str) -> None:
        """Make the requests that wait or are still to come fail at once."""
        with self.lock:
            self.reason = self.reason or reason
        self.stopped.set()

    def wait_turn(self) -> float:
        """
        Wait for the pause and the spacing of a throttled client to pass.

        Returns:
            The monotonic time the request starts at

        Raises:
            RateLimitError: If the client was stopped
        """
        with self.lock:
            turn = max(time.monotonic(), self.resume_at, self.next_start)
            self.next_start = turn + self.spacing if self.spacing else 0.0
        while not self.stopped.is_set():
            now = time.monotonic()
            # another pause may have begun while waiting
            wake = max(turn, self.resume_at)
            if now >= wake:
                return now
            self.stopped.wait(wake - now)
        raise RateLimitError(self.reason)

    def throttled(self, message: str, retry_after: str, started: float) -> None:
        """
        Begin a pause after the secondary rate limit refused a request that
        started at `started`, or stop the client when there were too many.
        Refusals of requests sent before the pause belong to the same one.
        """
        said = message or "too many requests at once"
        with self.lock:
            if self.stopped.is_set() or started < self.resume_at:
                return
            pause = min(LIMIT_PAUSE * 2**self.pauses, LIMIT_PAUSE_MAX)
            if retry_after.isdigit():
                pause = max(int(retry_after), 1)
            self.pauses += 1
            give_up = self.pauses > self.max_pauses or pause > LIMIT_PAUSE_MAX
            if not give_up:
                self.resume_at = self.next_start = time.monotonic() + pause
                self.spacing = min(self.spacing * 2 or LIMIT_SPACING, LIMIT_SPACING_MAX)
        if give_up:
            self.stop(f"GitHub is still limiting requests: {said}")
            return
        end_progress()
        warn(
            f"GitHub is limiting requests: {said} Waiting {pause}s, then going on "
            f"more slowly (pause {self.pauses} of {self.max_pauses})"
        )

    def session(self) -> requests.Session:
        """The session of the calling thread."""
        if not hasattr(self.local, "session"):
            session = requests.Session()
            session.headers.update(
                {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": PROG_NAME,
                }
            )
            self.local.session = session
        session_obj: requests.Session = self.local.session
        return session_obj

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """
        Send a request, retrying server errors and connection failures with
        the RETRY_DELAYS backoff, and refusals by the secondary rate limit
        after a pause shared by all threads.

        Raises:
            RateLimitError: If the quota is used up, or the pauses did not help
            AppError: On another failure that retrying cannot fix (bad token)
                or when the retries run out
        """
        url = path if path.startswith("http") else f"{GITHUB_API}/{path.lstrip('/')}"
        last = "no response"
        attempt = 0
        while attempt <= len(RETRY_DELAYS):
            started = self.wait_turn()
            try:
                response = self.session().request(
                    method, url, timeout=REQUEST_TIMEOUT, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last = f"{type(exc).__name__}"
                logging.debug("%s %s -> %s", method, url, last)
            else:
                logging.debug("%s %s -> %s", method, url, response.status_code)
                if response.status_code == HTTP_UNAUTHORIZED:
                    raise AppError("GitHub rejected the token (401 Unauthorized)")
                limit, message = rate_limit(response)
                if limit == "secondary":
                    retry_after = response.headers.get("Retry-After", "")
                    self.throttled(message, retry_after, started)
                    continue
                if limit:
                    reset = response.headers.get("X-RateLimit-Reset", "")
                    when = ""
                    if reset.isdigit():
                        when = (
                            f"; resets at {datetime.fromtimestamp(int(reset)):%H:%M:%S}"
                        )
                    self.stop(f"GitHub rate limit exceeded{when}")
                    raise RateLimitError(self.reason)
                if response.status_code < HTTP_SERVER_ERROR:
                    return response
                last = f"HTTP {response.status_code}"
            if attempt < len(RETRY_DELAYS):
                logging.warning(
                    "%s %s failed (%s); retrying in %ss (attempt %s of %s)",
                    method,
                    path,
                    last,
                    RETRY_DELAYS[attempt],
                    attempt + 1,
                    len(RETRY_DELAYS) + 1,
                )
                time.sleep(RETRY_DELAYS[attempt])
            attempt += 1
        raise AppError(
            f"GitHub request failed after {len(RETRY_DELAYS) + 1} attempts: {method} "
            f"{path} ({last})"
        )

    def rest(self, method: str, path: str, **kwargs: Any) -> Any:
        """A REST call returning the decoded JSON body (None when empty)."""
        response = self.request(method, path, **kwargs)
        if response.status_code >= HTTP_BAD_REQUEST:
            message = ""
            with contextlib.suppress(ValueError):
                message = str(response.json().get("message", ""))
            raise AppError(
                f"GitHub API {method} {path}: {response.status_code} {message}".strip()
            )
        return response.json() if response.content else None

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """A GraphQL call returning its `data`. A reply that is not JSON (GitHub
        sends one with status 200 when a slow query gives out) is retried with
        the RETRY_DELAYS backoff."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            response = self.request(
                "POST", "graphql", json={"query": query, "variables": variables}
            )
            try:
                body = response.json()
                break
            except ValueError:
                last = f"a non-JSON response ({response.status_code})"
                if attempt == len(RETRY_DELAYS):
                    raise AppError(
                        f"GitHub GraphQL returned {last} {attempt + 1} times"
                    ) from None
                logging.warning(
                    "GitHub GraphQL returned %s; retrying in %ss (attempt %s of %s)",
                    last,
                    RETRY_DELAYS[attempt],
                    attempt + 1,
                    len(RETRY_DELAYS) + 1,
                )
                time.sleep(RETRY_DELAYS[attempt])
        if body.get("errors"):
            messages = "; ".join(str(e.get("message", e)) for e in body["errors"])
            raise AppError(f"GitHub GraphQL error: {messages}")
        data = body.get("data")
        if not isinstance(data, dict):
            said = f": {body['message']}" if body.get("message") else ""
            raise AppError(
                f"GitHub GraphQL returned no data ({response.status_code}){said}"
            )
        return data

    def login(self) -> str:
        """The login the token belongs to."""
        if self._login is None:
            self._login = str(self.rest("GET", "user")["login"])
        return self._login


def make_client(token: str) -> Client:
    """Create the API client (a seam for tests)."""
    return Client(token)


def list_org_repositories(
    client: Client, org: str, on_page: Callable[[int], None] | None = None
) -> list[dict[str, Any]]:
    """All repositories of the organization (name and archived flag);
    `on_page` is told how many were found after each page."""
    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = client.rest(
            "GET", f"orgs/{org}/repos", params={"per_page": 100, "page": page}
        )
        if not batch:
            break
        repos.extend(
            {"name": r["name"], "archived": bool(r.get("archived"))} for r in batch
        )
        if on_page:
            on_page(len(repos))
        if len(batch) < 100:
            break
        page += 1
    return repos


def normalize_pr(node: dict[str, Any]) -> dict[str, Any]:
    """The cached form of a GraphQL pull request: lowercase enums, no nulls."""
    return {
        "number": node["number"],
        "title": node.get("title") or "",
        "url": node.get("url") or "",
        "author": (node.get("author") or {}).get("login") or "ghost",
        "state": str(node.get("state") or "").lower(),
        "status": str(node.get("reviewDecision") or "").lower(),
        "mergeable": str(node.get("mergeable") or "").lower(),
        "draft": bool(node.get("isDraft")),
        "created_at": node.get("createdAt") or "",
        **behind_field(node),
        **checks_field(node),
    }


def behind_field(node: dict[str, Any]) -> dict[str, bool]:
    """The `behind` field of an open pull request: whether its head is behind
    the base branch, as far as GitHub tells (viewerCanUpdateBranch: also
    false where the token cannot update the branch, such as a fork that does
    not allow edits by maintainers). Not kept for the other states."""
    if str(node.get("state") or "").lower() != "open":
        return {}
    return {"behind": bool(node.get("viewerCanUpdateBranch"))}


# GitHub's check run and commit status states -> the group counted for them;
# the others (skipped, neutral, stale) are not counted, as on GitHub
CHECK_GROUPS = {
    "SUCCESS": 0,
    "FAILURE": 1,
    "TIMED_OUT": 1,
    "STARTUP_FAILURE": 1,
    "CANCELLED": 1,
    "ACTION_REQUIRED": 1,
    "ERROR": 1,
    "QUEUED": 2,
    "IN_PROGRESS": 2,
    "PENDING": 2,
    "WAITING": 2,
    "EXPECTED": 2,
}


def checks_field(node: dict[str, Any]) -> dict[str, list[int]]:
    """The `checks` field of an open pull request read with CHECKS_FIELDS:
    the [passed, failed, running] checks of its latest commit ([] without
    checks). Not kept for the other states, nor when not read."""
    if str(node.get("state") or "").lower() != "open" or "commits" not in node:
        return {}
    commits = (node.get("commits") or {}).get("nodes") or [{}]
    rollup = ((commits[-1] or {}).get("commit") or {}).get("statusCheckRollup")
    if not rollup:
        return {"checks": []}
    counts = [0, 0, 0]
    contexts = rollup.get("contexts") or {}
    for key in ("checkRunCountsByState", "statusContextCountsByState"):
        for item in contexts.get(key) or []:
            group = CHECK_GROUPS.get(str(item.get("state")))
            if group is not None:
                counts[group] += int(item.get("count") or 0)
    return {"checks": counts if any(counts) else []}


def checks_text(pr: dict[str, Any]) -> str:
    """The CHECKS cell without colors: passed/failed, with /running while
    some run; ? when not known yet, empty without checks or when not open."""
    if pr["state"] != "open":
        return ""
    if "checks" not in pr:
        return "?"
    if not pr["checks"]:
        return ""
    passed, failed, running = pr["checks"]
    return f"{passed}/{failed}" + (f"/{running}" if running else "")


def checks_cell(pr: dict[str, Any], width: int) -> str:
    """The CHECKS cell, padded to `width`: passed in green, failed in red and
    running in yellow (a 0 dim), the slashes in the default color."""
    text = checks_text(pr)
    if not pr.get("checks") or text == "?":
        return paint(f"{text:<{width}}", COLOR_DIM)
    numbers = text.split("/")
    colors = (COLOR_GREEN, COLOR_RED, COLOR_YELLOW)
    painted = "/".join(
        paint(n, COLOR_DIM if n == "0" else color)
        for n, color in zip(numbers, colors, strict=False)
    )
    return painted + " " * (width - len(text))


def behind_text(pr: dict[str, Any]) -> str:
    """The BEHIND cell: behind, ? when not known yet (cached before it was
    kept), empty when up to date or not open."""
    if pr["state"] != "open":
        return ""
    if "behind" not in pr:
        return "?"
    return "behind" if pr["behind"] else ""


def fetch_repository_prs(
    client: Client, org: str, repo: str, states: Sequence[str]
) -> list[dict[str, Any]]:
    """All pull requests of a repository in the given states."""
    prs: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = client.graphql(
            # Checks only for a scan of open pull requests: a scan of the
            # closed and merged ones would read them in vain
            repo_prs_query(OPEN_PR_FIELDS if set(states) == {"open"} else PR_FIELDS),
            {
                "owner": org,
                "name": repo,
                "cursor": cursor,
                "states": [s.upper() for s in states],
            },
        )
        connection = ((data.get("repository") or {}).get("pullRequests")) or {}
        prs.extend(normalize_pr(node) for node in connection.get("nodes") or [])
        info = connection.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return prs
        cursor = info.get("endCursor")


def fetch_pull_request(
    client: Client, org: str, repo: str, number: int
) -> dict[str, Any] | None:
    """One pull request with the details needed to merge it, or None."""
    data = client.graphql(PR_QUERY, {"owner": org, "name": repo, "number": number})
    node = (data.get("repository") or {}).get("pullRequest")
    if not node:
        return None
    pr = normalize_pr(node)
    pr["head_ref"] = node.get("headRefName") or ""
    pr["head_repo"] = (node.get("headRepository") or {}).get("nameWithOwner") or ""
    pr["id"] = node.get("id") or ""
    pr["keep_branch"] = keep_branch_reason(node, f"{org}/{repo}")
    return pr


def keep_branch_reason(node: dict[str, Any], repo: str) -> str:
    """Why the head branch of a pull request node read with PR_QUERY is not to
    be deleted: in another repository (a fork), already gone, the default
    branch, or protected by a rule against deletion; empty when deleting it
    should work."""
    head = node.get("headRefName") or ""
    head_repo = node.get("headRepository") or {}
    if not head:
        return "no branch"
    if str(head_repo.get("nameWithOwner") or "").lower() != repo.lower():
        return f"it is in {head_repo.get('nameWithOwner') or 'a deleted fork'}"
    if head == (head_repo.get("defaultBranchRef") or {}).get("name"):
        return "it is the default branch"
    ref = node.get("headRef")
    if not ref:
        return "it no longer exists"
    rule = ref.get("refUpdateRule")
    if rule and rule.get("allowsDeletions") is False:
        return "branch protection does not allow deleting it"
    rules = (ref.get("rules") or {}).get("nodes") or []
    if any((r or {}).get("type") == "DELETION" for r in rules):
        return "a ruleset does not allow deleting it"
    return ""


def fetch_prs_by_numbers(
    client: Client, org: str, repo: str, numbers: Sequence[int]
) -> dict[int, dict[str, Any] | None]:
    """The current form of specific pull requests of a repository (None for
    one that cannot be found), several per query using GraphQL aliases."""
    fresh: dict[int, dict[str, Any] | None] = {}
    for start in range(0, len(numbers), NUMBERS_CHUNK):
        chunk = numbers[start : start + NUMBERS_CHUNK]
        aliases = " ".join(
            f"pr{n}: pullRequest(number: {n}) {{ {OPEN_PR_FIELDS} }}" for n in chunk
        )
        query = (
            "query($owner: String!, $name: String!) { "
            f"repository(owner: $owner, name: $name) {{ {aliases} }} }}"
        )
        data = client.graphql(query, {"owner": org, "name": repo})
        repository = data.get("repository") or {}
        for n in chunk:
            node = repository.get(f"pr{n}")
            fresh[n] = normalize_pr(node) if node else None
    return fresh


def iso_z(moment: datetime) -> str:
    """A UTC time as GitHub search expects it."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def search_query(
    org: str,
    author: str | None,
    state: str,
    window: tuple[datetime, datetime] | None = None,
    since: str = "",
) -> str:
    """The search text for the pull requests of an org's active (not archived)
    repositories in a state (any when ''), optionally of one author, created
    within a time window and changed since a moment."""
    parts = [f"org:{org}", "is:pr", "archived:false"]
    if state:
        parts.append(STATE_QUALIFIERS[state])
    if since:
        # In this order a pull request that changes meanwhile moves no page
        parts += [f"updated:>={since}", "sort:created-asc"]
    if author:
        parts.append(f"author:{author}")
    if window:
        parts.append(f"created:{iso_z(window[0])}..{iso_z(window[1])}")
    return " ".join(parts)


def run_search(
    client: Client,
    query: str,
    probe: bool = False,
    accept_over: bool = False,
    on_page: Callable[[list[tuple[str, dict[str, Any]]], int], None] | None = None,
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    """
    Run one search and collect its results as (repository, pull request).

    Returns the number of matches and the results; the results are left empty
    when only counting (`probe`) or when there are more matches than GitHub
    returns for one query (unless `accept_over`), so the caller can split it.
    `on_page` is given the results so far and how many match after each page.
    """
    found: list[tuple[str, dict[str, Any]]] = []
    cursor: str | None = None
    opened = STATE_QUALIFIERS["open"] in query.split()
    while True:
        data = client.graphql(
            search_prs_query(OPEN_PR_FIELDS if opened else PR_FIELDS),
            {"q": query, "first": 1 if probe else SEARCH_PAGE, "cursor": cursor},
        )
        result = data.get("search") or {}
        count = int(result.get("issueCount") or 0)
        if probe or (count > SEARCH_LIMIT and not accept_over):
            return count, []
        for node in result.get("nodes") or []:
            if node and node.get("number") is not None:
                found.append((node["repository"]["name"], normalize_pr(node)))
        if on_page:
            on_page(found, count)
        info = result.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return count, found
        cursor = info.get("endCursor")


def search_all(
    client: Client,
    org: str,
    author: str | None,
    state: str,
    on_progress: Callable[[int, int, int], None] | None = None,
    since: str = "",
) -> list[tuple[str, dict[str, Any]]]:
    """
    Every pull request of an org in a state (any when ''), of one author or of
    everyone, optionally only those changed since a moment.
    A query that matches more than GitHub returns is split into halves by
    creation time until every part fits. `on_progress` is told how many were
    found, how many there are in all and in how many repositories.
    """
    found: list[tuple[str, dict[str, Any]]] = []
    total = 0

    def visit(window: tuple[datetime, datetime] | None) -> None:
        nonlocal total
        base = len(found)

        def page(items: list[tuple[str, dict[str, Any]]], count: int) -> None:
            if on_progress:
                repos = {repo for repo, _ in (*found, *items)}
                on_progress(base + len(items), total or count, len(repos))

        query = search_query(org, author, state, window, since)
        count, items = run_search(client, query, on_page=page)
        if window is None:
            total = count
        if count <= SEARCH_LIMIT:
            found.extend(items)
            return
        start, end = window or (SEARCH_EPOCH, datetime.now(timezone.utc))
        seconds = (end - start).total_seconds()
        if seconds < 2:
            warn(
                f"{count} pull requests were created within one second; some are "
                "missing"
            )
            found.extend(run_search(client, query, accept_over=True)[1])
            return
        middle = start + timedelta(seconds=int(seconds // 2))
        visit((start, middle))
        visit((middle + timedelta(seconds=1), end))

    visit(None)
    return found


def search_label(state: str, repos: int) -> str:
    """What the numbers of a search progress bar count."""
    return f"{state} pull requests processed ({repos} repositories)"


def search_author_prs(
    client: Client,
    org: str,
    author: str,
    states: Sequence[str],
    on_progress: Callable[[int, int, str], None] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """The pull requests of one author in the given states; a bot is found
    by its `app/` name when its plain login matches nothing."""
    found: list[tuple[str, dict[str, Any]]] = []
    for state in states:

        def progress(done: int, total: int, repos: int, state: str = state) -> None:
            if on_progress:
                on_progress(done, total, search_label(state, repos))

        items = search_all(client, org, author, state, progress)
        if not items and not author.startswith("app/"):
            items = search_all(client, org, f"app/{author}", state, progress)
        found.extend(items)
    return found


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def cache_file_path(value: str, org: str) -> Path:
    """The cache file: the --cache-file setting (`~` expanded, relative to the
    current directory) or ${XDG_CACHE_HOME:-~/.cache}/pr-manager/<org>.json."""
    if value:
        return Path(value).expanduser().resolve()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / PROG_NAME / f"{org}.json"


def now_iso() -> str:
    """The current UTC time as an ISO 8601 string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def empty_cache(org: str) -> dict[str, Any]:
    """A cache without repositories."""
    return {
        "schema": CACHE_SCHEMA,
        "org": org,
        "updated_at": "",
        "login": "",
        "coverage": {},
        "active": [],
        "repos": {},
    }


def load_cache(path: Path, org: str) -> dict[str, Any]:
    """
    Read the cache file (an empty cache when it does not exist).

    Raises:
        AppError: If the file is unreadable or belongs to another organization
            or schema
    """
    if not path.is_file():
        logging.info("No cache file at %s yet", path)
        return empty_cache(org)
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AppError(
            f"Cannot read cache {path}: {exc}; delete it and run sync"
        ) from exc
    if not isinstance(cache, dict) or cache.get("schema") != CACHE_SCHEMA:
        raise AppError(f"Unsupported cache format in {path}; delete it and run sync")
    if cache.get("org") != org:
        raise AppError(
            f"Cache {path} is for {cache.get('org')}, not {org}; use another "
            f"--cache-file"
        )
    cache.setdefault("login", "")
    cache.setdefault("coverage", {})
    cache.setdefault("active", [])  # added later; filled by the next sync
    return cache


def save_cache(path: Path, cache: dict[str, Any], touch: bool = True) -> None:
    """Write the cache atomically (parent directories are created); `touch`
    records the time as the last update from GitHub."""
    if touch:
        cache["updated_at"] = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(cache, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    logging.info("Saved the cache to %s", path)


def needs_scan(cache: dict[str, Any], repo: str, states: Sequence[str]) -> bool:
    """Whether a repository was not scanned for the states yet; all of them
    must have been collected in one scan, whose time (`full_at`) is known."""
    entry = cache["repos"].get(repo, {})
    if set(states) == set(PR_STATES):
        return not entry.get("full_at")
    return not set(states) <= set(entry.get("states", []))


def complete_since(cache: dict[str, Any]) -> str:
    """The moment up to which every change is in the cache ('' when not
    everything was collected yet)."""
    if not cache.get("complete"):
        return ""
    moments = [e["full_at"] for e in cache["repos"].values() if e.get("full_at")]
    return min(moments, default="")


def mark_complete(cache: dict[str, Any]) -> bool:
    """Record that everything was collected, if so; True when it is new."""
    if cache.get("complete") or not cache["active"]:
        return False
    if any(needs_scan(cache, name, PR_STATES) for name in cache["active"]):
        return False
    cache["complete"] = True
    return True


def apply_changes(
    cache: dict[str, Any],
    opened: Sequence[tuple[str, dict[str, Any]]],
    changed: Sequence[tuple[str, dict[str, Any]]],
) -> None:
    """Store all open pull requests (the cached open ones are replaced) and
    the changed ones in any state, each once, in the cached repositories. A
    changed one still open keeps the checks the search of open ones read
    (the search of changed ones, in any state, does not ask for them)."""
    by_repo: dict[str, dict[int, dict[str, Any]]] = {}
    for repo, pr in (*opened, *changed):
        known = by_repo.setdefault(repo, {})
        before = known.get(pr["number"])
        if before and "checks" in before and pr["state"] == "open":
            pr = {**pr, "checks": before["checks"]}
        known[pr["number"]] = pr
    for name, entry in cache["repos"].items():
        fresh = by_repo.get(name, {})
        kept = [
            pr
            for pr in entry["prs"]
            if pr["state"] != "open" and pr["number"] not in fresh
        ]
        entry["prs"] = kept + list(fresh.values())


def apply_scan(
    cache: dict[str, Any],
    repo: str,
    prs: list[dict[str, Any]],
    states: Sequence[str],
    started: str,
) -> None:
    """
    Store the pull requests found for a repository: the cached ones in the
    scanned states are replaced, so a PR that left a state (e.g. was merged)
    disappears from it; PRs in other states are kept. `started` is when the
    scan began: later changes may be missing.
    """
    entry = cache["repos"].setdefault(repo, {"states": [], "prs": []})
    kept = [pr for pr in entry["prs"] if pr["state"] not in states]
    entry["prs"] = kept + prs
    entry["states"] = sorted(set(entry["states"]) | set(states))
    if set(states) == set(PR_STATES):
        entry["full_at"] = started
    entry["scanned_at"] = now_iso()


def mark_coverage(cache: dict[str, Any], who: str, states: Sequence[str]) -> None:
    """Record that all pull requests of an author ('*' for everyone) in the
    states were collected."""
    covered = cache["coverage"].setdefault(who.lower(), {})
    for state in states:
        covered[state] = now_iso()


def has_coverage(
    cache: dict[str, Any], author: str | None, states: Sequence[str]
) -> bool:
    """Whether the cache holds the pull requests of the author (or of everyone
    when None) in all the states: collected for them or for everyone, or
    scanned in a repository for the states."""
    covered = cache["coverage"]
    owners = ["*"] + ([author.lower()] if author else [])
    if all(any(s in covered.get(o, {}) for o in owners) for s in states):
        return True
    return any(set(states) <= set(e["states"]) for e in cache["repos"].values())


def unscanned_repositories(
    cache: dict[str, Any], author: str | None, states: Sequence[str]
) -> tuple[list[str], list[str]]:
    """
    Where the cache may lack pull requests of the author (of everyone when
    None): the states not collected for all repositories, and the known
    repositories not scanned for them. Both are empty when nothing lacks.
    """
    covered = cache["coverage"]
    owners = ["*"] + ([author.lower()] if author else [])
    lacking = [s for s in states if not any(s in covered.get(o, {}) for o in owners)]
    repos = cache["repos"]
    names = [
        name
        for name in sorted({*cache["active"], *repos})
        if not set(lacking) <= set(repos.get(name, {}).get("states", []))
    ]
    return (lacking, names) if names else ([], [])


def apply_search(
    cache: dict[str, Any],
    author: str | None,
    states: Sequence[str],
    found: Sequence[tuple[str, dict[str, Any]]],
    repos: Sequence[str] = (),
) -> None:
    """
    Store the result of searching the pull requests of an author (everyone
    when None) in the states: the cached ones of that author in those states
    are replaced, so one that left a state disappears from it. For everyone,
    `repos` are marked as scanned for the states.
    """
    who = author.lower() if author else None
    for entry in cache["repos"].values():
        entry["prs"] = [
            pr
            for pr in entry["prs"]
            if not (
                pr["state"] in states and (who is None or pr["author"].lower() == who)
            )
        ]
    for repo, pr in found:
        cache["repos"].setdefault(repo, {"states": [], "prs": []})["prs"].append(pr)
    mark_coverage(cache, author or "*", states)
    if author is None:
        for name in repos:
            entry = cache["repos"].setdefault(name, {"states": [], "prs": []})
            entry["states"] = sorted(set(entry["states"]) | set(states))
            entry["scanned_at"] = now_iso()


def apply_refresh(
    cache: dict[str, Any],
    repo: str,
    fresh: dict[int, dict[str, Any] | None],
    keep_states: Sequence[str],
) -> None:
    """
    Replace cached pull requests by their current form. One that cannot be
    found, or that moved to a state the cache does not track (neither a
    requested state nor a scanned state of the repository), is dropped.
    """
    entry = cache["repos"].get(repo)
    if not entry:
        return
    kept = []
    for pr in entry["prs"]:
        if pr["number"] not in fresh:
            kept.append(pr)
            continue
        live = fresh[pr["number"]]
        if live is None:
            continue
        if live["state"] in (pr["state"], *keep_states, *entry["states"]):
            kept.append(live)
    entry["prs"] = kept


def remove_cached_pr(cache: dict[str, Any], repo: str, number: int) -> None:
    """Drop a pull request from the cache."""
    entry = cache["repos"].get(repo)
    if entry:
        entry["prs"] = [pr for pr in entry["prs"] if pr["number"] != number]


# ---------------------------------------------------------------------------
# Selecting repositories and pull requests
# ---------------------------------------------------------------------------


def select_repositories(names: Sequence[str], args: argparse.Namespace) -> list[str]:
    """Apply -r, -e and -l (in this order) to repository names."""
    include = compile_pattern(args.repo, args.ignore_case, "--repo")
    exclude = compile_pattern(args.exclude_repo, args.ignore_case, "--exclude-repo")
    chosen = sorted(names)
    if include:
        chosen = [n for n in chosen if include.search(n)]
    if exclude:
        chosen = [n for n in chosen if not exclude.search(n)]
    start, end = parse_limit(args.limit)
    return chosen[start:end]


@dataclass
class Row:
    """A pull request with its repository, as listed and merged."""

    repo: str
    pr: dict[str, Any]


def select_pull_requests(
    cache: dict[str, Any],
    args: argparse.Namespace,
    states: Sequence[str],
    author: str | None,
    volatile: bool = True,
) -> list[Row]:
    """
    The cached pull requests matching the filters, in this order: repository
    (-r, -e, -l), then state, author, title (-t, -T), status and mergeable.
    Without `volatile` the status and mergeable filters are left out, to pick
    the pull requests to refresh before those values are known to be current.
    """
    title_in = compile_pattern(args.title, args.ignore_case, "--title")
    title_out = compile_pattern(args.exclude_title, args.ignore_case, "--exclude-title")
    status_ok = (
        STATUS_FILTERS[args.status]
        if volatile and getattr(args, "status", None)
        else None
    )
    merge_ok = (
        MERGEABLE_FILTERS[args.mergeable]
        if volatile and getattr(args, "mergeable", None)
        else None
    )
    rows: list[Row] = []
    for repo in select_repositories(list(cache["repos"]), args):
        for pr in cache["repos"][repo]["prs"]:
            if pr["state"] not in states:
                continue
            if author and pr["author"].lower() != author.lower():
                continue
            if title_in and not title_in.search(pr["title"]):
                continue
            if title_out and title_out.search(pr["title"]):
                continue
            if status_ok and not status_ok(pr["status"]):
                continue
            if merge_ok and not merge_ok(pr["mergeable"]):
                continue
            rows.append(Row(repo, pr))
    return rows


def age_seconds(created_at: str) -> float:
    """Seconds since the PR was created (0 when unknown)."""
    try:
        created = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return 0.0
    return max((datetime.now(timezone.utc) - created).total_seconds(), 0.0)


def format_age(created_at: str) -> str:
    """A short age such as 5m, 3h, 12d or 4mo."""
    if not created_at:
        return "?"
    seconds = age_seconds(created_at)
    for limit, size, unit in (
        (60, 1, "s"),
        (3600, 60, "m"),
        (86400, 3600, "h"),
        (2592000, 86400, "d"),
    ):
        if seconds < limit:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds // 2592000)}mo"


def format_duration(seconds: float) -> str:
    """
    A readable duration such as `1 hr 2 min 56 sec`, `1 day 2 hrs`,
    `1 mo 3 days` or `1 yr 3 mo`: the larger the first unit, the fewer
    details. A year has 365 days and a month a twelfth of that.
    """
    total = int(seconds)
    days = total // 86400
    years, rest = divmod(days, 365)
    months = rest * 12 // 365
    if years:
        parts = [(years, "yr"), (months, "mo")]
    elif months:
        parts = [(months, "mo"), (rest - months * 365 // 12, "day")]
    elif days:
        parts = [(days, "day"), (total % 86400 // 3600, "hr")]
    else:
        parts = [
            (total // 3600, "hr"),
            (total % 3600 // 60, "min"),
            (total % 60, "sec"),
        ]
    plural = ("yr", "day", "hr")
    texts = [
        f"{count} {unit}{'s' if count > 1 and unit in plural else ''}"
        for count, unit in parts
        if count
    ]
    return " ".join(texts) or "0 sec"


def format_moment(moment: str) -> str:
    """A cached UTC time as the local date and time and how long ago it was."""
    try:
        utc = datetime.strptime(moment, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return "never"
    local = utc.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    return f"{local} ({format_duration(age_seconds(moment))} ago)"


def sort_rows(rows: list[Row], field: str, reverse: bool) -> list[Row]:
    """Sort rows; age ascending means newest first, the others A to Z."""
    keys: dict[str, Callable[[Row], Any]] = {
        "repo": lambda r: (r.repo.lower(), r.pr["number"]),
        "author": lambda r: (r.pr["author"].lower(), r.repo.lower(), r.pr["number"]),
        "age": lambda r: (age_seconds(r.pr["created_at"]), r.repo.lower()),
        "status": lambda r: (r.pr["status"], r.repo.lower(), r.pr["number"]),
        "state": lambda r: (r.pr["state"], r.repo.lower(), r.pr["number"]),
        "mergeable": lambda r: (r.pr["mergeable"], r.repo.lower(), r.pr["number"]),
        # Behind first, then unknown, then the others
        "behind": lambda r: (
            {"behind": 0, "?": 1}.get(behind_text(r.pr), 2),
            r.repo.lower(),
            r.pr["number"],
        ),
        # Most failed first, then most running, then most passed; unknown
        # and without checks last
        "checks": lambda r: (
            (0, -r.pr["checks"][1], -r.pr["checks"][2], -r.pr["checks"][0])
            if r.pr["state"] == "open" and r.pr.get("checks")
            else (1, 0, 0, 0),
            r.repo.lower(),
            r.pr["number"],
        ),
    }
    return sorted(rows, key=keys[field], reverse=reverse)


STATUS_COLORS = {
    "approved": COLOR_GREEN,
    "review_required": COLOR_YELLOW,
    "changes_requested": COLOR_RED,
}
MERGEABLE_COLORS = {
    "mergeable": COLOR_GREEN,
    "conflicting": COLOR_RED,
    "unknown": COLOR_YELLOW,
}
STATE_COLORS = {"open": COLOR_GREEN, "merged": COLOR_BLUE, "closed": COLOR_RED}
BEHIND_COLORS = {"behind": COLOR_YELLOW, "": ""}


# Table drawing: the sort arrows (ascending, descending) and the line under the
# header, for terminals that can show them and as ASCII for the others
SORT_ARROWS = {
    True: {False: "\u25b2", True: "\u25bc"},
    False: {False: "^", True: "v"},
}
RULES = {True: "\u2500", False: "-"}


def unicode_ok(stream: Any = None) -> bool:
    """Whether the stream's encoding (the locale's when it has none) can show
    the table drawing characters."""
    stream = stream or sys.stdout
    encoding = getattr(stream, "encoding", None) or locale.getpreferredencoding(False)
    try:
        (SORT_ARROWS[True][False] + SORT_ARROWS[True][True] + RULES[True]).encode(
            encoding
        )
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def render_table(
    rows: Sequence[Row],
    hidden: set[str],
    width: int,
    sort: str = "repo",
    reverse: bool = False,
    unicode: bool = True,
    url: bool = True,
) -> list[str]:
    """
    A table of the rows: the sorted column carries an arrow in its header
    (up for ascending, down for descending), the TITLE column takes the width
    that is left and the URL comes last (unless not `url`). Columns named in
    `hidden` are left out. The first two lines are the header and a rule.
    """
    columns: list[tuple[str, Callable[[Row], str], dict[str, str] | None]] = [
        ("REPO", lambda r: r.repo, None),
        ("PR#", lambda r: str(r.pr["number"]), None),
        ("AUTHOR", lambda r: r.pr["author"], None),
        ("STATE", lambda r: r.pr["state"], STATE_COLORS),
        ("STATUS", lambda r: r.pr["status"] or "none", STATUS_COLORS),
        ("MERGEABLE", lambda r: r.pr["mergeable"] or "?", MERGEABLE_COLORS),
        ("BEHIND", lambda r: behind_text(r.pr), BEHIND_COLORS),
        ("CHECKS", lambda r: checks_text(r.pr), None),
        ("AGE", lambda r: format_age(r.pr["created_at"]), None),
    ]
    columns = [c for c in columns if c[0].lower() not in hidden]
    arrow = SORT_ARROWS[unicode][reverse]
    names = [
        f"{name} {arrow}" if name.lower() == sort else name for name, _, _ in columns
    ]
    cells = [
        [
            get(r) + (" (draft)" if name == "PR#" and r.pr["draft"] else "")
            for name, get, _ in columns
        ]
        for r in rows
    ]
    widths = [
        max(len(names[i]), *(len(row[i]) for row in cells)) for i in range(len(columns))
    ]
    url_width = max(len("URL"), *(len(r.pr["url"]) for r in rows)) if url else 0
    fixed = sum(widths) + 2 * len(widths) + (url_width + 2 if url else 0)
    longest = max(len("TITLE"), *(len(r.pr["title"]) for r in rows))
    title_width = max(min(longest, width - fixed), 20)

    header = "  ".join(f"{n:<{w}}" for n, w in zip(names, widths, strict=True))
    header += f"  {'TITLE':<{title_width}}" + ("  URL" if url else "")
    rule = len(header) - len("URL") + url_width if url else len(header)
    lines = [paint(header, COLOR_BOLD), paint(RULES[unicode] * rule, COLOR_DIM)]
    for row, cell in zip(rows, cells, strict=True):
        parts = []
        for (name, _, palette), w, text in zip(columns, widths, cell, strict=True):
            if name == "CHECKS":
                parts.append(checks_cell(row.pr, w))
                continue
            color = ""
            if palette is not None:
                raw = {
                    "STATE": row.pr["state"],
                    "STATUS": row.pr["status"],
                    "MERGEABLE": row.pr["mergeable"],
                    "BEHIND": behind_text(row.pr),
                }[name]
                color = palette.get(raw, COLOR_DIM)
            parts.append(paint(f"{text:<{w}}", color))
        title = row.pr["title"]
        if len(title) > title_width:
            title = title[: title_width - 3] + "..."
        line = f"{'  '.join(parts)}  {title:<{title_width}}"
        lines.append(f"{line}  {paint(row.pr['url'], COLOR_LINK)}" if url else line)
    return lines


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


BAR_WIDTH = 20
BAR_FULL, BAR_EMPTY = "\u2588", "\u2591"


def render_bar(share: float, unicode: bool, width: int = BAR_WIDTH) -> tuple[str, str]:
    """
    The filled and the empty part of a progress bar for a share from 0 to 1:
    full and light blocks on a terminal that can show them, otherwise
    [====>   ] in ASCII (the brackets belong to the filled and empty parts).
    """
    whole = round(share * width)
    if not unicode:
        head = ">" if 0 < whole < width else ""
        return "[" + "=" * whole + head, " " * (width - whole - len(head)) + "]"
    return BAR_FULL * whole, BAR_EMPTY * (width - whole)


ANSI_RE = re.compile(r"(\033\[[0-9;]*m)")


def truncate_visible(text: str, width: int) -> str:
    """Cut text to `width` visible characters; color codes take no room."""
    out: list[str] = []
    room = width
    for piece in ANSI_RE.split(text):
        if ANSI_RE.fullmatch(piece):
            out.append(piece)
        else:
            out.append(piece[: max(room, 0)])
            room -= len(piece)
    return "".join(out)


STATUS_HINT = [""]  # shown at the end of every status line


@contextlib.contextmanager
def status_hint(text: str, hint: str) -> Iterator[None]:
    """Show `text` on the status line until there is progress to show, and
    `hint` at its end as long as the block runs; nothing of it remains."""
    STATUS_HINT[0] = hint
    try:
        terminal_status(text)
        yield
    finally:
        STATUS_HINT[0] = ""
        end_progress()


def terminal_status(text: str) -> None:
    """Replace the status line on stderr with `text` (terminals only)."""
    if sys.stderr.isatty():
        if STATUS_HINT[0]:
            text += paint(f"  ({STATUS_HINT[0]})", COLOR_DIM, stderr=True)
        width = shutil.get_terminal_size((80, 24)).columns - 1
        line = truncate_visible(text, width)
        print(f"\r\033[K{line}", end="", file=sys.stderr, flush=True)


def end_progress() -> None:
    """Clear the status line (terminals only)."""
    if sys.stderr.isatty():
        print("\r\033[K", end="", file=sys.stderr, flush=True)


def terminal_progress(done: int, total: int, label: str) -> None:
    """A progress bar with a counter and a label on one line of stderr
    (terminals only)."""
    if not sys.stderr.isatty():
        return
    share = min(done / total, 1.0) if total else 1.0
    filled, empty = render_bar(share, unicode_ok(sys.stderr))
    bar = paint(filled, COLOR_GREEN, stderr=True) + paint(empty, COLOR_DIM, stderr=True)
    terminal_status(f"{bar} {int(share * 100):3d}% {done}/{total} {label}")


def cancel_all(futures: Iterable[Future[Any]]) -> None:
    """Drop the work that has not started yet."""
    for future in futures:
        future.cancel()


@contextlib.contextmanager
def stop_on_interrupt(client: Client, futures: Iterable[Future[Any]]) -> Iterator[None]:
    """On Ctrl-C, do not start or wait for the rest of the work."""
    try:
        yield
    except KeyboardInterrupt:
        cancel_all(futures)
        client.stop("Interrupted")
        end_progress()
        print(f"{stamp()} Stopping; waiting for the requests under way")
        raise


def resume_command(args: argparse.Namespace, states: Sequence[str]) -> str:
    """The sync command that scans only what was not scanned yet for the
    states, with the same repositories, organization and files."""
    every = len(states) == len(PR_STATES)
    command = [PROG_NAME, "sync", "-s", "all" if every else ",".join(states), "-N"]
    workers = min(args.workers, RESUME_WORKERS)
    command += ["-w", str(workers)]
    if "org" in args.given:  # otherwise the setting has it
        command += ["-O", args.org]
    for flag, value in (
        ("-r", args.repo),
        ("-e", args.exclude_repo),
        ("-l", args.limit),
        ("-c", args.config),
        ("-D", args.cache_file),
        ("-K", args.token_file),
    ):
        if value:
            command += [flag, str(value)]
    if args.ignore_case:
        command.append("-i")
    elif args.repo or args.exclude_repo:
        command.append("--no-ignore-case")  # the setting may say otherwise
    return shlex.join(command)


def everything_args(args: argparse.Namespace) -> argparse.Namespace:
    """The arguments for collecting everything: every repository, and few
    workers (unless given on the command line) to stay within GitHub's
    limits."""
    ns = argparse.Namespace(**vars(args))
    ns.repo = ns.exclude_repo = ns.limit = None
    ns.ignore_case = False
    if "workers" not in args.given:
        ns.workers = min(args.workers, RESUME_WORKERS)
    return ns


def coverage_gap(
    args: argparse.Namespace,
    cache: dict[str, Any],
    author: str | None,
    states: Sequence[str],
) -> tuple[str, str]:
    """
    Whether the selected repositories were only partly scanned for the
    states, so that the list misses pull requests: a text saying so and the
    command that scans the rest ('' and '' when nothing is missing).
    """
    lacking, names = unscanned_repositories(cache, author, states)
    scope = select_repositories(sorted({*cache["active"], *cache["repos"]}), args)
    missing = set(names) & set(scope)
    if not missing:
        return "", ""
    text = (
        f"{', '.join(lacking)} pull requests are incomplete: "
        f"{len(scope) - len(missing)} of {len(scope)} repositories were scanned"
    )
    return text, resume_command(args, lacking)


def scan_repositories(
    client: Client,
    cache: dict[str, Any],
    cache_file: Path,
    args: argparse.Namespace,
    scope: Sequence[str],
    states: Sequence[str],
) -> list[str]:
    """
    Scan repositories for their pull requests in the states, in parallel,
    saving the cache as it goes.

    Returns:
        The failures, one text per repository that could not be scanned

    Raises:
        RateLimitError: If GitHub stopped the scan; what was scanned is saved
    """
    failures: list[str] = []
    started = now_iso()
    done = scanned = 0
    limit: RateLimitError | None = None
    try:
        with ThreadPoolExecutor(max_workers=max(args.workers, 1)) as pool:
            futures = {
                pool.submit(fetch_repository_prs, client, args.org, n, states): n
                for n in scope
            }
            with stop_on_interrupt(client, futures):
                for future in as_completed(futures):
                    if future.cancelled():
                        continue
                    name = futures[future]
                    done += 1
                    try:
                        found = future.result()
                        logging.debug("%s: %s pull requests", name, len(found))
                        apply_scan(cache, name, found, states, started)
                        scanned += 1
                    except RateLimitError as exc:
                        limit = limit or exc
                        cancel_all(futures)
                        continue
                    except AppError as exc:
                        failures.append(f"{name}: {exc}")
                    terminal_progress(done, len(scope), "repositories scanned")
                    if done % SAVE_EVERY == 0:
                        save_cache(cache_file, cache)
    finally:
        end_progress()
        save_cache(cache_file, cache)
    for failure in failures:
        print(f"{paint('Failed', COLOR_RED_BOLD)} {failure}", file=sys.stderr)
    if limit:
        raise RateLimitError(
            f"{str(limit).rstrip('.')}. Stopped after {scanned} of {len(scope)} "
            "repositories, which are saved"
        )
    return failures


def search_is_cheaper(
    client: Client, org: str, states: Sequence[str], repositories: int
) -> bool:
    """Whether collecting everyone's pull requests by search needs fewer API
    calls than scanning the repositories one by one."""
    calls = 0
    for state in states:
        count = run_search(client, search_query(org, None, state), probe=True)[0]
        calls += max(1, -(-count // SEARCH_PAGE)) + count // SEARCH_LIMIT
    logging.info("Search needs about %s calls, scanning %s", calls, repositories)
    return calls < repositories


def update_repositories(client: Client, cache: dict[str, Any], org: str) -> list[str]:
    """
    List the repositories of the organization and remove the deleted and
    archived ones, with their pull requests, from the cache (not saved yet).

    Returns:
        The names of the active (not archived) repositories
    """
    print(f"{stamp()} Listing repositories of {org}")
    try:
        repos = list_org_repositories(
            client, org, lambda n: terminal_status(f"{n} repositories so far")
        )
    finally:
        end_progress()
    active = [r["name"] for r in repos if not r["archived"]]
    if not repos:
        # More likely a token that lost its access than an empty organization
        warn(f"GitHub lists no repositories in {org}; keeping the cached ones")
        return active
    known = {*cache["active"], *cache["repos"]}
    cache["active"] = sorted(active)
    new = [name for name in active if name not in known] if known else []
    summary = (
        f"{stamp()} Found {len(repos)} repositories in {org}: "
        f"{len(active)} active, {len(repos) - len(active)} archived"
    )
    if new:
        names = f" ({', '.join(new)})" if len(new) <= NEW_NAMES_SHOWN else ""
        summary += f", {len(new)} new since the last check{names}"
    print(summary)
    pruned = [name for name in list(cache["repos"]) if name not in active]
    for name in pruned:
        del cache["repos"][name]
    if pruned:
        print(
            f"{stamp()} Removed {len(pruned)} deleted or archived repositories from "
            f"the cache"
        )
    return active


def sync_cache(
    client: Client,
    cache: dict[str, Any],
    cache_file: Path,
    args: argparse.Namespace,
    states: Sequence[str],
    new_only: bool,
) -> list[str]:
    """
    Refresh the cache: prune repositories that were deleted or archived, then
    collect the pull requests of the repositories in scope (all of them, or
    with `new_only` only those not yet scanned for these states). All
    repositories are collected by search when that needs fewer calls.

    Returns:
        The failures, one text per repository that could not be scanned
    """
    started = now_iso()
    if set(states) == set(PR_STATES):
        client.max_pauses = LIMIT_PAUSES_LONG
    active = update_repositories(client, cache, args.org)
    scope = select_repositories(active, args)
    if new_only:
        scope = [n for n in scope if needs_scan(cache, n, states)]
    if not scope:
        print(f"{stamp()} Nothing to scan")
        mark_complete(cache)
        save_cache(cache_file, cache)
        return []

    everything = not (new_only or args.repo or args.exclude_repo or args.limit)
    found: list[tuple[str, dict[str, Any]]] | None = None
    if everything:
        try:
            print(f"{stamp()} Counting pull requests ({', '.join(states)})")
            if search_is_cheaper(client, args.org, states, len(active)):
                print(f"{stamp()} Searching all pull requests ({', '.join(states)})")
                found = []
                for state in states:

                    def progress(
                        done: int, total: int, repos: int, state: str = state
                    ) -> None:
                        terminal_progress(done, total, search_label(state, repos))

                    found.extend(search_all(client, args.org, None, state, progress))
        except RateLimitError as exc:
            # Scanning would be refused too
            raise RateLimitError(
                f"{str(exc).rstrip('.')}. Nothing was changed in the cache; run it "
                "again in a few minutes"
            ) from exc
        except AppError as exc:
            end_progress()
            warn(f"The search failed ({exc}); scanning the repositories instead")
        finally:
            end_progress()
    failures: list[str] = []
    if found is not None:
        apply_search(cache, None, states, found, active)
        if set(states) == set(PR_STATES):
            for name in active:
                cache["repos"][name]["full_at"] = started
        save_cache(cache_file, cache)
    else:
        print(
            f"{stamp()} Scanning {len(scope)} of {len(active)} repositories "
            f"({', '.join(states)})"
        )
        try:
            failures = scan_repositories(client, cache, cache_file, args, scope, states)
        except RateLimitError as exc:
            # -N goes on only where something was never scanned for the states
            left = any(needs_scan(cache, n, states) for n in scope)
            how = f" with: {resume_command(args, states)}" if left else " by rerunning"
            raise RateLimitError(f"{exc}. Continue in a few minutes{how}") from exc
    total_prs = sum(len(e["prs"]) for e in cache["repos"].values())
    print(
        f"{stamp()} Collected {len(scope) - len(failures)} of {len(active)} active "
        f"repositories, {total_prs} pull requests cached in {cache_file}"
    )
    if mark_complete(cache):
        save_cache(cache_file, cache)
        print(
            f"{stamp()} Everything is collected; from now on full updates only ask "
            "for what changed"
        )
    return failures


def update_incrementally(
    client: Client,
    cache: dict[str, Any],
    cache_file: Path,
    args: argparse.Namespace,
    since: str = "",
) -> list[str]:
    """
    Bring a complete cache up to date: search the pull requests of everyone,
    in any state, that changed since the last such update (or since the given
    moment) and all open ones, whose mergeability changes without counting as
    a change. Repositories new to the cache are scanned completely.

    Returns:
        The failures, one text per new repository that could not be scanned

    Raises:
        AppError: If not everything was collected yet, or on an API failure
    """
    everything = everything_args(args)
    point = complete_since(cache)
    if not point:
        raise AppError(
            "An incremental update needs everything collected once; run: "
            f"{resume_command(everything, PR_STATES)}"
        )
    started = now_iso()
    active = update_repositories(client, cache, args.org)
    if not active:
        return []
    last = datetime.strptime(point, "%Y-%m-%dT%H:%M:%SZ")
    moment = since or iso_z(last - INCREMENTAL_OVERLAP)
    print(f"{stamp()} Searching pull requests changed since {format_moment(moment)}")

    def search(state: str, label: str, after: str) -> list[tuple[str, dict[str, Any]]]:
        def progress(done: int, total: int, repos: int) -> None:
            terminal_progress(done, total, search_label(label, repos))

        try:
            return search_all(client, args.org, None, state, progress, after)
        finally:
            end_progress()

    # The changed ones last: their state wins
    opened = search("open", "open", "")
    changed = search("", "changed", moment)
    apply_changes(cache, opened, changed)
    mark_coverage(cache, "*", ["open"])
    if moment <= point:
        for entry in cache["repos"].values():
            if entry.get("full_at"):
                entry["full_at"] = started
    save_cache(cache_file, cache)
    print(
        f"{stamp()} Updated {len(changed)} changed and {len(opened)} open pull requests"
    )
    if moment > point:
        print(
            f"{stamp()} Changes between {format_moment(point)} and then were not "
            "looked at; the next update without --since will"
        )
    new = [name for name in active if needs_scan(cache, name, PR_STATES)]
    if not new:
        return []
    print(f"{stamp()} Scanning {len(new)} new repositories")
    return scan_repositories(client, cache, cache_file, everything, new, PR_STATES)


@dataclass
class Context:
    """What the commands that talk to GitHub share."""

    client: Client | None
    cache: dict[str, Any]
    cache_file: Path
    problem: str = ""  # why GitHub could not be used or the update failed


def open_context(args: argparse.Namespace, mode: str, live: bool = False) -> Context:
    """
    Load the cache and create the client the update mode needs. Without a
    token, the lazy mode goes on from the cache (the problem is kept to be
    reported); the others fail. `live` asks for a client in every mode.
    """
    cache_file = cache_file_path(args.cache_file, args.org)
    ctx = Context(None, load_cache(cache_file, args.org), cache_file)
    if mode == "offline" and not live:
        return ctx
    try:
        token = get_github_token(args.token, args.token_file, args.config_values)
    except MissingTokenError as exc:
        if mode == "lazy" and not live:
            ctx.problem = str(exc)
            return ctx
        raise
    ctx.client = make_client(token)
    return ctx


def cmd_sync(args: argparse.Namespace) -> int:
    """Refresh the cache from GitHub."""
    states = parse_states(args.state)
    since = parse_since(args.since) if args.since else ""
    incremental = args.incremental or bool(since)
    if incremental and any(
        (args.state, args.new_only, args.repo, args.exclude_repo, args.limit)
    ):
        raise AppError(
            "An incremental update covers all repositories and states; it cannot be "
            "combined with -s, -N, -r, -e or -l"
        )
    ctx = open_context(args, "full")
    assert ctx.client is not None
    if incremental:
        failed = update_incrementally(
            ctx.client, ctx.cache, ctx.cache_file, args, since
        )
        return 1 if failed else 0
    failed = sync_cache(
        ctx.client, ctx.cache, ctx.cache_file, args, states, args.new_only
    )
    return 1 if failed else 0


def resolve_author(args: argparse.Namespace, ctx: Context) -> str | None:
    """
    The author to select: None for everyone (-A), the -a login, or the owner
    of the token. The owner's login is remembered in the cache, so it is
    known without GitHub too.

    Raises:
        AppError: If the owner is needed but cannot be found out
    """
    if args.all_authors:
        return None
    if args.author and args.author != "@me":
        return str(args.author)
    if ctx.client is not None:
        try:
            login = ctx.client.login()
        except AppError as exc:
            ctx.problem = str(exc)
        else:
            if ctx.cache.get("login") != login:
                ctx.cache["login"] = login
                save_cache(ctx.cache_file, ctx.cache, touch=False)
            return login
    cached = str(ctx.cache.get("login") or "")
    if cached:
        return cached
    reason = f" ({ctx.problem})" if ctx.problem else ""
    raise AppError(
        f"Cannot tell whose pull requests to show without GitHub{reason}; "
        "pass -a LOGIN or -A"
    )


def update_cache(
    args: argparse.Namespace,
    ctx: Context,
    mode: str,
    states: Sequence[str],
    author: str | None,
) -> None:
    """
    Update the cache from GitHub as the mode says (lazy: refresh the pull
    requests that would be shown; quick: rescan the repositories that have
    known pull requests of the author, finding new ones; full: collect the
    author's pull requests in every repository or, when everything was
    collected before, what changed for everyone), recording a problem in `ctx`.

    Raises:
        AppError: On an API failure that stops the update
    """
    client = ctx.client
    assert client is not None
    who = author or "everyone"
    if mode == "lazy" and has_coverage(ctx.cache, author, states):
        rows = select_pull_requests(ctx.cache, args, states, author, volatile=False)
        refresh_pull_requests(client, ctx, args, rows, states)
        return
    end_progress()  # the messages below get lines of their own
    if mode == "lazy":
        print(f"{stamp()} Nothing cached for {who} yet; collecting")
        mode = "full"
    if mode == "quick":
        names = [
            name
            for name in select_repositories(list(ctx.cache["repos"]), args)
            if any(
                pr["state"] in states
                and (author is None or pr["author"].lower() == author.lower())
                for pr in ctx.cache["repos"][name]["prs"]
            )
        ]
        if not names:
            print(
                f"{stamp()} No repository has known pull requests of {who}; "
                "use -U to look in every repository"
            )
            return
        # A new pull request may match the title where no cached one does
        titled = args.title or args.exclude_title
        note = " (title filters do not apply)" if titled else ""
        print(
            f"{stamp()} Rescanning {len(names)} repositories with pull "
            f"requests of {who}{note}"
        )
        failures = scan_repositories(
            client, ctx.cache, ctx.cache_file, args, names, states
        )
    elif ctx.cache.get("complete"):
        failures = update_incrementally(client, ctx.cache, ctx.cache_file, args)
    elif author is None:
        failures = sync_cache(client, ctx.cache, ctx.cache_file, args, states, False)
    else:
        print(f"{stamp()} Searching pull requests of {author} ({', '.join(states)})")
        try:
            found = search_author_prs(
                client, args.org, author, states, terminal_progress
            )
        finally:
            end_progress()
        apply_search(ctx.cache, author, states, found)
        save_cache(ctx.cache_file, ctx.cache)
        print(f"{stamp()} Found {len(found)} pull requests of {author}")
        # The search says nothing about repositories that are gone
        try:
            update_repositories(client, ctx.cache, args.org)
        except AppError as exc:
            warn(f"Deleted repositories were not removed from the cache: {exc}")
        else:
            save_cache(ctx.cache_file, ctx.cache)
        failures = []
    if failures:
        ctx.problem = f"{len(failures)} repositories could not be scanned"


def refresh_pull_requests(
    client: Client,
    ctx: Context,
    args: argparse.Namespace,
    rows: Sequence[Row],
    states: Sequence[str],
) -> None:
    """Refresh the given pull requests by number, one query per repository."""
    by_repo: dict[str, list[int]] = {}
    for row in rows:
        by_repo.setdefault(row.repo, []).append(row.pr["number"])
    if not by_repo:
        return
    failures: list[str] = []
    limit: RateLimitError | None = None
    total = len(rows)
    refreshed = 0
    with ThreadPoolExecutor(max_workers=max(args.workers, 1)) as pool:
        futures = {
            pool.submit(fetch_prs_by_numbers, client, args.org, repo, numbers): repo
            for repo, numbers in by_repo.items()
        }
        with stop_on_interrupt(client, futures):
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                repo = futures[future]
                try:
                    apply_refresh(ctx.cache, repo, future.result(), states)
                except RateLimitError as exc:
                    limit = limit or exc
                    cancel_all(futures)
                    continue
                except AppError as exc:
                    failures.append(f"{repo}: {exc}")
                refreshed += len(by_repo[repo])
                terminal_progress(refreshed, total, "pull requests refreshed")
    end_progress()
    save_cache(ctx.cache_file, ctx.cache)
    if failures:
        for failure in failures:
            print(f"{paint('Failed', COLOR_RED_BOLD)} {failure}", file=sys.stderr)
        ctx.problem = (
            f"{len(failures)} of {len(by_repo)} repositories could not be refreshed"
        )
    if limit:
        ctx.problem = str(limit)


def prepare_rows(
    args: argparse.Namespace, ctx: Context, states: list[str], mode: str
) -> tuple[list[Row], str | None]:
    """
    Update the cache as the mode says and select the pull requests of the
    author and filters. When GitHub cannot be used, the problem is kept in
    `ctx` and the cached data is selected.
    """
    author = resolve_author(args, ctx)
    if mode != "offline" and ctx.client is not None and not ctx.problem:
        try:
            update_cache(args, ctx, mode, states, author)
        except AppError as exc:
            ctx.problem = str(exc)
    elif mode == "offline" and not has_coverage(ctx.cache, author, states):
        warn(
            f"The cache has nothing for {', '.join(states)} yet; run without "
            f"--offline (or '{PROG} sync')"
        )
    return select_pull_requests(ctx.cache, args, states, author), author


def report_problem(ctx: Context) -> None:
    """Warn that the data shown may be stale because the update failed."""
    if not ctx.problem:
        return
    updated = ctx.cache.get("updated_at") or ""
    age = f"updated {format_age(updated)} ago" if updated else "never updated"
    warn(
        f"Could not update from GitHub: {ctx.problem}. Showing cached data "
        f"({age}); it may be stale. Re-run the command to retry."
    )


def shown_columns(args: argparse.Namespace) -> set[str]:
    """The OPTIONAL_COLUMNS the settings show."""
    return {
        column
        for column, dest in OPTIONAL_COLUMNS.items()
        if getattr(args, dest, False)
    }


def fixed_columns(
    author: str | None,
    states: Sequence[str],
    status: str | None,
    mergeable: str | None,
    optional: Collection[str] = (),
) -> tuple[set[str], list[str]]:
    """The columns whose value the filters fix, to be left out of the table
    (and the OPTIONAL_COLUMNS not in `optional`), and the filters that fix them as
    `name=value` texts."""
    fixed: list[str] = []
    hidden: set[str] = set(OPTIONAL_COLUMNS) - set(optional)
    if author:
        hidden.add("author")
        fixed.append(f"author={author}")
    if len(states) == 1:
        hidden.add("state")
        fixed.append(f"state={states[0]}")
    if status in ("approved", "pending", "changes", "none"):
        hidden.add("status")
        fixed.append(f"status={status}")
    if mergeable in ("mergeable", "conflicting", "unknown"):
        hidden.add("mergeable")
        fixed.append(f"mergeable={mergeable}")
    return hidden, fixed


def cmd_list(args: argparse.Namespace) -> int:
    """List the cached pull requests that match the filters."""
    states = parse_states(args.state)
    ctx = open_context(args, args.update)
    rows, author = prepare_rows(args, ctx, states, args.update)
    report_problem(ctx)
    gap, command = coverage_gap(args, ctx.cache, author, states)
    if gap and has_coverage(ctx.cache, author, states):
        how = f"Scan the rest with: {command}" if author is None else "Use -U"
        warn(f"{gap}. {how}")
    failed = int(bool(ctx.problem) and args.update in ("quick", "full"))
    rows = sort_rows(rows, args.sort, args.reverse)

    hidden, fixed = fixed_columns(
        author, states, args.status, args.mergeable, shown_columns(args)
    )
    if fixed:
        print(paint(f"Filters: {', '.join(fixed)}", COLOR_DIM))
    if not rows:
        print("No pull requests found")
        return failed
    width = shutil.get_terminal_size((120, 24)).columns
    for line in render_table(
        rows, hidden, width, args.sort, args.reverse, unicode_ok()
    ):
        print(line)
    repos = len({r.repo for r in rows})
    updated = ctx.cache.get("updated_at") or ""
    age = f" (cache updated {format_age(updated)} ago)" if updated else ""
    print(
        paint(
            f"\n{len(rows)} pull request(s) in {repos} "
            f"repositor{'y' if repos == 1 else 'ies'}{age}",
            COLOR_DIM,
        )
    )
    return failed


# A key pressed at ask() -> the answer (Enter and any other key: no)
ANSWER_KEYS = {"y": "yes", "a": "all", "q": "quit", "\x1b": "quit", "\x04": "quit"}
ANSWER_HINT = "[y]es / [N]o / [a]ll / [q]uit or Esc"
ESCAPE_DRAIN = 0.05  # seconds to wait for the rest of an escape sequence


def read_key() -> str:
    """
    Read one key press from the terminal without waiting for Enter (stdin
    when it is a terminal, otherwise /dev/tty). An escape sequence, such as
    an arrow key, counts as Escape.

    Raises:
        OSError: If there is no terminal to read from
    """
    with contextlib.ExitStack() as stack:
        if sys.stdin.isatty():
            fd = sys.stdin.fileno()
        else:
            fd = os.open("/dev/tty", os.O_RDONLY)
            stack.callback(os.close, fd)
        saved = termios.tcgetattr(fd)
        stack.callback(termios.tcsetattr, fd, termios.TCSADRAIN, saved)
        tty.setcbreak(fd)
        key = os.read(fd, 1).decode(errors="replace")
        if key == "\x1b":
            while select.select([fd], [], [], ESCAPE_DRAIN)[0]:
                os.read(fd, 16)
        return key


def ask(
    question: str,
    keys: dict[str, str] | None = None,
    hint: str = ANSWER_HINT,
    default: str = "no",
) -> str:
    """
    Ask a question answered by one key press and return the answer: by
    default yes (y), no (n, Enter), all (a: yes to this and the rest) or quit
    (q, Esc: no to this and the rest). Ctrl-C interrupts as usual.

    Raises:
        AppError: If there is no terminal to read the answer from
    """
    print(f"{question} {paint(hint, COLOR_DIM)} ", end="", flush=True)
    try:
        key = read_key()
    except (OSError, termios.error) as exc:
        print()
        raise AppError(f"Cannot read the answer from the terminal: {exc}") from exc
    answer = (keys or ANSWER_KEYS).get(key.lower(), default)
    print(answer)
    return answer


def wait_for_key(message: str = "Press any key to continue") -> None:
    """Wait for a key press (nothing to wait for without a terminal)."""
    print(f"\n{paint(message, COLOR_DIM)} ", end="", flush=True)
    with contextlib.suppress(OSError, termios.error):
        read_key()
    print()


def print_plan(rows: Sequence[Row]) -> None:
    """The numbered pull requests an action is about to go through."""
    width = len(str(len(rows)))
    for index, row in enumerate(rows, start=1):
        label = paint(f"{row.repo}#{row.pr['number']}", COLOR_BLUE_BOLD)
        print(f"  {index:>{width}}. {label}  {row.pr['title']}")
        print(f"  {' ' * width}  {paint(row.pr['url'], COLOR_LINK)}")


def merge_one(
    ctx: Context, args: argparse.Namespace, row: Row, position: str, asking: bool
) -> tuple[str, bool]:
    """
    Merge one pull request after checking its live state: still open,
    approved and mergeable; while `asking`, only if the answer is yes. Its
    branch is deleted when it lives in the same repository.

    Returns:
        The outcome (merged, skipped, failed or quit) and whether to go on
        asking (an answer of all stops it)
    """
    client = ctx.client
    assert client is not None
    pr = row.pr
    label = f"{row.repo}#{pr['number']}"
    print(f"\n{stamp()} {paint(label, COLOR_BLUE_BOLD)}  {position}  {pr['title']}")
    print(f"  {pr['url']}")
    live = fetch_pull_request(client, args.org, row.repo, pr["number"])
    if live is None or live["state"] != "open":
        print(f"{stamp()} {paint('Skipped', COLOR_YELLOW)}: no longer open")
        remove_cached_pr(ctx.cache, row.repo, pr["number"])
        return "skipped", asking
    if live["status"] != "approved" or live["mergeable"] != "mergeable":
        print(
            f"{stamp()} {paint('Skipped', COLOR_YELLOW)}: no longer approved and "
            f"mergeable "
            f"(status={live['status'] or 'none'}, mergeable={live['mergeable'] or '?'})"
        )
        pr.update(status=live["status"], mergeable=live["mergeable"])
        return "skipped", asking
    if asking:
        answer = ask("  Merge this pull request?")
        if answer == "quit":
            return "quit", asking
        if answer == "no":
            print(f"{stamp()} {paint('Skipped', COLOR_YELLOW)}")
            return "skipped", asking
        asking = answer != "all"
    path = f"repos/{args.org}/{row.repo}/pulls/{pr['number']}"
    try:
        client.rest("PUT", f"{path}/merge", json={"merge_method": "merge"})
    except AppError as exc:
        print(f"{stamp()} {paint('Failed', COLOR_RED_BOLD)}: {exc}", file=sys.stderr)
        return "failed", asking
    print(f"{stamp()} {paint('Merged', COLOR_GREEN_BOLD)}")
    remove_cached_pr(ctx.cache, row.repo, pr["number"])
    if live["keep_branch"]:
        if live["head_ref"]:
            note = f"Kept the branch {live['head_ref']}: {live['keep_branch']}"
            print(f"{stamp()} {paint(note, COLOR_DIM)}")
    else:
        try:
            client.rest(
                "DELETE",
                f"repos/{args.org}/{row.repo}/git/refs/heads/{live['head_ref']}",
            )
        except AppError as exc:
            warn(f"merged, but the branch {live['head_ref']} was not deleted: {exc}")
    return "merged", asking


WAIT_HINT = "Enter: go on now; Ctrl-C: stop"


def wait_between_merges(seconds: int) -> None:
    """
    Wait `seconds` before the next merge. With a terminal, a countdown is
    shown (on one line when standard output is a terminal too) and Enter
    ends the wait early; Ctrl-C interrupts as usual.
    """
    if not sys.stdin.isatty():
        print(f"{stamp()} Waiting {seconds}s before the next one")
        time.sleep(seconds)
        return
    live = sys.stdout.isatty()
    hint = paint(WAIT_HINT, COLOR_DIM)
    if not live:
        print(f"{stamp()} Waiting {seconds}s before the next one ({WAIT_HINT})")
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    deadline = time.monotonic() + seconds
    try:
        tty.setcbreak(fd)
        while (left := deadline - time.monotonic()) > 0:
            if live:
                text = f"{stamp()} Waiting {math.ceil(left)}s before the next one"
                print(f"\r\033[K{text}  {hint}", end="", flush=True)
            if select.select([fd], [], [], min(left, 1.0))[0]:
                key = os.read(fd, 16)
                if key[:1] in (b"\r", b"\n"):
                    if live:
                        print(f"\r\033[K{stamp()} Wait skipped", end="")
                    else:
                        print(f"{stamp()} Wait skipped")
                    break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        if live:
            print(flush=True)


def merge_rows(
    ctx: Context, args: argparse.Namespace, rows: Sequence[Row], asking: bool
) -> list[str]:
    """
    Merge the rows in order, waiting --delay seconds after each merge that
    is not the last; while `asking`, each one is confirmed first (see ask()).
    The cache is saved at the end, also when interrupted.

    Returns:
        The URLs of the merged pull requests
    """
    merged: list[str] = []
    started = time.monotonic()
    try:
        for index, row in enumerate(rows, start=1):
            outcome, asking = merge_one(
                ctx, args, row, f"[{index}/{len(rows)}]", asking
            )
            if outcome == "quit":
                left = len(rows) - index + 1
                print(
                    f"{stamp()} {paint('Cancelled', COLOR_YELLOW)}: {left} pull "
                    "request(s) left alone"
                )
                break
            if outcome == "merged":
                merged.append(row.pr["url"])
                if index < len(rows) and args.delay:
                    wait_between_merges(args.delay)
    finally:
        save_cache(ctx.cache_file, ctx.cache)
    elapsed = int(time.monotonic() - started)
    print(f"\nMerged {len(merged)} of {len(rows)} pull request(s) in {elapsed}s")
    for url in merged:
        print(f"  {url}")
    return merged


def cmd_merge(args: argparse.Namespace) -> int:
    """Merge the approved and mergeable open pull requests that match."""
    asking = not args.yes and not args.dry_run
    if asking and (args.no_input or not sys.stdin.isatty()):
        raise AppError(
            "Cannot ask for confirmation without a terminal; pass -y/--yes or "
            "-n/--dry-run"
        )
    ctx = open_context(args, args.update, live=not args.dry_run)
    args.status = "approved"
    args.mergeable = "mergeable"
    rows, author = prepare_rows(args, ctx, ["open"], args.update)
    report_problem(ctx)
    if ctx.problem and args.update in ("quick", "full"):
        raise AppError("The update you asked for failed; nothing was merged")
    rows = [r for r in sort_rows(rows, "repo", False) if not r.pr["draft"]]
    who = "all authors" if author is None else author
    print(f"Approved and mergeable open pull requests of {who}: {len(rows)}")
    if not rows:
        return 0
    print_plan(rows)
    if args.dry_run:
        print(f"\n{paint('[DRY RUN]', COLOR_YELLOW_BOLD)} Nothing was merged.")
        return 0
    merge_rows(ctx, args, rows, asking)
    return 0


# ---------------------------------------------------------------------------
# Interactive manager (manage): one fzf session over the cache
# ---------------------------------------------------------------------------
#
# fzf runs once for the whole session. The view keys (sort, filters, author)
# call this script back (`_manage DIR view ACTION`) through fzf's transform:
# it changes the view kept in the session directory DIR, writes the rows and
# the header there and answers with the fzf actions that reload them. The
# pull request actions (merge, approve, ...) run the script with fzf's
# execute, which hands it the terminal, then reload the list the same way.
# --id-nth keeps the cursor and the selection on the same pull requests
# across reloads.

FZF_MIN_VERSION = (0, 56, 0)  # --id-nth
FZF_FULLSCREEN_VERSION = (0, 59, 0)  # hide-input, for --info-mode fullscreen
# The info window beside the list and over the whole picker (fzf allows 99%)
SIDE_WINDOW = "right,50%,wrap"
FULLSCREEN_WINDOW = "up,99%,wrap"
FZF_CANCELLED = 130
FZF_NO_MATCH = 1
FZF_GUTTER = 3  # columns fzf takes for its pointer and marker

# The values the view keys go through; the first one is the default
STATE_CYCLE = ("open", "merged", "closed", "all")
STATUS_CYCLE = ("any", "approved", "pending", "changes", "none")
MERGEABLE_CYCLE = ("any", "mergeable", "conflicting", "unknown")
# Authors of the view besides a login (logins cannot contain '@')
AUTHOR_ME = "@me"
AUTHOR_ALL = "@all"
LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*(\[bot\])?$")
# The regex filters the filters key edits: view field -> label
VIEW_FILTERS = {
    "repo": "repo",
    "exclude_repo": "exclude-repo",
    "title": "title",
    "exclude_title": "exclude-title",
}
HINT_GROUPS = {"pr": "PR", "list": "List", "view": "View"}
# The settings the settings key changes for the rest of a manage session (the
# dest of each, its name there and its smallest value for numbers)
SESSION_SETTINGS = {
    "delay": ("delay", 0),
    "no_input": ("no-input", 0),
    "workers": ("workers", 1),
    "log_level": ("log-level", 0),
    "show_behind": ("show-behind", 0),
    "show_checks": ("show-checks", 0),
}
PREVIEW_BODY_LINES = 60
PREVIEW_FILES = 100
CLIPBOARDS = (
    ("pbcopy",),
    ("wl-copy",),
    ("xclip", "-selection", "clipboard"),
    ("xsel", "--clipboard", "--input"),
)


def paint_pair(name: str, value: str) -> str:
    """A `name=value` of the picker header: the name dim (nothing when it is
    empty) and the value in bold yellow."""
    label = paint(f"{name}=", COLOR_DIM) if name else ""
    return label + paint(value, COLOR_YELLOW_BOLD)


@dataclass
class View:
    """What the manage picker shows: filters, author and order."""

    sort: str = "repo"
    reverse: bool = False
    state: str = "open"  # a STATE_CYCLE value or states joined by commas
    status: str = "any"
    mergeable: str = "any"
    ready: bool = False  # open, approved, mergeable and not a draft
    author: str = AUTHOR_ME  # AUTHOR_ME, AUTHOR_ALL or a login
    login: str = ""  # the last login picked, which the author key offers
    repo: str = ""
    exclude_repo: str = ""
    title: str = ""
    exclude_title: str = ""
    ignore_case: bool = False  # for the four regex filters

    @classmethod
    def from_dict(cls, data: Any) -> View:
        """A view from saved data, keeping the defaults for what is missing
        or invalid (a view saved by another version still loads)."""
        view = cls()
        if not isinstance(data, dict):
            return view
        for name, default in vars(cls()).items():
            value = data.get(name)
            if isinstance(value, type(default)):
                setattr(view, name, value)
        if view.sort not in SORT_FIELDS:
            view.sort = "repo"
        if view.status not in STATUS_CYCLE and view.status not in STATUS_FILTERS:
            view.status = "any"
        if view.mergeable not in MERGEABLE_CYCLE and (
            view.mergeable not in MERGEABLE_FILTERS
        ):
            view.mergeable = "any"
        try:
            parse_states([view.state])
        except AppError:
            view.state = "open"
        return view

    def states(self) -> list[str]:
        """The pull request states shown."""
        return ["open"] if self.ready else parse_states([self.state])

    def describe(self, login: str, unicode: bool) -> str:
        """
        The view in one line, such as `author=me state=open sort=repo ^`,
        without the regex filters (see filter_lines()).
        """
        if self.author == AUTHOR_ALL:
            who = "all"
        elif self.author == AUTHOR_ME:
            who = f"me ({login})" if login else "me"
        else:
            who = self.author
        parts = [("author", who)]
        if self.ready:
            parts.append(("", "ready (open, approved, mergeable, not draft)"))
        else:
            parts += [
                ("state", self.state),
                ("status", self.status),
                ("mergeable", self.mergeable),
            ]
        parts.append(("sort", self.sort))
        arrow = paint(SORT_ARROWS[unicode][self.reverse], COLOR_GREEN_BOLD)
        return f"{'  '.join(paint_pair(name, value) for name, value in parts)} {arrow}"

    def filter_lines(self, width: int) -> list[str]:
        """The regex filters that are set, as /regex/ or /regex/i (case
        ignored): the repository ones on a line and the title ones on
        another, each split when wider than `width`."""
        lines = []
        end = "/i" if self.ignore_case else "/"
        for names in (("repo", "exclude_repo"), ("title", "exclude_title")):
            pairs = [
                (VIEW_FILTERS[name], f"/{getattr(self, name)}{end}")
                for name in names
                if getattr(self, name)
            ]
            painted = [paint_pair(label, value) for label, value in pairs]
            if len("  ".join(f"{label}={value}" for label, value in pairs)) > width:
                lines += painted
            elif painted:
                lines.append("  ".join(painted))
        return lines


def cycle(values: Sequence[str], current: str) -> str:
    """The value after `current` in `values` (the first after the last, or
    when `current` is not one of them)."""
    index = values.index(current) if current in values else -1
    return values[(index + 1) % len(values)]


def change_view(view: View, action: str, optional: Collection[str] = ()) -> View:
    """The view after a view key was pressed; the sort key skips the
    columns that are not shown (the OPTIONAL_COLUMNS not in `optional`)."""
    if action == "sort":
        fields = [f for f in SORT_FIELDS if f not in OPTIONAL_COLUMNS or f in optional]
        return dataclasses.replace(view, sort=cycle(fields, view.sort))
    if action == "reverse":
        return dataclasses.replace(view, reverse=not view.reverse)
    if action == "ready":
        return dataclasses.replace(view, ready=not view.ready)
    # Changing a filter that the ready view fixes leaves the ready view
    if action == "state":
        return dataclasses.replace(
            view, ready=False, state=cycle(STATE_CYCLE, view.state)
        )
    if action == "status":
        return dataclasses.replace(
            view, ready=False, status=cycle(STATUS_CYCLE, view.status)
        )
    if action == "mergeable":
        return dataclasses.replace(
            view, ready=False, mergeable=cycle(MERGEABLE_CYCLE, view.mergeable)
        )
    if action == "author":
        authors = [AUTHOR_ME, AUTHOR_ALL] + ([view.login] if view.login else [])
        return dataclasses.replace(view, author=cycle(authors, view.author))
    raise AppError(f"Unknown view action '{action}'")


def view_args(args: argparse.Namespace, view: View) -> argparse.Namespace:
    """A copy of the arguments with the filters of the view, as the
    functions shared with list and merge expect them."""
    ns = argparse.Namespace(**vars(args))
    for name in VIEW_FILTERS:
        setattr(ns, name, getattr(view, name) or None)
    ns.ignore_case = view.ignore_case
    ns.status = None if view.status == "any" else view.status
    ns.mergeable = None if view.mergeable == "any" else view.mergeable
    if view.ready:
        ns.status, ns.mergeable = "approved", "mergeable"
    ns.all_authors = view.author == AUTHOR_ALL
    ns.author = None if view.author in (AUTHOR_ME, AUTHOR_ALL) else view.author
    return ns


def initial_view(args: argparse.Namespace, saved: View | None) -> View:
    """The view to start with: the saved one (or the default), changed by
    the options given on the command line."""
    view = saved or View()
    if saved is None or "ignore_case" in args.given:
        view.ignore_case = args.ignore_case
    if args.sort is not None:
        view.sort = args.sort
    if args.reverse is not None:
        view.reverse = args.reverse
    if args.state:
        states = parse_states(args.state)
        view.state = "all" if len(states) == len(PR_STATES) else ",".join(states)
        view.ready = False
    for name, value in (("status", args.status), ("mergeable", args.mergeable)):
        if value is not None:
            setattr(view, name, value)
            view.ready = False
    if args.ready:
        view.ready = True
    if args.all_authors:
        view.author = AUTHOR_ALL
    elif args.author:
        view.author = AUTHOR_ME if args.author == "@me" else args.author
        if view.author != AUTHOR_ME:
            view.login = view.author
    for name in VIEW_FILTERS:
        if getattr(args, name):
            setattr(view, name, getattr(args, name))
    return view


def view_file_path() -> Path:
    """Where the view is kept between runs (with --save-view)."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / PROG_NAME / "view.json"


def load_saved_view() -> View | None:
    """The view saved by an earlier run, or None (an unreadable file is
    ignored with a warning)."""
    path = view_file_path()
    if not path.is_file():
        return None
    try:
        return View.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        warn(f"Ignoring the saved view {path}: {exc}")
        return None


def save_view(view: View) -> None:
    """Keep the view for the next run."""
    path = view_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(vars(view), indent=1, sort_keys=True), encoding="utf-8")
    logging.info("Saved the view to %s", path)


def resolve_keys(config: dict[str, str]) -> list[tuple[KeyAction, str, str]]:
    """
    The key of each picker action and where it comes from: the environment,
    then the config file, then the default. An empty value turns the action
    off.

    Raises:
        AppError: If two actions have the same key
    """
    keys: list[tuple[KeyAction, str, str]] = []
    for action in KEY_ACTIONS:
        if action.setting in os.environ:
            key, source = os.environ[action.setting].strip(), "environment"
        elif action.setting in config:
            key, source = config[action.setting].strip(), "config file"
        else:
            key, source = action.default, "default"
        keys.append((action, key, source))
    seen: dict[str, str] = {}
    for action, key, _ in keys:
        if key and key in seen:
            raise AppError(
                f"{action.setting} and {seen[key]} are both '{key}'; "
                "each picker action needs its own key"
            )
        seen[key] = action.setting
    return keys


def active_keys(args: argparse.Namespace) -> dict[str, str]:
    """Action -> key of the actions the picker offers."""
    return {
        action.name: key
        for action, key, _ in resolve_keys(args.config_values)
        if key and (action.name != "merge_ready" or args.allow_merge_ready)
    }


def hint_lines(keys: dict[str, str], save_view: bool) -> list[str]:
    """The key hints of the header, one line per group of actions: the
    group in bold blue, the keys in bold yellow and their labels dim. The
    key that switches saving the view shows whether it is on."""
    lines = []
    for group, title in HINT_GROUPS.items():
        hints = [
            (keys[a.name], a.label)
            for a in KEY_ACTIONS
            if a.group == group and a.name in keys and a.name != "save_view"
        ]
        if group == "list":
            hints.insert(0, ("tab", "select"))
        texts = [
            f"{paint(key, COLOR_YELLOW_BOLD)} {paint(label, COLOR_DIM)}"
            for key, label in hints
        ]
        if group == "list" and "save_view" in keys:
            state = paint_pair("save-view", "on" if save_view else "off")
            texts.append(f"{paint(keys['save_view'], COLOR_YELLOW_BOLD)} {state}")
        text = "  ".join(texts)
        lines.append(f"{paint(f'{title}:', COLOR_BLUE_BOLD)} {text}")
    return lines


def view_author(view: View, ctx: Context) -> str | None:
    """
    The author of the view: None for everyone, a login, or the owner of the
    token (remembered in the cache, asked from GitHub when it is not).

    Raises:
        AppError: If the owner is needed but cannot be found out
    """
    if view.author == AUTHOR_ALL:
        return None
    if view.author != AUTHOR_ME:
        return view.author
    login = str(ctx.cache.get("login") or "")
    if login:
        return login
    if ctx.client is not None:
        login = ctx.client.login()
        ctx.cache["login"] = login
        save_cache(ctx.cache_file, ctx.cache, touch=False)
        return login
    raise AppError("The owner of the token is not known yet; pick an author")


def view_rows(args: argparse.Namespace, ctx: Context, view: View) -> list[Row]:
    """The cached pull requests of the view, in its order."""
    author = view_author(view, ctx)
    rows = select_pull_requests(ctx.cache, view_args(args, view), view.states(), author)
    if view.ready:
        rows = [r for r in rows if not r.pr["draft"]]
    return sort_rows(rows, view.sort, view.reverse)


def row_key(row: Row) -> str:
    """The identity of a row in the picker: repo#number."""
    return f"{row.repo}#{row.pr['number']}"


def render_picker(
    rows: Sequence[Row],
    view: View,
    ctx: Context,
    keys: dict[str, str],
    width: int,
    unicode: bool,
    message: str = "",
    save_view: bool = False,
    settings: dict[str, Any] | None = None,
    optional: Collection[str] = (),
) -> tuple[list[str], str]:
    """
    The picker lines (`repo#number<TAB>url<TAB>table row`; fzf shows the
    third field) and the header: the view, its regex filters, the settings
    changed for the session, a message, the key hints and the table header.
    """
    login = str(ctx.cache.get("login") or "")
    hidden, _ = fixed_columns(
        None if view.author == AUTHOR_ALL else view.author,
        view.states(),
        "approved" if view.ready else view.status,
        "mergeable" if view.ready else view.mergeable,
        optional,
    )
    updated = ctx.cache.get("updated_at") or ""
    age = f"cache updated {format_age(updated)} ago" if updated else "cache empty"
    count = f"{len(rows)} pull request(s), {age}"
    header = [
        f"{view.describe(login, unicode)}  {paint(count, COLOR_DIM)}",
        *view.filter_lines(width),
    ]
    if settings:
        pairs = "  ".join(
            paint_pair(SESSION_SETTINGS[dest][0], setting_text(value))
            for dest, value in settings.items()
            if dest in SESSION_SETTINGS
        )
        header.append(f"{paint('Session:', COLOR_BLUE_BOLD)} {pairs}")
    if message:
        header.append(message)
    header += hint_lines(keys, save_view)
    lines: list[str] = []
    if rows:
        table = render_table(
            rows, hidden, width, view.sort, view.reverse, unicode, url=False
        )
        # A blank line above the table header; the rule under it is red
        rule = paint(ANSI_RE.sub("", table[1]), COLOR_RED)
        header += ["", table[0], rule]
        lines = [
            f"{row_key(row)}\t{row.pr['url']}\t{line}"
            for row, line in zip(rows, table[2:], strict=True)
        ]
    else:
        header += ["", paint("No pull requests match the view", COLOR_DIM)]
    return lines, "\n".join(header)


# ---------------------------------------------------------------------------
# The session directory shared by the picker and the actions it runs
# ---------------------------------------------------------------------------


@dataclass
class Session:
    """The state of a manage session, kept in its directory."""

    path: Path
    argv: list[str]
    view: View
    color: bool
    unicode: bool
    message: str = ""
    save_view: bool = False  # on exit; the save view key switches it
    # SESSION_SETTINGS changed with the settings key: dest -> value
    settings: dict[str, Any] = field(default_factory=dict)

    @property
    def rows_file(self) -> Path:
        return self.path / "rows.txt"

    @property
    def header_file(self) -> Path:
        return self.path / "header.txt"

    def preview_file(self, key: str) -> Path:
        return self.path / "preview" / key.replace("/", "_")

    def save(self) -> None:
        data = {
            "argv": self.argv,
            "view": vars(self.view),
            "color": self.color,
            "unicode": self.unicode,
            "message": self.message,
            "save_view": self.save_view,
            "settings": self.settings,
        }
        (self.path / "session.json").write_text(json.dumps(data), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> Session:
        try:
            data = json.loads((path / "session.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AppError(f"Cannot read the manage session {path}: {exc}") from exc
        return cls(
            path,
            list(data["argv"]),
            View.from_dict(data["view"]),
            bool(data["color"]),
            bool(data["unicode"]),
            str(data.get("message") or ""),
            bool(data.get("save_view")),
            dict(data.get("settings") or {}),
        )

    def forget_previews(self, keys: Sequence[str]) -> None:
        """Drop the cached previews of pull requests that changed."""
        for key in keys:
            self.preview_file(key).unlink(missing_ok=True)


def picker_width() -> int:
    """The width of the picker's list: fzf tells the commands it runs."""
    columns = os.environ.get("FZF_COLUMNS", "")
    width = int(columns) if columns.isdigit() else shutil.get_terminal_size().columns
    return max(width - FZF_GUTTER, 40)


def write_picker(
    session: Session, args: argparse.Namespace, ctx: Context, keys: dict[str, str]
) -> list[str]:
    """Write the rows and the header of the view; returns the rows."""
    message = session.message
    try:
        rows = view_rows(args, ctx, session.view)
    except AppError as exc:
        rows, message = [], paint(f"Error: {exc}", COLOR_RED_BOLD)
    if message and not message.startswith("\033"):
        message = paint(message, COLOR_BLUE)
    with contextlib.suppress(AppError):  # an unknown author is reported above
        author = view_author(session.view, ctx)
        ns, states = view_args(args, session.view), session.view.states()
        gap, command = coverage_gap(ns, ctx.cache, author, states)
        if gap:
            # What to do is on a line of its own, so that it is not cut off
            notice = [f"{gap}. Scan the rest with:", f"  {command}"]
            if author is not None:
                key = keys.get("full", "list -U")
                notice = [f"{gap}.", f"  Find them all with {key} (full update)"]
            painted = [paint(line, COLOR_YELLOW) for line in notice]
            message = "\n".join([message, *painted] if message else painted)
    lines, header = render_picker(
        rows,
        session.view,
        ctx,
        keys,
        picker_width(),
        session.unicode,
        message,
        session.save_view,
        session.settings,
        shown_columns(args),
    )
    session.rows_file.write_text("".join(f"{line}\n" for line in lines), "utf-8")
    session.header_file.write_text(header, "utf-8")
    return lines


def fzf_action(name: str, command: str) -> str:
    """An fzf action with an argument, such as execute(...), using the first
    pair of delimiters that does not occur in the argument."""
    for opening, closing in ("()", "[]", "<>", "~~", "!!", "@@", "##", "%%", "^^"):
        if closing not in command and opening not in command:
            return f"{name}{opening}{command}{closing}"
    raise AppError(f"Cannot pass this command to fzf: {command}")


def find_fzf() -> tuple[str, tuple[int, ...]]:
    """
    The fzf executable and its version.

    Raises:
        AppError: If it is missing or older than FZF_MIN_VERSION
    """
    fzf = shutil.which("fzf")
    if fzf is None:
        raise AppError("manage needs fzf (https://github.com/junegunn/fzf)")
    result = subprocess.run(
        [fzf, "--version"], capture_output=True, text=True, check=False
    )
    found = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", result.stdout.strip())
    version = tuple(int(part or 0) for part in found.groups()) if found else (0,)
    if version < FZF_MIN_VERSION:
        wanted = ".".join(map(str, FZF_MIN_VERSION))
        raise AppError(
            f"manage needs fzf {wanted} or newer (found {result.stdout.strip()})"
        )
    return fzf, version


def url_opener() -> str | None:
    """The command that opens a URL in the browser, if there is one."""
    if sys.platform == "darwin":
        return shutil.which("open")
    return shutil.which("xdg-open")


def clipboard_command() -> list[str] | None:
    """The command that copies its standard input to the clipboard."""
    for command in CLIPBOARDS:
        path = shutil.which(command[0])
        if path:
            return [path, *command[1:]]
    return None


def info_label(
    closers: Sequence[str],
    print_key: str,
    switch: tuple[str, str] | None = None,
    scroll: bool = True,
) -> str:
    """The label of the info window: the keys that close it, switch its
    mode (`switch`: the key and the mode it switches to), print it and
    scroll it (`scroll`), colored as the hints of the header."""
    hints = [("/".join(closers), "close")] if closers else []
    if switch:
        hints.append(switch)
    if print_key:
        hints.append((print_key, "print & quit"))
    if scroll:
        hints.append(("shift-up/down", "scroll"))
    text = "  ".join(
        f"{paint(key, COLOR_YELLOW_BOLD)} {paint(label, COLOR_DIM)}"
        for key, label in hints
    )
    return f" {text} "


def helper_command(session: Session) -> str:
    """The command fzf runs for the picker: `_manage DIR` of this program,
    quoted for sh; the action and its arguments follow."""
    script = Path(__file__).resolve()
    return " ".join(
        shlex.quote(part)
        for part in (sys.executable, str(script), "_manage", str(session.path))
    )


def fzf_command(
    fzf: str,
    session: Session,
    keys: dict[str, str],
    header: str,
    info_mode: str = INFO_MODES[0],
) -> list[str]:
    """
    The fzf command line of the picker. The info key shows the info of the
    pull request under the cursor in fzf's preview window, which follows
    the cursor: beside the list (preview), or over the whole picker with
    the prompt and the header hidden (fullscreen). The key, esc and q close
    it, and the info mode key switches between the two while it is shown;
    the info key opens it in the mode used last. The label of the window
    tells the mode ($FZF_PREVIEW_LABEL): it names the mode the switch key
    goes to. The print key ends fzf with the info printed in its place.
    """
    helper = helper_command(session)
    show = f"transform:{helper} show"
    binds = ["ctrl-t:toggle+down", f"resize:{show}"]

    def item(action: str) -> str:
        """Run an action on the selected rows (the current one when none is)
        in the terminal, then show the list again."""
        command = f"{helper} {action} {{+1}}"
        return f"{fzf_action('execute', command)}+clear-multi+{show}"

    switching = "info_mode" in keys
    flexible = switching or info_mode == "fullscreen"
    closers = []
    if "info" in keys:
        closers.append(keys["info"])
        # esc and q close the info first, unless other actions use them
        closers += [key for key in ("esc", "q") if key not in keys.values()]
    labels = {
        mode: info_label(
            closers,
            keys.get("print", ""),
            (keys["info_mode"], target) if switching else None,
            # beside the list the window is too narrow for every hint
            scroll=mode == "fullscreen",
        )
        for mode, target in (("preview", "fullscreen"), ("fullscreen", "beside"))
    }
    side = "show-input+show-header"
    full = "hide-input+hide-header"
    closing = f"hide-preview+{side}" if flexible else "hide-preview"
    shown = '[ -n "$FZF_PREVIEW_LINES" ]'
    in_fullscreen = f'[ "$FZF_PREVIEW_LABEL" = {shlex.quote(labels["fullscreen"])} ]'

    def say(actions: str) -> str:
        """A shell command that prints fzf actions for transform."""
        return f"printf '%s\\n' {shlex.quote(actions)}"

    def when_shown(otherwise: str) -> str:
        """Close the info when it is shown, otherwise `otherwise`; fzf sets
        the variable only while the preview window is open."""
        script = f"if {shown}; then {say(closing)}; else {say(otherwise)}; fi"
        return fzf_action("transform", script)

    def switch_to(mode: str) -> str:
        window = FULLSCREEN_WINDOW if mode == "fullscreen" else SIDE_WINDOW
        return (
            f"{fzf_action('change-preview-window', window)}+"
            f"{fzf_action('change-preview-label', labels[mode])}+"
            f"{full if mode == 'fullscreen' else side}"
        )

    if not flexible:
        info = "toggle-preview"
    elif not switching:
        info = when_shown(f"show-preview+{full}")
    else:
        info = fzf_action(
            "transform",
            f"if {shown}; then {say(closing)}; elif {in_fullscreen}; then "
            f"{say(f'show-preview+{full}')}; else {say('show-preview')}; fi",
        )
    actions: dict[str, str] = {
        "info": info,
        "info_mode": fzf_action(
            "transform",
            f"if {shown}; then if {in_fullscreen}; then "
            f"{say(switch_to('preview'))}; else {say(switch_to('fullscreen'))}; "
            "fi; fi",
        ),
        "print": f"transform:{helper} print-action {{1}}",
        "select_all": "toggle-all",
        "merge": item("merge"),
        "approve": item("approve"),
        "draft": item("draft"),
        "close": item("close"),
        "refresh": item("refresh"),
        "refresh_shown": f"select-all+{item('refresh')}",
        "merge_ready": f"select-all+{item('merge-ready')}",
        "quick": f"{fzf_action('execute', f'{helper} update quick')}+{show}",
        "full": f"{fzf_action('execute', f'{helper} update full')}+{show}",
        "pick_author": f"{fzf_action('execute', f'{helper} pick-author')}+{show}",
        "filters": f"{fzf_action('execute', f'{helper} filters')}+{show}",
        "settings": f"{fzf_action('execute', f'{helper} settings')}+{show}",
        "stats": fzf_action("execute", f"{helper} stats"),
    }
    for name in ("sort", "reverse", "state", "status", "mergeable", "ready", "author"):
        actions[name] = f"transform:{helper} view {name}"
    actions["save_view"] = f"transform:{helper} save-view"
    opener = url_opener()
    if opener:
        loop = f'for u in {{+2}}; do {shlex.quote(opener)} "$u"; done'
        actions["open"] = fzf_action("execute-silent", loop)
    else:
        actions["open"] = fzf_action("execute-silent", f"{helper} open {{+2}}")
    clipboard = clipboard_command()
    if clipboard:
        copy = f"printf '%s\\n' {{+2}} | {shlex.join(clipboard)}"
        actions["copy"] = fzf_action("execute-silent", copy)
    binds += [f"{key}:{actions[name]}" for name, key in keys.items() if name in actions]
    if "info" in keys:
        for key, otherwise in (("esc", "abort"), ("q", "put(q)")):
            if key in closers:
                binds.append(f"{key}:{when_shown(otherwise)}")
    start = FULLSCREEN_WINDOW if info_mode == "fullscreen" else SIDE_WINDOW
    window = [
        f"--preview={helper} preview {{1}}",
        f"--preview-window={start},hidden",
        f"--preview-label={labels[info_mode]}",
    ]
    return [
        fzf,
        "--ansi",
        "--layout=reverse",
        "--multi",
        "--no-sort",
        "--cycle",
        "--with-shell=sh -c",
        "--delimiter=\t",
        "--with-nth=3..",
        "--id-nth=1",
        "--prompt=PR> ",
        # Header text without a color of its own in the terminal's default
        # color, not in the header color of the fzf theme
        "--color=header:-1",
        f"--header={header}",
        *window,
        *(f"--bind={bind}" for bind in binds),
    ]


def open_list_after_interrupt() -> bool:
    """
    After Ctrl-C stopped the update manage starts with: whether to open the
    list with what is cached (Enter) or to exit (q, Esc or Ctrl-C again).
    """
    print(
        f"\n{paint('Update interrupted.', COLOR_YELLOW_BOLD)} Enter: open the list "
        "with the cached data to change the view; Ctrl-C or q: exit ",
        end="",
        flush=True,
    )
    try:
        while True:
            key = read_key()
            if key in ("\r", "\n"):
                return True
            if key in ("q", "Q", "\x1b", "\x04"):
                return False
    except (OSError, termios.error):  # no terminal to ask on
        return False
    finally:
        print()


COLLECT_KEYS = {"y": "yes", "q": "quit", "\x1b": "quit", "\x04": "quit"}


def offer_collection(args: argparse.Namespace, ctx: Context) -> str:
    """
    Without a cache file, offer to collect everything first: yes, no (only
    the current view) or quit. Only the command is shown when nothing can be
    asked or collected.
    """
    command = resume_command(everything_args(args), PR_STATES)
    print(paint(f"No cached data for {args.org} yet.", COLOR_YELLOW_BOLD))
    if args.no_input or ctx.client is None or not sys.stdin.isatty():
        print(f"To collect all pull requests, run:\n  {command}")
        return "no"
    print(
        "Collect all pull requests now (all authors; open, closed and merged)? It can "
        "take a while;\nCtrl-C stops it and keeps what was collected. To do it later "
        f"or to continue, run:\n  {command}"
    )
    hint = "[y]es / [N]o, only the current view / [q]uit"
    return ask("Collect everything?", COLLECT_KEYS, hint)


def collect_everything(args: argparse.Namespace, ctx: Context) -> None:
    """Collect the pull requests of everyone in all states, recording a
    problem in `ctx`."""
    assert ctx.client is not None
    try:
        failures = sync_cache(
            ctx.client,
            ctx.cache,
            ctx.cache_file,
            everything_args(args),
            PR_STATES,
            True,
        )
    except AppError as exc:
        ctx.problem = str(exc)
    else:
        if failures:
            ctx.problem = f"{len(failures)} repositories could not be scanned"


@contextlib.contextmanager
def interrupts_left_to_children() -> Iterator[None]:
    """
    Let Ctrl-C reach only fzf and the action it runs, not this process, which
    would end the session. A handler, unlike SIG_IGN, is not inherited.
    """
    previous = signal.signal(signal.SIGINT, lambda _signum, _frame: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def cmd_manage(args: argparse.Namespace) -> int:
    """Browse and act on the cached pull requests in fzf."""
    fzf, fzf_version = find_fzf()
    keys = active_keys(args)
    view = initial_view(args, load_saved_view() if args.save_view else None)
    ctx = open_context(args, args.update)
    message = ""
    mode = args.update
    collecting = False
    if not ctx.cache_file.is_file():
        answer = offer_collection(args, ctx)
        if answer == "quit":
            return 0
        collecting = answer == "yes"
    # The update the mode asks for, for the starting view (as list does)
    try:
        if collecting:
            collect_everything(args, ctx)
            mode = "offline"  # nothing newer to ask for
        if mode == "offline":
            prepare_rows(view_args(args, view), ctx, view.states(), mode)
        else:
            with status_hint("Updating the view", "Ctrl-C: stop and change the view"):
                prepare_rows(view_args(args, view), ctx, view.states(), mode)
    except KeyboardInterrupt as exc:
        # A second Ctrl-C while the first one was still stopping the update
        again = isinstance(exc.__context__, KeyboardInterrupt)
        if again or not open_list_after_interrupt():
            raise
        message = paint(
            "Update interrupted; showing the cached data. Change the view, then "
            "update it",
            COLOR_YELLOW_BOLD,
        )
        if collecting:
            rest = resume_command(everything_args(args), PR_STATES)
            message = paint(
                f"Collection interrupted. Continue it with:\n  {rest}",
                COLOR_YELLOW_BOLD,
            )
    if ctx.problem:
        message = paint(
            f"Could not update from GitHub: {ctx.problem}; the data may be stale",
            COLOR_YELLOW_BOLD,
        )
    session_dir = Path(tempfile.mkdtemp(prefix="pr-manager-"))
    try:
        (session_dir / "preview").mkdir()
        session = Session(
            session_dir,
            list(args.argv),
            view,
            stream_colored(sys.stderr, args.color),
            unicode_ok(sys.stderr),
            message,
            args.save_view,
        )
        COLOR.stdout = session.color
        session.save()
        lines = write_picker(session, args, ctx, keys)
        session.message = ""
        session.save()
        info_mode = args.info_mode
        if fzf_version < FZF_FULLSCREEN_VERSION:
            wanted = ".".join(map(str, FZF_FULLSCREEN_VERSION))
            logging.info("The fullscreen info needs fzf %s; showing it beside", wanted)
            info_mode = "preview"
            keys.pop("info_mode", None)
        header = session.header_file.read_text()
        command = fzf_command(fzf, session, keys, header, info_mode)
        with interrupts_left_to_children():
            result = subprocess.run(
                command,
                input="".join(f"{line}\n" for line in lines),
                text=True,
                check=False,
            )
        if result.returncode not in (0, FZF_NO_MATCH, FZF_CANCELLED):
            raise AppError(f"fzf failed (exit code {result.returncode})")
        session = Session.load(session_dir)
        if session.save_view:
            save_view(session.view)
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)
    return 0


# ---------------------------------------------------------------------------
# The commands the picker runs (`_manage DIR ACTION ...`)
# ---------------------------------------------------------------------------


def helper_args(session: Session) -> argparse.Namespace:
    """The settings of the session's command line, resolved again."""
    parser, _ = build_parser(color=False)
    args, _ = parser.parse_known_args(session.argv)
    config_file, explicit = config_path(args.config)
    args.config_values = load_config(config_file, explicit, quiet=True)
    resolve_settings(args, args.config_values)
    # What the session started with, then what the settings key changed
    args.started = {dest: getattr(args, dest) for dest in SESSION_SETTINGS}
    for dest, value in session.settings.items():
        if dest in SESSION_SETTINGS:
            setattr(args, dest, value)
    args.argv = session.argv
    COLOR.stdout = COLOR.stderr = session.color
    configure_logging(args.log_level)
    return args


def rows_of_keys(ctx: Context, keys: Sequence[str]) -> list[Row]:
    """The cached rows of repo#number keys, in order (unknown ones left out)."""
    rows = []
    for key in keys:
        repo, _, number = key.rpartition("#")
        entry = ctx.cache["repos"].get(repo)
        if not entry or not number.isdigit():
            continue
        rows += [Row(repo, pr) for pr in entry["prs"] if pr["number"] == int(number)]
    return rows


def not_ready_reason(pr: dict[str, Any]) -> str:
    """Why a cached pull request cannot be merged ('' when it can)."""
    if pr["state"] != "open":
        return f"it is {pr['state']}"
    if pr["draft"]:
        return "it is a draft"
    if pr["status"] != "approved":
        return f"it is not approved (status={pr['status'] or 'none'})"
    if pr["mergeable"] != "mergeable":
        return f"it is not mergeable (mergeable={pr['mergeable'] or '?'})"
    return ""


def skip_rows(rows: Sequence[Row], reason: Callable[[Row], str]) -> list[Row]:
    """The rows without a reason to skip them; the others are named."""
    kept = []
    for row in rows:
        why = reason(row)
        if why:
            print(f"{paint('Skipped', COLOR_YELLOW)} {row_key(row)}: {why}")
        else:
            kept.append(row)
    return kept


def act_merge(
    session: Session,
    args: argparse.Namespace,
    ctx: Context,
    rows: list[Row],
    quiet: bool,
) -> None:
    """Merge the ready rows; `quiet` counts the others instead of naming
    them. Asks for each one unless --no-input."""
    if quiet:
        ready = [r for r in rows if not not_ready_reason(r.pr)]
        if len(ready) < len(rows):
            print(f"{len(rows) - len(ready)} shown pull request(s) are not ready")
        rows = ready
    else:
        rows = skip_rows(rows, lambda r: not_ready_reason(r.pr))
    if not rows:
        session.message = "Nothing to merge"
        print("Nothing to merge")
        return
    print(f"\nPull requests to merge: {len(rows)}")
    print_plan(rows)
    merged = merge_rows(ctx, args, rows, asking=not args.no_input)
    session.forget_previews([row_key(r) for r in rows])
    session.message = f"Merged {len(merged)} of {len(rows)} pull request(s)"


def confirm_batch(question: str, args: argparse.Namespace) -> bool:
    """One yes/no question for a whole batch (yes with --no-input)."""
    if args.no_input:
        return True
    return ask(question, {"y": "yes"}, "[y]es / [N]o") == "yes"


def act_approve(
    session: Session, args: argparse.Namespace, ctx: Context, rows: list[Row]
) -> bool:
    """Approve the open rows (GitHub refuses one's own pull requests)."""
    client = ctx.client
    assert client is not None
    login = (
        view_author(dataclasses.replace(session.view, author=AUTHOR_ME), ctx) or ""
    ).lower()
    rows = skip_rows(
        rows,
        lambda r: (
            f"it is {r.pr['state']}"
            if r.pr["state"] != "open"
            else "it is your own"
            if login and r.pr["author"].lower() == login
            else ""
        ),
    )
    if not rows:
        session.message = "Nothing to approve"
        return True
    print(f"\nPull requests to approve: {len(rows)}")
    print_plan(rows)
    if not confirm_batch(f"\nApprove {len(rows)} pull request(s)?", args):
        session.message = "Nothing approved"
        return True
    approved = 0
    failed = False
    for row in rows:
        path = f"repos/{args.org}/{row.repo}/pulls/{row.pr['number']}/reviews"
        try:
            client.rest("POST", path, json={"event": "APPROVE"})
        except AppError as exc:
            print(f"{paint('Failed', COLOR_RED_BOLD)} {row_key(row)}: {exc}")
            failed = True
            continue
        approved += 1
        print(f"{paint('Approved', COLOR_GREEN_BOLD)} {row_key(row)}")
    refresh_pull_requests(client, ctx, args, rows, session.view.states())
    session.forget_previews([row_key(r) for r in rows])
    session.message = f"Approved {approved} of {len(rows)} pull request(s)"
    return not failed and not ctx.problem


DRAFT_MUTATION = (
    "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)
READY_MUTATION = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)


def act_draft(
    session: Session, args: argparse.Namespace, ctx: Context, rows: list[Row]
) -> bool:
    """Turn open drafts into ready pull requests and the others into drafts."""
    client = ctx.client
    assert client is not None
    rows = skip_rows(
        rows, lambda r: f"it is {r.pr['state']}" if r.pr["state"] != "open" else ""
    )
    done = {"draft": 0, "ready": 0}
    failed = False
    for row in rows:
        try:
            live = fetch_pull_request(client, args.org, row.repo, row.pr["number"])
            if live is None:
                raise AppError("not found")
            to_draft = not live["draft"]
            client.graphql(
                DRAFT_MUTATION if to_draft else READY_MUTATION, {"id": live["id"]}
            )
        except AppError as exc:
            print(f"{paint('Failed', COLOR_RED_BOLD)} {row_key(row)}: {exc}")
            failed = True
            continue
        row.pr["draft"] = to_draft
        done["draft" if to_draft else "ready"] += 1
        what = "Converted to draft" if to_draft else "Marked ready for review"
        print(f"{paint(what, COLOR_GREEN_BOLD)} {row_key(row)}")
    save_cache(ctx.cache_file, ctx.cache, touch=False)
    session.forget_previews([row_key(r) for r in rows])
    session.message = (
        f"{done['draft']} converted to draft, {done['ready']} marked ready for review"
    )
    return not failed


def act_close(
    session: Session, args: argparse.Namespace, ctx: Context, rows: list[Row]
) -> bool:
    """Close the open rows after one question, which can also have their
    branches deleted (only branches of the same repository)."""
    client = ctx.client
    assert client is not None
    rows = skip_rows(
        rows, lambda r: f"it is {r.pr['state']}" if r.pr["state"] != "open" else ""
    )
    if not rows:
        session.message = "Nothing to close"
        return True
    print(f"\nPull requests to close: {len(rows)}")
    print_plan(rows)
    answer = ask(
        f"\nClose {len(rows)} pull request(s)?",
        {"y": "close", "d": "close and delete branches"},
        "[y]es / [d] yes and delete the branches / [N]o",
    )
    if answer == "no":
        session.message = "Nothing closed"
        return True
    closed = 0
    for row in rows:
        path = f"repos/{args.org}/{row.repo}/pulls/{row.pr['number']}"
        try:
            live = fetch_pull_request(client, args.org, row.repo, row.pr["number"])
            client.rest("PATCH", path, json={"state": "closed"})
        except AppError as exc:
            print(f"{paint('Failed', COLOR_RED_BOLD)} {row_key(row)}: {exc}")
            continue
        closed += 1
        row.pr["state"] = "closed"
        print(f"{paint('Closed', COLOR_GREEN_BOLD)} {row_key(row)}")
        if answer != "close" and live and live["head_ref"]:
            if live["keep_branch"]:
                print(f"  kept the branch {live['head_ref']}: {live['keep_branch']}")
                continue
            try:
                client.rest(
                    "DELETE",
                    f"repos/{args.org}/{row.repo}/git/refs/heads/{live['head_ref']}",
                )
                print(f"  deleted the branch {live['head_ref']}")
            except AppError as exc:
                warn(f"the branch {live['head_ref']} was not deleted: {exc}")
    save_cache(ctx.cache_file, ctx.cache, touch=False)
    session.forget_previews([row_key(r) for r in rows])
    session.message = f"Closed {closed} of {len(rows)} pull request(s)"
    return closed == len(rows)


def act_refresh(
    session: Session, args: argparse.Namespace, ctx: Context, rows: list[Row]
) -> bool:
    """Read the rows from GitHub again."""
    client = ctx.client
    assert client is not None
    refresh_pull_requests(client, ctx, args, rows, session.view.states())
    session.forget_previews([row_key(r) for r in rows])
    session.message = f"Refreshed {len(rows)} pull request(s)"
    if ctx.problem:
        session.message = paint(f"Refresh failed: {ctx.problem}", COLOR_RED_BOLD)
    return not ctx.problem


def act_update(
    session: Session, args: argparse.Namespace, ctx: Context, mode: str
) -> bool:
    """A quick or full update for the author, states and repositories of
    the view."""
    view = session.view
    ns = view_args(args, view)
    update_cache(ns, ctx, mode, view.states(), view_author(view, ctx))
    shutil.rmtree(session.path / "preview", ignore_errors=True)
    (session.path / "preview").mkdir(exist_ok=True)
    session.message = f"{mode.capitalize()} update done"
    if ctx.problem:
        session.message += f" with problems: {ctx.problem}"
    return not ctx.problem


# What an open pull request waits for -> its color, in the order shown
OPEN_GROUPS = {
    "Ready to merge (approved)": COLOR_GREEN,
    "Waiting for review": COLOR_YELLOW,
    "Changes requested": COLOR_RED,
    "Conflicting": COLOR_RED,
    "Draft": COLOR_DIM,
    "No review required": COLOR_BLUE,
    "Other (mergeability unknown)": COLOR_DIM,
}


def open_group(pr: dict[str, Any]) -> str:
    """The one group of OPEN_GROUPS an open pull request counts in: what
    blocks it first, so that the groups add up to all open ones."""
    if pr["draft"]:
        return "Draft"
    if pr["mergeable"] == "conflicting":
        return "Conflicting"
    if pr["status"] == "changes_requested":
        return "Changes requested"
    if pr["status"] == "review_required":
        return "Waiting for review"
    if pr["mergeable"] != "mergeable":
        return "Other (mergeability unknown)"
    return "Ready to merge (approved)" if pr["status"] else "No review required"


def render_stats(cache: dict[str, Any], command: str) -> list[str]:
    """The statistics of the whole cache, whatever the view shows: when it was
    updated, the repositories, and the pull requests by state and, for the
    open ones, by what they wait for. `command` collects what is missing."""
    repos = cache["repos"]
    known = len({*cache["active"], *repos})
    prs = [pr for entry in repos.values() for pr in entry["prs"]]
    states = Counter(pr["state"] for pr in prs)
    groups = Counter(open_group(pr) for pr in prs if pr["state"] == "open")
    with_open = sum(
        any(pr["state"] == "open" for pr in e["prs"]) for e in repos.values()
    )
    everyone = cache["coverage"].get("*", {})
    updated = cache.get("updated_at") or ""
    point = complete_since(cache)
    width = max(map(len, OPEN_GROUPS)) + 2

    def line(label: str, value: object, color: str = "", note: str = "") -> str:
        number = f"{value:>6}"
        text = f"  {label:<{width}}{paint(number, color) if color else number}"
        return f"{text}  {paint(note, COLOR_DIM)}" if note else text

    lines = [
        paint(f"Cache statistics of {cache['org']}", COLOR_BLUE_BOLD)
        + paint("  (everything cached, not only the view)", COLOR_DIM),
        "",
        f"  {'Last update of anything':<{width}}{format_moment(updated)}",
        *(
            f"  {f'Last full {state} search':<{width}}{format_moment(everyone[state])}"
            for state in ("open", "merged", "closed")
            if everyone.get(state)
        ),
        *(
            [f"  {'All changes included up to':<{width}}{format_moment(point)}"]
            if point
            else [
                "",
                "  Not everything is collected yet. To do it, run:",
                f"    {command}",
            ]
        ),
        "",
        paint("Repositories", COLOR_BOLD),
        line("Known", known),
        line("With open pull requests", with_open),
        "",
        paint("Pull requests", COLOR_BOLD),
        line("Total", len(prs)),
    ]
    labels = {"open": "Open", "merged": "Merged", "closed": "Closed (not merged)"}
    for state, label in labels.items():
        scanned = sum(state in entry["states"] for entry in repos.values())
        note = f"scanned in {scanned} of {known} repositories"
        # Without a scan the number says nothing about GitHub
        value = states[state] if scanned or states[state] else "-"
        lines.append(line(label, value, STATE_COLORS[state], note))
    lines += ["", paint("Open pull requests", COLOR_BOLD)]
    lines += [line(name, groups[name], color) for name, color in OPEN_GROUPS.items()]
    return lines


def run_fzf_prompt(options: list[str], lines: Sequence[str]) -> tuple[int, list[str]]:
    """Run a small fzf picker on the terminal; returns its exit code and
    output lines (the query first, with --print-query)."""
    result = subprocess.run(
        [find_fzf()[0], "--ansi", "--layout=reverse", "--height=40%", *options],
        input="".join(f"{line}\n" for line in lines),
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout.rstrip("\n").split("\n")


def act_pick_author(session: Session, ctx: Context) -> None:
    """Pick the author of the view among the cached ones, or type a login."""
    counts: dict[str, int] = {}
    for entry in ctx.cache["repos"].values():
        for pr in entry["prs"]:
            counts[pr["author"]] = counts.get(pr["author"], 0) + 1
    lines = [
        f"{login}\t{count} cached pull request(s)"
        for login, count in sorted(counts.items(), key=lambda i: (-i[1], i[0].lower()))
    ]
    code, output = run_fzf_prompt(
        [
            "--print-query",
            "--delimiter=\t",
            "--prompt=Author> ",
            (
                "--header=Enter: pick, or type a login that is not listed; "
                f"Esc: keep {session.view.author}"
            ),
        ],
        lines,
    )
    if code == FZF_CANCELLED:
        return
    query, chosen = output[0].strip(), output[1:] if len(output) > 1 else []
    login = chosen[0].split("\t", 1)[0] if chosen and chosen[0] else query
    if not login:
        return
    if not LOGIN_RE.match(login):
        print(f"Not a GitHub login: {login}")
        wait_for_key()
        return
    session.view.author = session.view.login = login
    session.message = f"Showing the pull requests of {login}"


def act_filters(session: Session) -> None:
    """Edit the regex filters of the view, one at a time, and whether they
    ignore the case, until Esc."""
    while True:
        view = session.view
        width = max(len(label) for label in VIEW_FILTERS.values())
        lines = [
            f"{name}\t{label:<{width}}  {getattr(view, name) or paint('(none)', COLOR_DIM)}"
            for name, label in VIEW_FILTERS.items()
        ]
        case = "on" if view.ignore_case else "off"
        lines.append(f"ignore_case\t{'ignore-case':<{width}}  {case}")
        code, output = run_fzf_prompt(
            [
                "--delimiter=\t",
                "--with-nth=2..",
                "--prompt=Filter> ",
                (
                    "--header=Enter: edit (extended regex, empty clears it) or switch "
                    "ignore-case; Esc: done"
                ),
            ],
            lines,
        )
        if code != 0 or not output[0]:
            return
        name = output[0].split("\t", 1)[0]
        if name == "ignore_case":
            view.ignore_case = not view.ignore_case
            session.message = f"ignore-case {'on' if view.ignore_case else 'off'}"
            continue
        label = VIEW_FILTERS[name]
        code, output = run_fzf_prompt(
            [
                "--print-query",
                f"--query={getattr(view, name)}",
                f"--prompt={label}> ",
                "--header=Enter: set; Esc: cancel",
            ],
            [],
        )
        if code == FZF_CANCELLED:
            continue
        value = output[0]
        try:
            compile_pattern(value, view.ignore_case, f"--{label}")
        except AppError as exc:
            print(exc)
            wait_for_key()
            continue
        setattr(view, name, value)
        # A filter that is set has its own line in the header
        session.message = "" if value else f"{label} cleared"


def setting_text(value: Any) -> str:
    """A session setting as the settings window and the header show it."""
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def setting_origins(args: argparse.Namespace) -> dict[str, str]:
    """Where the starting value of each SESSION_SETTINGS comes from."""
    config_file, explicit = config_path(args.config)
    lines: dict[str, int] = {}
    config = load_config(config_file, explicit, quiet=True, lines=lines)
    origins = {}
    for setting in SETTINGS:
        if setting.dest not in SESSION_SETTINGS:
            continue
        if setting.dest in args.given:
            origins[setting.dest] = "command line"
        else:
            unset = argparse.Namespace(**{setting.dest: None})
            origins[setting.dest] = setting_source(
                setting, unset, config, lines, config_file.name
            )[1]
    return origins


def change_setting(session: Session, args: argparse.Namespace, dest: str) -> None:
    """Change one session setting: switch a switch, cycle a choice, or ask
    for a number (empty: back to the starting value)."""
    setting = next(s for s in SETTINGS if s.dest == dest)
    label, lowest = SESSION_SETTINGS[dest]
    current = session.settings.get(dest, args.started[dest])
    value: Any
    if setting.kind == "bool":
        value = not current
    elif setting.kind == "choice":
        value = setting.choices[
            (setting.choices.index(current) + 1) % len(setting.choices)
        ]
    else:
        code, output = run_fzf_prompt(
            [
                "--print-query",
                f"--prompt={label} (now {current})> ",
                (
                    f"--header=Enter: set (a number, at least {lowest}; empty: back "
                    f"to {args.started[dest]}); Esc: cancel"
                ),
            ],
            [],
        )
        if code == FZF_CANCELLED:
            return
        text = output[0].strip()
        if not text:
            value = args.started[dest]
        elif not text.isdigit() or int(text) < lowest:
            print(f"Invalid {label}: '{text}' (a number, at least {lowest})")
            wait_for_key()
            return
        else:
            value = int(text)
    if value == args.started[dest]:
        session.settings.pop(dest, None)
    else:
        session.settings[dest] = value
    session.message = f"{label} {setting_text(value)} for this session"


def act_settings(session: Session, args: argparse.Namespace) -> None:
    """Change SESSION_SETTINGS for the rest of the session, one at a time,
    until Esc. They are never saved."""
    origins = setting_origins(args)
    width = max(len(label) for label, _ in SESSION_SETTINGS.values())
    while True:
        rows = []
        for dest, (label, _) in SESSION_SETTINGS.items():
            started = setting_text(args.started[dest])
            if dest in session.settings:
                value = setting_text(session.settings[dest])
                note = f"this session; started as {started} from {origins[dest]}"
            else:
                value, note = started, origins[dest]
            rows.append((dest, label, value, note))
        values = max(len(value) for _, _, value, _ in rows)
        lines = [
            f"{dest}\t{label:<{width}}  "
            + paint(
                f"{value:<{values}}",
                COLOR_YELLOW_BOLD if dest in session.settings else "",
            )
            + f"  {paint(note, COLOR_DIM)}"
            for dest, label, value, note in rows
        ]
        code, output = run_fzf_prompt(
            [
                "--delimiter=\t",
                "--with-nth=2..",
                "--prompt=Setting> ",
                (
                    "--header=For this session only. Enter: switch, cycle or type "
                    "a number; Esc: done"
                ),
            ],
            lines,
        )
        if code != 0 or not output[0]:
            return
        change_setting(session, args, output[0].split("\t", 1)[0])


PREVIEW_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
    "number title url state isDraft createdAt updatedAt author { login } "
    "baseRefName headRefName reviewDecision mergeable mergeStateStatus "
    "viewerCanUpdateBranch additions deletions changedFiles body "
    "reviewRequests(first: 20) { nodes { requestedReviewer { "
    "... on User { login } ... on Team { name } } } } "
    "latestReviews(first: 20) { nodes { author { login } state } } "
    "commits(last: 1) { nodes { commit { statusCheckRollup { state "
    "contexts(first: 50) { totalCount "
    "checkRunCountsByState { state count } "
    "statusContextCountsByState { state count } nodes { "
    "... on CheckRun { name conclusion status } "
    "... on StatusContext { context state } } } } } } } "
    f"files(first: {PREVIEW_FILES}) {{ nodes {{ path additions deletions }} }} "
    "} } }"
)
CHECK_COLORS = {
    "success": COLOR_GREEN,
    "neutral": COLOR_DIM,
    "skipped": COLOR_DIM,
    "failure": COLOR_RED,
    "error": COLOR_RED,
    "timed_out": COLOR_RED,
    "cancelled": COLOR_YELLOW,
    "action_required": COLOR_YELLOW,
    "pending": COLOR_YELLOW,
    "expected": COLOR_YELLOW,
}
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
BLANK_LINES_RE = re.compile(r"\n\s*\n(\s*\n)+")


def render_preview(node: dict[str, Any]) -> list[str]:
    """The preview of a pull request: state, branches, reviews, checks,
    files and the start of its description."""

    def low(value: Any) -> str:
        return str(value or "").lower()

    author = (node.get("author") or {}).get("login") or "ghost"
    state = low(node.get("state")) + (" (draft)" if node.get("isDraft") else "")
    lines = [
        paint(f"#{node['number']} {node.get('title') or ''}", COLOR_BOLD),
        paint(node.get("url") or "", COLOR_LINK),
        "",
        f"State      {paint(state, STATE_COLORS.get(low(node.get('state')), ''))}",
        f"Author     {author}",
        f"Branches   {node.get('headRefName')} -> {node.get('baseRefName')}",
        (
            f"Created    {format_age(node.get('createdAt') or '')} ago, updated "
            f"{format_age(node.get('updatedAt') or '')} ago"
        ),
        f"Review     {low(node.get('reviewDecision')) or 'none'}",
        (
            f"Mergeable  {low(node.get('mergeable')) or '?'} "
            f"(merge state: {low(node.get('mergeStateStatus')) or '?'})"
        ),
        *(
            [
                "Behind     "
                + (
                    paint(
                        f"yes, behind {node.get('baseRefName')} (GitHub offers "
                        "Update branch)",
                        COLOR_YELLOW,
                    )
                    if node.get("viewerCanUpdateBranch")
                    else paint("no Update branch offered by GitHub", COLOR_DIM)
                )
            ]
            if low(node.get("state")) == "open"
            else []
        ),
        (
            f"Changes    +{node.get('additions', 0)} -{node.get('deletions', 0)} "
            f"in {node.get('changedFiles', 0)} file(s)"
        ),
    ]
    reviews = (node.get("latestReviews") or {}).get("nodes") or []
    requests_ = (node.get("reviewRequests") or {}).get("nodes") or []
    if reviews or requests_:
        lines += ["", paint("Reviews", COLOR_BOLD)]
        for review in reviews:
            who = (review.get("author") or {}).get("login") or "ghost"
            lines.append(f"  {who}: {low(review.get('state'))}")
        for request in requests_:
            reviewer = request.get("requestedReviewer") or {}
            lines.append(
                f"  {reviewer.get('login') or reviewer.get('name') or '?'}: requested"
            )
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = ((commits[0].get("commit") or {}) if commits else {}).get(
        "statusCheckRollup"
    ) or {}
    if rollup:
        overall = low(rollup.get("state"))
        counts = checks_field({"state": "OPEN", "commits": node.get("commits")})
        summary = ""
        if counts.get("checks"):
            pr = {"state": "open", "checks": counts["checks"]}
            legend = "(passed/failed/running)" if pr["checks"][2] else "(passed/failed)"
            summary = f" {checks_cell(pr, 0)} {paint(legend, COLOR_DIM)}"
        heading = paint("Checks", COLOR_BOLD)
        result = paint(overall, CHECK_COLORS.get(overall, ""))
        lines += ["", f"{heading} {result}{summary}"]
        contexts = rollup.get("contexts") or {}
        for check in contexts.get("nodes") or []:
            name = check.get("name") or check.get("context") or "?"
            result = low(
                check.get("conclusion") or check.get("status") or check.get("state")
            )
            lines.append(f"  {paint(result, CHECK_COLORS.get(result, ''))}  {name}")
        listed = len(contexts.get("nodes") or [])
        if (contexts.get("totalCount") or 0) > listed:
            lines.append(f"  ... and {contexts['totalCount'] - listed} more")
    files = (node.get("files") or {}).get("nodes") or []
    if files:
        lines += ["", paint("Files", COLOR_BOLD)]
        lines += [
            f"  {paint('+' + str(f.get('additions', 0)), COLOR_GREEN)} "
            f"{paint('-' + str(f.get('deletions', 0)), COLOR_RED)}  {f.get('path')}"
            for f in files
        ]
        if (node.get("changedFiles") or 0) > len(files):
            lines.append(f"  ... and {node['changedFiles'] - len(files)} more")
    # Descriptions are Markdown that often holds HTML (bots); show it as text
    body = HTML_COMMENT_RE.sub("", (node.get("body") or "").replace("\r", ""))
    body = BLANK_LINES_RE.sub("\n\n", html.unescape(HTML_TAG_RE.sub("", body)))
    body = body.strip()
    if body:
        text = body.split("\n")
        lines += ["", paint("Description", COLOR_BOLD), *text[:PREVIEW_BODY_LINES]]
        if len(text) > PREVIEW_BODY_LINES:
            lines.append(
                paint(f"... {len(text) - PREVIEW_BODY_LINES} more lines", COLOR_DIM)
            )
    return lines


def preview_text(session: Session, args: argparse.Namespace, key: str) -> str:
    """The preview of one pull request, read from GitHub once per session
    (until an action changes the pull request)."""
    cached = session.preview_file(key)
    if cached.is_file():
        return cached.read_text(encoding="utf-8")
    repo, _, number = key.rpartition("#")
    try:
        token = get_github_token(args.token, args.token_file, args.config_values)
        client = make_client(token)
        client.max_pauses = 0  # say it at once instead of a silent pause
        data = client.graphql(
            PREVIEW_QUERY, {"owner": args.org, "name": repo, "number": int(number)}
        )
        node = (data.get("repository") or {}).get("pullRequest")
        if not node:
            raise AppError(f"{key} was not found")
    except (AppError, ValueError) as exc:
        return f"No preview: {exc}\n"
    text = "".join(f"{line}\n" for line in render_preview(node))
    cached.parent.mkdir(exist_ok=True)
    cached.write_text(text, encoding="utf-8")
    return text


def act_print(session: Session, args: argparse.Namespace, key: str) -> None:
    """Print the info of one pull request in fzf's place (the print key),
    colored only when standard output takes colors."""
    text = preview_text(session, args, key)
    if not stream_colored(sys.stdout, args.color):
        text = ANSI_RE.sub("", text)
    print(text, end="")


def print_action(session: Session, key: str) -> str:
    """The fzf action that ends fzf, printing the info of `key` in its
    place; nothing without a pull request under the cursor."""
    if not key:
        return ""
    command = f"{helper_command(session)} print {shlex.quote(key)}"
    return fzf_action("become", command)


def reload_actions(session: Session) -> str:
    """The fzf actions that show the rows and header written last."""
    rows = shlex.quote(str(session.rows_file))
    header = shlex.quote(str(session.header_file))
    return f"{fzf_action('reload', f'cat {rows}')}+" + fzf_action(
        "transform-header", f"cat {header}"
    )


ITEM_ACTIONS = ("merge", "merge-ready", "approve", "draft", "close", "refresh")


def manage_helper(argv: Sequence[str]) -> int:
    """
    `_manage DIR ACTION [ARG...]`, what the picker runs: show (write the
    view and answer with the fzf actions that show it), view NAME, save-view
    (switch saving it on exit), preview KEY, print KEY (in fzf's place),
    print-action KEY, open URL..., pick-author, filters, settings, stats, update quick|full, and the
    actions on repo#number keys (ITEM_ACTIONS).
    """
    if len(argv) < 2:
        raise AppError("usage: _manage DIR ACTION [ARG...]")
    session = Session.load(Path(argv[0]))
    action, rest = argv[1], list(argv[2:])
    args = helper_args(session)
    key = rest[0] if rest else ""
    if action == "preview":
        print(preview_text(session, args, key), end="")
        return 0
    if action == "print":
        act_print(session, args, key)
        return 0
    if action == "print-action":
        print(print_action(session, key))
        return 0
    if action == "open":
        for url in rest:
            webbrowser.open(url)
        return 0
    if action in ("show", "view", "save-view"):
        if action == "view":
            session.view = change_view(
                session.view, rest[0] if rest else "", shown_columns(args)
            )
            session.message = ""
        elif action == "save-view":
            session.save_view = not session.save_view
            will = "will" if session.save_view else "will not"
            session.message = f"The view {will} be saved on exit"
        ctx = open_context(args, "offline")
        write_picker(session, args, ctx, active_keys(args))
        session.message = ""
        session.save()
        print(reload_actions(session))
        return 0

    # The rest runs in the terminal (fzf's execute) and changes the session;
    # `quiet` goes back to the list at once, otherwise a key press is awaited
    # so that the output can be read
    quiet = True
    try:
        if action == "pick-author":
            act_pick_author(session, open_context(args, "offline"))
        elif action == "filters":
            act_filters(session)
        elif action == "settings":
            act_settings(session, args)
        elif action == "stats":
            collect = resume_command(everything_args(args), PR_STATES)
            cache = open_context(args, "offline").cache
            print("\n".join(render_stats(cache, collect)))
            print()
            quiet = False
        else:
            ctx = open_context(args, "offline", live=True)
            if action == "update" and rest and rest[0] in ("quick", "full"):
                quiet = act_update(session, args, ctx, rest[0])
            elif action in ITEM_ACTIONS:
                rows = rows_of_keys(ctx, rest)
                if action in ("merge", "merge-ready"):
                    act_merge(session, args, ctx, rows, action == "merge-ready")
                    quiet = False
                elif action == "approve":
                    quiet = act_approve(session, args, ctx, rows)
                elif action == "draft":
                    quiet = act_draft(session, args, ctx, rows)
                elif action == "close":
                    quiet = act_close(session, args, ctx, rows)
                else:
                    quiet = act_refresh(session, args, ctx, rows)
            else:
                raise AppError(f"Unknown manage action '{action}'")
    except AppError as exc:
        report(str(exc))
        session.message = paint(f"Error: {exc}", COLOR_RED_BOLD)
        quiet = False
    except KeyboardInterrupt:
        # Back to the list; what an action did before is worth reading first
        session.message = paint("Interrupted", COLOR_YELLOW_BOLD)
        quiet = action not in ITEM_ACTIONS or action == "refresh"
    finally:
        session.save()
    if not quiet:
        wait_for_key()
    return 0


def cmd_config(args: argparse.Namespace) -> int:  # pragma: no cover - handled in main
    """Placeholder: the config command is answered by main() before settings resolve."""
    raise AssertionError("unreachable")


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "sync": cmd_sync,
    "list": cmd_list,
    "merge": cmd_merge,
    "manage": cmd_manage,
    "config": cmd_config,
}


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


HELP_MODE = ["auto"]  # the --color mode that applies to help and usage output
OPTION_RE = re.compile(r"(?<![\w-])(--[a-z][a-z-]*|-[A-Za-z])(?![\w-])")
METAVAR_RE = re.compile(r"\b[A-Z][A-Z_]+\b")
HEADING_RE = re.compile(r"^[A-Za-z][A-Za-z ]*:$")


def stream_colored(stream: Any, mode: str) -> bool:
    """Whether output to `stream` is colored under the --color `mode`."""
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR"):
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def colorize_help(text: str) -> str:
    """
    Color help or usage text (what argparse 3.14+ does by itself): headings,
    options, metavars, command names and the commands in the examples.
    """

    def options(chunk: str, metavars: bool) -> str:
        chunk = OPTION_RE.sub(lambda m: f"{COLOR_GREEN_BOLD}{m[0]}{COLOR_RESET}", chunk)
        if metavars:
            chunk = METAVAR_RE.sub(lambda m: f"{COLOR_BLUE}{m[0]}{COLOR_RESET}", chunk)
        return chunk

    out: list[str] = []
    in_usage = in_examples = False
    for raw in text.split("\n"):
        line = raw
        if line.startswith("usage:"):
            in_usage = True
            line = f"{COLOR_BOLD}usage:{COLOR_RESET}{options(line[6:], True)}"
        elif in_usage and line.strip():
            line = options(line, True)
        elif HEADING_RE.match(line):
            in_usage = False
            in_examples = line == "Examples:"
            line = f"{COLOR_YELLOW_BOLD}{line}{COLOR_RESET}"
        elif not line.strip():
            in_usage = False
        elif in_examples and (m := re.match(r"^(\s+)(\S+)(.*?)(\s+# .*)?$", line)):
            line = f"{m[1]}{COLOR_BOLD}{m[2]}{COLOR_RESET}{options(m[3], False)}"
            if m[4]:
                line += f"{COLOR_DIM}{m[4]}{COLOR_RESET}"
        elif m := re.match(r"^(\s+)(-.*?)(\s{2,}.*|)$", line):
            line = f"{m[1]}{options(m[2], True)}{options(m[3], False)}"
        elif m := re.match(r"^(    )([a-z][a-z-]*)(\s{2,}.*)$", line):
            line = f"{m[1]}{COLOR_GREEN_BOLD}{m[2]}{COLOR_RESET}{options(m[3], False)}"
        else:
            line = options(line, False)
        out.append(line)
    return "\n".join(out)


class HelpParser(argparse.ArgumentParser):
    """An argument parser whose help and usage output is colored, following
    --color, on every Python version (and even when the environment is
    ignored with python -I)."""

    def _print_message(self, message: str, file: Any = None) -> None:
        stream = file or sys.stderr
        if message and stream_colored(stream, HELP_MODE[0]):
            message = colorize_help(message)
        super()._print_message(message, file)


def add_show_checks(
    parser: argparse.ArgumentParser | argparse._ArgumentGroup,
) -> None:
    """--show-checks and --no-show-checks (list and manage)."""
    add_toggle(
        parser,
        ("--show-checks",),
        "show_checks",
        "Show the CHECKS column: the CI checks of the latest commit of open pull "
        "requests as passed/failed, with /running while some run; manage also "
        "sorts by it then (env: PR_MANAGER_SHOW_CHECKS, default: false)",
        "--no-show-checks",
    )


def add_show_behind(
    parser: argparse.ArgumentParser | argparse._ArgumentGroup,
) -> None:
    """--show-behind and --no-show-behind (list and manage)."""
    add_toggle(
        parser,
        ("--show-behind",),
        "show_behind",
        "Show the BEHIND column after MERGEABLE: open pull requests whose branch "
        "is behind its base, as far as GitHub tells (it cannot tell for forks "
        "that do not allow edits by maintainers); manage also sorts by it then "
        "(env: PR_MANAGER_SHOW_BEHIND, default: false)",
        "--no-show-behind",
    )


def add_toggle(
    parser: argparse.ArgumentParser | argparse._ArgumentGroup,
    flags: tuple[str, ...],
    dest: str,
    help_text: str,
    negative: str,
) -> None:
    """Add a boolean option and its negation sharing one destination, left
    unset (None) by default so the environment and config file can apply."""
    parser.add_argument(
        *flags,
        dest=dest,
        action="store_const",
        const=True,
        default=None,
        help=help_text,
    )
    parser.add_argument(
        negative,
        dest=dest,
        action="store_const",
        const=False,
        default=None,
        help=f"Negate {flags[-1]} (overrides the environment and the config file)",
    )


def common_options() -> HelpParser:
    """Options shared by every command (a parent parser)."""
    parent = HelpParser(add_help=False, allow_abbrev=False)
    common = parent.add_argument_group("General options")
    common.add_argument(
        "-C",
        "--color",
        dest="color",
        choices=COLOR_MODES,
        default=None,
        help=(
            "Color the output: auto (in terminals), always (also when piped) "
            f"or never (env: {ENV_COLOR}, default: auto; NO_COLOR is honored in auto "
            f"mode)"
        ),
    )
    common.add_argument(
        "-c",
        "--config",
        dest="config",
        metavar="FILE",
        help=(
            f"Config file of KEY=VALUE lines (env: {ENV_CONFIG}; default: "
            f"~/.config/{PROG_NAME}/{PROG_NAME}.conf)"
        ),
    )
    common.add_argument(
        "-L",
        "--log-level",
        dest="log_level",
        choices=LOG_LEVELS,
        default=None,
        help=(
            "What to log on stderr: error, warning, info (settings, cache and "
            "scan steps) or debug (every API request); env: PR_MANAGER_LOG_LEVEL, "
            "default: warning"
        ),
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Same as --log-level info (unless a more detailed level is set)",
    )
    common.add_argument(
        "--show-config",
        dest="show_config",
        action="store_true",
        help=(
            "Show the settings this command line resolves to and where each one comes "
            "from, then exit"
        ),
    )
    common = parent.add_argument_group("GitHub access")
    group = common.add_mutually_exclusive_group()
    group.add_argument(
        "-k",
        "--token",
        dest="token",
        help=(
            f"GitHub token (overrides {GITHUB_TOKEN_ENV}). Visible in the process "
            f"list and shell history; prefer -K/--token-file, {GITHUB_TOKEN_FILE_ENV} "
            f"or {GITHUB_TOKEN_ENV}"
        ),
    )
    group.add_argument(
        "-K",
        "--token-file",
        dest="token_file",
        metavar="FILE",
        help=(
            f"Read the GitHub token from FILE ('-' for stdin; overrides "
            f"{GITHUB_TOKEN_FILE_ENV} and {GITHUB_TOKEN_ENV})"
        ),
    )
    common = parent.add_argument_group("Data and performance")
    common.add_argument(
        "-O",
        "--org",
        dest="org",
        metavar="ORG",
        help=("GitHub organization (env: PR_MANAGER_ORG); needed, there is no default"),
    )
    common.add_argument(
        "-D",
        "--cache-file",
        dest="cache_file",
        metavar="FILE",
        help=(
            "Cache file (env: PR_MANAGER_CACHE_FILE; default: "
            f"~/.cache/{PROG_NAME}/ORG.json; relative paths are relative to the "
            f"current directory)"
        ),
    )
    common.add_argument(
        "-w",
        "--workers",
        dest="workers",
        type=int,
        default=None,
        metavar="N",
        help=(
            f"Concurrent API requests (env: PR_MANAGER_WORKERS, default: "
            f"{DEFAULT_WORKERS})"
        ),
    )
    return parent


def add_scope_arguments(parser: argparse.ArgumentParser) -> None:
    """Options that choose repositories (all commands that scan)."""
    group = parser.add_argument_group("Repository selection")
    group.add_argument(
        "-r",
        "--repo",
        metavar="REGEX",
        help="Only repositories whose name matches the extended regex",
    )
    group.add_argument(
        "-e",
        "--exclude-repo",
        dest="exclude_repo",
        metavar="REGEX",
        help="Skip repositories matching the regex (applied after -r)",
    )
    group.add_argument(
        "-l",
        "--limit",
        metavar="RANGE",
        help="Repositories to use: N (the first N), N:M (N+1 to M) or :M",
    )
    add_toggle(
        group,
        ("-i", "--ignore-case"),
        "ignore_case",
        "Match -r, -e, -t and -T case-insensitively (env: PR_MANAGER_IGNORE_CASE, "
        "default: false)",
        "--no-ignore-case",
    )


def add_filter_arguments(parser: argparse.ArgumentParser) -> None:
    """Options that choose pull requests (list and merge)."""
    add_scope_arguments(parser)
    group = parser.add_argument_group("Pull request filters")
    group.add_argument(
        "-t",
        "--title",
        metavar="REGEX",
        help="Only pull requests whose title matches the regex",
    )
    group.add_argument(
        "-T",
        "--exclude-title",
        dest="exclude_title",
        metavar="REGEX",
        help="Skip pull requests whose title matches the regex",
    )
    who = group.add_mutually_exclusive_group()
    who.add_argument(
        "-a",
        "--author",
        metavar="LOGIN",
        help="Pull requests of this author (default: the owner of the token)",
    )
    who.add_argument(
        "-A",
        "--all-authors",
        dest="all_authors",
        action="store_true",
        help="Pull requests of every author",
    )
    updating = parser.add_argument_group("Updating the cache")
    modes = updating.add_mutually_exclusive_group()
    modes.add_argument(
        "--update",
        dest="update",
        choices=UPDATE_MODES,
        default=None,
        metavar="MODE",
        help=(
            "What to refresh from GitHub first: offline (nothing), lazy (the "
            "pull requests shown; falls back to the cache with a warning), "
            "quick (also finds new ones in the repositories already known for "
            "the author) or full (finds them in every repository; for -A the "
            "same as sync). env: PR_MANAGER_UPDATE, default: lazy"
        ),
    )
    for flags, mode, text in (
        (
            ("-x", "--offline"),
            "offline",
            "Same as --update offline: use the cache only",
        ),
        (("-u", "--quick-update"), "quick", "Same as --update quick"),
        (("-U", "--full-update"), "full", "Same as --update full"),
    ):
        modes.add_argument(
            *flags,
            dest="update",
            action="store_const",
            const=mode,
            default=None,
            help=text,
        )


def add_state_argument(parser: argparse.ArgumentParser, default_text: str) -> None:
    """The -s/--state option."""
    parser.add_argument_group("Pull request states").add_argument(
        "-s",
        "--state",
        action="append",
        metavar="STATE",
        help=(
            "Pull request state: open, closed, merged or all (letters o, c, m work "
            "too); "
            f"repeat the option or separate by commas. {default_text}"
        ),
    )


def add_version(parser: argparse.ArgumentParser) -> None:
    """The --version option."""
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROG_NAME} {__version__}",
        help="Show the version and exit",
    )


def build_parser(
    prog: str = PROG, color: bool = True
) -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    """Return the main parser and the parser of each command."""
    # argparse 3.14+ would color on its own; HelpParser does it for every version
    colors: dict[str, Any] = {"color": False} if sys.version_info >= (3, 14) else {}
    common = common_options()
    leaves: dict[str, argparse.ArgumentParser] = {}

    def command_kwargs(summary: str) -> dict[str, Any]:
        return {
            "description": f"{PROG_NAME} {__version__}\n"
            + "\n".join(textwrap.wrap(summary, 78)),
            "formatter_class": argparse.RawDescriptionHelpFormatter,
            "allow_abbrev": False,
            **colors,
        }

    parser = HelpParser(
        prog=prog,
        epilog=(
            "Run '%(prog)s COMMAND --help' for the options of a command.\n"
            "'%(prog)s version' and '%(prog)s help' print the version and this "
            "help.\n\n"
            "Examples:\n"
            "  %(prog)s sync   # scan every repository for open pull requests\n"
            "  %(prog)s list   # your open pull requests\n"
            "  %(prog)s list -A -S approved -m mergeable   # everyone's ready\n"
            "  %(prog)s merge -n   # preview what would be merged\n"
            "  %(prog)s manage   # browse and act on your pull requests in fzf\n"
            "  %(prog)s config   # settings and where each one comes from\n\n"
            "Settings are taken from the command line, then from environment variables "
            "(PR_MANAGER_COLOR, _CONFIG, _ORG, _CACHE_FILE, _WORKERS, _DELAY, "
            "_NO_INPUT, _IGNORE_CASE, _SAVE_VIEW, _SHOW_BEHIND, _SHOW_CHECKS, _INFO_MODE, "
            "_ALLOW_MERGE_READY, "
            "_KEY_<ACTION>), "
            "then from the config file (KEY=VALUE lines using the same names), then "
            f"built-in defaults. The token is read from -K/--token-file, "
            f"{GITHUB_TOKEN_FILE_ENV} "
            f"or {GITHUB_TOKEN_ENV} (also as config file keys)."
        ),
        **command_kwargs(
            "List, browse and merge pull requests across the repositories of a GitHub "
            "organization (-O/--org or PR_MANAGER_ORG)."
        ),
    )
    add_version(parser)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add_command(
        name: str, summary: str, description: str, examples: Sequence[str] = ()
    ) -> argparse.ArgumentParser:
        epilog = "Examples:\n" + "\n".join(f"  %(prog)s {e}" for e in examples)
        sub = commands.add_parser(
            name,
            parents=[common],
            help=summary,
            epilog=epilog if examples else None,
            **command_kwargs(description),
        )
        add_version(sub)
        leaves[name] = sub
        return sub

    sync = add_command(
        "sync",
        "Refresh the cache from GitHub",
        "Refresh the local cache: forget repositories that were deleted or archived "
        "and scan the "
        "others for pull requests. Without options all repositories are rescanned for "
        "open pull requests.",
        (
            "   # scan all repositories for open pull requests",
            "-s all -r '^api'   # open, closed and merged PRs of matching repositories",
            "-N   # only repositories not scanned yet (resumes an interrupted sync)",
            "-s all -N -w 4   # collect everything once, gently",
            "--incremental   # afterwards: only what changed since the last time",
        ),
    )
    add_scope_arguments(sync)
    add_state_argument(sync, "Default: open.")
    sync.add_argument(
        "-N",
        "--new-only",
        dest="new_only",
        action="store_true",
        help=(
            "Scan only repositories not yet scanned for these states (also resumes an "
            "interrupted sync)"
        ),
    )
    sync.add_argument(
        "--incremental",
        action="store_true",
        help=(
            "Collect only what changed since the last such update, for everyone and "
            "in all states; everything must have been collected once (-s all -N)"
        ),
    )
    sync.add_argument(
        "--since",
        default=None,
        metavar="WHEN",
        help=(
            "Incremental update from this moment instead: a date (2026-11-28, "
            "2026.11.28, 11/28/2026) or a period (1d, 2w, 3mo, 1y)"
        ),
    )

    listing = add_command(
        "list",
        "List the cached pull requests",
        "List pull requests from the cache (the cache is filled automatically when it "
        "is empty). "
        "Columns the filters fix, such as the author, are left out and named in a "
        "Filters line.",
        (
            "   # your open pull requests",
            "-A -S approved -m mergeable   # everyone's pull requests ready to merge",
            "-s open,merged -A -o age   # newest first, open and merged",
            "-x   # cache only, no API calls",
            "-u   # also find new ones in repositories already known",
            "-U   # also find new ones in every repository",
        ),
    )
    add_filter_arguments(listing)
    add_state_argument(listing, "Default: open.")
    shown = listing.add_argument_group("Review and sorting")
    shown.add_argument(
        "-S",
        "--status",
        choices=tuple(STATUS_FILTERS),
        help=(
            "Review status: approved, pending (review required), changes (changes "
            "requested), none, not-approved"
        ),
    )
    shown.add_argument(
        "-m",
        "--mergeable",
        choices=tuple(MERGEABLE_FILTERS),
        help="Mergeability: mergeable, conflicting, unknown, not-mergeable",
    )
    shown.add_argument(
        "-o",
        "--sort",
        choices=SORT_FIELDS,
        default="repo",
        help=(
            "Sort by this column (default: repo; age ascending is newest first, "
            "behind puts the ones behind their base first, checks the ones with "
            "the most failed checks)"
        ),
    )
    shown.add_argument(
        "-R", "--reverse", action="store_true", help="Reverse the sort order"
    )
    add_show_behind(shown)
    add_show_checks(shown)

    merge = add_command(
        "merge",
        "Merge approved and mergeable pull requests",
        "Merge the open, approved, mergeable, non-draft pull requests that match the "
        "filters. "
        "Each one is checked again on GitHub right before merging, merged with a "
        "merge commit and "
        "its branch deleted.",
        (
            "-n   # preview, merge nothing",
            "-y -d 30 -r my-service   # no questions, 30 seconds between merges",
            "-n -t 'dependabot|renovate' -A   # preview bot pull requests of everyone",
        ),
    )
    add_filter_arguments(merge)
    merging = merge.add_argument_group("Merging")
    merging.add_argument(
        "-n",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Show what would be merged without merging",
    )
    merging.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Merge without asking for each pull request",
    )
    merging.add_argument(
        "-d",
        "--delay",
        type=int,
        default=None,
        metavar="SECONDS",
        help=(
            f"Seconds to wait between merges (env: PR_MANAGER_DELAY, default: "
            f"{DEFAULT_DELAY})"
        ),
    )
    add_toggle(
        merging,
        ("-I", "--no-input"),
        "no_input",
        "Never prompt; fail instead (env: PR_MANAGER_NO_INPUT)",
        "--input",
    )

    manage = add_command(
        "manage",
        "Browse and act on pull requests in fzf",
        "Show the cached pull requests in fzf and act on them with keys: open, "
        "merge, approve, close, toggle draft and refresh the selected ones (Tab "
        "selects several), show or print the info of one, update the cache, and "
        "change the view (sort, "
        "state, review status, mergeability, author, regex filters) on the fly "
        "from the cache. The options set the starting view. Keys can be changed "
        "with PR_MANAGER_KEY_<ACTION> (see the config command); fzf 0.56 or newer "
        "is needed.",
        (
            "   # your open pull requests",
            "-A --ready   # everyone's pull requests ready to merge",
            "-o age -R --save-view   # oldest first; remember the view on exit",
            "--info-mode fullscreen   # the info over the whole picker",
            "-I -d 30   # merge without questions, 30 seconds apart",
        ),
    )
    add_filter_arguments(manage)
    add_state_argument(manage, "Default: open.")
    viewing = manage.add_argument_group("Starting view")
    viewing.add_argument(
        "-S",
        "--status",
        choices=tuple(STATUS_FILTERS),
        help="Review status: approved, pending, changes, none, not-approved",
    )
    viewing.add_argument(
        "-m",
        "--mergeable",
        choices=tuple(MERGEABLE_FILTERS),
        help="Mergeability: mergeable, conflicting, unknown, not-mergeable",
    )
    viewing.add_argument(
        "-o",
        "--sort",
        choices=SORT_FIELDS,
        default=None,
        help="Sort by this column (default: repo)",
    )
    add_show_behind(viewing)
    add_show_checks(viewing)
    viewing.add_argument(
        "-R",
        "--reverse",
        action="store_const",
        const=True,
        default=None,
        help="Reverse the sort order",
    )
    viewing.add_argument(
        "--ready",
        action="store_true",
        help="Only open, approved, mergeable pull requests that are not drafts",
    )
    add_toggle(
        viewing,
        ("--save-view",),
        "save_view",
        "Start from the view saved by the last run and save it on exit, in "
        "${XDG_STATE_HOME:-~/.local/state}/pr-manager/view.json; options still "
        "change it (env: PR_MANAGER_SAVE_VIEW, default: false)",
        "--no-save-view",
    )
    informing = manage.add_argument_group("Info")
    informing.add_argument(
        "--info-mode",
        choices=INFO_MODES,
        default=None,
        help=(
            "Where the info key (ctrl-o) shows a pull request: preview (fzf's "
            "preview window beside the list) or fullscreen (over the whole "
            "picker, fzf 0.59 or newer); it follows the cursor, the key, esc or q "
            "close it, and alt-z switches the mode while it is shown. The print key "
            "(alt-p) prints the info of the current pull request and quits (env: "
            "PR_MANAGER_INFO_MODE, default: preview)"
        ),
    )
    acting = manage.add_argument_group("Actions")
    add_toggle(
        acting,
        ("--allow-merge-ready",),
        "allow_merge_ready",
        "Offer the key that merges every ready pull request shown (alt-M; env: "
        "PR_MANAGER_ALLOW_MERGE_READY, default: false)",
        "--no-allow-merge-ready",
    )
    acting.add_argument(
        "-d",
        "--delay",
        type=int,
        default=None,
        metavar="SECONDS",
        help=(
            f"Seconds to wait between merges (env: PR_MANAGER_DELAY, default: "
            f"{DEFAULT_DELAY})"
        ),
    )
    add_toggle(
        acting,
        ("-I", "--no-input"),
        "no_input",
        "Merge and approve without asking (the key press is the confirmation; "
        "closing still asks); env: PR_MANAGER_NO_INPUT",
        "--input",
    )

    add_command(
        "config",
        "Show the settings and where each one comes from",
        "Show the settings a run would use and where each one comes from (command "
        "line, environment, "
        "config file with its line number, or default). Nothing is contacted or "
        "changed. "
        "Append --show-config to any command to check a whole command line.",
        (
            "   # all settings and their sources",
            "-c ~/.config/pr-manager/team.conf   # with another config file",
        ),
    )
    return parser, leaves


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line tool and return its exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = early_color(argv)
    HELP_MODE[0] = mode
    parser, leaves = build_parser(color=mode != "never")

    # `version` and `help` as the command win over everything else
    if argv and argv[0] == "version":
        print(f"{PROG_NAME} {__version__}")
        return 0
    if argv and argv[0] == "help":
        parser.print_help()
        return 0

    if argv and argv[0] == "_manage":
        try:
            return manage_helper(argv[1:])
        except AppError as exc:
            report(str(exc))
            return exc.code
        except KeyboardInterrupt:
            return 130

    leaf = leaves.get(argv[0], parser) if argv else parser
    reject_short_equals(leaf, argv, SHORT_VALUE_OPTS)
    args, extras = parser.parse_known_args(argv)
    extras = [arg for arg in extras if arg != "--"]
    if extras:
        leaf.error(f"unrecognized arguments: {' '.join(extras)}")

    resolve_color(mode)
    args.argv = argv
    try:
        config_file, explicit = config_path(args.config)
        lines: dict[str, int] = {}
        args.config_values = load_config(config_file, explicit, lines=lines)
        if args.command == "config" or args.show_config:
            return show_config(args, config_file, args.config_values, lines)
        resolve_settings(args, args.config_values)
        resolve_color(args.color)
        if args.verbose and LOG_LEVELS.index(args.log_level) < LOG_LEVELS.index("info"):
            args.log_level = "info"
        configure_logging(args.log_level)
        log_settings(args, config_file)
        if not args.org:
            leaf.error("no organization given; use -O/--org or set PR_MANAGER_ORG")
        if args.workers < 1:
            leaf.error("--workers must be at least 1")
        return COMMANDS[args.command](args)
    except AppError as exc:
        report(str(exc))
        return exc.code
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except BrokenPipeError:
        # Output piped into a command that exited early (e.g. `| head`)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 1


if __name__ == "__main__":
    sys.exit(main())
