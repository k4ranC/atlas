# Atlas (developer notes)

This folder is the Atlas voice assistant. `PERSONA.md` is the runtime personality: `atlas/brain.py` passes it to
`claude -p` with `--append-system-prompt-file`. Do not put the persona in this file; it would make every Claude Code
session opened in this folder talk like a butler.

- Run: `scripts\run.ps1` · Logs: `data\atlas.log` · Tools: `atlas/tools_server.py` (MCP, registered in `mcp.json`)
- Python deps via `uv sync`; `mcp` is pinned `<2` (FastMCP v1 API).
- `data/` holds secrets and tokens and is git-ignored.
- `scripts\run.ps1` fast-forwards from `origin/main` on every launch so multiple installs of this repo stay in sync;
  it never overwrites uncommitted or diverged local work (`git merge --ff-only`), it just skips silently.
- Per-install customisation lives outside the synced files: `config.local.yaml` overrides `config.yaml` (name,
  address style, etc.), and an optional `persona.local.md` fully replaces `PERSONA.md` if present. Both are
  git-ignored, so the auto-sync above and the self-heal mechanic never touch them.
