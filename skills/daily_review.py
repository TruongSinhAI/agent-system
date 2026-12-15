from datetime import datetime
from task_store import TaskStore
from logger import ActionLogger
from eval_scorer import EvalScorer

class DailyReviewGenerator:
    def __init__(self):
        self.task_store = TaskStore()
        self.logger = ActionLogger()
        self.eval_scorer = EvalScorer()

    def generate_daily_summary(self, date: str = None) -> str:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        tasks = self.task_store.get_daily_logs(date)
        logs = self.logger.get_daily_logs(date)

        eval_summary = self.eval_scorer.batch_evaluate(logs)
        patterns = self.eval_scorer.identify_patterns(eval_summary)

        pending_reviews = self.task_store.get_tasks_needing_review()

        summary = f"""
📊 Daily Agent Report - {date}

Tasks Today: {len(tasks)}
- Pending: {sum(1 for t in tasks if t['status'] == 'pending')}
- Approved: {sum(1 for t in tasks if t['status'] == 'approved')}
- Completed: {sum(1 for t in tasks if t['status'] == 'completed')}
- Rejected: {sum(1 for t in tasks if t['status'] == 'rejected')}

Performance:
- Success Rate: {eval_summary['success_rate']:.1f}%
- Average Score: {eval_summary['avg_score']:.2f}/10
- Low Scores: {len(eval_summary['low_scores'])}
- High Scores: {len(eval_summary['high_scores'])}

Pending Reviews ({len(pending_reviews)}):
"""

        for i, task in enumerate(pending_reviews[:10], 1):
            summary += f"\n{i}. [{task['priority']}] {task['description'][:80]}..."

        if patterns:
            summary += "\n\n⚠️ Patterns Detected:\n"
            for pattern in patterns:
                summary += f"\n- {pattern}"

        summary += "\n\nReply with 'approve <id>', 'reject <id> <reason>', or 'details <id>' to manage tasks."

        return summary

    def format_task_for_review(self, task: dict) -> str:
        return f"""
Task #{task['id']}
Priority: {task['priority']}
Source: {task['source']}
Created: {task['created_at']}
Description: {task['description']}
Status: {task['status']}
"""

    def handle_approval_command(self, command: str) -> str:
        parts = command.strip().split()

        if len(parts) < 2:
            return "Usage: approve <task_id>"

        action = parts[0].lower()
        task_id = int(parts[1])

        if action == 'approve':
            self.task_store.approve_task(task_id, approver='human')
            return f"✅ Task {task_id} approved"
        elif action == 'reject':
            reason = ' '.join(parts[2:]) if len(parts) > 2 else ''
            self.task_store.reject_task(task_id, reason=reason)
            return f"❌ Task {task_id} rejected" + (f" (Reason: {reason})" if reason else '')
        elif action == 'details':
            tasks = self.task_store.get_pending_tasks()
            task = next((t for t in tasks if t['id'] == task_id), None)
            if task:
                return self.format_task_for_review(task)
            else:
                return f"Task {task_id} not found"
        else:
            return "Unknown command. Use: approve, reject, or details"


if __name__ == "__main__":
    generator = DailyReviewGenerator()
    summary = generator.generate_daily_summary()
    print(summary)
