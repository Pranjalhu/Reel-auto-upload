"""SQLite स्टोरेज। पासवर्ड और Instagram सेशन encrypted (Fernet) रखे जाते हैं।"""
import json
import sqlite3
import time
from contextlib import contextmanager
from typing import Optional

from cryptography.fernet import Fernet

from config import DB_PATH, SECRET_KEY

_fernet = Fernet(SECRET_KEY.encode())


def encrypt(text: str) -> bytes:
    return _fernet.encrypt(text.encode())


def decrypt(blob: bytes) -> str:
    return _fernet.decrypt(blob).decode()


@contextmanager
def _conn():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init() -> None:
    with _conn() as con:
        con.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (
                tg_id INTEGER PRIMARY KEY,
                name TEXT,
                joined INTEGER
            );
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                ig_username TEXT NOT NULL,
                password_enc BLOB NOT NULL,
                settings_enc BLOB,
                created INTEGER,
                UNIQUE(tg_id, ig_username)
            );
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER,
                account_id INTEGER,
                media_code TEXT,
                created INTEGER
            );
            """
        )


def touch_user(tg_id: int, name: str) -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO users(tg_id, name, joined) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name=excluded.name",
            (tg_id, name, int(time.time())),
        )


def save_account(tg_id: int, username: str, password: str, settings: dict) -> int:
    username = username.lower()
    with _conn() as con:
        con.execute(
            "INSERT INTO accounts(tg_id, ig_username, password_enc, settings_enc, created) "
            "VALUES(?,?,?,?,?) ON CONFLICT(tg_id, ig_username) DO UPDATE SET "
            "password_enc=excluded.password_enc, settings_enc=excluded.settings_enc",
            (tg_id, username, encrypt(password), encrypt(json.dumps(settings)), int(time.time())),
        )
        row = con.execute(
            "SELECT id FROM accounts WHERE tg_id=? AND ig_username=?", (tg_id, username)
        ).fetchone()
        return row["id"]


def update_settings(account_id: int, settings: dict) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE accounts SET settings_enc=? WHERE id=?",
            (encrypt(json.dumps(settings)), account_id),
        )


def list_accounts(tg_id: int) -> list:
    with _conn() as con:
        rows = con.execute(
            "SELECT id, ig_username FROM accounts WHERE tg_id=? ORDER BY id", (tg_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_account(account_id: int, tg_id: int) -> Optional[dict]:
    """पूरी जानकारी (decrypted) — सिर्फ उसी यूज़र को जिसका अकाउंट है।"""
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM accounts WHERE id=? AND tg_id=?", (account_id, tg_id)
        ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "tg_id": row["tg_id"],
        "username": row["ig_username"],
        "password": decrypt(row["password_enc"]),
        "settings": json.loads(decrypt(row["settings_enc"])) if row["settings_enc"] else None,
    }


def delete_account(account_id: int, tg_id: int) -> bool:
    with _conn() as con:
        cur = con.execute("DELETE FROM accounts WHERE id=? AND tg_id=?", (account_id, tg_id))
        return cur.rowcount > 0


def log_upload(tg_id: int, account_id: int, code: str) -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO uploads(tg_id, account_id, media_code, created) VALUES(?,?,?,?)",
            (tg_id, account_id, code, int(time.time())),
        )
