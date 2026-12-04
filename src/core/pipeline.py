"""Unified 4-Layer Orchestration Pipeline (`Ingest -> Math Reconcile -> 5x ERP Compile -> Zero-Retention Purge`)."""

from __future__ import annotations

import datetime as dt
import os
import re
import zipfile
import io
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple

import httpx

from ..billing.meter import BillingSummary, compute_document_charge_plan
from ..compilers.erp_exporters import compile_requested_exports
from ..diagnostics.problem_details import ZeroChargeInputError
from .ingest_ocr import ingest_and_extract_document, load_document_bytes
from .parser import parse_financial_document
from .reconciler import reconcile_parsed_document
from .security import ZeroRetentionWorkspace, compute_sha256_hex

ALLOWED_EXPORT_FORMATS = {
    "json",
    "quickbooks_csv",
    "xero_csv",
    "peppol_ubl_xml",
    "facturx_cii_xml",
    "ariba_cxml",
}

ALLOWED_DOC_HINTS = {"auto", "invoice", "receipt", "bank_statement", "purchase_order"}


def _sanitize_kvs_key(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._\-]", "_", raw)[:90]


def _validate_top_level_input(inp: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str], bool, List[str], bool, bool, str, bool]:
    if not isinstance(inp, dict):
        raise ZeroChargeInputError(
            error_code="INPUT_NOT_JSON_OBJECT",
            title="Request Payload Must Be a JSON Object",
            detail="Top-level input must be a JSON object containing 'documents'.",
            status=422,
            slug="invalid-input-root",
            pointer="/",
            copy_paste_patch={"documents": [{"fileName": "invoice.pdf", "base64Data": "<BASE64_PDF>"}]},
        )

    docs = inp.get("documents")
    if not isinstance(docs, list) or len(docs) == 0:
        raise ZeroChargeInputError(
            error_code="MISSING_OR_EMPTY_DOCUMENTS",
            title="Missing or Empty 'documents' Array",
            detail="Provide at least one financial document (PDF or image) inside 'documents'.",
            status=422,
            slug="empty-documents-array",
            pointer="/documents",
            expected_format='[{"fileUrl": "https://..."} or {"fileName": "inv.pdf", "base64Data": "..."}]',
            auto_fix_hint="Pass one or more objects in 'documents' with either 'fileUrl' or 'base64Data'.",
            copy_paste_patch={
                "documents": [
                    {
                        "fileName": "sample_invoice.pdf",
                        "base64Data": "<BASE64_ENCODED_PDF_OR_IMAGE>",
                        "documentTypeHint": "auto",
                    }
                ]
            },
        )

    export_formats = inp.get("exportFormats")
    if export_formats is None:
        export_formats = ["json", "quickbooks_csv", "xero_csv"]
    if not isinstance(export_formats, list) or not export_formats:
        raise ZeroChargeInputError(
            error_code="INVALID_EXPORT_FORMATS",
            title="Invalid 'exportFormats' Parameter",
            detail="'exportFormats' must be a non-empty array of supported format identifiers.",
            status=422,
            slug="invalid-export-formats",
            pointer="/exportFormats",
            expected_format=str(sorted(ALLOWED_EXPORT_FORMATS)),
            copy_paste_patch={"exportFormats": ["json", "quickbooks_csv", "xero_csv", "peppol_ubl_xml"]},
        )

    unknown_fmts = [f for f in export_formats if str(f).strip().lower() not in ALLOWED_EXPORT_FORMATS]
    if unknown_fmts:
        raise ZeroChargeInputError(
            error_code="UNSUPPORTED_EXPORT_FORMAT",
            title="Unsupported Export Format Requested",
            detail=f"Unknown export format(s): {unknown_fmts}. Supported: {sorted(ALLOWED_EXPORT_FORMATS)}.",
            status=422,
            slug="unsupported-export-format",
            pointer="/exportFormats",
            actual_sample=str(unknown_fmts),
            expected_format=str(sorted(ALLOWED_EXPORT_FORMATS)),
            auto_fix_hint="Use only supported exportFormats values.",
            copy_paste_patch={"exportFormats": ["json", "quickbooks_csv", "xero_csv", "peppol_ubl_xml", "facturx_cii_xml", "ariba_cxml"]},
        )

    strict_math = bool(inp.get("strictMathReconciliation", True))
    ocr_langs = list(inp.get("ocrLanguages") or ["en", "de", "fr", "es", "ko", "ja"])
    dedupe_sha = bool(inp.get("dedupeBySha256", True))
    retain_files = bool(inp.get("retainFiles", False))
    qb_cols = str(inp.get("quickbooksCsvColumns") or "4_column").strip().lower()
    if qb_cols not in ("4_column", "3_column"):
        qb_cols = "4_column"
    include_inline = bool(inp.get("includeInlineExports", True))

    return docs, [str(f).lower() for f in export_formats], strict_math, ocr_langs, dedupe_sha, retain_files, qb_cols, include_inline


def _expand_zip_if_archive(raw_bytes: bytes, file_name: str, base_spec: Dict[str, Any]) -> List[Tuple[bytes, str, Dict[str, Any]]]:
    """Unpacks `.zip` batch archives into constituent PDF/image documents safely."""
    if not (raw_bytes[:4] == b"PK\x03\x04" or file_name.lower().endswith(".zip")):
        return [(raw_bytes, file_name, base_spec)]

    expanded: List[Tuple[bytes, str, Dict[str, Any]]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            for info in zf.infolist()[:250]:
                if info.is_dir():
                    continue
                inner_name = os.path.basename(info.filename)
                if not inner_name or inner_name.startswith(".") or "__MACOSX" in info.filename:
                    continue
                ext = os.path.splitext(inner_name)[1].lower()
                if ext not in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".heic"}:
                    continue
                if info.file_size <= 0 or info.file_size > 30 * 1024 * 1024:
                    continue
                expanded.append((zf.read(info.filename), inner_name, base_spec))
    except Exception as exc:
        raise ZeroChargeInputError(
            error_code="CORRUPT_ZIP_ARCHIVE",
            title="Corrupt or Invalid .ZIP Batch Archive",
            detail=f"Could not extract .zip archive '{file_name}' ({exc}).",
            status=422,
            slug="corrupt-zip-archive",
            pointer="/documents/0",
        ) from exc

    if not expanded:
        raise ZeroChargeInputError(
            error_code="EMPTY_ZIP_ARCHIVE",
            title="ZIP Archive Contained Zero Supported Documents",
            detail=f"Archive '{file_name}' contained no PDF or image files.",
            status=422,
            slug="empty-zip-archive",
            pointer="/documents/0",
        )
    return expanded


async def process_reconcile_workload(
    inp: Dict[str, Any],
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    kvs_store_Saver: Optional[Callable[[str, str, str], Coroutine[Any, Any, str]]] = None,
    resolve_dns: bool = True,
    max_pages_cap: Optional[int] = None,
) -> Dict[str, Any]:
    """Executes full 4-layer reconciliation across `documents` with Zero-Retention `/tmp` cleanup."""
    (
        docs_spec,
        export_formats,
        strict_math,
        ocr_langs,
        dedupe_sha,
        retain_files,
        qb_cols,
        include_inline,
    ) = _validate_top_level_input(inp)

    records: List[Dict[str, Any]] = []
    skipped_errors: List[Dict[str, Any]] = []
    billing_summary = BillingSummary()
    seen_hashes: Dict[str, str] = {}
    total_pages_processed = 0

    with ZeroRetentionWorkspace(retain_files=retain_files) as tmp_dir:
        for idx, dspec in enumerate(docs_spec):
            if not isinstance(dspec, dict):
                err = ZeroChargeInputError(
                    error_code="DOCUMENT_ITEM_NOT_OBJECT",
                    title="Document Entry Must Be an Object",
                    detail=f"documents[{idx}] must be a JSON object.",
                    pointer=f"/documents/{idx}",
                )
                if len(docs_spec) == 1:
                    raise err
                billing_summary.invalid_docs_skipped_free += 1
                skipped_errors.append(err.to_rfc9457(instance_path=f"/reconcile/documents/{idx}"))
                continue

            hint = str(dspec.get("documentTypeHint") or "auto").strip().lower()
            if hint not in ALLOWED_DOC_HINTS:
                err = ZeroChargeInputError(
                    error_code="INVALID_DOCUMENT_TYPE_HINT",
                    title="Invalid documentTypeHint",
                    detail=f"Unsupported documentTypeHint '{hint}'. Allowed: {sorted(ALLOWED_DOC_HINTS)}.",
                    pointer=f"/documents/{idx}/documentTypeHint",
                    actual_sample=hint,
                    expected_format=str(sorted(ALLOWED_DOC_HINTS)),
                    copy_paste_patch={"documents": [{"documentTypeHint": "auto"}]},
                )
                if len(docs_spec) == 1:
                    raise err
                billing_summary.invalid_docs_skipped_free += 1
                skipped_errors.append(err.to_rfc9457(instance_path=f"/reconcile/documents/{idx}"))
                continue

            try:
                loaded_bytes, loaded_name = await load_document_bytes(
                    dspec, idx, http_client=http_client, resolve_dns=resolve_dns
                )
                expanded_items = _expand_zip_if_archive(loaded_bytes, loaded_name, dspec)
            except ZeroChargeInputError as exc:
                if len(docs_spec) == 1:
                    raise
                billing_summary.invalid_docs_skipped_free += 1
                skipped_errors.append(exc.to_rfc9457(instance_path=f"/reconcile/documents/{idx}"))
                continue

            for sub_bytes, sub_name, sub_spec in expanded_items:
                # Stage transiently in tmp_dir to verify Zero-Retention purge lifecycle
                stage_file = tmp_dir / _sanitize_kvs_key(f"{idx}_{sub_name}")
                stage_file.write_bytes(sub_bytes)

                sha_hex = compute_sha256_hex(sub_bytes)
                doc_id = f"doc_{sha_hex[:16]}"

                # SHA-256 Deduplication ($0.00 charge)
                if dedupe_sha and sha_hex in seen_hashes:
                    billing_summary.duplicate_docs_skipped_free += 1
                    skipped_errors.append(
                        {
                            "document_id": doc_id,
                            "file_name": sub_name,
                            "sha256_hash": sha_hex,
                            "error_code": "DUPLICATE_SHA256_SKIPPED_FREE",
                            "billable_charged": False,
                            "detail": f"Identical SHA-256 already processed in {seen_hashes[sha_hex]}; skipped at $0.00.",
                        }
                    )
                    continue

                try:
                    ingested = ingest_and_extract_document(
                        sub_bytes,
                        sub_name,
                        pdf_password=sub_spec.get("pdfPassword"),
                        ocr_languages=ocr_langs,
                        doc_index=idx,
                    )
                except ZeroChargeInputError as exc:
                    if len(docs_spec) == 1 and len(expanded_items) == 1:
                        raise
                    billing_summary.invalid_docs_skipped_free += 1
                    skipped_errors.append(exc.to_rfc9457(instance_path=f"/reconcile/documents/{idx}"))
                    continue

                if max_pages_cap is not None and (total_pages_processed + ingested.page_count) > max_pages_cap:
                    raise ZeroChargeInputError(
                        error_code="OSS_CLI_25_PAGE_CAP_EXCEEDED",
                        title="Open-Source Local CLI 25-Page Funnel Limit Reached",
                        detail=(
                            f"Local Apache-2.0 CLI is capped at {max_pages_cap} pages per batch "
                            f"(attempted {total_pages_processed + ingested.page_count} pages)."
                        ),
                        status=402,
                        slug="oss-cli-cap-exceeded",
                        pointer=f"/documents/{idx}",
                        expected_format=f"<= {max_pages_cap} pages locally, or unlimited via Hosted Standby API",
                        auto_fix_hint=(
                            "Switch to the Hosted Standby HTTP / MCP endpoint "
                            "(https://apify.com/bifrost-data/invoice-bank-statement-ocr-erp-reconciler) "
                            "for unlimited batch & webhook processing."
                        ),
                    )

                seen_hashes[sha_hex] = sub_name
                total_pages_processed += ingested.page_count

                parsed = parse_financial_document(ingested, document_type_hint=hint)
                reconciled = reconcile_parsed_document(
                    parsed,
                    barcodes=ingested.barcodes,
                    strict_math_reconciliation=strict_math,
                    base_confidence=ingested.avg_confidence,
                )
                reconciled.pop("_decimals", None)
                reconciled["document_id"] = doc_id
                reconciled["sha256_hash"] = sha_hex

                # Compile requested ERP / e-Invoicing artifacts
                compiled_map = compile_requested_exports(
                    reconciled,
                    export_formats=export_formats,
                    quickbooks_csv_columns=qb_cols,
                )

                export_urls: Dict[str, Optional[str]] = {
                    "quickbooks_csv_url": None,
                    "xero_csv_url": None,
                    "peppol_ubl_xml_url": None,
                    "facturx_xml_url": None,
                    "cxml_url": None,
                }
                kvs_mapping = [
                    ("quickbooks_csv", "quickbooks_csv_url", f"{doc_id}_quickbooks.csv", "text/csv; charset=utf-8"),
                    ("xero_csv", "xero_csv_url", f"{doc_id}_xero.csv", "text/csv; charset=utf-8"),
                    ("peppol_ubl_xml", "peppol_ubl_xml_url", f"{doc_id}_peppol_ubl.xml", "application/xml; charset=utf-8"),
                    ("facturx_cii_xml", "facturx_xml_url", f"{doc_id}_facturx_cii.xml", "application/xml; charset=utf-8"),
                    ("ariba_cxml", "cxml_url", f"{doc_id}_ariba.cxml.xml", "application/xml; charset=utf-8"),
                ]
                for fmt_k, url_k, kvs_name, mime in kvs_mapping:
                    if fmt_k in compiled_map:
                        if kvs_store_Saver is not None:
                            export_urls[url_k] = await kvs_store_Saver(_sanitize_kvs_key(kvs_name), compiled_map[fmt_k], mime)
                        else:
                            export_urls[url_k] = f"memory://kvs/{_sanitize_kvs_key(kvs_name)}"

                charge_plan = compute_document_charge_plan(
                    ingested.digital_pages_count,
                    ingested.ocr_pages_count,
                    is_duplicate=False,
                )
                billing_summary.digital_pages_charged += ingested.digital_pages_count
                billing_summary.ocr_pages_charged += ingested.ocr_pages_count

                record: Dict[str, Any] = {
                    "document_id": doc_id,
                    "file_name": sub_name,
                    "sha256_hash": sha_hex,
                    "is_duplicate_skipped": False,
                    "detected_type": reconciled["detected_type"],
                    "extraction_route": ingested.extraction_route,
                    "digital_pages_count": ingested.digital_pages_count,
                    "ocr_pages_count": ingested.ocr_pages_count,
                    "page_count": ingested.page_count,
                    "currency": reconciled["currency"],
                    "vendor_name": reconciled["vendor_name"],
                    "vendor_tax_id": reconciled["vendor_tax_id"],
                    "vendor_tax_id_valid": reconciled["vendor_tax_id_valid"],
                    "vendor_iban_or_account": reconciled["vendor_iban_or_account"],
                    "vendor_iban_valid": reconciled["vendor_iban_valid"],
                    "customer_name": reconciled["customer_name"],
                    "customer_tax_id": reconciled["customer_tax_id"],
                    "customer_tax_id_valid": reconciled["customer_tax_id_valid"],
                    "document_number": reconciled["document_number"],
                    "related_po_number": reconciled["related_po_number"],
                    "issue_date": reconciled["issue_date"],
                    "due_date": reconciled["due_date"],
                    "subtotal": reconciled["subtotal"],
                    "tax_total": reconciled["tax_total"],
                    "tax_breakdown": reconciled["tax_breakdown"],
                    "discount_total": reconciled["discount_total"],
                    "shipping_total": reconciled["shipping_total"],
                    "grand_total": reconciled["grand_total"],
                    "opening_balance": reconciled["opening_balance"],
                    "total_debits": reconciled["total_debits"],
                    "total_credits": reconciled["total_credits"],
                    "closing_balance": reconciled["closing_balance"],
                    "math_reconciled": reconciled["math_reconciled"],
                    "reconciliation_status": reconciled["reconciliation_status"],
                    "discrepancy_rows": reconciled["discrepancy_rows"],
                    "confidence_score": reconciled["confidence_score"],
                    "line_items": reconciled["line_items"],
                    "barcodes": ingested.barcodes,
                    "export_files": export_urls,
                    "inline_exports": compiled_map if include_inline else {},
                    "billing_audit": {
                        **charge_plan,
                        "zero_retention_purged": not retain_files,
                    },
                    "processed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                records.append(record)

    return {
        "records": records,
        "skipped_documents": skipped_errors,
        "billing_summary": billing_summary.to_dict(),
        "zero_retention_enforced": not retain_files,
    }
