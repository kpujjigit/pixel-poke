# SECURITY.md — Security, Safety & Data Hygiene

## 1. Threat & Risk Model

Synthesizing mouse clicks based on real-time screen pixels introduces inherent operational and access risks that require explicit architecture-level mitigations:

- **Unintended action execution:** A mis-aimed cursor, unexpected UI shift (e.g., system alert modal, application popup appearing under pointer), or background display refresh could trigger an unwanted synthesized click on interactive elements.
- **Privilege & OS permission scope:** Accessing screen frame buffers and injecting hardware pointer events require elevated operating system privileges (macOS Accessibility and Screen Recording permissions; Windows high-integrity desktop input and display capture APIs). Misconfiguration can expose larger attack surfaces.
- **Sensitive screen data exposure:** Frame buffers captured from the display pipeline frequently contain confidential user material, including authentication tokens, API keys, private source code, internal notes, or active credentials displayed across adjacent windows.

| Threat Category | Primary Risk Mechanism | Severity | Direct Mitigation |
| :---- | :---- | :---- | :---- |
| Errant Execution | UI shift under idle cursor causing unwanted click activation | High | Movement cancellation, stable baselines, disappearance guard, persistence thresholds, cooldown windows |
| Over-Privilege | Elevated OS accessibility and screen recording misuse | Medium | Principle of least privilege; foreground execution only |
| Data Leakage | Resident frame buffers capturing tokens, keys, or private text | High | In-memory frame evaluation; strictly zero disk persistence |
| Telemetry Egress | Error/log reporting sending screen content, identities, or secrets off-device | Medium | Opt-in only; forwards the same non-semantic metrics as the console; privacy-hardened SDK options (§4) |

## 2. Safety Controls

To reliably prevent runaway executions and maintain operator control, the system implements multi-tiered mechanical gates:

- **Stationary-only execution:** Clicks are strictly gated to fire only when the cursor has remained stationary for `idle_delay_ms` without drifting past `move_tolerance_px`. Any physical pointer movement by the operator immediately invalidates and resets all pending click triggers.
- **Stable baselines:** The reference color is accepted only after it holds steady for `persistence_ms`. A transient present at arming or re-baselining time (a toast, a hover effect) would otherwise become the baseline, and its disappearance would read as a persistent change and fire a click on whatever lies underneath.
- **Disappearance guard:** A change that only undoes the last click (a prompt that became the baseline during the cooldown and has now gone) is never clicked. The guard learns what the background looks like only from a click that was seen to dismiss its prompt within `persistence_ms` (the only screen reads during the cooldown, which still never clicks), so a click that changed nothing cannot teach it the opposite, and it forgets on any movement, pause, or reset. It errs toward not clicking: a suppressed real prompt is a missed click, never a wrong one.
- **Persistence & cooldown gates:** Visual state changes under evaluation must hold stable for at least `persistence_ms` before triggering an action. A mandatory post-action `cooldown_ms` window enforces an inert state immediately after click dispatch to prevent looping or accidental chain clicks.
- **Pre-dispatch guard:** Immediately before a click is dispatched, the runtime re-checks the stop flag, any pending pause request, and the live cursor position against the armed point. A failed check suppresses the click.
- **Fast operator override:** The application operates strictly as an interactive foreground process. It supports immediate, deterministic termination via standard keyboard interrupts (`Ctrl+C`) and provides a `--paused` initial startup flag allowing runtime verification before active automation is engaged.

## 3. Data & Repository Hygiene

To avoid accidental exposure of runtime state, user environment data, or credential leakage, strict hygiene policies apply across execution and source control:

- **No disk image persistence:** The runtime must evaluate pixels ephemerally within volatile system memory. Writing full screenshots, frame buffers, or raw RGB grid serializations to disk or persistent storage is strictly prohibited.
- **Minimal capture:** Only the `(2r+1)×(2r+1)` patch around the watch point is read from the display, reduced immediately to one averaged RGB tuple. Full-screen frames are never captured.
- **No sensitive text in logs:** Log output is restricted exclusively to non-semantic operational metrics: epoch timestamps, integer cursor coordinates, numeric RGB difference metrics, internal state transition tags, and cumulative click counters. Under no circumstances should window titles, OCR output, clipboard contents, or shell environment strings be recorded.
- **Private repository & local configuration:** The source repository must remain private. Environment-specific overrides belong strictly in `config.local.json`, and secrets (Sentry DSN, auth token) strictly in `.env` (both enforced via `.gitignore`; `.env.example` is the values-free template). The template `config.example.json` must be curated to remain entirely devoid of real paths, usernames, credentials, or sensitive operational boundaries.
- **Dependency discipline:** All production and development dependencies must be explicitly pinned using deterministic lockfiles or version-locked requirement manifests. Upstream package versions, hashes, and supply chain security advisories must be manually inspected prior to version bumps.

## 4. Telemetry (Sentry, opt-in)

Error and log reporting to Sentry is the only network egress, and it is **off unless a DSN is configured** (`SENTRY_DSN` in the environment or in a git-ignored `.env`). The `READY` line states `telemetry=sentry` or `telemetry=off` on every run.

- **Same data as the console:** only log lines at `INFO` and above are forwarded, verbatim, as Sentry logs: the non-semantic metrics of §3 (coordinates, numeric RGB deltas, state tags, counters). `DEBUG` per-poll telemetry never leaves the machine.
- **Issues are failures, not activity:** fatal runtime errors, unexpected exceptions, and failed click dispatches are reported with their stack traces. Expected setup refusals (unsupported OS, missing permission) are reported as error-level log lines only.
- **Privacy-hardened SDK options:** no user identity and no stack-frame local variables (`data_collection`), no command line (`ArgvIntegration` disabled, so no `--config` path), no hostname (`server_name` is a constant), and the home directory is replaced with `~` in every event and log string before sending. Third-party library logging is not forwarded as Sentry logs.
- **Least-privilege secrets:** the runtime reads only `SENTRY_DSN` and `SENTRY_ENVIRONMENT`. `SENTRY_AUTH_TOKEN`, `SENTRY_ORG`, and `SENTRY_PROJECT` may share the `.env` file for `sentry-cli` release management, but pixel-poke never loads them, so a crash report can never contain the auth token. A DSN only permits sending events; it grants no read access.
- **Kill switch:** the process environment overrides `.env`, so `SENTRY_DSN= pixel-poke` disables reporting for one run. The test suite runs with this switch set, so tests never report.
- **Fail-safe:** an unreadable `.env`, a malformed DSN, or a reporting failure produces a `WARN` line and pixel-poke keeps running without reporting. Log lines are queued in memory and sent by the SDK's background thread, so the poll loop never waits on the network; at exit, delivery waits at most 2 s.

