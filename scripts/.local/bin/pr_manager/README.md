# pr-manager

A Python CLI (`pr-manager`) that lists, browses and merges pull requests across the repositories of a GitHub organization (`-O/--org` or `PR_MANAGER_ORG`; one of them is needed).

## Install

```sh
# in this directory: the only dependency, in a venv beside the script
python3 -m venv .venv
.venv/bin/pip install 'requests >= 2.32'
# the command; the script finds its .venv through links
ln -s "$PWD/pr_manager.py" ~/.local/bin/pr-manager
```

## Usage

**Requirements**: Python 3.10+, `requests` (looked for in the current environment, then in the `.venv` beside the script, otherwise installed temporarily for each run; set `PR_MANAGER_NO_AUTO_INSTALL=1` to forbid it) and a GitHub token. The token is not necessarily the one `gh` uses, but any token with access to the organization's pull requests works (the merge command also needs write access): `-K/--token-file FILE` (`-` for stdin), `FILE__GITHUB_PAT`, `GITHUB_PAT`, or the same keys in the config file. `-k/--token` exists but exposes the token in the process list.

**Commands**:

| Command | What it does |
|---|---|
| `sync` | Refresh the cache: forget deleted or archived repositories, scan the others (`-s` states, `-N/--new-only` only repositories not scanned yet, which also resumes an interrupted sync; `--incremental` and `--since WHEN` only what changed, see Collecting everything) |
| `list` | Show pull requests: refreshes the ones it shows first (see Updating), and shows the cache with a warning when GitHub cannot be used |
| `merge` | Merge open, approved, mergeable, non-draft pull requests; each is checked again on GitHub right before merging, merged with a merge commit and its branch deleted, unless GitHub would refuse: a branch in a fork, the default branch, or one whose branch protection or ruleset forbids deleting it is kept with a note (read with the same check, no extra request) |
| `manage` | Browse the cached pull requests in fzf and act on them with keys (see Manage) |
| `config` | Show every setting, including those only some commands use, and where it comes from; `--show-config` shows the settings of the command line it is appended to |

**Filters** (`list` and `merge`; `-r`, `-e`, `-l`, `-i` also for `sync`), applied in this order: `-r/--repo`, `-e/--exclude-repo`, `-l/--limit N|N:M|:M`, then `-a/--author` (default: the owner of the token) or `-A/--all-authors`, `-t/--title`, `-T/--exclude-title` and, for `list`, `-S/--status` (`approved|pending|changes|none|not-approved`) and `-m/--mergeable` (`mergeable|conflicting|unknown|not-mergeable`). Patterns are extended regular expressions matched anywhere (`-i/--ignore-case` ignores case; `--no-ignore-case` turns it off again when `PR_MANAGER_IGNORE_CASE=true`). `-s/--state` takes `open`, `closed`, `merged` or `all` (or `o`, `c`, `m`), repeated or comma-separated. `list` sorts with `-o/--sort repo|author|age|status|state|mergeable` and `-R/--reverse`. Columns fixed by a filter (author, state, status, mergeable) are left out of the table and named in a `Filters:` line. The sorted column has an arrow in its header (up for ascending, down for descending), and the URL of each pull request is the last column. On a terminal whose encoding cannot show the arrows and the solid line under the header (not UTF-8), `^`, `v` and `-` are used instead.

**Updating** (`list` and `merge`; `--update MODE`, env `PR_MANAGER_UPDATE`, config key of the same name):

| Mode | Shortcut | What it does |
|---|---|---|
| `offline` | `-x`, `--offline` | Cache only: no API calls, no token needed. |
| `lazy` (default) | none | Refresh the pull requests that would be shown, by number (one query per repository). Without a token, or when GitHub fails, the cache is shown with a warning that it may be stale and that the command can be re-run. A first run with nothing cached collects the author's pull requests. It does not find new pull requests. |
| `quick` | `-u`, `--quick-update` | Rescan the repositories that already have cached pull requests of the author (of anyone with `-A`): updates them and finds new ones there. Narrowed by `-r`, `-e`, `-l`. |
| `full` | `-U`, `--full-update` | Find the author's pull requests in every repository with one GitHub search (split by creation time when a search would return more than GitHub's 1000 results, so it has no size limit), then remove deleted and archived repositories from the cache. With `-A` it is the same as `sync`: all repositories are collected, by search when that needs fewer API calls than scanning them one by one. A bot is searched as `app/NAME`. Once everything was collected (see Collecting everything), it is an incremental update for everyone and all states instead, whatever the filters. |

The shortcuts and `--update` exclude each other (using two is a usage error); a config or environment value is only the default. A search can lag a little behind GitHub, so a pull request opened a moment ago may show up on the next `-U`. A pull request that was merged or closed is dropped from the cache unless the listing asks for its new state (`-s open,merged`). When the update you asked for with `-u` or `-U` fails, `list` still shows the cache but exits 1, and `merge` merges nothing. The owner of the token is remembered in the cache, so `list -x` and the lazy fallback work without GitHub (otherwise pass `-a LOGIN`).

**Collecting everything**: `pr-manager sync -s all -N -w 4` collects the open, closed and merged pull requests of everyone, once. It takes long, so it uses few workers, waits up to 10 times when GitHub limits requests, and saves as it goes: the same command continues an interrupted run. `manage` offers to do this when there is no cache file yet; declining collects only the starting view, as usual (with `-x`, `-I` or without a terminal it only shows the command).

After that, a full update (`-U`, `alt-U` in `manage`, or `sync --incremental`) only asks GitHub for the pull requests that changed since the last such update, in any state, and for all open ones (a conflict does not count as a change). Repositories that are new to the cache are scanned completely. The time it continues from is the start of the last successful update, less an hour because the search index of GitHub lags behind; an interrupted update does not move it. `sync --since WHEN` starts from another moment: a date (`2026-11-28`, `2026.11.28` or `11/28/2026`, from its start in local time) or a period (`1d`, `2w`, `3mo`, `1y`; a month counts as 31 days). When that is later than the saved time, the saved time stays, so that the next update covers the changes in between. Pull requests that were deleted or transferred are not noticed if they were closed or merged; `sync -s all` collects everything again.

**Merging**: the pull requests about to be merged are listed first (numbered, with their titles and URLs). Then each one is checked on GitHub and confirmed with a single key: `y` merges it, `n` or Enter skips it, `a` merges it and the rest without asking again, `q` or Esc leaves it and the rest alone (Ctrl-C interrupts at any time). `-n/--dry-run` only lists them, `-y/--yes` skips the questions, `-d/--delay SECONDS` waits after each merge but the last (default 120; in a terminal a countdown is shown, and Enter ends the wait early), and `-I/--no-input` fails before merging anything instead of prompting (without a terminal, `-y` or `-n` is required).

**Manage**: `pr-manager manage` shows the pull requests in fzf (0.56 or newer) and keeps one fzf session open: the view keys rebuild the list from the cache at once, and the actions run in the terminal, then return to the list with their result in the header. The cursor and the selection stay on the same pull requests across reloads. The options of `list` (`-a`/`-A`, `-s`, `-S`, `-m`, `-o`, `-R`, `-r`, `-e`, `-t`, `-T`, `--update` and its shortcuts) and `--ready` set the starting view; the update mode runs once at the start, as for `list`. Ctrl-C stops that update (what was scanned is kept) and asks: Enter opens the list with the cached data, where the view can be changed, and Ctrl-C again or `q` exits; `-x` skips the update. Ctrl-C during an action or update started from the list returns to the list. The header shows the view (the sort arrow is `▲`/`▼`, or `^`/`v` where the terminal is not UTF-8), the regex filters that are set (the repository ones and the title ones on lines of their own), the last result and the keys.

| Key | Action |
|---|---|
| `enter` | Open the selected pull requests (the current one when none is selected) in the browser |
| `ctrl-o` | Show or hide the info of the pull request under the cursor: state, branches, reviews, review requests, checks, files and the description, read from GitHub once per pull request and session. It follows the cursor. With `--info-mode preview` (the default) it opens in fzf's preview window beside the list; with `fullscreen` (fzf 0.59 or newer, otherwise beside) the window covers the picker, hiding the prompt and the header, with a few rows of the list still shown. `alt-z` switches between the two while the info is shown, and the info key opens it in the mode used last. The label of the window shows the keys that close (the info key, `esc`, `q`), switch, print and, in fullscreen, scroll (`shift-up`/`shift-down`, or the mouse) it |
| `alt-z` | Switch the info between beside the list and fullscreen while it is shown (fzf 0.59 or newer); its hint is only in the label of the info window |
| `alt-p` | Print the info of the pull request under the cursor to standard output and quit, whether the info is shown or not; colored only when standard output is a terminal, so `pr-manager manage > pr.txt` keeps it as plain text |
| `ctrl-y` | Copy the URLs (`pbcopy`, `wl-copy`, `xclip` or `xsel`) |
| `alt-m` | Merge: pull requests that are not ready are skipped with the reason, the rest are listed and merged as by `merge` (questions, `--delay`) |
| `alt-k` | Approve (your own pull requests are skipped; GitHub refuses them), after one question |
| `alt-w` | Convert to draft, or mark a draft ready for review |
| `alt-x` | Close, after one question that can also delete the branches (`y`, `d`, `N`; the branches `merge` keeps are kept here too); asked even with `--no-input` |
| `ctrl-r` | Refresh from GitHub |
| `tab`, `ctrl-t` / `ctrl-a` | Select / select all shown |
| `alt-l` | Refresh every pull request shown (after the fzf query) |
| `alt-M` | Merge every ready pull request shown; off unless `--allow-merge-ready` (`PR_MANAGER_ALLOW_MERGE_READY=true`) |
| `alt-u` / `alt-U` | Quick / full update for the author, states and repository filters of the view (`-r`/`-e` make them faster; title filters do not). Once everything was collected, the full one is incremental and covers everyone and all states |
| `alt-i` | Statistics of the whole cache, whatever the view shows: when it was last updated and fully searched, up to when every change is included (or the command that collects everything), the repositories, the pull requests by state (with how many repositories were scanned for it; `-` when none), and the open ones by what they wait for. Each open one counts once, in the first group that fits: draft, conflicting, changes requested, waiting for review, unknown mergeability, ready (approved) or no review required |
| `alt-c` | Settings for this session only: `delay`, `no-input`, `workers`, `log-level`, `show-behind` and `show-checks`, each with its value and where that comes from. Enter switches `no-input`, `show-behind` and `show-checks`, cycles `log-level` or asks for a number (empty: back to the starting value). Nothing is saved; while any differs from the start, the header shows them on a `Session:` line (for example `Session: delay=10  no-input=on`) |
| `alt-S` | Switch saving the view on exit on or off for this session (see `--save-view`); shown as `save-view=on` or `off` |
| `alt-s` / `alt-r` | Sort by the next column (repo, author, age, status, state, mergeable, and behind and checks while those columns are shown) / reverse |
| `alt-o` / `alt-v` / `alt-g` | Cycle the state (open, merged, closed, all) / review status (any, approved, pending, changes, none) / mergeability (any, mergeable, conflicting, unknown) |
| `alt-y` | Toggle the ready view: open, approved, mergeable, not a draft |
| `alt-a` | Cycle the author: you (the owner of the token), everyone, the last login picked |
| `alt-A` | Pick the author among the cached ones, or type a login |
| `alt-t` | Edit the regex filters (repo, exclude-repo, title, exclude-title) and switch `ignore-case` for them; the header shows `/regex/i` when it is on |
| `esc` | Close the info when it is shown, otherwise quit |
| `q` | Close the info when it is shown, otherwise type a `q` in the search |

With `-I/--no-input` merging and approving do not ask (the key press is the confirmation). Every key can be changed with `PR_MANAGER_KEY_<ACTION>` in the environment or the config file (`OPEN`, `INFO`, `INFO_MODE`, `PRINT`, `COPY`, `MERGE`, `APPROVE`, `DRAFT`, `CLOSE`, `REFRESH`, `SELECT_ALL`, `REFRESH_SHOWN`, `MERGE_READY`, `QUICK`, `FULL`, `STATS`, `SETTINGS`, `SAVE_VIEW`, `SORT`, `REVERSE`, `STATE`, `STATUS`, `MERGEABLE`, `READY`, `AUTHOR`, `PICK_AUTHOR`, `FILTERS`); an empty value turns the action off, two actions on one key are an error, and `config` lists them. For example `PR_MANAGER_KEY_OPEN=ctrl-o` and `PR_MANAGER_KEY_INFO=enter` swap opening and showing the info. `--save-view` (`PR_MANAGER_SAVE_VIEW=true`) starts from the view of the last run and saves it on exit in `${XDG_STATE_HOME:-~/.local/state}/pr-manager/view.json`; options given on the command line still change it. The view is written only on exit, so switching it off with `alt-S` before quitting keeps the view saved earlier.

**Settings** (command line, then environment, then config file `~/.config/pr-manager/pr-manager.conf` or `-c/--config`, then default):

| Setting | Option | Variable and config key | Default |
|---|---|---|---|
| Color | `-C/--color auto\|always\|never` | `PR_MANAGER_COLOR` | `auto` (`NO_COLOR` honored) |
| Update mode | `--update offline\|lazy\|quick\|full`, `-x`, `-u`, `-U` | `PR_MANAGER_UPDATE` | `lazy` |
| Organization | `-O/--org` | `PR_MANAGER_ORG` | none, needed |
| Cache file | `-D/--cache-file` | `PR_MANAGER_CACHE_FILE` | `~/.cache/pr-manager/ORG.json` |
| Workers | `-w/--workers` | `PR_MANAGER_WORKERS` | `20` |
| Delay between merges | `-d/--delay` | `PR_MANAGER_DELAY` | `120` |
| Log level | `-L/--log-level error\|warning\|info\|debug`, `-v/--verbose` (= info) | `PR_MANAGER_LOG_LEVEL` | `warning` |
| No prompts | `-I/--no-input`, `--input` | `PR_MANAGER_NO_INPUT` | `false` |
| Case-insensitive filters | `-i/--ignore-case`, `--no-ignore-case` | `PR_MANAGER_IGNORE_CASE` | `false` |
| Keep the manage view | `--save-view`, `--no-save-view` | `PR_MANAGER_SAVE_VIEW` | `false` |
| BEHIND column (`list`, `manage`) | `--show-behind`, `--no-show-behind` | `PR_MANAGER_SHOW_BEHIND` | `false` |
| CHECKS column (`list`, `manage`) | `--show-checks`, `--no-show-checks` | `PR_MANAGER_SHOW_CHECKS` | `false` |
| Where manage first shows the info (`alt-z` switches it) | `--info-mode preview\|fullscreen` | `PR_MANAGER_INFO_MODE` | `preview` |
| Merge-all key in manage | `--allow-merge-ready`, `--no-allow-merge-ready` | `PR_MANAGER_ALLOW_MERGE_READY` | `false` |
| Manage keys | none | `PR_MANAGER_KEY_<ACTION>` | see Manage |

**Progress**: in a terminal, the slow steps show a live status line on stderr. Every bar names what it counts: `n/total pull requests refreshed` (the cached pull requests being refreshed, for the default lazy update), `n/total repositories scanned` (`-u`, `sync` and the repository scan), and `n/total open pull requests processed (M repositories)` (the search of `-U`, where the total is what GitHub reports and the number of repositories grows as results arrive). A counter shows while repositories are listed. Nothing is drawn when stderr is redirected, and the bar is drawn with block characters (`█` and `░`), or as `[=====>    ]` where the terminal is not UTF-8.

**Repositories**: `sync` and every full update (`-U`, `alt-U` in `manage`) remove repositories that were deleted or archived from the cache, with all their pull requests; the other update modes do not. They print how many repositories the organization has (`Found 487 repositories in example-org: 480 active, 7 archived`), and name the ones that are new since the last check (up to five, otherwise the count). When GitHub lists no repositories at all (for example, the token lost its access), the cached ones are kept. `sync` (and `-U -A`) ends with `Collected N of M active repositories`, so a filtered sync shows how much of the org it covered.

**Rate limits**: when GitHub answers that there are too many requests at once (its secondary rate limit, which is separate from the hourly quota), its message is shown and all workers pause for the time GitHub asks for (60 seconds when it does not say, then 120 and 240), then go on more slowly. After three pauses, when GitHub asks for more than 5 minutes, or when the hourly quota is used up, the scan stops with one message and the command that continues it, such as `pr-manager sync -s all -N -w 4`; what was scanned is saved. The preview of `manage` does not wait. When only some of the repositories were scanned for the states shown, `list` warns and `manage` says so in its header, because pull requests are missing from the list.

**Behind the base**: with `--show-behind` (or `show-behind` in the `alt-c` settings of `manage`), `list` and `manage` show a `BEHIND` column after `MERGEABLE`: `behind` for an open pull request whose branch is behind its base branch, `?` for one cached before this was recorded (any refresh or update fills it in), and nothing otherwise. It comes from GitHub's `viewerCanUpdateBranch`, read with the other fields (no extra requests), which is true when GitHub would offer "Update branch" to the owner of the token; a pull request from a fork that does not allow edits by maintainers therefore shows as not behind. `-o behind` sorts the ones behind first, whether the column is shown or not; the sort key of `manage` includes it only while the column is shown. Like GitHub's own button, it is not always offered for a branch that is behind (for example where a repository rule forbids it), so a missing `behind` is not a proof that the branch is up to date.

**CI checks**: with `--show-checks` (or `show-checks` in the `alt-c` settings), a `CHECKS` column follows `MERGEABLE` (and `BEHIND`): the checks of the latest commit of an open pull request as `passed/failed`, with a third number while some still run (`5/2`, `9/0/3`), passed in green, failed in red and running in yellow, a `0` dim. Failed counts failure, timed out, startup failure, cancelled, action required and error; running counts queued, in progress, pending, waiting and expected; skipped, neutral and stale are not counted, as on GitHub. An empty cell means the commit has no checks, `?` that they are not known yet. The counts come with the queries that read open pull requests (scans and searches of open ones, refreshes by number) at no extra cost; scans that also read closed and merged ones do not ask for them, and they are kept for open pull requests only, so the cache does not grow with history. Since CI finishing does not change a pull request, a refresh (`alt-l`, `ctrl-r`, an update or the lazy refresh) shows new counts. `-o checks` sorts the ones with the most failed checks first, then the most running ones. It does not tell required checks from optional ones. The info window (`ctrl-o`) shows both for one pull request without the columns: a `Behind` line under `Mergeable`, and the counts next to the overall result on its `Checks` line, above the checks listed by name (the first 50, then how many more); it reads them live with the rest of the info, in the same request.

**Cache**: one JSON file per organization (schema 1) with the pull requests of each repository the states that were scanned, which authors were collected by search and the login of the token owner. A rescan replaces the cached pull requests of the scanned states, so a PR that was merged disappears from `open`; it is saved every 25 repositories and on interruption, so a sync can be resumed with `sync -N`.

**Examples**:

```bash
pr-manager sync                              # scan everything for open PRs
pr-manager list                              # your open PRs
pr-manager list -A -S approved -m mergeable  # everyone's mergeable approved PRs
pr-manager list -s open,merged -A -o age
pr-manager list -x                          # cache only, no API calls
pr-manager list -u                          # also find new PRs in repos already known
pr-manager list -U                          # also find new PRs in every repo
pr-manager merge -n -t "dependabot|renovate" # preview
pr-manager merge -y -d 30 -r "my-service" -i
pr-manager manage                            # browse your open PRs in fzf
pr-manager manage -A --ready -I -d 30        # everyone's ready PRs, merge without questions
pr-manager config                            # settings and their sources
```

**Help**: `pr-manager help` and `COMMAND --help` group the options (general, GitHub access, data, repository selection, filters, merging), end with examples and are colored following `--color` (`PR_MANAGER_COLOR`, `NO_COLOR`), on every Python version and also when the environment is ignored (`python -I`).

Exit codes: 0 success, 1 failure (an unusable token, API errors, a repository that could not be scanned), 2 usage error, 130 interrupted. Tests, from this directory: `.venv/bin/python -m unittest discover -s tests -v` (fake GitHub client, no network; a Python without `requests` skips them).

Not tested against the real GitHub API: the merge, approve, close, draft and branch-delete calls were only exercised against a fake client (the read queries, including the preview, were run against GitHub).
