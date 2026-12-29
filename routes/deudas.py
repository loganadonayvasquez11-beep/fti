import calendar
from datetime import datetime, timedelta

from flask import Blueprint, abort, g, redirect, render_template, request, url_for

import pdf
from pdf_responses import nombre_pdf_cliente, responder_pdf
import services
from db import query
from utils import aviso, hoy, login_required, roles_required, to_int

bp = Blueprint("deudas", __name__)

MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def _progreso_pago(deuda):
    monto = float(deuda["monto_usd"])
    if deuda["estado"] == "pagada":
        porcentaje = 100
    elif monto <= 0:
        porcentaje = 0
    else:
        porcentaje = max(0, min(100, round(float(deuda["abonado_usd"]) / monto * 100)))
    color = "alto" if porcentaje >= 60 else "medio" if porcentaje >= 30 else "bajo"
    return porcentaje, color


def _deuda_o_404(deuda_id):
    d = query("SELECT * FROM v_deudas WHERE id = ?", (deuda_id,), one=True)
    if d is None or (g.user["rol"] == "vendedor" and d["vendedor_id"] != g.user["id"]):
        abort(404)
    return d


@bp.route("/abonos")
@roles_required("admin")
def calendario():
    mes = request.args.get("mes", hoy()[:7])
    try:
        fecha_mes = datetime.strptime(mes, "%Y-%m").date().replace(day=1)
        if fecha_mes.strftime("%Y-%m") != mes:
            raise ValueError
    except ValueError:
        abort(400, description="Selecciona un mes válido.")

    dia = request.args.get("dia", "")
    if dia:
        try:
            fecha_dia = datetime.strptime(dia, "%Y-%m-%d").date()
            if fecha_dia.isoformat() != dia or fecha_dia.strftime("%Y-%m") != mes:
                raise ValueError
        except ValueError:
            abort(400, description="Selecciona una fecha válida para el mes.")
    else:
        fecha_dia = None

    fin_mes = (fecha_mes.replace(day=28) + timedelta(days=4)).replace(day=1)
    abonos = query(
        """SELECT a.id, a.fecha, a.monto_usd, a.metodo, a.referencia, a.anulado,
                  d.id AS deuda_id, c.nombre AS cliente
             FROM abonos a
             JOIN deudas d ON d.id = a.deuda_id
             JOIN clientes c ON c.id = d.cliente_id
            WHERE substr(a.fecha, 1, 10) >= ? AND substr(a.fecha, 1, 10) < ?
            ORDER BY a.fecha, a.id""",
        (fecha_mes.isoformat(), fin_mes.isoformat()),
    )
    eventos_por_dia = {}
    totales_por_dia = {}
    total_mes = 0
    for abono in abonos:
        fecha_abono = abono["fecha"][:10]
        eventos_por_dia.setdefault(fecha_abono, []).append(abono)
        if not abono["anulado"]:
            monto = float(abono["monto_usd"])
            totales_por_dia[fecha_abono] = totales_por_dia.get(fecha_abono, 0) + monto
            total_mes += monto

    semanas = calendar.Calendar(firstweekday=0).monthdatescalendar(
        fecha_mes.year, fecha_mes.month
    )
    anterior = (fecha_mes - timedelta(days=1)).strftime("%Y-%m")
    siguiente = fin_mes.strftime("%Y-%m")
    return render_template(
        "deudas/calendario.html",
        mes=mes,
        mes_titulo=f"{MESES[fecha_mes.month - 1].title()} {fecha_mes.year}",
        semanas=semanas,
        anterior=anterior,
        siguiente=siguiente,
        abonos=abonos,
        dia=dia,
        fecha_dia=fecha_dia,
        eventos_dia=eventos_por_dia.get(dia, []),
        eventos_por_dia=eventos_por_dia,
        totales_por_dia=totales_por_dia,
        total_mes=total_mes,
    )


@bp.route("/deudas")
@login_required
def lista():
    estado = request.args.get("estado", "activas")
    q = request.args.get("q", "").strip()
    vendedor = to_int(request.args.get("vendedor"))
    sql, args = "SELECT * FROM v_deudas WHERE 1=1", []
    if g.user["rol"] == "vendedor":
        sql += " AND vendedor_id = ?"; args.append(g.user["id"])
    elif vendedor:
        sql += " AND vendedor_id = ?"; args.append(vendedor)
    if estado == "activas":
        sql += " AND estado = 'activa'"
    elif estado == "vencidas":
        sql += " AND estado = 'activa' AND vencimiento < ?"; args.append(hoy())
    elif estado in ("pagada", "pendiente", "anulada"):
        sql += " AND estado = ?"; args.append(estado)
    if q:
        sql += " AND cliente_nombre LIKE ?"; args.append(f"%{q}%")
    sql += " ORDER BY vencimiento ASC, id DESC LIMIT 300"
    filas = [dict(d) for d in query(sql, args)]
    for deuda in filas:
        deuda["porcentaje_pagado"], deuda["color_progreso"] = _progreso_pago(deuda)
    total = sum(d["saldo_usd"] for d in filas if d["estado"] == "activa")
    vendedores = query("SELECT id, nombre, rol FROM usuarios ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, nombre", (g.user["id"],)) if g.user["rol"] == "admin" else []
    return render_template("deudas/lista.html", deudas=filas, estado=estado, q=q, vendedor=vendedor,
                           vendedores=vendedores, total=total)


@bp.route("/deudas/<int:deuda_id>")
@login_required
def detalle(deuda_id):
    d = _deuda_o_404(deuda_id)
    espera_aprobacion = False
    espera_salida = False
    if d["estado"] == "pendiente" and d["venta_id"]:
        venta = query(
            """SELECT v.estado, v.id, a.fecha_salida FROM ventas v
                 LEFT JOIN armados a ON a.venta_id = v.id WHERE v.id = ?""",
            (d["venta_id"],), one=True,
        )
        espera_aprobacion = bool(venta and venta["estado"] == "pendiente")
        espera_salida = bool(
            venta and venta["estado"] == "aprobada"
            and venta["id"] > services.armado_desde_venta()
            and not venta["fecha_salida"]
        )
    abonos = query(
        """SELECT a.*, u.nombre AS registrador FROM abonos a LEFT JOIN usuarios u ON u.id = a.registrado_por
            WHERE a.deuda_id = ? ORDER BY a.id DESC""", (deuda_id,))
    return render_template("deudas/detalle.html", d=d, abonos=abonos,
                           espera_aprobacion=espera_aprobacion, espera_salida=espera_salida)


@bp.route("/deudas/<int:deuda_id>/abonar", methods=["POST"])
@roles_required("admin")
def abonar(deuda_id):
    _deuda_o_404(deuda_id)
    f = request.form
    try:
        abono_id = services.registrar_abono(
            deuda_id, f.get("monto"), "USD", f.get("metodo", "").strip(),
            f.get("referencia", "").strip(), f.get("nota", "").strip(), g.user,
            f.get("fecha", ""),
        )
        aviso("Abono registrado.")
        return redirect(url_for("deudas.recibo_pdf", abono_id=abono_id))
    except ValueError as e:
        aviso(str(e), "error")
        return redirect(url_for("deudas.detalle", deuda_id=deuda_id))


@bp.route("/abonos/<int:abono_id>/recibo.pdf")
@login_required
def recibo_pdf(abono_id):
    a = query("""SELECT a.deuda_id, c.nombre AS cliente
                   FROM abonos a JOIN deudas d ON d.id=a.deuda_id
                   JOIN clientes c ON c.id=d.cliente_id
                  WHERE a.id = ?""", (abono_id,), one=True)
    if a is None:
        abort(404)
    _deuda_o_404(a["deuda_id"])
    nombre = nombre_pdf_cliente(a["cliente"], f"Recibo R-{abono_id:06d}")
    return responder_pdf(lambda escala: pdf.recibo_abono(abono_id, escala), nombre)


@bp.route("/abonos/<int:abono_id>/anular", methods=["POST"])
@roles_required("admin")
def anular_abono(abono_id):
    a = query("SELECT deuda_id FROM abonos WHERE id = ?", (abono_id,), one=True)
    if a is None:
        abort(404)
    try:
        services.anular_abono(abono_id)
        aviso("Abono anulado.")
    except ValueError as e:
        aviso(str(e), "error")
    return redirect(url_for("deudas.detalle", deuda_id=a["deuda_id"]))


@bp.route("/deudas/nueva", methods=["GET", "POST"])
@roles_required("admin")
def nueva():
    clientes = query("""SELECT c.id, c.nombre, c.dias_credito, u.nombre AS vendedor FROM clientes c
                          JOIN usuarios u ON u.id = c.vendedor_id WHERE c.activo = 1 ORDER BY c.nombre""")
    if request.method == "POST":
        f = request.form
        try:
            did = services.crear_deuda_manual(g.user["id"], to_int(f.get("cliente_id")), f.get("concepto", "").strip(),
                                              f.get("monto_usd"), max(to_int(f.get("dias_credito")), 0))
            aviso("Deuda agregada.")
            return redirect(url_for("deudas.detalle", deuda_id=did))
        except ValueError as e:
            aviso(str(e), "error")
    return render_template("deudas/form.html", d=request.form, clientes=clientes, nueva=True,
                           cliente_sel=to_int(request.args.get("cliente")))


@bp.route("/deudas/<int:deuda_id>/editar", methods=["GET", "POST"])
@roles_required("admin")
def editar(deuda_id):
    d = _deuda_o_404(deuda_id)
    if request.method == "POST":
        f = request.form
        try:
            services.editar_deuda(deuda_id, f.get("concepto", "").strip(), f.get("monto_usd"),
                                  max(to_int(f.get("dias_credito")), 0))
            aviso("Deuda actualizada.")
            return redirect(url_for("deudas.detalle", deuda_id=deuda_id))
        except ValueError as e:
            aviso(str(e), "error")
    return render_template("deudas/form.html", d=d, clientes=[], nueva=False)


@bp.route("/deudas/<int:deuda_id>/anular", methods=["POST"])
@roles_required("admin")
def anular(deuda_id):
    try:
        services.anular_deuda(deuda_id)
        aviso("Deuda quitada. Puedes reactivarla cuando quieras.")
    except ValueError as e:
        aviso(str(e), "error")
    return redirect(url_for("deudas.detalle", deuda_id=deuda_id))


@bp.route("/deudas/<int:deuda_id>/reactivar", methods=["POST"])
@roles_required("admin")
def reactivar(deuda_id):
    try:
        services.reactivar_deuda(deuda_id)
        aviso("Deuda reactivada.")
    except ValueError as e:
        aviso(str(e), "error")
    return redirect(url_for("deudas.detalle", deuda_id=deuda_id))
