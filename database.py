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
                    cc_addr TEXT,
                    is_read INTEGER DEFAULT 0,
                    is_flagged INTEGER DEFAULT 0,
                    fetched_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES accounts(id),
                    UNIQUE(account_id, uid, folder)
                );

                CREATE TABLE IF NOT EXISTS folders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    name TEXT NOT NULL,          -- IMAP folder path
                    display TEXT,                -- friendly label
                    role TEXT,                   -- inbox|sent|drafts|junk|trash|archive|custom
                    sort_order INTEGER DEFAULT 100,
                    FOREIGN KEY (account_id) REFERENCES accounts(id),
                    UNIQUE(account_id, name)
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
        self._migrate()

    def _migrate(self):
        """Add columns/tables that may be missing on databases created by an
        older version (SQLite has no ADD COLUMN IF NOT EXISTS)."""
        with self._cursor() as cur:
            cur.execute("PRAGMA table_info(emails)")
            cols = {r["name"] for r in cur.fetchall()}
            if "is_read" not in cols:
                cur.execute("ALTER TABLE emails ADD COLUMN is_read INTEGER DEFAULT 0")
            if "is_flagged" not in cols:
                cur.execute("ALTER TABLE emails ADD COLUMN is_flagged INTEGER DEFAULT 0")
            if "cc_addr" not in cols:
                cur.execute("ALTER TABLE emails ADD COLUMN cc_addr TEXT")
            cur.execute("""CREATE TABLE IF NOT EXISTS folders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    display TEXT,
                    role TEXT,
                    sort_order INTEGER DEFAULT 100,
                    UNIQUE(account_id, name)
                )""")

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

    def get_folder_emails(self, account_id: str, folder: str, limit: int = 50,
                          offset: int = 0, search: str = None, unread_only: bool = False):
        q = """SELECT e.*, t.importance_score, t.category, t.summary,
                      t.suggested_action, t.auto_trashed
               FROM emails e LEFT JOIN triage t ON e.id = t.email_id
               WHERE e.folder = ?"""
        params = [folder]
        if account_id:
            q += " AND e.account_id = ?"; params.append(account_id)
        if unread_only:
            q += " AND e.is_read = 0"
        if search:
            q += " AND (e.subject LIKE ? OR e.from_addr LIKE ? OR e.body_text LIKE ?)"
            params += [f"%{search}%"]*3
        q += " ORDER BY e.date DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        with self._cursor() as cur:
            cur.execute(q, params)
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

    # --- Folder operations ---

    ROLE_ORDER = {"inbox": 0, "sent": 1, "drafts": 2, "junk": 5,
                  "archive": 6, "trash": 7, "custom": 4}

    def upsert_folder(self, account_id, name, display, role):
        order = self.ROLE_ORDER.get(role, 100)
        with self._cursor() as cur:
            cur.execute("""
                INSERT INTO folders (account_id, name, display, role, sort_order)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id, name) DO UPDATE SET display=?, role=?, sort_order=?
            """, (account_id, name, display, role, order, display, role, order))

    def get_folders(self, account_id: str = None):
        with self._cursor() as cur:
            if account_id:
                cur.execute("SELECT * FROM folders WHERE account_id=? ORDER BY sort_order, display", (account_id,))
            else:
                cur.execute("SELECT * FROM folders ORDER BY sort_order, display")
            return [dict(r) for r in cur.fetchall()]

    def get_dm_emails(self, account_id: str = None):
        """DarkMail direct messages: emails tagged X-DarkMail-DM (in headers)
        or with a [DM] subject, from Inbox or Sent, newest last."""
        q = """SELECT * FROM emails
               WHERE (LOWER(raw_headers) LIKE '%x-darkmail-dm%' OR subject LIKE '[DM]%')
                 AND folder IN ('INBOX', %s)"""
        # folder for Sent varies; match any sent-like folder via subquery
        with self._cursor() as cur:
            params = []
            where_acct = ""
            if account_id:
                where_acct = " AND account_id=?"; params=[account_id]
            cur.execute(f"""
                SELECT * FROM emails
                WHERE (LOWER(raw_headers) LIKE '%x-darkmail-dm%' OR subject LIKE '[DM]%')
                {where_acct}
                ORDER BY date ASC
            """, params)
            return [dict(r) for r in cur.fetchall()]

    def get_folder_by_role(self, account_id: str, role: str):
        with self._cursor() as cur:
            cur.execute("SELECT name FROM folders WHERE account_id=? AND role=? LIMIT 1",
                        (account_id, role))
            r = cur.fetchone()
            return r["name"] if r else None

    def get_folder_counts(self, account_id: str = None):
        """Return {folder_name: {"total": n, "unread": n}} across accounts."""
        with self._cursor() as cur:
            params = []
            where = ""
            if account_id:
                where = "WHERE account_id=?"; params=[account_id]
            cur.execute(f"""
                SELECT folder,
                       COUNT(*) as total,
                       SUM(CASE WHEN is_read=0 THEN 1 ELSE 0 END) as unread
                FROM emails {where}
                GROUP BY folder
            """, params)
            return {r["folder"]: {"total": r["total"], "unread": r["unread"] or 0}
                    for r in cur.fetchall()}

    def set_flag(self, email_id: int, flag: bool = True):
        with self._cursor() as cur:
            cur.execute("UPDATE emails SET is_flagged=? WHERE id=?", (1 if flag else 0, email_id))

    def set_flag_by_uid(self, account_id, uid, folder, flag: bool):
        with self._cursor() as cur:
            cur.execute("UPDATE emails SET is_flagged=? WHERE account_id=? AND uid=? AND folder=?",
                        (1 if flag else 0, account_id, uid, folder))

    def get_flagged_emails(self, account_id: str = None, limit: int = 200):
        q = """SELECT e.*, t.importance_score, t.category, t.summary, t.auto_trashed
               FROM emails e LEFT JOIN triage t ON e.id=t.email_id
               WHERE e.is_flagged=1"""
        params = []
        if account_id:
            q += " AND e.account_id=?"; params.append(account_id)
        q += " ORDER BY e.date DESC LIMIT ?"; params.append(limit)
        with self._cursor() as cur:
            cur.execute(q, params)
            return [dict(r) for r in cur.fetchall()]

    def get_attachment(self, att_id: int):
        with self._cursor() as cur:
            cur.execute("SELECT * FROM attachments WHERE id=?", (att_id,))
            r = cur.fetchone()
            return dict(r) if r else None

    def emails_in_folder(self, account_id, folder):
        with self._cursor() as cur:
            if account_id:
                cur.execute("SELECT * FROM emails WHERE account_id=? AND folder=?", (account_id, folder))
            else:
                cur.execute("SELECT * FROM emails WHERE folder=?", (folder,))
            return [dict(r) for r in cur.fetchall()]

    def set_read_by_uid(self, account_id, uid, folder, read: bool):
        with self._cursor() as cur:
            cur.execute("UPDATE emails SET is_read=? WHERE account_id=? AND uid=? AND folder=?",
                        (1 if read else 0, account_id, uid, folder))

    def set_read(self, email_id: int, read: bool = True):
        with self._cursor() as cur:
            cur.execute("UPDATE emails SET is_read=? WHERE id=?", (1 if read else 0, email_id))

    def set_email_folder(self, email_id: int, folder: str):
        with self._cursor() as cur:
            cur.execute("UPDATE emails SET folder=? WHERE id=?", (folder, email_id))

    def delete_email_row(self, email_id: int):
        with self._cursor() as cur:
            cur.execute("DELETE FROM emails WHERE id=?", (email_id,))

    def get_placeholder_emails(self, limit: int = 50):
        """Emails left with the old 'LLM unavailable' placeholder (no real triage).
        These should be re-sorted regardless of whether the LLM is up."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT e.* FROM emails e
                JOIN triage t ON e.id = t.email_id
                WHERE t.summary LIKE 'Could not analyze%'
                ORDER BY e.date ASC
                LIMIT ?
            """, (limit,))
            return [dict(r) for r in cur.fetchall()]

    def get_heuristic_emails(self, limit: int = 20):
        """Emails triaged by the offline heuristic (model_used='heuristic'),
        ordered oldest-first so they get upgraded when the LLM returns."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT e.* FROM emails e
                JOIN triage t ON e.id = t.email_id
                WHERE t.model_used = 'heuristic'
                ORDER BY e.date ASC
                LIMIT ?
            """, (limit,))
            return [dict(r) for r in cur.fetchall()]

    def get_untriaged_emails(self, limit: int = 20):
        with self._cursor() as cur:
            cur.execute("""
                SELECT e.* FROM emails e
                LEFT JOIN triage t ON e.id = t.email_id
                WHERE t.email_id IS NULL AND e.folder = 'INBOX'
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
