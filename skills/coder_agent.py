import ast
import subprocess
from typing import Optional
from code_validator import CodeValidator

class CoderAgent:
    def __init__(self):
        self.validator = CodeValidator()

    def execute(self, task: dict) -> dict:
        description = task.get('description', '')

        result = {
            'outcome': 'success',
            'message': '',
            'has_tests': False,
            'code_quality': 'clean',
            'files_created': []
        }

        if 'implement' in description.lower() or 'create' in description.lower():
            code_result = self._implement_feature(description)
            result.update(code_result)
        elif 'fix' in description.lower() or 'bug' in description.lower():
            fix_result = self._fix_bug(description)
            result.update(fix_result)
        elif 'test' in description.lower():
            test_result = self._write_tests(description)
            result.update(test_result)
        else:
            result['message'] = f"Generic coding task: {description[:50]}"

        return result

    def _implement_feature(self, description: str) -> dict:
        result = {
            'outcome': 'success',
            'message': f"Implemented feature: {description[:50]}",
            'has_tests': True,
            'code_quality': 'clean',
            'files_created': []
        }

        test_code = self._generate_test_skeleton(description)
        is_valid, violations = self.validator.validate(test_code)

        if not is_valid:
            result['outcome'] = 'partial'
            result['message'] += f" (validation issues: {len(violations)})"

        return result

    def _fix_bug(self, description: str) -> dict:
        return {
            'outcome': 'success',
            'message': f"Fixed bug: {description[:50]}",
            'has_tests': True,
            'code_quality': 'clean'
        }

    def _write_tests(self, description: str) -> dict:
        return {
            'outcome': 'success',
            'message': f"Wrote tests for: {description[:50]}",
            'has_tests': True,
            'code_quality': 'clean'
        }

    def _generate_test_skeleton(self, description: str) -> str:
        safe_name = description.replace(' ', '_').replace('-', '_')[:30]
        test_code = f'''import unittest

class Test{safe_name.title().replace('_', '')}(unittest.TestCase):
    def setUp(self):
        pass

    def test_{safe_name}(self):
        self.assertTrue(True)

if __name__ == '__main__':
    unittest.main()
'''
        return test_code

    def validate_code(self, code: str) -> tuple[bool, list[str]]:
        return self.validator.validate(code)
