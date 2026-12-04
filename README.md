# pixel-poke
circumventing “Allow Once” like a bad dev

`pixel-poke` watches the pixels under your **stationary** mouse cursor. When they change, and the change persists, it fires **one** primary click and then goes inert for a cooldown. Park the cursor where a confirmation button (e.g. an MCP tool's *Allow* prompt) will appear, and let it click for you.

It is a private, single-user, foreground utility for **macOS and Windows**. Specs: [`SPEC.md`](SPEC.md) · [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`DESIGN-SYSTEM.md`](DESIGN-SYSTEM.md) · [`SECURITY.md`](SECURITY.md).

## How it decides to click

```text
MOVING ──rest──▶ ARMING ──idle_delay_ms──▶ SETTLING ◀───────────────────────────────────────────┐
                                              │                                                 │
                                  steady for persistence_ms                                     │ cooldown_ms,
                                              ▼                                                 │ still idle
                                           WATCHING ◀─────────────────┐                         │
                                              │                       │                         │
                                     Δ > color_threshold              │ flicker:                │
                                              ▼                       │ Δ drops back            │
                                          CONFIRMING ─────────────────┘                         │
                                              │                                                 │
                                   Δ held ≥ persistence_ms                                      │
                                              ▼                                                 │
                                            CLICK ──▶ COOLDOWN ─────────────────────────────────┘

Any movement > move_tolerance_px, in any state: back to MOVING (a pending click is cancelled).
A change that only undoes the last click (the prompt leaving): CONFIRMING → SETTLING, no click.
```

- **Stationary only:** moving the mouse more than `move_tolerance_px` cancels everything, including a pending click.
- **Stable baseline:** the reference color is accepted only after it holds steady for `persistence_ms`, so a toast or hover effect that happens to be on screen when it arms never becomes the baseline (and its disappearance never triggers a click).
- **Persistence:** the averaged 3×3 patch must differ from the baseline (RGB distance > `color_threshold`) for `persistence_ms`. Shorter flickers are ignored.
- **Cooldown + re-baseline:** after a click it stays inert for `cooldown_ms`, then settles a fresh baseline of the post-click UI, so it never clicks the same change twice. A prompt that appears in that window (`cooldown_ms + persistence_ms`, 2.45 s by default) becomes part of the baseline and is not clicked.
- **Disappearance guard:** once a click has been seen to dismiss its prompt (checked during the first `persistence_ms` of the cooldown), pixel-poke knows the background at that spot. A change back to it, or away from something that looks like the prompt it clicked, is the prompt *leaving*, so it is logged as `SUPPRESS reason=disappeared` and never clicked. The memory is dropped whenever you move the mouse.
- **Pre-dispatch guard:** right before clicking, it re-checks the stop flag, any pause request, and the live cursor position.
- **Never moves your pointer:** it clicks where the cursor already is.

## Quick start

Requires **Python 3.11+**.

```bash
git clone <this repo> && cd pixel-poke
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"              # exact pins; see "Dependencies" for the hashed lockfile

# First run: safe rehearsal. No clicks are sent, and every evaluation is logged.
python -m pixel_poke --paused --dry-run --debug
```

Resume from paused with the pause signal (below), park the cursor on the target, and watch for `WATCHING`, `TRIGGER`, then `DRY-RUN [WOULD CLICK]`. Once it behaves, run it for real:

```bash
pixel-poke            # or: python -m pixel_poke
```

## Practice target

[`practice/target.html`](practice/target.html) is an offline stand-in for an *Allow* prompt, for rehearsing before you point `pixel-poke` at the real thing. It is one self-contained file with no network access and no storage.

1. Open it in a browser and park the cursor in the dashed ring.
2. Press `Space` to start, then run `pixel-poke --dry-run` (or live) and leave the mouse alone.
3. A generic *Allow tool call?* dialog fades in after a random delay, with its **Allow** button centered on the ring. Between prompts, **decoys** appear that must not be clicked: flickers shorter than `persistence_ms`, and subtle shifts below `color_threshold`.
4. The sidebar scores every click: clicked, missed, false clicks (with the likely cause), and median latency, then gives a PASS/FAIL verdict. **Copy log as JSON** exports the session.

URL parameters preset a reproducible session, e.g. `target.html?seed=7&rounds=10&min=3&max=8&flicker=50&shift=30&fade=150&timeout=15`. A dry run never clicks, so its prompts time out as "missed"; read its `DRY-RUN [WOULD CLICK]` lines instead.

**Headless (development):** `python practice/headless_run.py --seed 7 -- [pixel-poke flags]` runs the real CLI against the page in headless Chromium. A browser-backed adapter replaces the OS screen and mouse. It needs Node.js with Playwright, and results go to `practice/out/` (git-ignored).

## CLI

| Flag | Effect |
| :---- | :---- |
| `-c`, `--config <path>` | Use this config file instead of `config.local.json`. |
| `-p`, `--paused` | Start paused (nothing is sampled or clicked until resumed). |
| `-n`, `--dry-run` | Evaluate everything, but never send an OS click. |
| `-v`, `--debug` | Per-poll telemetry (`sample_delta`, `elapsed_persistence`, cursor position while paused). |
| `-h`, `--help` | Usage. |

| Control | macOS | Windows |
| :---- | :---- | :---- |
| Stop (prints runtime summary) | `Ctrl+C` or `kill <pid>` | `Ctrl+C` |
| Pause / resume | `kill -USR1 <pid>` (the pid is printed on the `READY` line) | `Ctrl+Break` (laptop key combos vary by vendor) |

Output is one fixed-column line per state change: quiet while nothing happens, never per-poll unless `--debug`:

```text
15:40:12.104 | WATCHING | pos=(1420, 880) base=(40, 42, 48)
15:40:13.205 | TRIGGER  | pos=(1420, 880) delta=68.4 threshold=25.0
15:40:13.655 | CLICK    | pos=(1420, 880) delta=68.4 persistence=450ms -> cooldown=2000ms
```

## Configuration

Defaults live in [`config.example.json`](config.example.json) (documented in [`SPEC.md` §4](SPEC.md#4-configuration-schema-configexamplejson)). Put your overrides in **`config.local.json`**, which is git-ignored, and include only the keys you change:

```bash
echo '{ "persistence_ms": 600, "cooldown_ms": 3000 }' > config.local.json
```

Resolution order, later wins: defaults < `config.example.json` < `config.local.json` (or `--config`) < flags. Unknown keys and wrong types are rejected with a hint, e.g. `unknown key 'cooldown_duration_ms' (renamed to 'cooldown_ms')`.

**Fixed-target mode (optional):** set both `target_x_px` and `target_y_px` to arm *only* when the cursor rests within `move_tolerance_px` of that point. This is safer if you often leave the cursor idle elsewhere. Find the coordinates by running `--paused --debug` and hovering: the paused debug lines print `pos=(x, y)`.

## Error & log reporting (Sentry, optional)

Off by default. When a DSN is configured, runtime failures become Sentry **issues** and every console line at `INFO`+ becomes a Sentry **log** (`DEBUG` lines stay local). The `READY` line shows `telemetry=sentry` or `telemetry=off`.

1. `cp .env.example .env` in the directory you run `pixel-poke` from. `.env` is git-ignored.
2. Fill in `SENTRY_DSN` (and optionally `SENTRY_ENVIRONMENT`, e.g. `macbook`).
3. Run as usual and check for `telemetry=sentry` on the `READY` line.

**What is sent:** the same non-semantic metrics the console prints (coordinates, RGB deltas, state tags, counters), plus stack traces for failures. **Not sent:** local variables, the command line, your hostname, user identity, or your home path (shown as `~`). **Kill switch:** `SENTRY_DSN= pixel-poke` turns reporting off for one run. Details: [`SECURITY.md` §4](SECURITY.md#4-telemetry-sentry-opt-in), [`SPEC.md` §3.6](SPEC.md#36-error--log-reporting-optional).

**Releases (optional):** `SENTRY_AUTH_TOKEN`, `SENTRY_ORG`, and `SENTRY_PROJECT` in the same `.env` are for [`sentry-cli`](https://docs.sentry.io/cli/), which reads `.env` itself; pixel-poke never loads them. To create the release that events report and link its commits:

```bash
RELEASE="pixel-poke@$(python -c 'import pixel_poke; print(pixel_poke.__version__)')"
sentry-cli releases new "$RELEASE"
sentry-cli releases set-commits "$RELEASE" --auto   # needs Sentry's GitHub integration
sentry-cli releases finalize "$RELEASE"
```

## macOS setup (Screen Recording + Accessibility)

macOS grants these permissions to the **app that hosts the process** (Terminal, iTerm2, VS Code, …), not to Python. Anything else you run from that app inherits them.

1. **System Settings → Privacy & Security → Screen & System Audio Recording** (called *Screen Recording* before macOS 15): enable your terminal app. *Without it, macOS silently returns only wallpaper pixels*, so `pixel-poke` refuses to start.
2. **System Settings → Privacy & Security → Accessibility:** enable the same app. *Without it, synthetic clicks are silently dropped*, so `pixel-poke` refuses to start (it is only a warning under `--dry-run`).
3. **Quit and reopen the terminal app** (`⌘Q`). Permissions apply only to newly launched processes.

On first run, `pixel-poke` preflights both permissions and macOS shows its own prompt for any that are missing. Least-privilege tip: use a terminal app you dedicate to `pixel-poke` (e.g. grant Terminal.app but not your main IDE), so the grant doesn't extend to everything you run.

Retina displays need no configuration. The cursor (points) and the capture (nominal resolution) share one coordinate space.

## Windows notes (DPI and elevation)

- **Per-monitor DPI awareness is automatic:** at startup `pixel-poke` calls `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` (falling back to older APIs) *before* initializing capture and input, so cursor coordinates and captured pixels line up on mixed 100% / 125% / 150% monitors. If only a weaker mode is available, a `WARN` line says so.
- **Multi-monitor:** negative virtual-desktop coordinates (monitors left of or above the primary) are supported. The sampled patch is clipped to the monitor under the cursor.
- **Elevation (UIPI):** a normal-privilege process cannot click into windows running as Administrator. Don't run `pixel-poke` elevated to work around this; that widens the blast radius of an errant click.
- **No SIGUSR1 on Windows:** pause and resume with `Ctrl+Break` (SIGBREAK) in the console running `pixel-poke`.

## Safety & data hygiene (summary of [`SECURITY.md`](SECURITY.md))

- Only the tiny patch under the cursor is ever captured. It is averaged in memory, and nothing is written to disk.
- Logs contain only timestamps, coordinates, numeric color deltas, state tags, and counters. They never include window titles, text, or clipboard contents.
- Keep machine-specific settings in `config.local.json` and secrets in `.env` (both git-ignored). Never commit screenshots or logs (`.gitignore` blocks common image and log formats).
- Sentry reporting is opt-in and sends only the console's non-semantic metrics plus failure stack traces (see above).

## Development

```bash
pytest                 # deterministic and headless (mock adapter, injected clocks)
```

- `tests/test_watcher.py`: pure state machine (movement cancel, arming, flicker, persistence, cooldown, pause, target mode).
- `tests/test_cli.py`: runner + CLI (dry-run, paused, pre-dispatch guard, log format, noise suppression, summary).
- `tests/test_e2e_signals.py`: real child process + real `SIGINT` / `SIGTERM` / `SIGUSR1` (POSIX).
- `tests/test_telemetry.py`: Sentry opt-in resolution (`.env` vs environment), privacy options, log forwarding, and issue capture, all through an in-memory transport (nothing is sent).
- `tests/test_docs_consistency.py`: fails if config keys or CLI flags drift between `SPEC.md`, `DESIGN-SYSTEM.md`, `config.example.json`, and the code.
- `practice/headless_run.py`: the real CLI against the practice target in headless Chromium (see [Practice target](#practice-target)).
- `tests/test_platform_live.py`: opt-in (`PIXEL_POKE_LIVE_OS=1`) read-only checks of the real adapters. On Windows: DPI awareness, cursor read, patch capture. On macOS: the permission preflight APIs (queried without prompting), cursor read, display enumeration. They never click.

CI (`.github/workflows/ci.yml`) runs the suite on Linux, macOS and Windows with Python 3.11 and 3.13. It installs from the hashed lockfile and sets `PIXEL_POKE_LIVE_OS=1`. Its actions are pinned to commit SHAs.

### Dependencies

Direct dependencies are pinned exactly in `pyproject.toml` (`mss==10.2.0`, `pynput==1.8.2` on macOS/Windows, `sentry-sdk==2.77.0`, `pytest==9.2.0` for dev). `requirements.lock` pins the **full transitive tree with hashes** for macOS, Windows, and Linux. For a supply-chain-checked install:

```bash
pip install --require-hashes -r requirements.lock
pip install --no-deps -e .
```

Regenerate after a reviewed version bump (`SECURITY.md` §3):

```bash
uv pip compile pyproject.toml --extra dev --universal --generate-hashes -o requirements.lock
```
