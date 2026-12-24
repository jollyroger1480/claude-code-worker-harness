#!/usr/bin/env python3
"""Claude Code status line: model, then each worker this PC is running right now, by harness.

The built-in task row only names Claude subagents; jobs started from a shell (swarm, or a harness
run by hand) are invisible there. One `ps` snapshot, no other I/O beyond the swarm config (for
remote host names). Never fails.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

NAMES = {"devin": "Devin", "agentastic": "Agentastic", "agy": "agy", "grok": "Grok", "hermes": "Hermes",
         "freellm": "FreeLLM", "gemini": "Gemini", "claude": "Claude"}
# A harness run by hand counts only as a one-shot job, not as an open chat window.
ONE_SHOT = {"devin": {"-p", "--print"}, "agentastic": {"exec"}, "agy": {"-p", "--print", "--prompt"},
            "grok": {"-p", "--prompt"}, "hermes": {"-q", "-Q", "--query"}}
RUNNERS = re.compile(r"^(python[\d.]*|bash|sh|node|env)$")


def hosts() -> set:
    try:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        path = Path(os.environ.get("SWARM_CONFIG") or Path(base) / "swarm" / "swarm.json")
        workers_cfg = json.loads(path.read_text())["workers"]
        return {w["host"] for w in workers_cfg.values() if w.get("host")}
    except Exception:
        return set()


def snapshot() -> str:
    return subprocess.run(["ps", "-eo", "pid=,ppid=,etimes=,args="], capture_output=True, text=True, timeout=5).stdout


def parse(text: str) -> dict:
    procs = {}
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and all(p.isdigit() for p in parts[:3]):
            procs[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3].split())
    return procs


def program(argv: list) -> tuple[str, list]:
    """(program name, its arguments), looking through `python3 script` and `bash script`."""
    if len(argv) > 1 and RUNNERS.match(os.path.basename(argv[0])) and not argv[1].startswith("-"):
        argv = argv[1:]
    return os.path.basename(argv[0]), argv[1:]


def harness(name: str) -> str:
    base = re.sub(r"[-.].*$", "", name)  # agy-wsl1, devin-free
    return base if base in NAMES else ""


def flag(args: list, *names: str) -> str:
    return next((args[i + 1] for i, a in enumerate(args[:-1]) if a in names), "")


def workers(procs: dict, remote_hosts: set) -> list:
    """[(label, age in seconds)], one row per running job."""
    kids: dict = {}
    for pid, (ppid, _, _) in procs.items():
        kids.setdefault(ppid, []).append(pid)
    rows, used = [], set()

    def found(pid: int) -> list:
        """The topmost harness runs below pid."""
        out = []
        for kid in kids.get(pid, []):
            _, age, argv = procs[kid]
            name, args = program(argv)
            label = NAMES.get(harness(name), "")
            if name == "ssh":
                host = next((a for a in args if a in remote_hosts), "")
                hit = re.search(r"/(claude|agy)\b", " ".join(args))
                label = f"{NAMES[hit[1]]}@{host}" if host and hit else ""
            out += [(label, age)] if label else found(kid)
        return out

    def mark(pid: int) -> None:
        used.add(pid)
        for kid in kids.get(pid, []):
            mark(kid)

    for pid, (_, age, argv) in procs.items():
        name, args = program(argv)
        if name in ("swarm", "swarm.py") and pid not in used:
            kind = flag(args, "-k", "--kind")
            rows += [(f"{label} {kind}".strip(), a) for label, a in found(pid) or [("swarm", age)]]
            mark(pid)
    for pid, (_, age, argv) in procs.items():
        name, args = program(argv)
        tool = harness(name)
        if pid not in used and ONE_SHOT.get(tool, set()) & set(args):
            rows.append((NAMES[tool], age))
            mark(pid)
    return rows


def age_text(s: int) -> str:
    return f"{s // 3600}h{s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


def line(model: str, rows: list) -> str:
    groups: dict = {}
    for label, age in rows:
        groups.setdefault(label, []).append(age)
    text = "  ".join(f"{k} x{len(v)} ({age_text(max(v))})" for k, v in groups.items())
    return f"{model or 'Claude'} | free workers:  {text or 'none'}"


def main() -> None:
    model = ""
    try:
        model = (json.load(sys.stdin).get("model") or {}).get("display_name", "")
    except Exception:
        pass
    try:
        print(line(model, workers(parse(snapshot()), hosts())))
    except Exception as e:
        print(f"{model or 'Claude'} | free workers:  unknown ({type(e).__name__})")


if __name__ == "__main__":
    main()
