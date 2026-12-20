"""Repository ingestion LangGraph pipeline.

Entrypoint::

    pdm run src/pipelines/repo_ingestion.py --project <project_id>

The repository root is resolved from the SQLite ``projects`` registry: the
ingestion run looks up a unique project whose id or name matches ``--project``
and uses its ``path`` column as the root. The run fails with an explanation
when no project matches or when the reference is ambiguous.

Graph stages (see ``docs/SPEC.md``):

1. ``scan`` — recursively identify non-gitignored files and folders, after
   asking the memory manager to wipe existing ``file`` and ``folder``
   memories for the project.
2. ``file_memory`` — process files deepest-path-first. Eligible files are
   summarized by the LLM into a JSON chunk with ``name``, ``dependencies``,
   ``api``, and ``description``. Folders with more than the configured file
   threshold skip per-file memory creation and are summarized as a folder
   memory from the head of their file list.
3. ``folder_memory`` — after child memories exist, summarize each folder
   deepest-first using only child folder and direct child file memories.
"""

from __future__ import annotations

import operator
import sys
import time
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    TypedDict,
)

_SRC_DIR = Path(__file__).resolve().parent.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langgraph.graph import END, START, StateGraph  # noqa: E402

from model_factory import (  # noqa: E402
    REPO_INGESTION_MODEL_CONFIG,
    ModelBacked,
    ModelFactory,
)
from pipelines.base import (  # noqa: E402
    error_result,
    run_pipeline_cli,
    write_output,
)
from repository_ingestion.file_memory_agent import FileMemoryAgent  # noqa: E402
from repository_ingestion.scanner import ScanConfig, scan_repository  # noqa: E402
from repository_ingestion.types import (  # noqa: E402
    FileMemoryChunk,
    FolderMemoryChunk,
    folder_depth,
    list_folder_head,
    parent_folder,
)
from storage.memory_store import MemoryStore  # noqa: E402
from storage.sqlite import SqliteStore, bootstrap_store  # noqa: E402
from tools import memory_tools  # noqa: E402

PIPELINE_NAME = "repo_ingestion"
PIPELINE_DESCRIPTION = (
    "Repository ingestion pipeline: scan a repository into file/folder memories"
)
PIPELINE_MODEL_CONFIG = REPO_INGESTION_MODEL_CONFIG
PIPELINE_MODEL_FACTORY = ModelFactory(REPO_INGESTION_MODEL_CONFIG)
PROVIDER_ENV = PIPELINE_MODEL_CONFIG.provider_env
MODEL_ENV = PIPELINE_MODEL_CONFIG.model_env

DEFAULT_MAX_FILES_PER_FOLDER = 35


class IngestionState(TypedDict, total=False):
    """State passed between repository ingestion graph nodes."""

    project: str
    prompt: str
    root: str
    files: List[dict]
    folders: List[str]
    skipped: List[str]
    file_chunks: Dict[str, dict]
    folder_chunks: Dict[str, dict]
    oversized_folders: List[str]
    cleaned: int
    created: int
    dry_run: bool
    limit_files: Optional[int]
    limit_folders: Optional[int]
    errors: Annotated[List[str], operator.add]


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def resolve_repo_root(project: str, *, store: SqliteStore) -> Path:
    """Resolve the repository root from the SQLite ``projects`` registry.

    Looks up projects whose ``id`` equals ``project`` or whose ``name`` matches
    case-insensitively. Raises an explanatory error when no project matches or
    when the reference is ambiguous (multiple rows).
    """
    from storage.projects import ProjectRepository

    reference = str(project or "").strip()
    if not reference:
        raise ValueError(
            "A project id or name is required to resolve the repository root."
        )
    repository = ProjectRepository(store)
    matches = repository.find_projects(reference)
    if not matches:
        raise FileNotFoundError(
            f"No project matches id or name '{reference}' in the SQLite "
            "projects registry. Register the project with its repository path "
            "before running repository ingestion."
        )
    if len(matches) > 1:
        details = ", ".join(
            f"{record.get('id')} (name={record.get('name')!r}, "
            f"path={record.get('path')!r})"
            for record in matches
        )
        raise ValueError(
            f"Project reference '{reference}' is ambiguous in the SQLite "
            f"projects registry: matched {len(matches)} records: {details}. "
            "Pass the exact project id to disambiguate."
        )
    record = matches[0]
    path_value = str(record.get("path") or "").strip()
    if not path_value:
        raise FileNotFoundError(
            f"Project '{reference}' has no repository path recorded in SQLite."
        )
    candidate = Path(path_value).expanduser()
    if not candidate.is_dir():
        raise FileNotFoundError(
            f"Project '{reference}' points at '{candidate}', which is not an "
            "existing directory."
        )
    return candidate.resolve()


def _describe_file_chunk(chunk: FileMemoryChunk) -> Dict[str, Any]:
    return {
        "name": chunk.name or chunk.path.rsplit("/", 1)[-1],
        "path": chunk.path,
        "description": chunk.description,
        "dependencies": list(chunk.dependencies),
        "content": chunk.content,
    }


def _describe_folder_chunk(chunk: FolderMemoryChunk) -> Dict[str, Any]:
    return {
        "name": chunk.name,
        "path": chunk.path or "/",
        "description": chunk.description,
    }


def _validate_limit(value: Optional[int], name: str) -> Optional[int]:
    """Coerce an optional LLM item limit, rejecting negative values."""
    if value is None:
        return None
    parsed = int(value)
    if parsed < 0:
        raise ValueError(f"{name} must be non-negative")
    return parsed


class RepoIngestionPipeline(ModelBacked):
    """LangGraph pipeline converting a repository into file and folder memories."""

    DEFAULT_MODEL_FACTORY = PIPELINE_MODEL_FACTORY

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        model_factory: Optional[ModelFactory] = None,
        memory_store: Optional[MemoryStore] = None,
        store: Optional[SqliteStore] = None,
        scan_config: Optional[ScanConfig] = None,
        persist_memories: bool = True,
        dry_run: bool = False,
        limit_files: Optional[int] = None,
        limit_folders: Optional[int] = None,
        stream: Optional[Any] = None,
        embedder: Optional[Any] = None,
        embed_on_persist: bool = True,
        telemetry: Optional[Any] = None,
    ) -> None:
        self._set_model(model, model_factory)
        self._set_telemetry(telemetry, agent=PIPELINE_NAME, stream=PIPELINE_NAME)
        self._memory_store = memory_store
        self._store = store
        self._scan_config = scan_config or ScanConfig()
        self._dry_run = dry_run
        self._limit_files = _validate_limit(limit_files, "limit_files")
        self._limit_folders = _validate_limit(limit_folders, "limit_folders")
        self._stream = stream
        self._embedder = embedder
        self._embed_on_persist = embed_on_persist
        # Dry runs never persist: no SQLite cleanup or writes, and created
        # memories are streamed to ``stream`` instead of the memory manager.
        self._persist = persist_memories and not dry_run
        self._app: Optional[Any] = None

    # -- lazily resolved dependencies -----------------------------------

    @property
    def resolution_store(self) -> SqliteStore:
        """Store used to look up the project registry.

        Dry runs still read the projects table (read-only lookup) even though
        they skip all memory persistence.
        """
        if self._store is not None:
            return self._store
        if self._memory_store is not None:
            return self._memory_store.store
        self._store = bootstrap_store()
        return self._store

    @property
    def memory_store(self) -> Optional[MemoryStore]:
        if self._memory_store is None:
            if not self._persist:
                return None
            self._memory_store = MemoryStore(self.store or bootstrap_store())
        return self._memory_store

    @property
    def store(self) -> Optional[SqliteStore]:
        if self._store is None:
            if self._memory_store is not None:
                self._store = self._memory_store.store
            elif self._persist:
                self._store = bootstrap_store()
        return self._store

    def _agent(self, project: str = "") -> FileMemoryAgent:
        return FileMemoryAgent(
            model=self.model,
            memory_store=None if self._dry_run else self.memory_store,
            project=project,
            scan_config=self._scan_config,
            persist_memories=self._persist,
            embedder=self._embedder,
            embed_on_persist=self._embed_on_persist,
            telemetry=self._telemetry,
            stream=PIPELINE_NAME,
        )

    def _telemetry_log(self, event: str, **fields: Any) -> None:
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is None:
            return
        telemetry.log(
            event,
            agent=PIPELINE_NAME,
            stream=PIPELINE_NAME,
            entrypoint=PIPELINE_NAME,
            **fields,
        )

    def _emit_stream(self, payload: Dict[str, Any]) -> None:
        """Write a single compact JSON record to the dry-run stream."""
        if self._stream is None:
            return
        write_output(payload, self._stream, compact=True)

    @staticmethod
    def _ordered_file_items(files: Sequence[dict]) -> List[dict]:
        """Order files deepest nested path first, then by path."""
        return sorted(
            files,
            key=lambda item: (
                -folder_depth(parent_folder(str(item.get("path") or ""))),
                str(item.get("path") or ""),
            ),
        )

    @staticmethod
    def _ordered_folder_paths(folders: Sequence[str]) -> List[str]:
        """Order folders deepest path first, then by path."""
        return sorted(folders, key=lambda path: (-folder_depth(path), path))

    def _planned_files(self, files: Sequence[dict]) -> List[str]:
        """Return file paths that will be sent to the LLM, honoring limits."""
        groups = self._folder_file_groups(files)
        threshold = int(self._scan_config.max_files_per_folder)
        oversized = {
            folder for folder, items in groups.items() if len(items) > threshold
        }
        eligible = [
            item
            for item in self._ordered_file_items(files)
            if parent_folder(str(item.get("path") or "")) not in oversized
        ]
        if self._limit_files is not None:
            eligible = eligible[: self._limit_files]
        return [str(item.get("path") or "") for item in eligible]

    def _planned_folders(self, folders: Sequence[str]) -> List[str]:
        """Return folder paths that will be sent to the LLM, honoring limits."""
        ordered = self._ordered_folder_paths(folders)
        if self._limit_folders is not None:
            ordered = ordered[: self._limit_folders]
        return ordered

    # -- graph nodes -----------------------------------------------------

    def scan_node(self, state: IngestionState) -> dict:
        if state.get("errors"):
            return {}
        try:
            project = str(state.get("project") or "default")
            root = resolve_repo_root(project, store=self.resolution_store)
            folders, files, skipped = scan_repository(root, self._scan_config)
            self._telemetry_log(
                "stage_start",
                stage="scan",
                project=project,
                root=str(root),
                file_count=len(files),
                folder_count=len(folders),
            )
            folder_paths = [folder.path for folder in folders]
            file_payloads = [
                {
                    "path": scanned.path,
                    "absolute_path": str(scanned.absolute_path),
                    "size_bytes": scanned.size_bytes,
                    "language": scanned.language,
                }
                for scanned in files
            ]

            if self._dry_run:
                self._emit_stream(
                    {
                        "type": "ingestion_plan",
                        "root": str(root),
                        "folders": self._planned_folders(folder_paths),
                        "files": self._planned_files(file_payloads),
                    }
                )

            cleaned = 0
            # Dry runs must never mutate SQLite, even when a memory store was
            # injected explicitly.
            store = None if self._dry_run else self.memory_store
            if store is not None:
                cleanup = memory_tools.delete_memories_by_type(
                    store,
                    project=project,
                    memory_types=("file", "folder"),
                )
                cleaned = int(cleanup.get("results", {}).get("deleted", 0))

            return {
                "root": str(root),
                "folders": folder_paths,
                "files": file_payloads,
                "skipped": list(skipped),
                "cleaned": cleaned,
                "dry_run": self._dry_run,
                "limit_files": self._limit_files,
                "limit_folders": self._limit_folders,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            return {"errors": [f"scan failed: {exc}"]}

    def _folder_file_groups(self, files: Sequence[dict]) -> Dict[str, List[dict]]:
        groups: Dict[str, List[dict]] = {}
        for item in files:
            groups.setdefault(parent_folder(str(item.get("path") or "")), []).append(
                item
            )
        return groups

    def file_memory_node(self, state: IngestionState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "default")
        started = time.perf_counter()
        try:
            root = Path(str(state.get("root") or ""))
            files = list(state.get("files") or [])
            groups = self._folder_file_groups(files)
            threshold = int(self._scan_config.max_files_per_folder)

            oversized_folders = sorted(
                folder for folder, items in groups.items() if len(items) > threshold
            )
            oversized_set = set(oversized_folders)

            # Deepest nested path first, then deterministic path order.
            ordered = [
                item
                for item in self._ordered_file_items(files)
                if parent_folder(str(item.get("path") or "")) not in oversized_set
            ]
            if self._limit_files is not None:
                ordered = ordered[: self._limit_files]

            self._telemetry_log(
                "stage_start",
                stage="file_memory",
                project=project,
                file_count=len(ordered),
            )
            self._record_ingestion_items(
                project, "file_memory", "oversized", len(oversized_folders)
            )
            agent = self._agent(project)
            file_chunks: Dict[str, dict] = {}
            created = 0
            skipped = 0

            for item in ordered:
                path = str(item.get("path") or "")
                absolute = Path(str(item.get("absolute_path") or ""))
                try:
                    raw = absolute.read_bytes()
                except OSError:
                    skipped += 1
                    continue
                binary = b"\x00" in raw[:4096]
                text = "" if binary else raw.decode("utf-8", errors="replace")
                if not binary:
                    line_count = text.count("\n") + (
                        1 if text and not text.endswith("\n") else 0
                    )
                    if line_count > self._scan_config.max_file_lines:
                        skipped += 1
                        continue
                chunk = agent.author_file_memory(
                    path,
                    text,
                    language=str(item.get("language") or "text"),
                    project=project,
                    size_bytes=len(raw),
                    is_binary=binary,
                )
                file_chunks[path] = chunk.to_dict()
                created += 1
                if self._dry_run:
                    self._emit_stream(
                        {"type": "file_memory", "memory": chunk.to_dict()}
                    )

            self._record_ingestion_items(project, "file_memory", "processed", created)
            self._record_ingestion_items(project, "file_memory", "skipped", skipped)
            self._record_stage(project, "file_memory", started, status="ok")
            return {
                "file_chunks": file_chunks,
                "oversized_folders": oversized_folders,
                "created": int(state.get("created") or 0) + created,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "file_memory", started, status="error")
            return {"errors": [f"file_memory failed: {exc}"]}

    def _record_stage(
        self, project: str, stage: str, started: float, *, status: str
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_stage_run(
            pipeline=PIPELINE_NAME,
            stage=stage,
            agent=PIPELINE_NAME,
            project=project,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            status=status,
        )

    def _record_ingestion_items(
        self, project: str, stage: str, outcome: str, count: int
    ) -> None:
        if self._telemetry is None or not count:
            return
        self._telemetry.record_ingestion_items(
            agent=PIPELINE_NAME,
            stage=stage,
            outcome=outcome,
            count=count,
            project=project,
            pipeline=PIPELINE_NAME,
        )

    def folder_memory_node(self, state: IngestionState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "default")
        started = time.perf_counter()
        try:
            folders = list(state.get("folders") or [""])
            files = list(state.get("files") or [])
            groups = self._folder_file_groups(files)
            file_chunks = dict(state.get("file_chunks") or {})
            oversized = set(state.get("oversized_folders") or [])
            threshold = int(self._scan_config.max_files_per_folder)

            self._telemetry_log(
                "stage_start",
                stage="folder_memory",
                project=project,
                folder_count=len(folders),
            )
            agent = self._agent(project)
            folder_chunks: Dict[str, dict] = {}
            created = 0

            ordered_folders = self._ordered_folder_paths(folders)
            if self._limit_folders is not None:
                ordered_folders = ordered_folders[: self._limit_folders]
            for folder in ordered_folders:
                direct_files = [str(item.get("path") or "") for item in groups.get(folder, [])]
                child_folders = sorted(
                    candidate
                    for candidate in folders
                    if candidate and parent_folder(candidate) == folder
                )

                child_folder_summaries = [
                    _describe_folder_chunk(
                        FolderMemoryChunk.from_dict(folder_chunks[candidate])
                    )
                    for candidate in child_folders
                    if candidate in folder_chunks
                ]

                if folder in oversized:
                    head = list_folder_head(direct_files, limit=min(threshold, 35))
                    child_file_summaries = [{"path": path} for path in head]
                    file_count = len(direct_files)
                else:
                    child_file_summaries = [
                        _describe_file_chunk(
                            FileMemoryChunk.from_dict(file_chunks[path])
                        )
                        for path in sorted(direct_files)
                        if path in file_chunks
                    ]
                    file_count = len(direct_files)

                chunk = agent.create_folder_chunk(
                    folder,
                    child_folders=child_folder_summaries,
                    child_files=child_file_summaries,
                    files=sorted(direct_files),
                    folders=child_folders,
                    file_count=file_count,
                )
                agent.persist_folder_chunk(chunk, project=project)
                folder_chunks[folder] = chunk.to_dict()
                created += 1
                if self._dry_run:
                    self._emit_stream(
                        {"type": "folder_memory", "memory": chunk.to_dict()}
                    )

            self._record_ingestion_items(
                project, "folder_memory", "processed", created
            )
            self._record_stage(project, "folder_memory", started, status="ok")
            return {
                "folder_chunks": folder_chunks,
                "created": int(state.get("created") or 0) + created,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "folder_memory", started, status="error")
            return {"errors": [f"folder_memory failed: {exc}"]}

    # -- routing and graph assembly --------------------------------------

    @staticmethod
    def _route_after_stage(next_node: str) -> Callable[[IngestionState], str]:
        def route(state: IngestionState) -> str:
            return END if state.get("errors") else next_node

        return route

    def build_graph(self) -> Any:
        builder = StateGraph(IngestionState)
        builder.add_node("scan", self.scan_node)
        builder.add_node("file_memory", self.file_memory_node)
        builder.add_node("folder_memory", self.folder_memory_node)
        builder.add_edge(START, "scan")
        builder.add_conditional_edges(
            "scan",
            self._route_after_stage("file_memory"),
            {"file_memory": "file_memory", END: END},
        )
        builder.add_conditional_edges(
            "file_memory",
            self._route_after_stage("folder_memory"),
            {"folder_memory": "folder_memory", END: END},
        )
        builder.add_edge("folder_memory", END)
        return builder.compile()

    @property
    def app(self) -> Any:
        if self._app is None:
            self._app = self.build_graph()
        return self._app

    def run(
        self,
        prompt: str,
        project: str,
    ) -> Dict[str, Any]:
        self._telemetry_project = project
        initial: Dict[str, Any] = {
            "prompt": prompt,
            "project": project,
            "dry_run": self._dry_run,
            "limit_files": self._limit_files,
            "limit_folders": self._limit_folders,
        }
        state = self.app.invoke(initial)
        return build_output(state)


def build_output(state: Any) -> Dict[str, Any]:
    """Convert final graph state into the pipeline output contract."""
    state = state or {}
    errors = list(state.get("errors") or [])
    if errors:
        return error_result("; ".join(errors))

    file_chunks = dict(state.get("file_chunks") or {})
    folder_chunks = dict(state.get("folder_chunks") or {})
    count = len(file_chunks) + len(folder_chunks)
    return {
        "ok": True,
        "count": count,
        "results": {
            "root": state.get("root"),
            "cleaned": int(state.get("cleaned") or 0),
            "file_memories": len(file_chunks),
            "folder_memories": len(folder_chunks),
            "oversized_folders": list(state.get("oversized_folders") or []),
            "skipped": list(state.get("skipped") or []),
            "dry_run": bool(state.get("dry_run")),
            "limit_files": state.get("limit_files"),
            "limit_folders": state.get("limit_folders"),
        },
    }


def run_pipeline(
    prompt: str,
    project: str,
    *,
    model: Optional[Any] = None,
    model_factory: Optional[ModelFactory] = None,
    memory_store: Optional[MemoryStore] = None,
    store: Optional[SqliteStore] = None,
    scan_config: Optional[ScanConfig] = None,
    persist_memories: bool = True,
    dry_run: bool = False,
    limit_files: Optional[int] = None,
    limit_folders: Optional[int] = None,
    stream: Optional[Any] = None,
    embedder: Optional[Any] = None,
    embed_on_persist: bool = True,
    telemetry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the repository ingestion pipeline and return the output contract."""
    pipeline = RepoIngestionPipeline(
        model=model,
        model_factory=model_factory,
        memory_store=memory_store,
        store=store,
        scan_config=scan_config,
        persist_memories=persist_memories,
        dry_run=dry_run,
        limit_files=limit_files,
        limit_folders=limit_folders,
        stream=stream,
        embedder=embedder,
        embed_on_persist=embed_on_persist,
        telemetry=telemetry,
    )
    return pipeline.run(prompt, project)


def _configure_parser(parser: Any) -> None:
    """Add repository-ingestion flags to the shared CLI parser."""
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Do not persist memories to SQLite; dump the ordered ingestion plan "
            "and stream created memories as JSON lines to stdout."
        ),
    )
    parser.add_argument(
        "--limit-files",
        type=int,
        default=None,
        help="Only send the first N eligible files to the LLM.",
    )
    parser.add_argument(
        "--limit-folders",
        type=int,
        default=None,
        help="Only send the first N folders to the LLM.",
    )


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    memory_store: Optional[MemoryStore] = None,
    store: Optional[SqliteStore] = None,
    telemetry: Optional[Any] = None,
) -> int:
    """CLI entrypoint. JSON is written to stdout; the repo root comes from SQLite."""
    resolved_stdout = stdout if stdout is not None else sys.stdout

    def _runner(
        prompt: str,
        project: str,
        *,
        model: Optional[Any] = None,
        telemetry: Optional[Any] = None,
        dry_run: bool = False,
        limit_files: Optional[int] = None,
        limit_folders: Optional[int] = None,
    ) -> Dict[str, Any]:
        return run_pipeline(
            prompt,
            project,
            model=model,
            memory_store=memory_store,
            store=store,
            dry_run=dry_run,
            limit_files=limit_files,
            limit_folders=limit_folders,
            stream=resolved_stdout if dry_run else None,
            telemetry=telemetry,
        )

    return run_pipeline_cli(
        _runner,
        description=PIPELINE_DESCRIPTION,
        agent=PIPELINE_NAME,
        stream=PIPELINE_NAME,
        argv=argv,
        stdin=stdin,
        stdout=resolved_stdout,
        model=model,
        model_config=PIPELINE_MODEL_CONFIG,
        configure_parser=_configure_parser,
        resolve_runner_kwargs=lambda args: {
            "dry_run": bool(args.dry_run),
            "limit_files": args.limit_files,
            "limit_folders": args.limit_folders,
        },
        compact_output=lambda args: bool(args.dry_run),
        require_prompt=lambda args: False,
        telemetry=telemetry,
    )


if __name__ == "__main__":
    raise SystemExit(main())
