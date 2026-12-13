# Changelog

## Unreleased

### Added

- Interactive `nerv init` lists saved members from `~/.nerv/config.toml` and
  lets you choose which ones to include in a new project.
- Explorer tab in the dashboard: browse the project's files and view Markdown and
  HTML as rendered, static pages (scripts never run), plus any text file as source.
  `.git`, `.env` files, nerv's runtime state and git-ignored files are not shown.
- A page per task (`#tasks/T-1`, or click a task on the board): details, status,
  priority, owner, who reports working on it, parent, subtasks, dependencies and
  the tasks it blocks, plus one activity timeline of every change and every
  message filed under the task, with read receipts

- `Ctrl-b Q` in the console stops the team safely (confirm, then a background
  `nerv down`); the dashboard's Team view shows the shortcut. `nerv down --background`
  runs the same detached stop.

- `examples/demo`: a fictional project with a seeded board and a `demo.sh` that
  runs a relay and the dashboard without starting agents, for testing and screenshots

### Changed

- `nerv up` and `nerv attach` open the team in the terminal they were run from.
  Ghostty tabs are opt-in with `--terminal ghostty` or `NERV_TERMINAL=ghostty`.

### Fixed

- Codex members failed to start with `invalid_socket_path` on Codex 0.163+, which
  keeps the app-server socket behind a symlink

## 0.2.0 (2026-12-03)

### Added

- Interactive `nerv init`: asks for the project and each member one by one,
  including the Codex account folder, working directory and role template (`peer`
  for a team of equals), then optional groups. `--member` and `--no-input` never prompt.
- Ghostty tabs by default on macOS, with tmux hidden underneath; `nerv attach`
  reuses open tabs, and `nerv down` closes them
- Login checks: `nerv up` and `nerv login` run each logged-out Codex or Claude
  account's login flow, one after another. A new Codex account folder counts as
  logged out.
- `nerv sessions attach/forget`: bind existing Codex, Claude Code or OpenCode
  conversations. A lost or moved session is reported, never silently replaced.
- Relaunch asks members that are already running for a fresh status
- Work-loop protocol: reread after each task, bounded review when idle, proposals
  kept apart from assignments
- Per-member working directories (`cwd`) and named `[groups]` with their own
  dashboard conversations
- `nerv refresh` restarts only the relay and dashboard
- `nerv --version` shows the commit being run

### Changed

- Claude Code hooks are passed with `claude --settings` at launch; nothing is
  written to the repository's `.claude/`
- Safe shutdown waits until every session is idle with an empty queue, blocks
  `nerv up` during a drain, and verifies the console really stopped

### Fixed

- Prompts sent to a busy Claude session are held until the turn ends. They survive
  failed terminal sends and respect delivery stops and retry limits.
- A closing console no longer wakes agents
- The dashboard's chat list shows one conversation per row instead of tall columns
- `sessions attach` and `forget` refuse to rebind a member whose console is running
- Failed shutdown cleanup stays paused and can be retried with `nerv down`;
  listener checks require evidence that the dashboard port closed

## 0.1.0 (2026-12-02)

First public version.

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
