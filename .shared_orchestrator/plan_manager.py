"""SQLite-only plan management helpers for orchestrator runtime."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from plan_store import PlanStore, derive_plan_id
from store import OrchestratorStore


DEFAULT_PLAN_ID = "default"


def _resolve_plan_id(plan_id: Optional[str]) -> str:
    if not plan_id:
        return DEFAULT_PLAN_ID
    return derive_plan_id(str(plan_id))


def _plan_store(store: Optional[OrchestratorStore] = None) -> PlanStore:
    return PlanStore(store=store)


def load_plan_data(
    plan_id: str = DEFAULT_PLAN_ID,
    store: Optional[OrchestratorStore] = None,
) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_plan_id(plan_id)
    ps = _plan_store(store)
    plan = ps.get_plan(resolved_id)
    if plan is None:
        return None
    return ps.export_to_dict(resolved_id)


def get_task_by_id(
    task_id: str,
    plan_id: str = DEFAULT_PLAN_ID,
    store: Optional[OrchestratorStore] = None,
) -> Optional[dict]:
    resolved_id = _resolve_plan_id(plan_id)
    return _plan_store(store).get_task(resolved_id, task_id)


def update_task_progress(
    task_id: str,
    plan_id: str = DEFAULT_PLAN_ID,
    status: Optional[str] = None,
    notes: Optional[str] = None,
    store: Optional[OrchestratorStore] = None,
) -> None:
    resolved_id = _resolve_plan_id(plan_id)
    _plan_store(store).update_task_status_and_notes(
        resolved_id,
        task_id,
        status=status,
        notes=notes,
        author="orchestrator",
    )


def update_task_status(
    task_id: str,
    new_status: str,
    plan_id: str = DEFAULT_PLAN_ID,
    store: Optional[OrchestratorStore] = None,
) -> None:
    update_task_progress(task_id, plan_id, status=new_status, store=store)


def update_task_scratch_notes(
    task_id: str,
    notes: str,
    status: Optional[str] = None,
    plan_id: Optional[str] = None,
    store: Optional[OrchestratorStore] = None,
    **kwargs: Any,
) -> None:
    eff_plan = plan_id or DEFAULT_PLAN_ID
    update_task_progress(task_id, eff_plan, status=status, notes=notes, store=store)


def read_task_spec(
    task_id: str,
    plan_id: Optional[str] = None,
    store: Optional[OrchestratorStore] = None,
    **kwargs: Any,
) -> dict:
    eff_plan = plan_id or DEFAULT_PLAN_ID
    task_obj = get_task_by_id(task_id, eff_plan, store=store)
    if task_obj:
        return dict(task_obj)
    return {"id": task_id, "title": task_id, "requirements": [], "context": []}


def _normalize_task_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _id_tokens(value: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", str(value).lower()) if t}


def _resolve_dependency(dep: str, task_ids: List[str], task_by_id: Dict[str, dict]) -> Optional[str]:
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

    candidates = [
        tid
        for norm_tid, tids in norm_map.items()
        if norm_dep in norm_tid or norm_tid in norm_dep
        for tid in tids
    ]
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) == 1:
        return candidates[0]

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
    if best_score < 0.5:
        return None
    if len(scored) > 1 and scored[1][0] == best_score:
        return None
    return best_id


def validate_and_repair_dependencies(
    plan_id: str = DEFAULT_PLAN_ID,
    store: Optional[OrchestratorStore] = None,
) -> Dict[str, Any]:
    resolved_id = _resolve_plan_id(plan_id)
    ps = _plan_store(store)
    data = ps.export_to_dict(resolved_id) if ps.get_plan(resolved_id) is not None else None
    report: Dict[str, Any] = {
        "ok": True,
        "repaired": False,
        "duplicates_removed": [],
        "self_deps_removed": [],
        "deps_remapped": [],
        "deps_dropped": [],
        "cycles_broken": [],
    }
    if data is None:
        return report

    tasks = data.get("tasks", [])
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

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in task_ids}

    def _visit(node: str, stack: List[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for dep in list(task_by_id[node].get("depends_on", [])):
            if color.get(dep) == GRAY:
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
        if ps.get_plan(resolved_id) is None:
            ps.upsert_plan(resolved_id, project=resolved_id)
        ps.replace_plan_tasks(resolved_id, tasks, author="dependency_repair")
        report["repaired"] = True
        report["ok"] = False

    return report


def apply_proposed_plan(
    plan_id: str,
    proposed_plan: Dict[str, Any],
    store: Optional[OrchestratorStore] = None,
) -> Dict[str, List[str]]:
    """Apply groomer decompositions and pinned decisions to SQLite.

    Returns a mapping of `{parent_task_id: [subtask_ids...]}` for any decomposed tasks.
    """
    expanded_map: Dict[str, List[str]] = {}
    if not proposed_plan or proposed_plan.get("applied"):
        return expanded_map

    resolved_id = _resolve_plan_id(plan_id)
    ps = _plan_store(store)
    if ps.get_plan(resolved_id) is None:
        return expanded_map

    tasks = ps.list_tasks(resolved_id)
    decompositions = proposed_plan.get("decompositions", {})
    pinned_decisions = proposed_plan.get("pinned_decisions", {})

    tasks_modified = False
    new_tasks: List[Dict[str, Any]] = []
    replacement_map: Dict[str, str] = {}

    for task in tasks:
        task_id = task.get("id")
        if task_id in decompositions and task.get("status") == "pending":
            tasks_modified = True
            decomp_val = decompositions[task_id]
            if isinstance(decomp_val, list):
                subtasks = decomp_val
                if subtasks and not subtasks[0].get("depends_on") and task.get("depends_on"):
                    subtasks[0]["depends_on"] = list(task.get("depends_on", []))
                new_tasks.extend(subtasks)
                replacement_map[task_id] = subtasks[-1]["id"] if subtasks else task_id
                expanded_map[task_id] = [s["id"] for s in subtasks if s.get("id")]
            elif isinstance(decomp_val, dict):
                subtasks = decomp_val.get("subtasks", [])
                new_tasks.extend(subtasks)
                replacement_map[task_id] = decomp_val.get("final_sub_id", task_id)
                expanded_map[task_id] = [s["id"] for s in subtasks if s.get("id")]
        else:
            new_tasks.append(task)

    if tasks_modified:
        for t in new_tasks:
            if "depends_on" in t:
                t["depends_on"] = [replacement_map.get(d, d) for d in t["depends_on"]]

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
                    w
                    for w in re.findall(r"\b[a-zA-Z]{4,}\b", guidance_lower)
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
                spec = read_task_spec(tid, resolved_id, store=store)
                reqs = list(spec.get("requirements", []))

            decision_text = f"[Pinned Decision] {decision}"
            if decision_text not in reqs:
                updated_reqs = []
                for r in reqs:
                    if any(
                        kw in r.lower()
                        for kw in ["decide whether", "decide on", "choose and document"]
                    ) and any(
                        opt in r.lower() for opt in ["room", "sqlite", "retrofit", "ktor"]
                    ):
                        updated_reqs.append(f"{r} (Resolved: {decision})")
                    else:
                        updated_reqs.append(r)
                updated_reqs.append(decision_text)
                if matching_task is not None:
                    matching_task["requirements"] = updated_reqs
                    decisions_modified = True

    if tasks_modified or decisions_modified:
        ps.replace_plan_tasks(resolved_id, current_tasks, author="groomer")

    proposed_plan["applied"] = True
    return expanded_map
