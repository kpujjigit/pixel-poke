"""Shared deterministic test helpers: no real clocks, screens, or mice."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import datetime

import pytest

from pixel_poke.cli import EventLog, Runner
from pixel_poke.config import Config
from pixel_poke.platform import MockAdapter
from pixel_poke.watcher import RGB, Event, EventKind, Point, State, Watcher, WatcherSettings

DARK: RGB = (40.0, 42.0, 48.0)
BRIGHT: RGB = (200.0, 180.0, 160.0)  # far beyond the 25.0 threshold from DARK
REST: Point = (1420, 880)


def make_settings(**overrides) -> WatcherSettings:
    values = dict(
        idle_delay_ms=1500,
        move_tolerance_px=3,
        color_threshold=25.0,
        persistence_ms=450,
        cooldown_ms=2000,
        target=None,
    )
    values.update(overrides)
    return WatcherSettings(**values)


class Driver:
    """Steps a Watcher on a fixed tick with a mutable cursor position and screen color."""

    def __init__(self, watcher: Watcher, *, poll_ms: float = 150.0, pos: Point = REST, rgb: RGB = DARK) -> None:
        self.watcher = watcher
        self.poll_ms = poll_ms
        self.now = 0.0
        self.pos = pos
        self.rgb: RGB | Callable[[Point], RGB] = rgb
        self.samples: list[tuple[float, Point]] = []
        self.events: list[Event] = []

    def sample(self, point: Point) -> RGB:
        self.samples.append((self.now, point))
        return self.rgb(point) if callable(self.rgb) else self.rgb

    def tick(self) -> list[Event]:
        """Step at the current time, then advance one poll interval."""
        events = self.watcher.step(self.now, self.pos, self.sample)
        self.events.extend(events)
        self.now += self.poll_ms
        return events

    def run_for(self, ms: float) -> list[Event]:
        end = self.now + ms
        collected: list[Event] = []
        while self.now < end:
            collected.extend(self.tick())
        return collected

    def run_until(self, predicate: Callable[[Event], bool], max_ms: float = 60_000) -> Event:
        end = self.now + max_ms
        while self.now < end:
            for event in self.tick():
                if predicate(event):
                    return event
        raise AssertionError("condition never met")

    def arm(self) -> Event:
        """Run until a baseline is captured (WATCHING with baseline)."""
        return self.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.WATCHING and e.baseline is not None)


def of_kind(events: list[Event], kind: EventKind) -> list[Event]:
    return [e for e in events if e.kind is kind]


@pytest.fixture(autouse=True)
def _no_real_telemetry(monkeypatch):
    """Never report test runs: an empty SENTRY_DSN beats any .env, here and in child processes."""
    monkeypatch.setenv("SENTRY_DSN", "")
    monkeypatch.setenv("SENTRY_AGENT_HINTS", "0")  # sentry-sdk's setup hints would clutter output


@pytest.fixture
def driver() -> Driver:
    return Driver(Watcher(make_settings()))


# ---------------------------------------------------------------------- runner helpers
FIXED_WALLCLOCK = datetime(2026, 12, 3, 15, 40, 12, 104000)


class FakeClock:
    """Monotonic seconds that only move when sleep() is called."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.start = start
        self.on_sleep: Callable[[FakeClock], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(self)

    def elapsed_ms(self) -> float:
        return (self.now - self.start) * 1000.0


class Harness:
    """A Runner wired to a MockAdapter, a FakeClock, and an in-memory log stream."""

    def __init__(
        self,
        *,
        dry_run: bool = False,
        timeline=(),
        pos: Point = (500, 400),
        rgb: RGB = DARK,
        adapter: MockAdapter | None = None,
        **config_overrides,
    ) -> None:
        self.clock = FakeClock()
        self.config = Config(**config_overrides)
        self.adapter = adapter or MockAdapter(pos=pos, rgb=rgb, timeline=timeline, clock=self.clock.elapsed_ms)
        self.stream = io.StringIO()
        self.log = EventLog(self.stream, self.config.log_level, lambda: FIXED_WALLCLOCK)
        self.runner = Runner(
            self.config,
            self.adapter,
            self.log,
            dry_run=dry_run,
            layers=("defaults",),
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    def stop_at(self, ms: float, signum: int = 2) -> None:
        """Request a stop (default SIGINT) once the fake clock passes ``ms``."""

        def check(clock: FakeClock) -> None:
            if clock.elapsed_ms() >= ms:
                self.runner.request_stop(signum)

        self.clock.on_sleep = check

    def run(self, until_ms: float, signum: int = 2) -> int:
        self.stop_at(until_ms, signum)
        return self.runner.run()

    @property
    def output(self) -> str:
        return self.stream.getvalue()

    @property
    def lines(self) -> list[str]:
        return [line for line in self.output.splitlines() if " | " in line]

    def tags(self) -> list[str]:
        return [line.split(" | ")[1].strip() for line in self.lines]
