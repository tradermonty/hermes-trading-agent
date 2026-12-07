"""HERMES-08: the setting names, the implementation, the READMEs and doctor agree.

The getting-started page (docs/11), the READMEs and the settings examples are
checked against the runtime itself: doctor statuses and check names, the CLI
parser (commands and flags), the environment variable constants, the config
loaders, and the links and anchors between the pages. A rename on either side
fails here instead of leaving the documentation behind.
"""
from __future__ import annotations

import argparse
import re
import shlex
import unicodedata
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import broker_config, doctor, paths
from hermes_trading_runtime.broker_config import load_broker_settings
from hermes_trading_runtime.cli import build_parser
from hermes_trading_runtime.doctor import STATUS_LEGEND, Status, run_doctor
from hermes_trading_runtime.market_data_settings import load_market_data_settings
from hermes_trading_runtime.market_settings import load_market_settings
from hermes_trading_runtime.vcp.settings import load_vcp_settings

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "runtime" / "src" / "hermes_trading_runtime"
GUIDE = REPO / "docs" / "11-getting-started.md"
EXAMPLES = REPO / "docs" / "examples"
READMES = [REPO / "README.md", REPO / "README.ja.md"]
STATE_DOCS = [GUIDE, *READMES]
USER_DOCS = [GUIDE, *READMES, REPO / "runtime" / "README.md"]


def _text(path: Path) -> str:
    assert path.is_file(), f"{path} is missing"
    return path.read_text(encoding="utf-8")


def _doctor_check_names(env: dict[str, str]) -> set[str]:
    return {c.name for c in run_doctor(env).checks}


def _tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Markdown tables as (header cells, row cells)."""
    tables, block = [], []
    for line in [*text.splitlines(), ""]:
        if line.startswith("|"):
            block.append([c.strip() for c in line.strip().strip("|").split("|")])
            continue
        if len(block) >= 2:
            tables.append((block[0], block[2:]))
        block = []
    return tables


def _column(text: str, header_words: tuple[str, ...]) -> list[str]:
    """Every cell under a column whose header is one of ``header_words``."""
    cells = []
    for header, rows in _tables(text):
        for i, name in enumerate(header):
            if name in header_words:
                cells += [row[i] for row in rows if i < len(row)]
    return cells


# --- doctor statuses -------------------------------------------------------


def test_every_status_has_a_legend():
    assert set(STATUS_LEGEND) == set(Status)


@pytest.mark.parametrize("doc", STATE_DOCS, ids=lambda p: p.name)
def test_every_doctor_status_is_explained(doc):
    text = _text(doc)
    missing = [s.value for s in Status if f"`{s.value}`" not in text]
    assert not missing, f"{doc.name} does not explain doctor status(es) {missing}"


@pytest.mark.parametrize("doc", STATE_DOCS, ids=lambda p: p.name)
def test_state_tables_use_only_doctor_statuses(doc):
    cells = _column(_text(doc), ("doctor shows", "doctor の表示"))
    assert cells, f"{doc.name} has no capability state table"
    words = {w for cell in cells for w in re.findall(r"`([A-Z][A-Z_]*)`", cell)}
    unknown = words - {s.value for s in Status}
    assert not unknown, f"{doc.name} state table names statuses doctor does not have: {sorted(unknown)}"


# --- capability and check names --------------------------------------------


def test_guide_lists_every_doctor_capability(env):
    capabilities = {n for n in _doctor_check_names(env) if n.startswith("capability:")}
    assert {f"capability:{c}" for c in doctor.CAPABILITIES} <= capabilities
    text = _text(GUIDE)
    missing = sorted(c for c in capabilities if f"`{c}`" not in text)
    assert not missing, f"docs/11 does not list {missing}"


@pytest.mark.parametrize("doc", STATE_DOCS, ids=lambda p: p.name)
def test_docs_name_only_real_doctor_checks(env, doc):
    names = _doctor_check_names(env)
    text = _text(doc)
    named = set(re.findall(r"`(capability:[a-z_]+)`", text))
    for cell in _column(text, ("doctor line",)):
        named |= set(re.findall(r"`([a-z_]+(?::[a-z_]+)?)`", cell))
    unknown = sorted(n for n in named if n not in names)
    assert not unknown, f"{doc.name} names doctor checks that do not exist: {unknown}"


# --- commands and flags ------------------------------------------------------

TOP_LEVEL = sorted(_ for _ in ("review", "store", "memory", "alpaca", "vcp", "state", "market"))
_STOP = re.compile(r"^(?:>|\||#|&&|;|\\)")


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:  # argparse has no public accessor
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _problems(words: list[str]) -> list[str]:
    """What in ``hermes-trading <words>`` the CLI does not accept."""
    parser = build_parser()
    path = []
    for word in words:
        if word.startswith("-") or word.startswith("<") or word in ("...", "…"):
            break
        subs = _subcommands(parser)
        if not subs:
            break  # a leaf command; the rest are its arguments
        if word not in subs:
            return [f"unknown command {' '.join([*path, word])}"]
        path.append(word)
        parser = subs[word]
    if _subcommands(parser) and len(words) > len(path) and words[len(path)].startswith("--"):
        return [f"{' '.join(path)} needs a subcommand before {words[len(path)]}"]
    flags = {opt for action in parser._actions for opt in action.option_strings}
    return [f"{' '.join(path)}: unknown option {w.split('=')[0]}" for w in words if w.startswith("--") and w.split("=")[0] not in flags]


def _documented_commands(text: str) -> list[list[str]]:
    found = []
    code_lines, in_code = [], False
    for line in text.splitlines():
        if line.startswith(("```", "~~~")):
            in_code = not in_code
        elif in_code:
            code_lines.append(line.strip())
    prose = re.sub(r"^(```|~~~).*?^(```|~~~)", "", text, flags=re.S | re.M)
    spans = re.findall(r"`([^`\n]+)`", prose) + code_lines
    for span in spans:
        for match in re.finditer(r"(?:^|[\s/`(])hermes-trading((?:\s+\S+)*)", span):
            found.append(match.group(1))
        bare = re.match(rf"^({'|'.join(TOP_LEVEL)}) [a-z][a-z-]*(?:\s.*)?$", span)
        if bare:
            found.append(" " + span)
    commands = []
    for raw in found:
        try:
            tokens = shlex.split(raw.replace("…", " ..."), comments=False)
        except ValueError:
            tokens = raw.split()
        words = []
        for token in tokens:
            if _STOP.match(token):
                break
            words.append(token)
        if words and words[0] in {*TOP_LEVEL, "doctor", "example", "version"}:
            commands.append(words)
    return commands


@pytest.mark.parametrize("doc", USER_DOCS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_documented_commands_and_flags_exist(doc):
    commands = _documented_commands(_text(doc))
    assert commands, f"{doc.name}: no commands found"
    bad = sorted({p for words in commands for p in _problems(words)})
    assert not bad, f"{doc.name} documents what the CLI does not accept: {bad}"


def test_command_check_catches_renames():
    assert not _problems(["review", "record", "--file", "d.yaml"])
    assert not _problems(["store", "ticket", "add", "<file>"])
    assert _problems(["review", "recrod"])
    assert _problems(["review", "record", "--fiel", "d.yaml"])
    assert _problems(["store", "ticket", "addd"])
    assert _problems(["capture"])
    assert _problems(["doctor", "--netwrok"])
    assert _documented_commands("run `memory apply` then `review broker-summary`") == [
        ["memory", "apply"],
        ["review", "broker-summary"],
    ]


# --- environment variables -------------------------------------------------

# Read by the runtime but documented elsewhere, on purpose.
ENV_DOCUMENTED_ELSEWHERE = {
    broker_config.LEGACY_PAPER_ENV: "legacy, read only to migrate (docs/10 Broker settings)",
    "HERMES_TIMEZONE": "Hermes' own setting; the runtime only compares it (docs/10 Time zones)",
    "HERMES_EXECUTION_DIR": "the execution process's setting, not the research profile's (docs/12)",
}


def _runtime_env_names() -> set[str]:
    names = set()
    for path in SRC.rglob("*.py"):
        names |= set(re.findall(r'^[A-Z_]+_ENV\s*=\s*"([A-Z][A-Z0-9_]+)"', path.read_text(), flags=re.M))
    return names


def test_runtime_env_scan_sees_the_known_names():
    names = _runtime_env_names()
    assert {broker_config.CONFIG_ENV, paths.STATE_DIR_ENV, paths.TICKET_DIR_ENV, doctor.CTS_ENV} <= names


def test_guide_settings_table_matches_runtime_constants():
    text = _text(GUIDE)
    table = text.split("## Minimal settings", 1)[1].split("\n## ", 1)[0]
    documented = {w for w in re.findall(r"`([A-Z][A-Z0-9_]+)`", table)}
    assert documented == _runtime_env_names() - set(ENV_DOCUMENTED_ELSEWHERE)


def test_env_example_declares_the_profile_side_settings():
    text = _text(REPO / ".env.EXAMPLE")
    declared = set(re.findall(r"^([A-Z][A-Z0-9_]+)=", text, flags=re.M))
    # Per-command settings (also given as --profile-root / --memory-dir), not profile .env values.
    per_command = {paths.PROFILE_ROOT_ENV, "HERMES_TRADER_MEMORY_DIR"}
    missing = _runtime_env_names() - set(ENV_DOCUMENTED_ELSEWHERE) - per_command - declared
    assert not missing, f".env.EXAMPLE does not declare {sorted(missing)}"


# --- settings examples ------------------------------------------------------


@pytest.mark.parametrize("name", ["runtime-config.minimal.yaml", "runtime-config.reference.yaml"])
def test_settings_example_loads_and_passes_doctor(env, name):
    env = dict(env, **{broker_config.CONFIG_ENV: str(EXAMPLES / name)})
    settings = load_broker_settings(env)
    assert (settings.provider, settings.environment, settings.access) == ("alpaca", "paper", "read")
    assert settings.execution_enabled is False
    load_market_settings(env)
    load_market_data_settings(env)
    assert load_vcp_settings(env).enabled is False
    report = run_doctor(env)
    bad = [(c.name, c.status.value) for c in report.checks if c.status in (Status.ERROR, Status.WARN)]
    assert not bad
    assert report.exit_code == 0


def test_reference_example_covers_every_section():
    data = yaml.safe_load(_text(EXAMPLES / "runtime-config.reference.yaml"))
    assert set(data) == broker_config._TOP_KEYS | broker_config.RESERVED_TOP_KEYS


# --- links and anchors -------------------------------------------------------


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation dropped, spaces to hyphens."""
    kept = "".join(
        ch for ch in heading.strip().lower()
        if ch in " -_" or unicodedata.category(ch)[0] in "LNM"
    )
    return kept.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    anchors = set()
    in_code = False
    for line in _text(path).splitlines():
        if line.startswith("```") or line.startswith("~~~"):
            in_code = not in_code
            continue
        match = None if in_code else re.match(r"^#{1,6}\s+(.*)$", line)
        if match:
            base = _slug(match.group(1))
            count = seen.get(base, 0)
            seen[base] = count + 1
            anchors.add(base if count == 0 else f"{base}-{count}")
    return anchors


def test_slug_matches_github():
    assert _slug("Runtime package (optional, Python 3.11+)") == "runtime-package-optional-python-311"
    assert _slug("Migration from 0.1.x") == "migration-from-01x"
    assert _slug("runtime パッケージ（任意、Python 3.11 以上）") == "runtime-パッケージ任意python-311-以上"


@pytest.mark.parametrize("doc", USER_DOCS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_relative_links_and_anchors_resolve(doc):
    bad = []
    for target in re.findall(r"\]\(([^)\s]+)\)", _text(doc)):
        if re.match(r"^[a-z]+:", target):
            continue  # external URL
        file_part, _, anchor = target.partition("#")
        dest = (doc.parent / file_part).resolve() if file_part else doc
        if not dest.exists():
            bad.append(f"{target}: no such file")
        elif anchor and dest.suffix == ".md" and anchor not in _anchors(dest):
            bad.append(f"{target}: no such heading")
    assert not bad, f"{doc.name} has broken links: {bad}"
