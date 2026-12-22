#!/usr/bin/env python3
"""swarm dispatcher tests with fake workers. No real model is called."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "swarm"))
import swarm  # noqa: E402


def fake(name: str, body: str, tmp: Path) -> str:
    path = tmp / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


class SwarmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        ok = fake("ok", 'echo "answer from $0: $1"', self.tmp)
        quota = fake("quota", 'echo "RESOURCE_EXHAUSTED: quota exceeded" >&2; exit 1', self.tmp)
        empty = fake("empty", "exit 0", self.tmp)
        broke = fake("broke", "echo \"The provider rejected your API key. Your request was not processed.\"", self.tmp)
        self.cfg = {
            "max_parallel": 4, "quota_cooldown_s": 3600, "fail_cooldown_s": 300,
            "workers": {
                "a": {"bin": quota, "cost": "free", "oauth": True, "argv_read": [quota, "{prompt}"]},
                "b": {"bin": empty, "cost": "free", "argv_read": [empty, "{prompt}"]},
                "c": {"bin": ok, "cost": "free", "argv_read": [ok, "{prompt}"], "argv_edit": [ok, "{prompt}"]},
                "d": {"bin": ok, "cost": "free", "argv_read": [ok, "{prompt}"]},
                "broke": {"bin": broke, "cost": "free", "argv_read": [broke, "{prompt}"]},
                "off": {"bin": ok, "cost": "free", "disabled": "gone", "argv_read": [ok, "{prompt}"]},
                "paid": {"bin": ok, "cost": "paid", "argv_read": [ok, "{prompt}"]},
            },
            "lanes": {"code": ["a", "c"], "review": ["a", "b", "c", "d"], "read": ["d"],
                      "research": ["d"], "ideas": ["paid", "d"]},
        }
        self.env = mock.patch.dict(os.environ, {"SWARM_CACHE": str(self.tmp / "cache"),
                                                "SWARM_CONFIG": str(ROOT / "swarm" / "swarm.json")})
        self.env.start()
        swarm.CACHE = self.tmp / "cache"
        os.environ.pop("INVOCATION_ID", None)
        for var in ("SWARM_DEPTH", "SWARM_LEAF", "AGY_HARNESS_LEAF"):
            os.environ.pop(var, None)
        self.load = mock.patch.object(swarm, "load", return_value=self.cfg)
        self.load.start()

    def tearDown(self) -> None:
        import shutil
        self.load.stop()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_swarm(self, *argv: str) -> list[dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            swarm.main(list(argv))
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def test_refuses_inside_a_swarm_job(self) -> None:
        for value in ("1", "2", "junk"):
            with self.subTest(depth=value), mock.patch.dict(os.environ, {"SWARM_DEPTH": value}):
                err, out = io.StringIO(), io.StringIO()
                with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
                    rc = swarm.main(["-w", "d", "hello"])
                self.assertEqual(rc, 3)
                self.assertIn("already inside a swarm job; report back to the leader", err.getvalue())
                self.assertEqual(out.getvalue(), "")

    def test_depth_zero_or_unset_runs(self) -> None:
        with mock.patch.dict(os.environ, {"SWARM_DEPTH": "0"}):
            self.assertEqual(self.run_swarm("-w", "d", "x")[0]["status"], "ok")
        self.assertEqual(self.run_swarm("-w", "d", "x")[0]["status"], "ok")

    def test_workers_are_marked_as_leaves(self) -> None:
        show = fake("show", 'echo "depth=$SWARM_DEPTH leaf=$SWARM_LEAF agy=${AGY_HARNESS_LEAF:-unset}"', self.tmp)
        self.cfg["workers"]["d"]["argv_read"] = [show, "{prompt}"]
        rows = self.run_swarm("-w", "d", "x")
        self.assertEqual(rows[0]["text"], "depth=1 leaf=1 agy=unset")

    def test_agy_worker_also_gets_the_agy_leaf_mark(self) -> None:
        self.assertEqual(swarm.leaf_env({"bin": "agy", "argv_read": ["agy", "-p", "{prompt}"]})["AGY_HARNESS_LEAF"], "1")
        self.assertEqual(swarm.leaf_env({"bin": "/opt/x/bin/agy"}).get("AGY_HARNESS_LEAF"), "1")
        self.assertNotIn("AGY_HARNESS_LEAF", swarm.leaf_env({"bin": "my-agent", "argv_read": ["my-agent"]}))
        # A worker's own env cannot clear the marks.
        _, env = swarm.build_cmd({"argv_read": ["x"], "env_read": {"SWARM_LEAF": "0", "SWARM_DEPTH": "0"}}, "p", False, "/tmp")
        self.assertEqual((env["SWARM_LEAF"], env["SWARM_DEPTH"]), ("1", "1"))

    def test_guess_kind(self) -> None:
        self.assertEqual(swarm.guess_kind("review this diff"), "review")
        self.assertEqual(swarm.guess_kind("fix the bug in x"), "code")
        self.assertEqual(swarm.guess_kind("summarize the doc"), "read")
        self.assertEqual(swarm.guess_kind("name ten ideas"), "ideas")

    def test_quota_falls_back_and_cools_down(self) -> None:
        rows = self.run_swarm("-k", "code", "hello")
        self.assertEqual(rows[0]["worker"], "c")
        self.assertIn("a: quota", rows[0]["skipped"][0])
        self.assertGreater(swarm.cooling("a"), 3000)
        rows = self.run_swarm("-k", "code", "again")
        self.assertIn("cooldown", rows[0]["skipped"][0])

    def test_empty_output_is_a_failure(self) -> None:
        rows = self.run_swarm("-k", "review", "--fanout", "2", "x")
        self.assertEqual([r["worker"] for r in rows], ["c", "d"])
        self.assertTrue(any(s.startswith("b: fail") for s in rows[0]["skipped"]))

    def test_edit_skips_workers_that_cannot_edit(self) -> None:
        rows = self.run_swarm("--dry-run", "-k", "review", "--edit", "--fanout", "4", "x")
        self.assertEqual([r["worker"] for r in rows], ["c"])

    def test_error_reply_with_exit_0_is_a_failure(self) -> None:
        rows = self.run_swarm("-w", "broke", "x")
        self.assertEqual(rows[0]["status"], "no-worker")
        self.assertIn("broke: fail", rows[0]["skipped"][0])

    def test_reset_time_sets_the_cooldown(self) -> None:
        self.cfg["workers"]["a"]["argv_read"] = [fake("q2", 'echo "quota reached. Resets in 38m31s." >&2; exit 1', self.tmp), "{prompt}"]
        self.run_swarm("-k", "code", "x")
        self.assertTrue(38 * 60 < swarm.cooling("a") <= 38 * 60 + 31 + 30)

    def test_bad_batch_line_does_not_sink_the_batch(self) -> None:
        jobs = self.tmp / "jobs.jsonl"
        jobs.write_text('{"kind":"read","prompt":"one","fanout":"abc"}\n{"kind":"read","prompt":"two"}\n')
        rows = self.run_swarm("--batch", str(jobs))
        self.assertEqual({r["status"] for r in rows}, {"bad-job", "ok"})

    def test_reset_text_without_a_time_keeps_the_default_cooldown(self) -> None:
        self.cfg["workers"]["a"]["argv_read"] = [fake("q3", 'echo "quota reached. Resets in 2 hours." >&2; exit 1', self.tmp), "{prompt}"]
        self.run_swarm("-k", "code", "x")
        self.assertGreater(swarm.cooling("a"), 3500)

    def test_normal_answer_mentioning_unauthorized_is_ok(self) -> None:
        said = fake("said", 'echo "The /admin endpoint returns 401 Unauthorized without a token."', self.tmp)
        self.cfg["workers"]["d"]["argv_read"] = [said, "{prompt}"]
        rows = self.run_swarm("-w", "d", "x")
        self.assertEqual(rows[0]["status"], "ok")

    def test_bare_unauthorized_reply_is_dead(self) -> None:
        self.assertTrue(swarm.DEAD_RE.search("401 Unauthorized"))
        self.assertTrue(swarm.DEAD_RE.search("This client is no longer supported for Gemini Code Assist"))

    def test_prompt_mentioning_dir_is_left_alone(self) -> None:
        argv, _ = swarm.build_cmd({"argv_read": ["x", "{prompt}", "-C", "{dir}"]}, "explain the {dir} token", False, "/tmp/w")
        self.assertEqual(argv, ["x", "explain the {dir} token", "-C", "/tmp/w"])

    def test_batch_line_without_prompt_or_not_an_object(self) -> None:
        jobs = self.tmp / "jobs.jsonl"
        jobs.write_text('{"kind":"read"}\n[1,2]\n{"kind":"read","prompt":"two"}\n')
        rows = self.run_swarm("--batch", str(jobs))
        self.assertEqual(sorted(r["status"] for r in rows), ["bad-job", "bad-job", "ok"])

    def test_timeout_kills_the_whole_worker_tree(self) -> None:
        marker = self.tmp / "survived"
        slow = fake("slow", f'sh -c "sleep 3; touch {marker}" & wait', self.tmp)
        self.cfg["workers"]["d"]["argv_read"] = [slow, "{prompt}"]
        rows = self.run_swarm("-w", "d", "--timeout", "1", "x")
        self.assertNotEqual(rows[0]["status"], "ok")
        import time
        time.sleep(3.5)
        self.assertFalse(marker.exists())

    def test_agy_is_not_oauth_guarded(self) -> None:
        self.load.stop()
        cfg = swarm.load()
        self.load.start()
        self.assertFalse(cfg["workers"]["agy"].get("oauth"))

    def test_worker_with_unset_env_is_skipped(self) -> None:
        self.cfg["workers"]["d"]["needs_env"] = ["SWARM_TEST_UNSET_VAR"]
        os.environ.pop("SWARM_TEST_UNSET_VAR", None)
        ok, why = swarm.available("d", self.cfg)
        self.assertFalse(ok)
        self.assertIn("SWARM_TEST_UNSET_VAR", why)
        with mock.patch.dict(os.environ, {"SWARM_TEST_UNSET_VAR": "1"}):
            self.assertTrue(swarm.available("d", self.cfg)[0])

    def test_config_lookup_order(self) -> None:
        user = self.tmp / "xdg" / "swarm" / "swarm.json"
        user.parent.mkdir(parents=True)
        user.write_text('{"swarm": {"workers": {}, "lanes": {"ideas": []}}}')
        env = {k: v for k, v in os.environ.items() if k != "SWARM_CONFIG"}
        env["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(swarm.config_path(), user)
            self.load.stop()
            try:
                self.assertEqual(swarm.load()["workers"], {})  # "swarm" key unwrapped
            finally:
                self.load.start()
            user.unlink()
            self.assertEqual(swarm.config_path(), ROOT / "swarm" / "swarm.json")
        with mock.patch.dict(os.environ, {"SWARM_CONFIG": str(user)}):
            self.assertEqual(swarm.config_path(), user)

    def test_enabled_false_turns_a_worker_off(self) -> None:
        self.cfg["workers"]["d"]["enabled"] = False
        rows = self.run_swarm("-k", "read", "x")
        self.assertEqual(rows[0]["status"], "no-worker")
        self.assertIn("d: enabled: false", rows[0]["skipped"][0])

    def test_disabled_worker_is_skipped(self) -> None:
        ok, why = swarm.available("off", self.cfg)
        self.assertFalse(ok)
        self.assertIn("disabled", why)

    def test_paid_worker_is_never_used(self) -> None:
        rows = self.run_swarm("-k", "ideas", "x")
        self.assertEqual(rows[0]["worker"], "d")
        self.assertIn("paid", rows[0]["skipped"][0])

    def test_oauth_worker_refused_under_systemd(self) -> None:
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "abc"}):
            ok, why = swarm.available("a", self.cfg)
        self.assertFalse(ok)
        self.assertIn("systemd", why)

    def test_batch_runs_every_job(self) -> None:
        jobs = self.tmp / "jobs.jsonl"
        jobs.write_text('{"kind":"read","prompt":"one"}\n{"kind":"research","prompt":"two"}\n')
        rows = self.run_swarm("--batch", str(jobs))
        self.assertEqual(sorted(r["job"] for r in rows), ["0", "1"])
        self.assertTrue(all(r["status"] == "ok" for r in rows))

    def test_no_worker_hands_back_to_leader(self) -> None:
        rows = self.run_swarm("-w", "b", "x")
        self.assertEqual(rows[0]["status"], "no-worker")

    def test_real_routing_has_every_lane_worker(self) -> None:
        self.load.stop()
        cfg = swarm.load()
        self.load.start()
        for lane, names in cfg["lanes"].items():
            for name in names:
                self.assertIn(name, cfg["workers"], lane)
        for w in cfg["workers"].values():
            self.assertTrue(w["cost"] == "free" or w.get("allowed"), w)


class OpenAIChatHelperTests(unittest.TestCase):
    """swarm-openai-chat against a throwaway local HTTP server."""

    HELPER = ROOT / "swarm" / "swarm-openai-chat"

    def serve(self, status: int, body: dict):
        import http.server
        import threading

        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                seen["path"] = self.path
                seen["auth"] = self.headers.get("Authorization")
                seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/v1", seen

    def call(self, base: str, *args: str, key: str = ""):
        import subprocess
        env = dict(os.environ, SWARM_OPENAI_BASE_URL=base, SWARM_OPENAI_MODEL="tiny")
        env.pop("SWARM_OPENAI_API_KEY", None)
        if key:
            env["SWARM_OPENAI_API_KEY"] = key
        return subprocess.run([sys.executable, str(self.HELPER), *args], text=True,
                              capture_output=True, env=env, timeout=30)

    def test_reply_is_printed(self) -> None:
        base, seen = self.serve(200, {"choices": [{"message": {"content": " hello "}}]})
        res = self.call(base, "say hi", key="k123")
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "hello"))
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["auth"], "Bearer k123")
        self.assertEqual(seen["body"]["model"], "tiny")

    def test_rate_limit_reaches_stderr(self) -> None:
        base, _ = self.serve(429, {"error": "rate limit"})
        res = self.call(base, "x")
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(swarm.QUOTA_RE.search(res.stderr))

    def test_missing_config_exits_2(self) -> None:
        res = self.call("", "x")
        self.assertEqual(res.returncode, 2)


if __name__ == "__main__":
    unittest.main()
