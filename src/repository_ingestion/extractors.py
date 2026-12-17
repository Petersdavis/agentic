"""Deterministic per-language extraction of dependencies and API surface.

Extraction never imports or executes repository code: Python is parsed with
:mod:`ast`, other languages use conservative regular expressions. Results
provide *hints* for the LLM summarizer so file memories stay grounded in
fact.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

MAX_SUMMARY_CHARS = 200
MAX_HANDLES = 200

_PY_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass
class FileAnalysis:
    """Deterministic facts extracted from a single file."""

    dependencies: List[str] = field(default_factory=list)
    api: List[Dict[str, Any]] = field(default_factory=list)
    symbols: List[str] = field(default_factory=list)
    docstring: str = ""
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dependencies": list(self.dependencies),
            "api": [dict(item) for item in self.api],
            "symbols": list(self.symbols),
            "docstring": self.docstring,
            "summary": self.summary,
        }


def dedupe(items: Sequence[str]) -> List[str]:
    """Return stripped non-empty strings in order without duplicates."""
    seen: set[str] = set()
    result: List[str] = []
    for item in items:
        cleaned = str(item).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
        if len(result) >= MAX_HANDLES:
            break
    return result


def one_line(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """Collapse whitespace in ``text`` and truncate to ``limit`` characters."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def analyze_file(path: str, text: str, language: str) -> FileAnalysis:
    """Dispatch to the language-specific extractor for ``language``."""
    lang = (language or "text").lower()
    if lang == "python":
        return analyze_python(path, text)
    if lang in ("javascript", "typescript"):
        return analyze_javascript(path, text)
    if lang == "rust":
        return analyze_rust(path, text)
    if lang == "go":
        return analyze_go(path, text)
    if lang == "shell":
        return analyze_shell(path, text)
    if lang == "sql":
        return analyze_sql(path, text)
    if lang in ("json", "yaml", "toml"):
        return analyze_config(path, text, lang)
    if lang == "markdown":
        return analyze_markdown(path, text)
    return FileAnalysis(summary=summarize_text(path, text, lang))


def analyze_python(path: str, text: str) -> FileAnalysis:
    """Extract imports, API surface, and summary from Python source via ``ast``."""
    analysis = FileAnalysis()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        analysis.summary = summarize_text(path, text, "python")
        analysis.docstring = first_docstring_line(text)
        return analysis

    docstring = ast.get_docstring(tree) or ""
    if docstring:
        first_paragraph = docstring.strip().split("\n\n")[0]
        analysis.docstring = one_line(first_paragraph)
    else:
        analysis.docstring = first_docstring_line(text)

    dependencies: List[str] = []
    symbols: List[str] = []
    api: List[Dict[str, Any]] = []

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                dependencies.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = "." * node.level + module
            if module:
                dependencies.append(module)
            for alias in node.names:
                if alias.name != "*":
                    dependencies.append(
                        f"{module}.{alias.name}" if module else alias.name
                    )
        elif isinstance(node, _PY_DEF_NODES):
            symbols.append(node.name)
            if not node.name.startswith("_"):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                api.append(
                    {
                        "name": node.name,
                        "kind": kind,
                        "description": one_line(ast.get_docstring(node) or ""),
                    }
                )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            for target in targets:
                if isinstance(target, ast.Name):
                    symbols.append(target.id)
                    if not target.id.startswith("_") and target.id != "__all__":
                        api.append(
                            {
                                "name": target.id,
                                "kind": "constant",
                                "description": "",
                            }
                        )

    analysis.dependencies = dedupe(dependencies)
    analysis.symbols = dedupe(symbols)
    analysis.api = _dedupe_api(api)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "python"
    )
    return analysis


def _dedupe_api(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    result: List[Dict[str, Any]] = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        result.append(dict(item))
        if len(result) >= MAX_HANDLES:
            break
    return result


_JS_IMPORT_RE = re.compile(
    r"""(?:^|\n)\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_JS_EXPORT_DECL_RE = re.compile(
    r"""(?:^|\n)\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)""",
    re.MULTILINE,
)
_JS_EXPORT_LIST_RE = re.compile(r"""export\s*\{([^}]*)\}""", re.DOTALL)
_JS_DEF_RE = re.compile(
    r"""(?:^|\n)\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class)\s+([A-Za-z_$][\w$]*)""",
    re.MULTILINE,
)


def analyze_javascript(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    dependencies = [match.group(1) for match in _JS_IMPORT_RE.finditer(text)]
    dependencies += [match.group(1) for match in _JS_REQUIRE_RE.finditer(text)]

    exported = [match.group(1) for match in _JS_EXPORT_DECL_RE.finditer(text)]
    for match in _JS_EXPORT_LIST_RE.finditer(text):
        for part in match.group(1).split(","):
            name = part.strip().split(" as ")[-1].strip()
            if name:
                exported.append(name)

    symbols = [match.group(1) for match in _JS_DEF_RE.finditer(text)]
    analysis.dependencies = dedupe(dependencies)
    analysis.symbols = dedupe(symbols)
    analysis.api = _dedupe_api(
        [{"name": name, "kind": "export", "description": ""} for name in exported]
    )
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "javascript"
    )
    return analysis


_RS_USE_RE = re.compile(r"""^\s*(?:pub\s+)?use\s+([^;]+);""", re.MULTILINE)
_RS_MOD_RE = re.compile(r"""^\s*(?:pub\s+)?mod\s+([A-Za-z_][\w]*)\s*;""", re.MULTILINE)
_RS_EXTERN_RE = re.compile(r"""^\s*extern\s+crate\s+([A-Za-z_][\w]*)\s*;""", re.MULTILINE)
_RS_PUB_RE = re.compile(
    r"""^\s*pub\s+(?:async\s+)?(fn|struct|enum|trait|type|const|static|mod)\s+([A-Za-z_][\w]*)""",
    re.MULTILINE,
)
_RS_DEF_RE = re.compile(
    r"""^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|type|const|static)\s+([A-Za-z_][\w]*)""",
    re.MULTILINE,
)


def analyze_rust(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    dependencies = [match.group(1).strip() for match in _RS_USE_RE.finditer(text)]
    dependencies += [match.group(1) for match in _RS_MOD_RE.finditer(text)]
    dependencies += [match.group(1) for match in _RS_EXTERN_RE.finditer(text)]
    analysis.dependencies = dedupe(dependencies)
    analysis.api = _dedupe_api(
        [
            {"name": match.group(2), "kind": match.group(1), "description": ""}
            for match in _RS_PUB_RE.finditer(text)
        ]
    )
    analysis.symbols = dedupe([match.group(1) for match in _RS_DEF_RE.finditer(text)])
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "rust"
    )
    return analysis


_GO_IMPORT_BLOCK_RE = re.compile(r"""import\s*\((.*?)\)""", re.DOTALL)
_GO_IMPORT_LINE_RE = re.compile(
    r"""^\s*import\s+(?:[A-Za-z_.]+\s+)?"([^"]+)"\s*$""", re.MULTILINE
)
_GO_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")
_GO_FUNC_RE = re.compile(
    r"""^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)""", re.MULTILINE
)
_GO_TYPE_RE = re.compile(r"""^\s*type\s+([A-Za-z_][\w]*)""", re.MULTILINE)


def analyze_go(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    dependencies: List[str] = []
    for block in _GO_IMPORT_BLOCK_RE.finditer(text):
        dependencies += _GO_QUOTED_RE.findall(block.group(1))
    dependencies += [match.group(1) for match in _GO_IMPORT_LINE_RE.finditer(text)]
    symbols = [match.group(1) for match in _GO_FUNC_RE.finditer(text)]
    symbols += [match.group(1) for match in _GO_TYPE_RE.finditer(text)]
    analysis.dependencies = dedupe(dependencies)
    analysis.symbols = dedupe(symbols)
    analysis.api = _dedupe_api(
        [
            {"name": name, "kind": "export", "description": ""}
            for name in symbols
            if name[:1].isupper()
        ]
    )
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "go"
    )
    return analysis


_SH_SOURCE_RE = re.compile(
    r"""^\s*(?:source|\.)\s+["']?([^\s"']+)["']?""", re.MULTILINE
)
_SH_FUNC_RE = re.compile(
    r"""^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{""", re.MULTILINE
)


def analyze_shell(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    analysis.dependencies = dedupe(
        [match.group(1) for match in _SH_SOURCE_RE.finditer(text)]
    )
    analysis.symbols = dedupe(
        [match.group(1) for match in _SH_FUNC_RE.finditer(text)]
    )
    analysis.api = _dedupe_api(
        [{"name": name, "kind": "function", "description": ""} for name in analysis.symbols]
    )
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "shell"
    )
    return analysis


_SQL_CREATE_RE = re.compile(
    r"""CREATE\s+(?:VIRTUAL\s+)?(?:TABLE|VIEW|INDEX|TRIGGER)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][\w.]*)""",
    re.IGNORECASE,
)
_SQL_REF_RE = re.compile(
    r"""(?:FROM|JOIN|INTO|UPDATE|REFERENCES)\s+([A-Za-z_][\w.]*)""",
    re.IGNORECASE,
)


def analyze_sql(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    created = [match.group(1) for match in _SQL_CREATE_RE.finditer(text)]
    referenced = [match.group(1) for match in _SQL_REF_RE.finditer(text)]
    analysis.api = _dedupe_api(
        [{"name": name, "kind": "sql_object", "description": ""} for name in created]
    )
    analysis.dependencies = dedupe(referenced)
    analysis.symbols = dedupe(created + referenced)
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, "sql"
    )
    return analysis


_JSON_KEY_RE = re.compile(r"""^\s{2}"([^"]+)"\s*:""", re.MULTILINE)
_YAML_KEY_RE = re.compile(r"""^([A-Za-z_][\w.-]*)\s*:""", re.MULTILINE)
_TOML_SECTION_RE = re.compile(r"""^\[([^\]]+)\]""", re.MULTILINE)
_TOML_KEY_RE = re.compile(r"""^([A-Za-z_][\w.-]*)\s*=""", re.MULTILINE)


def analyze_config(path: str, text: str, language: str) -> FileAnalysis:
    analysis = FileAnalysis()
    lang = (language or "").lower()
    if lang == "json":
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            analysis.symbols = dedupe([str(key) for key in parsed.keys()])
        else:
            analysis.symbols = dedupe(
                [match.group(1) for match in _JSON_KEY_RE.finditer(text)]
            )
    elif lang == "yaml":
        analysis.symbols = dedupe(
            [match.group(1) for match in _YAML_KEY_RE.finditer(text)]
        )
    else:
        sections = [match.group(1) for match in _TOML_SECTION_RE.finditer(text)]
        keys = [match.group(1) for match in _TOML_KEY_RE.finditer(text)]
        analysis.symbols = dedupe(sections + keys)

    analysis.api = _dedupe_api(
        [{"name": name, "kind": "key", "description": ""} for name in analysis.symbols]
    )
    analysis.docstring = first_docstring_line(text)
    analysis.summary = one_line(analysis.docstring) or summarize_text(
        path, text, lang
    )
    return analysis


_MD_HEADING_RE = re.compile(r"""^(#{1,6})\s+(.+?)\s*#*\s*$""", re.MULTILINE)


def analyze_markdown(path: str, text: str) -> FileAnalysis:
    analysis = FileAnalysis()
    headings = [match.group(2).strip() for match in _MD_HEADING_RE.finditer(text)]
    analysis.symbols = dedupe(headings)
    analysis.api = _dedupe_api(
        [{"name": name, "kind": "heading", "description": ""} for name in headings[:1]]
    )
    analysis.docstring = headings[0] if headings else first_docstring_line(text)

    prose = ""
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate or candidate.startswith(("#", "```", "|", "---", "===")):
            continue
        prose = candidate
        break
    analysis.summary = one_line(prose or analysis.docstring) or summarize_text(
        path, text, "markdown"
    )
    return analysis


def summarize_text(path: str, text: str, language: str) -> str:
    """Return a one-line purpose summary derived from leading content."""
    header = first_docstring_line(text)
    if header:
        return one_line(header)
    name = Path(str(path)).name or str(path)
    lang = (language or "text").lower()
    return one_line(f"{lang} file {name}")


def first_docstring_line(text: str) -> str:
    """Return the first meaningful line of a docstring or header comment block."""
    if not text:
        return ""
    stripped = text.lstrip()
    if stripped.startswith(('"""', "'''")):
        quote = stripped[:3]
        body = stripped[3:]
        end = body.find(quote)
        if end != -1:
            body = body[:end]
        for line in body.splitlines():
            candidate = line.strip()
            if candidate:
                return one_line(candidate)
        return ""

    for line in text.splitlines()[:40]:
        candidate = line.strip()
        if not candidate:
            continue
        if candidate.startswith(("#", "//", "/*", "*", "--", ";")):
            cleaned = candidate.lstrip("#/*-;").strip()
            if not cleaned or cleaned.startswith("!"):
                continue
            if not any(character.isalnum() for character in cleaned):
                continue
            return one_line(cleaned)
        break
    return ""
