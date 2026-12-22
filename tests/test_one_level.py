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


if __name__ == "__main__":
    unittest.main()
