from pocket_notes.store import add, open_store, search


def test_search_finds_notes_by_body_and_tag():
    db = open_store()
    add(db, 'Groceries', 'Buy oat milk', tags=['errands'])
    add(db, 'Ideas', 'A milk-free cake')
    assert [r['title'] for r in search(db, 'milk', tag='errands')] == ['Groceries']
