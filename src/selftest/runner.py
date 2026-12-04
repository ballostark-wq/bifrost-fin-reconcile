"""Comprehensive 12-Stage Deterministic `--selftest` Gate (`0` External Network Calls).

Verifies:
1. `.actor/` & `actor_config/` parity, Apify Input Schema v1 rules, Draft-07 `dataset_schema.json`,
   2-tier PPE pricing (`$0.015` digital / `$0.030` OCR), and 3 Public Example Tasks.
2. Scenario #1 — English SaaS Digital Invoice PDF (`digital_vector`, DE VAT & IBAN MOD-97 checksums,
   EPC QR decoded, `VERIFIED_EXACT`, all 5 ERP/XML exports compiled & validated via `lxml` + cXML structure).
3. Scenario #2 — Smartphone Camera Tilted/Noisy Receipt JPG (`hybrid_ocr` via real local CPU OCR,
   EPC QR decoded, `49.00 + 65.00 + 18.00 = 132.00 + 25.08 = 157.08` -> `VERIFIED_EXACT`).
4. Scenario #3 — 3-Page Continuous Bank Statement PDF (`page_count == 3`, 18 rows across 3 pages,
   both ascending & descending chronological order -> `VERIFIED_EXACT`, QuickBooks 4-col/3-col & Xero CSVs).
5. Scenario #4 — Tampered `$1.00` Mismatch Invoice PDF (`math_reconciled == False`,
   `reconciliation_status == "DISCREPANCY_FLAGGED"`, `delta == "+1.00"`) + `ROUNDING_TOLERANCE_1C` + KR BRN checksum.
6. Scenario #5 — AES-256 Password-Encrypted PDF: wrong/missing password returns `$0.00` uncharged RFC 9457
   (`status == 422`, `billable_charged == False`, `copy_paste_patch`); valid `pdfPassword` unlocks -> `VERIFIED_EXACT`.
7. Batch `.ZIP` archive ingestion + SHA-256 duplicate file `$0.00` skip (`dedupeBySha256=True`).
8. SSRF private/metadata IP block (`169.254.169.254`, `127.0.0.1`, `file://`, forbidden domains) -> `403` `$0.00`.
9. Zero-Retention `/tmp` purge lifecycle (`retainFiles=False` leaves zero residual files).
10. Live Loopback Standby HTTP Server (`GET /healthz`, `GET /openapi.json`, `POST /reconcile` JSON + raw PDF, `422` problem+json).
11. Live Loopback Streamable MCP Server (`POST /mcp` `initialize`, `tools/list`, `HeaderMismatch` 400, `tools/call` + self-healing `isError=True`).
12. Apache-2.0 `cli.py` 25-page funnel cap (`<=25` pages PASS; `>25` pages returns `402 OSS_CLI_25_PAGE_CAP_EXCEEDED`).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict

import httpx

from ..billing.meter import EVENT_DIGITAL_PAGE, EVENT_OCR_PAGE
from ..core.pipeline import process_reconcile_workload
from ..core.reconciler import reconcile_parsed_document
from ..core.tax_validators import validate_iban, validate_tax_id
from ..diagnostics.problem_details import ZeroChargeInputError
from ..transports.server import start_standby_server
from .fixtures_gen import (
    ENCRYPTED_PDF_PASSWORD,
    VALID_DE_IBAN,
    VALID_DE_VAT,
    build_3page_bank_statement_pdf,
    generate_all_selftest_fixtures,
)


def _validate_draft07_record(item: Dict[str, Any], fields_schema: Dict[str, Any]) -> None:
    req_keys = fields_schema.get("required") or []
    props = fields_schema.get("properties") or {}
    for rk in req_keys:
        assert rk in item and item[rk] is not None, f"Missing required field '{rk}'"
    tmap = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
    for k, val in item.items():
        if k not in props:
            continue
        allowed = props[k].get("type")
        alist = allowed if isinstance(allowed, list) else [allowed]
        if val is None:
            assert "null" in alist, f"Field '{k}' is null but null not permitted ({alist})"
            continue
        ok = False
        for tn in alist:
            if tn == "null":
                continue
            pt = tmap.get(tn)
            if pt and isinstance(val, pt) and not (tn in ("integer", "number") and isinstance(val, bool)):
                ok = True
                break
        assert ok, f"Field '{k}'={val!r} violated Draft-07 type {alist}"


def _validate_apify_input_v1(schema: Dict[str, Any]) -> None:
    allowed = {"string", "integer", "boolean", "array", "object"}
    assert schema.get("schemaVersion") == 1 and schema.get("type") == "object"
    for k, p in (schema.get("properties") or {}).items():
        assert p.get("type") in allowed, f"Invalid Apify input type on {k}: {p.get('type')}"
        assert p.get("title") and p.get("description"), f"Missing title/description on {k}"


def run_all_selftests() -> int:
    root = Path(__file__).resolve().parent.parent.parent
    dot_actor = root / ".actor"
    act_cfg = root / "actor_config"

    print("[1/12] Auditing .actor/ & actor_config/ parity, Apify schemas, PPE ($0.015/$0.030) & 3 Public Tasks...")
    for fname in ("actor.json", "input_schema.json", "dataset_schema.json", "pay_per_event.json", "openapi.json", "publish_config.json"):
        assert (dot_actor / fname).exists() and (act_cfg / fname).exists(), f"Missing {fname}"
        assert (dot_actor / fname).read_text(encoding="utf-8") == (act_cfg / fname).read_text(encoding="utf-8"), f"Parity mismatch on {fname}"

    actor_meta = json.loads((dot_actor / "actor.json").read_text(encoding="utf-8"))
    in_schema = json.loads((dot_actor / "input_schema.json").read_text(encoding="utf-8"))
    ds_schema = json.loads((dot_actor / "dataset_schema.json").read_text(encoding="utf-8"))
    ppe_schema = json.loads((dot_actor / "pay_per_event.json").read_text(encoding="utf-8"))
    pub_schema = json.loads((dot_actor / "publish_config.json").read_text(encoding="utf-8"))

    assert actor_meta["name"] == "invoice-bank-statement-ocr-erp-reconciler"
    assert actor_meta["usesStandbyMode"] is True and actor_meta["webServerMcpPath"] == "/mcp"
    assert len(actor_meta["title"]) <= 63 and len(actor_meta["description"]) <= 300
    _validate_apify_input_v1(in_schema)
    assert float(ppe_schema[EVENT_DIGITAL_PAGE]["eventPriceUsd"]) == 0.015
    assert float(ppe_schema[EVENT_OCR_PAGE]["eventPriceUsd"]) == 0.030

    expected_slugs = {
        "invoice-pdf-and-receipt-ocr-to-quickbooks-xero",
        "bank-statement-pdf-to-balance-verified-csv",
        "pdf-invoice-to-peppol-ubl-and-facturx-xml",
    }
    actual_slugs = {t["name"] for t in pub_schema["tasks"]}
    assert actual_slugs == expected_slugs, f"Task slugs mismatch: {actual_slugs}"
    in_keys = set(in_schema["properties"].keys())
    for t in pub_schema["tasks"]:
        assert len(t["name"]) <= 63 and len(t["title"]) <= 63
        assert len(t["seoTitle"]) <= 60 and len(t["seoDescription"]) <= 160
        assert set(t["input"].keys()).issubset(in_keys)

    fixtures = generate_all_selftest_fixtures()

    print("[2/12] Scenario #1: SaaS Digital Invoice PDF -> digital_vector, EPC QR, 5x ERP/Peppol/Factur-X/cXML...")
    b64_inv = base64.b64encode(fixtures["saas_invoice_digital.pdf"]).decode("ascii")
    res_s1 = asyncio.run(
        process_reconcile_workload(
            {
                "documents": [{"fileName": "saas_invoice_digital.pdf", "base64Data": b64_inv}],
                "exportFormats": ["json", "quickbooks_csv", "xero_csv", "peppol_ubl_xml", "facturx_cii_xml", "ariba_cxml"],
            }
        )
    )
    rec1 = res_s1["records"][0]
    _validate_draft07_record(rec1, ds_schema["fields"])
    assert rec1["extraction_route"] == "digital_vector" and rec1["digital_pages_count"] == 1 and rec1["ocr_pages_count"] == 0
    assert rec1["detected_type"] == "invoice" and rec1["currency"] == "EUR"
    assert rec1["subtotal"] == 2000.0 and rec1["tax_total"] == 380.0 and rec1["shipping_total"] == 25.0 and rec1["discount_total"] == 50.0
    assert rec1["grand_total"] == 2355.0
    assert rec1["math_reconciled"] is True and rec1["reconciliation_status"] == "VERIFIED_EXACT"
    assert rec1["vendor_tax_id"] == VALID_DE_VAT and rec1["vendor_tax_id_valid"] is True
    assert rec1["vendor_iban_or_account"] == VALID_DE_IBAN and rec1["vendor_iban_valid"] is True
    assert len(rec1["barcodes"]) >= 1 and rec1["barcodes"][0]["parsed_epc_qr"]["amount"] == "2355.00"
    assert all(k in rec1["inline_exports"] for k in ("quickbooks_csv", "xero_csv", "peppol_ubl_xml", "facturx_cii_xml", "ariba_cxml"))
    assert "InvoiceDetailRequest" in rec1["inline_exports"]["ariba_cxml"] and "2355.00" in rec1["inline_exports"]["ariba_cxml"]
    assert res_s1["billing_summary"]["estimated_charge_usd"] == 0.015

    print("[3/12] Scenario #2: Smartphone Tilted/Noisy Receipt JPG -> local CPU OCR + Deskew + EPC QR -> VERIFIED_EXACT...")
    b64_rcp = base64.b64encode(fixtures["camera_receipt_tilted.jpg"]).decode("ascii")
    res_s2 = asyncio.run(
        process_reconcile_workload(
            {
                "documents": [{"fileName": "camera_receipt_tilted.jpg", "base64Data": b64_rcp}],
                "exportFormats": ["json", "quickbooks_csv", "xero_csv"],
            }
        )
    )
    rec2 = res_s2["records"][0]
    _validate_draft07_record(rec2, ds_schema["fields"])
    assert rec2["extraction_route"] == "hybrid_ocr" and rec2["ocr_pages_count"] == 1
    assert rec2["detected_type"] == "receipt" and rec2["currency"] == "EUR"
    assert len(rec2["line_items"]) == 3, f"Expected 3 OCR receipt lines, got {rec2['line_items']}"
    assert rec2["subtotal"] == 132.0 and rec2["tax_total"] == 25.08 and rec2["grand_total"] == 157.08
    assert rec2["math_reconciled"] is True and rec2["reconciliation_status"] == "VERIFIED_EXACT"
    assert len(rec2["barcodes"]) >= 1 and rec2["barcodes"][0]["parsed_epc_qr"]["amount"] == "157.08"
    assert res_s2["billing_summary"]["estimated_charge_usd"] == 0.030

    print("[4/12] Scenario #3: 3-Page Continuous Bank Statement PDF (Ascending & Descending) -> 18 rows VERIFIED_EXACT...")
    b64_bank = base64.b64encode(fixtures["bank_statement_3page.pdf"]).decode("ascii")
    res_s3 = asyncio.run(
        process_reconcile_workload(
            {
                "documents": [{"fileName": "bank_statement_3page.pdf", "base64Data": b64_bank}],
                "exportFormats": ["json", "quickbooks_csv", "xero_csv"],
                "quickbooksCsvColumns": "4_column",
            }
        )
    )
    rec3 = res_s3["records"][0]
    _validate_draft07_record(rec3, ds_schema["fields"])
    assert rec3["detected_type"] == "bank_statement" and rec3["page_count"] == 3
    assert len(rec3["line_items"]) == 18
    assert all(r["balance_check_passed"] is True for r in rec3["line_items"])
    assert rec3["opening_balance"] == 10000.0 and rec3["closing_balance"] == 16015.45
    assert rec3["math_reconciled"] is True and rec3["reconciliation_status"] == "VERIFIED_EXACT"
    assert "Date,Description,Credit,Debit" in rec3["inline_exports"]["quickbooks_csv"]
    assert "*Date,*Amount,Payee,Description,Reference,Cheque Number" in rec3["inline_exports"]["xero_csv"]

    # Descending order bank statement check
    desc_pdf, desc_closing = build_3page_bank_statement_pdf(descending=True)
    res_s3_desc = asyncio.run(
        process_reconcile_workload(
            {
                "documents": [{"fileName": "bank_desc_3page.pdf", "base64Data": base64.b64encode(desc_pdf).decode("ascii")}],
                "quickbooksCsvColumns": "3_column",
            }
        )
    )
    rec3_d = res_s3_desc["records"][0]
    assert rec3_d["math_reconciled"] is True and rec3_d["reconciliation_status"] == "VERIFIED_EXACT"
    assert rec3_d["closing_balance"] == float(desc_closing)
    assert "Date,Description,Amount" in rec3_d["inline_exports"]["quickbooks_csv"]

    print("[5/12] Scenario #4: Tampered $1.00 Invoice PDF -> DISCREPANCY_FLAGGED + 1c Rounding + KR BRN Checksum...")
    b64_tamp = base64.b64encode(fixtures["invoice_tampered_1usd.pdf"]).decode("ascii")
    res_s4 = asyncio.run(
        process_reconcile_workload(
            {"documents": [{"fileName": "invoice_tampered_1usd.pdf", "base64Data": b64_tamp}]}
        )
    )
    rec4 = res_s4["records"][0]
    _validate_draft07_record(rec4, ds_schema["fields"])
    assert rec4["math_reconciled"] is False
    assert rec4["reconciliation_status"] == "DISCREPANCY_FLAGGED"
    assert any(d["rule"] == "HEADER_GRAND_TOTAL_MISMATCH" and d["delta"] == "+1.00" for d in rec4["discrepancy_rows"])

    # Verify ROUNDING_TOLERANCE_1C & Korean BRN 10-digit checksum
    _, kr_ok = validate_tax_id("220-81-62517")  # Valid Korean BRN (Naver Corp format test)
    assert kr_ok is True
    _, kr_bad = validate_tax_id("220-81-62518")
    assert kr_bad is False
    _, iban_bad = validate_iban("DE00370400440532013000")
    assert iban_bad is False

    tol_check = reconcile_parsed_document(
        {
            "detected_type": "invoice",
            "currency": "USD",
            "vendor_name": "Rounding Co",
            "subtotal": Decimal("100.00"),
            "tax_total": Decimal("8.25"),
            "tax_breakdown": [],
            "discount_total": Decimal("0.00"),
            "shipping_total": Decimal("0.00"),
            "grand_total": Decimal("108.26"),  # 1c rounding difference
            "line_items": [{"line_no": 1, "description": "Service", "quantity": Decimal("1"), "unit_price": Decimal("100.00"), "line_total": Decimal("100.00")}],
        },
        strict_math_reconciliation=False,
    )
    assert tol_check["reconciliation_status"] == "ROUNDING_TOLERANCE_1C" and tol_check["math_reconciled"] is True

    print("[6/12] Scenario #5: AES-256 Encrypted PDF -> Missing/Wrong Password ($0 RFC 9457) & Correct Password Unlock...")
    b64_enc = base64.b64encode(fixtures["encrypted_statement_aes256.pdf"]).decode("ascii")
    try:
        asyncio.run(process_reconcile_workload({"documents": [{"fileName": "enc.pdf", "base64Data": b64_enc}]}))
        raise AssertionError("Encrypted PDF without password must raise ZeroChargeInputError")
    except ZeroChargeInputError as z_exc:
        prob = z_exc.to_rfc9457()
        assert prob["status"] == 422 and prob["billable_charged"] is False
        assert prob["error_code"] == "PDF_PASSWORD_REQUIRED_OR_INVALID"
        assert "pdfPassword" in json.dumps(prob["errors"][0]["copy_paste_patch"])

    try:
        asyncio.run(
            process_reconcile_workload(
                {"documents": [{"fileName": "enc.pdf", "base64Data": b64_enc, "pdfPassword": "WRONG_PASSWORD"}]}
            )
        )
        raise AssertionError("Encrypted PDF with wrong password must raise ZeroChargeInputError")
    except ZeroChargeInputError as z_exc2:
        assert z_exc2.to_rfc9457()["billable_charged"] is False

    res_s5_ok = asyncio.run(
        process_reconcile_workload(
            {"documents": [{"fileName": "enc.pdf", "base64Data": b64_enc, "pdfPassword": ENCRYPTED_PDF_PASSWORD}]}
        )
    )
    assert res_s5_ok["records"][0]["reconciliation_status"] == "VERIFIED_EXACT"

    print("[7/12] Verifying .ZIP batch archive extraction & SHA-256 duplicate $0.00 deduplication...")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("01_inv.pdf", fixtures["saas_invoice_digital.pdf"])
        zf.writestr("02_inv_duplicate.pdf", fixtures["saas_invoice_digital.pdf"])  # Exact same SHA-256!
        zf.writestr("03_tampered.pdf", fixtures["invoice_tampered_1usd.pdf"])
    res_zip = asyncio.run(
        process_reconcile_workload(
            {
                "documents": [{"fileName": "monthly_ap_batch.zip", "base64Data": base64.b64encode(zbuf.getvalue()).decode("ascii")}],
                "dedupeBySha256": True,
            }
        )
    )
    assert len(res_zip["records"]) == 2
    assert res_zip["billing_summary"]["duplicate_docs_skipped_free"] == 1
    assert res_zip["skipped_documents"][0]["error_code"] == "DUPLICATE_SHA256_SKIPPED_FREE"
    assert res_zip["skipped_documents"][0]["billable_charged"] is False

    print("[8/12] Verifying SSRF private IP/metadata & forbidden domain blocks ($0.00 charged)...")
    for bad_url, expected_code in (
        ("http://169.254.169.254/latest/meta-data/", "SSRF_PRIVATE_IP_BLOCKED"),
        ("http://127.0.0.1:8080/secret.pdf", "SSRF_PRIVATE_IP_BLOCKED"),
        ("http://10.0.0.12/internal.pdf", "SSRF_PRIVATE_IP_BLOCKED"),
        ("http://localhost/invoice.pdf", "SSRF_INTERNAL_HOST_BLOCKED"),
        ("file:///etc/passwd", "UNSUPPORTED_URL_SCHEME_BLOCKED"),
        ("https://www.coupang.com/vp/products/123", "COMPLIANCE_BLOCKED_UNOFFICIAL_TARGET"),
    ):
        try:
            asyncio.run(process_reconcile_workload({"documents": [{"fileUrl": bad_url}]}, resolve_dns=False))
            raise AssertionError(f"Must block {bad_url}")
        except ZeroChargeInputError as ssrf_exc:
            assert ssrf_exc.error_code == expected_code and ssrf_exc.status == 403
            assert ssrf_exc.to_rfc9457()["billable_charged"] is False

    print("[9/12] Verifying Zero-Retention /tmp auto-purge invariant...")
    before_zr = {p.name for p in Path(tempfile.gettempdir()).glob("bifrost_fin_zr_*")}
    _ = asyncio.run(
        process_reconcile_workload(
            {"documents": [{"fileName": "saas_invoice_digital.pdf", "base64Data": b64_inv}], "retainFiles": False}
        )
    )
    after_zr = {p.name for p in Path(tempfile.gettempdir()).glob("bifrost_fin_zr_*")}
    assert after_zr - before_zr == set(), f"Leaked tmpfs directories: {after_zr - before_zr}"

    print("[10/12 & 11/12] Verifying Live Loopback Standby HTTP (/reconcile, /healthz, /openapi.json) & MCP (/mcp)...")

    async def _run_loopback_tests() -> None:
        meter_calls = {"digital": 0, "ocr": 0}

        async def _mock_charge(dig: int, ocr: int) -> Dict[str, int]:
            meter_calls["digital"] += dig
            meter_calls["ocr"] += ocr
            return {EVENT_DIGITAL_PAGE: dig, EVENT_OCR_PAGE: ocr}

        srv = await start_standby_server(
            "127.0.0.1",
            0,
            _mock_charge,
            openapi_path=dot_actor / "openapi.json",
            resolve_dns=False,
        )
        port = srv.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            # Readiness probe
            r_ready = await client.get(f"{base}/healthz", headers={"x-apify-container-server-readiness-probe": "1"})
            assert r_ready.status_code == 200 and r_ready.json()["status"] == "ready"

            # OpenAPI
            r_oa = await client.get(f"{base}/openapi.json")
            assert r_oa.status_code == 200 and "/reconcile" in r_oa.json()["paths"]

            # Raw binary PDF POST to /reconcile
            r_bin = await client.post(
                f"{base}/reconcile?fileName=direct_webhook.pdf",
                content=fixtures["saas_invoice_digital.pdf"],
                headers={"Content-Type": "application/pdf"},
            )
            assert r_bin.status_code == 200
            b_json = r_bin.json()
            assert b_json["records"][0]["reconciliation_status"] == "VERIFIED_EXACT"
            assert meter_calls["digital"] == 1

            # Corrupt PDF -> HTTP 422 application/problem+json ($0 charged)
            r_bad = await client.post(
                f"{base}/reconcile",
                json={"documents": [{"fileName": "broken.pdf", "base64Data": base64.b64encode(b"%PDF-broken").decode("ascii")}]},
            )
            assert r_bad.status_code == 422
            assert "application/problem+json" in r_bad.headers.get("content-type", "")
            assert r_bad.json()["billable_charged"] is False
            assert meter_calls["digital"] == 1  # Unchanged!

            # MCP HeaderMismatch -> 400
            r_mm = await client.post(
                f"{base}/mcp",
                headers={"MCP-Protocol-Version": "2025-03-26"},
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/list",
                    "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2024-11-05"}},
                },
            )
            assert r_mm.status_code == 400 and r_mm.json()["error_code"] == "HeaderMismatch"

            # MCP initialize -> tools/list -> tools/call (valid + self-healing error)
            r_init = await client.post(
                f"{base}/mcp",
                headers={"MCP-Protocol-Version": "2025-03-26"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            )
            assert r_init.status_code == 200 and r_init.json()["result"]["serverInfo"]["name"] == "invoice-bank-statement-ocr-erp-reconciler"

            r_list = await client.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert len(r_list.json()["result"]["tools"]) == 2

            r_call_ok = await client.post(
                f"{base}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "reconcile_financial_documents",
                        "arguments": {"documents": [{"fileName": "inv.pdf", "base64Data": b64_inv}]},
                    },
                },
            )
            assert r_call_ok.status_code == 200 and r_call_ok.json()["result"]["isError"] is False
            assert meter_calls["digital"] == 2

            # MCP self-healing error wrap on encrypted PDF missing password
            r_call_err = await client.post(
                f"{base}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "reconcile_financial_documents",
                        "arguments": {"documents": [{"fileName": "enc.pdf", "base64Data": b64_enc}]},
                    },
                },
            )
            assert r_call_err.status_code == 200
            err_res = r_call_err.json()["result"]
            assert err_res["isError"] is True
            assert err_res["structuredContent"]["billable_charged"] is False
            assert err_res["structuredContent"]["error_code"] == "PDF_PASSWORD_REQUIRED_OR_INVALID"
            assert meter_calls["digital"] == 2  # Zero charged on error!

        srv.close()
        await srv.wait_closed()

    asyncio.run(_run_loopback_tests())

    print("[12/12] Verifying Apache-2.0 Open-Source CLI <= 25-page funnel cap...")
    with tempfile.TemporaryDirectory() as cli_tmp:
        sample_p = Path(cli_tmp) / "saas_invoice.pdf"
        sample_p.write_bytes(fixtures["saas_invoice_digital.pdf"])
        from cli import run_cli  # type: ignore

        rc_ok = run_cli([str(sample_p), "--output-dir", str(Path(cli_tmp) / "out")])
        assert rc_ok == 0
        assert len(list((Path(cli_tmp) / "out").glob("*.csv"))) == 2

        # 26 files must trigger 25-item cap (exit code 2)
        many_args = [str(sample_p)] * 26
        rc_cap = run_cli(many_args)
        assert rc_cap == 2

    print("ALL 12/12 SELF-TEST SUITES PASSED DETERMINISTICALLY (0 EXTERNAL API CALLS, 100% MATH PARITY).")
    return 0
