# Builder

A `change` job of [agent-dispatch](agent-dispatch.md) runs code nobody has read: what the agent writes, the repository's setup and tests, and every package those install.
It runs in a container of its own that holds no credential and reaches nothing at home.
What comes back is checked before it becomes a pull request, and a person merges it.

## How a change travels

1. The router hands a request to `agent-dispatch <repo> change` on the agent box.
2. `build_change.py` packs the current `main` as a Git bundle and passes it to `build-job` in the builder, over SSH to the Proxmox host and then `pct exec`.
3. The builder unpacks the copy, runs `make setup` when the repository has that target, and starts the agent on a new branch.
4. Its commits leave as one patch, beside a structured answer, up to twelve pictures and the logs.
5. `build_change.py` applies the patch in a scratch repository and checks the result.
6. Where a reviewer is configured, it reads the request and the diff; a serious finding goes back to the builder once, and the new version is checked and reviewed again.
7. The change is committed under the agent box's Git identity and becomes a pull request with the review in its description.
8. The phone gets the summary, and a tap opens the pull request.

The agent box runs nothing that came from the builder: a tree of files, text and PNG pictures are all that cross over.
The builder's own commits stay behind, so no author, message or hook of theirs reaches the repository.

## What keeps it closed

- **Network.** The Proxmox firewall lets the container reach the internet and its resolvers, and rejects every private, tailnet and multicast address and all of IPv6.
  The `isolated_guest` role writes those rules on the Proxmox host, so root inside the container cannot lift them.
- **No way in.** Nothing listens beyond the loopback interface: the role masks SSH and the packaged web server, and `pct exec` from the Proxmox host is the only entrance.
- **No credential for a job.** The model credentials belong to root and are read by `model-gateway`, a local proxy that adds them to requests for the Messages API alone.
  The agent and everything it starts see a placeholder.
- **Nothing left for the next job.** A job runs as the `builder` user, sees only its own directory and starts with an empty home and no shared cache, and its working copy is deleted when it ends.
- **A check before every job.** `check-isolation` tries the addresses in `builder_must_not_reach`; when one answers, or the internet does not, the job does not start.
- **Nothing between two jobs.** Jobs run beside each other as the same user, so each has process ids, temporary files and a directory of its own, and `/proc` leads to no other job.
  They share the loopback interface, so a page that one serves for its tests answers the other.
- **Limits.** `builder_jobs` at a time and one for each repository, two hours and 15 USD per job, 300 turns per lane, and `builder_memory_max` and `builder_cpu_quota` for each job.
  Name the memory as an amount, because a percentage counts from the memory of the Proxmox host.
  The pass that answers a review may cost another 5 USD.
  The agent keeps the budget itself, so code that a build runs could spend past it through `model-gateway` for as long as the job lasts.
  The backstop is a spending limit on the API key's workspace, and on a plan its own usage limits.

## What pays for a build

The builder has two lanes, each with a credential and a port of `model-gateway` of its own:

| Lane | Credential | Paid by |
| --- | --- | --- |
| `plan` | a token from `claude setup-token` | the limits of a Claude plan, which your own sessions share |
| `api` | an API key | the account of that key |

With both, a build starts on `plan`.
When the service refuses it because the limit is reached or the token is no longer valid, the same session goes on with `api`, in the same working copy and within the same budget, and the summary says so.
With one, a refusal ends the job with `stop_reason: refused_by_model`.
Turn usage credits off on the plan: with them on, a spent plan is billed further and never refuses.

Both lanes call Anthropic, so neither helps while the service itself is down.

## What is refused before anything is pushed

- A change to `.github/`, `.forgejo/` or `.gitea/`, because a CI definition decides what runs and with which rights.
- A submodule, a link that could lead out of the repository, or a file name with characters that cannot be shown.
- More than 200 files, 2 MB in one file or 20 MB in all; Git unpacks the patch under a memory limit.
- Anything shaped like an API key, a private key or an access token, in the change or in the text of the pull request.
- For a repository on GitHub also tailnet names and addresses, and whatever `private-patterns` on the agent box lists.

A refused job reports the place and the reason, and never the matching text.
Its change stays on the builder for two days.
Files that steer an agent or run by themselves, such as `AGENTS.md`, `Makefile` and `package.json`, are allowed and named at the top of the pull request and in the message.

## Reading a pull request from the builder

Until you have read the diff, let CI run it and nothing else.
A checkout of the branch on the agent box or a desktop machine would run unread code beside real credentials: `make`, a test, an editor that loads the project's settings, or an agent that reads its instructions is enough.
One that was built from an issue begins with `Card: #<number>`; see [card-dispatch.md](card-dispatch.md).
Ask for a correction with `--resume <job>`, which gives the builder the open pull request with everything pushed to it since.

CI runs the same unread code, so a self-hosted runner needs the same lock; see [forgejo-runner.md](forgejo-runner.md).

## Set it up

1. Create an unprivileged Debian container with a static address, as in [guests.md](guests.md#create); 4 cores, 8 GiB of memory and 32 GiB of disk carry a repository with browser tests.
   Give it no Tailscale, and leave it out of the backup, because it holds nothing worth keeping.
2. Close it off with `isolated_guest`, as in [guests.md](guests.md#close-a-guest-off), and add it to the `builders` group as in `hosts.example.yml`.
3. Create the items for one or both lanes from [1password.md](1password.md#builder-credentials-builder_plan_token_item-and-builder_api_key_item) and name them in `builder_plan_token_item` and `builder_api_key_item`.
4. Apply the role, then check it:

   ```bash
   make baseline TAGS=isolated_guest,builder
   make baseline TAGS=isolated_guest,builder APPLY=1
   make verify TAGS=isolated_guest,builder
   ```

5. Set up the ops box as in [agent-boxes.md](agent-boxes.md#set-it-up), and name the builder in `~/.config/agent-dispatch/builder.env`:

   ```
   BUILDER_HOST=pve-1
   BUILDER_VMID=112
   FORGEJO_URL=https://git.example.org
   ```

   `FORGEJO_URL` is needed only for pictures in pull requests on Forgejo.
   Public repositories get no pictures.
   `BUILDER_PICTURES=<folder>` and `BUILDER_PICTURES_URL=https://<ops box>.<tailnet>/pictures` show the pictures of every build on the board, before and after.
   Only their pixels are kept, for 30 days, and `tailscale serve --bg --set-path /pictures <folder>` publishes the folder to the tailnet.
   `BUILDER_JOBS` allows as many builds at once as `builder_jobs` on the builder; without it there is one.
   `BUILDER_PRICES=<input>,<output>,<cache read>,<cache write>`, in USD for a million tokens, gives an estimate of the cost while a build runs.
6. Where a repository is public, list what must never appear there in `~/.config/agent-dispatch/private-patterns`, one regular expression per line: a personal domain, the name of the tailnet, a public address.

The agent box needs root SSH to the Proxmox host, and push access to the repositories.
On GitHub the change goes to a `builder/<job>` branch and `gh` opens the pull request.
On Forgejo it is pushed to `refs/for/main`, which Forgejo treats like a pull request from a fork: its CI gets no secrets and a read-only token.
Protect `main` on both, so that neither path can end there.

## Watch a build

`agent-dispatch --status <job>` prints how far a build is: phase, lane, turn, cost, the last tools and the last thing the agent said.
`agent-dispatch --log <job>` prints the end of its log, with the tools it used and without what they answered.
Neither starts a job or costs anything, and `ops-gate` passes both on for the board.

The log is written by the job, so everything in it is untrusted.
`read-progress` reads it with the rights of a job, follows no link and answers in 3 KB; `progress.py` checks every field, takes out control and invisible characters, secrets and private details, and cuts the rest.
Phases after the build are set on the agent box, whatever the builder says.
What is left is for a screen and never becomes part of a prompt.

## Have changes reviewed

Name a reviewer in `~/.config/agent-dispatch/review.env` on the agent box; without the file nothing is reviewed:

```
REVIEW_COMMAND=/usr/local/lib/agent-dispatch/review-claude
REVIEW_MODEL=<model>
```

The reviewer sees the request, the names of the changed files and the diff, and never what the builder says about its own work.
It has no tools, so text in a diff that addresses it finds nothing to act with, and its answer is shown as text.
Its findings carry a priority: P0 and P1 go back to the builder once, and the rest is for the person who reads the pull request.
A review that fails, takes longer than five minutes or does not fit the schema is reported as missing and holds nothing up.

Another vendor is another program: it takes the prompt on standard input, prints the object of `review.schema.json`, and gets every variable of `review.env`, such as an API key, and none of the agent box's own.

## Change the agent

`builder_agent` names a script in `roles/builder/files/agents/`.
It is called with five paths - the request, the standing instructions, the answer's schema, the answer and the log - in the checked-out copy, and exits 0 once it has written an answer that fits the schema.
Another vendor's agent needs a script of its own, and a lane in `vars/main.yml` and `model-gateway.conf.j2` for its API and key.

`claude` runs Claude Code in auto mode, whose safety check happens in the Messages API.
If the service ever answers without that check, every action is refused and the job ends with `stop_reason: no_safety_check`.

## Tests

`make builder-test` (also run by `make maint-test` and so by CI) runs shellcheck on the builder's scripts and `tests/builder`, which gives `build_change.py` hostile and broken results from a fake builder and drives the agent script through both lanes with a fake `claude`.
On a Linux machine with systemd and sudo, `job-test.sh` also runs whole jobs through the real unit with a fake agent; it installs the job control for that and refuses to run on a builder.
