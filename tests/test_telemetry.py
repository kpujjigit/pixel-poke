"""Sentry reporting: opt-in settings, privacy defaults, log forwarding, and error capture.

Everything is captured by an in-memory transport: no test ever contacts a Sentry server.
"""

from __future__ import annotations

import io
import json
import os
import signal
import socket
import warnings
from pathlib import Path

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from pixel_poke import telemetry
from pixel_poke.cli import EventLog, main
from pixel_poke.platform import MockAdapter
from pixel_poke.telemetry import (
    SentryTelemetry,
    Telemetry,
    TelemetrySettings,
    log_attributes,
    read_env_file,
    resolve_settings,
    scrub,
    start_telemetry,
)

from conftest import BRIGHT, DARK, FIXED_WALLCLOCK, FakeClock

FAKE_DSN = "https://publickey@o0.ingest.us.sentry.io/0"  # well-formed, never contacted
AUTH_TOKEN = "sntrys_not_a_real_token_for_tests"


class CaptureTransport(Transport):
    """Keeps envelopes in memory instead of sending them."""

    def __init__(self, options=None) -> None:
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)

    def items(self, kind: str) -> list[dict]:
        return [item.payload.json for env in self.envelopes for item in env.items if item.type == kind]

    @property
    def logs(self) -> list[dict]:
        return [log for batch in self.items("log") for log in batch["items"]]

    @property
    def events(self) -> list[dict]:
        return self.items("event")

    def dump(self) -> str:
        return json.dumps([self.items(kind) for kind in ("event", "log")])


@pytest.fixture(autouse=True)
def _reset_sentry():
    yield
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


# ---------------------------------------------------------------------- .env + settings
def test_env_file_parsing_keeps_only_runtime_keys(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text(
        "# Sentry\n"
        f"SENTRY_AUTH_TOKEN={AUTH_TOKEN}\n"
        "SENTRY_ORG=acme\n"
        "export SENTRY_DSN='https://k@o1.ingest.sentry.io/2'\n"
        "SENTRY_ENVIRONMENT=dev   # inline comment\n"
        "\n"
        "not a key value line\n",
        encoding="utf-8",
    )
    assert read_env_file(env) == {"SENTRY_DSN": "https://k@o1.ingest.sentry.io/2", "SENTRY_ENVIRONMENT": "dev"}


def test_env_file_missing_is_empty(tmp_path: Path):
    assert read_env_file(tmp_path / ".env") == {}


def test_env_file_double_quotes_keep_hash(tmp_path: Path):
    (tmp_path / ".env").write_text('SENTRY_ENVIRONMENT="lab #2"\n', encoding="utf-8")
    assert read_env_file(tmp_path / ".env") == {"SENTRY_ENVIRONMENT": "lab #2"}


@pytest.mark.parametrize(
    ("environ", "file_dsn", "expected"),
    [
        ({}, None, TelemetrySettings()),
        ({}, FAKE_DSN, TelemetrySettings(dsn=FAKE_DSN, source=".env")),
        ({"SENTRY_DSN": FAKE_DSN}, None, TelemetrySettings(dsn=FAKE_DSN, source="env")),
        ({"SENTRY_DSN": "https://other@o2.ingest.sentry.io/3"}, FAKE_DSN, TelemetrySettings(dsn="https://other@o2.ingest.sentry.io/3", source="env")),
        ({"SENTRY_DSN": ""}, FAKE_DSN, TelemetrySettings()),  # empty env var = kill switch
    ],
)
def test_settings_precedence(tmp_path: Path, environ, file_dsn, expected):
    if file_dsn:
        (tmp_path / ".env").write_text(f"SENTRY_DSN={file_dsn}\n", encoding="utf-8")
    settings, warnings = resolve_settings(environ, tmp_path)
    assert settings == expected and warnings == []
    assert settings.enabled == bool(expected.dsn)


def test_environment_resolves_independently(tmp_path: Path):
    (tmp_path / ".env").write_text(f"SENTRY_DSN={FAKE_DSN}\nSENTRY_ENVIRONMENT=from-file\n", encoding="utf-8")
    settings, _ = resolve_settings({"SENTRY_ENVIRONMENT": "from-env"}, tmp_path)
    assert (settings.dsn, settings.environment) == (FAKE_DSN, "from-env")


def test_unreadable_env_file_warns_and_disables(tmp_path: Path):
    (tmp_path / ".env").mkdir()  # a directory where the file should be: read fails
    settings, warnings = resolve_settings({}, tmp_path)
    assert not settings.enabled
    assert len(warnings) == 1 and warnings[0].startswith("sentry_disabled reason=env_file_unreadable")


# ---------------------------------------------------------------------- start_telemetry
def test_disabled_without_dsn_never_initializes():
    reporter, warnings = start_telemetry(TelemetrySettings())
    assert type(reporter) is Telemetry and reporter.status == "off" and warnings == []
    assert not sentry_sdk.get_client().is_active()


def test_bad_dsn_warns_and_keeps_running():
    reporter, warnings = start_telemetry(TelemetrySettings(dsn="not-a-dsn", source="env"))
    assert reporter.status == "off"
    assert warnings == ["sentry_disabled reason=init_failed error=BadDsn"]


def test_privacy_options():
    transport = CaptureTransport()
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no deprecated options
        reporter, _ = start_telemetry(TelemetrySettings(dsn=FAKE_DSN, environment="test"), transport=transport)
    assert isinstance(reporter, SentryTelemetry)
    options = sentry_sdk.get_client().options
    assert options["data_collection"]["user_info"] is False
    assert options["data_collection"]["stack_frame_variables"] is False
    assert options["server_name"] == "pixel-poke"
    assert options["enable_logs"] is True
    assert options["release"] == f"pixel-poke@{telemetry.__version__}"
    assert options["environment"] == "test"
    assert "argv" not in sentry_sdk.get_client().integrations


# ---------------------------------------------------------------------- helpers
def test_log_attributes_parse_fields_and_numbers():
    attrs = log_attributes("CLICK", "pos=(1420, 880) delta=68.4 persistence=450ms -> cooldown=2000ms")
    assert attrs == {
        "pixel_poke.tag": "CLICK",
        "pixel_poke.pos": "(1420, 880)",
        "pixel_poke.delta": 68.4,
        "pixel_poke.persistence": "450ms",
        "pixel_poke.cooldown": "2000ms",
    }
    assert log_attributes("READY", "pid=42")["pixel_poke.pid"] == 42


def test_scrub_replaces_home_everywhere():
    event = {"a": "/home/alice/x.py", "b": ["see /home/alice/y"], "c": {"d": 3}}
    assert scrub(event, home="/home/alice") == {"a": "~/x.py", "b": ["see ~/y"], "c": {"d": 3}}
    assert scrub("/x", home="/") == "/x"  # never collapse every path


def test_failing_sink_never_breaks_logging():
    def broken(*_args):
        raise RuntimeError("sink down")

    stream = io.StringIO()
    EventLog(stream, sink=broken).info("WATCHING", "pos=(1, 2)")
    assert "WATCHING | pos=(1, 2)" in stream.getvalue()


# ---------------------------------------------------------------------- end to end through main()
def run_with_sentry(tmp_path: Path, argv, adapter: MockAdapter, clock: FakeClock, *, stop_ms: float = 6_000):
    (tmp_path / ".env").write_text(f"SENTRY_DSN={FAKE_DSN}\nSENTRY_AUTH_TOKEN={AUTH_TOKEN}\n", encoding="utf-8")
    transport = CaptureTransport()
    out = io.StringIO()

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.elapsed_ms() >= stop_ms:
            signal.raise_signal(signal.SIGINT)

    code = main(
        argv,
        adapter_factory=lambda: adapter,
        stdout=out,
        stderr=io.StringIO(),
        search_dir=str(tmp_path),
        monotonic=clock.monotonic,
        sleep=sleep,
        wallclock=lambda: FIXED_WALLCLOCK,
        environ={},  # settings come from the tmp .env only
        telemetry_factory=lambda settings: start_telemetry(settings, transport=transport),
    )
    return code, out.getvalue(), transport


def test_dry_run_forwards_info_lines_but_not_debug(tmp_path: Path):
    clock = FakeClock()
    adapter = MockAdapter(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms, timeline=[(3_000.0, None, BRIGHT)])
    code, out, transport = run_with_sentry(tmp_path, ["--dry-run", "--debug"], adapter, clock)

    assert code == 130
    assert "telemetry=sentry" in out and "DEBUG    |" in out  # debug lines do print locally
    tags = [log["attributes"]["pixel_poke.tag"]["value"] for log in transport.logs]
    assert tags[:4] == ["READY", "WATCHING", "TRIGGER", "DRY-RUN"]
    assert "DEBUG" not in tags and "ARMING" not in tags  # DEBUG-level lines stay local
    dry_run = next(log for log in transport.logs if log["attributes"]["pixel_poke.tag"]["value"] == "DRY-RUN")
    assert dry_run["level"] == "info" and dry_run["body"].startswith("DRY-RUN [WOULD CLICK] pos=(500, 400)")
    assert dry_run["attributes"]["pixel_poke.delta"]["type"] == "double"
    assert dry_run["attributes"]["server.address"]["value"] == "pixel-poke"
    assert transport.events == []  # a clean run reports no issues


def test_nothing_identifying_leaves_the_machine(tmp_path: Path):
    clock = FakeClock()
    adapter = MockAdapter(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms, timeline=[(3_000.0, None, BRIGHT)])
    config = tmp_path / "my-config.json"
    config.write_text("{}", encoding="utf-8")
    _code, _out, transport = run_with_sentry(tmp_path, ["--dry-run", "-c", str(config)], adapter, clock)
    payload = transport.dump()
    assert transport.logs
    assert AUTH_TOKEN not in payload and "SENTRY_AUTH_TOKEN" not in os.environ
    hostname = socket.gethostname()
    if len(hostname) > 3:
        assert hostname not in payload
    assert str(tmp_path) not in payload  # no argv, no working-directory paths


def test_fatal_capture_error_becomes_an_issue_without_locals(tmp_path: Path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(telemetry, "_home", lambda: str(repo.parent))
    clock = FakeClock()
    adapter = MockAdapter(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms)
    adapter.fail_samples = 10**6  # every capture fails -> fatal after MAX_SAMPLE_FAILURES
    # Each failure resets the watcher, which re-arms after idle_delay_ms: 5 failures ~ 7.5 s.
    code, out, transport = run_with_sentry(tmp_path, ["--dry-run"], adapter, clock, stop_ms=30_000)

    assert code == 1 and "ERROR    | screen capture failed" in out
    (event,) = transport.events
    exceptions = event["exception"]["values"]
    assert [e["type"] for e in exceptions][-1] == "_FatalError"
    frames = [f for e in exceptions for f in e.get("stacktrace", {}).get("frames", [])]
    assert frames and all("vars" not in f for f in frames)
    ours = [f["abs_path"] for f in frames if "pixel_poke" in f.get("abs_path", "")]
    assert ours and all(path.startswith("~") for path in ours), ours  # home directory scrubbed
    assert event["server_name"] == "pixel-poke" and event["release"].startswith("pixel-poke@")
    assert event["tags"]["dry_run"] == "true" and event["tags"]["mode"] == "cursor"
    assert event["contexts"]["pixel_poke_config"]["persistence_ms"] == 450
    breadcrumbs = [crumb["category"] for crumb in event["breadcrumbs"]["values"]]
    assert "pixel_poke.ready" in breadcrumbs  # the issue carries the run's recent log lines


def test_click_failure_is_reported(tmp_path: Path):
    class BrokenClick(MockAdapter):
        def click(self) -> None:
            raise OSError("synthetic event rejected")

    clock = FakeClock()
    adapter = BrokenClick(pos=(500, 400), rgb=DARK, clock=clock.elapsed_ms, timeline=[(3_000.0, None, BRIGHT)])
    code, out, transport = run_with_sentry(tmp_path, [], adapter, clock)

    assert code == 130 and "WARN     | click_failed error=OSError" in out
    assert [e["exception"]["values"][-1]["type"] for e in transport.events] == ["OSError"]
    warn = [log for log in transport.logs if log["attributes"]["pixel_poke.tag"]["value"] == "WARN"]
    assert warn and warn[0]["level"] == "warn"


def test_platform_error_is_logged_not_raised(tmp_path: Path):
    from pixel_poke.platform import PlatformError

    def refuse():
        raise PlatformError("Screen Recording permission is missing")

    (tmp_path / ".env").write_text(f"SENTRY_DSN={FAKE_DSN}\n", encoding="utf-8")
    transport = CaptureTransport()
    code = main(
        [],
        adapter_factory=refuse,
        stdout=io.StringIO(),
        search_dir=str(tmp_path),
        environ={},
        telemetry_factory=lambda s: start_telemetry(s, transport=transport),
    )
    assert code == 1
    errors = [log for log in transport.logs if log["level"] == "error"]
    assert errors and "Screen Recording permission is missing" in errors[0]["body"]
    assert transport.events == []  # an expected setup refusal is a log line, not an issue


def test_unexpected_crash_outside_the_loop_is_reported_then_raised(tmp_path: Path):
    def explode():
        raise ZeroDivisionError("boom")

    (tmp_path / ".env").write_text(f"SENTRY_DSN={FAKE_DSN}\n", encoding="utf-8")
    transport = CaptureTransport()
    with pytest.raises(ZeroDivisionError):
        main(
            [],
            adapter_factory=explode,
            stdout=io.StringIO(),
            search_dir=str(tmp_path),
            environ={},
            telemetry_factory=lambda s: start_telemetry(s, transport=transport),
        )
    assert [e["exception"]["values"][-1]["type"] for e in transport.events] == ["ZeroDivisionError"]


def test_ready_line_reports_off_by_default(tmp_path: Path):
    clock = FakeClock()
    out = io.StringIO()

    def sleep(seconds):
        clock.sleep(seconds)
        signal.raise_signal(signal.SIGINT)

    main(
        ["--paused"],
        adapter_factory=lambda: MockAdapter(pos=(1, 1), rgb=DARK, clock=clock.elapsed_ms),
        stdout=out,
        search_dir=str(tmp_path),
        monotonic=clock.monotonic,
        sleep=sleep,
    )
    assert "telemetry=off" in out.getvalue()
