"""Guards AGENTS.md §2: config keys and CLI flags must not drift between docs and code."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from pixel_poke.cli import build_parser
from pixel_poke.config import DEFAULTS
from pixel_poke.telemetry import ENV_KEYS

REPO = Path(__file__).resolve().parents[1]
SPEC = (REPO / "SPEC.md").read_text(encoding="utf-8")
DESIGN = (REPO / "DESIGN-SYSTEM.md").read_text(encoding="utf-8")
EXAMPLE = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))


def section(text: str, heading_prefix: str) -> str:
    """Body of the markdown section whose heading starts with ``heading_prefix``."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading_prefix))
    level = len(heading_prefix) - len(heading_prefix.lstrip("#"))
    body = []
    for line in lines[start + 1 :]:
        if re.match(rf"^#{{1,{level}}} ", line):
            break
        body.append(line)
    return "\n".join(body)


def first_json_block(text: str) -> dict:
    match = re.search(r"```json\n(.*?)\n```", text, re.S)
    assert match, "no json block"
    return json.loads(match.group(1))


def table_first_column(text: str) -> list[str]:
    rows = [line for line in text.splitlines() if line.startswith("| `")]
    return [row.split("|")[1].strip() for row in rows]


def flags_in(text: str) -> set[str]:
    flags: set[str] = set()
    for cell in table_first_column(text):
        flags.update(re.findall(r"`(-{1,2}[a-z][a-z-]*)`", cell))
    return flags


# ---------------------------------------------------------------------- config keys
def test_spec_table_keys_match_code():
    keys = [cell.strip("`") for cell in table_first_column(section(SPEC, "## 4."))]
    assert keys == list(DEFAULTS)


def test_spec_table_defaults_match_code():
    table = section(SPEC, "## 4.")
    for row in (line for line in table.splitlines() if line.startswith("| `")):
        cells = [c.strip() for c in row.split("|")[1:-1]]
        key, default = cells[0].strip("`"), json.loads(cells[2].strip("`"))
        assert default == DEFAULTS[key], key


def test_all_schema_examples_identical():
    spec_json = first_json_block(section(SPEC, "## 4."))
    design_json = first_json_block(section(DESIGN, "### Standard Schema Reference"))
    assert spec_json == design_json == EXAMPLE == DEFAULTS
    assert list(spec_json) == list(design_json) == list(EXAMPLE) == list(DEFAULTS)  # same order too


def test_design_override_example_uses_canonical_keys():
    override = re.findall(r"```json\n(.*?)\n```", section(DESIGN, "### Standard Schema Reference"), re.S)[1]
    assert set(json.loads(override)) <= set(DEFAULTS)


def test_legacy_keys_only_appear_as_rename_hints():
    for doc in (SPEC, DESIGN):
        for line in doc.splitlines():
            for legacy in ("persistence_threshold_ms", "cooldown_duration_ms", "color_delta_threshold", "click_button"):
                if legacy in line:
                    assert "→" in line, line


# ---------------------------------------------------------------------- CLI flags
def parser_flags() -> set[str]:
    return {opt for action in build_parser()._actions for opt in action.option_strings}


def test_cli_flags_identical_across_spec_design_and_parser():
    spec_flags = flags_in(section(SPEC, "## 5."))
    design_flags = flags_in(section(DESIGN, "## 2."))
    expected = {"--config", "-c", "--paused", "-p", "--dry-run", "-n", "--debug", "-v", "--help", "-h"}
    assert spec_flags == design_flags == parser_flags() == expected


def test_cli_tables_are_word_for_word_identical():
    def rows(text):
        return [line for line in text.splitlines() if line.startswith("| `-")]

    assert rows(section(SPEC, "## 5.")) == rows(section(DESIGN, "## 2."))


# ---------------------------------------------------------------------- repo hygiene
@pytest.mark.parametrize(
    "name", ["SPEC.md", "SECURITY.md", "DESIGN-SYSTEM.md", "ARCHITECTURE.md", "AGENTS.md", "README.md", "CLAUDE.md"]
)
def test_project_renamed_everywhere(name):
    assert "idle-clicker" not in (REPO / name).read_text(encoding="utf-8")


def test_claude_md_imports_agents_md():
    assert re.search(r"^@AGENTS\.md$", (REPO / "CLAUDE.md").read_text(encoding="utf-8"), re.M)


def test_gitignore_blocks_local_config_logs_and_screenshots():
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in ("config.local.json", ".venv/", "__pycache__/", "*.log", "*.png", "screenshots/", ".env", "!.env.example"):
        assert pattern in ignored, pattern


# ---------------------------------------------------------------------- telemetry env vars
def test_spec_lists_exactly_the_env_keys_the_runtime_reads():
    keys = [cell.strip("`") for cell in table_first_column(section(SPEC, "### 3.6"))]
    assert keys == list(ENV_KEYS)


def test_env_example_has_every_key_and_no_values():
    lines = [
        line.strip()
        for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    keys = [line.partition("=")[0] for line in lines]
    assert all(line.endswith("=") for line in lines), "the template must never carry values"
    assert set(ENV_KEYS) <= set(keys)
    assert {"SENTRY_AUTH_TOKEN", "SENTRY_ORG", "SENTRY_PROJECT"} <= set(keys)


def test_practice_target_is_self_contained():
    page = (REPO / "practice" / "target.html").read_text(encoding="utf-8")
    assert "default-src 'none'" in page  # CSP: no network, no external resources
    assert not re.search(r"https?://", page)
    assert "localStorage" not in page and "fetch(" not in page


def test_example_config_has_no_paths_or_identities():
    text = (REPO / "config.example.json").read_text(encoding="utf-8")
    assert "/" not in text and "\\" not in text and "@" not in text
