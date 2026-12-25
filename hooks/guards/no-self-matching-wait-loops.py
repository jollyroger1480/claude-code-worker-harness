#!/usr/bin/env python3
"""PreToolUse(Bash): refuse waits that never end or that hold up the whole session.

1. `until ! pgrep -f "job"; do sleep N; done` matches its own shell, because
   pgrep -f reads full command lines and the loop's command line holds the
   pattern. Such loops can sit for hours after their jobs end.
2. A foreground `sleep` of 10 s or more in the main session: nothing else can
   happen meanwhile, and a background job reports by itself when it ends.
   Workers may sleep (nobody waits for them), and so may anything detached.
   HARNESS_ALLOW_SLEEP=1, in the environment or before the command, lets one through.

Text that a heredoc writes to a file is not a command and is not looked at.
"""
import json, os, re, sys

LOOP = re.compile(
    r"\b(?:until|while)\b[^;\n]*?\bpgrep\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*f[A-Za-z]*\s+"
    r"(?:-[A-Za-z]+\s+)*(\"[^\"]*\"|'[^']*'|\S+)"
)
LONGEST = 10
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n.*?^\t*\2[ \t]*$", re.S | re.M)
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)
COMMENT = re.compile(r"(?:^|(?<=\s))#[^\n]*")
SLEEP = re.compile(
    r"(?:^|[;&|(\n{]|\b(?:do|then|else)\s)\s*(?:command\s+)?"
    r"sleep((?:\s+\d*\.?\d+[smhd]?)+)(?=\s*(?:$|[;&|)\n}<>#]|\d>))"
)
DETACHED = re.compile(r"\b(?:nohup|setsid|systemd-run|capjob|HARNESS_ALLOW_SLEEP=1)\b")


def long_sleep(text: str) -> str:
    """The first foreground `sleep` of LONGEST seconds or more, as written; "" when there is none."""
    if DETACHED.search(text):
        return ""
    text = COMMENT.sub("", QUOTED.sub("Q", text))
    for m in SLEEP.finditer(text):
        if re.match(r"\s*&(?!&)", text[m.end():]):      # sleep 60 &
            continue
        total = sum(float(n) * UNITS[u] for n, u in re.findall(r"(\d*\.?\d+)([smhd]?)", m.group(1)))
        if total >= LONGEST:
            return "sleep" + m.group(1)
    return ""


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    if data.get("tool_name") != "Bash":
        return 0
    tool = data.get("tool_input") or {}
    cmd = HEREDOC.sub(r"\3", tool.get("command") or "")
    for m in LOOP.finditer(cmd):
        pattern = m.group(1)
        if "[" in pattern:      # bracket pattern cannot match its own shell
            continue
        sys.stderr.write(
            "Blocked: this wait loop uses `pgrep -f " + pattern + "`, which matches "
            "the loop's own shell, so it never ends and leaves a stuck shell.\n"
            "Use one of these instead:\n"
            "  - start the job with run_in_background and wait for its completion notice;\n"
            "  - wait on the PID: tail --pid=$PID -f /dev/null\n"
            "  - a pattern that cannot match itself, e.g. pgrep -f \"[m]yjob.py --flag\"\n"
        )
        return 2
    worker = data.get("agent_id") or any(os.environ.get(k) for k in ("SWARM_LEAF", "SWARM_DEPTH", "HARNESS_ALLOW_SLEEP"))
    if not worker and not tool.get("run_in_background") and (found := long_sleep(cmd)):
        sys.stderr.write(
            f"Blocked: `{found}` in the foreground holds up the whole session.\n"
            "Use one of these instead:\n"
            "  - run_in_background: true on this same command, and go on with other work;\n"
            "  - Monitor for a log line or an event, or an `until` loop in the background;\n"
            "  - HARNESS_ALLOW_SLEEP=1 before the command when it really must wait here.\n"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
