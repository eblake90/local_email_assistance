/* Email Assistant front end: plain JavaScript, no libraries, works offline. */
(() => {
  "use strict";

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  let cgPending = false, cgWelcomeKey = null;   // a ChatGPT sign-in is waiting; the welcome line shown this session
  const state = { health: [], emails: new Map(), order: [], activity: [], setup: null, filter: "all", query: "", open: new Set(), mode: "demo",
                  dirty: new Map(), notes: new Map(), reasons: new Map(), rejecting: new Set(), sending: new Set(), edits: new Map(), files: new Map(), unfolded: new Set(), raw: new Map(), meet: new Map(), meetConfirm: new Set(), rewriting: new Set(), rewriteNotes: new Map(), running: false, agent: "", fresh: new Set(), batch: null, runner: { active: 0, waiting: 0, limit: 10 } };

  const PAGES = {
    emails: { title: "Emails", sub: "Watch emails arrive and the agent draft replies. You decide each one: save it to Gmail drafts, or send it. The agent itself can never send." },
    setup:  { title: "Setup", sub: "Connect the LLM and the MCP servers, then test them. For Enron Demo Mode, download the Enron emails or drop an email file instead of using Gmail." },
    monitor: { title: "Agent monitoring", sub: "What each agent costs and how long each email takes, from the run logs." },
    db:     { title: "Database", sub: "Every table in the app's SQLite file and how they link, including the agent's memory. Read only." },
    how:    { title: "How it works", sub: "Every part of the assistant and how they connect. Click a dot to read about it." },
  };

  const STATUS_TEXT = { new: "New", queued: "Queued", working: "Agent working", rewriting: "Rewriting…", awaiting: "Awaiting approval", sent: "Saved to drafts", sent_mail: "Sent", answered_elsewhere: "Answered in Gmail", superseded: "Replaced by a newer email",
                        filed: "Filed", rejected: "Rejected", error: "Problem", connected: "Connected",
                        not_connected: "Not connected", demo: "Demo data", ready: "Ready", loaded: "Loaded", empty: "No file yet" };

  const ICON = {
    check: '<svg viewBox="0 0 24 24"><path d="m5 12 5 5 9-10"/></svg>',
    video: '<svg viewBox="0 0 24 24"><rect x="3" y="6" width="13" height="12" rx="2"/><path d="m16 10 5-3v10l-5-3"/></svg>',
    dot: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/></svg>',
    chev: '<svg viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>',
    cal: '<svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18"/></svg>',
    play: '<svg viewBox="0 0 24 24"><path d="M7 4v16l13-8z"/></svg>',
    stop: '<svg viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>',
    inbox: '<svg viewBox="0 0 24 24"><path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.5 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.5A2 2 0 0 0 16.7 4H7.3a2 2 0 0 0-1.8 1.5z"/></svg>',
    send: '<svg viewBox="0 0 24 24"><path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/></svg>',
    x: '<svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    clip: '<svg viewBox="0 0 24 24"><path d="m21 11-8.6 8.6a5 5 0 0 1-7-7l8.5-8.6a3.3 3.3 0 0 1 4.7 4.7l-8.6 8.6a1.7 1.7 0 0 1-2.3-2.3l7.9-7.9"/></svg>',
    warn: '<svg viewBox="0 0 24 24"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>',
    file: '<svg viewBox="0 0 24 24"><path d="M14 3H6a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8z"/><path d="M14 3v5h5"/></svg>',
    retry: '<svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>',
  };

  const AVATAR_COLOURS = ["#7a6ad8", "#7c3aed", "#2563eb", "#0891b2", "#059669", "#d97706", "#dc2626", "#4f46e5"];
  const avatarColour = (s) => AVATAR_COLOURS[[...String(s)].reduce((a, c) => a + c.charCodeAt(0), 0) % AVATAR_COLOURS.length];
  const initials = (name) => (String(name || "?").replace(/[^A-Za-z ]/g, " ").trim().split(/\s+/).slice(0, 2).map((w) => w[0]).join("") || "?").toUpperCase();
  const timeOf = (iso) => (iso ? iso.slice(11, 16) : "");

  // ------------------------------------------------------------------ API
  async function api(path, body, opts = {}) {
    const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
                                    body: opts.raw ?? JSON.stringify(body || {}) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(data.error || `Request failed (${res.status})`), { status: res.status, data });
    return data;
  }

  function toast(text, bad = false) {
    const t = $("#toast");
    t.textContent = text;
    t.className = "toast show" + (bad ? " bad" : "");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => (t.className = "toast"), 2600);
  }

  // ------------------------------------------------------------------ theme
  function setTheme(mode) {
    document.documentElement.dataset.theme = mode;
    localStorage.setItem("ea-theme", mode);
    $$(".theme-switch button").forEach((b) => b.classList.toggle("on", b.dataset.themeSet === mode));
  }
  $$(".theme-switch button").forEach((b) => b.addEventListener("click", () => setTheme(b.dataset.themeSet)));
  setTheme(document.documentElement.dataset.theme || "system");

  // ------------------------------------------------------------------ tabs
  function showTab() {
    const [tab, sub] = (location.hash || "#emails").slice(1).split("/");
    const name = PAGES[tab] ? tab : "emails";
    $$(".nav-item").forEach((a) => a.classList.toggle("on", a.dataset.tab === name));
    $$(".page").forEach((p) => (p.hidden = p.id !== `page-${name}`));
    $("#pageTitle").textContent = PAGES[name].title;
    $("#pageSub").textContent = PAGES[name].sub;
    $("#searchBox").style.visibility = name === "emails" ? "visible" : "hidden";
    if (name === "how") showHow(sub === "eu" ? "eu" : "map");
    if (name === "emails") showMode(sub === "live" ? "live" : "demo");
    if (name === "monitor") window.Monitor.render();
    if (name === "db") window.Database.render();
  }
  window.addEventListener("hashchange", showTab);

  // How it works has two sub-tabs: the system map (system_map.html) and the EU law check.
  function showHow(sub) {
    $$(".how-tabs button").forEach((b) => {
      b.classList.toggle("on", b.dataset.how === sub);
      b.setAttribute("aria-selected", String(b.dataset.how === sub));
    });
    $("#mapCard").hidden = sub !== "map";
    $("#euPage").hidden = sub !== "eu";
    $("#pageSub").textContent = sub === "eu" ? "Each EU and Malta law requirement the assistant must meet, and whether it meets it today."
      : PAGES.how.sub;
    if (sub === "eu") window.EuLaw.render();
    if (sub === "map" && !$("#mapFrame").src) $("#mapFrame").src = "/how-it-works";
  }
  $$(".how-tabs button").forEach((b) => b.addEventListener("click", () => {
    location.hash = b.dataset.how === "map" ? "#how" : `#how/${b.dataset.how}`;
  }));

  // Emails has two sub-tabs that work alike but never mix: Enron Demo Mode (the held-back 10% played as new mail)
  // and Live Mode (real Gmail). Each card carries mode "demo" or "live".
  const modeOf = (e) => (e.mode === "live" ? "live" : "demo");
  const MODE_SUB = {
    demo: "Enron Demo Mode: emails from the imported Enron file arrive as new mail and the agent drafts replies. You decide each one. The agent itself can never send.",
    live: "Live Mode: your real Gmail. New emails arrive here and the agent drafts replies. You decide each one: save it to Gmail drafts, or send it. The agent itself can never send.",
  };
  function showMode(mode) {
    const changed = state.mode !== mode;
    state.mode = mode;
    $$(".mode-tabs button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === mode);
      b.setAttribute("aria-selected", String(b.dataset.mode === mode));
    });
    $("#testCard").hidden = mode !== "demo";
    $("#liveCard").hidden = mode !== "live";
    $("#pageSub").textContent = MODE_SUB[mode];
    renderLiveCard();
    if (changed) { renderList(); renderActivity(); }
  }
  $$(".mode-tabs button").forEach((b) => b.addEventListener("click", () => {
    location.hash = b.dataset.mode === "live" ? "#emails/live" : "#emails";
  }));
  function liveState() {
    const g = state.setup?.gmail || {};
    return { signed: g.mode === "real", ls: g.live_status || { state: "off" } };
  }
  const LIVE_WORD = { off: "Off", starting: "Starting", live: "Live", error: "Problem" };
  function renderLiveCard() {
    const { signed, ls } = liveState();
    const b = $("#liveModeBadge"), hint = $("#liveModeHint"), go = $("#liveModeGo");
    if (!b) return;
    const on = signed && ls.state === "live";
    b.textContent = !signed ? "Not signed in" : LIVE_WORD[ls.state] || ls.state;
    b.className = "badge " + (on ? "connected" : signed && ls.state === "error" ? "error" : signed && ls.state === "starting" ? "working" : "not_connected");
    hint.textContent = !signed ? "Sign in with Google on the Gmail card in Setup to see your real mail here. Nothing from Enron Demo Mode shows here."
      : on ? `Watching your Gmail. New emails arrive here within seconds.${ls.new_emails ? ` ${ls.new_emails} so far.` : ""}`
      : ls.state === "error" ? `Live mail has a problem: ${ls.detail || "see the Gmail card in Setup"}.`
      : "Signed in with Google. Start live mail on the Gmail card in Setup, and new emails arrive here.";
    go.hidden = on;
  }

  // ------------------------------------------------------------------ emails
  const CLOSED = ["answered_elsewhere", "superseded"];
  const isDone = (e) => ["sent", "sent_mail", "filed", "rejected", ...CLOSED].includes(e.status);
  const EDIT_SEL = "textarea.draft, input.remember-text, input.reject-reason, input.rewrite-note, input.dh-to, input.dh-subject, input.cc-new, input.mt-field, input.att-new";
  const EMAIL_RE = /^[^\s@<>(),;:]+@[^\s@<>(),;:]+\.[^\s@<>(),;:]+$/;

  function visibleEmails() {
    const q = state.query.toLowerCase();
    return state.order.map((id) => state.emails.get(id)).filter((e) => {
      if (modeOf(e) !== state.mode) return false;
      if (state.filter === "awaiting" && e.status !== "awaiting") return false;
      if (state.filter === "done" && !isDone(e)) return false;
      if (!q) return true;
      return [e.from_name, e.from_addr, e.subject, e.body, e.result?.label, e.result?.intent].join(" ").toLowerCase().includes(q);
    });
  }

  function renderCounts() {
    const every = [...state.emails.values()];
    const all = every.filter((e) => modeOf(e) === state.mode);
    const n = (f) => all.filter(f).length;
    const awaiting = n((e) => e.status === "awaiting");
    const total = every.filter((e) => e.status === "awaiting").length;
    for (const [m, id] of [["demo", "#modeCountDemo"], ["live", "#modeCountLive"]]) {
      const k = every.filter((e) => modeOf(e) === m && e.status === "awaiting").length;
      $(id).hidden = !k; $(id).textContent = k;
    }
    $("#kReceived").textContent = all.length;
    const queued = n((e) => e.status === "queued");
    $("#kWorking").textContent = n((e) => e.status === "working" || e.status === "new");
    $("#kWorkingNote").textContent = queued ? `${queued} more waiting in the queue` : "being read and answered";
    $("#kAwaiting").textContent = awaiting;
    $("#kDone").textContent = n(isDone);
    const badge = $("#navAwaiting");
    badge.hidden = !total;
    badge.textContent = total;
    $('#filter [data-f="awaiting"]').innerHTML = `Awaiting approval${awaiting ? `<span class="count">${awaiting}</span>` : ""}`;
    document.title = total ? `(${total}) Email Assistant` : "Email Assistant";
  }

  function emptyState() {
    const hasFile = state.setup?.dataset?.status === "loaded";
    if ([...state.emails.values()].some((e) => modeOf(e) === state.mode)) return `<div class="empty"><p>No emails match this view.</p></div>`;
    if (state.mode === "live") {
      const { signed, ls } = liveState();
      return `<div class="empty">
        <div class="empty-icon">${ICON.inbox}</div>
        <h3>No live emails yet</h3>
        <p>${!signed ? "Live Mode shows your real Gmail. Sign in with Google on the Gmail card in Setup."
          : ls.state === "live" ? "Live mail is on. New emails in your Gmail show up here as they arrive."
          : "You are signed in with Google. Start live mail on the Gmail card in Setup."}</p>
        ${ls.state === "live" && signed ? "" : '<div class="row-btns"><a class="btn primary" href="#setup">Go to Setup</a></div>'}</div>`;
    }
    return `<div class="empty">
      <div class="empty-icon">${ICON.inbox}</div>
      <h3>No emails yet</h3>
      <p>${hasFile ? "Your emails are imported. Send test emails to let the held-back 10% arrive as new mail."
                   : "Import the Enron emails first: Setup has a Download the Enron emails button. Then send test emails here."}</p>
      <div class="row-btns">
        ${hasFile ? `<button class="btn primary" data-act="send" data-n="1">${ICON.play}<span>Send 1 test email</span></button>
        <button class="btn ghost" data-act="send" data-n="50">Stress test: 50</button>`
          : '<button class="btn primary" data-act="to-enron">Go to the Enron download</button>'}
      </div></div>`;
  }
  function toEnron() {
    location.hash = "#setup";
    setTimeout(() => { const box = $("#enronBox"); box?.scrollIntoView({ behavior: "smooth", block: "center" }); $("#enronGo")?.focus(); }, 50);
  }

  function tagsHtml(e) {
    const r = e.result;
    const parts = [];
    if (r?.priority === "high") parts.push('<span class="badge high plain">High priority</span>');
    if (r?.label) parts.push(`<span class="badge plain">${esc(r.label)}</span>`);
    parts.push(`<span class="badge ${e.status}">${STATUS_TEXT[e.status] || e.status}</span>`);
    return parts.join("");
  }

  function stepsHtml(e) {
    const steps = e.steps || [];
    const live = e.status === "working";
    const items = steps.map((s) => `<li>${ICON.check}<span>${esc(s.text)}</span></li>`).join("");
    const pending = live ? `<li class="live">${ICON.dot}<span class="muted">Working…</span></li>` : "";
    return items || pending ? `<ul class="steps">${items}${pending}</ul>` : "";
  }

  // To, CC and Subject of a draft: the person's edits, else what was saved, else what the agent proposed
  function headOf(e) {
    if (state.edits.has(e.id)) return state.edits.get(e.id);
    const d = e.result?.draft || {};
    const pre = (e.result?.cc_suggestions || []).filter((x) => x.prefill).map((x) => x.addr);
    const done = e.reply || {};          // what was finally saved or sent (set by the app after a decision)
    return { to: done.to ?? d.to ?? "", cc: [...(done.cc ?? d.cc ?? pre)], subject: done.subject ?? d.subject ?? "" };
  }
  function editHead(e) {
    if (!state.edits.has(e.id)) state.edits.set(e.id, headOf(e));
    return state.edits.get(e.id);
  }
  function headHtml(e, editable) {
    const h = headOf(e);
    if (!editable) {
      return `<div class="draft-to">To ${esc(h.to)}${h.cc.length ? ` · CC ${esc(h.cc.join(", "))}` : ""} · ${esc(h.subject)}</div>`;
    }
    const sugg = (e.result?.cc_suggestions || []).filter((x) => !x.prefill && !h.cc.includes(x.addr) && x.addr !== h.to);
    const chips = h.cc.map((a) => {
      const why = (e.result?.cc_suggestions || []).find((x) => x.addr === a)?.reason;
      return `<span class="cc-chip" ${why ? `title="${esc(why)}"` : ""}>${esc(a)}<button data-act="cc-remove" data-addr="${esc(a)}" aria-label="Remove ${esc(a)}">${ICON.x}</button></span>`;
    }).join("");
    return `<div class="draft-head">
        <label class="dh-row"><span>To</span><input type="text" class="input dh-to" value="${esc(h.to)}" spellcheck="false"></label>
        <div class="dh-row"><span>CC</span><div class="cc-box">${chips}<input type="text" class="input cc-new" placeholder="${h.cc.length ? "add another" : "add an address"}, then Enter" spellcheck="false"></div></div>
        ${sugg.length ? `<div class="cc-suggest"><span>Suggested CC</span>${sugg.map((x) =>
          `<button class="cc-sug" data-act="cc-add" data-addr="${esc(x.addr)}" title="Add to CC">+ ${esc(x.name || x.addr)}<small>${esc(x.reason || "")}</small></button>`).join("")}</div>` : ""}
        <label class="dh-row"><span>Subject</span><input type="text" class="input dh-subject" value="${esc(h.subject)}"></label>
      </div>`;
  }

  // Attachments: files stay in this page only until the decision is sent, then they are dropped (never stored)
  const MAX_ATTACH = 25 * 1024 * 1024;
  const sizeText = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
  const filesOf = (id) => state.files.get(id) || [];
  function addFiles(id, list) {
    const now = filesOf(id), add = [...list].filter((f) => f.size >= 0);
    const total = [...now, ...add].reduce((a, f) => a + f.size, 0);
    if (total > MAX_ATTACH) { toast(`Attachments can be 25 MB in total; these would be ${sizeText(total)}.`, true); return false; }
    state.files.set(id, [...now, ...add]);
    return true;
  }
  function attachHtml(e) {
    const exp = e.result?.attachment_expected || {};
    const files = filesOf(e.id);
    const warn = exp.needed && !files.length ? `<div class="attach-warn">${ICON.warn}<div>
        <b>This email is expected to have a file attached${exp.what ? ` (${esc(exp.what)})` : ""}.</b>
        Please find it and drag it in here. The file is never saved in our database.
        ${exp.why ? `<small>Why: ${esc(exp.why)}</small>` : ""}</div></div>` : "";
    const chips = files.map((f, i) => `<span class="file-chip">${ICON.clip}<span>${esc(f.name)}</span><small>${sizeText(f.size)}</small>
        <button data-act="file-remove" data-i="${i}" aria-label="Remove ${esc(f.name)}">${ICON.x}</button></span>`).join("");
    return `${warn}<div class="attach-zone${exp.needed && !files.length ? " needed" : ""}" data-drop="1">
        ${chips ? `<div class="file-chips">${chips}</div>` : ""}
        <div class="attach-hint">${ICON.clip}<span>Drag files here or <button class="attach-pick" data-act="pick-file">choose files</button>
          <small>up to 25 MB, attached to this reply only and never stored</small></span></div>
        <input type="file" class="attach-input" multiple hidden></div>`;
  }

  // "Rewrite with a note": the person tells agent 2 what to change; at most MAX_REWRITES (3) times per email.
const rewritesLeft = (e) => (e.rewrites_left ?? 3);
function rewriteRowHtml(e) {
  return `<div class="rewrite-row">
    <label><span>Tell the agent what to change <small>it writes a new version; you still approve it</small></span>
      <input type="text" class="input rewrite-note" maxlength="1000" value="${esc(state.rewriteNotes.get(e.id) || "")}"
        placeholder="e.g. decline politely, suggest next week"></label>
    <div class="decision">
      <button class="btn primary" data-act="rewrite-confirm">${ICON.send}<span>Rewrite</span></button>
      <button class="btn ghost" data-act="rewrite-cancel">Cancel</button>
      <span class="note">${rewritesLeft(e)} rewrite${rewritesLeft(e) === 1 ? "" : "s"} left for this email.</span></div></div>`;
}
function draftVersionsHtml(e) {
  const all = e.drafts || [];
  if (all.length < 2) return "";
  const earlier = all.slice(0, -1).reverse();
  return `<details class="more versions" data-fold="${e.id}:drafts" ${state.unfolded.has(`${e.id}:drafts`) ? "open" : ""}>
    <summary>Earlier drafts (${earlier.length})</summary>${earlier.map((d) => `<div class="version">
      <div class="version-head"><b>Draft ${Number(d.n)}</b> ${d.note ? `· from your note: “${esc(d.note)}”` : "· the agent's first draft"}${d.at ? ` · ${timeOf(d.at)}` : ""}</div>
      <pre class="raw-text">${esc(d.body)}</pre></div>`).join("")}</details>`;
}

// "Meeting found": the invite the agent read from the email. The person checks or fills in the details, then the app
// (never the agent) adds it to the calendar after a confirm.
function plusHour(t) {
  const hit = /^(\d{1,2}):(\d{2})/.exec(t || "");
  if (!hit) return "";
  const h = Number(hit[1]), m = Number(hit[2]);
  const x = Math.min(h * 60 + m + 60, 23 * 60 + 59);
  return `${String(Math.floor(x / 60)).padStart(2, "0")}:${String(x % 60).padStart(2, "0")}`;
}
// Two boxes share this code: "ev" = the meeting the email invites to (result.event, saved on e.calendar),
// "fu" = the free time the agent suggests (result.follow_up, saved on e.follow_up_calendar). Nothing is booked until a click.
const srcOf = (e, kind) => (kind === "fu" ? e.result?.follow_up : e.result?.event);
const doneOf = (e, kind) => (kind === "fu" ? e.follow_up_calendar : e.calendar);
const meetKey = (id, kind) => (kind === "fu" ? `${id}:fu` : id);
function meetOf(e, kind = "ev") {
  const key = meetKey(e.id, kind);
  if (!state.meet.has(key)) {
    const ev = srcOf(e, kind) || {};
    const fu = kind === "fu";
    const start = fu ? clock(ev.start) : ev.start || "", end = fu ? clock(ev.end) : ev.end || "";
    state.meet.set(key, { title: ev.title || "", date: fu ? (ev.start || "").slice(0, 10) : ev.date || "", start,
                          end: end || plusHour(start), location: ev.location || "", online: !!ev.online,
                          attendees: (ev.attendees || []).filter((x) => x.prefill).map((x) => x.addr) });
  }
  return state.meet.get(key);
}
const clock = (t) => (t || "").slice(11, 16);
function calAuditRows(e, kind) {   // calendar_events rows; when both boxes added one, the earlier click got the first row
  const rows = (e.saved_rows || []).filter((x) => x.table === "calendar_events");
  const a = e.calendar, b = e.follow_up_calendar;
  if (!(a && b) || rows.length < 2) return rows;
  const mineFirst = (kind === "fu" ? b : a).added_at <= (kind === "fu" ? a : b).added_at;
  return [rows[mineFirst ? 0 : 1]];
}
function meetingHtml(e, kind = "ev") {
  const ev = srcOf(e, kind);
  if (!ev) return "";
  const fu = kind === "fu";
  const heading = fu ? "Suggested meeting time" : "Meeting found";
  const demo = fu ? (e.result?.event?.mode || state.setup?.calendar?.mode) !== "real" : ev.mode !== "real";
  const auditRows = calAuditRows(e, kind);
  const chips = auditRows.map((x) => `<button class="audit-link" data-audit="${esc(JSON.stringify(x))}" title="Click to open this row in the Database tab.">
      <span class="audit-db">${x.db === "filtered.sqlite" ? "Filtered" : "Raw"}</span>${esc(x.table)} #${esc(String(x.id))}</button>`).join("");
  if (doneOf(e, kind)) {
    const c = doneOf(e, kind);
    return `<div class="meeting added" data-kind="${kind}"><div class="mt-head">${ICON.cal}<b>${heading}</b></div>
      <div class="outcome sent">${c.mode === "demo" ? "Added to the demo calendar (nothing left this computer)" : "Added to Google Calendar"} · ${timeOf(c.added_at)}</div>
      <p class="mt-summary"><b>${esc(c.title)}</b> · ${esc((c.start || "").slice(0, 10))} ${esc(clock(c.start))} to ${esc(clock(c.end))}
        ${c.link && c.mode !== "demo" ? ` · <a href="${esc(c.link)}" target="_blank" rel="noopener">Open in Google Calendar</a>` : ""}</p>
      ${c.meet_link ? `<div class="mt-meet">${ICON.video}<span class="mt-link">${c.mode === "demo" ? esc(c.meet_link)
          : `<a href="${esc(c.meet_link)}" target="_blank" rel="noopener">${esc(c.meet_link)}</a>`}</span>
        ${c.mode === "demo" ? `<span class="badge plain">demo link</span>` : ""}
        <button class="btn ghost sm" data-act="meet-copy" data-link="${esc(c.meet_link)}">Copy</button>
        ${e.status === "awaiting" && e.result?.draft ? `<button class="btn ghost sm" data-act="meet-insert" data-link="${esc(c.meet_link)}">Insert link into the reply</button>` : ""}</div>` : ""}
      ${(c.attendees || []).length ? `<p class="mt-summary">${c.invites_sent ? "Invites emailed to" : c.mode === "demo" ? "Invited (demo, nothing was emailed)" : "Guests"}: ${esc(c.attendees.join(", "))}</p>` : ""}
      ${chips ? `<div class="audit"><span class="audit-title">Saved for audit</span>${chips}</div>` : ""}</div>`;
  }
  const m = meetOf(e, kind);
  const field = (k, label, type, extra = "") => `<label class="mt-f ${m[k] || k === "location" ? "" : "fill"}"><span>${label}</span>
      <input class="input mt-field" data-k="${k}" type="${type}" value="${esc(m[k])}" ${extra} placeholder="${k === "location" ? "optional" : "please fill in"}"></label>`;
  const clash = fu ? "" : (ev.clash || []).map((c) => `${clock(c.start)} to ${clock(c.end)}`).join(", ");
  const missing = !(m.date && m.start && m.end);
  const confirm = state.meetConfirm.has(meetKey(e.id, kind));
  const status = fu ? "You are free then" : ev.checked ? (clash ? "" : "Your calendar is free then") : "Calendar not checked";
  return `<div class="meeting" data-kind="${kind}"><div class="mt-head">${ICON.cal}<b>${heading}</b>
      <span class="muted sm">${status}</span></div>
    ${!fu && ev.time_suggested ? `<p class="mt-why">The email gives no clear time, so the first free time in your calendar is filled in. Change it if needed: nothing is booked unless you click Add to calendar.</p>` : ""}
    ${fu ? `<p class="mt-why">${ev.by_rule ? "This email is about a meeting, so the first free time in your calendar is suggested."
        : "The agent suggested a meeting, so the first free time in your calendar is suggested."}
      Adding it is optional: nothing is booked unless you click Add to calendar.</p>` : ""}
    <div class="mt-grid">${field("title", "Title", "text", 'maxlength="200"')}${field("date", "Date", "date")}
      ${field("start", "Start", "time")}${field("end", "End", "time")}${field("location", "Location", "text", 'maxlength="200"')}</div>
    ${fu || "online" in ev || "attendees" in ev ? guestsHtml(ev, m) : ""}
    ${ev.timezone_note ? `<p class="hint">${esc(ev.timezone_note)}</p>` : ""}
    ${!fu && (!ev.time_known || !ev.start) && missing ? `<p class="mt-warn">${ICON.warn}<span>The email does not give an exact time. Please fill in the empty fields.</span></p>` : ""}
    ${clash ? `<p class="mt-clash">${ICON.warn}<span><b>${ev.start ? "Clashes with" : "Busy that day"}:</b> ${esc(clash)}</span></p>` : ""}
    ${confirm ? `<div class="send-row"><p><b>Add “${esc(m.title || ev.title || "Meeting")}” on ${esc(m.date)}, ${esc(m.start)} to ${esc(m.end)}${m.location ? `, ${esc(m.location)}` : ""}?</b>
        ${m.online ? "With a Google Meet link. " : ""}${demo ? `Demo mode: it goes into the demo calendar${m.attendees.length ? " and no invites are emailed" : ""}, nothing leaves this computer.`
          : `It goes into your Google Calendar straight away${m.attendees.length ? `, and Google emails an invite to ${esc(m.attendees.join(", "))}` : ""}.`}</p>
      <div class="decision"><button class="btn ok" data-act="cal-confirm">${ICON.cal}<span>${demo ? "Add (demo)" : "Add now"}</span></button>
        <button class="btn ghost" data-act="cal-cancel">Cancel</button><span class="note">The app adds it, never the agent.</span></div></div>`
      : `<div class="decision"><button class="btn ghost" data-act="cal-add" ${missing ? "disabled" : ""}>${ICON.cal}<span>Add to calendar</span></button>
        <span class="note">${missing ? "Fill in the day, start and end time first." : "You confirm before anything is added."}</span></div>`}
  </div>`;
}

// Puts a line into a reply above its sign-off ("Best,\nAnna"), or at the end when there is none
function insertLink(text, line) {
  const parts = text.replace(/\s+$/, "").split(/\n\s*\n/);
  const last = parts[parts.length - 1] || "";
  const signOff = parts.length > 1 && last.length <= 60 && last.split("\n").length <= 3;
  if (signOff) parts.splice(parts.length - 1, 0, line); else parts.push(line);
  return parts.join("\n\n");
}

// Who to invite: chips like CC (pre-filled by code, editable), plus a Google Meet tick
function guestsHtml(ev, m) {
  const sugg = (ev.attendees || []).filter((x) => !m.attendees.includes(x.addr));
  const chips = m.attendees.map((a) => {
    const why = (ev.attendees || []).find((x) => x.addr === a)?.reason;
    return `<span class="cc-chip" ${why ? `title="${esc(why)}"` : ""}>${esc(a)}<button data-act="att-remove" data-addr="${esc(a)}" aria-label="Remove ${esc(a)}">${ICON.x}</button></span>`;
  }).join("");
  return `<label class="mt-online"><input type="checkbox" class="mt-online-tick" ${m.online ? "checked" : ""}> Online meeting (Google Meet)
      <span class="muted sm">adds a Meet link to the event</span></label>
    <div class="mt-guests"><span>Invite</span><div class="cc-box">${chips}<input type="text" class="input att-new" placeholder="${m.attendees.length ? "add another" : "add an address"}, then Enter" spellcheck="false"></div></div>
    ${sugg.length ? `<div class="cc-suggest mt-sugg"><span>Suggested</span>${sugg.map((x) =>
      `<button class="cc-sug" data-act="att-add" data-addr="${esc(x.addr)}" title="Invite">+ ${esc(x.name || x.addr)}<small>${esc(x.reason || "")}</small></button>`).join("")}</div>` : ""}`;
}

// A past email as it arrived (real names), for the person only. The row above it keeps the filtered text the agent saw.
function rawFoldHtml(emailId, pastId) {
  const key = `${emailId}:raw:${pastId}`;
  const open = state.unfolded.has(key);
  if (open && !state.raw.has(pastId)) loadRaw(pastId);
  return `<details class="raw-fold" data-fold="${esc(key)}" data-raw="${esc(pastId)}" ${open ? "open" : ""}>
    <summary>See the email as it arrived</summary><div class="raw-body" data-raw-body="${esc(pastId)}">${rawHtml(state.raw.get(pastId))}</div></details>`;
}

function rawHtml(d) {
  if (!d || d.loading) return `<p class="hint">Loading…</p>`;
  if (d.error) return `<p class="hint">${esc(d.error)}</p>`;
  const many = d.emails.length > 1;
  const when = (t) => esc((t || "").replace("T", " ").slice(0, 16));
  const one = (m) => `<div class="raw-mail ${m.matched && many ? "matched" : ""}">
      ${m.matched && many ? `<span class="badge plain raw-tag">The match</span>` : ""}
      <dl class="raw-head"><dt>From</dt><dd>${esc(m.from)}</dd><dt>To</dt><dd>${esc(m.to)}</dd>
        ${m.cc ? `<dt>CC</dt><dd>${esc(m.cc)}</dd>` : ""}<dt>Subject</dt><dd>${esc(m.subject)}</dd><dt>Date</dt><dd>${when(m.received_at)}</dd></dl>
      <pre class="raw-text">${esc(m.body)}${m.cut ? "\n… (cut short here)" : ""}</pre>
      ${m.reply ? `<div class="raw-reply"><b>Reply that was sent</b>${m.reply.sent_at ? ` · ${when(m.reply.sent_at)}` : ""}<pre class="raw-text">${esc(m.reply.body)}</pre></div>` : `<p class="hint">No reply on record.</p>`}
    </div>`;
  return `<p class="hint">As it arrived (the agent saw the filtered version above).${many ? ` The conversation around it, ${d.emails.length} of ${d.thread_size} emails, oldest first.` : ""}</p>${d.emails.map(one).join("")}`;
}

async function loadRaw(pastId) {
  if (state.raw.has(pastId)) return;
  state.raw.set(pastId, { loading: true });
  let d;
  try {
    const res = await fetch(`/api/past/${encodeURIComponent(pastId)}/raw`);
    d = await res.json();
  } catch (err) { d = { error: "Could not load the email." }; }
  if (d.error) state.raw.delete(pastId); else state.raw.set(pastId, d);
  document.querySelectorAll(`[data-raw-body="${CSS.escape(pastId)}"]`).forEach((el) => { el.innerHTML = rawHtml(d); });
}

function agentPaneHtml(e) {
    const r = e.result;
    if (e.status === "error") {
      return `<div class="pane"><div class="pane-title">What the agent did</div>${stepsHtml(e)}
        <p class="body-text" style="color:var(--bad)">The agent could not finish this email. See Agent activity for the reason.</p>
        <div class="decision"><button class="btn ghost" data-act="retry">${ICON.retry}<span>Try again</span></button></div></div>`;
    }
    if (!r) {   // new, queued or still working: no result yet
      const note = e.status === "queued" ? "Waiting for a free agent…" : "The agent is reading this email…";
      return `<div class="pane"><div class="pane-title">What the agent did</div>
        ${stepsHtml(e) || ""}<div class="working-note"><span class="spinner"></span>${note}</div></div>`;
    }
    const facts = [
      `<span class="badge plain">${esc(r.intent)}</span>`,
      `<span class="badge plain ${r.priority}">${esc(r.priority[0].toUpperCase() + r.priority.slice(1))} priority</span>`,
      `<span class="badge plain">Label: ${esc(r.label)}</span>`,
      r.redaction?.on ? `<span class="badge plain connected">Hidden from the LLM: ${Number(r.redaction.items || 0)} personal detail${r.redaction.items === 1 ? "" : "s"}</span>` : "",
      e.redact && (e.redact.on || /Never/.test(e.redact.why)) ? `<span class="badge plain wrap ${e.redact.on ? "connected" : ""}">Hide personal details: ${e.redact.on ? "yes" : "no"}, because ${esc(e.redact.why)}</span>` : "",
    ].join("");
    const sims = (r.similar || []).map((s) => `<div class="sim"><span>${esc(s.subject)}</span>
        <span class="sim-score" title="How close it is (1 = identical)">${Number(s.score).toFixed(2)}</span>
        ${s.reply_snippet ? `<span class="sim-reply">Reply then: ${esc(s.reply_snippet)}</span>` : ""}
        ${s.email_id ? rawFoldHtml(e.id, s.email_id) : ""}</div>`).join("");
    const simBlock = sims ? `<details class="more" data-fold="${e.id}:sims" ${state.unfolded.has(`${e.id}:sims`) ? "open" : ""}><summary>Closest past emails it used (${r.similar.length})</summary><div class="similar">${sims}</div></details>` : "";

    let draftBlock = "";
    if (r.draft) {
      const editable = e.status === "awaiting";
      const value = state.dirty.has(e.id) ? state.dirty.get(e.id) : (e.draft ?? r.draft.body);
      let decision = "";
      if (editable) {
        const rejecting = state.rejecting.has(e.id), sending = state.sending.has(e.id);
        const demo = state.setup?.gmail?.mode !== "real";
        decision = `${attachHtml(e)}<label class="remember">
            <span>Remember about this sender <small>optional, used in future replies to them</small></span>
            <input type="text" class="input remember-text" maxlength="500" value="${esc(state.notes.get(e.id) || "")}"
              placeholder="e.g. likes short, informal replies"></label>
          ${state.rewriting.has(e.id) ? rewriteRowHtml(e) : rejecting ? `<div class="reject-row">
            <label><span>Why reject it? <small>optional, the agent learns from it</small></span>
              <input type="text" class="input reject-reason" maxlength="300" value="${esc(state.reasons.get(e.id) || "")}"
                placeholder="e.g. too formal, wrong meeting date"></label>
            <div class="decision">
              <button class="btn danger solid" data-act="reject-confirm">${ICON.x}<span>Reject draft</span></button>
              <button class="btn ghost" data-act="reject-cancel">Cancel</button>
              <span class="note">Nothing will be saved to Gmail.</span></div></div>` : sending ? `<div class="send-row">
            <p><b>Send this reply to ${esc(headOf(e).to)}${headOf(e).cc.length ? ` (CC ${esc(headOf(e).cc.join(", "))})` : ""} now?</b> ${demo
              ? "Demo mode: no real mailbox is connected, so nothing will leave this computer."
              : "It goes out from your Gmail straight away and cannot be called back."}</p>
            ${e.result?.attachment_expected?.needed && !filesOf(e.id).length
              ? `<p class="send-nofile">${ICON.warn}<b>Send without the attachment?</b> This email is expected to have a file attached, and none has been added.</p>` : ""}
            <div class="decision">
              <button class="btn ok" data-act="send-confirm">${ICON.send}<span>${demo ? "Send (demo)" : "Send now"}</span></button>
              <button class="btn ghost" data-act="send-cancel">Cancel</button>
              <span class="note">The app sends it, never the agent.</span></div></div>` : `<div class="decision">
            <button class="btn ok" data-act="send-mail">${ICON.send}<span>Approve and send</span></button>
            <button class="btn ghost" data-act="approve">Approve and save to drafts</button>
            <button class="btn ghost" data-act="save">Save edits</button>
            ${rewritesLeft(e) > 0 ? `<button class="btn ghost" data-act="rewrite">Rewrite with a note</button>` : ""}
            <button class="btn danger" data-act="reject">${ICON.x}<span>Reject</span></button>
            <span class="note">${e.edited || state.dirty.has(e.id) || state.edits.has(e.id) ? "Edited by you" : "Edit anything above if needed"}</span></div>`}`;
      } else if (e.status === "rewriting") {
        const note = state.rewriteNotes.get(e.id) || (e.drafts || []).slice(-1)[0]?.note || "";
        decision = `<div class="working-note"><span class="spinner"></span>Agent 2 is rewriting the draft${note ? ` from your note: “${esc(note)}”` : ""}…</div>`;
      } else if (e.status === "sent") {
        const via = `Approved. Saved as a draft in ${esc(e.saved_where || "Gmail Drafts")}, ready for you to send from Gmail`;
        decision = `<div class="outcome sent">${via}${e.edited ? " · edited before approval" : ""} · ${timeOf(e.approved_at)}</div>`;
      } else if (e.status === "sent_mail") {
        const demoSend = /demo/i.test(e.sent_where || "");
        decision = `<div class="outcome sent">${demoSend ? "Sent (demo, nothing left this computer)" : `Sent from ${esc(e.sent_where || "Gmail")}`}${e.edited ? " · edited before approval" : ""} · ${timeOf(e.sent_at || e.approved_at)}</div>`;
      } else if (CLOSED.includes(e.status)) {
        const by = e.closed_by || {};
        const what = e.status === "superseded" ? "Replaced by a newer email in this thread. The newer card answers both."
                                               : "Answered in Gmail by a person, so this draft was closed.";
        decision = `<div class="outcome closed">${by.note ? esc(by.note) : what}
          ${by.email_id && state.emails.has(by.email_id) ? `<button class="link-btn" data-goto="${esc(by.email_id)}">Open the newer email</button>` : ""}</div>`;
      } else if (e.status === "rejected") {
        decision = `<div class="outcome rejected">Rejected. Nothing was saved.${e.reason ? ` Reason: ${esc(e.reason)}` : ""}</div>
          ${rewritesLeft(e) > 0 ? (state.rewriting.has(e.id) ? rewriteRowHtml(e)
            : `<div class="decision"><button class="btn ghost" data-act="rewrite">Rewrite with a note</button><span class="note">Reopens it with a new draft.</span></div>`) : ""}`;
      }
      if ((e.saved_rows || []).some((x) => x.table !== "calendar_events") && e.status !== "awaiting") {
        const seen = new Set();
        const rows = e.saved_rows.filter((x) => { const k = `${x.db}|${x.table}|${x.id}`; return x.table !== "calendar_events" && !seen.has(k) && seen.add(k); });
        decision += `<div class="audit"><span class="audit-title">Saved for audit</span>${rows.map((x) =>
          `<button class="audit-link" data-audit="${esc(JSON.stringify(x))}" title="${esc(x.label ? x.label[0].toUpperCase() + x.label.slice(1) : x.table)}. Click to open this row in the Database tab.">
            <span class="audit-db">${x.db === "filtered.sqlite" ? "Filtered" : "Raw"}</span>${esc(x.table)} #${esc(String(x.id).length > 10 ? String(x.id).slice(0, 8) + "…" : x.id)}</button>`).join("")}</div>`;
      }
      if ((e.attachments || []).length && e.status !== "awaiting") {
        decision += `<div class="audit"><span class="audit-title">Attached</span>${e.attachments.map((f) =>
          `<span class="file-chip static">${ICON.clip}<span>${esc(f.name)}</span><small>${sizeText(f.size || 0)}</small></span>`).join("")}
          <span class="muted sm">not stored here</span></div>`;
      }
      if (e.rewrite_error && ["awaiting", "rejected"].includes(e.status)) decision = `<p class="mt-warn">${ICON.warn}<span>The rewrite did not work: ${esc(e.rewrite_error)}</span></p>` + decision;
      if (e.remembered && e.status !== "awaiting") decision += `<div class="outcome remembered">Remembered about this sender: ${esc(e.remembered)}</div>`;
      draftBlock = `<div class="draft-box">
          <div class="pane-title">Draft reply</div>
          ${r.rewritten ? `<div class="rewritten">Draft ${Number(r.rewritten.version)}${r.rewritten.note ? ` · from your note: “${esc(r.rewritten.note)}”` : ""}${rewritesLeft(e) ? ` · ${rewritesLeft(e)} rewrite${rewritesLeft(e) === 1 ? "" : "s"} left` : " · no rewrites left"}</div>` : ""}
          ${headHtml(e, editable)}
          <textarea class="draft" ${editable ? "" : "readonly"} spellcheck="true">${esc(value)}</textarea>
          ${draftVersionsHtml(e)}
          ${decision}</div>`;
    } else {
      draftBlock = `<div class="outcome sent">No reply needed. Filed under ${esc(r.label)}.</div>`;
    }
    const toks = (r.usage?.agents || []).reduce((a, x) => a + (x.input_tokens || 0) + (x.output_tokens || 0), 0);
    const usage = r.usage && r.usage.model ? `<span class="muted sm" style="margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500">${esc(r.usage.model)}${toks ? ` · ${toks.toLocaleString()} tokens` : ""}</span>` : "";

    return `<div class="pane"><div class="pane-title">What the agent did ${usage}</div>
      <div class="summary">${esc(r.summary)}</div>
      <div class="facts">${facts}</div>
      <details class="more" data-fold="${e.id}:steps" ${state.unfolded.has(`${e.id}:steps`) ? "open" : ""}><summary>Steps it took (${(e.steps || []).length})</summary>${stepsHtml(e)}</details>
      ${simBlock}${meetingHtml(e)}${meetingHtml(e, "fu")}${draftBlock}</div>`;
  }

  function emailHtml(e) {
    const open = state.open.has(e.id);
    const snippet = (e.result?.summary || e.body || "").replace(/\s+/g, " ");
    const name = e.from_name || e.from_addr || "Unknown sender";
    return `<div class="email-row" data-toggle>
        <div class="avatar" style="background:${avatarColour(name)}">${esc(initials(name))}</div>
        <div class="email-main">
          <div class="email-top"><span class="email-from">${esc(name)}</span></div>
          <div class="email-subject">${esc(e.subject)}</div>
          <div class="email-snippet">${esc(snippet)}</div>
        </div>
        <div class="email-side"><span class="email-time">${timeOf(e.received)}</span><div class="email-tags">${tagsHtml(e)}</div></div>
        <span class="chev">${ICON.chev}</span>
      </div>
      ${open ? `<div class="email-detail">
        <div class="pane"><div class="pane-title">The email</div>
          <dl class="meta"><dt>From</dt><dd>${esc(name)} &lt;${esc(e.from_addr)}&gt;</dd>
            <dt>To</dt><dd>${esc(e.to)}</dd><dt>Subject</dt><dd>${esc(e.subject)}</dd><dt>Received</dt><dd>${esc(e.received.replace("T", " "))}</dd></dl>
          <p class="body-text">${esc(e.body)}</p></div>
        ${agentPaneHtml(e)}</div>` : ""}`;
  }

  function renderEmail(e, el) {
    el.className = "email" + (CLOSED.includes(e.status) ? " closed" : "") + (state.open.has(e.id) ? " open" : "") + (state.fresh.has(e.id) ? " arrived" : "");
    el.innerHTML = emailHtml(e);
    state.fresh.delete(e.id);
  }

  // The list shows 50 emails a page. The view is held by its first email (the anchor), so new mail arriving at the
  // top never moves the person off what they are reading; a bar offers "Show newest" instead.
  const PAGE = 50;
  const pg = { key: "", off: 0, chosen: 0, anchor: null, pinned: false };
  function goPage(off, pinned = off > 0) {
    Object.assign(pg, { off, chosen: off, anchor: null, pinned });
    renderList();
    $("#emailList").closest(".card").scrollIntoView({ behavior: "smooth", block: "start" });
  }
  function pageSlice(all) {
    const key = `${state.mode}|${state.filter}|${state.query}`;
    if (key !== pg.key) Object.assign(pg, { key, off: 0, chosen: 0, anchor: null, pinned: false });
    if (pg.anchor && (pg.pinned || pg.off > 0)) {
      const i = all.findIndex((e) => e.id === pg.anchor);
      if (i >= 0) pg.off = i;
    }
    pg.off = Math.max(0, Math.min(pg.off, all.length ? all.length - 1 : 0));
    pg.chosen = Math.max(0, Math.min(pg.chosen, pg.off));
    const shown = all.slice(pg.off, pg.off + PAGE);
    pg.anchor = shown[0]?.id || null;
    return shown;
  }
  function pagerHtml(total) {
    const from = pg.off + 1, to = Math.min(pg.off + PAGE, total);
    const pages = Math.ceil(total / PAGE), cur = Math.floor(pg.off / PAGE) + 1;
    const nums = [];
    for (let p = 1; p <= pages; p++) {
      if (p === 1 || p === pages || Math.abs(p - cur) <= 1) nums.push(p);
      else if (nums[nums.length - 1] !== "…") nums.push("…");
    }
    const exact = pg.off % PAGE === 0;
    return `<span class="pager-count">Showing ${from.toLocaleString()}–${to.toLocaleString()} of ${total.toLocaleString()}</span>
      <div class="pager-btns">
        <button class="btn ghost sm" data-page="${Math.max(0, pg.off - PAGE)}" ${pg.off === 0 ? "disabled" : ""}>Previous</button>
        ${nums.map((p) => p === "…" ? `<span class="pager-gap">…</span>`
          : `<button class="btn ghost sm pager-num ${exact && p === cur ? "on" : ""}" data-page="${(p - 1) * PAGE}" ${exact && p === cur ? 'aria-current="page"' : ""}>${p}</button>`).join("")}
        <button class="btn ghost sm" data-page="${pg.off + PAGE}" ${pg.off + PAGE >= total ? "disabled" : ""}>Next</button>
      </div>`;
  }
  $("#pager").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-page]");
    if (b && !b.disabled) goPage(Number(b.dataset.page));
  });
  $("#newerBar").addEventListener("click", (ev) => { if (ev.target.closest("[data-newest]")) goPage(0, false); });

  function renderList() {
    const list = $("#emailList");
    const all = visibleEmails();
    const shown = pageSlice(all);
    const newer = pg.off - pg.chosen;
    $("#newerBar").hidden = newer <= 0;
    $("#newerBar").innerHTML = newer > 0 ? `<span>${newer} newer email${newer === 1 ? "" : "s"} arrived above. You stay on what you are reading.</span>
      <button class="btn ghost sm" data-newest>Show newest</button>` : "";
    $("#pager").hidden = all.length <= PAGE && pg.off === 0;
    if (!$("#pager").hidden) $("#pager").innerHTML = pagerHtml(all.length);
    if (!shown.length) { list.innerHTML = emptyState(); renderCounts(); return; }
    const existing = new Map($$(".email", list).map((el) => [el.dataset.id, el]));
    list.querySelector(".empty")?.remove();
    shown.forEach((e, i) => {
      let el = existing.get(e.id);
      if (!el) { el = document.createElement("div"); el.dataset.id = e.id; renderEmail(e, el); }
      existing.delete(e.id);
      if (list.children[i] !== el) list.insertBefore(el, list.children[i] || null);
    });
    existing.forEach((el) => el.remove());
    renderCounts();
  }

  function updateEmail(e) {
    const isNew = !state.emails.has(e.id);
    state.emails.set(e.id, e);
    if (isNew) {
      state.order.unshift(e.id);
      state.fresh.add(e.id);
      if (modeOf(e) === state.mode && (state.order.length === 1 || !state.open.size)) state.open.add(e.id); // open the newest so it can be watched
    }
    const el = $(`.email[data-id="${CSS.escape(e.id)}"]`);
    if (el && !isNew) {
      if (el.contains(document.activeElement) && document.activeElement.matches(EDIT_SEL)) { renderCounts(); el.querySelector(".email-tags").innerHTML = tagsHtml(e); return; }
      renderEmail(e, el);
      renderCounts();
      if (!visibleEmails().includes(e)) renderList();
    } else {
      renderList();
    }
  }

  // clicks inside the list
  $("#emailList").addEventListener("click", async (ev) => {
    const goto = ev.target.closest("[data-goto]");
    if (goto) {
      const gid = goto.dataset.goto;
      state.filter = "all"; state.query = ""; state.open.add(gid);
      $$("#filter button").forEach((x) => x.classList.toggle("on", x.dataset.f === "all")); $("#search").value = "";
      const target = state.emails.get(gid);
      if (target && modeOf(target) !== state.mode) location.hash = modeOf(target) === "live" ? "#emails/live" : "#emails";
      if (target) { state.mode = modeOf(target); pageSlice(visibleEmails()); }   // reset for the new view first
      const idx = visibleEmails().findIndex((x) => x.id === gid);
      if (idx >= 0) Object.assign(pg, { off: Math.floor(idx / PAGE) * PAGE, chosen: Math.floor(idx / PAGE) * PAGE, anchor: null, pinned: true });
      renderList();
      $(`.email[data-id="${CSS.escape(gid)}"]`)?.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    const audit = ev.target.closest("[data-audit]");
    if (audit) { const x = JSON.parse(audit.dataset.audit); return window.Database.openRow(x.db, x.table, x.key || "id", x.id); }
    const actBtn = ev.target.closest("[data-act]");
    const emailEl = ev.target.closest(".email");
    if (actBtn && actBtn.dataset.act === "send") return sendTest(Number(actBtn.dataset.n));
    if (actBtn && actBtn.dataset.act === "to-enron") return toEnron();
    if (!emailEl) return;
    const id = emailEl.dataset.id;
    if (actBtn) {
      const act = actBtn.dataset.act;
      const draft = $("textarea.draft", emailEl)?.value;
      if (act === "pick-file") { $("input.attach-input", emailEl)?.click(); return; }
      if (act === "file-remove") {
        const list = filesOf(id).filter((_, i) => i !== Number(actBtn.dataset.i));
        list.length ? state.files.set(id, list) : state.files.delete(id);
        renderEmail(state.emails.get(id), emailEl);
        return;
      }
      if (act === "cc-add" || act === "cc-remove") {
        const h = editHead(state.emails.get(id)), a = actBtn.dataset.addr;
        h.cc = act === "cc-add" ? [...new Set([...h.cc, a])] : h.cc.filter((x) => x !== a);
        renderEmail(state.emails.get(id), emailEl);
        return;
      }
      if (act === "rewrite" || act === "rewrite-cancel") {   // Rewrite with a note first asks for the note
        act === "rewrite" ? state.rewriting.add(id) : state.rewriting.delete(id);
        state.rejecting.delete(id); state.sending.delete(id);
        renderEmail(state.emails.get(id), emailEl);
        if (act === "rewrite") $("input.rewrite-note", emailEl)?.focus();
        return;
      }
      if (act === "rewrite-confirm") {
        const note = (state.rewriteNotes.get(id) || "").trim();
        if (!note) { toast("Write what the agent should change first.", true); $("input.rewrite-note", emailEl)?.focus(); return; }
        try {
          actBtn.disabled = true;
          await api(`/api/emails/${encodeURIComponent(id)}/rewrite`, { note });
          state.rewriting.delete(id); state.dirty.delete(id); state.edits.delete(id);
          document.activeElement?.blur();
          renderEmail(state.emails.get(id), emailEl);   // the note box goes, so live updates show again
          toast("Rewriting the draft from your note…");
        } catch (err) { toast(err.message, true); actBtn.disabled = false; }
        return;
      }
      const kind = actBtn.closest(".meeting")?.dataset.kind || "ev";
      if (act === "cal-add" || act === "cal-cancel") {      // Add to calendar first asks to confirm
        act === "cal-add" ? state.meetConfirm.add(meetKey(id, kind)) : state.meetConfirm.delete(meetKey(id, kind));
        renderEmail(state.emails.get(id), emailEl);
        return;
      }
      if (act === "att-add" || act === "att-remove") {
        const m = meetOf(state.emails.get(id), kind), a = actBtn.dataset.addr;
        m.attendees = act === "att-add" ? [...new Set([...m.attendees, a])] : m.attendees.filter((x) => x !== a);
        renderEmail(state.emails.get(id), emailEl);
        return;
      }
      if (act === "meet-copy") {
        try { await navigator.clipboard.writeText(actBtn.dataset.link); toast("Meet link copied."); }
        catch { toast("Could not copy. Select the link and copy it by hand.", true); }
        return;
      }
      if (act === "meet-insert") {
        const e = state.emails.get(id), link = actBtn.dataset.link;
        const cur = state.dirty.has(id) ? state.dirty.get(id) : (e.draft ?? e.result?.draft?.body ?? "");
        if (cur.includes(link)) { toast("The link is already in the reply."); return; }
        state.dirty.set(id, insertLink(cur, `Join the call on Google Meet: ${link}`));
        renderEmail(e, emailEl);
        toast("Link added to the reply. Check it before you approve.");
        return;
      }
      if (act === "cal-confirm") {
        const m = meetOf(state.emails.get(id), kind);
        try {
          actBtn.disabled = true;
          const out = await api(`/api/emails/${encodeURIComponent(id)}/calendar`, { ...(kind === "fu" ? { from: "follow_up" } : {}),
            title: m.title, start: `${m.date}T${m.start}`, end: `${m.date}T${m.end}`, location: m.location,
            online: m.online, attendees: m.attendees });
          state.meetConfirm.delete(meetKey(id, kind)); state.meet.delete(meetKey(id, kind));
          toast(out.calendar?.mode === "demo" ? "Added to the demo calendar." : out.calendar?.invites_sent ? "Added to Google Calendar and the invites were emailed." : "Added to Google Calendar.");
        } catch (err) { toast(err.message, true); actBtn.disabled = false; }
        return;
      }
      if (act === "send-mail" || act === "send-cancel") {   // Approve and send first asks to confirm
        act === "send-mail" ? state.sending.add(id) : state.sending.delete(id);
        state.rejecting.delete(id);
        renderEmail(state.emails.get(id), emailEl);
        return;
      }
      if (act === "reject" || act === "reject-cancel") {   // Reject first asks for an optional reason
        act === "reject" ? state.rejecting.add(id) : state.rejecting.delete(id);
        state.sending.delete(id);
        renderEmail(state.emails.get(id), emailEl);
        if (act === "reject") $("input.reject-reason", emailEl)?.focus();
        return;
      }
      const note = (state.notes.get(id) || "").trim();
      const remember = note ? { about: "sender", text: note } : undefined;
      const pendingCc = $("input.cc-new", emailEl)?.value.trim();
      if (pendingCc && !addCc(id, pendingCc)) return;
      const h = headOf(state.emails.get(id));
      if (act !== "reject-confirm" && !EMAIL_RE.test(h.to.trim())) { toast("The To address does not look like an email address.", true); return; }
      const head = { to: h.to.trim(), cc: h.cc, subject: h.subject };
      let body = { draft, ...head };
      if (act === "approve" || act === "send-confirm") body = { draft, ...head, remember };
      if (act === "reject-confirm") body = { reason: (state.reasons.get(id) || "").trim(), remember };
      const path = { "reject-confirm": "reject", "send-confirm": "send" }[act] || act;
      try {
        actBtn.disabled = true;
        const files = path === "approve" || path === "send" ? filesOf(id) : [];
        if (files.length) {
          const form = new FormData();
          form.append("json", JSON.stringify(body));
          files.forEach((f) => form.append("files", f, f.name));
          const res = await fetch(`/api/emails/${encodeURIComponent(id)}/${path}`, { method: "POST", body: form });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
        } else {
          await api(`/api/emails/${encodeURIComponent(id)}/${path}`, body);
        }
        state.dirty.delete(id);
        if (path !== "save") { state.notes.delete(id); state.reasons.delete(id); state.rejecting.delete(id); state.sending.delete(id); state.edits.delete(id); state.files.delete(id);
          renderEmail(state.emails.get(id), emailEl); }
        if (act === "approve") toast(note ? "Approved. The note about this sender was saved." : "Approved.");
        if (path === "reject") toast("Rejected. Nothing was saved to Gmail.");
        if (path === "send") {
          const after = (await (await fetch("/api/state")).json()).emails.find((x) => x.id === id);
          toast(after?.status === "sent_mail" ? "Sent." : "Saved to drafts, but it could not be sent. See Agent activity.", after?.status !== "sent_mail");
        }
        if (act === "save") toast("Edits saved.");
      } catch (err) { toast(err.message, true); actBtn.disabled = false; }
      return;
    }
    if (ev.target.closest("[data-toggle]")) {
      state.open.has(id) ? state.open.delete(id) : state.open.add(id);
      if (state.open.has(id)) pg.pinned = true;      // reading a card: new mail no longer pushes it down a page
      renderEmail(state.emails.get(id), emailEl);
    }
  });
  // "Steps it took" and "Closest past emails" start closed; a fold the person opened stays open through live updates
  $("#emailList").addEventListener("toggle", (ev) => {
    const f = ev.target.dataset?.fold;
    if (f) ev.target.open ? state.unfolded.add(f) : state.unfolded.delete(f);
    if (f && ev.target.open && ev.target.dataset.raw) loadRaw(ev.target.dataset.raw);
  }, true);
  $("#emailList").addEventListener("change", (ev) => {
    if (ev.target.matches("input.mt-online-tick")) {
      meetOf(state.emails.get(ev.target.closest(".email").dataset.id), ev.target.closest(".meeting").dataset.kind).online = ev.target.checked;
      return;
    }
    if (!ev.target.matches("input.attach-input")) return;
    const el = ev.target.closest(".email");
    if (addFiles(el.dataset.id, ev.target.files)) renderEmail(state.emails.get(el.dataset.id), el);
  });
  ["dragenter", "dragover"].forEach((t) => $("#emailList").addEventListener(t, (ev) => {
    const z = ev.target.closest(".attach-zone");
    if (z) { ev.preventDefault(); z.classList.add("over"); }
  }));
  $("#emailList").addEventListener("dragleave", (ev) => ev.target.closest(".attach-zone")?.classList.remove("over"));
  $("#emailList").addEventListener("drop", (ev) => {
    const z = ev.target.closest(".attach-zone");
    if (!z) return;
    ev.preventDefault();
    const el = z.closest(".email");
    if (ev.dataTransfer?.files?.length && addFiles(el.dataset.id, ev.dataTransfer.files)) renderEmail(state.emails.get(el.dataset.id), el);
    else z.classList.remove("over");
  });
  $("#emailList").addEventListener("keydown", (ev) => {   // Enter in the reason box confirms the rejection
    if (ev.key === "Enter" && ev.target.matches("input.rewrite-note")) {   // and in the note box starts the rewrite
      ev.preventDefault();
      ev.target.closest(".email").querySelector('[data-act="rewrite-confirm"]')?.click();
      return;
    }
    if ((ev.key === "Enter" || ev.key === ",") && ev.target.matches("input.cc-new") && ev.target.value.trim()) {
      ev.preventDefault();
      const id = ev.target.closest(".email").dataset.id;
      if (addCc(id, ev.target.value.trim())) { renderEmail(state.emails.get(id), ev.target.closest(".email")); $(`.email[data-id="${CSS.escape(id)}"] input.cc-new`)?.focus(); }
      return;
    }
    if ((ev.key === "Enter" || ev.key === ",") && ev.target.matches("input.att-new") && ev.target.value.trim()) {
      ev.preventDefault();
      const id = ev.target.closest(".email").dataset.id, text = ev.target.value.trim(), kind = ev.target.closest(".meeting").dataset.kind;
      const a = text.replace(/^.*<([^>]+)>.*$/, "$1").replace(/[,;]+$/, "").trim();
      if (!EMAIL_RE.test(a)) { toast(`"${text}" does not look like an email address.`, true); return; }
      const m = meetOf(state.emails.get(id), kind);
      if (!m.attendees.includes(a)) m.attendees = [...m.attendees, a];
      renderEmail(state.emails.get(id), ev.target.closest(".email")); $(`.email[data-id="${CSS.escape(id)}"] .meeting[data-kind="${kind}"] input.att-new`)?.focus();
      return;
    }
    if (ev.key === "Backspace" && ev.target.matches("input.att-new") && !ev.target.value) {
      const id = ev.target.closest(".email").dataset.id, kind = ev.target.closest(".meeting").dataset.kind, m = meetOf(state.emails.get(id), kind);
      if (m.attendees.length) { m.attendees = m.attendees.slice(0, -1); renderEmail(state.emails.get(id), ev.target.closest(".email")); $(`.email[data-id="${CSS.escape(id)}"] .meeting[data-kind="${kind}"] input.att-new`)?.focus(); }
      return;
    }
    if (ev.key === "Backspace" && ev.target.matches("input.cc-new") && !ev.target.value) {
      const id = ev.target.closest(".email").dataset.id, h = editHead(state.emails.get(id));
      if (h.cc.length) { h.cc = h.cc.slice(0, -1); renderEmail(state.emails.get(id), ev.target.closest(".email")); $(`.email[data-id="${CSS.escape(id)}"] input.cc-new`)?.focus(); }
      return;
    }
    if (ev.key === "Enter" && ev.target.matches("input.reject-reason")) {
      ev.preventDefault(); ev.target.closest(".email").querySelector('[data-act="reject-confirm"]')?.click();
    }
  });
  $("#emailList").addEventListener("input", (ev) => {
    if (ev.target.matches("input.dh-to, input.dh-subject")) {
      const h = editHead(state.emails.get(ev.target.closest(".email").dataset.id));
      h[ev.target.matches(".dh-to") ? "to" : "subject"] = ev.target.value;
      return;
    }
    if (ev.target.matches("input.mt-field")) {
      const box = ev.target.closest(".meeting"), m = meetOf(state.emails.get(ev.target.closest(".email").dataset.id), box.dataset.kind);
      m[ev.target.dataset.k] = ev.target.value;
      if (ev.target.dataset.k === "start" && !m.end) { m.end = plusHour(m.start); const endIn = $('input.mt-field[data-k="end"]', box); if (endIn) endIn.value = m.end; }
      ev.target.closest(".mt-f").classList.toggle("fill", !ev.target.value && ev.target.dataset.k !== "location");
      const missing = !(m.date && m.start && m.end), add = $('[data-act="cal-add"]', box);
      if (add) { add.disabled = missing; add.nextElementSibling.textContent = missing ? "Fill in the day, start and end time first." : "You confirm before anything is added."; }
      return;
    }
    if (ev.target.matches("input.rewrite-note")) { state.rewriteNotes.set(ev.target.closest(".email").dataset.id, ev.target.value); return; }
    if (ev.target.matches("input.remember-text, input.reject-reason")) {
      const id = ev.target.closest(".email").dataset.id;
      (ev.target.matches(".remember-text") ? state.notes : state.reasons).set(id, ev.target.value);
      return;
    }
    if (!ev.target.matches("textarea.draft")) return;
    const id = ev.target.closest(".email").dataset.id;
    state.dirty.set(id, ev.target.value);
    const note = $(".decision .note", ev.target.closest(".email"));
    if (note) note.textContent = "Edited by you";
  });

  $("#filter").addEventListener("click", (ev) => {
    const b = ev.target.closest("button");
    if (!b) return;
    state.filter = b.dataset.f;
    $$("#filter button").forEach((x) => x.classList.toggle("on", x === b));
    renderList();
  });
  $("#search").addEventListener("input", (ev) => { state.query = ev.target.value; renderList(); });

  // ------------------------------------------------------------------ test emails
  function renderWatch() {
    const r = state.runner || {};
    const busy = state.running || r.active > 0 || r.waiting > 0;
    $("#watchPill").classList.toggle("live", busy);
    $("#watchText").textContent = state.running ? "Test emails arriving"
      : r.active ? `${r.active} agent${r.active === 1 ? "" : "s"} working${r.waiting ? `, ${r.waiting} queued` : ""}`
      : "Idle";
    $$("#testBtns [data-send]").forEach((b) => (b.disabled = state.running));
    $("#stopSend").hidden = !state.running;
    const loaded = state.setup?.dataset?.status === "loaded";
    $("#testHint").innerHTML = loaded ? esc(`Plays the held-back 10% of your imported emails as new mail arriving. Each email gets its own agent run, `
      + `up to ${r.limit || state.setup?.llm?.max_parallel || 10} at once (change it in Setup).`)
      : `No emails imported yet. <button class="link-btn" type="button" data-to-enron>Download the Enron emails in Setup</button> first; the held-back 10% is then played here as new mail.`;
  }
  async function sendTest(n) {
    try {
      await api("/api/test-emails/send", { count: n });
      state.running = true;
      renderWatch();
    } catch (err) {
      if (err.data?.needs_import) { toast("Import the Enron emails first. Taking you to the download in Setup.", true); toEnron(); return; }
      toast(err.message, true);
    }
  }
  $("#testHint").addEventListener("click", (ev) => { if (ev.target.closest("[data-to-enron]")) toEnron(); });
  $$("#testBtns [data-send]").forEach((b) => b.addEventListener("click", () => sendTest(Number(b.dataset.send))));
  $("#stopSend").addEventListener("click", async () => {
    try { await api("/api/test-emails/stop"); } catch (err) { toast(err.message, true); }
  });

  const secs = (v) => (v == null ? "–" : `${Number(v).toFixed(1)} s`);
  function renderBatch() {
    const box = $("#batch");
    const b = state.batch;
    if (!b) { box.hidden = true; box.innerHTML = ""; return; }
    box.hidden = false;
    const stress = b.count >= 50;
    const total = b.sending ? b.count : b.arrived;
    const pctIn = b.count ? (b.arrived / b.count) * 100 : 0;
    const pctDone = b.count ? (b.done / b.count) * 100 : 0;
    const phase = b.finished ? (b.stopped ? `stopped after ${b.arrived} of ${b.count}` : "finished")
      : b.sending ? `arriving, ${b.arrived} of ${b.count}` : `answering, ${b.done} of ${total} done`;
    const tile = (label, value, note) =>
      `<div class="bt"><div class="bt-label">${label}</div><div class="bt-value">${value}</div>${note ? `<div class="bt-note">${note}</div>` : ""}</div>`;
    const cost = b.cost < 0.01 ? `$${Number(b.cost).toFixed(4)}` : `$${Number(b.cost).toFixed(2)}`;
    box.innerHTML = `
      <div class="batch-head">
        <b>${stress ? "Stress test" : "Test run"}: ${b.count} email${b.count === 1 ? "" : "s"}</b>
        <span class="muted sm">from the ${esc(b.source)}, ${esc(phase)}, ${secs(b.seconds)}</span>
      </div>
      <div class="batch-bar" role="img" aria-label="${b.done} answered and ${b.arrived} arrived, of ${b.count}">
        <span class="in" style="width:${pctIn}%"></span><span class="done" style="width:${pctDone}%"></span>
      </div>
      <div class="batch-legend muted sm"><span><i class="done"></i>answered ${b.done}</span><span><i class="in"></i>arrived ${b.arrived}</span><span>of ${b.count}</span></div>
      <div class="batch-tiles">
        ${tile("Ran at once", `${b.peak}`, `most at the same time (limit ${b.limit})`)}
        ${tile("Average time to draft", secs(b.avg), "from arrival, queue included")}
        ${tile("Slowest 5%", secs(b.p95), "95% were faster than this")}
        ${tile("Slowest", secs(b.slowest), "the single slowest email")}
        ${tile("Waited in queue", secs(b.avg_wait), "on average, before an agent was free")}
        ${tile("Retries", `${b.retries}`, "after an LLM rate limit")}
        ${tile("Problems", `${b.errors}`, b.errors ? "see the emails marked Problem" : "emails that failed")}
        ${tile("Tokens", Number(b.tokens).toLocaleString(), `${cost}, also in Agent monitoring`)}
      </div>`;
  }


  // ------------------------------------------------------------------ activity
  function activityHtml(a) {
    const e = a.email_id && state.emails.get(a.email_id);
    const who = e ? `<span class="who">${esc(e.from_name || e.from_addr)} · ${esc(e.subject)}</span>` : "";
    return `<li class="${esc(a.level)}"><span class="dot"></span><span>${who}${esc(a.text)}</span><time>${timeOf(a.at)}</time></li>`;
  }
  function renderActivity() {
    const mine = state.activity.filter((a) => { const e = a.email_id && state.emails.get(a.email_id); return !e || modeOf(e) === state.mode; });
    $("#activity").innerHTML = mine.length ? mine.map(activityHtml).join("")
      : '<li class="none">Nothing yet. Everything the agent does will show up here as it happens.</li>';
  }

  // ------------------------------------------------------------------ setup
  function renderSetup() {
    const s = state.setup;
    if (!s) return;
    renderEnron();
    // The card badge shows the last test result when there is one; otherwise whether settings are saved.
    $$("[data-status-for]").forEach((b) => {
      const id = b.dataset.statusFor;
      const plan = id === "llm" && s.llm.auth === "chatgpt" && !!s.llm.chatgpt?.signed_in;   // no API key needed
      const st = plan ? "connected" : s[id].status || (s[id].mode === "real" ? "connected" : "demo");   // Gmail and Calendar have a mode
      const testId = (id === "gmail" || id === "calendar") && s[id].mode === "real" ? `${id}_live` : id;
      const test = state.health.find((c) => c.id === testId);
      const pre = plan ? "ChatGPT plan · " : "";
      if (st !== "not_connected" && test && (test.state === "ok" || test.state === "fail")) {
        b.className = `badge ${test.state === "ok" ? "connected" : "error"}`;
        b.textContent = pre + (test.state === "ok" ? "Tested OK" : "Test failed");
      } else {
        b.className = `badge ${st}`;
        b.textContent = st === "connected" ? (plan ? "ChatGPT plan · not tested yet" : s[id].mode ? "Signed in with Google" : "Saved, not tested") : (STATUS_TEXT[st] || st);
      }
    });
    if (document.activeElement !== $("#model")) $("#model").value = s.llm.model || "";
    if (document.activeElement !== $("#reasoning")) $("#reasoning").value = s.llm.reasoning_effort || "medium";
    // model suggestions: the signed-in plan's own models first, then the usual API models
    const planModels = s.llm.auth === "chatgpt" ? (s.llm.plan_models || []) : [];
    const known = [...new Set([...planModels, "gpt-6.1-terra", "gpt-5.4-mini", "gpt-6-luna", "gpt-6.2-astra"])];
    $("#modelList").innerHTML = known.map((m) => `<option value="${esc(m)}">${planModels.includes(m) ? "on your plan" : ""}</option>`).join("");
    $("#modelHint").textContent = planModels.length
      ? `Your ChatGPT plan offers: ${planModels.join(", ")}. If the saved model is not one of them, gpt-6.1-terra is used.`
      : "Type any model name, or pick one from the list.";
    if (document.activeElement !== $("#priceIn")) $("#priceIn").value = s.llm.price_in ?? "";
    if (document.activeElement !== $("#priceOut")) $("#priceOut").value = s.llm.price_out ?? "";
    if (document.activeElement !== $("#maxParallel")) $("#maxParallel").value = s.llm.max_parallel ?? 10;
    $("#apiKey").placeholder = s.llm.has_key ? `Saved: ${s.llm.api_key}` : "sk-…";
    const ks = s.llm.key_store || {};
    $("#keyWhere").textContent = ks.where === "keychain"
      ? `The key is kept in ${ks.label}, never in a file or the database.`
      : `The key is kept in ${ks.label || "a private settings file"} that only you can read${ks.note ? ` (${ks.note})` : ""}.`;
    renderChatgpt(s.llm);
    renderModels(s.models);
    renderGoogle(s.gmail);
    renderLiveCard();
    $("#calSigned").hidden = s.calendar.mode !== "real";
    $("#calSignIn").hidden = s.calendar.mode === "real";
    const reuse = s.gmail.mode === "real" && s.calendar.mode !== "real";   // signed in to Gmail before Calendar
    $("#calReuse").hidden = !reuse;
    $("#calClientField").hidden = reuse;

    const d = s.dataset;
    const box = $("#dataset");
    box.hidden = d.status !== "loaded";
    if (d.status === "loaded") {
      const pct = d.emails ? Math.round((d.stored / d.emails) * 100) : 90;
      box.innerHTML = `<div class="dataset-top">${ICON.file}<b>${esc(d.file)}</b><span class="badge loaded" style="margin-left:auto">${d.emails.toLocaleString()} emails</span></div>
        <div class="splitbar"><span style="width:${pct}%"></span><span style="width:${100 - pct}%"></span></div>
        <div class="legend"><span><i style="background:var(--accent)"></i>${d.stored.toLocaleString()} go into the database (90%)</span>
          <span><i style="background:var(--info)"></i>${d.held_back.toLocaleString()} held back to arrive as new mail (10%)</span></div>`;
    }
    $("#dbKv").innerHTML = `<dt>Runs</dt><dd>On this computer</dd>
      <dt>Past emails</dt><dd>${d.status === "loaded" ? d.stored.toLocaleString() : "none yet (drop an email file)"}</dd>
      <dt>Agents can</dt><dd>look up similar emails and their replies; nothing else</dd>`;

    renderImport();
    const sw = $("#redactSwitch");
    sw.setAttribute("aria-checked", String(!!s.redaction?.enabled));
    if (document.activeElement !== $("#alwaysList")) $("#alwaysList").value = (s.redaction?.always || []).join("\n");
    if (document.activeElement !== $("#neverList")) $("#neverList").value = (s.redaction?.never || []).join("\n");
    const ready = s.llm.status === "connected" && (s.gmail.mode === "real" || d.status === "loaded");
    $("#navSetupDot").classList.toggle("ok", ready);
    $("#navSetupDot").title = ready ? "Ready" : "Something still needs connecting";
  }

  // health check
  const CHECK_ICON = { off: '<svg viewBox="0 0 24 24"><path d="M6 12h12"/></svg>', ok: ICON.check, fail: ICON.x, not_set_up: '<svg viewBox="0 0 24 24"><path d="M12 7v6M12 17h.01"/></svg>',
                       untested: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="1"/></svg>', testing: '<span class="spinner" style="width:13px;height:13px"></span>' };
  CHECK_ICON.warn = '<svg viewBox="0 0 24 24"><path d="M12 4 2 20h20z"/><path d="M12 10v4M12 17h.01"/></svg>';
  const CHECK_TEXT = { warn: "Needs attention", off: "Off", ok: "OK", fail: "Failed", not_set_up: "Not set up", untested: "Not tested", testing: "Testing…" };
  function renderHealth() {
    // summary: live Google rows that are not signed in, and rows switched off, are counted apart, never as failures
    const done = state.health.filter((c) => !["untested", "testing"].includes(c.state));
    const counted = done.filter((c) => !["not_set_up", "off"].includes(c.state));
    const n = (st, live) => done.filter((c) => c.state === st && (live === undefined || c.id.endsWith("_live") === live)).length;
    const parts = counted.length ? [`${counted.filter((c) => c.state === "ok").length} of ${counted.length} OK`] : [];
    if (n("not_set_up", true)) parts.push(`${n("not_set_up", true)} not set up (live Google)`);
    if (n("not_set_up", false)) parts.push(`${n("not_set_up", false)} not set up`);
    if (n("off")) parts.push(`${n("off")} off or not in use`);
    $("#healthSum").textContent = parts.join(" · ");
    $("#health").innerHTML = state.health.map((c) => `<div class="check ${c.state}" data-check="${esc(c.id)}">
        <span class="check-icon">${CHECK_ICON[c.state] || ""}</span>
        <div class="check-top"><span class="check-name">${esc(c.label)}</span></div>
        <button class="btn ghost" data-test="${esc(c.id)}">Test</button>
        <div class="check-detail"><b>${c.state === "warn" && c.id === "sandbox" ? "Not fully sandboxed" : CHECK_TEXT[c.state] || c.state}</b>${c.at ? ` · ${esc(c.at)}` : ""} · ${esc(c.detail)}</div>
        ${c.fix === "apparmor" ? `<div class="check-fix"><button class="btn primary sm" data-allow-sandbox>Allow the sandbox</button>
          <span class="muted sm">Adds a small AppArmor rule that lets only bubblewrap create its sandbox. Ubuntu asks for your password.</span></div>` : ""}
      </div>`).join("");
    renderSignInAgain();
  }
  async function runTest(which) {
    state.health = state.health.map((c) => (which === "all" || c.id === which) ? { ...c, state: "testing", detail: "Checking…", at: "" } : c);
    renderHealth();
    try { await api(`/api/test/${which}`); } catch (err) { toast(err.message, true); }
  }
  $("#testAll").addEventListener("click", () => runTest("all"));
  $("#health").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-test]");
    if (b) return runTest(b.dataset.test);
    const allow = e.target.closest("[data-allow-sandbox]");
    if (!allow) return;
    allow.disabled = true;
    allow.textContent = "Waiting for your password…";
    try { const r = await api("/api/sandbox/allow"); toast(r.detail); }
    catch (err) { toast(err.message, true); }
    runTest("sandbox");
  });

  // Gmail import (real account): check, then a person approves, then it runs
  function renderImport() {
    const s = state.setup, gi = s.gmail_import || {};
    const connected = s.gmail.mode === "real";
    const box = $("#importBox");
    const opts = `<div class="import-opts">
        <select id="impMonths" ${connected ? "" : "disabled"}>${[3, 6, 12, 24].map((m) => `<option value="${m}" ${m === (gi.months || 12) ? "selected" : ""}>Last ${m} months</option>`).join("")}</select>
        <label><input type="checkbox" id="impReplied" ${gi.replied_only !== false ? "checked" : ""} ${connected ? "" : "disabled"}>Only threads I replied to</label>
      </div>`;
    let body = "";
    if (!connected) {
      body = `${opts}<p class="hint">Sign in with Google first. For Enron Demo Mode without Google, download the Enron emails or drop an email file on the right.</p>`;
    } else if (gi.status === "estimated" && !gi.count) {   // nothing matched: say why, and let the person widen it
      body = `<div class="approve-box"><b>Nothing to import</b>
          <p class="hint">No emails in your Inbox from the last ${gi.months || 12} months${gi.replied_only !== false ? " in a conversation you replied to" : ""}. Untick "Only threads I replied to" or pick a longer period, then check again.</p></div>
        ${opts}<div class="row-btns"><button class="btn ghost" data-imp="estimate">Check again</button></div>`;
    } else if (gi.status === "estimated") {
      body = `<div class="approve-box">
          <b>Ready to import ${gi.count.toLocaleString()} emails from ${esc(gi.first)} to ${esc(gi.last)}</b>
          <ul><li>Read-only: nothing in Gmail is changed or deleted</li>
              <li>Stays on this computer: embedded locally into the database</li>
              <li>Nothing is sent to the LLM during the import</li>
              <li>Replies are still approved one by one</li></ul>
          <div class="row-btns"><button class="btn primary" data-imp="approve">Approve import</button><button class="btn ghost" data-imp="cancel">Cancel</button></div></div>`;
    } else if (gi.status === "importing") {
      const pct = gi.count ? Math.round((gi.done / gi.count) * 100) : 0;
      body = `<div class="progress"><span style="width:${pct}%"></span></div><p class="hint">Importing and embedding on this computer: ${gi.done.toLocaleString()} of ${gi.count.toLocaleString()} (${pct}%)</p>`;
    } else if (gi.status === "done") {
      body = `<div class="outcome sent">Imported ${gi.count.toLocaleString()} emails (${esc(gi.first)} to ${esc(gi.last)}) · ${esc((gi.at || "").replace("T", " ").slice(0, 16))}. New mail is added as it arrives.</div>
        ${opts}<div class="row-btns"><button class="btn ghost" data-imp="estimate">Import again</button></div>`;
    } else {
      body = `${opts}<div class="row-btns"><button class="btn ghost" data-imp="estimate">Check what would be imported</button></div>
        <p class="hint">A one-time import of past emails, so the agent has examples to learn from. You approve it before anything is read.</p>`;
    }
    box.innerHTML = `<h3>Import past emails from Gmail</h3>${body}`;
  }
  $("#importBox").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-imp]");
    if (!b) return;
    const payload = { months: Number($("#impMonths")?.value || 12), replied_only: $("#impReplied")?.checked ?? true };
    try { b.disabled = true; state.setup = await api(`/api/gmail-import/${b.dataset.imp}`, payload); renderSetup(); }
    catch (err) { toast(err.message, true); b.disabled = false; }
  });

  $("#redactSwitch").addEventListener("click", async () => {
    const on = $("#redactSwitch").getAttribute("aria-checked") !== "true";
    try {
      state.setup = await api("/api/setup/redaction", { enabled: on });
      renderSetup();
      toast(on ? "Personal details will be hidden before the LLM." : "Hiding personal details is off.");
    } catch (err) { toast(err.message, true); }
  });

  $("#saveLists").addEventListener("click", async () => {
    try {
      state.setup = await api("/api/setup/redaction", { always: $("#alwaysList").value, never: $("#neverList").value });
      renderSetup();
      toast("Lists saved.");
    } catch (err) { toast(err.message, true); }
  });

  // Setup: the local models (embedding, spaCy) are downloaded once, only after a person presses Download
  let modelsLater = false, modelsWereBusy = false;
  function renderModels(m) {
    modelsChanged(m);
    const list = (m && m.models) || [];
    const busy = list.some((x) => x.state === "downloading");
    const show = list.length && (busy || (m.needs_approval && !modelsLater) || list.some((x) => x.state === "failed"));
    $("#cardModels").hidden = !show;
    if (!show) return;
    $("#models").innerHTML = list.map((x) => {
      const pct = x.size_mb ? Math.min(100, Math.round((x.done_mb || 0) / x.size_mb * 100)) : 0;
      const state = x.present || x.state === "ready" ? "Ready" : x.state === "downloading"
        ? (x.id === "spacy" ? "Installing…" : `${Math.round(x.done_mb || 0)} of ${x.size_mb} MB`)
        : x.state === "failed" ? "Failed" : `about ${x.size_mb} MB`;
      const bar = x.state === "downloading"
        ? `<div class="progress${x.id === "spacy" ? " busy" : ""}" role="progressbar" aria-label="${esc(x.name)}"
             ${x.id === "spacy" ? "" : `aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"`}><span style="width:${pct}%"></span></div>` : "";
      return `<div class="model-row ${x.state === "failed" ? "failed" : ""}">
        <span class="m-name">${esc(x.name)}</span><span class="m-size">${esc(state)}</span>
        <span class="m-meta">${esc(x.purpose)} · from ${esc(x.source)}</span>${x.state === "failed" && x.error ? `<span class="m-err">${esc(x.error)}</span>` : ""}${bar}</div>`;
    }).join("") + `<p class="hint">Downloaded once to this computer. They run offline afterwards, and no email text is sent anywhere to use them.</p>`;
    $("#modelsGo").hidden = busy || !list.some((x) => !x.present);
    $("#modelsGo").textContent = list.some((x) => x.state === "failed") ? "Try again" : "Download";
    $("#modelsLater").hidden = busy;
    if (modelsWereBusy && !busy) { runTest("embedding"); runTest("redaction"); }   // re-check once they are in
    modelsWereBusy = busy;
  }
  $("#modelsGo").addEventListener("click", async () => {
    try { state.setup = await api("/api/models/download", { which: "all", approved: true }); modelsWereBusy = true; renderSetup(); }
    catch (err) { toast(err.message, true); }
  });
  $("#modelsLater").addEventListener("click", () => { modelsLater = true; renderSetup(); toast("The Embedding and Hide personal details checks will fail until the models are downloaded."); });

  // Setup > Gmail: sign in with Google for the real mailbox, then live mail through Pub/Sub
  const LIVE_TEXT = { off: "Off", starting: "Starting", live: "Live", error: "Problem" };
  function renderGoogle(g) {
    const real = g.mode === "real";
    $("#gSigned").hidden = !real;
    $("#gSignIn").hidden = real;
    $("#gLive").hidden = !real;
    const ls = g.live_status || { state: "off" };
    const b = $("#liveBadge");
    b.textContent = LIVE_TEXT[ls.state] || ls.state;
    b.className = "badge " + (ls.state === "live" ? "connected" : ls.state === "error" ? "error" : ls.state === "starting" ? "working" : "not_connected");
    if (document.activeElement !== $("#liveTopic")) $("#liveTopic").value = g.pubsub_topic || "";
    if (document.activeElement !== $("#liveSub")) $("#liveSub").value = g.pubsub_subscription || "";
    const on = ls.state === "live" || ls.state === "starting";
    $("#liveStart").hidden = on;
    $("#liveStop").hidden = !on;
    $("#liveSync").hidden = ls.state !== "live";
    const bits = [ls.detail];
    if (ls.last_sync) bits.push(`last checked ${String(ls.last_sync).replace("T", " ").slice(0, 16)}`);
    if (ls.new_emails) bits.push(`${ls.new_emails} new email${ls.new_emails === 1 ? "" : "s"} so far`);
    if (ls.watch_expires) bits.push(`Gmail watch renews before ${String(ls.watch_expires).replace("T", " ").slice(0, 16)}`);
    $("#liveDetail").textContent = bits.filter(Boolean).join(" · ");
    renderSignInAgain();
  }
  // Signed in, but Google no longer accepts the sign-in (e.g. a 7-day token of a Google Cloud app in Testing):
  // "Sign in again" reuses the saved Google Cloud app, so no file is needed. It turns primary when a check failed.
  function renderSignInAgain() {
    const broken = (id) => state.health.find((c) => c.id === id && c.state === "fail" && /sign.?in/i.test(c.detail || ""));
    for (const [part, warn, checks] of [["both", "#gAgainWarn", ["gmail_live"]], ["calendar", "#calAgainWarn", ["calendar_live"]]]) {
      const bad = checks.map(broken).find(Boolean);
      const btn = $(`[data-google-again="${part}"]`), box = $(warn);
      if (!btn || !box) continue;
      btn.className = `btn sm g-again ${bad ? "primary" : "ghost"}`;
      box.hidden = !bad;
      const why = bad ? ((bad.detail.match(/\((.+)\)/) || [])[1] || bad.detail) : "";
      box.innerHTML = bad ? `${ICON.warn}<span>Google no longer accepts your sign-in (${esc(why)}). Click Sign in again: it uses the same Google Cloud app, so no file is needed.</span>` : "";
    }
  }
  $$("[data-google-again]").forEach((b) => b.addEventListener("click", async () => {
    try {
      const out = await api("/api/setup/google", { which: b.dataset.googleAgain, client_json: "" });
      toast(out.detail || "A Google sign-in page opened in your browser.");
    } catch (err) { toast(err.message, true); }
  }));
  $$("[data-google]").forEach((b) => b.addEventListener("click", async () => {   // Gmail card and Calendar card
    const f = $(`#${b.dataset.file}`).files[0];
    const reuse = b.dataset.google === "calendar" && state.setup?.gmail?.mode === "real";   // the Gmail sign-in's app
    if (!f && !reuse) return toast("Choose the OAuth client file from Google Cloud first.", true);
    try {
      const out = await api("/api/setup/google", { which: b.dataset.google, client_json: f ? await f.text() : "" });
      toast(out.detail || "A Google sign-in page opened in your browser.");
    } catch (err) { toast(err.message, true); }
  }));
  async function live(action, done) {
    try {
      state.setup = await api("/api/setup/gmail_live", { action, topic: $("#liveTopic").value, subscription: $("#liveSub").value });
      renderSetup();
      if (done) toast(done);
    } catch (err) { toast(err.message, true); }
  }
  $("#liveStart").addEventListener("click", () => live("start", "Live mail is starting."));
  $("#liveStop").addEventListener("click", () => live("stop", "Live mail is off."));
  $("#liveSync").addEventListener("click", () => live("sync_now", "Checking Gmail now."));

  // Setup: Full reset (the person sees what goes and what stays, then types the confirm word)
  let resetWord = "RESET";
  const li = (xs) => (xs || []).map((x) => `<li>${esc(x)}</li>`).join("") || "<li>Nothing</li>";
  $("#resetPlan").addEventListener("click", async () => {
    try {
      const plan = await api("/api/reset", { action: "plan", sign_out: $("#resetSignOut").checked });
      resetWord = plan.confirm_word || "RESET";
      $("#resetDelete").innerHTML = li(plan.delete);
      $("#resetKeep").innerHTML = li(plan.keep);
      $("#resetNote").textContent = plan.note || "";
      $("#resetWordShow").textContent = resetWord;
      $("#resetWord").value = "";
      $("#resetGo").disabled = true;
      $("#resetStatus").textContent = "";
      $("#resetDialog").showModal();
      $("#resetWord").focus();
    } catch (err) { toast(err.message, true); }
  });
  $("#resetWord").addEventListener("input", (ev) => { $("#resetGo").disabled = ev.target.value.trim() !== resetWord; });
  $("#resetGo").addEventListener("click", async () => {
    const go = $("#resetGo");
    go.disabled = true;
    $("#resetCancel").disabled = true;
    $("#resetStatus").textContent = "Resetting… emails still being answered are allowed to finish first (up to 2 minutes).";
    try {
      const out = await api("/api/reset", { action: "reset", confirm: $("#resetWord").value.trim(), sign_out: $("#resetSignOut").checked });
      $("#resetDialog").close();
      await afterReset(out.setup);
      toast(`Full reset done: ${(out.deleted || []).length} files deleted${out.signed_out ? ", signed out" : ""}.`);
    } catch (err) {
      $("#resetStatus").textContent = /still working|409/.test(err.message) ? "An agent is still working on an email. Try again in a minute." : err.message;
      go.disabled = $("#resetWord").value.trim() !== resetWord;
    } finally { $("#resetCancel").disabled = false; }
  });
  async function afterReset(setup) {
    clearScreens();
    if (setup) state.setup = setup;
    try {   // health back to untested and the monitoring log empty, as the server has them now
      const s = await (await fetch("/api/state")).json();
      state.health = s.health; state.setup = s.setup; state.activity = s.activity || [];
    } catch { /* the setup event re-renders anyway */ }
    await window.Monitor.load();
    renderHealth(); renderSetup(); renderActivity(); renderWatch();
    if (location.hash.startsWith("#db")) window.Database.render();
    if (location.hash.startsWith("#monitor")) window.Monitor.render();
  }
  // a CC address the person typed: checked for shape only, since the person chose it themselves
  function addCc(id, text) {
    const a = text.replace(/^.*<([^>]+)>.*$/, "$1").replace(/[,;]+$/, "").trim();
    if (!EMAIL_RE.test(a)) { toast(`"${text}" does not look like an email address.`, true); return false; }
    const h = editHead(state.emails.get(id));
    if (!h.cc.includes(a)) h.cc = [...h.cc, a];
    return true;
  }

  function clearScreens() {
    state.emails.clear(); state.order = []; state.activity = []; state.open.clear(); state.batch = null;
    state.notes.clear(); state.reasons.clear(); state.rejecting.clear(); state.sending.clear(); state.edits.clear(); state.files.clear(); state.dirty.clear();
    renderList(); renderActivity(); renderBatch();
  }

  // Setup > LLM: Continue with ChatGPT (runs the agents on the person's own ChatGPT plan instead of the API key)
  function renderChatgpt(llm) {
    const cg = llm.chatgpt || {};
    const available = cg.available !== false;
    const onPlan = llm.auth === "chatgpt" && cg.signed_in;
    $("#cgPlan").hidden = !onPlan;
    $("#cgPlanText").textContent = `Using ChatGPT plan${cg.email ? ` (${cg.email})` : ""}`;
    if (cg.manage_usage_url) $("#cgManage").href = cg.manage_usage_url;
    const signIn = $("#cgSignIn");
    signIn.hidden = onPlan;
    signIn.disabled = !available || cgPending;
    signIn.querySelector("span").textContent = cgPending ? "Waiting for the sign-in in your browser…"
      : cg.signed_in && cg.plan_usage ? "Use my ChatGPT plan" : "Continue with ChatGPT";
    $("#cgSwitch").hidden = !onPlan;
    $("#cgSignOut").hidden = !cg.signed_in;
    $("#cgHint").textContent = !available ? "Signing in with ChatGPT is not available in this build."
      : cg.signed_in && !cg.plan_usage ? "Signed in, but plan usage was not allowed during sign-in. Sign out and try again, or keep using the API key."
      : onPlan ? `Replies use your ChatGPT plan${cg.since ? `, since ${String(cg.since).replace("T", " ").slice(0, 16)}` : ""}. The API key is not used while the plan is on.`
      : "Opens OpenAI's sign-in in your browser. The API key above stays the default until you choose the plan.";
    const seenKey = "cgWelcomed:" + (cg.email || "") + (cg.since || "");
    const welcome = onPlan && (!localStorage.getItem(seenKey) || cgWelcomeKey === seenKey);   // once, kept until reload
    $("#cgWelcome").hidden = !welcome;
    if (welcome) {
      $("#cgWelcome").textContent = "You're signed in with ChatGPT. Replies now run on your plan, with no API cost. You can see and limit its usage under Manage usage.";
      localStorage.setItem(seenKey, "1");
      cgWelcomeKey = seenKey;
    }
  }
  async function chatgpt(body, done) {
    try {
      const out = await api("/api/setup/chatgpt", body);
      if (out.llm) { state.setup = out; renderSetup(); }
      if (done) toast(typeof done === "function" ? done(out) : done);
      return out;
    } catch (err) { toast(err.message, true); }
  }
  $("#cgSignIn").addEventListener("click", async () => {
    const cg = state.setup?.llm?.chatgpt || {};
    if (cg.signed_in && cg.plan_usage) return chatgpt({ action: "use_plan" }, "Replies now use your ChatGPT plan.");
    const out = await chatgpt({ action: "sign_in" }, (o) => o.detail || "A ChatGPT sign-in page opened in your browser.");
    if (out?.started) {
      cgPending = true;
      renderSetup();
      setTimeout(() => { cgPending = false; renderSetup(); }, 5 * 60 * 1000);   // the sign-in waits at most 5 minutes
    }
  });
  $("#cgSwitch").addEventListener("click", () => chatgpt({ action: "use_key" }, "Replies use the API key again."));
  $("#cgSignOut").addEventListener("click", () => {
    if (!confirm("Sign out of ChatGPT? Replies will use the API key.")) return;
    chatgpt({ action: "sign_out" }, "Signed out of ChatGPT. The details are in the activity list.");
  });

  $("#saveLlm").addEventListener("click", async () => {
    try {
      state.setup = await api("/api/setup/llm", { api_key: $("#apiKey").value, model: $("#model").value,
                                                  price_in: $("#priceIn").value, price_out: $("#priceOut").value,
                                                  max_parallel: $("#maxParallel").value, reasoning_effort: $("#reasoning").value });
      $("#apiKey").value = "";
      renderSetup();
      toast(state.setup.llm.has_key ? "LLM settings saved." : "Add an API key to connect the LLM.");
    } catch (err) { toast(err.message, true); }
  });
  $("#dropLlm").addEventListener("click", async () => {
    state.setup = await api("/api/setup/llm", { disconnect: true });
    renderSetup();
  });

  // drag and drop
  const dz = $("#dropzone");
  // One bar through every step of an import, with the step's name, a count and a rough time left, plus Cancel.
  const IMPORT_STEPS = [
    ["upload", "Uploading the file", 10], ["read", "Reading the archive and finding email + reply pairs", 45],
    ["hide", "Hiding personal details", 20], ["embed", "Embedding (local model)", 20], ["save", "Saving to the database", 5],
  ];
  // The Enron button downloads the archive first (once), so its first step is the download, not an upload.
  const stepsNow = () => (imp.source === "enron" ? [["download", "Downloading the Enron emails (once)", 15], ...IMPORT_STEPS.slice(1)] : IMPORT_STEPS);
  const imp = { wait: null, on: false, xhr: null, source: "file", file: "", size: 0, phase: "", phaseAt: 0, frac: 0, info: {}, cancelling: false, timer: null };
  const mb = (b) => `${(b / 1048576).toLocaleString(undefined, { maximumFractionDigits: b < 10485760 ? 1 : 0 })} MB`;
  const num = (n) => Number(n || 0).toLocaleString();
  function phaseFrac(phase, d) {
    if (phase === "upload" || phase === "download") return d.total ? d.done / d.total : 0;
    if (phase === "read") return Math.min(1, Math.max(d.size ? d.read / d.size : 0, d.total ? d.done / d.total : 0));
    return d.total ? Math.min(1, d.done / d.total) : 0;
  }
  function phaseText(phase, d) {
    if (phase === "upload") return `${mb(d.done)} of ${mb(d.total)}`;
    if (phase === "download") return d.total ? `${mb(d.done)} of ${mb(d.total)}` : d.done ? `${mb(d.done)} downloaded` : "Connecting to Carnegie Mellon University…";
    if (phase === "read") {
      const where = d.size ? (d.unit === "files" ? `${num(d.read)} of ${num(d.size)} files` : `${Math.round(100 * d.read / d.size)}% of the file`) : "";
      return [where, d.scanned ? `${num(d.scanned)} files scanned` : "", d.total ? `${num(d.done)} email + reply pairs found (up to ${num(d.total)})` : ""].filter(Boolean).join(" · ");
    }
    return d.total ? `${num(d.done)} of ${num(d.total)} emails` : "";
  }
  function timeLeft() {
    const spent = (Date.now() - imp.phaseAt) / 1000;
    if (imp.frac < 0.03 || spent < 2 || imp.frac >= 1) return "";
    const left = spent * (1 - imp.frac) / imp.frac;
    return left < 60 ? "less than a minute left for this step" : `about ${Math.round(left / 60)} min left for this step`;
  }
  function importProgress(phase, d) {
    if (phase !== imp.phase) { imp.phase = phase; imp.phaseAt = Date.now(); }
    imp.info = d; imp.frac = phaseFrac(phase, d);
    renderFileImport();
  }
  function renderFileImport(doneText) {
    const box = $("#importProg");
    if (!imp.on && !doneText && imp.wait) return renderNeedsModel(box);
    if (!imp.on && !doneText) { box.hidden = true; dz.hidden = false; $("#enronBox").hidden = false; return; }
    dz.hidden = true; box.hidden = false; $("#enronBox").hidden = true;
    if (doneText) {
      box.innerHTML = `<div class="ip-head"><b>${ICON.check || ""}Imported ${esc(imp.file)}</b></div>
        <div class="progress"><span style="width:100%"></span></div><p class="ip-meta">${esc(doneText)}</p>`;
      return;
    }
    const STEPS = stepsNow();
    const at = Math.max(0, STEPS.findIndex(([k]) => k === imp.phase));
    const before = STEPS.slice(0, at).reduce((a, [, , w]) => a + w, 0);
    const pct = Math.min(99, Math.round(before + STEPS[at][2] * imp.frac));
    const left = imp.cancelling ? "" : timeLeft();
    box.innerHTML = `<div class="ip-head"><b>Importing ${esc(imp.file)}</b>
        <button class="btn ghost sm" id="importCancel" ${imp.cancelling ? "disabled" : ""}>${imp.cancelling ? "Cancelling…" : "Cancel"}</button></div>
      <div class="ip-step">Step ${at + 1} of ${STEPS.length}: ${esc(STEPS[at][1])}</div>
      <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-label="Import progress"><span style="width:${pct}%"></span></div>
      <div class="ip-meta"><span>${esc(phaseText(imp.phase, imp.info)) || "Starting…"}</span><span>${pct}%${left ? ` · ${left}` : ""}</span></div>
      <ol class="ip-steps">${STEPS.map(([k, label], i) => `<li class="${i < at ? "done" : i === at ? "now" : ""}">${esc(label)}</li>`).join("")}</ol>
      <p class="hint">${imp.phase === "download" ? "Only the public archive is downloaded. Cancel keeps the part already downloaded, so the next try carries on from there."
        : "Nothing leaves this computer. Cancel leaves your stored emails exactly as they were."}</p>`;
    $("#importCancel").onclick = cancelImport;
  }
  // The import needs the spaCy model (Hide personal details is on): offer the download, then send the same file again.
  function spacyOf(m) { return ((m || state.setup?.models || {}).models || []).find((x) => x.id === "spacy"); }
  function renderNeedsModel(box) {
    const w = imp.wait, x = spacyOf();
    dz.hidden = true; box.hidden = false; $("#enronBox").hidden = true;
    const downloading = w.step === "downloading";
    box.innerHTML = `<div class="ip-head"><b>${esc(w.file.name)} is waiting</b>
        <button class="btn ghost sm" id="needsCancel">Cancel</button></div>
      <p class="ip-step">${downloading ? "Downloading the model that hides personal details…" : esc(w.error)}</p>
      ${downloading ? `<div class="progress busy"><span></span></div>
        <p class="ip-meta"><span>Downloaded once to this computer. The import starts by itself when it is ready.</span></p>`
        : `<div class="decision"><button class="btn primary" id="needsGo">Download${x?.size_mb ? ` (about ${x.size_mb} MB)` : ""} and import</button>
            <span class="note">Your stored emails are unchanged.</span></div>`}`;
    $("#needsCancel").onclick = () => { imp.wait = null; renderFileImport(); toast("Import cancelled. Nothing was imported."); };
    const go = $("#needsGo");
    if (go) go.onclick = async () => {
      go.disabled = true;
      w.step = "downloading"; modelsWereBusy = true; renderFileImport();   // set first, so a quick "ready" update is not missed
      try {
        state.setup = await api("/api/models/download", { which: "spacy", approved: true });
        renderSetup(); if (imp.wait === w) renderFileImport();
      } catch (err) { toast(err.message, true); if (imp.wait === w) { w.step = "ask"; renderFileImport(); } }
    };
  }
  function modelsChanged(m) {   // called on every models update: re-send the waiting file once the model is in
    const w = imp.wait, x = spacyOf(m);
    if (!w || w.step !== "downloading" || !x) return;
    if (x.present || x.state === "ready") { imp.wait = null; if (w.file.enron) startEnron(); else upload(w.file); }
    else if (x.state === "failed") { w.step = "ask"; w.error = `The download failed: ${x.error || "unknown error"}. Try again.`; renderFileImport(); }
  }
  async function cancelImport() {
    if (!imp.on || imp.cancelling) return;
    imp.cancelling = true; renderFileImport();
    if (imp.phase === "upload" && imp.xhr) { imp.xhr.abort(); return; }
    try { await api("/api/upload/cancel"); } catch (err) { toast(err.message, true); }
  }
  function endImport() {
    clearInterval(imp.timer);
    Object.assign(imp, { on: false, xhr: null, phase: "", cancelling: false });
  }
  function upload(file) {
    if (!file || imp.on) return;
    imp.wait = null;
    Object.assign(imp, { on: true, source: "file", file: file.name, size: file.size, cancelling: false });
    importProgress("upload", { done: 0, total: file.size });
    imp.timer = setInterval(() => imp.on && renderFileImport(), 1000);    // keeps the time left moving
    const xhr = imp.xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("X-File-Name", file.name);
    xhr.upload.onprogress = (ev) => { if (imp.phase === "upload") importProgress("upload", { done: ev.loaded, total: ev.lengthComputable ? ev.total : file.size }); };
    xhr.upload.onload = () => { if (imp.phase === "upload") importProgress("read", {}); };
    xhr.onabort = () => { endImport(); renderFileImport(); toast("Upload cancelled. Nothing was imported."); };
    xhr.onerror = () => { endImport(); renderFileImport(); toast("The upload failed. Nothing was imported.", true); };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (err) { /* shown below */ }
      finishImport(xhr.status, data, file);
    };
    xhr.send(file);
  }
  // The end of an import, from a dropped file or from the Enron button (file = {name, enron: true}).
  function finishImport(status, data, file) {
      endImport();
      if (status === 409 && data.needs_download === "spacy") {
        imp.wait = { file, step: "ask", error: data.error || "The model that hides personal details is not on this computer yet." };
        renderFileImport();
      } else if (data.cancelled) {
        if (data.setup) { state.setup = data.setup; renderSetup(); }
        renderFileImport(); toast("Import cancelled. Your stored emails are as they were.");
      } else if (status >= 400 || data.error) {
        renderFileImport(); toast(data.error || `The import failed (${status}).`, true);
      } else {
        state.setup = data; renderSetup();
        const ds = data.dataset || {};
        renderFileImport(`${num(ds.stored)} knowledge emails, ${num(ds.held_back)} held back for testing.`);
        toast(`Loaded ${num(ds.emails)} emails.`);
        setTimeout(() => { if (!imp.on) renderFileImport(); }, 6000);
      }
  }
  // "Download the Enron emails": the app fetches the public archive once (kept for later), then imports it.
  async function startEnron() {
    if (imp.on) return;
    imp.wait = null;
    const file = { name: "enron_mail_20150507.tar.gz", enron: true };
    Object.assign(imp, { on: true, source: "enron", file: file.name, size: 0, cancelling: false });
    importProgress("download", { done: 0, total: 0 });
    imp.timer = setInterval(() => imp.on && renderFileImport(), 1000);
    let status = 0, data = {};
    try {
      const res = await fetch("/api/upload/enron", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      status = res.status;
      data = await res.json().catch(() => ({}));
    } catch (err) {
      status = 0; data = { error: "The app stopped answering during the download. Nothing was imported." };
    }
    finishImport(status, data, file);
  }
  function renderEnron() {
    const e = state.setup?.dataset?.enron || {};
    const go = $("#enronGo"), hint = $("#enronHint");
    if (!go) return;
    if (e.present) {
      go.textContent = "Import the Enron emails";
      hint.textContent = `Already downloaded to this computer (${mb(e.size)}), so no download is needed. The public Enron email dataset from Carnegie Mellon University.`;
    } else if (e.partial) {
      go.textContent = "Carry on downloading the Enron emails";
      hint.textContent = `${mb(e.partial)} of about 420 MB downloaded. It carries on from there, then imports the emails like a dropped file.`;
    } else {
      go.textContent = "Download the Enron emails";
      hint.textContent = "The public Enron email dataset from Carnegie Mellon University (about 420 MB). It is downloaded once, kept on this computer, then imported like a dropped file.";
    }
  }
  $("#enronGo").addEventListener("click", startEnron);
  dz.addEventListener("click", () => $("#fileInput").click());
  dz.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#fileInput").click(); } });
  $("#fileInput").addEventListener("change", (e) => { upload(e.target.files[0]); e.target.value = ""; });   // the same file can be picked again
  ["dragenter", "dragover"].forEach((t) => dz.addEventListener(t, (e) => { e.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((t) => dz.addEventListener(t, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (e) => upload(e.dataTransfer.files[0]));
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => e.preventDefault());

  // ------------------------------------------------------------------ live connection
  function connect() {
    const es = new EventSource("/api/events");
    es.addEventListener("email", (m) => updateEmail(JSON.parse(m.data)));
    es.addEventListener("activity", (m) => {
      state.activity.unshift(JSON.parse(m.data));
      state.activity.length = Math.min(state.activity.length, 200);
      renderActivity();
    });
    es.addEventListener("trace", () => window.Monitor.changed());   // a run wrote to the log
    es.addEventListener("import", (m) => {   // progress of an email file import, about 4 a second
      const d = JSON.parse(m.data);
      if (!imp.on || !stepsNow().some(([k]) => k === d.phase)) return;
      importProgress(d.phase, d);
    });
    es.addEventListener("setup", (m) => { state.setup = JSON.parse(m.data); cgPending = false; renderSetup(); });
    es.addEventListener("models", (m) => { if (state.setup) { state.setup.models = JSON.parse(m.data); renderSetup(); } });
    es.addEventListener("health", (m) => { const r = JSON.parse(m.data); state.health = state.health.map((c) => (c.id === r.id ? r : c)); renderHealth(); renderSetup(); });
    es.addEventListener("demo", (m) => { state.running = JSON.parse(m.data).running; renderWatch(); });
    es.addEventListener("batch", (m) => { state.batch = JSON.parse(m.data); renderBatch(); });
    es.addEventListener("runner", (m) => { state.runner = JSON.parse(m.data); renderWatch(); });
    es.addEventListener("reset", (m) => {   // a Full reset (data has "deleted")
      const d = m.data ? (() => { try { return JSON.parse(m.data); } catch { return {}; } })() : {};
      if (d && d.deleted) afterReset(); else clearScreens();
    });
    es.onerror = () => { $("#watchText").textContent = "Reconnecting…"; };
    es.onopen = () => renderWatch();
  }

  function showRestart(message) {
    const b = $("#restartBanner");
    b.textContent = message || "";
    b.hidden = !message;
  }

  async function boot() {
    const res = await fetch("/api/state");
    const s = await res.json();
    s.emails.forEach((e) => { state.emails.set(e.id, e); state.order.push(e.id); });
    state.activity = s.activity;
    state.setup = s.setup;
    state.running = s.demo_running;
    state.batch = s.batch;
    state.runner = s.runner || state.runner;
    state.agent = s.agent;
    state.health = s.health;
    renderHealth();
    showRestart(s.restart_needed);
    setInterval(async () => {   // the code on disk can change while the app runs (git pull); new runs are then held
      try { showRestart((await (await fetch("/api/version")).json()).restart_needed); } catch { /* app stopped */ }
    }, 20000);
    $("#agentChip").innerHTML = `<b>Agent</b>${esc(s.agent)}`;
    if (!s.has_map) { $("#mapFrame").hidden = true; $("#mapMissing").hidden = false; }
    window.emailOfRun = (run) => [...state.emails.values()].find((e) => e.result?.trace_id === run);   // for monitor.js
    await window.Monitor.load();
    showTab();
    renderList(); renderActivity(); renderSetup(); renderWatch(); renderBatch();
    connect();
  }
  boot();
})();
