"""RFC 9457 Problem Details (`application/problem+json`) & Zero-Charge Error Guard.

Guarantees 100% Zero-CS self-service remediation:
- Every rejected/invalid/encrypted/unsupported input sets `billable_charged: false` ($0.00).
- Provides machine-actionable `pointer`, `auto_fix_hint`, and `copy_paste_patch` so Make, n8n,
  and MCP LLM agents self-correct on the next turn without human support tickets.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

PROBLEM_BASE_URI = "https://bifrost-spec.pages.dev/problems"


@dataclass
class ProblemFieldError:
    pointer: str
    rule: str
    actual_sample: Optional[str]
    expected_format: str
    auto_fix_hint: str
    copy_paste_patch: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pointer": self.pointer,
            "rule": self.rule,
            "actual_sample": self.actual_sample,
            "expected_format": self.expected_format,
            "auto_fix_hint": self.auto_fix_hint,
            "copy_paste_patch": self.copy_paste_patch,
        }


class ZeroChargeInputError(ValueError):
    """Deterministic validation / ingest failure that MUST NEVER trigger PPE billing."""

    def __init__(
        self,
        *,
        error_code: str,
        title: str,
        detail: str,
        status: int = 422,
        slug: str = "document-validation-failed",
        pointer: str = "/documents/0",
        rule: Optional[str] = None,
        actual_sample: Optional[str] = None,
        expected_format: str = "Valid PDF, PNG, JPG, WebP, TIFF, or ZIP document payload",
        auto_fix_hint: str = "Verify document payload encoding, file extension, or password and retry.",
        copy_paste_patch: Optional[Dict[str, Any]] = None,
        extra_errors: Optional[List[ProblemFieldError]] = None,
    ) -> None:
        super().__init__(f"{error_code}: {detail}")
        self.error_code = error_code
        self.title = title
        self.detail = detail
        self.status = status
        self.slug = slug
        primary_err = ProblemFieldError(
            pointer=pointer,
            rule=rule or error_code,
            actual_sample=actual_sample,
            expected_format=expected_format,
            auto_fix_hint=auto_fix_hint,
            copy_paste_patch=copy_paste_patch or {},
        )
        self.errors: List[ProblemFieldError] = [primary_err] + list(extra_errors or [])

    def to_rfc9457(self, instance_path: str = "/reconcile", request_id: Optional[str] = None) -> Dict[str, Any]:
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        return {
            "type": f"{PROBLEM_BASE_URI}/{self.slug}",
            "title": self.title,
            "status": self.status,
            "detail": f"{self.detail} Zero credits ($0.00) were charged.",
            "instance": f"{instance_path}#{req_id}",
            "billable_charged": False,
            "charged_events": 0,
            "error_code": self.error_code,
            "errors": [e.to_dict() for e in self.errors],
        }

    def to_mcp_tool_error(self, instance_path: str = "/mcp", request_id: Optional[str] = None) -> Dict[str, Any]:
        """Wraps RFC 9457 payload inside MCP CallToolResult(isError=True) for agent self-healing."""
        import json

        problem = self.to_rfc9457(instance_path=instance_path, request_id=request_id)
        return {
            "isError": True,
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(problem, ensure_ascii=False),
                }
            ],
            "structuredContent": problem,
        }
