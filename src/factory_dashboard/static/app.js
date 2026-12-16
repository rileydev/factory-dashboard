(function () {
  "use strict";
  var ph = window.__BASE_PATH__;
  var m = window.location.pathname.match(/^(\/@[^/]+\/[^/]+\/apps\/[^/]+)(?:\/|$)/);
  var basePath = (ph && ph !== "{{BASE_PATH}}") ? String(ph).replace(/\/+$/, "") : (m?.[1] ?? "");
  var MAX_LOG_LINES = 500;

  function $(id) { return document.getElementById(id); }
  function el(tag, text, cls) {
    var e = document.createElement(tag);
    if (text !== undefined && text !== null) { e.textContent = String(text); }
    if (cls) { e.className = cls; }
    return e;
  }
  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }
  function fmt(v, d) {
    if (v === null || v === undefined || v === "") { return "—"; }
    if (typeof v === "number") { return Number.isInteger(v) && !d ? String(v) : v.toFixed(d === undefined ? 1 : d); }
    return String(v);
  }
  function badge(text, cls) { return el("span", text, "badge " + (cls || "")); }
  function safeUrl(u) { return typeof u === "string" && /^https:\/\//.test(u) ? u : ""; }
  function linkCell(url, label) {
    var u = safeUrl(url);
    if (!u) { return el("span", label || "—"); }
    var a = el("a", label || u);
    a.href = u; a.target = "_blank"; a.rel = "noopener noreferrer";
    return a;
  }
  function table(cols, rows) {
    var t = el("table"), thead = el("thead"), hr = el("tr"), tb = el("tbody");
    cols.forEach(function (c) { hr.appendChild(el("th", c.label)); });
    thead.appendChild(hr); t.appendChild(thead);
    if (!rows.length) {
      var er = el("tr"), ec = el("td", "none"); ec.colSpan = cols.length; ec.className = "muted";
      er.appendChild(ec); tb.appendChild(er);
    }
    rows.forEach(function (r) {
      var tr = el("tr");
      cols.forEach(function (c) {
        var td = el("td"), v = c.render ? c.render(r) : fmt(r[c.key]);
        if (c.label) { td.setAttribute("data-label", c.label); }
        if (v instanceof Node) { td.appendChild(v); } else { td.textContent = String(v); }
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    t.appendChild(tb);
    return t;
  }
  function put(id, node) { var c = $(id); clear(c); c.appendChild(node); }
  function unavailable(sec, name) {
    var d = el("div", null, "row");
    d.appendChild(badge(name + " unavailable", "bad"));
    if (sec && sec.error) { d.appendChild(el("span", " " + sec.error, "muted")); }
    return d;
  }
  function keyCols(keys) { return keys.map(function (k) { return { key: k, label: k }; }); }

  function renderHeader(s) {
    var ws = s.workspace || {}, d = s.drain || {};
    $("ws-identity").textContent = (ws.workspace_name || ws.hostname || "?") + " · " + (ws.repo_slug || d.repo_slug || "?");
    var st = d.available ? (d.state || "missing") : "missing";
    var b = $("drain-badge"); b.textContent = st; b.className = "badge " + st;
    $("stale-badge").hidden = !d.stale;
  }

  function renderPanel1(s) {
    var d = s.drain || {}, mt = d.metrics || {};
    var kp = $("kpis"); clear(kp);
    [["Claimed", d.beads_claimed], ["Merged", d.beads_merged], ["Drafted", d.beads_drafted],
      ["Failed", d.beads_failed], ["Abstained", d.beads_abstained],
      ["Merge Rate", mt.merge_rate == null ? "—" : (mt.merge_rate * 100).toFixed(0) + "%"],
      ["Total Cost USD", mt.total_cost_usd == null ? "—" : "$" + Number(mt.total_cost_usd).toFixed(2)],
      ["Median Wall Time", mt.median_wall_s == null ? "—" : Number(mt.median_wall_s).toFixed(0) + "s"]
    ].forEach(function (k) {
      var c = el("div", null, "kpi");
      c.appendChild(el("div", fmt(k[1]), "v")); c.appendChild(el("div", k[0], "l")); kp.appendChild(c);
    });
    if (!d.available) { put("builders", unavailable(d, "drain")); }
    else { put("builders", table(keyCols(["worker_id", "state", "bead_id", "lane", "model", "elapsed_s", "avail_mem_mb"]), d.active_workers || [])); }
    put("shepherds", table([
      { key: "bead_id", label: "bead_id" }, { key: "state", label: "state" },
      { label: "PR", render: function (r) { return linkCell(r.pr_url, "#" + r.pr_number); } },
      { key: "lane", label: "lane" }, { key: "elapsed_s", label: "elapsed_s" }
    ], d.active_shepherd_prs || []));
    put("polish", table(keyCols(["bead_id", "pr_number", "passes", "last_status", "last_polish_utc"]), d.draft_polish || []));
    put("runs", table([
      { key: "bead_id", label: "bead_id" }, { key: "title", label: "title" }, { key: "lane", label: "lane" },
      { key: "outcome", label: "outcome" },
      { label: "cost_usd", render: function (r) { return fmt(r.cost_usd, 2); } },
      { label: "wall_s", render: function (r) { return fmt(r.wall_s, 0); } },
      { label: "PR", render: function (r) { return linkCell(r.pr_url, "PR"); } }
    ], d.recent_runs || []));
  }

  function renderPanel2(s) {
    var p = s.prs || {};
    if (!p.available) { put("prs", unavailable(p, "PR feed")); return; }
    put("prs", table([
      { label: "PR #", render: function (r) { return linkCell(r.url, "#" + r.number); } },
      { key: "bead_id", label: "bead" },
      { key: "title", label: "title" },
      { label: "draft", render: function (r) { return r.is_draft ? badge("draft", "pending") : "—"; } },
      { label: "CI", render: function (r) { return badge(r.ci_state || "none", r.ci_state); } },
      { label: "Mergify", render: function (r) { return badge(r.mergify_state || "none", r.mergify_state); } },
      { label: "flags", render: function (r) {
        var w = el("span");
        if (r.has_external_blocker) { w.appendChild(badge("external-blocker", "warn")); }
        if (r.has_needs_owner) { w.appendChild(badge("needs-owner", "warn")); }
        return w; } },
      { label: "polish", render: function (r) { return fmt(r.draft_polish_passes); } },
      { label: "review", render: function (r) {
        var b = el("button", "Review"); b.type = "button";
        b.addEventListener("click", function () { openReview(r.bead_id); });
        return b; } }
    ], p.prs || []));
  }

  function meter(label, pct, text) {
    var w = el("div", null, "row");
    w.appendChild(el("div", label + ": " + text));
    var mt = el("div", null, "meter"), bar = el("div");
    bar.style.width = Math.max(0, Math.min(100, Number(pct) || 0)) + "%";
    mt.appendChild(bar); w.appendChild(mt);
    return w;
  }

  function renderPanel3(s) {
    var b = s.beads || {}, bd = s.budget || {}, t = s.telemetry || {};
    if (!b.available) { put("backlog", unavailable(b, "beads")); }
    else {
      var w = el("div", null, "kpis");
      ["ready", "factory_ready", "in_progress", "blocked", "closed", "total"].forEach(function (k) {
        var c = el("div", null, "kpi"); c.appendChild(el("div", fmt(b[k]), "v")); c.appendChild(el("div", k, "l")); w.appendChild(c);
      });
      put("backlog", w);
    }
    if (!bd.available) { put("budget", unavailable(bd, "budget")); }
    else {
      var bw = el("div");
      bw.appendChild(meter("Budget " + (bd.key_alias || ""), bd.utilization_pct,
        "$" + fmt(bd.spend_usd, 2) + " / $" + fmt(bd.max_budget_usd, 2) + " (remaining $" + fmt(bd.remaining_usd, 2) +
        ", " + fmt(bd.utilization_pct) + "%)"));
      bw.appendChild(el("div", "resets: " + fmt(bd.budget_reset_at), "muted"));
      put("budget", bw);
    }
    if (!t.available) { put("telemetry", unavailable(t, "telemetry")); }
    else {
      var tw = el("div");
      var cpuSampling = t.cpu_pct === null || t.cpu_pct === undefined;
      tw.appendChild(meter("CPU", cpuSampling ? 0 : t.cpu_pct, cpuSampling
        ? "sampling… (of " + fmt(t.cpu_quota_cores) + " cores, throttled " + fmt(t.cpu_nr_throttled) + ")"
        : fmt(t.cpu_pct) + "% of " + fmt(t.cpu_quota_cores) + " cores, throttled " + fmt(t.cpu_nr_throttled)));
      tw.appendChild(meter("RAM", t.mem_pct, fmt(t.mem_used_mb, 0) + " / " + fmt(t.mem_limit_mb, 0) + " MB (avail " + fmt(t.mem_avail_mb, 0) + " MB)"));
      tw.appendChild(meter("Swap", t.swap_pct, fmt(t.swap_used_mb, 0) + " / " + fmt(t.swap_limit_mb, 0) + " MB"));
      put("telemetry", tw);
    }
  }

  function render(s) {
    renderHeader(s); renderPanel1(s); renderPanel2(s); renderPanel3(s);
  }

  // ---- live snapshot updates ----
  var pollTimer = null, snapES = null;
  function setSse(text, cls) { var e = $("sse-status"); e.textContent = text; e.className = "badge " + cls; }
  var snapIssued = 0, snapApplied = 0;
  function applySnapshot(token, s) {
    if (token < snapApplied) { return; }
    snapApplied = token;
    $("refresh-error").hidden = true;
    render(s);
  }
  function fetchSnapshot() {
    var token = ++snapIssued;
    return fetch(basePath + "/api/snapshot", { headers: { Accept: "application/json" } })
      .then(function (r) { if (!r.ok) { throw new Error("HTTP " + r.status); } return r.json(); })
      .then(function (s) { applySnapshot(token, s); })
      .catch(function (e) {
        var er = $("refresh-error");
        er.textContent = "refresh failed: " + e.message; er.hidden = false;
      });
  }
  function startPolling() { if (!pollTimer) { fetchSnapshot(); pollTimer = setInterval(fetchSnapshot, 5000); } }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  function connectEvents() {
    if (typeof EventSource === "undefined") { setSse("polling", "warn"); startPolling(); return; }
    snapES = new EventSource(basePath + "/api/events");
    snapES.addEventListener("snapshot", function (ev) {
      var s;
      try { s = JSON.parse(ev.data); } catch (e) { return; }
      applySnapshot(++snapIssued, s);
    });
    snapES.onopen = function () { setSse("connected", "connected"); stopPolling(); };
    snapES.onerror = function () { setSse("disconnected (polling)", "disconnected"); startPolling(); };
  }

  // ---- review drawer ----
  var reviewReq = 0;
  function openReview(beadId) {
    var dr = $("review-drawer"), body = $("review-body"), req = ++reviewReq;
    $("review-title").textContent = "Review: " + beadId;
    clear(body); body.appendChild(el("p", "Loading…", "muted")); dr.hidden = false;
    fetch(basePath + "/api/reviews/" + encodeURIComponent(beadId))
      .then(function (r) { if (!r.ok) { throw new Error("HTTP " + r.status); } return r.json(); })
      .then(function (data) { if (req === reviewReq) { renderReviews(data); } })
      .catch(function (e) {
        if (req !== reviewReq) { return; }
        clear(body); body.appendChild(badge("reviews unavailable: " + e.message, "bad"));
      });
  }
  function renderReviews(data) {
    var body = $("review-body"); clear(body);
    var list = Array.isArray(data) ? data : (data && (data.reviews || data.artifacts)) || [];
    if (!list.length) { body.appendChild(el("p", "No reviews found.", "muted")); return; }
    list.forEach(function (a) {
      var sm = a.summary || a, md = a.body_md || a.body || "";
      var sec = el("section", null, "row");
      var chair = sm.chair || "?";
      sec.appendChild(el("h3", chair + " — round " + fmt(sm.round_num)));
      var v = sm.verdict || "";
      sec.appendChild(badge(v || "n/a", v === "APPROVE" ? "ok" : v === "REQUEST_CHANGES" ? "bad" : ""));
      ["P0", "P1", "P2"].forEach(function (p) {
        var n = Number(sm[p.toLowerCase() + "_count"]) || 0;
        sec.appendChild(badge("[" + p + "] ×" + n, n && p !== "P2" ? "warn" : ""));
      });
      sec.appendChild(el("pre", md));
      body.appendChild(sec);
    });
  }

  // ---- log stream ----
  var logES = null, logPaused = false, logRetry = null;
  var pausedLogLines = [], replacePausedHistory = false;
  function appendLogLines(lines, replaceHistory) {
    var c = $("log-container");
    if (replaceHistory) { clear(c); }
    while (c.childNodes.length + lines.length > MAX_LOG_LINES) { c.removeChild(c.firstChild); }
    c.append(...lines);
    if ($("log-autoscroll").checked) { c.scrollTop = c.scrollHeight; }
  }
  function logLine(line, replaceHistory) {
    if (!logPaused) { appendLogLines([line], replaceHistory); return; }
    if (replaceHistory) {
      pausedLogLines.length = 0;
      replacePausedHistory = true;
    }
    if (pausedLogLines.length === MAX_LOG_LINES) { pausedLogLines.shift(); }
    pausedLogLines.push(line);
  }
  function updateLogStatus() {
    var e = $("log-status"), text = "idle", cls = "";
    if (logPaused) { text = "paused"; cls = "warn"; }
    else if (logES && logES.readyState === EventSource.OPEN) { text = "streaming"; cls = "connected"; }
    else if (logES || logRetry !== null) { text = "reconnecting"; cls = "warn"; }
    e.textContent = text; e.className = "badge " + cls;
  }
  function connectLogs() {
    if (logES) { logES.close(); logES = null; }
    if (logRetry) { clearTimeout(logRetry); logRetry = null; }
    if (typeof EventSource === "undefined") { return; }
    var bead = encodeURIComponent($("log-bead").value.trim());
    var level = encodeURIComponent($("log-level").value);
    var lastEventId = "", replaceHistory = true;
    var url = basePath + "/api/logs/stream?lines=100&bead=" + bead + "&level=" + level;
    var es = new EventSource(url);
    logES = es;
    es.onopen = function () { if (es === logES) { updateLogStatus(); } };
    var onMsg = function (ev) {
      if (es !== logES) { return; }
      lastEventId = ev.lastEventId;
      var text = ev.data, lvl = "INFO";
      try {
        var o = JSON.parse(ev.data);
        text = o.raw || ((o.ts_utc || "") + " [" + (o.level || "") + "] " + (o.bead_id || "") + " " + (o.message || ""));
        lvl = o.level || "INFO";
      } catch (e) { /* plain text line */ }
      logLine(el("div", text, lvl), replaceHistory);
      replaceHistory = false;
    };
    es.onmessage = onMsg;
    es.addEventListener("log", onMsg);
    es.onerror = function () {
      if (es !== logES) { return; }
      replaceHistory = !lastEventId;
      // Native reconnection resends Last-Event-ID; only rebuild if the browser gave up.
      if (es.readyState === EventSource.CLOSED) {
        logES = null;
        logRetry = setTimeout(connectLogs, 3000);
      }
      updateLogStatus();
    };
  }
  function initLogs() {
    var refilter = function () {
      clear($("log-container"));
      pausedLogLines.length = 0;
      replacePausedHistory = false;
      connectLogs();
    };
    $("log-bead").addEventListener("change", refilter);
    $("log-level").addEventListener("change", refilter);
    $("log-pause").addEventListener("click", function () {
      logPaused = !logPaused;
      $("log-pause").textContent = logPaused ? "Resume" : "Pause";
      if (!logPaused && pausedLogLines.length) {
        appendLogLines(pausedLogLines, replacePausedHistory);
        pausedLogLines.length = 0;
        replacePausedHistory = false;
      }
      updateLogStatus();
    });
    connectLogs();
  }

  function init() {
    $("snapshot-link").href = basePath + "/api/snapshot";
    $("review-close").addEventListener("click", function () { $("review-drawer").hidden = true; });
    fetchSnapshot();
    connectEvents();
    initLogs();
  }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); } else { init(); }
})();
