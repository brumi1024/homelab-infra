# Shipping logs

A host can send its journal to a [VictoriaLogs](https://docs.victoriametrics.com/victorialogs/) server, and Docker can write what containers print into that journal.
Both are off by default and are switched on per host in the inventory:

| Variable | Effect | Applied by |
| --- | --- | --- |
| `homelab_log_shipping_url: http://logs:9428` | `systemd-journal-upload` sends the journal there | `make baseline TAGS=log_shipping APPLY=1` |
| `homelab_docker_log_driver: journald` | New containers log to the journal | `make bootstrap TAGS=docker APPLY=1`, which restarts Docker |

Nothing here reads the Docker socket, because whoever can read it also sees every container's environment.
The uploader runs without root, as a user that can read the journal and nothing else.

Turn the first one on and look at what arrives before the second.
`make verify TAGS=log_shipping` asks VictoriaLogs for a line of the last hour from each host.
An emptied URL stops and disables the upload.

## What the upload does

- It starts at the newest line, so nothing that the host logged before is sent, and the same holds when it is switched on again after it was off.
- It saves its position after each accepted request, so an interruption can repeat a line or a batch and loses none that the journal still holds.
- While VictoriaLogs is away it is restarted with growing pauses of at most a minute.
  Lines are lost only when the journal rotates before the server is back.

## What changing the log driver does

- Docker reads its default only at its start, and that restart stops every container on the host for a moment.
- An existing container keeps its old driver until it is recreated; a restart or a deploy that changes nothing does not do that.
  `docker ps -aq | xargs docker inspect --format '{{.Name}} {{.HostConfig.LogConfig.Type}}'` shows where each one stands.
- `docker logs` goes on working with both drivers, but a recreated container starts without its earlier lines, which stay in the journal.
- All containers share the journal's size limit (`SystemMaxUse`, by default a tenth of the file system and at most 4 GB) and one rate limit for `docker.service` (`RateLimitBurst`, 10000 lines in 30 seconds or more on a large disk).
  One noisy container shortens the history of the host and can cost others lines.
- Where rsyslog runs, it also writes every container line to `/var/log/syslog`.

## Who can read it

VictoriaLogs has no login, so whoever reaches its port can read every line and add false ones.
Admit only the tailnet, with `homelab_tailnet_only_ports`, and only those devices in it that need the logs.
The upload uses plain HTTP, so send it over the tailnet and not over another network.

Whatever a service logs is stored: request lines with their addresses and parameters, user names, and the commands run with `sudo`.
Start VictoriaLogs with `-journald.ignoreFields=_CMDLINE,COREDUMP_*`, because command lines and the environment in a core dump can hold credentials.
