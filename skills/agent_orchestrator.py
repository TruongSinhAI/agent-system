import time
import threading
from datetime import datetime
from typing import Optional
from task_store import TaskStore
from logger import ActionLogger
from prioritizer import Prioritizer
from eval_scorer import EvalScorer

class AgentOrchestrator:
    def __init__(self, repo_path: str = "."):
        self.task_store = TaskStore()
        self.logger = ActionLogger()
        self.prioritizer = Prioritizer()
        self.eval_scorer = EvalScorer()
        self.repo_path = repo_path
        self.running = False
        self.agents = {}

    def register_agent(self, agent_type: str, agent_instance):
        self.agents[agent_type] = agent_instance
        print(f"Registered agent: {agent_type}")

    def start(self):
        self.running = True
        print("Agent Orchestrator started...")

        while self.running:
            try:
                self._process_next_task()
                time.sleep(1)
            except KeyboardInterrupt:
                print("Stopping orchestrator...")
                break
            except Exception as e:
                print(f"Orchestrator error: {e}")
                self.logger.log_action(
                    agent_type='orchestrator',
                    action='error_recovery',
                    outcome='fail',
                    error_traceback=str(e)
                )
                time.sleep(5)

    def stop(self):
        self.running = False
        print("Agent Orchestrator stopped.")

    def _process_next_task(self):
        pending_tasks = self.task_store.get_pending_tasks()

        if not pending_tasks:
            return

        task = pending_tasks[0]

        should_auto = self.prioritizer.should_auto_approve(task)
        if should_auto:
            self.task_store.approve_task(task['id'], approver='auto')
            print(f"Auto-approved task {task['id']}: {task['description'][:50]}...")

        approved_tasks = self.task_store.get_pending_tasks()

        for task in approved_tasks:
            if task['status'] == 'approved':
                self._execute_task(task)

    def _execute_task(self, task: dict):
        task_id = task['id']
        description = task['description']

        agent_type = self.prioritizer.categorize_task(task)

        start_time = time.time()

        try:
            if agent_type in self.agents:
                agent = self.agents[agent_type]
                result = agent.execute(task)
            else:
                result = self._default_execute(task)

            duration_ms = int((time.time() - start_time) * 1000)

            eval_score, feedback = self.eval_scorer.score_task_completion(task, result)

            self.logger.log_action(
                agent_type=agent_type,
                action=f"execute: {description[:100]}",
                task_id=task_id,
                outcome=result.get('outcome', 'success'),
                duration_ms=duration_ms,
                eval_score=eval_score,
                feedback=feedback
            )

            self.task_store.complete_task(task_id, eval_score=eval_score)

            print(f"Completed task {task_id} (score: {eval_score:.1f}/10)")

        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)

            self.logger.log_action(
                agent_type=agent_type,
                action=f"execute_failed: {description[:100]}",
                task_id=task_id,
                outcome='fail',
                duration_ms=duration_ms,
                error_traceback=str(e)
            )

            print(f"Task {task_id} failed: {e}")

    def _default_execute(self, task: dict) -> dict:
        return {
            'outcome': 'success',
            'message': f"Default execution for: {task['description'][:50]}",
            'has_tests': False,
            'code_quality': 'unknown'
        }

    def get_status(self) -> dict:
        pending = self.task_store.get_pending_tasks()
        return {
            'running': self.running,
            'pending_tasks': len(pending),
            'registered_agents': list(self.agents.keys()),
            'timestamp': datetime.now().isoformat()
        }


if __name__ == "__main__":
    orchestrator = AgentOrchestrator()

    def signal_handler(sig, frame):
        orchestrator.stop()

    import signal
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    orchestrator.start()
