use super::client::LlmClient;

pub struct OpenAiProvider;

impl OpenAiProvider {
    pub fn new(api_key: &str) -> LlmClient {
        LlmClient::new_openai(api_key)
    }
}

pub struct QnscHermesProvider;

impl QnscHermesProvider {
    pub fn new(api_key: &str) -> LlmClient {
        LlmClient::new_qnsc_hermes(api_key)
    }
}

pub struct OllamaProvider;

impl OllamaProvider {
    pub fn new(base_url: &str) -> LlmClient {
        LlmClient::new_ollama(base_url)
    }
}

pub fn get_default_provider() -> Option<LlmClient> {
    // Priority 1: QNSC/Hermes (preferred for production)
    if let Ok(api_key) = std::env::var("QNSC_API_KEY") {
        println!("Using QNSC/Hermes provider");
        return Some(LlmClient::new_qnsc_hermes(&api_key));
    }

    // Priority 2: OpenAI
    if let Ok(api_key) = std::env::var("OPENAI_API_KEY") {
        println!("Using OpenAI provider");
        return Some(LlmClient::new_openai(&api_key));
    }

    // Priority 3: Ollama (local fallback)
    if let Ok(ollama_url) = std::env::var("OLLAMA_URL") {
        println!("Using Ollama provider at {}", ollama_url);
        return Some(LlmClient::new_ollama(&ollama_url));
    }

    // Default: Try localhost Ollama
    println!("No API keys found, defaulting to localhost Ollama");
    Some(LlmClient::new_ollama("http://localhost:11434"))
}
