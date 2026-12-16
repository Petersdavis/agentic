"""Minimal-context memory curation agent for orchestration log discoveries.

Operates strictly on:
  1. Structured `[MEMORY]` candidate objects parsed from worker / orchestrator logs.
  2. Top-K nearest existing memories retrieved via `sqlite-vec` cosine search.

Never receives repository files, git diffs, or multi-turn worker chat histories.
"""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from config import config
from memory import (
    VALID_MEMORY_CATEGORIES,
    CandidateMemory,
    MemorySubsystem,
    parse_structured_memories_from_logs,
)
from models import get_model_for_role, load_role_prompt


@dataclass
class MemoryCurationDecision:
    """Decision emitted by the minimal-context memory curator."""

    action: str  # "CREATE" | "UPDATE" | "NOOP"
    target_memory_id: Optional[str] = None
    category: str = "discovery"
    summary: str = ""
    content: str = ""
    tags: List[str] = field(default_factory=list)
    reason: str = ""
    similarity_score: Optional[float] = None


@dataclass
class MemoryActionResult:
    """Outcome of reconciling a single candidate discovery against the memory store."""

    action: str  # "CREATE" | "UPDATE" | "NOOP"
    memory_id: str
    version: int
    similarity_score: Optional[float]
    reason: str
    candidate: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


DecisionCallback = Callable[
    [CandidateMemory, Sequence[Dict[str, Any]], str],
    Optional[MemoryCurationDecision],
]


def build_minimal_curation_prompt(
    candidate: CandidateMemory,
    neighbors: Sequence[Dict[str, Any]],
) -> str:
    """Construct the strictly bounded minimal-context prompt for memory curation."""
    cand_payload = {
        "category": candidate.category,
        "summary": candidate.summary,
        "content": candidate.content,
        "tags": candidate.tags,
        "scope": candidate.scope,
    }
    neighbor_payload = [
        {
            "id": n["id"],
            "category": n.get("category", "discovery"),
            "summary": n.get("summary", ""),
            "content": n.get("content", ""),
            "tags": n.get("tags", []),
            "version": n.get("version", 1),
            "similarity": round(float(n.get("similarity", 0.0)), 4),
        }
        for n in neighbors
    ]
    return (
        "CANDIDATE MEMORY:\n"
        f"{json.dumps(cand_payload, indent=2)}\n\n"
        "NEAREST EXISTING MEMORIES:\n"
        f"{json.dumps(neighbor_payload, indent=2)}\n"
    )


def _merge_memory_content(existing_content: str, new_content: str) -> str:
    existing_clean = existing_content.strip()
    new_clean = new_content.strip()
    if not existing_clean:
        return new_clean
    if new_clean.lower() in existing_clean.lower():
        return existing_clean
    if existing_clean.lower() in new_clean.lower():
        return new_clean
    sep = "" if existing_clean.endswith((".", "!", "?")) else "."
    return f"{existing_clean}{sep} {new_clean}"


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw_text, re.DOTALL | re.IGNORECASE)
    candidate_str = fenced.group(1) if fenced else raw_text.strip()
    if not fenced:
        brace_match = re.search(r"\{.*\}", candidate_str, re.DOTALL)
        if brace_match:
            candidate_str = brace_match.group(0)
    try:
        parsed = json.loads(candidate_str)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


class MinimalContextMemoryAgent:
    """Parses structured log discoveries, embeds candidates, and curates SQLite memories."""

    def __init__(
        self,
        memory_subsystem: MemorySubsystem,
        *,
        top_k: int = 3,
        update_threshold: float = 0.84,
        duplicate_threshold: float = 0.988,
        decision_fn: Optional[DecisionCallback] = None,
    ) -> None:
        self.memory = memory_subsystem
        self.top_k = top_k
        self.update_threshold = update_threshold
        self.duplicate_threshold = duplicate_threshold
        self.decision_fn = decision_fn

    def wrap_prompt(
        self,
        prompt: str,
        *,
        node_id: str = "",
        role: str = "agent",
        state: Optional[Dict[str, Any]] = None,
        project: str = "default",
    ) -> str:
        """Return ``[system prompt + memories + request]`` for any agent node.

        The memory agent is the single prompt-enrichment boundary for the
        orchestrator.  It receives the node's fully rendered prompt, retrieves
        task-relevant memories for the active project, and returns a stable
        envelope that keeps the original system instructions first, the
        retrieved memories second, and the node request last.
        """
        rendered = str(prompt or "").strip()
        if not rendered:
            return rendered

        state = dict(state or {})
        task_spec = state.get("current_task") or {}
        memories: List[Dict[str, Any]] = []
        try:
            if task_spec:
                memories = self.memory.retrieve_for_task(
                    task_spec,
                    project=str(project or "default"),
                    top_k=self.top_k,
                )
            elif state.get("memory_context"):
                memories = list(state.get("retrieved_memories") or [])
        except Exception:  # noqa: BLE001 - prompt wrapping is best effort
            memories = list(state.get("retrieved_memories") or [])

        memory_block = ""
        if memories:
            try:
                from memory import format_memories_for_prompt

                memory_block = format_memories_for_prompt(memories)
            except Exception:  # noqa: BLE001
                memory_block = "\n".join(
                    f"- [{str(m.get('category', 'discovery')).upper()}] "
                    f"{str(m.get('summary') or m.get('content') or '').strip()}"
                    for m in memories
                )
        elif state.get("memory_context"):
            memory_block = str(state.get("memory_context") or "").strip()

        sections = [
            "## SYSTEM PROMPT",
            rendered,
            "## RETRIEVED MEMORIES",
            memory_block or "No relevant project memories were retrieved.",
            "## REQUEST",
            f"Node: {node_id or 'unknown'}\nRole: {role or 'agent'}\n"
            "Execute the node request using the system prompt and memories above.",
        ]
        return "\n\n".join(sections)

    def _decide_with_llm(
        self,
        candidate: CandidateMemory,
        neighbors: Sequence[Dict[str, Any]],
        minimal_prompt: str,
    ) -> Optional[MemoryCurationDecision]:
        """Ask the memory-curator LLM to decide CREATE/UPDATE/NOOP.

        The prompt is the curator role prompt plus the bounded minimal-context
        payload (candidate + nearest neighbours).  When no LLM is configured
        (offline / tests) this returns ``None`` so the deterministic reconciler
        takes over.
        """
        if not config.validate_keys(["memory"]).get("memory", False):
            return None
        try:
            sys_prompt = load_role_prompt("memory")
            model = get_model_for_role("memory", temperature=0.0)
            try:
                from telemetry import (
                    record_token_usage as _record_usage,
                    resolve_model_name as _resolve_model_name,
                    start_span as _start_span,
                )
            except Exception:  # noqa: BLE001
                _start_span = None  # type: ignore[assignment]
                _record_usage = None  # type: ignore[assignment]
                _resolve_model_name = None  # type: ignore[assignment]

            _memory_model = _resolve_model_name("memory", model) if _resolve_model_name else None
            if _start_span is not None:
                with _start_span(
                    "llm.request",
                    kind="client",
                    attributes={
                        "llm.role": "memory",
                        "llm.model": _memory_model,
                    },
                ) as _span:
                    resp = model.invoke([("system", sys_prompt), ("human", minimal_prompt)])
                    if _record_usage is not None:
                        _record_usage(_span, resp, model=_memory_model)
            else:
                resp = model.invoke([("system", sys_prompt), ("human", minimal_prompt)])
            raw_text = str(resp.content) if hasattr(resp, "content") else str(resp)
            try:
                from telemetry import log_agent_event as _log_agent_event

                _log_agent_event(
                    agent="memory",
                    stream="memory",
                    model=_memory_model,
                    response=resp,
                )
            except Exception:  # noqa: BLE001
                pass
            return self.parse_decision(raw_text, candidate, neighbors)
        except Exception:
            return None

    def parse_decision(
        self,
        raw_text: str,
        candidate: CandidateMemory,
        neighbors: Sequence[Dict[str, Any]],
    ) -> Optional[MemoryCurationDecision]:
        """Parse a curator LLM reply into a :class:`MemoryCurationDecision`.

        This is the deterministic half of :meth:`_decide_with_llm` and is what
        the generic ``llm_prompt`` verb calls: the verb renders the prompt and
        invokes the LLM, then hands the raw reply here so the curation rules
        (action normalization, neighbour targeting, category/tag validation)
        live in exactly one place.
        """
        try:
            obj = _extract_json_object(raw_text)
            if not obj:
                return None

            action = str(obj.get("action", "")).strip().upper()
            if action == "SKIP":
                action = "NOOP"
            if action not in ("CREATE", "UPDATE", "NOOP"):
                return None

            neighbor_by_id = {str(n["id"]): n for n in neighbors}
            target_id = obj.get("target_memory_id")
            target_id_str = str(target_id).strip() if target_id else None
            if action in ("UPDATE", "NOOP"):
                if not target_id_str or target_id_str not in neighbor_by_id:
                    if neighbors:
                        target_id_str = str(neighbors[0]["id"])
                    else:
                        action = "CREATE"
                        target_id_str = None

            sim_score = (
                float(neighbor_by_id[target_id_str]["similarity"])
                if (target_id_str and target_id_str in neighbor_by_id)
                else (float(neighbors[0]["similarity"]) if neighbors else None)
            )
            cat_raw = str(obj.get("category") or candidate.category).strip().lower()
            category = cat_raw if cat_raw in VALID_MEMORY_CATEGORIES else candidate.category
            content = str(obj.get("content") or candidate.content).strip() or candidate.content
            summary = str(obj.get("summary") or candidate.summary or content[:140]).strip()
            raw_tags = obj.get("tags")
            tags = (
                [str(t).strip() for t in raw_tags if str(t).strip()]
                if isinstance(raw_tags, list)
                else list(candidate.tags)
            )
            reason = str(obj.get("reason") or "Curated by minimal-context memory LLM").strip()

            return MemoryCurationDecision(
                action=action,
                target_memory_id=target_id_str,
                category=category,
                summary=summary,
                content=content,
                tags=tags,
                reason=reason,
                similarity_score=sim_score,
            )
        except Exception:
            return None

    def curate_logs(
        self,
        log_text: str,
        *,
        project: str = "default",
        task_id: Optional[str] = None,
        attempt: Optional[int] = None,
        log_stream: str = "worker.log",
        source_type: str = "worker_log",
        telemetry: Optional[Any] = None,
        decision_fn: Optional[DecisionCallback] = None,
    ) -> List[MemoryActionResult]:
        """Curate every ``[MEMORY]`` candidate found in ``log_text``.

        This is the entry point used by the generic ``llm_prompt`` verb: the
        verb renders the curator prompt and calls the LLM, then hands the raw
        reply to :meth:`parse_decision`; this method owns the deterministic
        parse -> reconcile -> persist pipeline so the curation rules are not
        duplicated in a node-specific helper.
        """
        candidates = parse_structured_memories_from_logs(log_text)
        if not candidates:
            return []

        outcomes: List[MemoryActionResult] = []
        for cand in candidates:
            outcomes.append(
                self.reconcile_candidate(
                    cand,
                    project=project,
                    task_id=task_id,
                    attempt=attempt,
                    log_stream=log_stream,
                    source_type=source_type,
                    telemetry=telemetry,
                    decision_fn=decision_fn,
                )
            )
        return outcomes

    def _decide_deterministically(
        self,
        candidate: CandidateMemory,
        neighbors: Sequence[Dict[str, Any]],
    ) -> MemoryCurationDecision:
        if not neighbors:
            return MemoryCurationDecision(
                action="CREATE",
                category=candidate.category,
                summary=candidate.summary or candidate.content[:140],
                content=candidate.content,
                tags=list(candidate.tags),
                reason="No existing semantic neighbors found; creating new memory.",
                similarity_score=None,
            )

        best = neighbors[0]
        best_id = str(best["id"])
        sim = float(best.get("similarity", 0.0))
        norm_cand = " ".join(candidate.content.lower().split())
        norm_best = " ".join(str(best.get("content", "")).lower().split())

        if norm_cand == norm_best or sim >= self.duplicate_threshold:
            return MemoryCurationDecision(
                action="NOOP",
                target_memory_id=best_id,
                category=str(best.get("category", candidate.category)),
                summary=str(best.get("summary", candidate.summary)),
                content=str(best.get("content", candidate.content)),
                tags=list(dict.fromkeys(list(best.get("tags", [])) + list(candidate.tags))),
                reason=f"Near-duplicate of existing memory '{best_id}' (similarity={sim:.3f}).",
                similarity_score=sim,
            )

        if sim >= self.update_threshold:
            merged_content = _merge_memory_content(str(best.get("content", "")), candidate.content)
            merged_tags = list(dict.fromkeys(list(best.get("tags", [])) + list(candidate.tags)))
            return MemoryCurationDecision(
                action="UPDATE",
                target_memory_id=best_id,
                category=candidate.category or str(best.get("category", "discovery")),
                summary=candidate.summary or str(best.get("summary", "")) or merged_content[:140],
                content=merged_content,
                tags=merged_tags,
                reason=f"High semantic similarity ({sim:.3f}) to '{best_id}'; updating existing memory.",
                similarity_score=sim,
            )

        return MemoryCurationDecision(
            action="CREATE",
            category=candidate.category,
            summary=candidate.summary or candidate.content[:140],
            content=candidate.content,
            tags=list(candidate.tags),
            reason=f"Nearest neighbor '{best_id}' below update threshold (similarity={sim:.3f}); creating new memory.",
            similarity_score=sim,
        )

    def reconcile_candidate(
        self,
        candidate: CandidateMemory,
        *,
        project: str = "default",
        task_id: Optional[str] = None,
        attempt: Optional[int] = None,
        log_stream: str = "worker.log",
        source_type: str = "worker_log",
        telemetry: Optional[Any] = None,
        decision_fn: Optional[DecisionCallback] = None,
    ) -> MemoryActionResult:
        """Embed a single candidate, retrieve nearest neighbors, and execute CREATE/UPDATE/NOOP.

        ``decision_fn`` overrides the agent-level callback for this call; it is
        how the generic ``llm_prompt`` verb feeds an already-parsed LLM decision
        into the deterministic reconciler.
        """
        cand_vec = self.memory.embedder.embed_passage(candidate.content)
        neighbors = self.memory.search_similar(
            cand_vec,
            project=project,
            include_global=True,
            top_k=self.top_k,
            min_similarity=-1.0,
        )
        minimal_prompt = build_minimal_curation_prompt(candidate, neighbors)

        decision: Optional[MemoryCurationDecision] = None
        callback = decision_fn or self.decision_fn
        if callback is not None:
            decision = callback(candidate, neighbors, minimal_prompt)
        if decision is None:
            decision = self._decide_with_llm(candidate, neighbors, minimal_prompt)
        if decision is None:
            decision = self._decide_deterministically(candidate, neighbors)

        provenance = {
            "source_type": source_type,
            "project": project,
            "task_id": task_id,
            "attempt": attempt,
            "log_stream": log_stream,
            "raw_excerpt": candidate.raw_excerpt or candidate.content[:300],
        }

        if decision.action == "NOOP" and decision.target_memory_id:
            existing = self.memory.store.get_memory(decision.target_memory_id)
            if existing is not None:
                self.memory.store.add_provenance(
                    decision.target_memory_id,
                    source_type=source_type,
                    project=project,
                    task_id=task_id,
                    attempt=attempt,
                    log_stream=log_stream,
                    raw_excerpt=provenance["raw_excerpt"],
                )
                result = MemoryActionResult(
                    action="NOOP",
                    memory_id=decision.target_memory_id,
                    version=int(existing["version"]),
                    similarity_score=decision.similarity_score,
                    reason=decision.reason,
                    candidate=candidate.to_dict(),
                )
                if telemetry:
                    telemetry.log_memory(
                        f"[NOOP] Memory '{result.memory_id}' (v{result.version}): {result.reason}"
                    )
                return result

        if decision.action == "UPDATE" and decision.target_memory_id:
            # Re-embed only if merged content differs from candidate content
            updated_vec = (
                cand_vec
                if decision.content.strip() == candidate.content.strip()
                else self.memory.embedder.embed_passage(decision.content)
            )
            updated = self.memory.update_memory(
                decision.target_memory_id,
                content=decision.content,
                summary=decision.summary,
                category=decision.category,
                tags=decision.tags,
                provenance=provenance,
                operation="update",
                reason=decision.reason,
                similarity_score=decision.similarity_score,
                actor="memory_agent",
                precomputed_embedding=updated_vec,
            )
            result = MemoryActionResult(
                action="UPDATE",
                memory_id=str(updated["id"]),
                version=int(updated["version"]),
                similarity_score=decision.similarity_score,
                reason=decision.reason,
                candidate=candidate.to_dict(),
            )
            if telemetry:
                telemetry.log_memory(
                    f"[UPDATE] Memory '{result.memory_id}' -> v{result.version}: {result.reason}"
                )
            return result

        # Default / CREATE path
        created_vec = (
            cand_vec
            if decision.content.strip() == candidate.content.strip()
            else self.memory.embedder.embed_passage(decision.content)
        )
        created = self.memory.store_memory(
            decision.content,
            project=project,
            scope=candidate.scope,
            category=decision.category,
            summary=decision.summary,
            tags=decision.tags,
            metadata=candidate.metadata,
            provenance=provenance,
            reason=decision.reason,
            actor="memory_agent",
            precomputed_embedding=created_vec,
        )
        result = MemoryActionResult(
            action="CREATE",
            memory_id=str(created["id"]),
            version=int(created["version"]),
            similarity_score=decision.similarity_score,
            reason=decision.reason,
            candidate=candidate.to_dict(),
        )
        if telemetry:
            telemetry.log_memory(
                f"[CREATE] Memory '{result.memory_id}' (v1): {result.reason}"
            )
        return result

    def ingest_logs(
        self,
        log_text: str,
        *,
        project: str = "default",
        task_id: Optional[str] = None,
        attempt: Optional[int] = None,
        log_stream: str = "worker.log",
        source_type: str = "worker_log",
        telemetry: Optional[Any] = None,
    ) -> List[MemoryActionResult]:
        """Parse structured `[MEMORY]` discoveries from logs and curate each in SQLite."""
        return self.curate_logs(
            log_text,
            project=project,
            task_id=task_id,
            attempt=attempt,
            log_stream=log_stream,
            source_type=source_type,
            telemetry=telemetry,
        )
