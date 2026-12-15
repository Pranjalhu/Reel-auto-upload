"""SQLite स्टोरेज। पासवर्ड और Instagram सेशन encrypted (Fernet) रखे जाते हैं।

टेबल:
  users     — Telegram यूज़र + सेव किया हुआ अकाउंट-चुनाव और पिछला कैप्शन
  accounts  — Instagram अकाउंट (encrypted पासवर्ड/सेशन, स्टेटस)
  batches   — एक बार में भेजी गई वीडियो का ग्रुप (एक कैप्शन)
  videos    — batch की हर वीडियो (डिस्क पर फ़ाइल)
  jobs      — हर (वीडियो × अकाउंट) का अपलोड काम — यही queue है
  reels     — अकाउंट की Reels और उनके views (डैशबोर्ड के लिए)
"""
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


def now() -> int:
    return int(time.time())


@contextmanager
def _conn():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _add_column(con, table: str, column: str, ddl: str) -> None:
    cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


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
            CREATE TABLE IF NOT EXISTS batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                caption TEXT,
                created INTEGER,
                status_chat INTEGER,
                status_msg INTEGER,
                finished INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                position INTEGER,
                path TEXT,
                thumb TEXT,
                cleaned INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                video_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                status TEXT DEFAULT 'pending',
                attempts INTEGER DEFAULT 0,
                next_try INTEGER DEFAULT 0,
                error TEXT,
                media_code TEXT,
                updated INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, next_try);
            CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id);
            CREATE TABLE IF NOT EXISTS reels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                views INTEGER DEFAULT 0,
                taken_at INTEGER,
                from_bot INTEGER DEFAULT 0,
                updated INTEGER,
                UNIQUE(account_id, code)
            );
            """
        )
        _add_column(con, "users", "selected", "TEXT")
        _add_column(con, "users", "last_caption", "TEXT")
        _add_column(con, "accounts", "ig_user_id", "TEXT")
        _add_column(con, "accounts", "status", "TEXT DEFAULT 'ok'")
        _add_column(con, "accounts", "views_refreshed", "INTEGER")
        _add_column(con, "accounts", "alerted", "INTEGER DEFAULT 0")
        # पुराने बॉट वर्ज़न के अपलोड को reels में ले आना
        con.execute(
            "INSERT OR IGNORE INTO reels(account_id, code, views, taken_at, from_bot, updated) "
            "SELECT account_id, media_code, 0, created, 1, NULL FROM uploads "
            "WHERE media_code IS NOT NULL AND account_id IN (SELECT id FROM accounts)"
        )
        # रीस्टार्ट के बाद 'running' में अटके काम वापस queue में
        con.execute("UPDATE jobs SET status='pending' WHERE status='running'")


# ───────────────────────── users ─────────────────────────

def touch_user(tg_id: int, name: str) -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO users(tg_id, name, joined) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name=excluded.name",
            (tg_id, name, now()),
        )


def get_selected(tg_id: int) -> list[int]:
    with _conn() as con:
        row = con.execute("SELECT selected FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    if not row or not row["selected"]:
        return []
    valid = {a["id"] for a in list_accounts(tg_id)}
    return [i for i in json.loads(row["selected"]) if i in valid]


def set_selected(tg_id: int, ids: list[int]) -> None:
    with _conn() as con:
        con.execute("UPDATE users SET selected=? WHERE tg_id=?", (json.dumps(sorted(set(ids))), tg_id))


def get_last_caption(tg_id: int) -> Optional[str]:
    with _conn() as con:
        row = con.execute("SELECT last_caption FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return row["last_caption"] if row else None


def set_last_caption(tg_id: int, caption: str) -> None:
    with _conn() as con:
        con.execute("UPDATE users SET last_caption=? WHERE tg_id=?", (caption, tg_id))


# ───────────────────────── accounts ─────────────────────────

def save_account(tg_id: int, username: str, password: str, settings: dict,
                 ig_user_id: Optional[str] = None) -> int:
    username = username.lower()
    with _conn() as con:
        con.execute(
            "INSERT INTO accounts(tg_id, ig_username, password_enc, settings_enc, created, "
            "ig_user_id, status, alerted) VALUES(?,?,?,?,?,?,'ok',0) "
            "ON CONFLICT(tg_id, ig_username) DO UPDATE SET "
            "password_enc=excluded.password_enc, settings_enc=excluded.settings_enc, "
            "ig_user_id=COALESCE(excluded.ig_user_id, ig_user_id), status='ok', alerted=0",
            (tg_id, username, encrypt(password), encrypt(json.dumps(settings)), now(),
             str(ig_user_id) if ig_user_id else None),
        )
        row = con.execute(
            "SELECT id FROM accounts WHERE tg_id=? AND ig_username=?", (tg_id, username)
        ).fetchone()
        account_id = row["id"]
        # दोबारा लॉगिन हुआ — रुके हुए अपलोड फिर से चालू
        con.execute(
            "UPDATE jobs SET status='pending', next_try=0 WHERE account_id=? AND status='waiting_login'",
            (account_id,),
        )
        return account_id


def update_settings(account_id: int, settings: dict) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE accounts SET settings_enc=? WHERE id=?",
            (encrypt(json.dumps(settings)), account_id),
        )


def set_ig_user_id(account_id: int, ig_user_id) -> None:
    with _conn() as con:
        con.execute("UPDATE accounts SET ig_user_id=? WHERE id=?", (str(ig_user_id), account_id))


def set_account_status(account_id: int, status: str) -> None:
    with _conn() as con:
        con.execute("UPDATE accounts SET status=? WHERE id=?", (status, account_id))


def mark_alerted(account_id: int) -> bool:
    """True लौटाता है अगर पहली बार alert हो रहा है (बार-बार मैसेज न जाए)।"""
    with _conn() as con:
        cur = con.execute("UPDATE accounts SET alerted=1 WHERE id=? AND alerted=0", (account_id,))
        return cur.rowcount > 0


def list_accounts(tg_id: int) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT a.id, a.ig_username, a.status, a.views_refreshed, "
            "COALESCE((SELECT SUM(views) FROM reels r WHERE r.account_id=a.id),0) AS views, "
            "(SELECT COUNT(*) FROM reels r WHERE r.account_id=a.id) AS reels "
            "FROM accounts a WHERE a.tg_id=? ORDER BY a.id",
            (tg_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def account_brief(account_id: int, tg_id: int) -> Optional[dict]:
    for a in list_accounts(tg_id):
        if a["id"] == account_id:
            return a
    return None


def get_account(account_id: int, tg_id: Optional[int] = None) -> Optional[dict]:
    """पूरी जानकारी (decrypted)। tg_id दिया हो तो सिर्फ उसी यूज़र का।"""
    with _conn() as con:
        if tg_id is None:
            row = con.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        else:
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
        "ig_user_id": row["ig_user_id"],
        "status": row["status"] or "ok",
    }


def delete_account(account_id: int, tg_id: int) -> bool:
    with _conn() as con:
        cur = con.execute("DELETE FROM accounts WHERE id=? AND tg_id=?", (account_id, tg_id))
        if cur.rowcount:
            con.execute(
                "UPDATE jobs SET status='cancelled', updated=? WHERE account_id=? "
                "AND status IN ('pending','waiting_login','running')",
                (now(), account_id),
            )
            con.execute("DELETE FROM reels WHERE account_id=?", (account_id,))
        return cur.rowcount > 0


# ───────────────────────── batches / videos / jobs ─────────────────────────

def create_batch(tg_id: int, caption: str, video_files: list[tuple[str, str]],
                 account_ids: list[int]) -> int:
    """video_files: [(video_path, thumb_path)]. हर वीडियो × हर अकाउंट का job बनता है।"""
    with _conn() as con:
        cur = con.execute(
            "INSERT INTO batches(tg_id, caption, created) VALUES(?,?,?)", (tg_id, caption, now())
        )
        batch_id = cur.lastrowid
        for pos, (vpath, tpath) in enumerate(video_files, 1):
            vid = con.execute(
                "INSERT INTO videos(batch_id, position, path, thumb) VALUES(?,?,?,?)",
                (batch_id, pos, vpath, tpath),
            ).lastrowid
            for acc in account_ids:
                con.execute(
                    "INSERT INTO jobs(batch_id, video_id, account_id, tg_id, updated) "
                    "VALUES(?,?,?,?,?)",
                    (batch_id, vid, acc, tg_id, now()),
                )
        return batch_id


def set_batch_message(batch_id: int, chat_id: int, msg_id: int) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE batches SET status_chat=?, status_msg=? WHERE id=?", (chat_id, msg_id, batch_id)
        )


def get_batch(batch_id: int) -> Optional[dict]:
    with _conn() as con:
        row = con.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    return dict(row) if row else None


def mark_batch_finished(batch_id: int) -> bool:
    with _conn() as con:
        cur = con.execute("UPDATE batches SET finished=1 WHERE id=? AND finished=0", (batch_id,))
        return cur.rowcount > 0


def batch_stats(batch_id: int) -> dict:
    with _conn() as con:
        rows = con.execute(
            "SELECT status, COUNT(*) c FROM jobs WHERE batch_id=? GROUP BY status", (batch_id,)
        ).fetchall()
        n_videos = con.execute(
            "SELECT COUNT(*) c FROM videos WHERE batch_id=?", (batch_id,)
        ).fetchone()["c"]
        n_acc = con.execute(
            "SELECT COUNT(DISTINCT account_id) c FROM jobs WHERE batch_id=?", (batch_id,)
        ).fetchone()["c"]
    s = {r["status"]: r["c"] for r in rows}
    total = sum(s.values())
    return {
        "total": total,
        "done": s.get("done", 0),
        "failed": s.get("failed", 0),
        "cancelled": s.get("cancelled", 0),
        "running": s.get("running", 0),
        "pending": s.get("pending", 0),
        "waiting_login": s.get("waiting_login", 0),
        "videos": n_videos,
        "accounts": n_acc,
    }


def batch_account_summary(batch_id: int) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT j.account_id, COALESCE(a.ig_username,'(हटाया गया)') AS username, "
            "SUM(j.status='done') AS done, SUM(j.status='failed') AS failed, "
            "SUM(j.status IN ('pending','running','waiting_login')) AS left_, "
            "MAX(CASE WHEN j.status='failed' THEN j.error END) AS error "
            "FROM jobs j LEFT JOIN accounts a ON a.id=j.account_id "
            "WHERE j.batch_id=? GROUP BY j.account_id ORDER BY j.account_id",
            (batch_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def active_batches(tg_id: Optional[int] = None) -> list[dict]:
    with _conn() as con:
        if tg_id is None:
            rows = con.execute("SELECT * FROM batches WHERE finished=0 ORDER BY id").fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM batches WHERE finished=0 AND tg_id=? ORDER BY id", (tg_id,)
            ).fetchall()
    return [dict(r) for r in rows]


def recent_batches(tg_id: int, limit: int = 5) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM batches WHERE tg_id=? ORDER BY id DESC LIMIT ?", (tg_id, limit)
        ).fetchall()
    return [dict(r) for r in rows]


def cancel_batch(batch_id: int, tg_id: int) -> int:
    with _conn() as con:
        cur = con.execute(
            "UPDATE jobs SET status='cancelled', updated=? WHERE batch_id=? AND tg_id=? "
            "AND status IN ('pending','waiting_login')",
            (now(), batch_id, tg_id),
        )
        return cur.rowcount


def retry_failed(batch_id: int, tg_id: int) -> int:
    with _conn() as con:
        cur = con.execute(
            "UPDATE jobs SET status='pending', attempts=0, next_try=0, error=NULL, updated=? "
            "WHERE batch_id=? AND tg_id=? AND status='failed'",
            (now(), batch_id, tg_id),
        )
        if cur.rowcount:
            con.execute("UPDATE batches SET finished=0 WHERE id=?", (batch_id,))
        return cur.rowcount


def due_jobs(limit: int = 50) -> list[dict]:
    """चलाने लायक काम — जिनका टाइम आ गया और अकाउंट ठीक है।"""
    with _conn() as con:
        rows = con.execute(
            "SELECT j.*, v.path, v.thumb, v.position, b.caption FROM jobs j "
            "JOIN videos v ON v.id=j.video_id JOIN batches b ON b.id=j.batch_id "
            "JOIN accounts a ON a.id=j.account_id "
            "WHERE j.status='pending' AND j.next_try<=? AND COALESCE(a.status,'ok')='ok' "
            "ORDER BY j.next_try, j.id LIMIT ?",
            (now(), limit),
        ).fetchall()
    return [dict(r) for r in rows]


def update_job(job_id: int, **fields) -> None:
    fields["updated"] = now()
    keys = ", ".join(f"{k}=?" for k in fields)
    with _conn() as con:
        con.execute(f"UPDATE jobs SET {keys} WHERE id=?", (*fields.values(), job_id))


def pause_account_jobs(account_id: int) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE jobs SET status='waiting_login' WHERE account_id=? AND status IN ('pending','running')",
            (account_id,),
        )


def videos_to_clean() -> list[dict]:
    """जिन वीडियो के सारे जॉब खत्म हो गए (done/failed/cancelled) — उनकी फ़ाइल हटाई जा सकती है।"""
    with _conn() as con:
        rows = con.execute(
            "SELECT v.* FROM videos v WHERE v.cleaned=0 AND NOT EXISTS ("
            "SELECT 1 FROM jobs j WHERE j.video_id=v.id AND j.status IN ('pending','running','waiting_login','failed'))"
        ).fetchall()
    return [dict(r) for r in rows]


def old_failed_videos(older_than: int) -> list[dict]:
    """फेल हुए वीडियो की फ़ाइल कुछ दिन रखते हैं (दोबारा कोशिश के लिए), फिर हटाते हैं।"""
    with _conn() as con:
        rows = con.execute(
            "SELECT v.* FROM videos v JOIN batches b ON b.id=v.batch_id WHERE v.cleaned=0 "
            "AND b.created<? AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.video_id=v.id "
            "AND j.status IN ('pending','running','waiting_login'))",
            (older_than,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_video_cleaned(video_id: int) -> None:
    with _conn() as con:
        con.execute("UPDATE videos SET cleaned=1 WHERE id=?", (video_id,))


def queue_overview(tg_id: int) -> dict:
    with _conn() as con:
        rows = con.execute(
            "SELECT status, COUNT(*) c FROM jobs WHERE tg_id=? AND status IN "
            "('pending','running','waiting_login') GROUP BY status",
            (tg_id,),
        ).fetchall()
    return {r["status"]: r["c"] for r in rows}


# ───────────────────────── reels / views ─────────────────────────

def add_reel(account_id: int, code: str, from_bot: bool = True) -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO reels(account_id, code, views, taken_at, from_bot, updated) "
            "VALUES(?,?,0,?,?,NULL) ON CONFLICT(account_id, code) DO UPDATE SET from_bot=MAX(from_bot, excluded.from_bot)",
            (account_id, code, now(), 1 if from_bot else 0),
        )


def upsert_reel_views(account_id: int, items: list[tuple[str, int, int]]) -> None:
    """items: [(code, views, taken_at)]"""
    t = now()
    with _conn() as con:
        for code, views, taken in items:
            con.execute(
                "INSERT INTO reels(account_id, code, views, taken_at, from_bot, updated) "
                "VALUES(?,?,?,?,0,?) ON CONFLICT(account_id, code) DO UPDATE SET "
                "views=excluded.views, taken_at=COALESCE(excluded.taken_at, taken_at), updated=excluded.updated",
                (account_id, code, int(views or 0), taken, t),
            )
        con.execute("UPDATE accounts SET views_refreshed=? WHERE id=?", (t, account_id))


def list_reels(account_id: int, offset: int = 0, limit: int = 10) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM reels WHERE account_id=? ORDER BY COALESCE(taken_at,0) DESC, id DESC "
            "LIMIT ? OFFSET ?",
            (account_id, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def count_reels(account_id: int) -> int:
    with _conn() as con:
        return con.execute(
            "SELECT COUNT(*) c FROM reels WHERE account_id=?", (account_id,)
        ).fetchone()["c"]


def totals(tg_id: int) -> dict:
    with _conn() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(r.views),0) views, COUNT(r.id) reels, "
            "MIN(a.views_refreshed) oldest, MAX(a.views_refreshed) newest "
            "FROM accounts a LEFT JOIN reels r ON r.account_id=a.id WHERE a.tg_id=?",
            (tg_id,),
        ).fetchone()
        today = con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE tg_id=? AND status='done' AND updated>=?",
            (tg_id, now() - 86400),
        ).fetchone()["c"]
    d = dict(row)
    d["uploads_24h"] = today
    return d


def top_reels(tg_id: int, limit: int = 5) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT r.*, a.ig_username FROM reels r JOIN accounts a ON a.id=r.account_id "
            "WHERE a.tg_id=? ORDER BY r.views DESC LIMIT ?",
            (tg_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def bot_reel_codes(account_id: int) -> list[str]:
    with _conn() as con:
        rows = con.execute(
            "SELECT code FROM reels WHERE account_id=? AND from_bot=1", (account_id,)
        ).fetchall()
    return [r["code"] for r in rows]


# ───────────────────────── Auto Post (autopilot) ─────────────────────────

def _init_autopilot(con) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS autopilot (
            tg_id INTEGER PRIMARY KEY,
            enabled INTEGER DEFAULT 0,
            interval_min INTEGER DEFAULT 300,
            per_run INTEGER DEFAULT 1,
            caption TEXT DEFAULT '',
            accounts TEXT DEFAULT '[]',
            next_run INTEGER DEFAULT 0,
            last_run INTEGER,
            empty_alerted INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pool_videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER NOT NULL,
            path TEXT,
            thumb TEXT,
            added INTEGER,
            used INTEGER DEFAULT 0,
            batch_id INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_pool ON pool_videos(tg_id, used, id);
        """
    )
    _add_column(con, "autopilot", "cursor", "INTEGER DEFAULT 0")


def get_autopilot(tg_id: int) -> dict:
    with _conn() as con:
        _init_autopilot(con)
        row = con.execute("SELECT * FROM autopilot WHERE tg_id=?", (tg_id,)).fetchone()
        if not row:
            con.execute(
                "INSERT INTO autopilot(tg_id, accounts) VALUES(?,?)",
                (tg_id, json.dumps(get_selected(tg_id))),
            )
            row = con.execute("SELECT * FROM autopilot WHERE tg_id=?", (tg_id,)).fetchone()
    d = dict(row)
    valid = {a["id"] for a in list_accounts(tg_id)}
    d["accounts"] = [i for i in json.loads(d["accounts"] or "[]") if i in valid]
    return d


def update_autopilot(tg_id: int, **fields) -> None:
    get_autopilot(tg_id)
    if "accounts" in fields:
        fields["accounts"] = json.dumps(sorted(set(fields["accounts"])))
    keys = ", ".join(f"{k}=?" for k in fields)
    with _conn() as con:
        con.execute(f"UPDATE autopilot SET {keys} WHERE tg_id=?", (*fields.values(), tg_id))


def due_autopilots() -> list[dict]:
    with _conn() as con:
        _init_autopilot(con)
        rows = con.execute(
            "SELECT tg_id FROM autopilot WHERE enabled=1 AND next_run<=?", (now(),)
        ).fetchall()
    return [get_autopilot(r["tg_id"]) for r in rows]


def add_pool_video(tg_id: int, path: str, thumb: str) -> int:
    with _conn() as con:
        _init_autopilot(con)
        return con.execute(
            "INSERT INTO pool_videos(tg_id, path, thumb, added) VALUES(?,?,?,?)",
            (tg_id, path, thumb, now()),
        ).lastrowid


def _prune_pool(con, tg_id: int) -> None:
    """जिन pool वीडियो की फ़ाइल डिस्क पर नहीं है, उन्हें हटाना (पुराने वर्ज़न में पोस्ट के बाद फ़ाइल डिलीट होती थी)।"""
    import os
    rows = con.execute("SELECT id, path FROM pool_videos WHERE tg_id=?", (tg_id,)).fetchall()
    gone = [r["id"] for r in rows if not r["path"] or not os.path.exists(r["path"])]
    if gone:
        con.executemany("DELETE FROM pool_videos WHERE id=?", [(i,) for i in gone])


def pool_count(tg_id: int) -> int:
    with _conn() as con:
        _init_autopilot(con)
        _prune_pool(con, tg_id)
        return con.execute(
            "SELECT COUNT(*) c FROM pool_videos WHERE tg_id=?", (tg_id,)
        ).fetchone()["c"]


def take_pool_videos(tg_id: int, n: int, cursor: int) -> list[dict]:
    """Loop में अगली n वीडियो: cursor के बाद वाली, खत्म हो जाएँ तो फिर शुरू से (वीडियो कभी खत्म नहीं होतीं)।"""
    with _conn() as con:
        _init_autopilot(con)
        _prune_pool(con, tg_id)
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM pool_videos WHERE tg_id=? ORDER BY id", (tg_id,)
        ).fetchall()]
    if not rows:
        return []
    start = next((i for i, r in enumerate(rows) if r["id"] > cursor), 0)
    ordered = rows[start:] + rows[:start]
    return ordered[:max(1, n)]


def is_pool_file(path: str) -> bool:
    """ये फ़ाइल Auto Post pool की है? (तो अपलोड के बाद भी डिलीट नहीं करनी)"""
    with _conn() as con:
        _init_autopilot(con)
        return con.execute(
            "SELECT 1 FROM pool_videos WHERE path=? OR thumb=? LIMIT 1", (path, path)
        ).fetchone() is not None


def mark_auto_batch(batch_id: int) -> None:
    with _conn() as con:
        _add_column(con, "batches", "auto", "INTEGER DEFAULT 0")
        con.execute("UPDATE batches SET auto=1 WHERE id=?", (batch_id,))


def clear_pool(tg_id: int) -> list[dict]:
    """बिना इस्तेमाल हुई pool वीडियो हटाता है, उनकी फ़ाइलें लौटाता है (डिलीट करने के लिए)।"""
    with _conn() as con:
        _init_autopilot(con)
        rows = con.execute(
            "SELECT * FROM pool_videos WHERE tg_id=?", (tg_id,)
        ).fetchall()
        con.execute("DELETE FROM pool_videos WHERE tg_id=?", (tg_id,))
    return [dict(r) for r in rows]


def is_auto_batch(batch_id: int) -> bool:
    with _conn() as con:
        _init_autopilot(con)
        _add_column(con, "batches", "auto", "INTEGER DEFAULT 0")
        row = con.execute("SELECT auto FROM batches WHERE id=?", (batch_id,)).fetchone()
        if row and row["auto"]:
            return True
        return con.execute(
            "SELECT 1 FROM pool_videos WHERE batch_id=? LIMIT 1", (batch_id,)
        ).fetchone() is not None
