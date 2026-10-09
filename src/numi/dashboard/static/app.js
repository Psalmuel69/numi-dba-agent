"use strict";
// Numi operations dashboard: read-only pages over the dashboard service's
// /api routes. Every value from the server is inserted with textContent
// (query text, incident evidence and audit targets can contain anything).
(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const $ = (id) => document.getElementById(id);

  // --- DOM helpers -------------------------------------------------------------------
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }
  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
    return node;
  }
  function replace(target, ...children) {
    target.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  }
  function onEnter(handler) {
    return (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); handler(); } };
  }

  // --- formatting ---------------------------------------------------------------------
  const nf = new Intl.NumberFormat();
  function compact(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "–";
    const v = Number(n);
    if (Math.abs(v) >= 10000) return new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(v);
    return nf.format(Math.round(v * 10) / 10);
  }
  function ago(iso) {
    if (!iso) return "–";
    const s = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000));
    if (s < 60) return `${s}s ago`;
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  }
  function duration(minutes) {
    if (minutes === null || minutes === undefined) return "–";
    if (minutes < 60) return `${minutes}m`;
    if (minutes < 1440) return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
    return `${Math.floor(minutes / 1440)}d ${Math.floor((minutes % 1440) / 60)}h`;
  }
  const local = (iso) => (iso ? new Date(iso).toLocaleString() : "");
  const clock = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
  const stamp = (iso) => (iso ? new Date(iso).toLocaleString([], { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "");
  function size(mb) {
    if (mb === null || mb === undefined) return null;
    return mb >= 1024 ? `${compact(mb / 1024)} GB` : `${compact(mb)} MB`;
  }
  function words(code) {
    if (!code) return "";
    const text = String(code).toLowerCase().replace(/_/g, " ");
    return text.charAt(0).toUpperCase() + text.slice(1);
  }
  const TOOLS = {
    "database.kill_session": "End session", "database.cancel_query": "Cancel query",
    "database.update_statistics": "Update statistics", "database.rebuild_index": "Rebuild index",
    "database.create_index": "Create index", "database.modify_configuration": "Change a setting",
    "database.restart_instance": "Restart instance", "database.failover": "Fail over",
  };
  const tool = (id) => TOOLS[id] || words(String(id || "").replace(/^database\./, ""));
  const PLATFORMS = { postgresql: "PostgreSQL", sqlserver: "SQL Server", mysql: "MySQL", mariadb: "MariaDB" };
  const ENVS = { production: "Production", uat: "UAT", development: "Development" };
  const KINDS = {
    BLOCKING_CHAIN: "Blocking chain", CONNECTION_SATURATION: "Connection saturation", CONNECTION_SPIKE: "Connection spike",
    SERVER_UNREACHABLE: "Server unreachable", MONITORING_BLIND: "Monitoring blind", REPLICATION_LAG: "Replication lag",
    BACKUP_STALE: "Backup stale", CAPACITY_RISK: "Storage pressure", LONG_RUNNING_QUERY: "Long-running query",
    CPU_PRESSURE: "CPU pressure", MEMORY_PRESSURE: "Memory pressure", MAINTENANCE_DUE: "Maintenance",
  };
  const kind = (code) => KINDS[code] || words(code);
  const STATES = { AWAITING_APPROVAL: "Awaiting approval", REMEDIATING: "Fixing" };
  const stateName = (code) => STATES[code] || words(code);
  const INVESTIGATION = {
    INVESTIGATING: "Running", AWAITING_CLARIFICATION: "Waiting for an answer",
    CONCLUDED_VERIFIED: "Concluded · verified", CONCLUDED_UNVERIFIED: "Concluded · not verified", CONCLUDED_UNRESOLVED: "Concluded · not resolved", CONCLUDED_NO_ACTION: "Concluded",
  };
  const EVENTS = { REMEDIATION_PROPOSED: "Fix proposed", ACTION_EXECUTED: "Action run", NO_AUTOMATIC_REMEDIATION: "No automatic fix", MAINTENANCE_ITEM: "Maintenance step" };

  // --- marks (status never by color alone) -------------------------------------------------
  function icon(shape, color, cls = "status-icon") {
    const s = svgEl("svg", { viewBox: "0 0 10 10", class: cls, "aria-hidden": "true" });
    if (shape === "triangle") s.append(svgEl("path", { d: "M5 0.5 L9.6 9.2 L0.4 9.2 Z", fill: color }));
    else if (shape === "square") s.append(svgEl("rect", { x: 0.5, y: 0.5, width: 9, height: 9, rx: 1.5, fill: color }));
    else if (shape === "ring") s.append(svgEl("circle", { cx: 5, cy: 5, r: 3.6, fill: "none", stroke: color, "stroke-width": 2 }));
    else if (shape === "cross") s.append(svgEl("path", { d: "M2 2 L8 8 M8 2 L2 8", stroke: color, "stroke-width": 2, "stroke-linecap": "round" }));
    else if (shape === "check") s.append(svgEl("path", { d: "M1.5 5.5 L4 8 L8.5 2.5", fill: "none", stroke: color, "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" }));
    else s.append(svgEl("circle", { cx: 5, cy: 5, r: 4.5, fill: color }));
    return s;
  }
  const STATUS = {
    ok: { label: "Healthy", color: "var(--good)", shape: "circle" },
    attention: { label: "Needs attention", color: "var(--warning)", shape: "triangle" },
    stale: { label: "No recent probe", color: "var(--muted)", shape: "ring" },
    down: { label: "Unreachable", color: "var(--critical)", shape: "square" },
  };
  const statusMark = (status) => { const s = STATUS[status] || STATUS.stale; return el("span", { class: "status" }, icon(s.shape, s.color), s.label); };
  function chip(label, color, shape = "dot", title = null) {
    if (shape === "dot") {
      const dot = el("span", { class: "dot" });
      dot.style.background = color;
      return el("span", { class: "chip", title }, dot, label);
    }
    return el("span", { class: "chip", title }, icon(shape, color), label);
  }
  const PRIORITY = { P1: "var(--critical)", P2: "var(--serious)", P3: "var(--warning)", P4: "var(--muted)" };
  const priorityChip = (p) => chip(p || "P4", PRIORITY[p || "P4"] || "var(--muted)", "dot", `Priority ${p || "P4"}`);
  const STATE_COLOR = {
    ESCALATED: "var(--critical)", AWAITING_APPROVAL: "var(--warning)", DETECTED: "var(--serious)", INVESTIGATING: "var(--accent)",
    DIAGNOSED: "var(--accent)", REMEDIATING: "var(--accent)", MITIGATED: "var(--good)", RESOLVED: "var(--good)", RECOVERED: "var(--good)",
  };
  const stateChip = (s) => chip(stateName(s), STATE_COLOR[s] || "var(--muted)");
  const RISK = { LOW: ["var(--good)", "check"], MEDIUM: ["var(--warning)", "triangle"], HIGH: ["var(--serious)", "triangle"], CRITICAL: ["var(--critical)", "square"] };
  const riskChip = (r) => (r ? chip(words(r), RISK[r] ? RISK[r][0] : "var(--muted)", RISK[r] ? RISK[r][1] : "dot") : "—");
  function policyChip(p) {
    if (!p) return "—";
    if (p.startsWith("ALLOW; waived")) return chip(`Allowed · autonomy ${p.split("level ").pop()}`, "var(--good)", "check");
    const map = { ALLOW: ["Allowed", "var(--good)", "check"], REQUIRES_APPROVAL: ["Approval required", "var(--warning)", "triangle"], DENY: ["Denied", "var(--critical)", "cross"], APPROVED: ["Approved", "var(--good)", "check"], REJECTED: ["Rejected", "var(--critical)", "cross"] };
    const m = map[p] || [words(p), "var(--muted)", "dot"];
    return chip(m[0], m[1], m[2]);
  }
  function executionChip(e) {
    if (!e) return "—";
    const map = { EXECUTED: ["Executed", "var(--good)", "check"], FAILED: ["Failed", "var(--critical)", "cross"], REFUSED: ["Refused", "var(--serious)", "cross"], DATABASE_OFFLINE: ["Database offline", "var(--muted)", "ring"] };
    const m = map[e] || [words(e), "var(--muted)", "dot"];
    return chip(m[0], m[1], m[2]);
  }
  function verificationChip(v) {
    if (!v) return "—";
    return v === "VERIFIED" ? chip("Verified", "var(--good)", "check") : chip(words(v), "var(--critical)", "cross");
  }
  const envBadge = (env) => (env ? el("span", { class: env === "production" ? "badge prod" : "badge" }, ENVS[env] || words(env)) : "—");
  const empty = (text) => el("p", { class: "empty" }, text);

  // --- state, storage, api -------------------------------------------------------------------
  function stored(key) { try { return localStorage.getItem(key); } catch { return null; } }
  function store(key, value) { try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch { /* per-viewer convenience only */ } }
  const state = { env: stored("numi-env") || "", page: null, timer: null, drawn: {}, colors: {}, lastFocus: null, seq: 0, finished: 0 };

  async function api(path, params = {}) {
    const query = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== null && v !== undefined && v !== "" && v !== false) query.set(k, String(v));
    const url = `/api/${path}${query.toString() ? `?${query}` : ""}`;
    const response = await fetch(url, { cache: "no-store" });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
    return body;
  }
  function showError(error) {
    const banner = $("banner");
    banner.textContent = `Couldn't load fresh data (${error.message}). Showing what was loaded before.`;
    banner.hidden = false;
  }
  const clearError = () => { $("banner").hidden = true; };
  // A section is redrawn only when its data changed, so a refresh doesn't take
  // keyboard focus or a half-made click away from something unchanged.
  function section(key, data, draw) {
    const signature = JSON.stringify(data);
    if (state.drawn[key] === signature) return;
    state.drawn[key] = signature;
    draw();
  }

  // --- charts ------------------------------------------------------------------------------------
  function niceStep(raw) {
    const power = 10 ** Math.floor(Math.log10(Math.max(raw, 1e-9)));
    const n = raw / power;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * power;
  }
  function yTicks(max, count = 4) {
    const step = niceStep(max / count || 1);
    const top = Math.max(step, Math.ceil(max / step) * step);
    const ticks = [];
    for (let v = 0; v <= top + step / 2; v += step) ticks.push(v);
    return { ticks, top };
  }
  function timeLabel(t, hours) {
    const d = new Date(t);
    return hours <= 24 ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : d.toLocaleDateString([], { month: "short", day: "numeric" });
  }
  // A server keeps one color slot for the session. Servers given none up front
  // (e.g. excluded from monitoring but still in the range) take the next free
  // slot, so two series never share a color.
  function colorFor(serverId) {
    if (!state.colors[serverId]) {
      const used = new Set(Object.values(state.colors));
      const free = [1, 2, 3, 4, 5, 6, 7, 8].map((i) => `var(--s${i})`).find((c) => !used.has(c));
      state.colors[serverId] = free || "var(--s8)";
    }
    return state.colors[serverId];
  }
  // With `onFocus`, hovering or focusing an entry calls onFocus(name), and
  // leaving it calls onFocus(null): the chart brings that series forward.
  function legend(entries, box = false, { onFocus = null } = {}) {
    return el("div", { class: "legend" }, entries.map(([name, color]) => {
      const key = el("span", { class: box ? "key box" : "key" });
      key.style.background = color;
      if (!onFocus) return el("span", {}, key, name);
      return el("span", {
        class: "legend-item", tabindex: 0, "data-key": name,
        onpointerenter: () => onFocus(name), onpointerleave: () => onFocus(null),
        onfocus: () => onFocus(name), onblur: () => onFocus(null),
      }, key, name);
    }));
  }
  // rows: [value, name, color, dimmed]; a row with no color has no key.
  function tooltipAt(rows, title, x, y) {
    const tip = $("tooltip");
    replace(tip, el("div", { class: "when" }, title), rows.map(([value, name, color, dimmed]) => {
      let key = null;
      if (color) {
        key = el("span", { class: "key" });
        key.style.background = color;
      }
      return el("div", { class: dimmed ? "row dim" : "row" }, el("span", {}, key, name), el("strong", {}, value));
    }));
    tip.hidden = false;
    const w = tip.offsetWidth;
    tip.style.left = `${Math.min(window.innerWidth - w - 8, Math.max(8, x + 12))}px`;
    tip.style.top = `${Math.max(8, y - tip.offsetHeight - 8)}px`;
  }
  const hideTooltip = () => { $("tooltip").hidden = true; };

  // Lines over time, one per server: 2px lines, straight segments between real
  // samples (no smoothing), one y axis from zero, a crosshair that lists every
  // server at that time, keyboard-readable. A legend for more than one line.
  // Hovering a line (or its legend entry; Up/Down on the keyboard) brings that
  // server forward and greys the others; the tooltip still lists every server.
  function lineChart(host, data, { unit = "", fixedMax = null, label, height = 200 }) {
    const ids = Object.keys(data.series).filter((id) => data.series[id].length).sort();
    if (!ids.length) { replace(host, empty("No samples in this range.")); return; }
    const parts = [];
    let focused = null;
    const legendEl = ids.length > 1 ? legend(ids.map((id) => [id, colorFor(id)]), false, { onFocus: (id) => emphasize(id) }) : null;
    if (legendEl) parts.push(legendEl);
    const W = Math.max(280, host.clientWidth || 600);
    const H = height;
    const m = { l: 48, r: 14, t: 8, b: 24 };
    const start = Date.parse(data.start);
    const end = Date.parse(data.end);
    const max = fixedMax ?? Math.max(1, ...ids.flatMap((id) => data.series[id].map((p) => p[1])));
    const { ticks, top } = fixedMax ? { ticks: [0, 25, 50, 75, 100], top: 100 } : yTicks(max);
    const x = (t) => m.l + ((Date.parse(t) - start) / (end - start)) * (W - m.l - m.r);
    const y = (v) => m.t + (1 - v / top) * (H - m.t - m.b);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img", "aria-label": `${label}, ${ids.length} server(s)` });
    for (const v of ticks) {
      svg.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: v === 0 ? "var(--axis)" : "var(--grid)", "stroke-width": 1 }));
      const t = svgEl("text", { x: m.l - 6, y: y(v) + 3.5, "text-anchor": "end" });
      t.textContent = `${compact(v)}${unit}`;
      svg.append(t);
    }
    for (let i = 0; i <= 4; i++) {
      const at = start + ((end - start) * i) / 4;
      const t = svgEl("text", { x: m.l + ((W - m.l - m.r) * i) / 4, y: H - 6, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle" });
      t.textContent = timeLabel(at, data.hours);
      svg.append(t);
    }
    const marks = {};
    for (const id of ids) {
      const pts = data.series[id];
      const d = pts.map(([t, v], i) => `${i ? "L" : "M"}${x(t).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
      const path = svgEl("path", { d, fill: "none", stroke: colorFor(id), "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" });
      const [lt, lv] = pts[pts.length - 1];
      const dot = svgEl("circle", { cx: x(lt), cy: y(lv), r: 4, fill: colorFor(id), stroke: "var(--surface)", "stroke-width": 2 });
      marks[id] = { path, dot };
      svg.append(path, dot);
    }
    const hair = svgEl("line", { y1: m.t, y2: H - m.b, stroke: "var(--axis)", "stroke-width": 1, visibility: "hidden" });
    svg.append(hair);
    const times = [...new Set(ids.flatMap((id) => data.series[id].map((p) => p[0])))].sort();
    const valuesAt = (t) => ids.map((id) => [id, (data.series[id].find((p) => p[0] === t) || [])[1]]).filter(([, v]) => v !== undefined);
    let shownAt = null;
    function show(t) {
      shownAt = t;
      hair.setAttribute("x1", x(t)); hair.setAttribute("x2", x(t)); hair.setAttribute("visibility", "visible");
      const rect = svg.getBoundingClientRect();
      const rows = valuesAt(t)
        .sort((a, b) => (a[0] === focused ? -1 : b[0] === focused ? 1 : b[1] - a[1]))
        .map(([id, v]) => [`${compact(v)}${unit}`, id, colorFor(id), Boolean(focused) && id !== focused]);
      const when = data.hours > 24 ? `${new Date(t).toLocaleDateString()} ${clock(t)}` : clock(t);
      tooltipAt(rows, `${label} · ${when}`, rect.left + (x(t) / W) * rect.width, rect.top + 20);
    }
    // One server in its color, the others grey; null puts every color back.
    function emphasize(id) {
      if (id === focused) return;
      focused = id;
      for (const [sid, mk] of Object.entries(marks)) {
        const on = !id || sid === id;
        mk.path.setAttribute("stroke", on ? colorFor(sid) : "var(--muted)");
        mk.path.setAttribute("stroke-opacity", on ? 1 : 0.3);
        mk.dot.setAttribute("fill", on ? colorFor(sid) : "var(--muted)");
        mk.dot.setAttribute("fill-opacity", on ? 1 : 0.3);
      }
      if (id && marks[id]) {
        svg.insertBefore(marks[id].path, hair);  // brought forward, over the grey lines
        svg.insertBefore(marks[id].dot, hair);
      }
      if (legendEl) legendEl.querySelectorAll("[data-key]").forEach((n) => n.classList.toggle("dim", Boolean(id) && n.dataset.key !== id));
      if (shownAt !== null && !$("tooltip").hidden) show(shownAt);
    }
    let index = times.length - 1;
    const hide = () => { hair.setAttribute("visibility", "hidden"); hideTooltip(); shownAt = null; };
    const overlay = svgEl("rect", { x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent" });
    overlay.addEventListener("pointermove", (event) => {
      const rect = svg.getBoundingClientRect();
      const px = ((event.clientX - rect.left) / rect.width) * W;
      const py = ((event.clientY - rect.top) / rect.height) * H;
      let best = 0;
      times.forEach((t, i) => { if (Math.abs(x(t) - px) < Math.abs(x(times[best]) - px)) best = i; });
      index = best;
      // The line nearest the pointer, if it's close enough to mean that one.
      const near = valuesAt(times[best]).map(([id, v]) => [id, Math.abs(y(v) - py)]).sort((a, b) => a[1] - b[1])[0];
      emphasize(near && near[1] <= 14 ? near[0] : null);
      show(times[best]);
    });
    overlay.addEventListener("pointerleave", () => { hide(); emphasize(null); });
    svg.append(overlay);
    const box = el("div", { class: "chart", tabindex: 0, "aria-label": `${label}: arrow keys read values; up and down pick a server` });
    box.addEventListener("focus", () => show(times[index]));
    box.addEventListener("blur", () => { hide(); emphasize(null); });
    box.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft") { index = Math.max(0, index - 1); show(times[index]); event.preventDefault(); }
      if (event.key === "ArrowRight") { index = Math.min(times.length - 1, index + 1); show(times[index]); event.preventDefault(); }
      if ((event.key === "ArrowUp" || event.key === "ArrowDown") && ids.length > 1) {
        const at = focused === null ? (event.key === "ArrowDown" ? -1 : 0) : ids.indexOf(focused);
        emphasize(ids[(at + (event.key === "ArrowDown" ? 1 : -1) + ids.length) % ids.length]);
        show(times[index]);
        event.preventDefault();
      }
      if (event.key === "Escape") { hide(); emphasize(null); }
    });
    box.append(svg);
    parts.push(box);
    replace(host, parts);
  }

  // Stacked bars over time buckets. `stack` is [key, name, color] from the
  // bottom up; `keyOrder` is the legend's and tooltip's order.
  function stackedBars(host, data, { stack, keyOrder, label, tick, title }) {
    const W = Math.max(280, host.clientWidth || 600);
    const H = 200;
    const m = { l: 36, r: 10, t: 8, b: 24 };
    const order = stack.map(([key]) => key);
    const named = Object.fromEntries(stack.map(([key, name, color]) => [key, { name, color }]));
    const totals = data.buckets.map((b) => order.reduce((s, p) => s + b[p], 0));
    const { ticks, top } = yTicks(Math.max(1, ...totals), 3);
    const slot = (W - m.l - m.r) / data.buckets.length;
    const bw = Math.min(24, slot * 0.7);
    const y = (v) => m.t + (1 - v / top) * (H - m.t - m.b);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img", "aria-label": label });
    for (const v of ticks) {
      svg.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: v === 0 ? "var(--axis)" : "var(--grid)", "stroke-width": 1 }));
      const t = svgEl("text", { x: m.l - 6, y: y(v) + 3.5, "text-anchor": "end" });
      t.textContent = compact(v);
      svg.append(t);
    }
    const columns = [];
    data.buckets.forEach((b, i) => {
      const cx = m.l + slot * (i + 0.5);
      let base = 0;
      const column = svgEl("g", {});
      columns.push(column);
      svg.append(column);
      const visible = order.filter((p) => b[p] > 0);
      visible.forEach((p, k) => {
        const y0 = y(base);
        const y1 = y(base + b[p]);
        const h = Math.max(1, y0 - y1 - (k > 0 ? 2 : 0));
        const r = k === visible.length - 1 ? Math.min(4, h / 2, bw / 2) : 0;
        const x0 = cx - bw / 2;
        const d = `M${x0} ${y1 + h} L${x0} ${y1 + r} Q${x0} ${y1} ${x0 + r} ${y1} L${x0 + bw - r} ${y1} Q${x0 + bw} ${y1} ${x0 + bw} ${y1 + r} L${x0 + bw} ${y1 + h} Z`;
        column.append(svgEl("path", { d, fill: named[p].color }));
        base += b[p];
      });
      if (i % Math.ceil(data.buckets.length / 6) === 0) {
        const t = svgEl("text", { x: cx, y: H - 6, "text-anchor": "middle" });
        t.textContent = tick(b);
        svg.append(t);
      }
      const hit = svgEl("rect", { x: cx - slot / 2, y: m.t, width: slot, height: H - m.t - m.b, fill: "transparent" });
      hit.addEventListener("pointermove", (event) => {
        columns.forEach((c) => c.setAttribute("opacity", c === column ? 1 : 0.35));
        const rows = keyOrder.map((p) => [String(b[p]), named[p].name, named[p].color]);
        tooltipAt(rows, title(b), event.clientX, event.clientY);
      });
      hit.addEventListener("pointerleave", () => { columns.forEach((c) => c.setAttribute("opacity", 1)); hideTooltip(); });
      svg.append(hit);
    });
    replace(host, legend(keyOrder.map((p) => [named[p].name, named[p].color]), true), el("div", { class: "chart" }, svg));
  }

  // Bars on a time axis, one row per label: each item runs from its start to
  // its end (an item still open runs to "now" and ends with a dot). Hovering
  // or focusing one fades the rest; a click or Enter opens it.
  function swimlanes(host, { start, end, rows, items, label, legendEntries = null, tooltip, onOpen = null, emptyText }) {
    if (!items.length) { replace(host, empty(emptyText)); return; }
    const W = Math.max(320, host.clientWidth || 640);
    const longest = Math.max(4, ...rows.map(([, text]) => String(text).length));
    const m = { l: Math.min(Math.max(200, Math.min(240, W * 0.35)), 16 + longest * 6.6), r: 14, t: 4, b: 24 };
    // Labels never spill out of their column (found live: a long job name ran
    // off the chart): cut to fit, the whole name on hover.
    const fits = Math.max(4, Math.floor((m.l - 16) / 6.6));
    const shortLabel = (text) => (String(text).length > fits ? `${String(text).slice(0, fits - 1)}…` : String(text));
    const t0 = Date.parse(start);
    const t1 = Date.parse(end);
    const x = (t) => m.l + ((Math.min(Math.max(t, t0), t1) - t0) / (t1 - t0)) * (W - m.l - m.r);
    const BAR = 10, GAP = 4, PAD = 7, MIN_W = 4, MAX_LANES = 4;
    // Items that overlap in time on one row get lanes of their own.
    const lanesByRow = new Map();
    const placed = [];
    for (const it of [...items].sort((a, b) => Date.parse(a.start) - Date.parse(b.start))) {
      const x0 = x(Date.parse(it.start));
      const x1 = Math.max(x0 + MIN_W, x(it.end ? Date.parse(it.end) : t1));
      const lanes = lanesByRow.get(it.row) || [];
      lanesByRow.set(it.row, lanes);
      let lane = lanes.findIndex((right) => right + 3 <= x0);
      if (lane === -1) {
        lane = Math.min(lanes.length, MAX_LANES - 1);
        if (lane === lanes.length) lanes.push(0);
      }
      lanes[lane] = Math.max(lanes[lane], x1);
      placed.push({ it, x0, x1, lane });
    }
    let cursor = m.t;
    const rowAt = new Map();
    for (const [key] of rows) {
      const n = Math.max(1, (lanesByRow.get(key) || []).length);
      const h = PAD * 2 + n * BAR + (n - 1) * GAP;
      rowAt.set(key, { y: cursor, h });
      cursor += h;
    }
    const H = cursor + m.b;
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img", "aria-label": label });
    const hours = (t1 - t0) / 3600000;
    for (let i = 0; i <= 4; i++) {
      const at = t0 + ((t1 - t0) * i) / 4;
      svg.append(svgEl("line", { x1: x(at), x2: x(at), y1: m.t, y2: cursor, stroke: "var(--grid)", "stroke-width": 1 }));
      const t = svgEl("text", { x: x(at), y: H - 6, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle" });
      t.textContent = timeLabel(at, hours);
      svg.append(t);
    }
    for (const [key, text] of rows) {
      const { y, h } = rowAt.get(key);
      svg.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: y + h, y2: y + h, stroke: "var(--grid)", "stroke-width": 1 }));
      const t = svgEl("text", { x: m.l - 8, y: y + h / 2 + 3.5, "text-anchor": "end" });
      t.textContent = shortLabel(text);
      if (shortLabel(text) !== String(text)) { const full = svgEl("title", {}); full.textContent = text; t.append(full); }
      svg.append(t);
    }
    const marks = [];
    const focusOn = (g) => marks.forEach((other) => other.setAttribute("opacity", !g || other === g ? 1 : 0.25));
    for (const { it, x0, x1, lane } of placed) {
      const row = rowAt.get(it.row);
      if (!row) continue;
      const by = row.y + PAD + lane * (BAR + GAP);
      const g = svgEl("g", { tabindex: 0, role: onOpen ? "button" : "img", "aria-label": it.aria, class: "lane-item" });
      g.append(svgEl("rect", { x: x0, y: by, width: x1 - x0, height: BAR, rx: 3, fill: it.color }));
      if (!it.end) g.append(svgEl("circle", { cx: x1, cy: by + BAR / 2, r: 4, fill: it.color, stroke: "var(--surface)", "stroke-width": 2 }));
      g.append(svgEl("rect", { x: x0 - 3, y: by - 4, width: x1 - x0 + 6, height: BAR + 8, fill: "transparent" }));
      const reveal = (cx, cy) => { focusOn(g); const [title, tipRows] = tooltip(it.data); tooltipAt(tipRows, title, cx, cy); };
      g.addEventListener("pointermove", (event) => reveal(event.clientX, event.clientY));
      g.addEventListener("pointerleave", () => { focusOn(null); hideTooltip(); });
      g.addEventListener("focus", () => { const r = g.getBoundingClientRect(); reveal(r.left + r.width / 2, r.top); });
      g.addEventListener("blur", () => { focusOn(null); hideTooltip(); });
      if (onOpen) {
        g.addEventListener("click", () => { hideTooltip(); onOpen(it.data); });
        g.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onOpen(it.data); } });
      }
      marks.push(g);
      svg.append(g);
    }
    replace(host, legendEntries ? legend(legendEntries, true) : null, el("div", { class: "chart lanes" }, svg));
  }
  const minutesBetween = (a, b) => Math.max(0, Math.round(((b ? Date.parse(b) : Date.now()) - Date.parse(a)) / 60000));
  // Each incident from detection to recovery, one row per server.
  function incidentTimeline(host, data) {
    const what = (i) => (i.title || kind(i.kind));
    swimlanes(host, {
      start: data.start, end: data.end, label: "Incidents over time, one row per server",
      rows: data.servers.map((sid) => [sid, sid]),
      items: data.items.map((i) => ({
        row: i.server_id || "?", start: i.start, end: i.end, color: PRIORITY[i.priority] || PRIORITY.P4,
        aria: `${i.priority} ${what(i)} on ${i.server_id}, ${i.open ? "still open" : "closed"}`, data: i,
      })),
      legendEntries: [["P1", PRIORITY.P1], ["P2", PRIORITY.P2], ["P3", PRIORITY.P3], ["P4", PRIORITY.P4]],
      emptyText: "No incidents in this range.",
      tooltip: (i) => [`${what(i)} · ${i.server_id}`, [
        [i.priority, "Priority", PRIORITY[i.priority] || PRIORITY.P4],
        [stateName(i.state), "State", null],
        [duration(minutesBetween(i.start, i.end)), i.open ? "Open so far" : "Lasted", null],
        [stamp(i.start), "Detected", null],
        [i.open ? "Still open" : stamp(i.end), "Closed", null],
      ]],
      onOpen: (i) => openIncident(i.incident_id),
    });
  }

  // --- shared pieces -----------------------------------------------------------------------------
  function tile(label, value, sub, { alert = false, href = null } = {}) {
    return el(href ? "a" : "div", { class: alert ? "tile alert" : "tile", href },
      el("div", { class: "tile-label" }, label), el("div", { class: "tile-value" }, typeof value === "string" ? value : compact(value)), el("div", { class: "tile-sub" }, sub));
  }
  function seg(options, current, onPick, label) {
    return el("div", { class: "seg", role: "group", "aria-label": label },
      options.map(([value, text]) => el("button", { type: "button", "aria-pressed": String(value) === String(current) ? "true" : "false", onclick: () => onPick(value) }, text)));
  }
  function select(options, current, onPick, label) {
    const node = el("select", { class: "filter", "aria-label": label, onchange: (e) => onPick(e.target.value) },
      options.map(([value, text]) => el("option", { value }, text)));
    node.value = current ?? "";
    return node;
  }
  function pager(total, page, pageSize, goTo) {
    const pages = Math.max(1, Math.ceil(total / pageSize));
    return el("div", { class: "pager" },
      el("span", { class: "muted" }, `${compact(total)} result${total === 1 ? "" : "s"} · page ${page} of ${pages}`),
      el("button", { class: "ghost", type: "button", disabled: page <= 1, onclick: () => goTo(page - 1) }, "Previous"),
      el("button", { class: "ghost", type: "button", disabled: page >= pages, onclick: () => goTo(page + 1) }, "Next"));
  }
  const td = (cls, ...children) => el("td", { class: cls || null }, children);
  const cell = (c) => (c instanceof Node && c.tagName === "TD" ? c : el("td", {}, c));
  function table(columns, rows, { onRow = null, label = null } = {}) {
    return el("div", { class: "table-wrap" }, el("table", { "aria-label": label },
      el("thead", {}, el("tr", {}, columns.map((c) => el("th", { scope: "col" }, c)))),
      el("tbody", {}, rows.map((r) => (onRow
        ? el("tr", { class: "clickable", tabindex: 0, onclick: () => onRow(r.data), onkeydown: onEnter(() => onRow(r.data)) }, r.cells.map(cell))
        : el("tr", {}, r.cells.map(cell)))))));
  }
  function rich(text) {
    const node = el("p", { class: "prose" });
    for (const part of String(text).split(/(\*\*[^*]+\*\*|`[^`]+`)/)) {
      if (!part) continue;
      if (part.startsWith("**") && part.endsWith("**")) node.append(el("strong", {}, part.slice(2, -2)));
      else if (part.startsWith("`") && part.endsWith("`")) node.append(el("code", {}, part.slice(1, -1)));
      else node.append(document.createTextNode(part));
    }
    return node;
  }
  function block(title, ...content) {
    const parts = content.flat(Infinity).filter(Boolean);
    return parts.length ? el("section", {}, el("div", { class: "block-title" }, title), parts) : null;
  }
  const where = (r) => [r.server_id, r.database, r.session_id ? `session ${r.session_id}` : null].filter(Boolean).join(" · ") || "—";

  // --- drawers ------------------------------------------------------------------------------------
  function openDrawer(title) {
    state.lastFocus = document.activeElement;
    $("drawer-title").textContent = title;
    replace($("drawer-body"), el("p", { class: "muted" }, "Loading…"));
    $("drawer").hidden = false;
    $("scrim").hidden = false;
    $("drawer-close").focus();
  }
  function closeDrawer() {
    $("drawer").hidden = true;
    $("scrim").hidden = true;
    hideTooltip();
    if (state.lastFocus && document.body.contains(state.lastFocus)) state.lastFocus.focus();
  }
  async function openIncident(id) {
    openDrawer("Incident");
    try {
      const i = await api(`incidents/${encodeURIComponent(id)}`);
      $("drawer-title").textContent = i.maintenance ? "Maintenance" : i.title || kind(i.kind);
      const inv = i.investigation;
      replace($("drawer-body"),
        el("div", { class: "filters" }, priorityChip(i.priority), stateChip(i.state), el("span", { class: "badge" }, kind(i.kind))),
        el("dl", { class: "facts" },
          el("dt", {}, "Server"), el("dd", {}, i.server_id || "—"),
          el("dt", {}, "Detected"), el("dd", {}, `${local(i.detected_at)} (${ago(i.detected_at)})`),
          el("dt", {}, "Last seen"), el("dd", {}, i.last_seen_at ? `${local(i.last_seen_at)} (${ago(i.last_seen_at)})` : "—"),
          i.resolved_at ? [el("dt", {}, "Closed"), el("dd", {}, local(i.resolved_at))] : null,
          el("dt", {}, "Seen"), el("dd", {}, `${compact(i.occurrences)} time(s)`),
          el("dt", {}, "Id"), el("dd", { class: "muted" }, i.incident_id)),
        block("Summary", i.summary ? el("p", { class: "prose" }, i.summary) : null),
        block("Diagnosis", i.diagnosis ? rich(i.diagnosis) : null),
        block("Proposed action", i.candidate_action ? el("p", {}, el("strong", {}, tool(i.candidate_action.tool_id)), i.candidate_action.description ? ` — ${i.candidate_action.description}` : null) : null),
        inv ? block("Investigation", el("p", { class: "muted small" }, `${INVESTIGATION[inv.status] || words(inv.status)}${inv.playbook_id ? ` · playbook ${inv.playbook_id}` : ""}`),
          el("p", {}, el("a", { href: "#", onclick: (e) => { e.preventDefault(); openInvestigation(inv.investigation_id); } }, "Every check it ran, and any rejected drafts →")),
          inv.findings.length ? el("ul", {}, inv.findings.map((f) => el("li", {}, f))) : null,
          inv.recommendations.length ? rich(`**Recommended:** ${inv.recommendations.join(" ")}`) : null) : null,
        block("Timeline", el("ol", { class: "timeline" }, i.events.map((e) => el("li", {},
          el("div", {}, el("strong", {}, EVENTS[e.event_type] || words(e.event_type)), el("span", { class: "when" }, `  ${local(e.at)}`)),
          e.detail ? el("div", { class: "detail" }, e.detail) : null)))),
        i.evidence && Object.keys(i.evidence).length ? el("details", {}, el("summary", {}, "Evidence (raw)"), el("pre", { class: "json" }, JSON.stringify(i.evidence, null, 2))) : null,
        i.server_id ? el("p", {}, el("a", { href: `#/audit?q=${encodeURIComponent(i.server_id)}&range=7d`, onclick: closeDrawer }, "Actions on this server in the audit trail →")) : null);
    } catch (error) {
      replace($("drawer-body"), el("p", {}, `Couldn't load this incident (${error.message}).`));
    }
  }
  // An investigation's working: chat shows only the result; this is how it
  // got there.
  const INV_SOURCES = { chat: "Chat", monitor: "Monitor", alert: "Alert", "daily digest": "Daily report" };
  const TOOL_STATUS = {
    EXECUTED: ["OK", "var(--good)", "check"], FAILED: ["Failed", "var(--critical)", "cross"],
    DENIED: ["Refused", "var(--serious)", "cross"], NO_RESPONSE: ["No response", "var(--critical)", "cross"],
    NOT_AVAILABLE: ["Not available here", "var(--muted)", "ring"], APPROVAL_REQUIRED: ["Needed approval", "var(--warning)", "triangle"],
  };
  const toolChip = (status) => { const [label, color, shape] = TOOL_STATUS[status] || [words(status || "unknown"), "var(--muted)", "dot"]; return chip(label, color, shape); };
  const DRAFT_CHECKS = {
    grounding: "Named something no evidence showed", review: "A second review disagreed",
    verification: "An action wasn't re-checked yet", completeness: "Stopped mid-sentence", check: "Rejected",
  };
  const invStatus = (status) => INVESTIGATION[status] || words(status || "unknown");
  const cellText = (value) => {
    if (value === null || value === undefined) return "";
    const text = typeof value === "object" ? JSON.stringify(value) : String(value);
    return text.length > 160 ? `${text.slice(0, 159)}…` : text;
  };
  function resultSample(result) {
    const columns = (result.columns || []).slice(0, 8);
    return el("details", { class: "result" },
      el("summary", {}, `Result: ${nf.format(result.row_count ?? result.rows.length)} row(s)${result.truncated ? `, first ${result.rows.length} shown` : ""}`),
      el("div", { class: "table-wrap" }, el("table", { class: "mini", "aria-label": "Result sample" },
        el("thead", {}, el("tr", {}, columns.map((c) => el("th", { scope: "col" }, c)))),
        el("tbody", {}, result.rows.map((row) => el("tr", {}, columns.map((c) => el("td", {}, cellText(row[c])))))))));
  }
  let playbookNames = null;
  async function playbookName(id) {
    if (!id) return "None (a free investigation)";
    try {
      playbookNames ??= Object.fromEntries((await api("playbooks")).playbooks.map((p) => [p.playbook_id, p.name]));
    } catch { playbookNames = {}; }
    return playbookNames[id] || words(id);
  }
  async function openInvestigation(id) {
    openDrawer("Investigation");
    try {
      const v = await api(`investigations/${encodeURIComponent(id)}`);
      const playbook = await playbookName(v.playbook_id);
      $("drawer-title").textContent = v.server_id ? `Investigation · ${v.server_id}` : "Investigation";
      const c = v.conclusion;
      const ended = v.ended_without_conclusion;
      const conclusion = c
        ? block("Conclusion",
          c.summary ? el("p", { class: "prose" }, c.summary) : null,
          el("dl", { class: "facts" },
            c.root_cause ? [el("dt", {}, "Root cause"), el("dd", {}, c.root_cause, c.confidence ? el("span", { class: "muted" }, ` (${words(c.confidence)})`) : null)] : null,
            c.recommendation ? [el("dt", {}, "Recommended"), el("dd", {}, c.recommendation)] : null,
            c.verification ? [el("dt", {}, "Verification"), el("dd", {}, c.verification)] : null))
        : block("Conclusion",
          el("p", { class: "muted" }, ["INVESTIGATING", "AWAITING_CLARIFICATION"].includes(v.status) ? "Still running." : "No confirmed conclusion was reached."),
          ended && (ended.notes || []).length ? el("ul", {}, ended.notes.map((n) => el("li", {}, n))) : null);
      const checks = v.tools.length
        ? table(["#", "Check", "Where", "Status", "Rows", "Took", "Note"], v.tools.map((t, i) => ({ cells: [
          td("num", String(i + 1)), td("nowrap", el("strong", {}, tool(t.tool_id)), t.recheck ? el("span", { class: "muted" }, " (re-check)") : null),
          td("", [t.server_id, t.database].filter(Boolean).join(" · ") || "–"), el("td", {}, toolChip(t.status)),
          td("num", t.row_count ?? (t.result ? String(t.result.row_count) : "–")), td("num", t.duration_ms === null || t.duration_ms === undefined ? "–" : took(t.duration_ms)),
          td("", t.status === "EXECUTED" ? (t.reason || "") : (t.message || t.failure_code || ""), t.result && t.result.rows.length ? resultSample(t.result) : null)] })), { label: "Checks run" })
        : empty("No checks recorded.");
      const drafts = v.drafts.length
        ? block(`Draft conclusions rejected (${v.drafts.length})`,
          el("p", { class: "muted small" }, "Numi checks its own conclusion before answering. These drafts didn't pass and were never shown in chat."),
          el("ol", { class: "timeline" }, v.drafts.map((d) => el("li", {},
            el("div", {}, el("strong", {}, DRAFT_CHECKS[d.check] || words(d.check)), d.at ? el("span", { class: "when" }, `  ${stamp(d.at)}`) : null),
            el("div", { class: "detail" }, d.reason || ""),
            d.summary ? el("div", { class: "detail muted" }, `Draft: ${d.summary}`) : null,
            d.root_cause ? el("div", { class: "detail muted" }, `Draft root cause: ${d.root_cause}`) : null))))
        : null;
      replace($("drawer-body"),
        el("div", { class: "filters" }, el("span", { class: "badge" }, INV_SOURCES[v.source] || v.source), envBadge(v.environment), el("span", { class: "badge" }, invStatus(v.status))),
        el("dl", { class: "facts" },
          el("dt", {}, "Asked by"), el("dd", {}, v.user || "–"),
          el("dt", {}, "Server"), el("dd", {}, [v.server_id, v.database].filter(Boolean).join(" · ") || "–"),
          el("dt", {}, "Playbook"), el("dd", {}, playbook),
          el("dt", {}, "Started"), el("dd", {}, `${stamp(v.created_at)} (${ago(v.created_at)})`),
          el("dt", {}, "Last update"), el("dd", {}, stamp(v.updated_at)),
          v.incident_id ? [el("dt", {}, "Incident"), el("dd", {}, el("a", { href: "#", onclick: (e) => { e.preventDefault(); openIncident(v.incident_id); } }, v.incident_id))] : null,
          el("dt", {}, "Id"), el("dd", { class: "muted" }, v.investigation_id)),
        block("Question", el("p", { class: "prose" }, v.problem || "–"),
          v.understood_as ? el("p", { class: "muted small" }, `Numi read it as: ${v.understood_as}`) : null),
        conclusion,
        block(`Checks run (${v.tools.length}${v.failed_checks ? `, ${v.failed_checks} failed` : ""})`, checks),
        drafts,
        v.evidence.length ? block("Evidence", el("ul", {}, v.evidence.map((e) => el("li", {}, e)))) : null);
    } catch (error) {
      replace($("drawer-body"), el("p", {}, `Couldn't load this investigation (${error.message}).`));
    }
  }
  async function openAuditEvent(id) {
    openDrawer("Audit event");
    try {
      const d = await api(`audit/${encodeURIComponent(id)}`);
      const e = d.event;
      $("drawer-title").textContent = e.action;
      replace($("drawer-body"),
        el("div", { class: "filters" }, envBadge(e.environment), riskChip(e.risk_level), policyChip(e.policy), executionChip(e.execution), verificationChip(e.verification)),
        el("dl", { class: "facts" },
          el("dt", {}, "When"), el("dd", {}, `${stamp(e.at)} (${ago(e.at)})`),
          el("dt", {}, "Who"), el("dd", {}, e.user, e.subject_id && e.subject_id !== e.user ? el("span", { class: "muted" }, ` (${e.subject_id})`) : null),
          el("dt", {}, "Channel"), el("dd", {}, e.channel || "—"),
          el("dt", {}, "Target"), el("dd", {}, where(e)),
          e.error_code ? [el("dt", {}, "Error"), el("dd", {}, e.error_code)] : null,
          e.duration_ms !== null && e.duration_ms !== undefined ? [el("dt", {}, "Took"), el("dd", {}, `${compact(e.duration_ms)} ms`)] : null,
          el("dt", {}, "Request"), el("dd", { class: "muted" }, e.request_id || "—"),
          e.incident_id ? [el("dt", {}, "Incident"), el("dd", {}, el("a", { href: "#", onclick: (ev) => { ev.preventDefault(); openIncident(e.incident_id); } }, e.incident_id))] : null,
          el("dt", {}, "Event id"), el("dd", { class: "muted" }, e.audit_event_id)),
        block("The whole action", el("ol", { class: "timeline" }, d.chain.map((c) => el("li", { class: c.audit_event_id === e.audit_event_id ? "current" : null },
          el("div", {}, el("strong", {}, c.action), el("span", { class: "when" }, `  ${stamp(c.at)}`)),
          el("div", { class: "detail" }, [`by ${c.user}`, c.channel ? `via ${c.channel}` : null, c.execution ? words(c.execution) : null, c.verification ? words(c.verification) : null, c.error_code].filter(Boolean).join(" · ")))))),
        d.approval ? block("Approval", el("dl", { class: "facts" },
          el("dt", {}, "Status"), el("dd", {}, words(d.approval.status)),
          el("dt", {}, "Requested by"), el("dd", {}, d.approval.requested_by),
          el("dt", {}, "Approved by"), el("dd", {}, d.approval.approvers.join(", ") || "—"),
          el("dt", {}, "Two approvers"), el("dd", {}, d.approval.dual_approval ? "Required" : "Not required"),
          el("dt", {}, "Decided"), el("dd", {}, d.approval.decided_at ? stamp(d.approval.decided_at) : "—"))) : null,
        e.risk && Object.keys(e.risk).length ? block("Risk assessment", el("dl", { class: "facts" },
          Object.entries(e.risk).map(([k, v]) => [el("dt", {}, words(k)), el("dd", {}, Array.isArray(v) ? v.map(words).join(", ") : String(v))]))) : null,
        block("Tamper evidence", el("p", { class: "small" }, e.sealed
          ? `Sealed as row ${nf.format(e.seq)} of the chain: hash ${String(e.row_hash).slice(0, 16)}…, linked to the row before by ${String(e.prev_hash).slice(0, 16)}…`
          : "Not sealed yet: rows are sealed into the chain within seconds of being written.")));
    } catch (error) {
      replace($("drawer-body"), el("p", {}, `Couldn't load this event (${error.message}).`));
    }
  }
  async function openServer(server) {
    openDrawer(server.server_id);
    const charts = [["connections", "Connections", "", null], ["health_check_ms", "Health check response time", " ms", null]];
    if (server.platform === "sqlserver") charts.splice(1, 0, ["host_cpu_percent", "Host CPU", "%", 100]);
    const hosts = charts.map(() => el("div", { class: "chart" }));
    replace($("drawer-body"),
      el("div", { class: "filters" }, envBadge(server.environment), el("span", { class: "badge" }, PLATFORMS[server.platform] || server.platform), statusMark(server.status)),
      el("dl", { class: "facts" },
        el("dt", {}, "Last probe"), el("dd", {}, server.last_probe_at ? `${local(server.last_probe_at)} (${ago(server.last_probe_at)})` : "—"),
        el("dt", {}, "Open incidents"), el("dd", {}, String(server.open_incidents))),
      charts.map(([, title], i) => block(`${title} · last 24h`, hosts[i])),
      el("p", {}, el("a", { href: `#/incidents?server_id=${encodeURIComponent(server.server_id)}&status=all`, onclick: closeDrawer }, "Incidents on this server →")));
    await Promise.all(charts.map(async ([metric, title, unit, fixedMax], i) => {
      try {
        const data = await api("metrics", { metric, hours: 24, server_id: server.server_id });
        lineChart(hosts[i], data, { unit, fixedMax, label: title, height: 160 });
      } catch (error) {
        replace(hosts[i], empty(`Couldn't load (${error.message}).`));
      }
    }));
  }

  // --- pages -----------------------------------------------------------------------------------------
  const RANGE_HOURS = { "6h": 6, "24h": 24, "7d": 168, "14d": 336 };
  const PAGES = {};

  // Overview: health, problems, what needs a human, trends, activity.
  PAGES.overview = {
    title: "Overview", refresh: 15000,
    async render(root, params, first) {
      const range = RANGE_HOURS[params.range] ? params.range : "24h";
      const hours = RANGE_HOURS[range];
      const [d, connections, cpu, response, timeline] = await Promise.all([
        api("overview", { environment: state.env }),
        api("metrics", { metric: "connections", hours, environment: state.env }),
        api("metrics", { metric: "host_cpu_percent", hours, environment: state.env }),
        api("metrics", { metric: "health_check_ms", hours, environment: state.env }),
        api("incident-spans", { hours, environment: state.env }),
      ]);
      updateChrome(d);
      if (first) {
        const panel = (id, title, note) => el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, title), note ? el("span", { class: "muted small" }, note) : null), el("div", { id }));
        replace(root,
          el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Operations overview"), el("p", {}, "Database health, incidents and what Numi is doing, across the estate"))),
          el("div", { id: "ov-health", class: "health" }), el("div", { id: "ov-kpis", class: "kpis" }),
          panel("ov-attention", "Needs a human", "Escalations and actions waiting on approval in Slack/Teams"),
          el("div", { class: "filters", id: "ov-range" }),
          el("div", { class: "grid-2" },
            panel("ch-conn", "Connections"),
            panel("ch-inc", "Incidents", "Each bar is one incident, detection to recovery · a dot means still open · maintenance excluded"),
            panel("ch-cpu", "Host CPU (%)", "SQL Server only: Postgres and MySQL don't expose it"),
            panel("ch-resp", "Health check response time (ms)", "How long each server takes to answer Numi's probe")),
          el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, "Activity"), el("span", { class: "muted small" }, "Incident events, last 24 hours")), el("ol", { id: "ov-activity", class: "feed" })));
      }
      replace($("ov-range"), el("span", { class: "muted small" }, "Trends over"), seg([["6h", "6 hours"], ["24h", "24 hours"], ["7d", "7 days"], ["14d", "14 days"]], range, (r) => go("overview", { range: r }), "Time range"));
      const s = d.summary;
      const h = d.health || {};
      section("ov-health", h, () => replace($("ov-health"),
        [["healthy", "Healthy", "var(--good)", "circle"], ["warning", "Warning", "var(--warning)", "triangle"], ["critical", "Critical", "var(--critical)", "square"], ["unknown", "Unknown · no recent probe", "var(--muted)", "ring"]].map(([key, label, color, shape]) =>
          el("a", { class: "tile", href: "#/servers" }, icon(shape, color, "icon-big"), el("div", {}, el("div", { class: "tile-value" }, compact(h[key] || 0)), el("div", { class: "tile-label" }, label))))));
      const p = d.problems || {};
      const prio = ["P1", "P2", "P3", "P4"].filter((x) => s.by_priority[x]).map((x) => el("span", {}, priorityChip(x), ` ${s.by_priority[x]}`));
      section("ov-kpis", [s, p], () => replace($("ov-kpis"),
        tile("Open incidents", s.open_incidents, prio.length ? prio : "None open", { href: "#/incidents?status=open" }),
        tile("Waiting on approval", s.awaiting_approval, s.awaiting_approval ? "Approve in Slack/Teams" : "Nothing pending", { href: "#/approvals" }),
        tile("Escalated", s.escalated, [s.escalated ? "Needs a DBA" : "No incidents", s.maintenance_needs_review ? `${s.maintenance_needs_review} maintenance to review` : null].filter(Boolean).join(" · "), { alert: s.escalated > 0, href: "#/incidents?status=open" }),
        tile("Blocking chains", p.blocking_chains, `${compact(p.blocked_sessions_now)} session(s) blocked now`, { alert: p.blocking_chains > 0, href: "#/incidents?kind=BLOCKING_CHAIN&status=open" }),
        tile("Long-running queries", p.long_running_queries, `${compact(p.long_queries_now)} running long now`, { href: "#/incidents?kind=LONG_RUNNING_QUERY&status=open" }),
        tile("Storage pressure", p.storage_pressure, "Projected to run out", { alert: p.storage_pressure > 0, href: "#/servers" }),
        tile("Replication issues", p.replication_issues, "Lagging or stopped", { alert: p.replication_issues > 0, href: "#/incidents?kind=REPLICATION_LAG&status=open" }),
        tile("Backup failures", p.backup_failures, "Overdue backups", { alert: p.backup_failures > 0, href: "#/incidents?kind=BACKUP_STALE&status=open" }),
        tile("Failed executions", p.failed_executions_24h, "Tool calls, last 24h", { href: "#/audit?outcome=failed&range=24h" }),
        tile("Investigations running", s.investigations_running, `${s.resolved_24h} incidents resolved in 24h`, { href: "#/investigations" })));
      section("ov-attention", [d.approvals, d.incidents.filter((i) => i.state === "ESCALATED" || ["P1", "P2"].includes(i.priority))], () => renderAttention($("ov-attention"), d));
      section("ch-conn", [connections, $("ch-conn").clientWidth], () => lineChart($("ch-conn"), connections, { label: "Connections" }));
      section("ch-cpu", [cpu, $("ch-cpu").clientWidth], () => lineChart($("ch-cpu"), cpu, { unit: "%", fixedMax: 100, label: "Host CPU" }));
      section("ch-resp", [response, $("ch-resp").clientWidth], () => lineChart($("ch-resp"), response, { unit: " ms", label: "Health check response time" }));
      section("ch-inc", [timeline, $("ch-inc").clientWidth], () => incidentTimeline($("ch-inc"), timeline));
      section("ov-activity", d.activity, () => replace($("ov-activity"), d.activity.length
        ? d.activity.map((a) => el("li", {},
            el("span", { class: "muted num", title: local(a.at) }, clock(a.at)),
            el("span", { class: "server-col" }, a.server_id || "—"),
            el("span", { class: "what" }, el("a", { href: "#", onclick: (e) => { e.preventDefault(); openIncident(a.incident_id); } }, el("span", { class: "evt" }, EVENTS[a.event_type] || words(a.event_type))), el("span", { class: "muted" }, ` · ${kind(a.kind)}`), a.detail ? ` — ${a.detail}` : null)))
        : el("li", { class: "empty" }, "Quiet: no incident events in the last 24 hours.")));
    },
  };

  function renderAttention(host, d) {
    const items = [];
    for (const a of d.approvals) {
      const open = a.incident_id ? () => openIncident(a.incident_id) : null;
      items.push(el("div", { class: open ? "attention-item clickable" : "attention-item", tabindex: open ? 0 : null, role: open ? "button" : null, onclick: open, onkeydown: open ? onEnter(open) : null },
        el("div", { class: "attention-main" }, chip("Approval", "var(--warning)", "triangle"), el("strong", {}, tool(a.tool_id)), el("span", { class: "muted" }, where(a)), a.dual_approval ? el("span", { class: "badge" }, "Two approvers") : null),
        el("span", { class: "muted small" }, `Requested by ${a.requested_by} · expires in ${duration(Math.max(0, Math.round(a.expires_in_seconds / 60)))}`)));
    }
    // A P1/P2 nobody has picked up: Numi can't act on it (an unreachable
    // server, say), so it waits on a person even though it isn't escalated.
    for (const i of d.incidents.filter((x) => !x.maintenance && ["P1", "P2"].includes(x.priority) && !["ESCALATED", "AWAITING_APPROVAL"].includes(x.state))) {
      const open = () => openIncident(i.incident_id);
      items.push(el("div", { class: "attention-item clickable", tabindex: 0, role: "button", onclick: open, onkeydown: onEnter(open) },
        el("div", { class: "attention-main" }, chip("Urgent", "var(--critical)", "triangle"), priorityChip(i.priority), el("strong", {}, i.title || kind(i.kind)), el("span", { class: "muted" }, i.headline)),
        el("span", { class: "muted small" }, `Open ${duration(i.age_minutes)} · ${stateName(i.state)}`)));
    }
    for (const i of d.incidents.filter((x) => x.state === "ESCALATED" && !x.maintenance)) {
      const open = () => openIncident(i.incident_id);
      items.push(el("div", { class: "attention-item clickable", tabindex: 0, role: "button", onclick: open, onkeydown: onEnter(open) },
        el("div", { class: "attention-main" }, chip("Escalated", "var(--critical)", "square"), priorityChip(i.priority), el("strong", {}, i.title || kind(i.kind)), el("span", { class: "muted" }, i.server_id)),
        el("span", { class: "muted small" }, `Open ${duration(i.age_minutes)}`)));
    }
    for (const i of d.incidents.filter((x) => x.state === "ESCALATED" && x.maintenance)) {
      const open = () => openIncident(i.incident_id);
      items.push(el("div", { class: "attention-item clickable", tabindex: 0, role: "button", onclick: open, onkeydown: onEnter(open) },
        el("div", { class: "attention-main" }, chip("Maintenance to review", "var(--muted)", "ring"), el("strong", {}, i.server_id), el("span", { class: "muted" }, i.headline)),
        el("span", { class: "muted small" }, `Planned ${ago(i.detected_at)}`)));
    }
    replace(host, items.length ? el("div", { class: "attention-list" }, items) : el("div", { class: "calm" }, icon("circle", "var(--good)"), "Nothing needs a human right now."));
  }

  // Incidents: open and past, filtered and paged.
  PAGES.incidents = {
    title: "Incidents", refresh: 30000,
    async render(root, params) {
      const p = { status: params.status || "open", priority: params.priority || "", kind: params.kind || "", server_id: params.server_id || "", q: params.q || "", range: RANGE_HOURS[params.range] ? params.range : "14d", page: Number(params.page || 1) };
      const data = await api("incidents", { status: p.status, priority: p.priority, kind: p.kind, server_id: p.server_id, q: p.q, hours: RANGE_HOURS[p.range], page: p.page, page_size: 50, environment: state.env });
      const set = (changes) => go("incidents", { ...p, page: 1, ...changes });
      const searchBox = el("input", { class: "filter grow", type: "search", placeholder: "Search title, summary, server or id…", value: p.q, "aria-label": "Search incidents" });
      searchBox.addEventListener("change", () => set({ q: searchBox.value }));
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Incidents"), el("p", {}, "What the monitor found, and what happened next. Select one for its timeline."))),
        el("section", { class: "panel" },
          el("div", { class: "filters" },
            seg([["open", "Open"], ["closed", "Closed"], ["all", "All"]], p.status, (v) => set({ status: v }), "Status"),
            select([["", "All priorities"], ["P1", "P1"], ["P2", "P2"], ["P3", "P3"], ["P4", "P4"]], p.priority, (v) => set({ priority: v }), "Priority"),
            select([["", "All kinds"], ...Object.entries(KINDS)], p.kind, (v) => set({ kind: v }), "Kind"),
            searchBox,
            seg([["24h", "24h"], ["7d", "7d"], ["14d", "14d"]], p.range, (v) => set({ range: v }), "Time range"),
            p.server_id ? el("button", { class: "ghost", type: "button", onclick: () => set({ server_id: "" }) }, `Server: ${p.server_id} ✕`) : null)),
        el("section", { class: "panel" },
          data.items.length ? table(["Priority", "Server", "What", "State", p.status === "open" ? "Open for" : "Detected", "Seen"], data.items.map((i) => ({
            data: i,
            cells: [priorityChip(i.priority), td("nowrap", i.server_id), td("title-cell", el("strong", {}, i.maintenance ? "Maintenance" : i.title || kind(i.kind)), el("span", { class: "headline" }, i.headline)), stateChip(i.state),
              td("num", p.status === "open" ? duration(i.age_minutes) : ago(i.detected_at)), td("num", compact(i.occurrences))],
          })), { onRow: (i) => openIncident(i.incident_id), label: "Incidents" }) : empty("No incidents match."),
          pager(data.total, data.page, data.page_size, (page) => go("incidents", { ...p, page }))));
    },
  };

  // Servers & databases: the health table (sortable) and per-database storage.
  PAGES.servers = {
    title: "Servers & databases", refresh: 30000,
    async render(root, params) {
      const d = await api("servers", { environment: state.env });
      const sortKey = params.sort || "status";
      const value = {
        server: (s) => s.server_id, status: (s) => ["down", "attention", "stale", "ok"].indexOf(s.status), connections: (s) => -(s.metrics.connections ?? -1),
        blocked: (s) => -(s.metrics.blocked_sessions ?? -1), cpu: (s) => -(s.metrics.host_cpu_percent ?? -1), response: (s) => -(s.metrics.health_check_ms ?? -1), size: (s) => -(s.metrics.total_size_mb ?? -1),
      }[sortKey] || ((s) => s.server_id);
      const servers = [...d.servers].sort((a, b) => (value(a) < value(b) ? -1 : value(a) > value(b) ? 1 : a.server_id.localeCompare(b.server_id)));
      const head = (key, text) => el("button", { type: "button", onclick: () => go("servers", { sort: key }), "aria-pressed": sortKey === key ? "true" : "false" }, text, sortKey === key ? " ▾" : "");
      const meter = (pct, color) => { const bar = el("span", {}); bar.style.width = `${Math.min(100, Math.max(0, pct))}%`; bar.style.background = color; return el("span", { class: "meter", "aria-hidden": "true" }, bar); };
      const load = (v) => (v >= 90 ? "var(--critical)" : v >= 75 ? "var(--warning)" : "var(--good)");
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Servers & databases"), el("p", {}, "Every watched server's latest probe. Select one for its trends."))),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Server health"), el("span", { class: "muted small" }, `${servers.length} watched · sort by a column heading`)),
          servers.length ? el("div", { class: "table-wrap" }, el("table", { "aria-label": "Server health" },
            el("thead", {}, el("tr", {}, [["server", "Server"], [null, "Environment"], [null, "Engine"], ["status", "Health"], ["connections", "Connections"], ["blocked", "Blocked"], [null, "Long queries"], ["cpu", "Host CPU"], ["response", "Response"], ["size", "Size"], [null, "Last probe"], [null, "Open incidents"]].map(([key, text]) => el("th", { scope: "col" }, key ? head(key, text) : text)))),
            el("tbody", {}, servers.map((s) => {
              const m = s.metrics;
              const open = () => openServer(s);
              return el("tr", { class: "clickable", tabindex: 0, onclick: open, onkeydown: onEnter(open) },
                td("nowrap", el("strong", {}, s.server_id)), el("td", {}, envBadge(s.environment)), td("nowrap", PLATFORMS[s.platform] || s.platform), el("td", {}, statusMark(s.status)),
                td("num", m.connections === undefined ? "–" : [m.connection_pct === undefined ? null : meter(m.connection_pct, load(m.connection_pct)), compact(m.connections), m.connection_pct === undefined ? "" : ` (${compact(m.connection_pct)}%)`]),
                td("num", compact(m.blocked_sessions)), td("num", compact(m.long_running_queries)),
                td("num", m.host_cpu_percent === undefined ? "–" : [meter(m.host_cpu_percent, load(m.host_cpu_percent)), `${compact(m.host_cpu_percent)}%`]),
                td("num", m.health_check_ms === undefined ? "–" : `${compact(m.health_check_ms)} ms`), td("num", size(m.total_size_mb) || "–"),
                td("num", ago(s.last_probe_at)), el("td", {}, s.open_incidents ? [String(s.open_incidents), " ", priorityChip(s.worst_priority)] : "0"));
            })))) : empty("No server has been probed in the last 24 hours."),
          d.unmonitored_servers.length ? el("p", { class: "muted small" }, `Registered but not monitored: ${d.unmonitored_servers.map((s) => s.server_id).join(", ")}`) : null),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Storage by database"), el("span", { class: "muted small" }, "Latest size and growth over the last 7 days, from the hourly capacity probe")),
          d.storage.length ? table(["Server", "Database", "Size", "Growth per day", "Measured"], d.storage.map((r) => ({ cells: [
            td("nowrap", r.server_id), td("nowrap", r.database), td("num", size(r.size_mb)),
            td("num", r.growth_mb_per_day === null ? "–" : `${r.growth_mb_per_day > 0 ? "+" : ""}${compact(r.growth_mb_per_day)} MB`), td("num", ago(r.measured_at))] })), { label: "Storage by database" }) : empty("No storage samples yet.")));
    },
  };

  // Audit Explorer: the authoritative trail, filtered, paged, exported, verified.
  const auditFacets = { data: null };
  PAGES.audit = {
    title: "Audit", refresh: 0,
    async render(root, params) {
      const p = { q: params.q || "", user: params.user || "", risk: params.risk || "", channel: params.channel || "", outcome: params.outcome || "", include_reads: params.include_reads === "1" ? "1" : "", range: params.range || "7d", page: Number(params.page || 1) };
      const sinceHours = { "24h": 24, "7d": 168, "30d": 720, all: null }[p.range];
      const since = sinceHours ? new Date(Date.now() - sinceHours * 3600 * 1000).toISOString() : null;
      const query = { q: p.q, user: p.user, environment: state.env, risk: p.risk, channel: p.channel, outcome: p.outcome, include_reads: p.include_reads ? "true" : null, since };
      const [data, integrity] = await Promise.all([api("audit", { ...query, page: p.page, page_size: 50 }), api("audit/integrity")]);
      if (!auditFacets.data) auditFacets.data = await api("audit/facets");
      const f = auditFacets.data;
      const set = (changes) => go("audit", { ...p, page: 1, ...changes });
      const text = (placeholder, key, label) => {
        const node = el("input", { class: "filter grow", type: "search", placeholder, value: p[key], "aria-label": label, list: key === "user" ? "audit-users" : null });
        node.addEventListener("change", () => set({ [key]: node.value }));
        return node;
      };
      const exportUrl = `/api/audit/export.csv?${new URLSearchParams(Object.entries(query).filter(([, v]) => v)).toString()}`;
      replace(root,
        el("div", { class: "page-head" },
          el("div", {}, el("h1", {}, "Audit Explorer"), el("p", {}, "🔒 The audit trail is authoritative and append-only: nothing in Numi can edit or delete it, the AI included.")),
          el("a", { class: "btn", href: exportUrl, download: "" }, "Export CSV")),
        integrityBox(integrity),
        el("section", { class: "panel" },
          el("div", { class: "filters" },
            text("Search action, server, database or id…", "q", "Search the audit trail"),
            text("Filter by user…", "user", "Filter by user"),
            el("datalist", { id: "audit-users" }, f.users.map((u) => el("option", { value: u.name }))),
            select([["", "All environments"], ["production", "Production"], ["uat", "UAT"], ["development", "Development"]], state.env, (v) => setEnv(v), "Environment"),
            select([["", "All risk levels"], ...f.risk_levels.map((r) => [r, words(r)])], p.risk, (v) => set({ risk: v }), "Risk level"),
            select([["", "All channels"], ...f.channels.map((c) => [c, c === "none" ? "(none)" : c])], p.channel, (v) => set({ channel: v }), "Channel"),
            select([["", "All outcomes"], ...f.outcomes.map((o) => [o, words(o)])], p.outcome, (v) => set({ outcome: v }), "Outcome")),
          el("div", { class: "filters" },
            seg([["24h", "24h"], ["7d", "7 days"], ["30d", "30 days"], ["all", "All time"]], p.range, (v) => set({ range: v }), "Time range"),
            el("label", { class: "check" }, el("input", { type: "checkbox", checked: Boolean(p.include_reads), onchange: (e) => set({ include_reads: e.target.checked ? "1" : "" }) }), "Include routine reads (monitor probes and lookups)"),
            el("button", { class: "ghost", type: "button", onclick: () => renderPage(true) }, "Refresh"))),
        el("section", { class: "panel" },
          data.items.length ? table(["Timestamp", "User", "Channel", "Action", "Target", "Env", "Risk", "Policy", "Execution", "Verification"], data.items.map((r) => ({
            data: r,
            cells: [td("num", stamp(r.at)), td("nowrap", r.user), el("td", {}, r.channel ? el("span", { class: "badge" }, r.channel) : "—"), td("nowrap", el("strong", {}, r.action)),
              td("", where(r)), el("td", {}, envBadge(r.environment)), el("td", {}, riskChip(r.risk_level)), el("td", {}, policyChip(r.policy)), el("td", {}, executionChip(r.execution)), el("td", {}, verificationChip(r.verification))],
          })), { onRow: (r) => openAuditEvent(r.audit_event_id), label: "Audit trail" }) : empty(p.include_reads ? "Nothing matches." : "Nothing matches. Routine reads are hidden: tick “Include routine reads” to see them."),
          pager(data.total, data.page, data.page_size, (page) => go("audit", { ...p, page }))));
    },
  };
  function integrityBox(r) {
    if (!r.intact) {
      const prob = r.first_problem || {};
      return el("div", { class: "integrity broken", role: "alert" }, icon("square", "var(--critical)"),
        el("strong", {}, "Audit trail broken"), el("span", {}, `at row ${nf.format(prob.seq)}: ${prob.reason}`),
        el("span", { class: "muted small" }, `Checked ${ago(r.checked_at)}`));
    }
    return el("div", { class: "integrity" }, icon("check", "var(--good)"), el("strong", {}, "Audit trail intact"),
      el("span", { class: "muted" }, `${compact(r.sealed)} rows sealed in a hash chain${r.unsealed ? ` · ${compact(r.unsealed)} waiting to be sealed (seconds)` : ""}`),
      el("span", { class: "muted small", title: r.head_hash }, `Chain head ${String(r.head_hash).slice(0, 12)}… · checked ${ago(r.checked_at)}`),
      el("span", { class: "muted small" }, "Detects any edit or deletion of a sealed row."));
  }

  // Approvals: what waits on a human, and what was decided (view only).
  PAGES.approvals = {
    title: "Approvals", refresh: 30000,
    async render(root, params) {
      const range = ["24h", "7d", "14d"].includes(params.range) ? params.range : "7d";
      const d = await api("approvals", { environment: state.env, hours: RANGE_HOURS[range] });
      const outcome = (a) => ({ APPROVED: chip("Approved", "var(--good)", "check"), EXECUTED: chip("Executed", "var(--good)", "check"), REJECTED: chip("Rejected", "var(--critical)", "cross"), EXPIRED: chip("Expired", "var(--muted)", "ring") }[a.status] || chip(words(a.status), "var(--muted)"));
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Approvals"), el("p", {}, "Approving and rejecting happen in Slack/Teams, where the approver is verified. This page shows them."))),
        el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, "Waiting now")),
          d.pending.length ? table(["Requested", "Action", "Where", "Env", "Risk", "Requested by", "Expires"], d.pending.map((a) => ({ cells: [td("num", ago(a.created_at)), el("td", {}, el("strong", {}, tool(a.tool_id))), td("", where(a)), el("td", {}, envBadge(a.environment)), el("td", {}, riskChip(a.risk_level)), td("nowrap", a.requested_by), td("num", a.expires_at ? local(a.expires_at) : "–")] })), { label: "Pending approvals" }) : el("div", { class: "calm" }, icon("circle", "var(--good)"), "Nothing is waiting on an approval.")),
        el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, "Decided"), el("span", { class: "right" }, seg([["24h", "24h"], ["7d", "7d"], ["14d", "14d"]], range, (v) => go("approvals", { range: v }), "Time range"))),
          d.decided.length ? table(["When", "Action", "Where", "Env", "Risk", "Requested by", "Approved by", "Outcome"], d.decided.map((a) => ({ cells: [td("num", stamp(a.decided_at || a.created_at)), el("td", {}, el("strong", {}, tool(a.tool_id))), td("", where(a)), el("td", {}, envBadge(a.environment)), el("td", {}, riskChip(a.risk_level)), td("nowrap", a.requested_by), td("", a.approvers.join(", ") || "—"), el("td", {}, outcome(a))] })), { label: "Decided approvals" }) : empty("No approvals in this range.")));
    },
  };

  // Report card: how Numi's unattended work has gone.
  const OUTCOMES = {
    verified: ["Fixed · confirmed", "var(--good)", "check"], unresolved: ["Problem remained", "var(--warning)", "triangle"],
    failed: ["Failed", "var(--critical)", "cross"], unchecked: ["Not checked", "var(--muted)", "ring"],
  };
  const outcomeChip = (o) => { const [label, color, shape] = OUTCOMES[o] || OUTCOMES.unchecked; return chip(label, color, shape); };
  const utcDay = (iso) => new Date(iso).toLocaleDateString([], { timeZone: "UTC", month: "short", day: "numeric" });
  function seconds(s) {
    if (s === null || s === undefined) return "–";
    return s < 60 ? `${s}s` : duration(Math.round(s / 60));
  }
  PAGES.report = {
    title: "Report card", refresh: 60000,
    async render(root, params) {
      const range = ["7d", "30d", "90d"].includes(params.range) ? params.range : "30d";
      const days = { "7d": 7, "30d": 30, "90d": 90 }[range];
      const span = { "7d": "7 days", "30d": "30 days", "90d": "90 days" }[range];
      const d = await api("report-card", { days, environment: state.env });
      const h = d.headline;
      const a = d.autonomy;
      const o = h.outcomes;
      const judged = o.verified + o.unresolved + o.failed;
      const ap = d.approvals.counts;
      const openNow = d.breakers.servers.filter((b) => b.open);
      const calm = (text) => el("div", { class: "calm" }, icon("circle", "var(--good)"), text);
      const on = (r) => [r.server_id, r.database, r.object, r.session_id ? `session ${r.session_id}` : null].filter(Boolean).join(" · ") || "—";
      const settings = !a.configured ? chip("Autonomy not configured", "var(--muted)", "ring")
        : a.enabled ? chip(`Autonomy on · up to level ${a.max_level}`, "var(--good)", "circle")
          : chip("Autonomy off · recommend only", "var(--critical)", "square");
      const wait = d.approvals.median_minutes_to_decision;
      replace(root,
        el("div", { class: "page-head" },
          el("div", {}, el("h1", {}, "Numi's report card"), el("p", {}, "How Numi's unattended work has gone: what it did on its own and whether each fix was confirmed, when its safety cut-off tripped, what it was held back from, and the approvals it asked for.")),
          seg([["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"]], range, (v) => go("report", { range: v }), "Time range")),
        el("div", { class: "filters" }, settings,
          a.configured ? el("span", { class: "muted small" }, `Limits: ${a.max_actions_per_server_per_hour} unattended actions per server per hour · the breaker opens after ${a.breaker_failure_threshold} failed or unresolved outcomes within ${a.breaker_open_minutes} minutes`) : null,
          el("a", { class: "small", href: "#/policies" }, "What it may do →")),
        el("div", { class: "kpis six" },
          tile("Acted on its own", h.actions, h.by_tool.length ? h.by_tool.map((t) => `${t.count} × ${tool(t.tool_id).toLowerCase()}`).join(" · ") : `Nothing in the last ${span}`),
          tile("Fix confirmed", h.confirmed_rate === null ? "–" : `${Math.round(h.confirmed_rate * 100)}%`,
            judged ? `${o.verified} of ${judged} by a fresh re-check${o.unchecked ? ` · ${o.unchecked} not checked` : ""}` : "Nothing checked yet", { alert: o.unresolved + o.failed > 0 }),
          tile("Breaker trips", d.breakers.trips.length, openNow.length ? `Open now: ${openNow.map((b) => b.server_id).join(", ")}` : "Closed everywhere now", { alert: openNow.length > 0 }),
          tile("Held back", h.held_back, d.held_back.by_reason.length ? `Most often: ${d.held_back.by_reason[0].reason.toLowerCase()}` : "Nothing refused"),
          tile("Approvals asked for", ap.requested, `${ap.approved} approved · ${ap.rejected} rejected${ap.pending ? ` · ${ap.pending} waiting` : ""}`, { href: "#/approvals" }),
          tile("Approvals expired", ap.expired, ap.expired ? "Nobody answered in time" : "None went unanswered", { alert: ap.expired > 0 })),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Unattended actions per day"), el("span", { class: "muted small" }, "By how each ended · UTC days")),
          el("div", { id: "rc-daily" })),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "What Numi did on its own"), el("span", { class: "muted small" }, "Select one to see the whole action in the audit trail")),
          d.actions.length ? table(["When", "Action", "Where", "Env", "Outcome", "Checked after"], d.actions.map((r) => ({
            data: r,
            cells: [td("num", stamp(r.at)), td("nowrap", el("strong", {}, tool(r.tool_id))), td("", on(r)), el("td", {}, envBadge(r.environment)), el("td", {}, outcomeChip(r.outcome)), td("num", seconds(r.checked_after_seconds))],
          })), { onRow: (r) => openAuditEvent(r.audit_event_id), label: "Unattended actions" }) : empty(`Numi took no unattended actions in the last ${span}.`)),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Safety cut-off (circuit breaker)"), el("span", { class: "muted small" }, "Each server Numi acted on: its use of the hourly limit, and its breaker")),
          d.breakers.servers.length ? table(["Server", "Env", "Actions", "Last hour", "Failed or unresolved", "Breaker"], d.breakers.servers.map((b) => ({ cells: [
            td("nowrap", el("strong", {}, b.server_id)), el("td", {}, envBadge(b.environment)), td("num", compact(b.actions)), td("num", `${b.actions_last_hour} of ${b.hourly_limit}`),
            td("num", `${b.failures}${b.recent_failures ? ` (${b.recent_failures} recent)` : ""}`),
            el("td", {}, b.open ? chip(`Open until ${clock(b.open_until)}`, "var(--critical)", "square") : chip("Closed", "var(--good)", "circle"))] })), { label: "Breakers" })
            : empty(`No unattended activity in the last ${span}.`),
          d.breakers.trips.length ? block("When it tripped", table(["Opened", "Server", "Closed"], d.breakers.trips.map((t) => ({ cells: [
            td("num", stamp(t.at)), td("nowrap", t.server_id), td("num", Date.parse(t.until) > Date.now() ? "Still open" : stamp(t.until))] })), { label: "Breaker trips" }))
            : calm(`The breaker hasn't tripped in the last ${span}.`)),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "What Numi was held back from"), el("span", { class: "muted small" }, "Refused by the Gateway, or not repeated because the problem kept coming back")),
          d.held_back.by_reason.length ? el("div", { class: "filters" }, d.held_back.by_reason.map((r) => el("span", { class: "badge" }, `${r.reason} · ${r.count}`))) : null,
          d.held_back.items.length ? table(["When", "Action", "Where", "Env", "Why"], d.held_back.items.map((r) => ({
            data: r,
            cells: [td("num", stamp(r.at)), td("nowrap", el("strong", {}, r.tool_id ? tool(r.tool_id) : kind(r.kind))), td("nowrap", r.server_id || "—"), el("td", {}, envBadge(r.environment)),
              td("", el("strong", {}, r.reason), r.detail ? el("div", { class: "muted small" }, r.detail) : null)],
          })), { onRow: (r) => (r.audit_event_id ? openAuditEvent(r.audit_event_id) : openIncident(r.incident_id)), label: "Held back" })
            : calm(`Nothing was refused in the last ${span}.`)),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Approvals Numi asked for"),
            el("span", { class: "muted small" }, `${ap.requested} asked · ${ap.approved} approved · ${ap.rejected} rejected · ${ap.expired} expired${wait === null ? "" : ` · typical wait for a decision ${duration(Math.round(wait))}`}`)),
          d.approvals.expired.length ? block("Expired: nobody answered in time", table(["Asked", "Action", "Where", "Env", "Risk", "Expired"], d.approvals.expired.map((r) => ({
            data: r,
            cells: [td("num", stamp(r.created_at)), td("nowrap", el("strong", {}, tool(r.tool_id))), td("", where(r)), el("td", {}, envBadge(r.environment)), el("td", {}, riskChip(r.risk_level)), td("num", stamp(r.expires_at))],
          })), { onRow: (r) => { if (r.incident_id) openIncident(r.incident_id); }, label: "Expired approvals" }))
            : calm(`No approval Numi asked for expired in the last ${span}.`),
          el("p", {}, el("a", { href: "#/approvals" }, "All approvals →"))));
      const daily = $("rc-daily");
      if (h.actions) {
        stackedBars(daily, d.daily, {
          stack: ["verified", "unresolved", "failed", "unchecked"].map((k) => [k, OUTCOMES[k][0], OUTCOMES[k][1]]), keyOrder: ["verified", "unresolved", "failed", "unchecked"],
          label: "Unattended actions per day, by outcome", tick: (b) => utcDay(b.start), title: (b) => `${utcDay(b.start)} (UTC)`,
        });
      } else replace(daily, empty(`No unattended actions in the last ${span}.`));
    },
  };

  // Investigations: the working behind every answer (chat shows only the result).
  PAGES.investigations = {
    title: "Investigations", refresh: 30000,
    async render(root, params) {
      const p = { source: params.source || "", status: params.status || "", q: params.q || "", range: ["24h", "7d", "30d"].includes(params.range) ? params.range : "7d", page: Number(params.page || 1) };
      const hours = { "24h": 24, "7d": 168, "30d": 720 }[p.range];
      const d = await api("investigations", { hours, source: p.source, status: p.status, q: p.q, environment: state.env, page: p.page, page_size: 50 });
      const set = (changes) => go("investigations", { ...p, page: 1, ...changes });
      const searchBox = el("input", { class: "filter grow", type: "search", placeholder: "Search question, server or id…", value: p.q, "aria-label": "Search investigations" });
      searchBox.addEventListener("change", () => set({ q: searchBox.value }));
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Investigations"),
          el("p", {}, "The working behind every answer: the question, every check Numi ran and how it went, the evidence, any draft conclusion it rejected and why, and the conclusion. Chat shows only the result."))),
        el("section", { class: "panel" },
          el("div", { class: "filters" },
            seg([["", "All"], ["chat", "Chat"], ["monitor", "Monitor"], ["alert", "Alerts"], ["daily digest", "Daily report"]], p.source, (v) => set({ source: v }), "Source"),
            seg([["", "Any status"], ["concluded", "Concluded"], ["running", "Running"]], p.status, (v) => set({ status: v }), "Status"),
            searchBox,
            seg([["24h", "24h"], ["7d", "7 days"], ["30d", "30 days"]], p.range, (v) => set({ range: v }), "Time range"))),
        el("section", { class: "panel" },
          d.items.length ? table(["When", "Asked by", "Source", "Server", "Question", "Conclusion", "Checks", "Drafts rejected", "Status"], d.items.map((v) => ({
            data: v,
            cells: [td("num", ago(v.updated_at)), td("nowrap", v.user || "–"), el("td", {}, el("span", { class: "badge" }, INV_SOURCES[v.source] || v.source)), td("nowrap", v.server_id || "–"),
              td("title-cell", el("span", { class: "clamp", title: v.problem_line || "" }, v.problem_line || "–")),
              td("wide-cell", v.conclusion_line ? el("span", { class: "clamp", title: v.conclusion_line }, v.conclusion_line) : el("span", { class: "muted" }, "–")),
              td("num", `${v.checks}${v.failed_checks ? ` · ${v.failed_checks} failed` : ""}`), td("num", String(v.drafts_rejected)), td("nowrap", invStatus(v.status))],
          })), { onRow: (v) => openInvestigation(v.investigation_id), label: "Investigations" }) : empty("No investigations match."),
          pager(d.total, d.page, d.page_size, (page) => go("investigations", { ...p, page }))));
    },
  };

  // Jobs: Numi's own scheduled work (not jobs inside the databases).
  const JOB_STATUS = {
    succeeded: ["OK", "var(--good)", "check"], failed: ["Failed", "var(--critical)", "cross"],
    running: ["Running", "var(--accent)", "dot"], interrupted: ["Interrupted", "var(--warning)", "triangle"],
    late: ["Late", "var(--warning)", "triangle"], skipped: ["Skipped", "var(--muted)", "ring"],
    off: ["Off", "var(--muted)", "ring"], never_run: ["Not run yet", "var(--muted)", "ring"],
    waiting: ["Waiting for an event", "var(--muted)", "ring"],
    // Maintenance DBAs scheduled in chat.
    paused: ["Paused", "var(--muted)", "ring"], missed: ["Missed its last run", "var(--warning)", "triangle"],
    awaiting_approval: ["Waiting for approval", "var(--warning)", "triangle"],
    awaiting_confirmation: ["Waiting to be confirmed", "var(--muted)", "ring"],
    completed: ["Completed", "var(--good)", "check"], ended: ["Ended", "var(--muted)", "ring"],
    cancelled: ["Cancelled", "var(--muted)", "ring"], rejected: ["Rejected", "var(--muted)", "cross"],
    expired: ["Expired unconfirmed", "var(--muted)", "ring"],
  };
  const jobChip = (status) => { const [label, color, shape] = JOB_STATUS[status] || [words(status), "var(--muted)", "dot"]; return chip(label, color, shape); };
  const RUN_COLOR = { succeeded: "var(--good)", failed: "var(--critical)", running: "var(--accent)", interrupted: "var(--warning)", skipped: "var(--muted)" };
  const JOB_CATEGORIES = ["Reports", "Monitoring", "Maintenance", "Housekeeping"];
  function took(ms) {
    if (ms === null || ms === undefined) return "–";
    if (ms < 1000) return "<1s";
    if (ms < 60000) return `${Math.round(ms / 1000)}s`;
    return duration(Math.round(ms / 60000));
  }
  function until(iso) {
    if (!iso) return "–";
    const minutes = Math.round((Date.parse(iso) - Date.now()) / 60000);
    return minutes <= 0 ? "due now" : `in ${duration(minutes)}`;
  }
  const jobLabel = (j) => (j.target ? `${j.name} · ${j.target}` : j.name);
  async function openJob(job) {
    openDrawer(jobLabel(job));
    const facts = el("dl", { class: "facts" },
      el("dt", {}, "Schedule"), el("dd", {}, job.schedule || "–"),
      el("dt", {}, "Status"), el("dd", {}, jobChip(job.status)),
      el("dt", {}, "Last run"), el("dd", {}, job.last_run && job.last_run.started_at ? `${stamp(job.last_run.started_at)} (${ago(job.last_run.started_at)})` : "–"),
      job.last_run && job.last_run.detail ? [el("dt", {}, "Outcome"), el("dd", {}, job.last_run.detail)] : null,
      el("dt", {}, "Next run"), el("dd", {}, job.next_run_at ? `${stamp(job.next_run_at)} (${until(job.next_run_at)})` : "–"),
      el("dt", {}, "Runs, last 24h"), el("dd", {}, job.runs_24h === null || job.runs_24h === undefined ? "–" : String(job.runs_24h)),
      el("dt", {}, "Failed, last 24h"), el("dd", {}, String(job.failures_24h || 0)));
    const extra = [];
    if (!job.enabled && job.how_to_enable && job.source !== "scheduled") extra.push(block("How to switch it on", el("p", { class: "small" }, job.how_to_enable)));
    const det = job.details || {};
    if (job.job_id === "catalog_refresh" && (det.servers || []).length) {
      extra.push(block("Each server's catalog", table(["Server", "Refreshed", "Databases", "Warnings"], det.servers.map((c) => ({ cells: [
        td("nowrap", c.server_id), td("num", ago(c.discovered_at)), td("num", String(c.databases)), td("", c.warnings.length ? c.warnings.join("; ") : "–")] })), { label: "Catalogs" })));
    }
    if (job.job_id === "audit_sealing") extra.push(block("Chain", el("p", { class: "small" }, `${nf.format(det.sealed || 0)} rows sealed · ${nf.format(det.waiting || 0)} waiting`)));
    if (job.job_id === "daily_report" && det.servers) extra.push(block("Covers", el("p", { class: "small" }, String(det.servers))));
    if (job.target && job.job_id.startsWith("monitor_probes:")) extra.push(el("p", {}, el("a", { href: "#/servers", onclick: closeDrawer }, "This server's trends →")));
    if (job.source === "scheduled") {
      const list = (v) => (Array.isArray(v) ? v.join(", ") : v || "–");
      extra.push(block("Maintenance schedule", el("dl", { class: "facts" },
        el("dt", {}, "Id"), el("dd", { class: "muted" }, det.schedule_id),
        el("dt", {}, "State"), el("dd", {}, det.status || "–"),
        el("dt", {}, "Server"), el("dd", {}, `${det.server} (${words(det.environment || "")})`),
        el("dt", {}, "Databases"), el("dd", {}, list(det.databases)),
        el("dt", {}, "Runs"), el("dd", {}, list((det.operations || []).map((o) => words(o)))),
        el("dt", {}, "Per run"), el("dd", {}, `Up to ${det.max_items_per_run} table(s), for up to ${det.run_minutes} min`),
        el("dt", {}, "Owner"), el("dd", {}, det.owner || "–"),
        el("dt", {}, "Approved by"), el("dd", {}, det.approved_by || "– (confirmed by its owner)"),
        el("dt", {}, "Change ticket"), el("dd", {}, det.change_ticket || "–")),
        el("p", { class: "muted small" }, `Scheduled from chat. Pause, resume or cancel it there: /maintenance pause|resume|cancel ${det.schedule_id}`)));
    }
    const hasRuns = job.source === "recorded" || job.source === "scheduled";
    const runsHost = el("div", {}, hasRuns ? el("p", { class: "muted" }, "Loading runs…") : null);
    replace($("drawer-body"), facts, extra, runsHost);
    if (!hasRuns) return;
    try {
      const r = await api(`jobs/${encodeURIComponent(job.job_id)}/runs`, { limit: 50 });
      replace(runsHost, block("Recent runs", r.runs.length ? table(["Started", "Server", "Status", "Took", "Outcome"], r.runs.map((run) => ({ cells: [
        td("num", stamp(run.started_at)), td("nowrap", run.target || "–"), el("td", {}, jobChip(run.status)), td("num", took(run.duration_ms)), td("", run.detail || "–")] })), { label: "Runs" }) : empty("No runs recorded yet.")));
    } catch (error) {
      replace(runsHost, el("p", {}, `Couldn't load the runs (${error.message}).`));
    }
  }
  PAGES.jobs = {
    title: "Jobs", refresh: 30000,
    async render(root, params) {
      const range = params.range === "7d" ? "7d" : "24h";
      const d = await api("jobs", { hours: range === "7d" ? 168 : 24 });
      const jobs = d.jobs;
      const on = jobs.filter((j) => j.enabled);
      const runs24 = jobs.reduce((n, j) => n + (j.runs_24h || 0), 0);
      const failed24 = jobs.reduce((n, j) => n + (j.failures_24h || 0), 0);
      const upcoming = on.filter((j) => j.next_run_at && j.source !== "derived" && !(j.trigger || {}).interval_seconds)
        .sort((a, b) => Date.parse(a.next_run_at) - Date.parse(b.next_run_at))[0];
      const byId = Object.fromEntries(jobs.map((j) => [j.job_id, j]));
      const laneIds = [...new Set(d.timeline.map((r) => r.job_id))].sort((a, b) => (byId[a]?.name || a).localeCompare(byId[b]?.name || b));
      const ordered = JOB_CATEGORIES.flatMap((c) => jobs.filter((j) => j.category === c)).concat(jobs.filter((j) => !JOB_CATEGORIES.includes(j.category)));
      replace(root,
        el("div", { class: "page-head" },
          el("div", {}, el("h1", {}, "Scheduled jobs"), el("p", {}, "Numi's own scheduled work, and the maintenance DBAs scheduled in chat (not jobs inside your databases): what runs, when it last ran, how it went and when it runs next.")),
          seg([["24h", "24 hours"], ["7d", "7 days"]], range, (v) => go("jobs", { range: v }), "Time range")),
        d.agent.stale ? el("div", { class: "integrity broken", role: "alert" }, icon("triangle", "var(--warning)"), el("strong", {}, "The Agent isn't reporting"),
          el("span", {}, d.agent.last_seen_at ? `Last heard from ${ago(d.agent.last_seen_at)}: its jobs may not be running.` : "It hasn't declared its jobs yet."))
          : null,
        el("div", { class: "kpis" },
          tile("Jobs on", `${on.length} of ${jobs.length}`, `${jobs.length - on.length} switched off`),
          tile("Runs, last 24h", runs24, "Recorded runs and probes"),
          tile("Failed, last 24h", failed24, failed24 ? "Select a job for its runs" : "Nothing failed", { alert: failed24 > 0 }),
          tile("Next up", upcoming ? until(upcoming.next_run_at) : "–", upcoming ? upcoming.name : "Nothing scheduled")),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "Runs"), el("span", { class: "muted small" }, "Each mark is one run · jobs that run every few minutes are in the table only")),
          el("div", { id: "jobs-lanes" })),
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "All jobs"), el("span", { class: "muted small" }, "Select one for its runs and details")),
          table(["Job", "Category", "Schedule", "Status", "Last run", "Next run", "Runs 24h", "Failed 24h"], ordered.map((j) => ({
            data: j,
            cells: [td("", el("strong", {}, j.name), j.target ? el("span", { class: "muted" }, ` · ${j.target}`) : null), td("nowrap", j.category), td("", j.schedule || "–"),
              el("td", {}, jobChip(j.status)), td("num", j.last_run && j.last_run.started_at ? ago(j.last_run.started_at) : "–"), td("num", j.enabled ? until(j.next_run_at) : "–"),
              td("num", j.runs_24h === null || j.runs_24h === undefined ? "–" : String(j.runs_24h)), td("num", String(j.failures_24h || 0))],
          })), { onRow: (j) => openJob(j), label: "Scheduled jobs" })));
      const seenLane = {};
      const laneName = (id) => {
        const j = byId[id];
        if (!j) return id;
        if (j.source !== "scheduled") return j.name;
        // The server first: if the label has to be cut, it's the operation that goes.
        const ops = (j.details || {}).operations || [];
        const what = ops.length > 1 ? "stats + rebuilds" : ops[0] === "rebuild_index" ? "rebuilds" : "stats";
        const name = `${(j.details || {}).server || "schedule"} · ${what}`;
        seenLane[name] = (seenLane[name] || 0) + 1;
        return seenLane[name] > 1 ? `${name} #${seenLane[name]}` : name;
      };
      swimlanes($("jobs-lanes"), {
        start: d.start, end: d.end, label: "Job runs over time",
        rows: laneIds.map((id) => [id, laneName(id)]),
        items: d.timeline.map((r) => ({
          row: r.job_id, start: r.started_at, end: r.finished_at || (r.status === "running" ? null : r.started_at),
          color: RUN_COLOR[r.status] || "var(--muted)", aria: `${r.name}${r.target ? ` on ${r.target}` : ""}: ${r.status}`, data: r,
        })),
        legendEntries: [["OK", RUN_COLOR.succeeded], ["Failed", RUN_COLOR.failed], ["Running", RUN_COLOR.running], ["Skipped", RUN_COLOR.skipped]],
        emptyText: `No runs recorded in the last ${range === "7d" ? "7 days" : "24 hours"}.`,
        tooltip: (r) => [`${r.name}${r.target ? ` · ${r.target}` : ""}`, [
          [(JOB_STATUS[r.status] || [words(r.status)])[0], "Status", RUN_COLOR[r.status] || null],
          [stamp(r.started_at), "Started", null],
          [took(r.duration_ms), "Took", null],
          r.detail ? [r.detail, "", null] : null,
        ].filter(Boolean)],
        onOpen: (r) => { if (byId[r.job_id]) openJob(byId[r.job_id]); },
      });
    },
  };

  // Playbooks: what Numi checks for each known scenario (read only).
  PAGES.playbooks = {
    title: "Playbooks", refresh: 0,
    async render(root) {
      const d = await api("playbooks");
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Playbooks"), el("p", {}, "The fixed checks Numi runs first for each known scenario, before the AI reasons about the results."))),
        el("div", { class: "cards" }, d.playbooks.map((p) => el("section", { class: "panel" },
          el("h2", {}, p.name), el("p", { class: "muted small" }, p.description),
          el("div", { class: "filters" }, p.triggers.slice(0, 12).map((t) => el("span", { class: "badge" }, t)), p.triggers.length > 12 ? el("span", { class: "muted small" }, `+${p.triggers.length - 12} more`) : null),
          el("ol", {}, p.steps.map((s) => el("li", {}, el("strong", {}, tool(s.tool_id)), el("span", { class: "muted" }, ` — ${s.purpose}`))))))));
    },
  };

  // Policies: what is allowed, what needs approval, and what Numi may do itself.
  PAGES.policies = {
    title: "Policies", refresh: 0,
    async render(root, params) {
      const d = await api("policies");
      const envs = Object.keys(d.environments);
      const env = envs.includes(params.env) ? params.env : envs.includes("production") ? "production" : envs[0];
      const roles = [...new Set(Object.values(d.environments[env]).flatMap((r) => Object.keys(r)))];
      const tools = Object.keys(d.environments[env]).sort((a, b) => (Number(a.startsWith("database.get")) - Number(b.startsWith("database.get"))) || a.localeCompare(b));
      const LEVELS = ["Never", "Recommend only", "Needs approval", "Numi may act alone"];
      const a = d.autonomy;
      const autonomyTools = a ? [...new Set(Object.values(a.levels).flatMap((l) => Object.keys(l)))] : [];
      replace(root,
        el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Policies"), el("p", {}, "The rules the Gateway enforces, as loaded at its last start. They are changed in config/policy.yaml and config/autonomy.yaml."))),
        a ? el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "What Numi may do on its own"), el("span", { class: "right" }, a.enabled ? chip(`On · up to level ${a.max_level}`, "var(--good)", "circle") : chip("Off · recommend only", "var(--critical)", "square"))),
          table(["Action", ...Object.keys(a.levels).map((e) => ENVS[e] || e)], autonomyTools.map((t) => ({ cells: [el("td", {}, el("strong", {}, tool(t))), ...Object.keys(a.levels).map((e) => { const lvl = a.levels[e][t] ?? 0; return td("nowrap", `${lvl} · ${LEVELS[Math.min(lvl, 3)]}`); })] })), { label: "Autonomy levels" }),
          el("p", { class: "muted small" }, `Limits: ${a.limits.max_actions_per_server_per_hour} unattended actions per server per hour; the breaker opens after ${a.limits.breaker_failure_threshold} unresolved outcomes, for ${a.limits.breaker_open_minutes} minutes.`)) : null,
        el("section", { class: "panel" },
          el("div", { class: "panel-head" }, el("h2", {}, "What each DBA role may do"), el("span", { class: "muted small" }, `Anything not listed: ${words(d.default_decision)}`)),
          el("div", { class: "tabs" }, seg(envs.map((e) => [e, ENVS[e] || e]), env, (v) => go("policies", { env: v }), "Environment")),
          el("div", { class: "matrix" }, table(["Tool", ...roles.map((r) => r.replace(/_/g, " "))], tools.map((t) => ({ cells: [el("td", {}, tool(t)), ...roles.map((r) => el("td", { class: "decision" }, policyChip(d.environments[env][t][r])))] })), { label: `Policy for ${env}` })),
          (d.change_ticket_required[env] || []).length ? el("p", { class: "small" }, el("strong", {}, "Needs a change ticket here: "), d.change_ticket_required[env].map(tool).join(", ")) : null,
          d.dual_approval_required.length ? el("p", { class: "small" }, el("strong", {}, "Always needs two approvers: "), d.dual_approval_required.map(tool).join(", ")) : null));
    },
  };

  // --- chrome: nav, environment, search, indicators ------------------------------------------------------
  const NAV = [["overview", "Overview", "◫"], ["incidents", "Incidents", "△"], ["investigations", "Investigations", "⌕"], ["servers", "Servers & databases", "▤"], ["audit", "Audit", "☰"], ["approvals", "Approvals", "✓"], ["report", "Report card", "★"], ["jobs", "Jobs", "⏱"], ["playbooks", "Playbooks", "❏"], ["policies", "Policies", "§"]];
  const counts = {};
  function renderNav() {
    replace($("nav"), NAV.map(([key, label, glyph]) => el("li", {}, el("a", { href: `#/${key === "overview" ? "" : key}`, "aria-current": state.page === key ? "page" : null, onclick: () => toggleMenu(false) },
      el("span", { "aria-hidden": "true" }, glyph), label, counts[key] ? el("span", { class: "count", "aria-label": `${counts[key]} open` }, String(counts[key])) : null))));
  }
  function updateChrome(d) {
    const a = d.autonomy;
    const node = $("autonomy");
    if (!a || !a.configured) replace(node, icon("ring", "var(--muted)"), "Autonomy not configured");
    else if (!a.enabled) replace(node, icon("square", "var(--critical)"), "Autonomy off");
    else if ((a.breakers_open || []).length) replace(node, icon("triangle", "var(--warning)"), `Breaker open: ${a.breakers_open.join(", ")}`);
    else replace(node, icon("circle", "var(--good)"), `Autonomy on · level ≤${a.max_level}`);
    counts.incidents = d.summary.open_incidents;
    counts.approvals = d.summary.awaiting_approval;
    renderNav();
  }
  function setEnv(value) {
    state.env = value || "";
    store("numi-env", value || null);
    $("environment").value = state.env;
    renderPage(true);
  }
  function toggleMenu(open) {
    $("sidebar").classList.toggle("open", open);
    $("menu").setAttribute("aria-expanded", open ? "true" : "false");
  }
  function wireSearch() {
    const input = $("search");
    const box = $("search-results");
    let timer = null;
    input.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const q = input.value.trim();
        if (q.length < 2) { box.hidden = true; return; }
        try {
          const r = await api("search", { q });
          const groups = [
            ["Servers", r.servers.map((s) => [`${s.server_id} · ${ENVS[s.environment] || s.environment}`, () => go("servers", {})])],
            ["Databases", r.databases.map((d) => [`${d.database} on ${d.server_id}`, () => go("servers", {})])],
            ["Incidents", r.incidents.map((i) => [`${i.title || i.incident_id} · ${i.server_id}`, () => openIncident(i.incident_id)])],
            ["Audit", r.audit.map((a) => [`${tool(a.tool_id) || words(a.event_type)} · ${a.server_id || ""} · ${ago(a.at)}`, () => openAuditEvent(a.audit_event_id)])],
          ].filter(([, items]) => items.length);
          replace(box, groups.length
            ? groups.map(([name, items]) => [el("div", { class: "group" }, name), items.map(([label, action]) => el("button", { type: "button", onclick: () => { box.hidden = true; input.value = ""; action(); } }, label))])
            : el("p", { class: "empty" }, "Nothing found."));
          box.hidden = false;
        } catch (error) {
          replace(box, el("p", { class: "empty" }, `Search failed (${error.message}).`));
          box.hidden = false;
        }
      }, 250);
    });
    input.addEventListener("keydown", (e) => { if (e.key === "Escape") { box.hidden = true; input.blur(); } });
    document.addEventListener("click", (e) => { if (!box.contains(e.target) && e.target !== input) box.hidden = true; });
  }

  // --- routing ----------------------------------------------------------------------------------------------
  function parseHash() {
    const raw = location.hash.replace(/^#\/?/, "");
    const [path, query] = raw.split("?");
    const page = PAGES[path] ? path : "overview";
    return { page, params: Object.fromEntries(new URLSearchParams(query || "")) };
  }
  function go(page, params = {}) {
    const kept = Object.entries(params).filter(([k, v]) => v !== "" && v !== null && v !== undefined && v !== false && !(k === "page" && Number(v) === 1));
    const query = new URLSearchParams(kept).toString();
    const hash = `#/${page === "overview" ? "" : page}${query ? `?${query}` : ""}`;
    if (location.hash === hash || (!location.hash && hash === "#/")) renderPage(true);
    else location.hash = hash;
  }
  const typing = () => { const a = document.activeElement; return a && $("page").contains(a) && ["INPUT", "SELECT", "TEXTAREA"].includes(a.tagName); };
  async function renderPage(first) {
    const { page, params } = parseHash();
    // Each render is numbered: one overtaken by a newer render (a quick
    // click to another page while this one loaded) must not leave its page
    // on screen. Found live: the overview drawn under #/incidents.
    const seq = ++state.seq;
    const changedPage = state.page !== page;
    if (changedPage) { state.page = page; renderNav(); }
    if (changedPage || first) state.drawn = {}; // a rebuilt page starts with nothing drawn
    const def = PAGES[page];
    document.title = `${def.title} · Numi`;
    const root = $("page");
    if (changedPage) replace(root, el("p", { class: "muted" }, "Loading…"));
    else root.classList.add("refetching");
    try {
      await def.render(root, params, changedPage || first);
      if (seq === state.seq) {
        clearError();
        $("updated").textContent = `Updated ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`;
      }
    } catch (error) {
      if (seq === state.seq) {
        if (changedPage) replace(root, el("p", {}, `Couldn't load this page (${error.message}).`));
        showError(error);
      }
    } finally {
      if (seq === state.seq) root.classList.remove("refetching");
    }
    if (seq !== state.seq) {
      // Overtaken. If the newer render already finished, this one just drew
      // over it: draw the current page again. Otherwise the newer one will.
      if (state.finished === state.seq) renderPage(true);
      return;
    }
    state.finished = seq;
    clearInterval(state.timer);
    if (def.refresh) state.timer = setInterval(() => { if (!document.hidden && $("drawer").hidden && !typing()) renderPage(false); }, def.refresh);
  }
  async function refreshChrome() {
    if (state.page === "overview") return; // the overview keeps these current itself
    try { updateChrome(await api("overview", { environment: state.env })); } catch { /* the page shows its own errors */ }
  }

  // --- theme ----------------------------------------------------------------------------------------------
  function applyTheme(theme) { if (theme) document.documentElement.setAttribute("data-theme", theme); else document.documentElement.removeAttribute("data-theme"); }
  function toggleTheme() {
    const dark = document.documentElement.getAttribute("data-theme") === "dark" || (!document.documentElement.getAttribute("data-theme") && window.matchMedia("(prefers-color-scheme: dark)").matches);
    const next = dark ? "light" : "dark";
    applyTheme(next);
    store("numi-theme", next);
  }

  // --- boot ---------------------------------------------------------------------------------------------------
  document.addEventListener("DOMContentLoaded", async () => {
    applyTheme(stored("numi-theme"));
    $("environment").value = state.env;
    $("environment").addEventListener("change", (e) => setEnv(e.target.value));
    $("theme").addEventListener("click", toggleTheme);
    $("menu").addEventListener("click", () => toggleMenu(!$("sidebar").classList.contains("open")));
    $("drawer-close").addEventListener("click", closeDrawer);
    $("scrim").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("drawer").hidden) closeDrawer(); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden && !typing()) renderPage(false); });
    window.addEventListener("hashchange", () => renderPage(true));
    let resizeTimer = null;
    window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { if (state.page === "overview") renderPage(false); }, 250); });
    wireSearch();
    try {
      // Each server keeps one color whatever the filters: slots in fixed order.
      const all = await api("servers");
      all.servers.map((s) => s.server_id).sort().slice(0, 8).forEach((id, i) => { state.colors[id] = `var(--s${i + 1})`; });
    } catch { /* charts fall back to the first slot */ }
    renderPage(true);
    refreshChrome(); // the autonomy pill and nav counts, on pages other than the overview
    setInterval(refreshChrome, 30000);
  });
})();
