# update-actions

A Python CLI (`update-actions`) that updates GitHub Actions in workflow files to their
latest major versions, and keeps a local cache of those versions that can be fetched and
inspected without touching any repository. It is the Python port of `update_actions.sh`
2.3.0 from the DevOps tools repository; the version output is `update-actions 3.2.0`.

## Install

```sh
# the command; nothing else to install (standard library only)
ln -s "$PWD/update_actions.py" ~/.local/bin/update-actions
```

**Requirements**: Python 3.10+, and `git` to find the repository root of a directory that is
not one itself (see Paths).

## Commands

| Command | What it does |
|---|---|
| `update [PATH...]` | Update the workflow and composite action files of the repositories or single files given as `PATH` (default: `.`). Only the tracked actions those files use are looked up |
| `fetch [ACTION...]` | Fetch the latest version of every tracked action (or of the ones given) and write the cache, ignoring the TTL, then report what changed (`v6 -> v8`). Changes no repository, like `git fetch`; `update` applies the versions |
| `list` | Show the tracked actions with their cached version, fetch time and status (`fresh`, `expired`, `not cached`). Makes no API calls |
| `config` | Show every setting, including those only some commands use, and where it comes from; `--show-config` shows the settings of the command line it is appended to (see Checking the settings) |
| `version`, `help` | Show the version or the help and exit |

## Options

Options go after the command (`update-actions update -n .`).

| Option | Commands | Description | Default |
|---|---|---|---|
| `-n, --dry-run` | update | Show what would change without writing | off |
| `-l, --cache` (`--local` is an alias) / `--no-cache` | update | Use the version cache, or not | `false` |
| `-T, --cache-ttl DURATION` | all | How long a cached version stays valid: `90s`, `30m`, `12h`, `1d` (a bare number is seconds); `0` or `never` means no expiry | `0` |
| `-a, --action OWNER/REPO` | all | Track an extra action; repeatable, also comma-separated. Replaces `UPDATE_ACTIONS_EXTRA` for this run | - |
| `-K, --token-file FILE` | all | Read the GitHub token from `FILE` (`-` = stdin) | - |
| `-t, --token TOKEN` | all | GitHub token. Deprecated: prints a warning, prefer `-K` | - |
| `-c, --config FILE` | all | Config file | see Configuration |
| `-L, --log-level LEVEL` | all | `error`, `warning`, `info` or `debug` on stderr | `warning` |
| `-v, --verbose` | all | Same as `--log-level info` (never lowers a more detailed level) | - |
| `--color WHEN` | all | `auto`, `always` or `never` (`NO_COLOR` is honored) | `auto` |
| `--show-config` | update, fetch, list | Show the settings this command line resolves to and where each one comes from, then exit | - |
| `-h, --help`, `--version` | all | Show the help or the version and exit | - |

GNU conventions: squashed short flags (`-nl`), attached short values (`-T12h`), long values
with `=` (`--cache-ttl=12h`); `-T=12h` is rejected; long options cannot be abbreviated; `--`
ends the options (`update -- -odd-dir`).

## Usage

```sh
# Update the current repository, or several at once
update-actions update
update-actions update -l ../repo1 ../repo2

# From anywhere inside a repository, or a single file
update-actions update -n src/app
update-actions update .github/workflows/ci.yml

# Fetch into the cache only (for example from cron), all actions or some
update-actions fetch
update-actions fetch actions/checkout actions/cache
gh auth token | update-actions fetch -K -

# Inspect the cache
update-actions list -T 12h
```

## Paths

Every argument after `update` that is not an option is a `PATH`; with none, `.` is used. All
of them are checked before any API call or write, and a file reached through several paths
(`.` and `.github/workflows`, a symlink) is processed once. Each `PATH` resolves to files:

1. A file is used as is.
2. A directory with `.github/workflows` or an `action.yml` / `action.yaml` is a repository
   root (the latter covers repositories that are themselves actions).
3. A `.github/workflows` or `.github` directory stands for the directory above `.github`; no
   git is needed.
4. Any other directory stands for the root of the git worktree it is in
   (`git rev-parse --show-toplevel`), so worktrees and submodules resolve to their own root.

A root found in 3 or 4 must have `.github/workflows` or an `action.yml`. Anything else is an
error that names the path, for example `'x' has no .github/workflows or action.yml and is not
in a git repository` or `Repository root '/r' (from 'x') has no .github/workflows or
action.yml`. A directory outside git is never resolved to a parent that happens to have
`.github/workflows`.

Files of a root: `.github/workflows/**/*.yml|yaml`, and `action.yml|yaml` at the root and
under `.github/actions/` (composite actions).

## How versions are updated

- **References**: `uses: owner/repo@vN`, `@vN.N` or `@vN.N.N`, quoted or not, including
  sub-actions such as `actions/cache/save@v4`. Names match case-insensitively. Other refs
  (SHAs, branches, `v4-beta`, `v4.x`, local and docker actions) and untracked actions are
  left alone.
- **Latest version**: every page of `GET /repos/OWNER/REPO/tags` is read (following the `Link`
  header, 100 tags per page), tags matching `vN[.N...]` are kept and the highest major is
  taken numerically, so the result does not depend on how many tags a repository has or the
  order the API lists them in. More than 100 pages is reported as an error. Up to 8 actions
  are fetched at the same time.
- **Rewriting**: a version is only raised to a higher major (`v3.1.2 -> v5`), never lowered
  (a file on `v5` stays on `v5` when the cache still says `v4`), and a reference already on
  the latest major (`v5.0.1`) is kept. Files are rewritten in place byte for byte apart from
  the changed versions: permissions, line endings, a missing final newline and bytes that are
  not UTF-8 are kept.

## Cache

`${XDG_CACHE_HOME:-~/.cache}/update-actions/versions.json` (`UPDATE_ACTIONS_CACHE_FILE`):

```json
{
  "actions/checkout": { "version": "v5", "fetched_at": 1766448000 }
}
```

With `-l` (or `UPDATE_ACTIONS_CACHE=true`) `update` uses a fresh entry without an API call; a
missing or expired one is fetched and written back, and if that fetch fails the stale entry
is used with a warning. `fetch` always fetches and writes, keeping the old entry of an
action it could not fetch. Entries of the 1.x format (a plain `"v4"`) are read as entries
without a fetch time, and entries of actions no longer tracked are kept. The file is written
atomically.

## Fetch report

`fetch` reports every action against the version cached before the run, colored by status
(green `updated`, cyan `new`, dimmed `unchanged`, yellow `lowered` when the latest major went
down, red `failed`, where the cached version is kept):

```
ACTION                     STATUS     VERSION
actions/cache              updated    v4 -> v6
actions/checkout           updated    v6 -> v7
actions/setup-node         unchanged  v7
hashicorp/setup-terraform  new        v4
dorny/test-reporter        failed     v3 (kept)

Fetched 5 action(s): 2 updated, 1 new, 1 unchanged, 1 failed
```

`update` prints the files it changes and each change (`actions/checkout v4 -> v5`), then a
summary. Colors are used only when stdout is a terminal (`--color always|never` overrides
it). On a terminal that can show UTF-8, `->` is an arrow and the summaries start with a check
mark. A progress bar for the API calls is drawn on stderr when it is a terminal, at every
log level.

## Configuration

Every setting resolves as command line > environment variable > config file > default. The
config file is `${XDG_CONFIG_HOME:-~/.config}/update-actions/update-actions.conf`
(`-c/--config` or `UPDATE_ACTIONS_CONFIG` select another one, which must then exist). It
holds `KEY=VALUE` lines and is read as data, never executed: `#` comments, an optional
`export ` prefix, one layer of quotes and a leading `~/` are handled, unknown keys are warned
about and a line without `=` is an error. It is the same file the bash version reads.

| Key (environment variable or config file) | Command line | Default |
|---|---|---|
| `UPDATE_ACTIONS_CACHE` | `-l`, `--no-cache` | `false` |
| `UPDATE_ACTIONS_CACHE_TTL` | `-T` | `0` (no expiry) |
| `UPDATE_ACTIONS_CACHE_FILE` | - | `${XDG_CACHE_HOME:-~/.cache}/update-actions/versions.json` |
| `UPDATE_ACTIONS_EXTRA` | `-a` | - |
| `UPDATE_ACTIONS_LOG_LEVEL` | `-L`, `-v` | `warning` |
| `UPDATE_ACTIONS_COLOR` | `--color` | `auto` |
| `UPDATE_ACTIONS_API_URL` | - | `https://api.github.com` (GitHub Enterprise, tests) |
| `FILE__GITHUB_PAT` | `-K` | - |
| `GITHUB_PAT` | `-t` (deprecated) | - |

Every setting is checked at start, whatever the command uses: an invalid
`UPDATE_ACTIONS_CACHE` fails `list` too.

Example:

```sh
UPDATE_ACTIONS_CACHE=true
UPDATE_ACTIONS_CACHE_TTL=12h
UPDATE_ACTIONS_EXTRA=my-org/my-action, other-org/other-action
FILE__GITHUB_PAT=~/.config/pr-manager/github_token
```

## Checking the settings

`update-actions config` shows every setting with its value and where it comes from:
`command line (-T/--cache-ttl)`, `environment`, `config file (update-actions.conf:11)` with
the line number, or `default`. Append `--show-config` to `update`, `fetch` or `list` to see
only the settings that command uses, as that exact command line resolves them. Nothing is
contacted or changed, and `-c/--config` and every other option are taken into account.

```
update-actions 3.2.0
Config file: /Users/me/.config/update-actions/update-actions.conf (found)

Settings (update)
  UPDATE_ACTIONS_CACHE       true                    command line (-l/--cache)
  UPDATE_ACTIONS_CACHE_TTL   12h                     config file (update-actions.conf:11)
  UPDATE_ACTIONS_CACHE_FILE  /Users/me/.cache/...    config file (update-actions.conf:14)
  UPDATE_ACTIONS_EXTRA       (none)                  default
  UPDATE_ACTIONS_LOG_LEVEL   info                    default, raised to info by -v
  UPDATE_ACTIONS_COLOR       auto                    default
  UPDATE_ACTIONS_API_URL     https://api.github.com  default

Runtime
  python   3.15.3 (/usr/local/bin/python3)
  git      /opt/homebrew/bin/git
  token    config file (update-actions.conf:27, FILE__GITHUB_PAT): /Users/me/.config/pr-manager/github_token (readable)
  cache    /Users/me/.cache/update-actions/versions.json (found, 21 entries)
  actions  21 tracked (21 built-in, 0 extra)

Paths
  src/app  /Users/me/repo (3 files)
  /tmp     error: '/tmp' has no .github/workflows or action.yml and is not in a git repository
```

- An invalid value does not stop the report: it is shown with the reason, in red, where the
  command itself would fail.
- The token is never shown, only where it comes from and, for a token file, whether it can
  be read. `token` is shown for `update` and `fetch`, `git` and `Paths` (what each `PATH`
  resolves to, see Paths) for `update`.
- Settings that are only used by commands (`-l/--cache` belongs to `update`) can be checked
  on that command with `--show-config`.

## GitHub token

Precedence: `-K/--token-file` or `-t/--token` > `FILE__GITHUB_PAT` > `GITHUB_PAT`
(environment, then config file) > `FILE__GITHUB_TOKEN` > `GITHUB_TOKEN` (environment only, a
fallback). Without a token the API is used anonymously, limited to 60 requests per hour
(5,000 with a token); private actions need a token that can read them. The token is sent
only in the `Authorization` header and never logged (`-v` names its source). `-t/--token`
still works but warns: a token on the command line is visible in the process list and the
shell history.

## Exit codes

`0` success; `1` an error, or an action that could not be fetched (the others are still
updated; with the cache on, a stale entry used instead does not count); `2` invalid usage;
`130` interrupted.

## Differences from update_actions.sh 2.3.0

- Paths: a directory is no longer resolved by walking up to any parent with
  `.github/workflows`, and the 1.x fallback that used the YAML files directly in a plain
  directory is gone; see Paths. A root with only an `action.yml` is valid.
- Usage errors exit with `2` (argparse), other errors with `1`; option values that start with
  `-` must be attached (`-K-file` or `--token-file=-file`; a lone `-` still means stdin).
- No `curl` or `jq`: requests use `urllib`, up to 8 at the same time.
- `UPDATE_ACTIONS_API_URL` selects another API (GitHub Enterprise).

## Tests

```sh
python3 -I -m unittest discover -s tests -v
```

A local HTTP server stands in for the GitHub API and `HOME` points into a temporary
directory; git repositories and worktrees are created there. Nothing talks to GitHub.
Linting: `ruff format`, `ruff check` and `mypy --strict` (settings in `pyproject.toml`).
