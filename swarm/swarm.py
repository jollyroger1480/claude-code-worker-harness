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
  swarm -w claude@worker1 -C ~/repo "..." a remote worker on another machine (over ssh)
  swarm --setup-host worker1 [--dry-run] make a machine a leaf worker (skills, leaf guard, tools)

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

Remote workers: a worker with "host" (an ssh alias) runs its argv over ssh (BatchMode,
ConnectTimeout) at low priority (nice 10, ionice idle) under a remote timeout. Its bin is
checked on the host once per run; an unreachable host is skipped and the lane falls through.
A job with a dir (-C) or any edit job ships the dir to ~/swarm-jobs/<job>/ on the host with
rsync (no build junk, no secret files). An edit job brings the change back as a git patch: changed
files plus new source files. Build output and tool state are left out per the "patch" block and
listed in "patch_skipped". It is applied here only if it applies cleanly, else the status is
"patch-failed" and the patch is saved. The remote copy is removed after, unless the change could
not be read back. "remote_path" names the dirs put in front of the job's PATH. The leaf marks
go on the remote command line, and the prompt gets the worker's prompt_prefix (by default a
line telling the remote agent it is a leaf). Optional: "headroom_env" on a worker plus an
enabled "headroom" block forwards a local proxy to the job over `ssh -R` (see README).

agy ends its run at the first refused command. With "resume_args" on the worker, swarm continues the
same conversation in the same job dir, at most "max_resumes" times. Still refused = the edits come
back as an unapplied patch, status "partial".

Keys, tokens and passwords found in a prompt are replaced with [REDACTED] before a worker sees it.
Job journal: ~/.cache/swarm/jobs.jsonl, one row at each worker start and one at its end (no prompts).
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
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
# Keys that must never leave this PC inside a prompt. Values are replaced, names kept.
SECRET_RES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}"
               r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
               r"|glpat-[A-Za-z0-9_-]{20,})"),
    re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]{20,}=*"),
)
# NAME=value, NAME: value and "NAME": "value" anywhere in a line, for secret-ish names (any case).
# Only values that look like secrets are replaced (see _kv_sub), so MAX_TOKENS = 4000 stays.
SECRET_KV_RE = re.compile(
    r"(?i)(?P<head>(?P<q>[\"']?)\b[A-Za-z0-9_.-]*"
    r"(?:api[_-]?key|key|token|secret|passw(?:or)?d|passphrase|pwd|credentials?|session|cookie|private|auth(?!ors?\b))"
    r"[A-Za-z0-9_.-]*(?P=q)\s*[=:]\s*)"
    r"(?:\"(?P<dq>[^\"\n]*)\"|'(?P<sq>[^'\n]*)'|(?P<bare>[^\s,;&\"'}\]]+))")
SSH = os.environ.get("SWARM_SSH", "ssh")
RSYNC = os.environ.get("SWARM_RSYNC", "rsync")
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
# Never shipped to a remote host (build junk); .git stays so diffs work.
SHIP_EXCLUDES = ["node_modules/", "target/", "build/", ".venv/", "venv/", "__pycache__/", ".pytest_cache/"]
# Secret files: never shipped, never brought back. id_rsa* etc., not id_* (that would drop id_utils.py).
SECRET_FILES = [".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "credentials*.json",
                "*credentials*", ".netrc", ".git-credentials", ".gitconfig", ".docker/config.json",
                ".kube/config", ".ssh/config", "auth.json", "*token*.json",
                "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*"]
LEAF_PROMPT = ("You are a leaf worker on a remote machine. Do the task yourself: do not start "
               "sub-agents, a swarm or any other worker. If you are stuck, say so in your answer.\n\n")
# Dirs put in front of a remote job's PATH when they exist there; swarm.json "remote_path" replaces it.
REMOTE_PATH = ["~/.local/bin", "~/bin"]
# What a new file must not be to come back in a patch; swarm.json "patch" overrides per key.
PATCH_RULES = {"exclude": [".tokensave/"], "markers": ["CMakeCache.txt", "CACHEDIR.TAG"], "max_new_file_kb": 1024}
PATCH_MARK = b"SWARM_PATCH "
# Runs on the host over ssh stdin. Installed beside this file or, like the leaf files, in the data dir.
COLLECTOR = next((p for p in (HERE / "patch_collect.py",
                              Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "swarm"
                              / "patch_collect.py") if p.exists()), HERE / "patch_collect.py")
_REMOTE: dict = {}
_REMOTE_LOCK = threading.Lock()
# Optional proxy forward (off unless swarm.json has "headroom": {"enabled": true}). A remote worker
# with "headroom_env" then reaches the local proxy through `ssh -R` on a per-job port bound to the
# host's 127.0.0.1 only; the env var it names is set to that address for the job.
HEADROOM_DEFAULTS = {
    "enabled": False,
    "url": "http://127.0.0.1:8787",   # the local proxy (SWARM_HEADROOM_URL overrides)
    "health_path": "/health",          # checked on the host, through the forward, before the job
    "health_match": "headroom-proxy",  # text the health reply must contain
    "port_first": 20000,               # remote ports: port_first + hash(job id) % port_count
    "port_count": 10000,
    "tries": 3,
}
FWD_FAIL_RE = re.compile(r"remote port forwarding failed|forwarding failed for listen port|SWARM_FWD_BAD", re.I)
FWD_BAD_RC = 97
# agy print mode ends the whole run at the first command its allowlist refuses (exit 0, this on stderr).
REFUSED_RE = re.compile(r"no output produced\b.*\bpermission\b", re.I)
REFUSED_RC = 98  # our own rc: still refused after the last resume
RESUME_MIN_S = 30  # no resume with less than this left of the job timeout
RESUME_PROMPT = (
    "Your last shell command was refused by the command allowlist of this job. Do not retry it, rephrase it or "
    "reach the same result another way; go on without it. Use only simple allowlisted commands, one per call. "
    "Continue the task from where you stopped, keep the edits you already made, and finish with the final reply "
    "the task asks for.")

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
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(str(time.time() + seconds))
    os.replace(tmp, path)


def available(name: str, cfg: dict, probe_remote: bool = True) -> tuple[bool, str]:
    """(ok, why). probe_remote=False skips the ssh check of a remote worker (fast callers, hooks)."""
    w = cfg["workers"].get(name)
    if not w:
        return False, "unknown worker"
    if w.get("disabled"):
        return False, f"disabled: {w['disabled']}"
    if w.get("enabled") is False:
        return False, "enabled: false"
    if not w.get("host") and not shutil.which(os.path.expanduser(w["bin"])):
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
    if w.get("host") and probe_remote:
        ok, why, _ = remote_check(w["host"], w["bin"])
        if not ok:
            return False, why
    return True, "ok"


def scrub(prompt: str) -> str:
    """Replace API keys, tokens, private keys and KEY=value values with [REDACTED]."""
    for rx in SECRET_RES:
        prompt = rx.sub(lambda m: (m.group(1) if rx.groups and m.group(1) else "") + "[REDACTED]", prompt)
    return SECRET_KV_RE.sub(_kv_sub, prompt)


def _kv_sub(m: re.Match) -> str:
    """Redact the value of a secret-ish NAME=value pair when it looks like a secret."""
    quote = '"' if m.group("dq") is not None else "'" if m.group("sq") is not None else ""
    val = m.group("dq") if quote == '"' else m.group("sq") if quote else m.group("bare")
    if len(val) < 8 or re.fullmatch(r"[0-9.,_]+", val) or val.startswith("[REDACTED"):
        return m.group(0)
    return m.group("head") + quote + "[REDACTED]" + quote


def ssh_argv(host: str, command: str) -> list[str]:
    return [SSH, *SSH_OPTS, host, "--", command]


def remote_check(host: str, binary: str) -> tuple[bool, str, str]:
    """(ok, why, remote $HOME), cached per (host, bin) for the run. Unreachable = not ok, never a crash."""
    key = (host, binary)
    with _REMOTE_LOCK:
        if key in _REMOTE:
            return _REMOTE[key]
    target = '"$HOME"/' + shlex.quote(binary[2:]) if binary.startswith("~/") else shlex.quote(binary)
    probe = 'printf "%s\\n" "$HOME"; command -v -- ' + target
    try:
        cp = subprocess.run(ssh_argv(host, probe), stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=25)
        home = (cp.stdout.split("\n") or [""])[0].strip()
        if cp.returncode == 255 or not home.startswith("/"):
            res = (False, f"host {host} unreachable: {(cp.stderr or '').strip()[-120:]}", "")
        elif cp.returncode != 0:
            res = (False, f"not installed on {host}", home)
        else:
            res = (True, "ok", home)
    except (subprocess.TimeoutExpired, OSError) as exc:
        res = (False, f"host {host} unreachable: {exc}", "")
    with _REMOTE_LOCK:
        _REMOTE[key] = res
    return res


def worker_env(w: dict, edit: bool) -> dict:
    """Extra env for a worker: its env, its env_<mode>, then the leaf marks (which always win)."""
    extra = dict(w.get("env") or {})
    extra.update(w.get(f"env_{'edit' if edit else 'read'}") or {})
    extra.update(leaf_env(w))
    return extra


def build_cmd(w: dict, prompt: str, edit: bool, workdir: str, home: str = "") -> tuple[list[str], dict]:
    """argv + env. home = the remote $HOME for a remote worker (a leading ~/ expands to it)."""
    mode = "edit" if edit else "read"
    argv = w.get(f"argv_{mode}") or w.get("argv_read")
    if not argv:
        raise ValueError(f"worker cannot {mode}")
    env = dict(os.environ)
    env.update(worker_env(w, edit))
    prefix = (w.get("prompt_prefix", LEAF_PROMPT if w.get("host") else "")
              + (w.get("prompt_prefix_edit", "") if edit else ""))
    vals = {"prompt": prefix + prompt, "dir": workdir}

    def expand(a: str) -> str:
        if home:
            return home + a[1:] if a.startswith("~/") else a
        return os.path.expanduser(a)
    # One pass, so a prompt that mentions {dir} is left alone.
    out = [re.sub(r"\{(prompt|dir)\}", lambda m: vals[m[1]], expand(a)) for a in argv]
    return out, env


def remote_path(w: dict, home: str) -> str:
    """Shell word for the job's PATH: the configured dirs that exist on the host, then the host's own PATH.
    A non-login ssh shell reads neither ~/.profile nor (past its interactive check) ~/.bashrc, so toolchain
    dirs set there are missing. "~/" is the remote $HOME; * may be used (~/.nvm/versions/node/*/bin)."""
    dirs = []
    for d in w.get("remote_path") or REMOTE_PATH:
        if not re.fullmatch(r"(~/|/)[\w./*@+-]+", d):
            raise ValueError(f"bad remote_path entry {d!r}")
        dirs.append(shlex.quote(home) + d[1:] if d.startswith("~/") else d)
    return ('"$(for d in ' + " ".join(dirs) + '; do if [ -d "$d" ]; then printf %s: "$d"; fi; done)$PATH"')


def remote_command(w: dict, argv: list[str], rdir: str, home: str, edit: bool, timeout: int,
                   extra_env: dict | None = None) -> str:
    """Shell line run on the host: cd to the job dir, remote timeout, nice 10 + ionice idle, leaf env."""
    timeout = max(1, int(timeout))
    head = ["timeout", "-k", "10", str(timeout), "nice", "-n", "10", "ionice", "-c3", "env"]
    env = {**worker_env(w, edit), **(extra_env or {})}
    head += [f"{k}={v}" for k, v in env.items() if re.fullmatch(r"[A-Za-z_]\w*", k)]
    return (f"cd {shlex.quote(rdir)} && export PATH={remote_path(w, home)} && exec "
            + " ".join(shlex.quote(a) for a in head + argv))


def headroom_cfg(cfg: dict) -> dict:
    h = dict(HEADROOM_DEFAULTS)
    h.update(cfg.get("headroom") or {})
    if os.environ.get("SWARM_HEADROOM_URL"):
        h["url"] = os.environ["SWARM_HEADROOM_URL"]
    return h


def headroom_addr(url: str) -> tuple[str, int] | None:
    """(host, port) of the local proxy when it accepts a connection, else None."""
    m = re.match(r"^https?://([^/:]+):(\d+)", url or "")
    if not m:
        return None
    addr = (m.group(1), int(m.group(2)))
    try:
        with socket.create_connection(addr, timeout=1.5):
            return addr
    except OSError:
        return None


def fwd_port(jid: str, attempt: int, h: dict | None = None) -> int:
    """Remote port for a job's forward: a hash of the job id, so concurrent jobs differ."""
    h = h or HEADROOM_DEFAULTS
    first, count = int(h["port_first"]), max(1, int(h["port_count"]))
    return first + int(hashlib.sha256(f"{jid}:{attempt}".encode()).hexdigest(), 16) % count


def fwd_check(port: int, h: dict | None = None) -> str:
    """Remote preamble: 127.0.0.1:<port> must answer as the proxy before the worker starts. With
    GatewayPorts=no sshd binds the forward on 127.0.0.1 and ::1 and calls it a success when only ::1
    binds, so ExitOnForwardFailure misses a port someone else holds on 127.0.0.1."""
    h = h or HEADROOM_DEFAULTS
    url = shlex.quote(f"http://127.0.0.1:{port}{h['health_path']}")
    match = shlex.quote(str(h["health_match"]))
    return (f"if command -v curl >/dev/null && ! curl -s -m 5 {url} | grep -q -- {match}; then "
            f"echo SWARM_FWD_BAD >&2; exit {FWD_BAD_RC}; fi; ")


def ssh_fwd_argv(host: str, command: str, rport: int, local: tuple[str, int]) -> list[str]:
    """ssh with a reverse forward host:127.0.0.1:rport -> local. Own connection (no mux), so the
    forward dies with the job; ExitOnForwardFailure stops before the command runs if rport is taken."""
    return [SSH, *SSH_OPTS, "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes",
            "-R", f"127.0.0.1:{rport}:{local[0]}:{local[1]}", host, "--", command]


def launch_remote(host: str, w: dict, argv: list[str], rdir: str, home: str, edit: bool, timeout: int,
                  jid: str, cwd: str, cfg: dict) -> tuple[str, int, str, dict]:
    """Run the worker over ssh. With the headroom block enabled and "headroom_env" on the worker, the
    job gets the local proxy through a reverse forward (that env var = http://127.0.0.1:<port> for this
    job only); proxy down here or no free port = the job runs direct."""
    h = headroom_cfg(cfg)
    var = w.get("headroom_env") if h.get("enabled") else None
    info: dict = {}
    local = headroom_addr(h["url"]) if var else None
    if var and not local:
        info["headroom"] = "down here; ran direct"
    if local:
        tries = max(1, int(h["tries"]))
        for attempt in range(tries):
            port = fwd_port(jid, attempt, h)
            cmd = fwd_check(port, h) + remote_command(w, argv, rdir, home, edit, timeout,
                                                      {var: f"http://127.0.0.1:{port}"})
            text, code, err = _run(ssh_fwd_argv(host, cmd, port, local), cwd, None, timeout + 30)
            if code in (255, FWD_BAD_RC) and FWD_FAIL_RE.search(err):
                continue
            info["headroom"] = f"127.0.0.1:{port}"
            return text, code, err, info
        info["headroom"] = f"no free forward port after {tries} tries; ran direct"
    text, code, err = _run(ssh_argv(host, remote_command(w, argv, rdir, home, edit, timeout)), cwd, None,
                           timeout + 30)
    return text, code, err, info


def parse_agy(text: str, code: int, err: str) -> tuple[str, int, str, str, bool]:
    """(reply, rc, stderr, conversation id, refused) of an agy run with --output-format json.
    A refused command ends the run with exit 0, and the reply may then be a half sentence written before
    the command, so denied_actions decides, not an empty reply. Output that is not agy JSON (killed run,
    crash) passes through."""
    refused = bool(REFUSED_RE.search(err))
    for line in reversed(text.splitlines()):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "conversation_id" not in obj:
            continue
        if obj.get("status") != "SUCCESS":
            code = code or 1
            err = f"{err}\nagy status {obj.get('status')}: {obj.get('error') or ''}".strip()
        return (str(obj.get("response") or "").strip(), code, err, str(obj["conversation_id"]),
                refused or bool(obj.get("denied_actions")))
    return text, code, err, "", refused


def run_resumed(host: str, w: dict, prompt: str, rdir: str, home: str, timeout: int, jid: str, cwd: str,
                cfg: dict) -> tuple[str, int, str, dict]:
    """An edit job on a worker with "resume_args" (agy): after a refused command, continue the same
    conversation in the same job dir, at most cfg["max_resumes"] times and within the one job timeout.
    By conversation id, never "most recent", so jobs running side by side cannot swap conversations."""
    max_resumes = int(cfg.get("max_resumes", 4))
    deadline = time.monotonic() + timeout
    argv, _ = build_cmd(w, prompt, True, rdir, home=home)
    bare = {**w, "prompt_prefix": "", "prompt_prefix_edit": ""}
    resumes, left = 0, timeout
    while True:
        text, code, err, info = launch_remote(host, w, argv, rdir, home, True, left, jid, cwd, cfg)
        text, code, err, conv, refused = parse_agy(text, code, err)
        if resumes:
            info["resumes"] = resumes
        if not refused or code != 0:
            return text, code, err, info
        left = int(deadline - time.monotonic())
        why = ("no conversation id" if not re.fullmatch(r"[\w-]+", conv) else
               f"cap {max_resumes}" if resumes >= max_resumes else
               "job timeout" if left < RESUME_MIN_S else "")
        if why:
            return text, REFUSED_RC, f"{err}\ncommand refused by the allowlist, {resumes} resumes, stopped: {why}", info
        resumes += 1
        argv, _ = build_cmd(bare, RESUME_PROMPT, True, rdir, home=home)
        argv += [a.replace("{conversation}", conv) for a in w["resume_args"]]


def secret_files(local: str) -> list[str]:
    """Files under local that match SECRET_FILES (excluded from the ship; the caller warns)."""
    found = []
    skip = {d.rstrip("/") for d in SHIP_EXCLUDES} | {".git"}
    for root, dirs, files in os.walk(local):
        dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            if any(fnmatch.fnmatch(f, pat) for pat in SECRET_FILES):
                found.append(os.path.relpath(os.path.join(root, f), local))
    return sorted(found)


def rsync_argv(src: str, dest: str, excludes: list[str] | None = None, extra: list[str] | None = None) -> list[str]:
    ex = [f"--exclude={p}" for p in (SHIP_EXCLUDES + SECRET_FILES if excludes is None else excludes)]
    return [RSYNC, "-a", *(extra or []), "-e", shlex.join([SSH, *SSH_OPTS]), *ex, src, dest]


BASE_REF = "refs/swarm/base"


def side_git(rdir: str) -> str:
    """git against a side git dir next to the job dir, so a shipped repo's own .git is untouched."""
    return f"git --git-dir={shlex.quote(rdir + '.git')} --work-tree=."


def tracked_files(local: str) -> bytes:
    """NUL-ended paths (relative to local) that the repo here tracks, b"" when local is not in a repo."""
    cp = subprocess.run(["git", "ls-files", "-s", "-z"], cwd=local, stdin=subprocess.DEVNULL, capture_output=True)
    if cp.returncode != 0:
        return b""
    rows = [row.split(b"\t", 1) for row in cp.stdout.split(b"\0") if row]
    root = os.fsencode(local)
    return b"".join(path + b"\0" for meta, path in rows
                    if not meta.startswith(b"160000") and not os.path.isdir(os.path.join(root, path)))


def patch_rules(cfg: dict) -> dict:
    return {**PATCH_RULES, **(cfg.get("patch") or {})}


def baseline_cmd(rdir: str, exclude: list[str]) -> str:
    """Remote: snapshot the shipped dir, so the patch holds only the worker's change. The base takes no ignored
    file and no tool state, except files the repo here tracks (tracked_files on stdin). Bytes are stored as
    they are (info/attributes), so a CRLF file gives a patch that fits the file here. When the shipped
    .git is not a repo (a worktree's pointer file names a path that exists only here) or is absent, point
    the host copy's .git at the side git dir, so git works for the worker. A pointer file, not GIT_DIR in
    the env: that would also hit git run by builds in other dirs (CMake FetchContent/CPM clones)."""
    g = side_git(rdir)
    excl = shlex.quote("\n".join(SHIP_EXCLUDES + SECRET_FILES + exclude) + "\n")
    attrs = shlex.quote("* -text !eol !filter !ident !working-tree-encoding\n")
    return (f"cd {shlex.quote(rdir)} && {g} init -q && printf %s {excl} > {shlex.quote(rdir + '.git/info/exclude')}"
            f" && printf %s {attrs} > {shlex.quote(rdir + '.git/info/attributes')}"
            f" && {g} add -A && {g} update-index --add --remove -z --stdin"
            f" && {g} ls-files -o -i --exclude-standard --directory -z > {shlex.quote(rdir + '.git/swarm-ignored')}"
            f" && {g} -c user.name=swarm -c user.email=swarm@localhost -c commit.gpgsign=false"
            " commit -q --allow-empty -m 'swarm base: the shipped files (history not shipped)'"
            f" && {g} update-ref {BASE_REF} HEAD"
            f" && {{ [ -d .git ] || {{ rm -f .git && printf 'gitdir: %s\\n' {shlex.quote(rdir + '.git')} > .git; }}; }}")


def fetch_patch(host: str, rdir: str, rules: dict) -> tuple[bytes | None, list[str], str]:
    """(patch, skipped new files, error) of the worker's change against the recorded base (not HEAD, which the
    worker can move). patch None = could not be read. Bytes end to end: text mode would turn CR into LF."""
    opts = {"dir": rdir, "git_dir": rdir + ".git", "base": BASE_REF, "markers": rules["markers"],
            "exclude": SHIP_EXCLUDES + SECRET_FILES + rules["exclude"], "max_kb": rules["max_new_file_kb"]}
    try:
        cp = _ssh_bytes(host, "python3 -I - " + shlex.quote(json.dumps(opts)), 300, COLLECTOR.read_bytes())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, [], str(exc)[-200:]
    if cp.returncode != 0:
        return None, [], cp.stderr.decode(errors="replace").strip()[-200:] or f"rc={cp.returncode}"
    head, _, patch = cp.stdout[max(cp.stdout.find(PATCH_MARK), 0):].partition(b"\n")
    try:
        info = json.loads(head[len(PATCH_MARK):])
    except ValueError:
        return None, [], f"no patch header from {host}"
    if hashlib.sha256(patch).hexdigest() != info["sha256"]:
        return None, [], f"patch damaged on the way: {len(patch)} of {info['bytes']} bytes"
    return patch, info["skipped"], ""


def apply_patch(patch: Path, workdir: str) -> tuple[bool, str]:
    """git apply in workdir (repo, repo subdir or plain dir). Applies only when --check passes."""
    pre = subprocess.run(["git", "rev-parse", "--show-prefix"], cwd=workdir, capture_output=True, text=True)
    base = ["git", "apply", "--whitespace=nowarn"]
    if pre.returncode == 0 and pre.stdout.strip():
        base.append(f"--directory={pre.stdout.strip()}")
    chk = subprocess.run(base + ["--check", str(patch)], cwd=workdir, capture_output=True, text=True)
    if chk.returncode != 0:
        return False, (chk.stderr or chk.stdout).strip()[-300:]
    done = subprocess.run(base + [str(patch)], cwd=workdir, capture_output=True, text=True)
    return done.returncode == 0, (done.stderr or "").strip()[-300:]


def _run(argv: list[str], cwd: str, env: dict | None, timeout: int) -> tuple[str, int, str]:
    # Own process group: on timeout the whole tree dies. A wrapper script that runs its
    # agent as a grandchild would survive a plain SIGKILL to the child and keep editing
    # while the fallback worker runs.
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return (out or "").strip(), proc.returncode, (err or "").strip()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            out = ""
        return (out or "").strip(), 124, "timeout"


def _ssh(host: str, command: str, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(ssh_argv(host, command), stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=timeout)


def _ssh_bytes(host: str, command: str, timeout: int, data: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(ssh_argv(host, command), input=data, capture_output=True, timeout=timeout)


def run_remote(name: str, w: dict, prompt: str, edit: bool, workdir: str, timeout: int, outdir: Path,
               ship: bool, cfg: dict) -> tuple[str, int, str, dict]:
    host = w["host"]
    ok, why, home = remote_check(host, w["bin"])
    if not ok:
        raise OSError(why)
    if ship:
        real = os.path.realpath(workdir)
        if real in ("/", os.path.realpath(Path.home())) or not os.path.isdir(real):
            raise ValueError(f"will not ship {workdir} to {host} (home, / or missing); pass -C <project dir>")
    jid = f"{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}-{uuid.uuid4().hex[:8]}"
    rdir = f"{home}/swarm-jobs/{jid}"
    extra: dict = {"host": host}
    rules = patch_rules(cfg)
    keep = False
    try:
        mk = _ssh(host, f"mkdir -p {shlex.quote(rdir)} && chmod 700 {shlex.quote(home + '/swarm-jobs')}", 30)
        if mk.returncode != 0:
            raise OSError(f"{host}: mkdir failed: {mk.stderr.strip()[-120:]}")
        if ship:
            warn = secret_files(workdir)
            if warn:
                extra["warnings"] = [f"secret files not shipped: {', '.join(warn[:10])}"]
            rs = subprocess.run(rsync_argv(workdir.rstrip("/") + "/", f"{host}:{rdir}/", extra=["--max-size=50m"]),
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
            if rs.returncode != 0:
                raise OSError(f"{host}: rsync failed rc={rs.returncode}: {rs.stderr.strip()[-120:]}")
        if edit:
            st = _ssh_bytes(host, baseline_cmd(rdir, rules["exclude"]), 300, tracked_files(workdir))
            if st.returncode != 0:
                raise OSError(f"{host}: baseline failed: {st.stderr.decode(errors='replace').strip()[-120:]}")
        local_cwd = workdir if os.path.isdir(workdir) else str(Path.home())
        if edit and w.get("resume_args"):
            text, code, err, info = run_resumed(host, w, prompt, rdir, home, timeout, jid, local_cwd, cfg)
        else:
            argv, _ = build_cmd(w, prompt, edit, rdir, home=home)
            text, code, err, info = launch_remote(host, w, argv, rdir, home, edit, timeout, jid, local_cwd, cfg)
        extra.update(info)
        if edit and code == 0 and text:
            diff, skipped, bad = fetch_patch(host, rdir, rules)
            if skipped:
                extra["patch_skipped"] = skipped
            if diff is None:
                keep = True
                extra.update(applied=False, patch_failed=True,
                             patch_note=f"could not read the change: {bad}; left on {host} in {rdir}")
            elif not diff:
                extra.update(applied=False, patch_note="no source change" + (" (see patch_skipped)" if skipped else
                                                                             ", worker changed no files"))
            else:
                patch = outdir / f"{jid}.patch"
                patch.write_bytes(diff)
                applied, note = apply_patch(patch, workdir)
                extra.update(patch=str(patch), applied=applied,
                             patch_note=f"applied to {workdir}" if applied else f"not applied: {note}")
                if not applied:
                    extra["patch_failed"] = True
        elif edit:
            # Failed for good (timeout, crash, resume cap): keep what it had done as a patch, never applied here.
            diff, skipped, _ = fetch_patch(host, rdir, rules)
            if diff:
                patch = outdir / f"{jid}.partial.patch"
                patch.write_bytes(diff)
                extra.update(partial=True, patch=str(patch), applied=False,
                             patch_note="partial work of an unfinished job, not applied")
                if skipped:
                    extra["patch_skipped"] = skipped
        return text, code, err, extra
    finally:
        try:
            if not keep:
                _ssh(host, f"rm -rf {shlex.quote(rdir)} {shlex.quote(rdir + '.git')}", 60)
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_one(name: str, cfg: dict, prompt: str, edit: bool, workdir: str, timeout: int, outdir: Path,
            ship: bool = False) -> dict:
    timeout = max(1, int(timeout))
    w = cfg["workers"][name]
    prompt = scrub(prompt)
    start = time.time()
    outfile = outdir / f"{name}-{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}.txt"
    extra: dict = {}
    if w.get("host"):
        w = {"remote_path": cfg.get("remote_path"), **w}
        text, code, err, extra = run_remote(name, w, prompt, edit, workdir, timeout, outdir, ship, cfg)
    else:
        argv, env = build_cmd(w, prompt, edit, workdir)
        text, code, err = _run(argv, workdir, env, timeout)
    outfile.write_text(text + ("\n\n--- stderr ---\n" + err if err else ""))
    status = "ok" if code == 0 and text else "fail"
    if status == "ok" and len(text) < 2000 and DEAD_RE.search(text):
        status, err = "fail", text[:300]
    refused = code == REFUSED_RC and bool(w.get("resume_args"))
    if status == "fail" and not refused and QUOTA_RE.search(err + text[-2000:]):
        status = "quota"
        set_cooldown(name, int(cfg.get("quota_cooldown_s", 3600)))
    if status == "quota":
        reset = RESET_RE.search(err + text[-2000:])
        if reset and any(reset.groups()):
            h, m, sec = (int(x or 0) for x in reset.groups())
            set_cooldown(name, h * 3600 + m * 60 + sec + 30)
    elif status == "fail" and not refused:  # a refused command says nothing about the worker's health
        set_cooldown(name, int(cfg.get("fail_cooldown_s", 300)))
    if status == "fail" and extra.pop("partial", False):
        status = "partial"
    if extra.pop("patch_failed", False) and status == "ok":  # the work is done but is not in the dir here
        status, err = "patch-failed", extra["patch_note"]
    return {
        "worker": name, "model": w.get("label", name), "status": status, "rc": code,
        "seconds": round(time.time() - start, 1), "output": str(outfile), "text": text[:4000],
        "error": err[-500:] if status != "ok" else "", **extra,
    }


def journal_label(prompt: str) -> str:
    """First non-empty prompt line, scrubbed of secrets, one line, at most 120 chars."""
    line = next((ln for ln in scrub(prompt).splitlines() if ln.strip()), "")
    return "".join(c if c.isprintable() else " " for c in line).strip()[:120]


def journal(row: dict) -> None:
    """Append one row to CACHE/jobs.jsonl under a file lock. Never lets a journal fault stop a job."""
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        fd = os.open(CACHE / "jobs.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write((json.dumps(row) + "\n").encode())
    except OSError as exc:
        print(f"swarm: job journal not written: {exc}", file=sys.stderr)


def run_journaled(name: str, cfg: dict, prompt: str, kind: str, edit: bool, workdir: str, timeout: int,
                  outdir: Path, ship: bool, ref: str = "") -> dict:
    """run_one with a start row and an end row in the job journal (matched by "job")."""
    w = cfg["workers"][name]
    argv = w.get("argv_edit" if edit else "argv_read") or []
    model = next((b for a, b in zip(argv, argv[1:]) if a == "--model"), w.get("label", name))
    start = time.time()
    base = {"job": uuid.uuid4().hex[:12], "ref": str(ref)[:80], "kind": kind, "worker": name,
            "host": w.get("host") or socket.gethostname(), "model": model, "cwd": workdir,
            "label": journal_label(prompt), "pid": os.getpid(), "start": round(start, 3)}
    journal({"event": "start", **base})
    end: dict = {"status": "error", "rc": None, "bytes": 0}
    try:
        res = run_one(name, cfg, prompt, edit, workdir, timeout, outdir, ship=ship)
        end = {"status": res["status"], "rc": res["rc"], "bytes": os.path.getsize(res["output"]),
               **{k: res[k] for k in ("resumes", "patch") if k in res}}
        return res
    finally:
        now = time.time()
        journal({"event": "end", **base, "end": round(now, 3), "seconds": round(now - start, 1), **end})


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
    # A remote worker gets the files only when the job names a dir or may edit.
    ship = bool(job.get("dir")) or edit
    try:
        fanout = max(1, int(job.get("fanout") or 1))
        timeout = int(job.get("timeout") or args.timeout)
    except (TypeError, ValueError):
        return [{"worker": None, "status": "bad-job", "kind": kind, "job": job.get("id", ""),
                 "note": "fanout/timeout must be numbers", "skipped": []}]
    names = [job["worker"]] if job.get("worker") else chain(kind, cfg, edit)
    results, skipped, partial = [], [], []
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
        host = cfg["workers"][name].get("host")
        if args.dry_run:
            row = {"worker": name, "status": "planned", "kind": kind, "edit": edit}
            if host:
                row.update(host=host, ship=ship)
            results.append(row)
            continue
        try:
            res = run_journaled(name, cfg, prompt, kind, edit, workdir, timeout, outdir, ship, job.get("id", ""))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            skipped.append(f"{name}: {exc}")
            continue
        res["kind"] = kind
        if res["status"] in ("ok", "patch-failed"):  # patch-failed: work done, the leader merges it; no re-run
            results.append(res)
        else:
            skipped.append(f"{name}: {res['status']} rc={res['rc']} {res['error'][-120:] if res['rc'] == REFUSED_RC else res['error'][:120]}")
            if res.get("patch"):
                partial.append({"worker": name, "patch": res["patch"], "output": res["output"]})
    if not results:
        results.append({"worker": None, "status": "no-worker", "kind": kind,
                        "note": "every worker in the lane failed or is unavailable; the leader does it"})
    for r in results:
        r["skipped"] = skipped
        if partial:
            r["partial"] = partial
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


# --- setup-host: make a machine a leaf worker -------------------------------------------------

LEAF_DIR = ".local/share/swarm-leaf"  # under the host's $HOME: leaf guard + config merger
LEAF_FILE_NAMES = ("leaf_guard.py", "leaf_config.py")
LEAF_SSH = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]  # big copies: own connection
HOOK_PROBE = '{"tool_name":"Bash","tool_input":{"command":"git status"}}'
SETUP_DEFAULTS = {
    "skills_dir": "~/.claude/skills",  # local skills shipped to the host's ~/.agents/skills
    "skill_excludes": [],              # skill folder globs never shipped (account or write skills)
    "bins": ["rtk", "tokensave"],      # optional tools copied when present here and different there
}


def leaf_files() -> list[Path]:
    """leaf_guard.py + leaf_config.py: next to this file (repo checkout or symlink install), else in
    $XDG_DATA_HOME/swarm (a copied install). Missing = FileNotFoundError."""
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "swarm"
    for d in (HERE, data):
        files = [d / n for n in LEAF_FILE_NAMES]
        if all(f.is_file() for f in files):
            return files
    raise FileNotFoundError(f"{' + '.join(LEAF_FILE_NAMES)} not found next to swarm or in {data}")


def skill_names(src: Path, excludes: list[str]) -> tuple[list[str], list[str]]:
    """(kept, dropped) skill dir names in src; dropped = matches an exclude glob."""
    kept, dropped = [], []
    if not src.is_dir():
        return kept, dropped
    for d in sorted(src.iterdir()):
        if not d.is_dir():
            continue
        (dropped if any(fnmatch.fnmatch(d.name, pat) for pat in excludes) else kept).append(d.name)
    return kept, dropped


AGY_EDIT_SETTINGS = f"~/{LEAF_DIR}/agy-edit.json"


def local_bin(name: str) -> str:
    """This machine's binary for a leaf tool ('' when absent)."""
    home_bin = Path.home() / ".local" / "bin" / name
    return str(home_bin) if home_bin.is_file() else (shutil.which(name) or "")


def bin_version(path: str) -> str:
    try:
        cp = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (cp.stdout.strip().splitlines() or [""])[0] if cp.returncode == 0 else ""


def leaf_config_spec(bins: dict[str, str], agy_edit: dict | None = None) -> dict:
    """What leaf_config.py merges on the host: the leaf guard for Claude Code and agy, agy's skills
    entry, and (when shipped) rtk hooks and the tokensave MCP. Each tool entry carries "needs": a check
    leaf_config.py runs on the host first, so a tool that does not run there is never wired.
    agy_edit = the command allow/deny lists for agy edit jobs (setup_host "agy_edit_permissions"). They go
    to our own AGY_EDIT_SETTINGS file, which only argv_edit passes (`agy --settings`), so read jobs and
    hand-run agy keep their own rules. No proxy URL (that is per job), no credentials."""
    guard = "python3 -I {home}/" + LEAF_DIR + "/leaf_guard.py"
    rtk = "{home}/.local/bin/rtk"
    checks: dict = {}
    claude_hooks = [{"event": "PreToolUse", "matcher": "Bash|Agent|Task", "command": guard, "timeout": 5}]
    agy_groups: dict = {"swarm-leaf-guard": {"enabled": True, "PreToolUse": [
        {"matcher": m, "hooks": [{"type": "command", "command": guard, "timeout": 5}]}
        for m in ("run_command", "invoke_subagent")]}}
    if "rtk" in bins:
        checks["rtk-claude"] = {"argv": [rtk, "hook", "claude"], "stdin": HOOK_PROBE}
        checks["rtk-antigravity"] = {"argv": [rtk, "hook", "antigravity"], "stdin": HOOK_PROBE}
        claude_hooks.insert(0, {"event": "PreToolUse", "matcher": "Bash", "command": f"{rtk} hook claude",
                                "needs": "rtk-claude"})
        agy_groups["rtk-rewrite"] = {"needs": "rtk-antigravity", "enabled": True, "PreToolUse": [
            {"matcher": "run_command", "hooks": [{"type": "command", "command": f"{rtk} hook antigravity",
                                                  "timeout": 10}]}]}
    files = [{"path": "~/.claude/settings.json", "kind": "claude-hooks", "hooks": claude_hooks},
             {"path": "~/.gemini/config/hooks.json", "kind": "agy-hooks", "groups": agy_groups},
             {"path": "~/.gemini/config/skills.json", "kind": "agy-skills",
              "entries": [{"path": "~/.agents/skills"}]}]
    if agy_edit:
        files.append({"path": AGY_EDIT_SETTINGS, "kind": "agy-permissions",
                      "permissions": {k: v for k, v in agy_edit.items() if not k.startswith("_")}})
    if "tokensave" in bins:
        checks["tokensave"] = {"argv": ["{home}/.local/bin/tokensave", "--version"]}
        ts = {"command": "{home}/.local/bin/tokensave", "args": ["serve"]}
        files += [{"path": "~/.claude.json", "kind": "mcp", "needs": "tokensave",
                   "servers": {"tokensave": {"type": "stdio", **ts, "env": {}}}},
                  {"path": "~/.gemini/config/mcp_config.json", "kind": "mcp", "needs": "tokensave",
                   "servers": {"tokensave": ts}}]
    return {"checks": checks, "files": files}


def setup_cfg(cfg: dict) -> dict:
    sh = dict(SETUP_DEFAULTS)
    sh.update(cfg.get("setup_host") or {})
    return sh


def setup_host_steps(host: str, cfg: dict, bins: dict[str, str] | None = None) -> list[tuple[str, list[str]]]:
    """Idempotent steps that make <host> a leaf worker.

    Ships: the skills dir (minus skill_excludes and secret files) to ~/.agents/skills, linked from
    ~/.claude/skills when that is missing; the standalone leaf guard + leaf_config.py to
    ~/.local/share/swarm-leaf/; each configured tool (rtk, tokensave) when the host's --version
    differs. Then leaf_config.py merges the guard, agy's skills entry and the tools that run there
    into ~/.claude/settings.json, ~/.claude.json and ~/.gemini/config/*.json (other keys kept).
    Never ships swarm, its config, the router hooks, agents or credentials."""
    sh = setup_cfg(cfg)
    src = Path(os.path.expanduser(str(sh["skills_dir"])))
    _, dropped = skill_names(src, [str(x) for x in sh["skill_excludes"] or []])
    ex = [f"--exclude=/{n}/" for n in dropped] + [f"--exclude={p}" for p in SECRET_FILES]
    if bins is None:
        bins = {n: v for n in sh["bins"] or [] if (pth := local_bin(n)) and (v := bin_version(pth))}
    steps = [
        ("dirs", ssh_argv(host, f"mkdir -p ~/.agents/skills ~/.gemini/config ~/.local/bin ~/{LEAF_DIR}/stage && "
                                "{ [ -e ~/.claude/skills ] || { mkdir -p ~/.claude && ln -sfn ~/.agents/skills ~/.claude/skills; }; } && "
                                # a native claude install without its ~/.local/bin link: link the newest version
                                "{ [ -e ~/.local/bin/claude ] || { v=$(ls -1 ~/.local/share/claude/versions 2>/dev/null"
                                " | sort -V | tail -n 1); [ -z \"$v\" ] || ln -sfn ~/.local/share/claude/versions/\"$v\""
                                " ~/.local/bin/claude; }; }")),
    ]
    if src.is_dir():
        steps += [
            ("skills", rsync_argv(str(src) + "/", f"{host}:.agents/skills/", excludes=[], extra=["-L", *ex])),
            ("claude-skills", ssh_argv(host, "if [ -d ~/.claude/skills ] && [ ! -L ~/.claude/skills ]; then "
                                             "cp -a ~/.agents/skills/. ~/.claude/skills/; fi")),
        ]
    steps.append(("leaf-files", [RSYNC, "-a", "--chmod=F755", "-e", shlex.join([SSH, *SSH_OPTS]),
                                 *[str(f) for f in leaf_files()], f"{host}:{LEAF_DIR}/"]))
    for name, ver in bins.items():
        steps.append((f"bin:{name}", ssh_argv(host, f'v=$(~/.local/bin/{name} --version 2>/dev/null | head -n 1); '
                                                    f'[ "$v" = {shlex.quote(ver)} ] && echo HAVE_BIN || echo NEED_BIN; '
                                                    "command -v zstd >/dev/null && echo HAS_ZSTD; true")))
    steps.append(("config", ssh_argv(host, f"python3 ~/{LEAF_DIR}/leaf_config.py apply "
                                           + shlex.quote(json.dumps(leaf_config_spec(bins, sh.get("agy_edit_permissions")), separators=(",", ":"))))))
    return steps


class BinDoesNotRun(Exception):
    """This machine's build of a leaf tool does not run on the host (CPU features, arch, libc)."""


def exit_reason(rc: int) -> str:
    """Readable cause for a shell exit status of a binary that would not run."""
    if rc > 128:
        try:
            sig = signal.Signals(rc - 128)
        except ValueError:
            return f"signal {rc - 128} rc={rc}"
        return f"{sig.name} rc={rc}" + (", Illegal instruction" if sig == signal.SIGILL else "")
    return {126: "cannot execute rc=126 (wrong arch or format?)", 127: "not found or no loader rc=127"}.get(
        rc, f"rc={rc}")


def ship_bin(host: str, name: str, want: str, remote_zstd: bool) -> tuple[int, str]:
    """Copy this machine's <name> to the host's ~/.local/bin as .<name>.swarm-new (zstd-compressed when
    both ends have zstd, resumable), test that it runs there (--version exits 0 and prints something),
    and only then rename it over the old one. A build that does not run on the host is deleted, the
    host's own binary stays, and BinDoesNotRun is raised. (rc, note)."""
    src = local_bin(name)
    stage = f"{LEAF_DIR}/stage"
    new = f".local/bin/.{name}.swarm-new"
    e = ["-e", shlex.join([SSH, *SSH_OPTS, *LEAF_SSH])]
    if shutil.which("zstd") and remote_zstd:
        st = os.stat(src)
        zst = CACHE / "bins" / f"{name}-{st.st_size}-{int(st.st_mtime)}.zst"
        zst.parent.mkdir(parents=True, exist_ok=True)
        # Parallel setup-host runs share this cache: build under a lock, into a unique temp file.
        with open(zst.parent / f".{name}.lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if not zst.exists():
                for old in zst.parent.glob(f"{name}-*.zst"):
                    if old != zst:
                        old.unlink(missing_ok=True)
                fd, tmp = tempfile.mkstemp(dir=zst.parent, prefix=f".{name}-", suffix=".tmp")
                os.close(fd)
                try:
                    subprocess.run(["zstd", "-19", "-T0", "-q", "-f", src, "-o", tmp], check=True,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=900)
                    os.replace(tmp, zst)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
        copy = [RSYNC, "-a", "--partial", *e, str(zst), f"{host}:{stage}/{name}.zst"]
        unpack = f"zstd -dqf ~/{stage}/{name}.zst -o ~/{new} && rm -f ~/{stage}/{name}.zst && "
    else:
        copy = [RSYNC, "-a", "-z", "--partial", *e, src, f"{host}:{new}"]
        unpack = ""
    cp = subprocess.run(copy, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3600)
    if cp.returncode != 0:
        return cp.returncode, f"copy failed: {cp.stderr.strip()[-200:]}"
    # Test run before the rename: exit 3 + NORUN <rc> when the new build cannot run there.
    fin = _ssh(host, unpack + f"chmod 755 ~/{new} && "
                              f"{{ t=$(~/{new} --version </dev/null 2>/dev/null); r=$?; "
                              f'if [ "$r" -ne 0 ] || [ -z "$t" ]; then rm -f ~/{new}; echo "NORUN $r"; exit 3; fi; }} && '
                              f"mv -f ~/{new} ~/.local/bin/{name} && ~/.local/bin/{name} --version | head -n 1", 300)
    got = fin.stdout.strip()
    if fin.returncode == 3 and got.startswith("NORUN "):
        parts = got.split()
        r = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1
        raise BinDoesNotRun("no version output, rc=0" if r == 0 else exit_reason(r))
    if fin.returncode != 0 or got != want:
        return 1, f"after copy: rc={fin.returncode} version={got!r} want={want!r} {fin.stderr.strip()[-120:]}"
    return 0, f"copied, now {got}"


def setup_host(host: str, cfg: dict, dry_run: bool) -> int:
    """Run the setup steps in order. A bin:<name> step never stops the later ones (a tool that cannot
    be copied or does not run there is reported and skipped; config then leaves it unwired)."""
    try:
        steps = setup_host_steps(host, cfg)
    except FileNotFoundError as exc:
        print(json.dumps({"step": "leaf-files", "rc": 1, "err": str(exc)}), flush=True)
        return 1
    rows, rc = [], 0
    for label, argv in steps:
        if dry_run:
            rows.append({"step": label, "argv": argv})
            continue
        try:
            cp = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
        except (OSError, subprocess.SubprocessError) as exc:
            cp = subprocess.CompletedProcess(argv, 1, "", str(exc))
        row = {"step": label, "rc": cp.returncode, "err": cp.stderr.strip()[-200:]}
        if label == "config":
            row["out"] = cp.stdout.strip().splitlines()
        if label.startswith("bin:") and cp.returncode == 0:
            name = label[4:]
            if "NEED_BIN" in cp.stdout:
                try:
                    row["rc"], row["note"] = ship_bin(host, name, bin_version(local_bin(name)), "HAS_ZSTD" in cp.stdout)
                except BinDoesNotRun as exc:
                    row["rc"], row["note"] = 0, f"skipped: local build does not run on {host} ({exc})"
                except (OSError, subprocess.SubprocessError) as exc:
                    row["rc"], row["note"] = 1, f"copy failed: {exc}"
            else:
                row["note"] = "current"
        rows.append(row)
        if row["rc"] != 0:
            rc = 1
            if not label.startswith("bin:"):
                break
    for row in rows:
        print(json.dumps(row), flush=True)
    return rc


def main(argv: list[str] | None = None) -> int:
    if depth() >= 1:
        print(REFUSED, file=sys.stderr)
        return 3
    _REMOTE.clear()
    p = argparse.ArgumentParser(prog="swarm", description=__doc__.split("\n\n")[0])
    p.add_argument("prompt", nargs="*")
    p.add_argument("-k", "--kind", choices=["code", "review", "research", "read", "ideas"])
    p.add_argument("-w", "--worker")
    p.add_argument("-C", "--dir")
    p.add_argument("--edit", action="store_true", help="worker may edit files in --dir")
    p.add_argument("--fanout", type=int, default=1)
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--batch", help="JSON-lines file, - for stdin")
    p.add_argument("--parallel", type=int, default=0, help="max jobs at once (default from swarm.json)")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--live", action="store_true", help="with --probe: send each worker a one-line test prompt")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--setup-host", metavar="HOST",
                   help="make HOST a leaf worker: skills, leaf guard, optional rtk/tokensave (never swarm or config)")
    args = p.parse_args(argv)
    cfg = load()

    if args.setup_host:
        return setup_host(args.setup_host, cfg, args.dry_run)

    if args.probe:
        outdir = CACHE / "runs" / ("probe-" + time.strftime("%Y%m%d-%H%M%S"))
        def probe(name: str) -> dict:
            ok, why = available(name, cfg)
            w = cfg["workers"][name]
            row = {"worker": name, "available": ok, "why": why, "cost": w.get("cost")}
            if w.get("host"):
                row["host"] = w["host"]
            if ok and args.live:
                outdir.mkdir(parents=True, exist_ok=True)
                try:
                    res = run_one(name, cfg, "Reply with the single word OK.", False, str(Path.home()),
                                  min(args.timeout, 120), outdir)
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    res = {"status": "fail", "seconds": 0, "error": str(exc)}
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
