use anyhow::Result;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TelegramMessage {
    pub message_id: i64,
    pub from: User,
    pub chat: Chat,
    pub text: String,
    pub date: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct User {
    pub id: i64,
    pub is_bot: bool,
    pub first_name: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Chat {
    pub id: i64,
    #[serde(rename = "type")]
    pub chat_type: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TelegramResponse {
    pub ok: bool,
    pub result: Option<serde_json::Value>,
}

pub struct TelegramBot {
    bot_token: String,
    client: reqwest::blocking::Client,
}

impl TelegramBot {
    pub fn new(bot_token: &str) -> Self {
        Self {
            bot_token: bot_token.to_string(),
            client: reqwest::blocking::Client::new(),
        }
    }

    pub fn send_message(&self, chat_id: i64, text: &str) -> Result<()> {
        let url = format!("https://api.telegram.org/bot{}/sendMessage", self.bot_token);

        let body = serde_json::json!({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
        });

        let response: TelegramResponse = self.client
            .post(&url)
            .json(&body)
            .send()?
            .json()?;

        if !response.ok {
            return Err(anyhow::anyhow!("Telegram API error"));
        }

        Ok(())
    }

    pub fn get_updates(&self, offset: Option<i64>) -> Result<Vec<TelegramMessage>> {
        let mut url = format!("https://api.telegram.org/bot{}/getUpdates", self.bot_token);

        if let Some(off) = offset {
            url.push_str(&format!("?offset={}", off));
        }

        let response: TelegramResponse = self.client
            .get(&url)
            .send()?
            .json()?;

        if !response.ok {
            return Err(anyhow::anyhow!("Telegram API error"));
        }

        let updates = response.result
            .and_then(|r| serde_json::from_value(r).ok())
            .unwrap_or_default();

        Ok(updates)
    }

    pub fn parse_command(&self, text: &str) -> Option<Command> {
        if !text.starts_with('/') {
            return None;
        }

        let parts: Vec<&str> = text.splitn(2, ' ').collect();
        let cmd = parts[0].trim_start_matches('/');

        match cmd {
            "approve" => Some(Command::Approve {
                task_id: parts.get(1).and_then(|s| s.parse().ok())?,
            }),
            "reject" => Some(Command::Reject {
                task_id: parts.get(1).and_then(|s| s.split_whitespace().next()).and_then(|s| s.parse().ok())?,
                reason: parts.get(1).and_then(|s| s.splitn(2, ' ').nth(1)).unwrap_or("no reason").to_string(),
            }),
            "details" => Some(Command::Details {
                task_id: parts.get(1).and_then(|s| s.parse().ok())?,
            }),
            "status" => Some(Command::Status),
            "add_task" => Some(Command::AddTask {
                description: parts.get(1)?.to_string(),
            }),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub enum Command {
    Approve { task_id: i64 },
    Reject { task_id: i64, reason: String },
    Details { task_id: i64 },
    Status,
    AddTask { description: String },
}
