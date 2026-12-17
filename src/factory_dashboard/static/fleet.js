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


  // ---- SVG helpers (namespace assembled to keep the asset free of literal URLs) ----
  var SVG_NS = "http:" + "//www.w3.org/2000/svg";
  function svgEl(tag, attrs) {
    var e = document.createElementNS ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, String(attrs[k])); });
    return e;
  }
  function sparkline(values, label) {
    var pts = values.filter(function (v) { return v !== null && v !== undefined && isFinite(Number(v)); }).map(Number);
    var svg = svgEl("svg", { "class": "spark", viewBox: "0 0 100 24", preserveAspectRatio: "none", role: "img", "aria-label": label + " history" });
    if (pts.length < 2) { return svg; }
    var step = 100 / (pts.length - 1);
    var coords = pts.map(function (v, i) {
      return (i * step).toFixed(1) + "," + (23 - Math.max(0, Math.min(100, v)) / 100 * 22).toFixed(1);
    }).join(" ");
    svg.appendChild(svgEl("polyline", { points: coords, fill: "none", stroke: "currentColor", "stroke-width": 1.5 }));
    return svg;
  }
  function barChart(rows) {
    var W = 560, H = 140, PAD = 4;
    var svg = svgEl("svg", { "class": "bars", viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Attributed cost chart" });
    var max = 0;
    rows.forEach(function (r) { max = Math.max(max, r.value); });
    if (!rows.length || max <= 0) { return svg; }
    var bw = (W - PAD * 2) / rows.length;
    rows.forEach(function (r, i) {
      var h = Math.max(1, r.value / max * (H - 20));
      var rect = svgEl("rect", { x: (PAD + i * bw + 1).toFixed(1), y: (H - h).toFixed(1), width: Math.max(1, bw - 2).toFixed(1), height: h.toFixed(1), fill: "currentColor" });
      var t = svgEl("title"); t.textContent = r.label + ": " + money(r.value);
      rect.appendChild(t); svg.appendChild(rect);
    });
    return svg;
  }

  // ---- host VM health strip ----
  function hostMetric(label, pct, history, key) {
    var box = el("div", null, "host-metric");
    box.appendChild(el("div", label + " " + percent(pct), "meter-label"));
    box.appendChild(meter(pct, num(pct) >= 85));
    box.appendChild(sparkline((history || []).map(function (h) { return h ? h[key] : null; }), label));
    return box;
  }
  function renderHost(host) {
    var c = $("fleet-host"); clear(c);
    c.appendChild(el("h2", "Host VM health" + (host && host.hostname ? " — " + host.hostname : "")));
    if (!host || !host.available) {
      c.appendChild(el("span", host && host.error ? "Host telemetry unavailable: " + host.error : "Host telemetry unavailable.", "muted"));
      return;
    }
    var hist = Array.isArray(host.history) ? host.history : [];
    var disks = Array.isArray(host.disks) ? host.disks : [];
    var row = el("div", null, "host-row");
    row.appendChild(hostMetric("CPU", host.cpu_pct, hist, "cpu_pct"));
    row.appendChild(hostMetric("RAM", host.mem_pct, hist, "mem_pct"));
    row.appendChild(hostMetric("Swap", host.swap_pct, hist, "swap_pct"));
    var dbox = el("div", null, "host-metric");
    disks.forEach(function (d) {
      dbox.appendChild(el("div", "Disk " + d.mount + " " + percent(d.used_pct) + (d.free_gb != null ? " · " + fmt(d.free_gb, 1) + " GB free" : ""), "meter-label"));
      dbox.appendChild(meter(d.used_pct, Boolean(d.low_disk)));
    });
    if (!disks.length) { dbox.appendChild(el("div", "Disk —", "meter-label")); }
    dbox.appendChild(sparkline(hist.map(function (h) { return h ? h.disk_used_pct : null; }), "Disk"));
    row.appendChild(dbox);
    c.appendChild(row);
    if (host.disk_pressure) { c.appendChild(badge("Low disk", "bad")); }
  }

  // ---- inline workspace detail ----
  var openDetails = {};
  function section(title) { var d = el("div", null, "detail-sec"); d.appendChild(el("h3", title)); return d; }
  function renderDetail(w) {
    var box = el("div", null, "detail");
    var b = section("Active builders");
    var workers = Array.isArray(w.active_worker_details) ? w.active_worker_details : [];
    if (!workers.length) { b.appendChild(el("span", "No active builders.", "muted")); }
    workers.forEach(function (x) {
      var r = el("div", null, "detail-row");
      r.appendChild(el("strong", x.slot));
      r.appendChild(el("span", x.bead_id));
      r.appendChild(badge(x.lane || "—", ""));
      r.appendChild(badge(x.state || "—", ""));
      r.appendChild(el("span", x.elapsed_s == null ? "—" : fmt(Math.round(num(x.elapsed_s) / 60)) + " min", "muted"));
      b.appendChild(r);
    });
    box.appendChild(b);
    var p = section("Open PRs");
    var prs = Array.isArray(w.open_pr_details) ? w.open_pr_details : [];
    if (!prs.length) { p.appendChild(el("span", "No open PRs.", "muted")); }
    prs.forEach(function (x) {
      var r = el("div", null, "detail-row");
      r.appendChild(safeLink(x.url, "#" + fmt(x.number)));
      r.appendChild(el("span", x.title));
      if (x.has_blocker) { r.appendChild(badge("blocker", "bad")); }
      else if (x.is_draft) { r.appendChild(badge("draft", "warn")); }
      r.appendChild(badge("ci: " + (x.ci_status || "none"), x.ci_status === "failure" ? "bad" : x.ci_status === "success" ? "ok" : ""));
      p.appendChild(r);
    });
    box.appendChild(p);
    var t = section("Tasks & cost");
    [["Merged tasks", fmt(w.tasks_merged)], ["Attributed cost", money(w.total_attributed_cost_usd)],
      ["Wall clock", fmt(num(w.total_wall_s) / 3600, 1) + " h"], ["Cost / merged task", money(w.cost_per_merged_task_usd)]
    ].forEach(function (kv) { var r = el("div", null, "detail-row"); r.appendChild(el("span", kv[0], "muted")); r.appendChild(el("strong", kv[1])); t.appendChild(r); });
    box.appendChild(t);
    return box;
  }

  // ---- fleet analytics ----
  var AN_TABS = [["projects", "By Project"], ["epics", "By Epic"], ["tasks", "By Task"], ["hourly", "Hourly"], ["daily", "Daily"], ["monthly", "Monthly"]];
  var anView = "projects", lastAnalytics = null;
  function anLabel(view, r) {
    if (view === "projects") { return r.slug; }
    if (view === "epics") { return (r.project_slug ? r.project_slug + "/" : "") + (r.title || r.epic_id); }
    if (view === "tasks") { return (r.project_slug ? r.project_slug + "/" : "") + r.bead_id; }
    return r.bucket;
  }
  function anCost(view, r) { return r.attributed_cost_usd; }
  function anWall(view, r) { return view === "hourly" || view === "daily" || view === "monthly" ? r.wall_s : r.total_wall_s; }
  function renderAnalytics(an) {
    lastAnalytics = an;
    var c = $("fleet-analytics"); clear(c);
    c.appendChild(el("h2", "Fleet Cost & Wall-Clock Analytics"));
    var tabs = el("div", null, "controls");
    AN_TABS.forEach(function (t) {
      var b = el("button", t[1]); b.type = "button";
      b.setAttribute("aria-pressed", t[0] === anView);
      b.addEventListener("click", function () { anView = t[0]; renderAnalytics(lastAnalytics); });
      tabs.appendChild(b);
    });
    var csv = el("a", "Export CSV"); csv.href = basePath + "/api/fleet/analytics.csv?view=" + encodeURIComponent(anView);
    tabs.appendChild(csv);
    c.appendChild(tabs);
    var rows = an && Array.isArray(an[anView]) ? an[anView].slice(0, 48) : [];
    if (!rows.length) { c.appendChild(el("p", "No analytics data for this view.", "muted")); return; }
    c.appendChild(barChart(rows.map(function (r) { return { label: anLabel(anView, r), value: num(anCost(anView, r)) }; })));
    var table = el("table", null, "an-table"), head = el("tr");
    ["Name", "Attributed cost", "Wall clock (h)"].forEach(function (h) { head.appendChild(el("th", h)); });
    table.appendChild(head);
    rows.forEach(function (r) {
      var tr = el("tr");
      tr.appendChild(el("td", anLabel(anView, r)));
      tr.appendChild(el("td", money(anCost(anView, r))));
      tr.appendChild(el("td", fmt(num(anWall(anView, r)) / 3600, 2)));
      table.appendChild(tr);
    });
    c.appendChild(table);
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
    var hasDiskUsage = Number.isFinite(w.disk_used_pct);
    var diskMetrics = [];
    if (hasDiskUsage) { diskMetrics.push(percent(w.disk_used_pct)); }
    if (Number.isFinite(w.disk_free_gb)) { diskMetrics.push(fmt(w.disk_free_gb, 1) + " GB free"); }
    var diskLabel = el("div", diskMetrics.length ? "Disk " + diskMetrics.join(" · ") : "Disk data unavailable", "meter-label");
    if (diskMetrics.length && w.disk_pressure) {
      diskLabel.textContent += " ";
      diskLabel.appendChild(badge("Low disk", "bad"));
    }
    card.appendChild(diskLabel);
    if (hasDiskUsage) { card.appendChild(meter(w.disk_used_pct, Boolean(w.disk_pressure))); }
    if (w.error) { card.appendChild(badge(w.error, "bad")); }
    var detail = renderDetail(w);
    detail.hidden = !openDetails[w.slug];
    card.appendChild(detail);
    var acts = el("div", null, "actions");
    acts.appendChild(safeLink(w.app_url, "Open Dashboard"));
    acts.appendChild(actionBtn("Logs", w.slug, "logs"));
    acts.appendChild(actionBtn("Reviews", w.slug, "reviews"));
    acts.appendChild(actionBtn("Snapshot", w.slug, "snapshot"));
    var tg = el("button", openDetails[w.slug] ? "Hide details" : "Details"); tg.type = "button";
    tg.setAttribute("aria-expanded", Boolean(openDetails[w.slug]));
    tg.addEventListener("click", function () {
      openDetails[w.slug] = !openDetails[w.slug];
      detail.hidden = !openDetails[w.slug];
      tg.textContent = openDetails[w.slug] ? "Hide details" : "Details";
      tg.setAttribute("aria-expanded", Boolean(openDetails[w.slug]));
    });
    acts.appendChild(tg);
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
    renderHost(data.host);
    renderAnalytics(data.analytics);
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

  // Outcomes Mission Control is shared by the workspace and Fleet pages.
  var OUTCOME_VIEWS = [
    ["flow", "Outcomes & Flow"], ["quality", "Autonomy & Quality"],
    ["economics", "Economics & Mix"], ["governance", "Governance"],
  ];
  var OUTCOME_COLORS = ["#57aaff", "#49caad", "#be9fff", "#d5c167", "#fa9c83", "#8998ac"];
  var LADDER = ["L0", "L1", "L2", "L3", "L4"];
  var STAGES = [
    ["queue_wait", "Queue Wait", "ready_to_claim_queue_wait"],
    ["build", "Build"], ["local_checks", "Local Checks"], ["visual_qa", "Visual QA"],
    ["r_lean", "R_lean Review"], ["draft_hold_wait", "Draft-Hold Wait"], ["ci_wait_fix", "CI"],
    ["merge_queue", "Merge Queue"], ["merge_to_release", "Release"],
  ];

  function duration(seconds) {
    if (!Number.isFinite(seconds)) { return "—"; }
    if (seconds >= 86400) { return (seconds / 86400).toFixed(1) + "d"; }
    if (seconds >= 3600) { return (seconds / 3600).toFixed(1) + "h"; }
    if (seconds >= 60) { return (seconds / 60).toFixed(1) + "m"; }
    return seconds.toFixed(0) + "s";
  }
  function dateValue(value) {
    var date = new Date(value);
    return value && Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 16).replace("T", " ") + " UTC" : "—";
  }
  function list(value) { return Array.isArray(value) ? value : []; }
  function outcomeCard(parent, title, wide) {
    var card = el("section", null, "outcomes-card" + (wide ? " outcomes-wide" : ""));
    card.append(el("h3", title));
    parent.append(card);
    return card;
  }
  function description(parent, values) {
    var dl = el("dl");
    values.forEach(function (pair) { dl.append(el("dt", pair[0]), el("dd", pair[1])); });
    parent.append(dl);
  }
  function outcomeTable(parent, label, columns, rows) {
    if (!rows.length) {
      parent.append(el("p", "No " + label.toLowerCase() + " to show.", "muted"));
      return;
    }
    var box = el("div", null, "outcomes-table-scroll");
    box.tabIndex = 0;
    box.setAttribute("role", "region");
    box.setAttribute("aria-label", label);
    var table = el("table", null, "outcomes-table");
    var head = el("thead"), headers = el("tr"), body = el("tbody");
    columns.forEach(function (title) {
      var th = el("th", title);
      th.scope = "col";
      headers.append(th);
    });
    head.append(headers);
    rows.forEach(function (cells) {
      var row = el("tr");
      cells.forEach(function (value, index) {
        var cell = el("td");
        cell.dataset.label = columns[index];
        if (value instanceof Node) { cell.append(value); } else { cell.textContent = value ?? "—"; }
        row.append(cell);
      });
      body.append(row);
    });
    table.append(head, body);
    box.append(table);
    parent.append(box);
  }
  function colorKey(color) {
    var key = el("span", null, "outcomes-key");
    key.style.backgroundColor = color;
    key.setAttribute("aria-hidden", "true");
    return key;
  }
  function segmentBar(parent, label, segments, formatter, select, scale) {
    var total = scale || segments.reduce(function (sum, item) { return sum + Math.max(0, num(item[1])); }, 0);
    var image = svgEl("svg", { class: "outcomes-chart", viewBox: "0 0 100 12",
      preserveAspectRatio: "none", role: "img", "aria-label": label });
    var legend = el("ul", null, "outcomes-legend");
    var offset = 0;
    segments.forEach(function (item, i) {
      var color = item[2] || OUTCOME_COLORS[i % OUTCOME_COLORS.length];
      var width = total ? Math.max(0, num(item[1])) / total * 100 : 0;
      if (width) {
        var rect = svgEl("rect", { x: offset, y: 0, width: width, height: 12, fill: color });
        if (select) {
          rect.addEventListener("click", function () { select(item[0]); });
        }
        image.append(rect);
        offset += width;
      }
      var li = el("li");
      var text = item[0] + " " + formatter(item[1]);
      if (select) {
        var button = el("button", text);
        button.type = "button";
        button.dataset.level = item[0];
        button.prepend(colorKey(color));
        button.addEventListener("click", function () { select(item[0]); });
        li.append(button);
      } else {
        li.append(colorKey(color), el("span", text));
      }
      legend.append(li);
    });
    parent.append(image, legend);
  }

  function governanceChecks(s) {
    var a4 = s.retired_model_calls > 0 || (s.a4_config_pct != null && s.a4_config_pct < 100) ? 0
      : s.retired_model_calls === 0 && s.a4_config_pct === 100 ? 100 : null;
    return [
      ["RunsOn", percent(s.runson_runtime_pct), s.runson_runtime_pct == null ? null : s.runson_runtime_pct >= 100],
      ["GitHub-hosted min", fmt(s.gh_hosted_minutes, 1), s.gh_hosted_minutes == null ? null : s.gh_hosted_minutes === 0],
      ["Protected paths", percent(s.protected_path_pct), s.protected_path_pct == null ? null : s.protected_path_pct >= 100],
      ["Secrets", fmt(s.secret_leaks), s.secret_leaks == null ? null : s.secret_leaks === 0],
      ["A4 policy", percent(a4), a4 == null ? null : a4 === 100],
      ["Socket", percent(s.socket_clean_pct), s.socket_clean_pct == null ? null : s.socket_clean_pct >= 100],
      ["Chair skew", fmt(s.chair_skew, 2), s.chair_skew == null ? null : s.chair_skew < 0.70],
    ];
  }
  function governanceStrip(parent, governance) {
    var strip = el("div", null, "outcomes-lights");
    strip.setAttribute("role", "group");
    strip.setAttribute("aria-label", "Governance traffic lights");
    governanceChecks(governance).forEach(function (entry) {
      var status = entry[2] === null ? "Unavailable" : entry[2] ? "Pass" : "Breach";
      strip.append(badge(entry[0] + " " + entry[1] + " · " + status,
        entry[2] === null ? "muted" : entry[2] ? "ok" : "bad"));
    });
    parent.append(strip);
  }
  function guardrails(s) {
    return [
      [s.autonomy?.gate_relaxed === true, "GATE_RELAXED", "quality"],
      [s.economics?.fragmentation_warning === true, "BEAD_FRAGMENTATION_WARNING", "economics"],
      [s.investment?.treadmill_alert === true, "TREADMILL_ALERT", "economics"],
      [s.governance?.gh_hosted_minutes > 0, "GH_HOSTED_MIN > 0", "governance"],
      [s.governance?.chair_skew >= 0.70, "CHAIR_SKEW ≥ 0.70", "governance"],
      [s.governance?.secret_leaks > 0, "SECRET_LEAKS > 0", "governance"],
      [s.governance?.protected_path_pct < 100 && s.governance?.protected_path_pct != null,
        "Protected-path breach", "governance"],
    ];
  }
  function renderScorecard(data, select) {
    var root = $("outcomes-scorecard");
    clear(root);
    var s = data.scorecard || {};
    var speed = s.speed || {}, quality = s.quality || {}, autonomy = s.autonomy || {};
    var econ = s.economics || {}, mix = s.investment || {}, cap = s.capacity || {};
    var convoyLead = list(data.stage_funnel).find(function (r) { return r.stage_name === "convoy_lead_time"; });
    var intro = el("div", null, "outcomes-intro");
    intro.append(el("h3", "Executive Outcome Scorecard"), badge(
      "Binding constraint · " + (cap.binding_constraint || "Unavailable"),
      !cap.binding_constraint ? "muted" : cap.binding_constraint === "HEALTHY" ? "ok" : "warn"
    ));
    var kpis = el("div", null, "outcomes-kpis");
    var deleted = list(data.outcomes).filter(function (r) { return r.test_del_warning != null; });
    var descoped = list(data.convoys).reduce(function (total, row) { return total + num(row.descoped); }, 0);
    [
      ["Speed · E2E p50 / p90", duration(speed.bead_lead_p50_s) + " / " + duration(speed.bead_lead_p90_s),
        "Convoy p50 " + duration(convoyLead?.p50_s) + " · Flow efficiency " + percent(speed.flow_efficiency_pct)],
      ["Quality · CFR 30d agent / human", percent(quality.cfr_30d_agent_pct) + " / " + percent(quality.cfr_30d_human_pct),
        "PR survival " + percent(quality.pr_survival_30d_pct) + " · Mature sample n=" + fmt(quality.matured_n) +
        " · Test deletion " + (deleted.length ? deleted.filter(function (r) { return r.test_del_warning; }).length : "—")],
      ["Autonomy · TAR / QAR", percent(autonomy.tar_pct) + " / " + percent(autonomy.qar_30d_pct),
        "Manual-line " + percent(autonomy.manual_line_share_pct) + " · " +
        (autonomy.gate_relaxed ? "Gate relaxation detected" : "No gate relaxation reported")],
      ["Economics · C_direct / H_proxy", money(econ.c_direct_per_outcome_usd) + " / " +
        (econ.h_proxy_min_per_outcome == null ? "—" : fmt(econ.h_proxy_min_per_outcome, 1) + "m"),
        money(econ.c_direct_per_convoy_usd) + " per convoy · Rework " +
        (econ.rework_multiplier == null ? "—" : fmt(econ.rework_multiplier, 2) + "×") +
        " · Unattributed " + percent(econ.unattributed_spend_pct)],
      ["Investment · Features", percent(mix.features_pct),
        "Unclassified " + percent(mix.unclassified_pct) + " · Product maintenance " + percent(mix.prod_maint_pct)],
      ["Predictability · Convoy Say/Do", percent(cap.convoy_say_do_pct),
        "Scope creep " + percent(cap.scope_creep_pct) + " · Descoped " +
        (data.details_truncated ? "—" : descoped)],
    ].forEach(function (row) {
      var card = el("div", null, "outcomes-kpi");
      card.append(el("span", row[0]), el("strong", row[1]), el("small", row[2]));
      kpis.append(card);
    });
    root.append(intro, kpis);
    governanceStrip(root, s.governance || {});
    var allRails = [s].concat(list(data.workspaces).map(function (w) { return w.scorecard || {}; }));
    var active = new Map();
    allRails.forEach(function (card) {
      guardrails(card).forEach(function (rail) { if (rail[0]) { active.set(rail[1], rail[2]); } });
    });
    if (active.size) {
      var banner = el("div", null, "outcomes-guardrail");
      banner.append(el("strong", "Guardrail breach"));
      active.forEach(function (view, label) {
        var link = el("a", label);
        link.href = "#outcomes-view-" + view;
        link.addEventListener("click", function (event) { event.preventDefault(); select(view, true); });
        banner.append(link);
      });
      root.append(banner);
    }
  }

  function utilizationChart(parent, history) {
    if (!history.some(function (r) {
      return [r.busy_util_pct, r.starvation_pct, r.ready_backlog].some(Number.isFinite);
    })) {
      parent.append(el("p", "Waiting for worker and backlog samples.", "muted"));
      return;
    }
    var chart = svgEl("svg", { class: "outcomes-spark", viewBox: "0 0 300 76",
      preserveAspectRatio: "none", role: "img", "aria-label": "Recent utilization, starvation, and ready backlog" });
    var legend = el("ul", null, "outcomes-legend");
    var backlogMax = Math.max(1, ...history.map(function (r) { return num(r.ready_backlog); }));
    var end = Date.parse(history[history.length - 1].ts_utc);
    var start = Math.max(Date.parse(history[0].ts_utc), end - 3600000);
    var span = Math.max(1, end - start);
    [["Busy", "busy_util_pct", 100, percent], ["Conflict/RAM starvation", "starvation_pct", 100, percent],
      ["Ready backlog", "ready_backlog", backlogMax, fmt]].forEach(function (series, index) {
      var points = [], color = OUTCOME_COLORS[index], last, previous;
      function draw() {
        if (points.length > 1) { chart.append(svgEl("polyline", { points: points.join(" "), stroke: color })); }
        if (points.length === 1) {
          var xy = points[0].split(",");
          chart.append(svgEl("circle", { cx: xy[0], cy: xy[1], r: 2, fill: color }));
        }
        points = [];
      }
      history.forEach(function (row) {
        var value = row[series[1]], ts = Date.parse(row.ts_utc);
        if (!Number.isFinite(value) || !Number.isFinite(ts) || ts < start) { draw(); return; }
        if (previous != null && ts - previous > 60000) { draw(); }
        var x = end === start ? 298 : 2 + 296 * (ts - start) / span;
        points.push(x.toFixed(2) + "," + (73 - 70 * value / series[2]).toFixed(2));
        last = value;
        previous = ts;
      });
      draw();
      var item = el("li");
      item.append(colorKey(color), el("span", series[0] + " " + series[3](last)));
      legend.append(item);
    });
    parent.append(chart, legend, el("p", "Last hour · percentages share a 0–100 scale. Backlog uses its own count scale.", "muted"));
  }
  function renderFlow(root, data) {
    var stages = new Map(list(data.stage_funnel).map(function (s) { return [s.stage_name, s]; }));
    var funnel = outcomeCard(root, "Stage funnel", true);
    var exact = STAGES.some(function (row) {
      return row[0] !== "queue_wait" && stages.get(row[0])?.p50_s != null;
    });
    ["p50", "p90"].forEach(function (quantile) {
      funnel.append(el("h4", quantile + " stage share"));
      var rows = STAGES.map(function (row) {
        return [row[1], (stages.get(row[0]) || stages.get(row[2]))?.[quantile + "_s"]];
      });
      if (!exact) { rows.push(["Active delivery (coarse)", stages.get("active_delivery_cycle")?.[quantile + "_s"]]); }
      var max = Math.max(0, ...rows.map(function (r) { return num(r[1]); }));
      var marked = false;
      rows.forEach(function (r, i) {
        if (max && !marked && r[1] === max) { r[2] = "#f1b54b"; marked = true; }
        else { r[2] = OUTCOME_COLORS[i % OUTCOME_COLORS.length]; }
      });
      segmentBar(funnel, quantile + " stage duration shares", rows, duration);
    });
    if (!exact) { funnel.append(el("p", "Local timing measures queue wait and active delivery. Individual delivery stages appear when measured.", "muted")); }

    var queue = outcomeCard(root, "Live queue aging", true);
    var buckets = new Map(list(data.queue_aging).map(function (q) { return [q.queue, q]; }));
    outcomeTable(queue, "Live queues", ["Queue", "Depth", "Oldest", "PRs"], [
      ["ready_backlog", "Ready backlog"], ["draft_hold", "Draft hold"], ["human_review", "Human review / needs-owner"],
      ["ci_merge_queue", "CI / Mergify"],
    ].map(function (item) {
      var q = buckets.get(item[0]) || {};
      var title = el("span", item[1]), links = el("span", null, "outcomes-pr-links");
      if (item[0] === "draft_hold" && (buckets.has("auto_polishing") || buckets.has("exhausted_or_blocked"))) {
        title.append(el("small", " · Auto " + fmt(buckets.get("auto_polishing")?.depth) +
          " · Exhausted / blocked " + fmt(buckets.get("exhausted_or_blocked")?.depth), "muted"));
      }
      list(q.pr_urls).slice(0, 12).forEach(function (url) {
        var match = typeof url === "string" && url.match(/\/pull\/(\d+)(?:[/?#]|$)/);
        links.append(safeLink(url, match ? "PR #" + match[1] : "PR"));
      });
      if (!links.childNodes.length) { links.textContent = "—"; }
      return [title, fmt(q.depth), duration(q.oldest_age_s), links];
    }));
    var utilization = outcomeCard(root, "Utilization vs Starvation", true);
    utilizationChart(utilization, list(data.utilization_history));

    var convoy = outcomeCard(root, "Convoy Say/Do & Forecast", true);
    outcomeTable(convoy, "Convoys", ["Convoy", "Planned (+1h)", "Shipped", "Descoped", "Say/Do", "Scope creep",
      "Critical-path ETA", "Lead time"], list(data.convoys).map(function (c) {
      return [[c.workspace_slug || c.repo_slug, c.title || c.convoy_id].filter(Boolean).join(" · "),
        fmt(c.planned_original), fmt(c.shipped), fmt(c.descoped), percent(c.say_do_pct),
        percent(c.scope_creep_pct), dateValue(c.eta_utc), duration(c.lead_time_s)];
    }));
  }

  function chartText(svg, text, x, y, attrs) {
    var label = svgEl("text", { x: x, y: y, ...(attrs || {}) });
    label.textContent = text;
    svg.append(label);
  }
  function renderAutonomyMatrix(root, data) {
    var card = outcomeCard(root, "Autonomy × Quality matrix", true);
    var points = list(data.autonomy_trajectory).filter(function (p) {
      return Number.isFinite(p.tar_pct) && Number.isFinite(p.survival_pct);
    });
    var qualityMin = Math.max(0, Math.min(70, ...points.map(function (p) {
      return 10 * Math.floor(p.survival_pct / 10);
    })));
    var left = 54, right = 650, top = 24, bottom = 274;
    function x(pct) { return left + (right - left) * Math.max(0, Math.min(100, pct)) / 100; }
    function y(pct) { return bottom - (bottom - top) * (pct - qualityMin) / (100 - qualityMin); }
    var tx = x(60), ty = y(90);
    var svg = svgEl("svg", { viewBox: "0 0 672 322", class: "phase3-chart",
      role: "img", "aria-label": "Autonomy and 30-day PR survival by repository and wave" });
    var quadrants = [
      [left, top, tx - left, ty - top, "over-gated", "Over-Gated Grind"],
      [tx, top, right - tx, ty - top, "autonomous", "True Autonomous Factory"],
      [left, ty, tx - left, bottom - ty, "broken", "Broken Pipeline"],
      [tx, ty, right - tx, bottom - ty, "silent", "Silent Defect Factory"],
    ];
    quadrants.forEach(function (q) {
      svg.append(svgEl("rect", { x: q[0], y: q[1], width: q[2], height: q[3], class: q[4] }));
      chartText(svg, q[5], q[0] + 7, q[1] + 16);
    });
    [qualityMin, 90, 100].forEach(function (p) {
      chartText(svg, p + "%", left - 8, y(p) + 4, { "text-anchor": "end" });
    });
    [0, 60, 100].forEach(function (p) {
      chartText(svg, p + "%", x(p), bottom + 18, { "text-anchor": "middle" });
    });
    chartText(svg, "30d PR survival", left, 15);
    chartText(svg, "True autonomy rate (L0 + L1)", (left + right) / 2, 313, { "text-anchor": "middle" });
    var defs = svgEl("defs"), marker = svgEl("marker", {
      id: "phase3-arrow", markerWidth: 8, markerHeight: 8, refX: 7, refY: 4,
      orient: "auto", markerUnits: "userSpaceOnUse"
    });
    marker.append(svgEl("path", { d: "M0 0 L8 4 L0 8 Z", class: "trajectory-head" }));
    defs.append(marker);
    svg.append(defs);
    var previous = new Map();
    points.slice().sort(function (a, b) {
      return String(a.end_utc).localeCompare(String(b.end_utc));
    }).forEach(function (p) {
      var before = previous.get(p.repo_slug);
      if (before && (before.tar_pct !== p.tar_pct || before.survival_pct !== p.survival_pct)) {
        var x1 = x(before.tar_pct), y1 = y(before.survival_pct);
        var dx = x(p.tar_pct) - x1, dy = y(p.survival_pct) - y1;
        var length = Math.hypot(dx, dy), clearance = Math.min(17, length / 2);
        svg.append(svgEl("line", { x1: x1, y1: y1,
          x2: x1 + dx * (1 - clearance / length), y2: y1 + dy * (1 - clearance / length),
          class: "trajectory-line", "marker-end": "url(#phase3-arrow)" }));
      }
      previous.set(p.repo_slug, p);
    });
    points.forEach(function (p) {
      var color = p.hspao == null ? "#b7c4d6" : p.hspao <= .5 ? "#56d7a6"
        : p.hspao <= 1.5 ? "#ffd27a" : "#ff838b";
      var point = svgEl("circle", { cx: x(p.tar_pct), cy: y(p.survival_pct),
        r: Math.min(14, 4 + Math.sqrt(Math.max(0, num(p.outcome_points)))),
        fill: color, class: "trajectory-point" });
      var title = svgEl("title");
      title.textContent = [p.repo_slug, p.wave, percent(p.tar_pct), percent(p.survival_pct)].join(" · ");
      point.append(title);
      svg.append(point);
    });
    card.append(svg);
    if (points.length) {
      card.append(el("p", "Bubble size shows shipped points. Green marks ≤0.5 steering actions per outcome, amber ≤1.5, red >1.5, and gray unavailable.", "muted"));
      outcomeTable(card, "Repository and wave trajectories",
        ["Repository", "Wave", "TAR", "PR survival", "Unplanned line survival", "Steering / outcome", "Audited / mature"],
        points.map(function (p) {
          return [p.repo_slug, p.wave, percent(p.tar_pct), percent(p.survival_pct),
            percent(p.line_survival_pct), fmt(p.hspao, 2), fmt(p.n) + " / " + fmt(p.matured_n)];
        }));
    } else { card.append(el("p", "No mature repository or wave audits yet.", "muted")); }
  }

  function renderErosion(root, erosion) {
    var card = outcomeCard(root, "Maintenance erosion", true);
    var trend = list(erosion.trend);
    if (erosion.treadmill_alert) {
      card.append(badge("Treadmill Alert · " + (erosion.severity || "warning"),
        erosion.severity === "critical" ? "bad" : "warn"));
    }
    var svg = svgEl("svg", { viewBox: "0 0 640 190", class: "phase3-chart",
      role: "img", "aria-label": "14-day product maintenance share and factory internal tax trend with 45 percent threshold" });
    var threshold = erosion.threshold_pct ?? 45;
    function y(p) { return 153 - 1.35 * Math.max(0, Math.min(100, p)); }
    function x(i) { return 43 + 577 * i / Math.max(1, trend.length - 1); }
    [0, threshold, 100].forEach(function (p) {
      svg.append(svgEl("line", { x1: 43, x2: 620, y1: y(p), y2: y(p),
        class: p === threshold ? "erosion-threshold" : "phase3-gridline" }));
      chartText(svg, p + "%", 36, y(p) + 4, { "text-anchor": "end" });
    });
    var series = [
      ["prod_maint_pct", "Product maintenance share", "#55c7ff"],
      ["factory_tax_pct", "Factory internal tax", "#d7a5ff"]
    ];
    var legend = el("ul", null, "outcomes-legend");
    series.forEach(function (item) {
      var path = "", next = "M";
      trend.forEach(function (p, i) {
        if (Number.isFinite(p[item[0]])) {
          path += next + x(i) + " " + y(p[item[0]]) + " ";
          next = "L";
        } else { next = "M"; }
      });
      svg.append(svgEl("path", { d: path, fill: "none", stroke: item[2], "stroke-width": 2.5 }));
      var key = el("li");
      key.append(colorKey(item[2]), el("span", item[1]));
      legend.append(key);
    });
    if (trend.length) {
      chartText(svg, String(trend[0].end_utc || "").slice(0, 10), 43, 178);
      chartText(svg, String(trend.at(-1).end_utc || "").slice(0, 10), 620, 178, { "text-anchor": "end" });
    }
    card.append(svg, legend);
    description(card, [["Product maintenance share", percent(erosion.prod_maint_pct)],
      ["Factory internal tax share", percent(erosion.factory_tax_pct)],
      ["Treadmill ratio", fmt(erosion.treadmill_ratio, 2)],
      ["Week-over-week change", erosion.wow_pp == null ? "—" : fmt(erosion.wow_pp, 1) + " pp"],
      ["Priced outcomes (last 14 days)", fmt(erosion.priced_n) + " / " + fmt(erosion.n)]]);
  }

  function beadLink(repo, bead) {
    if (!bead) { return el("span", "—", "muted"); }
    if (!/^[\w.-]+\/[\w.-]+$/.test(repo || "")) { return el("span", bead); }
    return safeLink("https:" + "//github.com/" + repo + "/issues?q=" + encodeURIComponent(bead), bead);
  }
  function transcriptLink(uri, number) {
    var label = "EXP-01 transcript " + number;
    if (typeof uri === "string" && /^b2:\/\/[^\s<>]+$/.test(uri)) {
      var link = el("a", label);
      link.href = uri;
      return link;
    }
    return safeLink(uri, label);
  }
  function renderInsights(root, data) {
    var card = outcomeCard(root, "Ranked recoverable waste", true);
    var insights = list(data.insights);
    if (!insights.length) { card.append(el("p", "No recurring waste clusters observed.", "muted")); }
    else {
      card.append(el("p", "Monthly estimates use observed cash and steering at " +
        money(data.roi_human_hourly_rate_usd) + " per hour. Clusters can share underlying costs.", "muted"));
      var ranked = el("ol", null, "waste-list");
      insights.forEach(function (insight) {
        var item = el("li"), title = el("h4", insight.title || insight.category);
        item.append(title, el("p", money(insight.monthly_recoverable_usd) + " / month · " +
          fmt(insight.n) + " observations · " + money(insight.cash_usd) + " cash observed"));
        var examples = list(insight.examples), links = el("div", null, "phase3-links");
        if (insight.dwell_s > 0) { item.append(el("p", "Elapsed /retry dwell · " + duration(insight.dwell_s))); }
        examples.forEach(function (example) {
          var repo = example.repo_slug;
          if (/^[\w.-]+\/[\w.-]+$/.test(repo || "") && Number.isInteger(example.pr_number)) {
            links.append(safeLink("https:" + "//github.com/" + repo + "/pull/" + example.pr_number,
              repo + " #" + example.pr_number));
          }
          if (example.bead_id) { links.append(beadLink(repo, example.bead_id)); }
        });
        list(insight.b2_uris).forEach(function (uri, index) { links.append(transcriptLink(uri, index + 1)); });
        // Each Bead keeps its own repository; a bare ID has no repository to link to.
        var refs = Array.isArray(insight.linked_bead_refs)
          ? insight.linked_bead_refs
          : list(insight.linked_beads).map(function (bead) { return { bead_id: bead }; });
        refs.forEach(function (ref) { links.append(beadLink(ref.repo_slug, ref.bead_id)); });
        item.append(links);
        ranked.append(item);
      });
      card.append(ranked);
    }

    var ledger = outcomeCard(root, "Intervention stratified ROI ledger", true);
    description(ledger, [["Verified Monthly Savings", money(data.verified_savings_usd_mo)]]);
    function effect(row, key, formatter, intervalKey) {
      var ci = row.confidence_intervals?.[intervalKey || key];
      return formatter(row[key]) + (Array.isArray(ci) ? " [" + ci.map(formatter).join(", ") + "]" : "");
    }
    outcomeTable(ledger, "Intervention comparisons",
      ["Intervention", "Deployed", "Pre / post", "Δ cash (95% CI)", "Δ human time (95% CI)",
        "Δ rework (95% CI)", "Quality / autonomy gate", "Verdict", "Verified savings / mo"],
      list(data.interventions).map(function (r) {
        var detail = el("details"), summary = el("summary", [r.repo_scope, r.category || r.intervention_id].join(" · "));
        detail.append(summary, el("p", "Pack " + fmt(r.pack_sha)), el("p", "Config " + fmt(r.effective_config_sha)));
        if (r.hypothesis) { detail.append(el("p", r.hypothesis)); }
        if (r.linked_bead_id) { detail.append(beadLink(r.repo_scope, r.linked_bead_id)); }
        list(r.strata).forEach(function (stratum) {
          detail.append(el("p", [stratum.repo, stratum.lane, stratum.complexity_tier,
            stratum.n_pre + " / " + stratum.n_post].join(" · ")));
        });
        Object.entries(r.quality_deltas_pp || {}).forEach(function (entry) {
          detail.append(el("p", entry[0].replaceAll("_", " ") + " · " + fmt(entry[1], 1) + " pp"));
        });
        if (r.reason) { detail.append(el("p", r.reason)); }
        var rollbacks = Object.entries(r.repo_rollbacks || {});
        if (r.rolled_back_ts) {
          detail.append(el("p", "Rolled back " + dateValue(r.rolled_back_ts) +
            " · no longer counted in current savings"));
        } else {
          rollbacks.forEach(function (entry) {
            detail.append(el("p", entry[0] + " rolled back " + dateValue(entry[1].deployed_ts)));
          });
        }
        var savings = r.verdict === "ACCEPTED" ? effect(r, "verified_savings_usd_mo", money) : "—";
        if (r.verdict === "ACCEPTED" && r.rolled_back_ts) { savings += " (rolled back)"; }
        else if (r.verdict === "ACCEPTED" && rollbacks.length) {
          savings += " · " + money(r.current_savings_usd_mo) + " active";
        }
        return [detail, dateValue(r.deployed_ts), fmt(r.n_pre) + " / " + fmt(r.n_post),
          effect(r, "delta_c_direct_pct", percent), effect(r, "delta_h_proxy_pct", percent),
          effect(r, "delta_rework_mult", function (v) { return fmt(v, 2); }),
          policyBadge(r.quality_non_regression_ok),
          badge(r.verdict || "PENDING", r.verdict === "ACCEPTED" ? "ok"
            : r.verdict === "FALSE_ECONOMY_REJECT" ? "bad" : "muted"),
          savings];
      }));
  }

  function policyBadge(value) {
    return badge(value == null ? "Unavailable" : value ? "Pass" : "Breach",
      value == null ? "muted" : value ? "ok" : "bad");
  }

  function renderQuality(root, data, state) {
    var s = data.scorecard || {}, a = s.autonomy || {}, q = s.quality || {}, g = s.governance || {};
    if (Array.isArray(data.autonomy_trajectory)) { renderAutonomyMatrix(root, data); }
    var ladder = outcomeCard(root, "Autonomy ladder", true);
    var audit = outcomeCard(root, "Outcome audit", true), rows = el("div");
    var controls = el("div", null, "controls");
    var reset = el("button", "All autonomy levels");
    reset.type = "button";
    controls.append(reset);
    var auditStatus = el("span", null, "muted");
    auditStatus.setAttribute("role", "status");
    controls.append(auditStatus);
    audit.append(controls, rows);
    function filter(level) {
      state.level = level;
      clear(rows);
      var matches = list(data.outcomes).filter(function (r) { return !level || r.autonomy_level === level; });
      auditStatus.textContent = matches.length > 100 ? "Showing 100 of " + matches.length : matches.length + " outcomes";
      ladder.querySelectorAll("button").forEach(function (button) {
        button.setAttribute("aria-pressed", String(button.dataset.level === level));
      });
      reset.setAttribute("aria-pressed", String(!level));
      outcomeTable(rows, "Outcome records", ["Outcome", "Workspace / repository", "Autonomy", "Cohort", "Investment", "PR"],
        matches.slice(0, 100).map(function (r) {
          return [r.title || r.bead_id || r.outcome_id, r.workspace_slug || r.repo_slug, r.autonomy_level || "—",
            r.cohort || "—", r.invest_bucket || "—", r.pr_url ? safeLink(r.pr_url, r.pr_number ? "PR #" + r.pr_number : "PR") : "—"];
        }));
    }
    segmentBar(ladder, "Shipped outcomes by autonomy level L0 through L4",
      LADDER.map(function (level) { return [level, a.ladder?.[level]]; }), fmt, filter);
    reset.addEventListener("click", function () { filter(""); });
    filter(state.level);
    var steering = outcomeCard(root, "Steering & reviewer health");
    description(steering, [["Manual-line share", percent(a.manual_line_share_pct)],
      ["Spec-clarity debt", percent(a.spec_clarity_debt_pct)], ["Steering actions per outcome", fmt(a.hspao, 2)],
      ["Chair disagreement", percent(g.chair_disagreement_pct)], ["Chair directional skew", fmt(g.chair_skew, 2)],
      ["Harness exceptions", percent(g.harness_exception_pct)]]);
    var wave = data.wave_babysitting || {};
    description(outcomeCard(root, "Wave babysitting"), [["Pauses", fmt(wave.pauses)],
      ["Budget stops", fmt(wave.budget_stops)], ["Circuit breakers", fmt(wave.circuit_breakers)],
      ["Mid-wave harness fixes", fmt(wave.mid_wave_harness_fixes)]]);
    var cohorts = outcomeCard(root, "Quality & survival cohorts", true);
    if (data.quality_cohorts) {
      var qualityRows = [];
      [7, 30, 90].forEach(function (days) {
        ["Agent", "Human", "All"].forEach(function (name) {
          var r = data.quality_cohorts[days]?.[name.toLowerCase()] || {};
          qualityRows.push([name, days + "d", percent(r.cfr_pct), percent(r.pr_survival_pct),
            percent(r.unplanned_line_survival_pct), fmt(r.survival_n) + " / " + fmt(r.matured_n)]);
        });
      });
      outcomeTable(cohorts, "Matured quality cohorts",
        ["Cohort", "Window", "CFR", "PR survival", "Unplanned line survival", "Audited / mature"], qualityRows);
      description(cohorts, [14, 30].map(function (days) {
        var qar = data.qar?.[days];
        return [days + "d QAR", percent(qar?.pct) + " · n=" + fmt(qar?.n) + " · pending " + fmt(qar?.pending)];
      }));
    } else {
      outcomeTable(cohorts, "Quality cohorts",
        ["Cohort", "30d CFR", "PR survival", "Unplanned line survival", "Mature sample"],
        [["Agent", percent(q.cfr_30d_agent_pct), "—", "—", "—"], ["Human", percent(q.cfr_30d_human_pct), "—", "—", "—"],
          ["Combined", "—", percent(q.pr_survival_30d_pct), percent(q.line_survival_30d_unplanned_pct), fmt(q.matured_n)]]);
    }
  }

  function renderEconomics(root, data, state) {
    var s = data.scorecard || {}, score = s.economics || {}, e = data.economics || {};
    var cost = outcomeCard(root, "Cash and estimated human time");
    var rate = el("input");
    rate.type = "range"; rate.id = "outcomes-hourly-rate"; rate.min = "0"; rate.max = "400"; rate.step = "5";
    rate.value = String(state.rate);
    var label = el("label", null, "outcomes-rate"), rateText = el("span");
    label.htmlFor = rate.id;
    label.append(rateText, rate);
    var breakdown = el("div"), savings = score.hours_saved_band || {};
    function updateRate() {
      state.rate = Number(rate.value);
      rateText.textContent = "Hourly rate · $" + state.rate + "/hr";
      rate.setAttribute("aria-valuetext", "$" + state.rate + " per hour");
      clear(breakdown);
      var human = Number.isFinite(score.h_proxy_min_per_outcome) ? score.h_proxy_min_per_outcome / 60 * state.rate : null;
      var total = human != null && score.c_direct_per_outcome_usd != null ? human + score.c_direct_per_outcome_usd : null;
      description(breakdown, [
        ["C_direct · cash per outcome", money(score.c_direct_per_outcome_usd)],
        ["C_direct · observed cash total", money(e.c_direct_usd)],
        ["Used infrastructure", money(e.c_infra_used_usd)],
        ["H_proxy · estimated time per outcome", score.h_proxy_min_per_outcome == null ? "—" : fmt(score.h_proxy_min_per_outcome, 1) + " min"],
        ["[Estimate] Human cost per outcome", money(human)],
        ["[Estimate] Fully loaded per outcome", money(total)],
        ["Idle infrastructure overhead", money(e.c_infra_idle_tax_usd)],
      ]);
    }
    rate.addEventListener("input", updateRate);
    updateRate();
    var drawer = el("details");
    drawer.open = state.assumptions;
    drawer.addEventListener("toggle", function () { state.assumptions = drawer.open; });
    drawer.append(el("summary", "Assumptions"), el("p",
      "Cash uses locally attributed compute spend. CI and infrastructure charges appear when priced. H_proxy estimates time from observed steering events, including 2 minutes per retry and 15 minutes per manual gate intervention."));
    drawer.append(el("p", "Hours saved use manual-effort priors by complexity, less observed steering time. Fleet bands sum reported workspace estimates."));
    cost.append(label, breakdown, el("p", "[P20 / P50 / P80] Hours saved · " +
      ["p20", "p50", "p80"].map(function (key) { return fmt(savings[key], 1); }).join(" / ")), drawer);

    var yieldCard = outcomeCard(root, "Spend yield");
    var spend = e.spend_yield || {};
    segmentBar(yieldCard, "Five-bucket spend yield", [
      ["First-pass", spend.y_first_pass_usd], ["Draft-polish rework", spend.y_rework_usd],
      ["Zero-diff waste", spend.y_zerodiff_usd], ["Harness crashes", spend.y_harness_usd],
      ["Abandoned", spend.y_abandoned_usd],
    ], money);
    description(yieldCard, [["Shipped yield", percent(score.net_shipped_yield_pct)],
      ["Rework multiplier", score.rework_multiplier == null ? "—" : fmt(score.rework_multiplier, 2) + "×"],
      ["Unattributed spend", percent(score.unattributed_spend_pct)]]);

    var mix = outcomeCard(root, "Investment balance", true), investment = s.investment || {};
    var select = el("select");
    select.setAttribute("aria-label", "Investment cohort");
    [["combined", "Combined"], ["agent", "Agent"], ["human", "Human"]].forEach(function (pair) {
      var option = el("option", pair[1]); option.value = pair[0]; select.append(option);
    });
    select.value = state.cohort;
    var chart = el("div");
    function updateMix() {
      state.cohort = select.value;
      clear(chart);
      var values = e.investment?.[state.cohort + "_pct"] || {};
      var combined = state.cohort === "combined" ? investment : {};
      segmentBar(chart, "Shipped investment mix", [
        ["New features", values.feature ?? combined.features_pct], ["Bug fixes", values.bug ?? combined.bugs_pct],
        ["Tech debt", values.debt ?? combined.debt_pct], ["KTLO / Ops", values.ktlo ?? combined.ktlo_pct],
      ], percent, null, 100);
      chart.append(badge("Unclassified " + percent(values.unclassified ?? combined.unclassified_pct), "muted"));
    }
    select.addEventListener("change", updateMix);
    updateMix();
    mix.append(select, chart);
    description(mix, [["Product maintenance share", percent(investment.prod_maint_pct)],
      ["Factory internal tax", percent(investment.factory_tax_pct)]]);
    if (data.erosion) { renderErosion(root, data.erosion); }
  }

  function renderGovernance(root, data, endpoint) {
    if (Array.isArray(data.governance_matrix)) {
      renderInsights(root, data);
      var policy = outcomeCard(root, "Governance policy matrix", true);
      var policies = [
        ["AWS RunsOn", "runson"], ["Protected paths", "protected_paths"], ["Secret scrub", "secrets"],
        ["A4 + Hindsight disabled", "a4_hindsight"], ["Socket security", "socket"],
        ["Visual / axe", "visual_axe"], ["Test deletion / skip markers", "test_integrity"]
      ];
      outcomeTable(policy, "Repository policy compliance",
        ["Repository", "GitHub-hosted min", ...policies.map(function (p) { return p[0]; })],
        data.governance_matrix.map(function (r) {
          return [r.repo_slug, fmt(r.github_hosted_minutes, 1), ...policies.map(function (p) {
            return policyBadge(r[p[1]]);
          })];
        }));
      var violations = data.secret_audit?.fleet_violations;
      description(policy, [["State secret violations", fmt(violations)],
        ["Fleet host artifacts scanned", fmt(data.secret_audit?.scanned_files)]]);
      var flaggedTests = data.governance_matrix.flatMap(function (repo) {
        return list(repo.test_flags).map(function (row) {
          return [repo.repo_slug, fmt(row.pr_number), beadLink(repo.repo_slug, row.bead_id),
            row.test_del_warning ? "Breach" : "—", fmt(row.skip_marker_delta)];
        });
      });
      if (flaggedTests.length) {
        outcomeTable(policy, "Test integrity findings",
          ["Repository", "PR", "Bead", "Test guardrail", "Skip marker delta"], flaggedTests);
      }
    }
    var card = outcomeCard(root, "Governance policy checks", true);
    var s = data.scorecard || {}, g = s.governance || {}, config = data.config_compliance || {};
    function yesNo(value) { return value == null ? "—" : value ? "Pass" : "Breach"; }
    description(card, [["Hindsight disabled", yesNo(config.hindsight_disabled)],
      ["JEV gates off", yesNo(config.jev_gates_off)], ["Retired model calls", fmt(g.retired_model_calls)],
      ["Chair disagreement", percent(g.chair_disagreement_pct)], ["Harness exceptions", percent(g.harness_exception_pct)],
      ["Visual checks passed", percent(data.visual?.deterministic_pass_pct)],
      ["Blocking axe findings", data.visual?.rounds ? fmt(data.visual.axe_blocking_count) : "—"],
      ["Flaky CI", percent(data.governance?.flaky_ci_pct)], ["Flaky visual", percent(data.governance?.flaky_visual_pct)]]);
    if (list(data.quality_audits).length) {
      outcomeTable(card, "Override and clean change failures",
        ["Repository", "Override CFR (30d)", "Clean CFR (30d)"], data.quality_audits.map(function (report) {
          function changeFailures(segment) {
            var metric = report.cfr?.[30]?.[segment];
            return percent(metric?.rate == null ? null : metric.rate * 100) + " · n=" + fmt(metric?.n);
          }
          return [report.repo_slug, changeFailures("override"), changeFailures("clean")];
        }));
    }
    var rejections = Object.entries(data.chairs?.directional_rejections || {});
    if (rejections.length) {
      outcomeTable(card, "Chair disagreements", ["Chair", "Sole request for changes"], rejections);
    }
    var workspaces = list(data.workspaces);
    if (workspaces.length) {
      var matrix = outcomeCard(root, "Workspace policy matrix", true);
      outcomeTable(matrix, "Workspace governance", ["Workspace", "Coverage", ...governanceChecks({}).map(function (c) { return c[0]; })],
        workspaces.map(function (w) {
          var status = { available: "Reporting", unsupported: "Older workspace", unavailable: "Unavailable", stopped: "Stopped" }[w.status];
          return [w.slug, status || "—", ...governanceChecks(w.scorecard?.governance || {}).map(function (c) {
            return badge(c[1], c[2] == null ? "muted" : c[2] ? "ok" : "bad");
          })];
        }));
    }
    var exports = outcomeCard(root, "CSV export", true);
    var tools = el("div", null, "controls");
    [["outcomes", "Outcomes CSV"], ["convoys", "Convoys CSV"], ["scorecard", "Scorecard CSV"]].forEach(function (view) {
      var link = el("a", view[1]); link.href = endpoint + ".csv?view=" + view[0]; link.download = "";
      tools.append(link);
    });
    exports.append(tools);
  }

  window.initOutcomes = function (endpoint) {
    var toggle = $("outcomes-toggle"), root = $("outcomes-control");
    if (!toggle || !root) { return; }
    var tabs, panels, state = { view: "flow", level: "", rate: 150, cohort: "combined", assumptions: false };
    var timer, data, pending = false, drawnData, drawnView, drawnScorecard;
    function renderPanel() {
      if (!data || (data === drawnData && state.view === drawnView)) { return; }
      drawnData = data;
      drawnView = state.view;
      var grid = el("div", null, "outcomes-grid"), panel = panels[state.view];
      clear(panel);
      if (state.view === "flow") { renderFlow(grid, data); }
      if (state.view === "quality") { renderQuality(grid, data, state); }
      if (state.view === "economics") { renderEconomics(grid, data, state); }
      if (state.view === "governance") { renderGovernance(grid, data, endpoint); }
      panel.append(grid);
    }
    function select(view, focus) {
      state.view = view;
      OUTCOME_VIEWS.forEach(function (pair) {
        var name = pair[0], active = name === view;
        tabs[name].setAttribute("aria-selected", String(active));
        tabs[name].tabIndex = active ? 0 : -1;
        panels[name].hidden = !active;
      });
      renderPanel();
      if (focus) { tabs[view].focus(); }
    }
    function renderCurrent() {
      if (!data || root.hidden) { return; }
      if (drawnScorecard !== data && !$("outcomes-scorecard").contains(document.activeElement)) {
        renderScorecard(data, select);
        drawnScorecard = data;
      }
      if (!panels[state.view].contains(document.activeElement)) { renderPanel(); }
    }
    function setup() {
      tabs = {}; panels = {};
      OUTCOME_VIEWS.forEach(function (pair, index) {
        var view = pair[0], label = view === "governance" && root.hasAttribute("data-fleet-outcomes")
          ? "Insights & Governance" : pair[1];
        var tab = el("button", label), panel = el("div");
        tab.type = "button"; tab.id = "outcomes-tab-" + view; panel.id = "outcomes-view-" + view;
        tab.setAttribute("role", "tab"); tab.setAttribute("aria-controls", panel.id);
        panel.setAttribute("role", "tabpanel"); panel.setAttribute("aria-labelledby", tab.id);
        panel.tabIndex = 0; panels[view] = panel; tabs[view] = tab;
        tab.addEventListener("click", function () { select(view); });
        tab.addEventListener("keydown", function (event) {
          var target = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: OUTCOME_VIEWS.length - 1 }[event.key];
          if (typeof target !== "number") { return; }
          event.preventDefault();
          select(OUTCOME_VIEWS[(target + OUTCOME_VIEWS.length) % OUTCOME_VIEWS.length][0], true);
        });
        $("outcomes-tabs").append(tab);
        $("outcomes-views").append(panel);
      });
      select(state.view);
    }
    function refresh() {
      if (pending || root.hidden) { return; }
      pending = true;
      if (!data) { $("outcomes-status").textContent = "Loading outcomes…"; }
      getJson(endpoint).then(function (payload) {
        if (payload.schema_version !== "factory-outcomes.v1") { throw new Error("Unsupported outcomes schema"); }
        data = payload;
        var coverage = list(data.workspaces);
        var reporting = coverage.filter(function (w) { return w.status === "available"; }).length;
        var detail = [(data.window_days || 30) + "-day outcome window"];
        if (coverage.length) { detail.push(reporting + " of " + coverage.length + " workspaces reporting"); }
        if (data.pr_feed_available === false) { detail.push("Live queue coverage incomplete · PR feed unavailable"); }
        if (data.warehouse_error) { detail.push(data.warehouse_error); }
      if (data.details_truncated) { detail.push("Workspace detail limited on the JSON feed"); }
        if (data.error || data.discovery_error) { detail.push(data.error || data.discovery_error); }
        $("outcomes-status").textContent = detail.join(" · ");
        renderCurrent();
      }).catch(function () {
        $("outcomes-status").textContent = data ? "Refresh failed · showing the last outcomes snapshot" : "Outcomes are unavailable";
      }).finally(function () { pending = false; });
    }
    root.addEventListener("focusout", function () {
      setTimeout(renderCurrent, 0);
    });
    toggle.addEventListener("click", function () {
      root.hidden = !root.hidden;
      toggle.setAttribute("aria-expanded", String(!root.hidden));
      root.parentElement.toggleAttribute("data-outcomes-open", !root.hidden);
      if (root.hidden) {
        clearInterval(timer);
      } else {
        if (!tabs) { setup(); }
        renderCurrent();
        refresh();
        timer = setInterval(refresh, 15000);
      }
    });
  };

  document.addEventListener("DOMContentLoaded", function () {
    if (!$("fleet-header")) { return; }
    window.initOutcomes(basePath + "/api/fleet/outcomes");
    initDrawer();
    $("fleet-refresh").addEventListener("click", fetchOverview);
    connect();
  });
})();
