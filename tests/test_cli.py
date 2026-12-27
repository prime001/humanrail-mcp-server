import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading

import httpx
import mcp
import pytest
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from humanrail_mcp import __version__
from humanrail_mcp.cli import main, settings

TOKEN = "a-long-enough-test-token"


@pytest.fixture(autouse=True)
def no_settings_from_this_machine(monkeypatch):
    # main() reads the real environment, as a command must.
    for name in ("HUMANRAIL_TOKEN", "HUMANRAIL_WEBHOOK_URL", "HUMANRAIL_NTFY_URL"):
        monkeypatch.delenv(name, raising=False)


def refuse(argv, env, capsys):
    with pytest.raises(SystemExit) as stop:
        settings(argv, env)
    assert stop.value.code == 2
    return capsys.readouterr().err


def test_defaults_are_local_only():
    got = settings(["serve"], {})
    assert (got.host, got.port, got.public_url, got.token) == ("127.0.0.1", 8100, "", "")
    assert got.db.endswith("/.local/share/humanrail/questions.db")


@pytest.mark.parametrize(
    "argv",
    [
        ["serve", "--host", "0.0.0.0", "--public-url", "http://127.0.0.1:8100"],
        ["serve", "--host", "192.168.1.5"],
        ["serve", "--host", "my-laptop"],
        ["serve", "--host", "::"],
        ["serve", "--public-url", "https://me.tailnet.ts.net"],
        ["serve", "--public-url", "http://127.0.0.1.evil.example"],
    ],
)
def test_reachable_servers_need_a_token(argv, capsys):
    assert "HUMANRAIL_TOKEN" in refuse(argv, {}, capsys)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1"])
def test_loopback_needs_no_token(host):
    assert settings(["serve", "--host", host], {}).host == host


def test_token_opens_other_addresses():
    env = {"HUMANRAIL_TOKEN": TOKEN}
    argv = ["serve", "--host", "0.0.0.0", "--public-url", "https://ask.example.com"]
    got = settings(argv, env)
    assert (got.token, got.public_url) == (TOKEN, "https://ask.example.com")


def test_short_token_is_refused_and_not_echoed(capsys):
    message = refuse(["serve"], {"HUMANRAIL_TOKEN": "hunter2"}, capsys)
    assert "16" in message and "hunter2" not in message


@pytest.mark.parametrize("host", ["", "0.0.0.0", "::", "0:0:0:0:0:0:0:0"])
def test_listening_everywhere_needs_a_link_people_can_open(host, capsys):
    message = refuse(["serve", "--host", host], {"HUMANRAIL_TOKEN": TOKEN}, capsys)
    assert "--public-url" in message


@pytest.mark.parametrize("url", ["ask.example.com", "ftp://x.example", "https://", "http://[bad", "https://x.example?a=1", "https://x.example#a", "https://me:hunter2@x.example"])
def test_bad_public_url_is_refused(url, capsys):
    env = {"HUMANRAIL_TOKEN": TOKEN}
    message = refuse(["serve", "--public-url", url], env, capsys)
    assert "--public-url" in message and "hunter2" not in message


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HUMANRAIL_WEBHOOK_URL", "hooks.example/hunter2"),
        ("HUMANRAIL_NTFY_URL", "https://ntfy.sh"),
        ("HUMANRAIL_NTFY_URL", "https://ntfy.sh/topic?key=hunter2"),
        ("HUMANRAIL_WEBHOOK_URL", "https://hooks.example:bad/hunter2"),
        ("HUMANRAIL_WEBHOOK_URL", "https://hooks.example/a\r\nhunter2"),
        ("HUMANRAIL_NTFY_URL", "https://ntfy.sh:bad/hunter2"),
        ("HUMANRAIL_NTFY_URL", "ntfy.sh/hunter2"),
    ],
)
def test_bad_notification_urls_are_refused_and_not_echoed(name, value, capsys):
    message = refuse(["serve"], {name: value}, capsys)
    assert name in message and "hunter2" not in message


@pytest.mark.parametrize("argv", [["--help"], ["serve", "--help"], ["--version"]])
def test_help_and_version_exit_cleanly(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert stop.value.code == 0
    if argv == ["--version"]:
        assert __version__ in capsys.readouterr().out


def test_no_command_shows_help(capsys):
    assert main([]) == 2
    assert "serve" in capsys.readouterr().err


def test_busy_port_is_explained(tmp_path, capsys):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        port = busy.getsockname()[1]
        assert main(["serve", "--port", str(port), "--db", str(tmp_path / "q.db")]) == 1
    assert str(port) in capsys.readouterr().err


def test_unusable_database_path_is_explained(tmp_path, capsys):
    assert main(["serve", "--port", "0", "--db", str(tmp_path)]) == 1
    assert str(tmp_path) in capsys.readouterr().err


def test_stray_whitespace_around_environment_values_is_ignored():
    env = {
        "HUMANRAIL_TOKEN": TOKEN + "\n",
        "HUMANRAIL_WEBHOOK_URL": "https://hooks.example/x\r\n",
        "HUMANRAIL_NTFY_URL": " https://ntfy.sh/t ",
    }
    got = settings(["serve"], env)
    assert (got.token, got.webhook_url, got.ntfy_url) == (
        TOKEN,
        "https://hooks.example/x",
        "https://ntfy.sh/t",
    )


@pytest.fixture
def run(tmp_path):
    """Start the real command. It is always stopped, so reading its output always ends."""
    started = []

    def _run(*argv, **env):
        code = "import sys; from humanrail_mcp.cli import main; sys.exit(main())"
        clean = {k: v for k, v in os.environ.items() if not k.startswith("HUMANRAIL_")}
        server = subprocess.Popen(
            [sys.executable, "-c", code, "serve", "--port", "0", "--db", str(tmp_path / "q.db"), *argv],
            stderr=subprocess.PIPE,
            text=True,
            env=clean | env,
        )
        watchdog = threading.Timer(30, server.kill)
        watchdog.start()
        started.append((server, watchdog))
        return server

    yield _run
    for server, watchdog in started:
        watchdog.cancel()
        server.kill()
        server.wait()
        server.stderr.close()


def wait_for_line(server, text):
    line = next((line for line in server.stderr if text in line), None)
    assert line, f"the server stopped without printing {text!r}"
    return line


async def ask(url, tool, headers=None, **arguments):
    transport = streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))
    # Validation would send another request, which fails if the server has just stopped.
    client = mcp.Client(transport, validate_tool_results=False)
    async with asyncio.timeout(20), client:
        return json.loads((await client.call_tool(tool, arguments)).content[0].text)


def test_ctrl_c_returns_the_question_id_and_stops_cleanly(run):
    server = run()
    url = wait_for_line(server, "/mcp").split()[-1]

    def stop():
        wait_for_line(server, "/q/")
        server.send_signal(signal.SIGINT)

    thread = threading.Thread(target=stop)
    thread.start()
    got = asyncio.run(ask(url, "ask_human", title="Q?", wait_seconds=30))
    thread.join()
    rest = server.stderr.read()
    assert server.wait(10) == 0 and "Traceback" not in rest
    assert got["status"] == "pending"

    # The same database and question carry on after a restart.
    url = wait_for_line(run(), "/mcp").split()[-1]
    again = asyncio.run(ask(url, "get_answer", question_id=got["question_id"]))
    assert again["status"] == "pending"


def test_token_and_public_url_reach_the_running_server(run):
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    server = run(
        "--public-url", "https://ask.example.com", "--port", str(port), HUMANRAIL_TOKEN=TOKEN
    )
    startup = wait_for_line(server, "/mcp")
    assert "https://ask.example.com/mcp" in startup and TOKEN not in startup
    url = f"http://127.0.0.1:{port}/mcp"
    assert httpx.post(url, json={}).status_code == 401
    headers = {"Authorization": f"Bearer {TOKEN}"}
    got = asyncio.run(ask(url, "ask_human", headers, title="Q?", wait_seconds=0))
    assert got["status"] == "pending"
    assert "https://ask.example.com/q/" in wait_for_line(server, "/q/")
