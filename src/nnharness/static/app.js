(function() {
  "use strict";
  const COLORS = ["#38bdf8", "#22c55e", "#f59e0b", "#a78bfa", "#f472b6", "#2dd4bf", "#fb7185", "#facc15"];
  const PAGE_SIZE = 25;

  let curState = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.state : null;
  let curRuns = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.runs : null;
  let curLineage = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.lineage : null;
  let lastRunsRev = null;
  let lastLineageRev = null;
  let logScaleY = false;
  let chartMode = "curves"; // "curves" | "pareto"
  const hiddenSeries = new Set();
  let runsPage = 1;
  let sortCol = null;
  let sortAsc = true;

  const $ = (id) => document.getElementById(id);

  function toggleTheme() {
    const htmlEl = document.documentElement;
    const next = htmlEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    htmlEl.setAttribute("data-theme", next);
  }
  $("btn-theme").addEventListener("click", toggleTheme);

  document.addEventListener("keydown", (ev) => {
    const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (ev.key === "/") {
      ev.preventDefault();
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

  function syncControlCampaignSelect(campaigns) {
    const sel = $("ctrl-campaign-select");
    if (!sel) return;
    const prev = sel.value;
    clearEl(sel);
    const list = Array.isArray(campaigns) ? campaigns : [];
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

    const al = (st.alerts && st.alerts.items) ? st.alerts.items : [];
    const banner = $("alert-banner");
    clearEl(banner);
    if (al.length > 0) {
      banner.style.display = "block";
      banner.className = st.alerts.has_critical ? "crit" : "";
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
      $("kpi-cache-sub").textContent = "Saved $" + Number(cp.total_saved_usd || 0).toFixed(4) + " | Penalty $" + Number(cp.total_miss_penalty_usd || 0).toFixed(4);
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
    $("chart-title").textContent = "Pareto Frontier Scatter (Metric vs. Cost)";
    const runs = (runsPayload && runsPayload.runs) ? runsPayload.runs : [];
    const pts = [];
    for (const r of runs) {
      const mv = r.metric_value;
      const c = (typeof r.duration_s === "number" && Number.isFinite(r.duration_s)) ? r.duration_s : r.vram_gb;
      if (typeof mv === "number" && Number.isFinite(mv) && typeof c === "number" && Number.isFinite(c)) {
        pts.push({run_id: r.run_id, x: c, y: mv, pareto: !!r.pareto, ok: r.constraints_ok !== false});
      }
    }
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
      xlbl.textContent = fmtNum(xval, 3) + "s";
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
        tip.textContent = p.run_id + (p.pareto ? " [PARETO]" : "") + "\nmetric = " + fmtNum(p.y, 6) + "\ncost = " + fmtNum(p.x, 4) + "s";
        tip.style.left = Math.min(440, sx(p.x) + 10) + "px";
        tip.style.top = Math.max(8, sy(p.y) - 22) + "px";
      });
      dot.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      svg.appendChild(dot);
    }
    const note = document.createElement("span");
    note.textContent = "Green = Pareto frontier (" + frontier.length + ") | Blue = dominated (" + (pts.length - frontier.length) + ")";
    legend.appendChild(note);
  }

  function renderCurves(runsPayload) {
    if (chartMode === "pareto") {
      renderParetoChart(runsPayload);
      return;
    }
    $("chart-title").textContent = "Live Training Curves (Inline SVG)";
    const svg = $("curve-svg");
    const legend = $("curve-legend");
    const sel = $("curve-metric-select");
    clearEl(svg);
    clearEl(legend);
    if (!runsPayload || !runsPayload.curves) return;

    const curves = runsPayload.curves;
    const allKeys = new Set();
    for (const seriesMap of Object.values(curves)) {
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
    for (const [rid, smap] of Object.entries(curves)) {
      if (smap && smap[activeKey] && smap[activeKey].points && smap[activeKey].points.length > 0) {
        allPlotted.push({run_id: rid, pts: smap[activeKey].points});
      }
    }
    if (allPlotted.length === 0) return;

    const plotted = allPlotted.filter((item) => !hiddenSeries.has(item.run_id));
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
      xlbl.textContent = String(Math.round(stepV));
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
      const last = item.pts[item.pts.length - 1];
      if (!isHidden) {
        const polyPts = item.pts.map(([x, y]) => sx(x).toFixed(1) + "," + sy(y).toFixed(1)).join(" ");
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

    // Interactive full-curve step hover overlay
    const hitRect = svgEl("rect", {x: padL, y: padT, width: W - padL - padR, height: H - padT - padB, fill: "transparent"});
    hitRect.addEventListener("mousemove", (ev) => {
      if (plotted.length === 0) return;
      const rect = svg.getBoundingClientRect();
      const relX = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * W;
      const clampedX = Math.max(padL, Math.min(W - padR, relX));
      const hoverStep = minX + ((clampedX - padL) / (W - padL - padR)) * (maxX - minX);
      crosshair.setAttribute("x1", clampedX.toFixed(1));
      crosshair.setAttribute("x2", clampedX.toFixed(1));
      crosshair.style.display = "block";
      const lines = [activeKey + " @ step ~" + Math.round(hoverStep)];
      for (const item of plotted.slice(0, 6)) {
        let bestPt = item.pts[0], bestDist = Math.abs(item.pts[0][0] - hoverStep);
        for (const pt of item.pts) {
          const d = Math.abs(pt[0] - hoverStep);
          if (d < bestDist) { bestDist = d; bestPt = pt; }
        }
        lines.push(item.run_id + ": " + fmtNum(bestPt[1], 5) + " (s=" + bestPt[0] + ")");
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
  $("curve-log-toggle").addEventListener("click", () => {
    logScaleY = !logScaleY;
    $("curve-log-toggle").setAttribute("aria-pressed", logScaleY ? "true" : "false");
    renderCurves(curRuns);
  });
  $("curve-mode-toggle").addEventListener("click", () => {
    chartMode = chartMode === "curves" ? "pareto" : "curves";
    $("curve-mode-toggle").setAttribute("aria-pressed", chartMode === "pareto" ? "true" : "false");
    $("curve-log-toggle").style.display = chartMode === "curves" ? "inline-block" : "none";
    $("curve-metric-select").style.display = chartMode === "curves" ? "inline-block" : "none";
    renderCurves(curRuns);
  });

  function renderRunsTable(runsPayload) {
    if (!runsPayload) return;
    curRuns = runsPayload;
    const allRuns = runsPayload.runs || [];

    const selA = $("diff-a"), selB = $("diff-b");
    const prevA = selA.value, prevB = selB.value;
    clearEl(selA); clearEl(selB);
    for (const r of allRuns) {
      const optA = document.createElement("option"); optA.value = r.run_id; optA.textContent = r.run_id;
      const optB = document.createElement("option"); optB.value = r.run_id; optB.textContent = r.run_id;
      selA.appendChild(optA); selB.appendChild(optB);
    }
    if (allRuns.length >= 2) {
      selA.value = prevA || allRuns[allRuns.length - 1].run_id;
      selB.value = prevB || allRuns[0].run_id;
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
      bA.addEventListener("click", () => { selA.value = r.run_id; });
      const bB = document.createElement("button");
      bB.className = "btn"; bB.type = "button"; bB.textContent = "B";
      bB.style.marginLeft = "4px";
      bB.addEventListener("click", () => { selB.value = r.run_id; loadDiff(); });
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
  document.querySelectorAll("th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.getAttribute("data-sort");
      if (sortCol === col) sortAsc = !sortAsc;
      else { sortCol = col; sortAsc = true; }
      renderRunsTable(curRuns);
    });
  });

  function artifactSrcUrl(runId, filename) {
    const key = String(runId) + "/" + String(filename);
    if (STATIC_SNAPSHOT && STATIC_SNAPSHOT.static_artifacts && typeof STATIC_SNAPSHOT.static_artifacts[key] === "string") {
      const uri = STATIC_SNAPSHOT.static_artifacts[key];
      if (uri.startsWith("data:image/")) return uri;
      return "";
    }
    if (STATIC_SNAPSHOT) return "";
    const encodedRel = String(filename).split("/").map(encodeURIComponent).join("/");
    return "/api/artifact/" + encodeURIComponent(String(runId)) + "/" + encodedRel;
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
    clearEl(svg); clearEl(extra);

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
        svg.appendChild(svgEl("circle", {cx: x, cy: y, r: 9, fill: fill, class: "svg-node"}));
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

  async function loadDiff() {
    const out = $("diff-output");
    const stat = $("diff-stat");
    clearEl(out);
    if (STATIC_SNAPSHOT) {
      stat.textContent = "Diff viewer requires live `nn ui` server (disabled in static offline export).";
      return;
    }
    const a = $("diff-a").value;
    const b = $("diff-b").value;
    if (!a || !b) return;
    try {
      const resp = await fetch("/api/diff?a=" + encodeURIComponent(a) + "&b=" + encodeURIComponent(b));
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        stat.textContent = "Error: " + String(data.error || resp.statusText);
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

  async function refreshRuns() {
    try {
      const rR = await fetch("/api/runs");
      if (rR.ok) renderRunsTable(await rR.json());
    } catch (_) {}
  }

  async function refreshLineage() {
    try {
      const lR = await fetch("/api/lineage");
      if (lR.ok) renderLineage(await lR.json());
    } catch (_) {}
  }

  async function refreshAll() {
    try {
      const [sR, rR, lR] = await Promise.all([fetch("/api/state"), fetch("/api/runs"), fetch("/api/lineage")]);
      if (sR.ok) {
        const st = await sR.json();
        lastRunsRev = st.runs_rev || null;
        lastLineageRev = st.lineage_rev || null;
        renderState(st);
      }
      if (rR.ok) renderRunsTable(await rR.json());
      if (lR.ok) renderLineage(await lR.json());
    } catch (_) {}
  }

  if (STATIC_SNAPSHOT) {
    renderState(STATIC_SNAPSHOT.state);
    renderRunsTable(STATIC_SNAPSHOT.runs);
    renderLineage(STATIC_SNAPSHOT.lineage);
    $("readonly-hint").textContent = "Static offline snapshot — 100% air-gapped HTML export.";
  } else {
    refreshAll();
    if (typeof EventSource !== "undefined") {
      const es = new EventSource("/api/events");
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

      $("btn-ctrl-unlock").addEventListener("click", () => {
        const val = ($("ctrl-token-input").value || "").trim();
        if (!val) {
          statusEl.textContent = "Enter the terminal bearer token first.";
          return;
        }
        window.sessionStorage.setItem(TOKEN_KEY, val);
        $("ctrl-token-input").value = "";
        statusEl.textContent = "Controls unlocked for this browser tab.";
        syncLockUi();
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
          const resp = await fetch("/api/control", {
            method: "POST",
            headers: {"Content-Type": "application/json", "Authorization": "Bearer " + tok},
            body: JSON.stringify(Object.assign({campaign: camp}, payload)),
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
      $("btn-ctrl-stop").addEventListener("click", () => sendControl({action: "stop"}));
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
