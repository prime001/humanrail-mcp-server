"""End-to-end check of the installed command: python tests/smoke.py

Starts `humanrail serve`, asks through a real MCP client, reads the link from the
terminal output, answers over HTTP and checks that the agent receives the answer.
"""

import asyncio
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import mcp

COMMAND = Path(sys.executable).with_name("humanrail")


def find(lines: "queue.Queue[str]", pattern: str) -> str:
    """The first match in the server's output. Raises queue.Empty after 20 seconds."""
    deadline = time.monotonic() + 20
    while True:
        line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
        if found := re.search(pattern, line):
            return found.group(1)


async def ask(url: str, lines: "queue.Queue[str]") -> dict:
    def answer() -> None:
        link = find(lines, r"(http://\S+/q/\S+)")
        assert httpx.get(link).status_code == 200
        sent = httpx.post(link, data={"answer": "Approve", "answered_by": "Smoke test"})
        assert sent.status_code == 200, sent.text

    async with mcp.Client(url) as agent:
        question = {"title": "Ship it?", "choices": ["Approve", "Hold"], "wait_seconds": 20}
        async with asyncio.timeout(40):
            response, _ = await asyncio.gather(
                agent.call_tool("ask_human", question), asyncio.to_thread(answer)
            )
    return json.loads(response.content[0].text)


def main() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUMANRAIL_")}
    with tempfile.TemporaryDirectory() as folder:
        server = subprocess.Popen(
            [COMMAND, "serve", "--port", "0", "--db", f"{folder}/smoke.db"],
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=lambda: [lines.put(s) for s in server.stderr], daemon=True).start()
        try:
            url = find(lines, r"(http://\S+/mcp)")
            got = asyncio.run(ask(url, lines))
        finally:
            server.send_signal(signal.SIGINT)
            try:
                code = server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                code = server.wait()
    assert (got["status"], got["answer"], got["answered_by"]) == (
        "answered",
        "Approve",
        "Smoke test",
    ), got
    assert code == 0, f"server exited with {code}"
    print("SMOKE PASS")


if __name__ == "__main__":
    main()
