"""Tests for tmux-resurrect-save.sh and tmux-resurrect-ps-snapshot.sh.

They run the scripts as subprocesses under /bin/bash (3.2 on macOS, the oldest
bash they must support) with fake tmux, sysctl and save scripts, a scratch lock
directory and a scratch HOME, so the real tmux server and its saves are never
touched. Run from the repository root:

    python3 -m unittest discover -s tests -v
"""

import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "scripts" / ".local" / "bin"
SAVE = BIN / "tmux-resurrect-save.sh"
STRATEGY = BIN / "tmux-resurrect-ps-snapshot.sh"
VERSION = re.search(r'VERSION="([^"]+)"', SAVE.read_text(encoding="utf-8"))[1]  # type: ignore[index]
BASH = "/bin/bash"

# Fake tmux: logs its arguments, answers the continuum interval query
FAKE_TMUX = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DIR/tmux.log"
case "$*" in
    *"show-option -gqv @continuum-save-interval"*) echo 15 ;;
esac
exit 0
"""

# Fake sysctl: reports the wake time given in $FAKE_WAKE_AGO seconds ago
FAKE_SYSCTL = """#!/bin/sh
now=$(date +%s)
echo "{ sec = $((now - ${FAKE_WAKE_AGO:-100000})), usec = 0 } fake"
"""

# Fake save script: records its arguments and the snapshot, optionally hangs
FAKE_SAVE = """#!/bin/sh
printf '%s\\n' "$@" > "$FAKE_DIR/save.args"
echo "${TMUX_RESURRECT_PS_SNAPSHOT-}" > "$FAKE_DIR/save.snapshot"
if [ -n "${TMUX_RESURRECT_PS_SNAPSHOT-}" ]; then cp "$TMUX_RESURRECT_PS_SNAPSHOT" "$FAKE_DIR/save.snapshot.copy"; fi
if [ -n "${FAKE_SAVE_HANG-}" ]; then
    sleep 60 &
    echo $! > "$FAKE_DIR/save.child"
    wait
fi
exit "${FAKE_SAVE_RC:-0}"
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name).resolve()
        self.addCleanup(self.td.cleanup)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake_dir = self.root / "fake"
        self.fake_dir.mkdir()
        self.lock = self.root / "lock"
        for name, body in (("tmux", FAKE_TMUX), ("sysctl", FAKE_SYSCTL)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        # A tmux-resurrect lookalike: scripts/save.sh and save_command_strategies/
        self.plugin = self.root / "plugins" / "tmux-resurrect"
        (self.plugin / "scripts").mkdir(parents=True)
        (self.plugin / "save_command_strategies").mkdir()
        self.save = self.plugin / "scripts" / "save.sh"
        self.save.write_text(FAKE_SAVE)
        self.save.chmod(0o755)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "TMPDIR": str(self.tmp),
            "FAKE_DIR": str(self.fake_dir),
            "TMUX_RESURRECT_SAVE_LOCK_DIR": str(self.lock),
            "TMUX_RESURRECT_SAVE_SCRIPT": str(self.save),
        }

    def run_save(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(SAVE), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def tmux_log(self) -> str:
        log = self.fake_dir / "tmux.log"
        return log.read_text() if log.exists() else ""

    def saved(self) -> bool:
        return (self.fake_dir / "save.args").exists()


class CommandLine(Base):
    def test_version_and_help(self) -> None:
        self.assertEqual(self.run_save("--version").stdout, f"tmux-resurrect-save {VERSION}\n")
        out = self.run_save("--help")
        self.assertEqual(out.returncode, 0)
        self.assertIn("Usage:", out.stdout)

    def test_unknown_option(self) -> None:
        out = self.run_save("--nope")
        self.assertEqual(out.returncode, 1)
        self.assertIn("Unknown option: --nope", out.stderr)

    def test_missing_value(self) -> None:
        out = self.run_save("-t")
        self.assertEqual(out.returncode, 1)
        self.assertIn("requires a value", out.stderr)

    def test_short_option_equals_is_part_of_the_value(self) -> None:
        out = self.run_save("-w=5")
        self.assertEqual(out.returncode, 1)
        self.assertIn("Invalid wake grace: '=5'", out.stderr)

    def test_invalid_numbers(self) -> None:
        self.assertIn("Invalid timeout: 'abc'", self.run_save("--timeout=abc").stderr)
        self.assertIn("must be greater than 0", self.run_save("-t", "0").stderr)

    def test_invalid_log_level(self) -> None:
        self.assertIn("Invalid log level: 'loud'", self.run_save("-L", "loud").stderr)

    def test_squashed_flags_and_attached_value(self) -> None:
        out = self.run_save("-fvw0", "quiet")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("running", out.stderr)  # -v: info level
        self.assertEqual((self.fake_dir / "save.args").read_text(), "quiet\n")

    def test_double_dash_passes_dash_operands(self) -> None:
        self.assertEqual(self.run_save("--", "-x", "quiet").returncode, 0)
        self.assertEqual((self.fake_dir / "save.args").read_text(), "-x\nquiet\n")

    def test_missing_save_script(self) -> None:
        out = self.run_save("-s", str(self.root / "missing"))
        self.assertEqual(out.returncode, 1)
        self.assertIn("not executable", out.stderr)

    def test_log_levels(self) -> None:
        self.assertEqual(self.run_save().stderr, "")  # default: warning, nothing to say
        self.assertIn("running", self.run_save("-L", "info").stderr)
        self.assertIn("wake grace", self.run_save("-L", "debug").stderr)
        self.assertEqual(self.run_save("-v", "-L", "debug").stderr.count("wake grace"), 1)
        self.assertEqual(self.run_save("-L", "error").stderr, "")


class Save(Base):
    def test_runs_save_with_operands_and_returns_its_status(self) -> None:
        out = self.run_save("quiet", FAKE_SAVE_RC="3")
        self.assertEqual(out.returncode, 3)
        self.assertEqual((self.fake_dir / "save.args").read_text(), "quiet\n")

    def test_lock_is_released(self) -> None:
        self.run_save()
        self.assertFalse(self.lock.exists())
        self.run_save("-L", "info")
        self.assertTrue(self.saved())

    def test_snapshot_is_exported_and_removed(self) -> None:
        self.run_save()
        snapshot = (self.fake_dir / "save.snapshot").read_text().strip()
        self.assertTrue(snapshot.startswith(str(self.tmp)))
        self.assertTrue((self.fake_dir / "save.snapshot.copy").read_text())  # real ps output
        self.assertFalse(Path(snapshot).exists())

    def test_strategy_link_is_created_once(self) -> None:
        link = self.plugin / "save_command_strategies" / "snapshot.sh"
        self.run_save()
        self.assertEqual(link.resolve(), STRATEGY)
        out = self.run_save("-L", "info")
        self.assertNotIn("linking", out.stderr)


class WakeGuard(Base):
    def test_skips_right_after_wake_and_moves_the_next_attempt(self) -> None:
        out = self.run_save("-L", "info", FAKE_WAKE_AGO="10")
        self.assertEqual(out.returncode, 0)
        self.assertFalse(self.saved())
        self.assertIn("woke 10s ago", out.stderr)
        match = re.search(r"set-option -gq @continuum-save-last-timestamp (\d+)", self.tmux_log())
        self.assertIsNotNone(match)
        # now - 15 min + the 290s left of the grace period
        expected = int(time.time()) - 15 * 60 + 290
        self.assertLess(abs(int(match[1]) - expected), 5)  # type: ignore[index]

    def test_runs_after_the_grace_period(self) -> None:
        self.assertEqual(self.run_save(FAKE_WAKE_AGO="400").returncode, 0)
        self.assertTrue(self.saved())

    def test_force_and_zero_grace_bypass_the_guard(self) -> None:
        self.run_save("--force", FAKE_WAKE_AGO="10")
        self.assertTrue(self.saved())
        (self.fake_dir / "save.args").unlink()
        self.run_save("--wake-grace=0", FAKE_WAKE_AGO="10")
        self.assertTrue(self.saved())

    def test_grace_from_the_environment_and_command_line(self) -> None:
        self.run_save(FAKE_WAKE_AGO="10", TMUX_RESURRECT_SAVE_WAKE_GRACE="5")
        self.assertTrue(self.saved())
        (self.fake_dir / "save.args").unlink()
        self.run_save("-w", "60", FAKE_WAKE_AGO="10", TMUX_RESURRECT_SAVE_WAKE_GRACE="5")
        self.assertFalse(self.saved())


class Lock(Base):
    def make_lock(self, pid: int, started: int) -> None:
        self.lock.mkdir()
        (self.lock / "pid").write_text(f"{pid}\n")
        (self.lock / "started").write_text(f"{started}\n")

    def test_live_holder_blocks_the_save(self) -> None:
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(holder.kill)
        self.make_lock(holder.pid, int(time.time()))
        out = self.run_save("-L", "info")
        self.assertEqual(out.returncode, 0)
        self.assertIn("already running", out.stderr)
        self.assertFalse(self.saved())
        self.assertIsNone(holder.poll())  # left alone
        self.assertTrue(self.lock.exists())  # and still its lock

    def test_dead_holder_is_taken_over(self) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.make_lock(dead.pid, int(time.time()))
        out = self.run_save("-L", "debug")
        self.assertIn("stale lock", out.stderr)
        self.assertTrue(self.saved())

    def test_holder_over_the_timeout_is_killed(self) -> None:
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(holder.kill)
        self.make_lock(holder.pid, int(time.time()) - 100)
        out = self.run_save("-t", "10")
        self.assertIn("killing it", out.stderr)
        self.assertTrue(self.saved())
        holder.wait(timeout=10)
        self.assertEqual(holder.returncode, -signal.SIGTERM)


class Timeout(Base):
    def test_hanging_save_and_its_children_are_killed(self) -> None:
        started = time.time()
        out = self.run_save("-t", "2", FAKE_SAVE_HANG="1")
        self.assertEqual(out.returncode, 124)
        self.assertLess(time.time() - started, 15)
        self.assertIn("exceeded 2s", out.stderr)
        child = int((self.fake_dir / "save.child").read_text())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertFalse(self.lock.exists())


class Strategy(unittest.TestCase):
    SNAPSHOT = (
        "    1 /sbin/launchd\n"
        "  100 vim notes.txt\n"
        "  100 sleep 5\n"
        " 1000 nested -a --flag value\n"
        "  1001 unrelated\n"
    )

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.snapshot = Path(self.td.name) / "ps"
        self.snapshot.write_text(self.SNAPSHOT)

    def run_strategy(self, *args: str, snapshot: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "TMPDIR": self.td.name}
        env.pop("TMUX_RESURRECT_PS_SNAPSHOT", None)
        if snapshot:
            env["TMUX_RESURRECT_PS_SNAPSHOT"] = str(self.snapshot)
        return subprocess.run(
            [BASH, str(STRATEGY), *args], env=env, capture_output=True, text=True, timeout=60, check=False
        )

    def test_children_of_the_pane_pid(self) -> None:
        self.assertEqual(self.run_strategy("100").stdout, "vim notes.txt\nsleep 5\n")

    def test_pid_must_match_exactly(self) -> None:
        self.assertEqual(self.run_strategy("1000").stdout, "nested -a --flag value\n")
        self.assertEqual(self.run_strategy("10").stdout, "")

    def test_empty_pid_is_fine(self) -> None:
        out = self.run_strategy()
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_falls_back_to_a_live_ps(self) -> None:
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.kill)
        out = self.run_strategy(str(os.getpid()), snapshot=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(list(Path(self.td.name).glob("tmux-resurrect-ps.*")), [])  # temp file removed


if __name__ == "__main__":
    unittest.main()
