#!/usr/bin/env python3
"""Pick a directory below a root with fzf and print it, for a shell to cd into.

A program cannot change the directory of the shell that started it, so this
tool only prints the chosen path. `fzf-cd init zsh` (or bash) prints the shell
function `cdf` that runs it and does the cd:

    eval "$(fzf-cd init zsh)"
    cdf                 # pick a directory below the current one
    cdf -r ~/projects   # pick a directory below ~/projects
    cdf infra           # the same, with the initial query "infra"
    cdf ../..           # a path as the first argument is the root, like -r

The candidates come from fd when it is installed (fast, and it follows the
.gitignore rules), otherwise from a built-in walk. When the root has no
candidate at all the root itself is printed, so that `cdf -r /mnt/foo/bar`
jumps there instead of showing an empty picker; otherwise a "." entry (first by
default, see --self) selects the root itself.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fnmatch
import itertools
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import IO

# Semantic version: MAJOR for breaking CLI or behavior changes, MINOR for new
# features, PATCH for fixes. Bump it with every change to this script.
__version__ = "3.0.0"

# Canonical program name for the version output (GNU: a constant, never
# derived from argv[0]); usage and error messages use the invoked name (PROG).
PROG_NAME = "fzf-cd"
PROG = Path(sys.argv[0]).name
# Short options that take a value. Used to enforce GNU rules that argparse does
# not: `-r=x` is rejected instead of silently meaning `-r x`.
SHORT_VALUE_OPTS = "rdeicL"

# Settings: environment variable names double as config file keys
ENV_ROOT = "FZF_CD_ROOT"
ENV_DEPTH = "FZF_CD_DEPTH"
ENV_CYCLE = "FZF_CD_CYCLE"
ENV_SELF = "FZF_CD_SELF"
ENV_CONFIG = "FZF_CD_CONFIG"
ENV_LOG_LEVEL = "FZF_CD_LOG_LEVEL"
CONFIG_KEYS = {ENV_ROOT, ENV_DEPTH, ENV_CYCLE, ENV_SELF, ENV_LOG_LEVEL}
DEFAULT_CONFIG = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    / PROG_NAME
    / f"{PROG_NAME}.conf"
)
# --log-level: what the log messages on stderr include; every level also
# includes the more severe ones
LOG_LEVELS = ("error", "warning", "info", "debug")
DEFAULT_LOG_LEVEL = "warning"
BACKENDS = ("auto", "fd", "python")
SHELLS = ("bash", "zsh")

# Directories that are never offered, unless --include removes the exclusion.
# Patterns without a slash match a directory name at any depth; the others
# are anchored at the root (see Excluder).
DEFAULT_EXCLUDES = (
    ".git",
    "*.git/hooks",
    "*.git/info",
    "*.git/logs",
    "*.git/objects",
    "*.git/refs",
    "*.git/rr-cache",
    "*.git/worktrees",
    ".terraform",
    "node_modules",
)
SELF_ENTRY = "."
# A first argument of one of these shapes is the root, not part of the query.
# Only the shape decides, never what exists on disk
PATH_WORDS = (".", "..", "~")
PATH_PREFIXES = ("/", "./", "../", "~/")
# --self: where the "." entry goes in the list. The first line is the one fzf
# selects when it opens, so "first" makes Enter enter the root itself
SELF_POSITIONS = ("first", "last", "none")
DEFAULT_SELF = "first"
# fzf exits with 1 when nothing matched and 130 when the user cancelled
FZF_NO_MATCH = 1
FZF_CANCELLED = 130
READ_CHUNK = 65536

# The shell function printed by `init`. It turns --cycle on (cdf --no-cycle
# turns it off again). Output that is not a directory (help, version) is
# shown instead of being used as the target.
INIT_FUNCTION = r"""cdf() {
    local __fzf_cd_out
    __fzf_cd_out=$(command fzf-cd select --cycle "$@") || return $?
    if [ -d "$__fzf_cd_out" ]; then
        builtin cd -- "$__fzf_cd_out"
    elif [ -n "$__fzf_cd_out" ]; then
        printf '%s\n' "$__fzf_cd_out"
    fi
}
"""

log = logging.getLogger(PROG_NAME)


class AppError(Exception):
    """An expected failure, reported as 'Error: <message>' with exit code 1."""


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def positive_int_text(value: str) -> str:
    """An argparse `type=` for a positive integer, kept as text so that it can
    be resolved together with the environment and the config file."""
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError(f"invalid value '{value}': must be a positive integer")
    return value


def build_parser() -> argparse.ArgumentParser:
    base = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    base.add_argument(
        "--version",
        action="version",
        version=f"{PROG_NAME} {__version__}",
        help="show the version and exit",
    )

    parser = argparse.ArgumentParser(
        prog=PROG,
        description=f"{PROG_NAME} {__version__}\nPick a directory with fzf and print it.",
        epilog="Precedence: command line > environment > config file > default.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[base],
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    commands.add_parser("version", help="show the version and exit")
    commands.add_parser("help", help="show this help and exit")

    select = commands.add_parser(
        "select",
        parents=[base],
        allow_abbrev=False,
        help="pick a directory and print its path",
        usage=f"{PROG} select [OPTIONS] [QUERY ...]",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Pick a directory below a root with fzf (fd when available, otherwise a built-in\n"
            "walk) and print its path. When the root has no candidate the root itself is\n"
            "printed; otherwise a '.' entry selects the root (see --self)."
        ),
        epilog=SELECT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    select.add_argument(
        "query",
        nargs="*",
        metavar="QUERY",
        help="initial fzf query (several words are joined with spaces); without -r a "
        "first word that looks like a path (/..., ./..., ../..., ~/..., '.', '..', "
        "'~') is the root instead",
    )
    select.add_argument(
        "-r",
        "--root",
        metavar="PATH",
        help=f"directory to search (env: {ENV_ROOT}, default: current directory)",
    )
    select.add_argument(
        "-d",
        "--depth",
        metavar="NUM",
        type=positive_int_text,
        help=(
            f"maximum search depth, 1 is the root's children (env: {ENV_DEPTH}, default: no limit)"
        ),
    )
    select.add_argument(
        "--cycle",
        action="store_const",
        const=True,
        dest="cycle",
        default=None,
        help=f"wrap around at the ends of the list (env: {ENV_CYCLE}, default: off; "
        "the cdf function turns it on)",
    )
    select.add_argument(
        "--no-cycle",
        action="store_const",
        const=False,
        dest="cycle",
        default=None,
        help="do not wrap around at the ends of the list",
    )
    select.add_argument(
        "--self",
        choices=SELF_POSITIONS,
        dest="self_entry",
        metavar="POSITION",
        help=(
            "where the '.' entry (the root itself) goes: "
            f"{', '.join(SELF_POSITIONS)}; first is the one fzf selects when it opens "
            f"(env: {ENV_SELF}, default: {DEFAULT_SELF})"
        ),
    )
    select.add_argument(
        "-e",
        "--exclude",
        metavar="PATTERN",
        action="append",
        default=[],
        help="exclude directories matching PATTERN (repeatable; a pattern starting with "
        "'-' needs the attached form: -e-x or --exclude=-x)",
    )
    select.add_argument(
        "-i",
        "--include",
        metavar="PATTERN",
        action="append",
        default=[],
        help="remove the exclusions that PATTERN matches, defaults included (repeatable)",
    )
    select.add_argument(
        "--backend",
        choices=BACKENDS,
        default="auto",
        help="where the candidates come from: fd, the built-in walk, or fd when "
        "available (default: auto)",
    )
    select.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        type=Path,
        help=f"config file (env: {ENV_CONFIG}, default: {DEFAULT_CONFIG})",
    )
    select.add_argument(
        "-L",
        "--log-level",
        choices=LOG_LEVELS,
        metavar="LEVEL",
        help=(
            f"what to log on stderr: {', '.join(LOG_LEVELS)} "
            f"(env: {ENV_LOG_LEVEL}, default: {DEFAULT_LOG_LEVEL})"
        ),
    )
    select.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="same as --log-level info (unless a more detailed level is set)",
    )

    init = commands.add_parser(
        "init",
        parents=[base],
        allow_abbrev=False,
        help="print the shell function cdf",
        description=(
            f"{PROG_NAME} {__version__}\n"
            "Print the shell function cdf, which runs 'fzf-cd select' and changes to the\n"
            "directory it prints. It needs fzf-cd on PATH."
        ),
        epilog=f'Example: eval "$({PROG_NAME} init zsh)"',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    init.add_argument("shell", choices=SHELLS, help="the shell to print it for")
    return parser


SELECT_EPILOG = f"""\
PATTERNS:
    A pattern without a slash matches a directory name at any depth
    (node_modules); one with a slash is anchored at the root (build/dev) and
    its * does not cross a slash. Globs (*, ?, [a-z], **) are allowed.
    Excluded by default:
    {", ".join(DEFAULT_EXCLUDES)}.
    -i removes every exclusion that it matches: -i '*.git/*' brings back all
    the .git subdirectories, -i '*.git/l*' only .git/logs.

EXAMPLES:
    cdf                       # search below the current directory
    cdf mydir                 # with the initial query "mydir"
    cdf ~/projects mydir      # below ~/projects, with the query "mydir"
    cdf ../..                 # below the grandparent directory
    cdf -d 3                  # at most 3 levels deep
    cdf --no-cycle            # do not wrap around at the ends of the list
    cdf -r ~/x --self last    # the '.' entry at the end of the list
    cdf -r ~/projects         # below ~/projects
    cdf -e build -i build/dev # exclude build except build/dev
    cdf -i '*.git/*'          # include the .git subdirectories

NOTES:
    - Without -r, a first argument starting with /, ./, ../ or ~/ (or being
      '.', '..' or '~') is the root; it is an error if it is not a directory.
      Other arguments (some/path, .some, ..some) are the query. To search for
      a leading slash, quote it as an fzf exact match: "'/src".
    - fd is used when installed, and then follows its own ignore rules
      (.gitignore, .fdignore); the built-in walk reads no ignore files.
    - Symbolic links to directories are followed.

EXIT CODES:
    0 success (also when nothing was picked), 1 failure, 2 usage error,
    130 interrupted

Precedence: command line > environment > config file > default."""


def reject_short_equals(argv: Sequence[str]) -> None:
    """Reject `-r=value`: under GNU rules only long options take `=`."""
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
# Settings: command line > environment > config file > default
# --------------------------------------------------------------------------


def load_config(path: Path, explicit: bool) -> dict[str, str]:
    """Read KEY=VALUE lines as data (never executed)."""
    if not path.is_file():
        if explicit:
            raise AppError(f"Config file not found: {path}")
        return {}
    config: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ")
        key, sep, value = line.partition("=")
        if not sep:
            print(f"Warning: {path}:{number}: ignoring invalid line", file=sys.stderr)
            continue
        if key not in CONFIG_KEYS:
            print(f"Warning: {path}:{number}: ignoring unknown key '{key}'", file=sys.stderr)
            continue
        if len(value) > 1 and value[0] in "\"'" and value.endswith(value[0]):
            value = value[1:-1]
        if value.startswith("~/"):
            value = str(Path.home() / value[2:])
        config[key] = value
    return config


def resolve(cli: str | None, env_name: str, config: dict[str, str], default: str = "") -> str:
    """Precedence: command line > environment > config file > default."""
    for value in (cli, os.environ.get(env_name), config.get(env_name)):
        if value:
            return value
    return default


def configure_logging(level: str) -> None:
    """Send log messages of the given level (see LOG_LEVELS) and above to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logging.basicConfig(handlers=[handler], force=True)
    log.setLevel(level.upper())


@dataclasses.dataclass(frozen=True)
class Settings:
    root: str
    depth: int | None
    excludes: tuple[str, ...]
    query: str
    backend: str
    cycle: bool
    self_entry: str


def effective_excludes(extra: Iterable[str], includes: Iterable[str]) -> list[str]:
    """The default and user exclusions, minus those that an include pattern
    matches."""
    include_patterns = list(includes)
    return [
        pattern
        for pattern in (*DEFAULT_EXCLUDES, *extra)
        if not any(fnmatch.fnmatchcase(pattern, include) for include in include_patterns)
    ]


BOOL_VALUES = {
    "1": True,
    "true": True,
    "yes": True,
    "on": True,
    "0": False,
    "false": False,
    "no": False,
    "off": False,
}


def resolve_bool(cli: bool | None, env_name: str, config: dict[str, str], default: bool) -> bool:
    """Precedence: command line > environment > config file > default."""
    if cli is not None:
        return cli
    text = resolve(None, env_name, config)
    if not text:
        return default
    try:
        return BOOL_VALUES[text.lower()]
    except KeyError:
        raise AppError(
            f"Invalid {env_name} value: '{text}' (use true, false, yes, no, on, off, 1 or 0)"
        ) from None


def is_path_argument(word: str) -> bool:
    return word in PATH_WORDS or word.startswith(PATH_PREFIXES)


def logical_abspath(path: str) -> str:
    """Make path absolute the way the shell's cd does: relative to $PWD, which
    keeps the symbolic links used to get here, so that '..' goes back up the
    same way. os.getcwd() is the fallback when $PWD is not this directory."""
    cwd = os.environ.get("PWD", "")
    try:
        usable = os.path.isabs(cwd) and os.path.samefile(cwd, ".")
    except OSError:
        usable = False
    return os.path.normpath(os.path.join(cwd if usable else os.getcwd(), path))


def resolve_settings(args: argparse.Namespace, config: dict[str, str]) -> Settings:
    words = list(args.query)
    root_arg = args.root
    if root_arg is None and words and is_path_argument(words[0]):
        root_arg = words.pop(0)
    root_text = os.path.expanduser(resolve(root_arg, ENV_ROOT, config, "."))
    root = logical_abspath(root_text)
    depth_text = resolve(args.depth, ENV_DEPTH, config)
    if depth_text and not re.fullmatch(r"[1-9][0-9]*", depth_text):
        raise AppError(f"Invalid {ENV_DEPTH} value: '{depth_text}' (must be a positive integer)")
    self_entry = resolve(args.self_entry, ENV_SELF, config, DEFAULT_SELF)
    if self_entry not in SELF_POSITIONS:
        raise AppError(
            f"Invalid {ENV_SELF} value: '{self_entry}' (use {', '.join(SELF_POSITIONS)})"
        )
    if not Path(root).is_dir():
        raise AppError(f"Not a directory: {root_text}")
    return Settings(
        root=root,
        depth=int(depth_text) if depth_text else None,
        excludes=tuple(effective_excludes(args.exclude, args.include)),
        query=" ".join(words),
        backend=args.backend,
        cycle=resolve_bool(args.cycle, ENV_CYCLE, config, False),
        self_entry=self_entry,
    )


# --------------------------------------------------------------------------
# Candidates
# --------------------------------------------------------------------------


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a gitignore style glob: * and ? stay within one path
    component, ** crosses them, [...] is a character class."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**", i):
            i += 2
            if pattern.startswith("/", i):
                i += 1
                out.append("(?:.*/)?")
            else:
                out.append(".*")
            continue
        close = pattern.find("]", i + 2) if char == "[" else -1
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif close != -1:
            body = pattern[i + 1 : close]
            out.append(f"[{'^' + body[1:] if body[:1] in '!^' else body}]")
            i = close
        else:
            out.append(re.escape(char))
        i += 1
    return re.compile("".join(out), re.DOTALL)


class Excluder:
    """The exclusions as fd applies them. A pattern without a slash matches the
    name of a directory at any depth; one with a slash is anchored at the
    root, and its * does not cross a slash, so '*.git/hooks' matches
    'proj.git/hooks' but not 'a/proj.git/hooks'."""

    def __init__(self, patterns: Iterable[str]) -> None:
        self.by_name = []
        self.by_path = []
        for pattern in patterns:
            if "/" in pattern.strip("/"):
                self.by_path.append(glob_to_regex(pattern.lstrip("/").rstrip("/")))
            else:
                self.by_name.append(glob_to_regex(pattern.strip("/")))

    def __call__(self, rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return any(rx.fullmatch(name) for rx in self.by_name) or any(
            rx.fullmatch(rel) for rx in self.by_path
        )


def walk_dirs(root: str, depth: int | None, patterns: Iterable[str]) -> Iterator[str]:
    """Directories below root as paths relative to it, following symbolic
    links (a link back to an ancestor is not entered) and pruning excluded
    directories together with everything below them."""
    excluded = Excluder(patterns)
    try:
        root_stat = os.stat(root)
    except OSError as exc:
        raise AppError(f"Cannot read {root}: {exc.strerror}") from exc
    stack: list[tuple[str, str, int, frozenset[tuple[int, int]]]] = [
        (root, "", 1, frozenset({(root_stat.st_dev, root_stat.st_ino)}))
    ]
    while stack:
        path, rel, level, ancestors = stack.pop()
        try:
            with os.scandir(path) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError as exc:
            log.debug("Skipping %s: %s", path, exc.strerror)
            continue
        subdirs = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                info = entry.stat()
            except OSError:
                continue
            child = f"{rel}/{entry.name}" if rel else entry.name
            key = (info.st_dev, info.st_ino)
            if excluded(child) or key in ancestors:
                continue
            yield child
            if depth is None or level < depth:
                subdirs.append((entry.path, child, level + 1, ancestors | {key}))
        stack.extend(reversed(subdirs))


class FdStream:
    """The directories fd finds below a root, read while fd is still running so
    that fzf can start at once. close() stops fd if it has not finished."""

    def __init__(self, fd: str, root: str, depth: int | None, patterns: Sequence[str]) -> None:
        argv = [fd, "-L", "--type", "d", "--hidden", "--color=never", "--print0"]
        argv += [f"--exclude={pattern}" for pattern in patterns]
        if depth is not None:
            argv += ["--max-depth", str(depth)]
        argv += [".", "."]
        log.debug("[fd] %s (in %s)", " ".join(argv), root)
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise AppError(f"Cannot run fd: {exc.strerror}") from exc

    def __iter__(self) -> Iterator[str]:
        assert self.proc.stdout is not None
        descriptor = self.proc.stdout.fileno()
        pending = b""
        # os.read returns what is available, so names arrive while fd still runs
        for chunk in iter(lambda: os.read(descriptor, READ_CHUNK), b""):
            pending += chunk
            *names, pending = pending.split(b"\0")
            for raw in names:
                name = os.fsdecode(raw).removeprefix("./").rstrip("/")
                if name:
                    yield name

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        if self.proc.stdout:
            self.proc.stdout.close()
        self.proc.wait()


def feed(stdin: IO[bytes], items: Iterable[str]) -> None:
    """Write NUL separated items to fzf from a thread, so that fzf shows the
    first ones while the rest is still being found."""
    with contextlib.suppress(OSError):  # fzf may exit before reading it all
        for item in items:
            stdin.write(os.fsencode(item) + b"\0")
    with contextlib.suppress(OSError):
        stdin.close()


def run_fzf(root: str, query: str, items: Iterable[str], cycle: bool = False) -> str | None:
    """Run fzf over the items and return the picked one, None when nothing was
    picked. fzf runs in the root, so that its previews see the same paths."""
    fzf = shutil.which("fzf")
    if fzf is None:
        raise AppError("fzf is not installed")
    argv = [fzf, "--read0", "--print0", f"--query={query}"]
    if cycle:
        argv.append("--cycle")
    log.debug("[fzf] %s (in %s)", " ".join(argv), root)
    try:
        proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    except OSError as exc:
        raise AppError(f"Cannot run fzf: {exc.strerror}") from exc
    assert proc.stdin is not None
    assert proc.stdout is not None
    writer = threading.Thread(target=feed, args=(proc.stdin, items), daemon=True)
    writer.start()
    try:
        output = proc.stdout.read()
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
    if code in (FZF_NO_MATCH, FZF_CANCELLED):
        return None
    if code != 0:
        raise AppError(f"fzf failed (exit code {code})")
    picked = os.fsdecode(output.split(b"\0", 1)[0])
    return picked or None


def cmd_select(args: argparse.Namespace) -> int:
    explicit = args.config is not None or bool(os.environ.get(ENV_CONFIG))
    config_path = args.config or Path(os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG)
    config = load_config(config_path.expanduser(), explicit)

    level = resolve(args.log_level, ENV_LOG_LEVEL, config, DEFAULT_LOG_LEVEL)
    if level not in LOG_LEVELS:
        raise AppError(f"Invalid {ENV_LOG_LEVEL} value: '{level}' (use {', '.join(LOG_LEVELS)})")
    if args.verbose and LOG_LEVELS.index(level) < LOG_LEVELS.index("info"):
        level = "info"
    configure_logging(level)

    settings = resolve_settings(args, config)
    root = settings.root
    log.info("Root: %s, depth: %s", root, settings.depth or "unlimited")
    log.info("Excluded: %s", ", ".join(settings.excludes) or "nothing")

    fd = shutil.which("fd") if settings.backend != "python" else None
    if settings.backend == "fd" and fd is None:
        raise AppError("fd is not installed (use --backend auto or python)")
    stream: FdStream | None = None
    candidates: Iterator[str]
    if fd is not None:
        log.info("Candidates from: %s", fd)
        stream = FdStream(fd, root, settings.depth, settings.excludes)
        candidates = iter(stream)
    else:
        log.info("Candidates from: the built-in walk")
        candidates = walk_dirs(root, settings.depth, settings.excludes)

    try:
        first = next(candidates, None)
        if first is None:
            # Nothing to choose from: the root is the only option
            log.warning("No subdirectories to pick from, entering %s", root)
            print(root)
            return 0
        # "." is the root itself; it is pointless when the root is where the
        # shell already is. The first line is the one fzf selects when it
        # opens, so Enter takes "." when it comes first and the first match
        # when it comes last
        items: Iterable[str] = itertools.chain([first], candidates)
        if settings.self_entry != "none" and Path(root).resolve() != Path.cwd().resolve():
            if settings.self_entry == "first":
                items = itertools.chain([SELF_ENTRY], items)
            else:
                items = itertools.chain(items, [SELF_ENTRY])
        picked = run_fzf(root, settings.query, items, settings.cycle)
    finally:
        if stream is not None:
            stream.close()

    if picked is not None:
        print(root if picked == SELF_ENTRY else os.path.normpath(os.path.join(root, picked)))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    # The function is the same for bash and zsh; the argument keeps the door
    # open for shell specific code (completion) without changing the command
    print(INIT_FUNCTION, end="")
    return 0


COMMANDS = {"select": cmd_select, "init": cmd_init}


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
        return COMMANDS[args.command](args)
    except AppError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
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
