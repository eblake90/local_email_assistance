/* How it works > EU law check: one simple table from static/eu_law.json (edit that file as gaps get fixed). */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const STATUS = {
    met: { text: "✓ Satisfied", cls: "met" },
    partly: { text: "~ Partly", cls: "partly" },
    no: { text: "✕ Not yet", cls: "no" },
    later: { text: "○ Needed at rollout", cls: "later" },
  };
  let data = null, filter = "all";

  async function render() {
    const box = $("#euPage");
    if (!data) {
      try {
        const r = await fetch("/static/eu_law.json");
        if (!r.ok) throw new Error(String(r.status));
        data = await r.json();
      } catch {
        box.innerHTML = '<div class="card empty">The EU law list is not included in this build.</div>';
        return;
      }
    }
    const rows = data.rows || [];
    const count = (k) => rows.filter((r) => r.status === k).length;
    const shown = rows.filter((r) => filter === "all" || r.status === filter);
    box.innerHTML = `<div class="eu">
      <div class="eu-sum" role="group" aria-label="Filter by status">
        <button data-eu="all" class="${filter === "all" ? "on" : ""}"><b>${rows.length}</b>all</button>
        ${Object.entries(STATUS).map(([k, s]) => `<button data-eu="${k}" class="${filter === k ? "on" : ""}"><b>${count(k)}</b>${esc(s.text.slice(2))}</button>`).join("")}
      </div>
      <div class="card"><div class="table-wrap"><table class="data-table eu-table">
        <thead><tr><th>Law</th><th>Requirement</th><th>Status</th><th>Note</th></tr></thead>
        <tbody>${shown.map((r) => {
          const s = STATUS[r.status] || { text: r.status, cls: "later" };
          return `<tr><td class="law">${esc(r.law)}</td><td class="req">${esc(r.requirement)}</td>
            <td><span class="eu-st ${s.cls}">${esc(s.text)}</span></td><td class="note">${esc(r.note)}</td></tr>`;
        }).join("")}</tbody></table></div></div>
    </div>`;
  }

  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("#euPage [data-eu]");
    if (b) { filter = b.dataset.eu; render(); }
  });

  window.EuLaw = { render };
})();
