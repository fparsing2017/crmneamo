import os
import sqlite3
from datetime import datetime
from pathlib import Path

import bcrypt

DB_PATH = os.environ.get("DATABASE_PATH", "/data/crm.db")

STAGES = [
    ("Неразобранное", "#7c8ea3", 0, 0),
    ("Первичный контакт", "#4c8bf5", 0, 0),
    ("Переговоры", "#f5a623", 0, 0),
    ("Принимают решение", "#9b59b6", 0, 0),
    ("Успешно реализовано", "#1f9d55", 1, 0),
    ("Закрыто и не реализовано", "#8b97a3", 0, 1),
]


def connect() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                telegram TEXT NOT NULL DEFAULT '',
                company TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                owner_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS stages (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                position INTEGER NOT NULL,
                color TEXT NOT NULL,
                is_success INTEGER NOT NULL DEFAULT 0,
                is_lost INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS deals (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL DEFAULT 0,
                contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                stage_id INTEGER NOT NULL REFERENCES stages(id),
                owner_id INTEGER REFERENCES users(id),
                notes TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                due_at TEXT,
                done INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'todo',
                position INTEGER NOT NULL DEFAULT 0,
                points INTEGER NOT NULL DEFAULT 0,
                description TEXT NOT NULL DEFAULT '',
                critical INTEGER NOT NULL DEFAULT 0,
                done_at TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                deal_id INTEGER REFERENCES deals(id) ON DELETE CASCADE,
                contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                assignee_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_deals_stage ON deals(stage_id, position);
            CREATE INDEX IF NOT EXISTS idx_tasks_deal ON tasks(deal_id);
            CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id, done);
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
        if "telegram" not in columns:
            conn.execute("ALTER TABLE contacts ADD COLUMN telegram TEXT NOT NULL DEFAULT ''")
        task_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        if "status" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN status TEXT NOT NULL DEFAULT 'todo'")
            conn.execute("UPDATE tasks SET status = 'done' WHERE done = 1")
        if "position" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN position INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_columns (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                position INTEGER NOT NULL,
                color TEXT NOT NULL,
                is_done INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        if conn.execute("SELECT COUNT(*) AS n FROM task_columns").fetchone()["n"] == 0:
            conn.executemany(
                "INSERT INTO task_columns (name, position, color, is_done) VALUES (?, ?, ?, ?)",
                [
                    ("К выполнению", 0, "#4c8bf5", 0),
                    ("В работе", 1, "#f5a623", 0),
                    ("Готово", 2, "#1f9d55", 1),
                ],
            )
        task_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        if "column_id" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN column_id INTEGER")
        if "points" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN points INTEGER NOT NULL DEFAULT 0")
        if "description" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        if "critical" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN critical INTEGER NOT NULL DEFAULT 0")
        if "done_at" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN done_at TEXT")
            conn.execute(
                "UPDATE tasks SET done_at = ? WHERE done = 1",
                (datetime.now().astimezone().isoformat(timespec="seconds"),),
            )
        if "archived" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('archive_days', '7')"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS time_entries (
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                started_at TEXT NOT NULL,
                stopped_at TEXT,
                seconds INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_time_entries_task ON time_entries(task_id)"
        )
        named = {
            row["name"]: row["id"]
            for row in conn.execute("SELECT id, name FROM task_columns")
        }
        open_id = conn.execute(
            "SELECT id FROM task_columns WHERE is_done = 0 ORDER BY position, id LIMIT 1"
        ).fetchone()
        done_id = conn.execute(
            "SELECT id FROM task_columns WHERE is_done = 1 ORDER BY position, id LIMIT 1"
        ).fetchone()
        open_id = open_id["id"] if open_id else done_id["id"]
        done_id = done_id["id"] if done_id else open_id
        doing_id = named.get("В работе", open_id)
        conn.execute(
            "UPDATE tasks SET column_id = ? WHERE column_id IS NULL AND (status = 'done' OR done = 1)",
            (done_id,),
        )
        conn.execute(
            "UPDATE tasks SET column_id = ? WHERE column_id IS NULL AND status = 'doing'",
            (doing_id,),
        )
        conn.execute(
            "UPDATE tasks SET column_id = ? WHERE column_id IS NULL",
            (named.get("К выполнению", open_id),),
        )
        count = conn.execute("SELECT COUNT(*) AS n FROM stages").fetchone()["n"]
        if count == 0:
            conn.executemany(
                "INSERT INTO stages (name, position, color, is_success, is_lost) VALUES (?, ?, ?, ?, ?)",
                [(name, i, color, success, lost) for i, (name, color, success, lost) in enumerate(STAGES)],
            )
        users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        email = os.environ.get("CRM_ADMIN_EMAIL", "").strip()
        password = os.environ.get("CRM_ADMIN_PASSWORD", "")
        if users == 0 and email and password:
            name = os.environ.get("CRM_ADMIN_NAME", "Администратор").strip() or "Администратор"
            hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
            conn.execute(
                "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, 1)",
                (name, email, hashed),
            )
            print(f"Создан администратор {email}")
        conn.commit()
    finally:
        conn.close()
