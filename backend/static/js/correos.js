/* Correos sin leer en Personal: lista, abrir, eliminar (papelera) y deshacer */
(function () {
  "use strict";
  const lista = document.getElementById("mail-list");
  const visor = document.getElementById("mail-view");
  if (!lista || !visor) return;
  const $ = (id) => document.getElementById(id);
  const cuerpo = $("mail-cuerpo");
  let abierto = null; // { correo, fila } que se está viendo

  const crear = (etiqueta, contenido, clase) => {
    const el = document.createElement(etiqueta);
    if (contenido) el.textContent = contenido;
    if (clase) el.className = clase;
    return el;
  };
  const boton = (contenido, clase, alTocar) => {
    const el = crear("button", contenido, clase);
    el.type = "button";
    el.addEventListener("click", alTocar);
    return el;
  };
  const reconectar = (mensaje) => {
    const p = crear("p", mensaje + " ", "agenda-free");
    const a = crear("a", "Volver a conectar");
    a.href = "/mi-panel/correos/conectar";
    p.append(a);
    return p;
  };
  const cuando = (fecha) => {
    const [dia, hora] = fecha.split("T");
    if (dia !== lista.dataset.hoy) return dia.split("-").reverse().slice(0, 2).join("/");
    const [h, m] = hora.split(":").map(Number);
    return `${h % 12 || 12}:${String(m).padStart(2, "0")} ${h < 12 ? "a.m." : "p.m."}`;
  };

  const pedir = async (ruta, metodo) => {
    let r;
    try {
      r = await fetch("/mi-panel/correos" + ruta, { method: metodo || "GET", headers: { Accept: "application/json" } });
    } catch (e) {
      throw new Error("google");
    }
    const datos = await r.json().catch(() => ({}));
    if (!r.ok || r.redirected) throw new Error(datos.error || "google");
    return datos;
  };
  const MOTIVOS = {
    conectar: "Google pide volver a conectar tu Gmail.",
    no_existe: "Ese correo ya no está en Gmail.",
    google: "Gmail no respondió. Intenta de nuevo.",
  };
  const motivo = (e) => (e.message === "conectar" ? reconectar(MOTIVOS.conectar) : crear("p", MOTIVOS[e.message] || MOTIVOS.google, "agenda-free"));

  const quejarse = (fila, e) => {
    fila.querySelectorAll(".mail-row-error").forEach((el) => el.remove());
    const aviso = motivo(e);
    aviso.classList.add("mail-row-error");
    fila.append(aviso);
  };

  const eliminar = async (correo, fila) => {
    fila.classList.add("is-busy");
    try {
      await pedir(`/${correo.id}/eliminar`, "POST");
      const hecho = crear("div", "", "agenda-item mail-gone");
      const deshacer = boton("Deshacer", "mail-note", async () => {
        deshacer.disabled = true;
        try {
          await pedir(`/${correo.id}/recuperar`, "POST");
          hecho.replaceWith(crearFila(correo, true));
        } catch (e) {
          deshacer.disabled = false;
          quejarse(hecho, e);
        }
      });
      hecho.append(crear("span", `En la papelera: ${correo.asunto}`, "agenda-text"), deshacer);
      fila.replaceWith(hecho);
      return true;
    } catch (e) {
      fila.classList.remove("is-busy");
      quejarse(fila, e);
      return false;
    }
  };

  // El correo es contenido ajeno: va en un marco sin scripts, sin formularios y sin
  // acceso a Invagro. Las imágenes de internet avisan que lo abriste; salen si las pides.
  const marco = (html, conImagenes) => {
    const f = document.createElement("iframe");
    f.title = "Contenido del correo";
    f.setAttribute("sandbox", "allow-popups allow-popups-to-escape-sandbox");
    f.referrerPolicy = "no-referrer";
    f.srcdoc = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:${conImagenes ? " https:" : ""}; form-action 'none'"><meta name="referrer" content="no-referrer"><meta name="viewport" content="width=device-width"><base target="_blank"><style>body{margin:12px;font:15px/1.5 system-ui,sans-serif;color:#1c3027;background:#fff;overflow-wrap:anywhere}img{max-width:100%;height:auto}</style>${html}`;
    return f;
  };
  const mostrar = (c) => {
    $("mail-asunto").textContent = c.asunto;
    $("mail-de").textContent = `${c.de}${c.direccion && c.direccion !== c.de ? ` <${c.direccion}>` : ""} · ${cuando(c.fecha)}`;
    $("mail-adjuntos").hidden = !c.adjuntos.length;
    $("mail-adjuntos").textContent = `Adjuntos (ábrelos en Gmail): ${c.adjuntos.join(", ")}`;
    if (c.html) {
      cuerpo.replaceChildren(marco(c.html, false));
      if (/<img|background|url\(/i.test(c.html)) {
        const ver = boton("Mostrar imágenes", "mail-note", () => cuerpo.replaceChildren(marco(c.html, true)));
        cuerpo.prepend(ver);
      }
    } else {
      cuerpo.replaceChildren(crear("div", c.texto || "Este correo no tiene texto que se pueda mostrar aquí. Ábrelo en Gmail.", "mail-plain"));
    }
  };

  const abrir = async (correo, fila) => {
    abierto = { correo, fila };
    $("mail-asunto").textContent = correo.asunto;
    $("mail-de").textContent = correo.de;
    $("mail-gmail").href = correo.url;
    $("mail-adjuntos").hidden = true;
    $("mail-eliminar").disabled = $("mail-sin-leer").disabled = false;
    cuerpo.replaceChildren(crear("p", "Abriendo…", "agenda-free"));
    if (!visor.open) visor.showModal();
    const sigue = () => abierto && abierto.correo.id === correo.id;
    try {
      const completo = await pedir(`/${correo.id}`);
      if (!sigue()) return;
      mostrar(completo);
      await pedir(`/${correo.id}/leido`, "POST");
      fila.classList.add("is-read");
    } catch (e) {
      if (sigue() && !cuerpo.querySelector("iframe,.mail-plain")) cuerpo.replaceChildren(motivo(e));
    }
  };

  const crearFila = (c, completo) => {
    const fila = crear("div", "", "agenda-item mail-row");
    const enlace = crear("a", "", "agenda-text");
    enlace.href = c.url;
    enlace.target = "_blank";
    enlace.rel = "noopener";
    enlace.append(crear("strong", c.de), crear("small", c.asunto));
    const lado = crear("span", "", "agenda-side");
    const anotar = boton("Anotar", "mail-note", () => {
      // Se pasa por sessionStorage para no dejar el asunto en la dirección
      try { sessionStorage.setItem("invagro-anotar", `${c.asunto} (${c.de})`.slice(0, 160)); } catch (e) { /* sin almacenamiento */ }
      window.location.assign("/mi-panel/calendario?nuevo=1");
    });
    anotar.setAttribute("aria-label", `Anotar en la agenda: ${c.asunto}`);
    lado.append(crear("b", cuando(c.fecha)), anotar);
    if (completo) {
      enlace.addEventListener("click", (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        abrir(c, fila);
      });
      const borrar = boton("Eliminar", "mail-note mail-delete", () => eliminar(c, fila));
      borrar.setAttribute("aria-label", `Eliminar: ${c.asunto}`);
      lado.append(borrar);
    }
    fila.append(enlace, lado);
    return fila;
  };

  const cajas = [...document.querySelectorAll("[data-caja]")];
  let caja = "principal";
  const cargar = async (pagina, verMas) => {
    const pedida = caja;
    try {
      const { correos, completo, siguiente } = await pedir(`?caja=${caja}${pagina ? `&pagina=${encodeURIComponent(pagina)}` : ""}`);
      if (pedida !== caja) return; // cambió de pestaña mientras cargaba
      const filas = correos.map((c) => crearFila(c, completo));
      if (!pagina && !filas.length) filas.push(crear("p", "No tienes correos sin leer aquí.", "agenda-free"));
      if (!pagina && !completo) filas.unshift(reconectar("Para leerlos y eliminarlos aquí, Google pide un permiso nuevo."));
      if (siguiente) {
        const mas = boton("Ver más", "secondary-button mail-more", () => {
          mas.disabled = true;
          mas.textContent = "Cargando…";
          cargar(siguiente, mas);
        });
        filas.push(mas);
      }
      if (verMas) verMas.replaceWith(...filas);
      else lista.replaceChildren(...filas);
    } catch (e) {
      if (pedida !== caja) return;
      const aviso = motivo(e);
      if (e.message !== "conectar") aviso.append(boton("Intentar de nuevo", "mail-note", () => cargar(pagina, pagina ? aviso : null)));
      if (verMas) verMas.replaceWith(aviso);
      else lista.replaceChildren(aviso);
    }
  };
  cajas.forEach((b) => b.addEventListener("click", () => {
    caja = b.dataset.caja;
    cajas.forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    lista.replaceChildren(crear("p", "Buscando tus correos…", "agenda-free"));
    cargar();
  }));

  $("mail-cerrar").addEventListener("click", () => visor.close());
  visor.addEventListener("click", (e) => { if (e.target === visor) visor.close(); });
  visor.addEventListener("close", () => { abierto = null; cuerpo.replaceChildren(); });
  $("mail-eliminar").addEventListener("click", async () => {
    const { correo, fila } = abierto;
    $("mail-eliminar").disabled = true;
    await eliminar(correo, fila);
    visor.close();
  });
  $("mail-sin-leer").addEventListener("click", async () => {
    const { correo, fila } = abierto;
    $("mail-sin-leer").disabled = true;
    try {
      await pedir(`/${correo.id}/sin_leer`, "POST");
      fila.classList.remove("is-read");
    } catch (e) {
      quejarse(fila, e);
    }
    visor.close();
  });
  cargar();
})();
