# Changelog

## 0.1.0 (unreleased)

First public release.

- Project config in `.nerv/nerv.toml`, `nerv init` scaffolding with a short agent
  protocol and role templates
- SQLite board: append-only messages, receipts that only the recipient can write,
  member status
- Task board with owners, priorities, subtasks, dependencies, claiming and
  automatic offers
- Relay with live-session delivery, receipt-aware retries and per-member stop rules
- Runtime adapters for Codex (app-server daemon), Claude Code (tmux + hooks) and
  OpenCode 2.x (service API)
- `nerv up` / `attach` / `down` console on tmux, with optional Ghostty tabs and a safe
  shutdown handshake
- Local dashboard with team status, task board and chat
- MCP server exposing the board as agent tools
