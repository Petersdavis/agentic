"""UI package: read-only run board data layer and the run board panel."""

from ui.run_board import run_run_board
from ui.run_board_data import (
    DEFAULT_REFRESH_INTERVAL_S,
    STALE_RUNNING_AFTER_S,
    BoardRun,
    RoleCount,
    RunDetail,
    RunEventRow,
    classify_stale,
    get_role_counts,
    get_run_detail,
    list_board_runs,
    list_run_events,
)

__all__ = [
    "DEFAULT_REFRESH_INTERVAL_S",
    "STALE_RUNNING_AFTER_S",
    "BoardRun",
    "RoleCount",
    "RunDetail",
    "RunEventRow",
    "classify_stale",
    "get_role_counts",
    "get_run_detail",
    "list_board_runs",
    "list_run_events",
    "run_run_board",
]
