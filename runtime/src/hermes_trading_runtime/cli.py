"""`hermes-trading` command line.

Exit codes: 0 success, 1 a check failed, 2 usage or configuration error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import PACKAGE_NAME, __version__, doctor, example
from .paths import PathConfigError, resolve_paths
from .state import init_state


def _cmd_version(args: argparse.Namespace) -> int:
    print(f"{PACKAGE_NAME} {__version__} (Python {sys.version.split()[0]})")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = doctor.run_doctor(
        dict(os.environ),
        profile_root=args.profile_root,
        network=args.network,
        strict=args.strict,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(doctor.render_text(report))
    return report.exit_code


def _cmd_example(args: argparse.Namespace) -> int:
    result = example.run_example()
    if args.save:
        paths = resolve_paths(os.environ)
        init_state(paths.state_dir)
        result["saved_to"] = str(example.save_example(result, paths.state_dir / "examples"))
    print(json.dumps(result, indent=2) if args.json else example.render_text(result))
    return 0


def _cmd_state_init(args: argparse.Namespace) -> int:
    paths = resolve_paths(os.environ)
    report = init_state(paths.state_dir)
    print(f"state dir: {paths.state_dir}")
    if report.created:
        print("created: " + ", ".join(report.created))
    else:
        print("nothing to create; existing files were left as they are")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes-trading", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"{PACKAGE_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("version", help="print the runtime version")
    p.set_defaults(func=_cmd_version)

    p = sub.add_parser("doctor", help="key-free diagnosis of the install")
    p.add_argument("--profile-root", type=Path, help="installed profile or repo root (reads data/compatibility-lock.yaml)")
    p.add_argument("--network", action="store_true", help="also run connection checks for configured connections")
    p.add_argument("--strict", action="store_true", help="treat a CTS revision that differs from the pin as an error")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("example", help="synthetic journal example; no API keys")
    p.add_argument("--save", action="store_true", help="write the result under <state dir>/examples/")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_example)

    p = sub.add_parser("state", help="manage the profile-external state directory")
    state_sub = p.add_subparsers(dest="state_command", required=True)
    q = state_sub.add_parser("init", help="create the state layout; never overwrites")
    q.set_defaults(func=_cmd_state_init)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (PathConfigError, NotADirectoryError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
