"""Application entrypoint.

Launches the interactive user CLI and wires free-form user prompts to a
stateful LangGraph conversation with the master agent. Downstream tools and
pipelines are not implemented yet, so the master agent currently converses
with the user and can optionally call registered tools.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from cli.cli import Cli  # noqa: E402
from master_agent import MasterAgent  # noqa: E402


def build_cli() -> Cli:
    """Build a CLI session whose prompts go to the master agent."""
    agent = MasterAgent()

    def handle_prompt(prompt: str) -> str:
        if not prompt.strip():
            return ""
        try:
            return agent.chat(prompt)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            return f"master agent error: {exc}"

    return Cli(on_prompt=handle_prompt)


def main() -> int:
    """Launch the interactive CLI."""
    return build_cli().run()


if __name__ == "__main__":
    raise SystemExit(main())
