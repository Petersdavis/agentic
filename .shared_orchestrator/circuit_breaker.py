"""Circuit breaker diagnostics report generator and helpers."""

from __future__ import annotations

import os
from pathlib import Path


def write_circuit_breaker_issue(
    issue_path: Path,
    task_id: str,
    task_spec: dict,
    attempts: int,
    preserved_branch: str,
    val_output: str,
    feedback: str,
    diff: str,
) -> None:
    """Write comprehensive diagnostics report for a blocked/circuit-breaker task."""
    issue_path.parent.mkdir(parents=True, exist_ok=True)
    reqs = "\n".join(f"- {r}" for r in task_spec.get("requirements", [])) or "None specified."
    content = f"""# Circuit Breaker Issue Report: {task_id}

- **Title**: {task_spec.get('title', task_id)}
- **Phase**: {task_spec.get('phase', 'N/A')}
- **Status**: BLOCKED (Circuit breaker tripped after {attempts} failed attempts)
- **Preserved Branch**: `{preserved_branch}`

## Task Requirements
{reqs}

## Reviewer Diagnostics
{feedback}

## Raw Validation Output
```
{val_output}
```

## Git Diff (Attempted Changes)
```diff
{diff or '(No changes recorded)'}
```
"""
    tmp_file = issue_path.with_suffix(".tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_file, issue_path)
