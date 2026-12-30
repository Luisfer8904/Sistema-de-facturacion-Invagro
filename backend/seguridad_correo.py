"""
seguridad_correo.py · Sistema Invagro

1) Entrada con Face ID / huella (passkeys, WebAuthn) para el portal interno. Con
   una passkey activa la contraseña sola ya no abre el sistema: pide también un
   código de respaldo.
2) Correos sin leer de Gmail en Personal. Usa el permiso gmail.metadata: Google
   solo entrega remitente, asunto y fecha; nunca el contenido del correo.

El secreto y el permiso de Google se guardan cifrados con una clave derivada de
SECRET_KEY.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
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
from models import CodigosRespaldo, GmailConexion, Passkey, User, db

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


def _hash_respaldo(app, codigo):
    return hmac.new(app.config["SECRET_KEY"].encode(), b"respaldo:" + codigo.encode(), hashlib.sha256).hexdigest()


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
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.metadata"
SITIO = "https://invagrohn.com"
ESPERA = (4, 6)  # segundos: conectar, responder
RUIDO = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "SPAM", "TRASH"}


class PermisoVencido(Exception):
    """Google ya no acepta el permiso: hay que volver a conectar."""


def _token_acceso(client_id, client_secret, refresh_token):
    r = requests.post(GOOGLE_TOKEN, timeout=ESPERA, data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    })
    if r.status_code in (400, 401):
        raise PermisoVencido()
    r.raise_for_status()
    return r.json()["access_token"]


def _gmail(token, ruta, params=None):
    r = requests.get(
        f"{GMAIL_API}{ruta}", params=params, timeout=ESPERA,
        headers={"Authorization": f"Bearer {token}"},
    )
    if r.status_code == 401:
        raise PermisoVencido()
    r.raise_for_status()
    return r.json()


def leer_correos(token, correo, maximo=8):
    """Últimos correos sin leer de la bandeja, sin promociones ni redes."""
    lista = _gmail(token, "/messages", [
        ("labelIds", "INBOX"), ("labelIds", "UNREAD"), ("maxResults", 20),
    ]).get("messages", [])

    def detalle(m):
        return _gmail(token, f"/messages/{m['id']}", [
            ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject"),
        ])

    with ThreadPoolExecutor(max_workers=5) as grupo:
        mensajes = list(grupo.map(detalle, lista))
    filas = []
    for m in mensajes:
        if RUIDO & set(m.get("labelIds", [])):
            continue
        cab = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
        nombre, direccion = parseaddr(cab.get("from", ""))
        fecha = datetime.fromtimestamp(int(m.get("internalDate", 0)) / 1000, timezone.utc) - timedelta(hours=6)
        filas.append({
            "de": (nombre or direccion or "Sin remitente")[:80],
            "asunto": (cab.get("subject") or "(sin asunto)")[:160],
            "fecha": fecha.strftime("%Y-%m-%dT%H:%M"),
            "url": "https://mail.google.com/mail/?" + urllib.parse.urlencode({"authuser": correo})
                   + "#all/" + urllib.parse.quote(m.get("threadId", "")),
        })
    filas.sort(key=lambda f: f["fecha"], reverse=True)
    return filas[:maximo]


# ---------- Rutas ----------

MAX_FALLOS = 5
BLOQUEO = timedelta(minutes=15)
RETO_VENCE = 300  # segundos para completar Face ID
MENSAJES = {
    "password": ("La contraseña no es correcta.", True),
    "codigo": ("El código de respaldo no es correcto o ya se usó.", True),
    "bloqueado": ("Demasiados intentos. Espera 15 minutos y vuelve a probar.", True),
    "agregado": ("Listo. La próxima vez entra con Face ID o tu huella.", False),
    "equipo_quitado": ("Equipo quitado. Sus sesiones abiertas ya no sirven.", False),
    "datos": ("Revisa los datos: copia completos el ID de cliente y el secreto.", True),
    "google": ("Google no completó la conexión. Intenta de nuevo.", True),
    "permiso": ("Falta el permiso para ver los correos. Vuelve a conectar y márcalo en la pantalla de Google.", True),
    "desconectado": ("Gmail desconectado.", False),
    "error": ("No se pudo guardar. Intenta de nuevo.", True),
}


def registrar(app):
    cache = {}  # usuario_id -> (vence, filas); solo en memoria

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

    def abrir_sesion(user, passkey_id, recordar):
        session.clear()
        session.permanent = recordar
        session["user"] = user.username
        session["portal_target"] = "interno"
        session["user_id"] = user.id
        session["rol"] = user.rol or "admin"
        session["passkey"] = passkey_id  # 0 = entró con código de respaldo

    # ----- Entrada -----
    def pedir_segundo_paso(user, remember):
        """Tras la contraseña: si la cuenta usa Face ID, falta un paso más."""
        if not Passkey.query.filter_by(usuario_id=user.id).first():
            return None
        session.clear()
        session["paso2"] = [user.id, int(time.time()) + 600, bool(remember)]
        return redirect(url_for("login_respaldo"))

    app.extensions["pedir_segundo_paso"] = pedir_segundo_paso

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
        abrir_sesion(user, passkey.id, True)
        return jsonify(url=url_for("dashboard"))

    def usar_respaldo(usuario_id, crudo):
        """'ok', 'codigo' o 'bloqueado'. Los intentos se cuentan por cuenta."""
        ahora = datetime.utcnow()
        r = CodigosRespaldo.query.filter_by(usuario_id=usuario_id).with_for_update().first()
        if not r:
            return "codigo"
        if r.bloqueado_hasta and r.bloqueado_hasta > ahora:
            db.session.rollback()
            return "bloqueado"
        huella = _hash_respaldo(app, "".join(c for c in (crudo or "").upper() if c.isalnum()))
        huellas = json.loads(r.huellas or "[]")
        correcto = huella in huellas
        if correcto:
            huellas.remove(huella)
            r.huellas, r.fallos, r.bloqueado_hasta = json.dumps(huellas), 0, None
        else:
            r.fallos = (r.fallos or 0) + 1
            if r.fallos >= MAX_FALLOS:
                r.fallos, r.bloqueado_hasta = 0, ahora + BLOQUEO
        # Si no se puede registrar el uso, no se acepta el código
        return "ok" if guardar() and correcto else "codigo"

    @app.route("/login/respaldo", methods=["GET", "POST"])
    def login_respaldo():
        usuario_id, vence, recordar = session.get("paso2") or (None, 0, False)
        user = db.session.get(User, usuario_id) if usuario_id and vence > time.time() else None
        if not user or not user.activo:
            session.clear()
            return redirect(url_for("login"))
        error = None
        if request.method == "POST":
            estado = usar_respaldo(user.id, request.form.get("codigo"))
            if estado == "ok":
                abrir_sesion(user, 0, recordar)
                return redirect(url_for("dashboard"))
            error = MENSAJES[estado][0]
        return render_template("login_respaldo.html", error=error)

    @app.before_request
    def exigir_passkey():
        """Cierra sesiones de solo contraseña y las de equipos quitados."""
        if session.get("portal_target") != "interno" or not session.get("user_id"):
            return None
        if request.path.startswith("/static/") or request.endpoint in ("login", "logout"):
            return None
        ids = {fila.id for fila in db.session.query(Passkey.id).filter_by(usuario_id=session["user_id"])}
        if ids and session.get("passkey") not in ids | {0}:
            session.clear()
            return redirect(url_for("login"))
        return None

    # ----- Mis equipos -----
    def pagina_acceso(**extra):
        r = CodigosRespaldo.query.filter_by(usuario_id=current_user_id()).first()
        return render_template(
            "acceso_seguro.html", user=session["user"], passkeys=passkeys_de(current_user_id()),
            actual=session.get("passkey"), hn=timedelta(hours=6),
            quedan=len(json.loads(r.huellas or "[]")) if r else 0,
            mensaje=MENSAJES.get(request.args.get("status")), **extra,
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
        primera = not passkeys_de(usuario_id)
        passkey = Passkey(
            usuario_id=usuario_id, credencial=credencial,
            clave_publica=bytes_to_base64url(ok.credential_public_key), contador=ok.sign_count,
            nombre=_nombre_equipo(request.headers.get("User-Agent")), creado=ahora, usado=ahora,
        )
        db.session.add(passkey)
        if not guardar():
            return fallo
        session["passkey"] = passkey.id
        if primera:
            session["mostrar_codigos"] = True
            return jsonify(url=url_for("codigos_respaldo"))
        return jsonify(url=url_for("acceso_seguro", status="agregado"))

    @app.route("/ajustes/acceso/codigos", methods=["GET", "POST"])
    @admin_required
    def codigos_respaldo():
        """Crea una lista nueva y la muestra una sola vez; la anterior deja de servir."""
        if session.get("passkey") is None:
            return redirect(url_for("acceso_seguro"))
        if request.method == "POST":
            if not check_password_hash(current_user().password, request.form.get("password", "")):
                return redirect(url_for("acceso_seguro", status="password"))
        elif not session.get("mostrar_codigos"):
            return redirect(url_for("acceso_seguro"))
        letras = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
        codigos = ["".join(secrets.choice(letras) for _ in range(10)) for _ in range(8)]
        usuario_id = current_user_id()
        r = CodigosRespaldo.query.filter_by(usuario_id=usuario_id).first()
        if not r:
            r = CodigosRespaldo(usuario_id=usuario_id)
            db.session.add(r)
        r.huellas = json.dumps([_hash_respaldo(app, c) for c in codigos])
        r.fallos, r.bloqueado_hasta = 0, None
        if not guardar():
            return redirect(url_for("acceso_seguro", status="error"))
        session.pop("mostrar_codigos", None)
        respuesta = app.make_response(pagina_acceso(codigos=[f"{c[:5]}-{c[5:]}" for c in codigos]))
        respuesta.headers["Cache-Control"] = "no-store"
        return respuesta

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
        """Los correos solo se ven en sesiones que entraron con Face ID o respaldo."""
        return session.get("passkey") is not None and bool(passkeys_de(current_user_id()))

    def conexion():
        return GmailConexion.query.filter_by(usuario_id=current_user_id()).first()

    def url_retorno():
        return base_sitio() + url_for("correos_google")

    def estado_correos():
        if not protegido():
            return "sin_acceso"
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
        cache.pop(c.usuario_id, None)
        if not guardar():
            return redirect(url_for("correos_config", status="error"))
        return redirect(url_for("mi_panel", status="gmail"))

    @app.post("/mi-panel/correos/desconectar")
    @admin_required
    def correos_desconectar():
        c = conexion()
        if c:
            token = descifrar(app, c.refresh_token) if c.refresh_token else None
            cache.pop(c.usuario_id, None)
            db.session.delete(c)
            if not guardar():
                return redirect(url_for("correos_config", status="error"))
            if token:
                try:
                    requests.post(GOOGLE_REVOKE, data={"token": token}, timeout=ESPERA)
                except requests.RequestException:
                    app.logger.warning("Gmail: no se pudo avisar a Google de la desconexión")
        return redirect(url_for("correos_config", status="desconectado"))

    @app.get("/mi-panel/correos")
    @admin_required
    def correos_lista():
        """Lo pide la página después de cargar, para que Gmail no la haga lenta."""
        if estado_correos() != "conectado":
            return jsonify(error="conectar"), 409
        c = conexion()
        vence, filas = cache.get(c.usuario_id, (0, None))
        if filas is None or vence < time.time() or request.args.get("nuevo"):
            secreto, refresh = descifrar(app, c.client_secret), descifrar(app, c.refresh_token)
            try:
                if not secreto or not refresh:
                    raise PermisoVencido()
                filas = leer_correos(_token_acceso(c.client_id, secreto, refresh), c.correo)
            except PermisoVencido:
                return jsonify(error="conectar"), 409
            except (requests.RequestException, KeyError, ValueError):
                app.logger.warning("Gmail: no respondió")
                return jsonify(error="google"), 502
            cache[c.usuario_id] = (time.time() + 120, filas)
        respuesta = jsonify(correos=filas)
        respuesta.headers["Cache-Control"] = "no-store"
        return respuesta
