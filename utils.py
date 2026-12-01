import functools
import math
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from flask import abort, current_app, flash, g, redirect, request, session, url_for
from markupsafe import Markup


def _zona():
    return timezone(timedelta(hours=current_app.config.get("UTC_OFFSET_HORAS", -4)))


def ahora():
    return datetime.now(_zona()).strftime("%Y-%m-%d %H:%M:%S")


def hoy():
    return datetime.now(_zona()).strftime("%Y-%m-%d")


def sumar_dias(fecha_iso, dias):
    d = datetime.strptime(fecha_iso[:10], "%Y-%m-%d").date()
    return (d + timedelta(days=int(dias))).isoformat()


def to_float(valor, defecto=0.0):
    if valor is None:
        return defecto
    s = str(valor).strip().replace(" ", "")
    if not s:
        return defecto
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return defecto


def parse_decimal_input(valor, campo="El importe", defecto=None):
    texto = "" if valor is None else str(valor).strip()
    if not texto:
        if defecto is not None:
            return defecto
        raise ValueError(f"{campo} es obligatorio.")
    if not re.fullmatch(r"(?:\d+(?:[.,]\d{0,2})?|[.,]\d{1,2})", texto):
        raise ValueError(f"{campo} debe ser numérico, sin letras y con máximo 2 decimales.")
    numero = float(texto.replace(",", "."))
    if not math.isfinite(numero):
        raise ValueError(f"{campo} está fuera del rango permitido.")
    return numero


def to_int(valor, defecto=0):
    try:
        return int(float(str(valor).strip()))
    except (ValueError, TypeError):
        return defecto


def fmt_num(v, dec=2):
    try:
        s = f"{float(v):,.{dec}f}"
    except (ValueError, TypeError):
        s = f"{0:,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_qty(v):
    try:
        v = float(v)
    except (ValueError, TypeError):
        return "0"
    return fmt_num(v, 0) if abs(v - round(v)) < 1e-9 else fmt_num(v, 3).rstrip("0").rstrip(",")


def fmt_money(v, moneda="USD"):
    simbolo = "$"
    return f"{simbolo} {fmt_num(v)}"


def fmt_fecha(s):
    if not s:
        return ""
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(s)


def fmt_fechahora(s):
    if not s:
        return ""
    try:
        return datetime.strptime(str(s)[:16], "%Y-%m-%d %H:%M").strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return str(s)


def login_required(view):
    @functools.wraps(view)
    def envuelta(*args, **kwargs):
        if g.get("user") is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return envuelta


def roles_required(*roles):
    def decorador(view):
        @functools.wraps(view)
        @login_required
        def envuelta(*args, **kwargs):
            if g.user["rol"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return envuelta
    return decorador





def es_especial():
    return g.get("user") is not None and g.user["rol"] == "vendedor" and g.user["tipo_vendedor"] == "especial"


def especial_o_admin_required(view):
    @functools.wraps(view)
    @login_required
    def envuelta(*args, **kwargs):
        if not (es_admin() or es_especial()):
            abort(403)
        return view(*args, **kwargs)
    return envuelta


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


def csrf_field():
    return Markup(f'<input type="hidden" name="csrf_token" value="{csrf_token()}">')


def verificar_csrf():
    enviado = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    esperado = session.get("csrf", "")
    if not esperado or not secrets.compare_digest(enviado, esperado):
        abort(400, "Token de seguridad inválido. Recarga la página e inténtalo de nuevo.")


def es_admin():
    return g.get("user") is not None and g.user["rol"] == "admin"


def aviso(mensaje, tipo="ok"):
    flash(mensaje, tipo)
