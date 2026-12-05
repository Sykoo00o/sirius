"""Set the dashboard login: `python -m agui_gateway.set_password [--env PATH] [--user NAME]`.

Prompts for the password twice (never on the command line, so it is not in shell history or
`ps`), stores only its PBKDF2 hash as AGUI_LOGIN_PASSWORD_HASH in the env file, sets
AGUI_LOGIN_USER, and creates AGUI_SESSION_SECRET if missing. The file is kept at mode 0600. Other
lines are left as they are. Restart the gateway afterwards (`sudo systemctl restart sirius-agui`).
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
from pathlib import Path

from .auth import hash_password

DEFAULT_ENV = Path(__file__).resolve().parent / ".env"
MIN_LENGTH = 12


def upsert(text: str, values: dict[str, str]) -> str:
    lines = text.splitlines()
    seen = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={values[key]}"
            seen.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agui_gateway.set_password")
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV)
    parser.add_argument("--user", default="")
    args = parser.parse_args(argv)
    user = (args.user or input("Username: ")).strip()
    if not user or "|" in user:
        print("username must be non-empty and must not contain '|'", file=sys.stderr)
        return 1
    password = getpass.getpass("New password: ")
    if len(password) < MIN_LENGTH:
        print(f"password must be at least {MIN_LENGTH} characters", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat password: ") != password:
        print("passwords do not match", file=sys.stderr)
        return 1
    text = args.env.read_text() if args.env.is_file() else ""
    values = {"AGUI_LOGIN_USER": user, "AGUI_LOGIN_PASSWORD_HASH": hash_password(password)}
    if "AGUI_SESSION_SECRET=" not in text:
        values["AGUI_SESSION_SECRET"] = secrets.token_urlsafe(48)
    old_umask = os.umask(0o077)
    try:
        args.env.write_text(upsert(text, values))
    finally:
        os.umask(old_umask)
    args.env.chmod(0o600)
    print(f"login set for {user} in {args.env}. Restart the gateway to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
