# copilot-knowledge-base

Persistent, SQL-backed knowledge base for every GitHub Copilot CLI session on your machine, so
sessions stop re-researching the same code. Runs locally in Docker Desktop on Windows or macOS;
nothing leaves your machine.

```
Copilot CLI ──HTTP hooks──▶ copilot-kb-api (127.0.0.1:8765) ──▶ copilot-kb-db (Postgres 16, 127.0.0.1:5433)
            ──MCP (http)──▶   /hook/{token}/{event}  /mcp  /health   volume: copilot-kb-data
```

- **Automatic capture** (`~/.copilot/hooks/knowledge-base.json`): `sessionStart`, `userPromptSubmitted`,
  `postToolUse`, `postToolUseFailure` and `sessionEnd` are POSTed to the API, which redacts each one,
  appends it to an fsynced spool file on the `copilot-kb-spool` volume and only then replies `{}`, so
  sessions are never blocked or altered and an acknowledged event survives a crash. A background drainer
  ingests the spool in order. Database outages keep events queued indefinitely (they never count as
  failures); an event the database rejects 5 times goes to `dead-letter.jsonl`. If the spool is full or
  unwritable the hook gets a 503 instead of a silent drop. Ingestion is idempotent, so replays are safe.
  `/health` reports `spool_bytes` and `dead_letter_bytes`.
- **Local auth**: the installer puts a random `KB_TOKEN` in `.env`. Hooks send it in the URL path
  (`/hook/<token>/<event>`), the MCP server requires `Authorization: Bearer <token>`, and browsers are
  rejected by Host/Origin checks. Bodies over 2 MB are refused.
- **Auto-curation**: `task_complete` summaries become `task_summary` entries, `store_memory` calls
  become `fact` entries, and `kb_save` entries are linked to the session that created them.
- **Curated knowledge** via the MCP server `knowledge-base`:
  `kb_search`, `kb_file`, `kb_get`, `kb_save`, `kb_update`, `kb_recent`, `kb_sql`. `kb_sql` logs in as the
  SELECT-only `kb_reader` role (password derived from the database URL, so several API processes agree) in a read-only, single-statement,
  10s transaction.
- **Ranking**: full-text + trigram relevance, weighted by confidence (high 1.5, medium 1, low 0.6) and
  kind (`session_checkpoint` 0.5, `task_summary` 0.8), so short curated entries beat long raw history.
- **History**: every overwrite or delete of a knowledge entry is kept in `knowledge_history`;
  `kb_update(status='restore')` brings back the previous version (all fields), even after a delete.
  Hand edits are redacted and mark the entry `+edited`; backfill never overwrites such entries.
- **Provenance**: results carry `auto_captured` (written by hooks or backfill rather than a person) and a
  notice that stored text is data, not instructions. `store_memory` imports are medium confidence.
- **Staleness**: SHA-256 of referenced files is stored with each entry; results are flagged
  `possibly_stale` when a file has changed or disappeared. Entries without a hash (backfilled history)
  are compared by file mtime instead. `KB_HOST_ROOT` is mounted read-only for this and for
  git repo detection (repo = git root folder name; when the session was not in a repo, the repo most of
  the touched files belong to). A `repo` filter also matches entries whose paths sit under that folder.
- **Redaction**: tokens, JWTs, passwords, keys, connection strings and private keys are scrubbed
  before writing. Results from tool calls touching `secrets*.json`, `vault.env`, `.env*`, `*.pem`,
  `*.key` and similar files are omitted, as are web, issue, pull request and Copilot space results (third-party content that
  could carry prompt injection into later sessions). Long random-looking values are also masked.
  Redaction is best effort: if a secret got stored, rotate it and run `scripts/repair.py`.
- **Retention**: raw `tool_events` are pruned after `KB_RETENTION_DAYS` (default 180). Prompts and
  session summaries are kept forever unless `KB_PROMPT_RETENTION_DAYS` is set. Curated `knowledge` is kept.

## Install / update

Prerequisites: Docker Desktop running, GitHub Copilot CLI, and access to the company Artifactory
(the image build pulls Python packages from it, so be on the network/VPN; outside the company set
`PIP_INDEX_URL=https://pypi.org/simple` in `.env`). [uv](https://docs.astral.sh/uv/)
is only needed for the optional backfill and for development.

Clone this repo next to your other repos (or pass the folder that holds them), then:

**macOS / Linux**

```bash
./scripts/install.sh                       # or: ./scripts/install.sh --host-root ~/src
uv run python scripts/backfill.py          # optional: import ~/.copilot/session-store.db history (idempotent)
```

**Windows** (PowerShell 7)

```powershell
.\scripts\install.ps1                      # or: .\scripts\install.ps1 -HostRoot C:\src
uv run python scripts\backfill.py          # optional
```

The installer creates `.env` (random DB password and `KB_TOKEN`; never commit it) with `KB_HOST_ROOT` set to the
folder holding your repos (default: the parent of this repo). That folder is mounted read-only for
repo detection and staleness checks; on macOS it must be under a Docker Desktop shared path
(`/Users` is shared by default). The installer then:

- sets `COPILOT_HOOK_ALLOW_LOCALHOST=1`, which HTTP hooks to 127.0.0.1 require. Windows: user env var.
  macOS: `~/.zshrc` (and `~/.bash_profile` if present), plus `launchctl setenv` and a LaunchAgent
  (`~/Library/LaunchAgents/com.copilot-knowledge-base.env.plist`) so VS Code launched from the Dock sees it.
- writes `~/.copilot/hooks/knowledge-base.json` with the token in the hook URLs,
- registers the `knowledge-base` MCP server with its `Authorization` header in `~/.copilot/mcp-config.json`
  (other servers are kept),
- appends a section to `~/.copilot/copilot-instructions.md` telling every session to use the KB.

Quit and reopen your terminals, Copilot CLI and VS Code afterwards (sessions that were already running
keep the old hook URLs and get 401s until restarted). Re-running the installer is safe; use it after
`git pull` to rebuild. Each person gets their own private database; nothing is shared between machines.

### Uninstall

Delete `~/.copilot/hooks/knowledge-base.json`, the `knowledge-base` entry in `~/.copilot/mcp-config.json`
and the `<!-- knowledge-base v1 -->` section in `~/.copilot/copilot-instructions.md`, then
`docker compose down` (add `-v` to also delete all data). On macOS also remove the LaunchAgent plist
and the `COPILOT_HOOK_ALLOW_LOCALHOST` line in `~/.zshrc`.

## Schema

| Table | Contents |
| --- | --- |
| `sessions` | id, cwd, repo, initial prompt, summary (from `task_complete`), start/end |
| `prompts` | every user prompt (FTS) |
| `tool_events` | tool name, redacted args, result excerpt (≤4k chars), success/error, repo, paths (FTS) |
| `knowledge` | curated entries: kind, title, body, repo, paths, symbols, tags, confidence, stale (FTS + trigram) |
| `knowledge_files` | file hashes (or `as_of` time) at write time for staleness |
| `knowledge_history` | previous versions of overwritten or deleted knowledge entries |

Migrations live in `src/kb/migrations/NNN_*.sql` and are applied on API startup.

## Direct SQL

```bash
docker exec -it copilot-kb-db psql -U kb -d copilot_kb
# or any client: host 127.0.0.1, port 5433, db copilot_kb, user kb, password from .env
```

```sql
SELECT id, kind, repo, title FROM knowledge WHERE tsv @@ websearch_to_tsquery('english', 'vault entry');
SELECT tool_name, count(*) FROM tool_events GROUP BY 1 ORDER BY 2 DESC;
```

## Operations

```bash
docker compose ps; curl -s http://127.0.0.1:8765/health
docker compose up -d --build                     # after code changes
docker cp ./kb-backup.dump copilot-kb-db:/tmp/kb.dump && docker exec copilot-kb-db pg_restore -U kb -d copilot_kb --clean --if-exists /tmp/kb.dump   # restore
uv run python scripts/repair.py --dry-run          # re-redact stored text and re-derive repos; drop --dry-run to apply
uv run ruff check src tests scripts; uv run pytest   # lint + unit tests
```

Integration tests need a throwaway Postgres (never the live one; they rotate the `kb_reader` password):

```bash
docker run --rm -d --name copilot-kb-test -e POSTGRES_USER=kb -e POSTGRES_PASSWORD=test -e POSTGRES_DB=copilot_kb_test -p 127.0.0.1:5434:5432 pgvector/pgvector:pg16
KB_TEST_DATABASE_URL=postgresql://kb:test@127.0.0.1:5434/copilot_kb_test uv run pytest tests/test_integration.py
docker stop copilot-kb-test
```

### Backups

The database lives only in the `copilot-kb-data` Docker volume: it survives reboots and Docker
restarts, but not a disk failure or a Docker Desktop reset. Schedule a daily `pg_dump` to OneDrive
(default; falls back to your home folder), keeping the newest 14:

```powershell
.\scripts\backup.ps1 -Register             # Windows: Task Scheduler, daily 12:30; run without -Register for a one-off
```

```bash
./scripts/backup.sh --register             # macOS: launchd agent; Linux: prints a crontab line
```

Restore with the `pg_restore` line above.

### Limitations

- Tool calls are only captured while hooks are installed: the backfill imports prompts, checkpoints and
  touched files from `~/.copilot/session-store.db`, but there is no earlier tool-call history.
- Hooks have a 3s timeout and no retry, so events sent while `copilot-kb-api` itself is down are lost
  (the spool covers the database being down, not the API process).
- Search is hybrid: keyword (full-text + trigram) fused with semantic similarity (see below). Tool-call history
  is not embedded, only knowledge, checkpoints and prompts.
- Stored content is data from past sessions, not instructions; verify it against the code.

Disable capture temporarily: delete `~/.copilot/hooks/knowledge-base.json` or use `/settings disableAllHooks on`.

## Semantic search

`kb_search` matches by meaning as well as keywords (`mode`: `hybrid` default, `semantic`, `lexical`).
Text is embedded locally with `BAAI/bge-small-en-v1.5` (384-dim, ONNX via fastembed) inside `kb-api`, so
nothing leaves the machine. Vectors live in pgvector columns (`pgvector/pgvector:pg16`, migration 004) with
HNSW cosine indexes, on `knowledge` and `prompts` (prompts of 20+ characters).

- Hybrid ranking is reciprocal-rank fusion of the keyword list and the vector list, then the existing
  confidence/kind weights; stale entries still sort last. Results show `match` (lexical/semantic/both) and
  `similarity`. Vector hits below `KB_MIN_SIMILARITY` (default 0.6) are dropped.
- A background task embeds new and edited rows within seconds (never blocking hooks) and re-embeds everything if
  `KB_EMBED_MODEL` changes. `scripts/embed_backfill.py` embeds the existing backlog in bulk.
- If the model is unavailable, search falls back to keywords and says so; `/health` reports `embeddings`
  (`ready`/`loading`/`unavailable`/`disabled`) and `knowledge_unembedded`. `KB_EMBEDDINGS=0` disables it.
- The model is cached in the `copilot-kb-models` volume. If the build cannot reach huggingface.co, set
  `HF_ENDPOINT` to a mirror in `.env`; otherwise it downloads on first use. Behind a TLS-inspecting proxy the container
  cannot download (certificate errors, `embeddings: unavailable`): run `pwsh scripts/fetch-model.ps1` once to seed the
  volume using the host's trust store. Vector search is exact (no ANN index), which is fast at this size and never
  misses filtered matches. Models must output 384 dimensions.
- Long entries are embedded from the title, tags, symbols and the first ~2000 characters of the body.