"""CLI Entrypoint for the agentic LangGraph Orchestrator.

Usage:
    python .shared_orchestrator/main.py [PROJECT_PATH]
    pdm run python .shared_orchestrator/main.py projects/options
"""

from __future__ import annotations

import argparse
import datetime
import sys
from pathlib import Path

# Ensure .shared_orchestrator is in sys.path
_orchestrator_dir = Path(__file__).resolve().parent
if str(_orchestrator_dir) not in sys.path:
    sys.path.insert(0, str(_orchestrator_dir))

from config import config
from graph import create_orchestrator_graph
from langgraph.types import Command
from telemetry import init_telemetry
from workspace import WorkspaceManager


def parse_args():
    parser = argparse.ArgumentParser(
        description="Autonomous LangGraph Multi-Project Orchestrator"
    )
    parser.add_argument(
        "project",
        nargs="?",
        default=".",
        help="Path or name of the project to orchestrate (e.g. 'projects/options' or '.'). Defaults to current directory.",
    )
    parser.add_argument(
        "--progress",
        default=None,
        help="Custom path to progress.json (defaults to <project>/plan/progress.json).",
    )
    parser.add_argument(
        "--image",
        default="agentic-pdm:latest",
        help="Docker image for task container execution (defaults to 'agentic-pdm:latest').",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run without human-in-the-loop review prompt (auto-accept grooming report).",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    raw_project = Path(args.project).resolve()

    # Support shorthand project names like "options" pointing to "projects/options"
    if not raw_project.exists():
        candidate = _orchestrator_dir.parent / "projects" / args.project
        if candidate.exists():
            raw_project = candidate.resolve()
        else:
            print(f"Error: Project directory '{args.project}' does not exist.")
            sys.exit(1)

    repo_root = raw_project
    progress_file = (
        Path(args.progress).resolve()
        if args.progress
        else repo_root / "plan" / "progress.json"
    )
    if not progress_file.exists():
        print(f"Error: progress.json not found at {progress_file}")
        sys.exit(1)

    logs_dir = progress_file.parent / "logs"
    telemetry = init_telemetry(logs_dir)

    image_name = args.image
    if image_name == "agentic-pdm:latest":
        proj_str = str(raw_project).lower()
        if "android" in proj_str or (raw_project / "build.gradle").exists() or (raw_project / "app" / "build.gradle").exists():
            image_name = "agentic-android:latest"
        elif ((raw_project / "firebase.json").exists() or "firebase" in proj_str) and (raw_project / "pyproject.toml").exists():
            image_name = "flex-worker:latest"
        elif "firebase" in proj_str or (raw_project / "firebase.json").exists():
            image_name = "agentic-firebase:latest"

    print("==================================================")
    print("🤖 Agentic LangGraph Orchestrator Starting")
    print(f"📁 Repository Root : {repo_root}")
    print(f"📋 Progress Plan   : {progress_file}")
    print(f"📊 Logs Directory  : {logs_dir}")
    print(f"🐳 Container Image : {image_name}")
    print("==================================================")

    # Validate model keys
    key_status = config.validate_keys(["orchestrator", "planner", "groomer", "reviewer", "coder"])
    print("\n🔑 Model Key Status:")
    for role, available in key_status.items():
        role_cfg = config.get_role_config(role)
        status_icon = "✅" if available else "⚠️ "
        print(f"  {status_icon} [{role.upper()}] Provider: {role_cfg.provider} ({role_cfg.model}) - Key Configured: {available}")

    if not any(key_status.values()):
        print("\n⚠️  Warning: No active model API keys found in environment or .env.")
        print("   Agents will run in deterministic fallback mode.")

    # Initialize workspace manager and graph
    is_interactive = not args.non_interactive and sys.stdin.isatty()
    workspace_mgr = WorkspaceManager(repo_root=repo_root, default_image=image_name)
    app = create_orchestrator_graph(
        repo_root=repo_root,
        progress_file=progress_file,
        workspace_manager=workspace_mgr,
        interactive=is_interactive,
    )

    print("\n🚀 Streaming LangGraph workflow execution...\n")
    final_state = {"logs": []}
    thread_cfg = {"configurable": {"thread_id": "orchestrator-main"}}
    stream_input = {"logs": []}

    try:
        while True:
            interrupted = False
            for event in app.stream(stream_input, thread_cfg if is_interactive else None):
                if "__interrupt__" in event:
                    interrupted = True
                    interrupt_data = event["__interrupt__"]
                    report = interrupt_data[0].value if interrupt_data else ""
                    print("\n" + str(report) + "\n")
                    print("Options: Press [Enter] or type 'accept' to proceed, or provide natural language instructions/decisions:")
                    try:
                        user_res = input("👉 Human Decision / Feedback: ").strip()
                    except KeyboardInterrupt:
                        print("\n🛑 Aborted by user.")
                        sys.exit(0)
                    except EOFError:
                        print("\n🛑 End of input received. Aborting.")
                        sys.exit(0)
                    stream_input = Command(resume=user_res if user_res else "accept")
                    break

                for node_name, state_update in event.items():
                    if not isinstance(state_update, dict):
                        continue
                    final_state.update(state_update)
                    now = datetime.datetime.now().strftime("%H:%M:%S")
                    if node_name == "groomer":
                        summary = state_update.get("grooming_summary", {})
                        decomp = summary.get("decompositions", [])
                        creds = summary.get("missing_credentials", [])
                        sanity = summary.get("sanity_issues", [])
                        print(
                            f"[{now}] 🧹 \033[1;33m[GROOMER]\033[0m Evaluated backlog: "
                            f"{len(decomp)} decomposition(s) proposed, {len(creds)} missing creds, {len(sanity)} sanity flags."
                        )
                    elif node_name == "human_review":
                        approved = state_update.get("groomer_approved", False)
                        status_str = "\033[1;32mAPPROVED\033[0m" if approved else "\033[1;33mREVISION REQUESTED\033[0m"
                        print(f"[{now}] 👤 \033[1;36m[HUMAN REVIEW]\033[0m Status: {status_str}")
                    elif node_name == "planner":
                        task_id = state_update.get("current_task_id", "")
                        if task_id:
                            task_spec = state_update.get("current_task", {})
                            title = task_spec.get("title", task_id)
                            branch = state_update.get("workspace_branch", "")
                            print(f"[{now}] 📋 \033[1;36m[PLANNER]\033[0m Assigned \033[1m{task_id}\033[0m ({title}) -> {branch}")
                        elif state_update.get("review_status") == "STALLED":
                            print(f"[{now}] 📋 \033[1;31m[PLANNER]\033[0m Plan STALLED: pending tasks have unsatisfied dependencies.")
                        else:
                            print(f"[{now}] 📋 \033[1;36m[PLANNER]\033[0m No remaining pending tasks.")
                    elif node_name == "code_writer":
                        attempts = state_update.get("attempt_count", 1)
                        diff = state_update.get("diff", "")
                        diff_summary = f"({len(diff.splitlines())} diff lines)" if diff else "(no diff)"
                        print(f"[{now}] 🛠️  \033[1;34m[WORKER]\033[0m Attempt {attempts} executed. {diff_summary}")
                    elif node_name == "reviewer":
                        status = state_update.get("review_status", "")
                        if status == "APPROVED":
                            badge = "\033[1;32m[APPROVED]\033[0m"
                        elif status == "BLOCKED":
                            badge = "\033[1;31m[BLOCKED - CIRCUIT BREAKER]\033[0m"
                        else:
                            badge = "\033[1;33m[REJECTED]\033[0m"
                        print(f"[{now}] 🔍 \033[1;35m[REVIEWER]\033[0m Decision: {badge}")

            if not interrupted:
                break
    except KeyboardInterrupt:
        print("\n🛑 Aborted by user.")
        sys.exit(0)

    print("\n==================================================")
    print("🏁 Orchestrator Execution Completed")
    print(f"Final Status: {final_state.get('review_status', 'UNKNOWN')}")
    print("\n📊 Multi-Stream Logs Available:")
    print(f"  - Orchestrator: {logs_dir / 'orchestrator.log'}")
    print(f"  - Worker Agent: {logs_dir / 'worker.log'}")
    print(f"  - Containers  : {logs_dir / 'container.log'}")
    print("==================================================")


if __name__ == "__main__":
    main()
