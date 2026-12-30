import getpass
import hashlib
import secrets
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "signage.db"

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1)
    return f"{salt}${dk.hex()}"

def main():
    username = input("Super Admin username to reset/create [admin]: ").strip() or "admin"
    password = getpass.getpass("New temporary password (min 8 chars): ")
    if len(password) < 8:
        print("Error: Password must be at least 8 characters.")
        return

    pw_hash = hash_password(password)
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE users SET password_hash = ?, role = 'super_admin', must_change_password = 1, session_version = session_version + 1 WHERE username = ?",
                (pw_hash, username),
            )
            print(f"Reset '{username}' and invalidated all active sessions.")
        else:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, must_change_password, session_version) VALUES (?, ?, 'super_admin', 1, 1)",
                (username, pw_hash),
            )
            print(f"Created new super_admin '{username}'.")

if __name__ == "__main__":
    main()
