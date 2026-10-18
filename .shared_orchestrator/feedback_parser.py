"""Structured failure and test diagnostics parser for reviewer feedback."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class TestFailure:
    """Structured details for a single test failure."""
    test_id: str
    file_path: Optional[str] = None
    line_number: Optional[int] = None
    error_type: Optional[str] = None
    message: Optional[str] = None
    snippet: Optional[str] = None


@dataclass
class ParsedFeedback:
    """Aggregated parsed test failure diagnostics."""
    is_failure: bool
    summary: str
    failures: List[TestFailure] = field(default_factory=list)
    raw_error_snippet: str = ""

    def format_feedback(self) -> str:
        """Format diagnostics into a clear Markdown block for worker retries."""
        if not self.is_failure:
            return "All validation checks and tests passed successfully."

        lines = [
            "### Reviewer Failure Diagnostics",
            f"**Summary**: {self.summary}",
        ]

        if self.failures:
            lines.append("\n**Failing Tests & Diagnostics:**")
            for idx, fail in enumerate(self.failures, 1):
                lines.append(f"{idx}. `{fail.test_id}`")
                loc = []
                if fail.file_path:
                    loc.append(f"File: `{fail.file_path}`")
                if fail.line_number:
                    loc.append(f"Line: {fail.line_number}")
                if loc:
                    lines.append(f"   - **Location**: {', '.join(loc)}")
                if fail.error_type or fail.message:
                    err_str = f"{fail.error_type}: {fail.message}" if (fail.error_type and fail.message) else (fail.error_type or fail.message)
                    lines.append(f"   - **Error**: {err_str}")
                if fail.snippet:
                    lines.append("   - **Traceback / Context**:")
                    lines.append("     ```")
                    for s_line in fail.snippet.strip().splitlines():
                        lines.append(f"     {s_line}")
                    lines.append("     ```")
        elif self.raw_error_snippet:
            lines.append("\n**Error Details:**")
            lines.append("```")
            lines.append(self.raw_error_snippet.strip())
            lines.append("```")

        return "\n".join(lines)


def parse_test_diagnostics(output: str) -> ParsedFeedback:
    """Parse test output (pytest, python tracebacks, container logs) into structured diagnostics."""
    if not output:
        return ParsedFeedback(is_failure=False, summary="No output provided.")

    # Check failure triggers
    is_failing = bool(
        "FAILED" in output
        or "Error:" in output
        or "Traceback (most recent call last):" in output
        or re.search(r"EXIT CODE:\s*[1-9]\d*", output)
        or re.search(r"=+\s+\d+\s+failed", output)
    )

    if not is_failing:
        return ParsedFeedback(is_failure=False, summary="Validation tests passed.")

    failures: List[TestFailure] = []

    # 1. Parse pytest short test summary info:
    # FAILED tests/test_calc.py::test_add - AssertionError: assert 3 == 4
    # FAILED tests/test_calc.py::test_foo[param] - ValueError: invalid
    summary_matches = re.findall(
        r"^FAILED\s+([^\s:]+(?:::[^\s]+)?)(?:\s+-\s+(.+))?$",
        output,
        re.MULTILINE,
    )
    for test_id, err_text in summary_matches:
        file_path = test_id.split("::")[0] if "::" in test_id else None
        err_type = None
        err_msg = None
        if err_text:
            err_parts = err_text.split(":", 1)
            if len(err_parts) == 2:
                err_type = err_parts[0].strip()
                err_msg = err_parts[1].strip()
            else:
                err_msg = err_text.strip()
        failures.append(
            TestFailure(
                test_id=test_id,
                file_path=file_path,
                error_type=err_type,
                message=err_msg,
            )
        )

    # 2. Extract pytest failure blocks with stacktraces and line numbers
    # Pattern: ____________________ test_name ____________________
    block_pattern = re.compile(
        r"^_{3,}\s+(.+?)\s+_{3,}\r?$\n(.*?)(?=^_{3,}\s+|^={3,}\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    block_details: dict[str, dict] = {}
    for match in block_pattern.finditer(output):
        test_fn = match.group(1).strip()
        block_text = match.group(2)

        # Look for file:line: in test_fn
        # e.g., tests/test_foo.py:42: in test_something
        loc_match = re.search(
            r"([a-zA-Z0-9_\-./]+\.py):(\d+):\s+in\s+",
            block_text,
        )
        file_p = loc_match.group(1) if loc_match else None
        line_no = int(loc_match.group(2)) if loc_match else None

        # Look for E   AssertionError: ...
        err_match = re.search(r"\nE\s+([A-Za-z0-9_]+Error|[A-Za-z0-9_]+Exception):\s*(.*)", block_text)
        err_type = err_match.group(1) if err_match else None
        err_msg = err_match.group(2) if err_match else None

        # Extract traceback snippet (lines starting with > or E or surrounding context)
        trace_lines = []
        for line in block_text.splitlines():
            line_str = line.strip()
            if line_str and not line_str.startswith("___"):
                trace_lines.append(line)
        snippet = "\n".join(trace_lines[-15:]) if trace_lines else block_text[:400]

        block_details[test_fn] = {
            "file_path": file_p,
            "line_number": line_no,
            "error_type": err_type,
            "error_msg": err_msg,
            "snippet": snippet,
        }

    # Merge block details into summary failures or add them if not already present
    if block_details:
        for fail in failures:
            # Match by function name suffix
            for test_fn, details in block_details.items():
                if fail.test_id.endswith(test_fn) or fail.test_id == test_fn:
                    if not fail.file_path and details["file_path"]:
                        fail.file_path = details["file_path"]
                    if details["line_number"]:
                        fail.line_number = details["line_number"]
                    if not fail.error_type and details["error_type"]:
                        fail.error_type = details["error_type"]
                    if not fail.message and details["error_msg"]:
                        fail.message = details["error_msg"]
                    fail.snippet = details["snippet"]
                    break

        # If no summary failures were found, add the block details directly
        if not failures:
            for test_fn, details in block_details.items():
                failures.append(
                    TestFailure(
                        test_id=test_fn,
                        file_path=details["file_path"],
                        line_number=details["line_number"],
                        error_type=details["error_type"],
                        message=details["error_msg"],
                        snippet=details["snippet"],
                    )
                )

    # 3. If still no specific test failure parsed, look for Python Traceback
    if not failures:
        tb_match = re.search(
            r"Traceback \(most recent call last\):\n(.*?)(?:\n\w+Error:|\n\w+Exception:|\Z)",
            output,
            re.DOTALL,
        )
        if tb_match:
            tb_body = tb_match.group(0)
            loc_match = re.findall(r'File "([^"]+)", line (\d+)', tb_body)
            file_p = loc_match[-1][0] if loc_match else None
            line_no = int(loc_match[-1][1]) if loc_match else None
            err_line = re.search(r"(\w*(?:Error|Exception)):\s*(.*)", output)
            err_type = err_line.group(1) if err_line else "RuntimeError"
            err_msg = err_line.group(2) if err_line else "Execution failed with traceback"
            failures.append(
                TestFailure(
                    test_id="python_traceback",
                    file_path=file_p,
                    line_number=line_no,
                    error_type=err_type,
                    message=err_msg,
                    snippet=tb_body[-500:],
                )
            )

    # 4. Extract raw error snippet as fallback
    raw_snippet = ""
    if not failures:
        lines = [
            line for line in output.splitlines()
            if any(k in line for k in ["Error:", "FAILED", "AssertionError", "STDERR", "EXIT CODE:"])
        ]
        raw_snippet = "\n".join(lines[:10]) if lines else output[:300]

    count = len(failures)
    summary = (
        f"{count} test failure(s) detected."
        if count > 0
        else "Validation execution failed with errors."
    )

    return ParsedFeedback(
        is_failure=True,
        summary=summary,
        failures=failures,
        raw_error_snippet=raw_snippet,
    )
