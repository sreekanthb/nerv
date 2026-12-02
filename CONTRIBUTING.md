# Contributing to nerv

Thanks for helping. nerv aims to stay small, dependency-free and predictable.

## Development

```sh
git clone https://github.com/sreekanthb/nerv && cd nerv
uv run pytest            # creates a venv with the dev dependencies and runs the tests
uv tool install --editable .   # puts your working copy on PATH as `nerv`
```

Run anything that touches tmux on a separate tmux server so your own sessions are
never affected:

```sh
export NERV_TMUX_SOCKET=nerv-dev
```

## Guidelines

- **Standard library only** at runtime. Dev tools are fine.
- **Never treat delivery as a receipt.** Only the recipient's own `ack` or `seen`
  changes what is pending. Keep this invariant in every new code path.
- **Keep the agent-facing text short.** Every word in `prompts.py` and
  `templates/PROTOCOL.md` is paid for in tokens on every wake-up.
- **Runtime adapters** live in `src/nerv/runtimes/` and implement the interface
  documented in `runtimes/__init__.py`. A new runtime needs tests with a fake
  session server or a monkeypatched transport, not a live agent.
- Add a test for every bug fix and behavior change. Run `uv run pytest` before
  opening a pull request.

## Layout

| Module | Responsibility |
| --- | --- |
| `project.py` | Finding the project, parsing `nerv.toml`, locks, atomic files |
| `store.py` | SQLite schema and the append-only message log |
| `board.py` | Requests, events, acks and receipts |
| `tasks.py` | Task board, dependencies and offers |
| `chat.py` | User and member chat |
| `delivery.py` | Wake-up scheduling and per-member stop rules |
| `relay.py` | The loop that wakes members |
| `runtimes/` | Codex, Claude Code and OpenCode adapters |
| `accounts.py` | Login checks before members start |
| `console.py`, `tmux.py` | `nerv up` / `attach` |
| `shutdown.py` | `nerv down` |
| `web.py`, `ui/` | Local dashboard |
| `mcp.py` | MCP server |
| `hooks.py` | Claude Code hooks |
| `scaffold.py`, `templates/` | `nerv init` |
