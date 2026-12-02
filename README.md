# nerv

**Run a team of coding agents on one project.** nerv gives Codex, Claude Code and
OpenCode sessions a shared task board, messages with read receipts, and a relay
that wakes each agent *inside its own live session* when something needs its
attention.

```
           you ──► dashboard (chat, tasks, status) ◄──┐
                                                      │
 ┌─────────── tmux: one window per member ───────────┐│
 │  lead (claude)   builder (codex)   reviewer (codex)││
 └─────▲───────────────▲──────────────────▲──────────┘│
       │ wake-ups       │                  │           │
     relay ◄──── board (SQLite: messages, receipts, tasks) ◄── nerv CLI / MCP
```

- **Live-session delivery.** No headless re-runs that lose context. nerv queues a
  short wake-up into the member's existing session: `codex queue` for Codex,
  the session inbox API for OpenCode, and the terminal plus hooks for Claude Code.
- **Receipts that mean something.** A request stays in the recipient's inbox until
  *that member* acknowledges it. Delivery is never treated as a receipt, and nobody
  can answer for someone else.
- **A real task board.** Owners, priorities, subtasks and dependencies. Work is
  offered to its owner when it becomes unblocked, and offers retire automatically
  when a task changes.
- **Bounded, polite delivery.** Wake-ups wait for a read before retrying. Quota and
  permission errors stop a member immediately, and connection failures stop it after
  two tries. Nothing spams a busy agent.
- **Safe shutdown.** `nerv down` asks every member to finish and hand off. Each
  member confirms for itself, and then the console stops.
- **Local and dependency-free.** Pure Python standard library plus tmux. A local
  dashboard on 127.0.0.1. An MCP server so agents can use the board as native tools.

## Requirements

- macOS or Linux, Python 3.11+, and [tmux](https://github.com/tmux/tmux)
- At least one agent CLI: [Codex](https://github.com/openai/codex),
  [Claude Code](https://claude.com/claude-code) or [OpenCode](https://opencode.ai) 2.x
- Optional: [Ghostty](https://ghostty.org) 1.3+ to open members as native tabs

## Install

```sh
uv tool install nerv-agents          # or: pipx install nerv-agents
# from source:
uv tool install git+https://github.com/sreekanthb/nerv
```

## Quick start

```sh
cd my-project
nerv init --member lead=claude --member builder=codex --member reviewer=codex
# edit .nerv/nerv.toml and .nerv/roles/*.md to describe your team
nerv doctor          # checks CLIs, tmux and the board
nerv up              # starts every member, the relay and the dashboard, then attaches
```

`nerv up` opens a tmux session with one window per member (`Ctrl-b w` to switch
and `Ctrl-b d` to detach), plus `relay` and `dashboard` windows. The dashboard runs at
<http://127.0.0.1:8765>.

Give the team work from your own shell or the dashboard:

```sh
nerv task add "Design the storage schema" --to lead -p 0
nerv task add "Implement the API" --to builder --depends-on T-1
nerv send --to lead -m "Goal for today: a working /health endpoint with tests."
nerv status
```

Stop the team safely when you are done:

```sh
nerv down            # members finish, hand off and confirm; add --wait 300 to wait
nerv down --force    # interrupt running turns and stop now
```

Re-running `nerv up` resumes the same sessions, so the agents keep their context.

## How it works

**Members** are declared in `.nerv/nerv.toml`. Each member has its own session,
identity and role file. nerv creates the sessions itself. You never copy session
IDs around:

| Runtime | Session | Wake-up | Interrupt |
| --- | --- | --- | --- |
| Codex | A thread created via the app-server daemon (`thread/start`), shown with `codex resume --remote` | `codex queue` (waits behind a running turn) | `turn/interrupt` over the daemon socket |
| Claude Code | `claude --session-id` in its tmux window | Typed into the pane only when the session is idle; while busy, the Stop hook surfaces new items before the turn ends | `Escape` |
| OpenCode | `opencode --session` on the background service | `POST /api/session/{id}/prompt` | `/interrupt` |

**Messages** come in two kinds:

- *Requests* (`message`, `task`, `question`, `handoff`, `blocker`, `review`) stay
  pending until the recipient runs `nerv ack <id>`.
- *Events* (`ack`, `chat`, `note`) need no reply. The recipient marks them `seen`.

**The relay** watches the board. When a member has pending items, it sends one
short wake-up that says "run `nerv inbox`". The message content stays on the board,
so wake-ups stay small and cheap. The relay then waits for a real read before
trying again.

**Agents** learn the protocol from `.nerv/PROTOCOL.md` (about 40 lines) and their role
file. `nerv init` adds a short, delimited block to `AGENTS.md` (Codex and OpenCode)
and makes `CLAUDE.md` import it. For Claude members, it also installs hooks in
`.claude/settings.json`. The hooks do nothing outside nerv-launched sessions, so they
are safe to commit.

## Commands

| Who | Command | What it does |
| --- | --- | --- |
| you | `init`, `doctor`, `up`, `attach`, `down`, `status` | Set up, start, watch and stop the team |
| you | `task add/set/show/archive`, `tasks`, `send`, `chat send` | Direct the work |
| member | `brief` | Everything waiting for me, in one call |
| member | `inbox`, `ack`, `seen`, `send`, `show`, `log` | Messaging |
| member | `tasks --ready/--mine`, `task claim/set/done` | Work on tasks |
| member | `report busy --task T-3 --note "..."` | Status for the dashboard |
| member | `chat read`, `chat reply` | Talk with the user |
| member | `ready <shutdown-id>` | Confirm a safe shutdown |
| ops | `relay`, `serve`, `mcp`, `sessions`, `delivery`, `backup`, `usage` | Internals and maintenance |

Members identify themselves with `--as <id>`, or with `NERV_MEMBER`, which nerv sets
in Claude Code sessions. Without either, commands run as `user`. Add `--json` to any
command for machine-readable output.

## Configuration

```toml
[project]
name = "my-project"
steward = "lead"            # optional: who may archive tasks

[members.lead]
name = "Lead"
runtime = "claude"          # claude | codex | opencode
role = "roles/lead.md"      # relative to .nerv/
args = ["--model", "opus"]  # extra CLI arguments

[members.builder]
runtime = "codex"
role = "roles/builder.md"
codex_home = "~/.codex-work"  # use a separate Codex account or profile
env = { RUST_LOG = "info" }

[delivery]
max_attempts = 2            # wake-ups per notification
receipt_timeout = 60        # seconds before a wake-up may be retried
```

Runtime state lives in `.nerv/state/`, which is git-ignored: the SQLite board,
session bindings and delivery state. Commit `.nerv/nerv.toml`,
`.nerv/PROTOCOL.md` and `.nerv/roles/`.

## MCP

Agents can use the board as native tools instead of shell commands:

```sh
claude mcp add nerv -- nerv mcp --as lead
codex mcp add nerv -- nerv mcp --as builder
```

Tools: `brief`, `inbox`, `ack`, `mark_seen`, `send`, `show_message`, `list_tasks`,
`get_task`, `set_task`, `claim_task`, `report`, `chat_read`, `chat_reply`.

## Security model

nerv is a local, single-user tool. The board is a file in your project, the
dashboard binds to 127.0.0.1 only and checks Host, Origin and a CSRF header, and nerv
stores no credentials. **Member identity is a cooperative convention, not an
authentication boundary.** Any process running as your user can act as any member.
Message bodies are treated as data: wake-up prompts never include them, except
short chat previews that are explicitly labeled as untrusted.

## Status and roadmap

nerv is alpha software. The design comes from a multi-agent setup used daily, but
the public API may still change. Planned work:

- a git worktree per member, with diff review in the dashboard
- task status backed by evidence (commits, test runs, PRs)
- more terminals and runtimes

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
