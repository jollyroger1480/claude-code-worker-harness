#!/usr/bin/env bash
# ok() always succeeds, so "test && ok || bad" is safe here.
# shellcheck disable=SC2015
# Run every check in the repo. Touches nothing outside a throwaway temp folder.
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root" || exit 1
tmp="$(mktemp -d "${TMPDIR:-/tmp}/harness-tests.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
export PYTHONDONTWRITEBYTECODE=1
fails=0
step() { printf '\n== %s\n' "$1"; }
ok() { echo "ok: $1"; }
bad() { echo "FAIL: $1"; fails=$((fails + 1)); }

step "python byte-compile"
while IFS= read -r -d '' f; do
  if python3 -I -c 'import ast,sys; ast.parse(open(sys.argv[1]).read(), sys.argv[1])' "$f"; then ok "$f"; else bad "$f"; fi
done < <(find . -name '*.py' -not -path './.git/*' -print0 | sort -z)

step "json"
for f in settings.example.json hooks/model-router/routing.json swarm/swarm.json; do
  if python3 -I -m json.tool "$f" >/dev/null; then ok "$f"; else bad "$f"; fi
done

step "router and guard tests"
if python3 -I tests/test_router.py 2>&1 | tail -3; then ok "unittest"; else bad "unittest"; fi

step "shared files"
cmp -s hooks/guards/one-level-only.py swarm/leaf_guard.py && ok "swarm/leaf_guard.py = hooks/guards/one-level-only.py" \
  || bad "swarm/leaf_guard.py and hooks/guards/one-level-only.py differ (keep them identical)"

step "one-level guard tests"
if python3 -I tests/test_one_level.py 2>&1 | tail -3; then ok "unittest"; else bad "unittest"; fi

step "wait guard tests"
if python3 -m pytest --version >/dev/null 2>&1; then
  if python3 -m pytest -q -p no:cacheprovider tests/test_wait_guard.py 2>&1 | tail -3; then ok "pytest"; else bad "pytest"; fi
else
  echo "skip: pytest not installed"
fi

step "status line tests"
if python3 -I tests/test_free_workers.py 2>&1 | tail -3; then ok "unittest"; else bad "unittest"; fi

step "swarm tests"
if SWARM_CACHE="$tmp/swarm-cache" python3 -I tests/test_swarm.py 2>&1 | tail -3; then ok "unittest"; else bad "unittest"; fi

step "shell syntax"
for f in install.sh bin/grok-leaf tests/run_all.sh; do
  if bash -n "$f"; then ok "bash -n $f"; else bad "bash -n $f"; fi
done
if command -v shellcheck >/dev/null; then
  if shellcheck install.sh bin/grok-leaf tests/run_all.sh; then ok "shellcheck"; else bad "shellcheck"; fi
else
  echo "skip: shellcheck not installed"
fi

step "install.sh in a temp HOME"
h="$tmp/home"; mkdir -p "$h/.claude/agents"
printf '{"theme":"dark","autoCompactEnabled":false,"hooks":{"Stop":[{"hooks":[{"type":"command","command":"true"}]}]}}\n' > "$h/.claude/settings.json"
echo "my own architect" > "$h/.claude/agents/architect.md"
before="$(find "$h" -type f | wc -l)"
export XDG_CONFIG_HOME="$h/.config" XDG_DATA_HOME="$h/.local/share"
HOME="$h" CLAUDE_CONFIG_DIR='' HARNESS_BIN_DIR="$h/bin" ./install.sh --dry-run >/dev/null || bad "dry-run exit code"
[ "$(find "$h" -type f | wc -l)" -eq "$before" ] && ok "dry-run changed nothing" || bad "dry-run wrote files"
HOME="$h" CLAUDE_CONFIG_DIR='' HARNESS_BIN_DIR="$h/bin" ./install.sh >/dev/null || bad "install exit code"
n_hooks() { python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); print(sum(len(g["hooks"]) for v in d.get("hooks",{}).values() for g in v))' "$h/.claude/settings.json"; }
[ "$(n_hooks)" -eq 5 ] && ok "4 hooks added next to the existing one" || bad "hook count after install: $(n_hooks)"
[ -x "$h/bin/grok-leaf" ] && ok "grok-leaf installed" || bad "grok-leaf missing"
[ -x "$h/bin/swarm" ] && [ -x "$h/bin/swarm-openai-chat" ] && ok "swarm installed" || bad "swarm missing"
[ -f "$h/.config/swarm/swarm.json" ] && ok "example swarm config installed" || bad "swarm config missing"
cmp -s swarm/leaf_guard.py "$h/.local/share/swarm/leaf_guard.py" && [ -f "$h/.local/share/swarm/leaf_config.py" ] \
  && [ -f "$h/.local/share/swarm/patch_collect.py" ] && [ -f "$h/.local/share/swarm/wsl_ssh_proxy.py" ] && ok "setup-host leaf files installed" || bad "leaf files missing"
HOME="$h" SWARM_CACHE="$tmp/swarm-cache" "$h/bin/swarm" --setup-host worker1 --dry-run 2>/dev/null | grep -q '"step": "leaf-files"' \
  && ok "installed swarm finds its leaf files" || bad "installed swarm --setup-host --dry-run failed"
python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["autoCompactEnabled"] is False and d["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]=="250000"' "$h/.claude/settings.json" \
  && ok "auto-compact window added, user's autoCompactEnabled kept" || bad "auto-compact settings wrong"
SWARM_CACHE="$tmp/swarm-cache" "$h/bin/swarm" --dry-run -w agy "hello" >/dev/null 2>&1; rc=$?
[ "$rc" -le 1 ] && ok "installed swarm runs (rc $rc)" || bad "installed swarm failed: rc $rc"
SWARM_DEPTH=1 SWARM_CACHE="$tmp/swarm-cache" "$h/bin/swarm" --dry-run -w agy "hello" >/dev/null 2>&1; rc=$?
[ "$rc" -eq 3 ] && ok "installed swarm refuses inside a swarm job" || bad "expected exit 3 inside a swarm job, got $rc"
echo '{"workers":{},"lanes":{"ideas":[]}}' > "$h/.config/swarm/swarm.json"
ls "$h/.claude/agents/"architect.md.bak.* >/dev/null 2>&1 && ok "existing agent backed up" || bad "no backup of existing agent"
out="$(HOME="$h" CLAUDE_CONFIG_DIR='' HARNESS_BIN_DIR="$h/bin" ./install.sh)"
echo "$out" | grep -q '^install ' && bad "second run reinstalled files" || ok "second run is a no-op"
[ "$(n_hooks)" -eq 5 ] && ok "no duplicate hooks" || bad "hook count after rerun: $(n_hooks)"
# The installed hooks must run from their installed location.
echo '{"tool_name":"Agent","tool_input":{"description":"read the log","prompt":"read x","subagent_type":"general-purpose"}}' \
  | HOME="$h" MODEL_ROUTER_STATE_DIR="$tmp/state" python3 "$h/.claude/hooks/claude-harness/model-router/guard_agent_model.py" \
  | grep -q routine-worker && ok "installed guard routes to routine-worker" || bad "installed guard did not route"
echo '{"tool_name":"Bash","agent_id":"a1","tool_input":{"command":"swarm -k code hi"}}' \
  | python3 -I "$h/.claude/hooks/claude-harness/guards/one-level-only.py" \
  | grep -q '"deny"' && ok "installed one-level guard denies a sub-agent swarm call" || bad "installed one-level guard did not deny"
echo '{"model":{"display_name":"Opus"}}' | HOME="$h" python3 -I "$h/.claude/hooks/claude-harness/statusline/free_workers.py" \
  | grep -q "^Opus | free workers:" && ok "installed status line prints" || bad "installed status line printed nothing"
HOME="$h" CLAUDE_CONFIG_DIR='' HARNESS_BIN_DIR="$h/bin" ./install.sh --uninstall >/dev/null || bad "uninstall exit code"
[ "$(cat "$h/.claude/agents/architect.md")" = "my own architect" ] && ok "backup restored" || bad "backup not restored"
[ "$(n_hooks)" -eq 1 ] && ok "only the user's own hook remains" || bad "hook count after uninstall: $(n_hooks)"
python3 -I -c 'import json,sys; assert json.load(open(sys.argv[1]))["theme"]=="dark"' "$h/.claude/settings.json" \
  && ok "other settings kept" || bad "other settings lost"
[ ! -e "$h/bin/grok-leaf" ] && ok "grok-leaf removed" || bad "grok-leaf left behind"
[ ! -e "$h/bin/swarm" ] && ok "swarm removed" || bad "swarm left behind"
[ ! -e "$h/.local/share/swarm/leaf_guard.py" ] && ok "leaf files removed" || bad "leaf files left behind"
grep -q '"workers":{}' "$h/.config/swarm/swarm.json" && ok "user's swarm config kept" || bad "swarm config overwritten or removed"

step "grok-leaf without grok"
env -i HOME="$tmp/nohome" PATH=/usr/bin:/bin bin/grok-leaf "hello" >/dev/null 2>&1; rc=$?
[ "$rc" -eq 3 ] && ok "exit 3 when grok is missing" || bad "expected exit 3, got $rc"
bin/grok-leaf --always-approve hi >/dev/null 2>&1; rc=$?
[ "$rc" -eq 2 ] && ok "refuses --always-approve" || bad "expected exit 2, got $rc"
fake="sk-$(printf 'x%.0s' $(seq 1 24))"
CHEAP_LEAF_CMD='cat' bin/grok-leaf "key $fake" >/dev/null 2>&1; rc=$?
[ "$rc" -eq 4 ] && ok "refuses a prompt with a key in it" || bad "expected exit 4, got $rc"
[ "$(CHEAP_LEAF_CMD='tr a-z A-Z' bin/grok-leaf 'adapter works')" = "ADAPTER WORKS" ] \
  && ok "CHEAP_LEAF_CMD adapter" || bad "adapter output wrong"

echo
if [ "$fails" -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "$fails CHECK(S) FAILED"; fi
exit "$fails"
