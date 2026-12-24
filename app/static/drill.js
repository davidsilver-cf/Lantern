// Links to a list on the same page (#pane-don, #history): expand its panel if it's minimized,
// open its Transactions tab and clear its date filter, so the list adds up to the tile's number.
(() => {
  const reveal = hash => {
    const target = hash.length > 1 && document.getElementById(hash.slice(1));
    if (!target) return null;
    const panel = target.closest(".panel");
    if (panel && panel.classList.contains("minimized")) panel.querySelector(".min-toggle").click();
    const tab = document.getElementById(target.id.replace(/^pane-/, "tx-"));
    if (tab && tab.type === "radio") tab.checked = true;
    const all = panel && panel.querySelector('[data-preset="all"]');
    if (all) all.click();
    return target;
  };
  document.addEventListener("click", e => {
    const a = e.target.closest('a[href^="#"]');
    if (a) reveal(a.getAttribute("href"));
  });
  // After collapse.js has put back the minimized panels.
  window.addEventListener("load", () => {
    const target = reveal(location.hash);
    if (target) target.scrollIntoView();
  });
})();
