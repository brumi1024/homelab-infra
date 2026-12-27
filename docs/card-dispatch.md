# Builds from issues

`scripts/agent/card_dispatch.py` turns issues of `ha-config` on Forgejo into `change` jobs of [`agent-dispatch`](agent-dispatch.md) once the owner has labelled them `build`.
An issue is a card: it takes the build, its questions and its pull request until the change is merged and deployed.
Who may start a build is decided here and by Forgejo's record of who added the label, and not by a text, a file of the repository or a program.

It builds `ha-config` and nothing else, because only there the owner has an account of their own and the automation has another.
Nothing starts it yet: the [board](agent-dispatch.md#builds-from-the-board) still does that work, and until it is switched off this script is for `--dry` only.

## When a label counts

| Case | Starts |
| --- | --- |
| The owner adds `build` to an open issue | Yes |
| The owner adds it again after a hand-back, with or without a new comment | Yes, and the same pull request goes on while it is open |
| `build` set last by anyone else, even if the owner set it earlier | No |
| The title changed after the label by anyone but the owner | No, label again |
| The body changed after the script first saw the label, by anyone | No, label again; an earlier change is [not seen](#what-it-cannot-see) |
| An issue that neither the owner nor the automation's account opened, such as one of a workflow | No; file one of your own for it |
| Another label renamed to `build`, or `build` deleted and made anew | No; the script stops and says so |
| A label from before the first run with `--live` | No, label again |
| The label removed before the script saw it | No |
| A closed issue | No |
| A pull request, which Forgejo also lists as an issue | No |
| Text in an issue or a comment that claims a label, a status or an approval | No; only the timeline counts |
| A timeline that does not read completely | No, and a message says so |
| The builder is busy or the builds of the day are used up | It waits, with the label on |
| An issue of any other repository | Nothing reads it |
| A comment of the owner changed after the label, by anyone | No, label again |
| An HTML comment or declaration in the body or in a comment of the owner, which the page does not show | No; take it out, label again |

To label again, remove the label and add it again.
Events are compared by Forgejo's own numbers, and each start uses one of them up before the build begins.
So a label that could not be removed, or a run that died on the way, never starts a second build.
Adding a label that is still on leaves no event, so one that could not be removed has to come off before it counts again, and a comment says so.

Anybody who can write to the repository can rename and delete labels, so the label that counts is known by its number.
When `build` is replaced, removed or exists twice, the script [stops](#stopping-and-starting) and starts over as a first run.

### What it cannot see

Forgejo's API says who changed a title and when a comment was changed, and nothing about a changed body.
A change of the body between the label and the script's first look is therefore not noticed.

- The check of a pull request runs the unread code of a build, and by Forgejo's source its token may change the title and the body of every issue that a workflow opened, because all runs sign in as one user.
  It may not change an issue of the owner or of the automation's account, and since only those build, this gap is closed.
- Everybody with write access can change any body, and so can a workflow that runs on a push, because its token may write issues.
  This gap stays: such a run's code is merged or was pushed by somebody with write access.

Reload the page before you label: a label approves what is there, not what an older page shows.

## A card's way

1. The owner adds `build`.
   The script starts the build, removes the label, sets `state/building` and comments the job.
2. The build ends.
   With a pull request the card gets `state/review` and a comment with the summary, the risk that the review names and the address; otherwise `state/blocked` and a comment with the reason or the question.
3. The owner answers with a comment, if there is something to say, and adds `build` again.
   While the pull request is open the build goes on there; otherwise it starts anew.
4. The pull request is merged and, where something deploys it, deployed: a comment says so, and the issue is closed.
   After a pull request that was closed without a merge, a comment says so and the issue stays as it is.
   After a failed deploy the issue is opened again if it was closed, with `state/blocked` and a comment, and closed once the deploy is done.

An open issue without a `state/` label waits for the owner.
The three `state/` labels exclude each other; they are for people and filters, and no rule reads them.
One build runs at a time, and the oldest label goes first.
What became of a pull request, its checks and its deploy comes from the [status of the ops box](board.md#what-the-ops-box-tells), which keeps a pull request for 60 days after its last build.

## What reaches the builder

- The title and the body, as the script first saw them under the owner's label.
- The comments of the owner's account since the last build started, or all of them before the first.
- When the build goes on in a pull request whose checks are red, the end of the failed log from the status of the ops box, marked as output.

Invisible characters are left out of the title, the body and the comments, because the owner does not see them.
Markdown has more ways to hide text, such as attributes of HTML tags, titles of links, link definitions, footnotes that nothing names, and words after the language of a code block.
All of that stays in and reaches the builder, so look at the source of a card that a program wrote before you label it.

A comment by anyone else, those of the script included, reaches no builder.
A build that ended without a pull request starts anew with only the comments since then, so an answer has to make sense beside the title and the body; to keep it, put it into the body before you label.

The pull request begins with `Card: #<number>`, so each shows the other.
Every other reference to an issue or a pull request in the text of a build is broken up, in the commit, the pull request and the comments, so that a merge closes no issue.
No program here changes what a card says: the client in `scripts/agent/forgejo_client.py` can comment on an issue, add and remove labels, close and reopen it, and refuses to send anything else.

## What it needs

| Variable | Value |
| --- | --- |
| `CARD_DISPATCH_FORGEJO_URL` | Address of Forgejo, such as `https://git.example.com` |
| `CARD_DISPATCH_REPO` | Repository, such as `owner/ha-config`; any other name is refused |
| `CARD_DISPATCH_TOKEN` | Forgejo token of the automation's account, with the scopes `read:repository` and `write:issue`; for `--dry`, `read:repository` and `read:issue` |
| `CARD_DISPATCH_OWNER` | Login of the only account whose label and comments count |
| `CARD_DISPATCH_AGENT` | Login of the automation's account, the only other one whose issues build; it cannot be the owner's |
| `CARD_DISPATCH_STATE_DIR` | Optional, `~/.local/state/card-dispatch` by default |
| `CARD_DISPATCH_PULLS` | Optional, the pull requests that `estate_status.py` keeps, `~/.local/state/estate-status/pulls.json` by default |
| `CARD_DISPATCH_COMMAND` | Optional, `/usr/local/bin/agent-dispatch` by default |

The token must not be one of the owner's account, and agents must hold no token or browser session of it, because that account is the whole approval.
With such a token the script would also take its own comments for the owner's.
`agent-dispatch` does not get these variables in its environment.

The labels `build`, `state/building`, `state/blocked` and `state/review` have to exist in the repository.
Without `build` nothing starts, and a missing `state/` label is only reported.

## Running it

The [`agent_box`](agent-boxes.md) role installs the script on the ops box as `/usr/local/lib/agent-dispatch/card_dispatch.py` once `agent_box_card_dispatch` is `true`.
It runs as `agent`, and one of two modes has to be named.

| Mode | Does |
| --- | --- |
| `--dry` | Reads the labelled issues and prints which would start, in their order, and why each other one would not; it changes nothing on Forgejo, starts nothing and keeps no state |
| `--live` | One pass: hands back builds that have ended, closes cards that are done, and starts the next one |

As `agent`, put the variables above into `~/.config/card-dispatch.env` with mode 0600, then:

```bash
( set -a; . ~/.config/card-dispatch.env; /usr/local/lib/agent-dispatch/card_dispatch.py --dry )
```

`--dry` reads the state of `--live`.
Before there is one, it also counts labels of any age and sees no change of a body; everything else is checked as with `--live`.

The first run with `--live` notes the newest event on the issues with the label, and only later ones count.
A run whose steps did not all succeed goes on with the other cards, prints what failed and ends with 1; the next run tries again.
A start that was interrupted is not tried again: the card is blocked, because a build may be running that nobody follows.

## Stopping and starting

The file `stop` in the state directory holds every start while it exists; builds that run are still handed back, cards still closed, and texts under a label still noted.
The script writes it when the label is not the one it knows or its state file is damaged, with the reason as its content, and a person can create it at any time.

```bash
touch ~/.local/state/card-dispatch/stop
```

After either of these two the next run without the file starts over as a first run, so labels from before it do not count.

## Tests

`make agent-test` runs `tests/agent/test_card_dispatch.py`, which has one test for each row of the table above, `test_row_01` to `test_row_17`, against a fake Forgejo.
Others fail if the client learns to send the title or the body of an issue, if another repository is accepted, or if a comment by anyone but the owner is in a request.
