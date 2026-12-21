"""Runtime configuration for MainframeMCP."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Settings:
    """Configuration settings for MainframeMCP.

    Values default to repository-local paths and can be overridden via
    environment variables or constructed explicitly in tests.
    """

    repo_root: Path = REPO_ROOT
    cobol_src_dir: Path = field(default_factory=lambda: REPO_ROOT / "cobol" / "src")
    copybook_dir: Path = field(default_factory=lambda: REPO_ROOT / "cobol" / "copybooks")
    data_file: Path = field(default_factory=lambda: REPO_ROOT / "cobol" / "data" / "accounts.dat")
    bin_dir: Path = field(default_factory=lambda: REPO_ROOT / "build" / "bin")
    db_path: Path = field(default_factory=lambda: REPO_ROOT / "data" / "mainframe_mcp.db")
    programs_config_path: Path = field(default_factory=lambda: REPO_ROOT / "config" / "programs.json")
    execution_mode: str = field(
        default_factory=lambda: os.environ.get("MAINFRAME_MODE", "auto").strip().lower()
    )
    cobc_path: str | None = field(
        default_factory=lambda: os.environ.get("COBC_PATH") or None
    )
    subprocess_timeout_sec: float = 10.0

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root)
        self.cobol_src_dir = Path(self.cobol_src_dir)
        self.copybook_dir = Path(self.copybook_dir)
        self.data_file = Path(self.data_file)
        self.bin_dir = Path(self.bin_dir)
        self.db_path = Path(self.db_path)
        self.programs_config_path = Path(self.programs_config_path)
        if self.execution_mode not in {"auto", "cobol", "mock"}:
            raise ValueError(
                f"Invalid MAINFRAME_MODE '{self.execution_mode}'. "
                "Expected one of: 'auto', 'cobol', 'mock'."
            )
