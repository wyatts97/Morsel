"""Manage accounts from the server's command line, e.g. when the only admin forgot their password.

    python -m server.users list
    python -m server.users reset-password <username>
    python -m server.users make-admin <username>

With Docker:  docker compose exec morsel python -m server.users reset-password <username>
"""
import argparse
import getpass
import sys

from . import auth, db


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m server.users", description="Manage Morsel accounts.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list accounts")
    rp = sub.add_parser("reset-password", help="set a new password and sign the account out everywhere")
    rp.add_argument("username")
    ma = sub.add_parser("make-admin", help="give an account admin rights")
    ma.add_argument("username")
    args = p.parse_args(argv)

    db.init()
    if args.cmd == "list":
        users = db.list_users()
        if not users:
            print("No accounts yet. Open Morsel to create the first one.")
        for u in users:
            print(f"{u['username']:<32} {'admin' if u['is_admin'] else '':<6} created {u['created_at']}"
                  f"  last seen {u['last_seen_at'] or 'never'}")
        return 0

    found = db.user_login_row(args.username)
    if not found:
        print(f"No account named {args.username!r}.", file=sys.stderr)
        return 1
    user = found[0]

    if args.cmd == "make-admin":
        with db.conn() as c:
            c.execute("UPDATE users SET is_admin=1 WHERE id=?", (user["id"],))
        print(f"{user['username']} is now an admin.")
        return 0

    password = getpass.getpass("New password: ")
    if len(password) < auth.MIN_PASSWORD:
        print(f"Passwords need at least {auth.MIN_PASSWORD} characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Again: ") != password:
        print("The passwords didn't match.", file=sys.stderr)
        return 1
    db.set_password(user["id"], auth.hash_password(password))
    db.delete_sessions(user["id"])
    print(f"Password changed for {user['username']}. Signed out on every device.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
