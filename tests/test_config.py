"""Config Loader: layering precedence, strict types, bounds, and helpful errors."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pixel_poke.config import DEFAULTS, Config, ConfigError, build_config, load_config

REPO = Path(__file__).resolve().parents[1]


def write(path: Path, data) -> Path:
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def problems_of(excinfo) -> str:
    return "\n".join(excinfo.value.problems)


# ---------------------------------------------------------------------- defaults & precedence
def test_defaults_match_example_file():
    example = json.loads((REPO / "config.example.json").read_text())
    assert example == DEFAULTS
    assert Config().to_dict() == DEFAULTS


def test_no_files_yields_defaults(tmp_path: Path):
    loaded = load_config(search_dir=tmp_path)
    assert loaded.config == Config()
    assert loaded.layers == ("defaults",)


def test_example_then_local_override_precedence(tmp_path: Path):
    write(tmp_path / "config.example.json", {"cooldown_ms": 3000, "poll_interval_ms": 100})
    write(tmp_path / "config.local.json", {"cooldown_ms": 4000})
    loaded = load_config(search_dir=tmp_path)
    assert loaded.config.cooldown_ms == 4000  # local beats example
    assert loaded.config.poll_interval_ms == 100  # example beats defaults
    assert loaded.config.idle_delay_ms == 1500  # untouched default
    assert loaded.layers == ("defaults", "example", "local")


def test_explicit_config_replaces_local_layer(tmp_path: Path):
    write(tmp_path / "config.example.json", {"poll_interval_ms": 100})
    write(tmp_path / "config.local.json", {"cooldown_ms": 4000})
    custom = write(tmp_path / "custom.json", {"cooldown_ms": 5000})
    loaded = load_config(custom, search_dir=tmp_path)
    assert loaded.config.cooldown_ms == 5000
    assert loaded.config.poll_interval_ms == 100  # example layer still applies
    assert loaded.layers == ("defaults", "example", "custom")


def test_explicit_config_must_exist(tmp_path: Path):
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.json", search_dir=tmp_path)
    assert "file not found" in problems_of(exc)


def test_cli_overrides_beat_every_file(tmp_path: Path):
    write(tmp_path / "config.local.json", {"start_paused": False, "log_level": "ERROR"})
    loaded = load_config(search_dir=tmp_path, overrides={"start_paused": True, "log_level": "DEBUG"})
    assert loaded.config.start_paused is True
    assert loaded.config.log_level == "DEBUG"
    assert loaded.layers[-1] == "cli"


# ---------------------------------------------------------------------- strict types
@pytest.mark.parametrize(
    ("key", "value", "fragment"),
    [
        ("poll_interval_ms", True, "must be an integer"),  # bool is not an int
        ("poll_interval_ms", "150", "must be an integer"),  # numeric strings rejected
        ("poll_interval_ms", 150.0, "must be an integer"),  # floats rejected for int fields
        ("color_threshold", "25", "must be a number"),
        ("color_threshold", False, "must be a number"),
        ("start_paused", 1, "must be a boolean"),
        ("start_paused", "false", "must be a boolean"),
        ("log_level", 20, "must be a string"),
        ("log_level", "VERBOSE", "must be one of"),
        ("cooldown_ms", None, "got null"),
        ("target_x_px", 1.5, "must be an integer"),
    ],
)
def test_type_violations_rejected(key, value, fragment):
    with pytest.raises(ConfigError) as exc:
        build_config([("test.json", {key: value})])
    assert fragment in problems_of(exc)
    assert f"'{key}'" in problems_of(exc)


def test_int_accepted_for_float_field_and_log_level_normalized():
    cfg = build_config([("t", {"color_threshold": 30, "log_level": "debug"})])
    assert cfg.color_threshold == 30.0 and isinstance(cfg.color_threshold, float)
    assert cfg.log_level == "DEBUG"


def test_non_finite_numbers_rejected(tmp_path: Path):
    write(tmp_path / "config.local.json", '{"color_threshold": NaN}')
    with pytest.raises(ConfigError) as exc:
        load_config(search_dir=tmp_path)
    assert "non-finite" in problems_of(exc)


# ---------------------------------------------------------------------- bounds & cross-field
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("poll_interval_ms", 5),
        ("poll_interval_ms", 5000),
        ("idle_delay_ms", 100),
        ("move_tolerance_px", -1),
        ("sample_radius_px", -1),
        ("sample_radius_px", 26),
        ("color_threshold", 0.5),
        ("color_threshold", 500.0),
        ("persistence_ms", 10),
        ("cooldown_ms", 0),
        ("target_x_px", 10_000_000),
    ],
)
def test_out_of_bounds_rejected(key, value):
    with pytest.raises(ConfigError) as exc:
        build_config([("t", {key: value, "target_y_px": 0} if key == "target_x_px" else {key: value})])
    assert f"'{key}' must be" in problems_of(exc)


def test_radius_zero_and_negative_targets_are_valid():
    cfg = build_config([("t", {"sample_radius_px": 0, "target_x_px": -1920, "target_y_px": -40})])
    assert cfg.patch_size_px == 1
    assert cfg.target == (-1920, -40)


def test_persistence_shorter_than_poll_rejected():
    with pytest.raises(ConfigError) as exc:
        build_config([("t", {"poll_interval_ms": 500, "persistence_ms": 300})])
    assert "'persistence_ms' must be >= 'poll_interval_ms'" in problems_of(exc)


def test_idle_delay_shorter_than_poll_rejected():
    with pytest.raises(ConfigError) as exc:
        build_config([("t", {"poll_interval_ms": 1000, "idle_delay_ms": 500, "persistence_ms": 1000})])
    assert "'idle_delay_ms' must be >= 'poll_interval_ms'" in problems_of(exc)


def test_target_requires_both_coordinates():
    with pytest.raises(ConfigError) as exc:
        build_config([("t", {"target_x_px": 100})])
    assert "must be set together" in problems_of(exc)


def test_target_property_and_cursor_mode_default():
    assert Config().target is None
    assert Config(target_x_px=1, target_y_px=2).target == (1, 2)
    assert Config().patch_size_px == 3


# ---------------------------------------------------------------------- unknown keys & file errors
def test_legacy_design_system_keys_get_rename_hints():
    with pytest.raises(ConfigError) as exc:
        build_config([("old.json", {"cooldown_duration_ms": 2000, "persistence_threshold_ms": 450, "click_button": "left"})])
    text = problems_of(exc)
    assert "'cooldown_duration_ms' (renamed to 'cooldown_ms')" in text
    assert "'persistence_threshold_ms' (renamed to 'persistence_ms')" in text
    assert "'click_button' is not supported" in text


def test_typo_gets_did_you_mean():
    with pytest.raises(ConfigError) as exc:
        build_config([("t", {"poll_intervall_ms": 150})])
    assert "did you mean 'poll_interval_ms'" in problems_of(exc)


def test_all_problems_reported_together_with_source():
    with pytest.raises(ConfigError) as exc:
        build_config([("config.local.json", {"poll_interval_ms": "x", "cooldown_ms": -5, "bogus": 1})])
    assert len(exc.value.problems) == 3
    assert all(p.startswith("config.local.json:") for p in exc.value.problems)


def test_invalid_json_reports_position(tmp_path: Path):
    write(tmp_path / "config.local.json", '{"poll_interval_ms": 150,}')
    with pytest.raises(ConfigError) as exc:
        load_config(search_dir=tmp_path)
    assert "invalid JSON at line 1" in problems_of(exc)


def test_top_level_must_be_object(tmp_path: Path):
    write(tmp_path / "config.local.json", "[1, 2]")
    with pytest.raises(ConfigError) as exc:
        load_config(search_dir=tmp_path)
    assert "top level must be a JSON object" in problems_of(exc)
