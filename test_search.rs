use agent_system::utils::web_searcher::WebSearcher;

fn main() -> anyhow::Result<()> {
    let searcher = WebSearcher::new("logs/search_cache")?;
    
    println!("Testing web search...");
    let results = searcher.search_web("Rust async programming best practices", 3)?;
    
    for result in &results {
        println!("Title: {}", result.title);
        println!("URL: {}", result.url);
        println!("Snippet: {}", result.snippet);
        println!("---");
    }
    
    println!("\nTesting arxiv search...");
    let papers = searcher.search_arxiv("large language models agents", 2)?;
    
    for paper in &papers {
        println!("Title: {}", paper.title);
        println!("Authors: {:?}", paper.authors);
        println!("Abstract: {}...", &paper.abstract_text.chars().take(100).collect::<String>());
        println!("URL: {}", paper.url);
        println!("---");
    }
    
    Ok(())
}
