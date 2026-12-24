"""Calls the installed service the way the portal does. Run as root on the host:

    /opt/shell-mcp/venv/bin/python check.py             # tools, one command, one job
    /opt/shell-mcp/venv/bin/python check.py --restart   # also: a job survives a restart of the service

Reads the address and hostname from /etc/shell-mcp/env and the token from
/etc/shell-mcp/tokens. Never prints the token.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

env = dict(l.split("=", 1) for l in Path("/etc/shell-mcp/env").read_text().splitlines() if "=" in l and not l.startswith("#"))
TOKEN = next(l.strip() for l in Path("/etc/shell-mcp/tokens").read_text().splitlines() if len(l.strip()) >= 32 and not l.startswith("#"))
HOST = env["SHELL_MCP_ALLOWED_HOSTS"].split(",")[0]
BASE = f"http://{env['SHELL_MCP_HOST']}:{env.get('SHELL_MCP_PORT', '8765')}"
failed = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global failed
    failed += not cond
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {str(detail)[:500]}"))


async def call(tool: str, **args):
    headers = {"Authorization": f"Bearer {TOKEN}", "Host": f"{HOST}:8765"}
    http = httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(90.0), trust_env=False)
    async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as c:
        if tool == "list_tools":
            return sorted(t.name for t in (await c.list_tools()).tools)
        res = await c.call_tool(tool, args)
        return {"error": res.content[0].text} if res.is_error else res.structured_content


async def main() -> int:
    with httpx.Client(trust_env=False, timeout=10) as h:
        r = h.post(f"{BASE}/mcp", json={}, headers={"Host": HOST})
        check("no token -> 401", r.status_code == 401, r.status_code)
        r = h.post(f"{BASE}/mcp", json={}, headers={"Host": "other.example.com", "Authorization": f"Bearer {TOKEN}"})
        check("unknown Host -> 421", r.status_code == 421, r.status_code)
    tools = await call("list_tools")
    check("5 tools", tools == ["get_job", "kill_job", "list_jobs", "read_output", "run_command"], tools)
    r = await call("run_command", command="hostname; id -un; cat /proc/self/cgroup")
    out = r.get("stdout", "")
    check("run_command, as root", r.get("status") == "exited" and "\nroot\n" in out, r)
    check("the job has its own systemd unit", "shell-mcp-job-" in out, r)
    r = await call("run_command", command="sleep 8; echo finished", wait_seconds=1)
    check("a long command becomes a job", r.get("status") == "running", r)
    if "--restart" in sys.argv:
        subprocess.run(["systemctl", "restart", "shell-mcp"], check=True)
        for _ in range(60):
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1, trust_env=False).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    r = await call("get_job", job_id=r["job_id"], wait_seconds=20)
    check("...and finishes" + (" after a restart of the service" if "--restart" in sys.argv else ""),
          r.get("status") == "exited" and r.get("stdout") == "finished\n", r)
    print(f"\n{failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
