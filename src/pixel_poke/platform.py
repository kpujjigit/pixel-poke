"""Platform Adapter: the only module that touches the OS screen, cursor, or input APIs.

* ``PlatformAdapter`` - the abstract interface the CLI depends on
* ``MacOSAdapter`` / ``WindowsAdapter`` - mss (capture) + pynput (cursor & click)
* ``MockAdapter`` - scripted cursor/color timeline for tests and headless smoke runs

Real backends are imported lazily inside ``setup()`` so this module imports cleanly on
any OS (tests run headless with the mock adapter).

Pixel data never leaves memory: a capture is reduced to one averaged RGB tuple
immediately and the raw buffer is dropped (SECURITY.md §3).
"""

from __future__ import annotations

import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from pixel_poke.watcher import RGB, Point

Monitor = Mapping[str, int]  # mss-style: left, top, width, height


class PlatformError(RuntimeError):
    """Fatal platform problem. ``str(exc)`` is safe to print (no screen or env data)."""


class PlatformAdapter(ABC):
    """OS I/O boundary. All coordinates are in the cursor's native screen space."""

    name = "abstract"

    def setup(self, *, dry_run: bool) -> list[str]:
        """Prepare OS resources. Returns non-fatal warnings; raises PlatformError if unusable."""
        return []

    @abstractmethod
    def cursor_pos(self) -> Point:
        """Current cursor position as integer screen coordinates."""

    @abstractmethod
    def sample_rgb(self, center: Point, radius: int) -> RGB:
        """Average RGB of the (2r+1)x(2r+1) patch centered on ``center``."""

    @abstractmethod
    def click(self) -> None:
        """Single primary (left) click at the current pointer position. Never moves the pointer."""

    def close(self) -> None:
        """Release OS resources. Safe to call more than once."""


# ---------------------------------------------------------------------- pure helpers
def average_rgb(rgb: bytes | bytearray | memoryview) -> RGB:
    """Average packed 24-bit RGB triples per channel."""
    data = bytes(rgb)
    count = len(data) // 3
    if count == 0 or len(data) % 3:
        raise ValueError("expected a non-empty buffer of packed RGB triples")
    return (sum(data[0::3]) / count, sum(data[1::3]) / count, sum(data[2::3]) / count)


def _contains(monitor: Monitor, point: Point) -> bool:
    x, y = point
    return (
        monitor["left"] <= x < monitor["left"] + monitor["width"]
        and monitor["top"] <= y < monitor["top"] + monitor["height"]
    )


def find_monitor(point: Point, monitors: Sequence[Monitor]) -> Monitor | None:
    """First monitor containing ``point`` (mss list: index 0 is the virtual union, skip it)."""
    for monitor in monitors[1:]:
        if _contains(monitor, point):
            return monitor
    return None


def patch_region(center: Point, radius: int, bounds: Monitor) -> dict[str, int]:
    """The (2r+1)^2 patch around ``center``, clipped to ``bounds`` (stays centered, may shrink).

    ``center`` is clamped into ``bounds`` first, so the result is never empty.
    """
    left_b, top_b = bounds["left"], bounds["top"]
    right_b, bottom_b = left_b + bounds["width"], top_b + bounds["height"]
    if right_b <= left_b or bottom_b <= top_b:
        raise ValueError("monitor bounds are empty")
    x = min(max(center[0], left_b), right_b - 1)
    y = min(max(center[1], top_b), bottom_b - 1)
    left, top = max(x - radius, left_b), max(y - radius, top_b)
    right, bottom = min(x + radius + 1, right_b), min(y + radius + 1, bottom_b)
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


# ---------------------------------------------------------------------- real adapters
class _MssPynputAdapter(PlatformAdapter):
    """Shared mss + pynput implementation; subclasses add OS-specific preflight."""

    def __init__(self) -> None:
        self._sct: Any = None
        self._mouse: Any = None
        self._button: Any = None
        self._monitors: list[Monitor] = []

    def setup(self, *, dry_run: bool) -> list[str]:
        try:
            import mss
            from pynput.mouse import Button, Controller
        except ImportError as exc:  # pragma: no cover - depends on the host OS
            raise PlatformError(
                f"missing dependency '{exc.name}'; run: pip install -e .  (inside the project venv)"
            ) from exc
        self._sct = mss.MSS()
        self._mouse = Controller()
        self._button = Button.left
        self._refresh_monitors()
        return []

    def _refresh_monitors(self) -> None:
        self._monitors = [dict(m) for m in self._sct.monitors]

    def cursor_pos(self) -> Point:
        x, y = self._mouse.position
        return (int(round(x)), int(round(y)))

    def sample_rgb(self, center: Point, radius: int) -> RGB:
        bounds = find_monitor(center, self._monitors)
        if bounds is None:
            self._refresh_monitors()  # display hot-plug / arrangement change
            bounds = find_monitor(center, self._monitors) or self._monitors[0]
        shot = self._sct.grab(patch_region(center, radius, bounds))
        return average_rgb(shot.rgb)

    def click(self) -> None:
        self._mouse.click(self._button, 1)

    def close(self) -> None:
        if self._sct is not None:
            self._sct.close()
            self._sct = None


class MacOSAdapter(_MssPynputAdapter):
    """macOS: CoreGraphics capture + Quartz events. Coordinates are points (Retina-safe)."""

    name = "macos"

    def setup(self, *, dry_run: bool) -> list[str]:
        warnings = check_macos_permissions(dry_run=dry_run)
        return warnings + super().setup(dry_run=dry_run)


class WindowsAdapter(_MssPynputAdapter):
    """Windows: GDI capture + SendInput, with per-monitor DPI awareness declared first."""

    name = "windows"

    def __init__(self) -> None:
        super().__init__()
        self.dpi_awareness = "unknown"

    def setup(self, *, dry_run: bool) -> list[str]:
        # Must precede mss/pynput init so every API sees physical pixels.
        self.dpi_awareness = enable_per_monitor_dpi_awareness()
        warnings = []
        if self.dpi_awareness not in ("per-monitor-v2", "per-monitor"):
            warnings.append(
                f"dpi_awareness={self.dpi_awareness}; cursor and capture may be offset on scaled monitors"
            )
        return warnings + super().setup(dry_run=dry_run)


# ---------------------------------------------------------------------- macOS preflight
_MACOS_SCREEN_HELP = (
    "Screen Recording permission is missing for this terminal app. Grant it in "
    "System Settings > Privacy & Security > Screen & System Audio Recording, then restart the terminal."
)
_MACOS_AX_HELP = (
    "Accessibility permission is missing for this terminal app. Grant it in "
    "System Settings > Privacy & Security > Accessibility, then restart the terminal."
)


def check_macos_permissions(
    *,
    dry_run: bool,
    screen_check: Callable[[], bool | None] | None = None,
    ax_check: Callable[[bool], bool | None] | None = None,
) -> list[str]:
    """Preflight Screen Recording and Accessibility. Raises PlatformError when unusable.

    Without Screen Recording, macOS silently returns wallpaper-only pixels, so it is fatal.
    Without Accessibility, synthetic clicks are silently dropped: fatal unless dry-run.
    ``None`` from a check means "could not determine" and yields a warning.
    """
    screen_check = screen_check or _macos_screen_capture_allowed
    ax_check = ax_check or _macos_accessibility_trusted
    warnings: list[str] = []

    screen_ok = screen_check()
    if screen_ok is False:
        raise PlatformError(_MACOS_SCREEN_HELP)
    if screen_ok is None:
        warnings.append("could not verify Screen Recording permission")

    ax_ok = ax_check(not dry_run)  # only raise the system prompt when clicks are needed
    if ax_ok is False:
        if not dry_run:
            raise PlatformError(_MACOS_AX_HELP)
        warnings.append("Accessibility permission missing; acceptable for --dry-run (no clicks are sent)")
    if ax_ok is None:
        warnings.append("could not verify Accessibility permission")
    return warnings


def _macos_screen_capture_allowed() -> bool | None:  # pragma: no cover - macOS only
    try:
        import Quartz  # provided by pyobjc-framework-Quartz (a pynput dependency)
    except ImportError:
        return None
    preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    if preflight is None:
        return None  # macOS < 10.15: no Screen Recording gate exists
    if preflight():
        return True
    request = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
    if request is not None:
        request()  # shows the system prompt once and lists the app in System Settings
    return False


def _macos_accessibility_trusted(prompt: bool) -> bool | None:  # pragma: no cover - macOS only
    try:  # provided by pyobjc-framework-ApplicationServices (a pynput dependency)
        from HIServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
    except ImportError:
        try:
            from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
        except ImportError:
            return None
    # With prompt=True the system dialog appears only when trust is missing.
    return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: prompt}))


# ---------------------------------------------------------------------- Windows DPI
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_PROCESS_PER_MONITOR_DPI_AWARE = 2
_AWARENESS_LABELS = {0: "unaware", 1: "system", 2: "per-monitor"}


def enable_per_monitor_dpi_awareness(windll: Any = None) -> str:
    """Declare per-monitor DPI awareness (V2 if available). Returns the effective level.

    ``windll`` is injectable for tests; defaults to ``ctypes.windll``.
    """
    import ctypes

    if windll is None:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return "unavailable"
    user32 = windll.user32

    set_ctx = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if set_ctx is not None:  # Windows 10 1703+
        set_ctx.argtypes = [ctypes.c_void_p]
        set_ctx.restype = ctypes.c_int
        if set_ctx(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return "per-monitor-v2"
        # Fails with ACCESS_DENIED when awareness was already fixed (e.g. by a manifest):
        # report what is actually in effect.
        current = _query_dpi_awareness(user32, ctypes)
        if current is not None:
            return current

    shcore = getattr(windll, "shcore", None)
    set_awareness = getattr(shcore, "SetProcessDpiAwareness", None) if shcore is not None else None
    if set_awareness is not None:  # Windows 8.1+
        if set_awareness(_PROCESS_PER_MONITOR_DPI_AWARE) == 0:
            return "per-monitor"

    set_aware = getattr(user32, "SetProcessDPIAware", None)
    if set_aware is not None and set_aware():  # Vista+
        return "system"
    return "unaware"


def _query_dpi_awareness(user32: Any, ctypes: Any) -> str | None:
    get_ctx = getattr(user32, "GetThreadDpiAwarenessContext", None)
    get_awareness = getattr(user32, "GetAwarenessFromDpiAwarenessContext", None)
    if get_ctx is None or get_awareness is None:
        return None
    get_ctx.restype = ctypes.c_void_p
    get_awareness.argtypes = [ctypes.c_void_p]
    get_awareness.restype = ctypes.c_int
    return _AWARENESS_LABELS.get(get_awareness(get_ctx()), "unknown")


# ---------------------------------------------------------------------- mock adapter
Keyframe = tuple[float, Point | None, RGB | None]


class MockAdapter(PlatformAdapter):
    """Scripted adapter: no OS access. Records clicks instead of dispatching them.

    Drive it either by assigning ``pos`` / ``rgb`` between ticks, or with a ``timeline`` of
    ``(t_ms, pos_or_None, rgb_or_None)`` keyframes applied as ``clock()`` (ms) passes them.
    ``rgb`` may also be a callable ``(center) -> RGB`` for position-dependent colors.
    """

    name = "mock"

    def __init__(
        self,
        pos: Point = (100, 100),
        rgb: RGB | Callable[[Point], RGB] = (0.0, 0.0, 0.0),
        *,
        timeline: Iterable[Keyframe] = (),
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.pos = pos
        self.rgb = rgb
        self._timeline = sorted(timeline, key=lambda k: k[0])
        self._clock = clock
        self.clicks: list[Point] = []
        self.sampled_points: list[Point] = []
        self.cursor_reads = 0
        self.setup_calls = 0
        self.closed = False
        self.fail_samples = 0  # raise on the next N samples (error-path tests)

    def setup(self, *, dry_run: bool) -> list[str]:
        self.setup_calls += 1
        return []

    def _advance(self) -> None:
        if self._clock is None:
            return
        now = self._clock()
        while self._timeline and self._timeline[0][0] <= now:
            _, pos, rgb = self._timeline.pop(0)
            if pos is not None:
                self.pos = pos
            if rgb is not None:
                self.rgb = rgb

    def cursor_pos(self) -> Point:
        self._advance()
        self.cursor_reads += 1
        return self.pos

    def sample_rgb(self, center: Point, radius: int) -> RGB:
        self._advance()
        if self.fail_samples > 0:
            self.fail_samples -= 1
            raise OSError("mock capture failure")
        self.sampled_points.append(center)
        return self.rgb(center) if callable(self.rgb) else self.rgb

    def click(self) -> None:
        self.clicks.append(self.pos)

    def close(self) -> None:
        self.closed = True


def create_adapter(platform_name: str | None = None) -> PlatformAdapter:
    """Adapter for the running OS. Raises PlatformError on unsupported platforms."""
    name = platform_name or sys.platform
    if name == "darwin":
        return MacOSAdapter()
    if name == "win32":
        return WindowsAdapter()
    raise PlatformError(f"unsupported platform '{name}': pixel-poke supports macOS and Windows only")
