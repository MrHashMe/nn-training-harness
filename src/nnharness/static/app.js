(function() {
  "use strict";
  const COLORS = ["#38bdf8", "#22c55e", "#f59e0b", "#a78bfa", "#f472b6", "#2dd4bf", "#fb7185", "#facc15"];
  const PAGE_SIZE = 25;
  const THEME_KEY = "nn_ui_theme";

  let curState = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.state : null;
  let curRuns = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.runs : null;
  let curLineage = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.lineage : null;
  let curCompliance = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.compliance || null) : null;
  let curRadar = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.radar || null) : null;
  let curModels = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.models || null) : null;
  let activeQueryRuns = null;
  let activeQueryExpr = "";
  let activeProject = "";
  let activeTab = "overview";
  let lastRunsRev = null;
  let lastLineageRev = null;
  let lastAlertSig = null;
  let lastControlCampSig = null;
  let logScaleY = false;
  let xAxisMode = "step"; // "step" | "time"
  let emaWeight = 0.0;
  let chartMode = "curves"; // "curves" | "pareto"
  const hiddenSeries = new Set();
  const extraCurves = {}; // uncapped per-run curves from /api/curve/<id>
  const timeCurves = {}; // wall-time curves from /api/curve/<id>
  let runsPage = 1;
  let sortCol = null;
  let sortAsc = true;
  let traceRegex = false;
  let sseConn = null;
  let drawerRunId = null;

  const $ = (id) => document.getElementById(id);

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
    if (tabName === "compliance" && !STATIC_SNAPSHOT) {
      refreshCompliance();
    } else if (tabName === "radar" && !STATIC_SNAPSHOT) {
      refreshRadar();
    } else if (tabName === "models" && !STATIC_SNAPSHOT) {
      refreshModels();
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
    const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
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
      const col = p.pareto ? "#22c55e" : (p.ok ? "#38bdf8" : "#ef4444");
      const dot = svgEl("circle", {cx: sx(p.x).toFixed(1), cy: sy(p.y).toFixed(1), r: p.pareto ? 5 : 3.5, fill: col, class: "svg-node"});
      dot.addEventListener("mouseenter", () => {
        tip.style.display = "block";
        tip.textContent = p.run_id + (p.pareto ? " [PARETO]" : "") + "\nmetric = " + fmtNum(p.y, 6) + "\ncost = " + fmtNum(p.x, 4) + costUnit(p.cost_key);
        tip.style.left = Math.min(440, sx(p.x) + 10) + "px";
        tip.style.top = Math.max(8, sy(p.y) - 22) + "px";
      });
      dot.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      dot.addEventListener("click", () => openRunDrawer(p.run_id));
      svg.appendChild(dot);
    }
    const note = document.createElement("span");
    note.textContent = "Green = Pareto frontier (" + frontier.length + ") | Blue = dominated (" + (pts.length - frontier.length) + ") | X-unit: " + axisUnit.trim();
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
        }
      } catch (_) {}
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
      let stroke = COLORS[idx % COLORS.length];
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

  function renderCurves(runsPayload) {
    if (chartMode === "pareto") {
      renderParetoChart(runsPayload);
      return;
    }
    if (chartMode === "pcoords") {
      renderParallelCoords(runsPayload);
      return;
    }
    $("chart-title").textContent = "Live Training Curves (" + (xAxisMode === "time" ? "Wall-Time s" : "Step") + (emaWeight > 0 ? ", EMA=" + emaWeight.toFixed(2) : "") + ")";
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

    const plotted = allPlotted.filter((item) => !hiddenSeries.has(item.run_id)).map((item) => ({
      run_id: item.run_id,
      rawPts: item.pts,
      pts: computeEma(item.pts, emaWeight),
    }));
    const yTransform = (v) => logScaleY ? Math.log10(Math.max(1e-9, v)) : v;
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
    const padL = 56, padR = 18, padT = 18, padB = 34, W = 640, H = 290;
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

    const tip = $("curve-tip");
    allPlotted.forEach((item, idx) => {
      const col = COLORS[idx % COLORS.length];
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
  function syncChartModeControls() {
    $("curve-mode-toggle").setAttribute("aria-pressed", chartMode === "pareto" ? "true" : "false");
    if ($("curve-mode-pcoords")) {
      $("curve-mode-pcoords").setAttribute("aria-pressed", chartMode === "pcoords" ? "true" : "false");
    }
    const showCurveCtls = chartMode === "curves" ? "inline-flex" : "none";
    $("curve-log-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
    $("curve-xaxis-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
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
      tr.addEventListener("click", (ev) => {
        if (ev.target && ev.target.tagName && ev.target.tagName.toUpperCase() === "BUTTON") return;
        openRunDrawer(r.run_id);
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
    $("run-drawer").classList.remove("open");
    $("run-drawer-backdrop").classList.remove("open");
    drawerRunId = null;
  }
  $("drawer-close-btn").addEventListener("click", closeRunDrawer);
  $("run-drawer-backdrop").addEventListener("click", closeRunDrawer);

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
    drawerRunId = runId;
    $("drawer-title").textContent = "Run Inspector: " + runId;
    const body = $("drawer-body");
    const plotBtn = $("drawer-plot-btn");
    clearEl(body);
    plotBtn.style.display = "none";
    $("run-drawer").classList.add("open");
    $("run-drawer-backdrop").classList.add("open");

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
        const fill = (st === "keep" || st === "improve" || st === "baseline") ? "#22c55e"
          : (st === "debug" ? "#f59e0b" : ((st === "crash" || st === "pruned") ? "#ef4444" : "#38bdf8"));
        const circle = svgEl("circle", {cx: x, cy: y, r: 9, fill: fill, class: "svg-node"});
        const tipLines = [
          String(n.label || n.id || st) + " [" + st + "]",
          "commit: " + String(n.commit || "-"),
          "score: " + (n.score != null ? fmtNum(Number(n.score), 6) : "-") + (n.delta != null ? (" (delta " + fmtNum(Number(n.delta), 5) + ")") : ""),
        ];
        if (n.why) tipLines.push("why: " + String(n.why));
        circle.addEventListener("mouseenter", () => {
          if (!lTip) return;
          lTip.textContent = tipLines.join("\n");
          lTip.style.display = "block";
          lTip.style.left = Math.min(340, Math.max(8, x + 12)) + "px";
          lTip.style.top = Math.max(8, y - 16) + "px";
        });
        circle.addEventListener("mouseleave", () => {
          if (lTip) lTip.style.display = "none";
        });
        circle.addEventListener("click", () => {
          svg.querySelectorAll("circle.svg-node").forEach((el) => el.classList.remove("selected"));
          circle.classList.add("selected");
          if (lDetail) {
            lDetail.style.display = "block";
            lDetail.textContent = tipLines.join(" | ");
          }
        });
        svg.appendChild(circle);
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
      m.textContent = "Run `nn vaccine` to test evaluator hardening against 7 exploit probes.";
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
      m.textContent = "Run `nn capsule` to generate an EU AI Act / NIST compliance scorecard.";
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
    } catch (_) {}
  }

  async function refreshLineage() {
    try {
      const lR = await fetch(apiUrl("/api/lineage"));
      if (lR.ok) renderLineage(await lR.json());
    } catch (_) {}
  }

  async function refreshCompliance() {
    try {
      const cR = await fetch(apiUrl("/api/compliance"));
      if (cR.ok) renderCompliance(await cR.json());
    } catch (_) {}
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
      tr.addEventListener("click", () => { if (m.run_id) openRunDrawer(m.run_id); });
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
    } catch (_) {}
  }

  async function refreshRadar() {
    try {
      const rR = await fetch(apiUrl("/api/radar"));
      if (rR.ok) renderRadar(await rR.json());
    } catch (_) {}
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
        renderState(st);
      }
      if (rR.ok) renderRunsTable(await rR.json());
      if (lR.ok) renderLineage(await lR.json());
      if (activeTab === "compliance") refreshCompliance();
      if (activeTab === "radar") refreshRadar();
      if (activeTab === "models") refreshModels();
    } catch (_) {}
  }

  function connectSse() {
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
        renderState(st);
        if (st.runs_rev && st.runs_rev !== lastRunsRev) {
          lastRunsRev = st.runs_rev;
          refreshRuns();
        }
        if (st.lineage_rev && st.lineage_rev !== lastLineageRev) {
          lastLineageRev = st.lineage_rev;
          refreshLineage();
        }
        $("pill-live").textContent = "SSE Live";
        $("pill-live").className = "pill ok";
      } catch (_) {}
    });
    es.onerror = () => {
      $("pill-live").textContent = "SSE Reconnecting";
      $("pill-live").className = "pill warn";
    };
  }

  async function initProjectRoots() {
    const sel = $("project-root-select");
    if (!sel || STATIC_SNAPSHOT) return;
    try {
      const resp = await fetch("/api/roots");
      if (!resp.ok) return;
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
        lastAlertSig = null;
        lastControlCampSig = null;
        for (const k of Object.keys(extraCurves)) delete extraCurves[k];
        for (const k of Object.keys(timeCurves)) delete timeCurves[k];
        refreshAll();
        connectSse();
      });
    } catch (_) {}
  }

  if (STATIC_SNAPSHOT) {
    renderState(STATIC_SNAPSHOT.state);
    renderRunsTable(STATIC_SNAPSHOT.runs);
    renderLineage(STATIC_SNAPSHOT.lineage);
    if (curCompliance) renderCompliance(curCompliance);
    if (curRadar) renderRadar(curRadar);
    if (curModels) renderModels(curModels);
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
