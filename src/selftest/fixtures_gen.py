"""Pure Local Binary Fixture Generator for the 5 Mandatory `--selftest` Scenarios.

Generates real binary PDFs and camera-style raster images in memory ($0 external network calls):
1. `saas_invoice_digital.pdf`: Vector SaaS Invoice PDF (EUR, DE VAT, IBAN, PO Ref, EPC QR, 3 line items)
2. `camera_receipt_tilted.jpg`: Tilted (2.0 deg), textured camera receipt JPG with EPC QR -> local CPU OCR
3. `bank_statement_3page.pdf`: 3-page continuous Bank Statement PDF (18 transactions, Opening -> Closing balance)
4. `invoice_tampered_1usd.pdf`: Intentionally tampered Invoice PDF ($1.00 Grand Total discrepancy)
5. `encrypted_statement_aes256.pdf`: AES-256 password-encrypted Bank Statement PDF (`BifrostVault#2026`)
"""

from __future__ import annotations

import io
from decimal import Decimal
from typing import Dict, List, Tuple

import cv2
import numpy as np
import pypdf
from PIL import Image, ImageDraw, ImageFont
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, LETTER
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from ..core.tax_validators import validate_tax_id


def _find_valid_de_vat() -> str:
    # Deterministically pick a valid German Ust-IdNr passing ISO 7064 Mod 11,10
    base8 = "12948371"
    for d in range(10):
        cand = f"DE{base8}{d}"
        _, ok = validate_tax_id(cand)
        if ok is True:
            return cand
    return "DE129483710"


VALID_DE_VAT = _find_valid_de_vat()
VALID_DE_IBAN = "DE89370400440532013000"
VALID_US_EIN = "47-8291045"
ENCRYPTED_PDF_PASSWORD = "BifrostVault#2026"


def _make_qr_drawing(payload: str, size_pt: float = 96.0) -> Drawing:
    qr_widget = QrCodeWidget(payload)
    bounds = qr_widget.getBounds()
    w = bounds[2] - bounds[0]
    h = bounds[3] - bounds[1]
    d = Drawing(size_pt, size_pt, transform=[size_pt / w, 0, 0, size_pt / h, 0, 0])
    d.add(qr_widget)
    return d


def _make_qr_pil_image(payload: str, box_px: int = 240) -> Image.Image:
    """Renders a crisp QR matrix directly from reportlab QrCodeWidget modules into a PIL Image."""
    qr_widget = QrCodeWidget(payload)
    qr_widget.qr.make()
    matrix = qr_widget.qr.modules
    n = len(matrix)
    quiet = 4
    total = n + quiet * 2
    cell = max(3, box_px // total)
    img_sz = total * cell
    arr = np.full((img_sz, img_sz), 255, dtype=np.uint8)
    for r in range(n):
        for c in range(n):
            if matrix[r][c]:
                y0 = (r + quiet) * cell
                x0 = (c + quiet) * cell
                arr[y0 : y0 + cell, x0 : x0 + cell] = 0
    return Image.fromarray(arr, mode="L").convert("RGB")


def build_saas_digital_invoice_pdf() -> bytes:
    """Scenario 1: Lossless vector SaaS Invoice PDF (EUR 2,355.00 exact, EPC QR, valid DE VAT & IBAN)."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm)
    styles = getSampleStyleSheet()
    story = []

    story.append(Paragraph("<b>TAX INVOICE</b>", styles["Title"]))
    story.append(Paragraph("Vendor: Bifrost Cloud Systems GmbH", styles["Normal"]))
    story.append(Paragraph(f"VAT ID: {VALID_DE_VAT} | IBAN: {VALID_DE_IBAN}", styles["Normal"]))
    story.append(Paragraph("Bill To: Nordstern Logistics AG", styles["Normal"]))
    story.append(Paragraph("Invoice Number: INV-2026-1042 | PO Number: PO-2026-88410", styles["Normal"]))
    story.append(Paragraph("Issue Date: 2026-12-01 | Due Date: 2026-12-31 | Currency: EUR", styles["Normal"]))
    story.append(Spacer(1, 6 * mm))

    table_data = [
        ["SKU", "Description", "Quantity", "Unit Price", "Tax %", "Line Total"],
        ["SAAS-ENT-10", "Enterprise FinOps API Seat", "10", "120.00", "19%", "1200.00"],
        ["OCR-PACK-1K", "High-Accuracy OCR Volume Pack", "25", "18.00", "19%", "450.00"],
        ["SLA-DED-01", "Dedicated Standby Webhook SLA", "1", "350.00", "19%", "350.00"],
    ]
    tbl = Table(table_data, colWidths=[34 * mm, 58 * mm, 20 * mm, 24 * mm, 16 * mm, 24 * mm])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#94A3B8")),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 5 * mm))

    # Subtotal = 2000.00, VAT (19%) = 380.00, Shipping = 25.00, Discount = 50.00 -> Grand Total = 2355.00
    story.append(Paragraph("Subtotal: EUR 2,000.00", styles["Normal"]))
    story.append(Paragraph("VAT (19%): EUR 380.00", styles["Normal"]))
    story.append(Paragraph("Shipping: EUR 25.00", styles["Normal"]))
    story.append(Paragraph("Discount: EUR 50.00", styles["Normal"]))
    story.append(Paragraph("<b>Grand Total: EUR 2,355.00</b>", styles["Heading3"]))
    story.append(Spacer(1, 4 * mm))

    epc_payload = (
        "BCD\n002\n1\nSCT\nCOBADEFFXXX\nBifrost Cloud Systems GmbH\n"
        f"{VALID_DE_IBAN}\nEUR2355.00\nB2B\n\nINV-2026-1042"
    )
    story.append(_make_qr_drawing(epc_payload, size_pt=105.0))
    doc.build(story)
    return buf.getvalue()


def build_camera_receipt_jpg() -> bytes:
    """Scenario 2: Smartphone-style tilted & lightly noisy Receipt JPG with real EPC QR code."""
    w, h = 1150, 1620
    # Warm off-white receipt paper background with mild illumination gradient
    y_grad = np.linspace(248, 236, h, dtype=np.float32)[:, None]
    x_grad = np.linspace(-3, 3, w, dtype=np.float32)[None, :]
    rng = np.random.default_rng(20261202)
    noise = rng.normal(0.0, 2.2, size=(h, w)).astype(np.float32)
    paper_l = np.clip(y_grad + x_grad + noise, 215, 255).astype(np.uint8)
    paper_rgb = np.stack([paper_l, paper_l, np.clip(paper_l - 3, 200, 255)], axis=-1)
    img = Image.fromarray(paper_rgb, mode="RGB")
    draw = ImageDraw.Draw(img)

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ]
    font_path = next((p for p in font_paths if __import__("os").path.exists(p)), None)
    f_title = ImageFont.truetype(font_path, 38) if font_path else ImageFont.load_default()
    f_body = ImageFont.truetype(font_path, 28) if font_path else ImageFont.load_default()

    receipt_lines = [
        ("BIFROST ROASTERY BERLIN", f_title),
        (f"VAT ID: {VALID_DE_VAT}", f_body),
        ("Receipt Number: RCP-2026-0891", f_body),
        ("Receipt Date: 2026-12-01", f_body),
        ("Currency: EUR", f_body),
        ("----------------------------------------", f_body),
        ("2 x Espresso Beans 1kg @ 24.50 = 49.00", f_body),
        ("1 x Pour-Over Kettle @ 65.00 = 65.00", f_body),
        ("3 x Paper Filters 100pk @ 6.00 = 18.00", f_body),
        ("----------------------------------------", f_body),
        ("Subtotal: 132.00", f_body),
        ("VAT (19%): 25.08", f_body),
        ("Grand Total: 157.08", f_title),
        ("Thank you for your purchase", f_body),
    ]

    y = 90
    for txt, fnt in receipt_lines:
        draw.text((85, y), txt, fill=(18, 22, 28), font=fnt)
        y += 64 if fnt == f_title else 52

    epc_qr_text = (
        "BCD\n002\n1\nSCT\nCOBADEFFXXX\nBifrost Roastery Berlin\n"
        f"{VALID_DE_IBAN}\nEUR157.08\nGDSV\n\nRCP-2026-0891"
    )
    qr_im = _make_qr_pil_image(epc_qr_text, box_px=300)
    img.paste(qr_im, (410, y + 30))

    # Apply realistic 2.0-degree smartphone camera tilt
    bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    rot_m = cv2.getRotationMatrix2D((w // 2, h // 2), 2.0, 1.0)
    tilted = cv2.warpAffine(bgr, rot_m, (w, h), flags=cv2.INTER_LINEAR, borderValue=(238, 240, 240))

    ok, enc = cv2.imencode(".jpg", tilted, [int(cv2.IMWRITE_JPEG_QUALITY), 93])
    assert ok
    return enc.tobytes()


def build_3page_bank_statement_pdf(descending: bool = False) -> Tuple[bytes, Decimal]:
    """Scenario 3: 3-Page Continuous US/EU Commercial Bank Statement PDF (18 transactions)."""
    opening = Decimal("10000.00")
    tx_specs = [
        ("2026-11-02", "ACH-1001", "Stripe Merchant Payout", Decimal("0.00"), Decimal("4250.00")),
        ("2026-11-04", "AWS-9921", "AWS Cloud Infrastructure", Decimal("612.40"), Decimal("0.00")),
        ("2026-11-05", "WIRE-204", "Enterprise Client Retainer", Decimal("0.00"), Decimal("3800.00")),
        ("2026-11-07", "PAY-310", "Gusto Biweekly Payroll", Decimal("5400.00"), Decimal("0.00")),
        ("2026-11-09", "CRD-441", "GitHub Enterprise Team", Decimal("84.00"), Decimal("0.00")),
        ("2026-11-10", "ACH-1044", "Shopify Payout Batch", Decimal("0.00"), Decimal("1920.55")),
        ("2026-11-12", "UTIL-88", "Berlin Office Fiber ISP", Decimal("119.00"), Decimal("0.00")),
        ("2026-11-14", "ACH-1089", "B2B Annual Subscription", Decimal("0.00"), Decimal("2400.00")),
        ("2026-11-16", "CRD-512", "Cloudflare Workers Pro", Decimal("25.00"), Decimal("0.00")),
        ("2026-11-18", "TAX-301", "Quarterly VAT Prepayment", Decimal("1850.00"), Decimal("0.00")),
        ("2026-11-19", "ACH-1102", "Partner Affiliate Commission", Decimal("0.00"), Decimal("645.30")),
        ("2026-11-21", "INS-702", "Commercial Liability Policy", Decimal("310.00"), Decimal("0.00")),
        ("2026-11-23", "WIRE-289", "DACH Enterprise Invoice", Decimal("0.00"), Decimal("5100.00")),
        ("2026-11-24", "PAY-355", "Gusto Biweekly Payroll", Decimal("5400.00"), Decimal("0.00")),
        ("2026-11-26", "CRD-601", "Linear & Notion Workspace", Decimal("96.00"), Decimal("0.00")),
        ("2026-11-27", "ACH-1180", "Stripe Merchant Payout", Decimal("0.00"), Decimal("1780.00")),
        ("2026-11-28", "FEE-011", "International Wire Fee", Decimal("15.00"), Decimal("0.00")),
        ("2026-11-30", "INT-999", "Treasury Sweep Interest", Decimal("0.00"), Decimal("31.00")),
    ]

    computed_rows: List[List[str]] = []
    bal = opening
    tot_deb = Decimal("0.00")
    tot_cred = Decimal("0.00")
    for dt_s, ref_s, desc_s, deb, cred in tx_specs:
        bal = bal - deb + cred
        tot_deb += deb
        tot_cred += cred
        computed_rows.append(
            [
                dt_s,
                ref_s,
                desc_s,
                f"{deb:.2f}" if deb > 0 else "",
                f"{cred:.2f}" if cred > 0 else "",
                f"{bal:.2f}",
            ]
        )

    closing = bal
    if descending:
        computed_rows = list(reversed(computed_rows))

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=LETTER)
    width, height = LETTER

    for page_idx in range(3):
        chunk = computed_rows[page_idx * 6 : (page_idx + 1) * 6]
        c.setFont("Helvetica-Bold", 14)
        c.drawString(40, height - 45, f"MERCURY COMMERCIAL BANK — ACCOUNT STATEMENT (Page {page_idx + 1} of 3)")
        c.setFont("Helvetica", 10)
        c.drawString(40, height - 64, f"Statement Number: STMT-2026-11 | Account Holder: Bifrost Holdings Inc. | Currency: USD")
        c.drawString(40, height - 80, f"Account Number: {VALID_DE_IBAN} | Statement Date: 2026-11-30")
        if page_idx == 0:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, height - 100, f"Opening Balance: $10,000.00")

        tbl_data = [["Date", "Reference", "Description", "Debit", "Credit", "Running Balance"]] + chunk
        tbl = Table(tbl_data, colWidths=[72, 68, 175, 68, 68, 85])
        tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#64748B")),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                    ("ALIGN", (3, 1), (5, -1), "RIGHT"),
                    ("PADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        tw, th = tbl.wrapOn(c, width - 80, height)
        tbl.drawOn(c, 40, height - 135 - th)

        if page_idx == 2:
            y_sum = height - 165 - th
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, y_sum, f"Total Debits: ${tot_deb:,.2f}")
            c.drawString(220, y_sum, f"Total Credits: ${tot_cred:,.2f}")
            c.drawString(400, y_sum, f"Closing Balance: ${closing:,.2f}")

        c.showPage()

    c.save()
    return buf.getvalue(), closing


def build_tampered_invoice_pdf() -> bytes:
    """Scenario 4: Intentionally tampered Invoice PDF where Grand Total is overstated by +$1.00 ($1,351.00 vs $1,350.00)."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=LETTER, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm, bottomMargin=18 * mm)
    styles = getSampleStyleSheet()
    story = [
        Paragraph("<b>INVOICE</b>", styles["Title"]),
        Paragraph(f"Vendor: Apex Industrial Supply LLC | EIN: {VALID_US_EIN}", styles["Normal"]),
        Paragraph("Bill To: Horizon Robotics Corp", styles["Normal"]),
        Paragraph("Invoice Number: INV-2026-9904 | Issue Date: 2026-12-01 | Due Date: 2026-12-15 | Currency: USD", styles["Normal"]),
        Spacer(1, 5 * mm),
    ]
    tbl = Table(
        [
            ["SKU", "Description", "Quantity", "Unit Price", "Line Total"],
            ["SRV-100", "Precision Servo Actuator", "5", "200.00", "1000.00"],
            ["CAB-200", "Shielded EtherCAT Harness", "10", "25.00", "250.00"],
        ],
        colWidths=[28 * mm, 76 * mm, 22 * mm, 26 * mm, 26 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#334155")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 5 * mm))
    # True math: 1250.00 + 100.00 = 1350.00, intentionally tampered to 1351.00!
    story.append(Paragraph("Subtotal: $1,250.00", styles["Normal"]))
    story.append(Paragraph("Sales Tax (8%): $100.00", styles["Normal"]))
    story.append(Paragraph("<b>Grand Total: $1,351.00</b>", styles["Heading3"]))
    doc.build(story)
    return buf.getvalue()


def build_encrypted_pdf(password: str = ENCRYPTED_PDF_PASSWORD) -> bytes:
    """Scenario 5: AES-256 Password-Encrypted Bank Statement / Invoice PDF."""
    plain_pdf = build_saas_digital_invoice_pdf()
    reader = pypdf.PdfReader(io.BytesIO(plain_pdf))
    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password=password, owner_password=password + "_owner", algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def generate_all_selftest_fixtures() -> Dict[str, bytes]:
    bank_3p_bytes, _ = build_3page_bank_statement_pdf(descending=False)
    return {
        "saas_invoice_digital.pdf": build_saas_digital_invoice_pdf(),
        "camera_receipt_tilted.jpg": build_camera_receipt_jpg(),
        "bank_statement_3page.pdf": bank_3p_bytes,
        "invoice_tampered_1usd.pdf": build_tampered_invoice_pdf(),
        "encrypted_statement_aes256.pdf": build_encrypted_pdf(),
    }
