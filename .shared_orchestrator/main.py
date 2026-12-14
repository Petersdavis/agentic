"""CLI Entrypoint for the agentic LangGraph Orchestrator.

Usage:
    python .shared_orchestrator/main.py                  # Interactive project selection & planning
    python .shared_orchestrator/main.py [PROJECT_PATH]   # Target specific project
    pdm run python .shared_orchestrator/main.py projects/options --non-interactive
"""

from __future__ import annotations

import argparse
import datetime
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

# Ensure .shared_orchestrator is in sys.path
_orchestrator_dir = Path(__file__).resolve().parent
if str(_orchestrator_dir) not in sys.path:
    sys.path.insert(0, str(_orchestrator_dir))

from config import config
from graph import create_orchestrator_graph
from langgraph.types import Command
from observability import (
    init_tracing,
    new_conversation_id,
    new_thread_id,
    start_span,
)
from planning_agent import PlanningAgent
from project_registry import (
    ProjectRegistry,
    format_pending_tasks_summary,
    infer_default_docker_image,
)
from telemetry import init_telemetry
from workspace import WorkspaceManager


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Autonomous LangGraph Multi-Project Orchestrator"
    )
    parser.add_argument(
        "project",
        nargs="?",
        default=None,
        help="Optional path or name of the project to orchestrate (e.g. 'options', 'projects/options', or '.'). Omit for interactive project selection.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Custom path to the primary SQLite store (defaults to <workspace_root>/plan/orchestrator.db).",
    )
    parser.add_argument(
        "--image",
        default="agentic-pdm:latest",
        help="Docker image for task container execution (defaults to 'agentic-pdm:latest').",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Enter interactive planning mode immediately after selecting the project.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run without interactive project/planning prompts or human-in-the-loop review.",
    )
    return parser.parse_args(argv)


def resolve_or_select_project(
    registry: ProjectRegistry,
    requested_project: Optional[str] = None,
    *,
    interactive: bool = True,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """Resolve an explicit project target or guide the user through selecting/creating one."""
    projects = registry.discover_projects(include_root=True)

    if requested_project:
        by_reg = registry.get_project(requested_project)
        if by_reg is not None and Path(by_reg["path"]).exists():
            return by_reg

        raw_path = Path(requested_project).resolve()
        if not raw_path.exists():
            candidate = registry.workspace_root / "projects" / requested_project
            if candidate.exists():
                raw_path = candidate.resolve()
            else:
                raise FileNotFoundError(
                    f"Project directory '{requested_project}' does not exist."
                )

        existing_by_path = registry.get_project_by_path(raw_path)
        if existing_by_path is not None:
            return existing_by_path
        return registry.register_project(name=raw_path.name, path=raw_path, sync_plan=True)

    if not interactive:
        root_proj = registry.get_project_by_path(registry.workspace_root)
        if root_proj is not None:
            return root_proj
        return registry.register_project(
            name=registry.workspace_root.name,
            path=registry.workspace_root,
            sync_plan=True,
        )

    output_fn("==================================================")
    output_fn("🗂️  Select a Project or Create a New One")
    output_fn("==================================================")
    for idx, proj in enumerate(projects, start=1):
        pending = proj.get("pending_count", 0)
        done = proj.get("done_count", 0)
        output_fn(
            f"  [{idx}] {proj['name']} — {pending} pending, {done} done ({proj['path']})"
        )
    output_fn("  [c] Create a new project")

    while True:
        choice = input_fn("\n👉 Enter project number, project name, or 'c' to create new: ").strip()
        if choice.lower() in {"c", "new", "create"}:
            new_name = input_fn("New project name: ").strip()
            if not new_name:
                output_fn("Project name cannot be empty.")
                continue
            new_desc = input_fn("Short project description (optional): ").strip()
            created = registry.create_project(new_name, description=new_desc)
            output_fn(f"✨ Created and registered project '{created['name']}' at {created['path']}.")
            return created

        if choice.isdigit():
            sel_idx = int(choice) - 1
            if 0 <= sel_idx < len(projects):
                return projects[sel_idx]

        by_name = registry.get_project(choice)
        if by_name is not None:
            return by_name

        if not choice and projects:
            return projects[0]

        output_fn(f"Unrecognized selection '{choice}'. Please choose 1-{len(projects)} or 'c'.")


def review_pending_and_prompt_action(
    registry: ProjectRegistry,
    planning_agent: PlanningAgent,
    project: Dict[str, Any],
    *,
    interactive: bool = True,
    force_plan: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> bool:
    """Display SQLite pending tasks and prompt whether to execute pending work or plan interactively.

    Returns True if orchestrator execution should proceed, False if the user exits after planning/review.
    """
    pending_tasks = registry.get_pending_tasks(project["id"])
    output_fn(f"\n📋 Pending Tasks for '{project['name']}' ({len(pending_tasks)} pending):")
    output_fn(format_pending_tasks_summary(pending_tasks))

    if not interactive:
        return True

    if force_plan:
        planning_agent.run_interactive_planning(
            project, input_fn=input_fn, output_fn=output_fn
        )
        pending_tasks = registry.get_pending_tasks(project["id"])
        output_fn(f"\n📋 Updated Pending Tasks for '{project['name']}' ({len(pending_tasks)} pending):")
        output_fn(format_pending_tasks_summary(pending_tasks))
        if not pending_tasks:
            return False
        go = input_fn("\n👉 Begin orchestrator execution on pending tasks now? [Y/n]: ").strip().lower()
        return go in {"", "y", "yes", "1", "run", "start"}

    output_fn("\nChoose next action:")
    output_fn("  [1] Begin work on pending tasks")
    output_fn("  [2] Enter interactive planning flow for future work")
    output_fn("  [q] Quit")
    default_hint = "1" if pending_tasks else "2"
    choice = input_fn(f"👉 Action [default: {default_hint}]: ").strip().lower()
    if not choice:
        choice = default_hint

    if choice in {"q", "quit", "exit"}:
        return False

    if choice in {"2", "p", "plan", "planning"}:
        planning_agent.run_interactive_planning(
            project, input_fn=input_fn, output_fn=output_fn
        )
        pending_tasks = registry.get_pending_tasks(project["id"])
        output_fn(f"\n📋 Updated Pending Tasks for '{project['name']}' ({len(pending_tasks)} pending):")
        output_fn(format_pending_tasks_summary(pending_tasks))
        if not pending_tasks:
            return False
        go = input_fn("\n👉 Begin orchestrator execution on pending tasks now? [Y/n]: ").strip().lower()
        return go in {"", "y", "yes", "1", "run", "start"}

    return True


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    workspace_root: Optional[Path] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    graph_factory: Callable[..., Any] = create_orchestrator_graph,
    force_interactive: Optional[bool] = None,
) -> Dict[str, Any]:
    """Execute the full CLI lifecycle (project selection -> task review / planning -> orchestrator)."""
    args = parse_args(argv)
    ws_root = (workspace_root or _orchestrator_dir.parent).resolve()
    is_interactive = (
        force_interactive
        if force_interactive is not None
        else (not args.non_interactive and sys.stdin.isatty())
    )

    registry = ProjectRegistry(db_path=args.db, workspace_root=ws_root)
    planning_agent = PlanningAgent(registry.plan_store)

    try:
        selected_project = resolve_or_select_project(
            registry,
            args.project,
            interactive=is_interactive,
            input_fn=input_fn,
            output_fn=output_fn,
        )
    except FileNotFoundError as exc:
        output_fn(f"Error: {exc}")
        sys.exit(1)

    repo_root = Path(selected_project["path"]).resolve()
    plan_id = selected_project.get("plan_id") or selected_project["id"]
    has_sqlite_plan = registry.plan_store.get_plan(plan_id) is not None
    if not has_sqlite_plan:
        output_fn(f"Error: SQLite plan not found for project '{selected_project['name']}' ({plan_id}).")
        sys.exit(1)

    should_execute = review_pending_and_prompt_action(
        registry,
        planning_agent,
        selected_project,
        interactive=is_interactive,
        force_plan=args.plan,
        input_fn=input_fn,
        output_fn=output_fn,
    )
    if not should_execute:
        output_fn("👋 Exiting without launching orchestrator execution.")
        return {"review_status": "SKIPPED", "selected_project": selected_project}

    logs_dir = repo_root / "plan" / "logs"
    init_telemetry(logs_dir)
    init_tracing()

    image_name = args.image
    if image_name == "agentic-pdm:latest":
        image_name = selected_project.get("default_image") or infer_default_docker_image(repo_root)

    output_fn("==================================================")
    output_fn("🤖 Agentic LangGraph Orchestrator Starting")
    output_fn(f"📁 Repository Root : {repo_root}")
    output_fn(f"📋 Plan ID         : {plan_id}")
    output_fn(f"🗄️  SQLite Store    : {registry.store.db_path}")
    output_fn(f"📊 Logs Directory  : {logs_dir}")
    output_fn(f"🐳 Container Image : {image_name}")
    output_fn("==================================================")

    key_status = config.validate_keys(["orchestrator", "planner", "groomer", "reviewer", "coder"])
    output_fn("\n🔑 Model Key Status:")
    for role, available in key_status.items():
        role_cfg = config.get_role_config(role)
        status_icon = "✅" if available else "⚠️ "
        output_fn(
            f"  {status_icon} [{role.upper()}] Provider: {role_cfg.provider} ({role_cfg.model}) - Key Configured: {available}"
        )

    if not any(key_status.values()):
        output_fn("\n⚠️  Warning: No active model API keys found in environment or .env.")
        output_fn("   Agents will run in deterministic fallback mode.")

    workspace_mgr = WorkspaceManager(repo_root=repo_root, default_image=image_name)
    app = graph_factory(
        repo_root=repo_root,
        plan_id=plan_id,
        workspace_manager=workspace_mgr,
        interactive=is_interactive,
        store=registry.store,
    )

    output_fn("\n🚀 Streaming LangGraph workflow execution...\n")
    final_state: Dict[str, Any] = {"logs": []}
    # Unique thread_id per CLI execution so each run is a distinct trace.
    thread_id = new_thread_id(selected_project["id"])
    conversation_id = new_conversation_id(f"orchestrator-{selected_project['id']}")
    thread_cfg = {"configurable": {"thread_id": thread_id}}
    stream_input: Any = {
        "logs": [],
        "thread_id": thread_id,
        "conversation_id": conversation_id,
    }
    output_fn(f"🧵 Thread ID       : {thread_id}")
    output_fn(f"💬 Conversation ID : {conversation_id}")

    try:
        while True:
            interrupted = False
            for event in app.stream(stream_input, thread_cfg if is_interactive else None):
                if "__interrupt__" in event:
                    interrupted = True
                    interrupt_data = event["__interrupt__"]
                    report = interrupt_data[0].value if interrupt_data else ""
                    output_fn("\n" + str(report) + "\n")
                    output_fn(
                        "Options: Press [Enter] or type 'accept' to proceed, or provide natural language instructions/decisions:"
                    )
                    # Human-wait segment span: captures how long the agent
                    # blocked waiting for human input within this conversation.
                    with start_span(
                        "human.wait",
                        attributes={
                            "agent.conversation_id": conversation_id,
                            "agent.thread_id": thread_id,
                            "human.wait.kind": "orchestrator_interrupt",
                        },
                    ):
                        try:
                            user_res = input_fn("👉 Human Decision / Feedback: ").strip()
                        except KeyboardInterrupt:
                            output_fn("\n🛑 Aborted by user.")
                            sys.exit(0)
                        except EOFError:
                            output_fn("\n🛑 End of input received. Aborting.")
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
                        output_fn(
                            f"[{now}] 🧹 \033[1;33m[GROOMER]\033[0m Evaluated backlog: "
                            f"{len(decomp)} decomposition(s) proposed, {len(creds)} missing creds, {len(sanity)} sanity flags."
                        )
                    elif node_name == "human_review":
                        approved = state_update.get("groomer_approved", False)
                        status_str = "\033[1;32mAPPROVED\033[0m" if approved else "\033[1;33mREVISION REQUESTED\033[0m"
                        output_fn(f"[{now}] 👤 \033[1;36m[HUMAN REVIEW]\033[0m Status: {status_str}")
                    elif node_name == "planner":
                        task_id = state_update.get("current_task_id", "")
                        if task_id:
                            task_spec = state_update.get("current_task", {})
                            title = task_spec.get("title", task_id)
                            branch = state_update.get("workspace_branch", "")
                            skills = state_update.get("suggested_skills") or []
                            skill_str = f" [skills: {', '.join(skills)}]" if skills else ""
                            output_fn(f"[{now}] 📋 \033[1;36m[PLANNER]\033[0m Assigned \033[1m{task_id}\033[0m ({title}) -> {branch}{skill_str}")
                        elif state_update.get("review_status") == "STALLED":
                            output_fn(f"[{now}] 📋 \033[1;31m[PLANNER]\033[0m Plan STALLED: pending tasks have unsatisfied dependencies.")
                        else:
                            output_fn(f"[{now}] 📋 \033[1;36m[PLANNER]\033[0m No remaining pending tasks.")
                    elif node_name == "code_writer":
                        attempts = state_update.get("attempt_count", 1)
                        diff = state_update.get("diff", "")
                        diff_summary = f"({len(diff.splitlines())} diff lines)" if diff else "(no diff)"
                        output_fn(f"[{now}] 🛠️  \033[1;34m[WORKER]\033[0m Attempt {attempts} executed. {diff_summary}")
                    elif node_name == "memory_agent":
                        mem_logs = state_update.get("logs", [])
                        if mem_logs and "[Memory Agent]" in mem_logs[-1]:
                            output_fn(f"[{now}] 🧠 \033[1;32m[MEMORY]\033[0m {mem_logs[-1]}")
                    elif node_name == "reviewer":
                        status = state_update.get("review_status", "")
                        if status == "APPROVED":
                            badge = "\033[1;32m[APPROVED]\033[0m"
                        elif status == "BLOCKED":
                            badge = "\033[1;31m[BLOCKED - CIRCUIT BREAKER]\033[0m"
                        else:
                            badge = "\033[1;33m[REJECTED]\033[0m"
                        output_fn(f"[{now}] 🔍 \033[1;35m[REVIEWER]\033[0m Decision: {badge}")

            if not interrupted:
                break
    except KeyboardInterrupt:
        output_fn("\n🛑 Aborted by user.")
        sys.exit(0)

    output_fn("\n==================================================")
    output_fn("🏁 Orchestrator Execution Completed")
    output_fn(f"Final Status: {final_state.get('review_status', 'UNKNOWN')}")
    output_fn("\n📊 Multi-Stream Logs Available:")
    output_fn(f"  - Orchestrator: {logs_dir / 'orchestrator.log'}")
    output_fn(f"  - Worker Agent: {logs_dir / 'worker.log'}")
    output_fn(f"  - Containers  : {logs_dir / 'container.log'}")
    output_fn("==================================================")
    final_state["selected_project"] = selected_project
    return final_state


def main() -> None:
    run_cli()


if __name__ == "__main__":
    main()
