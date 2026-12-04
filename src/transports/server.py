"""Layer 4 — Standby HTTP (`POST /reconcile`) + Streamable MCP (`POST /mcp`) Server.

Implements:
- `<1ms` Apify Standby container readiness probe (`x-apify-container-server-readiness-probe`, `GET /`, `GET /healthz`)
- `GET /openapi.json` serving the OpenAPI 3.0.3 schema
- `POST /reconcile` accepting JSON payloads OR raw binary `application/pdf` / `image/*` / `application/zip`
- `POST /mcp` (Streamable HTTP JSON-RPC 2.0, `MCP-Protocol-Version` header validation against `_meta`,
  and self-healing `CallToolResult(isError=True)` wrapping RFC 9457 `application/problem+json` on input errors)
"""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional

import httpx

from .. import ACTOR_SLUG, PRODUCT_NAME, __version__
from ..billing.meter import EVENT_DIGITAL_PAGE, EVENT_OCR_PAGE, PRICE_DIGITAL_USD, PRICE_OCR_USD
from ..core.pipeline import process_reconcile_workload
from ..diagnostics.problem_details import ZeroChargeInputError

SUPPORTED_MCP_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2026-07-28"}

MCP_TOOLS_SPEC = [
    {
        "name": "reconcile_financial_documents",
        "description": (
            "Extract, OCR, math-verify (Decimal line items, tax checksums, or multi-page bank running balances), "
            "and compile PDF/image invoices, receipts, and bank statements into QuickBooks CSV, Xero CSV, "
            "Peppol BIS 3.0 UBL XML, EU Factur-X CII XML, and SAP Ariba/Coupa cXML."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["documents"],
            "properties": {
                "documents": {
                    "type": "array",
                    "description": "Array of document objects with 'fileUrl' or 'base64Data' + 'fileName', optional 'pdfPassword' and 'documentTypeHint'.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "fileUrl": {"type": "string"},
                            "base64Data": {"type": "string"},
                            "fileName": {"type": "string"},
                            "pdfPassword": {"type": "string"},
                            "documentTypeHint": {
                                "type": "string",
                                "enum": ["auto", "invoice", "receipt", "bank_statement", "purchase_order"],
                                "default": "auto",
                            },
                        },
                    },
                },
                "exportFormats": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["json", "quickbooks_csv", "xero_csv", "peppol_ubl_xml", "facturx_cii_xml", "ariba_cxml"],
                },
                "strictMathReconciliation": {"type": "boolean", "default": True},
                "dedupeBySha256": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "verify_bank_statement_running_balance",
        "description": "Audit a single- or multi-page PDF/scanned bank statement for exact opening-to-closing continuous running balance integrity and export QuickBooks & Xero bank CSVs.",
        "inputSchema": {
            "type": "object",
            "required": ["documents"],
            "properties": {
                "documents": {"type": "array", "items": {"type": "object"}},
                "quickbooksCsvColumns": {"type": "string", "enum": ["4_column", "3_column"], "default": "4_column"},
            },
        },
    },
]


async def _read_http_body(reader: asyncio.StreamReader, headers: Dict[str, str], max_bytes: int = 35 * 1024 * 1024) -> bytes:
    te = headers.get("transfer-encoding", "").lower()
    if "chunked" in te:
        chunks = bytearray()
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=20.0)
            if not line:
                break
            size_hex = line.split(b";", 1)[0].strip()
            chunk_len = int(size_hex, 16)
            if chunk_len == 0:
                await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
                break
            if len(chunks) + chunk_len > max_bytes:
                raise ZeroChargeInputError(
                    error_code="DOCUMENT_EXCEEDS_MAX_SIZE",
                    title="Chunked Request Body Exceeds 35 MB Limit",
                    detail="Uploaded payload exceeds 35 MB.",
                    status=413,
                    slug="payload-too-large",
                )
            data = await asyncio.wait_for(reader.readexactly(chunk_len), timeout=30.0)
            chunks.extend(data)
            await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
        return bytes(chunks)

    content_len = max(0, int(headers.get("content-length") or 0))
    if content_len > max_bytes:
        raise ZeroChargeInputError(
            error_code="DOCUMENT_EXCEEDS_MAX_SIZE",
            title="Request Body Exceeds 35 MB Limit",
            detail=f"Content-Length ({content_len} bytes) exceeds 35 MB.",
            status=413,
            slug="payload-too-large",
        )
    if content_len == 0:
        return b""
    return await asyncio.wait_for(reader.readexactly(content_len), timeout=35.0)


async def start_standby_server(
    host: str,
    port: int,
    charge_pages_cb: Callable[[int, int], Coroutine[Any, Any, Dict[str, int]]],
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    kvs_saver: Optional[Callable[[str, str, str], Coroutine[Any, Any, str]]] = None,
    openapi_path: Optional[Path] = None,
    resolve_dns: bool = True,
) -> asyncio.AbstractServer:
    status_phrases = {
        200: "OK",
        202: "Accepted",
        204: "No Content",
        400: "Bad Request",
        402: "Payment Required",
        403: "Forbidden",
        404: "Not Found",
        413: "Payload Too Large",
        422: "Unprocessable Content",
        500: "Internal Server Error",
    }

    async def _send_response(
        writer: asyncio.StreamWriter,
        status: int,
        payload_bytes: bytes,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        phrase = status_phrases.get(status, "OK")
        hdr_lines = [
            f"HTTP/1.1 {status} {phrase}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(payload_bytes)}",
            "Access-Control-Allow-Origin: *",
            "Access-Control-Allow-Headers: Authorization, Content-Type, X-Apify-Token, MCP-Protocol-Version, Mcp-Session-Id",
            "Access-Control-Allow-Methods: GET, POST, OPTIONS",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for hk, hv in extra_headers.items():
                hdr_lines.append(f"{hk}: {hv}")
        raw_hdr = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8")
        writer.write(raw_hdr + payload_bytes)
        await writer.drain()

    async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        path = "/"
        try:
            try:
                raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            except Exception:
                writer.close()
                return

            lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                writer.close()
                return
            method = req_parts[0].upper()
            parsed_u = urllib.parse.urlparse(req_parts[1])
            path = parsed_u.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parsed_u.query)

            headers: Dict[str, str] = {}
            for hl in lines[1:]:
                if ":" in hl:
                    k, v = hl.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "OPTIONS":
                await _send_response(writer, 204, b"")
                return

            # 1) <1ms Readiness & Health Probe
            if "x-apify-container-server-readiness-probe" in headers or (
                method == "GET" and path in ("/", "/healthz", "/health", "/ready")
            ):
                health_payload = {
                    "status": "ready",
                    "actor": f"bifrost-data/{ACTOR_SLUG}",
                    "product": PRODUCT_NAME,
                    "version": __version__,
                    "standby_mode": True,
                    "zero_retention_default": True,
                    "endpoints": {
                        "reconcile": "POST /reconcile",
                        "mcp": "POST /mcp",
                        "openapi": "GET /openapi.json",
                        "health": "GET /healthz",
                    },
                    "ppe_pricing_usd": {
                        EVENT_DIGITAL_PAGE: float(PRICE_DIGITAL_USD),
                        EVENT_OCR_PAGE: float(PRICE_OCR_USD),
                    },
                }
                await _send_response(writer, 200, json.dumps(health_payload).encode("utf-8"))
                return

            # 2) OpenAPI 3.0 Schema
            if method == "GET" and path == "/openapi.json":
                if openapi_path and openapi_path.exists():
                    await _send_response(writer, 200, openapi_path.read_bytes())
                else:
                    await _send_response(writer, 200, json.dumps({"openapi": "3.0.3", "info": {"title": PRODUCT_NAME, "version": __version__}}).encode("utf-8"))
                return

            body_bytes = await _read_http_body(reader, headers)
            ctype = headers.get("content-type", "").lower()

            # 3) Streamable HTTP MCP Endpoint (`POST /mcp`)
            if path == "/mcp":
                if method == "GET":
                    info = {
                        "protocol": "mcp-streamable-http",
                        "supportedProtocolVersions": sorted(SUPPORTED_MCP_VERSIONS),
                        "server": f"bifrost-data/{ACTOR_SLUG}",
                        "version": __version__,
                    }
                    await _send_response(writer, 200, json.dumps(info).encode("utf-8"))
                    return

                hdr_proto = headers.get("mcp-protocol-version")
                try:
                    rpc = json.loads(body_bytes.decode("utf-8") or "{}")
                except Exception as exc:
                    err_rpc = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Invalid JSON-RPC payload: {exc}"}}
                    await _send_response(writer, 400, json.dumps(err_rpc).encode("utf-8"))
                    return

                rpc_id = rpc.get("id")
                rpc_method = rpc.get("method", "")
                params = rpc.get("params") or {}

                # Validate MCP-Protocol-Version header vs _meta["io.modelcontextprotocol/protocolVersion"] per Blueprint §1.3
                meta_obj = params.get("_meta") if isinstance(params, dict) else None
                meta_proto = meta_obj.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta_obj, dict) else None
                if hdr_proto and meta_proto and hdr_proto != meta_proto:
                    mismatch_problem = {
                        "type": "https://bifrost-spec.pages.dev/problems/mcp-protocol-header-mismatch",
                        "title": "HeaderMismatch: MCP-Protocol-Version Does Not Match _meta",
                        "status": 400,
                        "detail": f"HTTP header MCP-Protocol-Version ('{hdr_proto}') conflicts with _meta protocolVersion ('{meta_proto}'). Zero credits charged.",
                        "billable_charged": False,
                        "error_code": "HeaderMismatch",
                    }
                    await _send_response(writer, 400, json.dumps(mismatch_problem).encode("utf-8"), content_type="application/problem+json; charset=utf-8")
                    return

                if rpc_method == "notifications/initialized" or rpc_id is None:
                    await _send_response(writer, 202, b"")
                    return

                negotiated_ver = hdr_proto if hdr_proto in SUPPORTED_MCP_VERSIONS else "2025-03-26"

                if rpc_method == "ping":
                    res_rpc = {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
                elif rpc_method == "initialize":
                    req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
                    active_ver = req_ver if req_ver in SUPPORTED_MCP_VERSIONS else negotiated_ver
                    res_rpc = {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "protocolVersion": active_ver,
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": ACTOR_SLUG, "title": PRODUCT_NAME, "version": __version__},
                        },
                    }
                elif rpc_method == "tools/list":
                    res_rpc = {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": MCP_TOOLS_SPEC}}
                elif rpc_method == "tools/call":
                    tool_name = params.get("name")
                    tool_args = dict(params.get("arguments") or {})
                    if tool_name == "verify_bank_statement_running_balance":
                        for d in tool_args.get("documents") or []:
                            if isinstance(d, dict):
                                d.setdefault("documentTypeHint", "bank_statement")
                        tool_args.setdefault("exportFormats", ["json", "quickbooks_csv", "xero_csv"])
                    elif tool_name != "reconcile_financial_documents":
                        err_unknown = ZeroChargeInputError(
                            error_code="UNKNOWN_MCP_TOOL",
                            title="Unknown MCP Tool Name",
                            detail=f"Tool '{tool_name}' is not registered on this MCP server.",
                            pointer="/params/name",
                            expected_format="reconcile_financial_documents | verify_bank_statement_running_balance",
                            auto_fix_hint="Call tools/list or invoke 'reconcile_financial_documents'.",
                        )
                        res_rpc = {"jsonrpc": "2.0", "id": rpc_id, "result": err_unknown.to_mcp_tool_error()}
                        await _send_response(writer, 200, json.dumps(res_rpc, ensure_ascii=False).encode("utf-8"), extra_headers={"MCP-Protocol-Version": negotiated_ver})
                        return

                    try:
                        bundle = await process_reconcile_workload(
                            tool_args,
                            http_client=http_client,
                            kvs_store_Saver=kvs_saver,
                            resolve_dns=resolve_dns,
                        )
                        bs = bundle["billing_summary"]
                        charged_info = await charge_pages_cb(bs["digital_pages_charged"], bs["ocr_pages_charged"])
                        bundle["billing_summary"]["charged_events"] = charged_info
                        res_rpc = {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "isError": False,
                                "content": [{"type": "text", "text": json.dumps(bundle, ensure_ascii=False)}],
                            },
                        }
                    except ZeroChargeInputError as z_exc:
                        # Self-healing MCP error wrap (no connection crash, $0.00 charged)
                        res_rpc = {"jsonrpc": "2.0", "id": rpc_id, "result": z_exc.to_mcp_tool_error()}
                else:
                    res_rpc = {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Method not found: {rpc_method}"}}

                await _send_response(
                    writer,
                    200,
                    json.dumps(res_rpc, ensure_ascii=False).encode("utf-8"),
                    extra_headers={"MCP-Protocol-Version": negotiated_ver},
                )
                return

            # 4) Synchronous Webhook Endpoint (`POST /reconcile` or `POST /`)
            if method == "POST" and path in ("/", "/reconcile", "/v1/reconcile"):
                if any(mt in ctype for mt in ("application/pdf", "image/", "application/zip", "application/octet-stream")) or body_bytes.startswith((b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"PK\x03\x04")):
                    fname_q = (query.get("fileName") or query.get("filename") or [None])[0]
                    pwd_q = (query.get("pdfPassword") or [None])[0]
                    hint_q = (query.get("documentTypeHint") or ["auto"])[0]
                    fmts_q = query.get("exportFormats")
                    export_list = fmts_q[0].split(",") if fmts_q else ["json", "quickbooks_csv", "xero_csv", "peppol_ubl_xml", "facturx_cii_xml", "ariba_cxml"]
                    wl_input: Dict[str, Any] = {
                        "documents": [
                            {
                                "base64Data": base64.b64encode(body_bytes).decode("ascii"),
                                "fileName": fname_q or "",
                                "pdfPassword": pwd_q,
                                "documentTypeHint": hint_q,
                            }
                        ],
                        "exportFormats": export_list,
                    }
                else:
                    try:
                        wl_input = json.loads(body_bytes.decode("utf-8") or "{}")
                    except Exception as exc:
                        raise ZeroChargeInputError(
                            error_code="MALFORMED_JSON_BODY",
                            title="Malformed JSON Request Body",
                            detail=f"Request body could not be parsed as UTF-8 JSON ({exc}).",
                            status=400,
                            slug="malformed-json",
                            pointer="/",
                            auto_fix_hint="Send valid application/json with a 'documents' array, or POST raw application/pdf bytes.",
                        ) from exc

                bundle = await process_reconcile_workload(
                    wl_input,
                    http_client=http_client,
                    kvs_store_Saver=kvs_saver,
                    resolve_dns=resolve_dns,
                )
                bs = bundle["billing_summary"]
                charged_info = await charge_pages_cb(bs["digital_pages_charged"], bs["ocr_pages_charged"])
                bundle["billing_summary"]["charged_events"] = charged_info

                resp_obj = {
                    "status": "ok",
                    "engine_version": __version__,
                    **bundle,
                }
                await _send_response(writer, 200, json.dumps(resp_obj, ensure_ascii=False).encode("utf-8"))
                return

            await _send_response(
                writer,
                404,
                json.dumps({"error": "Endpoint not found. Use POST /reconcile, POST /mcp, GET /healthz, or GET /openapi.json"}).encode("utf-8"),
            )

        except ZeroChargeInputError as z_err:
            prob = z_err.to_rfc9457(instance_path=path)
            await _send_response(
                writer,
                z_err.status,
                json.dumps(prob, ensure_ascii=False).encode("utf-8"),
                content_type="application/problem+json; charset=utf-8",
            )
        except Exception as unexpected:
            prob = {
                "type": "https://bifrost-spec.pages.dev/problems/internal-processing-error",
                "title": "Internal Processing Error",
                "status": 500,
                "detail": f"{unexpected}. Zero credits ($0.00) were charged.",
                "instance": path,
                "billable_charged": False,
                "charged_events": 0,
                "error_code": "INTERNAL_PROCESSING_ERROR",
            }
            await _send_response(
                writer,
                500,
                json.dumps(prob, ensure_ascii=False).encode("utf-8"),
                content_type="application/problem+json; charset=utf-8",
            )
        finally:
            try:
                writer.close()
            except Exception:
                pass

    return await asyncio.start_server(_handle_conn, host=host, port=port)
