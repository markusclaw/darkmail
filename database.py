"""Database layer for markus-mail. SQLite-backed, multi-account ready."""

import sqlite3
import json
import os
from datetime import datetime
from contextlib import contextmanager


class MailDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init_db()

    def _get_conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _cursor(self):
        conn = self._get_conn()
        try:
            yield conn.cursor()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        with self._cursor() as cur:
            cur.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    config TEXT NOT NULL,
                    last_sync TEXT,
                    enabled INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS emails (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    uid INTEGER NOT NULL,
                    message_id TEXT,
                    folder TEXT DEFAULT 'INBOX',
                    from_addr TEXT,
                    from_name TEXT,
                    to_addr TEXT,
                    subject TEXT,
                    date TEXT,
                    body_text TEXT,
                    body_html TEXT,
                    has_attachments INTEGER DEFAULT 0,
                    size_bytes INTEGER DEFAULT 0,
                    raw_headers TEXT,
                    fetched_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES accounts(id),
                    UNIQUE(account_id, uid, folder)
                );

                CREATE TABLE IF NOT EXISTS attachments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email_id INTEGER NOT NULL,
                    filename TEXT,
                    content_type TEXT,
                    size_bytes INTEGER,
                    local_path TEXT,
                    FOREIGN KEY (email_id) REFERENCES emails(id)
                );

                CREATE TABLE IF NOT EXISTS triage (
                    email_id INTEGER PRIMARY KEY,
                    importance_score REAL DEFAULT 5.0,
                    category TEXT,
                    summary TEXT,
                    suggested_action TEXT,
                    auto_trashed INTEGER DEFAULT 0,
                    triaged_at TEXT,
                    model_used TEXT,
                    FOREIGN KEY (email_id) REFERENCES emails(id)
                );

                CREATE TABLE IF NOT EXISTS labels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    FOREIGN KEY (email_id) REFERENCES emails(id),
                    UNIQUE(email_id, label)
                );

                CREATE INDEX IF NOT EXISTS idx_emails_account ON emails(account_id);
                CREATE INDEX IF NOT EXISTS idx_emails_date ON emails(date DESC);
                CREATE INDEX IF NOT EXISTS idx_emails_folder ON emails(account_id, folder);
                CREATE INDEX IF NOT EXISTS idx_triage_importance ON triage(importance_score DESC);
                CREATE INDEX IF NOT EXISTS idx_triage_category ON triage(category);
                CREATE INDEX IF NOT EXISTS idx_labels_email ON labels(email_id);
            """)

    # --- Account operations ---

    def upsert_account(self, account_id: str, name: str, email: str, config: dict):
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO accounts (id, name, email, config)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=?, email=?, config=?
            """, (account_id, name, email, json.dumps(config),
                  name, email, json.dumps(config)))

    def get_accounts(self):
        with self._cursor() as cur:
            cur.execute("SELECT * FROM accounts WHERE enabled=1")
            return [dict(r) for r in cur.fetchall()]

    def update_last_sync(self, account_id: str):
        with self._cursor() as cur:
            cur.execute("UPDATE accounts SET last_sync=? WHERE id=?",
                        (datetime.utcnow().isoformat(), account_id))

    # --- Email operations ---

    def email_exists(self, account_id: str, uid: int, folder: str = "INBOX") -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM emails WHERE account_id=? AND uid=? AND folder=?",
                        (account_id, uid, folder))
            return cur.fetchone() is not None

    def insert_email(self, **kwargs) -> int:
        kwargs["fetched_at"] = datetime.utcnow().isoformat()
        cols = ", ".join(kwargs.keys())
        placeholders = ", ".join(["?"] * len(kwargs))
        with self._cursor() as cur:
            cur.execute(f"INSERT INTO emails ({cols}) VALUES ({placeholders})",
                        list(kwargs.values()))
            return cur.lastrowid

    def get_emails(self, account_id: str = None, folder: str = None,
                   category: str = None, min_importance: float = None,
                   search: str = None, limit: int = 50, offset: int = 0,
                   include_trashed: bool = False):
        query = """
            SELECT e.*, t.importance_score, t.category, t.summary,
                   t.suggested_action, t.auto_trashed
            FROM emails e
            LEFT JOIN triage t ON e.id = t.email_id
            WHERE 1=1
        """
        params = []

        if account_id:
            query += " AND e.account_id = ?"
            params.append(account_id)
        if folder:
            query += " AND e.folder = ?"
            params.append(folder)
        if category:
            query += " AND t.category = ?"
            params.append(category)
        if min_importance is not None:
            query += " AND (t.importance_score >= ? OR t.importance_score IS NULL)"
            params.append(min_importance)
        if search:
            query += " AND (e.subject LIKE ? OR e.from_addr LIKE ? OR e.body_text LIKE ?)"
            params.extend([f"%{search}%"] * 3)
        if not include_trashed:
            query += " AND (t.auto_trashed = 0 OR t.auto_trashed IS NULL)"

        query += " ORDER BY t.importance_score DESC, e.date DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._cursor() as cur:
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def get_email(self, email_id: int):
        with self._cursor() as cur:
            cur.execute("""
                SELECT e.*, t.importance_score, t.category, t.summary,
                       t.suggested_action, t.auto_trashed
                FROM emails e
                LEFT JOIN triage t ON e.id = t.email_id
                WHERE e.id = ?
            """, (email_id,))
            row = cur.fetchone()
            if row:
                result = dict(row)
                cur.execute("SELECT * FROM attachments WHERE email_id=?", (email_id,))
                result["attachments"] = [dict(r) for r in cur.fetchall()]
                cur.execute("SELECT label FROM labels WHERE email_id=?", (email_id,))
                result["labels"] = [r["label"] for r in cur.fetchall()]
                return result
            return None

    def get_email_count(self, account_id: str = None, include_trashed: bool = False):
        query = """
            SELECT COUNT(*) as cnt FROM emails e
            LEFT JOIN triage t ON e.id = t.email_id
            WHERE 1=1
        """
        params = []
        if account_id:
            query += " AND e.account_id = ?"
            params.append(account_id)
        if not include_trashed:
            query += " AND (t.auto_trashed = 0 OR t.auto_trashed IS NULL)"
        with self._cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone()["cnt"]

    def get_untriaged_emails(self, limit: int = 20):
        with self._cursor() as cur:
            cur.execute("""
                SELECT e.* FROM emails e
                LEFT JOIN triage t ON e.id = t.email_id
                WHERE t.email_id IS NULL
                ORDER BY e.date DESC
                LIMIT ?
            """, (limit,))
            return [dict(r) for r in cur.fetchall()]

    # --- Triage operations ---

    def save_triage(self, email_id: int, importance_score: float, category: str,
                    summary: str, suggested_action: str, auto_trashed: bool,
                    model_used: str):
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO triage (email_id, importance_score, category, summary,
                                    suggested_action, auto_trashed, triaged_at, model_used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    importance_score=?, category=?, summary=?, suggested_action=?,
                    auto_trashed=?, triaged_at=?, model_used=?
            """, (email_id, importance_score, category, summary, suggested_action,
                  int(auto_trashed), datetime.utcnow().isoformat(), model_used,
                  importance_score, category, summary, suggested_action,
                  int(auto_trashed), datetime.utcnow().isoformat(), model_used))

    def untrash_email(self, email_id: int):
        with self._cursor() as cur:
            cur.execute("UPDATE triage SET auto_trashed=0 WHERE email_id=?", (email_id,))

    def trash_email(self, email_id: int):
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO triage (email_id, auto_trashed, triaged_at)
                VALUES (?, 1, ?)
                ON CONFLICT(email_id) DO UPDATE SET auto_trashed=1
            """, (email_id, datetime.utcnow().isoformat()))

    # --- Label operations ---

    def add_label(self, email_id: int, label: str):
        with self._cursor() as cur:
            cur.execute("INSERT OR IGNORE INTO labels (email_id, label) VALUES (?, ?)",
                        (email_id, label))

    def remove_label(self, email_id: int, label: str):
        with self._cursor() as cur:
            cur.execute("DELETE FROM labels WHERE email_id=? AND label=?",
                        (email_id, label))

    # --- Attachment operations ---

    def insert_attachment(self, email_id: int, filename: str, content_type: str,
                          size_bytes: int, local_path: str) -> int:
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO attachments (email_id, filename, content_type, size_bytes, local_path)
                VALUES (?, ?, ?, ?, ?)
            """, (email_id, filename, content_type, size_bytes, local_path))
            return cur.lastrowid

    # --- Stats ---

    def get_stats(self, account_id: str = None):
        with self._cursor() as cur:
            params = []
            where = ""
            if account_id:
                where = "WHERE e.account_id = ?"
                params = [account_id]

            cur.execute(f"""
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN t.auto_trashed = 1 THEN 1 ELSE 0 END) as trashed,
                    SUM(CASE WHEN t.importance_score >= 7 THEN 1 ELSE 0 END) as important,
                    SUM(CASE WHEN t.email_id IS NULL THEN 1 ELSE 0 END) as untriaged,
                    AVG(t.importance_score) as avg_importance
                FROM emails e
                LEFT JOIN triage t ON e.id = t.email_id
                {where}
            """, params)
            return dict(cur.fetchone())

    def get_category_counts(self, account_id: str = None):
        with self._cursor() as cur:
            params = []
            where = ""
            if account_id:
                where = "AND e.account_id = ?"
                params = [account_id]
            cur.execute(f"""
                SELECT t.category, COUNT(*) as cnt
                FROM triage t
                JOIN emails e ON e.id = t.email_id
                WHERE t.auto_trashed = 0 AND t.category IS NOT NULL {where}
                GROUP BY t.category
                ORDER BY cnt DESC
            """, params)
            return {r["category"]: r["cnt"] for r in cur.fetchall()}
