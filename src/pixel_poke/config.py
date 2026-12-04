"""Config Loader: layered resolution plus strict type and bound validation.

Resolution order (SPEC.md §4.2), later layers override earlier ones key by key:

1. Built-in defaults (the ``Config`` dataclass defaults, identical to config.example.json)
2. ``config.example.json`` in the search directory, if present
3. ``config.local.json`` in the search directory, if present, OR an explicit ``--config`` file
4. CLI overrides (``--paused`` -> start_paused, ``--debug`` -> log_level)

All problems are collected and raised together as one ``ConfigError`` before any
platform API is touched.
"""

from __future__ import annotations

import difflib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

EXAMPLE_FILENAME = "config.example.json"
LOCAL_FILENAME = "config.local.json"
LOG_LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
MAX_COLOR_DISTANCE = math.sqrt(3 * 255**2)  # ~441.67: black <-> white


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration. Field defaults are the canonical defaults."""

    poll_interval_ms: int = 150
    idle_delay_ms: int = 1500
    move_tolerance_px: int = 3
    sample_radius_px: int = 1
    color_threshold: float = 25.0
    persistence_ms: int = 450
    cooldown_ms: int = 2000
    start_paused: bool = False
    log_level: str = "INFO"
    target_x_px: int | None = None
    target_y_px: int | None = None

    @property
    def target(self) -> tuple[int, int] | None:
        """Fixed-target override, or None for cursor-following mode."""
        if self.target_x_px is None or self.target_y_px is None:
            return None
        return (self.target_x_px, self.target_y_px)

    @property
    def patch_size_px(self) -> int:
        """Edge length of the sampled square patch: (2r + 1)."""
        return 2 * self.sample_radius_px + 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULTS: dict[str, Any] = {f.name: f.default for f in fields(Config)}


@dataclass(frozen=True)
class FieldSpec:
    kind: type
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] | None = None
    nullable: bool = False


SCHEMA: dict[str, FieldSpec] = {
    "poll_interval_ms": FieldSpec(int, 16, 2_000),
    "idle_delay_ms": FieldSpec(int, 250, 600_000),
    "move_tolerance_px": FieldSpec(int, 0, 50),
    "sample_radius_px": FieldSpec(int, 0, 25),
    "color_threshold": FieldSpec(float, 1.0, 441.0),
    "persistence_ms": FieldSpec(int, 50, 60_000),
    "cooldown_ms": FieldSpec(int, 250, 600_000),
    "start_paused": FieldSpec(bool),
    "log_level": FieldSpec(str, choices=LOG_LEVELS),
    "target_x_px": FieldSpec(int, -100_000, 100_000, nullable=True),
    "target_y_px": FieldSpec(int, -100_000, 100_000, nullable=True),
}

# Keys from earlier drafts of DESIGN-SYSTEM.md, mapped to their canonical replacement
# (None = intentionally unsupported) so stale configs fail loudly with a useful hint.
LEGACY_KEYS: dict[str, str | None] = {
    "persistence_threshold_ms": "persistence_ms",
    "cooldown_duration_ms": "cooldown_ms",
    "color_delta_threshold": "color_threshold",
    "click_button": None,  # only the primary button is ever clicked (SPEC.md §3.2)
    "log_timestamps": None,  # timestamps are always on (DESIGN-SYSTEM.md §3)
}

_TYPE_NAMES = {int: "an integer", float: "a number", bool: "a boolean", str: "a string"}

assert set(SCHEMA) == set(DEFAULTS), "SCHEMA and Config fields must match"


class ConfigError(Exception):
    """One or more configuration problems; ``problems`` lists each one."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class LoadedConfig:
    config: Config
    layers: tuple[str, ...]  # short layer names for the READY line; never full paths


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _check_field(key: str, value: Any, source: str) -> tuple[Any, str | None]:
    """Validate one key/value; return (normalized_value, problem_or_None)."""
    spec = SCHEMA[key]
    where = f"{source}: '{key}'"

    if value is None:
        if spec.nullable:
            return None, None
        return value, f"{where} must be {_TYPE_NAMES[spec.kind]} (got null)"

    if spec.kind is bool:
        if type(value) is not bool:
            return value, f"{where} must be a boolean (got {_json_type_name(value)})"
        return value, None

    if spec.kind is str:
        if not isinstance(value, str):
            return value, f"{where} must be a string (got {_json_type_name(value)})"
        normalized = value.strip().upper()
        if spec.choices and normalized not in spec.choices:
            return value, f"{where} must be one of {', '.join(spec.choices)} (got {value!r})"
        return normalized, None

    # Numeric fields. bool is a subclass of int in Python: reject it explicitly.
    if spec.kind is int:
        if type(value) is not int:
            return value, f"{where} must be an integer (got {_json_type_name(value)} {value!r})"
    else:  # float
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value, f"{where} must be a number (got {_json_type_name(value)} {value!r})"
        value = float(value)
        if not math.isfinite(value):
            return value, f"{where} must be finite"

    if spec.minimum is not None and value < spec.minimum:
        return value, f"{where} must be >= {spec.minimum:g} (got {value!r})"
    if spec.maximum is not None and value > spec.maximum:
        return value, f"{where} must be <= {spec.maximum:g} (got {value!r})"
    return value, None


def _unknown_key_problem(key: str, source: str) -> str:
    if key in LEGACY_KEYS:
        replacement = LEGACY_KEYS[key]
        if replacement is None:
            return f"{source}: '{key}' is not supported in pixel-poke"
        return f"{source}: unknown key '{key}' (renamed to '{replacement}')"
    close = difflib.get_close_matches(key, SCHEMA.keys(), n=1, cutoff=0.6)
    hint = f" (did you mean '{close[0]}'?)" if close else ""
    return f"{source}: unknown key '{key}'{hint}"


def validate_layer(raw: Mapping[str, Any], source: str) -> tuple[dict[str, Any], list[str]]:
    """Validate the keys present in one layer. Returns (normalized_values, problems)."""
    values: dict[str, Any] = {}
    problems: list[str] = []
    for key, value in raw.items():
        if key not in SCHEMA:
            problems.append(_unknown_key_problem(key, source))
            continue
        normalized, problem = _check_field(key, value, source)
        if problem:
            problems.append(problem)
        else:
            values[key] = normalized
    return values, problems


def _cross_field_problems(merged: Mapping[str, Any]) -> list[str]:
    problems = []
    poll = merged["poll_interval_ms"]
    if merged["idle_delay_ms"] < poll:
        problems.append("'idle_delay_ms' must be >= 'poll_interval_ms'")
    if merged["persistence_ms"] < poll:
        problems.append(
            "'persistence_ms' must be >= 'poll_interval_ms' "
            "(a change must be confirmed by at least two consecutive samples)"
        )
    if (merged["target_x_px"] is None) != (merged["target_y_px"] is None):
        problems.append("'target_x_px' and 'target_y_px' must be set together (or both null)")
    return problems


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token} is not allowed")


def read_json_object(path: Path, label: str) -> dict[str, Any]:
    """Read a JSON file that must contain a top-level object."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError([f"{label}: cannot read file ({exc.strerror or type(exc).__name__})"]) from exc
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ConfigError([f"{label}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"]) from exc
    except ValueError as exc:
        raise ConfigError([f"{label}: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ConfigError([f"{label}: top level must be a JSON object (got {_json_type_name(data)})"])
    return data


def build_config(
    layers: list[tuple[str, Mapping[str, Any]]],
) -> Config:
    """Merge (source_label, raw_mapping) layers over DEFAULTS and validate."""
    merged = dict(DEFAULTS)
    problems: list[str] = []
    for source, raw in layers:
        values, layer_problems = validate_layer(raw, source)
        problems.extend(layer_problems)
        merged.update(values)
    if not problems:
        problems.extend(_cross_field_problems(merged))
    if problems:
        raise ConfigError(problems)
    return Config(**merged)


def load_config(
    config_path: str | Path | None = None,
    *,
    search_dir: str | Path | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> LoadedConfig:
    """Resolve and validate configuration per SPEC.md §4.2."""
    base = Path(search_dir) if search_dir is not None else Path.cwd()
    layers: list[tuple[str, Mapping[str, Any]]] = []
    names: list[str] = ["defaults"]

    example = base / EXAMPLE_FILENAME
    if example.is_file():
        layers.append((EXAMPLE_FILENAME, read_json_object(example, EXAMPLE_FILENAME)))
        names.append("example")

    if config_path is not None:
        explicit = Path(config_path)
        label = explicit.name or str(explicit)
        if not explicit.is_file():
            raise ConfigError([f"--config: file not found: {config_path}"])
        layers.append((label, read_json_object(explicit, label)))
        names.append("custom")
    else:
        local = base / LOCAL_FILENAME
        if local.is_file():
            layers.append((LOCAL_FILENAME, read_json_object(local, LOCAL_FILENAME)))
            names.append("local")

    if overrides:
        layers.append(("cli", overrides))
        names.append("cli")

    return LoadedConfig(config=build_config(layers), layers=tuple(names))
