"""Main Entrypoint for `bifrost-data/invoice-bank-statement-ocr-erp-reconciler` (v1.0.0).

Modes:
1. `--selftest`: Runs deterministic 100% offline verification across all 5 binary document scenarios + HTTP/MCP loopback.
2. `STANDBY`: Starts synchronous `POST /reconcile` + `POST /mcp` server on `ACTOR_WEB_SERVER_PORT` (default 8080).
3. `BATCH`: Processes `Actor.get_input()`, writes CSV/XML files to Apify Key-Value Store, pushes verified records
   to default Dataset, and executes 2-tier `Push-Verified-Then-Charge` PPE billing (`page-reconciled-digital` & `page-reconciled-ocr`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict

import httpx

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
    __package__ = "src"

from . import ACTOR_SLUG, __version__
from .billing.meter import (
    EVENT_DIGITAL_PAGE,
    EVENT_OCR_PAGE,
    PRICE_DIGITAL_USD,
    PRICE_OCR_USD,
    can_afford_document_pages,
)
from .core.pipeline import process_reconcile_workload
from .diagnostics.problem_details import ZeroChargeInputError
from .transports.server import start_standby_server


def _locate_openapi_json() -> Path:
    root = Path(__file__).resolve().parent.parent
    for sub in (".actor", "actor_config"):
        cand = root / sub / "openapi.json"
        if cand.exists():
            return cand
    return root / ".actor" / "openapi.json"


async def run_apify_actor() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        meta_origin = str(os.environ.get("APIFY_META_ORIGIN") or getattr(Actor.configuration, "meta_origin", "") or "").upper()
        standby_flag = os.environ.get("ACTOR_STANDBY_MODE", "").lower() in ("true", "1")
        is_at_home = os.environ.get("APIFY_IS_AT_HOME") == "1"
        max_budget_raw = os.environ.get("ACTOR_MAX_TOTAL_CHARGE_USD")

        kvs = await Actor.open_key_value_store()

        async def _save_to_kvs(key: str, text_body: str, content_type: str) -> str:
            await Actor.set_value(key, text_body, content_type=content_type)
            pub_url = kvs.get_public_url(key) if hasattr(kvs, "get_public_url") else None
            if asyncio.iscoroutine(pub_url):
                pub_url = await pub_url
            if pub_url:
                return str(pub_url)
            kvs_id = os.environ.get("ACTOR_DEFAULT_KEY_VALUE_STORE_ID") or os.environ.get("APIFY_DEFAULT_KEY_VALUE_STORE_ID") or "default"
            return f"https://api.apify.com/v2/key-value-stores/{kvs_id}/records/{key}"

        if meta_origin == "STANDBY" or standby_flag:
            port = int(
                os.environ.get("ACTOR_WEB_SERVER_PORT")
                or os.environ.get("APIFY_CONTAINER_PORT")
                or getattr(Actor.configuration, "web_server_port", 8080)
                or 8080
            )

            async def _charge_standby_pages(dig_pages: int, ocr_pages: int) -> Dict[str, int]:
                charged = {EVENT_DIGITAL_PAGE: 0, EVENT_OCR_PAGE: 0}
                if not is_at_home:
                    return charged
                if dig_pages > 0:
                    try:
                        await Actor.charge(event_name=EVENT_DIGITAL_PAGE, count=dig_pages)
                        charged[EVENT_DIGITAL_PAGE] = dig_pages
                    except Exception as exc:
                        Actor.log.info(f"Standby digital page charge note: {exc}")
                if ocr_pages > 0:
                    try:
                        await Actor.charge(event_name=EVENT_OCR_PAGE, count=ocr_pages)
                        charged[EVENT_OCR_PAGE] = ocr_pages
                    except Exception as exc:
                        Actor.log.info(f"Standby OCR page charge note: {exc}")
                return charged

            async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, trust_env=False) as http_client:
                srv = await start_standby_server(
                    "0.0.0.0",
                    port,
                    _charge_standby_pages,
                    http_client=http_client,
                    kvs_saver=_save_to_kvs,
                    openapi_path=_locate_openapi_json(),
                )
                Actor.log.info(f"{ACTOR_SLUG} v{__version__} Standby HTTP + MCP server listening on 0.0.0.0:{port}")
                async with srv:
                    await srv.serve_forever()
            return

        # BATCH Mode
        inp = await Actor.get_input() or {}
        if not inp.get("documents"):
            # Load default sample document from .actor/input_schema.json when invoked with empty input
            root = Path(__file__).resolve().parent.parent
            for sub in (".actor", "actor_config"):
                in_p = root / sub / "input_schema.json"
                if in_p.exists():
                    schema_obj = json.loads(in_p.read_text(encoding="utf-8"))
                    def_docs = ((schema_obj.get("properties") or {}).get("documents") or {}).get("default")
                    if def_docs:
                        inp["documents"] = def_docs
                        break

        try:
            async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, trust_env=False) as http_client:
                bundle = await process_reconcile_workload(
                    inp,
                    http_client=http_client,
                    kvs_store_Saver=_save_to_kvs,
                )
        except ZeroChargeInputError as z_err:
            prob = z_err.to_rfc9457(instance_path="/batch-run")
            await Actor.set_value("PROBLEM_DETAILS_RFC9457", prob)
            await Actor.fail(status_message=f"[{z_err.error_code}] {z_err.detail} ($0.00 charged)")
            return

        spent_usd = Decimal("0.000")
        emitted_docs = 0
        charged_digital = 0
        charged_ocr = 0

        for rec in bundle["records"]:
            d_cnt = int(rec.get("digital_pages_count") or 0)
            o_cnt = int(rec.get("ocr_pages_count") or 0)
            if not can_afford_document_pages(spent_usd, d_cnt, o_cnt, max_budget_raw):
                Actor.log.info("Stopping batch emission cleanly at ACTOR_MAX_TOTAL_CHARGE_USD budget cap.")
                break

            # Push-Verified-Then-Charge: push to Dataset FIRST, charge ONLY after push succeeds
            await Actor.push_data(rec)
            emitted_docs += 1
            spent_usd += (Decimal(d_cnt) * PRICE_DIGITAL_USD) + (Decimal(o_cnt) * PRICE_OCR_USD)

            if is_at_home:
                if d_cnt > 0:
                    try:
                        res_d = await Actor.charge(event_name=EVENT_DIGITAL_PAGE, count=d_cnt)
                        charged_digital += d_cnt
                        if getattr(res_d, "event_charge_limit_reached", False):
                            break
                    except Exception as exc:
                        Actor.log.info(f"PPE digital charge note: {exc}")
                if o_cnt > 0:
                    try:
                        res_o = await Actor.charge(event_name=EVENT_OCR_PAGE, count=o_cnt)
                        charged_ocr += o_cnt
                        if getattr(res_o, "event_charge_limit_reached", False):
                            break
                    except Exception as exc:
                        Actor.log.info(f"PPE OCR charge note: {exc}")

        run_summary = {
            "engine_version": __version__,
            "emitted_documents": emitted_docs,
            "charged_digital_pages": charged_digital,
            "charged_ocr_pages": charged_ocr,
            "skipped_free_documents": len(bundle["skipped_documents"]),
            "zero_retention_enforced": bundle["zero_retention_enforced"],
        }
        await Actor.set_value("RUN_METRICS", run_summary)
        if bundle["skipped_documents"]:
            await Actor.set_value("SKIPPED_DOCUMENTS_DIAGNOSTICS", bundle["skipped_documents"])

        await Actor.exit(
            status_message=(
                f"v{__version__}: Reconciled {emitted_docs} document(s) "
                f"({charged_digital} digital pages, {charged_ocr} OCR pages; "
                f"{len(bundle['skipped_documents'])} skipped at $0.00)."
            )
        )


def main() -> None:
    if "--selftest" in sys.argv:
        from .selftest.runner import run_all_selftests

        sys.exit(run_all_selftests())
    asyncio.run(run_apify_actor())


if __name__ == "__main__":
    main()
