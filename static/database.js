/* Database tab: a DBeaver-style, read-only look at the app's SQLite files.
   Left: database > group > table tree. Right: the table diagram (every table, foreign keys solid, soft links dashed),
   or one table's rows, 10 at a time. Plain JavaScript, no libraries. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const NS = "http://www.w3.org/2000/svg";

  const S = { dbs: [], readable: [], only: null, db: null, table: null, view: "diagram", tab: "data", rows: null, zoom: 0, loading: false };
  const GROUP_ORDER = ["emails", "runs", "memory", "state", "app", "other"];
  const GROUP_NOTE = {
    memory: "What the agent has learnt. Only updated from what a person approves or edits.",
    state: "Each email's step-by-step state, saved by LangGraph so a run can pause and carry on.",
  };

  const ICON = {
    db: '<svg viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/></svg>',
    table: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11"/></svg>',
    folder: '<svg viewBox="0 0 24 24"><path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
    brain: '<svg viewBox="0 0 24 24"><path d="M9 4a3 3 0 0 0-3 3v.5A3 3 0 0 0 4 10.3 3 3 0 0 0 5 15a3 3 0 0 0 4 4.5V4z"/><path d="M15 4a3 3 0 0 1 3 3v.5a3 3 0 0 1 2 2.8 3 3 0 0 1-1 4.7 3 3 0 0 1-4 4.5V4z"/></svg>',
    key: "🔑",
  };

  const api = async (url, body) => {
    const r = await fetch(url, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
    return data;
  };
  const curDb = () => S.dbs.find((d) => d.name === S.db);
  const curTable = () => curDb()?.tables.find((t) => t.name === S.table);

  async function load() {
    S.loading = true;
    try {
      const d = await api("/api/db");
      S.dbs = d.databases;
      S.readable = d.agent_readable || [];
      if (!curDb()?.exists) S.db = (S.dbs.find((x) => x.exists && x.tables.length) || S.dbs.find((x) => x.exists) || S.dbs[0])?.name;
      if (S.table && !curTable()) { S.table = null; S.view = "diagram"; }
    } catch (err) {
      $("#dbMain").innerHTML = `<div class="empty"><p>${esc(err.message)}</p></div>`;
    }
    S.loading = false;
    render();
  }

  // ------------------------------------------------------------------ tree
  function renderTree() {
    let html = "";
    for (const d of S.dbs) {
      const on = d.name === S.db;
      html += `<div class="dbt-db ${on ? "on" : ""} ${d.exists ? "" : "missing"}">
        <button class="dbt-row" data-db="${esc(d.name)}">${ICON.db}<span class="dbt-name">${esc(d.label)}</span></button>
        <div class="dbt-file">${esc(d.name)}${d.exists ? ` · ${(d.size / 1024).toFixed(0)} KB` : " · not created yet"}</div>`;
      if (d.exists && on) {
        for (const g of groups(d)) {
          const mem = g.key === "memory" || g.key === "state";
          html += `<div class="dbt-group ${mem ? "mem" : ""}">${mem ? ICON.brain : ICON.folder}<span>${esc(g.label)}</span></div>`;
          for (const t of g.tables) {
            html += `<button class="dbt-row dbt-table ${t.name === S.table ? "on" : ""}" data-table="${esc(t.name)}">
              ${ICON.table}<span class="dbt-name">${esc(t.name)}</span>
              ${S.readable.includes(t.name) ? '<span class="dbt-read" title="Read by the agents (through the Database MCP)" aria-label="read by the agents"></span>' : ""}
              <span class="dbt-count">${t.rows.toLocaleString()}</span></button>`;
          }
        }
        if (!d.tables.length) html += '<div class="dbt-empty">No tables yet.</div>';
      }
      html += "</div>";
    }
    html += `<div class="dbt-foot">
      <p class="hint">Read only: this tab cannot change any data, and API keys are never stored here.</p></div>`;
    $("#dbTree").innerHTML = html;
  }

  function groups(d) {
    const by = new Map();
    for (const t of d.tables) {
      if (!by.has(t.group_key)) by.set(t.group_key, { key: t.group_key, label: t.group, tables: [] });
      by.get(t.group_key).tables.push(t);
    }
    return [...by.values()].sort((a, b) => GROUP_ORDER.indexOf(a.key) - GROUP_ORDER.indexOf(b.key));
  }

  // ------------------------------------------------------------------ main area
  function render() {
    renderTree();
    const d = curDb();
    const bar = $("#dbBar");
    const main = $("#dbMain");
    if (!d) { main.innerHTML = ""; return; }
    const crumbs = [`<button class="crumb" data-crumb="db">${esc(d.label)}</button>`];
    if (S.view === "table" && S.table) crumbs.push(`<span>›</span><b>${esc(S.table)}</b>`);
    bar.innerHTML = `<div class="crumbs">${crumbs.join("")}</div>
      <div class="db-actions">
        ${S.view === "diagram" && d.tables.length ? `
          <div class="seg"><button data-zoom="-1" title="Zoom out">−</button><button data-zoom="0" title="Fit to the window">${S.zoom ? Math.round(S.zoom * 100) + "%" : "Fit"}</button><button data-zoom="1" title="Zoom in">+</button></div>` : ""}
        ${S.view === "table" ? `<div class="seg"><button data-tab="data" class="${S.tab === "data" ? "on" : ""}">Data</button><button data-tab="columns" class="${S.tab === "columns" ? "on" : ""}">Columns</button></div>
          <button class="btn ghost sm" data-crumb="db">Back to diagram</button>` : ""}
        <button class="btn ghost sm" id="dbRefresh" title="Read the files again">Refresh</button>
      </div>`;
    if (!d.exists) {
      main.innerHTML = `<div class="empty"><div class="empty-icon">${ICON.db}</div><h3>${esc(d.name)} is not created yet</h3>
        <p>The app makes it when it starts. Press Refresh.</p></div>`;
      return;
    }
    if (d.error) { main.innerHTML = `<div class="empty"><p>Could not open ${esc(d.name)}: ${esc(d.error)}</p></div>`; return; }
    if (!d.tables.length) { main.innerHTML = '<div class="empty"><p>This database has no tables yet.</p></div>'; return; }
    if (S.view === "table" && curTable()) return renderTable();
    renderDiagram(d);
  }

  // ------------------------------------------------------------------ diagram
  // Tables sit in columns with wide gaps. Every line runs in a lane inside a gap (never under a table):
  // out of a table's side, along its own lane, into the other table's side. Labels of dashed links are listed
  // under the legend instead of on the canvas, so nothing overlaps or runs out of the frame.
  const W = 236, HEAD = 30, ROW = 20, GAP = 112, GAPY = 30, TOP = 8, TITLE = 24, READ = 22, LANE = 13, PAD = 18;
  // Groups that are linked sit next to each other: emails | runs | short-term memory + settings | long-term memory.
  const COLUMNS = [["emails"], ["runs"], ["state", "app"], ["memory"], ["other"]];
  const NOTE_CHARS = 40;                       // about this many characters fit on one note line at W
  const noteH = (key) => (GROUP_NOTE[key] ? Math.ceil(GROUP_NOTE[key].length / NOTE_CHARS) * 14 + 8 : 0);

  function layout(d) {
    const byKey = new Map(groups(d).map((g) => [g.key, g]));
    const pos = new Map();
    const titles = [];
    const cols = [];
    for (const keys of COLUMNS) {
      const gs = keys.map((k) => byKey.get(k)).filter(Boolean);
      if (gs.length) cols.push(gs);
    }
    let height = 0;
    cols.forEach((gs, ci) => {
      let y = TOP;
      for (const g of gs) {
        titles.push({ g, ci, y: y + 14 });
        y += TITLE + noteH(g.key);
        for (const t of g.tables) {
          const readable = S.readable.includes(t.name);
          const h = HEAD + t.columns.length * ROW + 8 + (readable ? READ : 0);
          pos.set(t.name, { y, h, t, col: ci, readable });
          y += h + GAPY;
        }
        y += 14;
      }
      height = Math.max(height, y);
    });
    return { titles, pos, ncols: cols.length, height: height + 8 };
  }

  // Lines: decide each line's side and gap, then give it a lane so no two vertical runs overlap in one gap.
  function routeLinks(d, L) {
    const links = [];
    for (const t of d.tables) for (const f of t.fks) links.push({ a: t.name, ac: f.from, b: f.table, bc: f.to, soft: false });
    for (const s of d.soft_links) links.push({ a: s.table, ac: s.from, b: s.to_table, bc: s.to, soft: true, label: s.label });
    const colY = (p, name) => {
      const i = p.t.columns.findIndex((c) => c.name === name);
      return p.y + HEAD + (i < 0 ? 0 : i) * ROW + ROW / 2 + 2;
    };
    const out = [], far = [];
    for (const k of links) {
      const A = L.pos.get(k.a), B = L.pos.get(k.b);
      if (A && B && Math.abs(A.col - B.col) > 1) far.push(k);   // listed under the legend instead
      if (!A || !B || Math.abs(A.col - B.col) > 1) continue;
      const r = { ...k, A, B, y1: colY(A, k.ac), y2: colY(B, k.bc) };
      if (A.col === B.col) {
        // same column: loop in the gap on the left of the first column, otherwise on the right
        r.gap = A.col === 0 ? 0 : A.col + 1; r.sideA = r.sideB = A.col === 0 ? "left" : "right";
      } else if (B.col > A.col) { r.gap = B.col; r.sideA = "right"; r.sideB = "left"; }
      else { r.gap = A.col; r.sideA = "left"; r.sideB = "right"; }
      out.push(r);
    }
    // gap g sits left of column g (gap 0 = the left margin, gap ncols = the right margin)
    const byGap = new Map();
    for (const r of out) { if (!byGap.has(r.gap)) byGap.set(r.gap, []); byGap.get(r.gap).push(r); }
    const lanesUsed = new Map();
    for (const [g, rs] of byGap) {
      rs.sort((p, q) => Math.abs(p.y2 - p.y1) - Math.abs(q.y2 - q.y1));   // short runs nearest the tables
      const lanes = [];
      for (const r of rs) {
        const lo = Math.min(r.y1, r.y2) - 6, hi = Math.max(r.y1, r.y2) + 6;
        let i = lanes.findIndex((spans) => spans.every(([a, b]) => hi < a || lo > b));
        if (i < 0) { lanes.push([]); i = lanes.length - 1; }
        lanes[i].push([lo, hi]);
        r.lane = i;
      }
      lanesUsed.set(g, lanes.length);
    }
    return { links: out, lanesUsed, far };
  }

  // x of each column, now that we know how many lanes the margins need
  function place(L, R) {
    const left = PAD + (R.lanesUsed.get(0) || 0) * LANE + (R.lanesUsed.get(0) ? 12 : 0);
    const colX = (ci) => left + ci * (W + GAP);
    const right = PAD + (R.lanesUsed.get(L.ncols) || 0) * LANE + (R.lanesUsed.get(L.ncols) ? 12 : 0);
    for (const p of L.pos.values()) p.x = colX(p.col);
    return { colX, width: colX(L.ncols - 1) + W + right };
  }

  function laneX(r, colX) {
    if (r.gap === 0) return colX(0) - 14 - r.lane * LANE;        // left margin, outwards from the first column
    return colX(r.gap - 1) + W + 14 + r.lane * LANE;              // a gap: lanes from its left edge, shortest first
  }

  // orthogonal path with rounded corners: (x1,y1) -> lane x -> (x2,y2)
  function orth(x1, y1, lx, x2, y2) {
    const dy = y2 - y1;
    if (Math.abs(dy) < 1) return `M${x1} ${y1} H${x2}`;
    const r = Math.min(8, Math.abs(dy) / 2, Math.abs(lx - x1), Math.abs(x2 - lx));
    const sy = Math.sign(dy), s1 = Math.sign(lx - x1) || 1, s2 = Math.sign(x2 - lx) || 1;
    return `M${x1} ${y1} H${lx - s1 * r} Q${lx} ${y1} ${lx} ${y1 + sy * r} V${y2 - sy * r} Q${lx} ${y2} ${lx + s2 * r} ${y2} H${x2}`;
  }

  function el(name, attrs = {}, text) {
    const n = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (text != null) n.textContent = text;
    return n;
  }

  function renderDiagram(d) {
    const L = layout(d);
    const R = routeLinks(d, L);
    const P = place(L, R);
    const main = $("#dbMain");
    const softList = R.links.filter((r) => r.soft && r.label).concat(R.far.map((r) => ({ ...r, farAway: true })));
    const anyReadable = [...L.pos.values()].some((p) => p.readable);
    main.innerHTML = `<div class="db-legend muted sm">
        <span><i class="ln solid"></i>foreign key (declared in the database)</span>
        <span><i class="ln dashed"></i>link by matching value (not declared)</span>
        <span>🔑 primary key</span><span><b class="fk">FK</b> points to another table</span>
        ${anyReadable ? '<span><i class="read-dot"></i>read by the agents (through the Database MCP)</span>' : ""}
        <span>Click a table to see its rows</span></div>
      ${softList.length ? `<ul class="db-soft muted sm">${softList.map((r) =>
        `<li><i class="ln ${r.soft ? "dashed" : "solid"}"></i><b>${esc(r.a)}.${esc(r.ac)}</b> → <b>${esc(r.b)}.${esc(r.bc)}</b>: ${esc(r.label || "foreign key")}${r.farAway ? " (the tables are far apart, so no line is drawn)" : ""}</li>`).join("")}</ul>` : ""}
      <div class="db-canvas" id="dbCanvas"></div>`;
    if (!S.zoom) S.zoom = Math.max(0.55, Math.min(1, ($("#dbCanvas").clientWidth - 8) / P.width));
    const zb = $('[data-zoom="0"]'); if (zb) zb.textContent = `${Math.round(S.zoom * 100)}%`;
    const svg = el("svg", { viewBox: `0 0 ${P.width} ${L.height}`, width: Math.round(P.width * S.zoom), height: Math.round(L.height * S.zoom),
                            class: "erd", role: "img", "aria-label": `Diagram of ${d.tables.length} tables and their links` });
    const defs = el("defs");
    defs.innerHTML = `<marker id="erArrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 10 5 0 10z" class="erd-arrow"/></marker>
      <marker id="erArrowHot" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 10 5 0 10z" class="erd-arrow hot"/></marker>`;
    svg.append(defs);

    // group titles and notes, each in its own space above its tables
    for (const { g, ci, y } of L.titles) {
      const x = P.colX(ci);
      const mem = g.key === "memory" || g.key === "state";
      svg.append(el("text", { x, y, class: `erd-group ${mem ? "mem" : ""}` }, g.label.toUpperCase()));
      if (GROUP_NOTE[g.key]) {
        const note = el("foreignObject", { x, y: y + 5, width: W, height: noteH(g.key) });
        note.innerHTML = `<div xmlns="http://www.w3.org/1999/xhtml" class="erd-note">${esc(GROUP_NOTE[g.key])}</div>`;
        svg.append(note);
      }
    }

    const linkLayer = el("g", { class: "erd-links" });
    svg.append(linkLayer);
    for (const r of R.links) {
      const x1 = r.sideA === "right" ? r.A.x + W : r.A.x;
      const x2 = r.sideB === "right" ? r.B.x + W : r.B.x;
      const lx = laneX(r, P.colX);
      const g = el("g", { class: `erd-link ${r.soft ? "soft" : ""}`, "data-a": r.a, "data-b": r.b });
      g.append(el("path", { d: orth(x1, r.y1, lx, x2, r.y2), "marker-end": "url(#erArrow)" }));
      g.append(el("circle", { cx: x1, cy: r.y1, r: 3.2 }));
      const tip = el("title");
      tip.textContent = `${r.a}.${r.ac} → ${r.b}.${r.bc}${r.soft ? ` (${r.label}; matching value, not a declared foreign key)` : ""}`;
      g.append(tip);
      linkLayer.append(g);
    }

    // table boxes (drawn last, so a line end never shows on top of a table)
    for (const [name, p] of L.pos) {
      const g = el("g", { class: `erd-table g-${p.t.group_key}`, "data-table": name, tabindex: 0, role: "button",
                          "aria-label": `${name}, ${p.t.rows} rows${p.readable ? ", read by the agents" : ""}. Open its rows.` });
      g.append(el("rect", { x: p.x, y: p.y, width: W, height: p.h, rx: 8, class: "erd-box" }));
      g.append(el("path", { d: `M${p.x} ${p.y + 8} a8 8 0 0 1 8 -8 h${W - 16} a8 8 0 0 1 8 8 v${HEAD - 8} h${-W} z`, class: "erd-head" }));
      g.append(el("text", { x: p.x + 12, y: p.y + 20, class: "erd-title" }, name));
      g.append(el("text", { x: p.x + W - 10, y: p.y + 20, class: "erd-rows", "text-anchor": "end" },
                  `${p.t.rows.toLocaleString()} row${p.t.rows === 1 ? "" : "s"}`));
      const fkCols = new Set(p.t.fks.map((f) => f.from));
      p.t.columns.forEach((c, i) => {
        const y = p.y + HEAD + i * ROW + ROW / 2 + 6;
        const mark = c.pk ? "🔑" : fkCols.has(c.name) ? "FK" : "";
        if (mark) g.append(el("text", { x: p.x + 10, y, class: mark === "FK" ? "erd-fk" : "erd-pk" }, mark));
        g.append(el("text", { x: p.x + 32, y, class: `erd-col ${c.pk ? "pk" : ""}` }, c.name));
        g.append(el("text", { x: p.x + W - 10, y, class: "erd-type", "text-anchor": "end" }, (c.type || "").toLowerCase()));
      });
      if (p.readable) {
        const yb = p.y + p.h - READ;
        g.append(el("path", { d: `M${p.x} ${yb} h${W} v${READ - 8} a8 8 0 0 1 -8 8 h${-(W - 16)} a8 8 0 0 1 -8 -8 z`, class: "erd-read-bg" }));
        g.append(el("circle", { cx: p.x + 14, cy: yb + READ / 2, r: 3.5, class: "erd-read-dot" }));
        g.append(el("text", { x: p.x + 24, y: yb + READ / 2 + 4, class: "erd-read" }, "Read by the agents (Database MCP)"));
      }
      svg.append(g);
    }
    $("#dbCanvas").append(svg);

    // hover: light up a table's links and neighbours
    $$(".erd-table", svg).forEach((g) => {
      const name = g.dataset.table;
      const on = () => {
        svg.classList.add("focus");
        $$(".erd-link", svg).forEach((l) => {
          const hit = l.dataset.a === name || l.dataset.b === name;
          l.classList.toggle("hot", hit);
          l.querySelector("path").setAttribute("marker-end", hit ? "url(#erArrowHot)" : "url(#erArrow)");
          if (hit) [l.dataset.a, l.dataset.b].forEach((n) => svg.querySelector(`.erd-table[data-table="${CSS.escape(n)}"]`)?.classList.add("hot"));
        });
        g.classList.add("hot");
      };
      const off = () => {
        svg.classList.remove("focus");
        $$(".hot", svg).forEach((n) => n.classList.remove("hot"));
        $$(".erd-link path", svg).forEach((p) => p.setAttribute("marker-end", "url(#erArrow)"));
      };
      g.addEventListener("mouseenter", on); g.addEventListener("mouseleave", off);
      g.addEventListener("focus", on); g.addEventListener("blur", off);
      g.addEventListener("click", () => openTable(name));
      g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openTable(name); } });
    });
  }

  // ------------------------------------------------------------------ one table
  async function openTable(name, only = null) {
    S.table = name; S.view = "table"; S.rows = null; S.only = only; S.tab = "data";
    render();
    await loadRows(0);
  }

  async function loadRows(offset) {
    try {
      const only = S.only ? `&key=${encodeURIComponent(S.only.key)}&id=${encodeURIComponent(S.only.id)}` : "";
      const r = await api(`/api/db/rows?db=${encodeURIComponent(S.db)}&table=${encodeURIComponent(S.table)}&offset=${offset}&limit=10${only}`);
      if (offset && S.rows) { S.rows.rows.push(...r.rows); S.rows.total = r.total; } else S.rows = r;
      renderTable();
    } catch (err) {
      $("#dbMain").innerHTML = `<div class="empty"><p>${esc(err.message)}</p></div>`;
    }
  }

  function renderTable() {
    const t = curTable();
    if (!t) return;
    const main = $("#dbMain");
    const fk = new Map(t.fks.map((f) => [f.from, f]));
    const d = curDb();
    const soft = new Map(d.soft_links.filter((s) => s.table === t.name).map((s) => [s.from, s]));
    const head = `<div class="db-table-head">
        <h2>${esc(t.name)}</h2><span class="badge plain">${esc(t.group)}</span>
        ${S.readable.includes(t.name) ? '<span class="badge plain read-tag">read by the agents (Database MCP)</span>' : ""}
        <span class="muted sm">${t.rows.toLocaleString()} rows · ${t.columns.length} columns</span>
        ${GROUP_NOTE[t.group_key] ? `<p class="muted sm db-note">${esc(GROUP_NOTE[t.group_key])}</p>` : ""}</div>`;
    if (S.tab === "columns") {
      const rows = t.columns.map((c) => {
        const f = fk.get(c.name), s = soft.get(c.name);
        const link = f ? `<button class="link-btn" data-open="${esc(f.table)}">${esc(f.table)}.${esc(f.to)}</button>`
          : s ? `<button class="link-btn" data-open="${esc(s.to_table)}">${esc(s.to_table)}.${esc(s.to)}</button> <span class="muted">(matching value)</span>` : "";
        return `<tr><td>${c.pk ? "🔑 " : ""}<b>${esc(c.name)}</b></td><td>${esc(c.type || "any")}</td><td>${c.notnull || c.pk ? "required" : "optional"}</td><td>${link}</td></tr>`;
      }).join("");
      main.innerHTML = head + `<div class="table-wrap"><table class="data-table db-cols"><thead><tr><th>Column</th><th>Type</th><th>Value</th><th>Points to</th></tr></thead><tbody>${rows}</tbody></table></div>`;
      return;
    }
    if (!S.rows) { main.innerHTML = head + '<div class="empty"><p>Loading rows…</p></div>'; return; }
    const r = S.rows;
    const ths = r.columns.map((c) => `<th><span>${t.columns.find((x) => x.name === c.name)?.pk ? "🔑 " : ""}${fk.has(c.name) ? '<b class="fk">FK</b> ' : ""}${esc(c.name)}</span><small>${esc((c.type || "").toLowerCase())}</small></th>`).join("");
    const trs = r.rows.map((row, ri) => `<tr><td class="rn">${ri + 1}</td>${row.map((v, ci) =>
      `<td class="k-${v.kind}${v.full ? " more" : ""}" ${v.full ? `data-cell="${ri}:${ci}" title="Click to see all of it"` : ""}>${esc(v.text)}</td>`).join("")}</tr>`).join("");
    const more = r.rows.length < r.total
      ? `<button class="btn ghost sm" id="dbMore">Load 10 more</button>` : "";
    const onlyNote = S.only ? `<div class="db-only">Showing the row where <b>${esc(S.only.key)} = ${esc(S.only.id)}</b>, saved for audit.
        <button class="link-btn" data-showall="1">Show all rows</button></div>` : "";
    main.innerHTML = head + onlyNote + (r.total ? `
      <div class="grid-wrap"><table class="db-grid"><thead><tr><th class="rn">#</th>${ths}</tr></thead><tbody>${trs}</tbody></table></div>
      <div class="db-more"><span class="muted sm">Showing ${r.rows.length} of ${r.total.toLocaleString()}</span>${more}</div>
      <div class="cell-view" id="cellView" hidden></div>` : '<div class="empty"><p>This table is empty.</p></div>');
  }

  // ------------------------------------------------------------------ events
  document.addEventListener("click", async (ev) => {
    if (!ev.target.closest("#page-db")) return;
    const b = ev.target.closest("button, td[data-cell]");
    if (!b) return;
    if (b.dataset.db) { S.db = b.dataset.db; S.table = null; S.only = null; S.view = "diagram"; S.zoom = 0; render(); return; }
    if (b.dataset.table && b.classList.contains("dbt-table")) return openTable(b.dataset.table);
    if (b.dataset.open) return openTable(b.dataset.open);
    if (b.dataset.showall) return openTable(S.table);
    if (b.dataset.crumb) { S.view = "diagram"; S.table = null; S.only = null; render(); return; }
    if (b.dataset.tab) { S.tab = b.dataset.tab; render(); return; }
    if (b.dataset.zoom != null) {
      const z = Number(b.dataset.zoom);
      S.zoom = z === 0 ? 0 : Math.min(1.6, Math.max(0.4, +((S.zoom || 1) + z * 0.15).toFixed(2)));
      render(); return;
    }
    if (b.id === "dbRefresh") return load();
    if (b.id === "dbMore") return loadRows(S.rows.rows.length);
    if (b.dataset.cell) {
      const [ri, ci] = b.dataset.cell.split(":").map(Number);
      const v = S.rows.rows[ri][ci];
      const col = S.rows.columns[ci].name;
      const box = $("#cellView");
      box.hidden = false;
      box.innerHTML = `<div class="cell-head"><b>${esc(S.table)}.${esc(col)}</b><span class="muted sm">row ${ri + 1}${v.kind === "json" ? ", decoded from the stored bytes" : ""}</span>
        <button class="btn ghost sm" id="cellClose">Close</button></div><pre>${esc(v.full)}</pre>`;
      box.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return;
    }
    if (b.id === "cellClose") $("#cellView").hidden = true;
  });

  // Tab 1's "Saved for audit" links: open one row of one table
  let pending = null;
  async function openRow(db, table, key, id) {
    pending = { db, table, key, id };
    if (location.hash !== "#db") { location.hash = "#db"; return; }   // the tab change calls render(), which opens it
    await render_();
  }
  async function render_() {
    await load();
    if (!pending) return;
    const { db, table, key, id } = pending;
    pending = null;
    S.db = db;
    if (curDb()?.tables.some((t) => t.name === table)) await openTable(table, { key, id });
  }

  window.Database = { render: () => render_(), openRow };
})();
