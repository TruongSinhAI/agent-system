import json
import yaml
from pathlib import Path
from typing import Optional
from github_client import GitHubClient

class AutoCommitter:
    def __init__(self, repo_path: str = "."):
        self.gh = GitHubClient(repo_path)
        self.repo_path = Path(repo_path)

    def commit_enhancement(self, enhancement_type: str, changes: dict) -> bool:
        if enhancement_type == "prompt_tweak":
            return self._commit_prompt_tweak(changes)
        elif enhancement_type == "rule_update":
            return self._commit_rule_update(changes)
        elif enhancement_type == "bug_fix":
            return self._commit_bug_fix(changes)
        elif enhancement_type == "new_skill":
            return self._commit_new_skill(changes)
        else:
            print(f"Unknown enhancement type: {enhancement_type}")
            return False

    def _commit_prompt_tweak(self, changes: dict) -> bool:
        prompt_file = self.repo_path / "config" / "system_prompts.yaml"

        with open(prompt_file, 'r') as f:
            prompts = yaml.safe_load(f) or {}

        agent_type = changes.get('agent_type', 'coder_agent')
        new_text = changes.get('new_text', '')

        prompts[agent_type] = new_text

        with open(prompt_file, 'w') as f:
            yaml.dump(prompts, f, default_flow_style=False, allow_unicode=True)

        message = f"enhancement: update {agent_type} prompt - {changes.get('reason', 'improvement')}"
        return self.gh.commit_and_push(message, ["config/system_prompts.yaml"])

    def _commit_rule_update(self, changes: dict) -> bool:
        rules_file = self.repo_path / "config" / "coding_rules.yaml"

        with open(rules_file, 'r') as f:
            rules = yaml.safe_load(f) or {}

        rule_name = changes.get('rule', '')
        new_value = changes.get('value')

        if 'enforcement' not in rules:
            rules['enforcement'] = {}

        rules['enforcement'][rule_name] = new_value

        with open(rules_file, 'w') as f:
            yaml.dump(rules, f, default_flow_style=False, allow_unicode=True)

        message = f"enhancement: update coding rule '{rule_name}' - {changes.get('reason', 'adjustment')}"
        return self.gh.commit_and_push(message, ["config/coding_rules.yaml"])

    def _commit_bug_fix(self, changes: dict) -> bool:
        issue_id = changes.get('issue_id', 'unknown')
        branch_name = f"fix/{issue_id}"

        self.gh.create_branch(branch_name)

        target_file = changes.get('target_file', '')
        new_content = changes.get('new_content', '')

        full_path = self.repo_path / target_file
        full_path.parent.mkdir(parents=True, exist_ok=True)

        with open(full_path, 'w') as f:
            f.write(new_content)

        message = f"fix: {changes.get('description', 'bug fix')}"
        success = self.gh.commit_and_push(message, [target_file], branch=branch_name)

        if success:
            pr_title = f"Fix: {changes.get('description', 'bug fix')}"
            pr_body = f"Automated bug fix from daily enhancement review.\n\nIssue: {issue_id}\n\nChanges:\n{new_content[:500]}..."

            pr_url = self.gh.create_pr(pr_title, pr_body)
            if pr_url:
                print(f"Created PR: {pr_url}")

        self.gh.checkout_main()
        return success

    def _commit_new_skill(self, changes: dict) -> bool:
        skill_name = changes.get('skill_name', 'new_skill')
        skill_code = changes.get('code', '')

        skill_path = self.repo_path / "skills" / f"{skill_name}.py"
        skill_path.parent.mkdir(parents=True, exist_ok=True)

        with open(skill_path, 'w') as f:
            f.write(skill_code)

        message = f"feat: add {skill_name} skill"
        return self.gh.commit_and_push(message, [f"skills/{skill_name}.py"])

    def log_enhancement(self, enhancement_type: str, details: dict):
        log_file = self.repo_path / "logs" / "enhancements" / "enhancement_log.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)

        entry = {
            "timestamp": __import__('datetime').datetime.now().isoformat(),
            "type": enhancement_type,
            "details": details
        }

        with open(log_file, 'a') as f:
            f.write(json.dumps(entry) + '\n')
