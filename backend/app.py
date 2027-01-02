import calendar
import csv
import json
import logging
import os
import re
import time
import unicodedata
from io import BytesIO, StringIO
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from uuid import uuid4
from xml.sax.saxutils import escape

import pymysql
import requests
import urllib.parse

import click
from sqlalchemy import and_, bindparam, create_engine, func, text, or_
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import (
    Image,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from models import (
    GanaderiaFinanza,
    GanaderiaEmpleadoPermiso,
    AbonoCobroPersonal,
    AbonoFactura,
    AbonoPrestamoPersonal,
    AbonoDeudaPorPagar,
    CuentaBancaria,
    DeudaPorPagar,
    AgendaPersonal,
    PagoPersonal,
    TarjetaCredito,
    AjustesNegocio,
    AvesGranjaCliente,
    AvesLoteActividad,
    AvesLoteCierre,
    AvesLote,
    AvesLotePlanPersonalizado,
    AvesPlan,
    AvesUser,
    Categoria,
    Cliente,
    CobroPersonalDetalle,
    CobroPersonal,
    ChatAudit,
    ChatMessage,
    ChatSession,
    ChatSummary,
    DetalleFacturaContado,
    DetalleFacturaCredito,
    DetallePedido,
    FacturaContado,
    FacturaCredito,
    GanaderiaFinca,
    GanaderiaFincaUsuario,
    GanaderiaActividad,
    GanaderiaAnimal,
    GanaderiaAnimalFicha,
    GanaderiaAnimalFierro,
    GanaderiaFierro,
    GanaderiaLecheAnimal,
    GanaderiaLecheAnimalLote,
    GanaderiaLecheFinca,
    GanaderiaLecheLote,
    GanaderiaPalpacionDetalle,
    GanaderiaPalpacionLote,
    GanaderiaPotrero,
    GanaderiaPotreroOrdeno,
    GanaderiaUser,
    GanaderiaVeterinario,
    GanaderiaVeterinarioFinca,
    Pedido,
    PrestamoPersonal,
    Producto,
    User,
    db,
)
from auth_helpers import (
    admin_required,
    current_user,
    current_user_id,
    current_user_is_admin,
    current_user_is_vendedor,
    current_user_role,
    login_required,
    role_required,
)
import seguridad_correo


def create_app():
    app = Flask(__name__)
    app.config.from_object("config.Config")
    db.init_app(app)

    # Exponer helpers de rol al sistema de plantillas Jinja
    @app.context_processor
    def _inject_role_helpers():
        return {
            "current_user_role": current_user_role(),
            "is_admin": current_user_is_admin(),
            "is_vendedor": current_user_is_vendedor(),
        }

    chat_db_user = os.getenv("CHAT_DB_USER")
    chat_db_pass = os.getenv("CHAT_DB_PASS")
    chat_db_host = os.getenv("CHAT_DB_HOST") or app.config.get("DB_HOST")
    chat_db_port = os.getenv("CHAT_DB_PORT") or app.config.get("DB_PORT", "3306")
    chat_db_name = os.getenv("CHAT_DB_NAME") or app.config.get("DB_NAME")
    if chat_db_user and chat_db_pass and chat_db_host and chat_db_name:
        app.config["CHAT_DB_URI"] = (
            f"mysql+pymysql://{chat_db_user}:{chat_db_pass}@{chat_db_host}:{chat_db_port}/{chat_db_name}"
        )
    else:
        app.config["CHAT_DB_URI"] = None

    with app.app_context():
        db.create_all()
        try:
            aves_user = AvesUser.query.filter_by(username="Luis").first()
            if not aves_user:
                db.session.add(
                    AvesUser(
                        username="Luis",
                        password=generate_password_hash("Luis82847"),
                        nombre_completo="Luis",
                        activo=True,
                        fecha_creacion=datetime.utcnow(),
                    )
                )
                db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()

    app.config["CHAT_LLM_API_KEY"] = os.getenv("CHAT_LLM_API_KEY")
    app.config["CHAT_LLM_BASE_URL"] = os.getenv(
        "CHAT_LLM_BASE_URL", "https://api.openai.com/v1"
    ).strip()
    app.config["CHAT_LLM_MODEL"] = os.getenv("CHAT_LLM_MODEL", "").strip()
    app.config["CHAT_SUMMARY_ENABLED"] = False

    upload_folder = os.path.join(app.static_folder, "uploads", "productos")
    try:
        os.makedirs(upload_folder, exist_ok=True)
    except PermissionError:
        app.logger.warning("No se pudo crear la carpeta de uploads.")
    app.config["PRODUCT_UPLOAD_FOLDER"] = upload_folder
    animal_upload_folder = os.path.join(app.static_folder, "uploads", "animales")
    try:
        os.makedirs(animal_upload_folder, exist_ok=True)
    except PermissionError:
        app.logger.warning("No se pudo crear la carpeta de fotos de animales.")
    app.config["ANIMAL_UPLOAD_FOLDER"] = animal_upload_folder
    invoice_folder = os.path.join(app.static_folder, "invoices")
    try:
        os.makedirs(invoice_folder, exist_ok=True)
    except PermissionError:
        app.logger.warning("No se pudo crear la carpeta de facturas.")
    app.config["INVOICE_PDF_FOLDER"] = invoice_folder
    receipt_folder = os.path.join(app.static_folder, "receipts")
    try:
        os.makedirs(receipt_folder, exist_ok=True)
    except PermissionError:
        app.logger.warning("No se pudo crear la carpeta de recibos en static.")
        receipt_folder = os.path.join(app.instance_path, "receipts")
        try:
            os.makedirs(receipt_folder, exist_ok=True)
        except PermissionError:
            app.logger.warning("No se pudo crear la carpeta de recibos en instance.")
            receipt_folder = None
    app.config["RECEIPT_PDF_FOLDER"] = receipt_folder

    allowed_extensions = {"jpg", "jpeg", "png", "webp"}

    def save_product_image(file_storage):
        if not file_storage or not file_storage.filename:
            return None

        filename = secure_filename(file_storage.filename)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in allowed_extensions:
            raise ValueError("Formato de imagen no permitido.")

        unique_name = f"{uuid4().hex}.{ext}"
        file_path = os.path.join(app.config["PRODUCT_UPLOAD_FOLDER"], unique_name)
        file_storage.save(file_path)
        return unique_name

    def save_animal_image(file_storage):
        if not file_storage or not file_storage.filename:
            return None

        filename = secure_filename(file_storage.filename)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in allowed_extensions:
            raise ValueError("La foto debe ser JPG, PNG o WEBP.")

        unique_name = f"{uuid4().hex}.{ext}"
        file_path = os.path.join(app.config["ANIMAL_UPLOAD_FOLDER"], unique_name)
        file_storage.save(file_path)
        return unique_name

    def delete_animal_image(filename):
        if not filename:
            return
        file_path = os.path.join(app.config["ANIMAL_UPLOAD_FOLDER"], filename)
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except OSError:
            app.logger.warning("No se pudo eliminar la foto anterior del animal.")

    def parse_rango_autorizado_inicio(rango_texto):
        if not rango_texto:
            return None
        matches = list(re.finditer(r"\d+", rango_texto))
        if not matches:
            return None
        start_match = matches[-1]
        prefix = rango_texto[: start_match.start()]
        start_raw = start_match.group(0)
        try:
            start_num = int(start_raw)
        except ValueError:
            return None
        return {"prefix": prefix, "start_num": start_num, "width": len(start_raw)}

    def generate_invoice_number():
        settings = get_business_settings()
        rango_inicio = settings.rango_autorizado_inicio or settings.rango_autorizado or ""
        rango_info = parse_rango_autorizado_inicio(rango_inicio)
        if not rango_info:
            return f"F001-{datetime.utcnow():%Y%m%d%H%M%S}"

        last_invoice = FacturaContado.query.order_by(FacturaContado.id.desc()).first()
        next_num = rango_info["start_num"]
        if last_invoice and last_invoice.numero_factura:
            if last_invoice.numero_factura.startswith(rango_info["prefix"]):
                suffix = last_invoice.numero_factura[len(rango_info["prefix"]):]
                if suffix.isdigit():
                    next_num = max(next_num, int(suffix) + 1)

        rango_fin_info = parse_rango_autorizado_inicio(
            settings.rango_autorizado_fin or ""
        )
        if rango_fin_info and next_num > rango_fin_info["start_num"]:
            raise ValueError(
                "El rango autorizado de facturación se agotó. Actualiza los datos "
                "de facturación antes de emitir otra factura."
            )

        return f"{rango_info['prefix']}{next_num:0{rango_info['width']}d}"

    def generate_order_number():
        return f"PED-{datetime.utcnow():%Y%m%d%H%M%S}"

    def generate_personal_charge_number():
        return f"CP-{datetime.utcnow():%Y%m%d%H%M%S}"

    def build_invoice_pdf_filename(numero_factura, token=None):
        safe_base = re.sub(r"[\\/\s]+", "-", numero_factura).strip("-")
        safe_name = secure_filename(safe_base) or "factura"
        if token:
            safe_token = re.sub(r"[^a-zA-Z0-9_-]+", "", token)
            if safe_token:
                safe_name = f"{safe_name}-{safe_token}"
        return f"{safe_name}.pdf"

    def build_receipt_pdf_filename(numero_factura, abono_id):
        safe_base = re.sub(r"[\\/\\s]+", "-", numero_factura).strip("-")
        safe_name = secure_filename(safe_base) or "recibo"
        return f"recibo-{safe_name}-{abono_id}.pdf"

    def generate_receipt_pdf(settings, factura, cliente, usuario, monto, saldo, abono_id):
        receipts_folder = app.config.get("RECEIPT_PDF_FOLDER")
        if not receipts_folder:
            app.logger.warning("Carpeta de recibos no configurada.")
            return None
        recibo_filename = build_receipt_pdf_filename(factura.numero_factura, abono_id)
        pdf_path = os.path.join(receipts_folder, recibo_filename)
        create_receipt_pdf(
            pdf_path,
            settings,
            factura,
            cliente,
            usuario,
            monto,
            saldo,
        )
        if os.path.isfile(pdf_path):
            return recibo_filename
        app.logger.warning("No se genero el PDF del recibo en %s.", pdf_path)
        return None

    def cleanup_old_receipts():
        return

    def _number_to_spanish_words(number):
        unidades = {
            0: "cero",
            1: "uno",
            2: "dos",
            3: "tres",
            4: "cuatro",
            5: "cinco",
            6: "seis",
            7: "siete",
            8: "ocho",
            9: "nueve",
            10: "diez",
            11: "once",
            12: "doce",
            13: "trece",
            14: "catorce",
            15: "quince",
            16: "dieciseis",
            17: "diecisiete",
            18: "dieciocho",
            19: "diecinueve",
            20: "veinte",
            21: "veintiuno",
            22: "veintidos",
            23: "veintitres",
            24: "veinticuatro",
            25: "veinticinco",
            26: "veintiseis",
            27: "veintisiete",
            28: "veintiocho",
            29: "veintinueve",
        }
        decenas = {
            30: "treinta",
            40: "cuarenta",
            50: "cincuenta",
            60: "sesenta",
            70: "setenta",
            80: "ochenta",
            90: "noventa",
        }
        centenas = {
            100: "cien",
            200: "doscientos",
            300: "trescientos",
            400: "cuatrocientos",
            500: "quinientos",
            600: "seiscientos",
            700: "setecientos",
            800: "ochocientos",
            900: "novecientos",
        }

        if number < 30:
            return unidades[number]
        if number < 100:
            decena = (number // 10) * 10
            unidad = number % 10
            return decenas[decena] if unidad == 0 else f"{decenas[decena]} y {unidades[unidad]}"
        if number == 100:
            return "cien"
        if number < 1000:
            centena = (number // 100) * 100
            resto = number % 100
            centena_text = "ciento" if centena == 100 else centenas[centena]
            return centena_text if resto == 0 else f"{centena_text} {_number_to_spanish_words(resto)}"
        if number < 2000:
            resto = number % 1000
            return "mil" if resto == 0 else f"mil {_number_to_spanish_words(resto)}"
        if number < 1000000:
            miles = number // 1000
            resto = number % 1000
            miles_text = f"{_number_to_spanish_words(miles)} mil"
            return miles_text if resto == 0 else f"{miles_text} {_number_to_spanish_words(resto)}"
        if number < 2000000:
            resto = number % 1000000
            return "un millon" if resto == 0 else f"un millon {_number_to_spanish_words(resto)}"
        if number < 1000000000000:
            millones = number // 1000000
            resto = number % 1000000
            millones_text = f"{_number_to_spanish_words(millones)} millones"
            return millones_text if resto == 0 else f"{millones_text} {_number_to_spanish_words(resto)}"
        return str(number)

    def amount_to_words(amount):
        amount_decimal = Decimal(str(amount or 0)).quantize(Decimal("0.01"))
        entero = int(amount_decimal)
        centavos = int((amount_decimal - Decimal(entero)) * 100)
        entero_text = _number_to_spanish_words(entero)
        if entero_text.endswith("uno"):
            entero_text = f"{entero_text[:-3]}un"
        moneda = "lempira" if entero == 1 else "lempiras"
        return f"{entero_text} {moneda} con {centavos:02d}/100"

    def normalize_text(text_value):
        if not text_value:
            return ""
        normalized = unicodedata.normalize("NFKD", text_value)
        normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
        normalized = re.sub(r"\s+", " ", normalized)
        return normalized.strip().lower()

    def get_chat_engine():
        uri = app.config.get("CHAT_DB_URI")
        if not uri:
            return None
        return create_engine(uri, pool_pre_ping=True)

    def run_chat_query(sql, params):
        statement = text(sql)
        if "cliente_ids" in params:
            statement = statement.bindparams(bindparam("cliente_ids", expanding=True))
        engine = get_chat_engine()
        if engine:
            with engine.connect() as connection:
                return connection.execute(statement, params).mappings().all()
        return db.session.execute(statement, params).mappings().all()

    def format_money(value):
        if value is None:
            return "0.00"
        return f"{float(value):,.2f}"

    def format_int(value):
        if value is None:
            return "0"
        return f"{int(value):,}"

    def get_personal_charge_status_message(status_code):
        status_map = {
            "created": ("Cobro personal creado correctamente.", False),
            "payment_recorded": ("Pago registrado correctamente.", False),
            "invalid_charge": ("No se encontro el cobro personal solicitado.", True),
            "invalid_amount": ("El monto indicado no es valido para este cobro.", True),
            "closed_charge": ("Este cobro ya no admite pagos porque no esta pendiente.", True),
            "save_error": ("No se pudo guardar el cobro personal.", True),
            "payment_error": ("No se pudo registrar el pago del cobro personal.", True),
            "deleted": ("Cobro personal eliminado correctamente.", False),
            "delete_has_payments": (
                "No se puede eliminar un cobro que ya tiene pagos registrados.",
                True,
            ),
            "delete_error": ("No se pudo eliminar el cobro personal.", True),
            "updated": ("Cobro personal actualizado correctamente.", False),
            "edit_has_payments": (
                "No se puede editar un cobro que ya tiene pagos registrados.",
                True,
            ),
            "edit_error": ("No se pudo actualizar el cobro personal.", True),
        }
        return status_map.get(status_code, (None, False))

    def build_default_personal_charge_items():
        return [{"descripcion": "", "cantidad": "1", "precio_unitario": ""}]

    def parse_personal_charge_items(form_data):
        descriptions = form_data.getlist("detalle_descripcion")
        quantities = form_data.getlist("detalle_cantidad")
        unit_prices = form_data.getlist("detalle_precio_unitario")

        raw_items = []
        parsed_items = []
        total = Decimal("0")
        max_len = max(len(descriptions), len(quantities), len(unit_prices), 1)

        for index in range(max_len):
            descripcion = (descriptions[index] if index < len(descriptions) else "").strip()
            cantidad_raw = (quantities[index] if index < len(quantities) else "").strip()
            precio_raw = (unit_prices[index] if index < len(unit_prices) else "").strip()

            raw_items.append(
                {
                    "descripcion": descripcion,
                    "cantidad": cantidad_raw or "1",
                    "precio_unitario": precio_raw,
                }
            )

            if not descripcion and not cantidad_raw and not precio_raw:
                continue
            if not descripcion:
                raise ValueError("Cada linea debe incluir una descripcion.")

            try:
                cantidad = Decimal(cantidad_raw or "0")
                precio_unitario = Decimal(precio_raw or "0")
            except Exception as exc:
                raise ValueError("Cantidad y precio deben ser valores numericos.") from exc

            if cantidad <= 0 or precio_unitario < 0:
                raise ValueError("Cantidad debe ser mayor a cero y precio no puede ser negativo.")

            subtotal = (cantidad * precio_unitario).quantize(Decimal("0.01"))
            total += subtotal
            parsed_items.append(
                {
                    "descripcion": descripcion,
                    "cantidad": cantidad.quantize(Decimal("0.01")),
                    "precio_unitario": precio_unitario.quantize(Decimal("0.01")),
                    "subtotal": subtotal,
                }
            )

        if not parsed_items:
            raise ValueError("Agrega al menos una linea de producto o servicio.")

        return raw_items or build_default_personal_charge_items(), parsed_items, total.quantize(Decimal("0.01"))

    def build_personal_charges_context(form_values=None, status_code=None, error=None):
        default_form_values = {
            "cliente_id": "",
            "nombre": "",
            "concepto": "",
            "telefono": "",
            "fecha_vencimiento": "",
            "total": "",
            "observaciones": "",
            "detalle_items": build_default_personal_charge_items(),
        }
        if form_values:
            default_form_values.update(form_values)

        message, is_error = get_personal_charge_status_message(status_code)
        if error:
            message = error
            is_error = True

        # Vendedor solo ve SUS cobros; admin/contador ven todos
        es_vendedor_filtro = current_user_is_vendedor()
        uid_filtro = current_user_id() if es_vendedor_filtro else None

        try:
            clientes = Cliente.query.order_by(Cliente.nombre.asc()).all()
            usuarios = (
                User.query.filter_by(activo=True)
                .order_by(User.nombre_completo.asc(), User.username.asc())
                .all()
            )
            pending_q = (
                db.session.query(CobroPersonal, User)
                .outerjoin(User, CobroPersonal.usuario_id == User.id)
                .filter(CobroPersonal.estado == "pendiente")
            )
            if es_vendedor_filtro:
                pending_q = pending_q.filter(CobroPersonal.usuario_id == uid_filtro)
            pending_rows = pending_q.order_by(
                CobroPersonal.fecha.desc(),
                CobroPersonal.id.desc(),
            ).all()

            payment_q = (
                db.session.query(AbonoCobroPersonal, CobroPersonal, User)
                .join(CobroPersonal, AbonoCobroPersonal.cobro_id == CobroPersonal.id)
                .outerjoin(User, AbonoCobroPersonal.usuario_id == User.id)
            )
            if es_vendedor_filtro:
                payment_q = payment_q.filter(CobroPersonal.usuario_id == uid_filtro)
            payment_rows = payment_q.order_by(AbonoCobroPersonal.fecha.desc()).all()

            count_q = CobroPersonal.query.filter_by(estado="pendiente")
            if es_vendedor_filtro:
                count_q = count_q.filter(CobroPersonal.usuario_id == uid_filtro)
            cobros_pendientes_count = count_q.count()

            saldo_q = (
                db.session.query(func.coalesce(func.sum(CobroPersonal.saldo), 0))
                .filter(CobroPersonal.estado == "pendiente")
            )
            if es_vendedor_filtro:
                saldo_q = saldo_q.filter(CobroPersonal.usuario_id == uid_filtro)
            saldo_total = saldo_q.scalar() or 0

            pagados_q = CobroPersonal.query.filter_by(estado="pagado")
            if es_vendedor_filtro:
                pagados_q = pagados_q.filter(CobroPersonal.usuario_id == uid_filtro)
            cobros_pagados_count = pagados_q.count()
            charges_q = (
                db.session.query(CobroPersonal, User)
                .outerjoin(User, CobroPersonal.usuario_id == User.id)
            )
            if es_vendedor_filtro:
                charges_q = charges_q.filter(CobroPersonal.usuario_id == uid_filtro)
            charge_rows = charges_q.order_by(
                CobroPersonal.fecha.desc(), CobroPersonal.id.desc()
            ).all()
            detail_rows = CobroPersonalDetalle.query.order_by(
                CobroPersonalDetalle.id.asc()
            ).all()
        except SQLAlchemyError:
            db.session.rollback()
            pending_rows = []
            payment_rows = []
            detail_rows = []
            clientes = []
            usuarios = []
            cobros_pendientes_count = 0
            saldo_total = 0
            cobros_pagados_count = 0
            charge_rows = []
            if not error:
                message = "No se pudieron cargar los cobros personales."
                is_error = True

        detail_map = {}
        for detail in detail_rows:
            detail_map.setdefault(detail.cobro_id, []).append(detail)

        pending_charges = []
        for cobro, usuario in pending_rows:
            usuario_nombre = (
                usuario.nombre_completo
                if usuario and usuario.nombre_completo
                else (usuario.username if usuario else "N/A")
            )
            detail_count = len(detail_map.get(cobro.id, []))
            detail_items = [
                {
                    "descripcion": detail.descripcion,
                    "cantidad": f"{Decimal(str(detail.cantidad or 0)):.2f}",
                    "precio_unitario": f"{Decimal(str(detail.precio_unitario or 0)):.2f}",
                }
                for detail in detail_map.get(cobro.id, [])
            ]
            pending_charges.append(
                {
                    "id": cobro.id,
                    "numero_cobro": cobro.numero_cobro,
                    "cliente_id": cobro.cliente_id,
                    "nombre": cobro.nombre,
                    "concepto": cobro.concepto,
                    "telefono": cobro.telefono or "-",
                    "total": cobro.total or Decimal("0"),
                    "saldo": cobro.saldo or Decimal("0"),
                    "fecha_label": (
                        cobro.fecha.strftime("%d/%m/%Y") if cobro.fecha else "-"
                    ),
                    "vencimiento_label": (
                        cobro.fecha_vencimiento.strftime("%d/%m/%Y")
                        if cobro.fecha_vencimiento
                        else "-"
                    ),
                    "fecha_vencimiento": (
                        cobro.fecha_vencimiento.isoformat()
                        if cobro.fecha_vencimiento
                        else ""
                    ),
                    "usuario": usuario_nombre,
                    "usuario_id": cobro.usuario_id,
                    "observaciones": (cobro.observaciones or "").strip(),
                    "detail_count": detail_count,
                    "detail_items": detail_items or build_default_personal_charge_items(),
                }
            )

        payment_history = []
        for abono, cobro, usuario in payment_rows:
            usuario_nombre = (
                usuario.nombre_completo
                if usuario and usuario.nombre_completo
                else (usuario.username if usuario else "N/A")
            )
            payment_history.append(
                {
                    "id": abono.id,
                    "numero_cobro": cobro.numero_cobro,
                    "nombre": cobro.nombre,
                    "concepto": cobro.concepto,
                    "monto": abono.monto or Decimal("0"),
                    "fecha_label": (
                        abono.fecha.strftime("%d/%m/%Y %I:%M %p") if abono.fecha else "-"
                    ),
                    "usuario": usuario_nombre,
                    "comentario": (abono.comentario or "").strip(),
                }
            )

        charges = []
        for cobro, usuario in charge_rows:
            responsable = (
                usuario.nombre_completo
                if usuario and usuario.nombre_completo
                else (usuario.username if usuario else "General")
            )
            charges.append({
                "id": cobro.id,
                "numero_cobro": cobro.numero_cobro,
                "nombre": cobro.nombre,
                "concepto": cobro.concepto,
                "fecha": cobro.fecha,
                "fecha_label": cobro.fecha.strftime("%d/%m/%Y") if cobro.fecha else "-",
                "vencimiento_label": (cobro.fecha_vencimiento.strftime("%d/%m/%Y") if cobro.fecha_vencimiento else "-"),
                "total": cobro.total or Decimal("0"),
                "saldo": cobro.saldo or Decimal("0"),
                "estado": (cobro.estado or "pendiente").upper(),
                "responsable": responsable or "General",
            })

        return {
            "form_values": default_form_values,
            "personal_charge_message": message,
            "personal_charge_message_error": is_error,
            "clientes": clientes,
            "usuarios": usuarios,
            "pending_charges": pending_charges,
            "charges": charges,
            "payment_history": payment_history,
            "cobros_pendientes_count": cobros_pendientes_count,
            "cobros_pagados_count": cobros_pagados_count,
            "cobros_saldo_total": saldo_total,
        }

    def sales_cte_sql():
        return """
            WITH ventas AS (
                SELECT f.cliente_id AS cliente_id, d.producto_id AS producto_id, d.cantidad AS cantidad, d.subtotal AS subtotal, f.fecha AS fecha
                FROM `inva-facturas_contado` f
                JOIN `inva-detalle_facturas_contado` d ON d.factura_id = f.id
                UNION ALL
                SELECT f.cliente_id, d.producto_id, d.cantidad, d.subtotal, f.fecha
                FROM `inva-facturas_credito` f
                JOIN `inva-detalle_facturas_credito` d ON d.factura_id = f.id
                UNION ALL
                SELECT p.cliente_id, d.producto_id, d.cantidad, d.subtotal, p.fecha
                FROM `inva-pedidos` p
                JOIN `inva-detalle_pedidos` d ON d.pedido_id = p.id
            )
        """

    def parse_date(value):
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(str(value), fmt)
            except ValueError:
                continue
        return None

    def ensure_date_range(start, end, max_days=730):
        if not start or not end:
            return False
        if end < start:
            return False
        if (end - start).days > max_days:
            return False
        return True

    def find_clientes_by_name(name):
        if not name:
            return []
        return Cliente.query.filter(Cliente.nombre.ilike(f"%{name.strip()}%")).all()

    def get_mysql_connection():
        return pymysql.connect(
            host=app.config.get("DB_HOST"),
            port=int(app.config.get("DB_PORT", 3306)),
            user=app.config.get("DB_USER"),
            password=app.config.get("DB_PASS"),
            database=app.config.get("DB_NAME"),
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=5,
            read_timeout=10,
            write_timeout=10,
            charset="utf8mb4",
        )

    def fetch_clients(limit=50, q=None):
        limit = min(int(limit or 50), 50)
        sql = (
            "SELECT id, nombre, ruc_dni, telefono, email "
            "FROM `inva-clientes` "
        )
        params = []
        if q:
            sql += "WHERE nombre LIKE %s OR ruc_dni LIKE %s OR id = %s "
            like_q = f"%{q}%"
            params.extend([like_q, like_q, q if str(q).isdigit() else -1])
        sql += "ORDER BY nombre ASC LIMIT %s"
        params.append(limit)
        with get_mysql_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    def fetch_products(limit=50, q=None):
        limit = min(int(limit or 50), 50)
        sql = (
            "SELECT id, codigo, nombre, categoria, precio, stock, activo "
            "FROM `inva-productos` "
        )
        params = []
        if q:
            sql += "WHERE nombre LIKE %s OR codigo LIKE %s OR id = %s "
            like_q = f"%{q}%"
            params.extend([like_q, like_q, q if str(q).isdigit() else -1])
        sql += "ORDER BY nombre ASC LIMIT %s"
        params.append(limit)
        with get_mysql_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    def fetch_invoices(limit=20, date_from=None, date_to=None):
        limit = min(int(limit or 20), 20)
        sql = (
            "SELECT id, numero_factura, cliente_id, fecha, total, estado "
            "FROM `inva-facturas` "
        )
        params = []
        clauses = []
        if date_from:
            clauses.append("fecha >= %s")
            params.append(date_from)
        if date_to:
            clauses.append("fecha <= %s")
            params.append(date_to)
        if clauses:
            sql += "WHERE " + " AND ".join(clauses) + " "
        sql += "ORDER BY fecha DESC LIMIT %s"
        params.append(limit)
        with get_mysql_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    def detect_intent(text):
        normalized = normalize_text(text)
        if any(word in normalized for word in ["cliente", "clientes", "lista de clientes", "top clientes"]):
            return "clientes"
        if any(word in normalized for word in ["producto", "productos", "inventario"]):
            return "productos"
        if any(word in normalized for word in ["factura", "facturas", "venta", "ventas"]):
            return "facturas"
        return None

    def extract_query(text):
        if not text:
            return None
        quoted = re.search(r"\"([^\"]+)\"|'([^']+)'", text)
        if quoted:
            return (quoted.group(1) or quoted.group(2)).strip()
        normalized = normalize_text(text)
        for keyword in ["clientes", "cliente", "productos", "producto", "facturas", "factura"]:
            if keyword in normalized:
                parts = normalized.split(keyword, 1)
                if len(parts) > 1:
                    candidate = parts[1].strip(" :,-")
                    if candidate:
                        return candidate
        return None

    def build_db_summary(intent, rows):
        if not rows:
            return "No se encontraron resultados."
        lines = []
        if intent == "clientes":
            lines.append("Clientes:")
            for row in rows:
                lines.append(
                    f"- {row.get('id')}: {row.get('nombre')} ({row.get('ruc_dni') or 'sin doc'})"
                )
        elif intent == "productos":
            lines.append("Productos:")
            for row in rows:
                lines.append(
                    f"- {row.get('id')}: {row.get('nombre')} ({row.get('codigo')}) L {row.get('precio')}"
                )
        elif intent == "facturas":
            lines.append("Facturas:")
            for row in rows:
                fecha = row.get("fecha")
                fecha_txt = fecha.strftime("%Y-%m-%d") if fecha else "sin fecha"
                lines.append(
                    f"- {row.get('numero_factura')} cliente {row.get('cliente_id')} {fecha_txt} L {row.get('total')} {row.get('estado')}"
                )
        return "\n".join(lines[:21])

    TOOL_DEFS = [
        {
            "type": "function",
            "name": "top_productos",
            "description": "Top productos vendidos en un rango de fechas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha_inicio": {"type": "string", "description": "YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "YYYY-MM-DD"},
                    "limite": {
                        "type": ["integer", "null"],
                        "description": "Max 50 (opcional)",
                    },
                },
                "required": ["fecha_inicio", "fecha_fin", "limite"],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": "clientes_inactivos",
            "description": "Clientes sin compras en los ultimos N dias.",
            "parameters": {
                "type": "object",
                "properties": {"dias": {"type": "integer", "description": "Cantidad de dias"}},
                "required": ["dias"],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": "compras_por_cliente",
            "description": "Totales de compras de un cliente en un rango.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_id": {"type": "integer"},
                    "fecha_inicio": {"type": "string", "description": "YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["cliente_id", "fecha_inicio", "fecha_fin"],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": "productos_por_cliente",
            "description": "Productos comprados por un cliente en un rango.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_id": {"type": "integer"},
                    "fecha_inicio": {"type": "string", "description": "YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "YYYY-MM-DD"},
                    "limite": {
                        "type": ["integer", "null"],
                        "description": "Max 50 (opcional)",
                    },
                },
                "required": ["cliente_id", "fecha_inicio", "fecha_fin", "limite"],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": "productos_disminuidos",
            "description": "Productos con disminucion de compras comparando dos anos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_id": {"type": "integer"},
                    "year_actual": {"type": "integer"},
                    "year_pasado": {"type": "integer"},
                },
                "required": ["cliente_id", "year_actual", "year_pasado"],
                "additionalProperties": False,
            },
            "strict": True,
        },
    ]

    def extract_response_text_and_calls(response_json):
        output_items = response_json.get("output", [])
        tool_calls = []
        text_chunks = []
        for item in output_items:
            item_type = item.get("type")
            if item_type == "function_call":
                tool_calls.append(
                    {
                        "call_id": item.get("call_id"),
                        "name": item.get("name"),
                        "arguments": item.get("arguments"),
                    }
                )
            elif item_type == "message":
                content = item.get("content") or []
                for part in content:
                    if part.get("type") == "output_text":
                        text_chunks.append(part.get("text", ""))
        return {"text": "\n".join([t for t in text_chunks if t]), "tool_calls": tool_calls}

    def to_responses_input(messages):
        if not messages:
            return []
        if isinstance(messages[0], dict) and messages[0].get("type"):
            return messages
        converted = []
        for msg in messages:
            content = msg.get("content", "")
            role = msg.get("role", "user")
            content_type = "output_text" if role == "assistant" else "input_text"
            converted.append(
                {
                    "role": role,
                    "content": [{"type": content_type, "text": content}],
                }
            )
        return converted

    def validate_responses_input(input_payload):
        issues = []
        for idx, item in enumerate(input_payload):
            role = item.get("role")
            content = item.get("content") or []
            if not content:
                issues.append(f"input[{idx}] role={role} content vacio")
                continue
            ctype = content[0].get("type")
            if role == "assistant" and ctype != "output_text":
                issues.append(f"input[{idx}] role=assistant type={ctype}")
            if role in {"user", "system"} and ctype != "input_text":
                issues.append(f"input[{idx}] role={role} type={ctype}")
        return issues

    def validate_tools(tools):
        issues = []
        for idx, tool in enumerate(tools):
            if not tool.get("name"):
                issues.append(f"tools[{idx}] missing name")
        return issues

    def call_llm(messages, tools=None, tool_choice="auto", request_id=None):
        api_key = app.config.get("CHAT_LLM_API_KEY")
        model = app.config.get("CHAT_LLM_MODEL")
        if not api_key:
            app.logger.error("Missing CHAT_LLM_API_KEY")
            return None, "Falta CHAT_LLM_API_KEY en el entorno."
        if not model:
            app.logger.error("Missing CHAT_LLM_MODEL")
            return None, "Falta CHAT_LLM_MODEL en el entorno."
        base_url = app.config.get("CHAT_LLM_BASE_URL") or "https://api.openai.com/v1"
        base_url = base_url.rstrip("/")
        if base_url.endswith("/v1"):
            url = base_url + "/responses"
        else:
            url = base_url + "/v1/responses"
        input_payload = to_responses_input(messages)
        payload = {
            "model": model,
            "input": input_payload,
        }
        if tools:
            tool_issues = validate_tools(tools)
            if tool_issues:
                app.logger.error("Tools invalid: %s", "; ".join(tool_issues))
            else:
                payload["tools"] = tools
                payload["tool_choice"] = tool_choice
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        retryable = {500, 502, 503, 504}
        delays = [0.5, 1.5]
        for attempt in range(1, len(delays) + 2):
            try:
                start_time = time.time()
                response = requests.post(
                    url,
                    headers=headers,
                    data=data,
                    timeout=20,
                )
                duration_ms = int((time.time() - start_time) * 1000)
                if response.status_code >= 200 and response.status_code < 300:
                    return response.json(), None
                code = response.status_code
                body = response.text or ""
                if code == 400:
                    issues = validate_responses_input(input_payload)
                    if issues:
                        app.logger.error(
                            "OpenAI 400 input issues: %s", "; ".join(issues)
                        )
                    app.logger.error(
                        "OpenAI 400 debug request_id=%s model=%s inputs=%s roles=%s types=%s",
                        request_id,
                        model,
                        len(input_payload),
                        [item.get("role") for item in input_payload],
                        [
                            (item.get("content") or [{}])[0].get("type")
                            for item in input_payload
                        ],
                    )
                app.logger.error(
                    "OpenAI error request_id=%s status=%s duration_ms=%s attempt=%s",
                    request_id,
                    code,
                    duration_ms,
                    attempt,
                )
                if code == 429 and "insufficient_quota" in body:
                    return None, "No hay saldo disponible en OpenAI."
                if code in retryable and attempt <= len(delays):
                    time.sleep(delays[attempt - 1])
                    continue
                return None, f"OpenAI {code}: {body}"
            except Exception as exc:
                app.logger.error(
                    "OpenAI request failed request_id=%s attempt=%s error=%s",
                    request_id,
                    attempt,
                    exc,
                )
                if attempt <= len(delays):
                    time.sleep(delays[attempt - 1])
                    continue
                return None, str(exc)

    def get_or_create_chat_session(username):
        session_id = session.get("chat_session_id")
        chat_session = None
        if session_id:
            chat_session = ChatSession.query.get(session_id)
        if not chat_session:
            session_id = str(uuid4())
            chat_session = ChatSession(
                id=session_id,
                username=username,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.session.add(chat_session)
            db.session.commit()
            session["chat_session_id"] = session_id
        else:
            chat_session.updated_at = datetime.utcnow()
            db.session.commit()
        return chat_session

    def store_chat_message(session_id, role, content):
        message = ChatMessage(
            session_id=session_id,
            role=role,
            content=content,
            created_at=datetime.utcnow(),
        )
        db.session.add(message)
        chat_session = ChatSession.query.get(session_id)
        if chat_session:
            chat_session.updated_at = datetime.utcnow()
        db.session.commit()

    def get_recent_messages(session_id, limit=8):
        return (
            ChatMessage.query.filter_by(session_id=session_id)
            .order_by(ChatMessage.id.desc())
            .limit(limit)
            .all()[::-1]
        )

    def get_chat_summary(session_id):
        return (
            ChatSummary.query.filter_by(session_id=session_id)
            .order_by(ChatSummary.updated_at.desc())
            .first()
        )

    def summarize_messages(messages):
        if not messages:
            return ""
        joined = "\n".join([f"{msg.role}: {msg.content}" for msg in messages])
        system_prompt = (
            "Resume en 3-5 puntos lo esencial de la conversacion, en espanol y "
            "sin detalles numericos."
        )
        response, err = call_llm(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": joined},
            ]
        )
        if err:
            app.logger.error("Resumen LLM fallo: %s", err)
            return ""
        if response:
            summary_text = extract_response_text_and_calls(response).get("text", "")
            return summary_text.strip() or ""
        return ""

    def maybe_update_summary(session_id):
        if not app.config.get("CHAT_SUMMARY_ENABLED"):
            return
        try:
            total_messages = ChatMessage.query.filter_by(session_id=session_id).count()
            if total_messages < 12 or total_messages % 6 != 0:
                return
            messages = (
                ChatMessage.query.filter_by(session_id=session_id)
                .order_by(ChatMessage.id.asc())
                .all()
            )
            summary_text = summarize_messages(messages[:-8])
            if not summary_text:
                return
            summary = get_chat_summary(session_id)
            if summary:
                summary.summary = summary_text
                summary.updated_at = datetime.utcnow()
            else:
                summary = ChatSummary(
                    session_id=session_id,
                    summary=summary_text,
                    updated_at=datetime.utcnow(),
                )
                db.session.add(summary)
            db.session.commit()
        except Exception as exc:
            app.logger.error("Fallo resumen, continuando sin resumen: %s", exc)

    def build_system_prompt():
        today = datetime.now().strftime("%Y-%m-%d")
        return (
            "Eres un asistente analitico para ventas y clientes. Responde en espanol. "
            "Si falta informacion (fechas, cliente, periodo), pide una aclaracion antes "
            "de ejecutar herramientas. No intentes modificar datos. "
            "Usa los datos proporcionados en el contexto; no digas que no tienes acceso "
            "a la base de datos. Si no hay resultados, indica que no se encontraron. "
            "Explica el criterio de analisis en 2-4 frases y luego da el resultado. "
            f"Fecha actual: {today}."
        )

    def reject_if_mutation_request(text_value):
        normalized = normalize_text(text_value)
        blocked = [
            "insert",
            "update",
            "delete",
            "drop",
            "alter",
            "elimina",
            "borra",
            "borrar",
            "modifica",
            "modificar",
            "actualiza",
            "actualizar",
            "agrega",
            "agregar",
        ]
        return any(word in normalized for word in blocked)

    def execute_tool(tool_name, params, user_message):
        start_time = time.time()
        result = {"rows": [], "meta": {}}
        if tool_name == "top_productos":
            fecha_inicio = parse_date(params.get("fecha_inicio"))
            fecha_fin = parse_date(params.get("fecha_fin"))
            limite = min(int(params.get("limite", 10) or 10), 50)
            if not fecha_inicio or not fecha_fin:
                return None, "Necesito fecha de inicio y fin."
            fecha_fin_inclusive = fecha_fin + timedelta(days=1)
            if not ensure_date_range(fecha_inicio, fecha_fin_inclusive):
                return None, "Rango de fechas invalido o muy amplio."
            sql = sales_cte_sql() + """
                SELECT p.nombre AS producto,
                       SUM(v.cantidad) AS qty_total,
                       SUM(v.subtotal) AS total
                FROM ventas v
                JOIN `inva-productos` p ON p.id = v.producto_id
                WHERE v.fecha >= :start_date AND v.fecha < :end_date
                GROUP BY p.id, p.nombre
                ORDER BY qty_total DESC, total DESC
                LIMIT :limite
            """
            rows = run_chat_query(
                sql, {"start_date": fecha_inicio, "end_date": fecha_fin_inclusive, "limite": limite}
            )
            result["rows"] = rows
            result["meta"] = {
                "fecha_inicio": fecha_inicio.strftime("%Y-%m-%d"),
                "fecha_fin": fecha_fin.strftime("%Y-%m-%d"),
                "limite": limite,
            }
        elif tool_name == "clientes_inactivos":
            dias = int(params.get("dias", 0) or 0)
            if dias <= 0 or dias > 730:
                return None, "Indica un numero de dias entre 1 y 730."
            cutoff = datetime.now() - timedelta(days=dias)
            sql = sales_cte_sql() + """
                , ultimas AS (
                    SELECT cliente_id, MAX(fecha) AS ultima_compra
                    FROM ventas
                    WHERE cliente_id IS NOT NULL
                    GROUP BY cliente_id
                )
                SELECT c.id AS cliente_id, c.nombre AS cliente, u.ultima_compra AS ultima_compra
                FROM `inva-clientes` c
                LEFT JOIN ultimas u ON u.cliente_id = c.id
                WHERE u.ultima_compra IS NULL OR u.ultima_compra < :cutoff
                ORDER BY u.ultima_compra ASC
                LIMIT 50
            """
            rows = run_chat_query(sql, {"cutoff": cutoff})
            result["rows"] = rows
            result["meta"] = {"dias": dias}
        elif tool_name in {"compras_por_cliente", "productos_por_cliente", "productos_disminuidos"}:
            cliente_id = params.get("cliente_id")
            if not cliente_id:
                posibles = find_clientes_by_name(user_message)
                if len(posibles) == 1:
                    cliente_id = posibles[0].id
                else:
                    return None, "Necesito el cliente especifico (nombre o ID)."
            try:
                cliente_id = int(cliente_id)
            except (TypeError, ValueError):
                return None, "El cliente_id no es valido."

            if tool_name == "compras_por_cliente":
                fecha_inicio = parse_date(params.get("fecha_inicio"))
                fecha_fin = parse_date(params.get("fecha_fin"))
                if not fecha_inicio or not fecha_fin:
                    return None, "Necesito fecha de inicio y fin."
                fecha_fin_inclusive = fecha_fin + timedelta(days=1)
                if not ensure_date_range(fecha_inicio, fecha_fin_inclusive):
                    return None, "Rango de fechas invalido o muy amplio."
                sql = sales_cte_sql() + """
                    SELECT COUNT(*) AS lineas,
                           SUM(v.cantidad) AS qty_total,
                           SUM(v.subtotal) AS total,
                           MAX(v.fecha) AS ultima_compra
                    FROM ventas v
                    WHERE v.cliente_id = :cliente_id
                      AND v.fecha >= :start_date AND v.fecha < :end_date
                """
                rows = run_chat_query(
                    sql,
                    {"cliente_id": cliente_id, "start_date": fecha_inicio, "end_date": fecha_fin_inclusive},
                )
                result["rows"] = rows
                result["meta"] = {
                    "cliente_id": cliente_id,
                    "fecha_inicio": fecha_inicio.strftime("%Y-%m-%d"),
                    "fecha_fin": fecha_fin.strftime("%Y-%m-%d"),
                }
            elif tool_name == "productos_por_cliente":
                fecha_inicio = parse_date(params.get("fecha_inicio"))
                fecha_fin = parse_date(params.get("fecha_fin"))
                limite = min(int(params.get("limite", 30) or 30), 50)
                if not fecha_inicio or not fecha_fin:
                    return None, "Necesito fecha de inicio y fin."
                fecha_fin_inclusive = fecha_fin + timedelta(days=1)
                if not ensure_date_range(fecha_inicio, fecha_fin_inclusive):
                    return None, "Rango de fechas invalido o muy amplio."
                sql = sales_cte_sql() + """
                    SELECT p.nombre AS producto,
                           SUM(v.cantidad) AS qty_total,
                           SUM(v.subtotal) AS total
                    FROM ventas v
                    JOIN `inva-productos` p ON p.id = v.producto_id
                    WHERE v.cliente_id = :cliente_id
                      AND v.fecha >= :start_date AND v.fecha < :end_date
                    GROUP BY p.id, p.nombre
                    ORDER BY qty_total DESC, total DESC
                    LIMIT :limite
                """
                rows = run_chat_query(
                    sql,
                    {
                        "cliente_id": cliente_id,
                        "start_date": fecha_inicio,
                        "end_date": fecha_fin_inclusive,
                        "limite": limite,
                    },
                )
                result["rows"] = rows
                result["meta"] = {
                    "cliente_id": cliente_id,
                    "fecha_inicio": fecha_inicio.strftime("%Y-%m-%d"),
                    "fecha_fin": fecha_fin.strftime("%Y-%m-%d"),
                    "limite": limite,
                }
            else:
                year_actual = int(params.get("year_actual", 0) or 0)
                year_pasado = int(params.get("year_pasado", 0) or 0)
                if year_actual <= 0 or year_pasado <= 0:
                    return None, "Necesito year_actual y year_pasado."
                sql = sales_cte_sql() + """
                    SELECT p.nombre AS producto,
                           SUM(CASE WHEN YEAR(v.fecha) = :year_actual THEN v.cantidad ELSE 0 END) AS qty_actual,
                           SUM(CASE WHEN YEAR(v.fecha) = :year_pasado THEN v.cantidad ELSE 0 END) AS qty_pasado,
                           SUM(CASE WHEN YEAR(v.fecha) = :year_actual THEN v.subtotal ELSE 0 END) AS total_actual,
                           SUM(CASE WHEN YEAR(v.fecha) = :year_pasado THEN v.subtotal ELSE 0 END) AS total_pasado
                    FROM ventas v
                    JOIN `inva-productos` p ON p.id = v.producto_id
                    WHERE v.cliente_id = :cliente_id
                    GROUP BY p.id, p.nombre
                    HAVING (SUM(CASE WHEN YEAR(v.fecha) = :year_actual THEN v.cantidad ELSE 0 END)
                            < SUM(CASE WHEN YEAR(v.fecha) = :year_pasado THEN v.cantidad ELSE 0 END))
                        OR (SUM(CASE WHEN YEAR(v.fecha) = :year_actual THEN v.subtotal ELSE 0 END)
                            < SUM(CASE WHEN YEAR(v.fecha) = :year_pasado THEN v.subtotal ELSE 0 END))
                    ORDER BY (SUM(CASE WHEN YEAR(v.fecha) = :year_pasado THEN v.cantidad ELSE 0 END)
                              - SUM(CASE WHEN YEAR(v.fecha) = :year_actual THEN v.cantidad ELSE 0 END)) DESC
                    LIMIT 50
                """
                rows = run_chat_query(
                    sql,
                    {
                        "cliente_id": cliente_id,
                        "year_actual": year_actual,
                        "year_pasado": year_pasado,
                    },
                )
                result["rows"] = rows
                result["meta"] = {
                    "cliente_id": cliente_id,
                    "year_actual": year_actual,
                    "year_pasado": year_pasado,
                }
        else:
            return None, "Tool no permitida."

        elapsed_ms = int((time.time() - start_time) * 1000)
        audit = ChatAudit(
            session_id=session.get("chat_session_id"),
            username=session.get("user"),
            question=user_message,
            tool_name=tool_name,
            params_json=json.dumps(params, ensure_ascii=False),
            elapsed_ms=elapsed_ms,
            rows_returned=len(result["rows"]),
            created_at=datetime.utcnow(),
        )
        db.session.add(audit)
        db.session.commit()
        return result, None

    def pick_tool_fallback(message):
        normalized = normalize_text(message)
        if "disminuido" in normalized and "compra" in normalized:
            return "productos_disminuidos"
        if "producto mas vendido" in normalized or "top productos" in normalized:
            return "top_productos"
        if "productos" in normalized and "compra" in normalized:
            return "productos_por_cliente"
        if "clientes" in normalized and "inact" in normalized:
            return "clientes_inactivos"
        if "compras" in normalized and "cliente" in normalized:
            return "compras_por_cliente"
        return None

    def build_llm_messages(session_id, user_message):
        summary = get_chat_summary(session_id)
        recent = get_recent_messages(session_id, limit=4)
        messages = [{"role": "system", "content": build_system_prompt()}]
        if summary and summary.summary:
            messages.append({"role": "system", "content": f"Resumen: {summary.summary}"})
        for msg in recent:
            messages.append({"role": msg.role, "content": msg.content})
        messages.append({"role": "user", "content": user_message})
        return messages

    def format_tool_result_for_user(tool_name, result):
        rows = result.get("rows", [])
        meta = result.get("meta", {})
        if tool_name == "top_productos":
            if not rows:
                return "No encontre ventas en ese rango."
            lines = [
                f"Analice ventas del {meta.get('fecha_inicio')} al {meta.get('fecha_fin')} y ordene por cantidad."
            ]
            for row in rows:
                lines.append(
                    f"- {row['producto']}: {format_int(row['qty_total'])} unidades | L {format_money(row['total'])}"
                )
            return "\n".join(lines)
        if tool_name == "clientes_inactivos":
            if not rows:
                return "No hay clientes inactivos en ese periodo."
            lines = [
                f"Busque clientes sin compras en los ultimos {meta.get('dias')} dias."
            ]
            for row in rows:
                fecha = row.get("ultima_compra")
                fecha_txt = fecha.strftime("%Y-%m-%d") if fecha else "sin compras"
                lines.append(f"- {row['cliente']}: {fecha_txt}")
            return "\n".join(lines)
        if tool_name == "compras_por_cliente":
            if not rows:
                return "No hay compras en ese periodo."
            row = rows[0]
            fecha = row.get("ultima_compra")
            fecha_txt = fecha.strftime("%Y-%m-%d") if fecha else "sin compras"
            return (
                "Resumi las compras del cliente en el periodo solicitado.\n"
                f"Total lineas: {format_int(row.get('lineas'))}, unidades: {format_int(row.get('qty_total'))}, "
                f"monto: L {format_money(row.get('total'))}, ultima compra: {fecha_txt}."
            )
        if tool_name == "productos_por_cliente":
            if not rows:
                return "No hay productos comprados en ese periodo."
            lines = [
                "Liste productos por cantidad y monto dentro del periodo solicitado."
            ]
            for row in rows:
                lines.append(
                    f"- {row['producto']}: {format_int(row['qty_total'])} unidades | L {format_money(row['total'])}"
                )
            return "\n".join(lines)
        if tool_name == "productos_disminuidos":
            if not rows:
                return "No hay productos con disminucion en los anos indicados."
            lines = [
                f"Compare {meta.get('year_pasado')} vs {meta.get('year_actual')} para el cliente."
            ]
            for row in rows:
                lines.append(
                    f"- {row['producto']}: {format_int(row['qty_pasado'])} -> {format_int(row['qty_actual'])} unidades | "
                    f"L {format_money(row['total_pasado'])} -> L {format_money(row['total_actual'])}"
                )
            return "\n".join(lines)
        return "Listo."
    def normalize_text(text_value):
        if not text_value:
            return ""
        normalized = unicodedata.normalize("NFKD", text_value)
        normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
        normalized = re.sub(r"\s+", " ", normalized)
        return normalized.strip().lower()

    def find_clientes_by_name(name):
        if not name:
            return []
        return Cliente.query.filter(Cliente.nombre.ilike(f"%{name.strip()}%")).all()

    def run_chat_query(sql, params):
        statement = text(sql)
        if "cliente_ids" in params:
            statement = statement.bindparams(bindparam("cliente_ids", expanding=True))
        return db.session.execute(statement, params).mappings().all()

    def format_money(value):
        if value is None:
            return "0.00"
        return f"{float(value):,.2f}"

    def format_int(value):
        if value is None:
            return "0"
        return f"{int(value):,}"

    def sales_cte_sql():
        return """
            WITH ventas AS (
                SELECT f.cliente_id AS cliente_id, d.producto_id AS producto_id, d.cantidad AS cantidad, d.subtotal AS subtotal, f.fecha AS fecha
                FROM `inva-facturas_contado` f
                JOIN `inva-detalle_facturas_contado` d ON d.factura_id = f.id
                UNION ALL
                SELECT f.cliente_id, d.producto_id, d.cantidad, d.subtotal, f.fecha
                FROM `inva-facturas_credito` f
                JOIN `inva-detalle_facturas_credito` d ON d.factura_id = f.id
                UNION ALL
                SELECT p.cliente_id, d.producto_id, d.cantidad, d.subtotal, p.fecha
                FROM `inva-pedidos` p
                JOIN `inva-detalle_pedidos` d ON d.pedido_id = p.id
            )
        """

    def cleanup_old_pdfs(folder_path, max_age_seconds=86400, prefix=None):
        cutoff = time.time() - max_age_seconds
        try:
            for name in os.listdir(folder_path):
                if not name.lower().endswith(".pdf"):
                    continue
                if prefix and not name.startswith(prefix):
                    continue
                file_path = os.path.join(folder_path, name)
                if os.path.isfile(file_path) and os.path.getmtime(file_path) < cutoff:
                    os.remove(file_path)
        except OSError:
            app.logger.warning("No se pudo limpiar PDFs antiguos.")

    def get_business_settings():
        settings = AjustesNegocio.query.first()
        if settings:
            return settings
        settings = AjustesNegocio(
            nombre="Invagro",
            rtn="",
            telefono="",
            email="",
            direccion="",
            cai="",
            rango_autorizado="",
            rango_autorizado_inicio="",
            rango_autorizado_fin="",
            fecha_limite_emision="",
            mensaje="",
        )
        db.session.add(settings)
        db.session.commit()
        return settings

    def get_user_display_name(user, fallback="General"):
        if not user:
            return fallback
        return (user.nombre_completo or user.username or fallback).strip() or fallback

    def build_user_name_map(user_ids):
        valid_ids = {int(user_id) for user_id in (user_ids or []) if user_id}
        if not valid_ids:
            return {}
        users = User.query.filter(User.id.in_(valid_ids)).all()
        return {user.id: get_user_display_name(user) for user in users}

    def create_invoice_pdf(
        file_path,
        settings,
        invoice,
        detalles,
        tipo,
        cliente,
        cajero_usuario,
        vendedor_usuario=None,
    ):
        from reportlab.lib.styles import ParagraphStyle
        from xml.sax.saxutils import escape as xml_escape

        def esc(value, fallback="-"):
            text = "" if value is None else str(value).strip()
            return xml_escape(text) if text else fallback

        def money(value):
            return f"L {Decimal(str(value or 0)):,.2f}"

        styles = getSampleStyleSheet()
        base_style = ParagraphStyle("InvBase", parent=styles["Normal"], fontSize=9, leading=11)
        small_style = ParagraphStyle("InvSmall", parent=base_style, fontSize=8, leading=10)
        company_style = ParagraphStyle("InvCompany", parent=base_style, fontSize=9, leading=12)
        title_style = ParagraphStyle(
            "InvTitle", parent=base_style, fontName="Helvetica-Bold", fontSize=14, leading=17,
            alignment=1,
        )
        box_style = ParagraphStyle("InvBox", parent=base_style, alignment=1, leading=12)
        cell_style = ParagraphStyle("InvCell", parent=base_style, fontSize=8.5, leading=10)
        sign_label_style = ParagraphStyle(
            "InvSignLabel", parent=small_style, alignment=1, fontName="Helvetica-Bold"
        )
        sign_hint_style = ParagraphStyle(
            "InvSignHint", parent=small_style, alignment=1, textColor=colors.HexColor("#555555")
        )
        grid_color = colors.HexColor("#444444")
        shade = colors.HexColor("#EEF2EC")

        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=22,
            rightMargin=22,
            topMargin=22,
            bottomMargin=22,
            title=f"Factura {invoice.numero_factura}",
            author=settings.nombre or "",
        )
        story = []
        usable_height = doc.height
        logo_path = os.path.join(app.static_folder, "assets", "logo.jpg")
        logo_image = None
        if os.path.exists(logo_path):
            logo_image = Image(logo_path, width=64, height=64)

        # --- Encabezado: logo, datos del negocio y recuadro con numero de factura ---
        company_lines = [f"<font size=13><b>{esc(settings.nombre, '')}</b></font>"]
        if settings.direccion:
            company_lines.append(esc(settings.direccion))
        company_lines.append(
            f"RTN: {esc(settings.rtn)} &nbsp;&nbsp; TEL: {esc(settings.telefono)}"
        )
        if settings.email:
            company_lines.append(esc(settings.email))
        header_center = Paragraph("<br/>".join(company_lines), company_style)
        invoice_box = Table(
            [
                [Paragraph("FACTURA", title_style)],
                [Paragraph(f"<b>No. {esc(invoice.numero_factura)}</b>", box_style)],
                [Paragraph(f"FECHA: {invoice.fecha.strftime('%d/%m/%Y %I:%M %p')}", box_style)],
            ],
            colWidths=[170],
        )
        invoice_box.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 1, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), shade),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        header_table = Table(
            [[logo_image or "", header_center, invoice_box]],
            colWidths=[76, doc.width - 76 - 172, 172],
        )
        header_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LINEBELOW", (0, 0), (-1, 0), 1, colors.black),
                ]
            )
        )
        story.append(header_table)
        story.append(Spacer(1, 6))

        # --- Datos del cliente y de la venta en un recuadro ---
        tipo_texto = "CONTADO" if tipo == "contado" else "CREDITO"
        cajero = get_user_display_name(cajero_usuario)
        estado = invoice.estado.upper() if invoice.estado else "-"
        cliente_nombre = cliente.nombre if cliente else "N/A"
        cliente_telefono = cliente.telefono if cliente else None
        cliente_direccion = getattr(cliente, "direccion", None) if cliente else None

        def field(label, value):
            return Paragraph(f"<b>{label}:</b> {esc(value)}", base_style)

        info_rows = [
            [field("CLIENTE", cliente_nombre), field("RTN", invoice.rtn), field("TEL", cliente_telefono)],
        ]
        if cliente_direccion and str(cliente_direccion).strip():
            info_rows.append([field("DIRECCION", cliente_direccion), "", ""])
        info_rows.append(
            [
                Paragraph(
                    f"<b>CAJERO:</b> {esc(cajero)}",
                    base_style,
                ),
                field("TERMINOS", tipo_texto),
                field("ESTADO", estado),
            ]
        )
        info_table = Table(info_rows, colWidths=[doc.width - 260, 140, 120])
        info_style = [
            ("BOX", (0, 0), (-1, -1), 0.75, grid_color),
            ("LINEBELOW", (0, 0), (-1, -2), 0.25, colors.HexColor("#BBBBBB")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        if len(info_rows) == 3:
            info_style.append(("SPAN", (0, 1), (-1, 1)))
        info_table.setStyle(TableStyle(info_style))
        story.append(info_table)
        story.append(Spacer(1, 6))

        # --- Detalle de productos ---
        data = [
            [
                "CODIGO",
                "DESCRIPCION",
                "UNIDAD",
                "CANT.",
                "PRECIO UNIT.",
                "DESCTO",
                "ISV",
                "TOTAL",
            ]
        ]
        exento_total = Decimal("0")
        gravado_total = Decimal("0")
        for detalle in detalles:
            producto = detalle["producto"]
            isv_text = "15%" if detalle["isv_aplica"] else "0%"
            if detalle["isv_aplica"]:
                gravado_total += Decimal(str(detalle["subtotal"]))
            else:
                exento_total += Decimal(str(detalle["subtotal"]))
            descuento_linea = Decimal(str(detalle.get("descuento", 0) or 0))
            data.append(
                [
                    esc(producto.codigo, ""),
                    Paragraph(esc(producto.nombre, ""), cell_style),
                    "UNIDAD",
                    str(detalle["cantidad"]),
                    money(detalle["precio"]),
                    money(descuento_linea),
                    isv_text,
                    money(detalle["subtotal"]),
                ]
            )
        product_col_widths = [52, doc.width - 52 - 44 - 40 - 66 - 56 - 32 - 72, 44, 40, 66, 56, 32, 72]

        def build_product_table(rows, header_font_size, body_font_size, filled_rows):
            table_instance = Table(rows, colWidths=product_col_widths, repeatRows=1)
            style_rows = [
                ("BOX", (0, 0), (-1, -1), 0.75, grid_color),
                ("LINEBELOW", (0, 0), (-1, 0), 0.75, grid_color),
                ("LINEBEFORE", (1, 0), (-1, -1), 0.25, colors.HexColor("#BBBBBB")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), header_font_size),
                ("FONTSIZE", (0, 1), (-1, -1), body_font_size),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("ALIGN", (2, 1), (2, -1), "CENTER"),
                ("ALIGN", (3, 1), (5, -1), "RIGHT"),
                ("ALIGN", (6, 1), (6, -1), "CENTER"),
                ("ALIGN", (7, 1), (7, -1), "RIGHT"),
                ("BACKGROUND", (0, 0), (-1, 0), shade),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
            if filled_rows > 0:
                style_rows.append(
                    ("LINEBELOW", (0, 1), (-1, filled_rows), 0.25, colors.HexColor("#DDDDDD"))
                )
            table_instance.setStyle(TableStyle(style_rows))
            return table_instance

        # --- Totales y notas ---
        isv_total = gravado_total * Decimal("0.15")
        total_final = Decimal(str(invoice.total or 0))
        total_en_letras = amount_to_words(total_final).upper()
        descuento_valor = Decimal(str(getattr(invoice, "descuento", 0) or 0))
        totals_data = [
            ["DESCUENTOS Y REBAJAS", money(descuento_valor)],
            ["SUBTOTAL", money(invoice.subtotal)],
            ["IMPORTE EXENTO", money(exento_total)],
            ["IMPORTE EXONERADO", money(0)],
            ["IMPORTE GRAVADO 15%", money(gravado_total)],
            ["ISV 15.00%", money(isv_total)],
            ["TOTAL A PAGAR", money(total_final)],
        ]
        totals_table = Table(totals_data, colWidths=[128, 92], hAlign="RIGHT")
        totals_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, grid_color),
                    ("LINEBELOW", (0, 0), (-1, -2), 0.25, colors.HexColor("#DDDDDD")),
                    ("FONTSIZE", (0, 0), (-1, -2), 8.5),
                    ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("FONTSIZE", (0, -1), (-1, -1), 10),
                    ("LINEABOVE", (0, -1), (-1, -1), 0.75, grid_color),
                    ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                    ("BACKGROUND", (0, -1), (-1, -1), shade),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 2),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                    ("TOPPADDING", (0, -1), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, -1), (-1, -1), 4),
                ]
            )
        )

        notes_left = Table(
            [
                [Paragraph(f"<b>TOTAL EN LETRAS:</b> {esc(total_en_letras)}", base_style)],
                [
                    Paragraph(
                        "<b>DATOS DEL ADQUIRENTE EXONERADO</b><br/>"
                        "N° ORDEN DE COMPRA EXENTA:<br/>"
                        "N° CONST. REGISTRO EXONERADO:<br/>"
                        "N° REGISTRO SAG:",
                        small_style,
                    )
                ],
            ],
            colWidths=[doc.width - 220 - 10],
        )
        notes_left.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, grid_color),
                    ("BACKGROUND", (0, 0), (-1, 0), shade),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.5, grid_color),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        bottom_block = Table(
            [[notes_left, totals_table]],
            colWidths=[doc.width - 220, 220],
        )
        bottom_block.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )

        # --- Firmas ---
        sign_col = (doc.width - 60) / 2
        signature_block = Table(
            [
                ["", "", ""],
                [
                    Paragraph("FIRMA DEL CLIENTE", sign_label_style),
                    "",
                    Paragraph("ENTREGADO POR / FIRMA AUTORIZADA", sign_label_style),
                ],
                [
                    Paragraph("Recibi conforme. Nombre e identidad:", sign_hint_style),
                    "",
                    Paragraph(f"Por {esc(settings.nombre, 'el emisor')}", sign_hint_style),
                ],
            ],
            colWidths=[sign_col, 60, sign_col],
            rowHeights=[40, None, None],
        )
        signature_block.setStyle(
            TableStyle(
                [
                    ("LINEBELOW", (0, 0), (0, 0), 0.9, colors.black),
                    ("LINEBELOW", (2, 0), (2, 0), 0.9, colors.black),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 1), (-1, -1), 2),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )

        # --- Pie: mensaje y datos fiscales ---
        footer_blocks = []
        if settings.mensaje:
            footer_blocks.append(Paragraph(esc(settings.mensaje, ""), small_style))
        rango_texto = ""
        if settings.rango_autorizado_inicio or settings.rango_autorizado_fin:
            inicio = settings.rango_autorizado_inicio or "-"
            fin = settings.rango_autorizado_fin or "-"
            rango_texto = f"{inicio} - {fin}"
        elif settings.rango_autorizado:
            rango_texto = settings.rango_autorizado
        if settings.cai or rango_texto or settings.fecha_limite_emision:
            footer_text = (
                f"<b>CAI:</b> {esc(settings.cai)}<br/>"
                f"<b>RANGO AUTORIZADO:</b> {esc(rango_texto)}<br/>"
                f"<b>FECHA LIMITE DE EMISION:</b> {esc(settings.fecha_limite_emision)}"
            )
            footer_blocks.append(Paragraph(footer_text, small_style))

        # Calcular alturas para estirar la tabla de productos y dejar firmas y pie en la misma hoja.
        header_height = header_table.wrap(doc.width, usable_height)[1]
        info_height = info_table.wrap(doc.width, usable_height)[1]
        bottom_height = bottom_block.wrap(doc.width, usable_height)[1]
        signature_height = signature_block.wrap(doc.width, usable_height)[1]
        footer_height = sum(
            block.wrap(doc.width, usable_height)[1] + 2 for block in footer_blocks
        )

        item_count = max(0, len(data) - 1)
        if item_count > 18:
            header_font_size = 7
            body_font_size = 8
        else:
            header_font_size = 8
            body_font_size = 9

        product_table = build_product_table(data, header_font_size, body_font_size, item_count)
        product_table.wrap(doc.width, usable_height)
        base_table_height = product_table._height
        blank_probe = build_product_table(
            [data[0], ["", "", "", "", "", "", "", ""]], header_font_size, body_font_size, 0
        )
        blank_probe.wrap(doc.width, usable_height)
        row_height = blank_probe._rowHeights[1] or 14
        reserved_spacing = 6 + 6 + 6 + 14 + 8  # espacios entre bloques
        safety_margin = 24
        target_table_height = max(
            0,
            usable_height
            - (header_height + info_height + bottom_height + signature_height + footer_height)
            - reserved_spacing
            - safety_margin,
        )
        if base_table_height < target_table_height and row_height:
            extra_rows = int((target_table_height - base_table_height) / row_height)
            if extra_rows > 0:
                data.extend([["", "", "", "", "", "", "", ""]] * extra_rows)
                product_table = build_product_table(
                    data, header_font_size, body_font_size, item_count
                )

        story.append(product_table)
        story.append(Spacer(1, 6))
        closing = [bottom_block, Spacer(1, 14), signature_block, Spacer(1, 8)]
        closing.extend(footer_blocks)
        story.append(KeepTogether(closing))
        doc.build(story)

    def create_personal_charge_order_pdf(file_path, settings, cobro, usuario, details=None):
        parent_dir = os.path.dirname(file_path)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        styles = getSampleStyleSheet()
        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=28,
            rightMargin=28,
            topMargin=26,
            bottomMargin=26,
        )
        story = []
        logo_path = os.path.join(app.static_folder, "assets", "logo.jpg")
        logo_image = None
        if os.path.exists(logo_path):
            logo_image = Image(logo_path, width=62, height=62)

        fecha_emision = cobro.fecha.strftime("%d/%m/%Y %I:%M %p") if cobro.fecha else "-"
        header_center = (
            f"<b>{settings.nombre}</b><br/>"
            f"{settings.direccion or ''}<br/>"
            f"TEL: {settings.telefono or '-'} &nbsp;&nbsp; EMAIL: {settings.email or '-'}"
        )
        header_right = (
            "<b>ORDEN DE ENTREGA</b><br/>"
            f"FECHA: {fecha_emision}"
        )
        header_table = Table(
            [[logo_image or "", Paragraph(header_center, styles["Normal"]), Paragraph(header_right, styles["Normal"])]],
            colWidths=[82, 310, 120],
        )
        header_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(header_table)
        story.append(Spacer(1, 12))

        receptor_data = [
            ["Entregado a", cobro.nombre or "-"],
            ["Telefono", cobro.telefono or "-"],
            [
                "Vencimiento",
                cobro.fecha_vencimiento.strftime("%d/%m/%Y")
                if cobro.fecha_vencimiento
                else "-",
            ],
            [
                "Preparado por",
                usuario.nombre_completo if usuario and usuario.nombre_completo else (usuario.username if usuario else "-"),
            ],
        ]
        receptor_table = Table(receptor_data, colWidths=[120, 392])
        receptor_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f3f4f6")),
                    ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#d1d5db")),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        story.append(receptor_table)
        story.append(Spacer(1, 14))

        detail_rows = details or []
        detalle_data = [["Descripcion", "Cantidad", "Precio unit.", "Subtotal"]]
        if detail_rows:
            for detail in detail_rows:
                detalle_data.append(
                    [
                        Paragraph(escape(detail.descripcion or "-"), styles["Normal"]),
                        f"{float(detail.cantidad or 0):,.2f}",
                        f"L {float(detail.precio_unitario or 0):,.2f}",
                        f"L {float(detail.subtotal or 0):,.2f}",
                    ]
                )
        else:
            detalle_data.append(
                [
                    cobro.concepto or "-",
                    "1.00",
                    f"L {float(cobro.total or 0):,.2f}",
                    f"L {float(cobro.total or 0):,.2f}",
                ]
            )

        detalle_table = Table(detalle_data, colWidths=[270, 72, 85, 85])
        detalle_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
                    ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(detalle_table)
        story.append(Spacer(1, 12))

        total_en_letras = amount_to_words(cobro.total or 0).upper()
        story.append(Paragraph(f"<b>Total:</b> L {float(cobro.total or 0):,.2f}", styles["Normal"]))
        story.append(Spacer(1, 6))
        story.append(Paragraph(f"<b>Total en letras:</b> {total_en_letras}", styles["Normal"]))
        saldo_cobro = cobro.saldo if cobro.saldo is not None else (cobro.total or 0)
        if Decimal(str(saldo_cobro)) < Decimal(str(cobro.total or 0)):
            abonado = Decimal(str(cobro.total or 0)) - Decimal(str(saldo_cobro))
            story.append(Spacer(1, 6))
            story.append(Paragraph(f"<b>Abonado:</b> L {float(abonado):,.2f}", styles["Normal"]))
            story.append(Paragraph(f"<b>Saldo pendiente:</b> L {float(saldo_cobro):,.2f}", styles["Normal"]))
        story.append(Spacer(1, 10))

        if cobro.observaciones:
            story.append(Paragraph("<b>Observaciones:</b>", styles["Normal"]))
            story.append(Spacer(1, 4))
            story.append(Paragraph(cobro.observaciones, styles["Normal"]))
            story.append(Spacer(1, 16))

        story.append(Paragraph("Documento interno de entrega. No sustituye una factura fiscal.", styles["Normal"]))
        story.append(Spacer(1, 34))

        firmas = Table(
            [["______________________________", "______________________________"], ["Entrega Invagro", "Recibe conforme"]],
            colWidths=[256, 256],
        )
        firmas.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("TOPPADDING", (0, 0), (-1, -1), 10),
                ]
            )
        )
        story.append(firmas)

        doc.build(story)

    def create_receipt_pdf(file_path, settings, factura, cliente, usuario, monto, saldo):
        parent_dir = os.path.dirname(file_path)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        styles = getSampleStyleSheet()
        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=22,
            rightMargin=22,
            topMargin=22,
            bottomMargin=22,
        )
        story = []

        header_title = Paragraph("<b>RECIBO DE COBRO</b>", styles["Title"])
        story.append(header_title)
        story.append(Spacer(1, 6))

        negocio = settings.nombre if settings and settings.nombre else "Negocio"
        story.append(Paragraph(f"{negocio}", styles["Normal"]))
        if settings:
            if settings.rtn:
                story.append(Paragraph(f"RTN: {settings.rtn}", styles["Normal"]))
            if settings.telefono:
                story.append(Paragraph(f"Telefono: {settings.telefono}", styles["Normal"]))
            if settings.email:
                story.append(Paragraph(f"Email: {settings.email}", styles["Normal"]))
        story.append(Spacer(1, 8))

        cliente_nombre = cliente.nombre if cliente else "N/A"
        story.append(Paragraph(f"Cliente: {cliente_nombre}", styles["Normal"]))
        if cliente and cliente.ruc_dni:
            story.append(Paragraph(f"Documento: {cliente.ruc_dni}", styles["Normal"]))
        fecha_factura = factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-"
        story.append(Paragraph(f"Factura: {factura.numero_factura}", styles["Normal"]))
        story.append(Paragraph(f"Fecha factura: {fecha_factura}", styles["Normal"]))
        story.append(Paragraph(f"Fecha pago: {datetime.utcnow().strftime('%d/%m/%Y %H:%M')}", styles["Normal"]))
        if usuario:
            nombre_usuario = usuario.nombre_completo or usuario.username
            story.append(Paragraph(f"Cobrador: {nombre_usuario}", styles["Normal"]))

        story.append(Spacer(1, 10))
        data = [
            ["Total factura", f"L {float(factura.total or 0):,.2f}"],
            ["Monto pagado", f"L {float(monto):,.2f}"],
            ["Saldo restante", f"L {float(saldo):,.2f}"],
        ]
        table = Table(data, colWidths=[180, 130])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#111827")),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                    ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ]
            )
        )
        story.append(table)
        story.append(Spacer(1, 12))
        story.append(Paragraph("Gracias por su pago.", styles["Normal"]))

        doc.build(story)

    def create_personal_payment_receipt_pdf(file_path, settings, cobro, abono, usuario):
        parent_dir = os.path.dirname(file_path)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)

        styles = getSampleStyleSheet()
        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=28,
            rightMargin=28,
            topMargin=26,
            bottomMargin=26,
        )
        story = []
        logo_path = os.path.join(app.static_folder, "assets", "logo.jpg")
        logo_image = Image(logo_path, width=58, height=58) if os.path.exists(logo_path) else ""

        negocio = settings.nombre if settings and settings.nombre else "Invagro"
        fecha_pago = abono.fecha.strftime("%d/%m/%Y %I:%M %p") if abono.fecha else "-"
        header_center = (
            f"<b>{negocio}</b><br/>"
            f"{settings.direccion or '' if settings else ''}<br/>"
            f"TEL: {settings.telefono or '-' if settings else '-'} &nbsp;&nbsp; "
            f"EMAIL: {settings.email or '-' if settings else '-'}"
        )
        header_right = (
            "<b>RECIBO DE COBRO</b><br/>"
            f"RECIBO: RCP-{abono.id:06d}<br/>"
            f"FECHA: {fecha_pago}"
        )
        header_table = Table(
            [[logo_image, Paragraph(header_center, styles["Normal"]), Paragraph(header_right, styles["Normal"])]],
            colWidths=[82, 292, 138],
        )
        header_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(header_table)
        story.append(Spacer(1, 12))

        saldo_restante = cobro.saldo or Decimal("0")
        info_data = [
            ["Cobro", cobro.numero_cobro or "-"],
            ["Persona", cobro.nombre or "-"],
            ["Telefono", cobro.telefono or "-"],
            ["Concepto", cobro.concepto or "-"],
        ]
        info_table = Table(info_data, colWidths=[110, 402])
        info_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f3f4f6")),
                    ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#d1d5db")),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        story.append(info_table)
        story.append(Spacer(1, 14))

        payment_data = [
            ["Total del cobro", f"L {float(cobro.total or 0):,.2f}"],
            ["Monto recibido", f"L {float(abono.monto or 0):,.2f}"],
            ["Saldo restante", f"L {float(saldo_restante):,.2f}"],
        ]
        payment_table = Table(payment_data, colWidths=[180, 150])
        payment_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                    ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#d1d5db")),
                    ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(payment_table)
        story.append(Spacer(1, 10))
        story.append(Paragraph(f"<b>Monto en letras:</b> {amount_to_words(abono.monto or 0).upper()}", styles["Normal"]))
        if abono.comentario:
            story.append(Spacer(1, 8))
            story.append(Paragraph(f"<b>Comentario:</b> {abono.comentario}", styles["Normal"]))
        story.append(Spacer(1, 18))
        story.append(Paragraph("Recibo interno de pago aplicado a cobro personal. No sustituye una factura fiscal.", styles["Normal"]))
        story.append(Spacer(1, 34))

        firmas = Table(
            [["______________________________", "______________________________"], ["Recibido por", "Entregado por"]],
            colWidths=[256, 256],
        )
        firmas.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("TOPPADDING", (0, 0), (-1, -1), 10),
                ]
            )
        )
        story.append(firmas)
        doc.build(story)

    if not app.debug and not app.testing:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )

    @app.get("/manifest.webmanifest")
    def web_manifest():
        response = send_from_directory(
            app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json"
        )
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/ganaderia/manifest.webmanifest")
    def ganaderia_web_manifest():
        response = send_from_directory(
            app.static_folder, "manifest-ganaderia.webmanifest", mimetype="application/manifest+json"
        )
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/ganaderia/app")
    def ganaderia_app_entry():
        """Enlace corto para compartir: abre el portal (o su login) en el celular."""
        if session.get("portal_target") == "ganaderia" and session.get("ganaderia_user_id"):
            return redirect(url_for("ganaderia_dashboard"))
        return redirect(url_for("login", portal="ganaderia"))

    @app.get("/sw.js")
    def service_worker():
        response = send_from_directory(
            app.static_folder, "sw.js", mimetype="application/javascript"
        )
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.get("/")
    def landing():
        return render_template("landing.html")

    @app.get("/aves")
    def aves_landing():
        return redirect(url_for("login", portal="aves"))

    @app.get("/personal")
    def personal_portal():
        return render_template("personal_portal.html")

    def normalize_portal_target(raw_value):
        value = (raw_value or "").strip().lower()
        return value if value in {"aves", "ganaderia"} else "interno"

    @app.before_request
    def enforce_portal_boundaries():
        """Keep each authenticated portal inside its own route namespace."""
        if not session.get("user"):
            return None

        portal_target = normalize_portal_target(session.get("portal_target"))
        path = request.path
        shared_paths = {
            "/", "/personal", "/login", "/logout", "/sw.js", "/manifest.webmanifest",
        }
        if path in shared_paths or path.startswith("/static/"):
            return None

        if portal_target == "aves" and not (
            path == "/dashboard-aves" or path.startswith("/aves/")
        ):
            return redirect(url_for("aves_dashboard"))
        if portal_target == "ganaderia" and not path.startswith("/ganaderia/"):
            return redirect(url_for("ganaderia_dashboard"))
        if portal_target == "interno" and session.get("rol") != "admin":
            # Sistema de uso personal: solo administradores
            session.clear()
            return redirect(url_for("login"))
        if portal_target == "interno" and (
            path == "/dashboard-aves"
            or path.startswith("/aves/")
            or path.startswith("/ganaderia/")
        ):
            return redirect(url_for("dashboard"))
        return None

    def ganaderia_login_required(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            if (
                not session.get("user")
                or session.get("portal_target") != "ganaderia"
                or not session.get("ganaderia_user_id")
            ):
                return redirect(url_for("login", portal="ganaderia"))
            # El tipo de usuario puede cambiar desde Usuarios: se lee siempre
            # de la base para que el cambio aplique sin volver a entrar.
            user = db.session.get(GanaderiaUser, session.get("ganaderia_user_id"))
            if not user or not user.activo:
                session.clear()
                return redirect(url_for("login", portal="ganaderia"))
            session["ganaderia_rol"] = user.rol
            return view_func(*args, **kwargs)

        return wrapper

    def ganaderia_superadmin_required(view_func):
        @wraps(view_func)
        @ganaderia_login_required
        def wrapper(*args, **kwargs):
            if session.get("ganaderia_rol") != "superadmin":
                abort(403)
            return view_func(*args, **kwargs)

        return wrapper

    def ganaderia_operador_required(view_func):
        @wraps(view_func)
        @ganaderia_login_required
        def wrapper(*args, **kwargs):
            if session.get("ganaderia_rol") not in {"superadmin", "veterinario"}:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapper

    def ganaderia_employee_permissions(user):
        """Permisos de un empleado; para los demas tipos devuelve None (sin limite)."""
        if not user or user.rol != "empleado":
            return None
        record = db.session.get(GanaderiaEmpleadoPermiso, user.id)
        if not record or not record.permisos:
            return set()
        return {key for key in record.permisos.split(",") if key in GANADERIA_EMPLOYEE_PERMISSION_KEYS}

    def ganaderia_user_can(user, permission):
        allowed = ganaderia_employee_permissions(user)
        return True if allowed is None else permission in allowed

    @app.context_processor
    def _inject_ganaderia_permissions():
        if session.get("portal_target") != "ganaderia" or not session.get("ganaderia_user_id"):
            return {}
        user = db.session.get(GanaderiaUser, session.get("ganaderia_user_id"))
        allowed = ganaderia_employee_permissions(user)
        activity_keys = GANADERIA_EMPLOYEE_PERMISSION_KEYS - {"leche", "animales", "mover", "finanzas"}
        return {
            "can_do": (lambda key: True) if allowed is None else (lambda key: key in allowed),
            "is_employee": allowed is not None,
            "can_register_activity": True if allowed is None else bool(allowed & activity_keys),
        }

    @app.before_request
    def _limit_ganaderia_employees():
        """Un empleado solo guarda lo que su propietario le permitio."""
        if request.method != "POST" or not request.path.startswith("/ganaderia/"):
            return None
        if session.get("portal_target") != "ganaderia" or not session.get("ganaderia_user_id"):
            return None
        user = db.session.get(GanaderiaUser, session.get("ganaderia_user_id"))
        allowed = ganaderia_employee_permissions(user)
        if allowed is None:
            return None
        endpoint = request.endpoint or ""
        if endpoint in {"ganaderia_cuenta", "ganaderia_eliminar_actividad"}:
            return None
        if endpoint == "ganaderia_actividades":
            if request.form.get("tipo", "").strip().lower() in allowed - {"leche", "animales", "mover", "finanzas"}:
                return None
        elif endpoint == "ganaderia_registrar_leche" and "leche" in allowed:
            return None
        elif endpoint == "ganaderia_animales" and "animales" in allowed:
            return None
        elif endpoint == "ganaderia_mover_animal" and "mover" in allowed:
            return None
        elif endpoint in {"ganaderia_finanzas", "ganaderia_finanza_eliminar"} and "finanzas" in allowed:
            return None
        abort(403)

    def ganaderia_current_user():
        user_id = session.get("ganaderia_user_id")
        return GanaderiaUser.query.get(user_id) if user_id else None

    def ganaderia_accessible_farm_ids(user):
        if not user:
            return []
        if user.rol == "superadmin":
            return [row[0] for row in db.session.query(GanaderiaFinca.id).all()]
        if user.rol == "veterinario":
            veterinarian = GanaderiaVeterinario.query.filter_by(user_id=user.id).first()
            if not veterinarian:
                return []
            return [
                row[0]
                for row in db.session.query(GanaderiaVeterinarioFinca.finca_id)
                .filter_by(veterinario_id=veterinarian.id)
                .all()
            ]
        return [
            row[0]
            for row in db.session.query(GanaderiaFincaUsuario.finca_id)
            .filter_by(user_id=user.id)
            .all()
        ]

    def ganaderia_get_accessible_farm_or_404(finca_id):
        current = ganaderia_current_user()
        if finca_id not in ganaderia_accessible_farm_ids(current):
            abort(404)
        return GanaderiaFinca.query.get_or_404(finca_id)

    def parse_optional_date(raw_value):
        value = (raw_value or "").strip()
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return None

    def ganaderia_activity_label(activity_type):
        labels = {
            "pesaje": "Pesaje",
            "vacunacion": "Vacunación",
            "desparasitacion": "Desparasitación",
            "tratamiento": "Tratamiento",
            "reproduccion": "Reproducción",
            "inseminacion": "Inseminación",
            "monta": "Monta",
            "palpacion": "Palpación",
            "parto": "Parto",
            "secado": "Secado",
            "destete": "Destete",
            "identificacion": "Identificación",
            "movimiento": "Movimiento de lote",
            "visita": "Visita veterinaria",
            "manejo": "Manejo",
        }
        return labels.get(activity_type, "Actividad")

    GANADERIA_UTC_OFFSET = timedelta(hours=-6)  # Honduras, sin horario de verano
    GANADERIA_REPRO_TYPES = {"reproduccion", "inseminacion", "monta", "palpacion", "parto"}
    GANADERIA_SERVICE_TYPES = {"reproduccion", "inseminacion", "monta"}
    GANADERIA_GESTATION_DAYS = 283
    # Actividades que se pueden registrar de una vez a un lote o a varios animales.
    GANADERIA_GROUP_TYPES = {
        "vacunacion", "desparasitacion", "tratamiento", "inseminacion", "monta",
        "secado", "destete", "visita", "manejo",
    }
    GANADERIA_FEMALE_TYPES = {"inseminacion", "monta", "secado"}
    GANADERIA_ANIMAL_TYPES = {
        "ternero": "Ternero",
        "vaquilla": "Vaquilla",
        "reproductor": "Reproductor",
        "vaca_produccion": "Vaca en producción",
    }
    GANADERIA_ANIMAL_TYPE_SEX = {
        "vaquilla": "hembra", "vaca_produccion": "hembra", "reproductor": "macho",
    }

    def ganaderia_animal_type_label(animal):
        if animal.tipo_animal == "ternero" and animal.sexo == "hembra":
            return "Ternera"
        return GANADERIA_ANIMAL_TYPES.get(animal.tipo_animal, "")

    def ganaderia_animal_type_error(animal_type, sex):
        if animal_type and animal_type not in GANADERIA_ANIMAL_TYPES:
            return "Selecciona un tipo de animal valido."
        required_sex = GANADERIA_ANIMAL_TYPE_SEX.get(animal_type)
        if required_sex and required_sex != sex:
            return f"El tipo {GANADERIA_ANIMAL_TYPES[animal_type]} solo aplica a {'hembras' if required_sex == 'hembra' else 'machos'}."
        return None

    GANADERIA_ORIGINS = {"parto": "Parto en la finca", "compra": "Compra"}

    def ganaderia_animal_record(animal):
        if not animal.ficha:
            animal.ficha = GanaderiaAnimalFicha()
        return animal.ficha

    def ganaderia_farm_brands(finca_id):
        """Fierros registrados en la finca, por letras."""
        return (
            GanaderiaFierro.query.filter_by(finca_id=finca_id)
            .order_by(GanaderiaFierro.letras.asc(), GanaderiaFierro.id.asc())
            .all()
        )

    def ganaderia_clean_brand(raw_letters, raw_owner):
        """Letras en mayuscula y sin espacios de mas. Devuelve (letras, dueno, error)."""
        letters = " ".join((raw_letters or "").split()).upper()
        owner = " ".join((raw_owner or "").split())
        error = None
        if not letters:
            error = "Escribe las letras del fierro."
        elif len(letters) > 20:
            error = "Las letras del fierro no pueden pasar de 20 caracteres."
        elif len(owner) > 140:
            error = "El nombre del dueño del fierro es muy largo."
        return letters, owner or None, error

    def ganaderia_brand_from_form(finca_id):
        """Fierro elegido en el formulario del animal. Devuelve (fierro, error).

        Con "nuevo" devuelve un fierro sin guardar, o el existente si las letras
        ya estan registradas en la finca.
        """
        choice = request.form.get("fierro_id", "").strip()
        if not choice:
            return None, None
        brands = ganaderia_farm_brands(finca_id)
        if choice == "nuevo":
            letters, owner, error = ganaderia_clean_brand(
                request.form.get("fierro_letras"), request.form.get("fierro_dueno")
            )
            if error:
                return None, error
            brand = next((item for item in brands if item.letras == letters), None)
            return brand or GanaderiaFierro(
                finca_id=finca_id, letras=letters, dueno=owner, fecha_registro=datetime.utcnow()
            ), None
        brand = next((item for item in brands if str(item.id) == choice), None)
        return brand, None if brand else "El fierro seleccionado no pertenece a esta finca."

    def ganaderia_set_brand(animal, brand):
        if not brand:
            animal.marca = None
        elif animal.marca:
            animal.marca.fierro = brand
        else:
            animal.marca = GanaderiaAnimalFierro(fierro=brand)

    def ganaderia_parse_weight(raw_value):
        """Devuelve (peso, error) a partir de lo escrito en un formulario."""
        raw_value = (raw_value or "").strip()
        if not raw_value:
            return None, None
        try:
            weight = Decimal(raw_value)
        except Exception:
            return None, "El peso debe ser un numero valido."
        if not weight.is_finite() or weight < 0 or weight >= 100000:
            return None, "El peso debe ser un numero valido."
        return weight, None

    def ganaderia_calf_code(finca_id, mother):
        """Arete provisional cuando la cria todavia no tiene uno."""
        number = 1
        while True:
            code = f"{mother.codigo[:50]}-C{number}"
            if not GanaderiaAnimal.query.filter_by(finca_id=finca_id, codigo=code).first():
                return code
            number += 1

    def ganaderia_last_sires(finca_id):
        """Ultimo padron con el que se sirvio a cada hembra."""
        result = {}
        for animal_id, sire in (
            db.session.query(GanaderiaActividad.animal_id, GanaderiaActividad.producto)
            .filter(
                GanaderiaActividad.finca_id == finca_id,
                GanaderiaActividad.tipo == "monta",
                GanaderiaActividad.animal_id.isnot(None),
            )
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .all()
        ):
            result.setdefault(animal_id, sire or "")
        return result

    def ganaderia_parent_options(finca_id):
        """Hembras y machos de la finca para sugerir madre y padre."""
        options = {"hembra": [], "macho": []}
        for animal in (
            GanaderiaAnimal.query.filter_by(finca_id=finca_id)
            .order_by(GanaderiaAnimal.codigo.asc())
            .all()
        ):
            if animal.tipo_animal != "ternero" and animal.sexo in options:
                options[animal.sexo].append(animal)
        return options

    def ganaderia_farm_sires(finca_id):
        """Padrones activos de la finca."""
        return (
            GanaderiaAnimal.query.join(GanaderiaAnimalFicha)
            .filter(
                GanaderiaAnimal.finca_id == finca_id,
                GanaderiaAnimal.estado == "activo",
                GanaderiaAnimalFicha.tipo == "reproductor",
            )
            .order_by(GanaderiaAnimal.codigo.asc())
            .all()
        )

    def ganaderia_batch_key(item):
        """Identifica los registros creados juntos para un lote o grupo."""
        if not item.animal_id or not item.fecha_registro or item.tipo not in GANADERIA_GROUP_TYPES:
            return None
        return (item.finca_id, item.tipo, item.titulo, item.fecha, item.fecha_registro, item.realizada_por_user_id)

    def ganaderia_collapse_batches(items, keep_births=False):
        """Muestra un registro grupal como una sola linea con su cantidad de animales."""
        result, first_by_key = [], {}
        for item in items:
            key = ganaderia_batch_key(item)
            if key is None or (keep_births and ganaderia_is_birth_followup(item)):
                result.append(item)
                continue
            first = first_by_key.get(key)
            if first is None:
                first_by_key[key] = item
                item.lote_count = 0
                result.append(item)
            else:
                first.lote_count = (first.lote_count or 1) + 1
        return result

    GANADERIA_OPERATOR_ROLES = {"superadmin", "veterinario"}
    # Lo que el propietario puede dejar hacer a un empleado de su finca.
    GANADERIA_EMPLOYEE_PERMISSIONS = [
        ("leche", "Anotar producción de leche"),
        ("pesaje", "Pesajes"),
        ("monta", "Montas"),
        ("parto", "Partos"),
        ("inseminacion", "Inseminaciones"),
        ("vacunacion", "Vacunaciones"),
        ("desparasitacion", "Desparasitaciones"),
        ("tratamiento", "Tratamientos"),
        ("secado", "Secados"),
        ("destete", "Destetes"),
        ("identificacion", "Identificación"),
        ("manejo", "Manejo general"),
        ("animales", "Registrar animales nuevos"),
        ("mover", "Mover animales de lote"),
        ("finanzas", "Finanzas: entradas y gastos"),
    ]
    GANADERIA_EMPLOYEE_PERMISSION_KEYS = {key for key, _ in GANADERIA_EMPLOYEE_PERMISSIONS}
    GANADERIA_EMPLOYEE_DEFAULT = {"leche", "pesaje", "monta"}

    def ganaderia_today():
        """Fecha local de Honduras (el servidor trabaja en UTC)."""
        return (datetime.utcnow() + GANADERIA_UTC_OFFSET).date()

    def ganaderia_is_birth_followup(activity):
        if activity.tipo in GANADERIA_SERVICE_TYPES:
            return True
        return activity.tipo == "palpacion" and (activity.resultado or "").strip().lower() in {
            "preñada", "prenada", "positivo",
        }

    def ganaderia_pending_followups(farm_ids):
        """Actividades con proxima_fecha que siguen pendientes.

        Una fecha programada se considera atendida cuando, despues de esa
        actividad, se registro otra del mismo tipo para el mismo animal (o para
        la finca si es general). En reproduccion se atiende con un parto, una
        nueva palpacion o una nueva inseminacion. Los animales vendidos,
        fallecidos o inactivos no generan pendientes.
        """
        if not farm_ids:
            return []
        candidates = (
            GanaderiaActividad.query.filter(
                GanaderiaActividad.finca_id.in_(farm_ids),
                GanaderiaActividad.proxima_fecha.isnot(None),
            )
            .order_by(GanaderiaActividad.proxima_fecha.asc(), GanaderiaActividad.id.asc())
            .all()
        )
        if not candidates:
            return []
        candidate_animal_ids = {item.animal_id for item in candidates if item.animal_id}
        inactive_animal_ids = (
            {
                row[0]
                for row in db.session.query(GanaderiaAnimal.id)
                .filter(
                    GanaderiaAnimal.id.in_(candidate_animal_ids),
                    GanaderiaAnimal.estado != "activo",
                )
                .all()
            }
            if candidate_animal_ids
            else set()
        )
        history_rows = (
            db.session.query(
                GanaderiaActividad.id,
                GanaderiaActividad.finca_id,
                GanaderiaActividad.animal_id,
                GanaderiaActividad.tipo,
                GanaderiaActividad.fecha,
            )
            .filter(GanaderiaActividad.finca_id.in_(farm_ids))
            .all()
        )
        latest = {}
        for row_id, finca_id, animal_id, tipo, fecha in history_rows:
            group = "repro" if tipo in GANADERIA_REPRO_TYPES else tipo
            key = (finca_id, animal_id, group)
            marker = (fecha, row_id)
            if key not in latest or marker > latest[key]:
                latest[key] = marker
        pending = []
        for item in candidates:
            if item.animal_id and item.animal_id in inactive_animal_ids:
                continue
            group = "repro" if item.tipo in GANADERIA_REPRO_TYPES else item.tipo
            newest = latest.get((item.finca_id, item.animal_id, group))
            if newest and newest > (item.fecha, item.id):
                continue
            pending.append(item)
        return pending

    def ganaderia_animal_age_label(birth_date, reference_date=None):
        if not birth_date:
            return None
        reference_date = reference_date or ganaderia_today()
        months = (reference_date.year - birth_date.year) * 12 + (
            reference_date.month - birth_date.month
        )
        if reference_date.day < birth_date.day:
            months -= 1
        if months < 0:
            return None
        if months < 1:
            days = (reference_date - birth_date).days
            return f"{days} día{'s' if days != 1 else ''}"
        years, rest = divmod(months, 12)
        parts = []
        if years:
            parts.append(f"{years} año{'s' if years != 1 else ''}")
        if rest:
            parts.append(f"{rest} mes{'es' if rest != 1 else ''}")
        return " y ".join(parts)

    def normalize_aves_plan_type(raw_value):
        value = (raw_value or "").strip().lower()
        allowed = {"vacunacion", "despique", "desparasitacion"}
        return value if value in allowed else None

    def aves_plan_type_label(plan_type):
        labels = {
            "vacunacion": "Vacunacion",
            "despique": "Despique",
            "desparasitacion": "Desparasitacion",
        }
        return labels.get(plan_type, "Actividad")

    def aves_lote_age_weeks_label(fecha_nacimiento, reference_date=None):
        if not fecha_nacimiento:
            return "Edad no disponible"
        age_days = max(((reference_date or datetime.utcnow().date()) - fecha_nacimiento).days, 0)
        weeks = age_days // 7
        return f"Edad: {weeks} semanas"

    def build_aves_plan_groups(planes_rows):
        required_types = ("vacunacion", "despique", "desparasitacion")
        groups = {}
        for plan_row in planes_rows:
            plan_name = (plan_row.plan_nombre or "").strip()
            if not plan_name:
                continue
            group = groups.setdefault(
                plan_name,
                {
                    "name": plan_name,
                    "types": set(),
                    "activities_count": 0,
                },
            )
            if plan_row.tipo:
                group["types"].add(plan_row.tipo)
            group["activities_count"] += 1

        result = []
        for plan_name, group in groups.items():
            missing_types = [plan_type for plan_type in required_types if plan_type not in group["types"]]
            result.append(
                {
                    "name": plan_name,
                    "is_complete": len(missing_types) == 0,
                    "missing_types": missing_types,
                    "missing_labels": [aves_plan_type_label(plan_type) for plan_type in missing_types],
                    "activities_count": group["activities_count"],
                }
            )

        result.sort(key=lambda item: item["name"].lower())
        return result

    def build_aves_lote_activity_lookup(rows):
        lookup = {}
        for row in rows:
            lookup[(row.lote_id, row.plan_id, row.fecha_programada)] = row
        return lookup

    def build_aves_lote_plan_rows(lote, standard_plan_rows, custom_plan_rows):
        custom_rows = [row for row in custom_plan_rows if row.activo]
        if custom_rows:
            custom_rows.sort(
                key=lambda item: (item.edad_dias, item.tipo, item.nombre.lower())
            )
            return custom_rows, "personalizado"
        return standard_plan_rows, "base"

    def build_aves_lote_schedule(lote, plan_rows, activity_lookup=None, today=None):
        if not lote.fecha_nacimiento:
            return []

        activity_lookup = activity_lookup or {}
        today = today or datetime.utcnow().date()
        schedule = []
        for plan_row in plan_rows:
            if plan_row.edad_dias is None or plan_row.edad_dias < 0:
                continue
            is_custom = isinstance(plan_row, AvesLotePlanPersonalizado)
            activity_plan_id = (-int(plan_row.id)) if is_custom else int(plan_row.id)
            scheduled_date = lote.fecha_nacimiento + timedelta(days=int(plan_row.edad_dias))
            activity_row = activity_lookup.get((lote.id, activity_plan_id, scheduled_date))
            is_completed = activity_row is not None
            days_delta = (scheduled_date - today).days
            if days_delta < 0:
                status = "atrasada"
                status_label = f"Atrasada {abs(days_delta)} dias"
            elif days_delta == 0:
                status = "hoy"
                status_label = "Corresponde hoy"
            else:
                status = "proxima"
                status_label = f"Faltan {days_delta} dias"
            schedule.append(
                {
                    "plan_id": activity_plan_id,
                    "custom_id": plan_row.id if is_custom else None,
                    "is_custom": is_custom,
                    "actividad_nombre": plan_row.nombre,
                    "tipo": plan_row.tipo,
                    "tipo_label": aves_plan_type_label(plan_row.tipo),
                    "tipo_class": f"aves-type-{plan_row.tipo or 'actividad'}",
                    "descripcion": (plan_row.descripcion or "").strip()
                    or "Sin descripcion adicional.",
                    "dia": int(plan_row.edad_dias),
                    "fecha_programada": scheduled_date,
                    "fecha_programada_label": scheduled_date.strftime("%d/%m/%Y"),
                    "is_completed": is_completed,
                    "status": status,
                    "status_label": status_label,
                    "realizada_label": (
                        activity_row.fecha_realizacion.strftime("%d/%m/%Y")
                        if activity_row and activity_row.fecha_realizacion
                        else None
                    ),
                    "fecha_realizacion": (
                        activity_row.fecha_realizacion if activity_row else None
                    ),
                    "comentarios": (
                        (activity_row.comentarios or "").strip() if activity_row else ""
                    ),
                }
            )

        schedule.sort(key=lambda item: (item["fecha_programada"], item["tipo_label"]))
        return schedule

    def build_aves_upcoming_activities(limit=None, days_ahead=None):
        today = datetime.utcnow().date()
        try:
            lotes_aves = AvesLote.query.filter_by(activo=True).all()
            planes_aves = AvesPlan.query.filter_by(activo=True).all()
            completed_rows = AvesLoteActividad.query.all()
            custom_plan_rows = AvesLotePlanPersonalizado.query.filter_by(activo=True).all()
            closure_rows = AvesLoteCierre.query.all()
        except SQLAlchemyError:
            db.session.rollback()
            return []

        planes_by_name = {}
        for plan_aves in planes_aves:
            key = (plan_aves.plan_nombre or "").strip().lower()
            if not key:
                continue
            planes_by_name.setdefault(key, []).append(plan_aves)

        custom_by_lote = {}
        for custom_row in custom_plan_rows:
            custom_by_lote.setdefault(custom_row.lote_id, []).append(custom_row)

        closure_lookup = {row.lote_id: row for row in closure_rows}
        completed_lookup = build_aves_lote_activity_lookup(completed_rows)
        activities = []
        for lote_aves in lotes_aves:
            if closure_lookup.get(lote_aves.id):
                continue
            if not lote_aves.fecha_nacimiento:
                continue
            client_plan_key = (lote_aves.plan_nombre or "").strip().lower()
            selected_plans, _ = build_aves_lote_plan_rows(
                lote_aves,
                planes_by_name.get(client_plan_key, []),
                custom_by_lote.get(lote_aves.id, []),
            )
            if not selected_plans:
                continue
            schedule = build_aves_lote_schedule(
                lote_aves,
                selected_plans,
                activity_lookup=completed_lookup,
                today=today,
            )
            for activity in schedule:
                if activity["is_completed"] or activity["fecha_programada"] < today:
                    continue
                days_left = (activity["fecha_programada"] - today).days
                if days_ahead is not None and days_left > days_ahead:
                    continue
                activities.append(
                    {
                        "lote_nombre": lote_aves.nombre,
                        "cliente_nombre": lote_aves.encargado or "Cliente sin asignar",
                        "lote_id": lote_aves.id,
                        "plan_nombre": lote_aves.plan_nombre,
                        "actividad_nombre": activity["actividad_nombre"],
                        "tipo": activity["tipo"],
                        "tipo_label": activity["tipo_label"],
                        "dia": activity["dia"],
                        "fecha": activity["fecha_programada"],
                        "fecha_label": activity["fecha_programada_label"],
                        "dias_restantes": days_left,
                    }
                )

        activities.sort(
            key=lambda item: (
                item["fecha"],
                item["tipo_label"],
                item["cliente_nombre"].lower(),
            )
        )
        if limit is None:
            return activities
        return activities[:limit]

    @app.route("/login", methods=["GET", "POST"])
    def login():
        portal_target = normalize_portal_target(request.args.get("portal"))
        if session.get("user"):
            active_portal = normalize_portal_target(session.get("portal_target"))
            if active_portal != portal_target:
                session.clear()
            else:
                if portal_target == "aves":
                    return redirect(url_for("aves_dashboard"))
                if portal_target == "ganaderia":
                    return redirect(url_for("ganaderia_dashboard"))
                return redirect(url_for("dashboard"))

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "").strip()
            portal_target = normalize_portal_target(request.form.get("portal"))
            remember_raw = (request.form.get("remember") or "").strip().lower()
            remember = remember_raw in {"on", "true", "1", "yes"}

            if not username or not password:
                return render_template(
                    "login.html",
                    error="Ingresa usuario y contrasena para continuar.",
                    portal=portal_target,
                )

            try:
                if portal_target == "aves":
                    user = AvesUser.query.filter_by(username=username, activo=True).first()
                elif portal_target == "ganaderia":
                    user = GanaderiaUser.query.filter(
                        func.lower(GanaderiaUser.email) == username.lower(),
                        GanaderiaUser.activo.is_(True),
                    ).first()
                else:
                    user = User.query.filter_by(username=username, activo=True).first()
            except SQLAlchemyError:
                return render_template(
                    "login.html",
                    error="No se pudo validar el usuario. Intenta nuevamente.",
                    portal=portal_target,
                )

            if not user or not check_password_hash(user.password, password):
                return render_template(
                    "login.html",
                    error="Usuario o contrasena incorrectos.",
                    portal=portal_target,
                )
            if portal_target == "interno" and (getattr(user, "rol", None) or "admin") != "admin":
                return render_template(
                    "login.html",
                    error="Esta cuenta ya no tiene acceso. El sistema es de uso personal.",
                    portal=portal_target,
                )

            session.pop("passkey", None)
            session.permanent = remember
            session["user"] = (
                user.email if portal_target == "ganaderia" else user.username
            )
            session["portal_target"] = portal_target
            # Guardar id y rol para control de acceso (auth_helpers)
            if portal_target == "ganaderia":
                user.ultimo_acceso = datetime.utcnow()
                db.session.commit()
                session["ganaderia_user_id"] = user.id
                session["ganaderia_rol"] = user.rol
                return redirect(url_for("ganaderia_dashboard"))
            if portal_target != "aves":
                session["user_id"] = user.id
                session["rol"] = getattr(user, "rol", "admin") or "admin"
            if portal_target == "aves":
                return redirect(url_for("aves_dashboard"))
            return redirect(url_for("dashboard"))

        return render_template("login.html", portal=portal_target)

    def ganaderia_farm_overview(finca, today):
        """Resumen productivo de una finca para el panel del propietario."""
        animals = GanaderiaAnimal.query.filter_by(finca_id=finca.id, estado="activo").all()
        categories = {"vacas": 0, "novillas": 0, "terneras": 0, "toros": 0, "novillos": 0, "terneros": 0, "reproductores": 0, "sin_edad": 0}
        for animal in animals:
            # El tipo asignado manda; sin tipo se estima por la edad.
            if animal.tipo_animal:
                key = {
                    "ternero": "terneras" if animal.sexo == "hembra" else "terneros",
                    "vaquilla": "novillas",
                    "reproductor": "reproductores",
                    "vaca_produccion": "vacas",
                }.get(animal.tipo_animal)
                if key:
                    categories[key] += 1
                    continue
            if not animal.fecha_nacimiento:
                categories["sin_edad"] += 1
                continue
            months = (today.year - animal.fecha_nacimiento.year) * 12 + (today.month - animal.fecha_nacimiento.month)
            if animal.sexo == "hembra":
                key = "terneras" if months < 12 else ("novillas" if months < 24 else "vacas")
            else:
                key = "terneros" if months < 12 else ("novillos" if months < 24 else "toros")
            categories[key] += 1
        pending = ganaderia_pending_followups([finca.id])
        animal_ids = {animal.id for animal in animals}
        births = [item for item in pending if ganaderia_is_birth_followup(item) and item.animal_id in animal_ids]
        pregnant_ids = {
            item.animal_id for item in births
            if item.tipo == "palpacion"
        }
        served_ids = {item.animal_id for item in births} - pregnant_ids
        pending = ganaderia_collapse_batches(pending, keep_births=True)
        overdue = [item for item in pending if item.proxima_fecha < today]
        upcoming = [item for item in pending if today <= item.proxima_fecha <= today + timedelta(days=30)]
        weights = [float(animal.peso_actual) for animal in animals if animal.peso_actual is not None]
        year_start = today.replace(month=1, day=1)
        births_this_year = GanaderiaActividad.query.filter(
            GanaderiaActividad.finca_id == finca.id,
            GanaderiaActividad.tipo == "parto",
            GanaderiaActividad.fecha >= year_start,
        ).count()
        last_weighing = (
            GanaderiaActividad.query.filter_by(finca_id=finca.id, tipo="pesaje")
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .first()
        )
        paddocks = (
            GanaderiaPotrero.query.filter_by(finca_id=finca.id, activo=True)
            .order_by(GanaderiaPotrero.nombre.asc())
            .all()
        )
        paddock_counts = {}
        for animal in animals:
            if animal.potrero_id:
                paddock_counts[animal.potrero_id] = paddock_counts.get(animal.potrero_id, 0) + 1
        recent = (
            GanaderiaActividad.query.filter_by(finca_id=finca.id)
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .limit(400)
            .all()
        )
        recent = ganaderia_collapse_batches(recent)[:5]
        names = {
            animal_id: (name or code)
            for animal_id, name, code in db.session.query(
                GanaderiaAnimal.id, GanaderiaAnimal.nombre, GanaderiaAnimal.codigo
            ).filter(GanaderiaAnimal.finca_id == finca.id).all()
        }
        females_adult = categories["vacas"] + categories["novillas"]
        return {
            "finca": finca,
            "animals_total": len(animals),
            "females": sum(1 for animal in animals if animal.sexo == "hembra"),
            "males": sum(1 for animal in animals if animal.sexo != "hembra"),
            "categories": categories,
            "pregnant": len(pregnant_ids),
            "served": len(served_ids),
            "pregnancy_rate": round(len(pregnant_ids) * 100 / females_adult) if females_adult else None,
            "births": births[:6],
            "births_total": len(births),
            "overdue": overdue[:6],
            "overdue_total": len(overdue),
            "upcoming": upcoming[:6],
            "upcoming_total": len(upcoming),
            "average_weight": round(sum(weights) / len(weights), 1) if weights else None,
            "births_this_year": births_this_year,
            "last_weighing": last_weighing,
            "paddocks": [
                {"paddock": paddock, "count": paddock_counts.get(paddock.id, 0)}
                for paddock in paddocks
            ],
            "recent": recent,
            "names": names,
        }

    @app.get("/ganaderia/dashboard")
    @ganaderia_login_required
    def ganaderia_dashboard():
        current = ganaderia_current_user()
        if not current or not current.activo:
            session.clear()
            return redirect(url_for("login", portal="ganaderia"))

        farm_ids = ganaderia_accessible_farm_ids(current)
        if current.rol in {"finca", "empleado"} and farm_ids:
            # El productor entra directo a su finca: ahí están sus animales.
            return redirect(url_for("ganaderia_finca_detalle", finca_id=sorted(farm_ids)[0]))
        farms = (
            GanaderiaFinca.query.filter(GanaderiaFinca.id.in_(farm_ids))
            .order_by(GanaderiaFinca.nombre.asc())
            .all()
            if farm_ids
            else []
        )
        veterinarians_total = GanaderiaVeterinario.query.count()
        users_active = GanaderiaUser.query.filter_by(activo=True).count()
        today = ganaderia_today()
        next_30_days = today + timedelta(days=30)

        animals_by_farm = {}
        paddocks_by_farm = {}
        upcoming_by_farm = {}
        upcoming_activities = []
        recent_activities = []
        overdue_total = 0
        overdue_activities = []
        open_palpations_total = 0

        if farm_ids:
            animals_by_farm = dict(
                db.session.query(GanaderiaAnimal.finca_id, func.count(GanaderiaAnimal.id))
                .filter(
                    GanaderiaAnimal.finca_id.in_(farm_ids),
                    GanaderiaAnimal.estado == "activo",
                )
                .group_by(GanaderiaAnimal.finca_id)
                .all()
            )
            paddocks_by_farm = dict(
                db.session.query(GanaderiaPotrero.finca_id, func.count(GanaderiaPotrero.id))
                .filter(
                    GanaderiaPotrero.finca_id.in_(farm_ids),
                    GanaderiaPotrero.activo.is_(True),
                )
                .group_by(GanaderiaPotrero.finca_id)
                .all()
            )
            pending_followups = ganaderia_collapse_batches(
                ganaderia_pending_followups(farm_ids), keep_births=True
            )
            for item in pending_followups:
                if item.proxima_fecha < today:
                    overdue_activities.append(item)
                elif item.proxima_fecha <= next_30_days:
                    upcoming_by_farm[item.finca_id] = upcoming_by_farm.get(item.finca_id, 0) + 1
            overdue_total = len(overdue_activities)
            open_palpations_total = GanaderiaPalpacionLote.query.filter(
                GanaderiaPalpacionLote.finca_id.in_(farm_ids),
                GanaderiaPalpacionLote.estado == "abierta",
            ).count()
            upcoming_activities = [
                item for item in pending_followups if item.proxima_fecha >= today
            ][:6]
            recent_activities = (
                GanaderiaActividad.query.filter(GanaderiaActividad.finca_id.in_(farm_ids))
                .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
                .limit(400)
                .all()
            )
            recent_activities = ganaderia_collapse_batches(recent_activities)[:6]

        farms_by_id = {farm.id: farm for farm in farms}
        overview = None
        if current.rol in {"finca", "empleado"} and farms:
            overview = ganaderia_farm_overview(farms[0], today)
        activity_animal_ids = {
            activity.animal_id
            for activity in [*upcoming_activities, *recent_activities, *overdue_activities[:6]]
            if activity.animal_id
        }
        animals_by_id = {
            animal.id: animal
            for animal in (
                GanaderiaAnimal.query.filter(GanaderiaAnimal.id.in_(activity_animal_ids)).all()
                if activity_animal_ids
                else []
            )
        }
        return render_template(
            "ganaderia_dashboard.html",
            current=current,
            overview=overview,
            activity_label=ganaderia_activity_label,
            farms=farms,
            farms_total=len(farms),
            veterinarians_total=veterinarians_total,
            users_active=users_active,
            today=today,
            animals_total=sum(animals_by_farm.values()),
            upcoming_total=sum(upcoming_by_farm.values()),
            overdue_total=overdue_total,
            open_palpations_total=open_palpations_total,
            animals_by_farm=animals_by_farm,
            paddocks_by_farm=paddocks_by_farm,
            upcoming_by_farm=upcoming_by_farm,
            upcoming_activities=upcoming_activities,
            overdue_activities=overdue_activities[:6],
            recent_activities=recent_activities,
            farms_by_id=farms_by_id,
            animals_by_id=animals_by_id,
        )

    @app.route("/ganaderia/usuarios", methods=["GET", "POST"])
    @ganaderia_superadmin_required
    def ganaderia_usuarios():
        error = None
        farms = GanaderiaFinca.query.filter_by(activa=True).order_by(GanaderiaFinca.nombre.asc()).all()
        form_values = {
            "nombre_completo": "",
            "email": "",
            "rol": "veterinario",
            "finca_ids": [],
            "numero_colegiado": "",
            "telefono": "",
            "especialidad": "",
        }
        if request.method == "POST":
            form_values = {
                "nombre_completo": request.form.get("nombre_completo", "").strip(),
                "email": request.form.get("email", "").strip().lower(),
                "rol": request.form.get("rol", "veterinario").strip().lower(),
                "finca_ids": [value for value in request.form.getlist("finca_ids") if value.isdigit()],
                "numero_colegiado": request.form.get("numero_colegiado", "").strip(),
                "telefono": request.form.get("telefono", "").strip(),
                "especialidad": request.form.get("especialidad", "").strip(),
            }
            password = request.form.get("password", "")
            password2 = request.form.get("password2", "")

            if form_values["rol"] not in {"veterinario", "finca"}:
                error = "Selecciona un tipo de usuario valido."
            elif not form_values["nombre_completo"] or not form_values["email"]:
                error = "Nombre y correo son obligatorios."
            elif "@" not in form_values["email"]:
                error = "Ingresa un correo valido."
            elif len(password) < 8:
                error = "La contrasena debe tener al menos 8 caracteres."
            elif password != password2:
                error = "Las contrasenas no coinciden."
            elif GanaderiaUser.query.filter(
                func.lower(GanaderiaUser.email) == form_values["email"]
            ).first():
                error = "Ya existe un usuario con ese correo."
            elif form_values["rol"] == "finca" and (
                len(set(form_values["finca_ids"])) != 1
                or not GanaderiaFinca.query.get(int(form_values["finca_ids"][0]))
            ):
                error = "Selecciona la finca del propietario (solo una)."
            else:
                try:
                    new_user = GanaderiaUser(
                        email=form_values["email"],
                        password=generate_password_hash(password),
                        nombre_completo=form_values["nombre_completo"],
                        rol=form_values["rol"],
                        activo=True,
                        fecha_creacion=datetime.utcnow(),
                    )
                    db.session.add(new_user)
                    db.session.flush()
                    if new_user.rol == "veterinario":
                        db.session.add(
                            GanaderiaVeterinario(
                                user_id=new_user.id,
                                numero_colegiado=form_values["numero_colegiado"] or None,
                                telefono=form_values["telefono"] or None,
                                especialidad=form_values["especialidad"] or None,
                                fecha_registro=datetime.utcnow(),
                            )
                        )
                    else:
                        farm_ids_selected = {
                            row[0]
                            for row in db.session.query(GanaderiaFinca.id)
                            .filter(GanaderiaFinca.id.in_([int(value) for value in form_values["finca_ids"]]))
                            .all()
                        }
                        for farm_id in farm_ids_selected:
                            db.session.add(
                                GanaderiaFincaUsuario(
                                    user_id=new_user.id,
                                    finca_id=farm_id,
                                    fecha_asignacion=datetime.utcnow(),
                                )
                            )
                    db.session.commit()
                    return redirect(url_for("ganaderia_usuarios", created="1"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo crear el usuario. Intenta nuevamente."

        users = GanaderiaUser.query.order_by(
            GanaderiaUser.activo.desc(), GanaderiaUser.nombre_completo.asc()
        ).all()
        veterinarian_profiles = {
            profile.user_id: profile
            for profile in GanaderiaVeterinario.query.all()
        }
        owner_farm_ids = {}
        for link in GanaderiaFincaUsuario.query.all():
            owner_farm_ids.setdefault(link.user_id, []).append(link.finca_id)
        vet_user_by_profile = {profile.id: profile.user_id for profile in veterinarian_profiles.values()}
        for link in GanaderiaVeterinarioFinca.query.all():
            vet_user = vet_user_by_profile.get(link.veterinario_id)
            if vet_user:
                owner_farm_ids.setdefault(vet_user, []).append(link.finca_id)
        all_farms = GanaderiaFinca.query.order_by(GanaderiaFinca.nombre.asc()).all()
        return render_template(
            "ganaderia_usuarios.html",
            users=users,
            error=error,
            created=request.args.get("created") == "1",
            action_error=request.args.get("error"),
            password_reset=request.args.get("password_reset"),
            farms_saved=request.args.get("farms_saved"),
            owner_farm_ids=owner_farm_ids,
            all_farms=all_farms,
            farm_names={farm.id: farm.nombre for farm in all_farms},
            form_values=form_values,
            farms=farms,
            veterinarian_profiles=veterinarian_profiles,
            current_user_id=session.get("ganaderia_user_id"),
        )

    @app.post("/ganaderia/usuarios/<int:user_id>/estado")
    @ganaderia_superadmin_required
    def ganaderia_usuario_estado(user_id):
        user = GanaderiaUser.query.get_or_404(user_id)
        if user.id != session.get("ganaderia_user_id") and user.rol != "superadmin":
            try:
                user.activo = not user.activo
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
        return redirect(url_for("ganaderia_usuarios"))

    @app.route("/ganaderia/fincas", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_fincas():
        current = ganaderia_current_user()
        if current and current.rol in {"finca", "empleado"} and request.method == "GET":
            own_ids = ganaderia_accessible_farm_ids(current)
            if own_ids:
                return redirect(url_for("ganaderia_finca_detalle", finca_id=sorted(own_ids)[0]))
        error = None
        form_values = {
            "nombre": "",
            "propietario": "",
            "telefono": "",
            "ubicacion": "",
            "direccion": "",
        }
        if request.method == "POST":
            if current.rol not in {"superadmin", "veterinario"}:
                abort(403)
            form_values = {
                key: request.form.get(key, "").strip()
                for key in form_values
            }
            if not form_values["nombre"]:
                error = "El nombre de la finca es obligatorio."
            else:
                try:
                    finca = GanaderiaFinca(
                        **form_values,
                        creada_por_user_id=current.id,
                        activa=True,
                        fecha_registro=datetime.utcnow(),
                    )
                    db.session.add(finca)
                    db.session.flush()
                    if current.rol == "veterinario":
                        veterinarian = GanaderiaVeterinario.query.filter_by(user_id=current.id).first()
                        if not veterinarian:
                            veterinarian = GanaderiaVeterinario(
                                user_id=current.id,
                                fecha_registro=datetime.utcnow(),
                            )
                            db.session.add(veterinarian)
                            db.session.flush()
                        db.session.add(
                            GanaderiaVeterinarioFinca(
                                veterinario_id=veterinarian.id,
                                finca_id=finca.id,
                                es_responsable=True,
                                fecha_asignacion=datetime.utcnow(),
                            )
                        )
                    db.session.commit()
                    return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, created="1"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo registrar la finca. Intenta nuevamente."

        farm_ids = ganaderia_accessible_farm_ids(current)
        farms = (
            GanaderiaFinca.query.filter(GanaderiaFinca.id.in_(farm_ids))
            .order_by(GanaderiaFinca.activa.desc(), GanaderiaFinca.nombre.asc())
            .all()
            if farm_ids
            else []
        )
        return render_template(
            "ganaderia_fincas.html",
            current=current,
            farms=farms,
            error=error,
            form_values=form_values,
        )

    @app.get("/ganaderia/fincas/<int:finca_id>")
    @ganaderia_login_required
    def ganaderia_finca_detalle(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        today = ganaderia_today()
        vet_links = GanaderiaVeterinarioFinca.query.filter_by(finca_id=finca.id).all()
        vet_ids = [link.veterinario_id for link in vet_links]
        veterinarians = (
            db.session.query(GanaderiaVeterinario, GanaderiaUser)
            .join(GanaderiaUser, GanaderiaUser.id == GanaderiaVeterinario.user_id)
            .filter(GanaderiaVeterinario.id.in_(vet_ids))
            .all()
            if vet_ids
            else []
        )
        user_links = GanaderiaFincaUsuario.query.filter_by(finca_id=finca.id).all()
        user_ids = [link.user_id for link in user_links]
        farm_users = (
            GanaderiaUser.query.filter(GanaderiaUser.id.in_(user_ids)).order_by(GanaderiaUser.nombre_completo.asc()).all()
            if user_ids
            else []
        )
        available_vets = []
        if current.rol == "superadmin":
            available_vets = (
                db.session.query(GanaderiaVeterinario, GanaderiaUser)
                .join(GanaderiaUser, GanaderiaUser.id == GanaderiaVeterinario.user_id)
                .filter(GanaderiaUser.activo.is_(True))
                .order_by(GanaderiaUser.nombre_completo.asc())
                .all()
            )
        animals_query = GanaderiaAnimal.query.filter_by(finca_id=finca.id, estado="activo")
        animals_count = animals_query.count()
        female_count = animals_query.filter_by(sexo="hembra").count()
        male_count = animals_query.filter_by(sexo="macho").count()
        average_weight = (
            db.session.query(func.avg(GanaderiaAnimal.peso_actual))
            .filter(
                GanaderiaAnimal.finca_id == finca.id,
                GanaderiaAnimal.estado == "activo",
                GanaderiaAnimal.peso_actual.isnot(None),
            )
            .scalar()
        )
        pending_followups = ganaderia_collapse_batches(
            ganaderia_pending_followups([finca.id]), keep_births=True
        )
        upcoming_births = [
            item for item in pending_followups
            if ganaderia_is_birth_followup(item) and item.proxima_fecha >= today
        ]
        overdue_followups = [item for item in pending_followups if item.proxima_fecha < today]
        recent_activities = (
            GanaderiaActividad.query.filter_by(finca_id=finca.id)
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .limit(400)
            .all()
        )
        recent_activities = ganaderia_collapse_batches(recent_activities)[:6]
        animal_ids = {item.animal_id for item in upcoming_births + recent_activities if item.animal_id}
        animal_names = {
            animal.id: animal.nombre or animal.codigo
            for animal in GanaderiaAnimal.query.filter(GanaderiaAnimal.id.in_(animal_ids)).all()
        } if animal_ids else {}
        overview = ganaderia_farm_overview(finca, today)
        birth_items = [
            item for item in ganaderia_pending_followups([finca.id])
            if ganaderia_is_birth_followup(item)
        ]
        recent_births = (
            GanaderiaActividad.query.filter_by(finca_id=finca.id, tipo="parto")
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .limit(5)
            .all()
        )
        births_summary = {
            "late": sum(1 for item in birth_items if item.proxima_fecha <= today),
            "next30": sum(1 for item in birth_items if today < item.proxima_fecha <= today + timedelta(days=30)),
            "recent": recent_births,
        }
        return render_template(
            "ganaderia_finca_detalle.html",
            current=current,
            finca=finca,
            overview=overview,
            births_summary=births_summary,
            milk_days=ganaderia_milk_days(finca.id, today - timedelta(days=6), today),
            brands=ganaderia_farm_brands(finca.id),
            veterinarians=veterinarians,
            farm_users=farm_users,
            available_vets=available_vets,
            assigned_vet_ids=set(vet_ids),
            created=request.args.get("created") == "1",
            user_created=request.args.get("user_created") == "1",
            edited=request.args.get("edited") == "1",
            user_linked=request.args.get("user_linked"),
            error=request.args.get("error"),
            animals_count=animals_count,
            female_count=female_count,
            male_count=male_count,
            average_weight=average_weight,
            paddocks_count=GanaderiaPotrero.query.filter_by(finca_id=finca.id, activo=True).count(),
            pending_count=sum(
                1 for item in pending_followups
                if today <= item.proxima_fecha <= today + timedelta(days=30)
            ),
            overdue_count=len(overdue_followups),
            upcoming_births=upcoming_births,
            recent_activities=recent_activities,
            animal_names=animal_names,
            activity_label=ganaderia_activity_label,
            today=today,
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/fierros")
    @ganaderia_login_required
    def ganaderia_fierros(finca_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        return render_template(
            "ganaderia_fierros.html",
            current=ganaderia_current_user(),
            finca=finca,
            brands=ganaderia_farm_brands(finca.id),
            brand_counts=dict(
                db.session.query(GanaderiaAnimalFierro.fierro_id, func.count(GanaderiaAnimalFierro.animal_id))
                .join(GanaderiaFierro, GanaderiaFierro.id == GanaderiaAnimalFierro.fierro_id)
                .filter(GanaderiaFierro.finca_id == finca.id)
                .group_by(GanaderiaAnimalFierro.fierro_id)
                .all()
            ),
            brand_saved=request.args.get("fierro") == "1",
            brand_removed=request.args.get("fierro") == "0",
            error=request.args.get("error"),
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/fierros")
    @app.post("/ganaderia/fincas/<int:finca_id>/fierros/<int:fierro_id>/editar")
    @ganaderia_login_required
    def ganaderia_guardar_fierro(finca_id, fierro_id=None):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        brand = (
            GanaderiaFierro.query.filter_by(id=fierro_id, finca_id=finca.id).first_or_404()
            if fierro_id
            else None
        )
        letters, owner, error = ganaderia_clean_brand(
            request.form.get("letras"), request.form.get("dueno")
        )
        if not error and any(
            item.letras == letters and item.id != fierro_id for item in ganaderia_farm_brands(finca.id)
        ):
            error = f"El fierro {letters} ya está registrado en esta finca."
        if error:
            return redirect(url_for("ganaderia_fierros", finca_id=finca.id, error=error))
        try:
            if not brand:
                brand = GanaderiaFierro(finca_id=finca.id, fecha_registro=datetime.utcnow())
                db.session.add(brand)
            brand.letras = letters
            brand.dueno = owner
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_fierros", finca_id=finca.id, error="No se pudo guardar el fierro."))
        return redirect(url_for("ganaderia_fierros", finca_id=finca.id, fierro="1"))

    @app.post("/ganaderia/fincas/<int:finca_id>/fierros/<int:fierro_id>/quitar")
    @ganaderia_login_required
    def ganaderia_quitar_fierro(finca_id, fierro_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        brand = GanaderiaFierro.query.filter_by(id=fierro_id, finca_id=finca.id).first_or_404()
        if GanaderiaAnimalFierro.query.filter_by(fierro_id=brand.id).first():
            return redirect(url_for(
                "ganaderia_fierros",
                finca_id=finca.id,
                error=f"No se puede quitar el fierro {brand.letras} porque hay animales que lo llevan.",
            ))
        try:
            db.session.delete(brand)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_fierros", finca_id=finca.id, error="No se pudo quitar el fierro."))
        return redirect(url_for("ganaderia_fierros", finca_id=finca.id, fierro="0"))

    @app.post("/ganaderia/fincas/<int:finca_id>/usuarios")
    @ganaderia_operador_required
    def ganaderia_finca_crear_usuario(finca_id):
        """Da acceso a la finca: crea el propietario o, si ya existe, le agrega esta finca."""
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        name = request.form.get("nombre_completo", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        if not email or "@" not in email:
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="Ingresa un correo valido."))
        existing = GanaderiaUser.query.filter(func.lower(GanaderiaUser.email) == email).first()
        if existing:
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="Ya existe un usuario con ese correo. Cada propietario tiene una sola finca: usa otro correo."))
        error = None
        if not name:
            error = "Escribe el nombre del propietario."
        elif len(password) < 8:
            error = "La contrasena debe tener al menos 8 caracteres."
        elif password != password2:
            error = "Las contrasenas no coinciden."
        if error:
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error=error))
        try:
            user = GanaderiaUser(
                email=email,
                password=generate_password_hash(password),
                nombre_completo=name,
                rol="finca",
                activo=True,
                fecha_creacion=datetime.utcnow(),
            )
            db.session.add(user)
            db.session.flush()
            db.session.add(
                GanaderiaFincaUsuario(
                    user_id=user.id,
                    finca_id=finca.id,
                    fecha_asignacion=datetime.utcnow(),
                )
            )
            db.session.commit()
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, user_created="1"))
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="No se pudo crear el acceso."))

    @app.post("/ganaderia/fincas/<int:finca_id>/usuarios/<int:user_id>/quitar")
    @ganaderia_operador_required
    def ganaderia_finca_quitar_usuario(finca_id, user_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        link = GanaderiaFincaUsuario.query.filter_by(user_id=user_id, finca_id=finca.id).first()
        if link:
            try:
                db.session.delete(link)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="No se pudo quitar el acceso."))
        return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id))

    @app.post("/ganaderia/usuarios/<int:user_id>/fincas")
    @ganaderia_superadmin_required
    def ganaderia_usuario_fincas(user_id):
        user = GanaderiaUser.query.get_or_404(user_id)
        if user.rol != "finca":
            return redirect(url_for("ganaderia_usuarios", error="Solo los propietarios se asignan a fincas desde aqui."))
        selected = {int(value) for value in request.form.getlist("finca_ids") if value.isdigit()}
        valid = {row[0] for row in db.session.query(GanaderiaFinca.id).filter(GanaderiaFinca.id.in_(selected)).all()} if selected else set()
        if len(valid) != 1:
            return redirect(url_for("ganaderia_usuarios", error="Selecciona la finca del propietario (solo una)."))
        try:
            current_links = GanaderiaFincaUsuario.query.filter_by(user_id=user.id).all()
            for link in current_links:
                if link.finca_id not in valid:
                    db.session.delete(link)
            existing_ids = {link.finca_id for link in current_links}
            for farm_id in valid - existing_ids:
                db.session.add(GanaderiaFincaUsuario(user_id=user.id, finca_id=farm_id, fecha_asignacion=datetime.utcnow()))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_usuarios", error="No se pudieron guardar las fincas."))
        return redirect(url_for("ganaderia_usuarios", farms_saved=user.nombre_completo))

    @app.post("/ganaderia/usuarios/<int:user_id>/administrar")
    @ganaderia_superadmin_required
    def ganaderia_usuario_administrar(user_id):
        """Cambia nombre, tipo de usuario y fincas de un usuario del portal."""
        user = GanaderiaUser.query.get_or_404(user_id)
        name = request.form.get("nombre_completo", "").strip()
        role = request.form.get("rol", user.rol).strip().lower()
        selected = {int(value) for value in request.form.getlist("finca_ids") if value.isdigit()}
        valid = (
            {row[0] for row in db.session.query(GanaderiaFinca.id).filter(GanaderiaFinca.id.in_(selected)).all()}
            if selected
            else set()
        )
        back = lambda **kw: redirect(url_for("ganaderia_usuarios", **kw))
        if not name:
            return back(error="El nombre no puede quedar vacío.")
        if role not in {"finca", "empleado", "veterinario", "superadmin"}:
            return back(error="Selecciona un tipo de usuario válido.")
        if user.id == session.get("ganaderia_user_id") and role != user.rol:
            return back(error="No puedes cambiar tu propio tipo de usuario.")
        if user.rol == "superadmin" and role != "superadmin":
            others = GanaderiaUser.query.filter(
                GanaderiaUser.rol == "superadmin",
                GanaderiaUser.activo.is_(True),
                GanaderiaUser.id != user.id,
            ).count()
            if not others:
                return back(error="Debe quedar al menos un superadmin activo.")
        if role in {"finca", "empleado"} and len(valid) != 1:
            return back(error="Un usuario de finca o empleado necesita una sola finca.")
        try:
            user.nombre_completo = name
            user.rol = role
            owner_links = GanaderiaFincaUsuario.query.filter_by(user_id=user.id).all()
            keep_owner = valid if role in {"finca", "empleado"} else set()
            if role == "empleado" and not db.session.get(GanaderiaEmpleadoPermiso, user.id):
                ganaderia_save_employee_permissions(user, GANADERIA_EMPLOYEE_DEFAULT, session.get("ganaderia_user_id"))
            for link in owner_links:
                if link.finca_id not in keep_owner:
                    db.session.delete(link)
            for farm_id in keep_owner - {link.finca_id for link in owner_links}:
                db.session.add(GanaderiaFincaUsuario(user_id=user.id, finca_id=farm_id, fecha_asignacion=datetime.utcnow()))
            profile = GanaderiaVeterinario.query.filter_by(user_id=user.id).first()
            if role == "veterinario" and not profile:
                profile = GanaderiaVeterinario(user_id=user.id, fecha_registro=datetime.utcnow())
                db.session.add(profile)
                db.session.flush()
            if profile:
                keep_vet = valid if role == "veterinario" else set()
                vet_links = GanaderiaVeterinarioFinca.query.filter_by(veterinario_id=profile.id).all()
                for link in vet_links:
                    if link.finca_id not in keep_vet:
                        db.session.delete(link)
                for farm_id in keep_vet - {link.finca_id for link in vet_links}:
                    db.session.add(
                        GanaderiaVeterinarioFinca(
                            veterinario_id=profile.id,
                            finca_id=farm_id,
                            es_responsable=False,
                            fecha_asignacion=datetime.utcnow(),
                        )
                    )
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return back(error="No se pudieron guardar los cambios.")
        return back(farms_saved=user.nombre_completo)

    @app.post("/ganaderia/fincas/<int:finca_id>/veterinarios")
    @ganaderia_superadmin_required
    def ganaderia_finca_asignar_veterinario(finca_id):
        finca = GanaderiaFinca.query.get_or_404(finca_id)
        veterinarian_id = request.form.get("veterinario_id", type=int)
        veterinarian = GanaderiaVeterinario.query.get_or_404(veterinarian_id)
        existing = GanaderiaVeterinarioFinca.query.filter_by(
            veterinario_id=veterinarian.id,
            finca_id=finca.id,
        ).first()
        if not existing:
            db.session.add(
                GanaderiaVeterinarioFinca(
                    veterinario_id=veterinarian.id,
                    finca_id=finca.id,
                    es_responsable=False,
                    fecha_asignacion=datetime.utcnow(),
                )
            )
            db.session.commit()
        return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id))

    @app.route("/ganaderia/fincas/<int:finca_id>/animales", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_animales(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        error = None
        form_values = {
            "codigo": "",
            "nombre": "",
            "raza": "",
            "sexo": "hembra",
            "fecha_nacimiento": "",
            "peso_actual": "",
            "procedencia": "",
            "madre_codigo": "",
            "padre_codigo": "",
            "potrero_id": request.args.get("potrero_id", "").strip(),
            "observaciones": "",
            "tipo_animal": request.args.get("tipo_animal", "").strip(),
            "origen": "",
            "peso_nacimiento": "",
            "fierro_id": "",
            "fierro_letras": "",
            "fierro_dueno": "",
        }
        if form_values["tipo_animal"] == "reproductor":
            form_values["sexo"] = "macho"
        if request.method == "POST":
            form_values = {key: request.form.get(key, "").strip() for key in form_values}
            sex = form_values["sexo"] if form_values["sexo"] in {"hembra", "macho"} else "hembra"
            birth_date = parse_optional_date(form_values["fecha_nacimiento"])
            paddock_id = int(form_values["potrero_id"]) if form_values["potrero_id"].isdigit() else None
            paddock = GanaderiaPotrero.query.filter_by(id=paddock_id, finca_id=finca.id).first() if paddock_id else None
            weight, weight_error = ganaderia_parse_weight(form_values["peso_actual"])
            birth_weight, birth_weight_error = ganaderia_parse_weight(form_values["peso_nacimiento"])
            error = weight_error or birth_weight_error
            origin = form_values["origen"]
            # Solo se guardan los datos que corresponden al origen elegido.
            if origin == "parto":
                form_values["procedencia"] = ""
            elif origin == "compra":
                form_values["madre_codigo"] = form_values["padre_codigo"] = ""
                birth_weight = None

            if not form_values["codigo"]:
                error = "El codigo o arete es obligatorio."
            elif origin not in GANADERIA_ORIGINS:
                error = "Indica si el animal es de parto o de compra."
            elif form_values["fecha_nacimiento"] and not birth_date:
                error = "La fecha de nacimiento no es valida."
            elif paddock_id and not paddock:
                error = "El potrero seleccionado no pertenece a esta finca."
            elif GanaderiaAnimal.query.filter_by(finca_id=finca.id, codigo=form_values["codigo"]).first():
                error = "Ya existe un animal con ese codigo en la finca."
            brand, brand_error = ganaderia_brand_from_form(finca.id)
            if not error:
                error = ganaderia_animal_type_error(form_values["tipo_animal"], sex) or brand_error

            if not error:
                photo_filename = None
                try:
                    photo_filename = save_animal_image(request.files.get("foto"))
                    animal = GanaderiaAnimal(
                        finca_id=finca.id,
                        potrero_id=paddock.id if paddock else None,
                        codigo=form_values["codigo"],
                        nombre=form_values["nombre"] or None,
                        raza=form_values["raza"] or None,
                        sexo=sex,
                        fecha_nacimiento=birth_date,
                        peso_actual=weight,
                        procedencia=form_values["procedencia"] or None,
                        madre_codigo=form_values["madre_codigo"] or None,
                        padre_codigo=form_values["padre_codigo"] or None,
                        foto=photo_filename,
                        estado="activo",
                        observaciones=form_values["observaciones"] or None,
                        fecha_registro=datetime.utcnow(),
                    )
                    record = ganaderia_animal_record(animal)
                    record.tipo = form_values["tipo_animal"] or None
                    record.origen = origin
                    record.peso_nacimiento = birth_weight
                    ganaderia_set_brand(animal, brand)
                    if weight is None and birth_weight is not None:
                        animal.peso_actual = birth_weight
                    db.session.add(animal)
                    db.session.flush()
                    if weight is not None:
                        # Primer punto del historial de pesos.
                        db.session.add(GanaderiaActividad(
                            finca_id=finca.id,
                            animal_id=animal.id,
                            tipo="pesaje",
                            titulo="Peso al registrar",
                            fecha=ganaderia_today(),
                            peso=weight,
                            realizada_por_user_id=current.id,
                            fecha_registro=datetime.utcnow(),
                        ))
                    db.session.commit()
                    return redirect(url_for("ganaderia_animal_detalle", finca_id=finca.id, animal_id=animal.id, created="1"))
                except ValueError as exc:
                    error = str(exc)
                except SQLAlchemyError:
                    db.session.rollback()
                    delete_animal_image(photo_filename)
                    error = "No se pudo registrar el animal."

        search = request.args.get("q", "").strip()
        status_filter = request.args.get("estado", "activo").strip().lower()
        sex_filter = request.args.get("sexo", "").strip().lower()
        query = GanaderiaAnimal.query.filter_by(finca_id=finca.id)
        if status_filter in {"activo", "inactivo", "vendido", "fallecido"}:
            query = query.filter(GanaderiaAnimal.estado == status_filter)
        else:
            status_filter = "todos"
        if sex_filter in {"hembra", "macho"}:
            query = query.filter(GanaderiaAnimal.sexo == sex_filter)
        else:
            sex_filter = ""
        type_filter = request.args.get("tipo", "").strip().lower()
        if type_filter in GANADERIA_ANIMAL_TYPES:
            query = query.join(GanaderiaAnimalFicha).filter(
                GanaderiaAnimalFicha.tipo == type_filter
            )
        else:
            type_filter = ""
        brands = ganaderia_farm_brands(finca.id)
        # Cuantos animales de la vista actual lleva cada fierro (None = sin fierro).
        brand_counts = dict(
            query.outerjoin(GanaderiaAnimalFierro, GanaderiaAnimalFierro.animal_id == GanaderiaAnimal.id)
            .with_entities(GanaderiaAnimalFierro.fierro_id, func.count(GanaderiaAnimal.id))
            .group_by(GanaderiaAnimalFierro.fierro_id)
            .all()
        )
        brand_filter = request.args.get("fierro", "").strip().lower()
        if brand_filter == "sin":
            query = query.filter(~GanaderiaAnimal.marca.has())
        elif brand_filter in {str(item.id) for item in brands}:
            query = query.filter(GanaderiaAnimal.marca.has(fierro_id=int(brand_filter)))
        else:
            brand_filter = ""
        if search:
            term = f"%{search}%"
            query = query.filter(
                or_(
                    GanaderiaAnimal.codigo.ilike(term),
                    GanaderiaAnimal.nombre.ilike(term),
                    GanaderiaAnimal.raza.ilike(term),
                )
            )
        animals = query.order_by(GanaderiaAnimal.estado.asc(), GanaderiaAnimal.codigo.asc()).all()
        paddocks = GanaderiaPotrero.query.filter_by(finca_id=finca.id, activo=True).order_by(GanaderiaPotrero.nombre.asc()).all()
        paddock_names = {item.id: item.nombre for item in paddocks}
        animal_ids = [animal.id for animal in animals]
        latest_activities = {}
        if animal_ids:
            activity_rows = (
                GanaderiaActividad.query.filter(GanaderiaActividad.animal_id.in_(animal_ids))
                .order_by(
                    GanaderiaActividad.animal_id.asc(),
                    GanaderiaActividad.fecha.desc(),
                    GanaderiaActividad.id.desc(),
                )
                .all()
            )
            for activity in activity_rows:
                latest_activities.setdefault(activity.animal_id, activity)
        return render_template(
            "ganaderia_animales.html",
            current=current,
            finca=finca,
            animals=animals,
            paddocks=paddocks,
            paddock_names=paddock_names,
            latest_activities=latest_activities,
            activity_label=ganaderia_activity_label,
            error=error,
            form_values=form_values,
            search=search,
            status_filter=status_filter,
            sex_filter=sex_filter,
            type_filter=type_filter,
            brands=brands,
            brand_filter=brand_filter,
            brand_counts=brand_counts,
            parent_options=ganaderia_parent_options(finca.id),
            animal_types=GANADERIA_ANIMAL_TYPES,
            animal_type_label=ganaderia_animal_type_label,
            age_label=ganaderia_animal_age_label,
            today=ganaderia_today(),
            moved=request.args.get("moved") == "1",
            move_error=request.args.get("move_error"),
            open_new=request.args.get("new") == "1",
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/animales/<int:animal_id>/mover")
    @ganaderia_login_required
    def ganaderia_mover_animal(finca_id, animal_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        animal = GanaderiaAnimal.query.filter_by(id=animal_id, finca_id=finca.id).first_or_404()
        paddock_id = request.form.get("potrero_id", type=int)
        new_paddock = (
            GanaderiaPotrero.query.filter_by(id=paddock_id, finca_id=finca.id, activo=True).first()
            if paddock_id
            else None
        )
        if paddock_id and not new_paddock:
            return redirect(url_for("ganaderia_animales", finca_id=finca.id, move_error="El lote seleccionado no pertenece a esta finca."))
        previous_paddock = (
            GanaderiaPotrero.query.filter_by(id=animal.potrero_id, finca_id=finca.id).first()
            if animal.potrero_id
            else None
        )
        if animal.potrero_id == (new_paddock.id if new_paddock else None):
            return redirect(url_for("ganaderia_animales", finca_id=finca.id))
        previous_name = previous_paddock.nombre if previous_paddock else "Sin lote"
        new_name = new_paddock.nombre if new_paddock else "Sin lote"
        try:
            animal.potrero_id = new_paddock.id if new_paddock else None
            db.session.add(
                GanaderiaActividad(
                    finca_id=finca.id,
                    animal_id=animal.id,
                    tipo="movimiento",
                    titulo="Cambio de lote o potrero",
                    fecha=ganaderia_today(),
                    resultado=f"{previous_name} → {new_name}",
                    observaciones=request.form.get("observaciones", "").strip() or None,
                    realizada_por_user_id=current.id,
                    fecha_registro=datetime.utcnow(),
                )
            )
            db.session.commit()
            return redirect(url_for("ganaderia_animales", finca_id=finca.id, moved="1"))
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_animales", finca_id=finca.id, move_error="No se pudo mover el animal."))

    def ganaderia_set_milking(paddock):
        """Marca o desmarca el espacio como de ordeno. Un repasto (engorde) no se ordena."""
        milking = request.form.get("de_ordeno") == "1" and paddock.tipo != "repasto"
        if milking and not paddock.marca_ordeno:
            paddock.marca_ordeno = GanaderiaPotreroOrdeno()
        elif not milking:
            paddock.marca_ordeno = None

    @app.post("/ganaderia/fincas/<int:finca_id>/potreros")
    @ganaderia_login_required
    def ganaderia_crear_potrero(finca_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        name = request.form.get("nombre", "").strip()
        paddock_type = request.form.get("tipo", "potrero").strip().lower()
        capacity_raw = request.form.get("capacidad", "").strip()
        if paddock_type not in {"potrero", "lote", "corral", "repasto"}:
            paddock_type = "potrero"
        if not name:
            return redirect(url_for("ganaderia_potreros", finca_id=finca.id, error="El nombre es obligatorio."))
        if GanaderiaPotrero.query.filter_by(finca_id=finca.id, nombre=name).first():
            return redirect(url_for("ganaderia_potreros", finca_id=finca.id, error="Ya existe un espacio con ese nombre."))
        try:
            paddock = GanaderiaPotrero(
                finca_id=finca.id,
                nombre=name,
                tipo=paddock_type,
                capacidad=int(capacity_raw) if capacity_raw.isdigit() else None,
                descripcion=request.form.get("descripcion", "").strip() or None,
                activo=True,
                fecha_registro=datetime.utcnow(),
            )
            ganaderia_set_milking(paddock)
            db.session.add(paddock)
            db.session.commit()
            return redirect(url_for("ganaderia_potreros", finca_id=finca.id, created="1"))
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_potreros", finca_id=finca.id, error="No se pudo crear el espacio."))

    @app.get("/ganaderia/fincas/<int:finca_id>/potreros")
    @ganaderia_login_required
    def ganaderia_potreros(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        paddocks = (
            GanaderiaPotrero.query.filter_by(finca_id=finca.id)
            .order_by(GanaderiaPotrero.activo.desc(), GanaderiaPotrero.nombre.asc())
            .all()
        )
        animal_counts = dict(
            db.session.query(GanaderiaAnimal.potrero_id, func.count(GanaderiaAnimal.id))
            .filter(
                GanaderiaAnimal.finca_id == finca.id,
                GanaderiaAnimal.estado == "activo",
                GanaderiaAnimal.potrero_id.isnot(None),
            )
            .group_by(GanaderiaAnimal.potrero_id)
            .all()
        )
        return render_template(
            "ganaderia_potreros.html",
            current=current,
            finca=finca,
            paddocks=paddocks,
            animal_counts=animal_counts,
            created=request.args.get("created") == "1",
            error=request.args.get("error"),
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/potreros/<int:potrero_id>")
    @ganaderia_login_required
    def ganaderia_potrero_detalle(finca_id, potrero_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        paddock = GanaderiaPotrero.query.filter_by(id=potrero_id, finca_id=finca.id).first_or_404()
        animals = (
            GanaderiaAnimal.query.filter_by(finca_id=finca.id, potrero_id=paddock.id)
            .order_by(GanaderiaAnimal.estado.asc(), GanaderiaAnimal.codigo.asc())
            .all()
        )
        animal_ids = [animal.id for animal in animals]
        latest_activities = {}
        if animal_ids:
            activities = (
                GanaderiaActividad.query.filter(GanaderiaActividad.animal_id.in_(animal_ids))
                .order_by(
                    GanaderiaActividad.animal_id.asc(),
                    GanaderiaActividad.fecha.desc(),
                    GanaderiaActividad.id.desc(),
                )
                .all()
            )
            for activity in activities:
                latest_activities.setdefault(activity.animal_id, activity)
        weights = [float(animal.peso_actual) for animal in animals if animal.peso_actual is not None]
        average_weight = round(sum(weights) / len(weights), 1) if weights else None
        occupancy_percent = (
            min(100, round((len(animals) / paddock.capacidad) * 100))
            if paddock.capacidad
            else None
        )
        today = ganaderia_today()
        return render_template(
            "ganaderia_potrero_detalle.html",
            milk_days=(
                ganaderia_milk_days(finca.id, today - timedelta(days=6), today, paddock.id)
                if paddock.de_ordeno
                else []
            ),
            current=current,
            finca=finca,
            paddock=paddock,
            animals=animals,
            latest_activities=latest_activities,
            activity_label=ganaderia_activity_label,
            average_weight=average_weight,
            occupancy_percent=occupancy_percent,
            edited=request.args.get("edited") == "1",
            error=request.args.get("error"),
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/partos")
    @ganaderia_login_required
    def ganaderia_partos(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        today = ganaderia_today()
        upcoming = [
            item for item in ganaderia_pending_followups([finca.id])
            if ganaderia_is_birth_followup(item)
        ]
        births = (
            GanaderiaActividad.query.filter_by(finca_id=finca.id, tipo="parto")
            .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
            .limit(50)
            .all()
        )
        animal_ids = {item.animal_id for item in upcoming + births if item.animal_id}
        animals = {
            animal.id: animal
            for animal in GanaderiaAnimal.query.filter(GanaderiaAnimal.id.in_(animal_ids)).all()
        } if animal_ids else {}
        return render_template(
            "ganaderia_partos.html",
            current=current,
            finca=finca,
            upcoming=upcoming,
            births=births,
            animals=animals,
            today=today,
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/animales/<int:animal_id>")
    @ganaderia_login_required
    def ganaderia_animal_detalle(finca_id, animal_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        animal = GanaderiaAnimal.query.filter_by(id=animal_id, finca_id=finca.id).first_or_404()
        paddock = GanaderiaPotrero.query.filter_by(id=animal.potrero_id, finca_id=finca.id).first() if animal.potrero_id else None
        activities = GanaderiaActividad.query.filter_by(
            finca_id=finca.id, animal_id=animal.id
        ).order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc()).all()
        latest_insemination = next(
            (item for item in activities if item.tipo in GANADERIA_SERVICE_TYPES),
            None,
        )
        estimated_due_date = (
            (latest_insemination.fecha + timedelta(days=283)).isoformat()
            if latest_insemination
            else ""
        )
        weighings = sorted(
            (item for item in activities if item.tipo == "pesaje" and item.peso is not None),
            key=lambda item: (item.fecha, item.id),
        )
        # Puntos (fecha, peso, etiqueta): el peso al nacer abre el historial.
        weight_points = [(item.fecha, float(item.peso), item.titulo) for item in weighings]
        if animal.peso_nacimiento is not None and animal.fecha_nacimiento and (
            not weight_points or animal.fecha_nacimiento <= weight_points[0][0]
        ):
            weight_points.insert(0, (animal.fecha_nacimiento, float(animal.peso_nacimiento), "Al nacer"))
        weight_history = []
        previous = None
        for item in weight_points:
            entry = {"fecha": item[0], "peso": item[1], "etiqueta": item[2], "ganancia": None, "gdp": None}
            if previous:
                days = (item[0] - previous[0]).days
                gain = item[1] - previous[1]
                entry["ganancia"] = round(gain, 1)
                entry["gdp"] = round(gain / days, 2) if days > 0 else None
            weight_history.append(entry)
            previous = item
        overall_gdp = None
        if len(weight_points) >= 2:
            span = (weight_points[-1][0] - weight_points[0][0]).days
            if span > 0:
                overall_gdp = round((weight_points[-1][1] - weight_points[0][1]) / span, 2)
        today = ganaderia_today()
        milk_records = (
            GanaderiaLecheAnimal.query.filter_by(finca_id=finca.id, animal_id=animal.id)
            .order_by(GanaderiaLecheAnimal.fecha.desc())
            .limit(90)
            .all()
        )
        sire_services = []
        service_names = {}
        parent_filter = {"padre_codigo" if animal.sexo == "macho" else "madre_codigo": animal.codigo}
        calves = (
            GanaderiaAnimal.query.filter_by(finca_id=finca.id, **parent_filter)
            .order_by(GanaderiaAnimal.fecha_nacimiento.desc(), GanaderiaAnimal.codigo.asc())
            .all()
        )
        parent_codes = [code for code in (animal.madre_codigo, animal.padre_codigo) if code]
        parents = {
            parent.codigo: parent
            for parent in (
                GanaderiaAnimal.query.filter(
                    GanaderiaAnimal.finca_id == finca.id, GanaderiaAnimal.codigo.in_(parent_codes)
                ).all()
                if parent_codes
                else []
            )
        }
        if animal.tipo_animal == "reproductor":
            sire_services = (
                GanaderiaActividad.query.filter_by(finca_id=finca.id, tipo="monta", producto=animal.codigo)
                .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
                .all()
            )
            service_ids = {item.animal_id for item in sire_services if item.animal_id}
            if service_ids:
                service_names = {
                    cow.id: cow.nombre or cow.codigo
                    for cow in GanaderiaAnimal.query.filter(GanaderiaAnimal.id.in_(service_ids)).all()
                }
        return render_template(
            "ganaderia_animal_detalle.html",
            milk_records=milk_records,
            milk_total=ganaderia_milk_total,
            milk_points=[
                {"fecha": item.fecha.isoformat(), "valor": ganaderia_milk_total(item), "etiqueta": "Leche del día"}
                for item in reversed(milk_records)
            ],
            brands=ganaderia_farm_brands(finca.id),
            sires=ganaderia_farm_sires(finca.id),
            sire_services=sire_services,
            calves=calves,
            parents=parents,
            born=request.args.get("born") == "1",
            origins=GANADERIA_ORIGINS,
            parent_options=ganaderia_parent_options(finca.id),
            last_sires=ganaderia_last_sires(finca.id),
            weight_points=[
                {"fecha": item[0].isoformat(), "peso": item[1], "etiqueta": item[2]}
                for item in weight_points
            ],
            service_names=service_names,
            animal_types=GANADERIA_ANIMAL_TYPES,
            animal_type_label=ganaderia_animal_type_label,
            weight_history=list(reversed(weight_history)),
            overall_gdp=overall_gdp,
            age_label=ganaderia_animal_age_label(animal.fecha_nacimiento, today),
            activity_deleted=request.args.get("activity_deleted") == "1",
            current=current,
            finca=finca,
            animal=animal,
            paddock=paddock,
            activities=activities,
            activity_label=ganaderia_activity_label,
            created=request.args.get("created") == "1",
            edited=request.args.get("edited") == "1",
            activity_created=request.args.get("activity_created") == "1",
            error=request.args.get("error"),
            edit_error=request.args.get("edit_error"),
            selected_activity_type=request.args.get("activity_type", ""),
            estimated_due_date=estimated_due_date,
            today=ganaderia_today(),
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/animales/<int:animal_id>/editar")
    @ganaderia_login_required
    def ganaderia_editar_animal(finca_id, animal_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        animal = GanaderiaAnimal.query.filter_by(id=animal_id, finca_id=finca.id).first_or_404()
        code = request.form.get("codigo", "").strip()
        sex = request.form.get("sexo", "").strip().lower()
        status = request.form.get("estado", "").strip().lower()
        birth_date_raw = request.form.get("fecha_nacimiento", "").strip()
        birth_date = parse_optional_date(birth_date_raw)
        weight_raw = request.form.get("peso_actual", "").strip()
        try:
            weight = Decimal(weight_raw) if weight_raw else None
        except Exception:
            weight = None
            error = "El peso debe ser un numero valido."
        else:
            error = None
            if weight is not None and weight < 0:
                error = "El peso no puede ser negativo."

        duplicate = (
            GanaderiaAnimal.query.filter(
                GanaderiaAnimal.finca_id == finca.id,
                GanaderiaAnimal.codigo == code,
                GanaderiaAnimal.id != animal.id,
            ).first()
            if code
            else None
        )
        if not code:
            error = "El codigo o arete es obligatorio."
        elif duplicate:
            error = "Ya existe otro animal con ese codigo en la finca."
        elif sex not in {"hembra", "macho"}:
            error = "Selecciona un sexo valido."
        elif status not in {"activo", "inactivo", "vendido", "fallecido"}:
            error = "Selecciona un estado valido."
        elif birth_date_raw and not birth_date:
            error = "La fecha de nacimiento no es valida."
        animal_type = request.form.get("tipo_animal", animal.tipo_animal).strip()
        origin = request.form.get("origen", animal.origen).strip()
        birth_weight, birth_weight_error = ganaderia_parse_weight(request.form.get("peso_nacimiento", ""))
        if not error:
            error = birth_weight_error or ganaderia_animal_type_error(animal_type, sex)
        brand, brand_error = ganaderia_brand_from_form(finca.id)
        error = error or brand_error
        if not error and origin and origin not in GANADERIA_ORIGINS:
            error = "Indica si el animal es de parto o de compra."
        if error:
            return redirect(url_for(
                "ganaderia_animal_detalle",
                finca_id=finca.id,
                animal_id=animal.id,
                edit_error=error,
            ))

        new_photo = None
        old_photo = animal.foto
        try:
            new_photo = save_animal_image(request.files.get("foto"))
            if animal.codigo != code:
                # Las montas guardan el arete del padron: se actualizan juntos.
                GanaderiaActividad.query.filter_by(
                    finca_id=finca.id, tipo="monta", producto=animal.codigo
                ).update({"producto": code}, synchronize_session=False)
                # Las crias tambien apuntan al arete de su padre o madre.
                parent_field = "padre_codigo" if animal.sexo == "macho" else "madre_codigo"
                GanaderiaAnimal.query.filter_by(
                    finca_id=finca.id, **{parent_field: animal.codigo}
                ).update({parent_field: code}, synchronize_session=False)
            animal.codigo = code
            record = ganaderia_animal_record(animal)
            record.tipo = animal_type or None
            record.origen = origin or None
            if "peso_nacimiento" in request.form:
                record.peso_nacimiento = birth_weight
            if "fierro_id" in request.form:
                ganaderia_set_brand(animal, brand)
            animal.nombre = request.form.get("nombre", "").strip() or None
            animal.sexo = sex
            animal.raza = request.form.get("raza", "").strip() or None
            animal.fecha_nacimiento = birth_date
            animal.peso_actual = weight
            if "procedencia" in request.form:
                animal.procedencia = request.form["procedencia"].strip() or None
            if "madre_codigo" in request.form:
                animal.madre_codigo = request.form["madre_codigo"].strip() or None
            if "padre_codigo" in request.form:
                animal.padre_codigo = request.form["padre_codigo"].strip() or None
            if new_photo:
                animal.foto = new_photo
            animal.estado = status
            animal.observaciones = request.form.get("observaciones", "").strip() or None
            db.session.commit()
            if new_photo and old_photo != new_photo:
                delete_animal_image(old_photo)
            return redirect(url_for(
                "ganaderia_animal_detalle",
                finca_id=finca.id,
                animal_id=animal.id,
                edited="1",
            ))
        except ValueError as exc:
            delete_animal_image(new_photo)
            return redirect(url_for(
                "ganaderia_animal_detalle",
                finca_id=finca.id,
                animal_id=animal.id,
                edit_error=str(exc),
            ))
        except SQLAlchemyError:
            db.session.rollback()
            delete_animal_image(new_photo)
            return redirect(url_for(
                "ganaderia_animal_detalle",
                finca_id=finca.id,
                animal_id=animal.id,
                edit_error="No se pudo actualizar el animal.",
            ))

    @app.post("/ganaderia/fincas/<int:finca_id>/palpaciones")
    @ganaderia_login_required
    def ganaderia_crear_palpacion_lote(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        if current.rol not in {"superadmin", "veterinario"}:
            abort(403)

        potrero_id = request.form.get("potrero_id", type=int)
        potrero = GanaderiaPotrero.query.filter_by(
            id=potrero_id, finca_id=finca.id, activo=True
        ).first()
        activity_date = parse_optional_date(request.form.get("fecha"))
        if not potrero:
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id,
                error="Selecciona un lote o potrero valido.", new_palpation="1",
            ))
        if potrero.tipo == "repasto":
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id,
                error="Los repastos son grupos de engorde y no admiten jornadas de palpacion.",
            ))
        if not activity_date:
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id,
                error="La fecha de palpacion es obligatoria.", new_palpation="1",
                potrero_id=potrero.id,
            ))

        females = GanaderiaAnimal.query.filter(
            GanaderiaAnimal.finca_id == finca.id,
            GanaderiaAnimal.potrero_id == potrero.id,
            GanaderiaAnimal.estado == "activo",
            func.lower(GanaderiaAnimal.sexo) == "hembra",
        ).order_by(GanaderiaAnimal.codigo.asc()).all()
        if not females:
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id,
                error=f"{potrero.nombre} no tiene hembras activas para palpar.",
                new_palpation="1", potrero_id=potrero.id,
            ))

        now = datetime.utcnow()
        try:
            batch = GanaderiaPalpacionLote(
                finca_id=finca.id,
                potrero_id=potrero.id,
                fecha=activity_date,
                titulo=request.form.get("titulo", "").strip() or f"Palpacion - {potrero.nombre}",
                observaciones=request.form.get("observaciones", "").strip() or None,
                estado="abierta",
                creada_por_user_id=current.id,
                fecha_registro=now,
            )
            db.session.add(batch)
            db.session.flush()
            for animal in females:
                db.session.add(GanaderiaPalpacionDetalle(
                    palpacion_lote_id=batch.id,
                    animal_id=animal.id,
                    fecha_registro=now,
                    fecha_actualizacion=now,
                ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id,
                error="No se pudo abrir la jornada de palpacion.", new_palpation="1",
            ))
        return redirect(url_for(
            "ganaderia_palpacion_lote", finca_id=finca.id, palpacion_id=batch.id,
        ))

    def ganaderia_get_palpacion_or_404(finca_id, palpacion_id):
        return GanaderiaPalpacionLote.query.filter_by(
            id=palpacion_id, finca_id=finca_id
        ).first_or_404()

    @app.get("/ganaderia/fincas/<int:finca_id>/palpaciones/<int:palpacion_id>")
    @ganaderia_login_required
    def ganaderia_palpacion_lote(finca_id, palpacion_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        batch = ganaderia_get_palpacion_or_404(finca.id, palpacion_id)
        potrero = GanaderiaPotrero.query.filter_by(
            id=batch.potrero_id, finca_id=finca.id
        ).first_or_404()
        details = GanaderiaPalpacionDetalle.query.filter_by(
            palpacion_lote_id=batch.id
        ).order_by(GanaderiaPalpacionDetalle.id.asc()).all()
        animals = GanaderiaAnimal.query.filter(
            GanaderiaAnimal.id.in_([item.animal_id for item in details])
        ).all() if details else []
        animals_by_id = {animal.id: animal for animal in animals}
        completed = sum(1 for item in details if item.resultado)
        return render_template(
            "ganaderia_palpacion_lote.html",
            current=current,
            finca=finca,
            batch=batch,
            potrero=potrero,
            details=details,
            animals_by_id=animals_by_id,
            completed=completed,
            total=len(details),
            result_labels={
                "prenada": "Prenada", "vacia": "Vacia",
                "dudosa": "Dudosa", "no_evaluada": "No evaluada",
            },
            finalized=request.args.get("finalized") == "1",
            error=request.args.get("error"),
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/palpaciones/<int:palpacion_id>/animales/<int:animal_id>")
    @ganaderia_login_required
    def ganaderia_guardar_palpacion_animal(finca_id, palpacion_id, animal_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        if current.rol not in {"superadmin", "veterinario"}:
            abort(403)
        batch = ganaderia_get_palpacion_or_404(finca.id, palpacion_id)
        if batch.estado != "abierta":
            return jsonify(error="La jornada ya fue finalizada."), 409
        detail = GanaderiaPalpacionDetalle.query.filter_by(
            palpacion_lote_id=batch.id, animal_id=animal_id
        ).first_or_404()
        payload = request.get_json(silent=True) or {}
        result = str(payload.get("resultado") or "").strip().lower()
        allowed_results = {"", "prenada", "vacia", "dudosa", "no_evaluada"}
        if result not in allowed_results:
            return jsonify(error="El resultado no es valido."), 400
        raw_days = payload.get("dias_gestacion")
        days = None
        if raw_days not in (None, ""):
            try:
                days = int(raw_days)
            except (TypeError, ValueError):
                return jsonify(error="Los dias de gestacion deben ser un numero."), 400
            if days < 0 or days > 283:
                return jsonify(error="Los dias de gestacion deben estar entre 0 y 283."), 400
        if result != "prenada":
            days = None
        detail.resultado = result or None
        detail.dias_gestacion = days
        detail.fecha_probable_parto = (
            batch.fecha + timedelta(days=283 - days)
            if result == "prenada" and days is not None else None
        )
        detail.observaciones = str(payload.get("observaciones") or "").strip() or None
        detail.fecha_actualizacion = datetime.utcnow()
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify(error="No se pudo guardar el resultado."), 500
        details = GanaderiaPalpacionDetalle.query.filter_by(
            palpacion_lote_id=batch.id
        ).all()
        return jsonify(
            saved=True,
            fecha_probable_parto=(
                detail.fecha_probable_parto.strftime("%d/%m/%Y")
                if detail.fecha_probable_parto else None
            ),
            completed=sum(1 for item in details if item.resultado),
            total=len(details),
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/palpaciones/<int:palpacion_id>/finalizar")
    @ganaderia_login_required
    def ganaderia_finalizar_palpacion_lote(finca_id, palpacion_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        if current.rol not in {"superadmin", "veterinario"}:
            abort(403)
        batch = ganaderia_get_palpacion_or_404(finca.id, palpacion_id)
        if batch.estado != "abierta":
            return redirect(url_for(
                "ganaderia_palpacion_lote", finca_id=finca.id,
                palpacion_id=batch.id,
            ))
        details = GanaderiaPalpacionDetalle.query.filter_by(
            palpacion_lote_id=batch.id
        ).all()
        missing = [item for item in details if not item.resultado]
        missing_days = [
            item for item in details
            if item.resultado == "prenada" and item.dias_gestacion is None
        ]
        if missing:
            error = "Registra el resultado de todos los animales antes de finalizar."
        elif missing_days:
            error = "Indica los dias de gestacion de todas las vacas prenadas."
        else:
            error = None
        if error:
            return redirect(url_for(
                "ganaderia_palpacion_lote", finca_id=finca.id,
                palpacion_id=batch.id, error=error,
            ))

        result_labels = {
            "prenada": "Prenada", "vacia": "Vacia",
            "dudosa": "Dudosa", "no_evaluada": "No evaluada",
        }
        now = datetime.utcnow()
        try:
            for detail in details:
                observation_parts = []
                if detail.dias_gestacion is not None:
                    observation_parts.append(f"Gestacion estimada: {detail.dias_gestacion} dias")
                if detail.observaciones:
                    observation_parts.append(detail.observaciones)
                db.session.add(GanaderiaActividad(
                    finca_id=finca.id,
                    animal_id=detail.animal_id,
                    tipo="palpacion",
                    titulo=batch.titulo,
                    fecha=batch.fecha,
                    proxima_fecha=detail.fecha_probable_parto,
                    resultado=result_labels.get(detail.resultado, detail.resultado),
                    observaciones=". ".join(observation_parts) or batch.observaciones,
                    realizada_por_user_id=current.id,
                    fecha_registro=now,
                ))
            batch.estado = "finalizada"
            batch.fecha_finalizacion = now
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "ganaderia_palpacion_lote", finca_id=finca.id,
                palpacion_id=batch.id,
                error="No se pudo finalizar la jornada de palpacion.",
            ))
        return redirect(url_for(
            "ganaderia_palpacion_lote", finca_id=finca.id,
            palpacion_id=batch.id, finalized="1",
        ))

    @app.get("/ganaderia/fincas/<int:finca_id>/palpaciones/<int:palpacion_id>/reporte")
    @ganaderia_login_required
    def ganaderia_reporte_palpacion_lote(finca_id, palpacion_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        batch = ganaderia_get_palpacion_or_404(finca.id, palpacion_id)
        if batch.estado != "finalizada":
            abort(409)
        potrero = GanaderiaPotrero.query.filter_by(id=batch.potrero_id).first_or_404()
        details = GanaderiaPalpacionDetalle.query.filter_by(
            palpacion_lote_id=batch.id
        ).order_by(GanaderiaPalpacionDetalle.id.asc()).all()
        animals = GanaderiaAnimal.query.filter(
            GanaderiaAnimal.id.in_([item.animal_id for item in details])
        ).all() if details else []
        animals_by_id = {animal.id: animal for animal in animals}
        labels = {
            "prenada": "Prenada", "vacia": "Vacia",
            "dudosa": "Dudosa", "no_evaluada": "No evaluada",
        }
        counts = {key: sum(item.resultado == key for item in details) for key in labels}
        buffer = BytesIO()
        styles = getSampleStyleSheet()
        document = SimpleDocTemplate(
            buffer, pagesize=letter, rightMargin=34, leftMargin=34,
            topMargin=34, bottomMargin=34,
        )
        story = [
            Paragraph("Reporte de palpacion por lote", styles["Title"]),
            Spacer(1, 8),
            Paragraph(f"<b>Finca:</b> {escape(finca.nombre)}", styles["BodyText"]),
            Paragraph(f"<b>Lote o potrero:</b> {escape(potrero.nombre)}", styles["BodyText"]),
            Paragraph(f"<b>Fecha:</b> {batch.fecha.strftime('%d/%m/%Y')}", styles["BodyText"]),
            Spacer(1, 12),
            Paragraph(
                " | ".join(f"{label}: {counts[key]}" for key, label in labels.items()),
                styles["BodyText"],
            ),
            Spacer(1, 12),
        ]
        rows = [["Animal", "Resultado", "Dias", "Parto probable", "Observaciones"]]
        for detail in details:
            animal = animals_by_id.get(detail.animal_id)
            animal_name = f"{animal.codigo} - {animal.nombre or 'Sin nombre'}" if animal else str(detail.animal_id)
            rows.append([
                animal_name,
                labels.get(detail.resultado, detail.resultado or "Pendiente"),
                str(detail.dias_gestacion) if detail.dias_gestacion is not None else "-",
                detail.fecha_probable_parto.strftime("%d/%m/%Y") if detail.fecha_probable_parto else "-",
                detail.observaciones or "-",
            ])
        table = Table(rows, colWidths=[126, 74, 38, 82, 158], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1c4636")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#cfd9d2")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f7f5")]),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(table)
        document.build(story)
        buffer.seek(0)
        safe_name = secure_filename(f"palpacion-{finca.nombre}-{potrero.nombre}-{batch.fecha.isoformat()}")
        return send_file(
            buffer, mimetype="application/pdf", as_attachment=True,
            download_name=f"{safe_name or 'reporte-palpacion'}.pdf",
        )

    @app.route("/ganaderia/fincas/<int:finca_id>/actividades", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_actividades(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        allowed_types = {
            "pesaje", "vacunacion", "desparasitacion", "tratamiento",
            "reproduccion", "inseminacion", "monta", "palpacion", "parto", "secado",
            "destete", "identificacion", "movimiento", "visita", "manejo",
        }
        if request.method == "POST":
            activity_type = request.form.get("tipo", "").strip().lower()
            # La palpacion es un diagnostico: solo la registra el veterinario.
            if activity_type == "palpacion" and current.rol not in {"superadmin", "veterinario"}:
                abort(403)
            activity_mode = request.form.get("modo", "individual").strip().lower()
            animal_id = request.form.get("animal_id", type=int)
            animal = GanaderiaAnimal.query.filter_by(id=animal_id, finca_id=finca.id).first() if animal_id else None
            activity_date = parse_optional_date(request.form.get("fecha"))
            next_date = parse_optional_date(request.form.get("proxima_fecha"))
            title = request.form.get("titulo", "").strip()
            raw_result = request.form.get("resultado", "").strip()
            palpation_results = {"prenada": "Preñada", "vacia": "Vacía", "dudosa": "Dudosa"}
            group_entries = []
            is_batch = activity_mode in {"lote", "grupo"} and activity_type != "palpacion"
            batch_animals = []
            if is_batch or activity_mode == "finca":
                animal = None
                animal_id = None
            sire_code = request.form.get("padron", "").strip()
            if sire_code == "__otro__":
                sire_code = request.form.get("padron_otro", "").strip()
            calf = None
            calf_error = None
            if activity_type == "parto":
                next_date = None
                calf_alive = request.form.get("cria_estado", "viva") != "muerta"
                calf_sex = request.form.get("cria_sexo", "").strip().lower()
                calf_code = request.form.get("cria_codigo", "").strip()
                calf_weight, calf_error = ganaderia_parse_weight(request.form.get("cria_peso", ""))
                if not animal or animal.sexo != "hembra":
                    calf_error = "Selecciona la madre que pario."
                elif calf_sex not in {"hembra", "macho"} and calf_alive:
                    calf_error = "Indica el sexo de la cria."
                elif len(calf_code) > 60 or len(sire_code) > 60:
                    calf_error = "El arete es demasiado largo."
                elif calf_alive and calf_code and GanaderiaAnimal.query.filter_by(
                    finca_id=finca.id, codigo=calf_code
                ).first():
                    calf_error = "Ya existe un animal con el arete de la cria."
            if activity_type == "monta" and activity_date and not next_date:
                next_date = activity_date + timedelta(days=GANADERIA_GESTATION_DAYS)
            if is_batch:
                batch_query = GanaderiaAnimal.query.filter_by(finca_id=finca.id, estado="activo")
                if activity_mode == "lote":
                    batch_query = batch_query.filter(
                        GanaderiaAnimal.potrero_id == (request.form.get("potrero_id", type=int) or 0)
                    )
                else:
                    batch_ids = [int(value) for value in request.form.getlist("animal_ids") if value.isdigit()]
                    batch_query = batch_query.filter(GanaderiaAnimal.id.in_(batch_ids or [0]))
                batch_animals = batch_query.all()
                if activity_type in GANADERIA_FEMALE_TYPES:
                    batch_animals = [
                        item for item in batch_animals
                        if item.sexo == "hembra" and item.tipo_animal != "ternero"
                    ]
            if activity_type not in allowed_types:
                error = "Selecciona un tipo de actividad valido."
            elif not activity_date:
                error = "La fecha de la actividad es obligatoria."
            elif calf_error:
                error = calf_error
            elif is_batch and activity_type not in GANADERIA_GROUP_TYPES:
                error = "Esta actividad se registra animal por animal."
            elif is_batch and not batch_animals:
                error = (
                    "No hay hembras activas en la seleccion para esta actividad."
                    if activity_type in GANADERIA_FEMALE_TYPES
                    else "Selecciona un lote con animales o al menos un animal."
                )
            elif activity_type == "monta" and not is_batch and (not animal or animal.sexo != "hembra"):
                error = "Selecciona la hembra que recibio la monta."
            elif activity_type == "monta" and not sire_code:
                error = "Indica el padron de la monta."
            elif activity_type == "monta" and len(sire_code) > 140:
                error = "El nombre del padron es demasiado largo."
            elif activity_type == "palpacion" and activity_mode == "grupal":
                selected_ids = []
                for raw_id in request.form.getlist("animal_ids"):
                    try:
                        parsed_id = int(raw_id)
                    except (TypeError, ValueError):
                        continue
                    if parsed_id not in selected_ids:
                        selected_ids.append(parsed_id)
                group_animals = (
                    GanaderiaAnimal.query.filter(
                        GanaderiaAnimal.finca_id == finca.id,
                        GanaderiaAnimal.id.in_(selected_ids),
                        GanaderiaAnimal.estado == "activo",
                        func.lower(GanaderiaAnimal.sexo) == "hembra",
                    ).all()
                    if selected_ids
                    else []
                )
                animals_by_id = {item.id: item for item in group_animals}
                if not selected_ids:
                    error = "Selecciona al menos una vaca para la palpacion grupal."
                elif len(animals_by_id) != len(selected_ids):
                    error = "Uno de los animales seleccionados no esta disponible."
                else:
                    error = None
                    for selected_id in selected_ids:
                        group_animal = animals_by_id[selected_id]
                        group_result = request.form.get(
                            f"resultado_{selected_id}", ""
                        ).strip()
                        group_next_date = parse_optional_date(
                            request.form.get(f"proxima_fecha_{selected_id}")
                        )
                        if group_result not in palpation_results:
                            error = (
                                "Selecciona el resultado de la palpacion para "
                                f"{group_animal.nombre or group_animal.codigo}."
                            )
                            break
                        if group_result == "prenada" and not group_next_date:
                            error = (
                                "Indica la fecha probable de parto para "
                                f"{group_animal.nombre or group_animal.codigo}."
                            )
                            break
                        if group_result != "prenada":
                            group_next_date = None
                        group_entries.append(
                            (
                                group_animal,
                                palpation_results[group_result],
                                group_next_date,
                            )
                        )
            elif animal_id and not animal:
                error = "El animal seleccionado no pertenece a esta finca."
            elif activity_type == "palpacion" and not animal:
                error = "Selecciona la vaca que fue palpada."
            elif activity_type == "palpacion" and raw_result not in palpation_results:
                error = "Selecciona el resultado de la palpacion."
            elif activity_type == "palpacion" and raw_result == "prenada" and not next_date:
                error = "Indica la fecha probable de parto."
            else:
                error = None
            result_value = palpation_results.get(raw_result, raw_result)
            try:
                weight = Decimal(request.form.get("peso", "")) if request.form.get("peso", "").strip() else None
            except Exception:
                weight = None
                error = "El peso debe ser un numero valido."
            if error:
                target = "ganaderia_animal_detalle" if animal else "ganaderia_actividades"
                values = {
                    "finca_id": finca.id,
                    "error": error,
                    "activity_type": activity_type,
                    "activity_mode": activity_mode,
                }
                if animal:
                    values["animal_id"] = animal.id
                return redirect(url_for(target, **values))
            try:
                if activity_type == "palpacion" and activity_mode == "grupal":
                    for group_animal, group_result, group_next_date in group_entries:
                        db.session.add(
                            GanaderiaActividad(
                                finca_id=finca.id,
                                animal_id=group_animal.id,
                                tipo="palpacion",
                                titulo=title or "Palpación grupal",
                                fecha=activity_date,
                                proxima_fecha=group_next_date,
                                resultado=group_result,
                                observaciones=request.form.get(
                                    "observaciones", ""
                                ).strip()
                                or None,
                                realizada_por_user_id=current.id,
                                fecha_registro=datetime.utcnow(),
                            )
                        )
                else:
                    # Un registro por animal: asi cada expediente conserva su historial.
                    registered_at = datetime.utcnow().replace(microsecond=0)
                    if activity_type == "parto":
                        sex_label = {"hembra": "Hembra", "macho": "Macho"}.get(calf_sex, "Cría")
                        weight = None
                        if calf_alive:
                            calf = GanaderiaAnimal(
                                finca_id=finca.id,
                                potrero_id=animal.potrero_id,
                                codigo=calf_code or ganaderia_calf_code(finca.id, animal),
                                nombre=request.form.get("cria_nombre", "").strip()[:120] or None,
                                sexo=calf_sex,
                                fecha_nacimiento=activity_date,
                                peso_actual=calf_weight,
                                madre_codigo=animal.codigo,
                                padre_codigo=sire_code or None,
                                estado="activo",
                                fecha_registro=registered_at,
                            )
                            calf.ficha = GanaderiaAnimalFicha(
                                tipo="ternero", origen="parto", peso_nacimiento=calf_weight
                            )
                            db.session.add(calf)
                            result_value = f"Cría viva · {sex_label} · Arete {calf.codigo}"
                        else:
                            result_value = f"Nació muerta · {sex_label}" if calf_sex else "Nació muerta"
                        if animal.tipo_animal == "vaquilla":
                            # Al parir deja de ser vaquilla.
                            animal.ficha.tipo = "vaca_produccion"
                    product = sire_code if activity_type == "monta" else request.form.get("producto", "").strip()
                    target_ids = (
                        [item.id for item in batch_animals]
                        if is_batch
                        else [animal.id if animal else None]
                    )
                    for target_id in target_ids:
                        db.session.add(
                            GanaderiaActividad(
                                finca_id=finca.id,
                                animal_id=target_id,
                                tipo=activity_type,
                                titulo=title or ganaderia_activity_label(activity_type),
                                fecha=activity_date,
                                proxima_fecha=next_date,
                                producto=product or None,
                                dosis=request.form.get("dosis", "").strip() or None,
                                peso=None if is_batch else weight,
                                resultado=result_value or None,
                                observaciones=request.form.get("observaciones", "").strip() or None,
                                realizada_por_user_id=current.id,
                                fecha_registro=registered_at,
                            )
                        )
                if animal and activity_type == "pesaje" and weight is not None:
                    animal.peso_actual = weight
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                target = "ganaderia_animal_detalle" if animal else "ganaderia_actividades"
                values = {
                    "finca_id": finca.id,
                    "error": "No se pudo registrar la actividad.",
                    "activity_type": activity_type,
                    "activity_mode": activity_mode,
                }
                if animal:
                    values["animal_id"] = animal.id
                return redirect(url_for(target, **values))
            if calf:
                return redirect(url_for("ganaderia_animal_detalle", finca_id=finca.id, animal_id=calf.id, born="1"))
            if animal:
                return redirect(url_for("ganaderia_animal_detalle", finca_id=finca.id, animal_id=animal.id, activity_created="1"))
            return redirect(url_for(
                "ganaderia_actividades", finca_id=finca.id, created=len(batch_animals) if is_batch else 1
            ))

        animals = GanaderiaAnimal.query.filter_by(finca_id=finca.id, estado="activo").order_by(GanaderiaAnimal.codigo.asc()).all()
        activities = GanaderiaActividad.query.filter_by(finca_id=finca.id).order_by(
            GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc()
        ).limit(1000).all()
        activities = ganaderia_collapse_batches(activities)[:100]
        upcoming = ganaderia_collapse_batches(
            ganaderia_pending_followups([finca.id]), keep_births=True
        )[:30]
        group_paddocks = GanaderiaPotrero.query.filter_by(finca_id=finca.id, activo=True).order_by(
            GanaderiaPotrero.nombre.asc()
        ).all()
        animals_by_paddock = {}
        for animal in animals:
            animals_by_paddock[animal.potrero_id] = animals_by_paddock.get(animal.potrero_id, 0) + 1
        paddocks = GanaderiaPotrero.query.filter(
            GanaderiaPotrero.finca_id == finca.id,
            GanaderiaPotrero.activo.is_(True),
            GanaderiaPotrero.tipo != "repasto",
        ).order_by(GanaderiaPotrero.nombre.asc()).all()
        palpation_batches = GanaderiaPalpacionLote.query.filter_by(
            finca_id=finca.id
        ).order_by(
            GanaderiaPalpacionLote.fecha_registro.desc()
        ).limit(20).all()
        palpation_progress = {}
        for batch in palpation_batches:
            batch_details = GanaderiaPalpacionDetalle.query.filter_by(
                palpacion_lote_id=batch.id
            ).all()
            palpation_progress[batch.id] = (
                sum(1 for detail in batch_details if detail.resultado),
                len(batch_details),
            )
        paddock_names = {paddock.id: paddock.nombre for paddock in paddocks}
        # Nombres de todos los animales (tambien vendidos o fallecidos) para la bitacora.
        animal_names = {
            animal_id: (name or code)
            for animal_id, name, code in db.session.query(
                GanaderiaAnimal.id, GanaderiaAnimal.nombre, GanaderiaAnimal.codigo
            ).filter(GanaderiaAnimal.finca_id == finca.id).all()
        }
        animal_ids = [animal.id for animal in animals]
        estimated_due_dates = {}
        if animal_ids:
            inseminations = (
                GanaderiaActividad.query.filter(
                    GanaderiaActividad.finca_id == finca.id,
                    GanaderiaActividad.animal_id.in_(animal_ids),
                    GanaderiaActividad.tipo.in_(GANADERIA_SERVICE_TYPES),
                )
                .order_by(
                    GanaderiaActividad.animal_id.asc(),
                    GanaderiaActividad.fecha.desc(),
                    GanaderiaActividad.id.desc(),
                )
                .all()
            )
            for insemination in inseminations:
                estimated_due_dates.setdefault(
                    insemination.animal_id,
                    (insemination.fecha + timedelta(days=283)).isoformat(),
                )
        return render_template(
            "ganaderia_actividades.html",
            sires=ganaderia_farm_sires(finca.id),
            last_sires=ganaderia_last_sires(finca.id),
            group_paddocks=group_paddocks,
            animals_by_paddock=animals_by_paddock,
            current=current,
            finca=finca,
            animals=animals,
            female_animals=[
                animal for animal in animals if (animal.sexo or "").lower() == "hembra"
            ],
            activities=activities,
            upcoming=upcoming,
            paddocks=paddocks,
            paddock_names=paddock_names,
            palpation_batches=palpation_batches,
            palpation_progress=palpation_progress,
            animal_names=animal_names,
            estimated_due_dates=estimated_due_dates,
            activity_label=ganaderia_activity_label,
            created=request.args.get("created", type=int) or 0,
            deleted=request.args.get("deleted") == "1",
            error=request.args.get("error"),
            selected_activity_type=request.args.get("activity_type", ""),
            selected_activity_mode=request.args.get("activity_mode", "individual"),
            open_palpation_dialog=request.args.get("new_palpation") == "1",
            selected_paddock_id=request.args.get("potrero_id", type=int),
            today=ganaderia_today(),
        )

    @app.route("/ganaderia/cuenta", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_cuenta():
        current = ganaderia_current_user()
        if not current or not current.activo:
            session.clear()
            return redirect(url_for("login", portal="ganaderia"))
        error = None
        if request.method == "POST":
            current_password = request.form.get("password_actual", "")
            new_password = request.form.get("password", "")
            new_password2 = request.form.get("password2", "")
            if not check_password_hash(current.password, current_password):
                error = "La contraseña actual no es correcta."
            elif len(new_password) < 8:
                error = "La nueva contraseña debe tener al menos 8 caracteres."
            elif new_password != new_password2:
                error = "Las contraseñas nuevas no coinciden."
            else:
                try:
                    current.password = generate_password_hash(new_password)
                    db.session.commit()
                    return redirect(url_for("ganaderia_cuenta", saved="1"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo cambiar la contraseña. Intenta nuevamente."
        own_farm = None
        if current.rol in {"finca", "empleado"}:
            own_ids = ganaderia_accessible_farm_ids(current)
            own_farm = db.session.get(GanaderiaFinca, sorted(own_ids)[0]) if own_ids else None
        extra = {}
        if own_farm:
            vet_ids = [
                link.veterinario_id
                for link in GanaderiaVeterinarioFinca.query.filter_by(finca_id=own_farm.id).all()
            ]
            farm_vets = (
                db.session.query(GanaderiaVeterinario, GanaderiaUser)
                .join(GanaderiaUser, GanaderiaUser.id == GanaderiaVeterinario.user_id)
                .filter(GanaderiaVeterinario.id.in_(vet_ids))
                .all()
                if vet_ids
                else []
            )
            extra = {"finca": own_farm, "ganaderia_section": "configuracion", "farm_vets": farm_vets}
            if current.rol == "finca":
                extra["employees"] = ganaderia_farm_employees(own_farm.id)
                extra["employee_permissions"] = GANADERIA_EMPLOYEE_PERMISSIONS
                extra["employee_default"] = GANADERIA_EMPLOYEE_DEFAULT
                extra["employee_saved"] = request.args.get("empleado")
                extra["employee_error"] = request.args.get("empleado_error")
            elif current.rol == "empleado":
                labels = dict(GANADERIA_EMPLOYEE_PERMISSIONS)
                extra["my_permissions"] = [
                    labels[key] for key, _ in GANADERIA_EMPLOYEE_PERMISSIONS
                    if key in (ganaderia_employee_permissions(current) or set())
                ]
        return render_template(
            "ganaderia_cuenta.html",
            **extra,
            current=current,
            error=error,
            saved=request.args.get("saved") == "1",
        )

    def ganaderia_farm_employees(finca_id):
        """Empleados de una finca con sus permisos, para Configuracion."""
        user_ids = [link.user_id for link in GanaderiaFincaUsuario.query.filter_by(finca_id=finca_id).all()]
        if not user_ids:
            return []
        users = (
            GanaderiaUser.query.filter(GanaderiaUser.id.in_(user_ids), GanaderiaUser.rol == "empleado")
            .order_by(GanaderiaUser.activo.desc(), GanaderiaUser.nombre_completo.asc())
            .all()
        )
        return [{"user": user, "permisos": ganaderia_employee_permissions(user)} for user in users]

    def ganaderia_save_employee_permissions(user, keys, author_id):
        record = db.session.get(GanaderiaEmpleadoPermiso, user.id)
        if not record:
            record = GanaderiaEmpleadoPermiso(user_id=user.id)
            db.session.add(record)
        record.permisos = ",".join(key for key, _ in GANADERIA_EMPLOYEE_PERMISSIONS if key in keys)
        record.creado_por_user_id = record.creado_por_user_id or author_id
        record.fecha_actualizacion = datetime.utcnow()

    def ganaderia_owned_employee_or_403(current, user_id):
        """El propietario solo administra empleados de su propia finca."""
        if current.rol not in {"finca", "superadmin"}:
            abort(403)
        employee = GanaderiaUser.query.get_or_404(user_id)
        if employee.rol != "empleado":
            abort(404)
        if current.rol == "finca":
            own = set(ganaderia_accessible_farm_ids(current))
            theirs = {link.finca_id for link in GanaderiaFincaUsuario.query.filter_by(user_id=employee.id).all()}
            if not own & theirs:
                abort(403)
        return employee

    @app.post("/ganaderia/empleados")
    @ganaderia_login_required
    def ganaderia_crear_empleado():
        current = ganaderia_current_user()
        if current.rol != "finca":
            abort(403)
        own_ids = sorted(ganaderia_accessible_farm_ids(current))
        back = lambda **kw: redirect(url_for("ganaderia_cuenta", **kw) + "#empleados")
        if not own_ids:
            return back(empleado_error="Tu usuario no tiene finca asignada.")
        name = request.form.get("nombre_completo", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        keys = set(request.form.getlist("permisos")) & GANADERIA_EMPLOYEE_PERMISSION_KEYS
        if not name or not email or "@" not in email:
            return back(empleado_error="Escribe el nombre y un correo válido del empleado.")
        if len(password) < 8 or password != request.form.get("password2", ""):
            return back(empleado_error="La contraseña debe tener al menos 8 caracteres y coincidir.")
        if GanaderiaUser.query.filter(func.lower(GanaderiaUser.email) == email).first():
            return back(empleado_error="Ya existe un usuario con ese correo.")
        if not keys:
            return back(empleado_error="Marca al menos una cosa que el empleado pueda registrar.")
        try:
            employee = GanaderiaUser(
                email=email,
                password=generate_password_hash(password),
                nombre_completo=name,
                rol="empleado",
                activo=True,
                fecha_creacion=datetime.utcnow(),
            )
            db.session.add(employee)
            db.session.flush()
            db.session.add(GanaderiaFincaUsuario(user_id=employee.id, finca_id=own_ids[0], fecha_asignacion=datetime.utcnow()))
            ganaderia_save_employee_permissions(employee, keys, current.id)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return back(empleado_error="No se pudo crear el empleado. Intenta nuevamente.")
        return back(empleado=name)

    @app.post("/ganaderia/empleados/<int:user_id>")
    @ganaderia_login_required
    def ganaderia_editar_empleado(user_id):
        current = ganaderia_current_user()
        employee = ganaderia_owned_employee_or_403(current, user_id)
        target = "ganaderia_cuenta" if current.rol == "finca" else "ganaderia_usuarios"
        back = lambda **kw: redirect(url_for(target, **kw) + ("#empleados" if target == "ganaderia_cuenta" else ""))
        name = request.form.get("nombre_completo", "").strip()
        keys = set(request.form.getlist("permisos")) & GANADERIA_EMPLOYEE_PERMISSION_KEYS
        password = request.form.get("password", "")
        if not name:
            return back(empleado_error="El nombre no puede quedar vacío.")
        if not keys:
            return back(empleado_error="Marca al menos una cosa que el empleado pueda registrar.")
        if password and (len(password) < 8 or password != request.form.get("password2", "")):
            return back(empleado_error="La nueva contraseña debe tener al menos 8 caracteres y coincidir.")
        try:
            employee.nombre_completo = name
            if password:
                employee.password = generate_password_hash(password)
            ganaderia_save_employee_permissions(employee, keys, current.id)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return back(empleado_error="No se pudieron guardar los cambios.")
        return back(empleado=name)

    @app.post("/ganaderia/empleados/<int:user_id>/estado")
    @ganaderia_login_required
    def ganaderia_estado_empleado(user_id):
        current = ganaderia_current_user()
        employee = ganaderia_owned_employee_or_403(current, user_id)
        try:
            employee.activo = not employee.activo
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("ganaderia_cuenta", empleado=employee.nombre_completo) + "#empleados")

    @app.post("/ganaderia/usuarios/<int:user_id>/clave")
    @ganaderia_superadmin_required
    def ganaderia_usuario_clave(user_id):
        user = GanaderiaUser.query.get_or_404(user_id)
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        if len(password) < 8:
            return redirect(url_for("ganaderia_usuarios", error="La contraseña debe tener al menos 8 caracteres."))
        if password != password2:
            return redirect(url_for("ganaderia_usuarios", error="Las contraseñas no coinciden."))
        try:
            user.password = generate_password_hash(password)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_usuarios", error="No se pudo cambiar la contraseña."))
        return redirect(url_for("ganaderia_usuarios", password_reset=user.nombre_completo))

    @app.post("/ganaderia/fincas/<int:finca_id>/editar")
    @ganaderia_operador_required
    def ganaderia_editar_finca(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        name = request.form.get("nombre", "").strip()
        if not name:
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="El nombre de la finca es obligatorio."))
        try:
            finca.nombre = name
            for field in ("propietario", "telefono", "ubicacion", "direccion"):
                setattr(finca, field, request.form.get(field, "").strip() or None)
            if current.rol == "superadmin":
                finca.activa = request.form.get("activa") == "1"
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="No se pudo actualizar la finca."))
        return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, edited="1"))

    @app.post("/ganaderia/fincas/<int:finca_id>/veterinarios/<int:veterinario_id>/quitar")
    @ganaderia_superadmin_required
    def ganaderia_finca_quitar_veterinario(finca_id, veterinario_id):
        finca = GanaderiaFinca.query.get_or_404(finca_id)
        link = GanaderiaVeterinarioFinca.query.filter_by(
            veterinario_id=veterinario_id, finca_id=finca.id
        ).first()
        if link:
            try:
                db.session.delete(link)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id, error="No se pudo quitar al veterinario."))
        return redirect(url_for("ganaderia_finca_detalle", finca_id=finca.id))

    @app.post("/ganaderia/fincas/<int:finca_id>/potreros/<int:potrero_id>/editar")
    @ganaderia_login_required
    def ganaderia_editar_potrero(finca_id, potrero_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        paddock = GanaderiaPotrero.query.filter_by(id=potrero_id, finca_id=finca.id).first_or_404()
        name = request.form.get("nombre", "").strip()
        paddock_type = request.form.get("tipo", paddock.tipo).strip().lower()
        capacity_raw = request.form.get("capacidad", "").strip()
        error = None
        if not name:
            error = "El nombre es obligatorio."
        elif paddock_type not in {"potrero", "lote", "corral", "repasto"}:
            error = "Selecciona un tipo válido."
        elif capacity_raw and not capacity_raw.isdigit():
            error = "La capacidad debe ser un número entero."
        elif GanaderiaPotrero.query.filter(
            GanaderiaPotrero.finca_id == finca.id,
            GanaderiaPotrero.nombre == name,
            GanaderiaPotrero.id != paddock.id,
        ).first():
            error = "Ya existe otro espacio con ese nombre."
        if error:
            return redirect(url_for("ganaderia_potrero_detalle", finca_id=finca.id, potrero_id=paddock.id, error=error))
        try:
            paddock.nombre = name
            paddock.tipo = paddock_type
            paddock.capacidad = int(capacity_raw) if capacity_raw else None
            paddock.descripcion = request.form.get("descripcion", "").strip() or None
            paddock.activo = request.form.get("activo") == "1"
            ganaderia_set_milking(paddock)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ganaderia_potrero_detalle", finca_id=finca.id, potrero_id=paddock.id, error="No se pudo actualizar el espacio."))
        return redirect(url_for("ganaderia_potrero_detalle", finca_id=finca.id, potrero_id=paddock.id, edited="1"))

    @app.post("/ganaderia/fincas/<int:finca_id>/actividades/<int:actividad_id>/eliminar")
    @ganaderia_login_required
    def ganaderia_eliminar_actividad(finca_id, actividad_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        activity = GanaderiaActividad.query.filter_by(id=actividad_id, finca_id=finca.id).first_or_404()
        current = ganaderia_current_user()
        # El propietario solo puede borrar lo que el mismo registro.
        if current.rol not in {"superadmin", "veterinario"} and activity.realizada_por_user_id != current.id:
            abort(403)
        animal = (
            GanaderiaAnimal.query.filter_by(id=activity.animal_id, finca_id=finca.id).first()
            if activity.animal_id
            else None
        )
        try:
            was_weighing = activity.tipo == "pesaje" and activity.peso is not None
            if request.form.get("grupo") == "1" and ganaderia_batch_key(activity):
                GanaderiaActividad.query.filter(
                    GanaderiaActividad.finca_id == finca.id,
                    GanaderiaActividad.animal_id.isnot(None),
                    GanaderiaActividad.id != activity.id,
                    GanaderiaActividad.tipo == activity.tipo,
                    GanaderiaActividad.titulo == activity.titulo,
                    GanaderiaActividad.fecha == activity.fecha,
                    GanaderiaActividad.fecha_registro == activity.fecha_registro,
                    GanaderiaActividad.realizada_por_user_id == activity.realizada_por_user_id,
                ).delete(synchronize_session=False)
            db.session.delete(activity)
            db.session.flush()
            if animal and was_weighing:
                # El peso actual vuelve al ultimo pesaje que queda registrado.
                previous_weighing = (
                    GanaderiaActividad.query.filter(
                        GanaderiaActividad.animal_id == animal.id,
                        GanaderiaActividad.tipo == "pesaje",
                        GanaderiaActividad.peso.isnot(None),
                    )
                    .order_by(GanaderiaActividad.fecha.desc(), GanaderiaActividad.id.desc())
                    .first()
                )
                if previous_weighing:
                    animal.peso_actual = previous_weighing.peso
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            if animal:
                return redirect(url_for("ganaderia_animal_detalle", finca_id=finca.id, animal_id=animal.id, error="No se pudo eliminar la actividad."))
            return redirect(url_for("ganaderia_actividades", finca_id=finca.id, error="No se pudo eliminar la actividad."))
        if request.form.get("volver") == "animal" and animal:
            return redirect(url_for("ganaderia_animal_detalle", finca_id=finca.id, animal_id=animal.id, activity_deleted="1"))
        return redirect(url_for("ganaderia_actividades", finca_id=finca.id, deleted="1"))

    GANADERIA_MILK_PERIODS = {"7": "7 días", "30": "30 días", "90": "90 días", "365": "12 meses"}
    GANADERIA_MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

    def ganaderia_milk_total(record):
        return float((record.manana or 0) + (record.tarde or 0))

    def ganaderia_cow_milk(finca_id, start, end):
        """Leche anotada por vaca: (animal_id, fecha, litros, lote)."""
        rows = (
            db.session.query(
                GanaderiaLecheAnimal.animal_id,
                GanaderiaLecheAnimal.fecha,
                GanaderiaLecheAnimal.manana,
                GanaderiaLecheAnimal.tarde,
                GanaderiaLecheAnimalLote.leche_id,
                GanaderiaLecheAnimalLote.potrero_id,
                GanaderiaAnimal.potrero_id,
            )
            .join(GanaderiaAnimal, GanaderiaAnimal.id == GanaderiaLecheAnimal.animal_id)
            .outerjoin(GanaderiaLecheAnimalLote, GanaderiaLecheAnimalLote.leche_id == GanaderiaLecheAnimal.id)
            .filter(
                GanaderiaLecheAnimal.finca_id == finca_id,
                GanaderiaLecheAnimal.fecha.between(start, end),
            )
            .all()
        )
        # Los registros anteriores a los lotes no guardaron el suyo: se usa el lote actual.
        return [
            (animal_id, day, float((morning or 0) + (evening or 0)), saved_lot if link_id else current_lot)
            for animal_id, day, morning, evening, link_id, saved_lot, current_lot in rows
        ]

    def ganaderia_milk_days(finca_id, start, end, paddock_id=None, cow_milk=None):
        """Produccion por dia, de la fecha mas antigua a la mas reciente.

        Manda el total mas general que se haya anotado: el de la finca; si no hay,
        el de cada lote; y si un lote no tiene total, la suma de sus vacas. Asi la
        misma leche nunca se cuenta dos veces. Con paddock_id devuelve solo ese lote.
        """
        def count_label(number):
            return f"{number} {'vaca' if number == 1 else 'vacas'}"

        lots_by_day = {}
        for _, day, liters, lot_id in cow_milk if cow_milk is not None else ganaderia_cow_milk(finca_id, start, end):
            lot = lots_by_day.setdefault(day, {}).setdefault(lot_id, {"litros": 0.0, "vacas": 0, "es_total": False})
            lot["litros"] += liters
            lot["vacas"] += 1
        for record in GanaderiaLecheLote.query.filter(
            GanaderiaLecheLote.finca_id == finca_id,
            GanaderiaLecheLote.fecha.between(start, end),
        ).all():
            lots_by_day.setdefault(record.fecha, {})[record.potrero_id] = {
                "litros": ganaderia_milk_total(record), "vacas": record.vacas or 0, "es_total": True,
            }
        days = {}
        for day, lots in lots_by_day.items():
            if paddock_id:
                lots = {key: lot for key, lot in lots.items() if key == paddock_id}
                if not lots:
                    continue
            totals = [lot for lot in lots.values() if lot["es_total"]]
            cows = sum(lot["vacas"] for lot in lots.values() if not lot["es_total"])
            if paddock_id and totals:
                detail = "Total del lote" + (f" · {count_label(totals[0]['vacas'])}" if totals[0]["vacas"] else "")
            elif totals:
                detail = f"Total de {len(totals)} {'lote' if len(totals) == 1 else 'lotes'}" + (f" y {count_label(cows)}" if cows else "")
            else:
                detail = f"Suma de {count_label(cows)}"
            days[day] = {
                "fecha": day,
                "litros": sum(lot["litros"] for lot in lots.values()),
                "detalle": detail,
                "lotes": lots,
            }
        if not paddock_id:
            for record in GanaderiaLecheFinca.query.filter(
                GanaderiaLecheFinca.finca_id == finca_id,
                GanaderiaLecheFinca.fecha.between(start, end),
            ).all():
                day = days.setdefault(record.fecha, {"fecha": record.fecha, "lotes": {}})
                day["detalle"] = "Total de la finca" + (
                    f" · lotes y vacas suman {day['litros']:,.1f} L" if day["lotes"] else ""
                )
                day["litros"] = ganaderia_milk_total(record)
        return [days[key] for key in sorted(days)]

    def ganaderia_milking_paddocks(finca_id):
        """Lotes activos marcados como de ordeno."""
        return [
            paddock
            for paddock in GanaderiaPotrero.query.filter_by(finca_id=finca_id, activo=True)
            .order_by(GanaderiaPotrero.nombre.asc())
            .all()
            if paddock.de_ordeno
        ]

    def ganaderia_parse_milk(raw_value, limit):
        """Devuelve (litros, error). Acepta coma decimal; vacio es sin registro."""
        raw_value = (raw_value or "").strip().replace(",", ".")
        if not raw_value:
            return None, None
        try:
            liters = Decimal(raw_value)
        except Exception:
            return None, "Escribe los litros solo con números."
        if not liters.is_finite() or liters < 0:
            return None, "Escribe los litros solo con números."
        if liters > limit:
            return None, f"Revisa los litros: el máximo por ordeño es {limit:,}."
        return liters.quantize(Decimal("0.01")), None

    GANADERIA_FINANCE_CATEGORIES = {
        "entrada": [
            ("venta_leche", "Venta de leche"),
            ("venta_animales", "Venta de animales"),
            ("venta_derivados", "Venta de queso o derivados"),
            ("otro_ingreso", "Otro ingreso"),
        ],
        "salida": [
            ("alimento", "Alimento y concentrado"),
            ("medicamentos", "Medicamentos y vacunas"),
            ("veterinario", "Servicio veterinario"),
            ("salarios", "Mano de obra y salarios"),
            ("mantenimiento", "Mantenimiento y reparaciones"),
            ("combustible", "Combustible y transporte"),
            ("servicios", "Luz, agua y servicios"),
            ("compra_animales", "Compra de animales"),
            ("otro_gasto", "Otro gasto"),
        ],
    }
    GANADERIA_FINANCE_LABELS = {
        key: label for items in GANADERIA_FINANCE_CATEGORIES.values() for key, label in items
    }
    GANADERIA_FINANCE_PERIODS = {
        "mes": "Este mes", "anterior": "Mes pasado", "90": "3 meses", "365": "12 meses",
    }

    def ganaderia_finance_access(finca_id):
        """Las finanzas son del propietario: el veterinario no las ve."""
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        if current.rol == "veterinario" or not ganaderia_user_can(current, "finanzas"):
            abort(403)
        return current, finca

    def ganaderia_finance_range(period, today):
        first = today.replace(day=1)
        if period == "anterior":
            end = first - timedelta(days=1)
            return end.replace(day=1), end
        if period == "90":
            return today - timedelta(days=89), today
        if period == "365":
            start = today.replace(year=today.year - 1, month=today.month + 1, day=1) if today.month < 12 else today.replace(month=1, day=1)
            return start, today
        return first, today

    def ganaderia_money(value):
        return "L {:,.2f}".format(float(value or 0))

    @app.route("/ganaderia/fincas/<int:finca_id>/finanzas", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_finanzas(finca_id):
        current, finca = ganaderia_finance_access(finca_id)
        today = ganaderia_today()
        error = None
        form = {}
        if request.method == "POST":
            form = request.form.to_dict()
            kind = form.get("tipo", "")
            category = form.get("categoria", "")
            when = parse_optional_date(form.get("fecha"))
            def number(name):
                raw = (form.get(name) or "").replace(",", "").strip()
                try:
                    return Decimal(raw) if raw else None
                except (InvalidOperation, ValueError):
                    return None
            amount, liters, price = number("monto"), number("litros"), number("precio_litro")
            if category == "venta_leche" and liters and price and not amount:
                amount = (liters * price).quantize(Decimal("0.01"))
            valid_categories = {key for key, _ in GANADERIA_FINANCE_CATEGORIES.get(kind, [])}
            if kind not in GANADERIA_FINANCE_CATEGORIES or category not in valid_categories:
                error = "Elige si es entrada o salida y su categoría."
            elif not when or when > today:
                error = "Elige una fecha válida, de hoy o de un día anterior."
            elif not amount or amount <= 0:
                error = "Escribe el monto en lempiras."
            else:
                try:
                    db.session.add(GanaderiaFinanza(
                        finca_id=finca.id,
                        tipo=kind,
                        categoria=category,
                        fecha=when,
                        monto=amount,
                        litros=liters if category == "venta_leche" else None,
                        precio_litro=price if category == "venta_leche" else None,
                        contraparte=(form.get("contraparte") or "").strip()[:140] or None,
                        descripcion=(form.get("descripcion") or "").strip()[:300] or None,
                        registrado_por_user_id=current.id,
                        fecha_registro=datetime.utcnow(),
                    ))
                    db.session.commit()
                    return redirect(url_for("ganaderia_finanzas", finca_id=finca.id, periodo=request.args.get("periodo", "mes"), saved=kind))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar. Intenta nuevamente."

        period = request.args.get("periodo", "mes")
        if period not in GANADERIA_FINANCE_PERIODS:
            period = "mes"
        start, end = ganaderia_finance_range(period, today)
        rows = (
            GanaderiaFinanza.query.filter(
                GanaderiaFinanza.finca_id == finca.id,
                GanaderiaFinanza.fecha >= start,
                GanaderiaFinanza.fecha <= end,
            )
            .order_by(GanaderiaFinanza.fecha.desc(), GanaderiaFinanza.id.desc())
            .all()
        )
        income = sum(float(row.monto) for row in rows if row.tipo == "entrada")
        expense = sum(float(row.monto) for row in rows if row.tipo == "salida")
        milk_rows = [row for row in rows if row.categoria == "venta_leche"]
        milk_liters = sum(float(row.litros or 0) for row in milk_rows)
        milk_money = sum(float(row.monto) for row in milk_rows if row.litros)
        by_category = {}
        for row in rows:
            key = (row.tipo, row.categoria)
            by_category[key] = by_category.get(key, 0) + float(row.monto)
        def breakdown(kind, total):
            items = [
                {"label": GANADERIA_FINANCE_LABELS.get(cat, cat), "monto": amount, "pct": (amount / total * 100) if total else 0}
                for (row_kind, cat), amount in by_category.items() if row_kind == kind
            ]
            return sorted(items, key=lambda item: -item["monto"])
        months = []
        if period in {"90", "365"}:
            cursor = start.replace(day=1)
            while cursor <= end:
                key = (cursor.year, cursor.month)
                month_rows = [row for row in rows if (row.fecha.year, row.fecha.month) == key]
                months.append({
                    "label": f"{GANADERIA_MONTHS[cursor.month - 1]} {cursor.year}",
                    "entradas": sum(float(r.monto) for r in month_rows if r.tipo == "entrada"),
                    "salidas": sum(float(r.monto) for r in month_rows if r.tipo == "salida"),
                })
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            months.reverse()
        authors = {
            user.id: user.nombre_completo
            for user in GanaderiaUser.query.filter(
                GanaderiaUser.id.in_({row.registrado_por_user_id for row in rows if row.registrado_por_user_id} or {0})
            ).all()
        }
        return render_template(
            "ganaderia_finanzas.html",
            current=current,
            finca=finca,
            today=today,
            period=period,
            periods=GANADERIA_FINANCE_PERIODS,
            start=start,
            end=end,
            rows=rows,
            income=income,
            expense=expense,
            balance=income - expense,
            milk_liters=milk_liters,
            milk_price=(milk_money / milk_liters) if milk_liters else None,
            income_breakdown=breakdown("entrada", income),
            expense_breakdown=breakdown("salida", expense),
            months=months,
            authors=authors,
            categories=GANADERIA_FINANCE_CATEGORIES,
            labels=GANADERIA_FINANCE_LABELS,
            money=ganaderia_money,
            error=error,
            form=form,
            saved=request.args.get("saved"),
        )

    @app.post("/ganaderia/fincas/<int:finca_id>/finanzas/<int:movimiento_id>/eliminar")
    @ganaderia_login_required
    def ganaderia_finanza_eliminar(finca_id, movimiento_id):
        current, finca = ganaderia_finance_access(finca_id)
        row = GanaderiaFinanza.query.filter_by(id=movimiento_id, finca_id=finca.id).first_or_404()
        # El empleado solo borra lo que el mismo anoto.
        if current.rol == "empleado" and row.registrado_por_user_id != current.id:
            abort(403)
        try:
            db.session.delete(row)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("ganaderia_finanzas", finca_id=finca.id, periodo=request.args.get("periodo", "mes")))

    @app.get("/ganaderia/fincas/<int:finca_id>/leche")
    @ganaderia_login_required
    def ganaderia_leche(finca_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        today = ganaderia_today()
        period = request.args.get("periodo", "30")
        if period not in GANADERIA_MILK_PERIODS:
            period = "30"
        if period == "365":
            start = (
                today.replace(year=today.year - 1, month=today.month + 1, day=1)
                if today.month < 12
                else today.replace(month=1, day=1)
            )
        else:
            start = today - timedelta(days=int(period) - 1)
        cow_milk = ganaderia_cow_milk(finca.id, start, today)
        farm_days = ganaderia_milk_days(finca.id, start, today, cow_milk=cow_milk)
        # Se muestran los lotes de ordeno y los que tengan leche anotada en el periodo.
        milking_ids = {item.id for item in ganaderia_milking_paddocks(finca.id)}
        lots_with_milk = {key for day in farm_days for key in day["lotes"] if key}
        lots = [
            item
            for item in GanaderiaPotrero.query.filter_by(finca_id=finca.id).order_by(GanaderiaPotrero.nombre.asc()).all()
            if item.id in milking_ids | lots_with_milk
        ]
        lot_id = request.args.get("lote", type=int)
        selected_lot = next((item for item in lots if item.id == lot_id), None)
        days = (
            ganaderia_milk_days(finca.id, start, today, selected_lot.id, cow_milk)
            if selected_lot
            else farm_days
        )

        def milk_per_cow(day_lots):
            liters = sum(lot["litros"] for lot in day_lots if lot["vacas"])
            cow_count = sum(lot["vacas"] for lot in day_lots)
            return liters / cow_count if cow_count else None

        lot_summary = []
        for item in lots:
            records = [day["lotes"][item.id] for day in farm_days if item.id in day["lotes"]]
            if records:
                lot_summary.append({
                    "lote": item,
                    "promedio": sum(lot["litros"] for lot in records) / len(records),
                    "dias": len(records),
                    "por_vaca": milk_per_cow(records),
                })
        lot_summary.sort(key=lambda item: -item["promedio"])
        points = []
        if period == "365":
            months = {}
            for day in days:
                month = months.setdefault((day["fecha"].year, day["fecha"].month), [0.0, 0])
                month[0] += day["litros"]
                month[1] += 1
            year, number = start.year, start.month
            for _ in range(12):
                total, count = months.get((year, number), (None, 0))
                name = GANADERIA_MONTHS[number - 1]
                points.append({
                    "eje": name,
                    "titulo": f"{name} {year}",
                    "litros": round(total, 1) if count else None,
                    "detalle": f"{total / count:,.1f} L por día · {count} {'día anotado' if count == 1 else 'días anotados'}" if count else "",
                })
                year, number = (year + 1, 1) if number == 12 else (year, number + 1)
        else:
            by_date = {day["fecha"]: day for day in days}
            for offset in range(int(period)):
                current_day = start + timedelta(days=offset)
                day = by_date.get(current_day)
                points.append({
                    "eje": current_day.strftime("%d/%m"),
                    "titulo": current_day.strftime("%d/%m/%Y"),
                    "litros": round(day["litros"], 1) if day else None,
                    "detalle": day["detalle"] if day else "",
                })
        cow_totals = {}
        for animal_id, _, liters, cow_lot in cow_milk:
            if not selected_lot or cow_lot == selected_lot.id:
                cow_total, count = cow_totals.get(animal_id, (0.0, 0))
                cow_totals[animal_id] = (cow_total + liters, count + 1)
        cows = []
        if cow_totals:
            for animal in GanaderiaAnimal.query.filter(GanaderiaAnimal.id.in_(cow_totals)).all():
                cow_total, count = cow_totals[animal.id]
                cows.append({"animal": animal, "total": cow_total, "dias": count, "promedio": cow_total / count})
        cows.sort(key=lambda item: (-item["promedio"], item["animal"].codigo))
        total = sum(day["litros"] for day in days)
        return render_template(
            "ganaderia_leche.html",
            current=ganaderia_current_user(),
            finca=finca,
            period=period,
            periods=GANADERIA_MILK_PERIODS,
            points=points,
            days=list(reversed(days)),
            cows=cows,
            total=total,
            daily_average=total / len(days) if days else None,
            best_day=max(days, key=lambda item: item["litros"]) if days else None,
            cow_average=milk_per_cow([lot for day in days for lot in day["lotes"].values()]),
            lots=lots,
            selected_lot=selected_lot,
            lot_summary=lot_summary,
            has_records=bool(days)
            or GanaderiaLecheLote.query.filter_by(finca_id=finca.id).first() is not None
            or GanaderiaLecheFinca.query.filter_by(finca_id=finca.id).first() is not None
            or GanaderiaLecheAnimal.query.filter_by(finca_id=finca.id).first() is not None,
            saved=request.args.get("guardada") == "1",
            today=today,
        )

    @app.route("/ganaderia/fincas/<int:finca_id>/leche/registrar", methods=["GET", "POST"])
    @ganaderia_login_required
    def ganaderia_registrar_leche(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        today = ganaderia_today()
        raw_date = request.values.get("fecha")
        selected = parse_optional_date(raw_date) if raw_date else today
        error = None
        if not selected or selected > today:
            error = "Elige una fecha válida, de hoy o de un día anterior."
            if request.method == "GET":
                selected = today
        shown_date = selected or today
        farm_record = GanaderiaLecheFinca.query.filter_by(finca_id=finca.id, fecha=shown_date).first()
        cow_records = {
            record.animal_id: record
            for record in GanaderiaLecheAnimal.query.filter_by(finca_id=finca.id, fecha=shown_date).all()
        }
        lot_records = {
            record.potrero_id: record
            for record in GanaderiaLecheLote.query.filter_by(finca_id=finca.id, fecha=shown_date).all()
        }
        milking_lots = ganaderia_milking_paddocks(finca.id)
        milking_ids = {item.id for item in milking_lots}
        extra_ids = set(lot_records) - milking_ids
        if extra_ids:
            milking_lots += GanaderiaPotrero.query.filter(GanaderiaPotrero.id.in_(extra_ids)).all()
        groups = {item.id: {"lote": item, "vacas": []} for item in milking_lots}
        no_lot = {"lote": None, "vacas": []}
        lot_sizes = {}
        rows = [("finca", None, farm_record)]
        # Hembras de los lotes de ordeno, vacas en produccion de cualquier lugar y
        # cualquiera que ya tenga leche anotada ese dia.
        for animal in (
            GanaderiaAnimal.query.filter_by(finca_id=finca.id, sexo="hembra")
            .order_by(GanaderiaAnimal.codigo.asc())
            .all()
        ):
            record = cow_records.get(animal.id)
            milked = animal.estado == "activo" and animal.tipo_animal != "ternero" and (
                animal.potrero_id in milking_ids or animal.tipo_animal == "vaca_produccion"
            )
            if milked and animal.potrero_id:
                lot_sizes[animal.potrero_id] = lot_sizes.get(animal.potrero_id, 0) + 1
            if not record and not milked:
                continue
            cow_lot = record.lote.potrero_id if record and record.lote else animal.potrero_id
            groups.get(cow_lot, no_lot)["vacas"].append(animal)
            rows.append((f"vaca_{animal.id}", animal, record))
        rows += [(f"lote_{item.id}", item, lot_records.get(item.id)) for item in milking_lots]
        values = {}
        for key, _, record in rows:
            for turn in ("manana", "tarde"):
                value = getattr(record, turn) if record else None
                values[f"{key}_{turn}"] = f"{value.normalize():f}" if value is not None else ""
        # Lo que habia al abrir la pagina: solo se guarda lo que la persona cambio,
        # para no borrar lo que otro usuario anoto mientras tanto.
        originals = dict(values)
        if request.method == "POST":
            now = datetime.utcnow()
            parsed = {}
            for name in values:
                if name not in request.form:
                    continue
                values[name] = request.form[name].strip()
                originals[name] = request.form.get(f"antes_{name}", "").strip()
                if values[name] == originals[name]:
                    continue
                limit = 100 if name.startswith("vaca_") else 100000
                liters, field_error = ganaderia_parse_milk(values[name], limit)
                parsed[name] = liters
                error = error or field_error
            if not error:
                try:
                    for key, target, record in rows:
                        changes = {
                            turn: parsed[f"{key}_{turn}"]
                            for turn in ("manana", "tarde")
                            if f"{key}_{turn}" in parsed
                        }
                        if not changes:
                            continue
                        if not record and key == "finca":
                            record = GanaderiaLecheFinca(finca_id=finca.id, fecha=selected)
                        elif not record and key.startswith("lote_"):
                            record = GanaderiaLecheLote(
                                finca_id=finca.id,
                                potrero_id=target.id,
                                fecha=selected,
                                vacas=lot_sizes.get(target.id, 0),
                            )
                        elif not record:
                            record = GanaderiaLecheAnimal(finca_id=finca.id, animal_id=target.id, fecha=selected)
                            record.lote = GanaderiaLecheAnimalLote(potrero_id=target.potrero_id)
                        for turn, liters in changes.items():
                            setattr(record, turn, liters)
                        if record.manana is None and record.tarde is None:
                            if record.id:
                                db.session.delete(record)
                            continue
                        record.registrada_por_user_id = current.id
                        record.fecha_registro = now
                        db.session.add(record)
                    db.session.commit()
                    return redirect(url_for("ganaderia_leche", finca_id=finca.id, guardada="1"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar la leche. Intenta de nuevo."
        return render_template(
            "ganaderia_leche_registrar.html",
            current=current,
            finca=finca,
            groups=list(groups.values()),
            no_lot=no_lot,
            values=values,
            originals=originals,
            selected=shown_date,
            today=today,
            error=error,
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/padrones")
    @ganaderia_login_required
    def ganaderia_padrones(finca_id):
        current = ganaderia_current_user()
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        sires = ganaderia_farm_sires(finca.id)
        codes = [sire.codigo for sire in sires]
        services, last_service, calves = {}, {}, {}
        if codes:
            for code, total, last in (
                db.session.query(
                    GanaderiaActividad.producto,
                    func.count(GanaderiaActividad.id),
                    func.max(GanaderiaActividad.fecha),
                )
                .filter(
                    GanaderiaActividad.finca_id == finca.id,
                    GanaderiaActividad.tipo == "monta",
                    GanaderiaActividad.producto.in_(codes),
                )
                .group_by(GanaderiaActividad.producto)
                .all()
            ):
                services[code], last_service[code] = total, last
            calves = dict(
                db.session.query(GanaderiaAnimal.padre_codigo, func.count(GanaderiaAnimal.id))
                .filter(GanaderiaAnimal.finca_id == finca.id, GanaderiaAnimal.padre_codigo.in_(codes))
                .group_by(GanaderiaAnimal.padre_codigo)
                .all()
            )
        return render_template(
            "ganaderia_padrones.html",
            current=current,
            finca=finca,
            sires=sires,
            services=services,
            last_service=last_service,
            calves=calves,
            age_label=ganaderia_animal_age_label,
            today=ganaderia_today(),
        )

    @app.get("/ganaderia/fincas/<int:finca_id>/animales.csv")
    @ganaderia_login_required
    def ganaderia_exportar_animales(finca_id):
        finca = ganaderia_get_accessible_farm_or_404(finca_id)
        animals = (
            GanaderiaAnimal.query.filter_by(finca_id=finca.id)
            .order_by(GanaderiaAnimal.estado.asc(), GanaderiaAnimal.codigo.asc())
            .all()
        )
        paddock_names = {
            item.id: item.nombre
            for item in GanaderiaPotrero.query.filter_by(finca_id=finca.id).all()
        }
        today = ganaderia_today()
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Arete", "Nombre", "Tipo", "Sexo", "Raza", "Nacimiento", "Edad", "Peso actual (lb)",
            "Espacio productivo", "Estado", "Origen", "Peso al nacer (lb)", "Madre", "Padre", "Procedencia",
            "Fierro", "Dueño del fierro", "Observaciones",
        ])
        for animal in animals:
            writer.writerow([
                animal.codigo,
                animal.nombre or "",
                ganaderia_animal_type_label(animal),
                "Hembra" if animal.sexo == "hembra" else "Macho",
                animal.raza or "",
                animal.fecha_nacimiento.strftime("%d/%m/%Y") if animal.fecha_nacimiento else "",
                ganaderia_animal_age_label(animal.fecha_nacimiento, today) or "",
                f"{animal.peso_actual:.2f}" if animal.peso_actual is not None else "",
                paddock_names.get(animal.potrero_id, ""),
                (animal.estado or "").capitalize(),
                GANADERIA_ORIGINS.get(animal.origen, ""),
                f"{animal.peso_nacimiento:.2f}" if animal.peso_nacimiento is not None else "",
                animal.madre_codigo or "",
                animal.padre_codigo or "",
                animal.procedencia or "",
                animal.fierro.letras if animal.fierro else "",
                (animal.fierro.dueno or "") if animal.fierro else "",
                (animal.observaciones or "").replace("\n", " "),
            ])
        # BOM para que Excel abra correctamente los acentos.
        payload = BytesIO(("﻿" + output.getvalue()).encode("utf-8"))
        safe_name = secure_filename(f"inventario-{finca.nombre}-{today.isoformat()}") or "inventario"
        return send_file(payload, mimetype="text/csv", as_attachment=True, download_name=f"{safe_name}.csv")

    @app.get("/inicio")
    @login_required
    def inicio_movil():
        """Menú principal para celular: botones grandes a cada sección.

        Los botones se arman en el navegador a partir del menú lateral
        (mobile_nav.js), así respetan los mismos permisos por rol."""
        return render_template("inicio.html", user=session.get("user"))

    @app.get("/dashboard")
    @login_required
    def dashboard():
        now = datetime.utcnow()
        cutoff = now - timedelta(days=30)

        # ===== Dashboard ADMIN (vista completa, como antes) =====
        try:
            clientes_count = Cliente.query.count()
            productos_count = Producto.query.filter_by(activo=True).count()
            facturas_credito_count = FacturaContado.query.filter_by(estado="credito").count()
            pedidos_total = (
                db.session.query(func.coalesce(func.sum(Pedido.total), 0)).scalar() or 0
            )
            credito_total = (
                db.session.query(func.coalesce(func.sum(FacturaContado.total), 0))
                .filter(FacturaContado.estado == "credito")
                .scalar()
                or 0
            )
            credito_menor_30 = (
                db.session.query(func.coalesce(func.sum(FacturaContado.total), 0))
                .filter(
                    FacturaContado.estado == "credito",
                    FacturaContado.fecha >= cutoff,
                )
                .scalar()
                or 0
            )
            credito_mayor_30 = (
                db.session.query(func.coalesce(func.sum(FacturaContado.total), 0))
                .filter(
                    FacturaContado.estado == "credito",
                    FacturaContado.fecha < cutoff,
                )
                .scalar()
                or 0
            )
            cobros_personales_pendientes = (
                CobroPersonal.query.filter_by(estado="pendiente").count()
            )
            cobros_personales_saldo = (
                db.session.query(func.coalesce(func.sum(CobroPersonal.saldo), 0))
                .filter(CobroPersonal.estado == "pendiente")
                .scalar()
                or 0
            )
            facturas_pendientes_raw = (
                FacturaContado.query.filter_by(estado="credito")
                .order_by(FacturaContado.fecha.asc())
                .all()
            )
            clientes_map = {
                cliente.id: (cliente.nombre or "Cliente sin nombre").strip()
                for cliente in Cliente.query.all()
            }
            vendedores_map = build_user_name_map(
                [
                    factura.usuario_id
                    for factura in facturas_pendientes_raw
                    if factura.usuario_id
                ]
            )
            facturas_pendientes_cobro = []
            for factura in facturas_pendientes_raw:
                total = factura.total or Decimal("0")
                abonado = factura.pago or Decimal("0")
                saldo = total - abonado
                if saldo <= 0:
                    continue
                facturas_pendientes_cobro.append(
                    {
                        "id": factura.id,
                        "numero_factura": (factura.numero_factura or "Sin numero").strip(),
                        "cliente": clientes_map.get(
                            factura.cliente_id, "Cliente no disponible"
                        ),
                        "fecha_label": (
                            factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-"
                        ),
                        "total": total,
                        "abonado": abonado,
                        "saldo": saldo,
                        "vendedor": (
                            vendedores_map.get(factura.usuario_id, "General") or "General"
                        ).strip(),
                    }
                )
            cobros_pendientes_raw = (
                db.session.query(CobroPersonal, User)
                .outerjoin(User, CobroPersonal.usuario_id == User.id)
                .filter(CobroPersonal.estado == "pendiente")
                .order_by(
                    CobroPersonal.fecha_vencimiento.is_(None),
                    CobroPersonal.fecha_vencimiento.asc(),
                    CobroPersonal.fecha.desc(),
                )
                .all()
            )
            cobros_personales_pendientes_lista = []
            for cobro, usuario in cobros_pendientes_raw:
                responsable = (
                    usuario.nombre_completo
                    if usuario and usuario.nombre_completo
                    else (usuario.username if usuario else "N/A")
                )
                cobros_personales_pendientes_lista.append(
                    {
                        "id": cobro.id,
                        "numero_cobro": cobro.numero_cobro,
                        "nombre": cobro.nombre,
                        "concepto": cobro.concepto,
                        "fecha_label": (
                            cobro.fecha.strftime("%d/%m/%Y") if cobro.fecha else "-"
                        ),
                        "vencimiento_label": (
                            cobro.fecha_vencimiento.strftime("%d/%m/%Y")
                            if cobro.fecha_vencimiento
                            else "-"
                        ),
                        "total": cobro.total or Decimal("0"),
                        "saldo": cobro.saldo or Decimal("0"),
                        "responsable": (responsable or "N/A").strip(),
                    }
                )
            month_names = {
                1: "Ene",
                2: "Feb",
                3: "Mar",
                4: "Abr",
                5: "May",
                6: "Jun",
                7: "Jul",
                8: "Ago",
                9: "Sep",
                10: "Oct",
                11: "Nov",
                12: "Dic",
            }

            def month_start_with_offset(reference, offset):
                month_index = reference.year * 12 + reference.month - 1 + offset
                return datetime(month_index // 12, month_index % 12 + 1, 1)

            month_points = []
            base_month = datetime(now.year, now.month, 1)
            for index, offset in enumerate(range(-5, 1)):
                start_month = month_start_with_offset(base_month, offset)
                end_month = month_start_with_offset(base_month, offset + 1)
                total_month = (
                    db.session.query(func.coalesce(func.sum(FacturaContado.total), 0))
                    .filter(FacturaContado.estado != "anulada")
                    .filter(FacturaContado.fecha >= start_month)
                    .filter(FacturaContado.fecha < end_month)
                    .scalar()
                    or 0
                )
                personal_charges_month = (
                    db.session.query(func.coalesce(func.sum(CobroPersonal.total), 0))
                    .filter(CobroPersonal.estado != "anulado")
                    .filter(CobroPersonal.fecha >= start_month)
                    .filter(CobroPersonal.fecha < end_month)
                    .scalar()
                    or 0
                )
                total_month = total_month + personal_charges_month
                month_points.append(
                    {
                        "label": month_names[start_month.month],
                        "total": float(total_month or 0),
                        "x": 8 + (index * 16.8),
                    }
                )

            product_period_start = month_start_with_offset(base_month, -5)
            product_period_end = month_start_with_offset(base_month, 1)
            top_product_rows = (
                db.session.query(
                    Producto.id,
                    Producto.codigo,
                    Producto.nombre,
                    func.sum(DetalleFacturaContado.subtotal).label("total"),
                )
                .join(
                    DetalleFacturaContado,
                    DetalleFacturaContado.producto_id == Producto.id,
                )
                .join(
                    FacturaContado,
                    FacturaContado.id == DetalleFacturaContado.factura_id,
                )
                .filter(FacturaContado.estado != "anulada")
                .filter(FacturaContado.fecha >= product_period_start)
                .filter(FacturaContado.fecha < product_period_end)
                .group_by(Producto.id, Producto.codigo, Producto.nombre)
                .order_by(func.sum(DetalleFacturaContado.subtotal).desc())
                .limit(5)
                .all()
            )
            top_product_ids = [row.id for row in top_product_rows]
            product_month_totals = {
                product_id: [0.0 for _ in month_points]
                for product_id in top_product_ids
            }
            if top_product_ids:
                product_sales_rows = (
                    db.session.query(
                        DetalleFacturaContado.producto_id,
                        FacturaContado.fecha,
                        DetalleFacturaContado.subtotal,
                    )
                    .join(
                        FacturaContado,
                        FacturaContado.id == DetalleFacturaContado.factura_id,
                    )
                    .filter(DetalleFacturaContado.producto_id.in_(top_product_ids))
                    .filter(FacturaContado.estado != "anulada")
                    .filter(FacturaContado.fecha >= product_period_start)
                    .filter(FacturaContado.fecha < product_period_end)
                    .all()
                )
                first_month_index = (
                    product_period_start.year * 12 + product_period_start.month - 1
                )
                for product_id, invoice_date, subtotal in product_sales_rows:
                    if not invoice_date:
                        continue
                    month_index = (
                        invoice_date.year * 12 + invoice_date.month - 1
                    ) - first_month_index
                    if 0 <= month_index < len(month_points):
                        product_month_totals[product_id][month_index] += float(
                            subtotal or 0
                        )

            product_chart_peak = max(
                (
                    monthly_total
                    for totals in product_month_totals.values()
                    for monthly_total in totals
                ),
                default=0,
            )
            product_chart_colors = [
                "#0f766e",
                "#f59e0b",
                "#2563eb",
                "#db2777",
                "#7c3aed",
            ]
            top_product_series = []
            for color_index, row in enumerate(top_product_rows):
                monthly_totals = product_month_totals.get(row.id, [])
                points = []
                for index, total_value in enumerate(monthly_totals):
                    x_value = 8 + (index * 16.8)
                    y_value = (
                        30 - ((total_value / product_chart_peak) * 24)
                        if product_chart_peak
                        else 30
                    )
                    points.append(
                        {
                            "x": x_value,
                            "y": y_value,
                            "label": month_points[index]["label"],
                            "total": total_value,
                        }
                    )
                top_product_series.append(
                    {
                        "codigo": row.codigo,
                        "nombre": row.nombre,
                        "total": float(row.total or 0),
                        "color": product_chart_colors[color_index],
                        "points": points,
                        "polyline": " ".join(
                            f"{point['x']:.1f},{point['y']:.1f}" for point in points
                        ),
                    }
                )

            chart_peak = max([point["total"] for point in month_points] or [0])
            for point in month_points:
                if chart_peak:
                    point["y"] = 30 - ((point["total"] / chart_peak) * 24)
                else:
                    point["y"] = 30
            sales_chart_points = " ".join(
                f"{point['x']:.1f},{point['y']:.1f}" for point in month_points
            )
            sales_chart_area = (
                f"{month_points[0]['x']:.1f},32 {sales_chart_points} {month_points[-1]['x']:.1f},32"
                if month_points
                else ""
            )
            sales_current_month_total = month_points[-1]["total"] if month_points else 0
            sales_previous_month_total = month_points[-2]["total"] if len(month_points) > 1 else 0
            if sales_previous_month_total:
                sales_month_change = (
                    (sales_current_month_total - sales_previous_month_total)
                    / sales_previous_month_total
                ) * 100
            else:
                sales_month_change = 0
        except SQLAlchemyError:
            db.session.rollback()
            clientes_count = 0
            productos_count = 0
            facturas_credito_count = 0
            pedidos_total = 0
            credito_total = 0
            credito_menor_30 = 0
            credito_mayor_30 = 0
            cobros_personales_pendientes = 0
            cobros_personales_saldo = 0
            facturas_pendientes_cobro = []
            cobros_personales_pendientes_lista = []
            month_points = []
            sales_chart_points = ""
            sales_chart_area = ""
            sales_current_month_total = 0
            sales_month_change = 0
            top_product_series = []

        return render_template(
            "dashboard.html",
            user=session["user"],
            clientes_count=clientes_count,
            productos_count=productos_count,
            facturas_credito_count=facturas_credito_count,
            pedidos_total=pedidos_total,
            credito_total=credito_total,
            credito_menor_30=credito_menor_30,
            credito_mayor_30=credito_mayor_30,
            cobros_personales_pendientes=cobros_personales_pendientes,
            cobros_personales_saldo=cobros_personales_saldo,
            facturas_pendientes_cobro=facturas_pendientes_cobro,
            cobros_personales_pendientes_lista=cobros_personales_pendientes_lista,
            month_points=month_points,
            sales_chart_points=sales_chart_points,
            sales_chart_area=sales_chart_area,
            sales_current_month_total=sales_current_month_total,
            sales_month_change=sales_month_change,
            top_product_series=top_product_series,
            balance=_balance_general(),
        )

    @app.get("/dashboard-aves")
    def aves_dashboard():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))
        try:
            aves_clientes_count = AvesGranjaCliente.query.filter_by(activo=True).count()
            aves_lotes_count = AvesLote.query.filter_by(activo=True).count()
            aves_planes_count = (
                db.session.query(func.count(func.distinct(AvesPlan.plan_nombre)))
                .filter(AvesPlan.activo.is_(True))
                .scalar()
                or 0
            )
        except SQLAlchemyError:
            db.session.rollback()
            aves_clientes_count = 0
            aves_lotes_count = 0
            aves_planes_count = 0

        upcoming_activities = build_aves_upcoming_activities(days_ahead=30)
        upcoming_week_count = len(
            [activity for activity in upcoming_activities if activity["dias_restantes"] <= 7]
        )

        return render_template(
            "aves_dashboard.html",
            user=session["user"],
            aves_clientes_count=aves_clientes_count,
            aves_lotes_count=aves_lotes_count,
            aves_planes_count=aves_planes_count,
            upcoming_week_count=upcoming_week_count,
            upcoming_activities=upcoming_activities[:8],
        )

    @app.route("/aves/clientes", methods=["GET", "POST"])
    def aves_clientes():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        error = None
        open_create_client_modal = False
        form_values = {
            "nombre": "",
            "contacto": "",
            "telefono": "",
            "email": "",
            "direccion": "",
            "observaciones": "",
        }

        if request.method == "POST":
            action = (request.form.get("action") or "create_client").strip()
            nombre = (request.form.get("nombre") or "").strip()
            contacto = (request.form.get("contacto") or "").strip() or None
            telefono = (request.form.get("telefono") or "").strip() or None
            email = (request.form.get("email") or "").strip() or None
            direccion = (request.form.get("direccion") or "").strip() or None
            observaciones = (request.form.get("observaciones") or "").strip() or None
            form_values = {
                "nombre": nombre,
                "contacto": contacto or "",
                "telefono": telefono or "",
                "email": email or "",
                "direccion": direccion or "",
                "observaciones": observaciones or "",
            }
            open_create_client_modal = action == "create_client"

            if not nombre:
                error = "El nombre del cliente es obligatorio."

            if action == "delete_client":
                client_id_raw = (request.form.get("client_id") or "").strip()
                try:
                    client_id = int(client_id_raw)
                except ValueError:
                    client_id = 0

                if client_id <= 0:
                    error = "Cliente invalido."
                else:
                    try:
                        cliente = AvesGranjaCliente.query.filter_by(id=client_id, activo=True).first()
                        if not cliente:
                            error = "Cliente no encontrado."
                        else:
                            cliente.activo = False
                            db.session.commit()
                            return redirect(url_for("aves_clientes"))
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo eliminar el cliente."

            elif action == "update_client" and not error:
                client_id_raw = (request.form.get("client_id") or "").strip()
                try:
                    client_id = int(client_id_raw)
                except ValueError:
                    client_id = 0

                if client_id <= 0:
                    error = "Cliente invalido."

                if not error:
                    try:
                        cliente = AvesGranjaCliente.query.filter_by(id=client_id, activo=True).first()
                        if not cliente:
                            error = "Cliente no encontrado."
                        else:
                            cliente.nombre = nombre
                            cliente.contacto = contacto
                            cliente.telefono = telefono
                            cliente.email = email
                            cliente.direccion = direccion
                            cliente.observaciones = observaciones
                            db.session.commit()
                            return redirect(url_for("aves_clientes"))
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo actualizar el cliente."

            elif not error:
                try:
                    cliente = AvesGranjaCliente(
                        nombre=nombre,
                        contacto=contacto,
                        telefono=telefono,
                        email=email,
                        direccion=direccion,
                        observaciones=observaciones,
                        activo=True,
                        fecha_registro=datetime.utcnow(),
                    )
                    db.session.add(cliente)
                    db.session.commit()
                    return redirect(url_for("aves_clientes"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar el cliente."

        try:
            clientes_count = AvesGranjaCliente.query.filter_by(activo=True).count()
            clientes = (
                AvesGranjaCliente.query.filter_by(activo=True)
                .order_by(AvesGranjaCliente.nombre.asc(), AvesGranjaCliente.id.desc())
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            clientes_count = 0
            clientes = []
            if not error:
                error = "No se pudo cargar la informacion de clientes."

        return render_template(
            "aves_clientes.html",
            user=session["user"],
            error=error,
            clientes_count=clientes_count,
            clientes=clientes,
            open_create_client_modal=open_create_client_modal,
            form_values=form_values,
        )

    @app.route("/aves/lotes", methods=["GET", "POST"])
    def aves_lotes():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        error = None
        open_create_lote_modal = False
        form_values = {
            "nombre": "",
            "fecha_nacimiento": "",
            "cantidad_aves": "0",
            "observaciones": "",
        }

        if request.method == "POST":
            open_create_lote_modal = True
            nombre = (request.form.get("nombre") or "").strip()
            fecha_nacimiento_raw = (request.form.get("fecha_nacimiento") or "").strip()
            cantidad_aves_raw = (request.form.get("cantidad_aves") or "").strip()
            observaciones = (request.form.get("observaciones") or "").strip() or None
            form_values = {
                "nombre": nombre,
                "fecha_nacimiento": fecha_nacimiento_raw,
                "cantidad_aves": cantidad_aves_raw or "0",
                "observaciones": request.form.get("observaciones") or "",
            }

            if not nombre or not fecha_nacimiento_raw:
                error = "Lote y fecha de nacimiento son obligatorios."
            else:
                try:
                    fecha_nacimiento = datetime.strptime(
                        fecha_nacimiento_raw, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    error = "Fecha de nacimiento invalida."
                    fecha_nacimiento = None

            if not error:
                try:
                    cantidad_aves = int(cantidad_aves_raw or 0)
                    if cantidad_aves < 0:
                        raise ValueError
                except ValueError:
                    error = "La cantidad de aves debe ser un numero valido."

            if not error:
                try:
                    lote = AvesLote(
                        nombre=nombre,
                        encargado=None,
                        telefono=None,
                        fecha_nacimiento=fecha_nacimiento,
                        plan_nombre=None,
                        cantidad_aves=cantidad_aves,
                        observaciones=observaciones,
                        activo=True,
                        fecha_registro=datetime.utcnow(),
                    )
                    db.session.add(lote)
                    if error:
                        raise ValueError(error)
                    db.session.commit()
                    return redirect(url_for("aves_lotes"))
                except ValueError:
                    db.session.rollback()
                except SQLAlchemyError as exc:
                    db.session.rollback()
                    error = f"No se pudo guardar el lote. {exc}"

        try:
            all_active_plan_rows = (
                AvesPlan.query.filter_by(activo=True)
                .order_by(AvesPlan.plan_nombre.asc(), AvesPlan.edad_dias.asc(), AvesPlan.tipo.asc())
                .all()
            )
            lotes_raw = (
                AvesLote.query.filter_by(activo=True)
                .order_by(AvesLote.fecha_registro.desc(), AvesLote.id.desc())
                .all()
            )
            completed_rows = AvesLoteActividad.query.all()
            custom_plan_rows = AvesLotePlanPersonalizado.query.filter_by(activo=True).all()
            closure_rows = AvesLoteCierre.query.all()
        except SQLAlchemyError:
            db.session.rollback()
            all_active_plan_rows = []
            lotes_raw = []
            completed_rows = []
            custom_plan_rows = []
            closure_rows = []
            if not error:
                error = "No se pudo cargar la informacion de lotes."

        plans_by_name = {}
        for plan_row in all_active_plan_rows:
            plan_key = (plan_row.plan_nombre or "").strip().lower()
            if not plan_key:
                continue
            plans_by_name.setdefault(plan_key, []).append(plan_row)

        custom_by_lote = {}
        for custom_row in custom_plan_rows:
            custom_by_lote.setdefault(custom_row.lote_id, []).append(custom_row)

        closure_lookup = {row.lote_id: row for row in closure_rows}
        completed_lookup = build_aves_lote_activity_lookup(completed_rows)
        today = datetime.utcnow().date()
        lotes_view = []
        lotes_cerrados_view = []
        for lote in lotes_raw:
            plan_key = (lote.plan_nombre or "").strip().lower()
            selected_plan_rows, plan_source = build_aves_lote_plan_rows(
                lote,
                plans_by_name.get(plan_key, []),
                custom_by_lote.get(lote.id, []),
            )
            has_plan = bool(plan_key) or plan_source == "personalizado"
            schedule = build_aves_lote_schedule(
                lote,
                selected_plan_rows,
                activity_lookup=completed_lookup,
            )
            next_activity = next(
                (activity for activity in schedule if not activity["is_completed"]),
                None,
            )
            closure_row = closure_lookup.get(lote.id)
            lote_item = {
                "id": lote.id,
                "nombre": lote.nombre,
                "cliente_nombre": lote.encargado or "Sin cliente asignado",
                "plan_nombre": (
                    "Plan personalizado"
                    if plan_source == "personalizado"
                    else ((lote.plan_nombre or "").strip() or "Sin programa")
                ),
                "cantidad_aves": lote.cantidad_aves or 0,
                "fecha_nacimiento_label": lote.fecha_nacimiento.strftime("%d/%m/%Y"),
                "edad_semanas_label": aves_lote_age_weeks_label(
                    lote.fecha_nacimiento,
                    reference_date=(closure_row.fecha_cierre if closure_row else today),
                ),
                "next_activity": next_activity,
                "next_activity_label": (
                    next_activity["actividad_nombre"]
                    if next_activity
                    else ("Sin actividades pendientes" if has_plan else "Sin programa asignado")
                ),
                "next_activity_date": (
                    next_activity["fecha_programada_label"]
                    if next_activity
                    else ("-" if has_plan else "Pendiente")
                ),
                "next_activity_status": (
                    next_activity["status_label"]
                    if next_activity
                    else (
                        "Todo el plan esta al dia"
                        if has_plan
                        else "Asigna un programa para generar actividades"
                    )
                ),
                "plan_source": plan_source,
                "is_closed": bool(closure_row),
                "closed_label": (
                    closure_row.fecha_cierre.strftime("%d/%m/%Y") if closure_row else None
                ),
                "closed_reason": closure_row.motivo if closure_row else None,
            }
            if closure_row:
                lotes_cerrados_view.append(lote_item)
            else:
                lotes_view.append(lote_item)

        return render_template(
            "aves_lotes.html",
            user=session["user"],
            error=error,
            open_create_lote_modal=open_create_lote_modal,
            form_values=form_values,
            lotes=lotes_view,
            lotes_count=len(lotes_view),
            lotes_cerrados=lotes_cerrados_view,
            lotes_cerrados_count=len(lotes_cerrados_view),
        )

    @app.route("/aves/lotes/<int:lote_id>", methods=["GET", "POST"])
    def aves_lote_detalle(lote_id):
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        error = None
        try:
            lote = AvesLote.query.filter_by(id=lote_id, activo=True).first()
            clientes_options = (
                AvesGranjaCliente.query.filter_by(activo=True)
                .order_by(AvesGranjaCliente.nombre.asc(), AvesGranjaCliente.id.asc())
                .all()
            )
            all_active_plan_rows = (
                AvesPlan.query.filter_by(activo=True)
                .order_by(AvesPlan.plan_nombre.asc(), AvesPlan.edad_dias.asc(), AvesPlan.tipo.asc())
                .all()
            )
            completed_rows = (
                AvesLoteActividad.query.filter_by(lote_id=lote_id)
                .order_by(AvesLoteActividad.fecha_realizacion.desc(), AvesLoteActividad.id.desc())
                .all()
            )
            custom_plan_rows = (
                AvesLotePlanPersonalizado.query.filter_by(lote_id=lote_id, activo=True)
                .order_by(
                    AvesLotePlanPersonalizado.edad_dias.asc(),
                    AvesLotePlanPersonalizado.tipo.asc(),
                    AvesLotePlanPersonalizado.id.asc(),
                )
                .all()
            )
            closure_row = AvesLoteCierre.query.filter_by(lote_id=lote_id).first()
        except SQLAlchemyError:
            db.session.rollback()
            lote = None
            clientes_options = []
            all_active_plan_rows = []
            completed_rows = []
            custom_plan_rows = []
            closure_row = None
            error = "No se pudo cargar la informacion del lote."

        if not lote:
            return redirect(url_for("aves_lotes"))

        plan_groups = build_aves_plan_groups(all_active_plan_rows)
        plan_names = [group["name"] for group in plan_groups if group["is_complete"]]
        clients_by_id = {cliente.id: cliente for cliente in clientes_options}
        plans_by_id = {plan_row.id: plan_row for plan_row in all_active_plan_rows}
        custom_by_id = {row.id: row for row in custom_plan_rows}
        plans_by_name = {}
        for plan_row in all_active_plan_rows:
            plan_key = (plan_row.plan_nombre or "").strip().lower()
            if not plan_key:
                continue
            plans_by_name.setdefault(plan_key, []).append(plan_row)

        if request.method == "POST":
            action = (request.form.get("action") or "").strip()
            if action == "delete_lote":
                try:
                    AvesLoteActividad.query.filter_by(lote_id=lote.id).delete()
                    AvesLotePlanPersonalizado.query.filter_by(lote_id=lote.id).delete()
                    AvesLoteCierre.query.filter_by(lote_id=lote.id).delete()
                    db.session.delete(lote)
                    db.session.commit()
                    return redirect(url_for("aves_lotes"))
                except SQLAlchemyError as exc:
                    db.session.rollback()
                    error = f"No se pudo eliminar el lote. {exc}"

            if closure_row and action in {
                "update_lote",
                "complete_activity",
                "add_custom_activity",
                "delete_custom_activity",
            }:
                error = "El lote ya esta cerrado. Solo puedes consultarlo."

            if action == "update_lote" and not error:
                nombre = (request.form.get("nombre") or "").strip()
                fecha_nacimiento_raw = (request.form.get("fecha_nacimiento") or "").strip()
                cliente_id_raw = (request.form.get("cliente_id") or "").strip()
                plan_nombre = (request.form.get("plan_nombre") or "").strip()
                cantidad_aves_raw = (request.form.get("cantidad_aves") or "").strip()
                observaciones = (request.form.get("observaciones") or "").strip() or None

                if not nombre or not fecha_nacimiento_raw:
                    error = "Lote y fecha de nacimiento son obligatorios."
                else:
                    try:
                        fecha_nacimiento = datetime.strptime(
                            fecha_nacimiento_raw, "%Y-%m-%d"
                        ).date()
                    except ValueError:
                        error = "Fecha de nacimiento invalida."
                        fecha_nacimiento = None

                try:
                    cantidad_aves = int(cantidad_aves_raw or 0)
                    if cantidad_aves < 0:
                        raise ValueError
                except ValueError:
                    error = "La cantidad de aves debe ser un numero valido."
                    cantidad_aves = 0

                try:
                    cliente_id = int(cliente_id_raw) if cliente_id_raw else 0
                except ValueError:
                    cliente_id = 0

                cliente_selected = clients_by_id.get(cliente_id) if cliente_id else None
                if not error and cliente_id and not cliente_selected:
                    error = "Selecciona un cliente valido."

                if not error and plan_nombre and plan_nombre not in plan_names:
                    error = "Selecciona un programa valido y completo."

                if not error:
                    try:
                        lote.nombre = nombre
                        lote.encargado = cliente_selected.nombre if cliente_selected else None
                        lote.telefono = cliente_selected.telefono if cliente_selected else None
                        lote.fecha_nacimiento = fecha_nacimiento
                        lote.plan_nombre = plan_nombre or None
                        lote.cantidad_aves = cantidad_aves
                        lote.observaciones = observaciones
                        db.session.commit()
                        return redirect(url_for("aves_lote_detalle", lote_id=lote.id))
                    except SQLAlchemyError as exc:
                        db.session.rollback()
                        error = f"No se pudo guardar el lote. {exc}"

            if action == "add_custom_activity" and not error:
                custom_nombre = (request.form.get("custom_nombre") or "").strip()
                custom_tipo = normalize_aves_plan_type(request.form.get("custom_tipo"))
                custom_edad_dias_raw = (request.form.get("custom_edad_dias") or "").strip()
                custom_descripcion = (request.form.get("custom_descripcion") or "").strip() or None

                if not custom_nombre or not custom_tipo or not custom_edad_dias_raw:
                    error = "Nombre, tipo y dia son obligatorios para el plan personalizado."
                else:
                    try:
                        custom_edad_dias = int(custom_edad_dias_raw)
                        if custom_edad_dias < 0:
                            raise ValueError
                    except ValueError:
                        error = "El dia del plan personalizado debe ser valido."
                        custom_edad_dias = 0

                if not error:
                    try:
                        db.session.add(
                            AvesLotePlanPersonalizado(
                                lote_id=lote.id,
                                nombre=custom_nombre,
                                tipo=custom_tipo,
                                edad_dias=custom_edad_dias,
                                descripcion=custom_descripcion,
                                activo=True,
                                fecha_registro=datetime.utcnow(),
                            )
                        )
                        db.session.commit()
                        return redirect(url_for("aves_lote_detalle", lote_id=lote.id))
                    except SQLAlchemyError as exc:
                        db.session.rollback()
                        error = f"No se pudo guardar la actividad personalizada. {exc}"

            if action == "delete_custom_activity" and not error:
                custom_id_raw = (request.form.get("custom_id") or "").strip()
                try:
                    custom_id = int(custom_id_raw)
                except ValueError:
                    custom_id = 0

                custom_row = custom_by_id.get(custom_id)
                if not custom_row:
                    error = "No se encontro la actividad personalizada."
                else:
                    try:
                        custom_row.activo = False
                        db.session.commit()
                        return redirect(url_for("aves_lote_detalle", lote_id=lote.id))
                    except SQLAlchemyError as exc:
                        db.session.rollback()
                        error = f"No se pudo quitar la actividad personalizada. {exc}"

            if action == "complete_activity" and not error:
                plan_id_raw = (request.form.get("plan_id") or "").strip()
                fecha_programada_raw = (request.form.get("fecha_programada") or "").strip()
                fecha_realizacion_raw = (request.form.get("fecha_realizacion") or "").strip()
                comentarios = (request.form.get("comentarios") or "").strip() or None

                try:
                    plan_id = int(plan_id_raw) if plan_id_raw else 0
                except ValueError:
                    plan_id = 0

                source_row = custom_by_id.get(abs(plan_id)) if plan_id < 0 else plans_by_id.get(plan_id)
                if not source_row:
                    error = "No se encontro la actividad del plan."

                try:
                    fecha_programada = datetime.strptime(
                        fecha_programada_raw, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    error = "La fecha programada es invalida."
                    fecha_programada = None

                if not error:
                    try:
                        fecha_realizacion = datetime.strptime(
                            fecha_realizacion_raw, "%Y-%m-%d"
                        ).date()
                    except ValueError:
                        error = "La fecha de realizacion es invalida."
                        fecha_realizacion = None

                if not error:
                    try:
                        activity_row = AvesLoteActividad.query.filter_by(
                            lote_id=lote.id,
                            plan_id=plan_id,
                            fecha_programada=fecha_programada,
                        ).first()
                        if not activity_row:
                            activity_row = AvesLoteActividad(
                                lote_id=lote.id,
                                plan_id=plan_id,
                                actividad_nombre=source_row.nombre,
                                tipo=source_row.tipo,
                                edad_dias=int(source_row.edad_dias),
                                fecha_programada=fecha_programada,
                                fecha_realizacion=fecha_realizacion,
                                comentarios=comentarios,
                                fecha_registro=datetime.utcnow(),
                            )
                            db.session.add(activity_row)
                        else:
                            activity_row.fecha_realizacion = fecha_realizacion
                            activity_row.comentarios = comentarios
                        db.session.commit()
                        return redirect(url_for("aves_lote_detalle", lote_id=lote.id))
                    except SQLAlchemyError as exc:
                        db.session.rollback()
                        error = f"No se pudo registrar la actividad. {exc}"

            if action == "close_lote":
                fecha_cierre_raw = (request.form.get("fecha_cierre") or "").strip()
                motivo_cierre = (request.form.get("motivo_cierre") or "").strip()
                comentarios_cierre = (request.form.get("comentarios_cierre") or "").strip() or None

                if closure_row:
                    error = "El lote ya estaba cerrado."
                elif not fecha_cierre_raw or not motivo_cierre:
                    error = "Fecha y motivo de cierre son obligatorios."
                else:
                    try:
                        fecha_cierre = datetime.strptime(
                            fecha_cierre_raw, "%Y-%m-%d"
                        ).date()
                    except ValueError:
                        error = "La fecha de cierre es invalida."
                        fecha_cierre = None

                if not error:
                    try:
                        db.session.add(
                            AvesLoteCierre(
                                lote_id=lote.id,
                                fecha_cierre=fecha_cierre,
                                motivo=motivo_cierre,
                                comentarios=comentarios_cierre,
                                fecha_registro=datetime.utcnow(),
                            )
                        )
                        db.session.commit()
                        return redirect(url_for("aves_lotes"))
                    except SQLAlchemyError as exc:
                        db.session.rollback()
                        error = f"No se pudo cerrar el lote. {exc}"

            try:
                completed_rows = (
                    AvesLoteActividad.query.filter_by(lote_id=lote_id)
                    .order_by(AvesLoteActividad.fecha_realizacion.desc(), AvesLoteActividad.id.desc())
                    .all()
                )
                custom_plan_rows = (
                    AvesLotePlanPersonalizado.query.filter_by(lote_id=lote_id, activo=True)
                    .order_by(
                        AvesLotePlanPersonalizado.edad_dias.asc(),
                        AvesLotePlanPersonalizado.tipo.asc(),
                        AvesLotePlanPersonalizado.id.asc(),
                    )
                    .all()
                )
                custom_by_id = {row.id: row for row in custom_plan_rows}
                closure_row = AvesLoteCierre.query.filter_by(lote_id=lote_id).first()
            except SQLAlchemyError:
                db.session.rollback()

        completed_lookup = build_aves_lote_activity_lookup(completed_rows)
        selected_plan_rows, plan_source = build_aves_lote_plan_rows(
            lote,
            plans_by_name.get((lote.plan_nombre or "").strip().lower(), []),
            custom_plan_rows,
        )
        schedule = build_aves_lote_schedule(
            lote,
            selected_plan_rows,
            activity_lookup=completed_lookup,
        )
        pending_activities = [activity for activity in schedule if not activity["is_completed"]]
        completed_activities = sorted(
            [activity for activity in schedule if activity["is_completed"]],
            key=lambda item: (item["fecha_realizacion"], item["fecha_programada"]),
            reverse=True,
        )
        next_activity = pending_activities[0] if pending_activities else None
        has_plan = bool((lote.plan_nombre or "").strip()) or plan_source == "personalizado"

        lote_view = {
            "id": lote.id,
            "nombre": lote.nombre,
            "cliente_nombre": lote.encargado or "Sin cliente asignado",
            "telefono": lote.telefono or "-",
            "plan_nombre": (
                "Plan personalizado"
                if plan_source == "personalizado"
                else ((lote.plan_nombre or "").strip() or "Sin programa asignado")
            ),
            "plan_source": plan_source,
            "cantidad_aves": lote.cantidad_aves or 0,
            "fecha_nacimiento_value": lote.fecha_nacimiento.strftime("%Y-%m-%d"),
            "fecha_nacimiento_label": lote.fecha_nacimiento.strftime("%d/%m/%Y"),
            "observaciones": lote.observaciones or "",
            "next_activity_label": (
                next_activity["actividad_nombre"]
                if next_activity
                else ("Sin actividades pendientes" if has_plan else "Sin programa asignado")
            ),
            "next_activity_date": (
                next_activity["fecha_programada_label"]
                if next_activity
                else ("-" if has_plan else "Pendiente")
            ),
            "next_activity_status": (
                next_activity["status_label"]
                if next_activity
                else (
                    "Todo el plan esta al dia"
                    if has_plan
                    else "Asigna un programa para generar actividades"
                )
            ),
            "is_closed": bool(closure_row),
            "closed_label": closure_row.fecha_cierre.strftime("%d/%m/%Y") if closure_row else None,
            "closed_reason": closure_row.motivo if closure_row else None,
            "closed_comments": (closure_row.comentarios or "") if closure_row else "",
        }

        custom_plan_activities = [
            {
                "id": row.id,
                "nombre": row.nombre,
                "tipo": row.tipo,
                "tipo_label": aves_plan_type_label(row.tipo),
                "tipo_class": f"aves-type-{row.tipo or 'actividad'}",
                "edad_dias": row.edad_dias,
                "descripcion": (row.descripcion or "").strip() or "Sin descripcion adicional.",
            }
            for row in custom_plan_rows
        ]

        return render_template(
            "aves_lote_detalle.html",
            user=session["user"],
            error=error,
            lote=lote_view,
            clientes=clientes_options,
            planes_nombres=plan_names,
            pending_activities=pending_activities,
            completed_activities=completed_activities,
            custom_plan_activities=custom_plan_activities,
            today_value=datetime.utcnow().strftime("%Y-%m-%d"),
        )

    @app.route("/aves/programacion", methods=["GET"])
    def aves_programacion():
        return redirect(url_for("aves_lotes"))

    @app.route("/aves/planes", methods=["GET"])
    def aves_planes():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        error = None
        try:
            planes_raw = (
                AvesPlan.query.filter_by(activo=True)
                .order_by(
                    AvesPlan.plan_nombre.asc(),
                    AvesPlan.edad_dias.asc(),
                    AvesPlan.tipo.asc(),
                    AvesPlan.id.desc(),
                )
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            planes_raw = []
            if not error:
                error = "No se pudieron cargar los planes."

        plan_groups = build_aves_plan_groups(planes_raw)
        search_query = (request.args.get("q") or "").strip()
        if search_query:
            search_key = search_query.lower()
            plan_groups = [
                group for group in plan_groups if search_key in group["name"].lower()
            ]

        return render_template(
            "aves_planes.html",
            user=session["user"],
            error=error,
            plan_groups=plan_groups,
            search_query=search_query,
        )

    @app.route("/aves/planes/nuevo", methods=["GET", "POST"])
    def aves_plan_nuevo():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        error = None
        form_values = {
            "plan_nombre": "",
            "nombre": "",
            "tipo": "",
            "edad_dias": "",
            "descripcion": "",
        }

        if request.method == "POST":
            plan_nombre = (request.form.get("plan_nombre") or "").strip()
            nombre = (request.form.get("nombre") or "").strip()
            tipo = normalize_aves_plan_type(request.form.get("tipo"))
            edad_dias_raw = (request.form.get("edad_dias") or "").strip()
            descripcion = (request.form.get("descripcion") or "").strip() or None

            form_values = {
                "plan_nombre": plan_nombre,
                "nombre": nombre,
                "tipo": (request.form.get("tipo") or "").strip().lower(),
                "edad_dias": edad_dias_raw,
                "descripcion": request.form.get("descripcion") or "",
            }

            if not plan_nombre or not nombre or not tipo or not edad_dias_raw:
                error = "Plan, actividad, tipo y dia son obligatorios."
            else:
                try:
                    edad_dias = int(edad_dias_raw)
                    if edad_dias < 0:
                        raise ValueError
                except ValueError:
                    error = "El dia de actividad debe ser un numero positivo."

            if not error:
                try:
                    db.session.add(
                        AvesPlan(
                            plan_nombre=plan_nombre,
                            nombre=nombre,
                            tipo=tipo,
                            edad_dias=edad_dias,
                            descripcion=descripcion,
                            activo=True,
                            fecha_creacion=datetime.utcnow(),
                        )
                    )
                    db.session.commit()
                    return redirect(url_for("aves_plan_editar", plan=plan_nombre))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar el plan."

        return render_template(
            "aves_plan_nuevo.html",
            user=session["user"],
            error=error,
            form_values=form_values,
        )

    @app.route("/aves/planes/editar", methods=["GET", "POST"])
    def aves_plan_editar():
        if not session.get("user"):
            return redirect(url_for("login", portal="aves"))

        plan_nombre_original = (
            request.args.get("plan")
            or request.form.get("plan_original")
            or ""
        ).strip()
        if not plan_nombre_original:
            return redirect(url_for("aves_planes"))

        error = None
        open_add_activity_modal = False
        add_activity_form = {
            "nombre": "",
            "tipo": "",
            "edad_dias": "",
            "descripcion": "",
        }

        if request.method == "POST":
            action = (request.form.get("action") or "").strip()

            if action == "rename_plan":
                nuevo_nombre = (request.form.get("plan_nombre_nuevo") or "").strip()
                if not nuevo_nombre:
                    error = "El nombre del plan no puede estar vacio."
                elif nuevo_nombre != plan_nombre_original:
                    try:
                        name_taken = (
                            AvesPlan.query.filter(
                                AvesPlan.activo.is_(True),
                                AvesPlan.plan_nombre == nuevo_nombre,
                            ).first()
                        )
                        if name_taken:
                            error = "Ya existe un plan con ese nombre."
                        else:
                            AvesPlan.query.filter(
                                AvesPlan.activo.is_(True),
                                AvesPlan.plan_nombre == plan_nombre_original,
                            ).update({"plan_nombre": nuevo_nombre})
                            db.session.commit()
                            return redirect(url_for("aves_plan_editar", plan=nuevo_nombre))
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo actualizar el nombre del plan."

            elif action == "add_activity":
                nombre = (request.form.get("nombre") or "").strip()
                tipo = normalize_aves_plan_type(request.form.get("tipo"))
                edad_dias_raw = (request.form.get("edad_dias") or "").strip()
                descripcion = (request.form.get("descripcion") or "").strip() or None
                open_add_activity_modal = True
                add_activity_form = {
                    "nombre": nombre,
                    "tipo": (request.form.get("tipo") or "").strip().lower(),
                    "edad_dias": edad_dias_raw,
                    "descripcion": request.form.get("descripcion") or "",
                }

                if not nombre or not tipo or not edad_dias_raw:
                    error = "Actividad, tipo y dia son obligatorios."
                else:
                    try:
                        edad_dias = int(edad_dias_raw)
                        if edad_dias < 0:
                            raise ValueError
                    except ValueError:
                        error = "El dia debe ser un numero positivo."

                if not error:
                    try:
                        db.session.add(
                            AvesPlan(
                                plan_nombre=plan_nombre_original,
                                nombre=nombre,
                                tipo=tipo,
                                edad_dias=edad_dias,
                                descripcion=descripcion,
                                activo=True,
                                fecha_creacion=datetime.utcnow(),
                            )
                        )
                        db.session.commit()
                        return redirect(
                            url_for("aves_plan_editar", plan=plan_nombre_original)
                        )
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo agregar la actividad."

            elif action == "update_activity":
                activity_id_raw = (request.form.get("activity_id") or "").strip()
                nombre = (request.form.get("nombre") or "").strip()
                tipo = normalize_aves_plan_type(request.form.get("tipo"))
                edad_dias_raw = (request.form.get("edad_dias") or "").strip()
                descripcion = (request.form.get("descripcion") or "").strip() or None

                try:
                    activity_id = int(activity_id_raw)
                except ValueError:
                    activity_id = 0

                if activity_id <= 0 or not nombre or not tipo or not edad_dias_raw:
                    error = "Completa correctamente los datos de la actividad."
                else:
                    try:
                        edad_dias = int(edad_dias_raw)
                        if edad_dias < 0:
                            raise ValueError
                    except ValueError:
                        error = "El dia debe ser un numero positivo."

                if not error:
                    try:
                        activity_row = (
                            AvesPlan.query.filter(
                                AvesPlan.id == activity_id,
                                AvesPlan.activo.is_(True),
                                AvesPlan.plan_nombre == plan_nombre_original,
                            ).first()
                        )
                        if not activity_row:
                            error = "Actividad no encontrada."
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo cargar la actividad."

                if not error:
                    try:
                        activity_row.nombre = nombre
                        activity_row.tipo = tipo
                        activity_row.edad_dias = edad_dias
                        activity_row.descripcion = descripcion
                        db.session.commit()
                        return redirect(
                            url_for("aves_plan_editar", plan=plan_nombre_original)
                        )
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo actualizar la actividad."

            elif action == "delete_activity":
                activity_id_raw = (request.form.get("activity_id") or "").strip()
                try:
                    activity_id = int(activity_id_raw)
                except ValueError:
                    activity_id = 0

                if activity_id > 0:
                    try:
                        activity_row = (
                            AvesPlan.query.filter(
                                AvesPlan.id == activity_id,
                                AvesPlan.activo.is_(True),
                                AvesPlan.plan_nombre == plan_nombre_original,
                            ).first()
                        )
                        if activity_row:
                            activity_row.activo = False
                            db.session.commit()
                    except SQLAlchemyError:
                        db.session.rollback()
                        error = "No se pudo eliminar la actividad."

                return redirect(url_for("aves_plan_editar", plan=plan_nombre_original))

        try:
            plan_rows = (
                AvesPlan.query.filter(
                    AvesPlan.activo.is_(True),
                    AvesPlan.plan_nombre == plan_nombre_original,
                )
                .order_by(AvesPlan.edad_dias.asc(), AvesPlan.id.asc())
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            plan_rows = []
            if not error:
                error = "No se pudo cargar el plan solicitado."

        if not plan_rows:
            return redirect(url_for("aves_planes"))

        plan_status = build_aves_plan_groups(plan_rows)[0]
        type_counts = {
            "vacunacion": 0,
            "despique": 0,
            "desparasitacion": 0,
        }
        grouped_by_day = {}
        for row in plan_rows:
            dia = int(row.edad_dias)
            if row.tipo in type_counts:
                type_counts[row.tipo] += 1
            day_group = grouped_by_day.setdefault(
                dia,
                {
                    "dia": dia,
                    "items": [],
                },
            )
            day_group["items"].append(
                {
                    "id": row.id,
                    "tipo": row.tipo,
                    "tipo_label": aves_plan_type_label(row.tipo),
                    "nombre": row.nombre,
                    "descripcion": row.descripcion or "",
                }
            )

        activity_day_groups = [grouped_by_day[dia] for dia in sorted(grouped_by_day)]
        plan_summary = {
            "days_count": len(activity_day_groups),
            "first_day": activity_day_groups[0]["dia"] if activity_day_groups else None,
            "last_day": activity_day_groups[-1]["dia"] if activity_day_groups else None,
            "vacunacion_count": type_counts["vacunacion"],
            "despique_count": type_counts["despique"],
            "desparasitacion_count": type_counts["desparasitacion"],
        }

        return render_template(
            "aves_plan_editar.html",
            user=session["user"],
            error=error,
            plan_nombre=plan_nombre_original,
            plan_status=plan_status,
            activity_day_groups=activity_day_groups,
            plan_summary=plan_summary,
            open_add_activity_modal=open_add_activity_modal,
            add_activity_form=add_activity_form,
        )

    @app.get("/logout")
    def logout():
        portal_target = normalize_portal_target(session.get("portal_target"))
        session.clear()
        if portal_target in {"aves", "ganaderia"}:
            return redirect(url_for("personal_portal"))
        return redirect(url_for("login"))

    @app.route("/clientes", methods=["GET", "POST"])
    def clientes():
        if not session.get("user"):
            return redirect(url_for("login"))

        error = None
        if request.method == "POST":
            nombre = request.form.get("nombre", "").strip()
            ruc_dni = request.form.get("ruc_dni", "").strip() or None
            direccion = request.form.get("direccion", "").strip() or None
            telefono = request.form.get("telefono", "").strip() or None
            email = request.form.get("email", "").strip() or None

            if not nombre:
                error = "El nombre del cliente es obligatorio."
            else:
                try:
                    cliente = Cliente(
                        nombre=nombre,
                        ruc_dni=ruc_dni,
                        direccion=direccion,
                        telefono=telefono,
                        email=email,
                    )
                    db.session.add(cliente)
                    db.session.commit()
                    return redirect(url_for("clientes"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar el cliente."

        clientes_list = Cliente.query.order_by(Cliente.id.desc()).all()
        clientes_ids = [cliente.id for cliente in clientes_list]
        invoice_stats = {}
        credit_stats = {}
        personal_stats = {}
        if clientes_ids:
            invoice_rows = (
                db.session.query(
                    FacturaContado.cliente_id,
                    func.count(FacturaContado.id),
                    func.coalesce(func.sum(FacturaContado.total), 0),
                    func.max(FacturaContado.fecha),
                )
                .filter(FacturaContado.cliente_id.in_(clientes_ids))
                .filter(FacturaContado.estado != "anulada")
                .group_by(FacturaContado.cliente_id)
                .all()
            )
            invoice_stats = {
                cliente_id: {
                    "facturas": int(cantidad or 0),
                    "total": total or Decimal("0"),
                    "ultima": ultima,
                }
                for cliente_id, cantidad, total, ultima in invoice_rows
            }
            credit_rows = (
                db.session.query(
                    FacturaContado.cliente_id,
                    func.count(FacturaContado.id),
                    func.coalesce(func.sum(FacturaContado.total), 0),
                    func.coalesce(func.sum(FacturaContado.pago), 0),
                )
                .filter(FacturaContado.cliente_id.in_(clientes_ids))
                .filter(FacturaContado.estado == "credito")
                .group_by(FacturaContado.cliente_id)
                .all()
            )
            credit_stats = {
                cliente_id: {
                    "facturas": int(cantidad or 0),
                    "saldo": max(
                        (total or Decimal("0")) - (pagado or Decimal("0")),
                        Decimal("0"),
                    ),
                }
                for cliente_id, cantidad, total, pagado in credit_rows
            }
            personal_rows = (
                db.session.query(
                    CobroPersonal.cliente_id,
                    func.count(CobroPersonal.id),
                    func.coalesce(func.sum(CobroPersonal.saldo), 0),
                    func.max(CobroPersonal.fecha),
                )
                .filter(CobroPersonal.cliente_id.in_(clientes_ids))
                .filter(CobroPersonal.estado == "pendiente")
                .group_by(CobroPersonal.cliente_id)
                .all()
            )
            personal_stats = {
                cliente_id: {
                    "cuentas": int(cantidad or 0),
                    "saldo": saldo or Decimal("0"),
                    "ultima": ultima,
                }
                for cliente_id, cantidad, saldo, ultima in personal_rows
            }

        clientes_cards = []
        for cliente in clientes_list:
            invoice = invoice_stats.get(cliente.id, {})
            credit = credit_stats.get(cliente.id, {})
            personal = personal_stats.get(cliente.id, {})
            ultima_actividad = max(
                [fecha for fecha in [invoice.get("ultima"), personal.get("ultima")] if fecha],
                default=None,
            )
            clientes_cards.append(
                {
                    "id": cliente.id,
                    "nombre": cliente.nombre,
                    "ruc_dni": cliente.ruc_dni,
                    "telefono": cliente.telefono,
                    "email": cliente.email,
                    "direccion": cliente.direccion,
                    "facturas": invoice.get("facturas", 0),
                    "total_facturado": invoice.get("total", Decimal("0")),
                    "facturas_credito": credit.get("facturas", 0),
                    "saldo_credito": credit.get("saldo", Decimal("0")),
                    "cobros_personales": personal.get("cuentas", 0),
                    "saldo_cobros_personales": personal.get("saldo", Decimal("0")),
                    "ultima_actividad": (
                        ultima_actividad.strftime("%d/%m/%Y")
                        if ultima_actividad
                        else "-"
                    ),
                }
            )
        return render_template(
            "clientes.html",
            user=session["user"],
            clientes=clientes_cards,
            error=error,
        )

    @app.get("/facturacion")
    @login_required
    def facturacion():
        # Vendedor accede para CAPTURAR pedidos; los botones de facturar
        # se ocultan en el template mediante role-vendedor CSS.
        clientes_list = Cliente.query.order_by(Cliente.nombre.asc()).all()
        clientes_map = {cliente.id: cliente.nombre for cliente in clientes_list}
        categorias_list = Categoria.query.filter_by(activo=True).order_by(
            Categoria.nombre.asc()
        ).all()
        productos_list = Producto.query.filter_by(activo=True).order_by(Producto.nombre.asc()).all()
        pedidos_query = Pedido.query.filter(Pedido.estado.in_(("pendiente", "listo")))
        if current_user_is_vendedor():
            pedidos_query = pedidos_query.filter(Pedido.usuario_id == current_user_id())
        pedidos_listos = pedidos_query.order_by(Pedido.fecha.desc()).all()
        return render_template(
            "facturacion.html",
            user=session["user"],
            clientes=clientes_list,
            clientes_map=clientes_map,
            categorias=categorias_list,
            productos=productos_list,
            pedidos_listos=pedidos_listos,
        )

    @app.get("/facturacion/ultimo-precio")
    @login_required
    def facturacion_ultimo_precio():
        try:
            cliente_id = int(request.args.get("cliente_id", ""))
            producto_id = int(request.args.get("producto_id", ""))
        except (TypeError, ValueError):
            return jsonify({"found": False, "error": "Cliente o producto invalido."}), 400

        cliente = Cliente.query.get(cliente_id)
        producto = Producto.query.get(producto_id)
        if not cliente or not producto:
            return jsonify({"found": False, "error": "Cliente o producto no encontrado."}), 404

        contado = (
            db.session.query(FacturaContado, DetalleFacturaContado)
            .join(
                DetalleFacturaContado,
                DetalleFacturaContado.factura_id == FacturaContado.id,
            )
            .filter(
                FacturaContado.cliente_id == cliente_id,
                DetalleFacturaContado.producto_id == producto_id,
                FacturaContado.estado != "anulada",
            )
            .order_by(FacturaContado.fecha.desc())
            .first()
        )
        credito = (
            db.session.query(FacturaCredito, DetalleFacturaCredito)
            .join(
                DetalleFacturaCredito,
                DetalleFacturaCredito.factura_id == FacturaCredito.id,
            )
            .filter(
                FacturaCredito.cliente_id == cliente_id,
                DetalleFacturaCredito.producto_id == producto_id,
                FacturaCredito.estado != "anulada",
            )
            .order_by(FacturaCredito.fecha.desc())
            .first()
        )

        candidates = []
        if contado:
            candidates.append(("contado", contado[0], contado[1]))
        if credito:
            candidates.append(("credito", credito[0], credito[1]))

        if not candidates:
            return jsonify({"found": False})

        tipo, factura, detalle = max(
            candidates,
            key=lambda item: item[1].fecha or datetime.min,
        )
        precio = Decimal(str(detalle.precio_unitario or 0)).quantize(Decimal("0.01"))
        descuento = Decimal(str(detalle.descuento or 0)).quantize(Decimal("0.01"))
        precio_neto = max(Decimal("0.00"), precio - descuento).quantize(Decimal("0.01"))
        fecha = factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-"

        return jsonify(
            {
                "found": True,
                "tipo": tipo,
                "numero_factura": factura.numero_factura,
                "fecha": fecha,
                "precio_unitario": float(precio),
                "descuento": float(descuento),
                "precio_neto": float(precio_neto),
            }
        )

    def resolve_facturacion_cliente(cliente_id, cliente_nombre, rtn):
        if cliente_id:
            try:
                cliente_id = int(cliente_id)
            except (TypeError, ValueError):
                raise ValueError("Cliente invalido.")
            cliente = Cliente.query.get(cliente_id)
            if not cliente:
                raise ValueError("Cliente no encontrado.")
            return cliente

        cliente_nombre = (cliente_nombre or "").strip()
        rtn = (rtn or "").strip() or None
        if not cliente_nombre:
            return None

        if rtn:
            cliente = Cliente.query.filter_by(ruc_dni=rtn).first()
            if cliente:
                return cliente

        cliente = Cliente(
            nombre=cliente_nombre[:100],
            ruc_dni=rtn,
            fecha_registro=datetime.utcnow(),
        )
        db.session.add(cliente)
        db.session.flush()
        return cliente

    @app.get("/pedidos")
    @login_required
    def pedidos():
        clientes_list = Cliente.query.order_by(Cliente.nombre.asc()).all()
        clientes_map = {cliente.id: cliente.nombre for cliente in clientes_list}

        # Vendedor solo ve SUS pedidos; admin/contador ven todos
        base_query = Pedido.query.filter(
            or_(Pedido.estado.is_(None), Pedido.estado != "facturado")
        )
        if current_user_is_vendedor():
            base_query = base_query.filter(Pedido.usuario_id == current_user_id())

        pedidos_list = base_query.order_by(Pedido.fecha.desc()).all()
        pedidos_view = []
        vendedores_map = build_user_name_map(
            [pedido.usuario_id for pedido in pedidos_list if pedido.usuario_id]
        )
        for pedido in pedidos_list:
            fecha_label = pedido.fecha.strftime("%d/%m/%Y") if pedido.fecha else "-"
            estado_label = (pedido.estado or "-").replace("_", " ").upper()
            pedidos_view.append(
                {
                    "id": pedido.id,
                    "numero_pedido": pedido.numero_pedido,
                    "cliente_id": pedido.cliente_id,
                    "fecha_label": fecha_label,
                    "total": pedido.total or Decimal("0"),
                    "estado": pedido.estado or "-",
                    "estado_label": estado_label,
                    "vendedor": vendedores_map.get(pedido.usuario_id, "General"),
                }
            )
        return render_template(
            "pedidos.html",
            user=session["user"],
            pedidos=pedidos_view,
            clientes_map=clientes_map,
        )

    @app.post("/pedidos")
    def crear_pedido():
        if not session.get("user"):
            return jsonify({"error": "No autorizado."}), 401

        data = request.get_json(silent=True) or {}
        cliente_id = data.get("cliente_id") or None
        cliente_nombre = (data.get("cliente_nombre") or "").strip()
        rtn = (data.get("rtn") or "").strip() or None
        fecha_raw = (data.get("fecha") or "").strip()
        items = data.get("items") or []
        pedido_id = data.get("pedido_id")

        if not items:
            return jsonify({"error": "No hay productos en el pedido."}), 400

        if fecha_raw:
            try:
                fecha_pedido = datetime.strptime(fecha_raw, "%Y-%m-%d")
            except ValueError:
                return jsonify({"error": "Fecha invalida."}), 400
        else:
            fecha_pedido = datetime.utcnow()

        producto_ids = []
        parsed_items = []
        for item in items:
            try:
                producto_id = int(item.get("producto_id"))
                cantidad = int(item.get("cantidad"))
                descuento = Decimal(str(item.get("descuento", 0) or 0))
            except (TypeError, ValueError):
                return jsonify({"error": "Producto o cantidad invalida."}), 400
            if cantidad <= 0:
                return jsonify({"error": "Cantidad invalida."}), 400
            if descuento < 0:
                return jsonify({"error": "Descuento invalido."}), 400
            producto_ids.append(producto_id)
            parsed_items.append((producto_id, cantidad, descuento))

        productos = Producto.query.filter(Producto.id.in_(producto_ids)).all()
        productos_map = {producto.id: producto for producto in productos}
        if len(productos_map) != len(set(producto_ids)):
            return jsonify({"error": "Producto no encontrado."}), 400

        subtotal = Decimal("0")
        isv = Decimal("0")
        descuento_total = Decimal("0")
        detalles = []
        for producto_id, cantidad, descuento in parsed_items:
            producto = productos_map[producto_id]
            precio = Decimal(str(producto.precio))
            linea_bruta = precio * Decimal(cantidad)
            descuento_unit = min(descuento, precio)
            descuento_aplicado = descuento_unit * Decimal(cantidad)
            linea_neta = max(Decimal("0"), (precio - descuento_unit) * Decimal(cantidad))
            subtotal += linea_bruta
            descuento_total += descuento_aplicado
            if producto.isv_aplica:
                isv += linea_neta * Decimal("0.15")
            detalles.append((producto, cantidad, precio, linea_neta, descuento_unit))

        total = max(Decimal("0"), subtotal - descuento_total) + isv

        usuario = User.query.filter_by(username=session["user"]).first()
        usuario_id = usuario.id if usuario else None
        numero_pedido = generate_order_number()

        try:
            cliente = resolve_facturacion_cliente(cliente_id, cliente_nombre, rtn)
            cliente_id = cliente.id if cliente else None
            pedido = Pedido(
                numero_pedido=numero_pedido,
                cliente_id=cliente_id,
                usuario_id=usuario_id,
                rtn=rtn,
                fecha=fecha_pedido,
                subtotal=subtotal,
                isv=isv,
                descuento=descuento_total,
                total=total,
                estado="pendiente",
            )
            db.session.add(pedido)
            db.session.flush()
            for producto, cantidad, precio, linea, descuento_unit in detalles:
                db.session.add(
                    DetallePedido(
                        pedido_id=pedido.id,
                        producto_id=producto.id,
                        cantidad=cantidad,
                        precio_unitario=precio,
                        subtotal=linea,
                        descuento=descuento_unit,
                        isv_aplica=producto.isv_aplica,
                    )
                )
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"error": str(exc)}), 400
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "No se pudo guardar el pedido."}), 500

        return jsonify({"pedido_id": pedido.id, "numero_pedido": numero_pedido})

    @app.post("/cobros-personales/desde-facturacion")
    def crear_cobro_personal_desde_facturacion():
        if not session.get("user"):
            return jsonify({"error": "No autorizado."}), 401

        data = request.get_json(silent=True) or {}
        cliente_id = data.get("cliente_id") or None
        cliente_nombre = (data.get("cliente_nombre") or "").strip()
        rtn = (data.get("rtn") or "").strip() or None
        items = data.get("items") or []
        observaciones = (data.get("observaciones") or "").strip()[:500]
        fecha_vencimiento = None
        fecha_vencimiento_raw = (data.get("fecha_vencimiento") or "").strip()
        if fecha_vencimiento_raw:
            try:
                fecha_vencimiento = datetime.strptime(fecha_vencimiento_raw, "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"error": "La fecha de vencimiento no es valida."}), 400

        if not cliente_id and not cliente_nombre:
            return jsonify({"error": "Selecciona o escribe un cliente para crear el cobro personal."}), 400
        if not items:
            return jsonify({"error": "Agrega un producto o escribe lo que vendiste."}), 400

        producto_ids = []
        parsed_items = []
        for item in items:
            descripcion = " ".join(str(item.get("descripcion") or "").split())[:255]
            if not item.get("producto_id"):
                # Linea libre: algo que no esta en el catalogo de productos
                if not descripcion:
                    return jsonify({"error": "Escribe la descripcion de lo que vendiste."}), 400
                try:
                    cantidad = Decimal(str(item.get("cantidad"))).quantize(Decimal("0.01"))
                    precio = Decimal(str(item.get("precio_unitario"))).quantize(Decimal("0.01"))
                    linea_valida = cantidad > 0 and precio > 0
                except ArithmeticError:
                    linea_valida = False
                if not linea_valida or cantidad * precio >= Decimal("100000000"):
                    return jsonify({"error": f"Revisa la cantidad y el precio de: {descripcion}"}), 400
                parsed_items.append((None, cantidad, precio, descripcion))
                continue
            try:
                producto_id = int(item.get("producto_id"))
                cantidad = Decimal(str(item.get("cantidad")))
                descuento = Decimal(str(item.get("descuento", 0) or 0))
            except (TypeError, ValueError):
                return jsonify({"error": "Producto o cantidad invalida."}), 400
            if cantidad <= 0:
                return jsonify({"error": "Cantidad invalida."}), 400
            if descuento < 0:
                return jsonify({"error": "Descuento invalido."}), 400
            producto_ids.append(producto_id)
            parsed_items.append((producto_id, cantidad, descuento, descripcion))

        productos = Producto.query.filter(Producto.id.in_(producto_ids)).all()
        productos_map = {producto.id: producto for producto in productos}
        if len(productos_map) != len(set(producto_ids)):
            return jsonify({"error": "Producto no encontrado."}), 400

        subtotal = Decimal("0")
        isv = Decimal("0")
        detalle_items = []
        for producto_id, cantidad, valor, descripcion in parsed_items:
            if producto_id is None:
                linea_libre = (cantidad * valor).quantize(Decimal("0.01"))
                subtotal += linea_libre
                detalle_items.append(
                    {
                        "descripcion": descripcion,
                        "cantidad": cantidad,
                        "precio_unitario": valor,
                        "subtotal": linea_libre,
                    }
                )
                continue
            producto = productos_map[producto_id]
            precio = Decimal(str(producto.precio))
            descuento_unit = min(valor, precio)
            precio_neto = max(Decimal("0"), precio - descuento_unit)
            linea_neta = precio_neto * cantidad
            subtotal += linea_neta
            if producto.isv_aplica:
                isv += linea_neta * Decimal("0.15")
            detalle_items.append(
                {
                    "descripcion": descripcion or producto.nombre,
                    "cantidad": cantidad,
                    "precio_unitario": precio_neto,
                    "subtotal": linea_neta,
                }
            )

        if isv > 0:
            detalle_items.append(
                {
                    "descripcion": "ISV 15%",
                    "cantidad": Decimal("1"),
                    "precio_unitario": isv,
                    "subtotal": isv,
                }
            )

        total = (subtotal + isv).quantize(Decimal("0.01"))
        if total <= 0:
            return jsonify({"error": "El total del cobro debe ser mayor a cero."}), 400

        usuario = User.query.filter_by(username=session["user"]).first()
        concepto = (
            f"Venta personal - {detalle_items[0]['descripcion']}"
            if len(detalle_items) == 1
            else f"Venta personal - {detalle_items[0]['descripcion']} y {len(detalle_items) - 1} lineas"
        )

        try:
            cliente = resolve_facturacion_cliente(cliente_id, cliente_nombre, rtn)
            if not cliente:
                return jsonify({"error": "Cliente invalido."}), 400
            cobro = CobroPersonal(
                numero_cobro=generate_personal_charge_number(),
                cliente_id=cliente.id,
                nombre=cliente.nombre,
                concepto=concepto[:160],
                telefono=cliente.telefono or None,
                fecha=datetime.utcnow(),
                fecha_vencimiento=fecha_vencimiento,
                total=total,
                saldo=total,
                observaciones=observaciones or None,
                usuario_id=usuario.id if usuario else None,
                estado="pendiente",
            )
            db.session.add(cobro)
            db.session.flush()
            for item in detalle_items:
                db.session.add(
                    CobroPersonalDetalle(
                        cobro_id=cobro.id,
                        descripcion=item["descripcion"],
                        cantidad=item["cantidad"],
                        precio_unitario=item["precio_unitario"],
                        subtotal=item["subtotal"],
                    )
                )
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"error": str(exc)}), 400
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "No se pudo guardar el cobro personal."}), 500

        return jsonify(
            {
                "cobro_id": cobro.id,
                "numero_cobro": cobro.numero_cobro,
                "nombre": cobro.nombre,
                "telefono": cobro.telefono or "",
                "total": float(total),
                "detalle_url": url_for("cobro_personal_detalle", cobro_id=cobro.id),
                "orden_url": url_for("imprimir_orden_cobro_personal", cobro_id=cobro.id),
            }
        )

    @app.get("/pedidos/<int:pedido_id>/data")
    def obtener_pedido(pedido_id):
        if not session.get("user"):
            return jsonify({"error": "No autorizado."}), 401

        pedido = Pedido.query.get_or_404(pedido_id)
        if not _pedido_pertenece_al_usuario(pedido):
            abort(403)
        detalles = (
            DetallePedido.query.filter_by(pedido_id=pedido.id)
            .order_by(DetallePedido.id.asc())
            .all()
        )
        items = [
            {
                "producto_id": detalle.producto_id,
                "cantidad": int(detalle.cantidad),
                "descuento": float(detalle.descuento or 0),
            }
            for detalle in detalles
        ]
        return jsonify(
            {
                "pedido_id": pedido.id,
                "numero_pedido": pedido.numero_pedido,
                "cliente_id": pedido.cliente_id,
                "rtn": pedido.rtn or "",
                "items": items,
            }
        )

    def _pedido_pertenece_al_usuario(pedido):
        """Vendedor solo puede actuar sobre SUS pedidos; admin/contador sobre todos."""
        if current_user_is_vendedor():
            return pedido.usuario_id == current_user_id()
        return True

    @app.post("/pedidos/<int:pedido_id>/listo")
    @login_required
    def marcar_pedido_listo(pedido_id):
        pedido = Pedido.query.get_or_404(pedido_id)
        if not _pedido_pertenece_al_usuario(pedido):
            abort(403)
        if pedido.estado not in {"facturado", "anulado"}:
            pedido.estado = "listo"
            try:
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
        return redirect(url_for("pedidos"))

    @app.post("/pedidos/<int:pedido_id>/anular")
    @login_required
    def anular_pedido(pedido_id):
        pedido = Pedido.query.get_or_404(pedido_id)
        if not _pedido_pertenece_al_usuario(pedido):
            abort(403)
        pedido.estado = "anulado"
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("pedidos"))

    @app.post("/pedidos/<int:pedido_id>/delete")
    @login_required
    def eliminar_pedido(pedido_id):
        pedido = Pedido.query.get_or_404(pedido_id)
        if not _pedido_pertenece_al_usuario(pedido):
            abort(403)
        if pedido.estado == "facturado":
            return redirect(url_for("pedidos"))
        try:
            db.session.delete(pedido)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("pedidos"))

    @app.route("/productos", methods=["GET", "POST"])
    @login_required
    def productos():
        # Vendedor solo puede VER el catálogo, no crear productos
        if request.method == "POST" and current_user_role() != "admin":
            abort(403)

        error = None
        if request.method == "POST":
            codigo = request.form.get("codigo", "").strip()
            nombre = request.form.get("nombre", "").strip()
            categoria = request.form.get("categoria", "").strip()
            precio = request.form.get("precio", "").strip()
            stock = request.form.get("stock", "").strip()
            descripcion = request.form.get("descripcion", "").strip() or None
            activo = request.form.get("activo") == "on"
            isv_aplica = request.form.get("isv_aplica") == "on"
            foto_file = request.files.get("foto")

            if not codigo or not nombre or not categoria or not precio:
                error = "Completa codigo, nombre, categoria y precio."
            else:
                try:
                    foto_filename = save_product_image(foto_file)
                    producto = Producto(
                        codigo=codigo,
                        nombre=nombre,
                        categoria=categoria,
                        precio=precio,
                        stock=stock or 0,
                        descripcion=descripcion,
                        activo=activo,
                        isv_aplica=isv_aplica,
                        foto=foto_filename,
                    )
                    db.session.add(producto)
                    db.session.commit()
                    return redirect(url_for("productos"))
                except ValueError as exc:
                    error = str(exc)
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo guardar el producto."

        productos_list = Producto.query.filter_by(activo=True).order_by(Producto.id.desc()).all()
        categorias_list = Categoria.query.filter_by(activo=True).order_by(
            Categoria.nombre.asc()
        ).all()
        return render_template(
            "productos.html",
            user=session["user"],
            productos=productos_list,
            categorias=categorias_list,
            error=error,
        )

    @app.get("/reportes")
    @admin_required
    def reportes():
        try:
            clientes_data = [
                {
                    "id": cliente.id,
                    "nombre": cliente.nombre,
                    "rtn": cliente.ruc_dni or "",
                    "telefono": cliente.telefono or "",
                }
                for cliente in Cliente.query.order_by(Cliente.nombre.asc()).all()
            ]
            facturas_raw = (
                FacturaContado.query.filter_by(estado="credito")
                .order_by(FacturaContado.fecha.desc())
                .all()
            )
            facturas_credito = []
            for factura in facturas_raw:
                total = Decimal(str(factura.total or 0))
                abonado = Decimal(str(factura.pago or 0))
                saldo = total - abonado
                if saldo <= 0:
                    continue
                facturas_credito.append(
                    {
                        "id": factura.id,
                        "numero_factura": factura.numero_factura,
                        "cliente_id": factura.cliente_id,
                        "fecha": factura.fecha.strftime("%d/%m/%Y")
                        if factura.fecha
                        else "-",
                        "total": float(total),
                        "abonado": float(abonado),
                        "saldo": float(saldo),
                    }
                )
        except SQLAlchemyError:
            db.session.rollback()
            clientes_data = []
            facturas_credito = []

        return render_template(
            "reportes.html",
            user=session["user"],
            clientes=clientes_data,
            facturas_credito=facturas_credito,
        )

    def parse_report_date_range(start_raw, end_raw):
        today = datetime.utcnow()
        if start_raw:
            start_date = datetime.strptime(start_raw, "%Y-%m-%d")
        else:
            start_date = datetime(today.year, today.month, 1)
        if end_raw:
            end_date = datetime.strptime(end_raw, "%Y-%m-%d")
        else:
            end_date = today
        if end_date < start_date:
            raise ValueError("Rango de fechas invalido.")
        end_exclusive = end_date + timedelta(days=1)
        return start_date, end_exclusive

    def parse_report_cliente_id(raw_value):
        if raw_value in (None, "", "todos"):
            return None
        try:
            return int(raw_value)
        except (TypeError, ValueError):
            raise ValueError("Cliente invalido.")

    def query_productos_por_cliente(cliente_id, start_date, end_exclusive):
        rows = (
            db.session.query(
                Producto.codigo,
                Producto.nombre,
                func.sum(DetalleFacturaContado.cantidad).label("cantidad"),
                func.sum(DetalleFacturaContado.subtotal).label("total"),
            )
            .join(
                DetalleFacturaContado,
                DetalleFacturaContado.producto_id == Producto.id,
            )
            .join(
                FacturaContado,
                FacturaContado.id == DetalleFacturaContado.factura_id,
            )
            .filter(FacturaContado.estado != "anulada")
            .filter(FacturaContado.cliente_id == cliente_id)
            .filter(FacturaContado.fecha >= start_date)
            .filter(FacturaContado.fecha < end_exclusive)
            .group_by(Producto.codigo, Producto.nombre)
            .order_by(func.sum(DetalleFacturaContado.cantidad).desc())
            .all()
        )
        return [
            {
                "codigo": row.codigo,
                "nombre": row.nombre,
                "cantidad": int(row.cantidad or 0),
                "total": float(row.total or 0),
            }
            for row in rows
        ]

    def query_ventas_periodo(start_date, end_exclusive, cliente_id=None):
        """Ventas de un periodo (opcionalmente de un cliente): facturas,
        productos vendidos agrupados y totales. Excluye facturas anuladas."""
        facturas_query = (
            db.session.query(FacturaContado, Cliente.nombre.label("cliente_nombre"))
            .outerjoin(Cliente, Cliente.id == FacturaContado.cliente_id)
            .filter(FacturaContado.estado != "anulada")
            .filter(FacturaContado.fecha >= start_date)
            .filter(FacturaContado.fecha < end_exclusive)
        )
        if cliente_id:
            facturas_query = facturas_query.filter(FacturaContado.cliente_id == cliente_id)
        rows = facturas_query.order_by(
            FacturaContado.fecha.desc(), FacturaContado.id.desc()
        ).all()

        facturas = []
        total_vendido = Decimal("0")
        total_abonado = Decimal("0")
        total_saldo = Decimal("0")
        total_isv = Decimal("0")
        total_descuento = Decimal("0")
        clientes_ids = set()
        for factura, cliente_nombre in rows:
            total = Decimal(str(factura.total or 0))
            abonado = min(Decimal(str(factura.pago or 0)), total)
            saldo = max(total - abonado, Decimal("0"))
            total_vendido += total
            total_abonado += abonado
            total_saldo += saldo
            total_isv += Decimal(str(factura.isv or 0))
            total_descuento += Decimal(str(factura.descuento or 0))
            if factura.cliente_id:
                clientes_ids.add(factura.cliente_id)
            facturas.append(
                {
                    "id": factura.id,
                    "numero_factura": factura.numero_factura,
                    "fecha": factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-",
                    "cliente": cliente_nombre or "Consumidor final",
                    "estado": factura.estado or "-",
                    "total": float(total),
                    "abonado": float(abonado),
                    "saldo": float(saldo),
                }
            )

        productos_query = (
            db.session.query(
                Producto.id,
                Producto.codigo,
                Producto.nombre,
                func.sum(DetalleFacturaContado.cantidad).label("cantidad"),
                func.sum(DetalleFacturaContado.subtotal).label("total"),
                func.count(func.distinct(FacturaContado.id)).label("facturas"),
            )
            .join(DetalleFacturaContado, DetalleFacturaContado.producto_id == Producto.id)
            .join(FacturaContado, FacturaContado.id == DetalleFacturaContado.factura_id)
            .filter(FacturaContado.estado != "anulada")
            .filter(FacturaContado.fecha >= start_date)
            .filter(FacturaContado.fecha < end_exclusive)
        )
        if cliente_id:
            productos_query = productos_query.filter(FacturaContado.cliente_id == cliente_id)
        productos_rows = (
            productos_query.group_by(Producto.id, Producto.codigo, Producto.nombre)
            .order_by(func.sum(DetalleFacturaContado.subtotal).desc())
            .all()
        )
        monto_productos = sum(
            (Decimal(str(row.total or 0)) for row in productos_rows), Decimal("0")
        )
        productos = []
        unidades = 0
        for row in productos_rows:
            cantidad = int(row.cantidad or 0)
            monto = Decimal(str(row.total or 0))
            unidades += cantidad
            productos.append(
                {
                    "codigo": row.codigo or "",
                    "nombre": row.nombre,
                    "cantidad": cantidad,
                    "total": float(monto),
                    "precio_promedio": float(monto / cantidad) if cantidad else 0.0,
                    "facturas": int(row.facturas or 0),
                    "porcentaje": float(monto * 100 / monto_productos)
                    if monto_productos
                    else 0.0,
                }
            )

        totales = {
            "total": float(total_vendido),
            "abonado": float(total_abonado),
            "saldo": float(total_saldo),
            "isv": float(total_isv),
            "descuento": float(total_descuento),
            "monto_productos": float(monto_productos),
            "facturas": len(facturas),
            "unidades": unidades,
            "productos": len(productos),
            "clientes": len(clientes_ids),
            "ticket_promedio": float(total_vendido / len(facturas)) if facturas else 0.0,
        }
        return facturas, productos, totales

    def read_ventas_periodo_request():
        data = request.get_json(silent=True) or {}
        start_raw = (data.get("start_date") or "").strip()
        end_raw = (data.get("end_date") or "").strip()
        start_date, end_exclusive = parse_report_date_range(start_raw, end_raw)
        cliente_id = parse_report_cliente_id(data.get("cliente_id"))
        cliente = None
        if cliente_id:
            cliente = Cliente.query.get(cliente_id)
            if not cliente:
                raise LookupError("Cliente no encontrado.")
        return start_date, end_exclusive, cliente

    @app.get("/reportes/ventas-periodo")
    @admin_required
    def reportes_ventas_periodo():
        hoy = (datetime.utcnow() - timedelta(hours=6)).date()
        inicio_mes = hoy.replace(day=1)
        fin_mes_pasado = inicio_mes - timedelta(days=1)
        presets = [
            ("Hoy", hoy, hoy),
            ("7 días", hoy - timedelta(days=6), hoy),
            ("Este mes", inicio_mes, hoy),
            ("Mes pasado", fin_mes_pasado.replace(day=1), fin_mes_pasado),
            ("Este año", hoy.replace(month=1, day=1), hoy),
        ]
        desde_raw = (request.args.get("desde") or "").strip() or inicio_mes.isoformat()
        hasta_raw = (request.args.get("hasta") or "").strip() or hoy.isoformat()
        error = None
        try:
            start_date, end_exclusive = parse_report_date_range(desde_raw, hasta_raw)
        except ValueError:
            error = "Rango de fechas inválido. Revisa que 'Desde' no sea mayor que 'Hasta'."
            desde_raw, hasta_raw = inicio_mes.isoformat(), hoy.isoformat()
            start_date, end_exclusive = parse_report_date_range(desde_raw, hasta_raw)
        try:
            cliente_id = parse_report_cliente_id(request.args.get("cliente"))
        except ValueError:
            cliente_id = None
        cliente = Cliente.query.get(cliente_id) if cliente_id else None

        try:
            facturas, productos, totales = query_ventas_periodo(
                start_date, end_exclusive, cliente.id if cliente else None
            )
            clientes_list = Cliente.query.order_by(Cliente.nombre.asc()).all()
        except SQLAlchemyError:
            db.session.rollback()
            facturas, productos, totales = [], [], None
            clientes_list = []
            error = "No se pudo cargar el reporte."

        return render_template(
            "reportes_ventas_periodo.html",
            user=session["user"],
            desde=desde_raw,
            hasta=hasta_raw,
            start_date=start_date,
            end_date=end_exclusive - timedelta(days=1),
            cliente=cliente,
            clientes=clientes_list,
            facturas=facturas,
            productos=productos,
            totales=totales,
            presets=[(n, d.isoformat(), h.isoformat()) for n, d, h in presets],
            error=error,
        )

    @app.post("/reportes/ventas-periodo/pdf")
    def reportes_ventas_periodo_pdf():
        if not session.get("user"):
            return jsonify({"error": "No autorizado"}), 401
        if not current_user_is_admin():
            return jsonify({"error": "Solo administradores pueden ver reportes"}), 403
        try:
            start_date, end_exclusive, cliente = read_ventas_periodo_request()
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404

        facturas, productos, totales = query_ventas_periodo(
            start_date, end_exclusive, cliente.id if cliente else None
        )
        settings = get_business_settings()
        safe_base = f"ventas-periodo-{datetime.utcnow():%Y%m%d%H%M%S}"
        filename = build_invoice_pdf_filename(safe_base, token=uuid4().hex[:16])
        file_path = os.path.join(app.config["INVOICE_PDF_FOLDER"], filename)
        cleanup_old_pdfs(app.config["INVOICE_PDF_FOLDER"], prefix="ventas-periodo-")
        create_sales_period_pdf(
            file_path, settings, cliente, facturas, productos, totales, start_date, end_exclusive
        )
        pdf_url = url_for("static", filename=f"invoices/{filename}", _external=True)
        return jsonify({"pdf_url": pdf_url})

    def create_sales_period_pdf(
        file_path, settings, cliente, facturas, productos, totales, start_date, end_exclusive
    ):
        styles = getSampleStyleSheet()
        small = ParagraphStyle("ventas_small", parent=styles["Normal"], fontSize=8, leading=10)
        section = ParagraphStyle(
            "ventas_section", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=10
        )
        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=22,
            rightMargin=22,
            topMargin=22,
            bottomMargin=22,
        )
        story = []
        logo_path = os.path.join(app.static_folder, "assets", "logo.jpg")
        logo_image = None
        if os.path.exists(logo_path):
            logo_image = Image(logo_path, width=60, height=60)

        header_center = (
            f"<b>{escape(settings.nombre or '')}</b><br/>"
            f"{escape(settings.direccion or '')}<br/>"
            f"RTN: {escape(settings.rtn or '-')} &nbsp;&nbsp; TEL: {escape(settings.telefono or '-')}<br/>"
            f"{escape(settings.email or '')}"
        )
        rango_texto = (
            f"{start_date:%d/%m/%Y} - {(end_exclusive - timedelta(days=1)):%d/%m/%Y}"
        )
        header_right = f"<b>VENTAS POR PERIODO</b><br/>RANGO: {rango_texto}"
        header_table = Table(
            [
                [
                    logo_image or "",
                    Paragraph(header_center, styles["Normal"]),
                    Paragraph(header_right, styles["Normal"]),
                ]
            ],
            colWidths=[80, 300, 188],
        )
        header_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
                ]
            )
        )
        story.append(header_table)
        story.append(Spacer(1, 8))

        if cliente:
            cliente_line = (
                f"<b>CLIENTE:</b> {escape(cliente.nombre or '-')} &nbsp;&nbsp; "
                f"<b>RTN:</b> {escape(cliente.ruc_dni or '-')} &nbsp;&nbsp; "
                f"<b>TEL:</b> {escape(cliente.telefono or '-')}"
            )
        else:
            cliente_line = "<b>CLIENTE:</b> Todos los clientes"
        story.append(Paragraph(cliente_line, styles["Normal"]))
        story.append(Spacer(1, 8))

        resumen = Table(
            [
                ["TOTAL VENDIDO", "FACTURAS", "UNIDADES", "COBRADO", "SALDO PENDIENTE"],
                [
                    f"L {totales['total']:,.2f}",
                    str(totales["facturas"]),
                    f"{totales['unidades']:,}",
                    f"L {totales['abonado']:,.2f}",
                    f"L {totales['saldo']:,.2f}",
                ],
            ],
            colWidths=[120, 100, 100, 120, 128],
        )
        resumen.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, 0), 8),
                    ("FONTSIZE", (0, 1), (-1, 1), 11),
                    ("TOPPADDING", (0, 1), (-1, 1), 6),
                    ("BOTTOMPADDING", (0, 1), (-1, 1), 6),
                ]
            )
        )
        story.append(resumen)
        story.append(Spacer(1, 12))

        story.append(Paragraph("PRODUCTOS VENDIDOS", section))
        story.append(Spacer(1, 4))
        prod_data = [["CODIGO", "PRODUCTO", "UNIDADES", "PRECIO PROM.", "MONTO", "%"]]
        for producto in productos:
            prod_data.append(
                [
                    Paragraph(escape(producto["codigo"] or "-"), small),
                    Paragraph(escape(producto["nombre"] or "-"), small),
                    f"{producto['cantidad']:,}",
                    f"L {producto['precio_promedio']:,.2f}",
                    f"L {producto['total']:,.2f}",
                    f"{producto['porcentaje']:.1f}%",
                ]
            )
        if not productos:
            prod_data.append(["", "Sin ventas en el periodo", "", "", "", ""])
        prod_data.append(
            [
                "",
                "TOTAL PRODUCTOS (sin ISV)",
                f"{totales['unidades']:,}",
                "",
                f"L {totales['monto_productos']:,.2f}",
                "",
            ]
        )
        prod_table = Table(prod_data, colWidths=[70, 236, 62, 76, 86, 38], repeatRows=1)
        prod_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
                    ("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(prod_table)
        story.append(Spacer(1, 12))

        story.append(Paragraph("FACTURAS DEL PERIODO", section))
        story.append(Spacer(1, 4))
        fact_data = [["FACTURA", "FECHA", "CLIENTE", "ESTADO", "TOTAL", "COBRADO", "SALDO"]]
        for factura in facturas:
            fact_data.append(
                [
                    factura["numero_factura"],
                    factura["fecha"],
                    Paragraph(escape(factura["cliente"]), small),
                    factura["estado"],
                    f"L {factura['total']:,.2f}",
                    f"L {factura['abonado']:,.2f}",
                    f"L {factura['saldo']:,.2f}",
                ]
            )
        if not facturas:
            fact_data.append(["", "", "Sin facturas en el periodo", "", "", "", ""])
        fact_data.append(
            [
                "TOTAL",
                "",
                "",
                "",
                f"L {totales['total']:,.2f}",
                f"L {totales['abonado']:,.2f}",
                f"L {totales['saldo']:,.2f}",
            ]
        )
        fact_table = Table(
            fact_data, colWidths=[92, 56, 150, 50, 74, 73, 73], repeatRows=1
        )
        fact_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
                    ("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("ALIGN", (4, 0), (-1, -1), "RIGHT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(fact_table)
        story.append(Spacer(1, 8))
        story.append(
            Paragraph(
                "Total vendido incluye ISV y descuentos de cada factura. "
                "El monto por producto es neto de descuento y sin ISV. "
                "No incluye facturas anuladas.",
                small,
            )
        )
        doc.build(story)

    def create_account_statement_pdf(file_path, settings, cliente, facturas, total_saldo):
        styles = getSampleStyleSheet()
        doc = SimpleDocTemplate(
            file_path,
            pagesize=letter,
            leftMargin=22,
            rightMargin=22,
            topMargin=22,
            bottomMargin=22,
        )
        story = []
        logo_path = os.path.join(app.static_folder, "assets", "logo.jpg")
        logo_image = None
        if os.path.exists(logo_path):
            logo_image = Image(logo_path, width=60, height=60)

        header_center = (
            f"<b>{settings.nombre}</b><br/>"
            f"{settings.direccion or ''}<br/>"
            f"RTN: {settings.rtn or '-'} &nbsp;&nbsp; TEL: {settings.telefono or '-'}<br/>"
            f"{settings.email or ''}"
        )
        header_right = f"<b>ESTADO DE CUENTA</b><br/>FECHA: {datetime.utcnow():%d/%m/%Y}"
        header_table = Table(
            [
                [
                    logo_image or "",
                    Paragraph(header_center, styles["Normal"]),
                    Paragraph(header_right, styles["Normal"]),
                ]
            ],
            colWidths=[90, 300, 130],
        )
        header_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
                ]
            )
        )
        story.append(header_table)
        story.append(Spacer(1, 10))

        cliente_line = (
            f"<b>CLIENTE:</b> {cliente.nombre} &nbsp;&nbsp; "
            f"<b>RTN:</b> {cliente.ruc_dni or '-'} &nbsp;&nbsp; "
            f"<b>TEL:</b> {cliente.telefono or '-'}"
        )
        story.append(Paragraph(cliente_line, styles["Normal"]))
        story.append(Spacer(1, 8))

        table_data = [["FACTURA", "FECHA", "TOTAL", "ABONADO", "SALDO"]]
        for factura in facturas:
            table_data.append(
                [
                    factura["numero_factura"],
                    factura["fecha"],
                    f"L {factura['total']:.2f}",
                    f"L {factura['abonado']:.2f}",
                    f"L {factura['saldo']:.2f}",
                ]
            )
        table = Table(table_data, colWidths=[120, 90, 90, 90, 90])
        table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, 0), 9),
                    ("FONTSIZE", (0, 1), (-1, -1), 9),
                ]
            )
        )
        story.append(table)
        story.append(Spacer(1, 10))

        total_table = Table(
            [["TOTAL PENDIENTE", f"L {total_saldo:.2f}"]],
            colWidths=[150, 120],
        )
        total_table.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 10),
                ]
            )
        )
        story.append(total_table)
        doc.build(story)

    @app.post("/reportes/estado-cuenta/pdf")
    def reportes_estado_cuenta_pdf():
        if not session.get("user"):
            return jsonify({"error": "No autorizado"}), 401
        if not current_user_is_admin():
            return jsonify({"error": "Solo administradores pueden ver reportes"}), 403

        data = request.get_json(silent=True) or {}
        cliente_id = data.get("cliente_id")
        if not cliente_id:
            return jsonify({"error": "Cliente requerido"}), 400
        try:
            cliente_id = int(cliente_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Cliente invalido"}), 400

        cliente = Cliente.query.get(cliente_id)
        if not cliente:
            return jsonify({"error": "Cliente no encontrado"}), 404

        facturas_raw = (
            FacturaContado.query.filter_by(estado="credito", cliente_id=cliente_id)
            .order_by(FacturaContado.fecha.asc())
            .all()
        )
        facturas_credito = []
        total_saldo = Decimal("0")
        for factura in facturas_raw:
            total = Decimal(str(factura.total or 0))
            abonado = Decimal(str(factura.pago or 0))
            saldo = total - abonado
            if saldo <= 0:
                continue
            total_saldo += saldo
            facturas_credito.append(
                {
                    "numero_factura": factura.numero_factura,
                    "fecha": factura.fecha.strftime("%d/%m/%Y")
                    if factura.fecha
                    else "-",
                    "total": float(total),
                    "abonado": float(abonado),
                    "saldo": float(saldo),
                }
            )
        settings = get_business_settings()
        safe_base = f"estado-cuenta-{cliente_id}-{datetime.utcnow():%Y%m%d%H%M%S}"
        filename = build_invoice_pdf_filename(safe_base, token=uuid4().hex[:16])
        file_path = os.path.join(app.config["INVOICE_PDF_FOLDER"], filename)
        cleanup_old_pdfs(app.config["INVOICE_PDF_FOLDER"], prefix="estado-cuenta-")
        create_account_statement_pdf(
            file_path, settings, cliente, facturas_credito, total_saldo
        )
        pdf_url = url_for("static", filename=f"invoices/{filename}", _external=True)
        return jsonify({"pdf_url": pdf_url})

    @app.route("/ajustes", methods=["GET", "POST"])
    @admin_required
    def ajustes():
        settings = AjustesNegocio.query.first()
        if not settings:
            settings = AjustesNegocio(nombre="Invagro")
            db.session.add(settings)
            db.session.commit()

        if request.method == "POST":
            settings.nombre = request.form.get("nombre", "").strip() or "Invagro"
            settings.rtn = request.form.get("rtn", "").strip()
            settings.telefono = request.form.get("telefono", "").strip()
            settings.email = request.form.get("email", "").strip()
            settings.direccion = request.form.get("direccion", "").strip()
            settings.cai = request.form.get("cai", "").strip()
            settings.rango_autorizado = request.form.get("rango_autorizado", "").strip()
            settings.rango_autorizado_inicio = request.form.get(
                "rango_autorizado_inicio", ""
            ).strip()
            settings.rango_autorizado_fin = request.form.get(
                "rango_autorizado_fin", ""
            ).strip()
            settings.fecha_limite_emision = request.form.get("fecha_limite_emision", "").strip()
            settings.mensaje = request.form.get("mensaje", "").strip()
            db.session.commit()
            return redirect(url_for("ajustes"))

        return render_template(
            "ajustes.html",
            user=session["user"],
            settings=settings,
            password_estado=(request.args.get("password") or "").strip(),
        )

    @app.post("/ajustes/password")
    @admin_required
    def cambiar_mi_password():
        usuario = current_user()
        actual = request.form.get("password_actual", "")
        nueva = request.form.get("password", "")
        nueva2 = request.form.get("password2", "")
        if not usuario or not check_password_hash(usuario.password, actual):
            return redirect(url_for("ajustes", password="actual"))
        if len(nueva) < 6 or nueva != nueva2:
            return redirect(url_for("ajustes", password="nueva"))
        try:
            usuario.password = generate_password_hash(nueva)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("ajustes", password="error"))
        return redirect(url_for("ajustes", password="ok"))

    @app.get("/facturas/credito")
    @admin_required
    def facturas_credito():
        try:
            facturas_raw = FacturaContado.query.filter_by(estado="credito").order_by(
                FacturaContado.fecha.desc()
            ).all()
        except SQLAlchemyError:
            db.session.rollback()
            facturas_raw = []
        detalles_por_factura = {}
        productos_detalle_map = {}
        if facturas_raw:
            try:
                factura_ids = [factura.id for factura in facturas_raw]
                detalles_raw = (
                    DetalleFacturaContado.query
                    .filter(DetalleFacturaContado.factura_id.in_(factura_ids))
                    .order_by(DetalleFacturaContado.id.asc())
                    .all()
                )
                producto_ids = list(
                    {detalle.producto_id for detalle in detalles_raw if detalle.producto_id}
                )
                if producto_ids:
                    productos_detalle_map = {
                        producto.id: producto
                        for producto in Producto.query.filter(Producto.id.in_(producto_ids)).all()
                    }
                for detalle in detalles_raw:
                    detalles_por_factura.setdefault(detalle.factura_id, []).append(detalle)
            except SQLAlchemyError:
                db.session.rollback()
                detalles_por_factura = {}
                productos_detalle_map = {}
        vendedores_map = build_user_name_map(
            [factura.usuario_id for factura in facturas_raw if factura.usuario_id]
        )
        facturas = []
        for factura in facturas_raw:
            fecha_label = factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-"
            abonado = factura.pago or Decimal("0")
            saldo = (factura.total or Decimal("0")) - abonado
            items = []
            for detalle in detalles_por_factura.get(factura.id, []):
                producto = productos_detalle_map.get(detalle.producto_id)
                items.append(
                    {
                        "codigo": producto.codigo if producto else "-",
                        "nombre": producto.nombre if producto else "Producto no disponible",
                        "cantidad": detalle.cantidad or 0,
                        "precio_unitario": detalle.precio_unitario or Decimal("0"),
                        "descuento": detalle.descuento or Decimal("0"),
                        "subtotal": detalle.subtotal or Decimal("0"),
                    }
                )
            facturas.append(
                {
                    "id": factura.id,
                    "numero_factura": factura.numero_factura,
                    "cliente_id": factura.cliente_id,
                    "fecha": factura.fecha,
                    "fecha_label": fecha_label,
                    "total": factura.total,
                    "abonado": abonado,
                    "saldo": saldo,
                    "estado_label": "credito",
                    "pdf_filename": factura.pdf_filename,
                    "vendedor": vendedores_map.get(factura.usuario_id, "General"),
                    "vendedor_id": factura.usuario_id,
                    "subtotal": factura.subtotal or Decimal("0"),
                    "descuento": factura.descuento or Decimal("0"),
                    "isv": factura.isv or Decimal("0"),
                    "items": items,
                }
            )
        clientes = Cliente.query.all()
        clientes_map = {cliente.id: cliente.nombre for cliente in clientes}
        abonos_map, cerradas = _abonos_por_factura()
        pagadas = [
            {
                "numero_factura": factura.numero_factura if factura else "Factura no disponible",
                "cliente": clientes_map.get(factura.cliente_id, "N/A") if factura else "N/A",
                "total": (factura.total or Decimal("0")) if factura else Decimal("0"),
                "anulada": bool(factura and factura.estado == "anulada"),
                "pdf_filename": factura.pdf_filename if factura else None,
                "abonos": abonos_map[factura_id],
            }
            for factura_id, factura in cerradas
        ]
        recibo_filename = request.args.get("recibo")
        recibo_url = None
        whatsapp_url = None
        if recibo_filename:
            recibo_url = url_for("receipt_file", filename=recibo_filename)
            full_link = request.url_root.rstrip("/") + recibo_url
            whatsapp_url = (
                "https://wa.me/?text="
                + urllib.parse.quote(f"Recibo de cobro: {full_link}")
            )
        return render_template(
            "facturas_credito.html",
            user=session["user"],
            facturas=facturas,
            total_pendiente=sum((f["saldo"] for f in facturas), Decimal("0")),
            abonos_map=abonos_map,
            pagadas=pagadas,
            clientes_map=clientes_map,
            recibo_url=recibo_url,
            whatsapp_url=whatsapp_url,
        )

    def _abonos_por_factura():
        """Abonos de facturas a crédito con su recibo, del más reciente al más viejo.

        Devuelve (abonos por factura_id, facturas ya cerradas que tienen abonos)."""
        try:
            filas = (
                db.session.query(AbonoFactura, FacturaContado)
                .outerjoin(FacturaContado, AbonoFactura.factura_id == FacturaContado.id)
                .order_by(AbonoFactura.fecha.desc(), AbonoFactura.id.desc())
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            return {}, []
        receipts_folder = app.config.get("RECEIPT_PDF_FOLDER")
        abonos, cerradas = {}, []
        for abono, factura in filas:
            recibo_url = None
            if factura and receipts_folder:
                nombre = build_receipt_pdf_filename(factura.numero_factura, abono.id)
                if os.path.isfile(os.path.join(receipts_folder, nombre)):
                    recibo_url = url_for("receipt_file", filename=nombre)
            if abono.factura_id not in abonos and (not factura or factura.estado != "credito"):
                cerradas.append((abono.factura_id, factura))
            # Se guarda en UTC; se muestra la fecha de Honduras
            fecha = abono.fecha - timedelta(hours=6) if abono.fecha else None
            abonos.setdefault(abono.factura_id, []).append({
                "fecha_label": fecha.strftime("%d/%m/%Y") if fecha else "-",
                "fecha_iso": fecha.strftime("%Y-%m-%d") if fecha else "",
                "monto": abono.monto or Decimal("0"),
                "recibo_url": recibo_url,
            })
        return abonos, cerradas

    @app.get("/pagos")
    @admin_required
    def pagos():
        # Los pagos ahora viven en Por cobrar, debajo de lo pendiente
        return redirect(url_for("facturas_credito", _anchor="pagadas"))


    @app.route("/cobros-personales", methods=["GET", "POST"])
    def cobros_personales():
        if not session.get("user"):
            return redirect(url_for("login"))

        if request.method == "POST":
            # Los cobros personales solo se crean desde Nueva factura.
            return redirect(url_for("facturacion"))

        return render_template(
            "cobros_personales.html",
            user=session["user"],
            **build_personal_charges_context(
                status_code=(request.args.get("status") or "").strip().lower()
            ),
        )

    @app.get("/cobros-personales/<int:cobro_id>/detalle")
    def cobro_personal_detalle(cobro_id):
        if not session.get("user"):
            return redirect(url_for("login"))
        cobro = CobroPersonal.query.get_or_404(cobro_id)
        if current_user_is_vendedor() and cobro.usuario_id != current_user_id():
            abort(403)
        cliente = Cliente.query.get(cobro.cliente_id) if cobro.cliente_id else None
        responsable = User.query.get(cobro.usuario_id) if cobro.usuario_id else None
        detalles = (CobroPersonalDetalle.query.filter_by(cobro_id=cobro.id)
            .order_by(CobroPersonalDetalle.id.asc()).all())
        total_detalles = sum((detalle.subtotal or Decimal("0") for detalle in detalles), Decimal("0"))
        items = []
        unidades = Decimal("0")
        for detalle in detalles:
            cantidad = detalle.cantidad or Decimal("0")
            subtotal = detalle.subtotal or Decimal("0")
            unidades += cantidad
            items.append({
                "descripcion": detalle.descripcion,
                "cantidad": cantidad,
                "precio_unitario": detalle.precio_unitario or Decimal("0"),
                "subtotal": subtotal,
                "participacion": float(subtotal / total_detalles * 100) if total_detalles > 0 else 0,
            })
        items_analisis = sorted(items, key=lambda item: item["subtotal"], reverse=True)[:6]
        abonos_db = (AbonoCobroPersonal.query.filter_by(cobro_id=cobro.id)
            .order_by(AbonoCobroPersonal.fecha.asc(), AbonoCobroPersonal.id.asc()).all())
        usuarios_map = build_user_name_map([abono.usuario_id for abono in abonos_db if abono.usuario_id])
        abonos = [{
            "fecha": abono.fecha,
            "monto": abono.monto or Decimal("0"),
            "comentario": (abono.comentario or "").strip(),
            "usuario": usuarios_map.get(abono.usuario_id, "General") or "General",
        } for abono in abonos_db]
        total = cobro.total or Decimal("0")
        saldo = max(Decimal("0"), cobro.saldo or Decimal("0"))
        pagado = max(Decimal("0"), total - saldo)
        porcentaje_pagado = float(pagado / total * 100) if total > 0 else 0
        dias_vencido = 0
        if cobro.fecha_vencimiento and saldo > 0:
            dias_vencido = max(0, (datetime.utcnow().date() - cobro.fecha_vencimiento).days)
        responsable_nombre = ((responsable.nombre_completo or responsable.username)
            if responsable else "General") or "General"
        return render_template(
            "cobro_personal_detalle.html", user=session["user"], cobro=cobro,
            cliente=cliente, responsable=responsable_nombre, items=items,
            items_analisis=items_analisis, unidades=unidades, abonos=abonos,
            total=total, saldo=saldo, pagado=pagado,
            porcentaje_pagado=porcentaje_pagado, dias_vencido=dias_vencido,
            status_code=(request.args.get("status") or "").strip().lower(),
        )

    @app.post("/cobros-personales/<int:cobro_id>/abonos")
    def registrar_abono_cobro_personal(cobro_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            monto = Decimal((request.form.get("monto") or "0").strip())
        except Exception:
            return redirect(url_for("cobros_personales", status="invalid_amount"))

        comentario = (request.form.get("comentario") or "").strip() or None

        try:
            cobro = CobroPersonal.query.get_or_404(cobro_id)
        except Exception:
            return redirect(url_for("cobros_personales", status="invalid_charge"))

        if cobro.estado != "pendiente":
            return redirect(url_for("cobros_personales", status="closed_charge"))

        saldo_actual = cobro.saldo or Decimal("0")
        if monto <= 0 or monto > saldo_actual:
            return redirect(url_for("cobros_personales", status="invalid_amount"))

        try:
            usuario = User.query.filter_by(username=session["user"]).first()
            abono = AbonoCobroPersonal(
                cobro_id=cobro.id,
                usuario_id=usuario.id if usuario else None,
                monto=monto,
                comentario=comentario,
                fecha=datetime.utcnow(),
            )
            db.session.add(abono)
            cobro.saldo = saldo_actual - monto
            if cobro.saldo <= 0:
                cobro.saldo = Decimal("0")
                cobro.estado = "pagado"
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="payment_error"))

        return redirect(url_for(
            "cobro_personal_detalle", cobro_id=cobro.id, status="payment_recorded"
        ))

    @app.post("/cobros-personales/<int:cobro_id>/edit")
    def editar_cobro_personal(cobro_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            cobro = CobroPersonal.query.get_or_404(cobro_id)
            if current_user_is_vendedor() and cobro.usuario_id != current_user_id():
                abort(403)
            has_payments = (
                AbonoCobroPersonal.query.filter_by(cobro_id=cobro.id).first()
                is not None
            )
            if has_payments:
                return redirect(url_for("cobros_personales", status="edit_has_payments"))
            if cobro.estado != "pendiente":
                return redirect(url_for("cobros_personales", status="closed_charge"))

            _, parsed_items, total = parse_personal_charge_items(request.form)
            nombre = (request.form.get("nombre") or "").strip()
            concepto = (request.form.get("concepto") or "").strip()
            telefono = (request.form.get("telefono") or "").strip() or None
            observaciones = (request.form.get("observaciones") or "").strip() or None
            fecha_vencimiento_raw = (
                request.form.get("fecha_vencimiento") or ""
            ).strip()
            usuario_id_raw = (request.form.get("usuario_id") or "").strip()
            cliente_id_raw = (request.form.get("cliente_id") or "").strip()

            if not nombre:
                return redirect(url_for("cobros_personales", status="edit_error"))

            cliente_id = None
            if cliente_id_raw:
                try:
                    cliente_id = int(cliente_id_raw)
                except ValueError:
                    return redirect(url_for("cobros_personales", status="edit_error"))
                cliente = Cliente.query.get(cliente_id)
                if not cliente:
                    return redirect(url_for("cobros_personales", status="edit_error"))
                nombre = cliente.nombre
                if cliente.telefono and not telefono:
                    telefono = cliente.telefono

            fecha_vencimiento = None
            if fecha_vencimiento_raw:
                try:
                    fecha_vencimiento = datetime.strptime(
                        fecha_vencimiento_raw, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    return redirect(url_for("cobros_personales", status="edit_error"))

            usuario_id = cobro.usuario_id
            if current_user_is_vendedor():
                usuario_id = current_user_id()
            elif usuario_id_raw:
                try:
                    possible_user_id = int(usuario_id_raw)
                except ValueError:
                    possible_user_id = None
                if possible_user_id:
                    usuario = User.query.filter_by(
                        id=possible_user_id, activo=True
                    ).first()
                    usuario_id = usuario.id if usuario else cobro.usuario_id
            else:
                usuario_id = None

            CobroPersonalDetalle.query.filter_by(cobro_id=cobro.id).delete(
                synchronize_session=False
            )
            cobro.cliente_id = cliente_id
            cobro.nombre = nombre
            cobro.concepto = concepto or parsed_items[0]["descripcion"]
            cobro.telefono = telefono
            cobro.fecha_vencimiento = fecha_vencimiento
            cobro.total = total
            cobro.saldo = total
            cobro.observaciones = observaciones
            cobro.usuario_id = usuario_id
            for item in parsed_items:
                db.session.add(
                    CobroPersonalDetalle(
                        cobro_id=cobro.id,
                        descripcion=item["descripcion"],
                        cantidad=item["cantidad"],
                        precio_unitario=item["precio_unitario"],
                        subtotal=item["subtotal"],
                    )
                )
            db.session.commit()
        except ValueError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="edit_error"))
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="edit_error"))

        return redirect(url_for("cobros_personales", status="updated"))

    @app.get("/cobros-personales/abonos/<int:abono_id>/recibo")
    def recibo_abono_cobro_personal(abono_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        receipts_folder = app.config.get("RECEIPT_PDF_FOLDER")
        if not receipts_folder:
            return redirect(url_for("cobros_personales", status="payment_error"))

        try:
            abono = AbonoCobroPersonal.query.get_or_404(abono_id)
            cobro = CobroPersonal.query.get_or_404(abono.cobro_id)
            usuario = User.query.get(abono.usuario_id) if abono.usuario_id else None
            settings = get_business_settings()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="invalid_charge"))

        safe_base = re.sub(r"[\\/\\s]+", "-", cobro.numero_cobro or "cobro").strip("-")
        filename = f"recibo-cobro-personal-{secure_filename(safe_base) or 'cobro'}-{abono.id}.pdf"
        file_path = os.path.join(receipts_folder, filename)
        if not os.path.isfile(file_path):
            create_personal_payment_receipt_pdf(file_path, settings, cobro, abono, usuario)

        return redirect(url_for("receipt_file", filename=filename))

    @app.post("/cobros-personales/<int:cobro_id>/delete")
    def eliminar_cobro_personal(cobro_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            cobro = CobroPersonal.query.get_or_404(cobro_id)
            if current_user_is_vendedor() and cobro.usuario_id != current_user_id():
                abort(403)
            has_payments = (
                AbonoCobroPersonal.query.filter_by(cobro_id=cobro.id).first()
                is not None
            )
            if has_payments:
                return redirect(
                    url_for("cobros_personales", status="delete_has_payments")
                )
            CobroPersonalDetalle.query.filter_by(cobro_id=cobro.id).delete(
                synchronize_session=False
            )
            db.session.delete(cobro)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="delete_error"))

        return redirect(url_for("cobros_personales", status="deleted"))

    @app.get("/cobros-personales/<int:cobro_id>/orden")
    def imprimir_orden_cobro_personal(cobro_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            cobro = CobroPersonal.query.get_or_404(cobro_id)
            usuario = User.query.get(cobro.usuario_id) if cobro.usuario_id else None
            settings = get_business_settings()
            details = (
                CobroPersonalDetalle.query.filter_by(cobro_id=cobro.id)
                .order_by(CobroPersonalDetalle.id.asc())
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("cobros_personales", status="invalid_charge"))

        safe_base = f"orden-entrega-{cobro.id}-{datetime.utcnow():%Y%m%d%H%M%S}"
        filename = build_invoice_pdf_filename(safe_base, token=uuid4().hex[:16])
        file_path = os.path.join(app.config["INVOICE_PDF_FOLDER"], filename)
        cleanup_old_pdfs(app.config["INVOICE_PDF_FOLDER"], prefix="orden-entrega-")
        create_personal_charge_order_pdf(file_path, settings, cobro, usuario, details)
        return redirect(url_for("static", filename=f"invoices/{filename}"))

    # ------------------------------------------------------------------
    # Préstamos personales: control privado de dinero prestado.
    # No es venta, ingreso ni utilidad: no se usa en dashboard ni reportes.
    # ------------------------------------------------------------------
    PRESTAMO_MENSAJES = {
        "created": ("Préstamo registrado.", False),
        "updated": ("Préstamo actualizado.", False),
        "deleted": ("Préstamo eliminado.", False),
        "payment": ("Abono registrado.", False),
        "payment_deleted": ("Abono eliminado.", False),
        "invalid": ("Revisa los datos: nombre, monto y fechas válidas.", True),
        "invalid_amount": ("El monto no es válido o es mayor que el saldo.", True),
        "amount_below_paid": ("El monto no puede ser menor que lo ya abonado.", True),
        "error": ("No se pudo guardar. Intenta de nuevo.", True),
    }

    def _prestamo_hoy():
        # Honduras (UTC-6) para que la fecha por defecto sea la local.
        return (datetime.utcnow() - timedelta(hours=6)).date()

    def _prestamo_decimal(raw):
        try:
            valor = Decimal((raw or "").replace(",", "").strip())
        except Exception:
            return None
        if not valor.is_finite():
            return None
        return valor.quantize(Decimal("0.01"))

    def _prestamo_fecha(raw, requerido=False):
        raw = (raw or "").strip()
        if not raw:
            return None if not requerido else False
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return False

    def _prestamo_del_usuario(prestamo_id):
        prestamo = PrestamoPersonal.query.get_or_404(prestamo_id)
        if prestamo.usuario_id != current_user_id():
            abort(404)
        return prestamo

    def _prestamo_abonado(prestamo_id):
        return Decimal(
            db.session.query(func.coalesce(func.sum(AbonoPrestamoPersonal.monto), 0))
            .filter(AbonoPrestamoPersonal.prestamo_id == prestamo_id)
            .scalar()
            or 0
        )

    def _prestamo_resumen(prestamo, abonado, ultimo_abono=None):
        monto = prestamo.monto or Decimal("0")
        saldo = max(Decimal("0"), monto - abonado)
        hoy = _prestamo_hoy()
        dias_vencido = 0
        if saldo > 0 and prestamo.fecha_limite and prestamo.fecha_limite < hoy:
            dias_vencido = (hoy - prestamo.fecha_limite).days
        return {
            "id": prestamo.id,
            "nombre": prestamo.nombre,
            "telefono": prestamo.telefono,
            "monto": monto,
            "abonado": abonado,
            "saldo": saldo,
            "porcentaje": float(abonado / monto * 100) if monto > 0 else 0,
            "fecha": prestamo.fecha,
            "fecha_limite": prestamo.fecha_limite,
            "nota": prestamo.nota,
            "pagado": saldo <= 0,
            "dias_vencido": dias_vencido,
            "ultimo_abono": ultimo_abono,
        }

    def _prestamos_dashboard():
        """Resumen de préstamos para el dashboard (bloque aparte, no es venta)."""
        if not current_user_is_admin():
            return None
        try:
            prestamos_db = PrestamoPersonal.query.filter_by(
                usuario_id=current_user_id()
            ).all()
            ids = [p.id for p in prestamos_db]
            abonos_map = {}
            if ids:
                for prestamo_id, total, ultimo in (
                    db.session.query(
                        AbonoPrestamoPersonal.prestamo_id,
                        func.coalesce(func.sum(AbonoPrestamoPersonal.monto), 0),
                        func.max(AbonoPrestamoPersonal.fecha),
                    )
                    .filter(AbonoPrestamoPersonal.prestamo_id.in_(ids))
                    .group_by(AbonoPrestamoPersonal.prestamo_id)
                    .all()
                ):
                    abonos_map[prestamo_id] = (Decimal(total or 0), ultimo)
        except SQLAlchemyError:
            db.session.rollback()
            return None
        activos = [
            r for r in (
                _prestamo_resumen(p, *abonos_map.get(p.id, (Decimal("0"), None)))
                for p in prestamos_db
            )
            if not r["pagado"]
        ]
        activos.sort(
            key=lambda p: (
                -p["dias_vencido"],
                p["fecha_limite"] is None,
                p["fecha_limite"] or p["fecha"],
            )
        )
        return {
            "total": len(prestamos_db),
            "activos": len(activos),
            "pendiente": sum((p["saldo"] for p in activos), Decimal("0")),
            "vencidos": sum(1 for p in activos if p["dias_vencido"]),
            "lista": activos[:4],
        }

    def _prestamo_form_datos(form):
        nombre = (form.get("nombre") or "").strip()[:120]
        telefono = (form.get("telefono") or "").strip()[:30] or None
        nota = (form.get("nota") or "").strip() or None
        monto = _prestamo_decimal(form.get("monto"))
        fecha = _prestamo_fecha(form.get("fecha"), requerido=True)
        fecha_limite = _prestamo_fecha(form.get("fecha_limite"))
        if (
            not nombre
            or monto is None
            or monto <= 0
            or not fecha
            or fecha_limite is False
        ):
            return None
        return {
            "nombre": nombre,
            "telefono": telefono,
            "nota": nota,
            "monto": monto,
            "fecha": fecha,
            "fecha_limite": fecha_limite,
        }

    @app.route("/prestamos", methods=["GET", "POST"])
    @admin_required
    def prestamos_personales():
        if request.method == "POST":
            datos = _prestamo_form_datos(request.form)
            if not datos:
                return redirect(url_for("prestamos_personales", status="invalid"))
            try:
                prestamo = PrestamoPersonal(
                    usuario_id=current_user_id(),
                    creado=datetime.utcnow(),
                    **datos,
                )
                db.session.add(prestamo)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                return redirect(url_for("prestamos_personales", status="error"))
            return redirect(
                url_for("prestamo_personal_detalle", prestamo_id=prestamo.id, status="created")
            )

        prestamos_db = (
            PrestamoPersonal.query.filter_by(usuario_id=current_user_id())
            .order_by(PrestamoPersonal.fecha.desc(), PrestamoPersonal.id.desc())
            .all()
        )
        ids = [p.id for p in prestamos_db]
        abonos_map = {}
        if ids:
            for prestamo_id, total, ultimo in (
                db.session.query(
                    AbonoPrestamoPersonal.prestamo_id,
                    func.coalesce(func.sum(AbonoPrestamoPersonal.monto), 0),
                    func.max(AbonoPrestamoPersonal.fecha),
                )
                .filter(AbonoPrestamoPersonal.prestamo_id.in_(ids))
                .group_by(AbonoPrestamoPersonal.prestamo_id)
                .all()
            ):
                abonos_map[prestamo_id] = (Decimal(total or 0), ultimo)

        prestamos = [
            _prestamo_resumen(p, *abonos_map.get(p.id, (Decimal("0"), None)))
            for p in prestamos_db
        ]
        activos = [p for p in prestamos if not p["pagado"]]
        # Primero los vencidos, luego por fecha límite más cercana.
        activos.sort(
            key=lambda p: (
                -p["dias_vencido"],
                p["fecha_limite"] is None,
                p["fecha_limite"] or p["fecha"],
            )
        )
        pagados = [p for p in prestamos if p["pagado"]]
        mensaje = PRESTAMO_MENSAJES.get((request.args.get("status") or "").strip())
        return render_template(
            "prestamos.html",
            user=session["user"],
            activos=activos,
            pagados=pagados,
            total_prestado=sum((p["monto"] for p in activos), Decimal("0")),
            total_pendiente=sum((p["saldo"] for p in activos), Decimal("0")),
            total_recuperado=sum((p["abonado"] for p in prestamos), Decimal("0")),
            vencidos=sum(1 for p in activos if p["dias_vencido"]),
            hoy=_prestamo_hoy(),
            mensaje=mensaje,
            abrir_nuevo=request.args.get("nuevo") == "1",
        )

    @app.get("/prestamos/<int:prestamo_id>")
    @admin_required
    def prestamo_personal_detalle(prestamo_id):
        prestamo = _prestamo_del_usuario(prestamo_id)
        abonos = (
            AbonoPrestamoPersonal.query.filter_by(prestamo_id=prestamo.id)
            .order_by(AbonoPrestamoPersonal.fecha.desc(), AbonoPrestamoPersonal.id.desc())
            .all()
        )
        abonado = sum((a.monto or Decimal("0") for a in abonos), Decimal("0"))
        mensaje = PRESTAMO_MENSAJES.get((request.args.get("status") or "").strip())
        return render_template(
            "prestamo_detalle.html",
            user=session["user"],
            p=_prestamo_resumen(prestamo, abonado, abonos[0].fecha if abonos else None),
            abonos=abonos,
            hoy=_prestamo_hoy(),
            mensaje=mensaje,
        )

    @app.post("/prestamos/<int:prestamo_id>/abonos")
    @admin_required
    def registrar_abono_prestamo(prestamo_id):
        prestamo = _prestamo_del_usuario(prestamo_id)
        saldo = (prestamo.monto or Decimal("0")) - _prestamo_abonado(prestamo.id)
        monto = _prestamo_decimal(request.form.get("monto"))
        fecha = _prestamo_fecha(request.form.get("fecha")) or _prestamo_hoy()
        if monto is None or monto <= 0 or monto > saldo:
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="invalid_amount"
            ))
        try:
            db.session.add(AbonoPrestamoPersonal(
                prestamo_id=prestamo.id,
                monto=monto,
                fecha=fecha,
                nota=(request.form.get("nota") or "").strip()[:255] or None,
                creado=datetime.utcnow(),
            ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="error"
            ))
        return redirect(url_for(
            "prestamo_personal_detalle", prestamo_id=prestamo.id, status="payment"
        ))

    @app.post("/prestamos/<int:prestamo_id>/abonos/<int:abono_id>/delete")
    @admin_required
    def eliminar_abono_prestamo(prestamo_id, abono_id):
        prestamo = _prestamo_del_usuario(prestamo_id)
        abono = AbonoPrestamoPersonal.query.filter_by(
            id=abono_id, prestamo_id=prestamo.id
        ).first_or_404()
        try:
            db.session.delete(abono)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="error"
            ))
        return redirect(url_for(
            "prestamo_personal_detalle", prestamo_id=prestamo.id, status="payment_deleted"
        ))

    @app.post("/prestamos/<int:prestamo_id>/edit")
    @admin_required
    def editar_prestamo(prestamo_id):
        prestamo = _prestamo_del_usuario(prestamo_id)
        datos = _prestamo_form_datos(request.form)
        if not datos:
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="invalid"
            ))
        if datos["monto"] < _prestamo_abonado(prestamo.id):
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="amount_below_paid"
            ))
        try:
            for campo, valor in datos.items():
                setattr(prestamo, campo, valor)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="error"
            ))
        return redirect(url_for(
            "prestamo_personal_detalle", prestamo_id=prestamo.id, status="updated"
        ))

    @app.post("/prestamos/<int:prestamo_id>/delete")
    @admin_required
    def eliminar_prestamo(prestamo_id):
        prestamo = _prestamo_del_usuario(prestamo_id)
        try:
            AbonoPrestamoPersonal.query.filter_by(prestamo_id=prestamo.id).delete(
                synchronize_session=False
            )
            db.session.delete(prestamo)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "prestamo_personal_detalle", prestamo_id=prestamo.id, status="error"
            ))
        return redirect(url_for("prestamos_personales", status="deleted"))

    # ------------------------------------------------------------------
    # Deudas por pagar: lo que Invagro debe a terceros (proveedores,
    # servicios, tarjetas...). Solo control de pagos: no toca inventario,
    # compras, ventas, dashboard ni reportes. Una sola lista para admins.
    # ------------------------------------------------------------------
    DEUDA_MENSAJES = {
        "created": ("Deuda registrada.", False),
        "updated": ("Deuda actualizada.", False),
        "deleted": ("Deuda eliminada.", False),
        "payment": ("Pago registrado.", False),
        "payment_deleted": ("Pago eliminado.", False),
        "invalid": ("Revisa los datos: a quién le debes, monto y fechas válidas.", True),
        "invalid_amount": ("El monto no es válido o es mayor que el saldo.", True),
        "amount_below_paid": ("El monto no puede ser menor que lo ya pagado.", True),
        "error": ("No se pudo guardar. Intenta de nuevo.", True),
    }
    DEUDA_DIAS_PRONTO = 7

    def _deuda_pagado(deuda_id):
        return Decimal(
            db.session.query(func.coalesce(func.sum(AbonoDeudaPorPagar.monto), 0))
            .filter(AbonoDeudaPorPagar.deuda_id == deuda_id)
            .scalar()
            or 0
        )

    def _deuda_resumen(deuda, pagado, ultimo_pago=None):
        monto = deuda.monto or Decimal("0")
        saldo = max(Decimal("0"), monto - pagado)
        hoy = _prestamo_hoy()
        dias_vencido = 0
        dias_para_vencer = None
        if saldo > 0 and deuda.fecha_vencimiento:
            if deuda.fecha_vencimiento < hoy:
                dias_vencido = (hoy - deuda.fecha_vencimiento).days
            else:
                dias_para_vencer = (deuda.fecha_vencimiento - hoy).days
        return {
            "id": deuda.id,
            "acreedor": deuda.acreedor,
            "concepto": deuda.concepto,
            "telefono": deuda.telefono,
            "monto": monto,
            "pagado_monto": pagado,
            "saldo": saldo,
            "porcentaje": float(pagado / monto * 100) if monto > 0 else 0,
            "fecha": deuda.fecha,
            "fecha_vencimiento": deuda.fecha_vencimiento,
            "nota": deuda.nota,
            "pagada": saldo <= 0,
            "dias_vencido": dias_vencido,
            "vence_pronto": dias_para_vencer is not None
            and dias_para_vencer <= DEUDA_DIAS_PRONTO,
            "dias_para_vencer": dias_para_vencer,
            "ultimo_pago": ultimo_pago,
        }

    def _deudas_dashboard():
        """Resumen de deudas por pagar para el dashboard (no suma al total)."""
        if not current_user_is_admin():
            return None
        try:
            deudas_db = DeudaPorPagar.query.all()
            ids = [d.id for d in deudas_db]
            pagos_map = {}
            if ids:
                for deuda_id, total in (
                    db.session.query(
                        AbonoDeudaPorPagar.deuda_id,
                        func.coalesce(func.sum(AbonoDeudaPorPagar.monto), 0),
                    )
                    .filter(AbonoDeudaPorPagar.deuda_id.in_(ids))
                    .group_by(AbonoDeudaPorPagar.deuda_id)
                    .all()
                ):
                    pagos_map[deuda_id] = Decimal(total or 0)
        except SQLAlchemyError:
            db.session.rollback()
            return None
        activas = [
            r for r in (
                _deuda_resumen(d, pagos_map.get(d.id, Decimal("0")))
                for d in deudas_db
            )
            if not r["pagada"]
        ]
        return {
            "activas": len(activas),
            "pendiente": sum((d["saldo"] for d in activas), Decimal("0")),
            "vencidas": sum(1 for d in activas if d["dias_vencido"]),
            "pronto": sum(1 for d in activas if d["vence_pronto"]),
        }

    def _deuda_form_datos(form):
        acreedor = (form.get("acreedor") or "").strip()[:120]
        concepto = (form.get("concepto") or "").strip()[:120] or None
        telefono = (form.get("telefono") or "").strip()[:30] or None
        nota = (form.get("nota") or "").strip() or None
        monto = _prestamo_decimal(form.get("monto"))
        fecha = _prestamo_fecha(form.get("fecha"), requerido=True)
        fecha_vencimiento = _prestamo_fecha(form.get("fecha_vencimiento"))
        if (
            not acreedor
            or monto is None
            or monto <= 0
            or not fecha
            or fecha_vencimiento is False
        ):
            return None
        return {
            "acreedor": acreedor,
            "concepto": concepto,
            "telefono": telefono,
            "nota": nota,
            "monto": monto,
            "fecha": fecha,
            "fecha_vencimiento": fecha_vencimiento,
        }

    @app.route("/deudas", methods=["GET", "POST"])
    @admin_required
    def deudas_por_pagar():
        if request.method == "POST":
            datos = _deuda_form_datos(request.form)
            if not datos:
                return redirect(url_for("deudas_por_pagar", status="invalid", nuevo=1))
            try:
                deuda = DeudaPorPagar(
                    usuario_id=current_user_id(),
                    creado=datetime.utcnow(),
                    **datos,
                )
                db.session.add(deuda)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                return redirect(url_for("deudas_por_pagar", status="error"))
            return redirect(
                url_for("deuda_por_pagar_detalle", deuda_id=deuda.id, status="created")
            )

        deudas_db = DeudaPorPagar.query.order_by(
            DeudaPorPagar.fecha.desc(), DeudaPorPagar.id.desc()
        ).all()
        ids = [d.id for d in deudas_db]
        pagos_map = {}
        if ids:
            for deuda_id, total, ultimo in (
                db.session.query(
                    AbonoDeudaPorPagar.deuda_id,
                    func.coalesce(func.sum(AbonoDeudaPorPagar.monto), 0),
                    func.max(AbonoDeudaPorPagar.fecha),
                )
                .filter(AbonoDeudaPorPagar.deuda_id.in_(ids))
                .group_by(AbonoDeudaPorPagar.deuda_id)
                .all()
            ):
                pagos_map[deuda_id] = (Decimal(total or 0), ultimo)

        deudas = [
            _deuda_resumen(d, *pagos_map.get(d.id, (Decimal("0"), None)))
            for d in deudas_db
        ]
        activas = [d for d in deudas if not d["pagada"]]
        # Primero las vencidas, luego por vencimiento más cercano.
        activas.sort(
            key=lambda d: (
                -d["dias_vencido"],
                d["fecha_vencimiento"] is None,
                d["fecha_vencimiento"] or d["fecha"],
            )
        )
        pagadas = [d for d in deudas if d["pagada"]]
        vencidas = [d for d in activas if d["dias_vencido"]]
        pronto = [d for d in activas if d["vence_pronto"]]
        mensaje = DEUDA_MENSAJES.get((request.args.get("status") or "").strip())
        return render_template(
            "deudas.html",
            user=session["user"],
            activas=activas,
            pagadas=pagadas,
            total_pendiente=sum((d["saldo"] for d in activas), Decimal("0")),
            total_vencido=sum((d["saldo"] for d in vencidas), Decimal("0")),
            vencidas=len(vencidas),
            total_pronto=sum((d["saldo"] for d in pronto), Decimal("0")),
            pronto=len(pronto),
            total_pagado=sum((d["pagado_monto"] for d in deudas), Decimal("0")),
            dias_pronto=DEUDA_DIAS_PRONTO,
            hoy=_prestamo_hoy(),
            mensaje=mensaje,
            abrir_nuevo=request.args.get("nuevo") == "1",
        )

    @app.get("/deudas/<int:deuda_id>")
    @admin_required
    def deuda_por_pagar_detalle(deuda_id):
        deuda = DeudaPorPagar.query.get_or_404(deuda_id)
        pagos = (
            AbonoDeudaPorPagar.query.filter_by(deuda_id=deuda.id)
            .order_by(AbonoDeudaPorPagar.fecha.desc(), AbonoDeudaPorPagar.id.desc())
            .all()
        )
        pagado = sum((a.monto or Decimal("0") for a in pagos), Decimal("0"))
        mensaje = DEUDA_MENSAJES.get((request.args.get("status") or "").strip())
        return render_template(
            "deuda_detalle.html",
            user=session["user"],
            d=_deuda_resumen(deuda, pagado, pagos[0].fecha if pagos else None),
            pagos=pagos,
            hoy=_prestamo_hoy(),
            mensaje=mensaje,
        )

    @app.post("/deudas/<int:deuda_id>/pagos")
    @admin_required
    def registrar_pago_deuda(deuda_id):
        deuda = DeudaPorPagar.query.get_or_404(deuda_id)
        saldo = (deuda.monto or Decimal("0")) - _deuda_pagado(deuda.id)
        monto = _prestamo_decimal(request.form.get("monto"))
        fecha = _prestamo_fecha(request.form.get("fecha")) or _prestamo_hoy()
        if monto is None or monto <= 0 or monto > saldo:
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="invalid_amount"
            ))
        try:
            db.session.add(AbonoDeudaPorPagar(
                deuda_id=deuda.id,
                monto=monto,
                fecha=fecha,
                nota=(request.form.get("nota") or "").strip()[:255] or None,
                creado=datetime.utcnow(),
            ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="error"
            ))
        return redirect(url_for(
            "deuda_por_pagar_detalle", deuda_id=deuda.id, status="payment"
        ))

    @app.post("/deudas/<int:deuda_id>/pagos/<int:pago_id>/delete")
    @admin_required
    def eliminar_pago_deuda(deuda_id, pago_id):
        deuda = DeudaPorPagar.query.get_or_404(deuda_id)
        pago = AbonoDeudaPorPagar.query.filter_by(
            id=pago_id, deuda_id=deuda.id
        ).first_or_404()
        try:
            db.session.delete(pago)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="error"
            ))
        return redirect(url_for(
            "deuda_por_pagar_detalle", deuda_id=deuda.id, status="payment_deleted"
        ))

    @app.post("/deudas/<int:deuda_id>/edit")
    @admin_required
    def editar_deuda(deuda_id):
        deuda = DeudaPorPagar.query.get_or_404(deuda_id)
        datos = _deuda_form_datos(request.form)
        if not datos:
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="invalid"
            ))
        if datos["monto"] < _deuda_pagado(deuda.id):
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="amount_below_paid"
            ))
        try:
            for campo, valor in datos.items():
                setattr(deuda, campo, valor)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="error"
            ))
        return redirect(url_for(
            "deuda_por_pagar_detalle", deuda_id=deuda.id, status="updated"
        ))

    @app.post("/deudas/<int:deuda_id>/delete")
    @admin_required
    def eliminar_deuda(deuda_id):
        deuda = DeudaPorPagar.query.get_or_404(deuda_id)
        try:
            AbonoDeudaPorPagar.query.filter_by(deuda_id=deuda.id).delete(
                synchronize_session=False
            )
            db.session.delete(deuda)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for(
                "deuda_por_pagar_detalle", deuda_id=deuda.id, status="error"
            ))
        return redirect(url_for("deudas_por_pagar", status="deleted"))

    # ===== Pagos personales (solo admins, lista compartida) =====
    # No toca ventas ni reportes. Lo pendiente suma a "Debo" en el balance.
    PAGOS_P_MENSAJES = {
        "created": ("Pago agregado.", False),
        "updated": ("Cambios guardados.", False),
        "deleted": ("Pago eliminado.", False),
        "paid": ("Marcado como pagado.", False),
        "undone": ("Pago deshecho.", False),
        "invalid": ("Revisa los datos: nombre, monto y fecha válidos.", True),
        "error": ("No se pudo guardar. Intenta de nuevo.", True),
    }
    PROXIMOS_PAGOS_DIAS = 30
    MESES_CORTOS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")

    def _pagos_p_volver(status, **extra):
        return redirect(url_for("pagos_personales", status=status, **extra))

    def _pagos_p_guardar(status):
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return _pagos_p_volver("error")
        return _pagos_p_volver(status)

    def _pago_personal_datos(form):
        concepto = (form.get("concepto") or "").strip()[:120]
        monto = _prestamo_decimal(form.get("monto"))
        fecha = _prestamo_fecha(form.get("fecha"), requerido=True)
        if not concepto or monto is None or monto <= 0 or not fecha:
            return None
        return {
            "concepto": concepto,
            "categoria": (form.get("categoria") or "").strip()[:60] or None,
            "monto": monto,
            "fecha": fecha,
            "nota": (form.get("nota") or "").strip()[:255] or None,
        }

    def _proximos_pagos():
        """Todo lo que toca pagar pronto: personales, tarjetas y deudas."""
        if not current_user_is_admin():
            return None
        hoy = _prestamo_hoy()
        filas = []

        def agregar(fecha, nombre, tipo, monto, url):
            dias = (fecha - hoy).days
            if dias <= PROXIMOS_PAGOS_DIAS:
                filas.append({
                    "fecha": fecha, "mes": MESES_CORTOS[fecha.month - 1], "dias": dias,
                    "nombre": nombre, "tipo": tipo, "monto": monto or Decimal("0"), "url": url,
                })

        try:
            for p in PagoPersonal.query.filter(PagoPersonal.pagado_el.is_(None)).all():
                agregar(
                    p.fecha, p.concepto, p.categoria or "Pago personal", p.monto,
                    url_for("pagos_personales", _anchor=f"pago-{p.id}"),
                )
            for t in TarjetaCredito.query.filter(TarjetaCredito.saldo > 0).all():
                dias = _dias_para_pago(t.dia_pago, hoy)
                if dias is not None:
                    agregar(
                        hoy + timedelta(days=dias),
                        f"{t.banco} · {t.nombre}" if t.nombre else t.banco,
                        "Tarjeta de crédito", t.saldo, url_for("bancos", _anchor="tarjetas"),
                    )
            for d in DeudaPorPagar.query.filter(DeudaPorPagar.fecha_vencimiento.isnot(None)).all():
                saldo = (d.monto or Decimal("0")) - _deuda_pagado(d.id)
                if saldo > 0:
                    agregar(
                        d.fecha_vencimiento, d.acreedor, d.concepto or "Deuda por pagar", saldo,
                        url_for("deuda_por_pagar_detalle", deuda_id=d.id),
                    )
        except SQLAlchemyError:
            db.session.rollback()
            return None
        filas.sort(key=lambda f: (f["fecha"], f["nombre"]))
        return {
            "filas": filas,
            "dias": PROXIMOS_PAGOS_DIAS,
            "total": sum((f["monto"] for f in filas), Decimal("0")),
            "vencidos": sum(1 for f in filas if f["dias"] < 0),
        }

    @app.get("/pagos-personales")
    @admin_required
    def pagos_personales():
        hoy = _prestamo_hoy()
        inicio_mes = hoy.replace(day=1)
        fin_mes = hoy.replace(day=calendar.monthrange(hoy.year, hoy.month)[1])
        personales = PagoPersonal.query.order_by(PagoPersonal.fecha, PagoPersonal.id).all()
        pendientes = [
            {"p": p, "dias": (p.fecha - hoy).days} for p in personales if not p.pagado_el
        ]
        pagados = sorted(
            (p for p in personales if p.pagado_el),
            key=lambda p: (p.pagado_el, p.id), reverse=True,
        )
        por_pagar = [(x["p"].fecha, x["p"].monto) for x in pendientes]
        cero = Decimal("0")
        return render_template(
            "pagos_personales.html",
            user=session["user"],
            pendientes=pendientes,
            pagados=pagados,
            total_mes=sum((m for f, m in por_pagar if f <= fin_mes), cero),
            total_atrasado=sum((m for f, m in por_pagar if f < hoy), cero),
            pagado_mes=sum((p.monto for p in pagados if inicio_mes <= p.pagado_el <= fin_mes), cero),
            hoy=hoy,
            mensaje=PAGOS_P_MENSAJES.get((request.args.get("status") or "").strip()),
            abrir_nuevo=request.args.get("nuevo") == "1",
        )

    @app.post("/pagos-personales")
    @admin_required
    def crear_pago_personal():
        datos = _pago_personal_datos(request.form)
        if not datos:
            return _pagos_p_volver("invalid", nuevo=1)
        db.session.add(PagoPersonal(
            usuario_id=current_user_id(), creado=datetime.utcnow(),
            pagado_el=datos["fecha"] if request.form.get("pagado") else None, **datos
        ))
        return _pagos_p_guardar("created")

    @app.post("/pagos-personales/<int:pago_id>/edit")
    @admin_required
    def editar_pago_personal(pago_id):
        pago = PagoPersonal.query.get_or_404(pago_id)
        datos = _pago_personal_datos(request.form)
        if not datos:
            return _pagos_p_volver("invalid")
        for campo, valor in datos.items():
            setattr(pago, campo, valor)
        return _pagos_p_guardar("updated")

    @app.post("/pagos-personales/<int:pago_id>/pagar")
    @admin_required
    def pagar_pago_personal(pago_id):
        pago = PagoPersonal.query.get_or_404(pago_id)
        # El mismo botón marca como pagado o lo devuelve a pendiente
        if request.form.get("deshacer"):
            pago.pagado_el = None
            return _pagos_p_guardar("undone")
        pago.pagado_el = pago.pagado_el or _prestamo_hoy()
        return _pagos_p_guardar("paid")

    @app.post("/pagos-personales/<int:pago_id>/delete")
    @admin_required
    def eliminar_pago_personal(pago_id):
        db.session.delete(PagoPersonal.query.get_or_404(pago_id))
        return _pagos_p_guardar("deleted")

    # ===== Bancos: cuentas y saldos (solo admins, lista compartida) =====
    BANCO_MENSAJES = {
        "created": ("Cuenta agregada.", False),
        "updated": ("Cuenta actualizada.", False),
        "saldo": ("Saldo actualizado.", False),
        "deleted": ("Cuenta eliminada.", False),
        "card_created": ("Tarjeta agregada.", False),
        "card_updated": ("Tarjeta actualizada.", False),
        "card_deleted": ("Tarjeta eliminada.", False),
        "invalid": ("Revisa los datos: banco y saldo válido.", True),
        "card_invalid": ("Revisa los datos: banco, saldo, límite y días (1 a 31).", True),
        "error": ("No se pudo guardar. Intenta de nuevo.", True),
    }

    def _banco_form_datos(form):
        banco = (form.get("banco") or "").strip()[:80]
        saldo = _prestamo_decimal(form.get("saldo"))
        if not banco or saldo is None:
            return None
        return {
            "banco": banco,
            "nombre": (form.get("nombre") or "").strip()[:120] or None,
            "numero": (form.get("numero") or "").strip()[:40] or None,
            "nota": (form.get("nota") or "").strip()[:255] or None,
            "saldo": saldo,
        }

    def _tarjeta_form_datos(form):
        banco = (form.get("banco") or "").strip()[:80]
        saldo = _prestamo_decimal(form.get("saldo"))
        limite_raw = (form.get("limite") or "").strip()
        limite = _prestamo_decimal(limite_raw) if limite_raw else None
        dias = {}
        for campo in ("dia_corte", "dia_pago"):
            raw = (form.get(campo) or "").strip()
            if not raw:
                dias[campo] = None
                continue
            try:
                dias[campo] = int(raw)
            except ValueError:
                return None
            if not 1 <= dias[campo] <= 31:
                return None
        if (
            not banco
            or saldo is None
            or saldo < 0
            or (limite_raw and (limite is None or limite < 0))
        ):
            return None
        return {
            "banco": banco,
            "nombre": (form.get("nombre") or "").strip()[:120] or None,
            "numero": (form.get("numero") or "").strip()[:40] or None,
            "nota": (form.get("nota") or "").strip()[:255] or None,
            "saldo": saldo,
            "limite": limite,
            **dias,
        }

    def _dias_para_pago(dia_pago, hoy):
        """Días hasta el próximo día de pago (ajusta meses cortos)."""
        if not dia_pago:
            return None
        anio, mes = hoy.year, hoy.month
        for _ in range(2):
            ultimo = calendar.monthrange(anio, mes)[1]
            fecha = datetime(anio, mes, min(dia_pago, ultimo)).date()
            if fecha >= hoy:
                return (fecha - hoy).days
            mes += 1
            if mes > 12:
                anio, mes = anio + 1, 1
        return None

    def _tarjetas_total():
        return Decimal(
            db.session.query(func.coalesce(func.sum(TarjetaCredito.saldo), 0)).scalar()
            or 0
        )

    def _bancos_total():
        return Decimal(
            db.session.query(func.coalesce(func.sum(CuentaBancaria.saldo), 0)).scalar()
            or 0
        )

    def _balance_general():
        """Balance general: bancos + lo que me deben - lo que debo (solo admins)."""
        if not current_user_is_admin():
            return None
        try:
            cuentas = CuentaBancaria.query.count()
            bancos = _bancos_total()
            tarjetas_n = TarjetaCredito.query.count()
            tarjetas = _tarjetas_total()
            personales = Decimal(
                db.session.query(func.coalesce(func.sum(PagoPersonal.monto), 0))
                .filter(PagoPersonal.pagado_el.is_(None))
                .scalar()
                or 0
            )
            # Solo lo que falta por cobrar: total de la factura menos sus abonos
            credito = sum(
                (
                    max(Decimal("0"), Decimal(total or 0) - Decimal(pago or 0))
                    for total, pago in db.session.query(
                        FacturaContado.total, FacturaContado.pago
                    ).filter(FacturaContado.estado == "credito")
                ),
                Decimal("0"),
            )
            cobros = Decimal(
                db.session.query(func.coalesce(func.sum(CobroPersonal.saldo), 0))
                .filter(CobroPersonal.estado == "pendiente")
                .scalar()
                or 0
            )
        except SQLAlchemyError:
            db.session.rollback()
            return None
        prestamos_dash = _prestamos_dashboard()
        deudas_dash = _deudas_dashboard()
        prestamos = Decimal(prestamos_dash["pendiente"]) if prestamos_dash else Decimal("0")
        deudas = Decimal(deudas_dash["pendiente"]) if deudas_dash else Decimal("0")
        debo = deudas + tarjetas + personales
        me_deben = credito + cobros + prestamos
        activos = bancos + me_deben
        base = max(activos, debo) or Decimal("1")
        return {
            "bancos": bancos,
            "cuentas": cuentas,
            "credito": credito,
            "cobros": cobros,
            "prestamos": prestamos,
            "me_deben": me_deben,
            "debo": debo,
            "deudas": deudas,
            "tarjetas": tarjetas,
            "tarjetas_n": tarjetas_n,
            "personales": personales,
            "deudas_activas": deudas_dash["activas"] if deudas_dash else 0,
            "neto_cobrar": me_deben - debo,
            "balance": activos - debo,
            "pct_activos": float(activos / base * 100),
            "pct_debo": float(debo / base * 100),
        }

    # ===== Mi panel: agenda, próximos pagos y balance (solo admins) =====
    AGENDA_MENSAJES = {
        "created": ("Anotado en tu agenda.", False),
        "updated": ("Cambios guardados.", False),
        "deleted": ("Eliminado de tu agenda.", False),
        "done": ("Marcado como hecho.", False),
        "undone": ("Devuelto a pendientes.", False),
        "invalid": ("Revisa los datos: escribe qué es, y si pones hora, pon también la fecha.", True),
        "error": ("No se pudo guardar. Intenta de nuevo.", True),
        "gmail": ("Gmail conectado. Tus correos sin leer salen aquí abajo.", False),
    }
    DIAS_SEMANA = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")

    def _agenda_guardar(status):
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            status = "error"
        return redirect(url_for("mi_panel_calendario", status=status))

    def _agenda_datos(form):
        titulo = (form.get("titulo") or "").strip()[:160]
        fecha = _prestamo_fecha(form.get("fecha"))
        hora_raw = (form.get("hora") or "").strip()[:5]
        hora = None
        if hora_raw:
            try:
                hora = datetime.strptime(hora_raw, "%H:%M").time()
            except ValueError:
                return None
        if not titulo or fecha is False or (hora and not fecha):
            return None
        return {
            "titulo": titulo,
            "fecha": fecha,
            "hora": hora,
            "nota": (form.get("nota") or "").strip()[:255] or None,
        }

    def _agenda_item(item_id):
        return AgendaPersonal.query.filter_by(
            id=item_id, usuario_id=current_user_id()
        ).first_or_404()

    def _agenda_hora(hora):
        if not hora:
            return ""
        return f"{hora.hour % 12 or 12}:{hora.minute:02d} {'a.m.' if hora.hour < 12 else 'p.m.'}"

    def _agenda_grupos(pendientes, pagos, hoy):
        """Une citas y pagos por día: atrasado, hoy y 6 días más, después y sin fecha."""
        fin = hoy + timedelta(days=6)

        def nombre_dia(fecha):
            etiqueta = f"{DIAS_SEMANA[fecha.weekday()]} {fecha.day} {MESES_CORTOS[fecha.month - 1]}"
            dias = (fecha - hoy).days
            return {0: f"Hoy · {etiqueta}", 1: f"Mañana · {etiqueta}"}.get(dias, etiqueta)

        atrasado = {"titulo": "Atrasado", "clase": "is-late", "citas": [], "pagos": []}
        semana = [
            {
                "fecha": hoy + timedelta(days=n), "titulo": nombre_dia(hoy + timedelta(days=n)),
                "clase": "is-today" if n == 0 else "", "citas": [], "pagos": [],
            }
            for n in range(7)
        ]
        despues = {"titulo": "Más adelante", "clase": "", "citas": [], "pagos": []}
        sin_fecha = {"titulo": "Sin fecha", "clase": "", "citas": [], "pagos": []}

        def grupo(fecha):
            if fecha is None:
                return sin_fecha
            if fecha < hoy:
                return atrasado
            return semana[(fecha - hoy).days] if fecha <= fin else despues

        for item in pendientes:
            g = grupo(item.fecha)
            g["citas"].append({
                "i": item,
                "hora": _agenda_hora(item.hora),
                "dia": nombre_dia(item.fecha) if g in (atrasado, despues) else "",
            })
        for pago in pagos:
            # Los pagos lejanos ya salen en "Próximos pagos"
            if pago["fecha"] <= fin:
                grupo(pago["fecha"])["pagos"].append(pago)
        tira = [
            {
                "fecha": d["fecha"], "letra": DIAS_SEMANA[d["fecha"].weekday()][:3],
                "citas": len(d["citas"]), "pagos": len(d["pagos"]),
            }
            for d in semana
        ]
        grupos = [atrasado, *semana, despues, sin_fecha]
        # Hoy se muestra siempre, aunque esté libre
        return tira, [g for g in grupos if g["citas"] or g["pagos"] or g["clase"] == "is-today"]

    def _mi_panel_mensaje():
        return AGENDA_MENSAJES.get((request.args.get("status") or "").strip())

    @app.get("/mi-panel")
    @admin_required
    def mi_panel():
        """Entrada de Personal: el menú, con un resumen corto de cada sección."""
        hoy = _prestamo_hoy()
        fechas = [
            fecha for (fecha,) in db.session.query(AgendaPersonal.fecha).filter(
                AgendaPersonal.usuario_id == current_user_id(),
                AgendaPersonal.hecho_el.is_(None),
                AgendaPersonal.fecha <= hoy,
            )
        ]
        proximos = _proximos_pagos()
        balance = _balance_general()
        para_hoy = sum(f == hoy for f in fechas)
        atrasadas = len(fechas) - para_hoy
        calendario = [f"{para_hoy} para hoy" if para_hoy else "Nada para hoy"]
        if atrasadas:
            calendario.append(f"{atrasadas} sin hacer de días anteriores")
        finanzas = []
        if balance:
            signo = "-" if balance["balance"] < 0 else ""
            finanzas.append(f"Balance {signo}L {abs(balance['balance']):,.2f}")
        if proximos and proximos["filas"]:
            finanzas.append(f"Por pagar L {proximos['total']:,.2f} en {proximos['dias']} días")
        return render_template(
            "mi_panel.html",
            user=session["user"],
            resumen={
                "correos": ["Tus correos sin leer de Gmail"],
                "finanzas": finanzas,
                "calendario": calendario,
            },
        )

    @app.get("/mi-panel/bandeja")
    @admin_required
    def mi_panel_correos():
        return render_template(
            "mi_panel_correos.html",
            user=session["user"],
            hoy=_prestamo_hoy(),
            correos=app.extensions["estado_correos"](),
            mensaje=_mi_panel_mensaje(),
        )

    @app.get("/mi-panel/finanzas")
    @admin_required
    def mi_panel_finanzas():
        return render_template(
            "mi_panel_finanzas.html",
            user=session["user"],
            balance=_balance_general(),
            proximos_pagos=_proximos_pagos(),
        )

    @app.get("/mi-panel/calendario")
    @admin_required
    def mi_panel_calendario():
        hoy = _prestamo_hoy()
        items = AgendaPersonal.query.filter_by(usuario_id=current_user_id()).all()
        pendientes = sorted(
            (i for i in items if not i.hecho_el),
            key=lambda i: (
                i.fecha is None, i.fecha or hoy, i.hora is not None,
                i.hora or datetime.min.time(), i.id,
            ),
        )
        hechos = sorted(
            (i for i in items if i.hecho_el), key=lambda i: (i.hecho_el, i.id), reverse=True
        )[:20]
        proximos = _proximos_pagos()
        tira, grupos = _agenda_grupos(pendientes, proximos["filas"] if proximos else [], hoy)
        return render_template(
            "mi_panel_calendario.html",
            user=session["user"],
            hoy=hoy,
            tira=tira,
            grupos=grupos,
            hechos=hechos,
            mensaje=_mi_panel_mensaje(),
            abrir_nuevo=request.args.get("nuevo") == "1",
        )

    @app.post("/mi-panel/agenda")
    @admin_required
    def crear_agenda():
        datos = _agenda_datos(request.form)
        if not datos:
            return redirect(url_for("mi_panel_calendario", status="invalid", nuevo=1))
        db.session.add(AgendaPersonal(
            usuario_id=current_user_id(), creado=datetime.utcnow(), **datos
        ))
        return _agenda_guardar("created")

    @app.post("/mi-panel/agenda/<int:item_id>/edit")
    @admin_required
    def editar_agenda(item_id):
        item = _agenda_item(item_id)
        datos = _agenda_datos(request.form)
        if not datos:
            return redirect(url_for("mi_panel_calendario", status="invalid"))
        for campo, valor in datos.items():
            setattr(item, campo, valor)
        return _agenda_guardar("updated")

    @app.post("/mi-panel/agenda/<int:item_id>/hecho")
    @admin_required
    def marcar_agenda(item_id):
        item = _agenda_item(item_id)
        if request.form.get("deshacer"):
            item.hecho_el = None
            return _agenda_guardar("undone")
        item.hecho_el = item.hecho_el or _prestamo_hoy()
        return _agenda_guardar("done")

    @app.post("/mi-panel/agenda/<int:item_id>/delete")
    @admin_required
    def eliminar_agenda(item_id):
        db.session.delete(_agenda_item(item_id))
        return _agenda_guardar("deleted")

    @app.route("/bancos", methods=["GET", "POST"])
    @admin_required
    def bancos():
        if request.method == "POST":
            datos = _banco_form_datos(request.form)
            if not datos:
                return redirect(url_for("bancos", status="invalid", nuevo=1))
            try:
                ahora = datetime.utcnow()
                db.session.add(CuentaBancaria(
                    usuario_id=current_user_id(), creado=ahora, actualizado=ahora, **datos
                ))
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                return redirect(url_for("bancos", status="error"))
            return redirect(url_for("bancos", status="created"))

        cuentas = CuentaBancaria.query.order_by(
            CuentaBancaria.saldo.desc(), CuentaBancaria.id
        ).all()
        hoy = _prestamo_hoy()
        tarjetas = []
        for t in TarjetaCredito.query.order_by(
            TarjetaCredito.saldo.desc(), TarjetaCredito.id
        ).all():
            limite = t.limite or Decimal("0")
            tarjetas.append({
                "t": t,
                "disponible": (limite - (t.saldo or 0)) if limite else None,
                "uso": float(min((t.saldo or 0) / limite * 100, 100)) if limite else None,
                "dias_pago": _dias_para_pago(t.dia_pago, hoy),
            })
        por_banco = {}
        for c in cuentas:
            por_banco[c.banco] = por_banco.get(c.banco, Decimal("0")) + (c.saldo or 0)
        return render_template(
            "bancos.html",
            user=session["user"],
            cuentas=cuentas,
            total=sum((c.saldo or Decimal("0") for c in cuentas), Decimal("0")),
            por_banco=sorted(por_banco.items(), key=lambda kv: -kv[1]),
            tarjetas=tarjetas,
            total_tarjetas=sum((x["t"].saldo or Decimal("0") for x in tarjetas), Decimal("0")),
            total_limite=sum((x["t"].limite or Decimal("0") for x in tarjetas), Decimal("0")),
            mensaje=BANCO_MENSAJES.get((request.args.get("status") or "").strip()),
            abrir_nuevo=request.args.get("nuevo") == "1",
            abrir_tarjeta=request.args.get("tarjeta") == "1",
            hn_offset=timedelta(hours=6),
        )

    @app.post("/bancos/<int:cuenta_id>/saldo")
    @admin_required
    def actualizar_saldo_banco(cuenta_id):
        cuenta = CuentaBancaria.query.get_or_404(cuenta_id)
        saldo = _prestamo_decimal(request.form.get("saldo"))
        if saldo is None:
            return redirect(url_for("bancos", status="invalid"))
        try:
            cuenta.saldo = saldo
            cuenta.actualizado = datetime.utcnow()
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="saldo"))

    @app.post("/bancos/<int:cuenta_id>/edit")
    @admin_required
    def editar_banco(cuenta_id):
        cuenta = CuentaBancaria.query.get_or_404(cuenta_id)
        datos = _banco_form_datos(request.form)
        if not datos:
            return redirect(url_for("bancos", status="invalid"))
        try:
            if datos["saldo"] != cuenta.saldo:
                cuenta.actualizado = datetime.utcnow()
            for campo, valor in datos.items():
                setattr(cuenta, campo, valor)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="updated"))

    @app.post("/bancos/<int:cuenta_id>/delete")
    @admin_required
    def eliminar_banco(cuenta_id):
        cuenta = CuentaBancaria.query.get_or_404(cuenta_id)
        try:
            db.session.delete(cuenta)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="deleted"))

    @app.post("/bancos/tarjetas")
    @admin_required
    def crear_tarjeta():
        datos = _tarjeta_form_datos(request.form)
        if not datos:
            return redirect(url_for("bancos", status="card_invalid", tarjeta=1))
        try:
            ahora = datetime.utcnow()
            db.session.add(TarjetaCredito(
                usuario_id=current_user_id(), creado=ahora, actualizado=ahora, **datos
            ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="card_created", _anchor="tarjetas"))

    @app.post("/bancos/tarjetas/<int:tarjeta_id>/saldo")
    @admin_required
    def actualizar_saldo_tarjeta(tarjeta_id):
        tarjeta = TarjetaCredito.query.get_or_404(tarjeta_id)
        saldo = _prestamo_decimal(request.form.get("saldo"))
        if saldo is None or saldo < 0:
            return redirect(url_for("bancos", status="card_invalid"))
        try:
            tarjeta.saldo = saldo
            tarjeta.actualizado = datetime.utcnow()
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="saldo", _anchor="tarjetas"))

    @app.post("/bancos/tarjetas/<int:tarjeta_id>/edit")
    @admin_required
    def editar_tarjeta(tarjeta_id):
        tarjeta = TarjetaCredito.query.get_or_404(tarjeta_id)
        datos = _tarjeta_form_datos(request.form)
        if not datos:
            return redirect(url_for("bancos", status="card_invalid"))
        try:
            if datos["saldo"] != tarjeta.saldo:
                tarjeta.actualizado = datetime.utcnow()
            for campo, valor in datos.items():
                setattr(tarjeta, campo, valor)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="card_updated", _anchor="tarjetas"))

    @app.post("/bancos/tarjetas/<int:tarjeta_id>/delete")
    @admin_required
    def eliminar_tarjeta(tarjeta_id):
        tarjeta = TarjetaCredito.query.get_or_404(tarjeta_id)
        try:
            db.session.delete(tarjeta)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(url_for("bancos", status="error"))
        return redirect(url_for("bancos", status="card_deleted"))

    @app.get("/receipts/<path:filename>")
    def receipt_file(filename):
        if not session.get("user"):
            return redirect(url_for("login"))
        folder = app.config.get("RECEIPT_PDF_FOLDER")
        if not folder or not os.path.isdir(folder):
            abort(404)
        return send_from_directory(folder, filename, as_attachment=False)

    def _redirect_despues_de_cobro(recibo=None, estado=None):
        """Vuelve a la pantalla desde donde se cobro (ficha del cliente o facturas a credito)."""
        destino = (request.form.get("next") or "").strip()
        if not re.fullmatch(r"/clientes/\d+", destino):
            destino = None
        params = {}
        if recibo:
            params["recibo"] = recibo
        if destino:
            if estado:
                params["pago"] = estado
            query = urllib.parse.urlencode(params)
            return redirect(destino + (f"?{query}" if query else "") + "#facturas-pendientes")
        return redirect(url_for("facturas_credito", **params))

    @app.post("/facturas/credito/<int:factura_id>/cobrar")
    def cobrar_factura_credito(factura_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            factura = FacturaContado.query.get_or_404(factura_id)
        except SQLAlchemyError:
            db.session.rollback()
            return _redirect_despues_de_cobro(estado="error")
        if factura.estado != "credito":
            return _redirect_despues_de_cobro(estado="ya_pagada")

        recibo_filename = None
        try:
            usuario = User.query.filter_by(username=session["user"]).first()
            cobrador = usuario
            usuario_id = usuario.id if usuario else None
            saldo = (factura.total or Decimal("0")) - (factura.pago or Decimal("0"))
            if saldo > 0:
                abono = AbonoFactura(
                    factura_id=factura.id,
                    usuario_id=usuario_id,
                    monto=saldo,
                    fecha=datetime.utcnow(),
                )
                db.session.add(abono)
                db.session.flush()
            factura.estado = "pagada"
            factura.pago = factura.total
            factura.cambio = Decimal("0")
            db.session.commit()
            if saldo > 0:
                try:
                    settings = get_business_settings()
                    cliente = (
                        Cliente.query.get(factura.cliente_id)
                        if factura.cliente_id
                        else None
                    )
                    recibo_filename = generate_receipt_pdf(
                        settings,
                        factura,
                        cliente,
                        cobrador,
                        saldo,
                        Decimal("0"),
                        abono.id,
                    )
                except Exception:
                    app.logger.exception("No se pudo generar recibo de cobro.")
        except SQLAlchemyError:
            db.session.rollback()
            return _redirect_despues_de_cobro(estado="error")
        return _redirect_despues_de_cobro(recibo=recibo_filename, estado="ok")

    @app.post("/facturas/credito/<int:factura_id>/abonos")
    def registrar_abono_factura(factura_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        try:
            monto_raw = request.form.get("monto", "0").strip()
            monto = Decimal(monto_raw)
        except Exception:
            return _redirect_despues_de_cobro(estado="monto_invalido")
        if monto <= 0:
            return _redirect_despues_de_cobro(estado="monto_invalido")

        factura = FacturaContado.query.get_or_404(factura_id)
        if factura.estado != "credito":
            return _redirect_despues_de_cobro(estado="ya_pagada")

        pago_actual = factura.pago or Decimal("0")
        saldo = (factura.total or Decimal("0")) - pago_actual
        if monto > saldo:
            return _redirect_despues_de_cobro(estado="monto_mayor")

        recibo_filename = None
        try:
            usuario = User.query.filter_by(username=session["user"]).first()
            cobrador = usuario
            usuario_id = usuario.id if usuario else None
            abono = AbonoFactura(
                factura_id=factura.id,
                usuario_id=usuario_id,
                monto=monto,
                fecha=datetime.utcnow(),
            )
            db.session.add(abono)
            db.session.flush()
            factura.pago = pago_actual + monto
            nuevo_saldo = saldo - monto
            if nuevo_saldo <= 0:
                factura.estado = "pagada"
                factura.cambio = Decimal("0")
            db.session.commit()
            try:
                settings = get_business_settings()
                cliente = (
                    Cliente.query.get(factura.cliente_id)
                    if factura.cliente_id
                    else None
                )
                recibo_filename = generate_receipt_pdf(
                    settings,
                    factura,
                    cliente,
                    cobrador,
                    monto,
                    max(Decimal("0"), nuevo_saldo),
                    abono.id,
                )
            except Exception:
                app.logger.exception("No se pudo generar recibo de abono.")
        except SQLAlchemyError:
            db.session.rollback()
            return _redirect_despues_de_cobro(estado="error")
        return _redirect_despues_de_cobro(recibo=recibo_filename, estado="ok")

    @app.get("/facturas/historial")
    @admin_required
    def facturas_historial():
        try:
            facturas_contado = FacturaContado.query.order_by(
                FacturaContado.fecha.desc()
            ).all()
        except SQLAlchemyError:
            db.session.rollback()
            facturas_contado = []
        detalles_historial_map = {}
        productos_historial_map = {}
        if facturas_contado:
            try:
                factura_ids = [factura.id for factura in facturas_contado]
                detalles_historial = (
                    DetalleFacturaContado.query
                    .filter(DetalleFacturaContado.factura_id.in_(factura_ids))
                    .order_by(DetalleFacturaContado.id.asc())
                    .all()
                )
                producto_ids = list(
                    {
                        detalle.producto_id
                        for detalle in detalles_historial
                        if detalle.producto_id
                    }
                )
                if producto_ids:
                    productos_historial_map = {
                        producto.id: producto
                        for producto in Producto.query.filter(
                            Producto.id.in_(producto_ids)
                        ).all()
                    }
                for detalle in detalles_historial:
                    detalles_historial_map.setdefault(
                        detalle.factura_id, []
                    ).append(detalle)
            except SQLAlchemyError:
                db.session.rollback()
                detalles_historial_map = {}
                productos_historial_map = {}
        vendedores_map = build_user_name_map(
            [factura.usuario_id for factura in facturas_contado if factura.usuario_id]
        )
        facturas = []
        clientes = Cliente.query.all()
        clientes_map = {cliente.id: cliente.nombre for cliente in clientes}
        for factura in facturas_contado:
            fecha_label = factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-"
            total = factura.total or Decimal("0")
            pagado_raw = factura.pago or Decimal("0")
            abonado = min(total, pagado_raw)
            saldo = max(Decimal("0"), total - abonado)
            items = []
            for detalle in detalles_historial_map.get(factura.id, []):
                producto = productos_historial_map.get(detalle.producto_id)
                items.append(
                    {
                        "codigo": producto.codigo if producto else "-",
                        "nombre": producto.nombre if producto else "Producto no disponible",
                        "cantidad": detalle.cantidad or 0,
                        "precio_unitario": detalle.precio_unitario or Decimal("0"),
                        "descuento": detalle.descuento or Decimal("0"),
                        "subtotal": detalle.subtotal or Decimal("0"),
                    }
                )
            if factura.estado == "credito":
                estado_label = "credito"
            elif factura.estado == "pagada":
                estado_label = "pagada"
            elif factura.estado == "anulada":
                estado_label = "anulada"
            else:
                estado_label = "contado"
            facturas.append(
                {
                    "id": factura.id,
                    "tipo": "credito" if estado_label == "credito" else "contado",
                    "numero_factura": factura.numero_factura,
                    "cliente_id": factura.cliente_id,
                    "cliente": clientes_map.get(factura.cliente_id, "Cliente no disponible"),
                    "fecha": factura.fecha,
                    "fecha_label": fecha_label,
                    "subtotal": factura.subtotal or Decimal("0"),
                    "descuento": factura.descuento or Decimal("0"),
                    "isv": factura.isv or Decimal("0"),
                    "total": total,
                    "abonado": abonado,
                    "saldo": saldo,
                    "items": items,
                    "estado_label": estado_label.upper(),
                    "pdf_filename": factura.pdf_filename,
                    "vendedor": vendedores_map.get(factura.usuario_id, "General"),
                }
            )
        facturas.sort(
            key=lambda item: item.get("fecha") or datetime.min,
            reverse=True,
        )
        return render_template(
            "facturas_historial.html",
            user=session["user"],
            facturas=facturas,
            clientes_map=clientes_map,
        )

    @app.get("/facturas/<int:factura_id>/detalle")
    @admin_required
    def factura_detalle(factura_id):
        factura = FacturaContado.query.get_or_404(factura_id)
        ultima_factura_id = (
            db.session.query(FacturaContado.id)
            .order_by(FacturaContado.id.desc())
            .limit(1)
            .scalar()
        )
        cliente = Cliente.query.get(factura.cliente_id) if factura.cliente_id else None
        vendedor = User.query.get(factura.usuario_id) if factura.usuario_id else None
        detalles = (DetalleFacturaContado.query.filter_by(factura_id=factura.id)
            .order_by(DetalleFacturaContado.id.asc()).all())
        producto_ids = [detalle.producto_id for detalle in detalles if detalle.producto_id]
        productos = {producto.id: producto for producto in
            Producto.query.filter(Producto.id.in_(producto_ids)).all()} if producto_ids else {}
        items = []
        unidades = 0
        total_productos = Decimal("0")
        for detalle in detalles:
            producto = productos.get(detalle.producto_id)
            subtotal_linea = detalle.subtotal or Decimal("0")
            cantidad = detalle.cantidad or 0
            unidades += cantidad
            total_productos += subtotal_linea
            items.append({
                "codigo": producto.codigo if producto else "-",
                "nombre": producto.nombre if producto else "Producto no disponible",
                "cantidad": cantidad,
                "precio_unitario": detalle.precio_unitario or Decimal("0"),
                "descuento": detalle.descuento or Decimal("0"),
                "subtotal": subtotal_linea,
                "participacion": 0,
            })
        for item in items:
            item["participacion"] = (float(item["subtotal"] / total_productos * 100)
                if total_productos > 0 else 0)
        items_analisis = sorted(items, key=lambda item: item["subtotal"], reverse=True)[:6]
        total = factura.total or Decimal("0")
        pagado = min(total, factura.pago or Decimal("0"))
        saldo = max(Decimal("0"), total - pagado)
        porcentaje_pagado = float(pagado / total * 100) if total > 0 else 0
        estado = (factura.estado or "contado").upper()
        abonos_db = (AbonoFactura.query.filter_by(factura_id=factura.id)
            .order_by(AbonoFactura.fecha.asc(), AbonoFactura.id.asc()).all())
        usuarios_abono = build_user_name_map([abono.usuario_id for abono in abonos_db if abono.usuario_id])
        receipts_folder = app.config.get("RECEIPT_PDF_FOLDER")
        abonos = []
        for abono in abonos_db:
            recibo_filename = build_receipt_pdf_filename(factura.numero_factura, abono.id)
            recibo_disponible = bool(receipts_folder and os.path.isfile(os.path.join(receipts_folder, recibo_filename)))
            abonos.append({
                "id": abono.id,
                "fecha": abono.fecha,
                "monto": abono.monto or Decimal("0"),
                "usuario": usuarios_abono.get(abono.usuario_id, "General") or "General",
                "recibo_url": url_for("receipt_file", filename=recibo_filename) if recibo_disponible else None,
            })
        vendedor_nombre = ((vendedor.nombre_completo or vendedor.username)
            if vendedor else "General") or "General"
        return render_template(
            "factura_detalle.html", user=session["user"], factura=factura,
            cliente=cliente, vendedor=vendedor_nombre, items=items,
            items_analisis=items_analisis, unidades=unidades, total=total,
            pagado=pagado, saldo=saldo, porcentaje_pagado=porcentaje_pagado,
            estado=estado, abonos=abonos,
            puede_eliminar=factura.id == ultima_factura_id,
        )

    @app.post("/facturas/<int:factura_id>/delete")
    @admin_required
    def eliminar_factura(factura_id):
        factura = FacturaContado.query.get_or_404(factura_id)
        ultima_factura_id = (
            db.session.query(FacturaContado.id)
            .order_by(FacturaContado.id.desc())
            .limit(1)
            .scalar()
        )
        if factura.id != ultima_factura_id:
            return redirect(
                url_for("factura_detalle", factura_id=factura.id, delete_error="ultima")
            )

        if AbonoFactura.query.filter_by(factura_id=factura.id).first():
            return redirect(
                url_for("factura_detalle", factura_id=factura.id, delete_error="abonos")
            )

        numero_factura = factura.numero_factura
        pdf_filename = os.path.basename(factura.pdf_filename or "")
        try:
            DetalleFacturaContado.query.filter_by(
                factura_id=factura.id
            ).delete(synchronize_session=False)
            db.session.delete(factura)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return redirect(
                url_for("factura_detalle", factura_id=factura.id, delete_error="database")
            )

        if pdf_filename:
            pdf_path = os.path.join(app.config["INVOICE_PDF_FOLDER"], pdf_filename)
            try:
                if os.path.isfile(pdf_path):
                    os.remove(pdf_path)
            except OSError:
                app.logger.warning("No se pudo eliminar el PDF de la factura %s.", numero_factura)

        return redirect(
            url_for("facturas_historial", deleted=numero_factura)
        )

    @app.get("/clientes/<int:cliente_id>")
    @login_required
    def cliente_detalle(cliente_id):
        cliente = Cliente.query.get_or_404(cliente_id)
        hoy = datetime.now()
        desde_12m = hoy - timedelta(days=365)

        facturas_pendientes = []
        cobros_pendientes = []
        top_productos = []
        ultimas_facturas = []
        total_12m = Decimal("0")
        facturas_12m = 0
        ultima_compra = None
        try:
            for factura in (
                FacturaContado.query.filter_by(cliente_id=cliente.id, estado="credito")
                .order_by(FacturaContado.fecha.asc())
                .all()
            ):
                total = factura.total or Decimal("0")
                abonado = factura.pago or Decimal("0")
                saldo = max(total - abonado, Decimal("0"))
                if saldo <= 0:
                    continue
                dias = (hoy - factura.fecha).days if factura.fecha else None
                facturas_pendientes.append(
                    {
                        "id": factura.id,
                        "numero": factura.numero_factura,
                        "fecha": factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-",
                        "dias": dias,
                        "total": total,
                        "abonado": abonado,
                        "saldo": saldo,
                        "vendedor_id": factura.usuario_id,
                        "pdf_url": (
                            url_for("static", filename=f"invoices/{factura.pdf_filename}")
                            if factura.pdf_filename
                            else None
                        ),
                    }
                )

            for cobro in (
                CobroPersonal.query.filter_by(cliente_id=cliente.id, estado="pendiente")
                .order_by(CobroPersonal.fecha.asc())
                .all()
            ):
                saldo = cobro.saldo or Decimal("0")
                if saldo <= 0:
                    continue
                cobros_pendientes.append(
                    {
                        "id": cobro.id,
                        "numero": cobro.numero_cobro,
                        "concepto": cobro.concepto,
                        "fecha": cobro.fecha.strftime("%d/%m/%Y") if cobro.fecha else "-",
                        "vence": (
                            cobro.fecha_vencimiento.strftime("%d/%m/%Y")
                            if cobro.fecha_vencimiento
                            else None
                        ),
                        "vencido": bool(
                            cobro.fecha_vencimiento and cobro.fecha_vencimiento < hoy.date()
                        ),
                        "total": cobro.total or Decimal("0"),
                        "saldo": saldo,
                    }
                )

            stats = (
                db.session.query(
                    func.count(FacturaContado.id),
                    func.coalesce(func.sum(FacturaContado.total), 0),
                )
                .filter(FacturaContado.cliente_id == cliente.id)
                .filter(FacturaContado.estado != "anulada")
                .filter(FacturaContado.fecha >= desde_12m)
                .first()
            )
            facturas_12m = int(stats[0] or 0) if stats else 0
            total_12m = (stats[1] or Decimal("0")) if stats else Decimal("0")
            ultima_compra = (
                db.session.query(func.max(FacturaContado.fecha))
                .filter(FacturaContado.cliente_id == cliente.id)
                .filter(FacturaContado.estado != "anulada")
                .scalar()
            )
            top_productos = query_productos_por_cliente(
                cliente.id, desde_12m, hoy + timedelta(days=1)
            )[:5]
            ultimas_facturas = [
                {
                    "numero": factura.numero_factura,
                    "fecha": factura.fecha.strftime("%d/%m/%Y") if factura.fecha else "-",
                    "total": factura.total or Decimal("0"),
                    "estado": factura.estado,
                    "pdf_url": (
                        url_for("static", filename=f"invoices/{factura.pdf_filename}")
                        if factura.pdf_filename
                        else None
                    ),
                }
                for factura in (
                    FacturaContado.query.filter_by(cliente_id=cliente.id)
                    .filter(FacturaContado.estado != "anulada")
                    .order_by(FacturaContado.fecha.desc())
                    .limit(5)
                    .all()
                )
            ]
        except SQLAlchemyError:
            db.session.rollback()

        saldo_credito = sum((f["saldo"] for f in facturas_pendientes), Decimal("0"))
        saldo_cobros = sum((c["saldo"] for c in cobros_pendientes), Decimal("0"))
        recibo_url = None
        recibo_filename = (request.args.get("recibo") or "").strip()
        if recibo_filename and "/" not in recibo_filename:
            recibo_url = url_for("receipt_file", filename=recibo_filename)
        pago_estado = (request.args.get("pago") or "").strip()
        max_producto = max((p["total"] for p in top_productos), default=0) or 1
        return render_template(
            "cliente_detalle.html",
            user=session["user"],
            cliente=cliente,
            recibo_url=recibo_url,
            pago_estado=pago_estado,
            facturas_pendientes=facturas_pendientes,
            cobros_pendientes=cobros_pendientes,
            saldo_credito=saldo_credito,
            saldo_cobros=saldo_cobros,
            saldo_total=saldo_credito + saldo_cobros,
            top_productos=top_productos,
            max_producto=max_producto,
            ultimas_facturas=ultimas_facturas,
            total_12m=total_12m,
            facturas_12m=facturas_12m,
            ultima_compra=ultima_compra.strftime("%d/%m/%Y") if ultima_compra else None,
            dias_sin_comprar=(hoy - ultima_compra).days if ultima_compra else None,
            telefono_whatsapp=(
                ("504" + re.sub(r"\D", "", cliente.telefono or ""))
                if len(re.sub(r"\D", "", cliente.telefono or "")) == 8
                else re.sub(r"\D", "", cliente.telefono or "")
            ),
        )

    @app.route("/clientes/<int:cliente_id>/edit", methods=["GET", "POST"])
    def editar_cliente(cliente_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        cliente = Cliente.query.get_or_404(cliente_id)
        error = None

        if request.method == "POST":
            nombre = request.form.get("nombre", "").strip()
            ruc_dni = request.form.get("ruc_dni", "").strip() or None
            direccion = request.form.get("direccion", "").strip() or None
            telefono = request.form.get("telefono", "").strip() or None
            email = request.form.get("email", "").strip() or None

            if not nombre:
                error = "El nombre del cliente es obligatorio."
            else:
                try:
                    cliente.nombre = nombre
                    cliente.ruc_dni = ruc_dni
                    cliente.direccion = direccion
                    cliente.telefono = telefono
                    cliente.email = email
                    db.session.commit()
                    return redirect(url_for("clientes"))
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo actualizar el cliente."

        return render_template(
            "cliente_form.html",
            user=session["user"],
            cliente=cliente,
            error=error,
        )

    @app.post("/clientes/<int:cliente_id>/delete")
    def eliminar_cliente(cliente_id):
        if not session.get("user"):
            return redirect(url_for("login"))

        cliente = Cliente.query.get_or_404(cliente_id)
        try:
            db.session.delete(cliente)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("clientes"))

    @app.route("/productos/<int:producto_id>/edit", methods=["GET", "POST"])
    @admin_required
    def editar_producto(producto_id):
        producto = Producto.query.get_or_404(producto_id)
        categorias_list = Categoria.query.filter_by(activo=True).order_by(
            Categoria.nombre.asc()
        ).all()
        error = None

        if request.method == "POST":
            codigo = request.form.get("codigo", "").strip()
            nombre = request.form.get("nombre", "").strip()
            categoria = request.form.get("categoria", "").strip()
            precio = request.form.get("precio", "").strip()
            stock = request.form.get("stock", "").strip()
            descripcion = request.form.get("descripcion", "").strip() or None
            activo = request.form.get("activo") == "on"
            isv_aplica = request.form.get("isv_aplica") == "on"
            foto_file = request.files.get("foto")

            if not codigo or not nombre or not categoria or not precio:
                error = "Completa codigo, nombre, categoria y precio."
            else:
                try:
                    producto.codigo = codigo
                    producto.nombre = nombre
                    producto.categoria = categoria
                    producto.precio = precio
                    producto.stock = stock or 0
                    producto.descripcion = descripcion
                    producto.activo = activo
                    producto.isv_aplica = isv_aplica
                    if foto_file and foto_file.filename:
                        foto_filename = save_product_image(foto_file)
                        if producto.foto:
                            old_path = os.path.join(
                                app.config["PRODUCT_UPLOAD_FOLDER"], producto.foto
                            )
                            if os.path.exists(old_path):
                                os.remove(old_path)
                        producto.foto = foto_filename
                    db.session.commit()
                    return redirect(url_for("productos"))
                except ValueError as exc:
                    error = str(exc)
                except SQLAlchemyError:
                    db.session.rollback()
                    error = "No se pudo actualizar el producto."

        return render_template(
            "producto_form.html",
            user=session["user"],
            producto=producto,
            categorias=categorias_list,
            error=error,
        )

    @app.post("/productos/<int:producto_id>/delete")
    @admin_required
    def eliminar_producto(producto_id):
        producto = Producto.query.get_or_404(producto_id)
        try:
            producto.activo = False
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("productos"))

    @app.post("/categorias")
    @admin_required
    def crear_categoria():
        nombre = request.form.get("nombre", "").strip()
        if not nombre:
            return redirect(url_for("productos"))

        try:
            categoria = Categoria(nombre=nombre, activo=True)
            db.session.add(categoria)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("productos"))

    @app.post("/categorias/<int:categoria_id>/delete")
    @admin_required
    def eliminar_categoria(categoria_id):
        categoria = Categoria.query.get_or_404(categoria_id)
        try:
            categoria.activo = False
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        return redirect(url_for("productos"))

    @app.post("/facturas")
    def crear_factura():
        if not session.get("user"):
            return jsonify({"error": "No autorizado."}), 401
        if current_user_role() != "admin":
            return jsonify({"error": "Solo administradores pueden facturar."}), 403

        data = request.get_json(silent=True) or {}
        tipo = (data.get("tipo") or "").strip().lower()
        cliente_id = data.get("cliente_id") or None
        cliente_nombre = (data.get("cliente_nombre") or "").strip()
        rtn = (data.get("rtn") or "").strip() or None
        pago_raw = data.get("pago", 0)
        fecha_raw = (data.get("fecha") or "").strip()
        items = data.get("items") or []
        pedido_id = data.get("pedido_id")

        if tipo not in {"contado", "credito"}:
            return jsonify({"error": "Tipo de factura invalido."}), 400
        if not items:
            return jsonify({"error": "No hay productos en la factura."}), 400

        try:
            pago = Decimal(str(pago_raw))
        except Exception:
            return jsonify({"error": "Pago invalido."}), 400
        if fecha_raw:
            try:
                fecha_factura = datetime.strptime(fecha_raw, "%Y-%m-%d")
            except ValueError:
                return jsonify({"error": "Fecha invalida."}), 400
        else:
            fecha_factura = datetime.utcnow()

        producto_ids = []
        parsed_items = []
        for item in items:
            try:
                producto_id = int(item.get("producto_id"))
                cantidad = int(item.get("cantidad"))
                descuento = Decimal(str(item.get("descuento", 0) or 0))
            except (TypeError, ValueError):
                return jsonify({"error": "Producto o cantidad invalida."}), 400
            if cantidad <= 0:
                return jsonify({"error": "Cantidad invalida."}), 400
            if descuento < 0:
                return jsonify({"error": "Descuento invalido."}), 400
            producto_ids.append(producto_id)
            parsed_items.append((producto_id, cantidad, descuento))

        productos = Producto.query.filter(Producto.id.in_(producto_ids)).all()
        productos_map = {producto.id: producto for producto in productos}
        if len(productos_map) != len(set(producto_ids)):
            return jsonify({"error": "Producto no encontrado."}), 400

        subtotal = Decimal("0")
        isv = Decimal("0")
        descuento_total = Decimal("0")
        detalles = []
        for producto_id, cantidad, descuento in parsed_items:
            producto = productos_map[producto_id]
            precio = Decimal(str(producto.precio))
            linea_bruta = precio * Decimal(cantidad)
            descuento_unit = min(descuento, precio)
            descuento_aplicado = descuento_unit * Decimal(cantidad)
            linea_neta = max(Decimal("0"), (precio - descuento_unit) * Decimal(cantidad))
            subtotal += linea_bruta
            descuento_total += descuento_aplicado
            if producto.isv_aplica:
                isv += linea_neta * Decimal("0.15")
            detalles.append((producto, cantidad, precio, linea_neta, descuento_unit))

        total = max(Decimal("0"), subtotal - descuento_total) + isv
        if pago < 0:
            return jsonify({"error": "Pago invalido."}), 400
        if tipo == "contado" and pago < total:
            return jsonify({"error": "Pago insuficiente para contado."}), 400

        usuario = User.query.filter_by(username=session["user"]).first()
        usuario_id = usuario.id if usuario else None
        vendedor_factura = usuario
        vendedor_factura_id = usuario_id
        try:
            numero_factura = generate_invoice_number()
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        try:
            cliente = resolve_facturacion_cliente(cliente_id, cliente_nombre, rtn)
            cliente_id = cliente.id if cliente else None
            pedido = None
            if pedido_id:
                try:
                    pedido_ref = int(pedido_id)
                except (TypeError, ValueError):
                    pedido_ref = None
                if pedido_ref:
                    pedido = Pedido.query.get(pedido_ref)
                    if pedido and pedido.usuario_id:
                        vendedor_factura_id = pedido.usuario_id
                        vendedor_factura = User.query.get(pedido.usuario_id)
            if tipo == "contado":
                cambio = pago - total
                factura = FacturaContado(
                    numero_factura=numero_factura,
                    cliente_id=cliente_id,
                    usuario_id=vendedor_factura_id,
                    rtn=rtn,
                    fecha=fecha_factura,
                    subtotal=subtotal,
                    isv=isv,
                    descuento=descuento_total,
                    total=total,
                    pago=pago,
                    cambio=cambio,
                    estado="contado",
                )
                db.session.add(factura)
                db.session.flush()
                for producto, cantidad, precio, linea, descuento_unit in detalles:
                    db.session.add(
                        DetalleFacturaContado(
                            factura_id=factura.id,
                            producto_id=producto.id,
                            cantidad=cantidad,
                            precio_unitario=precio,
                            subtotal=linea,
                            descuento=descuento_unit,
                            isv_aplica=producto.isv_aplica,
                        )
                    )
            else:
                factura = FacturaContado(
                    numero_factura=numero_factura,
                    cliente_id=cliente_id,
                    usuario_id=vendedor_factura_id,
                    rtn=rtn,
                    fecha=fecha_factura,
                    subtotal=subtotal,
                    isv=isv,
                    descuento=descuento_total,
                    total=total,
                    pago=pago,
                    cambio=Decimal("0"),
                    estado="credito",
                )
                db.session.add(factura)
                db.session.flush()
                for producto, cantidad, precio, linea, descuento_unit in detalles:
                    db.session.add(
                        DetalleFacturaContado(
                            factura_id=factura.id,
                            producto_id=producto.id,
                            cantidad=cantidad,
                            precio_unitario=precio,
                            subtotal=linea,
                            descuento=descuento_unit,
                            isv_aplica=producto.isv_aplica,
                        )
                    )
            if pedido:
                pedido.estado = "facturado"
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"error": str(exc)}), 400
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "No se pudo guardar la factura."}), 500

        pdf_url = None
        try:
            settings = get_business_settings()
            cliente = Cliente.query.get(cliente_id) if cliente_id else None
            detalles_pdf = [
                {
                    "producto": producto,
                    "cantidad": cantidad,
                    "precio": float(precio),
                    "subtotal": float(linea),
                    "descuento": float(descuento_unit),
                    "isv_aplica": producto.isv_aplica,
                }
                for producto, cantidad, precio, linea, descuento_unit in detalles
            ]
            random_token = uuid4().hex[:16]
            pdf_filename = build_invoice_pdf_filename(numero_factura, token=random_token)
            pdf_path = os.path.join(app.config["INVOICE_PDF_FOLDER"], pdf_filename)
            create_invoice_pdf(
                pdf_path,
                settings,
                factura,
                detalles_pdf,
                tipo,
                cliente,
                usuario,
                vendedor_factura,
            )
            factura.pdf_filename = pdf_filename
            db.session.commit()
            pdf_url = url_for("static", filename=f"invoices/{pdf_filename}")
        except Exception:
            app.logger.exception("No se pudo generar el PDF de la factura.")

        return jsonify(
            {
                "numero_factura": numero_factura,
                "total": float(total),
                "tipo": tipo,
                "pdf_url": pdf_url,
            }
        )

    @app.post("/api/chat")
    def chat_api():
        try:
            if not session.get("user"):
                return jsonify({"error": "No autorizado."}), 401
            payload = request.get_json(silent=True) or {}
            message = (payload.get("message") or "").strip()
            if not message:
                return jsonify({"error": "Mensaje vacio."}), 400

            if reject_if_mutation_request(message):
                return jsonify(
                    {
                        "reply": "Solo puedo hacer consultas. Si quieres modificar datos, hazlo desde los modulos del sistema."
                    }
                )

            username = session.get("user")
            chat_session = get_or_create_chat_session(username)
            store_chat_message(chat_session.id, "user", message)

            request_id = uuid4().hex
            intent = detect_intent(message)
            query_hint = extract_query(message)
            db_summary = ""
            if intent:
                try:
                    if intent == "clientes":
                        rows = fetch_clients(limit=20, q=query_hint)
                    elif intent == "productos":
                        rows = fetch_products(limit=20, q=query_hint)
                    else:
                        rows = fetch_invoices(limit=20)
                    db_summary = build_db_summary(intent, rows)
                except Exception as exc:
                    app.logger.error("DB query failed request_id=%s error=%s", request_id, exc)
                    db_summary = "No se pudo consultar la base de datos."

            if db_summary == "No se pudo consultar la base de datos.":
                store_chat_message(chat_session.id, "assistant", db_summary)
                return jsonify({"reply": db_summary})

            if intent and db_summary:
                reply = (
                    f"{db_summary}\n\nTotal mostrado: {min(len(db_summary.splitlines()) - 1, 20)}"
                    if db_summary != "No se encontraron resultados."
                    else db_summary
                )
                store_chat_message(chat_session.id, "assistant", reply)
                return jsonify({"reply": reply})

            messages = build_llm_messages(chat_session.id, message)
            if db_summary:
                messages.insert(
                    1,
                    {
                        "role": "system",
                        "content": f"Datos relevantes de la base de datos:\n{db_summary}",
                    },
                )

            llm_response, llm_error = call_llm(messages, request_id=request_id)
            if llm_error:
                store_chat_message(chat_session.id, "assistant", llm_error)
                maybe_update_summary(chat_session.id)
                return jsonify(
                    {
                        "reply": "El asistente no esta disponible temporalmente. Intenta de nuevo."
                    }
                )

            reply = None
            if llm_response:
                reply = extract_response_text_and_calls(llm_response).get("text")
            if not reply:
                reply = "No pude generar respuesta. Intenta reformular tu pregunta."

            store_chat_message(chat_session.id, "assistant", reply)
            maybe_update_summary(chat_session.id)
            return jsonify({"reply": reply})
        except Exception as exc:
            app.logger.exception("Chat error")
            return jsonify({"error": f"No se pudo procesar la consulta: {exc}"}), 500

    seguridad_correo.registrar(app)

    @app.get("/health")
    def health_check():
        return jsonify({"status": "ok"})

    @app.cli.command("init-db")
    def init_db():
        db.create_all()
        click.echo("Tablas creadas o verificadas.")

    @app.cli.command("create-admin")
    @click.option("--username", default="admin", show_default=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin(username, password):
        user = User.query.filter_by(username=username).first()
        if user:
            click.echo("El usuario ya existe.")
            return

        user = User(
            username=username,
            password=generate_password_hash(password),
            nombre_completo="Administrador Invagro",
            email="admin@invagro.com",
            rol="admin",
            activo=True,
        )
        db.session.add(user)
        db.session.commit()
        click.echo("Usuario admin creado.")

    return app


if __name__ == "__main__":
    app = create_app()
    if app.config.get("FLASK_ENV") == "development":
        app.run()
