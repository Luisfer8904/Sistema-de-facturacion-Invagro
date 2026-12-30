"""
seguridad_correo.py · Sistema Invagro

1) Entrada con Face ID / huella (passkeys, WebAuthn) para el portal interno. Es
   opcional: la contraseña sigue abriendo el sistema igual que siempre.
2) Correos sin leer de Gmail en Personal: verlos, abrirlos y mandarlos a la
   papelera. Usa gmail.modify. Google incluye en ese permiso redactar y enviar,
   pero aquí no hay nada que envíe ni que borre definitivamente. El contenido no
   se guarda en la base ni en el servidor.

El secreto y el permiso de Google se guardan cifrados con una clave derivada de
SECRET_KEY.
"""

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr

import requests
import webauthn
from cryptography.fernet import Fernet, InvalidToken
from flask import jsonify, redirect, render_template, request, session, url_for
from sqlalchemy.exc import SQLAlchemyError
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from werkzeug.security import check_password_hash

from auth_helpers import admin_required, current_user, current_user_id
from models import GmailConexion, Passkey, User, db

# ---------- Cifrado ----------


def _fernet(app):
    clave = hashlib.sha256(b"invagro:secretos:v1:" + app.config["SECRET_KEY"].encode()).digest()
    return Fernet(base64.urlsafe_b64encode(clave))


def cifrar(app, texto):
    return _fernet(app).encrypt(texto.encode()).decode()


def descifrar(app, texto):
    """Devuelve el texto o None si la clave cambió o el dato está dañado."""
    try:
        return _fernet(app).decrypt((texto or "").encode()).decode()
    except (InvalidToken, ValueError):
        return None


def _nombre_equipo(agente):
    for pista, nombre in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                          ("Macintosh", "Mac"), ("Windows", "Windows")):
        if pista in (agente or ""):
            return nombre
    return "Equipo"


# ---------- Gmail ----------

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
SITIO = "https://invagrohn.com"
ESPERA = (4, 6)  # segundos: conectar, responder
POR_PAGINA = 10
# Pestañas de Gmail que se muestran: (nombre en la búsqueda, etiqueta)
CAJAS = {
    "principal": ("primary", "CATEGORY_PERSONAL"),
    "notificaciones": ("updates", "CATEGORY_UPDATES"),
}


MAX_CUERPO = 1_500_000  # letras; un correo más grande se abre en Gmail
ID_CORREO = re.compile(r"[0-9a-f]{8,32}")
# Lo único que Invagro puede cambiar en Gmail. "recuperar" devuelve a la bandeja.
ACCIONES = {
    "eliminar": [("trash", None)],
    "recuperar": [("untrash", None), ("modify", {"addLabelIds": ["INBOX", "UNREAD"]})],
    "leido": [("modify", {"removeLabelIds": ["UNREAD"]})],
    "sin_leer": [("modify", {"addLabelIds": ["UNREAD"]})],
}


class PermisoVencido(Exception):
    """Google ya no acepta el permiso: hay que volver a conectar."""


class CorreoNoExiste(Exception):
    """El correo ya no está en Gmail."""


def _token_acceso(client_id, client_secret, refresh_token):
    """(token, completo). Las conexiones viejas solo permiten ver la lista."""
    r = requests.post(GOOGLE_TOKEN, timeout=ESPERA, data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    })
    if r.status_code in (400, 401):
        raise PermisoVencido()
    r.raise_for_status()
    datos = r.json()
    return datos["access_token"], GMAIL_SCOPE in datos.get("scope", "").split()


def _gmail(token, ruta, params=None, enviar=None):
    """GET, o POST si se pasa `enviar` (dict, puede ir vacío)."""
    opciones = {"timeout": ESPERA, "headers": {"Authorization": f"Bearer {token}"}}
    if enviar is None:
        r = requests.get(f"{GMAIL_API}{ruta}", params=params, **opciones)
    else:
        r = requests.post(f"{GMAIL_API}{ruta}", json=enviar, **opciones)
    if r.status_code == 401:
        raise PermisoVencido()
    if r.status_code == 404:
        raise CorreoNoExiste()
    r.raise_for_status()
    return r.json()


def _resumen(m, correo):
    cab = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
    nombre, direccion = parseaddr(cab.get("from", ""))
    fecha = datetime.fromtimestamp(int(m.get("internalDate", 0)) / 1000, timezone.utc) - timedelta(hours=6)
    return {
        "id": m["id"],
        "de": (nombre or direccion or "Sin remitente")[:80],
        "direccion": direccion[:120],
        "asunto": (cab.get("subject") or "(sin asunto)")[:300],
        "fecha": fecha.strftime("%Y-%m-%dT%H:%M"),
        "url": "https://mail.google.com/mail/?" + urllib.parse.urlencode({"authuser": correo})
               + "#all/" + urllib.parse.quote(m.get("threadId", "")),
    }


def _texto_parte(parte):
    datos = (parte.get("body") or {}).get("data") or ""
    try:
        crudo = base64.urlsafe_b64decode(datos + "=" * (-len(datos) % 4))
    except (binascii.Error, ValueError):
        return ""
    cab = Message()
    for h in parte.get("headers", []):
        if h["name"].lower() == "content-type":
            cab["Content-Type"] = h["value"].replace("\r", " ").replace("\n", " ")
    for juego in ("utf-8", cab.get_content_charset()):
        try:
            return crudo.decode(juego or "latin-1")
        except (UnicodeDecodeError, LookupError):
            continue
    return crudo.decode("latin-1")


def leer_correo(token, id_correo, correo):
    """Un correo completo. El HTML va sin tocar: solo se muestra en un marco aislado."""
    m = _gmail(token, f"/messages/{id_correo}", {"format": "full"})
    cuerpo, adjuntos, pendientes = {}, [], [m.get("payload") or {}]
    while pendientes:
        parte = pendientes.pop(0)
        tipo = parte.get("mimeType", "")
        if parte.get("filename"):
            adjuntos.append(parte["filename"][:120])
        elif tipo in ("text/plain", "text/html"):
            cuerpo.setdefault(tipo, _texto_parte(parte))
        elif tipo != "message/rfc822":
            pendientes = parte.get("parts", []) + pendientes
    html, texto = cuerpo.get("text/html", ""), cuerpo.get("text/plain", "")
    return {
        **_resumen(m, correo), "adjuntos": adjuntos[:20],
        "html": html if len(html) <= MAX_CUERPO else "", "texto": texto[:MAX_CUERPO],
    }


def leer_correos(token, correo, completo, caja="principal", pagina=None):
    """Una página de correos sin leer de la bandeja, igual que la pestaña de Gmail."""
    busqueda, etiqueta = CAJAS[caja]
    if completo:
        filtro = [("q", f"in:inbox is:unread category:{busqueda}")]
    else:  # el permiso viejo no deja buscar, solo filtrar por etiqueta
        filtro = [("labelIds", "INBOX"), ("labelIds", "UNREAD"), ("labelIds", etiqueta)]
    datos = _gmail(token, "/messages", filtro + [("maxResults", POR_PAGINA)] + ([("pageToken", pagina)] if pagina else []))

    def detalle(m):
        try:
            return _gmail(token, f"/messages/{m['id']}", [
                ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject"),
            ])
        except CorreoNoExiste:
            return None  # lo borraron mientras se armaba la lista

    with ThreadPoolExecutor(max_workers=5) as grupo:
        mensajes = [m for m in grupo.map(detalle, datos.get("messages", [])) if m]
    filas = sorted((_resumen(m, correo) for m in mensajes), key=lambda f: f["fecha"], reverse=True)
    return {"correos": filas, "siguiente": datos.get("nextPageToken"), "completo": completo}


# ---------- Rutas ----------

RETO_VENCE = 300  # segundos para completar Face ID
MENSAJES = {
    "password": ("La contraseña no es correcta.", True),
    "agregado": ("Listo. Ya puedes entrar con Face ID o tu huella. Tu contraseña también sigue sirviendo.", False),
    "equipo_quitado": ("Equipo quitado. Sus sesiones abiertas ya no sirven.", False),
    "datos": ("Revisa los datos: copia completos el ID de cliente y el secreto.", True),
    "google": ("Google no completó la conexión. Intenta de nuevo.", True),
    "permiso": ("Falta el permiso para leer los correos. Vuelve a conectar y márcalo en la pantalla de Google.", True),
    "desconectado": ("Gmail desconectado.", False),
    "error": ("No se pudo guardar. Intenta de nuevo.", True),
}


def registrar(app):
    def guardar():
        try:
            db.session.commit()
            return True
        except SQLAlchemyError:
            db.session.rollback()
            return False

    def base_sitio():
        # Fija en producción: detrás de Cloudflare la app se ve a sí misma como http
        return SITIO if app.config["FLASK_ENV"] == "production" else request.url_root.rstrip("/")

    def rp_id():
        return urllib.parse.urlsplit(base_sitio()).hostname

    def origenes():
        base = base_sitio()
        return [base, base.replace("https://", "https://www.")] if base == SITIO else [base]

    def passkeys_de(usuario_id):
        return Passkey.query.filter_by(usuario_id=usuario_id).order_by(Passkey.id).all()

    def nuevo_reto(clave):
        reto = secrets.token_bytes(32)
        session[clave] = [bytes_to_base64url(reto), int(time.time()) + RETO_VENCE]
        return reto

    def tomar_reto(clave):
        reto, vence = session.pop(clave, None) or ("", 0)
        return reto if vence > time.time() else None

    # ----- Entrada -----
    def abrir_sesion(user, passkey_id):
        session.clear()
        session.permanent = True
        session["user"] = user.username
        session["portal_target"] = "interno"
        session["user_id"] = user.id
        session["rol"] = user.rol or "admin"
        session["passkey"] = passkey_id

    @app.post("/login/passkey/opciones")
    def login_passkey_opciones():
        opciones = webauthn.generate_authentication_options(
            rp_id=rp_id(), challenge=nuevo_reto("reto_entrar"),
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return app.response_class(webauthn.options_to_json(opciones), mimetype="application/json")

    @app.post("/login/passkey")
    def login_passkey():
        reto = tomar_reto("reto_entrar")
        datos = request.get_json(silent=True)
        fallo = jsonify(error="No se pudo entrar. Intenta de nuevo o usa tu contraseña."), 400
        if not reto or not isinstance(datos, dict):
            return fallo
        passkey = Passkey.query.filter_by(credencial=str(datos.get("id", ""))[:255]).first()
        user = db.session.get(User, passkey.usuario_id) if passkey else None
        if not user or not user.activo or (user.rol or "admin") != "admin" or passkey.ultimo_reto == reto:
            return fallo
        try:
            ok = webauthn.verify_authentication_response(
                credential=datos, expected_challenge=base64url_to_bytes(reto),
                expected_rp_id=rp_id(), expected_origin=origenes(),
                credential_public_key=base64url_to_bytes(passkey.clave_publica),
                credential_current_sign_count=passkey.contador or 0,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError):
            app.logger.warning("Passkey: verificación rechazada")
            return fallo
        passkey.contador, passkey.ultimo_reto, passkey.usado = ok.new_sign_count, reto, datetime.utcnow()
        if not guardar():
            return fallo
        # Si ya estaba adentro con contraseña, viene de Personal a ver sus correos
        destino = "mi_panel_correos" if session.get("user_id") == user.id else "dashboard"
        abrir_sesion(user, passkey.id)
        return jsonify(url=url_for(destino))

    @app.before_request
    def exigir_passkey():
        """Cierra las sesiones que se abrieron con un equipo ya quitado."""
        if session.get("portal_target") != "interno" or not session.get("passkey"):
            return None
        if request.path.startswith("/static/") or request.endpoint in ("login", "logout"):
            return None
        if not Passkey.query.filter_by(id=session["passkey"], usuario_id=session.get("user_id")).first():
            session.clear()
            return redirect(url_for("login"))
        return None

    # ----- Mis equipos -----
    def pagina_acceso():
        return render_template(
            "acceso_seguro.html", user=session["user"], passkeys=passkeys_de(current_user_id()),
            actual=session.get("passkey"), hn=timedelta(hours=6),
            mensaje=MENSAJES.get(request.args.get("status")),
        )

    @app.get("/ajustes/acceso")
    @admin_required
    def acceso_seguro():
        return pagina_acceso()

    @app.post("/ajustes/acceso/opciones")
    @admin_required
    def passkey_opciones():
        user = current_user()
        if not check_password_hash(user.password, (request.get_json(silent=True) or {}).get("password") or ""):
            return jsonify(error=MENSAJES["password"][0]), 400
        opciones = webauthn.generate_registration_options(
            rp_id=rp_id(), rp_name="Invagro", user_id=f"invagro-{user.id}".encode(),
            user_name=user.username, user_display_name=user.nombre_completo or user.username,
            challenge=nuevo_reto("reto_agregar"),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(p.credencial)) for p in passkeys_de(user.id)
            ],
        )
        return app.response_class(webauthn.options_to_json(opciones), mimetype="application/json")

    @app.post("/ajustes/acceso/agregar")
    @admin_required
    def passkey_agregar():
        reto = tomar_reto("reto_agregar")
        datos = request.get_json(silent=True)
        fallo = jsonify(error="No se pudo activar en este equipo. Intenta de nuevo."), 400
        if not reto or not isinstance(datos, dict):
            return fallo
        try:
            ok = webauthn.verify_registration_response(
                credential=datos, expected_challenge=base64url_to_bytes(reto),
                expected_rp_id=rp_id(), expected_origin=origenes(), require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError):
            app.logger.warning("Passkey: registro rechazado")
            return fallo
        credencial = bytes_to_base64url(ok.credential_id)
        if len(credencial) > 255:
            return fallo
        usuario_id, ahora = current_user_id(), datetime.utcnow()
        passkey = Passkey(
            usuario_id=usuario_id, credencial=credencial,
            clave_publica=bytes_to_base64url(ok.credential_public_key), contador=ok.sign_count,
            nombre=_nombre_equipo(request.headers.get("User-Agent")), creado=ahora, usado=ahora,
        )
        db.session.add(passkey)
        if not guardar():
            return fallo
        session["passkey"] = passkey.id
        return jsonify(url=url_for("acceso_seguro", status="agregado"))

    @app.post("/ajustes/acceso/<int:passkey_id>/quitar")
    @admin_required
    def passkey_quitar(passkey_id):
        user = current_user()
        passkey = Passkey.query.filter_by(id=passkey_id, usuario_id=user.id).first_or_404()
        if not check_password_hash(user.password, request.form.get("password", "")):
            return redirect(url_for("acceso_seguro", status="password"))
        db.session.delete(passkey)
        return redirect(url_for("acceso_seguro", status="equipo_quitado" if guardar() else "error"))

    # ----- Gmail -----
    def protegido():
        """Los correos solo se ven en sesiones que pasaron por Face ID o huella."""
        return bool(session.get("passkey"))

    def conexion():
        return GmailConexion.query.filter_by(usuario_id=current_user_id()).first()

    def url_retorno():
        return base_sitio() + url_for("correos_google")

    def estado_correos():
        if not protegido():
            return "confirmar" if passkeys_de(current_user_id()) else "sin_acceso"
        c = conexion()
        return "conectado" if c and c.refresh_token else "sin_conectar"

    app.extensions["estado_correos"] = estado_correos

    @app.get("/mi-panel/correos/conectar")
    @admin_required
    def correos_config():
        if not protegido():
            return redirect(url_for("acceso_seguro"))
        c = conexion()
        return render_template(
            "correos_conectar.html", user=session["user"], c=c, retorno=url_retorno(),
            mensaje=MENSAJES.get(request.args.get("status")),
        )

    @app.post("/mi-panel/correos/conectar")
    @admin_required
    def correos_conectar():
        if not protegido():
            return redirect(url_for("acceso_seguro"))
        c = conexion()
        client_id = (request.form.get("client_id") or "").strip()
        client_secret = (request.form.get("client_secret") or "").strip()
        if client_id or client_secret or not c:
            if not client_id.endswith(".apps.googleusercontent.com") or len(client_id) > 200 or not 10 <= len(client_secret) <= 200:
                return redirect(url_for("correos_config", status="datos"))
            if not c:
                c = GmailConexion(usuario_id=current_user_id())
                db.session.add(c)
            c.client_id, c.client_secret = client_id, cifrar(app, client_secret)
            c.refresh_token = c.correo = None
            if not guardar():
                return redirect(url_for("correos_config", status="error"))
        session["gmail_state"] = secrets.token_urlsafe(24)
        return redirect(GOOGLE_AUTH + "?" + urllib.parse.urlencode({
            "client_id": c.client_id, "redirect_uri": url_retorno(), "response_type": "code",
            "scope": GMAIL_SCOPE, "access_type": "offline", "prompt": "consent",
            "state": session["gmail_state"],
        }))

    @app.get("/mi-panel/correos/google")
    @admin_required
    def correos_google():
        esperado = session.pop("gmail_state", None)
        recibido = request.args.get("state", "")
        c = conexion()
        if not protegido() or not c or not esperado or not hmac.compare_digest(esperado.encode(), recibido.encode()):
            return redirect(url_for("correos_config", status="google"))
        if not request.args.get("code"):
            return redirect(url_for("correos_config", status="google"))
        try:
            r = requests.post(GOOGLE_TOKEN, timeout=ESPERA, data={
                "code": request.args["code"], "client_id": c.client_id,
                "client_secret": descifrar(app, c.client_secret) or "",
                "redirect_uri": url_retorno(), "grant_type": "authorization_code",
            })
            if r.status_code != 200:
                app.logger.warning("Gmail: Google rechazó el código (%s)", r.status_code)
                return redirect(url_for("correos_config", status="google"))
            datos = r.json()
            if GMAIL_SCOPE not in datos.get("scope", "").split():
                return redirect(url_for("correos_config", status="permiso"))
            correo = _gmail(datos["access_token"], "/profile")["emailAddress"]
            c.refresh_token = cifrar(app, datos["refresh_token"])
        except (requests.RequestException, PermisoVencido, KeyError, ValueError):
            db.session.rollback()
            app.logger.warning("Gmail: no se pudo completar la conexión")
            return redirect(url_for("correos_config", status="google"))
        c.correo, c.conectado = correo[:255], datetime.utcnow()
        if not guardar():
            return redirect(url_for("correos_config", status="error"))
        return redirect(url_for("mi_panel_correos", status="gmail"))

    @app.post("/mi-panel/correos/desconectar")
    @admin_required
    def correos_desconectar():
        c = conexion()
        if c:
            token = descifrar(app, c.refresh_token) if c.refresh_token else None
            db.session.delete(c)
            if not guardar():
                return redirect(url_for("correos_config", status="error"))
            if token:
                try:
                    requests.post(GOOGLE_REVOKE, data={"token": token}, timeout=ESPERA)
                except requests.RequestException:
                    app.logger.warning("Gmail: no se pudo avisar a Google de la desconexión")
        return redirect(url_for("correos_config", status="desconectado"))

    def con_gmail(tarea):
        """Corre tarea(token, completo, correo) y convierte los fallos en avisos."""
        if estado_correos() != "conectado":
            return jsonify(error="conectar"), 409
        c = conexion()
        secreto, refresh = descifrar(app, c.client_secret), descifrar(app, c.refresh_token)
        try:
            if not secreto or not refresh:
                raise PermisoVencido()
            token, completo = _token_acceso(c.client_id, secreto, refresh)
            respuesta = jsonify(tarea(token, completo, c.correo))
        except PermisoVencido:
            return jsonify(error="conectar"), 409
        except CorreoNoExiste:
            return jsonify(error="no_existe"), 404
        except (requests.RequestException, KeyError, ValueError):
            app.logger.warning("Gmail: no respondió")
            return jsonify(error="google"), 502
        respuesta.headers["Cache-Control"] = "no-store"
        return respuesta

    @app.get("/mi-panel/correos")
    @admin_required
    def correos_lista():
        """Lo pide la página después de cargar, para que Gmail no la haga lenta."""
        caja, pagina = request.args.get("caja", "principal"), request.args.get("pagina", "")
        if caja not in CAJAS or not re.fullmatch(r"[\w-]{0,200}", pagina):
            return jsonify(error="no_existe"), 404
        return con_gmail(lambda token, completo, correo: leer_correos(token, correo, completo, caja, pagina))

    @app.get("/mi-panel/correos/<id_correo>")
    @admin_required
    def correo_abrir(id_correo):
        if not ID_CORREO.fullmatch(id_correo):
            return jsonify(error="no_existe"), 404

        def tarea(token, completo, correo):
            if not completo:
                raise PermisoVencido()
            return leer_correo(token, id_correo, correo)
        return con_gmail(tarea)

    @app.post("/mi-panel/correos/<id_correo>/<accion>")
    @admin_required
    def correo_accion(id_correo, accion):
        if not ID_CORREO.fullmatch(id_correo) or accion not in ACCIONES:
            return jsonify(error="no_existe"), 404

        def tarea(token, completo, correo):
            if not completo:
                raise PermisoVencido()
            for paso, datos in ACCIONES[accion]:
                _gmail(token, f"/messages/{id_correo}/{paso}", enviar=datos or {})
            return {"ok": True}
        return con_gmail(tarea)
