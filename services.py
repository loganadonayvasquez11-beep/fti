"""Lógica de negocio: ventas, aprobación, stock, deudas y abonos.

Todas las funciones que modifican datos lanzan ValueError con un mensaje
en español cuando una regla de negocio no se cumple; las rutas lo muestran al usuario.
"""
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from flask import g

from db import get_db, query

from utils import ahora, hoy, parse_decimal_input, sumar_dias, to_float, to_int


# =================================================================== config
def get_config(clave, defecto=""):
    """Lee un parámetro de la tabla de configuración."""
    fila = query("SELECT valor FROM configuracion WHERE clave = ?", (clave,), one=True)
    return fila["valor"] if fila and fila["valor"] is not None else defecto


def set_config(clave, valor):
    """Guarda (o actualiza) un parámetro de configuración."""
    db = get_db()
    db.execute(
        "INSERT INTO configuracion(clave, valor) VALUES (?, ?) "
        "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor",
        (clave, str(valor)),
    )
    db.commit()


def tasa_actual():
    """El sistema factura solo en dólares: no hay conversión, la tasa siempre es 1."""
    return 1.0


def audit(accion, detalle=""):
    """Registra una acción en la auditoría con el usuario actual y guarda de inmediato."""
    db = get_db()
    uid = g.user["id"] if g.get("user") else None
    db.execute(
        "INSERT INTO auditoria (fecha, usuario_id, accion, detalle) VALUES (?,?,?,?)",
        (ahora(), uid, accion, detalle),
    )
    db.commit()


def a_usd(monto, moneda, tasa):
    """Todo se maneja en dólares: solo redondea el monto (moneda y tasa se conservan por compatibilidad)."""
    return round(monto, 2)


def total_cobrado_periodo(desde, hasta, vendedor_id=None):
    """Suma cobros recibidos por fecha de pago, no por fecha de creación de la venta."""
    filtro_venta = ""
    filtro_deuda = ""
    args = [desde, hasta]
    if vendedor_id is not None:
        filtro_venta = " AND v.vendedor_id = ?"
        filtro_deuda = " AND d.vendedor_id = ?"
        args.append(vendedor_id)
    args.extend((desde, hasta))
    if vendedor_id is not None:
        args.append(vendedor_id)
    fila = query(
        f"""SELECT COALESCE(SUM(monto), 0) AS total FROM (
                SELECT v.total_usd AS monto
                  FROM ventas v
                 WHERE v.estado='aprobada' AND v.tipo_pago='contado' AND v.pagada=1
                   AND substr(COALESCE(v.fecha_aprobacion, v.fecha),1,10) BETWEEN ? AND ?{filtro_venta}
                UNION ALL
                SELECT a.monto_usd AS monto
                  FROM abonos a JOIN deudas d ON d.id=a.deuda_id
                 WHERE a.anulado=0 AND substr(a.fecha,1,10) BETWEEN ? AND ?{filtro_deuda}
            ) cobros""",
        args,
        one=True,
    )
    return float(fila["total"])


def listar_cobros_periodo(desde, hasta, vendedor_id=None):
    """Lista las ventas de contado pagadas y los abonos válidos recibidos en un período."""
    filtro_venta = ""
    filtro_deuda = ""
    args = [desde, hasta]
    if vendedor_id is not None:
        filtro_venta = " AND v.vendedor_id = ?"
        filtro_deuda = " AND d.vendedor_id = ?"
        args.append(vendedor_id)
    args.extend((desde, hasta))
    if vendedor_id is not None:
        args.append(vendedor_id)
    return query(
        f"""SELECT fecha,fecha_origen,tipo,cliente,vendedor,registrado_por,
                   referencia,venta_numero,monto_usd,metodo,venta_id,deuda_id
              FROM (
                  SELECT COALESCE(v.fecha_aprobacion,v.fecha) AS fecha,
                         v.fecha AS fecha_origen,'Venta de contado' AS tipo,
                         c.nombre AS cliente,u.nombre AS vendedor,
                         COALESCE(aprobador.nombre,u.nombre) AS registrado_por,
                         v.numero AS referencia,v.numero AS venta_numero,v.total_usd AS monto_usd,
                         v.metodo_pago AS metodo,v.id AS venta_id,NULL AS deuda_id
                    FROM ventas v JOIN clientes c ON c.id=v.cliente_id
                    JOIN usuarios u ON u.id=v.vendedor_id
                    LEFT JOIN usuarios aprobador ON aprobador.id=v.aprobado_por
                   WHERE v.estado='aprobada' AND v.tipo_pago='contado' AND v.pagada=1
                     AND substr(COALESCE(v.fecha_aprobacion,v.fecha),1,10) BETWEEN ? AND ?{filtro_venta}
                  UNION ALL
                  SELECT a.fecha AS fecha,d.fecha AS fecha_origen,'Abono' AS tipo,
                         c.nombre AS cliente,owner.nombre AS vendedor,collector.nombre AS registrado_por,
                         COALESCE(NULLIF(a.referencia,''),v.numero,d.concepto) AS referencia,
                         v.numero AS venta_numero,
                         a.monto_usd AS monto_usd,a.metodo AS metodo,v.id AS venta_id,d.id AS deuda_id
                    FROM abonos a JOIN deudas d ON d.id=a.deuda_id
                    JOIN clientes c ON c.id=d.cliente_id
                    JOIN usuarios owner ON owner.id=d.vendedor_id
                    LEFT JOIN usuarios collector ON collector.id=a.registrado_por
                    LEFT JOIN ventas v ON v.id=d.venta_id
                   WHERE a.anulado=0 AND substr(a.fecha,1,10) BETWEEN ? AND ?{filtro_deuda}
              ) cobros
             ORDER BY fecha DESC,referencia""",
        args,
    )


# ============================================================ reglas de vendedor
def msg_sin_stock(vendedor_id, nombre, stock):
    """Mensaje de falta de existencia. El vendedor normal NO ve cantidades: solo si se agotó o no alcanza."""
    if es_vendedor_especial(vendedor_id):
        return f"Stock insuficiente de «{nombre}» (disponible: {stock:g})."
    if stock <= 0:
        return f"«{nombre}» se agotó: no hay más. Elige otro producto para continuar con la compra."
    return f"«{nombre}» no tiene existencias suficientes para esa cantidad. Reduce la cantidad o elige otro producto."


def es_vendedor_especial(vendedor_id):
    """True si el vendedor especial puede aprobar ventas y armar pedidos."""
    fila = query("SELECT tipo_vendedor FROM usuarios WHERE id = ?", (vendedor_id,), one=True)
    return bool(fila) and fila["tipo_vendedor"] == "especial"


def precio_lista(prod):
    """Precio base mayor de un producto en dólares."""
    return round(prod["precio_mayor_usd"], 2)


def _lineas_carrito(borrador, carrito):
    """Calcula las líneas actuales del carrito sin guardar ni modificar existencias."""
    db = get_db()
    lineas = []
    for pid, cant in carrito.items():
        prod = db.execute("SELECT * FROM productos WHERE id = ? AND activo = 1", (to_int(pid),)).fetchone()
        if prod is None:
            raise ValueError("Uno de los productos ya no está disponible en el catálogo.")
        if float(prod["stock"]) <= 0:
            raise ValueError(f"«{prod['nombre']}» no tiene existencias disponibles.")
        cant = to_float(cant)
        if not cant.is_integer() or cant <= 0:
            raise ValueError(f"La cantidad de «{prod['nombre']}» debe ser un número entero mayor que cero.")
        lista = precio_lista(prod)
        precio_guardado = (borrador.get("precios") or {}).get(str(pid), "")
        escrito = "" if precio_guardado is None else str(precio_guardado).strip()
        precio = parse_decimal_input(escrito, "El precio", lista) if escrito else lista
        lineas.append({"producto": prod, "cantidad": cant, "precio_lista": lista, "precio_unit": round(precio, 2),
                       "modificado": abs(precio - lista) > 0.004, "subtotal": round(cant * precio, 2),
                       "excede": cant > prod["stock"] + 1e-9, "agotado": prod["stock"] <= 0})
    if not lineas:
        raise ValueError("Tu carrito está vacío.")
    return lineas


def _descuento_porcentaje(valor):
    texto = "" if valor is None else str(valor).strip()
    if not texto:
        return 0
    if not re.fullmatch(r"\d+", texto):
        raise ValueError("El descuento debe ser un porcentaje entero entre 0 y 100.")
    porcentaje = int(texto)
    if porcentaje > 100:
        raise ValueError("El descuento debe estar entre 0% y 100%.")
    return porcentaje


def _monto_descuento(subtotal, porcentaje):
    return float(
        (Decimal(str(subtotal)) * Decimal(porcentaje) / Decimal(100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    )


def _totales_presupuesto(borrador, lineas):
    subtotal = round(sum(l["subtotal"] for l in lineas), 2)
    descuento_porcentaje = _descuento_porcentaje(borrador.get("descuento_porcentaje"))
    descuento = _monto_descuento(subtotal, descuento_porcentaje)
    total = round(subtotal - descuento, 2)
    return subtotal, descuento_porcentaje, descuento, total


def resumen_venta(vendedor_id, borrador, carrito, permitir_cliente_otro_vendedor=False):
    """Calcula SIN guardar lo que sería la venta (para la pantalla de confirmación).

    borrador: dict con cliente_id, tipo_pago, metodo_pago, cuota_inicial,
              descuento_porcentaje, nota y precios {producto_id: precio escrito a mano}.
    carrito : {producto_id: cantidad}.
    Lanza ValueError si falta algo (cliente, productos).
    """
    db = get_db()
    sql_cliente = "SELECT * FROM clientes WHERE id = ? AND activo = 1"
    args_cliente = [to_int(borrador.get("cliente_id"))]
    if not permitir_cliente_otro_vendedor:
        sql_cliente += " AND vendedor_id = ?"
        args_cliente.append(vendedor_id)
    cliente = db.execute(sql_cliente, args_cliente).fetchone()
    if cliente is None:
        raise ValueError("Selecciona un cliente válido de tu cartera.")
    moneda = "USD"
    tipo_pago = borrador.get("tipo_pago", "credito")
    if tipo_pago not in ("contado", "credito"):
        raise ValueError("Selecciona una forma de pago válida.")
    tasa = tasa_actual()
    lineas = _lineas_carrito(borrador, carrito)
    subtotal, descuento_porcentaje, descuento, total = _totales_presupuesto(borrador, lineas)
    total_usd = a_usd(total, moneda, tasa)
    cuota = round(parse_decimal_input(borrador.get("cuota_inicial"), "La cuota inicial", 0), 2) if tipo_pago == "credito" else 0.0
    if cuota > total + 0.005:
        raise ValueError("La cuota inicial no puede superar el total de la venta.")
    return {
        "cliente": cliente, "lineas": lineas, "tipo_pago": tipo_pago,
        "moneda": moneda, "tasa": tasa, "subtotal": subtotal,
        "descuento_porcentaje": descuento_porcentaje, "descuento": descuento, "total": total,
        "total_usd": total_usd, "cuota_inicial": cuota, "metodo_pago": borrador.get("metodo_pago", ""),
        "nota": borrador.get("nota", ""),
        "dias": dias_credito_para(cliente, total_usd) if tipo_pago == "credito" else 0,
        "auto": tipo_pago == "contado" and get_config("contado_requiere_aprobacion", "0") != "1",
    }


def resumen_presupuesto(vendedor_id, borrador, carrito, permitir_cliente_otro_vendedor=False):
    """Calcula los datos completos de una venta para un presupuesto, sin modificar stock."""
    return resumen_venta(vendedor_id, borrador, carrito, permitir_cliente_otro_vendedor)


def guardar_presupuesto(vendedor_id, borrador, carrito, presupuesto_id=None,
                        permitir_cliente_otro_vendedor=False):
    """Crea o actualiza un presupuesto del vendedor sin reservar ni descontar stock."""
    resumen = resumen_presupuesto(
        vendedor_id, borrador, carrito, permitir_cliente_otro_vendedor
    )
    db = get_db()
    ahora_txt = ahora()
    with db:
        if presupuesto_id is None:
            cur = db.execute(
                """INSERT INTO presupuestos
                   (vendedor_id, cliente_id, creado, actualizado, tipo_pago, metodo_pago,
                    cuota_inicial, subtotal, descuento_porcentaje, descuento, total, nota)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (vendedor_id, resumen["cliente"]["id"], ahora_txt, ahora_txt,
                 resumen["tipo_pago"], resumen["metodo_pago"], resumen["cuota_inicial"],
                 resumen["subtotal"], resumen["descuento_porcentaje"], resumen["descuento"],
                 resumen["total"],
                 resumen["nota"].strip()),
            )
            presupuesto_id = cur.lastrowid
        else:
            actual = db.execute(
                "SELECT id, venta_id FROM presupuestos WHERE id = ? AND vendedor_id = ?",
                (presupuesto_id, vendedor_id),
            ).fetchone()
            if actual is None or actual["venta_id"] is not None:
                raise ValueError("El presupuesto ya no existe o fue convertido en venta.")
            db.execute(
                """UPDATE presupuestos SET cliente_id = ?, actualizado = ?, tipo_pago = ?,
                   metodo_pago = ?, cuota_inicial = ?, subtotal = ?, descuento_porcentaje = ?,
                   descuento = ?, total = ?, nota = ?
                   WHERE id = ? AND vendedor_id = ? AND venta_id IS NULL""",
                (resumen["cliente"]["id"], ahora_txt, resumen["tipo_pago"], resumen["metodo_pago"],
                 resumen["cuota_inicial"], resumen["subtotal"], resumen["descuento_porcentaje"],
                 resumen["descuento"], resumen["total"], resumen["nota"].strip(),
                 presupuesto_id, vendedor_id),
            )
            db.execute("DELETE FROM presupuesto_detalles WHERE presupuesto_id = ?", (presupuesto_id,))

        for linea in resumen["lineas"]:
            producto = linea["producto"]
            db.execute(
                """INSERT INTO presupuesto_detalles
                   (presupuesto_id, producto_id, cantidad, precio_lista, precio_unit, modificado, subtotal)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (presupuesto_id, producto["id"], linea["cantidad"], linea["precio_lista"],
                 linea["precio_unit"], int(linea["modificado"]), linea["subtotal"]),
            )
    audit("presupuesto_guardado", f"presupuesto #{presupuesto_id} cliente={resumen['cliente']['nombre']}")
    return presupuesto_id


def presupuesto_vendedor(presupuesto_id, vendedor_id):
    """Devuelve un presupuesto con sus líneas si pertenece al vendedor."""
    db = get_db()
    presupuesto = db.execute(
        """SELECT p.*, c.nombre AS cliente, c.documento, c.telefono, c.direccion
             FROM presupuestos p JOIN clientes c ON c.id = p.cliente_id
            WHERE p.id = ? AND p.vendedor_id = ?""",
        (presupuesto_id, vendedor_id),
    ).fetchone()
    if presupuesto is None:
        return None
    lineas = db.execute(
        """SELECT d.*, p.codigo, p.nombre, p.unidad
             FROM presupuesto_detalles d JOIN productos p ON p.id = d.producto_id
            WHERE d.presupuesto_id = ? ORDER BY d.id""",
        (presupuesto_id,),
    ).fetchall()
    return {"presupuesto": presupuesto, "lineas": lineas}


def resumen_presupuesto_guardado(presupuesto_id, vendedor_id):
    """Construye los datos para PDF a partir de un presupuesto guardado."""
    guardado = presupuesto_vendedor(presupuesto_id, vendedor_id)
    if guardado is None:
        return None
    p = guardado["presupuesto"]
    cliente = {
        "id": p["cliente_id"], "nombre": p["cliente"], "documento": p["documento"],
        "telefono": p["telefono"], "direccion": p["direccion"],
    }
    return {
        "cliente": cliente,
        "lineas": [
            {
                "producto": {"codigo": l["codigo"], "nombre": l["nombre"]},
                "cantidad": l["cantidad"], "precio_unit": l["precio_unit"], "subtotal": l["subtotal"],
            }
            for l in guardado["lineas"]
        ],
        "tipo_pago": p["tipo_pago"], "dias": dias_credito_para(
            query("SELECT * FROM clientes WHERE id = ?", (p["cliente_id"],), one=True), p["total"]
        ) if p["tipo_pago"] == "credito" else 0,
        "cuota_inicial": p["cuota_inicial"], "metodo_pago": p["metodo_pago"],
        "subtotal": p["subtotal"], "descuento_porcentaje": p["descuento_porcentaje"],
        "descuento": p["descuento"], "total": p["total"],
        "moneda": "USD", "nota": p["nota"] or "",
    }


def eliminar_presupuesto(presupuesto_id, vendedor_id):
    """Elimina definitivamente un presupuesto aún no convertido en compra."""
    db = get_db()
    with db:
        cur = db.execute(
            "DELETE FROM presupuestos WHERE id = ? AND vendedor_id = ? AND venta_id IS NULL",
            (presupuesto_id, vendedor_id),
        )
        if cur.rowcount != 1:
            raise ValueError("El presupuesto ya no existe o fue convertido en venta.")
    audit("presupuesto_eliminado", f"presupuesto #{presupuesto_id}")


def marcar_presupuesto_convertido(presupuesto_id, vendedor_id, venta_id, cuota_inicial=0):
    """Marca la conversión y elimina el presupuesto de la lista de presupuestos."""
    db = get_db()
    with db:
        venta = db.execute(
            """SELECT cliente_id, tipo_pago, metodo_pago, subtotal, descuento_porcentaje,
                      descuento, total, nota
                 FROM ventas WHERE id = ? AND vendedor_id = ?""",
            (venta_id, vendedor_id),
        ).fetchone()
        if venta is None:
            raise ValueError("No se encontró la venta asociada al presupuesto.")
        cur = db.execute(
            """UPDATE presupuestos
                  SET venta_id = ?, cliente_id = ?, tipo_pago = ?, metodo_pago = ?,
                      cuota_inicial = ?, subtotal = ?, descuento = ?, total = ?, nota = ?,
                      actualizado = ?, descuento_porcentaje = ?
               WHERE id = ? AND vendedor_id = ? AND venta_id IS NULL
            """,
            (venta_id, venta["cliente_id"], venta["tipo_pago"], venta["metodo_pago"],
             cuota_inicial, venta["subtotal"], venta["descuento"], venta["total"],
             venta["nota"], ahora(), venta["descuento_porcentaje"], presupuesto_id, vendedor_id),
        )
        if cur.rowcount != 1:
            raise ValueError("El presupuesto ya fue convertido o dejó de estar disponible.")
        db.execute("DELETE FROM presupuestos WHERE id = ? AND vendedor_id = ?", (presupuesto_id, vendedor_id))
    audit("presupuesto_convertido", f"presupuesto #{presupuesto_id} venta #{venta_id}")


def dias_credito_automatico(total_usd):
    """Plazo de pago por defecto según el monto de la venta en USD.

    Menos de 250 $ → 15 días; menos de 600 $ → 20 días; 600 $ o más → 30 días.
    """
    if total_usd < 250:
        return 15
    if total_usd < 600:
        return 20
    return 30


def dias_credito_para(cliente, total_usd):
    """Días de crédito de una venta: los que el admin fijó al cliente, o los automáticos por monto."""
    fijos = to_int(cliente["dias_credito"])
    return fijos if fijos > 0 else dias_credito_automatico(total_usd)


# ===================================================================== stock
def stock_alerta_defecto():
    """Alerta mínima general de stock (se aplica a los productos que no tienen mínimo propio)."""
    return max(to_float(get_config("stock_alerta_defecto", "10"), 10.0), 0.0)


# Mínimo efectivo de un producto: el suyo si lo tiene; si no, la alerta general (parámetro ?).
SQL_MINIMO_EFECTIVO = "COALESCE(NULLIF(stock_minimo, 0), ?)"


def productos_en_alerta(limite=None):
    """Productos activos cuyo stock llegó o bajó de su mínimo de alerta, del más crítico al menos."""
    sql = ("SELECT id, codigo, nombre, stock, unidad, " + SQL_MINIMO_EFECTIVO + " AS minimo "
           "FROM productos WHERE activo = 1 AND stock <= " + SQL_MINIMO_EFECTIVO + " ORDER BY stock ASC")
    d = stock_alerta_defecto()
    args = [d, d]
    if limite:
        sql += " LIMIT ?"
        args.append(limite)
    return query(sql, args)


def mover_stock(db, producto_id, cantidad, tipo, motivo="", venta_id=None, usuario_id=None):
    """Aplica un movimiento al almacén central y conserva su registro histórico.

    cantidad lleva signo: positivo = entra, negativo = sale.
    No hace commit (lo hace quien la llama dentro de su transacción).
    """
    prod = db.execute("SELECT nombre, stock FROM productos WHERE id = ?", (producto_id,)).fetchone()
    if prod is None:
        raise ValueError("Producto no encontrado.")
    nuevo = round(prod["stock"] + cantidad, 4)
    if nuevo < 0:
        raise ValueError(f"Stock insuficiente de «{prod['nombre']}» (disponible: {prod['stock']:g}).")
    db.execute("UPDATE productos SET stock = ? WHERE id = ?", (nuevo, producto_id))
    if tipo == "salida":          # una venta aprobada suma a 'vendidos'
        db.execute("UPDATE productos SET vendidos = vendidos + ? WHERE id = ?", (-cantidad, producto_id))
    elif tipo == "devolucion":    # anular una venta resta de 'vendidos'
        db.execute("UPDATE productos SET vendidos = MAX(vendidos - ?, 0) WHERE id = ?", (cantidad, producto_id))
    db.execute(
        """INSERT INTO movimientos_stock
           (producto_id, fecha, tipo, cantidad, stock_resultante, motivo, venta_id, usuario_id)
           VALUES (?,?,?,?,?,?,?,?)""",
        (producto_id, ahora(), tipo, cantidad, nuevo, motivo, venta_id, usuario_id),
    )


def registrar_movimiento_manual(producto_id, tipo, cantidad, motivo, usuario_id):
    """Entrada, ajuste o merma hecha a mano por el admin.

    - entrada: suma la cantidad.
    - merma: resta la cantidad.
    - ajuste: fija el stock a la cantidad indicada (conteo físico).
    """
    db = get_db()
    prod = db.execute("SELECT stock FROM productos WHERE id = ?", (producto_id,)).fetchone()
    if prod is None:
        raise ValueError("Producto no encontrado.")
    if cantidad < 0 or (tipo != "ajuste" and cantidad == 0):
        raise ValueError("La cantidad debe ser mayor que cero.")
    if tipo == "entrada":
        delta = cantidad
    elif tipo == "merma":
        delta = -cantidad
    elif tipo == "ajuste":
        delta = cantidad - prod["stock"]
    else:
        raise ValueError("Tipo de movimiento inválido.")
    with db:
        mover_stock(db, producto_id, delta, tipo, motivo, None, usuario_id)


# ==================================================================== ventas
def saldo_cliente_usd(cliente_id):
    """Deuda viva del cliente (activas + pendientes de aprobación) en USD."""
    fila = query(
        "SELECT COALESCE(SUM(saldo_usd), 0) AS s FROM v_deudas "
        "WHERE cliente_id = ? AND estado IN ('activa', 'pendiente')",
        (cliente_id,), one=True,
    )
    return fila["s"]


def crear_venta(vendedor_id, form, items, permitir_cliente_otro_vendedor=False):
    """Registra una venta nueva hecha por un vendedor.

    form  : dict con cliente_id, tipo_pago, metodo_pago, cuota_inicial,
            descuento y nota (los días de crédito se calculan solos).
    items : lista de dicts {producto_id, cantidad, precio}.

    Reglas:
      - Contado: queda aprobada y pagada al instante y descuenta el stock
        (salvo que la configuración exija aprobación del admin).
      - Crédito: queda PENDIENTE, crea una deuda pendiente y NO toca el stock
        hasta que el admin la apruebe.
    Devuelve el id de la venta creada.
    """
    db = get_db()

    sql_cliente = "SELECT * FROM clientes WHERE id = ? AND activo = 1"
    args_cliente = [to_int(form.get("cliente_id"))]
    if not permitir_cliente_otro_vendedor:
        sql_cliente += " AND vendedor_id = ?"
        args_cliente.append(vendedor_id)
    cliente = db.execute(sql_cliente, args_cliente).fetchone()
    if cliente is None:
        raise ValueError("Selecciona un cliente válido de tu cartera.")

    tipo_pago = form.get("tipo_pago", "credito")
    moneda = "USD"
    if tipo_pago not in ("contado", "credito"):
        raise ValueError("Datos de la venta inválidos.")

    tasa = tasa_actual()
    factor = 1.0
    lineas, pedido = [], {}

    for it in items:
        prod = db.execute(
            "SELECT * FROM productos WHERE id = ? AND activo = 1", (to_int(it["producto_id"]),)
        ).fetchone()
        if prod is None:
            raise ValueError("Uno de los productos ya no está disponible en el catálogo.")
        if float(prod["stock"]) <= 0:
            raise ValueError(f"«{prod['nombre']}» no tiene existencias disponibles.")
        cant = to_float(it["cantidad"])
        if not cant.is_integer() or cant <= 0:
            raise ValueError(f"La cantidad de «{prod['nombre']}» debe ser un número entero mayor que cero.")
        lista = round(prod["precio_mayor_usd"] * factor, 2)
        precio_raw = it.get("precio", "")
        precio_escrito = "" if precio_raw is None else str(precio_raw).strip()
        precio = parse_decimal_input(precio_escrito, "El precio", lista) if precio_escrito else lista
        if precio < 0:
            raise ValueError(f"Precio inválido para «{prod['nombre']}».")
        pedido[prod["id"]] = pedido.get(prod["id"], 0) + cant
        lineas.append({
            "producto_id": prod["id"], "cantidad": cant, "precio_lista": lista,
            "precio_unit": round(precio, 2), "modificado": 1 if abs(precio - lista) > 0.004 else 0,
            "subtotal": round(cant * precio, 2),
        })

    if not lineas:
        raise ValueError("Agrega al menos un producto a la venta.")

    # Se valida que el almacén tenga existencia (aunque en crédito no se descuente aún)
    for pid, cant in pedido.items():
        p = db.execute("SELECT nombre, stock FROM productos WHERE id = ?", (pid,)).fetchone()
        if cant > p["stock"] + 1e-9:
            raise ValueError(msg_sin_stock(vendedor_id, p["nombre"], p["stock"]))

    subtotal = round(sum(l["subtotal"] for l in lineas), 2)
    descuento_porcentaje = _descuento_porcentaje(form.get("descuento_porcentaje"))
    descuento = _monto_descuento(subtotal, descuento_porcentaje)
    total = round(subtotal - descuento, 2)
    total_usd = a_usd(total, moneda, tasa)

    # El plazo de crédito NO lo escribe el vendedor: lo fija el sistema según el monto
    # (o el admin en la ficha del cliente) y solo el admin puede cambiarlo después.
    dias = dias_credito_para(cliente, total_usd) if tipo_pago == "credito" else 0

    # La forma de pago y las condiciones pertenecen a esta venta, no al cliente.
    cuota_inicial = round(parse_decimal_input(form.get("cuota_inicial"), "La cuota inicial", 0), 2) if tipo_pago == "credito" else 0.0
    if cuota_inicial > total + 0.005:
        raise ValueError("La cuota inicial no puede superar el total de la venta.")
    cuota_inicial_usd = a_usd(cuota_inicial, moneda, tasa)
    if cuota_inicial_usd > total_usd + 0.005:
        raise ValueError("La cuota inicial no puede superar el total de la venta.")

    requiere_aprobacion = get_config("contado_requiere_aprobacion", "0") == "1"
    auto = tipo_pago == "contado" and not requiere_aprobacion
    estado = "aprobada" if auto else "pendiente"

    with db:
        cur = db.execute(
            """INSERT INTO ventas
               (fecha, cliente_id, vendedor_id, tipo_pago, dias_credito, moneda, tasa,
                metodo_pago, subtotal, descuento_porcentaje, descuento, total, total_usd, estado, pagada, nota,
                fecha_aprobacion)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ahora(), cliente["id"], vendedor_id, tipo_pago, dias, moneda, tasa,
             form.get("metodo_pago", "").strip(), subtotal, descuento_porcentaje, descuento,
             total, total_usd, estado,
             1 if auto else 0, form.get("nota", "").strip(), ahora() if auto else None),
        )
        venta_id = cur.lastrowid
        db.execute("UPDATE ventas SET numero = ? WHERE id = ?", (f"V-{venta_id:06d}", venta_id))
        for l in lineas:
            db.execute(
                """INSERT INTO venta_detalles
                   (venta_id, producto_id, cantidad, precio_lista, precio_unit, modificado, subtotal)
                   VALUES (?,?,?,?,?,?,?)""",
                (venta_id, l["producto_id"], l["cantidad"], l["precio_lista"],
                 l["precio_unit"], l["modificado"], l["subtotal"]),
            )
        if auto:   # contado automático: sale del stock de una vez
            for pid, cant in pedido.items():
                mover_stock(db, pid, -cant, "salida", f"Venta V-{venta_id:06d}", venta_id, vendedor_id)
        if tipo_pago == "credito":   # nace la deuda, pendiente hasta que el admin apruebe
            db.execute(
                """INSERT INTO deudas (cliente_id, vendedor_id, venta_id, concepto, monto_usd, fecha,
                   dias_credito, vencimiento, estado, creado_por)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (cliente["id"], vendedor_id, venta_id, f"Venta V-{venta_id:06d}", total_usd, hoy(),
                 dias, sumar_dias(hoy(), dias), "pendiente", vendedor_id),
            )
            deuda_id = db.execute("SELECT id FROM deudas WHERE venta_id = ?", (venta_id,)).fetchone()["id"]
            if cuota_inicial_usd > 0:
                db.execute(
                    """INSERT INTO abonos (deuda_id, fecha, monto, moneda, tasa, monto_usd, metodo, referencia,
                       nota, registrado_por) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (deuda_id, ahora(), cuota_inicial, moneda, tasa, cuota_inicial_usd,
                     form.get("metodo_pago", "").strip(), f"Cuota inicial V-{venta_id:06d}",
                     "Cuota inicial recibida al registrar la venta", vendedor_id),
                )
    audit("venta_creada", f"V-{venta_id:06d} total_usd={total_usd} estado={estado}; cuota_inicial_usd={cuota_inicial_usd}")
    if estado == "pendiente":
        from push_notifications import avisar_rol
        avisar_rol(
            "admin", "Venta pendiente de aprobación", f"Revisa la venta V-{venta_id:06d}.",
            f"/ventas/{venta_id}", f"venta-{venta_id}",
        )
    return venta_id


def editar_venta_pendiente(venta_id, vendedor_id, items, descuento_porcentaje, nota, admin=False, fecha_compra=None):
    """Actualiza una venta pendiente o, para el admin, una venta aprobada."""
    db = get_db()
    fecha_compra_nueva = None
    if fecha_compra:
        if not admin:
            raise ValueError("Solo el administrador puede cambiar la fecha de compra.")
        try:
            fecha_compra_nueva = datetime.strptime(fecha_compra, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            raise ValueError("Selecciona una fecha de compra válida.") from None
    with db:
        venta = db.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
        if venta is None:
            raise ValueError("Venta no encontrada.")
        if admin:
            if venta["estado"] not in ("pendiente", "aprobada"):
                raise ValueError("Solo se pueden editar ventas pendientes o aprobadas.")
        elif venta["vendedor_id"] != vendedor_id or venta["estado"] != "pendiente":
            raise ValueError("Solo puedes editar tus pedidos pendientes.")
        cur = db.execute(
            "UPDATE ventas SET nota = nota WHERE id = ? AND estado = ?",
            (venta_id, venta["estado"]),
        )
        if cur.rowcount != 1:
            raise ValueError("La venta cambió de estado; vuelve a cargarla e inténtalo de nuevo.")

        originales = _detalles_agrupados(db, venta_id)
        cliente = db.execute("SELECT * FROM clientes WHERE id = ?", (venta["cliente_id"],)).fetchone()
        if cliente is None:
            raise ValueError("El cliente de este pedido ya no está disponible.")

        lineas, pedido, ids = [], {}, set()
        for item in items:
            producto_id = to_int(item.get("producto_id"))
            if producto_id <= 0 or producto_id in ids:
                raise ValueError("El pedido contiene productos repetidos o inválidos.")
            ids.add(producto_id)
            prod = db.execute(
                "SELECT * FROM productos WHERE id = ?", (producto_id,)
            ).fetchone()
            if prod is None or (not prod["activo"] and producto_id not in originales):
                raise ValueError("Uno de los productos ya no está disponible en el catálogo.")
            cantidad = to_float(item.get("cantidad"))
            if not cantidad.is_integer() or cantidad <= 0:
                raise ValueError(f"La cantidad de «{prod['nombre']}» debe ser un entero mayor que cero.")
            precio_lista = round(prod["precio_mayor_usd"], 2)
            precio_raw = item.get("precio", "")
            precio = parse_decimal_input(precio_raw, "El precio", precio_lista) if str(precio_raw).strip() else precio_lista
            if precio < 0:
                raise ValueError(f"El precio de «{prod['nombre']}» no puede ser negativo.")
            pedido[producto_id] = pedido.get(producto_id, 0) + cantidad
            lineas.append({
                "producto_id": producto_id,
                "cantidad": cantidad,
                "precio_lista": precio_lista,
                "precio_unit": round(precio, 2),
                "modificado": int(abs(precio - precio_lista) > 0.004),
                "subtotal": round(cantidad * precio, 2),
            })
        if not lineas:
            raise ValueError("El pedido debe conservar al menos un producto.")

        for producto_id, cantidad in pedido.items():
            prod = db.execute("SELECT nombre, stock FROM productos WHERE id = ?", (producto_id,)).fetchone()
            disponible = prod["stock"] + (originales.get(producto_id, 0) if venta["estado"] == "aprobada" else 0)
            if cantidad > disponible + 1e-9:
                raise ValueError(f"Stock insuficiente de «{prod['nombre']}» (disponible: {disponible:g}).")

        subtotal = round(sum(linea["subtotal"] for linea in lineas), 2)
        descuento_porcentaje = _descuento_porcentaje(descuento_porcentaje)
        descuento = _monto_descuento(subtotal, descuento_porcentaje)
        total = round(subtotal - descuento, 2)
        total_usd = a_usd(total, venta["moneda"], venta["tasa"])

        deuda = db.execute("SELECT * FROM deudas WHERE venta_id = ?", (venta_id,)).fetchone()
        dias_credito = venta["dias_credito"]
        abono_inicial = 0.0
        armado = db.execute("SELECT * FROM armados WHERE venta_id = ?", (venta_id,)).fetchone()
        armado_requerido = venta_id > armado_desde_venta()
        cantidades_cambiaron = any(
            abs(originales.get(producto_id, 0) - pedido.get(producto_id, 0)) > 1e-9
            for producto_id in sorted(originales.keys() | pedido.keys())
        )
        reiniciar_armado = (
            admin and venta["estado"] == "aprobada" and armado_requerido and cantidades_cambiaron
        )
        if venta["tipo_pago"] == "credito":
            if deuda is None:
                raise ValueError("No se encontró la deuda asociada a esta venta a crédito.")
            dias_credito = dias_credito_para(cliente, total_usd)
            abono_inicial = db.execute(
                "SELECT COALESCE(SUM(monto_usd), 0) AS total FROM abonos WHERE deuda_id = ? AND anulado = 0",
                (deuda["id"],),
            ).fetchone()["total"]
            if abono_inicial > total_usd + 0.005:
                raise ValueError(
                    f"El total nuevo no puede ser menor que los abonos ya registrados "
                    f"({abono_inicial:.2f} USD)."
                )

        db.execute(
            """UPDATE ventas SET subtotal = ?, descuento_porcentaje = ?, descuento = ?, total = ?, total_usd = ?,
               dias_credito = ?, nota = ?, fecha = COALESCE(?, fecha) WHERE id = ?""",
            (subtotal, descuento_porcentaje, descuento, total, total_usd, dias_credito, (nota or "").strip(),
             fecha_compra_nueva, venta_id),
        )
        if venta["estado"] == "aprobada":
            for producto_id in sorted(originales.keys() | pedido.keys()):
                delta = originales.get(producto_id, 0) - pedido.get(producto_id, 0)
                if abs(delta) > 1e-9:
                    tipo = "devolucion" if delta > 0 else "salida"
                    mover_stock(
                        db, producto_id, delta, tipo,
                        f"Ajuste por edición admin de {venta['numero']}", venta_id, vendedor_id,
                    )
        db.execute("DELETE FROM venta_detalles WHERE venta_id = ?", (venta_id,))
        for linea in lineas:
            db.execute(
                """INSERT INTO venta_detalles
                   (venta_id, producto_id, cantidad, precio_lista, precio_unit, modificado, subtotal)
                   VALUES (?,?,?,?,?,?,?)""",
                (venta_id, linea["producto_id"], linea["cantidad"], linea["precio_lista"],
                 linea["precio_unit"], linea["modificado"], linea["subtotal"]),
            )
        if deuda:
            armado_tiene_salida = bool(armado and armado["fecha_salida"])
            fecha_deuda = fecha_compra_nueva if fecha_compra_nueva and not armado_tiene_salida else deuda["fecha"]
            if venta["estado"] == "pendiente" or reiniciar_armado:
                nuevo_estado = "pendiente"
            elif deuda["estado"] == "anulada":
                nuevo_estado = "anulada"
            elif armado_requerido and (armado is None or not armado["fecha_salida"]):
                nuevo_estado = "pendiente"
            else:
                nuevo_estado = "pagada" if total_usd - abono_inicial <= 0.005 else "activa"
            if deuda["estado"] == "anulada":
                nuevo_estado = "anulada"
            db.execute(
                """UPDATE deudas SET monto_usd = ?, dias_credito = ?, vencimiento = ?,
                   estado = ?, fecha = ? WHERE id = ?""",
                (total_usd, dias_credito, sumar_dias(fecha_deuda, dias_credito),
                 nuevo_estado, fecha_deuda, deuda["id"]),
            )
        if reiniciar_armado and armado is not None:
            db.execute(
                """UPDATE armados SET asignado_a = NULL, estado = 'pendiente', asignado_por = NULL,
                   armado_por = NULL, fecha_armado = NULL, fecha_salida = NULL, fecha_asignacion = ?
                   WHERE id = ?""",
                (ahora(), armado["id"]),
            )

    accion = "venta_editada_admin" if admin else "venta_pendiente_editada"
    detalle = f"{venta['numero']} total_usd={total_usd} productos={len(lineas)}"
    if fecha_compra_nueva:
        detalle += f" fecha_compra={fecha_compra_nueva}"
    if reiniciar_armado:
        detalle += " armado_reiniciado=1"
    audit(accion, detalle)
    if reiniciar_armado and armado is not None:
        from push_notifications import cerrar_aviso_especiales
        cerrar_aviso_especiales(f"armado-{armado['id']}")


def _detalles_agrupados(db, venta_id):
    """Cantidad total por producto de una venta (suma líneas repetidas)."""
    filas = db.execute(
        "SELECT producto_id, SUM(cantidad) AS cant FROM venta_detalles WHERE venta_id = ? GROUP BY producto_id",
        (venta_id,),
    ).fetchall()
    return {f["producto_id"]: f["cant"] for f in filas}


def aprobar_venta(venta_id, admin_id):
    """El admin aprueba una venta pendiente: descuenta stock y activa la deuda (o marca el contado como pagado)."""
    db = get_db()
    v = db.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
    if v is None:
        raise ValueError("Venta no encontrada.")
    if v["estado"] != "pendiente":
        raise ValueError("Solo se pueden aprobar ventas pendientes.")
    with db:
        cur = db.execute(
            """UPDATE ventas SET estado='aprobada', aprobado_por=?, fecha_aprobacion=?, pagada=?
               WHERE id=? AND estado='pendiente'""",
            (admin_id, ahora(), 1 if v["tipo_pago"] == "contado" else 0, venta_id),
        )
        if cur.rowcount != 1:
            raise ValueError("La venta ya no está pendiente de aprobación.")
        for pid, cant in _detalles_agrupados(db, venta_id).items():
            mover_stock(db, pid, -cant, "salida", f"Venta {v['numero']}", venta_id, admin_id)
        estado_deuda = "pendiente" if venta_id > armado_desde_venta() else "activa"
        db.execute("UPDATE deudas SET estado=? WHERE venta_id=? AND estado='pendiente'",
                   (estado_deuda, venta_id))
        for deuda in db.execute("SELECT id FROM deudas WHERE venta_id = ?", (venta_id,)).fetchall():
            recalcular_deuda(db, deuda["id"])
    audit("venta_aprobada", v["numero"])
    from push_notifications import cerrar_aviso_rol
    cerrar_aviso_rol("admin", f"venta-{venta_id}")


def rechazar_venta(venta_id, admin_id, motivo):
    """El admin rechaza una venta pendiente: no toca el stock y anula la deuda pendiente."""
    db = get_db()
    v = db.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
    if v is None or v["estado"] != "pendiente":
        raise ValueError("Solo se pueden rechazar ventas pendientes.")
    with db:
        db.execute(
            "UPDATE ventas SET estado='rechazada', aprobado_por=?, fecha_aprobacion=?, motivo=? WHERE id=?",
            (admin_id, ahora(), motivo, venta_id),
        )
        db.execute("UPDATE abonos SET anulado=1 WHERE deuda_id IN (SELECT id FROM deudas WHERE venta_id=?) AND anulado=0", (venta_id,))
        db.execute("UPDATE deudas SET estado='anulada' WHERE venta_id=? AND estado='pendiente'", (venta_id,))
        db.execute("DELETE FROM presupuestos WHERE venta_id = ?", (venta_id,))
    audit("venta_rechazada", f"{v['numero']} — {motivo}; abonos iniciales asociados anulados")
    from push_notifications import cerrar_aviso_rol
    cerrar_aviso_rol("admin", f"venta-{venta_id}")


def anular_venta(venta_id, admin_id, motivo):
    """Anula una venta aprobada de forma coherente y conserva todo el historial.

    En una única transacción devuelve el stock, marca como anulados los abonos
    activos de las deudas de esa venta, anula las deudas y la venta. Los abonos
    no se borran: quedan visibles como anulados y no cuentan para el saldo.
    """
    db = get_db()
    v = db.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
    if v is None or v["estado"] != "aprobada":
        raise ValueError("Solo se pueden anular ventas aprobadas.")
    armado = db.execute("SELECT id FROM armados WHERE venta_id = ?", (venta_id,)).fetchone()
    abonos = db.execute(
        """SELECT a.id, a.deuda_id FROM abonos a JOIN deudas d ON d.id = a.deuda_id
            WHERE d.venta_id = ? AND a.anulado = 0 ORDER BY a.id""", (venta_id,),
    ).fetchall()
    with db:
        # Restore inventory and the sold counter from the original sale details.
        for pid, cant in _detalles_agrupados(db, venta_id).items():
            mover_stock(db, pid, cant, "devolucion", f"Anulación {v['numero']}", venta_id, admin_id)
        # Void linked payments instead of deleting them; the debt view excludes them from totals.
        if abonos:
            db.execute(
                """UPDATE abonos SET anulado = 1 WHERE id IN
                   (SELECT a.id FROM abonos a JOIN deudas d ON d.id=a.deuda_id
                    WHERE d.venta_id = ? AND a.anulado = 0)""", (venta_id,)
            )
        db.execute("UPDATE ventas SET estado='anulada', pagada=0, motivo=? WHERE id=?", (motivo, venta_id))
        db.execute("UPDATE deudas SET estado='anulada' WHERE venta_id=?", (venta_id,))
        db.execute("DELETE FROM presupuestos WHERE venta_id = ?", (venta_id,))
    for a in abonos:
        audit("abono_anulado_por_venta", f"abono #{a['id']} deuda #{a['deuda_id']} venta #{v['numero']}")
    audit("venta_anulada", f"{v['numero']} — {motivo}; stock devuelto; abonos anulados={len(abonos)}; deudas anuladas")
    if armado is not None:
        from push_notifications import cerrar_aviso_especiales
        cerrar_aviso_especiales(f"armado-{armado['id']}")


# =================================================================== deudas
def recalcular_deuda(db, deuda_id):
    """Pasa la deuda a 'pagada' si el saldo es 0, o a 'activa' si vuelve a tener saldo.

    Solo afecta deudas activas/pagadas (no toca pendientes ni anuladas).
    """
    d = db.execute("SELECT estado, saldo_usd FROM v_deudas WHERE id = ?", (deuda_id,)).fetchone()
    if d is None or d["estado"] not in ("activa", "pagada"):
        return
    nuevo = "pagada" if d["saldo_usd"] <= 0.005 else "activa"
    if nuevo != d["estado"]:
        db.execute("UPDATE deudas SET estado = ? WHERE id = ?", (nuevo, deuda_id))


def registrar_abono(deuda_id, monto, moneda, metodo, referencia, nota, usuario):
    """Registra un abono sobre una deuda activa.

    El monto siempre es en dólares.
    Si el abono liquida el saldo, la deuda queda como pagada.
    Devuelve el id del abono.
    """
    db = get_db()
    if usuario["rol"] == "vendedor":
        raise ValueError("Los vendedores no tienen permiso para registrar abonos.")
    d = db.execute("SELECT * FROM v_deudas WHERE id = ?", (deuda_id,)).fetchone()
    if d is None:
        raise ValueError("Deuda no encontrada.")
    if usuario["rol"] == "vendedor" and d["vendedor_id"] != usuario["id"]:
        raise ValueError("Esta deuda no pertenece a tu cartera.")
    if d["estado"] != "activa":
        raise ValueError("Solo se puede abonar a deudas activas (aprobadas y con saldo).")
    monto = parse_decimal_input(monto, "El monto del abono")
    moneda = "USD"   # el sistema solo maneja dólares
    if monto <= 0:
        raise ValueError("El monto debe ser mayor que cero.")
    tasa = tasa_actual()
    monto_usd = a_usd(monto, moneda, tasa)
    if monto_usd > d["saldo_usd"] + 0.01:
        raise ValueError(f"El abono supera el saldo pendiente ({d['saldo_usd']:.2f} USD).")
    if abs(monto_usd - d["saldo_usd"]) < 0.02:   # evita centavos sueltos por redondeo
        monto_usd = round(d["saldo_usd"], 2)
    with db:
        cur = db.execute(
            """INSERT INTO abonos (deuda_id, fecha, monto, moneda, tasa, monto_usd, metodo, referencia,
               nota, registrado_por) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (deuda_id, ahora(), round(monto, 2), moneda, tasa, monto_usd, metodo, referencia, nota, usuario["id"]),
        )
        recalcular_deuda(db, deuda_id)
    audit("abono_registrado", f"deuda #{deuda_id} monto={monto:.2f} {moneda}")
    return cur.fetchone()["id"]


def anular_abono(abono_id):
    """El admin anula un abono; la deuda vuelve a tener saldo si estaba pagada."""
    db = get_db()
    a = db.execute("SELECT * FROM abonos WHERE id = ?", (abono_id,)).fetchone()
    if a is None or a["anulado"]:
        raise ValueError("Abono no encontrado o ya anulado.")
    with db:
        db.execute("UPDATE abonos SET anulado = 1 WHERE id = ?", (abono_id,))
        recalcular_deuda(db, a["deuda_id"])
    audit("abono_anulado", f"abono #{abono_id} deuda #{a['deuda_id']}")


def crear_deuda_manual(admin_id, cliente_id, concepto, monto_usd, dias):
    """El admin pone una deuda a un cliente sin necesidad de una venta."""
    db = get_db()
    monto_usd = parse_decimal_input(monto_usd, "El monto de la deuda")
    c = db.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
    if c is None:
        raise ValueError("Cliente no encontrado.")
    if monto_usd <= 0:
        raise ValueError("El monto debe ser mayor que cero.")
    with db:
        cur = db.execute(
            """INSERT INTO deudas (cliente_id, vendedor_id, venta_id, concepto, monto_usd, fecha,
               dias_credito, vencimiento, estado, creado_por) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (cliente_id, c["vendedor_id"], None, concepto or "Deuda manual", round(monto_usd, 2), hoy(),
             dias, sumar_dias(hoy(), dias), "activa", admin_id),
        )
    deuda_id = cur.lastrowid
    audit("deuda_manual", f"deuda #{deuda_id} cliente={c['nombre']} monto_usd={monto_usd}")
    return deuda_id


def editar_deuda(deuda_id, concepto, monto_usd, dias):
    """El admin cambia el monto, concepto o plazo de una deuda (el vencimiento se recalcula desde su fecha)."""
    db = get_db()
    monto_usd = parse_decimal_input(monto_usd, "El monto de la deuda")
    d = db.execute("SELECT * FROM v_deudas WHERE id = ?", (deuda_id,)).fetchone()
    if d is None:
        raise ValueError("Deuda no encontrada.")
    if monto_usd <= 0:
        raise ValueError("El monto debe ser mayor que cero.")
    if monto_usd < d["abonado_usd"] - 0.005:
        raise ValueError(f"El monto no puede ser menor que lo ya abonado ({d['abonado_usd']:.2f} USD).")
    with db:
        db.execute(
            "UPDATE deudas SET concepto=?, monto_usd=?, dias_credito=?, vencimiento=? WHERE id=?",
            (concepto, round(monto_usd, 2), dias, sumar_dias(d["fecha"], dias), deuda_id),
        )
        recalcular_deuda(db, deuda_id)
    audit("deuda_editada", f"deuda #{deuda_id} monto_usd={monto_usd}")


def anular_deuda(deuda_id):
    """El admin quita (condona/anula) una deuda. Se puede reactivar después."""
    db = get_db()
    d = db.execute("SELECT * FROM deudas WHERE id = ?", (deuda_id,)).fetchone()
    if d is None:
        raise ValueError("Deuda no encontrada.")
    with db:
        db.execute("UPDATE deudas SET estado = 'anulada' WHERE id = ?", (deuda_id,))
    audit("deuda_anulada", f"deuda #{deuda_id}")


def reactivar_deuda(deuda_id):
    """El admin vuelve a poner una deuda anulada (si su venta no fue rechazada/anulada)."""
    db = get_db()
    d = db.execute("SELECT * FROM deudas WHERE id = ?", (deuda_id,)).fetchone()
    if d is None or d["estado"] != "anulada":
        raise ValueError("Solo se pueden reactivar deudas anuladas.")
    if d["venta_id"]:
        v = db.execute("SELECT estado FROM ventas WHERE id = ?", (d["venta_id"],)).fetchone()
        if v["estado"] != "aprobada":
            raise ValueError("La venta de origen no está aprobada; no se puede reactivar esta deuda.")
    with db:
        db.execute("UPDATE deudas SET estado = 'activa' WHERE id = ?", (deuda_id,))
        recalcular_deuda(db, deuda_id)
    audit("deuda_reactivada", f"deuda #{deuda_id}")


def estado_vencimiento(d):
    """Clasifica una deuda: 'pagada', 'anulada', 'pendiente', 'vencida', 'por_vencer' o 'al_dia'."""
    if d["estado"] in ("pagada", "anulada", "pendiente"):
        return d["estado"]
    h = hoy()
    if d["vencimiento"] < h:
        return "vencida"
    limite = sumar_dias(h, to_int(get_config("dias_por_vencer", "3"), 3))
    return "por_vencer" if d["vencimiento"] <= limite else "al_dia"


# ============================================= precios actualizados (lista de 48 h)
HORAS_PRECIOS_RECIENTES = 48


def registrar_cambio_precio(db, producto_id, usuario_id, mayor_ant, mayor_nuevo):
    """Guarda un cambio de precio; durante 48 horas el producto aparece en la lista de "precios actualizados".

    No hace commit (lo hace quien la llama). Si los precios no cambiaron no registra nada.
    """
    if abs(mayor_ant - mayor_nuevo) < 0.00001:
        return False
    ahora_txt = ahora()
    vence = (datetime.strptime(ahora_txt, "%Y-%m-%d %H:%M:%S") + timedelta(hours=HORAS_PRECIOS_RECIENTES)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """INSERT INTO precio_cambios (producto_id, usuario_id, fecha, expira, mayor_ant, mayor_nuevo)
           VALUES (?,?,?,?,?,?)""",
        (producto_id, usuario_id, ahora_txt, vence, mayor_ant, mayor_nuevo))
    return True


def precios_recientes():
    """Productos con precio cambiado en las últimas 48 horas (uno por producto, el más reciente primero).

    Cada fila trae los precios de antes (los del primer cambio de la ventana) y los de ahora,
    quién hizo el último cambio, cuándo, y cuándo deja de mostrarse. Los vencidos se ignoran solos.
    """
    filas = query(
        """SELECT c.*, p.codigo, p.nombre, p.imagen, p.activo, u.nombre AS usuario
             FROM precio_cambios c JOIN productos p ON p.id = c.producto_id
             LEFT JOIN usuarios u ON u.id = c.usuario_id
            WHERE c.expira > ? ORDER BY c.id ASC""", (ahora(),))
    por_producto = {}
    for f in filas:
        if not f["activo"]:
            continue
        previo = por_producto.get(f["producto_id"])
        por_producto[f["producto_id"]] = {
            "producto_id": f["producto_id"], "codigo": f["codigo"], "nombre": f["nombre"], "imagen": f["imagen"],
            "mayor_ant": previo["mayor_ant"] if previo else f["mayor_ant"],
            "mayor_nuevo": f["mayor_nuevo"],
            "usuario": f["usuario"], "fecha": f["fecha"], "expira": f["expira"], "id": f["id"]}
    return sorted(por_producto.values(), key=lambda r: r["id"], reverse=True)


# ========================================================== pedidos para armar
def armado_desde_venta():
    """Id de venta desde el cual se exige armado (las ventas anteriores a esta función no lo piden)."""
    return to_int(get_config("armado_desde_venta", "0"))


def vendedores_especiales():
    """Vendedores especiales activos (los únicos que pueden armar pedidos)."""
    return query("SELECT id, nombre FROM usuarios WHERE rol='vendedor' AND tipo_vendedor='especial' AND activo=1 ORDER BY nombre")


def asignar_armado(venta_id, destino, admin_id):
    """El admin decide quién arma el pedido de una venta aprobada (la venta NO cambia de vendedor).

    destino: id de un vendedor especial, o 'cualquiera' (el pedido llega a todos los especiales y lo arma el primero
    que lo confirme). Si el armado ya estaba asignado y aún no se armó, se reasigna.
    """
    db = get_db()
    v = db.execute("SELECT id, numero, estado FROM ventas WHERE id = ?", (venta_id,)).fetchone()
    if v is None:
        raise ValueError("Venta no encontrada.")
    if v["estado"] != "aprobada":
        raise ValueError("Solo se puede asignar el armado de una venta aprobada.")
    if str(destino) == "cualquiera":
        asignado = None
    else:
        asignado = to_int(destino)
        ok = db.execute("SELECT 1 FROM usuarios WHERE id=? AND rol='vendedor' AND tipo_vendedor='especial' AND activo=1",
                        (asignado,)).fetchone()
        if not ok:
            raise ValueError("Elige un vendedor especial válido (o 'Cualquiera').")
    actual = db.execute("SELECT * FROM armados WHERE venta_id = ?", (venta_id,)).fetchone()
    with db:
        if actual is None:
            db.execute("INSERT INTO armados (venta_id, asignado_a, estado, asignado_por, fecha_asignacion) VALUES (?,?,?,?,?)",
                       (venta_id, asignado, "pendiente", admin_id, ahora()))
        elif actual["estado"] == "armado":
            raise ValueError("Ese pedido ya fue armado.")
        else:
            db.execute("UPDATE armados SET asignado_a=?, asignado_por=?, fecha_asignacion=? WHERE id=?",
                       (asignado, admin_id, ahora(), actual["id"]))
    audit("armado_asignado", f"{v['numero']} → {'cualquiera' if asignado is None else 'vendedor #' + str(asignado)}")
    from push_notifications import enviar_a_usuarios
    armado = db.execute("SELECT id FROM armados WHERE venta_id = ?", (venta_id,)).fetchone()
    tag = f"armado-{armado['id']}"
    if actual is not None:
        from push_notifications import cerrar_aviso_especiales
        cerrar_aviso_especiales(tag)
    if asignado is None:
        destinatarios = [usuario["id"] for usuario in vendedores_especiales()]
    else:
        destinatarios = [asignado]
    enviar_a_usuarios(
        destinatarios,
        {"title": "Pedido asignado para armar",
         "body": f"El pedido {v['numero']} está pendiente de armado.",
         "url": "/armados/", "tag": tag},
    )


def confirmar_armado(armado_id, usuario):
    """Un vendedor especial confirma que armó el pedido. Gana el primero en confirmar (operación atómica)."""
    db = get_db()
    a = db.execute("SELECT a.*, v.numero, v.estado AS venta_estado FROM armados a JOIN ventas v ON v.id = a.venta_id "
                   "WHERE a.id = ?", (armado_id,)).fetchone()
    if a is None or a["venta_estado"] != "aprobada":
        raise ValueError("Ese pedido ya no está disponible.")
    if a["asignado_a"] is not None and a["asignado_a"] != usuario["id"]:
        raise ValueError("Ese pedido está asignado a otro vendedor.")
    with db:
        cur = db.execute(
            "UPDATE armados SET estado='armado', armado_por=?, fecha_armado=? WHERE id=? AND estado='pendiente'",
            (usuario["id"], ahora(), armado_id))
    if cur.rowcount == 0:
        quien = db.execute("SELECT u.nombre FROM armados a JOIN usuarios u ON u.id = a.armado_por WHERE a.id=?",
                           (armado_id,)).fetchone()
        raise ValueError(f"Ese pedido ya fue armado por {quien['nombre'] if quien else 'otro vendedor'}.")
    audit("pedido_armado", a["numero"])
    from push_notifications import cerrar_aviso_especiales
    cerrar_aviso_especiales(f"armado-{armado_id}")


def admin_confirmar_armado(venta_id, admin_id):
    """Permite al admin marcar como armado un pedido aprobado, aunque no esté asignado."""
    db = get_db()
    venta = db.execute(
        "SELECT id, numero, estado FROM ventas WHERE id = ?", (venta_id,)
    ).fetchone()
    if venta is None or venta["estado"] != "aprobada":
        raise ValueError("Solo se pueden marcar como armados los pedidos de ventas aprobadas.")
    if venta_id <= armado_desde_venta():
        raise ValueError("Esta venta no requiere armado.")
    actual = db.execute("SELECT * FROM armados WHERE venta_id = ?", (venta_id,)).fetchone()
    if actual and actual["estado"] == "armado":
        raise ValueError("Este pedido ya figura como armado.")
    fecha = ahora()
    with db:
        if actual:
            cur = db.execute(
                """UPDATE armados SET estado = 'armado', armado_por = ?, fecha_armado = ?
                   WHERE id = ? AND estado = 'pendiente'""",
                (admin_id, fecha, actual["id"]),
            )
            if cur.rowcount != 1:
                raise ValueError("El estado del pedido cambió. Recarga la página e inténtalo de nuevo.")
        else:
            db.execute(
                """INSERT INTO armados
                   (venta_id, estado, asignado_por, fecha_asignacion, armado_por, fecha_armado)
                   VALUES (?, 'armado', ?, ?, ?, ?)""",
                (venta_id, admin_id, fecha, admin_id, fecha),
            )
    audit("pedido_armado_por_admin", venta["numero"])
    if actual is not None:
        from push_notifications import cerrar_aviso_especiales
        cerrar_aviso_especiales(f"armado-{actual['id']}")


def programar_salida(armado_id, fecha_salida, usuario_id):
    """Registra la fecha de salida de un pedido armado e inicia el plazo de crédito."""
    try:
        fecha = datetime.strptime(str(fecha_salida), "%Y-%m-%d").date().isoformat()
    except (TypeError, ValueError):
        raise ValueError("Selecciona una fecha de salida válida.") from None

    db = get_db()
    armado = db.execute(
        """SELECT a.*, v.numero, v.estado AS venta_estado, v.tipo_pago
             FROM armados a JOIN ventas v ON v.id = a.venta_id
            WHERE a.id = ?""", (armado_id,)
    ).fetchone()
    if armado is None or armado["venta_estado"] != "aprobada":
        raise ValueError("El pedido no está disponible para programar su salida.")
    if armado["estado"] != "armado" or not armado["fecha_armado"]:
        raise ValueError("Solo se puede programar la salida después de armar el pedido.")

    with db:
        db.execute("UPDATE armados SET fecha_salida = ? WHERE id = ?", (fecha, armado_id))
        db.execute("UPDATE ventas SET fecha = ? WHERE id = ?", (f"{fecha} 00:00:00", armado["venta_id"]))
        if armado["tipo_pago"] == "credito":
            deuda = db.execute(
                "SELECT id, dias_credito FROM deudas WHERE venta_id = ? AND estado != 'anulada'",
                (armado["venta_id"],),
            ).fetchone()
            if deuda is None:
                raise ValueError("No se encontró la deuda activa asociada a esta venta a crédito.")
            vencimiento = sumar_dias(fecha, deuda["dias_credito"])
            db.execute(
                """UPDATE deudas SET fecha = ?, vencimiento = ?, estado = 'activa'
                   WHERE id = ?""",
                (fecha, vencimiento, deuda["id"]),
            )
            recalcular_deuda(db, deuda["id"])
    audit("fecha_salida_programada", f"{armado['numero']} fecha={fecha}")


def lineas_armado(venta_id):
    """Productos (con foto) y cantidades que hay que armar para una venta."""
    return query(
        """SELECT p.id, p.codigo, p.nombre, p.imagen, p.unidad, SUM(d.cantidad) AS cantidad
             FROM venta_detalles d JOIN productos p ON p.id = d.producto_id
            WHERE d.venta_id = ? GROUP BY p.id ORDER BY MIN(d.id)""", (venta_id,))


def contar_por_armar(usuario):
    """Pedidos pendientes: para un especial, sus pedidos y ventas sin asignar; para admin, todos."""
    desde = armado_desde_venta()
    if usuario["rol"] == "admin":
        pend = query("SELECT COUNT(*) AS n FROM armados a JOIN ventas v ON v.id=a.venta_id "
                     "WHERE a.estado='pendiente' AND v.estado='aprobada'", one=True)["n"]
        sin = query("SELECT COUNT(*) AS n FROM ventas v WHERE v.estado='aprobada' AND v.id > ? "
                    "AND NOT EXISTS (SELECT 1 FROM armados a WHERE a.venta_id=v.id)", (desde,), one=True)["n"]
        return pend + sin
    return query("SELECT COUNT(*) AS n FROM armados a JOIN ventas v ON v.id=a.venta_id "
                 "WHERE a.estado='pendiente' AND v.estado='aprobada' AND (a.asignado_a = ? OR a.asignado_a IS NULL)",
                 (usuario["id"],), one=True)["n"] + query(
        "SELECT COUNT(*) AS n FROM ventas v WHERE v.estado='aprobada' AND v.id > ? "
        "AND NOT EXISTS (SELECT 1 FROM armados a WHERE a.venta_id=v.id)",
        (desde,), one=True)["n"]


# ==================================================================== panel
def resumen_panel(usuario):
    """Cifras del panel principal. El admin ve todo; el vendedor solo lo suyo."""
    es_admin = usuario["rol"] == "admin"
    es_aprobador = es_admin or (usuario["rol"] == "vendedor" and usuario["tipo_vendedor"] == "especial")
    filtro_v = "" if es_admin else " AND vendedor_id = ?"
    args = () if es_admin else (usuario["id"],)
    mes = hoy()[:7]

    def uno(sql, extra=()):
        return query(sql, extra, one=True)

    r = {}
    if es_admin:
        r["ventas_mes"] = uno(
            """SELECT COALESCE(SUM(total_usd),0) AS t, COUNT(*) AS n FROM ventas
                WHERE estado='aprobada' AND substr(fecha,1,7)=?""", (mes,))
        r["cobrado_mes"] = total_cobrado_periodo(mes + "-01", hoy(), None)
    else:
        r["ventas_mes"] = uno(
            """SELECT COALESCE(SUM(v.total_usd),0) AS t, COUNT(*) AS n
                 FROM ventas v
                WHERE v.estado='aprobada' AND substr(v.fecha,1,7)=? AND v.vendedor_id=?""",
            (mes, usuario["id"]))
        r["cobrado_mes"] = total_cobrado_periodo(mes + "-01", hoy(), usuario["id"])
    if es_aprobador:
        r["pendientes"] = uno(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total_usd),0) AS t FROM ventas WHERE estado='pendiente'")
    else:
        r["pendientes"] = uno(
            """SELECT COUNT(*) AS n, COALESCE(SUM(v.total_usd),0) AS t
                 FROM ventas v WHERE v.estado='pendiente' AND v.vendedor_id=?""",
            (usuario["id"],))
    r["por_cobrar"] = uno(
        f"SELECT COALESCE(SUM(saldo_usd),0) AS t, COUNT(*) AS n FROM v_deudas WHERE estado='activa'{filtro_v}", args)
    r["vencidas"] = uno(
        f"SELECT COALESCE(SUM(saldo_usd),0) AS t, COUNT(*) AS n FROM v_deudas "
        f"WHERE estado='activa' AND vencimiento < ?{filtro_v}", (hoy(),) + args)
    # La alerta de stock mínimo es solo para el admin.
    r["stock_bajo"] = productos_en_alerta(8) if es_admin else []
    r["n_stock_bajo"] = len(productos_en_alerta()) if es_admin else 0
    r["ultimas"] = query(
        f"""SELECT v.id, v.numero, v.fecha, v.total, v.moneda, v.estado, c.nombre AS cliente
              FROM ventas v JOIN clientes c ON c.id = v.cliente_id
             WHERE 1=1{" AND v.vendedor_id = ?" if not es_admin else ""}
             ORDER BY v.id DESC LIMIT 6""", () if es_admin else (usuario["id"],))
    r["proximas"] = query(
        f"""SELECT id, cliente_nombre, vencimiento, saldo_usd FROM v_deudas
             WHERE estado='activa'{filtro_v} ORDER BY vencimiento ASC LIMIT 6""", args)
    if es_admin:
        r["por_vendedor"] = query(
            """SELECT u.id, u.nombre,
                      COALESCE((SELECT SUM(v.total_usd) FROM ventas v
                                WHERE v.vendedor_id=u.id AND v.estado='aprobada' AND substr(v.fecha,1,7)=?),0) AS vendido,
                      COALESCE((SELECT SUM(saldo_usd) FROM v_deudas
                                 WHERE vendedor_id=u.id AND estado='activa'),0) AS por_cobrar
                 FROM usuarios u WHERE u.rol='vendedor' AND u.activo=1 ORDER BY vendido DESC LIMIT 6""", (mes,))
    return r
