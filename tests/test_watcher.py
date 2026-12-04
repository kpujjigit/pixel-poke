"""Pure state-machine tests: injected monotonic time, cursor, and pixels only."""

from __future__ import annotations

import math

import pytest

from conftest import BRIGHT, DARK, REST, Driver, make_settings, of_kind
from pixel_poke.watcher import TIMING_SLACK_MS, EventKind, State, Watcher, color_distance, pixel_distance


# ---------------------------------------------------------------------- math
def test_color_distance_is_euclidean():
    assert color_distance((0, 0, 0), (3, 4, 0)) == pytest.approx(5.0)
    assert color_distance((0, 0, 0), (255, 255, 255)) == pytest.approx(math.sqrt(3 * 255**2))
    assert color_distance(DARK, DARK) == 0.0


def test_pixel_distance_is_euclidean():
    assert pixel_distance((0, 0), (3, 4)) == pytest.approx(5.0)


# ---------------------------------------------------------------------- MOVING / ARMING
def test_first_tick_moving_then_arming(driver: Driver):
    assert driver.tick() == []  # first sighting: anchor set, still MOVING
    assert driver.watcher.state is State.MOVING
    events = driver.tick()
    assert [(e.kind, e.state) for e in events] == [(EventKind.STATE, State.ARMING)]


def test_arms_only_after_idle_delay(driver: Driver):
    armed = driver.arm()
    assert armed.now_ms >= 1500  # idle timer started at t=0
    assert armed.now_ms < 1500 + driver.poll_ms
    assert armed.baseline == DARK
    assert armed.watch_point == REST
    assert driver.watcher.state is State.WATCHING
    # Exactly one sample so far: the baseline capture at the rest point.
    assert driver.samples == [(armed.now_ms, REST)]


def test_moving_cursor_resets_timers_and_never_samples(driver: Driver):
    for i in range(40):  # 6 s of continuous movement, 5 px per tick (> 3 px tolerance)
        driver.pos = (100 + 5 * i, 100)
        driver.tick()
    assert driver.watcher.state is State.MOVING
    assert driver.samples == []
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_moving_cursor_over_changing_ui_never_clicks(driver: Driver):
    """SPEC acceptance: moving the pointer across a changing UI region never triggers a click."""
    for i in range(200):
        driver.pos = (100 + 4 * (i % 50), 300)
        driver.rgb = BRIGHT if i % 2 else DARK
        driver.tick()
    assert of_kind(driver.events, EventKind.CLICK) == []
    assert of_kind(driver.events, EventKind.TRIGGER) == []


def test_jitter_within_tolerance_still_arms(driver: Driver):
    offsets = [(0, 0), (2, 0), (0, -2), (-2, 1), (1, 2)]
    for i in range(12):
        dx, dy = offsets[i % len(offsets)]
        driver.pos = (REST[0] + dx, REST[1] + dy)
        driver.tick()
    assert driver.watcher.state is State.WATCHING


def test_slow_drift_is_cumulative_and_prevents_arming(driver: Driver):
    """1 px per tick never exceeds tolerance tick-to-tick, but displacement from the rest point does."""
    for i in range(60):  # 9 s
        driver.pos = (REST[0] + i, REST[1])
        driver.tick()
    assert driver.samples == []
    assert driver.watcher.state in (State.MOVING, State.ARMING)


def test_movement_while_watching_clears_baseline_and_rearms_elsewhere(driver: Driver):
    driver.arm()
    driver.pos = (REST[0] + 50, REST[1])
    events = driver.tick()
    assert [(e.kind, e.state, e.reason) for e in events] == [(EventKind.STATE, State.MOVING, "moved")]
    assert driver.watcher.baseline is None
    assert driver.watcher.watch_point is None

    moved_at = driver.now - driver.poll_ms
    armed = driver.arm()
    assert armed.watch_point == (REST[0] + 50, REST[1])
    assert armed.now_ms - moved_at >= 1500  # a full fresh idle period


# ---------------------------------------------------------------------- flicker
def test_flicker_shorter_than_persistence_does_not_click(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    trigger = of_kind(driver.tick(), EventKind.TRIGGER)
    assert len(trigger) == 1 and driver.watcher.state is State.CONFIRMING
    driver.tick()  # elapsed 150 ms
    driver.tick()  # elapsed 300 ms (< 450 ms)
    driver.rgb = DARK
    events = driver.tick()
    suppress = of_kind(events, EventKind.SUPPRESS)
    assert len(suppress) == 1 and suppress[0].reason == "flicker"
    assert suppress[0].elapsed_ms == pytest.approx(450.0)  # observed at the 4th tick, but not above threshold
    assert driver.watcher.state is State.WATCHING
    assert driver.watcher.baseline == DARK  # original baseline kept
    driver.run_for(5_000)
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_rapid_flicker_never_clicks(driver: Driver):
    driver.arm()
    for i in range(100):
        driver.rgb = BRIGHT if i % 2 == 0 else DARK
        driver.tick()
    assert of_kind(driver.events, EventKind.CLICK) == []
    assert len(of_kind(driver.events, EventKind.SUPPRESS)) == 50


def test_delta_equal_to_threshold_does_not_trigger():
    d = Driver(Watcher(make_settings(color_threshold=25.0)), rgb=(0.0, 0.0, 0.0))
    d.arm()
    d.rgb = (25.0, 0.0, 0.0)  # d == threshold exactly: not "greater than"
    d.run_for(3_000)
    assert of_kind(d.events, EventKind.TRIGGER) == []
    d.rgb = (25.01, 0.0, 0.0)
    assert of_kind(d.tick(), EventKind.TRIGGER)


# ---------------------------------------------------------------------- persistent trigger
def test_persistent_change_fires_exactly_once_then_cooldown_then_rebaseline(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    trigger_event = driver.run_until(lambda e: e.kind is EventKind.TRIGGER)
    click = driver.run_until(lambda e: e.kind is EventKind.CLICK)

    assert click.elapsed_ms == pytest.approx(450.0)  # first instant persistence >= 450 ms
    assert click.now_ms - trigger_event.now_ms == pytest.approx(450.0)
    assert click.delta == pytest.approx(color_distance(BRIGHT, DARK))
    assert click.cooldown_ms == 2000
    assert click.watch_point == REST
    assert driver.watcher.state is State.COOLDOWN

    # Inert for the whole cooldown: no samples, no clicks, even though the UI stays changed.
    samples_before = len(driver.samples)
    driver.run_for(2000 - driver.poll_ms)
    assert len(driver.samples) == samples_before
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1
    assert driver.watcher.state is State.COOLDOWN

    # At expiry: a fresh baseline of the post-click UI instead of re-triggering on it.
    rebaseline = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.WATCHING)
    assert rebaseline.now_ms - click.now_ms == pytest.approx(2000.0, abs=driver.poll_ms)
    assert rebaseline.baseline == BRIGHT
    assert rebaseline.reason == "rebaseline"
    driver.run_for(10_000)
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1


@pytest.mark.parametrize(
    ("persistence_ms", "expected_ms"),
    [
        (450, 450.0),
        (450 + TIMING_SLACK_MS, 450.0),  # within scheduler slack: same tick
        (451 + TIMING_SLACK_MS, 600.0),  # beyond slack: needs one more full tick
    ],
)
def test_persistence_boundary_requires_full_duration(persistence_ms, expected_ms):
    d = Driver(Watcher(make_settings(persistence_ms=persistence_ms)))
    d.arm()
    d.rgb = BRIGHT
    trigger_event = d.run_until(lambda e: e.kind is EventKind.TRIGGER)
    click = d.run_until(lambda e: e.kind is EventKind.CLICK)
    assert click.now_ms - trigger_event.now_ms == pytest.approx(expected_ms)


def test_scheduler_jitter_does_not_add_a_tick():
    """Ticks that wake slightly late/early (float error, OS jitter) still click at ~450 ms."""
    d = Driver(Watcher(make_settings()))
    d.arm()
    d.rgb = BRIGHT
    jitter = [0.0, 0.7, -0.4, -1.1, 1.3]  # the click tick wakes 1.1 ms early
    base = d.now
    trigger_event = None
    for i, j in enumerate(jitter):
        d.now = base + i * 150 + j
        events = d.watcher.step(d.now, d.pos, d.sample)
        trigger_event = trigger_event or next((e for e in events if e.kind is EventKind.TRIGGER), None)
        clicks = of_kind(events, EventKind.CLICK)
        if clicks:
            assert i == 3  # trigger at i=0, click three ticks later despite -1.1 ms net jitter
            assert clicks[0].elapsed_ms == pytest.approx(448.9)
            return
    raise AssertionError("no click")


def test_cooldown_ignores_wild_ui_changes(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    samples_before = len(driver.samples)
    for i in range(12):  # 1.8 s inside the 2 s cooldown
        driver.rgb = (float(i * 20), 0.0, 255.0 - i * 20)
        driver.tick()
    assert len(driver.samples) == samples_before
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1


def test_new_change_after_rebaseline_clicks_again(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.WATCHING)
    driver.rgb = DARK  # the prompt re-appears: a change relative to the post-click baseline
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    assert len(of_kind(driver.events, EventKind.CLICK)) == 2


def test_movement_during_confirming_suppresses_pending_click(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.TRIGGER)
    driver.tick()
    driver.pos = (REST[0] + 10, REST[1])
    events = driver.tick()
    suppress = of_kind(events, EventKind.SUPPRESS)
    assert len(suppress) == 1 and suppress[0].reason == "moved"
    assert driver.watcher.state is State.MOVING
    assert driver.watcher.baseline is None
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_cursor_moved_during_cooldown_requires_fresh_idle(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    click = driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.run_for(1200)  # mid-cooldown
    driver.pos = (REST[0] + 40, REST[1])
    driver.tick()
    rest_started = driver.now - driver.poll_ms
    expiry = driver.run_until(lambda e: e.kind is EventKind.STATE)
    assert expiry.state is State.ARMING  # not idle long enough at cooldown expiry
    assert expiry.now_ms >= click.now_ms + 2000
    armed = driver.arm()
    assert armed.now_ms - rest_started >= 1500
    assert armed.watch_point == (REST[0] + 40, REST[1])


# ---------------------------------------------------------------------- pause / resume / shutdown
def test_start_paused_is_inert():
    d = Driver(Watcher(make_settings(), start_paused=True))
    d.rgb = BRIGHT
    for _ in range(50):
        assert d.tick() == []
    assert d.samples == []
    assert d.watcher.state is State.PAUSED


def test_pause_suppresses_pending_trigger_and_stops_sampling(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.TRIGGER)
    events = driver.watcher.pause(driver.now, driver.pos)
    assert [(e.kind, e.reason) for e in events] == [(EventKind.SUPPRESS, "paused"), (EventKind.STATE, "signal")]
    samples_before = len(driver.samples)
    driver.run_for(5_000)
    assert len(driver.samples) == samples_before
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_resume_requires_fresh_idle_delay(driver: Driver):
    driver.arm()
    driver.watcher.pause(driver.now, driver.pos)
    driver.run_for(3_000)
    resumed_at = driver.now
    events = driver.watcher.resume(driver.now, driver.pos)
    assert [(e.state, e.prev) for e in events] == [(State.ARMING, State.PAUSED)]
    armed = driver.arm()
    assert armed.now_ms - resumed_at >= 1500


def test_unexpired_cooldown_survives_pause_resume(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    click = driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.watcher.pause(driver.now, driver.pos)
    driver.now += 300
    events = driver.watcher.resume(driver.now, driver.pos)
    assert events[-1].state is State.COOLDOWN
    driver.rgb = DARK
    while driver.now < click.now_ms + 2000:
        driver.tick()
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1


def test_pause_and_resume_are_idempotent(driver: Driver):
    assert driver.watcher.resume(0, REST) == []  # not paused
    driver.watcher.pause(0, REST)
    assert driver.watcher.pause(10, REST) == []


def test_shutdown_suppresses_pending_confirmation(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.TRIGGER)
    events = driver.watcher.shutdown(driver.now, driver.pos)
    assert [(e.kind, e.reason) for e in events] == [(EventKind.SUPPRESS, "shutdown")]
    assert driver.watcher.state is State.PAUSED
    assert driver.tick() == []


def test_sample_failure_leaves_state_consistent_and_reset_rearms(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.TRIGGER)

    def boom(_point):
        raise OSError("capture failed")

    with pytest.raises(OSError):
        driver.watcher.step(driver.now, driver.pos, boom)
    assert driver.watcher.state is State.CONFIRMING
    events = driver.watcher.reset(driver.now, driver.pos, "sample-error")
    assert [(e.kind, e.reason) for e in events] == [
        (EventKind.SUPPRESS, "sample-error"),
        (EventKind.STATE, "sample-error"),
    ]
    assert driver.watcher.state is State.ARMING
    assert driver.watcher.baseline is None


# ---------------------------------------------------------------------- fixed-target override
def test_target_mode_does_not_arm_off_target():
    target = (800, 600)
    d = Driver(Watcher(make_settings(target=target)), pos=(100, 100))
    d.run_for(5_000)
    assert d.samples == []
    off = of_kind(d.events, EventKind.OFF_TARGET)
    assert len(off) == 1  # reported once per rest period, not every poll
    assert off[0].watch_point == target
    assert d.watcher.state is State.ARMING


def test_target_mode_arms_on_target_and_samples_target_point():
    target = (800, 600)
    d = Driver(Watcher(make_settings(target=target)), pos=(802, 599))  # within 3 px
    armed = d.arm()
    assert armed.watch_point == target
    assert d.samples[-1][1] == target
    d.rgb = BRIGHT
    click = d.run_until(lambda e: e.kind is EventKind.CLICK)
    assert click.watch_point == target


def test_target_mode_measures_movement_from_target():
    target = (800, 600)
    d = Driver(Watcher(make_settings(target=target)), pos=(803, 600))  # 3 px east: armed
    d.arm()
    d.pos = (797, 600)  # 3 px west of target, 6 px from the rest point: still on target
    d.tick()
    assert d.watcher.state is State.WATCHING
    d.pos = (796, 600)  # 4 px from target: moved
    d.tick()
    assert d.watcher.state is State.MOVING
