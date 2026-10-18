"""Plan management and atomic progress.json manipulations using jq."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_PROGRESS_FILE = "plan/progress.json"


def get_task_from_progress(
    task_id: str, progress_file: str | Path = DEFAULT_PROGRESS_FILE
) -> Optional[dict]:
    """Extract just the details of a specific task from progress.json using jq (with json fallback)."""
    p = Path(progress_file).resolve()
    if not p.exists():
        return None
    try:
        res = subprocess.run(
            ["jq", "--arg", "id", task_id, ".tasks[] | select(.id == $id)", str(p)],
            capture_output=True,
            text=True,
            check=True,
        )
        out = res.stdout.strip()
        if out:
            return json.loads(out)
    except Exception:
        pass

    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
            for t in data.get("tasks", []):
                if t.get("id") == task_id:
                    return t
    except Exception:
        pass
    return None


def run_jq_update_progress(
    task_id: str,
    progress_file: str | Path = DEFAULT_PROGRESS_FILE,
    status: Optional[str] = None,
    notes: Optional[str] = None,
) -> None:
    """Atomically update status and/or notes for a task in progress.json via jq."""
    p = Path(progress_file).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Progress file not found: {progress_file}")

    tmp_file = p.with_suffix(p.suffix + ".tmp")
    args = ["jq", "--arg", "id", task_id]
    filters = []
    if status is not None:
        args.extend(["--arg", "status", status])
        filters.append("(.tasks[] | select(.id == $id) | .status) = $status")
    if notes is not None:
        args.extend(["--arg", "notes", notes])
        filters.append("(.tasks[] | select(.id == $id) | .notes) = $notes")

    if not filters:
        return

    filter_expr = " | ".join(filters)
    args.append(filter_expr)
    args.append(str(p))

    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            subprocess.run(args, stdout=f, check=True)
        os.replace(tmp_file, p)
    except Exception:
        if tmp_file.exists():
            tmp_file.unlink(missing_ok=True)
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                if status is not None:
                    t["status"] = status
                if notes is not None:
                    t["notes"] = notes
                break
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_file, p)


def run_jq_update_status(
    task_id: str, new_status: str, progress_file: str | Path = DEFAULT_PROGRESS_FILE
) -> None:
    """Worker agents and orchestrator update status in progress.json via jq."""
    run_jq_update_progress(task_id=task_id, progress_file=progress_file, status=new_status)


def update_task_scratch_notes(
    task_id: str,
    notes: str,
    status: Optional[str] = None,
    progress_file: Optional[str | Path] = None,
    **kwargs: Any,
) -> None:
    """Update task notes (and optional status) in progress.json via jq."""
    p_file = progress_file or DEFAULT_PROGRESS_FILE
    p_path = Path(p_file).resolve()
    if p_path.exists():
        run_jq_update_progress(task_id=task_id, progress_file=p_path, status=status, notes=notes)


def read_task_spec(
    task_id: str,
    progress_file: Optional[str | Path] = None,
    **kwargs: Any,
) -> dict:
    """Read task specification from progress.json (sole source of truth)."""
    spec = {}
    p_file = progress_file or DEFAULT_PROGRESS_FILE
    p_path = Path(p_file).resolve()
    if p_path.exists():
        task_obj = get_task_from_progress(task_id, p_path)
        if task_obj:
            spec = dict(task_obj)

    if not spec:
        spec = {"id": task_id, "title": task_id, "requirements": [], "context": []}
    return spec


def _normalize_task_id(value: str) -> str:
    """Normalize a task id for fuzzy comparison (lowercase, alnum only)."""
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _id_tokens(value: str) -> set[str]:
    """Split a task id into lowercase word tokens."""
    return {t for t in re.split(r"[^a-z0-9]+", str(value).lower()) if t}


def _resolve_dependency(
    dep: str,
    task_ids: List[str],
    task_by_id: Dict[str, dict],
) -> Optional[str]:
    """Resolve a dependency id to a real task id, or None if unresolvable.

    Resolution order:
      1. Exact match.
      2. Case-insensitive exact match.
      3. Normalized (alnum-only) match.
      4. Unique substring match on normalized ids.
      5. Unique best token-overlap match (Jaccard-style), requiring a clear
         winner and at least half the dependency's tokens to match.
    """
    if dep in task_by_id:
        return dep

    lowered = {tid.lower(): tid for tid in task_ids}
    if dep.lower() in lowered:
        return lowered[dep.lower()]

    norm_dep = _normalize_task_id(dep)
    if not norm_dep:
        return None

    norm_map: Dict[str, List[str]] = {}
    for tid in task_ids:
        norm_map.setdefault(_normalize_task_id(tid), []).append(tid)

    if norm_dep in norm_map and len(norm_map[norm_dep]) == 1:
        return norm_map[norm_dep][0]

    # Unique substring match
    candidates = [
        tid for norm_tid, tids in norm_map.items()
        if norm_dep in norm_tid or norm_tid in norm_dep
        for tid in tids
    ]
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) == 1:
        return candidates[0]

    # Token-overlap scoring (handles renames like
    # "domain-data-model-database" -> "domain-data-model-definition")
    dep_tokens = _id_tokens(dep)
    if not dep_tokens:
        return None
    scored: List[tuple[float, str]] = []
    for tid in task_ids:
        tid_tokens = _id_tokens(tid)
        if not tid_tokens:
            continue
        overlap = len(dep_tokens & tid_tokens)
        if overlap == 0:
            continue
        score = overlap / len(dep_tokens | tid_tokens)
        scored.append((score, tid))

    if not scored:
        return None
    scored.sort(reverse=True)
    best_score, best_id = scored[0]
    # Require a clear winner and meaningful overlap
    if best_score < 0.5:
        return None
    if len(scored) > 1 and scored[1][0] == best_score:
        return None  # ambiguous tie -> do not guess
    return best_id


def validate_and_repair_dependencies(
    progress_file: str | Path = DEFAULT_PROGRESS_FILE,
) -> Dict[str, Any]:
    """Validate the task dependency graph and repair it in place.

    Detects and fixes:
      - Duplicate task ids (keeps the first occurrence).
      - Self-dependencies.
      - Dependencies on nonexistent task ids (fuzzy-resolved when unambiguous,
        otherwise dropped).
      - Dependency cycles (edges that close a cycle are dropped).

    Returns a report dict:
      {
        "ok": bool,               # True if no repairs were needed
        "repaired": bool,         # True if progress.json was rewritten
        "duplicates_removed": [...],
        "self_deps_removed": [...],
        "deps_remapped": [{"task": id, "from": old, "to": new}],
        "deps_dropped": [{"task": id, "dep": old}],
        "cycles_broken": [{"task": id, "dep": old}],
      }
    """
    p = Path(progress_file).resolve()
    report: Dict[str, Any] = {
        "ok": True,
        "repaired": False,
        "duplicates_removed": [],
        "self_deps_removed": [],
        "deps_remapped": [],
        "deps_dropped": [],
        "cycles_broken": [],
    }
    if not p.exists():
        return report

    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    tasks = data.get("tasks", [])

    # --- 1. Deduplicate task ids (keep first occurrence) ---
    seen: set[str] = set()
    deduped: List[dict] = []
    for task in tasks:
        tid = task.get("id")
        if tid in seen:
            report["duplicates_removed"].append(tid)
            continue
        seen.add(tid)
        deduped.append(task)
    tasks = deduped

    task_ids = [t["id"] for t in tasks]
    task_by_id = {t["id"]: t for t in tasks}

    # --- 2. Repair each task's depends_on ---
    for task in tasks:
        tid = task["id"]
        deps = task.get("depends_on", []) or []
        repaired_deps: List[str] = []
        for dep in deps:
            if dep == tid:
                report["self_deps_removed"].append(tid)
                continue
            if dep in task_by_id:
                if dep not in repaired_deps:
                    repaired_deps.append(dep)
                continue
            resolved = _resolve_dependency(dep, task_ids, task_by_id)
            if resolved and resolved != tid:
                report["deps_remapped"].append({"task": tid, "from": dep, "to": resolved})
                if resolved not in repaired_deps:
                    repaired_deps.append(resolved)
            else:
                report["deps_dropped"].append({"task": tid, "dep": dep})
        task["depends_on"] = repaired_deps

    # --- 3. Break dependency cycles (DFS) ---
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in task_ids}

    def _visit(node: str, stack: List[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for dep in list(task_by_id[node].get("depends_on", [])):
            if color.get(dep) == GRAY:
                # Back edge -> cycle. Drop this edge.
                task_by_id[node]["depends_on"] = [
                    d for d in task_by_id[node]["depends_on"] if d != dep
                ]
                report["cycles_broken"].append({"task": node, "dep": dep})
            elif color.get(dep) == WHITE:
                _visit(dep, stack)
        stack.pop()
        color[node] = BLACK

    for tid in task_ids:
        if color[tid] == WHITE:
            _visit(tid, [])

    repaired = any(
        report[k]
        for k in (
            "duplicates_removed",
            "self_deps_removed",
            "deps_remapped",
            "deps_dropped",
            "cycles_broken",
        )
    )

    if repaired:
        data["tasks"] = tasks
        tmp_prog = p.with_suffix(".tmp")
        with open(tmp_prog, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_prog, p)
        report["repaired"] = True
        report["ok"] = False

    return report


def apply_proposed_plan(
    progress_file: str | Path,
    proposed_plan: Dict[str, Any],
) -> None:
    """Applies human-approved decompositions and pinned decisions to the plan files."""
    if not proposed_plan or proposed_plan.get("applied"):
        return

    p_file = Path(progress_file).resolve()
    if not p_file.exists():
        return

    with open(p_file, "r", encoding="utf-8") as f:
        data = json.load(f)
        tasks = data.get("tasks", [])

    decompositions = proposed_plan.get("decompositions", {})
    pinned_decisions = proposed_plan.get("pinned_decisions", {})

    tasks_modified = False
    new_tasks = []
    replacement_map: Dict[str, str] = {}

    for task in tasks:
        task_id = task.get("id")
        if task_id in decompositions and task.get("status") == "pending":
            tasks_modified = True
            decomp_val = decompositions[task_id]
            if isinstance(decomp_val, list):
                # Direct array of task objects: id => obj[]
                subtasks = decomp_val
                if subtasks and not subtasks[0].get("depends_on") and task.get("depends_on"):
                    subtasks[0]["depends_on"] = list(task.get("depends_on", []))
                new_tasks.extend(subtasks)
                final_id = subtasks[-1]["id"] if subtasks else task_id
                replacement_map[task_id] = final_id
            elif isinstance(decomp_val, dict):
                subtasks = decomp_val.get("subtasks", [])
                new_tasks.extend(subtasks)
                replacement_map[task_id] = decomp_val.get("final_sub_id", task_id)
        else:
            new_tasks.append(task)

    if tasks_modified:
        # Update downstream dependencies
        for t in new_tasks:
            if "depends_on" in t:
                t["depends_on"] = [replacement_map.get(d, d) for d in t["depends_on"]]

    # Apply pinned decisions to tasks in progress.json
    current_tasks = new_tasks if tasks_modified else tasks
    decisions_modified = False

    for task_id, decision in pinned_decisions.items():
        target_ids = []
        if task_id in ("human_guidance", "general"):
            guidance_lower = str(decision).lower()
            for t in current_tasks:
                t_id = t["id"]
                t_text = f"{t_id} {t.get('title', '')} {' '.join(t.get('requirements', []))}".lower()
                keywords = [
                    w for w in re.findall(r"\b[a-zA-Z]{4,}\b", guidance_lower)
                    if w not in {"with", "that", "this", "from", "have", "will", "should", "using", "make"}
                ]
                if any(kw in t_text for kw in keywords):
                    target_ids.append(t_id)
        else:
            target_ids = [task_id]

        for tid in target_ids:
            matching_task = next((t for t in current_tasks if t.get("id") == tid), None)
            reqs = list(matching_task.get("requirements", [])) if matching_task else []
            if not reqs:
                spec = read_task_spec(tid, str(p_file))
                reqs = list(spec.get("requirements", []))

            decision_text = f"[Pinned Decision] {decision}"
            if decision_text not in reqs:
                updated_reqs = []
                for r in reqs:
                    if any(
                        kw in r.lower()
                        for kw in ["decide whether", "decide on", "choose and document"]
                    ) and any(opt in r.lower() for opt in ["room", "sqlite", "retrofit", "ktor"]):
                        updated_reqs.append(f"{r} (Resolved: {decision})")
                    else:
                        updated_reqs.append(r)
                updated_reqs.append(decision_text)

                if matching_task is not None:
                    matching_task["requirements"] = updated_reqs
                    decisions_modified = True

    if tasks_modified or decisions_modified:
        data["tasks"] = current_tasks
        tmp_prog = p_file.with_suffix(".tmp")
        with open(tmp_prog, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_prog, p_file)

    proposed_plan["applied"] = True
