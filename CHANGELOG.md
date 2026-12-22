# Changelog

## 2026-12-21: real reviewers, Opus cap, free-worker swarm, auto-compact at 250K

- **Real reviewers.** `code-reviewer` and `security-reviewer` are now read-only Opus agents (effort `high`, tools `Read, Grep, Glob, Bash`) that check every finding against the file. They replace the stubs that pointed at the `ocr` CLI; `ocr` is gone from the harness. Review jobs route to them, checked before execution, so "review this patch" is a review. A job that opens with an edit verb ("Fix the code-review findings") still goes to `opus-worker`.
- **Opus cap for shared-pool leaders.** When a spawn asks for a Fable or Mythos model, the pick is dropped (or set to `opus` on built-in types), because those models share one pool with a Fable or Mythos lead. `OPUS-REASON:` keeps the pick. Configured in `subagent_model_cap` in `routing.json`.
- **Cheap workers are read-only.** `quick-worker` and `routine-worker` get a `tools:` line without Edit or Write.
- **Architect on Opus.** `architect` moves to `claude-opus-5-5` at effort `xhigh`.
- **Context hook.** Two private steps: delegate at 150K, "compaction is close" at 200K. It never asks you to run `/compact` and tells Claude not to talk about context size. Claude Code compacts by itself at 250K: `install.sh` now adds `autoCompactEnabled: true` and `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW=250000` to `settings.json` when you have not set them.
- **Faster token estimate.** The transcript is read backwards in 128 KB chunks and stops at the first usage block; routing is loaded once per hook run.
- **New: `swarm`.** A dispatcher for free workers outside Claude: lanes by kind of job, fallback, fan-out, batch files, quota and failure cooldowns (honours a reported reset time), process-group kill on timeout, and it refuses paid or disabled workers. Ships with example workers (an OpenAI-compatible endpoint through `swarm-openai-chat`, an agent-CLI template, and `agy`) in `~/.config/swarm/swarm.json`. `--no-swarm` skips it.
- **Tests.** Router tests cover the reviewers, the cap and the edit-verb rule; new `tests/test_swarm.py` runs with fake workers and a local HTTP server; `run_all.sh` checks the swarm install and the auto-compact settings.

Existing installs: run `install.sh` again. Your edited agent files are backed up before they are replaced.

## 2026-11-20: reasoning effort per worker

Each worker file in `agents/` now pins a reasoning effort as well as a model, so cheap jobs stop thinking as hard as expensive ones.

| Worker | Model | Effort |
|---|---|---|
| `quick-worker` (lookup) | `claude-haiku-5-5` | `low` |
| `routine-worker` (read) | `claude-sonnet-5-5` | `low` |
| `opus-worker` (execution) | `claude-opus-5-5` | `medium` |
| `architect` (design) | `claude-fable-5-2` | `high` |

Why: the router already chose the cheapest model that fits the job, but effort was left unset. A worker on a different model than the main session does not take the session's level, so lookups and reads ran at their model's default. Pinning it per worker is the missing half of the saving.

To change a level, edit the `effort:` line in the worker file (`low`, `medium`, `high`, `xhigh` or `max`). A single call can still pass its own `effort`, and the `CLAUDE_CODE_EFFORT_LEVEL` environment variable overrides everything. Existing installs: run `install.sh` again, or add the `effort:` line to your four worker files by hand.

Tests: two new checks fail if a worker has no valid effort, or if a cheap worker is set higher than an expensive one.

## 2026-11-19: first release

Model router, context budget, guards, the cheap lane, demo video.
