"""Manage IonoScope user accounts and print one-time invitation links."""

import argparse

from . import auth_store
from .config import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("invite", "reset"):
        command = commands.add_parser(name)
        command.add_argument("email")
        command.add_argument("--base-url", required=True)
    commands.add_parser("list")
    commands.add_parser("disable").add_argument("email")
    args = parser.parse_args()
    path = get_settings().auth_db_path

    if args.command == "list":
        for user in auth_store.list_users(path):
            status = "disabled" if user["disabled"] else "pending" if user["pending"] else "active"
            print(f"{user['email']}\t{status}")
        return

    email = auth_store.normalize_email(args.email)
    if email.count("@") != 1 or "" in email.split("@") or any(char.isspace() for char in email):
        parser.error("an email address is required")
    if args.command == "disable":
        if not auth_store.disable_user(path, email):
            parser.error(f"user not found: {email}")
        return

    token = auth_store.issue_invite(path, email, reset=args.command == "reset")
    print(f"{args.base_url.rstrip('/')}/invite/{token}")


if __name__ == "__main__":
    main()
