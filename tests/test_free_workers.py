"""The status line names every running worker by harness, once each."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "free_workers", Path(__file__).resolve().parent.parent / "hooks" / "statusline" / "free_workers.py")
fw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fw)


def rows(text):
    return sorted(fw.workers(fw.parse(text), {"worker1"}))


class FreeWorkersTest(unittest.TestCase):
    def test_swarm_job_shows_its_harness_and_kind_once(self):
        self.assertEqual(rows("""
 10 1 200 python3 /home/u/bin/swarm -k code --edit -C /x Fix agy and devin -p things
 11 10 199 /home/u/.local/bin/agentastic exec --sandbox workspace-write -- Fix it
 12 11 100 /home/u/.agentastic/tmp/agentastic-linux-sandbox --command-cwd /x"""), [("Agentastic code", 199)])

    def test_devin_through_its_wrapper_and_timeout_counts_once(self):
        self.assertEqual(rows("""
 10 1 60 python3 /home/u/bin/swarm -k review look
 11 10 59 bash /home/u/bin/devin-free -C /x look
 12 11 58 timeout 900 devin -p --model swe look
 13 12 58 devin -p --model swe look"""), [("Devin review", 59)])

    def test_fan_out_and_remote_worker(self):
        self.assertEqual(rows("""
 10 1 60 python3 /home/u/bin/swarm --batch jobs.jsonl
 11 10 50 agy --output-format json go
 12 10 40 ssh -o BatchMode=yes worker1 cd /x && ~/.local/bin/claude -p go"""), [("Claude@worker1", 40), ("agy", 50)])

    def test_swarm_between_workers_is_still_listed(self):
        self.assertEqual(rows(" 10 1 3 python3 /home/u/bin/swarm -k code go"), [("swarm code", 3)])

    def test_hand_run_jobs_count_but_open_chats_and_mentions_do_not(self):
        self.assertEqual(rows("""
 10 1 5 devin -p --model swe go
 11 1 6 hermes chat -q hi
 12 1 7 agy
 13 1 8 claude -p hi
 14 1 9 python3 /home/u/swarm/wsl_ssh_proxy.py laptop Ubuntu
 15 1 9 vim swarm devin -p
 16 1 9 bash -c swarm -k code go"""), [("Devin", 5), ("Hermes", 6)])

    def test_line_groups_by_label_and_says_none(self):
        self.assertEqual(fw.line("Opus", [("Devin", 70), ("Devin", 3700)]), "Opus | free workers:  Devin x2 (1h1m)")
        self.assertEqual(fw.line("", []), "Claude | free workers:  none")

    def test_remote_hosts_come_from_the_swarm_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "swarm.json"
            cfg.write_text(json.dumps({"workers": {"a": {"host": "worker1"}, "b": {}}}))
            with mock.patch.dict(os.environ, {"SWARM_CONFIG": str(cfg)}):
                self.assertEqual(fw.hosts(), {"worker1"})
            cfg.unlink()
            with mock.patch.dict(os.environ, {"SWARM_CONFIG": str(cfg)}):
                self.assertEqual(fw.hosts(), set())


if __name__ == "__main__":
    unittest.main()
