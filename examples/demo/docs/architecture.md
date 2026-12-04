# Architecture

pocket-notes keeps everything in **one SQLite file**, so syncing a notebook is just
copying a file. See the [README](../README.md) for the folder layout.

## Data model

| Table | Columns | Notes |
|:------|:--------|:------|
| `notes` | `id`, `title`, `body`, `updated_at` | Body is Markdown |
| `tags` | `note_id`, `tag` | Lowercase, unique per note |
| `notes_fts` | `title`, `body` | FTS5 index, kept in sync by triggers |

## Search

Queries go through SQLite's FTS5 with BM25 ranking:

```python
def search(db, text, limit=20):
    return db.execute(
        "SELECT n.* FROM notes_fts f JOIN notes n ON n.id = f.rowid "
        "WHERE notes_fts MATCH ? ORDER BY bm25(notes_fts) LIMIT ?",
        (text, limit)).fetchall()
```

## Decisions

1. **No server.** Sync is the user's job (Dropbox, iCloud, git); the app never opens a socket.
2. **Markdown, not rich text.** Notes stay readable as plain files.
3. **Tags over folders.** A note can live in many places at once.

> Open question for Nova: do we need per-note history, or is the sync tool's
> versioning enough? Tracked as T-7.
