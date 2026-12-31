// Pledge and donor pages open with the invoices Lantern saved last, then read Campfire again and
// swap in whatever changed. If Campfire is slow or refuses, the saved ones stay and the page says so.
(() => {
  const lines = document.querySelectorAll("[data-sync]");
  if (!lines.length) return;
  const say = f => lines.forEach(l => { l.textContent = f(l); });
  const busy = el => el.contains(document.activeElement) && document.activeElement.matches("input, select, textarea");

  const swap = async signal => {
    const res = await fetch(location.href, { signal });
    if (!res.ok || res.redirected) throw new Error("Lantern couldn't redraw the page. Refresh to see the new invoices.");
    const fresh = new DOMParser().parseFromString(await res.text(), "text/html");
    document.querySelectorAll("[data-live]").forEach(el => {
      const now = fresh.getElementById(el.id);
      if (now && now.innerHTML !== el.innerHTML && !busy(el)) el.innerHTML = now.innerHTML;
    });
  };

  const sync = async () => {
    say(() => "Checking Campfire for new invoices and payments…");
    const signal = AbortSignal.timeout(45000);
    try {
      const res = await fetch(lines[0].dataset.sync, { method: "POST", signal });
      if (!res.ok || res.redirected) throw new Error(res.redirected ? "Sign in again." : "Lantern had a problem.");
      const got = await res.json();
      if (!got.ok) throw new Error(got.error);
      if (got.changed) await swap(signal);
      const at = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      say(() => `Up to date with Campfire as of ${at}.`);
    } catch (e) {
      const why = e.name === "TimeoutError" ? "Campfire took too long." : e instanceof TypeError ? "No connection." : e.message;
      say(l => `Couldn't check Campfire just now. ${why}` + (l.dataset.last ? ` Showing what was read ${l.dataset.last}.` : ""));
    }
  };
  // Also runs when Back restores the page as it was left.
  window.addEventListener("pageshow", sync);
})();
