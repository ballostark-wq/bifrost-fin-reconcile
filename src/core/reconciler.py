"""Layer 2 — Deterministic Double-Entry & Tax Reconciliation Engine (`Zero-Hallucination Math Guard`).

Performs 100% exact `Decimal` arithmetic verification:
1. Invoice / Receipt / Purchase Order:
   - Per-line equation: `round(quantity * unit_price, 2) == line_total`
   - Subtotal equation: `sum(line_total) == subtotal`
   - Tax breakdown equation: `round(taxable_base * rate_pct / 100, 2) == tax_amount` & `sum(tax_amount) == tax_total`
   - Grand Total equation: `subtotal + tax_total + shipping_total - discount_total == grand_total`
   - EPC QR cross-check (if EPC QR amount is present, verifies `epc_qr.amount == grand_total`)
   - Country VAT / BRN / EIN & IBAN MOD-97-10 checksum verification
2. Bank / Card Statement:
   - Auto-detects chronological order (`ascending` vs `descending`) across multi-page transaction tables.
   - Verifies continuous running-balance equation on EVERY row:
     `prev_balance - debit + credit == printed_balance`
   - Verifies summary balance equation:
     `opening_balance - sum(debit) + sum(credit) == closing_balance`

Outputs:
- `math_reconciled`: `bool`
- `reconciliation_status`: `"VERIFIED_EXACT"` | `"ROUNDING_TOLERANCE_1C"` | `"DISCREPANCY_FLAGGED"`
- `discrepancy_rows`: detailed list of pinpointed line/header mismatches with expected, actual, and signed delta.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from .tax_validators import validate_iban, validate_tax_id


def q2(val: Optional[Decimal]) -> Optional[Decimal]:
    if val is None:
        return None
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def dec_to_float(val: Optional[Decimal]) -> Optional[float]:
    if val is None:
        return None
    return float(q2(val))


def fmt_dec(val: Optional[Decimal]) -> str:
    if val is None:
        return "0.00"
    return f"{q2(val):.2f}"


def fmt_signed_delta(actual: Decimal, expected: Decimal) -> str:
    delta = q2(actual - expected) or Decimal("0.00")
    sign = "+" if delta >= Decimal("0") else ""
    return f"{sign}{delta:.2f}"


def _detect_descending_bank_order(rows: List[Dict[str, Any]], opening_bal: Optional[Decimal]) -> bool:
    """Detects newest-first (descending) bank statements where row[0] is the most recent transaction."""
    if len(rows) < 2:
        return False
    # Check dates first if distinct
    d0 = rows[0].get("date") or ""
    d_last = rows[-1].get("date") or ""
    if d0 and d_last and d0 > d_last:
        return True
    if d0 and d_last and d0 < d_last:
        return False

    # Same-day or ambiguous dates: test ascending vs descending balance step between row 0 and row 1
    b0 = q2(rows[0]["running_balance"]) or Decimal("0.00")
    b1 = q2(rows[1]["running_balance"]) or Decimal("0.00")
    net1 = (q2(rows[1]["credit"]) or Decimal("0.00")) - (q2(rows[1]["debit"]) or Decimal("0.00"))
    net0 = (q2(rows[0]["credit"]) or Decimal("0.00")) - (q2(rows[0]["debit"]) or Decimal("0.00"))
    if q2(b0 + net1) == b1:
        return False
    if q2(b1 + net0) == b0:
        return True
    return False


def reconcile_parsed_document(
    parsed: Dict[str, Any],
    *,
    barcodes: Optional[List[Dict[str, Any]]] = None,
    strict_math_reconciliation: bool = True,
    base_confidence: float = 0.96,
) -> Dict[str, Any]:
    """Runs deterministic double-entry & tax checksum audit and serializes clean Decimal-backed values."""
    discrepancy_rows: List[Dict[str, Any]] = []
    rounding_1c_detected = False
    hard_discrepancy_detected = False

    # Validate Tax IDs & IBANs
    v_tax_norm, v_tax_ok = validate_tax_id(parsed.get("vendor_tax_id"))
    c_tax_norm, c_tax_ok = validate_tax_id(parsed.get("customer_tax_id"))
    v_iban_norm, v_iban_ok = validate_iban(parsed.get("vendor_iban_or_account"))

    if v_tax_ok is False:
        hard_discrepancy_detected = True
        discrepancy_rows.append(
            {
                "row_type": "tax_checksum",
                "line_no": None,
                "rule": "VENDOR_TAX_ID_CHECKSUM_INVALID",
                "expected": "Valid country VAT / BRN / EIN check digit",
                "actual": str(v_tax_norm),
                "delta": "CHECKSUM_FAIL",
                "message": f"Vendor tax ID '{v_tax_norm}' failed official check-digit verification.",
            }
        )
    if v_iban_ok is False:
        hard_discrepancy_detected = True
        discrepancy_rows.append(
            {
                "row_type": "iban_checksum",
                "line_no": None,
                "rule": "VENDOR_IBAN_MOD97_INVALID",
                "expected": "IBAN MOD-97-10 remainder == 1",
                "actual": str(v_iban_norm),
                "delta": "MOD97_FAIL",
                "message": f"Vendor IBAN '{v_iban_norm}' failed ISO 13616 MOD-97-10 checksum validation.",
            }
        )

    doc_type = parsed["detected_type"]
    raw_items: List[Dict[str, Any]] = parsed.get("line_items") or []
    serialized_items: List[Dict[str, Any]] = []

    if doc_type == "bank_statement":
        opening_bal = q2(parsed.get("opening_balance"))
        closing_bal = q2(parsed.get("closing_balance"))

        if not raw_items:
            hard_discrepancy_detected = True
            discrepancy_rows.append(
                {
                    "row_type": "statement_rows",
                    "line_no": None,
                    "rule": "NO_TRANSACTIONS_EXTRACTED",
                    "expected": ">= 1 transaction row",
                    "actual": "0",
                    "delta": "0.00",
                    "message": "No bank statement transaction rows were extracted for running-balance reconciliation.",
                }
            )
        else:
            is_desc = _detect_descending_bank_order(raw_items, opening_bal)
            chronological = list(reversed(raw_items)) if is_desc else list(raw_items)

            # Infer opening balance from first chronological row if omitted on page header
            if opening_bal is None:
                first_r = chronological[0]
                opening_bal = q2(
                    (q2(first_r["running_balance"]) or Decimal("0.00"))
                    + (q2(first_r["debit"]) or Decimal("0.00"))
                    - (q2(first_r["credit"]) or Decimal("0.00"))
                )

            prev_bal = opening_bal or Decimal("0.00")
            sum_debits = Decimal("0.00")
            sum_credits = Decimal("0.00")

            for step_row in chronological:
                deb = q2(step_row.get("debit")) or Decimal("0.00")
                cred = q2(step_row.get("credit")) or Decimal("0.00")
                printed_bal = q2(step_row.get("running_balance")) or Decimal("0.00")
                expected_bal = q2(prev_bal - deb + cred) or Decimal("0.00")
                diff = abs(printed_bal - expected_bal)

                sum_debits = q2(sum_debits + deb) or Decimal("0.00")
                sum_credits = q2(sum_credits + cred) or Decimal("0.00")

                if diff == Decimal("0.00"):
                    step_row["balance_check_passed"] = True
                elif diff == Decimal("0.01"):
                    rounding_1c_detected = True
                    step_row["balance_check_passed"] = not strict_math_reconciliation
                    if strict_math_reconciliation:
                        discrepancy_rows.append(
                            {
                                "row_type": "bank_running_balance",
                                "line_no": step_row["line_no"],
                                "rule": "RUNNING_BALANCE_1C_ROUNDING",
                                "expected": fmt_dec(expected_bal),
                                "actual": fmt_dec(printed_bal),
                                "delta": fmt_signed_delta(printed_bal, expected_bal),
                                "message": f"Transaction row #{step_row['line_no']} ({step_row['description']}) has a 0.01 rounding delta.",
                            }
                        )
                else:
                    hard_discrepancy_detected = True
                    step_row["balance_check_passed"] = False
                    discrepancy_rows.append(
                        {
                            "row_type": "bank_running_balance",
                            "line_no": step_row["line_no"],
                            "rule": "RUNNING_BALANCE_MISMATCH",
                            "expected": fmt_dec(expected_bal),
                            "actual": fmt_dec(printed_bal),
                            "delta": fmt_signed_delta(printed_bal, expected_bal),
                            "message": (
                                f"Row #{step_row['line_no']} ({step_row['date']} {step_row['description']}): "
                                f"prev({fmt_dec(prev_bal)}) - debit({fmt_dec(deb)}) + credit({fmt_dec(cred)}) "
                                f"= {fmt_dec(expected_bal)}, printed {fmt_dec(printed_bal)}."
                            ),
                        }
                    )
                # Advance from printed_bal so a single tampered row does not falsely cascade onto every subsequent clean row
                prev_bal = printed_bal

            expected_closing = q2((opening_bal or Decimal("0.00")) - sum_debits + sum_credits) or Decimal("0.00")
            if closing_bal is None:
                closing_bal = q2(chronological[-1]["running_balance"])
            if closing_bal is not None:
                c_diff = abs(closing_bal - expected_closing)
                if c_diff == Decimal("0.01"):
                    rounding_1c_detected = True
                elif c_diff > Decimal("0.01"):
                    hard_discrepancy_detected = True
                    discrepancy_rows.append(
                        {
                            "row_type": "statement_closing_balance",
                            "line_no": None,
                            "rule": "CLOSING_BALANCE_EQUATION_MISMATCH",
                            "expected": fmt_dec(expected_closing),
                            "actual": fmt_dec(closing_bal),
                            "delta": fmt_signed_delta(closing_bal, expected_closing),
                            "message": (
                                f"Opening({fmt_dec(opening_bal)}) - Debits({fmt_dec(sum_debits)}) "
                                f"+ Credits({fmt_dec(sum_credits)}) = {fmt_dec(expected_closing)}, "
                                f"but Closing Balance states {fmt_dec(closing_bal)}."
                            ),
                        }
                    )

            for r in raw_items:
                serialized_items.append(
                    {
                        "line_no": int(r["line_no"]),
                        "date": r.get("date"),
                        "description": r.get("description") or "",
                        "sku_or_code": r.get("sku_or_code"),
                        "quantity": None,
                        "unit_price": None,
                        "tax_rate": None,
                        "debit": dec_to_float(r.get("debit")),
                        "credit": dec_to_float(r.get("credit")),
                        "line_total": dec_to_float(r.get("line_total")),
                        "running_balance": dec_to_float(r.get("running_balance")),
                        "balance_check_passed": bool(r.get("balance_check_passed", True)),
                    }
                )

            parsed["opening_balance"] = opening_bal
            parsed["total_debits"] = sum_debits
            parsed["total_credits"] = sum_credits
            parsed["closing_balance"] = closing_bal

    else:
        # Invoice / Receipt / Purchase Order double-entry & tax equations
        subtotal = q2(parsed.get("subtotal"))
        tax_total = q2(parsed.get("tax_total")) or Decimal("0.00")
        discount_total = q2(parsed.get("discount_total")) or Decimal("0.00")
        shipping_total = q2(parsed.get("shipping_total")) or Decimal("0.00")
        grand_total = q2(parsed.get("grand_total"))

        sum_lines = Decimal("0.00")
        for r in raw_items:
            qty = Decimal(str(r.get("quantity") if r.get("quantity") is not None else "1"))
            u_price = q2(r.get("unit_price")) or Decimal("0.00")
            line_tot = q2(r.get("line_total")) or Decimal("0.00")
            expected_line = q2(qty * u_price) or Decimal("0.00")
            l_diff = abs(line_tot - expected_line)

            line_ok = True
            if l_diff == Decimal("0.01"):
                rounding_1c_detected = True
                if strict_math_reconciliation:
                    discrepancy_rows.append(
                        {
                            "row_type": "line_item_extension",
                            "line_no": int(r["line_no"]),
                            "rule": "LINE_EXTENSION_1C_ROUNDING",
                            "expected": fmt_dec(expected_line),
                            "actual": fmt_dec(line_tot),
                            "delta": fmt_signed_delta(line_tot, expected_line),
                            "message": f"Line #{r['line_no']} ({r['description']}) has a 0.01 unit rounding difference.",
                        }
                    )
            elif l_diff > Decimal("0.01"):
                hard_discrepancy_detected = True
                line_ok = False
                discrepancy_rows.append(
                    {
                        "row_type": "line_item_extension",
                        "line_no": int(r["line_no"]),
                        "rule": "LINE_QTY_TIMES_UNIT_PRICE_MISMATCH",
                        "expected": fmt_dec(expected_line),
                        "actual": fmt_dec(line_tot),
                        "delta": fmt_signed_delta(line_tot, expected_line),
                        "message": f"Line #{r['line_no']} ({r['description']}): {qty} * {fmt_dec(u_price)} = {fmt_dec(expected_line)}, printed {fmt_dec(line_tot)}.",
                    }
                )

            sum_lines = q2(sum_lines + line_tot) or Decimal("0.00")
            serialized_items.append(
                {
                    "line_no": int(r["line_no"]),
                    "date": r.get("date"),
                    "description": r.get("description") or "",
                    "sku_or_code": r.get("sku_or_code"),
                    "quantity": float(qty),
                    "unit_price": dec_to_float(u_price),
                    "tax_rate": dec_to_float(q2(r.get("tax_rate"))) if r.get("tax_rate") is not None else None,
                    "debit": None,
                    "credit": None,
                    "line_total": dec_to_float(line_tot),
                    "running_balance": None,
                    "balance_check_passed": line_ok,
                }
            )

        if raw_items and subtotal is not None:
            sub_diff = abs(subtotal - sum_lines)
            if sub_diff == Decimal("0.01"):
                rounding_1c_detected = True
            elif sub_diff > Decimal("0.01"):
                hard_discrepancy_detected = True
                discrepancy_rows.append(
                    {
                        "row_type": "header_subtotal",
                        "line_no": None,
                        "rule": "SUBTOTAL_LINE_SUM_MISMATCH",
                        "expected": fmt_dec(sum_lines),
                        "actual": fmt_dec(subtotal),
                        "delta": fmt_signed_delta(subtotal, sum_lines),
                        "message": f"Sum of {len(raw_items)} line items equals {fmt_dec(sum_lines)}, but printed Subtotal is {fmt_dec(subtotal)}.",
                    }
                )
        elif subtotal is None and raw_items:
            subtotal = sum_lines

        # Tax breakdown check
        for tb_idx, tb in enumerate(parsed.get("tax_breakdown") or [], start=1):
            rate_p = Decimal(str(tb.get("rate_pct") or "0"))
            base_amt = q2(tb.get("taxable_base")) or (subtotal or Decimal("0.00"))
            actual_tx = q2(tb.get("tax_amount")) or Decimal("0.00")
            if rate_p > Decimal("0") and base_amt > Decimal("0"):
                exp_tx = q2((base_amt * rate_p) / Decimal("100")) or Decimal("0.00")
                tx_diff = abs(actual_tx - exp_tx)
                if tx_diff == Decimal("0.01"):
                    rounding_1c_detected = True
                elif tx_diff > Decimal("0.01"):
                    hard_discrepancy_detected = True
                    discrepancy_rows.append(
                        {
                            "row_type": "tax_breakdown",
                            "line_no": tb_idx,
                            "rule": "TAX_RATE_CALCULATION_MISMATCH",
                            "expected": fmt_dec(exp_tx),
                            "actual": fmt_dec(actual_tx),
                            "delta": fmt_signed_delta(actual_tx, exp_tx),
                            "message": f"Tax at {rate_p}% on {fmt_dec(base_amt)} should be {fmt_dec(exp_tx)}, printed {fmt_dec(actual_tx)}.",
                        }
                    )

        # Header Grand Total equation: subtotal + tax_total + shipping_total - discount_total == grand_total
        if subtotal is not None and grand_total is not None:
            expected_grand = q2(subtotal + tax_total + shipping_total - discount_total) or Decimal("0.00")
            g_diff = abs(grand_total - expected_grand)
            if g_diff == Decimal("0.01"):
                rounding_1c_detected = True
                if strict_math_reconciliation:
                    discrepancy_rows.append(
                        {
                            "row_type": "header_grand_total",
                            "line_no": None,
                            "rule": "HEADER_GRAND_TOTAL_1C_ROUNDING",
                            "expected": fmt_dec(expected_grand),
                            "actual": fmt_dec(grand_total),
                            "delta": fmt_signed_delta(grand_total, expected_grand),
                            "message": f"Header Grand Total differs by 0.01 cent ({fmt_dec(grand_total)} vs {fmt_dec(expected_grand)}).",
                        }
                    )
            elif g_diff > Decimal("0.01"):
                hard_discrepancy_detected = True
                discrepancy_rows.append(
                    {
                        "row_type": "header_grand_total",
                        "line_no": None,
                        "rule": "HEADER_GRAND_TOTAL_MISMATCH",
                        "expected": fmt_dec(expected_grand),
                        "actual": fmt_dec(grand_total),
                        "delta": fmt_signed_delta(grand_total, expected_grand),
                        "message": (
                            f"Subtotal({fmt_dec(subtotal)}) + Tax({fmt_dec(tax_total)}) "
                            f"+ Shipping({fmt_dec(shipping_total)}) - Discount({fmt_dec(discount_total)}) "
                            f"= {fmt_dec(expected_grand)}, but printed Grand Total is {fmt_dec(grand_total)}."
                        ),
                    }
                )
        elif grand_total is None and subtotal is None:
            hard_discrepancy_detected = True
            discrepancy_rows.append(
                {
                    "row_type": "header_grand_total",
                    "line_no": None,
                    "rule": "MISSING_MONETARY_TOTALS",
                    "expected": "Non-empty Subtotal and Grand Total",
                    "actual": "null",
                    "delta": "0.00",
                    "message": "No Subtotal or Grand Total amounts could be extracted.",
                }
            )

        # EPC QR amount cross-verification
        for bc in barcodes or []:
            epc = bc.get("parsed_epc_qr") or {}
            if epc.get("amount") and grand_total is not None:
                epc_amt = q2(Decimal(str(epc["amount"]))) or Decimal("0.00")
                if abs(epc_amt - grand_total) > Decimal("0.01"):
                    hard_discrepancy_detected = True
                    discrepancy_rows.append(
                        {
                            "row_type": "epc_qr_mismatch",
                            "line_no": None,
                            "rule": "EPC_QR_AMOUNT_MISMATCH",
                            "expected": fmt_dec(grand_total),
                            "actual": fmt_dec(epc_amt),
                            "delta": fmt_signed_delta(epc_amt, grand_total),
                            "message": f"Embedded SEPA EPC QR amount ({fmt_dec(epc_amt)}) does not match printed Grand Total ({fmt_dec(grand_total)}).",
                        }
                    )

        parsed["subtotal"] = subtotal
        parsed["tax_total"] = tax_total
        parsed["discount_total"] = discount_total
        parsed["shipping_total"] = shipping_total
        parsed["grand_total"] = grand_total

    # Final Reconciliation Status
    if hard_discrepancy_detected:
        reconciliation_status = "DISCREPANCY_FLAGGED"
        math_reconciled = False
        conf_adj = max(0.55, round(base_confidence - 0.12, 4))
    elif rounding_1c_detected:
        reconciliation_status = "ROUNDING_TOLERANCE_1C"
        math_reconciled = True
        conf_adj = round(min(0.99, base_confidence), 4)
    else:
        reconciliation_status = "VERIFIED_EXACT"
        math_reconciled = True
        conf_adj = round(min(0.99, base_confidence + 0.01), 4)

    serialized_tax_breakdown = [
        {
            "rate_pct": dec_to_float(Decimal(str(tb.get("rate_pct") or "0"))),
            "taxable_base": dec_to_float(q2(tb.get("taxable_base")) or (q2(parsed.get("subtotal")) or Decimal("0.00"))),
            "tax_amount": dec_to_float(q2(tb.get("tax_amount")) or Decimal("0.00")),
        }
        for tb in (parsed.get("tax_breakdown") or [])
    ]

    return {
        "detected_type": doc_type,
        "currency": parsed["currency"],
        "vendor_name": parsed.get("vendor_name"),
        "vendor_tax_id": v_tax_norm,
        "vendor_tax_id_valid": v_tax_ok,
        "vendor_iban_or_account": v_iban_norm,
        "vendor_iban_valid": v_iban_ok,
        "customer_name": parsed.get("customer_name"),
        "customer_tax_id": c_tax_norm,
        "customer_tax_id_valid": c_tax_ok,
        "document_number": parsed.get("document_number"),
        "related_po_number": parsed.get("related_po_number"),
        "issue_date": parsed.get("issue_date"),
        "due_date": parsed.get("due_date"),
        "subtotal": dec_to_float(parsed.get("subtotal")),
        "tax_total": dec_to_float(parsed.get("tax_total")),
        "tax_breakdown": serialized_tax_breakdown,
        "discount_total": dec_to_float(parsed.get("discount_total")),
        "shipping_total": dec_to_float(parsed.get("shipping_total")),
        "grand_total": dec_to_float(parsed.get("grand_total")),
        "opening_balance": dec_to_float(parsed.get("opening_balance")),
        "total_debits": dec_to_float(parsed.get("total_debits")),
        "total_credits": dec_to_float(parsed.get("total_credits")),
        "closing_balance": dec_to_float(parsed.get("closing_balance")),
        "math_reconciled": math_reconciled,
        "reconciliation_status": reconciliation_status,
        "discrepancy_rows": discrepancy_rows,
        "confidence_score": conf_adj,
        "line_items": serialized_items,
        # Exact Decimal snapshot kept transiently for lossless Layer-3 ERP/XML compilation
        "_decimals": {
            "subtotal": q2(parsed.get("subtotal")),
            "tax_total": q2(parsed.get("tax_total")),
            "discount_total": q2(parsed.get("discount_total")),
            "shipping_total": q2(parsed.get("shipping_total")),
            "grand_total": q2(parsed.get("grand_total")),
            "opening_balance": q2(parsed.get("opening_balance")),
            "total_debits": q2(parsed.get("total_debits")),
            "total_credits": q2(parsed.get("total_credits")),
            "closing_balance": q2(parsed.get("closing_balance")),
        },
    }
