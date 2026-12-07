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
        if name == "invite":
            command.add_argument("--admin", action="store_true")
    commands.add_parser("list")
    commands.add_parser("disable").add_argument("email")
    admin_command = commands.add_parser("admin")
    admin_command.add_argument("email")
    admin_command.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    path = get_settings().auth_db_path

    if args.command == "list":
        for user in auth_store.list_users(path):
            status = "disabled" if user["disabled"] else "pending" if user["pending"] else "active"
            role = "admin" if user["is_admin"] else "user"
            print(f"{user['email']}\t{status}\t{role}")
        return

    email = auth_store.normalize_email(args.email)
    if not auth_store.valid_email(email):
        parser.error("an email address is required")
    try:
        if args.command == "disable":
            if not auth_store.disable_user(path, email):
                parser.error(f"user not found: {email}")
            return
        if args.command == "admin":
            if not auth_store.set_admin(path, email, not args.revoke):
                parser.error(f"user not found: {email}")
            return
        is_admin = True if args.command == "invite" and args.admin else None
        token = auth_store.issue_invite(path, email, reset=args.command == "reset", is_admin=is_admin)
    except auth_store.UserConflict as exc:
        parser.error(str(exc))
    print(f"{args.base_url.rstrip('/')}/invite/{token}")


if __name__ == "__main__":
    main()
