pub fn test_github_search() -> anyhow::Result<()> {
    use crate::utils::web_searcher::WebSearcher;
    
    println!("Testing GitHub repo search...");
    let searcher = WebSearcher::new("logs/search_cache")?;
    
    let repos = searcher.search_github_repos("ai agent framework", 5)?;
    
    for repo in &repos {
        println!("Name: {}", repo.full_name);
        println!("Description: {}", repo.description);
        println!("Stars: {} | Forks: {}", repo.stars, repo.forks);
        println!("Language: {:?}", repo.language);
        println!("Topics: {:?}", repo.topics);
        println!("URL: {}", repo.url);
        println!("---");
    }
    
    if let Some(first_repo) = repos.first() {
        println!("\nFetching README for {}...", first_repo.full_name);
        match searcher.fetch_github_readme(&first_repo.full_name) {
            Ok(readme) => {
                println!("README preview (first 500 chars):");
                let preview: String = readme.chars().take(500).collect();
                println!("{}", preview);
            }
            Err(e) => println!("Failed to fetch README: {}", e),
        }
    }
    
    Ok(())
}