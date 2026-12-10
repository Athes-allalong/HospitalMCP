"""FastMCP instance, tool-level tier authorization, and usage logging."""

import asyncio
import functools
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from database import get_db
from middleware import current_mcp_user

mcp = FastMCP("hospital-mcp-monetized", streamable_http_path="/")

# Allow importing hospital_mcp from ./hospital-mcp if present
_HOSPITAL_MCP_DIR = Path(__file__).resolve().parent / "hospital-mcp"
if _HOSPITAL_MCP_DIR.exists() and str(_HOSPITAL_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_HOSPITAL_MCP_DIR))


ROLE_PERMISSIONS: dict[str, dict[str, str]] = {
    "public_visitor": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "no",
        "get_patient_history": "no",
        "get_lab_results": "no",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
    "patient": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "own_only",
        "get_patient_history": "own_only",
        "get_lab_results": "own_only",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
    "front_desk": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "allowed",
        "get_patient_history": "no",
        "get_lab_results": "no",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
    "nurse": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "no",
        "get_patient_history": "allowed",
        "get_lab_results": "allowed",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
    "doctor": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "allowed",
        "get_patient_history": "allowed",
        "get_lab_results": "allowed",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
    "billing": {
        "search_doctor": "allowed",
        "check_slot_availability": "no",
        "book_appointment": "no",
        "get_patient_history": "no",
        "get_lab_results": "no",
        "get_department_status": "no",
        "check_insurance_coverage": "allowed",
    },
    "hospital_admin": {
        "search_doctor": "allowed",
        "check_slot_availability": "allowed",
        "book_appointment": "no",
        "get_patient_history": "no",
        "get_lab_results": "no",
        "get_department_status": "allowed",
        "check_insurance_coverage": "allowed",
    },
}


async def authorize_and_charge(
    tool_name: str,
    required_tier: str = "free",
    cost: int = 0,
) -> None:
    """Verify authentication, role permission, and record usage."""
    ctx = current_mcp_user.get()
    if ctx is None:
        raise ToolError("Unauthenticated MCP request.")

    role = getattr(ctx, "role", "patient")
    perm = ROLE_PERMISSIONS.get(role, {}).get(tool_name, "no")
    if perm == "no":
        raise ToolError(f"Role '{role}' is not authorized to call '{tool_name}'.")

    db = get_db()
    await db.usage_logs.insert_one(
        {
            "user_id": ctx.user_id,
            "api_key_id": ctx.api_key_id,
            "endpoint_or_tool": tool_name,
            "timestamp": datetime.now(timezone.utc),
        }
    )


ALLOWED_TOOLS = {
    "search_doctor",
    "check_slot_availability",
    "book_appointment",
    "get_patient_history",
    "get_lab_results",
    "get_department_status",
    "check_insurance_coverage",
}


def _register_hospital_mcp_tools() -> int:
    """Register tools from hospital-mcp/hospital_mcp/tools.py."""
    try:
        from hospital_mcp.db import get_db as get_hospital_db
        from hospital_mcp.identity import resolve_identity
        from hospital_mcp.services.context import Ctx
        from hospital_mcp.tools import REGISTRY, use_ctx
    except Exception:
        return 0

    count = 0
    for spec in REGISTRY.values():
        if spec.name not in ALLOWED_TOOLS:
            continue
        @functools.wraps(spec.fn)
        async def _wrapped(*args, _spec=spec, **kwargs):
            await authorize_and_charge(_spec.name, required_tier="free")
            ctx_user = current_mcp_user.get()
            db = get_hospital_db()
            claims = {
                "sub": f"apikey|{ctx_user.user_id}",
                "email": ctx_user.email,
            }
            staff = await asyncio.to_thread(resolve_identity, db, claims)
            h_ctx = Ctx(db, staff, request_id=str(ctx_user.api_key_id))
            with use_ctx(h_ctx):
                return await asyncio.to_thread(_spec.fn, *args, **kwargs)

        mcp.tool(name=spec.name, description=spec.description)(_wrapped)
        count += 1
    return count


_register_hospital_mcp_tools()
