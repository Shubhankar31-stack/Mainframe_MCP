"""Safe execution adapter for compiled GnuCOBOL programs.

Packs typed JSON inputs into exact fixed-width COBOL byte buffers, executes
compiled `cobc` binaries without shell invocation (`shell=False`), and unpacks
fixed-width response buffers back into typed JSON-safe dictionaries.

Real GnuCOBOL compilation/execution is the primary path. When `cobc` is not
installed, an explicit `MAINFRAME_MODE=mock` (or `auto` fallback) runs the same
fixed-width record layout against `cobol/data/accounts.dat` and stamps every
result with `execution_mode="mock"`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from src.config import Settings
from src.parser.cobol_parser import CobolField, ProgramSpec, parse_copybook

_INSTALL_HINT = (
    "GnuCOBOL compiler 'cobc' was not found on PATH.\n"
    "Windows installation options:\n"
    "  1. MSYS2 UCRT64: winget install MSYS2.MSYS2, then in MSYS2 UCRT64 shell run:\n"
    "     pacman -S --noconfirm mingw-w64-ucrt-x86_64-gnucobol\n"
    "     and add C:\\msys64\\ucrt64\\bin to PATH.\n"
    "  2. Prebuilt Windows GnuCOBOL zip extracted to C:\\GnuCOBOL (add bin to PATH).\n"
    "Set MAINFRAME_MODE=mock to use the explicit fixed-width emulator fallback."
)


class CobolRuntimeError(RuntimeError):
    """Raised on compilation, packing, unpacking, or execution errors."""


@dataclass
class ExecutionResult:
    """Result of executing a COBOL program."""

    program_name: str
    outputs: dict[str, Any]
    return_code: str
    execution_mode: str  # "cobol" | "mock"
    raw_request_hex: str
    raw_response_hex: str
    process_exit_code: int = 0


def _encode_signed_ascii_trailing(digits: str, negative: bool) -> bytes:
    if not digits:
        raise CobolRuntimeError("Cannot encode empty numeric digit string")
    if not negative:
        return digits.encode("ascii")
    last = digits[-1]
    overpunched = chr(ord(last) + 0x40)  # '0'..'9' -> 'p'..'y' (GnuCOBOL -fsign=ASCII)
    return (digits[:-1] + overpunched).encode("ascii")


def _decode_signed_ascii_trailing(raw_text: str) -> tuple[str, bool]:
    if not raw_text:
        raise CobolRuntimeError("Cannot decode empty numeric field")
    last = raw_text[-1]
    if "0" <= last <= "9":
        return raw_text, False
    if "p" <= last <= "y":
        return raw_text[:-1] + chr(ord(last) - 0x40), True
    raise CobolRuntimeError(
        f"Invalid trailing ASCII-signed digit {last!r} in field {raw_text!r}"
    )


def _format_decimal_for_field(dec: Decimal, fld: CobolField) -> str:
    quant = Decimal(10) ** -fld.scale
    return str(dec.quantize(quant, rounding=ROUND_HALF_UP))


def pack_value(value: Any, fld: CobolField) -> bytes:
    """Pack a single Python value into its exact fixed-width COBOL bytes."""
    if fld.data_type == "str":
        text = "" if value is None else str(value)
        if len(text) > fld.byte_length:
            raise CobolRuntimeError(
                f"Value for {fld.name} exceeds PIC length {fld.byte_length}: {text!r}"
            )
        return text.ljust(fld.byte_length, " ").encode("ascii", errors="replace")

    # Numeric DISPLAY packing
    if fld.usage != "DISPLAY":
        raise CobolRuntimeError(
            f"Packing USAGE {fld.usage} for {fld.name} is not implemented in this runtime"
        )

    try:
        dec = Decimal("0") if value is None or value == "" else Decimal(str(value))
    except InvalidOperation as exc:
        raise CobolRuntimeError(f"Invalid numeric value for {fld.name}: {value!r}") from exc

    negative = dec < 0
    if negative and not fld.signed:
        raise CobolRuntimeError(f"Negative value {value!r} not allowed for unsigned {fld.name}")

    quant = Decimal(10) ** -fld.scale
    scaled_dec = abs(dec).quantize(quant, rounding=ROUND_HALF_UP)
    scaled_int = int((scaled_dec * (10 ** fld.scale)).to_integral_exact())
    max_int = (10 ** fld.total_digits) - 1
    if scaled_int > max_int:
        raise CobolRuntimeError(
            f"Value {value!r} overflows {fld.name} ({fld.pic}, max {fld.total_digits} digits)"
        )
    digits = str(scaled_int).zfill(fld.total_digits)

    if fld.sign_mode == "none":
        raw = digits.encode("ascii")
    elif fld.sign_mode == "ascii_trailing":
        raw = _encode_signed_ascii_trailing(digits, negative)
    elif fld.sign_mode == "separate_leading":
        sign_char = "-" if negative else "+"
        raw = (sign_char + digits).encode("ascii")
    elif fld.sign_mode == "separate_trailing":
        sign_char = "-" if negative else "+"
        raw = (digits + sign_char).encode("ascii")
    else:
        raise CobolRuntimeError(f"Unsupported sign mode {fld.sign_mode!r} for {fld.name}")

    if len(raw) != fld.byte_length:
        raise CobolRuntimeError(
            f"Packed width mismatch for {fld.name}: expected {fld.byte_length}, got {len(raw)}"
        )
    return raw


def unpack_value(raw: bytes, fld: CobolField) -> str | int | Decimal:
    """Unpack a single fixed-width COBOL byte slice into a typed Python value."""
    if len(raw) != fld.byte_length:
        raise CobolRuntimeError(
            f"Buffer slice mismatch for {fld.name}: expected {fld.byte_length}, got {len(raw)}"
        )

    if fld.data_type == "str":
        return raw.decode("ascii", errors="replace").rstrip(" ")

    if fld.usage != "DISPLAY":
        raise CobolRuntimeError(
            f"Unpacking USAGE {fld.usage} for {fld.name} is not implemented in this runtime"
        )

    text = raw.decode("ascii", errors="strict")
    negative = False
    if fld.sign_mode == "none":
        digits = text
    elif fld.sign_mode == "ascii_trailing":
        digits, negative = _decode_signed_ascii_trailing(text)
    elif fld.sign_mode == "separate_leading":
        if text[0] not in ("+", "-"):
            raise CobolRuntimeError(f"Invalid leading sign in {fld.name}: {text!r}")
        negative = text[0] == "-"
        digits = text[1:]
    elif fld.sign_mode == "separate_trailing":
        if text[-1] not in ("+", "-"):
            raise CobolRuntimeError(f"Invalid trailing sign in {fld.name}: {text!r}")
        negative = text[-1] == "-"
        digits = text[:-1]
    else:
        raise CobolRuntimeError(f"Unsupported sign mode {fld.sign_mode!r} for {fld.name}")

    if not digits.isdigit():
        raise CobolRuntimeError(f"Non-digit characters in numeric field {fld.name}: {text!r}")

    int_val = int(digits)
    if negative:
        int_val = -int_val

    if fld.data_type == "int":
        return int_val

    quant = Decimal(10) ** -fld.scale
    return (Decimal(int_val) / (Decimal(10) ** fld.scale)).quantize(quant)


def pack_record(values: dict[str, Any], spec: ProgramSpec) -> bytes:
    """Pack a mapping of field names (COBOL or snake_case) into a full record buffer."""
    chunks: list[bytes] = []
    # Build case-insensitive lookup
    lookup: dict[str, Any] = {}
    for k, v in values.items():
        lookup[k.upper()] = v
        lookup[k.lower()] = v

    for fld in spec.fields:
        if fld.name.upper() in lookup:
            val = lookup[fld.name.upper()]
        elif fld.python_name.lower() in lookup:
            val = lookup[fld.python_name.lower()]
        else:
            val = "" if fld.data_type == "str" else 0
        chunks.append(pack_value(val, fld))

    buf = b"".join(chunks)
    if len(buf) != spec.record_length:
        raise CobolRuntimeError(
            f"Record length mismatch for {spec.name}: expected {spec.record_length}, got {len(buf)}"
        )
    return buf


def unpack_record(buffer: bytes, spec: ProgramSpec) -> dict[str, Any]:
    """Unpack a fixed-width COBOL buffer into a dict keyed by COBOL field names."""
    if len(buffer) != spec.record_length:
        raise CobolRuntimeError(
            f"Response buffer length mismatch for {spec.name}: "
            f"expected {spec.record_length}, got {len(buffer)}"
        )

    result: dict[str, Any] = {}
    for fld in spec.fields:
        slice_bytes = buffer[fld.byte_offset : fld.byte_offset + fld.byte_length]
        result[fld.name] = unpack_value(slice_bytes, fld)
    return result


def _serialize_output(unpacked: dict[str, Any], spec: ProgramSpec) -> dict[str, Any]:
    """Convert unpacked COBOL values to JSON-safe representation preserving decimals."""
    out: dict[str, Any] = {}
    for fld in spec.fields:
        if spec.output_fields and fld.name not in spec.output_fields:
            continue
        val = unpacked[fld.name]
        if isinstance(val, Decimal):
            out[fld.name] = _format_decimal_for_field(val, fld)
        elif fld.name == spec.return_code_field and isinstance(val, int):
            out[fld.name] = str(val).zfill(fld.byte_length)
        else:
            out[fld.name] = val
    return out


class CobolRunner:
    """Compiles and invokes legacy COBOL programs safely with fixed-width buffers."""

    _file_locks_guard = threading.Lock()
    _file_locks: dict[Path, threading.Lock] = {}

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._acct_fields: list[CobolField] | None = None
        self._acct_rec_len: int | None = None

    def find_cobc(self) -> str | None:
        if self.settings.cobc_path and Path(self.settings.cobc_path).is_file():
            return self.settings.cobc_path
        return shutil.which("cobc")

    def resolve_mode(self, program_name: str | None = None) -> str:
        """Resolve effective mode: 'cobol' or 'mock'."""
        mode = self.settings.execution_mode
        if mode == "mock":
            return "mock"
        cobc = self.find_cobc()
        if mode == "cobol":
            if not cobc:
                raise CobolRuntimeError(_INSTALL_HINT)
            return "cobol"
        # "auto": prefer real compiled COBOL executable when available
        if cobc and (program_name is None or self._exe_path(program_name).is_file()):
            return "cobol"
        return "mock"

    def _exe_path(self, program_name: str) -> Path:
        exe_name = f"{program_name.upper()}.exe" if os.name == "nt" else program_name.upper()
        return self.settings.bin_dir / exe_name

    def _get_lock(self, data_file: Path) -> threading.Lock:
        resolved = data_file.resolve()
        with self._file_locks_guard:
            lock = self._file_locks.get(resolved)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[resolved] = lock
            return lock

    def compile_program(self, spec: ProgramSpec) -> Path:
        """Compile a COBOL program + its thin CLI driver into `build/bin/`."""
        cobc = self.find_cobc()
        if not cobc:
            raise CobolRuntimeError(_INSTALL_HINT)

        driver = self.settings.cobol_src_dir / "wrappers" / f"{spec.name}_DRV.cbl"
        if not driver.is_file():
            raise CobolRuntimeError(f"Driver wrapper not found for {spec.name}: {driver}")

        self.settings.bin_dir.mkdir(parents=True, exist_ok=True)
        out_exe = self._exe_path(spec.name)

        cmd = [
            cobc,
            "-x",
            "-fixed",
            "-fsign=ASCII",
            "-I",
            str(self.settings.copybook_dir),
            "-o",
            str(out_exe),
            str(driver),
            str(spec.source_path),
        ]
        env = os.environ.copy()
        cobc_prefix = Path(cobc).resolve().parent.parent
        cfg_dir = cobc_prefix / "share" / "gnucobol" / "config"
        cpy_dir = cobc_prefix / "share" / "gnucobol" / "copy"
        if "COB_CONFIG_DIR" not in env and cfg_dir.is_dir():
            env["COB_CONFIG_DIR"] = str(cfg_dir)
        if "COB_COPY_DIR" not in env and cpy_dir.is_dir():
            env["COB_COPY_DIR"] = str(cpy_dir)

        proc = subprocess.run(
            cmd,
            env=env,
            shell=False,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise CobolRuntimeError(
                f"cobc failed for {spec.name} (rc={proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return out_exe

    def invoke(
        self,
        spec: ProgramSpec,
        inputs: dict[str, Any],
        data_file: Path | None = None,
    ) -> ExecutionResult:
        """Validate, pack, execute, and unpack a COBOL program invocation."""
        target_data_file = Path(data_file) if data_file else self.settings.data_file
        validated = spec.input_model.model_validate(inputs)
        input_values = validated.model_dump(by_alias=True)
        req_bytes = pack_record(input_values, spec)

        mode = self.resolve_mode(spec.name)
        lock = self._get_lock(target_data_file)
        with lock:
            if mode == "cobol":
                resp_bytes, exit_code = self._exec_cobol(spec, req_bytes, target_data_file)
            else:
                resp_bytes = self._exec_mock(spec, req_bytes, target_data_file)
                exit_code = 0

        unpacked = unpack_record(resp_bytes, spec)
        serialized = _serialize_output(unpacked, spec)
        rc_val = "00"
        if spec.return_code_field and spec.return_code_field in serialized:
            rc_val = str(serialized[spec.return_code_field])

        return ExecutionResult(
            program_name=spec.name,
            outputs=serialized,
            return_code=rc_val,
            execution_mode=mode,
            raw_request_hex=req_bytes.hex(),
            raw_response_hex=resp_bytes.hex(),
            process_exit_code=exit_code,
        )

    def _exec_cobol(
        self,
        spec: ProgramSpec,
        req_bytes: bytes,
        data_file: Path,
    ) -> tuple[bytes, int]:
        exe_path = self._exe_path(spec.name)
        if not exe_path.is_file():
            exe_path = self.compile_program(spec)

        # Ensure resolved executable strictly resides inside configured bin_dir.
        resolved_exe = exe_path.resolve()
        resolved_bin = self.settings.bin_dir.resolve()
        if resolved_bin not in resolved_exe.parents:
            raise CobolRuntimeError(f"Refusing to execute binary outside {resolved_bin}")

        with tempfile.TemporaryDirectory(prefix="mainframe_mcp_") as tmp_dir:
            req_path = Path(tmp_dir) / "req.bin"
            resp_path = Path(tmp_dir) / "resp.bin"
            req_path.write_bytes(req_bytes)

            env = os.environ.copy()
            env["MAINFRAME_REQ_FILE"] = str(req_path)
            env["MAINFRAME_RESP_FILE"] = str(resp_path)
            env["MAINFRAME_ACCTS_FILE"] = str(data_file.resolve())

            try:
                proc = subprocess.run(
                    [str(resolved_exe)],
                    env=env,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=self.settings.subprocess_timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise CobolRuntimeError(
                    f"COBOL execution timed out after {self.settings.subprocess_timeout_sec}s"
                ) from exc

            if proc.returncode != 0:
                raise CobolRuntimeError(
                    f"{spec.name} exited with code {proc.returncode}: "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
            if not resp_path.is_file():
                raise CobolRuntimeError(f"{spec.name} did not produce response buffer")

            resp_bytes = resp_path.read_bytes()
            if len(resp_bytes) != spec.record_length:
                raise CobolRuntimeError(
                    f"{spec.name} returned {len(resp_bytes)} bytes, expected {spec.record_length}"
                )
            return resp_bytes, proc.returncode

    def _load_acctrec_layout(self) -> tuple[list[CobolField], int]:
        if self._acct_fields is None or self._acct_rec_len is None:
            cpy_path = self.settings.copybook_dir / "ACCTREC.cpy"
            _, fields, total = parse_copybook(cpy_path)
            self._acct_fields = fields
            self._acct_rec_len = total
        return self._acct_fields, self._acct_rec_len

    def _read_accounts(self, data_file: Path) -> list[dict[str, Any]]:
        fields, rec_len = self._load_acctrec_layout()
        if not data_file.is_file():
            raise FileNotFoundError(f"Accounts data file not found: {data_file}")
        raw = data_file.read_bytes()
        if len(raw) % rec_len != 0:
            raise CobolRuntimeError(
                f"Accounts file {data_file} size ({len(raw)}) is not a multiple of {rec_len} bytes"
            )
        records: list[dict[str, Any]] = []
        for offset in range(0, len(raw), rec_len):
            chunk = raw[offset : offset + rec_len]
            rec = {
                f.name: unpack_value(chunk[f.byte_offset : f.byte_offset + f.byte_length], f)
                for f in fields
            }
            records.append(rec)
        return records

    def _write_accounts(self, data_file: Path, records: list[dict[str, Any]]) -> None:
        fields, _ = self._load_acctrec_layout()
        buf = bytearray()
        for rec in records:
            for f in fields:
                buf.extend(pack_value(rec[f.name], f))
        data_file.write_bytes(bytes(buf))

    def _exec_mock(
        self,
        spec: ProgramSpec,
        req_bytes: bytes,
        data_file: Path,
    ) -> bytes:
        """Explicit fallback emulator operating on the exact fixed-width accounts.dat file."""
        req = unpack_record(req_bytes, spec)

        if spec.name == "ACCTBAL":
            acct_id = str(req["ACCT-ID"]).strip()
            try:
                records = self._read_accounts(data_file)
            except (FileNotFoundError, CobolRuntimeError):
                req["ACCT-HOLDER-NAME"] = ""
                req["ACCT-BALANCE"] = Decimal("0.00")
                req["ACCT-STATUS"] = ""
                req["ACCT-RETURN-CODE"] = 12
                return pack_record(req, spec)

            for rec in records:
                if str(rec["ACCT-ID"]).strip() == acct_id:
                    req["ACCT-HOLDER-NAME"] = rec["ACCT-HOLDER-NAME"]
                    req["ACCT-BALANCE"] = rec["ACCT-BALANCE"]
                    req["ACCT-STATUS"] = rec["ACCT-STATUS"]
                    req["ACCT-RETURN-CODE"] = 0
                    return pack_record(req, spec)

            req["ACCT-HOLDER-NAME"] = ""
            req["ACCT-BALANCE"] = Decimal("0.00")
            req["ACCT-STATUS"] = ""
            req["ACCT-RETURN-CODE"] = 4
            return pack_record(req, spec)

        if spec.name == "FUNDXFER":
            src_id = str(req["SRC-ACCT-ID"]).strip()
            dst_id = str(req["DST-ACCT-ID"]).strip()
            amount = Decimal(str(req["XFER-AMOUNT"]))
            req["SRC-NEW-BALANCE"] = Decimal("0.00")
            req["DST-NEW-BALANCE"] = Decimal("0.00")

            if amount <= 0:
                req["XFER-RETURN-CODE"] = 9
                req["XFER-MESSAGE"] = "AMOUNT MUST BE POSITIVE"
                return pack_record(req, spec)
            if src_id == dst_id:
                req["XFER-RETURN-CODE"] = 9
                req["XFER-MESSAGE"] = "SOURCE AND DEST MUST DIFFER"
                return pack_record(req, spec)

            try:
                records = self._read_accounts(data_file)
            except (FileNotFoundError, CobolRuntimeError):
                req["XFER-RETURN-CODE"] = 12
                req["XFER-MESSAGE"] = "UNABLE TO OPEN ACCOUNTS FILE"
                return pack_record(req, spec)

            src_rec = next((r for r in records if str(r["ACCT-ID"]).strip() == src_id), None)
            dst_rec = next((r for r in records if str(r["ACCT-ID"]).strip() == dst_id), None)

            if src_rec is None:
                req["XFER-RETURN-CODE"] = 4
                req["XFER-MESSAGE"] = "SOURCE ACCOUNT NOT FOUND"
                return pack_record(req, spec)
            if dst_rec is None:
                req["XFER-RETURN-CODE"] = 4
                req["XFER-MESSAGE"] = "DESTINATION ACCOUNT NOT FOUND"
                return pack_record(req, spec)
            if str(src_rec["ACCT-STATUS"]).strip() != "A":
                req["XFER-RETURN-CODE"] = 9
                req["XFER-MESSAGE"] = "SOURCE ACCOUNT NOT ACTIVE"
                return pack_record(req, spec)
            if str(dst_rec["ACCT-STATUS"]).strip() != "A":
                req["XFER-RETURN-CODE"] = 9
                req["XFER-MESSAGE"] = "DESTINATION ACCOUNT NOT ACTIVE"
                return pack_record(req, spec)

            src_bal = Decimal(str(src_rec["ACCT-BALANCE"]))
            dst_bal = Decimal(str(dst_rec["ACCT-BALANCE"]))
            if src_bal < amount:
                req["SRC-NEW-BALANCE"] = src_bal
                req["DST-NEW-BALANCE"] = dst_bal
                req["XFER-RETURN-CODE"] = 8
                req["XFER-MESSAGE"] = "INSUFFICIENT FUNDS"
                return pack_record(req, spec)

            src_rec["ACCT-BALANCE"] = (src_bal - amount).quantize(Decimal("0.01"))
            dst_rec["ACCT-BALANCE"] = (dst_bal + amount).quantize(Decimal("0.01"))
            self._write_accounts(data_file, records)

            req["SRC-NEW-BALANCE"] = src_rec["ACCT-BALANCE"]
            req["DST-NEW-BALANCE"] = dst_rec["ACCT-BALANCE"]
            req["XFER-RETURN-CODE"] = 0
            req["XFER-MESSAGE"] = "TRANSFER COMPLETED"
            return pack_record(req, spec)

        raise CobolRuntimeError(
            f"Mock mode has no emulator for program '{spec.name}'. Install cobc to execute it."
        )
