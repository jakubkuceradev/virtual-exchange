"""Operator commands for the website store: init, migrate and backup."""

import argparse
import os
import sys

from pqc_website.data_access.database import Database, DatabaseError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pqc_website.admin")
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("WEBSITE_STATE_DIR"),
        help="store directory (default: WEBSITE_STATE_DIR)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-store", help="create an empty store")
    commands.add_parser(
        "migrate-store", help="upgrade an older store; the backend must be stopped"
    )
    backup = commands.add_parser(
        "backup-store", help="copy a consistent store while the backend runs"
    )
    backup.add_argument("destination")
    arguments = parser.parse_args(argv)
    if not arguments.state_dir:
        parser.error("set WEBSITE_STATE_DIR or pass --state-dir")
    try:
        match arguments.command:
            case "init-store":
                print(f"Created {Database.create(arguments.state_dir)}")
            case "migrate-store":
                before, after = Database.migrate(arguments.state_dir)
                if before == after:
                    print(f"Already at schema version {after}")
                else:
                    print(f"Upgraded from schema version {before} to {after}")
            case "backup-store":
                Database.backup(arguments.state_dir, arguments.destination)
                print(f"Backed up to {arguments.destination}")
    except DatabaseError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
