"""FastAPI application and mounted FastMCP server for MainframeMCP."""

from __future__ import annotations

import inspect
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastmcp import FastMCP
from pydantic import BaseModel, Field, ValidationError

from src.config import Settings
from src.parser import ProgramSpec, discover_programs
from src.runtime import CobolRunner, CobolRuntimeError
from src.safety import (
    ApprovalNotFoundError,
    ApprovalStateError,
    PolicyEngine,
    ProgramNotFoundError,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ApprovalDecisionRequest(BaseModel):
    """Operator payload when approving or rejecting a blocked WRITE."""

    decided_by: str = Field(default="human-operator", min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


def _python_param_type(data_type: str) -> type:
    if data_type == "int":
        return int
    if data_type == "decimal":
        return Decimal
    return str


def _make_mcp_tool_fn(spec: ProgramSpec, policy_engine: PolicyEngine):
    """Build a typed callable matching the parsed COBOL program inputs."""
    input_fields = [spec.field_by_name(name) for name in spec.input_fields]
    valid_fields = [f for f in input_fields if f is not None]

    def _tool_fn(**kwargs: Any) -> dict[str, Any]:
        return policy_engine.invoke(spec.name, kwargs, actor="mcp-client")

    params = [
        inspect.Parameter(
            name=f.python_name,
            kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=_python_param_type(f.data_type),
        )
        for f in valid_fields
    ]
    _tool_fn.__name__ = spec.name
    _tool_fn.__qualname__ = spec.name
    _tool_fn.__signature__ = inspect.Signature(parameters=params, return_annotation=dict[str, Any])
    _tool_fn.__annotations__ = {
        **{f.python_name: _python_param_type(f.data_type) for f in valid_fields},
        "return": dict[str, Any],
    }
    mode_note = (
        "READ-ONLY (executes immediately)."
        if spec.classification == "READ"
        else "WRITE (HITL-gated: returns PENDING_APPROVAL and approval_id until a human approves)."
    )
    _tool_fn.__doc__ = f"{spec.description}\n\nClassification: {mode_note}"
    return _tool_fn


def build_mcp_server(
    programs: dict[str, ProgramSpec],
    policy_engine: PolicyEngine,
) -> tuple[FastMCP, list[str]]:
    """Create and populate the FastMCP server with COBOL tools and read-only helpers."""
    mcp = FastMCP("MainframeMCP")
    registered: list[str] = []

    for spec in programs.values():
        tool_fn = _make_mcp_tool_fn(spec, policy_engine)
        annotations = (
            {"readOnlyHint": True, "destructiveHint": False}
            if spec.classification == "READ"
            else {"readOnlyHint": False, "destructiveHint": True}
        )
        mcp.tool(
            name=spec.name,
            description=tool_fn.__doc__ or spec.description,
            annotations=annotations,
        )(tool_fn)
        registered.append(spec.name)

    @mcp.tool(
        name="list_programs",
        description="List available legacy COBOL programs, READ/WRITE classifications, and schemas.",
        annotations={"readOnlyHint": True, "destructiveHint": False},
    )
    def list_programs() -> dict[str, Any]:
        return {
            "programs": [
                {
                    "name": p.name,
                    "classification": p.classification,
                    "description": p.description,
                    "record_length": p.record_length,
                    "input_fields": p.input_fields,
                    "output_fields": p.output_fields,
                    "input_schema": p.input_schema,
                }
                for p in programs.values()
            ]
        }

    @mcp.tool(
        name="get_approval_status",
        description="Check the current status and outcome of a pending or decided write approval.",
        annotations={"readOnlyHint": True, "destructiveHint": False},
    )
    def get_approval_status(approval_id: str) -> dict[str, Any]:
        return policy_engine.get_approval(approval_id)

    registered.extend(["list_programs", "get_approval_status"])
    return mcp, registered


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory enabling isolated Settings for tests and deployment."""
    cfg = settings or Settings()
    programs = discover_programs(
        cfg.cobol_src_dir,
        cfg.copybook_dir,
        cfg.programs_config_path,
    )
    runner = CobolRunner(cfg)
    policy_engine = PolicyEngine(
        db_path=cfg.db_path,
        programs=programs,
        runner=runner,
        data_file=cfg.data_file,
    )
    mcp, mcp_tool_names = build_mcp_server(programs, policy_engine)
    mcp_app = mcp.http_app(path="/")

    app = FastAPI(
        title="MainframeMCP",
        description=(
            "Local-first Python and GnuCOBOL platform exposing legacy COBOL programs "
            "as REST endpoints and MCP tools with HITL governance and immutable audit logging."
        ),
        version="0.1.0",
        lifespan=mcp_app.lifespan,
    )

    app.state.settings = cfg
    app.state.programs = programs
    app.state.runner = runner
    app.state.policy_engine = policy_engine
    app.state.mcp = mcp
    app.state.mcp_tool_names = mcp_tool_names

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health")
    def health() -> dict[str, Any]:
        cobc_path = runner.find_cobc()
        try:
            effective_mode = runner.resolve_mode()
        except CobolRuntimeError:
            effective_mode = "unavailable"
        pending = len(policy_engine.list_approvals(status="PENDING_APPROVAL"))
        return {
            "status": "ok",
            "cobc_available": cobc_path is not None,
            "cobc_path": cobc_path,
            "configured_mode": cfg.execution_mode,
            "execution_mode": effective_mode,
            "programs": sorted(programs.keys()),
            "pending_approvals": pending,
            "mcp_endpoint": "/mcp",
            "mcp_tools": mcp_tool_names,
        }

    @app.get("/api/programs")
    def list_programs_rest() -> dict[str, Any]:
        return {"programs": [spec.to_dict() for spec in programs.values()]}

    @app.get("/api/programs/{program_name}")
    def get_program_rest(program_name: str) -> dict[str, Any]:
        spec = programs.get(program_name.upper())
        if spec is None:
            raise HTTPException(status_code=404, detail=f"Unknown program '{program_name}'")
        return spec.to_dict()

    @app.post("/api/programs/{program_name}")
    def invoke_program_rest(
        program_name: str,
        payload: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        try:
            return policy_engine.invoke(program_name, payload, actor="rest-api")
        except ProgramNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        except CobolRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/approvals")
    def list_approvals_rest(
        status: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return {"approvals": policy_engine.list_approvals(status=status)}

    @app.get("/approvals/{approval_id}")
    def get_approval_rest(approval_id: str) -> dict[str, Any]:
        try:
            return policy_engine.get_approval(approval_id)
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/approve")
    def approve_write_rest(
        approval_id: str,
        decision: ApprovalDecisionRequest = Body(default_factory=ApprovalDecisionRequest),
    ) -> dict[str, Any]:
        try:
            return policy_engine.approve(
                approval_id,
                decided_by=decision.decided_by,
                note=decision.note,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except CobolRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/reject")
    def reject_write_rest(
        approval_id: str,
        decision: ApprovalDecisionRequest = Body(default_factory=ApprovalDecisionRequest),
    ) -> dict[str, Any]:
        try:
            return policy_engine.reject(
                approval_id,
                decided_by=decision.decided_by,
                note=decision.note,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/audit-logs")
    def list_audit_logs_rest(
        tool_name: str | None = Query(default=None),
        event_type: str | None = Query(default=None),
        approval_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = policy_engine.list_audit_logs(
            tool_name=tool_name,
            event_type=event_type,
            approval_id=approval_id,
            limit=limit,
            offset=offset,
        )
        return {"audit_logs": items, "count": len(items)}

    @app.get("/audit-logs/verify")
    def verify_audit_chain_rest() -> dict[str, Any]:
        return policy_engine.verify_audit_chain()

    app.mount("/mcp", mcp_app)
    return app


app = create_app()
