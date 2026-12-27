import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from humanrail_mcp.web import handlers

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)


@pytest.fixture
def client(store):
    show, submit = handlers(store)
    app = Starlette(
        routes=[
            Route("/q/{token}", show, methods=["GET"]),
            Route("/q/{token}", submit, methods=["POST"]),
        ]
    )
    return TestClient(app)


def test_get_changes_nothing(client, store):
    q, token = store.create("Approve?", choices=["yes", "no"])
    for _ in range(3):
        assert client.get(f"/q/{token}").status_code == 200
    assert store.get(q.id).status == "pending"


def test_page_shows_the_question_and_its_choices(client, store):
    _, token = store.create("Approve?", "Order 12\nTotal 40", ["yes", "no"])
    body = client.get(f"/q/{token}").text
    assert "Approve?" in body and "Order 12\nTotal 40" in body
    assert body.count('type="radio"') == 2


def test_page_without_choices_has_a_text_box(client, store):
    _, token = store.create("Why?")
    body = client.get(f"/q/{token}").text
    assert 'type="radio"' not in body and '<textarea id="answer" name="answer"' in body


def test_submit_records_the_answer(client, store):
    q, token = store.create("Approve?", choices=["yes", "no"])
    r = client.post(
        f"/q/{token}", data={"answer": "yes", "note": "looks fine", "answered_by": "Sam"}
    )
    assert r.status_code == 200 and "yes" in r.text
    got = store.get(q.id)
    assert (got.status, got.answer, got.note, got.answered_by) == (
        "answered",
        "yes",
        "looks fine",
        "Sam",
    )


def test_content_is_escaped(client, store):
    _, token = store.create(
        "<script>x</script>", context="<img src=x>", choices=["<b>a", 'c" autofocus="']
    )
    body = client.get(f"/q/{token}").text
    assert "<script>x" not in body and "<img src=x" not in body and "<b>a" not in body
    assert 'c" autofocus' not in body


def test_submitted_text_is_escaped(client, store):
    _, token = store.create("Why?")
    bad = client.post(f"/q/{token}", data={"answer": "", "note": "</textarea><i>n"})
    assert bad.status_code == 400 and "<i>n" not in bad.text
    done = client.post(f"/q/{token}", data={"answer": "<i>a", "answered_by": "<i>b"})
    assert done.status_code == 200 and "<i>a" not in done.text and "<i>b" not in done.text


def test_late_submit_says_expired(client, store, clock):
    q, token = store.create("Q", timeout_seconds=10)
    clock.now += 11
    r = client.post(f"/q/{token}", data={"answer": "yes"})
    assert r.status_code == 409 and "expired" in r.text.lower()
    assert store.get(q.id).answer is None


def test_second_submit_shows_the_first_answer(client, store):
    _, token = store.create("Q", choices=["yes", "no"])
    client.post(f"/q/{token}", data={"answer": "yes"})
    r = client.post(f"/q/{token}", data={"answer": "no"})
    assert r.status_code == 409 and "already answered" in r.text.lower()


def test_cancelled_question_cannot_be_answered(client, store):
    q, token = store.create("Q")
    store.cancel(q.id)
    assert "cancelled" in client.get(f"/q/{token}").text.lower()
    assert client.post(f"/q/{token}", data={"answer": "x"}).status_code == 409


def test_closed_question_has_no_form(client, store, clock):
    _, token = store.create("Q", timeout_seconds=10)
    clock.now += 11
    r = client.get(f"/q/{token}")
    assert r.status_code == 200 and "<form" not in r.text


@pytest.mark.parametrize("data", [{}, {"answer": "maybe"}])
def test_invalid_answer_keeps_the_question_open_and_the_typed_text(client, store, data):
    q, token = store.create("Q", choices=["yes", "no"])
    r = client.post(f"/q/{token}", data={**data, "note": "my long note"})
    assert r.status_code == 400 and "my long note" in r.text and "<form" in r.text
    assert store.get(q.id).status == "pending"


def test_file_upload_is_refused(client, store):
    q, token = store.create("Q")
    r = client.post(f"/q/{token}", files={"answer": ("a.txt", b"yes")})
    assert r.status_code == 400
    assert store.get(q.id).status == "pending"


def test_oversized_form_is_refused(client, store):
    q, token = store.create("Q")
    r = client.post(f"/q/{token}", data={"answer": "x" * 300_000})
    assert r.status_code == 413
    assert store.get(q.id).status == "pending"


def test_text_boxes_stop_at_the_length_that_can_be_saved(client, store):
    _, choice = store.create("Q", choices=["yes", "no"])
    _, text = store.create("Q")
    assert 'name="note" rows="3" maxlength="10000"' in client.get(f"/q/{choice}").text
    assert 'name="answer" rows="6" maxlength="10000"' in client.get(f"/q/{text}").text


def test_unknown_link_is_404(client):
    assert client.get("/q/nope").status_code == 404
    assert client.post("/q/nope", data={"answer": "x"}).status_code == 404


def test_every_response_has_safe_headers(client, store):
    _, token = store.create("Q")
    responses = [
        client.get("/q/nope"),
        client.get(f"/q/{token}"),
        client.post(f"/q/{token}", data={}),
        client.post(f"/q/{token}", data={"answer": "x" * 300_000}),
        client.post(f"/q/{token}", data={"answer": "a"}),
        client.post(f"/q/{token}", data={"answer": "b"}),
    ]
    assert [r.status_code for r in responses] == [404, 200, 400, 413, 200, 409]
    for r in responses:
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["content-security-policy"] == CSP


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (10, "less than a minute left"),
        (60, "about 1 minute left"),
        (3540, "about 59 minutes left"),
        (3600, "about 1 hour left"),
        (7200, "about 2 hours left"),
        (604_800, "about 7 days left"),
    ],
)
def test_page_says_how_long_is_left(client, store, seconds, words):
    _, token = store.create("Q", timeout_seconds=seconds)
    assert words in client.get(f"/q/{token}").text.lower()


def test_late_reply_is_shown_back_so_it_can_be_copied(client, store, clock):
    _, token = store.create("Q", timeout_seconds=10)
    clock.now += 11
    r = client.post(f"/q/{token}", data={"answer": "my long <i>reply", "note": "and a note"})
    assert "my long &lt;i&gt;reply" in r.text and "and a note" in r.text
    assert "was not sent" in r.text


def test_success_claims_only_that_the_answer_was_saved(client, store):
    _, token = store.create("Q")
    r = client.post(f"/q/{token}", data={"answer": "ok"})
    assert "Your answer was saved" in r.text and "sent" not in r.text.lower()


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        (b"x&answer=yes&y", "multipart/form-data; boundary=x"),
        (b"answer=yes", "text/plain"),
        (b"answer=%FF", "application/x-www-form-urlencoded"),
    ],
)
def test_anything_but_a_well_formed_form_is_refused(client, store, content, content_type):
    q, token = store.create("Q")
    r = client.post(f"/q/{token}", content=content, headers={"Content-Type": content_type})
    assert r.status_code == 400
    assert store.get(q.id).status == "pending"


def test_other_languages_are_kept_exactly(client, store):
    q, token = store.create("Q")
    client.post(f"/q/{token}", data={"answer": "Sí, 承認 ✅"})
    assert store.get(q.id).answer == "Sí, 承認 ✅"
