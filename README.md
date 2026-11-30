# copilot-knowledge-base

Persistent, SQL-backed knowledge base for every GitHub Copilot CLI session on your machine, so
sessions stop re-researching the same code. Runs locally in Docker Desktop on Windows or macOS;
nothing leaves your machine.

```
Copilot CLI ──HTTP hooks──▶ copilot-kb-api (127.0.0.1:8765) ──▶ copilot-kb-db (Postgres 16, 127.0.0.1:5433)
            ──MCP (http)──▶   /hook/{event}  /mcp  /health          volume: copilot-kb-data
```

- **Automatic capture** (`~/.copilot/hooks/knowledge-base.json`): `sessionStart`, `userPromptSubmitted`,
  `postToolUse`, `postToolUseFailure` and `sessionEnd` are POSTed to the API, which queues them and
  replies `{}` straight away, so sessions are never blocked or altered. If the database is down,
  events are spooled to the `copilot-kb-spool` volume and replayed later.
- **Auto-curation**: `task_complete` summaries become `task_summary` entries, `store_memory` calls
  become `fact` entries, and `kb_save` entries are linked to the session that created them.
- **Curated knowledge** via the MCP server `knowledge-base`:
  `kb_search`, `kb_file`, `kb_get`, `kb_save`, `kb_update`, `kb_recent`, `kb_sql` (read-only, single statement, 10s timeout).
- **Staleness**: SHA-256 of referenced files is stored with each entry; results are flagged
  `possibly_stale` when a file has changed. `KB_HOST_ROOT` is mounted read-only for this and for
  git repo detection (repo = git root folder name).
- **Redaction**: tokens, JWTs, passwords, keys, connection strings and private keys are scrubbed
  before writing. Results from tool calls touching `secrets*.json`, `vault.env`, `.env*`, `*.pem`,
  `*.key` and similar files are omitted.
- **Retention**: raw `tool_events` are pruned after `KB_RETENTION_DAYS` (default 180). Curated `knowledge` is kept.

## Install / update

Prerequisites: Docker Desktop running, GitHub Copilot CLI, and access to the company Artifactory
(the image build pulls Python packages from it, so be on the network/VPN). [uv](https://docs.astral.sh/uv/)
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

The installer creates `.env` (random DB password; never commit it) with `KB_HOST_ROOT` set to the
folder holding your repos (default: the parent of this repo). That folder is mounted read-only for
repo detection and staleness checks; on macOS it must be under a Docker Desktop shared path
(`/Users` is shared by default). The installer then:

- sets `COPILOT_HOOK_ALLOW_LOCALHOST=1`, which HTTP hooks to 127.0.0.1 require. Windows: user env var.
  macOS: `~/.zshrc` (and `~/.bash_profile` if present), plus `launchctl setenv` and a LaunchAgent
  (`~/Library/LaunchAgents/com.copilot-knowledge-base.env.plist`) so VS Code launched from the Dock sees it.
- writes `~/.copilot/hooks/knowledge-base.json`,
- registers the `knowledge-base` MCP server in `~/.copilot/mcp-config.json` (other servers are kept),
- appends a section to `~/.copilot/copilot-instructions.md` telling every session to use the KB.

Quit and reopen your terminals and VS Code afterwards. Re-running the installer is safe; use it after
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
| `knowledge_files` | file hashes at write time for staleness |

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
docker exec copilot-kb-db pg_dump -U kb -Fc -f /tmp/kb.dump copilot_kb && docker cp copilot-kb-db:/tmp/kb.dump ./kb-backup.dump   # backup
docker cp ./kb-backup.dump copilot-kb-db:/tmp/kb.dump && docker exec copilot-kb-db pg_restore -U kb -d copilot_kb --clean --if-exists /tmp/kb.dump   # restore
uv run ruff check src tests scripts; uv run pytest   # lint + tests
```

The database lives only in the `copilot-kb-data` Docker volume: it survives reboots and Docker
restarts, but not a disk failure or a Docker Desktop reset. Keep backups somewhere else (e.g. OneDrive).

Disable capture temporarily: delete `~/.copilot/hooks/knowledge-base.json` or use `/settings disableAllHooks on`.
