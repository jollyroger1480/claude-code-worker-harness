# Claude Code Worker Harness

![A ship's helm linked to six lit workbenches: one lead, many workers](assets/hero.jpg)

A small set of Claude Code hooks, agents, skills and one dispatcher that make the main Claude session act as a lead. The lead keeps the planning and judgment and hands each job to the worker tier that suits it: code changes to an execution worker, design to an architect, long reads to a cheaper read worker, lookups to the cheapest one. Code and security reviews go to real read-only reviewer agents that check every finding against the file. When the lead runs on a shared-pool model (Fable or Mythos), its sub-agents are capped at Opus so they do not eat the lead's pool. Bounded leaf jobs can go to free workers outside Claude through `swarm`, with fallback when one is down or out of quota. A context hook pairs with Claude Code's own auto-compaction at 250K tokens, so the session never has to stop and ask you to compact.

Using Google Antigravity? See [agy-worker-harness](https://github.com/jollyroger1480/agy-worker-harness), the same idea for the `agy` CLI. It bundles the same `swarm`.

[![One-minute demo: the router sending sample jobs to each worker (click to play)](assets/harness-demo-poster.jpg)](assets/harness-demo.mp4)

One-minute demo ([file in this repo](assets/harness-demo.mp4)). Every terminal pane in it is the real hook run on sample calls. Music: "Arturia Acid" by Doctor_Dreamchip, CC0, from Freesound.

**Support and links.** Free to use. If it saved you time, a tip is welcome but never expected.

- Tip (Cash App): [$jollyroger1480](https://cash.app/$jollyroger1480)
- Bitcoin: `bc1qydycnf5pjhez5d0mrgmmumyv2g5nc63mwet89j`
- eBay store: [Buccaneer Salvage](https://www.ebay.com/str/buccaneersalvage)
- YouTube: [@BuccaneerSalvage](https://www.youtube.com/@BuccaneerSalvage)
- X: [@jollyroger1480](https://x.com/jollyroger1480)

## The routing idea

Every `Agent` (or `Task`) call goes through one PreToolUse hook, `hooks/model-router/guard_agent_model.py`. It reads the job description and the top of the prompt, works out what kind of job it is, and sets `subagent_type` to the matching worker. It also strips any `model` argument, because the model is pinned in each worker's agent file.

| Role | Worker (`agents/*.md`) | Default model | Effort | Tools | Gets |
|---|---|---|---|---|---|
| Lead | the main session | your session model | your session level | all | planning, judgment, final checks |
| Execution | `opus-worker` | `opus` | `high` | all | code changes, file edits, running a task |
| Architecture | `architect` | `opus` | `xhigh` | all | design decisions, plan reviews |
| Review | `code-reviewer`, `security-reviewer` | `opus` | `high` | read-only | review a diff, a patch or a worker's code |
| Deep | `mythos-worker` | `claude-mythos-5-2[1m]` | `xhigh` | all | the hardest jobs, and only when the lead names it |
| Everyday code | `sonnet-worker` | `sonnet` | `medium` | all | clear, bounded changes with a check, and only when the lead names it |
| Read | `routine-worker` | `sonnet` | `low` | read-only | read a document or log and report back |
| Lookup | `quick-worker` | `haiku` | `low` | read-only | status, grep, where-is questions |
| Free workers | `swarm` (outside Claude) | whatever you configure | - | per worker | bounded leaf jobs: tests, drafts, summaries, second-opinion reviews |
| Cheap lane | `lowtier` skill + `bin/grok-leaf` | Grok CLI, or any CLI you plug in | low | none | short self-contained chores, image prompts |

Each worker file pins a reasoning effort (`effort:` in its frontmatter, one of `low`, `medium`, `high`, `xhigh`, `max`), so lookups and reads do not think as hard as design work. Without it a worker on a different model than the session does not take the session level and runs at that model's default. Change the line to taste; a single call can still pass its own `effort`, and the `CLAUDE_CODE_EFFORT_LEVEL` environment variable overrides all of it.

The worker files use the aliases `opus`, `sonnet` and `haiku`, which Claude Code resolves to the latest model of that family, so they do not go stale when a new version ships. Pin a full model id in the `model:` line if you need a fixed version.

The reviewers and the two cheap workers have a `tools:` line with no Edit or Write, so they cannot change files. The line includes `Skill`, so they can still load skills, and `ToolSearch` with four [tokensave](https://github.com/aovestdipaperino/tokensave) lookup tools for callers and impact.

Every worker file carries the same short tool list (`rg`, `ast-grep`, `fd`, `difft`, `yq`, `scc`, tokensave, `rtk`; coding workers also `sd`). Each is used if installed; otherwise the worker falls back to the plain command. The reviewers are told to confirm each finding against the file and drop what they cannot confirm.

Rules the guard applies:

- A plain `general-purpose` spawn goes to the read worker unless the prompt contains `OPUS-REASON:` followed by a reason. Expensive workers have to be asked for on purpose.
- Review is checked before execution, so "review this patch" goes to `code-reviewer`, and "security review of ..." goes to `security-reviewer`. A job that opens with an edit verb ("Fix the code-review findings in parser.py", "Apply the security review fixes") is execution and goes to `opus-worker`.
- Hard-thinking words in the job (solve, debug, investigate, audit and similar) are never sent to the read or lookup worker.
- **Opus cap for shared-pool leaders.** If a spawn asks for a Fable or Mythos model, the pick is dropped (or set to `opus` for built-in types like `Plan`), because those models share one usage pool with a Fable or Mythos lead. `OPUS-REASON:` in the prompt keeps the pick. The markers and the cap live in `subagent_model_cap` in `routing.json`.
- `mythos-worker` runs only when the lead names it; no keyword sends a job there. It uses the most quota, and it needs a plan with Mythos access: without that, delete `agents/mythos-worker.md` or change its `model:` line.
- `sonnet-worker` also runs only when the lead names it, because a prompt alone does not show whether a job is easy. It hands back after two failed checks or when the job turns out bigger, and the lead passes it to `opus-worker`.
- `subagent_type: lowtier` is denied with a message that points Claude to the `lowtier` skill, because that work should not start a Claude sub-agent at all.
- Built-in types `Explore`, `Plan`, `fork`, `claude-code-guide`, `statusline-setup` and `web-fetch` pass through untouched, apart from the Opus cap.
- Bad hook input never blocks a call: the hook exits quietly and Claude Code carries on.

The roles, model ids, cap and thresholds live in `hooks/model-router/routing.json`. Set `MODEL_ROUTER_CONFIG` to use a different file. The file is read once per hook run.

## How the context budget works

`hooks/model-router/context_budget.py` runs on every prompt (UserPromptSubmit). It reads the token usage of the last reply from the end of the session transcript, scanning backwards in 128 KB chunks and stopping at the first usage block (it gives up after 2 MB, so it stays fast on huge transcripts). It speaks at two points set in `routing.json`:

- `context_delegate_tokens` (150K): hand long reads, searches and logs to the read and lookup workers or `swarm`, and keep only their conclusions.
- `context_warn_tokens` (200K): auto-compaction is close; finish the current step and keep open work in the task list so the summary carries it.

Both notes are private guidance to Claude. They tell it not to talk about context size or compaction, and never to ask you to run `/compact`. Compaction itself is Claude Code's job: it compacts by itself at `context_limit_tokens` (250K) when these two settings are on, and `install.sh` adds them if you have not set them:

```json
{
  "autoCompactEnabled": true,
  "env": { "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "250000" }
}
```

Each note is said once per session (again after a compaction brings the count back down). The hook never compacts, deletes or edits anything itself. It keeps a small state file per session in `${MODEL_ROUTER_STATE_DIR:-${XDG_CACHE_HOME:-~/.cache}/model-router}`.

## Free workers: swarm

`swarm/swarm.py` (installed as `swarm`) sends a job to free workers outside Claude, by kind of job. Each kind (`code`, `review`, `research`, `read`, `ideas`) has a lane: an ordered list of workers. The first available worker gets the job; if it fails, times out, prints an error reply or hits a quota, the next one is tried.

```bash
swarm --probe                                   # which workers are available (add --live to send each a test prompt)
swarm -k code -C ~/repo --edit "Add unit tests for parser.py"
swarm -k review --fanout 3 -C ~/repo "Review git diff HEAD for bugs"   # same job to 3 workers
swarm -w openai-compat "Draft ten edge-case inputs for an email parser"
swarm --batch jobs.jsonl                        # one {"kind","prompt","dir","edit"} per line, run in parallel
swarm --dry-run -k code "..."                   # show the plan, run nothing
```

- **Fallback and cooldowns.** A worker that hits a quota sits out for an hour, or until the reset time it reports ("resets in 38m"). A worker that fails sits out for five minutes.
- **Only free workers.** A worker whose `cost` is not `free` runs only if it is marked `allowed`. Disabled workers, workers whose program is not installed, and workers missing a variable in `needs_env` are skipped.
- **Clean timeouts.** Each worker runs in its own process group, so a timeout kills the whole tree, not just a wrapper script.
- **OAuth workers stay interactive.** A worker marked `oauth` refuses to run under systemd or cron.
- **Output.** One JSON line per job on stdout; full outputs in `~/.cache/swarm/runs/` (pruned after 3 days). `~/.cache/swarm/jobs.jsonl` gets one row when a worker starts and one when it ends: worker, model, status, time, and the first line of the prompt with keys removed, never the whole prompt. When every worker in the lane is down, it says so and the lead does the job itself.

The workers are examples you edit. Turn one off with `"enabled": false`, and reorder a lane to change who goes first. The config is `~/.config/swarm/swarm.json` (installed from `swarm/swarm.json` only if you have none; set `SWARM_CONFIG` to use another file). It ships with three:

- `openai-compat`: any free OpenAI-compatible chat endpoint (a local llama.cpp, vLLM or LM Studio server, or a provider's free tier), through the small `swarm-openai-chat` helper. Set `SWARM_OPENAI_BASE_URL`, `SWARM_OPENAI_MODEL` and, if needed, `SWARM_OPENAI_API_KEY`. Text only, no tools.
- `agent-cli`: a template for a coding agent CLI that can read and edit a repo. It is disabled until you point it at one you have.
- `agy`: the Google Antigravity CLI in plan or accept-edits mode. It uses your Antigravity quota; set `allowed` to `false` to keep swarm off it.

Treat free-worker output as a draft: read the diff, run the tests, and have `code-reviewer` check it before you call it done. Never send keys, private data or unpublished files to a free worker.

## Remote workers (optional)

A worker can run on another machine over ssh. Give it `"host"`: an ssh alias that logs in with a key. swarm uses `BatchMode=yes` and `ConnectTimeout=8`, so a password prompt counts as down. A `bin` or argv path that starts with `~/` means the remote home. The bundled config has two templates, `claude@worker1` and `agy@worker1`, which are off by default. To use one: set `host`, log in to that CLI on the remote machine, run `swarm --setup-host <host>`, and delete the `disabled` line.

```bash
swarm -w claude@worker1 -C ~/repo "Explain the retry logic in client.py"
swarm -w claude@worker1 -C ~/repo --edit "Add a test for the empty-input case"
swarm --setup-host worker1 --dry-run    # print the setup steps, run nothing
```

How a remote job runs:

- **Check.** swarm checks `bin` on the host with `command -v`, once per run. If the host is unreachable or the bin is missing, the worker is skipped and the next one in the lane is tried. `swarm --probe` and `--dry-run` show the host.
- **Run.** The argv runs in `~/swarm-jobs/<job>/` under `timeout`, `nice -n 10` and `ionice -c3`. Every argument is shell-quoted.
- **Ship.** A job with `-C`, or any `--edit` job, first copies the dir there with rsync. Some files are left out:
  - build junk: `node_modules`, `target`, `build`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`;
  - secret files: `.env*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `credentials*`, `.netrc`, `.git-credentials`, `auth.json`, `*token*.json`, and ssh keys such as `id_rsa*`;
  - any file over 50 MB.

  The result row warns when a secret file was left out. Nothing is rsynced with `--delete`. A read job without `-C` ships nothing.
- **Bring back.** An edit job snapshots the copy in a side git dir. When the worker is done, its change comes back as a `git diff --binary` patch.
  - The patch holds changed files plus new files that look like source. Git-ignored files, build dirs (a new dir with a `CMakeCache.txt` or `CACHEDIR.TAG` in it), nested repos, new binaries, files over 1 MB and secret files stay out. The result row lists them in `patch_skipped`. The `patch` block in the config changes these rules.
  - The patch is applied here only if `git apply --check` passes. Otherwise the status is `patch-failed`, swarm exits 1, and the row names the saved patch file. The job is not handed to another worker, because the work is already done.
  - The remote copy is deleted after the job, unless the change could not be read back. Then the row says where it is.
- **PATH.** `remote_path` in the config lists the dirs put in front of the job's `PATH` when they exist on the host, so tools such as `cargo` are found. Globs work (`~/.nvm/versions/node/*/bin`).
- **Resume after a refused command.** `agy -p` ends its run at the first command its allowlist refuses. A worker with `resume_args` continues the same conversation in the same job dir, at most `max_resumes` times and within the job's timeout. If it is still refused, the edits come back as a saved patch that is not applied, with status `partial`.
- **One level only.** `SWARM_DEPTH`, `SWARM_LEAF` and the worker's own `env` go on the remote command line. A `swarm` started there refuses to run (exit 3). The prompt starts with the worker's `prompt_prefix`. A remote worker without a prefix gets a default line that says it is a leaf worker. The Claude template also passes `--disallowedTools "Agent Task"`.
- **Keys are taken out of prompts.** API keys, tokens, private keys and `password=...` style values are replaced with `[REDACTED]` before any worker, local or remote, sees the prompt. This is a safety net that matches known patterns: still keep keys and private data out of prompts.

### Set up a leaf machine: `swarm --setup-host HOST`

This makes HOST a leaf worker. Running it twice is safe. `--dry-run` prints each step's command and runs nothing. The steps, in order:

1. **dirs**: creates `~/.agents/skills`, `~/.gemini/config`, `~/.local/bin` and `~/.local/share/swarm-leaf`. If `~/.claude/skills` is missing, it becomes a link to `~/.agents/skills`. If `~/.local/bin/claude` is missing or dangling, it is linked to the newest native Claude Code install.
2. **skills**: copies `setup_host.skills_dir` (default `~/.claude/skills`, links resolved) to the host's `~/.agents/skills`. Secret files and any skill folder that matches a glob in `setup_host.skill_excludes` are left out. Exclude skills that hold account access or write to live systems. If the host's `~/.claude/skills` is a real folder, the skills are copied into it too.
3. **leaf-files**: copies `swarm/leaf_guard.py` and `swarm/leaf_config.py` to `~/.local/share/swarm-leaf/`. `leaf_guard.py` is a standalone copy of the one-level guard that understands both the Claude Code and the agy hook format.
4. **bin:NAME** (optional): handles each tool in `setup_host.bins` (default `rtk` and `tokensave`) that is installed here and has a different `--version` on the host:
   - It is copied to `~/.local/bin/.NAME.swarm-new`, zstd-compressed when both ends have zstd, with `rsync --partial` over its own ssh connection.
   - It is run there with `--version` before it replaces anything. If it does not run, the new copy is deleted, the host's own binary stays, and the step says `skipped`. One example is a build that uses AVX2 on a CPU without it: it dies with `SIGILL` (rc 132).
   - A tool step never stops the run.
5. **config**: `leaf_config.py` runs on the host and merges the configs. Every other key and hook is kept.
   - The guard goes into `~/.claude/settings.json` (PreToolUse `Bash|Agent|Task`) and `~/.gemini/config/hooks.json` (group `swarm-leaf-guard`, on `run_command` and `invoke_subagent`).
   - agy's skills entry goes into `~/.gemini/config/skills.json`.
   - The command lists in `setup_host.agy_edit_permissions` go into `~/.local/share/swarm-leaf/agy-edit.json`. Only agy edit jobs use that file (`agy --settings`); your own agy settings stay as they are.
   - A tool is wired only if its check command runs on that host. That covers `rtk hook claude`, `rtk hook antigravity`, and the tokensave MCP server in `~/.claude.json` and `~/.gemini/config/mcp_config.json`.
   - An empty file counts as `{}`. A symlinked config is updated at its target. A file that is not valid JSON is left alone, and the run fails.

It never ships swarm, your swarm config, router hooks, agents or credentials. Logins stay on the host.

### Optional: a local proxy for remote jobs

Say you run a local API proxy here, for example [Headroom](https://github.com/chopratejas/headroom) on `http://127.0.0.1:8787`. Remote jobs can use it without the proxy being opened to the network. This is off by default. To turn it on:

1. In the `headroom` block of the swarm config, set `"enabled": true` and point `url` at your proxy. `SWARM_HEADROOM_URL` overrides `url`.
2. Give the worker `"headroom_env"`: the env var its CLI reads, such as `ANTHROPIC_BASE_URL`.

For each job, swarm opens its own ssh connection with `-R 127.0.0.1:<port>:<proxy>` and `ExitOnForwardFailure=yes`, with no connection sharing. The port is `port_first + hash(job id) % port_count`. The env var is set to `http://127.0.0.1:<port>` for that job only.

Before the worker starts, the host checks that `<port><health_path>` answers with `health_match`. This check is needed because sshd can bind the forward on `::1` alone and still report success, so a port someone else holds on `127.0.0.1` would otherwise go unnoticed. A bad port is retried on a new port, up to `tries` times. Then, or if the proxy is down here, the job runs direct. The `headroom` field in the result row says which happened.

### Windows workers through WSL

`swarm/wsl_ssh_proxy.py` lets a WSL distro on a Windows machine act as a worker, with no sshd listening inside WSL. The installer also puts it in `~/.local/share/swarm/`. For each connection, it logs in to the Windows OpenSSH server and starts `sshd -i` in the distro. Add this to your ssh config:

```
Host winbox-wsl
    User you
    ProxyCommand python3 ~/.local/share/swarm/wsl_ssh_proxy.py winbox Ubuntu-24.04
    ControlMaster auto
    ControlPath ~/.ssh/cm-%r@%h:%p
    ControlPersist 15m
    ConnectTimeout 8
```

`winbox` is your ssh alias for the Windows login. It needs key auth and the Windows OpenSSH server with its default `cmd.exe` shell. In the distro you need:

- `openssh-server` installed;
- your public key in `~/.ssh/authorized_keys`;
- `wsl -d <distro> -u root` allowed.

Sometimes WSL prints an error instead of the SSH banner. WSL1 does this when a start races the instance shutting down. The proxy then retries for up to 7 seconds. Then use `host: "winbox-wsl"` in a worker.

WSL1 notes:

- **Loader errors.** Some newer binaries fail to start on WSL1 with an exec-format or loader error, because WSL1's loader trips over their `PT_INTERP` program header. Start them through the dynamic loader instead. Use a wrapper script such as `exec /lib64/ld-linux-x86-64.so.2 /path/to/real-binary "$@"`, and point the worker's `bin` and argv at the wrapper.
- **apt and systemd-sysusers (optional tip, at your own risk).** Package upgrades can fail in scripts that call `systemd-sysusers`, since WSL1 has no systemd. One workaround is `sudo dpkg-divert --local --rename --add /usr/bin/systemd-sysusers && sudo ln -s /bin/true /usr/bin/systemd-sysusers`. To undo it, remove the link, then run `sudo dpkg-divert --local --rename --remove /usr/bin/systemd-sysusers`.

## One level only

Only the lead delegates. A worker does its one job and reports back; it does not start more workers or sub-agents. If it gets stuck, or the job turns out bigger than the brief, it stops and tells the lead what it found and what it needs. Chains of workers hiring workers burn usage and lose track of the goal.

- **Agent files.** Every worker is told this in its prompt. `opus-worker`, `sonnet-worker`, `mythos-worker` and `architect` carry `disallowedTools: Agent, Task`; the other workers have a `tools:` list without them.
- **Hook.** `hooks/guards/one-level-only.py` runs on Bash, Agent and Task. Claude Code adds `agent_id` to the hook input only for a sub-agent's tool calls, so for those calls the hook denies a new sub-agent and any Bash command that starts a worker: `swarm`, `grok-leaf`, `swarm-openai-chat`, `claude -p`, `agy -p`, `gemini -p`, `grok -p`, `codex exec`. A command that only mentions them (`grep swarm`, `echo "claude -p"`) is allowed. Add your own dispatcher names, comma-separated, in `HARNESS_LEAF_WORKERS`. The same file reads agy's hook format, which is how `swarm --setup-host` uses it on leaf machines. The lead's own calls are never touched.
- **swarm.** Every worker swarm starts gets `SWARM_DEPTH=1` and `SWARM_LEAF=1` (an `agy` worker also gets `AGY_HARNESS_LEAF=1` for the agy harness). Inside such a job, `swarm` exits with code 3 and says "report back to the leader instead", and the hook treats a `claude -p` that swarm started as a worker.

## Status line: which workers run right now (optional)

Claude Code's task row names only its own sub-agents. `hooks/statusline/free_workers.py` prints the session model and every other worker running on this PC, with its age: jobs started by `swarm`, remote ones as `Claude@host`, and one-shot `devin`, `agy`, `grok` or `hermes` runs started by hand. It takes one `ps` snapshot and works on Linux. `install.sh` copies the file but does not touch your status line. To use it, add this to `settings.json`:

```json
"statusLine": {"type": "command", "command": "python3 ~/.claude/hooks/claude-harness/statusline/free_workers.py"}
```

## Design pass for performance work

The `design-pass` skill is for a performance job where small trims have run out. It fixes the unit of gain, reads earlier results, repairs fast-but-rejected work first, works out the ceiling per benchmark, turns the must-keep list into a differential test and drops a weak idea early. `mythos-worker` is told to follow it.

## The wait-loop guard

`hooks/guards/no-self-matching-wait-loops.py` blocks a Bash command that waits on `pgrep -f` or `pkill -f` with a pattern that also matches the waiting shell itself. Such a loop never ends, because it keeps finding its own command line. The hook suggests waiting on a PID or using the bracket trick (`[m]yjob.py`). It also refuses a foreground `sleep` of 10 seconds or more in the main session (workers, background runs and detached jobs may sleep; `HARNESS_ALLOW_SLEEP=1` before the command lets one through).

## Requirements

- Claude Code with hooks and custom agents (`~/.claude/agents/`).
- Python 3.9 or newer, standard library only.
- Bash, coreutils (`timeout`, `tac`), `flock` from util-linux. On macOS install coreutils and util-linux from Homebrew.
- Optional: the [Grok CLI](https://x.ai/cli) for the cheap lane, and any free workers you want `swarm` to use.
- Optional, for remote workers: `ssh` and `rsync` here; `ssh`, `rsync`, `git`, `python3`, `timeout`, `nice` and `ionice` on the host; `zstd` on both ends to compress tool copies.

## Install

```bash
git clone https://github.com/jollyroger1480/claude-code-worker-harness.git
cd claude-code-worker-harness
./install.sh --dry-run    # shows every file it would place and every setting it would add
./install.sh
```

What it does:

- Copies agents to `${CLAUDE_CONFIG_DIR:-~/.claude}/agents/`, hooks to `.../hooks/claude-harness/`, skills to `.../skills/`, and `grok-leaf`, `swarm` and `swarm-openai-chat` to `${HARNESS_BIN_DIR:-~/.local/bin}`. The swarm helpers `leaf_guard.py`, `leaf_config.py`, `patch_collect.py` and `wsl_ssh_proxy.py` go to `${XDG_DATA_HOME:-~/.local/share}/swarm/`.
- Puts the example swarm config at `${XDG_CONFIG_HOME:-~/.config}/swarm/swarm.json` only if you have none. Your own swarm config is never overwritten or removed.
- An existing file with different content is moved to `<file>.bak.<timestamp>` first. Identical files are skipped, so running it again is safe.
- Adds the four hook entries from `settings.example.json` to your `settings.json` (after a backup) only if they are not there yet, plus `autoCompactEnabled` and `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW` only if you have not set them. A value you already have is never changed. Permissions are never changed; the ones in `settings.example.json` are examples to copy by hand if you want them.
- `--no-settings` skips `settings.json` so you can merge it yourself. `--no-grok-lane` skips `grok-leaf`. `--no-swarm` skips `swarm`.
- `./install.sh --uninstall` removes what it installed, puts the backups back and takes its hook entries out of `settings.json`. The auto-compact settings and your swarm config stay.

The `model:` lines use the aliases `opus`, `sonnet` and `haiku`; change one only if your plan lacks that family or you want a fixed version. Then edit the workers in your swarm config and run `swarm --probe`, and start a new Claude Code session so the hooks load.

## Add a worker

1. Make `agents/<name>.md` with `name`, a one-line `description` that says when to use it, `model`, `effort`, and a `tools` line if it should be read-only.
2. Add a role to `workflow` in `routing.json` with `subagent_types: ["<name>"]` and the same model.
3. If the guard should pick it by itself, add its keywords in `keyword_tier()` in `router_lib.py` and map the tier in `worker_name()`.
4. Add a test case to `tests/test_router.py` and run `tests/run_all.sh`.

To add a free worker instead, add it under `workers` in your swarm config (`bin`, `cost`, `argv_read`, and `argv_edit` if it may edit files) and list it in the lanes that should use it.

## Cheap lane: Grok CLI for odd chores and image generation (optional)

Grok is optional. The `lowtier` skill can send odd chores to it through the `grok` CLI, and everything else in the harness works without it. Claude stays the lead: it decides what to send and checks every answer before using it. The `lowtier` skill tells Claude when a job is small enough (self-contained, easy to check, nothing private, no harm if wrong) and when to just do it inline.

`bin/grok-leaf` makes each call safe and boring:

- runs `grok --prompt-file ... --reasoning-effort low --max-turns 4 --disable-web-search` with stdin closed and a timeout (default 300 s); without closed stdin and low effort, headless calls can hang;
- runs Grok in an empty scratch folder, so its tools cannot touch your project unless you pass `--cwd`;
- never passes `--always-approve`, and refuses it if asked;
- refuses prompts that look like they contain a key or token;
- caps how many calls run at once (default 2);
- exits 3 with a clear message when grok is not installed, so Claude falls back to doing the job itself.

```bash
grok-leaf "Rewrite in plain English, under 60 words: <text>"
grok-leaf --dry-run "test"      # prints the exact command, spends nothing
```

Never send the cheap lane secrets, customer data, private files, or anything that changes a live system.

For images and video it pairs well with [grok-imagine-cli](https://github.com/jollyroger1480/grok-imagine-cli), which makes Grok Imagine stills, edits and clips from the terminal using the same Grok CLI login. Generations cost money or plan credits, so the skill tells Claude to ask before a batch.

### Use any cheap agent instead

The one place to change is the `CHEAP_LEAF_CMD` environment variable. Set it to any command that reads a prompt on stdin and prints an answer, and `grok-leaf` runs that instead of grok. The secret check, scratch folder, timeout and slot cap still apply.

```bash
export CHEAP_LEAF_CMD='llm -m some-cheap-model'     # Simon Willison's llm CLI
export CHEAP_LEAF_CMD='ollama run small-model'      # a local model
grok-leaf "Suggest five names for a log-rotation script"
```

To point at a grok binary that is not on `PATH`, set `GROK_BIN`.

## Tests

```bash
tests/run_all.sh
```

It byte-compiles the Python, runs the router and guard tests (sample hook JSON in, decisions out), runs the swarm tests with fake workers, fake `ssh` and `rsync`, and a throwaway local HTTP server (no real model or host is called; remote jobs and `--setup-host` run against a temp dir), syntax-checks the shell scripts (and runs shellcheck if you have it), runs `install.sh` for real and with `--dry-run` and `--uninstall` against a throwaway HOME, and checks that `grok-leaf` fails cleanly with no grok installed. Nothing touches your real config.

## Known issues and honest limits

- **Model aliases follow the latest release.** `opus`, `sonnet` and `haiku` move to a new version when one ships, which can change cost and behaviour. Pin a full id in the agent file if you need a fixed version; a wrong id makes the sub-agent call fail.
- **Rerouted calls are auto-approved.** When the guard rewrites a call it answers `allow`, which skips the permission prompt for that Agent call. If you want to approve each spawn yourself, change the final `emit("allow", ...)` in `guard_agent_model.py` to `"ask"`.
- **The classifier is keyword based.** It reads the description and the start of the prompt. Odd phrasing can land a job on the wrong worker; `OPUS-REASON:` and an explicit `subagent_type` override it.
- **The token count is an estimate.** It comes from the last usage block in the transcript, so the first prompt of a session and very large tool outputs can make it lag one turn.
- **Free workers are only as good as their checks.** A free model's answer is a draft. The lead is told to check it; a hurried session may still skip that, so keep `code-reviewer` in the loop for code.
- **Proxies that compress your messages.** If Claude Code talks through a compression proxy (set via `ANTHROPIC_BASE_URL`), check whether it compresses user messages. With user-message compression on, older turns of your own text reach the model with words dropped, which looks like Claude misreading you. For Headroom, set `HEADROOM_COMPRESS_USER_MESSAGES=0` on the proxy and restart it. This harness does not need a proxy.
- **Too many skills hide descriptions.** Claude Code caps the size of the skill listing. With a few hundred skills installed, some show with blank descriptions and are picked less often. Keep the skill folder lean.
- **The cheap lane is only as good as its checks.** `grok-leaf`'s secret check is a tripwire, not a guarantee, and a cheap model's answer is a draft. The `lowtier` skill tells Claude to verify; a hurried session may still skip it.
- **Remote jobs send prompts as is.** swarm does not scrub prompts for keys. It leaves secret files out of a ship, but anything you paste into the prompt reaches the host and the worker's model.
- **Linux first.** Built and tested on Linux. macOS should work with GNU coreutils and flock installed; Windows is untested.

## Also uses or credits

- The worker-routing idea comes from two public posts on X: [one](https://x.com/LanzhiAI/status/2122212822138650873) and [two](https://x.com/everyday_1123/status/2122192621099741497).
- Most method skills here are modified copies of [Claude-Skill-Potions](https://github.com/ElliotJLT/Claude-Skill-Potions) (MIT). `debug-to-fix` also borrows from [superpowers](https://github.com/obra/superpowers) (MIT). See `THIRD_PARTY_NOTICES.md`.
- [grok-imagine-cli](https://github.com/jollyroger1480/grok-imagine-cli) for image and video work.
- [agy-worker-harness](https://github.com/jollyroger1480/agy-worker-harness): the same lead-and-workers setup for Google Antigravity.

## Support and links

Tips and links are at the [top of this page](#claude-code-worker-harness). Thank you.

Not affiliated with Anthropic, Google or xAI. Claude and Claude Code are Anthropic's; Antigravity is Google's; Grok is xAI's.

License: MIT.

## Changes

See [CHANGELOG.md](CHANGELOG.md). Latest: `sonnet-worker`, a shared tool list for every worker and the `design-pass` skill (2026-12-24).
