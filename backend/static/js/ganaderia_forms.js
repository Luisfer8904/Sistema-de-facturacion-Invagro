/* Evita registros dobles si se toca dos veces el botón de guardar. */
document.addEventListener("submit", function (event) {
  const form = event.target;
  if (!form.closest(".ganaderia-modal") || event.defaultPrevented) return;
  if (form.dataset.sent) { event.preventDefault(); return; }
  form.dataset.sent = "1";
  const button = form.querySelector("button[type=submit]");
  if (button) button.textContent = "Guardando…";
});
window.addEventListener("pageshow", function (event) {
  if (event.persisted) window.location.reload();
});
