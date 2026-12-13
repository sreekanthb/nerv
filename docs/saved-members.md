# Reuse members across projects

Create the directory with `mkdir -p ~/.nerv`, then save one `[members.<id>]`
table per agent in `~/.nerv/config.toml`. Two members can use the same runtime.
For example, these Codex members each have their own account folder.

```toml
[members.ada]
runtime = "claude"
template = "lead"

[members.codex-work]
runtime = "codex"
codex_home = "~/.codex-work"
template = "builder"

[members.codex-review]
runtime = "codex"
codex_home = "~/.codex-review"
template = "reviewer"
```

## Choose a project team

Run `nerv init` in a terminal in the new project directory. After you enter
the project name, the example above gives you three choices in file order.

```text
1. ada (claude)
2. codex-work (codex, ~/.codex-work)
3. codex-review (codex, ~/.codex-review)
```

Enter `1,3` or `ada,codex-review` to select Ada and the reviewer. Press Enter
to select everyone. Review the summary and confirm to create the project.
nerv copies the selected settings into `.nerv/nerv.toml` and creates a role file
for each selected member. Edit those project files to change an existing team.
Edits to the home roster apply the next time you initialize a new project.

## Member settings

| Field | Meaning |
| --- | --- |
| `runtime` | Required. One of `claude`, `codex`, or `opencode`. |
| `name` | Display name. Defaults to a title-cased version of the member ID. |
| `template` | Starter role. Choose `peer`, `lead`, `builder`, `reviewer`, or `blank`. Defaults to the member ID if it matches a template, otherwise `peer`. |
| `codex_home` | Codex account folder, for example `"~/.codex-work"`. Applies to Codex members. |
| `cwd` | Working directory. Defaults to the project root. Relative paths resolve from that root. |
| `args` | Extra CLI arguments as a list of strings, for example `["--model", "opus"]`. |
| `env` | Environment variables copied into the project config, for example `{ RUST_LOG = "info" }`. Both keys and values are strings. |

If the home roster is missing or empty, interactive setup asks for each member
individually. For scripted setup, `nerv init --member ada=claude` sets the team
explicitly and `nerv init --no-input` creates the default lead, builder, and
reviewer team.
