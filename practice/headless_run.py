"""Run the real pixel-poke CLI against practice/target.html in headless Chromium.

The config, Runner, Watcher, guard, and log output are the production code paths; only the
platform adapter is swapped for ``BrowserAdapter``, which reads rendered pixels and clicks
through ``browser_bridge.cjs``. Development tool: it needs Node.js with Playwright and a
Chromium build, which pixel-poke itself never uses.

    python practice/headless_run.py --seed 7 --rounds 8 -- --dry-run
    python practice/headless_run.py --seed 7 --rounds 8             # "live": clicks the page

Arguments after ``--`` go to pixel-poke unchanged. Results go to ``practice/out/``
(git-ignored): the pixel-poke transcript, the page's session JSON, and a final screenshot.
Exit code 0 means the page's verdict was PASS.
"""

from __future__ import annotations

import argparse
import io
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))  # works from a plain checkout, too

from pixel_poke.cli import main  # noqa: E402
from pixel_poke.platform import PlatformAdapter, PlatformError  # noqa: E402
from pixel_poke.watcher import RGB, Point  # noqa: E402


class Bridge:
    """Line-delimited JSON client for browser_bridge.cjs. Thread-safe."""

    def __init__(self, query: str, scheme: str, page_log: Path) -> None:
        self._log = page_log.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            ["node", str(HERE / "browser_bridge.cjs"), query, scheme],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._log,
            text=True,
            bufsize=1,
        )
        self._lock = threading.Lock()
        hello = self._read()
        if not hello.get("ready"):
            raise PlatformError(f"browser bridge failed to start: {hello}")
        self.target: Point = (int(hello["pos"][0]), int(hello["pos"][1]))

    def call(self, op: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps({"op": op, **kwargs}) + "\n")
            self.proc.stdin.flush()
            reply = self._read()
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or reply)
        return reply

    def _read(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            raise PlatformError("browser bridge exited (is Node.js with Playwright installed?)")
        return json.loads(line)

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.call("close")
            except Exception:
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._log.close()


class BrowserAdapter(PlatformAdapter):
    """Platform adapter whose "screen" is the rendered practice page."""

    name = "browser"

    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge

    def cursor_pos(self) -> Point:
        x, y = self.bridge.call("cursor")["pos"]
        return (int(x), int(y))

    def sample_rgb(self, center: Point, radius: int) -> RGB:
        r, g, b = self.bridge.call("sample", x=center[0], y=center[1], r=radius)["rgb"]
        return (float(r), float(g), float(b))

    def click(self) -> None:
        self.bridge.call("click")


class Tee(io.TextIOBase):
    """Copies pixel-poke's stdout to the console and a transcript; flags the first WATCHING."""

    def __init__(self, *streams: TextIO) -> None:
        self.streams = streams
        self.watching = threading.Event()

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        if "| WATCHING |" in text:
            self.watching.set()
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def supervise(bridge: Bridge, tee: Tee, deadline_s: float, stop: threading.Event) -> None:
    """Start the page session once pixel-poke is armed; stop pixel-poke when the page is done."""
    end = time.monotonic() + deadline_s
    if tee.watching.wait(timeout=30):
        bridge.call("start")
    while not stop.is_set() and time.monotonic() < end:
        if bridge.call("state")["state"]["done"]:
            time.sleep(0.5)  # let a stray late click show up in the results
            break
        time.sleep(0.25)
    if not stop.is_set():
        signal.raise_signal(signal.SIGINT)  # pixel-poke's own handler: clean shutdown + summary


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--min", type=float, default=3.0, help="minimum delay before a prompt (s)")
    parser.add_argument("--max", type=float, default=6.0, help="maximum delay before a prompt (s)")
    parser.add_argument("--flicker", type=float, default=60, help="flicker decoy chance per round (%%)")
    parser.add_argument("--shift", type=float, default=40, help="subtle-change decoy chance per round (%%)")
    parser.add_argument("--fade", type=int, default=150, help="prompt fade-in (ms)")
    parser.add_argument("--timeout", type=float, default=15, help="prompt timeout (s)")
    parser.add_argument("--scheme", choices=("light", "dark"), default="light")
    parser.add_argument("--max-seconds", type=float, default=300)
    parser.add_argument("--out", type=Path, default=HERE / "out")
    parser.add_argument("pixel_poke_args", nargs="*", help="arguments for pixel-poke (after --)")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    query = "?" + "&".join(
        f"{key}={getattr(args, key)}" for key in ("seed", "rounds", "min", "max", "flicker", "shift", "fade", "timeout")
    )
    bridge = Bridge(query, args.scheme, args.out / "page-console.txt")
    transcript = (args.out / "pixel-poke.txt").open("w", encoding="utf-8")
    tee = Tee(sys.stdout, transcript)
    stop = threading.Event()
    monitor = threading.Thread(target=supervise, args=(bridge, tee, args.max_seconds, stop), daemon=True)
    try:
        monitor.start()
        code = main(args.pixel_poke_args, adapter_factory=lambda: BrowserAdapter(bridge), stdout=tee)
        stop.set()
        state = bridge.call("state")["state"]
        bridge.call("screenshot", path=str(args.out / "final.png"))
    finally:
        stop.set()
        bridge.close()
        transcript.close()

    (args.out / "session.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    stats, verdict = state["stats"], state["verdict"]
    print("\n--- PRACTICE TARGET ---")
    print(f"pixel-poke exit:  {code}")
    print(f"verdict:          {verdict['text']}")
    print(
        f"prompts {stats['prompts']} | clicked {stats['hits']} | missed {stats['misses']} | "
        f"false {stats['falseClicks']} | duplicate {stats['duplicates']} | wrong button {stats['wrongButton']} | "
        f"decoys {stats['flickers']} flicker + {stats['shifts']} subtle"
    )
    print(f"latencies (ms):   {state['latencies_ms']}")
    print(f"artifacts:        {args.out}")
    return 0 if verdict["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(run())
