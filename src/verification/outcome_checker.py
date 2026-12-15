"""Outcome verification layer.

Rationale
---------
A task that returns without raising an exception is *not* evidence that the
task produced a correct artifact.  This module separates "the call finished"
from "the outcome is correct" by running a pluggable set of verifiers against
the task result and classifying the outcome into one of three levels:

``verified_success``
    Every applicable check passed.  The artifact itself was inspected.
``unverified_success``
    The call returned without exception, but no check (or no *critical* check)
    could be applied, so correctness is unknown.  Never silently promoted to
    ``verified_success``.
``failure``
    The call raised, or at least one critical check failed.

Built-in checkers
-----------------
1. ``artifact_exists``     -- output files / directories / records were really
                              written (pluggable artifact probes for files,
                              directories and record stores).
2. ``schema_validates``    -- output payload validates against a per-task-type
                              JSON schema.
3. ``assertion_replay``    -- re-runs the 1-3 cheap, deterministic checks that
                              were recorded from earlier verified successes of
                              the same task type.

The resulting level is persisted on every task record and aggregated into
metrics that can be exported as a plain dict.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

__all__ = [
    "VerificationLevel",
    "CheckOutcome",
    "VerificationResult",
    "TaskContext",
    "Verifier",
    "VerifierRegistry",
    "register_verifier",
    "ArtifactProbe",
    "FileArtifactProbe",
    "DirectoryArtifactProbe",
    "RecordStoreProbe",
    "artifact_exists",
    "validate_against_schema",
    "SchemaRegistry",
    "schema_validates",
    "Assertion",
    "AssertionStore",
