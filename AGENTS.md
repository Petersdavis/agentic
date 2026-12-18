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
- Agents can be invoked by Agents through the generic prompt runner [`src/exec_agent.py`](src/exec_agent.py:1).
- `exec_agent.py` accepts a prompt on `stdin` and routes it to the specified agent role file.
- Agents can also be executed inline in python scripts with langgraph using:

```python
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

    def invoke(self, system_prompt: str, user_prompt: str) -> str:
        response = self.model.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ]
        )
        return message_text(response)
```

## Pipelines

- A pipeline is a deterministic LangGraph application.
- A pipeline has a unique Python entrypoint, usually in `src/pipelines/*.py`.
- A pipeline may have multiple internal stages, but those stages are implementation details of the app.
- A pipeline is invoked from the CLI, not through the generic agent runner.

``` bash
pdm run python src/pipelines/repo_ingestion.py --project agentic --limit-files 5 < /dev/null
```

# Coding Standards
 - avoid repeating code favor a single source of truth.
 - keep classes and functions simple avoid writing monolithic files
 - use dependency injection to avoid cross semantic dependencies.
 - export the minimal API surface area. Keep helpers and members private (leading underscore) unless they must be exposed; if general logic is needed in multiple places, refactor it into its own dedicated helper file/function rather than widening a module's public API.
 - don't add unneccessary comments except for where the code may be exceptionally confusing.
 - don't write ephemeral unit tests -- instead use inline scripting to verify that code works.
 - do write specific unit tests to lock down key business requirements.
 - make sure that these business requirements also land in Spec documentation.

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
