import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

class ActionLogger:
    def __init__(self, db_path: str = "logs/actions.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.execute('''
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                task_id INTEGER,
                agent_type TEXT NOT NULL,
                action TEXT NOT NULL,
                outcome TEXT DEFAULT 'success',
                duration_ms INTEGER,
                error_traceback TEXT,
                eval_score REAL,
                feedback TEXT,
                metadata TEXT
            )
        ''')
        conn.commit()
        conn.close()

    def log_action(
        self,
        agent_type: str,
        action: str,
        task_id: int = None,
        outcome: str = "success",
        duration_ms: int = None,
        error_traceback: str = None,
        eval_score: float = None,
        feedback: str = None,
        metadata: dict = None
    ) -> int:
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.execute(
            '''INSERT INTO actions 
               (task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback, 
             json.dumps(metadata) if metadata else None)
        )
        action_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return action_id

    def get_daily_logs(self, date: str = None) -> list[dict]:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM actions WHERE DATE(timestamp) = ? ORDER BY timestamp",
            (date,)
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def get_failed_tasks(self, days: int = 7) -> list[dict]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            '''SELECT * FROM actions 
               WHERE outcome = 'fail' 
               AND timestamp >= DATE('now', '-' || ? || ' days')
               ORDER BY timestamp DESC''',
            (days,)
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def get_agent_stats(self, agent_type: str = None, days: int = 30) -> dict:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        
        query = '''
            SELECT 
                agent_type,
                COUNT(*) as total,
                SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) as success_count,
                AVG(eval_score) as avg_eval_score,
                AVG(duration_ms) as avg_duration_ms
            FROM actions
            WHERE timestamp >= DATE('now', '-' || ? || ' days')
        '''
        params = [days]
        
        if agent_type:
            query += " AND agent_type = ?"
            params.append(agent_type)
        
        query += " GROUP BY agent_type"
        
        rows = conn.execute(query, params).fetchall()
        conn.close()
        
        stats = {}
        for row in rows:
            stats[row['agent_type']] = dict(row)
        
        return stats
