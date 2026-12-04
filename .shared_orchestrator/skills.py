"""Curated local worker skill discovery and orchestrator-side task skill inference.

Loads high-level skill markdown files from `.shared_orchestrator/roles/skills/`
(without any database registry yet) so the orchestrator can infer and log likely
useful skills for each task prior to worker execution.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "roles" / "skills"


@dataclass(frozen=True)
class CuratedSkillSpec:
    """Curated matching rules anchored to a local `.shared_orchestrator/roles/skills/<id>.md` file."""

    skill_id: str
    title: str
    file_path: Path
    keywords: tuple[str, ...] = ()
    glob_patterns: tuple[str, ...] = ()


@dataclass
class SkillSuggestion:
    """Orchestrator-inferred skill recommendation for an upcoming worker task."""

    skill_id: str
    title: str
    file_path: str
    score: int
    matched_signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


# Manually curated signal rules mapped to the local skill files in roles/skills/
_CURATED_SKILL_RULES: Dict[str, Dict[str, tuple[str, ...]]] = {
    "sqlite": {
        "keywords": (
            "sqlite",
            "sqlite3",
            "sqlite-vec",
            "pragma",
            "wal",
            "fts5",
            "foreign_keys",
            "schema_migrations",
            "database schema",
            "vec0",
        ),
        "globs": ("*.sql", "*.db", "*.sqlite", "*.sqlite3", "*sqlite*", "*store.py"),
    },
    "rust": {
        "keywords": (
            "rust",
            "cargo",
            "tokio",
            "rustc",
            "crate",
            "crates",
            "rusqlite",
            "spawn_blocking",
            "futuresunordered",
        ),
        "globs": ("*.rs", "*Cargo.toml", "*Cargo.lock"),
    },
    "typescript": {
        "keywords": (
            "typescript",
            "tsconfig",
            "tsx",
            "type-safe",
            "discriminated union",
            "generics",
            "next.js",
            "nextjs",
            "vite",
        ),
        "globs": ("*.ts", "*.tsx", "*tsconfig*.json"),
    },
    "css-frontend": {
        "keywords": (
            "css",
            "css module",
            "css modules",
            "stylesheet",
            "styling",
            "frontend",
            "postcss",
            "sass",
            "scss",
            "responsive",
            "ui component",
        ),
        "globs": ("*.css", "*.scss", "*.sass", "*.module.css", "*.jsx"),
    },
    "seo": {
        "keywords": (
            "seo",
            "sitemap",
            "robots.txt",
            "open graph",
            "opengraph",
            "canonical url",
            "json-ld",
            "structured data",
            "generatemetadata",
            "meta tag",
            "meta tags",
            "twitter card",
        ),
        "globs": ("*sitemap*", "*robots.txt", "*seo*"),
    },
}


def _extract_markdown_heading(md_path: Path) -> str:
    try:
        for line in md_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped[2:].strip()
    except Exception:
        pass
    return md_path.stem.replace("-", " ").title()


def load_curated_skills(skills_dir: Optional[str | Path] = None) -> List[CuratedSkillSpec]:
    """Load the manually curated skill catalog from local markdown files."""
    target_dir = Path(skills_dir).resolve() if skills_dir is not None else DEFAULT_SKILLS_DIR
    if not target_dir.is_dir():
        return []

    catalog: List[CuratedSkillSpec] = []
    for md_file in sorted(target_dir.glob("*.md"), key=lambda p: p.stem.lower()):
        skill_id = md_file.stem.lower()
        title = _extract_markdown_heading(md_file)
        rule = _CURATED_SKILL_RULES.get(skill_id)
        if rule is not None:
            keywords = rule["keywords"]
            globs = rule["globs"]
        else:
            # Fallback keywords derived from filename and heading for newly added local skill files
            tokens = [
                t
                for t in re.findall(r"[a-z0-9]+", f"{skill_id} {title.lower()}")
                if len(t) >= 3 and t not in {"the", "and", "for", "with", "programming", "advanced"}
            ]
            keywords = tuple(dict.fromkeys(tokens))
            globs = ()

        catalog.append(
            CuratedSkillSpec(
                skill_id=skill_id,
                title=title,
                file_path=md_file.resolve(),
                keywords=keywords,
                glob_patterns=globs,
            )
        )
    return catalog


def _contains_keyword(haystack_lower: str, keyword: str) -> bool:
    kw = keyword.lower().strip()
    if not kw:
        return False
    # Use word-boundary matching on alphanumeric edges to prevent false substring hits
    # (e.g. preventing "ts" from matching "tests" or "rust" from matching "trust").
    pattern = r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])"
    return re.search(pattern, haystack_lower) is not None


def suggest_skills_for_task(
    task_spec: Dict[str, Any],
    *,
    skills_dir: Optional[str | Path] = None,
) -> List[SkillSuggestion]:
    """Infer which local curated skills are likely useful for a task prior to execution."""
    catalog = load_curated_skills(skills_dir=skills_dir)
    if not catalog:
        return []

    task_id = str(task_spec.get("id") or "")
    title = str(task_spec.get("title") or "")
    reqs = [str(r) for r in (task_spec.get("requirements") or [])]
    context_items = [str(c) for c in (task_spec.get("context") or [])]

    combined_text = " \n ".join([task_id.replace("-", " "), title] + reqs + context_items).lower()

    suggestions: List[SkillSuggestion] = []
    for spec in catalog:
        score = 0
        signals: List[str] = []

        for kw in spec.keywords:
            if _contains_keyword(combined_text, kw):
                score += 2
                signals.append(f"keyword:{kw}")

        for ctx in context_items:
            ctx_clean = ctx.strip()
            ctx_base = Path(ctx_clean).name
            for pat in spec.glob_patterns:
                if fnmatch.fnmatch(ctx_clean.lower(), pat.lower()) or fnmatch.fnmatch(
                    ctx_base.lower(), pat.lower()
                ):
                    score += 3
                    signals.append(f"context:{ctx_clean}")
                    break

        if score > 0:
            suggestions.append(
                SkillSuggestion(
                    skill_id=spec.skill_id,
                    title=spec.title,
                    file_path=str(spec.file_path),
                    score=score,
                    matched_signals=list(dict.fromkeys(signals)),
                )
            )

    suggestions.sort(key=lambda s: (-s.score, s.skill_id))
    return suggestions


def format_skill_suggestions_log(
    task_id: str,
    suggestions: Sequence[SkillSuggestion],
) -> str:
    """Format a structured orchestrator log message recording suggested skills for a task."""
    if not suggestions:
        return f"[Skill Suggestions] Task '{task_id}': none matched from local curated skills."
    parts = [
        f"{s.skill_id} (score={s.score}, signals={','.join(s.matched_signals[:3])})"
        for s in suggestions
    ]
    return f"[Skill Suggestions] Task '{task_id}': suggested [{', '.join(s.skill_id for s in suggestions)}] — {'; '.join(parts)}"
