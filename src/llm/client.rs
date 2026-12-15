use anyhow::Result;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LlmMessage {
    pub role: String,
    pub content: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LlmRequest {
    pub model: String,
    pub messages: Vec<LlmMessage>,
    pub temperature: Option<f64>,
    pub max_tokens: Option<i64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LlmResponse {
    pub content: String,
    pub model: String,
    pub usage: Option<Usage>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Usage {
    pub prompt_tokens: i64,
    pub completion_tokens: i64,
    pub total_tokens: i64,
}

#[derive(Debug, Clone)]
pub enum LlmProvider {
    OpenAi { api_key: String, base_url: String },
    QnscHermes { api_key: String, base_url: String },
    Ollama { base_url: String },
}


impl LlmClient {
    pub fn new_openai(api_key: &str) -> Self {
        Self {
            provider: LlmProvider::OpenAi {
                api_key: api_key.to_string(),
                base_url: "https://api.openai.com/v1".to_string(),
            },
            client: reqwest::blocking::Client::new(),
        }
    }

    pub fn new_qnsc_hermes(api_key: &str) -> Self {
        Self {
            provider: LlmProvider::QnscHermes {
                api_key: api_key.to_string(),
                base_url: "https://llm.qnsc.vn/v1".to_string(), // Adjust based on actual QNSC endpoint
            },
            client: reqwest::blocking::Client::builder()
                .timeout(std::time::Duration::from_secs(120))
                .build()
                .unwrap_or_else(|_| reqwest::blocking::Client::new()),
        }
    }

    pub fn new_ollama(base_url: &str) -> Self {
        Self {
            provider: LlmProvider::Ollama {
                base_url: base_url.to_string(),
            },
            client: reqwest::blocking::Client::new(),
        }
    }

    pub fn complete(&self, request: LlmRequest) -> Result<LlmResponse> {
        match &self.provider {
            LlmProvider::OpenAi { api_key, base_url } => {
                self.openai_complete(api_key, base_url, &request)
            }
            LlmProvider::QnscHermes { api_key, base_url } => {
                self.qnsc_hermes_complete(api_key, base_url, &request)
            }
            LlmProvider::Ollama { base_url } => {
                self.ollama_complete(base_url, &request)
            }
        }
    }

    fn openai_complete(&self, api_key: &str, base_url: &str, request: &LlmRequest) -> Result<LlmResponse> {
        let url = format!("{}/chat/completions", base_url);

        let body = serde_json::json!({
            "model": request.model,
            "messages": request.messages,
            "temperature": request.temperature.unwrap_or(0.7),
            "max_tokens": request.max_tokens.unwrap_or(2048),
        });

        let response: serde_json::Value = self.client
            .post(&url)
            .header("Authorization", format!("Bearer {}", api_key))
            .header("Content-Type", "application/json")
            .json(&body)
            .send()?
            .json()?;

        let content = response["choices"][0]["message"]["content"]
            .as_str()
            .unwrap_or("")
            .to_string();

        let usage = response.get("usage").map(|u| Usage {
            prompt_tokens: u["prompt_tokens"].as_i64().unwrap_or(0),
            completion_tokens: u["completion_tokens"].as_i64().unwrap_or(0),
            total_tokens: u["total_tokens"].as_i64().unwrap_or(0),
        });

        Ok(LlmResponse {
            content,
            model: response["model"].as_str().unwrap_or(&request.model).to_string(),
            usage,
        })
    }

    fn qnsc_hermes_complete(&self, api_key: &str, base_url: &str, request: &LlmRequest) -> Result<LlmResponse> {
        // QNSC/Hermes API format - adjust based on actual documentation
        let url = format!("{}/chat/completions", base_url);

        let body = serde_json::json!({
            "model": request.model,
            "messages": request.messages,
            "temperature": request.temperature.unwrap_or(0.7),
            "max_tokens": request.max_tokens.unwrap_or(2048),
        });

        let response: serde_json::Value = self.client
            .post(&url)
            .header("Authorization", format!("Bearer {}", api_key))
            .header("Content-Type", "application/json")
            .json(&body)
            .send()?
            .json()?;

        // Parse response (adjust field names based on actual QNSC API)
        let content = response["choices"][0]["message"]["content"]
            .as_str()
            .or_else(|| response["data"][0]["content"].as_str())
            .unwrap_or("")
            .to_string();

        let usage = response.get("usage").map(|u| Usage {
            prompt_tokens: u["prompt_tokens"].as_i64().unwrap_or(0),
            completion_tokens: u["completion_tokens"].as_i64().unwrap_or(0),
            total_tokens: u["total_tokens"].as_i64().unwrap_or(0),
        });

        Ok(LlmResponse {
            content,
            model: response["model"].as_str().unwrap_or(&request.model).to_string(),
            usage,
        })
    }

    fn ollama_complete(&self, base_url: &str, request: &LlmRequest) -> Result<LlmResponse> {
        let url = format!("{}/api/chat", base_url);

        let body = serde_json::json!({
            "model": request.model,
            "messages": request.messages,
            "stream": false,
            "options": {
                "temperature": request.temperature.unwrap_or(0.7),
                "num_predict": request.max_tokens.unwrap_or(2048),
            }
        });

        let response: serde_json::Value = self.client
            .post(&url)
            .header("Content-Type", "application/json")
            .json(&body)
            .send()?
            .json()?;

        let content = response["message"]["content"]
            .as_str()
            .unwrap_or("")
            .to_string();

        Ok(LlmResponse {
            content,
            model: response["model"].as_str().unwrap_or(&request.model).to_string(),
            usage: None,
        })
    }

    pub fn simple_complete(&self, system_prompt: &str, user_message: &str, model: &str) -> Result<String> {
        let request = LlmRequest {
            model: model.to_string(),
            messages: vec![
                LlmMessage { role: "system".to_string(), content: system_prompt.to_string() },
                LlmMessage { role: "user".to_string(), content: user_message.to_string() },
            ],
            temperature: Some(0.7),
            max_tokens: Some(2048),
        };

        let response = self.complete(request)?;
        Ok(response.content)
    }
}

#[derive(Debug, Clone)]
pub struct LlmClient {
    provider: LlmProvider,
    client: reqwest::blocking::Client,
}
