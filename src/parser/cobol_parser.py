"""Static COBOL parser for LINKAGE SECTION, copybooks, and READ/WRITE classification.

Reads `.cbl` source files and referenced `.cpy` copybooks to extract field names,
COBOL PIC clauses, USAGE, SIGN representations, exact byte offsets, and total
record widths. Generates Pydantic v2 models + JSON Schema and classifies each
program as READ or WRITE based on PROCEDURE DIVISION verbs (with config override).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

Classification = Literal["READ", "WRITE"]
SignMode = Literal["none", "ascii_trailing", "separate_leading", "separate_trailing"]
FieldDataType = Literal["str", "int", "decimal"]


class CobolParserError(ValueError):
    """Raised when a COBOL program or copybook cannot be parsed safely."""


@dataclass
class CobolField:
    """Metadata for a single parsed COBOL data item."""

    name: str
    python_name: str
    level: int
    pic: str | None
    usage: str
    byte_offset: int
    byte_length: int
    total_digits: int = 0
    scale: int = 0
    signed: bool = False
    sign_mode: SignMode = "none"
    data_type: FieldDataType = "str"
    is_group: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "python_name": self.python_name,
            "level": self.level,
            "pic": self.pic,
            "usage": self.usage,
            "byte_offset": self.byte_offset,
            "byte_length": self.byte_length,
            "total_digits": self.total_digits,
            "scale": self.scale,
            "signed": self.signed,
            "sign_mode": self.sign_mode,
            "data_type": self.data_type,
            "is_group": self.is_group,
        }


@dataclass
class ProgramSpec:
    """Parsed contract and governance metadata for a COBOL program."""

    name: str
    source_path: Path
    classification: Classification
    auto_classification: Classification
    classification_reasons: list[str]
    classification_overridden: bool
    record_name: str
    record_length: int
    fields: list[CobolField]
    all_fields: list[CobolField]
    copybooks_used: list[str]
    input_fields: list[str]
    output_fields: list[str]
    return_code_field: str | None
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)

    def field_by_name(self, name: str) -> CobolField | None:
        upper = name.upper()
        for f in self.fields:
            if f.name.upper() == upper or f.python_name.lower() == name.lower():
                return f
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source_path": str(self.source_path),
            "classification": self.classification,
            "auto_classification": self.auto_classification,
            "classification_reasons": self.classification_reasons,
            "classification_overridden": self.classification_overridden,
            "record_name": self.record_name,
            "record_length": self.record_length,
            "copybooks_used": self.copybooks_used,
            "input_fields": self.input_fields,
            "output_fields": self.output_fields,
            "return_code_field": self.return_code_field,
            "description": self.description,
            "fields": [f.to_dict() for f in self.fields],
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
        }


def _to_python_name(cobol_name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", cobol_name.strip()).strip("_").lower()


def _detect_free_format(raw_lines: list[str]) -> bool:
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if re.search(r">>\s*SOURCE\s+(?:FORMAT\s+)?(?:IS\s+)?FREE", line, re.IGNORECASE):
            return True
        if re.search(r">>\s*SOURCE\s+(?:FORMAT\s+)?(?:IS\s+)?FIXED", line, re.IGNORECASE):
            return False
    # Heuristic: in fixed format, column 7 is space, '*', '/', or '-' and
    # columns 1-6 are sequence digits or spaces.
    non_empty = [ln for ln in raw_lines if ln.strip()][:10]
    if not non_empty:
        return False
    fixed_like = 0
    for ln in non_empty:
        if len(ln) >= 7 and re.fullmatch(r"[0-9 ]{6}", ln[:6]) and ln[6] in " */-Dd":
            fixed_like += 1
    return fixed_like == 0


def _strip_comments_and_format(source_text: str) -> str:
    """Normalize fixed- or free-format COBOL source, dropping comment lines."""
    raw_lines = source_text.splitlines()
    free = _detect_free_format(raw_lines)
    cleaned: list[str] = []

    for line in raw_lines:
        if re.search(r">>\s*SOURCE\b", line, re.IGNORECASE):
            continue
        if not free:
            if len(line) < 7:
                continue
            indicator = line[6]
            if indicator in ("*", "/", "D", "d"):
                continue
            content = line[7:72] if len(line) > 7 else ""
            if indicator == "-" and cleaned:
                # Simple continuation: append trimmed content without leading quotes handling.
                cleaned[-1] = cleaned[-1].rstrip() + content.lstrip()
                continue
        else:
            stripped = line.lstrip()
            if stripped.startswith("*"):
                continue
            content = line

        # Remove inline free-format comment (*>) outside string literals.
        content = _strip_inline_comment(content)
        if content.strip():
            cleaned.append(content.rstrip())

    return "\n".join(cleaned)


def _strip_inline_comment(line: str) -> str:
    in_quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "*" and i + 1 < len(line) and line[i + 1] == ">":
                return line[:i]
        i += 1
    return line


def _resolve_copybook_path(copybook_name: str, copybook_dir: Path) -> Path:
    clean_name = copybook_name.strip().strip("'\"")
    candidates = [clean_name, f"{clean_name}.cpy", f"{clean_name}.CPY", f"{clean_name}.cbl"]
    for cand in candidates:
        path = copybook_dir / cand
        if path.is_file():
            return path
    # Case-insensitive fallback scan
    lower_targets = {c.lower() for c in candidates}
    if copybook_dir.is_dir():
        for entry in copybook_dir.iterdir():
            if entry.is_file() and entry.name.lower() in lower_targets:
                return entry
    raise CobolParserError(f"Copybook '{clean_name}' not found in {copybook_dir}")


_COPY_PATTERN = re.compile(
    r"\bCOPY\s+['\"]?([A-Za-z0-9_.-]+)['\"]?"
    r"(?:\s+REPLACING\s+(.+?))?\s*\.",
    re.IGNORECASE | re.DOTALL,
)

_REPLACE_PAIR_PATTERN = re.compile(
    r"(LEADING\s+|TRAILING\s+)?==(.*?)==\s+BY\s+==(.*?)==",
    re.IGNORECASE | re.DOTALL,
)


def _apply_replacing(text: str, replacing_clause: str) -> str:
    result = text
    for match in _REPLACE_PAIR_PATTERN.finditer(replacing_clause):
        mode = (match.group(1) or "").strip().upper()
        old = match.group(2)
        new = match.group(3)
        if mode == "LEADING":
            result = re.sub(
                rf"(?<![A-Za-z0-9-]){re.escape(old)}",
                new,
                result,
                flags=re.IGNORECASE,
            )
        elif mode == "TRAILING":
            result = re.sub(
                rf"{re.escape(old)}(?![A-Za-z0-9-])",
                new,
                result,
                flags=re.IGNORECASE,
            )
        else:
            result = re.sub(re.escape(old), new, result, flags=re.IGNORECASE)
    return result


def _expand_copybooks(
    text: str,
    copybook_dir: Path,
    copybooks_used: list[str],
    depth: int = 0,
) -> str:
    if depth > 10:
        raise CobolParserError("COPY directive nesting depth exceeded (possible cycle)")

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        replacing = match.group(2)
        cpy_path = _resolve_copybook_path(name, copybook_dir)
        canonical = cpy_path.name
        if canonical not in copybooks_used:
            copybooks_used.append(canonical)
        raw = cpy_path.read_text(encoding="utf-8", errors="replace")
        normalized = _strip_comments_and_format(raw)
        if replacing:
            normalized = _apply_replacing(normalized, replacing)
        return _expand_copybooks(normalized, copybook_dir, copybooks_used, depth + 1)

    return _COPY_PATTERN.sub(_replace, text)


def _expand_pic_symbols(pic: str) -> str:
    """Expand shorthand repetition counts such as S9(9)V9(2) -> S999999999V99."""
    return re.sub(
        r"([A-Za-z9])\((\d+)\)",
        lambda m: m.group(1).upper() * int(m.group(2)),
        pic.strip().upper(),
    )


def _parse_pic_clause(
    pic_raw: str,
    usage: str,
    sign_clause: str | None,
) -> tuple[int, int, int, bool, SignMode, FieldDataType]:
    """Return (byte_length, total_digits, scale, signed, sign_mode, data_type)."""
    expanded = _expand_pic_symbols(pic_raw)
    if all(ch in ("X", "A") for ch in expanded):
        return len(expanded), 0, 0, False, "none", "str"

    if not re.fullmatch(r"S?9+(?:V9+)?", expanded):
        raise CobolParserError(f"Unsupported COBOL PIC clause: '{pic_raw}'")

    signed = expanded.startswith("S")
    unsigned_part = expanded[1:] if signed else expanded
    if "V" in unsigned_part:
        int_part, dec_part = unsigned_part.split("V", 1)
        scale = len(dec_part)
        total_digits = len(int_part) + len(dec_part)
        data_type: FieldDataType = "decimal"
    else:
        scale = 0
        total_digits = len(unsigned_part)
        data_type = "int"

    sign_mode: SignMode = "none"
    if signed:
        if sign_clause:
            upper_sign = sign_clause.upper()
            if "SEPARATE" in upper_sign:
                sign_mode = "separate_leading" if "LEADING" in upper_sign else "separate_trailing"
            else:
                sign_mode = "ascii_trailing"
        else:
            sign_mode = "ascii_trailing"

    usage_upper = usage.upper()
    if usage_upper in ("COMP-3", "PACKED-DECIMAL"):
        byte_length = (total_digits // 2) + 1
    elif usage_upper in ("COMP", "BINARY", "COMP-5"):
        if total_digits <= 4:
            byte_length = 2
        elif total_digits <= 9:
            byte_length = 4
        else:
            byte_length = 8
    elif usage_upper == "DISPLAY":
        byte_length = total_digits + (1 if sign_mode.startswith("separate_") else 0)
    else:
        raise CobolParserError(f"Unsupported COBOL USAGE clause: '{usage}'")

    return byte_length, total_digits, scale, signed, sign_mode, data_type


_ENTRY_PATTERN = re.compile(
    r"^\s*(\d{2})\s+([A-Za-z][A-Za-z0-9-]*)(.*)$",
    re.DOTALL,
)
_PIC_PATTERN = re.compile(
    r"\bPIC(?:TURE)?\s+(?:IS\s+)?([A-Za-z0-9()V]+)",
    re.IGNORECASE,
)
_USAGE_PATTERN = re.compile(
    r"\b(?:USAGE\s+(?:IS\s+)?)?(DISPLAY|COMP-3|PACKED-DECIMAL|COMP-5|COMP|BINARY)\b",
    re.IGNORECASE,
)
_SIGN_PATTERN = re.compile(
    r"\bSIGN\s+(?:IS\s+)?(LEADING|TRAILING)(?:\s+SEPARATE(?:\s+CHARACTER)?)?",
    re.IGNORECASE,
)


def _parse_data_items(section_text: str) -> tuple[str, list[CobolField], list[CobolField]]:
    """Parse COBOL level-numbered entries into elementary and group fields."""
    statements = [stmt.strip() for stmt in section_text.split(".") if stmt.strip()]
    all_fields: list[CobolField] = []
    elementary: list[CobolField] = []
    offset = 0
    record_name = ""

    for stmt in statements:
        collapsed = " ".join(stmt.split())
        match = _ENTRY_PATTERN.match(collapsed)
        if not match:
            continue
        level = int(match.group(1))
        name = match.group(2).upper()
        rest = match.group(3) or ""

        if level in (66, 88):
            continue
        if level == 1 and not record_name:
            record_name = name

        pic_match = _PIC_PATTERN.search(rest)
        if not pic_match:
            all_fields.append(
                CobolField(
                    name=name,
                    python_name=_to_python_name(name),
                    level=level,
                    pic=None,
                    usage="DISPLAY",
                    byte_offset=offset,
                    byte_length=0,
                    is_group=True,
                )
            )
            continue

        pic_raw = pic_match.group(1).upper()
        usage_match = _USAGE_PATTERN.search(rest)
        usage = usage_match.group(1).upper() if usage_match else "DISPLAY"
        sign_match = _SIGN_PATTERN.search(rest)
        sign_clause = sign_match.group(0).upper() if sign_match else None

        byte_length, total_digits, scale, signed, sign_mode, data_type = _parse_pic_clause(
            pic_raw, usage, sign_clause
        )

        fld = CobolField(
            name=name,
            python_name=_to_python_name(name),
            level=level,
            pic=pic_raw,
            usage=usage,
            byte_offset=offset,
            byte_length=byte_length,
            total_digits=total_digits,
            scale=scale,
            signed=signed,
            sign_mode=sign_mode,
            data_type=data_type,
            is_group=False,
        )
        all_fields.append(fld)
        elementary.append(fld)
        offset += byte_length

    # Compute group byte lengths from child span where applicable
    for idx, fld in enumerate(all_fields):
        if fld.is_group:
            span_end = fld.byte_offset
            for child in all_fields[idx + 1 :]:
                if child.level <= fld.level:
                    break
                if not child.is_group:
                    span_end = max(span_end, child.byte_offset + child.byte_length)
            fld.byte_length = span_end - fld.byte_offset

    return record_name, elementary, all_fields


def parse_copybook(copybook_path: Path) -> tuple[str, list[CobolField], int]:
    """Parse a standalone `.cpy` copybook and return (record_name, fields, total_bytes)."""
    raw = copybook_path.read_text(encoding="utf-8", errors="replace")
    cleaned = _strip_comments_and_format(raw)
    copybooks_used: list[str] = []
    expanded = _expand_copybooks(cleaned, copybook_path.parent, copybooks_used)
    record_name, elementary, _ = _parse_data_items(expanded)
    total = sum(f.byte_length for f in elementary)
    return record_name, elementary, total


def _strip_string_literals(text: str) -> str:
    """Replace quoted literals with empty quotes so keywords inside strings are ignored."""
    return re.sub(r'"[^"]*"|\'[^\']*\'', '""', text)


def _classify_procedure(procedure_text: str) -> tuple[Classification, list[str]]:
    """Classify a COBOL PROCEDURE DIVISION as READ or WRITE."""
    code = _strip_string_literals(procedure_text)
    reasons: list[str] = []

    # Check OPEN statements for OUTPUT, I-O, or EXTEND modes.
    open_pattern = re.compile(
        r"\bOPEN\b([^.]+?)(?=\b(?:IF|MOVE|READ|WRITE|REWRITE|DELETE|CLOSE|PERFORM|CALL|"
        r"COMPUTE|ADD|SUBTRACT|MULTIPLY|DIVIDE|DISPLAY|ACCEPT|GOBACK|STOP|EXIT|EVALUATE|"
        r"INITIALIZE|SET|OPEN)\b|\.|$)",
        re.IGNORECASE | re.DOTALL,
    )
    for m in open_pattern.finditer(code):
        clause = m.group(1)
        for mode in ("OUTPUT", "I-O", "EXTEND"):
            if re.search(rf"(?<![A-Za-z0-9-]){mode}(?![A-Za-z0-9-])", clause, re.IGNORECASE):
                label = f"OPEN {mode}"
                if label not in reasons:
                    reasons.append(label)

    # Check mutating record verbs.
    for verb in ("WRITE", "REWRITE", "DELETE"):
        if re.search(rf"(?<![A-Za-z0-9-]){verb}(?![A-Za-z0-9-])", code, re.IGNORECASE):
            if verb not in reasons:
                reasons.append(verb)

    if reasons:
        return "WRITE", reasons
    return "READ", ["No mutating OPEN modes or WRITE/REWRITE/DELETE verbs detected"]


def _build_models(
    program_name: str,
    fields: list[CobolField],
    input_names: list[str],
    output_names: list[str],
) -> tuple[type[BaseModel], type[BaseModel]]:
    """Dynamically construct Pydantic v2 input and output models."""
    by_upper = {f.name.upper(): f for f in fields}

    def _field_spec(fld: CobolField, required: bool) -> tuple[Any, Any]:
        if fld.data_type == "str":
            default = ... if required else ""
            return (
                str,
                Field(
                    default=default,
                    max_length=fld.byte_length,
                    alias=fld.name,
                    description=f"COBOL {fld.name} ({fld.pic}, offset {fld.byte_offset}, len {fld.byte_length})",
                ),
            )
        if fld.data_type == "int":
            default = ... if required else 0
            return (
                int,
                Field(
                    default=default,
                    alias=fld.name,
                    description=f"COBOL {fld.name} ({fld.pic}, offset {fld.byte_offset}, len {fld.byte_length})",
                ),
            )
        # Decimal fields accept Decimal, int, float, or numeric strings cleanly.
        default = ... if required else Decimal("0").quantize(Decimal(10) ** -fld.scale)
        return (
            Decimal,
            Field(
                default=default,
                alias=fld.name,
                description=f"COBOL {fld.name} ({fld.pic}, offset {fld.byte_offset}, len {fld.byte_length})",
            ),
        )

    config = ConfigDict(populate_by_name=True, str_strip_whitespace=False)

    input_defs: dict[str, Any] = {}
    for name in input_names:
        fld = by_upper.get(name.upper())
        if fld:
            input_defs[fld.python_name] = _field_spec(fld, required=True)

    output_defs: dict[str, Any] = {}
    for name in output_names:
        fld = by_upper.get(name.upper())
        if fld:
            output_defs[fld.python_name] = _field_spec(fld, required=False)

    input_model = create_model(f"{program_name}Input", __config__=config, **input_defs)
    output_model = create_model(f"{program_name}Output", __config__=config, **output_defs)
    return input_model, output_model


def _load_programs_config(config_path: Path | None) -> dict[str, Any]:
    if not config_path or not config_path.is_file():
        return {}
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "programs" in data and isinstance(data["programs"], dict):
        return data["programs"]
    return data if isinstance(data, dict) else {}


def parse_cobol_program(
    source_path: Path,
    copybook_dir: Path,
    config_override: dict[str, Any] | None = None,
) -> ProgramSpec:
    """Parse a single `.cbl` program into a `ProgramSpec`."""
    raw = source_path.read_text(encoding="utf-8", errors="replace")
    cleaned = _strip_comments_and_format(raw)

    prog_match = re.search(r"\bPROGRAM-ID\.\s*([A-Za-z0-9-]+)", cleaned, re.IGNORECASE)
    program_name = prog_match.group(1).upper() if prog_match else source_path.stem.upper()

    # Split LINKAGE SECTION and PROCEDURE DIVISION from cleaned source.
    linkage_match = re.search(
        r"\bLINKAGE\s+SECTION\s*\.(.*?)(?=\bPROCEDURE\s+DIVISION\b|\Z)",
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if not linkage_match:
        raise CobolParserError(f"Program '{program_name}' has no LINKAGE SECTION")

    copybooks_used: list[str] = []
    expanded_linkage = _expand_copybooks(linkage_match.group(1), copybook_dir, copybooks_used)
    record_name, fields, all_fields = _parse_data_items(expanded_linkage)
    if not fields:
        raise CobolParserError(f"Program '{program_name}' LINKAGE SECTION defines no fields")
    record_length = sum(f.byte_length for f in fields)

    proc_match = re.search(
        r"\bPROCEDURE\s+DIVISION\b.*?\.(.*)$",
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    procedure_text = proc_match.group(1) if proc_match else ""
    auto_class, reasons = _classify_procedure(procedure_text)

    cfg = config_override or {}
    override_raw = cfg.get("classification_override")
    classification_overridden = False
    classification: Classification = auto_class
    if override_raw is not None:
        upper_override = str(override_raw).strip().upper()
        if upper_override not in ("READ", "WRITE"):
            raise CobolParserError(
                f"Invalid classification_override '{override_raw}' for {program_name}"
            )
        classification = upper_override  # type: ignore[assignment]
        classification_overridden = True
        reasons = [f"Overridden via config to {classification} (auto={auto_class})"]

    all_names = [f.name for f in fields]
    input_fields = list(cfg.get("input_fields") or all_names)
    output_fields = list(cfg.get("output_fields") or all_names)

    return_code_field = cfg.get("return_code_field")
    if return_code_field is None:
        for f in fields:
            if "RETURN-CODE" in f.name or f.name.endswith("-RC"):
                return_code_field = f.name
                break

    description = cfg.get("description") or (
        f"Legacy COBOL program {program_name} ({classification})."
    )

    input_model, output_model = _build_models(program_name, fields, input_fields, output_fields)

    return ProgramSpec(
        name=program_name,
        source_path=source_path,
        classification=classification,
        auto_classification=auto_class,
        classification_reasons=reasons,
        classification_overridden=classification_overridden,
        record_name=record_name or f"{program_name}-RECORD",
        record_length=record_length,
        fields=fields,
        all_fields=all_fields,
        copybooks_used=copybooks_used,
        input_fields=input_fields,
        output_fields=output_fields,
        return_code_field=return_code_field,
        description=description,
        input_model=input_model,
        output_model=output_model,
        input_schema=input_model.model_json_schema(),
        output_schema=output_model.model_json_schema(),
    )


def discover_programs(
    cobol_src_dir: Path,
    copybook_dir: Path,
    config_path: Path | None = None,
) -> dict[str, ProgramSpec]:
    """Discover and parse all top-level `.cbl` programs in `cobol_src_dir`."""
    overrides = _load_programs_config(config_path)
    programs: dict[str, ProgramSpec] = {}
    if not cobol_src_dir.is_dir():
        return programs
    for path in sorted(cobol_src_dir.glob("*.cbl")):
        # Match config overrides case-insensitively by stem first.
        cfg = None
        for key, val in overrides.items():
            if key.upper() == path.stem.upper():
                cfg = val
                break
        spec = parse_cobol_program(path, copybook_dir, config_override=cfg)
        programs[spec.name] = spec
    return programs
