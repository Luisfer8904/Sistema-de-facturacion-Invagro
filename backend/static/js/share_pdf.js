/* ============================================================
 * share_pdf.js · Sistema Invagro
 * Enviar PDFs por WhatsApp como ARCHIVO PDF (no como enlace).
 *
 * - En celular (o la app instalada) se abre el menú de compartir
 *   con el PDF adjunto: eliges WhatsApp y el contacto, y el cliente
 *   recibe el archivo. Si el PDF aún se está descargando, se espera
 *   a que esté listo en vez de mandar un enlace.
 * - En iPhone se comparte solo el archivo, porque WhatsApp en iOS
 *   descarta el PDF cuando va acompañado de texto.
 * - En computadora se descarga el PDF y se abre el chat de WhatsApp
 *   (del número del cliente si lo hay) con el mensaje, para
 *   arrastrar el archivo al chat.
 * - Solo en celulares viejos que no pueden compartir archivos se
 *   manda el mensaje con el enlace al PDF.
 *
 * Uso:
 *   InvagroShare.prepare(pdfUrl, "Factura 000-001.pdf");   // al generar el PDF
 *   InvagroShare.send({ url, filename, message, phone });   // en el clic del botón
 * ============================================================ */
(function () {
  if (window.InvagroShare) return;

  var files = {};   // url absoluta -> File listo
  var pending = {}; // url absoluta -> Promise
  var busy = false;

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

  function isIOS() {
    var ua = navigator.userAgent || "";
    return /iPad|iPhone|iPod/.test(ua) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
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

  function useShareSheet() {
    return isTouchDevice() && canShareFiles();
  }

  function toast(text) {
    var el = document.getElementById("invagro-share-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "invagro-share-toast";
      el.setAttribute("role", "status");
      el.style.cssText =
        "position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:99999;" +
        "max-width:90vw;padding:12px 18px;border-radius:12px;background:#1f2d1f;color:#fff;" +
        "font-size:15px;line-height:1.35;box-shadow:0 6px 20px rgba(0,0,0,.25);text-align:center;";
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.style.display = "block";
    clearTimeout(el._timer);
    el._timer = setTimeout(function () { el.style.display = "none"; }, 6000);
  }

  // Descarga el PDF en segundo plano para que al tocar "Enviar"
  // el menú de compartir se abra al instante.
  function prepare(url, filename) {
    if (!url || !useShareSheet()) return Promise.resolve(null);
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

  function whatsappLink(text, phone) {
    var number = normalizePhone(phone);
    return "https://wa.me/" + (number || "") + "?text=" + encodeURIComponent(text || "");
  }

  function openWindow(link) {
    var win = window.open(link, "_blank");
    if (!win) window.location.href = link;
  }

  function shareFile(file, message) {
    var data = { files: [file] };
    // WhatsApp en iPhone pierde el PDF si se comparte junto con texto.
    if (message && !isIOS()) data.text = message;
    return navigator.share(data);
  }

  function shareOnPhone(abs, options) {
    var file = files[abs];
    var waiting = !file;
    if (waiting) toast("Preparando el PDF...");
    var ready = file ? Promise.resolve(file) : prepare(abs, options.filename);
    return ready.then(function (readyFile) {
      if (!readyFile) {
        toast("No se pudo preparar el PDF. Revisa la conexión e intenta de nuevo.");
        return;
      }
      return shareFile(readyFile, options.message)
        .then(function () {
          var el = document.getElementById("invagro-share-toast");
          if (el) el.style.display = "none";
        })
        .catch(function (err) {
          if (err && err.name === "AbortError") return; // cerró el menú
          if (err && err.name === "NotAllowedError" && waiting) {
            // El navegador pide un toque nuevo después de descargar.
            toast("El PDF está listo. Toca Enviar otra vez.");
            return;
          }
          toast("No se pudo abrir el menú de compartir. Intenta de nuevo.");
        });
    });
  }

  function sendFromComputer(abs, options) {
    // Descargar el PDF y abrir el chat para adjuntarlo.
    var link = document.createElement("a");
    link.href = abs;
    link.download = cleanName(options.filename);
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    link.remove();
    openWindow(whatsappLink(options.message, options.phone));
    toast("El PDF se descargó. Arrástralo al chat de WhatsApp para enviarlo.");
  }

  function send(options) {
    options = options || {};
    if (!options.url) {
      alert("Primero genera el PDF para poder enviarlo.");
      return;
    }
    var abs = absolute(options.url);

    if (useShareSheet()) {
      if (busy) return;
      busy = true;
      shareOnPhone(abs, options).then(
        function () { busy = false; },
        function () { busy = false; }
      );
      return;
    }

    if (isTouchDevice()) {
      // Celular sin soporte para compartir archivos: único camino es el enlace.
      var text = options.message ? options.message + "\n" + abs : abs;
      openWindow(whatsappLink(text, options.phone));
      return;
    }

    sendFromComputer(abs, options);
  }

  window.InvagroShare = {
    prepare: prepare,
    send: send,
    normalizePhone: normalizePhone,
  };
})();
