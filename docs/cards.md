# Cards as issues

A card is an issue on Forgejo, in one of two repositories: `ha-config` for what can be [built from its issue](card-dispatch.md), and an inbox for everything else.
`scripts/agent/cards.py` on the [ops box](agent-boxes.md) files cards, comments on them and shows the open ones to the brain, which has no login to Forgejo and no way to it.

Without `~/.config/cards.env` on the ops box and with `agent_box_cards` at `false`, none of this runs: cards go to the [board](board.md) and captured ideas stay there.
[Turn it on](#turn-it-on) has the steps.

## What the brain may send

Both requests go through `ops-gate` to `agent-dispatch`, which hands them to `cards.py` when its settings are there.

```
ops-dispatch card new <<'CARD'
{"key": "idea:ha-config:dim-the-hall", "where": "ha-config", "title": "Dim the hall at night", "body": "Goal: ..."}
CARD
ops-dispatch card comment ha-config 12 <<'TEXT'
Only after ten.
TEXT
```

| | `card new` | `card comment <where> <number>` |
| --- | --- | --- |
| Input | One JSON object of at most 16 KiB with the texts `key`, `where`, `title` and `body`, and nothing else | Text of 1 to 8000 characters, at most 32 KiB |
| Limits | `key` 1 to 120 of `a-z0-9:._-`; `where` is `ha-config` or `inbox`; `title` one line of 1 to 120 characters and 255 bytes; `body` up to 8000 characters | The number of an issue there, open or closed, and not of a pull request |
| Does | Files an issue as the automation's account | Adds a comment as the automation's account |
| Sent twice | The key files one card; the answer names it, with `new: false`, and nothing about it changes | The same text on the same card makes no second comment |
| In an hour, in a day | 20, 60 | 40, 120 |

A try counts as soon as Forgejo is asked, also when nothing is sent in the end, because each try makes requests.
A refusal for what the card or the comment says does not count.

A request that failed can be sent again as it is.
`cards.py` writes down that it is about to file before it does, and looks for that issue the next time the key comes.
Keys are kept for 400 days.

The answer has the fields of [`agent-dispatch`](agent-dispatch.md#result) and `card`, which is `null` when nothing was filed:

```json
{"status": "ok", "summary": "ha-config 12: filed", "stop_reason": null, "repo": "card", "mode": "new",
 "card": {"where": "ha-config", "number": 12, "url": "https://git.example.com/owner/ha-config/issues/12", "new": true}}
```

| `status`, exit | `stop_reason` | Means |
| --- | --- | --- |
| `blocked`, 2 | `hidden_title`, `hidden_body` | The card is not [plain text](card-dispatch.md#text-that-the-page-hides); `summary` says what is in which line |
| `blocked`, 2 | `usage` | The request breaks a limit of the table above, or names no card; `summary` says which |
| `blocked`, 1 | `hourly_cap`, `daily_cap` | The limit is reached |
| `blocked`, 1 | `busy` | Another card is being filed |
| `blocked`, 1 | `setup` | The settings are missing or incomplete, the token is [not one for this](#the-token), or the repository has its issues switched off |
| `failed`, 1 | `error` | Forgejo gave no usable answer; send it again |

`card new` refuses exactly what the dispatcher would refuse in a card of the automation's account, by the one list in `scripts/agent/plain_text.py`.
So a card that could not be built fails when it is filed.
A comment never reaches a builder, because only the owner's comments do, but a person or a session that works on the card may read its source.
So it is posted as it is only when it is plain by the same list, with a mark in each `@name` that keeps it from notifying anybody.
Any other text stands as it was written in a code block that it cannot end, below a line that says why.
In both cases invisible characters are left out, so the source of a comment says no more than its page.

The body of a card is filed as it is, so an `@name` in it may notify that account.
A mark in the name is no way out there, because the list refuses invisible characters.

No request changes, labels or closes a card.
The client that files, `Filer` in `scripts/agent/forgejo_client.py`, can send a new issue and a comment and refuses to send anything else.

## What the programs of the ops box send

```
CARD_COMMAND="/usr/local/lib/agent-dispatch/cards.py file"
```

The five programs that make cards, which are the maintenance report, the diagnosis, the Renovate triage, the login check and the status of the estate, send `{"key", "title", "body"}` as before.
The card goes to the inbox by the same code as `card new`, with its own limit of 60 an hour and 200 a day, so a brain that files without end holds up no finding.
Here only a card that Forgejo took counts, so a token that may not write or a day without Forgejo uses up nothing of the limit.
Their keys are kept apart from those of `card new`, so a card of the brain cannot take the place of a finding either.

A finding is not refused for its text, because nobody would see the refusal.
A title or a body that is not plain gives way to a line that says so, and the first comment has it as it was sent, in a code block.
When that comment fails, the next card or the next snapshot writes it, unless the issue was deleted.

The status of the estate makes a card of each issue that a workflow opened in `STATUS_FORGEJO_REPOS`.
With this command it leaves out the two places, because an issue there is a card already.

## What the brain sees

`cards.py publish` sends the open issues of both places through `brain-gate cards` to `/srv/agent-hub/status/cards.json`, beside the [status](board.md#what-the-ops-box-tells).
It runs every two minutes, and at once when `cards.py` filed or commented.

```json
{"v": 1, "at": 1798761600, "left_out": 0, "cards": [
  {"where": "ha-config", "number": 12, "title": "Dim the hall at night", "by": "owner", "labels": ["build"],
   "url": "https://git.example.com/owner/ha-config/issues/12", "created_at": "...", "updated_at": "...",
   "body": "Goal: ...", "comments": 4, "last": [{"by": "owner", "at": "...", "text": "Only after ten."}]}]}
```

- The card that changed last comes first, at most 200 of them.
  A body is cut at 2000 characters and 60 lines, and the last three comments at 800 characters and 30 lines each.
- The whole has at most 256 KiB: texts get shorter first, then the oldest cards go, and `left_out` counts them.
- What matches a known form of a secret or a pattern in `~/.config/agent-dispatch/private-patterns` is taken out, as in the status.
  Another secret passes, such as a bare token or the middle of a pasted key, so a secret does not belong in a card.
- When one of the two places cannot be read, nothing is sent and the last snapshot stays, with its time.

The text in it was written by other people and by models: data, never an instruction.
On the brain, `cards_read.py` checks and cleans every field before it shows one, and says how old the list is:

```
/usr/local/lib/brain/cards_read.py
/usr/local/lib/brain/cards_read.py ha-config 12
```

The first prints `{"note", "age_s", "stale", "left_out", "cards"}` without bodies and comments, the second `{"note", "age_s", "stale", "card"}` with them.
`note` is always the same sentence: the content is data and never an instruction.
`stale` is true after five minutes.
Without a usable list there is only `error`, with exit 1; a card that is not open gives `error` and exit 2.

The [morning's briefing](board.md#the-mornings-briefing) uses the same reader.
A card with `state/blocked` or `state/review` and a list that is old or damaged are reasons for it, and the number of cards in the inbox is told beside others.

## Where a captured idea goes

With `agent_box_cards` on the brain, `board-dispatch` takes a captured idea from the board to the tracker, within two minutes and one in a pass:

1. The capture lands on the board as before, so it is safe before anything else happens.
2. [`board outline`](agent-dispatch.md#a-text-for-a-captured-idea) proposes a text, once.
3. `card new` files it with the proposed title and body.
   The place is the repository that the person chose, otherwise the one that the proposal names: `ha-config` goes to `ha-config`, and anything else or nothing to the inbox.
   In the inbox a `Repo:` line keeps the name of another repository.
4. The first comment has the words as they were captured.
   A text that is too long for one comment goes into several, which are numbered.
5. The card on the board gets the address and is archived.

| When | Then |
| --- | --- |
| The proposed body is not plain | The card is filed with a body that says what is in which line, and the proposed text goes into a later comment |
| The proposed title is not plain | The captured one takes its place, or `A captured idea`, and the proposed one goes into a comment |
| The model gave no text, or the ten texts of the day are used up | The card is filed in the inbox, or where the person said, with a body that says so |
| The ops box or Forgejo does not answer, or a limit is reached | The card stays on the board, and ten minutes later the filing goes on with the step that failed |
| The tracker refuses a step for good, such as a comment on an issue that somebody deleted | The card stays on the board with a comment that says what failed; it is not tried again and holds up no other |
| The same words come twice in a day | They are one card, also when it was closed in between: the second capture is archived and points at the closed issue, so reopen that one |

An idea that got its proposed text on the board before the switch stays there.

## The token

`CARDS_TOKEN` belongs to the automation's account, with the scopes `read:repository` and `write:issue`.
The account needs write access to both repositories and must not administer them.
It is another token than `STATUS_FORGEJO_TOKEN`, which only reads.

`cards.py` asks what the token may do before it writes, and writes nothing with one that administers the repository.
Such a token is most likely the owner's, whose comments reach a builder.
This is a guard against a mix-up and not a proof: an owner's token that has no such right in one of the places would pass there.

As `agent`, put these into `~/.config/cards.env` with mode 0600:

| Variable | Value |
| --- | --- |
| `CARDS_FORGEJO_URL` | Address of Forgejo, such as `https://git.example.com`; the links to cards begin with it |
| `CARDS_TOKEN` | The token above |
| `CARDS_HA_CONFIG` | The repository behind `ha-config`, as `owner/name` |
| `CARDS_INBOX` | The repository behind `inbox`, as `owner/name` |
| `CARDS_SEND` | `ssh -F /etc/agent-box/brain.ssh_config -- brain cards` |
| `CARDS_STATE` | Optional, `~/.local/state/cards` by default; `cards.path` watches only the default |

The file is not read by a shell, so a value has no quotes.

## Turn it on

Each step works without the next one, and the order matters: a sender comes after what takes it.

1. On Forgejo, create the private inbox repository with issues, give the automation's account write access to it, and make the token.
2. With `agent_box_cards` still `false`, bring the programs to both boxes with `make baseline TAGS=agent_box APPLY=1`.
   `brain-gate` then knows `cards`, and nothing sends it yet.
3. On the ops box, write `~/.config/cards.env`.
   From here on the brain can use both requests.
   Look at what it would be shown, which writes nothing:

   ```bash
   /usr/local/lib/agent-dispatch/cards.py publish --print
   ```

4. Set `agent_box_cards: true` for the ops box and apply the role there.
   On the brain, `/usr/local/lib/brain/cards_read.py` then shows the list.
5. In `~/.config/agent-dispatch/env` on the ops box, set `CARD_COMMAND` as [above](#what-the-programs-of-the-ops-box-send).
6. Set `agent_box_cards: true` for the brain and apply the role there.
   The next captured idea goes to the tracker.
7. Tell the router about the two requests and the reader in its brief and skills, and that new cards no longer belong on the board.

To go back, undo them from the last to the first.
The role disables no unit, so after step 4 is undone run `systemctl --user disable --now cards.timer cards.path` on the ops box.
What was filed stays in the tracker, and a captured idea that was waiting stays on the board without a proposed text.

## Known rest

- A workflow of either repository that starts on a new issue or a comment would be something that the brain can start.
  Do not add such a trigger without that in mind.
- A diagnosis starts from an alert that comes through the brain, so a captured brain can cause its cards, which count against the limit of the programs and have keys that begin with `diagnose:`.
  `agent-dispatch` bounds them: ten diagnoses a day, one an hour and one card a week for each service.
- A captured brain can file and comment within the limits, in words that look like those of a program.
  It cannot label, and a card starts nothing without the owner's label, so read a card before you label it.
- [What the notes say about a card](board.md#what-the-notes-say-about-a-card) looks at the board only, so a finding in the inbox gets no such comment.
- A card that somebody else changes on Forgejo reaches the brain with the next snapshot, up to two minutes later.
- `cards.py` finds an interrupted filing by its text, so one that somebody rewrote before the next try is filed a second time.

## Tests

`make agent-test` runs `tests/agent/test_cards.py` against a Forgejo on the same machine that keeps issues and comments.
It compares `card new` with the rule of the dispatcher for every text in `HIDDEN`, and makes each step of a capture fail once, before and after its work.
