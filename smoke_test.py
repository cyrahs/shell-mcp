"""End-to-end smoke test: starts server.py on a free port with a temp state dir
and a short wait (3 s), then drives it through the MCP client.

    python smoke_test.py            # quick run (wait 3 s)
    python smoke_test.py --real     # also a 50 s command against the default 45 s wait

Needs the same packages as server.py (mcp[skills] 2.x, uvicorn). Runs in direct
launcher mode; nothing is installed and nothing outside the temp dir changes.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.extensions.skills.client import SkillsClientExtension

HERE = Path(__file__).resolve().parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(tmp: Path, port: int, token: str, wait: str) -> subprocess.Popen:
    (tmp / "tokens").write_text(f"# test\n{token}\n")
    env = dict(os.environ)
    env.update(
        SHELL_MCP_PORT=str(port), SHELL_MCP_TOKEN_FILE=str(tmp / "tokens"), SHELL_MCP_STATE_DIR=str(tmp / "state"),
        SHELL_MCP_WAIT_SECONDS=wait, SHELL_MCP_LAUNCHER="direct", SHELL_MCP_NAME="shell-test",
        SHELL_MCP_OUTPUT_LIMIT="2048",
    )
    proc = subprocess.Popen([sys.executable, str(HERE / "server.py")], env=env, stderr=open(tmp / "server.log", "ab"))
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=0.5).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError("server did not start: " + (tmp / "server.log").read_text())


def client(url: str, token: str, mode: str = "auto") -> Client:
    http = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=httpx.Timeout(120.0))
    return Client(streamable_http_client(url, http_client=http), mode=mode, extensions=[SkillsClientExtension()])


async def call(url: str, token: str, tool: str, **args):
    async with client(url, token) as c:
        res = await c.call_tool(tool, args)
        if res.is_error:
            return {"error": res.content[0].text}
        sc = res.structured_content
        return sc.get("result", sc) if sc else json.loads(res.content[0].text)


def check(name: str, cond: bool, detail=None) -> None:
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {json.dumps(detail, ensure_ascii=False)[:800]}"))
    if not cond:
        check.failed += 1


check.failed = 0


async def main(real: bool) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="shell-mcp-test-"))
    token = secrets.token_urlsafe(32)
    port = free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    server = start_server(tmp, port, token, "3")
    try:
        # auth
        r = httpx.post(url, json={}, headers={"Authorization": "Bearer wrong-token-wrong-token-wrong-token"})
        check("wrong token -> 401", r.status_code == 401, r.status_code)
        r = httpx.post(url, json={})
        check("no token -> 401", r.status_code == 401, r.status_code)

        for mode in ("legacy", "auto"):
            async with client(url, token, mode) as c:
                tools = {t.name: t for t in (await c.list_tools()).tools}
                check(f"[{mode}] tools listed", set(tools) == {"run_command", "get_job", "read_output", "list_jobs", "kill_job"}, list(tools))
                check(f"[{mode}] read/write annotations", tools["get_job"].annotations.read_only_hint and not tools["run_command"].annotations.read_only_hint)
                sk = c.extension(SkillsClientExtension)
                listed = (await sk.list_skills()).skills
                check(f"[{mode}] skills/list has shell", [x.uri for x in listed] == ["skill://shell/SKILL.md"], [x.uri for x in listed])
                desc = listed[0].frontmatter.get("description", "") if listed else ""
                check(f"[{mode}] skill description is host-independent", "shell-test" not in desc and "shell-mcp" in desc, desc)
                f = await sk.read_file(listed[0])
                text = f.content if isinstance(f.content, str) else f.content.decode()
                check(f"[{mode}] SKILL.md has usage and lessons, same on every host", text.startswith("---\n") and "get_job" in text and "Lessons that carry over" in text and "shell-test" not in text, text[:300])

        # short command
        t0 = time.monotonic()
        r = await call(url, token, "run_command", command="echo hello; echo oops >&2; exit 3")
        check("short command returns inline", r.get("status") == "exited" and r.get("exit_code") == 3
              and r["stdout"] == "hello\n" and r["stderr"] == "oops\n" and time.monotonic() - t0 < 2.5, r)

        r = await call(url, token, "run_command", command="pwd; echo $FOO; cat", cwd="/tmp", env={"FOO": "bar"}, stdin="from stdin\n")
        check("cwd, env, stdin", r.get("stdout") == "/tmp\nbar\nfrom stdin\n", r)

        r = await call(url, token, "run_command", command="printf '你好世界%.0s' $(seq 1 2000)")
        check("long output truncated to tail, valid utf-8", r.get("stdout_truncated") and "\ufffd" not in r["stdout"], {k: r.get(k) for k in ("stdout_truncated",)})
        page = await call(url, token, "read_output", job_id=r["job_id"], offset=0, limit=1000)
        check("read_output paging", page["offset"] == 0 and page["next_offset"] <= 1000 and page["total_bytes"] == 24000 and "\ufffd" not in page["text"], page | {"text": page.get("text", "")[:20]})
        page2 = await call(url, token, "read_output", job_id=r["job_id"], offset=page["next_offset"], limit=1000)
        check("read_output continues", page2["offset"] == page["next_offset"] and "\ufffd" not in page2["text"] and (page["text"] + page2["text"]).startswith("你好世界" * 166), page2 | {"text": page2.get("text", "")[:20]})

        # long command crosses the wait -> background, then poll to completion
        t0 = time.monotonic()
        r = await call(url, token, "run_command", command="for i in 1 2 3 4 5 6 7; do echo tick $i; sleep 1; done; echo done")
        elapsed = time.monotonic() - t0
        check("long command backgrounds after ~3s", r.get("status") == "running" and 2.8 < elapsed < 4.5 and "tick 1" in r["stdout"], r | {"elapsed": elapsed})
        jid = r["job_id"]
        lst = await call(url, token, "list_jobs", status="running")
        check("list_jobs shows it running", any(j["job_id"] == jid for j in lst["jobs"]), lst)
        r = await call(url, token, "get_job", job_id=jid, wait_seconds=10)
        check("get_job waits to completion", r.get("status") == "exited" and r.get("exit_code") == 0 and r["stdout"].endswith("done\n"), r)

        # wait_seconds=0 returns at once
        t0 = time.monotonic()
        r = await call(url, token, "run_command", command="sleep 30", wait_seconds=0)
        check("wait_seconds=0 returns at once", r.get("status") in ("running", "starting") and time.monotonic() - t0 < 1.5, r)
        jid = r["job_id"]
        r = await call(url, token, "kill_job", job_id=jid)
        check("kill_job TERM", r.get("status") == "killed" and r.get("signal") == "SIGTERM", r)
        r = await call(url, token, "kill_job", job_id=jid)
        check("kill finished job refused", "not running" in r.get("error", ""), r)

        # TERM-ignoring command needs KILL
        r = await call(url, token, "run_command", command="trap '' TERM; sleep 60", wait_seconds=0.5)
        jid = r["job_id"]
        t0 = time.monotonic()
        r = await call(url, token, "kill_job", job_id=jid, signal_name="TERM")
        check("TERM ignored -> still running", r.get("status") == "running", r)
        r = await call(url, token, "kill_job", job_id=jid, signal_name="KILL")
        check("kill_job KILL", r.get("status") == "killed" and r.get("signal") == "SIGKILL", r)

        # max runtime
        r = await call(url, token, "run_command", command="sleep 20", max_runtime_seconds=1, wait_seconds=5)
        check("max_runtime_seconds", r.get("status") == "timed_out", r)

        # job survives a server restart (direct mode: detached runner)
        r = await call(url, token, "run_command", command="sleep 4; echo survived", wait_seconds=0.5)
        jid = r["job_id"]
        server.send_signal(signal.SIGTERM)
        server.wait(10)
        server = start_server(tmp, port, token, "3")
        r = await call(url, token, "get_job", job_id=jid, wait_seconds=10)
        check("job survives server restart", r.get("status") == "exited" and "survived" in r.get("stdout", ""), r)

        # lost runner is reported, not shown as running forever
        r = await call(url, token, "run_command", command="sleep 30", wait_seconds=0.5)
        jid = r["job_id"]
        runner = json.loads((tmp / "state" / "jobs" / jid / "runner.json").read_text())
        os.kill(runner["pid"], signal.SIGKILL)
        os.killpg(runner["pgid"], signal.SIGKILL)
        await asyncio.sleep(0.5)
        r = await call(url, token, "get_job", job_id=jid)
        check("killed runner -> lost", r.get("status") == "lost", r)

        # bad input
        r = await call(url, token, "get_job", job_id="../../etc")
        check("bad job id refused", "not a job id" in r.get("error", ""), r)
        r = await call(url, token, "run_command", command="true", cwd="/nonexistent")
        check("bad cwd refused", "cwd" in r.get("error", ""), r)
        r = await call(url, token, "run_command", command="true", env={"A=B": "x"})
        check("bad env refused", "env" in r.get("error", ""), r)

        if real:
            server.send_signal(signal.SIGTERM)
            server.wait(10)
            server = start_server(tmp, port, token, "45")
            t0 = time.monotonic()
            r = await call(url, token, "run_command", command="sleep 50; echo finished")
            elapsed = time.monotonic() - t0
            check("default 45 s wait backgrounds a 50 s command", r.get("status") == "running" and 44.5 < elapsed < 47, r | {"elapsed": elapsed})
            r = await call(url, token, "get_job", job_id=r["job_id"], wait_seconds=20)
            check("...and it finishes", r.get("status") == "exited" and r["stdout"] == "finished\n", r)

        # job files are private
        mode = (tmp / "state" / "jobs").stat().st_mode & 0o777
        check("jobs dir is 0700", mode == 0o700, oct(mode))
    finally:
        server.send_signal(signal.SIGTERM)
        server.wait(10)
    log = (tmp / "server.log").read_text()
    check("calls are logged", '"tool": "run_command"' in log, log[-500:])
    print(f"\n{check.failed} failed; state and log in {tmp}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--real" in sys.argv)))
