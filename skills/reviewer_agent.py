from typing import Optional

class ReviewerAgent:
    def __init__(self):
        self.approval_threshold = 7.0

    def execute(self, task: dict) -> dict:
        description = task.get('description', '')

        result = {
            'outcome': 'success',
            'message': '',
            'has_tests': False,
            'code_quality': 'unknown'
        }

        if 'review' in description.lower() or 'approve' in description.lower():
            review_result = self._review_task(description)
            result.update(review_result)
        elif 'check' in description.lower() or 'audit' in description.lower():
            check_result = self._perform_check(description)
            result.update(check_result)
        else:
            result['message'] = f"Generic review task: {description[:50]}"

        return result

    def _review_task(self, description: str) -> dict:
        risk_level = self._assess_risk(description)
        confidence = self._assess_confidence(description)

        should_auto_approve = risk_level == 'low' and confidence >= 0.8

        return {
            'outcome': 'success',
            'message': f"Reviewed: {description[:50]} (risk: {risk_level}, auto-approve: {should_auto_approve})",
            'has_tests': False,
            'code_quality': 'unknown',
            'review_output': {
                'risk_level': risk_level,
                'confidence': confidence,
                'auto_approved': should_auto_approve
            }
        }

    def _perform_check(self, description: str) -> dict:
        return {
            'outcome': 'success',
            'message': f"Performed check: {description[:50]}",
            'has_tests': False,
            'code_quality': 'unknown'
        }

    def _assess_risk(self, description: str) -> str:
        high_risk_keywords = ['delete', 'remove', 'drop', 'production', 'external', 'deploy']
        medium_risk_keywords = ['update', 'modify', 'change', 'refactor']

        desc_lower = description.lower()

        if any(keyword in desc_lower for keyword in high_risk_keywords):
            return 'high'
        elif any(keyword in desc_lower for keyword in medium_risk_keywords):
            return 'medium'
        else:
            return 'low'

    def _assess_confidence(self, description: str) -> float:
        clear_keywords = ['create', 'implement', 'add', 'fix', 'test']
        vague_keywords = ['maybe', 'possibly', 'not sure', 'unclear']

        desc_lower = description.lower()

        confidence = 0.5
        if any(keyword in desc_lower for keyword in clear_keywords):
            confidence += 0.3
        if any(keyword in desc_lower for keyword in vague_keywords):
            confidence -= 0.3

        return max(0.0, min(1.0, confidence))
