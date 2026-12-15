from typing import Optional

class Prioritizer:
    def __init__(self):
        self.auto_approve_threshold = 0.7

    def should_auto_approve(self, task: dict) -> bool:
        source = task.get('source', 'user')
        priority = task.get('priority', 'normal')
        description = task.get('description', '')

        if source == 'user':
            return True

        if priority == 'low' and self._is_routine_task(description):
            return True

        confidence = self._assess_confidence(task)
        return confidence >= self.auto_approve_threshold

    def score_priority(self, task: dict) -> float:
        score = 0.5

        source = task.get('source', 'user')
        if source == 'user':
            score += 0.3
        elif source == 'scheduled':
            score += 0.1

        priority = task.get('priority', 'normal')
        if priority == 'high':
            score += 0.2
        elif priority == 'low':
            score -= 0.1

        description = task.get('description', '').lower()
        urgency_keywords = ['urgent', 'asap', 'critical', 'important', 'deadline']
        if any(keyword in description for keyword in urgency_keywords):
            score += 0.2

        risk_keywords = ['delete', 'remove', 'drop', 'external', 'production']
        if any(keyword in description for keyword in risk_keywords):
            score -= 0.3

        return max(0.0, min(1.0, score))

    def _is_routine_task(self, description: str) -> bool:
        routine_indicators = ['daily', 'weekly', 'monthly', 'routine', 'scheduled', 'check']
        return any(indicator in description.lower() for indicator in routine_indicators)

    def _assess_confidence(self, task: dict) -> float:
        description = task.get('description', '').lower()

        if len(description) < 20:
            return 0.3

        clear_keywords = ['create', 'implement', 'add', 'fix', 'update', 'test']
        vague_keywords = ['maybe', 'possibly', 'not sure', 'unclear', 'explore']

        clarity_score = 0.5
        if any(keyword in description for keyword in clear_keywords):
            clarity_score += 0.3
        if any(keyword in description for keyword in vague_keywords):
            clarity_score -= 0.3

        return max(0.0, min(1.0, clarity_score))

    def categorize_task(self, task: dict) -> str:
        description = task.get('description', '').lower()

        coding_keywords = ['code', 'implement', 'function', 'class', 'bug', 'fix', 'test']
        research_keywords = ['research', 'paper', 'literature', 'study', 'analyze']
        review_keywords = ['review', 'approve', 'check', 'audit', 'verify']

        if any(keyword in description for keyword in coding_keywords):
            return 'coder'
        elif any(keyword in description for keyword in research_keywords):
            return 'researcher'
        elif any(keyword in description for keyword in review_keywords):
            return 'reviewer'
        else:
            return 'general'
