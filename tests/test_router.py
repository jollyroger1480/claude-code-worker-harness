#!/usr/bin/env python3
"""Stdin tests for the model router. No Claude process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "hooks" / "model-router"
GUARD = HOOKS / "guard_agent_model.py"
BUDGET = HOOKS / "context_budget.py"
WAITLOOP = ROOT / "hooks" / "guards" / "no-self-matching-wait-loops.py"
sys.path.insert(0, str(HOOKS))

# Hooks write their once-per-session state here, never in the real home.
STATE = tempfile.mkdtemp(prefix="model-router-test-")

from router_lib import load_routing, workflow  # noqa: E402

POST_ORDER = (
    "commander",
    "execution",
    "architect",
    "review",
    "read",
    "lookup",
    "outsource",
    "deep",  # ours, not the post's
    "code",  # ours, not the post's
)


def run_hook(script: Path, payload: dict) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, MODEL_ROUTER_STATE_DIR=STATE, HOME=STATE)
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def decision(result: subprocess.CompletedProcess[str]) -> dict:
    return json.loads(result.stdout)["hookSpecificOutput"]


class WorkflowTests(unittest.TestCase):
    def test_table_order_matches_the_post(self) -> None:
        rows = workflow(load_routing())
        self.assertEqual(tuple(row["role"] for row in rows), POST_ORDER)
        models = {row["role"]: row.get("model") for row in rows}
        self.assertEqual(models["commander"], "claude-mythos-5-2")
        self.assertEqual(models["execution"], "opus")
        self.assertEqual(models["architect"], "opus")
        self.assertEqual(models["review"], "opus")
        self.assertNotIn("tool", rows[3])
        self.assertEqual(models["read"], "sonnet")
        self.assertEqual(models["lookup"], "haiku")
        self.assertEqual(models["outsource"], "")
        self.assertIn("2122212822138650873", load_routing()["post"])


def agent_front(path: Path) -> dict:
    lines = path.read_text().split("---")[1].strip().splitlines()
    return dict(line.split(":", 1) for line in lines if ":" in line)


class AgentFileTests(unittest.TestCase):
    def test_agent_models_match_routing(self) -> None:
        for row in workflow(load_routing()):
            for name in row.get("subagent_types") or []:
                path = ROOT / "agents" / f"{name}.md"
                if not path.is_file():
                    continue
                self.assertEqual(agent_front(path)["model"].strip(), row["model"], name)

    def test_reviewers_and_cheap_workers_are_read_only(self) -> None:
        for name in ("code-reviewer", "security-reviewer", "quick-worker", "routine-worker"):
            front = agent_front(ROOT / "agents" / f"{name}.md")
            tools = {t.strip() for t in front["tools"].split(",")}
            self.assertFalse(tools & {"Edit", "Write", "NotebookEdit"}, name)
            self.assertNotIn("ocr ", (ROOT / "agents" / f"{name}.md").read_text())
            self.assertIn("Skill", tools, name)

    def test_every_worker_has_the_same_tool_list(self) -> None:
        blocks = set()
        for path in sorted((ROOT / "agents").glob("*.md")):
            text = path.read_text()
            lines = text[text.index("Tools: use these first"):].split("\n\n", 1)[0].splitlines()
            blocks.add("\n".join(line for line in lines if not line.startswith("- Edits:")).strip())
        self.assertEqual(len(blocks), 1)
        block = blocks.pop()
        for tool in ("when they are installed", "ast-grep", "select:mcp__tokensave__", "rtk"):
            self.assertIn(tool, block)

    def test_coding_workers_save_state(self) -> None:
        for name in ("opus-worker", "mythos-worker", "sonnet-worker", "architect"):
            self.assertIn("compaction", (ROOT / "agents" / f"{name}.md").read_text(), name)

    def test_agent_models_are_latest_aliases(self) -> None:
        for path in sorted((ROOT / "agents").glob("*.md")):
            if path.name == "mythos-worker.md":
                continue  # its full id is pinned on purpose and checked against routing.json above
            self.assertIn(agent_front(path)["model"].strip(), {"opus", "sonnet", "haiku"}, path.name)
        self.assertEqual(load_routing()["subagent_model_cap"]["cap_to"], "opus")


class GuardTests(unittest.TestCase):
    def test_any_project_still_gets_a_worker(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/srv/project/scripts",
                "tool_input": {"prompt": "read the notes file"},
            },
        )
        updated = decision(result)["updatedInput"]
        self.assertEqual(updated["subagent_type"], "routine-worker")
        self.assertNotIn("model", updated)

    def test_read_is_assigned_the_named_worker(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {
                    "prompt": "read the markdown doc and summarize it",
                    "model": "claude-sonnet-5-5",
                },
            },
        )
        updated = decision(result)["updatedInput"]
        self.assertEqual(updated["subagent_type"], "routine-worker")
        self.assertNotIn("model", updated)

    def test_execution_beats_a_design_word(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"prompt": "implement the architecture in the schema"},
            },
        )
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "opus-worker")

    def test_design_review_stays_on_architect(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"prompt": "review the architecture and the technical plan"},
            },
        )
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "architect")

    def test_named_reviewer_strips_model_and_is_allowed(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {
                    "subagent_type": "code-reviewer",
                    "prompt": "review this diff",
                    "model": "claude-opus-5-5",
                },
            },
        )
        specific = decision(result)
        self.assertEqual(specific["permissionDecision"], "allow")
        self.assertEqual(specific["updatedInput"]["subagent_type"], "code-reviewer")
        self.assertNotIn("model", specific["updatedInput"])
        self.assertNotIn("ocr", result.stdout)

    def test_review_of_a_patch_is_a_review_not_a_patch_job(self) -> None:
        for prompt, want in (
            ("review this patch from the worker", "code-reviewer"),
            ("code review the changes in hooks/", "code-reviewer"),
            ("security review of the upload handler", "security-reviewer"),
            ("find bugs in the parser", "code-reviewer"),
        ):
            result = run_hook(
                GUARD,
                {
                    "tool_name": "Agent",
                    "cwd": "/tmp",
                    "tool_input": {"subagent_type": "general-purpose", "prompt": prompt},
                },
            )
            self.assertEqual(decision(result)["updatedInput"]["subagent_type"], want, prompt)

    def test_fixing_review_findings_is_execution(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"prompt": "fix the bug in parse_row and patch the test"},
            },
        )
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "opus-worker")

    def test_jobs_that_act_on_a_review_go_to_a_worker_that_can_edit(self) -> None:
        for prompt in (
            "Fix the bugs from the code review in parser.py",
            "Implement the code-review findings",
            "Apply the fixes from the security review",
        ):
            result = run_hook(
                GUARD,
                {"tool_name": "Agent", "cwd": "/tmp",
                 "tool_input": {"subagent_type": "general-purpose", "prompt": prompt}},
            )
            self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "opus-worker", prompt)

    def test_opus_on_a_lookup_is_denied(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Task",
                "cwd": "/tmp",
                "tool_input": {
                    "prompt": "grep the repo and tell me where the config is",
                    "model": "claude-opus-5-5",
                },
            },
        )
        specific = decision(result)
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("quick-worker", specific["permissionDecisionReason"])

    def test_opus_reason_keeps_an_unspecified_spawn(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {
                    "prompt": "do the thing. OPUS-REASON: this one stays on the main worker.",
                    "subagent_type": "general-purpose",
                },
            },
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_unspecified_spawn_goes_to_the_read_worker(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"prompt": "do the thing", "subagent_type": "general-purpose"},
            },
        )
        self.assertEqual(decision(result)["permissionDecision"], "allow")
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "routine-worker")

    def test_named_worker_is_left_alone(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"subagent_type": "quick-worker", "prompt": "check status"},
            },
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_lowtier_is_the_skill_not_a_claude_agent(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {"subagent_type": "lowtier", "prompt": "draft a blurb"},
            },
        )
        self.assertEqual(decision(result)["permissionDecision"], "deny")
        self.assertIn("lowtier", decision(result)["permissionDecisionReason"])


    def test_hard_thinking_never_goes_to_the_read_worker(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {
                    "subagent_type": "general-purpose",
                    "description": "Independent proof review",
                    "prompt": "Solve problem 1 from scratch. Read the status file first, read-only.",
                },
            },
        )
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "opus-worker")

    def test_named_only_workers_are_never_picked_by_keyword(self) -> None:
        for worker in ("mythos-worker", "sonnet-worker"):
            for prompt in ("implement the new kernel", "find the grep status", "review this patch"):
                result = run_hook(GUARD, {"tool_name": "Agent", "cwd": "/tmp",
                                          "tool_input": {"subagent_type": worker, "prompt": prompt}})
                self.assertEqual(result.stdout.strip(), "", (worker, prompt))
                result = run_hook(GUARD, {"tool_name": "Agent", "cwd": "/tmp",
                                          "tool_input": {"subagent_type": "general-purpose", "prompt": prompt}})
                self.assertNotEqual(decision(result)["updatedInput"]["subagent_type"], worker)

    def test_fable_on_a_builtin_is_capped_at_opus(self) -> None:
        for model in ("fable", "claude-fable-5-2", "mythos"):
            result = run_hook(
                GUARD,
                {"tool_name": "Agent", "cwd": "/tmp",
                 "tool_input": {"subagent_type": "Plan", "prompt": "plan it", "model": model}},
            )
            self.assertEqual(decision(result)["updatedInput"]["model"], "opus", model)

    def test_opus_reason_keeps_fable_on_a_builtin(self) -> None:
        result = run_hook(
            GUARD,
            {"tool_name": "Agent", "cwd": "/tmp",
             "tool_input": {"subagent_type": "Plan", "model": "fable",
                            "prompt": "plan it. OPUS-REASON: the hardest design call this week."}},
        )
        self.assertEqual(result.stdout.strip(), "")

    def test_fable_code_job_goes_to_opus_worker_and_says_so(self) -> None:
        result = run_hook(
            GUARD,
            {"tool_name": "Agent", "cwd": "/tmp",
             "tool_input": {"subagent_type": "general-purpose", "model": "claude-fable-5-2",
                            "prompt": "implement the cache layer"}},
        )
        specific = decision(result)
        self.assertEqual(specific["updatedInput"]["subagent_type"], "opus-worker")
        self.assertNotIn("model", specific["updatedInput"])
        self.assertIn("leader", specific["additionalContext"])
        self.assertIn("swarm", specific["additionalContext"])

    def test_opus_on_a_builtin_is_left_alone(self) -> None:
        result = run_hook(
            GUARD,
            {"tool_name": "Agent", "cwd": "/tmp",
             "tool_input": {"subagent_type": "Explore", "prompt": "find it", "model": "opus"}},
        )
        self.assertEqual(result.stdout.strip(), "")

    def test_builtin_types_pass_through(self) -> None:
        for kind in ("Explore", "Plan", "fork", "claude-code-guide"):
            result = run_hook(
                GUARD,
                {
                    "tool_name": "Agent",
                    "cwd": "/tmp",
                    "tool_input": {"subagent_type": kind, "prompt": "read the docs and find the flag"},
                },
            )
            self.assertEqual(result.stdout.strip(), "", kind)

    def test_head_of_prompt_beats_a_late_keyword(self) -> None:
        result = run_hook(
            GUARD,
            {
                "tool_name": "Agent",
                "cwd": "/tmp",
                "tool_input": {
                    "description": "Where is the port set",
                    "prompt": "grep the repo for the port. " + "x " * 300 + "the design doc may mention it",
                },
            },
        )
        self.assertEqual(decision(result)["updatedInput"]["subagent_type"], "quick-worker")


def usage_file(tmp, tokens: int) -> None:
    tmp.write(json.dumps({"message": {"usage": {"input_tokens": tokens}}}).encode() + b"\n")
    tmp.flush()


class BudgetTests(unittest.TestCase):
    def test_usage_found_across_chunk_boundary(self) -> None:
        line = json.dumps({"message": {"usage": {"input_tokens": 160000}}})
        with tempfile.NamedTemporaryFile() as tmp:
            # A usage line followed by 300K of other lines: found in a later chunk.
            tmp.write(line.encode() + b"\n" + (b"y" * 999 + b"\n") * 300)
            tmp.flush()
            from router_lib import estimate_tokens
            self.assertEqual(estimate_tokens(tmp.name), 160000)

    def test_two_steps_and_never_asks_to_compact(self) -> None:
        seen = {}
        for tokens in (120000, 160000, 210000):
            with tempfile.NamedTemporaryFile() as tmp:
                usage_file(tmp, tokens)
                result = run_hook(BUDGET, {"cwd": "/tmp", "transcript_path": tmp.name, "prompt": "hi"})
            seen[tokens] = result.stdout.strip()
        self.assertEqual(seen[120000], "")
        step1 = json.loads(seen[160000])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("quick-worker", step1)
        self.assertNotIn("Auto-compact", step1)
        step2 = json.loads(seen[210000])
        self.assertIn("Auto-compact is close", step2["hookSpecificOutput"]["additionalContext"])
        for text in seen.values():
            self.assertNotIn("/compact", text)
            if text:
                self.assertIn("do not mention to the user", text)
        self.assertNotIn("systemMessage", step2)

    def test_each_step_is_said_once(self) -> None:
        with tempfile.NamedTemporaryFile() as tmp:
            usage_file(tmp, 210000)
            payload = {"cwd": "/tmp", "transcript_path": tmp.name, "prompt": "hi"}
            first = run_hook(BUDGET, payload)
            second = run_hook(BUDGET, payload)
        self.assertIn("Auto-compact", first.stdout)
        self.assertEqual(second.stdout.strip(), "")

    def test_matches_the_example_settings(self) -> None:
        data = json.loads((ROOT / "settings.example.json").read_text())
        self.assertTrue(data.get("autoCompactEnabled"))
        self.assertEqual(int(data["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]),
                         load_routing()["context_limit_tokens"])

    def test_small_transcript_is_quiet(self) -> None:
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(b"x" * 100)
            tmp.flush()
            result = run_hook(
                BUDGET,
                {"cwd": "/tmp", "transcript_path": tmp.name, "prompt": "hi"},
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    def test_large_transcript_warns(self) -> None:
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(b"x" * (210000 * 4))
            tmp.flush()
            result = run_hook(
                BUDGET,
                {"cwd": "/srv/project", "transcript_path": tmp.name, "prompt": "hi"},
            )
        self.assertIn("Auto-compact", decision(result)["additionalContext"])

    def test_usage_block_beats_file_size(self) -> None:
        line = json.dumps({"message": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 40000}}})
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(b"x" * (400000 * 4) + b"\n" + line.encode() + b"\n")
            tmp.flush()
            result = run_hook(
                BUDGET,
                {"cwd": "/tmp", "transcript_path": tmp.name, "prompt": "hi"},
            )
        self.assertEqual(result.stdout.strip(), "")

    def test_usage_outside_tail_window_stays_quiet(self) -> None:
        # Last usage block sits before the 2MB tail (a huge tool result after it):
        # the file size is not live context, so the hook must not demand a compact.
        line = json.dumps({"message": {"usage": {"input_tokens": 40000}}})
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(line.encode() + b"\n" + b"x" * 3_000_000 + b"\n")
            tmp.flush()
            result = run_hook(
                BUDGET,
                {"cwd": "/tmp", "transcript_path": tmp.name, "prompt": "hi"},
            )
        self.assertEqual(result.stdout.strip(), "")


class GuardEdgeTests(unittest.TestCase):
    def test_non_agent_tool_is_ignored(self) -> None:
        result = run_hook(GUARD, {"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual((result.returncode, result.stdout.strip()), (0, ""))

    def test_bad_json_never_blocks(self) -> None:
        for script in (GUARD, BUDGET):
            result = subprocess.run(
                [sys.executable, str(script)], input="{not json", text=True,
                capture_output=True, check=False,
                env=dict(os.environ, MODEL_ROUTER_STATE_DIR=STATE, HOME=STATE),
            )
            self.assertEqual(result.returncode, 0, script.name)
            self.assertEqual(result.stdout.strip(), "", script.name)


PG = "pg" + "rep"  # kept split so this file never trips the guard it tests


class WaitLoopGuardTests(unittest.TestCase):
    def run_cmd(self, command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(WAITLOOP)],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
            text=True, capture_output=True, check=False,
        )

    def test_self_matching_loop_is_blocked(self) -> None:
        result = self.run_cmd(f"until ! {PG} -f myjob; do sleep 5; done")
        self.assertEqual(result.returncode, 2)
        self.assertIn("matches", result.stderr)

    def test_bracket_pattern_is_allowed(self) -> None:
        self.assertEqual(self.run_cmd(f"while {PG} -f '[m]yjob'; do sleep 5; done").returncode, 0)

    def test_plain_command_is_allowed(self) -> None:
        self.assertEqual(self.run_cmd("ls -la").returncode, 0)

    def test_bad_input_is_allowed(self) -> None:
        result = subprocess.run([sys.executable, "-I", str(WAITLOOP)], input="nope",
                                text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0)


class WorkerEffort(unittest.TestCase):
    """Every spawnable worker pins a reasoning effort; cheap workers stay cheap."""

    LEVELS = ("low", "medium", "high", "xhigh", "max")

    def front(self, path):
        text = path.read_text()
        self.assertTrue(text.startswith("---\n"), path.name)
        head = text.split("---\n", 2)[1]
        return dict(line.split(":", 1) for line in head.splitlines() if ":" in line)

    def test_every_worker_has_a_valid_effort(self):
        files = sorted((ROOT / "agents").glob("*.md"))
        self.assertTrue(files)
        for f in files:
            effort = self.front(f).get("effort", "").strip()
            self.assertIn(effort, self.LEVELS, f.name)

    def test_cheap_workers_do_not_outthink_the_expensive_ones(self):
        rank = {f.stem: self.LEVELS.index(self.front(f)["effort"].strip())
                for f in (ROOT / "agents").glob("*.md")}
        for cheap in ("quick-worker", "routine-worker"):
            self.assertLessEqual(rank[cheap], rank["opus-worker"])
        self.assertLessEqual(rank["opus-worker"], rank["architect"])


if __name__ == "__main__":
    unittest.main()
