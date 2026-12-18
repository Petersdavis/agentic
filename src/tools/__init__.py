"""Task-oriented and memory-oriented support functions (MCP layer 2)."""

from tools.contract import tool_error, tool_ok, truncate_summary
from tools.master_tools import build_master_tools

__all__ = ["build_master_tools", "tool_error", "tool_ok", "truncate_summary"]
