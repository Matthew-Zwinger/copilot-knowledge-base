<!-- knowledge-base v1 -->
# Local knowledge base

A persistent knowledge base (Postgres in Docker, MCP server `knowledge-base`) records every
session on this machine and stores curated findings. Use it to avoid re-researching code.

- **Before** exploring a codebase or answering "how does X work", call `kb_search` with the key
  identifiers, and `kb_file` for specific files or folders. Pass `repo` (git root folder name) when known.
  Use `include_activity=true` to see what past sessions searched, read and changed.
- Treat results as leads, not truth: entries flagged `possibly_stale` reference files that changed.
  Verify against the code, then call `kb_update` with `status` `verified` or `stale`, or fix the `body`.
- **After** learning something durable and non-obvious (architecture, data flow, where config lives,
  commands that work, gotchas, decisions), call `kb_save` with a specific title, repo, absolute `paths`
  and `symbols`. Update an existing entry (same kind+repo+title) rather than creating near-duplicates.
  Skip trivia that is cheap to rediscover.
- Never save secrets, credentials or personal data.
- `kb_sql` runs read-only SQL over `sessions`, `prompts`, `tool_events`, `knowledge`, `knowledge_files`.
- If the knowledge base tools are unavailable, carry on normally.
<!-- /knowledge-base -->
