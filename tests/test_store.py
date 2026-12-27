import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from humanrail_mcp.store import InvalidAnswer, InvalidQuestion, Store


def test_first_answer_wins(store):
    q, token = store.create("Refund?", choices=["yes", "no"])
    assert store.answer(token, "yes", answered_by="Sam") is True
    assert store.answer(token, "no") is False
    got = store.get(q.id)
    assert (got.status, got.answer, got.answered_by) == ("answered", "yes", "Sam")


def test_create_returns_the_question_as_stored(store, clock):
    q, _ = store.create(" Ship it? ", "line 1\nline 2", ["yes", "no"], 90)
    assert q == store.get(q.id)
    assert (q.title, q.context, q.choices) == ("Ship it?", "line 1\nline 2", ("yes", "no"))
    assert (q.status, q.created_at, q.expires_at) == ("pending", clock.now, clock.now + 90)


def test_late_answer_is_refused(store, clock):
    q, token = store.create("Deploy?", timeout_seconds=60)
    clock.now += 60
    assert store.answer(token, "yes") is False
    assert (store.get(q.id).status, store.get(q.id).answer) == ("expired", None)


def test_answer_survives_a_later_deadline(store, clock):
    q, token = store.create("Deploy?", timeout_seconds=60)
    store.answer(token, "yes", note="go")
    clock.now += 600
    got = store.get(q.id)
    assert (got.status, got.answer, got.note) == ("answered", "yes", "go")
    assert got.answered_at == clock.now - 600


def test_link_survives_restart(tmp_path, clock):
    path = str(tmp_path / "q.db")
    q, token = Store(path, clock).create("Still here?")
    assert Store(path, clock).by_token(token).id == q.id


def test_token_is_not_stored(tmp_path, clock):
    store = Store(str(tmp_path / "q.db"), clock)
    # An open reader keeps the write-ahead log on disk, so it is searched too.
    reader = sqlite3.connect(tmp_path / "q.db")
    reader.execute("SELECT count(*) FROM questions").fetchone()
    _, token = store.create("Secret link")
    contents = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    reader.close()
    assert b"Secret link" in contents
    assert token.encode() not in contents


def test_database_is_private_to_the_user(tmp_path, clock):
    path = tmp_path / "new" / "dir" / "q.db"
    Store(str(path), clock)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_cancel_stops_answers_but_keeps_an_existing_answer(store):
    q, token = store.create("A?")
    assert store.cancel(q.id).status == "cancelled"
    assert store.answer(token, "yes") is False
    q2, token2 = store.create("B?")
    store.answer(token2, "yes")
    assert store.cancel(q2.id).status == "answered"


def test_cancel_after_the_deadline_stays_expired(store, clock):
    q, _ = store.create("A?", timeout_seconds=10)
    clock.now += 10
    assert store.cancel(q.id).status == "expired"


def test_unknown_ids_and_tokens(store):
    assert store.get("nope") is None
    assert store.by_token("nope") is None
    assert store.cancel("nope") is None
    assert store.answer("nope", "yes") is False


def test_concurrent_answers_have_one_winner(store):
    q, token = store.create("Race?")
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda i: store.answer(token, str(i)), range(8)))
    assert results.count(True) == 1
    assert store.get(q.id).answer == str(results.index(True))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "  "},
        {"title": "x" * 201},
        {"title": "ok", "context": "x" * 20_001},
        {"title": "ok", "choices": ["only"]},
        {"title": "ok", "choices": [str(i) for i in range(11)]},
        {"title": "ok", "choices": ["yes", "yes"]},
        {"title": "ok", "choices": ["yes", " yes "]},
        {"title": "ok", "choices": ["yes", " "]},
        {"title": "ok", "choices": ["yes", "x" * 201]},
        {"title": "ok", "timeout_seconds": 9},
        {"title": "ok", "timeout_seconds": 604_801},
    ],
)
def test_invalid_questions_are_refused(store, kwargs):
    with pytest.raises(InvalidQuestion):
        store.create(**kwargs)


def test_limits_are_inclusive(store):
    choices = [str(i) * 20 for i in range(10)]
    q, _ = store.create("x" * 200, "y" * 20_000, choices, 604_800)
    assert q.status == "pending"
    assert store.create("ok", timeout_seconds=10)[0].status == "pending"


@pytest.mark.parametrize("answer", ["", "  ", "x" * 10_001])
def test_invalid_free_text_answers_are_refused(store, answer):
    q, token = store.create("Why?")
    with pytest.raises(InvalidAnswer):
        store.answer(token, answer)
    assert store.get(q.id).status == "pending"


def test_answer_must_be_one_of_the_choices(store):
    q, token = store.create("Which?", choices=["yes", "no"])
    with pytest.raises(InvalidAnswer):
        store.answer(token, "maybe")
    assert store.get(q.id).status == "pending"


def test_overlong_note_and_name_are_refused(store):
    _, token = store.create("Why?")
    with pytest.raises(InvalidAnswer):
        store.answer(token, "ok", note="x" * 10_001)
    with pytest.raises(InvalidAnswer):
        store.answer(token, "ok", answered_by="x" * 201)


def test_line_breaks_in_titles_and_choices_become_spaces(store):
    # Browsers rewrite line breaks in form values, so such a choice could never match.
    q, token = store.create("Ship\nit?", choices=["yes,\nship", "no"])
    assert (q.title, q.choices) == ("Ship it?", ("yes, ship", "no"))
    assert store.answer(token, "yes, ship") is True


def test_recent_lists_newest_first_with_current_status(store, clock):
    old, _ = store.create("Old?", timeout_seconds=10)
    clock.now += 20
    new, _ = store.create("New?")
    assert [(q.id, q.status) for q in store.recent(10)] == [(new.id, "pending"), (old.id, "expired")]
    assert [q.id for q in store.recent(1)] == [new.id]


@pytest.mark.parametrize("action", ["answer", "cancel"])
def test_deadline_passing_during_a_lock_wait_still_counts(store, clock, tmp_path, action):
    q, token = store.create("Q?", timeout_seconds=10)
    other = sqlite3.connect(tmp_path / "q.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with ThreadPoolExecutor(1) as pool:
        if action == "answer":
            waiting = pool.submit(store.answer, token, "yes")
        else:
            waiting = pool.submit(store.cancel, q.id)
        time.sleep(0.3)  # long enough for the call to reach the locked database
        blocked = not waiting.done()
        clock.now += 11
        other.close()  # releases the lock
        waiting.result(timeout=5)
    assert blocked
    assert (store.get(q.id).status, store.get(q.id).answer) == ("expired", None)


def test_invalid_answer_to_a_closed_question_is_just_refused(store):
    q, token = store.create("Q?", choices=["yes", "no"])
    store.cancel(q.id)
    assert store.answer(token, "maybe") is False


def test_existing_readable_database_becomes_private(tmp_path, clock):
    path = tmp_path / "q.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    Store(str(path), clock)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
