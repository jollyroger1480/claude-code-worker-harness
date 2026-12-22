#!/usr/bin/env python3
"""swarm: send a job to the best free worker for its kind, with fallback and fan-out.

The lanes and workers live in swarm.json (see "Config" below). Free workers go first, in
the order the lane lists them. A worker that fails, times out or hits a quota is put on a
cooldown and the next one is tried. Claude sub-agents are not called from here; the
leader spawns those with the Agent tool (the router hook picks the agent).

  swarm "prompt"                         kind guessed from the prompt
  swarm -k code -C ~/repo --edit "..."   a worker that may edit files in ~/repo
  swarm -k review --fanout 3 "..."       same job to 3 different workers (independent reads)
  swarm -w agy "..."                     one named worker, no fallback
  swarm --batch jobs.jsonl               {"kind":..,"prompt":..,"dir":..,"edit":..} per line, run in parallel
  swarm --probe [--live]                 which workers are available now
  swarm --dry-run ...                    print the plan, run nothing

Output: one JSON line per job (worker, status, seconds, output path, first 4000 chars).
Full outputs: ~/.cache/swarm/runs/<run>/ (or $SWARM_CACHE). Runs older than 3 days are pruned.

Config: $SWARM_CONFIG, else ~/.config/swarm/swarm.json, else swarm.json next to this file.
A worker is skipped when it is disabled (or "enabled": false), its bin is not on PATH, a variable in its
needs_env is unset, its cost is not "free" and it is not marked allowed, or it is on a
cooldown. Workers marked oauth refuse to run under systemd or cron.

One level only: every worker swarm starts gets SWARM_DEPTH=<depth+1> and SWARM_LEAF=1 in its
environment (an agy worker also gets AGY_HARNESS_LEAF=1, which the agy harness hooks read).
swarm refuses to run (exit 3) when SWARM_DEPTH is 1 or more, so a worker cannot start more
workers; it reports back to the leader instead.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("SWARM_CACHE", Path.home() / ".cache" / "swarm"))
QUOTA_RE = re.compile(
    r"(quota|rate.?limit|resource.?exhausted|429|usage limit|too many requests|exceeded)", re.I
)
REFUSED = "swarm: refused, already inside a swarm job; report back to the leader instead"
RESET_RE = re.compile(r"resets? in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.I)
# A reply that is really an error, even with exit 0 (key rejected, no balance, dead client).
DEAD_RE = re.compile(
    r"(^\s*\{'error'|rejected your API key|balance is insufficient|request was not processed|"
    r"client is no longer supported|^\s*(?:error:?\s*)?(?:invalid api key|(?:401\s+)?unauthori[sz]ed\b))",
    re.I,
)
KIND_RES = (
    ("review", re.compile(r"\b(review|audit|find bugs|critique|second opinion)\b", re.I)),
    ("code", re.compile(r"\b(implement|fix|patch|refactor|write (?:the )?code|add (?:a )?test)\b", re.I)),
    ("research", re.compile(r"\b(research|compare|look up|search the web|docs for)\b", re.I)),
    ("read", re.compile(r"\b(read|summari[sz]e|explain|what does)\b", re.I)),
)


def depth() -> int:
    """How deep in swarm jobs this process is (0 = started by the leader). Junk counts as 1."""
    raw = os.environ.get("SWARM_DEPTH", "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 1


def leaf_env(w: dict) -> dict:
    """Environment marks for a worker: it is a leaf and must not start more workers."""
    env = {"SWARM_DEPTH": str(depth() + 1), "SWARM_LEAF": "1"}
    names = {Path(os.path.expanduser(str(w.get("bin") or ""))).name}
    names |= {Path(os.path.expanduser(str(a))).name for a in (w.get("argv_read") or [])[:1]}
    if "agy" in names:
        env["AGY_HARNESS_LEAF"] = "1"
    return env


def config_path() -> Path:
    override = os.environ.get("SWARM_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    user = xdg / "swarm" / "swarm.json"
    if user.is_file():
        return user
    return HERE / "swarm.json"


def load() -> dict:
    data = json.loads(config_path().read_text())
    # The file may hold the swarm block on its own or under a "swarm" key.
    return data.get("swarm", data)


def guess_kind(prompt: str) -> str:
    head = prompt[:400]
    for kind, rx in KIND_RES:
        if rx.search(head):
            return kind
    return "ideas"


def under_automation() -> bool:
    """True under systemd units, timers or cron (not an interactive or leader session)."""
    if os.environ.get("INVOCATION_ID") or os.environ.get("SWARM_AUTOMATION"):
        return True
    pid = os.getppid()
    for _ in range(12):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return False
        name = stat[stat.index("(") + 1 : stat.rindex(")")]
        if name in ("cron", "crond", "anacron"):
            return True
        pid = int(stat[stat.rindex(")") + 2 :].split()[1])
        if pid <= 1:
            return False
    return False


def cooldown_path(name: str) -> Path:
    return CACHE / "cooldown" / name


def cooling(name: str) -> float:
    try:
        until = float(cooldown_path(name).read_text())
    except (OSError, ValueError):
        return 0
    return max(0.0, until - time.time())


def set_cooldown(name: str, seconds: int) -> None:
    path = cooldown_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time() + seconds))


def available(name: str, cfg: dict) -> tuple[bool, str]:
    w = cfg["workers"].get(name)
    if not w:
        return False, "unknown worker"
    if w.get("disabled"):
        return False, f"disabled: {w['disabled']}"
    if w.get("enabled") is False:
        return False, "enabled: false"
    if not shutil.which(os.path.expanduser(w["bin"])):
        return False, "not installed"
    missing = [k for k in w.get("needs_env") or [] if not os.environ.get(k)]
    if missing:
        return False, "unset: " + ", ".join(missing)
    if w.get("cost") != "free" and not w.get("allowed", False):
        return False, f"cost={w.get('cost')} (no paid routes)"
    if w.get("oauth") and under_automation():
        return False, "OAuth worker: on-demand only, not under systemd/cron"
    left = cooling(name)
    if left:
        return False, f"cooldown {int(left)}s"
    return True, "ok"


def build_cmd(w: dict, prompt: str, edit: bool, workdir: str) -> tuple[list[str], dict]:
    mode = "edit" if edit else "read"
    argv = w.get(f"argv_{mode}") or w.get("argv_read")
    if not argv:
        raise ValueError(f"worker cannot {mode}")
    env = dict(os.environ)
    env.update(w.get(f"env_{mode}") or {})
    env.update(leaf_env(w))
    vals = {"prompt": prompt, "dir": workdir}
    # One pass, so a prompt that mentions {dir} is left alone.
    out = [re.sub(r"\{(prompt|dir)\}", lambda m: vals[m[1]], os.path.expanduser(a)) for a in argv]
    return out, env


def run_one(name: str, cfg: dict, prompt: str, edit: bool, workdir: str, timeout: int, outdir: Path) -> dict:
    w = cfg["workers"][name]
    argv, env = build_cmd(w, prompt, edit, workdir)
    start = time.time()
    outfile = outdir / f"{name}-{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}.txt"
    # Own process group: on timeout the whole tree dies. A wrapper script that runs its
    # agent as a grandchild would survive a plain SIGKILL to the child and keep editing
    # while the fallback worker runs.
    proc = subprocess.Popen(
        argv, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        text, code, err = (out or "").strip(), proc.returncode, (err or "").strip()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        text, code, err = (out or "").strip(), 124, "timeout"
    outfile.write_text(text + ("\n\n--- stderr ---\n" + err if err else ""))
    status = "ok" if code == 0 and text else "fail"
    if status == "ok" and len(text) < 2000 and DEAD_RE.search(text):
        status, err = "fail", text[:300]
    if status == "fail" and QUOTA_RE.search(err + text[-2000:]):
        status = "quota"
        set_cooldown(name, int(cfg.get("quota_cooldown_s", 3600)))
    if status == "quota":
        reset = RESET_RE.search(err + text[-2000:])
        if reset and any(reset.groups()):
            h, m, sec = (int(x or 0) for x in reset.groups())
            set_cooldown(name, h * 3600 + m * 60 + sec + 30)
    elif status == "fail":
        set_cooldown(name, int(cfg.get("fail_cooldown_s", 300)))
    return {
        "worker": name, "model": w.get("label", name), "status": status, "rc": code,
        "seconds": round(time.time() - start, 1), "output": str(outfile), "text": text[:4000],
        "error": err[-500:] if status != "ok" else "",
    }


def chain(kind: str, cfg: dict, edit: bool) -> list[str]:
    lane = cfg["lanes"].get(kind) or cfg["lanes"]["ideas"]
    names = []
    for name in lane:
        w = cfg["workers"].get(name, {})
        if edit and not w.get("argv_edit"):
            continue
        names.append(name)
    return names


def do_job(job: dict, cfg: dict, args, outdir: Path) -> list[dict]:
    if not isinstance(job, dict) or not str(job.get("prompt") or "").strip():
        jid = job.get("id", "") if isinstance(job, dict) else ""
        return [{"worker": None, "status": "bad-job", "kind": None, "job": jid,
                 "note": "each batch line must be a JSON object with a prompt", "skipped": []}]
    prompt = job["prompt"]
    kind = job.get("kind") or guess_kind(prompt)
    edit = bool(job.get("edit"))
    workdir = os.path.expanduser(job.get("dir") or os.getcwd())
    try:
        fanout = max(1, int(job.get("fanout") or 1))
        timeout = int(job.get("timeout") or args.timeout)
    except (TypeError, ValueError):
        return [{"worker": None, "status": "bad-job", "kind": kind, "job": job.get("id", ""),
                 "note": "fanout/timeout must be numbers", "skipped": []}]
    names = [job["worker"]] if job.get("worker") else chain(kind, cfg, edit)
    results, skipped = [], []
    for name in names:
        if len(results) >= fanout:
            break
        ok, why = available(name, cfg)
        if not ok:
            skipped.append(f"{name}: {why}")
            continue
        if edit and not cfg["workers"][name].get("argv_edit"):
            skipped.append(f"{name}: cannot edit")
            continue
        if args.dry_run:
            results.append({"worker": name, "status": "planned", "kind": kind, "edit": edit})
            continue
        try:
            res = run_one(name, cfg, prompt, edit, workdir, timeout, outdir)
        except (ValueError, OSError) as exc:
            skipped.append(f"{name}: {exc}")
            continue
        res["kind"] = kind
        if res["status"] == "ok":
            results.append(res)
        else:
            skipped.append(f"{name}: {res['status']} rc={res['rc']} {res['error'][:120]}")
    if not results:
        results.append({"worker": None, "status": "no-worker", "kind": kind,
                        "note": "every worker in the lane failed or is unavailable; the leader does it"})
    for r in results:
        r["skipped"] = skipped
        r["job"] = job.get("id", "")
    return results


def prune() -> None:
    runs = CACHE / "runs"
    if not runs.is_dir():
        return
    cutoff = time.time() - 3 * 86400
    for d in runs.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    if depth() >= 1:
        print(REFUSED, file=sys.stderr)
        return 3
    p = argparse.ArgumentParser(prog="swarm", description=__doc__.split("\n\n")[0])
    p.add_argument("prompt", nargs="*")
    p.add_argument("-k", "--kind", choices=["code", "review", "research", "read", "ideas"])
    p.add_argument("-w", "--worker")
    p.add_argument("-C", "--dir")
    p.add_argument("--edit", action="store_true", help="worker may edit files in --dir")
    p.add_argument("--fanout", type=int, default=1)
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--batch", help="JSON-lines file, - for stdin")
    p.add_argument("--parallel", type=int, default=0, help="max jobs at once (default from routing.json)")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--live", action="store_true", help="with --probe: send each worker a one-line test prompt")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    cfg = load()

    if args.probe:
        outdir = CACHE / "runs" / ("probe-" + time.strftime("%Y%m%d-%H%M%S"))
        def probe(name: str) -> dict:
            ok, why = available(name, cfg)
            row = {"worker": name, "available": ok, "why": why, "cost": cfg["workers"][name].get("cost")}
            if ok and args.live:
                outdir.mkdir(parents=True, exist_ok=True)
                res = run_one(name, cfg, "Reply with the single word OK.", False, str(Path.home()),
                              min(args.timeout, 120), outdir)
                row.update(available=res["status"] == "ok", why=f"live {res['status']} {res['seconds']}s "
                           + (res["error"][:100] if res["status"] != "ok" else ""))
            return row
        with ThreadPoolExecutor(max_workers=len(cfg["workers"])) as pool:
            for row in pool.map(probe, cfg["workers"]):
                print(json.dumps(row), flush=True)
        return 0

    if args.batch:
        if args.batch == "-":
            lines = sys.stdin.read().splitlines()
        else:
            with open(args.batch) as fh:
                lines = fh.read().splitlines()
        jobs = [json.loads(line) for line in lines if line.strip()]
    else:
        prompt = " ".join(args.prompt) or ("" if sys.stdin.isatty() else sys.stdin.read())
        if not prompt.strip():
            p.error("no prompt")
        jobs = [{"prompt": prompt, "kind": args.kind, "worker": args.worker, "dir": args.dir,
                 "edit": args.edit, "fanout": args.fanout}]
    for i, job in enumerate(jobs):
        if not isinstance(job, dict):
            continue  # do_job reports it as a bad-job row
        job.setdefault("id", str(i))
        if job.get("worker") and job["worker"] not in cfg["workers"]:
            p.error(f"unknown worker {job['worker']}")

    prune()
    outdir = CACHE / "runs" / time.strftime("%Y%m%d-%H%M%S")
    if not args.dry_run:
        outdir.mkdir(parents=True, exist_ok=True)
    width = args.parallel or int(cfg.get("max_parallel", 4))
    failed = False
    with ThreadPoolExecutor(max_workers=max(1, min(width, len(jobs)))) as pool:
        for results in pool.map(lambda j: do_job(j, cfg, args, outdir), jobs):
            for r in results:
                failed |= r["status"] not in ("ok", "planned")
                print(json.dumps(r), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
