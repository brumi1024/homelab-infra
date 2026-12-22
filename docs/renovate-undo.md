# Renovate undo

`scripts/undo/renovate_undo.py` watches `main` of the application stack repository for merged Renovate patch updates.
When the Komodo deploy of one fails, it restores the previous version in Git, runs a full deploy, checks that the container is healthy, and reports the result over ntfy.
It is the safety net that has to run before Renovate may merge patch updates by itself.

## What qualifies

The script acts only when all of these hold.

- The commit is the merge of a pull request opened by `renovate[bot]` from a `renovate/` branch of the same repository.
- The commit changes one file, the only Compose file of a stack listed in `undo-stacks.toml` in the stack repository.
- The only change is one `image:` line, with the same image, major and minor version and a higher patch version.
- Komodo's newest deploy that includes the commit failed, and the only failed step is `Compose Up`.
- The Compose file on `main` is still the one from that commit.
- The version before the commit is exactly what Komodo last deployed successfully.

Any other change, including every change by a person, is ignored, and Komodo's own `ProcedureFailed` alert is all there is.
A qualifying update that failed but cannot be undone safely is reported, for example when the image could not be pulled and the old container still runs.

A stack belongs on the list only if its deploy fails when the application is unhealthy, so the validator in the stack repository requires `--wait` and a health check for each listed stack.

## What it does

1. Push a branch `undo/<stack>-<commit>` that puts the Compose file back, open a pull request, wait for the `validate` check, and merge it.
2. Run `DeployStack`.
   `DeployStackIfChanged` is not enough, because it compares with the last successful deploy, finds the restored version equal, and leaves the broken container running.
3. Check that Komodo recorded the restored file as deployed and that the container is running, healthy and on the previous image.
4. Send one ntfy message: undone, undo failed, or not undone with the reason.

Each commit is handled once.
A failed undo is final and is never repeated; an undo that was interrupted resumes from its pull request, up to 15 times.
Renovate does not merge the same version again: it reopens the update as a pull request with automerge disabled, because a pull request with the same branch and title was merged before.
Close that pull request to skip the version, or merge it by hand to try again.

The undo restores the image, not the data.
An update that migrates its database so that the older version cannot read it ends as a failed undo.

## Where it runs

It runs on the agent box, which already holds a Komodo API key, a GitHub token and an ntfy token.
Nothing reaches the box from outside: it polls GitHub, and asks Komodo only after a qualifying merge.
Komodo credentials are read from 1Password once per run, because every `op read` counts against a daily limit.

The GitHub token needs read and write access to contents and pull requests of the stack repository.

## Running it

Without `--apply` it reports what it would do and changes nothing outside its state directory, `~/.local/state/renovate-undo`.

```bash
scripts/undo/renovate_undo.py
```

As the user that holds the credentials, create `~/.config/systemd/user/renovate-undo.service`:

```ini
[Unit]
Description=Undo failed Renovate patch updates
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=%h/.config/agent-dispatch/env
EnvironmentFile=%h/.config/agent-hub/ntfy.env
EnvironmentFile=-%h/.config/renovate-undo.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/projects/homelab-infra/scripts/undo/renovate_undo.py --apply
ExecStartPost=-/usr/bin/curl -fsS -m 10 --retry 2 -o /dev/null ${UNDO_HEARTBEAT_URL}
TimeoutStartSec=2h
```

And `~/.config/systemd/user/renovate-undo.timer`:

```ini
[Unit]
Description=Watch merged Renovate patch updates

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
```

Then enable it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now renovate-undo.timer
```

After 15 failed runs in a row it sends one ntfy message.
A stopped box or timer sends nothing, so an outside monitor has to notice the missing runs.
Each successful run calls `UNDO_HEARTBEAT_URL` from `~/.config/renovate-undo.env` (mode 0600), for example the address of an Uptime Kuma push monitor.
Give that monitor an interval of an hour, because one run can wait that long for a slow deploy.
Turn Renovate's automerge off while the timer is off.

`make undo-test` runs the tests, which use real Git repositories and fake GitHub and Komodo.
