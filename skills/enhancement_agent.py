import json
from datetime import datetime
from typing import Optional
from logger import ActionLogger
from task_store import TaskStore
from auto_committer import AutoCommitter

class EnhancementAgent:
    def __init__(self, repo_path: str = "."):
        self.logger = ActionLogger()
        self.task_store = TaskStore()
        self.committer = AutoCommitter(repo_path)

    def run_daily_enhancement(self, date: str = None):
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        print(f"Running daily enhancement for {date}...")

        logs = self.logger.get_daily_logs(date)
        failed_tasks = self.logger.get_failed_tasks(days=7)
        agent_stats = self.logger.get_agent_stats()

        analysis = self._analyze_performance(logs, failed_tasks, agent_stats)

        improvements = self._generate_improvements(analysis)

        for improvement in improvements:
            self._apply_improvement(improvement)

        summary = self._generate_summary(analysis, improvements)
        print(f"Enhancement summary:\n{summary}")

        return summary

    def _analyze_performance(self, logs: list[dict], failed_tasks: list[dict], agent_stats: dict) -> dict:
        total_tasks = len(logs)
        successful = sum(1 for log in logs if log.get('outcome') == 'success')
        success_rate = (successful / total_tasks * 100) if total_tasks > 0 else 0

        low_score_tasks = [log for log in logs if log.get('eval_score') and log['eval_score'] < 5.0]

        common_errors = {}
        for task in failed_tasks:
            error_type = task.get('error_traceback', 'unknown')[:100]
            common_errors[error_type] = common_errors.get(error_type, 0) + 1

        slow_agents = {
            agent: stats for agent, stats in agent_stats.items()
            if stats.get('avg_duration_ms', 0) > 60000
        }

        return {
            'total_tasks': total_tasks,
            'success_rate': success_rate,
            'low_score_count': len(low_score_tasks),
            'common_errors': common_errors,
            'slow_agents': slow_agents,
            'agent_stats': agent_stats
        }

    def _generate_improvements(self, analysis: dict) -> list[dict]:
        improvements = []

        if analysis['success_rate'] < 70:
            improvements.append({
                'type': 'prompt_tweak',
                'agent_type': 'coder_agent',
                'reason': f"Low success rate ({analysis['success_rate']}%)",
                'new_text': "You are a coding agent. Always validate code before committing. Write tests first."
            })

        if analysis['low_score_count'] > 5:
            improvements.append({
                'type': 'rule_update',
                'rule': 'require_tests',
                'value': True,
                'reason': f"{analysis['low_score_count']} tasks scored below 5.0"
            })

        for error_type, count in analysis['common_errors'].items():
            if count >= 3:
                improvements.append({
                    'type': 'bug_fix',
                    'issue_id': f"err_{hash(error_type) % 10000}",
                    'description': f"Fix recurring error: {error_type[:50]}",
                    'target_file': 'skills/coder_agent.py',
                    'new_content': '# TODO: Add error handling for this pattern'
                })

        for agent, stats in analysis['slow_agents'].items():
            improvements.append({
                'type': 'prompt_tweak',
                'agent_type': agent,
                'reason': f"Agent {agent} is slow (avg {stats['avg_duration_ms']}ms)",
                'new_text': f"You are a {agent}. Be efficient. Avoid unnecessary steps."
            })

        return improvements

    def _apply_improvement(self, improvement: dict):
        enhancement_type = improvement.get('type')

        if enhancement_type in ['prompt_tweak', 'rule_update']:
            success = self.committer.commit_enhancement(enhancement_type, improvement)
        elif enhancement_type == 'bug_fix':
            success = self.committer.commit_enhancement(enhancement_type, improvement)
        elif enhancement_type == 'new_skill':
            success = self.committer.commit_enhancement(enhancement_type, improvement)
        else:
            print(f"Unknown improvement type: {enhancement_type}")
            return

        if success:
            self.committer.log_enhancement(enhancement_type, improvement)
            print(f"Applied improvement: {improvement.get('reason', 'unknown')}")
        else:
            print(f"Failed to apply improvement: {improvement}")

    def _generate_summary(self, analysis: dict, improvements: list[dict]) -> str:
        summary = f"""
Daily Enhancement Report - {datetime.now().strftime('%Y-%m-%d')}

Performance Analysis:
- Total tasks: {analysis['total_tasks']}
- Success rate: {analysis['success_rate']:.1f}%
- Low-score tasks: {analysis['low_score_count']}
- Common errors: {len(analysis['common_errors'])} unique types
- Slow agents: {list(analysis['slow_agents'].keys())}

Improvements Applied: {len(improvements)}
"""

        for i, imp in enumerate(improvements, 1):
            summary += f"\n{i}. [{imp['type']}] {imp.get('reason', 'N/A')}"

        return summary


if __name__ == "__main__":
    import sys
    date = sys.argv[1] if len(sys.argv) > 1 else None
    agent = EnhancementAgent()
    agent.run_daily_enhancement(date)
