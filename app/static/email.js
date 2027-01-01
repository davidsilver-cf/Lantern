// "Open in my email app": hands the message as it stands in the form, with the receipt under it, to the
// person's own mail program. Lantern doesn't send or record anything for it.
(() => {
  const button = document.querySelector("[data-mailto]");
  if (!button) return;
  const form = button.form;
  button.addEventListener("click", () => {
    const text = form.elements.body.value.trim() + "\n\n----------\n\n" + document.getElementById("receipt-text").value;
    const to = form.elements.to.value.split(/[,;]/).map(a => encodeURIComponent(a.trim()).replace(/%40/g, "@")).filter(Boolean).join(",");
    window.open("mailto:" + to + "?subject=" + encodeURIComponent(form.elements.subject.value)
      + "&body=" + encodeURIComponent(text.replace(/\r?\n/g, "\r\n")), "_self");
  });
})();
