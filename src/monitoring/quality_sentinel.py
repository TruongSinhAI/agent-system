#!/usr/bin/env python3
"""
quality-sentinel — scheduled rolling-window quality sentinel.

Runs hourly (cron) and evaluates a set of rolling-window thresholds over the
recent task/trace stream. On any breach it:

  1. opens an incident record in incidents/open.jsonl containing the breached
     metric, the threshold that was crossed, the offending task signatures and
     the top 5 slowest / degraded traces from the window;
  2. posts a summary to the alert channel via a Slack incoming webhook;
  3. suppresses repeat alerts for the same metric for 6 hours.

Usage
-----
    quality-sentinel --window 24h --slack-webhook "$URL"

Cron (hourly, top of hour)
--------------------------
    0 * * * * URL=https://hooks.slack.com/services/XXX/YYY/ZZZ \
        /opt/sentinel/bin/quality-sentinel --window 24h --slack-webhook "$URL" \
        --state-file /var/lib/sentinel/quality-sentinel.state.json \
        >> /var/log/sentinel/quality-sentinel.log 2>&1

    # print the crontab line for the current environment:
    quality-sentinel --emit-cron --slack-webhook "$URL"

Thresholds
----------
    success_rate        strict SUCCESS share              <  0.98
    degraded_share      SUCCESS_DEGRADED share            >  0.10
    p95_latency_ratio   window p95 / trailing 7d p95      >  1.5
    kb_growth_stall     new KB entries in window          == 0  (and >= 50 tasks)

Exit codes: 0 = all metrics healthy, 1 = one or more breaches, 2 = fatal error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_WINDOW = "24h"
