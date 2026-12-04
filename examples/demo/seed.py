"""Fill the demo board with a realistic afternoon of work, for testing the
dashboard and taking screenshots or recordings. Starts no agents.

Run it through ./demo.sh, or directly with the Python that has nerv installed:
    python seed.py            # reset this demo's board and seed it
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sys

from nerv import board, chat, store, tasks
from nerv import project as projects
from nerv.relay import status as relay_status

ROOT = Path(__file__).resolve().parent
START = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=205)  # ends ~4 min ago
clock = [START]


def at(minutes):
    """Move the fake clock to ``minutes`` after the start of the afternoon."""
    clock[0] = START + timedelta(minutes=minutes)


def reset():
    state = ROOT / '.nerv' / 'state'
    if not (ROOT / '.nerv' / 'nerv.toml').is_file() or ROOT.name != 'demo':
        sys.exit('Refusing to reset: this script only resets the demo project it lives in.')
    project = projects.load(ROOT)
    if relay_status(project)['running']:
        sys.exit('A relay is running for the demo; stop it (Ctrl-C in demo.sh) before reseeding.')
    shutil.rmtree(state, ignore_errors=True)
    store.initialize(project)
    return project


def read_all(project, member):
    """The member has read and acknowledged everything addressed to it so far."""
    for item in board.inbox(project, member):
        board.ack(project, member, item['id'])
    chat.read(project, member)


def seed(p):
    t = tasks.set_task
    at(0)
    chat.send(p, 'user', ['nova', 'atlas', 'iris'],
              "Afternoon! Goal for today: ship pocket-notes 0.3 (search, tags, HTML export). "
              "Nova, can you split it up?")
    at(4)
    t(p, 'user', title='Plan the 0.3 release', assignee='nova', priority=1,
      next_action='Split 0.3 into tasks, assign owners and set the order.')
    tasks.claim(p, 'nova', 'T-1')
    read_all(p, 'nova')
    at(9)
    t(p, 'nova', title='Full-text search with FTS5', assignee='atlas', priority=1, parent='T-1',
      next_action='Add an FTS5 index over title and body, ranked with bm25. Keep it in sync with triggers.')
    t(p, 'nova', title='Tag filters in search', assignee='atlas', priority=2, parent='T-1',
      depends_on=['T-2'], next_action='`search --tag errands` narrows results to one tag.')
    t(p, 'nova', title='Store tests to 90% coverage', assignee='iris', priority=2, parent='T-1',
      next_action='Cover add, search and tag filters; report coverage in the release report.')
    t(p, 'nova', title='HTML export of a notebook', assignee='atlas', priority=2, parent='T-1',
      depends_on=['T-3'], next_action='Static HTML, no scripts. Sample goes in docs/release-report.html.')
    chat.send(p, 'nova', ['user'], 'Split into T-2..T-5 under T-1. Atlas builds search, tags and '
              'export in that order; Iris owns tests and reviews each change.')
    t(p, 'nova', 'T-1', status_value='done', next_action='Plan agreed: T-2 → T-3 → T-5, tests in T-4.')
    at(14)
    read_all(p, 'atlas')
    read_all(p, 'iris')
    tasks.claim(p, 'atlas', 'T-2')
    tasks.claim(p, 'iris', 'T-4')
    at(52)
    t(p, 'atlas', 'T-2', status_value='review', next_action='FTS5 index + bm25 ranking in store.py (commit 3f9c2e1).')
    board.send(p, 'atlas', ['iris'], 'T-2 is ready for review: FTS5 index with triggers, bm25 ranking. '
               'Tests in tests/test_store.py.', kind='handoff', task='T-2')
    at(61)
    read_all(p, 'iris')
    board.send(p, 'iris', ['atlas'], 'Looks good. One nit: lowercase tags on insert so filters match. '
               'Approving once that is in.', kind='review', task='T-2')
    at(66)
    read_all(p, 'atlas')
    chat.send(p, 'atlas', ['iris'], 'Lowercasing tags in add() now, thanks.')
    at(70)
    board.send(p, 'iris', ['atlas'], 'Approved.', kind='review', task='T-2')
    t(p, 'iris', 'T-2', status_value='done', next_action='Approved by Iris; tags lowercased (a81d0c4).')
    read_all(p, 'atlas')
    at(74)
    tasks.claim(p, 'atlas', 'T-3')
    at(103)
    t(p, 'atlas', 'T-3', status_value='review', next_action='`--tag` filter on search (commit 5be7a90).')
    board.send(p, 'atlas', ['iris'], 'T-3 ready: tag filter is a subquery on tags, covered by a test.',
               kind='handoff', task='T-3')
    at(115)
    read_all(p, 'iris')
    t(p, 'iris', 'T-3', status_value='done', next_action='Reviewed and approved by Iris.')
    read_all(p, 'atlas')
    at(119)
    tasks.claim(p, 'atlas', 'T-5')
    chat.send(p, 'user', ['atlas'], 'For the export, keep it plain HTML. No JavaScript at all, please.')
    at(123)
    read_all(p, 'atlas')
    chat.send(p, 'atlas', ['user'], 'Will do: one static page per notebook, inline CSS, no scripts.')
    at(131)
    t(p, 'nova', title='Release notes for 0.3', assignee='nova', priority=2, parent='T-1',
      depends_on=['T-5'], next_action='Summarize search, tags and export for the changelog.')
    t(p, 'iris', title='Per-note history?', assignee='any', priority=3, status_value='proposed',
      next_action='Proposal: keep the last 10 versions of each note. Or rely on the sync tool?')
    t(p, 'nova', title='Sync conflict handling', assignee='atlas', priority=1, depends_on=['T-5'],
      next_action='When two devices edit one note, keep both and flag the conflict.')
    read_all(p, 'nova')
    read_all(p, 'atlas')
    at(170)
    t(p, 'atlas', 'T-5', status_value='review',
      next_action='Export done (commit c41f7d2); sample at docs/release-report.html. Waiting on Iris.')
    board.send(p, 'atlas', ['iris'], 'T-5 ready for review: `export --html` writes one static page. '
               'Sample report is in docs/release-report.html.', kind='handoff', task='T-5')
    at(176)
    read_all(p, 'iris')
    chat.send(p, 'iris', ['atlas'], 'Starting on the export review now.')
    board.report(p, 'iris', 'busy', task='T-5', note='reviewing the HTML export')
    at(182)
    board.report(p, 'atlas', 'blocked', task='T-8', note='sync conflicts wait on T-5 review')
    board.send(p, 'atlas', ['nova'], 'T-8 is blocked until T-5 is approved. Should I pick up something '
               'else meanwhile?', kind='question', task='T-8')
    at(188)
    read_all(p, 'nova')
    chat.send(p, 'nova', ['atlas'], 'Wait for the review; I will take release notes meanwhile.')
    board.report(p, 'nova', 'busy', task='T-6', note='drafting release notes')
    at(196)
    t(p, 'iris', 'T-4', next_action='Coverage at 94% for store.py; 42 tests passing.')
    chat.send(p, 'user', ['nova', 'atlas', 'iris'],
              'Nice progress, everyone. Let me know when 0.3 is ready to tag.')
    at(201)
    read_all(p, 'nova')
    chat.send(p, 'nova', ['user'], 'Will do. Export is in review; release notes are next.')


def main():
    project = reset()
    real_now = store.now
    store.now = lambda: clock[0].isoformat(timespec='seconds')
    try:
        seed(project)
    finally:
        store.now = real_now
    counts = {}
    for task in tasks.list_tasks(project):
        counts[task['status']] = counts.get(task['status'], 0) + 1
    print('Seeded pocket-notes:', ', '.join(f'{v} {k.replace("_", " ")}' for k, v in sorted(counts.items())))


if __name__ == '__main__':
    main()
