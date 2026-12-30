/* Face ID / huella (passkeys). Uso: InvagroPasskey.entrar(boton, error) y .activar(form, error).
   Cada navegador recuerda si ya se activó, para no ofrecer Face ID donde no funcionaría. */
(function () {
  "use strict";
  const aBytes = (texto) => {
    const b64 = texto.replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4)), (c) => c.charCodeAt(0));
  };
  const aTexto = (buffer) =>
    btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  const MARCA = "invagro-passkey";
  const recordar = () => { try { localStorage.setItem(MARCA, "1"); } catch (e) { /* sin almacenamiento */ } };
  const recordado = () => { try { return localStorage.getItem(MARCA) === "1"; } catch (e) { return false; } };
  const disponible = () => Boolean(window.PublicKeyCredential && navigator.credentials);

  const pedir = async (url, cuerpo) => {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cuerpo || {}),
    });
    const datos = await r.json().catch(() => ({}));
    if (!r.ok || r.redirected) throw new Error(datos.error || "No se pudo completar. Recarga la página e intenta de nuevo.");
    return datos;
  };

  const correr = async (boton, error, tarea) => {
    error.hidden = true;
    boton.disabled = true;
    try {
      const { url } = await tarea();
      recordar();
      window.location.assign(url);
    } catch (e) {
      if (e.name === "InvalidStateError") recordar();
      const mensajes = {
        NotAllowedError: "Se canceló o se acabó el tiempo. Intenta de nuevo.",
        InvalidStateError: "Este equipo ya está activado. Puedes entrar con Face ID o huella.",
      };
      error.textContent = mensajes[e.name] || (e instanceof DOMException ? "Este equipo no pudo usar Face ID o huella." : e.message);
      error.hidden = false;
      boton.disabled = false;
    }
  };

  window.InvagroPasskey = {
    disponible,
    recordar,
    activado: () => disponible() && recordado(),
    entrar: (boton, error) =>
      correr(boton, error, async () => {
        const o = await pedir("/login/passkey/opciones");
        o.challenge = aBytes(o.challenge);
        delete o.allowCredentials;
        const c = await navigator.credentials.get({ publicKey: o });
        return pedir("/login/passkey", {
          id: c.id, rawId: aTexto(c.rawId), type: c.type,
          response: {
            clientDataJSON: aTexto(c.response.clientDataJSON),
            authenticatorData: aTexto(c.response.authenticatorData),
            signature: aTexto(c.response.signature),
            userHandle: c.response.userHandle ? aTexto(c.response.userHandle) : null,
          },
        });
      }),
    activar: (form, error) =>
      correr(form.querySelector("button"), error, async () => {
        const o = await pedir("/ajustes/acceso/opciones", { password: form.password.value });
        o.challenge = aBytes(o.challenge);
        o.user.id = aBytes(o.user.id);
        o.excludeCredentials = (o.excludeCredentials || []).map((c) => ({ ...c, id: aBytes(c.id) }));
        const c = await navigator.credentials.create({ publicKey: o });
        return pedir("/ajustes/acceso/agregar", {
          id: c.id, rawId: aTexto(c.rawId), type: c.type,
          response: {
            clientDataJSON: aTexto(c.response.clientDataJSON),
            attestationObject: aTexto(c.response.attestationObject),
          },
        });
      }),
  };
})();
