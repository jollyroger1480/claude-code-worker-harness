"""The wait guard: endless pgrep loops and long foreground sleeps."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

NAME = "no-self-matching-wait-loops.py"
HERE = Path(__file__).resolve().parent
HOOK = next(p for p in (HERE / NAME, HERE.parent / "hooks/guards" / NAME) if p.exists())


def run(command, env=None, tool=None, **data):
    call = {"tool_name": "Bash", "tool_input": {"command": command, **(tool or {})}, **data}
    clean = {k: v for k, v in os.environ.items() if k not in ("SWARM_LEAF", "SWARM_DEPTH", "HARNESS_ALLOW_SLEEP")}
    return subprocess.run([sys.executable, "-I", str(HOOK)], input=json.dumps(call),
                          capture_output=True, text=True, env={**clean, **(env or {})}).returncode


@pytest.mark.parametrize("command", [
    "sleep 10", "sleep 5m; tail x.log", "make; sleep 30 && cat log", "for i in 1 2; do sleep 15; done",
    "while true; do\n  sleep 60\ndone", "(sleep 20)", "sleep 8 8", "if x; then sleep 12; fi", "sleep 30 2>/dev/null",
    "sleep 30  # wait", "cat <<E\nhi\nE\nsleep 30", "sleep 0.5h",
    "until ! pgrep -f 'job.py'; do sleep 1; done",
])
def test_refused(command):
    assert run(command) == 2


@pytest.mark.parametrize("command", [
    "sleep 9", "sleep 0.5", "until curl -s x; do sleep 2; done", "echo 'sleep 60'", "grep -n \"; sleep 60\" f",
    "cat > x.sh <<'E'\nsleep 600\nuntil ! pgrep -f job; do sleep 1; done\nE\nbash -n x.sh", "sleep 60 &",
    "nohup bash -c 'x' & sleep 30", "ls  # sleep 60", "HARNESS_ALLOW_SLEEP=1 sleep 30", "man sleep",
    "git commit -m 'no; sleep 30'", "sleep $N", "until ! pgrep -f '[j]ob.py'; do sleep 1; done",
])
def test_let_through(command):
    assert run(command) == 0


def test_background_and_workers_may_sleep():
    assert run("sleep 60", tool={"run_in_background": True}) == 0
    assert run("sleep 60", agent_id="a1") == 0
    assert run("sleep 60", env={"SWARM_LEAF": "1"}) == 0
