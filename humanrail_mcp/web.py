"""The page a person opens from the link. Plain HTML, no JavaScript."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from humanrail_mcp.store import MAX_ANSWER, MAX_NAME, InvalidAnswer, Question, Store

Handler = Callable[[Request], Awaitable[Response]]

# Fits the longest answer and note the store accepts, once URL-encoded.
MAX_FORM_BYTES = 256 * 1024

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
}

_STYLE = """
:root { color-scheme: light dark;
  --bg: #f3f5f6; --card: #fff; --ink: #17212b; --soft: #55626e; --line: #7f8c96;
  --act: #14532d; --act-ink: #fff; --open: #b45309; --done: #15803d; --shut: #6b7680; --bad: #b42318; }
@media (prefers-color-scheme: dark) { :root {
  --bg: #11171c; --card: #1a2229; --ink: #e8edf0; --soft: #a3b0ba; --line: #74838e;
  --act: #86efac; --act-ink: #0b2414; --open: #fbbf24; --done: #4ade80; --shut: #94a1ab; --bad: #fda29b; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 1rem/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 40rem; margin: 0 auto; padding: 1.25rem 1rem 3rem; }
article { background: var(--card); border-left: 6px solid var(--rail); padding: 1.25rem; }
.open { --rail: var(--open); } .answered { --rail: var(--done); } .shut { --rail: var(--shut); }
h1 { font-size: 1.5rem; line-height: 1.25; margin: 0 0 .5rem; overflow-wrap: anywhere; text-wrap: balance; }
.state { color: var(--rail); font-weight: 600; margin: 0 0 .25rem; }
.soft { color: var(--soft); margin: 0; }
.text { white-space: pre-wrap; overflow-wrap: anywhere; margin: 1rem 0 0; }
.error { color: var(--bad); font-weight: 600; margin: 1rem 0 0; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
legend, .field { display: block; font-weight: 600; margin: 0 0 .4rem; padding: 1.25rem 0 0; }
.field span { color: var(--soft); font-weight: 400; }
.choice { display: flex; gap: .75rem; align-items: center; min-height: 3rem; padding: .6rem .8rem;
  border: 1px solid var(--line); margin-bottom: .5rem; cursor: pointer; overflow-wrap: anywhere; }
.choice span { min-width: 0; }
.choice:has(:checked) { border-color: var(--act); box-shadow: inset 0 0 0 1px var(--act); }
input[type=radio] { width: 1.2rem; height: 1.2rem; flex: none; margin: 0; accent-color: var(--act); }
textarea, input[type=text] { width: 100%; font: inherit; color: inherit; background: var(--bg);
  border: 1px solid var(--line); padding: .6rem .7rem; }
button { width: 100%; min-height: 3rem; margin-top: 1.5rem; border: 0; cursor: pointer;
  font: inherit; font-weight: 600; background: var(--act); color: var(--act-ink); }
:focus-visible, .choice:focus-within { outline: 3px solid var(--open); outline-offset: 2px; }
.choice :focus-visible { outline: none; }
dl { margin: 1rem 0 0; } dt { color: var(--soft); } dd { margin: 0 0 .75rem; white-space: pre-wrap;
  overflow-wrap: anywhere; }
"""


def handlers(store: Store) -> tuple[Handler, Handler]:
    """The GET and POST handlers for /q/{token}."""

    def page(question: Question, status_code: int = 200, **details: Any) -> Response:
        return _question_page(question, store.seconds_left(question), status_code, **details)

    async def show(request: Request) -> Response:
        question = store.by_token(request.path_params["token"])
        if question is None:
            return _not_found()
        return page(question)

    async def submit(request: Request) -> Response:
        token = request.path_params["token"]
        question = store.by_token(token)
        if question is None:
            return _not_found()
        form = await _read_form(request)
        if form is None:
            return page(question, 413, error="That answer is too long. Shorten it.")
        try:
            accepted = store.answer(token, form["answer"], form["note"], form["answered_by"])
        except InvalidAnswer as error:
            return page(question, 400, error=str(error), form=form)
        question = store.by_token(token)
        if question is None:
            return _not_found()
        if accepted:
            return page(question, just_answered=True)
        return page(question, 409, form=form)

    return show, submit


async def _read_form(request: Request) -> dict[str, str] | None:
    """The submitted fields, or None if the body is too large to be a real answer.

    Anything that is not a well-formed form reads as empty, which is never an answer.
    """
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    fields: dict[str, list[str]] = {}
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/x-www-form-urlencoded":
        try:
            fields = parse_qs(body.decode("ascii"), errors="strict", max_num_fields=10)
        except ValueError:
            pass
    return {name: fields.get(name, [""])[0] for name in ("answer", "note", "answered_by")}


def _not_found() -> Response:
    body = (
        '<article class="shut"><h1>This link does not match a question</h1>'
        '<p class="soft">Check that you copied the whole link.</p></article>'
    )
    return _page("Question not found", body, 404)


def _question_page(
    question: Question,
    seconds_left: float,
    status_code: int,
    *,
    error: str = "",
    form: dict[str, str] | None = None,
    just_answered: bool = False,
) -> Response:
    title = escape(question.title)
    context = f'<p class="text">{escape(question.context)}</p>' if question.context else ""
    if question.status == "pending":
        body = (
            f'<article class="open"><p class="state">Waiting for your answer</p><h1>{title}</h1>'
            f'<p class="soft">{_time_left(seconds_left)} (until {_when(question.expires_at)})</p>{context}'
            f"{_form(question, error, form or {})}</article>"
        )
    elif question.status == "answered":
        state = "Your answer was saved" if just_answered else "Already answered"
        body = (
            f'<article class="answered"><p class="state">{state}</p><h1>{title}</h1>'
            f"{_answer(question)}{_unsent(form)}</article>"
        )
    else:
        reason = (
            "This question expired before it was answered"
            if question.status == "expired"
            else "The agent cancelled this question"
        )
        body = (
            f'<article class="shut"><p class="state">{reason}</p><h1>{title}</h1>'
            f'<p class="soft">It can no longer be answered.</p>{_unsent(form)}</article>'
        )
    return _page(question.title, body, status_code)


def _form(question: Question, error: str, typed: dict[str, str]) -> str:
    answer = typed.get("answer", "")
    if question.choices:
        options = "".join(
            f'<label class="choice"><input type="radio" name="answer" value="{escape(choice)}"'
            f"{' checked' if choice == answer else ''} required><span>{escape(choice)}</span></label>"
            for choice in question.choices
        )
        fields = (
            f"<fieldset><legend>Your answer</legend>{options}</fieldset>"
            '<label class="field" for="note">Note <span>(optional)</span></label>'
            f'<textarea id="note" name="note" rows="3" maxlength="{MAX_ANSWER}">\n{escape(typed.get("note", ""))}</textarea>'
        )
    else:
        fields = (
            '<label class="field" for="answer">Your answer</label>'
            f'<textarea id="answer" name="answer" rows="6" maxlength="{MAX_ANSWER}" required>\n{escape(answer)}</textarea>'
        )
    problem = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    return (
        f'<form method="post">{problem}{fields}'
        '<label class="field" for="answered_by">Your name <span>(optional)</span></label>'
        '<input type="text" id="answered_by" name="answered_by" autocomplete="name"'
        f' maxlength="{MAX_NAME}" value="{escape(typed.get("answered_by", ""))}">'
        "<button>Send answer</button></form>"
    )


def _answer(question: Question) -> str:
    rows = [("Answer", question.answer), ("Note", question.note), ("From", question.answered_by)]
    if question.answered_at is not None:
        rows.append(("Saved", _when(question.answered_at)))
    items = "".join(f"<dt>{label}</dt><dd>{escape(value)}</dd>" for label, value in rows if value)
    return f"<dl>{items}</dl>"


def _unsent(form: dict[str, str] | None) -> str:
    """What someone typed into a question that had already closed, so they can copy it."""
    typed = "\n\n".join(form[name] for name in ("answer", "note") if form[name]) if form else ""
    if not typed:
        return ""
    return f"<dl><dt>Your reply was not sent. You wrote:</dt><dd>{escape(typed)}</dd></dl>"


def _time_left(seconds: float) -> str:
    for unit, size in (("day", 86_400), ("hour", 3_600), ("minute", 60)):
        if seconds >= size:
            count = int(seconds // size)
            return f"About {count} {unit}{'' if count == 1 else 's'} left"
    return "Less than a minute left"


def _when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%d %b %Y, %H:%M UTC")


def _page(title: str, body: str, status_code: int) -> Response:
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex">'
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>",
        status_code=status_code,
        headers=_HEADERS,
    )
