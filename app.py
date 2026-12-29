import os
import smtplib
import ssl
from datetime import timedelta, timezone
from email.message import EmailMessage

import click
from flask import Flask, g, render_template, request, send_from_directory, session

import db
from config import Config
from services import (contar_por_armar, estado_vencimiento, get_config, productos_en_alerta,
                      vendedores_especiales)
from utils import (csrf_field, csrf_token, fmt_fecha, fmt_fechahora, fmt_money, fmt_num,
                   fmt_qty, hoy, verificar_csrf)


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.config["VAPID_PUBLIC_KEY"] = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    app.config["VAPID_PRIVATE_KEY"] = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    app.config["VAPID_SUBJECT"] = os.environ.get("VAPID_SUBJECT", "").strip()
    db.init_app(app)

    with app.app_context():
        connection = db.get_db()
        if db.table_exists(connection, "usuarios"):
            db.migrar_roles_y_colores(connection)
            db.migrar_solo_mayor(connection)
            db.migrar_productos_socios(connection)

    @app.get("/service-worker.js")
    def service_worker():
        response = send_from_directory(app.static_folder, "service-worker.js")
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response

    app.add_template_filter(fmt_num, "num")
    app.add_template_filter(fmt_qty, "qty")
    app.add_template_filter(fmt_fecha, "fecha")
    app.add_template_filter(fmt_fechahora, "fechahora")
    app.add_template_filter(fmt_money, "money")
    app.add_template_global(estado_vencimiento, "estado_deuda")
    app.add_template_global(vendedores_especiales, "vendedores_especiales")

    @app.before_request
    def cargar_usuario():
        uid = session.get("uid")
        g.user = db.query("SELECT * FROM usuarios WHERE id = ? AND activo = 1", (uid,), one=True) if uid else None
        if request.method == "POST":
            verificar_csrf()

    @app.context_processor
    def globales():
        datos = {
            "csrf_field": csrf_field, "csrf_token": csrf_token,
            "estado_deuda": estado_vencimiento, "hoy": hoy(),
        }
        if g.get("user") is not None:
            datos["empresa"] = get_config("empresa_nombre", "Inventario")
            es_esp = g.user["rol"] == "vendedor" and g.user["tipo_vendedor"] == "especial"
            datos["puede_ver_stock"] = g.user["rol"] == "admin" or es_esp
            datos["es_especial"] = es_esp
            if g.user["rol"] == "vendedor":
                datos["n_carrito"] = len(session.get("carrito", {}))
            if g.user["rol"] == "admin" or es_esp:
                datos["n_por_armar"] = contar_por_armar(g.user)
            if g.user["rol"] == "admin" or es_esp:
                datos["n_pendientes"] = db.query(
                    "SELECT COUNT(*) AS n FROM ventas WHERE estado='pendiente'", one=True)["n"]
            if g.user["rol"] == "admin":
                datos["n_stock_alerta"] = len(productos_en_alerta())
        return datos

    from routes import (admin, armados, auth, automaticos, catalogo, clientes, deudas,
                        notificaciones, panel, ventas)
    for modulo in (auth, panel, clientes, catalogo, ventas, deudas, admin, armados,
                   automaticos, notificaciones):
        app.register_blueprint(modulo.bp)

    if os.environ.get("ENABLE_ARCHIVE_SCHEDULER", "1") == "1" and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            zona_local = timezone(timedelta(hours=app.config.get("UTC_OFFSET_HORAS", -4)))
            scheduler = BackgroundScheduler(daemon=True, timezone=zona_local)
            def _limpiar_archivos_diarios_job():
                with app.app_context():
                    try:
                        from archivos import limpiar_archivos_historicos_vencidos
                        limpiar_archivos_historicos_vencidos()
                    except Exception:
                        app.logger.exception("Falló la limpieza diaria de archivos históricos")
            scheduler.add_job(_limpiar_archivos_diarios_job, "cron", hour=0, minute=0,
                              id="limpieza_archivo_historico_diaria",
                              replace_existing=True, max_instances=1)
            scheduler.start()
            app.extensions["archive_scheduler"] = scheduler
        except ImportError:
            app.logger.warning("APScheduler no instalado: los archivos vencidos se limpiarán al abrir la sección o generar el PDF.")

    @app.errorhandler(403)
    def prohibido(e):
        return render_template("error.html", codigo=403, mensaje="No tienes permiso para ver esta página."), 403

    @app.errorhandler(404)
    def no_encontrado(e):
        return render_template("error.html", codigo=404, mensaje="No encontramos lo que buscas."), 404

    @app.errorhandler(400)
    def mala_peticion(e):
        return render_template("error.html", codigo=400, mensaje=getattr(e, "description", "Petición inválida.")), 400

    @app.cli.command("init-db")
    @click.option("--demo", is_flag=True, help="Carga datos de ejemplo.")
    def init_db_cmd(demo):
        if not os.environ.get("INITIAL_ADMIN_PASSWORD"):
            raise click.ClickException(
                "Define INITIAL_ADMIN_PASSWORD antes de inicializar una base sin administrador."
            )
        if demo and not os.environ.get("DEMO_USER_PASSWORD"):
            raise click.ClickException(
                "Define DEMO_USER_PASSWORD para cargar los vendedores de demostración."
            )
        db.init_db(demo=demo)
        click.echo("Base de datos lista.")

    @app.cli.command("migrate-postgresql-to-sqlite")
    @click.option("--destination", help="Archivo SQLite de destino; por defecto DATABASE_PATH.")
    def migrate_postgresql_to_sqlite_cmd(destination):
        source_url = (os.environ.get("POSTGRESQL_SOURCE_URL")
                      or os.environ.get("DATABASE_URL", "")).strip()
        if not source_url:
            raise click.ClickException(
                "Define POSTGRESQL_SOURCE_URL (o DATABASE_URL) para leer la base PostgreSQL."
            )
        from migrar_postgresql_sqlite import migrate_postgresql_to_sqlite
        ruta = destination or app.config["DATABASE_PATH"]
        try:
            migrate_postgresql_to_sqlite(source_url, ruta)
        except (OSError, RuntimeError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Migración verificada. Base SQLite creada en: {ruta}")

    @app.cli.command("archive-daily")
    def archive_daily_cmd():
        from archivos import generar_archivo_diario
        fila, creado = generar_archivo_diario(None)
        click.echo(("PDF generado: " if creado else "PDF actualizado: ") + fila["ruta"])

    @app.cli.command("send-daily-archive")
    def send_daily_archive_cmd():
        from datetime import datetime

        from archivos import generar_archivo_diario, resolver_ruta_archivo_historico
        from utils import hoy

        usuario = os.environ.get("SMTP_USERNAME", "").strip()
        contrasena = os.environ.get("SMTP_PASSWORD", "")
        destinatario = os.environ.get("DAILY_ARCHIVE_RECIPIENT", "").strip()
        servidor = os.environ.get("SMTP_SERVER", "smtp.gmail.com").strip()
        remitente = os.environ.get("SMTP_SENDER", usuario).strip()
        try:
            puerto = int(os.environ.get("SMTP_PORT", "465"))
        except ValueError as exc:
            raise click.ClickException("SMTP_PORT debe ser 465 o 587.") from exc

        if not usuario or not contrasena or not destinatario:
            raise click.ClickException(
                "Configura SMTP_USERNAME, SMTP_PASSWORD y DAILY_ARCHIVE_RECIPIENT "
                "en la tarea programada."
            )
        if not servidor or not remitente or puerto not in (465, 587):
            raise click.ClickException(
                "SMTP_SERVER y SMTP_SENDER deben ser válidos; SMTP_PORT debe ser 465 o 587."
            )

        fecha = datetime.strptime(hoy(), "%Y-%m-%d").date() - timedelta(days=1)
        fecha_iso = fecha.strftime("%Y-%m-%d")
        fecha_texto = fecha.strftime("%d-%m-%Y")
        fila, _ = generar_archivo_diario(fecha_reporte=fecha_iso)
        ruta_pdf = resolver_ruta_archivo_historico(fila["ruta"])

        mensaje = EmailMessage()
        mensaje["From"] = remitente
        mensaje["To"] = destinatario
        mensaje["Subject"] = f"Histórico diario - {fecha_texto}"
        mensaje.set_content(
            f"Adjunto encontrarás el histórico diario correspondiente al {fecha_texto}."
        )
        mensaje.add_attachment(
            ruta_pdf.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=f"Historico diario - {fecha_texto}.pdf",
        )

        try:
            if puerto == 465:
                with smtplib.SMTP_SSL(
                    servidor, puerto, timeout=30, context=ssl.create_default_context()
                ) as smtp:
                    smtp.login(usuario, contrasena)
                    smtp.send_message(mensaje)
            else:
                with smtplib.SMTP(servidor, puerto, timeout=30) as smtp:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.login(usuario, contrasena)
                    smtp.send_message(mensaje)
        except (OSError, smtplib.SMTPException) as exc:
            raise click.ClickException(f"No se pudo enviar el histórico por correo: {exc}") from exc

        click.echo(f"Histórico de {fecha_texto} enviado a {destinatario}.")

    return app


app = create_app()

if __name__ == "__main__":
    with app.app_context():
        db.init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
