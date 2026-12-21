# MainframeMCP

Local-first **Python + GnuCOBOL** platform that exposes legacy COBOL programs as both **FastAPI REST endpoints** and **Model Context Protocol (MCP)** tools with a **human-in-the-loop (HITL)** approval gate and **immutable SQLite audit logging**.

## Architecture

- **`cobol/copybooks/ACCTREC.cpy`** — Account record copybook (`ACCT-ID PIC X(10)`, `ACCT-HOLDER-NAME PIC X(30)`, `ACCT-BALANCE PIC S9(9)V99`, `ACCT-STATUS PIC X(1)`, `ACCT-RETURN-CODE PIC 9(2)`).
- **`cobol/src/ACCTBAL.cbl`** — Read-only balance lookup (`OPEN INPUT`, auto-classified `READ`).
- **`cobol/src/FUNDXFER.cbl`** — Mutating funds transfer (`OPEN I-O` + `REWRITE`, auto-classified `WRITE`).
- **`cobol/src/wrappers/*_DRV.cbl`** — Thin CLI drivers performing fixed-width binary file IPC so `ACCTBAL.cbl` and `FUNDXFER.cbl` preserve authentic `LINKAGE SECTION` interfaces.
- **`src/parser/cobol_parser.py`** — Static parser expanding `COPY` copybooks, extracting `PIC`/`USAGE`/`SIGN` metadata and byte offsets, classifying programs as `READ` or `WRITE`, and generating Pydantic v2 models + JSON Schema.
- **`src/runtime/cobol_runner.py`** — Safe fixed-width buffer pack/unpack codec (`Decimal`, `-fsign=ASCII` trailing sign, `SIGN ... SEPARATE`), compiling and invoking `cobc` binaries strictly with `shell=False`.
- **`src/safety/policy_engine.py`** — SQLite-backed HITL governance layer (`PENDING_APPROVAL` for `WRITE` programs, atomic approve/reject transitions, append-only `audit_logs` enforced by SQLite triggers + SHA-256 hash chain).
- **`src/server/app.py`** — FastAPI server mounting REST endpoints, approval endpoints, audit log viewer/verifier, lightweight HITL dashboard (`/`), and FastMCP server (`/mcp`).
- **`src/server/mcp_stdio.py`** — Standalone stdio MCP entrypoint for desktop/CLI MCP clients.

## Windows Setup

### 1. Python virtual environment
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Install GnuCOBOL (`cobc`)
`cobc` is the primary execution path.

**Option A — MSYS2 UCRT64 (recommended):**
```powershell
winget install MSYS2.MSYS2
```
Open **MSYS2 UCRT64** shell and run:
```bash
pacman -S --noconfirm mingw-w64-ucrt-x86_64-gnucobol
```
Add `C:\msys64\ucrt64\bin` to your Windows User `PATH`, open a new PowerShell window, and verify:
```powershell
cobc --version
```

**Option B — Prebuilt zip:**
Download a Windows GnuCOBOL build (e.g., Arnold Trembley's build), extract to `C:\GnuCOBOL`, add `C:\GnuCOBOL\bin` to `PATH`, and configure `COB_CONFIG_DIR` / `COB_COPY_DIR` if required.

### 3. Compile COBOL programs
```powershell
.\scripts\build_cobol.ps1
```
Pass `-ResetData` to reset `cobol/data/accounts.dat` to the seed records (`10234`: `25000.00`, `10999`: `10000.00`, `10500`: `5000.00` frozen).

## Running the Server & Dashboard

```powershell
# Primary mode (auto-selects compiled cobc binaries; falls back to mock if cobc is absent)
.\.venv\Scripts\uvicorn.exe src.server.app:app --reload --port 8000

# Force real GnuCOBOL only (fail loudly if cobc is missing)
$env:MAINFRAME_MODE = "cobol"
.\.venv\Scripts\uvicorn.exe src.server.app:app --port 8000

# Explicit fixed-width emulator fallback (no cobc required)
$env:MAINFRAME_MODE = "mock"
.\.venv\Scripts\uvicorn.exe src.server.app:app --port 8000
```

- Dashboard UI: `http://127.0.0.1:8000/`
- OpenAPI docs: `http://127.0.0.1:8000/docs`
- MCP HTTP endpoint: `http://127.0.0.1:8000/mcp`
- Terminal approver CLI: `.\.venv\Scripts\python.exe scripts\approve_cli.py`
- Stdio MCP server: `.\.venv\Scripts\python.exe -m src.server.mcp_stdio`

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```

Note: tests verify real compiled `cobc` binaries whenever `cobc` is installed and binaries are built, and transparently mark whether execution ran in `cobol` or `mock` mode.
