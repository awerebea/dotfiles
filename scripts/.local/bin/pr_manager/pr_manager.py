#!/usr/bin/env python3
"""
Pull request manager for the example-org GitHub organization.

Finds, lists and merges pull requests across all repositories of the
organization, using a local JSON cache so that listing does not need to ask
GitHub about every repository each time.

Commands:
- sync: refresh the cache from GitHub (prune removed repos, scan the rest)
- list: show the cached pull requests that match the filters
- merge: merge the approved and mergeable open pull requests that match
- config: show the settings and where each one comes from

Requirements:
- A GitHub token that can read the organization's pull requests (and merge
  them, for the merge command): GITHUB_PAT, FILE__GITHUB_PAT, -K/--token-file
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# External dependencies (keep in sync with requirements.txt)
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
        import requests  # noqa: F401, PLC0415

        return
    except ImportError:
        pass

    script = Path(__file__).resolve()
    venv_python = script.parent / ".venv" / "bin" / "python"
    if not os.environ.get(_BOOTSTRAP_ENV) and _can_import(str(venv_python), "requests"):
        os.environ[_BOOTSTRAP_ENV] = "1"
        os.execv(str(venv_python), [str(venv_python), sys.argv[0], *sys.argv[1:]])

    requirements = script.parent / "requirements.txt"
    if os.environ.get(_NO_INSTALL_ENV):
        print(
            "Error: required Python packages are missing "
            f"({', '.join(REQUIRED_PACKAGES)}) and {_NO_INSTALL_ENV} is set. "
            f"Install them with: pip install -r {requirements}",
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
            f"manually: pip install -r {requirements}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    sys.path.insert(0, target)
    os.environ["PYTHONPATH"] = os.pathsep.join(
        filter(None, [target, os.environ.get("PYTHONPATH")])
    )


_ensure_dependencies()

import requests  # noqa: E402

# Semantic version: MAJOR for breaking CLI or behavior changes, MINOR for new
# features, PATCH for fixes. Bump it with every change to this script.
__version__ = "1.2.0"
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

GITHUB_ORGANIZATION = "example-org"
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
# The cache is saved after this many scanned repositories (and at the end)
SAVE_EVERY = 25
CACHE_SCHEMA = 1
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
SORT_FIELDS = ("repo", "author", "age", "status", "state", "mergeable")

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
    Setting("PR_MANAGER_ORG", "org", "str", GITHUB_ORGANIZATION, "--org"),
    Setting("PR_MANAGER_CACHE_FILE", "cache_file", "str", "", "--cache-file"),
    Setting("PR_MANAGER_WORKERS", "workers", "int", DEFAULT_WORKERS, "--workers"),
    Setting("PR_MANAGER_DELAY", "delay", "int", DEFAULT_DELAY, "--delay"),
    Setting("PR_MANAGER_NO_INPUT", "no_input", "bool", False, "--no-input"),
)
CONFIG_KEYS = {s.key for s in SETTINGS} | {GITHUB_TOKEN_ENV, GITHUB_TOKEN_FILE_ENV}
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
    then config file, then the built-in default."""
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
    """The report of the `config` command and --show-config."""
    rows: list[tuple[str, str, str]] = []
    values: dict[str, Any] = {}
    for setting in SETTINGS:
        if not hasattr(args, setting.dest):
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
    cache = cache_file_path(
        values.get("cache_file", ""), values.get("org", GITHUB_ORGANIZATION)
    )
    print(f"\n{paint('Runtime', COLOR_BOLD)}")
    runtime = [
        ("python", f"{sys.version.split()[0]} ({sys.executable})"),
        ("token", token_source(args, config, lines, config_file.name)),
        ("cache", f"{cache} ({'found' if cache.exists() else 'not found'})"),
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
    raise AppError(
        "GitHub token not found. Provide it with -K/--token-file or -k/--token, "
        f"or set {GITHUB_TOKEN_FILE_ENV} or {GITHUB_TOKEN_ENV} in the "
        "environment or the config file."
    )


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------

PR_FIELDS = (
    "number title url state reviewDecision mergeable isDraft createdAt author { login }"
)
REPO_PRS_QUERY = (
    "query($owner: String!, $name: String!, $cursor: String, "
    "$states: [PullRequestState!]) { repository(owner: $owner, name: $name) { "
    "pullRequests(first: 100, after: $cursor, states: $states) { "
    f"nodes {{ {PR_FIELDS} }} pageInfo {{ hasNextPage endCursor }} }} }} }}"
)
PR_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
    f"{PR_FIELDS} headRefName headRepository {{ nameWithOwner }} }} }} }}"
)


class Client:
    """A small GitHub API client: REST and GraphQL with retries for transient
    failures. One requests session per thread, so it can be shared by workers."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.local = threading.local()
        self._login: str | None = None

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
        the RETRY_DELAYS backoff.

        Raises:
            AppError: On a failure that retrying cannot fix (bad token, rate
                limit) or when the retries run out
        """
        url = path if path.startswith("http") else f"{GITHUB_API}/{path.lstrip('/')}"
        last = "no response"
        for attempt in range(len(RETRY_DELAYS) + 1):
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
                limited = response.status_code == HTTP_TOO_MANY_REQUESTS or (
                    response.status_code == HTTP_FORBIDDEN
                    and response.headers.get("X-RateLimit-Remaining") == "0"
                )
                if limited:
                    reset = response.headers.get("X-RateLimit-Reset", "")
                    when = ""
                    if reset.isdigit():
                        when = (
                            f"; resets at {datetime.fromtimestamp(int(reset)):%H:%M:%S}"
                        )
                    raise AppError(f"GitHub rate limit exceeded{when}")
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
        """A GraphQL call returning its `data`."""
        response = self.request(
            "POST", "graphql", json={"query": query, "variables": variables}
        )
        try:
            body = response.json()
        except ValueError as exc:
            raise AppError(
                f"GitHub GraphQL returned a non-JSON response ({response.status_code})"
            ) from exc
        if body.get("errors"):
            messages = "; ".join(str(e.get("message", e)) for e in body["errors"])
            raise AppError(f"GitHub GraphQL error: {messages}")
        data = body.get("data")
        if not isinstance(data, dict):
            raise AppError(f"GitHub GraphQL returned no data ({response.status_code})")
        return data

    def login(self) -> str:
        """The login the token belongs to."""
        if self._login is None:
            self._login = str(self.rest("GET", "user")["login"])
        return self._login


def make_client(token: str) -> Client:
    """Create the API client (a seam for tests)."""
    return Client(token)


def list_org_repositories(client: Client, org: str) -> list[dict[str, Any]]:
    """All repositories of the organization (name and archived flag)."""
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
        if len(batch) < 100:  # noqa: PLR2004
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
    }


def fetch_repository_prs(
    client: Client, org: str, repo: str, states: Sequence[str]
) -> list[dict[str, Any]]:
    """All pull requests of a repository in the given states."""
    prs: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = client.graphql(
            REPO_PRS_QUERY,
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
    return pr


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
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017


def empty_cache(org: str) -> dict[str, Any]:
    """A cache without repositories."""
    return {"schema": CACHE_SCHEMA, "org": org, "updated_at": "", "repos": {}}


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
    return cache


def save_cache(path: Path, cache: dict[str, Any]) -> None:
    """Write the cache atomically (parent directories are created)."""
    cache["updated_at"] = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(cache, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    logging.info("Saved the cache to %s", path)


def apply_scan(
    cache: dict[str, Any], repo: str, prs: list[dict[str, Any]], states: Sequence[str]
) -> None:
    """
    Store the pull requests found for a repository: the cached ones in the
    scanned states are replaced, so a PR that left a state (e.g. was merged)
    disappears from it; PRs in other states are kept.
    """
    entry = cache["repos"].setdefault(repo, {"states": [], "prs": []})
    kept = [pr for pr in entry["prs"] if pr["state"] not in states]
    entry["prs"] = kept + prs
    entry["states"] = sorted(set(entry["states"]) | set(states))
    entry["scanned_at"] = now_iso()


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
) -> list[Row]:
    """
    The cached pull requests matching the filters, in this order: repository
    (-r, -e, -l), then state, author, title (-t, -T), status and mergeable.
    """
    title_in = compile_pattern(args.title, args.ignore_case, "--title")
    title_out = compile_pattern(args.exclude_title, args.ignore_case, "--exclude-title")
    status_ok = STATUS_FILTERS[args.status] if getattr(args, "status", None) else None
    merge_ok = (
        MERGEABLE_FILTERS[args.mergeable] if getattr(args, "mergeable", None) else None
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
            tzinfo=timezone.utc  # noqa: UP017
        )
    except ValueError:
        return 0.0
    return max((datetime.now(timezone.utc) - created).total_seconds(), 0.0)  # noqa: UP017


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


def sort_rows(rows: list[Row], field: str, reverse: bool) -> list[Row]:
    """Sort rows; age ascending means newest first, the others A to Z."""
    keys: dict[str, Callable[[Row], Any]] = {
        "repo": lambda r: (r.repo.lower(), r.pr["number"]),
        "author": lambda r: (r.pr["author"].lower(), r.repo.lower(), r.pr["number"]),
        "age": lambda r: (age_seconds(r.pr["created_at"]), r.repo.lower()),
        "status": lambda r: (r.pr["status"], r.repo.lower(), r.pr["number"]),
        "state": lambda r: (r.pr["state"], r.repo.lower(), r.pr["number"]),
        "mergeable": lambda r: (r.pr["mergeable"], r.repo.lower(), r.pr["number"]),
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


def render_table(rows: Sequence[Row], hidden: set[str], width: int) -> list[str]:
    """
    A table of the rows; the TITLE column takes the width that is left.
    Columns named in `hidden` are left out.
    """
    columns: list[tuple[str, Callable[[Row], str], dict[str, str] | None]] = [
        ("REPO", lambda r: r.repo, None),
        ("PR", lambda r: f"#{r.pr['number']}", None),
        ("AUTHOR", lambda r: r.pr["author"], None),
        ("STATE", lambda r: r.pr["state"], STATE_COLORS),
        ("STATUS", lambda r: r.pr["status"] or "none", STATUS_COLORS),
        ("MERGEABLE", lambda r: r.pr["mergeable"] or "?", MERGEABLE_COLORS),
        ("AGE", lambda r: format_age(r.pr["created_at"]), None),
    ]
    columns = [c for c in columns if c[0].lower() not in hidden]
    cells = [
        [
            get(r) + (" (draft)" if name == "PR" and r.pr["draft"] else "")
            for name, get, _ in columns
        ]
        for r in rows
    ]
    widths = [
        max(len(name), *(len(row[i]) for row in cells))
        for i, (name, _, _) in enumerate(columns)
    ]
    fixed = sum(widths) + 2 * len(widths) + 2
    title_width = max(width - fixed, 20)
    lines = []
    header = "  ".join(
        f"{name:<{w}}" for (name, _, _), w in zip(columns, widths, strict=True)
    )
    lines.append(paint(f"{header}  TITLE", COLOR_BOLD))
    for row, cell in zip(rows, cells, strict=True):
        parts = []
        for (name, _, palette), w, text in zip(columns, widths, cell, strict=True):
            color = ""
            if palette is not None:
                raw = {
                    "STATE": row.pr["state"],
                    "STATUS": row.pr["status"],
                    "MERGEABLE": row.pr["mergeable"],
                }[name]
                color = palette.get(raw, COLOR_DIM)
            parts.append(paint(f"{text:<{w}}", color))
        title = row.pr["title"]
        if len(title) > title_width:
            title = title[: title_width - 3] + "..."
        lines.append(f"{'  '.join(parts)}  {title}")
    return lines


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def terminal_progress(done: int, total: int, label: str) -> None:
    """A one-line progress counter on stderr (terminals only)."""
    if sys.stderr.isatty():
        print(f"\r\033[K[{done}/{total}] {label}", end="", file=sys.stderr, flush=True)


def sync_cache(
    client: Client,
    cache: dict[str, Any],
    cache_file: Path,
    args: argparse.Namespace,
    states: Sequence[str],
    new_only: bool,
) -> int:
    """
    Refresh the cache: prune repositories that were deleted or archived, then
    scan the repositories in scope (all of them, or with `new_only` only those
    not yet scanned for these states).

    Returns:
        The number of repositories that could not be scanned
    """
    print(f"{stamp()} Listing repositories of {args.org}")
    repos = list_org_repositories(client, args.org)
    active = [r["name"] for r in repos if not r["archived"]]
    pruned = [name for name in list(cache["repos"]) if name not in active]
    for name in pruned:
        del cache["repos"][name]
    if pruned:
        print(
            f"{stamp()} Removed {len(pruned)} deleted or archived repositories from "
            f"the cache"
        )

    scope = select_repositories(active, args)
    if new_only:
        scope = [
            n
            for n in scope
            if not set(states) <= set(cache["repos"].get(n, {}).get("states", []))
        ]
    if not scope:
        print(f"{stamp()} Nothing to scan")
        save_cache(cache_file, cache)
        return 0
    print(
        f"{stamp()} Scanning {len(scope)} of {len(active)} repositories "
        f"({', '.join(states)})"
    )

    failures: list[str] = []
    done = 0
    try:
        with ThreadPoolExecutor(max_workers=max(args.workers, 1)) as pool:
            futures = {
                pool.submit(fetch_repository_prs, client, args.org, n, states): n
                for n in scope
            }
            for future in as_completed(futures):
                name = futures[future]
                done += 1
                try:
                    found = future.result()
                    logging.debug("%s: %s pull requests", name, len(found))
                    apply_scan(cache, name, found, states)
                except AppError as exc:
                    failures.append(f"{name}: {exc}")
                terminal_progress(done, len(scope), name)
                if done % SAVE_EVERY == 0:
                    save_cache(cache_file, cache)
    finally:
        if sys.stderr.isatty():
            print("\r\033[K", end="", file=sys.stderr)
        save_cache(cache_file, cache)
    for failure in failures:
        print(f"{paint('Failed', COLOR_RED_BOLD)} {failure}", file=sys.stderr)
    total_prs = sum(len(e["prs"]) for e in cache["repos"].values())
    print(
        f"{stamp()} Scanned {len(scope) - len(failures)} repositories, "
        f"{total_prs} pull requests cached in {cache_file}"
    )
    return len(failures)


@dataclass
class Context:
    """What the commands that talk to GitHub share."""

    client: Client
    cache: dict[str, Any]
    cache_file: Path


def open_context(args: argparse.Namespace) -> Context:
    """Create the client and load the cache."""
    token = get_github_token(args.token, args.token_file, args.config_values)
    cache_file = cache_file_path(args.cache_file, args.org)
    return Context(make_client(token), load_cache(cache_file, args.org), cache_file)


def cmd_sync(args: argparse.Namespace) -> int:
    """Refresh the cache from GitHub."""
    states = parse_states(args.state)
    ctx = open_context(args)
    failed = sync_cache(
        ctx.client, ctx.cache, ctx.cache_file, args, states, args.new_only
    )
    return 1 if failed else 0


def prepare_rows(
    args: argparse.Namespace, ctx: Context, states: list[str]
) -> tuple[list[Row], str | None]:
    """
    Bring the cache up to date as asked (-u, or when it has nothing for the
    states) and select the pull requests of the author and filters.
    """
    covered = [
        e for e in ctx.cache["repos"].values() if set(states) <= set(e["states"])
    ]
    if args.update or not covered:
        if not args.update:
            print(f"{stamp()} The cache has nothing for {', '.join(states)}; scanning")
        if sync_cache(
            ctx.client, ctx.cache, ctx.cache_file, args, states, new_only=False
        ):
            warn("Some repositories could not be scanned; the result may be incomplete")
    else:
        missing = len(ctx.cache["repos"]) - len(covered)
        if missing:
            warn(
                f"{missing} cached repositories were not scanned for "
                f"{', '.join(states)}; "
                f"run '{PROG} sync -s {','.join(states)}' (or use -u)"
            )
    author = None if args.all_authors else (args.author or ctx.client.login())
    if author == "@me":
        author = ctx.client.login()
    return select_pull_requests(ctx.cache, args, states, author), author


def cmd_list(args: argparse.Namespace) -> int:
    """List the cached pull requests that match the filters."""
    states = parse_states(args.state)
    ctx = open_context(args)
    rows, author = prepare_rows(args, ctx, states)
    rows = sort_rows(rows, args.sort, args.reverse)

    # Columns whose value the filters fix are left out and named instead
    fixed: list[str] = []
    hidden: set[str] = set()
    if author:
        hidden.add("author")
        fixed.append(f"author={author}")
    if len(states) == 1:
        hidden.add("state")
        fixed.append(f"state={states[0]}")
    if args.status in ("approved", "pending", "changes", "none"):
        hidden.add("status")
        fixed.append(f"status={args.status}")
    if args.mergeable in ("mergeable", "conflicting", "unknown"):
        hidden.add("mergeable")
        fixed.append(f"mergeable={args.mergeable}")

    if fixed:
        print(paint(f"Filters: {', '.join(fixed)}", COLOR_DIM))
    if not rows:
        print("No pull requests found")
        return 0
    width = shutil.get_terminal_size((120, 24)).columns
    for line in render_table(rows, hidden, width):
        print(line)
    repos = len({r.repo for r in rows})
    print(
        paint(
            f"\n{len(rows)} pull request(s) in {repos} "
            f"repositor{'y' if repos == 1 else 'ies'}",
            COLOR_DIM,
        )
    )
    return 0


def confirm(question: str, args: argparse.Namespace) -> bool:
    """Ask a yes/no question (default no); -y answers yes."""
    if args.yes:
        return True
    if args.no_input or not sys.stdin.isatty():
        raise AppError(
            "Cannot ask for confirmation without a terminal; pass -y/--yes or "
            "-n/--dry-run"
        )
    try:
        answer = input(f"{question} [y/N]: ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def merge_one(ctx: Context, args: argparse.Namespace, row: Row, position: str) -> bool:
    """
    Merge one pull request after checking its live state: still open,
    approved and mergeable. Its branch is deleted when it lives in the same
    repository.

    Returns:
        True if it was merged
    """
    pr = row.pr
    label = f"{row.repo}#{pr['number']}"
    print(f"\n{stamp()} {paint(label, COLOR_BLUE_BOLD)}  {position}  {pr['title']}")
    print(f"  {pr['url']}")
    live = fetch_pull_request(ctx.client, args.org, row.repo, pr["number"])
    if live is None or live["state"] != "open":
        print(f"{stamp()} {paint('Skipped', COLOR_YELLOW)}: no longer open")
        remove_cached_pr(ctx.cache, row.repo, pr["number"])
        return False
    if live["status"] != "approved" or live["mergeable"] != "mergeable":
        print(
            f"{stamp()} {paint('Skipped', COLOR_YELLOW)}: no longer approved and "
            f"mergeable "
            f"(status={live['status'] or 'none'}, mergeable={live['mergeable'] or '?'})"
        )
        pr.update(status=live["status"], mergeable=live["mergeable"])
        return False
    if not confirm("  Merge this pull request?", args):
        print(f"{stamp()} {paint('Skipped', COLOR_YELLOW)}")
        return False
    path = f"repos/{args.org}/{row.repo}/pulls/{pr['number']}"
    try:
        ctx.client.rest("PUT", f"{path}/merge", json={"merge_method": "merge"})
    except AppError as exc:
        print(f"{stamp()} {paint('Failed', COLOR_RED_BOLD)}: {exc}", file=sys.stderr)
        return False
    print(f"{stamp()} {paint('Merged', COLOR_GREEN_BOLD)}")
    remove_cached_pr(ctx.cache, row.repo, pr["number"])
    if (
        live["head_ref"]
        and live["head_repo"].lower() == f"{args.org}/{row.repo}".lower()
    ):
        try:
            ctx.client.rest(
                "DELETE",
                f"repos/{args.org}/{row.repo}/git/refs/heads/{live['head_ref']}",
            )
        except AppError as exc:
            warn(f"merged, but the branch {live['head_ref']} was not deleted: {exc}")
    return True


def cmd_merge(args: argparse.Namespace) -> int:
    """Merge the approved and mergeable open pull requests that match."""
    ctx = open_context(args)
    args.status = "approved"
    args.mergeable = "mergeable"
    rows, author = prepare_rows(args, ctx, ["open"])
    rows = [r for r in sort_rows(rows, "repo", False) if not r.pr["draft"]]
    who = "all authors" if author is None else author
    print(f"Approved and mergeable open pull requests of {who}: {len(rows)}")
    if not rows:
        return 0
    for row in rows:
        print(f"  {row.pr['url']}")
    if args.dry_run:
        print(f"\n{paint('[DRY RUN]', COLOR_YELLOW_BOLD)} Nothing was merged.")
        return 0

    merged: list[str] = []
    started = time.monotonic()
    try:
        for index, row in enumerate(rows, start=1):
            if merge_one(ctx, args, row, f"[{index}/{len(rows)}]"):
                merged.append(row.pr["url"])
                if index < len(rows) and args.delay:
                    print(f"{stamp()} Waiting {args.delay}s before the next one")
                    time.sleep(args.delay)
    finally:
        save_cache(ctx.cache_file, ctx.cache)
    elapsed = int(time.monotonic() - started)
    print(f"\nMerged {len(merged)} of {len(rows)} pull request(s) in {elapsed}s")
    for url in merged:
        print(f"  {url}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:  # pragma: no cover - handled in main
    """Placeholder: the config command is answered by main() before settings resolve."""
    raise AssertionError("unreachable")


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "sync": cmd_sync,
    "list": cmd_list,
    "merge": cmd_merge,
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
        help=(
            f"GitHub organization (env: PR_MANAGER_ORG, default: {GITHUB_ORGANIZATION})"
        ),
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
    group.add_argument(
        "-i",
        "--ignore-case",
        dest="ignore_case",
        action="store_true",
        help="Match -r, -e, -t and -T case-insensitively",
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
    group.add_argument(
        "-u",
        "--update",
        action="store_true",
        help=(
            "Refresh the repositories in scope from GitHub first (also finds new pull "
            "requests)"
        ),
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
            "  %(prog)s config   # settings and where each one comes from\n\n"
            "Settings are taken from the command line, then from environment variables "
            "(PR_MANAGER_COLOR, _CONFIG, _ORG, _CACHE_FILE, _WORKERS, _DELAY, "
            "_NO_INPUT), "
            "then from the config file (KEY=VALUE lines using the same names), then "
            f"built-in defaults. The token is read from -K/--token-file, "
            f"{GITHUB_TOKEN_FILE_ENV} "
            f"or {GITHUB_TOKEN_ENV} (also as config file keys)."
        ),
        **command_kwargs(
            f"List and merge pull requests across the {GITHUB_ORGANIZATION} GitHub "
            f"organization."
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
            "-u -r 'api|service' -i   # refresh these repositories first",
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
        help="Sort by this column (default: repo; age ascending is newest first)",
    )
    shown.add_argument(
        "-R", "--reverse", action="store_true", help="Reverse the sort order"
    )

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

    leaf = leaves.get(argv[0], parser) if argv else parser
    reject_short_equals(leaf, argv, SHORT_VALUE_OPTS)
    args, extras = parser.parse_known_args(argv)
    extras = [arg for arg in extras if arg != "--"]
    if extras:
        leaf.error(f"unrecognized arguments: {' '.join(extras)}")

    resolve_color(mode)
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
