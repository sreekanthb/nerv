"""One SQLite file holds every note, its tags and a full-text index."""
import sqlite3

SCHEMA = '''
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS tags (note_id INTEGER REFERENCES notes(id), tag TEXT NOT NULL,
  PRIMARY KEY (note_id, tag));
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(title, body, content='notes', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
  INSERT INTO notes_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
'''


def open_store(path=':memory:'):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def add(db, title, body='', tags=()):
    note_id = db.execute('INSERT INTO notes(title, body) VALUES (?, ?)', (title, body)).lastrowid
    db.executemany('INSERT OR IGNORE INTO tags VALUES (?, ?)', [(note_id, t.lower()) for t in tags])
    return note_id


def search(db, text, tag=None, limit=20):
    sql = ('SELECT n.* FROM notes_fts f JOIN notes n ON n.id = f.rowid WHERE notes_fts MATCH ?')
    params = [text]
    if tag:
        sql += ' AND n.id IN (SELECT note_id FROM tags WHERE tag = ?)'
        params.append(tag.lower())
    sql += ' ORDER BY bm25(notes_fts) LIMIT ?'
    return db.execute(sql, (*params, limit)).fetchall()
