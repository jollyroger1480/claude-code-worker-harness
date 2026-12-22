#!/usr/bin/env python3
"""ssh ProxyCommand for a WSL distro on a Windows worker.

Runs one `sshd -i` inside WSL per connection, over the Windows OpenSSH login, so
the WSL side needs no listening port, firewall rule or daemon. On WSL1 a start that
races the instance shutting down makes wsl.exe print "Element not found" (UTF-16)
where the SSH banner should be; this retries until the first bytes are "SSH-".

ssh config:
    Host box-wsl
        User me
        ProxyCommand python3 /path/wsl_ssh_proxy.py box Ubuntu-24.04
        ControlMaster auto
        ControlPersist 15m
        ConnectTimeout 8   # the proxy retries within 7 s, under this (swarm also passes 8)
"""
from __future__ import annotations

import os
import select
import subprocess
import sys
import threading
import time

BANNER = b"SSH-"


def remote_command(distro: str) -> str:
    # The Windows login shell is cmd.exe: keep the inner bash script in double quotes.
    return (f'wsl -d {distro} -u root -- bash -c '
            '"mkdir -p /run/sshd; exec /usr/sbin/sshd -i"')


def pump(src, dst) -> None:
    try:
        while True:
            chunk = os.read(src, 65536)
            if not chunk:
                break
            os.write(dst, chunk)
    except OSError:
        pass
    finally:
        try:
            os.close(dst)
        except OSError:
            pass


def read_banner(fd: int, deadline: float, want: int = len(BANNER)) -> bytes:
    got = b""
    while len(got) < want:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break
        chunk = os.read(fd, want - len(got))
        if not chunk:
            break
        got += chunk
    return got


def connect(argv: list[str], tries: int = 5, wait: float = 1.0, budget: float = 7.0):
    """Start argv until its stdout begins with the SSH banner, all within budget seconds
    (keep it under the client's ConnectTimeout). Returns (proc, first bytes)."""
    deadline = time.monotonic() + budget
    for attempt in range(tries):
        if time.monotonic() >= deadline:
            break
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0)
        head = read_banner(proc.stdout.fileno(), deadline)
        if head == BANNER:
            return proc, head
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()
        if attempt + 1 < tries:
            time.sleep(wait)
    raise SystemExit(f"wsl_ssh_proxy: no SSH banner after {attempt + 1} tries")


def main(args: list[str]) -> int:
    if len(args) != 2:
        print("usage: wsl_ssh_proxy.py WINDOWS_HOST DISTRO", file=sys.stderr)
        return 2
    host, distro = args
    proc, head = connect(["ssh", "-T", "-o", "BatchMode=yes", host, remote_command(distro)])
    os.write(sys.stdout.fileno(), head)
    t = threading.Thread(target=pump, args=(sys.stdin.fileno(), proc.stdin.fileno()), daemon=True)
    t.start()
    pump(proc.stdout.fileno(), sys.stdout.fileno())
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
