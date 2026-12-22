"""Tests for claude_session.py.

They run the script as a subprocess against a scratch HOME and Claude config
directory, with fake fzf, claude and tmux first in PATH, so the real sessions
are never touched and no Claude Code is needed. The picker and the prompts run
in a pseudo-terminal, where the fake fzf gives scripted answers. Run from the
repository root:

    python3 -m unittest discover -s tests -v
"""

import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "scripts" / ".local" / "bin"
SCRIPT = BIN / "claude_session.py"
VERSION = re.search(r'__version__ = "([^"]+)"', SCRIPT.read_text(encoding="utf-8"))[1]  # type: ignore[index]
UTF8 = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
ANSI = re.compile(r"\033\[[0-9;]*m")

# Session IDs that differ in their first 8 characters, the shortest prefix
ONE = "11111111-aaaa-4000-8000-000000000001"
TWO = "22222222-aaaa-4000-8000-000000000002"
THREE = "33333333-aaaa-4000-8000-000000000003"

# Fake fzf: tells its version ($FAKE_FZF_VERSION), or saves the arguments (NUL separated) and input of its Nth run, then
# prints $FAKE_DIR/fzf.N.answer and exits with the code in fzf.N.rc. A run
# without an answer is cancelled, so an unexpected picker cannot loop.
FAKE_FZF = """#!/bin/sh
if [ "$1" = --version ]; then echo "${FAKE_FZF_VERSION:-0.76.0} (fake)"; exit 0; fi
n=$(( $(cat "$FAKE_DIR/fzf.count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$FAKE_DIR/fzf.count"
printf '%s\\0' "$@" > "$FAKE_DIR/fzf.$n.args"
cat > "$FAKE_DIR/fzf.$n.input"
[ -f "$FAKE_DIR/fzf.$n.answer" ] || exit 130
cat "$FAKE_DIR/fzf.$n.answer"
exit "$(cat "$FAKE_DIR/fzf.$n.rc" 2>/dev/null || echo 0)"
"""

# Fake claude and tmux: record the working directory and the arguments
FAKE_COMMAND = """#!/bin/sh
{ pwd; printf '%s\\n' "$@"; } > "$FAKE_DIR/${0##*/}.run"
exit "${FAKE_RC:-0}"
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name).resolve()
        self.bin = self.root / "bin"
        self.fake_dir = self.root / "fake"
        self.home = self.root / "home"
        self.claude_dir = self.home / ".claude"
        self.projects = self.claude_dir / "projects"
        self.live_dir = self.claude_dir / "sessions"
        for path in (self.bin, self.fake_dir, self.projects, self.live_dir):
            path.mkdir(parents=True)
        for name, body in (
            ("fzf", FAKE_FZF),
            ("claude", FAKE_COMMAND),
            ("tmux", FAKE_COMMAND),
        ):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.registry = self.claude_dir / "session-registry.json"
        self.temp_root = self.home / "tmp" / f"claude-{os.getuid()}"
        self.config = self.home / ".config" / "claude-session" / "claude-session.conf"
        # Nothing is inherited: no CLAUDE_*, NO_COLOR or TMUX of the caller
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "LC_ALL": UTF8,
            "TERM": "xterm-256color",
            "FAKE_DIR": str(self.fake_dir),
            # Claude Code's temporary files, which purge deletes some of
            "CLAUDE_CODE_TMPDIR": str(self.home / "tmp"),
        }

    def run_py(
        self, *args: str, stdin: str = "", cwd: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run without a terminal: no picker, no colors."""
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            capture_output=True,
            encoding="utf-8",
            input=stdin,
            env={**self.env, **env},
            cwd=cwd or self.root,
            timeout=60,
        )

    def ok(self, *args: str, **kw) -> str:
        r = self.run_py(*args, **kw)
        self.assertEqual(r.returncode, 0, (args, r.stderr))
        return r.stdout

    def run_tty(
        self,
        *args: str,
        keys: tuple[str, ...] = (),
        width: int = 200,
        **env: str,
    ) -> tuple[int, str, str]:
        """Run with stdin and stderr on a terminal; return (exit code, stdout,
        terminal output). Each of `keys` answers the next '(y|N): ' prompt;
        sent earlier it would be dropped, as the script flushes its input."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, width, 0, 0))
        with tempfile.TemporaryFile() as out:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(SCRIPT), *args],
                stdin=slave,
                stdout=out,
                stderr=slave,
                env={**self.env, **env},
                cwd=self.root,
                start_new_session=True,
            )
            os.close(slave)
            screen = b""
            answered = 0
            deadline = time.monotonic() + 60
            try:
                while time.monotonic() < deadline:
                    if not select.select([master], [], [], 0.2)[0]:
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        data = os.read(master, 65536)
                    except OSError:  # Linux reports the closed terminal so
                        break
                    if not data:
                        break
                    screen += data
                    plain = ANSI.sub("", screen.decode(errors="replace"))
                    prompts = len(re.findall(r"\([yY]\|[nN]\): ", plain))
                    if answered < min(prompts, len(keys)):
                        # Let it switch the terminal to single key input
                        time.sleep(0.2)
                        os.write(master, keys[answered].encode())
                        answered += 1
                code = proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                os.close(master)
            self.assertEqual(answered, len(keys), screen)
            out.seek(0)
            text = screen.decode(errors="replace").replace("\r\n", "\n")
            return code, out.read().decode(), text

    # Session data

    def workdir(self, name: str) -> Path:
        path = self.home / name
        path.mkdir(exist_ok=True)
        return path

    def transcript(
        self, session_id: str, *titles: str, cwd: str = "work", created: int = 1, **kw
    ) -> Path:
        """A transcript in ~/<cwd> started on 2026-01-<created>, named by each
        of `titles` in turn, optionally with `prompt` and `ai_title`."""
        folder = self.projects / f"-{cwd}"
        folder.mkdir(exist_ok=True)
        records: list[dict] = [
            {
                "type": "user",
                "cwd": str(self.workdir(cwd)),
                "sessionId": session_id,
                "timestamp": f"2026-01-{created:02}T10:00:00.000Z",
                "gitBranch": "main",
                "version": "2.0.0",
                "message": {"role": "user", "content": kw.get("prompt", "hello")},
            }
        ]
        if "ai_title" in kw:
            records.append({"type": "ai-title", "aiTitle": kw["ai_title"]})
        records += [self.title_record(session_id, title) for title in titles]
        path = folder / f"{session_id}.jsonl"
        path.write_text(
            "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)
        )
        # Last active a day apart, the later created the later
        stamp = time.time() - (40 - created) * 86400
        os.utime(path, (stamp, stamp))
        return path

    @staticmethod
    def title_record(session_id: str, title: str) -> dict[str, str]:
        return {"type": "custom-title", "customTitle": title, "sessionId": session_id}

    def three_sessions(self) -> None:
        """beta (newest), alpha (oldest) and gamma, registered."""
        self.transcript(ONE, "alpha", cwd="work", created=1)
        self.transcript(TWO, "beta", cwd="other", created=9)
        self.transcript(THREE, "gamma", cwd="apps", created=5)
        self.ok("sync")

    def open_session(
        self, session_id: str, name: str = "", pid: int | None = None, tmux: str = ""
    ) -> Path:
        """Mark a session as open in process `pid`, by default this one."""
        path = self.live_dir / f"{session_id}.json"
        data = {
            "pid": pid or os.getpid(),
            "sessionId": session_id,
            "cwd": str(self.workdir("work")),
            "name": name or "derived name",
            "nameSource": "user" if name else "derived",
            "updatedAt": int(time.time() * 1000),
            "startedAt": int(time.time() * 1000) - 60_000,
        }
        if tmux:
            data["tmux"] = tmux
        path.write_text(json.dumps(data))
        return path

    def fake_claude_process(self) -> subprocess.Popen[bytes]:
        """A process that looks like Claude Code in ps, reaped when it ends."""
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(60)", "claude"]
        )
        # A zombie would still count as alive
        reaper = threading.Thread(target=proc.wait)
        reaper.start()
        self.addCleanup(reaper.join)
        self.addCleanup(proc.kill)
        return proc

    def data(self) -> dict:
        return json.loads(self.registry.read_text(encoding="utf-8"))

    def names(self) -> dict[str, str]:
        return {i: e["name"] for i, e in self.data()["sessions"].items()}

    def titles(self, transcript: Path) -> list[str]:
        records = [json.loads(line) for line in transcript.read_text().splitlines()]
        return [r["customTitle"] for r in records if r["type"] == "custom-title"]

    def listed(self, *args: str, **env: str) -> list[str]:
        """First column of `list`: [name] or (short ID)."""
        return [line.split()[0] for line in self.ok("list", *args, **env).splitlines()]

    # Fake commands

    def answer(self, *answers: str | int) -> None:
        """Script the next fzf runs: what they print, or the exit code."""
        for n, answer in enumerate(answers, start=1):
            rc, text = (answer, "") if isinstance(answer, int) else (0, answer)
            (self.fake_dir / f"fzf.{n}.answer").write_text(text)
            (self.fake_dir / f"fzf.{n}.rc").write_text(str(rc))

    @staticmethod
    def pick(*session_ids: str, key: str = "", action: str = "") -> str:
        """What fzf prints: the query, the --expect key, print() text, lines."""
        return "\n".join(["", key, *([action] if action else []), *session_ids, ""])

    def fzf_runs(self) -> int:
        count = self.fake_dir / "fzf.count"
        return int(count.read_text()) if count.exists() else 0

    def fzf_args(self, run: int = 1) -> list[str]:
        return (self.fake_dir / f"fzf.{run}.args").read_text("utf-8").split("\0")[:-1]

    def fzf_header(self, run: int = 1) -> str:
        return next(
            arg.removeprefix("--header=")
            for arg in self.fzf_args(run)
            if arg.startswith("--header=")
        )

    def fzf_ids(self, run: int = 1) -> list[str]:
        text = (self.fake_dir / f"fzf.{run}.input").read_text("utf-8")
        return [line.split("\t")[0] for line in text.splitlines()]

    def ran(self, command: str) -> list[str] | None:
        """[working directory, *arguments] of a fake command, None if not run."""
        path = self.fake_dir / f"{command}.run"
        return path.read_text().splitlines() if path.exists() else None


class TestCli(Base):
    def test_version_and_help(self) -> None:
        for argv in (["version", "junk"], ["--version"], ["list", "--version"]):
            self.assertEqual(self.ok(*argv), f"claude-session {VERSION}\n", argv)
        for argv in (["help", "junk"], ["-h"], ["resume", "-h"], ["fork", "-h"]):
            self.assertIn(f"claude-session {VERSION}", self.ok(*argv), argv)

    def test_usage_errors_exit_2(self) -> None:
        for argv in (
            ["bogus"],
            ["list", "--bogus"],
            ["list", "-s=name"],
            ["list", "-aR=x"],
            ["list", "--so", "name"],
            ["list", "-s"],
            ["list", "-s", "size"],
            ["list", "-a", "-u"],
            ["list", "-C", "default"],
            ["-L", "loud", "list"],
            ["rename", "only-old"],
            ["remove"],
            ["fork"],
            ["completion", "fish"],
        ):
            r = self.run_py(*argv)
            self.assertEqual(r.returncode, 2, (argv, r.stderr))

    def test_without_command_runs_manage(self) -> None:
        self.three_sessions()
        for argv in ([], ["-C", "never"], ["--", "--model", "opus"]):
            r = self.run_py(*argv)
            self.assertEqual(r.returncode, 1, (argv, r.stderr))
            self.assertIn("NAME is required", r.stderr)

    def test_manage_options_without_command(self) -> None:
        self.three_sessions()
        for argv in (
            ["-i", "fullscreen"],
            ["-ai", "fullscreen"],
            ["-aifullscreen"],
            ["--info-mode", "fullscreen"],
            ["--info-mode=fullscreen"],
            ["-C", "never", "-a", "-i", "fullscreen"],
            ["-r", str(self.registry), "-i", "fullscreen", "--", "--model", "x"],
        ):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            code, _, screen = self.run_tty(*argv)
            self.assertEqual(code, 0, (argv, screen))  # the picker, cancelled
            self.assertIn("Manage Claude Sessions", self.fzf_header(), argv)
            self.assertIn("--preview-window=up,99%,wrap,hidden", self.fzf_args())
        # A value that looks like a command is still a value
        r = self.run_py("-s", "name")
        self.assertEqual(r.returncode, 1, r.stderr)  # not a usage error
        self.assertIn("NAME is required", r.stderr)
        # Before a command, only the program's own options
        self.assertIn("[alpha]", self.ok("-C", "never", "list"))
        self.assertEqual(self.run_py("-s", "name", "list").returncode, 2)

    def test_program_help_without_command(self) -> None:
        for argv in (["-h"], ["-a", "--help"], ["-v", "-h"]):
            out = self.ok(*argv)
            self.assertIn("COMMAND", out, argv)
            self.assertNotIn("--info-mode", out, argv)
        self.assertEqual(self.ok("-a", "--version"), f"claude-session {VERSION}\n")

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_zsh_completion_parses(self) -> None:
        script = self.root / "_claude-session"
        script.write_text(self.ok("completion", "zsh"))
        r = subprocess.run(["zsh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


class TestSettings(Base):
    def setUp(self) -> None:
        super().setUp()
        self.three_sessions()
        self.config.parent.mkdir(parents=True)

    def test_precedence(self) -> None:
        self.config.write_text("export CLAUDE_SESSION_SORT='name'\n# comment\n\n")
        by_name = ["[alpha]", "[beta]", "[gamma]"]
        self.assertEqual(self.listed(), by_name)
        self.assertEqual(
            self.listed(CLAUDE_SESSION_SORT="path"), ["[gamma]", "[beta]", "[alpha]"]
        )
        self.assertEqual(self.listed("-s", "name", CLAUDE_SESSION_SORT="path"), by_name)
        self.assertEqual(self.listed(CLAUDE_SESSION_REVERSE="1"), by_name[::-1])

    def test_registry_location(self) -> None:
        other = self.home / "other.json"
        shutil.move(self.registry, other)
        self.assertEqual(self.ok("list"), "")
        self.assertEqual(len(self.listed("-r", str(other))), 3)
        self.config.write_text("CLAUDE_SESSION_REGISTRY=~/other.json\n")
        self.assertEqual(len(self.listed()), 3)

    def test_bad_config_lines_are_skipped(self) -> None:
        self.config.write_text("nonsense\nBOGUS=1\nCLAUDE_SESSION_SORT=name\n")
        r = self.run_py("list")
        self.assertEqual(r.returncode, 0)
        self.assertIn(":1: ignoring invalid line", r.stderr)
        self.assertIn(":2: ignoring unknown key 'BOGUS'", r.stderr)
        self.assertTrue(r.stdout.startswith("[alpha]"))

    def test_bad_values(self) -> None:
        for name in ("SORT", "DATE", "COLOR", "LOG_LEVEL"):
            r = self.run_py("list", **{f"CLAUDE_SESSION_{name}": "bogus"})
            self.assertEqual(r.returncode, 1, name)
            self.assertIn(f"CLAUDE_SESSION_{name} must be one of", r.stderr)

    def test_missing_config(self) -> None:
        self.ok("list")
        r = self.run_py("list", "-c", str(self.root / "none.conf"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("Config file not found", r.stderr)

    def test_color(self) -> None:
        self.assertNotIn("\033", self.ok("list"))
        always = self.ok("list", "-C", "always")
        self.assertIn("\033[1;33malpha\033[0m", always)
        self.assertIn("Name (ID)", always)  # the header, left out in a pipe
        self.assertEqual(self.ok("-C", "always", "list"), always)
        # A terminal gets colors unless told otherwise
        for env, args, colored in (
            ({}, (), True),
            ({"NO_COLOR": "1"}, (), False),
            ({}, ("-C", "never"), False),
            ({"CLAUDE_SESSION_COLOR": "never"}, (), False),
        ):
            # A directory instead of the registry file is an error
            code, _, screen = self.run_tty("list", "-r", str(self.home), *args, **env)
            self.assertEqual(code, 1)
            self.assertEqual("\033[1;31mError:" in screen, colored, (env, args))

    def test_log_level(self) -> None:
        self.assertEqual(self.run_py("list").stderr, "")
        info = self.run_py("list", "-v").stderr
        self.assertIn(f"Registry: {self.registry}", info)
        self.assertNotIn("Reading the registry", info)
        self.assertIn("Reading the registry", self.run_py("-L", "debug", "list").stderr)
        # -v does not lower a more detailed level
        self.assertIn(
            "Reading the registry", self.run_py("list", "-v", "-L", "debug").stderr
        )
        self.config.write_text("CLAUDE_SESSION_LOG_LEVEL=info\nBOGUS=1\n")
        self.assertIn("Registry:", self.run_py("list").stderr)
        self.assertEqual(self.run_py("list", "-L", "error").stderr, "")


class TestRegistry(Base):
    def test_sync_registers_last_names(self) -> None:
        transcript = self.transcript(ONE, "first", "second")
        self.transcript(TWO)  # never named
        self.transcript(THREE, "gone", "")  # name cleared
        self.ok("sync", "-n")
        self.assertFalse(self.registry.exists())
        self.assertIn("Registered: 'second'", self.ok("sync"))
        data = self.data()
        self.assertEqual(data["version"], 2)
        self.assertEqual(list(data["sessions"]), [ONE])
        entry = data["sessions"][ONE]
        self.assertEqual(entry["cwd"], str(self.home / "work"))
        self.assertEqual(entry["transcript"], str(transcript))
        self.assertIn("0 change(s)", self.ok("sync"))
        # No temporary files are left next to the registry
        self.assertEqual(list(self.claude_dir.glob(".*.tmp")), [])

    def test_sync_skips_broken_lines(self) -> None:
        path = self.transcript(ONE, "alpha")
        with path.open("ab") as fh:
            fh.write(b'{"type":"custom-title", broken\n"custom-title"\n\xff\xfe\n')
        self.ok("sync")
        self.assertEqual(self.names(), {ONE: "alpha"})

    def test_prune(self) -> None:
        self.three_sessions()
        self.ok("remove", "gamma")
        for session_id in (ONE, THREE):
            next(self.projects.glob(f"*/{session_id}.jsonl")).unlink()
        self.ok("sync")
        self.assertEqual(len(self.names()), 2)
        self.ok("sync", "--prune")
        self.assertEqual(self.names(), {TWO: "beta"})
        self.assertEqual(self.data()["hidden"], {})

    def test_version_1_is_upgraded(self) -> None:
        self.registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "sessions": {"old": {"session_id": ONE, "cwd": "/x"}},
                }
            )
        )
        self.assertEqual(self.ok("list", "-N"), "old\n")
        sessions = json.loads(self.ok("list", "-j"))
        self.assertEqual(sessions[ONE]["name"], "old")

    def test_unreadable_registry_is_kept(self) -> None:
        self.transcript(ONE, "alpha")
        for text in ("{", "[]", '{"version": 9, "sessions": {}}'):
            self.registry.write_text(text)
            for command in ("list", "sync"):
                r = self.run_py(command)
                self.assertEqual(r.returncode, 1, (command, text))
                self.assertIn("Error:", r.stderr)
            self.assertEqual(self.registry.read_text(), text)


class TestHook(Base):
    def hook(self, session_id: str, transcript: Path) -> str:
        event = {"session_id": session_id, "transcript_path": str(transcript)}
        r = self.run_py("hook", stdin=json.dumps(event))
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        return r.stderr

    def test_registers_renames_and_unregisters(self) -> None:
        path = self.transcript(ONE, "alpha")
        self.assertIn("Registered: 'alpha'", self.hook(ONE, path))
        self.assertEqual(self.hook(ONE, path), "")  # nothing new
        self.transcript(ONE, "alpha", "omega")
        self.hook(ONE, path)
        self.assertEqual(self.names(), {ONE: "omega"})
        self.transcript(ONE, "omega", "")
        self.assertIn("Unregistered: 'omega'", self.hook(ONE, path))
        self.assertEqual(self.names(), {})

    def test_unnamed_and_missing_transcripts_are_ignored(self) -> None:
        self.assertEqual(self.hook(ONE, self.transcript(ONE)), "")
        self.assertEqual(self.hook(TWO, self.root / "none.jsonl"), "")
        self.assertFalse(self.registry.exists())

    def test_invalid_input(self) -> None:
        for text in ("", "nope", "[]", "{}", '{"session_id": 1}'):
            r = self.run_py("hook", stdin=text)
            self.assertEqual(r.returncode, 1, text)
            self.assertIn("ook input", r.stderr)

    def test_waits_for_the_registry_lock(self) -> None:
        event = {"session_id": ONE, "transcript_path": str(self.transcript(ONE, "a"))}
        with Path(f"{self.registry}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with subprocess.Popen(
                [sys.executable, "-I", str(SCRIPT), "hook"],
                stdin=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
            ) as proc:
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(event).encode())
                proc.stdin.close()
                with self.assertRaises(subprocess.TimeoutExpired):
                    proc.wait(timeout=1.5)
                self.assertFalse(self.registry.exists())
                fcntl.flock(lock, fcntl.LOCK_UN)
                self.assertEqual(proc.wait(timeout=30), 0)
        self.assertEqual(self.names(), {ONE: "a"})

    def test_concurrent_hooks_lose_nothing(self) -> None:
        ids = [f"{n:08}-aaaa-4000-8000-000000000000" for n in range(12)]
        procs = []
        for session_id in ids:
            path = self.transcript(session_id, f"s{session_id[:8]}")
            proc = subprocess.Popen(
                [sys.executable, "-I", str(SCRIPT), "hook"],
                stdin=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
            )
            event = {"session_id": session_id, "transcript_path": str(path)}
            procs.append((proc, json.dumps(event).encode()))
        for proc, event_text in procs:
            proc.communicate(event_text, timeout=60)
            self.assertEqual(proc.returncode, 0)
        self.assertEqual(sorted(self.names()), ids)


class TestList(Base):
    def test_sort_orders(self) -> None:
        self.three_sessions()
        self.open_session(ONE, "alpha")
        orders = {
            "active": ["[alpha]", "[beta]", "[gamma]"],  # open just now
            "created": ["[beta]", "[gamma]", "[alpha]"],
            "name": ["[alpha]", "[beta]", "[gamma]"],
            "path": ["[gamma]", "[beta]", "[alpha]"],
            "status": ["[alpha]", "[beta]", "[gamma]"],
        }
        for sort, expected in orders.items():
            self.assertEqual(self.listed("-s", sort), expected, sort)
            self.assertEqual(self.listed("-s", sort, "-R"), expected[::-1], sort)
        self.assertEqual(self.listed(), orders["active"])

    def test_scopes(self) -> None:
        self.three_sessions()
        self.transcript("44444444-x")
        self.ok("remove", "gamma")
        self.assertEqual(self.listed(), ["[beta]", "[alpha]"])
        self.assertEqual(
            sorted(self.listed("-a")), ["(44444444)", "[alpha]", "[beta]", "[gamma]"]
        )
        self.assertEqual(self.listed("-u"), ["(44444444)"])
        line = next(
            line for line in self.ok("list", "-a").splitlines() if "gamma" in line
        )
        self.assertIn("hidden", line)

    def test_columns(self) -> None:
        self.transcript(ONE, "alpha", prompt="<command>x</command>", ai_title="AI one")
        self.transcript(TWO, "beta", prompt="first\n  prompt")
        self.ok("sync")
        plain = self.ok("list")
        self.assertIn("~/work", plain)
        self.assertNotIn("AI one", plain)
        titles = self.ok("list", "-t")
        self.assertIn("AI one", titles)
        self.assertIn("first prompt", titles)  # no AI title
        self.assertIn(ONE, self.ok("list", "-l"))
        head = self.ok("list", "-C", "always", "-d", "both").splitlines()[0]
        self.assertIn("Last active", head)
        self.assertIn("Created", head)
        # The date sorted by is always shown
        head = self.ok("list", "-C", "always", "-s", "created").splitlines()[0]
        self.assertIn("Created", head)

    def test_sort_mark_needs_utf8(self) -> None:
        self.three_sessions()
        for locale, down, up in ((UTF8, "\u25bc", "\u25b2"), ("C", "v", "^")):
            for args, mark in (((), down), (("-R",), up)):
                out = self.ok("list", "-C", "always", *args, LC_ALL=locale)
                self.assertIn(f"Last active {mark}", out.splitlines()[0], locale)

    def test_names_and_json(self) -> None:
        self.three_sessions()
        self.transcript("44444444-x", "beta")
        self.ok("sync")
        self.assertEqual(self.ok("list", "-N"), "alpha\nbeta\ngamma\n")
        sessions = json.loads(self.ok("list", "--json"))
        self.assertEqual(sessions[ONE]["cwd"], str(self.home / "work"))

    def test_open_sessions(self) -> None:
        self.three_sessions()
        # The current name of an open session wins; derived names do not count
        self.open_session(ONE, "renamed")
        self.open_session(TWO)
        self.open_session("55555555-new", "fresh")
        self.open_session("66666666-new")
        self.assertEqual(
            sorted(self.listed()), ["[beta]", "[fresh]", "[gamma]", "[renamed]"]
        )
        self.assertEqual(self.ok("list").count(" open "), 3)
        # Files of processes that are gone are ignored
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.open_session(ONE, "renamed", pid=gone.pid)
        self.assertIn("[alpha]", self.listed())

    def test_empty(self) -> None:
        r = self.run_py("list")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("No registered sessions", r.stderr)


class TestInfo(Base):
    def test_details(self) -> None:
        path = self.transcript(ONE, "old", "alpha", ai_title="AI one")
        usage = {"input_tokens": 1000, "cache_read_input_tokens": 500}
        response = {
            "type": "assistant",
            "requestId": "r1",
            "message": {"model": "model-x", "usage": {**usage, "output_tokens": 7}},
        }
        prompt = {"type": "user", "message": {"content": "line 1\nline 2"}}
        with path.open("a") as fh:
            # One response is stored as several records; it counts once
            for record in (response, response, prompt):
                fh.write(json.dumps(record) + "\n")
        self.ok("sync")
        out = self.ok("info", "alpha")
        rows = dict(
            re.split(r"\s+: ", line, maxsplit=1)
            for line in out.splitlines()
            if re.match(r"[a-z ]+ : ", line)
        )
        self.assertEqual(rows["name"], "alpha")
        self.assertEqual(rows["session id"], ONE)
        self.assertEqual(rows["status"], "closed")
        self.assertEqual(rows["git branch"], "main")
        self.assertEqual(rows["model"], "model-x")
        self.assertEqual(rows["messages"], "2 prompts, 1 response")
        self.assertEqual(rows["tokens"], "1.5k input (with cache), 7 output")
        self.assertEqual(rows["ai title"], "AI one")
        self.assertEqual(rows["earlier names"], "old")
        self.assertEqual(
            rows["resume with"], f"cd {self.home}/work && claude --resume {ONE}"
        )
        self.assertRegex(out, r"last prompt +: line 1\n +line 2\n$")

    def test_lookup(self) -> None:
        self.three_sessions()
        for query in ("alpha", "AL", ONE, ONE[:8]):
            self.assertIn(ONE, self.ok("info", query), query)
        r = self.run_py("info", "nosuch")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Session not found: nosuch", r.stderr)
        self.assertEqual(self.run_py("info", ONE[:7]).returncode, 1)  # too short

    def test_shared_name(self) -> None:
        self.transcript(ONE, "same", cwd="work")
        self.transcript(TWO, "same", cwd="other")
        self.ok("sync")
        r = self.run_py("info", "same")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Ambiguous name 'same'", r.stderr)
        self.assertIn(ONE, r.stderr)
        self.assertIn(TWO, r.stderr)
        # The session started in the current directory wins
        self.assertIn(TWO, self.ok("info", "same", cwd=self.home / "other"))


class TestPreview(Base):
    """_preview, what the picker's info pane shows."""

    def rows(self, session_id: str) -> dict[str, str]:
        out = self.ok("_preview", session_id)
        return dict(
            re.split(r"\s+: ", line, maxsplit=1)
            for line in out.splitlines()
            if re.match(r"[a-z ]+ : ", line)
        )

    def test_any_session(self) -> None:
        self.three_sessions()
        self.transcript("44444444-x", cwd="loose")
        self.ok("remove", "gamma")
        self.open_session(TWO, "beta now")
        self.assertEqual(self.rows(ONE)["name"], "alpha")
        self.assertEqual(self.rows(ONE)["status"], "closed")
        self.assertEqual(self.rows(TWO)["name"], "beta now")
        self.assertTrue(self.rows(TWO)["status"].startswith("open (pid"))
        self.assertEqual(self.rows(THREE)["status"], "closed, removed from the list")
        unnamed = self.rows("44444444-x")
        self.assertEqual(unnamed["name"], "(unnamed)")
        self.assertEqual(unnamed["directory"], str(self.home / "loose"))

    def test_unknown_session(self) -> None:
        r = self.run_py("_preview", ONE)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"Session not found: {ONE}", r.stderr)

    def test_hidden_from_help(self) -> None:
        self.assertNotIn("_preview", self.ok("-h"))


class TestRename(Base):
    def test_writes_transcript_and_registry(self) -> None:
        path = self.transcript(ONE, "alpha")
        path.write_text(path.read_text().rstrip("\n"))  # a cut off last line
        folder = path.with_suffix("")
        folder.mkdir()
        self.ok("sync")
        self.assertIn(
            "Renamed: 'alpha' -> 'new name'", self.ok("rename", "alpha", "new name")
        )
        self.assertEqual(self.titles(path), ["alpha", "new name"])
        self.assertEqual(
            json.loads((folder / "custom-title.json").read_text()),
            {"customTitle": "new name"},
        )
        self.assertEqual(self.names(), {ONE: "new name"})
        self.assertIn("0 change(s)", self.ok("sync"))

    def test_unnamed_session(self) -> None:
        self.transcript(ONE)
        self.assertEqual(self.run_py("rename", ONE, "x").returncode, 1)
        self.assertIn("Named:", self.ok("rename", "-a", ONE, "x"))
        self.assertEqual(self.names(), {ONE: "x"})

    def test_name_may_be_shared(self) -> None:
        self.three_sessions()
        self.assertIn("shared with 1 other session", self.ok("rename", "alpha", "beta"))
        self.assertEqual(sorted(self.names().values()), ["beta", "beta", "gamma"])

    def test_needs_exact_name_and_closed_session(self) -> None:
        self.three_sessions()
        self.assertEqual(self.run_py("rename", "alph", "x").returncode, 1)
        self.open_session(ONE, "alpha")
        r = self.run_py("rename", "alpha", "x")
        self.assertEqual(r.returncode, 1)
        self.assertIn("is open; rename it with /rename", r.stderr)
        self.assertEqual(self.names()[ONE], "alpha")


class TestRemove(Base):
    def test_remove_hides_until_renamed(self) -> None:
        self.three_sessions()
        self.assertIn("Removed: 'alpha'", self.ok("remove", "alpha", "beta", "alpha"))
        self.assertEqual(self.names(), {THREE: "gamma"})
        path = next(self.projects.glob(f"*/{ONE}.jsonl"))
        self.ok("sync")
        self.assertEqual(self.names(), {THREE: "gamma"})
        self.transcript(ONE, "alpha", "again")
        self.assertIn("Unhidden", self.ok("sync"))
        self.assertEqual(self.names(), {ONE: "again", THREE: "gamma"})
        self.assertTrue(path.exists())

    def test_unknown_name_removes_nothing(self) -> None:
        self.three_sessions()
        self.assertEqual(self.run_py("remove", "alpha", "nosuch").returncode, 1)
        self.assertEqual(len(self.names()), 3)

    def purge_data(self) -> list[Path]:
        """Everything kept for session ONE."""
        path = next(self.projects.glob(f"*/{ONE}.jsonl"))
        folders = [
            path.with_suffix(""),
            self.claude_dir / "file-history" / ONE,
            self.claude_dir / "session-env" / ONE,
            self.temp_root / "-work" / ONE,
        ]
        for folder in folders:
            folder.mkdir(parents=True)
            (folder / "file").write_text("x" * 10)
        return [path, *folders]

    def test_purge(self) -> None:
        self.three_sessions()
        data = self.purge_data()
        history = self.claude_dir / "history.jsonl"
        history.write_text("kept\n")
        for answer in ("", "n", "\n"):
            r = self.run_py("remove", "-P", "alpha", stdin=answer)
            self.assertEqual(r.returncode, 0, answer)  # declined: no error
            self.assertIn("Purge cancelled", r.stderr)
        self.assertTrue(all(p.exists() for p in data))
        r = self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertEqual(r.returncode, 0, r.stderr)
        for path in data:
            self.assertIn(f"~{str(path).removeprefix(str(self.home))} (", r.stderr)
            self.assertFalse(path.exists(), path)
        self.assertEqual(self.names(), {TWO: "beta", THREE: "gamma"})
        self.assertNotIn(ONE, self.data()["hidden"])
        self.assertEqual(history.read_text(), "kept\n")
        self.assertEqual(len(list(self.projects.glob("*/*.jsonl"))), 2)

    def test_purge_keeps_other_temporary_files(self) -> None:
        self.three_sessions()
        self.purge_data()
        kept = [
            self.temp_root / "s" / "123456789012" / "scratchpad" / "notes",
            self.temp_root / "-work" / TWO / "tasks" / "x.output",
            # Not a project folder, though named like the session
            self.temp_root / "other" / ONE / "file",
        ]
        for path in kept:
            path.parent.mkdir(parents=True)
            path.write_text("x")
        # A link to a session's folder elsewhere is not followed
        outside = self.root / "outside"
        (outside / ONE).mkdir(parents=True)
        (outside / ONE / "file").write_text("x")
        (self.temp_root / "-linked").symlink_to(outside)
        r = self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Scratchpads (~/tmp/claude-", r.stderr)
        self.assertFalse((self.temp_root / "-work" / ONE).exists())
        for path in kept:
            self.assertTrue(path.exists(), path)
        self.assertTrue((outside / ONE / "file").exists())

    def test_purge_closes_open_session(self) -> None:
        self.three_sessions()
        proc = self.fake_claude_process()
        self.open_session(ONE, "alpha", pid=proc.pid)
        r = self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"OPEN (pid {proc.pid})", r.stderr)
        self.assertNotIn(ONE, self.names())

    def test_purge_keeps_session_of_another_program(self) -> None:
        """The PID was reused: neither the process nor the data is touched."""
        self.three_sessions()
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.open_session(ONE, "alpha", pid=proc.pid)
        r = self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"cannot close pid {proc.pid}", r.stderr)
        self.assertIsNone(proc.poll())
        self.assertIn(ONE, self.names())

    def test_purge_not_from_inside_the_session(self) -> None:
        self.three_sessions()
        self.open_session(ONE, "alpha")  # this process, the script's parent
        r = self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot be purged from inside itself", r.stderr)
        self.assertNotIn("Proceed?", r.stderr)
        self.assertIn(ONE, self.names())

    def test_purge_stays_in_the_projects_folder(self) -> None:
        self.three_sessions()
        outside = self.root / "outside.jsonl"
        outside.write_text("{}\n")
        data = self.data()
        data["sessions"][ONE]["transcript"] = str(outside)
        self.registry.write_text(json.dumps(data))
        self.run_py("remove", "-P", "alpha", stdin="y")
        self.assertTrue(outside.exists())
        # An ID that is a path is refused
        data["sessions"] = {"../../x": {"name": "odd"}}
        self.registry.write_text(json.dumps(data))
        r = self.run_py("remove", "-P", "odd", stdin="y")
        self.assertEqual(r.returncode, 1)
        self.assertIn("odd session ID", r.stderr)


class TestResume(Base):
    def test_runs_claude_in_the_session_directory(self) -> None:
        self.three_sessions()
        r = self.run_py("resume", "alpha", "--", "--model", "opus")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            self.ran("claude"),
            [f"{self.home}/work", "--resume", ONE, "--model", "opus"],
        )
        self.ok("resume", "-H", "alpha")
        self.assertEqual(self.ran("claude"), [str(self.root), "--resume", ONE])

    def test_dry_run(self) -> None:
        self.transcript(ONE, "two words", cwd="with space")
        self.ok("sync")
        self.assertEqual(
            self.ok("resume", "-n", "two", "words", "--", "a b"),
            f"cd '{self.home}/with space' && claude --resume {ONE} 'a b'\n",
        )
        self.assertIsNone(self.ran("claude"))

    def test_claude_exit_code_is_kept(self) -> None:
        self.three_sessions()
        self.assertEqual(self.run_py("resume", "alpha", FAKE_RC="7").returncode, 7)

    def test_failures(self) -> None:
        self.three_sessions()
        for args, message in (
            (("nosuch",), "Session not found"),
            (("alpha", "-b", "no-claude"), "claude executable not found"),
        ):
            r = self.run_py("resume", *args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(message, r.stderr)
        (self.home / "work").rmdir()
        r = self.run_py("resume", "alpha")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no longer exists", r.stderr)
        self.ok("resume", "alpha", "--here")

    def test_open_session_needs_force(self) -> None:
        self.three_sessions()
        self.open_session(ONE, "alpha", tmux="main:@1.%5")
        r = self.run_py("resume", "alpha")
        self.assertEqual(r.returncode, 1)
        self.assertIn("is already open", r.stderr)
        self.assertIn("tmux switch-client -t '%5'", r.stderr)
        self.assertIsNone(self.ran("claude"))
        self.ok("resume", "-f", "alpha")
        self.assertIsNotNone(self.ran("claude"))


class TestFork(Base):
    def fork(self, *args: str) -> tuple[str, list[str]]:
        """Run fork; return the new session ID and the arguments after it."""
        self.ok("fork", *args)
        ran = self.ran("claude")
        assert ran is not None
        self.assertEqual(
            ran[:5],
            [f"{self.home}/work", "--resume", ONE, "--fork-session", "--session-id"],
        )
        self.assertRegex(ran[5], r"^[0-9a-f-]{36}$")
        self.assertNotEqual(ran[5], ONE)
        return ran[5], ran[6:]

    def test_names(self) -> None:
        self.three_sessions()
        self.open_session(ONE, "alpha")  # being open does not matter
        _, rest = self.fork("alpha", "my fork", "--", "-x")
        self.assertEqual(rest, ["--name", "my fork", "-x"])
        _, rest = self.fork("alpha")  # nobody to ask
        self.assertEqual(rest, ["--name", "alpha-fork"])
        self.assertNotIn("forks", self.data())

    def test_unnamed_source(self) -> None:
        self.transcript(ONE)
        self.assertEqual(self.fork("-a", ONE)[1], [])
        self.assertFalse(self.registry.exists())

    def test_dry_run_marks_nothing(self) -> None:
        self.three_sessions()
        self.assertIn("--name alpha-fork-tmp", self.ok("fork", "-n", "alpha", ""))
        self.assertNotIn("forks", self.data())

    def temporary_fork(self, *renames: str) -> tuple[str, Path]:
        """An unnamed fork of alpha that has run and ended."""
        self.three_sessions()
        new, rest = self.fork("alpha", "")
        self.assertEqual(rest, ["--name", "alpha-fork-tmp"])
        self.assertEqual(self.data()["forks"], {new: {"temp_name": "alpha-fork-tmp"}})
        return new, self.transcript(new, "alpha-fork-tmp", *renames)

    def test_hook_clears_the_temporary_name(self) -> None:
        new, path = self.temporary_fork()
        event = {"session_id": new, "transcript_path": str(path)}
        self.ok("hook", stdin=json.dumps(event))
        self.assertEqual(self.titles(path), ["alpha-fork-tmp", ""])
        self.assertNotIn("forks", self.data())
        self.assertNotIn(new, self.names())

    def test_renamed_fork_keeps_its_name(self) -> None:
        new, path = self.temporary_fork("mine")
        event = {"session_id": new, "transcript_path": str(path)}
        self.ok("hook", stdin=json.dumps(event))
        self.assertEqual(self.titles(path), ["alpha-fork-tmp", "mine"])
        self.assertEqual(self.names()[new], "mine")
        self.assertNotIn("forks", self.data())

    def test_sync_settles_crashed_forks(self) -> None:
        new, path = self.temporary_fork()
        live = self.open_session(new, "alpha-fork-tmp")
        self.ok("sync")  # still running
        self.assertIn(new, self.data()["forks"])
        live.unlink()
        self.assertIn("Cleared fork name", self.ok("sync", "-n"))
        self.assertEqual(self.titles(path), ["alpha-fork-tmp"])
        self.assertIn("Cleared fork name", self.ok("sync"))
        self.assertEqual(self.titles(path), ["alpha-fork-tmp", ""])
        self.assertNotIn(new, self.names())
        self.assertNotIn("forks", self.data())

    def test_sync_drops_marks_of_forks_never_started(self) -> None:
        self.three_sessions()
        self.fork("alpha", "")
        self.ok("sync")
        self.assertNotIn("forks", self.data())


class TestPicker(Base):
    def setUp(self) -> None:
        super().setUp()
        self.three_sessions()

    def test_header(self) -> None:
        for locale, mark, rule in ((UTF8, "\u25bc", "\u2500"), ("C", "v", "-")):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            code, _, _ = self.run_tty("manage", LC_ALL=locale)
            self.assertEqual(code, 0)  # cancelled
            header = self.fzf_header()
            self.assertIn("\033[1;33mctrl-d\033[0m \033[2mremove\033[0m", header)
            title, keys, view, blank, columns, line = header.split("\n")
            self.assertEqual(
                ANSI.sub("", title),
                "Manage Claude Sessions (named sessions, by last active)",
            )
            self.assertTrue(ANSI.sub("", keys).startswith("Keys: ctrl-d remove"))
            self.assertTrue(ANSI.sub("", view).startswith("View: alt-a scope"))
            self.assertEqual(blank, "")
            self.assertRegex(columns, r"^\033\[1mNAME \(ID\) +DIRECTORY .*\033\[0m$")
            self.assertIn(f"LAST ACTIVE {mark}", columns)
            self.assertRegex(line, rf"^\033\[31m{rule}+\033\[0m$")
            # As wide as the table
            row = (self.fake_dir / "fzf.1.input").read_text("utf-8").split("\n")[0]
            cells = "".join(ANSI.sub("", row).split("\t")[1:])
            width = len(ANSI.sub("", line))
            self.assertEqual(width, len(cells) + cells.count("\t") + 2)
            self.assertIn("--color=header:-1", self.fzf_args())

    def test_rule_fits_the_terminal(self) -> None:
        self.run_tty("manage", width=40)
        self.assertEqual(len(ANSI.sub("", self.fzf_header().split("\n")[-1])), 37)

    def test_header_without_colors(self) -> None:
        self.run_tty("manage", "-C", "never")
        self.assertNotIn("\033", self.fzf_header())
        self.assertIn("--no-color", self.fzf_args())

    def test_enter_resumes(self) -> None:
        self.answer(self.pick(TWO))
        code, _, _ = self.run_tty("resume", "bet")
        self.assertEqual(code, 0)
        self.assertEqual(self.ran("claude"), [f"{self.home}/other", "--resume", TWO])
        self.assertIn("--query=bet", self.fzf_args())
        self.assertEqual(self.fzf_ids()[0], TWO)

    def test_matching_names_come_first(self) -> None:
        self.run_tty("resume", "alpha")
        self.assertEqual(self.fzf_ids(), [ONE, TWO, THREE])

    def test_what_skips_the_picker(self) -> None:
        for args in ((ONE,), (ONE[:8],), ("-1", "alpha")):
            code, out, _ = self.run_tty("resume", "-n", *args)
            self.assertEqual(code, 0, args)
            self.assertIn(f"--resume {ONE}", out)
        self.assertEqual(self.fzf_runs(), 0)

    def test_view_keys(self) -> None:
        self.transcript("44444444-x")
        views = ("scope", "titles", "dates", "sort", "reverse")
        self.answer(*(self.pick(action=view) for view in views))
        code, _, _ = self.run_tty("manage")
        self.assertEqual((code, self.fzf_runs()), (0, 6))
        self.assertEqual(len(self.fzf_ids(1)), 3)
        self.assertEqual(len(self.fzf_ids(2)), 4)
        self.assertNotIn("AI TITLE", self.fzf_header(2))
        self.assertIn("AI TITLE", self.fzf_header(3))
        self.assertIn("CREATED \u25bc", self.fzf_header(5))
        self.assertIn("CREATED \u25b2", self.fzf_header(6))
        self.assertIn("all sessions, by created, reversed", self.fzf_header(6))
        self.assertEqual(self.fzf_ids(6), self.fzf_ids(5)[::-1])

    def test_query_survives_reopening(self) -> None:
        self.answer("typed\n\ntitles\n")
        self.run_tty("manage")
        self.assertIn("--query=typed", self.fzf_args(2))

    def test_remove(self) -> None:
        for key, left in (("n", 3), ("\r", 3), ("y", 1)):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            self.answer(self.pick(ONE, TWO, key="ctrl-d"))
            code, _, _ = self.run_tty("manage", keys=(key,))
            self.assertEqual((code, self.fzf_runs()), (0, 2))
            self.assertEqual(len(self.names()), left, key)
        self.assertEqual(self.fzf_ids(2), [THREE])

    def test_purge(self) -> None:
        self.answer(self.pick(ONE, key="ctrl-alt-d"))
        self.run_tty("manage", keys=("y",))
        self.assertEqual(list(self.projects.glob(f"*/{ONE}.jsonl")), [])
        self.assertNotIn(ONE, self.names())

    def test_remove_refuses_open_session(self) -> None:
        self.open_session(ONE, "alpha")
        self.answer(self.pick(ONE, key="ctrl-d"))
        _, _, screen = self.run_tty("manage")
        self.assertIn("is open; it cannot be removed", screen)
        self.assertEqual(len(self.names()), 3)

    def test_rename(self) -> None:
        # The second fzf is the name prompt, the third the picker again
        self.answer(self.pick(ONE, action="rename"), "renamed\n")
        self.run_tty("manage")
        self.assertIn("--query=alpha", self.fzf_args(2))
        self.assertEqual(self.names()[ONE], "renamed")
        self.assertEqual(self.fzf_runs(), 3)

    def test_rename_cancelled(self) -> None:
        self.answer(self.pick(ONE, action="rename"), 130)
        self.run_tty("manage")
        self.assertEqual(self.names()[ONE], "alpha")
        self.assertEqual(self.fzf_runs(), 3)

    def bind(self, key: str) -> str:
        """The action fzf runs for `key` (the last --bind of it)."""
        binds = [a for a in self.fzf_args() if a.startswith(f"--bind={key}:")]
        self.assertTrue(binds, key)
        return binds[-1].removeprefix(f"--bind={key}:")

    def transform(self, key: str, label: str = "", shown: bool = False) -> str:
        """What the sh transform of `key` answers fzf, with the preview window
        open (`shown`) or not and its label as fzf reports them."""
        action = self.bind(key)
        self.assertTrue(action.startswith("transform"), action)
        script = action.removeprefix("transform")[1:-1]
        env = {**self.env, "FZF_PREVIEW_LABEL": label}
        if shown:
            env["FZF_PREVIEW_LINES"] = "20"
        r = subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, env=env, check=True
        )
        return r.stdout.strip()

    def labels(self) -> tuple[str, str]:
        """The labels of the info window of a picker started beside the
        list: (beside the list, fullscreen), as set at the start and by the
        switch key."""
        start = next(a for a in self.fzf_args() if a.startswith("--preview-label="))
        switch = self.transform("alt-z", shown=True)  # to fullscreen
        full = re.search(r"change-preview-label.(.*?).\+hide-input", switch)
        assert full is not None, switch
        return start.removeprefix("--preview-label="), full[1]

    def test_info_beside_the_list(self) -> None:
        self.run_tty("manage")
        args = self.fzf_args()
        self.assertIn("--with-shell=sh -c", args)
        self.assertIn("--preview-window=right,50%,wrap,hidden", args)
        self.assertFalse(any("print(info" in arg for arg in args))
        side, full = self.labels()
        self.assertEqual(
            ANSI.sub("", side),
            " ctrl-o/esc/q close  alt-z fullscreen  alt-p print & quit ",
        )
        self.assertIn("\033[1;33mctrl-o/esc/q\033[0m \033[2mclose\033[0m", side)
        self.assertEqual(
            ANSI.sub("", full),
            " ctrl-o/esc/q close  alt-z beside  alt-p print & quit  "
            "shift-up/down scroll ",
        )
        # The info key opens the window in the mode used last, or closes it
        closing = "hide-preview+show-input+show-header"
        for key in ("ctrl-o", "esc", "q"):
            self.assertEqual(self.transform(key, side, shown=True), closing, key)
            self.assertEqual(self.transform(key, full, shown=True), closing, key)
        self.assertEqual(self.transform("ctrl-o", side), "show-preview")
        self.assertEqual(
            self.transform("ctrl-o", full), "show-preview+hide-input+hide-header"
        )
        self.assertEqual(self.transform("esc", side), "abort")
        self.assertEqual(self.transform("q", full), "put(q)")
        # The switch key does nothing while the info is closed
        self.assertEqual(self.transform("alt-z", side), "")
        self.assertIn(
            "change-preview-window(up,99%,wrap)", self.transform("alt-z", side, True)
        )
        back = self.transform("alt-z", full, shown=True)
        self.assertIn("change-preview-window(right,50%,wrap)", back)
        self.assertTrue(back.endswith("+show-input+show-header"), back)
        self.assertIn(side, back)
        # Not in the header
        self.assertNotIn("alt-z", ANSI.sub("", self.fzf_header()))

    def test_info_preview_command(self) -> None:
        self.run_tty("manage")
        # What fzf runs for the window, with the row's session ID for {1}
        preview = next(a for a in self.fzf_args() if a.startswith("--preview="))
        command = preview.removeprefix("--preview=").replace("{1}", ONE)
        r = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"session id \033[0m : \033[35m{ONE}", r.stdout)

    def test_info_fullscreen(self) -> None:
        for args, env in (
            (("-i", "fullscreen"), {}),
            ((), {"CLAUDE_SESSION_INFO_MODE": "fullscreen"}),
        ):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            self.run_tty("manage", *args, **env)
            self.assertIn("--preview-window=up,99%,wrap,hidden", self.fzf_args())
            label = next(a for a in self.fzf_args() if "--preview-label=" in a)
            full = label.removeprefix("--preview-label=")
            self.assertIn("alt-z beside", ANSI.sub("", full))
            self.assertEqual(
                self.transform("ctrl-o", full), "show-preview+hide-input+hide-header"
            )
        r = self.run_py("list", "-i", "sideways")
        self.assertEqual(r.returncode, 2)
        r = self.run_py("list", CLAUDE_SESSION_INFO_MODE="sideways")
        self.assertIn("CLAUDE_SESSION_INFO_MODE must be one of", r.stderr)

    def test_info_keys_in_use(self) -> None:
        # esc and q close the info only when no other action uses them
        self.run_tty(
            "manage",
            "-C",
            "never",
            CLAUDE_SESSION_KEY_INFO="q",
            CLAUDE_SESSION_KEY_FORK="esc",
            CLAUDE_SESSION_KEY_INFO_MODE="ctrl-z",
        )
        start = next(a for a in self.fzf_args() if "--preview-label=" in a)
        self.assertEqual(
            start, "--preview-label= q close  ctrl-z fullscreen  alt-p print & quit "
        )
        self.assertEqual(self.bind("esc"), "clear-multi+print(fork)+accept")
        self.assertTrue(self.bind("q").startswith("transform"))
        self.assertTrue(self.bind("ctrl-z").startswith("transform"))
        self.assertIn(
            "--color never", next(a for a in self.fzf_args() if "--preview=" in a)
        )

    def test_info_with_old_fzf(self) -> None:
        code, _, screen = self.run_tty(
            "manage", "-i", "fullscreen", "-v", FAKE_FZF_VERSION="0.58.0"
        )
        self.assertEqual(code, 0)
        self.assertIn("The fullscreen info needs fzf 0.59.0", screen)
        args = self.fzf_args()
        self.assertIn("--preview-window=right,50%,wrap,hidden", args)
        self.assertEqual(self.bind("ctrl-o"), "toggle-preview")
        self.assertFalse(any(a.startswith("--bind=alt-z:") for a in args))
        self.assertEqual(self.transform("esc", shown=True), "hide-preview")
        self.assertEqual(self.transform("q"), "put(q)")
        start = next(a for a in args if "--preview-label=" in a)
        self.assertNotIn("alt-z", start)

    def test_print_key(self) -> None:
        for mode in ("preview", "fullscreen"):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            self.run_tty("manage", "-i", mode)
            bind = self.bind("alt-p")
            self.assertTrue(bind.startswith("become"), bind)
            self.assertIn("@@claude-session-print@@", bind)
            self.assertIn("_preview", bind)
            self.assertIn("alt-p", ANSI.sub("", self.fzf_header()))
        # What fzf prints when the key ends it: the mark, then the info
        (self.fake_dir / "fzf.count").unlink()
        self.answer("@@claude-session-print@@\nthe \033[1minfo\033[0m\n")
        code, out, _ = self.run_tty("manage")
        self.assertEqual((code, out), (0, "the info\n"))
        self.assertIsNone(self.ran("claude"))

    def test_info_command_picks(self) -> None:
        self.answer(self.pick(ONE))
        code, out, _ = self.run_tty("info")
        self.assertEqual(code, 0)
        self.assertIn(ONE, out)

    def test_fork(self) -> None:
        self.answer(self.pick(ONE, action="fork"), "alpha-fork\n")
        code, _, _ = self.run_tty("manage")
        self.assertEqual(code, 0)
        self.assertIn("--query=alpha-fork", self.fzf_args(2))
        ran = self.ran("claude") or []
        self.assertIn("--fork-session", ran)
        self.assertEqual(ran[-2:], ["--name", "alpha-fork"])

    def test_cancel_exits_0(self) -> None:
        for args in (("manage",), ("info",), ("remove", "a"), ("fork", "zz")):
            (self.fake_dir / "fzf.count").unlink(missing_ok=True)
            code, out, screen = self.run_tty(*args)
            self.assertEqual((code, out), (0, ""), (args, screen))
            self.assertNotIn("Error", screen)
        # The name prompt of fork, cancelled
        (self.fake_dir / "fzf.count").unlink()
        self.answer(130)
        code, _, screen = self.run_tty("fork", "alpha")
        self.assertEqual(code, 0)
        self.assertIn("Fork cancelled", screen)
        self.assertIsNone(self.ran("claude"))
        self.assertEqual(len(self.names()), 3)

    def test_interrupt_exits_130(self) -> None:
        # Ctrl-C (SIGINT) at a question outside fzf
        with subprocess.Popen(
            [sys.executable, "-I", str(SCRIPT), "remove", "-P", "alpha"],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            text=True,
        ) as proc:
            assert proc.stderr is not None
            seen = ""
            while "Proceed?" not in seen:
                char = proc.stderr.read(1)
                self.assertTrue(char, seen)
                seen += char
            proc.send_signal(signal.SIGINT)
            self.assertEqual(proc.wait(timeout=30), 130)
        self.assertIn(ONE, self.names())

    def test_fork_cancelled_returns_to_the_picker(self) -> None:
        self.answer(self.pick(ONE, action="fork"), 130)
        self.assertEqual(self.run_tty("manage")[0], 0)
        self.assertEqual(self.fzf_runs(), 3)
        self.assertIsNone(self.ran("claude"))

    def test_open_session_switches_tmux(self) -> None:
        self.open_session(ONE, "alpha", tmux="main:@1.%5")
        self.answer(self.pick(ONE))
        code, _, _ = self.run_tty("manage", keys=("\r",), TMUX="x")  # default yes
        self.assertEqual(code, 0)
        self.assertEqual((self.ran("tmux") or [])[1:], ["switch-client", "-t", "%5"])
        self.assertIsNone(self.ran("claude"))

    def test_open_session_switch_declined(self) -> None:
        self.open_session(ONE, "alpha", tmux="main:@1.%5")
        self.answer(self.pick(ONE))
        code, _, _ = self.run_tty("manage", keys=("n",), TMUX="x")
        self.assertEqual((code, self.fzf_runs()), (0, 2))
        self.assertIsNone(self.ran("tmux"))

    def test_ambiguous_name_offers_only_the_matches(self) -> None:
        self.ok("rename", "gamma", "alpha")
        self.answer(self.pick(THREE))
        code, _, _ = self.run_tty("info", "alpha")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(self.fzf_ids()), [ONE, THREE])
        self.assertNotIn("--multi", self.fzf_args())
        self.assertNotIn("fork", self.fzf_header())

    def test_keys_are_configurable(self) -> None:
        self.run_tty("manage", CLAUDE_SESSION_KEY_REMOVE="ctrl-x")
        self.assertIn("--expect=ctrl-x,ctrl-alt-d", self.fzf_args())
        code, _, screen = self.run_tty("manage", CLAUDE_SESSION_KEY_REMOVE="ctrl-o")
        self.assertEqual(code, 1)
        self.assertIn("Picker keys must differ", screen)


if __name__ == "__main__":
    unittest.main()
