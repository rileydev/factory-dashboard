(function () {
  "use strict";
  var ph = window.__BASE_PATH__;
  var m = window.location.pathname.match(/^(\/@[^/]+\/[^/]+\/apps\/[^/]+)(?:\/|$)/);
  var basePath = (ph && ph !== "{{BASE_PATH}}") ? String(ph).replace(/\/+$/, "") : (m?.[1] ?? "");
  var MAX_LOG_LINES = 500, POLL_MS = 10000;
  var HTTPS_RE = /^https:\/\//i;

  function $(id) { return document.getElementById(id); }
  function clear(n) { while (n.firstChild) { n.removeChild(n.firstChild); } }
  function el(tag, text, cls) {
    var e = document.createElement(tag);
    if (text !== null && text !== undefined) { e.textContent = String(text); }
    if (cls) { e.className = cls; }
    return e;
  }
  function badge(text, cls) { return el("span", text, "badge " + (cls || "")); }
  function num(v) { var n = Number(v); return isFinite(n) ? n : 0; }
  function fmt(v, d) { return (v === null || v === undefined || v === "") ? "—" : (typeof v === "number" ? v.toFixed(d || 0) : String(v)); }
  function money(v) { return (v === null || v === undefined) ? "—" : "$" + num(v).toFixed(2); }
  function percent(v) { return v == null ? "—" : fmt(v, 1) + "%"; }
  function safeLink(url, text) {
    if (typeof url === "string" && HTTPS_RE.test(url)) {
      var a = el("a", text); a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer"; return a;
    }
    return el("span", text, "muted");
  }
  function meter(pct, hot) {
    var m = el("div", null, "meter" + (hot ? " hot" : "")), f = el("div");
    var p = Math.max(0, Math.min(100, num(pct)));
    f.style.width = p + "%"; m.appendChild(f);
    if (p >= 95) { m.className += " crit"; }
    return m;
  }
  function kpi(label, value, cls) {
    var k = el("div", null, "kpi " + (cls || ""));
    k.appendChild(el("div", value, "v")); k.appendChild(el("div", label, "l"));
    return k;
  }

  // ---- overview rendering ----
  function renderDiscovery(error, hasWorkspaces) {
    var c = $("fleet-discovery"); clear(c);
    c.hidden = !error;
    if (!error) { return; }
    c.appendChild(el("h2", hasWorkspaces ? "Fleet discovery incomplete" : "Fleet discovery unavailable"));
    c.appendChild(el("p", error));
    if (hasWorkspaces) { c.appendChild(el("p", "Totals cover discovered factories only.")); }
  }
  function renderKpis(a, discoveryUnavailable) {
    var c = $("fleet-kpis"); clear(c);
    c.appendChild(kpi("Factories", fmt(a.total_factories)));
    c.appendChild(kpi("Running", fmt(a.running_factories)));
    c.appendChild(kpi("Paused", fmt(a.paused_factories)));
    c.appendChild(kpi("Unavailable", fmt(a.unavailable_factories)));
    c.appendChild(kpi("Active builders", fmt(a.total_active_builders)));
    c.appendChild(kpi("Open PRs", fmt(a.total_open_prs)));
    c.appendChild(kpi("Blocker alerts", fmt(a.total_blocker_alerts)));
    var hs = Array.isArray(a.hotspots) ? a.hotspots : [];
    c.appendChild(kpi("Hotspots", discoveryUnavailable ? "—" : fmt(hs.length)));
    var sp = kpi("Spend " + money(a.combined_spend_usd) + " / " + money(a.combined_max_budget_usd), percent(a.combined_utilization_pct), "wide");
    if (!discoveryUnavailable) { sp.appendChild(meter(a.combined_utilization_pct, num(a.combined_utilization_pct) >= 80)); }
    c.appendChild(sp);
  }
  function renderAlerts(alerts) {
    var c = $("fleet-alerts"); clear(c);
    if (!alerts.length) { c.hidden = true; return; }
    c.hidden = false;
    c.appendChild(el("h2", "Blocker alerts (" + alerts.length + ")"));
    alerts.forEach(function (a) {
      var row = el("div", null, "alert-item");
      row.appendChild(badge(a.has_external_blocker ? "external-blocker" : a.has_needs_owner ? "needs-owner" : "low-disk", "bad"));
      row.appendChild(el("strong", a.workspace_slug));
      row.appendChild(safeLink(a.pr_url, (a.repo_slug || "") + "#" + fmt(a.pr_number)));
      row.appendChild(el("span", a.title || a.bead_id));
      row.appendChild(badge("ci: " + (a.ci_state || "none"), ""));
      var b = el("button", "Reviews"); b.type = "button";
      b.addEventListener("click", function () { openDrawer(a.workspace_slug, "reviews", a.bead_id); });
      row.appendChild(b);
      c.appendChild(row);
    });
  }
  function renderHotspots(hs, discoveryUnavailable) {
    var c = $("fleet-hotspots"); clear(c);
    c.appendChild(el("h2", "Hotspots"));
    if (!hs.length) {
      c.appendChild(el("span", discoveryUnavailable ? "Memory-pressure hotspots unavailable." : "No memory-pressure hotspots.", "muted"));
      return;
    }
    hs.forEach(function (h) { c.appendChild(el("span", h, "hotspot")); });
  }
  function actionBtn(label, slug, tab) {
    var b = el("button", label); b.type = "button";
    b.addEventListener("click", function () { openDrawer(slug, tab); });
    return b;
  }
  function renderCard(w) {
    var card = el("div", null, "card" + (w.memory_pressure ? " pressure" : ""));
    var head = el("div", null, "card-head");
    head.appendChild(el("strong", w.workspace_name || w.slug));
    head.appendChild(el("span", w.status, "pill " + (w.status || "unavailable")));
    card.appendChild(head);
    card.appendChild(el("div", (w.repo_slug || "") + (w.owner ? " · " + w.owner : ""), "muted"));
    var st = el("div", null, "stats");
    ["Builders " + fmt(w.active_builders) + "/" + fmt(w.workers_configured),
      "Open PRs " + fmt(w.open_prs), "Blockers " + fmt(w.blocker_prs),
      "Ready " + fmt(w.beads_factory_ready), "In progress " + fmt(w.beads_in_progress),
      "Blocked " + fmt(w.beads_blocked), "Closed " + fmt(w.beads_closed)
    ].forEach(function (t) { st.appendChild(el("span", t)); });
    card.appendChild(st);
    card.appendChild(el("div", "Spend " + money(w.spend_usd) + " / " + money(w.max_budget_usd), "meter-label"));
    card.appendChild(meter(w.utilization_pct, num(w.utilization_pct) >= 80));
    card.appendChild(el("div", "RAM " + percent(w.mem_pct) + (w.memory_pressure ? " · Memory pressure" : ""), "meter-label"));
    card.appendChild(meter(w.mem_pct, w.memory_pressure));
    card.appendChild(el("div", "Swap " + percent(w.swap_pct), "meter-label"));
    card.appendChild(meter(w.swap_pct, w.memory_pressure));
    if (w.error) { card.appendChild(badge(w.error, "bad")); }
    var acts = el("div", null, "actions");
    acts.appendChild(safeLink(w.app_url, "Open in Coder"));
    acts.appendChild(actionBtn("Logs", w.slug, "logs"));
    acts.appendChild(actionBtn("Reviews", w.slug, "reviews"));
    acts.appendChild(actionBtn("Snapshot", w.slug, "snapshot"));
    card.appendChild(acts);
    return card;
  }
  function renderWorkspaces(ws, discoveryUnavailable) {
    var c = $("fleet-workspaces"); clear(c);
    c.appendChild(el("h2", "Factories"));
    if (!ws.length) {
      c.appendChild(el("p", discoveryUnavailable ? "Factory list unavailable." : "No factories discovered.", "muted"));
      return;
    }
    var g = el("div", null, "cards");
    ws.forEach(function (w) { g.appendChild(renderCard(w)); });
    c.appendChild(g);
  }
  function render(data) {
    if (!data || typeof data !== "object") { return; }
    var ws = Array.isArray(data.workspaces) ? data.workspaces : [];
    var discoveryUnavailable = Boolean(data.discovery_error) && !ws.length;
    var a = discoveryUnavailable ? {} : (data.aggregates || {});
    renderDiscovery(data.discovery_error, ws.length > 0);
    renderKpis(a, discoveryUnavailable);
    renderAlerts(Array.isArray(data.alerts) ? data.alerts : []);
    renderHotspots(Array.isArray(a.hotspots) ? a.hotspots : [], discoveryUnavailable);
    renderWorkspaces(ws, discoveryUnavailable);
    $("fleet-updated").textContent = data.generated_utc ? "updated " + data.generated_utc : "";
  }

  // ---- transport: SSE with polling fallback ----
  var es = null, pollTimer = null, pollInFlight = false, overviewVersion = 0;
  function setConn(text, cls) { var e = $("fleet-conn"); e.textContent = text; e.className = "badge " + cls; }
  function fetchOverview() {
    var version = ++overviewVersion;
    return getJson(basePath + "/api/fleet/overview")
      .then(function (data) { if (version === overviewVersion) { render(data); } })
      .catch(function (e) { if (version === overviewVersion) { setConn("error: " + e.message, "bad"); } });
  }
  function pollOverview() {
    if (pollInFlight) { return; }
    pollInFlight = true;
    fetchOverview().finally(function () { pollInFlight = false; });
  }
  function startPolling() {
    if (pollTimer) { return; }
    setConn("polling", "warn");
    pollOverview();
    pollTimer = setInterval(pollOverview, POLL_MS);
  }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  function connect() {
    if (typeof EventSource === "undefined") { startPolling(); return; }
    es = new EventSource(basePath + "/api/fleet/events");
    es.onopen = function () { stopPolling(); setConn("live", "connected"); };
    es.addEventListener("fleet", function (ev) {
      try {
        var data = JSON.parse(ev.data);
        if (!data || typeof data !== "object" || Array.isArray(data)) { return; }
        render(data);
        overviewVersion++;
        stopPolling();
        setConn("live", "connected");
      } catch (e) { /* ignore bad frame */ }
    });
    es.onerror = function () { setConn("reconnecting", "warn"); startPolling(); };
  }

  // ---- drill-down drawer ----
  var curWs = "", logES = null, logPaused = false, paused = [], req = 0;
  function wsUrl(ws, rest) { return basePath + "/api/fleet/" + encodeURIComponent(ws) + rest; }
  function appendLog(line) {
    var c = $("log-container");
    while (c.childNodes.length >= MAX_LOG_LINES) { c.removeChild(c.firstChild); }
    c.appendChild(line);
    if ($("log-autoscroll").checked) { c.scrollTop = c.scrollHeight; }
  }
  function updateLogStatus() {
    var e = $("log-status"), t = "idle", cls = "";
    if (logPaused) { t = "paused"; cls = "warn"; }
    else if (logES && logES.readyState === EventSource.OPEN) { t = "streaming"; cls = "connected"; }
    else if (logES) { t = "connecting"; cls = "warn"; }
    e.textContent = t; e.className = "badge " + cls;
  }
  function closeLogs() { if (logES) { logES.close(); logES = null; } }
  function connectLogs() {
    closeLogs(); clear($("log-container")); paused = [];
    if (!curWs || typeof EventSource === "undefined") { updateLogStatus(); return; }
    var url = wsUrl(curWs, "/logs/stream?lines=100&bead=" + encodeURIComponent($("log-bead").value.trim()) +
      "&level=" + encodeURIComponent($("log-level").value));
    var s = new EventSource(url);
    logES = s;
    s.onopen = function () { if (s === logES) { updateLogStatus(); } };
    var onMsg = function (ev) {
      if (s !== logES) { return; }
      var text = ev.data, lvl = "INFO";
      try {
        var o = JSON.parse(ev.data);
        text = o.raw || ((o.ts_utc || "") + " [" + (o.level || "") + "] " + (o.bead_id || "") + " " + (o.message || ""));
        lvl = o.level || "INFO";
      } catch (e) { /* plain text */ }
      var line = el("div", text, lvl);
      if (logPaused) { if (paused.length >= MAX_LOG_LINES) { paused.shift(); } paused.push(line); }
      else { appendLog(line); }
    };
    s.onmessage = onMsg;
    s.addEventListener("log", onMsg);
    s.onerror = function () { if (s === logES) { updateLogStatus(); } };
    updateLogStatus();
  }
  function failMsg(body, what, e) { clear(body); body.appendChild(badge(what + " unavailable: " + e.message, "bad")); }
  function getJson(url) {
    return fetch(url).then(function (r) { if (!r.ok) { throw new Error("HTTP " + r.status); } return r.json(); });
  }
  function loadReviews(beadId) {
    var body = $("drawer-reviews"), my = ++req;
    clear(body); body.appendChild(el("p", "Loading…", "muted"));
    var url = beadId ? wsUrl(curWs, "/reviews/" + encodeURIComponent(beadId)) : wsUrl(curWs, "/reviews");
    getJson(url).then(function (data) {
      if (my !== req) { return; }
      clear(body);
      // The review index groups summaries by bead ID. Detail responses are arrays.
      var list = data || [];
      if (!Array.isArray(list)) {
        list = list.reviews || list.artifacts || list.items || Object.values(list).flat();
      }
      if (!Array.isArray(list)) { list = [list]; }
      if (!list.length) { body.appendChild(el("p", "No reviews found.", "muted")); return; }
      list.forEach(function (a) {
        var sm = (a && a.summary) || a || {}, md = (a && (a.body_md || a.body)) || "";
        var sec = el("section", null, "row");
        var bid = sm.bead_id || (a && a.bead_id) || "";
        sec.appendChild(el("h3", (sm.chair || bid || "review") + (sm.round_num != null ? " — round " + sm.round_num : "")));
        if (sm.verdict) { sec.appendChild(badge(sm.verdict, sm.verdict === "APPROVE" ? "ok" : sm.verdict === "REQUEST_CHANGES" ? "bad" : "")); }
        if (md) { sec.appendChild(el("pre", md)); }
        else if (bid && !beadId) {
          var b = el("button", "Open " + bid); b.type = "button";
          b.addEventListener("click", function () { loadReviews(bid); });
          sec.appendChild(b);
        } else { sec.appendChild(el("pre", JSON.stringify(a, null, 2))); }
        body.appendChild(sec);
      });
    }).catch(function (e) { if (my === req) { failMsg(body, "reviews", e); } });
  }
  function loadSnapshot() {
    var body = $("drawer-snapshot"), my = ++req;
    clear(body); body.appendChild(el("p", "Loading…", "muted"));
    getJson(wsUrl(curWs, "/snapshot")).then(function (data) {
      if (my !== req) { return; }
      clear(body); body.appendChild(el("pre", JSON.stringify(data, null, 2)));
    }).catch(function (e) { if (my === req) { failMsg(body, "snapshot", e); } });
  }
  var TABS = ["logs", "reviews", "snapshot"];
  function showTab(tab, beadId) {
    TABS.forEach(function (t) { $("drawer-" + t).hidden = (t !== tab); });
    Array.prototype.forEach.call($("drawer-tabs").children, function (b) {
      b.setAttribute("aria-pressed", b.dataset.tab === tab);
    });
    if (tab === "logs") { if (beadId) { $("log-bead").value = beadId; } connectLogs(); }
    else { closeLogs(); updateLogStatus(); }
    if (tab === "reviews") { loadReviews(beadId); }
    if (tab === "snapshot") { loadSnapshot(); }
  }
  function openDrawer(ws, tab, beadId) {
    curWs = ws;
    $("drawer-title").textContent = ws;
    $("fleet-drawer").hidden = false;
    showTab(tab, beadId);
  }
  function closeDrawer() {
    closeLogs(); curWs = ""; req++;
    $("fleet-drawer").hidden = true;
  }
  function initDrawer() {
    var tabs = $("drawer-tabs");
    TABS.forEach(function (t) {
      var b = el("button", t.charAt(0).toUpperCase() + t.slice(1)); b.type = "button"; b.dataset.tab = t;
      b.setAttribute("aria-controls", "drawer-" + t);
      b.addEventListener("click", function () { showTab(t); });
      tabs.appendChild(b);
    });
    $("drawer-close").addEventListener("click", closeDrawer);
    $("log-bead").addEventListener("change", connectLogs);
    $("log-level").addEventListener("change", connectLogs);
    $("log-pause").addEventListener("click", function () {
      logPaused = !logPaused;
      $("log-pause").textContent = logPaused ? "Resume" : "Pause";
      if (!logPaused) { var p = paused; paused = []; p.forEach(appendLog); }
      updateLogStatus();
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initDrawer();
    $("fleet-refresh").addEventListener("click", fetchOverview);
    connect();
  });
})();
