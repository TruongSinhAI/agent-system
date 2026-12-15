<!-- ══ KNOWLEDGE COVERAGE WIDGET ══ begin: knowledge-coverage ══ -->
<section class="kc-widget" id="kc-widget" aria-labelledby="kc-title">
  <style>
    .kc-widget{font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1f2933;background:#fff;border:1px solid #e4e7eb;border-radius:8px;padding:16px 18px;margin:18px 0}
    .kc-widget *{box-sizing:border-box}
    .kc-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:2px}
    .kc-title{font-size:15px;font-weight:650;letter-spacing:.01em;margin:0}
    .kc-sub{font-size:12px;color:#6b7280;margin:0 0 14px}
    .kc-cols{display:flex;gap:22px;align-items:flex-start;flex-wrap:wrap}
    .kc-chart{flex:1 1 460px;min-width:340px}
    .kc-side{flex:0 0 268px;min-width:250px;border-left:1px solid #eef0f2;padding-left:18px}
    .kc-row{display:flex;align-items:center;gap:8px;margin:0 0 5px}
    .kc-label{flex:0 0 132px;font-size:12px;color:#374151;text-align:right;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .kc-track{flex:1 1 auto;display:flex;height:15px;background:transparent;border-radius:2px;overflow:hidden}
    .kc-seg{height:100%}
    .kc-seg--cov{background:#2f9e5f}
    .kc-seg--unc{background:#c7ccd1}
    .kc-num{flex:0 0 68px;font-size:11px;color:#6b7280;font-variant-numeric:tabular-nums}
    .kc-legend{display:flex;gap:14px;margin:10px 0 0 140px;font-size:11px;color:#6b7280}
    .kc-legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}
    .kc-side h3{font-size:12px;font-weight:650;text-transform:uppercase;letter-spacing:.05em;color:#6b7280;margin:0 0 8px}
    .kc-gap{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 0;border-bottom:1px dashed #eef0f2}
    .kc-gap:last-child{border-bottom:0}
    .kc-gap-name{font-size:12px;color:#1f2933;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .kc-gap-vol{font-size:11px;color:#9aa1a9;font-variant-numeric:tabular-nums}
    .kc-btn{appearance:none;border:1px solid #2f9e5f;background:#fff;color:#22784a;font:inherit;font-size:11px;font-weight:600;line-height:1;padding:5px 8px;border-radius:4px;cursor:pointer;white-space:nowrap}
    .kc-btn:hover{background:#f0faf4}
    .kc-btn:focus-visible{outline:2px solid #2f9e5f;outline-offset:1px}
    .kc-btn[disabled]{opacity:.55;cursor:default}
    .kc-note{font-size:11px;color:#9aa1a9;margin:10px 0 0}
    @media (max-width:720px){.kc-side{border-left:0;padding-left:0;border-top:1px solid #eef0f2;padding-top:12px;flex-basis:100%}}
  </style>

  <div class="kc-head">
    <h2 class="kc-title" id="kc-title">Knowledge Coverage</h2>
    <span class="kc-sub">window: {{REPORT_DATE}} · {{WINDOW_DAYS}}d</span>
  </div>
  <p class="kc-sub">Top 15 task types by volume, split by whether a matching KB entry exists.</p>

  <div class="kc-cols">
    <div class="kc-chart" role="img"
         aria-label="Horizontal bar chart of the top 15 task types by volume, each bar split into covered and uncovered portions.">
      <!-- KC_ROWS: one .kc-row per task type, ordered by volume desc.
           kc-seg--cov width = covered share of that row's max-volume scale;
           kc-seg--unc width = uncovered share. Widths are % of the widest bar. -->
      {{#rows}}
      <div class="kc-row" data-task-type="{{task_type}}">
        <span class="kc-label" title="{{task_type}}">{{task_type}}</span>
        <span class="kc-track">
          <span class="kc-seg kc-seg--cov" style="width:{{covered_pct_of_max}}%" title="{{covered}} covered"></span>
          <span class="kc-seg kc-seg--unc" style="width:{{uncovered_pct_of_max}}%" title="{{uncovered}} uncovered"></span>
        </span>
        <span class="kc-num">{{total}} · {{coverage_pct}}%</span>
      </div>
      {{/rows}}
      <div class="kc-legend">
        <span><i style="background:#2f9e5f"></i>has KB entry</span>
        <span><i style="background:#c7ccd1"></i>no KB entry</span>
      </div>
    </div>

    <aside class="kc-side" aria-label="Highest-volume uncovered task types">
      <h3>Biggest uncovered gaps</h3>
      {{#top_uncovered}}
      <div class="kc-gap" data-task-type="{{task_type}}">
        <span style="min-width:0">
          <span class="kc-gap-name" title="{{task_type}}">{{task_type}}</span><br>
          <span class="kc-gap-vol">{{uncovered}} uncovered of {{total}}</span>
        </span>
        <button type="button" class="kc-btn"
                data-kc-extract
                data-task-type="{{task_type}}"
                data-job="compact-playbook"
                aria-label="Extract playbook for {{task_type}}">Extract playbook</button>
      </div>
      {{/top_uncovered}}
      <p class="kc-note">Runs the compaction job scoped to that task type only.</p>
    </aside>
  </div>

  <script>
    (function () {
      var root = document.getElementById('kc-widget');
      if (!root || root.getAttribute('data-kc-bound')) return;
      root.setAttribute('data-kc-bound', '1');
      root.addEventListener('click', function (ev) {
        var btn = ev.target.closest('[data-kc-extract]');
        if (!btn) return;
        var taskType = btn.getAttribute('data-task-type');
        var label = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Queued…';
        var body = JSON.stringify({ job: btn.getAttribute('data-job'), task_type: taskType, scope: 'task_type' });
        var done = function (ok) {
          btn.disabled = false;
          btn.textContent = ok ? 'Queued' : label;
          btn.setAttribute('data-kc-state', ok ? 'queued' : 'error');
        };
        if (window.fetch) {
          fetch('/api/jobs/compact-playbook', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: body
          }).then(function (r) { done(r.ok); }, function () { done(false); });
        }