// A job too long for one request: the page comes back with its progress and sends the next part itself.
(() => {
  const form = document.querySelector("form[data-auto]");
  if (form) window.addEventListener("load", () => setTimeout(() => form.requestSubmit(), 300));
})();
