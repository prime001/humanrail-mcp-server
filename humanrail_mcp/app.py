"""The server: tools for the agent at /mcp, the answer page for people at /q/{token}."""

import asyncio
import hmac
import time
from datetime import UTC, datetime
from typing import Annotated, NotRequired
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from typing_extensions import TypedDict  # pydantic needs this one before Python 3.12

from humanrail_mcp import __version__
from humanrail_mcp.notify import Notifier
from humanrail_mcp.store import InvalidQuestion, Question, Store
from humanrail_mcp.web import handlers

POLL_SECONDS = 0.5

# Kept under the 60 seconds after which many MCP clients give up on a tool call.
WaitSeconds = Annotated[int, Field(ge=0, le=50, description="How long to wait for an answer, 0-50")]

_INSTRUCTIONS = (
    "Ask a person when you need a decision, an approval or a fact only they have. "
    "Only status 'answered' is an answer. 'pending', 'expired' and 'cancelled' never mean yes."
)


class Result(TypedDict):
    question_id: str
    status: str
    answer: str | None
    note: str | None
    answered_by: str | None
    answered_at: str | None
    expires_at: str
    notified: NotRequired[bool]


class Summary(TypedDict):
    question_id: str
    title: str
    status: str
    expires_at: str


class Recent(TypedDict):
    questions: list[Summary]


def build_app(store: Store, notifier: Notifier, public_url: str, token: str = "") -> Starlette:
    """Assemble the server. With a token, only the answer page is open without it."""
    public_url = public_url.rstrip("/")
    server = MCPServer(
        "humanrail", version=__version__, instructions=_INSTRUCTIONS, log_level="WARNING"
    )

    @server.tool()
    async def ask_human(
        title: Annotated[str, Field(description="The question, up to 200 characters")],
        context: Annotated[
            str, Field(description="What the person needs to know to decide. Plain text.")
        ] = "",
        choices: Annotated[
            list[str] | None,
            Field(description="2-10 answers to pick from. Leave out for a text answer."),
        ] = None,
        timeout_seconds: Annotated[
            int, Field(description="Deadline in seconds, from 10 to 604800 (7 days)")
        ] = 3600,
        wait_seconds: WaitSeconds = 25,
    ) -> Result:
        """Ask a person a question and wait briefly for the answer.

        If status is 'pending', do other work or call get_answer with the question_id.
        If this call is interrupted, find the question with recent_questions. Do not
        ask the same question again. 'expired' and 'cancelled' are never an
        approval. answered_by is whatever the person typed; it is not verified. If
        notified is false, a message could not be delivered, so tell the user a
        question is waiting in the terminal running HumanRail.
        """
        try:
            question, link_token = store.create(title, context, choices or (), timeout_seconds)
        except InvalidQuestion as error:
            raise ToolError(str(error)) from None
        give_up_at = time.monotonic() + wait_seconds
        notified = await notifier.send(question.title, f"{public_url}/q/{link_token}")
        result = await wait_for_answer(question.id, give_up_at)
        result["notified"] = notified
        return result

    @server.tool()
    async def get_answer(question_id: str, wait_seconds: WaitSeconds = 0) -> Result:
        """Get the answer to an earlier question, optionally waiting for it.

        Only status 'answered' is an answer. 'expired' and 'cancelled' are never an approval.
        """
        return await wait_for_answer(question_id, time.monotonic() + wait_seconds)

    @server.tool()
    async def cancel_question(question_id: str) -> Result:
        """Cancel a question that no longer needs an answer.

        If it was answered first, the answer is kept and returned.
        """
        return _result(_known(store.cancel(question_id)))

    @server.tool()
    async def recent_questions() -> Recent:
        """List the 20 latest questions, newest first, to find a lost question_id.

        Read answers with get_answer. An old answer is not an approval of anything new.
        """
        return {
            "questions": [
                {
                    "question_id": question.id,
                    "title": question.title,
                    "status": question.status,
                    "expires_at": _iso(question.expires_at),
                }
                for question in store.recent(20)
            ]
        }

    async def wait_for_answer(question_id: str, give_up_at: float) -> Result:
        question = _known(store.get(question_id))
        while (
            question.status == "pending"
            and time.monotonic() < give_up_at
            and not app.state.stopping
        ):
            await asyncio.sleep(POLL_SECONDS)
            question = _known(store.get(question_id))
        return _result(question)

    show, submit = handlers(store)
    server.custom_route("/q/{token}", methods=["GET"])(show)
    server.custom_route("/q/{token}", methods=["POST"])(submit)

    app = server.streamable_http_app(
        # No sessions to lose, so an agent keeps working when this server restarts.
        stateless_http=True,
        transport_security=_known_hosts(public_url),
    )
    # Set when the server is stopping, so that waiting calls return their question_id.
    app.state.stopping = False
    if token:
        app.add_middleware(_RequireToken, token=token)
    return app


class _RequireToken:
    """Refuse every request without the token, except to the answer page."""

    def __init__(self, app: ASGIApp, token: str):
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith("/q/"):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self._expected):
                refusal = JSONResponse(
                    {"error": "Send the header 'Authorization: Bearer <HUMANRAIL_TOKEN>'."},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)


def _known_hosts(public_url: str) -> TransportSecuritySettings:
    """Accept only our own host names, so a web page cannot reach the tools by DNS rebinding."""
    public = urlsplit(public_url)
    hosts = ["127.0.0.1", "localhost", "[::1]"]
    origins = [f"http://{host}:*" for host in hosts] + [f"{public.scheme}://{public.netloc}"]
    name = f"[{public.hostname}]" if ":" in (public.hostname or "") else public.hostname
    if name and name not in hosts:
        hosts.append(name)
    return TransportSecuritySettings(
        allowed_hosts=[pattern for host in hosts for pattern in (host, f"{host}:*")],
        allowed_origins=origins,
    )


def _known(question: Question | None) -> Question:
    if question is None:
        raise ToolError("No question has that question_id.")
    return question


def _result(question: Question) -> Result:
    return {
        "question_id": question.id,
        "status": question.status,
        "answer": question.answer,
        "note": question.note,
        "answered_by": question.answered_by,
        "answered_at": _iso(question.answered_at) if question.answered_at else None,
        "expires_at": _iso(question.expires_at),
    }


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
