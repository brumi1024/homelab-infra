# Architecture

How the pieces of this repository fit together, independent of any one deployment.
Operator-specific facts (host names, sites, addresses, audit evidence) are deliberately absent; they belong to the operator's own notes.

## Shape and state

The repository is split along one line.

| | Lives in | Examples |
| --- | --- | --- |
| Shape | git, public | roles, playbooks, `group_vars/` defaults, templates, Makefile, docs |
| State | operator machine, gitignored or external | `ansible/inventory/hosts.yml`, `ansible/known_hosts`, local agent settings, optional operations notes |
| Secrets | 1Password | every credential, referenced by lookup against `homelab_op_vault` |

A fork reuses the roles and playbooks, supplies its own `hosts.yml` and 1Password vault, and overrides reference-deployment defaults in that private inventory.
No deployment state or secret needs to enter a committed file.

## Control plane

```
                 1Password (secrets)
                        |
   operator ── Ansible ─┼──> Docker hosts ──> Komodo Periphery ──┐
                        |                                        | outbound WebSocket
                        └──> Core host ──> Komodo Core + MongoDB <┘
                                              |
                                  resource syncs (git) ──> stacks
```

- **Ansible** is the bootstrap layer: Docker, Komodo Core, Komodo Periphery, host security and reliability baselines.
  It runs from the operator machine over SSH and reaches hosts by name on the management network (a Tailscale tailnet in the reference deployment).
- **Komodo Core** is the single controller: web UI and API on `komodo_port`, MongoDB beside it, bound to localhost and fronted by a reverse proxy.
- **Komodo Periphery** runs on every workload host, including the Core host when it also runs stacks.
  It runs in outbound mode and dials the public Core address, so hosts need no inbound port for Komodo.
- **komodo-op** is the bundled stack that syncs 1Password items into Komodo variables through 1Password Connect, so stacks can reference secrets without Ansible in the loop.
- **Resource syncs** pull stack, procedure, and variable definitions from git repositories; the app stacks themselves live in a separate repository.

## Inventory groups

| Group | Purpose | Playbooks that target it |
| --- | --- | --- |
| `control` | the operator machine, `localhost` | auth, gitops, verify |
| `ssh_access` | hosts whose Tailscale SSH state or break-glass key is explicitly managed | baseline, verify |
| `komodo` | every managed host (`core` and `periphery` combined) | bootstrap (docker), baseline, verify |
| `core` | exactly one Komodo Core host | bootstrap (core), upgrade |
| `periphery` | every Periphery host | bootstrap (periphery), upgrade |
| `proxmox` | optional hypervisors used by read-only checks and as guest-operation targets | baseline, verify, guest |
| `zfs_hosts` | optional Proxmox hosts that own a ZFS data pool | baseline, verify |
| `file_servers` | optional unprivileged LXCs running Samba and Cockpit | baseline, verify |
| `rsync_push` | optional hosts, typically the pool owner from `zfs_hosts`, that push datasets offsite over rsync | baseline, verify |
| `isolated_guests` | optional Proxmox hosts that close guests off from the network at home | baseline, verify |
| `forgejo_runners` | optional isolated guests that run Forgejo Actions jobs | baseline, verify |
| `builders` | optional isolated guests that build changes for the agent box | baseline, verify |
| `web_readers` | optional isolated guests that open web pages for the agent box | baseline, verify |
| `agent_boxes` | optional two halves of an unattended agent, one that reads the outside world and one that holds the credentials | baseline, verify |
| `pve_exec` | optional guests reached through `pct exec` on their Proxmox host instead of SSH, so a Tailscale-only guest can be verified from itself; needs `paramiko` and any SSH key on the controller, because Tailscale SSH authorizes the node rather than the key | verify, and any play that targets the host |

Group defaults live in `group_vars/`; per-host overrides go in `hosts.yml`.

## Roles and playbooks

Fifteen roles, each one concern: `docker` (Docker Engine and daemon options), `komodo_core` (the Core compose stack and its config), `komodo_api` (the single Komodo API call mechanism every other role uses), `komodo_auth` (admin login, service user, API key), `komodo_gitops` (resource syncs and the komodo-op stack), `host_baseline` (SSH access, security, firewall, reliability, DNS, and their read-only verification), `proxmox_guest` (recurring LXC create, snapshot, and resize operations), `zfs_host` (ARC sizing, sanoid snapshot/prune, and pool property checks on Proxmox hosts that own a ZFS data pool), `file_server` (Samba shares and Cockpit on a file-serving LXC), `rsync_push` (rsync push jobs, timers, and failure notification, run by the host that owns the data rather than the container serving it), `isolated_guest` (Proxmox firewall rules that leave a container the internet and nothing at home), `forgejo_runner` (a Forgejo Actions runner and its watchdog inside such a container), `builder` (the unattended build jobs inside another), `web_reader` (the program that opens web pages inside a third), and `agent_box` (the system layer of the two agent boxes and the gates between them).

Five playbooks compose them.
The infrastructure reconciliation playbooks are designed to be idempotent and safe to re-run through their mutation gate.
The guest playbook is an imperative operation and must be reviewed for its exact action and target every time.

| Playbook | Effect | Mutates by default |
| --- | --- | --- |
| `bootstrap.yml` | Docker on `komodo`, Core on `core`, auth on `localhost`, Core again to pick up the new API key, Periphery on `periphery`, GitOps on `localhost` | yes, `APPLY=1` required |
| `baseline.yml` | applies `host_baseline` on `komodo`, applies only SSH access tasks to other `ssh_access` hosts, applies `zfs_host` on `zfs_hosts`, applies `file_server` on `file_servers`, applies `rsync_push` on `rsync_push`, applies `isolated_guest` on `isolated_guests`, applies `forgejo_runner` on `forgejo_runners`, applies `builder` on `builders`, applies `web_reader` on `web_readers`, applies `agent_box` on `agent_boxes`, and verifies Proxmox | yes, `APPLY=1` required |
| `verify.yml` | every read-only check, including explicitly managed SSH access | no |
| `upgrade.yml` | Core with a fresh image pull, then Periphery tracking `komodo_periphery_version` | yes, `APPLY=1` required |
| `guest.yml` | create or snapshot an LXC through the Proxmox API, or resize its rootfs through `pct` over SSH | yes, `APPLY=1` required |

## Secrets flow

1. The operator creates the items in `docs/1password.md` in one vault.
2. Ansible reads them at run time with `community.general.onepassword` lookups; nothing is written to disk on the operator machine.
3. Rendered files on hosts (`compose.env`, `core.config.toml`) contain the values, protected by file mode and the host firewall.
4. `komodo_auth` writes the API key it creates back into the same vault, so later runs and `komodo_gitops` read one source.

## Storage

`zfs_host` covers the Proxmox side of a ZFS data pool: ARC sizing through `/etc/modprobe.d` and the live kernel parameter, sanoid for policy-driven snapshot and prune, and a couple of pool properties (`compatibility`, `cachefile`).
Sanoid ships as a Debian package, but this repository builds it from a pinned upstream git tag instead, because the package can lag or go unmaintained on a given release; `zfs_host_sanoid_version` is the one place that pin lives.
Snapshot retention per dataset is declared in inventory (`zfs_host_sanoid_datasets`), templated into `sanoid.conf`, and enforced by `sanoid.timer` rather than cron.
Sanoid is the only snapshot tool: the role purges Debian's `zfs-auto-snapshot`, which would otherwise snapshot every dataset on its own schedule and override sanoid's per-dataset exclusions, and `verify` fails while the package or any `@zfs-auto-snap_` snapshot remains.
Pool import and export stay a supervised, live step outside this role: `zfs_host` only reconciles properties on pools that are already imported, and it never runs `zpool upgrade`, since that is a one-way change with no supported rollback.

## Design choices worth knowing

- **Names over addresses.** `ansible_host` is a resolvable name.
  On a tailnet an address is only reachable while `tailscaled` runs, which is exactly when MagicDNS also works, so a literal address survives no outage that the name does not.
- **Two SSH lanes.** Tailscale SSH is the explicitly enabled normal path; its hosts have no root authorized keys unless selected for tier-0 recovery, in which case the exclusive break-glass public key has its private half in 1Password.
  The `ssh_access` group scopes those tasks without applying the rest of the host baseline to hypervisors or dedicated agent hosts.
- **Outbound Periphery.** Hosts behind NAT or on other sites need no exposed port; only Core needs a public endpoint.
- **Core bound to localhost.** TLS, authentication, and rate limiting are the reverse proxy's job.
- **Version coupling.** `komodo_periphery_version: "core"` follows the version Core reports, so a Core bump plus `make upgrade` keeps the fleet aligned.
- **Compose project name.** Stacks are named by `komodo_compose_project_name`, so manual `docker compose` calls need `-p` and `--env-file compose.env` to find them.

## Tailnet-only ports

Docker publishes a port on every address of the host and forwards it before the `INPUT` chain, so a published port answers the whole local network.
`homelab_tailnet_only_ports` closes the listed ports to everything but the tailnet interface, the host itself and the `sources` of each entry.

- **The published port is what counts.** The rules sit in an nftables table of their own, in `prerouting` ahead of Docker's DNAT, so an entry names the port on the host and not the one in the container.
- **IPv6 is covered.** Without an IPv6 container network, `docker-proxy` accepts IPv6 connections itself, and those never pass `DOCKER-USER`.
- **Containers are outside.** A container that calls the host's address or name on a listed port is refused like any other machine.
  A container that needs the service joins a Docker network with it and calls it by container name and container port; `docker_networks` creates such a network for stacks that do not share a compose file.
- **The way around is closed.** A machine on the local network can route a packet to a container's own address, past the published port.
  Docker 28 and newer drop that by default, but a daemon or network option lifts it, so the table drops it for every container on the host.
  It knows Docker's bridges as `docker0` and `br-*`, and `verify` fails when a network names its bridge otherwise.
- **The table only drops.** It opens nothing that another firewall closes, and the Docker proxy rules in `DOCKER-USER` keep working beside it.
- **It is there before Docker.** The unit loads ahead of the network and `docker.service`, a Docker restart does not touch the table, and an invalid list never replaces a loaded one.
  If loading fails at boot the ports are open, the unit is failed, and `verify` reports both.
- **A source is an address, not a proof.** Another machine on the network can take it, so keep a login on what `sources` opens.

`make baseline TAGS=tailnet_ports` applies it alone.
`make verify TAGS=tailnet_ports` compares the loaded table with the inventory and, with `homelab_tailnet_only_probe_host` set, tries every TCP port from that host over the local network.
Emptying the list removes the table at the next apply.

## File serving

`file_server` targets an unprivileged Debian LXC that replaces a general-purpose NAS VM's SMB shares.
The operator creates the container out of band with the community-scripts Cockpit LXC installer, which installs Cockpit and the 45Drives `cockpit-file-sharing`, `cockpit-navigator`, and `cockpit-identities` plugins; the role is idempotent on top of that installer rather than replacing it.
Proxmox bind-mounts ZFS datasets into the container; the role manages Samba and Unix accounts, not the mounts themselves.

- **Shares are declarative.** `file_server_shares` renders one `smb.conf` stanza per entry, with macOS-friendly `vfs objects = catia fruit streams_xattr` globally and per-share Time Machine or shadow-copy options layered on top.
- **Shadow copies read ZFS snapshots directly.** Snapshots come from sanoid on the Proxmox host and surface inside the bind mount under `.zfs/snapshot` when the dataset has `snapdir=visible`; `vfs_shadow_copy2`'s `shadow:format`, `shadow:snapprefix`, and `shadow:delimiter` are tuned to sanoid's `autosnap_<timestamp>_<period>` naming, since the module only needs a matching prefix and ignores the trailing period suffix.
- **Users get fixed uids.** `file_server_users` creates Unix accounts at the uids the ZFS datasets already expect, so a Proxmox `lxc.idmap` mapping those uids straight through gives the container real ownership without touching the host's own uid range.

## Offsite rsync pushes

`rsync_push` runs on the host that owns the ZFS pool, not on the unprivileged `file_server` container: a workload writing as root leaves root-owned, mode 0700 files that an unprivileged container cannot read, so the push has to happen where the read permission already exists.

- **Rsync jobs are systemd timers, not cron.** Each `rsync_push_jobs` entry gets its own oneshot service, timer, and wrapper script under `/usr/local/sbin`; the wrapper pings an optional Uptime Kuma push monitor on success and exits non-zero on failure so `systemctl --failed` and `verify.yml` both see it.
- **One SSH identity for every push.** All rsync jobs share `/root/.ssh/id_rsync`, sourced from 1Password, with target host keys pinned in `/root/.ssh/known_hosts` from inventory rather than accepted on first connect.

## Unread code

Whatever has not been reviewed runs where it can reach neither a credential nor the network at home: the edits and dependencies of an unattended build, and every pull request in CI.

- **The boundary is the hypervisor's.** `isolated_guest` writes the rules on the Proxmox host, so nothing inside the container, root included, can change them.
- **The credential stays outside the build.** The `builder` role gives the model credentials to a local proxy, and the agent box makes the commit and the pull request from a patch it has checked.
- **What reads strangers' text holds no credential.** The chat router runs on a machine of its own and reaches the one with the credentials through a fixed command only; see [agent-boxes.md](agent-boxes.md).
- **A web page is opened by a machine that has nothing.** The `web_reader` role checks every address before it connects and hands back plain text; see [web-reader.md](web-reader.md).
- **Trust sits in the repository.** Protected branches, CI and a person's review decide what ships, not the agent that wrote it.

## Operator guides

- [1Password setup](1password.md) defines the vault, required items, and conditional items.
- [Komodo API wrapper](komodo-cli.md) documents authenticated reads and explicitly authorized mutations.
- [Proxmox guest operations](guests.md) documents the create, snapshot, and resize contracts.
- [Scheduled maintenance](maintenance.md) documents local runs, timer installation, backends, and every `MAINT_*` variable.
- [agent-dispatch](agent-dispatch.md) documents the wrapper a chat router uses to run headless Claude Code workers.
- [Agent boxes](agent-boxes.md) documents the two machines behind an unattended agent, the gates between them, and how to set them up.
- [The board on the phone](board.md) documents the web app on the brain that starts, shows and reviews builds.
- [Builds from issues](card-dispatch.md) documents when a label of the owner starts a build, and the dry run that shows it.
- [Cards as issues](cards.md) documents how cards get into the tracker, what the brain sees of them, and how to turn that on.
- [Forgejo runner](forgejo-runner.md) documents the isolated CI runner, what a job can still reach, and its watchdog.
- [Builder](builder.md) documents the isolated container that builds changes, and what is checked before one becomes a pull request.
- [Web reader](web-reader.md) documents the isolated container that opens web pages, and what it refuses.
