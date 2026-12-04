"""Platform layer: pure geometry/averaging helpers, preflight logic, DPI fallbacks, mock adapter."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pixel_poke.platform import (
    MacOSAdapter,
    MockAdapter,
    PlatformError,
    WindowsAdapter,
    average_rgb,
    check_macos_permissions,
    create_adapter,
    enable_per_monitor_dpi_awareness,
    find_monitor,
    patch_region,
)

PRIMARY = {"left": 0, "top": 0, "width": 1920, "height": 1080}
LEFT_OF_PRIMARY = {"left": -2560, "top": -360, "width": 2560, "height": 1440}  # negative virtual coords
VIRTUAL = {"left": -2560, "top": -360, "width": 4480, "height": 1440}
MONITORS = [VIRTUAL, PRIMARY, LEFT_OF_PRIMARY]


# ---------------------------------------------------------------------- averaging
def test_average_rgb_per_channel():
    buf = bytes([10, 20, 30, 30, 40, 50])
    assert average_rgb(buf) == (20.0, 30.0, 40.0)


def test_average_rgb_3x3_patch():
    buf = bytes([255, 0, 0] * 8 + [0, 0, 255])
    r, g, b = average_rgb(buf)
    assert r == pytest.approx(255 * 8 / 9) and g == 0 and b == pytest.approx(255 / 9)


@pytest.mark.parametrize("buf", [b"", b"\x01\x02"])
def test_average_rgb_rejects_bad_buffers(buf):
    with pytest.raises(ValueError):
        average_rgb(buf)


# ---------------------------------------------------------------------- geometry
def test_patch_region_centered_interior():
    assert patch_region((100, 200), 1, PRIMARY) == {"left": 99, "top": 199, "width": 3, "height": 3}
    assert patch_region((100, 200), 0, PRIMARY) == {"left": 100, "top": 200, "width": 1, "height": 1}


def test_patch_region_clips_at_screen_edge():
    assert patch_region((0, 0), 1, PRIMARY) == {"left": 0, "top": 0, "width": 2, "height": 2}
    assert patch_region((1919, 1079), 2, PRIMARY) == {"left": 1917, "top": 1077, "width": 3, "height": 3}


def test_patch_region_negative_coordinates():
    assert patch_region((-1, -360), 1, LEFT_OF_PRIMARY) == {"left": -2, "top": -360, "width": 2, "height": 2}


def test_patch_region_clamps_center_outside_bounds():
    region = patch_region((5000, -50), 1, PRIMARY)
    assert region == {"left": 1918, "top": 0, "width": 2, "height": 2}


def test_find_monitor_skips_virtual_union():
    assert find_monitor((10, 10), MONITORS) is PRIMARY
    assert find_monitor((-100, 0), MONITORS) is LEFT_OF_PRIMARY
    assert find_monitor((1920, 0), MONITORS) is None  # right edge is exclusive


# ---------------------------------------------------------------------- adapter selection
def test_create_adapter_per_platform():
    assert isinstance(create_adapter("darwin"), MacOSAdapter)
    assert isinstance(create_adapter("win32"), WindowsAdapter)
    with pytest.raises(PlatformError, match="macOS and Windows only"):
        create_adapter("linux")


# ---------------------------------------------------------------------- macOS preflight
def test_macos_missing_screen_recording_is_fatal():
    with pytest.raises(PlatformError, match="Screen Recording"):
        check_macos_permissions(dry_run=True, screen_check=lambda: False, ax_check=lambda prompt: True)


def test_macos_missing_accessibility_fatal_unless_dry_run():
    with pytest.raises(PlatformError, match="Accessibility"):
        check_macos_permissions(dry_run=False, screen_check=lambda: True, ax_check=lambda prompt: False)
    warnings = check_macos_permissions(dry_run=True, screen_check=lambda: True, ax_check=lambda prompt: False)
    assert any("dry-run" in w for w in warnings)


def test_macos_accessibility_prompt_only_when_clicking():
    prompts = []
    check_macos_permissions(dry_run=True, screen_check=lambda: True, ax_check=lambda p: prompts.append(p) or True)
    check_macos_permissions(dry_run=False, screen_check=lambda: True, ax_check=lambda p: prompts.append(p) or True)
    assert prompts == [False, True]


def test_macos_unknown_permission_state_warns():
    warnings = check_macos_permissions(dry_run=False, screen_check=lambda: None, ax_check=lambda prompt: None)
    assert len(warnings) == 2


# ---------------------------------------------------------------------- Windows DPI awareness
def fn(result, calls=None, name=""):
    """A plain function (attribute-assignable like a ctypes function) returning ``result``."""

    def f(*args):
        if calls is not None:
            calls.append(name)
        return result

    return f


def test_dpi_v2_preferred():
    calls: list[str] = []
    windll = SimpleNamespace(
        user32=SimpleNamespace(SetProcessDpiAwarenessContext=fn(1, calls, "v2")),
        shcore=SimpleNamespace(SetProcessDpiAwareness=fn(0, calls, "shcore")),
    )
    assert enable_per_monitor_dpi_awareness(windll) == "per-monitor-v2"
    assert calls == ["v2"]


def test_dpi_v2_already_set_reports_effective_awareness():
    windll = SimpleNamespace(
        user32=SimpleNamespace(
            SetProcessDpiAwarenessContext=fn(0),
            GetThreadDpiAwarenessContext=fn(1234),
            GetAwarenessFromDpiAwarenessContext=fn(2),
        )
    )
    assert enable_per_monitor_dpi_awareness(windll) == "per-monitor"


def test_dpi_falls_back_to_shcore_then_system():
    windll = SimpleNamespace(user32=SimpleNamespace(), shcore=SimpleNamespace(SetProcessDpiAwareness=fn(0)))
    assert enable_per_monitor_dpi_awareness(windll) == "per-monitor"
    windll = SimpleNamespace(user32=SimpleNamespace(SetProcessDPIAware=fn(1)))
    assert enable_per_monitor_dpi_awareness(windll) == "system"
    assert enable_per_monitor_dpi_awareness(SimpleNamespace(user32=SimpleNamespace())) == "unaware"


# ---------------------------------------------------------------------- mock adapter
def test_mock_adapter_timeline_and_click_recording():
    now = {"ms": 0.0}
    mock = MockAdapter(
        pos=(1, 1),
        rgb=(0.0, 0.0, 0.0),
        clock=lambda: now["ms"],
        timeline=[(100.0, (5, 5), None), (200.0, None, (9.0, 9.0, 9.0))],
    )
    assert mock.cursor_pos() == (1, 1)
    now["ms"] = 150
    assert mock.cursor_pos() == (5, 5)
    assert mock.sample_rgb((5, 5), 1) == (0.0, 0.0, 0.0)
    now["ms"] = 250
    assert mock.sample_rgb((5, 5), 1) == (9.0, 9.0, 9.0)
    mock.click()
    assert mock.clicks == [(5, 5)]
    mock.fail_samples = 1
    with pytest.raises(OSError):
        mock.sample_rgb((5, 5), 1)
    assert mock.sample_rgb((5, 5), 1) == (9.0, 9.0, 9.0)
