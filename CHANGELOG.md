# Changelog

## 2026-12-25: the wait guard also stops long foreground sleeps

- **`no-self-matching-wait-loops.py`** refuses a foreground `sleep` of 10 seconds or more in the main session and names the better ways (background run, Monitor). Sub-agents, swarm workers, background runs and detached jobs may sleep; `HARNESS_ALLOW_SLEEP=1` before the command lets one through.
- Text a heredoc writes to a file is no longer read as a command, so a script or a doc with such a loop in it can be written.

Existing installs: run `install.sh` again.

## 2026-12-24: sonnet-worker, one tool list for every worker, design-pass skill

- **`sonnet-worker`.** Sonnet at `medium` effort for clear, bounded code changes with a check that proves them. It runs only when the lead names it, and hands back after two failed checks or when the job turns out bigger.
- **Tool list.** Every worker file names the same tools (`rg`, `ast-grep`, `fd`, `difft`, `yq`, `scc`, tokensave with its ToolSearch load line, `rtk`; coding workers also `sd`), each used if installed, else the plain command. The read-only workers' `tools:` lines gain `ToolSearch` and four tokensave lookups.
- **`design-pass` skill.** A method for performance work when small trims have run out. `mythos-worker` follows it.
- **README.** The installer adds four hook entries, not three.
- **Tests.** Router tests cover the named-only rule for both workers, the shared tool list and the save-as-you-go line.

Existing installs: run `install.sh` again.

## 2026-12-24: a worker for the hardest jobs, status line for running workers

- **`mythos-worker`.** Mythos 5.2 at `xhigh` effort for new designs, hard multi-file code and optimization research. It runs only when the lead names it; no keyword sends a job there, and every other sub-agent stays capped at Opus. Needs a plan with Mythos access.
- **`opus-worker` effort is `high`** (was `medium`).
- **Workers save as they go.** `opus-worker`, `architect` and `mythos-worker` are told to write findings to the report or worktree while they work, so a crash or compaction loses little.
- **Status line.** `hooks/statusline/free_workers.py` lists every worker running on this PC with its age: `swarm` jobs by harness and kind, remote ones as `Claude@host`, and one-shot runs started by hand. Optional; the README has the settings line.

Existing installs: run `install.sh` again. Your own `statusLine` setting is not changed.

## 2026-12-23: cleaner patches from remote jobs, resume, key redaction, job journal

- **Remote patches hold source only.** The change from a remote edit job no longer brings back build output or tool state. Ignored files, build dirs, nested repos, new binaries and files over 1 MB are left out and listed in `patch_skipped`. The new `patch` block in the swarm config sets the rules. File bytes, including CRLF line endings, survive the trip.
- **A patch that does not apply is now a failure.** The status is `patch-failed` and swarm exits 1; before, the job still said `ok`. The patch is saved. If the change could not be read back at all, the copy on the host is kept.
- **Resume after a refused command.** A worker with `resume_args` (the `agy@worker1` template has it) continues the same conversation when agy stops at a command its allowlist refuses, up to `max_resumes` times. Work that is still unfinished comes back as an unapplied patch with status `partial`.
- **Command lists for agy edit jobs.** `swarm --setup-host` writes `setup_host.agy_edit_permissions` to its own settings file on the host. Only edit jobs use it.
- **Keys are removed from prompts.** API keys, tokens, private keys and `password=...` values become `[REDACTED]` before a worker sees them.
- **Job journal.** `~/.cache/swarm/jobs.jsonl` gets a start row and an end row per worker run, without the prompt text.
- **`remote_path`.** One list of dirs put in front of `PATH` for remote jobs.
- **Tests.** The swarm tests cover all of the above with fake `ssh`, `rsync` and agy.

Existing installs: run `install.sh` again. Your own `~/.config/swarm/swarm.json` is not changed; copy the new keys (`max_resumes`, `remote_path`, `patch`, `agy_edit_permissions`, and the `agy@worker1` lines) from `swarm/swarm.json` if you want them.

## 2026-12-21: remote workers, setup-host, proxy forward, WSL helper

- **Remote workers.** A worker with `"host"` (an ssh alias) runs over ssh. swarm uses `BatchMode=yes` and `ConnectTimeout=8`, runs the worker in `~/swarm-jobs/<job>` under a remote timeout with `nice` and `ionice`, and checks the bin once per run. An unreachable host or a missing bin falls through to the next worker.
- **Shipping work.** A `-C` dir or an `--edit` job is copied there with rsync. Build junk, secret files and files over 50 MB are left out, and the result warns about any secret file it left out. An edit job's change comes back as a patch that is applied only if it applies cleanly. The remote copy is deleted afterwards.
- **One level only, remotely.** The leaf env goes on the remote command line, and a remote worker's prompt starts with a leaf line, so a nested `swarm` there exits 3.
- **`swarm --setup-host HOST [--dry-run]`.** Makes a host a leaf worker. It ships skills (with secret files and the `setup_host.skill_excludes` globs left out) and the standalone `leaf_guard.py` and `leaf_config.py`. Optional `rtk` and `tokensave` copies are tested on the host before they replace anything: a build that does not run there (for example `SIGILL`) is skipped and the old copy kept. Then it merges the guard, agy's skills entry, and any tool whose check runs into the host's Claude Code and agy configs. It never ships swarm, your config, router hooks or credentials.
- **Optional proxy forward.** With the `headroom` block enabled, a worker that has `headroom_env` reaches a local proxy through `ssh -R` on a per-job port. The port is health-checked on the host and retried. If the proxy is down, the job runs direct. Off by default.
- **`swarm/wsl_ssh_proxy.py`.** An ssh `ProxyCommand` that reaches a WSL distro through the Windows OpenSSH server (`sshd -i` per connection, banner check, short retry). The README has the ssh config and WSL1 notes.
- **Example config.** Disabled templates `claude@worker1` and `agy@worker1`, plus `headroom` and `setup_host` blocks.
- **One-level guard reads agy too.** `hooks/guards/one-level-only.py` also handles agy's hook format (`toolCall`), and `swarm/leaf_guard.py` is a byte-identical copy of it that runs on leaf machines. `install.sh` puts the swarm helpers in `${XDG_DATA_HOME:-~/.local/share}/swarm/`.
- **Tests.** The swarm tests cover remote runs, `--setup-host` and the proxy forward with fake `ssh` and `rsync`, plus `leaf_config.py` and the WSL proxy. `run_all.sh` checks that the guard and `leaf_guard.py` match and that the helpers are installed.

Existing installs: run `install.sh` again.

## 2026-12-21: one level of delegation, latest-model aliases

- **One level only.** Workers do their one job and report back to the lead; they never start more workers or sub-agents. If they are stuck or the job is bigger than the brief, they stop and say what they found and what they need. The new hook `hooks/guards/one-level-only.py` (Bash, Agent and Task) denies a sub-agent's new sub-agent and any Bash command that starts a worker (`swarm`, `grok-leaf`, `claude -p`, `agy -p` and similar); text that only mentions them is allowed. `install.sh` wires it into `settings.json` and `--uninstall` removes it.
- **Agent files.** Every worker states the rule; `opus-worker` and `architect` get `disallowedTools: Agent, Task`.
- **swarm marks its workers.** Each worker gets `SWARM_DEPTH=1` and `SWARM_LEAF=1` (plus `AGY_HARNESS_LEAF=1` for `agy`), and `swarm` exits with code 3 when it is started inside a swarm job.
- **Model aliases.** Worker files and `routing.json` use `opus`, `sonnet` and `haiku`, which Claude Code maps to the latest model of each family. The Opus cap sets `opus`.
- **Read-only workers can load skills.** `quick-worker`, `routine-worker` and both reviewers have `Skill` in their `tools:` list.
- **Tests.** New `tests/test_one_level.py`; the swarm tests cover the depth refusal and the worker marks; `run_all.sh` checks the installed hook and the installed swarm refusal.

Existing installs: run `install.sh` again.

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
