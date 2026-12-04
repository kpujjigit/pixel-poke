"""CLI Entrypoint: argument parsing, signal handling, the poll loop, and structured logging.

Log stream format (DESIGN-SYSTEM.md §3)::

    HH:mm:ss.SSS | TAG8     | key=value key=value

Signal handlers never touch the watcher or the adapter: they only set flags that the loop
reads at safe points. A click's press/release pair therefore can never be torn by a signal,
and the pre-dispatch guard sees a stop or pause request that arrives mid-tick.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
import traceback
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from pixel_poke import __version__
from pixel_poke.config import Config, ConfigError, LoadedConfig, load_config
from pixel_poke.platform import PlatformAdapter, PlatformError, create_adapter
from pixel_poke.telemetry import StartTelemetry, Telemetry, resolve_settings, start_telemetry
from pixel_poke.watcher import RGB, Event, EventKind, Point, State, Watcher, WatcherSettings, pixel_distance

LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
TAG_WIDTH = 8
EXIT_OK, EXIT_RUNTIME, EXIT_USAGE = 0, 1, 2
MAX_CURSOR_FAILURES = 20  # consecutive failed cursor reads (~3 s at 150 ms) before giving up
MAX_SAMPLE_FAILURES = 5  # consecutive failed screen captures before giving up
SLEEP_SLICE_S = 0.05  # bounds shutdown latency while waiting for the next tick

# Pause toggle: SIGUSR1 on POSIX, SIGBREAK (Ctrl+Break) on Windows.
PAUSE_SIGNAL: int | None = getattr(signal, "SIGUSR1", None) or getattr(signal, "SIGBREAK", None)
PAUSE_SIGNAL_NAME = signal.Signals(PAUSE_SIGNAL).name if PAUSE_SIGNAL is not None else "none"


# ---------------------------------------------------------------------- formatting
def fmt_point(point: Point | None) -> str:
    return "n/a" if point is None else f"({point[0]}, {point[1]})"


def fmt_rgb(rgb: RGB) -> str:
    return f"({round(rgb[0])}, {round(rgb[1])}, {round(rgb[2])})"


def fmt_ms(ms: float | None) -> str:
    return f"{int(round(ms or 0))}ms"


def fmt_bool(value: bool) -> str:
    return "true" if value else "false"


def fmt_duration(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


class EventLog:
    """Fixed-column event stream. Timestamps are display-only wall-clock values.

    ``sink`` receives every line that passes the level filter (level, tag, message); the
    telemetry layer uses it to forward lines to Sentry. A failing sink never breaks logging.
    """

    def __init__(
        self,
        stream: TextIO,
        level: str = "INFO",
        wallclock: Callable[[], datetime] = datetime.now,
        sink: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.stream = stream
        self.threshold = LEVELS[level]
        self._wallclock = wallclock
        self.sink = sink

    def enabled(self, level: str) -> bool:
        return LEVELS[level] >= self.threshold

    def emit(self, level: str, tag: str, message: str = "") -> None:
        if not self.enabled(level):
            return
        stamp = self._wallclock().strftime("%H:%M:%S.%f")[:-3]
        self.stream.write(f"{stamp} | {tag[:TAG_WIDTH]:<{TAG_WIDTH}} | {message}".rstrip() + "\n")
        self.stream.flush()
        if self.sink is not None:
            try:
                self.sink(level, tag, message)
            except Exception:  # reporting is best-effort; the console line is already out
                pass

    def debug(self, tag: str, message: str = "") -> None:
        self.emit("DEBUG", tag, message)

    def info(self, tag: str, message: str = "") -> None:
        self.emit("INFO", tag, message)

    def warn(self, message: str) -> None:
        self.emit("WARN", "WARN", message)

    def error(self, message: str) -> None:
        self.emit("ERROR", "ERROR", message)

    def write_block(self, lines: Iterable[str]) -> None:
        self.stream.write("\n" + "\n".join(lines) + "\n")
        self.stream.flush()


# ---------------------------------------------------------------------- runtime
class _FatalError(Exception):
    """Unrecoverable runtime condition; message is safe to log."""


class _SampleFailed(Exception):
    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


@dataclass
class RunStats:
    clicks: int = 0
    suppressed: int = 0
    last_watch_point: Point | None = None


class Runner:
    """Drives the watcher from a platform adapter on a fixed monotonic tick."""

    def __init__(
        self,
        config: Config,
        adapter: PlatformAdapter,
        log: EventLog,
        *,
        dry_run: bool = False,
        layers: Sequence[str] = ("defaults",),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        telemetry: Telemetry | None = None,
    ) -> None:
        self.config = config
        self.adapter = adapter
        self.log = log
        self.dry_run = dry_run
        self.telemetry = telemetry or Telemetry()
        self.layers = tuple(layers)
        self._monotonic = monotonic
        self._sleep = sleep
        self.watcher = Watcher(WatcherSettings.from_config(config), start_paused=config.start_paused)
        self.stats = RunStats()
        self.termination = "loop exited"
        self._stop_signum: int | None = None
        # Single-writer counters: the signal handler only increments _toggle_requests and
        # the loop only advances _toggles_applied, so no pause request can ever be lost.
        self._toggle_requests = 0
        self._toggles_applied = 0
        self._cursor_failures = 0
        self._sample_failures = 0
        self._last_paused_pos: Point | None = None
        self._t0: float | None = None

    # -- async-signal-safe requests: flags only ------------------------------------
    def request_stop(self, signum: int) -> None:
        if self._stop_signum is None:
            self._stop_signum = int(signum)

    def request_pause_toggle(self) -> None:
        self._toggle_requests += 1

    @property
    def pause_toggle_pending(self) -> bool:
        return (self._toggle_requests - self._toggles_applied) % 2 == 1

    @property
    def stop_requested(self) -> bool:
        return self._stop_signum is not None

    # -- main loop -------------------------------------------------------------------
    def run(self) -> int:
        self._t0 = self._monotonic()
        self._log_ready()
        if self.watcher.state is State.PAUSED:
            self.log.info("PAUSED", f"reason=start resume_signal={PAUSE_SIGNAL_NAME}")
        exit_code = EXIT_OK
        poll_s = self.config.poll_interval_ms / 1000.0
        next_tick = self._t0
        try:
            while not self.stop_requested:
                self.tick()
                next_tick += poll_s
                now = self._monotonic()
                if next_tick < now:  # fell behind (e.g. system sleep): don't burst-catch-up
                    next_tick = now
                self._sleep_until(next_tick)
        except KeyboardInterrupt:  # only reachable if no SIGINT handler is installed
            self.request_stop(signal.SIGINT)
        except _FatalError as exc:
            self.log.error(str(exc))
            self.telemetry.capture_exception(exc)
            self.termination = "fatal error (exit 1)"
            exit_code = EXIT_RUNTIME
        except Exception as exc:  # defensive: log the type only (SECURITY.md §3)
            self.log.error(f"unexpected_error={type(exc).__name__}")
            self.telemetry.capture_exception(exc)
            if self.log.enabled("DEBUG"):
                traceback.print_exc(file=sys.stderr)
            self.termination = f"unexpected {type(exc).__name__} (exit 1)"
            exit_code = EXIT_RUNTIME

        self._handle_all(self.watcher.shutdown(self._now_ms(), self.watcher.anchor))
        if exit_code == EXIT_OK and self._stop_signum is not None:
            self.termination = f"{signal.Signals(self._stop_signum).name} received (clean)"
            exit_code = 128 + self._stop_signum
        self.log.write_block(self.summary_lines())
        return exit_code

    def tick(self) -> None:
        now = self._now_ms()
        requested = self._toggle_requests  # snapshot
        if requested != self._toggles_applied:
            # An even number of toggles cancels out; an odd one is applied (or retried).
            if (requested - self._toggles_applied) % 2 == 0 or self._toggle_pause(now):
                self._toggles_applied = requested
        if self.watcher.state is State.PAUSED:
            self._debug_paused_cursor()
            return
        pos = self._read_cursor(now)
        if pos is None:
            return
        try:
            events = self.watcher.step(now, pos, self._sample)
        except _SampleFailed as exc:
            if self._sample_failures == 1:
                self.log.warn(f"sample_failed error={exc.error_type}")
            if self._sample_failures >= MAX_SAMPLE_FAILURES:
                raise _FatalError(
                    f"screen capture failed {self._sample_failures}x in a row (error={exc.error_type})"
                ) from exc
            events = self.watcher.reset(now, pos, "sample-error")
        self._handle_all(events)

    def _sleep_until(self, deadline: float) -> None:
        while not self.stop_requested:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            self._sleep(min(remaining, SLEEP_SLICE_S))

    def _now_ms(self) -> float:
        return self._monotonic() * 1000.0

    # -- I/O wrappers -----------------------------------------------------------------
    def _read_cursor(self, now_ms: float) -> Point | None:
        try:
            pos = self.adapter.cursor_pos()
        except Exception as exc:
            self._cursor_failures += 1
            if self._cursor_failures == 1:
                self.log.warn(f"cursor_read_failed error={type(exc).__name__}")
            if self._cursor_failures >= MAX_CURSOR_FAILURES:
                raise _FatalError(f"cursor read failed {self._cursor_failures}x in a row") from exc
            # Position unknown: never keep an armed baseline across the gap.
            if self.watcher.state in (State.SETTLING, State.WATCHING, State.CONFIRMING) and self.watcher.anchor is not None:
                self._handle_all(self.watcher.reset(now_ms, self.watcher.anchor, "cursor-error"))
            return None
        self._cursor_failures = 0
        return pos

    def _sample(self, point: Point) -> RGB:
        try:
            rgb = self.adapter.sample_rgb(point, self.config.sample_radius_px)
        except Exception as exc:
            self._sample_failures += 1
            raise _SampleFailed(type(exc).__name__) from exc
        self._sample_failures = 0
        return rgb

    def _toggle_pause(self, now_ms: float) -> bool:
        """Apply one pause/resume. False if it must be retried next tick."""
        if self.watcher.state is State.PAUSED:
            pos = self._read_cursor(now_ms)
            if pos is None:
                return False  # cursor unreadable: retry the resume next tick
            self._handle_all(self.watcher.resume(now_ms, pos))
        else:
            self._handle_all(self.watcher.pause(now_ms, self.watcher.anchor, reason="signal"))
        return True

    def _debug_paused_cursor(self) -> None:
        if not self.log.enabled("DEBUG"):
            return  # paused + not debugging: no OS calls at all
        try:
            pos = self.adapter.cursor_pos()
        except Exception:
            return
        if pos != self._last_paused_pos:
            self._last_paused_pos = pos
            self.log.debug("DEBUG", f"state=PAUSED pos={fmt_point(pos)}")

    # -- event handling ---------------------------------------------------------------
    def _handle_all(self, events: Iterable[Event]) -> None:
        for event in events:
            self._handle(event)

    def _handle(self, ev: Event) -> None:
        threshold = self.config.color_threshold
        if ev.kind is EventKind.SAMPLE:
            self.log.debug(
                "DEBUG",
                f"state={ev.state.value} pos={fmt_point(ev.pos)} sample_delta={ev.delta:.1f} "
                f"threshold={threshold:.1f} elapsed_persistence={fmt_ms(ev.elapsed_ms)}",
            )
        elif ev.kind is EventKind.TRIGGER:
            self.log.info("TRIGGER", f"pos={fmt_point(ev.watch_point)} delta={ev.delta:.1f} threshold={threshold:.1f}")
        elif ev.kind is EventKind.SUPPRESS:
            self._log_suppressed(ev.watch_point or ev.pos, ev.reason or "unknown", ev.elapsed_ms, ev.delta)
        elif ev.kind is EventKind.CLICK:
            self._dispatch_click(ev)
        elif ev.kind is EventKind.OFF_TARGET:
            self.log.debug(
                "ARMING",
                f"pos={fmt_point(ev.pos)} target={fmt_point(ev.watch_point)} off_target={ev.distance_px:.1f}px",
            )
        elif ev.kind is EventKind.STATE:
            self._log_transition(ev)

    def _log_transition(self, ev: Event) -> None:
        new, prev = ev.state, ev.prev
        if new is State.WATCHING and ev.baseline is not None:
            self.stats.last_watch_point = ev.watch_point
            self.log.info("WATCHING", f"pos={fmt_point(ev.watch_point)} base={fmt_rgb(ev.baseline)}")
        elif new is State.PAUSED:
            self.log.info("PAUSED", f"reason={ev.reason} resume_signal={PAUSE_SIGNAL_NAME}")
        elif prev is State.PAUSED:
            self.log.info("RESUMED", f"pos={fmt_point(ev.pos)} state={new.value}")
        elif new is State.CONFIRMING:
            return  # the TRIGGER line marks entry into CONFIRMING
        elif new is State.COOLDOWN and ev.cooldown_ms is not None:
            self.log.debug("COOLDOWN", f"duration={fmt_ms(ev.cooldown_ms)}")
        else:
            reason = f" reason={ev.reason}" if ev.reason else ""
            self.log.debug(new.value, f"pos={fmt_point(ev.pos)}{reason}")

    def _log_suppressed(self, pos: Point | None, reason: str, elapsed_ms: float | None, delta: float | None) -> None:
        self.stats.suppressed += 1
        extra = f" delta={delta:.1f}" if delta is not None else ""
        self.log.info("SUPPRESS", f"pos={fmt_point(pos)} reason={reason} elapsed_persistence={fmt_ms(elapsed_ms)}{extra}")

    def _dispatch_click(self, ev: Event) -> None:
        """Pre-dispatch guard, then exactly one primary click (or a dry-run record)."""

        def suppress(reason: str) -> None:
            self._log_suppressed(ev.watch_point, reason, ev.elapsed_ms, ev.delta)

        if self.stop_requested:
            return suppress("shutdown")
        if self.pause_toggle_pending:
            return suppress("paused")
        try:
            current = self.adapter.cursor_pos()
        except Exception:
            return suppress("cursor-error")
        if ev.watch_point is None or pixel_distance(current, ev.watch_point) > self.config.move_tolerance_px:
            return suppress("guard-moved")

        persistence = fmt_ms(ev.elapsed_ms)
        if self.dry_run:
            self.stats.clicks += 1
            self.log.info("DRY-RUN", f"[WOULD CLICK] pos={fmt_point(current)} delta={ev.delta:.1f} persistence={persistence}")
            return None
        try:
            self.adapter.click()
        except Exception as exc:
            self.log.warn(f"click_failed error={type(exc).__name__}")
            self.telemetry.capture_exception(exc)
            return suppress("click-error")
        self.stats.clicks += 1
        self.log.info(
            "CLICK",
            f"pos={fmt_point(current)} delta={ev.delta:.1f} persistence={persistence} -> cooldown={fmt_ms(ev.cooldown_ms)}",
        )
        return None

    # -- reporting --------------------------------------------------------------------
    def _log_ready(self) -> None:
        cfg = self.config
        mode = "mode=cursor" if cfg.target is None else f"mode=target target={fmt_point(cfg.target)}"
        size = cfg.patch_size_px
        self.log.info(
            "READY",
            f"version={__version__} pid={os.getpid()} platform={self.adapter.name} {mode} "
            f"dry_run={fmt_bool(self.dry_run)} poll={fmt_ms(cfg.poll_interval_ms)} patch={size}x{size}px "
            f"layers={'+'.join(self.layers)} pause_signal={PAUSE_SIGNAL_NAME} telemetry={self.telemetry.status}",
        )

    def summary_lines(self) -> list[str]:
        start = self._t0 if self._t0 is not None else self._monotonic()
        size = self.config.patch_size_px
        point = self.stats.last_watch_point or self.config.target
        region = f"x={point[0]} y={point[1]}" if point else "n/a"
        rows = [
            ("Duration", fmt_duration(self._monotonic() - start)),
            ("Target Region", f"{region} ({size}x{size} px)"),
            ("Total Clicks", str(self.stats.clicks)),
            ("Suppressed", str(self.stats.suppressed)),
            ("Dry-Run", fmt_bool(self.dry_run)),
            ("Termination", self.termination),
        ]
        return ["--- RUNTIME SUMMARY ---", *(f"{label + ':':<18}{value}" for label, value in rows), "-" * 23]


# ---------------------------------------------------------------------- process wiring
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pixel-poke",
        description=(
            "Watch the pixels under a stationary cursor and fire one primary click "
            "when they change persistently."
        ),
        epilog=(
            "signals:\n"
            "  Ctrl+C (SIGINT), SIGTERM   graceful shutdown with runtime summary\n"
            "  SIGUSR1 (macOS)            toggle pause, e.g. kill -USR1 <pid>\n"
            "  Ctrl+Break (Windows)       toggle pause (SIGBREAK)\n"
            "\n"
            "config resolution (later wins):\n"
            "  defaults < config.example.json < config.local.json (or --config) < flags\n"
            "\n"
            "Tip: start with --paused --dry-run --debug to verify placement safely."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config", metavar="<path>", help="path to target configuration file (replaces the config.local.json layer)"
    )
    parser.add_argument("-p", "--paused", action="store_true", help="start engine in PAUSED mode")
    parser.add_argument(
        "-n", "--dry-run", action="store_true", help="evaluate triggers without dispatching OS mouse clicks"
    )
    parser.add_argument("-v", "--debug", action="store_true", help="enable per-poll telemetry and frame diffs")
    return parser


def install_signal_handlers(runner: Runner) -> dict[int, Any]:
    """Route stop/pause signals to the runner's flags. Returns previous handlers."""

    def on_stop(signum: int, _frame: Any) -> None:
        runner.request_stop(signum)

    def on_toggle(_signum: int, _frame: Any) -> None:
        runner.request_pause_toggle()

    previous: dict[int, Any] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, on_stop)
    if PAUSE_SIGNAL is not None:
        previous[PAUSE_SIGNAL] = signal.signal(PAUSE_SIGNAL, on_toggle)
    return previous


def restore_signal_handlers(previous: dict[int, Any]) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def main(
    argv: Sequence[str] | None = None,
    *,
    adapter_factory: Callable[[], PlatformAdapter] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    search_dir: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    wallclock: Callable[[], datetime] = datetime.now,
    install_signals: bool = True,
    environ: Mapping[str, str] | None = None,
    telemetry_factory: StartTelemetry = start_telemetry,
) -> int:
    """Run pixel-poke and return its exit code (argparse itself exits on usage errors / --help).

    Keyword arguments are injection points for tests and headless smoke runs.
    """
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = build_parser().parse_args(argv)

    overrides: dict[str, Any] = {}
    if args.paused:
        overrides["start_paused"] = True
    if args.debug:
        overrides["log_level"] = "DEBUG"
    try:
        loaded = load_config(args.config, search_dir=search_dir, overrides=overrides)
    except ConfigError as exc:
        print("pixel-poke: configuration error:", file=err)
        for problem in exc.problems:
            print(f"  - {problem}", file=err)
        return EXIT_USAGE

    settings, telemetry_warnings = resolve_settings(
        os.environ if environ is None else environ, search_dir if search_dir is not None else Path.cwd()
    )
    telemetry, init_warnings = telemetry_factory(settings)
    log = EventLog(out, loaded.config.log_level, wallclock, sink=telemetry.log)
    for warning in (*telemetry_warnings, *init_warnings):
        log.warn(warning)
    config = loaded.config
    telemetry.set_run_context(
        {
            "dry_run": fmt_bool(args.dry_run),
            "mode": "cursor" if config.target is None else "target",
            "start_paused": fmt_bool(config.start_paused),
        },
        config.to_dict(),
    )
    try:
        return _run(args, loaded, log, telemetry, adapter_factory, monotonic, sleep, install_signals)
    except Exception as exc:
        # Report before close(): sys.excepthook would run after the client is shut down.
        telemetry.capture_exception(exc)
        raise
    finally:
        telemetry.close()


def _run(
    args: argparse.Namespace,
    loaded: LoadedConfig,
    log: EventLog,
    telemetry: Telemetry,
    adapter_factory: Callable[[], PlatformAdapter] | None,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    install_signals: bool,
) -> int:
    adapter: PlatformAdapter | None = None
    try:
        adapter = (adapter_factory or create_adapter)()
        for warning in adapter.setup(dry_run=args.dry_run):
            log.warn(warning)
    except PlatformError as exc:
        log.error(str(exc))
        if adapter is not None:
            adapter.close()
        return EXIT_RUNTIME
    except KeyboardInterrupt:
        if adapter is not None:
            adapter.close()
        return 128 + int(signal.SIGINT)

    runner = Runner(
        loaded.config,
        adapter,
        log,
        dry_run=args.dry_run,
        layers=loaded.layers,
        monotonic=monotonic,
        sleep=sleep,
        telemetry=telemetry,
    )
    previous = install_signal_handlers(runner) if install_signals else {}
    try:
        return runner.run()
    finally:
        restore_signal_handlers(previous)
        adapter.close()
