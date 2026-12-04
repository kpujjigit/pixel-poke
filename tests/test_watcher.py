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


def test_arms_only_after_idle_delay_then_a_settled_baseline(driver: Driver):
    settling = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    assert 1500 <= settling.now_ms < 1500 + driver.poll_ms  # idle timer started at t=0
    assert settling.reason == "armed" and settling.watch_point == REST
    assert driver.samples == [(settling.now_ms, REST)]  # the candidate baseline
    armed = driver.arm()
    # The candidate must hold for persistence_ms before it becomes the baseline.
    assert armed.now_ms - settling.now_ms == pytest.approx(450.0)
    assert armed.baseline == DARK and armed.watch_point == REST and armed.reason == "settled"
    assert driver.watcher.state is State.WATCHING
    assert [t for t, _ in driver.samples] == [settling.now_ms + i * driver.poll_ms for i in range(4)]
    assert all(point == REST for _, point in driver.samples)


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
    for i in range(14):  # 1500 ms idle + 450 ms settle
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

    # Inert for the whole cooldown: no clicks, even though the UI stays changed. The screen is
    # read only within persistence_ms of the click, to see whether the click dismissed its
    # prompt (here it did not), and never after that.
    samples_before = len(driver.samples)
    driver.run_for(2000 - driver.poll_ms)
    cooldown_samples = [t for t, _ in driver.samples[samples_before:]]
    assert [t - click.now_ms for t in cooldown_samples] == [150.0, 300.0, 450.0]
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1
    assert driver.watcher.state is State.COOLDOWN

    # At expiry: a fresh (settled) baseline of the post-click UI instead of re-triggering on it.
    settling = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    assert settling.reason == "rebaseline"
    assert settling.now_ms - click.now_ms == pytest.approx(2000.0, abs=driver.poll_ms)
    rebaseline = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.WATCHING)
    assert rebaseline.now_ms - settling.now_ms == pytest.approx(450.0)
    assert rebaseline.baseline == BRIGHT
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
    click = driver.run_until(lambda e: e.kind is EventKind.CLICK)
    samples_before = len(driver.samples)
    for i in range(12):  # 1.8 s inside the 2 s cooldown
        driver.rgb = (float(i * 20), 0.0, 255.0 - i * 20)
        driver.tick()
    late = [t for t, _ in driver.samples[samples_before:] if t - click.now_ms > 450 + TIMING_SLACK_MS]
    assert late == []  # only the dismissal check reads the screen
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


# ---------------------------------------------------------------------- SETTLING: stable baselines
TOAST = (17.0, 24.0, 39.0)  # a dark transient (e.g. a "Saved" toast) far from DARK and BRIGHT


def test_settle_boundary_honors_timing_slack():
    for elapsed, settled in ((450.0 - TIMING_SLACK_MS, True), (450.0 - TIMING_SLACK_MS - 0.1, False)):
        w = Watcher(make_settings())
        w.step(0.0, REST, lambda p: DARK)
        w.step(1500.0, REST, lambda p: DARK)
        assert w.state is State.SETTLING
        w.step(1500.0 + elapsed, REST, lambda p: DARK)
        assert (w.state is State.WATCHING) is settled, elapsed


def test_transient_during_arming_is_never_baked_into_the_baseline(driver: Driver):
    # The toast covers the idle expiry at 1500 ms, then vanishes at 1700 ms.
    driver.rgb = lambda p: TOAST if 1450 <= driver.now < 1700 else DARK
    armed = driver.arm()
    assert armed.baseline == DARK
    assert armed.now_ms - 1800 == pytest.approx(450.0)  # the window restarted when the toast left
    restart = [e for e in of_kind(driver.events, EventKind.SAMPLE) if e.now_ms == 1800]
    assert restart and restart[0].elapsed_ms == 0.0 and restart[0].delta > 25.0
    driver.run_for(10_000)
    assert of_kind(driver.events, EventKind.TRIGGER) == []
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_transient_at_rebaseline_does_not_cause_an_errant_click(driver: Driver):
    """Regression for the practice-target failure: a toast on screen at cooldown expiry
    became the baseline, so its disappearance looked like a change and clicked the background."""
    driver.arm()
    driver.rgb = BRIGHT  # the prompt appears
    click = driver.run_until(lambda e: e.kind is EventKind.CLICK)
    c = click.now_ms
    # The click dismisses the prompt; a toast passes exactly as the cooldown expires.
    driver.rgb = lambda p: TOAST if c + 1900 <= driver.now < c + 2250 else DARK
    rebaseline = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.WATCHING)
    assert rebaseline.baseline == DARK
    driver.run_for(10_000)
    assert len(of_kind(driver.events, EventKind.CLICK)) == 1
    assert of_kind(driver.events, EventKind.TRIGGER)[-1].now_ms < c  # nothing triggered after the click


def test_steady_change_during_settling_becomes_the_baseline(driver: Driver):
    # Documented limitation: something that appears while settling and then stays is the
    # new normal, not a trigger (SPEC.md §3.3).
    driver.rgb = lambda p: BRIGHT if driver.now >= 1600 else DARK
    armed = driver.arm()
    assert armed.baseline == BRIGHT
    driver.run_for(5_000)
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_continuously_changing_patch_never_settles(driver: Driver):
    ticks = iter(range(10**6))
    driver.rgb = lambda p: BRIGHT if next(ticks) % 2 else DARK  # e.g. a spinner under the cursor
    driver.run_for(10_000)
    assert driver.watcher.state is State.SETTLING
    assert driver.watcher.baseline is None
    assert of_kind(driver.events, EventKind.TRIGGER) == []
    assert of_kind(driver.events, EventKind.CLICK) == []


def test_movement_during_settling_restarts_from_scratch(driver: Driver):
    driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    driver.tick()
    driver.pos = (REST[0] + 10, REST[1])
    moved = driver.tick()
    assert [(e.state, e.reason) for e in moved] == [(State.MOVING, "moved")]
    assert driver.watcher.watch_point is None and driver.watcher.baseline is None
    moved_at = moved[0].now_ms
    settling = driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    assert settling.now_ms - moved_at >= 1500 - TIMING_SLACK_MS  # a full fresh idle period
    armed = driver.arm()
    assert armed.watch_point == (REST[0] + 10, REST[1])


def test_pause_during_settling_needs_fresh_idle_and_settle(driver: Driver):
    driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    driver.watcher.pause(driver.now, REST)
    driver.run_for(1_000)
    resumed_at = driver.now
    driver.watcher.resume(resumed_at, REST)
    armed = driver.arm()
    assert armed.now_ms - resumed_at >= 1500 + 450 - TIMING_SLACK_MS


def test_sample_failure_during_settling_keeps_state_and_reset_rearms(driver: Driver):
    driver.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)

    def broken(_point):
        raise OSError("capture failed")

    with pytest.raises(OSError):
        driver.watcher.step(driver.now, REST, broken)
    assert driver.watcher.state is State.SETTLING  # nothing half-applied
    events = driver.watcher.reset(driver.now, REST, "sample-error")
    assert [(e.state, e.reason) for e in events] == [(State.ARMING, "sample-error")]
    assert driver.watcher.watch_point is None


def test_target_mode_settles_on_the_target_point():
    target = (800, 600)
    d = Driver(Watcher(make_settings(target=target)), pos=(802, 599))
    settling = d.run_until(lambda e: e.kind is EventKind.STATE and e.state is State.SETTLING)
    assert settling.watch_point == target
    d.arm()
    assert {point for _, point in d.samples} == {target}


# ---------------------------------------------------------------------- disappearance guard
# DARK is the background and BRIGHT the prompt. PANEL is other UI that can be revealed.
PANEL = (90.0, 95.0, 100.0)


def watching(e) -> bool:
    return e.kind is EventKind.STATE and e.state is State.WATCHING


def clicks(driver: Driver) -> list:
    return of_kind(driver.events, EventKind.CLICK)


def click_and_dismiss(driver: Driver) -> None:
    """From WATCHING on DARK: a prompt appears, is clicked, and the click dismisses it."""
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.rgb = DARK
    assert driver.run_until(watching).baseline == DARK


def test_a_click_seen_to_dismiss_its_prompt_is_remembered(driver: Driver):
    driver.arm()
    assert driver.watcher.guard_memory is None
    click_and_dismiss(driver)
    assert driver.watcher.guard_memory == (DARK, BRIGHT)


def test_prompt_baselined_during_cooldown_is_not_clicked_when_it_leaves(driver: Driver):
    """Regression for SPEC.md §3.3: a second prompt that arrives inside the cooldown becomes
    the baseline; when it times out, its disappearance must not click the background."""
    driver.arm()
    click_and_dismiss(driver)  # prompt #1: memory trusted
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms  # prompt #2
    # #2 is dismissed, then #3 appears inside the cooldown and stays until it times out.
    driver.rgb = lambda p: BRIGHT if c + 1000 <= driver.now < c + 8000 else DARK
    assert driver.run_until(watching).baseline == BRIGHT  # #3 became the baseline
    suppress = driver.run_until(lambda e: e.kind is EventKind.SUPPRESS)
    assert suppress.reason == "disappeared" and suppress.state is State.SETTLING
    assert suppress.elapsed_ms == pytest.approx(450.0)  # a full persistence window, like a click
    resettled = driver.run_until(watching)
    assert resettled.baseline == DARK and resettled.now_ms - suppress.now_ms == pytest.approx(450.0)
    assert len(clicks(driver)) == 2
    # The guard never blocks a real prompt: #4 appears on the background and is clicked.
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    assert len(clicks(driver)) == 3


def test_baselined_prompt_leaving_onto_changed_ui_is_not_clicked(driver: Driver):
    driver.arm()
    click_and_dismiss(driver)
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    # The next prompt is already there at re-baseline; when it goes, different UI is revealed.
    driver.rgb = lambda p: BRIGHT if driver.now < c + 6000 else PANEL
    driver.run_until(watching)
    suppress = driver.run_until(lambda e: e.kind is EventKind.SUPPRESS)
    assert suppress.reason == "disappeared"
    assert driver.run_until(watching).baseline == PANEL
    assert len(clicks(driver)) == 2


def test_guard_needs_one_dismissed_click_first(driver: Driver):
    """Documented gap: without a click seen to dismiss its prompt there is nothing to compare
    against, so a prompt baselined right after the first click still clicks when it leaves."""
    driver.arm()
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    driver.rgb = lambda p: BRIGHT if driver.now < c + 6000 else DARK
    assert driver.run_until(watching).baseline == BRIGHT
    assert driver.watcher.guard_memory is None  # the click was not seen to dismiss anything
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    assert of_kind(driver.events, EventKind.SUPPRESS) == []


def test_parking_on_an_existing_prompt_does_not_invert_the_guard(driver: Driver):
    """The mirror image of a real click: the baseline is a prompt, it goes, and the click lands
    on the background and changes nothing. That must not teach the guard that the background
    is the prompt, or it would suppress every real prompt that followed."""
    driver.rgb = BRIGHT  # a prompt is already showing where the cursor is parked
    assert driver.arm().baseline == BRIGHT
    driver.rgb = DARK  # it goes away (handled by hand): the unavoidable first-cycle click
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    assert driver.run_until(watching).baseline == DARK
    assert driver.watcher.guard_memory is None
    click_and_dismiss(driver)  # the next real prompt is clicked, and now the memory is right
    assert len(clicks(driver)) == 2
    assert driver.watcher.guard_memory == (DARK, BRIGHT)
    assert of_kind(driver.events, EventKind.SUPPRESS) == []


def test_guard_memory_is_forgotten_when_the_cursor_moves(driver: Driver):
    driver.arm()
    click_and_dismiss(driver)
    driver.pos = (REST[0] + 40, REST[1])
    driver.tick()
    assert driver.watcher.guard_memory is None


def test_movement_right_after_a_click_discards_it(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.pos = (REST[0] + 40, REST[1])  # moved before the click could be checked
    driver.tick()
    driver.rgb = DARK  # the new spot happens to look like the old background
    assert driver.run_until(watching).baseline == DARK
    assert driver.watcher.guard_memory is None


@pytest.mark.parametrize("how", ["pause", "reset"])
def test_guard_memory_is_forgotten_on_pause_and_reset(driver: Driver, how: str):
    driver.arm()
    click_and_dismiss(driver)
    if how == "pause":
        driver.watcher.pause(driver.now, REST)
        driver.watcher.resume(driver.now, REST)
    else:
        driver.watcher.reset(driver.now, REST, "sample-error")
    assert driver.watcher.guard_memory is None


def test_a_dismissing_click_refreshes_the_memory(driver: Driver):
    driver.arm()
    click_and_dismiss(driver)
    driver.rgb = PANEL  # the app changed under the cursor: a real change, clicked
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    driver.rgb = DARK  # ...and dismissed
    driver.run_until(watching)
    assert driver.watcher.guard_memory == (DARK, PANEL)


def test_movement_during_disappearance_settle_still_disarms(driver: Driver):
    driver.arm()
    click_and_dismiss(driver)
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    driver.rgb = lambda p: BRIGHT if driver.now < c + 6000 else DARK
    driver.run_until(watching)
    driver.run_until(lambda e: e.kind is EventKind.SUPPRESS)
    assert driver.watcher.state is State.SETTLING
    driver.pos = (REST[0] + 40, REST[1])
    assert [(e.state, e.reason) for e in driver.tick()] == [(State.MOVING, "moved")]
    assert driver.watcher.baseline is None and driver.watcher.guard_memory is None


def test_prompt_inside_the_first_cooldown_is_guarded(driver: Driver):
    """Regression (practice seeds 5 and 7): the first click dismissed its prompt, but the next
    prompt arrived inside that same cooldown, so no clean re-baseline ever happened. The
    dismissal was still seen right after the click, so the guard is already active."""
    driver.arm()
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    driver.rgb = lambda p: BRIGHT if driver.now < c + 100 or c + 800 <= driver.now < c + 7000 else DARK
    assert driver.run_until(watching).baseline == BRIGHT  # prompt #2 became the baseline
    assert driver.watcher.guard_memory == (DARK, BRIGHT)
    suppress = driver.run_until(lambda e: e.kind is EventKind.SUPPRESS)
    assert suppress.reason == "disappeared"
    assert driver.run_until(watching).baseline == DARK
    assert len(clicks(driver)) == 1


def test_errant_click_followed_by_a_prompt_in_its_cooldown_does_not_invert_the_guard(driver: Driver):
    """Regression (practice seeds 5 and 7): a click on the background after a prompt left, then
    the next prompt landing in that click's cooldown. Its post-cooldown baseline matches the
    pre-click color, but the click dismissed nothing, so nothing may be learned from it. If it
    were, the guard would hold background and prompt swapped and suppress real prompts."""
    driver.rgb = BRIGHT  # a prompt is already showing where the cursor is parked
    driver.arm()
    driver.rgb = DARK  # it is handled by hand
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms  # the unguarded first click
    driver.rgb = lambda p: BRIGHT if c + 800 <= driver.now < c + 7000 else DARK  # next prompt, in the cooldown
    assert driver.run_until(watching).baseline == BRIGHT
    assert driver.watcher.guard_memory is None
    driver.run_until(lambda e: e.kind is EventKind.CLICK)  # its departure: still unguarded
    assert driver.run_until(watching).baseline == DARK
    assert driver.watcher.guard_memory is None
    driver.rgb = BRIGHT  # a real prompt on the background
    driver.run_until(lambda e: e.kind is EventKind.CLICK)
    assert of_kind(driver.events, EventKind.SUPPRESS) == []


def test_late_dismissal_teaches_nothing(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    driver.rgb = lambda p: BRIGHT if driver.now < c + 1000 else DARK  # gone, but not because of the click
    assert driver.run_until(watching).baseline == DARK
    assert driver.watcher.guard_memory is None


def test_dismissal_check_samples_the_clicked_point_and_never_clicks(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms
    driver.rgb = DARK
    checks = [e for e in driver.run_for(1_900) if e.kind is EventKind.SAMPLE]
    assert [(e.now_ms - c, e.state, e.watch_point) for e in checks] == [(150.0, State.COOLDOWN, REST)]
    assert checks[0].delta == 0.0  # distance to the pre-click background
    assert len(clicks(driver)) == 1


def test_sample_failure_during_dismissal_check_keeps_the_cooldown_and_learns_nothing(driver: Driver):
    driver.arm()
    driver.rgb = BRIGHT
    c = driver.run_until(lambda e: e.kind is EventKind.CLICK).now_ms

    def broken(_point):
        raise OSError("capture failed")

    with pytest.raises(OSError):
        driver.watcher.step(c + 150, REST, broken)
    assert driver.watcher.state is State.COOLDOWN  # nothing half-applied
    assert driver.watcher.reset(c + 150, REST, "sample-error") == []  # still inside the cooldown
    assert driver.watcher.state is State.COOLDOWN and driver.watcher.guard_memory is None
    driver.now = c + 300
    driver.rgb = DARK
    assert driver.run_until(watching).now_ms >= c + 2000  # the cooldown was not shortened
    assert driver.watcher.guard_memory is None
    assert len(clicks(driver)) == 1
