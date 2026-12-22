"""
Tests for pr_manager.py: argument handling, settings, filters, the cache and
the commands, against a fake GitHub client (no network).

Run from the directory of the script, with a Python that has `requests`:

    .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "pr_manager.py"

# Without it the script would start itself again in its .venv, and the test run too
if importlib.util.find_spec("requests") is None:
    raise unittest.SkipTest(
        f"needs requests; run the tests with {ROOT}/.venv/bin/python"
    )


def load_module() -> Any:
    """Import the script by path (its file name is not a valid module name)."""
    spec = importlib.util.spec_from_file_location("pr_manager", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["pr_manager"] = module
    spec.loader.exec_module(module)
    return module


pm = load_module()
REAL_UNICODE_OK = pm.unicode_ok


def node(number: int, title: str = "Fix", **fields: Any) -> dict[str, Any]:
    """A GraphQL pull request node."""
    base: dict[str, Any] = {
        "number": number,
        "title": title,
        "url": f"https://github.com/org/r/pull/{number}",
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "createdAt": "2020-01-01T00:00:00Z",
        "author": {"login": "me"},
    }
    base.update(fields)
    return base


def rollup(**counts: int) -> dict[str, Any]:
    """The commits field of a node with check run counts by state (a name
    ending in _STATUS is a commit status state)."""
    runs = [
        {"state": state, "count": n}
        for state, n in counts.items()
        if not state.endswith("_STATUS")
    ]
    statuses = [
        {"state": state.removesuffix("_STATUS"), "count": n}
        for state, n in counts.items()
        if state.endswith("_STATUS")
    ]
    contexts = {"checkRunCountsByState": runs, "statusContextCountsByState": statuses}
    return {"nodes": [{"commit": {"statusCheckRollup": {"contexts": contexts}}}]}


class FakeClient:
    """Stands in for pm.Client: serves repositories and pull requests from
    memory and records what it was asked to do."""

    def __init__(self) -> None:
        self.repos: dict[str, list[dict[str, Any]]] = {}
        self.asked_without_checks = 0
        self.archived: set[str] = set()
        self.fail: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.merge_error = ""
        self.down = ""
        self.search_error = ""
        self.bots = {"dependabot"}
        self.limit_after: int | None = None  # repositories served before a limit
        self.stopped = ""

    def stop(self, reason: str) -> None:
        self.stopped = reason

    def login(self) -> str:
        self.check_up()
        return "me"

    def check_up(self) -> None:
        if self.down:
            raise pm.AppError(self.down)

    def rest(self, method: str, path: str, **kwargs: Any) -> Any:
        self.check_up()
        self.calls.append((method, path))
        if method == "GET" and path.endswith("/repos"):
            if kwargs["params"]["page"] > 1:
                return []
            return [{"name": n, "archived": n in self.archived} for n in self.repos]
        if method == "PUT" and self.merge_error:
            raise pm.AppError(self.merge_error)
        return {}

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        result = self.answer(query, variables)
        if "statusCheckRollup" not in query:
            # Like GitHub: the checks only when the query asks for them
            self.asked_without_checks += 1
            text = json.dumps(result)
            result = json.loads(text)
            for connection in self.connections(result):
                for item in connection:
                    if isinstance(item, dict):
                        item.pop("commits", None)
        return result

    @staticmethod
    def connections(result: dict[str, Any]) -> list[list[Any]]:
        """The lists of pull request nodes in an answer, and single nodes."""
        found: list[list[Any]] = []
        repository = result.get("repository") or {}
        for value in repository.values():
            if isinstance(value, dict) and "nodes" in value:
                found.append(value["nodes"])
            elif isinstance(value, dict):
                found.append([value])
        search = result.get("search") or {}
        if "nodes" in search:
            found.append(search["nodes"])
        return found

    def answer(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.check_up()
        if query.startswith("mutation"):
            name = re.search(r"\{ (\w+)\(", query)
            self.calls.append(("MUTATION", name[1] if name else query))
            return {}
        if "search(" in query:
            if self.search_error:
                raise pm.AppError(self.search_error)
            return self.search(variables)
        name = variables["name"]
        if name in self.fail:
            raise pm.AppError(f"boom {name}")
        if self.limit_after is not None:
            if self.limit_after <= 0:
                raise pm.RateLimitError("Slow down.")
            self.limit_after -= 1
        nodes = self.repos[name]
        if "pullRequest(number" in query and "$number" in query:
            self.calls.append(("GRAPHQL", name))
            found = [n for n in nodes if n["number"] == variables["number"]]
            pr = {
                "headRefName": "topic",
                "headRepository": {
                    "nameWithOwner": f"example-org/{name}",
                    "defaultBranchRef": {"name": "main"},
                },
                "headRef": {"refUpdateRule": None, "rules": {"nodes": []}},
                **(found[0] if found else {}),
            }
            return {"repository": {"pullRequest": pr if found else None}}
        aliases = re.findall(r"pr(\d+): pullRequest", query)
        if aliases:
            self.calls.append(("NUMBERS", name))
            by_number = {n["number"]: n for n in nodes}
            return {"repository": {f"pr{a}": by_number.get(int(a)) for a in aliases}}
        self.calls.append(("GRAPHQL", name))
        wanted = set(variables["states"])
        chosen = [n for n in nodes if n["state"] in wanted]
        return {
            "repository": {
                "pullRequests": {"nodes": chosen, "pageInfo": {"hasNextPage": False}}
            }
        }

    def search(self, variables: dict[str, Any]) -> dict[str, Any]:
        """Answer a search of pull requests: is:open|merged|closed, author:X
        and created:A..B, at most pm.SEARCH_LIMIT results per query."""
        query = variables["q"]
        self.calls.append(("SEARCH", query))
        state = (
            "OPEN"
            if "is:open" in query
            else "MERGED"
            if "is:merged" in query
            else "CLOSED"
            if "is:closed" in query
            else ""
        )
        since = re.search(r"updated:>=(\S+)", query)
        author = re.search(r"author:(\S+)", query)
        window = re.search(r"created:(\S+)\.\.(\S+)", query)
        found = []
        for name, nodes in self.repos.items():
            if name in self.archived and "archived:false" in query:
                continue
            for node in nodes:
                login = node["author"]["login"]
                if state and node["state"] != state:
                    continue
                if since and node.get("updatedAt", node["createdAt"]) < since[1]:
                    continue
                # a bot is searched for as app/NAME, a person as NAME
                wanted = f"app/{login}" if login in self.bots else login
                if author and author[1] != wanted:
                    continue
                if window and not window[1] <= node["createdAt"] <= window[2]:
                    continue
                found.append(dict(node, repository={"name": name}))
        start = int(variables["cursor"] or 0)
        page = found[start : start + variables["first"]]
        end = start + len(page)
        more = end < min(len(found), pm.SEARCH_LIMIT)
        return {
            "search": {
                "issueCount": len(found),
                "pageInfo": {"hasNextPage": more, "endCursor": str(end)},
                "nodes": page,
            }
        }


def run_main(*argv: str) -> tuple[int, str, str]:
    """Call main() and return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = pm.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class IsolatedTestCase(unittest.TestCase):
    """A scratch directory as cwd and HOME, a clean environment and a fake
    GitHub client."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pr_manager_test_")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("PR_MANAGER_")
            and key not in ("NO_COLOR", "GITHUB_PAT")
        }
        env.update(
            HOME=str(self.tmp / "home"),
            XDG_CONFIG_HOME=str(self.tmp / "config"),
            XDG_CACHE_HOME=str(self.tmp / "cache"),
            GITHUB_PAT="token-for-tests",
            PR_MANAGER_ORG="example-org",
        )
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.old_cwd = Path.cwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, self.old_cwd)
        pm.COLOR.stdout = pm.COLOR.stderr = False
        # the tests capture output, so pin the terminal's encoding
        for target in (mock.patch.object(pm, "unicode_ok", return_value=True),):
            target.start()
            self.addCleanup(target.stop)
        self.client = FakeClient()
        maker = mock.patch.object(pm, "make_client", return_value=self.client)
        maker.start()
        self.addCleanup(maker.stop)
        self.cache_file = self.tmp / "cache" / "pr-manager" / "example-org.json"

    def cache(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.cache_file.read_text(encoding="utf-8"))
        return data


class CommandLineTests(IsolatedTestCase):
    def test_pyproject_lists_the_same_dependencies(self) -> None:
        # No tomllib before Python 3.11; the list is on one line
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        found = re.search(r"^dependencies = (\[.*\])$", text, re.MULTILINE)
        assert found is not None
        self.assertEqual(tuple(json.loads(found[1])), pm.REQUIRED_PACKAGES)

    def test_an_organization_is_needed(self) -> None:
        del os.environ["PR_MANAGER_ORG"]
        code, _, err = run_main("list")
        self.assertEqual(code, 2)
        self.assertIn("use -O/--org or set PR_MANAGER_ORG", err)
        code, out, _ = run_main("config")
        self.assertEqual(code, 0)
        self.assertIn("none without an organization", out)
        # given as an option, it is part of the suggested commands
        self.assertIn("-w 4 -O acme", run_main("manage", "-O", "acme", "-x")[1])

    def test_version_command_ignores_the_rest(self) -> None:
        code, out, _ = run_main("version", "--bogus")
        self.assertEqual((code, out), (0, f"pr-manager {pm.__version__}\n"))

    def test_version_option_on_a_command(self) -> None:
        code, out, _ = run_main("list", "--version")
        self.assertEqual((code, out), (0, f"pr-manager {pm.__version__}\n"))

    def test_help_command(self) -> None:
        code, out, _ = run_main("help")
        self.assertEqual(code, 0)
        self.assertIn("sync", out)
        self.assertIn("merge", out)

    def test_short_equals_is_rejected(self) -> None:
        code, _, err = run_main("list", "-r=api")
        self.assertEqual(code, 2)
        self.assertIn("'-r=...' is not supported", err)

    def test_abbreviations_are_rejected(self) -> None:
        code, _, err = run_main("list", "--exclude-r", "x")
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments", err)

    def test_command_is_required(self) -> None:
        self.assertEqual(run_main()[0], 2)

    def test_conflicting_authors(self) -> None:
        self.assertEqual(run_main("list", "-a", "x", "-A")[0], 2)

    def test_help_follows_color(self) -> None:
        for command in ("help", "list --help", "merge -h"):
            _, out, _ = run_main(*command.split(), "-C", "always")
            self.assertIn("\033[", out, command)
            _, out, _ = run_main(*command.split(), "-C", "never")
            self.assertNotIn("\033[", out, command)
        os.environ["NO_COLOR"] = "1"
        _, out, _ = run_main("help")
        self.assertNotIn("\033[", out)

    def test_help_has_groups_and_examples(self) -> None:
        _, out, _ = run_main("merge", "--help", "-C", "never")
        for text in (
            "Merging:",
            "Pull request filters:",
            "GitHub access:",
            "Examples:",
        ):
            self.assertIn(text, out)
        self.assertIn("merge -n", out)

    def test_colorize_help(self) -> None:
        text = (
            "usage: tool list [-h] [-r REGEX]\n\nGitHub access:\n"
            "  -r, --repo REGEX      Only repos (see -e)\n"
            "    sync      Refresh\n\nExamples:\n  tool list -A   # mine\n"
        )
        out = pm.colorize_help(text)
        self.assertEqual(pm.re.sub(r"\033\[[0-9;]*m", "", out), text)
        self.assertIn(f"{pm.COLOR_YELLOW_BOLD}GitHub access:", out)
        self.assertIn(f"{pm.COLOR_GREEN_BOLD}--repo{pm.COLOR_RESET}", out)
        self.assertIn(f"{pm.COLOR_BLUE}REGEX{pm.COLOR_RESET}", out)
        self.assertIn(f"{pm.COLOR_GREEN_BOLD}sync{pm.COLOR_RESET}", out)
        self.assertIn(f"{pm.COLOR_DIM}   # mine", out)

    def test_stream_colored(self) -> None:
        self.assertTrue(pm.stream_colored(io.StringIO(), "always"))
        self.assertFalse(pm.stream_colored(io.StringIO(), "never"))
        self.assertFalse(pm.stream_colored(io.StringIO(), "auto"))  # not a terminal


class ParsingTests(IsolatedTestCase):
    def test_states(self) -> None:
        self.assertEqual(pm.parse_states(None), ["open"])
        self.assertEqual(pm.parse_states(["o,c"]), ["open", "closed"])
        self.assertEqual(pm.parse_states(["merged", "m", "open"]), ["merged", "open"])
        self.assertEqual(pm.parse_states(["open", "all"]), ["open", "closed", "merged"])
        with self.assertRaises(pm.AppError):
            pm.parse_states(["bogus"])

    def test_limit(self) -> None:
        self.assertEqual(pm.parse_limit(None), (0, None))
        self.assertEqual(pm.parse_limit("5"), (0, 5))
        self.assertEqual(pm.parse_limit("2:5"), (2, 5))
        self.assertEqual(pm.parse_limit(":3"), (0, 3))
        for bad in ("x", "5:2", "-1"):
            with self.assertRaises(pm.AppError):
                pm.parse_limit(bad)

    def test_age(self) -> None:
        self.assertEqual(pm.format_age(""), "?")
        self.assertTrue(pm.format_age("2020-01-01T00:00:00Z").endswith("mo"))


class ConfigTests(IsolatedTestCase):
    def write_config(self, text: str) -> Path:
        path = self.tmp / "config" / "pr-manager" / "pr-manager.conf"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_precedence(self) -> None:
        self.write_config("PR_MANAGER_WORKERS=3\nPR_MANAGER_DELAY=7\n")
        os.environ["PR_MANAGER_WORKERS"] = "4"
        code, out, _ = run_main("config", "-w", "5")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"PR_MANAGER_WORKERS\s+5\s+command line")
        code, out, _ = run_main("config")
        self.assertRegex(out, r"PR_MANAGER_WORKERS\s+4\s+environment")
        del os.environ["PR_MANAGER_WORKERS"]
        code, out, _ = run_main("config")
        self.assertRegex(
            out, r"PR_MANAGER_WORKERS\s+3\s+config file \(pr-manager.conf:1\)"
        )

    def test_config_shows_the_settings_of_every_command(self) -> None:
        self.write_config("PR_MANAGER_DELAY=7\n")
        code, out, _ = run_main("config")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"PR_MANAGER_DELAY\s+7\s+config file")
        self.assertRegex(out, r"PR_MANAGER_UPDATE\s+lazy\s+default")
        self.assertRegex(out, r"PR_MANAGER_NO_INPUT\s+false\s+default")
        # a command line shows only the settings of its command
        _, out, _ = run_main("sync", "--show-config")
        self.assertNotIn("PR_MANAGER_DELAY", out)

    def test_token_is_never_shown(self) -> None:
        code, out, _ = run_main("config")
        self.assertEqual(code, 0)
        self.assertIn("environment (GITHUB_PAT)", out)
        self.assertNotIn("token-for-tests", out)

    def test_show_config_on_a_command_line(self) -> None:
        code, out, _ = run_main("merge", "-d", "9", "--show-config")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"PR_MANAGER_DELAY\s+9\s+command line")
        self.assertEqual(self.client.calls, [])

    def test_unknown_key_warns_and_bad_value_fails(self) -> None:
        self.write_config("BOGUS=1\nPR_MANAGER_WORKERS=many\n")
        code, _, err = run_main("list")
        self.assertEqual(code, 1)
        self.assertIn("unknown key BOGUS", err)
        self.assertIn("not a number", err)

    def test_explicit_config_must_exist(self) -> None:
        code, _, err = run_main("list", "-c", str(self.tmp / "missing"))
        self.assertEqual(code, 1)
        self.assertIn("Config file not found", err)

    def test_token_sources(self) -> None:
        self.assertEqual(pm.get_github_token(), "token-for-tests")
        token_file = self.tmp / "token"
        token_file.write_text("from-file\n", encoding="utf-8")
        self.assertEqual(pm.get_github_token(None, str(token_file)), "from-file")
        os.environ["FILE__GITHUB_PAT"] = str(token_file)
        self.assertEqual(pm.get_github_token(), "from-file")
        del os.environ["FILE__GITHUB_PAT"], os.environ["GITHUB_PAT"]
        self.assertEqual(pm.get_github_token(config={"GITHUB_PAT": "cfg"}), "cfg")
        with self.assertRaises(pm.AppError):
            pm.get_github_token()


class FilterTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        pr = pm.normalize_pr
        self.data = pm.empty_cache("o")
        self.data["repos"] = {
            "api": {"states": ["open"], "prs": [
                pr(node(1, "OT-1 add thing")),
                pr(node(2, "WIP draft", reviewDecision="REVIEW_REQUIRED",
                       author={"login": "bob"})),
            ]},
            "legacy": {"states": ["open"], "prs": [
                pr(node(3, "Bump", mergeable="CONFLICTING", reviewDecision=None)),
                pr(node(4, "Done", state="MERGED")),
            ]},
        }  # fmt: skip

    def select(self, **overrides: Any) -> list[tuple[str, int]]:
        args = argparse.Namespace(
            repo=None, exclude_repo=None, limit=None, ignore_case=False, title=None,
            exclude_title=None, status=None, mergeable=None,
        )  # fmt: skip
        states = overrides.pop("states", ["open"])
        author = overrides.pop("author", None)
        vars(args).update(overrides)
        rows = pm.select_pull_requests(self.data, args, states, author)
        return [(r.repo, r.pr["number"]) for r in rows]

    def test_state_and_author(self) -> None:
        self.assertEqual(self.select(), [("api", 1), ("api", 2), ("legacy", 3)])
        self.assertEqual(self.select(author="ME"), [("api", 1), ("legacy", 3)])
        self.assertEqual(self.select(states=["merged"]), [("legacy", 4)])

    def test_repo_and_title(self) -> None:
        self.assertEqual(self.select(repo="^api$"), [("api", 1), ("api", 2)])
        self.assertEqual(self.select(exclude_repo="api"), [("legacy", 3)])
        self.assertEqual(self.select(title="^OT-"), [("api", 1)])
        self.assertEqual(
            self.select(exclude_title="wip", ignore_case=True),
            [("api", 1), ("legacy", 3)],
        )
        self.assertEqual(self.select(limit="1"), [("api", 1), ("api", 2)])

    def test_status_and_mergeable(self) -> None:
        self.assertEqual(self.select(status="approved"), [("api", 1)])
        self.assertEqual(self.select(status="pending"), [("api", 2)])
        self.assertEqual(self.select(status="none"), [("legacy", 3)])
        self.assertEqual(
            self.select(status="not-approved"), [("api", 2), ("legacy", 3)]
        )
        self.assertEqual(self.select(mergeable="conflicting"), [("legacy", 3)])
        self.assertEqual(self.select(mergeable="not-mergeable"), [("legacy", 3)])

    def test_invalid_pattern(self) -> None:
        with self.assertRaises(pm.AppError):
            self.select(repo="(")


class SyncTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [node(1), node(2, state="MERGED")],
            "web": [node(3, author={"login": "bob"})],
            "old": [node(4)],
        }
        self.client.archived = {"old"}

    def test_sync_scans_and_prunes_archived(self) -> None:
        code, out, err = run_main("sync", "-C", "never")
        self.assertEqual(code, 0, err)
        cache = self.cache()
        self.assertEqual(sorted(cache["repos"]), ["api", "web"])
        self.assertEqual([p["number"] for p in cache["repos"]["api"]["prs"]], [1])
        self.assertIn("2 pull requests cached", out)

    def test_sync_reports_the_repositories_of_the_org(self) -> None:
        _, out, _ = run_main("sync")
        self.assertIn("Found 3 repositories in example-org: 2 active, 1 archived", out)
        self.assertNotIn("new since", out)  # nothing to compare with the first time
        self.assertIn("Collected 2 of 2 active repositories", out)

    def test_sync_names_the_new_repositories(self) -> None:
        run_main("sync")
        self.client.repos["fresh"] = [node(9, "Brand new")]
        _, out, _ = run_main("sync")
        self.assertIn(
            "Found 4 repositories in example-org: 3 active, 1 archived, "
            "1 new since the last check (fresh)",
            out,
        )
        self.assertIn("Collected 3 of 3 active repositories", out)
        for n in range(6):
            self.client.repos[f"more{n}"] = [node(30 + n)]
        _, out, _ = run_main("sync")
        self.assertIn("6 new since the last check", out)
        self.assertNotIn("(more0", out)  # too many to name

    def test_filters_show_how_many_of_all_repositories_were_scanned(self) -> None:
        _, out, _ = run_main("sync", "-r", "^api$")
        self.assertIn("Scanning 1 of 2 repositories", out)
        self.assertIn("Collected 1 of 2 active repositories", out)

    def test_sync_states_keep_other_states(self) -> None:
        run_main("sync")
        run_main("sync", "-s", "merged", "-r", "^api$")
        prs = self.cache()["repos"]["api"]
        self.assertEqual(sorted(p["number"] for p in prs["prs"]), [1, 2])
        self.assertEqual(prs["states"], ["merged", "open"])

    def test_pr_leaving_the_state_disappears(self) -> None:
        run_main("sync")
        self.client.repos["api"] = []
        run_main("sync")
        self.assertEqual(self.cache()["repos"]["api"]["prs"], [])

    def test_new_only_skips_scanned(self) -> None:
        run_main("sync", "-r", "^api$")
        self.client.calls.clear()
        run_main("sync", "-N")
        scanned = [name for kind, name in self.client.calls if kind == "GRAPHQL"]
        self.assertEqual(scanned, ["web"])

    def test_failed_repository_exits_1_and_keeps_the_rest(self) -> None:
        self.client.fail = {"web"}
        code, _, err = run_main("sync", "-r", ".")
        self.assertEqual(code, 1)
        self.assertIn("web: boom web", err)
        self.assertEqual(list(self.cache()["repos"]), ["api"])

    def test_cache_file_option_and_dir_creation(self) -> None:
        target = self.tmp / "deep" / "dir" / "c.json"
        code, _, err = run_main("sync", "-D", str(target))
        self.assertEqual(code, 0, err)
        self.assertTrue(target.is_file())

    def test_cache_of_another_org_is_refused(self) -> None:
        run_main("sync")
        code, _, err = run_main("sync", "-O", "Other", "-D", str(self.cache_file))
        self.assertEqual(code, 1)
        self.assertIn("is for example-org, not Other", err)

    def test_missing_token(self) -> None:
        del os.environ["GITHUB_PAT"]
        code, _, err = run_main("sync")
        self.assertEqual(code, 1)
        self.assertIn("GitHub token not found", err)


class ListTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [node(1, "First"), node(2, "Second", author={"login": "bob"})],
            "web": [
                node(
                    3,
                    "Third",
                    reviewDecision="REVIEW_REQUIRED",
                    mergeable="CONFLICTING",
                )
            ],
        }

    def test_first_list_fills_the_cache(self) -> None:
        code, out, err = run_main("list", "-C", "never")
        self.assertEqual(code, 0, err)
        self.assertIn("Nothing cached for me yet; collecting", out)
        self.assertIn("Filters: author=me, state=open", out)
        self.assertIn("First", out)
        self.assertNotIn("Second", out)  # bob's
        self.assertIn("2 pull request(s) in 2 repositories", out)
        # fixed columns are hidden, the others shown
        header = next(line for line in out.splitlines() if line.startswith("REPO"))
        self.assertNotIn("AUTHOR", header)
        self.assertIn("STATUS", header)

    def test_second_list_does_not_call_github(self) -> None:
        run_main("sync")
        self.client.calls.clear()
        code, out, _ = run_main("list", "-A", "-x")
        self.assertEqual(code, 0)
        self.assertEqual(self.client.calls, [])
        self.assertIn("Second", out)
        self.assertIn("AUTHOR", out)

    def test_update_rescans_scope_only(self) -> None:
        run_main("list")
        self.client.calls.clear()
        run_main("list", "-u", "-r", "^web$")
        self.assertEqual(
            [c for c in self.client.calls if c[0] == "GRAPHQL"], [("GRAPHQL", "web")]
        )

    def test_filters_hide_columns(self) -> None:
        code, out, _ = run_main(
            "list", "-S", "pending", "-m", "conflicting", "-C", "never"
        )
        self.assertEqual(code, 0)
        self.assertIn("status=pending, mergeable=conflicting", out)
        header = next(line for line in out.splitlines() if line.startswith("REPO"))
        self.assertNotIn("STATUS", header)
        self.assertNotIn("MERGEABLE", header)
        self.assertIn("Third", out)

    def table_header(self, out: str) -> str:
        return next(line for line in out.splitlines() if line.startswith("REPO"))

    def test_behind_is_kept_for_open_pull_requests(self) -> None:
        self.client.repos["web"].append(node(4, "Old base", viewerCanUpdateBranch=True))
        self.client.repos["web"].append(
            node(5, "Merged", state="MERGED", viewerCanUpdateBranch=True)
        )
        run_main("sync", "-s", "open,merged")
        prs = {pr["number"]: pr for pr in self.cache()["repos"]["web"]["prs"]}
        self.assertEqual((prs[3]["behind"], prs[4]["behind"]), (False, True))
        self.assertNotIn("behind", prs[5])  # only open ones

    def test_behind_column_is_hidden_unless_asked_for(self) -> None:
        self.client.repos["web"].append(node(4, "Old base", viewerCanUpdateBranch=True))
        run_main("list")
        _, out, _ = run_main("list", "-x", "-C", "never")
        self.assertNotIn("BEHIND", self.table_header(out))
        for how in ("flag", "env", "config"):
            argv = ["list", "-x", "-C", "never"]
            if how == "flag":
                argv.append("--show-behind")
            elif how == "env":
                os.environ["PR_MANAGER_SHOW_BEHIND"] = "true"
            else:
                del os.environ["PR_MANAGER_SHOW_BEHIND"]
                config = self.tmp / "behind.conf"
                config.write_text("PR_MANAGER_SHOW_BEHIND=true\n", encoding="utf-8")
                argv[1:1] = ["-c", str(config)]
            _, out, err = run_main(*argv)
            header = self.table_header(out)
            # right after MERGEABLE
            self.assertRegex(header, r"MERGEABLE +BEHIND +AGE", f"{how}: {err}")
            row = next(line for line in out.splitlines() if "Old base" in line)
            self.assertRegex(row, r"mergeable +behind +\S+ +Old base")
            row = next(line for line in out.splitlines() if "First" in line)
            self.assertNotIn("behind", row)
        _, out, _ = run_main("list", "-x", "--no-show-behind", "-C", "never")
        self.assertNotIn("BEHIND", self.table_header(out))

    def test_behind_is_unknown_for_entries_cached_before(self) -> None:
        run_main("list")
        cache = self.cache()
        for pr in cache["repos"]["api"]["prs"]:
            pr.pop("behind", None)
        self.cache_file.write_text(json.dumps(cache), encoding="utf-8")
        _, out, _ = run_main("list", "-x", "--show-behind", "-C", "never")
        row = next(line for line in out.splitlines() if "First" in line)
        self.assertRegex(row, r"mergeable +\? +\S+ +First")

    def test_sort_by_behind_puts_them_first(self) -> None:
        self.client.repos["web"].append(node(4, "Old base", viewerCanUpdateBranch=True))
        run_main("list")
        _, out, _ = run_main("list", "-x", "-o", "behind", "-C", "never")
        self.assertLess(out.index("Old base"), out.index("First"))

    def test_checks_are_counted_for_open_pull_requests(self) -> None:
        self.client.repos["web"] += [
            node(4, "Red", commits=rollup(SUCCESS=5, FAILURE=2, SKIPPED=4)),
            node(5, "Busy", commits=rollup(SUCCESS=1, IN_PROGRESS=2, PENDING_STATUS=1)),
            node(
                6, "None", commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}
            ),
            node(7, "Cut", commits=rollup(CANCELLED=1, TIMED_OUT=1, ERROR_STATUS=1)),
            node(8, "Done", state="MERGED", commits=rollup(SUCCESS=3)),
        ]
        run_main("sync", "-s", "open")
        prs = {pr["number"]: pr for pr in self.cache()["repos"]["web"]["prs"]}
        self.assertEqual(prs[4]["checks"], [5, 2, 0])  # skipped not counted
        self.assertEqual(prs[5]["checks"], [1, 0, 3])  # with a pending status
        self.assertEqual(prs[6]["checks"], [])
        self.assertEqual(prs[7]["checks"], [0, 3, 0])  # cancelled counts as failed
        # a scan that also reads closed and merged ones asks for no checks
        self.client.asked_without_checks = 0
        run_main("sync", "-s", "open,merged")
        self.assertGreater(self.client.asked_without_checks, 0)
        prs = {pr["number"]: pr for pr in self.cache()["repos"]["web"]["prs"]}
        self.assertNotIn("checks", prs[4])
        self.assertNotIn("checks", prs[8])
        # a refresh by number reads them again, for open ones only
        run_main("list", "-r", "web", "-s", "open,merged")
        prs = {pr["number"]: pr for pr in self.cache()["repos"]["web"]["prs"]}
        self.assertEqual(prs[4]["checks"], [5, 2, 0])
        self.assertNotIn("checks", prs[8])

    def test_checks_column(self) -> None:
        self.client.repos["web"] += [
            node(4, "Red", commits=rollup(SUCCESS=5, FAILURE=2)),
            node(5, "Busy", commits=rollup(SUCCESS=1, QUEUED=3)),
            node(
                6, "None", commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}
            ),
        ]
        run_main("sync", "-s", "open")
        _, out, _ = run_main("list", "-x", "-A", "-C", "never")
        self.assertNotIn("CHECKS", self.table_header(out))
        _, out, _ = run_main("list", "-x", "-A", "-C", "never", "--show-checks")
        self.assertRegex(self.table_header(out), r"MERGEABLE +CHECKS +AGE")
        rows = {
            line.split()[1]: line for line in out.splitlines() if line.startswith("web")
        }
        self.assertRegex(rows["4"], r"mergeable +5/2 +\S+ +Red")
        self.assertRegex(rows["5"], r"mergeable +1/0/3 +\S+ +Busy")
        self.assertRegex(rows["6"], r"mergeable +\S+ +None")  # empty cell
        # after BEHIND when both are shown
        _, out, _ = run_main(
            "list", "-x", "-A", "-C", "never", "--show-checks", "--show-behind"
        )
        self.assertRegex(self.table_header(out), r"MERGEABLE +BEHIND +CHECKS +AGE")
        # the most failed first, then the most running
        _, out, _ = run_main("list", "-x", "-A", "-C", "never", "-o", "checks")
        self.assertLess(out.index("Red"), out.index("Busy"))
        self.assertLess(out.index("Busy"), out.index("None"))

    def test_checks_colors(self) -> None:
        green, red, yellow = pm.COLOR_GREEN, pm.COLOR_RED, pm.COLOR_YELLOW
        dim, reset = pm.COLOR_DIM, pm.COLOR_RESET
        pr = {"state": "open", "checks": [5, 2, 0]}
        with mock.patch.object(pm.COLOR, "stdout", True):
            self.assertEqual(pm.checks_cell(pr, 6), f"{green}5{reset}/{red}2{reset}   ")
            pr["checks"] = [9, 0, 1]
            self.assertEqual(
                pm.checks_cell(pr, 5),
                f"{green}9{reset}/{dim}0{reset}/{yellow}1{reset}",
            )
            self.assertEqual(pm.checks_cell({"state": "open"}, 3), f"{dim}?  {reset}")

    def test_sort_and_reverse(self) -> None:
        run_main("list")
        _, out, _ = run_main("list", "-o", "repo", "-R")
        self.assertLess(out.index("Third"), out.index("First"))

    def test_sort_arrow_and_url(self) -> None:
        run_main("list")
        _, out, _ = run_main("list", "-x", "-C", "never")
        header = next(line for line in out.splitlines() if line.startswith("REPO"))
        self.assertIn("REPO \u25b2", header)
        self.assertTrue(header.rstrip().endswith("URL"))
        self.assertIn("PR#", header)
        self.assertIn("\u2500" * 20, out)
        row = next(line for line in out.splitlines() if "First" in line)
        self.assertTrue(row.endswith("https://github.com/org/r/pull/1"))
        _, out, _ = run_main("list", "-x", "-R", "-o", "age", "-C", "never")
        header = next(line for line in out.splitlines() if line.startswith("REPO"))
        self.assertIn("AGE \u25bc", header)
        self.assertNotIn("REPO \u25b2", header)

    def test_url_is_colored_only_when_asked(self) -> None:
        run_main("list")
        url = "https://github.com/org/r/pull/1"
        _, out, _ = run_main("list", "-x", "-C", "always")
        self.assertIn(f"{pm.COLOR_LINK}{url}{pm.COLOR_RESET}", out)
        _, out, _ = run_main("list", "-x", "-C", "never")
        self.assertIn(url, out)
        self.assertNotIn("\033[", out)

    def test_ascii_fallback_when_the_terminal_cannot_show_unicode(self) -> None:
        run_main("list")
        with mock.patch.object(pm, "unicode_ok", return_value=False):
            _, out, _ = run_main("list", "-x", "-C", "never")
            _, desc, _ = run_main("list", "-x", "-R", "-C", "never")
        self.assertIn("REPO ^", out)
        self.assertIn("REPO v", desc)
        self.assertIn("-" * 20, out)
        self.assertTrue(out.isascii(), out)

    def test_unicode_detection(self) -> None:
        def stream(encoding: str | None) -> Any:
            return mock.Mock(encoding=encoding)

        self.assertTrue(REAL_UNICODE_OK(stream("utf-8")))
        self.assertTrue(REAL_UNICODE_OK(stream("UTF-16")))
        self.assertFalse(REAL_UNICODE_OK(stream("ascii")))
        self.assertFalse(REAL_UNICODE_OK(stream("latin-1")))
        self.assertFalse(REAL_UNICODE_OK(stream("no-such-encoding")))
        with mock.patch.object(pm.locale, "getpreferredencoding", return_value="UTF-8"):
            self.assertTrue(REAL_UNICODE_OK(stream(None)))  # the locale decides
        with mock.patch.object(pm.locale, "getpreferredencoding", return_value="ascii"):
            self.assertFalse(REAL_UNICODE_OK(stream(None)))

    def test_sort_arrow_is_left_out_with_a_hidden_column(self) -> None:
        run_main("list")
        _, out, _ = run_main("list", "-x", "-o", "author", "-C", "never")
        self.assertNotIn("\u25b2", out)  # the author column is hidden

    def test_no_results(self) -> None:
        run_main("list")
        _, out, _ = run_main("list", "-t", "nothing like this")
        self.assertIn("No pull requests found", out)

    def test_colors_only_when_asked(self) -> None:
        _, out, _ = run_main("list", "-C", "always")
        self.assertIn("\033[", out)
        _, out, _ = run_main("list", "-C", "never")
        self.assertNotIn("\033[", out)

    def test_no_color_env_in_auto_mode(self) -> None:
        os.environ["NO_COLOR"] = "1"
        _, out, _ = run_main("list")
        self.assertNotIn("\033[", out)


class MergeTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [
                node(1),
                node(2, isDraft=True),
                node(5, reviewDecision="REVIEW_REQUIRED"),
            ],
            "web": [node(3)],
        }
        run_main("sync")
        self.client.calls.clear()

    def merges(self) -> list[tuple[str, str]]:
        return [c for c in self.client.calls if c[0] in ("PUT", "DELETE")]

    def test_dry_run_merges_nothing(self) -> None:
        code, out, _ = run_main("merge", "-n")
        self.assertEqual(code, 0)
        self.assertIn("pull/1", out)
        self.assertIn("pull/3", out)
        self.assertNotIn("pull/2", out)  # draft
        self.assertNotIn("pull/5", out)  # not approved
        self.assertIn("Nothing was merged", out)
        self.assertEqual(self.merges(), [])

    def test_merge_with_yes_deletes_the_branch_and_updates_the_cache(self) -> None:
        code, out, err = run_main("merge", "-y", "-d", "0")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.merges(),
            [
                ("PUT", "repos/example-org/api/pulls/1/merge"),
                ("DELETE", "repos/example-org/api/git/refs/heads/topic"),
                ("PUT", "repos/example-org/web/pulls/3/merge"),
                ("DELETE", "repos/example-org/web/git/refs/heads/topic"),
            ],
        )
        self.assertIn("Merged 2 of 2", out)
        numbers = [p["number"] for p in self.cache()["repos"]["api"]["prs"]]
        self.assertNotIn(1, numbers)

    def test_merge_keeps_branches_github_would_not_delete(self) -> None:
        self.client.repos["api"][0]["headRefName"] = "main"  # the default
        self.client.repos["web"][0]["headRef"] = {
            "refUpdateRule": {"allowsDeletions": False},
            "rules": {"nodes": []},
        }
        code, out, err = run_main("merge", "-y", "-d", "0", "-C", "never")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.merges(),
            [
                ("PUT", "repos/example-org/api/pulls/1/merge"),
                ("PUT", "repos/example-org/web/pulls/3/merge"),
            ],
        )
        self.assertIn("Kept the branch main: it is the default branch", out)
        self.assertIn(
            "Kept the branch topic: branch protection does not allow deleting it", out
        )
        self.assertNotIn("was not deleted", err)

    def test_delay_between_merges(self) -> None:
        with mock.patch.object(pm.time, "sleep") as sleep:
            run_main("merge", "-y", "-d", "7")
        sleep.assert_called_once_with(7)

    def test_state_is_rechecked_before_merging(self) -> None:
        self.client.repos["api"][0]["reviewDecision"] = "CHANGES_REQUESTED"
        code, out, _ = run_main("merge", "-x", "-y", "-d", "0", "-r", "^api$")
        self.assertEqual(code, 0)
        self.assertIn("no longer approved and mergeable", out)
        self.assertEqual(self.merges(), [])

    def test_closed_in_the_meantime(self) -> None:
        self.client.repos["web"][0]["state"] = "CLOSED"
        _, out, _ = run_main("merge", "-x", "-y", "-d", "0", "-r", "^web$")
        self.assertIn("no longer open", out)
        self.assertEqual(self.merges(), [])

    def test_failed_merge_continues(self) -> None:
        self.client.merge_error = "not allowed"
        code, out, err = run_main("merge", "-y", "-d", "0")
        self.assertEqual(code, 0)
        self.assertIn("not allowed", err)
        self.assertIn("Merged 0 of 2", out)

    def test_without_terminal_needs_yes(self) -> None:
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            code, _, err = run_main("merge")
        self.assertEqual(code, 1)
        self.assertIn("pass -y/--yes", err)

    def answer(self, *keys: str, argv: tuple[str, ...] = ("-d", "0")) -> str:
        """Run merge answering the prompts with these key presses."""
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(pm, "read_key", side_effect=list(keys)) as read_key,
        ):
            code, out, _ = run_main("merge", *argv)
        self.assertEqual(code, 0)
        self.assertEqual(read_key.call_count, len(keys))
        return out

    def test_prompt_answers(self) -> None:
        out = self.answer("y", "n")
        self.assertEqual(len(self.merges()), 2)  # one merge and its branch
        self.assertIn("Merged 1 of 2", out)

    def test_plan_is_shown_before_the_first_question(self) -> None:
        out = self.answer("n", "\r")
        self.assertLess(out.index("2. web#3"), out.index("Merge this pull request?"))
        self.assertIn("Merged 0 of 2", out)

    def test_all_merges_the_rest_without_asking(self) -> None:
        out = self.answer("a")
        self.assertIn("Merged 2 of 2", out)

    def test_escape_cancels_the_rest(self) -> None:
        out = self.answer("\x1b")
        self.assertIn("2 pull request(s) left alone", out)
        self.assertIn("Merged 0 of 2", out)
        self.assertEqual(self.merges(), [])

    def test_quit_after_a_merge_keeps_it(self) -> None:
        out = self.answer("y", "q")
        self.assertIn("1 pull request(s) left alone", out)
        self.assertIn("Merged 1 of 2", out)

    def test_no_input_refuses_before_any_change(self) -> None:
        code, _, err = run_main("merge", "--no-input")
        self.assertEqual(code, 1)
        self.assertIn("pass -y/--yes", err)
        self.assertEqual(self.client.calls, [])

    def test_filters_apply(self) -> None:
        _, out, _ = run_main("merge", "-n", "-r", "^web$")
        self.assertIn("pull/3", out)
        self.assertNotIn("pull/1", out)

    def test_other_authors_are_not_merged_by_default(self) -> None:
        self.client.repos["web"][0]["author"] = {"login": "bob"}
        run_main("sync")
        _, out, _ = run_main("merge", "-n")
        self.assertNotIn("pull/3", out)
        _, out, _ = run_main("merge", "-n", "-A")
        self.assertIn("pull/3", out)


class LoggingTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {"api": [node(1)]}

    def test_default_level_is_quiet(self) -> None:
        _, _, err = run_main("sync")
        self.assertEqual(err, "")

    def test_info_logs_settings_and_cache(self) -> None:
        _, _, err = run_main("sync", "--log-level", "info")
        self.assertIn("Setting PR_MANAGER_WORKERS = 20", err)
        self.assertIn("Saved the cache to", err)
        self.assertNotIn("1 pull requests", err)

    def test_debug_logs_scan_details(self) -> None:
        _, _, err = run_main("sync", "-L", "debug")
        self.assertIn("api: 1 pull requests", err)
        self.assertIn("Saved the cache to", err)

    def test_verbose_is_info(self) -> None:
        _, _, err = run_main("sync", "-v")
        self.assertIn("Saved the cache to", err)
        _, _, err = run_main("sync", "-v", "-L", "debug")
        self.assertIn("api: 1 pull requests", err)  # a more detailed level wins

    def test_level_from_environment_and_config(self) -> None:
        os.environ["PR_MANAGER_LOG_LEVEL"] = "info"
        _, _, err = run_main("sync")
        self.assertIn("Setting PR_MANAGER_LOG_LEVEL = info", err)
        code, out, _ = run_main("config", "-L", "debug")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"PR_MANAGER_LOG_LEVEL\s+debug\s+command line")

    def test_invalid_level(self) -> None:
        code, _, err = run_main("sync", "-L", "loud")
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        os.environ["PR_MANAGER_LOG_LEVEL"] = "loud"
        code, _, err = run_main("sync")
        self.assertEqual(code, 1)
        self.assertIn("Invalid PR_MANAGER_LOG_LEVEL", err)


class UpdateModeTests(IsolatedTestCase):
    """The --update modes: offline, lazy, quick and full."""

    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [node(1, "Mine"), node(2, "Bobs", author={"login": "bob"})],
            "web": [node(3, "Other bob", author={"login": "bob"})],
            "docs": [node(4, "Docs")],
        }
        run_main("sync")  # everyone's open pull requests, and a first login
        run_main("list")  # remembers who the token belongs to
        self.client.calls.clear()

    def calls(self, kind: str) -> list[str]:
        return [name for k, name in self.client.calls if k == kind]

    def test_conflicting_shortcuts_are_rejected(self) -> None:
        for flags in (
            ("-u", "-U"),
            ("-x", "-u"),
            ("--update", "lazy", "-U"),
            ("-x", "-U"),
        ):
            code, _, err = run_main("list", *flags)
            self.assertEqual(code, 2, flags)
            self.assertIn("not allowed with argument", err)

    def test_shortcuts_and_long_forms(self) -> None:
        for flags, mode in (
            (["-x"], "offline"),
            (["--offline"], "offline"),
            (["-u"], "quick"),
            (["--quick-update"], "quick"),
            (["-U"], "full"),
            (["--full-update"], "full"),
            (["--update", "quick"], "quick"),
            ([], "lazy"),
        ):
            _, out, _ = (
                run_main("config", "list", *flags)
                if False
                else run_main("list", *flags, "--show-config")
            )
            self.assertRegex(out, rf"PR_MANAGER_UPDATE\s+{mode}\s", flags)

    def test_default_mode_from_the_environment(self) -> None:
        os.environ["PR_MANAGER_UPDATE"] = "offline"
        run_main("list")
        self.assertEqual(self.client.calls, [])
        run_main("list", "--update", "lazy")
        self.assertTrue(self.calls("NUMBERS"))  # the command line wins

    def test_invalid_mode(self) -> None:
        self.assertEqual(run_main("list", "--update", "sometimes")[0], 2)
        os.environ["PR_MANAGER_UPDATE"] = "sometimes"
        code, _, err = run_main("list")
        self.assertEqual(code, 1)
        self.assertIn("Invalid PR_MANAGER_UPDATE", err)

    # offline

    def test_offline_makes_no_calls_and_needs_no_token(self) -> None:
        del os.environ["GITHUB_PAT"]
        code, out, err = run_main("list", "-x")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Mine", out)
        self.assertEqual(self.client.calls, [])

    def test_offline_without_data_warns(self) -> None:
        run_main("list", "-x", "-s", "merged")
        _, _, err = run_main("list", "-x", "-s", "merged")
        self.assertIn("The cache has nothing for merged yet", err)

    # lazy

    def test_lazy_refreshes_the_shown_pull_requests_by_number(self) -> None:
        self.client.repos["api"][0]["reviewDecision"] = "CHANGES_REQUESTED"
        _, out, _ = run_main("list")
        self.assertIn("changes_requested", out)
        self.assertEqual(self.calls("NUMBERS"), ["api", "docs"])
        self.assertEqual(self.calls("GRAPHQL"), [])  # no repository scan

    def test_lazy_applies_the_status_filter_to_fresh_data(self) -> None:
        self.client.repos["api"][0]["reviewDecision"] = "CHANGES_REQUESTED"
        _, out, _ = run_main("list", "-S", "approved")
        self.assertNotIn("Mine", out)
        self.assertIn("Docs", out)

    def test_lazy_drops_a_pull_request_that_was_merged(self) -> None:
        self.client.repos["docs"][0]["state"] = "MERGED"
        _, out, _ = run_main("list")
        self.assertNotIn("Docs", out)
        _, out, _ = run_main("list", "-x")
        self.assertNotIn("Docs", out)  # gone from the cache, not just hidden

    def test_lazy_keeps_a_moved_pull_request_in_a_state_asked_for(self) -> None:
        self.client.repos["docs"][0]["state"] = "MERGED"
        _, out, _ = run_main("list", "-s", "open,merged")
        self.assertRegex(out, r"docs\s+4\s+merged")

    def test_lazy_does_not_find_new_pull_requests(self) -> None:
        self.client.repos["api"].append(node(9, "Brand new"))
        _, out, _ = run_main("list")
        self.assertNotIn("Brand new", out)

    def test_lazy_collects_the_first_time(self) -> None:
        self.cache_file.unlink()
        _, out, _ = run_main("list")
        self.assertIn("Nothing cached for me yet; collecting", out)
        self.assertIn("Mine", out)

    def test_lazy_without_a_token_shows_the_cache_with_a_warning(self) -> None:
        del os.environ["GITHUB_PAT"]
        code, out, err = run_main("list")
        self.assertEqual(code, 0)
        self.assertIn("Mine", out)
        self.assertIn("Could not update from GitHub: GitHub token not found", err)
        self.assertIn("may be stale", err)
        self.assertIn("Re-run the command to retry", err)

    def test_lazy_when_github_fails_shows_the_cache_with_a_warning(self) -> None:
        self.client.down = "GitHub is unreachable"
        code, out, err = run_main("list")
        self.assertEqual(code, 0)
        self.assertIn("Mine", out)
        self.assertIn("Could not update from GitHub: GitHub is unreachable", err)
        self.assertIn("Showing cached data (updated", err)

    def test_lazy_partial_failure_warns(self) -> None:
        self.client.fail = {"docs"}
        code, out, err = run_main("list")
        self.assertEqual(code, 0)
        self.assertIn("1 of 2 repositories could not be refreshed", err)
        self.assertIn("Mine", out)

    def test_unknown_owner_without_github_asks_for_a_login(self) -> None:
        cache = self.cache()
        cache["login"] = ""
        self.cache_file.write_text(json.dumps(cache), encoding="utf-8")
        del os.environ["GITHUB_PAT"]
        code, _, err = run_main("list")
        self.assertEqual(code, 1)
        self.assertIn("pass -a LOGIN or -A", err)
        code, out, _ = run_main("list", "-a", "bob", "-x")
        self.assertEqual(code, 0)
        self.assertIn("Bobs", out)

    # quick

    def test_quick_rescans_repositories_with_known_pull_requests(self) -> None:
        self.client.repos["api"].append(node(9, "Brand new"))
        self.client.repos["web"].append(node(10, "In another repo"))
        _, out, _ = run_main("list", "-u")
        self.assertIn("Brand new", out)
        self.assertNotIn("In another repo", out)
        self.assertEqual(sorted(self.calls("GRAPHQL")), ["api", "docs"])
        # the others' pull requests of those repositories were collected too
        _, out, _ = run_main("list", "-x", "-A")
        self.assertIn("Bobs", out)

    def test_quick_for_everyone_uses_repositories_with_any_pull_request(self) -> None:
        self.client.repos["web"].append(
            node(10, "Another of bob", author={"login": "bob"})
        )
        _, out, _ = run_main("list", "-u", "-A")
        self.assertIn("Another of bob", out)
        self.assertEqual(sorted(self.calls("GRAPHQL")), ["api", "docs", "web"])

    def test_quick_respects_the_repository_filter(self) -> None:
        run_main("list", "-u", "-r", "^docs$")
        self.assertEqual(self.calls("GRAPHQL"), ["docs"])

    def test_quick_without_known_pull_requests_points_to_full(self) -> None:
        _, out, _ = run_main("list", "-u", "-a", "nobody")
        self.assertIn("use -U", out)

    # full

    def test_full_for_one_author_searches_all_repositories(self) -> None:
        self.client.repos["web"].append(node(10, "New in web"))
        self.client.repos["docs"][0]["state"] = "CLOSED"
        _, out, _ = run_main("list", "-U")
        self.assertIn("New in web", out)
        self.assertNotIn("Docs", out)  # no longer open
        self.assertEqual(self.calls("GRAPHQL"), [])  # no repository scan
        self.assertEqual(len(self.calls("SEARCH")), 1)
        self.assertIn("author:me", self.calls("SEARCH")[0])

    def test_full_keeps_the_pull_requests_of_other_authors(self) -> None:
        run_main("list", "-U")
        _, out, _ = run_main("list", "-x", "-A")
        self.assertIn("Bobs", out)
        self.assertIn("Other bob", out)

    def test_full_for_a_bot_finds_it_by_its_app_name(self) -> None:
        self.client.repos["api"].append(
            node(11, "Bump", author={"login": "dependabot"})
        )
        _, out, _ = run_main("list", "-U", "-a", "dependabot")
        self.assertIn("Bump", out)
        self.assertTrue(any("author:app/dependabot" in q for q in self.calls("SEARCH")))

    def test_full_splits_a_search_that_is_over_the_limit(self) -> None:
        self.client.repos["api"] = [
            node(n, f"PR {n}", createdAt=f"2021-0{n}-01T00:00:00Z") for n in range(1, 8)
        ]
        with mock.patch.object(pm, "SEARCH_LIMIT", 3):
            _, out, _ = run_main("list", "-U")
        for n in range(1, 8):
            self.assertRegex(out, rf"PR {n}\s+https://")
        self.assertGreater(len(self.calls("SEARCH")), 2)
        self.assertTrue(any("created:" in q for q in self.calls("SEARCH")))

    def test_full_for_everyone_scans_when_that_is_cheaper(self) -> None:
        self.client.calls.clear()
        # one query returns a single pull request: 4 calls to search, 3 to scan
        with mock.patch.object(pm, "SEARCH_PAGE", 1):
            run_main("list", "-U", "-A")
        self.assertEqual(sorted(self.calls("GRAPHQL")), ["api", "docs", "web"])

    def test_full_for_everyone_searches_when_that_is_cheaper(self) -> None:
        for n in range(6):
            self.client.repos[f"extra{n}"] = [
                node(20 + n, f"Extra {n}", author={"login": "bob"})
            ]
        run_main("list", "-U", "-A")
        self.assertEqual(self.calls("GRAPHQL"), [])
        self.assertTrue(self.calls("SEARCH"))
        _, out, _ = run_main("list", "-x", "-A")
        self.assertIn("Extra 5", out)
        self.assertIn("Bobs", out)

    def test_full_for_everyone_scans_when_the_search_fails(self) -> None:
        for n in range(6):
            self.client.repos[f"extra{n}"] = [node(20 + n, f"Extra {n}")]
        self.client.search_error = "GitHub request failed after 4 attempts (HTTP 502)"
        code, out, err = run_main("list", "-U", "-A")
        self.assertEqual(code, 0, err)
        self.assertIn("The search failed", err)
        self.assertIn("scanning the repositories instead", err)
        self.assertEqual(len(self.calls("GRAPHQL")), 9)  # every repository
        self.assertIn("Extra 5", out)

    def test_search_leaves_out_archived_repositories(self) -> None:
        self.client.repos["old"] = [node(30, "In an archived repo")]
        self.client.archived = {"old"}
        _, out, _ = run_main("list", "-U")
        self.assertNotIn("In an archived repo", out)
        self.assertTrue(all("archived:false" in q for q in self.calls("SEARCH")))
        for n in range(6):
            self.client.repos[f"extra{n}"] = [node(20 + n, f"Extra {n}")]
        run_main("list", "-U", "-A")
        _, out, _ = run_main("list", "-x", "-A")
        self.assertNotIn("In an archived repo", out)
        self.assertNotIn("old", self.cache()["repos"])

    def test_search_uses_small_pages(self) -> None:
        self.assertLessEqual(pm.SEARCH_PAGE, 50)

    def test_full_with_repository_filters_scans(self) -> None:
        for n in range(6):
            self.client.repos[f"extra{n}"] = [node(20 + n, f"Extra {n}")]
        run_main("list", "-U", "-A", "-r", "^extra[01]$")
        self.assertEqual(sorted(self.calls("GRAPHQL")), ["extra0", "extra1"])

    def test_failed_explicit_update_exits_1_after_showing_the_cache(self) -> None:
        self.client.down = "GitHub is unreachable"
        for flag in ("-u", "-U"):
            code, out, err = run_main("list", flag)
            self.assertEqual(code, 1, flag)
            self.assertIn("Mine", out)
            self.assertIn("Re-run the command to retry", err)

    # merge

    def test_merge_does_not_merge_after_a_failed_explicit_update(self) -> None:
        self.client.down = "GitHub is unreachable"
        code, _, err = run_main("merge", "-U", "-n")
        self.assertEqual(code, 1)
        self.assertIn("nothing was merged", err)

    def test_merge_dry_run_works_offline_without_a_token(self) -> None:
        del os.environ["GITHUB_PAT"]
        code, out, _ = run_main("merge", "-x", "-n")
        self.assertEqual(code, 0)
        self.assertIn("pull/1", out)

    def test_merge_without_a_token_fails(self) -> None:
        del os.environ["GITHUB_PAT"]
        code, _, err = run_main("merge", "-x", "-y")
        self.assertEqual(code, 1)
        self.assertIn("GitHub token not found", err)

    def test_merge_refreshes_candidates_first(self) -> None:
        self.client.repos["api"][0]["reviewDecision"] = "CHANGES_REQUESTED"
        _, out, _ = run_main("merge", "-n")
        self.assertNotIn("pull/1", out)
        self.assertIn("pull/4", out)


class TtyStringIO(io.StringIO):
    """A captured stream that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


class ProgressTests(IsolatedTestCase):
    def draw(self, done: int, total: int, unicode: bool = True) -> str:
        err = TtyStringIO()
        with (
            contextlib.redirect_stderr(err),
            mock.patch.object(pm, "unicode_ok", return_value=unicode),
        ):
            pm.terminal_progress(done, total, "label")
        return err.getvalue()

    def test_bar_on_a_terminal(self) -> None:
        out = self.draw(5, 10)
        self.assertIn(" 50% 5/10 label", out)
        self.assertIn("\u2588" * 10 + "\u2591" * 10, out)
        self.assertIn("100% 10/10", self.draw(10, 10))
        self.assertIn("100%", self.draw(3, 0))  # nothing to do is complete

    def test_bar_uses_full_and_light_blocks_only(self) -> None:
        for share in (0.01, 0.3, 0.52, 0.99):
            filled, empty = pm.render_bar(share, True)
            self.assertEqual(set(filled) | {"\u2588"}, {"\u2588"}, share)
            self.assertEqual(set(empty) | {"\u2591"}, {"\u2591"}, share)
            self.assertEqual(len(filled) + len(empty), pm.BAR_WIDTH, share)
        self.assertEqual(pm.render_bar(0, True), ("", "\u2591" * pm.BAR_WIDTH))
        self.assertEqual(pm.render_bar(1, True), ("\u2588" * pm.BAR_WIDTH, ""))

    def test_bar_in_ascii(self) -> None:
        self.assertEqual(
            pm.render_bar(0.5, False), ("[" + "=" * 10 + ">", " " * 9 + "]")
        )
        self.assertEqual(pm.render_bar(0, False), ("[", " " * pm.BAR_WIDTH + "]"))
        self.assertEqual(pm.render_bar(1, False), ("[" + "=" * pm.BAR_WIDTH, "]"))
        out = self.draw(5, 10, unicode=False)
        self.assertTrue(out.isascii())
        self.assertIn("[" + "=" * 10 + ">" + " " * 9 + "]  50% 5/10", out)

    def test_truncation_ignores_color_codes(self) -> None:
        text = f"{pm.COLOR_GREEN}abcdef{pm.COLOR_RESET}ghij"
        self.assertEqual(
            pm.truncate_visible(text, 8), f"{pm.COLOR_GREEN}abcdef{pm.COLOR_RESET}gh"
        )
        self.assertEqual(
            pm.truncate_visible(text, 3), f"{pm.COLOR_GREEN}abc{pm.COLOR_RESET}"
        )
        self.assertEqual(pm.truncate_visible("plain", 99), "plain")

    def test_hint_of_the_status_line_does_not_remain(self) -> None:
        err = TtyStringIO()
        with contextlib.redirect_stderr(err):
            with pm.status_hint("Working", "Ctrl-C: stop"):
                pm.terminal_progress(1, 2, "x")
            during = err.getvalue()
            pm.terminal_progress(2, 2, "x")
        self.assertIn("Working  (Ctrl-C: stop)", during)
        self.assertIn("1/2 x  (Ctrl-C: stop)", during)
        self.assertTrue(during.endswith("\r\033[K"))  # cleared
        self.assertNotIn("\n", during)
        self.assertNotIn("Ctrl-C", err.getvalue()[len(during) :])

    def test_nothing_is_drawn_when_stderr_is_not_a_terminal(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pm.terminal_progress(1, 2, "x")
            pm.terminal_status("x")
            pm.end_progress()
        self.assertEqual(err.getvalue(), "")

    def test_search_reports_progress(self) -> None:
        client = FakeClient()
        client.repos = {
            "api": [node(n, createdAt=f"2021-0{n}-01T00:00:00Z") for n in range(1, 8)]
        }
        seen: list[tuple[int, int, int]] = []
        with (
            mock.patch.object(pm, "SEARCH_PAGE", 2),
            mock.patch.object(pm, "SEARCH_LIMIT", 4),
        ):
            found = pm.search_all(
                client,
                "example-org",
                None,
                "open",
                lambda d, t, r: seen.append((d, t, r)),
            )
        self.assertEqual(len(found), 7)
        self.assertTrue(seen)
        self.assertEqual({total for _, total, _ in seen}, {7})
        self.assertEqual(seen[-1][0], 7)
        self.assertEqual([d for d, _, _ in seen], sorted(d for d, _, _ in seen))
        self.assertEqual(seen[-1][2], 1)  # all in one repository

    def test_listing_reports_progress(self) -> None:
        client = FakeClient()
        client.repos = {"a": [], "b": []}
        seen: list[int] = []
        pm.list_org_repositories(client, "example-org", seen.append)
        self.assertEqual(seen, [2])

    def test_a_full_update_shows_the_steps_on_a_terminal(self) -> None:
        client = self.client
        client.repos = {"api": [node(1)]}
        for n in range(6):
            client.repos[f"extra{n}"] = [node(20 + n, f"Extra {n}")]
        err = TtyStringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pm.main(["list", "-U", "-A"])
        self.assertEqual(code, 0)
        self.assertIn("repositories so far", err.getvalue())
        self.assertRegex(
            err.getvalue(), r"7/7 open pull requests processed \(7 repositories\)"
        )
        self.assertTrue(err.getvalue().endswith("\r\033[K"))  # the line is cleared


class ProgressLabelTests(IsolatedTestCase):
    """What the numbers of each progress bar count."""

    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [node(1, "Mine"), node(2, "Bobs", author={"login": "bob"})],
            "web": [node(3, "Web")],
            "docs": [node(4, "Docs")],
        }
        run_main("list")  # collect and remember the login

    def stderr_of(self, *argv: str) -> str:
        err = TtyStringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            pm.main(list(argv))
        return err.getvalue()

    def test_refresh_counts_pull_requests(self) -> None:
        err = self.stderr_of("list")
        self.assertIn("3/3 pull requests refreshed", err)

    def test_repository_scan_counts_repositories(self) -> None:
        err = self.stderr_of("list", "-u")
        self.assertIn("3/3 repositories scanned", err)

    def test_search_counts_pull_requests_and_repositories(self) -> None:
        err = self.stderr_of("list", "-U")
        self.assertIn("3/3 open pull requests processed (3 repositories)", err)


class ClientTests(IsolatedTestCase):
    def response(
        self, status: int, body: Any = None, headers: dict[str, str] | None = None
    ) -> Any:
        resp = mock.Mock()
        resp.status_code = status
        resp.headers = headers or {}
        resp.content = b"x" if body is not None else b""
        resp.json.return_value = body
        return resp

    def build_client(self, *responses: Any) -> Any:
        client = pm.Client("t")
        session = mock.Mock()
        session.request.side_effect = list(responses)
        client.local.session = session
        return client

    def test_retries_server_errors(self) -> None:
        client = self.build_client(
            self.response(502), self.response(200, {"login": "me"})
        )
        with mock.patch.object(pm.time, "sleep") as sleep:
            self.assertEqual(client.login(), "me")
        sleep.assert_called_once_with(pm.RETRY_DELAYS[0])

    def test_requests_and_retries_are_logged(self) -> None:
        client = self.build_client(
            self.response(502), self.response(200, {"login": "me"})
        )
        with (
            mock.patch.object(pm.time, "sleep"),
            self.assertLogs(level="DEBUG") as logs,
        ):
            client.login()
        text = "\n".join(logs.output)
        self.assertIn("GET https://api.github.com/user -> 502", text)
        self.assertIn("retrying in 5s (attempt 1 of 4)", text)
        self.assertIn("-> 200", text)
        self.assertNotIn("Bearer", text)

    def broken(self) -> Any:
        resp = self.response(200, {})
        resp.json.side_effect = ValueError("not JSON")
        return resp

    def test_retries_graphql_replies_that_are_not_json(self) -> None:
        client = self.build_client(
            self.broken(), self.response(200, {"data": {"x": 1}})
        )
        with mock.patch.object(pm.time, "sleep") as sleep:
            self.assertEqual(client.graphql("query", {}), {"x": 1})
        sleep.assert_called_once_with(pm.RETRY_DELAYS[0])
        client = self.build_client(*[self.broken()] * (len(pm.RETRY_DELAYS) + 1))
        with mock.patch.object(pm.time, "sleep"), self.assertRaises(pm.AppError) as ctx:
            client.graphql("query", {})
        self.assertIn("non-JSON response (200) 4 times", str(ctx.exception))

    def test_keep_branch_reason(self) -> None:
        def reason(**fields: Any) -> str:
            base: dict[str, Any] = {
                "headRefName": "topic",
                "headRepository": {
                    "nameWithOwner": "org/r",
                    "defaultBranchRef": {"name": "develop"},
                },
                "headRef": {"refUpdateRule": None, "rules": {"nodes": []}},
            }
            return pm.keep_branch_reason({**base, **fields}, "org/r")

        self.assertEqual(reason(), "")
        self.assertEqual(reason(headRefName="develop"), "it is the default branch")
        self.assertEqual(
            reason(headRepository={"nameWithOwner": "someone/r"}),
            "it is in someone/r",
        )
        self.assertEqual(reason(headRepository=None), "it is in a deleted fork")
        self.assertEqual(reason(headRef=None), "it no longer exists")
        protected = {"refUpdateRule": {"allowsDeletions": False}, "rules": None}
        self.assertEqual(
            reason(headRef=protected), "branch protection does not allow deleting it"
        )
        allowed = {"refUpdateRule": {"allowsDeletions": True}, "rules": None}
        self.assertEqual(reason(headRef=allowed), "")
        ruleset = {"rules": {"nodes": [{"type": "UPDATE"}, {"type": "DELETION"}]}}
        self.assertEqual(
            reason(headRef=ruleset), "a ruleset does not allow deleting it"
        )

    def test_gives_up_after_the_retries(self) -> None:
        client = self.build_client(*[self.response(503)] * (len(pm.RETRY_DELAYS) + 1))
        with mock.patch.object(pm.time, "sleep"), self.assertRaises(pm.AppError) as ctx:
            client.rest("GET", "user")
        self.assertIn("after 4 attempts", str(ctx.exception))

    def test_bad_token_and_rate_limit_stop_at_once(self) -> None:
        with self.assertRaises(pm.AppError) as ctx:
            self.build_client(self.response(401)).rest("GET", "user")
        self.assertIn("rejected the token", str(ctx.exception))
        limited = self.response(
            403, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1"}
        )
        with self.assertRaises(pm.AppError) as ctx:
            self.build_client(limited).rest("GET", "user")
        self.assertIn("rate limit", str(ctx.exception))

    def test_client_error_message(self) -> None:
        client = self.build_client(self.response(405, {"message": "Not mergeable"}))
        with self.assertRaises(pm.AppError) as ctx:
            client.rest("PUT", "repos/o/r/pulls/1/merge")
        self.assertIn("405 Not mergeable", str(ctx.exception))

    def test_graphql_errors(self) -> None:
        client = self.build_client(
            self.response(200, {"errors": [{"message": "nope"}]})
        )
        with self.assertRaises(pm.AppError) as ctx:
            client.graphql("query", {})
        self.assertIn("nope", str(ctx.exception))

    SECONDARY = "You have exceeded a secondary rate limit."

    def throttled(self, status: int = 403, **headers: str) -> Any:
        names = {k.replace("_", "-"): v for k, v in headers.items()}
        return self.response(
            status,
            {"message": self.SECONDARY},
            {"X-RateLimit-Remaining": "4900", **names},
        )

    def run_clock(self, client: Any) -> list[float]:
        """Let waiting move a fake clock; returns the waits as they happen."""
        waits: list[float] = []
        clock = [1000.0]

        def wait(seconds: float) -> bool:
            waits.append(seconds)
            clock[0] += seconds
            return client.stopped.is_set()

        for patcher in (
            mock.patch.object(pm.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(client.stopped, "wait", side_effect=wait),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return waits

    def test_secondary_limit_pauses_and_retries(self) -> None:
        ok = self.response(200, {"data": {"a": 1}})
        for status in (403, 429, 200):
            client = self.build_client(self.throttled(status, Retry_After="7"), ok)
            waits = self.run_clock(client)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(client.graphql("query", {}), {"a": 1})
            self.assertEqual(waits, [7], status)
            self.assertIn(self.SECONDARY, err.getvalue())

    def test_secondary_limit_gives_up_and_stops_everyone(self) -> None:
        client = self.build_client(*[self.throttled()] * 9)
        waits = self.run_clock(client)
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaisesRegex(pm.RateLimitError, self.SECONDARY),
        ):
            client.graphql("query", {})
        self.assertEqual(waits, [60, 120, 240])
        sent = client.local.session.request.call_count
        with self.assertRaises(pm.RateLimitError):
            client.rest("GET", "user")
        self.assertEqual(client.local.session.request.call_count, sent)

    def test_refusals_of_one_burst_are_one_pause(self) -> None:
        client = self.build_client()
        self.run_clock(client)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for _ in range(20):
                client.throttled(self.SECONDARY, "", 1000.0)
        self.assertEqual(client.pauses, 1)
        self.assertEqual(err.getvalue().count("Waiting 60s"), 1)
        # then the requests start apart from each other
        starts = [client.wait_turn() for _ in range(3)]
        self.assertEqual(starts, [1060.0, 1060.5, 1061.0])

    def test_a_long_retry_after_is_not_waited_for(self) -> None:
        client = self.build_client(self.throttled(Retry_After="3600"))
        waits = self.run_clock(client)
        with self.assertRaises(pm.RateLimitError):
            client.rest("GET", "user")
        self.assertEqual(waits, [])

    def test_graphql_quota_error_is_a_rate_limit(self) -> None:
        body = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit"}]}
        with self.assertRaises(pm.RateLimitError):
            self.build_client(self.response(200, body)).graphql("query", {})

    def test_other_refusals_are_not_rate_limits(self) -> None:
        client = self.build_client(self.response(403, {"message": "SAML needed"}))
        with self.assertRaisesRegex(pm.AppError, "403.*SAML needed") as ctx:
            client.graphql("query", {})
        self.assertNotIsInstance(ctx.exception, pm.RateLimitError)


class RateLimitedScanTests(IsolatedTestCase):
    """What the commands do when GitHub stops a scan."""

    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {f"r{n}": [node(n)] for n in range(8)}
        for n in range(4):
            self.client.repos[f"r{n}"].append(node(50 + n, state="MERGED"))
        run_main("sync")

    def limited_sync(self) -> tuple[int, str, str]:
        self.client.limit_after = 3
        result = run_main("sync", "-s", "all", "-r", "^r", "-w", "1")
        self.client.limit_after = None
        return result

    def test_scan_stops_with_one_message_and_the_resume_command(self) -> None:
        code, _, err = self.limited_sync()
        self.assertEqual(code, 1)
        self.assertNotIn("Failed", err)
        self.assertEqual(err.count("Slow down"), 1)
        self.assertIn("Stopped after 3 of 8 repositories", err)
        command = "pr-manager sync -s all -N -w 1 -r '^r' --no-ignore-case"
        self.assertIn(command, err)
        self.client.calls.clear()
        code, _, err = run_main(*shlex.split(command)[1:])
        self.assertEqual(code, 0, err)
        self.assertEqual(len([c for c in self.client.calls if c[0] == "GRAPHQL"]), 5)

    def test_a_rescan_is_not_resumed_with_new_only(self) -> None:
        self.client.limit_after = 3
        _, _, err = run_main("sync", "-r", "^r", "-w", "1")
        self.assertIn("by rerunning", err)
        self.assertNotIn("-N", err)

    def test_a_limited_search_does_not_scan(self) -> None:
        self.client.calls.clear()
        with mock.patch.object(
            pm, "search_is_cheaper", side_effect=pm.RateLimitError("Slow down.")
        ):
            code, _, err = run_main("sync", "-s", "all")
        self.assertEqual(code, 1)
        self.assertIn("Slow down", err)
        self.assertNotIn(("GRAPHQL", "r0"), self.client.calls)

    def test_limited_refresh_is_reported_once(self) -> None:
        self.client.limit_after = 0
        code, out, err = run_main("list")
        self.assertEqual(code, 0)
        self.assertIn("r0", out)
        self.assertEqual(err.count("Slow down"), 1)
        self.assertNotIn("Failed", err)

    def test_list_warns_about_an_incomplete_scan(self) -> None:
        self.limited_sync()
        _, _, err = run_main("list", "-A", "-s", "all", "-x")
        self.assertIn("3 of 8 repositories were scanned", err)
        self.assertIn("pr-manager sync -s closed,merged -N", err)
        # open pull requests were all collected
        _, _, err = run_main("list", "-A", "-x")
        self.assertEqual(err, "")
        run_main("sync", "-s", "all", "-N")
        _, _, err = run_main("list", "-A", "-s", "all", "-x")
        self.assertEqual(err, "")

    def test_repositories_never_scanned_count_as_missing(self) -> None:
        self.cache_file.unlink()
        self.limited_sync()
        _, _, err = run_main("list", "-A", "-x")
        self.assertIn("3 of 8 repositories were scanned", err)

    def test_interrupt_stops_the_workers(self) -> None:
        with mock.patch.object(pm, "apply_scan", side_effect=KeyboardInterrupt):
            code, _, _ = run_main("sync", "-r", "^r", "-w", "1")
        self.assertEqual(code, 130)
        self.assertEqual(self.client.stopped, "Interrupted")


class IncrementalTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [node(1, "First"), node(2, "Old merged", state="MERGED")],
            "web": [node(3, "Third", author={"login": "bob"})],
        }

    def numbers(self) -> dict[int, str]:
        return {
            pr["number"]: pr["state"]
            for entry in self.cache()["repos"].values()
            for pr in entry["prs"]
        }

    def age_cache(self, moment: str) -> None:
        cache = self.cache()
        for entry in cache["repos"].values():
            entry["full_at"] = moment
        self.cache_file.write_text(json.dumps(cache), encoding="utf-8")

    def moments(self) -> set[str]:
        return {e["full_at"] for e in self.cache()["repos"].values()}

    def collect(self) -> None:
        code, out, err = run_main("sync", "-s", "all", "-N")
        self.assertEqual(code, 0, err)
        self.assertIn("Everything is collected", out)
        self.client.calls.clear()

    def test_needs_everything_collected_once(self) -> None:
        run_main("sync")
        code, _, err = run_main("sync", "--incremental")
        self.assertEqual(code, 1)
        self.assertIn("pr-manager sync -s all -N -w 4", err)
        # scanned for the states one by one does not count
        run_main("sync", "-s", "closed,merged")
        self.assertFalse(self.cache().get("complete"))
        self.collect()

    def test_updates_only_what_changed(self) -> None:
        self.collect()
        self.age_cache("2026-06-01T00:00:00Z")
        later = "2026-06-02T00:00:00Z"
        self.client.repos["api"][0].update(state="MERGED", updatedAt=later)
        self.client.repos["web"].append(node(4, "New", updatedAt=later))
        self.client.repos["fresh"] = [node(5, "Old one", state="CLOSED")]
        # -U of one author does the same, for everyone
        code, out, err = run_main("list", "-U", "-a", "me")
        self.assertEqual(code, 0, err)
        self.assertIn("Scanning 1 new repositories", out)
        self.assertEqual(
            self.numbers(),
            {1: "merged", 2: "merged", 3: "open", 4: "open", 5: "closed"},
        )
        searches = [c[1] for c in self.client.calls if c[0] == "SEARCH"]
        self.assertTrue(any("updated:>=2026-05-31T23:00:00Z" in q for q in searches))
        scans = [c[1] for c in self.client.calls if c[0] == "GRAPHQL"]
        self.assertEqual(scans, ["fresh"])
        self.assertNotIn("2026-06-01T00:00:00Z", self.moments())

    def test_update_keeps_checks_of_changed_open_ones(self) -> None:
        self.collect()
        self.age_cache("2026-06-01T00:00:00Z")
        later = "2026-06-02T00:00:00Z"
        self.client.repos["web"].append(
            node(4, "New", updatedAt=later, commits=rollup(SUCCESS=2, FAILURE=1))
        )
        self.client.repos["api"][0].update(state="MERGED", updatedAt=later)
        self.client.repos["api"][0]["commits"] = rollup(SUCCESS=1)
        code, _, err = run_main("sync", "--incremental")
        self.assertEqual(code, 0, err)
        prs = {
            pr["number"]: pr
            for entry in self.cache()["repos"].values()
            for pr in entry["prs"]
        }
        # found by both searches: the search of open ones read its checks
        self.assertEqual(prs[4]["checks"], [2, 1, 0])
        self.assertNotIn("checks", prs[1])  # merged meanwhile

    def test_failed_update_keeps_the_saved_time(self) -> None:
        self.collect()
        self.age_cache("2026-06-01T00:00:00Z")
        self.client.search_error = "boom"
        self.assertEqual(run_main("sync", "--incremental")[0], 1)
        self.assertEqual(self.moments(), {"2026-06-01T00:00:00Z"})
        self.assertEqual(self.numbers(), {1: "open", 2: "merged", 3: "open"})

    def test_since_moves_the_saved_time_only_without_a_gap(self) -> None:
        self.collect()
        self.age_cache("2026-06-01T00:00:00Z")
        with mock.patch.object(pm, "now_iso", return_value="2026-07-01T00:00:00Z"):
            _, out, _ = run_main("sync", "--since", "2026-06-15")
            self.assertIn("were not looked at", out)
            self.assertEqual(self.moments(), {"2026-06-01T00:00:00Z"})
            run_main("sync", "--since", "05/15/2026")
        self.assertEqual(self.moments(), {"2026-07-01T00:00:00Z"})
        code, _, err = run_main("sync", "--since", "1d", "-r", "api")
        self.assertEqual(code, 1)
        self.assertIn("cannot be combined", err)

    def test_parse_since(self) -> None:
        same = {pm.parse_since(v) for v in ("2026-01-28", "2026.01.28", "01/28/2026")}
        self.assertEqual(len(same), 1)
        now = pm.datetime.now(pm.timezone.utc)
        for value, days in (("1d", 1), ("2w", 14), ("3mo", 93), ("1y", 366)):
            ago = now - pm.datetime.strptime(
                pm.parse_since(value), "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=pm.timezone.utc)
            self.assertEqual(round(ago.total_seconds() / 86400), days)
        with self.assertRaisesRegex(pm.AppError, "months are 'mo'"):
            pm.parse_since("3m")
        with self.assertRaisesRegex(pm.AppError, "future"):
            pm.parse_since("2999-01-01")
        for value in ("28/01/2026", "x", "", "9999y"):
            with self.assertRaises(pm.AppError):
                pm.parse_since(value)


@dataclasses.dataclass
class Picker:
    """What a fake fzf session of manage saw: its command line and input,
    and for each action run in it the output and the shown header and rows."""

    command: list[str] = dataclasses.field(default_factory=list)
    input: str = ""
    results: list[tuple[int, str, str]] = dataclasses.field(default_factory=list)
    headers: list[str] = dataclasses.field(default_factory=list)
    rows: list[list[str]] = dataclasses.field(default_factory=list)

    def bind(self, key: str) -> str:
        """The action bound to a key ('' when unbound)."""
        prefix = f"--bind={key}:"
        return next(
            (a[len(prefix) :] for a in self.command if a.startswith(prefix)), ""
        )

    def keys(self, rows: list[str]) -> list[str]:
        return [row.split("\t", 1)[0] for row in rows]

    def session(self) -> str:
        """The session directory, from the command fzf runs on resize."""
        helper = self.bind("resize").removeprefix("transform:")
        return shlex.split(helper)[3]


class WaitTests(unittest.TestCase):
    def test_without_a_terminal_the_wait_is_a_sleep(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(pm.sys, "stdin", io.StringIO()),
            contextlib.redirect_stdout(out),
            mock.patch.object(pm.time, "sleep") as sleep,
        ):
            pm.wait_between_merges(30)
        sleep.assert_called_once_with(30)
        self.assertIn("Waiting 30s before the next one", out.getvalue())

    def test_enter_ends_the_wait(self) -> None:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        # Enter once the wait reads the terminal (cbreak drops earlier input)
        timer = threading.Timer(0.5, os.write, (master, b"\r"))
        timer.start()
        self.addCleanup(timer.cancel)
        with open(slave, encoding="utf-8", closefd=True) as stdin:
            out = io.StringIO()
            started = pm.time.monotonic()
            with (
                mock.patch.object(pm.sys, "stdin", stdin),
                contextlib.redirect_stdout(out),
            ):
                pm.wait_between_merges(120)
        self.assertLess(pm.time.monotonic() - started, 5)
        self.assertIn(
            "Waiting 120s before the next one (Enter: go on now", out.getvalue()
        )
        self.assertIn("Wait skipped", out.getvalue())


class ManageTests(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.repos = {
            "api": [
                node(1, "Mine ready"),
                node(2, "Mine draft", isDraft=True),
                node(5, "Mine pending", reviewDecision="REVIEW_REQUIRED"),
            ],
            "web": [node(3, "Bob ready", author={"login": "bob"})],
        }
        run_main("sync")
        self.client.calls.clear()
        self.waits = 0

    fzf_version: tuple[int, ...] = (0, 76, 0)

    def manage(
        self, *argv: str, actions: tuple[tuple[str, ...], ...] = (), keys: str = ""
    ) -> tuple[int, str, str, Picker]:
        """Run manage with a fake fzf that runs the actions (as its key
        bindings would) and answers the questions with the keys."""
        picker = Picker()

        def fake_fzf(command: list[str], **kwargs: Any) -> Any:
            picker.command, picker.input = command, kwargs.get("input") or ""
            session = picker.session()
            for action in actions:
                picker.results.append(run_main("_manage", session, *action))
                if action[0] not in ("view", "show", "save-view"):
                    run_main("_manage", session, "show")
                picker.headers.append(
                    (Path(session) / "header.txt").read_text(encoding="utf-8")
                )
                rows = (Path(session) / "rows.txt").read_text(encoding="utf-8")
                picker.rows.append(rows.splitlines())
            return subprocess.CompletedProcess(command, 130)

        def wait() -> None:
            self.waits += 1

        with (
            mock.patch.object(pm, "find_fzf", return_value=("fzf", self.fzf_version)),
            mock.patch.object(pm.subprocess, "run", side_effect=fake_fzf),
            mock.patch.object(pm, "read_key", side_effect=list(keys)),
            mock.patch.object(pm, "wait_for_key", side_effect=wait),
        ):
            code, out, err = run_main("manage", *argv)
        return code, out, err, picker

    def actions(self) -> list[tuple[str, str]]:
        return [
            c
            for c in self.client.calls
            if c[0] in ("PUT", "POST", "PATCH", "DELETE", "MUTATION")
        ]

    def test_starts_fzf_with_the_rows_of_the_view(self) -> None:
        code, _, err, picker = self.manage()
        self.assertEqual(code, 0, err)
        self.assertEqual(
            picker.keys(picker.input.splitlines()), ["api#1", "api#2", "api#5"]
        )
        self.assertIn("api#1\thttps://github.com/org/r/pull/1\t", picker.input)
        self.assertIn("--id-nth=1", picker.command)
        self.assertIn("--with-nth=3..", picker.command)
        header = next(a for a in picker.command if a.startswith("--header="))
        self.assertIn("author=me (me)", header)
        self.assertIn("sort=repo ▲", header)
        self.assertIn("alt-m merge", header)
        self.assertIn("execute(", picker.bind("alt-m"))
        self.assertEqual(self.shell_action(picker.bind("ctrl-o"), ""), "show-preview")
        # merging everything shown is off unless asked for
        self.assertEqual(picker.bind("alt-M"), "")
        self.assertNotIn("merge ready shown", header)
        _, _, _, picker = self.manage("--allow-merge-ready")
        self.assertIn("select-all+execute(", picker.bind("alt-M"))

    def test_header_colors_and_the_line_above_the_table(self) -> None:
        with mock.patch.object(pm, "stream_colored", return_value=True):
            _, _, _, picker = self.manage()
        header = next(a for a in picker.command if a.startswith("--header="))
        dim, value, reset = pm.COLOR_DIM, pm.COLOR_YELLOW_BOLD, pm.COLOR_RESET
        # view: names dim, values bold yellow
        self.assertIn(f"{dim}state={reset}{value}open{reset}", header)
        # hints: group bold blue, keys bold yellow, labels dim
        self.assertIn(f"{pm.COLOR_BLUE_BOLD}PR:{reset}", header)
        self.assertIn(f"{value}alt-m{reset} {dim}merge{reset}", header)
        # a blank line, then the table header and a red rule under it
        lines = header.split("\n")
        table = next(i for i, line in enumerate(lines) if "REPO" in line)
        self.assertEqual(lines[table - 1], "")
        self.assertTrue(lines[table + 1].startswith(pm.COLOR_RED + "\u2500"))
        # uncolored header text in the terminal's color, not fzf's
        self.assertIn("--color=header:-1", picker.command)

    def test_the_session_directory_is_removed(self) -> None:
        _, _, _, picker = self.manage()
        self.assertFalse(Path(picker.session()).exists())

    def test_view_keys_change_the_rows_and_the_header(self) -> None:
        _, _, _, picker = self.manage(
            actions=(("view", "sort"), ("view", "reverse"), ("view", "ready"))
        )
        self.assertIn("reload(cat ", picker.results[0][1])
        self.assertIn("transform-header(cat ", picker.results[0][1])
        self.assertIn("sort=author ▲", picker.headers[0])
        self.assertIn("sort=author ▼", picker.headers[1])
        self.assertIn("ready (open, approved, mergeable, not draft)", picker.headers[2])
        self.assertEqual(picker.keys(picker.rows[2]), ["api#1"])

    def test_ascii_sort_marks_where_unicode_cannot_be_shown(self) -> None:
        with mock.patch.object(pm, "unicode_ok", return_value=False):
            _, _, _, picker = self.manage(actions=(("view", "reverse"),))
        self.assertIn("sort=repo v", picker.headers[0])
        self.assertNotIn("▼", picker.headers[0])

    def test_state_status_and_mergeable_cycle(self) -> None:
        view = pm.View()
        self.assertEqual(pm.change_view(view, "state").state, "merged")
        self.assertEqual(pm.change_view(pm.View(state="all"), "state").state, "open")
        self.assertEqual(
            pm.change_view(pm.View(state="open,merged"), "state").state, "open"
        )
        self.assertEqual(pm.change_view(view, "status").status, "approved")
        self.assertEqual(pm.change_view(view, "mergeable").mergeable, "mergeable")
        ready = pm.View(ready=True)
        self.assertFalse(pm.change_view(ready, "status").ready)
        self.assertTrue(pm.change_view(ready, "sort").ready)

    def test_author_key_cycles_me_all_and_the_last_login(self) -> None:
        _, _, _, picker = self.manage(actions=(("view", "author"), ("view", "author")))
        self.assertIn("author=all", picker.headers[0])
        self.assertIn("web#3", picker.keys(picker.rows[0]))
        self.assertIn("author=me", picker.headers[1])
        _, _, _, picker = self.manage("-a", "bob", actions=(("view", "author"),) * 3)
        self.assertEqual(picker.keys(picker.input.splitlines()), ["web#3"])
        self.assertIn("author=me", picker.headers[0])
        self.assertIn("author=all", picker.headers[1])
        self.assertIn("author=bob", picker.headers[2])

    def test_pick_author(self) -> None:
        with mock.patch.object(
            pm,
            "run_fzf_prompt",
            return_value=(0, ["", "bob\t1 cached pull request(s)"]),
        ):
            _, _, _, picker = self.manage(actions=(("pick-author",),))
        self.assertIn("author=bob", picker.headers[0])
        self.assertEqual(picker.keys(picker.rows[0]), ["web#3"])
        # a login typed that is not listed
        with mock.patch.object(pm, "run_fzf_prompt", return_value=(1, ["carol"])):
            _, _, _, picker = self.manage(actions=(("pick-author",),))
        self.assertIn("author=carol", picker.headers[0])

    def test_filters_have_their_own_header_lines(self) -> None:
        _, _, _, picker = self.manage(
            "-r", "a", "-e", "zzz", "-t", "Mine", "-T", "nope", actions=(("show",),)
        )
        lines = picker.headers[0].split("\n")
        self.assertNotIn("/", lines[0].split("sort=")[1])
        self.assertEqual(lines[1], "repo=/a/  exclude-repo=/zzz/")
        self.assertEqual(lines[2], "title=/Mine/  exclude-title=/nope/")
        self.assertTrue(lines[3].startswith("PR:"))
        # no lines without filters, and one line each when they do not fit
        self.assertEqual(pm.View().filter_lines(80), [])
        view = pm.View(title="a" * 30, exclude_title="b" * 30)
        self.assertEqual(len(view.filter_lines(100)), 1)
        self.assertEqual(
            view.filter_lines(60),
            [f"title=/{'a' * 30}/", f"exclude-title=/{'b' * 30}/"],
        )

    def test_ignore_case_option_and_setting(self) -> None:
        def titles(*argv: str) -> bool:
            return "Mine ready" in run_main("list", "-t", "mine r", *argv)[1]

        self.assertFalse(titles())
        self.assertTrue(titles("-i"))
        os.environ["PR_MANAGER_IGNORE_CASE"] = "true"
        self.assertTrue(titles())
        self.assertFalse(titles("--no-ignore-case"))

    def test_ignore_case_in_the_view(self) -> None:
        toggle = [(0, ["ignore_case\tignore-case    off"]), (130, [""])]
        with mock.patch.object(pm, "run_fzf_prompt", side_effect=toggle):
            _, _, _, picker = self.manage(
                "-t", "mine r", "--save-view", actions=(("filters",),)
            )
        self.assertEqual(picker.input, "")
        self.assertIn("title=/mine r/i", picker.headers[0])
        self.assertEqual(picker.keys(picker.rows[0]), ["api#1"])

        def header(*argv: str) -> str:
            command = self.manage("--save-view", *argv)[3].command
            return next(a for a in command if a.startswith("--header="))

        # it is saved with the view; the command line wins
        self.assertIn("title=/mine r/i", header())
        self.assertNotIn("/mine r/i", header("--no-ignore-case"))

    def test_filters(self) -> None:
        answers = [
            (0, ["title\ttitle  (none)"]),
            (1, ["draft$"]),
            (0, ["repo\trepo  (none)"]),
            (1, ["(unclosed"]),
            (130, [""]),
        ]
        with mock.patch.object(pm, "run_fzf_prompt", side_effect=answers):
            _, _, _, picker = self.manage(actions=(("filters",),))
        self.assertIn("title=/draft$/", picker.headers[0])
        self.assertEqual(picker.keys(picker.rows[0]), ["api#2"])
        self.assertEqual(self.waits, 1)  # the invalid pattern was shown

    def test_merge_skips_what_is_not_ready_and_asks(self) -> None:
        _, _, _, picker = self.manage(
            "-d", "0", actions=(("merge", "api#1", "api#5"),), keys="y"
        )
        code, out, _ = picker.results[0]
        self.assertEqual(code, 0)
        self.assertIn("api#5: it is not approved", out)
        self.assertIn("Merge this pull request?", out)
        self.assertIn(("PUT", "repos/example-org/api/pulls/1/merge"), self.actions())
        self.assertIn("Merged 1 of 1", picker.headers[0])
        self.assertNotIn("api#1", picker.keys(picker.rows[0]))
        self.assertEqual(self.waits, 1)

    def test_merge_with_no_input_does_not_ask_and_keeps_the_delay(self) -> None:
        with mock.patch.object(pm.time, "sleep") as sleep:
            _, _, _, picker = self.manage(
                "-A", "-I", "-d", "9", actions=(("merge", "api#1", "web#3"),)
            )
        self.assertIn("Merged 2 of 2", picker.headers[0])
        sleep.assert_called_once_with(9)

    def settings_session(
        self, *argv: str, answers: list[str], then: tuple[tuple[str, ...], ...] = ()
    ) -> tuple[Picker, list[list[str]]]:
        """Run the settings key with the window answering `answers` in turn
        (a setting name picks its row, other text is typed, "<empty>" is
        an empty answer and "" is Esc), then
        the actions `then`; returns the picker and the rows each window
        showed."""
        shown: list[list[str]] = []
        left = list(answers)

        def window(options: list[str], lines: list[str]) -> tuple[int, list[str]]:
            shown.append(list(lines))
            answer = left.pop(0)
            if not answer:
                return pm.FZF_CANCELLED, [""]
            if answer == "<empty>":
                return 0, [""]
            row = next((line for line in lines if line.startswith(f"{answer}\t")), None)
            return 0, [row or answer]

        with mock.patch.object(pm, "run_fzf_prompt", side_effect=window):
            _, _, _, picker = self.manage(*argv, actions=(("settings",), *then))
        self.assertEqual(left, [])
        return picker, shown

    def test_settings_change_for_the_session_only(self) -> None:
        with mock.patch.object(pm.time, "sleep") as sleep:
            picker, shown = self.settings_session(
                "-A",
                "-d",
                "120",
                answers=["delay", "5", "no_input", "log_level", ""],
                then=(("merge", "api#1", "web#3"),),
            )
        # where each value comes from, then what changed
        first = shown[0]
        self.assertRegex(first[0], r"^delay\tdelay +120 +command line$")
        self.assertRegex(first[1], r"^no_input\tno-input +off +default$")
        self.assertRegex(first[2], r"^workers\tworkers +20 +default$")
        last = shown[-1]
        self.assertIn("this session; started as 120 from command line", last[0])
        self.assertIn("this session; started as off from default", last[1])
        self.assertIn("this session; started as warning from default", last[3])
        header = picker.headers[0]
        self.assertIn("Session: delay=5  no-input=on  log-level=info", header)
        self.assertIn("alt-c settings", self.option(picker, "header"))
        # the merge uses them: no questions, 5 seconds apart
        self.assertIn("Merged 2 of 2", picker.headers[1])
        sleep.assert_called_once_with(5)
        # nothing is saved: a new session starts from the usual values
        _, _, _, picker = self.manage()
        self.assertNotIn("Session:", self.option(picker, "header"))

    def test_settings_go_back_to_the_starting_value(self) -> None:
        os.environ["PR_MANAGER_DELAY"] = "60"
        picker, shown = self.settings_session(
            answers=[
                "delay",
                "7",
                "delay",
                "<empty>",
                "workers",
                "1",
                "workers",
                "20",
                "",
            ]
        )
        self.assertRegex(shown[0][0], r"delay +60 +environment$")
        self.assertRegex(shown[-1][0], r"delay +60 +environment$")
        self.assertRegex(shown[-1][2], r"workers +20 +default$")
        self.assertNotIn("Session:", picker.headers[0])

    def test_settings_refuse_bad_numbers(self) -> None:
        picker, shown = self.settings_session(
            answers=["workers", "0", "delay", "-1", "delay", "soon", ""]
        )
        self.assertEqual(self.waits, 3)  # each error is shown until a key
        self.assertNotIn("Session:", picker.headers[0])
        self.assertRegex(shown[-1][2], r"workers +20 +default$")

    def test_merge_ready_shown_counts_what_is_not_ready(self) -> None:
        _, _, _, picker = self.manage(
            "-I",
            "-d",
            "0",
            "--allow-merge-ready",
            actions=(("merge-ready", "api#1", "api#2", "api#5"),),
        )
        self.assertIn("2 shown pull request(s) are not ready", picker.results[0][1])
        self.assertNotIn("Skipped api#2", picker.results[0][1])
        self.assertIn("Merged 1 of 1", picker.headers[0])

    def test_approve(self) -> None:
        _, _, _, picker = self.manage(
            "-A", actions=(("approve", "api#1", "web#3"),), keys="y"
        )
        out = picker.results[0][1]
        self.assertIn("api#1: it is your own", out)
        self.assertEqual(
            self.actions(), [("POST", "repos/example-org/web/pulls/3/reviews")]
        )
        self.assertIn("Approved 1 of 1", picker.headers[0])
        self.assertEqual(self.waits, 0)

    def test_approve_declined(self) -> None:
        _, _, _, picker = self.manage("-A", actions=(("approve", "web#3"),), keys="n")
        self.assertEqual(self.actions(), [])
        self.assertIn("Nothing approved", picker.headers[0])

    def test_draft_toggles(self) -> None:
        _, _, _, picker = self.manage(actions=(("draft", "api#1", "api#2"),))
        self.assertEqual(
            self.actions(),
            [
                ("MUTATION", "convertPullRequestToDraft"),
                ("MUTATION", "markPullRequestReadyForReview"),
            ],
        )
        self.assertIn("1 converted to draft, 1 marked ready", picker.headers[0])
        self.assertIn("1 (draft)", picker.rows[0][0])
        self.assertNotIn("(draft)", picker.rows[0][1])

    def test_close_and_delete_branches(self) -> None:
        _, _, _, picker = self.manage(actions=(("close", "api#5"),), keys="d")
        self.assertEqual(
            self.actions(),
            [
                ("PATCH", "repos/example-org/api/pulls/5"),
                ("DELETE", "repos/example-org/api/git/refs/heads/topic"),
            ],
        )
        self.assertNotIn("api#5", picker.keys(picker.rows[0]))
        self.assertIn("Closed 1 of 1", picker.headers[0])

    def test_close_asks_even_with_no_input(self) -> None:
        _, _, _, picker = self.manage("-I", actions=(("close", "api#5"),), keys="\x1b")
        self.assertEqual(self.actions(), [])
        self.assertIn("Nothing closed", picker.headers[0])

    def test_refresh_and_updates(self) -> None:
        run_main("list")  # learns the owner of the token, so -x works
        self.client.repos["api"][0]["reviewDecision"] = "CHANGES_REQUESTED"
        self.client.repos["api"].append(node(9, "New one"))
        _, _, _, picker = self.manage(
            "-x", actions=(("refresh", "api#1"), ("update", "quick"))
        )
        self.assertIn(("NUMBERS", "api"), self.client.calls)
        self.assertIn("Refreshed 1 pull request(s)", picker.headers[0])
        self.assertIn("changes_requested", picker.rows[0][0])
        self.assertIn("Quick update done", picker.headers[1])
        self.assertIn("api#9", picker.keys(picker.rows[1]))

    def test_github_errors_are_shown_and_awaited(self) -> None:
        run_main("list")  # learns the owner of the token, so -x works
        self.client.down = "GitHub is unreachable"
        _, _, _, picker = self.manage(
            "-x", actions=(("refresh", "api#1"), ("draft", "api#1"))
        )
        self.assertIn("Refresh failed: 1 of 1 repositories", picker.headers[0])
        self.assertIn("Failed api#1: GitHub is unreachable", picker.results[1][1])
        self.assertEqual(self.waits, 2)
        # without a token the actions say so
        del os.environ["GITHUB_PAT"]
        _, _, _, picker = self.manage("-x", actions=(("approve", "api#1"),))
        self.assertIn("Error: GitHub token not found", picker.headers[0])

    def test_header_warns_about_an_incomplete_scan(self) -> None:
        self.client.limit_after = 1
        run_main("sync", "-s", "all", "-r", ".", "-w", "1")
        self.client.limit_after = None
        _, _, _, picker = self.manage(
            "-x", "-A", "-s", "all", actions=(("view", "state"), ("show",))
        )
        header = next(a for a in picker.command if a.startswith("--header="))
        self.assertIn("1 of 2 repositories were scanned", header)
        # the command has a line of its own
        self.assertIn("\n  pr-manager sync -s closed,merged -N -w 4\n", header)
        self.assertNotIn("incomplete", picker.headers[0])  # state=open

    def test_interrupted_start_opens_the_list_on_enter(self) -> None:
        run_main("list")  # learns the owner of the token
        with mock.patch.object(pm, "update_cache", side_effect=KeyboardInterrupt):
            code, out, _, picker = self.manage(
                "--save-view", actions=(("view", "state"),), keys="x\r"
            )
            self.assertEqual(code, 0)
            self.assertIn("Update interrupted", out)
            self.assertIn("api#1", picker.input)
            header = next(a for a in picker.command if a.startswith("--header="))
            self.assertIn("Update interrupted; showing the cached data", header)
            saved = json.loads(pm.view_file_path().read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "merged")
            code, _, _, picker = self.manage(keys="q")
            self.assertEqual((code, picker.command), (130, []))
            with mock.patch.object(
                pm, "open_list_after_interrupt", side_effect=KeyboardInterrupt
            ):
                code, _, _, picker = self.manage()
            self.assertEqual((code, picker.command), (130, []))

    def test_second_interrupt_while_stopping_exits(self) -> None:
        def twice(*_: Any) -> None:
            try:
                raise KeyboardInterrupt
            finally:
                raise KeyboardInterrupt

        with mock.patch.object(pm, "update_cache", side_effect=twice):
            code, _, _, picker = self.manage()  # no key is asked for
        self.assertEqual((code, picker.command), (130, []))

    def test_interrupted_actions_return_to_the_list(self) -> None:
        with mock.patch.object(pm, "act_update", side_effect=KeyboardInterrupt):
            _, _, _, picker = self.manage(actions=(("update", "full"),))
        self.assertEqual(picker.results[0][0], 0)
        self.assertIn("Interrupted", picker.headers[0])
        self.assertEqual(self.waits, 0)
        with mock.patch.object(pm, "act_merge", side_effect=KeyboardInterrupt):
            self.manage(actions=(("merge", "api#1"),))
        self.assertEqual(self.waits, 1)  # what was merged stays readable

    def test_preview_is_read_once(self) -> None:
        _, _, _, picker = self.manage(
            actions=(("preview", "api#1"), ("preview", "api#1"))
        )
        first, second = picker.results[0][1], picker.results[1][1]
        self.assertIn("#1 Mine ready", first)
        self.assertEqual(first, second)
        self.assertEqual(self.client.calls.count(("GRAPHQL", "api")), 1)

    def test_render_preview(self) -> None:
        lines = "\n".join(
            pm.render_preview(
                {
                    "number": 7,
                    "title": "Bump",
                    "state": "OPEN",
                    "isDraft": True,
                    "latestReviews": {
                        "nodes": [{"author": {"login": "ann"}, "state": "APPROVED"}]
                    },
                    "reviewRequests": {
                        "nodes": [{"requestedReviewer": {"name": "devops"}}]
                    },
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "statusCheckRollup": {
                                        "state": "FAILURE",
                                        "contexts": {
                                            "nodes": [
                                                {
                                                    "name": "test",
                                                    "conclusion": "FAILURE",
                                                }
                                            ]
                                        },
                                    }
                                }
                            }
                        ]
                    },
                    "files": {
                        "nodes": [{"path": "a.py", "additions": 3, "deletions": 1}]
                    },
                    "changedFiles": 4,
                    "body": "<!-- hidden -->Hello &amp; <b>bye</b>",
                }
            )
        )
        self.assertIn("open (draft)", lines)
        self.assertIn("ann: approved", lines)
        self.assertIn("devops: requested", lines)
        self.assertIn("failure  test", lines)
        self.assertIn("+3 -1  a.py", lines)
        self.assertIn("and 3 more", lines)
        self.assertIn("Hello & bye", lines)
        self.assertNotIn("hidden", lines)

    def test_info_shows_behind_and_check_counts(self) -> None:
        commits = rollup(SUCCESS=11, FAILURE=1, IN_PROGRESS=1)
        contexts = commits["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
        contexts.update(
            totalCount=13, nodes=[{"name": "test", "conclusion": "FAILURE"}]
        )
        commits["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        base = {"number": 7, "title": "Bump", "state": "OPEN", "baseRefName": "main"}
        lines = "\n".join(
            pm.render_preview(
                {**base, "viewerCanUpdateBranch": True, "commits": commits}
            )
        )
        self.assertIn(
            "Behind     yes, behind main (GitHub offers Update branch)", lines
        )
        self.assertIn("Checks failure 11/1/1 (passed/failed/running)", lines)
        self.assertIn("failure  test", lines)
        self.assertIn("... and 12 more", lines)
        done = rollup(SUCCESS=3, FAILURE=1)
        lines = "\n".join(pm.render_preview({**base, "commits": done}))
        self.assertIn(" 3/1 (passed/failed)", lines)
        lines = "\n".join(pm.render_preview(base))
        self.assertIn("Behind     no Update branch offered by GitHub", lines)
        self.assertNotIn("Checks", lines)
        # merged or closed ones are not behind anything that matters
        self.assertNotIn(
            "Behind", "\n".join(pm.render_preview({**base, "state": "MERGED"}))
        )

    def test_keys_can_be_changed_swapped_and_turned_off(self) -> None:
        os.environ["PR_MANAGER_KEY_OPEN"] = "ctrl-o"
        os.environ["PR_MANAGER_KEY_INFO"] = "enter"
        os.environ["PR_MANAGER_KEY_CLOSE"] = ""
        _, _, _, picker = self.manage()
        self.assertEqual(self.shell_action(picker.bind("enter"), ""), "show-preview")
        self.assertIn("execute-silent", picker.bind("ctrl-o"))
        self.assertEqual(picker.bind("alt-x"), "")
        os.environ["PR_MANAGER_KEY_MERGE"] = "enter"
        code, _, err, _ = self.manage()
        self.assertEqual(code, 1)
        self.assertIn("each picker action needs its own key", err)

    def test_config_lists_the_keys(self) -> None:
        os.environ["PR_MANAGER_KEY_SORT"] = "ctrl-s"
        code, out, _ = run_main("config")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"PR_MANAGER_KEY_SORT\s+ctrl-s\s+environment")
        self.assertRegex(
            out, r"PR_MANAGER_KEY_MERGE_READY\s+alt-M\s+default, off unless"
        )
        self.assertRegex(out, r"PR_MANAGER_SAVE_VIEW\s+false\s+default")

    def test_saved_view(self) -> None:
        self.manage(actions=(("view", "sort"),))
        self.assertFalse(pm.view_file_path().exists())
        self.manage("--save-view", actions=(("view", "sort"), ("view", "reverse")))
        saved = json.loads(pm.view_file_path().read_text(encoding="utf-8"))
        self.assertEqual((saved["sort"], saved["reverse"]), ("author", True))
        _, _, _, picker = self.manage("--save-view")
        header = next(a for a in picker.command if a.startswith("--header="))
        self.assertIn("sort=author ▼", header)
        # the command line changes the saved view
        os.environ["PR_MANAGER_SAVE_VIEW"] = "true"
        _, _, _, picker = self.manage("-o", "age")
        header = next(a for a in picker.command if a.startswith("--header="))
        self.assertIn("sort=age ▼", header)

    def test_quick_update_says_that_title_filters_do_not_apply(self) -> None:
        note = "requests of me (title filters do not apply)"
        for option in ("-t", "-T"):
            _, out, _ = run_main("list", "-u", option, "nothing")
            self.assertIn(f"Rescanning 1 repositories with pull {note}", out)
        self.assertNotIn("title filters", run_main("list", "-u")[1])
        _, _, _, picker = self.manage("-t", "ready", actions=(("update", "quick"),))
        self.assertIn(note, picker.results[0][1])

    CLOSING = "hide-preview+show-input+show-header"
    SIDE_LABEL = " ctrl-o/esc/q close  alt-z fullscreen  alt-p print & quit "
    FULL_LABEL = (
        " ctrl-o/esc/q close  alt-z beside  alt-p print & quit  shift-up/down scroll "
    )

    def shell_action(self, bind: str, lines: str, label: str = "") -> str:
        """What a transform binding answers with FZF_PREVIEW_LINES set to
        `lines` (empty: the info is not shown) and FZF_PREVIEW_LABEL."""
        self.assertTrue(bind.startswith("transform"), bind)
        script = bind[len("transform") + 1 : -1]
        env = {**os.environ, "FZF_PREVIEW_LINES": lines, "FZF_PREVIEW_LABEL": label}
        return subprocess.check_output(["sh", "-c", script], env=env, text=True).strip()

    @staticmethod
    def option(picker: Picker, name: str) -> str:
        return next(a for a in picker.command if a.startswith(f"--{name}="))

    def test_esc_and_q_close_the_info_first(self) -> None:
        _, _, _, picker = self.manage()
        for key, otherwise in (("esc", "abort"), ("q", "put(q)")):
            for lines, action in (("20", self.CLOSING), ("", otherwise)):
                self.assertEqual(self.shell_action(picker.bind(key), lines), action)
        # a key used for something else keeps its action
        os.environ["PR_MANAGER_KEY_STATS"] = "q"
        self.assertIn(" stats", self.manage()[3].bind("q"))
        os.environ["PR_MANAGER_KEY_INFO"] = ""
        self.assertEqual(self.manage()[3].bind("esc"), "")

    def test_info_modes(self) -> None:
        _, _, _, picker = self.manage()
        self.assertEqual(
            self.option(picker, "preview-window"),
            "--preview-window=right,50%,wrap,hidden",
        )
        self.assertEqual(
            self.option(picker, "preview-label"), f"--preview-label={self.SIDE_LABEL}"
        )
        header = self.option(picker, "header")
        self.assertIn("ctrl-o info  alt-p print & quit", header)
        self.assertIn("alt-k approve", header)
        self.assertNotIn("alt-z", header)  # only in the label of the window
        # the info key opens the info in the mode its label tells, and closes
        # it with the prompt and the header shown again
        info = picker.bind("ctrl-o")
        self.assertEqual(self.shell_action(info, "", self.SIDE_LABEL), "show-preview")
        self.assertEqual(
            self.shell_action(info, "", self.FULL_LABEL),
            "show-preview+hide-input+hide-header",
        )
        self.assertEqual(self.shell_action(info, "20", self.SIDE_LABEL), self.CLOSING)
        for mode in (("--info-mode", "fullscreen"), ()):
            if not mode:
                os.environ["PR_MANAGER_INFO_MODE"] = "fullscreen"
            _, _, _, picker = self.manage(*mode)
            self.assertEqual(
                self.option(picker, "preview-window"),
                "--preview-window=up,99%,wrap,hidden",
            )
            self.assertEqual(
                self.option(picker, "preview-label"),
                f"--preview-label={self.FULL_LABEL}",
            )
        os.environ["PR_MANAGER_INFO_MODE"] = "side"
        code, _, err, _ = self.manage()
        self.assertEqual(code, 1)
        self.assertIn("PR_MANAGER_INFO_MODE", err)

    def test_info_mode_key_switches_while_the_info_is_shown(self) -> None:
        _, _, _, picker = self.manage()
        switch = picker.bind("alt-z")
        self.assertEqual(
            self.shell_action(switch, "20", self.SIDE_LABEL),
            "change-preview-window(up,99%,wrap)+"
            f"change-preview-label({self.FULL_LABEL})+hide-input+hide-header",
        )
        self.assertEqual(
            self.shell_action(switch, "20", self.FULL_LABEL),
            "change-preview-window(right,50%,wrap)+"
            f"change-preview-label({self.SIDE_LABEL})+show-input+show-header",
        )
        self.assertEqual(self.shell_action(switch, "", self.SIDE_LABEL), "")

    def test_info_mode_key_can_be_turned_off(self) -> None:
        os.environ["PR_MANAGER_KEY_INFO_MODE"] = ""
        os.environ["PR_MANAGER_KEY_STATS"] = "q"
        os.environ["PR_MANAGER_KEY_PRINT"] = ""
        _, _, _, picker = self.manage()
        self.assertEqual(picker.bind("alt-z"), "")
        self.assertEqual(picker.bind("ctrl-o"), "toggle-preview")
        label = " ctrl-o/esc close "
        self.assertEqual(
            self.option(picker, "preview-label"), f"--preview-label={label}"
        )
        _, _, _, picker = self.manage("--info-mode", "fullscreen")
        label = " ctrl-o/esc close  shift-up/down scroll "
        info = picker.bind("ctrl-o")
        self.assertEqual(
            self.shell_action(info, "", label), "show-preview+hide-input+hide-header"
        )
        self.assertEqual(self.shell_action(info, "20", label), self.CLOSING)

    def test_fullscreen_info_needs_fzf_0_59(self) -> None:
        self.fzf_version = (0, 58, 0)
        _, _, _, picker = self.manage("--info-mode", "fullscreen")
        self.assertEqual(
            self.option(picker, "preview-window"),
            "--preview-window=right,50%,wrap,hidden",
        )
        self.assertEqual(picker.bind("ctrl-o"), "toggle-preview")
        self.assertEqual(picker.bind("alt-z"), "")
        self.assertNotIn("alt-z", self.option(picker, "preview-label"))

    def test_print_key_prints_the_info_in_place_of_fzf(self) -> None:
        _, _, _, picker = self.manage(
            actions=(
                ("print-action", "api#1"),
                ("print-action", ""),
                ("print", "api#1"),
            )
        )
        self.assertRegex(picker.bind("alt-p"), r"^transform:.* print-action \{1\}$")
        action = picker.results[0][1].strip()
        self.assertRegex(action, r"^become\(.* _manage \S+ print 'api#1'\)$")
        self.assertEqual(picker.results[1][1].strip(), "")  # no pull request
        printed = picker.results[2][1]
        self.assertIn("#1 Mine ready", printed)
        self.assertNotIn("\033[", printed)  # stdout is not a terminal
        os.environ["PR_MANAGER_KEY_PRINT"] = ""
        self.assertEqual(self.manage()[3].bind("alt-p"), "")

    def test_sort_cycle_includes_optional_columns_only_when_shown(self) -> None:
        view = pm.View(sort="mergeable")
        self.assertEqual(pm.change_view(view, "sort").sort, "repo")
        self.assertEqual(pm.change_view(view, "sort", {"behind"}).sort, "behind")
        self.assertEqual(pm.change_view(view, "sort", {"checks"}).sort, "checks")
        both = {"behind", "checks"}
        self.assertEqual(
            pm.change_view(pm.View(sort="behind"), "sort", both).sort, "checks"
        )
        self.assertEqual(
            pm.change_view(pm.View(sort="checks"), "sort", both).sort, "repo"
        )

    def test_checks_column_in_manage_and_its_switch(self) -> None:
        picker, shown = self.settings_session(
            answers=["show_checks", ""], then=(("view", "sort"),) * 6
        )
        self.assertRegex(shown[0][5], r"^show_checks\tshow-checks +off +default$")
        header = picker.headers[0]
        self.assertIn("Session: show-checks=on", header)
        self.assertRegex(header, r"MERGEABLE +CHECKS")
        self.assertIn("sort=checks", picker.headers[-1])

    def test_behind_column_in_manage_and_its_switch(self) -> None:
        _, _, _, picker = self.manage()
        self.assertNotIn("BEHIND", self.option(picker, "header"))
        picker, shown = self.settings_session(
            answers=["show_behind", ""], then=(("view", "sort"),) * 6
        )
        self.assertRegex(shown[0][4], r"^show_behind\tshow-behind +off +default$")
        header = picker.headers[0]
        self.assertIn("Session: show-behind=on", header)
        self.assertRegex(header, r"MERGEABLE +BEHIND")
        # the sort key reaches the column while it is shown
        self.assertIn("sort=behind", picker.headers[-1])
        _, _, _, picker = self.manage("--show-behind", actions=(("view", "sort"),))
        self.assertRegex(self.option(picker, "header"), r"MERGEABLE +BEHIND")

    def test_sort_arrow_of_the_view_is_green(self) -> None:
        with mock.patch.object(pm.COLOR, "stdout", True):
            line = pm.View(sort="age").describe("me", False)
        self.assertTrue(line.endswith("\033[1;33mage\033[0m \033[1;32m^\033[0m"), line)
        self.assertTrue(pm.View().describe("me", False).endswith("sort=repo ^"))

    def test_saving_the_view_is_switched_during_the_session(self) -> None:
        def saved_sort() -> str:
            data = json.loads(pm.view_file_path().read_text(encoding="utf-8"))
            return str(data["sort"])

        self.manage("--save-view", "-o", "age")
        # switched off: the view saved before stays
        _, _, _, picker = self.manage(
            "--save-view", actions=(("view", "sort"), ("save-view",), ("view", "sort"))
        )
        self.assertIn("save-view", picker.bind("alt-S"))
        self.assertIn("alt-S save-view=on", picker.headers[0])
        self.assertIn("alt-S save-view=off", picker.headers[1])
        self.assertIn("will not be saved on exit", picker.headers[1])
        self.assertIn("alt-S save-view=off", picker.headers[2])
        self.assertEqual(saved_sort(), "age")
        # switched on in a session that started without it
        self.manage("-o", "author", actions=(("save-view",),))
        self.assertEqual(saved_sort(), "author")
        # and off and on again saves
        self.manage("--save-view", "-o", "repo", actions=(("save-view",),) * 2)
        self.assertEqual(saved_sort(), "repo")

    def test_full_update_of_one_author_forgets_gone_repositories(self) -> None:
        def cached() -> set[str]:
            path = pm.cache_file_path("", "example-org")
            return set(json.loads(path.read_text(encoding="utf-8"))["repos"])

        self.client.repos["old"] = [node(8, "Bob's", author={"login": "bob"})]
        self.client.repos["gone"] = [node(9, "Bob's", author={"login": "bob"})]
        run_main("sync")
        self.assertEqual(cached(), {"api", "web", "old", "gone"})
        self.client.archived.add("old")
        del self.client.repos["gone"]
        run_main("list", "-u")  # only a full update cleans up
        self.assertEqual(cached(), {"api", "web", "old", "gone"})
        code, out, err = run_main("list", "-U")
        self.assertEqual(code, 0, err)
        self.assertIn("Removed 2 deleted or archived repositories", out)
        self.assertIn("Mine ready", out)
        self.assertEqual(cached(), {"api", "web"})
        # a repository is new only once, also without pull requests of mine
        self.client.repos["fresh"] = []
        self.assertIn("1 new since the last check", run_main("list", "-U")[1])
        self.assertNotIn("new since", run_main("list", "-U")[1])

    def test_failed_or_empty_listing_keeps_the_repositories(self) -> None:
        path = pm.cache_file_path("", "example-org")
        with mock.patch.object(
            pm, "list_org_repositories", side_effect=pm.AppError("boom")
        ):
            code, out, err = run_main("list", "-U")
        self.assertEqual(code, 0)
        self.assertIn("were not removed from the cache: boom", out + err)
        self.assertIn("Mine ready", out)
        with mock.patch.object(pm, "list_org_repositories", return_value=[]):
            code, out, err = run_main("list", "-U")
        self.assertIn("keeping the cached ones", out + err)
        cache = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(cache["repos"]), {"api", "web"})
        self.assertEqual(cache["active"], ["api", "web"])

    def first_start(self, *argv: str, keys: str = "") -> tuple[str, Picker]:
        self.cache_file.unlink(missing_ok=True)
        self.client.repos["web"][0]["state"] = "MERGED"
        with mock.patch.object(sys.stdin, "isatty", return_value=True):
            code, out, err, picker = self.manage(*argv, keys=keys)
        self.assertEqual(code, 0, err)
        return out, picker

    def test_first_start_offers_to_collect_everything(self) -> None:
        out, picker = self.first_start(keys="y")
        self.assertIn("pr-manager sync -s all -N -w 4", out)
        self.assertTrue(self.cache()["complete"])
        self.assertIn("api#1", picker.input)
        # declined: only the starting view, and it is not asked again
        out, picker = self.first_start(keys="n")
        self.assertNotIn("complete", self.cache())
        self.assertIn("api#1", picker.input)
        self.assertEqual(self.cache()["repos"].keys(), {"api"})
        self.assertNotIn("No cached data", self.manage()[1])
        _, picker = self.first_start(keys="q")
        self.assertEqual(picker.command, [])

    def test_first_start_only_hints_when_it_cannot_ask(self) -> None:
        for option in ("-I", "-x"):
            argv = (option, "-a", "me")
            out, picker = self.first_start(*argv)  # no key is read
            self.assertIn("pr-manager sync -s all -N -w 4", out)
            self.assertTrue(picker.command)

    def test_interrupted_collection_says_how_to_continue(self) -> None:
        run_main("list")  # learns the owner of the token
        with mock.patch.object(pm, "scan_repositories", side_effect=KeyboardInterrupt):
            _, picker = self.first_start("-a", "me", keys="y\r")
        header = next(a for a in picker.command if a.startswith("--header="))
        self.assertIn("Collection interrupted. Continue it with:", header)

    def test_statistics_of_the_cache(self) -> None:
        _, _, _, picker = self.manage("-t", "nothing", actions=(("stats",),))
        self.assertIn("stats", picker.bind("alt-i"))
        self.assertIn("alt-i stats", picker.headers[0])
        self.assertEqual(self.waits, 1)
        code, out, _ = picker.results[0]
        self.assertEqual(code, 0)
        for label, value in (
            ("Known", "2"),
            ("With open pull requests", "2"),
            ("Total", "4"),
            ("Open", "4"),
            ("Merged", "-"),  # never scanned
            ("Ready to merge (approved)", "2"),
            ("Waiting for review", "1"),
            ("Draft", "1"),
            ("Conflicting", "0"),
        ):
            self.assertRegex(out, rf"(?m)^  {re.escape(label)} +{value}( |$)")
        self.assertRegex(out, r"Last update of anything +\d{4}-\d\d-\d\d .* ago\)")
        self.assertIn("scanned in 0 of 2 repositories", out)

    def test_open_groups_count_each_pull_request_once(self) -> None:
        cases = {
            (True, "conflicting", "approved"): "Draft",
            (False, "conflicting", "approved"): "Conflicting",
            (False, "mergeable", "changes_requested"): "Changes requested",
            (False, "unknown", "review_required"): "Waiting for review",
            (False, "unknown", "approved"): "Other (mergeability unknown)",
            (False, "mergeable", "approved"): "Ready to merge (approved)",
            (False, "mergeable", ""): "No review required",
        }
        for (draft, mergeable, status), group in cases.items():
            pr = {"draft": draft, "mergeable": mergeable, "status": status}
            self.assertEqual(pm.open_group(pr), group)
        self.assertEqual(set(cases.values()), set(pm.OPEN_GROUPS))

    def test_format_duration(self) -> None:
        day = 86400
        for seconds, text in (
            (0, "0 sec"),
            (3776, "1 hr 2 min 56 sec"),
            (7200, "2 hrs"),
            (day + 7200, "1 day 2 hrs"),
            (33 * day, "1 mo 3 days"),
            (364 * day, "11 mo 30 days"),
            (457 * day, "1 yr 3 mo"),
        ):
            self.assertEqual(pm.format_duration(seconds), text)
        self.assertEqual(pm.format_moment(""), "never")

    def test_saved_view_tolerates_bad_data(self) -> None:
        view = pm.View.from_dict({"sort": "nope", "state": "weird", "reverse": "yes"})
        self.assertEqual((view.sort, view.state, view.reverse), ("repo", "open", False))
        self.assertEqual(pm.View.from_dict([1, 2]), pm.View())

    def test_fzf_is_required(self) -> None:
        with mock.patch.object(pm.shutil, "which", return_value=None):
            code, _, err = run_main("manage")
        self.assertEqual(code, 1)
        self.assertIn("manage needs fzf", err)
        old = subprocess.CompletedProcess([], 0, stdout="0.44.1 (brew)\n")
        with (
            mock.patch.object(pm.shutil, "which", return_value="/bin/fzf"),
            mock.patch.object(pm.subprocess, "run", return_value=old),
        ):
            code, _, err = run_main("manage")
        self.assertIn("fzf 0.56.0 or newer", err)

    def test_fzf_action_delimiters(self) -> None:
        self.assertEqual(pm.fzf_action("execute", "a b"), "execute(a b)")
        self.assertEqual(pm.fzf_action("execute", "f(x)"), "execute[f(x)]")


if __name__ == "__main__":
    unittest.main()
