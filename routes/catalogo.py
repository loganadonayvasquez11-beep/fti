from flask import Blueprint, current_app, g, redirect, render_template, request, url_for

import pdf
from pdf_responses import responder_pdf
from db import get_db, propietario_producto, query
from services import (audit, precios_recientes, registrar_cambio_precio, registrar_movimiento_manual,
                      stock_alerta_defecto)
from utils import (ahora, aviso, especial_o_admin_required, login_required, roles_required, to_float,
                   parse_decimal_input, to_int)
from werkzeug.utils import secure_filename
from pathlib import Path
import uuid

bp = Blueprint("catalogo", __name__)


@bp.route("/productos")
@login_required
def productos():
    q = request.args.get("q", "").strip()
    cat = to_int(request.args.get("categoria"))
    bajo = request.args.get("bajo") == "1"
    ver_inactivos = request.args.get("inactivos") == "1" and g.user["rol"] == "admin"
    defecto = stock_alerta_defecto()
    sql = """SELECT p.*, c.nombre AS categoria, COALESCE(NULLIF(p.stock_minimo, 0), ?) AS minimo_ef
               FROM productos p LEFT JOIN categorias c ON c.id = p.categoria_id WHERE 1=1"""
    args = [defecto]
    if not ver_inactivos:
        sql += " AND p.activo = 1"
    if q:
        for termino in q.split():
            sql += " AND (p.nombre LIKE ? OR p.codigo LIKE ? OR c.nombre LIKE ?)"
            args += [f"%{termino}%"] * 3
    if cat:
        sql += " AND p.categoria_id = ?"; args.append(cat)
    if bajo:
        sql += " AND p.stock <= COALESCE(NULLIF(p.stock_minimo, 0), ?)"; args.append(defecto)
    sql += " ORDER BY p.nombre"
    recientes = precios_recientes()
    return render_template("productos/lista.html", productos=query(sql, args),
                           categorias=query("SELECT * FROM categorias WHERE activo=1 ORDER BY nombre"),
                           q=q, cat=cat, bajo=bajo, inactivos=ver_inactivos,
                           recientes=recientes, ids_recientes={r["producto_id"] for r in recientes})


@bp.route("/productos/lista.pdf")
@especial_o_admin_required
def productos_pdf():
    filas = query("""SELECT p.codigo, p.nombre, p.unidad, c.nombre AS categoria, p.precio_mayor_usd
                       FROM productos p LEFT JOIN categorias c ON c.id = p.categoria_id
                      WHERE p.activo = 1 ORDER BY c.nombre IS NULL, c.nombre, p.nombre""")
    audit("lista_stock_pdf", f"{g.user['usuario']} ({len(filas)} productos)")
    return responder_pdf(lambda escala: pdf.lista_mercancia(filas, escala), f"lista_mercancia_{ahora()[:10]}.pdf")


def _leer_producto(f):
    codigo, nombre = f.get("codigo", "").strip().upper(), f.get("nombre", "").strip()
    minimo_texto = f.get("stock_minimo", "").strip()
    if not codigo:
        return None, "El código del producto es obligatorio: escríbelo tú mismo."
    if not nombre:
        return None, "El nombre del producto es obligatorio."
    if not to_int(f.get("categoria_id")):
        return None, "Selecciona la categoría del producto."
    try:
        minimo = int(minimo_texto) if minimo_texto else 0
    except ValueError:
        return None, "La alerta mínima debe ser un número entero."
    if minimo < 0:
        return None, "La alerta mínima no puede ser negativa."
    try:
        mayor = parse_decimal_input(f.get("precio_mayor_usd"), "El precio al mayor")
    except ValueError as e:
        return None, str(e)
    if mayor < 0:
        return None, "El precio no puede ser negativo."
    return {
        "codigo": codigo, "nombre": nombre, "categoria_id": to_int(f.get("categoria_id")) or None,
        "unidad": f.get("unidad", "und").strip() or "und", "mayor": mayor,
        "minimo": minimo,
    }, None


def _codigo_repetido(db, codigo, excluir_id=None):
    fila = db.execute("SELECT id FROM productos WHERE codigo = ?", (codigo,)).fetchone()
    return bool(fila) and fila["id"] != excluir_id


def _quitar_imagen_archivo(ruta):
    if not ruta:
        return
    destino = Path(current_app.static_folder) / ruta
    try:
        destino.unlink()
    except FileNotFoundError:
        pass


def _guardar_imagen(archivo, imagen_actual=None):
    if not archivo or not archivo.filename:
        return imagen_actual, None
    ext = Path(archivo.filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return imagen_actual, "Formato de imagen no permitido. Usa JPG, PNG, WEBP o GIF."
    carpeta = Path(current_app.static_folder) / "uploads" / "productos"
    carpeta.mkdir(parents=True, exist_ok=True)
    nombre = f"{uuid.uuid4().hex}{ext}"
    archivo.save(carpeta / nombre)
    return f"uploads/productos/{nombre}", None


@bp.route("/productos/nuevo", methods=["GET", "POST"])
@roles_required("admin")
def producto_nuevo():
    cats = query("SELECT * FROM categorias WHERE activo=1 ORDER BY nombre")
    if request.method == "POST":
        d, error = _leer_producto(request.form)
        if d and g.user["rol"] != "admin":
            d["minimo"] = 0
        db = get_db()
        if not error and _codigo_repetido(db, d["codigo"]):
            error = f"El código {d['codigo']} ya está asignado a otro producto."
        imagen, error_img = _guardar_imagen(request.files.get("imagen"))
        error = error or error_img
        if error:
            aviso(error, "error")
            return render_template("productos/form.html", p=request.form, categorias=cats, nuevo=True)
        with db:
            cur = db.execute(
                """INSERT INTO productos (codigo, nombre, imagen, categoria_id, unidad, precio_mayor_usd,
                   stock_minimo, propietario, creado) VALUES (?,?,?,?,?,?,?,?,?)""",
                (d["codigo"], d["nombre"], imagen, d["categoria_id"], d["unidad"], d["mayor"],
                 d["minimo"], propietario_producto(d["codigo"]), ahora()))
        producto_id = cur.lastrowid
        inicial = to_float(request.form.get("stock_inicial"))
        if inicial > 0:
            registrar_movimiento_manual(producto_id, "entrada", inicial, "Stock inicial", g.user["id"])
        audit("producto_creado", f"{d['codigo']} por {g.user['usuario']}")
        aviso("Producto creado.")
        return redirect(url_for("catalogo.productos"))
    return render_template("productos/form.html", p={"unidad": "und"}, categorias=cats, nuevo=True)


@bp.route("/productos/<int:pid>/editar", methods=["GET", "POST"])
@roles_required("admin")
def producto_editar(pid):
    p = query("SELECT * FROM productos WHERE id = ?", (pid,), one=True)
    if p is None:
        return redirect(url_for("catalogo.productos"))
    cats = query("SELECT * FROM categorias WHERE activo=1 ORDER BY nombre")
    if request.method == "POST":
        d, error = _leer_producto(request.form)
        if not error and _codigo_repetido(get_db(), d["codigo"], pid):
            error = f"El código {d['codigo']} ya está asignado a otro producto."
        if request.files.get("imagen") and request.files["imagen"].filename:
            imagen, error_img = _guardar_imagen(request.files.get("imagen"), p["imagen"])
        elif request.form.get("quitar_imagen"):
            _quitar_imagen_archivo(p["imagen"])
            imagen = None
            error_img = None
        else:
            imagen = p["imagen"]
            error_img = None
        error = error or error_img
        if error:
            aviso(error, "error")
            return render_template("productos/form.html", p=request.form, categorias=cats, nuevo=False, pid=pid)
        db = get_db()
        es_admin_ = g.user["rol"] == "admin"
        minimo = d["minimo"] if es_admin_ else p["stock_minimo"]
        activo = (1 if request.form.get("activo") else 0) if es_admin_ else p["activo"]
        db.execute(
            """UPDATE productos SET codigo=?, nombre=?, imagen=?, categoria_id=?, unidad=?,
               precio_mayor_usd=?, stock_minimo=?, activo=?, propietario=? WHERE id=?""",
            (d["codigo"], d["nombre"], imagen, d["categoria_id"], d["unidad"], d["mayor"],
             minimo, activo, propietario_producto(d["codigo"]), pid))
        cambio = registrar_cambio_precio(db, pid, g.user["id"], p["precio_mayor_usd"], d["mayor"])
        db.commit()
        if request.files.get("imagen") and request.files["imagen"].filename and p["imagen"] and p["imagen"] != imagen:
            _quitar_imagen_archivo(p["imagen"])
        elif request.form.get("quitar_imagen") and p["imagen"]:
            _quitar_imagen_archivo(p["imagen"])
        audit("producto_editado", f"{d['codigo']} por {g.user['usuario']}; mayor {p['precio_mayor_usd']}→{d['mayor']}"
                                  + ("; precio actualizado 48 h" if cambio else ""))
        aviso("Producto actualizado.")
        return redirect(url_for("catalogo.productos"))
    return render_template("productos/form.html", p=p, categorias=cats, nuevo=False, pid=pid)


@bp.route("/categorias", methods=["GET", "POST"])
@roles_required("admin")
def categorias():
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        if not nombre:
            aviso("Escribe un nombre para la categoría.", "error")
        elif query("SELECT 1 FROM categorias WHERE nombre = ? COLLATE NOCASE", (nombre,), one=True):
            aviso("Esa categoría ya existe.", "error")
        else:
            db = get_db()
            db.execute("INSERT INTO categorias (nombre) VALUES (?)", (nombre,))
            db.commit()
            audit("categoria_creada", nombre)
            aviso("Categoría creada.")
        return redirect(url_for("catalogo.categorias"))
    lista = query("""SELECT c.*, (SELECT COUNT(*) FROM productos p WHERE p.categoria_id = c.id AND p.activo=1) AS n
                       FROM categorias c ORDER BY c.nombre""")
    return render_template("productos/categorias.html", categorias=lista)


@bp.route("/categorias/<int:cid>/estado", methods=["POST"])
@roles_required("admin")
def categoria_estado(cid):
    db = get_db()
    db.execute("UPDATE categorias SET activo = 1 - activo WHERE id = ?", (cid,))
    db.commit()
    audit("categoria_estado", f"id {cid}")
    return redirect(url_for("catalogo.categorias"))


@bp.route("/inventario/movimiento", methods=["GET", "POST"])
@roles_required("admin")
def movimiento():
    prods = query("SELECT id, codigo, nombre, stock, unidad FROM productos WHERE activo=1 ORDER BY nombre")
    if request.method == "POST":
        try:
            registrar_movimiento_manual(
                to_int(request.form.get("producto_id")), request.form.get("tipo", ""),
                to_float(request.form.get("cantidad")), request.form.get("motivo", "").strip(), g.user["id"])
            audit("movimiento_stock", f"{request.form.get('tipo')} prod={request.form.get('producto_id')}")
            aviso("Movimiento de stock registrado.")
            return redirect(url_for("catalogo.movimiento", producto=request.form.get("producto_id")))
        except ValueError as e:
            aviso(str(e), "error")
    return render_template("productos/movimiento.html", productos=prods,
                           seleccionado=to_int(request.args.get("producto")))
@bp.route("/productos/<int:pid>/eliminar", methods=["POST"])
@roles_required("admin")
def producto_eliminar(pid):
    p = query("SELECT * FROM productos WHERE id=?", (pid,), one=True)
    if not p:
        aviso("Producto no encontrado.", "error")
        return redirect(url_for("catalogo.productos"))
    db = get_db()
    tiene_historial = query("SELECT 1 FROM venta_detalles WHERE producto_id=? LIMIT 1", (pid,), one=True) or query(
        "SELECT 1 FROM movimientos_stock WHERE producto_id=? LIMIT 1", (pid,), one=True)
    if tiene_historial:
        db.execute("UPDATE productos SET activo=0 WHERE id=?", (pid,))
        aviso("El producto tiene historial; se desactivó para conservar las ventas y los movimientos de stock.")
        audit("producto_desactivado", p["codigo"])
    else:
        db.execute("DELETE FROM productos WHERE id=?", (pid,))
        aviso("Producto eliminado.")
        audit("producto_eliminado", p["codigo"])
    db.commit()
    return redirect(url_for("catalogo.productos"))
