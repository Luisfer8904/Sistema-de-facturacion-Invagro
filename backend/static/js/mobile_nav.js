/* ============================================================
 * mobile_nav.js
 * Sistema Invagro · Navegación móvil
 *
 * Inyecta un botón hamburguesa en el topbar y convierte el
 * sidebar lateral en un "drawer" deslizable cuando la pantalla
 * es pequeña. No requiere cambios en plantillas individuales.
 * ============================================================ */
(function () {
  if (window.__invagroMobileNavInit) return;
  window.__invagroMobileNavInit = true;

  var drawerMedia = window.matchMedia("(max-width: 1180px)");

  function init() {
    var sidebar = document.querySelector(".sidebar");
    var topbar = document.querySelector(".topbar");

    // Si la página no tiene sidebar/topbar (ej. login, landing), no hacemos nada
    if (!sidebar || !topbar) return;

    // ----- 0) Inyectar link "Usuarios" si el rol es admin y no existe ya -----
    if (document.body.classList.contains("role-admin")) {
      var nav = sidebar.querySelector(".sidebar-nav");
      var yaExiste = sidebar.querySelector('a[href="/usuarios"]');
      if (nav && !yaExiste) {
        var ajustes = sidebar.querySelector('a[href="/ajustes"]');
        var link = document.createElement("a");
        link.className = "nav-item";
        link.href = "/usuarios";
        if (window.location.pathname.indexOf("/usuarios") === 0) {
          link.classList.add("active");
        }
        link.innerHTML =
          '<svg class="nav-icon" xmlns="http://www.w3.org/2000/svg" fill="none" ' +
          'viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8">' +
          '<path stroke-linecap="round" stroke-linejoin="round" d="M15 19.128a9.38 9.38 0 0 0 2.625.372 9.337 9.337 0 0 0 4.121-.952 4.125 4.125 0 0 0-7.533-2.493M15 19.128v-.003c0-1.113-.285-2.16-.786-3.07M15 19.128v.106A12.318 12.318 0 0 1 8.624 21c-2.331 0-4.512-.645-6.374-1.766l-.001-.109a6.375 6.375 0 0 1 11.964-3.07M12 6.375a3.375 3.375 0 1 1-6.75 0 3.375 3.375 0 0 1 6.75 0Zm8.25 2.25a2.625 2.625 0 1 1-5.25 0 2.625 2.625 0 0 1 5.25 0Z"/>' +
          '</svg><span class="nav-text">Usuarios</span>';
        if (ajustes) {
          nav.insertBefore(link, ajustes);
        } else {
          nav.appendChild(link);
        }
      }
    }

    // ----- 1) Crear el botón hamburguesa -----
    var btn = document.createElement("button");
    btn.className = "mobile-menu-toggle";
    btn.type = "button";
    btn.setAttribute("aria-label", "Abrir menú");
    btn.setAttribute("aria-expanded", "false");
    btn.innerHTML =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M3 6h18M3 12h18M3 18h18"/></svg>';

    var topbarLeft = topbar.querySelector(".topbar-left");
    if (topbarLeft) {
      topbarLeft.insertBefore(btn, topbarLeft.firstChild);
    } else {
      topbar.insertBefore(btn, topbar.firstChild);
    }

    // ----- 2) Crear backdrop (capa oscura detrás del drawer) -----
    var backdrop = document.createElement("div");
    backdrop.className = "mobile-sidebar-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    document.body.appendChild(backdrop);

    // ----- 3) Funciones para abrir/cerrar -----
    function open() {
      document.body.classList.add("sidebar-open");
      btn.setAttribute("aria-expanded", "true");
    }
    function close() {
      document.body.classList.remove("sidebar-open");
      btn.setAttribute("aria-expanded", "false");
    }
    function toggle(e) {
      if (e) e.stopPropagation();
      if (document.body.classList.contains("sidebar-open")) close();
      else open();
    }

    // ----- 4) Eventos -----
    btn.addEventListener("click", toggle);
    backdrop.addEventListener("click", close);

    // En escritorio el menú permanece fijo; en móvil se cierra tras navegar.
    var navLinks = sidebar.querySelectorAll(".nav-item, a[href]");
    for (var i = 0; i < navLinks.length; i++) {
      navLinks[i].addEventListener("click", function () {
        // Solo cierra si estamos en modo móvil (drawer activo)
        if (drawerMedia.matches) close();
      });
    }

    // Cerrar con tecla Escape
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && document.body.classList.contains("sidebar-open")) {
        close();
      }
    });

    // Si la ventana se agranda y entramos en desktop, cerrar el drawer
    window.addEventListener("resize", function () {
      if (!drawerMedia.matches && document.body.classList.contains("sidebar-open")) {
        close();
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  // ============================================================
  // Tablas en celular: convierte filas en tarjetas con etiqueta.
  // Solo actúa en tablas cuya cabecera queda apilada en celular
  // (las pantallas que ya tienen diseño móvil propio no se tocan).
  // ============================================================
  var tableMedia = window.matchMedia("(max-width: 720px)");

  function labelTables() {
    var headers = document.querySelectorAll(".table-header");
    for (var h = 0; h < headers.length; h++) {
      var header = headers[h];
      var parent = header.parentElement;
      if (!parent || parent.getAttribute("data-mobile-labeled") === "1") continue;
      var labels = [];
      for (var c = 0; c < header.children.length; c++) {
        labels.push((header.children[c].textContent || "").trim());
      }
      var rows = parent.querySelectorAll(":scope > .table-row");
      for (var r = 0; r < rows.length; r++) {
        var cells = rows[r].children;
        if (cells.length !== labels.length) continue;
        var first = (cells[0].textContent || "").trim();
        var isEmpty = /^(sin |no hay)/i.test(first);
        if (isEmpty) rows[r].classList.add("mobile-empty-row");
        for (var k = 0; k < cells.length; k++) {
          if (labels[k]) cells[k].setAttribute("data-label", labels[k]);
          var txt = (cells[k].textContent || "").trim();
          if ((txt === "-" || txt === "") && !cells[k].querySelector("a, button, img, svg, input, select")) {
            cells[k].classList.add("mobile-cell-empty");
          }
        }
      }
      parent.setAttribute("data-mobile-labeled", "1");
    }
  }

  function updateTableCards() {
    var headers = document.querySelectorAll(".table-header");
    for (var h = 0; h < headers.length; h++) {
      var header = headers[h];
      var parent = header.parentElement;
      if (!parent) continue;
      if (!tableMedia.matches) {
        parent.classList.remove("mobile-table-cards");
        continue;
      }
      if (parent.classList.contains("mobile-table-cards")) continue;
      // Cabecera apilada = la pantalla no tiene diseño móvil propio.
      var a = header.children[0];
      var b = header.children[1];
      var stacked =
        a && b &&
        getComputedStyle(header).display !== "none" &&
        b.getBoundingClientRect().top > a.getBoundingClientRect().top + 4;
      if (stacked) parent.classList.add("mobile-table-cards");
    }
  }

  function initTables() {
    labelTables();
    updateTableCards();
    if (tableMedia.addEventListener) {
      tableMedia.addEventListener("change", updateTableCards);
    } else if (tableMedia.addListener) {
      tableMedia.addListener(updateTableCards);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTables);
  } else {
    initTables();
  }
  // ============================================================
  // Instalar como app: botón en el menú lateral (solo si aún no
  // está instalada). Android usa el aviso del navegador; en iPhone
  // se muestran los pasos de "Agregar a inicio".
  // ============================================================
  var deferredInstall = null;
  var isStandalone =
    (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) ||
    window.navigator.standalone === true;
  var isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  window.addEventListener("beforeinstallprompt", function (e) {
    e.preventDefault();
    deferredInstall = e;
    showInstallButton();
  });
  window.addEventListener("appinstalled", function () {
    deferredInstall = null;
    var b = document.querySelector(".install-app-button");
    if (b) b.remove();
  });

  function showInstallHelp() {
    var old = document.querySelector(".install-app-help");
    if (old) { old.remove(); return; }
    var box = document.createElement("div");
    box.className = "install-app-help";
    box.setAttribute("role", "dialog");
    box.innerHTML =
      '<strong>Instalar Invagro</strong>' +
      (isIOS
        ? '<p>En Safari toca <b>Compartir</b> (el cuadro con la flecha) y luego <b>Agregar a inicio</b>.</p>'
        : '<p>Abre el menú del navegador (⋮) y elige <b>Instalar app</b> o <b>Agregar a la pantalla principal</b>.</p>') +
      '<button type="button">Entendido</button>';
    box.querySelector("button").addEventListener("click", function () { box.remove(); });
    document.body.appendChild(box);
  }

  function showInstallButton() {
    if (isStandalone) return;
    var footer = document.querySelector(".app-sidebar-footer");
    if (!footer || footer.querySelector(".install-app-button")) return;
    if (!deferredInstall && !isIOS) return;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "nav-item install-app-button";
    btn.innerHTML = '<span class="app-nav-emoji" aria-hidden="true">📲</span><span class="nav-text">Instalar app</span>';
    btn.addEventListener("click", function () {
      if (deferredInstall) {
        deferredInstall.prompt();
        deferredInstall.userChoice.then(function () { deferredInstall = null; });
      } else {
        showInstallHelp();
      }
    });
    footer.insertBefore(btn, footer.firstChild);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", showInstallButton);
  } else {
    showInstallButton();
  }
})();
