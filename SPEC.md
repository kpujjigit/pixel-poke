# SPEC.md — Idle-Cursor Pixel Watcher & Auto-Clicker

## 1. Purpose & Problem Statement

Repeatedly clicking predictable confirmation controls (such as Allow prompts when Claude invokes an n8n MCP tool) creates unnecessary manual friction and context-switching overhead. `pixel-poke` watches the pixel color under a stationary mouse cursor and fires a single primary click only after the visual state changes persistently.

## 2. Scope

- **In scope:** Private, single-user local utility running on macOS and Windows; stationary cursor detection; averaged pixel/patch baseline sampling; persistent color-delta confirmation; cooldown gating; clean CLI lifecycle and logging.
- **Out of scope:** Public distribution or packaging; browser or IDE extensions; OCR, template matching, or multi-step macro scripting; autonomous background clicking when the cursor is actively moving.

## 3. Functional Requirements

### 3.1 Cursor & Idle Tracking

- Poll current cursor coordinates `(x, y)` on a fixed tick (`poll_interval_ms`).
- Treat cursor movement greater than `move_tolerance_px` as active movement (`MOVING`), resetting idle timers and clearing any active baseline or persistence counter.
- Once displacement stays within `move_tolerance_px` for at least `idle_delay_ms`, settle a baseline (`SETTLING`, §3.2), then watch it (`WATCHING`). The interval between coming to rest and the end of `idle_delay_ms` is `ARMING`.
- **Watch point — cursor-following (primary mode):** the watch point is the position where the cursor came to rest. No coordinates are configured; parking the cursor over a control is what arms it.
- **Watch point — fixed target (optional override):** when *both* `target_x_px` and `target_y_px` are set, the watcher arms only while the stationary cursor rests within `move_tolerance_px` of that point, samples the patch centered on it, and measures further movement from it. Leaving both `null` (the default) keeps cursor-following mode.
- The pointer is never moved programmatically in either mode; clicks land at the current (stationary) cursor position.

### 3.2 Pixel Sampling & Persistence Detection

- Sample a square patch of radius `sample_radius_px` around the watch point `(x, y)` (default radius `1` → 3×3 pixels, averaged per RGB channel; radius `0` → 1×1 pixel).
- **Stable baseline:** once `idle_delay_ms` completes, sample every poll and accept a baseline only after the patch has held within `color_threshold` of a candidate for `persistence_ms`. A larger change restarts the window with the new sample as the candidate. A transient shorter than `persistence_ms` (a toast, a hover effect) can therefore never become the baseline, so its disappearance can never look like a persistent change. Arming takes at least `idle_delay_ms + persistence_ms`.
- Continue polling at `poll_interval_ms`. Compute RGB Euclidean distance `d` between baseline `(r0, g0, b0)` and current `(r1, g1, b1)`:

```math
d = \sqrt{(r_1 - r_0)^2 + (g_1 - g_0)^2 + (b_1 - b_0)^2}
```

- When `d > color_threshold`, accumulate elapsed time (or consecutive matching polls).
- Trigger a single primary left-click at `(x, y)` only when the change persists for at least `persistence_ms` and the cursor remains within `move_tolerance_px` of the armed point. Persistence is measured in monotonic time from the first sample above threshold, so a click needs at least two consecutive above-threshold samples.
- A sample at or below `color_threshold` during confirmation is flicker: the persistence timer resets and the original baseline is kept.

### 3.3 Cooldown & Re-Baselining

- After firing a click, enter `COOLDOWN` for `cooldown_ms`.
- Do not fire additional clicks during `COOLDOWN`.
- After `cooldown_ms` expires, settle a fresh baseline (§3.2) at the current stationary position (if still idle) rather than immediately re-triggering on the post-click UI state.
- **Disappearance guard:** a persistent change that undoes the last click is never clicked. When a click fires, the watcher records the pre-click baseline (the background) and the clicked color (the prompt). It trusts that record only if the patch returns to within `color_threshold` of the background within `persistence_ms` of the click, i.e. the click was seen to dismiss what it clicked; for this check, and only for it, `COOLDOWN` samples the patch during its first `persistence_ms` (it never clicks). Cause and effect is what tells a real click from an errant one: a click on a prompt makes it vanish at once, while a click on a background whose prompt had already left changes nothing. Waiting for the post-cooldown baseline instead would be fooled when the next prompt lands in the cooldown, because it matches the pre-click color of such an errant click. With a trusted record, a change that has persisted for `persistence_ms` is suppressed (`SUPPRESS reason=disappeared`, no click, no cooldown) and the revealed UI is settled as the new baseline when either:
  - the current patch is within `color_threshold` of the background (the patch returned to it), or
  - the baseline being left is within `color_threshold` of the clicked color (the thing leaving looks like the prompt).
- **Guard memory:** the record belongs to one watch point. It is dropped whenever the cursor moves beyond `move_tolerance_px` (in any state, cooldown included), and on pause, reset, or shutdown. A click that was not seen to dismiss anything teaches nothing, so starting with the cursor on a prompt that is already showing cannot invert the guard.
- **Known limitation:** anything that appears during the cooldown or the settle window and then stays (e.g. a second prompt) becomes part of the baseline and is not clicked; prompts that must all be clicked should be more than `cooldown_ms + persistence_ms` apart. Once one click at the watch point has been seen to dismiss its prompt, that baselined prompt's later disappearance is suppressed by the guard; before then (the first click after the cursor came to rest), it still triggers a click.
- An unexpired cooldown survives pause/resume: resuming inside the cooldown window re-enters `COOLDOWN`.

### 3.4 Lifecycle & Controls

- Support starting in active or paused state (`--paused` flag or `start_paused`) so target placement can be verified safely.
- Support pausing/resuming (`SIGUSR1` on macOS; `Ctrl+Break` / `SIGBREAK` on Windows) and immediate clean shutdown via SIGINT (`Ctrl+C`) or SIGTERM with zero queued clicks firing after exit.
- `--dry-run` evaluates every gate and logs `[WOULD CLICK]` without dispatching OS mouse events.

### 3.5 State Model

| State | Meaning | Exits |
| :---- | :---- | :---- |
| `MOVING` | Cursor displaced more than `move_tolerance_px` on the latest poll. No sampling. | → `ARMING` once a poll lands within tolerance. |
| `ARMING` | Cursor at rest; idle timer running. No sampling. | → `SETTLING` after `idle_delay_ms` (and on target, if set); → `MOVING` on movement. |
| `SETTLING` | Candidate baseline sampled every poll; must hold within `color_threshold` for `persistence_ms`. A larger change restarts the window. No clicks. | → `WATCHING` once steady for `persistence_ms`; → `MOVING` on movement. |
| `WATCHING` | Stable baseline accepted; patch sampled every poll. | → `CONFIRMING` when `d > color_threshold`; → `MOVING` on movement. |
| `CONFIRMING` | Change detected; persistence timer running. | → click + `COOLDOWN` after `persistence_ms`; → `SETTLING` without a click if the change is a disappearance (§3.3); → `WATCHING` on flicker; → `MOVING` on movement. |
| `COOLDOWN` | Inert after a click: no clicks. Samples only during its first `persistence_ms`, to see whether the click dismissed its prompt (§3.3). | → `SETTLING` (fresh baseline) if still idle at expiry; otherwise `ARMING` / `MOVING`. |
| `PAUSED` | Inert. Nothing is sampled or clicked. | → `ARMING` (or `COOLDOWN` if unexpired) on resume. |

### 3.6 Error & Log Reporting (Optional)

Reporting to Sentry is off unless a DSN is configured. It is configured through environment variables, never through the JSON config, so a secret can never land in `config.example.json`. Each key is read from the process environment, else from `.env` in the working directory (git-ignored; template: `.env.example`). A key set in the environment wins even when empty, so `SENTRY_DSN= pixel-poke` disables reporting for one run.

| Variable | Read by | Description |
| :---- | :---- | :---- |
| `SENTRY_DSN` | pixel-poke | Project DSN. Empty or unset: reporting off. |
| `SENTRY_ENVIRONMENT` | pixel-poke | Optional Sentry environment name (SDK default: `production`). |

- **Logs:** every console line at `INFO` and above is forwarded verbatim as a Sentry log, with its `key=value` fields as `pixel_poke.<key>` attributes. `DEBUG` lines are never forwarded.
- **Issues:** fatal runtime errors (exit 1), unexpected exceptions, and failed click dispatches are reported as Sentry issues, carrying recent log lines as breadcrumbs and the resolved config as context.
- **Release:** events carry `release=pixel-poke@<version>`.
- **Fail-safe:** a `.env` that cannot be read or a malformed DSN logs `WARN sentry_disabled …` and the run continues with reporting off.

`SENTRY_AUTH_TOKEN`, `SENTRY_ORG`, and `SENTRY_PROJECT` belong to `sentry-cli` release management and are never read by pixel-poke (`SECURITY.md` §4).

## 4. Configuration Schema (`config.example.json`)

| Parameter | Type | Default | Valid range | Description |
| :---- | :---- | :---- | :---- | :---- |
| `poll_interval_ms` | integer | `150` | 16–2000 | Main loop polling frequency in milliseconds. |
| `idle_delay_ms` | integer | `1500` | 250–600000, ≥ `poll_interval_ms` | Required stationary time before sampling baseline. |
| `move_tolerance_px` | integer | `3` | 0–50 | Maximum pixel jitter allowed while considered stationary. |
| `sample_radius_px` | integer | `1` | 0–25 | Patch radius around cursor to average (`1` = 3×3, `0` = 1×1). |
| `color_threshold` | float | `25.0` | 1.0–441.0 | Minimum Euclidean color distance to detect change. |
| `persistence_ms` | integer | `450` | 50–60000, ≥ `poll_interval_ms` | Duration the color delta must hold before firing a click. |
| `cooldown_ms` | integer | `2000` | 250–600000 | Mandatory sleep interval after firing a click. |
| `start_paused` | boolean | `false` | `true` / `false` | Whether to launch without arming the watcher immediately. |
| `log_level` | string | `"INFO"` | `DEBUG`, `INFO`, `WARN`, `ERROR` | Logging verbosity. |
| `target_x_px` | integer or null | `null` | -100000–100000 | Optional fixed-target X; must be set together with `target_y_px`. `null` = cursor-following. |
| `target_y_px` | integer or null | `null` | -100000–100000 | Optional fixed-target Y; must be set together with `target_x_px`. `null` = cursor-following. |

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

### 4.1 Validation Rules

- Types are strict: booleans are not integers, numeric strings are rejected, and `NaN` / `Infinity` are rejected. Integers are accepted for `color_threshold`.
- Unknown keys are rejected, with a suggestion for likely typos or legacy names (e.g. `cooldown_duration_ms` → `cooldown_ms`).
- `log_level` is matched case-insensitively and normalized to upper case.
- Configuration errors are reported together, before any platform API is touched, and exit with code `2`.

### 4.2 Resolution Order

Later layers override earlier ones key by key:

1. Built-in defaults (identical to `config.example.json`).
2. `config.example.json` in the working directory, if present.
3. `config.local.json` in the working directory, if present (git-ignored), **or** the file given with `--config`, which replaces this layer and must exist.
4. CLI flags: `--paused` forces `start_paused: true`; `--debug` forces `log_level: "DEBUG"`.

## 5. CLI Interface

The canonical flag reference and output format live in `DESIGN-SYSTEM.md` §2–3; this table must stay identical to it.

| Flag | Argument | Description | Default |
| :---- | :---- | :---- | :---- |
| `--config`, `-c` | `<path>` | Path to target configuration file. Replaces the `config.local.json` layer. | Layers `config.example.json`, then `config.local.json` (both optional, working directory). |
| `--paused`, `-p` | None | Initial state flag. Starts engine in `PAUSED` mode. | Starts active (`ARMING` → `SETTLING` → `WATCHING` once the cursor is idle). |
| `--dry-run`, `-n` | None | Evaluates triggers without dispatching OS mouse clicks. | `false` (real input events enabled). |
| `--debug`, `-v` | None | Enables high-frequency per-poll telemetry and frame diffs. | `false` (state/click events only). |
| `--help`, `-h` | None | Emits argument summary and runtime flag usage. | N/A |

## 6. Acceptance Criteria

- **Moving cursor safety:** Moving the pointer across a changing UI region never triggers a click.
- **Flicker rejection:** A color shift lasting less than `persistence_ms` does not trigger a click.
- **Stable baseline:** A transient shorter than `persistence_ms` that is on screen when the watcher arms or re-baselines never becomes the baseline, so its disappearance never triggers a click.
- **Disappearance guard:** After a click has been seen to dismiss its prompt, a later prompt that became the baseline during the cooldown or settle window is not clicked when it disappears (`SUPPRESS reason=disappeared`), and a new prompt appearing on the background is still clicked.
- **Persistent trigger:** A color shift greater than `color_threshold` lasting at least `persistence_ms` while the cursor is stationary fires exactly one click, then enters `cooldown_ms`.
- **Clean termination:** `Ctrl+C` stops all loops and suppresses any pending click immediately.
- **Dry run:** `--dry-run` never dispatches an OS click; it logs `DRY-RUN [WOULD CLICK]` and honors cooldown exactly like a live run.
- **Paused start:** `--paused` neither samples the screen nor clicks until resumed, and resuming requires a fresh `idle_delay_ms`.
- **Reporting is opt-in:** with no `SENTRY_DSN`, nothing is sent and the `READY` line shows `telemetry=off`; a bad DSN never stops a run.
