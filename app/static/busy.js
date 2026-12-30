// Shows at once that a click registered: the button gets a spinner and says what it's doing, and
// a second submit is ignored until the next page arrives. The server also guards the calls that
// create things in Campfire; this is what the person sees.
(() => {
  const GIVE_UP = 90000; // No page by then (Stop pressed, connection dropped): let them try again.
  let sending = false, timer = null;

  const wording = b => {
    if (b.dataset.busy) return b.dataset.busy;
    const text = b.textContent;
    if (/\b(to|in) Campfire/.test(text)) return "Sending to Campfire…";
    if (/from Campfire/.test(text)) return "Reading from Campfire…";
    return "Working…";
  };
  const mark = b => {
    if (b.classList.contains("busy")) return;
    b.dataset.label = b.textContent;
    b.style.minWidth = b.getBoundingClientRect().width + "px"; // Don't shrink under the pointer.
    b.textContent = wording(b);
    b.classList.add("busy");
    b.setAttribute("aria-busy", "true");
  };
  const reset = () => {
    clearTimeout(timer);
    sending = false;
    document.querySelectorAll(".busy").forEach(b => {
      b.textContent = b.dataset.label;
      delete b.dataset.label;
      b.style.minWidth = "";
      b.classList.remove("busy");
      b.removeAttribute("aria-busy");
    });
  };
  const start = b => {
    if (b) mark(b);
    clearTimeout(timer);
    timer = setTimeout(reset, GIVE_UP);
  };

  // The button is never disabled: a disabled button's name and value (Save or Preview) wouldn't be sent.
  document.addEventListener("submit", e => {
    if (e.defaultPrevented) return;
    if (sending) { e.preventDefault(); return; }
    sending = e.target.getAttribute("method") === "post"; // Not .method: the gift form has a field by that name. Lists and reports can be asked for again.
    start(e.submitter);
  });

  // Links that look like buttons. Downloads and new tabs leave this page where it is.
  document.addEventListener("click", e => {
    const a = e.target.closest("a.btn[href]");
    if (!a || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    if (sending) { e.preventDefault(); return; } // Leaving now would hide how the submit turned out.
    if (a.target || a.hasAttribute("download") || a.getAttribute("href").startsWith("#") || /\.csv$/.test(a.pathname)) return;
    start(a);
  });

  // The Back button can bring this page back exactly as it was left, spinner included.
  window.addEventListener("pageshow", e => { if (e.persisted) reset(); });
})();
