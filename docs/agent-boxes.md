# Agent boxes

An agent that reads messages, web pages and alerts can be talked into things, and one that holds the infrastructure credentials can do damage.
The `agent_box` role keeps the two apart, on two machines that reach each other through two narrow gates.

| | Brain (`agent_box_mode: brain`) | Ops (`agent_box_mode: ops`) |
| --- | --- | --- |
| Runs | the chat router Hermes with its board, as `hermes` | [`agent-dispatch`](agent-dispatch.md), its workers and the scheduled jobs, as `agent` |
| Holds | its model key and copies of the repositories to read | the credentials of the infrastructure |
| Reaches at home | its resolvers and the gate of the ops box | what its work needs |
| Lets in | `mirror`, which can only run `brain-gate` | `brain`, which can only run `ops-gate` |

## From the brain to the ops box

`ops-dispatch <words>` on the brain takes the words and the standard input of `agent-dispatch` and prints its JSON result:

```
ops-dispatch homelab-infra read --detach < prompt.txt
ops-dispatch --job <job>
```

1. `ops-dispatch` calls SSH with the root-owned `/etc/agent-box/ops.ssh_config`, which pins the host key and names the one key.
2. The SSH server of the ops box ties the user `brain` to `ops-gate`, both in its own configuration and on the key: no terminal, no forwarding, no other command, and only from the brain's address.
3. `ops-gate` takes 1 to 200 letters, digits, spaces, dots, dashes and underscores, splits them at the spaces and hands them to `agent-dispatch` through the one `sudo` rule that `brain` has.
4. `agent-dispatch` checks them as it checks every caller.
   Once the tracker is set up, it hands `card new` and `card comment` to the script that [files cards as issues](cards.md#what-the-brain-may-send).

When the ops box gives no answer, the result has `status: failed` and `stop_reason: unreachable`.
The request may still have arrived, so look before you repeat a build.

## From the ops box to the brain

`agent` reaches `brain-gate` with `/etc/agent-box/brain.ssh_config`.
It takes five requests:

- `publish <repo> <commit>`, with a tar of at most 128 MiB on standard input, replaces the copy of a repository under `/srv/agent-hub/mirrors`.
  The repository must be in `agent_box_mirror_repos`.
  `mirror-publish` refuses an archive with a link that leads out of it, a file that looks like a secret, or anything that is no file, folder or link.
- `card`, with `{"key", "title", "body"}` on standard input, puts a card for `builder` in Triage and prints `{"id": ...}`.
  The key is 1 to 120 of `a-z0-9:._-`, the title one line of up to 120 characters, the body up to 8000 characters, and the whole at most 16 KiB.
  A key that a card on the board already has makes no second card.
  A person decides whether the card goes any further.
- `status`, with one JSON object of at most 256 KiB on standard input, replaces `/srv/agent-hub/status/status.json`, which `hermes` can only read.
  The [board](board.md#what-the-ops-box-tells) shows what is in it.
- `cards`, with one JSON object of the same size, replaces `cards.json` beside it, which holds the [open cards of the tracker](cards.md#what-the-brain-sees).
- `briefing` prints the [morning's briefing](board.md#the-mornings-briefing), or `{}`.
  `brain-gate` passes on its known fields only: a time, a text of at most 1500 characters and at most eight card ids.

Scripts that take a command line use these:

```
MIRROR_PUBLISH="ssh -F /etc/agent-box/brain.ssh_config -- brain publish"
CARD_COMMAND="ssh -F /etc/agent-box/brain.ssh_config -- brain card"
```

The second one is `/usr/local/lib/agent-dispatch/cards.py file` when [cards are issues](cards.md#what-the-programs-of-the-ops-box-send), and then does not leave the ops box.

What `brain-gate` prints comes from the less trusted side: treat it as data.

## What a captured brain can still do

- See the progress of a build and the end of its log.
- Everything a `read` job may: ask a worker questions about the repositories and the estate, and read any stored job result.
- Ask about the house: every [statistic](agent-dispatch.md#house-analysis) that is not refused, and so when it uses power.
- Ask the public web up to ten questions a day, have the [web reader](web-reader.md) open any public page for them, and be told something by a page that the answer quotes.
- Start and stop builds within their daily cap; each ends as a pull request that a person merges.
- Once the tracker is set up, file up to 60 [cards](cards.md) and 120 comments a day as the automation's account, on any subject and any card, and read the open ones; it cannot change, label or close one.
- Send false alerts, which can restart a stack on the auto-heal list within the limits of `agent-dispatch`.
- Use up the plan's usage limits and the daily caps.

It cannot open a shell, choose another command, or reach another machine at home.
Everything its open connections run, a job without `--detach` included, shares a limit of 512 tasks.
A detached job runs under `agent` instead, where the job limits and daily caps of `agent-dispatch` are the bound.

## What the role manages

The role manages the system layer: users, sudo rules, SSH, the firewall of the brain, package sources and tools, and the root-owned programs.
`agent_box_files` in the role's `vars/main.yml` lists those programs; a new one is one more line there.
On the ops box the role also installs the Python packages of `house_data.py`, pinned with hashes in `scripts/agent/house-requirements.txt`, into `/usr/local/lib/house-data`.
The ops box opens no page of the web itself once a [web reader](web-reader.md) is set up.
What lives in a home stays with its user: Hermes itself, Claude Code, logins, checkouts and credentials.

The exception is the user units and their scripts, which lie in `scripts/agent/box/` and are listed in `agent_box_home_files`.
The role writes them as that user, reloads its systemd, and keeps the units in `agent_box_units` enabled and started.
A timer, a path or `qmd.service` restarts when its own file changed.
The settings of a job stay in the files under `~/.config` that its unit names.

- `agent_box_remote_control` lists the Remote Control servers of Claude Code on the ops box, each with a `name` and the `repo` that it serves.
  The role enables them and never starts or restarts one, because that ends its sessions; it prints which one needs a restart by hand.
  `claude-autoupdate` restarts them at night when Claude Code has a new version.
- `agent_box_briefs` lists the files of a mirror that `hermes` gets a copy of in its home, each with a `source` and a `target`.
- `agent_box_skills` names a folder of a mirror whose [skills](#skills) `hermes` gets a copy of.
- `agent_box_hermes_plugin` installs [`brain-guard`](#readers-and-a-limit-on-skill-reviews), and `agent_box_hindsight` the [memory](#memory-with-hindsight).
- `agent_box_board` installs the [board on the phone](board.md).
- `agent_box_enrichment` and `agent_box_briefing` start [what the notes say about a card](board.md#what-the-notes-say-about-a-card) and the [morning's briefing](board.md#the-mornings-briefing).
- `agent_box_card_dispatch` installs the script that builds [labelled issues](card-dispatch.md), root-owned like the programs above, and starts nothing.
- `agent_box_cards` keeps [cards as issues](cards.md): on the ops box it starts the units that show the brain the open ones, and on the brain it lets captured ideas go there.
- `agent_box_infra_preview` starts the timer that [shows what a merge to this repository would change](board.md#what-a-merge-would-change).
- `agent_box_builds` is how many cards build at the same time; raise it together with `builder_jobs` and [`BUILDER_JOBS`](builder.md).
- `agent_box_search_model` lets QMD find a note by its meaning (`vec`) beside the search for words (`lex`).
  The role then downloads the embedding model once, checks its hash, and gives the server up to 1 GB and the index up to 1.5 GB of memory.
  Together with Hindsight they get at most 3 GB, the limit of `knowledge.slice`.
  The first index of all mirrors takes hours at low priority on a small processor, and `lex` answers all the while.
  The larger models that expand a question or rank the answers again stay off: a question must pass `rerank: false`, and `hyde` and a plain `query` return an error.
- `~/.config/qmd/index.yml` is only written when it is missing, so its collections are edited on the box.
- `hermes-gateway.service` belongs to Hermes, and the role leaves it alone.

The role takes nothing away: after a flag goes back to `false`, disable its units by hand as below.

On the brain, the firewall table applies to `hermes` alone: over IPv4 it reaches the internet, its resolvers and the gate, and over IPv6 nothing.
`agent-box-firewall.service` loads it at every start, and each run of the role loads it again.
The units of `hermes` wait for it: when the rules do not load, or that unit is stopped, `hermes` does not run.
Load rules by hand with `systemctl reload agent-box-firewall`, which does not touch `hermes`.
Debian's `nftables.service` is masked, because each start, stop and reload of it flushes every table.
The role removes Postfix, whose daemon would connect to port 25 of any address at home that `hermes` names as a recipient.
On both boxes only root and the group `tailscale` reach the socket of `tailscaled`, which would otherwise dial past that table for any user.

`agent_box_hermes_ports` lists the loopback ports that only `hermes` and root may open: those of Hermes, of the board, of QMD (8181) and of Hindsight (8652 and 8653).

## What Hermes gets beside its brief

Hermes reads its own `~/.hermes/config.yaml`, which the role leaves alone.
Each part below names the keys to set there by hand; keep a copy of the file, and restart `hermes-gateway` once after all of them.
The names are those of Hermes 1.1.1.

### Skills

`hermes-brief-sync` copies every `<name>/SKILL.md` below `agent_box_skills` to `~/.hermes/external-skills/` whenever a mirror changes, and removes a skill that is gone.
A name is made of `a-z`, `0-9` and dashes, a file is no link and has at most 64 KiB, and `@BOARD_URL@` becomes the address of the board.
While the source is missing or holds no skill, the copies stay as they are.

```yaml
skills:
  external_dirs: ["~/.hermes/external-skills"]
  write_approval: true
```

Hermes looks for that folder when it starts, so run `systemctl --user start hermes-brief-sync` as `hermes` before the restart.

### Readers and a limit on skill reviews

`delegate_task` gives a subagent the tools of its parent, the shell included, and no key of Hermes changes that.
The plugin `brain-guard` in `scripts/agent/hermes/` provides a route that does:

- Every subagent gets the tools of the MCP server `qmd`, Sonnet and fixed instructions, whatever the model asks for.
- As a second layer, a hook blocks every other tool in the session of a subagent, except the two that look up the description of a tool.
  It knows only the sessions that Hermes named to it, so a subagent without a session id has the first layer alone.
- At most three reviews of the skills run in a day, or `BRAIN_GUARD_REVIEWS` in the environment of the gateway; when the count cannot be written or is of a later day, none does.

```yaml
plugins:
  enabled: [brain-guard]  # beside those that are there
  auto_apply: false
delegation:
  backend: notes-readers
  inherit_mcp_toolsets: false
  orchestrator_enabled: false
  max_spawn_depth: 1
  max_concurrent_children: 3
  max_iterations: 12
  child_timeout_seconds: 180
  max_cost_usd_per_call: 1
  fallback_providers: []
auxiliary:
  background_review: {enabled: true, provider: anthropic, model: claude-haiku-5-5}
memory:
  nudge_interval: 0
```

`delegation` also has to leave `agent.disabled_toolsets` and join the lists under `platform_toolsets` that should have it.
Set `delegation.backend` first: while it names a route that no plugin provides, Hermes refuses to delegate, and without the key a subagent has the shell.
`child_timeout_seconds` counts from the last sign of life, so it does not bound a reader that keeps working.
`make verify` reads that file without printing it, and fails while the plugin is not on or `delegate_task` could go past it.
It reads the file and not the running gateway, so restart `hermes-gateway` after each change of these keys.
To turn the readers off, put `delegation` back into `agent.disabled_toolsets`; to turn the reviews off, set `auxiliary.background_review.enabled: false`.

### Memory with Hindsight

`hindsight.service` runs [Hindsight](https://github.com/hindsightai/hindsight) with a Postgres of its own and an embedding model on the processor, and asks Haiku to extract what is worth keeping.
Nothing goes to a cloud service but those questions, and nothing is downloaded while it runs.

- The API listens on `127.0.0.1:8652` and Postgres on `127.0.0.1:8653`, and neither on a Unix socket.
  Postgres has a login that everybody knows, so the firewall rule for `agent_box_hermes_ports` is what keeps other users out.
- The packages come from `scripts/agent/box/hindsight/requirements.txt`, all pinned with hashes, into `~/.local/share/hindsight/venv`, 1.2 GB; its first line says how to renew it.
- It needs about 1 GB of memory and gets at most 1.25 GB, and it sees neither `~/.hermes` nor `board.env` nor the key of the gate.
- It has no daily limit of its own: each turn of the chat that is remembered costs a question of at most 8000 tokens in the answer, two at a time at most, and more of them when one fails.
- The memories are in `~/.pg0`.

1. Make a key in a workspace of its own in the Claude Console, with a small monthly spend limit: Hindsight has no limit of its own, so this one is the only bound.
   As `hermes`, write `HINDSIGHT_API_LLM_API_KEY=<key>` into `~/.config/hindsight.env` with mode 0600, and nothing else.
2. Set `agent_box_hindsight: true` and apply the role.
3. Install the Hindsight plugin of Hermes, let it talk to `http://127.0.0.1:8652` in its mode `local_external`, and set `memory.provider: hindsight`.

`make verify` then fails when Hindsight is not healthy, when one of its ports listens on another address, or when less than 2 GB of memory is available.
It does not notice a wrong key, because Hindsight is healthy without one: tell Hermes something, and ask for it in a new session.
To turn it off, run `hermes memory off` and `systemctl --user disable --now hindsight`, and set the flag to `false`.

## When the firewall does not load

Root's way in does not depend on `hermes` or its rules: use `pct exec <vmid> -- bash` on the Proxmox host, or SSH as root.

1. `systemctl status agent-box-firewall` and `nft -c -f /etc/nftables.d/agent-box.nft` name the fault.
2. Correct the inventory and apply the role, which refuses rules that do not parse.
3. `systemctl start agent-box-firewall`, then `systemctl start user@$(id -u hermes)`.

## Set it up

1. Create two unprivileged Debian containers with static addresses, as in [guests.md](guests.md#create); the packages of the ops box are for amd64.
   Join each to the tailnet if it needs it.
   Tailscale SSH does not read the SSH server's configuration, so the tailnet policy must not admit anybody as `brain` or `mirror`, and must give the brain access to nothing.
2. Add both to the `agent_boxes` group as in `hosts.example.yml`, each with the address of the other in `agent_box_peer_address`, and leave the keys empty.
   Set `agent_box_remove_agent: true` on a brain that never had the user `agent`.
3. Apply the role.
   It starts the timers as well, and their jobs fail until steps 5 and 6 are done.
   Each box makes its own key pair, whose private half never leaves it, and the run ends by printing what the other box's entry needs.

   ```bash
   make baseline TAGS=agent_box
   make baseline TAGS=agent_box APPLY=1
   ```

   The dry run stops early on a new ops box, because Ansible needs `python3-debian` there to preview package sources.
4. Copy the printed `agent_box_peer_gate_key` and `agent_box_peer_host_key` into the entry of the other box, and apply again.
   Until then the gates are shut.
5. As `agent` on the ops box, install Claude Code and log in, run `uv tool install shellcheck-py`, because Debian's shellcheck is too old for `make agent-test`, and set up the checkouts and files that [agent-dispatch.md](agent-dispatch.md#install) names.
   Then start each server of `agent_box_remote_control` with `systemctl --user start <name>`.
6. As `hermes` on the brain, install Hermes, and the packages of QMD, again whenever the role says that they changed:

   ```bash
   cd ~/.local/share/qmd && npm ci --ignore-scripts --omit=optional --omit=peer --no-audit --no-fund
   systemctl --user restart qmd
   ```

7. Run `make verify TAGS=agent_box`.
   It fails for a failed unit of the system or of the box's user, except single jobs and `homelab-maint`, which report for themselves.
   It sends a harmless request through both gates, tries `agent_box_canaries` as `hermes`, lists the `sudo` rules of the users, and looks for credentials on the brain.
   It fails for as long as a user `agent` or its home is there.

## Split a box that has both users

The role can run on a brain where `agent` still works: it keeps the rules that let `hermes` call `agent-dispatch` there, and leaves the programs of `agent` alone.

1. Stop the timers of `agent` on the brain, then set up the ops box, where the role starts them.
2. Stop `mirror-sync.timer` and `mirror-check.timer` of `agent` on the brain before its entry gets `agent_box_peer_gate_key`, because that run hands the mirrors to `mirror`.
3. Point every caller of `agent-dispatch` on the brain at `ops-dispatch`: scripts and briefs.
4. Disable every timer and service of `agent` with `systemctl --user disable --now`, then end its session as root:

   ```bash
   loginctl disable-linger agent
   loginctl terminate-user agent
   ```

5. Set `agent_box_remove_agent: true` and apply.
   This removes `agent` and `agent-dispatch` from the brain, moves the home to `/root/agent-home`, and names files of `agent` that lie elsewhere.
   It refuses while `agent` has a process or an enabled timer, or a file of `hermes` still calls `agent-dispatch` through `sudo`.
6. Take what you still need out of `/root/agent-home` and delete it by hand, because it holds credentials.
   `verify` fails until it is gone.

## Rotate a gate key

The key that a box uses lies in `/etc/agent-box`: `ops.key` on the brain, `brain.key` on the ops box.
The gate is shut between the second and the third step.

1. On the box that uses the key, remove it and its `.pub` file.
2. Apply the role to that box, which makes a new pair and prints the public half.
3. Put it into `agent_box_peer_gate_key` of the other box and apply the role there.

To shut a gate at once, empty `agent_box_peer_gate_key` of the box it leads into and apply.
A new SSH host key goes into `agent_box_peer_host_key` of the other box in the same way.

## Tests

`make agent-test` gives both gates hostile requests, archives and cards, and sends requests through a real SSH server with the role's own files.
It also checks the user units and their scripts, and installs them into an empty home with a fake `systemctl`.
The plugin is tested with a stand-in for the one module of Hermes that it needs.
