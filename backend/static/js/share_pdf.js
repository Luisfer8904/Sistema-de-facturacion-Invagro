/* ============================================================
 * share_pdf.js · Sistema Invagro
 * Enviar PDFs por WhatsApp de forma directa.
 *
 * - En celular (o la app instalada) comparte el ARCHIVO PDF:
 *   se abre el menú de compartir, eliges WhatsApp y el contacto,
 *   y el cliente recibe el PDF adjunto (no un enlace).
 * - En computadora, o si el celular no permite compartir
 *   archivos, abre WhatsApp con el mensaje y el enlace al PDF.
 *   Si hay teléfono, abre directo el chat de ese número.
 *
 * Uso:
 *   InvagroShare.prepare(pdfUrl, "Factura 000-001.pdf");   // al generar el PDF
 *   InvagroShare.send({ url, filename, message, phone });   // en el clic del botón
 * ============================================================ */
(function () {
  if (window.InvagroShare) return;

  var files = {};   // url absoluta -> File listo
  var pending = {}; // url absoluta -> Promise

  function absolute(url) {
    try { return new URL(url, window.location.origin).toString(); } catch (e) { return url; }
  }

  function normalizePhone(raw) {
    var digits = String(raw || "").replace(/\D/g, "");
    if (digits.length === 8) digits = "504" + digits; // número de Honduras sin código
    return digits;
  }

  function cleanName(name) {
    var base = String(name || "documento").replace(/[\\/:*?"<>|]+/g, "-").trim();
    return /\.pdf$/i.test(base) ? base : base + ".pdf";
  }

  function isTouchDevice() {
    return (window.matchMedia && window.matchMedia("(pointer: coarse)").matches) ||
      (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
  }

  function canShareFiles() {
    if (!navigator.share || !navigator.canShare || typeof File === "undefined") return false;
    try {
      var probe = new File([new Blob(["%PDF"], { type: "application/pdf" })], "x.pdf", { type: "application/pdf" });
      return navigator.canShare({ files: [probe] });
    } catch (e) {
      return false;
    }
  }

  // Descarga el PDF en segundo plano para que al tocar "Enviar"
  // el menú de compartir se abra al instante.
  function prepare(url, filename) {
    if (!url || !isTouchDevice() || !canShareFiles()) return Promise.resolve(null);
    var abs = absolute(url);
    if (files[abs]) return Promise.resolve(files[abs]);
    if (pending[abs]) return pending[abs];
    pending[abs] = fetch(abs, { credentials: "same-origin" })
      .then(function (res) {
        if (!res.ok) throw new Error("pdf " + res.status);
        return res.blob();
      })
      .then(function (blob) {
        var file = new File([blob], cleanName(filename), { type: "application/pdf" });
        files[abs] = file;
        return file;
      })
      .catch(function () {
        delete pending[abs];
        return null;
      });
    return pending[abs];
  }

  function openWhatsappLink(abs, message, phone) {
    var text = message ? message + "\n" + abs : abs;
    var number = normalizePhone(phone);
    var link = "https://wa.me/" + (number || "") + "?text=" + encodeURIComponent(text);
    var win = window.open(link, "_blank");
    if (!win) window.location.href = link;
  }

  function send(options) {
    options = options || {};
    if (!options.url) {
      alert("Primero genera el PDF para poder enviarlo.");
      return;
    }
    var abs = absolute(options.url);
    var file = files[abs];

    if (file && isTouchDevice() && canShareFiles()) {
      var data = { files: [file] };
      if (options.message) data.text = options.message;
      navigator.share(data).catch(function (err) {
        if (err && err.name === "AbortError") return; // el usuario cerró el menú
        openWhatsappLink(abs, options.message, options.phone);
      });
      return;
    }

    // Si el PDF aún se está descargando, empezar ya y usar el enlace.
    prepare(abs, options.filename);
    openWhatsappLink(abs, options.message, options.phone);
  }

  window.InvagroShare = {
    prepare: prepare,
    send: send,
    normalizePhone: normalizePhone,
  };
})();
