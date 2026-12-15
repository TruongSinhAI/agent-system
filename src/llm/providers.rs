use super::client::{LlmClient, LlmRequest, LlmResponse};

pub struct OpenAiProvider;

impl OpenAiProvider {
    pub fn new(api_key: &str) -> LlmClient {
        LlmClient::new_openai(api_key)
    }
}

pub struct OllamaProvider;

impl OllamaProvider {
    pub fn new(base_url: &str) -> LlmClient {
        LlmClient::new_ollama(base_url)
    }
}

pub fn get_default_provider() -> Option<LlmClient> {
    // Try environment variables
    if let Ok(api_key) = std::env::var("OPENAI_API_KEY") {
        return Some(LlmClient::new_openai(&api_key));
    }

    if let Ok(ollama_url) = std::env::var("OLLAMA_URL") {
        return Some(LlmClient::new_ollama(&ollama_url));
    }

    // Default to Ollama on localhost
    Some(LlmClient::new_ollama("http://localhost:11434"))
}
