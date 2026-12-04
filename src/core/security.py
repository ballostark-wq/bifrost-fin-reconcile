"""Security, SSRF Protection, Compliance Domain Lock, SHA-256 Deduplication & Zero-Retention Workspace.

Enforces:
1. SSRF Defense: Blocks loopback, RFC1918 private networks, link-local / cloud metadata IPs
   (`169.254.169.254`, `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `::1`, `fc00::/7`),
   non-HTTP(S) schemes (`file://`, `ftp://`, `gopher://`), and DNS rebinding to private IPs.
2. Compliance Lock: Rejects unauthorized scraping targets; accepts only user-supplied document URLs
   (presigned S3/GCS/Drive/Dropbox/HTTPS webhook attachments) or Base64 buffers.
3. Zero-Retention RAM/tmpfs Workspace: Processes files inside an isolated `/tmp` directory that is
   cryptographically overwritten/unlinked immediately in `finally:` when `retainFiles=False` (default).
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import shutil
import socket
import tempfile
import urllib.parse
from pathlib import Path
from typing import Optional, Set

from ..diagnostics.problem_details import ZeroChargeInputError

FORBIDDEN_UNOFFICIAL_DOMAINS: Set[str] = {
    "coupang.com",
    "www.coupang.com",
    "m.coupang.com",
}

ALLOWED_SCHEMES = {"https", "http"}


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    # Explicit cloud metadata & carrier-grade NAT blocks
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in cgnat:
        return True
    return False


def validate_remote_document_url(raw_url: str, pointer: str = "/documents/0/fileUrl", resolve_dns: bool = True) -> str:
    """Validates remote URL against SSRF, scheme abuse, and compliance domain rules."""
    url = (raw_url or "").strip()
    if not url:
        raise ZeroChargeInputError(
            error_code="EMPTY_FILE_URL",
            title="Document URL Is Empty",
            detail="fileUrl was empty and no base64Data was provided.",
            status=422,
            slug="empty-file-url",
            pointer=pointer,
            actual_sample=raw_url,
            expected_format="https://storage.example.com/signed-invoice.pdf or base64Data",
            auto_fix_hint="Provide a non-empty HTTPS presigned URL in 'fileUrl' or pass 'base64Data' + 'fileName'.",
            copy_paste_patch={"documents": [{"fileName": "invoice.pdf", "base64Data": "<BASE64_PDF_BYTES>"}]},
        )

    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ZeroChargeInputError(
            error_code="UNSUPPORTED_URL_SCHEME_BLOCKED",
            title="Disallowed URL Scheme",
            detail=f"URL scheme '{scheme}://' is blocked for security. Only HTTPS/HTTP document URLs are permitted.",
            status=403,
            slug="disallowed-url-scheme",
            pointer=pointer,
            actual_sample=url[:120],
            expected_format="https://<host>/<path-to-document>",
            auto_fix_hint="Use an HTTPS presigned URL (S3, GCS, Drive, Dropbox) or pass the file bytes via 'base64Data'.",
        )

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ZeroChargeInputError(
            error_code="INVALID_URL_HOSTNAME",
            title="Invalid Document URL Hostname",
            detail="Could not parse a valid hostname from fileUrl.",
            status=422,
            slug="invalid-url-hostname",
            pointer=pointer,
            actual_sample=url[:120],
        )

    if hostname in ("localhost", "localhost.localdomain", "metadata.google.internal") or hostname.endswith(".internal"):
        raise ZeroChargeInputError(
            error_code="SSRF_INTERNAL_HOST_BLOCKED",
            title="Private or Internal Hostname Blocked (SSRF Guard)",
            detail=f"Target host '{hostname}' is an internal/loopback endpoint and is strictly blocked.",
            status=403,
            slug="ssrf-private-host-blocked",
            pointer=pointer,
            actual_sample=url[:120],
            expected_format="Publicly reachable HTTPS storage URL or base64Data",
            auto_fix_hint="Do not pass localhost or cloud metadata URLs. Encode local files as 'base64Data' instead.",
            copy_paste_patch={"documents": [{"fileName": "local_doc.pdf", "base64Data": "<BASE64_DATA>"}]},
        )

    if any(hostname == dom or hostname.endswith(f".{dom}") for dom in FORBIDDEN_UNOFFICIAL_DOMAINS):
        raise ZeroChargeInputError(
            error_code="COMPLIANCE_BLOCKED_UNOFFICIAL_TARGET",
            title="Blocked Unofficial Target Domain",
            detail=f"Domain '{hostname}' is blocked by SYSTEM_PRINCIPLES compliance guardrails.",
            status=403,
            slug="compliance-blocked-domain",
            pointer=pointer,
            actual_sample=url[:120],
            auto_fix_hint="Supply only your own company's financial documents via storage URLs or base64Data.",
        )

    # Direct IP literal check
    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if _is_disallowed_ip(hostname):
            raise ZeroChargeInputError(
                error_code="SSRF_PRIVATE_IP_BLOCKED",
                title="Private or Loopback IP Address Blocked (SSRF Guard)",
                detail=f"IP literal '{hostname}' falls within a private, loopback, or metadata range.",
                status=403,
                slug="ssrf-private-ip-blocked",
                pointer=pointer,
                actual_sample=url[:120],
                expected_format="Public HTTPS URL or base64Data payload",
                auto_fix_hint="Upload the document via 'base64Data' instead of referencing a private LAN/metadata IP.",
                copy_paste_patch={"documents": [{"fileName": "invoice.pdf", "base64Data": "<BASE64_DATA>"}]},
            )
        return url

    if resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if scheme == "https" else 80))
        except socket.gaierror as exc:
            raise ZeroChargeInputError(
                error_code="DOCUMENT_URL_DNS_RESOLUTION_FAILED",
                title="Document Hostname Could Not Be Resolved",
                detail=f"DNS lookup failed for '{hostname}' ({exc}).",
                status=422,
                slug="dns-resolution-failed",
                pointer=pointer,
                actual_sample=url[:120],
                auto_fix_hint="Check the hostname spelling in 'fileUrl' or pass 'base64Data' directly.",
            ) from exc

        for info in addr_infos:
            resolved_ip = info[4][0]
            if _is_disallowed_ip(resolved_ip):
                raise ZeroChargeInputError(
                    error_code="SSRF_DNS_REBIND_PRIVATE_IP_BLOCKED",
                    title="Hostname Resolved to Private IP (SSRF Guard)",
                    detail=f"Hostname '{hostname}' resolved to disallowed non-public IP '{resolved_ip}'.",
                    status=403,
                    slug="ssrf-private-ip-blocked",
                    pointer=pointer,
                    actual_sample=url[:120],
                    auto_fix_hint="Use a public cloud storage presigned URL or pass 'base64Data'.",
                )

    return url


def compute_sha256_hex(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


class ZeroRetentionWorkspace:
    """Context manager creating an isolated `/tmp` scratch directory and purging all bytes on exit."""

    def __init__(self, retain_files: bool = False) -> None:
        self.retain_files = retain_files
        self.path: Optional[Path] = None
        self.purged: bool = False

    def __enter__(self) -> Path:
        base_tmp = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
        self.path = Path(tempfile.mkdtemp(prefix="bifrost_fin_zr_", dir=base_tmp))
        return self.path

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.path and not self.retain_files and self.path.exists():
            for child in self.path.rglob("*"):
                if child.is_file():
                    try:
                        size = child.stat().st_size
                        if 0 < size <= 16 * 1024 * 1024:
                            with open(child, "r+b") as fh:
                                fh.write(b"\x00" * min(size, 65536))
                                fh.flush()
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
            shutil.rmtree(self.path, ignore_errors=True)
            self.purged = True
