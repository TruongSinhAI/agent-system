```dart
// reliability_widget.dart
//
// ReliabilityWidget — a single dashboard surface that answers three questions
// about the task pipeline without letting any one number flatter the picture:
//
//   1. TASK VOLUME      — 14-day sparkline + 7-day moving average, so a shift
//                         in volume is visible instead of being hidden behind
//                         a single "today: 294" headline.
//   2. SUCCESS RATE     — reported as a Wilson 95% LOWER CONFIDENCE BOUND
//                         rather than a raw percentage, with the sample size
//                         n printed next to it. A 3/3 day is not "100%".
//   3. LEARNING COVERAGE — what fraction of today's tasks had a task_signature
//                         that matched an existing knowledge entry, plus how
//                         many new entries were added. The panel turns red when
//                         volume is high while coverage sits at 0% for 7+ days
//                         (i.e. we are busy and learning nothing).

import 'dart:math' as math;

import 'package:flutter/material.dart';

// ---------------------------------------------------------------------------
// Tunables
// ---------------------------------------------------------------------------

/// How many days of history the volume sparkline shows.
const int kSparklineDays = 14;

/// Window used for the volume moving average.
const int kMovingAverageWindow = 7;

/// A day counts as "high volume" at or above this many tasks.
const int kHighVolumeThreshold = 200;

/// Consecutive zero-coverage days that, combined with high volume, raise the
/// reliability flag.
const int kCoverageStreakDays = 7;

/// Confidence used for the Wilson interval (0.95 => z = 1.9599639845...).
const double kConfidence = 0.95;

// ---------------------------------------------------------------------------
// Statistics helpers
// ---------------------------------------------------------------------------

double _zScoreForConfidence(double confidence) {
  // Two-sided interval. 0.95 -> 1.959963984540054 is the value we need; the
  // table below keeps the widget dependency-free instead of pulling in a stats
