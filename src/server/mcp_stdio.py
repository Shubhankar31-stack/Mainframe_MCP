"""Standalone stdio MCP server entrypoint for MainframeMCP."""

from __future__ import annotations

from src.config import Settings
from src.parser import discover_programs
from src.runtime import CobolRunner
from src.safety import PolicyEngine
from src.server.app import build_mcp_server


def main() -> None:
    cfg = Settings()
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
    mcp, _ = build_mcp_server(programs, policy_engine)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
