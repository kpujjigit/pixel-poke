"""End-to-end: a real child process, real OS signals, the mock adapter in place of the screen.

These exercise the actual signal handlers, the real monotonic clock and sleep, process exit
codes, and the summary block, which in-process tests can only approximate.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")

SRC = Path(__file__).resolve().parents[1] / "src"

HARNESS = """
import sys, time
from pixel_poke.cli import main
from pixel_poke.platform import MockAdapter

t0 = time.monotonic()
change_at_ms = float(sys.argv[1])

def factory():
    return MockAdapter(
        pos=(640, 360),
        rgb=(30.0, 30.0, 30.0),
        clock=lambda: (time.monotonic() - t0) * 1000.0,
        timeline=[(change_at_ms, None, (220.0, 220.0, 220.0))],
    )

sys.exit(main(sys.argv[2:], adapter_factory=factory))
"""

FAST = {"poll_interval_ms": 20, "idle_delay_ms": 250, "persistence_ms": 60, "cooldown_ms": 250}


class Child:
    def __init__(self, tmp_path: Path, args: list[str], *, change_at_ms: float = 600, **config) -> None:
        cfg = tmp_path / "e2e.json"
        cfg.write_text(json.dumps({**FAST, **config}))
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "-c", HARNESS, str(change_at_ms), "-c", str(cfg), *args],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.lines: list[str] = []
        self._queue: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._queue.put(line.rstrip("\n"))
        self._queue.put(None)

    def wait_for(self, needle: str, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                break
            self.lines.append(line)
            if needle in line:
                return line
        self.kill()
        raise AssertionError(f"never saw {needle!r}; got:\n" + "\n".join(self.lines))

    def send(self, sig: int) -> float:
        self.proc.send_signal(sig)
        return time.monotonic()

    def finish(self, timeout: float = 5.0) -> tuple[int, str]:
        code = self.proc.wait(timeout=timeout)
        while True:
            line = self._queue.get(timeout=2)
            if line is None:
                break
            self.lines.append(line)
        return code, "\n".join(self.lines)

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()


def test_sigint_after_dry_run_click_prints_summary_and_exits_130(tmp_path: Path):
    child = Child(tmp_path, ["--dry-run"])
    try:
        child.wait_for("DRY-RUN")
        sent = child.send(signal.SIGINT)
        code, out = child.finish()
        latency = time.monotonic() - sent
    finally:
        child.kill()
    assert code == 130
    assert latency < 1.0
    assert "--- RUNTIME SUMMARY ---" in out
    assert "Total Clicks:     1" in out
    assert "Dry-Run:          true" in out
    assert "Target Region:    x=640 y=360 (3x3 px)" in out
    assert "Termination:      SIGINT received (clean)" in out


def test_sigint_suppresses_pending_click(tmp_path: Path):
    """SPEC acceptance: Ctrl+C suppresses any pending click immediately."""
    # Long enough to be pending when SIGINT lands; settling (250 + 2000 ms) ends before the change.
    child = Child(tmp_path, [], change_at_ms=3_000, persistence_ms=2_000)
    try:
        child.wait_for("TRIGGER")
        child.send(signal.SIGINT)
        code, out = child.finish()
    finally:
        child.kill()
    assert code == 130
    assert "reason=shutdown" in out
    assert "Total Clicks:     0" in out
    assert "Suppressed:       1" in out


def test_sigterm_is_a_clean_shutdown(tmp_path: Path):
    child = Child(tmp_path, [], change_at_ms=60_000)
    try:
        child.wait_for("WATCHING")
        child.send(signal.SIGTERM)
        code, out = child.finish()
    finally:
        child.kill()
    assert code == 143
    assert "Termination:      SIGTERM received (clean)" in out


def test_sigusr1_toggles_pause_and_resume(tmp_path: Path):
    child = Child(tmp_path, ["--paused", "--dry-run"], change_at_ms=60_000)
    try:
        ready = child.wait_for("READY")
        assert "pause_signal=SIGUSR1" in ready
        child.wait_for("PAUSED")
        child.send(signal.SIGUSR1)
        child.wait_for("RESUMED")
        child.wait_for("WATCHING")
        child.send(signal.SIGUSR1)
        child.wait_for("PAUSED")
        child.send(signal.SIGINT)
        code, _out = child.finish()
    finally:
        child.kill()
    assert code == 130
