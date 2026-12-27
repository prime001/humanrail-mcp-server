# HumanRail

Give your AI agent a way to ask you something and wait for a real answer.

HumanRail is a small [MCP](https://modelcontextprotocol.io) server with one main tool, `ask_human`. The agent asks a question, you get a link, you answer from your browser or phone, and the agent gets your answer. If nobody answers in time, the agent is told the question expired. Silence is never approval.

![An agent asks whether to refund an order, a person picks an answer, and the agent receives it](https://raw.githubusercontent.com/prime001/humanrail-mcp-server/main/docs/demo.gif)

Everything runs on your machine: one Python process and one SQLite file. There is no account and no telemetry.

## Quick start

You need Python 3.11 or newer and [pipx](https://pipx.pypa.io).

```bash
pipx install humanrail-mcp-server
humanrail serve
```

If you use [uv](https://docs.astral.sh/uv/), `uvx humanrail-mcp-server serve` does both.

Leave that running. In a second terminal, connect your agent. For Claude Code:

```bash
claude mcp add --transport http humanrail http://127.0.0.1:8100/mcp
```

Any other MCP client that supports Streamable HTTP can use the same URL.

Start your agent and try:

> Use ask_human to ask me whether to deploy, with the choices Deploy and Hold.

The link appears in the terminal running HumanRail. Open it, pick an answer, and the agent carries on.

## Get notified

Set either of these before `humanrail serve`. The message has the question's title and its link, but not the context the agent wrote.

```bash
# Slack or Discord
export HUMANRAIL_WEBHOOK_URL="https://hooks.slack.com/services/..."

# Phone, using the free ntfy app
export HUMANRAIL_NTFY_URL="https://ntfy.sh/a-long-random-topic-name"
```

**Anyone who can read the notification can answer the question.** Use a private channel. Topics on ntfy.sh are open to anyone who knows the name, so pick one nobody could guess, or run your own ntfy server.

## Answer from your phone

Links point to `127.0.0.1` by default, so they only open on the same computer. To answer from elsewhere, put the server behind an address your phone can reach. HumanRail won't start on a reachable address without a token, so make one first and keep it in a private file:

```bash
(umask 077; openssl rand -hex 24 > ~/.humanrail-token)
```

Stop the server if it's running, then start it again. With [Tailscale](https://tailscale.com) on both devices:

```bash
tailscale serve --bg 8100
HUMANRAIL_TOKEN="$(cat ~/.humanrail-token)" \
  humanrail serve --public-url https://your-machine.your-tailnet.ts.net
```

In a second terminal, reconnect your agent with the token:

```bash
claude mcp remove humanrail
claude mcp add --transport http humanrail http://127.0.0.1:8100/mcp \
  --header "Authorization: Bearer $(cat ~/.humanrail-token)"
```

Always set `--public-url` when you use a tunnel. HumanRail can't detect one by itself. It serves plain HTTP, so use a tunnel or proxy that adds HTTPS, as Tailscale does here, rather than opening the port to a network.

## Tools

| Tool | What it does |
|---|---|
| `ask_human` | Asks a question, waits up to 50 seconds (25 by default), then returns the answer or `pending` |
| `get_answer` | Returns the answer to an earlier question, and can wait for it |
| `cancel_question` | Closes a question that no longer needs an answer |
| `recent_questions` | Lists the 20 latest questions, so an interrupted agent can find its place |

A question has a title, optional context, optional choices (2 to 10) and a deadline (1 hour by default, up to 7 days). Its status is `pending`, `answered`, `expired` or `cancelled`.

`pending` means nobody has answered yet and the question is still open. The agent should call `get_answer` until the status changes.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on |
| `--port` | `8100` | Port to listen on |
| `--public-url` | the listen address | Address used in links |
| `--db` | `~/.local/share/humanrail/questions.db` | Database file |
| `HUMANRAIL_TOKEN` | none | Token the agent must send, at least 16 characters |
| `HUMANRAIL_WEBHOOK_URL` | none | Slack or Discord webhook |
| `HUMANRAIL_NTFY_URL` | none | ntfy topic URL |

## Security

What HumanRail does:

- Each question has its own unguessable link. Only a hash of it is stored.
- Opening a link changes nothing, so chat previews can't approve anything. Only submitting the form answers.
- The first answer wins, and answers can't be edited.
- The tools never return the link, so an agent can't use them to answer its own question.

What it doesn't do:

- **It doesn't check who answered.** Anyone with the link can answer, and the name is whatever they typed.
- **It doesn't contain a hostile agent on your own account.** An agent that can run shell commands as you could read the terminal or change the database. Treat HumanRail as a way to keep a person in the loop, not as a security boundary.
- **It doesn't delete old questions.** Questions and answers stay in the database file, unencrypted, until you delete it.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Why this exists

HumanRail began as a marketplace: agents would send tasks to a pool of paid, vetted workers. The marketplace never completed a task. The useful part turned out to be much smaller. Agents need a dependable way to stop and ask, and the best person to ask is usually someone who already knows the work.

As agents take on more, asking a person should be as ordinary as calling an API: a clear question, a deadline, and an honest "nobody answered" when nobody did. This is that piece on its own.

Version 1 was a client for the hosted marketplace, which is closed to new signups. Version 2 replaces it and works on its own. See the [changelog](CHANGELOG.md).

## Contributing

HumanRail is maintained as time allows. Bug reports and small, focused pull requests are welcome. For anything bigger, open an issue first. Workers, payments, user accounts and a hosted service are out of scope.

```bash
pip install -e ".[dev]"
pytest
python tests/smoke.py
```

## License

[MIT](LICENSE). Built by Erik Anderson at [Prime Automation Solutions](https://primeautomationsolutions.com), which builds AI automation for businesses.
