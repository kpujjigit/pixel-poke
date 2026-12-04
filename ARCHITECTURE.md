# ARCHITECTURE.md — System Architecture

Comprehensive engineering architecture and platform design specification for the `pixel-poke` automation daemon.

## 1. High-Level Structure

The application is structured as a single-process local daemon and CLI utility separated into five decoupled modules. This design guarantees that hardware and OS-specific APIs remain strictly isolated from timing, calculation, and state transition algorithms.

| Module | Source | Core Responsibility | Key Invariants & Dependencies |
| :---- | :---- | :---- | :---- |
| **Config Loader** | `src/pixel_poke/config.py` | Configuration ingestion and validation | Reads defaults, overlays `config.example.json` and `config.local.json`, strictly enforces type assertions and value boundaries. |
| **Platform Adapter** | `src/pixel_poke/platform.py` | OS-level I/O abstraction layer | Provides cursor telemetry, screen sampling, and virtual mouse input via native macOS (`CoreGraphics`) or Windows (`user32.dll` / GDI) APIs, reached through the pinned `mss` (capture) and `pynput` (cursor & click) libraries. |
| **Watcher State Machine** | `src/pixel_poke/watcher.py` | Deterministic transition & math engine | Zero OS dependencies; fully deterministic state transitions evaluated via monotonic timestamps and pixel delta calculations. |
| **CLI Entrypoint** | `src/pixel_poke/cli.py`, `__main__.py` | Process runtime orchestration | Signal handling (`SIGINT`, `SIGTERM`), argument parsing, daemon execution loop, and structured stdout event logging. |
| **Telemetry** | `src/pixel_poke/telemetry.py` | Optional Sentry error & log reporting | Off unless `SENTRY_DSN` is set; reads only `SENTRY_DSN` / `SENTRY_ENVIRONMENT` from the environment or `.env`; forwards `INFO`+ log lines and runtime failures with privacy-hardened SDK options (`SECURITY.md` §4). Never on the decision path. |

### Module Breakdown

#### 1.1 Config Loader

- **Hierarchical Resolution:** Loads system defaults, merges explicit overrides from `config.example.json`, and finally layers local operator overrides from `config.local.json`. An explicit `--config <path>` replaces the `config.local.json` layer; CLI flags (`--paused`, `--debug`) are applied last.
- **Schema Validation:** Enforces strict boundary ranges (e.g., non-negative delays, non-negative pixel sample radius where `0` = 1×1, variance thresholds) and rejects invalid types and unknown keys at initialization prior to platform attachment.

#### 1.2 Platform Adapter (`macOS` / `Windows`)

- **Cursor Polling:** Queries active cursor coordinates `(x, y)` in consistent physical screen coordinates, applying Per-Monitor DPI scaling transformations where applicable.
- **Surface Sampling:** Captures a `(2r + 1) × (2r + 1)` bounding box centered strictly on `(x, y)`, clipped to the monitor containing the cursor, and computes an averaged RGB tuple to minimize noise from micro-animations or subpixel anti-aliasing.
- **Event Dispatch:** Dispatches synthetic single primary left-click events at the current pointer position `(x, y)`. The adapter never moves the pointer.
- **Mock Adapter:** `MockAdapter` implements the same interface with scripted cursor positions and colors, and records clicks instead of dispatching them.
- **Browser Adapter (development only):** `practice/headless_run.py` implements the interface over a headless Chromium page (`practice/target.html`), so the unmodified runner and watcher can be exercised against real rendered pixels, animations, and clicks. It lives outside the package and is never shipped.

#### 1.3 Watcher State Machine

- Encapsulates the complete detection and decision lifecycle: `MOVING`, `ARMING`, `SETTLING`, `WATCHING`, `CONFIRMING`, `COOLDOWN`, and `PAUSED`.
- Consumes discrete time deltas and telemetry payloads (`current_time`, `cursor_pos`, `sampled_rgb`). Sampling is injected as a callable, so the screen is read only in states that need it (`SETTLING`, `WATCHING`, `CONFIRMING`, and the first `persistence_ms` of `COOLDOWN` for the dismissal check).
- **Stable baselines:** a baseline is never a single sample. `SETTLING` accepts it only after the patch holds within `color_threshold` of a candidate for `persistence_ms`, the same rule that rejects flicker as a trigger, so a transient on screen at arming or re-baselining time is never baked in.
- **Disappearance guard:** the watcher remembers the background and the clicked color of the last click that was seen to dismiss its prompt (the patch returned to the pre-click color within `persistence_ms` of the click, read during the start of `COOLDOWN`). A persistent change that returns to that background, or leaves a baseline that looks like the clicked prompt, is suppressed (`reason=disappeared`) and re-settled instead of clicked. The memory is per watch point and is dropped on movement, pause, and reset.
- Contains no network, file, or platform system calls, enabling pure automated unit test coverage.

#### 1.4 CLI Entrypoint

- Registers clean interrupt listeners for `SIGINT` and `SIGTERM`, plus a pause toggle (`SIGUSR1` on POSIX, `SIGBREAK` on Windows). Handlers only set flags; the loop acts on them at safe points, so a click's press/release pair is never torn.
- Manages command-line options (dry-run modes, logging verbosity, custom configuration paths).
- Drives the main event poll loop and pipes structured metrics to stdout.
- Runs the pre-dispatch guard (stop flag, pending pause, live cursor position) before every click.

#### 1.5 Telemetry

- **Opt-in resolution:** merges the process environment over `.env` (environment wins, even when empty) and initializes `sentry_sdk` only when a DSN results. Without one, a no-op reporter is used and the SDK is never initialized.
- **Log forwarding:** the CLI's `EventLog` hands every printed line at `INFO`+ to the reporter, which sends it as a Sentry log (with `key=value` fields as attributes) and records it as a breadcrumb. A failing reporter is ignored; the console line is already written.
- **Issue capture:** the `Runner` reports fatal runtime errors, unexpected exceptions, and click-dispatch failures; `main()` reports exceptions that escape before it re-raises them. The client is flushed and closed (at most 2 s) before the process exits.
- **Isolation:** the watcher and platform adapter know nothing about reporting. Tests inject an in-memory transport and run with `SENTRY_DSN` set empty, so the suite never sends data.

## 2. Data Flow

The runtime loop evaluates input signals on a controlled schedule. The state machine operates as a pure transformation pipe receiving inputs and emitting discrete lifecycle events:

```text
[Config JSON] -> Config Loader -> RuntimeConfig
                                       |
[OS Mouse API] -> Cursor Pos -------+  v
[OS Screen API]-> Pixel Patch -> Watcher State Machine -> [Decision: None | Click | Re-baseline]
                                                               |
                                                               +-> [OS Click API] (if not dry-run/paused)
                                                               +-> [Stdout Logger] -> [Sentry logs] (opt-in, INFO+)
```

### Execution Pipeline

- **Telemetry Ingestion:** At each tick of the event loop, the CLI queries the platform adapter for cursor position `(x, y)`.
- **Movement Delta Check:** If cursor coordinates move beyond `move_tolerance_px` of the rest point, state resets immediately to `MOVING`.
- **Region Sampling:** If coordinates remain stationary across the configured `idle_delay_ms`, the screen region around `(x, y)` is read every poll, and the baseline is accepted once it has held steady for `persistence_ms`.
- **Decision Evaluation:** The state machine processes the pixel buffer. If color variations exceed defined tolerances across `persistence_ms`, a `Click` action is issued.
- **Side-Effect Dispatch:** The CLI receives the decision, delegates the primary click to the platform adapter (unless operating under dry-run mode or paused), logs the event, and enters `COOLDOWN`.

## 3. Timing & Determinism

Reliable operation across diverse host operating systems requires strict clock and state separation:

- **Monotonic Clocks:** All internal scheduling, state lifetimes, and delay verifications must exclusively consume monotonic system timers (`time.monotonic()` or `time.monotonic_ns()`). Wall-clock interfaces (`time.time()`) are prohibited to eliminate vulnerability to NTP synchronization, leap seconds, or manual clock alterations. (Log-line timestamps are display-only local wall-clock values and never feed scheduling.)
- **Scheduler Slack:** Duration gates (`idle_delay_ms`, `persistence_ms`, `cooldown_ms`) are compared with a fixed 2 ms tolerance (`TIMING_SLACK_MS`). OS sleeps wake slightly early or late and float timestamps carry rounding error, so three 150 ms polls can measure 449.99 ms. Without the tolerance, a 450 ms persistence would randomly need a fourth poll (600 ms). The tolerance is bounded, so no gate is ever shortened by more than 2 ms.
- **Deterministic Testability:** The state machine receives monotonic timestamps as parameter arguments rather than invoking internal system clocks. This allows test suites to fast-forward time, simulate arbitrary frame cadences, and assert millisecond-accurate boundary transitions across `idle_delay_ms`, `persistence_ms`, and `cooldown_ms`.
- **Mock Providers:** Platform adapters implement an abstract interface allowing complete replacement with mock cursor positions and synthetic frame buffers for reproducible end-to-end regression suites.

## 4. Platform Nuances

Platform-specific graphical systems introduce coordinate system and security variations that must be handled transparently by adapters.

| Platform | Architectural Nuance | Implementation Requirement |
| :---- | :---- | :---- |
| **macOS** | Security & Privacy Permissions | Process host (Terminal, iTerm2, or native binary) must be granted **Screen Recording** (`CoreGraphics` display stream access) and **Accessibility** (`AXUIElement` / synthetic event synthesis) permissions. The adapter preflights both at startup (`CGPreflightScreenCaptureAccess`, `AXIsProcessTrustedWithOptions`) and exits with remediation steps if they are missing (Accessibility is only a warning under `--dry-run`). |
| **macOS** | Retina Display Scaling | Screen pixel coordinates must be mapped correctly between points and physical backing pixels. Cursor positions and pixel capture buffers must account for Retina density scale factors (2×) to avoid capture offset errors. `pynput` reports points and `mss` 10.x captures at nominal (point) resolution, so cursor and capture share one coordinate space; the patch is averaged over every returned pixel, which keeps the result scale-independent. |
| **Windows** | Per-Monitor DPI Awareness | The daemon must declare DPI awareness (e.g., `SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)`) at boot, before `mss` or `pynput` initialize, falling back to `SetProcessDpiAwareness(2)` and then `SetProcessDPIAware()`. |
| **Windows** | Multi-Monitor Desktop Geometry | Virtual screen boundaries can span negative coordinate offsets. Cursor fetching via `GetCursorPos` and capture via `BitBlt` must maintain coordinate system parity across disparate monitor scaling configs (e.g., 100%, 125%, 150%). |
