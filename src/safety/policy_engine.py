"""Human-in-the-loop (HITL) policy engine and append-only SQLite audit log.

- READ programs execute immediately and are logged.
- WRITE programs create a PENDING_APPROVAL record, block execution, log
  WRITE_BLOCKED, and return an approval_id until explicitly approved via REST
  or interactive operator CLI.
- SQLite BEFORE UPDATE and BEFORE DELETE triggers enforce append-only
  immutability on `audit_logs`, paired with a SHA-256 hash chain.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.parser.cobol_parser import ProgramSpec
from src.runtime.cobol_runner import CobolRunner, CobolRuntimeError


class ProgramNotFoundError(KeyError):
    """Raised when an unknown COBOL program is requested."""


class ApprovalNotFoundError(KeyError):
    """Raised when an approval_id does not exist."""


class ApprovalStateError(RuntimeError):
    """Raised when an approval action is invalid for the record's current state."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"))


def _compute_entry_hash(
    prev_hash: str,
    event_id: str,
    timestamp: str,
    event_type: str,
    tool_name: str,
    approval_id: str | None,
    inputs_json: str,
    outputs_json: str | None,
    return_code: str | None,
    approval_status: str,
    execution_mode: str | None,
    actor: str,
    error_message: str | None,
) -> str:
    payload = "|".join(
        [
            prev_hash,
            event_id,
            timestamp,
            event_type,
            tool_name,
            approval_id or "",
            inputs_json,
            outputs_json or "",
            return_code or "",
            approval_status,
            execution_mode or "",
            actor,
            error_message or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class PolicyEngine:
    """Governance layer sitting between REST/MCP clients and COBOL execution."""

    GENESIS_HASH = "0" * 64

    def __init__(
        self,
        db_path: Path,
        programs: dict[str, ProgramSpec],
        runner: CobolRunner,
        data_file: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.programs = {k.upper(): v for k, v in programs.items()}
        self.runner = runner
        self.data_file = Path(data_file) if data_file else runner.settings.data_file
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id     TEXT PRIMARY KEY,
                    tool_name       TEXT NOT NULL,
                    classification  TEXT NOT NULL,
                    inputs_json     TEXT NOT NULL,
                    status          TEXT NOT NULL,
                    execution_mode  TEXT,
                    requested_by    TEXT NOT NULL,
                    requested_at    TEXT NOT NULL,
                    decided_by      TEXT,
                    decided_at      TEXT,
                    decision_note   TEXT,
                    outputs_json    TEXT,
                    return_code     TEXT,
                    error_message   TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id        TEXT NOT NULL UNIQUE,
                    timestamp       TEXT NOT NULL,
                    event_type      TEXT NOT NULL,
                    tool_name       TEXT NOT NULL,
                    approval_id     TEXT,
                    inputs_json     TEXT NOT NULL,
                    outputs_json    TEXT,
                    return_code     TEXT,
                    approval_status TEXT NOT NULL,
                    execution_mode  TEXT,
                    actor           TEXT NOT NULL,
                    error_message   TEXT,
                    prev_hash       TEXT NOT NULL,
                    entry_hash      TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
                BEFORE UPDATE ON audit_logs
                BEGIN
                    SELECT RAISE(ABORT, 'audit_logs is append-only and cannot be modified');
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
                BEFORE DELETE ON audit_logs
                BEGIN
                    SELECT RAISE(ABORT, 'audit_logs is append-only and cannot be deleted');
                END;
                """
            )

    def _get_program(self, name: str) -> ProgramSpec:
        spec = self.programs.get(name.upper())
        if spec is None:
            raise ProgramNotFoundError(f"Unknown COBOL program: {name}")
        return spec

    def _append_audit(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        tool_name: str,
        inputs: dict[str, Any],
        approval_status: str,
        actor: str,
        approval_id: str | None = None,
        outputs: dict[str, Any] | None = None,
        return_code: str | None = None,
        execution_mode: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        prev_hash = row["entry_hash"] if row else self.GENESIS_HASH
        event_id = str(uuid.uuid4())
        timestamp = _utc_now()
        inputs_json = _canonical_json(inputs)
        outputs_json = _canonical_json(outputs) if outputs is not None else None
        entry_hash = _compute_entry_hash(
            prev_hash=prev_hash,
            event_id=event_id,
            timestamp=timestamp,
            event_type=event_type,
            tool_name=tool_name,
            approval_id=approval_id,
            inputs_json=inputs_json,
            outputs_json=outputs_json,
            return_code=return_code,
            approval_status=approval_status,
            execution_mode=execution_mode,
            actor=actor,
            error_message=error_message,
        )
        conn.execute(
            """
            INSERT INTO audit_logs (
                event_id, timestamp, event_type, tool_name, approval_id,
                inputs_json, outputs_json, return_code, approval_status,
                execution_mode, actor, error_message, prev_hash, entry_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                timestamp,
                event_type,
                tool_name,
                approval_id,
                inputs_json,
                outputs_json,
                return_code,
                approval_status,
                execution_mode,
                actor,
                error_message,
                prev_hash,
                entry_hash,
            ),
        )
        return {
            "event_id": event_id,
            "timestamp": timestamp,
            "event_type": event_type,
            "entry_hash": entry_hash,
        }

    def _normalize_inputs(self, spec: ProgramSpec, inputs: dict[str, Any]) -> dict[str, Any]:
        validated = spec.input_model.model_validate(inputs)
        dumped = validated.model_dump(by_alias=True)
        normalized: dict[str, Any] = {}
        for k, v in dumped.items():
            if isinstance(v, Decimal):
                fld = spec.field_by_name(k)
                scale = fld.scale if fld else 2
                normalized[k] = str(v.quantize(Decimal(10) ** -scale))
            else:
                normalized[k] = v
        return normalized

    def invoke(
        self,
        program_name: str,
        inputs: dict[str, Any],
        actor: str = "api",
    ) -> dict[str, Any]:
        """Invoke a COBOL program subject to HITL governance and audit logging."""
        spec = self._get_program(program_name)
        normalized_inputs = self._normalize_inputs(spec, inputs)

        if spec.classification == "READ":
            try:
                exec_result = self.runner.invoke(
                    spec, normalized_inputs, data_file=self.data_file
                )
            except Exception as exc:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._append_audit(
                        conn,
                        event_type="EXECUTION_ERROR",
                        tool_name=spec.name,
                        inputs=normalized_inputs,
                        approval_status="NOT_REQUIRED",
                        actor=actor,
                        error_message=str(exc),
                    )
                    conn.execute("COMMIT")
                raise

            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._append_audit(
                    conn,
                    event_type="READ_EXECUTED",
                    tool_name=spec.name,
                    inputs=normalized_inputs,
                    outputs=exec_result.outputs,
                    return_code=exec_result.return_code,
                    approval_status="NOT_REQUIRED",
                    execution_mode=exec_result.execution_mode,
                    actor=actor,
                )
                conn.execute("COMMIT")

            return {
                "status": "EXECUTED",
                "tool_name": spec.name,
                "classification": spec.classification,
                "execution_mode": exec_result.execution_mode,
                "return_code": exec_result.return_code,
                "inputs": normalized_inputs,
                "outputs": exec_result.outputs,
            }

        # WRITE program: block execution and create PENDING_APPROVAL record.
        approval_id = str(uuid.uuid4())
        requested_at = _utc_now()
        inputs_json = _canonical_json(normalized_inputs)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, tool_name, classification, inputs_json,
                    status, requested_by, requested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    spec.name,
                    spec.classification,
                    inputs_json,
                    "PENDING_APPROVAL",
                    actor,
                    requested_at,
                ),
            )
            self._append_audit(
                conn,
                event_type="WRITE_BLOCKED",
                tool_name=spec.name,
                approval_id=approval_id,
                inputs=normalized_inputs,
                approval_status="PENDING_APPROVAL",
                actor=actor,
            )
            conn.execute("COMMIT")

        return {
            "status": "PENDING_APPROVAL",
            "approval_id": approval_id,
            "tool_name": spec.name,
            "classification": spec.classification,
            "requested_at": requested_at,
            "inputs": normalized_inputs,
            "message": (
                f"Execution of mutating COBOL program '{spec.name}' is paused pending "
                f"human approval. Approve via POST /approvals/{approval_id}/approve "
                f"or reject via POST /approvals/{approval_id}/reject."
            ),
        }

    def approve(
        self,
        approval_id: str,
        decided_by: str = "human-operator",
        note: str = "",
    ) -> dict[str, Any]:
        """Atomically approve a pending WRITE and execute the COBOL program."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ApprovalNotFoundError(f"Approval '{approval_id}' not found")
            if row["status"] != "PENDING_APPROVAL":
                conn.execute("ROLLBACK")
                raise ApprovalStateError(
                    f"Approval '{approval_id}' is already in state '{row['status']}'"
                )

            decided_at = _utc_now()
            conn.execute(
                """
                UPDATE approvals
                SET status = 'APPROVED', decided_by = ?, decided_at = ?, decision_note = ?
                WHERE approval_id = ?
                """,
                (decided_by, decided_at, note, approval_id),
            )
            conn.execute("COMMIT")

        spec = self._get_program(row["tool_name"])
        inputs = json.loads(row["inputs_json"])

        try:
            exec_result = self.runner.invoke(spec, inputs, data_file=self.data_file)
        except (CobolRuntimeError, Exception) as exc:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE approvals
                    SET status = 'FAILED', error_message = ?
                    WHERE approval_id = ?
                    """,
                    (str(exc), approval_id),
                )
                self._append_audit(
                    conn,
                    event_type="EXECUTION_ERROR",
                    tool_name=spec.name,
                    approval_id=approval_id,
                    inputs=inputs,
                    approval_status="FAILED",
                    actor=decided_by,
                    error_message=str(exc),
                )
                conn.execute("COMMIT")
            raise

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE approvals
                SET status = 'EXECUTED',
                    execution_mode = ?,
                    outputs_json = ?,
                    return_code = ?
                WHERE approval_id = ?
                """,
                (
                    exec_result.execution_mode,
                    _canonical_json(exec_result.outputs),
                    exec_result.return_code,
                    approval_id,
                ),
            )
            self._append_audit(
                conn,
                event_type="WRITE_APPROVED_EXECUTED",
                tool_name=spec.name,
                approval_id=approval_id,
                inputs=inputs,
                outputs=exec_result.outputs,
                return_code=exec_result.return_code,
                approval_status="EXECUTED",
                execution_mode=exec_result.execution_mode,
                actor=decided_by,
            )
            conn.execute("COMMIT")

        return {
            "approval_id": approval_id,
            "status": "EXECUTED",
            "tool_name": spec.name,
            "execution_mode": exec_result.execution_mode,
            "return_code": exec_result.return_code,
            "decided_by": decided_by,
            "decided_at": decided_at,
            "decision_note": note,
            "inputs": inputs,
            "outputs": exec_result.outputs,
        }

    def reject(
        self,
        approval_id: str,
        decided_by: str = "human-operator",
        note: str = "",
    ) -> dict[str, Any]:
        """Reject a pending WRITE without executing the COBOL program."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ApprovalNotFoundError(f"Approval '{approval_id}' not found")
            if row["status"] != "PENDING_APPROVAL":
                conn.execute("ROLLBACK")
                raise ApprovalStateError(
                    f"Approval '{approval_id}' is already in state '{row['status']}'"
                )

            decided_at = _utc_now()
            inputs = json.loads(row["inputs_json"])
            conn.execute(
                """
                UPDATE approvals
                SET status = 'REJECTED', decided_by = ?, decided_at = ?, decision_note = ?
                WHERE approval_id = ?
                """,
                (decided_by, decided_at, note, approval_id),
            )
            self._append_audit(
                conn,
                event_type="WRITE_REJECTED",
                tool_name=row["tool_name"],
                approval_id=approval_id,
                inputs=inputs,
                approval_status="REJECTED",
                actor=decided_by,
            )
            conn.execute("COMMIT")

        return {
            "approval_id": approval_id,
            "status": "REJECTED",
            "tool_name": row["tool_name"],
            "decided_by": decided_by,
            "decided_at": decided_at,
            "decision_note": note,
            "inputs": inputs,
        }

    def _row_to_approval(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "approval_id": row["approval_id"],
            "tool_name": row["tool_name"],
            "classification": row["classification"],
            "inputs": json.loads(row["inputs_json"]),
            "status": row["status"],
            "execution_mode": row["execution_mode"],
            "requested_by": row["requested_by"],
            "requested_at": row["requested_at"],
            "decided_by": row["decided_by"],
            "decided_at": row["decided_at"],
            "decision_note": row["decision_note"],
            "outputs": json.loads(row["outputs_json"]) if row["outputs_json"] else None,
            "return_code": row["return_code"],
            "error_message": row["error_message"],
        }

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise ApprovalNotFoundError(f"Approval '{approval_id}' not found")
        return self._row_to_approval(row)

    def list_approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE status = ? ORDER BY requested_at DESC",
                    (status.upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approvals ORDER BY requested_at DESC"
                ).fetchall()
        return [self._row_to_approval(r) for r in rows]

    def list_audit_logs(
        self,
        *,
        tool_name: str | None = None,
        event_type: str | None = None,
        approval_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tool_name:
            clauses.append("tool_name = ?")
            params.append(tool_name.upper())
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type.upper())
        if approval_id:
            clauses.append("approval_id = ?")
            params.append(approval_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        return [
            {
                "id": r["id"],
                "event_id": r["event_id"],
                "timestamp": r["timestamp"],
                "event_type": r["event_type"],
                "tool_name": r["tool_name"],
                "approval_id": r["approval_id"],
                "inputs": json.loads(r["inputs_json"]),
                "outputs": json.loads(r["outputs_json"]) if r["outputs_json"] else None,
                "return_code": r["return_code"],
                "approval_status": r["approval_status"],
                "execution_mode": r["execution_mode"],
                "actor": r["actor"],
                "error_message": r["error_message"],
                "prev_hash": r["prev_hash"],
                "entry_hash": r["entry_hash"],
            }
            for r in rows
        ]

    def verify_audit_chain(self) -> dict[str, Any]:
        """Verify the SHA-256 hash chain across all audit_logs rows."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()

        expected_prev = self.GENESIS_HASH
        for r in rows:
            if r["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "entries_checked": len(rows),
                    "broken_at_id": r["id"],
                    "reason": "prev_hash mismatch",
                }
            computed = _compute_entry_hash(
                prev_hash=r["prev_hash"],
                event_id=r["event_id"],
                timestamp=r["timestamp"],
                event_type=r["event_type"],
                tool_name=r["tool_name"],
                approval_id=r["approval_id"],
                inputs_json=r["inputs_json"],
                outputs_json=r["outputs_json"],
                return_code=r["return_code"],
                approval_status=r["approval_status"],
                execution_mode=r["execution_mode"],
                actor=r["actor"],
                error_message=r["error_message"],
            )
            if r["entry_hash"] != computed:
                return {
                    "valid": False,
                    "entries_checked": len(rows),
                    "broken_at_id": r["id"],
                    "reason": "entry_hash mismatch",
                }
            expected_prev = r["entry_hash"]

        return {
            "valid": True,
            "entries_checked": len(rows),
            "broken_at_id": None,
            "reason": None,
        }
