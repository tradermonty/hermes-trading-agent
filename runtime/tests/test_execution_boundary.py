"""HERMES-09a: execution is a separate component, not part of the research runtime."""
from __future__ import annotations

import ast
import tomllib
from pathlib import Path

from execution_fakes import write_policy

from hermes_trading_runtime.cli import build_parser
from hermes_trading_runtime.execution import cli as execution_cli
from hermes_trading_runtime.execution.policy import EXECUTION_DIR_ENV

RUNTIME = Path(__file__).resolve().parents[1]
PACKAGE = RUNTIME / "src" / "hermes_trading_runtime"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level) + (node.module or "")
            names.add(base)
            names |= {f"{base}.{a.name}" for a in node.names}
    return names


def test_research_modules_do_not_import_execution():
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        if "execution" in path.relative_to(PACKAGE).parts:
            continue
        if any("execution" in name for name in _imports(path)):
            offenders.append(str(path.relative_to(PACKAGE)))
    assert not offenders, f"research modules import the execution component: {offenders}"


def test_execution_does_not_import_the_research_store_or_tickets():
    for path in (PACKAGE / "execution").rglob("*.py"):
        names = _imports(path)
        assert not [n for n in names if n.endswith((".store", ".ingest", ".review", ".memory_bridge"))], path


def test_research_cli_has_no_execution_command():
    parser = build_parser()
    commands = set()
    for action in parser._actions:  # argparse has no public accessor
        if hasattr(action, "choices") and isinstance(action.choices, dict):
            commands |= set(action.choices)
    assert not [c for c in commands if "exec" in c or "order" in c or "submit" in c]


def test_execution_has_its_own_entry_point():
    data = tomllib.loads((RUNTIME / "pyproject.toml").read_text())
    scripts = data["project"]["scripts"]
    assert scripts["hermes-trading-execution"] == "hermes_trading_runtime.execution.cli:main"
    assert scripts["hermes-trading"] == "hermes_trading_runtime.cli:main"


def test_execution_cli_has_no_send_command():
    parser = execution_cli.build_parser()
    commands = set()
    for action in parser._actions:
        if hasattr(action, "choices") and isinstance(action.choices, dict):
            commands |= set(action.choices)
    assert commands == {"status", "intents", "stop-mode"}


def test_status_without_policy_says_disabled(env, capsys):
    code = execution_cli.main(["status"], env=env)
    out = capsys.readouterr().out
    assert code == 0
    assert "disabled" in out


def test_status_with_policy_shows_binding_and_limits(env, tmp_path, capsys):
    directory = tmp_path / "exec"
    write_policy(directory)
    code = execution_cli.main(["status"], env={**env, EXECUTION_DIR_ENV: str(directory)})
    out = capsys.readouterr().out
    assert code == 0
    assert "PA-TEST-0001" in out
    assert "max_order_notional" in out
    assert "no ledger yet" in out
    assert not (directory / "ledger.sqlite3").exists()  # status never creates the ledger


def test_status_with_invalid_policy_fails(env, tmp_path, capsys):
    directory = tmp_path / "exec"
    directory.mkdir()
    (directory / "policy.yaml").write_text("enabled: true\n")
    code = execution_cli.main(["status"], env={**env, EXECUTION_DIR_ENV: str(directory)})
    assert code == 2
    assert "error" in capsys.readouterr().err


def test_only_the_paper_host_is_reachable_from_execution():
    """HERMES-09b: the order client is Paper only; the live trading host appears nowhere in the package."""
    from hermes_trading_runtime.execution import alpaca_paper

    assert alpaca_paper.PAPER_BASE_URL == "https://paper-api.alpaca.markets"
    for path in (PACKAGE / "execution").rglob("*.py"):
        text = path.read_text()
        assert "https://api.alpaca.markets" not in text, path
        assert "AlpacaPaperBroker(" not in text or path.name == "alpaca_paper.py", path


def test_no_research_module_reaches_order_endpoints():
    for path in PACKAGE.rglob("*.py"):
        if "execution" in path.relative_to(PACKAGE).parts:
            continue
        text = path.read_text()
        assert "alpaca_paper" not in text and "AlpacaPaperBroker" not in text, path
