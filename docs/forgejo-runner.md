# Forgejo runner

A Forgejo Actions runner executes every pull request before anybody has read it.
The `forgejo_runner` role runs one in a container of its own that is closed off from the network at home, and keeps the container engine out of the jobs.

## What keeps it closed

- **Network.** `isolated_guest` leaves the container the internet and its resolvers, so the runner reaches Forgejo by its public name like any other client.
  The jobs leave through the same interface, and the Proxmox host enforces the rules.
- **No engine for a job.** `docker_host: "-"` makes the runner use Podman without handing its socket to the jobs.
  Container jobs, `services`, `uses: docker://` and the cache still work, because the runner starts those itself.
  A step that calls `docker` or `podman` does not.
- **No way in.** The role masks SSH, and `pct exec` from the Proxmox host is the only entrance.
- **Secrets for root alone.** The token, the configuration with the runner's identity and the address of the push monitor are files with mode `0600`.

## What stays open

- **The kernel is shared.** The engine is rootful, so root in a job is root of the container behind one more wall: namespaces, seccomp and dropped capabilities.
  A flaw in the kernel or in `crun` gives a job the runner and its token, and with the token a job can report any check as green.
  It would still be an unprivileged user on the Proxmox host, and still have no way into the network at home.
- **The cache port is within reach.** A job talks to the runner's cache on the container's own address.
  The runner gives each job an address of its own there and keeps what a pull request writes to that pull request.
- **A pull request brings its own workflow.** It can rewrite the check that judges it, so a green check does not replace reading the change under `.forgejo/`.
- **The resolvers answer.** A job can look up names at home and send data out through DNS, as it can through the internet.

Rootless Podman would add a wall against the first point, and needs a wider range of user ids for the container on the Proxmox host.
An ephemeral runner, registered anew for each job, would make a stolen token worthless after one job, and needs a credential elsewhere that may register runners.

## Set it up

1. Create an unprivileged Debian container with nesting and a static address, as in [guests.md](guests.md#create), and no Tailscale.
2. Close it off with `isolated_guest`, as in [guests.md](guests.md#close-a-guest-off).
3. Register the runner on the Forgejo server with `forgejo forgejo-cli actions register`, and store its UUID and token as in [1password.md](1password.md#forgejo-or-forgejo_runner_op_item).
4. Add the container to the `forgejo_runners` group as in `hosts.example.yml`, then apply and check it:

   ```bash
   make baseline TAGS=forgejo_runner
   make baseline TAGS=forgejo_runner APPLY=1
   make verify TAGS=isolated_guest,forgejo_runner
   ```

A change to the runner, its configuration or its unit restarts it, and a restart cancels the running job.
The dry run names the files that hold a secret and never shows their content.

## Watchdog

Every five minutes `forgejo-runner-watchdog` checks the following, and then pings an Uptime Kuma push monitor.

- The runner's unit is active.
- `podman system check --quick` finds the storage sound, and `podman ps` answers.
- No container is older than `forgejo_runner_job_alert_minutes`.
- Forgejo has answered the runner within the last two minutes.

When one of these fails it sends nothing, and the monitor raises the alert once it has missed the pings.
It repairs nothing; `journalctl -u forgejo-runner-watchdog` has the reason.
Give the monitor an interval of 15 minutes, so that one missed ping stays quiet.

Name the monitor's token in `forgejo_runner_push_item` and its address in `forgejo_runner_push_url`.

## Tests

`make forgejo-runner-test` (also run by `make maint-test` and so by CI) checks the rendered configuration and gives the watchdog healthy and broken runners from fakes.
