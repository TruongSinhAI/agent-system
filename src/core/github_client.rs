use anyhow::Result;
use std::process::Command;

pub struct GitHubClient {
    repo_path: String,
}

impl GitHubClient {
    pub fn new(repo_path: &str) -> Self {
        Self {
            repo_path: repo_path.to_string(),
        }
    }

    pub fn commit_and_push(&self, message: &str, files: &[&str]) -> Result<()> {
        // git add
        let mut cmd = Command::new("git");
        cmd.arg("add").args(files).current_dir(&self.repo_path);
        cmd.output()?;

        // git commit
        let mut cmd = Command::new("git");
        cmd.arg("commit").arg("-m").arg(message).current_dir(&self.repo_path);
        cmd.output()?;

        // git push
        let mut cmd = Command::new("git");
        cmd.arg("push").arg("origin").arg("main").current_dir(&self.repo_path);
        cmd.output()?;

        Ok(())
    }

    pub fn create_branch(&self, branch_name: &str) -> Result<()> {
        let mut cmd = Command::new("git");
        cmd.arg("checkout").arg("-b").arg(branch_name).current_dir(&self.repo_path);
        cmd.output()?;

        Ok(())
    }

    pub fn checkout_main(&self) -> Result<()> {
        let mut cmd = Command::new("git");
        cmd.arg("checkout").arg("main").current_dir(&self.repo_path);
        cmd.output()?;

        Ok(())
    }
}
