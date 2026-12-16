"""Knowledge Coverage & Retrieval Impact dashboard widget + weekly report job.

This module implements a single dashboard widget composed of four panels and a
weekly scheduled job that emails the measured delta summary.

Panels
------
1. KB growth sparkline
   Entries actually added to the knowledge base per day, annotated with the
   deduplication rate (duplicate candidates rejected / candidates seen).

2. Retrieval hit rate
   Percentage of tasks in which at least one KB entry scored above the
   configured threshold *and* was actually injected into the model context.
   A secondary "injection drop-off" figure surfaces cases where retrieval
   cleared the threshold but nothing reached the prompt.

3. Measured delta
   Median token count and median step count for KB-assisted tasks versus
   non-assisted tasks, compared *within the same intent cluster* so the two
   arms are drawn from comparable work. Reported as a % improvement per
   cluster and as a task-count-weighted overall figure.

4. Coverage leaders and gaps
   Top 10 most-reused KB entries and top 10 zero-coverage intent clusters
   (clusters where no entry cleared the threshold during the window).

Weekly job
----------
``kb_impact_report`` renders the delta summary and emails it to the
configured recipients. Register it with any scheduler that accepts a
name/weekday/hour callable via :func:`register_kb_impact_jobs`.

The store layer is deliberately narrow (see :class:`KBImpactStore`) so the
widget can be pointed at the production warehouse (``SqlKBImpactStore``) or
at an in-memory fixture (``InMemoryKBImpactStore``) during tests.

KB Coverage widget
------------------
``KnowledgeCoverageWidget`` is a second, lighter widget that answers the
operational questions rather than the measurement ones: which task
signatures are running uncovered, how often traces are reusing a KB recipe,
and how much stale material is sitting in the KB. Its three panels are
rendered together as the ``## Knowledge`` section of the daily report by
:func:`knowledge_section`.
"""

from __future__ import annotations

import logging
import smtplib
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Iterable, Mapping, Protocol, Sequence

__all