// Date filter and paging for long tables (valuation history, transactions tabs).
//
// A container with [data-filterable] holds one toolbar (.tfilter) and any number of
// tables with [data-paged]. Each data row carries data-date="YYYY-MM-DD". The toolbar's
// From/To dates filter every table in the container; each table then shows PAGE rows
// at a time with its own pager. Total rows (tr.total) are re-added from the rows that
// pass the filter, and tab counts follow the filter.
(() => {
  const PAGE = 25;
  const iso = d => d.toISOString().slice(0, 10);

  const parseNum = text => {
    const t = text.replace(/[$,\s]/g, "").replace("−", "-").replace("+", "");
    if (t === "" || t === "—") return null;
    const v = parseFloat(t);
    return isNaN(v) ? null : v;
  };
  const formatLike = (sample, v) => {
    const signed = /^[+−]/.test(sample.trim());
    const dollars = sample.includes("$");
    const decimals = (sample.replace(/[^0-9.]/g, "").split(".")[1] || "").length;
    const body = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
    const sign = v < 0 ? "−" : (signed && v > 0 ? "+" : "");
    return sign + (dollars ? "$" : "") + body;
  };
  // Column position of each cell, counting colspans.
  const positions = row => {
    let at = 0;
    return [...row.cells].map(c => { const p = at; at += c.colSpan || 1; return p; });
  };

  function setup(box) {
    const bar = box.querySelector(".tfilter");
    const from = bar.querySelector("[data-from]"), to = bar.querySelector("[data-to]");
    const summary = bar.querySelector("[data-summary]");
    const tables = [...box.querySelectorAll("table[data-paged]")].map(table => {
      const rows = [...table.querySelectorAll("tr[data-date]")];
      const totals = [...table.querySelectorAll("tr.total")].map(tr => ({
        tr, cells: [...tr.cells].map((c, i) => ({ c, pos: positions(tr)[i], orig: c.textContent }))
          .filter(x => x.c.classList.contains("num") && parseNum(x.orig) !== null),
      }));
      const pager = document.createElement("div");
      pager.className = "pager";
      (table.closest(".wide") || table).after(pager);
      return { table, rows, totals, pager, page: 0, shown: rows };
    });

    const render = t => {
      const pages = Math.max(1, Math.ceil(t.shown.length / PAGE));
      t.page = Math.min(t.page, pages - 1);
      const first = t.page * PAGE, last = Math.min(first + PAGE, t.shown.length);
      const visible = new Set(t.shown.slice(first, last));
      t.rows.forEach(r => { r.hidden = !visible.has(r); });
      t.pager.innerHTML = "";
      if (t.shown.length <= PAGE) {
        if (t.rows.length && !t.shown.length) t.pager.textContent = "Nothing in these dates.";
        return;
      }
      const btn = (label, page, disabled) => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "btn ghost"; b.textContent = label; b.disabled = disabled;
        b.addEventListener("click", () => { t.page = page; render(t); });
        return b;
      };
      const info = document.createElement("span");
      info.className = "muted";
      info.textContent = `${first + 1}–${last} of ${t.shown.length}`;
      t.pager.append(btn("‹ Newer", t.page - 1, t.page === 0), info, btn("Older ›", t.page + 1, t.page >= pages - 1));
    };

    const apply = () => {
      const lo = from.value, hi = to.value;
      tables.forEach(t => {
        t.shown = t.rows.filter(r => (!lo || r.dataset.date >= lo) && (!hi || r.dataset.date <= hi));
        t.page = 0;
        t.totals.forEach(({ cells }) => cells.forEach(({ c, pos, orig }) => {
          if (!lo && !hi) { c.textContent = orig; return; }
          let sum = 0;
          t.shown.forEach(r => {
            const p = positions(r), i = p.indexOf(pos);
            const v = i >= 0 ? parseNum(r.cells[i].textContent) : null;
            if (v !== null) sum += v;
          });
          c.textContent = formatLike(orig, Math.round(sum * 1e6) / 1e6);
        }));
        render(t);
      });
      // Tab counts follow the filter.
      box.querySelectorAll(".tabs label[for]").forEach(label => {
        const pane = box.querySelector("#" + label.htmlFor.replace(/^tx-/, "pane-"));
        const t = tables.find(x => pane && pane.contains(x.table));
        const count = label.querySelector(".count");
        if (t && count) count.textContent = t.shown.length;
      });
      tables.forEach(t => t.table.querySelectorAll("[data-count]").forEach(c => { c.textContent = t.shown.length; }));
      const total = tables.reduce((n, t) => n + t.rows.length, 0);
      summary.textContent = lo || hi ? `Showing ${lo || "the start"} to ${hi || "today"}` : "";
      bar.querySelectorAll("[data-preset]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.preset === active)));
      if (!total) bar.hidden = true;
    };

    let active = "all";
    bar.querySelectorAll("[data-preset]").forEach(b => b.addEventListener("click", () => {
      active = b.dataset.preset;
      const now = new Date();
      if (active === "all") { from.value = ""; to.value = ""; }
      else if (active === "ytd") { from.value = `${now.getFullYear()}-01-01`; to.value = ""; }
      else { const d = new Date(now); d.setMonth(d.getMonth() - parseInt(active, 10)); from.value = iso(d); to.value = ""; }
      apply();
    }));
    [from, to].forEach(i => i.addEventListener("change", () => { active = ""; apply(); }));
    // A tile can link to a list with its dates set, e.g. /gifts?from=2026-01-01.
    if (box.hasAttribute("data-url-dates")) {
      const q = new URLSearchParams(location.search);
      from.value = q.get("from") || ""; to.value = q.get("to") || "";
      if (from.value || to.value) active = from.value === `${new Date().getFullYear()}-01-01` && !to.value ? "ytd" : "";
    }
    apply();
  }

  document.querySelectorAll("[data-filterable]").forEach(setup);
})();
