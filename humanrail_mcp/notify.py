"""Tell a person that a question is waiting: terminal, chat webhook, ntfy.

Messages carry the title and the link, never the context.
"""

import asyncio
import logging
import sys
import unicodedata
from collections.abc import Callable
from typing import Any, TextIO

import httpx

logger = logging.getLogger(__name__)

# httpx logs full request URLs at INFO, and a webhook URL is a secret.
logging.getLogger("httpx").setLevel(logging.WARNING)

Message = tuple[str, dict[str, Any]]  # where to post, and what

_DISCORD_DOMAINS = ("discord.com", "discordapp.com")


class Notifier:
    def __init__(
        self,
        webhook_url: str = "",
        ntfy_url: str = "",
        out: TextIO | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 5.0,
    ):
        self._webhook_url = webhook_url
        self._ntfy_url = ntfy_url
        self._out = out or sys.stderr
        self._transport = transport
        self._timeout = timeout

    async def send(self, title: str, link: str) -> bool:
        """Notify every configured channel. False if any of them failed."""
        title = _printable(title)
        printed = self._print(f"\nQuestion: {title}\nAnswer:   {link}\n")
        posts = []
        if self._webhook_url:
            posts.append(self._post("webhook", self._webhook_url, _chat_message, title, link))
        if self._ntfy_url:
            posts.append(self._post("ntfy", self._ntfy_url, _ntfy_message, title, link))
        return all([printed, *await asyncio.gather(*posts)])

    def _print(self, text: str) -> bool:
        try:
            print(text, file=self._out, flush=True)
        except (OSError, ValueError):  # the terminal went away
            return False
        return True

    async def _post(
        self, channel: str, url: str, message: Callable[..., Message], title: str, link: str
    ) -> bool:
        try:
            url, body = message(url, title, link)
            async with asyncio.timeout(self._timeout):
                async with httpx.AsyncClient(transport=self._transport, timeout=None) as client:
                    response = await client.post(url, json=body)
        except Exception as error:
            # The question is already saved, so no notification problem may stop it. Log only the
            # type: the message can contain the URL.
            logger.warning("%s notification failed: %s", channel, type(error).__name__)
            return False
        if not response.is_success:
            logger.warning("%s notification failed: HTTP %d", channel, response.status_code)
        return response.is_success


def _chat_message(url: str, title: str, link: str) -> Message:
    host = httpx.URL(url).host
    if any(host == domain or host.endswith("." + domain) for domain in _DISCORD_DOMAINS):
        return url, {"content": f"{title}\n{link}", "allowed_mentions": {"parse": []}}
    escaped = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return url, {"text": f"{escaped}\n{link}"}


def _ntfy_message(url: str, title: str, link: str) -> Message:
    server, _, topic = url.rstrip("/").rpartition("/")
    return f"{server}/", {"topic": topic, "title": title, "message": "Tap to answer.", "click": link}


def _printable(text: str) -> str:
    """Drop control and direction-changing characters, which can rewrite a terminal."""
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))
