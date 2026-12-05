#!/usr/bin/env python3
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DaliliDB:

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init()

    def init(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id      INTEGER PRIMARY KEY,
                username         TEXT,
                first_name       TEXT,
                code             TEXT,
                student_name     TEXT,
                section          INTEGER,
                group_no         INTEGER,
                lecture_reminder INTEGER NOT NULL DEFAULT 0,
                created_at       TEXT,
                last_seen        TEXT
            );
            CREATE TABLE IF NOT EXISTS admins (
                telegram_id INTEGER PRIMARY KEY,
                added_by    INTEGER,
                added_at    TEXT
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                text       TEXT NOT NULL,
                due_at     TEXT NOT NULL,
                created_at TEXT,
                done       INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS uploads (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                filename    TEXT NOT NULL,
                path        TEXT NOT NULL,
                kind        TEXT,
                uploaded_at TEXT
            );
            CREATE TABLE IF NOT EXISTS stats (
                key   TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                role       TEXT NOT NULL,
                text       TEXT NOT NULL,
                created_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_messages_user_time
                ON messages (user_id, created_at);
            CREATE TABLE IF NOT EXISTS study_state (
                user_id    INTEGER PRIMARY KEY,
                subject    TEXT,
                topic      TEXT,
                last_page  INTEGER,
                last_chunk INTEGER,
                updated_at TEXT
            );
            """)
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(users)").fetchall()]
            if "group_no" not in cols:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN group_no INTEGER")
            if "banned" not in cols:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0")
            if "custom_limit" not in cols:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN custom_limit INTEGER")
            self._conn.commit()

    def upsert_user(self, telegram_id: int, username: str | None = None,
                    first_name: str | None = None):
        with self._lock:
            self._conn.execute(
                """INSERT INTO users (telegram_id, username, first_name,
                                      created_at, last_seen)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                       username = excluded.username,
                       first_name = excluded.first_name,
                       last_seen = excluded.last_seen""",
                (telegram_id, username, first_name, _now(), _now()),
            )
            self._conn.commit()

    def get_user(self, telegram_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?",
                (telegram_id,)).fetchone()
        return dict(row) if row else None

    def link_student(self, telegram_id: int, code: str,
                     student_name: str, section: int | None):
        with self._lock:
            self._conn.execute(
                """UPDATE users SET code = ?, student_name = ?,
                       section = ?, last_seen = ? WHERE telegram_id = ?""",
                (code, student_name, section, _now(), telegram_id),
            )
            self._conn.commit()

    def set_section(self, telegram_id: int, section: int):
        with self._lock:
            self._conn.execute(
                "UPDATE users SET section = ?, last_seen = ? WHERE telegram_id = ?",
                (section, _now(), telegram_id),
            )
            self._conn.commit()

    def set_student_name(self, telegram_id: int, name: str):
        with self._lock:
            self._conn.execute(
                "UPDATE users SET student_name = ?, last_seen = ? "
                "WHERE telegram_id = ?",
                (name, _now(), telegram_id),
            )
            self._conn.commit()

    def set_group(self, telegram_id: int, group_no: int):
        with self._lock:
            self._conn.execute(
                "UPDATE users SET group_no = ?, last_seen = ? WHERE telegram_id = ?",
                (group_no, _now(), telegram_id),
            )
            self._conn.commit()

    def set_banned(self, telegram_id: int, banned: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET banned = ? WHERE telegram_id = ?",
                (1 if banned else 0, telegram_id))
            self._conn.commit()
            return cur.rowcount > 0

    def is_banned(self, telegram_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT banned FROM users WHERE telegram_id = ?",
                (telegram_id,)).fetchone()
        return bool(row and row["banned"])

    def get_custom_limit(self, telegram_id: int) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT custom_limit FROM users WHERE telegram_id = ?",
                (telegram_id,)).fetchone()
            return row["custom_limit"] if row else None

    def set_custom_limit(self, telegram_id: int,
                         limit: int | None) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET custom_limit = ? WHERE telegram_id = ?",
                (limit, telegram_id))
            self._conn.commit()
            return cur.rowcount > 0

    def set_lecture_reminder(self, telegram_id: int, enabled: bool):
        with self._lock:
            self._conn.execute(
                "UPDATE users SET lecture_reminder = ? WHERE telegram_id = ?",
                (1 if enabled else 0, telegram_id),
            )
            self._conn.commit()

    def list_users(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def is_admin(self, telegram_id: int, owner_id: int) -> bool:
        if telegram_id == owner_id:
            return True
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM admins WHERE telegram_id = ?",
                (telegram_id,)).fetchone()
        return row is not None

    def add_admin(self, telegram_id: int, added_by: int) -> bool:
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO admins (telegram_id, added_by, added_at)"
                    " VALUES (?, ?, ?)",
                    (telegram_id, added_by, _now()),
                )
                self._conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def remove_admin(self, telegram_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM admins WHERE telegram_id = ?", (telegram_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_admins(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT telegram_id FROM admins ORDER BY added_at").fetchall()
        return [r[0] for r in rows]

    def add_reminder(self, user_id: int, text: str, due_at: datetime) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reminders (user_id, text, due_at, created_at)"
                " VALUES (?, ?, ?, ?)",
                (user_id, text, due_at.isoformat(timespec="seconds"), _now()),
            )
            self._conn.commit()
            return cur.lastrowid

    def get_pending_reminders(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE done = 0"
                " ORDER BY due_at").fetchall()
        return [dict(r) for r in rows]

    def list_user_reminders(self, user_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? AND done = 0"
                " ORDER BY due_at",
                (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def mark_reminder_done(self, reminder_id: int):
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET done = 1 WHERE id = ?",
                (reminder_id,),
            )
            self._conn.commit()

    def delete_reminder(self, reminder_id: int, user_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM reminders WHERE id = ? AND user_id = ?",
                (reminder_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def add_upload(self, user_id: int, filename: str, path: str,
                   kind: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO uploads (user_id, filename, path, kind, uploaded_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (user_id, filename, path, kind, _now()),
            )
            self._conn.commit()
            return cur.lastrowid

    def list_uploads(self, user_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM uploads WHERE user_id = ? ORDER BY uploaded_at DESC",
                (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_upload(self, upload_id: int, user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM uploads WHERE id = ? AND user_id = ?",
                (upload_id, user_id)).fetchone()
        return dict(row) if row else None

    def delete_upload(self, upload_id: int, user_id: int) -> dict | None:
        up = self.get_upload(upload_id, user_id)
        if not up:
            return None
        with self._lock:
            self._conn.execute(
                "DELETE FROM uploads WHERE id = ? AND user_id = ?",
                (upload_id, user_id),
            )
            self._conn.commit()
        return up

    MAX_MESSAGES_PER_USER = 500

    def add_message(self, user_id: int, role: str, text: str,
                    created_at: str | None = None) -> int:
        text = (text or "")[:4000]
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (user_id, role, text, created_at)"
                " VALUES (?, ?, ?, ?)",
                (user_id, role, text, created_at or _now()),
            )
            row_id = cur.lastrowid
            count = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE user_id = ?",
                (user_id,)).fetchone()[0]
            if count > self.MAX_MESSAGES_PER_USER:
                self._conn.execute(
                    "DELETE FROM messages WHERE user_id = ? AND id NOT IN "
                    "(SELECT id FROM messages WHERE user_id = ? "
                    "ORDER BY id DESC LIMIT ?)",
                    (user_id, user_id, self.MAX_MESSAGES_PER_USER),
                )
            self._conn.commit()
            return row_id

    def get_recent_messages(self, user_id: int, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ("
                "  SELECT * FROM messages WHERE user_id = ?"
                "  ORDER BY created_at DESC, id DESC LIMIT ?"
                ") ORDER BY created_at ASC, id ASC",
                (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_message_count(self, user_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE user_id = ?",
                (user_id,)).fetchone()
        return row[0] if row else 0

    def set_study_state(self, user_id: int, subject: str | None,
                        topic: str | None, last_page: int | None = None,
                        last_chunk: int | None = None):
        with self._lock:
            self._conn.execute(
                """INSERT INTO study_state
                       (user_id, subject, topic, last_page, last_chunk,
                        updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                       subject = excluded.subject,
                       topic = excluded.topic,
                       last_page = excluded.last_page,
                       last_chunk = excluded.last_chunk,
                       updated_at = excluded.updated_at""",
                (user_id, subject, topic, last_page, last_chunk, _now()),
            )
            self._conn.commit()

    def get_study_state(self, user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM study_state WHERE user_id = ?",
                (user_id,)).fetchone()
        return dict(row) if row else None

    def inc_stat(self, key: str, amount: int = 1):
        with self._lock:
            self._conn.execute(
                """INSERT INTO stats (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = value + ?""",
                (key, amount, amount),
            )
            self._conn.commit()

    def get_stat(self, key: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM stats WHERE key = ?", (key,)).fetchone()
        return row[0] if row else 0

    def get_stats_summary(self) -> dict:
        with self._lock:
            users = self._conn.execute(
                "SELECT COUNT(*) FROM users").fetchone()[0]
            linked = self._conn.execute(
                "SELECT COUNT(*) FROM users WHERE code IS NOT NULL").fetchone()[0]
            pending = self._conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE done = 0").fetchone()[0]
            uploads = self._conn.execute(
                "SELECT COUNT(*) FROM uploads").fetchone()[0]
        return {
            "users": users,
            "linked": linked,
            "questions": self.get_stat("questions"),
            "files": self.get_stat("files"),
            "pending_reminders": pending,
            "uploads": uploads,
        }

    def close(self):
        with self._lock:
            self._conn.close()
