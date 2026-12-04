#!/usr/bin/env python3
"""Apache-2.0 Open-Source Local CLI — `bifrost-fin-reconcile` (Track B Marketing Funnel).

Validates and reconciles up to 25 local pages per invocation (100% offline, $0 API cost):
- Invoices, receipts, and bank statements (PDF, PNG, JPG, WebP, TIFF)
- Outputs deterministic Decimal math audit + QuickBooks CSV, Xero CSV, Peppol UBL 2.1 XML, Factur-X CII XML, or Ariba cXML.
- Workloads exceeding 25 pages, remote S3/webhook URLs, or persistent MCP hosting automatically print
  a one-click upgrade link to the Hosted Standby Server Actor (`bifrost-data/invoice-bank-statement-ocr-erp-reconciler`).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from src.core.pipeline import process_reconcile_workload
from src.diagnostics.problem_details import ZeroChargeInputError

MAX_OSS_PAGES_PER_RUN = 25
HOSTED_ACTOR_URL = "https://apify.com/bifrost-data/invoice-bank-statement-ocr-erp-reconciler"


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bifrost-fin-reconcile",
        description=(
            "Open-Source Invoice, Receipt & Bank Statement OCR + Deterministic Double-Entry Math Reconciler "
            f"(Local CLI cap: <= {MAX_OSS_PAGES_PER_RUN} pages/run. Hosted Standby API & MCP: {HOSTED_ACTOR_URL})"
        ),
    )
    p.add_argument("files", nargs="*", help="Local PDF or image file paths (max 25 pages total per CLI run).")
    p.add_argument("--password", default=None, help="Optional PDF decryption password for encrypted bank statements.")
    p.add_argument(
        "--type-hint",
        default="auto",
        choices=["auto", "invoice", "receipt", "bank_statement", "purchase_order"],
        help="Optional document type hint.",
    )
    p.add_argument(
        "--formats",
        default="json,quickbooks_csv,xero_csv",
        help="Comma-separated export formats: json,quickbooks_csv,xero_csv,peppol_ubl_xml,facturx_cii_xml,ariba_cxml",
    )
    p.add_argument("--output-dir", default=None, help="Optional local folder to write exported CSV/XML files.")
    p.add_argument("--selftest", action="store_true", help="Run full offline 5-document + HTTP/MCP selftest suite.")
    return p


def run_cli(argv: List[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.selftest:
        from src.selftest.runner import run_all_selftests

        return run_all_selftests()

    if not args.files:
        build_arg_parser().print_help()
        return 1

    if len(args.files) > MAX_OSS_PAGES_PER_RUN:
        prob = ZeroChargeInputError(
            error_code="OSS_CLI_25_DOCUMENT_CAP_EXCEEDED",
            title="Open-Source Local CLI 25-Item Limit Reached",
            detail=f"Local CLI supports up to {MAX_OSS_PAGES_PER_RUN} files/pages per run (got {len(args.files)} files).",
            status=402,
            slug="oss-cli-cap-exceeded",
            auto_fix_hint=f"Use the Hosted Standby HTTP & MCP Server for unlimited batch webhooks: {HOSTED_ACTOR_URL}",
        ).to_rfc9457(instance_path="cli://local")
        print(json.dumps(prob, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    docs_payload: List[Dict[str, Any]] = []
    for fp in args.files:
        path = Path(fp)
        if not path.exists() or not path.is_file():
            print(json.dumps({"error_code": "FILE_NOT_FOUND", "file": fp}, indent=2), file=sys.stderr)
            return 2
        docs_payload.append(
            {
                "fileName": path.name,
                "base64Data": base64.b64encode(path.read_bytes()).decode("ascii"),
                "pdfPassword": args.password,
                "documentTypeHint": args.type_hint,
            }
        )

    fmt_list = [f.strip().lower() for f in args.formats.split(",") if f.strip()]
    try:
        bundle = asyncio.run(
            process_reconcile_workload(
                {
                    "documents": docs_payload,
                    "exportFormats": fmt_list,
                    "strictMathReconciliation": True,
                    "includeInlineExports": True,
                },
                max_pages_cap=MAX_OSS_PAGES_PER_RUN,
            )
        )
    except ZeroChargeInputError as exc:
        print(json.dumps(exc.to_rfc9457(instance_path="cli://local"), indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    if args.output_dir:
        out_p = Path(args.output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        ext_map = {
            "quickbooks_csv": "quickbooks.csv",
            "xero_csv": "xero.csv",
            "peppol_ubl_xml": "peppol_ubl.xml",
            "facturx_cii_xml": "facturx_cii.xml",
            "ariba_cxml": "ariba.cxml.xml",
        }
        for rec in bundle["records"]:
            for k, body in (rec.get("inline_exports") or {}).items():
                if k in ext_map:
                    (out_p / f"{rec['document_id']}_{ext_map[k]}").write_text(body, encoding="utf-8")

    print(json.dumps(bundle, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run_cli())
