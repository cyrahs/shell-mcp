"""shell-mcp: one MCP server per host that runs shell commands, like SSH.

Runs on the host itself, listens on a private address of its own
(SHELL_MCP_HOST) and is reached through the host's cloudflared as a Zero Trust
private hostname (the Cloudflare MCP portal routes to it through Gateway).
Every request must carry
`Authorization: Bearer <token>`; tokens are read from SHELL_MCP_TOKEN_FILE,
one per line, so a new token can be added before the old one is removed.

Long commands go to the background on their own: `run_command` waits up to
SHELL_MCP_WAIT_SECONDS (default 45, below the Cloudflare MCP portal's 60 s
limit). If the command is still running then, the call returns its job id and
the command keeps running; `get_job`, `read_output` and `kill_job` take it
from there.

Every command is a job with a directory under $SHELL_MCP_STATE_DIR/jobs/<id>:
  job.json      what to run (command, cwd, env, shell, limits)
  stdin         optional stdin
  stdout        output, capped at SHELL_MCP_MAX_FILE_BYTES per stream
  stderr
  runner.json   pid of the runner and process group of the command
  status.json   written once, when the command has ended
  kill.json     written when kill_job was called

A job is run by a small runner process (this same file, `--run-job DIR`). When
the service runs as root under systemd, each runner is started with
systemd-run as its own transient unit (shell-mcp-job-<id>), so jobs keep
running across a restart of this service; otherwise the runner is a detached
child process. Finished jobs are deleted after SHELL_MCP_RETENTION_HOURS.

Tools: read (get_job, read_output, list_jobs) and write (run_command,
kill_job), annotated so they can be switched on and off as groups.

Skill: the server also serves one skill, `shell`, through the MCP Skills
extension (skills/list, skills/get, resources/read of skill://shell/SKILL.md),
which the Cloudflare MCP portal passes through. It is the usage notes below
(SKILL_BODY): how to use this server and lessons that carry over from host
to host. It is the same on every host: what a host is and runs changes over
time and is kept outside the skill, not served here.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Literal

log = logging.getLogger("shell-mcp")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


NAME = _env("SHELL_MCP_NAME", "shell")
HOST = _env("SHELL_MCP_HOST", "127.0.0.1")
PORT = int(_env("SHELL_MCP_PORT", "8765"))
TOKEN_FILE = Path(_env("SHELL_MCP_TOKEN_FILE", "/etc/shell-mcp/tokens"))
STATE_DIR = Path(_env("SHELL_MCP_STATE_DIR", "/var/lib/shell-mcp"))
JOBS_DIR = STATE_DIR / "jobs"
WAIT_SECONDS = float(_env("SHELL_MCP_WAIT_SECONDS", "45"))
MAX_WAIT_SECONDS = float(_env("SHELL_MCP_MAX_WAIT_SECONDS", "55"))
OUTPUT_LIMIT = int(_env("SHELL_MCP_OUTPUT_LIMIT", "32768"))
MAX_READ_BYTES = int(_env("SHELL_MCP_MAX_READ_BYTES", "262144"))
MAX_FILE_BYTES = int(_env("SHELL_MCP_MAX_FILE_BYTES", str(100 * 1024 * 1024)))
RETENTION_HOURS = float(_env("SHELL_MCP_RETENTION_HOURS", "72"))
MAX_RUNNING = int(_env("SHELL_MCP_MAX_RUNNING", "16"))
SHELL = _env("SHELL_MCP_SHELL", "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh")
DEFAULT_CWD = _env("SHELL_MCP_DEFAULT_CWD", os.environ.get("HOME") or "/")
LAUNCHER = _env("SHELL_MCP_LAUNCHER", "auto")  # auto | systemd | direct
EXTRA_HOSTS = [h.strip() for h in _env("SHELL_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

JOB_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
SIGNALS = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL, "INT": signal.SIGINT, "HUP": signal.SIGHUP}
KILL_GRACE_SECONDS = 10.0
START_GRACE_SECONDS = 15.0
POLL_SECONDS = 0.2


# ---------- small file helpers ----------


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomic write, 0600."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# ---------- runner (a separate process per job) ----------


def _pump(src: Any, dest: Path, cap: int, counters: dict[str, int], key: str) -> None:
    """Copy a pipe to a file, keep reading (and counting) past the cap."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    written = 0
    try:
        while True:
            chunk = src.read1(65536) if hasattr(src, "read1") else src.read(65536)
            if not chunk:
                break
            room = cap - written
            if room > 0:
                part = chunk[:room]
                os.write(fd, part)
                written += len(part)
            counters[key] += len(chunk)
    finally:
        os.close(fd)


def run_job(job_dir: Path) -> int:
    """Entry point of `server.py --run-job DIR`. Runs one command to the end."""
    job = _read_json(job_dir / "job.json")
    if job is None:
        print(f"shell-mcp runner: no job.json in {job_dir}", file=sys.stderr)
        return 2
    stdin_path = job_dir / "stdin"
    stdin = open(stdin_path, "rb") if stdin_path.exists() else subprocess.DEVNULL  # noqa: SIM115
    started = time.time()
    try:
        proc = subprocess.Popen(  # noqa: S603
            [job["shell"], "-c", job["command"]],
            cwd=job["cwd"],
            env=job["env"],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        (job_dir / "stderr").write_bytes(f"shell-mcp: could not start command: {exc}\n".encode())
        (job_dir / "stdout").touch()
        _write_json(job_dir / "runner.json", {"pid": os.getpid(), "pgid": None, "started_at": started})
        _write_json(
            job_dir / "status.json",
            {"exit_code": 127, "signal": None, "timed_out": False, "started_at": started, "finished_at": time.time(),
             "stdout_bytes": 0, "stderr_bytes": 0, "error": str(exc)},
        )
        return 0
    _write_json(job_dir / "runner.json", {"pid": os.getpid(), "pgid": proc.pid, "started_at": started})

    def forward(signum: int, _frame: Any) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, forward)

    counters = {"stdout": 0, "stderr": 0}
    cap = int(job.get("max_file_bytes") or MAX_FILE_BYTES)
    pumps = [
        threading.Thread(target=_pump, args=(proc.stdout, job_dir / "stdout", cap, counters, "stdout"), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, job_dir / "stderr", cap, counters, "stderr"), daemon=True),
    ]
    for t in pumps:
        t.start()

    timed_out = False
    max_runtime = job.get("max_runtime_seconds")
    try:
        proc.wait(timeout=max_runtime)
    except subprocess.TimeoutExpired:
        timed_out = True
        forward(signal.SIGTERM, None)
        try:
            proc.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            forward(signal.SIGKILL, None)
            proc.wait()

    # Background processes the command left behind may still hold the pipes;
    # don't wait for them forever.
    deadline = time.monotonic() + 2.0
    for t in pumps:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    rc = proc.returncode
    _write_json(
        job_dir / "status.json",
        {
            "exit_code": rc if rc >= 0 else None,
            "signal": signal.Signals(-rc).name if rc < 0 else None,
            "timed_out": timed_out,
            "started_at": started,
            "finished_at": time.time(),
            "stdout_bytes": counters["stdout"],
            "stderr_bytes": counters["stderr"],
            "output_still_open": any(t.is_alive() for t in pumps),
        },
    )
    return 0


# ---------- job store (server side) ----------


_children: dict[str, subprocess.Popen] = {}  # direct-mode runners, reaped here


def _use_systemd() -> bool:
    if LAUNCHER == "direct":
        return False
    available = os.geteuid() == 0 and Path("/run/systemd/system").is_dir() and shutil.which("systemd-run") is not None
    if LAUNCHER == "systemd" and not available:
        raise RuntimeError("SHELL_MCP_LAUNCHER=systemd but systemd-run is not usable (needs root and a running systemd)")
    return available


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id or ""):
        raise ValueError(f"not a job id: {job_id!r}")
    path = JOBS_DIR / job_id
    if not (path / "job.json").exists():
        raise LookupError(f"no such job: {job_id} (finished jobs are deleted after {RETENTION_HOURS:g} h)")
    return path


def _reap() -> None:
    for job_id, child in list(_children.items()):
        if child.poll() is not None:
            del _children[job_id]


def _pid_alive(pid: int, job_dir: Path) -> bool:
    """True when pid is still this job's runner (guards against pid reuse)."""
    _reap()
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    if b"<defunct>" in cmdline or not cmdline:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z" and str(job_dir).encode() in cmdline


def job_state(job_dir: Path) -> dict[str, Any]:
    job = _read_json(job_dir / "job.json") or {}
    status = _read_json(job_dir / "status.json")
    runner = _read_json(job_dir / "runner.json")
    kill = _read_json(job_dir / "kill.json")
    out: dict[str, Any] = {
        "job_id": job_dir.name,
        "command": job.get("command"),
        "cwd": job.get("cwd"),
        "created_at": _iso(job.get("created_at")),
    }
    if status is not None:
        if status.get("timed_out"):
            state = "timed_out"
        elif kill and status.get("signal"):
            state = "killed"
        else:
            state = "exited"
        out.update(
            status=state,
            exit_code=status.get("exit_code"),
            signal=status.get("signal"),
            started_at=_iso(status.get("started_at")),
            finished_at=_iso(status.get("finished_at")),
            duration_seconds=round(status["finished_at"] - status["started_at"], 2),
        )
        if status.get("error"):
            out["error"] = status["error"]
        if status.get("output_still_open"):
            out["note"] = "Background processes started by the command still held its output when it ended; their later output is not captured."
        return out
    if runner is not None:
        out["started_at"] = _iso(runner.get("started_at"))
        out["running_seconds"] = round(time.time() - runner["started_at"], 1)
        if _pid_alive(int(runner["pid"]), job_dir):
            out["status"] = "running"
        else:
            out["status"] = "lost"
            out["note"] = "The runner ended without recording an exit status (host reboot or SIGKILL); the command's exit code is unknown."
        if kill:
            out["kill_requested"] = kill.get("signal")
        return out
    if time.time() - float(job.get("created_at") or 0) < START_GRACE_SECONDS:
        out["status"] = "starting"
    else:
        out["status"] = "lost"
        out["note"] = "The runner never started."
    return out


def _sizes(job_dir: Path) -> dict[str, int]:
    sizes = {}
    for stream in ("stdout", "stderr"):
        try:
            sizes[stream] = (job_dir / stream).stat().st_size
        except OSError:
            sizes[stream] = 0
    return sizes


def _utf8_slice(data: bytes, at_start: bool, at_end: bool) -> tuple[bytes, int, int]:
    """Trim partial UTF-8 characters at the edges. Returns (bytes, skipped_front, dropped_back)."""
    front = 0
    if not at_start:
        while front < len(data) and front < 3 and (data[front] & 0xC0) == 0x80:
            front += 1
    back = 0
    if not at_end:
        # Find the start of the last character; drop it if it is incomplete.
        i = len(data) - 1
        while i >= front and len(data) - i <= 4 and (data[i] & 0xC0) == 0x80:
            i -= 1
        if i >= front:
            lead = data[i]
            need = 1 if lead < 0x80 else 2 if lead >> 5 == 0b110 else 3 if lead >> 4 == 0b1110 else 4 if lead >> 3 == 0b11110 else 1
            if len(data) - i < need:
                back = len(data) - i
    return data[front : len(data) - back], front, back


def read_stream(job_dir: Path, stream: str, offset: int, limit: int) -> dict[str, Any]:
    path = job_dir / stream
    total = path.stat().st_size if path.exists() else 0
    start = max(0, total + offset) if offset < 0 else min(offset, total)
    end = min(total, start + limit)
    data = b""
    if end > start:
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start)
    data, front, back = _utf8_slice(data, start == 0, end == total)
    return {
        "text": data.decode("utf-8", errors="replace"),
        "offset": start + front,
        "next_offset": end - back,
        "total_bytes": total,
    }


def _tail(job_dir: Path, limit: int) -> dict[str, Any]:
    """Both streams for a tool result: all of each if it fits, else its last `limit` bytes."""
    result: dict[str, Any] = {}
    for stream in ("stdout", "stderr"):
        part = read_stream(job_dir, stream, -limit, limit)
        result[stream] = part["text"]
        if part["offset"] > 0:
            result[f"{stream}_truncated"] = (
                f"showing the last {part['next_offset'] - part['offset']} of {part['total_bytes']} bytes "
                f"(from offset {part['offset']}); use read_output for the rest"
            )
    status = _read_json(job_dir / "status.json") or {}
    for stream in ("stdout", "stderr"):
        seen = status.get(f"{stream}_bytes")
        if seen is not None and seen > MAX_FILE_BYTES:
            result[f"{stream}_dropped_bytes"] = seen - MAX_FILE_BYTES
    return result


def running_count() -> int:
    if not JOBS_DIR.exists():
        return 0
    n = 0
    for d in JOBS_DIR.iterdir():
        if (d / "job.json").exists() and not (d / "status.json").exists():
            if job_state(d)["status"] in ("running", "starting"):
                n += 1
    return n


def _base_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHELL_MCP_") and k not in ("NOTIFY_SOCKET", "INVOCATION_ID", "JOURNAL_STREAM", "LISTEN_FDS", "LISTEN_PID")}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env.setdefault("HOME", "/root" if os.geteuid() == 0 else "/")
    env.setdefault("LANG", "C.UTF-8")
    return env


def start_job(command: str, cwd: str | None, env: dict[str, str] | None, stdin: str | None, max_runtime: float | None) -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    os.chmod(JOBS_DIR, 0o700)
    job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(mode=0o700)
    use_systemd = _use_systemd()
    unit = f"shell-mcp-job-{job_id}" if use_systemd else None
    merged = _base_env()
    merged.update(env or {})
    _write_json(
        job_dir / "job.json",
        {
            "command": command,
            "cwd": cwd,
            "env": merged,
            "env_overrides": sorted((env or {}).keys()),
            "shell": SHELL,
            "max_runtime_seconds": max_runtime,
            "max_file_bytes": MAX_FILE_BYTES,
            "created_at": time.time(),
            "launcher": "systemd" if use_systemd else "direct",
            "unit": unit,
        },
    )
    if stdin is not None:
        fd = os.open(job_dir / "stdin", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(stdin.encode("utf-8"))
    runner = [sys.executable, os.path.abspath(__file__), "--run-job", str(job_dir)]
    if use_systemd:
        # Its own transient unit: survives a restart of shell-mcp. KillMode=process
        # lets `nohup x &` outlive the command, as it would after an SSH logout.
        subprocess.run(  # noqa: S603
            ["systemd-run", f"--unit={unit}", "--collect", "--quiet", "--service-type=exec",
             "--property=KillMode=process", f"--description=shell-mcp job {job_id}", "--", *runner],
            check=True, capture_output=True, timeout=15,
        )
    else:
        _children[job_id] = subprocess.Popen(  # noqa: S603
            runner, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
        )
    return job_dir


def kill_tree(job_dir: Path, sig: signal.Signals) -> list[str]:
    """Signal the command's process group, and in systemd mode everything else in its unit except the runner."""
    runner = _read_json(job_dir / "runner.json") or {}
    job = _read_json(job_dir / "job.json") or {}
    done: list[str] = []
    pgid = runner.get("pgid")
    if pgid:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(int(pgid), sig)
            done.append(f"process group {pgid}")
    if job.get("launcher") == "systemd" and runner.get("pid"):
        with contextlib.suppress(OSError, ValueError, IndexError):
            line = next(l for l in Path(f"/proc/{runner['pid']}/cgroup").read_text().splitlines() if l.startswith("0::"))
            procs = Path("/sys/fs/cgroup" + line[3:]) / "cgroup.procs"
            others = [int(p) for p in procs.read_text().split() if int(p) != int(runner["pid"])]
            for p in others:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(p, sig)
            if others:
                done.append(f"{len(others)} processes in unit {job.get('unit')}")
    return done


def cleanup() -> int:
    if not JOBS_DIR.exists():
        return 0
    cutoff = time.time() - RETENTION_HOURS * 3600
    removed = 0
    for d in JOBS_DIR.iterdir():
        if not d.is_dir() or not JOB_ID_RE.match(d.name):
            continue
        status = _read_json(d / "status.json")
        job = _read_json(d / "job.json") or {}
        if status is not None:
            ended = status.get("finished_at") or 0
        elif job_state(d)["status"] == "lost":
            ended = job.get("created_at") or 0
        else:
            continue
        if ended < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed


async def wait_for_end(job_dir: Path, seconds: float) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    delay = 0.05
    while time.monotonic() < deadline:
        if (job_dir / "status.json").exists():
            return
        if delay >= POLL_SECONDS and job_state(job_dir)["status"] == "lost":
            return
        await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(POLL_SECONDS * 2.5, delay * 1.5)


def _clamp_wait(value: float | None, default: float) -> float:
    if value is None:
        return default
    return max(0.0, min(float(value), MAX_WAIT_SECONDS))


# ---------- MCP tools ----------


class ShellError(Exception):
    pass


async def run_command(
    command: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    wait_seconds: float | None = None,
    max_runtime_seconds: float | None = None,
) -> dict[str, Any]:
    """Run a shell command on this host, like a line typed in an SSH session (as the service's user, usually root).

    The command goes to `bash -c`, so pipes, redirects, `&&` and multi-line
    scripts work. It waits up to `wait_seconds` (default the server's setting,
    usually 45; at most 55). If the command is still running then, the result
    has status "running" and a job_id, and the command keeps running in the
    background: call get_job (it can wait again) and read_output with that id.

    Args:
      command: shell command line or script.
      cwd: working directory (default: the service user's home).
      env: extra environment variables, merged over the service's environment.
      stdin: text fed to the command's stdin (default: none, /dev/null).
      wait_seconds: how long this call waits before handing back a job id; 0 = return at once.
      max_runtime_seconds: kill the command (TERM, then KILL 10 s later) after this long; default no limit.
    """
    if not command.strip():
        raise ShellError("command is empty")
    workdir = os.path.expanduser(cwd) if cwd else DEFAULT_CWD
    if not os.path.isdir(workdir):
        raise ShellError(f"cwd does not exist or is not a directory: {workdir}")
    if env and not all(isinstance(k, str) and isinstance(v, str) and k and "=" not in k for k, v in env.items()):
        raise ShellError("env must map names (without '=') to strings")
    if max_runtime_seconds is not None and max_runtime_seconds <= 0:
        raise ShellError("max_runtime_seconds must be positive")
    if running_count() >= MAX_RUNNING:
        raise ShellError(f"{MAX_RUNNING} jobs are already running; wait for one or kill one (list_jobs status=running)")
    job_dir = await asyncio.to_thread(start_job, command, workdir, env, stdin, max_runtime_seconds)
    await wait_for_end(job_dir, _clamp_wait(wait_seconds, WAIT_SECONDS))
    result = job_state(job_dir)
    result.update(_tail(job_dir, OUTPUT_LIMIT))
    if result["status"] in ("running", "starting"):
        result["hint"] = "Still running in the background. Use get_job(job_id, wait_seconds=...) to wait for it and read_output to page through output; kill_job stops it."
    return result


async def get_job(job_id: str, wait_seconds: float = 0, tail_bytes: int = 4096) -> dict[str, Any]:
    """Status of a job, with the end of its stdout and stderr.

    Args:
      job_id: id returned by run_command or list_jobs.
      wait_seconds: wait up to this long (max 55) for the job to finish before answering.
      tail_bytes: how much of the end of each stream to include (0-32768 by default).
    """
    job_dir = _job_dir(job_id)
    await wait_for_end(job_dir, _clamp_wait(wait_seconds, 0))
    result = job_state(job_dir)
    tail = max(0, min(int(tail_bytes), OUTPUT_LIMIT))
    if tail:
        result.update(_tail(job_dir, tail))
    else:
        sizes = _sizes(job_dir)
        result.update(stdout_bytes=sizes["stdout"], stderr_bytes=sizes["stderr"])
    return result


async def read_output(
    job_id: str,
    stream: Literal["stdout", "stderr"] = "stdout",
    offset: int = 0,
    limit: int | None = None,
) -> dict[str, Any]:
    """Read part of a job's output by byte offset, for paging through long or still-growing output.

    Args:
      job_id: the job.
      stream: "stdout" or "stderr".
      offset: byte offset to start at; negative counts from the end (-4096 = last 4 KiB).
      limit: bytes to return (default 32768, max 262144 by default).
    Returns text plus next_offset (pass it as offset to continue), total_bytes,
    and finished (true once the job has ended, so total_bytes is final).
    """
    job_dir = _job_dir(job_id)
    size = OUTPUT_LIMIT if limit is None else max(1, min(int(limit), MAX_READ_BYTES))
    part = read_stream(job_dir, stream, int(offset), size)
    part["finished"] = (job_dir / "status.json").exists()
    part["job_status"] = job_state(job_dir)["status"]
    return part


async def list_jobs(status: Literal["all", "running", "finished"] = "all", limit: int = 20) -> dict[str, Any]:
    """List recent jobs on this host, newest first.

    Args:
      status: "running" (running or starting), "finished" (anything that ended), or "all".
      limit: at most this many (1-200).
    """
    rows = []
    if JOBS_DIR.exists():
        for d in sorted((p for p in JOBS_DIR.iterdir() if JOB_ID_RE.match(p.name)), reverse=True):
            if not (d / "job.json").exists():
                continue
            st = job_state(d)
            active = st["status"] in ("running", "starting")
            if (status == "running" and not active) or (status == "finished" and active):
                continue
            cmd = st.get("command") or ""
            st["command"] = cmd if len(cmd) <= 200 else cmd[:200] + "…"
            rows.append(st)
            if len(rows) >= max(1, min(int(limit), 200)):
                break
    return {"jobs": rows, "retention_hours": RETENTION_HOURS}


async def kill_job(job_id: str, signal_name: Literal["TERM", "INT", "HUP", "KILL"] = "TERM") -> dict[str, Any]:
    """Stop a running job by signalling its whole process group (TERM by default; KILL if it ignores TERM).

    Waits up to 10 seconds for it to end and returns its status.
    """
    job_dir = _job_dir(job_id)
    st = job_state(job_dir)
    if st["status"] not in ("running", "starting"):
        raise ShellError(f"job {job_id} is not running (status {st['status']})")
    if st["status"] == "starting":
        await wait_for_end(job_dir, 0.5)
    sig = SIGNALS[signal_name]
    _write_json(job_dir / "kill.json", {"signal": signal_name, "at": time.time()})
    targets = kill_tree(job_dir, sig)
    await wait_for_end(job_dir, KILL_GRACE_SECONDS)
    result = job_state(job_dir)
    result["signalled"] = targets
    result.update(_tail(job_dir, 4096))
    if result["status"] == "running":
        result["hint"] = "Still running after the signal; try signal_name=KILL."
    return result


READ_TOOLS = [get_job, read_output, list_jobs]
WRITE_TOOLS = [run_command, kill_job]

INSTRUCTIONS = f"""Shell on host {NAME}: run_command runs bash commands here with the service user's rights (usually root), like SSH.
Commands that take longer than about {WAIT_SECONDS:g} s return a job_id and keep running in the background;
follow them with get_job (wait_seconds up to {MAX_WAIT_SECONDS:g}) and read_output, stop them with kill_job.
Processes a command leaves running in the background should redirect their own output (e.g. nohup cmd >log 2>&1 &)."""


SKILL_BODY = f"""# Shell on this host

## Running commands

`run_command` runs `bash -c <command>` as root, like a line typed over SSH, so
pipes, redirects, `&&` and multi-line scripts work. Optional `cwd`, extra
`env`, `stdin`, and `max_runtime_seconds` (TERM, then KILL 10 s later).

- **Long commands go to the background by themselves.** After `wait_seconds`
  (default {WAIT_SECONDS:g}, at most {MAX_WAIT_SECONDS:g}) a command that is still running comes back as
  `status: running` with a `job_id` and keeps going. Then:
  - `get_job` with that id for status, exit code and the end of the output;
    its `wait_seconds` (up to {MAX_WAIT_SECONDS:g}) waits for the end again.
  - `read_output` for the full stdout or stderr (`offset`, negative = from the
    end, `limit`, page with `next_offset`).
  - `kill_job` to stop it (TERM by default; INT, HUP or KILL on request).
  - `list_jobs` for recent jobs, running or finished.
  Pass `wait_seconds: 0` to start something and come back to it later.
- Job states: `running`, `exited` (with `exit_code`), `killed`, `timed_out`,
  `lost` (the host rebooted or the runner died). Finished jobs are kept {RETENTION_HOURS:g} h.
- **No TTY.** Interactive programs (`top`, `vim`, `less`, password prompts)
  do not work: use batch flags (`top -bn1`, `systemctl --no-pager`,
  `journalctl --no-pager -n 200`, `apt-get -y` with
  `DEBIAN_FRONTEND=noninteractive`).
- A process meant to outlive the command (`nohup x &`, a daemon) must
  redirect its own output (`nohup x > /var/tmp/x.log 2>&1 &`); one that keeps
  the command's stdout open delays the result and its later output is lost.
- Output is capped at {MAX_FILE_BYTES // (1024 * 1024)} MiB per stream per job; for big output, write to a
  file and read parts of it.

## How to work

- **Look first, change only when asked.** Reading files, logs and status is
  always fine. Installing, editing config, restarting services, rebooting or
  deleting anything needs the user's ask.
- Never print secret values (tokens, keys, `/etc/shell-mcp/tokens`,
  credential files); check that they exist, not what they hold.
- Do not stop or restart `shell-mcp` or `cloudflared` on this host, and do
  not flush the nft ruleset or enable `nftables.service` (its config flushes
  the ruleset): any of these cuts off this shell. If the user asks for one of
  them (an upgrade, say), schedule it so this call returns first:
  `systemd-run --on-active=5 systemctl restart shell-mcp`, then check from a
  new call after ~20 s.
- This skill says nothing about what this particular host is or runs, and
  that changes over time. Before changing a host, find out what it is (the
  project's notes, or ask) and check its live state with read-only commands
  (`hostnamectl`, `systemctl --failed`, `df -h`, `free -h`, `ss -ltnp`).

## Lessons that carry over

- After editing a systemd unit: `systemctl daemon-reload`, then restart the
  unit, then `systemctl status <unit> --no-pager` and
  `journalctl -u <unit> --no-pager -n 50`.
- Before editing a config file, copy it next to itself with a timestamp
  (`cp -a f f.bak-$(date +%Y%m%d%H%M%S)`), so a rollback is one `cp`.
- `/tmp` can be RAM (tmpfs): stage large files and long logs in `/var/tmp`.
- A change that should survive a rebuild of the host also belongs in the
  repository that describes the host; a change made only here is lost.
- Rebooting or stopping a cluster node can take services down: only on the
  user's ask, and with the procedure the project gives for it.
"""


def build_skill() -> Any:
    from mcp.extensions.skills.catalog import SkillDefinition

    description = (
        "How to use a shell-mcp root shell: long commands as background jobs, no TTY, "
        "what not to touch, and lessons that carry over between hosts. Read before running commands."
    )
    return SkillDefinition(name="shell", description=description, instructions=SKILL_BODY)


def _audited(fn: Any) -> Any:
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        outcome = "ok"
        try:
            result = await fn(*args, **kwargs)
            if isinstance(result, dict) and "status" in result:
                outcome = f"ok {result.get('job_id', '')} {result['status']}".strip()
            return result
        except (ShellError, ValueError, LookupError) as exc:
            outcome = f"refused: {exc}"
            raise ToolError(str(exc)) from None
        except Exception as exc:
            outcome = f"error: {exc!r}"
            log.exception("tool %s failed", fn.__name__)
            raise ToolError(f"{fn.__name__} failed: {exc!r}") from None
        finally:
            logged = dict(kwargs)
            if logged.get("env"):
                logged["env"] = sorted(logged["env"])  # names only
            if logged.get("stdin") is not None:
                logged["stdin"] = f"<{len(logged['stdin'])} chars>"
            entry = {"tool": fn.__name__, "args": logged, "outcome": outcome[:300], "seconds": round(time.monotonic() - started, 2)}
            log.info("call %s", json.dumps(entry, ensure_ascii=False, default=str))

    return wrapper


def build_mcp() -> Any:
    from mcp.extensions.skills.server import Skills
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    mcp = MCPServer(name=NAME, instructions=INSTRUCTIONS, extensions=[Skills(build_skill())])
    for fn in READ_TOOLS:
        mcp.add_tool(_audited(fn), annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    for fn in WRITE_TOOLS:
        mcp.add_tool(_audited(fn), annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    return mcp


# ---------- HTTP: bearer auth in front of the MCP app ----------


class Tokens:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.mtime = -1.0
        self.values: list[bytes] = []

    def current(self) -> list[bytes]:
        try:
            st = self.path.stat()
        except OSError:
            self.values = []
            return self.values
        if st.st_mtime != self.mtime:
            lines = [l.strip() for l in self.path.read_text(encoding="utf-8").splitlines()]
            vals = [l for l in lines if l and not l.startswith("#")]
            short = [v for v in vals if len(v) < 32]
            if short:
                log.warning("ignoring %d token(s) shorter than 32 characters", len(short))
            self.values = [v.encode() for v in vals if len(v) >= 32]
            self.mtime = st.st_mtime
        return self.values

    def ok(self, header: str | None) -> bool:
        if not header or not header.lower().startswith("bearer "):
            return False
        given = header[7:].strip().encode()
        valid = False
        for t in self.current():
            valid |= hmac.compare_digest(given, t)
        return valid


def build_app(mcp: Any, tokens: Tokens) -> Any:
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = ["127.0.0.1:*", "localhost:*", *EXTRA_HOSTS]
    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=False)
        if "*" in EXTRA_HOSTS
        else TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=[])
    )
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=security
    )

    async def app(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            if scope["path"] == "/healthz":
                body = json.dumps({"ok": True, "name": NAME}).encode()
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"").decode("latin-1")
            if not tokens.ok(auth):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await inner(scope, receive, send)

    return app


async def janitor() -> None:
    while True:
        try:
            _reap()
            removed = await asyncio.to_thread(cleanup)
            if removed:
                log.info("deleted %d old jobs", removed)
        except Exception:  # noqa: BLE001
            log.exception("cleanup failed")
        await asyncio.sleep(600)


async def serve() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    logging.getLogger("mcp").setLevel(logging.WARNING)
    tokens = Tokens(TOKEN_FILE)
    if not tokens.current():
        raise SystemExit(f"no usable token in {TOKEN_FILE} (one per line, at least 32 characters)")
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    JOBS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    mcp = build_mcp()
    app = build_app(mcp, tokens)
    log.info("shell-mcp %s on %s:%d, launcher=%s, wait=%gs", NAME, HOST, PORT, "systemd" if _use_systemd() else "direct", WAIT_SECONDS)
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level="warning", lifespan="on"))
    task = asyncio.create_task(janitor())
    try:
        await server.serve()
    finally:
        task.cancel()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run-job":
        sys.exit(run_job(Path(sys.argv[2])))
    asyncio.run(serve())
