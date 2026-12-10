/* Agent monitoring tab: cost over time (stacked by agent), runtime per email and the calls through the broker.
   Everything comes from the one log, trace.jsonl (GET /api/trace). Cost is tokens times the prices on the Setup tab,
   worked out here. Charts are plain SVG; the time slot size and the y-axis follow the data. */
(() => {
  "use strict";

  const SERIES = [
    { key: "identify", name: "Agent 1: identify", cls: "s1", varName: "--series-1" },
    { key: "write",    name: "Agent 2: write",    cls: "s2", varName: "--series-2" },
  ];
  const OTHER = { key: "other", name: "Other steps (local)", cls: "s3", varName: "--series-rest" };
  const SLOTS = [10, 30, 60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 86400, 7 * 86400]; // seconds
  const MAX_COLUMNS = 30, MAX_EMAILS = 120, H = 260, M = { l: 58, r: 12, t: 14, b: 30 }, GAP = 2, R = 4;
  const SVGNS = "http://www.w3.org/2000/svg";

  let records = [];     // one per LLM call: {at, run, agent, model, input_tokens, output_tokens, seconds, billing, cost}
  let calls = [];       // every LLM and MCP call the sandbox asked for, allowed or blocked
  let wall = new Map(); // run -> seconds from start to draft
  let pending = false;
  let filter = "all";
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const emailOf = (run) => { const e = window.emailOfRun?.(run); return e ? `${e.from_name || e.from_addr}: ${e.subject}` : `run ${String(run).slice(0, 6)}`; };

  function digest(lines, prices) {
    const cost = (x) => x.billing === "chatgpt_plan" ? 0
      : ((x.input_tokens || 0) * (prices.price_in || 0) + (x.output_tokens || 0) * (prices.price_out || 0)) / 1e6;
    records = lines.filter((x) => x.kind === "llm").map((x) => ({
      at: x.ts, run: x.trace, agent: x.by, model: x.model || "", input_tokens: x.input_tokens || 0,
      output_tokens: x.output_tokens || 0, seconds: x.seconds || 0, billing: x.billing, cost: cost(x) }));
    wall = new Map(lines.filter((x) => x.kind === "run" && x.name === "start").map((x) => [x.trace, x.seconds || 0]));
    calls = lines.filter((x) => x.kind === "llm" || x.kind === "mcp" || x.kind === "refused").map((x) => {
      const cut = String(x.name).lastIndexOf(":");
      return { at: x.ts, run: x.trace, agent: x.by, allowed: !!x.ok, reason: x.why || "",
               target: cut > 0 ? x.name.slice(0, cut) : x.name, tool: cut > 0 ? x.name.slice(cut + 1) : "" };
    });
  }

  const $ = (s) => document.querySelector(s);
  const parse = (iso) => new Date(iso.replace(" ", "T"));
  const fmtInt = (n) => Math.round(n).toLocaleString();
  const fmtCost = (v) => "$" + (v === 0 ? "0" : v < 0.01 ? v.toFixed(4) : v < 1 ? v.toFixed(3) : v.toFixed(2));
  const fmtSec = (v) => (v < 10 ? v.toFixed(1) : Math.round(v).toString()) + " s";
  const slotName = (s) => s < 60 ? `${s} seconds` : s < 3600 ? `${s / 60} minute${s === 60 ? "" : "s"}` : s < 86400 ? `${s / 3600} hour${s === 3600 ? "" : "s"}` : s === 86400 ? "day" : "week";
  const isVisible = () => !$("#page-monitor").hidden;

  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
    return 10 * p;
  }

  function el(tag, attrs = {}, parent) {
    const n = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (parent) parent.appendChild(n);
    return n;
  }

  // Column with a 4px rounded top (data end) and a square base.
  function topRounded(x, y, w, h) {
    const r = Math.min(R, w / 2, h);
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }

  function legend(target, items) {
    const box = document.querySelector(`[data-legend="${target}"]`);
    box.replaceChildren(...items.map((s) => {
      const span = document.createElement("span");
      const i = document.createElement("i");
      i.style.background = `var(${s.varName})`;
      span.append(i, document.createTextNode(s.name));
      return span;
    }));
  }

  // ---------------------------------------------------------------- tooltip
  function tooltip(chart) {
    let tip = chart.querySelector(".tip");
    if (!tip) { tip = document.createElement("div"); tip.className = "tip"; tip.hidden = true; chart.appendChild(tip); }
    return tip;
  }
  function showTip(chart, x, title, rows, total) {
    const tip = tooltip(chart);
    const t = document.createElement("div"); t.className = "tip-title"; t.textContent = title;
    const kids = [t];
    rows.forEach((r) => {
      const row = document.createElement("div"); row.className = "tip-row";
      const i = document.createElement("i"); i.style.background = `var(${r.varName})`;
      const b = document.createElement("b"); b.textContent = r.value;
      const sp = document.createElement("span"); sp.textContent = r.name;
      row.append(i, b, sp);
      kids.push(row);
    });
    if (total) {
      const tt = document.createElement("div"); tt.className = "tip-total";
      const a = document.createElement("span"); a.textContent = "Total";
      const b = document.createElement("b"); b.textContent = total;
      tt.append(a, b); kids.push(tt);
    }
    tip.replaceChildren(...kids);
    tip.hidden = false;
    const w = chart.clientWidth, tw = tip.offsetWidth;
    tip.style.left = Math.max(8, Math.min(w - tw - 8, x - tw / 2)) + "px";
    tip.style.top = "6px";
  }
  const hideTip = (chart) => { tooltip(chart).hidden = true; };

  // ---------------------------------------------------------------- generic stacked-column chart
  function stacked(chart, columns, series, opts) {
    chart.replaceChildren();
    const W = Math.max(320, chart.clientWidth - 32);
    if (!columns.length) {
      const d = document.createElement("div"); d.className = "empty-chart";
      d.textContent = "No runs logged yet. Send test emails on the Emails tab and this fills in as the agents work.";
      chart.appendChild(d); return;
    }
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.aria }, chart);
    const pw = W - M.l - M.r, ph = H - M.t - M.b;
    const max = niceMax(Math.max(...columns.map((c) => c.values.reduce((a, b) => a + b, 0))));
    const y = (v) => M.t + ph - (v / max) * ph;

    // grid + y ticks
    const grid = el("g", { class: "grid" }, svg), axis = el("g", { class: "axis" }, svg);
    for (let i = 0; i <= 4; i++) {
      const v = (max / 4) * i, yy = Math.round(y(v)) + 0.5;
      el("line", { x1: M.l, x2: W - M.r, y1: yy, y2: yy }, grid);
      el("text", { x: M.l - 8, y: yy + 4, "text-anchor": "end" }, axis).textContent = opts.fmtTick(v);
    }

    const slot = pw / columns.length;
    const bw = Math.max(2, Math.min(24, slot * 0.62));
    const labelEvery = Math.max(1, Math.ceil(columns.length / Math.max(2, Math.floor(pw / 78))));

    columns.forEach((c, i) => {
      const cx = M.l + slot * i + slot / 2, x = cx - bw / 2;
      const g = el("g", { class: "col", tabindex: "0" }, svg);
      el("rect", { class: "hit", x: M.l + slot * i, y: M.t, width: slot, height: ph }, g);
      let base = y(0);
      const parts = c.values.map((v, k) => ({ v, k })).filter((p) => (p.v / max) * ph >= 1.5); // slivers live in the tooltip
      parts.forEach((p, n) => {
        const h = Math.max(1, (p.v / max) * ph - (n > 0 ? GAP : 0));
        const top = base - (n > 0 ? GAP : 0) - h;
        const isTop = n === parts.length - 1;
        if (isTop) el("path", { class: `seg ${series[p.k].cls}`, d: topRounded(x, top, bw, h) }, g);
        else el("rect", { class: `seg ${series[p.k].cls}`, x, y: top, width: bw, height: h }, g);
        base = top;
      });
      if (i % labelEvery === 0 || i === columns.length - 1 && columns.length <= 12) {
        el("text", { x: cx, y: H - 10, "text-anchor": "middle" }, axis).textContent = c.label;
      }
      const show = () => showTip(chart, cx + 16, c.title,
        series.map((s, k) => ({ name: s.name, varName: s.varName, value: opts.fmtValue(c.values[k] || 0) })),
        opts.fmtValue(c.values.reduce((a, b) => a + b, 0)));
      g.addEventListener("pointerenter", show);
      g.addEventListener("focus", show);
      g.addEventListener("pointerleave", () => hideTip(chart));
      g.addEventListener("blur", () => hideTip(chart));
      g.setAttribute("aria-label", `${c.title}: ${series.map((s, k) => `${s.name} ${opts.fmtValue(c.values[k] || 0)}`).join(", ")}`);
    });
    // baseline
    el("line", { x1: M.l, x2: W - M.r, y1: Math.round(y(0)) + 0.5, y2: Math.round(y(0)) + 0.5, stroke: "var(--border-strong)", "stroke-width": 1 }, svg);
  }

  // ---------------------------------------------------------------- the two charts
  function costChart() {
    const chart = $("#costChart");
    legend("cost", SERIES);
    if (!records.length) return stacked(chart, [], SERIES, {});
    const times = records.map((r) => parse(r.at).getTime() / 1000);
    const t0 = Math.min(...times), t1 = Math.max(...times);
    const tz = new Date().getTimezoneOffset() * 60;
    const size = SLOTS.find((s) => Math.floor((t1 - tz) / s) - Math.floor((t0 - tz) / s) + 1 <= MAX_COLUMNS) || SLOTS[SLOTS.length - 1];
    const first = Math.floor((t0 - tz) / size), last = Math.floor((t1 - tz) / size);
    const multiDay = new Date(t0 * 1000).toDateString() !== new Date(t1 * 1000).toDateString();
    const fmt = (sec) => {
      const d = new Date(sec * 1000);
      const day = d.toLocaleDateString(undefined, { day: "numeric", month: "short" });
      const time = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hourCycle: "h23", ...(size < 60 ? { second: "2-digit" } : {}) });
      return size >= 86400 ? day : multiDay ? `${day} ${time}` : time;
    };
    const cols = [];
    for (let b = first; b <= last; b++) {
      const start = b * size + tz;
      cols.push({ start, values: SERIES.map(() => 0), label: fmt(start), title: `${fmt(start)} to ${fmt(start + size)}` });
    }
    records.forEach((r, i) => {
      const col = cols[Math.floor((times[i] - tz) / size) - first];
      const k = SERIES.findIndex((s) => s.key === r.agent);
      if (col && k >= 0) col.values[k] += r.cost;
    });
    $("#costSub").textContent = `US$ per ${slotName(size)}, stacked by agent. The time slot widens as the log grows.`;
    stacked(chart, cols, SERIES, { aria: "Cost over time, stacked by agent", fmtTick: fmtCost, fmtValue: fmtCost });
  }

  function byEmail() {
    const map = new Map();
    records.forEach((r) => {
      if (!map.has(r.run)) map.set(r.run, { run: r.run, at: r.at, wall: wall.get(r.run) || 0, agents: {} });
      const e = map.get(r.run);
      e.agents[r.agent] = (e.agents[r.agent] || 0) + (r.seconds || 0);
    });
    return [...map.values()];
  }

  function runtimeChart(emails) {
    const chart = $("#runtimeChart");
    const series = [...SERIES, OTHER];
    legend("runtime", series);
    const shown = emails.slice(-MAX_EMAILS);
    const offset = emails.length - shown.length;
    const cols = shown.map((e, i) => {
      const a = SERIES.map((s) => e.agents[s.key] || 0);
      const rest = Math.max(0, e.wall - a.reduce((x, y) => x + y, 0));
      return { values: [...a, rest], label: `#${offset + i + 1}`, title: `#${offset + i + 1} · ${emailOf(e.run)}` };
    });
    stacked(chart, cols, series, { aria: "Runtime per email, split by agent", fmtTick: fmtSec, fmtValue: fmtSec });
  }

  function table(emails) {
    const t = $("#agentTable");
    const totalCost = records.reduce((a, r) => a + r.cost, 0);
    const head = ["Agent", "Model", "Runs", "Input tokens", "Output tokens", "Cost", "Share of cost", "Average time"];
    const rows = SERIES.map((s) => {
      const rs = records.filter((r) => r.agent === s.key);
      const cost = rs.reduce((a, r) => a + r.cost, 0);
      return { s, cells: [rs[0]?.model || "", fmtInt(rs.length), fmtInt(rs.reduce((a, r) => a + r.input_tokens, 0)),
        fmtInt(rs.reduce((a, r) => a + r.output_tokens, 0)), fmtCost(cost),
        totalCost ? Math.round((cost / totalCost) * 100) + "%" : "–",
        rs.length ? fmtSec(rs.reduce((a, r) => a + r.seconds, 0) / rs.length) : "–"] };
    });
    const thead = document.createElement("thead"), tr = document.createElement("tr");
    head.forEach((h) => { const th = document.createElement("th"); th.textContent = h; tr.appendChild(th); });
    thead.appendChild(tr);
    const tbody = document.createElement("tbody");
    rows.forEach(({ s, cells }) => {
      const r = document.createElement("tr");
      const td = document.createElement("td");
      const key = document.createElement("span"); key.className = "key"; key.style.background = `var(${s.varName})`;
      td.append(key, document.createTextNode(s.name)); r.appendChild(td);
      cells.forEach((c) => { const d = document.createElement("td"); d.textContent = c; r.appendChild(d); });
      tbody.appendChild(r);
    });
    const tfoot = document.createElement("tfoot"), fr = document.createElement("tr");
    ["Both agents", "", fmtInt(records.length), fmtInt(records.reduce((a, r) => a + r.input_tokens, 0)),
     fmtInt(records.reduce((a, r) => a + r.output_tokens, 0)), fmtCost(totalCost), totalCost ? "100%" : "–", ""]
      .forEach((c) => { const d = document.createElement("td"); d.textContent = c; fr.appendChild(d); });
    tfoot.appendChild(fr);
    t.replaceChildren(thead, tbody, tfoot);
  }

  function stats(emails) {
    const cost = records.reduce((a, r) => a + r.cost, 0);
    const tokens = records.reduce((a, r) => a + r.input_tokens + r.output_tokens, 0);
    $("#mCost").textContent = fmtCost(cost);
    const per = SERIES.map((s) => ({ s, c: records.filter((r) => r.agent === s.key).reduce((a, r) => a + r.cost, 0) }));
    const top = per.sort((a, b) => b.c - a.c)[0];
    const onPlan = records.filter((r) => r.billing === "chatgpt_plan").length;
    $("#mCostNote").textContent = (cost ? `${top.s.name} is ${Math.round((top.c / cost) * 100)}% of it` : "across all logged runs")
      + (onPlan ? ` · ${fmtInt(onPlan)} agent run${onPlan === 1 ? "" : "s"} on the ChatGPT plan ($0 API cost)` : "");
    $("#mTokens").textContent = tokens >= 10000 ? (tokens / 1000).toFixed(1) + "K" : fmtInt(tokens);
    $("#mTokensNote").textContent = emails.length ? `about ${fmtInt(tokens / emails.length)} per email` : "input + output";
    $("#mEmails").textContent = fmtInt(emails.length);
    $("#mEmailsNote").textContent = emails.length ? `${fmtCost(cost / emails.length)} each on average` : "with a logged run";
    const walls = emails.map((e) => e.wall).filter((w) => w > 0);
    $("#mRuntime").textContent = walls.length ? fmtSec(walls.reduce((a, b) => a + b, 0) / walls.length) : "0 s";
  }

  // ---------------------------------------------------------------- calls through the broker
  const SHOW = 100;
  function brokerTable() {
    const box = $("#brokerTable");
    const blocked = calls.filter((r) => !r.allowed).length;
    $("#brokerCounts").textContent = calls.length ? `${calls.length.toLocaleString()} calls, ${blocked.toLocaleString()} blocked` : "";
    $("#brokerFilter").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.bf === filter));
    const rows = calls.filter((r) => filter === "all" || (filter === "blocked" ? !r.allowed : r.allowed)).slice(-SHOW).reverse();
    if (!rows.length) {
      box.innerHTML = `<tbody><tr><td class="none">${calls.length ? "No calls match this filter." : "No calls yet. Send test emails and each call the agent asks for shows up here."}</td></tr></tbody>`;
      return;
    }
    box.innerHTML = `<thead><tr><th>Time</th><th>Email</th><th>Step</th><th>Call</th><th>Result</th><th>Why</th></tr></thead><tbody>${rows.map((r) => `
      <tr class="${r.allowed ? "" : "blocked"}">
        <td>${esc((r.at || "").slice(11, 19))}</td>
        <td class="b-email" title="${esc(emailOf(r.run))}">${esc(emailOf(r.run))}</td>
        <td>${esc(r.agent)}</td>
        <td><b>${esc(r.target)}</b>${r.tool ? ` <code>${esc(r.tool)}</code>` : ""}</td>
        <td><span class="badge plain ${r.allowed ? "b-ok" : "b-no"}">${r.allowed ? "✓ Allowed" : "✕ Blocked"}</span></td>
        <td class="b-why">${esc(r.reason)}</td>
      </tr>`).join("")}</tbody>`;
  }
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("#brokerFilter [data-bf]");
    if (b) { filter = b.dataset.bf; brokerTable(); }
  });

  function render() {
    pending = false;
    if (!isVisible()) return;
    brokerTable();
    const emails = byEmail();
    stats(emails);
    costChart();
    runtimeChart(emails);
    table(emails);
  }

  function schedule() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(render);
  }

  window.addEventListener("resize", () => isVisible() && schedule());

  let timer = null;
  window.Monitor = {
    async load() {
      try { const d = await (await fetch("/api/trace")).json(); digest(d.records || [], d.prices || {}); }
      catch { digest([], {}); }
      schedule();
    },
    changed() { clearTimeout(timer); timer = setTimeout(() => window.Monitor.load(), 400); },   // many runs, one reload
    render: schedule,
  };
})();
