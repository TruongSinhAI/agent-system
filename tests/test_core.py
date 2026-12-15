import unittest
import sys
sys.path.insert(0, '../skills')

from task_store import TaskStore
from logger import ActionLogger
from code_validator import CodeValidator
from prioritizer import Prioritizer
from eval_scorer import EvalScorer

class TestTaskStore(unittest.TestCase):
    def setUp(self):
        self.store = TaskStore(db_path=':memory:')

    def test_add_task(self):
        task_id = self.store.add_task('Test task', source='user', priority='high')
        self.assertIsInstance(task_id, int)
        self.assertGreater(task_id, 0)

    def test_get_pending_tasks(self):
        self.store.add_task('Task 1')
        self.store.add_task('Task 2')
        tasks = self.store.get_pending_tasks()
        self.assertEqual(len(tasks), 2)

    def test_approve_task(self):
        task_id = self.store.add_task('Test task')
        result = self.store.approve_task(task_id, approver='auto')
        self.assertTrue(result)

class TestActionLogger(unittest.TestCase):
    def setUp(self):
        self.logger = ActionLogger(db_path=':memory:')

    def test_log_action(self):
        action_id = self.logger.log_action(
            agent_type='coder',
            action='implement feature',
            outcome='success',
            duration_ms=5000
        )
        self.assertIsInstance(action_id, int)

    def test_get_daily_logs(self):
        self.logger.log_action('coder', 'test1')
        self.logger.log_action('researcher', 'test2')
        logs = self.logger.get_daily_logs()
        self.assertEqual(len(logs), 2)

class TestCodeValidator(unittest.TestCase):
    def setUp(self):
        self.validator = CodeValidator()

    def test_valid_code_no_comments(self):
        code = '''def hello():
    print("world")
'''
        is_valid, violations = self.validator.validate(code)
        self.assertTrue(is_valid)
        self.assertEqual(len(violations), 0)

    def test_detects_inline_comment(self):
        code = '''def hello():  # this is a comment
    print("world")
'''
        is_valid, violations = self.validator.validate(code)
        self.assertFalse(is_valid)
        self.assertTrue(any('comment' in v.lower() for v in violations))

    def test_detects_docstring(self):
        code = '''def hello():
    """This is a docstring"""
    print("world")
'''
        is_valid, violations = self.validator.validate(code)
        self.assertFalse(is_valid)

class TestPrioritizer(unittest.TestCase):
    def setUp(self):
        self.prioritizer = Prioritizer()

    def test_auto_approve_user_task(self):
        task = {'source': 'user', 'priority': 'normal', 'description': 'test'}
        should_approve = self.prioritizer.should_auto_approve(task)
        self.assertTrue(should_approve)

    def test_score_priority(self):
        task = {'source': 'user', 'priority': 'high', 'description': 'urgent fix'}
        score = self.prioritizer.score_priority(task)
        self.assertGreater(score, 0.5)

class TestEvalScorer(unittest.TestCase):
    def setUp(self):
        self.scorer = EvalScorer()

    def test_score_successful_task(self):
        task = {'description': 'test'}
        result = {'outcome': 'success', 'duration_ms': 30000, 'has_tests': True}
        score, feedback = self.scorer.score_task_completion(task, result)
        self.assertGreater(score, 5.0)

    def test_batch_evaluate(self):
        logs = [
            {'outcome': 'success', 'duration_ms': 30000},
            {'outcome': 'fail', 'duration_ms': 60000}
        ]
        summary = self.scorer.batch_evaluate(logs)
        self.assertEqual(summary['total'], 2)

if __name__ == '__main__':
    unittest.main()
