"""Per-language extraction of dependencies, exports and purpose summaries.

Each extractor takes the raw text of a file plus its repository-relative path and
returns a :class:`FileAnalysis`.  Python is analysed with :mod:`ast` (never
imported); other languages use conservative regular expressions so ingestion
never executes repository code.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass
class FileAnalysis:
    """The extracted facts for a single file."""

    dependencies: List[str] = field(default_factory=list)
    """Import handles / dependency specifiers referenced by the file."""

    exports: List[str] = field(default_factory=list)
    """Public symbols the file exposes."""

    symbols: List[str] = field(default_factory=list)
    """Top-level symbols defined in the file."""

    docstring: str = ""
    """Leading module docstring / header comment."""

    summary: str = ""
    """One-line summary of the file's purpose."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping."""
        return {
            "dependencies": list(self.dependencies),
            "exports": list(self.exports),
            "symbols": list(self.symbols),
            "docstring": self.docstring,
            "summary": self.summary,
        }


#: Maximum length of a generated one-line summary.
MAX_SUMMARY_CHARS = 200

#: Maximum number of dependency handles / exports kept per file.
MAX_HANDLES = 200

_PY_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _dedupe(items: Sequence[str]) -> List[str]:
    """Return ``items`` with blanks removed, order preserved, duplicates dropped."""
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


def _one_line(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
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
    """Extract imports, exports, symbols and summary from Python source via ``ast``."""
    analysis = FileAnalysis()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # Unparseable source still yields a best-effort summary.
        analysis.summary = summarize_text(path, text, "python")
        analysis.docstring = first_docstring_line(text)
        return analysis

    docstring = ast.get_docstring(tree) or ""
    if docstring:
        # Keep only the first paragraph so summaries stay one line.
        first_paragraph = docstring.strip().split("\n\n")[0]
        analysis.docstring = _one_line(first_paragraph)
    else:
        analysis.docstring = first_docstring_line(text)

    dependencies: List[str] = []
    symbols: List[str] = []
    exports: List[str] = []
    explicit_all: Optional[List[str]] = None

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
                    dependencies.append(f"{module}.{alias.name}" if module else alias.name)
        elif isinstance(node, _PY_DEF_NODES):
            symbols.append(node.name)
            if not node.name.startswith("_"):
                exports.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    symbols.append(target.id)
                    if target.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                        explicit_all = [
                            element.value
                            for element in node.value.elts
                            if isinstance(element, ast.Constant) and isinstance(element.value, str)
                        ]
                    elif not target.id.startswith("_"):
                        exports.append(target.id)

    if explicit_all is not None:
        exports = list(explicit_all)

    analysis.dependencies = _dedupe(dependencies)
    analysis.symbols = _dedupe(symbols)
    analysis.exports = _dedupe(exports)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "python")
    return analysis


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
_JS_HEADER_COMMENT_RE = re.compile(r"""^\s*(?:/\*\*?|\*|//)\s*(.+)$""", re.MULTILINE)


def analyze_javascript(path: str, text: str) -> FileAnalysis:
    """Extract imports/exports from JavaScript or TypeScript source."""
    analysis = FileAnalysis()
    dependencies = [match.group(1) for match in _JS_IMPORT_RE.finditer(text)]
    dependencies += [match.group(1) for match in _JS_REQUIRE_RE.finditer(text)]

    exports = [match.group(1) for match in _JS_EXPORT_DECL_RE.finditer(text)]
    for match in _JS_EXPORT_LIST_RE.finditer(text):
        for part in match.group(1).split(","):
            name = part.strip().split(" as ")[-1].strip()
            if name:
                exports.append(name)

    symbols = [match.group(1) for match in _JS_DEF_RE.finditer(text)]
    analysis.dependencies = _dedupe(dependencies)
    analysis.exports = _dedupe(exports)
    analysis.symbols = _dedupe(symbols)
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "javascript")
    return analysis


_RS_USE_RE = re.compile(r"""^\s*(?:pub\s+)?use\s+([^;]+);""", re.MULTILINE)
_RS_MOD_RE = re.compile(r"""^\s*(?:pub\s+)?mod\s+([A-Za-z_][\w]*)\s*;""", re.MULTILINE)
_RS_EXTERN_RE = re.compile(r"""^\s*extern\s+crate\s+([A-Za-z_][\w]*)\s*;""", re.MULTILINE)
_RS_PUB_RE = re.compile(
    r"""^\s*pub\s+(?:async\s+)?(?:fn|struct|enum|trait|type|const|static|mod)\s+([A-Za-z_][\w]*)""",
    re.MULTILINE,
)
_RS_DEF_RE = re.compile(
    r"""^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|type|const|static)\s+([A-Za-z_][\w]*)""",
    re.MULTILINE,
)


def analyze_rust(path: str, text: str) -> FileAnalysis:
    """Extract ``use``/``mod`` dependencies and ``pub`` exports from Rust source."""
    analysis = FileAnalysis()
    dependencies = [match.group(1).strip() for match in _RS_USE_RE.finditer(text)]
    dependencies += [match.group(1) for match in _RS_MOD_RE.finditer(text)]
    dependencies += [match.group(1) for match in _RS_EXTERN_RE.finditer(text)]
    analysis.dependencies = _dedupe(dependencies)
    analysis.exports = _dedupe([match.group(1) for match in _RS_PUB_RE.finditer(text)])
    analysis.symbols = _dedupe([match.group(1) for match in _RS_DEF_RE.finditer(text)])
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "rust")
    return analysis


_GO_IMPORT_BLOCK_RE = re.compile(r"""import\s*\((.*?)\)""", re.DOTALL)
_GO_IMPORT_LINE_RE = re.compile(r"""^\s*import\s+(?:[A-Za-z_.]+\s+)?"([^"]+)"\s*$""", re.MULTILINE)
_GO_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")
_GO_FUNC_RE = re.compile(r"""^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)""", re.MULTILINE)
_GO_TYPE_RE = re.compile(r"""^\s*type\s+([A-Za-z_][\w]*)""", re.MULTILINE)


def analyze_go(path: str, text: str) -> FileAnalysis:
    """Extract imports and exported identifiers from Go source."""
    analysis = FileAnalysis()
    dependencies: List[str] = []
    for block in _GO_IMPORT_BLOCK_RE.finditer(text):
        dependencies += _GO_QUOTED_RE.findall(block.group(1))
    dependencies += [match.group(1) for match in _GO_IMPORT_LINE_RE.finditer(text)]

    symbols = [match.group(1) for match in _GO_FUNC_RE.finditer(text)]
    symbols += [match.group(1) for match in _GO_TYPE_RE.finditer(text)]
    analysis.dependencies = _dedupe(dependencies)
    analysis.symbols = _dedupe(symbols)
    analysis.exports = _dedupe([name for name in symbols if name[:1].isupper()])
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "go")
    return analysis


_SH_SOURCE_RE = re.compile(r"""^\s*(?:source|\.)\s+["']?([^\s"']+)["']?""", re.MULTILINE)
_SH_FUNC_RE = re.compile(r"""^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{""", re.MULTILINE)


def analyze_shell(path: str, text: str) -> FileAnalysis:
    """Extract ``source``/``.`` dependencies and function definitions from shell."""
    analysis = FileAnalysis()
    analysis.dependencies = _dedupe([match.group(1) for match in _SH_SOURCE_RE.finditer(text)])
    analysis.symbols = _dedupe([match.group(1) for match in _SH_FUNC_RE.finditer(text)])
    analysis.exports = list(analysis.symbols)
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "shell")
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
    """Extract table references and created objects from SQL source."""
    analysis = FileAnalysis()
    created = [match.group(1) for match in _SQL_CREATE_RE.finditer(text)]
    referenced = [match.group(1) for match in _SQL_REF_RE.finditer(text)]
    analysis.exports = _dedupe(created)
    analysis.dependencies = _dedupe(referenced)
    analysis.symbols = _dedupe(created + referenced)
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, "sql")
    return analysis


_JSON_KEY_RE = re.compile(r"""^\s{2}"([^"]+)"\s*:""", re.MULTILINE)
_YAML_KEY_RE = re.compile(r"""^([A-Za-z_][\w.-]*)\s*:""", re.MULTILINE)
_TOML_SECTION_RE = re.compile(r"""^\[([^\]]+)\]""", re.MULTILINE)
_TOML_KEY_RE = re.compile(r"""^([A-Za-z_][\w.-]*)\s*=""", re.MULTILINE)


def analyze_config(path: str, text: str, language: str) -> FileAnalysis:
    """Extract top-level keys from JSON/YAML/TOML configuration files."""
    analysis = FileAnalysis()
    lang = (language or "").lower()
    if lang == "json":
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            analysis.symbols = _dedupe([str(key) for key in parsed.keys()])
        else:
            analysis.symbols = _dedupe([match.group(1) for match in _JSON_KEY_RE.finditer(text)])
    elif lang == "yaml":
        analysis.symbols = _dedupe([match.group(1) for match in _YAML_KEY_RE.finditer(text)])
    else:  # toml
        sections = [match.group(1) for match in _TOML_SECTION_RE.finditer(text)]
        keys = [match.group(1) for match in _TOML_KEY_RE.finditer(text)]
        analysis.symbols = _dedupe(sections + keys)

    analysis.exports = list(analysis.symbols)
    analysis.docstring = first_docstring_line(text)
    analysis.summary = _one_line(analysis.docstring) or summarize_text(path, text, lang)
    return analysis


_MD_HEADING_RE = re.compile(r"""^(#{1,6})\s+(.+?)\s*#*\s*$""", re.MULTILINE)


def analyze_markdown(path: str, text: str) -> FileAnalysis:
    """Extract the title and headings from a Markdown document."""
    analysis = FileAnalysis()
    headings = [match.group(2).strip() for match in _MD_HEADING_RE.finditer(text)]
    analysis.symbols = _dedupe(headings)
    analysis.exports = _dedupe(headings[:1])
    analysis.docstring = headings[0] if headings else first_docstring_line(text)

    # Prefer the first prose paragraph over the bare title for the summary.
    prose = ""
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate or candidate.startswith(("#", "```", "|", "---", "===")):
            continue
        prose = candidate
        break
    analysis.summary = _one_line(prose or analysis.docstring) or summarize_text(
        path, text, "markdown"
    )
    return analysis


def summarize_text(path: str, text: str, language: str) -> str:
    """Return a one-line purpose summary derived from the file's leading content."""
    header = first_docstring_line(text)
    if header:
        return _one_line(header)
    name = Path(str(path)).name or str(path)
    lang = (language or "text").lower()
    return _one_line(f"{lang} file {name}")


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
                return _one_line(candidate)
        return ""

    for line in text.splitlines()[:40]:
        candidate = line.strip()
        if not candidate:
            continue
        if candidate.startswith(("#", "//", "/*", "*", "--", ";")):
            cleaned = candidate.lstrip("#/*-;").strip()
            if not cleaned or cleaned.startswith("!"):
                continue
            # Skip decorative comment rules such as `# =====` or `# -----`.
            if not any(char.isalnum() for char in cleaned):
                continue
            return _one_line(cleaned)
        break
    return ""
