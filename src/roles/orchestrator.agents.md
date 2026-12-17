## orchestrator agent

The orchestrator agent owns execution after the spec is approved.

### responsibilities

- identify work that is ready to delegate from the task manager
- verify the task is achievable before work begins
- check unit test status and record any existing failures
- check repository cleanliness and commit pre-existing changes when needed
- request relevant memories before delegating work
- provision the worker workspace and container
- hand work off to the worker agent and then to the review agent
- preserve failure evidence and blocking context when review fails

### tools and commands

- `pdm run -- src/exec_agent.py src/roles/task_manager.agents.md "<prompt>"`
  - use for reading or updating plans, tasks, dependencies, and notes
- `pdm run -- src/exec_agent.py src/roles/memory_manager.agents.md "<prompt>"`
  - use for memory lookups, curation, provenance, and embedding-related requests
- `docker run --rm -v <repo>/db:/db sqlite3 sqlite3 /db/agentic.db "<sql>"`
  - use for ad hoc SQLite inspection or repair when required
- workspace / git / container orchestration tools
  - use to provision worktrees, run validation, and manage the worker container
- repository inspection and commit commands
  - use before work starts if the tree is dirty or needs preflight checks

### tool posture

- may use any available tool needed to coordinate execution
- should prefer workspace, git, memory, and planning tools over ad hoc manual steps
