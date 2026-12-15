use std::fs;

fn main() -> anyhow::Result<()> {
    let mut content = fs::read_to_string("src/cli/commands.rs")?;
    
    let old = "    println!(\"\\nTesting arxiv search...\");";
    
    let new = r#"    println!("\nTesting GitHub repo search...");
    let repos = searcher.search_github_repos("ai agent framework", 5)?;
    
    for repo in &repos {
        println!("Name: {}", repo.full_name);
        println!("Description: {}", repo.description);
        println!("Stars: {} | Forks: {} | Language: {:?}", repo.stars, repo.forks, repo.language);
        println!("Topics: {:?}", repo.topics);
        println!("URL: {}", repo.url);
        println!("---");
    }
    
    if let Some(first_repo) = repos.first() {
        println!("\nFetching README for {}...", first_repo.full_name);
        match searcher.fetch_github_readme(&first_repo.full_name) {
            Ok(readme) => {
                println!("README preview (first 500 chars):");
                println!("{}", &readme.chars().take(500).collect::<String>());
            }
            Err(e) => println!("Failed to fetch README: {}", e),
        }
    }
    
    println!("\nTesting arxiv search...");"#;
    
    content = content.replace(old, new);
    
    fs::write("src/cli/commands.rs", content)?;
    
    println!("Added GitHub test");
    Ok(())
}