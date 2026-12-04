"""Optional Sentry reporting: runtime failures become issues, INFO+ log lines become Sentry logs.

Reporting is off unless a DSN is configured. Settings come from the process environment or
from a git-ignored ``.env`` file in the working directory (next to ``config.local.json``). The
process environment wins, even when empty, so ``SENTRY_DSN= pixel-poke`` disables reporting
for a single run.

Only ``ENV_KEYS`` are read. The same ``.env`` may hold ``SENTRY_AUTH_TOKEN``, ``SENTRY_ORG``,
and ``SENTRY_PROJECT`` for ``sentry-cli`` release management; this process never reads them.

Privacy (SECURITY.md §4): what leaves the machine is the same non-semantic metrics the
console shows, plus exception types and stack traces. There are no local variables, no
argv, no hostname, and no default PII, and the home directory is replaced with ``~``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pixel_poke import __version__

ENV_FILE = ".env"
ENV_KEYS = ("SENTRY_DSN", "SENTRY_ENVIRONMENT")
FORWARDED_LEVELS = {"INFO": "info", "WARN": "warning", "ERROR": "error"}  # DEBUG stays local
SERVER_NAME = "pixel-poke"  # sent instead of the hostname the SDK would otherwise report
FLUSH_TIMEOUT_S = 2.0
_FIELD = re.compile(r"([a-z_]+)=(\([^)]*\)|\S+)")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


# ---------------------------------------------------------------------- settings
def read_env_file(path: Path, keys: tuple[str, ...] = ENV_KEYS) -> dict[str, str]:
    """Read ``KEY=VALUE`` lines from a .env file, keeping only ``keys``.

    Handles blank lines, ``#`` comments, an optional ``export`` prefix, single or double
    quotes, and inline `` #`` comments on unquoted values. A missing file yields ``{}``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in keys:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


@dataclass(frozen=True)
class TelemetrySettings:
    dsn: str = ""
    environment: str | None = None
    source: str = "none"  # where the DSN came from: "env", ".env", or "none"

    @property
    def enabled(self) -> bool:
        return bool(self.dsn)


def resolve_settings(environ: Mapping[str, str], search_dir: str | Path) -> tuple[TelemetrySettings, list[str]]:
    """Merge the process environment over ``<search_dir>/.env``. Returns (settings, warnings)."""
    warnings: list[str] = []
    try:
        from_file = read_env_file(Path(search_dir) / ENV_FILE)
    except (OSError, UnicodeDecodeError) as exc:
        warnings.append(f"sentry_disabled reason=env_file_unreadable error={type(exc).__name__}")
        from_file = {}

    def pick(key: str) -> tuple[str, str]:
        if key in environ:
            return environ[key].strip(), "env"
        if key in from_file:
            return from_file[key].strip(), ENV_FILE
        return "", "none"

    dsn, source = pick("SENTRY_DSN")
    environment, _ = pick("SENTRY_ENVIRONMENT")
    settings = TelemetrySettings(dsn=dsn, environment=environment or None, source=source if dsn else "none")
    return settings, warnings


# ---------------------------------------------------------------------- scrubbing
def _home() -> str:
    try:
        return str(Path.home())
    except (RuntimeError, KeyError):
        return ""


def scrub(value: Any, home: str | None = None) -> Any:
    """Replace the home directory with ``~`` in every string of a nested event payload."""
    home = _home() if home is None else home
    if len(home) <= 1:  # unknown or "/": nothing meaningful to strip
        return value
    if isinstance(value, str):
        return value.replace(home, "~")
    if isinstance(value, dict):
        return {key: scrub(item, home) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item, home) for item in value]
    return value


def _before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    return scrub(event)


def _before_send_log(log: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    return scrub(log)


def log_attributes(tag: str, message: str) -> dict[str, Any]:
    """``key=value`` fields of a log line as Sentry log attributes (numbers stay numeric)."""
    attributes: dict[str, Any] = {"pixel_poke.tag": tag}
    for key, raw in _FIELD.findall(message):
        value: Any = raw
        if _NUMBER.fullmatch(raw):
            value = float(raw) if "." in raw else int(raw)
        attributes[f"pixel_poke.{key}"] = value
    return attributes


# ---------------------------------------------------------------------- reporters
class Telemetry:
    """Reporting disabled: every call is a no-op."""

    status = "off"

    def log(self, level: str, tag: str, message: str) -> None:
        return None

    def capture_exception(self, exc: BaseException) -> None:
        return None

    def set_run_context(self, tags: Mapping[str, str], config: Mapping[str, Any]) -> None:
        return None

    def close(self) -> None:
        return None


class SentryTelemetry(Telemetry):
    """Forwards log lines and exceptions to an initialized ``sentry_sdk``."""

    status = "sentry"

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk

    def log(self, level: str, tag: str, message: str) -> None:
        severity = FORWARDED_LEVELS.get(level)
        if severity is None:
            return
        body = f"{tag} {message}".strip()
        getattr(self._sdk.logger, severity)(body, attributes=log_attributes(tag, message))
        self._sdk.add_breadcrumb(category=f"pixel_poke.{tag.lower()}", message=message, level=severity)

    def capture_exception(self, exc: BaseException) -> None:
        self._sdk.capture_exception(exc)

    def set_run_context(self, tags: Mapping[str, str], config: Mapping[str, Any]) -> None:
        for key, value in tags.items():
            self._sdk.set_tag(key, value)
        self._sdk.set_context("pixel_poke_config", dict(config))

    def close(self) -> None:
        # close() flushes queued events and logs first, waiting at most FLUSH_TIMEOUT_S.
        self._sdk.get_client().close(timeout=FLUSH_TIMEOUT_S)


def start_telemetry(settings: TelemetrySettings, *, transport: Any = None) -> tuple[Telemetry, list[str]]:
    """Initialize Sentry if a DSN is configured. Returns (telemetry, warnings).

    A bad DSN or a missing SDK never stops pixel-poke: reporting stays off and a warning
    is returned for the console. ``transport`` is an injection point for tests.
    """
    if not settings.enabled:
        return Telemetry(), []
    try:
        import sentry_sdk
        from sentry_sdk.integrations.argv import ArgvIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration
    except ImportError:
        return Telemetry(), ["sentry_disabled reason=sdk_missing"]

    options: dict[str, Any] = dict(
        dsn=settings.dsn,
        release=f"pixel-poke@{__version__}",
        environment=settings.environment,
        server_name=SERVER_NAME,
        # No user identity and no stack-frame local variables (supersedes send_default_pii).
        data_collection={"user_info": False, "stack_frame_variables": False},
        enable_logs=True,
        before_send=_before_send,
        before_send_log=_before_send_log,
        # argv can hold a --config path (and so a username); the run's flags are sent as tags.
        disabled_integrations=[ArgvIntegration],
        # Third-party stdlib logging stays out of Sentry Logs; only pixel-poke's lines go there.
        integrations=[LoggingIntegration(sentry_logs_level=None)],
        shutdown_timeout=FLUSH_TIMEOUT_S,
    )
    if transport is not None:
        options["transport"] = transport
    try:
        sentry_sdk.init(**options)
    except Exception as exc:  # e.g. BadDsn: keep running without reporting
        return Telemetry(), [f"sentry_disabled reason=init_failed error={type(exc).__name__}"]
    return SentryTelemetry(sentry_sdk), []


StartTelemetry = Callable[[TelemetrySettings], "tuple[Telemetry, list[str]]"]
