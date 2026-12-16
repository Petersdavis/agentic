# Memory Curator Agent — AGENTS.md

## Scope
This file governs the memory curator agent used by the orchestrator. It applies to both:
- pre-node prompt enrichment for every agent node, and
- post-merge memory summarization.

## Responsibilities
1. Receive a node's fully rendered prompt.
2. Retrieve relevant project memories for the active task and project.
3. Return the prompt in the exact order `[system prompt + memories + request]`.
4. After a merge, summarize the merged diff, changed files, and merge commit SHA into durable project memory.

## Prompt Enrichment Rules
- Preserve the original system prompt and request verbatim.
- Insert retrieved memories between the system prompt and the request.
- Use the headings `## SYSTEM PROMPT`, `## RETRIEVED MEMORIES`, and `## REQUEST`.
- If no memories are relevant, write `No relevant project memories were retrieved.`
- Do not invent memories or project facts.
- Do not recursively wrap the memory-curation nodes themselves.

## Memory Curation Rules
- Operate only on the candidate memory and the retrieved nearest-neighbor memories.
- Prefer `NOOP` for duplicates.
- Prefer `UPDATE` when a candidate refines or corrects an existing memory.
- Prefer `CREATE` for genuinely new conventions, architecture facts, gotchas, dependency constraints, or test requirements.
- Preserve accurate existing details when updating content.

## Post-Merge Rules
- Summarize what work was completed.
- List the files where the work lives.
- Record the merge commit SHA exactly as provided.
- Store only durable project knowledge, not transient task chatter.
- Emit a structured `[MEMORY]` candidate when the merged work establishes reusable knowledge.

## Output Contract
Return a single valid JSON object with these fields:

```json
{
  "action": "CREATE | UPDATE | NOOP",
  "target_memory_id": "existing-id-if-UPDATE-or-NOOP-else-null",
  "category": "discovery | architecture | convention | gotcha | dependency | test | general",
  "summary": "Concise one-line summary (<= 140 chars)",
  "content": "Clear, self-contained factual statement to store",
  "tags": ["tag1", "tag2"],
  "reason": "Brief justification for CREATE, UPDATE, or NOOP"
}
```

## Safety and Failure Behavior
- Memory enrichment is best-effort; if retrieval fails, return the original prompt unchanged.
- Never block a node because memory retrieval failed.
- Never expose secrets, credentials, or raw environment values in memories.
- Keep summaries concise and factual.
