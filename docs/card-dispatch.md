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
| `build` set last by anyone else, even if the owner set it earlier | No; to build it, remove the label and add it again |
| The title changed after the label by anyone but the owner | No, label again |
| The body changed after the script first saw the label, by anyone | No, label again; an earlier change is [not seen](#what-it-cannot-see), and the build takes the body as it then is |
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
| A card of the automation's account that is [not plain text](#text-that-the-page-hides) | No; change it, label again |
| A card of the automation's account whose title or body has more than 8000 characters, the most that one is filed with | No; shorten it, label again |

To label again, remove the label and add it again.
Events are compared by Forgejo's own numbers, and each start uses one of them up before the build begins.
So a label that could not be removed, or a run that died on the way, never starts a second build.
Adding a label that is still on leaves no event, so one that could not be removed has to come off before it counts again, and a comment says so.

Anybody who can write to the repository can rename and delete labels, so the label that counts is known by its number.
When `build` is replaced, removed or exists twice, the script [stops](#stopping-and-starting) and starts over as a first run.

### Text that the page hides

The owner approves what the page shows, and the builder reads the source.
A card of the automation's account was written by a program, and the owner may never have seen its source.
So its title and its body have to be plain text, and one of these refuses it, with the line in which it stands:

- a control character, or one that turns the direction of the text or has no width
- an HTML tag, comment, declaration or entity: `<` before a letter, `/`, `!` or `?`, or a word between `&` and `;`
- a link with a text of its own or a picture, which is `](` or `[[`; an address as it is stays allowed
- the definition of a link or a footnote, which is `]:`
- an address that the page shortens: of an issue, a pull request or a comparison with a `?`, `#` or `|` part, or of a commit with anything after its hash
- anything after a code fence but the name of a language
- a diagram or a formula: a code fence of `mermaid` or `math`, text between two `$`, or `\(` and `\[`
- a table, because a page leaves out the cells of a row that is longer than its head
- a heading with braces, which can hold attributes
- front matter, which is a first line of dashes

The list is `scripts/agent/plain_text.py`, and [`card new`](cards.md#what-the-brain-may-send) refuses by it as well, so such a card fails when it is filed.
It is not applied to a text of more than 8000 characters, which is refused before, because one long card could hold up all others.
Each entry has its tests in `HIDDEN` of `tests/agent/test_card_dispatch.py`: what it refuses, and what is close to it and passes.

The list was checked against the source of Forgejo 17.0.5 on 2026-12-27: `html.go`, `file_preview.go`, `markdown/markdown.go`, `markdown/meta.go` and `markdown/renderconfig.go` in `modules/markup`.
Check it again when an upgrade of Forgejo changes how it renders Markdown.

**What it leaves open.**
An address that is written with backslashes, such as `commit\/`, is not recognised, and the page may shorten it all the same.
The parts of Forgejo that draw formulas and callouts and that clean HTML were not read.
So the list is a net for cards that a program filed, and no proof.
What guards against a card that it misses is what guards every build: the builder is [isolated](builder.md), and its work is a pull request that a person reads before the merge.

**What it costs.**
The entries count wherever they stand, also in a code fence, so they refuse some ordinary text of Home Assistant:

- a comparison without a space after the sign, `a <b`, where `a < b` passes; a placeholder such as `<room>`; and HTML in a Markdown card
- the `[[[ ... ]]]` templates of the button card, and lists in lists such as `[[0, 1]]`
- an index or a list before a colon, `a[0]:`
- two `$` in one text, as in `${a} and ${b}` or `^on$|^off$`, and `\(` or `\[` in a regular expression
- a list item that is only `|` or `|-`
- a comment with a template, `# {{ a }}`, and a template right above a line of dashes

Such a card has to say it another way or name the file, or the owner files it.

A card that the owner opened is refused for an HTML comment or declaration only, because the owner wrote its source.
That holds as long as nobody else changes its body, which everybody with write access can do before the label.

### What it cannot see

Forgejo's API says who changed a title and when a comment was changed.
It shows nothing of these three, so what happens between the label and the script's next look is not noticed:

- **A changed body.** The build takes the body as it is at the first look.
- **A deleted comment of the owner.** The build starts without it.
- **A label with another name for a while.** Somebody renames `build`, the owner adds it under that name, and it gets its name back: an event carries only the current name of its label.

The time between two passes is how long each of them stays open, so the interval of the timer is a security setting.
A pass while builds run or while the `stop` file exists still looks, and one that fails or does not run leaves the gap open for longer.

Who can use these gaps:

- The check of a pull request runs the unread code of a build, and by Forgejo's source its token may change the title and the body of every issue that a workflow opened, because all runs sign in as one user.
  It may not change an issue of the owner or of the automation's account, and since only those build, it cannot change a card.
- Everybody with write access can use all three, and so can a workflow that runs on a push, because its token may write issues.
  This stays: such a run's code is merged or was pushed by somebody with write access.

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
Everything else reaches the builder as it stands in the source, and [some of it](#text-that-the-page-hides) a page does not show.

A comment by anyone else, those of the script included, reaches no builder.
A build that ended without a pull request starts anew with only the comments since then, so an answer has to make sense beside the title and the body; to keep it, put it into the body before you label.

The pull request begins with `Card: #<number>`, so each shows the other.
Every other reference to an issue or a pull request in the text of a build is broken up, in the commit, the pull request and the comments, so that a merge closes no issue.
No program here changes what a card says: the client in `scripts/agent/forgejo_client.py` can comment on an issue, add and remove labels, close and reopen it, and refuses to send anything else.
The one that [files cards](cards.md) can send a new issue and a comment, and nothing to an issue that exists but that comment.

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

`make agent-test` runs `tests/agent/test_card_dispatch.py`, which has one test for each row of the table above, `test_row_01` to `test_row_19`, against a fake Forgejo.
Others fail if a client learns to send the title or the body of an issue that exists, if another repository is accepted, or if a comment by anyone but the owner is in a request.
