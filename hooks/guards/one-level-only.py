#!/usr/bin/env python3
"""Claude Code PreToolUse hook (Bash, Agent, Task): one level of delegation.

Only the leader delegates. A worker does its one job and reports back; it does not start
more workers or sub-agents. If it is stuck, or the job is bigger than the brief, it stops
and tells the leader what it found and what it needs.

A call is a worker's call when:
  - the hook input carries `agent_id` (Claude Code sets it only for sub-agent tool calls), or
  - SWARM_LEAF=1 is in the environment (swarm sets it for every worker it starts, so a
    `claude -p` that swarm launched is a worker too).

For such a call this hook denies:
  - Agent / Task (spawning a sub-agent), and
  - a Bash command that starts a worker in command position: `swarm`, `swarm-openai-chat`,
    `grok-leaf`, `claude -p`, `agy -p`, `gemini -p`, `grok -p`, `codex exec`, or
    `python3 .../swarm.py`. Add your own dispatcher names, comma-separated, in
    HARNESS_LEAF_WORKERS. Text that only mentions them (`grep swarm`, `echo "claude -p"`)
    is allowed.

The leader's own calls are untouched.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys

WORKERS = {"swarm", "swarm-openai-chat", "grok-leaf"}
# A CLI that is a worker only in its one-shot form.
ONE_SHOT = {
    "claude": {"-p", "--print"},
    "agy": {"-p", "--print"},
    "gemini": {"-p", "--prompt"},
    "grok": {"-p", "--prompt"},
    "codex": {"exec"},
}
WRAPPERS = {"nice", "ionice", "timeout", "env", "sudo", "nohup", "setsid", "exec", "command",
            "time", "stdbuf", "xargs", "chrt", "taskset"}
SHELLS = {"sh", "bash", "zsh", "dash"}
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAPPER_ARG = re.compile(r"^(-.*|\d+(\.\d+)?[smhd]?)$")

REASON = (
    "One level only: a worker or sub-agent does not start more workers or sub-agents "
    "(Agent/Task, swarm, claude -p, agy -p and the like). Do the job yourself, or stop and "
    "report back to the leader what you found and what you need."
)


def worker_names() -> set[str]:
    extra = os.environ.get("HARNESS_LEAF_WORKERS", "")
    return WORKERS | {n.strip() for n in extra.split(",") if n.strip()}


def segments(cmd: str) -> list[str]:
    """Split a shell line into simple commands, respecting quotes.

    Separators: ; & | newline ( ) { } and the start of $( or a backtick. Inside double
    quotes only $( and backticks split (they still run); single quotes never split.
    """
    out: list[str] = []
    cur: list[str] = []
    quote = ""
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote == "'":
            cur.append(c)
            if c == "'":
                quote = ""
        elif c == "\\" and i + 1 < n:
            cur.append(cmd[i:i + 2])
            i += 2
            continue
        elif quote == '"':
            if c == '"':
                quote = ""
                cur.append(c)
            elif c == "`" or cmd.startswith("$(", i):
                out.append("".join(cur))
                cur = []
                i += 2 if c == "$" else 1
                continue
            else:
                cur.append(c)
        elif c in "'\"":
            quote = c
            cur.append(c)
        elif cmd.startswith("$(", i):
            out.append("".join(cur))
            cur = []
            i += 2
            continue
        elif c in ";&|\n(){}`":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return [s for s in out if s.strip()]


def starts_worker(cmd: str, _depth: int = 0) -> bool:
    """True when any simple command in `cmd` runs a worker (command position only)."""
    workers = worker_names()
    for seg in segments(cmd):
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        i = 0
        while i < len(toks):
            if ASSIGN.match(toks[i]):
                i += 1
                continue
            if toks[i].rsplit("/", 1)[-1] in WRAPPERS:
                i += 1
                while i < len(toks) and (WRAPPER_ARG.match(toks[i]) or ASSIGN.match(toks[i])):
                    i += 1
                continue
            break
        if i >= len(toks):
            continue
        base = toks[i].rsplit("/", 1)[-1]
        args = toks[i + 1:]
        if base in workers:
            return True
        if base in ONE_SHOT and any(a in ONE_SHOT[base] for a in args):
            return True
        if re.match(r"^python[0-9.]*$", base):
            rest = [a for a in args if not a.startswith("-")]
            if rest and rest[0].rsplit("/", 1)[-1] in workers | {"swarm.py"}:
                return True
        if base in SHELLS and "-c" in args and _depth < 3:
            k = args.index("-c")
            if k + 1 < len(args) and starts_worker(args[k + 1], _depth + 1):
                return True
    return False


def is_leaf(data: dict) -> bool:
    return bool(data.get("agent_id")) or os.environ.get("SWARM_LEAF") == "1"


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        data = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(data, dict) or not is_leaf(data):
        return 0
    tool = data.get("tool_name")
    if tool in ("Agent", "Task"):
        blocked = True
    elif tool == "Bash":
        blocked = starts_worker(str((data.get("tool_input") or {}).get("command") or ""))
    else:
        blocked = False
    if blocked:
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }}, sys.stdout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # a broken guard must never block the session
        sys.stderr.write(f"one-level-only guard error: {exc}\n")
        sys.exit(0)
