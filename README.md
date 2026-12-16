<p align="center">
  <img src="docs/assets/logo.svg" alt="nerv" width="460">
</p>

<h3 align="center">Run a team of coding agents on one project.</h3>

<p align="center">
  Codex, Claude Code and OpenCode sessions share a task board, messages with read
  receipts, and a relay that wakes each agent <em>inside its own live session</em>.
</p>

<p align="center">
  <a href="https://github.com/sreekanthb/nerv/actions/workflows/ci.yml"><img src="https://github.com/sreekanthb/nerv/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/sreekanthb/nerv/releases/latest"><img src="https://img.shields.io/github/v/release/sreekanthb/nerv?color=ff5a4e" alt="Release"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/sreekanthb/nerv?color=555" alt="License"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

```
           you ──► dashboard (chat, tasks, status) ◄──┐
                                                      │
 ┌─────────── tmux: one window per member ───────────┐│
 │  lead (claude)   builder (codex)   reviewer (codex)││
 └─────▲───────────────▲──────────────────▲──────────┘│
       │ wake-ups       │                  │           │
     relay ◄──── board (SQLite: messages, receipts, tasks) ◄── nerv CLI / MCP
```

- **Reusable team members.** Define members once in `~/.nerv/config.toml`, then
  pick the ones you want each time you run `nerv init`. [Saved member setup](docs/saved-members.md)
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
  member confirms for itself. nerv then checks that every session is idle with an
  empty queue, and that the console really stopped.
- **Your sessions are never silently replaced.** If a bound session disappears,
  nerv stops and asks. You can also attach conversations you already have.
- **Local and dependency-free.** Pure Python standard library plus tmux. A local
  dashboard on 127.0.0.1. An MCP server so agents can use the board as native tools.

## Requirements

- macOS or Linux, Python 3.11+, and [tmux](https://github.com/tmux/tmux)
- At least one agent CLI: [Codex](https://github.com/openai/codex),
  [Claude Code](https://claude.com/claude-code) or [OpenCode](https://opencode.ai) 2.x
- Optional: [Ghostty](https://ghostty.org) 1.3+ on macOS, for `--terminal ghostty` tabs

## Install

```sh
uv tool install nerv-agents          # or: pipx install nerv-agents
# from source:
uv tool install git+https://github.com/sreekanthb/nerv
```

## Quick start

```sh
cd my-project
nerv init            # choose the members for this project
nerv doctor          # checks CLIs, logins, tmux and the board
nerv up              # logs in where needed, starts the team, relay and dashboard, then shows them
```

In a terminal, `nerv init` lists your saved members or walks you through adding
members individually. For scripts, pass members directly or use the default team.

```sh
nerv init --member lead=claude --member builder=codex --member reviewer=codex
nerv init --no-input   # the default lead/builder/reviewer team
```

The ids `lead`, `builder` and `reviewer` come with starter role files. With
`--member`, any other id gets a blank role for you to fill in.

**A team of equals.** nerv has no built-in hierarchy. Roles are only the text in
`.nerv/roles/`. For peers that all architect, build and review whatever they are
assigned, use neutral ids and give each the same role:

```sh
nerv init --member claude=claude --member codex-a=codex --member codex-b=codex
```

Then assign work with `--to <member>`, `--to any` (first free member claims it) or
`--to codex-a,claude` (either one).

### Logins

Members use your own subscription logins: ChatGPT for Codex, and Claude.ai or the
Anthropic Console for Claude Code. `nerv up` checks every account before starting
anything. If an account is logged out, it starts that CLI's own login flow
(`codex login` or `claude auth login`) in your terminal, one account after another.
Members that share an account log in once. A member whose login you skip or that
fails is left stopped, and the rest of the team starts.

```sh
nerv login --check   # show who is logged in
nerv login           # log in every logged-out account now
nerv login codex-b   # just one member's account
nerv up --no-login   # skip the check
```

nerv never sees or stores credentials; each CLI keeps its own. Without a terminal
(for example in scripts), nothing is prompted and logged-out members are reported
and skipped. OpenCode logins are per provider and are not checked.

**Several Codex accounts.** Give each member its own `codex_home`. Each folder holds
a separate login, so two Codex members can run on two subscriptions:

```toml
[members.codex-a]
runtime = "codex"
codex_home = "~/.codex"

[members.codex-b]
runtime = "codex"
codex_home = "~/.codex-2"   # nerv up asks you to log in here the first time
```

`nerv up` opens the team in the terminal you ran it from, as a tmux client with a
window per member plus `relay` and `dashboard` (`Ctrl-b w` to switch, `Ctrl-b d` to
detach). Detaching never stops an agent; `nerv attach` brings the view back.
`Ctrl-b Q` stops the team safely: it asks to confirm, then runs `nerv down` in the
background, so members finish and hand off before the console closes. The key only
acts in nerv's own session and never replaces a `Q` binding you already have.

On macOS, `--terminal ghostty` (or `NERV_TERMINAL=ghostty`) opens one Ghostty window
with a tab per member instead, with tmux kept out of sight: no status bar, no
`Ctrl-b` prefix, mouse scrolling, and tab titles that follow the member names.
Closing a tab never stops an agent, and `nerv down` closes the tabs. The dashboard runs at <http://127.0.0.1:8765>, with Team,
Tasks, Chat and a read-only Explorer that renders the project's Markdown and HTML
files as static pages.

To open the dashboard on another device on your network, start the team with
`nerv up --lan`, or run `nerv refresh --lan` for a running team. On the other
device, open `http://<LAN-IP>:8765` using the host computer's private IPv4
address and your dashboard port. Get the browser login from
<http://127.0.0.1:8765/lan> on the host computer. Signed-in devices can read
the board, chats and visible project files, and send chat as the user. Use a
trusted network because the connection uses plain HTTP. The console remembers
the LAN setting for the project. One login works for every nerv project on the
computer, and only the port differs between projects. The password is created on
first use, kept in `~/.nerv/lan-password` (readable only by you) and stays the same
across restarts. Run `nerv refresh --new-password` to replace it, which takes
effect in every running dashboard at once. Run `nerv refresh --no-lan` to return
to localhost.

The dashboard is installable as an app. On an iPhone or iPad, open it in Safari,
tap Share, then Add to Home Screen. It opens full screen with its own icon. In
Chrome or Edge, use Install app in the address bar. A home-screen app keeps its
own sign-in, so enter the LAN password there once.
The app needs the dashboard to be running and reachable, and it does not work
offline.

To reach the dashboard away from home, keep it private with
[Tailscale](https://tailscale.com) rather than opening a port on your router.
Install Tailscale on the host computer and the phone and sign both in to the same
account. Then start the team with `nerv up --lan` and open
`http://<tailscale-IP>:8765` on the phone. `tailscale ip -4` on the host prints the
address. Only devices in your tailnet can connect, the traffic is encrypted end
to end, and the LAN password still applies. Do not use `tailscale serve` or
`tailscale funnel`: they reach the dashboard through localhost, where it asks for
no password.

The Team page and `nerv status` show how full each member's context is. A member
at 150,000 tokens or more is flagged, because every step re-sends the whole
context and drains usage limits quickly. Run `/compact` in that session, or start
a fresh one: close its window, run `nerv sessions forget <member>`, then `nerv up`.
The member picks its work back up from the board. Context size is read from the
Codex and Claude Code session logs; OpenCode members show none.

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

If local cleanup fails, `nerv down` exits with an error and keeps the shutdown
paused. Inspect the reported services and retry `nerv down`; it reuses the same
request and its safe or forced mode. `nerv up` stays blocked until cleanup succeeds.
Use `nerv down --status` to inspect the saved shutdown state.

Re-running `nerv up` resumes the same sessions, so the agents keep their context.
Members that are already running are asked for a fresh status report instead of
being restarted. With `--terminal ghostty`, tabs that are already open are reused.
`nerv up` refuses to start while a shutdown is
still in progress; finish it with `nerv down`, or cancel it with `nerv down --cancel`.

### Sessions

nerv creates each member's session the first time and resumes it after that. To
bring in a conversation that already exists:

```sh
nerv sessions                                   # who is bound to which session
nerv sessions attach builder 019a…-uuid         # a Codex thread (same account and directory)
nerv sessions attach lead 3f2c…-uuid            # a Claude Code session id
nerv sessions attach org ses_…                  # an OpenCode session
nerv sessions forget builder                    # next `nerv up` starts a new conversation
```

Close the member's running console window before attaching or forgetting its session.

If a bound session cannot be found, for example because it was deleted, the
member's `codex_home` changed, or its `cwd` moved, `nerv up` does not start that
member. It names the cause and these two commands instead of starting a new
conversation in its place.

### Maintenance

```sh
nerv refresh --check   # what would be restarted
nerv refresh           # restart only the relay and dashboard (e.g. after upgrading nerv)
```

`refresh` never touches agent windows, session bindings or delivery stops, and it is
refused during a shutdown. Stopped delivery resumes only with an explicit `nerv up`
or `nerv delivery <member> --resume`.

### Try the dashboard without agents

`examples/demo` is a small fictional project (pocket-notes, with a team of Nova,
Atlas and Iris) for testing, screenshots and recordings. It starts no agents:

```sh
examples/demo/demo.sh            # reseed the board, run a relay and the dashboard
                                 # on http://127.0.0.1:8766 (Ctrl-C stops both)
examples/demo/demo.sh --no-reset # keep the board as you left it
```

The seed replays an afternoon of work: tasks in every status, subtasks and
dependencies, handoffs and reviews, chats, and member statuses.

## How it works

**Members** are declared in `.nerv/nerv.toml`. Each member has its own session,
identity and role file. nerv creates the sessions itself. You never copy session
IDs around:

| Runtime | Session | Wake-up | Interrupt |
| --- | --- | --- | --- |
| Codex | A thread created via the app-server daemon (`thread/start`), shown with `codex resume --remote` | `codex queue` (waits behind a running turn) | `turn/interrupt` over the daemon socket |
| Claude Code | `claude --session-id` in its tmux window | Typed into the pane only when the session is idle. While it is busy, prompts are held and the Stop hook hands them over, with unread items, before the turn ends | `Escape` |
| OpenCode | `opencode --session` on the background service | `POST /api/session/{id}/prompt` | `/interrupt` |

**Messages** come in two kinds:

- *Requests* (`message`, `task`, `question`, `handoff`, `blocker`, `review`) stay
  pending until the recipient runs `nerv ack <id>`.
- *Events* (`ack`, `chat`, `note`) need no reply. The recipient marks them `seen`.

**The relay** watches the board. When a member has pending items, it sends one
short wake-up that says "run `nerv inbox`". The message content stays on the board,
so wake-ups stay small and cheap. The relay then waits for a real read before
trying again.

**Agents** learn the protocol from `.nerv/PROTOCOL.md` and their role file. The
protocol is a work loop:
1. Handle the inbox.
2. Claim the highest-priority authorized task and finish it with evidence.
3. Reread the inbox and tasks after every task.
4. Review one module in your own area when nothing is assigned.

Bigger ideas become `proposed` tasks, which nobody works on until someone sets them
to `ready`. `nerv init` adds a short, delimited block to `AGENTS.md` (Codex and
OpenCode) and makes `CLAUDE.md` import it. Claude hooks are passed with
`claude --settings` when nerv launches a member, so nothing is written to your
repository's `.claude/`.

## Commands

| Who | Command | What it does |
| --- | --- | --- |
| you | `init`, `doctor`, `login`, `up`, `attach`, `down`, `status` | Set up, log in, start, watch and stop the team |
| you | `task add/set/show/archive`, `tasks`, `send`, `chat send` | Direct the work |
| member | `brief` | Everything waiting for me, in one call |
| member | `inbox`, `ack`, `seen`, `send`, `show`, `log` | Messaging |
| member | `tasks --ready/--mine`, `task claim/set/done` | Work on tasks |
| member | `report busy --task T-3 --note "..."` | Status for the dashboard |
| member | `chat read`, `chat reply` | Talk with the user |
| member | `ready <shutdown-id>` | Confirm a safe shutdown |
| ops | `sessions`, `refresh`, `delivery`, `relay`, `serve`, `mcp`, `backup`, `usage` | Sessions, maintenance and internals |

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
codex_home = "~/.codex-work"  # separate Codex account (its own login)
cwd = "../app.worktrees/builder"  # its own working directory; default: the project root
env = { RUST_LOG = "info" }

[members.org]
runtime = "opencode"
cwd = "../organization"     # a member that works in another repository entirely

[groups]                    # `nerv send --to product`, plus a dashboard conversation each
product = ["lead", "builder"]

[delivery]
max_attempts = 2            # wake-ups per notification
receipt_timeout = 60        # seconds before a wake-up may be retried
ack_delay = 300             # seconds an unread ack waits before it wakes anyone
note_delay = 120            # the same for a note; requests and chats wake at once
```

A member with a `cwd` outside the project still uses this project's board. nerv
passes `--root` in its prompts and gives its Codex or Claude sandbox write access to
`.nerv/state/`. Each `cwd` must exist before `nerv up`. For example, create a git
worktree per member with `git worktree add ../app.worktrees/builder -b builder`.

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

nerv is a local, single-user tool. The board is a file in your project and nerv
stores no credentials. The dashboard defaults to loopback. LAN mode also accepts
password-authenticated connections over private, link-local or Tailscale IPv4 addresses.
Both modes check Host,
Origin and a CSRF header, and refuse requests forwarded by a proxy or tunnel
(they would otherwise count as localhost and skip the login). The Explorer serves project files under a CSP sandbox with
scripts disabled, and never serves `.git`, `.env`, nerv's runtime state or git-ignored
files. **Member identity is a cooperative convention, not an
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
