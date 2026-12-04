<p align="center"><img src="docs/assets/logo.svg" alt="pocket-notes" width="300"></p>

<h3 align="center">A tiny notes app, built by a team of three agents.</h3>

> **This is nerv's demo project.** The app is fictional; it exists so the dashboard
> has something to show. Run `./demo.sh` from this folder to fill the board with a
> realistic afternoon of work and open the dashboard. Nothing here starts a real agent.

## What pocket-notes does

- Write notes in Markdown, tag them, and find them again with full-text search
- Sync across devices through a single SQLite file
- Export a notebook as a static HTML page ([sample report](docs/release-report.html))

## Layout

| Path | What lives there |
|:-----|:-----------------|
| `src/pocket_notes/` | The app: storage, search and the CLI |
| `tests/` | Unit tests for the store |
| `docs/` | [Architecture](docs/architecture.md) and the release report |

## Running it

```sh
python -m pocket_notes add "Buy oat milk" --tag errands
python -m pocket_notes search milk
```

## Team

- [x] **Nova** (Claude Code) leads, plans and splits the work
- [x] **Atlas** (Codex) builds features
- [ ] **Iris** (Codex) reviews every change before it is marked done
