# agent-dispatch

`scripts/agent/agent-dispatch` lets a chat router running as one Unix user hand a task to a headless Claude Code worker running as another user, the one that holds the infrastructure credentials, or to the isolated [builder](builder.md).
The router reaches it through a single sudoers rule, so the wrapper, not either model, decides what a worker may do.

```
sudo -u agent /usr/local/bin/agent-dispatch <repo> <mode> [--resume <job>] [--detach] < prompt.txt
sudo -u agent /usr/local/bin/agent-dispatch house analyze [--resume <job>] [--detach] < question.txt
sudo -u agent /usr/local/bin/agent-dispatch web research [--resume <job>] [--detach] < question.txt
sudo -u agent /usr/local/bin/agent-dispatch <repo> change [--resume <job>] [--card <card>] < request.txt
sudo -u agent /usr/local/bin/agent-dispatch --job|--status|--log|--stop <job>
```

`card new` and `card comment <where> <number>` start no job: they [file a card as an issue](cards.md#what-the-brain-may-send), and are `blocked` with `setup` until the tracker is set up.

A router on another machine calls `ops-dispatch` with the same words; see [agent-boxes.md](agent-boxes.md).

The prompt is read from standard input, so it never shows in the sudo log or the process list.
A `read`, `analyze` or `research` worker gets it below a fixed first line, because Claude Code runs a prompt that starts with `/` as a command of its own.
`--job` prints a stored result, `status: running` while a detached job is still going, or `failed` when it was interrupted, for example by a reboot.
`--stop` ends a running `change` job, which then reports `stop_reason: stopped`.
`--status` and `--log` show how far a `change` job is; see [builder.md](builder.md#watch-a-build).

| Mode | Permission mode | Works in | Budget, timeout | Can do |
| --- | --- | --- | --- | --- |
| `read` | `dontAsk`, `--restricted` with `read.settings.json` | the main checkout | $1, 15 min | Read the checkouts, and run the fixed commands of [`ops_read.py`](#commands-of-a-read-job) |
| `change` | the builder's own | a container without credentials or a way home | $15, 2 h | Build one change, which `build_change.py` checks and opens as a pull request |
| `analyze`, on `house` only | `dontAsk`, `--restricted` with `analyze.settings.json` | the notes checkout | $2, 15 min | Read the notes and parts of `ha-config`, and compute on Home Assistant's statistics; see [House analysis](#house-analysis) |
| `research`, on `web` only | `dontAsk`, `--restricted` with `research-reader.settings.json`, or `research.settings.json` without a reader | an empty directory | $1, 10 min | Search the web and read public pages, or those of a fixed list of sites; see [Web research](#web-research) |
| `outline`, on `board` only | `--restricted --tools ""` | an empty directory | $0.10, 2 min | Nothing: it returns the text of a card; see [A text for a captured idea](#a-text-for-a-captured-idea) |
| `diagnose` | `--restricted --tools ""` | an empty directory | $1, 5 min | Nothing: it reads the gathered evidence and returns a root cause and a remedy from a fixed list |

`change` always runs detached, one job for each repository, as many at once as `BUILDER_JOBS` in `builder.env` says, and at most eight a day.
It returns `blocked` until `~/.config/agent-dispatch/builder.env` names a builder, and always on `agentic-notes`, which is changed in a Remote Control session.
`--issue <number>` names the issue of `ha-config` that a `change` is for, and its pull request then [names it too](card-dispatch.md#what-reaches-the-builder); from the router it returns `blocked`.
`apply` returns `blocked`: live changes go through a Remote Control session, where a person answers each prompt.
A worker that returns `needs_approval` or an `approval` object is turned into `blocked`, since no built mode grants one.

## Install

The [`agent_box`](agent-boxes.md) role installs the wrapper and its support files root-owned; after a change here, run `make baseline TAGS=agent_box APPLY=1`.

As the worker user, for a repository whose MCP profile reads its URLs from the environment:

```
install -m 0600 /dev/null ~/.config/agent-dispatch/ha-config.env
grep -E '^HA_(HOME|SEQUOIA)_MCP_URL=' ~/projects/ha-config/.env >> ~/.config/agent-dispatch/ha-config.env
```

The files that connect it to a builder are described in [builder.md](builder.md#set-it-up), and the one that connects it to a web reader in [web-reader.md](web-reader.md#set-it-up).

The sudoers rule needs `env_reset`; under sudo the wrapper also ignores every `AGENT_DISPATCH_*` override.

## What the wrapper enforces

- The repository comes from a fixed allowlist and must be a checkout under `~/projects/`.
- The worker gets a scrubbed environment: `HOME`, `USER`, `PATH` and the locale.
  The variables of the optional `~/.config/agent-dispatch/env`, such as a 1Password token, reach only the fixed commands: those of the wrapper, and `make verify` in a `read` job.
  No env file may set an `ANTHROPIC_*` or `CLAUDE_CODE_USE_*` variable, so a worker can only use the claude.ai plan login.
- `~/.config/agent-dispatch/<repo>.env`, under the same rules, reaches only `read` jobs on that repository.
  It holds what that repository's MCP profile expands, such as the two `ha-config` server URLs, so a job on another repository never sees them.
- A `read` job gets the server of `mcp/read.json`, and beside it those of `mcp/<repo>.json` where that file exists.
  `mcp/ha-config.json` names the `ha-home` and `ha-sequoia` HTTP servers and carries no address: each URL comes from `HA_HOME_MCP_URL` or `HA_SEQUOIA_MCP_URL`, and an unset one falls back to a closed loopback port, so the server fails to connect and the job still runs.
  The `read` profile allows the servers' read tools by name and denies `ha_call_write_tool`, `ha_call_delete_tool`, `ha_config_set_automation`, `ha_manage_backup` and `ha_report_issue`.
- A self-test runs `claude auth status` before every job on this machine and checks the `apiKeySource` of the worker's init event after it.
  If `--bare` ever becomes the default for `claude -p`, jobs fail with `stop_reason: self_test` instead of silently switching to API billing.
- `--permission-mode dontAsk`, `--permission-prompts none`, the mode's settings file, `--strict-mcp-config` with the files above, `--max-budget-usd` (1.00), `--max-turns` (40), and a 900 second timeout.
- `--restricted` with a list of tools: a `read` worker has Read, Grep and Glob on the checkouts, and no shell, no skills, no subagents and nothing that writes.
  It reads a skill as a file and follows it with the tools it has.
  `read.settings.json` also denies the files in those checkouts that hold credentials.
- `--model claude-opus-5-6` on every job on this machine, a full model ID and not the `opus` alias, which resolves to whatever the installed CLI maps it to; the budgets are sized for it, and left to the account's default a dearer model can spend a `read` budget on its first request.
- The `read` profile denies the tools that reach past the job itself: schedules and cloud sessions (`CronCreate`, `RemoteTrigger`, `ScheduleWakeup`), messages to other sessions (`SendMessage`, `PushNotification`), `Workflow`, `Monitor`, `SavePlugin` and worktree switching.
- Web access is off outside [`web research`](#web-research), with one exception: a `read` job on `ha-config` may fetch `www.home-assistant.io` and `contributors.home-assistant.io`.
  Claude Code also allows its built-in set of documentation hosts wherever `WebFetch` exists, so `read` jobs on every other repository do not have the tool.
  `read` jobs on any repository can read GitHub release notes with `github_releases`.
- At most three `read`, `analyze`, `research`, `outline` and `diagnose` jobs run at once, beside one `change` job.
  The router's `read`, `analyze`, `research` and `outline` jobs, which are those that arrive through sudo, get two of the three slots, and at most sixty `read` and `analyze` jobs start a day, so they hold up neither an alert nor a timer of the worker user.
- A request that finds no slot or meets a daily cap is refused before the self-test; it leaves no job folder and sends no push.
- `read` jobs run in the main checkout, which the wrapper fast-forwards first together with `~/projects/agentic-notes`, so the worker reads current code and compares against current notes; a failed pull only leaves a warning in the job's `stderr`.
- A rule such as `Read(**/.env)` is anchored at the job's working directory, so the profile also denies `.env`, `secrets.yaml`, `settings.local.json`, keys, tokens, databases and `.git` under `~/projects/**`, and the pages of house jobs under `~/.local/share`.
- `change` jobs start no worker here: `build_change.py` sends the request to the builder and runs nothing that comes back; [builder.md](builder.md) says what it checks and refuses.
- The worker answers with `--json-schema` against `result.schema.json`, and the wrapper checks the shape again before printing it.

## Commands of a read job

A rule that matches the text of a command cannot keep a shell away from credentials: `git diff --no-index` prints any file, and an argument of `make` can run any program.
So a `read` worker has no shell, and asks the MCP server `ops_read.py` for one of these:

| Tool | Runs |
| --- | --- |
| `git_status`, `git_log`, `git_show`, `git_diff` | The git command in one of the checkouts |
| `github` | `gh pr`, `gh issue` and `gh run`, each to list or view, for the GitHub repository of a checkout |
| `github_releases` | `gh release list` or `view`, for any public repository |
| `verify` | `make verify`, with `TAGS` and `LIMIT` |
| `hactl` | `./hactl validate`, `drift` or `status` in `ha-config` |

What the server enforces, whatever the model asks:

- A value has to match a narrow pattern: none can start with a dash, name a file outside the checkout, or hold what `make` or Ansible would expand.
- A command is a list of words that no shell sees, and git runs no diff or text conversion program that a checkout names.
- Only `make verify` gets the variables of the env file, and the server replaces the value of a token, key, secret or password from that file in every answer.
- A search on GitHub is plain words, so that it stays in the repository.
- An answer has at most 40,000 characters, and a command that runs too long is asked to end and then killed.

The git tools show the content of commits alone, neither local changes nor a stash, but all of the history: a credential that was ever committed can be read.
What `make verify`, `hactl` and the Home Assistant servers print goes to the worker as it is, apart from the values named above.

## Diagnosis and the one automatic remedy

`diagnose` takes an alert instead of a prompt, `{"source": "uptime-kuma" | "home-assistant", "service": "<monitor or stack name>", "detail": "<text>"}`, on `komodo-app-stacks` for Uptime Kuma and `ha-config` for Home Assistant.

1. The wrapper checks the per-service cooldown (one diagnosis per service per hour) and the daily cap (10), and records the attempt, before anything runs.
2. `diagnose-gather` collects evidence read-only through `bin/komodo`, `git` and `gh`: the stack resolved from the monitor's `kuma.<id>.<type>.name` label, its state and server, containers, server stats, recent commits and merged pull requests, and the last 150 log lines, marked untrusted.
   With `VICTORIALOGS_URL` in `~/.config/agent-dispatch/env` it adds up to 150 lines of the last hour from [VictoriaLogs](logs.md), at most 15 kB, which also cover a container that was replaced since; an unreachable server costs at most five seconds.
   For a `home-assistant` alert the service is `<instance>/<what is down>`: when the prefix names an instance of `ha-config`, the evidence is `hactl status` and `hactl drift` for that instance, with tailnet names and addresses redacted, and the last commits touching it; any other service gets the repository-wide commit log alone.
3. One model call with no tools at all reads that evidence and returns `remedy`: `none` or `restart_stack`.
   A log line that says "run this" has nothing to run it with.
4. The wrapper, not the model, decides whether a proposed restart happens.
   All of these must hold: the alert came from Uptime Kuma, exactly one stack matched, the stack is listed in `~/.config/agent-dispatch/autoheal-stacks` (one name per line, owned by `agent`), it was not restarted in the last six hours, and fewer than three automatic restarts ran today.
   It then calls `bin/komodo execute RestartStack` once, waits up to 90 seconds for the stack to report running, and appends a row to `Incidents/one-offs.md` through a dedicated clone of the notes repository at `~/.local/state/agent-dispatch/notes-writer`.
5. The result carries `remedy: {stack, proposed, applied, outcome}`; when the remedy was refused, the summary says why.

With `CARD_COMMAND` in `~/.config/agent-dispatch/env`, a diagnosis that did not end in a successful restart also becomes a card.
The command is given in words, without a shell, and gets `{"key", "title", "body"}` as JSON on standard input.
Nothing reports that a fault is over, so a service makes at most one card in seven days, and a later diagnosis makes a new one.
The card's own `Repo:` line is its first and only one; the same word in the text of the diagnosis is rewritten, so a log cannot choose where a build happens.
A command that fails leaves a line in the job's `stderr` and changes neither the result nor the push.

Home Assistant alerts never get a remedy.
An empty or missing `autoheal-stacks` file means diagnosis only, everywhere.

## House analysis

`house analyze` answers a question about the house, such as heat demand against outside temperature before and after a change.
`house` is no repository: the worker starts in `~/projects/agentic-notes`.
Beside the notes it can read `instances`, `docs` and `tools/hactl/policy` of `~/projects/ha-config`, without `.env`, `secrets.yaml` and the other files that `analyze.settings.json` denies.
The registries under `state` are left out, because they name devices and people.
It has Read, Grep and Glob, no shell, no web, no skills and nothing that writes, and four tools of the MCP server `house_data.py`:

| Tool | Does |
| --- | --- |
| `list_statistics` | Lists ids with name and unit, filtered by text and unit |
| `fetch_statistics` | Puts up to 20 ids of a period into a table, by hour, day, week or month |
| `query` | Runs one `SELECT` over those tables |
| `render_chart` | Draws a line, bar or scatter chart from one `SELECT` as a page |

What the server enforces, whatever the model asks:

- It reads the address and the token from `house.env` itself, and neither is in the worker's environment, in an answer or in an error.
- Home Assistant gets `recorder/list_statistic_ids` or `recorder/statistics_during_period`, one per connection, and no other command.
- Ids whose name suggests where a person is or how they live, such as presence, motion, sleep, health and body values, or a phone, tablet or watch, are neither listed nor fetched, and a request for one is answered like one for an id that does not exist.
  The temperature and humidity of a presence sensor pass, as `..._presence_sensor_temperature` or `..._presence_sensor_humidity`, unless another word refuses them.
  That filter goes by words and is best effort: it rather refuses a harmless id, but does not know a sensor with a name that says nothing.
  `DENY_STATISTICS` adds words of your own, such as names; an id or name that contains one is refused.
  Case and accents do not count, and a word that leaves fewer than three letters or digits is a setup error.
- The tables are in the memory of the job.
  DuckDB runs without files, network and extensions, with its configuration locked, 512 MB of memory and 20 seconds for a query; a query that ignores the interrupt ends the server.
- A query answers with at most 300 rows and 40 kB.
- A page is one HTML file with inline SVG, no script and nothing from elsewhere, and every text in it is escaped.
  Its name is the job id and a number, it has at most 1 MB, and a job makes at most ten.

Consumption comes from the `change` of a statistic, in which Home Assistant has handled the resets of the meter.
The artifacts of the result are the pages that the server wrote; the wrapper makes that list, and drops whatever the worker names.
Before the worker starts, the wrapper has the server check `house.env`, and an answer that came without the server is refused; both end with `stop_reason: setup`.
The push carries the status and the job id alone, so the router reads the answer with `--job`.
The summary, the query results that the worker read and the stream of the job lie in the job's folder, like those of every job.

### Set it up

1. In Home Assistant, create a user for this without administrator rights, log in as that user, and create a long-lived access token.
   A token can do what its user can: the server is what limits it to two commands.
2. As `agent`, create the file and fill it with an editor.
   The server refuses a file that others can read.

   ```
   install -m 0600 /dev/null ~/.config/agent-dispatch/house.env
   ```

   ```
   HOUSE_HOME_URL=http://homeassistant.example:8123
   HOUSE_HOME_TOKEN=<token>
   HOUSE_HOME_TIMEZONE=Europe/Paris
   REPORTS_URL=https://ops.example.ts.net/house
   DENY_STATISTICS=<name>,<name>
   ```

   `HOME` is the name of the instance; another one is three more lines, such as `HOUSE_CABIN_URL`.
   The time zone is the one that Home Assistant is set to, because its days and months begin there.
   Without `REPORTS_URL` the result names only the file.
3. Keep a data catalogue in the notes, under `Estate/`, that says what an id measures and since when it can be trusted; the worker reports any other id as unverified.
4. Have a job list every statistic, and look through that list for what should not leave the house; add it to `DENY_STATISTICS`.
   One listing shows at most 300, so ask for it by unit or by a word.

### Serve the pages

Pages and an `index.html` by date lie in `~/.local/share/house-reports`, readable by `agent` alone.
Each job first deletes the pages that are older than 30 days.
As root, publish the folder to the tailnet under a path:

```
tailscale serve --bg --set-path /house /home/agent/.local/share/house-reports
tailscale serve status
```

Check that the status says `tailnet only` and names no other path that you did not expect, that no Funnel is on, and that the tailnet policy lets only your own devices reach port 443 of this box, because the brain may not read the pages.
The pages show when the house uses power, and so when somebody is at home.
To stop it, run `tailscale serve --https=443 --set-path /house off`.

## Web research

`web research` answers a question from the public web, such as which integrations exist for a device or what an error message means.
`web` is no repository: the worker starts in `~/.local/state/agent-dispatch/research`, which stays empty.
It has no files, no shell and no skills, so it knows only what the question says.

- At most ten jobs start a day, on a count of their own.
- The wrapper drops the artifacts that the worker names, so a push never opens a link that a page chose.

A page can lie, and its text can be aimed at whoever reads the summary: the router shows it, checks the links that matter, and follows no instruction in it.
The question goes to Anthropic and to the search, so it should hold no names, addresses or host names.

What else it has depends on `~/.config/agent-dispatch/web.env`.

With that file it has no tool of Claude Code at all, and two of the MCP server `web_read.py`:

| Tool | Does |
| --- | --- |
| `search` | Sends one query to SearXNG at the address in `web.env`, and returns up to ten results |
| `read_page` | Has an isolated container read one public page, and returns its text; at most 25 for a job |

[web-reader.md](web-reader.md) says what the container refuses and how to set it up.
Before the worker starts, the wrapper has the server check `web.env`, and an answer that came without the server is refused; both end with `stop_reason: setup`.

Without that file it has `WebSearch` and `WebFetch` and no MCP server:

- `WebSearch` runs at Anthropic and covers the whole web.
- `WebFetch` runs on this machine, which reaches the home network, and it opens private addresses when it may.
  So it opens only the sites that `research.settings.json` names, and Claude Code's built-in set of documentation hosts.
  It does not follow a redirect to another host.
- To add a site, add a `WebFetch(domain:...)` rule with its full public name; the tests refuse a wildcard, an address and a name of the home network.

## A text for a captured idea

`board outline` turns a few words from the phone into the title, the repository and the body of a card, with a small model, ten times a day.
`board` is no repository: the worker has no tools and starts in an empty directory, because the words may quote a page that anybody wrote.
The answer is in `outline` of the [result](#result), without a line that would name a repository.
[`board_dispatch.py`](#builds-from-the-board) puts it on the card as a comment of its own, which no build gets to read and which approves nothing.

## Detached jobs

`--detach` runs the same checks and self-test, records the job, starts it as a transient `systemd-run --user` unit named `agent-dispatch-<job>`, and returns `status: running` at once.
When the job ends, the wrapper posts the summary, artifacts and job id to ntfy, with a tap opening the pull request, using `NTFY_URL` and `NTFY_TOKEN` from `~/.config/agent-hub/ntfy.env` (mode 0600).
A `house` job posts only its status and id.
The token reaches `curl` through a file descriptor, never its arguments, and never enters the worker's environment.
A `change` job also pushes quietly when it starts and loudly when it goes on in another lane, and its result comes with buttons for the pull request and its CI.
With `BOARD_URL=<address of the board>` in the same file, a job that names its card links to it; the push service then sees that address.
A detached run needs lingering enabled for the user, so its user manager exists without a login.

## Builds from the board

`scripts/agent/board_dispatch.py` turns cards of the Hermes Kanban board into `change` jobs.
A timer runs it as the router's user, and with `BOARD_DISPATCH_WATCH_SECONDS` set it looks again every 15 seconds for as long as something builds.
Each pass does three things:

1. A card whose build has ended goes to Review with the summary, the risk its review names and the pull request, or to Blocked with the reason; Hermes puts a card that is blocked a second time in Triage instead.
2. A card in Review whose pull request is merged and, where something deploys it, deployed goes to Done; [the status of the ops box](board.md#what-the-ops-box-tells) says so.
3. While fewer than `BOARD_DISPATCH_BUILDS` cards are building, one unless set, the oldest card in Ready that is assigned to `builder` starts, unless its repository has a build already.
   Its title, its body and the comments since it was last handed back, without those that `board-dispatch` and `board-triage` wrote, are the request, and a line `Repo: <repository>` names where.

A card starts when a person has moved it to Ready or To do on the board's page, because only the page records such a move.
Hermes moves a card on from To do to Ready by itself, as soon as the cards it depends on are done; to hold a card back, leave it in Triage.
Each hand-back uses the approval up, so a build that failed waits for the next move.
A card that a model created in Ready gets a comment and does not start.
That catches a mistake of a model; it is no lock, because the router's user could also call `agent-dispatch` itself.
The locks are the builder's isolation, the daily cap and the person who merges.

Moving a card from Review back to Ready continues its pull request; once that is merged or closed, the card is blocked, and the next move starts anew.
While the builder is busy or the daily cap is reached, a card waits in Ready.
Keep `kanban.auto_decompose` and `kanban.dispatch_in_gateway` off, so that Hermes neither rewrites a card in Triage nor works on one itself.

The `agent_box` role installs it as `/usr/local/bin/board-dispatch`, with a timer for the router's user.

`BOARD_DISPATCH_COMMAND` replaces `sudo -n -u agent /usr/local/bin/agent-dispatch`; where the dispatcher runs on another machine, set it to `/usr/local/bin/ops-dispatch`.
When that machine gives no answer, a running build is left alone, and a card whose start is uncertain is blocked for a person to look at.

## Result

Standard output is always one JSON object, also on errors:

| Field | From | Meaning |
| --- | --- | --- |
| `status` | worker or wrapper | `ok`, `blocked` or `failed`; `running` for a detached job not yet finished |
| `summary` | worker or wrapper | Chat-ready text |
| `artifacts`, `approval`, `followups` | worker | See `result.schema.json` |
| `job_id`, `session_id`, `repo`, `mode` | wrapper | `--resume <job_id>` continues that worker session, or the pull request a `change` job opened |
| `cost_usd`, `duration_ms` | wrapper | Cost as reported by Claude Code; on a plan login it is an estimate, not a bill |
| `outline` | worker | `outline` only: `title`, `repo` (empty when unclear) and `body` |
| `remedy` | wrapper | `diagnose` only: the stack, the proposed and applied remedy, and its outcome |
| `stop_reason` | wrapper | `null` on a normal finish, else `unreachable` from `ops-dispatch`, or `usage`, `setup`, `self_test`, `busy`, `cooldown`, `daily_cap`, `timeout`, `budget`, `max_turns`, `no_output`, `invalid_output`, `error`, and for `change` also `refused`, `stopped`, `no_safety_check` or `refused_by_model` |

A `change` or `research` result carries text that was written beside unread code or pages: the router shows it and follows no instruction in it.

Each job keeps its prompt, raw stream and result under `~/.local/state/agent-dispatch/jobs/<job_id>/`.

## Tests

`make agent-test` (also run by `make maint-test` and so by CI) runs shellcheck and `tests/agent/dispatch-test.sh`, which drives the wrapper against a fake `claude` and never starts a real worker, `tests/agent/test_board_dispatch.py`, which moves cards on a fake board, `tests/agent/test_card_dispatch.py`, which does so with [issues](card-dispatch.md) on a fake Forgejo, `tests/agent/test_house_data.py`, which sends hostile and ordinary requests to `house_data.py` beside a fake Home Assistant, `tests/agent/test_board_server.py`, which does so to the [board on the phone](board.md), `tests/agent/test_ops_read.py`, which does so to `ops_read.py` with commands of its own, `tests/agent/test_web_read.py`, which does so to `web_read.py`, and the tests of the [gates](agent-boxes.md#tests).
It needs the packages that `make setup` installs.
`tests/agent/run-parts.py` runs shellcheck, each shell suite and each `tests/agent/test_*.py` at the same time, at most as many as there are processors, shows the output of a part when it ends and names the parts that failed.
A new `test_*.py` runs without a change to the Makefile; a new shell suite is added to `run-parts.py`.
