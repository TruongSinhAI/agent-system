import json
from datetime import datetime
from pathlib import Path
from typing import Optional

class KnowledgeBuilder:
    def __init__(self, kb_path: str = "logs/knowledge_base"):
        self.kb_path = Path(kb_path)
        self.kb_path.mkdir(parents=True, exist_ok=True)
        self.index_file = self.kb_path / "index.json"
        self._load_index()

    def _load_index(self):
        if self.index_file.exists():
            with open(self.index_file, 'r') as f:
                self.index = json.load(f)
        else:
            self.index = {'entries': [], 'concepts': {}, 'cross_references': {}}

    def _save_index(self):
        with open(self.index_file, 'w') as f:
            json.dump(self.index, f, indent=2)

    def add_from_task(self, task: dict, outcome: dict):
        entry_id = f"task_{task.get('id', 'unknown')}_{datetime.now().strftime('%Y%m%d%H%M%S')}"

        entry = {
            'id': entry_id,
            'timestamp': datetime.now().isoformat(),
            'task_description': task.get('description', ''),
            'agent_type': outcome.get('agent_type', 'unknown'),
            'outcome': outcome.get('outcome', 'unknown'),
            'eval_score': outcome.get('eval_score'),
            'learnings': self._extract_learnings(task, outcome),
            'concepts': self._extract_concepts(task, outcome)
        }

        entry_file = self.kb_path / f"{entry_id}.json"
        with open(entry_file, 'w') as f:
            json.dump(entry, f, indent=2)

        self.index['entries'].append({
            'id': entry_id,
            'timestamp': entry['timestamp'],
            'file': str(entry_file)
        })

        for concept in entry['concepts']:
            if concept not in self.index['concepts']:
                self.index['concepts'][concept] = []
            self.index['concepts'][concept].append(entry_id)

        self._create_cross_references(entry)

        self._save_index()

        return entry_id

    def _extract_learnings(self, task: dict, outcome: dict) -> list[str]:
        learnings = []

        if outcome.get('outcome') == 'success':
            learnings.append(f"Successfully completed: {task.get('description', '')[:50]}")

        if outcome.get('has_tests'):
            learnings.append("Tests were included in solution")

        code_quality = outcome.get('code_quality', 'unknown')
        if code_quality == 'clean':
            learnings.append("Code quality was clean")
        elif code_quality == 'messy':
            learnings.append("Code quality issues detected - review needed")

        return learnings

    def _extract_concepts(self, task: dict, outcome: dict) -> list[str]:
        concepts = []

        description = task.get('description', '').lower()

        concept_keywords = {
            'coding': ['code', 'implement', 'function', 'class', 'bug', 'fix'],
            'testing': ['test', 'unittest', 'pytest', 'coverage'],
            'research': ['research', 'paper', 'literature', 'study'],
            'review': ['review', 'approve', 'check', 'audit'],
            'documentation': ['document', 'readme', 'guide', 'comment']
        }

        for concept, keywords in concept_keywords.items():
            if any(keyword in description for keyword in keywords):
                concepts.append(concept)

        agent_type = outcome.get('agent_type', '')
        if agent_type:
            concepts.append(f"agent:{agent_type}")

        return concepts

    def _create_cross_references(self, entry: dict):
        entry_id = entry['id']
        concepts = entry.get('concepts', [])

        for concept in concepts:
            related_entries = self.index['concepts'].get(concept, [])

            for related_id in related_entries:
                if related_id != entry_id:
                    if entry_id not in self.index['cross_references']:
                        self.index['cross_references'][entry_id] = []

                    if related_id not in self.index['cross_references'][entry_id]:
                        self.index['cross_references'][entry_id].append(related_id)

    def query(self, question: str) -> list[dict]:
        relevant_entries = []

        question_lower = question.lower()

        for entry_meta in self.index['entries']:
            entry_file = Path(entry_meta['file'])

            if entry_file.exists():
                with open(entry_file, 'r') as f:
                    entry = json.load(f)

                relevance_score = self._calculate_relevance(entry, question_lower)

                if relevance_score > 0.3:
                    relevant_entries.append({
                        'entry': entry,
                        'relevance': relevance_score
                    })

        relevant_entries.sort(key=lambda x: x['relevance'], reverse=True)

        return relevant_entries[:10]

    def _calculate_relevance(self, entry: dict, question: str) -> float:
        score = 0.0

        task_desc = entry.get('task_description', '').lower()
        learnings = ' '.join(entry.get('learnings', [])).lower()
        concepts = ' '.join(entry.get('concepts', [])).lower()

        question_words = set(question.split())

        if any(word in task_desc for word in question_words):
            score += 0.5

        if any(word in learnings for word in question_words):
            score += 0.3

        if any(word in concepts for word in question_words):
            score += 0.2

        return min(1.0, score)

    def get_stats(self) -> dict:
        return {
            'total_entries': len(self.index['entries']),
            'unique_concepts': len(self.index['concepts']),
            'cross_references': sum(len(refs) for refs in self.index['cross_references'].values()),
            'last_updated': self.index['entries'][-1]['timestamp'] if self.index['entries'] else None
        }
