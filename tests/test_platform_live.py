"""Opt-in live OS checks for the real adapters: read-only, and they never click.

Enabled with PIXEL_POKE_LIVE_OS=1 (CI sets it on its macOS and Windows runners). They
exercise the OS calls that unit tests can only fake: Windows DPI awareness, cursor reads,
patch capture, and the macOS permission preflight APIs (queried without prompting).
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("PIXEL_POKE_LIVE_OS") != "1", reason="set PIXEL_POKE_LIVE_OS=1 to run live OS checks"
)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
macos_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
PER_MONITOR = ("per-monitor-v2", "per-monitor")


# ---------------------------------------------------------------------- Windows
@windows_only
def test_windows_dpi_awareness_is_per_monitor_and_idempotent():
    from pixel_poke.platform import enable_per_monitor_dpi_awareness

    assert enable_per_monitor_dpi_awareness() in PER_MONITOR
    # A second call takes the "already set" path, which queries the effective awareness.
    assert enable_per_monitor_dpi_awareness() in PER_MONITOR


@windows_only
def test_windows_adapter_reads_cursor_and_samples_without_clicking():
    from pixel_poke.platform import WindowsAdapter

    adapter = WindowsAdapter()
    try:
        assert adapter.setup(dry_run=True) == []  # no weak-DPI warning
        assert adapter.dpi_awareness in PER_MONITOR
        x, y = adapter.cursor_pos()
        assert isinstance(x, int) and isinstance(y, int)
        for rgb in (
            adapter.sample_rgb((x, y), 1),
            adapter.sample_rgb((x, y), 0),
            adapter.sample_rgb((10**6, 10**6), 2),  # far off-screen: clipped, not an error
        ):
            assert len(rgb) == 3 and all(0.0 <= channel <= 255.0 for channel in rgb)
    finally:
        adapter.close()


# ---------------------------------------------------------------------- macOS
@macos_only
def test_macos_permission_apis_resolve_without_prompting():
    import Quartz

    from pixel_poke.platform import _macos_accessibility_trusted

    preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    assert callable(preflight), "CGPreflightScreenCaptureAccess missing from pyobjc Quartz"
    assert preflight() in (True, False)
    # None would mean neither HIServices nor ApplicationServices exposed the AX API.
    assert _macos_accessibility_trusted(prompt=False) in (True, False)


@macos_only
def test_macos_cursor_and_display_enumeration():
    import mss
    from pynput.mouse import Controller

    with mss.MSS() as sct:
        monitors = sct.monitors
    assert len(monitors) >= 2  # index 0 is the virtual union, then one per display
    x, y = Controller().position
    assert isinstance(x, (int, float)) and isinstance(y, (int, float))
