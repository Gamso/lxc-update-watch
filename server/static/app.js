(function () {
  var CFG = window.LXCW, I18N = CFG.i18n;  // set by the page (see index.html)
  function fmt(template, values) {
    return template.replace(/\{(\w+)\}/g, function (_, key) { return key in values ? values[key] : '{' + key + '}'; });
  }
  // Dates are written by the server in its own time zone: show them in the browser's, with the same format.
  function localDate(iso, format) {
    var d = new Date(iso), pad = function (n) { return (n < 10 ? '0' : '') + n; };
    if (isNaN(d)) return null;
    var parts = { Y: d.getFullYear(), m: pad(d.getMonth() + 1), d: pad(d.getDate()), H: pad(d.getHours()), M: pad(d.getMinutes()) };
    return format.replace(/%([YmdHM])/g, function (_, k) { return parts[k]; });
  }
  [].forEach.call(document.querySelectorAll('time[datetime]'), function (node) {
    var text = localDate(node.getAttribute('datetime'), 'short' in node.dataset ? I18N.date_short : I18N.date_fmt);
    if (text) node.textContent = text;
  });
  var btn = document.getElementById('refresh'), sub = document.getElementById('sub');
  var lastCheck = CFG.lastCheck, timer = null;
  var jobId = CFG.jobId, jobStatus = CFG.jobStatus;

  function waiting() {
    btn.disabled = true;
    btn.textContent = I18N.checking;
    btn.classList.add('spin');
    sub.textContent = I18N.check_starts;
    watch();
    startProgress();
  }
  function watch() { if (!timer) timer = setInterval(poll, 5000); }
  function poll() {
    fetch('/api/status').then(function (r) { return r.json(); }).then(function (s) {
      if (s.job_id !== jobId || s.job !== jobStatus || (!s.refreshing && s.last_report !== lastCheck)) reloadKeepingConsole();
    }).catch(function () {});
  }

  var msg = document.getElementById('msg');
  function act(action, extra, accepted) {
    msg.textContent = '';
    fetch('/api/actions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign(Array.isArray(action) ? { actions: action } : { action: action }, extra || {}))
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (body) {
        if (!r.ok) throw new Error((body.code && I18N.api_err[body.code]) || body.error || I18N.request_refused);
        if (accepted) accepted();
        location.reload();
      });
    }).catch(function (e) { msg.textContent = e.message; });
  }

  var backup = document.getElementById('opt-backup');
  if (backup) {  // the choice is remembered by this browser
    try { var savedBackup = localStorage.getItem('lxcw_backup'); if (savedBackup !== null) backup.checked = savedBackup === '1'; } catch (e) {}
    backup.addEventListener('change', function () {
      try { localStorage.setItem('lxcw_backup', backup.checked ? '1' : '0'); } catch (e) {}
    });
  }
  var backupSystem = document.getElementById('opt-backup-system');
  if (backupSystem) {  // off unless it was ticked in this browser
    try { backupSystem.checked = localStorage.getItem('lxcw_backup_system') === '1'; } catch (e) {}
    backupSystem.addEventListener('change', function () {
      try { localStorage.setItem('lxcw_backup_system', backupSystem.checked ? '1' : '0'); } catch (e) {}
    });
  }
  var cleanup = document.getElementById('opt-cleanup');
  if (cleanup) {
    try { var savedCleanup = localStorage.getItem('lxcw_cleanup'); if (savedCleanup !== null) cleanup.checked = savedCleanup === '1'; } catch (e) {}
    cleanup.addEventListener('change', function () {
      try { localStorage.setItem('lxcw_cleanup', cleanup.checked ? '1' : '0'); } catch (e) {}
    });
  }
  var autoremove = document.getElementById('opt-autoremove');
  if (autoremove) {  // off unless it was ticked in this browser
    try { autoremove.checked = localStorage.getItem('lxcw_autoremove') === '1'; } catch (e) {}
    autoremove.addEventListener('change', function () {
      try { localStorage.setItem('lxcw_autoremove', autoremove.checked ? '1' : '0'); } catch (e) {}
    });
  }
  var snapshot = document.getElementById('opt-snapshot');
  if (snapshot) {  // off unless it was ticked in this browser
    try { snapshot.checked = localStorage.getItem('lxcw_snapshot') === '1'; } catch (e) {}
    snapshot.addEventListener('change', function () {
      try { localStorage.setItem('lxcw_snapshot', snapshot.checked ? '1' : '0'); } catch (e) {}
    });
  }
  var dismiss = document.getElementById('job-dismiss');
  if (dismiss) dismiss.addEventListener('click', function () {
    fetch('/api/jobs/dismiss', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
      .then(function (r) { if (!r.ok) throw new Error(I18N.request_refused); location.reload(); })
      .catch(function (e) { msg.textContent = e.message; });
  });
  [].forEach.call(document.querySelectorAll('[data-notice]'), function (button) {
    button.addEventListener('click', function () {
      button.disabled = true;
      fetch('/api/notices/hide', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                   body: JSON.stringify({ key: button.dataset.notice }) })
        .then(function (r) { if (!r.ok) throw new Error(I18N.request_refused); button.parentNode.remove(); })
        .catch(function (e) { button.disabled = false; msg.textContent = e.message; });
    });
  });
  var hostUpgrade = document.getElementById('act-host');
  if (hostUpgrade) hostUpgrade.addEventListener('click', function () { act('upgrade_host'); });
  // Tabs of the page. The history is in the address (#history): it stays open when the page reloads itself.
  var pageTabs = ['containers', 'history'].map(function (name) { return document.getElementById('tab-' + name); });
  if (pageTabs[0]) {
    var showTab = function () {
      pageTabs.forEach(function (tab) {
        var on = (location.hash === '#history') === (tab.id === 'tab-history');
        tab.setAttribute('aria-selected', String(on));
        tab.tabIndex = on ? 0 : -1;
        document.getElementById(tab.getAttribute('aria-controls')).hidden = !on;
      });
    };
    pageTabs.forEach(function (tab, i) {
      tab.addEventListener('click', function () {
        history.replaceState(null, '', tab.id === 'tab-history' ? '#history' : location.pathname);
        showTab();
      });
      tab.addEventListener('keydown', function (e) {
        if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
        pageTabs[1 - i].click();
        pageTabs[1 - i].focus();
      });
    });
    window.addEventListener('hashchange', showTab);
    showTab();
  }
  var historyFilters = [].slice.call(document.querySelectorAll('[data-history]'));
  historyFilters.forEach(function (button) {
    button.addEventListener('click', function () {
      var failedOnly = button.dataset.history === 'failed', shown = 0;
      historyFilters.forEach(function (b) { b.setAttribute('aria-pressed', String(b === button)); });
      [].forEach.call(document.querySelectorAll('.hist'), function (entry) {
        entry.hidden = failedOnly && !('failed' in entry.dataset);
        if (!entry.hidden) shown++;
      });
      document.getElementById('history-none').hidden = shown > 0;
    });
  });

  // Updates: the types ticked at the top say what to install, the boxes of the rows say where.
  var run = document.getElementById('act-run');
  if (run) {
    var types = [].slice.call(document.querySelectorAll('#act-types input'));
    var rows = [].slice.call(document.querySelectorAll('.row.pick')).filter(function (row) { return row.dataset.actions; });
    var selectAll = document.getElementById('select-all'), lowDialog = document.getElementById('low-dialog'), waitingRun = null;
    var boxOf = function (row) { return row.querySelector('.ct-box'); };
    var idOf = function (row) { return Number(row.dataset.ctid); };
    // What a run on these rows would install: only the ticked types at least one of them needs.
    var actionsFor = function (list) {
      return types.filter(function (type) {
        return type.checked && !type.disabled && list.some(function (row) { return row.dataset.actions.split(' ').indexOf(type.value) >= 0; });
      }).map(function (type) { return type.value; });
    };
    var concerned = function (list) { return list.filter(function (row) { return actionsFor([row]).length; }); };
    var ticked = function () { return concerned(rows.filter(function (row) { return boxOf(row).checked; })); };
    var refreshSelection = function () {
      var shown = rows.filter(function (row) { return !row.hidden; });   // Select all only concerns the rows on screen
      var n = ticked().length, on = shown.filter(function (row) { return boxOf(row).checked; }).length;
      run.textContent = fmt(n === 1 ? I18N.update_run_one : I18N.update_run_other, { n: n });
      run.disabled = !n || CFG.jobActive;
      rows.forEach(function (row) { row.querySelector('.ct-run').disabled = CFG.jobActive || !actionsFor([row]).length; });
      if (selectAll) {
        selectAll.checked = on > 0 && on === shown.length;
        selectAll.indeterminate = on > 0 && on < shown.length;
      }
    };
    // The page reloads itself after a check: the unticked containers stay so in this tab, until an update starts.
    var saveUnticked = function () {
      var off = rows.filter(function (row) { return !boxOf(row).checked; }).map(idOf);
      try { sessionStorage.setItem('lxcw_unticked', JSON.stringify(off)); } catch (e) {}
    };
    try {
      var unticked = JSON.parse(sessionStorage.getItem('lxcw_unticked') || '[]');
      rows.forEach(function (row) { boxOf(row).checked = unticked.indexOf(idOf(row)) < 0; });
    } catch (e) {}
    var savedTypes = ['upgrade_os', 'update_apps'];
    try { savedTypes = JSON.parse(localStorage.getItem('lxcw_types')) || savedTypes; } catch (e) {}
    types.forEach(function (type) {
      type.checked = !type.disabled && savedTypes.indexOf(type.value) >= 0;
      type.addEventListener('change', function () {
        savedTypes = savedTypes.filter(function (value) { return value !== type.value; }).concat(type.checked ? [type.value] : []);
        try { localStorage.setItem('lxcw_types', JSON.stringify(savedTypes)); } catch (e) {}
        refreshSelection();
      });
    });
    rows.forEach(function (row) {
      boxOf(row).addEventListener('change', function () { saveUnticked(); refreshSelection(); });
      row.querySelector('.ct-run').addEventListener('click', function () { launch([row], true); });
    });
    if (selectAll) selectAll.addEventListener('change', function () {
      rows.forEach(function (row) { if (!row.hidden) boxOf(row).checked = selectAll.checked; });
      saveUnticked();
      refreshSelection();
    });
    var launch = function (list, alone) {   // alone: started from the button of a row, the boxes stay as they are
      list = concerned(list);
      if (!list.length) return;
      var low = list.filter(function (row) { return row.dataset.low; });
      if (!low.length) return start(list, alone);
      var items = low.map(function (row) {
        var item = document.createElement('li');
        item.textContent = row.dataset.low;
        return item;
      });
      var lowList = document.getElementById('low-list');
      lowList.replaceChildren.apply(lowList, items);
      waitingRun = function () { start(list, alone); };
      lowDialog.returnValue = '';   // closed with Escape: nothing starts
      lowDialog.showModal();
    };
    var start = function (list, alone) {
      var actions = actionsFor(list), has = function (value) { return actions.indexOf(value) >= 0; };
      act(actions, {
        ctids: list.map(idOf),
        backup_apps: !!(backup && backup.checked) && (has('update_apps') || has('update_docker')),
        backup_system: !!(backupSystem && backupSystem.checked) && has('upgrade_os'),
        cleanup: !!(cleanup && cleanup.checked) && has('update_docker'),
        autoremove: !!(autoremove && autoremove.checked) && has('upgrade_os'),
        snapshot: !!(snapshot && snapshot.checked)
      }, function () { try { if (!alone) sessionStorage.removeItem('lxcw_unticked'); } catch (e) {} });
    };
    lowDialog.addEventListener('close', function () { if (lowDialog.returnValue === 'run') waitingRun(); });
    run.addEventListener('click', function () { launch(ticked()); });

    // Counters and search: they only choose which rows are shown. A ticked row that is hidden is still updated, which
    // is why the button always gives the total.
    var allRows = [].slice.call(document.querySelectorAll('.row[data-search]')), search = document.getElementById('search');
    var counters = [].slice.call(document.querySelectorAll('[data-filter]')), filter = '';
    var pendingBox = document.getElementById('pending'), others = document.getElementById('others');
    var applyFilter = function () {
      var query = search.value.trim().toLowerCase(), shown = 0;
      allRows.forEach(function (row) {
        row.hidden = row.dataset.search.indexOf(query) < 0 || (filter !== '' && row.dataset.filters.split(' ').indexOf(filter) < 0);
        if (!row.hidden) shown++;
      });
      counters.forEach(function (button) { button.setAttribute('aria-pressed', String(button.dataset.filter === filter)); });
      if (pendingBox) pendingBox.hidden = !pendingBox.querySelector('.row:not([hidden])');
      if (others) {
        var n = others.querySelectorAll('.row:not([hidden])').length;
        document.getElementById('others-n').textContent = n;
        others.hidden = !n;
      }
      document.getElementById('no-match').hidden = shown > 0 || !allRows.length;
      refreshSelection();
    };
    counters.forEach(function (button) {
      button.addEventListener('click', function () {
        filter = filter === button.dataset.filter ? '' : button.dataset.filter;   // a second click shows everything again
        applyFilter();
      });
    });
    search.addEventListener('input', applyFilter);
    applyFilter();   // the browser may have kept the text of the search
  }

  // Live console: the collector streams the job output to the service and the page polls it. A line starting with
  // "[CT n]" belongs to container n: the tabs filter by container and show where each container stands.
  var consoleEl = document.getElementById('console'), tabsEl = document.getElementById('console-tabs');
  var logOffset = 0, logAsked = false, style = { fg: '', bold: false }, partial = '', activeCt = '', ctState = {}, ctColor = {};
  var tabs = tabsEl ? [].slice.call(tabsEl.querySelectorAll('button[data-ct]')) : [];
  tabs.forEach(function (tab, i) {
    if (tab.dataset.ct) { ctState[tab.dataset.ct] = 'waiting'; ctColor[tab.dataset.ct] = 'k' + ((i - 1) % 6); }
    tab.addEventListener('click', function () { selectTab(tab.dataset.ct); });
  });
  function selectTab(ct) {
    activeCt = ct;
    tabs.forEach(function (tab) {
      var on = tab.dataset.ct === ct;
      tab.classList.toggle('on', on);
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    [].forEach.call(consoleEl.children, function (line) { line.hidden = ct !== '' && line.dataset.ct !== ct; });
    consoleEl.scrollTop = consoleEl.scrollHeight;
  }
  function setState(ct, state) {
    if (!(ct in ctState) || ctState[ct] === 'ok' || ctState[ct] === 'failed') return;
    ctState[ct] = state;
    var tab = tabs.filter(function (t) { return t.dataset.ct === ct; })[0];
    if (!tab) return;
    tab.querySelector('.dot').className = 'dot ' + state;
    tab.querySelector('.state').textContent = I18N['state_' + state];
  }
  function appendStyled(parent, text) {
    var parts = text.replace(/\x1b\[[0-9;?]*[A-Za-ln-z]/g, '').split(/(\x1b\[[0-9;]*m)/);
    parts.forEach(function (part) {
      var sgr = /^\x1b\[([0-9;]*)m$/.exec(part);
      if (sgr) {
        (sgr[1] || '0').split(';').forEach(function (code) {
          var c = +code;
          if (c === 0) { style.fg = ''; style.bold = false; }
          else if (c === 1) style.bold = true;
          else if (c === 22) style.bold = false;
          else if (c === 39) style.fg = '';
          else if ((c >= 30 && c <= 37) || (c >= 90 && c <= 97)) style.fg = 'c' + c;
        });
      } else if (part) {
        var span = document.createElement('span');
        span.textContent = part;
        span.className = (style.fg + (style.bold ? ' b1' : '')).trim();
        parent.appendChild(span);
      }
    });
  }
  function addLine(text) {
    var line = document.createElement('div'), tag = /^\[CT (\d+)\] /.exec(text), ct = tag ? tag[1] : '', rest = text;
    line.className = 'ln';
    line.dataset.ct = ct;
    if (tag) {
      var label = document.createElement('span');
      label.className = 'ct-tag ' + (ctColor[ct] || 'k0');
      label.textContent = tag[0];
      line.appendChild(label);
      rest = text.slice(tag[0].length);
      var done = /== finished: (ok|failed) ==/.exec(rest.replace(/\x1b\[[0-9;]*m/g, ''));
      setState(ct, done ? done[1] : 'running');
    }
    appendStyled(line, rest);
    line.hidden = activeCt !== '' && ct !== activeCt;
    consoleEl.appendChild(line);
  }
  function pullLog() {
    if (!consoleEl || !jobId || logAsked) return;   // one request at a time: two would bring the same lines twice
    logAsked = true;
    fetch('/api/jobs/' + jobId + '/log?offset=' + logOffset).then(function (r) { return r.json(); }).then(function (d) {
      var nearBottom = consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 40;
      var lines = (partial + (d.text || '')).split('\n');
      partial = lines.pop();  // the last line may be incomplete: it is completed by the next poll
      lines.forEach(function (text) { if (text) addLine(text); });
      logOffset = d.offset;
      if (d.status === 'done') {
        if (partial) { addLine(partial); partial = ''; }
        Object.keys(ctState).forEach(function (ct) { setState(ct, 'failed'); });  // never finished: interrupted
      }
      if (lines.length && nearBottom) consoleEl.scrollTop = consoleEl.scrollHeight;
    }).catch(function () {}).then(function () { logAsked = false; });
  }
  // The page reloads itself when a job or a check ends: keep the console open on the same tab for the same job.
  function reloadKeepingConsole() {
    try {
      var box = document.getElementById('console-box');
      if (box && jobId) sessionStorage.setItem('lxcw_console', JSON.stringify({ job: jobId, open: box.open, ct: activeCt }));
    } catch (e) {}
    location.reload();
  }
  try {
    var savedConsole = JSON.parse(sessionStorage.getItem('lxcw_console') || 'null');
    sessionStorage.removeItem('lxcw_console');
    if (savedConsole && savedConsole.job === jobId && consoleEl) {
      document.getElementById('console-box').open = savedConsole.open;
      if (savedConsole.ct && tabs.length) selectTab(savedConsole.ct);
    }
  } catch (e) {}
  pullLog();
  if (CFG.jobActive) {
    setInterval(pullLog, 2000);
    watch();
  }

  // Live check: the collector reports every step of every container and each row animates as the results arrive.
  var progressBox = document.getElementById('progress'), progressFill = progressBox.querySelector('.fill');
  var progressText = document.getElementById('progress-text'), progressTimer = null, rowSeen = {};
  function badgeNode(item) {
    var node = document.createElement('span');
    node.className = 'b ' + item.kind + ' pop';
    node.textContent = item.text;
    node.title = item.title || item.text;
    return node;
  }
  function diskNode(disk) {
    var node = document.createElement('span'), meter = document.createElement('span'), fill = document.createElement('i');
    node.className = 'disk ' + disk.kind;
    node.textContent = disk.text;
    node.title = disk.title;
    meter.className = 'meter';
    fill.style.width = disk.percent + '%';
    meter.appendChild(fill);
    node.appendChild(meter);
    return node;
  }
  function checkingNode(label) {
    var node = document.createElement('span');
    node.className = 'checking';
    node.textContent = label;
    return node;
  }
  function paint(cell, nodes) { cell.replaceChildren.apply(cell, nodes); }
  function applyProgress(d) {
    progressBox.hidden = false;
    progressFill.style.width = (d.total ? Math.round(100 * d.done / d.total) : 0) + '%';
    progressText.textContent = fmt(I18N.live_progress, { done: d.done, total: d.total });
    Object.keys(d.containers).forEach(function (ctid) {
      var c = d.containers[ctid], row = document.querySelector('[data-ctid="' + ctid + '"]');
      if (!row || c.status !== 'running') return;
      var sysCell = row.querySelector('.sys-cell'), appCell = row.querySelector('.app-cell');
      var seen = rowSeen[ctid] || (rowSeen[ctid] = {});
      row.classList.toggle('is-queued', c.steps.system === 'queued');
      if (c.steps.system === 'running' && seen.system !== 'running') paint(sysCell, [checkingNode(I18N.step_system)]);
      if (c.steps.system === 'done' && seen.system !== 'done' && c.sys) {
        paint(sysCell, [badgeNode(c.sys)]);
        if (c.disk) paint(row.querySelector('.disk-cell'), [diskNode(c.disk)]);
      }
      seen.system = c.steps.system;
      if (c.steps.app !== 'queued') {
        var appKey = c.steps.app + '/' + c.steps.docker + '/' + JSON.stringify(c.apps || []);
        if (seen.app !== appKey) {
          var nodes = (c.apps || []).map(badgeNode);
          if (c.steps.app === 'running') nodes.push(checkingNode(I18N.step_app));
          else if (c.steps.docker === 'running') nodes.push(checkingNode(I18N.step_docker));
          if (nodes.length) paint(appCell, nodes);
          seen.app = appKey;
        }
      }
      var finished = c.steps.system === 'done' && c.steps.app === 'done' && c.steps.docker === 'done';
      if (finished && c.pending && !seen.flashed) { row.classList.add('flash'); seen.flashed = true; }
    });
  }
  function pullProgress() {
    fetch('/api/progress').then(function (r) { return r.json(); }).then(function (d) {
      if (d.last_report !== lastCheck) {  // the report is complete: show the final, re-sorted page
        clearInterval(progressTimer);
        setTimeout(reloadKeepingConsole, 900);
      } else if (d.active) {
        startProgress();
        applyProgress(d);
      }
    }).catch(function () {});
  }
  function startProgress() { if (!progressTimer) { progressTimer = setInterval(pullProgress, 1000); pullProgress(); } }
  pullProgress();  // a collection may already be running (daily timer, or started from another tab)

  btn.addEventListener('click', function () {
    btn.disabled = true;
    fetch('/api/refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }).then(function (r) {
      if (!r.ok) throw new Error();
      waiting();
    }).catch(function () { btn.disabled = false; sub.textContent = I18N.request_failed; });
  });
  if (CFG.refreshing) waiting();
})();
