import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

class TaskStore:
    def __init__(self, db_path: str = "logs/tasks.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.execute('''
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT NOT NULL,
                source TEXT DEFAULT 'user',
                priority TEXT DEFAULT 'normal',
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                approved_by TEXT,
                completed_at TIMESTAMP,
                eval_score REAL,
                metadata TEXT
            )
        ''')
        conn.commit()
        conn.close()

    def add_task(self, description: str, source: str = "user", priority: str = "normal") -> int:
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.execute(
            "INSERT INTO tasks (description, source, priority) VALUES (?, ?, ?)",
            (description, source, priority)
        )
        task_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return task_id

    def get_pending_tasks(self) -> list[dict]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tasks WHERE status = 'pending' ORDER BY created_at").fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def approve_task(self, task_id: int, approver: str = "auto") -> bool:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE tasks SET status = 'approved', approved_by = ? WHERE id = ?",
            (approver, task_id)
        )
        conn.commit()
        conn.close()
        return True

    def reject_task(self, task_id: int, reason: str = "") -> bool:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE tasks SET status = 'rejected', metadata = ? WHERE id = ?",
            (reason, task_id)
        )
        conn.commit()
        conn.close()
        return True

    def complete_task(self, task_id: int, eval_score: float = None) -> bool:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE tasks SET status = 'completed', completed_at = CURRENT_TIMESTAMP, eval_score = ? WHERE id = ?",
            (eval_score, task_id)
        )
        conn.commit()
        conn.close()
        return True

    def get_tasks_needing_review(self) -> list[dict]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' AND priority = 'high' ORDER BY created_at"
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def get_daily_logs(self, date: str = None) -> list[dict]:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM tasks WHERE DATE(created_at) = ? ORDER BY created_at",
            (date,)
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]
