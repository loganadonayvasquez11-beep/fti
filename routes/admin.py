import calendar
from collections import defaultdict
from flask import Blueprint, current_app, g, redirect, render_template, request, url_for, send_file, abort
from werkzeug.security import generate_password_hash

from db import get_db, query
from pdf_responses import responder_pdf
from services import audit, get_config, set_config
from services_kpi import resumen_kpis_mensuales
from utils import ahora, aviso, hoy, roles_required, to_float, to_int
from exportaciones import responder_exportacion
from archivos import (generar_archivo_diario, generar_pdf_historico_periodo,
                      resolver_ruta_archivo_historico)
from pathlib import Path
from datetime import datetime, timedelta

bp = Blueprint("admin", __name__)

HISTORIAL_FILTROS = (
    ("todo", "Todo"),
    ("ventas", "Ventas"),
    ("cobros", "Cobros"),
    ("deudas", "Deudas"),
    ("inventario", "Inventario"),
    ("auditoria", "Auditoría"),
)


def _historial_filtro_actual():
    tipo = request.args.get("tipo", "todo")
    if tipo not in {valor for valor, _ in HISTORIAL_FILTROS}:
        abort(400, "El filtro del historial no es válido.")
    return tipo


@bp.route("/vendedores")
@roles_required("admin")
def vendedores():
    mes = hoy()[:7]
    filas = query(
        """SELECT u.*,
                  (SELECT COUNT(*) FROM clientes c WHERE c.vendedor_id = u.id AND c.activo = 1) AS n_clientes,
                  (SELECT COUNT(DISTINCT d.cliente_id) FROM v_deudas d
                    WHERE d.vendedor_id = u.id AND d.estado = 'activa' AND d.saldo_usd > 0.005) AS n_deudores,
                  COALESCE((SELECT SUM(saldo_usd) FROM v_deudas d WHERE d.vendedor_id = u.id AND d.estado='activa'), 0) AS por_cobrar,
                  COALESCE((SELECT SUM(saldo_usd) FROM v_deudas d WHERE d.vendedor_id = u.id AND d.estado='activa'
                             AND d.vencimiento < ?), 0) AS vencido,
                  COALESCE((SELECT SUM(v.total_usd) FROM ventas v
                             WHERE v.vendedor_id = u.id AND v.estado='aprobada'
                               AND substr(v.fecha,1,7) = ?), 0) AS vendido_mes,
                  (SELECT COUNT(*) FROM ventas v
                    WHERE v.vendedor_id = u.id AND v.estado='pendiente') AS pendientes
             FROM usuarios u WHERE u.rol = 'vendedor' ORDER BY u.activo DESC, u.nombre""", (hoy(), mes))
    return render_template("admin/vendedores.html", vendedores=filas)


@bp.route("/vendedores/nuevo", methods=["GET", "POST"])
@roles_required("admin")
def vendedor_nuevo():
    if request.method == "POST":
        f = request.form
        usuario = f.get("usuario", "").strip().lower()
        nombre, clave = f.get("nombre", "").strip(), f.get("clave", "")
        if not usuario or not nombre:
            aviso("Usuario y nombre son obligatorios.", "error")
        elif len(clave) < 6:
            aviso("La clave debe tener al menos 6 caracteres.", "error")
        elif query("SELECT 1 FROM usuarios WHERE usuario = ?", (usuario,), one=True):
            aviso("Ese nombre de usuario ya existe.", "error")
        else:
            db = get_db()
            cur = db.execute(
                "INSERT INTO usuarios (usuario, nombre, clave_hash, rol, telefono, email, creado, tipo_vendedor) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (usuario, nombre, generate_password_hash(clave), "vendedor", f.get("telefono", "").strip(),
                 f.get("email", "").strip(), ahora(), _tipo_vendedor(f)))
            db.commit()
            vendedor_id = cur.lastrowid
            audit("vendedor_creado", usuario)
            aviso("Vendedor agregado a tu cartera.")
            return redirect(url_for("admin.vendedor_detalle", vid=vendedor_id))
    return render_template("admin/vendedor_form.html", u=request.form, nuevo=True)


def _tipo_vendedor(f):
    return "especial" if f.get("tipo_vendedor") == "especial" else "normal"


def _vendedor_o_none(vid):
    return query("SELECT * FROM usuarios WHERE id = ? AND rol = 'vendedor'", (vid,), one=True)


@bp.route("/vendedores/<int:vid>")
@roles_required("admin")
def vendedor_detalle(vid):
    u = _vendedor_o_none(vid)
    if u is None:
        return redirect(url_for("admin.vendedores"))
    clientes = query(
        """SELECT c.*, COALESCE((SELECT SUM(saldo_usd) FROM v_deudas d WHERE d.cliente_id = c.id AND d.estado='activa'),0) AS deuda_usd,
                  (SELECT MIN(vencimiento) FROM v_deudas d WHERE d.cliente_id = c.id AND d.estado='activa' AND d.saldo_usd > 0.005) AS prox_venc
             FROM clientes c WHERE c.vendedor_id = ? AND c.activo = 1 ORDER BY deuda_usd DESC, c.nombre""", (vid,))
    ventas = query("""SELECT v.*, c.nombre AS cliente FROM ventas v JOIN clientes c ON c.id = v.cliente_id
                       WHERE v.vendedor_id = ? AND v.estado != 'anulada'
                       ORDER BY v.id DESC LIMIT 10""", (vid,))
    otros = query("SELECT id, nombre FROM usuarios WHERE rol='vendedor' AND activo=1 AND id != ? ORDER BY nombre", (vid,))
    totales = query(
        """SELECT COALESCE(SUM(saldo_usd),0) AS por_cobrar,
                  COALESCE(SUM(CASE WHEN vencimiento < ? THEN saldo_usd ELSE 0 END),0) AS vencido
             FROM v_deudas WHERE vendedor_id = ? AND estado='activa'""", (hoy(), vid), one=True)
    return render_template("admin/vendedor_detalle.html", u=u, clientes=clientes, ventas=ventas, otros=otros, tot=totales)


@bp.route("/vendedores/<int:vid>/editar", methods=["GET", "POST"])
@roles_required("admin")
def vendedor_editar(vid):
    u = _vendedor_o_none(vid)
    if u is None:
        return redirect(url_for("admin.vendedores"))
    if request.method == "POST":
        f = request.form
        nombre = f.get("nombre", "").strip()
        if not nombre:
            aviso("El nombre es obligatorio.", "error")
        elif f.get("clave") and len(f.get("clave")) < 6:
            aviso("La nueva clave debe tener al menos 6 caracteres.", "error")
        else:
            db = get_db()
            db.execute("UPDATE usuarios SET nombre=?, telefono=?, email=?, tipo_vendedor=? WHERE id=?",
                       (nombre, f.get("telefono", "").strip(), f.get("email", "").strip(), _tipo_vendedor(f), vid))
            if _tipo_vendedor(f) != u["tipo_vendedor"]:
                audit("vendedor_tipo", f"{u['usuario']}: {u['tipo_vendedor']} -> {_tipo_vendedor(f)}")
            if f.get("clave"):
                db.execute("UPDATE usuarios SET clave_hash=? WHERE id=?", (generate_password_hash(f.get("clave")), vid))
            db.commit()
            audit("vendedor_editado", u["usuario"])
            aviso("Vendedor actualizado.")
            return redirect(url_for("admin.vendedor_detalle", vid=vid))
    return render_template("admin/vendedor_form.html", u=u, nuevo=False)


@bp.route("/vendedores/<int:vid>/estado", methods=["POST"])
@roles_required("admin")
def vendedor_estado(vid):
    u = _vendedor_o_none(vid)
    if u is None:
        return redirect(url_for("admin.vendedores"))
    db = get_db()
    if u["activo"]:
        accion = request.form.get("accion", "congelar")
        destino_form = request.form.get("destino", "").strip()
        try:
            destino = int(destino_form) if destino_form else 0
        except ValueError:
            destino = 0
        if accion not in ("traspasar", "congelar"):
            aviso("Selecciona una acción válida.", "error")
            return redirect(url_for("admin.vendedor_detalle", vid=vid))
        if accion == "traspasar" and not destino_form:
            aviso("Selecciona el vendedor que recibirá los clientes y deudas.", "error")
            return redirect(url_for("admin.vendedor_detalle", vid=vid))
        if destino_form:
            receptor = query(
                "SELECT id FROM usuarios WHERE id=? AND rol='vendedor' AND activo=1",
                (destino,), one=True)
            if not receptor or destino == vid:
                aviso("Selecciona un vendedor destino activo y diferente.", "error")
                return redirect(url_for("admin.vendedor_detalle", vid=vid))
        with db:
            if destino:
                db.execute(
                    """UPDATE ventas SET vendedor_id=? WHERE cliente_id IN
                       (SELECT id FROM clientes WHERE vendedor_id=?)""", (destino, vid))
                db.execute(
                    """UPDATE deudas SET vendedor_id=? WHERE cliente_id IN
                       (SELECT id FROM clientes WHERE vendedor_id=?)""", (destino, vid))
                db.execute("UPDATE clientes SET vendedor_id=? WHERE vendedor_id=?", (destino, vid))
            if accion == "congelar":
                db.execute("UPDATE usuarios SET activo=0 WHERE id=?", (vid,))
        if accion == "congelar":
            audit("vendedor_desactivado", f"{u['usuario']} traspaso_a={destino or 'ninguno'}")
            aviso("Vendedor congelado." + (" Sus clientes y deudas fueron traspasados." if destino else ""))
        else:
            audit("vendedor_cartera_traspasada", f"{u['usuario']} traspaso_a={destino}")
            aviso("Clientes y deudas traspasados. El vendedor sigue activo.")
    else:
        db.execute("UPDATE usuarios SET activo=1 WHERE id=?", (vid,))
        db.commit()
        audit("vendedor_reactivado", u["usuario"])
        aviso("Vendedor reactivado.")
    return redirect(url_for("admin.vendedor_detalle", vid=vid))


@bp.route("/configuracion", methods=["GET", "POST"])
@roles_required("admin")
def configuracion():
    if request.method == "POST":
        f = request.form
        for clave in ("empresa_nombre", "empresa_rif", "empresa_direccion", "empresa_telefono"):
            set_config(clave, f.get(clave, "").strip())
        set_config("dias_por_vencer", max(to_int(f.get("dias_por_vencer"), 3), 0))
        set_config("stock_alerta_defecto", max(to_float(f.get("stock_alerta_defecto"), 10), 0))
        set_config("contado_requiere_aprobacion", "1" if f.get("contado_requiere_aprobacion") else "0")
        audit("configuracion", "datos de empresa y reglas actualizados")
        aviso("Configuración guardada.")
        return redirect(url_for("admin.configuracion"))
    cfg = {r["clave"]: r["valor"] for r in query("SELECT clave, valor FROM configuracion")}
    return render_template("admin/configuracion.html", cfg=cfg)


MESES_REPORTE = (
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
)
SOCIOS_PRODUCTOS = ("Francisco", "Marcelis")
VISTAS_REPORTE = ("General",) + SOCIOS_PRODUCTOS


def _participacion_productos_socio_cte():
    return """WITH participacion_socio AS (
        SELECT vd.venta_id,
               CASE WHEN SUM(vd.subtotal) > 0
                    THEN SUM(CASE WHEN p.propietario = ? THEN vd.subtotal ELSE 0 END)
                         / SUM(vd.subtotal)
                    ELSE 0 END AS proporcion,
               MAX(CASE WHEN p.propietario = ? THEN 1 ELSE 0 END) AS contiene
          FROM venta_detalles vd
          JOIN productos p ON p.id = vd.producto_id
         GROUP BY vd.venta_id
    ) """


def _reportes_anios():
    filas = query(
        """SELECT DISTINCT substr(fecha,1,4) AS anio
             FROM (
                 SELECT fecha FROM ventas
                 UNION ALL SELECT fecha FROM deudas
                 UNION ALL SELECT fecha FROM abonos
             )
            WHERE fecha IS NOT NULL"""
    )
    anio_actual = int(hoy()[:4])
    anios = {
        int(fila["anio"]) for fila in filas
        if str(fila["anio"]).isdigit() and 1900 <= int(fila["anio"]) <= anio_actual
    }
    anios.add(anio_actual)
    return sorted(anios, reverse=True)


def _reportes_periodo():
    modo = request.args.get("modo", "anio")
    if modo not in ("anio", "mes", "dia", "personalizado"):
        abort(400, "El tipo de período no es válido.")

    fecha_hoy = datetime.strptime(hoy(), "%Y-%m-%d").date()
    try:
        anio = int(request.args.get("anio", fecha_hoy.year))
    except (TypeError, ValueError):
        abort(400, "El año seleccionado no es válido.")
    if anio < 1900 or anio > fecha_hoy.year:
        abort(400, "El año seleccionado no es válido.")

    try:
        mes = int(request.args.get("mes", fecha_hoy.month))
        dia = int(request.args.get("dia", fecha_hoy.day))
    except (TypeError, ValueError):
        abort(400, "La fecha seleccionada no es válida.")
    if mes < 1 or mes > 12 or dia < 1 or dia > 31:
        abort(400, "La fecha seleccionada no es válida.")

    if modo == "anio":
        desde, hasta = datetime(anio, 1, 1).date(), datetime(anio, 12, 31).date()
    elif modo == "mes":
        desde = datetime(anio, mes, 1).date()
        hasta = datetime(anio, mes, calendar.monthrange(anio, mes)[1]).date()
    elif modo == "dia":
        try:
            desde = hasta = datetime(anio, mes, dia).date()
        except ValueError:
            abort(400, "La fecha seleccionada no existe.")
    else:
        try:
            desde = datetime.strptime(
                request.args.get("desde", f"{fecha_hoy.year}-01-01"), "%Y-%m-%d"
            ).date()
            hasta = datetime.strptime(
                request.args.get("hasta", fecha_hoy.isoformat()), "%Y-%m-%d"
            ).date()
        except ValueError:
            abort(400, "El rango personalizado debe usar fechas válidas.")
        if (desde.isoformat() != request.args.get("desde", desde.isoformat())
                or hasta.isoformat() != request.args.get("hasta", hasta.isoformat())):
            abort(400, "El rango personalizado debe usar fechas válidas.")
    if desde > hasta:
        abort(400, "La fecha inicial no puede ser posterior a la fecha final.")

    return modo, anio, mes, dia, desde, hasta


def _reportes_serie(desde, hasta, pagos, socio):
    inicio = datetime.strptime(desde, "%Y-%m-%d").date()
    fin = datetime.strptime(hasta, "%Y-%m-%d").date()
    por_mes = (fin - inicio).days > 45
    largo = 7 if por_mes else 10
    if socio is None:
        ventas = query(
            f"""SELECT substr(fecha,1,{largo}) AS periodo,
                       COALESCE(SUM(total_usd),0) AS total
                  FROM ventas
                 WHERE estado='aprobada' AND substr(fecha,1,10) BETWEEN ? AND ?
                 GROUP BY substr(fecha,1,{largo})""",
            (desde, hasta),
        )
    else:
        ventas = query(
            _participacion_productos_socio_cte()
            + f"""SELECT substr(v.fecha,1,{largo}) AS periodo,
                         COALESCE(SUM(v.total_usd * ps.proporcion),0) AS total
                    FROM ventas v JOIN participacion_socio ps ON ps.venta_id = v.id
                   WHERE v.estado='aprobada' AND ps.contiene=1
                     AND substr(v.fecha,1,10) BETWEEN ? AND ?
                   GROUP BY substr(v.fecha,1,{largo})""",
            (socio, socio, desde, hasta),
        )
    ventas_por_periodo = {fila["periodo"]: float(fila["total"]) for fila in ventas}
    pagos_por_periodo = {}
    for pago in pagos:
        if pago["anulado"]:
            continue
        periodo = pago["fecha"][:7] if por_mes else pago["fecha"][:10]
        pagos_por_periodo[periodo] = pagos_por_periodo.get(periodo, 0.0) + float(pago["monto_usd"])

    periodos = []
    cursor = inicio.replace(day=1) if por_mes else inicio
    while cursor <= fin:
        clave = cursor.strftime("%Y-%m" if por_mes else "%Y-%m-%d")
        vendido = ventas_por_periodo.get(clave, 0.0)
        pago = pagos_por_periodo.get(clave, 0.0)
        periodos.append({
            "clave": clave,
            "label": f"{MESES_REPORTE[cursor.month - 1]} {cursor.year}" if por_mes
                     else cursor.strftime("%d %b"),
            "vendido": vendido,
            "pago": pago,
            "anio": cursor.year,
            "mes": cursor.month,
            "dia": cursor.day,
        })
        if por_mes:
            cursor = datetime(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1).date()
        else:
            cursor += timedelta(days=1)

    maximo = max((max(p["vendido"], p["pago"]) for p in periodos), default=0.0)
    for periodo in periodos:
        periodo["ancho_vendido"] = round(periodo["vendido"] * 100 / maximo) if maximo else 0
        periodo["ancho_pago"] = round(periodo["pago"] * 100 / maximo) if maximo else 0
    return periodos, "mes" if por_mes else "dia"


def _periodo_texto(modo, desde, hasta):
    if modo == "anio":
        return desde[:4]
    if modo == "mes":
        fecha = datetime.strptime(desde, "%Y-%m-%d")
        return f"{MESES_REPORTE[fecha.month - 1]} {fecha.year}"
    if modo == "dia":
        return datetime.strptime(desde, "%Y-%m-%d").strftime("%d/%m/%Y")
    return f"{desde} al {hasta}"


def _reporte_precios(desde, hasta, socio=None):
    filtro_socio = " AND p.propietario = ?" if socio else ""
    parametros = (desde, hasta, socio) if socio else (desde, hasta)
    detalle = query(
        """SELECT v.id, v.numero, v.fecha, v.vendedor_id, u.nombre AS vendedor,
                  v.cliente_id, c.nombre AS cliente, p.codigo, p.nombre AS producto,
                  v.moneda, d.cantidad, d.modificado, d.precio_lista, d.precio_unit,
                  ROUND(d.cantidad * d.precio_lista, 2) AS total_original,
                  ROUND(d.cantidad * d.precio_unit, 2) AS total_aplicado
             FROM venta_detalles d
             JOIN ventas v ON v.id=d.venta_id
             JOIN clientes c ON c.id=v.cliente_id
             JOIN usuarios u ON u.id=v.vendedor_id
             JOIN productos p ON p.id=d.producto_id
            WHERE v.estado IN ('pendiente','aprobada')
              AND substr(v.fecha,1,10) BETWEEN ? AND ?{filtro_socio}
            ORDER BY v.fecha DESC, v.id DESC, d.id""".format(
                filtro_socio=filtro_socio
            ),
        parametros,
    )
    resumen = {
        "modificadas": {"lineas": 0, "ventas_ids": set(), "unidades": 0.0,
                        "original": 0.0, "aplicado": 0.0},
        "sin_modificar": {"lineas": 0, "ventas_ids": set(), "unidades": 0.0,
                          "original": 0.0, "aplicado": 0.0},
    }
    for linea in detalle:
        grupo = resumen["modificadas" if linea["modificado"] else "sin_modificar"]
        grupo["lineas"] += 1
        grupo["ventas_ids"].add(linea["id"])
        grupo["unidades"] += float(linea["cantidad"])
        grupo["original"] += float(linea["total_original"])
        grupo["aplicado"] += float(linea["total_aplicado"])
    for grupo in resumen.values():
        grupo["ventas"] = len(grupo.pop("ventas_ids"))
        grupo["unidades"] = round(grupo["unidades"], 3)
        grupo["original"] = round(grupo["original"], 2)
        grupo["aplicado"] = round(grupo["aplicado"], 2)
        grupo["diferencia"] = round(grupo["aplicado"] - grupo["original"], 2)
    return detalle, resumen


def _seccion(titulo, columnas, filas):
    return {"titulo": titulo, "columnas": columnas, "filas": filas}


def _secciones_reporte(contexto, socio):
    resumen = contexto["resumen"]
    general = socio == "General"
    ventas = _seccion("Ventas", [
        "Factura", "Fecha", "Cliente", "Vendedor", "Tipo", "Estado",
        "Total factura USD",
        "Saldo pendiente USD" if general else f"Saldo {socio} USD",
    ], [[
        v["numero"] or f"Venta #{v['id']}", v["fecha"], v["cliente"], v["vendedor"],
        "Crédito" if v["tipo_pago"] == "credito" else "Contado", v["estado"],
        float(v["total_usd"]), float(v["saldo_pendiente"]),
    ] for v in contexto["ventas"]]) if general else _seccion("Ventas", [
        "Factura", "Fecha", "Cliente", "Vendedor", "Tipo", "Estado",
        "Total factura USD", f"Parte {socio} USD", f"Saldo {socio} USD",
    ], [[
        v["numero"] or f"Venta #{v['id']}", v["fecha"], v["cliente"], v["vendedor"],
        "Crédito" if v["tipo_pago"] == "credito" else "Contado", v["estado"],
        float(v["total_usd"]), float(v["total_socio"]), float(v["saldo_pendiente"]),
    ] for v in contexto["ventas"]])

    pagos = _seccion("Pagos", [
        "Fecha", "Tipo", "Referencia", "Cliente", "Vendedor", "Registrado por",
        "Método", "Monto USD", "Anulado",
    ], [[
        p["fecha"], p["tipo"], p["referencia"], p["cliente"], p["vendedor"],
        p["registrado_por"], p["metodo"], float(p["monto_usd"]), bool(p["anulado"]),
    ] for p in contexto["pagos"]]) if general else _seccion("Pagos", [
        "Fecha del pago", "Tipo", "Referencia", "Cliente", "Vendedor",
        "Registrado por", "Método", "Pago completo USD", f"Parte {socio} USD", "Anulado",
    ], [[
        p["fecha"], p["tipo"], p["referencia"], p["cliente"], p["vendedor"],
        p["registrado_por"], p["metodo"], float(p["monto_completo_usd"]),
        float(p["monto_usd"]), bool(p["anulado"]),
    ] for p in contexto["pagos"]])

    deudas = _seccion("Deudas", [
        "Fecha", "Deuda/venta", "Cliente", "Vendedor", "Estado",
        "Monto inicial USD", "Saldo actual USD",
    ], [[
        d["fecha"], d["concepto"], d["cliente"], d["vendedor"], d["estado"],
        float(d["monto_socio"]), float(d["saldo_socio"]),
    ] for d in contexto["deudas"]]) if general else _seccion("Deudas vinculadas a ventas", [
        "Fecha", "Factura/deuda", "Cliente", "Vendedor", "Estado",
        f"Monto atribuido {socio} USD", f"Saldo atribuido {socio} USD",
    ], [[
        d["fecha"], d["concepto"], d["cliente"], d["vendedor"], d["estado"],
        float(d["monto_socio"]), float(d["saldo_socio"]),
    ] for d in contexto["deudas"]])

    return [
        _seccion("Resumen", ["Indicador", "Valor"], [
            ["Vista", "Venta general" if general else socio],
            ["Ventas aprobadas", resumen["aprobadas"]],
            ["Ventas registradas", resumen["registradas"]],
            ["Monto vendido (USD)" if general else "Monto vendido atribuido (USD)",
             float(resumen["vendido"] or 0)],
            ["Pagos recibidos (USD)" if general else "Pagos atribuidos (USD)",
             contexto["total_pagos"]],
            ["Saldo pendiente (USD)" if general else "Saldo pendiente atribuido (USD)",
             contexto["saldo_pendiente"]],
            ["Líneas con precio modificado", contexto["comparacion_precios"]["modificadas"]["lineas"]],
            ["Ventas con precio modificado", contexto["comparacion_precios"]["modificadas"]["ventas"]],
            ["Total original de productos modificados (USD)",
             contexto["comparacion_precios"]["modificadas"]["original"]],
            ["Total aplicado a productos modificados (USD)",
             contexto["comparacion_precios"]["modificadas"]["aplicado"]],
            ["Diferencia por precios modificados (USD)",
             contexto["comparacion_precios"]["modificadas"]["diferencia"]],
            ["Líneas sin modificación de precio", contexto["comparacion_precios"]["sin_modificar"]["lineas"]],
            ["Total de productos sin modificación (USD)",
             contexto["comparacion_precios"]["sin_modificar"]["aplicado"]],
        ]),
        ventas,
        pagos,
        _seccion("Ventas por vendedor", [
            "Vendedor", "Facturas",
            "Total USD" if general else f"Total atribuido {socio} USD",
        ], [[
            v["nombre"], int(v["n"]), float(v["total"]),
        ] for v in contexto["por_vendedor"]]),
        _seccion("Ventas por cliente", [
            "Cliente", "Facturas",
            "Total USD" if general else f"Total atribuido {socio} USD",
        ], [[
            c["nombre"], int(c["n"]), float(c["total"]),
        ] for c in contexto["por_cliente"]]),
        _seccion("Productos vendidos", ["Código", "Producto", "Cantidad"], [[
            p["codigo"], p["nombre"], float(p["cant"]),
        ] for p in contexto["productos"]]),
        _seccion("Precios por producto", [
            "Factura", "Fecha", "Cliente", "Vendedor", "Código", "Producto",
            "Cantidad", "Precio al mayor original", "Precio aplicado", "Total original",
            "Total aplicado", "Diferencia", "Estado del precio", "Moneda",
        ], [[
            m["numero"] or f"Venta #{m['id']}", m["fecha"], m["cliente"], m["vendedor"],
            m["codigo"], m["producto"], float(m["cantidad"]), float(m["precio_lista"]),
            float(m["precio_unit"]), float(m["total_original"]), float(m["total_aplicado"]),
            float(m["total_aplicado"] - m["total_original"]),
            "Modificado" if m["modificado"] else "Sin modificar", m["moneda"],
        ] for m in contexto["precios_detalle"]]),
        deudas,
        _seccion("Actividad por período", [
            "Período",
            "Vendido USD" if general else f"Vendido {socio} USD",
            "Pagos USD" if general else f"Pagos {socio} USD",
        ], [[
            p["clave"], float(p["vendido"]), float(p["pago"]),
        ] for p in contexto["serie"]]),
    ]


def _secciones_kpi(datos):
    producto_filas = [[
        p["codigo"], p["nombre"], p["color"], float(p["unidades"]),
        float(p["vendido_usd"]), float(p["cobrado_usd"]),
    ] for p in datos["productos"]]
    producto_ventas = [[
        p["nombre"], v["fecha"], v["numero"], v["vendedor"], v["cliente"],
        float(v["unidades"]), float(v["vendido_usd"]),
    ] for p in datos["productos"] for v in p["ventas_detalle"]]
    vendedor_ventas = [[
        v["nombre"], int(v["ventas"]), float(v["unidades"]),
        float(v["vendido_usd"]), v["producto_mas"],
    ] for v in datos["vendedores_ventas"]]
    vendedor_facturas = [[
        v["nombre"], factura["fecha"], factura["numero"], factura["cliente"],
        int(factura["productos"]), float(factura["unidades"]), float(factura["vendido_usd"]),
    ] for v in datos["vendedores_ventas"] for factura in v["ventas_detalle"]]
    vendedor_pagos = [[
        v["nombre"], float(v["cobrado_usd"]), v["producto_mas_cobrado"],
        float(v["producto_mas_cobrado_usd"]), v["producto_menos_cobrado"],
        float(v["producto_menos_cobrado_usd"]),
    ] for v in datos["vendedores_cobros"]]
    pago_producto = [[
        v["nombre"], p["codigo"], p["nombre"], p["color"], float(p["cobrado_usd"]),
    ] for v in datos["vendedores_cobros"] for p in v["productos_cobros_detalle"]]
    clientes_ventas = [[
        c["nombre"], int(c["ventas"]), float(c["unidades"]), float(c["vendido_usd"]),
    ] for c in datos["clientes_ventas"]]
    cliente_facturas = [[
        c["nombre"], f["fecha"], f["numero"], f["vendedor"], int(f["productos"]),
        float(f["unidades"]), float(f["vendido_usd"]),
    ] for c in datos["clientes_ventas"] for f in c["ventas_detalle"]]
    clientes_pagos = [[c["nombre"], float(c["cobrado_usd"])] for c in datos["clientes_cobros"]]
    return [
        _seccion("Resumen", ["Indicador", "Valor"], [
            ["Ventas aprobadas", datos["resumen"]["ventas"]],
            ["Productos vendidos", datos["resumen"]["productos_vendidos"]],
            ["Unidades vendidas", float(datos["resumen"]["unidades"])],
            ["Vendido USD", float(datos["resumen"]["vendido_usd"])],
            ["Pagos recibidos USD", float(datos["resumen"]["cobrado_usd"])],
            ["Producto estrella", (datos["estrellas"]["producto"] or {}).get("nombre", "—")],
            ["Cliente estrella", (datos["estrellas"]["cliente"] or {}).get("nombre", "—")],
            ["Vendedor estrella", (datos["estrellas"]["vendedor"] or {}).get("nombre", "—")],
        ]),
        _seccion("Productos", ["Código", "Producto", "Color", "Unidades", "Vendido USD", "Pagos USD"], producto_filas),
        _seccion("Ventas por producto", ["Producto", "Fecha", "Factura", "Vendedor", "Cliente", "Unidades", "Vendido USD"], producto_ventas),
        _seccion("Ventas por vendedor", ["Vendedor", "Facturas", "Unidades", "Vendido USD", "Producto líder"], vendedor_ventas),
        _seccion("Facturas por vendedor", ["Vendedor", "Fecha", "Factura", "Cliente", "Productos", "Unidades", "Vendido USD"], vendedor_facturas),
        _seccion("Pagos por vendedor", ["Vendedor", "Pagos USD", "Producto con más pagos", "Monto USD", "Producto con menos pagos", "Monto USD"], vendedor_pagos),
        _seccion("Pagos por producto", ["Vendedor", "Código", "Producto", "Color", "Pagos USD"], pago_producto),
        _seccion("Ventas por cliente", ["Cliente", "Facturas", "Unidades", "Vendido USD"], clientes_ventas),
        _seccion("Facturas por cliente", ["Cliente", "Fecha", "Factura", "Vendedor", "Productos", "Unidades", "Vendido USD"], cliente_facturas),
        _seccion("Pagos por cliente", ["Cliente", "Pagos USD"], clientes_pagos),
    ]


def _facturas_pagadas(desde, hasta, vendedor_id=None):
    filtro_vendedor = " AND v.vendedor_id = ?" if vendedor_id is not None else ""
    parametros_vendedor = (vendedor_id,) if vendedor_id is not None else ()
    return query(
        """WITH pagos_acumulados AS (
               SELECT a.deuda_id, a.fecha,
                      SUM(a.monto_usd) OVER (
                          PARTITION BY a.deuda_id ORDER BY a.fecha, a.id
                          ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                      ) AS acumulado_usd
                 FROM abonos a
                WHERE a.anulado = 0
           ),
           fechas_deuda_pagada AS (
               SELECT d.id AS deuda_id,
                      MIN(CASE WHEN p.acumulado_usd >= d.monto_usd - 0.005
                               THEN p.fecha END) AS fecha_pago_total
                 FROM deudas d
                 LEFT JOIN pagos_acumulados p ON p.deuda_id = d.id
                GROUP BY d.id, d.monto_usd
           ),
           totales_abonos AS (
               SELECT deuda_id, SUM(monto_usd) AS abonado_usd
                 FROM abonos
                WHERE anulado = 0
                GROUP BY deuda_id
           ),
           deudas_por_venta AS (
               SELECT d.venta_id, SUM(d.monto_usd) AS monto_deuda_usd,
                      SUM(COALESCE(a.abonado_usd, 0)) AS abonado_usd,
                      MAX(f.fecha_pago_total) AS fecha_pago_total
                 FROM deudas d
                 LEFT JOIN totales_abonos a ON a.deuda_id = d.id
                 LEFT JOIN fechas_deuda_pagada f ON f.deuda_id = d.id
                WHERE d.venta_id IS NOT NULL AND d.estado != 'anulada'
                GROUP BY d.venta_id
           ),
           facturas AS (
               SELECT v.id, COALESCE(NULLIF(v.numero, ''),
                            'V-' || CAST(v.id AS TEXT)) AS numero,
                      substr(v.fecha, 1, 10) AS fecha_factura,
                      c.nombre AS cliente, u.nombre AS vendedor, v.vendedor_id,
                      v.tipo_pago, v.total_usd,
                      CASE WHEN v.tipo_pago = 'contado'
                           THEN substr(COALESCE(v.fecha_aprobacion, v.fecha), 1, 10)
                           ELSE dv.fecha_pago_total END AS fecha_pago_total
                 FROM ventas v
                 JOIN clientes c ON c.id = v.cliente_id
                 JOIN usuarios u ON u.id = v.vendedor_id
                 LEFT JOIN deudas_por_venta dv ON dv.venta_id = v.id
                WHERE v.estado = 'aprobada'
                  AND ((v.tipo_pago = 'contado' AND v.pagada = 1)
                    OR (v.tipo_pago = 'credito'
                        AND dv.monto_deuda_usd > 0
                        AND dv.abonado_usd >= dv.monto_deuda_usd - 0.005
                        AND dv.fecha_pago_total IS NOT NULL))
                  {filtro_vendedor}
           )
           SELECT id, numero, fecha_factura, fecha_pago_total, cliente, vendedor,
                  tipo_pago, total_usd
             FROM facturas
            WHERE substr(fecha_pago_total, 1, 10) BETWEEN ? AND ?
            ORDER BY fecha_pago_total, vendedor, numero""".format(
                filtro_vendedor=filtro_vendedor
            ),
        parametros_vendedor + (desde, hasta),
    )


def _reporte_general(desde, hasta, desde_anio, hasta_anio):
    consulta_resumen = (
        """SELECT COUNT(*) AS registradas,
                  COALESCE(SUM(CASE WHEN estado='aprobada' THEN 1 ELSE 0 END),0) AS aprobadas,
                  COALESCE(SUM(CASE WHEN estado='aprobada' THEN total_usd ELSE 0 END),0) AS vendido
             FROM ventas WHERE substr(fecha,1,10) BETWEEN ? AND ?"""
    )
    resumen = query(consulta_resumen, (desde, hasta), one=True)
    resumen_anual = query(consulta_resumen, (desde_anio, hasta_anio), one=True)
    pagos = list(reversed(_historial_cobros(desde, hasta)))
    pagos_validos = [pago for pago in pagos if not pago["anulado"]]
    total_pagos = sum(float(pago["monto_usd"]) for pago in pagos_validos)
    saldo_pendiente = query(
        """SELECT COALESCE(SUM(CASE WHEN estado='activa' AND saldo_usd > 0
                                    THEN saldo_usd ELSE 0 END),0) AS total
             FROM v_deudas WHERE substr(fecha,1,10) BETWEEN ? AND ?""",
        (desde, hasta), one=True,
    )
    por_vendedor = query(
        """SELECT u.id, u.nombre, COUNT(v.id) AS n,
                  COALESCE(SUM(v.total_usd),0) AS total
             FROM usuarios u
             LEFT JOIN ventas v ON v.vendedor_id=u.id AND v.estado='aprobada'
              AND substr(v.fecha,1,10) BETWEEN ? AND ?
            WHERE u.rol='vendedor' GROUP BY u.id
            ORDER BY total DESC, u.nombre""",
        (desde, hasta),
    )
    por_cliente = query(
        """SELECT c.id, c.nombre, COUNT(v.id) AS n,
                  COALESCE(SUM(v.total_usd),0) AS total
             FROM clientes c
             JOIN ventas v ON v.cliente_id=c.id AND v.estado='aprobada'
              AND substr(v.fecha,1,10) BETWEEN ? AND ?
            GROUP BY c.id ORDER BY total DESC, c.nombre""",
        (desde, hasta),
    )
    productos = query(
        """SELECT p.codigo, p.nombre, SUM(d.cantidad) AS cant
             FROM venta_detalles d
             JOIN ventas v ON v.id=d.venta_id
             JOIN productos p ON p.id=d.producto_id
            WHERE v.estado='aprobada' AND substr(v.fecha,1,10) BETWEEN ? AND ?
            GROUP BY p.id ORDER BY cant DESC, p.nombre""",
        (desde, hasta),
    )
    precios_detalle, comparacion_precios = _reporte_precios(desde, hasta)
    ventas = query(
        """SELECT v.id, v.numero, v.fecha, v.estado, v.tipo_pago, v.total_usd,
                  v.total_usd AS total_socio, v.cliente_id, c.nombre AS cliente,
                  v.vendedor_id, u.nombre AS vendedor,
                  COALESCE(saldo.saldo,0) AS saldo_pendiente
             FROM ventas v
             JOIN clientes c ON c.id=v.cliente_id
             JOIN usuarios u ON u.id=v.vendedor_id
             LEFT JOIN (
                 SELECT venta_id, SUM(CASE WHEN estado='activa' AND saldo_usd > 0
                                           THEN saldo_usd ELSE 0 END) AS saldo
                   FROM v_deudas WHERE venta_id IS NOT NULL GROUP BY venta_id
             ) saldo ON saldo.venta_id=v.id
            WHERE substr(v.fecha,1,10) BETWEEN ? AND ?
            ORDER BY v.fecha DESC, v.id DESC""",
        (desde, hasta),
    )
    deudas = query(
        """SELECT d.id, d.venta_id, d.fecha, d.concepto, d.estado,
                  d.monto_usd AS monto_socio, d.saldo_usd AS saldo_socio,
                  d.cliente_id, d.cliente_nombre AS cliente,
                  d.vendedor_id, d.vendedor_nombre AS vendedor
             FROM v_deudas d
            WHERE substr(d.fecha,1,10) BETWEEN ? AND ?
            ORDER BY d.fecha DESC, d.id DESC""",
        (desde, hasta),
    )
    serie, granularidad = _reportes_serie(desde, hasta, pagos, None)
    return {
        "resumen": resumen,
        "resumen_anual": resumen_anual,
        "pagos": pagos,
        "pagos_validos": pagos_validos,
        "total_pagos": total_pagos,
        "saldo_pendiente": float(saldo_pendiente["total"]),
        "por_vendedor": por_vendedor,
        "por_cliente": por_cliente,
        "productos": productos,
        "precios_detalle": precios_detalle,
        "comparacion_precios": comparacion_precios,
        "ventas": ventas,
        "deudas": deudas,
        "serie": serie,
        "granularidad": granularidad,
    }


def _responder_reporte(contexto, socio, modo, desde, hasta):
    exportar = request.args.get("export")
    if exportar:
        if exportar not in ("xlsx", "pdf"):
            abort(400, "El formato de exportación no es válido.")
        vista = "general" if socio == "General" else socio.lower()
        return responder_exportacion(
            exportar, f"reporte_{vista}_{desde}_{hasta}",
            "Reporte de ventas - Venta general" if socio == "General"
            else f"Reporte de ventas - {socio}",
            _periodo_texto(modo, desde, hasta),
            _secciones_reporte(contexto, socio),
        )
    return render_template("admin/reportes.html", **contexto)


@bp.route("/reportes")
@roles_required("admin")
def reportes():
    modo, anio, mes, dia, fecha_desde, fecha_hasta = _reportes_periodo()
    desde, hasta = fecha_desde.isoformat(), fecha_hasta.isoformat()
    socio = request.args.get("socio", "General")
    if socio not in VISTAS_REPORTE:
        abort(400, "La vista de reporte seleccionada no es válida.")

    if socio == "General":
        contexto = _reporte_general(
            desde, hasta, f"{anio}-01-01", f"{anio}-12-31"
        )
        contexto.update(
            modo=modo, anio=anio, mes=mes, dia=dia, desde=desde, hasta=hasta,
            socio=socio, socios=VISTAS_REPORTE, anios=_reportes_anios(),
            meses=MESES_REPORTE, cantidad_pagos=len(contexto["pagos_validos"]),
        )
        return _responder_reporte(contexto, socio, modo, desde, hasta)

    inicio_anio, fin_anio = f"{anio}-01-01", f"{anio}-12-31"
    consulta_resumen = _participacion_productos_socio_cte() + (
        """SELECT COUNT(*) AS registradas,
                  COALESCE(SUM(CASE WHEN v.estado='aprobada' THEN 1 ELSE 0 END),0) AS aprobadas,
                  COALESCE(SUM(CASE WHEN v.estado='aprobada'
                                    THEN v.total_usd * ps.proporcion ELSE 0 END),0) AS vendido
             FROM ventas v JOIN participacion_socio ps ON ps.venta_id = v.id
            WHERE ps.contiene=1 AND substr(v.fecha,1,10) BETWEEN ? AND ?"""
    )
    resumen = query(consulta_resumen, (socio, socio, desde, hasta), one=True)
    resumen_anual = query(
        consulta_resumen, (socio, socio, inicio_anio, fin_anio), one=True
    )
    pagos = list(reversed(_historial_cobros(desde, hasta, socio)))
    pagos_validos = [p for p in pagos if not p["anulado"]]
    total_pagos = sum(float(p["monto_usd"]) for p in pagos_validos)
    saldo_pendiente = query(
        _participacion_productos_socio_cte()
        + """SELECT COALESCE(SUM(CASE WHEN d.estado='activa' AND d.saldo_usd > 0
                                      THEN d.saldo_usd * ps.proporcion ELSE 0 END),0) AS total
               FROM v_deudas d JOIN participacion_socio ps ON ps.venta_id=d.venta_id
              WHERE ps.contiene=1 AND substr(d.fecha,1,10) BETWEEN ? AND ?""",
        (socio, socio, desde, hasta), one=True,
    )
    por_vendedor = query(
        _participacion_productos_socio_cte()
        + """SELECT u.id, u.nombre,
                    COUNT(DISTINCT CASE WHEN ps.contiene=1 THEN v.id END) AS n,
                    COALESCE(SUM(CASE WHEN ps.contiene=1
                                      THEN v.total_usd * ps.proporcion ELSE 0 END),0) AS total
               FROM usuarios u
               LEFT JOIN ventas v ON v.vendedor_id=u.id AND v.estado='aprobada'
                AND substr(v.fecha,1,10) BETWEEN ? AND ?
               LEFT JOIN participacion_socio ps ON ps.venta_id=v.id AND ps.contiene=1
              WHERE u.rol='vendedor' GROUP BY u.id ORDER BY total DESC, u.nombre""",
        (socio, socio, desde, hasta),
    )
    por_cliente = query(
        _participacion_productos_socio_cte()
        + """SELECT c.id, c.nombre, COUNT(DISTINCT v.id) AS n,
                    COALESCE(SUM(v.total_usd * ps.proporcion),0) AS total
               FROM clientes c JOIN ventas v ON v.cliente_id=c.id AND v.estado='aprobada'
               JOIN participacion_socio ps ON ps.venta_id=v.id AND ps.contiene=1
              WHERE substr(v.fecha,1,10) BETWEEN ? AND ?
              GROUP BY c.id ORDER BY total DESC, c.nombre""",
        (socio, socio, desde, hasta),
    )
    productos = query(
        """SELECT p.codigo, p.nombre, SUM(d.cantidad) AS cant FROM venta_detalles d
             JOIN ventas v ON v.id = d.venta_id JOIN productos p ON p.id = d.producto_id
            WHERE v.estado='aprobada' AND substr(v.fecha,1,10) BETWEEN ? AND ?
              AND p.propietario=?
            GROUP BY p.id ORDER BY cant DESC, p.nombre""", (desde, hasta, socio))
    precios_detalle, comparacion_precios = _reporte_precios(desde, hasta, socio)
    ventas = query(
        _participacion_productos_socio_cte()
        + """SELECT v.id, v.numero, v.fecha, v.estado, v.tipo_pago, v.total_usd,
                  v.total_usd * ps.proporcion AS total_socio,
                  v.cliente_id, c.nombre AS cliente, v.vendedor_id, u.nombre AS vendedor,
                  COALESCE(saldo.saldo,0) * ps.proporcion AS saldo_pendiente
             FROM ventas v JOIN clientes c ON c.id=v.cliente_id
             JOIN usuarios u ON u.id=v.vendedor_id
             JOIN participacion_socio ps ON ps.venta_id=v.id AND ps.contiene=1
             LEFT JOIN (
                 SELECT venta_id, SUM(CASE WHEN estado='activa' AND saldo_usd > 0
                                           THEN saldo_usd ELSE 0 END) AS saldo
                   FROM v_deudas WHERE venta_id IS NOT NULL GROUP BY venta_id
             ) saldo ON saldo.venta_id=v.id
            WHERE substr(v.fecha,1,10) BETWEEN ? AND ?
            ORDER BY v.fecha DESC, v.id DESC""", (socio, socio, desde, hasta))
    deudas = query(
        _participacion_productos_socio_cte()
        + """SELECT d.id, d.venta_id, d.fecha, d.concepto, d.estado,
                  d.monto_usd * ps.proporcion AS monto_socio,
                  d.saldo_usd * ps.proporcion AS saldo_socio,
                  d.cliente_id, d.cliente_nombre AS cliente,
                  d.vendedor_id, d.vendedor_nombre AS vendedor
             FROM v_deudas d
             JOIN participacion_socio ps ON ps.venta_id=d.venta_id AND ps.contiene=1
            WHERE substr(d.fecha,1,10) BETWEEN ? AND ?
            ORDER BY d.fecha DESC, d.id DESC""", (socio, socio, desde, hasta))
    serie, granularidad = _reportes_serie(desde, hasta, pagos, socio)
    contexto = dict(
        modo=modo, anio=anio, mes=mes, dia=dia, desde=desde, hasta=hasta, socio=socio,
        socios=VISTAS_REPORTE,
        anios=_reportes_anios(), meses=MESES_REPORTE,
        resumen=resumen, total_pagos=total_pagos, cantidad_pagos=len(pagos_validos),
        resumen_anual=resumen_anual,
        saldo_pendiente=float(saldo_pendiente["total"]),
        pagos=pagos, ventas=ventas, deudas=deudas, por_vendedor=por_vendedor,
        por_cliente=por_cliente, productos=productos, precios_detalle=precios_detalle,
        comparacion_precios=comparacion_precios,
        serie=serie, granularidad=granularidad,
    )
    return _responder_reporte(contexto, socio, modo, desde, hasta)


@bp.route("/facturas-pagadas")
@roles_required("admin")
def facturas_pagadas():
    modo, anio, mes, dia, fecha_desde, fecha_hasta = _reportes_periodo()
    desde, hasta = fecha_desde.isoformat(), fecha_hasta.isoformat()
    vendedores = query(
        "SELECT id, nombre FROM usuarios WHERE rol='vendedor' ORDER BY nombre"
    )
    vendedor_seleccionado = request.args.get("vendedor_id", "").strip()
    if vendedor_seleccionado:
        try:
            vendedor_id = int(vendedor_seleccionado)
        except ValueError:
            abort(400, "El vendedor seleccionado no es válido.")
        vendedor = next((v for v in vendedores if v["id"] == vendedor_id), None)
        if vendedor is None:
            abort(400, "El vendedor seleccionado no existe.")
    else:
        vendedor_id = None
        vendedor = None

    filas = _facturas_pagadas(desde, hasta, vendedor_id)
    total = sum(float(fila["total_usd"]) for fila in filas)
    por_vendedor = defaultdict(lambda: {"cantidad": 0, "total": 0.0})
    for fila in filas:
        grupo = por_vendedor[fila["vendedor"]]
        grupo["cantidad"] += 1
        grupo["total"] += float(fila["total_usd"])
    resumen_vendedores = [
        {"nombre": nombre, "cantidad": grupo["cantidad"], "total": round(grupo["total"], 2)}
        for nombre, grupo in sorted(por_vendedor.items(), key=lambda item: item[0].casefold())
    ]

    exportar = request.args.get("export")
    if exportar:
        if exportar not in ("xlsx", "pdf"):
            abort(400, "El formato de exportación no es válido.")
        titulo = "Facturas pagadas al 100%"
        vendedor_etiqueta = vendedor["nombre"] if vendedor else "Todos"
        secciones = [
            _seccion("Resumen", ["Indicador", "Valor"], [
                ["Vendedor", vendedor_etiqueta],
                ["Facturas pagadas al 100%", len(filas)],
                ["Total facturado USD", round(total, 2)],
            ]),
            _seccion("Totales por vendedor", [
                "Vendedor", "Facturas pagadas al 100%", "Total facturado USD",
            ], [[r["nombre"], r["cantidad"], r["total"]] for r in resumen_vendedores]),
            _seccion("Detalle de facturas", [
                "Fecha de pago total", "Fecha de factura", "Factura", "Cliente",
                "Vendedor", "Tipo de pago", "Total USD",
            ], [[
                fila["fecha_pago_total"], fila["fecha_factura"], fila["numero"],
                fila["cliente"], fila["vendedor"],
                "Crédito" if fila["tipo_pago"] == "credito" else "Contado",
                float(fila["total_usd"]),
            ] for fila in filas]),
        ]
        return responder_exportacion(
            exportar, f"facturas_pagadas_{desde}_{hasta}",
            titulo, _periodo_texto(modo, desde, hasta), secciones,
        )

    return render_template(
        "admin/facturas_pagadas.html",
        modo=modo, anio=anio, mes=mes, dia=dia, desde=desde, hasta=hasta,
        anios=_reportes_anios(), meses=MESES_REPORTE, vendedores=vendedores,
        vendedor_id=vendedor_seleccionado, vendedor=vendedor,
        filas=filas, total=round(total, 2), cantidad=len(filas),
        resumen_vendedores=resumen_vendedores,
        periodo_etiqueta=_periodo_texto(modo, desde, hasta),
    )


@bp.route("/kpis")
@roles_required("admin")
def kpis():
    modo, anio, mes, dia, fecha_desde, fecha_hasta = _reportes_periodo()
    desde, hasta = fecha_desde.isoformat(), fecha_hasta.isoformat()
    if modo == "anio":
        periodo_etiqueta = str(anio)
    elif modo == "mes":
        periodo_etiqueta = f"{MESES_REPORTE[mes - 1]} {anio}"
    elif modo == "dia":
        periodo_etiqueta = fecha_desde.strftime("%d/%m/%Y")
    else:
        periodo_etiqueta = (
            f"{fecha_desde.strftime('%d/%m/%Y')} al "
            f"{fecha_hasta.strftime('%d/%m/%Y')}"
        )
    datos = resumen_kpis_mensuales(desde, hasta)
    exportar = request.args.get("export")
    if exportar:
        if exportar not in ("xlsx", "pdf"):
            abort(400, "El formato de exportación no es válido.")
        return responder_exportacion(
            exportar, f"kpi_{desde}_{hasta}", "Indicadores KPI",
            _periodo_texto(modo, desde, hasta), _secciones_kpi(datos),
        )
    return render_template(
        "admin/kpis.html", modo=modo, anio=anio, mes=mes, dia=dia,
        desde=desde, hasta=hasta, anios=_reportes_anios(),
        meses=MESES_REPORTE, periodo_etiqueta=periodo_etiqueta, datos=datos,
    )


@bp.route("/auditoria")
@roles_required("admin")
def auditoria():
    desde = request.args.get("desde") or (datetime.strptime(hoy(), "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")
    hasta = request.args.get("hasta") or hoy()
    filas = query("""SELECT a.*, u.nombre AS usuario FROM auditoria a LEFT JOIN usuarios u ON u.id = a.usuario_id
                      WHERE substr(a.fecha,1,10) BETWEEN ? AND ? ORDER BY a.id DESC LIMIT 2000""", (desde, hasta))
    exportar = request.args.get("export")
    if exportar:
        if exportar not in ("xlsx", "pdf"):
            abort(400, "El formato de exportación no es válido.")
        return responder_exportacion(
            exportar, f"auditoria_{desde}_{hasta}", "Auditoría",
            f"{desde} al {hasta}", [
                _seccion("Registros", ["Fecha", "Usuario", "Acción", "Detalle"], [[
                    fila["fecha"], fila["usuario"] or "—", fila["accion"], fila["detalle"],
                ] for fila in filas]),
            ],
        )
    return render_template("admin/auditoria.html", filas=filas, desde=desde, hasta=hasta)



def _historial_anios():
    consulta = """
        SELECT DISTINCT substr(fecha,1,4) AS anio
        FROM (
            SELECT fecha FROM ventas
            UNION ALL SELECT fecha FROM deudas
            UNION ALL SELECT fecha FROM abonos
            UNION ALL SELECT fecha FROM movimientos_stock
            UNION ALL SELECT fecha FROM auditoria
        )
        WHERE fecha IS NOT NULL
        ORDER BY anio DESC
    """
    anios = {int(fila["anio"]) for fila in query(consulta)}
    anios.add(int(hoy()[:4]))
    return sorted(anios, reverse=True)


def _historial_meses(anio):
    nombres_meses = (
        "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
        "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
    )
    rows = query(
        """
        SELECT substr(fecha,1,7) AS periodo,
               COALESCE(SUM(CASE WHEN estado='aprobada' THEN total_usd ELSE 0 END), 0) AS vendido
        FROM ventas
        WHERE substr(fecha,1,4) = ?
        GROUP BY substr(fecha,1,7)
        ORDER BY periodo DESC
        """,
        (str(anio),),
    )
    mapa = {fila["periodo"]: float(fila["vendido"]) for fila in rows}
    cobros = query(
        """SELECT substr(fecha,1,7) AS periodo, SUM(monto) AS cobrado
             FROM (
                 SELECT COALESCE(fecha_aprobacion, fecha) AS fecha, total_usd AS monto
                   FROM ventas
                  WHERE estado='aprobada' AND tipo_pago='contado' AND pagada=1
                 UNION ALL
                 SELECT fecha, monto_usd AS monto FROM abonos WHERE anulado=0
             ) pagos
            WHERE substr(fecha,1,4)=?
            GROUP BY substr(fecha,1,7)""",
        (str(anio),),
    )
    mapa_cobros = {fila["periodo"]: float(fila["cobrado"]) for fila in cobros}
    meses = []
    for numero in range(1, 13):
        periodo = f"{anio}-{numero:02d}"
        meses.append({
            "periodo": periodo,
            "label": nombres_meses[numero - 1],
            "vendido": mapa.get(periodo, 0.0),
            "cobrado": mapa_cobros.get(periodo, 0.0),
        })
    return list(reversed(meses))


def _historial_dias(periodo):
    actividad = query(
        """
        SELECT substr(fecha,1,10) AS dia,tipo
        FROM (
            SELECT fecha,'ventas' AS tipo FROM ventas
            UNION ALL SELECT COALESCE(fecha_aprobacion,fecha),'cobros'
              FROM ventas WHERE estado='aprobada' AND tipo_pago='contado' AND pagada=1
            UNION ALL SELECT fecha,'cobros' FROM abonos
            UNION ALL SELECT fecha,'deudas' FROM deudas
            UNION ALL SELECT fecha,'inventario' FROM movimientos_stock
            UNION ALL SELECT fecha,'auditoria' FROM auditoria
        ) actividad
        WHERE fecha IS NOT NULL AND substr(fecha,1,7)=?
        ORDER BY dia DESC,tipo
        """,
        (periodo,),
    )
    tipos_por_dia = {}
    for fila in actividad:
        tipos_por_dia.setdefault(fila["dia"], set()).add(fila["tipo"])
    ventas = query(
        """SELECT substr(fecha,1,10) AS dia, SUM(total_usd) AS vendido
             FROM ventas WHERE estado='aprobada' AND substr(fecha,1,7)=?
            GROUP BY substr(fecha,1,10)""",
        (periodo,),
    )
    cobros = query(
        """SELECT substr(fecha,1,10) AS dia, SUM(monto) AS cobrado
             FROM (
                 SELECT COALESCE(fecha_aprobacion, fecha) AS fecha, total_usd AS monto
                   FROM ventas
                  WHERE estado='aprobada' AND tipo_pago='contado' AND pagada=1
                 UNION ALL
                 SELECT fecha, monto_usd AS monto FROM abonos WHERE anulado=0
             ) pagos
            WHERE substr(fecha,1,7)=?
            GROUP BY substr(fecha,1,10)""",
        (periodo,),
    )
    ventas_por_dia = {fila["dia"]: float(fila["vendido"]) for fila in ventas}
    cobros_por_dia = {fila["dia"]: float(fila["cobrado"]) for fila in cobros}
    ultimo_dia = calendar.monthrange(int(periodo[:4]), int(periodo[5:7]))[1]
    lista = []
    for dia in range(1, ultimo_dia + 1):
        fecha = f"{periodo}-{dia:02d}"
        lista.append({
            "dia": dia,
            "fecha": fecha,
            "vendido": ventas_por_dia.get(fecha, 0.0),
            "cobrado": cobros_por_dia.get(fecha, 0.0),
            "activo": fecha in tipos_por_dia,
            "tipos": tipos_por_dia.get(fecha, set()),
            "label": datetime.strptime(fecha, "%Y-%m-%d").strftime("%d/%m/%Y"),
        })
    return list(reversed(lista))


def _historial_cobros(desde, hasta, socio=None):
    if socio is not None:
        return query(
            _participacion_productos_socio_cte()
            + """SELECT fecha, cliente, cliente_id, vendedor_id, vendedor, registrado_por,
                        tipo, referencia, monto_usd, monto_completo_usd, metodo, anulado,
                        venta_id, deuda_id, abono_id
                   FROM (
                       SELECT COALESCE(v.fecha_aprobacion, v.fecha) AS fecha, c.nombre AS cliente,
                              c.id AS cliente_id, v.vendedor_id AS vendedor_id,
                              u.nombre AS vendedor, COALESCE(a.nombre, u.nombre) AS registrado_por,
                              'Venta de contado' AS tipo, v.numero AS referencia,
                              v.total_usd * ps.proporcion AS monto_usd,
                              v.total_usd AS monto_completo_usd,
                              v.metodo_pago AS metodo, 0 AS anulado,
                              v.id AS venta_id, NULL AS deuda_id, NULL AS abono_id
                         FROM ventas v
                         JOIN participacion_socio ps ON ps.venta_id = v.id AND ps.contiene = 1
                         JOIN clientes c ON c.id = v.cliente_id
                         JOIN usuarios u ON u.id = v.vendedor_id
                         LEFT JOIN usuarios a ON a.id = v.aprobado_por
                        WHERE v.estado='aprobada' AND v.tipo_pago='contado' AND v.pagada=1
                          AND substr(COALESCE(v.fecha_aprobacion, v.fecha),1,10) BETWEEN ? AND ?
                       UNION ALL
                       SELECT a.fecha, c.nombre AS cliente, c.id AS cliente_id,
                              d.vendedor_id AS vendedor_id, owner.nombre AS vendedor,
                              collector.nombre AS registrado_por, 'Abono' AS tipo,
                              COALESCE(NULLIF(a.referencia,''), v.numero, d.concepto) AS referencia,
                              a.monto_usd * ps.proporcion AS monto_usd,
                              a.monto_usd AS monto_completo_usd,
                              a.metodo, a.anulado, d.venta_id AS venta_id,
                              d.id AS deuda_id, a.id AS abono_id
                         FROM abonos a JOIN deudas d ON d.id = a.deuda_id
                         JOIN participacion_socio ps ON ps.venta_id = d.venta_id AND ps.contiene = 1
                         JOIN clientes c ON c.id = d.cliente_id
                         JOIN usuarios owner ON owner.id = d.vendedor_id
                         LEFT JOIN usuarios collector ON collector.id = a.registrado_por
                         LEFT JOIN ventas v ON v.id = d.venta_id
                        WHERE d.venta_id IS NOT NULL
                          AND substr(a.fecha,1,10) BETWEEN ? AND ?
                   ) cobros
                  ORDER BY fecha, referencia""",
            (socio, socio, desde, hasta, desde, hasta),
        )
    return query(
        """SELECT fecha, cliente, cliente_id, vendedor_id, vendedor, registrado_por, tipo, referencia,
                  monto_usd, metodo, anulado, venta_id, deuda_id, abono_id
             FROM (
                 SELECT COALESCE(v.fecha_aprobacion, v.fecha) AS fecha, c.nombre AS cliente,
                        c.id AS cliente_id,
                        v.vendedor_id AS vendedor_id,
                        u.nombre AS vendedor, COALESCE(a.nombre, u.nombre) AS registrado_por,
                        'Venta de contado' AS tipo, v.numero AS referencia,
                        v.total_usd AS monto_usd, v.metodo_pago AS metodo, 0 AS anulado,
                        v.id AS venta_id, NULL AS deuda_id, NULL AS abono_id
                   FROM ventas v JOIN clientes c ON c.id=v.cliente_id
                   JOIN usuarios u ON u.id=v.vendedor_id
                   LEFT JOIN usuarios a ON a.id=v.aprobado_por
                  WHERE v.estado='aprobada' AND v.tipo_pago='contado' AND v.pagada=1
                    AND substr(COALESCE(v.fecha_aprobacion, v.fecha),1,10) BETWEEN ? AND ?
                 UNION ALL
                 SELECT a.fecha, c.nombre AS cliente, c.id AS cliente_id,
                        d.vendedor_id AS vendedor_id,
                        owner.nombre AS vendedor,
                        collector.nombre AS registrado_por, 'Abono' AS tipo,
                        COALESCE(NULLIF(a.referencia,''), v.numero, d.concepto) AS referencia,
                        a.monto_usd, a.metodo, a.anulado,
                        d.venta_id AS venta_id, d.id AS deuda_id, a.id AS abono_id
                   FROM abonos a JOIN deudas d ON d.id=a.deuda_id
                   JOIN clientes c ON c.id=d.cliente_id
                   JOIN usuarios owner ON owner.id=d.vendedor_id
                   LEFT JOIN usuarios collector ON collector.id=a.registrado_por
                   LEFT JOIN ventas v ON v.id=d.venta_id
                  WHERE substr(a.fecha,1,10) BETWEEN ? AND ?
             ) cobros
            ORDER BY fecha, referencia""",
        (desde, hasta, desde, hasta),
    )


def _historial_detalle_periodo(desde_fecha, hasta_fecha):
    desde_fecha = desde_fecha[:10]
    hasta_fecha = hasta_fecha[:10]
    movs = query(
        """SELECT m.producto_id,m.usuario_id,m.fecha,p.codigo,p.nombre,m.tipo,m.cantidad,
                  m.stock_resultante,m.motivo,u.nombre usuario
           FROM movimientos_stock m JOIN productos p ON p.id=m.producto_id LEFT JOIN usuarios u ON u.id=m.usuario_id
           WHERE substr(m.fecha,1,10) BETWEEN ? AND ? ORDER BY m.fecha,m.id""",
        (desde_fecha, hasta_fecha),
    )
    aud = query(
        """SELECT a.fecha,u.nombre usuario,a.accion,a.detalle FROM auditoria a
            LEFT JOIN usuarios u ON u.id=a.usuario_id
            WHERE substr(a.fecha,1,10) BETWEEN ? AND ? ORDER BY a.fecha,a.id""",
        (desde_fecha, hasta_fecha),
    )
    ventas = query(
        """SELECT v.id AS venta_id,v.cliente_id,v.vendedor_id,d.producto_id,
            v.fecha,v.numero,c.nombre cliente,u.nombre vendedor,v.estado,v.total_usd,
            v.moneda,d.cantidad,d.precio_unit,d.subtotal,p.codigo,p.nombre producto,p.unidad
            FROM ventas v JOIN clientes c ON c.id=v.cliente_id JOIN usuarios u ON u.id=v.vendedor_id
            JOIN venta_detalles d ON d.venta_id=v.id JOIN productos p ON p.id=d.producto_id
            WHERE substr(v.fecha,1,10) BETWEEN ? AND ? ORDER BY v.fecha,v.id,d.id""",
        (desde_fecha, hasta_fecha),
    )
    deudas = query(
        """SELECT d.id AS deuda_id,d.cliente_id,d.venta_id,d.vendedor_id,
            d.fecha,c.nombre cliente,u.nombre vendedor,d.concepto,d.monto_usd,d.vencimiento,d.estado,
            COALESCE((SELECT SUM(a.monto_usd) FROM abonos a WHERE a.deuda_id=d.id AND a.anulado=0),0) abonado
            FROM deudas d JOIN clientes c ON c.id=d.cliente_id JOIN usuarios u ON u.id=d.vendedor_id
            WHERE substr(d.fecha,1,10) BETWEEN ? AND ? ORDER BY d.fecha,d.id""",
        (desde_fecha, hasta_fecha),
    )
    cobros = _historial_cobros(desde_fecha[:10], hasta_fecha[:10])
    total_ventas = query(
        """SELECT COALESCE(SUM(total_usd),0) AS total FROM ventas
            WHERE estado='aprobada' AND substr(fecha,1,10) BETWEEN ? AND ?""",
        (desde_fecha, hasta_fecha),
        one=True,
    )["total"]
    return {
        "movs": movs,
        "aud": aud,
        "ventas": ventas,
        "deudas": deudas,
        "cobros": cobros,
        "total_ventas": float(total_ventas),
        "total_cobrado": sum(float(c["monto_usd"]) for c in cobros if not c["anulado"]),
    }


def _historial_detalle(fecha):
    return _historial_detalle_periodo(fecha, fecha)


def _historial_filtro_vacio(detalle, tipo):
    claves = {
        "ventas": "ventas",
        "cobros": "cobros",
        "deudas": "deudas",
        "inventario": "movs",
        "auditoria": "aud",
    }
    if tipo == "todo":
        return not any(detalle[clave] for clave in claves.values())
    return not detalle[claves[tipo]]


@bp.route("/historiales")
@roles_required("admin")
def historiales():
    return render_template(
        "admin/historiales.html",
        archivos=[],
        nivel="anios",
        anios=_historial_anios(),
    )


@bp.route("/historiales/<int:anio>")
@roles_required("admin")
def historiales_anio(anio):
    archivos = query("SELECT * FROM archivos_historicos ORDER BY generado DESC LIMIT 500")
    meses = _historial_meses(anio)
    return render_template(
        "admin/historiales.html",
        archivos=archivos,
        detalle=None,
        nivel="anio",
        anio=anio,
        anios=_historial_anios(),
        meses=meses,
        mes=None,
        dia=None,
        total_ventas=sum(float(m["vendido"]) for m in meses),
        total_cobrado=sum(float(m["cobrado"]) for m in meses),
    )


@bp.route("/historiales/<int:anio>/<int:mes>")
@roles_required("admin")
def historiales_mes(anio, mes):
    if mes < 1 or mes > 12:
        abort(404)
    filtro_tipo = _historial_filtro_actual()
    periodo = f"{anio}-{mes:02d}"
    fecha_filtro = request.args.get("fecha", "").strip()
    if fecha_filtro:
        try:
            fecha_seleccionada = datetime.strptime(fecha_filtro, "%Y-%m-%d")
        except ValueError:
            abort(400, "Selecciona una fecha válida.")
        if fecha_seleccionada.strftime("%Y-%m") != periodo:
            abort(400, "La fecha seleccionada debe pertenecer al mes abierto.")
        return redirect(url_for(
            "admin.historiales_dia",
            anio=anio,
            mes=mes,
            dia=fecha_seleccionada.day,
            tipo=filtro_tipo,
        ))
    archivos = query("SELECT * FROM archivos_historicos ORDER BY generado DESC LIMIT 500")
    dias = _historial_dias(periodo)
    dias_visibles = [
        dia for dia in dias
        if filtro_tipo == "todo" or filtro_tipo in dia["tipos"]
    ]
    vendido = sum(float(d["vendido"]) for d in dias if d["activo"])
    cobrado = sum(float(d["cobrado"]) for d in dias if d["activo"])
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    detalle_mes = _historial_detalle_periodo(
        f"{periodo}-01",
        f"{periodo}-{ultimo_dia:02d}",
    )
    return render_template(
        "admin/historiales.html",
        archivos=archivos,
        detalle=None,
        nivel="mes",
        anio=anio,
        mes=mes,
        dia=None,
        meses=_historial_meses(anio),
        anios=_historial_anios(),
        dias=dias,
        total_ventas=vendido,
        total_cobrado=cobrado,
        actividad=detalle_mes,
        filtro_tipo=filtro_tipo,
        filtros_historial=HISTORIAL_FILTROS,
        dias_visibles=dias_visibles,
        filtro_vacio=_historial_filtro_vacio(detalle_mes, filtro_tipo),
        fecha_min=f"{periodo}-01",
        fecha_max=f"{periodo}-{ultimo_dia:02d}",
    )


@bp.route("/historiales/<int:anio>/<int:mes>/pdf")
@roles_required("admin")
def historial_pdf_mes(anio, mes):
    if mes < 1 or mes > 12:
        abort(404)
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    desde = f"{anio}-{mes:02d}-01"
    hasta = f"{anio}-{mes:02d}-{ultimo_dia:02d}"
    contenido = generar_pdf_historico_periodo(desde, hasta)
    nombre = f"historial_{anio}_{mes:02d}.pdf"
    return responder_pdf(contenido, nombre)


@bp.route("/historiales/<int:anio>/<int:mes>/<int:dia>")
@roles_required("admin")
def historiales_dia(anio, mes, dia):
    if mes < 1 or mes > 12 or dia < 1:
        abort(404)
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    if dia > ultimo_dia:
        abort(404)
    fecha = f"{anio}-{mes:02d}-{dia:02d}"
    filtro_tipo = _historial_filtro_actual()
    detalle = _historial_detalle(fecha)
    archivos = query("SELECT * FROM archivos_historicos ORDER BY generado DESC LIMIT 500")
    return render_template(
        "admin/historiales.html",
        archivos=archivos,
        detalle=detalle,
        nivel="dia",
        anio=anio,
        mes=mes,
        dia=dia,
        fecha=fecha,
        meses=_historial_meses(anio),
        anios=_historial_anios(),
        dias=_historial_dias(f"{anio}-{mes:02d}"),
        total_ventas=detalle["total_ventas"],
        total_cobrado=detalle["total_cobrado"],
        filtro_tipo=filtro_tipo,
        filtros_historial=HISTORIAL_FILTROS,
        actividad=detalle,
        filtro_vacio=_historial_filtro_vacio(detalle, filtro_tipo),
    )


@bp.route("/historiales/<int:anio>/<int:mes>/<int:dia>/pdf")
@roles_required("admin")
def historial_pdf_dia(anio, mes, dia):
    if mes < 1 or mes > 12 or dia < 1:
        abort(404)
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    if dia > ultimo_dia:
        abort(404)
    fecha = f"{anio}-{mes:02d}-{dia:02d}"
    contenido = generar_pdf_historico_periodo(fecha, fecha)
    return responder_pdf(contenido, f"historial_{fecha}.pdf")


@bp.route("/historiales/generar", methods=["POST"])
@roles_required("admin")
def historial_generar():
    try:
        archivo, _ = generar_archivo_diario(g.user["id"])
    except Exception as exc:
        current_app.logger.exception("Falló la generación del archivo histórico")
        aviso("No se pudo generar el PDF; revisa los registros del servidor.", "error")
        return redirect(url_for("admin.historiales"))
    return redirect(url_for("admin.historial_descargar", archivo_id=archivo["id"]))


@bp.route("/historiales/<int:archivo_id>/descargar")
@roles_required("admin")
def historial_descargar(archivo_id):
    fila = query("SELECT * FROM archivos_historicos WHERE id=? AND estado='listo'", (archivo_id,), one=True)
    if not fila:
        abort(404)
    ruta = resolver_ruta_archivo_historico(fila["ruta"])
    carpeta = (Path(current_app.instance_path) / "archivos_historicos").resolve()
    if carpeta not in ruta.parents or not ruta.is_file():
        abort(404)
    return responder_pdf(ruta, ruta.name)
