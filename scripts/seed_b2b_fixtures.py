"""Generate realistic messy B2B multi-column & split-table PDFs plus matching SQLite inventory DB."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pymupdf as fitz


def _draw_grid_table(
    page: fitz.Page,
    x0: float,
    y0: float,
    col_widths: list[float],
    row_height: float,
    rows: list[list[str]],
    *,
    header_fill: tuple[float, float, float] = (0.90, 0.93, 0.97),
) -> float:
    """Draw a real ruled grid table that PyMuPDF `find_tables()` detects cleanly."""
    y = y0
    for r_idx, row in enumerate(rows):
        x = x0
        for c_idx, cell in enumerate(row):
            w = col_widths[c_idx]
            rect = fitz.Rect(x, y, x + w, y + row_height)
            if r_idx == 0:
                page.draw_rect(rect, color=(0.2, 0.2, 0.2), fill=header_fill, width=0.6)
                fontname = "helv"
                fontsize = 8.5
            else:
                page.draw_rect(rect, color=(0.35, 0.35, 0.35), width=0.5)
                fontname = "helv"
                fontsize = 8.0
            page.insert_textbox(
                fitz.Rect(x + 4, y + 4, x + w - 4, y + row_height - 3),
                cell,
                fontname=fontname,
                fontsize=fontsize,
            )
            x += w
        y += row_height
    return y


def build_purchase_order_pdf(output_path: Path) -> None:
    """Create a 2-page B2B purchase order with 2-column clauses and a cross-page split table."""
    doc = fitz.open()

    # Page 1: Title banner + 2-column terms + first half of items table
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((40, 46), "ORDEN DE COMPRA B2B: OC-2026-8841", fontsize=14, fontname="helv")
    p1.insert_text(
        (40, 64),
        "Cliente: Ferreteria Industrial del Quindio SAS | Fecha: 2026-12-04 | Moneda: COP",
        fontsize=9,
    )

    # Two independent narrow columns (left x: 40..280, right x: 310..555)
    p1.insert_textbox(
        fitz.Rect(40, 88, 280, 175),
        "CONDICIONES COMERCIALES Y CREDITO:\n"
        "Plazo de pago neto a 30 dias calendario tras radicacion de factura electronica DIAN. "
        "Descuento del 3% por pronto pago antes de 10 dias.",
        fontsize=9,
    )
    p1.insert_textbox(
        fitz.Rect(310, 88, 555, 175),
        "ENTREGA EN BODEGA Y PENALIDADES:\n"
        "Entregar en Bodega Central Armenia Km 4 Via El Eden. "
        "Retraso superior a 48 horas genera penalidad del 1.5% diario sobre el saldo pendiente.",
        fontsize=9,
    )

    p1.insert_text((40, 198), "DETALLE DE ITEMS SOLICITADOS:", fontsize=10.5)
    p1_rows = [
        ["SKU", "Descripcion", "Presentacion", "Cant.", "Precio Unit."],
        ["VALV-4402-INOX", "Valvula bola acero inox 2 pulg", "unidad", "18", "$184.000"],
        ["TORN-M8X40-G8", "Tornillo hexagonal grado 8 zinc", "caja x 100 und", "25", "$42.500"],
        ["TUBO-PVC-110MM", "Tuberia presion PVC 110mm x 6m", "tubo x 6 m", "40", "$69.900"],
    ]
    _draw_grid_table(p1, 40, 212, [105, 170, 95, 50, 95], 28, p1_rows)

    # Page 2: Continuation of the same table (no prose between!) + closing note
    p2 = doc.new_page(width=595, height=842)
    p2_rows = [
        ["SKU", "Descripcion", "Presentacion", "Cant.", "Precio Unit."],
        ["CEMENT-GRIS-50KG", "Cemento estructural uso general", "bulto x 50 kg", "120", "$34.800"],
        ["EMPAQ-EPDM-44", "Empaque brida EPDM alta temp", "paquete x 12 und", "15", "$58.000"],
        ["CABLE-THHN-12AWG", "Conductor cobre THHN 12 AWG", "rollo x 100 m", "10", "$245.000"],
    ]
    end_y = _draw_grid_table(p2, 40, 50, [105, 170, 95, 50, 95], 28, p2_rows)
    p2.insert_textbox(
        fitz.Rect(40, end_y + 20, 555, end_y + 90),
        "OBSERVACIONES DE RECEPCION:\n"
        "No se aceptan entregas parciales de CABLE-THHN-12AWG sin certificado RETIE vigente ni "
        "bultos de cemento con humedad.",
        fontsize=9.5,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    doc.close()


def build_technical_catalog_pdf(output_path: Path) -> None:
    """Create a 2-column technical spec sheet with equipment compatibility table."""
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((40, 46), "FICHA TECNICA DE EQUIPOS INDUSTRIALES Y FRIO", fontsize=13.5)

    p1.insert_textbox(
        fitz.Rect(40, 74, 280, 175),
        "PROTOCOLO DE INSTALACION ELECTRICA:\n"
        "Todo compresor trifasico de 220V requiere guardamotor termomagnetico calibrado al 115% "
        "de corriente nominal y proteccion contra inversion de fase.",
        fontsize=9,
    )
    p1.insert_textbox(
        fitz.Rect(310, 74, 555, 175),
        "GARANTIA Y MANTENIMIENTO PREVENTIVO:\n"
        "La garantia de 24 meses queda anulada si no se registra limpieza de condensador cada 90 dias "
        "y verificacion de recalentamiento.",
        fontsize=9,
    )

    p1.insert_text((40, 198), "TABLA DE COMPATIBILIDAD Y TORQUE:", fontsize=10.5)
    rows = [
        ["SKU", "Componente", "Refrigerante / Voltaje", "Presion Max", "Torque / Nota"],
        ["COMP-R410A-3HP", "Compresor Scroll 3HP", "R410A / 220V 3F", "42 bar", "Ajuste base 28 Nm"],
        ["VALV-EXP-025", "Valvula expansion term.", "R404A - R410A", "38 bar", "Bulbo aislado en succion"],
        ["TERM-DIG-STC1000", "Controlador digital doble", "110V-220V AC", "N/A", "Sonda NTC 10k incluida"],
    ]
    _draw_grid_table(p1, 40, 212, [105, 130, 110, 70, 100], 28, rows)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    doc.close()


def seed_sqlite_db(db_path: Path) -> None:
    """Seed realistic B2B catalog & orders tables for hybrid lookup and Week 3 MCP."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                sku TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                unit TEXT NOT NULL,
                unit_price_cop INTEGER NOT NULL,
                stock_qty INTEGER NOT NULL,
                requires_cert TEXT
            );
            CREATE TABLE IF NOT EXISTS purchase_orders (
                order_id TEXT PRIMARY KEY,
                customer_name TEXT NOT NULL,
                status TEXT NOT NULL,
                payment_terms_days INTEGER NOT NULL,
                delivery_address TEXT NOT NULL
            );
            """
        )
        products = [
            ("VALV-4402-INOX", "Valvula bola acero inox 2 pulg", "unidad", 184000, 42, None),
            ("TORN-M8X40-G8", "Tornillo hexagonal grado 8 zinc", "caja x 100 und", 42500, 130, None),
            ("TUBO-PVC-110MM", "Tuberia presion PVC 110mm x 6m", "tubo x 6 m", 69900, 85, None),
            ("CEMENT-GRIS-50KG", "Cemento estructural uso general", "bulto x 50 kg", 34800, 310, None),
            ("EMPAQ-EPDM-44", "Empaque brida EPDM alta temp", "paquete x 12 und", 58000, 24, None),
            ("CABLE-THHN-12AWG", "Conductor cobre THHN 12 AWG", "rollo x 100 m", 245000, 19, "RETIE"),
            ("COMP-R410A-3HP", "Compresor Scroll 3HP", "unidad", 2450000, 6, None),
            ("VALV-EXP-025", "Valvula expansion termostatica", "unidad", 315000, 14, None),
            ("TERM-DIG-STC1000", "Controlador digital doble", "unidad", 92000, 35, None),
        ]
        cur.executemany(
            """
            INSERT OR REPLACE INTO products (sku, name, unit, unit_price_cop, stock_qty, requires_cert)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            products,
        )
        cur.execute(
            """
            INSERT OR REPLACE INTO purchase_orders (order_id, customer_name, status, payment_terms_days, delivery_address)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "OC-2026-8841",
                "Ferreteria Industrial del Quindio SAS",
                "PENDING_DISPATCH",
                30,
                "Bodega Central Armenia Km 4 Via El Eden",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def main() -> None:
    fixtures_dir = Path("data/fixtures")
    build_purchase_order_pdf(fixtures_dir / "orden_compra_OC-2026-8841.pdf")
    build_technical_catalog_pdf(fixtures_dir / "ficha_tecnica_equipos_frio.pdf")
    seed_sqlite_db(Path("data/business.db"))
    print("Seeded messy B2B PDF fixtures and SQLite database.")


if __name__ == "__main__":
    main()
