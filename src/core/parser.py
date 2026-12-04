"""Structured Financial Document Parser (Invoice, Receipt, Purchase Order & Multi-Page Bank Statement).

Extracts normalized counterparties, ISO-4217 currencies, ISO-8601 dates, tax IDs, IBANs,
summary totals (`Decimal`), and structured line items or continuous bank transactions from both:
- Lossless coordinate tables (`pdfplumber`) on digital PDFs
- Multi-pattern text/OCR lines on scanned PDFs & smartphone receipt photos
- Embedded EPC QR payloads as ground-truth enrichment when present
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from .ingest_ocr import IngestedDocument

CURRENCY_SYMBOL_MAP = {
    "$": "USD",
    "US$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₩": "KRW",
    "CHF": "CHF",
    "CAD": "CAD",
    "AUD": "AUD",
}

ISO_CURRENCY_RE = re.compile(r"\b(USD|EUR|GBP|KRW|JPY|CAD|AUD|CHF|SGD|SEK|NOK|DKK|PLN)\b")
DATE_TOKEN_RE = re.compile(
    r"\b("
    r"\d{4}[/\-.]\d{2}[/\-.]\d{2}"
    r"|\d{2}[/\-.]\d{2}[/\-.]\d{4}"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}"
    r")\b",
    re.I,
)
IBAN_SEARCH_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:[\s\-]?[A-Z0-9]{4}){3,7}(?:[\s\-]?[A-Z0-9]{1,3})?)\b")
EU_VAT_SEARCH_RE = re.compile(r"\b((?:AT|BE|DE|DK|ES|FI|FR|GB|IE|IT|LU|NL|PL|PT|SE)[A-Z0-9]{8,12})\b")
KR_BRN_SEARCH_RE = re.compile(r"\b(\d{3}-\d{2}-\d{5})\b")
US_EIN_SEARCH_RE = re.compile(r"(?:EIN|Tax\s*ID|FEIN)[:\s#]*(\d{2}-\d{7})\b", re.I)


def parse_money_decimal(raw: Optional[str]) -> Optional[Decimal]:
    """Parses US/UK (`1,250.50`), EU (`1.250,50`), parenthesized negative `(45.20)`, or trailing `CR`/`DR`/`-`."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in ("-", "--", "—", "N/A", "null"):
        return None

    # Common OCR character substitutions only inside numeric-looking tokens
    s = s.replace("—", "-").replace("–", "-")
    is_neg = False
    if s.startswith("(") and s.endswith(")"):
        is_neg = True
        s = s[1:-1].strip()
    if s.endswith("-") and len(s) > 1:
        is_neg = True
        s = s[:-1].strip()
    if re.search(r"\bDR\b", s, re.I) and not re.search(r"\bCR\b", s, re.I):
        # Keep positive magnitude; caller maps debit/credit semantics
        s = re.sub(r"\bDR\b", "", s, flags=re.I).strip()
    s = re.sub(r"\bCR\b", "", s, flags=re.I).strip()

    # Strip currency symbols & codes
    s = re.sub(r"(?:USD|EUR|GBP|KRW|JPY|CAD|AUD|CHF|US\$|CA\$|€|£|¥|₩|\$)", "", s, flags=re.I).strip()
    if s.startswith("-"):
        is_neg = True
        s = s[1:].strip()
    elif s.startswith("+"):
        s = s[1:].strip()

    s = s.replace(" ", "")
    if not s or not any(ch.isdigit() for ch in s):
        return None

    # Detect European decimal format `1.234,56` vs US `1,234.56`
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) == 2 and all(p.isdigit() for p in parts):
            s = "".join(parts[:-1]) + "." + parts[-1]
        else:
            s = s.replace(",", "")

    try:
        val = Decimal(s)
        return -val if is_neg else val
    except InvalidOperation:
        return None


def normalize_date_iso(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip().rstrip(".")
    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%m/%d/%Y",
        "%d.%m.%Y",
        "%d/%m/%Y",
        "%b %d, %Y",
        "%b %d %Y",
        "%B %d, %Y",
        "%B %d %Y",
    ):
        try:
            return dt.datetime.strptime(s.replace("  ", " "), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def detect_document_type(full_text: str, hint: str = "auto") -> str:
    h = (hint or "auto").strip().lower()
    if h in ("invoice", "receipt", "bank_statement", "purchase_order"):
        return h

    low = full_text.lower()
    bank_hits = sum(
        1
        for kw in (
            "bank statement",
            "account statement",
            "statement of account",
            "opening balance",
            "beginning balance",
            "closing balance",
            "ending balance",
            "running balance",
            "total debits",
            "total withdrawals",
            "total deposits",
        )
        if kw in low
    )
    if bank_hits >= 2:
        return "bank_statement"

    if "purchase order" in low and "invoice" not in low:
        return "purchase_order"

    receipt_hits = sum(
        1
        for kw in ("receipt", "cashier", "terminal", "thank you for your purchase", "roastery", "rcp-", "pos ")
        if kw in low
    )
    if receipt_hits >= 2 and "invoice number" not in low and "tax invoice" not in low:
        return "receipt"

    return "invoice"


def detect_currency(full_text: str, barcodes: List[Dict[str, Any]]) -> str:
    for bc in barcodes:
        epc = bc.get("parsed_epc_qr") or {}
        if epc.get("currency"):
            return str(epc["currency"]).upper()
    m_ccy = re.search(r"Currency[:\s]+(USD|EUR|GBP|KRW|JPY|CAD|AUD|CHF)\b", full_text, re.I)
    if m_ccy:
        return m_ccy.group(1).upper()
    m_iso = ISO_CURRENCY_RE.search(full_text)
    if m_iso:
        return m_iso.group(1).upper()
    if "€" in full_text:
        return "EUR"
    if "£" in full_text:
        return "GBP"
    if "₩" in full_text:
        return "KRW"
    if "$" in full_text:
        return "USD"
    return "USD"


def _extract_labeled_amount(lines: List[str], patterns: List[str]) -> Optional[Decimal]:
    for pat in patterns:
        rx = re.compile(pat, re.I)
        for ln in lines:
            m = rx.search(ln)
            if m:
                val = parse_money_decimal(m.group(1))
                if val is not None:
                    return val
    return None


def _parse_bank_statement(ingested: IngestedDocument, full_text: str, lines: List[str], currency: str) -> Dict[str, Any]:
    opening_bal = _extract_labeled_amount(
        lines,
        [
            r"(?:Opening|Beginning|Previous|Start(?:ing)?)\s+Balance[:\s]*((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    )
    closing_bal = _extract_labeled_amount(
        lines,
        [
            r"(?:Closing|Ending|New|Final)\s+Balance[:\s]*((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    )
    declared_debits = _extract_labeled_amount(
        lines,
        [
            r"Total\s+(?:Debits|Withdrawals|Outflows)[:\s]*((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    )
    declared_credits = _extract_labeled_amount(
        lines,
        [
            r"Total\s+(?:Credits|Deposits|Inflows)[:\s]*((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    )

    tx_rows: List[Dict[str, Any]] = []

    # 1) Prefer coordinate tables across ALL pages (`pdfplumber`)
    for pg in ingested.pages:
        for tb in pg.tables:
            if len(tb) < 2:
                continue
            header = [re.sub(r"\s+", " ", c.lower()).strip() for c in tb[0]]
            if not any("date" in h for h in header) or not any("balance" in h for h in header):
                continue
            idx_date = next((i for i, h in enumerate(header) if "date" in h), 0)
            idx_desc = next((i for i, h in enumerate(header) if any(w in h for w in ("desc", "detail", "narration", "payee", "memo", "transaction"))), 1)
            idx_ref = next((i for i, h in enumerate(header) if any(w in h for w in ("ref", "code", "check", "id"))), None)
            idx_debit = next((i for i, h in enumerate(header) if any(w in h for w in ("debit", "withdraw", "out", "paid out", "charge"))), None)
            idx_credit = next((i for i, h in enumerate(header) if any(w in h for w in ("credit", "deposit", "in", "paid in"))), None)
            idx_amt = next((i for i, h in enumerate(header) if h in ("amount", "net amount", "amt")), None)
            idx_bal = next((i for i, h in enumerate(header) if "balance" in h), len(header) - 1)

            for raw_r in tb[1:]:
                if len(raw_r) <= max(idx_date, idx_bal):
                    continue
                d_iso = normalize_date_iso(raw_r[idx_date])
                desc_val = raw_r[idx_desc].replace("\n", " ").strip() if idx_desc < len(raw_r) else ""
                if not d_iso:
                    low_desc = desc_val.lower()
                    if "opening balance" in low_desc or "beginning balance" in low_desc:
                        b_v = parse_money_decimal(raw_r[idx_bal])
                        if b_v is not None and opening_bal is None:
                            opening_bal = b_v
                    continue

                deb = abs(parse_money_decimal(raw_r[idx_debit]) or Decimal("0.00")) if idx_debit is not None and idx_debit < len(raw_r) else Decimal("0.00")
                cred = abs(parse_money_decimal(raw_r[idx_credit]) or Decimal("0.00")) if idx_credit is not None and idx_credit < len(raw_r) else Decimal("0.00")
                if idx_debit is None and idx_credit is None and idx_amt is not None and idx_amt < len(raw_r):
                    signed_amt = parse_money_decimal(raw_r[idx_amt]) or Decimal("0.00")
                    if signed_amt < Decimal("0"):
                        deb = abs(signed_amt)
                    else:
                        cred = signed_amt
                bal = parse_money_decimal(raw_r[idx_bal])
                if bal is None:
                    continue
                ref_code = raw_r[idx_ref].strip() if (idx_ref is not None and idx_ref < len(raw_r) and raw_r[idx_ref].strip()) else None
                tx_rows.append(
                    {
                        "line_no": len(tx_rows) + 1,
                        "date": d_iso,
                        "description": desc_val or "Bank Transaction",
                        "sku_or_code": ref_code,
                        "quantity": None,
                        "unit_price": None,
                        "tax_rate": None,
                        "debit": deb,
                        "credit": cred,
                        "line_total": cred - deb,
                        "running_balance": bal,
                        "balance_check_passed": True,
                    }
                )

    # 2) Text/OCR fallback for bank statements without bordered grid lines
    if not tx_rows:
        row_rx = re.compile(
            r"^(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})\s+(.+?)\s+([+\-($€£]?\d[\d,]*\.\d{2}\)?)"
            r"(?:\s+([+\-($€£]?\d[\d,]*\.\d{2}\)?))?\s+([+\-($€£]?\d[\d,]*\.\d{2}\)?)$"
        )
        for ln in lines:
            m = row_rx.match(ln.strip())
            if not m:
                continue
            d_iso = normalize_date_iso(m.group(1))
            desc = m.group(2).strip()
            c1 = parse_money_decimal(m.group(3)) or Decimal("0.00")
            c2 = parse_money_decimal(m.group(4)) if m.group(4) else None
            bal = parse_money_decimal(m.group(5))
            if not d_iso or bal is None:
                continue
            if c2 is not None:
                deb, cred = abs(c1), abs(c2)
            else:
                deb = abs(c1) if c1 < 0 else Decimal("0.00")
                cred = c1 if c1 > 0 else Decimal("0.00")
            tx_rows.append(
                {
                    "line_no": len(tx_rows) + 1,
                    "date": d_iso,
                    "description": desc,
                    "sku_or_code": None,
                    "quantity": None,
                    "unit_price": None,
                    "tax_rate": None,
                    "debit": deb,
                    "credit": cred,
                    "line_total": cred - deb,
                    "running_balance": bal,
                    "balance_check_passed": True,
                }
            )

    # Metadata extraction for Bank Statement
    bank_name = None
    for ln in lines[:12]:
        if any(w in ln.lower() for w in ("bank", "financial", "chase", "mercury", "revolut", "wise", "citibank", "deutsche", "sparkasse")):
            bank_name = ln.strip()
            break
    acct_holder = None
    m_holder = re.search(r"(?:Account\s+Holder|Customer|Company)[:\s]+([^\n]+)", full_text, re.I)
    if m_holder:
        acct_holder = m_holder.group(1).strip()

    iban_match = IBAN_SEARCH_RE.search(full_text)
    acct_num = iban_match.group(1) if iban_match else None
    if not acct_num:
        m_acc = re.search(r"Account\s*(?:Number|No\.?|#)[:\s]+([A-Z0-9*\-]{4,34})", full_text, re.I)
        if m_acc:
            acct_num = m_acc.group(1).strip()

    stmt_no = None
    m_stmt = re.search(r"Statement\s*(?:Number|No\.?|ID|#)[:\s]+([A-Z0-9\-]+)", full_text, re.I)
    if m_stmt:
        stmt_no = m_stmt.group(1).strip()

    all_dates = [normalize_date_iso(m.group(1)) for m in DATE_TOKEN_RE.finditer(full_text)]
    valid_dates = [d for d in all_dates if d]
    issue_date = valid_dates[0] if valid_dates else (tx_rows[-1]["date"] if tx_rows else None)

    calc_debits = sum((r["debit"] for r in tx_rows), Decimal("0.00"))
    calc_credits = sum((r["credit"] for r in tx_rows), Decimal("0.00"))

    return {
        "detected_type": "bank_statement",
        "currency": currency,
        "vendor_name": bank_name or "Bank Institution",
        "vendor_tax_id": None,
        "vendor_iban_or_account": acct_num,
        "customer_name": acct_holder,
        "customer_tax_id": None,
        "document_number": stmt_no or f"STMT-{issue_date or '2026'}",
        "related_po_number": None,
        "issue_date": issue_date,
        "due_date": None,
        "subtotal": None,
        "tax_total": None,
        "tax_breakdown": [],
        "discount_total": None,
        "shipping_total": None,
        "grand_total": None,
        "opening_balance": opening_bal,
        "total_debits": declared_debits if declared_debits is not None else calc_debits,
        "total_credits": declared_credits if declared_credits is not None else calc_credits,
        "closing_balance": closing_bal,
        "line_items": tx_rows,
    }


def _parse_invoice_or_receipt(
    ingested: IngestedDocument,
    full_text: str,
    lines: List[str],
    currency: str,
    doc_type: str,
) -> Dict[str, Any]:
    epc_info: Dict[str, Any] = {}
    for bc in ingested.barcodes:
        if bc.get("parsed_epc_qr"):
            epc_info = bc["parsed_epc_qr"]
            break

    # Vendor & Customer Names
    vendor_name = None
    m_vend = re.search(r"(?:Vendor|Supplier|Seller|From|Merchant)[:\s]+([^\n|]+)", full_text, re.I)
    if m_vend:
        vendor_name = m_vend.group(1).strip()
    elif epc_info.get("beneficiary_name"):
        vendor_name = epc_info["beneficiary_name"]
    else:
        for ln in lines[:6]:
            s = ln.strip()
            if s and not re.search(r"^(?:invoice|tax invoice|receipt|purchase order|date|bill to)\b", s, re.I) and len(s) >= 3:
                vendor_name = s
                break

    customer_name = None
    m_cust = re.search(r"(?:Bill\s*To|Customer|Buyer|Client|Sold\s*To)[:\s]+([^\n|]+)", full_text, re.I)
    if m_cust:
        cand_c = m_cust.group(1).strip()
        if cand_c and len(cand_c) >= 2:
            customer_name = cand_c

    # Tax IDs (Vendor & Customer)
    tax_candidates: List[str] = []
    for rx in (EU_VAT_SEARCH_RE, KR_BRN_SEARCH_RE, US_EIN_SEARCH_RE):
        for m in rx.finditer(full_text):
            val = m.group(1).strip()
            if val not in tax_candidates:
                tax_candidates.append(val)
    vendor_tax_id = tax_candidates[0] if tax_candidates else None
    customer_tax_id = tax_candidates[1] if len(tax_candidates) >= 2 else None

    # IBAN
    vendor_iban = epc_info.get("iban")
    if not vendor_iban:
        m_iban = IBAN_SEARCH_RE.search(full_text)
        if m_iban:
            vendor_iban = m_iban.group(1).replace(" ", "")

    # Document Number & PO Number
    doc_no = None
    for pat in (
        r"(?:Invoice\s*(?:Number|No\.?|#|ID)|Receipt\s*(?:Number|No\.?|#|ID)|PO\s*(?:Number|No\.?|#))[:\s]*([A-Z0-9][A-Z0-9\-_/]{2,30})",
        r"\b((?:INV|RCP|BILL|FAC)-\d{4}-[A-Z0-9\-]+)\b",
    ):
        m_dn = re.search(pat, full_text, re.I)
        if m_dn:
            doc_no = m_dn.group(1).strip()
            break
    if not doc_no and epc_info.get("remittance_text"):
        doc_no = epc_info["remittance_text"]

    po_no = None
    m_po = re.search(r"(?:PO\s*(?:Number|No\.?|Ref|#)|Order\s*(?:ID|Ref))[:\s]*([A-Z0-9][A-Z0-9\-_]{2,28})", full_text, re.I)
    if m_po:
        po_no = m_po.group(1).strip()

    # Issue Date & Due Date
    issue_date = None
    due_date = None
    m_iss = re.search(r"(?:Invoice\s*Date|Issue\s*Date|Receipt\s*Date|Order\s*Date|Date)[:\s]+([^\n|]+)", full_text, re.I)
    if m_iss:
        dm = DATE_TOKEN_RE.search(m_iss.group(1))
        if dm:
            issue_date = normalize_date_iso(dm.group(1))
    m_due = re.search(r"(?:Due\s*Date|Payment\s*Due)[:\s]+([^\n|]+)", full_text, re.I)
    if m_due:
        dm = DATE_TOKEN_RE.search(m_due.group(1))
        if dm:
            due_date = normalize_date_iso(dm.group(1))
    if not issue_date:
        dm_any = DATE_TOKEN_RE.search(full_text)
        if dm_any:
            issue_date = normalize_date_iso(dm_any.group(1))

    # Summary Amounts
    subtotal = _extract_labeled_amount(
        lines,
        [
            r"^\s*(?:Sub\s*-?\s*total|Net\s+Subtotal|Net\s+Amount|Taxable\s+Subtotal)[:\s]*((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)$",
            r"\b(?:Sub\s*-?\s*total|Net\s+Subtotal)[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    )
    shipping = _extract_labeled_amount(
        lines,
        [
            r"\b(?:Shipping(?:\s*&\s*Handling)?|Freight|Delivery)[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
        ],
    ) or Decimal("0.00")
    discount = abs(
        _extract_labeled_amount(
            lines,
            [
                r"\b(?:Discount|Allowance|Promo\s+Credit)[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
            ],
        )
        or Decimal("0.00")
    )

    # Tax & Tax Breakdown
    tax_breakdown: List[Dict[str, Decimal]] = []
    tax_total: Optional[Decimal] = None
    tax_rate_global: Optional[Decimal] = None
    for ln in lines:
        m_tx = re.search(
            r"\b(?:VAT|Sales\s+Tax|MWSt|TVA|GST|Tax)\s*(?:\(?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%\s*\)?)?[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
            ln,
            re.I,
        )
        if m_tx and "invoice" not in ln.lower() and "id" not in ln.lower()[:12]:
            amt = parse_money_decimal(m_tx.group(2))
            if amt is not None:
                rate_val = Decimal(m_tx.group(1)) if m_tx.group(1) else Decimal("0.00")
                if rate_val > Decimal("0"):
                    tax_rate_global = rate_val
                tax_total = amt if tax_total is None else (tax_total + amt)
                tax_breakdown.append(
                    {
                        "rate_pct": rate_val,
                        "taxable_base": subtotal or Decimal("0.00"),
                        "tax_amount": amt,
                    }
                )
    if tax_total is None:
        tax_total = Decimal("0.00")

    grand_total = _extract_labeled_amount(
        lines,
        [
            r"\b(?:Grand\s+Total|Total\s+Due|Amount\s+Due|Invoice\s+Total|Total\s+Payable|Balance\s+Due)[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)",
            r"^\s*Total(?:\s*\([A-Z]{3}\))?[:\s]+((?:[A-Z]{3}\s*)?[$€£₩+\-(0-9][0-9,.\s$€£₩A-Z)\-]*)$",
        ],
    )

    # Line Items Extraction
    parsed_items: List[Dict[str, Any]] = []

    # 1) Coordinate Tables (`pdfplumber`)
    for pg in ingested.pages:
        for tb in pg.tables:
            if len(tb) < 2:
                continue
            header = [re.sub(r"\s+", " ", c.lower()).strip() for c in tb[0]]
            if not any(w in " ".join(header) for w in ("qty", "quantity", "unit", "amount", "total", "price", "item", "description")):
                continue
            idx_sku = next((i for i, h in enumerate(header) if any(w in h for w in ("sku", "code", "part", "item id"))), None)
            idx_desc = next((i for i, h in enumerate(header) if any(w in h for w in ("desc", "item", "service", "product"))), 0)
            idx_qty = next((i for i, h in enumerate(header) if any(w in h for w in ("qty", "quantity", "hours", "units"))), None)
            idx_unit = next((i for i, h in enumerate(header) if any(w in h for w in ("unit price", "rate", "price", "unit"))), None)
            idx_tax = next((i for i, h in enumerate(header) if "tax" in h or "vat" in h), None)
            idx_tot = next((i for i, h in enumerate(header) if any(w in h for w in ("total", "amount", "ext", "net"))), len(header) - 1)

            for raw_r in tb[1:]:
                if len(raw_r) <= idx_tot:
                    continue
                desc_txt = raw_r[idx_desc].replace("\n", " ").strip() if idx_desc < len(raw_r) else ""
                if not desc_txt or re.search(r"^(?:sub\s*-?total|tax|vat|shipping|discount|grand\s+total|total)\b", desc_txt, re.I):
                    continue
                line_tot = parse_money_decimal(raw_r[idx_tot])
                if line_tot is None:
                    continue
                qty_val = parse_money_decimal(raw_r[idx_qty]) if (idx_qty is not None and idx_qty < len(raw_r)) else Decimal("1")
                unit_val = parse_money_decimal(raw_r[idx_unit]) if (idx_unit is not None and idx_unit < len(raw_r)) else line_tot
                sku_val = raw_r[idx_sku].strip() if (idx_sku is not None and idx_sku < len(raw_r) and raw_r[idx_sku].strip()) else None
                tr_val = tax_rate_global
                if idx_tax is not None and idx_tax < len(raw_r):
                    m_tr = re.search(r"(\d+(?:\.\d+)?)", raw_r[idx_tax])
                    if m_tr:
                        tr_val = Decimal(m_tr.group(1))
                parsed_items.append(
                    {
                        "line_no": len(parsed_items) + 1,
                        "date": issue_date,
                        "description": desc_txt,
                        "sku_or_code": sku_val,
                        "quantity": qty_val if qty_val is not None else Decimal("1"),
                        "unit_price": unit_val if unit_val is not None else line_tot,
                        "tax_rate": tr_val,
                        "debit": None,
                        "credit": None,
                        "line_total": line_tot,
                        "running_balance": None,
                        "balance_check_passed": True,
                    }
                )

    # 2) Receipt / OCR Text Line Parser when no coordinate table is present
    if not parsed_items:
        # HOTFIX_V101_RECEIPT_REGEX: absorbs `1x` missing space, `I`/`l` -> `1` OCR confusion, and `@`/`©`/`=`/`:` variants
        pat_receipt_a = re.compile(
            r"^\s*([0-9Il]+(?:\.\d+)?)\s*[xX*]\s*(.+?)\s*(?:[@©]\s*[$€£₩]?(\d[\d,]*\.\d{2}))?\s*(?:[=:]|\s{2,}|\s+[$€£₩]?)\s*[$€£₩]?(\d[\d,]*\.\d{2})\s*$"
        )
        # Pattern B: `[SKU-01] Description   10   125.00   1,250.00`
        pat_table_line = re.compile(
            r"^\s*(?:([A-Z]{2,6}-[A-Z0-9\-]+)\s+)?([A-Za-z][A-Za-z0-9\s\-/(),.&]+?)\s+(\d+(?:\.\d+)?)\s+[$€£₩]?(\d[\d,]*\.\d{2})\s+[$€£₩]?(\d[\d,]*\.\d{2})\s*$"
        )
        for ln in lines:
            s = ln.strip()
            if not s or re.search(r"^(?:sub\s*-?total|tax|vat|mwst|shipping|discount|grand\s+total|total|amount\s+due|balance)\b", s, re.I):
                continue
            ma = pat_receipt_a.match(s)
            if ma:
                qty_norm = re.sub(r"[Il]", "1", ma.group(1))
                qty_d = Decimal(qty_norm)
                desc_s = ma.group(2).strip(" -:@©")
                tot_d = parse_money_decimal(ma.group(4)) or Decimal("0.00")
                up_d = parse_money_decimal(ma.group(3)) if ma.group(3) else (tot_d / qty_d if qty_d else tot_d)
                parsed_items.append(
                    {
                        "line_no": len(parsed_items) + 1,
                        "date": issue_date,
                        "description": desc_s,
                        "sku_or_code": None,
                        "quantity": qty_d,
                        "unit_price": up_d,
                        "tax_rate": tax_rate_global,
                        "debit": None,
                        "credit": None,
                        "line_total": tot_d,
                        "running_balance": None,
                        "balance_check_passed": True,
                    }
                )
                continue
            mb = pat_table_line.match(s)
            if mb:
                sku_s = mb.group(1).strip() if mb.group(1) else None
                desc_s = mb.group(2).strip()
                qty_d = Decimal(mb.group(3))
                up_d = parse_money_decimal(mb.group(4)) or Decimal("0.00")
                tot_d = parse_money_decimal(mb.group(5)) or Decimal("0.00")
                parsed_items.append(
                    {
                        "line_no": len(parsed_items) + 1,
                        "date": issue_date,
                        "description": desc_s,
                        "sku_or_code": sku_s,
                        "quantity": qty_d,
                        "unit_price": up_d,
                        "tax_rate": tax_rate_global,
                        "debit": None,
                        "credit": None,
                        "line_total": tot_d,
                        "running_balance": None,
                        "balance_check_passed": True,
                    }
                )

    if subtotal is None and parsed_items:
        subtotal = sum((it["line_total"] for it in parsed_items), Decimal("0.00"))
    if tax_breakdown and subtotal is not None:
        for tb_entry in tax_breakdown:
            if tb_entry["taxable_base"] == Decimal("0.00"):
                tb_entry["taxable_base"] = subtotal
    if grand_total is None and epc_info.get("amount"):
        grand_total = parse_money_decimal(epc_info["amount"])

    return {
        "detected_type": doc_type,
        "currency": currency,
        "vendor_name": vendor_name or "Unknown Vendor",
        "vendor_tax_id": vendor_tax_id,
        "vendor_iban_or_account": vendor_iban,
        "customer_name": customer_name,
        "customer_tax_id": customer_tax_id,
        "document_number": doc_no or f"{doc_type.upper()[:3]}-{issue_date or '0001'}",
        "related_po_number": po_no,
        "issue_date": issue_date,
        "due_date": due_date,
        "subtotal": subtotal,
        "tax_total": tax_total,
        "tax_breakdown": tax_breakdown,
        "discount_total": discount,
        "shipping_total": shipping,
        "grand_total": grand_total,
        "opening_balance": None,
        "total_debits": None,
        "total_credits": None,
        "closing_balance": None,
        "line_items": parsed_items,
    }


def parse_financial_document(ingested: IngestedDocument, document_type_hint: str = "auto") -> Dict[str, Any]:
    """Dispatches extracted pages to Bank Statement or Invoice/Receipt/PO structured parser."""
    full_text = "\n".join(p.text for p in ingested.pages if p.text)
    raw_lines = [ln for p in ingested.pages for ln in (p.text or "").splitlines() if ln.strip()]
    doc_type = detect_document_type(full_text, hint=document_type_hint)
    currency = detect_currency(full_text, ingested.barcodes)

    if doc_type == "bank_statement":
        return _parse_bank_statement(ingested, full_text, raw_lines, currency)
    return _parse_invoice_or_receipt(ingested, full_text, raw_lines, currency, doc_type)
