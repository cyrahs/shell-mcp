# shell-mcp

One small MCP server per Linux host that runs shell commands, as SSH would. It
listens on a private address of its own on a dummy interface (`shellmcp0`,
port 8765, firewalled to the host itself) and has no public hostname: a
cloudflared on the same host connects it to Cloudflare Zero Trust as a private
hostname, and a Cloudflare MCP server portal reaches it through Gateway.

```
MCP portal -> Gateway -> Cloudflare Tunnel -> cloudflared on the host
  -> <private address>:8765  server.py    bearer, host check, skill, call log
```

It runs as root and does whatever root can do. Give it only to clients you would
give root SSH.

## What it does

| Tool | Group | What it does |
| --- | --- | --- |
| `run_command` | write | Runs `bash -c <command>` (cwd, extra env, stdin, optional max runtime). Waits up to `SHELL_MCP_WAIT_SECONDS` (45 s); if the command is still running it returns `status: running` and a `job_id`, and the command keeps going. |
| `kill_job` | write | TERM (or INT/HUP/KILL) to the job's process group, waits up to 10 s, returns the status. |
| `get_job` | read | Status, exit code and the end of stdout/stderr; `wait_seconds` (≤ 55) long-polls until it ends. |
| `read_output` | read | A byte range of stdout or stderr (`offset`, negative = from the end, `limit`), with `next_offset` for paging. |
| `list_jobs` | read | Recent jobs, newest first, filter running/finished. |

Read tools carry `readOnlyHint`, write tools `destructiveHint`, so they can be
switched on and off as groups in the portal and in the client. Every call is
logged to the journal with its arguments (of env values and stdin, only names
and length).

Job states: `starting`, `running`, `exited` (with `exit_code`), `killed`
(after `kill_job`), `timed_out` (hit `max_runtime_seconds`), `lost` (the
runner died without an exit code, e.g. a reboot).

### Skill

The server also serves one skill, `shell`, through the MCP Skills extension
(`io.modelcontextprotocol/skills`: `skills/list`, `skills/get`,
`resources/read` of `skill://shell/SKILL.md`). The Cloudflare MCP portal
passes it through and prefixes it with the server id. Its text is `SKILL_BODY`
in `server.py`: how to use this server and lessons that carry over from host to
host. It is the same on every host and says nothing about any of them.

### How jobs run

Each command gets a directory `/var/lib/shell-mcp/jobs/<id>/` (0700) with
`job.json`, `stdout`, `stderr`, `runner.json` and, at the end, `status.json`.
A runner process (`server.py --run-job DIR`) starts the command in its own
process group, copies its output to the files (capped at 100 MiB per stream;
the rest is counted, not kept) and writes the exit status.

As root under systemd, every runner is its own transient unit
`shell-mcp-job-<id>` (`systemd-run --collect`, `KillMode=process`), so jobs
survive `systemctl restart shell-mcp`, and `nohup x >log 2>&1 &` inside a
command outlives it like after an SSH logout. `kill_job` signals the process
group and everything else left in the job's unit. Finished jobs are deleted
after 72 h.

Limits: a background process that keeps the command's stdout open delays the
result by 2 s and its later output is not captured, so redirect it. No TTY, so
interactive programs (`top`, `vim`, password prompts) don't work; use batch
flags.

## Install

Needs root, systemd, nftables, iproute2, the kernel's `dummy` driver and Python
3.11 or newer with `venv`. Name, address and hostname are given at install time
and are not in this repo. The address is one unused private IPv4 per host.

```sh
git clone https://github.com/cyrahs/shell-mcp && cd shell-mcp

# optional: bring your own bearer token (one per line, 32 characters or more)
#   install -d -m 700 /etc/shell-mcp; (umask 077; cat > /etc/shell-mcp/tokens)
./install.sh --check --name shell-HOST --address <private IPv4> --host <private hostname>   # changes nothing
./install.sh         --name shell-HOST --address <private IPv4> --host <private hostname>   # --new-token makes one
/opt/shell-mcp/venv/bin/python check.py --restart
```

| File | What it does |
| --- | --- |
| `install.sh` | Checks first, then code and venv in `/opt/shell-mcp`, settings in `/etc/shell-mcp`, the unit, and checks on the running service. Stops on the first error, never prints the token, never changes an existing token or `env`, safe to run again. |
| `check.py` | Calls the installed service the way the portal does. |
| `uninstall.sh` | Removes the service, its nft table and its interface. Keeps the token and settings unless `--purge`. |
| `smoke_test.py` | Tests `server.py` alone in a temp dir and on a free port. |
| `env.example` | All settings. |

`install.sh` never enables `nftables.service`, whose config flushes every other
rule. The rules of `shell-mcp.nft` are a table of their own.

### Debian, Ubuntu

`apt-get install -y python3-venv nftables`. Cloud kernels may keep the dummy
driver in a package of its own (Ubuntu: `linux-modules-extra-$(uname -r)`).

### RHEL 10 and relatives

- `dnf install -y nftables` if `nft` is missing. The system Python (3.12) has
  `venv`. If another Python is first on the PATH it does not matter: the script
  uses `/usr/bin/python3` unless told otherwise.
- **firewalld** needs no change: it trusts `lo` and manages only its own table.
- **SELinux** stays enforcing. `install.sh` runs `restorecon` on what it
  installs. If the service does not start:

  ```sh
  systemctl status shell-mcp --no-pager            # which ExecStartPre or ExecStart failed
  ausearch -m avc,user_avc -ts recent              # the denial: which program, which path
  ls -Z /opt/shell-mcp /etc/shell-mcp /etc/systemd/system/shell-mcp.service
  restorecon -RvF /opt/shell-mcp /etc/shell-mcp /etc/systemd/system/shell-mcp.service
  ```

  Expected labels: `usr_t` under `/opt/shell-mcp` (`bin_t` in `venv/bin`),
  `etc_t` under `/etc/shell-mcp`, `systemd_unit_file_t` for the unit. A file
  that was moved (`mv`) into place keeps its old label, which `restorecon`
  fixes. If a denial remains with the right labels, look into that denial; do
  not turn SELinux off for it.

### Cloudflare

1. A remotely managed tunnel for the host, without public hostnames.
2. cloudflared on the host, from <https://pkg.cloudflare.com/>:

   ```sh
   # Debian, Ubuntu: apt-get install -y cloudflared, after adding the package repo
   # RHEL:
   curl -fsSL https://pkg.cloudflare.com/cloudflared.repo -o /etc/yum.repos.d/cloudflared.repo
   dnf install -y cloudflared

   # the connector token goes to /etc/cloudflared/shell-tunnel-token (0600), without echoing it
   install -m 644 cloudflared-shell.service /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now cloudflared-shell
   journalctl -u cloudflared-shell --no-pager | grep -c Registered     # 4
   ```

   If the network lets QUIC out over IPv4 only, add `--edge-ip-version 4`
   between `tunnel` and `run`.
3. A DNS-only A record from the private hostname to the host's shell address.
   cloudflared asks the first nameserver in `/etc/resolv.conf` and ignores
   `/etc/hosts`. If that resolver drops private addresses in public names, add
   `--dns-resolver-addrs 1.1.1.1:53` after `run`. Gateway refuses 127.0.0.1.
4. A hostname route for that name on the tunnel.
5. An MCP server in the portal: `http://<private hostname>:8765/mcp`, traffic
   through Gateway on, bearer auth with the token. Server ids can't contain
   underscores. The portal ends a call after 60 s, hence the 45 s.

## Operating it

- **Update:** `git checkout <commit> && ./install.sh`. Settings and token stay,
  running jobs go on, the shell is away for a few seconds. It can run through
  this server's own `run_command`. To go back, do the same with the older
  commit.
- **Rotate the token:** add the new line to `/etc/shell-mcp/tokens`, update the
  clients, delete the old line. The file is read again when it changes.
- **See jobs:** `systemctl list-units 'shell-mcp-job-*'`.
- **New package versions:** change `requirements.txt`, then run the command in
  the header of `requirements.lock`.

## Tests

`python smoke_test.py` needs only the packages in `requirements.lock`; `--real`
adds a 50 s command. CI runs it on Python 3.11 to 3.14 and installs, checks,
updates and removes the service on Ubuntu 24.04 and in an AlmaLinux 10
container (`tests/install_test.sh`). SELinux in enforcing mode is not covered
there.
