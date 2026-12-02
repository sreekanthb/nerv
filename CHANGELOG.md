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
- Login checks: `nerv up` and `nerv login` run each logged-out Codex or Claude
  account's login flow, one after another
- `nerv sessions attach/forget`: bind existing Codex, Claude Code or OpenCode
  conversations; a lost or moved session is reported, never silently replaced
- Relaunch asks running members for a fresh status; Ghostty tabs are reused
- Work-loop protocol: reread after each task, bounded review when idle, proposals
  kept apart from assignments
- Safe shutdown holds prompts for busy Claude sessions, waits until every session
  is idle with an empty queue, blocks `nerv up` during a drain and verifies the
  console stopped
- Per-member working directories (`cwd`) and named `[groups]`
- `nerv refresh` restarts only the relay and dashboard
- Local dashboard with team status, task board, and team/group/member chat
- MCP server exposing the board as agent tools
