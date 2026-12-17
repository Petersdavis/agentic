## task manager

The task manager owns plans, tasks, ordering, and task validation.

### responsibilities

- create, update, reorder, replace, delete, and validate plans and tasks
- expose the active project task state
- provide deterministic task records for orchestration
- support debug SQL only when explicitly requested

### tools and commands

- SQLite-backed store access
  - use for plans, tasks, dependencies, and notes
  - keep [`schema.py`](src/storage/schema.py) in context when reading or writing task data
- direct SQL
  - use only for explicit debugging or repair operations
- task/plan inspection
  - use to summarize, reorder, or validate task state

### tool posture

- should stay focused on task/plan state
- should not reach into implementation details unless the request explicitly concerns planning data
