# DESIGN-SYSTEM.md — CLI & Terminal Output Design Rules

Specification for the user interface, command ergonomics, stream logging conventions, and configuration architecture of the `pixel-poke` binary.

## 1. Interface Philosophy

`pixel-poke` is an ergonomic, headless developer utility engineered for low cognitive load and zero UI intrusion. It executes locally via flags, signals, and flat configuration manifests.

- **High Signal-to-Noise Ratio:** Output conveys concrete changes in system or watcher state. Continuous loop telemetry is suppressed by default.
- **Scan-Friendly Stream:** Every log event conforms to fixed column offsets, making real-time grep filtering, log aggregation, and visual inspection seamless.
- **Non-Destructive by Default:** Diagnostic tooling and safe execution primitives (`--dry-run`) prevent unintentional platform side-effects.

## 2. CLI Flags & Ergonomics

Flags accept standard POSIX syntax, supporting long and short options along with optional value assignments (`--config=path`, `-c path`, bundled short flags such as `-pnv`).

| Flag | Argument | Description | Default |
| :---- | :---- | :---- | :---- |
| `--config`, `-c` | `<path>` | Path to target configuration file. Replaces the `config.local.json` layer. | Layers `config.example.json`, then `config.local.json` (both optional, working directory). |
| `--paused`, `-p` | None | Initial state flag. Starts engine in `PAUSED` mode. | Starts active (`ARMING` → `SETTLING` → `WATCHING` once the cursor is idle). |
| `--dry-run`, `-n` | None | Evaluates triggers without dispatching OS mouse clicks. | `false` (real input events enabled). |
| `--debug`, `-v` | None | Enables high-frequency per-poll telemetry and frame diffs. | `false` (state/click events only). |
| `--help`, `-h` | None | Emits argument summary and runtime flag usage. | N/A |

### Signal Control

- `SIGINT` (`Ctrl+C`): Initiates graceful shutdown and prints execution summary.
- `SIGTERM`: Same graceful shutdown path as `SIGINT`.
- `SIGUSR1` (macOS / POSIX, e.g. `kill -USR1 <pid>`): Toggles runtime suspension between active watching and `PAUSED`.
- `SIGBREAK` (Windows, `Ctrl+Break`): Windows equivalent of `SIGUSR1`, which Windows does not provide.

The `READY` line at startup prints the `pid` and the pause signal available on the current platform.

### Exit Codes

| Code | Meaning |
| :---- | :---- |
| `0` | Normal exit (`--help`). |
| `1` | Runtime or platform error (unsupported OS, missing permission, repeated capture failure). |
| `2` | Usage or configuration error. |
| `130` | Clean shutdown after `SIGINT`. |
| `143` | Clean shutdown after `SIGTERM`. |

## 3. Terminal Output Rules

### Stream Structure

Log lines must adhere to strict tabular column formatting:

```text
[TIMESTAMP] | [EVENT/STATE (8 chars)] | [METADATA KEY-VALUE PAIRS]
```

- **Timestamp:** Local wall-clock time with millisecond precision (`HH:mm:ss.SSS`). Display only: all scheduling uses monotonic clocks (`ARCHITECTURE.md` §3).
- **State/Event Tag:** Padded string fixed to 8 characters (`WATCHING`, `PAUSED  `, `TRIGGER `, `CLICK   `, `DRY-RUN `, `COOLDOWN`, `WARN    `, `ERROR   `).
- **Attributes:** Explicit key-value pairs formatted as `key=value` or `coord=(x, y)`.

### Tag Reference

| Tag | Level | Emitted when |
| :---- | :---- | :---- |
| `READY   ` | INFO | Startup: pid, platform, mode, dry-run, patch size, config layers, pause signal, telemetry (`sentry` or `off`). |
| `WATCHING` | INFO | Stable baseline accepted after holding steady for `persistence_ms` (armed, or re-baselined after cooldown). |
| `TRIGGER ` | INFO | Delta crossed `color_threshold`; persistence timer starts (`CONFIRMING`). |
| `CLICK   ` | INFO | Click dispatched; cooldown begins. |
| `DRY-RUN ` | INFO | A click would have been dispatched (`--dry-run`). |
| `SUPPRESS` | INFO | A pending trigger was cancelled: `reason=flicker`, `disappeared`, `moved`, `paused`, `shutdown`, `sample-error`, `cursor-error`, `guard-moved`, or `click-error`. `disappeared` means the change only undid the last click (a baselined prompt went away), so the revealed UI is settled instead of clicked (SPEC §3.3). |
| `PAUSED  ` | INFO | Engine paused (`--paused`, `start_paused`, or pause signal). |
| `RESUMED ` | INFO | Engine resumed via pause signal. |
| `MOVING  ` | DEBUG | Cursor displacement exceeded `move_tolerance_px`. |
| `ARMING  ` | DEBUG | Cursor came to rest and the idle timer started, or the cursor idles off the fixed target. |
| `SETTLING` | DEBUG | Idle period (`reason=armed`), cooldown (`reason=rebaseline`), or a suppressed disappearance (`reason=disappeared`) over; the candidate baseline must hold steady for `persistence_ms`. |
| `COOLDOWN` | DEBUG | Cooldown entered. During its first `persistence_ms`, `DEBUG state=COOLDOWN` lines show the dismissal check: `sample_delta` is the distance to the pre-click background (SPEC §3.3). |
| `DEBUG   ` | DEBUG | Per-poll telemetry while sampling, and cursor position while paused. |
| `WARN    ` | WARN | Recoverable problem (e.g. a failed screen sample, missing optional permission, or `sentry_disabled` reporting setup). |
| `ERROR   ` | ERROR | Fatal problem; the process exits. |

`CONFIRMING` has no tag of its own: the `TRIGGER` line marks entry into it.

### Event Formatting Examples

#### Startup

```text
15:40:10.601 | READY    | version=0.1.0 pid=48213 platform=macos mode=cursor dry_run=false poll=150ms patch=3x3px layers=defaults+example+local pause_signal=SIGUSR1 telemetry=off
```

#### Normal State Transitions & Action Events

```text
15:40:12.104 | WATCHING | pos=(1420, 880) base=(40, 42, 48)
15:40:13.205 | TRIGGER  | pos=(1420, 880) delta=68.4 threshold=25.0
15:40:13.655 | CLICK    | pos=(1420, 880) delta=68.4 persistence=450ms -> cooldown=2000ms
15:40:16.205 | WATCHING | pos=(1420, 880) base=(41, 42, 47)
```

#### Disappearance Guard

A second prompt arrived inside the cooldown, so it became the baseline. When it times out, the change is the prompt leaving, not a new prompt: it is suppressed and the background is settled again.

```text
15:40:21.410 | WATCHING | pos=(1420, 880) base=(79, 85, 88)
15:40:28.010 | TRIGGER  | pos=(1420, 880) delta=70.5 threshold=25.0
15:40:28.460 | SUPPRESS | pos=(1420, 880) reason=disappeared elapsed_persistence=450ms delta=70.5
15:40:28.910 | WATCHING | pos=(1420, 880) base=(41, 42, 47)
```

#### Dry-Run Execution Mode

```text
15:42:01.012 | DRY-RUN  | [WOULD CLICK] pos=(1420, 880) delta=72.1 persistence=450ms
```

#### Diagnostic Debug Output (`--debug`)

Emits incremental evaluations per 150ms poll cycle without cluttering standard runs:

```text
15:40:11.654 | SETTLING | pos=(1420, 880) reason=armed
15:40:11.804 | DEBUG    | state=SETTLING pos=(1420, 880) sample_delta=1.2 threshold=25.0 elapsed_persistence=150ms
15:40:11.954 | DEBUG    | state=SETTLING pos=(1420, 880) sample_delta=0.8 threshold=25.0 elapsed_persistence=300ms
15:40:12.104 | DEBUG    | state=SETTLING pos=(1420, 880) sample_delta=1.0 threshold=25.0 elapsed_persistence=450ms
15:40:12.104 | WATCHING | pos=(1420, 880) base=(40, 42, 48)
15:40:12.254 | DEBUG    | state=WATCHING pos=(1420, 880) sample_delta=2.1 threshold=25.0 elapsed_persistence=0ms
15:40:12.404 | DEBUG    | state=WATCHING pos=(1420, 880) sample_delta=69.0 threshold=25.0 elapsed_persistence=0ms
15:40:12.404 | TRIGGER  | pos=(1420, 880) delta=69.0 threshold=25.0
15:40:12.554 | DEBUG    | state=CONFIRMING pos=(1420, 880) sample_delta=68.8 threshold=25.0 elapsed_persistence=150ms
```

In `SETTLING`, `sample_delta` is measured against the candidate baseline and `elapsed_persistence` is how long the candidate has held. A delta above the threshold restarts it at `0ms` with the new sample as the candidate.

### Telemetry Forwarding

When Sentry reporting is enabled (`SPEC.md` §3.6), each line printed at `INFO` and above is also sent as a Sentry log: the body is `TAG message` exactly as printed (without the timestamp), severity follows the line's level, and every `key=value` field becomes a `pixel_poke.<key>` attribute (plain numbers stay numeric; `pos=(x, y)` stays a string). `DEBUG` lines are never forwarded, so `--debug` adds no network traffic. The console output is identical whether reporting is on or off, apart from the `READY` line's `telemetry=` field.

### Noise Suppression Standards

- **Poll Loop Invariance:** During persistent idle evaluation (default 150ms sample rate), do not write to stdout unless a delta threshold or state change is reached.
- **Mouse Travel Suppression:** Transient cursor shifts away from the watch position do not trigger logs until settled or debounce expires.

### Graceful Termination Summary

Upon receiving `SIGINT` or `SIGTERM`, release input hooks and write a distinct summary block before returning an exit code:

```text
^C
--- RUNTIME SUMMARY ---
Duration:         00:14:22.318
Target Region:    x=1420 y=880 (1x1 px)
Total Clicks:     14
Suppressed:       0
Dry-Run:          false
Termination:      SIGINT received (clean)
-----------------------
```

- **Target Region:** the last watch point and the sampled patch size (`(2r+1)x(2r+1) px`); `n/a` if the watcher never armed.
- **Total Clicks:** clicks dispatched. Under `--dry-run` this counts would-be clicks; no OS events are sent.
- **Suppressed:** pending triggers cancelled before firing (every `SUPPRESS` line).

## 4. Configuration Naming Rules

Configuration documents must remain completely flat whenever feasible, minimizing hierarchy and eliminating vague keys.

- **Explicit Unit Suffixes:** Every timing field must end in `_ms` or `_s`. Every coordinate or distance threshold must end in `_px`. (`color_threshold` is a unitless RGB distance and carries no suffix.)
- **Zero Nested Magic Objects:** Prefer descriptive compound keys (e.g. `move_tolerance_px`) over arbitrary nesting (e.g. `cooldown: { time: 2000 }`).
- **Deterministic Types:** All threshold, tolerance, and duration values must parse as concrete numerical primitives, avoiding mixed string representations.

### Standard Schema Reference

The canonical schema is `SPEC.md` §4, and `config.example.json` mirrors it exactly:

```json
{
  "poll_interval_ms": 150,
  "idle_delay_ms": 1500,
  "move_tolerance_px": 3,
  "sample_radius_px": 1,
  "color_threshold": 25.0,
  "persistence_ms": 450,
  "cooldown_ms": 2000,
  "start_paused": false,
  "log_level": "INFO",
  "target_x_px": null,
  "target_y_px": null
}
```

Optional fixed-target override (in `config.local.json`). The watcher then arms only while the cursor rests within `move_tolerance_px` of this point:

```json
{
  "target_x_px": 1420,
  "target_y_px": 880
}
```
