# Deploy on merge

`scripts/deploy/merge_deploy.py` watches the protected `main` of a Home Assistant configuration repository on Forgejo.
It deploys a merged pull request by itself once the owner has merged it and then labelled it `auto-deploy`, and reports the result over ntfy.
It polls, so nothing reaches the box from outside.
Who may approve a deploy is decided here and not in the configuration repository, so a change there cannot loosen it.

The configuration repository brings its own deploy command, `./hactl deploy -i <instance> --ref <commit> --since <commit> --unattended`.
It refuses whatever would need a person, a change to its own tools and checks included, and prints its result as one JSON object on the last line.
Which paths count as such a change is its rule alone.

## What qualifies

The head of `main` is deployed to an instance only when all of these hold.

- `main` is a protected branch.
- Every commit on `main` since the one that the host records is the merge or squash commit of a pull request, and the owner's account merged it.
- On each of those pull requests, the last thing that happened to the label `auto-deploy` is that the owner's account added it, after the merge.
  This is read from the timeline and compared by Forgejo's own event numbers.
- None of those merges is the pull request's own last commit, as after a fast-forward, because that can carry unlabelled commits along.
- The newest run of the workflow `validate.yml` for the push of exactly this head to `main` was successful.
  Commit statuses are not read, because any workflow on any branch can post one under any name.
  A commit message that tells Forgejo to skip the workflow starts no run, so such a merge is held until a person deploys.

After the merge nothing in the pull request can change any more, so the label approves exactly what is on `main`.
Use this only with fast-forward and rebase merges disabled in the settings of the repository; that is a condition, not a precaution.
The script refuses those it recognizes, but Forgejo keeps no record that proves which commit a pull request ended with.

A label from before the merge does not count: remove it and add it again.
Neither does one from before the first run with `--apply`: that run notes the newest event on the merged pull requests with the label, and only later ones count.
Anybody who can write to the repository can rename labels, so where a label already is says nothing about what the owner meant.
A revert is a change like any other and needs its own label.

## What it does

Every run looks for labelled merges between the commit that a host is known to have and the head of `main`.
For an instance where one waits it goes through these steps:

1. Ask `hactl` what the host records, by a preview with a `--since` that never matches: it refuses and names the commit before it builds or runs anything.
2. Check the approval of every commit since then, and the workflow run.
3. Bring the checkout to the commit that the host records, and preview the change from there.
4. If the preview is `ready`, read `main` and every approval again, and run the same command with `--apply`.
5. Send one ntfy message: deployed, or refused with the reason.

All approvals come before the preview, because the preview already runs parts of the change, such as its dashboard modules.
`hactl` refuses if the host no longer records the commit given as `--since`.

## What holds a deploy back

Direct pushes to `main` are the normal way of working and cause neither messages nor traffic to the hosts as long as no labelled merge waits.
A labelled merge waits while something is in the way: a commit since the deployed one without approval, an unfinished check, a busy lock, or a host that moved during the preview.
Every run tries again, so it goes out by itself once a person has deployed the direct push before it.
There is one message for each merge and instance: after 30 runs, about an hour, or at once if waiting cannot help, such as for a wrong label or a failed check.
Runs while deploys are stopped do not count.

A refusal by `hactl` wrote nothing and is final for that merge and instance, with one message.
The refused change stays between the host's commit and every later merge, so later merges are refused for the same reason until a person deploys.

`hactl` also refuses while the host does not match a fresh build of the commit it records, for example after a changed secret or an edit by hand on the host.
That lasts until a person deploys.

A merge that changes no file on the host, such as one of only tools, does not move the host's record either, and one message says so.
If it changed tools or checks, every later merge is refused until a person deploys.

What is done with stays done with, whatever happens to the pull request, until the owner's account adds the label once more.

Anything else that goes wrong stops all automatic deploys: a failed preview, a failed or interrupted deploy, output without a usable result, local changes in the checkout, an unprotected `main`, a damaged state file, or a label `auto-deploy` that was replaced, removed or exists twice.
After such a stop for the label, or for a damaged state file, the next run starts over as a first run, so labels from before it do not count.
After a failed deploy the message begins with the rollback command and says whether files may already be on the host.
The script never rolls back by itself.

## Stopping and starting

The file `stop` in the state directory holds every deploy while it exists.
The script writes it after a failure, with the reason as its content, and a person can create it at any time.

```bash
touch ~/.local/state/merge-deploy/stop
rm ~/.local/state/merge-deploy/stop
```

It does not interrupt a deploy that is already running.
Before removing it after a failure, check the host with `./hactl status -i <instance>`.
A merge whose deploy failed is not tried again on that instance, so a rollback by hand stays; the next approved merge does include it, so revert it on `main` first.

## The checkout

The script needs its own clone of the configuration repository, used by nothing else: no person, no agent session and no other job works in it.
A single local change or untracked file stops all deploys.
Ignored files, such as the environment file and the secrets that `hactl` needs, stay where they are.
Git hooks are not run in it.

The code that judges a deploy comes from this checkout, so the script never moves it to the change.
It only moves it to the commit that the host records, and only if that is on the protected `main`.
That commit is trusted because a person deployed it, or because it was approved and passed every check here.
A person who deploys new tools by hand therefore brings the checkout forward as well.
When a lock or project file differs between the two commits, the script runs `make setup` there before it uses the checkout again.

Set it up once, at a commit you trust:

```bash
git clone <address> ~/merge-deploy/ha-config
cd ~/merge-deploy/ha-config
make setup
```

Then add the environment file and the secrets.

## What it needs

| Variable | Value |
| --- | --- |
| `MERGE_DEPLOY_FORGEJO_URL` | Address of Forgejo, such as `https://git.example.com` |
| `MERGE_DEPLOY_REPO` | Repository, such as `owner/ha-config` |
| `MERGE_DEPLOY_TOKEN` | Forgejo token with the scopes `read:repository` and `read:issue` |
| `MERGE_DEPLOY_OWNER` | Login of the only account whose merge and label count |
| `MERGE_DEPLOY_INSTANCES` | Instances to deploy, in order, separated by spaces |
| `MERGE_DEPLOY_CHECKOUT` | Path of the checkout |
| `MERGE_DEPLOY_HEARTBEAT_URL` | Called after each run without an error or an undelivered message; required with `--apply` |
| `MERGE_DEPLOY_STATE_DIR` | Optional, `~/.local/state/merge-deploy` by default |
| `NTFY_URL`, `NTFY_TOKEN` | Topic address and token; the address is required with `--apply` |

The account of the token needs to read the repository and nothing more.
The remote `origin` of the checkout needs read access of its own, for example a read-only deploy key.
The first validation builds Python packages of Home Assistant, for which the `agent_box` role installs `g++`.
`hactl` does not get the Forgejo and ntfy tokens in its environment, but it runs as the same user.

Agents must not hold a token or a browser session of the owner's account, because that account is the whole approval.
Give them an account of their own that can neither push to `main` nor administer the repository.

## Running it

The [`agent_box`](agent-boxes.md) role installs the script root-owned on the ops box as `/usr/local/bin/merge-deploy`; after a change here, run `make baseline TAGS=agent_box APPLY=1`.
It runs as `agent`, which holds the credentials for the hosts.
Other jobs and sessions of `agent` can change its state, its checkout and its units, so the rules above protect against a bad pull request, not against a captured `agent`.

Without `--apply` it moves the checkout and previews, but writes to no host, keeps no state and sends nothing.
A preview still connects to the hosts to read them.
Run it that way for a few merges first.
Because it keeps no state, such a trial also counts labels from before the first run; everything else is checked as with `--apply`.

As `agent`, put the variables above into `~/.config/merge-deploy.env` with mode 0600, and create `~/.config/systemd/user/merge-deploy.service`:

```ini
[Unit]
Description=Deploy labelled Home Assistant merges

[Service]
Type=oneshot
EnvironmentFile=%h/.config/merge-deploy.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 -I /usr/local/bin/merge-deploy --apply
TimeoutStartSec=4h
```

And `~/.config/systemd/user/merge-deploy.timer`:

```ini
[Unit]
Description=Watch merged Home Assistant pull requests

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
```

Then enable it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now merge-deploy.timer
```

Create the label `auto-deploy` in the repository before that, and add it to a merged pull request only after the timer has run once; the journal then says from which event on it counts.
On those that carried it during the trial, remove it and add it again if they still have to go out.

One `hactl` run is ended after 45 minutes; the message then says what it still reported.
When the script itself is stopped, it ends `hactl` first, and the next run stops deploys if one was under way.
A message that ntfy does not accept is tried again in every run, and there is no heartbeat until it is delivered.
Neither ntfy nor the heartbeat may answer with a redirect.
Give the monitor behind the heartbeat an interval that leaves room for a deploy to every instance.

A run that cannot reach Forgejo deploys nothing and tries again two minutes later; after 15 failed runs in a row it sends one message.
When the state cannot be read or written, for example on a full disk, nothing is deployed and a message comes every six hours.
A stopped box or timer sends nothing, so an outside monitor has to notice the missing heartbeat.
The heartbeat also comes while deploys are stopped, because the message about that was already sent.

`make merge-deploy-test` runs the tests, which use real Git repositories and a fake Forgejo and `hactl`.
