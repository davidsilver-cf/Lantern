// Ready to invest: the total ticked, by pool, to compare with the wire before posting.
(() => {
  const form = document.getElementById("invest-form");
  if (!form) return;
  const boxes = [...form.querySelectorAll('[name="donation"]')], all = document.getElementById("tick-all");
  const out = document.getElementById("ticked"), button = form.querySelector("button.btn");
  const names = JSON.parse(document.getElementById("pool-names").textContent);
  const money = cents => (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
  const show = () => {
    const on = boxes.filter(b => b.checked), pools = {};
    on.forEach(b => b.dataset.pools.trim().split(/\s+/).filter(Boolean).forEach(p => {
      const [id, cents] = p.split(":");
      pools[id] = (pools[id] || 0) + Number(cents);
    }));
    const split = Object.keys(pools).sort((a, b) => names[a].localeCompare(names[b])).map(id => `${names[id]} ${money(pools[id])}`);
    out.textContent = on.length
      ? `${on.length} ticked, ${money(on.reduce((t, b) => t + Number(b.dataset.cents), 0))}${split.length ? ": " + split.join(", ") : ""}`
      : "Nothing ticked yet.";
    all.checked = on.length === boxes.length;
    all.indeterminate = on.length > 0 && on.length < boxes.length;
    if (button && !button.classList.contains("busy")) {
      button.textContent = on.length > 1 ? `Post ${on.length} entries to Campfire` : "Post to Campfire";
    }
  };
  all.addEventListener("change", () => { boxes.forEach(b => { b.checked = all.checked; }); show(); });
  boxes.forEach(b => b.addEventListener("change", show));
  all.hidden = out.hidden = false;
  show();
  window.addEventListener("pageshow", show);
})();
