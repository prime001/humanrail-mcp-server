import asyncio
import io
import json
import logging

import httpx
import pytest

from humanrail_mcp.notify import Notifier

LINK = "http://127.0.0.1:8100/q/abc"
SLACK = "https://hooks.slack.com/services/T0/B0/hunter2"


class Channel:
    """A fake network that records requests and answers with a set response."""

    def __init__(self, status=200, error=None):
        self.status, self.error, self.requests = status, error, []

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx.Response(self.status)


def send(title, channel=None, **urls):
    out = io.StringIO()
    transport = httpx.MockTransport(channel or Channel())
    ok = asyncio.run(Notifier(out=out, transport=transport, **urls).send(title, LINK))
    return ok, out.getvalue()


def test_terminal_shows_title_and_link():
    ok, out = send("Refund?")
    assert ok is True and "Refund?" in out and LINK in out


def test_slack_text_is_escaped():
    channel = Channel()
    ok, _ = send("<!everyone> a & b", channel, webhook_url=SLACK)
    assert ok is True
    [request] = channel.requests
    text = json.loads(request.content)["text"]
    assert str(request.url) == SLACK
    assert "&lt;!everyone&gt; a &amp; b" in text and LINK in text


@pytest.mark.parametrize("host", ["discord.com", "discordapp.com", "ptb.discord.com"])
def test_discord_mentions_are_disabled(host):
    channel = Channel()
    send("@everyone look", channel, webhook_url=f"https://{host}/api/webhooks/1/x")
    body = json.loads(channel.requests[0].content)
    assert body["allowed_mentions"] == {"parse": []}
    assert "@everyone look" in body["content"] and LINK in body["content"]


def test_lookalike_discord_host_gets_the_default_format():
    channel = Channel()
    send("Q", channel, webhook_url="https://notdiscord.com/x")
    assert "text" in json.loads(channel.requests[0].content)


def test_ntfy_gets_json_at_the_server_root():
    channel = Channel()
    send("Refund?", channel, ntfy_url="https://ntfy.example/my-topic")
    [request] = channel.requests
    assert str(request.url) == "https://ntfy.example/"
    body = json.loads(request.content)
    assert set(body) == {"topic", "title", "message", "click"}
    assert (body["topic"], body["title"], body["click"]) == ("my-topic", "Refund?", LINK)


def test_control_characters_never_reach_any_channel():
    channel = Channel()
    title = "a\x1b[2Jb\x07\u202ec\x9bd"
    _, out = send(title, channel, webhook_url=SLACK, ntfy_url="https://ntfy.example/t")
    sent = out + "".join(json.dumps(json.loads(r.content), ensure_ascii=False) for r in channel.requests)
    assert len(channel.requests) == 2
    assert not any(char in sent for char in "\x1b\x07\u202e\x9b")


@pytest.mark.parametrize(
    "channel",
    [Channel(500), Channel(302), Channel(error=httpx.ReadTimeout("slow " + SLACK))],
)
def test_failure_is_reported_without_the_url(channel, caplog):
    caplog.set_level(logging.DEBUG)
    ok, out = send("Refund?", channel, webhook_url=SLACK)
    assert ok is False and LINK in out
    assert "webhook" in caplog.text
    assert "hunter2" not in caplog.text and "hunter2" not in out


def test_success_does_not_log_the_url(caplog):
    caplog.set_level(logging.DEBUG)
    send("Refund?", webhook_url=SLACK)
    assert "hunter2" not in caplog.text


def test_one_failing_channel_does_not_stop_the_other():
    seen = []

    def network(request):
        seen.append(request.url.host)
        return httpx.Response(500 if request.url.host == "hooks.slack.com" else 200)

    ok, _ = send("Q", network, webhook_url=SLACK, ntfy_url="https://ntfy.example/t")
    assert ok is False and sorted(seen) == ["hooks.slack.com", "ntfy.example"]


def test_a_hanging_channel_is_given_up_on():
    async def hang(request):
        await asyncio.sleep(30)

    async def run():
        notifier = Notifier(
            webhook_url=SLACK,
            out=io.StringIO(),
            transport=httpx.MockTransport(hang),
            timeout=0.05,
        )
        return await asyncio.wait_for(notifier.send("Q", LINK), 2)

    assert asyncio.run(run()) is False


@pytest.mark.parametrize("urls", [{"webhook_url": "https://x.example:bad/hunter2"},
                                  {"webhook_url": "https://x.example/hunter2\r\n"},
                                  {"ntfy_url": "https://x.example:bad/hunter2"}])
def test_unusable_url_is_a_failed_notification_not_a_crash(urls, caplog):
    ok, out = send("Q", **urls)
    assert ok is False and LINK in out
    assert "hunter2" not in caplog.text


def test_client_that_cannot_start_is_a_failed_notification(monkeypatch, tmp_path):
    # httpx reads these itself when it builds a client, so there is nothing to inject.
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    notifier = Notifier(webhook_url="https://x.invalid/hook", out=io.StringIO())
    assert asyncio.run(notifier.send("Q", LINK)) is False


def test_closed_terminal_does_not_stop_the_webhook():
    channel, out = Channel(), io.StringIO()
    out.close()
    notifier = Notifier(webhook_url=SLACK, out=out, transport=httpx.MockTransport(channel))
    assert asyncio.run(notifier.send("Q", LINK)) is False
    assert len(channel.requests) == 1
