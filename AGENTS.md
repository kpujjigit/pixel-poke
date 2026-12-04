# AGENTS.md — Guidelines for AI Coding Agents

## 1. Role & Objectives

Assist in implementing, testing, and refining `pixel-poke` in accordance with `SPEC.md`, `SECURITY.md`, `DESIGN-SYSTEM.md`, and `ARCHITECTURE.md`. Favor small, verifiable, cross-platform changes over over-engineered abstractions.

## 2. Core Rules

- **Respect module boundaries:** Keep OS screen/mouse/click calls inside the platform adapter layer; keep state machine and color-delta math testable without live OS screen capture or real mouse movement.
- **Preserve safety invariants:** Never weaken stationary-cursor checks, persistence requirements, or cooldown behavior without explicit instruction and updated tests.
- **No sensitive data or binaries in git:** Never commit screenshots, log dumps, credentials, `.env`, or `config.local.json`.
- **Update docs with behavior changes:** If CLI flags, config keys, or state transitions change, update `SPEC.md` and `DESIGN-SYSTEM.md` in the same change.

## 3. Allowed Tools & Commands

- File inspection, creation, and editing within the repository.
- Local test runner (e.g., `pytest`) and static checks/linters in the project virtual environment.
- Git status/diff/branch inspection (do not force-push or rewrite shared history).
- Do not run destructive system commands or install unrequested global packages without asking.

## 4. Definition of Done for Any Task

1. Changes align with `SPEC.md` and `SECURITY.md`.
2. Unit tests cover new logic and edge cases (especially idle reset, flicker rejection, persistence trigger, and cooldown).
3. Test suite passes locally and git diff is reviewed for unintended edits.

## 5. Project Commands

```bash
python3.11 -m venv .venv                      # Python 3.11+ required
.venv/bin/pip install -e ".[dev]"             # pinned deps from pyproject.toml
.venv/bin/pytest                              # full suite; runs headless with the mock adapter
.venv/bin/python -m pixel_poke --paused --dry-run --debug
.venv/bin/python practice/headless_run.py --seed 7  # real CLI vs practice/target.html (needs Node + Playwright)
```

`tests/test_docs_consistency.py` fails if config keys or CLI flags drift between `SPEC.md`, `DESIGN-SYSTEM.md`, `config.example.json`, and the code, so it enforces the "update docs with behavior changes" rule.
