"""2-Tier Pay-Per-Event (PPE) Billing Meter (`Push-Verified-Then-Charge`).

Events (per SPEC_CARD_fin-doc-reconcile-engine-v1.md):
- `page-reconciled-digital`: $0.015 / page ($15.00 / 1,000 pages)
- `page-reconciled-ocr`:     $0.030 / page ($30.00 / 1,000 pages)

Zero-Charge Safety Rules:
- Corrupt files, unsupported formats, wrong/missing PDF passwords, blank scans, SSRF-blocked URLs,
  and duplicate SHA-256 documents within the same run cost strictly $0.00 (`billable_charged = False`).
- Synthetic `apify-default-dataset-item` is never used; actor runs with `LIMITED_PERMISSIONS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Optional

EVENT_DIGITAL_PAGE = "page-reconciled-digital"
EVENT_OCR_PAGE = "page-reconciled-ocr"

PRICE_DIGITAL_USD = Decimal("0.015")
PRICE_OCR_USD = Decimal("0.030")


@dataclass
class BillingSummary:
    digital_pages_charged: int = 0
    ocr_pages_charged: int = 0
    duplicate_docs_skipped_free: int = 0
    invalid_docs_skipped_free: int = 0

    @property
    def total_estimated_usd(self) -> Decimal:
        val = (Decimal(self.digital_pages_charged) * PRICE_DIGITAL_USD) + (
            Decimal(self.ocr_pages_charged) * PRICE_OCR_USD
        )
        return val.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "digital_pages_charged": self.digital_pages_charged,
            "ocr_pages_charged": self.ocr_pages_charged,
            "duplicate_docs_skipped_free": self.duplicate_docs_skipped_free,
            "invalid_docs_skipped_free": self.invalid_docs_skipped_free,
            "estimated_charge_usd": float(self.total_estimated_usd),
            "pricing_schedule": {
                EVENT_DIGITAL_PAGE: float(PRICE_DIGITAL_USD),
                EVENT_OCR_PAGE: float(PRICE_OCR_USD),
            },
        }


def compute_document_charge_plan(
    digital_pages: int,
    ocr_pages: int,
    *,
    is_duplicate: bool = False,
) -> Dict[str, Any]:
    if is_duplicate:
        return {
            "billable_charged": False,
            "ppe_events": {EVENT_DIGITAL_PAGE: 0, EVENT_OCR_PAGE: 0},
            "estimated_usd": 0.0,
        }
    d_cnt = max(0, int(digital_pages))
    o_cnt = max(0, int(ocr_pages))
    est = (Decimal(d_cnt) * PRICE_DIGITAL_USD) + (Decimal(o_cnt) * PRICE_OCR_USD)
    return {
        "billable_charged": (d_cnt + o_cnt) > 0,
        "ppe_events": {
            EVENT_DIGITAL_PAGE: d_cnt,
            EVENT_OCR_PAGE: o_cnt,
        },
        "estimated_usd": float(est.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)),
    }


def can_afford_document_pages(
    already_spent_usd: Decimal,
    add_digital_pages: int,
    add_ocr_pages: int,
    max_total_charge_usd_raw: Optional[str],
) -> bool:
    if not max_total_charge_usd_raw:
        return True
    try:
        cap = Decimal(str(max_total_charge_usd_raw).strip())
    except InvalidOperation:
        return True
    incremental = (Decimal(max(0, add_digital_pages)) * PRICE_DIGITAL_USD) + (
        Decimal(max(0, add_ocr_pages)) * PRICE_OCR_USD
    )
    return (already_spent_usd + incremental) <= cap
