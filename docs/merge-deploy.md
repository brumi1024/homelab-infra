# Deploy on merge

`scripts/deploy/merge_deploy.py` watches the protected `main` of a Home Assistant configuration repository on Forgejo.
It deploys a pull request by itself once the owner has labelled it `auto-deploy` and merged it, in either order, and reports the result over ntfy.
It polls, so nothing reaches the box from outside.
Who may approve a deploy is decided here and not in the configuration repository, so a change there cannot loosen it.

The configuration repository brings its own deploy command, `./hactl deploy -i <instance> --ref <commit> --since <commit> --unattended`.
It refuses whatever would need a person, a change to its own tools and checks included, and prints its result as one JSON object on the last line.
Which paths count as such a change is its rule alone.

## What qualifies

The head of `main` is deployed to an instance only when all of these hold.

- `main` is a protected branch.
- Every commit on `main` since the one that the host records is the merge or squash commit of a pull request that the owner's account merged, or a direct push that changes nothing but notes, see below.
- On each of those pull requests, the last thing that happened to the label `auto-deploy` is that the owner's account added it, and the label counts by the table below.
  This is read from the timeline and compared by Forgejo's own event numbers.
- None of those merges is the pull request's own last commit, as after a fast-forward, because that can carry unlabelled commits along.
- The newest run of the workflow `validate.yml` for the push of exactly this head to `main` was successful.
  Commit statuses are not read, because any workflow on any branch can post one under any name.
  A commit message that tells Forgejo to skip the workflow starts no run, so such a merge is held until a person deploys.

### When a label counts

| Case | Deploys |
| --- | --- |
| The owner labels, then merges, with nothing in between | Yes |
| The owner merges, then labels | Yes |
| A comment, a review, another title or description, closing or reopening after the label | Yes, as long as the content is the same |
| A push after the label, forced or not, or in the same second | No, label again |
| Another target branch after the label | No, label again |
| The label removed and not set again | No |
| The label set last by anyone else, even if the owner set it earlier | No |
| Merged by anyone else | No |
| A label from before the first run with `--apply` | No, label again |
| A merge that cannot be tied to the commit that was labelled | No; label again, which helps after anything but a fast-forward |
| A timeline that does not read completely | No, and a message says so |

To label again, remove the label and add it again.
After the merge nothing in the pull request can change any more, so a label from then approves exactly what is on `main`.
A label from before the merge approves what the pull request held at that moment, so the script wants proof that the merge brought exactly that.

- After the label the timeline has no entry of a type that can change the content, before or after the merge.
  The script knows by name the types that cannot; every other one counts as a change, one that a later version of Forgejo adds included.
- Forgejo does not record with which commit a pull request was opened, and it takes a push to a closed one along at its reopening without an entry.
  So the newest run of `validate.yml` for the pull request from before the label has to be of its last commit, and newer than any reopening before the label.
- The last push in the timeline, if there is one, ends with the same commit.
- A merge commit has that commit as its second parent, and Git makes the same files as those on `main` from the merge or squash commit's first parent and that commit.

Set the label once the check of the pull request has started, and reload the page first: a label approves what is there, not what an older page shows.
Use this only with fast-forward and rebase merges disabled in the settings of the repository; that is a condition, not a precaution.
The script refuses those it recognizes, but for a label from after the merge Forgejo keeps no record that proves which commit a pull request ended with.

The first run with `--apply` notes the newest event on the open and merged pull requests with the label, and only later ones count.
Anybody who can write to the repository can rename labels, so where a label already is says nothing about what the owner meant.
A revert is a change like any other and needs its own label.

### Direct pushes that hold nothing back

A direct push to `main` needs no approval when every path it changes is under `docs/`, except `docs/dependencies.md`, or under `state/`.
It has to be a commit that is not a merge, and it may only add, edit or remove plain files: a symlink, a submodule or a changed mode holds the later merges back like any other push.
`hactl` still judges the whole range by its own rule, and if it refuses such a path, the merge ends as one to deploy by hand.

## What it does

Every run looks for labelled merges between the commit that a host is known to have and the head of `main`.
While one waits only for the check of `main` or for another deploy that holds the lock of the host, the run looks again every 30 seconds, for at most 20 minutes; otherwise it ends at once.
A deploy that has begun by then still runs to its end.
While the check runs, a host whose commit is known is asked nothing.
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
There is one message for each merge and instance: after 12 intervals of five minutes, about an hour, or at once if waiting cannot help, such as for a wrong label or a failed check.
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

## The status for other programs

With `--apply` every run replaces `status.json` in the state directory as a whole, so a reader never sees half of it.

```json
{"v": 1, "at": 1766707200, "items": [
  {"pull": 15, "url": "https://git.example.com/owner/ha-config/pulls/15", "merge": "<commit>", "state": "waiting",
   "instances": {"home": "done", "cabin": "waiting"}, "note": "cabin: The check of 0123456789ab has not finished.", "at": 1766707200}]}
```

It holds the 20 merges with the label that changed last, and `at` is when that was, in seconds since 1970.
The `state` of a merge is the one of its instances that needs a person most, in the order of this table.

| State | Meaning |
| --- | --- |
| `failed` | The deploy or its preview failed or was interrupted |
| `by hand` | It does not go out without a person: refused, a label that does not count, a failed check, or deploys are stopped |
| `running` | Files may be on their way to the host |
| `waiting` | It goes out by itself once the note no longer holds |
| `none` | The label was removed before anything happened |
| `done` | The host has it, or it changes no file there |

The text is one line without control characters, of at most 300 characters.
A merge that a person deployed turns to `done` only when the script next asks the host, which is when another labelled merge waits.
A merge without the label is not listed.
The script never reads this file.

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
Its client for Forgejo is `/usr/local/lib/agent-dispatch/forgejo_client.py`, which [builds from issues](card-dispatch.md) use as well.
It runs as `agent`, which holds the credentials for the hosts.
Other jobs and sessions of `agent` can change its state, its checkout and its units, so the rules above protect against a bad pull request, not against a captured `agent`.

Without `--apply` it moves the checkout and previews, but writes to no host, keeps no state and sends nothing.
A preview still connects to the hosts to read them.
Run it that way for a few merges first.
Because it keeps no state, such a trial also counts labels from before the first run; everything else is checked as with `--apply`.

As `agent`, put the variables above into `~/.config/merge-deploy.env` with mode 0600.
Then set `agent_box_merge_deploy: true` for the ops box and apply the `agent_box` role.
It installs `merge-deploy.service` and `merge-deploy.timer` from `scripts/agent/box/` and starts the timer, which begins a run five minutes after the last one ended.

Create the label `auto-deploy` in the repository before that, and add it to a pull request only after the timer has run once; the journal then says from which event on it counts.
On those that carried it during the trial, remove it and add it again if they still have to go out.

One `hactl` run is ended after 45 minutes; the message then says what it still reported.
When the script itself is stopped, it ends `hactl` first, and the next run stops deploys if one was under way.
A message that ntfy does not accept is tried again in every run, and there is no heartbeat until it is delivered.
Neither ntfy nor the heartbeat may answer with a redirect.
Give the monitor behind the heartbeat an interval that leaves room for 20 minutes of waiting and a deploy to every instance.

A run that cannot reach Forgejo deploys nothing and tries again five minutes later; after 6 failed runs in a row, about half an hour, it sends one message.
When the state cannot be read or written, for example on a full disk, nothing is deployed and a message comes every six hours.
A stopped box or timer sends nothing, so an outside monitor has to notice the missing heartbeat.
The heartbeat also comes while deploys are stopped, because the message about that was already sent.

`make merge-deploy-test` runs the tests, which use real Git repositories and a fake Forgejo and `hactl`.
