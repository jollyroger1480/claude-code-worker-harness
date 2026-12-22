#!/usr/bin/env python3
"""PreToolUse hook for Claude Code (Bash, Agent, Task) and Antigravity agy (run_command,
invoke_subagent): one level of delegation.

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

The same file guards agy. Its hook input carries `toolCall` instead of `tool_name`; a call
is a worker's call when SWARM_LEAF=1 or AGY_HARNESS_LEAF=1 is set, or when it comes from an
agy sub-agent (`conversationId` differs from `rootConversationId`). For such a call it denies
`invoke_subagent` and a `run_command` that starts a worker, in agy's {"decision": "deny"}
shape. Extra names in AGY_HARNESS_LEAF_WORKERS count too.

Standalone: stdlib only, no other harness file needed, so `swarm --setup-host` can ship it to
a leaf host. The leader's own calls are untouched.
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
WRAPPER_ARG = re.compile(r"^\d+(\.\d+)?[smhd]?$")
# Wrapper options that take a value (`sudo -u me cmd`), and plain arguments a wrapper takes
# before its command (`timeout 5m cmd`, `taskset 0x3 cmd`, `chrt 10 cmd`).
WRAPPER_OPTS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-T", "-U", "--user", "--group", "--host",
             "--prompt", "--chdir", "--role", "--type", "--command-timeout", "--other-user", "--close-from"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "xargs": {"-a", "-I", "-n", "-P", "-d", "-E", "-L", "-s", "--arg-file", "--delimiter", "--max-args",
              "--max-procs", "--max-lines", "--max-chars", "--eof"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--pgid", "--uid"},
    "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "exec": {"-a"},
}
WRAPPER_POSITIONAL = {"timeout": 1, "taskset": 1, "chrt": 1}
# Shell keywords that can stand before a command (`do cmd`, `then cmd`, `! cmd`).
SHELL_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!"}
SHELL_C = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
REDIRECT = re.compile(r"^[0-9]*(?:[<>]+&?|&>>?)(\S*)$")
HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([A-Za-z0-9_.+-]+))")

REASON = (
    "One level only: a worker or sub-agent does not start more workers or sub-agents "
    "(Agent/Task, swarm, claude -p, agy -p and the like). Do the job yourself, or stop and "
    "report back to the leader what you found and what you need."
)


def worker_names() -> set[str]:
    extra = os.environ.get("HARNESS_LEAF_WORKERS", "") + "," + os.environ.get("AGY_HARNESS_LEAF_WORKERS", "")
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


def strip_heredocs(cmd: str) -> str:
    """Drop here-document bodies (`<<WORD` up to the line equal to WORD); they are data, not commands.

    A body with no closing line is kept, so a stray `<<` never hides the rest of the command.
    """
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    quote, arith = "", 0
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote:
            out.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(cmd[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            quote = c
        elif cmd.startswith("((", i):
            arith += 1
            out.append("((")
            i += 2
            continue
        elif cmd.startswith("))", i) and arith:
            arith -= 1
            out.append("))")
            i += 2
            continue
        elif cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif cmd.startswith("<<", i) and not arith:
            m = HEREDOC.match(cmd, i)
            if m:
                word = next(g for g in m.groups()[1:] if g is not None)
                pending.append((word, m.group(1) == "-"))
                out.append(m.group(0))
                i = m.end()
                continue
        elif c == "\n" and pending:
            j, closed = i + 1, True
            for word, dash in pending:
                while True:
                    if j >= n:
                        closed = False
                        break
                    e = cmd.find("\n", j)
                    e = n if e < 0 else e
                    line, j = cmd[j:e], e + 1
                    if (line.lstrip("\t") if dash else line) == word:
                        break
                if not closed:
                    break
            pending = []
            if closed:
                out.append("\n")
                i = j
                continue
        out.append(c)
        i += 1
    return "".join(out)


def starts_worker(cmd: str, _depth: int = 0) -> bool:
    """True when any simple command in `cmd` runs a worker (command position only)."""
    workers = worker_names()
    for seg in segments(strip_heredocs(cmd)):
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        i, lookup, nested = 0, False, []
        while i < len(toks) and not lookup:
            t = toks[i]
            if ASSIGN.match(t) or t in SHELL_KEYWORDS:
                i += 1
                continue
            r = REDIRECT.match(t)
            if r:
                i += 1 if r.group(1) else 2
                continue
            w = t.rsplit("/", 1)[-1]
            if w not in WRAPPERS:
                break
            i += 1
            opts, pos = WRAPPER_OPTS.get(w, set()), WRAPPER_POSITIONAL.get(w, 0)
            while i < len(toks):
                a = toks[i]
                if a == "--":
                    i += 1
                    break
                if w == "command" and re.match(r"^-[A-Za-z]*[vV]", a):
                    lookup = True  # `command -v name` only looks the name up
                    break
                if w == "env" and a in ("-S", "--split-string") and i + 1 < len(toks):
                    nested.append(toks[i + 1])
                    i += 2
                    continue
                if a in opts:
                    i += 2
                    continue
                if (a.startswith("-") and a != "-") or ASSIGN.match(a) or (not pos and WRAPPER_ARG.match(a)):
                    i += 1
                    continue
                break
            i += pos
        if lookup:
            continue
        if _depth < 3 and any(starts_worker(n, _depth + 1) for n in nested):
            return True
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
        if base == "eval" and _depth < 3 and starts_worker(" ".join(args), _depth + 1):
            return True
        if base in SHELLS and _depth < 3:
            k = next((j for j, a in enumerate(args) if SHELL_C.match(a)), -1)
            if 0 <= k < len(args) - 1 and starts_worker(args[k + 1], _depth + 1):
                return True
    return False


def is_leaf(data: dict) -> bool:
    return bool(data.get("agent_id")) or os.environ.get("SWARM_LEAF") == "1"


AGY_REASON = (
    "One level only: a worker or sub-agent does not start more workers or sub-agents "
    "(invoke_subagent, swarm, agy -p, claude -p and the like). Do the job yourself, or stop and "
    "report back to the leader what you found and what you need."
)


def agy_is_leaf(data: dict) -> bool:
    """agy: a swarm-launched job (SWARM_LEAF / AGY_HARNESS_LEAF) or a sub-agent conversation."""
    if os.environ.get("SWARM_LEAF") == "1" or os.environ.get("AGY_HARNESS_LEAF") == "1":
        return True
    conv, root = data.get("conversationId"), data.get("rootConversationId")
    return bool(conv and root and conv != root)


def agy_main(data: dict) -> int:
    call = data.get("toolCall") or {}
    if not isinstance(call, dict) or not agy_is_leaf(data):
        return 0
    name = call.get("name")
    args = call.get("args") or {}
    command = str(args.get("CommandLine") or "") if isinstance(args, dict) else ""
    if name == "invoke_subagent" or (name == "run_command" and starts_worker(command)):
        json.dump({"decision": "deny", "reason": AGY_REASON}, sys.stdout)
        sys.stdout.write("\n")
    return 0


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        data = json.loads(raw)
    except ValueError:
        return 0
    if isinstance(data, dict) and "toolCall" in data:
        return agy_main(data)
    if not isinstance(data, dict) or not is_leaf(data):
        return 0
    tool = data.get("tool_name")
    if tool in ("Agent", "Task"):
        blocked = True
    elif tool == "Bash":
        tool_input = data.get("tool_input") or {}
        blocked = isinstance(tool_input, dict) and starts_worker(str(tool_input.get("command") or ""))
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
