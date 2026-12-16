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

// ---------------------------------------------------------------------------
// Dashboard panels
// ---------------------------------------------------------------------------
//
// Three panels, one per question above:
//
//   successRate      — 7-day success-rate sparkline with a 99% threshold line
//   volumeHistogram  — task volume bucketed by hour, to reveal load peaks
//   knowledgeGrowth  — knowledge entries added per day, with hit-rate overlay
//
// Each panel is rendered either as SVG (web UI) or as plain-text bars
// (terminal), selected with the --text flag.

/// The three dashboard surfaces.
enum DashboardPanel { successRate, volumeHistogram, knowledgeGrowth }

/// Success-rate line that the sparkline is judged against.
const double kSuccessThresholdPercent = 99.0;

/// Hourly buckets for the volume histogram (00..23).
const int kHistogramBuckets = 24;

/// Canvas size shared by both renderers so text and SVG stay comparable.
const double kPanelWidth = 640.0;
const double kPanelHeight = 200.0;

/// One day of pipeline history.
class DailyRecord {
  const DailyRecord({
    required this.label,
    required this.tasks,
    required this.successes,
    required this.hits,
    required this.newEntries,
  });

  final String label;
  final int tasks;
  final int successes;
  final int hits;
  final int newEntries;

  /// Raw success rate in percent; 0 when there is no sample.
  double get successRate => tasks == 0 ? 0.0 : successes * 100.0 / tasks;

  /// Knowledge hit rate in percent; 0 when there is no sample.
  double get hitRate => tasks == 0 ? 0.0 : hits * 100.0 / tasks;
}

/// Hourly task counts, index 0..23.
class HourlyVolume {
  const HourlyVolume(this.counts);

  final List<int> counts;

  int get peak => counts.isEmpty ? 0 : counts.reduce(math.max);
  int get total => counts.fold(0, (int a, int b) => a + b);
}

/// Everything the three panels need.
class DashboardData {
  const DashboardData({
    required this.days,
    required this.hourly,
  });

  final List<DailyRecord> days;
  final HourlyVolume hourly;

  List<DailyRecord> get successWindow =>
      days.length <= kMovingAverageWindow ? days : days.sublist(days.length - kMovingAverageWindow);

  List<DailyRecord> get growthWindow =>
      days.length <= kSparklineDays ? days : days.sublist(days.length - kSparklineDays);
}

/// Renders one panel into a string.
abstract class PanelRenderer {
  String render(DashboardData data, DashboardPanel panel);

  String render(DashboardData data, DashboardPanel panel) {
    switch (panel) {
      case DashboardPanel.successRate:
        return successRatePanel(data);
      case DashboardPanel.volumeHistogram:
        return volumeHistogramPanel(data);
      case DashboardPanel.knowledgeGrowth:
        return knowledgeGrowthPanel(data);
    }
  }

  String successRatePanel(DashboardData data);
  String volumeHistogramPanel(DashboardData data);
  String knowledgeGrowthPanel(DashboardData data);
}

/// SVG renderer used by the web UI.
class SvgPanelRenderer extends PanelRenderer {
  @override
  String successRatePanel(DashboardData data) {
    final points = data.successWindow;
    final buffer = StringBuffer()
      ..writeln('<svg xmlns="http://www.w3.org/2000/svg" width="$kPanelWidth" '
          'height="$kPanelHeight" viewBox="0 0 $kPanelWidth $kPanelHeight">')
      ..writeln('<rect width="$kPanelWidth" height="$kPanelHeight" fill="#101418"/>');

    if (points.isEmpty) {
      return buffer..writeln('</svg>').toString();
    }

    const double pad = 24.0;
    final double w = kPanelWidth - pad *