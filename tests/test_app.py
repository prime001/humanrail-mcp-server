import asyncio
import io
import json
import re
import socket
import threading
import time

import httpx
import mcp
import pytest
import uvicorn
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from humanrail_mcp.app import build_app
from humanrail_mcp.notify import Notifier
from humanrail_mcp.store import Store

TOKEN = "a-long-enough-test-token"


class Server:
    """A real HTTP server on a free port, with the app under test."""

    def __init__(
        self, tmp_path, token="", public_url="", webhook_status=None, webhook_delay=0, clock=time.time
    ):
        self.store = Store(str(tmp_path / "q.db"), clock)
        self.out = io.StringIO()

        async def network(request):
            await asyncio.sleep(webhook_delay)
            return httpx.Response(webhook_status or 200)

        notifier = Notifier(
            webhook_url="https://chat.example/hook" if webhook_status else "",
            out=self.out,
            transport=httpx.MockTransport(network),
        )
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.app = build_app(self.store, notifier, public_url or self.url, token)
        config = uvicorn.Config(self.app, log_level="error", timeout_graceful_shutdown=2)
        self.uvicorn = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.uvicorn.run, args=([self.socket],), daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.uvicorn.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)

    def close(self):
        self.uvicorn.should_exit = True
        self.thread.join(5)
        assert not self.thread.is_alive(), "server did not stop"

    def link(self):
        """The link a person would read in the terminal."""
        deadline = time.time() + 5
        while time.time() < deadline:
            if found := re.search(r"https?://\S+/q/\S+", self.out.getvalue()):
                return found.group()
            time.sleep(0.02)
        raise AssertionError("no link was printed")

    def call(self, tool, **arguments):
        async def run():
            async with asyncio.timeout(20), mcp.Client(f"{self.url}/mcp") as client:
                return await client.call_tool(tool, arguments)

        return asyncio.run(run())


@pytest.fixture
def start(tmp_path):
    servers = []

    def _start(**kwargs):
        servers.append(Server(tmp_path, **kwargs))
        return servers[-1]

    yield _start
    for server in servers:
        server.close()


def result(response):
    assert not response.is_error, response.content
    return json.loads(response.content[0].text)


def error(response):
    assert response.is_error
    return response.content[0].text


def test_answer_given_during_the_wait_is_returned(start):
    server = start()

    def person():
        httpx.post(server.link(), data={"answer": "yes", "note": "go", "answered_by": "Sam"})

    thread = threading.Thread(target=person)
    thread.start()
    got = result(server.call("ask_human", title="Refund?", choices=["yes", "no"], wait_seconds=10))
    thread.join()
    assert (got["status"], got["answer"], got["note"], got["answered_by"]) == (
        "answered",
        "yes",
        "go",
        "Sam",
    )
    assert got["notified"] is True and got["answered_at"].endswith("+00:00")


def test_unanswered_question_is_pending_then_collected_later(start):
    server = start()
    asked = result(server.call("ask_human", title="Refund?", wait_seconds=0))
    assert (asked["status"], asked["answer"]) == ("pending", None)
    httpx.post(server.link(), data={"answer": "sure"})
    got = result(server.call("get_answer", question_id=asked["question_id"]))
    assert (got["status"], got["answer"]) == ("answered", "sure")


def test_passed_deadline_is_expired_without_an_answer(start, clock):
    server = start(clock=clock)
    question, token = server.store.create("Old?", timeout_seconds=10)
    clock.now += 10
    httpx.post(f"{server.url}/q/{token}", data={"answer": "too late"})
    got = result(server.call("get_answer", question_id=question.id))
    assert (got["status"], got["answer"]) == ("expired", None)


def test_cancelled_question(start):
    server = start()
    asked = result(server.call("ask_human", title="Q?", wait_seconds=0))
    got = result(server.call("cancel_question", question_id=asked["question_id"]))
    assert got["status"] == "cancelled"
    assert httpx.post(server.link(), data={"answer": "x"}).status_code == 409


def test_agent_never_sees_the_link(start):
    server = start()
    asked = server.call("ask_human", title="Q?", wait_seconds=0)
    question_id = result(asked)["question_id"]
    secret = server.link().rsplit("/", 1)[1]
    everything = [
        asked,
        server.call("get_answer", question_id=question_id),
        server.call("cancel_question", question_id=question_id),
        server.call("ask_human", title="", wait_seconds=0),
        server.call("recent_questions"),
    ]
    assert not any(secret in str(r) or "/q/" in str(r) for r in everything)


def test_failed_webhook_is_reported_and_the_question_still_works(start):
    server = start(webhook_status=500)
    asked = result(server.call("ask_human", title="Q?", wait_seconds=0))
    assert (asked["notified"], asked["status"]) == (False, "pending")
    assert httpx.post(server.link(), data={"answer": "ok"}).status_code == 200


def test_a_slow_webhook_counts_towards_the_wait(start):
    server = start(webhook_status=200, webhook_delay=2)
    began = time.monotonic()
    assert result(server.call("ask_human", title="Q?", wait_seconds=2))["status"] == "pending"
    assert time.monotonic() - began < 3.5


def test_mistakes_get_readable_errors(start):
    server = start()
    assert "title must not be blank" in error(server.call("ask_human", title=" "))
    assert "2 to 10 choices" in error(server.call("ask_human", title="Q", choices=["a"]))
    assert "No question" in error(server.call("get_answer", question_id="nope"))
    assert "No question" in error(server.call("cancel_question", question_id="nope"))
    assert "wait_seconds" in error(server.call("ask_human", title="Q", wait_seconds=51))
    assert server.out.getvalue() == ""


def test_token_guards_everything_except_the_answer_page(start):
    server = start(token=TOKEN)
    _, link_token = server.store.create("Q?")
    assert httpx.get(f"{server.url}/q/{link_token}").status_code == 200
    for path in ("/mcp", "/mcp/", "/", "/anything", "//mcp", "/q/../mcp", "/q"):
        assert httpx.post(server.url + path, json={}).status_code in (401, 404), path
    for path in ("/mcp", "/mcp/"):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
            r = httpx.post(server.url + path, json={}, headers=headers)
            assert r.status_code == 401


def test_agent_with_the_token_can_ask(start):
    server = start(token=TOKEN)

    async def run():
        http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {TOKEN}"})
        transport = streamable_http_client(f"{server.url}/mcp", http_client=http_client)
        async with mcp.Client(transport) as client:
            return await client.call_tool("ask_human", {"title": "Q?", "wait_seconds": 0})

    assert result(asyncio.run(run()))["status"] == "pending"


@pytest.mark.parametrize(
    ("host", "refused"),
    [
        ("evil.example", True),
        ("evil.example:8100", True),
        ("localhost:8100", False),
        ("127.0.0.1:8100", False),
        ("[::1]:8100", False),
        ("ask.example.com", False),
        ("ask.example.com:443", False),
    ],
)
def test_only_known_host_names_reach_the_agent_endpoint(start, host, refused):
    server = start(public_url="https://ask.example.com", token=TOKEN)
    r = httpx.post(
        f"{server.url}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        headers={
            "Host": host,
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert r.status_code == (421 if refused else 200)


def test_links_use_the_public_url(start):
    server = start(public_url="https://ask.example.com/", token="")
    result(server.call("ask_human", title="Q?", wait_seconds=0))
    assert server.link().startswith("https://ask.example.com/q/")


def test_tools_explain_themselves(start):
    server = start()

    async def run():
        async with mcp.Client(f"{server.url}/mcp") as client:
            return (await client.list_tools()).tools

    listed = asyncio.run(run())
    assert all(tool.output_schema for tool in listed)
    tools = {tool.name: tool.description for tool in listed}
    assert set(tools) == {"ask_human", "get_answer", "cancel_question", "recent_questions"}
    assert "not verified" in tools["ask_human"]
    assert "never" in tools["ask_human"] and "approval" in tools["ask_human"]


def test_an_interrupted_question_can_be_found_again(start):
    server = start()

    async def give_up():
        async with mcp.Client(f"{server.url}/mcp") as client:
            question = client.call_tool("ask_human", {"title": "Refund?", "wait_seconds": 30})
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(question, 3)

    asyncio.run(give_up())
    httpx.post(server.link(), data={"answer": "yes"})
    [found] = result(server.call("recent_questions"))["questions"]
    assert (found["title"], found["status"]) == ("Refund?", "answered")
    assert result(server.call("get_answer", question_id=found["question_id"]))["answer"] == "yes"


def test_stopping_the_server_returns_the_question_id_to_a_waiting_agent(start):
    server = start()

    def stop():
        server.link()
        server.app.state.stopping = True

    thread = threading.Thread(target=stop)
    thread.start()
    began = time.monotonic()
    got = result(server.call("ask_human", title="Q?", wait_seconds=30))
    thread.join()
    assert got["status"] == "pending" and got["question_id"]
    assert time.monotonic() - began < 10
