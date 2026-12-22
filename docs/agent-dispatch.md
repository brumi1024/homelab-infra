# agent-dispatch

`scripts/agent/agent-dispatch` lets a chat router running as one Unix user hand a task to a headless Claude Code worker running as another user, the one that holds the infrastructure credentials.
The router reaches it through a single sudoers rule, so the wrapper, not either model, decides what a worker may do.

```
sudo -u agent /usr/local/bin/agent-dispatch <repo> <mode> [--resume <job>] [--detach] < prompt.txt
sudo -u agent /usr/local/bin/agent-dispatch --job <job>
```

The prompt is read from standard input, so it never shows in the sudo log or the process list.
`--job` prints a stored result, or `status: running` while a detached job is still going.

| Mode | Permission mode | Works in | Budget, timeout | Can do |
| --- | --- | --- | --- | --- |
| `read` | `dontAsk` with `read.settings.json` | the main checkout | $1, 15 min | Read-only commands only |
| `change`, switched off | `auto` with `change.settings.json` | a fresh worktree on `dispatch/<job>` from the remote default branch | $3, 30 min | Edit, commit, push that branch, open a pull request |
| `diagnose` | `--restricted --tools ""` | an empty directory | $1, 5 min | Nothing: it reads the gathered evidence and returns a root cause and a remedy from a fixed list |

`change` returns `blocked`: its worker runs files it has just edited with nobody watching, and it does so as the user that holds the infrastructure credentials.
A change is made in a Remote Control session, where a person follows the work.
What this page says about `change` jobs describes code that runs only with `AGENT_DISPATCH_ALLOW_CHANGE=1`, which the tests set and a sudo caller cannot; it waits for a worker user without those credentials.
`apply` returns `blocked` as well: live changes go through a Remote Control session, where a person answers each prompt.
A worker that returns `needs_approval` or an `approval` object is turned into `blocked`, since no built mode grants one.

## Install

As root, from a checkout of this repository:

```
install -o root -g root -m 0755 scripts/agent/agent-dispatch /usr/local/bin/agent-dispatch
install -d -o root -g root -m 0755 /usr/local/lib/agent-dispatch /usr/local/lib/agent-dispatch/mcp
install -o root -g root -m 0644 scripts/agent/result.schema.json scripts/agent/read.settings.json \
    scripts/agent/change.settings.json scripts/agent/diagnose.schema.json scripts/agent/diagnose.settings.json \
    /usr/local/lib/agent-dispatch/
install -o root -g root -m 0755 scripts/agent/diagnose-gather /usr/local/lib/agent-dispatch/
install -o root -g root -m 0644 scripts/agent/mcp/empty.json scripts/agent/mcp/ha-config.json \
    /usr/local/lib/agent-dispatch/mcp/
```

As the worker user, for a repository whose MCP profile reads its URLs from the environment:

```
install -m 0600 /dev/null ~/.config/agent-dispatch/ha-config.env
grep -E '^HA_(HOME|SEQUOIA)_MCP_URL=' ~/projects/ha-config/.env >> ~/.config/agent-dispatch/ha-config.env
```

The sudoers rule needs `env_reset`; under sudo the wrapper also ignores every `AGENT_DISPATCH_*` override.

## What the wrapper enforces

- The repository comes from a fixed allowlist and must be a checkout under `~/projects/`.
- The worker gets a scrubbed environment: `HOME`, `USER`, `PATH`, the locale, and the optional `~/.config/agent-dispatch/env`.
  That file may never set an `ANTHROPIC_*` or `CLAUDE_CODE_USE_*` variable, so a worker can only use the claude.ai plan login.
- `~/.config/agent-dispatch/<repo>.env`, under the same rules, reaches only `read` and `change` jobs on that repository.
  It holds what that repository's MCP profile expands, such as the two `ha-config` server URLs, so a job on another repository never sees them.
- A repository with a file under `mcp/` gets those servers in `read` and `change` jobs; every other job, and every `diagnose` job, gets `mcp/empty.json`.
  `mcp/ha-config.json` names the `ha-home` and `ha-sequoia` HTTP servers and carries no address: each URL comes from `HA_HOME_MCP_URL` or `HA_SEQUOIA_MCP_URL`, and an unset one falls back to a closed loopback port, so the server fails to connect and the job still runs.
  Both profiles allow the servers' read tools by name and deny `ha_call_write_tool`, `ha_call_delete_tool`, `ha_config_set_automation`, `ha_manage_backup` and `ha_report_issue`.
- A self-test runs `claude auth status` before every job and checks the `apiKeySource` of the worker's init event after it.
  If `--bare` ever becomes the default for `claude -p`, jobs fail with `stop_reason: self_test` instead of silently switching to API billing.
- `--permission-mode dontAsk`, `--permission-prompts none`, the mode's settings file (`read.settings.json`: an allowlist of read-only commands, `./hactl validate`, `drift` and `status` among them, and deny rules for credential paths, mutating targets and `hactl drift --pull` and `--accept`, which both write), `--strict-mcp-config` with `mcp/<repo>.json` or `mcp/empty.json`, `--max-budget-usd` (1.00), `--max-turns` (40), and a 900 second timeout.
- `--model claude-opus-5-6` on every job, a full model ID and not the `opus` alias, which resolves to whatever the installed CLI maps it to; the budgets are sized for it, and left to the account's default a dearer model can spend a `read` budget on its first request.
- Both profiles deny the tools that reach past the job itself: schedules and cloud sessions (`CronCreate`, `RemoteTrigger`, `ScheduleWakeup`), messages to other sessions (`SendMessage`, `PushNotification`), `Workflow`, `Monitor`, `SavePlugin` and worktree switching.
  In `auto` mode only the classifier would otherwise stand between a `change` worker and those.
- Web access is off, with one exception: a `read` job on `ha-config` may fetch `www.home-assistant.io` and `contributors.home-assistant.io`.
  Claude Code also allows its built-in set of documentation hosts wherever `WebFetch` exists, so the wrapper removes the tool from `read` jobs on every other repository.
  `change` runs in `auto` mode, where a classifier rather than the rule list decides on an unlisted host, so it gets no web tool; look the syntax up in a `read` job and put the finding in the `change` prompt.
  `read` jobs on any repository can read GitHub release notes with `gh release view` and `gh release list`.
- At most two jobs run at once.
- `read` jobs run in the main checkout, which the wrapper fast-forwards first together with `~/projects/agentic-notes`, so the worker reads current code and compares against current notes; a failed pull only leaves a warning in the job's `stderr`.
- `change` jobs work in `~/projects/.dispatch/<repo>/<job>`, a worktree the wrapper creates after `git fetch`, with the main checkout's `.venv`, inventory and `ansible/known_hosts` linked in so the checks run.
  When the main checkout's setup stamps its environments (`.venv/.uv.lock.sha256`, `node_modules/.package-lock.sha256`), the wrapper lends them only while the stamps name the new branch's lock files: `.venv` as a link, `node_modules` as a directory of links marked `.borrowed`.
  Otherwise it runs `make setup` in the worktree (15 minute limit), so a job never re-syncs the main checkout's environment; a failed setup ends the job with `stop_reason: setup`.
  A worker that changes a lock file runs `make setup` itself, which the profile allows.
  A rule such as `Read(**/.env)` is anchored at the job's working directory, which for a `change` job is the worktree, so both profiles also deny `.env`, `secrets.yaml` and `settings.local.json` under `~/projects/**`, where the main checkouts keep them.
  The profile denies `APPLY`, `--apply`, the mutating `make` targets, `hactl deploy`, `make deploy`, `hactl drift --pull` and `--accept`, pushes to `main`, force pushes, `gh pr merge` and `gh api`, `ssh`, `rsync`, `docker`, `ansible`, `op`, `sudo`, `curl`, and reads of credential paths; anything else that would prompt is denied by `--permission-prompts none`.
  The operator merging the pull request is the approval.
  `--resume` on a `change` job continues in the same worktree; worktrees are kept, so prune merged ones with `git worktree remove`.
- The worker answers with `--json-schema` against `result.schema.json`, and the wrapper checks the shape again before printing it.

## Diagnosis and the one automatic remedy

`diagnose` takes an alert instead of a prompt, `{"source": "uptime-kuma" | "home-assistant", "service": "<monitor or stack name>", "detail": "<text>"}`, on `komodo-app-stacks` for Uptime Kuma and `ha-config` for Home Assistant.

1. The wrapper checks the per-service cooldown (one diagnosis per service per hour) and the daily cap (10), and records the attempt, before anything runs.
2. `diagnose-gather` collects evidence read-only through `bin/komodo`, `git` and `gh`: the stack resolved from the monitor's `kuma.<id>.<type>.name` label, its state and server, containers, server stats, recent commits and merged pull requests, and the last 150 log lines, marked untrusted.
   For a `home-assistant` alert the service is `<instance>/<what is down>`: when the prefix names an instance of `ha-config`, the evidence is `hactl status` and `hactl drift` for that instance, with tailnet names and addresses redacted, and the last commits touching it; any other service gets the repository-wide commit log alone.
3. One model call with no tools at all reads that evidence and returns `remedy`: `none` or `restart_stack`.
   A log line that says "run this" has nothing to run it with.
4. The wrapper, not the model, decides whether a proposed restart happens.
   All of these must hold: the alert came from Uptime Kuma, exactly one stack matched, the stack is listed in `~/.config/agent-dispatch/autoheal-stacks` (one name per line, owned by `agent`), it was not restarted in the last six hours, and fewer than three automatic restarts ran today.
   It then calls `bin/komodo execute RestartStack` once, waits up to 90 seconds for the stack to report running, and appends a row to `Incidents/one-offs.md` through a dedicated clone of the notes repository at `~/.local/state/agent-dispatch/notes-writer`.
5. The result carries `remedy: {stack, proposed, applied, outcome}`; when the remedy was refused, the summary says why.

Home Assistant alerts never get a remedy.
An empty or missing `autoheal-stacks` file means diagnosis only, everywhere.

## Detached jobs

`--detach` runs the same checks and self-test, records the job, starts it as a transient `systemd-run --user` unit named `agent-dispatch-<job>`, and returns `status: running` at once.
When the job ends, the wrapper posts the summary, artifacts and job id to ntfy using `NTFY_URL` and `NTFY_TOKEN` from `~/.config/agent-hub/ntfy.env` (mode 0600).
The token reaches `curl` through a file descriptor, never its arguments, and never enters the worker's environment.
A detached run needs lingering enabled for the user, so its user manager exists without a login.

## Result

Standard output is always one JSON object, also on errors:

| Field | From | Meaning |
| --- | --- | --- |
| `status` | worker or wrapper | `ok`, `blocked` or `failed`; `running` for a detached job not yet finished |
| `summary` | worker or wrapper | Chat-ready text |
| `artifacts`, `approval`, `followups` | worker | See `result.schema.json` |
| `job_id`, `session_id`, `repo`, `mode` | wrapper | `--resume <job_id>` continues that worker session |
| `cost_usd`, `duration_ms` | wrapper | Cost as reported by Claude Code; on a plan login it is an estimate, not a bill |
| `remedy` | wrapper | `diagnose` only: the stack, the proposed and applied remedy, and its outcome |
| `stop_reason` | wrapper | `null` on a normal finish, else `usage`, `setup`, `self_test`, `busy`, `cooldown`, `daily_cap`, `timeout`, `budget`, `max_turns`, `no_output`, `invalid_output` or `error` |

Each job keeps its prompt, raw stream and result under `~/.local/state/agent-dispatch/jobs/<job_id>/`.

## Tests

`make agent-test` (also run by `make maint-test` and so by CI) runs shellcheck and `tests/agent/dispatch-test.sh`, which drives the wrapper against a fake `claude` and never starts a real worker.
