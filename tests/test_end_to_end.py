"""End-to-end tests for MainframeMCP."""

from __future__ import annotations

import shutil
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import REPO_ROOT, Settings
from src.parser import discover_programs, parse_cobol_program, parse_copybook
from src.runtime import CobolRunner, pack_record, unpack_record
from src.server.app import create_app


SEED_ACCOUNTS = (
    "10234     Alice Johnson                 00002500000A00"
    "10999     Bob Martinez                  00001000000A00"
    "10500     Carol Chen                    00000500000F00"
).encode("ascii")


def _make_isolated_app(tmp_path: Path, execution_mode: str = "auto"):
    data_file = tmp_path / "accounts.dat"
    data_file.write_bytes(SEED_ACCOUNTS)
    db_path = tmp_path / "test_mainframe.db"
    settings = Settings(
        data_file=data_file,
        db_path=db_path,
        execution_mode=execution_mode,
    )
    app = create_app(settings=settings)
    return app, data_file, db_path


def test_copybook_and_linkage_parsing():
    copybook_path = REPO_ROOT / "cobol" / "copybooks" / "ACCTREC.cpy"
    record_name, fields, total_bytes = parse_copybook(copybook_path)

    assert record_name == "ACCOUNT-RECORD"
    assert total_bytes == 54
    assert [(f.name, f.pic, f.byte_offset, f.byte_length) for f in fields] == [
        ("ACCT-ID", "X(10)", 0, 10),
        ("ACCT-HOLDER-NAME", "X(30)", 10, 30),
        ("ACCT-BALANCE", "S9(9)V99", 40, 11),
        ("ACCT-STATUS", "X(1)", 51, 1),
        ("ACCT-RETURN-CODE", "9(2)", 52, 2),
    ]

    programs = discover_programs(
        REPO_ROOT / "cobol" / "src",
        REPO_ROOT / "cobol" / "copybooks",
        REPO_ROOT / "config" / "programs.json",
    )
    assert set(programs.keys()) == {"ACCTBAL", "FUNDXFER"}

    acctbal = programs["ACCTBAL"]
    assert acctbal.classification == "READ"
    assert acctbal.auto_classification == "READ"
    assert acctbal.record_length == 54
    assert "ACCTREC.cpy" in acctbal.copybooks_used
    assert "properties" in acctbal.input_schema
    assert "properties" in acctbal.output_schema

    fundxfer = programs["FUNDXFER"]
    assert fundxfer.classification == "WRITE"
    assert fundxfer.auto_classification == "WRITE"
    assert fundxfer.record_length == 95
    assert any("I-O" in r or "REWRITE" in r for r in fundxfer.classification_reasons)
    assert [(f.name, f.byte_offset, f.byte_length) for f in fundxfer.fields] == [
        ("SRC-ACCT-ID", 0, 10),
        ("DST-ACCT-ID", 10, 10),
        ("XFER-AMOUNT", 20, 11),
        ("SRC-NEW-BALANCE", 31, 11),
        ("DST-NEW-BALANCE", 42, 11),
        ("XFER-RETURN-CODE", 53, 2),
        ("XFER-MESSAGE", 55, 40),
    ]

    # Verify Pydantic v2 validation accepts both COBOL alias and snake_case.
    m1 = acctbal.input_model.model_validate({"ACCT-ID": "10234"})
    m2 = acctbal.input_model.model_validate({"acct_id": "10234"})
    assert m1.model_dump(by_alias=True) == m2.model_dump(by_alias=True) == {"ACCT-ID": "10234"}

    # Verify classification override works via config.
    overridden = parse_cobol_program(
        REPO_ROOT / "cobol" / "src" / "ACCTBAL.cbl",
        REPO_ROOT / "cobol" / "copybooks",
        config_override={"classification_override": "WRITE"},
    )
    assert overridden.auto_classification == "READ"
    assert overridden.classification == "WRITE"
    assert overridden.classification_overridden is True


def test_fixed_width_pack_unpack_roundtrip():
    programs = discover_programs(
        REPO_ROOT / "cobol" / "src",
        REPO_ROOT / "cobol" / "copybooks",
        REPO_ROOT / "config" / "programs.json",
    )
    acctbal = programs["ACCTBAL"]

    # Positive balance
    raw_pos = pack_record(
        {
            "ACCT-ID": "10234",
            "ACCT-HOLDER-NAME": "Alice Johnson",
            "ACCT-BALANCE": Decimal("25000.00"),
            "ACCT-STATUS": "A",
            "ACCT-RETURN-CODE": 0,
        },
        acctbal,
    )
    assert len(raw_pos) == 54
    out_pos = unpack_record(raw_pos, acctbal)
    assert out_pos["ACCT-ID"] == "10234"
    assert out_pos["ACCT-HOLDER-NAME"] == "Alice Johnson"
    assert out_pos["ACCT-BALANCE"] == Decimal("25000.00")
    assert out_pos["ACCT-STATUS"] == "A"
    assert out_pos["ACCT-RETURN-CODE"] == 0

    # Negative balance (-fsign=ASCII trailing overpunch)
    raw_neg = pack_record(
        {
            "ACCT-ID": "10999",
            "ACCT-HOLDER-NAME": "Overdrawn User",
            "ACCT-BALANCE": Decimal("-123.45"),
            "ACCT-STATUS": "A",
            "ACCT-RETURN-CODE": 0,
        },
        acctbal,
    )
    assert len(raw_neg) == 54
    out_neg = unpack_record(raw_neg, acctbal)
    assert out_neg["ACCT-BALANCE"] == Decimal("-123.45")


def test_acctbal_immediate_read_and_audit(tmp_path: Path):
    app, _, _ = _make_isolated_app(tmp_path)
    with TestClient(app) as client:
        resp = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "EXECUTED"
        assert body["classification"] == "READ"
        assert body["return_code"] == "00"
        assert body["outputs"]["ACCT-ID"] == "10234"
        assert Decimal(body["outputs"]["ACCT-BALANCE"]) == Decimal("25000.00")
        assert body["outputs"]["ACCT-STATUS"] == "A"

        logs = client.get("/audit-logs").json()["audit_logs"]
        assert len(logs) == 1
        assert logs[0]["event_type"] == "READ_EXECUTED"
        assert logs[0]["tool_name"] == "ACCTBAL"
        assert logs[0]["return_code"] == "00"

        # Missing account returns RC 04 cleanly.
        missing = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "99999"}).json()
        assert missing["return_code"] == "04"


def test_fundxfer_hitl_blocking_approval_and_replay_protection(tmp_path: Path):
    app, _, _ = _make_isolated_app(tmp_path)
    with TestClient(app) as client:
        # Step 1: Request transfer (10234 -> 10999, 5000.00) -> MUST block.
        req_resp = client.post(
            "/api/programs/FUNDXFER",
            json={
                "SRC-ACCT-ID": "10234",
                "DST-ACCT-ID": "10999",
                "XFER-AMOUNT": "5000.00",
            },
        )
        assert req_resp.status_code == 200
        req_body = req_resp.json()
        assert req_body["status"] == "PENDING_APPROVAL"
        approval_id = req_body["approval_id"]
        assert approval_id

        # Step 2: Balances MUST remain unchanged before approval.
        bal_src_before = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"}).json()
        bal_dst_before = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10999"}).json()
        assert Decimal(bal_src_before["outputs"]["ACCT-BALANCE"]) == Decimal("25000.00")
        assert Decimal(bal_dst_before["outputs"]["ACCT-BALANCE"]) == Decimal("10000.00")

        # Step 3: Approve the pending transfer -> executes and updates balances.
        approve_resp = client.post(
            f"/approvals/{approval_id}/approve",
            json={"decided_by": "test-reviewer", "note": "Verified invoice #42"},
        )
        assert approve_resp.status_code == 200
        approve_body = approve_resp.json()
        assert approve_body["status"] == "EXECUTED"
        assert approve_body["return_code"] == "00"
        assert Decimal(approve_body["outputs"]["SRC-NEW-BALANCE"]) == Decimal("20000.00")
        assert Decimal(approve_body["outputs"]["DST-NEW-BALANCE"]) == Decimal("15000.00")

        # Step 4: Verify persisted balances via fresh ACCTBAL calls.
        bal_src_after = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"}).json()
        bal_dst_after = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10999"}).json()
        assert Decimal(bal_src_after["outputs"]["ACCT-BALANCE"]) == Decimal("20000.00")
        assert Decimal(bal_dst_after["outputs"]["ACCT-BALANCE"]) == Decimal("15000.00")

        # Step 5: Audit logs MUST contain both WRITE_BLOCKED and WRITE_APPROVED_EXECUTED.
        audit_items = client.get(f"/audit-logs?approval_id={approval_id}").json()["audit_logs"]
        event_types = {item["event_type"] for item in audit_items}
        assert "WRITE_BLOCKED" in event_types
        assert "WRITE_APPROVED_EXECUTED" in event_types

        # Step 6: Re-approval MUST fail with 409 Conflict (no double debit).
        replay = client.post(
            f"/approvals/{approval_id}/approve",
            json={"decided_by": "attacker"},
        )
        assert replay.status_code == 409
        bal_src_final = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"}).json()
        assert Decimal(bal_src_final["outputs"]["ACCT-BALANCE"]) == Decimal("20000.00")

        # Step 7: Hash chain verification passes.
        verify = client.get("/audit-logs/verify").json()
        assert verify["valid"] is True
        assert verify["entries_checked"] >= 6


def test_fundxfer_rejection_and_insufficient_funds(tmp_path: Path):
    app, _, _ = _make_isolated_app(tmp_path)
    with TestClient(app) as client:
        # Reject path
        r1 = client.post(
            "/api/programs/FUNDXFER",
            json={"SRC-ACCT-ID": "10234", "DST-ACCT-ID": "10999", "XFER-AMOUNT": "1000.00"},
        ).json()
        aid_reject = r1["approval_id"]
        rej = client.post(
            f"/approvals/{aid_reject}/reject",
            json={"decided_by": "risk-officer", "note": "Suspicious transfer"},
        )
        assert rej.status_code == 200
        assert rej.json()["status"] == "REJECTED"
        bal_check = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"}).json()
        assert Decimal(bal_check["outputs"]["ACCT-BALANCE"]) == Decimal("25000.00")

        # Insufficient funds path
        r2 = client.post(
            "/api/programs/FUNDXFER",
            json={"SRC-ACCT-ID": "10234", "DST-ACCT-ID": "10999", "XFER-AMOUNT": "99999.00"},
        ).json()
        aid_insuff = r2["approval_id"]
        exec_insuff = client.post(
            f"/approvals/{aid_insuff}/approve",
            json={"decided_by": "test-reviewer"},
        ).json()
        assert exec_insuff["return_code"] == "08"
        bal_after = client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"}).json()
        assert Decimal(bal_after["outputs"]["ACCT-BALANCE"]) == Decimal("25000.00")


def test_audit_log_immutability_triggers(tmp_path: Path):
    app, _, db_path = _make_isolated_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/programs/ACCTBAL", json={"ACCT-ID": "10234"})

    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_logs SET return_code = '99'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_logs")
    finally:
        conn.close()


def test_mcp_tools_route_through_policy_engine(tmp_path: Path):
    app, _, _ = _make_isolated_app(tmp_path)
    mcp = app.state.mcp
    # FastMCP tool registration check: read + write tools exist, NO approve tool!
    tool_names = set(app.state.mcp_tool_names)
    assert "ACCTBAL" in tool_names
    assert "FUNDXFER" in tool_names
    assert "list_programs" in tool_names
    assert "get_approval_status" in tool_names
    assert not any("approve" in name.lower() for name in tool_names)

    # Calling the underlying registered handler directly verifies HITL gating.
    policy = app.state.policy_engine
    read_res = policy.invoke("ACCTBAL", {"ACCT-ID": "10234"}, actor="mcp-test")
    assert read_res["status"] == "EXECUTED"
    write_res = policy.invoke(
        "FUNDXFER",
        {"SRC-ACCT-ID": "10234", "DST-ACCT-ID": "10999", "XFER-AMOUNT": "250.00"},
        actor="mcp-test",
    )
    assert write_res["status"] == "PENDING_APPROVAL"
    assert mcp is not None


def test_runner_never_uses_shell_true():
    runner_src = (REPO_ROOT / "src" / "runtime" / "cobol_runner.py").read_text(encoding="utf-8")
    assert "shell=True" not in runner_src
    assert "shell = True" not in runner_src
    # Confirm cobc availability probe does not crash
    runner = CobolRunner(Settings())
    assert runner.find_cobc() == shutil.which("cobc")
