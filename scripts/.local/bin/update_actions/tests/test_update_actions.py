#!/usr/bin/env python3
"""
Tests for update_actions.py.

Run from the script's directory:

    python3 -I -m unittest discover -s tests -v

Nothing talks to GitHub: a local HTTP server stands in for the API
(UPDATE_ACTIONS_API_URL), HOME and the XDG directories point into a
temporary directory, and git repositories are created there.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from unittest import mock
from urllib.parse import parse_qs, urlparse

SCRIPT = Path(__file__).resolve().parent.parent / "update_actions.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("update_actions", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ua = load_script()


class FakeGitHub(BaseHTTPRequestHandler):
    """Serves /repos/OWNER/REPO/tags from `server.fixtures`: a list of pages
    (each a list of tag names) or an HTTP status. Logs every call."""

    server: Any

    def do_GET(self) -> None:
        url = urlparse(self.path)
        self.server.calls.append({"path": url.path, "auth": self.headers.get("Authorization")})
        # /repos/OWNER/REPO/tags
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)/tags", url.path)
        action = match.group(1) if match else ""
        fixture = self.server.fixtures.get(action)
        page = int(parse_qs(url.query).get("page", ["1"])[0])
        if isinstance(fixture, int):
            self.reply(fixture, {"message": "API rate limit exceeded"})
        elif fixture is None or page > len(fixture):
            self.reply(404, {"message": "Not Found"})
        else:
            link = ""
            if page < len(fixture):
                base = f"http://127.0.0.1:{self.server.server_port}{url.path}"
                nxt = f"{base}?per_page=100&page={page + 1}"
                link = f'<{nxt}>; rel="next", <{nxt}>; rel="last"'
            self.reply(200, [{"name": name} for name in fixture[page - 1]], link)

    def reply(self, code: int, body: Any, link: str = "") -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if link:
            self.send_header("Link", link)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


class TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class Result:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err


class Base(unittest.TestCase):
    server: ClassVar[ThreadingHTTPServer]

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="update-actions-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.server.fixtures = {  # type: ignore[attr-defined]
            "actions/checkout": [["v3.1.0", "v5.0.0", "v4"]],
            "actions/cache": [["v4.2.0", "v3"]],
            "actions/setup-node": [["v6", "v5.1"]],
        }
        self.server.calls = []  # type: ignore[attr-defined]
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "UPDATE_ACTIONS_API_URL": f"http://127.0.0.1:{self.server.server_port}",
        }
        self.cache = self.home / ".cache" / "update-actions" / "versions.json"
        self.config = self.home / ".config" / "update-actions" / "update-actions.conf"
        self.repo = self.tmp / "repo"
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        # Output in these tests is ASCII unless a test says otherwise
        patcher = mock.patch.object(ua, "unicode_ok", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    # Helpers

    def run_main(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        stdin: str = "",
        stderr: io.StringIO | None = None,
    ) -> Result:
        out, err = io.StringIO(), stderr or io.StringIO()
        with (
            mock.patch.dict(os.environ, {**self.env, **(env or {})}, clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = ua.main(list(args))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return Result(code, out.getvalue(), err.getvalue())

    def calls(self) -> list[dict[str, Any]]:
        return list(self.server.calls)  # type: ignore[attr-defined]

    def serve(self, action: str, *pages: list[str] | int) -> None:
        fixtures = self.server.fixtures  # type: ignore[attr-defined]
        fixtures[action] = pages[0] if isinstance(pages[0], int) else list(pages)

    def workflow(self, text: str, name: str = "ci.yml", repo: Path | None = None) -> Path:
        path = (repo or self.repo) / ".github" / "workflows" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def write_cache(self, data: dict[str, Any]) -> None:
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps(data))

    def write_config(self, text: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(text)

    def git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            env={"PATH": os.environ.get("PATH", ""), "HOME": str(self.home)},
        )


class CommandLineTest(Base):
    def test_version_forms(self) -> None:
        for args in (["version", "--bogus"], ["--version"], ["update", "-n", "--version"]):
            with self.subTest(args=args):
                r = self.run_main(*args)
                self.assertEqual(r.code, 0)
                self.assertEqual(r.out, "update-actions 3.2.0\n")

    def test_help(self) -> None:
        for args in (["help"], ["-h"], ["list", "--help"], ["update", "-h"]):
            with self.subTest(args=args):
                r = self.run_main(*args)
                self.assertEqual(r.code, 0)
                self.assertIn("usage:", r.out)
        self.assertIn("GITHUB_PAT", self.run_main("help").out)

    def test_usage_errors_exit_2(self) -> None:
        cases = {
            (): "required: COMMAND",
            ("-p", "repo"): "invalid choice",
            ("bogus",): "invalid choice",
            ("update", "--bogus"): "unrecognized arguments: --bogus",
            ("update", "-p", "x"): "unrecognized arguments: -p",
            ("update", "-T"): "expected one argument",
            ("update", "-T=5"): "'-T=...' is not supported",
            ("update", "--cache-t", "5"): "unrecognized arguments",
            ("list", "-n"): "unrecognized arguments: -n",
            ("list", "--no-cache"): "unrecognized arguments: --no-cache",
            ("list", "extra"): "unrecognized arguments: extra",
            ("fetch", "-l"): "unrecognized arguments: -l",
            ("update", "-t", "a", "-K", "f"): "not allowed with argument",
            ("list", "-L", "loud"): "invalid choice",
            ("list", "--color", "pink"): "invalid choice",
        }
        for args, message in cases.items():
            with self.subTest(args=args):
                r = self.run_main(*args)
                self.assertEqual(r.code, 2, r.err)
                self.assertIn(message, r.err)
        self.assertEqual(self.calls(), [])

    def test_errors_exit_1(self) -> None:
        cases = {
            ("list", "-T", "5x"): "Invalid value for cache TTL",
            ("list", "-a", "noslash"): "Invalid action name",
            ("update", str(self.tmp / "nope")): "Path does not exist",
            ("fetch", "foo/bar"): "Not a tracked action",
            ("fetch", "bad"): "Invalid action name",
        }
        for args, message in cases.items():
            with self.subTest(args=args):
                r = self.run_main(*args)
                self.assertEqual(r.code, 1, r.out)
                self.assertTrue(r.err.startswith("Error: "), r.err)
                self.assertIn(message, r.err)
        r = self.run_main("list", env={"UPDATE_ACTIONS_LOG_LEVEL": "loud"})
        self.assertIn("Invalid log level", r.err)
        r = self.run_main("list", env={"UPDATE_ACTIONS_COLOR": "pink"})
        self.assertIn("Invalid color mode", r.err)
        # Every setting is checked, whatever the command uses
        r = self.run_main("list", env={"UPDATE_ACTIONS_CACHE": "maybe"})
        self.assertEqual(r.code, 1)
        self.assertIn("Invalid value for cache: 'maybe'", r.err)

    def test_squashed_and_attached_options(self) -> None:
        wf = self.workflow("steps:\n  - uses: actions/checkout@v3\n")
        r = self.run_main("update", "-nlT1d", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("Would update file", r.out)
        self.assertEqual(wf.read_text(), "steps:\n  - uses: actions/checkout@v3\n")
        self.assertTrue(self.cache.exists())

    def test_double_dash_operand(self) -> None:
        odd = self.tmp / "-repo"
        self.workflow("- uses: actions/checkout@v1\n", repo=odd)
        cwd = Path.cwd()
        os.chdir(self.tmp)
        try:
            r = self.run_main("update", "--", "-repo")
        finally:
            os.chdir(cwd)
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("@v5", (odd / ".github" / "workflows" / "ci.yml").read_text())

    def test_runs_as_a_script(self) -> None:
        r = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.stdout, "update-actions 3.2.0\n")


class RewriteTest(Base):
    def test_update_rewrites_only_upgrades(self) -> None:
        text = (
            "jobs:\r\n"
            "  - uses: actions/checkout@v3.1.2\r\n"
            "  - uses: actions/cache/save@v3\r\n"
            "  - uses: 'actions/cache/restore@v2.1'\r\n"
            '  - uses: "Actions/Setup-Node@v4" # comment\r\n'
            "  - uses: actions/checkout@v99\r\n"
            "  - uses: actions/checkout@v4-beta\r\n"
            "  - uses: actions/checkout@v4.x\r\n"
            "  - uses: other/action@v1\r\n"
            "  - uses: actions/checkout@0123abc\r\n"
            "  - uses: ./.github/actions/local\r\n"
            "  - {uses: actions/cache@v1, with: {}}\r\n"
            "  # caf\xe9 \r\n"
            "  - uses: actions/checkoutx@v1"
        )
        wf = self.workflow("")
        wf.write_bytes(text.encode("utf-8") + b"\xff")
        wf.chmod(0o640)
        r = self.run_main("update", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        expected = (
            text.replace("checkout@v3.1.2", "checkout@v5")
            .replace("cache/save@v3", "cache/save@v4")
            .replace("cache/restore@v2.1", "cache/restore@v4")
            .replace("Setup-Node@v4", "Setup-Node@v6")
            .replace("cache@v1,", "cache@v4,")
        )
        self.assertEqual(wf.read_bytes(), expected.encode("utf-8") + b"\xff")
        self.assertEqual(stat.S_IMODE(wf.stat().st_mode), 0o640)
        self.assertIn("actions/cache/save v3 -> v4", r.out)
        self.assertIn("Actions/Setup-Node v4 -> v6", r.out)
        self.assertIn("Updated 5 action(s) in 1 file(s)", r.out)
        # Only the actions used in the files are looked up
        self.assertEqual(len(self.calls()), 3)
        self.assertFalse(self.cache.exists())

    def test_same_major_is_kept(self) -> None:
        wf = self.workflow("- uses: actions/checkout@v5.0.1\n")
        r = self.run_main("update", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(wf.read_text(), "- uses: actions/checkout@v5.0.1\n")
        self.assertIn("No updates required", r.out)

    def test_dry_run(self) -> None:
        wf = self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "--dry-run", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(wf.read_text(), "- uses: actions/checkout@v1\n")
        self.assertIn("Would update 1 action(s) in 1 file(s)", r.out)

    def test_composite_actions_and_files(self) -> None:
        self.workflow("- uses: actions/cache@v1\n", name="nested/deep.yaml")
        local = self.repo / ".github" / "actions" / "setup"
        local.mkdir(parents=True)
        (local / "action.yml").write_text("- uses: actions/checkout@v2\n")
        (local / "other.yml").write_text("- uses: actions/checkout@v2\n")
        (self.repo / "action.yaml").write_text("- uses: actions/cache@v1\n")
        (self.repo / "docker-compose.yml").write_text("- uses: actions/cache@v1\n")
        single = self.tmp / "single.yml"
        single.write_text("- uses: actions/setup-node@v1\n")
        r = self.run_main("update", str(single), str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("@v5", (local / "action.yml").read_text())
        self.assertIn("@v2", (local / "other.yml").read_text())
        self.assertIn("@v4", (self.repo / "action.yaml").read_text())
        self.assertIn("@v4", (self.repo / ".github/workflows/nested/deep.yaml").read_text())
        self.assertIn("@v1", (self.repo / "docker-compose.yml").read_text())
        self.assertIn("@v6", single.read_text())

    def test_no_files_and_no_tracked_actions(self) -> None:
        r = self.run_main("update", str(self.repo))
        self.assertEqual(r.code, 0)
        self.assertIn("No workflow files found", r.out)
        self.workflow("- uses: other/thing@v1\n")
        r = self.run_main("update", str(self.repo))
        self.assertIn("No tracked actions used", r.out)
        self.assertEqual(self.calls(), [])


class PathResolutionTest(Base):
    def test_root_with_action_yml_only(self) -> None:
        action_repo = self.tmp / "action-repo"
        action_repo.mkdir()
        (action_repo / "action.yml").write_text("- uses: actions/cache@v1\n")
        (action_repo / "other.yml").write_text("- uses: actions/cache@v1\n")
        r = self.run_main("update", str(action_repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("@v4", (action_repo / "action.yml").read_text())
        self.assertIn("@v1", (action_repo / "other.yml").read_text())

    def test_github_directories_without_git(self) -> None:
        wf = self.workflow("- uses: actions/checkout@v1\n")
        for start in (self.repo / ".github", self.repo / ".github" / "workflows"):
            with self.subTest(start=start):
                wf.write_text("- uses: actions/checkout@v1\n")
                r = self.run_main("update", "-v", str(start))
                self.assertEqual(r.code, 0, r.err)
                self.assertIn(f"Using repository root {self.repo}", r.err)
                self.assertEqual(wf.read_text(), "- uses: actions/checkout@v5\n")

    def test_github_directory_of_a_root_without_workflows(self) -> None:
        bare = self.tmp / "bare"
        (bare / ".github").mkdir(parents=True)
        r = self.run_main("update", str(bare / ".github"))
        self.assertEqual(r.code, 1)
        self.assertIn(f"Repository root '{bare}'", r.err)
        self.assertIn("has no .github/workflows or action.yml", r.err)

    def test_plain_directory_is_an_error(self) -> None:
        # A directory outside git never borrows a parent's workflows
        sub = self.repo / "docs"
        sub.mkdir()
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", str(sub))
        self.assertEqual(r.code, 1)
        self.assertIn("is not in a git repository", r.err)
        self.assertEqual(self.calls(), [])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_subdirectory_resolves_to_toplevel(self) -> None:
        self.git(self.repo, "init", "-q")
        wf = self.workflow("- uses: actions/checkout@v1\n")
        deep = self.repo / "src" / "app"
        deep.mkdir(parents=True)
        r = self.run_main("update", "-v", str(deep))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn(f"Using repository root {self.repo}", r.err)
        self.assertEqual(wf.read_text(), "- uses: actions/checkout@v5\n")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_worktree_subdirectory(self) -> None:
        self.git(self.repo, "init", "-q")
        self.workflow("- uses: actions/checkout@v1\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "init")
        worktree = self.tmp / "wt"
        self.git(self.repo, "worktree", "add", "-q", str(worktree))
        sub = worktree / "tools"
        sub.mkdir()
        r = self.run_main("update", str(sub))
        self.assertEqual(r.code, 0, r.err)
        wt_file = worktree / ".github" / "workflows" / "ci.yml"
        self.assertEqual(wt_file.read_text(), "- uses: actions/checkout@v5\n")
        main_file = self.repo / ".github" / "workflows" / "ci.yml"
        self.assertEqual(main_file.read_text(), "- uses: actions/checkout@v1\n")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_root_without_workflows_is_an_error(self) -> None:
        plain = self.tmp / "plain"
        (plain / "src").mkdir(parents=True)
        self.git(plain, "init", "-q")
        r = self.run_main("update", str(plain / "src"))
        self.assertEqual(r.code, 1)
        self.assertIn(f"Repository root '{plain}' (from '{plain / 'src'}')", r.err)

    def test_git_missing(self) -> None:
        sub = self.tmp / "sub"
        sub.mkdir()
        r = self.run_main("update", str(sub), env={"PATH": str(self.tmp / "empty-bin")})
        self.assertEqual(r.code, 1)
        self.assertIn("git is needed", r.err)

    def test_same_file_through_several_paths(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n")
        link = self.tmp / "link"
        link.symlink_to(self.repo)
        r = self.run_main(
            "update", str(self.repo), str(self.repo / ".github" / "workflows"), str(link)
        )
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(r.out.count("Updating file"), 1)
        self.assertIn("Updated 1 action(s) in 1 file(s)", r.out)

    def test_default_path(self) -> None:
        wf = self.workflow("- uses: actions/checkout@v1\n")
        cwd = Path.cwd()
        os.chdir(self.repo)
        try:
            r = self.run_main("update")
        finally:
            os.chdir(cwd)
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("@v5", wf.read_text())


class FetchTest(Base):
    def test_all_pages_and_numeric_max(self) -> None:
        self.serve(
            "actions/checkout",
            ["v9.0.0", "v2", "latest"],
            ["v3", "v1.2.3"],
            ["v10.1.0", "v10-rc", "10.5.0"],
        )
        r = self.run_main("fetch", "actions/checkout")
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("actions/checkout  new        v10", r.out)
        self.assertEqual(len(self.calls()), 3)

    def test_too_many_pages(self) -> None:
        self.serve("actions/checkout", *([["v1"]] * 3))
        with mock.patch.object(ua, "MAX_PAGES", 2):
            r = self.run_main("fetch", "actions/checkout")
        self.assertEqual(r.code, 1)
        self.assertIn("more than 2 pages of tags", r.err)

    def test_fetch_error_reported(self) -> None:
        self.serve("actions/checkout", 403)
        self.workflow("- uses: actions/checkout@v1\n- uses: actions/cache@v1\n")
        r = self.run_main("update", str(self.repo))
        self.assertEqual(r.code, 1)
        self.assertIn(
            "Warning: Could not fetch actions/checkout: HTTP 403: API rate limit exceeded", r.err
        )
        self.assertIn("set a GitHub token", r.err)
        self.assertIn("actions/cache v1 -> v4", r.out)

    def test_no_version_tags(self) -> None:
        self.serve("actions/checkout", ["latest", "release-1"])
        r = self.run_main("fetch", "actions/checkout")
        self.assertEqual(r.code, 1)
        self.assertIn("no version tags", r.err)

    def test_connection_error(self) -> None:
        r = self.run_main(
            "fetch", "actions/checkout", env={"UPDATE_ACTIONS_API_URL": "http://127.0.0.1:9"}
        )
        self.assertEqual(r.code, 1)
        self.assertIn("Could not fetch actions/checkout:", r.err)

    def test_next_page_url(self) -> None:
        link = '<https://x/a?page=2>; rel="next", <https://x/a?page=9>; rel="last"'
        self.assertEqual(ua.next_page_url(link), "https://x/a?page=2")
        self.assertEqual(ua.next_page_url('<https://x/a?page=1>; rel="prev"'), "")
        self.assertEqual(ua.next_page_url(""), "")


class CacheTest(Base):
    def test_cache_write_reuse_and_ttl(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-l", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        entry = json.loads(self.cache.read_text())["actions/checkout"]
        self.assertEqual(entry["version"], "v5")
        self.assertAlmostEqual(entry["fetched_at"], time.time(), delta=60)
        self.assertEqual(len(self.calls()), 1)

        # Fresh within the TTL: no API call
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-l", "-T", "12h", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(len(self.calls()), 1)

        # Expired: fetched again
        self.write_cache(
            {"actions/checkout": {"version": "v2", "fetched_at": int(time.time()) - 7200}}
        )
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-l", "--cache-ttl=1h", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(json.loads(self.cache.read_text())["actions/checkout"]["version"], "v5")

        # TTL 0: never expires
        self.write_cache({"actions/checkout": {"version": "v2", "fetched_at": 1}})
        self.run_main("update", "-l", "-T", "0", str(self.repo))
        self.assertEqual(len(self.calls()), 2)

    def test_stale_cache_never_downgrades(self) -> None:
        self.write_cache({"actions/checkout": "v4"})  # 1.x format
        wf = self.workflow("- uses: actions/checkout@v5\n- uses: actions/checkout@v3\n")
        r = self.run_main("update", "-l", "-v", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(
            wf.read_text(), "- uses: actions/checkout@v5\n- uses: actions/checkout@v4\n"
        )
        self.assertIn("newer than the latest known v4", r.err)
        self.assertEqual(self.calls(), [])

    def test_failed_fetch_falls_back_to_stale_cache(self) -> None:
        self.write_cache({"actions/checkout": {"version": "v4", "fetched_at": 1}})
        self.serve("actions/checkout", 500)
        wf = self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-l", "-T", "1d", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("keeping cached v4", r.err)
        self.assertEqual(wf.read_text(), "- uses: actions/checkout@v4\n")

    def test_no_cache_overrides_config(self) -> None:
        self.write_config("UPDATE_ACTIONS_CACHE=true\n")
        self.write_cache({"actions/checkout": "v2"})
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "--no-cache", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(json.loads(self.cache.read_text()), {"actions/checkout": "v2"})

    def test_unreadable_cache_is_ignored(self) -> None:
        self.cache.parent.mkdir(parents=True)
        self.cache.write_text("{not json")
        r = self.run_main("fetch", "actions/checkout")
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("Ignoring unreadable cache file", r.err)
        self.assertEqual(json.loads(self.cache.read_text())["actions/checkout"]["version"], "v5")

    def test_cache_file_setting(self) -> None:
        other = self.tmp / "elsewhere" / "cache.json"
        r = self.run_main("fetch", "actions/cache", env={"UPDATE_ACTIONS_CACHE_FILE": str(other)})
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("actions/cache", json.loads(other.read_text()))
        self.assertFalse(self.cache.exists())

    def test_list(self) -> None:
        now = int(time.time())
        self.write_cache(
            {
                "actions/checkout": {"version": "v5", "fetched_at": now},
                "actions/cache": {"version": "v4", "fetched_at": now - 86400},
                "actions/setup-node": "v6",
            }
        )
        r = self.run_main("list", "-T", "12h")
        self.assertEqual(r.code, 0, r.err)
        rows = {line.split()[0]: line for line in r.out.splitlines()[4:]}
        self.assertTrue(rows["actions/checkout"].endswith("fresh"))
        self.assertTrue(rows["actions/cache"].endswith("expired"))
        self.assertTrue(rows["actions/setup-node"].endswith("expired"))
        self.assertTrue(rows["webfactory/ssh-agent"].endswith("not cached"))
        self.assertIn("TTL: 12h", r.out)
        self.assertIn("TTL: never expires", self.run_main("list").out)
        self.assertEqual(self.calls(), [])


class FetchReportTest(Base):
    @staticmethod
    def report(stdout: str) -> dict[str, tuple[str, str]]:
        rows = {}
        for line in stdout.splitlines()[1:]:
            if not line.strip():
                break
            action, status, versions = line.split(None, 2)
            rows[action] = (status, versions)
        return rows

    def test_statuses_and_summary(self) -> None:
        self.serve("actions/download-artifact", ["v2"])
        self.write_cache(
            {
                "actions/checkout": {"version": "v3", "fetched_at": 1},
                "actions/cache": "v4",
                "actions/setup-node": {"version": "v9", "fetched_at": 1},
                "actions/upload-artifact": "v2",
                "zzz/other": {"version": "v1", "fetched_at": 5},
            }
        )
        r = self.run_main(
            "fetch",
            "actions/checkout",
            "ACTIONS/CACHE",
            "actions/setup-node",
            "actions/download-artifact",
            "actions/upload-artifact",
            "actions/setup-java",
        )
        self.assertEqual(r.code, 1)
        self.assertEqual(r.out.splitlines()[0].split(), ["ACTION", "STATUS", "VERSION"])
        self.assertEqual(
            self.report(r.out),
            {
                "actions/checkout": ("updated", "v3 -> v5"),
                "actions/cache": ("unchanged", "v4"),
                "actions/setup-node": ("lowered", "v9 -> v6"),
                "actions/download-artifact": ("new", "v2"),
                "actions/upload-artifact": ("failed", "v2 (kept)"),
                "actions/setup-java": ("failed", "-"),
            },
        )
        self.assertIn(
            "Fetched 6 action(s): 1 updated, 1 new, 1 unchanged, 1 lowered, 2 failed", r.out
        )
        self.assertNotIn("\033", r.out)
        data = json.loads(self.cache.read_text())
        self.assertEqual(data["actions/upload-artifact"], {"version": "v2", "fetched_at": 0})
        self.assertEqual(data["zzz/other"], {"version": "v1", "fetched_at": 5})
        self.assertEqual(data["actions/checkout"]["version"], "v5")

    def test_color_and_utf8(self) -> None:
        self.write_cache({"actions/checkout": "v3", "actions/cache": "v4"})
        with mock.patch.object(ua, "unicode_ok", return_value=True):
            r = self.run_main("fetch", "actions/checkout", "actions/cache", "--color", "always")
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("\033[1mACTION", r.out)
        self.assertIn("\033[0;32mupdated    v3 \u2192 v5\033[0m", r.out)
        self.assertIn("\033[2munchanged  v4\033[0m", r.out)
        self.assertIn("\033[0;32m\u2713 Fetched 2 action(s): 1 updated", r.out)

    def test_refresh_is_gone(self) -> None:
        r = self.run_main("refresh")
        self.assertEqual(r.code, 2)
        self.assertIn("invalid choice: 'refresh'", r.err)

    def test_fetch_all_tracked(self) -> None:
        r = self.run_main("fetch")
        self.assertEqual(r.code, 1)  # most fixtures are missing (404)
        self.assertEqual(len(self.calls()), 21)
        self.assertEqual(len(self.report(r.out)), 21)


class SettingsTest(Base):
    def test_config_file(self) -> None:
        (self.home / "secret").write_text("cfg-token\n")
        self.write_config(
            "# comment\n"
            "\n"
            "export UPDATE_ACTIONS_CACHE=yes\n"
            "UPDATE_ACTIONS_CACHE_TTL = '12h'\n"
            'UPDATE_ACTIONS_EXTRA="my-org/my-action, other/thing"\n'
            "FILE__GITHUB_PAT=~/secret\n"
            "UNKNOWN_KEY=1\n"
        )
        self.serve("my-org/my-action", ["v2"])
        self.workflow("- uses: my-org/my-action/sub@v1\n")
        r = self.run_main("update", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        self.assertIn("Warning: Unknown key 'UNKNOWN_KEY' on line 7", r.err)
        self.assertIn("my-org/my-action/sub v1 -> v2", r.out)
        self.assertEqual(self.calls()[0]["auth"], "Bearer cfg-token")
        self.assertIn("my-org/my-action", json.loads(self.cache.read_text()))
        r = self.run_main("list")
        self.assertIn("other/thing", r.out)
        self.assertIn("TTL: 12h", r.out)

    def test_config_errors_and_precedence(self) -> None:
        r = self.run_main("list", "-c", str(self.tmp / "missing.conf"))
        self.assertEqual(r.code, 1)
        self.assertIn("Config file not found", r.err)
        r = self.run_main("list", env={"UPDATE_ACTIONS_CONFIG": str(self.tmp / "missing.conf")})
        self.assertEqual(r.code, 1)
        bad = self.tmp / "bad.conf"
        bad.write_text("NOT A SETTING\n")
        r = self.run_main("list", "-c", str(bad))
        self.assertIn("Malformed line 1", r.err)
        self.write_config("UPDATE_ACTIONS_CACHE_TTL=1d\n")
        self.assertIn("TTL: 1d", self.run_main("list").out)
        r = self.run_main("list", env={"UPDATE_ACTIONS_CACHE_TTL": "30m"})
        self.assertIn("TTL: 30m", r.out)
        r = self.run_main("list", "-T", "90", env={"UPDATE_ACTIONS_CACHE_TTL": "30m"})
        self.assertIn("TTL: 90s", r.out)

    def test_cli_actions_replace_extra(self) -> None:
        r = self.run_main(
            "list", "-a", "a/b,c/d", "--action=e/f", env={"UPDATE_ACTIONS_EXTRA": "x/y"}
        )
        self.assertEqual(r.code, 0, r.err)
        for name in ("a/b", "c/d", "e/f"):
            self.assertIn(name, r.out)
        self.assertNotIn("x/y", r.out)

    def test_durations(self) -> None:
        cases = {"0": 0, "never": 0, "90": 90, "90s": 90, "30m": 1800, "12h": 43200, "1D": 86400}
        for text, seconds in cases.items():
            self.assertEqual(ua.parse_duration(text, "x"), seconds)
        for bad in ("", "-1", "1w", "1.5h", "h"):
            with self.assertRaises(ua.AppError):
                ua.parse_duration(bad, "x")
        self.assertEqual(ua.format_duration(0), "never expires")
        self.assertEqual(ua.format_duration(86400), "1d")
        self.assertEqual(ua.format_duration(5400), "90m")
        self.assertEqual(ua.format_duration(61), "61s")


class TokenTest(Base):
    def first_auth(self, *args: str, env: dict[str, str] | None = None, stdin: str = "") -> Any:
        r = self.run_main("fetch", "actions/checkout", *args, env=env, stdin=stdin)
        self.assertEqual(r.code, 0, r.err)
        self.assertNotIn("secret-", r.err)
        return self.calls()[-1]["auth"], r.err

    def test_precedence(self) -> None:
        pat_file = self.tmp / "pat"
        pat_file.write_text("secret-pat-file\n")
        self.write_config("GITHUB_PAT=secret-config\n")
        auth, _ = self.first_auth(env={"GITHUB_TOKEN": "secret-legacy"})
        self.assertEqual(auth, "Bearer secret-config")
        auth, _ = self.first_auth(env={"GITHUB_PAT": "secret-env", "GITHUB_TOKEN": "x"})
        self.assertEqual(auth, "Bearer secret-env")
        auth, _ = self.first_auth(env={"FILE__GITHUB_PAT": str(pat_file), "GITHUB_PAT": "x"})
        self.assertEqual(auth, "Bearer secret-pat-file")
        auth, _ = self.first_auth("-K", "-", stdin="secret-stdin\n", env={"GITHUB_PAT": "x"})
        self.assertEqual(auth, "Bearer secret-stdin")
        auth, err = self.first_auth("--token=secret-cli")
        self.assertEqual(auth, "Bearer secret-cli")
        self.assertIn("-t/--token exposes the token", err)

    def test_legacy_fallback_and_anonymous(self) -> None:
        legacy = self.tmp / "legacy"
        legacy.write_text("secret-legacy-file")
        auth, _ = self.first_auth(env={"FILE__GITHUB_TOKEN": str(legacy), "GITHUB_TOKEN": "y"})
        self.assertEqual(auth, "Bearer secret-legacy-file")
        auth, _ = self.first_auth(env={"GITHUB_TOKEN": "secret-legacy"})
        self.assertEqual(auth, "Bearer secret-legacy")
        auth, _ = self.first_auth()
        self.assertIsNone(auth)

    def test_token_file_errors(self) -> None:
        r = self.run_main("fetch", "-K", str(self.tmp / "nope"))
        self.assertEqual(r.code, 1)
        self.assertIn("Cannot read GitHub token file", r.err)
        empty = self.tmp / "empty"
        empty.write_text(" \n")
        r = self.run_main("fetch", "-K", str(empty))
        self.assertEqual(r.code, 1)
        self.assertIn("Empty GitHub token", r.err)
        self.assertEqual(self.calls(), [])

    def test_token_source_logged_not_token(self) -> None:
        _, err = self.first_auth("-v", env={"GITHUB_PAT": "secret-env"})
        self.assertIn("GitHub token from GITHUB_PAT (environment)", err)


class OutputTest(Base):
    def test_log_levels(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-n", str(self.repo))
        self.assertEqual(r.err, "")
        r = self.run_main("update", "-n", "-v", str(self.repo))
        self.assertIn("actions/checkout: v5 (GitHub)", r.err)
        self.assertNotIn("GET http", r.err)
        r = self.run_main("update", "-n", "-L", "debug", "-v", str(self.repo))
        self.assertIn("GET http", r.err)
        r = self.run_main("update", "-n", "-L", "error", "-t", "x", str(self.repo))
        self.assertEqual(r.err, "")
        r = self.run_main("update", "-n", str(self.repo), env={"UPDATE_ACTIONS_LOG_LEVEL": "info"})
        self.assertIn("(GitHub)", r.err)

    def test_no_progress_or_color_when_redirected(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", str(self.repo))
        self.assertNotIn("\r", r.err)
        self.assertNotIn("\033", r.out)
        self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-n", "--color", "always", str(self.repo))
        self.assertIn("\033[0;32m", r.out)
        r = self.run_main("update", "-n", str(self.repo), env={"UPDATE_ACTIONS_COLOR": "always"})
        self.assertIn("\033[0;32m", r.out)

    def test_progress_on_a_terminal_at_every_level(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n- uses: actions/cache@v1\n")
        for level in ("error", "warning", "info", "debug"):
            with self.subTest(level=level):
                err = TtyStringIO()
                r = self.run_main("update", "-n", "-L", level, str(self.repo), stderr=err)
                self.assertEqual(r.code, 0)
                self.assertIn("2/2 actions checked", r.err)
                self.assertIn("[====================] 100%", r.err)
                self.assertTrue(r.err.endswith("\r\033[K") or "\r\033[K" in r.err)

    def test_render_bar(self) -> None:
        self.assertEqual(ua.render_bar(0, False, 10), "[          ]")
        self.assertEqual(ua.render_bar(0.5, False, 10), "[=====>    ]")
        self.assertEqual(ua.render_bar(1, False, 10), "[==========]")
        self.assertEqual(ua.render_bar(2, False, 4), "[====]")
        self.assertEqual(ua.render_bar(0.5, True, 4), "\u2588\u2588\u2591\u2591")
        self.assertEqual(ua.render_bar(1.5, True, 2), "\u2588\u2588")

    def test_unicode_ok(self) -> None:
        real = load_script().unicode_ok
        stream = mock.Mock()
        for encoding, expected in (("utf-8", True), ("ascii", False), ("nope-enc", False)):
            stream.encoding = encoding
            self.assertEqual(real(stream), expected)

    def test_status_line_cut_and_threads(self) -> None:
        line = ua.StatusLine()
        line.tasks = {"actions checked": (5, 10)}
        self.assertLessEqual(len(line.render(20)), 19)
        progress = ua.Progress("items", 400)
        with mock.patch.object(ua, "STATUS", ua.StatusLine()):
            threads = [
                threading.Thread(target=lambda: [progress.advance() for _ in range(100)])
                for _ in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(progress.done, 400)

    def test_log_message_redraws_the_line(self) -> None:
        err = TtyStringIO()
        status = ua.StatusLine()
        with (
            mock.patch.object(ua, "STATUS", status),
            mock.patch.object(sys, "stderr", err),
        ):
            ua.configure_logging("warning")
            status.update("actions checked", 1, 2)
            ua.log.warning("something")
        text = err.getvalue()
        first = text.index("actions checked")
        warning = text.index("Warning: something")
        self.assertLess(first, warning)
        self.assertIn("\r\033[K", text[first:warning])
        self.assertIn("actions checked", text[warning:])


class ConfigReportTest(Base):
    @staticmethod
    def rows(out: str, section: str = "Settings") -> dict[str, tuple[str, str]]:
        """KEY -> (value, source) of a section of the report."""
        rows: dict[str, tuple[str, str]] = {}
        lines = out.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith(section))
        for line in lines[start + 1 :]:
            if not line.strip():
                break
            key, value, source = line.split(None, 2)
            rows[key] = (value, source)
        return rows

    def test_config_shows_every_setting_and_source(self) -> None:
        self.write_config("# comment\nUPDATE_ACTIONS_CACHE=true\n\nUPDATE_ACTIONS_CACHE_TTL=12h\n")
        r = self.run_main("config", "--color", "never", env={"UPDATE_ACTIONS_EXTRA": "a/b"})
        self.assertEqual(r.code, 0, r.err)
        self.assertTrue(r.out.startswith("update-actions 3.2.0\n"))
        self.assertIn(f"Config file: {self.config} (found)", r.out)
        rows = self.rows(r.out)
        self.assertEqual(len(rows), 7)
        self.assertEqual(
            rows["UPDATE_ACTIONS_CACHE"], ("true", "config file (update-actions.conf:2)")
        )
        self.assertEqual(
            rows["UPDATE_ACTIONS_CACHE_TTL"], ("12h", "config file (update-actions.conf:4)")
        )
        self.assertEqual(rows["UPDATE_ACTIONS_EXTRA"], ("a/b", "environment"))
        self.assertEqual(rows["UPDATE_ACTIONS_COLOR"], ("never", "command line (--color)"))
        self.assertEqual(rows["UPDATE_ACTIONS_LOG_LEVEL"], ("warning", "default"))
        self.assertEqual(rows["UPDATE_ACTIONS_CACHE_FILE"][0], str(self.cache))
        runtime = r.out.split("Runtime\n", 1)[1]
        for name in ("python", "git", "token", "cache", "actions"):
            self.assertIn(f"  {name}", runtime)
        self.assertIn("22 tracked (21 built-in, 1 extra)", runtime)
        self.assertIn("(not found)", runtime)
        self.assertEqual(self.calls(), [])

    def test_show_config_per_command(self) -> None:
        expected = {
            "update": {
                "CACHE",
                "CACHE_TTL",
                "CACHE_FILE",
                "EXTRA",
                "LOG_LEVEL",
                "COLOR",
                "API_URL",
            },
            "fetch": {"CACHE_FILE", "EXTRA", "LOG_LEVEL", "COLOR", "API_URL"},
            "list": {"CACHE_TTL", "CACHE_FILE", "EXTRA", "LOG_LEVEL", "COLOR"},
        }
        for command, keys in expected.items():
            with self.subTest(command=command):
                r = self.run_main(command, "--show-config")
                self.assertEqual(r.code, 0, r.err)
                self.assertIn(f"Settings ({command})", r.out)
                found = {key.removeprefix("UPDATE_ACTIONS_") for key in self.rows(r.out)}
                self.assertEqual(found, keys)
                self.assertEqual("  token" in r.out, command != "list")
                self.assertEqual("Paths" in r.out, command == "update")
        self.assertEqual(self.calls(), [])

    def test_show_config_changes_nothing(self) -> None:
        wf = self.workflow("- uses: actions/checkout@v1\n")
        r = self.run_main("update", "-l", "-T", "1d", "--show-config", str(self.repo))
        self.assertEqual(r.code, 0, r.err)
        rows = self.rows(r.out)
        self.assertEqual(rows["UPDATE_ACTIONS_CACHE"], ("true", "command line (-l/--cache)"))
        self.assertEqual(rows["UPDATE_ACTIONS_CACHE_TTL"], ("1d", "command line (-T/--cache-ttl)"))
        self.assertEqual(wf.read_text(), "- uses: actions/checkout@v1\n")
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.calls(), [])
        r = self.run_main("update", "--no-cache", "--show-config", str(self.repo))
        self.assertEqual(
            self.rows(r.out)["UPDATE_ACTIONS_CACHE"], ("false", "command line (--no-cache)")
        )

    def test_invalid_values_are_shown_not_fatal(self) -> None:
        self.write_config("UPDATE_ACTIONS_COLOR=pink\n")
        r = self.run_main(
            "config",
            env={"UPDATE_ACTIONS_CACHE_TTL": "5x", "UPDATE_ACTIONS_EXTRA": "bad"},
        )
        self.assertEqual(r.code, 0, r.err)
        rows = self.rows(r.out)
        self.assertEqual(rows["UPDATE_ACTIONS_CACHE_TTL"][0], "5x")
        self.assertIn(
            "environment; Invalid value for the cache TTL", rows["UPDATE_ACTIONS_CACHE_TTL"][1]
        )
        self.assertIn("Invalid action name: 'bad'", rows["UPDATE_ACTIONS_EXTRA"][1])
        self.assertIn(
            "config file (update-actions.conf:1); Invalid value: 'pink'",
            rows["UPDATE_ACTIONS_COLOR"][1],
        )
        self.assertIn("21 tracked (21 built-in, 0 extra)", r.out)

    def test_verbose_raises_log_level(self) -> None:
        r = self.run_main("list", "--show-config", "-v")
        self.assertEqual(
            self.rows(r.out)["UPDATE_ACTIONS_LOG_LEVEL"], ("info", "default, raised to info by -v")
        )
        r = self.run_main("list", "--show-config", "-v", "-L", "debug")
        self.assertEqual(
            self.rows(r.out)["UPDATE_ACTIONS_LOG_LEVEL"], ("debug", "command line (-L/--log-level)")
        )

    def test_token_source_never_the_token(self) -> None:
        pat = self.tmp / "pat"
        pat.write_text("secret-file")
        cases = [
            ({}, ("-t", "secret-cli"), "command line (-t/--token, deprecated)"),
            ({}, ("-K", "-"), "command line (-K/--token-file, stdin)"),
            ({}, ("-K", str(pat)), f"command line (-K/--token-file {pat} (readable))"),
            ({"FILE__GITHUB_PAT": str(self.tmp / "nope")}, (), "(not readable)"),
            ({"GITHUB_PAT": "secret-env"}, (), "environment (GITHUB_PAT)"),
            ({"GITHUB_TOKEN": "secret-legacy"}, (), "environment, fallback (GITHUB_TOKEN)"),
            ({}, (), "not set: the API is used anonymously"),
        ]
        for env, args, expected in cases:
            with self.subTest(expected=expected):
                r = self.run_main("fetch", "--show-config", *args, env=env)
                self.assertEqual(r.code, 0, r.err)
                self.assertIn(expected, r.out)
                self.assertNotIn("secret-", r.out + r.err)
        self.write_config("\nFILE__GITHUB_PAT=~/pat\n")
        (self.home / "pat").write_text("secret-cfg")
        r = self.run_main("config")
        self.assertIn(
            "config file (update-actions.conf:2, FILE__GITHUB_PAT): "
            f"{self.home / 'pat'} (readable)",
            r.out,
        )

    def test_paths_section(self) -> None:
        self.workflow("- uses: actions/checkout@v1\n")
        single = self.tmp / "one.yml"
        single.write_text("")
        plain = self.tmp / "plain"
        plain.mkdir()
        r = self.run_main(
            "update",
            "--show-config",
            str(self.repo),
            str(self.repo / ".github"),
            str(single),
            str(plain),
            str(self.tmp / "nope"),
            env={"PATH": str(self.tmp / "no-bin")},
        )
        self.assertEqual(r.code, 0, r.err)
        paths = r.out.split("Paths\n", 1)[1]
        self.assertIn(f"{self.repo}  ", paths)
        self.assertIn(f"{self.repo} (1 file)", paths)
        self.assertIn(f"{single}", paths)
        self.assertRegex(paths, rf"{single}\s+file")
        self.assertIn("git is needed", paths)
        self.assertIn("error: does not exist", paths)
        self.assertIn("git      not found", r.out)

    def test_config_errors_and_usage(self) -> None:
        r = self.run_main("config", "-c", str(self.tmp / "missing.conf"))
        self.assertEqual(r.code, 1)
        self.assertIn("Config file not found", r.err)
        self.write_config("UNKNOWN=1\n")
        r = self.run_main("config")
        self.assertEqual(r.code, 0)
        self.assertIn("Warning: Unknown key 'UNKNOWN' on line 1", r.err)
        for args in (("config", "-n"), ("config", "--show-config"), ("config", "x")):
            with self.subTest(args=args):
                self.assertEqual(self.run_main(*args).code, 2)
        self.assertIn("config", self.run_main("help").out)

    def test_colors(self) -> None:
        r = self.run_main(
            "config", env={"UPDATE_ACTIONS_CACHE_TTL": "5x", "UPDATE_ACTIONS_COLOR": "always"}
        )
        self.assertIn("\033[1mSettings\033[0m", r.out)
        self.assertIn("\033[0;34menvironment\033[0m", r.out)
        self.assertIn("\033[0;31menvironment; Invalid", r.out)
        self.assertNotIn("\033", self.run_main("config").out)


if __name__ == "__main__":
    unittest.main()
