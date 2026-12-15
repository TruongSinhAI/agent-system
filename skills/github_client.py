import subprocess
from pathlib import Path
from typing import Optional

class GitHubClient:
    def __init__(self, repo_path: str = "."):
        self.repo_path = Path(repo_path)

    def commit_and_push(self, message: str, files: list[str], branch: str = "main") -> bool:
        try:
            subprocess.run(["git", "add"] + files, cwd=self.repo_path, check=True)
            subprocess.run(["git", "commit", "-m", message], cwd=self.repo_path, check=True)
            subprocess.run(["git", "push", "origin", branch], cwd=self.repo_path, check=True)
            return True
        except subprocess.CalledProcessError as e:
            print(f"Git error: {e}")
            return False

    def create_branch(self, branch_name: str) -> bool:
        try:
            subprocess.run(["git", "checkout", "-b", branch_name], cwd=self.repo_path, check=True)
            return True
        except subprocess.CalledProcessError as e:
            print(f"Git error: {e}")
            return False

    def checkout_main(self) -> bool:
        try:
            subprocess.run(["git", "checkout", "main"], cwd=self.repo_path, check=True)
            return True
        except subprocess.CalledProcessError as e:
            print(f"Git error: {e}")
            return False

    def create_pr(self, title: str, body: str, base: str = "main") -> Optional[str]:
        try:
            result = subprocess.run(
                ["gh", "pr", "create", "--title", title, "--body", body, "--base", base],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as e:
            print(f"GitHub CLI error: {e}")
            return None

    def get_current_branch(self) -> str:
        try:
            result = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError:
            return "unknown"

    def has_changes(self) -> bool:
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True
            )
            return len(result.stdout.strip()) > 0
        except subprocess.CalledProcessError:
            return False
