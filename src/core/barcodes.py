"""Local CPU Barcode, QR & European EPC QR (SEPA Credit Transfer EPC069-12) Decoder.

Uses OpenCV `QRCodeDetector` and `BarcodeDetector` (with optional `pyzbar` hook when present)
so zero paid cloud vision APIs are ever called.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import cv2
import numpy as np


def parse_epc_qr_payload(raw_text: str) -> Optional[Dict[str, Any]]:
    """Parses European Payments Council (EPC069-12) SEPA Credit Transfer QR payload.

    Standard line structure:
    Line 1: BCD
    Line 2: 001 or 002 (version)
    Line 3: 1~8 (character set)
    Line 4: SCT (SEPA Credit Transfer)
    Line 5: BIC (optional in v002 within EEA)
    Line 6: Beneficiary Name
    Line 7: Beneficiary IBAN
    Line 8: Currency + Amount (e.g. EUR157.08)
    Line 9: Purpose code (optional)
    Line 10: Structured Creditor Reference (RF...)
    Line 11: Unstructured Remittance Text
    """
    if not raw_text:
        return None
    lines = [ln.strip("\r") for ln in raw_text.strip().split("\n")]
    if len(lines) < 7 or lines[0].strip().upper() != "BCD":
        return None
    version = lines[1].strip()
    ident = lines[3].strip().upper() if len(lines) > 3 else ""
    if ident != "SCT":
        return None

    bic = lines[4].strip() if len(lines) > 4 else ""
    beneficiary = lines[5].strip() if len(lines) > 5 else ""
    iban = lines[6].strip().replace(" ", "") if len(lines) > 6 else ""
    amt_raw = lines[7].strip() if len(lines) > 7 else ""
    currency = amt_raw[:3].upper() if len(amt_raw) >= 3 and amt_raw[:3].isalpha() else None
    amount = amt_raw[3:].strip() if currency else None
    purpose = lines[8].strip() if len(lines) > 8 else ""
    structured_ref = lines[9].strip() if len(lines) > 9 else ""
    remittance_text = lines[10].strip() if len(lines) > 10 else ""

    return {
        "service_tag": "BCD",
        "version": version,
        "identification": ident,
        "bic": bic or None,
        "beneficiary_name": beneficiary or None,
        "iban": iban or None,
        "currency": currency,
        "amount": amount,
        "purpose_code": purpose or None,
        "structured_reference": structured_ref or None,
        "remittance_text": remittance_text or None,
    }


def decode_barcodes_from_bgr(img_bgr: np.ndarray) -> List[Dict[str, Any]]:
    """Extracts QR codes and 1D barcodes (EAN-13/EAN-8/UPC/Code128 when present) from a BGR image."""
    results: List[Dict[str, Any]] = []
    seen_values = set()

    def _add(symbology: str, val: str) -> None:
        cleaned = (val or "").strip()
        if not cleaned or cleaned in seen_values:
            return
        seen_values.add(cleaned)
        results.append(
            {
                "symbology": symbology,
                "raw_value": cleaned,
                "parsed_epc_qr": parse_epc_qr_payload(cleaned),
            }
        )

    # Optional pyzbar fast path if installed in container
    try:
        from pyzbar.pyzbar import decode as zbar_decode  # type: ignore

        for obj in zbar_decode(img_bgr):
            raw_v = obj.data.decode("utf-8", errors="replace")
            _add(str(obj.type or "BARCODE"), raw_v)
    except Exception:
        pass

    # OpenCV QRCodeDetector across raw, grayscale, Otsu binary, and upscaled crops
    qr_det = cv2.QRCodeDetector()
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if len(img_bgr.shape) == 3 else img_bgr
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    candidates = [img_bgr, gray, otsu]
    # Also check bottom-right and top-right quadrants upscaled 2x (common small QR placement on invoices/receipts)
    h, w = gray.shape[:2]
    if h >= 200 and w >= 200:
        br = gray[h // 2 :, :]
        candidates.append(cv2.resize(br, (0, 0), fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC))
        _, br_otsu = cv2.threshold(candidates[-1], 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        candidates.append(br_otsu)

    for cand in candidates:
        try:
            ok_m, decoded_info, _, _ = qr_det.detectAndDecodeMulti(cand)
            if ok_m and decoded_info:
                for txt in decoded_info:
                    if txt:
                        _add("QR_CODE", txt)
        except Exception:
            pass
        try:
            txt_single, _, _ = qr_det.detectAndDecode(cand)
            if txt_single:
                _add("QR_CODE", txt_single)
        except Exception:
            pass
        if results:
            break

    # OpenCV 1D BarcodeDetector (EAN-8, EAN-13, UPC-A, UPC-E)
    if hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector"):
        try:
            bdet = cv2.barcode.BarcodeDetector()
            res_tuple = bdet.detectAndDecodeWithType(img_bgr)
            if isinstance(res_tuple, tuple) and len(res_tuple) >= 3 and res_tuple[0]:
                decoded_vals, decoded_types = res_tuple[1], res_tuple[2]
                for val, btype in zip(decoded_vals or [], decoded_types or []):
                    if val:
                        _add(str(btype or "EAN_UPC"), val)
        except Exception:
            pass

    return results
