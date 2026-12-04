"""Watcher State Machine: pure, deterministic, OS-independent.

No clocks, no I/O, no platform calls. Every input is injected:

* ``now_ms``  - a monotonic timestamp in milliseconds (ARCHITECTURE.md §3)
* ``pos``     - the current cursor position
* ``sample``  - a callable returning the averaged RGB of the patch at a point; it is
                only invoked in states that need pixels, so MOVING/ARMING/PAUSED never
                touch the screen, and COOLDOWN only during its first ``persistence_ms``
                (the dismissal check below)

Stable baselines: a baseline is never a single sample. Once the cursor has idled (or a
cooldown expires), the watcher enters SETTLING and accepts a baseline only after the patch
has held within ``color_threshold`` of a candidate for ``persistence_ms``. A transient on
screen at that moment (a toast, a hover effect) is therefore never baked into the baseline,
which would otherwise turn its disappearance into a "persistent change" and an errant click.

Disappearance guard: a change that undoes the last click is never clicked. After a click the
watcher remembers the pre-click baseline (the background) and the color it clicked (the
prompt), but only trusts that memory if the patch returns to the background within
``persistence_ms`` of the click, i.e. the click was seen to dismiss what it clicked. That is
cause and effect: a click on a prompt makes it vanish at once, while a click on a background
whose prompt had already gone changes nothing. (Waiting for the post-cooldown baseline
instead is fooled when the next prompt lands in the cooldown: it matches the pre-click color
of such an errant click and would teach the guard the opposite.) With a trusted memory, a
persistent change is suppressed (``reason=disappeared``) and re-settled when it returns the
patch to the background, or when the baseline it leaves looks like the clicked prompt. That
is a prompt that appeared during the cooldown or the settle window, became the baseline, and
has now gone. The memory is dropped whenever the cursor moves, or the watcher pauses or
resets, since it describes one watch point.

``step()`` returns a list of ``Event`` objects describing what happened. The caller (CLI)
decides what to log and performs the side effect for ``EventKind.CLICK``.

Event model: every state change emits exactly one ``STATE`` event. ``TRIGGER``,
``SUPPRESS``, ``CLICK``, ``SAMPLE`` and ``OFF_TARGET`` events annotate the same tick and
come before the ``STATE`` event they explain.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from pixel_poke.config import Config

Point = tuple[int, int]
RGB = tuple[float, float, float]
Sampler = Callable[[Point], RGB]

# Tolerance for comparing tick timestamps against idle/persistence/cooldown durations.
# Real schedulers wake a millisecond or two late (and float timestamps carry rounding
# error), so three 150 ms ticks can measure 449.99 ms. Without slack, a 450 ms
# persistence would randomly need a fourth tick (600 ms). Bounded, so the gates are
# never shortened by more than this.
TIMING_SLACK_MS = 2.0


class State(str, Enum):
    MOVING = "MOVING"
    ARMING = "ARMING"
    SETTLING = "SETTLING"
    WATCHING = "WATCHING"
    CONFIRMING = "CONFIRMING"
    COOLDOWN = "COOLDOWN"
    PAUSED = "PAUSED"


class EventKind(str, Enum):
    STATE = "state"  # state transition (state=new, prev=old)
    SAMPLE = "sample"  # per-poll telemetry while sampling (debug)
    TRIGGER = "trigger"  # delta crossed threshold; persistence timer started
    SUPPRESS = "suppress"  # a pending trigger was cancelled before firing
    CLICK = "click"  # persistence satisfied: dispatch one primary click
    OFF_TARGET = "off_target"  # idle long enough, but not on the fixed target


@dataclass(frozen=True)
class Event:
    kind: EventKind
    now_ms: float
    state: State  # state after this event
    pos: Point | None  # cursor position at this tick
    prev: State | None = None
    watch_point: Point | None = None
    baseline: RGB | None = None
    delta: float | None = None
    elapsed_ms: float | None = None
    reason: str | None = None
    cooldown_ms: int | None = None
    distance_px: float | None = None


def color_distance(a: RGB, b: RGB) -> float:
    """Euclidean distance between two RGB tuples (SPEC.md §3.2)."""
    return math.dist(a, b)


def pixel_distance(a: Point, b: Point) -> float:
    """Euclidean distance between two screen points."""
    return math.dist(a, b)


@dataclass(frozen=True)
class WatcherSettings:
    idle_delay_ms: int
    move_tolerance_px: int
    color_threshold: float
    persistence_ms: int
    cooldown_ms: int
    target: Point | None = None

    @classmethod
    def from_config(cls, config: Config) -> WatcherSettings:
        return cls(
            idle_delay_ms=config.idle_delay_ms,
            move_tolerance_px=config.move_tolerance_px,
            color_threshold=config.color_threshold,
            persistence_ms=config.persistence_ms,
            cooldown_ms=config.cooldown_ms,
            target=config.target,
        )


class Watcher:
    """Idle-cursor pixel watcher. See SPEC.md §3.5 for the state table."""

    def __init__(self, settings: WatcherSettings, *, start_paused: bool = False) -> None:
        self.settings = settings
        self._state = State.PAUSED if start_paused else State.MOVING
        self._anchor: Point | None = None  # where the cursor came to rest (or the target once armed)
        self._idle_since = 0.0  # monotonic ms when the cursor last moved beyond tolerance
        self._watch_point: Point | None = None  # where the patch is sampled
        self._baseline: RGB | None = None
        self._candidate: RGB | None = None  # SETTLING: the baseline being proven stable
        self._settle_since = 0.0
        self._confirm_since = 0.0
        self._cooldown_until: float | None = None
        self._off_target_reported = False
        # Disappearance guard: (background, clicked color) from the last click, unconfirmed
        # until the patch is back on the background within persistence_ms of the click.
        self._unconfirmed_click: tuple[RGB, RGB] | None = None
        self._clicked_at = 0.0
        self._clicked_point: Point | None = None
        self._last_dismissed: tuple[RGB, RGB] | None = None

    # ------------------------------------------------------------------ queries
    @property
    def state(self) -> State:
        return self._state

    @property
    def baseline(self) -> RGB | None:
        return self._baseline

    @property
    def watch_point(self) -> Point | None:
        return self._watch_point

    @property
    def anchor(self) -> Point | None:
        return self._anchor

    @property
    def guard_memory(self) -> tuple[RGB, RGB] | None:
        """(background, clicked color) of the last click seen to dismiss its prompt, if any."""
        return self._last_dismissed

    # ------------------------------------------------------------------ inputs
    def step(self, now_ms: float, pos: Point, sample: Sampler) -> list[Event]:
        """Advance one poll tick. ``sample`` may raise; state stays consistent if it does."""
        if self._state is State.PAUSED:
            return []
        events: list[Event] = []
        moved = self._track_motion(now_ms, pos)
        state = self._state
        if state is State.COOLDOWN:
            self._step_cooldown(now_ms, pos, moved, sample, events)
        elif state in (State.MOVING, State.ARMING):
            self._step_idle(now_ms, pos, moved, sample, events)
        elif state is State.SETTLING:
            self._step_settling(now_ms, pos, moved, sample, events)
        elif state is State.WATCHING:
            self._step_watching(now_ms, pos, moved, sample, events)
        elif state is State.CONFIRMING:
            self._step_confirming(now_ms, pos, moved, sample, events)
        return events

    def pause(self, now_ms: float, pos: Point | None, reason: str = "signal") -> list[Event]:
        """Enter PAUSED from any state. A pending confirmation is suppressed."""
        if self._state is State.PAUSED:
            return []
        events: list[Event] = []
        if self._state is State.CONFIRMING:
            events.append(self._suppress_event(now_ms, pos, State.PAUSED, "paused"))
        self._disarm()
        self._forget_clicks()
        self._anchor = None
        self._transition(State.PAUSED, now_ms, pos, events, reason=reason)
        return events

    def resume(self, now_ms: float, pos: Point) -> list[Event]:
        """Leave PAUSED. Requires a fresh idle period; an unexpired cooldown is honored."""
        if self._state is not State.PAUSED:
            return []
        events: list[Event] = []
        self._rearm(now_ms, pos, events, reason="resumed")
        return events

    def reset(self, now_ms: float, pos: Point, reason: str) -> list[Event]:
        """Abandon the current baseline (e.g. after a failed sample) and re-arm from scratch."""
        if self._state is State.PAUSED:
            return []
        events: list[Event] = []
        if self._state is State.CONFIRMING:
            events.append(self._suppress_event(now_ms, pos, State.ARMING, reason))
        self._disarm()
        self._forget_clicks()
        self._rearm(now_ms, pos, events, reason=reason)
        return events

    def shutdown(self, now_ms: float, pos: Point | None) -> list[Event]:
        """Final call before exit: suppress any pending confirmation and go inert."""
        events: list[Event] = []
        if self._state is State.CONFIRMING:
            events.append(self._suppress_event(now_ms, pos, State.PAUSED, "shutdown"))
        self._disarm()
        self._forget_clicks()
        self._state = State.PAUSED
        return events

    # ------------------------------------------------------------------ per-state logic
    def _step_idle(self, now_ms: float, pos: Point, moved: bool, sample: Sampler, events: list[Event]) -> None:
        if moved:
            self._transition(State.MOVING, now_ms, pos, events)
            return
        if self._elapsed(self._idle_since, now_ms, self.settings.idle_delay_ms):
            if self._begin_settling(now_ms, pos, sample, events, reason="armed"):
                return
        self._transition(State.ARMING, now_ms, pos, events)

    def _step_settling(self, now_ms: float, pos: Point, moved: bool, sample: Sampler, events: list[Event]) -> None:
        if moved:
            self._disarm()
            self._transition(State.MOVING, now_ms, pos, events, reason="moved")
            return
        assert self._watch_point is not None and self._candidate is not None
        current = sample(self._watch_point)
        delta = color_distance(current, self._candidate)
        if delta > self.settings.color_threshold:
            # Still changing: restart the steady window with this sample as the candidate.
            self._candidate = current
            self._settle_since = now_ms
            events.append(self._event(EventKind.SAMPLE, now_ms, pos, delta=delta, elapsed_ms=0.0))
            return
        elapsed = now_ms - self._settle_since
        events.append(self._event(EventKind.SAMPLE, now_ms, pos, delta=delta, elapsed_ms=elapsed))
        if elapsed >= self.settings.persistence_ms - TIMING_SLACK_MS:
            self._baseline = current
            self._candidate = None
            self._transition(
                State.WATCHING, now_ms, pos, events, watch_point=self._watch_point, baseline=current, reason="settled"
            )

    def _step_watching(self, now_ms: float, pos: Point, moved: bool, sample: Sampler, events: list[Event]) -> None:
        if moved:
            self._disarm()
            self._transition(State.MOVING, now_ms, pos, events, reason="moved")
            return
        assert self._watch_point is not None and self._baseline is not None
        delta = color_distance(sample(self._watch_point), self._baseline)
        events.append(self._event(EventKind.SAMPLE, now_ms, pos, delta=delta, elapsed_ms=0.0))
        if delta > self.settings.color_threshold:
            self._confirm_since = now_ms
            events.append(self._event(EventKind.TRIGGER, now_ms, pos, state=State.CONFIRMING, delta=delta))
            self._transition(State.CONFIRMING, now_ms, pos, events)

    def _step_confirming(self, now_ms: float, pos: Point, moved: bool, sample: Sampler, events: list[Event]) -> None:
        elapsed = now_ms - self._confirm_since
        if moved:
            events.append(self._suppress_event(now_ms, pos, State.MOVING, "moved"))
            self._disarm()
            self._transition(State.MOVING, now_ms, pos, events, reason="moved")
            return
        assert self._watch_point is not None and self._baseline is not None
        current = sample(self._watch_point)
        delta = color_distance(current, self._baseline)
        events.append(self._event(EventKind.SAMPLE, now_ms, pos, delta=delta, elapsed_ms=elapsed))
        if delta <= self.settings.color_threshold:
            # Flicker: the change did not persist. Keep the original baseline.
            events.append(self._suppress_event(now_ms, pos, State.WATCHING, "flicker", delta=delta))
            self._transition(State.WATCHING, now_ms, pos, events, watch_point=self._watch_point, reason="flicker")
            return
        if elapsed < self.settings.persistence_ms - TIMING_SLACK_MS:
            return
        if self._is_disappearance(current):
            # The change undoes the last click (a baselined prompt has gone): never click it.
            # Settle the revealed UI as the new baseline instead.
            events.append(self._suppress_event(now_ms, pos, State.SETTLING, "disappeared", delta=delta))
            self._baseline = None
            self._candidate = current
            self._settle_since = now_ms
            self._transition(State.SETTLING, now_ms, pos, events, watch_point=self._watch_point, reason="disappeared")
            return
        # Persistent change: record what was clicked on what, for the disappearance guard.
        self._unconfirmed_click = (self._baseline, current)
        self._clicked_at = now_ms
        self._clicked_point = self._watch_point
        self._cooldown_until = now_ms + self.settings.cooldown_ms
        events.append(
            self._event(
                EventKind.CLICK,
                now_ms,
                pos,
                state=State.COOLDOWN,
                delta=delta,
                elapsed_ms=elapsed,
                cooldown_ms=self.settings.cooldown_ms,
            )
        )
        self._disarm()
        self._transition(State.COOLDOWN, now_ms, pos, events, cooldown_ms=self.settings.cooldown_ms)

    def _step_cooldown(self, now_ms: float, pos: Point, moved: bool, sample: Sampler, events: list[Event]) -> None:
        assert self._cooldown_until is not None
        if now_ms < self._cooldown_until - TIMING_SLACK_MS:
            self._check_dismissal(now_ms, pos, sample, events)  # never clicks
            return  # inert otherwise: no clicks (motion is still tracked)
        self._cooldown_until = None
        self._unconfirmed_click = None
        if moved:
            self._transition(State.MOVING, now_ms, pos, events, reason="cooldown-expired")
            return
        if self._elapsed(self._idle_since, now_ms, self.settings.idle_delay_ms):
            # Still idle: re-baseline on the post-click UI instead of re-triggering on it.
            if self._begin_settling(now_ms, pos, sample, events, reason="rebaseline"):
                return
        self._transition(State.ARMING, now_ms, pos, events, reason="cooldown-expired")

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _elapsed(since_ms: float, now_ms: float, duration_ms: float) -> bool:
        return now_ms - since_ms >= duration_ms - TIMING_SLACK_MS

    def _track_motion(self, now_ms: float, pos: Point) -> bool:
        """Update the rest anchor. True if the cursor left tolerance (or on first sight)."""
        if self._anchor is None or pixel_distance(pos, self._anchor) > self.settings.move_tolerance_px:
            self._anchor = pos
            self._idle_since = now_ms
            self._off_target_reported = False
            self._forget_clicks()  # in any state, cooldown included: the memory described the old spot
            return True
        return False

    def _check_dismissal(self, now_ms: float, pos: Point, sample: Sampler, events: list[Event]) -> None:
        """Right after a click: trust its memory once the patch is back on the background."""
        if self._unconfirmed_click is None:
            return
        elapsed = now_ms - self._clicked_at
        if elapsed > self.settings.persistence_ms + TIMING_SLACK_MS:
            # Not dismissed in time (an errant click, a slow app, or changed UI): learn
            # nothing, and keep any earlier trusted memory.
            self._unconfirmed_click = None
            return
        assert self._clicked_point is not None
        background, clicked = self._unconfirmed_click
        delta = color_distance(sample(self._clicked_point), background)  # may raise; nothing mutated
        events.append(
            self._event(EventKind.SAMPLE, now_ms, pos, watch_point=self._clicked_point, delta=delta, elapsed_ms=elapsed)
        )
        if delta <= self.settings.color_threshold:
            self._last_dismissed = (background, clicked)
            self._unconfirmed_click = None

    def _is_disappearance(self, current: RGB) -> bool:
        """True if this persistent change undoes the last trusted click instead of being a new prompt."""
        if self._last_dismissed is None:
            return False
        assert self._baseline is not None
        background, clicked = self._last_dismissed
        threshold = self.settings.color_threshold
        returns_to_background = color_distance(current, background) <= threshold
        clicked_prompt_leaving = color_distance(self._baseline, clicked) <= threshold
        return returns_to_background or clicked_prompt_leaving

    def _forget_clicks(self) -> None:
        self._unconfirmed_click = None
        self._clicked_point = None
        self._last_dismissed = None

    def _begin_settling(self, now_ms: float, pos: Point, sample: Sampler, events: list[Event], reason: str) -> bool:
        """Take a candidate baseline and enter SETTLING. False if off the fixed target."""
        target = self.settings.target
        if target is not None:
            distance = pixel_distance(pos, target)
            if distance > self.settings.move_tolerance_px:
                if not self._off_target_reported:
                    events.append(
                        self._event(
                            EventKind.OFF_TARGET,
                            now_ms,
                            pos,
                            state=State.ARMING,
                            watch_point=target,
                            distance_px=distance,
                        )
                    )
                    self._off_target_reported = True
                return False
            watch_point = target
        else:
            assert self._anchor is not None
            watch_point = self._anchor
        candidate = sample(watch_point)  # may raise; nothing has been mutated yet
        if target is not None:
            self._anchor = target  # measure further movement from the target itself
        self._watch_point = watch_point
        self._candidate = candidate
        self._settle_since = now_ms
        self._transition(State.SETTLING, now_ms, pos, events, watch_point=watch_point, reason=reason)
        return True

    def _rearm(self, now_ms: float, pos: Point, events: list[Event], reason: str) -> None:
        self._anchor = pos
        self._idle_since = now_ms
        self._off_target_reported = False
        if self._cooldown_until is not None and now_ms < self._cooldown_until - TIMING_SLACK_MS:
            self._transition(State.COOLDOWN, now_ms, pos, events, reason=reason)
        else:
            self._cooldown_until = None
            self._transition(State.ARMING, now_ms, pos, events, reason=reason)

    def _disarm(self) -> None:
        self._baseline = None
        self._candidate = None
        self._watch_point = None
        self._settle_since = 0.0
        self._confirm_since = 0.0

    def _transition(
        self,
        new: State,
        now_ms: float,
        pos: Point | None,
        events: list[Event],
        *,
        watch_point: Point | None = None,
        baseline: RGB | None = None,
        reason: str | None = None,
        cooldown_ms: int | None = None,
    ) -> None:
        prev = self._state
        if new is prev and baseline is None:
            return
        self._state = new
        events.append(
            Event(
                kind=EventKind.STATE,
                now_ms=now_ms,
                state=new,
                pos=pos,
                prev=prev,
                watch_point=watch_point,
                baseline=baseline,
                reason=reason,
                cooldown_ms=cooldown_ms,
            )
        )

    def _event(
        self,
        kind: EventKind,
        now_ms: float,
        pos: Point | None,
        *,
        state: State | None = None,
        watch_point: Point | None = None,
        delta: float | None = None,
        elapsed_ms: float | None = None,
        cooldown_ms: int | None = None,
        distance_px: float | None = None,
    ) -> Event:
        return Event(
            kind=kind,
            now_ms=now_ms,
            state=state or self._state,
            pos=pos,
            prev=self._state,
            watch_point=watch_point or self._watch_point,
            delta=delta,
            elapsed_ms=elapsed_ms,
            cooldown_ms=cooldown_ms,
            distance_px=distance_px,
        )

    def _suppress_event(
        self, now_ms: float, pos: Point | None, new_state: State, reason: str, *, delta: float | None = None
    ) -> Event:
        return Event(
            kind=EventKind.SUPPRESS,
            now_ms=now_ms,
            state=new_state,
            pos=pos,
            prev=self._state,
            watch_point=self._watch_point,
            delta=delta,
            elapsed_ms=now_ms - self._confirm_since,
            reason=reason,
        )
