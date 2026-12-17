# agent-dispatch

`scripts/agent/agent-dispatch` lets a chat router running as one Unix user hand a task to a headless Claude Code worker running as another user, the one that holds the infrastructure credentials.
The router reaches it through a single sudoers rule, so the wrapper, not either model, decides what a worker may do.

```
sudo -u agent /usr/local/bin/agent-dispatch <repo> <mode> [--resume <job>] < prompt.txt
```

The prompt is read from standard input, so it never shows in the sudo log or the process list.
Only the `read` mode exists today; `change` and `apply` return `blocked`.

## Install

As root, from a checkout of this repository:

```
install -o root -g root -m 0755 scripts/agent/agent-dispatch /usr/local/bin/agent-dispatch
install -d -o root -g root -m 0755 /usr/local/lib/agent-dispatch /usr/local/lib/agent-dispatch/mcp
install -o root -g root -m 0644 scripts/agent/result.schema.json scripts/agent/read.settings.json /usr/local/lib/agent-dispatch/
install -o root -g root -m 0644 scripts/agent/mcp/*.json /usr/local/lib/agent-dispatch/mcp/
```

The sudoers rule needs `env_reset`; under sudo the wrapper also ignores every `AGENT_DISPATCH_*` override.

## What the wrapper enforces

- The repository comes from a fixed allowlist and must be a checkout under `~/projects/`.
- The worker gets a scrubbed environment: `HOME`, `USER`, `PATH`, the locale, and the optional `~/.config/agent-dispatch/env`.
  That file may never set an `ANTHROPIC_*` or `CLAUDE_CODE_USE_*` variable, so a worker can only use the claude.ai plan login.
- A self-test runs `claude auth status` before every job and checks the `apiKeySource` of the worker's init event after it.
  If `--bare` ever becomes the default for `claude -p`, jobs fail with `stop_reason: self_test` instead of silently switching to API billing.
- `--permission-mode dontAsk`, `--permission-prompts none`, the mode's settings file (`read.settings.json`: an allowlist of read-only commands and deny rules for credential paths and mutating targets), `--strict-mcp-config` with `mcp/<repo>.json` or `mcp/empty.json`, `--max-budget-usd` (0.50), `--max-turns` (40), and a 900 second timeout.
- At most two jobs run at once.
- The worker answers with `--json-schema` against `result.schema.json`, and the wrapper checks the shape again before printing it.

## Result

Standard output is always one JSON object, also on errors:

| Field | From | Meaning |
| --- | --- | --- |
| `status` | worker or wrapper | `ok`, `needs_approval`, `blocked` or `failed` |
| `summary` | worker or wrapper | Chat-ready text |
| `artifacts`, `approval`, `followups` | worker | See `result.schema.json` |
| `job_id`, `session_id`, `repo`, `mode` | wrapper | `--resume <job_id>` continues that worker session |
| `cost_usd`, `duration_ms` | wrapper | Cost as reported by Claude Code; on a plan login it is an estimate, not a bill |
| `stop_reason` | wrapper | `null` on a normal finish, else `usage`, `setup`, `self_test`, `busy`, `timeout`, `budget`, `max_turns`, `no_output`, `invalid_output` or `error` |

Each job keeps its prompt, raw stream and result under `~/.local/state/agent-dispatch/jobs/<job_id>/`.

## Tests

`make agent-test` (also run by `make maint-test` and so by CI) runs shellcheck and `tests/agent/dispatch-test.sh`, which drives the wrapper against a fake `claude` and never starts a real worker.
