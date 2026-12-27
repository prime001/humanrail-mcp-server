"""The humanrail command."""

import argparse
import ipaddress
import os
import socket
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from urllib.parse import urlsplit

import httpx
import uvicorn
from starlette.applications import Starlette

from humanrail_mcp import __version__
from humanrail_mcp.app import build_app
from humanrail_mcp.notify import Notifier
from humanrail_mcp.store import Store

MIN_TOKEN = 16

_ENVIRONMENT = """\
environment:
  HUMANRAIL_TOKEN        token the agent must send; required unless everything is local
  HUMANRAIL_WEBHOOK_URL  Slack or Discord webhook to notify
  HUMANRAIL_NTFY_URL     ntfy topic to notify, such as https://ntfy.sh/my-secret-topic
"""


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    public_url: str
    db: str
    token: str
    webhook_url: str
    ntfy_url: str


def _parsers() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    parser = argparse.ArgumentParser(
        prog="humanrail", description="Let an AI agent ask a person and wait for the answer."
    )
    parser.add_argument("--version", action="version", version=f"humanrail {__version__}")
    serve = parser.add_subparsers(dest="command").add_parser(
        "serve",
        help="run the server",
        epilog=_ENVIRONMENT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    serve.add_argument("--host", default="127.0.0.1", help="address to listen on (127.0.0.1)")
    serve.add_argument("--port", type=int, default=8100, help="port to listen on (8100)")
    serve.add_argument("--public-url", default="", help="address people use to open links")
    serve.add_argument(
        "--db",
        default=str(Path.home() / ".local/share/humanrail/questions.db"),
        help="database file (~/.local/share/humanrail/questions.db)",
    )
    return parser, serve


def settings(argv: Sequence[str], env: Mapping[str, str]) -> Settings:
    """Read flags and environment. Exits with status 2 on anything unsafe or unusable."""
    parser, serve = _parsers()
    args = parser.parse_args(argv)
    public_url = args.public_url.strip()
    token = env.get("HUMANRAIL_TOKEN", "").strip()
    webhook_url = env.get("HUMANRAIL_WEBHOOK_URL", "").strip()
    ntfy_url = env.get("HUMANRAIL_NTFY_URL", "").strip()

    # Messages name the setting, never its value: tokens and webhook URLs are secrets.
    if public_url and (not _web_host(public_url) or set("?#@") & set(public_url)):
        serve.error("--public-url must be a plain address, such as https://ask.example.com")
    if webhook_url and not _web_host(webhook_url):
        serve.error("HUMANRAIL_WEBHOOK_URL must be a full http or https address")
    if ntfy_url and (
        not _web_host(ntfy_url)
        or not httpx.URL(ntfy_url).path.strip("/")
        or "?" in ntfy_url
        or "#" in ntfy_url
    ):
        serve.error("HUMANRAIL_NTFY_URL must end in a topic, such as https://ntfy.sh/my-topic")
    if token and len(token) < MIN_TOKEN:
        serve.error(f"HUMANRAIL_TOKEN must be at least {MIN_TOKEN} characters")
    local = _is_loopback(args.host) and (
        not public_url or _is_loopback(_web_host(public_url))
    )
    if not local and not token:
        serve.error(
            "set HUMANRAIL_TOKEN before making this server reachable from other machines. "
            'One way: export HUMANRAIL_TOKEN="$(openssl rand -hex 24)"'
        )
    if _is_every_address(args.host) and not public_url:
        serve.error("--public-url is required here, so that links open on other devices")
    return Settings(
        args.host, args.port, public_url, args.db, token, webhook_url, ntfy_url
    )


def _web_host(url: str) -> str:
    """The host of an http(s) URL, or an empty string if it is not one."""
    try:
        parts = urlsplit(url)
        # httpx also refuses bad ports and stray control characters.
        agreed = parts.hostname == httpx.URL(url).host
    except (ValueError, httpx.InvalidURL):
        return ""
    return (parts.hostname or "") if agreed and parts.scheme in ("http", "https") else ""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_every_address(host: str) -> bool:
    try:
        return not host or ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        _parsers()[0].print_help(sys.stderr)
        return 2
    chosen = settings(argv, os.environ)
    try:
        store = Store(chosen.db)
    except (OSError, sqlite3.Error) as error:
        print(f"humanrail: cannot use the database {chosen.db}: {error}", file=sys.stderr)
        return 1
    try:
        family = socket.AF_INET6 if ":" in chosen.host else socket.AF_INET
        listener = socket.create_server((chosen.host, chosen.port), family=family)
    except (OSError, OverflowError) as error:
        print(f"humanrail: cannot listen on port {chosen.port}: {error}", file=sys.stderr)
        return 1
    with listener:
        _serve(chosen, store, listener)
    return 0


class _Server(uvicorn.Server):
    """Tells waiting questions to return as soon as Ctrl+C is pressed."""

    def __init__(self, config: uvicorn.Config, app: Starlette):
        super().__init__(config)
        self._app = app

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._app.state.stopping = True
        super().handle_exit(sig, frame)


def _serve(chosen: Settings, store: Store, listener: socket.socket) -> None:
    host = f"[{chosen.host}]" if ":" in chosen.host else chosen.host
    port = listener.getsockname()[1]
    public_url = chosen.public_url or f"http://{host}:{port}"
    app = build_app(
        store, Notifier(chosen.webhook_url, chosen.ntfy_url), public_url, chosen.token
    )
    print(
        f"HumanRail {__version__} is waiting for questions. Press Ctrl+C to stop.\n"
        f"Connect your agent to {public_url.rstrip('/')}/mcp"
        + (" with the header 'Authorization: Bearer <HUMANRAIL_TOKEN>'" if chosen.token else ""),
        file=sys.stderr,
        flush=True,
    )
    # No access log: request paths contain the answer links. The shutdown time leaves
    # room for a notification that is still being delivered.
    config = uvicorn.Config(
        app, log_level="warning", access_log=False, timeout_graceful_shutdown=6
    )
    try:
        _Server(config, app).run(sockets=[listener])
    except KeyboardInterrupt:
        pass
