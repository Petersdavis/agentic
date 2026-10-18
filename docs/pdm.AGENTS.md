# PDM Project Agent Guide (`docs/pdm.AGENTS.md`)

This guide governs autonomous agent execution within **Python / PDM** projects (such as `.`, `projects/options`, etc.) inside the `agentic` multi-project orchestrator.

---

## 🐍 Project Conventions

### 1. Package & Dependency Management
- **Tooling**: Always use [PDM](https://pdm-project.org/) for Python dependencies and virtualenv management.
- **Lockfile Integrity**: Never edit `pdm.lock` manually. Use:
  ```bash
  # Adding runtime dependencies
  pdm add <package_name>

  # Adding development / test dependencies
  pdm add -d <package_name>

  # Synchronizing environment with lockfile
  pdm install --frozen
  ```
- **Virtualenv**: Local virtual environments live in `.venv/` and are ignored by git.
- **Python Version**: Ensure compatibility with `requires-python` specified in `pyproject.toml`.

### 2. Testing & Validation
- **Test Runner**: Run tests using `pdm run pytest`:
  ```bash
  # Run entire suite
  pdm run pytest

  # Run specific test file
  pdm run pytest tests/test_example.py

  # Run with coverage (if configured)
  pdm run pytest --cov=src
  ```
- **Linting & Formatting**:
  ```bash
  # Lint check
  pdm run ruff check .

  # Format check
  pdm run ruff format --check .
  ```

---

## 🐳 Container Execution Pattern

All tasks should be executed inside the isolated `agentic-pdm:latest` container.

### Docker Run Pattern
```bash
docker run --rm \
  -u $(id -u):$(id -g) \
  -v "<ephemeral_workspace_path>:/workspace" \
  -w /workspace \
  -e DEEPSEEK_API_KEY="${DEEPSEEK_API_KEY}" \
  -e OPENAI_API_KEY="${OPENAI_API_KEY}" \
  agentic-pdm:latest \
  <command>
```

### Key Execution Rules in Container:
1. **Host UID/GID Mapping**: Always run with `-u $(id -u):$(id -g)` or as `agent` (UID 1000) so files written inside the container retain proper ownership on the host.
2. **Ephemeral Workspace Mounting**: Mount only the ephemeral git worktree created for the specific task. Do not mount the main repository root directly when performing write operations.
3. **Validation Command**: Before marking a task `review`, the Code Writer must execute:
   ```bash
   pdm run pytest
   ```
   and ensure 0 failures.

---

## 📋 Task Lifecycle in PDM Projects

1. **Planner Agent**:
   - Decomposes work into atomic Python units.
   - Specifies target files in `context` (e.g. `src/module.py`, `tests/test_module.py`).
2. **Code Writer Agent**:
   - Spins up ephemeral worktree.
   - Updates `status` to `in_progress` in `progress.json`.
   - Modifies code and writes tests.
   - Executes validation in `agentic-pdm:latest`.
   - Records notes in `plan/tasks/<task_id>.json`.
   - Sets `status` to `review`.
3. **Reviewer Agent**:
   - Inspects `git diff`.
   - Runs `docker run ... agentic-pdm:latest pdm run pytest`.
   - Confirms requirements are satisfied.
   - Updates `status` to `done` and merges ephemeral branch.
