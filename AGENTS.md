# Project level settings:

## pdm project
  use `pdm run <...>` to access packages
  use `pdm run pytest <...>` to run unit tests 


# Naming conventions

This repository distinguishes between **agents** and **pipelines**.

## Agents

- An agent is an LLM-facing role contract.
- Agents are described in `src/roles/*.agents.md` files.
- An agent describes responsibilities, tool posture, and the shape of the work it can perform.
- Agents are invoked through the generic prompt runner [`src/exec_agent.py`](src/exec_agent.py:1).
- `exec_agent.py` accepts a prompt on `stdin` and routes it to the specified agent role file.

## Pipelines

- A pipeline is a deterministic LangGraph application.
- A pipeline has a unique Python entrypoint, usually in `src/pipelines/*.py`.
- A pipeline may have multiple internal stages, but those stages are implementation details of the app.
- A pipeline is invoked directly as Python code, not through the generic agent runner.


# 🧭 Repository Map
- [`/src/`](src/)
  - [`master_agent.py`](src/master_agent.py)
  - [`exec_agent.py`](src/exec_agent.py)
  - [`orchestrator_agent.py`](src/orchestrator_agent.py)
  - [`logger/`](src/logger/)
    - [`logger.py`](src/logger/logger.py)
  - [`storage/`](src/storage/)
    - [`__init__.py`](src/storage/__init__.py)
    - [`schema.py`](src/storage/schema.py)
    - [`migrations.py`](src/storage/migrations.py)
    - [`sqlite.py`](src/storage/sqlite.py)
  - [`roles/`](src/roles/)
    - one [`<role>.agents.md`](src/roles/) file per unique agent
  - [`pipelines/`](src/pipelines/)
    - all [`MCP layer 1`](.shared_orchestrator_mk2/SPEC.md:66) pipelines
  - [`tools/`](src/tools/)
    - [`memory_tools.py`](src/tools/memory_tools.py)
    - [`task_tools.py`](src/tools/task_tools.py)
  - [`nodes/`](src/nodes/)
  - [`repository_ingestion/`](src/repository_ingestion/)
- [`/db/`](db/)
  - [`agentic.db`](db/agentic.db)
- [`/docs/`](docs/)
- [`/tests/`](tests/)
- [`/projects/`](projects/)
- [`/docker/`](docker/)
- [`README.md`](README.md)
