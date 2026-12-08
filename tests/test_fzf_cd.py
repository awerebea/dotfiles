"""Tests for fzf_cd.py.

They run the script as a subprocess against scratch directories, with a fake
fzf first in PATH (it records what it was given and prints a chosen entry), so
nothing interactive is needed. Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "scripts" / ".local" / "bin"
SCRIPT = BIN / "fzf_cd.py"
VERSION = re.search(r'__version__ = "([^"]+)"', SCRIPT.read_text(encoding="utf-8"))[1]  # type: ignore[index]

# Fake fzf: saves its arguments, working directory and NUL separated input,
# then answers with $FAKE_FZF_PICK (or the exit code $FAKE_FZF_RC).
FAKE_FZF = """#!/bin/sh
printf '%s\\n' "$@" > "$FAKE_FZF_DIR/args"
pwd > "$FAKE_FZF_DIR/cwd"
cat > "$FAKE_FZF_DIR/input"
if [ -n "${FAKE_FZF_PICK-}" ]; then printf '%s\\0' "$FAKE_FZF_PICK"; fi
exit "${FAKE_FZF_RC:-0}"
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake_dir = self.root / "fake"
        self.fake_dir.mkdir()
        fzf = self.bin / "fzf"
        fzf.write_text(FAKE_FZF)
        fzf.chmod(0o755)
        (self.bin / "fzf-cd").symlink_to(SCRIPT)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "FAKE_FZF_DIR": str(self.fake_dir),
        }
        # A tree to pick from
        self.tree = self.root / "tree"
        for rel in (
            "a/b/c",
            ".hid/x",
            "node_modules/m",
            "build/dev",
            "build/other",
            "proj.git/hooks",
            "proj.git/objects",
            "x/.git/hooks",
            "deep/1/2/3/4/5/6",
        ):
            (self.tree / rel).mkdir(parents=True)

    def tearDown(self) -> None:
        self.td.cleanup()

    def run_py(self, *args: str, env: dict[str, str] | None = None, cwd: Path | None = None):
        full = dict(self.env)
        full.update(env or {})
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=full,
            cwd=cwd or self.root,
            timeout=60,
        )

    def select(self, *args: str, **kw):
        return self.run_py("select", *args, **kw)

    def fzf_input(self) -> list[str]:
        raw = (self.fake_dir / "input").read_bytes().decode()
        return [item for item in raw.split("\0") if item]


class TestCli(Base):
    def test_version_help(self) -> None:
        for argv in (
            ["--version"],
            ["version", "junk"],
            ["select", "--version"],
            ["init", "--version"],
        ):
            r = self.run_py(*argv)
            self.assertEqual((r.returncode, r.stdout), (0, f"fzf-cd {VERSION}\n"), argv)
        for argv in (["help", "junk"], ["-h"], ["select", "-h"]):
            r = self.run_py(*argv)
            self.assertEqual(r.returncode, 0, argv)
            self.assertIn("fzf-cd", r.stdout)
        self.assertIn("--include", self.run_py("select", "-h").stdout)

    def test_usage_errors_exit_2(self) -> None:
        for argv in (
            [],
            ["bogus"],
            ["select", "-r=x"],
            ["select", "--roo", "x"],
            ["select", "-r"],  # missing value, must not hang
            ["select", "-d", "0"],
            ["select", "-d", "x"],
            ["select", "--bogus"],
            ["select", "-L", "loud"],
            ["select", "--backend", "grep"],
            ["init"],
            ["init", "fish"],
        ):
            r = self.run_py(*argv)
            self.assertEqual(r.returncode, 2, (argv, r.stderr))

    def test_double_dash_makes_a_query(self) -> None:
        r = self.select("-r", str(self.tree), "--", "-weird", "q", env={"FAKE_FZF_PICK": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        args = (self.fake_dir / "args").read_text().split("\n")
        self.assertIn("--query=-weird q", args)


class TestSelect(Base):
    def test_candidates_exclude_defaults_and_add_self_entry_first(self) -> None:
        r = self.select("-r", str(self.tree), "--backend", "python")
        self.assertEqual(r.returncode, 0, r.stderr)
        items = self.fzf_input()
        self.assertEqual(items[0], ".")  # the line fzf selects when it opens
        self.assertNotIn(".", items[1:])
        names = set(items)
        for expected in ("a", "a/b", ".hid", "build/dev", "proj.git", "x", "deep/1"):
            self.assertIn(expected, names)
        for hidden in (".git", "node_modules", "node_modules/m", "proj.git/hooks", "x/.git"):
            self.assertNotIn(hidden, names)
        # fzf runs in the root and is NUL separated
        self.assertEqual((self.fake_dir / "cwd").read_text().strip(), str(self.tree))
        args = (self.fake_dir / "args").read_text().split("\n")
        self.assertIn("--read0", args)
        self.assertIn("--print0", args)

    def test_no_self_entry_when_root_is_cwd(self) -> None:
        r = self.select(cwd=self.tree, env={"FAKE_FZF_PICK": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(".", self.fzf_input())

    def test_empty_root_jumps_without_fzf(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        for backend in ("python", "auto"):
            r = self.select("-r", str(empty), "--backend", backend)
            self.assertEqual((r.returncode, r.stdout), (0, f"{empty}\n"), r.stderr)
            self.assertIn("No subdirectories", r.stderr)
        self.assertFalse((self.fake_dir / "input").exists())

    def test_everything_excluded_counts_as_empty(self) -> None:
        only = self.root / "only"
        (only / "node_modules" / "x").mkdir(parents=True)
        r = self.select("-r", str(only))
        self.assertEqual(r.stdout, f"{only}\n")
        self.assertFalse((self.fake_dir / "input").exists())

    def test_pick_prints_absolute_path(self) -> None:
        r = self.select("-r", str(self.tree), env={"FAKE_FZF_PICK": "a/b"})
        self.assertEqual((r.returncode, r.stdout), (0, f"{self.tree}/a/b\n"), r.stderr)
        r = self.select("-r", str(self.tree), env={"FAKE_FZF_PICK": "."})
        self.assertEqual(r.stdout, f"{self.tree}\n")

    def test_relative_root_gives_absolute_path(self) -> None:
        r = self.select("-r", "tree", env={"FAKE_FZF_PICK": "a"}, cwd=self.root)
        self.assertEqual(r.stdout, f"{self.tree}/a\n", r.stderr)

    def test_tilde_root(self) -> None:
        (self.home / "proj" / "sub").mkdir(parents=True)
        r = self.select("-r", "~/proj", env={"FAKE_FZF_PICK": "sub"})
        self.assertEqual(r.stdout, f"{self.home}/proj/sub\n", r.stderr)

    def test_cancel_and_no_match_print_nothing(self) -> None:
        for rc in ("130", "1"):
            r = self.select("-r", str(self.tree), env={"FAKE_FZF_RC": rc})
            self.assertEqual((r.returncode, r.stdout), (0, ""), (rc, r.stderr))

    def test_fzf_error(self) -> None:
        r = self.select("-r", str(self.tree), env={"FAKE_FZF_RC": "2"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("fzf failed", r.stderr)

    def test_fzf_missing(self) -> None:
        (self.bin / "fzf").unlink()
        env = {"PATH": f"{self.bin}:/usr/bin:/bin"}
        if shutil.which("fzf", path=env["PATH"]):
            self.skipTest("fzf is installed in a system directory")
        r = self.select("-r", str(self.tree), env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("fzf is not installed", r.stderr)

    def test_query_and_depth(self) -> None:
        r = self.select("-r", str(self.tree), "-d", "2", "my", "query", env={"FAKE_FZF_PICK": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--query=my query", (self.fake_dir / "args").read_text().split("\n"))
        items = self.fzf_input()
        self.assertIn("a/b", items)
        self.assertNotIn("a/b/c", items)
        self.assertNotIn("deep/1/2", items)

    def test_exclude_and_include(self) -> None:
        r = self.select(
            "-r", str(self.tree), "-e", "build", "-i", "build/dev", "--backend", "python"
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        # -i build/dev removes only an exclusion that build/dev matches, not "build"
        self.assertNotIn("build", self.fzf_input())
        r = self.select("-r", str(self.tree), "-e", "build", "-i", "build", "--backend", "python")
        self.assertIn("build/dev", self.fzf_input())
        r = self.select("-r", str(self.tree), "-i", "*.git/*", "--backend", "python")
        items = self.fzf_input()
        self.assertIn("proj.git/hooks", items)
        self.assertNotIn("x/.git", items)  # .git itself is still excluded
        r = self.select("-r", str(self.tree), "-i", ".git", "--backend", "python")
        self.assertIn("x/.git", self.fzf_input())
        # a slash pattern is anchored at the root, as in fd: x/.git/hooks is not
        # matched by *.git/hooks
        self.assertIn("x/.git/hooks", self.fzf_input())
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_exclude_dash_value_attached(self) -> None:
        r = self.select("-r", str(self.tree), "--exclude=-odd", "-e-odd2")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_errors(self) -> None:
        r = self.select("-r", str(self.root / "nope"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("Not a directory", r.stderr)
        r = self.select("-r", str(self.tree / "a" / ".." / "missing"))
        self.assertEqual(r.returncode, 1)
        r = self.select("--backend", "fd", env={"PATH": f"{self.bin}:/usr/bin:/bin"})
        if not shutil.which("fd", path=f"{self.bin}:/usr/bin:/bin"):
            self.assertEqual(r.returncode, 1)
            self.assertIn("fd is not installed", r.stderr)

    def test_symlinked_dirs_followed_and_loops_survive(self) -> None:
        (self.tree / "link_a").symlink_to(self.tree / "a")
        (self.tree / "a" / "b" / "back").symlink_to(self.tree)
        r = self.select("-r", str(self.tree), "--backend", "python")
        self.assertEqual(r.returncode, 0, r.stderr)
        items = self.fzf_input()
        self.assertIn("link_a/b", items)
        self.assertNotIn("a/b/back", items)  # a link back to an ancestor is not entered

    def test_unreadable_dir_skipped(self) -> None:
        locked = self.tree / "locked"
        locked.mkdir()
        (locked / "inner").mkdir()
        locked.chmod(0)
        try:
            r = self.select("-r", str(self.tree), "--backend", "python")
        finally:
            locked.chmod(0o755)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("locked", self.fzf_input())
        self.assertNotIn("locked/inner", self.fzf_input())

    @unittest.skipUnless(shutil.which("fd"), "fd is required")
    def test_backends_agree(self) -> None:
        (self.tree / "link_a").symlink_to(self.tree / "a")
        cases = (
            [],
            ["-d", "2"],
            ["-e", "build"],
            ["-e", "build", "-i", "build"],
            ["-e", "build/dev"],
            ["-e", "a/b"],
            ["-i", "*.git/*"],
            ["-i", "*.git/h*"],
            ["-i", ".git"],
            ["-i", ".git", "-e", "**/hooks"],
            ["-i", ".git", "-e", "x/.git/h?oks"],
            ["-e", "[ab]"],
        )
        for extra in cases:
            results = []
            for backend in ("fd", "python"):
                r = self.select("-r", str(self.tree), "--backend", backend, *extra)
                self.assertEqual(r.returncode, 0, (backend, extra, r.stderr))
                results.append(sorted(self.fzf_input()))
            self.assertEqual(results[0], results[1], extra)

    @unittest.skipUnless(shutil.which("fd"), "fd is required")
    def test_fd_is_default_backend(self) -> None:
        r = self.select("-r", str(self.tree), "-L", "info")
        self.assertIn("Candidates from:", r.stderr)
        self.assertNotIn("built-in walk", r.stderr)


class TestSettings(Base):
    def test_precedence(self) -> None:
        conf = self.root / "c.conf"
        conf.write_text(f"FZF_CD_ROOT={self.tree}\nFZF_CD_DEPTH=1\nBOGUS=1\n")
        r = self.select("-c", str(conf), "--backend", "python")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unknown key 'BOGUS'", r.stderr)
        self.assertIn("a", self.fzf_input())
        self.assertNotIn("a/b", self.fzf_input())  # depth 1 from the config
        r = self.select("-c", str(conf), "--backend", "python", env={"FZF_CD_DEPTH": "2"})
        self.assertIn("a/b", self.fzf_input())  # env over config
        r = self.select(
            "-c", str(conf), "-d", "1", "--backend", "python", env={"FZF_CD_DEPTH": "2"}
        )
        self.assertNotIn("a/b", self.fzf_input())  # command line over env
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_bad_env_and_config(self) -> None:
        r = self.select(env={"FZF_CD_DEPTH": "deep"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("FZF_CD_DEPTH", r.stderr)
        r = self.select(env={"FZF_CD_LOG_LEVEL": "loud"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("FZF_CD_LOG_LEVEL", r.stderr)
        r = self.select("-c", str(self.root / "missing.conf"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("Config file not found", r.stderr)

    def test_path_argument_is_the_root(self) -> None:
        def run(*args: str, cwd: Path, env: dict[str, str] | None = None):
            env = {"FAKE_FZF_PICK": ".", "PWD": str(cwd), **(env or {})}
            r = self.select(*args, cwd=cwd, env=env)
            query = (self.fake_dir / "args").read_text().split("\n")
            return r, [a for a in query if a.startswith("--query=")]

        deep = self.tree / "a" / "b"
        (self.home / "proj" / "sub").mkdir(parents=True)
        for word, root in (
            (str(self.tree), self.tree),
            ("..", self.tree / "a"),
            ("../..", self.tree),
            ("../../", self.tree),
            ("../../../tree/build", self.tree / "build"),
            ("./c/..", deep),
            ("~", self.home),
            ("~/proj", self.home / "proj"),
        ):
            r, query = run(word, cwd=deep)
            self.assertEqual(r.returncode, 0, (word, r.stderr))
            if root != deep:  # the current directory gets no "." entry
                self.assertEqual(r.stdout, f"{root}\n", word)
            self.assertEqual(query, ["--query="], word)
        # the remaining words are the query
        r, query = run("..", "my", "query", cwd=deep)
        self.assertEqual((r.stdout, query), (f"{self.tree}/a\n", ["--query=my query"]), r.stderr)
        # a path argument wins over the environment
        r, query = run("..", cwd=deep, env={"FZF_CD_ROOT": str(self.tree)})
        self.assertEqual(r.stdout, f"{self.tree}/a\n", r.stderr)

    def test_other_words_stay_a_query(self) -> None:
        for words in (["a/b"], [".hid"], ["..x"], ["build/"], ["'/src"], ["x", "/tmp"]):
            r = self.select(*words, cwd=self.tree, env={"FAKE_FZF_PICK": ""})
            self.assertEqual(r.returncode, 0, (words, r.stderr))
            args = (self.fake_dir / "args").read_text().split("\n")
            self.assertIn(f"--query={' '.join(words)}", args)
            self.assertEqual((self.fake_dir / "cwd").read_text().strip(), str(self.tree), words)
        # with -r nothing is reinterpreted
        r = self.select("-r", str(self.tree), "/src", env={"FAKE_FZF_PICK": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--query=/src", (self.fake_dir / "args").read_text().split("\n"))

    def test_missing_path_argument_is_an_error(self) -> None:
        for word in ("/no/such/dir", "./nope", "../nope"):
            r = self.select(word, cwd=self.tree)
            self.assertEqual((r.returncode, r.stdout), (1, ""), word)
            self.assertIn(f"Not a directory: {word}", r.stderr)
        self.assertFalse((self.fake_dir / "args").exists())

    def test_parent_follows_the_symlink_used_to_get_here(self) -> None:
        link = self.root / "via"
        link.symlink_to(self.tree / "a")
        env = {"PWD": str(link), "FAKE_FZF_PICK": "."}
        r = self.select("..", cwd=link, env=env)
        self.assertEqual(r.stdout, f"{self.root}\n", r.stderr)  # as cd .. would
        # a stale $PWD is ignored
        env["PWD"] = str(self.home)
        r = self.select("..", cwd=link, env=env)
        self.assertEqual(r.stdout, f"{self.tree}\n", r.stderr)

    def test_self_entry_position(self) -> None:
        def items(*args: str, env: dict[str, str] | None = None) -> list[str]:
            r = self.select("-r", str(self.tree), *args, env={"FAKE_FZF_PICK": "", **(env or {})})
            self.assertEqual(r.returncode, 0, r.stderr)
            return self.fzf_input()

        first = items()  # first is the default
        self.assertEqual((first[0], first.count(".")), (".", 1))
        self.assertEqual(items("--self", "first"), first)
        last = items("--self", "last")
        self.assertEqual((last[-1], last.count(".")), (".", 1))
        self.assertEqual(last[:-1], first[1:])  # the same candidates, same order
        self.assertNotIn(".", items("--self", "none"))
        self.assertEqual(items(env={"FZF_CD_SELF": "last"})[-1], ".")  # env
        self.assertEqual(items("--self", "first", env={"FZF_CD_SELF": "none"})[0], ".")  # cli
        conf = self.root / "c.conf"
        conf.write_text("FZF_CD_SELF=last\n")
        self.assertEqual(items("-c", str(conf))[-1], ".")  # config file
        self.assertEqual(items("-c", str(conf), env={"FZF_CD_SELF": "none"}).count("."), 0)
        # the root being the current directory never gets an entry
        r = self.select("--self", "first", cwd=self.tree, env={"FAKE_FZF_PICK": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(".", self.fzf_input())
        # an invalid value is a usage error on the command line, an error elsewhere
        self.assertEqual(self.select("--self", "middle").returncode, 2)
        r = self.select("-r", str(self.tree), env={"FZF_CD_SELF": "middle"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("FZF_CD_SELF", r.stderr)

    def test_cycle_setting(self) -> None:
        def passed(*args: str, env: dict[str, str] | None = None) -> bool:
            r = self.select("-r", str(self.tree), *args, env={"FAKE_FZF_PICK": "", **(env or {})})
            self.assertEqual(r.returncode, 0, r.stderr)
            return "--cycle" in (self.fake_dir / "args").read_text().split("\n")

        self.assertFalse(passed())  # off by default
        self.assertTrue(passed("--cycle"))
        self.assertTrue(passed(env={"FZF_CD_CYCLE": "yes"}))
        self.assertFalse(passed(env={"FZF_CD_CYCLE": "0"}))
        self.assertFalse(passed("--no-cycle", env={"FZF_CD_CYCLE": "1"}))  # cli over env
        self.assertTrue(passed("--no-cycle", "--cycle"))  # the last one wins
        self.assertFalse(passed("--cycle", "--no-cycle"))
        conf = self.root / "c.conf"
        conf.write_text("FZF_CD_CYCLE=on\n")
        self.assertTrue(passed("-c", str(conf)))  # config file
        self.assertFalse(passed("-c", str(conf), env={"FZF_CD_CYCLE": "off"}))  # env over config
        r = self.select("-r", str(self.tree), env={"FZF_CD_CYCLE": "maybe"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("FZF_CD_CYCLE", r.stderr)

    def test_log_levels(self) -> None:
        env = {"FAKE_FZF_PICK": ""}
        quiet = self.select("-r", str(self.tree), env=env)
        self.assertEqual(quiet.stderr, "")
        info = self.select("-r", str(self.tree), "-L", "info", env=env)
        self.assertIn("Root:", info.stderr)
        self.assertNotIn("[fzf]", info.stderr)
        verbose = self.select("-r", str(self.tree), "-v", env=env)
        self.assertIn("Root:", verbose.stderr)
        debug = self.select("-r", str(self.tree), "-L", "debug", "-v", env=env)
        self.assertIn("[fzf]", debug.stderr)
        error = self.select("-r", str(self.root / "empty-not-there"), "-L", "error")
        self.assertIn("Error:", error.stderr)


class TestInit(Base):
    def shell(self, name: str, script: str, **kw):
        return subprocess.run(
            [name, "-c", script],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**self.env, **kw.get("env", {})},
            cwd=kw.get("cwd", self.root),
            timeout=60,
        )

    def test_init_output(self) -> None:
        for shell in ("bash", "zsh"):
            r = self.run_py("init", shell)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.startswith("cdf() {"))
            self.assertIn("command fzf-cd select --cycle", r.stdout)

    def test_function_changes_directory(self) -> None:
        for shell in ("bash", "zsh"):
            if not shutil.which(shell):
                continue
            script = f'eval "$(fzf-cd init {shell})"; cdf -r {self.tree}; pwd'
            r = self.shell(shell, script, env={"FAKE_FZF_PICK": "a/b"})
            self.assertEqual(r.stdout.strip(), f"{self.tree}/a/b", (shell, r.stderr))
            # cancelled: stays where it is
            r = self.shell(shell, script, env={"FAKE_FZF_RC": "130"})
            self.assertEqual(r.stdout.strip(), str(self.root), shell)
            # empty root: jumps without fzf
            empty = self.root / "empty"
            empty.mkdir(exist_ok=True)
            r = self.shell(shell, f'eval "$(fzf-cd init {shell})"; cdf -r {empty}; pwd')
            self.assertEqual(r.stdout.strip(), str(empty), shell)

    def test_function_cycles_by_default(self) -> None:
        for shell in ("bash", "zsh"):
            if not shutil.which(shell):
                continue
            prefix = f'eval "$(fzf-cd init {shell})"; '
            args_file = self.fake_dir / "args"
            self.shell(shell, prefix + f"cdf -r {self.tree}", env={"FAKE_FZF_PICK": ""})
            self.assertIn("--cycle", args_file.read_text().split("\n"), shell)
            self.shell(shell, prefix + f"cdf --no-cycle -r {self.tree}", env={"FAKE_FZF_PICK": ""})
            self.assertNotIn("--cycle", args_file.read_text().split("\n"), shell)

    def test_function_shows_help_and_errors(self) -> None:
        for shell in ("bash", "zsh"):
            if not shutil.which(shell):
                continue
            prefix = f'eval "$(fzf-cd init {shell})"; '
            r = self.shell(shell, prefix + "cdf --version; pwd")
            self.assertEqual(r.stdout.splitlines(), [f"fzf-cd {VERSION}", str(self.root)], shell)
            r = self.shell(shell, prefix + "cdf -r /nonexistent; echo rc=$?; pwd")
            self.assertIn("rc=1", r.stdout)
            self.assertIn("Not a directory", r.stderr)


if __name__ == "__main__":
    unittest.main()
