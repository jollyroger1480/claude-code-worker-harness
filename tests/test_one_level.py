#!/usr/bin/env python3
"""One level of delegation: sub-agents and swarm workers do not start more workers."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "guards" / "one-level-only.py"
AGENTS = ROOT / "agents"

_spec = importlib.util.spec_from_file_location("one_level_only", HOOK)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def run_hook(payload: dict, env: dict | None = None) -> dict:
    e = {k: v for k, v in os.environ.items() if k not in ("SWARM_LEAF", "HARNESS_LEAF_WORKERS")}
    e.update(env or {})
    out = subprocess.run([sys.executable, "-I", str(HOOK)], input=json.dumps(payload),
                         capture_output=True, text=True, env=e, check=True).stdout
    return json.loads(out)["hookSpecificOutput"] if out.strip() else {}


def bash(cmd: str, agent_id: str | None = "a1") -> dict:
    p: dict = {"tool_name": "Bash", "tool_input": {"command": cmd}}
    if agent_id:
        p.update(agent_id=agent_id, agent_type="opus-worker")
    return p


class StartsWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("HARNESS_LEAF_WORKERS", None)

    def test_worker_in_command_position(self) -> None:
        for cmd in (
            'cd x && swarm -k code "hi"',
            "nice -n 10 timeout 300 swarm -w agy hi",
            "timeout 5m swarm hi",
            'out=$(claude -p "hi")',
            'echo "result: $(claude -p hi)"',
            "echo `agy -p hi`",
            "FOO=1 ~/.local/bin/swarm --batch jobs.jsonl",
            "python3 ./swarm/swarm.py --probe",
            "agy -p hello",
            "gemini --prompt hello",
            "codex exec 'fix the test'",
            "grok-leaf 'name ten colours'",
            "bash -c 'swarm -k read x'",
            "ls | xargs -n 1 swarm",
            "(swarm hi)",
        ):
            self.assertTrue(guard.starts_worker(cmd), cmd)

    def test_mentions_are_not_calls(self) -> None:
        for cmd in (
            "ls ~/.local/bin/swarm; grep swarm_hint f.py",
            'echo "run swarm later"',
            'grep -E "swarm|claude -p|agy" notes.md',
            "claude --version; agy --version",
            "git log --grep=swarm",
            "python3 -m pytest -q tests",
            "cat swarm/swarm.py",
            "echo 'out=$(claude -p hi)'",
        ):
            self.assertFalse(guard.starts_worker(cmd), cmd)

    def test_extra_worker_names(self) -> None:
        os.environ["HARNESS_LEAF_WORKERS"] = "my-dispatch, other"
        try:
            self.assertTrue(guard.starts_worker("my-dispatch do it"))
        finally:
            del os.environ["HARNESS_LEAF_WORKERS"]
        self.assertFalse(guard.starts_worker("my-dispatch do it"))


class HookTests(unittest.TestCase):
    def test_subagent_worker_call_denied(self) -> None:
        out = run_hook(bash("swarm -k code hi"))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("One level only", out["permissionDecisionReason"])
        self.assertIn("report back to the leader", out["permissionDecisionReason"])

    def test_subagent_harmless_command_allowed(self) -> None:
        self.assertEqual(run_hook(bash("git status")), {})

    def test_leader_untouched(self) -> None:
        self.assertEqual(run_hook(bash("swarm -k code hi", agent_id=None)), {})
        self.assertEqual(run_hook({"tool_name": "Agent", "tool_input": {"prompt": "x"}}), {})

    def test_subagent_cannot_spawn_subagent(self) -> None:
        for tool in ("Agent", "Task"):
            out = run_hook({"tool_name": tool, "agent_id": "a1", "tool_input": {"prompt": "x"}})
            self.assertEqual(out["permissionDecision"], "deny", tool)

    def test_swarm_launched_session_is_a_leaf(self) -> None:
        leaf = {"SWARM_LEAF": "1"}
        self.assertEqual(run_hook(bash("claude -p hi", agent_id=None), leaf)["permissionDecision"], "deny")
        self.assertEqual(run_hook({"tool_name": "Agent", "tool_input": {"prompt": "x"}}, leaf)["permissionDecision"], "deny")
        self.assertEqual(run_hook(bash("ls", agent_id=None), leaf), {})

    def test_agy_hook_format(self) -> None:
        def agy(name: str, cmd: str = "", env: dict | None = None, conv: tuple | None = None) -> dict:
            p: dict = {"toolCall": {"name": name, "args": {"CommandLine": cmd}}}
            if conv:
                p.update(conversationId=conv[0], rootConversationId=conv[1])
            e = {k: v for k, v in os.environ.items() if k not in ("SWARM_LEAF", "AGY_HARNESS_LEAF")}
            e.update(env or {})
            out = subprocess.run([sys.executable, "-I", str(HOOK)], input=json.dumps(p),
                                 capture_output=True, text=True, env=e, check=True).stdout
            return json.loads(out) if out.strip() else {}
        self.assertEqual(agy("invoke_subagent", env={"AGY_HARNESS_LEAF": "1"})["decision"], "deny")
        self.assertEqual(agy("run_command", "claude -p hi", env={"SWARM_LEAF": "1"})["decision"], "deny")
        self.assertEqual(agy("run_command", "swarm x", conv=("child", "root"))["decision"], "deny")
        self.assertEqual(agy("run_command", "git status", env={"SWARM_LEAF": "1"}), {})
        self.assertEqual(agy("invoke_subagent", conv=("root", "root")), {})

    def test_bad_input_never_blocks(self) -> None:
        for raw in ("", "not json", "[1,2]"):
            res = subprocess.run([sys.executable, "-I", str(HOOK)], input=raw, capture_output=True, text=True)
            self.assertEqual((res.returncode, res.stdout), (0, ""), raw)


class AgentFileTests(unittest.TestCase):
    def test_every_agent_is_a_leaf(self) -> None:
        for path in sorted(AGENTS.glob("*.md")):
            text = path.read_text()
            head = text.split("\n---\n", 1)[0]
            self.assertIn("One level only", text, path.name)
            self.assertIn("report back to the leader", text, path.name)
            if "\ntools:" in head:
                tools = {t.strip() for t in head.split("\ntools:", 1)[1].splitlines()[0].split(",")}
                self.assertFalse(tools & {"Agent", "Task"}, path.name)
            else:
                self.assertIn("disallowedTools: Agent, Task", head, path.name)

    def test_hook_is_wired_in_settings_example(self) -> None:
        cfg = json.loads((ROOT / "settings.example.json").read_text())
        groups = [g for g in cfg["hooks"]["PreToolUse"]
                  if any("one-level-only.py" in h["command"] for h in g["hooks"])]
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0]["matcher"].split("|")), {"Bash", "Agent", "Task"})


# Shell forms that still run a worker, and text that only mentions one.
BYPASS_CASES = {
    "for_do": "for f in a; do swarm hi; done",
    "then": "if true; then swarm hi; fi",
    "else": "if false; then :; else swarm hi; fi",
    "elif": "if false; then :; elif swarm hi; then :; fi",
    "if": "if swarm hi; then :; fi",
    "while": "while swarm hi; do :; done",
    "until": "until swarm hi; do :; done",
    "bang": "! swarm hi",
    "time": "time -p swarm hi",
    "bash_lc": 'bash -lc "swarm hi"',
    "sh_ec": 'sh -ec "swarm hi"',
    "eval": 'eval "swarm hi"',
    "sudo_u": "sudo -u me swarm hi",
    "env_u": "env -u FOO swarm hi",
    "env_S": 'env -S "swarm hi"',
    "taskset_c": "taskset -c 0-3 swarm hi",
    "taskset_mask": "taskset 0x3 swarm hi",
    "xargs_a": "xargs -a f swarm",
    "xargs_I": "xargs -I {} swarm {}",
    "xargs_d_P": "xargs -d , -P 4 swarm",
    "timeout_s_k": "timeout -s KILL -k 5 60 swarm hi",
    "nice_n": "nice -n 5 swarm hi",
    "ionice_c_n": "ionice -c 2 -n 7 swarm hi",
    "chrt_prio": "chrt -r 10 swarm hi",
    "stdbuf_o": "stdbuf -o L -e 0 claude -p hi",
    "redirect_first": ">/dev/null swarm hi",
    "after_heredoc": "cat <<EOF\ndata\nEOF\nswarm hi",
    "arith_shift": "x=$((1<<2))\nswarm hi",
    "unclosed_heredoc": "cat <<EOF\nswarm hi",
}
MENTION_CASES = {
    "command_v": "command -v swarm",
    "command_V": "command -V swarm",
    "heredoc": "cat <<EOF\nswarm hi\nEOF",
    "heredoc_dash": "cat <<-EOF\n\tswarm hi\n\tEOF",
    "heredoc_squote": "cat <<'EOF'\nclaude -p hi\nEOF",
    "heredoc_dquote": 'cat <<"EOF" > f\nswarm hi\nEOF',
}


class ShellFormTests(unittest.TestCase):
    """One test per shell form."""

    def setUp(self) -> None:
        for k in ("HARNESS_LEAF_WORKERS", "AGY_HARNESS_LEAF_WORKERS"):
            os.environ.pop(k, None)


def _add_case(name: str, cmd: str, want: bool) -> None:
    def test(self: unittest.TestCase) -> None:
        self.assertEqual(bool(guard.starts_worker(cmd)), want, cmd)
    setattr(ShellFormTests, f"test_{'worker' if want else 'mention'}_{name}", test)


for _n, _c in BYPASS_CASES.items():
    _add_case(_n, _c, True)
for _n, _c in MENTION_CASES.items():
    _add_case(_n, _c, False)


class OddInputTests(unittest.TestCase):
    def test_non_dict_tool_input_fails_open_quietly(self) -> None:
        p = subprocess.run([sys.executable, "-I", str(HOOK)], capture_output=True, text=True,
                           input=json.dumps({"tool_name": "Bash", "agent_id": "a", "tool_input": ["x"]}))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

if __name__ == "__main__":
    unittest.main()
