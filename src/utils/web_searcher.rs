use anyhow::{Result, Context};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchResult {
    pub title: String,
    pub url: String,
    pub snippet: String,
    pub source: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PaperResult {
    pub title: String,
    pub authors: Vec<String>,
    pub abstract_text: String,
    pub url: String,
    pub pdf_url: Option<String>,
    pub year: Option<i32>,
}

pub struct WebSearcher {
    client: reqwest::blocking::Client,
    cache_dir: String,
}

impl WebSearcher {
    pub fn new(cache_dir: &str) -> Result<Self> {
        fs::create_dir_all(cache_dir)?;
        
        Ok(Self {
            client: reqwest::blocking::Client::builder()
                .user_agent("AgentSystem/1.0 (Research Bot)")
                .timeout(std::time::Duration::from_secs(30))
                .build()?,
            cache_dir: cache_dir.to_string(),
        })
    }

    pub fn search_wikipedia(&self, query: &str, max_results: usize) -> Result<Vec<SearchResult>> {
        let cache_key = format!("wiki_search_{}", Self::hash_string(query));
        let cache_path = Path::new(&self.cache_dir).join(format!("{}.json", cache_key));

        if cache_path.exists() {
            let content = fs::read_to_string(&cache_path)?;
            return serde_json::from_str(&content).context("Failed to parse cached wiki results");
        }

        let encoded_query = Self::url_encode(query);
        let url = format!("https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={}&format=json&srlimit={}", encoded_query, max_results);

        let response = self.client.get(&url).send()?;
        let json: serde_json::Value = response.json()?;

        let mut results = Vec::new();

        if let Some(search_results) = json.get("query").and_then(|q| q.get("search")).and_then(|s| s.as_array()) {
            for item in search_results.iter().take(max_results) {
                let title = item.get("title").and_then(|t| t.as_str()).unwrap_or("").to_string();
                let snippet = item.get("snippet").and_then(|s| s.as_str()).unwrap_or("").to_string();
                
                let url = format!("https://en.wikipedia.org/wiki/{}", Self::url_encode(&title));
                
                results.push(SearchResult {
                    title,
                    url,
                    snippet: Self::clean_html(&snippet),
                    source: "wikipedia".to_string(),
                });
            }
        }

        fs::write(&cache_path, serde_json::to_string_pretty(&results)?)?;

        Ok(results)
    }

    pub fn search_web(&self, query: &str, max_results: usize) -> Result<Vec<SearchResult>> {
        let cache_key = format!("web_search_{}", Self::hash_string(query));
        let cache_path = Path::new(&self.cache_dir).join(format!("{}.json", cache_key));

        if cache_path.exists() {
            let content = fs::read_to_string(&cache_path)?;
            return serde_json::from_str(&content).context("Failed to parse cached search results");
        }

        let encoded_query = Self::url_encode(query);
        let url = format!("https://html.duckduckgo.com/html/?q={}", encoded_query);

        let response = self.client.get(&url).send()?;
        let html = response.text()?;

        let results = self.parse_duckduckgo_results(&html, max_results)?;

        fs::write(&cache_path, serde_json::to_string_pretty(&results)?)?;

        Ok(results)
    }

    pub fn search_arxiv(&self, query: &str, max_results: usize) -> Result<Vec<PaperResult>> {
        let cache_key = format!("arxiv_search_{}", Self::hash_string(query));
        let cache_path = Path::new(&self.cache_dir).join(format!("{}.json", cache_key));

        if cache_path.exists() {
            let content = fs::read_to_string(&cache_path)?;
            return serde_json::from_str(&content).context("Failed to parse cached arxiv results");
        }

        let encoded_query = Self::url_encode(query);
        let url = format!("https://export.arxiv.org/api/query?search_query=all:{}&max_results={}", encoded_query, max_results);

        let response = self.client.get(&url).send()?;
        let xml_text = response.text()?;

        let papers = self.parse_arxiv_response(&xml_text, max_results)?;

        fs::write(&cache_path, serde_json::to_string_pretty(&papers)?)?;

        Ok(papers)
    }

    pub fn fetch_paper_content(&self, paper: &PaperResult) -> Result<String> {
        let cache_key = format!("paper_content_{}", Self::hash_string(&paper.url));
        let cache_path = Path::new(&self.cache_dir).join(format!("{}.txt", cache_key));

        if cache_path.exists() {
            return fs::read_to_string(&cache_path).context("Failed to read cached paper");
        }

        if let Some(pdf_url) = &paper.pdf_url {
            let response = self.client.get(pdf_url).send()?;
            let content = response.text()?;
            
            let extracted = self.extract_text_from_pdf(&content)?;
            
            fs::write(&cache_path, &extracted)?;
            
            return Ok(extracted);
        }

        Ok(paper.abstract_text.clone())
    }

    fn parse_duckduckgo_results(&self, html: &str, max_results: usize) -> Result<Vec<SearchResult>> {
        let mut results = Vec::new();
        
        for line in html.lines() {
            if results.len() >= max_results {
                break;
            }

            if line.contains("result__title") && line.contains("result__url") {
                if let Some(title) = self.extract_between(line, "<a", "</a>") {
                    if let Some(url) = self.extract_href(line) {
                        let snippet = self.extract_snippet(html, &url);
                        
                        results.push(SearchResult {
                            title: Self::clean_html(&title),
                            url,
                            snippet,
                            source: "duckduckgo".to_string(),
                        });
                    }
                }
            }
        }

        Ok(results)
    }

    fn parse_arxiv_response(&self, xml_text: &str, max_results: usize) -> Result<Vec<PaperResult>> {
        let mut papers = Vec::new();
        
        for entry in xml_text.split("<entry>") {
            if papers.len() >= max_results {
                break;
            }

            if !entry.contains("<title>") {
                continue;
            }

            let title = self.extract_between(entry, "<title>", "</title>")
                .unwrap_or_else(|| "Unknown".to_string());
            
            let summary = self.extract_between(entry, "<summary>", "</summary>")
                .unwrap_or_default();
            
            let url = self.extract_between(entry, "<id>", "</id>")
                .unwrap_or_default();

            let authors: Vec<String> = entry
                .split("<author>")
                .skip(1)
                .filter_map(|chunk| {
                    self.extract_between(chunk, "<name>", "</name>")
                })
                .collect();

            let pdf_url = entry
                .split("href=")
                .skip(1)
                .find_map(|chunk| {
                    let url = chunk.split('"').nth(1)?;
                    if url.ends_with(".pdf") {
                        Some(url.to_string())
                    } else {
                        None
                    }
                });

            papers.push(PaperResult {
                title: Self::clean_html(&title),
                authors,
                abstract_text: Self::clean_html(&summary),
                url,
                pdf_url,
                year: None,
            });
        }

        Ok(papers)
    }

    fn extract_between<'a>(&self, text: &'a str, start: &str, end: &str) -> Option<String> {
        let start_idx = text.find(start)? + start.len();
        let end_idx = text[start_idx..].find(end)?;
        Some(text[start_idx..start_idx + end_idx].to_string())
    }

    fn extract_href(&self, line: &str) -> Option<String> {
        let href_start = line.find("href=\"")? + 6;
        let href_end = line[href_start..].find('"')?;
        Some(line[href_start..href_start + href_end].to_string())
    }

    fn extract_snippet(&self, html: &str, url: &str) -> String {
        if let Some(idx) = html.find(url) {
            let start = idx.saturating_sub(200);
            let end = (idx + 500).min(html.len());
            let snippet = &html[start..end];
            
            if let Some(cleaned) = self.extract_between(snippet, "<span class=\"result__snippet\">", "</span>") {
                return Self::clean_html(&cleaned);
            }
        }
        
        String::new()
    }

    fn extract_text_from_pdf(&self, _pdf_bytes: &str) -> Result<String> {
        Ok("PDF text extraction not implemented - use abstract instead".to_string())
    }

    fn clean_html(text: &str) -> String {
        text.replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", "\"")
            .replace("&#x27;", "'")
            .replace("\n", " ")
            .trim()
            .to_string()
    }

    fn url_encode(s: &str) -> String {
        let mut result = String::new();
        for byte in s.bytes() {
            match byte {
                b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                    result.push(byte as char);
                }
                _ => {
                    result.push_str(&format!("%{:02X}", byte));
                }
            }
        }
        result
    }

    fn hash_string(s: &str) -> String {
        use std::collections::hash_map::DefaultHasher;
        use std::hash::{Hash, Hasher};
        
        let mut hasher = DefaultHasher::new();
        s.hash(&mut hasher);
        format!("{:x}", hasher.finish())
    }
}