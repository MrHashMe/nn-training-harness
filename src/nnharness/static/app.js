(function() {
  "use strict";
  const COLORS_DARK = ["#38bdf8", "#22c55e", "#f59e0b", "#a78bfa", "#f472b6", "#2dd4bf", "#fb7185", "#facc15"];
  const COLORS_LIGHT = ["#0369a1", "#15803d", "#b45309", "#6d28d9", "#be185d", "#0f766e", "#b91c1c", "#854d0e"];
  function getColors() {
    return document.documentElement.getAttribute("data-theme") === "light" ? COLORS_LIGHT : COLORS_DARK;
  }
  const T_CRIT_95 = [
    0,
    12.706205, 4.302653, 3.182446, 2.776445, 2.570582,
    2.446912, 2.364624, 2.306004, 2.262157, 2.228139,
    2.200985, 2.178813, 2.160369, 2.144787, 2.131450,
    2.119905, 2.109816, 2.100922, 2.093024, 2.085963,
    2.079614, 2.073873, 2.068658, 2.063899, 2.059539,
    2.055529, 2.051831, 2.048407, 2.045230, 2.042272,
  ];
  function tCrit(df) {
    const d = Math.max(1, Math.floor(Number(df) || 1));
    if (d < T_CRIT_95.length) return T_CRIT_95[d];
    const z = 1.959964;
    return z + (z * z * z + z) / (4 * d) + (5 * Math.pow(z, 5) + 16 * z * z * z + 3 * z) / (96 * d * d);
  }
  const PAGE_SIZE = 25;
  const THEME_KEY = "nn_ui_theme";

  let curState = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.state : null;
  let curRuns = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.runs : null;
  let curLineage = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.lineage : null;
  let curRounds = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.rounds || null) : null;
  let curCompliance = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.compliance || null) : null;
  let curRadar = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.radar || null) : null;
  let curModels = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.models || null) : null;
  let activeQueryRuns = null;
  let activeQueryExpr = "";
  let activeProject = "";
  let activeTab = "overview";
  let lastRunsRev = null;
  let lastLineageRev = null;
  let lastRoundsSig = null;
  let roundsStatusFilter = "";
  let roundsSelectedCampaign = "";
  const expandedRoundIds = new Set();
  let lastAlertSig = null;
  let lastControlCampSig = null;
  let logScaleY = false;
  let xAxisMode = "step"; // "step" | "time"
  let emaWeight = 0.0;
  let groupBySeed = false;
  let chartMode = "curves"; // "curves" | "pareto" | "pcoords"
  let curTables = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.tables || null) : null;
  let curSweeps = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.sweeps || null) : null;
  let curSweepDetail = STATIC_SNAPSHOT && STATIC_SNAPSHOT.sweeps ? (STATIC_SNAPSHOT.sweeps.selected || null) : null;
  let curGenAiList = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.genai_traces || null) : null;
  let curGenAiTrace = STATIC_SNAPSHOT && STATIC_SNAPSHOT.genai_traces ? (STATIC_SNAPSHOT.genai_traces.selected || null) : null;
  let curSysMetrics = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.sysmetrics || null) : null;
  const hiddenSeries = new Set();
  const extraCurves = {}; // uncapped per-run curves from /api/curve/<id>
  const timeCurves = {}; // wall-time curves from /api/curve/<id>
  let runsPage = 1;
  let sortCol = null;
  let sortAsc = true;
  let traceRegex = false;
  let sseConn = null;
  let sseChannel = null;
  let isSseLeader = false;
  let sseLeaderTimer = null;
  let sseWatchdogTimer = null;
  let sseLastLeaderSeen = 0;
  const tabId = "tab-" + Math.random().toString(36).slice(2) + "-" + Date.now();
  let drawerRunId = null;
  let drawerPrevFocus = null;

  const $ = (id) => document.getElementById(id);

  function showErrorBanner(context, err) {
    const el = $("error-banner");
    if (!el) return;
    clearEl(el);
    const msg = document.createElement("span");
    const detail = err && err.message ? err.message : String(err || "Unknown error");
    msg.textContent = "Request failed (" + String(context) + "): " + detail;
    const btn = document.createElement("button");
    btn.className = "btn";
    btn.type = "button";
    btn.textContent = "Dismiss";
    btn.setAttribute("aria-label", "Dismiss error banner");
    btn.addEventListener("click", clearErrorBanner);
    el.appendChild(msg);
    el.appendChild(btn);
    el.className = "visible";
  }

  function clearErrorBanner() {
    const el = $("error-banner");
    if (!el) return;
    clearEl(el);
    el.className = "";
  }

  function apiUrl(path) {
    if (!activeProject) return path;
    const sep = path.includes("?") ? "&" : "?";
    return path + sep + "project=" + encodeURIComponent(activeProject);
  }

  function applyInitialTheme() {
    let theme = "dark";
    try {
      const saved = window.localStorage.getItem(THEME_KEY);
      if (saved === "light" || saved === "dark") {
        theme = saved;
      } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) {
        theme = "light";
      }
    } catch (_) {}
    document.documentElement.setAttribute("data-theme", theme);
  }
  applyInitialTheme();

  function toggleTheme() {
    const htmlEl = document.documentElement;
    const next = htmlEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    htmlEl.setAttribute("data-theme", next);
    try {
      window.localStorage.setItem(THEME_KEY, next);
    } catch (_) {}
    if (curRuns) renderCurves(curRuns);
  }
  $("btn-theme").addEventListener("click", toggleTheme);

  function switchTab(tabName) {
    activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const match = btn.getAttribute("data-tab") === tabName;
      btn.setAttribute("aria-selected", match ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.hidden = (panel.id !== "tab-" + tabName);
    });
    if (tabName === "rounds") {
      if (STATIC_SNAPSHOT) renderRounds(curRounds);
      else loadRounds();
    } else if (tabName === "compliance" && !STATIC_SNAPSHOT) {
      refreshCompliance();
    } else if (tabName === "radar" && !STATIC_SNAPSHOT) {
      refreshRadar();
    } else if (tabName === "models" && !STATIC_SNAPSHOT) {
      refreshModels();
    } else if (tabName === "tables" && !STATIC_SNAPSHOT) {
      refreshTables();
      refreshSweeps();
    } else if (tabName === "traces" && !STATIC_SNAPSHOT) {
      refreshGenAiTraces();
      refreshSysMetrics();
    }
  }

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  tabBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    btn.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowRight" || ev.key === "ArrowLeft") {
        ev.preventDefault();
        const delta = ev.key === "ArrowRight" ? 1 : -1;
        const nextBtn = tabBtns[(idx + delta + tabBtns.length) % tabBtns.length];
        nextBtn.focus();
        switchTab(nextBtn.getAttribute("data-tab"));
      }
    });
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closeRunDrawer();
      return;
    }
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (ev.target && ev.target.isContentEditable)) return;
    if (ev.key === "/") {
      ev.preventDefault();
      if (activeTab !== "overview") switchTab("overview");
      const inp = $("runs-search");
      if (inp) inp.focus();
    } else if (ev.key === "t" || ev.key === "T") {
      toggleTheme();
    }
  });

  function clearEl(el) {
    while (el && el.firstChild) el.removeChild(el.firstChild);
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, String(v));
      }
    }
    return el;
  }

  function fmtNum(v, digits) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "-";
    return Number(v.toPrecision(digits || 5)).toString();
  }

  function costUnit(costKey) {
    return costKey === "vram_gb" ? " GB" : "s";
  }

  function computeEma(pts, weight) {
    if (!weight || weight <= 0 || pts.length <= 1) return pts;
    const out = [];
    let acc = pts[0][1];
    out.push([pts[0][0], acc]);
    for (let i = 1; i < pts.length; i++) {
      acc = weight * acc + (1 - weight) * pts[i][1];
      out.push([pts[i][0], acc]);
    }
    return out;
  }

  function syncControlCampaignSelect(campaigns) {
    const sel = $("ctrl-campaign-select");
    if (!sel) return;
    const list = Array.isArray(campaigns) ? campaigns : [];
    const sig = list.map((c) => String(c.name || "") + ":" + String(c.status || "")).join("|");
    if (sig === lastControlCampSig) return;
    lastControlCampSig = sig;
    const prev = sel.value;
    clearEl(sel);
    const emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = list.length ? "-- pick campaign --" : "(no campaigns)";
    sel.appendChild(emptyOpt);
    for (const c of list) {
      const o = document.createElement("option");
      o.value = String(c.name || "");
      o.textContent = String(c.name || "") + " [" + String(c.status || "?") + "]";
      sel.appendChild(o);
    }
    if (prev && list.some((c) => c.name === prev)) sel.value = prev;
    else if (list.length > 0) sel.value = String(list[0].name || "");
  }

  function renderAlertBanner(alertsObj) {
    const al = (alertsObj && Array.isArray(alertsObj.items)) ? alertsObj.items : [];
    const hasCrit = !!(alertsObj && alertsObj.has_critical);
    const sig = String(hasCrit) + "|" + al.slice(0, 8).map((x) =>
      String(x.severity || "") + ":" + String(x.code || "") + ":" + String(x.message || "")
    ).join("||");
    if (sig === lastAlertSig) return;
    lastAlertSig = sig;
    const banner = $("alert-banner");
    clearEl(banner);
    if (al.length > 0) {
      banner.style.display = "block";
      banner.className = hasCrit ? "crit" : "";
      const head = document.createElement("div");
      head.style.fontWeight = "700";
      head.style.marginBottom = "6px";
      head.textContent = "Active Alerts (" + al.length + ")";
      banner.appendChild(head);
      for (const item of al.slice(0, 8)) {
        const row = document.createElement("div");
        row.style.fontSize = "0.84rem";
        const b = document.createElement("span");
        b.className = "badge " + (item.severity === "critical" ? "crit" : (item.severity === "warning" ? "warn" : "info"));
        b.textContent = "[" + String(item.severity || "warn").toUpperCase() + "] " + String(item.code || "ALERT");
        row.appendChild(b);
        row.appendChild(document.createTextNode(" " + String(item.message || "")));
        banner.appendChild(row);
      }
    } else {
      banner.style.display = "none";
    }
  }

  function renderState(st) {
    if (!st) return;
    curState = st;
    $("hdr-project").textContent = st.project_name + " (v" + st.harness_version + ")";

    const p = st.protection || {};
    const pPill = $("pill-protection");
    pPill.textContent = "Protection L" + (p.level != null ? p.level : 0) + "/4 [" + (p.platform || "") + "]" + (p.tampered ? " TAMPERED" : "");
    pPill.className = "pill " + (p.tampered ? "crit" : (p.level >= 2 ? "ok" : "warn"));

    const ig = st.integrity || {};
    const iPill = $("pill-integrity");
    const tip = ig.chain_tip ? ig.chain_tip.slice(0, 12) : "none";
    iPill.textContent = "Chain: " + (ig.ok ? "PASS" : "FAIL") + " (" + tip + ")";
    iPill.className = "pill " + (ig.ok && !ig.tampered ? "ok" : "crit");

    const ospo = st.ospo_audit || {};
    const oPill = $("pill-ospo");
    if (oPill) {
      if (!ospo.available) {
        oPill.textContent = "OSPO: not run";
        oPill.className = "pill info";
      } else if (ospo.ok) {
        oPill.textContent = "OSPO: PASS [" + String(ospo.policy || "commercial") + "]";
        oPill.className = "pill ok";
      } else {
        oPill.textContent = "OSPO: " + String(ospo.critical_count || 0) + " CRIT / " + String(ospo.high_count || 0) + " HIGH";
        oPill.className = "pill " + ((ospo.critical_count || 0) > 0 ? "crit" : "warn");
      }
    }

    const av = st.assurance_vector || null;
    const wm = st.watchman || null;
    const aPill = $("pill-assurance");
    if (aPill && av) {
      const pLbl = av.procedural_ok ? "P:OK" : "P:FAIL";
      const sLbl = "S:" + String(av.statistical_health || "idle");
      const surf = av.unfrozen_surface || {};
      const fLbl = surf.unfrozen ? "F:unfrozen" : "F:locked";
      const wmTxt = (wm && wm.available && wm.p95_ms != null) ? (" | Hook p95=" + String(wm.p95_ms) + "ms") : "";
      aPill.textContent = "Assurance: " + pLbl + " | " + sLbl + " | " + fLbl;
      aPill.title = "3-Axis Assurance Vector: Procedural=" + pLbl + ", Statistical=" + sLbl + ", Surface=" + fLbl + wmTxt;
      const aCls = (!av.procedural_ok || av.statistical_health === "critical")
        ? "crit"
        : ((av.statistical_health === "warning" || surf.unfrozen) ? "warn" : "ok");
      aPill.className = "pill " + aCls;
    }

    renderAlertBanner(st.alerts);

    const met = st.metric || {};
    $("kpi-metric-name").textContent = (met.name || "metric") + " (" + (met.direction || "minimize") + ")";
    const br = st.summary && st.summary.best_run;
    $("kpi-best").textContent = br ? fmtNum(br.metric_value, 6) : "-";
    $("kpi-best-sub").textContent = br ? (br.run_id + " [" + (br.metric_source || "?") + "]") : "No scored runs yet";

    const sum = st.summary || {};
    $("kpi-runs").textContent = String(sum.total_runs || 0);
    $("kpi-runs-sub").textContent = String(sum.independently_scored || 0) + " independently scored";

    const roi = st.roi || {};
    $("kpi-spend").textContent = "$" + Number(roi.total_usd || 0).toFixed(2);
    const bar = $("spend-bar");
    const cap = roi.remote_cap_usd;
    if (cap && cap > 0) {
      const pct = Math.min(100, Math.round(((roi.remote_committed_usd || 0) / cap) * 100));
      $("kpi-cap-pct").textContent = pct + "% of $" + cap.toFixed(2);
      bar.style.width = pct + "%";
      bar.className = pct >= 100 ? "crit" : (pct >= 80 ? "warn" : "");
      $("kpi-spend-sub").textContent = "Remote $" + Number(roi.remote_committed_usd || 0).toFixed(2) + " / $" + cap.toFixed(2);
    } else {
      $("kpi-cap-pct").textContent = "no cap";
      bar.style.width = "0%";
      bar.className = "";
      $("kpi-spend-sub").textContent = "Remote cap not configured";
    }

    $("kpi-roi").textContent = roi.gain_per_usd != null ? (fmtNum(roi.gain_per_usd, 4) + " / $") : (roi.verified_gain ? ("+" + fmtNum(roi.verified_gain, 4)) : "-");
    $("kpi-roi-sub").textContent = Number(roi.total_gpu_hours || 0).toFixed(2) + " GPU-h | " + String(roi.total_tokens || 0) + " tokens";

    const cp = st.cache_pacing || null;
    const cBar = $("cache-hit-bar");
    if (cp && Number(cp.total_turns || 0) > 0) {
      const hitPct = Math.round(Number(cp.overall_cache_hit_ratio || 0) * 1000) / 10;
      const breaches = Number(cp.ttl_breaches || 0);
      $("kpi-cache-hit").textContent = hitPct.toFixed(1) + "%";
      $("kpi-cache-ttl").textContent = breaches + " TTL breach(es)";
      cBar.style.width = Math.min(100, Math.max(0, Math.round(hitPct))) + "%";
      cBar.className = (breaches > 0 || hitPct < 60) ? "crit" : (hitPct < 80 ? "warn" : "");
      const psrTxt = cp.mean_prefix_stable_ratio != null ? (" | Prefix " + (Number(cp.mean_prefix_stable_ratio) * 100).toFixed(1) + "%") : "";
      $("kpi-cache-sub").textContent = "Saved $" + Number(cp.total_saved_usd || 0).toFixed(4) + " | Penalty $" + Number(cp.total_miss_penalty_usd || 0).toFixed(4) + psrTxt;
    } else {
      $("kpi-cache-hit").textContent = "-";
      $("kpi-cache-ttl").textContent = "idle";
      cBar.style.width = "0%";
      cBar.className = "";
      $("kpi-cache-sub").textContent = "No cache pacing telemetry yet";
    }

    const tel = st.telemetry || {};
    const spikes = st.grad_norm_spikes || {};
    const gBar = $("goodput-bar");
    const gBadge = $("kpi-goodput-badge");
    if ($("kpi-mfu")) {
      const hasMfu = typeof tel.latest_mfu === "number" && Number.isFinite(tel.latest_mfu);
      const hasHfu = typeof tel.latest_hfu === "number" && Number.isFinite(tel.latest_hfu);
      const hasGp = typeof tel.goodput_ratio === "number" && Number.isFinite(tel.goodput_ratio);
      const spikeCnt = Number(spikes.count || tel.grad_norm_spike_count || 0);
      if (hasMfu) {
        $("kpi-mfu").textContent = (tel.latest_mfu * 100).toFixed(1) + "% MFU";
      } else if (hasGp) {
        $("kpi-mfu").textContent = (tel.goodput_ratio * 100).toFixed(1) + "% GP";
      } else {
        $("kpi-mfu").textContent = "-";
      }
      if (hasGp) {
        const gpPct = Math.min(100, Math.max(0, Math.round(tel.goodput_ratio * 1000) / 10));
        gBar.style.width = Math.round(gpPct) + "%";
        gBar.className = gpPct < 70 ? "crit" : (gpPct < 90 ? "warn" : "ok");
        gBadge.textContent = "Goodput " + gpPct.toFixed(1) + "%";
        gBadge.className = "badge " + (gpPct < 70 ? "crit" : (gpPct < 90 ? "warn" : "ok"));
      } else {
        gBar.style.width = "0%";
        gBar.className = "";
        gBadge.textContent = spikeCnt > 0 ? (spikeCnt + " spike(s)") : "idle";
        gBadge.className = "badge " + (spikeCnt > 0 ? "crit" : "info");
      }
      const subParts = [];
      if (hasHfu) subParts.push("HFU " + (tel.latest_hfu * 100).toFixed(1) + "%");
      if (tel.bottleneck && tel.bottleneck.bottleneck) subParts.push("class: " + String(tel.bottleneck.bottleneck));
      subParts.push("grad-norm spikes: " + spikeCnt);
      $("kpi-telemetry-sub").textContent = subParts.join(" | ");
    }

    if ($("kpi-ospo")) {
      const oTier = $("kpi-ospo-tier");
      if (!ospo.available) {
        $("kpi-ospo").textContent = "Not Run";
        oTier.textContent = "offline-ready";
        oTier.className = "badge info";
        $("kpi-ospo-sub").textContent = "Run `nn audit-stack` to check CVEs, AGPL/BSL & waivers";
      } else {
        $("kpi-ospo").textContent = ospo.ok ? "PASS" : "BLOCKED";
        oTier.textContent = String(ospo.verification_tier || "prod-verified");
        oTier.className = "badge " + (ospo.ok ? "ok" : ((ospo.critical_count || 0) > 0 ? "crit" : "warn"));
        const rulesTxt = (Array.isArray(ospo.top_rules) && ospo.top_rules.length) ? (" | " + ospo.top_rules.slice(0, 3).join(", ")) : "";
        $("kpi-ospo-sub").textContent =
          "policy=" + String(ospo.policy || "commercial")
          + " | crit=" + String(ospo.critical_count || 0)
          + " high=" + String(ospo.high_count || 0)
          + " | waivers=" + String(ospo.active_waivers || 0)
          + (ospo.expired_waivers ? (" (" + ospo.expired_waivers + " expired)") : "")
          + rulesTxt;
      }
    }

    const mir = st.mirror_sync || {};
    if ($("kpi-mirror")) {
      const mBadge = $("kpi-mirror-badge");
      if (mir.has_drift) {
        $("kpi-mirror").textContent = String(mir.drift_count || 0) + " DRIFT";
        mBadge.textContent = "SPLIT_BRAIN";
        mBadge.className = "badge crit";
        $("kpi-mirror-sub").textContent = "Remote mirror contradicts local nn ledger (local truth preserved)";
      } else if (mir.status === "synced") {
        $("kpi-mirror").textContent = mir.sqlite_runs_synced != null ? (String(mir.sqlite_runs_synced) + " synced") : "Clean";
        mBadge.textContent = mir.sqlite_journal_mode ? ("SQLite " + String(mir.sqlite_journal_mode).toUpperCase()) : "synced";
        mBadge.className = "badge ok";
        $("kpi-mirror-sub").textContent = "0 split-brain discrepancies (" + String(mir.remote_runs_checked || 0) + " remote audited)";
      } else {
        $("kpi-mirror").textContent = "-";
        mBadge.textContent = "idle";
        mBadge.className = "badge info";
        $("kpi-mirror-sub").textContent = "Authoritative local ledger; run `nn sync` to populate WAL DB";
      }
    }
    syncControlCampaignSelect(st.campaigns);
  }

  function renderParetoChart(runsPayload) {
    const svg = $("curve-svg");
    const legend = $("curve-legend");
    const tip = $("curve-tip");
    clearEl(svg);
    clearEl(legend);
    const runs = (runsPayload && runsPayload.runs) ? runsPayload.runs : [];
    const pts = [];
    let durCount = 0, vramCount = 0;
    for (const r of runs) {
      const mv = r.metric_value;
      const hasDur = typeof r.duration_s === "number" && Number.isFinite(r.duration_s);
      const hasVram = typeof r.vram_gb === "number" && Number.isFinite(r.vram_gb);
      const ck = hasDur ? "duration_s" : (hasVram ? "vram_gb" : null);
      const c = hasDur ? r.duration_s : (hasVram ? r.vram_gb : null);
      if (typeof mv === "number" && Number.isFinite(mv) && ck !== null && c !== null) {
        if (ck === "duration_s") durCount++;
        else vramCount++;
        pts.push({run_id: r.run_id, x: c, y: mv, cost_key: ck, pareto: !!r.pareto, ok: r.constraints_ok !== false});
      }
    }
    const axisCostKey = (vramCount > 0 && durCount === 0) ? "vram_gb" : "duration_s";
    const axisUnit = costUnit(axisCostKey);
    $("chart-title").textContent = "Pareto Frontier Scatter (Metric vs. " + (axisCostKey === "vram_gb" ? "VRAM GB" : "Duration s") + ")";
    if (pts.length === 0) {
      const txt = svgEl("text", {x: 320, y: 145, "text-anchor": "middle", "font-size": 13, class: "svg-muted"});
      txt.textContent = "No scored runs with duration/VRAM cost available for Pareto plot";
      svg.appendChild(txt);
      return;
    }
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const p of pts) {
      if (p.x < minX) minX = p.x;
      if (p.x > maxX) maxX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
    }
    if (maxX === minX) maxX = minX + 1;
    if (maxY === minY) { maxY = minY + 1; minY = minY - 1; }
    const padL = 56, padR = 18, padT = 18, padB = 34, W = 640, H = 290;
    const sx = (x) => padL + ((x - minX) / (maxX - minX)) * (W - padL - padR);
    const sy = (y) => H - padB - ((y - minY) / (maxY - minY)) * (H - padT - padB);

    for (let i = 0; i <= 4; i++) {
      const gy = padT + (i / 4) * (H - padT - padB);
      const val = maxY - (i / 4) * (maxY - minY);
      svg.appendChild(svgEl("line", {x1: padL, y1: gy, x2: W - padR, y2: gy, class: "svg-grid"}));
      const lbl = svgEl("text", {x: padL - 6, y: gy + 4, "text-anchor": "end", "font-size": 10, class: "svg-muted"});
      lbl.textContent = fmtNum(val, 4);
      svg.appendChild(lbl);

      const gx = padL + (i / 4) * (W - padL - padR);
      const xval = minX + (i / 4) * (maxX - minX);
      const xlbl = svgEl("text", {x: gx, y: H - 10, "text-anchor": "middle", "font-size": 10, class: "svg-muted"});
      xlbl.textContent = fmtNum(xval, 3) + axisUnit;
      svg.appendChild(xlbl);
    }
    svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "svg-axis"}));
    svg.appendChild(svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, class: "svg-axis"}));

    const frontier = pts.filter((p) => p.pareto).sort((a, b) => a.x - b.x);
    if (frontier.length >= 2) {
      const poly = frontier.map((p) => sx(p.x).toFixed(1) + "," + sy(p.y).toFixed(1)).join(" ");
      svg.appendChild(svgEl("polyline", {fill: "none", stroke: "#22c55e", "stroke-width": 2, "stroke-dasharray": "5,3", points: poly}));
    }
    for (const p of pts) {
      const px = sx(p.x);
      const py = sy(p.y);
      const col = p.pareto ? "#22c55e" : (p.ok ? "#38bdf8" : "#ef4444");
      let mark;
      if (p.pareto) {
        const d = 6;
        const dPts = [
          px.toFixed(1) + "," + (py - d).toFixed(1),
          (px + d).toFixed(1) + "," + py.toFixed(1),
          px.toFixed(1) + "," + (py + d).toFixed(1),
          (px - d).toFixed(1) + "," + py.toFixed(1),
        ].join(" ");
        mark = svgEl("polygon", {points: dPts, fill: col, class: "svg-node", tabindex: "0", role: "button", "aria-label": p.run_id + " Pareto frontier"});
      } else if (!p.ok) {
        mark = svgEl("rect", {
          x: (px - 4).toFixed(1), y: (py - 4).toFixed(1), width: 8, height: 8,
          fill: col, "stroke-dasharray": "2,1", class: "svg-node", tabindex: "0", role: "button",
          "aria-label": p.run_id + " constraint failed",
        });
      } else {
        mark = svgEl("circle", {cx: px.toFixed(1), cy: py.toFixed(1), r: 3.8, fill: col, class: "svg-node", tabindex: "0", role: "button", "aria-label": p.run_id});
      }
      const showTip = () => {
        tip.style.display = "block";
        tip.textContent = p.run_id + (p.pareto ? " [PARETO]" : (p.ok ? "" : " [CONSTRAINT FAIL]")) + "\nmetric = " + fmtNum(p.y, 6) + "\ncost = " + fmtNum(p.x, 4) + costUnit(p.cost_key);
        tip.style.left = Math.min(440, px + 10) + "px";
        tip.style.top = Math.max(8, py - 22) + "px";
      };
      mark.addEventListener("mouseenter", showTip);
      mark.addEventListener("focus", showTip);
      mark.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      mark.addEventListener("blur", () => { tip.style.display = "none"; });
      mark.addEventListener("click", () => openRunDrawer(p.run_id));
      mark.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openRunDrawer(p.run_id); }
      });
      svg.appendChild(mark);
    }
    const note = document.createElement("span");
    note.textContent = "◆ Green = Pareto frontier (" + frontier.length + ") | ● Blue = dominated (" + (pts.length - frontier.length) + ") | ■ Red dashed = constraint-failed | X-unit: " + axisUnit.trim();
    legend.appendChild(note);
  }

  async function ensureTimeCurvesFor(runIds) {
    if (STATIC_SNAPSHOT) return;
    const needed = runIds.filter((rid) => !timeCurves[rid]);
    if (needed.length === 0) return;
    await Promise.all(needed.slice(0, 12).map(async (rid) => {
      try {
        const resp = await fetch(apiUrl("/api/curve/" + encodeURIComponent(rid)));
        if (resp.ok) {
          const d = await resp.json();
          if (d && d.time_series) timeCurves[rid] = d.time_series;
          if (d && d.series) extraCurves[rid] = d.series;
        } else {
          showErrorBanner("/api/curve/" + rid, "HTTP " + resp.status);
        }
      } catch (err) {
        showErrorBanner("/api/curve/" + rid, err);
      }
    }));
  }

  function renderParallelCoords(runsPayload) {
    const svg = $("curve-svg");
    const legend = $("curve-legend");
    const tip = $("curve-tip");
    clearEl(svg);
    clearEl(legend);
    $("chart-title").textContent = "Parallel Coordinates Sweep Plot (Hyperparams & Verified Metrics)";
    const baseRuns = activeQueryRuns != null ? activeQueryRuns : ((runsPayload && runsPayload.runs) ? runsPayload.runs : []);
    if (!Array.isArray(baseRuns) || baseRuns.length === 0) {
      const txt = svgEl("text", {x: 320, y: 145, "text-anchor": "middle", "font-size": 13, class: "svg-muted"});
      txt.textContent = "No runs available for parallel-coordinates visualization";
      svg.appendChild(txt);
      return;
    }

    // Discover numeric config keys + core metric/cost axes
    const cfgCounts = {};
    const cfgVals = {};
    for (const r of baseRuns) {
      const c = r && typeof r.config === "object" && r.config ? r.config : {};
      for (const [k, v] of Object.entries(c)) {
        if (typeof v === "number" && Number.isFinite(v)) {
          cfgCounts[k] = (cfgCounts[k] || 0) + 1;
          if (!cfgVals[k]) cfgVals[k] = new Set();
          cfgVals[k].add(v);
        }
      }
    }
    const cfgAxes = Object.keys(cfgCounts)
      .filter((k) => cfgCounts[k] >= 1)
      .sort((a, b) => ((cfgVals[b] && cfgVals[b].size > 1 ? 1 : 0) - (cfgVals[a] && cfgVals[a].size > 1 ? 1 : 0)) || (cfgCounts[b] - cfgCounts[a]) || a.localeCompare(b))
      .slice(0, 4)
      .map((k) => ({key: "config." + k, label: k.slice(0, 14), get: (r) => (r.config && typeof r.config[k] === "number" && Number.isFinite(r.config[k])) ? r.config[k] : null}));

    const stdCandidates = [
      {key: "duration_s", label: "duration_s", get: (r) => (typeof r.duration_s === "number" && Number.isFinite(r.duration_s)) ? r.duration_s : null},
      {key: "vram_gb", label: "vram_gb", get: (r) => (typeof r.vram_gb === "number" && Number.isFinite(r.vram_gb)) ? r.vram_gb : null},
      {key: "mfu", label: "mfu", get: (r) => (typeof r.mfu === "number" && Number.isFinite(r.mfu)) ? r.mfu : null},
      {key: "seed", label: "seed", get: (r) => (typeof r.seed === "number" && Number.isFinite(r.seed)) ? r.seed : null},
      {key: "metric_value", label: ((curState && curState.metric && curState.metric.name) || "metric").slice(0, 14), get: (r) => (typeof r.metric_value === "number" && Number.isFinite(r.metric_value)) ? r.metric_value : null},
    ];
    const axes = cfgAxes.concat(stdCandidates.filter((ax) => baseRuns.some((r) => ax.get(r) !== null)));
    if (axes.length < 2) {
      const txt = svgEl("text", {x: 320, y: 145, "text-anchor": "middle", "font-size": 13, class: "svg-muted"});
      txt.textContent = "Need at least 2 numeric dimensions (hyperparams/duration/metric) for parallel coordinates";
      svg.appendChild(txt);
      return;
    }

    const padL = 44, padR = 44, padT = 30, padB = 28, W = 640, H = 290;
    const xStep = (W - padL - padR) / Math.max(1, axes.length - 1);
    const bounds = axes.map((ax) => {
      let lo = Infinity, hi = -Infinity;
      for (const r of baseRuns) {
        const v = ax.get(r);
        if (v !== null) {
          if (v < lo) lo = v;
          if (v > hi) hi = v;
        }
      }
      if (!Number.isFinite(lo)) { lo = 0; hi = 1; }
      if (lo === hi) { lo -= 0.5; hi += 0.5; }
      return {lo, hi};
    });

    // Draw vertical axes
    axes.forEach((ax, i) => {
      const x = padL + i * xStep;
      svg.appendChild(svgEl("line", {x1: x.toFixed(1), y1: padT, x2: x.toFixed(1), y2: H - padB, class: "pcoord-axis"}));
      const hdr = svgEl("text", {x: x.toFixed(1), y: 16, "text-anchor": "middle", "font-size": 10, class: "svg-label"});
      hdr.textContent = ax.label;
      svg.appendChild(hdr);
      const hiLbl = svgEl("text", {x: x.toFixed(1), y: padT - 4, "text-anchor": "middle", "font-size": 9, class: "svg-muted"});
      hiLbl.textContent = fmtNum(bounds[i].hi, 3);
      svg.appendChild(hiLbl);
      const loLbl = svgEl("text", {x: x.toFixed(1), y: H - 10, "text-anchor": "middle", "font-size": 9, class: "svg-muted"});
      loLbl.textContent = fmtNum(bounds[i].lo, 3);
      svg.appendChild(loLbl);
    });

    const maximize = (curState && curState.metric && curState.metric.direction === "maximize");
    const metricVals = baseRuns.map((r) => r.metric_value).filter((v) => typeof v === "number" && Number.isFinite(v));
    const mMin = metricVals.length ? Math.min.apply(null, metricVals) : 0;
    const mMax = metricVals.length ? Math.max.apply(null, metricVals) : 1;

    let drawn = 0;
    baseRuns.slice(0, 80).forEach((r, idx) => {
      const segs = [];
      const tipParts = [String(r.run_id || ("run-" + idx)) + (r.pareto ? " [PARETO]" : "")];
      axes.forEach((ax, i) => {
        const v = ax.get(r);
        if (v !== null) {
          const x = padL + i * xStep;
          const frac = (v - bounds[i].lo) / (bounds[i].hi - bounds[i].lo);
          const y = H - padB - frac * (H - padT - padB);
          segs.push(x.toFixed(1) + "," + y.toFixed(1));
          tipParts.push(ax.label + "=" + fmtNum(v, 5));
        }
      });
      if (segs.length < 2) return;
      drawn++;
      const palette = getColors();
      let stroke = palette[idx % palette.length];
      if (typeof r.metric_value === "number" && Number.isFinite(r.metric_value) && mMax > mMin) {
        const norm = (r.metric_value - mMin) / (mMax - mMin);
        const good = maximize ? norm : (1 - norm);
        stroke = good >= 0.7 ? "#22c55e" : (good >= 0.35 ? "#38bdf8" : "#f59e0b");
      }
      const line = svgEl("polyline", {points: segs.join(" "), stroke: stroke, class: "pcoord-line"});
      line.addEventListener("mouseenter", (ev) => {
        tip.textContent = tipParts.join("\n");
        tip.style.display = "block";
        const rect = svg.getBoundingClientRect();
        tip.style.left = Math.min(rect.width - 210, Math.max(8, ev.clientX - rect.left + 12)) + "px";
        tip.style.top = "14px";
      });
      line.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      line.addEventListener("click", () => openRunDrawer(r.run_id));
      svg.appendChild(line);
    });

    const note = document.createElement("span");
    note.textContent = drawn + " run(s) across " + axes.length + " axes (Green = top metric, Blue = mid, Amber = lower; click any line to inspect)";
    legend.appendChild(note);
  }

  function deriveRunGroupKey(runId, runMeta) {
    if (runMeta && typeof runMeta === "object") {
      if (runMeta.tags && typeof runMeta.tags.group === "string" && runMeta.tags.group.trim()) {
        return runMeta.tags.group.trim();
      }
      if (typeof runMeta.group === "string" && runMeta.group.trim()) {
        return runMeta.group.trim();
      }
    }
    let raw = (runMeta && typeof runMeta.name === "string" && runMeta.name.trim()) ? runMeta.name.trim() : String(runId || "");
    if (!runMeta || !runMeta.name) {
      raw = raw.replace(/^\d{8}-\d{6}-/, "");
    }
    const stripped = raw
      .replace(/(?:[_-]s(?:eed)?[_=-]?\d+)+$/i, "")
      .replace(/[_-]+$/, "")
      .trim();
    return stripped || raw || String(runId || "run");
  }

  function interpolateSeriesAt(pts, targetX) {
    if (!Array.isArray(pts) || pts.length === 0) return null;
    const first = pts[0], last = pts[pts.length - 1];
    if (targetX < first[0] || targetX > last[0]) return null;
    if (pts.length === 1) return targetX === first[0] ? first[1] : null;
    let lo = 0, hi = pts.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      const mx = pts[mid][0];
      if (mx === targetX) return pts[mid][1];
      if (mx < targetX) lo = mid + 1;
      else hi = mid - 1;
    }
    const i1 = Math.min(pts.length - 1, Math.max(1, lo));
    const p0 = pts[i1 - 1], p1 = pts[i1];
    const span = p1[0] - p0[0];
    if (span <= 0) return p0[1];
    const frac = (targetX - p0[0]) / span;
    return p0[1] + frac * (p1[1] - p0[1]);
  }

  function buildGroupedSeedSeries(allPlotted, runsById, weight) {
    const groupsMap = new Map();
    for (const item of allPlotted) {
      const gk = deriveRunGroupKey(item.run_id, runsById[item.run_id]);
      if (!groupsMap.has(gk)) groupsMap.set(gk, []);
      const smooth = computeEma(item.pts, weight).slice().sort((a, b) => a[0] - b[0]);
      groupsMap.get(gk).push({run_id: item.run_id, pts: smooth});
    }
    const out = [];
    for (const [groupKey, members] of groupsMap.entries()) {
      const xSet = new Set();
      for (const m of members) {
        for (const [x] of m.pts) {
          if (Number.isFinite(x)) xSet.add(x);
        }
      }
      let xs = Array.from(xSet).sort((a, b) => a - b);
      if (xs.length > 90) {
        const sampled = [];
        const step = (xs.length - 1) / 89;
        for (let i = 0; i < 90; i++) {
          sampled.push(xs[Math.min(xs.length - 1, Math.round(i * step))]);
        }
        xs = sampled;
      }
      const aggPts = [];
      for (const x of xs) {
        const ys = [];
        for (const m of members) {
          const yv = interpolateSeriesAt(m.pts, x);
          if (yv !== null && Number.isFinite(yv)) ys.push(yv);
        }
        if (ys.length === 0) continue;
        const n = ys.length;
        const mean = ys.reduce((acc, v) => acc + v, 0) / n;
        let halfCi = 0;
        if (n >= 2) {
          const s2 = ys.reduce((acc, v) => acc + (v - mean) * (v - mean), 0) / (n - 1);
          halfCi = tCrit(n - 1) * Math.sqrt(Math.max(0, s2) / n);
        }
        aggPts.push({x: x, mean: mean, lo: mean - halfCi, hi: mean + halfCi, halfCi: halfCi, n: n});
      }
      if (aggPts.length > 0) {
        out.push({
          groupKey: groupKey,
          seriesKey: "group:" + groupKey,
          runIds: members.map((m) => m.run_id),
          count: members.length,
          pts: aggPts,
        });
      }
    }
    return out;
  }

  function renderCurves(runsPayload) {
    if (chartMode === "pareto") {
      renderParetoChart(runsPayload);
      return;
    }
    if (chartMode === "pcoords") {
      renderParallelCoords(runsPayload);
      return;
    }
    $("chart-title").textContent =
      "Live Training Curves"
      + (groupBySeed ? " — Grouped Mean ± 95% CI" : "")
      + " (" + (xAxisMode === "time" ? "Wall-Time s" : "Step")
      + (emaWeight > 0 ? ", EMA=" + emaWeight.toFixed(2) : "") + ")";
    const svg = $("curve-svg");
    const legend = $("curve-legend");
    const sel = $("curve-metric-select");
    clearEl(svg);
    clearEl(legend);
    if (!runsPayload) return;

    const mergedCurves = Object.assign({}, runsPayload.curves || {}, extraCurves);
    const allKeys = new Set();
    for (const seriesMap of Object.values(mergedCurves)) {
      for (const k of Object.keys(seriesMap || {})) allKeys.add(k);
    }
    const keys = Array.from(allKeys).sort();
    const prevSel = sel.value;
    clearEl(sel);
    for (const k of keys) {
      const opt = document.createElement("option");
      opt.value = k;
      opt.textContent = k;
      sel.appendChild(opt);
    }
    if (keys.length === 0) {
      const txt = svgEl("text", {x: 320, y: 145, "text-anchor": "middle", "font-size": 13, class: "svg-muted"});
      txt.textContent = "No metrics.jsonl series recorded yet";
      svg.appendChild(txt);
      return;
    }
    const preferred = (curState && curState.metric && curState.metric.name) || "";
    const activeKey = keys.includes(prevSel) ? prevSel : (keys.includes(preferred) ? preferred : keys[0]);
    sel.value = activeKey;

    const allPlotted = [];
    for (const [rid, smap] of Object.entries(mergedCurves)) {
      if (xAxisMode === "time" && timeCurves[rid] && timeCurves[rid][activeKey] && timeCurves[rid][activeKey].length > 0) {
        allPlotted.push({run_id: rid, pts: timeCurves[rid][activeKey]});
      } else if (smap && smap[activeKey] && smap[activeKey].points && smap[activeKey].points.length > 0) {
        allPlotted.push({run_id: rid, pts: smap[activeKey].points});
      }
    }
    if (allPlotted.length === 0) return;

    const yTransform = (v) => logScaleY ? Math.log10(Math.max(1e-9, v)) : v;
    const padL = 56, padR = 18, padT = 18, padB = 34, W = 640, H = 290;
    const tip = $("curve-tip");

    if (groupBySeed) {
      const runsById = {};
      for (const r of (runsPayload.runs || [])) {
        if (r && r.run_id) runsById[r.run_id] = r;
      }
      const allGroups = buildGroupedSeedSeries(allPlotted, runsById, emaWeight);
      const visibleGroups = allGroups.filter((g) => !hiddenSeries.has(g.seriesKey));

      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (const g of visibleGroups) {
        for (const p of g.pts) {
          const tLo = yTransform(p.lo);
          const tHi = yTransform(p.hi);
          if (!Number.isFinite(tLo) || !Number.isFinite(tHi)) continue;
          if (p.x < minX) minX = p.x;
          if (p.x > maxX) maxX = p.x;
          if (tLo < minY) minY = tLo;
          if (tHi > maxY) maxY = tHi;
        }
      }
      if (!Number.isFinite(minX)) { minX = 0; maxX = 1; minY = 0; maxY = 1; }
      if (maxX === minX) maxX = minX + 1;
      if (maxY === minY) { maxY = minY + 1; minY = minY - 1; }
      const sx = (x) => padL + ((x - minX) / (maxX - minX)) * (W - padL - padR);
      const sy = (y) => H - padB - ((yTransform(y) - minY) / (maxY - minY)) * (H - padT - padB);

      for (let i = 0; i <= 4; i++) {
        const gy = padT + (i / 4) * (H - padT - padB);
        const rawVal = maxY - (i / 4) * (maxY - minY);
        const dispVal = logScaleY ? Math.pow(10, rawVal) : rawVal;
        svg.appendChild(svgEl("line", {x1: padL, y1: gy, x2: W - padR, y2: gy, class: "svg-grid"}));
        const lbl = svgEl("text", {x: padL - 6, y: gy + 4, "text-anchor": "end", "font-size": 10, class: "svg-muted"});
        lbl.textContent = fmtNum(dispVal, 4);
        svg.appendChild(lbl);

        const gx = padL + (i / 4) * (W - padL - padR);
        const stepV = minX + (i / 4) * (maxX - minX);
        const xlbl = svgEl("text", {x: gx, y: H - 10, "text-anchor": "middle", "font-size": 10, class: "svg-muted"});
        xlbl.textContent = xAxisMode === "time" ? (fmtNum(stepV, 3) + "s") : String(Math.round(stepV));
        svg.appendChild(xlbl);
      }
      svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "svg-axis"}));
      svg.appendChild(svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, class: "svg-axis"}));

      const crosshair = svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, class: "svg-crosshair", style: "display:none"});
      svg.appendChild(crosshair);

      const paletteG = getColors();
      allGroups.forEach((g, idx) => {
        const col = paletteG[idx % paletteG.length];
        const isHidden = hiddenSeries.has(g.seriesKey);
        const last = g.pts[g.pts.length - 1];
        if (!isHidden) {
          if (g.count >= 2 && g.pts.length >= 2) {
            const upper = g.pts.map((p) => sx(p.x).toFixed(1) + "," + sy(p.hi).toFixed(1));
            const lower = g.pts.slice().reverse().map((p) => sx(p.x).toFixed(1) + "," + sy(p.lo).toFixed(1));
            svg.appendChild(svgEl("polygon", {
              points: upper.concat(lower).join(" "),
              fill: col,
              "fill-opacity": 0.22,
              stroke: "none",
            }));
          }
          const meanPoly = g.pts.map((p) => sx(p.x).toFixed(1) + "," + sy(p.mean).toFixed(1)).join(" ");
          svg.appendChild(svgEl("polyline", {fill: "none", stroke: col, "stroke-width": 2.2, points: meanPoly}));
          svg.appendChild(svgEl("circle", {cx: sx(last.x).toFixed(1), cy: sy(last.mean).toFixed(1), r: 3.5, fill: col}));
        }
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "legend-chip" + (isHidden ? " hidden-series" : "");
        chip.style.color = col;
        const ciTxt = g.count >= 2 ? (" ± " + fmtNum(last.halfCi, 3)) : "";
        chip.textContent = "● " + g.groupKey + " (n=" + g.count + ", " + fmtNum(last.mean, 4) + ciTxt + ")";
        chip.addEventListener("click", () => {
          if (hiddenSeries.has(g.seriesKey)) hiddenSeries.delete(g.seriesKey);
          else hiddenSeries.add(g.seriesKey);
          renderCurves(curRuns);
        });
        legend.appendChild(chip);
      });

      const hitRect = svgEl("rect", {x: padL, y: padT, width: W - padL - padR, height: H - padT - padB, fill: "transparent"});
      hitRect.addEventListener("mousemove", (ev) => {
        if (visibleGroups.length === 0) return;
        const rect = svg.getBoundingClientRect();
        const relX = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * W;
        const clampedX = Math.max(padL, Math.min(W - padR, relX));
        const hoverX = minX + ((clampedX - padL) / (W - padL - padR)) * (maxX - minX);
        crosshair.setAttribute("x1", clampedX.toFixed(1));
        crosshair.setAttribute("x2", clampedX.toFixed(1));
        crosshair.style.display = "block";
        const xLbl = xAxisMode === "time" ? (fmtNum(hoverX, 4) + "s") : ("step ~" + Math.round(hoverX));
        const lines = [activeKey + " @ " + xLbl + " (95% CI)"];
        for (const g of visibleGroups.slice(0, 6)) {
          let bestPt = g.pts[0], bestDist = Math.abs(g.pts[0].x - hoverX);
          for (const pt of g.pts) {
            const d = Math.abs(pt.x - hoverX);
            if (d < bestDist) { bestDist = d; bestPt = pt; }
          }
          const ciS = bestPt.n >= 2 ? (" ± " + fmtNum(bestPt.halfCi, 4)) : "";
          lines.push(g.groupKey + " (n=" + bestPt.n + "): " + fmtNum(bestPt.mean, 5) + ciS);
        }
        tip.textContent = lines.join("\n");
        tip.style.display = "block";
        tip.style.left = Math.min(rect.width - 220, Math.max(8, ev.clientX - rect.left + 12)) + "px";
        tip.style.top = "12px";
      });
      hitRect.addEventListener("mouseleave", () => {
        crosshair.style.display = "none";
        tip.style.display = "none";
      });
      svg.appendChild(hitRect);
      return;
    }

    const plotted = allPlotted.filter((item) => !hiddenSeries.has(item.run_id)).map((item) => ({
      run_id: item.run_id,
      rawPts: item.pts,
      pts: computeEma(item.pts, emaWeight),
    }));
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const item of plotted) {
      for (const [x, y] of item.pts) {
        const ty = yTransform(y);
        if (!Number.isFinite(ty)) continue;
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (ty < minY) minY = ty;
        if (ty > maxY) maxY = ty;
      }
    }
    if (!Number.isFinite(minX)) { minX = 0; maxX = 1; minY = 0; maxY = 1; }
    if (maxX === minX) maxX = minX + 1;
    if (maxY === minY) { maxY = minY + 1; minY = minY - 1; }
    const sx = (x) => padL + ((x - minX) / (maxX - minX)) * (W - padL - padR);
    const sy = (y) => H - padB - ((yTransform(y) - minY) / (maxY - minY)) * (H - padT - padB);

    for (let i = 0; i <= 4; i++) {
      const gy = padT + (i / 4) * (H - padT - padB);
      const rawVal = maxY - (i / 4) * (maxY - minY);
      const dispVal = logScaleY ? Math.pow(10, rawVal) : rawVal;
      svg.appendChild(svgEl("line", {x1: padL, y1: gy, x2: W - padR, y2: gy, class: "svg-grid"}));
      const lbl = svgEl("text", {x: padL - 6, y: gy + 4, "text-anchor": "end", "font-size": 10, class: "svg-muted"});
      lbl.textContent = fmtNum(dispVal, 4);
      svg.appendChild(lbl);

      const gx = padL + (i / 4) * (W - padL - padR);
      const stepV = minX + (i / 4) * (maxX - minX);
      const xlbl = svgEl("text", {x: gx, y: H - 10, "text-anchor": "middle", "font-size": 10, class: "svg-muted"});
      xlbl.textContent = xAxisMode === "time" ? (fmtNum(stepV, 3) + "s") : String(Math.round(stepV));
      svg.appendChild(xlbl);
    }
    svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "svg-axis"}));
    svg.appendChild(svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, class: "svg-axis"}));

    const crosshair = svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, class: "svg-crosshair", style: "display:none"});
    svg.appendChild(crosshair);

    const paletteC = getColors();
    allPlotted.forEach((item, idx) => {
      const col = paletteC[idx % paletteC.length];
      const isHidden = hiddenSeries.has(item.run_id);
      const smoothPts = computeEma(item.pts, emaWeight);
      const last = smoothPts[smoothPts.length - 1];
      if (!isHidden) {
        if (emaWeight > 0) {
          const rawPoly = item.pts.map(([x, y]) => sx(x).toFixed(1) + "," + sy(y).toFixed(1)).join(" ");
          svg.appendChild(svgEl("polyline", {fill: "none", stroke: col, "stroke-opacity": 0.28, "stroke-width": 1.2, points: rawPoly}));
        }
        const polyPts = smoothPts.map(([x, y]) => sx(x).toFixed(1) + "," + sy(y).toFixed(1)).join(" ");
        svg.appendChild(svgEl("polyline", {fill: "none", stroke: col, "stroke-width": 2, points: polyPts}));
        svg.appendChild(svgEl("circle", {cx: sx(last[0]).toFixed(1), cy: sy(last[1]).toFixed(1), r: 3.5, fill: col}));
      }
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "legend-chip" + (isHidden ? " hidden-series" : "");
      chip.style.color = col;
      chip.textContent = "● " + item.run_id + " (" + fmtNum(last[1], 5) + ")";
      chip.addEventListener("click", () => {
        if (hiddenSeries.has(item.run_id)) hiddenSeries.delete(item.run_id);
        else hiddenSeries.add(item.run_id);
        renderCurves(curRuns);
      });
      legend.appendChild(chip);
    });

    const hitRect = svgEl("rect", {x: padL, y: padT, width: W - padL - padR, height: H - padT - padB, fill: "transparent"});
    hitRect.addEventListener("mousemove", (ev) => {
      if (plotted.length === 0) return;
      const rect = svg.getBoundingClientRect();
      const relX = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * W;
      const clampedX = Math.max(padL, Math.min(W - padR, relX));
      const hoverX = minX + ((clampedX - padL) / (W - padL - padR)) * (maxX - minX);
      crosshair.setAttribute("x1", clampedX.toFixed(1));
      crosshair.setAttribute("x2", clampedX.toFixed(1));
      crosshair.style.display = "block";
      const xLbl = xAxisMode === "time" ? (fmtNum(hoverX, 4) + "s") : ("step ~" + Math.round(hoverX));
      const lines = [activeKey + " @ " + xLbl];
      for (const item of plotted.slice(0, 6)) {
        let bestPt = item.pts[0], bestDist = Math.abs(item.pts[0][0] - hoverX);
        for (const pt of item.pts) {
          const d = Math.abs(pt[0] - hoverX);
          if (d < bestDist) { bestDist = d; bestPt = pt; }
        }
        const xTag = xAxisMode === "time" ? ("t=" + fmtNum(bestPt[0], 4) + "s") : ("s=" + bestPt[0]);
        lines.push(item.run_id + ": " + fmtNum(bestPt[1], 5) + " (" + xTag + ")");
      }
      tip.textContent = lines.join("\n");
      tip.style.display = "block";
      tip.style.left = Math.min(rect.width - 210, Math.max(8, ev.clientX - rect.left + 12)) + "px";
      tip.style.top = "12px";
    });
    hitRect.addEventListener("mouseleave", () => {
      crosshair.style.display = "none";
      tip.style.display = "none";
    });
    svg.appendChild(hitRect);
  }

  $("curve-metric-select").addEventListener("change", () => renderCurves(curRuns));
  $("curve-ema-slider").addEventListener("input", (ev) => {
    emaWeight = Number(ev.target.value) || 0;
    $("curve-ema-val").textContent = emaWeight.toFixed(2);
    renderCurves(curRuns);
  });
  $("curve-xaxis-toggle").addEventListener("click", async () => {
    xAxisMode = xAxisMode === "step" ? "time" : "step";
    $("curve-xaxis-toggle").setAttribute("aria-pressed", xAxisMode === "time" ? "true" : "false");
    if (xAxisMode === "time" && curRuns && curRuns.curves) {
      await ensureTimeCurvesFor(Object.keys(curRuns.curves));
    }
    renderCurves(curRuns);
  });
  $("curve-log-toggle").addEventListener("click", () => {
    logScaleY = !logScaleY;
    $("curve-log-toggle").setAttribute("aria-pressed", logScaleY ? "true" : "false");
    renderCurves(curRuns);
  });
  if ($("curve-group-toggle")) {
    $("curve-group-toggle").addEventListener("click", () => {
      groupBySeed = !groupBySeed;
      $("curve-group-toggle").setAttribute("aria-pressed", groupBySeed ? "true" : "false");
      renderCurves(curRuns);
    });
  }
  function syncChartModeControls() {
    $("curve-mode-toggle").setAttribute("aria-pressed", chartMode === "pareto" ? "true" : "false");
    if ($("curve-mode-pcoords")) {
      $("curve-mode-pcoords").setAttribute("aria-pressed", chartMode === "pcoords" ? "true" : "false");
    }
    const showCurveCtls = chartMode === "curves" ? "inline-flex" : "none";
    $("curve-log-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
    $("curve-xaxis-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
    if ($("curve-group-toggle")) {
      $("curve-group-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
    }
    $("curve-metric-select").style.display = chartMode === "curves" ? "inline-block" : "none";
    const emaWrap = $("curve-ema-slider") && $("curve-ema-slider").parentElement;
    if (emaWrap) emaWrap.style.display = showCurveCtls;
  }

  $("curve-mode-toggle").addEventListener("click", () => {
    chartMode = chartMode === "pareto" ? "curves" : "pareto";
    syncChartModeControls();
    renderCurves(curRuns);
  });
  if ($("curve-mode-pcoords")) {
    $("curve-mode-pcoords").addEventListener("click", () => {
      chartMode = chartMode === "pcoords" ? "curves" : "pcoords";
      syncChartModeControls();
      renderCurves(curRuns);
    });
  }

  function updateSortIndicators() {
    document.querySelectorAll("th.sortable").forEach((th) => {
      const col = th.getAttribute("data-sort");
      if (!th.getAttribute("data-base-label")) {
        th.setAttribute("data-base-label", th.textContent.trim());
      }
      const base = th.getAttribute("data-base-label");
      if (col === sortCol) {
        th.setAttribute("aria-sort", sortAsc ? "ascending" : "descending");
        th.textContent = base + (sortAsc ? " ▲" : " ▼");
      } else {
        th.setAttribute("aria-sort", "none");
        th.textContent = base;
      }
    });
  }

  function renderRunsTable(runsPayload) {
    if (!runsPayload) return;
    curRuns = runsPayload;
    const allRuns = activeQueryRuns != null ? activeQueryRuns : (runsPayload.runs || []);

    const selA = $("diff-a"), selB = $("diff-b");
    const prevA = selA.value, prevB = selB.value;
    clearEl(selA); clearEl(selB);
    for (const r of allRuns) {
      const optA = document.createElement("option"); optA.value = r.run_id; optA.textContent = r.run_id;
      const optB = document.createElement("option"); optB.value = r.run_id; optB.textContent = r.run_id;
      selA.appendChild(optA); selB.appendChild(optB);
    }
    if (allRuns.length >= 2) {
      selA.value = (prevA && allRuns.some((r) => r.run_id === prevA)) ? prevA : allRuns[allRuns.length - 1].run_id;
      selB.value = (prevB && allRuns.some((r) => r.run_id === prevB)) ? prevB : allRuns[0].run_id;
    }

    const q = (($("runs-search") && $("runs-search").value) || "").trim().toLowerCase();
    const stFilt = (($("runs-state-filter") && $("runs-state-filter").value) || "").trim().toLowerCase();
    let filtered = allRuns.filter((r) => {
      if (stFilt && String(r.state || "").toLowerCase() !== stFilt) return false;
      if (q) {
        const hay = (String(r.run_id || "") + " " + String(r.name || "")).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (sortCol) {
      filtered = filtered.slice().sort((a, b) => {
        const va = a[sortCol], vb = b[sortCol];
        if (va == null && vb == null) return 0;
        if (va == null) return 1;
        if (vb == null) return -1;
        if (typeof va === "number" && typeof vb === "number") return sortAsc ? (va - vb) : (vb - va);
        return sortAsc ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(va));
      });
    }
    updateSortIndicators();

    const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    if (runsPage > totalPages) runsPage = totalPages;
    if (runsPage < 1) runsPage = 1;
    const slice = filtered.slice((runsPage - 1) * PAGE_SIZE, runsPage * PAGE_SIZE);

    $("runs-meta").textContent = filtered.length + "/" + allRuns.length + " run(s) | " + (runsPayload.pareto_frontier || []).length + " Pareto";
    $("runs-page-info").textContent = "Page " + runsPage + " / " + totalPages;
    $("runs-prev").disabled = runsPage <= 1;
    $("runs-next").disabled = runsPage >= totalPages;

    const tbody = $("runs-tbody");
    clearEl(tbody);
    for (const r of slice) {
      const tr = document.createElement("tr");
      tr.className = "run-row";
      tr.tabIndex = 0;
      tr.setAttribute("aria-label", "Inspect run " + String(r.run_id || ""));
      tr.addEventListener("click", (ev) => {
        if (ev.target && ev.target.tagName && ev.target.tagName.toUpperCase() === "BUTTON") return;
        openRunDrawer(r.run_id);
      });
      tr.addEventListener("keydown", (ev) => {
        if (ev.target && ev.target.tagName && ev.target.tagName.toUpperCase() === "BUTTON") return;
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          openRunDrawer(r.run_id);
        }
      });
      const cells = [
        r.run_id,
        r.name || "-",
        r.state || "-",
        r.seed != null ? String(r.seed) : "-",
        r.metric_value != null ? fmtNum(r.metric_value, 6) : "-",
        r.metric_source || "-",
        r.discrepancy != null ? fmtNum(r.discrepancy, 4) : "-",
        r.constraints_ok === false ? "FAIL" : (r.constraints_ok === true ? "PASS" : "-"),
        r.duration_s != null ? (fmtNum(r.duration_s, 4) + "s") : "-",
        r.pareto ? "YES" : "-",
      ];
      cells.forEach((txt, i) => {
        const td = document.createElement("td");
        if (i === 0) {
          const code = document.createElement("code");
          code.textContent = txt;
          td.appendChild(code);
        } else if (i === 7 && txt !== "-") {
          const b = document.createElement("span");
          b.className = "badge " + (txt === "PASS" ? "ok" : "crit");
          b.textContent = txt;
          td.appendChild(b);
        } else {
          td.textContent = txt;
        }
        tr.appendChild(td);
      });
      const tdAct = document.createElement("td");
      const bA = document.createElement("button");
      bA.className = "btn"; bA.type = "button"; bA.textContent = "A";
      bA.addEventListener("click", (ev) => { ev.stopPropagation(); selA.value = r.run_id; });
      const bB = document.createElement("button");
      bB.className = "btn"; bB.type = "button"; bB.textContent = "B";
      bB.style.marginLeft = "4px";
      bB.addEventListener("click", (ev) => {
        ev.stopPropagation();
        selB.value = r.run_id;
        switchTab("compare");
        loadDiff();
      });
      tdAct.appendChild(bA); tdAct.appendChild(bB);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
    renderCurves(runsPayload);
    renderVisualCompare(runsPayload);
  }

  $("runs-search").addEventListener("input", () => { runsPage = 1; renderRunsTable(curRuns); });
  $("runs-state-filter").addEventListener("change", () => { runsPage = 1; renderRunsTable(curRuns); });
  $("runs-prev").addEventListener("click", () => { if (runsPage > 1) { runsPage--; renderRunsTable(curRuns); } });
  $("runs-next").addEventListener("click", () => { runsPage++; renderRunsTable(curRuns); });

  async function applyRunQueryDsl() {
    const inp = $("runs-query-input");
    const stat = $("runs-query-status");
    const expr = (inp ? inp.value : "").trim();
    activeQueryExpr = expr;
    if (!expr) {
      activeQueryRuns = null;
      if (stat) stat.textContent = "";
      runsPage = 1;
      renderRunsTable(curRuns);
      return;
    }
    if (STATIC_SNAPSHOT) {
      if (stat) stat.textContent = "SQL query DSL requires live `nn ui`; use the search box in static export.";
      return;
    }
    try {
      const resp = await fetch(apiUrl("/api/query?q=" + encodeURIComponent(expr) + "&limit=200"));
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        if (stat) stat.textContent = "Query error: " + String(data.error || resp.statusText);
        return;
      }
      activeQueryRuns = Array.isArray(data.runs) ? data.runs : [];
      if (stat) stat.textContent = "Matched " + activeQueryRuns.length + " / " + String(data.total_scanned || 0) + " run(s)";
      runsPage = 1;
      renderRunsTable(curRuns);
    } catch (err) {
      if (stat) stat.textContent = "Query request failed: " + String(err);
    }
  }
  if ($("btn-runs-query")) $("btn-runs-query").addEventListener("click", applyRunQueryDsl);
  if ($("btn-runs-query-clear")) {
    $("btn-runs-query-clear").addEventListener("click", () => {
      if ($("runs-query-input")) $("runs-query-input").value = "";
      activeQueryExpr = "";
      activeQueryRuns = null;
      if ($("runs-query-status")) $("runs-query-status").textContent = "";
      runsPage = 1;
      renderRunsTable(curRuns);
    });
  }
  if ($("runs-query-input")) {
    $("runs-query-input").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") applyRunQueryDsl();
    });
  }

  function triggerSort(th) {
    const col = th.getAttribute("data-sort");
    if (sortCol === col) sortAsc = !sortAsc;
    else { sortCol = col; sortAsc = true; }
    renderRunsTable(curRuns);
  }
  document.querySelectorAll("th.sortable").forEach((th) => {
    th.addEventListener("click", () => triggerSort(th));
    th.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        triggerSort(th);
      }
    });
  });

  function closeRunDrawer() {
    const dr = $("run-drawer");
    if (!dr) return;
    const wasOpen = dr.classList.contains("open");
    dr.classList.remove("open");
    dr.setAttribute("aria-hidden", "true");
    dr.setAttribute("inert", "");
    $("run-drawer-backdrop").classList.remove("open");
    drawerRunId = null;
    if (wasOpen && drawerPrevFocus && typeof drawerPrevFocus.focus === "function") {
      try { drawerPrevFocus.focus(); } catch (_) {}
    }
    drawerPrevFocus = null;
  }
  $("drawer-close-btn").addEventListener("click", closeRunDrawer);
  $("run-drawer-backdrop").addEventListener("click", closeRunDrawer);
  $("run-drawer").addEventListener("keydown", (ev) => {
    if (ev.key !== "Tab") return;
    const dr = $("run-drawer");
    if (!dr || !dr.classList.contains("open")) return;
    const focusables = Array.from(dr.querySelectorAll('button:not([disabled]):not([style*="display: none"]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'))
      .filter((el) => el.offsetParent !== null);
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (ev.shiftKey && document.activeElement === first) {
      ev.preventDefault();
      last.focus();
    } else if (!ev.shiftKey && document.activeElement === last) {
      ev.preventDefault();
      first.focus();
    }
  });

  function addDrawerSection(container, title, objOrText) {
    const h = document.createElement("div");
    h.style.fontWeight = "700";
    h.style.fontSize = "0.84rem";
    h.textContent = title;
    container.appendChild(h);
    const pre = document.createElement("pre");
    pre.className = "drawer-pre";
    pre.textContent = typeof objOrText === "string" ? objOrText : JSON.stringify(objOrText, null, 2);
    container.appendChild(pre);
  }

  async function openRunDrawer(runId) {
    const dr = $("run-drawer");
    if (!dr.classList.contains("open")) {
      drawerPrevFocus = document.activeElement;
    }
    drawerRunId = runId;
    $("drawer-title").textContent = "Run Inspector: " + runId;
    const body = $("drawer-body");
    const plotBtn = $("drawer-plot-btn");
    clearEl(body);
    plotBtn.style.display = "none";
    dr.removeAttribute("inert");
    dr.setAttribute("aria-hidden", "false");
    dr.classList.add("open");
    $("run-drawer-backdrop").classList.add("open");
    try { $("drawer-close-btn").focus(); } catch (_) {}

    if (STATIC_SNAPSHOT) {
      const r = (curRuns && curRuns.runs || []).find((x) => x.run_id === runId);
      addDrawerSection(body, "Run Snapshot (Static Export)", r || {error: "Run metadata not in snapshot"});
      return;
    }

    const loading = document.createElement("div");
    loading.className = "muted";
    loading.textContent = "Loading run detail & curve...";
    body.appendChild(loading);

    try {
      const [detR, curR] = await Promise.all([
        fetch(apiUrl("/api/run/" + encodeURIComponent(runId))),
        fetch(apiUrl("/api/curve/" + encodeURIComponent(runId))),
      ]);
      clearEl(body);
      if (detR.ok) {
        const det = await detR.json();
        if (det.score) addDrawerSection(body, "Independent Score (score.json)", det.score);
        if (det.export_check) addDrawerSection(body, "Export Parity Check", det.export_check);
        if (det.manifest) addDrawerSection(body, "Manifest (manifest.json)", det.manifest);
        if (det.result) addDrawerSection(body, "Trainer Result (result.json)", det.result);
        if (det.stdout_tail) addDrawerSection(body, "Scrubbed Output Tail (" + (det.stdout_source || "log") + ")", det.stdout_tail);
        if (!det.score && !det.manifest && !det.result && !det.stdout_tail) {
          addDrawerSection(body, "Run Detail", det);
        }
      } else {
        addDrawerSection(body, "Error", "Failed to load /api/run/" + runId + " (" + detR.status + ")");
      }
      if (curR.ok) {
        const cd = await curR.json();
        if (cd && cd.series && Object.keys(cd.series).length > 0) {
          plotBtn.style.display = "inline-block";
          plotBtn.onclick = () => {
            extraCurves[runId] = cd.series;
            if (cd.time_series) timeCurves[runId] = cd.time_series;
            hiddenSeries.delete(runId);
            closeRunDrawer();
            switchTab("overview");
            renderCurves(curRuns);
          };
        }
      }
    } catch (err) {
      clearEl(body);
      addDrawerSection(body, "Fetch Error", String(err));
    }
  }

  function artifactSrcUrl(runId, filename) {
    const key = String(runId) + "/" + String(filename);
    if (STATIC_SNAPSHOT && STATIC_SNAPSHOT.static_artifacts && typeof STATIC_SNAPSHOT.static_artifacts[key] === "string") {
      const uri = STATIC_SNAPSHOT.static_artifacts[key];
      if (uri.startsWith("data:image/")) return uri;
      return "";
    }
    if (STATIC_SNAPSHOT) return "";
    const encodedRel = String(filename).split("/").map(encodeURIComponent).join("/");
    return apiUrl("/api/artifact/" + encodeURIComponent(String(runId)) + "/" + encodedRel);
  }

  function renderVisualColumn(colEl, label, run) {
    clearEl(colEl);
    const hdr = document.createElement("div");
    hdr.style.display = "flex";
    hdr.style.justifyContent = "space-between";
    hdr.style.alignItems = "center";
    const strong = document.createElement("strong");
    strong.textContent = label + ": " + (run ? run.run_id : "-");
    hdr.appendChild(strong);
    const sc = document.createElement("span");
    sc.className = "badge " + (run && run.independently_scored ? "ok" : "info");
    sc.textContent = (run && run.metric_value != null) ? ("score " + fmtNum(run.metric_value, 6)) : "unscored";
    hdr.appendChild(sc);
    colEl.appendChild(hdr);

    const arts = (run && Array.isArray(run.visual_artifacts)) ? run.visual_artifacts : [];
    if (arts.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "No registered visual artifacts for this run.";
      colEl.appendChild(empty);
      return;
    }
    for (const art of arts) {
      const card = document.createElement("div");
      card.className = "vis-card";
      const src = artifactSrcUrl(run.run_id, art.filename);
      if (src) {
        const img = document.createElement("img");
        img.className = "vis-img";
        img.src = src;
        img.alt = String(run.run_id) + " / " + String(art.filename);
        img.loading = "lazy";
        card.appendChild(img);
      } else {
        const na = document.createElement("div");
        na.className = "muted";
        na.textContent = "Artifact preview unavailable in static export (exceeded inline size cap).";
        card.appendChild(na);
      }
      const meta = document.createElement("div");
      meta.className = "vis-meta";
      const fn = document.createElement("span");
      fn.textContent = String(art.filename || "");
      const info = document.createElement("span");
      const shaShort = art.sha256 ? String(art.sha256).slice(0, 12) : "n/a";
      const bytesTxt = (art.size_bytes != null) ? (String(art.size_bytes) + " B") : "";
      info.textContent = String(art.mime || "") + " | " + bytesTxt + " | sha256:" + shaShort;
      meta.appendChild(fn);
      meta.appendChild(info);
      card.appendChild(meta);
      colEl.appendChild(card);
    }
  }

  function renderVisualCompare(runsPayload) {
    const selB = $("vis-before"), selA = $("vis-after");
    const meta = $("vis-meta"), deltaEl = $("vis-delta");
    const colB = $("vis-col-before"), colA = $("vis-col-after");
    if (!selB || !selA) return;
    const allRuns = (runsPayload && Array.isArray(runsPayload.runs)) ? runsPayload.runs : [];
    const visRuns = allRuns.filter((r) => Array.isArray(r.visual_artifacts) && r.visual_artifacts.length > 0);
    const prevB = selB.value, prevA = selA.value;
    clearEl(selB); clearEl(selA);
    if (visRuns.length === 0) {
      meta.textContent = "No registered visual artifacts yet";
      deltaEl.textContent = "";
      renderVisualColumn(colB, "Before", null);
      renderVisualColumn(colA, "After", null);
      return;
    }
    meta.textContent = visRuns.length + " run(s) with verified visual artifacts";
    for (const r of visRuns) {
      const o1 = document.createElement("option");
      o1.value = r.run_id; o1.textContent = r.run_id + " (" + r.visual_artifacts.length + ")";
      const o2 = document.createElement("option");
      o2.value = r.run_id; o2.textContent = r.run_id + " (" + r.visual_artifacts.length + ")";
      selB.appendChild(o1); selA.appendChild(o2);
    }
    const ids = visRuns.map((r) => r.run_id);
    selB.value = ids.includes(prevB) ? prevB : visRuns[visRuns.length - 1].run_id;
    selA.value = ids.includes(prevA) ? prevA : visRuns[0].run_id;

    const byId = {};
    for (const r of visRuns) byId[r.run_id] = r;
    const beforeRun = byId[selB.value] || visRuns[visRuns.length - 1];
    const afterRun = byId[selA.value] || visRuns[0];
    renderVisualColumn(colB, "Before", beforeRun);
    renderVisualColumn(colA, "After", afterRun);
    if (beforeRun && afterRun && typeof beforeRun.metric_value === "number" && typeof afterRun.metric_value === "number") {
      const d = afterRun.metric_value - beforeRun.metric_value;
      deltaEl.textContent = "Verified metric delta (After - Before): " + (d >= 0 ? "+" : "") + fmtNum(d, 5);
    } else {
      deltaEl.textContent = "";
    }
  }
  $("vis-before").addEventListener("change", () => renderVisualCompare(curRuns));
  $("vis-after").addEventListener("change", () => renderVisualCompare(curRuns));

  function renderLineage(lin) {
    if (!lin) return;
    curLineage = lin;
    const svg = $("lineage-svg");
    const extra = $("lineage-extra");
    const campSel = $("lineage-campaign-select");
    const lTip = $("lineage-tip");
    const lDetail = $("lineage-detail");
    clearEl(svg); clearEl(extra);
    if (lDetail) lDetail.style.display = "none";

    const camps = lin.campaigns || [];
    const prevCamp = campSel.value;
    clearEl(campSel);
    for (const cItem of camps) {
      const o = document.createElement("option");
      o.value = cItem.name;
      o.textContent = cItem.name;
      campSel.appendChild(o);
    }
    if (camps.length === 0) {
      campSel.style.display = "none";
      $("lineage-meta").textContent = "no campaigns yet";
      const t = svgEl("text", {x: 320, y: 120, "text-anchor": "middle", "font-size": 13, class: "svg-muted"});
      t.textContent = "Run an nnloop campaign to view linear / MAP-Elites / UCT lineage";
      svg.appendChild(t);
    } else {
      campSel.style.display = camps.length > 1 ? "inline-block" : "none";
      const chosenName = camps.some((x) => x.name === prevCamp) ? prevCamp : camps[0].name;
      campSel.value = chosenName;
      const c = camps.find((x) => x.name === chosenName) || camps[0];
      $("lineage-meta").textContent = c.name + " [" + c.topology + "]";
      const uctNodes = (c.uct_tree && Array.isArray(c.uct_tree.nodes)) ? c.uct_tree.nodes : null;
      const nodes = uctNodes || (c.nodes || []);
      const pos = {};
      const cols = Math.max(1, nodes.length);
      nodes.forEach((n, idx) => {
        const nid = n.id || ("n" + idx);
        const x = 40 + (idx / Math.max(1, cols - 1)) * 560;
        const depth = (n.depth != null) ? n.depth : (n.status === "keep" || n.status === "baseline" ? 0 : 1);
        const y = 60 + Math.min(3, depth) * 52 + ((idx % 2) * 14);
        pos[nid] = {x, y, n};
      });
      nodes.forEach((n, idx) => {
        const nid = n.id || ("n" + idx);
        const pid = n.parent_id || n.parent;
        if (pid && pos[pid] && pos[nid]) {
          svg.appendChild(svgEl("line", {
            x1: pos[pid].x, y1: pos[pid].y, x2: pos[nid].x, y2: pos[nid].y,
            "stroke-width": 1.6, class: "svg-axis"
          }));
        }
      });
      Object.values(pos).forEach(({x, y, n}) => {
        const st = String(n.state || n.status || "draft");
        const isGood = (st === "keep" || st === "improve" || st === "baseline");
        const isDebug = (st === "debug");
        const isFail = (st === "crash" || st === "pruned");
        const fill = isGood ? "#22c55e" : (isDebug ? "#f59e0b" : (isFail ? "#ef4444" : "#38bdf8"));
        let nodeEl;
        if (isFail) {
          nodeEl = svgEl("rect", {
            x: x - 8, y: y - 8, width: 16, height: 16, rx: 2,
            fill: fill, "stroke-dasharray": "3,2", class: "svg-node",
            tabindex: "0", role: "button", "aria-label": String(n.label || n.id || st) + " " + st,
          });
        } else if (isDebug) {
          const dPts = [
            x + "," + (y - 10),
            (x + 10) + "," + y,
            x + "," + (y + 10),
            (x - 10) + "," + y,
          ].join(" ");
          nodeEl = svgEl("polygon", {
            points: dPts, fill: fill, "stroke-dasharray": "2,1", class: "svg-node",
            tabindex: "0", role: "button", "aria-label": String(n.label || n.id || st) + " " + st,
          });
        } else {
          nodeEl = svgEl("circle", {
            cx: x, cy: y, r: isGood ? 9.5 : 8, fill: fill,
            "stroke-dasharray": isGood ? "none" : "4,2",
            class: "svg-node", tabindex: "0", role: "button",
            "aria-label": String(n.label || n.id || st) + " " + st,
          });
        }
        const tipLines = [
          String(n.label || n.id || st) + " [" + st + "]",
          "commit: " + String(n.commit || "-"),
          "score: " + (n.score != null ? fmtNum(Number(n.score), 6) : "-") + (n.delta != null ? (" (delta " + fmtNum(Number(n.delta), 5) + ")") : ""),
        ];
        if (n.why) tipLines.push("why: " + String(n.why));
        const showNodeTip = () => {
          if (!lTip) return;
          lTip.textContent = tipLines.join("\n");
          lTip.style.display = "block";
          lTip.style.left = Math.min(340, Math.max(8, x + 12)) + "px";
          lTip.style.top = Math.max(8, y - 16) + "px";
        };
        const selectNode = () => {
          svg.querySelectorAll(".svg-node").forEach((el) => el.classList.remove("selected"));
          nodeEl.classList.add("selected");
          if (lDetail) {
            lDetail.style.display = "block";
            lDetail.textContent = tipLines.join(" | ");
          }
        };
        nodeEl.addEventListener("mouseenter", showNodeTip);
        nodeEl.addEventListener("focus", showNodeTip);
        nodeEl.addEventListener("mouseleave", () => { if (lTip) lTip.style.display = "none"; });
        nodeEl.addEventListener("blur", () => { if (lTip) lTip.style.display = "none"; });
        nodeEl.addEventListener("click", selectNode);
        nodeEl.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); selectNode(); }
        });
        svg.appendChild(nodeEl);
        if (isFail) {
          const xMark = svgEl("text", {x: x, y: y + 4, "text-anchor": "middle", "font-size": 10, fill: "#ffffff", "pointer-events": "none", "font-weight": "700"});
          xMark.textContent = "X";
          svg.appendChild(xMark);
        } else if (isGood) {
          const okRing = svgEl("circle", {cx: x, cy: y, r: 12, fill: "none", stroke: "#22c55e", "stroke-width": 1.2, "pointer-events": "none"});
          svg.appendChild(okRing);
        }
        const lbl = svgEl("text", {x: x, y: y - 14, "text-anchor": "middle", "font-size": 10, class: "svg-label"});
        lbl.textContent = String(n.label || n.id || st).slice(0, 14);
        svg.appendChild(lbl);
      });

      if (c.map_elites && Array.isArray(c.map_elites.islands)) {
        const grid = document.createElement("div");
        grid.className = "island-grid";
        c.map_elites.islands.forEach((island, idx) => {
          const ic = document.createElement("div");
          ic.className = "island-card";
          const h = document.createElement("div");
          h.style.fontWeight = "700"; h.style.fontSize = "0.8rem";
          h.textContent = "Island " + idx + " (" + island.length + " elites)";
          ic.appendChild(h);
          island.forEach((el) => {
            const chip = document.createElement("span");
            chip.className = "cell-chip";
            chip.textContent = "[" + (el.cell || []).join(",") + "] " + fmtNum(el.score, 4);
            ic.appendChild(chip);
          });
          grid.appendChild(ic);
        });
        extra.appendChild(grid);
      }
    }

    const fm = lin.failure_memory || [];
    const ls = lin.lessons || [];
    $("dead-meta").textContent = fm.length + " dead end(s), " + ls.length + " lesson(s)";
    const dl = $("dead-list");
    clearEl(dl);
    if (fm.length === 0 && ls.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "No negative results or lessons recorded yet.";
      dl.appendChild(empty);
    } else {
      fm.forEach((row) => {
        const div = document.createElement("div");
        div.className = "dead-item";
        const b = document.createElement("strong");
        b.textContent = String(row.failed_change || "dead end");
        div.appendChild(b);
        const p = document.createElement("div");
        p.className = "muted";
        p.textContent = String(row.evidence || "") + (row.condition ? (" | regime: " + row.condition) : "");
        div.appendChild(p);
        dl.appendChild(div);
      });
      ls.forEach((row) => {
        const div = document.createElement("div");
        div.className = "dead-item";
        const b = document.createElement("span");
        b.className = "badge info";
        b.textContent = "LESSON (" + String(row.failure_class || "rule") + ")";
        div.appendChild(b);
        div.appendChild(document.createTextNode(" " + String(row.rule || "")));
        dl.appendChild(div);
      });
    }
  }
  $("lineage-campaign-select").addEventListener("change", () => renderLineage(curLineage));

  async function runTraceSearch() {
    const out = $("trace-results");
    const meta = $("trace-meta");
    clearEl(out);
    if (STATIC_SNAPSHOT) {
      const msg = document.createElement("div");
      msg.className = "muted";
      msg.textContent = "Trace search requires live `nn ui` server.";
      out.appendChild(msg);
      return;
    }
    const q = ($("trace-search-input").value || "").trim();
    try {
      const resp = await fetch(apiUrl("/api/traces?q=" + encodeURIComponent(q) + "&regex=" + (traceRegex ? "1" : "0") + "&limit=30"));
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        meta.textContent = "error";
        const err = document.createElement("div");
        err.className = "dead-item";
        err.textContent = "Trace search error: " + String(data.error || resp.statusText);
        out.appendChild(err);
        return;
      }
      const matches = Array.isArray(data.matches) ? data.matches : [];
      meta.textContent = matches.length + " match(es) across " + String(data.traces_scanned || 0) + " trace(s)";
      if (matches.length === 0) {
        const empty = document.createElement("div");
        empty.className = "muted";
        empty.textContent = "No matching traces found.";
        out.appendChild(empty);
        return;
      }
      for (const m of matches) {
        const item = document.createElement("div");
        item.className = "dead-item";
        const head = document.createElement("div");
        const badge = document.createElement("span");
        badge.className = "badge " + (m.status === "keep" ? "ok" : (m.status === "crash" ? "crit" : "info"));
        badge.textContent = String(m.status || "trace");
        head.appendChild(badge);
        head.appendChild(document.createTextNode(" " + String(m.campaign || "") + " iter " + String(m.iteration != null ? m.iteration : "?") + " — " + String(m.hypothesis || "")));
        item.appendChild(head);
        if (m.snippet) {
          const sn = document.createElement("div");
          sn.className = "muted";
          sn.style.fontFamily = "var(--mono)";
          sn.textContent = String(m.snippet);
          item.appendChild(sn);
        }
        out.appendChild(item);
      }
    } catch (err) {
      meta.textContent = "failed";
      const d = document.createElement("div");
      d.className = "dead-item";
      d.textContent = "Trace search failed: " + String(err);
      out.appendChild(d);
    }
  }
  $("trace-regex-toggle").addEventListener("click", () => {
    traceRegex = !traceRegex;
    $("trace-regex-toggle").setAttribute("aria-pressed", traceRegex ? "true" : "false");
  });
  $("btn-trace-search").addEventListener("click", runTraceSearch);
  $("trace-search-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") runTraceSearch();
  });

  async function loadDiff() {
    const out = $("diff-output");
    const stat = $("diff-stat");
    const compBox = $("compare-summary");
    clearEl(out);
    clearEl(compBox);
    compBox.style.display = "none";
    if (STATIC_SNAPSHOT) {
      stat.textContent = "Diff & live comparison require live `nn ui` server (disabled in static offline export).";
      return;
    }
    const a = $("diff-a").value;
    const b = $("diff-b").value;
    if (!a || !b) return;
    try {
      const [diffR, compR] = await Promise.all([
        fetch(apiUrl("/api/diff?a=" + encodeURIComponent(a) + "&b=" + encodeURIComponent(b))),
        fetch(apiUrl("/api/compare?a=" + encodeURIComponent(a) + "&b=" + encodeURIComponent(b))),
      ]);
      if (compR.ok) {
        const cd = await compR.json();
        if (cd && cd.ok && cd.decision) {
          compBox.style.display = "grid";
          const dec = cd.decision;
          const top = document.createElement("div");
          const vb = document.createElement("span");
          const verdict = String(dec.verdict || dec.decision || dec.better || "compared");
          vb.className = "badge " + (verdict === "b" || verdict === "keep" ? "ok" : "info");
          vb.textContent = "DECISION: " + verdict.toUpperCase();
          top.appendChild(vb);
          top.appendChild(document.createTextNode(" A=" + a + " (" + (cd.a_values || []).map((v) => fmtNum(v, 5)).join(",") + ") vs B=" + b + " (" + (cd.b_values || []).map((v) => fmtNum(v, 5)).join(",") + ")"));
          compBox.appendChild(top);
          if (dec.reason || dec.summary) {
            const rEl = document.createElement("div");
            rEl.className = "muted";
            rEl.textContent = String(dec.reason || dec.summary);
            compBox.appendChild(rEl);
          }
        }
      }
      const data = await diffR.json();
      if (!diffR.ok || !data.ok) {
        stat.textContent = "Error: " + String(data.error || diffR.statusText);
        return;
      }
      stat.textContent = String(data.diffstat || "(no changes)");
      const lines = String(data.patch || "").split("\n");
      for (const ln of lines) {
        const div = document.createElement("div");
        if (ln.startsWith("+") && !ln.startsWith("+++")) div.className = "diff-add";
        else if (ln.startsWith("-") && !ln.startsWith("---")) div.className = "diff-del";
        else if (ln.startsWith("@@")) div.className = "diff-hunk";
        div.textContent = ln;
        out.appendChild(div);
      }
    } catch (err) {
      stat.textContent = "Diff fetch failed: " + String(err);
    }
  }
  $("btn-diff").addEventListener("click", loadDiff);

  function renderCompliance(comp) {
    if (!comp) return;
    curCompliance = comp;
    const vac = comp.grader_vaccine || {};
    const vBadge = $("comp-vaccine-badge");
    const vList = $("comp-vaccine-list");
    clearEl(vList);
    if (!vac.available) {
      vBadge.textContent = "not run";
      vBadge.className = "badge info";
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "Run `nn grader-check` to test evaluator hardening against 7 exploit probes.";
      vList.appendChild(m);
    } else {
      const ok = !!vac.ok || vac.passed === vac.total;
      vBadge.textContent = ok ? "PASS" : "FAIL";
      vBadge.className = "badge " + (ok ? "ok" : "crit");
      const probes = Array.isArray(vac.probes) ? vac.probes : (Array.isArray(vac.results) ? vac.results : []);
      if (probes.length === 0) {
        const d = document.createElement("div");
        d.className = "dead-item";
        d.textContent = JSON.stringify(vac);
        vList.appendChild(d);
      } else {
        for (const pr of probes) {
          const d = document.createElement("div");
          d.className = "dead-item";
          const b = document.createElement("span");
          b.className = "badge " + (pr.passed || pr.ok ? "ok" : "crit");
          b.textContent = (pr.passed || pr.ok) ? "PASS" : "FAIL";
          d.appendChild(b);
          d.appendChild(document.createTextNode(" " + String(pr.name || pr.probe || "probe") + (pr.detail ? (": " + String(pr.detail)) : "")));
          vList.appendChild(d);
        }
      }
    }

    const cap = comp.capsule || {};
    const cBadge = $("comp-capsule-badge");
    const cList = $("comp-capsule-list");
    clearEl(cList);
    if (!cap.available) {
      cBadge.textContent = "not generated";
      cBadge.className = "badge info";
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "Run `nn capsule scorecard` to generate a compliance capsule scorecard.";
      cList.appendChild(m);
    } else {
      cBadge.textContent = String(cap.status || (cap.ok ? "PASS" : "REVIEW"));
      cBadge.className = "badge " + (cap.ok ? "ok" : "warn");
      const d = document.createElement("pre");
      d.className = "drawer-pre";
      d.textContent = JSON.stringify(cap, null, 2);
      cList.appendChild(d);
    }

    const ospo = comp.ospo || {};
    const oMeta = $("comp-ospo-meta");
    const oList = $("comp-ospo-findings");
    clearEl(oList);
    const findings = Array.isArray(ospo.findings) ? ospo.findings : [];
    oMeta.textContent = ospo.available ? (findings.length + " finding(s) | policy=" + String(ospo.policy || "commercial")) : "not run";
    if (!ospo.available || findings.length === 0) {
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = ospo.available ? "Zero OSPO/CVE findings." : "Run `nn audit-stack` to populate CVE & license findings.";
      oList.appendChild(m);
    } else {
      for (const f of findings) {
        const d = document.createElement("div");
        d.className = "dead-item";
        const sev = String(f.severity || "info").toLowerCase();
        const b = document.createElement("span");
        b.className = "badge " + (sev === "critical" ? "crit" : (sev === "high" || sev === "warning" ? "warn" : "info"));
        b.textContent = sev.toUpperCase() + (f.waived ? " [WAIVED]" : "");
        d.appendChild(b);
        d.appendChild(document.createTextNode(" " + String(f.rule_id || f.code || "RULE") + " — " + String(f.message || f.package || f.title || "")));
        oList.appendChild(d);
      }
    }
  }

  function renderRadar(rad) {
    if (!rad) return;
    curRadar = rad;
    $("radar-meta").textContent = rad.available ? ("updated " + String(rad.generated_at || "recent")) : "idle";
    $("radar-summary").textContent = String(rad.summary || (rad.available ? "Ecosystem Radar digest loaded." : "No Ecosystem Radar brief generated yet. Run `nn radar check` to scan."));
    const list = $("radar-items");
    clearEl(list);
    const items = Array.isArray(rad.items) ? rad.items : [];
    if (items.length === 0) {
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "No radar advisories or findings to display.";
      list.appendChild(m);
      return;
    }
    for (const it of items) {
      const d = document.createElement("div");
      d.className = "dead-item";
      const sev = String(it.severity || it.priority || "info").toLowerCase();
      const b = document.createElement("span");
      b.className = "badge " + (sev === "critical" ? "crit" : (sev === "high" || sev === "warning" ? "warn" : "info"));
      b.textContent = String(it.category || sev).toUpperCase();
      d.appendChild(b);
      d.appendChild(document.createTextNode(" " + String(it.title || it.id || it.package || "Advisory")));
      if (it.summary || it.recommendation) {
        const p = document.createElement("div");
        p.className = "muted";
        p.textContent = String(it.summary || "") + (it.recommendation ? (" | Action: " + String(it.recommendation)) : "");
        d.appendChild(p);
      }
      list.appendChild(d);
    }
  }

  async function refreshRuns() {
    try {
      const rR = await fetch(apiUrl("/api/runs"));
      if (rR.ok) renderRunsTable(await rR.json());
      else showErrorBanner("/api/runs", "HTTP " + rR.status);
    } catch (err) {
      showErrorBanner("/api/runs", err);
    }
  }

  async function refreshLineage() {
    try {
      const lR = await fetch(apiUrl("/api/lineage"));
      if (lR.ok) renderLineage(await lR.json());
      else showErrorBanner("/api/lineage", "HTTP " + lR.status);
    } catch (err) {
      showErrorBanner("/api/lineage", err);
    }
  }

  async function refreshCompliance() {
    try {
      const cR = await fetch(apiUrl("/api/compliance"));
      if (cR.ok) renderCompliance(await cR.json());
      else showErrorBanner("/api/compliance", "HTTP " + cR.status);
    } catch (err) {
      showErrorBanner("/api/compliance", err);
    }
  }

  function renderModels(modPayload) {
    if (!modPayload) return;
    curModels = modPayload;
    const tbody = $("models-tbody");
    const meta = $("models-meta");
    if (!tbody) return;
    clearEl(tbody);
    const verifiedOnly = !!($("models-verified-only") && $("models-verified-only").checked);
    const list = (Array.isArray(modPayload.models) ? modPayload.models : []).filter((m) => !verifiedOnly || !!m.verified);
    if (meta) meta.textContent = list.length + " / " + String(modPayload.total_models || list.length) + " model(s) | " + String(modPayload.verified_models || 0) + " verified";
    if (list.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted";
      td.textContent = "No logged model checkpoints discovered yet.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    for (const m of list) {
      const tr = document.createElement("tr");
      tr.className = "run-row";
      tr.tabIndex = 0;
      tr.setAttribute("aria-label", "Inspect model run " + String(m.run_id || ""));
      tr.addEventListener("click", () => { if (m.run_id) openRunDrawer(m.run_id); });
      tr.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          if (m.run_id) openRunDrawer(m.run_id);
        }
      });
      const vals = [
        String(m.model_id || "-"),
        String(m.run_id || "-"),
        m.step != null ? String(m.step) : "-",
        m.metric_value != null ? (fmtNum(m.metric_value, 6) + (m.metric_name ? (" " + m.metric_name) : "")) : "-",
        String(m.format || "-"),
        m.sha256 ? String(m.sha256).slice(0, 12) : "-",
      ];
      vals.forEach((v, i) => {
        const td = document.createElement("td");
        if (i === 0 || i === 1 || i === 5) {
          const c = document.createElement("code");
          c.textContent = v;
          td.appendChild(c);
        } else {
          td.textContent = v;
        }
        tr.appendChild(td);
      });
      const tdB = document.createElement("td");
      const badges = [
        [m.independently_scored, "SCORED"],
        [m.export_parity_ok === true, "EXPORT"],
        [m.ckpt_audit_ok === true, "CKPT-SAFE"],
        [m.signed === true, "SIGNED"],
      ];
      for (const [flag, lbl] of badges) {
        if (!flag) continue;
        const sp = document.createElement("span");
        sp.className = "badge ok";
        sp.style.marginRight = "4px";
        sp.textContent = lbl;
        tdB.appendChild(sp);
      }
      if (!tdB.firstChild) {
        const sp = document.createElement("span");
        sp.className = "badge info";
        sp.textContent = "UNVERIFIED";
        tdB.appendChild(sp);
      }
      tr.appendChild(tdB);
      const tdS = document.createElement("td");
      tdS.textContent = m.size_bytes != null ? (String(m.size_bytes) + " B") : "-";
      tr.appendChild(tdS);
      tbody.appendChild(tr);
    }
  }
  if ($("models-verified-only")) {
    $("models-verified-only").addEventListener("change", () => renderModels(curModels));
  }

  async function refreshModels() {
    try {
      const mR = await fetch(apiUrl("/api/models"));
      if (mR.ok) renderModels(await mR.json());
      else showErrorBanner("/api/models", "HTTP " + mR.status);
    } catch (err) {
      showErrorBanner("/api/models", err);
    }
  }

  async function refreshRadar() {
    try {
      const rR = await fetch(apiUrl("/api/radar"));
      if (rR.ok) renderRadar(await rR.json());
      else showErrorBanner("/api/radar", "HTTP " + rR.status);
    } catch (err) {
      showErrorBanner("/api/radar", err);
    }
  }

  // ------------------------------------------------------------------ Tab 7: Eval Tables, Paired Row Diff, Histograms & Sweeps

  function formatCellValue(v) {
    if (v === null || v === undefined) return "-";
    if (typeof v === "number") return fmtNum(v, 5);
    if (typeof v === "boolean") return v ? "true" : "false";
    if (typeof v === "object") return JSON.stringify(v).slice(0, 120);
    return String(v).slice(0, 160);
  }

  function renderTablesView(data) {
    if (!data) return;
    curTables = data;
    const runSel = $("tables-run-select");
    const cmpSel = $("tables-compare-select");
    const nameSel = $("tables-name-select");
    const alertsBox = $("tables-alerts-banner");
    const diffBox = $("tables-diff-summary");
    const thead = $("tables-thead");
    const tbody = $("tables-tbody");
    const meta = $("tables-meta");
    if (!runSel || !thead || !tbody) return;

    const avail = Array.isArray(data.available_runs) ? data.available_runs : [];
    const prevRun = runSel.value;
    const prevCmp = cmpSel ? cmpSel.value : "";
    clearEl(runSel);
    if (cmpSel) {
      clearEl(cmpSel);
      const noneOpt = document.createElement("option");
      noneOpt.value = "";
      noneOpt.textContent = "(none)";
      cmpSel.appendChild(noneOpt);
    }
    for (const item of avail) {
      const rid = String(item.run_id || "");
      const tags = [];
      if (item.has_tables) tags.push("T");
      if (item.has_histograms) tags.push("H");
      if (item.has_alerts) tags.push("A");
      const lbl = rid + (tags.length ? (" [" + tags.join(",") + "]") : "");
      const o1 = document.createElement("option");
      o1.value = rid; o1.textContent = lbl;
      runSel.appendChild(o1);
      if (cmpSel) {
        const o2 = document.createElement("option");
        o2.value = rid; o2.textContent = lbl;
        cmpSel.appendChild(o2);
      }
    }
    if (data.run_id && avail.some((x) => x.run_id === data.run_id)) runSel.value = data.run_id;
    else if (prevRun && avail.some((x) => x.run_id === prevRun)) runSel.value = prevRun;
    if (cmpSel) {
      if (data.compare_run_id && avail.some((x) => x.run_id === data.compare_run_id)) cmpSel.value = data.compare_run_id;
      else if (prevCmp && avail.some((x) => x.run_id === prevCmp)) cmpSel.value = prevCmp;
    }

    // wandb_alerts banner
    const alerts = Array.isArray(data.alerts) ? data.alerts : [];
    clearEl(alertsBox);
    if (alerts.length > 0) {
      alertsBox.style.display = "grid";
      const hdr = document.createElement("div");
      hdr.style.fontWeight = "700";
      hdr.textContent = "Run Alerts (wandb_alerts.jsonl: " + alerts.length + ")";
      alertsBox.appendChild(hdr);
      for (const al of alerts.slice(-6).reverse()) {
        const row = document.createElement("div");
        const lvl = String(al.level || "INFO").toUpperCase();
        const b = document.createElement("span");
        b.className = "badge " + (lvl === "ERROR" || lvl === "CRITICAL" ? "crit" : (lvl === "WARN" || lvl === "WARNING" ? "warn" : "info"));
        b.textContent = lvl;
        row.appendChild(b);
        row.appendChild(document.createTextNode(
          " [step " + String(al.step != null ? al.step : "-") + "] "
          + String(al.title || "Alert") + ": " + String(al.text || "")
        ));
        alertsBox.appendChild(row);
      }
    } else {
      alertsBox.style.display = "none";
    }

    const tables = Array.isArray(data.tables) ? data.tables : [];
    const prevTbl = nameSel ? nameSel.value : "";
    if (nameSel) {
      clearEl(nameSel);
      for (const t of tables) {
        const opt = document.createElement("option");
        opt.value = String(t.name);
        opt.textContent = String(t.name) + " (" + String(t.row_count || 0) + " rows)";
        nameSel.appendChild(opt);
      }
      if (prevTbl && tables.some((t) => t.name === prevTbl)) nameSel.value = prevTbl;
      else if (tables.length > 0) nameSel.value = tables[0].name;
    }

    const q = (($("tables-filter-input") && $("tables-filter-input").value) || "").trim().toLowerCase();
    const stFilt = (($("tables-status-filter") && $("tables-status-filter").value) || "").trim().toLowerCase();

    clearEl(thead);
    clearEl(tbody);
    clearEl(diffBox);

    if (data.diff && data.compare_run_id) {
      const diffTables = Array.isArray(data.diff.tables) ? data.diff.tables : [];
      const chosenTblName = nameSel ? nameSel.value : "";
      const activeDiff = diffTables.find((d) => d.table_a === chosenTblName) || diffTables[0] || data.diff;
      const sum = (activeDiff && activeDiff.summary) ? activeDiff.summary : {};

      diffBox.style.display = "grid";
      const top = document.createElement("div");
      const bM = document.createElement("span"); bM.className = "badge info"; bM.textContent = "MATCHED: " + String(sum.matched_count || 0);
      const bI = document.createElement("span"); bI.className = "badge ok"; bI.style.marginLeft = "6px"; bI.textContent = "IMPROVEMENTS: " + String(sum.improvement_count || 0);
      const bR = document.createElement("span"); bR.className = "badge crit"; bR.style.marginLeft = "6px"; bR.textContent = "REGRESSIONS: " + String(sum.regression_count || 0);
      const bU = document.createElement("span"); bU.className = "badge warn"; bU.style.marginLeft = "6px"; bU.textContent = "UNMATCHED A/B: " + String(sum.unmatched_a_count || 0) + "/" + String(sum.unmatched_b_count || 0);
      top.appendChild(bM); top.appendChild(bI); top.appendChild(bR); top.appendChild(bU);
      diffBox.appendChild(top);

      const sub = document.createElement("div");
      sub.className = "muted";
      sub.textContent =
        "Paired by ID column: " + String(sum.id_column || "(none — index pairing disabled)")
        + " | Primary metric: " + String(sum.primary_metric || "-")
        + (sum.mean_delta != null ? (" | Mean delta (B - A): " + (sum.mean_delta >= 0 ? "+" : "") + fmtNum(sum.mean_delta, 5)) : "")
        + (sum.unmatched_reason ? (" | Note: " + String(sum.unmatched_reason)) : "");
      diffBox.appendChild(sub);

      if (meta) {
        meta.textContent = "Diff " + String(data.run_id) + " vs " + String(data.compare_run_id) + " (" + String(sum.matched_count || 0) + " paired)";
      }

      const hdrRow = document.createElement("tr");
      ["Item ID", "Status", "Score A", "Score B", "Delta", "Field Changes / Details"].forEach((col) => {
        const th = document.createElement("th");
        th.textContent = col;
        hdrRow.appendChild(th);
      });
      thead.appendChild(hdrRow);

      if (stFilt === "unmatched") {
        const ua = Array.isArray(activeDiff.unmatched_a) ? activeDiff.unmatched_a : [];
        const ub = Array.isArray(activeDiff.unmatched_b) ? activeDiff.unmatched_b : [];
        const combined = ua.map((x) => ({side: "ONLY_IN_A", id: x.item_id != null ? String(x.item_id) : ("#" + x.index), row: x.row}))
          .concat(ub.map((x) => ({side: "ONLY_IN_B", id: x.item_id != null ? String(x.item_id) : ("#" + x.index), row: x.row})));
        const filtU = combined.filter((x) => !q || (x.id + " " + JSON.stringify(x.row || {})).toLowerCase().includes(q));
        if (filtU.length === 0) {
          const tr = document.createElement("tr");
          const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "No unmatched item IDs.";
          tr.appendChild(td); tbody.appendChild(tr);
        } else {
          for (const u of filtU.slice(0, 200)) {
            const tr = document.createElement("tr");
            const tdId = document.createElement("td"); const c = document.createElement("code"); c.textContent = u.id; tdId.appendChild(c); tr.appendChild(tdId);
            const tdSt = document.createElement("td"); const b = document.createElement("span"); b.className = "badge warn"; b.textContent = u.side; tdSt.appendChild(b); tr.appendChild(tdSt);
            for (let k = 0; k < 3; k++) { const td = document.createElement("td"); td.textContent = "-"; tr.appendChild(td); }
            const tdDet = document.createElement("td"); tdDet.textContent = formatCellValue(u.row); tr.appendChild(tdDet);
            tbody.appendChild(tr);
          }
        }
      } else {
        const rows = Array.isArray(activeDiff.matched_rows) ? activeDiff.matched_rows : [];
        const filtered = rows.filter((r) => {
          if (stFilt && String(r.status || "").toLowerCase() !== stFilt) return false;
          if (q) {
            const hay = (String(r.item_id || "") + " " + JSON.stringify(r.row_a || {}) + " " + JSON.stringify(r.row_b || {})).toLowerCase();
            if (!hay.includes(q)) return false;
          }
          return true;
        });
        if (filtered.length === 0) {
          const tr = document.createElement("tr");
          const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "No paired rows match current filters.";
          tr.appendChild(td); tbody.appendChild(tr);
        } else {
          for (const r of filtered.slice(0, 200)) {
            const tr = document.createElement("tr");
            const tdId = document.createElement("td"); const c = document.createElement("code"); c.textContent = String(r.item_id || ""); tdId.appendChild(c); tr.appendChild(tdId);
            const tdSt = document.createElement("td");
            const b = document.createElement("span");
            const st = String(r.status || "unchanged");
            b.className = "badge " + (st === "improvement" ? "ok" : (st === "regression" ? "crit" : (st === "changed" ? "warn" : "info")));
            b.textContent = st.toUpperCase();
            tdSt.appendChild(b);
            tr.appendChild(tdSt);
            const tdA = document.createElement("td"); tdA.textContent = r.score_a != null ? fmtNum(r.score_a, 5) : "-"; tr.appendChild(tdA);
            const tdB = document.createElement("td"); tdB.textContent = r.score_b != null ? fmtNum(r.score_b, 5) : "-"; tr.appendChild(tdB);
            const tdD = document.createElement("td"); tdD.textContent = r.delta != null ? ((r.delta >= 0 ? "+" : "") + fmtNum(r.delta, 5)) : "-"; tr.appendChild(tdD);
            const tdDet = document.createElement("td");
            const deltaKeys = r.deltas && typeof r.deltas === "object" ? Object.entries(r.deltas) : [];
            if (deltaKeys.length > 0) {
              tdDet.textContent = deltaKeys.map(([k, v]) => k + ": " + (v >= 0 ? "+" : "") + fmtNum(v, 4)).join(" | ");
            } else {
              tdDet.textContent = formatCellValue(r.row_b || r.row_a);
            }
            tr.appendChild(tdDet);
            tbody.appendChild(tr);
          }
        }
      }
    } else {
      diffBox.style.display = "none";
      const chosenTbl = tables.find((t) => nameSel && t.name === nameSel.value) || tables[0] || null;
      if (meta) {
        meta.textContent = data.run_id
          ? (String(data.run_id) + " | " + tables.length + " table(s), " + (data.histograms || []).length + " histogram(s), " + alerts.length + " alert(s)")
          : "No runs found";
      }
      if (!chosenTbl) {
        const tr = document.createElement("tr");
        const td = document.createElement("td"); td.className = "muted"; td.textContent = "No eval tables (runs/<id>/tables/*.jsonl) logged for this run.";
        tr.appendChild(td); tbody.appendChild(tr);
      } else {
        const cols = (Array.isArray(chosenTbl.columns) ? chosenTbl.columns : []).slice(0, 12);
        const hdrRow = document.createElement("tr");
        for (const col of cols) {
          const th = document.createElement("th"); th.textContent = col; hdrRow.appendChild(th);
        }
        thead.appendChild(hdrRow);
        const rows = (Array.isArray(chosenTbl.rows) ? chosenTbl.rows : []).filter((row) => {
          if (!q) return true;
          return JSON.stringify(row).toLowerCase().includes(q);
        });
        if (rows.length === 0) {
          const tr = document.createElement("tr");
          const td = document.createElement("td"); td.colSpan = Math.max(1, cols.length); td.className = "muted"; td.textContent = "No table rows match filter.";
          tr.appendChild(td); tbody.appendChild(tr);
        } else {
          for (const row of rows.slice(0, 200)) {
            const tr = document.createElement("tr");
            for (const col of cols) {
              const td = document.createElement("td");
              td.textContent = formatCellValue(row[col]);
              tr.appendChild(td);
            }
            tbody.appendChild(tr);
          }
        }
      }
    }

    renderHistograms(data.histograms || []);
  }

  function renderHistograms(hists) {
    const box = $("tables-histograms-box");
    const meta = $("histograms-meta");
    if (!box) return;
    clearEl(box);
    const list = Array.isArray(hists) ? hists : [];
    if (meta) meta.textContent = list.length + " histogram(s)";
    if (list.length === 0) {
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "No histograms (runs/<id>/histograms/*.jsonl) recorded for this run.";
      box.appendChild(m);
      return;
    }
    list.slice(0, 8).forEach((h, hIdx) => {
      const card = document.createElement("div");
      card.className = "dead-item";
      const latest = h.latest || {};
      const counts = Array.isArray(latest.counts) ? latest.counts : [];
      const bins = Array.isArray(latest.bins) ? latest.bins : [];
      const hdr = document.createElement("div");
      hdr.style.display = "flex";
      hdr.style.justifyContent = "space-between";
      hdr.style.marginBottom = "6px";
      const nm = document.createElement("strong");
      nm.textContent = String(latest.key || h.name || "histogram");
      const info = document.createElement("span");
      info.className = "muted";
      info.textContent =
        "step=" + String(latest.step != null ? latest.step : "-")
        + " | n=" + String(latest.count != null ? latest.count : counts.reduce((a, b) => a + b, 0))
        + (latest.mean != null ? (" | mean=" + fmtNum(latest.mean, 4)) : "");
      hdr.appendChild(nm); hdr.appendChild(info);
      card.appendChild(hdr);

      const W = 320, H = 110, padL = 24, padR = 10, padT = 8, padB = 22;
      const svg = svgEl("svg", {viewBox: "0 0 " + W + " " + H, width: "100%", height: H, role: "img", "aria-label": String(h.name || "histogram")});
      const maxC = Math.max(1, counts.reduce((a, b) => Math.max(a, Number(b) || 0), 0));
      const hPalette = getColors();
      const col = hPalette[hIdx % hPalette.length];
      if (counts.length > 0) {
        const bw = (W - padL - padR) / counts.length;
        counts.forEach((cnt, i) => {
          const bh = ((Number(cnt) || 0) / maxC) * (H - padT - padB);
          const x = padL + i * bw;
          const y = H - padB - bh;
          svg.appendChild(svgEl("rect", {
            x: x.toFixed(1),
            y: y.toFixed(1),
            width: Math.max(1.5, bw - 1).toFixed(1),
            height: Math.max(0.5, bh).toFixed(1),
            fill: col,
            "fill-opacity": 0.78,
          }));
        });
      }
      svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "svg-axis"}));
      if (bins.length >= 2) {
        const loLbl = svgEl("text", {x: padL, y: H - 6, "font-size": 9, class: "svg-muted"});
        loLbl.textContent = fmtNum(Number(bins[0]), 3);
        svg.appendChild(loLbl);
        const hiLbl = svgEl("text", {x: W - padR, y: H - 6, "text-anchor": "end", "font-size": 9, class: "svg-muted"});
        hiLbl.textContent = fmtNum(Number(bins[bins.length - 1]), 3);
        svg.appendChild(hiLbl);
      }
      card.appendChild(svg);
      box.appendChild(card);
    });
  }

  async function refreshTables(explicitRun, explicitCompare) {
    if (STATIC_SNAPSHOT) return;
    const rSel = $("tables-run-select");
    const cSel = $("tables-compare-select");
    const rid = explicitRun !== undefined ? explicitRun : (rSel ? rSel.value : "");
    const cid = explicitCompare !== undefined ? explicitCompare : (cSel ? cSel.value : "");
    const params = [];
    if (rid) params.push("run=" + encodeURIComponent(rid));
    if (cid && cid !== rid) params.push("compare=" + encodeURIComponent(cid));
    const url = "/api/tables" + (params.length ? ("?" + params.join("&")) : "");
    try {
      const resp = await fetch(apiUrl(url));
      if (resp.ok) renderTablesView(await resp.json());
      else showErrorBanner("/api/tables", "HTTP " + resp.status);
    } catch (err) {
      showErrorBanner("/api/tables", err);
    }
  }

  if ($("tables-run-select")) $("tables-run-select").addEventListener("change", () => refreshTables());
  if ($("tables-compare-select")) $("tables-compare-select").addEventListener("change", () => refreshTables());
  if ($("tables-name-select")) $("tables-name-select").addEventListener("change", () => renderTablesView(curTables));
  if ($("tables-filter-input")) $("tables-filter-input").addEventListener("input", () => renderTablesView(curTables));
  if ($("tables-status-filter")) $("tables-status-filter").addEventListener("change", () => renderTablesView(curTables));
  if ($("btn-tables-refresh")) $("btn-tables-refresh").addEventListener("click", () => refreshTables());

  function renderSweepDetail(detail) {
    curSweepDetail = detail;
    const svg = $("sweeps-importance-svg");
    const tip = $("sweeps-tip");
    const tbody = $("sweeps-trials-tbody");
    const bestEl = $("sweeps-best-badge");
    if (!svg || !tbody) return;
    clearEl(svg);
    clearEl(tbody);

    if (!detail || !detail.ok || !detail.status) {
      svg.setAttribute("viewBox", "0 0 560 120");
      svg.setAttribute("height", "120");
      const t = svgEl("text", {x: 280, y: 64, "text-anchor": "middle", "font-size": 12, class: "svg-muted"});
      t.textContent = "No HPO sweeps found. Run `nn sweep init` or `wandb.sweep()` to create one.";
      svg.appendChild(t);
      if (bestEl) bestEl.textContent = "";
      const tr = document.createElement("tr");
      const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "No trials yet.";
      tr.appendChild(td); tbody.appendChild(tr);
      return;
    }

    const st = detail.status;
    const imp = detail.importance || {};
    const items = Array.isArray(imp.importances) ? imp.importances : [];
    const bt = st.best_trial;
    if (bestEl) {
      bestEl.textContent =
        "sampler=" + String(st.sampler || "tpe")
        + " | metric=" + String(st.metric || "-")
        + " | trials=" + String(st.total_trials || 0)
        + " (" + String(st.feasible_complete || 0) + " feasible)"
        + (bt && bt.value != null ? (" | best=#" + String(bt.trial_number) + " (" + fmtNum(bt.value, 5) + ")") : "");
    }

    // Render condPED-ANOVA horizontal bar chart via DOM SVG nodes (XSS-safe, theme-aware)
    const rows = items.slice(0, 12);
    const W = 560, rowH = 26, topPad = 32;
    const H = topPad + Math.max(2, rows.length) * rowH + 14;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("height", String(H));

    const hdr = svgEl("text", {x: 12, y: 20, "font-size": 12, "font-weight": "700", class: "svg-label"});
    hdr.textContent = "condPED-ANOVA Importance (" + String(st.name || st.sweep_id) + ", feasible=" + String(imp.feasible_trials || 0) + ")";
    svg.appendChild(hdr);

    if (rows.length === 0 || (imp.feasible_trials || 0) < 4) {
      const note = svgEl("text", {x: 12, y: 54, "font-size": 11, class: "svg-muted"});
      note.textContent = "Need >= 4 completed feasible trials for condPED-ANOVA importance.";
      svg.appendChild(note);
    } else {
      rows.forEach((it, idx) => {
        const y = topPad + idx * rowH;
        const val = Math.max(0, Math.min(1, Number(it.importance) || 0));
        const barW = Math.round(val * 240);
        const sp = it.spearman;
        const col = sp == null ? "#38bdf8" : (sp < 0 ? "#22c55e" : "#f59e0b");
        const barDash = sp == null ? "2,2" : (sp < 0 ? "none" : "4,2");
        const dirTag = sp == null ? "[.]" : (sp < 0 ? "[-]" : "[+]");
        const pLbl = svgEl("text", {x: 12, y: y + 15, "font-size": 11, class: "svg-label"});
        pLbl.textContent = String(it.param || "").slice(0, 20) + (it.conditional ? " *" : "");
        svg.appendChild(pLbl);

        svg.appendChild(svgEl("rect", {x: 175, y: y + 4, width: 240, height: 14, rx: 3, fill: "var(--surface2)", stroke: "var(--border)"}));
        const bar = svgEl("rect", {
          x: 175, y: y + 4, width: Math.max(2, barW), height: 14, rx: 3,
          fill: col, stroke: "var(--text)", "stroke-width": 1, "stroke-dasharray": barDash,
          style: "cursor:pointer",
        });
        bar.addEventListener("mouseenter", () => {
          if (!tip) return;
          tip.textContent =
            String(it.param) + (it.conditional ? " [conditional]" : "")
            + "\nimportance: " + (val * 100).toFixed(1) + "%"
            + "\nraw divergence: " + fmtNum(Number(it.raw_divergence || 0), 4)
            + (sp != null ? ("\nSpearman r: " + (sp >= 0 ? "+" : "") + sp.toFixed(3)) : "")
            + "\nactive trials: " + String(it.active_trials || 0);
          tip.style.display = "block";
          tip.style.left = "185px";
          tip.style.top = Math.max(4, y - 6) + "px";
        });
        bar.addEventListener("mouseleave", () => { if (tip) tip.style.display = "none"; });
        svg.appendChild(bar);

        const vLbl = svgEl("text", {x: 424, y: y + 15, "font-size": 11, class: "svg-muted"});
        const spTxt = (typeof sp === "number" && Number.isFinite(sp)) ? (" " + dirTag + " r=" + (sp >= 0 ? "+" : "") + sp.toFixed(2)) : "";
        vLbl.textContent = (val * 100).toFixed(1) + "%" + spTxt;
        svg.appendChild(vLbl);
      });
    }

    const paretoSet = new Set((st.pareto_front || []).map((p) => p.trial_number));
    const trials = Array.isArray(st.trials) ? st.trials : [];
    if (trials.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "No trials recorded yet.";
      tr.appendChild(td); tbody.appendChild(tr);
    } else {
      for (const t of trials.slice().reverse().slice(0, 100)) {
        const tr = document.createElement("tr");
        const tdN = document.createElement("td"); tdN.textContent = "#" + String(t.trial_number); tr.appendChild(tdN);
        const tdS = document.createElement("td");
        const bS = document.createElement("span");
        bS.className = "badge " + (t.state === "complete" ? "ok" : (t.state === "failed" ? "crit" : "info"));
        bS.textContent = String(t.state || "?");
        tdS.appendChild(bS); tr.appendChild(tdS);
        const tdF = document.createElement("td"); tdF.textContent = t.feasible ? "YES" : "NO"; tr.appendChild(tdF);
        const tdV = document.createElement("td");
        tdV.textContent = Array.isArray(t.values) && t.values.length > 1
          ? t.values.map((v) => fmtNum(v, 4)).join(", ")
          : (t.value != null ? fmtNum(t.value, 5) : "-");
        tr.appendChild(tdV);
        const tdP = document.createElement("td"); tdP.textContent = paretoSet.has(t.trial_number) ? "PARETO" : "-"; tr.appendChild(tdP);
        const tdPm = document.createElement("td");
        const code = document.createElement("code");
        code.textContent = JSON.stringify(t.params || {}).slice(0, 100);
        tdPm.appendChild(code); tr.appendChild(tdPm);
        tbody.appendChild(tr);
      }
    }
  }

  async function refreshSweeps(selectedId) {
    if (STATIC_SNAPSHOT) return;
    const sel = $("sweeps-select");
    const meta = $("sweeps-meta");
    try {
      const resp = await fetch(apiUrl("/api/sweeps"));
      if (!resp.ok) {
        showErrorBanner("/api/sweeps", "HTTP " + resp.status);
        return;
      }
      const listData = await resp.json();
      curSweeps = listData;
      const sweeps = Array.isArray(listData.sweeps) ? listData.sweeps : [];
      if (meta) meta.textContent = sweeps.length + " sweep(s)";
      if (sel) {
        const prev = selectedId || sel.value;
        clearEl(sel);
        for (const sw of sweeps) {
          const opt = document.createElement("option");
          opt.value = String(sw.sweep_id);
          opt.textContent = String(sw.name || sw.sweep_id) + " [" + String(sw.sampler || "tpe") + "] (" + String(sw.sweep_id) + ")";
          sel.appendChild(opt);
        }
        if (prev && sweeps.some((s) => s.sweep_id === prev)) sel.value = prev;
        else if (sweeps.length > 0) sel.value = sweeps[0].sweep_id;
      }
      const chosen = sel ? sel.value : (sweeps[0] && sweeps[0].sweep_id);
      if (!chosen) {
        renderSweepDetail(null);
        return;
      }
      const dResp = await fetch(apiUrl("/api/sweeps?id=" + encodeURIComponent(chosen)));
      if (dResp.ok) renderSweepDetail(await dResp.json());
      else showErrorBanner("/api/sweeps?id=" + chosen, "HTTP " + dResp.status);
    } catch (err) {
      showErrorBanner("/api/sweeps", err);
    }
  }

  if ($("sweeps-select")) $("sweeps-select").addEventListener("change", () => refreshSweeps($("sweeps-select").value));
  if ($("btn-sweeps-refresh")) $("btn-sweeps-refresh").addEventListener("click", () => refreshSweeps());

  // ------------------------------------------------------------------ Tab 8: GenAI Trace Waterfall & Live System Metrics

  function renderGenAiTrace(tr) {
    curGenAiTrace = tr;
    const svg = $("genai-waterfall-svg");
    const tip = $("genai-tip");
    const det = $("genai-span-detail");
    if (!svg) return;
    clearEl(svg);
    if (det) det.style.display = "none";

    if (!tr || !tr.ok || !Array.isArray(tr.spans) || tr.spans.length === 0) {
      if ($("genai-kpi-spans")) $("genai-kpi-spans").textContent = "-";
      if ($("genai-kpi-spans-sub")) $("genai-kpi-spans-sub").textContent = "No trace selected";
      if ($("genai-kpi-latency")) $("genai-kpi-latency").textContent = "-";
      if ($("genai-kpi-tokens")) $("genai-kpi-tokens").textContent = "-";
      if ($("genai-kpi-cost")) $("genai-kpi-cost").textContent = "-";
      svg.setAttribute("viewBox", "0 0 680 110");
      svg.setAttribute("height", "110");
      const t = svgEl("text", {x: 340, y: 58, "text-anchor": "middle", "font-size": 12, class: "svg-muted"});
      t.textContent = "No GenAI traces recorded yet. Log via GenAiTracer or launch with `nn ui --collect-traces` for POST /v1/traces.";
      svg.appendChild(t);
      return;
    }

    if ($("genai-kpi-spans")) $("genai-kpi-spans").textContent = String(tr.span_count || tr.spans.length);
    if ($("genai-kpi-spans-sub")) $("genai-kpi-spans-sub").textContent = String(tr.error_count || 0) + " error span(s)";
    if ($("genai-kpi-latency")) $("genai-kpi-latency").textContent = fmtNum(Number(tr.duration_ms || 0), 5) + " ms";
    if ($("genai-kpi-tokens")) $("genai-kpi-tokens").textContent = String(tr.total_tokens || 0);
    if ($("genai-kpi-tokens-sub")) $("genai-kpi-tokens-sub").textContent = "in=" + String(tr.input_tokens || 0) + " / out=" + String(tr.output_tokens || 0);
    if ($("genai-kpi-cost")) $("genai-kpi-cost").textContent = tr.cost_usd != null ? ("$" + Number(tr.cost_usd).toFixed(5)) : "-";

    const rows = tr.spans.slice(0, 50);
    const byId = {};
    for (const sp of rows) byId[String(sp.span_id || "")] = sp;
    function spanDepth(sp) {
      let d = 0, cur = sp.parent_span_id;
      const seen = new Set();
      while (cur && byId[cur] && !seen.has(cur) && d < 6) {
        seen.add(cur);
        d++;
        cur = byId[cur].parent_span_id;
      }
      return d;
    }

    let tMin = Infinity, tMax = -Infinity;
    for (const sp of rows) {
      const s0 = Number(sp.start_ts || 0), s1 = Number(sp.end_ts || s0);
      if (s0 < tMin) tMin = s0;
      if (s1 > tMax) tMax = s1;
    }
    if (!Number.isFinite(tMin)) { tMin = 0; tMax = 1; }
    const spanT = Math.max(1e-6, tMax - tMin);

    const W = 680, rowH = 26, topPad = 30, barX0 = 230, barW = 330;
    const H = topPad + rows.length * rowH + 14;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("height", String(H));

    const hdr = svgEl("text", {x: 12, y: 19, "font-size": 12, "font-weight": "700", class: "svg-label"});
    hdr.textContent = "Trace " + String(tr.trace_id || "").slice(0, 24) + " — Click any span bar to inspect";
    svg.appendChild(hdr);

    rows.forEach((sp, idx) => {
      const y = topPad + idx * rowH;
      const indent = spanDepth(sp) * 12;
      const s0 = Number(sp.start_ts || tMin);
      const s1 = Number(sp.end_ts || s0);
      const x = barX0 + Math.round(((s0 - tMin) / spanT) * barW);
      const w = Math.max(4, Math.min(barX0 + barW - x, Math.round(((s1 - s0) / spanT) * barW)));
      const op = String(sp.operation || "span").toLowerCase();
      const isErr = sp.status === "error";
      const fill = isErr ? "#ef4444"
        : (op === "tool" ? "#a78bfa" : ((op === "retrieval" || op === "rag" || op === "search") ? "#2dd4bf" : "#38bdf8"));
      const opPrefix = isErr ? "[ERR] " : (op === "tool" ? "[T] " : ((op === "retrieval" || op === "rag" || op === "search") ? "[R] " : ""));

      const lbl = svgEl("text", {x: 12 + indent, y: y + 15, "font-size": 11, class: "svg-label"});
      lbl.textContent = (opPrefix + String(sp.name || op)).slice(0, Math.max(10, 26 - Math.floor(indent / 6)));
      svg.appendChild(lbl);

      svg.appendChild(svgEl("rect", {x: barX0, y: y + 4, width: barW, height: 14, rx: 3, fill: "var(--surface2)", stroke: "var(--border)"}));
      const barAttrs = {
        x: x, y: y + 4, width: w, height: 14, rx: 3, fill: fill,
        style: "cursor:pointer", tabindex: "0", role: "button",
        "aria-label": String(sp.name || op) + " " + String(sp.status || "ok"),
      };
      if (isErr) {
        barAttrs.stroke = "#ffffff";
        barAttrs["stroke-width"] = 1.6;
        barAttrs["stroke-dasharray"] = "3,2";
      } else if (op === "tool") {
        barAttrs.stroke = "var(--text)";
        barAttrs["stroke-width"] = 1;
        barAttrs["stroke-dasharray"] = "4,1";
      }
      const bar = svgEl("rect", barAttrs);
      const toks = (Number(sp.input_tokens || 0) + Number(sp.output_tokens || 0));
      const dur = Number(sp.duration_ms || 0);
      const showSpanTip = () => {
        if (!tip) return;
        const lines = [
          String(sp.name || "span") + " [" + String(sp.operation || "span") + " / " + String(sp.status || "ok") + "]",
          "model: " + String(sp.model || "-"),
          "duration: " + dur.toFixed(1) + " ms | tokens: " + String(sp.input_tokens || 0) + " in / " + String(sp.output_tokens || 0) + " out",
        ];
        if (sp.cost_usd != null) lines.push("cost: $" + Number(sp.cost_usd).toFixed(6));
        if (sp.error) lines.push("error: " + String(sp.error));
        tip.textContent = lines.join("\n");
        tip.style.display = "block";
        tip.style.left = Math.min(350, Math.max(12, x + 8)) + "px";
        tip.style.top = Math.max(4, y - 6) + "px";
      };
      const showSpanDetail = () => {
        if (!det) return;
        det.style.display = "block";
        det.textContent = JSON.stringify(sp, null, 2);
      };
      bar.addEventListener("mouseenter", showSpanTip);
      bar.addEventListener("focus", showSpanTip);
      bar.addEventListener("mouseleave", () => { if (tip) tip.style.display = "none"; });
      bar.addEventListener("blur", () => { if (tip) tip.style.display = "none"; });
      bar.addEventListener("click", showSpanDetail);
      bar.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); showSpanDetail(); }
      });
      svg.appendChild(bar);

      const metaLbl = svgEl("text", {x: barX0 + barW + 8, y: y + 15, "font-size": 10, class: "svg-muted"});
      metaLbl.textContent = dur.toFixed(0) + "ms " + toks + "t" + (sp.cost_usd != null ? (" $" + Number(sp.cost_usd).toFixed(4)) : "");
      svg.appendChild(metaLbl);
    });
  }

  function renderGenAiList(data, selectedTraceId) {
    const sel = $("genai-trace-select");
    const meta = $("genai-meta");
    const listBox = $("genai-traces-list");
    const traces = Array.isArray(data && data.traces) ? data.traces : [];
    if (meta) meta.textContent = traces.length + " trace(s)";
    if (sel) {
      const prev = selectedTraceId || sel.value;
      clearEl(sel);
      for (const tr of traces) {
        const o = document.createElement("option");
        o.value = String(tr.trace_id);
        o.textContent =
          String(tr.trace_id).slice(0, 16) + " (" + String(tr.span_count || 0) + " spans, "
          + Number(tr.duration_ms || 0).toFixed(0) + "ms, " + String(tr.total_tokens || 0) + "t)";
        sel.appendChild(o);
      }
      if (prev && traces.some((x) => x.trace_id === prev)) sel.value = prev;
      else if (traces.length > 0) sel.value = traces[0].trace_id;
    }
    if (listBox) {
      clearEl(listBox);
      for (const tr of traces.slice(0, 20)) {
        const item = document.createElement("div");
        item.className = "dead-item";
        item.style.cursor = "pointer";
        item.tabIndex = 0;
        item.setAttribute("role", "button");
        item.setAttribute("aria-label", "Inspect trace " + String(tr.trace_id || ""));
        const b = document.createElement("span");
        b.className = "badge " + ((tr.error_count || 0) > 0 ? "crit" : "ok");
        b.textContent = (tr.error_count || 0) > 0 ? (String(tr.error_count) + " ERR") : "OK";
        item.appendChild(b);
        item.appendChild(document.createTextNode(
          " " + String(tr.trace_id)
          + " | " + String(tr.span_count || 0) + " span(s)"
          + " | " + Number(tr.duration_ms || 0).toFixed(1) + " ms"
          + " | " + String(tr.total_tokens || 0) + " tok"
          + (tr.cost_usd != null ? (" | $" + Number(tr.cost_usd).toFixed(5)) : "")
        ));
        const openTrace = () => {
          if (sel) sel.value = String(tr.trace_id);
          if (!STATIC_SNAPSHOT) refreshGenAiTraces(String(tr.trace_id));
        };
        item.addEventListener("click", openTrace);
        item.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            openTrace();
          }
        });
        listBox.appendChild(item);
      }
    }
    return sel ? sel.value : (traces[0] && traces[0].trace_id);
  }

  async function refreshGenAiTraces(selectedTraceId) {
    if (STATIC_SNAPSHOT) return;
    const runFilt = ($("genai-run-filter") && $("genai-run-filter").value || "").trim();
    const url = "/api/genai-traces" + (runFilt ? ("?run=" + encodeURIComponent(runFilt)) : "");
    try {
      const resp = await fetch(apiUrl(url));
      if (!resp.ok) {
        showErrorBanner("/api/genai-traces", "HTTP " + resp.status);
        return;
      }
      const data = await resp.json();
      curGenAiList = data;
      const chosen = renderGenAiList(data, selectedTraceId);
      if (!chosen) {
        renderGenAiTrace(null);
        return;
      }
      const dResp = await fetch(apiUrl("/api/genai-traces?id=" + encodeURIComponent(chosen)));
      if (dResp.ok) renderGenAiTrace(await dResp.json());
      else showErrorBanner("/api/genai-traces?id=" + chosen, "HTTP " + dResp.status);
    } catch (err) {
      showErrorBanner("/api/genai-traces", err);
    }
  }

  if ($("genai-trace-select")) $("genai-trace-select").addEventListener("change", () => refreshGenAiTraces($("genai-trace-select").value));
  if ($("btn-genai-refresh")) $("btn-genai-refresh").addEventListener("click", () => refreshGenAiTraces());
  if ($("genai-run-filter")) {
    $("genai-run-filter").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") refreshGenAiTraces();
    });
  }

  function renderSysMetrics(data) {
    if (!data) return;
    curSysMetrics = data;
    const sel = $("sysmetrics-run-select");
    const meta = $("sysmetrics-meta");
    const sumBox = $("sysmetrics-summary");
    const chartsBox = $("sysmetrics-charts");
    if (!chartsBox) return;

    const avail = Array.isArray(data.available_runs) ? data.available_runs : [];
    if (sel) {
      const prev = sel.value;
      clearEl(sel);
      for (const r of avail) {
        const o = document.createElement("option");
        o.value = String(r.run_id);
        o.textContent = String(r.run_id) + (r.has_sysmetrics ? " [hw]" : "");
        sel.appendChild(o);
      }
      if (data.run_id && avail.some((x) => x.run_id === data.run_id)) sel.value = data.run_id;
      else if (prev && avail.some((x) => x.run_id === prev)) sel.value = prev;
    }

    const pts = Array.isArray(data.points) ? data.points : [];
    const sum = data.summary || {};
    if (meta) {
      meta.textContent = data.run_id
        ? (String(data.run_id) + " | " + String(data.count || pts.length) + " sample(s)")
        : "No runs found";
    }

    clearEl(sumBox);
    if (pts.length > 0 && sumBox) {
      sumBox.style.display = "grid";
      const parts = ["Samples: " + String(sum.samples || pts.length)];
      if (sum.gpu_util_mean_pct != null) parts.push("Mean GPU Util: " + sum.gpu_util_mean_pct + "%");
      if (sum.gpu_vram_peak_mb != null) parts.push("Peak VRAM: " + sum.gpu_vram_peak_mb + " MB");
      if (sum.gpu_power_mean_w != null) parts.push("Mean Power: " + sum.gpu_power_mean_w + " W");
      if (sum.gpu_energy_j != null) parts.push("Energy: " + sum.gpu_energy_j + " J (" + String(sum.gpu_energy_kwh || 0) + " kWh)");
      if (sum.ram_peak_mb != null) parts.push("Peak RAM: " + sum.ram_peak_mb + " MB");
      const line = document.createElement("div");
      line.textContent = parts.join(" | ");
      sumBox.appendChild(line);
    } else if (sumBox) {
      sumBox.style.display = "none";
    }

    clearEl(chartsBox);
    if (pts.length === 0) {
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "No system_metrics.jsonl recorded for this run yet.";
      chartsBox.appendChild(m);
      return;
    }

    const t0 = Number(pts[0].t || 0);
    const specs = [
      {key: "gpu_util_pct", title: "GPU Utilization", unit: "%", color: "#38bdf8"},
      {key: "gpu_vram_used_mb", title: "GPU VRAM Used", unit: " MB", color: "#a78bfa"},
      {key: "gpu_power_w", title: "GPU Power Draw", unit: " W", color: "#f59e0b"},
      {key: "gpu_energy_j", title: "Cumulative GPU Energy", unit: " J", color: "#22c55e"},
      {key: "ram_used_mb", title: "Host RAM Used", unit: " MB", color: "#2dd4bf"},
      {key: "cpu_load_pct", title: "Host CPU Load", unit: "%", color: "#f472b6"},
    ];

    let renderedCount = 0;
    for (const sp of specs) {
      const series = [];
      for (let i = 0; i < pts.length; i++) {
        const v = pts[i][sp.key];
        if (typeof v === "number" && Number.isFinite(v)) {
          const elapsed = typeof pts[i].t === "number" ? Math.max(0, pts[i].t - t0) : i;
          series.push([elapsed, v]);
        }
      }
      if (series.length === 0) continue;
      renderedCount++;

      const card = document.createElement("div");
      card.className = "dead-item";
      const latestVal = series[series.length - 1][1];
      let minV = Infinity, maxV = -Infinity;
      for (const [, y] of series) { if (y < minV) minV = y; if (y > maxV) maxV = y; }
      const hdr = document.createElement("div");
      hdr.style.display = "flex";
      hdr.style.justifyContent = "space-between";
      hdr.style.marginBottom = "4px";
      const nm = document.createElement("strong"); nm.textContent = sp.title;
      const valBadge = document.createElement("span");
      valBadge.className = "badge info";
      valBadge.textContent = fmtNum(latestVal, 4) + sp.unit;
      hdr.appendChild(nm); hdr.appendChild(valBadge);
      card.appendChild(hdr);

      const W = 320, H = 96, padL = 42, padR = 10, padT = 8, padB = 18;
      const minX = series[0][0];
      const maxX = Math.max(minX + 1e-6, series[series.length - 1][0]);
      let loY = minV, hiY = maxV;
      if (hiY === loY) { loY = Math.max(0, loY - 1); hiY = hiY + 1; }
      const sx = (x) => padL + ((x - minX) / (maxX - minX)) * (W - padL - padR);
      const sy = (y) => H - padB - ((y - loY) / (hiY - loY)) * (H - padT - padB);

      const svg = svgEl("svg", {viewBox: "0 0 " + W + " " + H, width: "100%", height: H, role: "img", "aria-label": sp.title});
      svg.appendChild(svgEl("line", {x1: padL, y1: padT, x2: W - padR, y2: padT, class: "svg-grid"}));
      svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "svg-axis"}));
      const hiLbl = svgEl("text", {x: padL - 4, y: padT + 6, "text-anchor": "end", "font-size": 9, class: "svg-muted"});
      hiLbl.textContent = fmtNum(maxV, 3);
      svg.appendChild(hiLbl);
      const loLbl = svgEl("text", {x: padL - 4, y: H - padB, "text-anchor": "end", "font-size": 9, class: "svg-muted"});
      loLbl.textContent = fmtNum(minV, 3);
      svg.appendChild(loLbl);

      const coords = series.map(([x, y]) => sx(x).toFixed(1) + "," + sy(y).toFixed(1));
      if (series.length >= 2) {
        const area = coords.concat([
          sx(series[series.length - 1][0]).toFixed(1) + "," + (H - padB).toFixed(1),
          sx(series[0][0]).toFixed(1) + "," + (H - padB).toFixed(1),
        ]).join(" ");
        svg.appendChild(svgEl("polygon", {points: area, fill: sp.color, "fill-opacity": 0.18, stroke: "none"}));
        svg.appendChild(svgEl("polyline", {points: coords.join(" "), fill: "none", stroke: sp.color, "stroke-width": 2}));
      } else {
        svg.appendChild(svgEl("circle", {cx: sx(series[0][0]).toFixed(1), cy: sy(series[0][1]).toFixed(1), r: 3.5, fill: sp.color}));
      }
      const tEndLbl = svgEl("text", {x: W - padR, y: H - 4, "text-anchor": "end", "font-size": 9, class: "svg-muted"});
      tEndLbl.textContent = fmtNum(series[series.length - 1][0], 3) + "s";
      svg.appendChild(tEndLbl);
      card.appendChild(svg);
      chartsBox.appendChild(card);
    }

    if (renderedCount === 0) {
      const m = document.createElement("div");
      m.className = "muted";
      m.textContent = "System metrics recorded, but no finite GPU/RAM/CPU fields found.";
      chartsBox.appendChild(m);
    }
  }

  async function refreshSysMetrics(explicitRun) {
    if (STATIC_SNAPSHOT) return;
    const sel = $("sysmetrics-run-select");
    const rid = explicitRun !== undefined ? explicitRun : (sel ? sel.value : "");
    const url = "/api/sysmetrics" + (rid ? ("?run=" + encodeURIComponent(rid)) : "");
    try {
      const resp = await fetch(apiUrl(url));
      if (resp.ok) renderSysMetrics(await resp.json());
      else showErrorBanner("/api/sysmetrics", "HTTP " + resp.status);
    } catch (err) {
      showErrorBanner("/api/sysmetrics", err);
    }
  }

  if ($("sysmetrics-run-select")) $("sysmetrics-run-select").addEventListener("change", () => refreshSysMetrics());
  if ($("btn-sysmetrics-refresh")) $("btn-sysmetrics-refresh").addEventListener("click", () => refreshSysMetrics());

  // ------------------------------------------------------------------ Tab 2: Campaign Rounds Timeline

  const ROUND_BADGE_LABELS = {
    keep: "[KEEP]",
    revert: "[REVERT]",
    crash: "[CRASH]",
    clone_skipped: "[CLONE]",
    guard_blocked: "[GUARD]",
    confirmed: "[CONFIRMED]",
    baseline: "[BASELINE]",
    unknown: "[UNKNOWN]",
  };

  function safeRoundStatusClass(st) {
    const s = String(st || "unknown").toLowerCase();
    return Object.prototype.hasOwnProperty.call(ROUND_BADGE_LABELS, s) ? s : "unknown";
  }

  function formatSignedDelta(delta) {
    if (typeof delta !== "number" || !Number.isFinite(delta)) return "";
    return (delta >= 0 ? "+" : "") + fmtNum(delta, 5);
  }

  function renderRounds(payload) {
    const timeline = $("rounds-timeline");
    if (!timeline) return;
    curRounds = payload || null;

    const campSel = $("rounds-campaign-select");
    const progBar = $("rounds-progress-bar");
    const progTrack = $("rounds-progress-track");
    const progMeta = $("rounds-progress-meta");
    const countMeta = $("rounds-count-meta");

    const campaigns = (payload && Array.isArray(payload.campaigns)) ? payload.campaigns : [];
    const selCamp = (payload && payload.selected_campaign) ? String(payload.selected_campaign) : "";
    if (campSel) {
      const prevVal = roundsSelectedCampaign || campSel.value;
      clearEl(campSel);
      if (campaigns.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "(no campaigns)";
        campSel.appendChild(opt);
      } else {
        for (const cname of campaigns) {
          const opt = document.createElement("option");
          opt.value = String(cname);
          opt.textContent = String(cname);
          campSel.appendChild(opt);
        }
        if (selCamp && campaigns.includes(selCamp)) campSel.value = selCamp;
        else if (prevVal && campaigns.includes(prevVal)) campSel.value = prevVal;
        else campSel.value = String(campaigns[0]);
      }
      roundsSelectedCampaign = campSel.value;
    }

    const sum = (payload && payload.summary && typeof payload.summary === "object") ? payload.summary : {};
    const counts = (sum.counts && typeof sum.counts === "object") ? sum.counts : {};
    const allRounds = (payload && Array.isArray(payload.rounds)) ? payload.rounds : [];

    const pctRaw = (typeof sum.progress_pct === "number" && Number.isFinite(sum.progress_pct))
      ? Math.max(0, Math.min(100, sum.progress_pct))
      : 0;
    if (progBar) {
      progBar.style.width = pctRaw.toFixed(1) + "%";
      const phaseLow = String(sum.active_phase || "").toLowerCase();
      progBar.className = "rounds-progress-fill" + (
        (phaseLow === "confirmed" || phaseLow === "completed" || pctRaw >= 100) ? " ok"
          : (pctRaw >= 80 ? " warn" : "")
      );
    }
    if (progTrack) progTrack.setAttribute("aria-valuenow", String(Math.round(pctRaw)));

    if (progMeta) {
      if (!sum.campaign) {
        progMeta.textContent = "No active campaign discovered under experiments/loop/.";
      } else {
        const parts = [
          "Campaign: " + String(sum.campaign) + " [" + String(sum.topology || "linear") + "]",
          "Phase: " + String(sum.active_phase || "idle"),
          "Round #" + String(sum.current_round != null ? sum.current_round : 0),
        ];
        if (sum.max_runs != null) {
          parts.push("Progress: " + pctRaw.toFixed(1) + "% (cap " + String(sum.max_runs) + " runs)");
        } else if (typeof sum.progress_pct === "number" && Number.isFinite(sum.progress_pct)) {
          parts.push("Progress: " + pctRaw.toFixed(1) + "%");
        }
        progMeta.textContent = parts.join(" | ");
      }
    }

    if ($("rounds-kpi-best")) {
      $("rounds-kpi-best").textContent = (typeof sum.best_metric === "number" && Number.isFinite(sum.best_metric))
        ? fmtNum(sum.best_metric, 6)
        : "-";
    }
    if ($("rounds-kpi-best-round")) {
      $("rounds-kpi-best-round").textContent = (sum.best_round != null) ? ("Round #" + String(sum.best_round)) : "";
    }
    if ($("rounds-kpi-best-sub")) {
      $("rounds-kpi-best-sub").textContent = sum.metric_name
        ? (String(sum.metric_name) + " (" + String(sum.direction || "minimize") + ")")
        : "No verified rounds yet";
    }

    const kCnt = Number(counts.keep || 0);
    const rCnt = Number(counts.revert || 0);
    const cCnt = Number(counts.crash || 0);
    const clCnt = Number(counts.clone_skipped || 0);
    const gCnt = Number(counts.guard_blocked || 0);
    const cfCnt = Number(counts.confirmed || 0);
    if ($("rounds-kpi-keeps")) $("rounds-kpi-keeps").textContent = String(kCnt) + " / " + String(rCnt);
    if ($("rounds-kpi-keeps-sub")) {
      $("rounds-kpi-keeps-sub").textContent =
        String(cCnt) + " crash | " + String(clCnt) + " clone | " + String(cfCnt) + " confirmed";
    }

    if ($("rounds-kpi-usd")) $("rounds-kpi-usd").textContent = "$" + Number(sum.total_usd || 0).toFixed(2);
    if ($("rounds-kpi-usd-sub")) {
      $("rounds-kpi-usd-sub").textContent =
        String(sum.total_tokens || 0) + " tokens | " + fmtNum(Number(sum.total_duration_s || 0), 4) + "s";
    }

    const totalGuardEvents = allRounds.reduce(
      (acc, r) => acc + (Array.isArray(r.guard_events) ? r.guard_events.length : 0),
      0
    );
    if ($("rounds-kpi-guards")) $("rounds-kpi-guards").textContent = String(gCnt);
    if ($("rounds-kpi-guards-sub")) {
      $("rounds-kpi-guards-sub").textContent = String(totalGuardEvents) + " guard event(s) matched";
    }

    const searchQ = (($("rounds-search") && $("rounds-search").value) || "").trim().toLowerCase();
    const filtered = allRounds.filter((r) => {
      if (roundsStatusFilter && String(r.status || "").toLowerCase() !== roundsStatusFilter) return false;
      if (searchQ) {
        const hayParts = [
          r.round_id,
          r.status,
          r.title,
          r.hypothesis,
          r.why,
          r.commit,
          r.base,
          r.agent,
          r.model,
          r.strategy_arm,
          r.parsimony_verdict,
          r.self_challenge_verdict,
          Array.isArray(r.run_ids) ? r.run_ids.join(" ") : "",
          Array.isArray(r.pathology_alerts) ? r.pathology_alerts.join(" ") : "",
          Array.isArray(r.guard_events)
            ? r.guard_events.map((g) => String(g.decision || "") + " " + (g.rule_ids || []).join(" ") + " " + String(g.reason || "")).join(" ")
            : "",
        ];
        if (!hayParts.join(" ").toLowerCase().includes(searchQ)) return false;
      }
      return true;
    });

    if (countMeta) {
      countMeta.textContent = filtered.length + " / " + allRounds.length + " round(s)";
    }

    clearEl(timeline);
    if (allRounds.length === 0) {
      const empty = document.createElement("div");
      empty.className = "dead-item muted";
      empty.textContent = "No campaign rounds recorded yet. Run `nn loop start <name>` to begin an autonomous research campaign and inspect every round live.";
      timeline.appendChild(empty);
      return;
    }
    if (filtered.length === 0) {
      const none = document.createElement("div");
      none.className = "dead-item muted";
      none.textContent = "No rounds match the active status or search filter.";
      timeline.appendChild(none);
      return;
    }

    filtered.forEach((r, idx) => {
      const stCls = safeRoundStatusClass(r.status);
      const ridKey = String(sum.campaign || "camp") + "::" + String(r.round_id || ("round-" + idx));
      const bodyId = "round-body-" + String(idx) + "-" + String(r.iter != null ? r.iter : idx);
      const isExpanded = expandedRoundIds.has(ridKey);

      const card = document.createElement("article");
      card.className = "round-card round-status-" + stCls;

      const hdrBtn = document.createElement("button");
      hdrBtn.type = "button";
      hdrBtn.className = "round-card-hdr";
      hdrBtn.setAttribute("aria-expanded", isExpanded ? "true" : "false");
      hdrBtn.setAttribute("aria-controls", bodyId);

      const left = document.createElement("span");
      left.className = "round-hdr-left";

      const chev = document.createElement("span");
      chev.className = "round-chevron";
      chev.setAttribute("aria-hidden", "true");
      chev.textContent = isExpanded ? "▾" : "▸";
      left.appendChild(chev);

      const iterLbl = document.createElement("span");
      iterLbl.className = "round-iter-lbl";
      iterLbl.textContent = "Round #" + String(r.iter != null ? r.iter : idx);
      left.appendChild(iterLbl);

      const badge = document.createElement("span");
      badge.className = "badge round-badge-" + stCls;
      badge.textContent = ROUND_BADGE_LABELS[stCls] || "[UNKNOWN]";
      left.appendChild(badge);

      const titleEl = document.createElement("span");
      titleEl.className = "round-title";
      titleEl.textContent = String(r.title || r.hypothesis || r.round_id || ("Round #" + idx));
      left.appendChild(titleEl);

      const right = document.createElement("span");
      right.className = "round-hdr-right";

      const mChip = document.createElement("span");
      mChip.className = "round-metric-chip";
      const mvTxt = (typeof r.metric_value === "number" && Number.isFinite(r.metric_value))
        ? fmtNum(r.metric_value, 6)
        : "-";
      const dTxt = formatSignedDelta(r.delta);
      mChip.textContent = mvTxt + (dTxt ? (" (" + dTxt + ")") : "");
      right.appendChild(mChip);

      if (typeof r.p_value === "number" && Number.isFinite(r.p_value)) {
        const pChip = document.createElement("span");
        pChip.className = "round-meta-chip";
        pChip.textContent = "p=" + fmtNum(r.p_value, 4);
        right.appendChild(pChip);
      }
      if (typeof r.e_value === "number" && Number.isFinite(r.e_value)) {
        const eChip = document.createElement("span");
        eChip.className = "round-meta-chip";
        eChip.textContent = "e=" + fmtNum(r.e_value, 4);
        right.appendChild(eChip);
      }

      const amParts = [];
      if (r.agent) amParts.push(String(r.agent));
      if (r.model) amParts.push(String(r.model));
      if (typeof r.usd === "number" && Number.isFinite(r.usd)) amParts.push("$" + r.usd.toFixed(3));
      if (amParts.length > 0) {
        const amChip = document.createElement("span");
        amChip.className = "round-meta-chip";
        amChip.textContent = amParts.join(" · ");
        right.appendChild(amChip);
      }

      hdrBtn.appendChild(left);
      hdrBtn.appendChild(right);

      const body = document.createElement("div");
      body.className = "round-card-body";
      body.id = bodyId;
      body.hidden = !isExpanded;

      // Section 1: Hypothesis & Strategy / MCGS / Self-Challenge Metadata
      const secHyp = document.createElement("div");
      secHyp.className = "round-section";
      const secHypTitle = document.createElement("div");
      secHypTitle.className = "round-section-title";
      secHypTitle.textContent = "Hypothesis & Search Metadata";
      secHyp.appendChild(secHypTitle);

      const hypP = document.createElement("div");
      hypP.textContent = String(r.hypothesis || r.title || "-");
      secHyp.appendChild(hypP);

      if (r.why && String(r.why) !== String(r.hypothesis || "")) {
        const whyEl = document.createElement("div");
        whyEl.className = "muted";
        whyEl.textContent = "Outcome note: " + String(r.why);
        secHyp.appendChild(whyEl);
      }

      const metaGrid = document.createElement("div");
      metaGrid.className = "round-meta-grid";
      const metaEntries = [
        ["round_id", r.round_id],
        ["parent", r.parent_round],
        ["commit", r.commit],
        ["base", r.base],
        ["strategy", r.strategy_arm],
        ["mcgs_parents", (Array.isArray(r.mcgs_parents) && r.mcgs_parents.length > 0) ? r.mcgs_parents.join(", ") : null],
        ["self_challenge", r.self_challenge_verdict],
        ["tokens", r.tokens != null ? String(r.tokens) : null],
        ["duration", r.duration_s != null ? (fmtNum(r.duration_s, 4) + "s") : null],
        ["started", r.started_at],
        ["ended", r.ended_at],
      ];
      for (const [k, v] of metaEntries) {
        if (v == null || v === "") continue;
        const sp = document.createElement("span");
        sp.textContent = k + "=" + String(v);
        metaGrid.appendChild(sp);
      }
      secHyp.appendChild(metaGrid);
      body.appendChild(secHyp);

      // Section 2: Statistical Verdict & Independent Score Breakdown
      const secStat = document.createElement("div");
      secStat.className = "round-section";
      const secStatTitle = document.createElement("div");
      secStatTitle.className = "round-section-title";
      secStatTitle.textContent = "Statistical Verdict & Score Breakdown";
      secStat.appendChild(secStatTitle);

      const statRow = document.createElement("div");
      statRow.className = "round-chips";
      const srcBadge = document.createElement("span");
      const vsrc = String(r.verified_source || "unknown").toLowerCase();
      srcBadge.className = "badge " + (vsrc === "evaluator" ? "ok" : (vsrc === "trainer" ? "warn" : "info"));
      srcBadge.textContent = "SOURCE: " + vsrc.toUpperCase();
      statRow.appendChild(srcBadge);

      const statDetails = [
        r.metric_value != null ? ("metric=" + fmtNum(r.metric_value, 6)) : null,
        r.baseline_value != null ? ("baseline=" + fmtNum(r.baseline_value, 6)) : null,
        r.delta != null ? ("delta=" + formatSignedDelta(r.delta)) : null,
        r.best_so_far != null ? ("best_so_far=" + fmtNum(r.best_so_far, 6)) : null,
        r.p_value != null ? ("p=" + fmtNum(r.p_value, 5)) : null,
        r.e_value != null ? ("e=" + fmtNum(r.e_value, 4)) : null,
        r.parsimony_verdict ? ("parsimony=" + String(r.parsimony_verdict)) : null,
      ].filter(Boolean);
      for (const txt of statDetails) {
        const chip = document.createElement("span");
        chip.className = "round-meta-chip";
        chip.textContent = txt;
        statRow.appendChild(chip);
      }
      secStat.appendChild(statRow);
      body.appendChild(secStat);

      // Section 3: Guard & Pathology Events
      const gEvents = Array.isArray(r.guard_events) ? r.guard_events : [];
      const pAlerts = Array.isArray(r.pathology_alerts) ? r.pathology_alerts : [];
      if (gEvents.length > 0 || pAlerts.length > 0) {
        const secEvt = document.createElement("div");
        secEvt.className = "round-section";
        const secEvtTitle = document.createElement("div");
        secEvtTitle.className = "round-section-title";
        secEvtTitle.textContent = "Guard & Pathology Events";
        secEvt.appendChild(secEvtTitle);

        const chips = document.createElement("div");
        chips.className = "round-chips";
        for (const ge of gEvents) {
          const dec = String(ge.decision || "guard").toLowerCase();
          const b = document.createElement("span");
          b.className = "badge " + (dec === "deny" ? "crit" : (dec === "ask" ? "warn" : "info"));
          const ridsTxt = (Array.isArray(ge.rule_ids) && ge.rule_ids.length > 0) ? (" " + ge.rule_ids.join(",")) : "";
          const toolTxt = ge.tool ? (" (" + String(ge.tool) + ")") : "";
          b.textContent = "[" + dec.toUpperCase() + "]" + ridsTxt + toolTxt;
          if (ge.reason) b.title = String(ge.reason);
          chips.appendChild(b);
        }
        for (const code of pAlerts) {
          const b = document.createElement("span");
          b.className = "badge warn";
          b.textContent = "[ALERT] " + String(code);
          chips.appendChild(b);
        }
        secEvt.appendChild(chips);
        body.appendChild(secEvt);
      }

      // Section 4: Scrubbed Inline Unified Diff
      if (typeof r.diff_preview === "string" && r.diff_preview.trim().length > 0) {
        const secDiff = document.createElement("div");
        secDiff.className = "round-section";
        const secDiffTitle = document.createElement("div");
        secDiffTitle.className = "round-section-title";
        secDiffTitle.textContent = "Scrubbed Unified Diff Preview";
        secDiff.appendChild(secDiffTitle);

        const pre = document.createElement("pre");
        pre.className = "round-diff";
        const lines = r.diff_preview.split("\n");
        for (const ln of lines) {
          const sp = document.createElement("span");
          let cls = "diff-line";
          if (ln.startsWith("+") && !ln.startsWith("+++")) cls += " diff-add";
          else if (ln.startsWith("-") && !ln.startsWith("---")) cls += " diff-del";
          else if (ln.startsWith("@@")) cls += " diff-hunk";
          sp.className = cls;
          sp.textContent = ln;
          pre.appendChild(sp);
        }
        secDiff.appendChild(pre);
        body.appendChild(secDiff);
      }

      // Section 5: Run Inspector Buttons
      const runIds = Array.isArray(r.run_ids) ? r.run_ids : [];
      if (runIds.length > 0) {
        const secRuns = document.createElement("div");
        secRuns.className = "round-section";
        const secRunsTitle = document.createElement("div");
        secRunsTitle.className = "round-section-title";
        secRunsTitle.textContent = "Linked Runs";
        secRuns.appendChild(secRunsTitle);

        const rBar = document.createElement("div");
        rBar.className = "round-runs-bar";
        for (const runId of runIds) {
          const rBtn = document.createElement("button");
          rBtn.type = "button";
          rBtn.className = "btn";
          rBtn.textContent = "Inspect Run: " + String(runId);
          rBtn.addEventListener("click", () => openRunDrawer(String(runId)));
          rBar.appendChild(rBtn);
        }
        secRuns.appendChild(rBar);
        body.appendChild(secRuns);
      }

      hdrBtn.addEventListener("click", () => {
        const nowOpen = !body.hidden;
        if (nowOpen) {
          expandedRoundIds.delete(ridKey);
          body.hidden = true;
          hdrBtn.setAttribute("aria-expanded", "false");
          chev.textContent = "▸";
        } else {
          expandedRoundIds.add(ridKey);
          body.hidden = false;
          hdrBtn.setAttribute("aria-expanded", "true");
          chev.textContent = "▾";
        }
      });

      card.appendChild(hdrBtn);
      card.appendChild(body);
      timeline.appendChild(card);
    });
  }

  async function loadRounds(explicitCampaign) {
    if (STATIC_SNAPSHOT) {
      renderRounds(curRounds);
      return;
    }
    const sel = $("rounds-campaign-select");
    const camp = explicitCampaign !== undefined
      ? String(explicitCampaign || "")
      : String(roundsSelectedCampaign || (sel ? sel.value : "") || "");
    const url = camp ? ("/api/campaign/" + encodeURIComponent(camp) + "/rounds") : "/api/rounds";
    try {
      const resp = await fetch(apiUrl(url));
      if (resp.ok) {
        renderRounds(await resp.json());
      } else {
        showErrorBanner(url, "HTTP " + resp.status);
      }
    } catch (err) {
      showErrorBanner(url, err);
    }
  }

  if ($("rounds-campaign-select")) {
    $("rounds-campaign-select").addEventListener("change", () => {
      roundsSelectedCampaign = $("rounds-campaign-select").value || "";
      if (STATIC_SNAPSHOT) renderRounds(curRounds);
      else loadRounds(roundsSelectedCampaign);
    });
  }
  if ($("rounds-search")) {
    $("rounds-search").addEventListener("input", () => renderRounds(curRounds));
  }
  if ($("btn-rounds-refresh")) {
    $("btn-rounds-refresh").addEventListener("click", () => loadRounds());
  }
  if ($("rounds-status-pills")) {
    const pills = Array.from($("rounds-status-pills").querySelectorAll(".filter-pill"));
    pills.forEach((pill) => {
      pill.addEventListener("click", () => {
        roundsStatusFilter = String(pill.getAttribute("data-status") || "");
        pills.forEach((p) => p.setAttribute("aria-pressed", p === pill ? "true" : "false"));
        renderRounds(curRounds);
      });
    });
  }

  async function refreshAll() {
    try {
      const [sR, rR, lR] = await Promise.all([
        fetch(apiUrl("/api/state")),
        fetch(apiUrl("/api/runs")),
        fetch(apiUrl("/api/lineage")),
      ]);
      if (sR.ok) {
        const st = await sR.json();
        lastRunsRev = st.runs_rev || null;
        lastLineageRev = st.lineage_rev || null;
        const rs0 = st.rounds_summary || null;
        lastRoundsSig = rs0
          ? [rs0.campaign, rs0.round_count, rs0.keep_count, rs0.revert_count, rs0.crash_count, rs0.guard_blocked_count, rs0.confirmed_count, rs0.best_metric, rs0.active_phase].join("|")
          : null;
        renderState(st);
      } else {
        showErrorBanner("/api/state", "HTTP " + sR.status);
      }
      if (rR.ok) renderRunsTable(await rR.json());
      else showErrorBanner("/api/runs", "HTTP " + rR.status);
      if (lR.ok) renderLineage(await lR.json());
      else showErrorBanner("/api/lineage", "HTTP " + lR.status);
      if (activeTab === "rounds") loadRounds();
      if (activeTab === "compliance") refreshCompliance();
      if (activeTab === "radar") refreshRadar();
      if (activeTab === "models") refreshModels();
      if (activeTab === "tables") { refreshTables(); refreshSweeps(); }
      if (activeTab === "traces") { refreshGenAiTraces(); refreshSysMetrics(); }
    } catch (err) {
      showErrorBanner("dashboard refresh", err);
    }
  }

  function applySseState(st, viaRelay) {
    if (!st) return;
    renderState(st);
    const rs = st.rounds_summary || null;
    const roundsSig = rs
      ? [rs.campaign, rs.round_count, rs.keep_count, rs.revert_count, rs.crash_count, rs.guard_blocked_count, rs.confirmed_count, rs.best_metric, rs.active_phase].join("|")
      : null;
    let needRoundsRefresh = false;
    if (st.runs_rev && st.runs_rev !== lastRunsRev) {
      lastRunsRev = st.runs_rev;
      refreshRuns();
      if (activeTab === "tables") refreshTables();
      if (activeTab === "traces") refreshSysMetrics();
      if (activeTab === "rounds") needRoundsRefresh = true;
    }
    if (st.lineage_rev && st.lineage_rev !== lastLineageRev) {
      lastLineageRev = st.lineage_rev;
      refreshLineage();
      if (activeTab === "rounds") needRoundsRefresh = true;
    }
    if (roundsSig !== null && roundsSig !== lastRoundsSig) {
      lastRoundsSig = roundsSig;
      if (activeTab === "rounds") needRoundsRefresh = true;
    }
    if (needRoundsRefresh && !STATIC_SNAPSHOT) {
      loadRounds();
    }
    $("pill-live").textContent = viaRelay ? "SSE Shared" : "SSE Live";
    $("pill-live").className = "pill ok";
  }

  function closeSseTransport() {
    if (sseConn) {
      try { sseConn.close(); } catch (_) {}
      sseConn = null;
    }
    if (sseLeaderTimer) {
      window.clearInterval(sseLeaderTimer);
      sseLeaderTimer = null;
    }
    if (sseWatchdogTimer) {
      window.clearInterval(sseWatchdogTimer);
      sseWatchdogTimer = null;
    }
    isSseLeader = false;
  }

  function openDirectEventSource() {
    if (sseConn) {
      try { sseConn.close(); } catch (_) {}
      sseConn = null;
    }
    if (typeof EventSource === "undefined") return;
    const es = new EventSource(apiUrl("/api/events"));
    sseConn = es;
    es.addEventListener("state", (ev) => {
      try {
        const st = JSON.parse(ev.data);
        applySseState(st, false);
        if (sseChannel && isSseLeader) {
          sseChannel.postMessage({type: "state", tabId: tabId, project: activeProject, state: st});
        }
      } catch (err) {
        showErrorBanner("SSE parse", err);
      }
    });
    es.onerror = () => {
      $("pill-live").textContent = "SSE Reconnecting";
      $("pill-live").className = "pill warn";
    };
  }

  function becomeSseLeader() {
    if (isSseLeader && sseConn) return;
    isSseLeader = true;
    sseLastLeaderSeen = Date.now();
    openDirectEventSource();
    if (sseChannel) {
      if (sseLeaderTimer) window.clearInterval(sseLeaderTimer);
      sseChannel.postMessage({type: "leader_hb", tabId: tabId, project: activeProject, state: curState});
      sseLeaderTimer = window.setInterval(() => {
        if (isSseLeader && sseChannel) {
          sseChannel.postMessage({type: "leader_hb", tabId: tabId, project: activeProject});
        }
      }, 2000);
    }
  }

  function connectSse() {
    closeSseTransport();
    if (sseChannel) {
      try { sseChannel.close(); } catch (_) {}
      sseChannel = null;
    }
    if (typeof EventSource === "undefined") return;
    if (typeof BroadcastChannel === "undefined") {
      becomeSseLeader();
      return;
    }
    try {
      sseChannel = new BroadcastChannel("nn-ui-sse");
    } catch (_) {
      becomeSseLeader();
      return;
    }
    sseLastLeaderSeen = 0;
    sseChannel.onmessage = (ev) => {
      const msg = ev && ev.data;
      if (!msg || typeof msg !== "object" || msg.tabId === tabId) return;
      if (String(msg.project || "") !== String(activeProject || "")) return;
      if (msg.type === "hello") {
        if (isSseLeader && sseChannel) {
          sseChannel.postMessage({type: "leader_hb", tabId: tabId, project: activeProject, state: curState});
        }
      } else if (msg.type === "leader_hb") {
        if (isSseLeader && String(msg.tabId) < tabId) {
          // Deterministic tie-break: lower tabId keeps the single EventSource
          closeSseTransport();
        }
        if (!isSseLeader) {
          sseLastLeaderSeen = Date.now();
          if (msg.state) applySseState(msg.state, true);
        }
      } else if (msg.type === "state") {
        if (!isSseLeader) {
          sseLastLeaderSeen = Date.now();
          applySseState(msg.state, true);
        }
      } else if (msg.type === "bye") {
        if (!isSseLeader) {
          sseLastLeaderSeen = 0;
          window.setTimeout(() => {
            if (!isSseLeader && (Date.now() - sseLastLeaderSeen) > 300) becomeSseLeader();
          }, 80 + Math.floor(Math.random() * 140));
        }
      }
    };
    sseChannel.postMessage({type: "hello", tabId: tabId, project: activeProject});
    window.setTimeout(() => {
      if (!isSseLeader && sseLastLeaderSeen === 0) becomeSseLeader();
    }, 350);
    sseWatchdogTimer = window.setInterval(() => {
      if (!isSseLeader && (Date.now() - sseLastLeaderSeen) > 4500) {
        becomeSseLeader();
      }
    }, 2500);
  }

  window.addEventListener("pagehide", () => {
    if (isSseLeader && sseChannel) {
      try { sseChannel.postMessage({type: "bye", tabId: tabId, project: activeProject}); } catch (_) {}
    }
    closeSseTransport();
    if (sseChannel) {
      try { sseChannel.close(); } catch (_) {}
      sseChannel = null;
    }
  });

  async function initProjectRoots() {
    const sel = $("project-root-select");
    if (!sel || STATIC_SNAPSHOT) return;
    try {
      const resp = await fetch("/api/roots");
      if (!resp.ok) {
        showErrorBanner("/api/roots", "HTTP " + resp.status);
        return;
      }
      const data = await resp.json();
      const roots = Array.isArray(data.roots) ? data.roots : [];
      if (roots.length <= 1) {
        sel.style.display = "none";
        return;
      }
      clearEl(sel);
      for (const r of roots) {
        const o = document.createElement("option");
        o.value = String(r.id);
        o.textContent = String(r.name || r.id);
        sel.appendChild(o);
      }
      activeProject = String(data.default || roots[0].id);
      sel.value = activeProject;
      sel.style.display = "inline-block";
      sel.addEventListener("change", () => {
        activeProject = sel.value;
        lastRunsRev = null;
        lastLineageRev = null;
        lastRoundsSig = null;
        roundsSelectedCampaign = "";
        expandedRoundIds.clear();
        lastAlertSig = null;
        lastControlCampSig = null;
        for (const k of Object.keys(extraCurves)) delete extraCurves[k];
        for (const k of Object.keys(timeCurves)) delete timeCurves[k];
        refreshAll();
        connectSse();
      });
    } catch (err) {
      showErrorBanner("/api/roots", err);
    }
  }

  if (STATIC_SNAPSHOT) {
    renderState(STATIC_SNAPSHOT.state);
    renderRunsTable(STATIC_SNAPSHOT.runs);
    renderLineage(STATIC_SNAPSHOT.lineage);
    if (curRounds) renderRounds(curRounds);
    if (curCompliance) renderCompliance(curCompliance);
    if (curRadar) renderRadar(curRadar);
    if (curModels) renderModels(curModels);
    if (curTables) renderTablesView(curTables);
    if (curSweeps) {
      const swMeta = $("sweeps-meta");
      const swSel = $("sweeps-select");
      const swList = Array.isArray(curSweeps.sweeps) ? curSweeps.sweeps : [];
      if (swMeta) swMeta.textContent = swList.length + " sweep(s)";
      if (swSel) {
        clearEl(swSel);
        for (const sw of swList) {
          const opt = document.createElement("option");
          opt.value = String(sw.sweep_id);
          opt.textContent = String(sw.name || sw.sweep_id) + " [" + String(sw.sampler || "tpe") + "] (" + String(sw.sweep_id) + ")";
          swSel.appendChild(opt);
        }
      }
      renderSweepDetail(curSweepDetail);
    }
    if (curGenAiList) {
      renderGenAiList(curGenAiList, curGenAiTrace ? curGenAiTrace.trace_id : undefined);
      renderGenAiTrace(curGenAiTrace);
    }
    if (curSysMetrics) renderSysMetrics(curSysMetrics);
    $("readonly-hint").textContent = "Static offline snapshot — 100% air-gapped HTML export.";
  } else {
    initProjectRoots();
    refreshAll();
    connectSse();
    if (INTERACTIVE_ENABLED) {
      const drawer = $("human-controls-drawer");
      const lockPill = $("ctrl-lock-pill");
      const unlockRow = $("ctrl-unlock-row");
      const panel = $("ctrl-panel");
      const statusEl = $("ctrl-status");
      const TOKEN_KEY = "nn_ui_control_token";
      drawer.style.display = "block";

      function syncLockUi() {
        const tok = window.sessionStorage.getItem(TOKEN_KEY) || "";
        const unlocked = tok.length > 0;
        unlockRow.style.display = unlocked ? "none" : "flex";
        panel.style.display = unlocked ? "block" : "none";
        lockPill.textContent = unlocked ? "Unlocked (sessionStorage)" : "Locked";
        lockPill.className = "pill " + (unlocked ? "ok" : "warn");
      }

      $("btn-ctrl-unlock").addEventListener("click", async () => {
        const val = ($("ctrl-token-input").value || "").trim();
        if (!val) {
          statusEl.textContent = "Enter the terminal bearer token first.";
          return;
        }
        try {
          const resp = await fetch("/api/control/verify", {
            method: "GET",
            headers: {"Authorization": "Bearer " + val},
          });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            statusEl.textContent = "Unlock failed (" + resp.status + "): invalid bearer token.";
            return;
          }
          window.sessionStorage.setItem(TOKEN_KEY, val);
          $("ctrl-token-input").value = "";
          statusEl.textContent = "Bearer token verified; controls unlocked for this browser tab.";
          syncLockUi();
        } catch (err) {
          statusEl.textContent = "Token verification request failed: " + String(err);
        }
      });

      $("btn-ctrl-lock").addEventListener("click", () => {
        window.sessionStorage.removeItem(TOKEN_KEY);
        statusEl.textContent = "Controls locked and token cleared from sessionStorage.";
        syncLockUi();
      });

      async function sendControl(payload) {
        const tok = window.sessionStorage.getItem(TOKEN_KEY) || "";
        if (!tok) {
          statusEl.textContent = "Unlock controls with your terminal bearer token first.";
          return;
        }
        const selCamp = ($("ctrl-campaign-select") && $("ctrl-campaign-select").value) || "";
        const inpCamp = ($("ctrl-campaign").value || "").trim();
        const camp = inpCamp || selCamp || ((curState && curState.campaigns && curState.campaigns[0] && curState.campaigns[0].name) || "");
        if (!camp) {
          statusEl.textContent = "Specify or select a campaign name first.";
          return;
        }
        try {
          const bodyObj = Object.assign({campaign: camp}, payload);
          if (activeProject) bodyObj.project = activeProject;
          const resp = await fetch("/api/control", {
            method: "POST",
            headers: {"Content-Type": "application/json", "Authorization": "Bearer " + tok},
            body: JSON.stringify(bodyObj),
          });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            statusEl.textContent = "Control rejected (" + resp.status + "): " + String(data.error || resp.statusText);
            if (resp.status === 401) {
              window.sessionStorage.removeItem(TOKEN_KEY);
              syncLockUi();
            }
            return;
          }
          statusEl.textContent = "OK: " + String(data.action) + " applied to campaign '" + String(data.campaign) + "'.";
        } catch (err) {
          statusEl.textContent = "Control request failed: " + String(err);
        }
      }

      $("btn-ctrl-pause").addEventListener("click", () => sendControl({action: "pause"}));
      $("btn-ctrl-resume").addEventListener("click", () => sendControl({action: "resume"}));
      $("btn-ctrl-stop").addEventListener("click", () => {
        const selCamp = ($("ctrl-campaign-select") && $("ctrl-campaign-select").value) || "";
        const inpCamp = ($("ctrl-campaign").value || "").trim();
        const camp = inpCamp || selCamp || ((curState && curState.campaigns && curState.campaigns[0] && curState.campaigns[0].name) || "campaign");
        if (!window.confirm("Stop campaign '" + camp + "'? This writes stop.request and halts further iterations.")) {
          statusEl.textContent = "Stop cancelled.";
          return;
        }
        sendControl({action: "stop"});
      });
      $("btn-ctrl-hint").addEventListener("click", () => {
        const txt = ($("ctrl-hint-text").value || "").trim();
        sendControl({action: "inject_hint", text: txt});
      });
      $("btn-ctrl-pin").addEventListener("click", () => {
        const sha = ($("ctrl-pin-commit").value || "").trim();
        sendControl({action: "pin_candidate", commit: sha});
      });
      syncLockUi();
    } else {
      $("readonly-hint").textContent = "Read-only dashboard — launch with `nn ui --interactive` to enable token-protected human pause/resume/hint controls.";
    }
  }
})();
