# The board on the phone

`scripts/agent/board/` is a small web app for the one person who runs the [agent boxes](agent-boxes.md): capture an idea, start a build, watch it, read its review and answer the builder.
It runs on the brain as `hermes`, is one Python file without packages, and has no build step.
Hermes's own board stays as it is, and everything works without this app.

## What it does and does not hold

- It holds no login: it passes the browser's Hermes cookie on to Hermes, and hands a renewed cookie back.
  Hermes confirms the cookie for every API route, and a confirmation counts for at most 30 seconds.
- Start, Resume and "Send CI failure back" are changes that Hermes makes through its own API, so its events show that a person moved the card, which is what [`board_dispatch.py`](agent-dispatch.md#builds-from-the-board) looks for.
- What a build wrote reaches the page as text: known fields only, without control or reordering signs, cut to a length, and never parsed as HTML.
- An address of a pull request, a CI run or a picture that lies outside `BOARD_LINK_PREFIXES` is dropped.
- The service worker keeps the app's own files on the phone, and no card, log or answer.

## Routes

The server accepts each with and without `/board` in front, because a proxy may take the prefix off.

| Route | Needs | Does |
| --- | --- | --- |
| `GET /board/` and its assets | nothing | The app without data |
| `GET /board/api/state` | login | The cards, joined with the last status of the ops box |
| `GET /board/api/jobs/<job>/log` | login | `ops-dispatch --log`, at most once in three seconds for all viewers |
| `POST /board/api/cards/<id>/start` | login | Moves a card for the builder with a `Repo:` line to Ready |
| `POST /board/api/cards/<id>/resume` | login | Adds `{"text"}` as a comment and moves the card to Ready |
| `POST /board/api/cards/<id>/retry-ci` | login | Adds the CI excerpt of the status as a comment and moves the card to Ready |
| `POST /board/api/cards/<id>/use-text` | login | Replaces title and body of a captured card with the proposed text and the chosen repository; the card stays in Triage |
| `POST /board/api/jobs/<job>/stop` | login | `ops-dispatch --stop` |
| `POST /board/api/capture` | login | Makes a card in Triage from `{"text", "repo"}` |
| `POST /board/api/capture-token` | login | Makes a new capture token, shows it once and ends the old one |
| `POST /board/inbox` | capture token | Makes a card in Triage from `{"text", "url"}`, at most 8 KiB and 20 an hour |

Every write except the inbox also needs the app's own `Origin` and the header `X-Board: 1`.
The inbox takes no cookie, ignores every other field, and rewrites the word `Repo:` in the text, so what it takes in can neither start nor name a repository.
Such a card is for a person until "Use this text" gives it a repository.

## Set it up

1. As `hermes`, write `~/.config/board.env`:

   ```
   BOARD_PUBLIC_URL=https://brain.example.ts.net/board
   BOARD_LINK_PREFIXES=https://github.com/owner/ https://git.example/owner/ https://ops.example.ts.net/pictures/
   BOARD_PREVIEWS_ORIGIN=https://ops.example.ts.net
   BOARD_STATUS_FILE=/srv/agent-hub/status/status.json
   ```

2. Set `agent_box_board: true` for the brain and apply the `agent_box` role, which installs the app in `/usr/local/lib/board/`, starts `board.service`, and closes its port to every other user.
3. Publish it as root beside Hermes, on the same name, because the browser sends the cookie to that name only:

   ```
   tailscale serve --bg --set-path /board http://127.0.0.1:8650
   ```

4. On the phone, open the address in Safari, sign in, and use Share, then Add to Home Screen.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BOARD_PUBLIC_URL` | none, required | The address in the browser; its origin is the only one that may write |
| `BOARD_PORT` | `8650` | The port on `127.0.0.1` |
| `BOARD_HERMES_URL` | `http://127.0.0.1:9119` | Hermes's web page and API |
| `BOARD_LINK_PREFIXES` | none, so no link shows | Addresses with a space between them; each counts as a folder |
| `BOARD_PREVIEWS_ORIGIN` | none | Where pictures may come from; their folder has to be in the prefixes as well |
| `BOARD_STATUS_FILE` | none | The status that `brain-gate` writes; without it, only the cards show |
| `BOARD_STATE` | `~/.local/state/board` | The hash of the capture token and the count of captures |
| `BOARD_REPOS` | none | Repositories to offer for a card, with a space between them |
| `BOARD_REPOS_FILE` | `/etc/agent-box/mirror-repos` | Where they come from without `BOARD_REPOS`; `agentic-notes` is left out, because no build changes it |
| `BOARD_OPS_DISPATCH` | `/usr/local/bin/ops-dispatch` | Reads logs and stops builds |
| `BOARD_CARD` | `/usr/local/bin/board-card` | Makes the cards of the inbox |
| `BOARD_WAKE` | `systemctl --user start --no-block board-dispatch.service` | Runs after a start |

The last three are commands in words, run without a shell.

`BOARD_PUBLIC_URL` also takes the place of `@BOARD_URL@` in the briefs of the router, and as `BOARD_URL` in `~/.config/agent-hub/ntfy.env` on the ops box it puts a link to the card into each push.

## What the ops box tells

`scripts/agent/estate_status.py` on the ops box sends one JSON object to `brain-gate`, every two minutes, at once when a job starts, and every 12 seconds while a build runs.
It starts no model, and leaves what is known as it was when GitHub, Forgejo, a host or Komodo does not answer.

- **Builds:** the progress of the running ones and of those that ended within a day, the slots in use, and the expiry of the Claude login that `claude-login-check` noted.
- **Pull requests:** for each one that a build opened, its state, its checks with the end of a failed log, the review, and whether the change is deployed.
  It asks every two minutes while one is open and every 15 otherwise, only where the checkout of that repository comes from, and only about pull requests that its own account opened.
  A change to `ha-config` is deployed when `hactl status` names it on every host, one to `komodo-app-stacks` when Komodo runs its commit in each stack that it touches, and the other repositories deploy nothing by themselves.
- **Spending:** the list price of the jobs of 30 days, and the share of their input that came from the cache.
  The page adds what the chat router used, which it asks Hermes for with the reader's own login every ten minutes.

A card that was started and still waits in Ready says why: its repository is busy with another build, or else all build slots are taken.
Builds count when their card is being built or this status names them; when the status is older than five minutes, only the cards count.
With neither reason, as after the daily cap, the card shows none.

A card without a running build shows its last one for a day after the end, with the log that was kept, which is read once.

`board-dispatch` reads the same file: a card in Review whose pull request is merged and deployed moves to Done.
A pull request that was closed without a merge leaves its card in Review with a comment.

As `agent`, put these into `~/.config/estate-status.env` with mode 0600:

| Variable | Meaning |
| --- | --- |
| `STATUS_SEND` | The command that takes the status, `ssh -F /etc/agent-box/brain.ssh_config -- brain status` |
| `STATUS_FORGEJO_TOKEN` | A token that can read repositories and issues; without it, only GitHub is asked |
| `STATUS_FORGEJO_USER` | The account whose pull requests count |
| `STATUS_FORGEJO_REPOS` | Repositories, as `owner/name`, whose issues opened by a workflow become a card; the two places of the [tracker](cards.md#what-the-programs-of-the-ops-box-send) are left out once cards go there |

With `CARD_COMMAND` in the environment, four sources put a card for a person into Triage, once for each fault or week: a failing maintenance check, open Renovate pull requests, a login that is about to expire, and an issue that a workflow opened.
None of them has a `Repo:` line, so none can be built as it is.
With [another `CARD_COMMAND`](cards.md#what-the-programs-of-the-ops-box-send) they go to the inbox of the tracker instead.

## What a merge would change

`scripts/agent/infra_preview.py` on the ops box watches `main` of this repository.
After a merge it makes the dry run of `make baseline` for what changed, and the page Infra shows the difference with the command that applies it.
It never applies anything itself: its only command is `make baseline … APPLY=0`, and `make` gets an environment in which nothing else can be set.
A dry run by hand would run the same code, and nothing that is not merged is ever checked out.

`scripts/agent/preview-map.json` says what a changed file needs; the first rule with a fitting pattern counts, and `*` also stands for folders.

| Rule | What happens |
| --- | --- |
| `runs` with `tags` and `limit` | One dry run for each, with the groups of the inventory that the role is for |
| `runs` that is empty | Nothing, because the file reaches no host by a baseline |
| `by_hand` | A notice with the command of `bootstrap`, `upgrade` or `guest`, or `make setup` for new roles and collections; nothing runs |
| No rule fits | A dry run of the whole baseline |

- The first pass only notes where `main` is.
- Several merges that need the same dry run share one, and dry runs follow each other.
- An entry stays until a later dry run of the same tags and hosts finds no difference, so one that was applied by hand goes away by itself.
  To find that out, the dry run is repeated every 20 minutes for the first three hours and every six hours after that; one that failed is repeated every six hours.
- A notice for doing something by hand goes away after 14 days.
- At most 24 dry runs start within a day, and the last quarter of them is kept for merges.
- Each line of the difference is cleaned like the progress of a build, private keys and values behind names such as `password` are taken out, and an entry has at most 32 KiB.
- When the state file is damaged, the next pass looks at everything once.

### Set the dry runs up

As `agent`, make a clone that nothing else uses, because each run throws away local changes in it, and link what is not in Git:

```bash
git clone https://github.com/owner/homelab-infra.git ~/infra-preview/homelab-infra
cd ~/infra-preview/homelab-infra
git checkout --detach
ln -s ~/projects/homelab-infra/.venv .venv
ln -s ~/projects/homelab-infra/ansible/inventory/hosts.yml ansible/inventory/hosts.yml
ln -s ~/projects/homelab-infra/ansible/known_hosts ansible/known_hosts
```

It refuses a folder with a branch checked out, a worktree, and a clone with files that Git neither has nor ignores.
The unit reads the 1Password token from `~/.config/agent-dispatch/env`, and the private patterns come from the [settings of the builder](builder.md).
Settings of its own go into the optional `~/.config/infra-preview.env` with mode 0600:

| Variable | Default | Meaning |
| --- | --- | --- |
| `INFRA_PREVIEW_CHECKOUT` | `~/infra-preview/homelab-infra` | The clone |
| `INFRA_PREVIEW_STATE` | `~/.local/state/infra-preview` | The state; the board reads `entries.json` in the default place only |
| `INFRA_PREVIEW_NTFY_FILE` | none, so no push | A file with `NTFY_URL` and `NTFY_TOKEN`, such as `~/.config/agent-hub/ntfy.env`, for a push about each new entry and after 12 failed passes |
| `INFRA_PREVIEW_MINUTES` | `25` | How long one dry run may take, at most 60 |
| `INFRA_PREVIEW_RUNS` | `24` | Dry runs within a day |
| `INFRA_PREVIEW_HOURS` | `6` | Hours between two looks at an open entry |

Then set `agent_box_infra_preview: true` for the ops box and apply the `agent_box` role, which starts `infra-preview.timer`.

To hold the dry runs for a while, run `touch ~/.local/state/infra-preview/pause`; one that is running goes on.
Without that file, the next pass takes in everything that was merged meanwhile.
To switch them off, set the variable to `false`, run `systemctl --user disable --now infra-preview.timer`, and remove the two units, the clone and the state folder.

## Capture from other apps

Create a token under Capture and put it into a Shortcut that takes text and links from the share sheet:

- Get Contents of URL, method POST, address `https://brain.example.ts.net/board/inbox`.
- A header `Authorization` with the value `Bearer <token>`.
- A JSON body with `text`, `url` or both.

## A text for a captured idea

Within two minutes a captured card gets a comment with a proposed title, repository and body, written by [`board outline`](agent-dispatch.md#a-text-for-a-captured-idea).
The page shows it with a choice of the repository, and only "Use this text" puts it on the card, above the words as they were captured.
The build still needs its own tap on Start Build.
`agent_box_board` turns it on, one card a pass and ten a day.

With `agent_box_cards` the idea [goes to the tracker](cards.md#where-a-captured-idea-goes) with that text, and its card on the board is archived.

## What the notes say about a card

With `agent_box_enrichment`, `board-triage` on the brain looks at Triage every ten minutes and writes on a card without a `Repo:` line what the notes already say about it: whether it happened before, and what fixed it then.

- It searches the notes in QMD itself, by the names, the errors and the title on the card, leaves out `Reports/` and `Archive/`, and takes the few lines around the words out of at most five notes.
- It then asks Haiku once, without any tool, with the key in `~/.hermes/.env`; when the search finds nothing, it asks nobody.
- A card has its turn once, at most three in a run and twenty in a day, and both are written down before the question, so a failed one is not repeated.
  A card that fails before that is tried again after all others, and a run looks at six cards at most.
- Captured ideas and the weekly Renovate card are left out.
- The card and the notes are data to the model, and its answer is data to the board: at most 1200 characters, without an address and without a `Repo:` line, below a first line that says who wrote it.
- The script only lists, shows and comments; it cannot move, change or start a card, and a build never gets its comments.

To turn it off, set the flag to `false`, apply, and run `systemctl --user disable --now board-triage.timer` as `hermes`.
What it has done is in `~/.local/state/board-triage`.

## The morning's briefing

With `agent_box_briefing` on both boxes, the phone gets one push in the morning when something waits, and none when nothing does.

1. At 08:00 `briefing` on the brain looks at the status of the ops box, the cards that are blocked, in review or handed back, and the skills that wait for approval.
   Once the ops box sends the [open cards of the tracker](cards.md#what-the-brain-sees), it looks at those as well.
   Code decides whether that is worth a push: a status older than five minutes, a login that ends within seven days, changes that are merged and not applied, red checks, or a card or skill that waits.
2. It asks Sonnet once a day to word it, from counts, states and card titles only; when that fails, the plain list goes out.
   The last nightly report is named with its day and result, and is never a reason by itself.
3. At 08:10 `briefing-push` on the ops box fetches the text through `brain-gate`, because the brain has no way to the phone.
   It refuses one that is older than two hours or malformed, takes every address out of the text, and builds the links from `BOARD_URL` and the checked card ids.
   It then pushes with the settings in `~/.config/agent-hub/ntfy.env`, at most once a day, and never again after a push that failed.

Both times are in `agent_box_briefing_zone`, which is UTC unless the inventory sets it for both boxes.
Both timers skip a morning on which their box was off.
`BRIEFING_COMMAND` in the environment of `briefing-push.service` replaces the command that fetches it, `ssh -F /etc/agent-box/brain.ssh_config -- brain briefing`.
When the fetch fails, its journal says so and the unit is failed.
To turn it off, set the flag to `false`, apply, and run `systemctl --user disable --now briefing.timer` as `hermes` and `systemctl --user disable --now briefing-push.timer` as `agent`.

## Tests

`make agent-test` runs `tests/agent/test_board_server.py`, which sends requests through the real server to a fake Hermes, and `tests/agent/test_estate_status.py`, which gives the ops box fake answers of GitHub, Forgejo, `hactl` and Komodo.
`tests/agent/test_infra_preview.py` makes dry runs with real Git repositories and a fake `make`, and checks that every role and folder of scripts has a rule in the map.
`tests/agent/test_board_triage.py`, `test_briefing.py` and `test_briefing_push.py` use a fake Hermes that knows three verbs, a fake model that obeys a hostile card, and a fake push service.
To see the app with made-up cards, run `python3 tests/agent/board_demo.py 8651` and sign in with any password.
`tests/agent/board_shots.js` drives that in a browser with Playwright and saves a picture of each view in both themes; it is not part of the suite.
After a change to `icons/make.py`, run it and commit the icons.
