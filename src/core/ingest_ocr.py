"""Layer 1 — Hybrid Preflight Router (`10ms Vector vs Local CPU OCR Router`) & PDF Decryption.

Capabilities:
1. Encrypted Bank Statement / Invoice PDF Decryption (`pypdf` + `cryptography` AES-256 / RC4):
   - Missing or wrong password raises `ZeroChargeInputError` ($0.00 charged) with RFC 9457 `copy_paste_patch`.
2. Per-Page Digital Density vs Image Coverage Preflight:
   - Pages with clean embedded text (`>= 40` non-whitespace chars) take the lossless `digital_vector` path via `pdfplumber`
     (extracting both layout-preserved text and coordinate tables in ~10ms).
   - Scanned PDF pages and camera images (`PNG`, `JPG`, `JPEG`, `WebP`, `TIFF`, `HEIC`) take the `hybrid_ocr` path:
     OpenCV skew angle detection & deskewing + bilateral denoise + Otsu/adaptive binarization ->
     `RapidOCR (ONNX CPU)` primary engine with automatic `Tesseract (/usr/bin/tesseract)` fallback.
   - Zero external paid LLM/Vision API calls ($0 variable cost).
"""

from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import httpx
import numpy as np
import pdfplumber
import pypdf
import pypdfium2 as pdfium
from PIL import Image

from ..diagnostics.problem_details import ZeroChargeInputError
from .barcodes import decode_barcodes_from_bgr
from .security import validate_remote_document_url

# Optional HEIC/HEIF registration when pillow-heif is installed in container
try:
    from pillow_heif import register_heif_opener  # type: ignore

    register_heif_opener()
except Exception:
    pass

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"}
MAX_DOCUMENT_BYTES = 30 * 1024 * 1024  # 30 MB per document

TESSERACT_LANG_MAP = {
    "en": "eng",
    "de": "deu",
    "fr": "fra",
    "es": "spa",
    "ko": "kor",
    "ja": "jpn",
}

_RAPID_OCR_INSTANCE: Any = None
_RAPID_OCR_CHECKED: bool = False
_INSTALLED_TESS_LANGS: Optional[set] = None


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_INSTANCE, _RAPID_OCR_CHECKED
    if not _RAPID_OCR_CHECKED:
        _RAPID_OCR_CHECKED = True
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            _RAPID_OCR_INSTANCE = RapidOCR()
        except Exception:
            _RAPID_OCR_INSTANCE = None
    return _RAPID_OCR_INSTANCE


def _get_installed_tesseract_langs() -> set:
    global _INSTALLED_TESS_LANGS
    if _INSTALLED_TESS_LANGS is None:
        try:
            import pytesseract  # type: ignore

            _INSTALLED_TESS_LANGS = set(pytesseract.get_languages(config=""))
        except Exception:
            _INSTALLED_TESS_LANGS = {"eng"}
    return _INSTALLED_TESS_LANGS


@dataclass
class ExtractedPage:
    page_no: int
    route: str  # "digital_vector" | "hybrid_ocr"
    text: str
    tables: List[List[List[str]]] = field(default_factory=list)
    confidence: float = 0.99
    barcodes: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class IngestedDocument:
    file_name: str
    raw_bytes: bytes
    page_count: int
    extraction_route: str  # "digital_vector" | "hybrid_ocr"
    digital_pages_count: int
    ocr_pages_count: int
    pages: List[ExtractedPage]
    barcodes: List[Dict[str, Any]]
    avg_confidence: float


def deskew_and_preprocess_for_ocr(img_bgr: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Detects camera tilt (-15..+15 deg), deskews, upscales small scans, and produces crisp binary + grayscale."""
    h, w = img_bgr.shape[:2]
    if max(h, w) < 1400:
        scale = 1600.0 / max(h, w)
        img_bgr = cv2.resize(img_bgr, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        h, w = img_bgr.shape[:2]

    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if len(img_bgr.shape) == 3 else img_bgr.copy()
    denoised = cv2.GaussianBlur(gray, (3, 3), 0)
    _, inv = cv2.threshold(denoised, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # Estimate dominant text-line skew via morphological horizontal dilation + minAreaRect on text blocks
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (30, 3))
    connected = cv2.dilate(inv, kernel, iterations=1)
    contours, _ = cv2.findContours(connected, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    angles: List[float] = []
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < 400 or area > (h * w * 0.45):
            continue
        (_, _), (rw, rh), ang = cv2.minAreaRect(cnt)
        if rw < rh:
            ang = ang + 90.0
        while ang > 45.0:
            ang -= 90.0
        while ang < -45.0:
            ang += 90.0
        if -15.0 <= ang <= 15.0 and max(rw, rh) > 60:
            angles.append(ang)

    cand_deg = float(np.median(angles)) if len(angles) >= 3 else 0.0
    if abs(cand_deg) >= 0.35:
        center = (w // 2, h // 2)
        # Pick sign (+cand_deg vs -cand_deg) that maximizes horizontal row-projection variance (sharpest horizontal lines)
        best_deg = 0.0
        best_var = float(np.var(np.sum(inv, axis=1)))
        for test_deg in (cand_deg, -cand_deg):
            rm = cv2.getRotationMatrix2D(center, test_deg, 1.0)
            warped_inv = cv2.warpAffine(inv, rm, (w, h), flags=cv2.INTER_NEAREST, borderValue=0)
            v = float(np.var(np.sum(warped_inv, axis=1)))
            if v > best_var:
                best_var = v
                best_deg = test_deg
        if abs(best_deg) >= 0.35:
            rot_mat = cv2.getRotationMatrix2D(center, best_deg, 1.0)
            img_bgr = cv2.warpAffine(img_bgr, rot_mat, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)

    # Crisp normalized grayscale preserves anti-aliased strokes for Tesseract 5 LSTM (superior to jagged 1-bit Otsu)
    norm_gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    return img_bgr, norm_gray


def run_local_cpu_ocr(img_bgr: np.ndarray, ocr_languages: List[str]) -> Tuple[str, float]:
    """HOTFIX_V101_DUAL_OCR_CONSENSUS: Runs Tesseract (--oem 3 --psm 6) primary to preserve full horizontal
    receipt/invoice lines, then merges any genuinely missing lines detected by RapidOCR (ONNX CPU)."""
    import difflib

    deskewed_bgr, clean_bin = deskew_and_preprocess_for_ocr(img_bgr)

    tess_txt = ""
    tess_conf = 0.0
    try:
        import pytesseract  # type: ignore

        installed = _get_installed_tesseract_langs()
        mapped = [TESSERACT_LANG_MAP[lg.lower()] for lg in (ocr_languages or ["en"]) if lg.lower() in TESSERACT_LANG_MAP]
        active_langs = [lg for lg in mapped if lg in installed] or (["eng"] if "eng" in installed else list(installed)[:1])
        lang_arg = "+".join(dict.fromkeys(active_langs)) if active_langs else "eng"

        pil_bin = Image.fromarray(clean_bin)
        tess_txt = pytesseract.image_to_string(pil_bin, lang=lang_arg, config="--oem 3 --psm 6") or ""
        try:
            data = pytesseract.image_to_data(pil_bin, lang=lang_arg, config="--oem 3 --psm 6", output_type=pytesseract.Output.DICT)
            valid_confs = [float(c) / 100.0 for c in data.get("conf", []) if str(c).lstrip("-").isdigit() and float(c) >= 0]
            tess_conf = sum(valid_confs) / len(valid_confs) if valid_confs else 0.86
        except Exception:
            tess_conf = 0.86
    except Exception:
        tess_txt = ""

    rapid_lines: List[str] = []
    rapid_conf = 0.0
    rapid = _get_rapid_ocr()
    if rapid is not None:
        try:
            ocr_out, _ = rapid(deskewed_bgr)
            if ocr_out:
                grouped_lines: List[Tuple[float, List[Tuple[float, str, float]]]] = []
                for box, txt, conf in ocr_out:
                    y_mid = (float(box[0][1]) + float(box[2][1])) / 2.0
                    box_h = max(8.0, float(box[2][1]) - float(box[0][1]))
                    x_left = float(box[0][0])
                    placed = False
                    for idx_g, (gy, items) in enumerate(grouped_lines):
                        if abs(y_mid - gy) <= box_h * 0.70:
                            items.append((x_left, txt, float(conf)))
                            grouped_lines[idx_g] = ((gy * (len(items) - 1) + y_mid) / len(items), items)
                            placed = True
                            break
                    if not placed:
                        grouped_lines.append((y_mid, [(x_left, txt, float(conf))]))
                grouped_lines.sort(key=lambda g: g[0])
                confs = []
                for _, items in grouped_lines:
                    items.sort(key=lambda t: t[0])
                    rapid_lines.append(" ".join(t[1].strip() for t in items if t[1].strip()))
                    confs.extend(t[2] for t in items)
                rapid_conf = (sum(confs) / len(confs)) if confs else 0.88
        except Exception:
            rapid_lines = []

    if not tess_txt.strip():
        return "\n".join(rapid_lines), round(min(0.99, max(0.50, rapid_conf or 0.85)), 4)

    if not rapid_lines:
        return tess_txt, round(min(0.99, max(0.50, tess_conf or 0.86)), 4)

    # Dual-Engine Consensus: keep full-width Tesseract lines intact and append only RapidOCR lines absent from Tesseract
    def _norm_key(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", s.lower())

    tess_line_norms = [_norm_key(ln) for ln in tess_txt.splitlines() if _norm_key(ln)]
    tess_full_norm = "".join(tess_line_norms)
    supplement: List[str] = []
    for r_ln in rapid_lines:
        rn = _norm_key(r_ln)
        if len(rn) < 4:
            continue
        if rn in tess_full_norm:
            continue
        if any(difflib.SequenceMatcher(None, rn, tn).ratio() >= 0.78 for tn in tess_line_norms):
            continue
        supplement.append(r_ln)
        tess_line_norms.append(rn)

    merged_txt = tess_txt if not supplement else (tess_txt.rstrip() + "\n" + "\n".join(supplement))
    merged_conf = max(tess_conf, rapid_conf) if rapid_conf else tess_conf
    return merged_txt, round(min(0.99, max(0.50, merged_conf)), 4)


def _decode_base64_bytes(b64_str: str, pointer: str) -> bytes:
    cleaned = (b64_str or "").strip()
    if cleaned.startswith("data:") and "," in cleaned:
        cleaned = cleaned.split(",", 1)[1].strip()
    cleaned = re.sub(r"\s+", "", cleaned)
    if not cleaned:
        raise ZeroChargeInputError(
            error_code="EMPTY_BASE64_DATA",
            title="Base64 Document Payload Is Empty",
            detail="base64Data was empty.",
            status=422,
            slug="empty-base64-data",
            pointer=pointer,
            auto_fix_hint="Encode the non-empty PDF or image file in standard Base64 and pass it in 'base64Data'.",
        )
    try:
        raw = base64.b64decode(cleaned, validate=False)
    except Exception as exc:
        raise ZeroChargeInputError(
            error_code="INVALID_BASE64_ENCODING",
            title="Malformed Base64 Document Payload",
            detail=f"Could not decode base64Data ({exc}).",
            status=422,
            slug="invalid-base64-encoding",
            pointer=pointer,
            actual_sample=cleaned[:48],
            auto_fix_hint="Strip JSON line breaks or non-Base64 characters, or pass a data:...;base64, URI.",
        ) from exc
    if not raw:
        raise ZeroChargeInputError(
            error_code="EMPTY_DOCUMENT_BYTES",
            title="Decoded Document Is 0 Bytes",
            detail="Decoded document buffer is empty (0 bytes).",
            status=422,
            slug="empty-document-bytes",
            pointer=pointer,
        )
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ZeroChargeInputError(
            error_code="DOCUMENT_EXCEEDS_MAX_SIZE",
            title="Document Exceeds 30 MB Safety Limit",
            detail=f"Document size ({len(raw)} bytes) exceeds the 30 MB per-document limit.",
            status=413,
            slug="document-too-large",
            pointer=pointer,
            auto_fix_hint="Split multi-hundred-page statements into smaller PDFs (<30 MB each).",
        )
    return raw


async def load_document_bytes(
    doc_spec: Dict[str, Any],
    doc_index: int,
    http_client: Optional[httpx.AsyncClient] = None,
    resolve_dns: bool = True,
) -> Tuple[bytes, str]:
    """Fetches document bytes from `base64Data` or SSRF-verified `fileUrl`."""
    pointer_base = f"/documents/{doc_index}"
    b64 = doc_spec.get("base64Data")
    f_url = doc_spec.get("fileUrl")
    f_name = str(doc_spec.get("fileName") or "").strip()

    if b64:
        raw = _decode_base64_bytes(str(b64), f"{pointer_base}/base64Data")
        if not f_name:
            f_name = _guess_filename_from_magic(raw, doc_index)
        return raw, f_name

    if f_url:
        safe_url = validate_remote_document_url(str(f_url), pointer=f"{pointer_base}/fileUrl", resolve_dns=resolve_dns)
        close_after = False
        client = http_client
        if client is None:
            client = httpx.AsyncClient(timeout=25.0, follow_redirects=False, trust_env=False)
            close_after = True
        try:
            # Handle up to 3 manual redirects so every hop is SSRF-validated
            cur_url = safe_url
            resp: Optional[httpx.Response] = None
            for _ in range(4):
                resp = await client.get(cur_url, headers={"User-Agent": "Bifrost-FinReconcile-Engine/1.0"})
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    nxt = httpx.URL(cur_url).join(resp.headers["location"])
                    cur_url = validate_remote_document_url(str(nxt), pointer=f"{pointer_base}/fileUrl", resolve_dns=resolve_dns)
                    continue
                break
            assert resp is not None
            if resp.status_code >= 400:
                raise ZeroChargeInputError(
                    error_code="REMOTE_DOCUMENT_FETCH_FAILED",
                    title="Remote Document Download Failed",
                    detail=f"Remote storage returned HTTP {resp.status_code} for fileUrl.",
                    status=422,
                    slug="remote-fetch-failed",
                    pointer=f"{pointer_base}/fileUrl",
                    actual_sample=safe_url[:100],
                    auto_fix_hint="Verify that your S3/GCS/Drive presigned URL has not expired (HTTP 403/404) or pass 'base64Data'.",
                )
            raw = resp.content
        except ZeroChargeInputError:
            raise
        except Exception as exc:
            raise ZeroChargeInputError(
                error_code="REMOTE_DOCUMENT_NETWORK_ERROR",
                title="Network Error Fetching Document URL",
                detail=f"Failed to download fileUrl ({exc}).",
                status=422,
                slug="remote-network-error",
                pointer=f"{pointer_base}/fileUrl",
                actual_sample=safe_url[:100],
                auto_fix_hint="Check network reachability of 'fileUrl' or pass 'base64Data' directly.",
            ) from exc
        finally:
            if close_after:
                await client.aclose()

        if not raw:
            raise ZeroChargeInputError(
                error_code="EMPTY_DOCUMENT_BYTES",
                title="Downloaded Document Is 0 Bytes",
                detail="Remote URL returned an empty 0-byte response.",
                status=422,
                slug="empty-document-bytes",
                pointer=f"{pointer_base}/fileUrl",
            )
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise ZeroChargeInputError(
                error_code="DOCUMENT_EXCEEDS_MAX_SIZE",
                title="Document Exceeds 30 MB Safety Limit",
                detail=f"Downloaded file ({len(raw)} bytes) exceeds 30 MB.",
                status=413,
                slug="document-too-large",
                pointer=f"{pointer_base}/fileUrl",
            )
        if not f_name:
            path_tail = Path(httpx.URL(safe_url).path).name
            f_name = path_tail if "." in path_tail else _guess_filename_from_magic(raw, doc_index)
        return raw, f_name

    raise ZeroChargeInputError(
        error_code="MISSING_DOCUMENT_SOURCE",
        title="Missing fileUrl or base64Data",
        detail=f"Document at index {doc_index} must include either 'fileUrl' or 'base64Data'.",
        status=422,
        slug="missing-document-source",
        pointer=pointer_base,
        expected_format='{"fileUrl": "https://..."} or {"fileName": "inv.pdf", "base64Data": "..."}',
        auto_fix_hint="Add 'fileUrl' or 'base64Data' to each entry in 'documents'.",
        copy_paste_patch={"documents": [{"fileName": "invoice.pdf", "base64Data": "<BASE64_PDF>"}]},
    )


def _guess_filename_from_magic(raw: bytes, idx: int) -> str:
    if raw.startswith(b"%PDF-"):
        return f"document_{idx + 1}.pdf"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return f"document_{idx + 1}.png"
    if raw.startswith(b"\xff\xd8\xff"):
        return f"document_{idx + 1}.jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return f"document_{idx + 1}.webp"
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return f"document_{idx + 1}.tiff"
    return f"document_{idx + 1}.bin"


def _decrypt_pdf_if_needed(raw_bytes: bytes, pdf_password: Optional[str], pointer: str) -> bytes:
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise ZeroChargeInputError(
            error_code="CORRUPT_PDF_FILE",
            title="Corrupt or Unreadable PDF Document",
            detail=f"PDF header/xref table could not be parsed ({exc}).",
            status=422,
            slug="corrupt-pdf-file",
            pointer=pointer,
            auto_fix_hint="Re-export a valid PDF file or upload a clean PNG/JPG image scan.",
        ) from exc

    if not reader.is_encrypted:
        if len(reader.pages) == 0:
            raise ZeroChargeInputError(
                error_code="EMPTY_PDF_ZERO_PAGES",
                title="PDF Contains Zero Pages",
                detail="The PDF document has 0 pages.",
                status=422,
                slug="empty-pdf",
                pointer=pointer,
            )
        return raw_bytes

    if not pdf_password:
        # Try empty user password first (owner-locked only PDFs)
        try:
            res_empty = reader.decrypt("")
        except Exception:
            res_empty = 0
        if not res_empty:
            raise ZeroChargeInputError(
                error_code="PDF_PASSWORD_REQUIRED_OR_INVALID",
                title="Password-Protected PDF Requires pdfPassword",
                detail="This bank statement or invoice PDF is encrypted and requires a valid 'pdfPassword'.",
                status=422,
                slug="pdf-password-required",
                pointer=f"{pointer}/pdfPassword",
                expected_format='{"fileName": "statement.pdf", "pdfPassword": "<PASSWORD>"}',
                auto_fix_hint="Supply the document decryption password in 'pdfPassword' inside the document object.",
                copy_paste_patch={"documents": [{"pdfPassword": "<YOUR_PDF_PASSWORD>"}]},
            )
    else:
        try:
            dec_res = reader.decrypt(str(pdf_password))
        except Exception as exc:
            raise ZeroChargeInputError(
                error_code="PDF_PASSWORD_REQUIRED_OR_INVALID",
                title="PDF Decryption Failed",
                detail=f"Failed to decrypt encrypted PDF with provided pdfPassword ({exc}).",
                status=422,
                slug="pdf-password-invalid",
                pointer=f"{pointer}/pdfPassword",
                auto_fix_hint="Verify the exact case-sensitive PDF password (often DOB/account digits on bank e-Statements).",
                copy_paste_patch={"documents": [{"pdfPassword": "<CORRECT_PDF_PASSWORD>"}]},
            ) from exc
        if not dec_res:
            raise ZeroChargeInputError(
                error_code="PDF_PASSWORD_REQUIRED_OR_INVALID",
                title="Incorrect PDF Password",
                detail="The provided 'pdfPassword' did not unlock this encrypted PDF.",
                status=422,
                slug="pdf-password-invalid",
                pointer=f"{pointer}/pdfPassword",
                actual_sample="***REDACTED***",
                auto_fix_hint="Check the PDF password and retry ($0.00 was charged for this failed attempt).",
                copy_paste_patch={"documents": [{"pdfPassword": "<CORRECT_PDF_PASSWORD>"}]},
            )

    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    out_buf = io.BytesIO()
    writer.write(out_buf)
    return out_buf.getvalue()


def _render_pdf_page_to_bgr(pdf_bytes: bytes, page_idx: int, scale: float = 2.2) -> np.ndarray:
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        page = doc[page_idx]
        bitmap = page.render(scale=scale)
        pil_img = bitmap.to_pil().convert("RGB")
        rgb = np.array(pil_img)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    finally:
        doc.close()


def ingest_and_extract_document(
    raw_bytes: bytes,
    file_name: str,
    *,
    pdf_password: Optional[str] = None,
    ocr_languages: Optional[List[str]] = None,
    doc_index: int = 0,
) -> IngestedDocument:
    """Routes PDF or image through Hybrid Preflight (`digital_vector` vs `hybrid_ocr`) + Barcode/EPC-QR reader."""
    pointer = f"/documents/{doc_index}"
    langs = ocr_languages or ["en", "de", "fr", "es", "ko", "ja"]
    ext = Path(file_name).suffix.lower()
    is_pdf = raw_bytes.startswith(b"%PDF-") or ext == ".pdf"

    if is_pdf:
        unlocked_pdf = _decrypt_pdf_if_needed(raw_bytes, pdf_password, pointer)
        pages_out: List[ExtractedPage] = []
        all_barcodes: List[Dict[str, Any]] = []
        seen_bc = set()

        with pdfplumber.open(io.BytesIO(unlocked_pdf)) as pdf:
            if len(pdf.pages) == 0:
                raise ZeroChargeInputError(
                    error_code="EMPTY_PDF_ZERO_PAGES",
                    title="PDF Contains Zero Pages",
                    detail="The PDF document contains 0 pages.",
                    status=422,
                    slug="empty-pdf",
                    pointer=pointer,
                )
            for idx, pl_page in enumerate(pdf.pages):
                txt = (pl_page.extract_text(x_tolerance=2, y_tolerance=3, layout=False) or "").strip()
                non_ws = len(re.sub(r"\s+", "", txt))
                raw_tables = pl_page.extract_tables() or []
                clean_tables: List[List[List[str]]] = []
                for tb in raw_tables:
                    rows = [[(cell or "").strip() for cell in row] for row in tb if row and any((c or "").strip() for c in row)]
                    if rows:
                        clean_tables.append(rows)

                # Digital vector route if rich embedded text exists (>= 40 non-whitespace chars)
                if non_ws >= 40:
                    page_barcodes: List[Dict[str, Any]] = []
                    # Render lightweight raster ONLY on page 1 or last page to capture any vector/raster QR/EPC-QR codes!
                    if idx == 0 or idx == len(pdf.pages) - 1:
                        try:
                            bgr = _render_pdf_page_to_bgr(unlocked_pdf, idx, scale=2.0)
                            page_barcodes = decode_barcodes_from_bgr(bgr)
                        except Exception:
                            page_barcodes = []
                    for bc in page_barcodes:
                        if bc["raw_value"] not in seen_bc:
                            seen_bc.add(bc["raw_value"])
                            all_barcodes.append(bc)
                    pages_out.append(
                        ExtractedPage(
                            page_no=idx + 1,
                            route="digital_vector",
                            text=txt,
                            tables=clean_tables,
                            confidence=0.99,
                            barcodes=page_barcodes,
                        )
                    )
                else:
                    # Scanned PDF page -> Local CPU OCR + Barcode reader
                    bgr = _render_pdf_page_to_bgr(unlocked_pdf, idx, scale=2.5)
                    page_barcodes = decode_barcodes_from_bgr(bgr)
                    for bc in page_barcodes:
                        if bc["raw_value"] not in seen_bc:
                            seen_bc.add(bc["raw_value"])
                            all_barcodes.append(bc)
                    ocr_txt, ocr_conf = run_local_cpu_ocr(bgr, langs)
                    merged_txt = (txt + "\n" + ocr_txt).strip() if txt else ocr_txt.strip()
                    pages_out.append(
                        ExtractedPage(
                            page_no=idx + 1,
                            route="hybrid_ocr",
                            text=merged_txt,
                            tables=clean_tables,
                            confidence=ocr_conf,
                            barcodes=page_barcodes,
                        )
                    )

        if all(not p.text.strip() and not p.barcodes for p in pages_out):
            raise ZeroChargeInputError(
                error_code="BLANK_UNREADABLE_DOCUMENT",
                title="Document Contains No Readable Text or Figures",
                detail="All pages in the PDF were blank after both digital extraction and local OCR.",
                status=422,
                slug="blank-document",
                pointer=pointer,
                auto_fix_hint="Upload a non-blank invoice, receipt, or bank statement scan (>= 150 DPI recommended).",
            )

        dig_cnt = sum(1 for p in pages_out if p.route == "digital_vector")
        ocr_cnt = sum(1 for p in pages_out if p.route == "hybrid_ocr")
        overall_route = "hybrid_ocr" if ocr_cnt > 0 else "digital_vector"
        avg_conf = round(sum(p.confidence for p in pages_out) / len(pages_out), 4)
        return IngestedDocument(
            file_name=file_name,
            raw_bytes=raw_bytes,
            page_count=len(pages_out),
            extraction_route=overall_route,
            digital_pages_count=dig_cnt,
            ocr_pages_count=ocr_cnt,
            pages=pages_out,
            barcodes=all_barcodes,
            avg_confidence=avg_conf,
        )

    # Check if image format is supported
    is_magic_image = (
        raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or raw_bytes.startswith(b"\xff\xd8\xff")
        or (raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP")
        or raw_bytes[:4] in (b"II*\x00", b"MM\x00*")
        or b"ftypheic" in raw_bytes[:32]
        or b"ftypmif1" in raw_bytes[:32]
    )
    if ext not in SUPPORTED_IMAGE_EXTS and not is_magic_image:
        raise ZeroChargeInputError(
            error_code="UNSUPPORTED_DOCUMENT_FORMAT",
            title="Unsupported Document File Extension or Binary Format",
            detail=f"File '{file_name}' is not a supported PDF or image (PDF, PNG, JPG, WebP, TIFF, HEIC).",
            status=422,
            slug="unsupported-document-format",
            pointer=pointer,
            actual_sample=file_name,
            expected_format="PDF (.pdf) or image (.png, .jpg, .webp, .tiff, .heic)",
            auto_fix_hint="Convert Word/Excel files to PDF first, or pass a PDF/PNG/JPG invoice, receipt, or bank statement.",
        )

    try:
        pil_im = Image.open(io.BytesIO(raw_bytes))
        n_frames = getattr(pil_im, "n_frames", 1) or 1
    except Exception as exc:
        raise ZeroChargeInputError(
            error_code="CORRUPT_IMAGE_FILE",
            title="Corrupt or Unreadable Image File",
            detail=f"Image file '{file_name}' could not be decoded ({exc}).",
            status=422,
            slug="corrupt-image-file",
            pointer=pointer,
            auto_fix_hint="Verify that the image buffer is intact and not truncated.",
        ) from exc

    pages_out = []
    all_barcodes = []
    seen_bc = set()
    for frame_idx in range(min(n_frames, 50)):
        if n_frames > 1:
            pil_im.seek(frame_idx)
        rgb_arr = np.array(pil_im.convert("RGB"))
        bgr = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)
        bcs = decode_barcodes_from_bgr(bgr)
        for bc in bcs:
            if bc["raw_value"] not in seen_bc:
                seen_bc.add(bc["raw_value"])
                all_barcodes.append(bc)
        ocr_txt, ocr_conf = run_local_cpu_ocr(bgr, langs)
        pages_out.append(
            ExtractedPage(
                page_no=frame_idx + 1,
                route="hybrid_ocr",
                text=ocr_txt.strip(),
                tables=[],
                confidence=ocr_conf,
                barcodes=bcs,
            )
        )

    if all(not p.text.strip() and not p.barcodes for p in pages_out):
        raise ZeroChargeInputError(
            error_code="BLANK_UNREADABLE_DOCUMENT",
            title="Image Contains No Readable Text",
            detail=f"Image '{file_name}' produced empty OCR output.",
            status=422,
            slug="blank-document",
            pointer=pointer,
        )

    avg_conf = round(sum(p.confidence for p in pages_out) / len(pages_out), 4)
    return IngestedDocument(
        file_name=file_name,
        raw_bytes=raw_bytes,
        page_count=len(pages_out),
        extraction_route="hybrid_ocr",
        digital_pages_count=0,
        ocr_pages_count=len(pages_out),
        pages=pages_out,
        barcodes=all_barcodes,
        avg_confidence=avg_conf,
    )
