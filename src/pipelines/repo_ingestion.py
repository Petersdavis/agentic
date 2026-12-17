"""Repository ingestion LangGraph pipeline.

Entrypoint::

    pdm run src/pipelines/repo_ingestion.py --project <project_id> <<'EOF'
    ingest the repository at /path/to/repo
    EOF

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

from pipelines.base import (  # noqa: E402
    create_pipeline_model,
    error_result,
    resolve_model_settings,
    run_pipeline_cli,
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
PROVIDER_ENV = ("REPO_INGESTION_PROVIDER", "MEMORY_MANAGER_PROVIDER")
MODEL_ENV = ("REPO_INGESTION_MODEL", "MEMORY_MANAGER_MODEL")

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
    errors: Annotated[List[str], operator.add]


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def resolve_root_from_prompt(prompt: str) -> Optional[Path]:
    """Return the first existing directory path mentioned in ``prompt``."""
    for token in str(prompt or "").split():
        cleaned = token.strip().strip("'\"`.,;:()[]")
        if not cleaned:
            continue
        candidate = Path(cleaned).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return None


def resolve_repo_root(
    prompt: str,
    project: str,
    *,
    store: Optional[SqliteStore] = None,
    fallback_root: Optional[str | Path] = None,
) -> Path:
    """Resolve the repository root for an ingestion run.

    Resolution order:
    1. Explicit ``fallback_root`` argument.
    2. Existing directory path mentioned in the prompt.
    3. Registered project path for ``project`` in the project registry.
    """
    if fallback_root is not None:
        return Path(fallback_root).expanduser().resolve()
    from_prompt = resolve_root_from_prompt(prompt)
    if from_prompt is not None:
        return from_prompt
    if store is not None:
        from storage.projects import ProjectRepository

        repository = ProjectRepository(store)
        record = repository.get_project(project)
        if record and record.get("path"):
            candidate = Path(str(record["path"])).expanduser()
            if candidate.is_dir():
                return candidate.resolve()
    raise FileNotFoundError(
        f"Could not resolve a repository root for project '{project}'. "
        "Mention a directory path in the prompt or register the project."
    )


def _describe_file_chunk(chunk: FileMemoryChunk) -> Dict[str, Any]:
    return {
        "name": chunk.name or chunk.path.rsplit("/", 1)[-1],
        "path": chunk.path,
        "description": chunk.description,
        "dependencies": list(chunk.dependencies),
        "api": [item.get("name") for item in chunk.api if isinstance(item, dict)],
    }


def _describe_folder_chunk(chunk: FolderMemoryChunk) -> Dict[str, Any]:
    return {
        "name": chunk.name,
        "path": chunk.path or "/",
        "description": chunk.description,
    }


class RepoIngestionPipeline:
    """LangGraph pipeline converting a repository into file and folder memories."""

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        memory_store: Optional[MemoryStore] = None,
        store: Optional[SqliteStore] = None,
        scan_config: Optional[ScanConfig] = None,
        persist_memories: bool = True,
    ) -> None:
        self._model = model
        self._memory_store = memory_store
        self._store = store
        self._scan_config = scan_config or ScanConfig()
        self._persist = persist_memories
        self._app: Optional[Any] = None

    # -- lazily resolved dependencies -----------------------------------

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

    @property
    def model(self) -> Any:
        if self._model is None:
            provider, model_name = resolve_model_settings(
                provider_env=PROVIDER_ENV, model_env=MODEL_ENV
            )
            self._model = create_pipeline_model(
                provider=provider,
                model=model_name,
                provider_env=PROVIDER_ENV,
                model_env=MODEL_ENV,
            )
        return self._model

    def _agent(self, project: str = "") -> FileMemoryAgent:
        return FileMemoryAgent(
            model=self.model,
            memory_store=self.memory_store,
            project=project,
            scan_config=self._scan_config,
            persist_memories=self._persist,
        )

    # -- graph nodes -----------------------------------------------------

    def scan_node(self, state: IngestionState) -> dict:
        if state.get("errors"):
            return {}
        try:
            project = str(state.get("project") or "default")
            prompt = str(state.get("prompt") or "")
            root = resolve_repo_root(
                prompt,
                project,
                store=self.store,
                fallback_root=state.get("root"),
            )
            folders, files, skipped = scan_repository(root, self._scan_config)

            cleaned = 0
            store = self.memory_store
            if store is not None:
                cleanup = memory_tools.delete_memories_by_type(
                    store,
                    project=project,
                    memory_types=("file", "folder"),
                )
                cleaned = int(cleanup.get("results", {}).get("deleted", 0))

            return {
                "root": str(root),
                "folders": [folder.path for folder in folders],
                "files": [
                    {
                        "path": scanned.path,
                        "absolute_path": str(scanned.absolute_path),
                        "size_bytes": scanned.size_bytes,
                        "language": scanned.language,
                    }
                    for scanned in files
                ],
                "skipped": list(skipped),
                "cleaned": cleaned,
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
        try:
            project = str(state.get("project") or "default")
            root = Path(str(state.get("root") or ""))
            files = list(state.get("files") or [])
            groups = self._folder_file_groups(files)
            threshold = int(self._scan_config.max_files_per_folder)

            oversized_folders = sorted(
                folder for folder, items in groups.items() if len(items) > threshold
            )
            oversized_set = set(oversized_folders)

            # Deepest nested path first, then deterministic path order.
            ordered = sorted(
                files,
                key=lambda item: (
                    -folder_depth(parent_folder(str(item.get("path") or ""))),
                    str(item.get("path") or ""),
                ),
            )

            agent = self._agent(project)
            file_chunks: Dict[str, dict] = {}
            created = 0

            for item in ordered:
                path = str(item.get("path") or "")
                if parent_folder(path) in oversized_set:
                    continue
                absolute = Path(str(item.get("absolute_path") or ""))
                try:
                    raw = absolute.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
                line_count = text.count("\n") + (
                    1 if text and not text.endswith("\n") else 0
                )
                if line_count > self._scan_config.max_file_lines:
                    continue
                chunk = agent.author_file_memory(
                    path,
                    text,
                    language=str(item.get("language") or "text"),
                    project=project,
                )
                file_chunks[path] = chunk.to_dict()
                created += 1

            return {
                "file_chunks": file_chunks,
                "oversized_folders": oversized_folders,
                "created": int(state.get("created") or 0) + created,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            return {"errors": [f"file_memory failed: {exc}"]}

    def folder_memory_node(self, state: IngestionState) -> dict:
        if state.get("errors"):
            return {}
        try:
            project = str(state.get("project") or "default")
            folders = list(state.get("folders") or [""])
            files = list(state.get("files") or [])
            groups = self._folder_file_groups(files)
            file_chunks = dict(state.get("file_chunks") or {})
            oversized = set(state.get("oversized_folders") or [])
            threshold = int(self._scan_config.max_files_per_folder)

            agent = self._agent(project)
            folder_chunks: Dict[str, dict] = {}
            created = 0

            ordered_folders = sorted(
                folders, key=lambda path: (-folder_depth(path), path)
            )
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

            return {
                "folder_chunks": folder_chunks,
                "created": int(state.get("created") or 0) + created,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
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
        *,
        root: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        initial: Dict[str, Any] = {"prompt": prompt, "project": project}
        if root is not None:
            initial["root"] = str(Path(root).expanduser().resolve())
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
        },
    }


def run_pipeline(
    prompt: str,
    project: str,
    *,
    model: Optional[Any] = None,
    memory_store: Optional[MemoryStore] = None,
    store: Optional[SqliteStore] = None,
    root: Optional[str | Path] = None,
    scan_config: Optional[ScanConfig] = None,
    persist_memories: bool = True,
) -> Dict[str, Any]:
    """Run the repository ingestion pipeline and return the output contract."""
    pipeline = RepoIngestionPipeline(
        model=model,
        memory_store=memory_store,
        store=store,
        scan_config=scan_config,
        persist_memories=persist_memories,
    )
    return pipeline.run(prompt, project, root=root)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    memory_store: Optional[MemoryStore] = None,
    store: Optional[SqliteStore] = None,
) -> int:
    """CLI entrypoint. Prompt is read from stdin; JSON is written to stdout."""

    def _runner(prompt: str, project: str, *, model: Optional[Any] = None) -> Dict[str, Any]:
        return run_pipeline(
            prompt,
            project,
            model=model,
            memory_store=memory_store,
            store=store,
        )

    return run_pipeline_cli(
        _runner,
        description=PIPELINE_DESCRIPTION,
        argv=argv,
        stdin=stdin,
        stdout=stdout,
        model=model,
        provider_env=PROVIDER_ENV,
        model_env=MODEL_ENV,
    )


if __name__ == "__main__":
    raise SystemExit(main())
