from typing import Optional

class EvalScorer:
    def __init__(self):
        self.quality_threshold = 5.0

    def score_task_completion(self, task: dict, result: dict) -> tuple[float, str]:
        score = 5.0
        feedback_parts = []

        outcome = result.get('outcome', 'success')
        if outcome == 'success':
            score += 2.0
            feedback_parts.append("Task completed successfully")
        elif outcome == 'partial':
            feedback_parts.append("Task partially completed")
        else:
            score -= 3.0
            feedback_parts.append("Task failed")

        eval_score = result.get('eval_score')
        if eval_score is not None:
            score = (score + eval_score) / 2

        duration_ms = result.get('duration_ms', 0)
        if duration_ms > 120000:
            score -= 1.0
            feedback_parts.append(f"Slow execution ({duration_ms}ms)")
        elif duration_ms < 30000 and duration_ms > 0:
            score += 0.5
            feedback_parts.append("Efficient execution")

        has_tests = result.get('has_tests', False)
        if has_tests:
            score += 1.0
            feedback_parts.append("Tests included")
        else:
            score -= 0.5
            feedback_parts.append("No tests")

        code_quality = result.get('code_quality', 'unknown')
        if code_quality == 'clean':
            score += 1.0
            feedback_parts.append("Clean code")
        elif code_quality == 'messy':
            score -= 1.5
            feedback_parts.append("Messy code detected")

        final_score = max(0.0, min(10.0, score))
        feedback = "; ".join(feedback_parts)

        return final_score, feedback

    def batch_evaluate(self, daily_logs: list[dict]) -> dict:
        if not daily_logs:
            return {
                'total': 0,
                'success_rate': 0,
                'avg_score': 0,
                'low_scores': [],
                'high_scores': []
            }

        scores = []
        low_scores = []
        high_scores = []

        for log in daily_logs:
            task = {'description': log.get('action', '')}
            result = {
                'outcome': log.get('outcome', 'success'),
                'duration_ms': log.get('duration_ms', 0),
                'eval_score': log.get('eval_score')
            }

            score, feedback = self.score_task_completion(task, result)
            scores.append(score)

            if score < self.quality_threshold:
                low_scores.append({'log': log, 'score': score, 'feedback': feedback})
            elif score >= 8.0:
                high_scores.append({'log': log, 'score': score, 'feedback': feedback})

        avg_score = sum(scores) / len(scores) if scores else 0
        success_count = sum(1 for log in daily_logs if log.get('outcome') == 'success')
        success_rate = (success_count / len(daily_logs)) * 100

        return {
            'total': len(daily_logs),
            'success_rate': success_rate,
            'avg_score': avg_score,
            'low_scores': low_scores,
            'high_scores': high_scores
        }

    def identify_patterns(self, eval_summary: dict) -> list[str]:
        patterns = []

        if eval_summary['success_rate'] < 70:
            patterns.append("Low success rate - consider improving agent prompts")

        if len(eval_summary['low_scores']) > eval_summary['total'] * 0.3:
            patterns.append("Many low-scoring tasks - review coding rules strictness")

        if eval_summary['avg_score'] < 6.0:
            patterns.append("Average score below target - overall quality needs improvement")

        return patterns
