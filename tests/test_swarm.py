#!/usr/bin/env python3
"""swarm dispatcher tests with fake workers. No real model is called."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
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

    def journal_rows(self) -> list[dict]:
        path = self.tmp / "cache" / "jobs.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_journal_has_a_start_and_end_row_per_worker_run(self) -> None:
        self.cfg["workers"]["c"]["argv_read"] += ["--model", "m-1"]
        self.run_swarm("-k", "code", "-C", str(self.tmp), "fix it")
        a0, a1, c0, c1 = self.journal_rows()
        self.assertEqual([r["event"] for r in (a0, a1, c0, c1)], ["start", "end", "start", "end"])
        self.assertEqual((a1["worker"], a1["status"], a1["rc"]), ("a", "quota", 1))
        self.assertEqual((c1["worker"], c1["status"], c1["rc"], c1["model"]), ("c", "ok", 0, "m-1"))
        self.assertEqual(c0["job"], c1["job"])
        self.assertNotEqual(a0["job"], c0["job"])
        self.assertEqual((c0["cwd"], c0["kind"], c0["label"], c0["pid"]), (str(self.tmp), "code", "fix it", os.getpid()))
        self.assertGreater(c1["bytes"], 0)
        self.assertGreaterEqual(c1["end"], c1["start"])
        self.assertEqual((self.tmp / "cache" / "jobs.jsonl").stat().st_mode & 0o777, 0o600)

    def test_journal_never_holds_the_prompt_body_or_a_secret(self) -> None:
        key = "sk-ant-" + "A1b2" * 10
        self.run_swarm("-w", "c", f"\nuse {key} for {'x' * 300}\nBODY-LINE-TWO")
        raw = (self.tmp / "cache" / "jobs.jsonl").read_text()
        self.assertNotIn(key, raw)
        self.assertNotIn("BODY-LINE-TWO", raw)
        self.assertEqual({len(r["label"]) for r in self.journal_rows()}, {120})

    def test_journal_end_row_when_the_worker_cannot_start(self) -> None:
        with mock.patch.object(swarm, "run_one", side_effect=OSError("host gone")):
            self.run_swarm("-w", "c", "x")
        self.assertEqual([(r["event"], r.get("status")) for r in self.journal_rows()], [("start", None), ("end", "error")])

    def test_journal_fault_does_not_stop_the_job_and_dry_run_writes_none(self) -> None:
        self.run_swarm("--dry-run", "-w", "c", "x")
        self.assertEqual(self.journal_rows(), [])
        (self.tmp / "cache" / "jobs.jsonl").mkdir(parents=True)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(self.run_swarm("-w", "c", "x")[0]["status"], "ok")

    def test_journal_rows_stay_whole_with_parallel_jobs(self) -> None:
        jobs = self.tmp / "many.jsonl"
        jobs.write_text("".join(json.dumps({"worker": "d", "prompt": f"job {i}"}) + "\n" for i in range(20)))
        self.run_swarm("--batch", str(jobs), "--parallel", "8")
        rows = self.journal_rows()
        self.assertEqual(len(rows), 40)
        self.assertEqual(len({r["job"] for r in rows}), 20)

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

    def test_scrub_redacts_keys(self) -> None:
        text = ("use sk-ant-" + "abcd0123" * 4 + " and ghp_" + "a" * 36 + "\n"
                "OPENAI_API_KEY=supersecretvalue\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz123\n"
                "commit 0123456789abcdef0123456789abcdef01234567 is fine")
        out = swarm.scrub(text)
        for leak in ("sk-ant-abcd", "ghp_aaa", "supersecretvalue", "abcdefghijklmnopqrstuvwxyz123"):
            self.assertNotIn(leak, out)
        self.assertIn("OPENAI_API_KEY=[REDACTED]", out)
        self.assertIn("Bearer [REDACTED]", out)
        self.assertIn("0123456789abcdef0123456789abcdef01234567", out)

    def test_scrub_named_secrets_anywhere_any_case(self) -> None:
        cases = {
            "password: hunter2hunter2": "password: [REDACTED]",
            'cfg = {"api_key": "abcd1234efgh", "n": 3}': 'cfg = {"api_key": "[REDACTED]", "n": 3}',
            "db_pwd='s3cr3t-value' rest": "db_pwd='[REDACTED]' rest",
            "curl https://h/x?token=abcdefgh123&y=1": "curl https://h/x?token=[REDACTED]&y=1",
            "X-Auth-Token: abcdefghijk": "X-Auth-Token: [REDACTED]",
            "  run with Client_Secret = zz99yy88xx77": "  run with Client_Secret = [REDACTED]",
        }
        for text, want in cases.items():
            self.assertEqual(swarm.scrub(text), want, text)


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



HAVE_REMOTE_TOOLS = all(shutil.which(t) for t in ("rsync", "git", "bash", "timeout", "nice", "ionice"))


@unittest.skipUnless(HAVE_REMOTE_TOOLS, "needs rsync, git, bash, timeout, nice, ionice")
class RemoteTests(unittest.TestCase):
    """Remote workers over a fake ssh that runs the command here with HOME = a fake remote home."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.rhome = self.tmp / "remote-home"
        self.rhome.mkdir()
        ssh = fake("ssh", 'while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done; shift\n'
                          'if [ -n "$FAKE_SSH_DOWN" ]; then echo "ssh: connect to host worker1: No route to host" >&2; exit 255; fi\n'
                          'HOME="$FAKE_REMOTE_HOME" exec bash -c "$*"', self.tmp)
        rsync = self.tmp / "rsync"
        rsync.write_text(
            f"#!{sys.executable}\nimport os, re, sys\n"
            "args, out, skip = sys.argv[1:], [], False\n"
            "for a in args:\n"
            "    if skip:\n        skip = False; continue\n"
            "    if a == '-e':\n        skip = True; continue\n"
            "    m = re.match(r'^[\\w.@-]+:(.*)$', a)\n"
            "    if m and not a.startswith('-'):\n"
            "        p = m.group(1)\n"
            "        a = p if p.startswith('/') else os.path.join(os.environ['FAKE_REMOTE_HOME'], p)\n"
            "    out.append(a)\n"
            "os.execvp('rsync', ['rsync', *out])\n")
        rsync.chmod(0o755)
        self.patches = [
            mock.patch.object(swarm, "SSH", ssh),
            mock.patch.object(swarm, "RSYNC", str(rsync)),
            mock.patch.object(swarm, "CACHE", self.tmp / "cache"),
            mock.patch.dict(os.environ, {"FAKE_REMOTE_HOME": str(self.rhome), "SWARM_CACHE": str(self.tmp / "cache")}),
        ]
        for p in self.patches:
            p.start()
        for var in ("SWARM_DEPTH", "SWARM_LEAF", "AGY_HARNESS_LEAF", "FAKE_SSH_DOWN", "INVOCATION_ID",
                    "SWARM_HEADROOM_URL"):
            os.environ.pop(var, None)
        swarm._REMOTE.clear()
        self.ok = fake("ok", 'echo "local answer"', self.tmp)
        self.cfg = {
            "workers": {
                "r": {"host": "worker1", "bin": "", "cost": "plan", "allowed": True, "argv_read": []},
                "d": {"bin": self.ok, "cost": "free", "argv_read": [self.ok, "{prompt}"]},
            },
            "lanes": {"read": ["r", "d"], "code": ["r"], "ideas": ["d"]},
        }
        self.load = mock.patch.object(swarm, "load", return_value=self.cfg)
        self.load.start()

    def tearDown(self) -> None:
        self.load.stop()
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def remote_worker(self, body: str, edit: bool = False, prefix: str | None = "LEAF: ") -> None:
        bin_ = fake("rworker", body, self.tmp)
        w = self.cfg["workers"]["r"]
        w.update(bin=bin_, argv_read=[bin_, "{prompt}", "{dir}"])
        if prefix is not None:
            w["prompt_prefix"] = prefix
        if edit:
            w["argv_edit"] = [bin_, "{prompt}", "{dir}"]

    def run_swarm(self, *argv: str) -> list[dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            swarm.main(list(argv))
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def test_prompt_with_quotes_newlines_and_subshell_arrives_intact(self) -> None:
        got = self.tmp / "got.txt"
        self.remote_worker(f'printf "%s" "$1" > {got}; echo "pwd=$(pwd) depth=$SWARM_DEPTH leaf=$SWARM_LEAF"')
        prompt = "it's \"quoted\" $(touch PWNED) `touch PWNED2` $HOME\nline two; rm -rf nothing &&"
        rows = self.run_swarm("-w", "r", prompt)
        self.assertEqual(rows[0]["status"], "ok", rows)
        self.assertEqual(got.read_text(), "LEAF: " + prompt)
        self.assertFalse(list(self.tmp.rglob("PWNED*")))
        self.assertIn("depth=1 leaf=1", rows[0]["text"])
        self.assertIn(f"pwd={self.rhome}/swarm-jobs/", rows[0]["text"])
        self.assertEqual(rows[0]["host"], "worker1")
        self.assertEqual(list((self.rhome / "swarm-jobs").iterdir()), [])  # job dir cleaned

    def test_remote_worker_gets_the_leaf_prompt_by_default(self) -> None:
        got = self.tmp / "got.txt"
        self.remote_worker(f'printf "%s" "$1" > {got}; echo done', prefix=None)
        self.assertEqual(self.run_swarm("-w", "r", "task")[0]["status"], "ok")
        self.assertEqual(got.read_text(), swarm.LEAF_PROMPT + "task")
        self.assertIn("leaf worker", swarm.LEAF_PROMPT)

    def test_nested_swarm_on_the_remote_is_refused(self) -> None:
        self.remote_worker(f'"{sys.executable}" "{ROOT / "swarm" / "swarm.py"}" -k read "more work" '
                           '>/dev/null 2>&1; echo "nested rc=$?"')
        rows = self.run_swarm("-w", "r", "x")
        self.assertEqual(rows[0]["status"], "ok", rows)
        self.assertEqual(rows[0]["text"], "nested rc=3")

    def test_unreachable_host_is_skipped_with_fallback(self) -> None:
        self.remote_worker("echo never")
        with mock.patch.dict(os.environ, {"FAKE_SSH_DOWN": "1"}):
            rows = self.run_swarm("-k", "read", "x")
        self.assertEqual(rows[0]["worker"], "d")
        self.assertIn("r: host worker1 unreachable", rows[0]["skipped"][0])

    def test_missing_remote_bin_is_not_installed(self) -> None:
        self.cfg["workers"]["r"].update(bin="~/.local/bin/nothing-here", argv_read=["x"])
        ok, why = swarm.available("r", self.cfg)
        self.assertFalse(ok)
        self.assertIn("not installed on worker1", why)
        self.assertEqual(swarm.available("r", self.cfg, probe_remote=False), (True, "ok"))

    def test_remote_edit_command_construction(self) -> None:
        w = {"host": "worker1", "argv_edit": ["~/.local/bin/claude", "-p", "{prompt}", "--permission-mode",
                                              "acceptEdits"], "env": {"EXTRA": "1"}, "prompt_prefix": ""}
        argv, _ = swarm.build_cmd(w, "fix it's $(x)", True, "/srv/u/swarm-jobs/j1", home="/srv/u")
        self.assertEqual(argv[0], "/srv/u/.local/bin/claude")
        cmd = swarm.remote_command(w, argv, "/srv/u/swarm-jobs/j1", "/srv/u", True, 900)
        self.assertTrue(cmd.startswith("cd /srv/u/swarm-jobs/j1 && export PATH="))
        self.assertIn("exec timeout -k 10 900 nice -n 10 ionice -c3 env EXTRA=1 SWARM_DEPTH=1 SWARM_LEAF=1 "
                      "/srv/u/.local/bin/claude -p 'fix it'\"'\"'s $(x)' --permission-mode acceptEdits", cmd)
        full = swarm.ssh_argv("worker1", cmd)
        self.assertEqual(full[1:6], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "worker1"])
        self.assertEqual(full[6], "--")

    def make_repo(self) -> Path:
        repo = self.tmp / "repo"
        (repo / "sub").mkdir(parents=True)
        (repo / "sub" / "a.txt").write_text("one\n")
        (repo / "sub" / "b.txt").write_text("b\n")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                        "commit", "-qm", "x"], cwd=repo, check=True)
        (repo / "sub" / "b.txt").write_text("b local uncommitted\n")  # must not leak into the patch
        (repo / "sub" / ".env").write_text("TOKEN=abc\n")
        (repo / "sub" / "id_utils.py").write_text("x = 1\n")
        (repo / "sub" / "node_modules").mkdir()
        (repo / "sub" / "node_modules" / "big.js").write_text("junk\n")
        return repo

    def test_remote_edit_ships_runs_and_applies_patch(self) -> None:
        repo = self.make_repo()
        self.remote_worker('echo two >> a.txt; echo new > new.txt; echo tok > .env.local\n'
                           'ls -a | tr "\\n" " "', edit=True)
        rows = self.run_swarm("-w", "r", "-C", str(repo / "sub"), "--edit", "add a line")
        r = rows[0]
        self.assertEqual(r["status"], "ok", rows)
        self.assertTrue(r["applied"], r)
        self.assertEqual((repo / "sub" / "a.txt").read_text(), "one\ntwo\n")
        self.assertEqual((repo / "sub" / "new.txt").read_text(), "new\n")
        self.assertEqual((repo / "sub" / "b.txt").read_text(), "b local uncommitted\n")
        self.assertFalse((repo / "sub" / ".env.local").exists())  # secret files never come back
        shipped = r["text"].split()
        self.assertIn("id_utils.py", shipped)
        self.assertNotIn(".env", shipped)
        self.assertNotIn("node_modules", shipped)
        self.assertIn(".env", " ".join(r["warnings"]))
        self.assertTrue(Path(r["patch"]).exists())
        self.assertEqual(list((self.rhome / "swarm-jobs").iterdir()), [])

    def test_patch_that_does_not_apply_is_kept_and_reported(self) -> None:
        repo = self.make_repo()
        self.remote_worker("echo two >> a.txt; echo changed", edit=True)
        real_apply = swarm.apply_patch

        def racing_apply(patch: Path, workdir: str):
            (Path(workdir) / "a.txt").write_text("someone else changed it\n")
            return real_apply(patch, workdir)
        with mock.patch.object(swarm, "apply_patch", racing_apply):
            rows = self.run_swarm("-w", "r", "-C", str(repo / "sub"), "--edit", "x")
        r = rows[0]
        self.assertFalse(r["applied"])
        self.assertIn("not applied", r["patch_note"])
        self.assertEqual(r["status"], "patch-failed", r)
        self.assertIn("not applied", r["error"])
        self.assertEqual((self.journal_end()["status"], self.journal_end()["patch"]), ("patch-failed", r["patch"]))
        self.assertIn("+two", Path(r["patch"]).read_text())
        self.assertEqual((repo / "sub" / "a.txt").read_text(), "someone else changed it\n")

    def test_patch_failed_is_not_handed_to_another_worker_and_exits_nonzero(self) -> None:
        repo = self.make_repo()
        self.remote_worker('echo two >> a.txt; echo changed', edit=True)
        self.cfg["workers"]["r2"] = dict(self.cfg["workers"]["r"])
        self.cfg["lanes"]["code"] = ["r", "r2"]
        with mock.patch.object(swarm, "apply_patch", return_value=(False, "conflict")), \
                redirect_stdout(io.StringIO()) as buf:
            rc = swarm.main(["-k", "code", "-C", str(repo / "sub"), "--edit", "x"])
        rows = [json.loads(ln) for ln in buf.getvalue().splitlines()]
        self.assertEqual([(r["worker"], r["status"]) for r in rows], [("r", "patch-failed")])
        self.assertEqual(rows[0]["skipped"], [])
        self.assertEqual(rc, 1)

    def test_change_that_cannot_be_read_back_is_patch_failed_and_stays_on_the_host(self) -> None:
        repo = self.make_repo()
        self.remote_worker('echo two >> a.txt; rm -rf "$(pwd).git"; echo done', edit=True)
        r = self.run_swarm("-w", "r", "-C", str(repo / "sub"), "--edit", "x")[0]
        self.assertEqual(r["status"], "patch-failed", r)
        left = [d for d in (self.rhome / "swarm-jobs").iterdir()]
        self.assertEqual(len(left), 1)
        self.assertIn(str(left[0]), r["patch_note"])
        self.assertIn("two", (left[0] / "a.txt").read_text())

    def test_patch_has_changes_and_new_source_never_tool_state_or_build_output(self) -> None:
        proj = self.tmp / "proj"
        (proj / ".tokensave").mkdir(parents=True)
        (proj / ".gitignore").write_text("*.log\n!*.env\n")
        (proj / "main.c").write_text("int a;\n")
        (proj / "kept.log").write_text("tracked although ignored\n")
        (proj / "img.bin").write_bytes(b"\0\1\2")
        (proj / ".tokensave" / "t.db").write_text("before\n")
        (proj / "mine.txt").write_text("untracked here\n")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "add", "-f", ".gitignore", "main.c", "kept.log", "img.bin"], cwd=proj, check=True)
        subprocess.run([*git, "commit", "-qm", "x"], cwd=proj, check=True)
        self.cfg["patch"] = {**swarm.json.loads((ROOT / "swarm" / "swarm.json").read_text())["patch"], "max_new_file_kb": 8}
        self.remote_worker(
            'echo "int b;" >> main.c; echo more >> kept.log; printf "\\0\\3" > img.bin; echo more >> mine.txt\n'
            'mkdir -p src/new; echo "int c;" > src/new/c.c; ln -s ../main.c src/link.c; echo sp > "src/a b.c"\n'
            'echo after >> .tokensave/t.db; echo wal > .tokensave/t.db-wal; echo x > run.log\n'
            # any dir name, found by its marker; the source copies in it are build scratch too
            'mkdir -p _swbuild/deep; touch _swbuild/CMakeCache.txt; echo "int z;" > _swbuild/deep/z.c\n'
            'mkdir -p tgt2/debug; touch tgt2/CACHEDIR.TAG; echo x > tgt2/debug/x.txt\n'
            'printf "ELF\\0" > tool; head -c 9000 /dev/zero | tr "\\0" a > big.txt; ln -s /etc abs; ln -s ../../.env esc; echo k > new.env\n'
            'git init -q nested; echo n > nested/n.c\n'
            'git add -Af . ; echo done', edit=True)  # staging everything must not matter
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "x")[0]
        self.assertEqual((r["status"], r["applied"]), ("ok", True), r)
        names = subprocess.run(["git", "apply", "--numstat", r["patch"]], cwd=proj, capture_output=True,
                               text=True, check=True).stdout
        self.assertEqual({ln.split("\t")[2] for ln in names.splitlines()},
                         {"main.c", "kept.log", "img.bin", "mine.txt", "src/new/c.c", "src/link.c", "src/a b.c"})
        self.assertEqual((proj / "img.bin").read_bytes(), b"\0\3")
        self.assertEqual((proj / ".tokensave" / "t.db").read_text(), "before\n")
        said = "\n".join(r["patch_skipped"])
        for want in ("_swbuild/ (build dir, has CMakeCache.txt, 2 files)", "tgt2/ (build dir, has CACHEDIR.TAG",
                     "tool (binary)", "big.txt (over 8 KB)", "abs (absolute symlink)", "esc (escaping symlink)", "nested/ (nested git repo)",
                     "run.log (ignored)", "new.env (ignored)"):
            self.assertIn(want, said)
        self.assertNotIn("t.db (", said)  # shipped tool state is not news

    def test_new_file_next_to_tracked_files_is_source_even_with_a_build_marker(self) -> None:
        repo = self.make_repo()
        self.remote_worker('touch sub/CMakeCache.txt CMakeCache.txt; echo n > sub/n.c; echo done', edit=True)
        self.run_swarm("-w", "r", "-C", str(repo), "--edit", "x")
        self.assertTrue((repo / "sub" / "n.c").exists())

    def test_only_junk_written_reports_no_source_change(self) -> None:
        repo = self.make_repo()
        self.remote_worker('mkdir .tokensave; echo x > .tokensave/a.json; echo done', edit=True)
        r = self.run_swarm("-w", "r", "-C", str(repo / "sub"), "--edit", "x")[0]
        self.assertEqual((r["status"], r["applied"], r["patch_skipped"]), ("ok", False, [".tokensave/ (ignored)"]), r)
        self.assertIn("no source change", r["patch_note"])

    def test_patch_bytes_survive_the_trip(self) -> None:
        proj = self.tmp / "crlf"
        proj.mkdir()
        (proj / ".gitattributes").write_text("* text=auto\n")
        (proj / "dos.c").write_bytes(b"one\r\ntwo\r\n")
        (proj / "latin.txt").write_bytes(b"caf\xe9\n")
        self.remote_worker('printf "three\\r\\n" >> dos.c; printf "\\351\\n" >> latin.txt\n'
                           'printf "a\\rb\\r\\n" > new.txt; echo done', edit=True)
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "x")[0]
        self.assertEqual((r["status"], r["applied"]), ("ok", True), r)
        self.assertEqual((proj / "dos.c").read_bytes(), b"one\r\ntwo\r\nthree\r\n")
        self.assertEqual((proj / "latin.txt").read_bytes(), b"caf\xe9\n\xe9\n")
        self.assertEqual((proj / "new.txt").read_bytes(), b"a\rb\r\n")

    def test_remote_path_has_configured_dirs_that_exist_on_the_host(self) -> None:
        for d in (".cargo/bin", ".nvm/versions/node/v24/bin"):
            (self.rhome / d).mkdir(parents=True)
        fake("cargo", "echo cargo-ok", self.rhome / ".cargo" / "bin")
        self.cfg["remote_path"] = ["~/.local/bin", "~/.cargo/bin", "~/go/bin", "~/.nvm/versions/node/*/bin"]
        for edit in (False, True):
            self.remote_worker('cargo --version; echo "P=$PATH"', edit=edit)
            r = self.run_swarm("-w", "r", *(["-C", str(self.make_repo()), "--edit"] if edit else []), "x")[0]
            self.assertIn("cargo-ok", r["text"], r)
            self.assertIn(f"P={self.rhome}/.cargo/bin:{self.rhome}/.nvm/versions/node/v24/bin:" + os.environ["PATH"],
                          r["text"])

    def test_remote_path_entries_cannot_carry_shell_code(self) -> None:
        for bad in ("~/x;id", "$(id)", "rel/bin", "~/a b"):
            with self.assertRaises(ValueError):
                swarm.remote_path({"remote_path": [bad]}, "/home/user")

    def test_example_config_toolchain_dirs_reach_every_remote_worker(self) -> None:
        real = json.loads((ROOT / "swarm" / "swarm.json").read_text())
        for d in ("~/.local/bin", "~/.cargo/bin", "~/go/bin"):
            self.assertIn(d, real["remote_path"])
        for name, w in real["workers"].items():
            if w.get("host"):
                self.assertNotIn("remote_path", w, name)  # one list for all, no per-worker drift
        swarm.remote_path(real, "/home/user")

    def agy_worker(self, refusals: int, extra: str = "", refusal_text: str = "") -> Path:
        """Fake agy: run n appends n to work.txt; the first <refusals> runs end as agy ends after a refused
        command (exit 0, denied_actions, stderr notice). Its argv goes to calls.txt."""
        n, calls = self.tmp / "n", self.tmp / "calls.txt"
        self.remote_worker(
            f'i=$(cat {n} 2>/dev/null || echo 0); i=$((i+1)); echo $i > {n}\n'
            f'printf "%s|" "$@" >> {calls}; printf "\\036" >> {calls}\n'
            f'echo "work $i" >> work.txt\n{extra}\n'
            f'if [ $i -le {refusals} ]; then\n'
            "  echo 'jetski: no output produced - a tool required the \"command\" permission that headless mode"
            " cannot prompt for, so it was auto-denied.' >&2\n"
            '  echo \'{"conversation_id":"conv-1","status":"SUCCESS","response":"' + refusal_text +
            '","denied_actions":[{"action":"command"}]}\'\n'
            'else printf "%s\\n" \'{"conversation_id":"conv-1","status":"SUCCESS","response":"all done\\n"}\'; fi', edit=True)
        self.cfg["workers"]["r"].update(prompt_prefix_edit="LIMITS: ",
                                        resume_args=["--conversation", "{conversation}"])
        return calls

    def journal_end(self) -> dict:
        return json.loads((self.tmp / "cache" / "jobs.jsonl").read_text().splitlines()[-1])

    def test_refused_command_resumes_same_conversation(self) -> None:
        for said in ("", "I will first look around."):  # agy may have written a sentence before the refusal
            with self.subTest(said=said):
                for f in ("n", "calls.txt"):
                    (self.tmp / f).unlink(missing_ok=True)
                calls = self.agy_worker(2, refusal_text=said)
                proj = Path(tempfile.mkdtemp(dir=self.tmp))
                r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "do it")[0]
                self.assertEqual((r["status"], r["text"], r["resumes"]), ("ok", "all done", 2), r)
                self.assertTrue(r["applied"], r)
                self.assertEqual((proj / "work.txt").read_text(), "work 1\nwork 2\nwork 3\n")  # one job dir
                runs = [c.split("|") for c in calls.read_text().split("\036")[:-1]]
                self.assertEqual(runs[0][0], "LEAF: LIMITS: do it")
                self.assertNotIn("--conversation", runs[0])
                for run in runs[1:]:
                    self.assertEqual(run[0], swarm.RESUME_PROMPT)
                    self.assertEqual(run[-3:-1], ["--conversation", "conv-1"])
                self.assertEqual((self.journal_end()["status"], self.journal_end()["resumes"]), ("ok", 2))

    def test_resume_cap_returns_partial_patch(self) -> None:
        self.cfg["max_resumes"] = 1
        self.agy_worker(99, refusal_text="hit a rate limit check")  # refusal text is not a quota error
        proj = Path(tempfile.mkdtemp(dir=self.tmp))
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "do it")[0]
        self.assertEqual(r["status"], "no-worker", r)
        self.assertIn("r: partial", r["skipped"][0])
        self.assertIn("1 resumes, stopped: cap 1", r["skipped"][0])
        self.assertIn("+work 2", Path(r["partial"][0]["patch"]).read_text())
        self.assertEqual(list(proj.iterdir()), [])  # not applied
        end = self.journal_end()
        self.assertEqual((end["status"], end["resumes"], end["patch"]), ("partial", 1, r["partial"][0]["patch"]))
        self.assertEqual(swarm.cooling("r"), 0)
        self.assertEqual(list((self.rhome / "swarm-jobs").iterdir()), [])

    def test_failed_edit_job_without_resume_returns_partial_patch(self) -> None:
        self.remote_worker('echo "half done" >> work.txt\necho boom >&2; exit 3', edit=True)
        proj = Path(tempfile.mkdtemp(dir=self.tmp))
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "do it")[0]
        self.assertIn("r: partial rc=3", r["skipped"][0])
        self.assertIn("+half done", Path(r["partial"][0]["patch"]).read_text())
        self.assertEqual(list(proj.iterdir()), [])  # not applied
        self.assertEqual(list((self.rhome / "swarm-jobs").iterdir()), [])

    def test_resume_stays_inside_the_job_timeout(self) -> None:
        calls = self.agy_worker(99)
        proj = Path(tempfile.mkdtemp(dir=self.tmp))
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "--timeout", "20", "do it")[0]
        self.assertIn("stopped: job timeout", r["skipped"][0])
        self.assertEqual(calls.read_text().count("\036"), 1)

    def test_crash_without_refusal_is_not_resumed(self) -> None:
        calls = self.agy_worker(0, extra="echo boom >&2; exit 3")
        proj = Path(tempfile.mkdtemp(dir=self.tmp))
        r = self.run_swarm("-w", "r", "-C", str(proj), "--edit", "do it")[0]
        self.assertIn("r: partial rc=3", r["skipped"][0])
        self.assertEqual(calls.read_text().count("\036"), 1)
        self.assertGreater(swarm.cooling("r"), 0)

    def test_git_works_in_job_dir_of_a_worktree(self) -> None:
        repo = self.make_repo()
        wt = self.tmp / "wt"
        subprocess.run(["git", "worktree", "add", "-q", str(wt)], cwd=repo, check=True)
        pointer = (wt / ".git").read_text()
        plain = self.tmp / "plain"  # no .git at all
        plain.mkdir()
        self.remote_worker(
            'echo two >> new.txt; git status --short; git log -1 --format=%s; echo "gd=$GIT_DIR"\n'
            'git clone -q . "$HOME/clone" && rm -rf "$HOME/clone" && echo cloned\n'
            # a commit by the worker must not hide its change from the patch
            'git add -A; git -c user.name=x -c user.email=x@x commit -qm mine; echo three >> new.txt; git diff', edit=True)
        for d in (wt, plain):
            r = self.run_swarm("-w", "r", "-C", str(d), "--edit", "x")[0]
            self.assertEqual(r["status"], "ok", r)
            for want in ("?? new.txt", "swarm base", "gd=\n", "cloned", "+three"):
                self.assertIn(want, r["text"])
            self.assertTrue(r["applied"], r)
            self.assertEqual((d / "new.txt").read_text(), "two\nthree\n")
            self.assertNotIn("gitdir", Path(r["patch"]).read_text())
        self.assertEqual((wt / ".git").read_text(), pointer)

    def test_real_git_dir_is_left_alone(self) -> None:
        repo = self.make_repo()
        self.remote_worker('git log -1 --format=%s; [ -d .git ] && echo isdir', edit=True)
        r = self.run_swarm("-w", "r", "-C", str(repo), "--edit", "x")[0]
        self.assertEqual(r["text"], "x\nisdir", r)

    def test_read_job_without_dir_ships_nothing(self) -> None:
        self.remote_worker("ls -A | wc -l")
        with mock.patch.object(swarm, "RSYNC", "/bin/false"):  # a ship would fail the job
            rows = self.run_swarm("-w", "r", "x")
        self.assertEqual(rows[0]["status"], "ok", rows)
        self.assertEqual(rows[0]["text"].strip(), "0")

    def test_will_not_ship_home(self) -> None:
        self.remote_worker("echo hi", edit=True)
        with mock.patch.object(Path, "home", return_value=self.tmp):
            rows = self.run_swarm("-w", "r", "-C", str(self.tmp), "--edit", "x")
        self.assertEqual(rows[0]["status"], "no-worker")
        self.assertIn("will not ship", rows[0]["skipped"][0])

    def test_secret_file_patterns(self) -> None:
        d = self.tmp / "proj"
        (d / ".git").mkdir(parents=True)
        for f in (".env", ".env.prod", "server.pem", "credentials-gcp.json", "id_ed25519", "id_utils.py",
                  "main.py", ".git/id_rsa"):
            (d / f).write_text("x")
        self.assertEqual(swarm.secret_files(str(d)),
                         [".env", ".env.prod", "credentials-gcp.json", "id_ed25519", "server.pem"])
        argv = swarm.rsync_argv(str(d) + "/", "worker1:x/")
        for pat in (".env", "*.pem", "credentials*.json", "id_rsa*", "node_modules/", "__pycache__/"):
            self.assertIn(f"--exclude={pat}", argv)
        self.assertNotIn("--delete", " ".join(argv))

    def test_dry_run_and_probe_show_the_host(self) -> None:
        self.remote_worker("echo OK")
        rows = self.run_swarm("--dry-run", "-w", "r", "-C", str(self.tmp), "x")
        self.assertEqual((rows[0]["status"], rows[0]["host"], rows[0]["ship"]), ("planned", "worker1", True))
        rows = {r["worker"]: r for r in self.run_swarm("--probe")}
        self.assertEqual(rows["r"]["host"], "worker1")
        self.assertTrue(rows["r"]["available"])
        with mock.patch.dict(os.environ, {"FAKE_SSH_DOWN": "1"}):
            rows = {r["worker"]: r for r in self.run_swarm("--probe")}
        self.assertFalse(rows["r"]["available"])

    # --- setup-host ---

    def setup_skills(self) -> None:
        src = self.tmp / "skills"
        for name in ("keep-me", "acct-payments", "write-live"):
            (src / name).mkdir(parents=True)
            (src / name / "SKILL.md").write_text(f"# {name}\n")
        (src / "keep-me" / ".env").write_text("SECRET=1\n")
        self.cfg["setup_host"] = {"skills_dir": str(src), "skill_excludes": ["acct-*", "write-*"],
                                  "bins": ["rtk", "tokensave"]}
        bindir = self.tmp / "localbin"
        bindir.mkdir()
        for name, ver in (("rtk", "rtk 9.9.9"), ("tokensave", "tokensave 1.2.3")):
            fake(name, f'echo "{ver}"', bindir)
        self.bindir = bindir
        p = mock.patch.object(swarm, "local_bin", lambda n: str(bindir / n) if (bindir / n).exists() else "")
        p.start()
        self.addCleanup(p.stop)

    def setup_host(self, *extra: str) -> tuple[int, list[dict]]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = swarm.main(["--setup-host", "worker1", *extra])
        return rc, [json.loads(line) for line in buf.getvalue().splitlines()]

    def hook_cmds(self) -> list[str]:
        st = json.loads((self.rhome / ".claude/settings.json").read_text())
        return [h["command"] for g in st["hooks"]["PreToolUse"] for h in g["hooks"]]

    def test_setup_host_ships_skills_guard_and_tools(self) -> None:
        self.setup_skills()
        claude = self.rhome / ".claude"
        claude.mkdir()
        own_hook = {"type": "command", "command": "echo own-hook"}
        (claude / "settings.json").write_text(json.dumps({
            "theme": "dark", "env": {"KEEP": "1"},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [own_hook]}], "Stop": [{"matcher": "", "hooks": [own_hook]}]}}))
        (self.rhome / ".claude.json").write_text(json.dumps({"userID": "x", "mcpServers": {"other": {"command": "o"}}}))
        (self.rhome / ".gemini/config").mkdir(parents=True)
        (self.rhome / ".gemini/config/skills.json").write_text(json.dumps({"entries": [{"path": "~/own"}]}))
        rc, rows = self.setup_host()
        self.assertEqual(rc, 0, rows)
        skills = self.rhome / ".agents" / "skills"
        self.assertEqual(sorted(p.name for p in skills.iterdir()), ["keep-me"])
        self.assertFalse((skills / "keep-me" / ".env").exists())
        self.assertTrue((claude / "skills").is_symlink())
        agy_skills = json.loads((self.rhome / ".gemini/config/skills.json").read_text())
        self.assertEqual([e["path"] for e in agy_skills["entries"]], ["~/own", "~/.agents/skills"])
        notes = {r["step"]: r.get("note", "") for r in rows}
        self.assertIn("copied, now rtk 9.9.9", notes["bin:rtk"])
        self.assertIn("copied, now tokensave 1.2.3", notes["bin:tokensave"])
        self.assertTrue(os.access(self.rhome / ".local/bin/tokensave", os.X_OK))
        leaf = self.rhome / ".local/share/swarm-leaf"
        self.assertEqual(sorted(p.name for p in leaf.iterdir() if p.is_file()), ["leaf_config.py", "leaf_guard.py"])
        st = json.loads((claude / "settings.json").read_text())
        self.assertEqual((st["theme"], st["env"]), ("dark", {"KEEP": "1"}))
        self.assertEqual(st["hooks"]["Stop"], [{"matcher": "", "hooks": [own_hook]}])
        guard = f"python3 -I {self.rhome}/.local/share/swarm-leaf/leaf_guard.py"
        self.assertEqual(self.hook_cmds(), ["echo own-hook", f"{self.rhome}/.local/bin/rtk hook claude", guard])
        cj = json.loads((self.rhome / ".claude.json").read_text())
        self.assertEqual(cj["userID"], "x")
        self.assertEqual(set(cj["mcpServers"]), {"other", "tokensave"})
        agy = json.loads((self.rhome / ".gemini/config/hooks.json").read_text())
        self.assertEqual(set(agy), {"rtk-rewrite", "swarm-leaf-guard"})
        # never shipped: swarm, its config, router hooks, agents, credentials
        names = {p.name for p in self.rhome.rglob("*")}
        for bad in ("swarm.py", "swarm.json", "routing.json", "router_lib.py", "agents", ".env", "credentials.json"):
            self.assertNotIn(bad, names)
        # the wired guard denies a nested worker on the host
        out = subprocess.run(guard.split(), input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "swarm x"}}),
                             capture_output=True, text=True, env={**os.environ, "SWARM_LEAF": "1"}).stdout
        self.assertIn('"deny"', out)
        # idempotent: second run changes nothing and copies nothing
        before = {p: p.read_bytes() for p in (claude / "settings.json", self.rhome / ".claude.json",
                                              self.rhome / ".gemini/config/hooks.json",
                                              self.rhome / ".gemini/config/skills.json")}
        rc, rows = self.setup_host()
        self.assertEqual(rc, 0, rows)
        self.assertEqual({r["step"]: r.get("note") for r in rows if r["step"].startswith("bin:")},
                         {"bin:rtk": "current", "bin:tokensave": "current"})
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data, path)

    def test_setup_host_dry_run_prints_steps_and_runs_nothing(self) -> None:
        self.setup_skills()
        rc, rows = self.setup_host("--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual([r["step"] for r in rows],
                         ["dirs", "skills", "claude-skills", "leaf-files", "bin:rtk", "bin:tokensave", "config"])
        self.assertTrue(all(isinstance(r["argv"], list) for r in rows))
        self.assertEqual(list(self.rhome.iterdir()), [])

    def test_setup_host_leaves_broken_json_alone(self) -> None:
        self.setup_skills()
        (self.rhome / ".claude").mkdir()
        (self.rhome / ".claude" / "settings.json").write_text("{not json")
        rc, rows = self.setup_host()
        self.assertEqual(rc, 1)
        self.assertEqual((self.rhome / ".claude" / "settings.json").read_text(), "{not json")
        self.assertTrue(any("left alone" in line for line in rows[-1]["out"]))

    # a local build that dies on the host's CPU: SIGILL whenever it runs from under the fake remote home
    SIGILL_ON_HOST = 'case "$0" in "$FAKE_REMOTE_HOME"/*) kill -ILL $$;; esac; '

    def test_setup_host_tests_a_bin_before_the_swap_and_keeps_the_old_one(self) -> None:
        self.setup_skills()
        fake("rtk", self.SIGILL_ON_HOST + 'echo "rtk 9.9.9"', self.bindir)
        rbin = self.rhome / ".local" / "bin"
        rbin.mkdir(parents=True)
        old = fake("rtk", 'echo "rtk 0.49.0"', rbin)  # the host's own older rtk, which runs and has `hook`
        old_body = Path(old).read_text()
        rc, rows = self.setup_host()
        self.assertEqual(rc, 0, rows)
        notes = {r["step"]: r.get("note", "") for r in rows}
        self.assertTrue(notes["bin:rtk"].startswith("skipped: local build does not run on worker1 ("), notes)
        self.assertIn("Illegal instruction", notes["bin:rtk"])
        self.assertEqual(Path(old).read_text(), old_body)  # old binary kept
        self.assertFalse((rbin / ".rtk.swarm-new").exists())  # temp file gone
        # later steps still ran: tokensave shipped, config applied, the old rtk (it runs) still wired
        self.assertIn("copied, now tokensave 1.2.3", notes["bin:tokensave"])
        self.assertEqual(rows[-1]["step"], "config")
        self.assertIn(f"{self.rhome}/.local/bin/rtk hook claude", self.hook_cmds())

    def test_setup_host_config_omits_tools_that_do_not_run(self) -> None:
        self.setup_skills()
        fake("rtk", self.SIGILL_ON_HOST + 'echo "rtk 9.9.9"', self.bindir)
        fake("tokensave", self.SIGILL_ON_HOST + 'echo "tokensave 1.2.3"', self.bindir)
        rbin = self.rhome / ".local" / "bin"
        rbin.mkdir(parents=True)
        fake("rtk", '[ "$1" = hook ] && { echo "unknown subcommand" >&2; exit 2; }; echo "rtk 0.1.0"', rbin)
        rc, rows = self.setup_host()
        self.assertEqual(rc, 0, rows)
        notes = {r["step"]: r.get("note", "") for r in rows}
        for name in ("rtk", "tokensave"):
            self.assertTrue(notes[f"bin:{name}"].startswith("skipped: local build does not run on worker1"), notes)
        self.assertFalse((rbin / "tokensave").exists())
        cfg_row = rows[-1]
        self.assertEqual((cfg_row["step"], cfg_row["rc"]), ("config", 0), cfg_row)
        self.assertEqual(self.hook_cmds(), [f"python3 -I {self.rhome}/.local/share/swarm-leaf/leaf_guard.py"])
        self.assertNotIn("needs", (self.rhome / ".claude/settings.json").read_text())
        agy = json.loads((self.rhome / ".gemini/config/hooks.json").read_text())
        self.assertEqual(set(agy), {"swarm-leaf-guard"})
        self.assertFalse((self.rhome / ".claude.json").exists())
        self.assertFalse((self.rhome / ".gemini/config/mcp_config.json").exists())
        self.assertTrue(any("check tokensave failed" in line for line in cfg_row["out"]), cfg_row)

    def test_exit_reason_names_sigill(self) -> None:
        self.assertEqual(swarm.exit_reason(132), "SIGILL rc=132, Illegal instruction")
        self.assertIn("rc=127", swarm.exit_reason(127))

    def test_dangling_claude_link_is_replaced_not_fatal(self) -> None:
        home = self.tmp / "h"
        (home / ".local/bin").mkdir(parents=True)
        (home / ".local/share/claude/versions").mkdir(parents=True)
        (home / ".local/share/claude/versions/2.0.1").write_text("")
        os.symlink(home / "gone", home / ".local/bin/claude")
        steps = dict(swarm.setup_host_steps("h", {"setup_host": {"skills_dir": str(home / "none")}}, bins={}))
        self.assertNotIn("skills", steps)  # no local skills dir: nothing to ship
        r = subprocess.run(["bash", "-c", steps["dirs"][-1]], capture_output=True, text=True,
                           env={**os.environ, "HOME": str(home)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(home / ".local/bin/claude"), f"{home}/.local/share/claude/versions/2.0.1")

    # --- optional proxy forward ---

    def proxy_server(self) -> int:
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        self.addCleanup(srv.close)
        return srv.getsockname()[1]

    def capture_runs(self, fail_first: int = 0):
        calls = []
        real = swarm._run

        def fake_run(argv, cwd, env, timeout):
            calls.append(argv)
            if "-R" in argv and len([c for c in calls if "-R" in c]) <= fail_first:
                port = argv[argv.index("-R") + 1].split(":")[1]
                return "", 255, f"Error: remote port forwarding failed for listen port {port}"
            return real(argv, cwd, env, timeout)
        return calls, mock.patch.object(swarm, "_run", fake_run)

    def proxy_worker(self, port: int, body: str = 'echo "base=${ANTHROPIC_BASE_URL:-none}"', enabled: bool = True):
        self.remote_worker(body)
        self.cfg["workers"]["r"]["headroom_env"] = "ANTHROPIC_BASE_URL"
        self.cfg["headroom"] = {"enabled": enabled, "url": f"http://127.0.0.1:{port}"}

    def test_proxy_forward_is_off_by_default(self) -> None:
        port = self.proxy_server()
        self.proxy_worker(port, enabled=False)
        calls, patch = self.capture_runs()
        with patch, mock.patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_BASE_URL", None)
            rows = self.run_swarm("-w", "r", "x")
        self.assertFalse(any("-R" in c for c in calls))
        self.assertNotIn("headroom", rows[0])
        self.assertFalse(swarm.HEADROOM_DEFAULTS["enabled"])

    def test_proxy_forward_when_up(self) -> None:
        port = self.proxy_server()
        self.proxy_worker(port)
        calls, patch = self.capture_runs()
        with patch, mock.patch.object(swarm, "fwd_check", lambda p, h=None: ""):
            rows = self.run_swarm("-w", "r", "x")
        argv = calls[-1]
        fwd = argv[argv.index("-R") + 1]
        rport = int(fwd.split(":")[1])
        self.assertEqual(fwd, f"127.0.0.1:{rport}:127.0.0.1:{port}")
        self.assertTrue(20000 <= rport < 30000)
        for opt in ("ExitOnForwardFailure=yes", "ControlMaster=no", "ControlPath=none"):
            self.assertIn(opt, argv)
        self.assertEqual(rows[0]["status"], "ok", rows)
        self.assertEqual(rows[0]["text"], f"base=http://127.0.0.1:{rport}")
        self.assertEqual(rows[0]["headroom"], f"127.0.0.1:{rport}")

    def test_proxy_forward_retries_another_port(self) -> None:
        port = self.proxy_server()
        self.proxy_worker(port)
        calls, patch = self.capture_runs(fail_first=1)
        with patch, mock.patch.object(swarm, "fwd_check", lambda p, h=None: ""):
            rows = self.run_swarm("-w", "r", "x")
        fwds = [c[c.index("-R") + 1] for c in calls if "-R" in c]
        self.assertEqual(len(fwds), 2)
        self.assertNotEqual(fwds[0], fwds[1])
        self.assertEqual(rows[0]["headroom"], ":".join(fwds[1].split(":")[:2]))

    def test_squatted_forward_port_is_retried_then_direct(self) -> None:
        """The forward 'succeeds' but 127.0.0.1:<port> does not answer as the proxy: the remote
        preamble exits 97 before the worker runs, swarm tries other ports, then runs direct."""
        if not shutil.which("curl"):
            self.skipTest("no curl")
        port = self.proxy_server()  # accepts, never answers with the health text
        runs = self.tmp / "runs"
        self.proxy_worker(port, body=f"echo run >> {runs}; echo hi")
        self.cfg["headroom"]["port_first"] = port  # the fake ssh has no -R: point the check at the squatter
        self.cfg["headroom"]["port_count"] = 1
        calls, patch = self.capture_runs()
        with patch:
            rows = self.run_swarm("-w", "r", "x")
        self.assertEqual(len([c for c in calls if "-R" in c]), 3)
        self.assertEqual(runs.read_text(), "run\n")  # only the direct run ran the worker
        self.assertIn("ran direct", rows[0]["headroom"])
        self.assertEqual(rows[0]["status"], "ok", rows)

    def test_fwd_check_uses_the_configured_health_check(self) -> None:
        pre = swarm.fwd_check(24567, dict(swarm.HEADROOM_DEFAULTS, health_path="/hz", health_match="my-proxy"))
        self.assertIn("http://127.0.0.1:24567/hz", pre)
        self.assertIn("my-proxy", pre)
        self.assertIn(f"exit {swarm.FWD_BAD_RC}", pre)

    def test_proxy_down_runs_direct(self) -> None:
        self.proxy_worker(1)
        calls, patch = self.capture_runs()
        with patch, mock.patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_BASE_URL", None)  # the fake ssh runs here; a real host has its own env
            rows = self.run_swarm("-w", "r", "x")
        self.assertFalse(any("-R" in c for c in calls))
        self.assertEqual(rows[0]["text"], "base=none")
        self.assertIn("ran direct", rows[0]["headroom"])

    def test_fwd_port_is_per_job_and_in_range(self) -> None:
        h = dict(swarm.HEADROOM_DEFAULTS, port_first=30000, port_count=50)
        ports = {swarm.fwd_port(f"job{i}", 0, h) for i in range(40)}
        self.assertTrue(all(30000 <= p < 30050 for p in ports))
        self.assertGreater(len(ports), 10)


class ExampleConfigTests(unittest.TestCase):
    def test_example_remote_workers_are_disabled_leaf_templates(self) -> None:
        cfg = json.loads((ROOT / "swarm" / "swarm.json").read_text())
        remote = {n: w for n, w in cfg["workers"].items() if w.get("host")}
        self.assertTrue(remote)
        for name, w in remote.items():
            self.assertTrue(w.get("disabled"), name)
            self.assertIn("leaf worker", w.get("prompt_prefix", ""), name)
            if Path(w["bin"]).name == "claude":
                for key in ("argv_read", "argv_edit"):
                    i = w[key].index("--disallowedTools")
                    self.assertEqual(set(w[key][i + 1].split()), {"Agent", "Task"})
        self.assertIs(cfg["headroom"]["enabled"], False)
        self.assertEqual(cfg["setup_host"]["skill_excludes"], [])


class LeafConfigTests(unittest.TestCase):
    def test_claude_hooks_merge_keeps_keys_and_is_idempotent(self) -> None:
        import leaf_config
        data = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "a"}]}]}}
        want = [{"event": "PreToolUse", "matcher": "Bash", "command": "a"},
                {"event": "PreToolUse", "matcher": "Bash", "command": "b", "timeout": 5}]
        once = leaf_config.merge_claude_hooks(data, want)
        self.assertEqual(once["model"], "x")
        self.assertEqual([h["command"] for g in once["hooks"]["PreToolUse"] for h in g["hooks"]], ["a", "b"])
        self.assertEqual(leaf_config.merge_claude_hooks(once, want), once)
        self.assertEqual(len(data["hooks"]["PreToolUse"]), 1)  # input not mutated

    def test_mcp_agy_hooks_and_agy_skills_merge(self) -> None:
        import leaf_config
        d = leaf_config.merge_mcp({"k": 1, "mcpServers": {"o": {}}}, {"t": {"command": "c"}})
        self.assertEqual(d, {"k": 1, "mcpServers": {"o": {}, "t": {"command": "c"}}})
        a = leaf_config.merge_agy_hooks({"own": {"enabled": True}}, {"g": {"enabled": True}})
        self.assertEqual(set(a), {"own", "g"})
        s = leaf_config.merge_agy_skills({"entries": [{"path": "~/x"}]}, [{"path": "~/x"}, {"path": "~/y"}])
        self.assertEqual(s, {"entries": [{"path": "~/x"}, {"path": "~/y"}]})

    def test_empty_file_counts_as_empty_config(self) -> None:
        import leaf_config
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mcp_config.json")
            open(path, "w").close()
            broken = os.path.join(d, "bad.json")
            with open(broken, "w") as fh:
                fh.write("{oops")
            spec = {"kind": "mcp", "servers": {"t": {"command": "c"}}}
            out = leaf_config.apply_file(dict(spec, path=path), d)
            self.assertNotIn("not valid JSON", out)
            with open(path) as fh:
                self.assertEqual(json.load(fh), {"mcpServers": {"t": {"command": "c"}}})
            self.assertIn("not valid JSON", leaf_config.apply_file(dict(spec, path=broken), d))

    def test_symlinked_config_updates_its_target(self) -> None:
        import leaf_config
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, "real.json")
            with open(real, "w") as fh:
                fh.write("{}")
            link = os.path.join(d, "settings.json")
            os.symlink(real, link)
            leaf_config.apply_file({"path": link, "kind": "mcp", "servers": {"t": {"command": "c"}}}, d)
            self.assertTrue(os.path.islink(link))
            with open(real) as fh:
                self.assertIn("t", json.load(fh)["mcpServers"])

    def test_unmet_check_drops_only_that_entry(self) -> None:
        import leaf_config
        spec = {"checks": {"yes": {"argv": ["echo", "ok"]}, "no": {"argv": ["false"]}},
                "files": [{"path": "/x", "kind": "claude-hooks", "hooks": [
                    {"event": "PreToolUse", "command": "a", "needs": "yes"},
                    {"event": "PreToolUse", "command": "b", "needs": "no"},
                    {"event": "PreToolUse", "command": "c", "needs": "unknown"}]},
                          {"path": "/y", "kind": "mcp", "servers": {}, "needs": "no"}]}
        files, notes = leaf_config.drop_unmet(spec, "/srv/x")
        self.assertEqual([f["path"] for f in files], ["/x"])
        self.assertEqual([h["command"] for h in files[0]["hooks"]], ["a"])
        self.assertEqual(len(notes), 3)


class EditCommandAllowlistTests(unittest.TestCase):
    """Remote edit jobs run build/test commands from a scoped allowlist, never a blanket bypass."""
    BANNED = ("ssh", "scp", "rsync", "curl", "wget", "sudo", "systemctl", "crontab")
    AGENTS = ("claude", "agy", "swarm", "bash", "sh", "rtk", "rm")

    def setUp(self) -> None:
        self.cfg = json.loads((ROOT / "swarm" / "swarm.json").read_text())
        self.perms = self.cfg["setup_host"]["agy_edit_permissions"]

    def agy_allows(self, cmd: str) -> bool:
        """agy's documented matching for one simple command: word prefix; regex: per word, anchored."""
        import re
        words = cmd.split()
        for rule in self.perms["allow"]:
            body = rule[len("command("):-1].replace("{home}", "/home/user")
            rx = body.startswith("regex:")
            want = body[len("regex:"):].split() if rx else body.split()
            if len(words) >= len(want) and all(
                    re.fullmatch(p, w) if rx else p == w for p, w in zip(want, words)):
                return True
        return False

    def test_no_blanket_bypass_on_any_worker(self) -> None:
        text = json.dumps(self.cfg)
        for bad in ("skip-permissions", "bypassPermissions", "always-proceed", "command(*)", "yolo"):
            self.assertNotIn(bad, text)

    def test_agy_edit_only_settings_file(self) -> None:
        for name in ("agy@worker1",):
            w = self.cfg["workers"][name]
            self.assertEqual(w["argv_edit"][w["argv_edit"].index("--settings") + 1], swarm.AGY_EDIT_SETTINGS)
            self.assertNotIn("--settings", w["argv_read"])
        self.assertEqual(self.perms["deny"], [f"command({b})" for b in self.BANNED])

    def test_agy_rules(self) -> None:
        job = "/home/user/swarm-jobs/j1"
        for ok in ("g++ a.cpp -o a", "./a", "./build/a.out x", "git diff", "rtk git status", "taskset -c 0,1 make",
                   "taskset 0x3 ./a", "mkdir -p build/x", "touch a.txt", f"cp a.txt {job}/b.txt", "cp -r src out",
                   "mv a b"):
            self.assertTrue(self.agy_allows(ok), ok)
        for bad in ("ssh h", "curl x", "sudo ls", "rm -rf /x", "claude -p x", "swarm x", "bash -c x", "rtk ssh h",
                    "rtk bypass ls", "git push", "taskset -c 0 ssh h", "../a", "./../a", "/usr/bin/x", "mkdir -p /etc/x",
                    "touch /etc/x", "cp a /etc/x", "cp -r a ../x", "mv /etc/x a", "cp -t /etc a"):
            self.assertFalse(self.agy_allows(bad), bad)

    def test_read_only_commands_are_allowed_and_wrappers_are_not(self) -> None:
        for c in ("df", "free", "dpkg -l", "ldd", "sha256sum", "xxd", "ps", "rtk df", "rtk ps"):
            self.assertTrue(self.agy_allows(c + " x"), c)
        for bad in ("env", "xargs", "bash", "sh", "rm", "timeout", "nice", "time", "dpkg", "rtk"):
            self.assertFalse(self.agy_allows(bad + " x"), bad)

    def test_agy_edit_workers_resume_and_carry_shell_limits(self) -> None:
        self.assertEqual(self.cfg["max_resumes"], 4)
        for name in ("agy@worker1",):
            w = self.cfg["workers"][name]
            self.assertEqual(w["resume_args"], ["--conversation", "{conversation}"])
            self.assertEqual(w["argv_edit"][w["argv_edit"].index("--output-format") + 1], "json")
            edit = swarm.build_cmd(w, "JOB", True, "/j", home="/h")[0][2]
            for part in ("no cd", "no rm", "inside the job dir", "must not be retried"):
                self.assertIn(part, edit)
            self.assertTrue(edit.endswith("JOB"))
            self.assertNotIn("Shell limits", swarm.build_cmd(w, "JOB", False, "/j", home="/h")[0][2])

    def test_leaf_config_writes_agy_edit_settings_idempotently(self) -> None:
        import leaf_config
        f = next(x for x in swarm.leaf_config_spec({}, self.perms)["files"] if x["kind"] == "agy-permissions")
        self.assertFalse(any(x["kind"] == "agy-permissions" for x in swarm.leaf_config_spec({})["files"]))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "leaf", "agy-edit.json")
            f = {**f, "path": path}
            self.assertIn("updated", leaf_config.apply_file(f, d))
            self.assertIn("unchanged", leaf_config.apply_file(f, d))
            with open(path) as fh:
                got = json.load(fh)
            self.assertNotIn("{home}", json.dumps(got))
            self.assertIn("command(g++)", got["permissions"]["allow"])
            # a rule dropped from the spec goes away; other keys stay
            got["model"] = "x"
            with open(path, "w") as fh:
                json.dump(got, fh)
            leaf_config.apply_file({**f, "permissions": {"allow": ["command(ls)"]}}, d)
            with open(path) as fh:
                new = json.load(fh)
            self.assertEqual((new["model"], new["permissions"]["allow"]), ("x", ["command(ls)"]))
            self.assertEqual(new["permissions"]["deny"], self.perms["deny"])


class WslProxyTests(unittest.TestCase):
    def test_retries_until_ssh_banner(self) -> None:
        import wsl_ssh_proxy
        with tempfile.TemporaryDirectory() as d:
            count = os.path.join(d, "n")
            script = os.path.join(d, "fake.sh")
            with open(script, "w") as fh:
                fh.write(f"""n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}
if [ "$n" -lt 2 ]; then printf 'E\\0l\\0e\\0'; exit 1; fi
printf 'SSH-2.0-x\\r\\n'
""")
            with mock.patch("time.sleep"):
                proc, head = wsl_ssh_proxy.connect(["sh", script], tries=5)
            self.assertEqual(head, b"SSH-")
            self.assertEqual(proc.stdout.read(), b"2.0-x\r\n")
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
            with open(count) as fh:
                self.assertEqual(fh.read().strip(), "3")

    def test_gives_up(self) -> None:
        import wsl_ssh_proxy
        with mock.patch("time.sleep"), self.assertRaises(SystemExit):
            wsl_ssh_proxy.connect(["sh", "-c", "printf nope"], tries=2)

    def test_gives_up_on_a_silent_remote_within_budget(self) -> None:
        import time as _t
        import wsl_ssh_proxy
        start = _t.monotonic()
        with self.assertRaises(SystemExit):
            wsl_ssh_proxy.connect(["sleep", "30"], tries=5, wait=0, budget=1.0)
        self.assertLess(_t.monotonic() - start, 5)

    def test_remote_command_is_cmd_safe(self) -> None:
        import wsl_ssh_proxy
        c = wsl_ssh_proxy.remote_command("Ubuntu-24.04")
        self.assertNotIn("'", c)
        self.assertIn("sshd -i", c)


class LeafGuardTests(unittest.TestCase):
    """swarm/leaf_guard.py: the standalone guard setup-host ships, in Claude and agy hook formats."""

    GUARD = ROOT / "swarm" / "leaf_guard.py"

    def run_guard(self, payload: dict, env: dict | None = None):
        e = {k: v for k, v in os.environ.items()
             if k not in ("SWARM_LEAF", "AGY_HARNESS_LEAF", "HARNESS_LEAF_WORKERS", "AGY_HARNESS_LEAF_WORKERS")}
        e.update(env or {})
        out = subprocess.run([sys.executable, "-I", str(self.GUARD)], input=json.dumps(payload),
                             capture_output=True, text=True, env=e).stdout
        return json.loads(out) if out.strip() else None

    def agy(self, name: str, cmd: str = "", env: dict | None = None, conv: tuple | None = None):
        p: dict = {"toolCall": {"name": name, "args": {"CommandLine": cmd}}}
        if conv:
            p.update(conversationId=conv[0], rootConversationId=conv[1])
        return self.run_guard(p, env)

    def test_agy_leaf_denies_workers_and_subagents(self) -> None:
        leaf = {"SWARM_LEAF": "1"}
        for cmd in ("swarm -k read x", "claude -p hi", "timeout 60 agy -p hi"):
            out = self.agy("run_command", cmd, env=leaf)
            self.assertEqual(out and out["decision"], "deny", cmd)
            self.assertIn("One level only", out["reason"])
        self.assertEqual(self.agy("invoke_subagent", env=leaf)["decision"], "deny")
        self.assertEqual(self.agy("invoke_subagent", env={"AGY_HARNESS_LEAF": "1"})["decision"], "deny")
        self.assertEqual(self.agy("run_command", "swarm x", conv=("child", "root"))["decision"], "deny")
        self.assertEqual(self.agy("run_command", "my-dispatch x", env={"SWARM_LEAF": "1",
                                  "AGY_HARNESS_LEAF_WORKERS": "my-dispatch"})["decision"], "deny")

    def test_agy_leaf_allows_normal_work_and_leader_untouched(self) -> None:
        self.assertIsNone(self.agy("run_command", "git status; grep swarm x", env={"SWARM_LEAF": "1"}))
        self.assertIsNone(self.agy("run_command", "swarm -k read x"))
        self.assertIsNone(self.agy("invoke_subagent", conv=("root", "root")))

    def test_claude_format_still_works(self) -> None:
        out = self.run_guard({"tool_name": "Agent", "agent_id": "a1", "tool_input": {}})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.run_guard({"tool_name": "Bash", "tool_input": {"command": "swarm x"}}))


if __name__ == "__main__":
    unittest.main()
