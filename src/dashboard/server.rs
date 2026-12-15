use anyhow::Result;
use rusqlite::Connection;
use serde::Serialize;
use std::sync::{Arc, Mutex};

#[derive(Debug, Serialize)]
pub struct TaskInfo {
    pub id: i64,
    pub description: String,
    pub source: String,
    pub priority: String,
    pub status: String,
    pub created_at: String,
    pub approved_by: Option<String>,
    pub completed_at: Option<String>,
    pub eval_score: Option<f64>,
}

#[derive(Debug, Serialize)]
pub struct ActionInfo {
    pub id: i64,
    pub timestamp: String,
    pub task_id: Option<i64>,
    pub agent_type: String,
    pub action: String,
    pub outcome: String,
    pub duration_ms: Option<i64>,
    pub eval_score: Option<f64>,
    pub feedback: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct SystemStats {
    pub total_tasks: i64,
    pub pending_tasks: i64,
    pub in_progress_tasks: i64,
    pub approved_tasks: i64,
    pub completed_tasks: i64,
    pub failed_tasks: i64,
    pub total_actions: i64,
    pub avg_eval_score: Option<f64>,
    pub harness_lessons: i64,
}

pub struct DashboardServer {
    db_path: String,
    port: u16,
}

impl DashboardServer {
    pub fn new(db_path: &str, port: u16) -> Self {
        Self {
            db_path: db_path.to_string(),
            port,
        }
    }

    pub fn start(&self) -> Result<()> {
        let server = tiny_http::Server::http(format!("0.0.0.0:{}", self.port))
            .map_err(|e| anyhow::anyhow!("Failed to start server: {}", e))?;

        println!("Dashboard server starting on port {}...", self.port);

        for request in server.incoming_requests() {
            
            let path = request.url();
            let method = request.method().as_str().to_string();

            let response = if path == "/" || path == "/index.html" {
                self.serve_html()
            } else if path == "/api/tasks" && method == "GET" {
                self.serve_tasks()
            } else if path == "/api/actions" && method == "GET" {
                self.serve_actions()
            } else if path == "/api/stats" && method == "GET" {
                self.serve_stats()
            } else {
                tiny_http::Response::from_string("Not Found").with_status_code(404)
            };

            request.respond(response)?;
        }
        Ok(())
    }

    fn serve_html(&self) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
        let html = include_str!("dashboard.html");
        tiny_http::Response::from_string(html)
            .with_header(tiny_http::Header::from_bytes(&b"Content-Type"[..], &b"text/html; charset=utf-8"[..]).unwrap())
    }

    fn serve_tasks(&self) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
        let conn = Connection::open(&self.db_path).unwrap();
        let mut stmt = conn.prepare(
            "SELECT id, description, source, priority, status, created_at, approved_by, completed_at, eval_score 
             FROM tasks ORDER BY created_at DESC LIMIT 100"
        ).unwrap();

        let tasks: Vec<TaskInfo> = stmt.query_map([], |row| {
            Ok(TaskInfo {
                id: row.get(0)?,
                description: row.get(1)?,
                source: row.get(2)?,
                priority: row.get(3)?,
                status: row.get(4)?,
                created_at: row.get(5)?,
                approved_by: row.get(6)?,
                completed_at: row.get(7)?,
                eval_score: row.get(8)?,
            })
        }).unwrap().filter_map(|r| r.ok()).collect();

        let json = serde_json::to_string(&tasks).unwrap_or_else(|_| "[]".to_string());
        
        tiny_http::Response::from_string(json)
            .with_header(tiny_http::Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap())
    }

    fn serve_actions(&self) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
        let conn = Connection::open("logs/actions.db").unwrap();
        let mut stmt = conn.prepare(
            "SELECT id, timestamp, task_id, agent_type, action, outcome, duration_ms, eval_score, feedback 
             FROM actions ORDER BY timestamp DESC LIMIT 200"
        ).unwrap();

        let actions: Vec<ActionInfo> = stmt.query_map([], |row| {
            Ok(ActionInfo {
                id: row.get(0)?,
                timestamp: row.get(1)?,
                task_id: row.get(2)?,
                agent_type: row.get(3)?,
                action: row.get(4)?,
                outcome: row.get(5)?,
                duration_ms: row.get(6)?,
                eval_score: row.get(7)?,
                feedback: row.get(8)?,
            })
        }).unwrap().filter_map(|r| r.ok()).collect();

        let json = serde_json::to_string(&actions).unwrap_or_else(|_| "[]".to_string());
        
        tiny_http::Response::from_string(json)
            .with_header(tiny_http::Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap())
    }

    fn serve_stats(&self) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
        let conn = Connection::open(&self.db_path).unwrap();
        
        let total_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks", [], |row| row.get(0)).unwrap_or(0);
        let pending_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks WHERE status = 'pending'", [], |row| row.get(0)).unwrap_or(0);
        let in_progress_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks WHERE status = 'in_progress'", [], |row| row.get(0)).unwrap_or(0);
        let approved_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks WHERE status = 'approved'", [], |row| row.get(0)).unwrap_or(0);
        let completed_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks WHERE status = 'completed'", [], |row| row.get(0)).unwrap_or(0);
        let failed_tasks: i64 = conn.query_row("SELECT COUNT(*) FROM tasks WHERE status = 'failed'", [], |row| row.get(0)).unwrap_or(0);
        
        let actions_conn = Connection::open("logs/actions.db").unwrap();
        let total_actions: i64 = actions_conn.query_row("SELECT COUNT(*) FROM actions", [], |row| row.get(0)).unwrap_or(0);
        let avg_eval_score: Option<f64> = actions_conn.query_row("SELECT AVG(eval_score) FROM actions WHERE eval_score IS NOT NULL", [], |row| row.get(0)).unwrap_or(None);

        // Harness lessons stats (from Hermes harness_lessons.json)
        let harness_lessons: i64 = std::fs::read_to_string("/home/sinhhpt/.hermes/harness_lessons.json")
            .ok()
            .and_then(|s| serde_json::from_str::<Vec<serde_json::Value>>(&s).ok())
            .map(|v| v.len() as i64)
            .unwrap_or(0);

        let stats = SystemStats {
            total_tasks,
            pending_tasks,
            in_progress_tasks,
            approved_tasks,
            completed_tasks,
            failed_tasks,
            total_actions,
            avg_eval_score,
            harness_lessons,
        };

        let json = serde_json::to_string(&stats).unwrap_or_else(|_| "{}".to_string());
        
        tiny_http::Response::from_string(json)
            .with_header(tiny_http::Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap())
    }
}
