import re
from io import BytesIO
from xml.sax.saxutils import escape

from flask import send_file
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _nombre_hoja(nombre, usadas):
    base = re.sub(r"[\\/*?:\[\]]", " ", nombre).strip()[:31] or "Datos"
    candidato = base
    indice = 2
    while candidato in usadas:
        sufijo = f" {indice}"
        candidato = f"{base[:31 - len(sufijo)]}{sufijo}"
        indice += 1
    usadas.add(candidato)
    return candidato


def _crear_excel(titulo, periodo, secciones):
    libro = Workbook()
    resumen = libro.active
    resumen.title = "Resumen"
    resumen.append([titulo])
    resumen["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    resumen["A1"].fill = PatternFill("solid", fgColor="183153")
    resumen.append(["Período", periodo])
    resumen.column_dimensions["A"].width = 28
    resumen.column_dimensions["B"].width = 42

    usadas = {"Resumen"}
    for seccion in secciones:
        hoja = libro.create_sheet(_nombre_hoja(seccion["titulo"], usadas))
        hoja.append([seccion["titulo"]])
        hoja["A1"].font = Font(bold=True, size=14, color="FFFFFF")
        hoja["A1"].fill = PatternFill("solid", fgColor="183153")
        hoja.append(seccion["columnas"])
        for celda in hoja[2]:
            celda.font = Font(bold=True, color="FFFFFF")
            celda.fill = PatternFill("solid", fgColor="315B85")
            celda.alignment = Alignment(wrap_text=True, vertical="top")
        for fila in seccion["filas"]:
            fila_excel = hoja.max_row + 1
            for columna, valor in enumerate(fila, start=1):
                celda = hoja.cell(row=fila_excel, column=columna, value=valor)
                if isinstance(valor, str):
                    celda.data_type = "s"
                if isinstance(valor, float):
                    celda.number_format = "0.00"
                celda.alignment = Alignment(vertical="top", wrap_text=True)
        if seccion["columnas"]:
            hoja.auto_filter.ref = f"A2:{hoja.cell(row=max(2, hoja.max_row), column=len(seccion['columnas'])).coordinate}"
            hoja.freeze_panes = "A3"
        for celdas in hoja.columns:
            letra = celdas[0].column_letter
            longitud = max((len(str(celda.value or "")) for celda in celdas), default=10)
            hoja.column_dimensions[letra].width = min(max(longitud + 2, 12), 38)

    salida = BytesIO()
    libro.save(salida)
    salida.seek(0)
    return salida


def _crear_pdf(titulo, periodo, secciones):
    salida = BytesIO()
    documento = SimpleDocTemplate(
        salida, pagesize=landscape(A4), leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=12 * mm, bottomMargin=12 * mm,
    )
    estilos = getSampleStyleSheet()
    estilo_celda = ParagraphStyle(
        "ExportCell", parent=estilos["BodyText"], fontName="Helvetica",
        fontSize=7, leading=8, spaceAfter=0,
    )
    estilo_titulo = ParagraphStyle(
        "ExportTitle", parent=estilos["Title"], fontName="Helvetica-Bold",
        fontSize=16, leading=20, textColor=colors.HexColor("#183153"),
    )
    elementos = [
        Paragraph(escape(titulo), estilo_titulo),
        Spacer(1, 4 * mm),
        Paragraph(f"<b>Período:</b> {escape(periodo)}", estilos["BodyText"]),
        Spacer(1, 5 * mm),
    ]
    ancho = documento.width
    for seccion in secciones:
        elementos.append(Paragraph(escape(seccion["titulo"]), estilos["Heading2"]))
        if seccion["columnas"]:
            datos = [[
                Paragraph(escape(str(valor)), estilo_celda)
                for valor in seccion["columnas"]
            ]]
            datos.extend([
                [Paragraph(escape("" if valor is None else str(valor)), estilo_celda)
                 for valor in fila]
                for fila in seccion["filas"]
            ])
            tabla = Table(
                datos,
                colWidths=[ancho / len(seccion["columnas"])] * len(seccion["columnas"]),
                repeatRows=1,
                hAlign="LEFT",
            )
            tabla.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#315B85")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            elementos.append(tabla)
        else:
            elementos.append(Paragraph("Sin registros para este período.", estilos["BodyText"]))
        elementos.append(Spacer(1, 5 * mm))
    documento.build(elementos)
    salida.seek(0)
    return salida


def responder_exportacion(formato, nombre, titulo, periodo, secciones):
    if formato == "xlsx":
        return send_file(
            _crear_excel(titulo, periodo, secciones),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"{nombre}.xlsx",
        )
    if formato == "pdf":
        return send_file(
            _crear_pdf(titulo, periodo, secciones),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{nombre}.pdf",
        )
    raise ValueError("Formato de exportación no válido.")
