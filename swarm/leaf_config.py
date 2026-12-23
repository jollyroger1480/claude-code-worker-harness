#!/usr/bin/env python3
"""Merge the leaf guard and optional token tooling (rtk hook, tokensave MCP) into a leaf host's
agent configs (Claude Code and Antigravity agy).

Shipped by `swarm --setup-host` to ~/.local/share/swarm-leaf/ and run there; stdlib only.

  leaf_config.py apply '<spec json>'

spec = {"checks": {"rtk-claude": {"argv": ["{home}/.local/bin/rtk", "hook", "claude"], "stdin": "..."}},
        "files": [{"path": "~/.claude/settings.json", "kind": "claude-hooks", "hooks": [...]},
                  {"path": "~/.claude.json", "kind": "mcp", "servers": {...}, "needs": "tokensave"},
                  {"path": "~/.gemini/config/hooks.json", "kind": "agy-hooks", "groups": {...}},
                  {"path": "~/.gemini/config/skills.json", "kind": "agy-skills", "entries": [...]}]}

"needs": <check name> on a file, a claude hook or an agy group: that entry is merged only when the
check passes here (argv exits 0 and prints something), so a tool that does not run on this host
(wrong CPU, too old for the subcommand) is never wired. An unknown check name counts as failed.

A file is created when absent and merged when present: unrelated keys are never touched, an
entry is added only when the same command / server / group is not already there (idempotent).
A file that is not valid JSON is left alone and reported. "{home}" in any string is the $HOME here.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile


def subst(obj, home: str):
    if isinstance(obj, str):
        return obj.replace("{home}", home)
    if isinstance(obj, list):
        return [subst(x, home) for x in obj]
    if isinstance(obj, dict):
        return {k: subst(v, home) for k, v in obj.items()}
    return obj


def merge_claude_hooks(data: dict, hooks: list[dict]) -> dict:
    """hooks = [{"event", "matcher", "command", "timeout"?}]; adds each unless its command is already
    wired under that event (any matcher group). Existing hooks and other settings stay as they are."""
    out = copy.deepcopy(data)
    events = out.setdefault("hooks", {})
    for h in hooks:
        groups = events.setdefault(h["event"], [])
        have = {x.get("command") for g in groups if isinstance(g, dict) for x in (g.get("hooks") or [])
                if isinstance(x, dict)}
        if h["command"] in have:
            continue
        entry = {"type": "command", "command": h["command"]}
        if h.get("timeout"):
            entry["timeout"] = h["timeout"]
        groups.append({"matcher": h.get("matcher", ""), "hooks": [entry]})
    return out


def merge_mcp(data: dict, servers: dict) -> dict:
    """Set mcpServers[name] for each named server (ours to own); other servers and keys stay."""
    out = copy.deepcopy(data)
    out.setdefault("mcpServers", {}).update(copy.deepcopy(servers))
    return out


def merge_agy_hooks(data: dict, groups: dict) -> dict:
    """agy ~/.gemini/config/hooks.json is {group name: {...}}; our named groups are set, others stay."""
    out = copy.deepcopy(data)
    out.update(copy.deepcopy(groups))
    return out


def merge_agy_skills(data: dict, entries: list[dict]) -> dict:
    """agy skills.json is {"entries": [{"path": ...}]}; an entry is added when its path is not listed."""
    out = copy.deepcopy(data)
    have = out.setdefault("entries", [])
    paths = {e.get("path") for e in have if isinstance(e, dict)}
    for e in entries:
        if e.get("path") not in paths:
            have.append(copy.deepcopy(e))
            paths.add(e.get("path"))
    return out


def merge_agy_permissions(data: dict, permissions: dict) -> dict:
    """agy settings JSON {"permissions": {"allow": [...], "deny": [...]}}: the lists named here are set
    whole, so a rule taken out of the spec goes away on the next run. Other lists and keys stay."""
    out = copy.deepcopy(data)
    out.setdefault("permissions", {}).update(copy.deepcopy(permissions))
    return out


MERGERS = {
    "claude-hooks": lambda d, f: merge_claude_hooks(d, f["hooks"]),
    "mcp": lambda d, f: merge_mcp(d, f["servers"]),
    "agy-hooks": lambda d, f: merge_agy_hooks(d, f["groups"]),
    "agy-skills": lambda d, f: merge_agy_skills(d, f["entries"]),
    "agy-permissions": lambda d, f: merge_agy_permissions(d, f["permissions"]),
}


def apply_file(f: dict, home: str) -> str:
    path = os.path.expanduser(f["path"]) if f["path"].startswith("~/") else f["path"]
    f = subst(f, home)
    data: dict = {}
    mode = 0o600 if os.path.basename(path) == ".claude.json" else 0o644
    if os.path.exists(path):
        try:
            with open(path) as fh:
                text = fh.read()
            # Tools such as agy create an empty file on first run; that is an empty config.
            data = json.loads(text) if text.strip() else {}
        except ValueError:
            return f"{path}: not valid JSON, left alone"
        if not isinstance(data, dict):
            return f"{path}: not a JSON object, left alone"
        mode = os.stat(path).st_mode & 0o777
    new = MERGERS[f["kind"]](data, f)
    if new == data and os.path.exists(path):
        return f"{path}: unchanged"
    path = os.path.realpath(path)  # a symlinked config is updated at its target
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".leaf-")
    with os.fdopen(fd, "w") as fh:
        json.dump(new, fh, indent=2)
        fh.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return f"{path}: updated"


def run_check(check: dict) -> bool:
    """True when check["argv"] runs here: exit 0 and some stdout (stdin = check["stdin"], if any)."""
    try:
        cp = subprocess.run(check["argv"], input=check.get("stdin", ""), capture_output=True, text=True,
                            timeout=20)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError):
        return False
    return cp.returncode == 0 and bool(cp.stdout.strip())


def drop_unmet(spec: dict, home: str) -> tuple[list[dict], list[str]]:
    """(files with every entry whose "needs" check fails removed, notes). "needs" keys are stripped."""
    checks = subst(spec.get("checks") or {}, home)
    ok: dict[str, bool] = {}

    def met(name) -> bool:
        if name is None:
            return True
        if name not in ok:
            ok[name] = name in checks and run_check(checks[name])
        return ok[name]

    files, notes = [], []
    for f in spec.get("files", []):
        f = copy.deepcopy(f)
        need = f.pop("needs", None)
        if not met(need):
            notes.append(f"{f['path']}: not wired, check {need} failed here")
            continue
        if f["kind"] == "claude-hooks":
            kept = []
            for h in f["hooks"]:
                if met(h.get("needs")):
                    kept.append({k: v for k, v in h.items() if k != "needs"})
                else:
                    notes.append(f"{f['path']}: {h['command']} not wired, check {h['needs']} failed here")
            f["hooks"] = kept
        elif f["kind"] == "agy-hooks":
            groups = {}
            for name, g in f["groups"].items():
                if met(g.get("needs")):
                    groups[name] = {k: v for k, v in g.items() if k != "needs"}
                else:
                    notes.append(f"{f['path']}: group {name} not wired, check {g['needs']} failed here")
            f["groups"] = groups
        files.append(f)
    return files, notes


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "apply":
        print(__doc__, file=sys.stderr)
        return 2
    spec = json.loads(argv[1])
    home = os.path.expanduser("~")
    bad = 0
    files, notes = drop_unmet(spec, home)
    for note in notes:
        print(note)
    for f in files:
        msg = apply_file(f, home)
        bad += "left alone" in msg
        print(msg)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
