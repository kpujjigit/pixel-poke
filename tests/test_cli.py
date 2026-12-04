"""Runner + CLI: dry-run, paused, pre-dispatch guard, log format, noise suppression, summary, signals."""

from __future__ import annotations

import io
import json
import re
import signal
from pathlib import Path

import pytest

from conftest import BRIGHT, DARK, FIXED_WALLCLOCK, FakeClock, Harness
from pixel_poke.cli import PAUSE_SIGNAL, PAUSE_SIGNAL_NAME, build_parser, fmt_duration, main
from pixel_poke.platform import MockAdapter, PlatformError
from pixel_poke.watcher import State

LINE_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3} \| [A-Z-]{1,8} *\| \S")
CHANGE_AT = 3_000.0  # ms: the UI under the parked cursor changes here
CHANGE = [(CHANGE_AT, None, BRIGHT)]


# ---------------------------------------------------------------------- dry-run vs live
def test_dry_run_never_dispatches_but_reports_would_click():
    h = Harness(dry_run=True, timeline=CHANGE)
    code = h.run(until_ms=4_500)
    assert code == 130
    assert h.adapter.clicks == []  # no OS click, ever
    dry = [line for line in h.lines if "| DRY-RUN  |" in line]
    assert len(dry) == 1
    assert re.search(r"\[WOULD CLICK\] pos=\(500, 400\) delta=\d+\.\d persistence=450ms$", dry[0])
    assert h.runner.stats.clicks == 1
    assert "Dry-Run:          true" in h.output
    assert "Total Clicks:     1" in h.output


def test_dry_run_honors_cooldown_like_live_run():
    # The UI flips twice inside the 2 s cooldown that follows the would-click.
    timeline = [(CHANGE_AT, None, BRIGHT), (CHANGE_AT + 900, None, DARK), (CHANGE_AT + 1_200, None, BRIGHT)]
    h = Harness(dry_run=True, timeline=timeline)
    h.stop_at(CHANGE_AT + 2_300)
    stop_check = h.clock.on_sleep
    seen: list[State] = []

    def on_sleep(clock):
        seen.append(h.runner.watcher.state)
        stop_check(clock)

    h.clock.on_sleep = on_sleep
    h.runner.run()
    assert h.runner.stats.clicks == 1
    assert h.tags()[-1] == "DRY-RUN"  # nothing evaluated during cooldown despite the flips
    assert seen[-1] is State.COOLDOWN  # still cooling when stopped (run() then goes inert)


def test_live_run_clicks_exactly_once_and_logs_cooldown():
    h = Harness(timeline=CHANGE)
    h.run(until_ms=12_000)
    assert h.adapter.clicks == [(500, 400)]
    click_lines = [line for line in h.lines if "| CLICK    |" in line]
    assert len(click_lines) == 1
    assert click_lines[0].endswith("persistence=450ms -> cooldown=2000ms")
    # Re-baselined after cooldown, on the post-click (BRIGHT) UI, and never clicked again.
    watching = [line for line in h.lines if "| WATCHING |" in line]
    assert len(watching) == 2 and watching[1].endswith("base=(200, 180, 160)")


# ---------------------------------------------------------------------- paused
def test_paused_start_touches_nothing():
    h = Harness(start_paused=True, timeline=CHANGE)
    h.run(until_ms=8_000)
    assert h.adapter.sampled_points == []
    assert h.adapter.clicks == []
    assert h.adapter.cursor_reads == 0  # not even the cursor, outside --debug
    assert "| PAUSED   | reason=start" in h.output


def test_pause_toggle_resumes_with_fresh_idle():
    h = Harness(start_paused=True)

    def on_sleep(clock: FakeClock) -> None:
        ms = clock.elapsed_ms()
        if ms >= 1_000 and not hasattr(h, "_toggled"):
            h._toggled = True
            h.runner.request_pause_toggle()
        if ms >= 4_000:
            h.runner.request_stop(signal.SIGINT)

    h.clock.on_sleep = on_sleep
    first_sample_ms: list[float] = []
    original_sample = h.adapter.sample_rgb

    def timed_sample(center, radius):
        first_sample_ms.append(h.clock.elapsed_ms())
        return original_sample(center, radius)

    h.adapter.sample_rgb = timed_sample
    h.runner.run()
    assert h.tags()[:4] == ["READY", "PAUSED", "RESUMED", "WATCHING"]
    assert first_sample_ms[0] - 1_000 >= 1_500 - 2  # full idle delay after the resume


def test_pause_toggles_are_counted_not_lost():
    h = Harness()
    h.runner.request_pause_toggle()
    h.runner.request_pause_toggle()  # pause + resume before the loop sees either: cancels out
    assert not h.runner.pause_toggle_pending
    h.runner.tick()
    assert h.runner.watcher.state is not State.PAUSED
    h.runner.request_pause_toggle()
    assert h.runner.pause_toggle_pending
    h.runner.tick()
    assert h.runner.watcher.state is State.PAUSED and not h.runner.pause_toggle_pending


def test_debug_paused_reports_cursor_only_when_it_moves():
    h = Harness(start_paused=True, log_level="DEBUG", timeline=[(1_000.0, (510, 400), None)])
    h.run(until_ms=3_000)
    paused_debug = [line for line in h.lines if "state=PAUSED" in line]
    assert [line.split("pos=")[1] for line in paused_debug] == ["(500, 400)", "(510, 400)"]
    assert h.adapter.sampled_points == []


# ---------------------------------------------------------------------- pre-dispatch guard
class HookedAdapter(MockAdapter):
    """Runs ``hook`` after the Nth bright sample (i.e. inside the tick that decides the click)."""

    def __init__(self, nth_bright: int, hook, **kwargs) -> None:
        super().__init__(**kwargs)
        self.nth_bright = nth_bright
        self.hook = hook
        self.bright_samples = 0

    def sample_rgb(self, center, radius):
        rgb = super().sample_rgb(center, radius)
        if rgb == BRIGHT:
            self.bright_samples += 1
            if self.bright_samples == self.nth_bright:
                self.hook(self)
        return rgb


def make_hooked(hook, **config):
    h = Harness(**config)
    h.adapter = HookedAdapter(4, hook, pos=(500, 400), rgb=DARK, timeline=CHANGE, clock=h.clock.elapsed_ms)
    h.runner.adapter = h.adapter
    return h


def test_stop_arriving_mid_tick_suppresses_the_click():
    h = make_hooked(lambda _a: None)
    h.adapter.hook = lambda _a: h.runner.request_stop(signal.SIGINT)
    code = h.runner.run()
    assert code == 130
    assert h.adapter.clicks == []
    assert "reason=shutdown" in h.output
    assert "Termination:      SIGINT received (clean)" in h.output


def test_pause_arriving_mid_tick_suppresses_the_click():
    h = make_hooked(lambda _a: None)
    h.adapter.hook = lambda _a: h.runner.request_pause_toggle()
    h.stop_at(8_000)
    h.runner.run()
    assert h.adapter.clicks == []
    assert "reason=paused" in h.output
    tags = h.tags()
    assert tags.index("SUPPRESS") < tags.index("PAUSED", 1)  # click dropped, then the pause applied


def test_cursor_moving_between_decision_and_dispatch_suppresses_the_click():
    def nudge(adapter):
        adapter.pos = (520, 400)  # moved 20 px after the step's cursor read

    h = make_hooked(nudge)
    h.stop_at(6_000)
    h.runner.run()
    assert h.adapter.clicks == []
    assert "reason=guard-moved" in h.output


def test_click_failure_is_reported_not_fatal():
    class Broken(MockAdapter):
        def click(self):
            raise RuntimeError("no input permission")

    h = Harness(timeline=CHANGE)
    h.adapter = Broken(pos=(500, 400), rgb=DARK, timeline=CHANGE, clock=h.clock.elapsed_ms)
    h.runner.adapter = h.adapter
    code = h.run(until_ms=6_000)
    assert code == 130
    assert "click_failed error=RuntimeError" in h.output
    assert "reason=click-error" in h.output
    assert h.runner.stats.clicks == 0


# ---------------------------------------------------------------------- logging format & noise
def test_every_log_line_has_fixed_columns():
    h = Harness(dry_run=True, log_level="DEBUG", timeline=CHANGE)
    h.run(until_ms=6_000)
    assert h.lines
    for line in h.lines:
        assert LINE_RE.match(line), line
        stamp, tag, _rest = line.split(" | ", 2)
        assert stamp == "15:40:12.104"
        assert len(tag) == 8


def test_steady_state_is_silent_at_info():
    h = Harness()
    h.run(until_ms=60_000)  # a full minute parked on an unchanging UI
    assert h.tags() == ["READY", "WATCHING"]


def test_mouse_travel_is_silent_at_info():
    timeline = [(t, (100 + t // 10, 300), None) for t in range(0, 8_000, 150)]
    h = Harness(timeline=timeline)
    h.run(until_ms=8_000)
    assert h.tags() == ["READY"]
    assert h.adapter.sampled_points == []


def test_flicker_logs_trigger_then_suppress_and_counts_it():
    timeline = [(CHANGE_AT, None, BRIGHT), (CHANGE_AT + 200, None, DARK)]
    h = Harness(timeline=timeline)
    h.run(until_ms=8_000)
    assert h.tags() == ["READY", "WATCHING", "TRIGGER", "SUPPRESS"]
    assert "reason=flicker" in h.lines[-1]
    assert "Suppressed:       1" in h.output
    assert h.adapter.clicks == []


def test_debug_emits_per_poll_telemetry_and_transitions():
    h = Harness(log_level="DEBUG", timeline=CHANGE)
    h.run(until_ms=4_000)
    tags = set(h.tags())
    assert {"ARMING", "WATCHING", "DEBUG", "TRIGGER", "CLICK", "COOLDOWN"} <= tags
    telemetry = [line for line in h.lines if "sample_delta=" in line]
    assert any("state=CONFIRMING" in line and "elapsed_persistence=150ms" in line for line in telemetry)


# ---------------------------------------------------------------------- summary & termination
def test_summary_block_format():
    h = Harness(sample_radius_px=0, timeline=CHANGE)
    code = h.run(until_ms=5_000, signum=signal.SIGTERM)
    assert code == 143
    block = h.output[h.output.index("--- RUNTIME SUMMARY ---") :].splitlines()
    assert block[0] == "--- RUNTIME SUMMARY ---"
    assert re.fullmatch(r"Duration:         00:00:0\d\.\d{3}", block[1])
    assert block[2:] == [
        "Target Region:    x=500 y=400 (1x1 px)",
        "Total Clicks:     1",
        "Suppressed:       0",
        "Dry-Run:          false",
        "Termination:      SIGTERM received (clean)",
        "-----------------------",
    ]
    assert h.output.endswith("-----------------------\n")
    assert "\n\n--- RUNTIME SUMMARY ---" in h.output  # starts on its own line after ^C


def test_summary_before_arming_shows_na_region():
    h = Harness(timeline=[(t, (t // 10, 0), None) for t in range(0, 3_000, 150)])
    h.run(until_ms=2_000)
    assert "Target Region:    n/a (3x3 px)" in h.output


def test_shutdown_suppresses_pending_confirmation():
    # persistence_ms also sets the settle time: armed at ~1500 + 5000 ms, change at 8000 ms.
    h = Harness(persistence_ms=5_000, timeline=[(8_000.0, None, BRIGHT)])
    h.run(until_ms=9_000)
    assert h.adapter.clicks == []
    assert "reason=shutdown" in h.output
    assert "Suppressed:       1" in h.output


def test_keyboard_interrupt_without_handler_is_treated_as_sigint():
    h = Harness()

    def interrupt(_clock):
        raise KeyboardInterrupt

    h.clock.on_sleep = interrupt
    assert h.runner.run() == 130
    assert "Termination:      SIGINT received (clean)" in h.output


def test_fmt_duration():
    assert fmt_duration(862.318) == "00:14:22.318"
    assert fmt_duration(0) == "00:00:00.000"


# ---------------------------------------------------------------------- I/O failures
def test_single_sample_failure_warns_and_rearms():
    h = Harness(timeline=[(5_000.0, None, BRIGHT)])
    h.adapter.fail_samples = 1  # the first baseline capture (~1.5 s) fails; re-arms at ~3 s
    h.run(until_ms=7_000)
    assert "| WARN     | sample_failed error=OSError" in h.output
    assert h.adapter.clicks == [(500, 400)]  # recovered and still worked


def test_repeated_sample_failures_are_fatal():
    h = Harness()
    h.adapter.fail_samples = 10_000
    code = h.run(until_ms=60_000)
    assert code == 1
    assert "| ERROR    | screen capture failed 5x in a row" in h.output
    assert "Termination:      fatal error (exit 1)" in h.output


def test_cursor_read_failure_drops_armed_baseline():
    class Flaky(MockAdapter):
        fail_next = False

        def cursor_pos(self):
            if self.fail_next:
                self.fail_next = False
                raise OSError("display asleep")
            return super().cursor_pos()

    h = Harness()
    h.adapter = Flaky(pos=(500, 400), rgb=DARK, clock=h.clock.elapsed_ms)
    h.runner.adapter = h.adapter

    def on_sleep(clock):
        if clock.elapsed_ms() >= 2_000 and h.runner.watcher.state is State.WATCHING and not hasattr(h, "_failed"):
            h._failed = True
            h.adapter.fail_next = True
        if clock.elapsed_ms() >= 2_400:
            h.runner.request_stop(signal.SIGINT)

    h.clock.on_sleep = on_sleep
    h.runner.run()
    assert "cursor_read_failed error=OSError" in h.output
    assert h.runner.watcher.baseline is None


# ---------------------------------------------------------------------- argparse & main()
def test_parser_supports_long_short_and_bundled_flags():
    parser = build_parser()
    args = parser.parse_args(["-pnv", "-c", "x.json"])
    assert (args.paused, args.dry_run, args.debug, args.config) == (True, True, True, "x.json")
    args = parser.parse_args(["--config=y.json", "--paused", "--dry-run", "--debug"])
    assert (args.paused, args.dry_run, args.debug, args.config) == (True, True, True, "y.json")


def test_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--config", "--paused", "--dry-run", "--debug", "--help", "SIGUSR1", "Ctrl+Break"):
        assert flag in out


def run_main(tmp_path: Path, argv, *, stop_ms: float = 3_000, adapter: MockAdapter | None = None):
    clock = FakeClock()
    out, err = io.StringIO(), io.StringIO()
    adapter = adapter or MockAdapter(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms, timeline=CHANGE)

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.elapsed_ms() >= stop_ms:
            # Real signal through the installed handler. raise_signal, not os.kill: on Windows
            # os.kill(pid, SIGINT) is TerminateProcess and would kill the test runner.
            signal.raise_signal(signal.SIGINT)

    code = main(
        argv,
        adapter_factory=lambda: adapter,
        stdout=out,
        stderr=err,
        search_dir=str(tmp_path),
        monotonic=clock.monotonic,
        sleep=sleep,
        wallclock=lambda: FIXED_WALLCLOCK,
    )
    return code, out.getvalue(), err.getvalue(), adapter


def test_main_real_sigint_handler_and_restoration(tmp_path: Path):
    before = signal.getsignal(signal.SIGINT)
    code, out, _err, adapter = run_main(tmp_path, ["--dry-run"], stop_ms=5_000)
    assert code == 130
    assert "Termination:      SIGINT received (clean)" in out
    assert adapter.closed and adapter.clicks == []
    assert signal.getsignal(signal.SIGINT) is before


def test_main_flags_override_config_files(tmp_path: Path):
    (tmp_path / "config.local.json").write_text(json.dumps({"start_paused": False, "log_level": "ERROR"}))
    code, out, _err, adapter = run_main(tmp_path, ["-pnv"], stop_ms=1_000)
    assert code == 130
    assert "dry_run=true" in out and "layers=defaults+local+cli" in out
    assert "| PAUSED   | reason=start" in out
    assert "| DEBUG    | state=PAUSED" in out
    assert adapter.sampled_points == []


def test_main_target_mode_ready_line(tmp_path: Path):
    cfg = tmp_path / "t.json"
    cfg.write_text(json.dumps({"target_x_px": 500, "target_y_px": 400}))
    code, out, _err, _adapter = run_main(tmp_path, ["-c", str(cfg)], stop_ms=1_000)
    assert code == 130
    assert "mode=target target=(500, 400)" in out
    assert "layers=defaults+custom" in out


def test_main_config_error_exits_2(tmp_path: Path):
    (tmp_path / "config.local.json").write_text(json.dumps({"cooldown_duration_ms": 1}))
    code, out, err, _adapter = run_main(tmp_path, [])
    assert code == 2
    assert "configuration error" in err and "renamed to 'cooldown_ms'" in err
    assert out == ""


def test_main_platform_error_exits_1(tmp_path: Path):
    class NoPermission(MockAdapter):
        def setup(self, *, dry_run):
            raise PlatformError("Screen Recording permission is missing")

    code, out, _err, adapter = run_main(tmp_path, [], adapter=NoPermission())
    assert code == 1
    assert "| ERROR    | Screen Recording permission is missing" in out
    assert adapter.closed


def test_main_installs_platform_pause_handler(tmp_path: Path):
    """SIGUSR1 on POSIX, SIGBREAK on Windows. Real SIGUSR1 delivery is covered in test_e2e_signals."""
    assert PAUSE_SIGNAL is not None
    clock = FakeClock()
    out = io.StringIO()
    adapter = MockAdapter(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms)
    toggled = {"done": False}

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.elapsed_ms() >= 500 and not toggled["done"]:
            toggled["done"] = True
            handler = signal.getsignal(PAUSE_SIGNAL)
            assert callable(handler), "pause handler not installed"
            handler(PAUSE_SIGNAL, None)
        if clock.elapsed_ms() >= 3_000:
            signal.raise_signal(signal.SIGINT)

    code = main(["--paused"], adapter_factory=lambda: adapter, stdout=out, search_dir=str(tmp_path),
                monotonic=clock.monotonic, sleep=sleep, wallclock=lambda: FIXED_WALLCLOCK)
    assert code == 130
    tags = [line.split(" | ")[1].strip() for line in out.getvalue().splitlines() if " | " in line]
    assert tags[:4] == ["READY", "PAUSED", "RESUMED", "WATCHING"]
    assert f"pause_signal={PAUSE_SIGNAL_NAME}" in out.getvalue()


def test_cursor_read_failure_during_settling_drops_the_candidate():
    class Flaky(MockAdapter):
        fail_next = False

        def cursor_pos(self):
            if self.fail_next:
                self.fail_next = False
                raise OSError("display asleep")
            return super().cursor_pos()

    h = Harness(log_level="DEBUG")
    h.adapter = Flaky(pos=(500, 400), rgb=DARK, clock=h.clock.elapsed_ms)
    h.runner.adapter = h.adapter
    seen = {}

    def on_sleep(clock):
        if h.runner.watcher.state is State.SETTLING and "failed" not in seen:
            seen["failed"] = True
            h.adapter.fail_next = True
        elif "failed" in seen and not h.adapter.fail_next and "state" not in seen:
            seen["state"] = h.runner.watcher.state  # right after the failed read was consumed
        if clock.elapsed_ms() >= 6_000:
            h.runner.request_stop(signal.SIGINT)

    h.clock.on_sleep = on_sleep
    h.runner.run()
    assert seen["state"] is State.ARMING  # the candidate was abandoned, not carried across the gap
    assert "reason=cursor-error" in h.output
    assert "WATCHING" in h.tags()  # and it re-armed afterwards


def test_settling_is_debug_only_and_info_output_is_unchanged():
    info = Harness(timeline=CHANGE)
    info.run(until_ms=CHANGE_AT + 1_000)
    assert info.tags() == ["READY", "WATCHING", "TRIGGER", "CLICK"]
    debug = Harness(timeline=CHANGE, log_level="DEBUG")
    debug.run(until_ms=CHANGE_AT + 1_000)
    settle_lines = [line for line in debug.lines if "| SETTLING |" in line]
    assert settle_lines and "reason=armed" in settle_lines[0]
    assert any("state=SETTLING" in line and "sample_delta=" in line for line in debug.lines)


def test_disappearance_guard_is_reported_as_a_suppress_line():
    """Prompt #1 is clicked and dismissed; #2 is clicked; #3 arrives inside the cooldown, so it
    becomes the baseline. When #3 times out, the change is logged and nothing is clicked."""
    timeline = [
        (3_000.0, None, BRIGHT),  # prompt #1 (clicked ~3.45 s)
        (3_600.0, None, DARK),  # dismissed by the click
        (7_000.0, None, BRIGHT),  # prompt #2 (clicked ~7.45 s)
        (7_600.0, None, DARK),  # dismissed
        (8_500.0, None, BRIGHT),  # prompt #3, inside the cooldown
        (12_000.0, None, DARK),  # #3 times out
    ]
    h = Harness(timeline=timeline)
    h.run(until_ms=14_000)
    assert h.tags() == ["READY"] + ["WATCHING", "TRIGGER", "CLICK"] * 2 + ["WATCHING", "TRIGGER", "SUPPRESS", "WATCHING"]
    suppress = next(line for line in h.lines if "| SUPPRESS |" in line)
    assert "reason=disappeared" in suppress and "elapsed_persistence=450ms" in suppress
    assert len(h.adapter.clicks) == 2
    assert "Total Clicks:     2" in h.output and "Suppressed:       1" in h.output
