"""The address is read only from the selected environment variable."""

import argparse
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg

from .migrate import MigrationError, Module, Runner


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp-dispatch-pg")
    parser.add_argument("command", choices=("migrate", "status"))
    parser.add_argument("--url-env", default="MCP_DISPATCH_PG_URL", metavar="NAME")
    parser.add_argument(
        "--module",
        action="append",
        default=[],
        metavar="NAME=DIRECTORY",
        help="register external SQL; repeat for each module",
    )
    parser.add_argument(
        "--requires",
        action="append",
        default=[],
        metavar="NAME=DEPENDENCY,DEPENDENCY",
        help="set prerequisites for an external module (default: core)",
    )
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.url_env):
        parser.error(
            "--url-env takes an environment variable name; set its value outside the command"
        )
    address = os.environ.get(args.url_env)
    if not address:
        print(
            f"Set {args.url_env} to the database address, then retry.", file=sys.stderr
        )
        return 1
    try:
        dependencies: dict[str, tuple[str, ...]] = {}
        for value in args.requires:
            name, separator, required = value.partition("=")
            if not separator or not required:
                raise MigrationError("Use --requires NAME=DEPENDENCY,DEPENDENCY.")
            if name in dependencies:
                raise MigrationError("Set --requires once per module.")
            dependencies[name] = tuple(required.split(","))
        modules = []
        for value in args.module:
            name, separator, directory = value.partition("=")
            if not separator or not directory:
                raise MigrationError(
                    "Use --module NAME=DIRECTORY with numbered SQL files."
                )
            modules.append(
                Module(name, Path(directory), dependencies.pop(name, ("core",)))
            )
        if dependencies:
            raise MigrationError(
                "Register each --requires module with --module NAME=DIRECTORY."
            )
        runner = Runner(modules)
        if args.command == "migrate":
            for migration in runner.migrate(address):
                print(
                    f"applied {migration.module}/{migration.version:04d}_{migration.name}"
                )
            print("Migrations are current.")
        else:
            for status in runner.status(address):
                m = status.migration
                print(
                    f"{'applied' if status.applied else 'pending'} {m.module}/{m.version:04d}_{m.name}"
                )
    except MigrationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (psycopg.Error, OSError, UnicodeError):
        # Driver and filesystem errors can contain credentials or private addresses.
        print(
            "Cannot inspect or migrate the database; check the selected environment variable, server access, SQL directory, and database privileges, then retry.",
            file=sys.stderr,
        )
        return 1
    return 0
