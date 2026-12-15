"""
kb.py — Knowledge Base CLI and Task Planner Integration

Provides a `kb` command group for managing a local knowledge base with hybrid
BM25 + embedding retrieval, plus wiring into the task planner.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta
from typing import Optional

# ---------------------------------------------------------------------------
# Knowledge Base Store
# ---------------------------------------------------------------------------

class KnowledgeBase:
    def __init__(self, store_path: str = "kb_store.json"):
        self.store_path = store_path
        self.entries = {}
        self._load()

    def _load(self):
        try:
            with open(self.store_path, 'r') as f:
                data = json.load(f)
                self.entries = {e['id']: e for e in data}
        except FileNotFoundError:
            self.entries = {}

    def _save(self):
        with open(self.store_path, 'w') as f:
            json.dump(list(self.entries.values()), f, indent=2)

    def add(self, trigger: str, action: str, confidence: float = 0.7) -> str:
        entry_id = f"kb_{len(self.entries) + 1:04d}"
        now = datetime.now().isoformat()
        self.entries[entry_id] = {
            'id': entry_id,
            'trigger': trigger,
            'action': action,
            'confidence': confidence,
            'created_at': now,
            'updated_at': now,
            'retrieval_count': 0,
            'last_retrieved_at': None,
            'retired': False
        }
        self._save()
        return entry_id

    def promote(self, entry_id: str, confidence: float) -> bool:
        if entry_id in self.entries:
            self.entries[entry_id]['confidence'] = confidence
            self.entries[entry_id]['updated_at'] = datetime.now().isoformat()
            self._save()
            return True
        return False

    def retire(self, entry_id: str) -> bool:
        if entry_id in self.entries:
            self.entries[entry_id]['retired'] = True
            self.entries[entry_id]['updated_at'] = datetime.now().iso