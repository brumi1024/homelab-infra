# Web reader

A [`web research`](agent-dispatch.md#web-research) job reads pages that anybody can write, at addresses that a page or a question may have chosen.
A container of its own opens them, which holds no credential and reaches nothing at home, so no page is opened on the ops box.
Without a reader the job works as before, with web search at Anthropic and a fixed list of sites.

## How a page travels

1. The worker has two tools of `web_read.py`, an MCP server on the ops box, and no others.
2. `search` sends the words as one `GET` to the SearXNG address in the configuration, and returns up to ten results with title, address and snippet.
3. `read_page` runs `/usr/local/bin/page-read` in the container, over SSH to the Proxmox host and then `pct exec`, with the address on standard input.
4. `page-read` checks that nothing at home answers the container, then starts `page_read.py` in a sandbox.
5. The answer is one JSON object, `{"url", "final_url", "title", "text", "truncated", "content_type", "status"}` or `{"error"}`, which `web_read.py` checks, cleans and cuts again before the worker sees it.

## What keeps it closed

- **Network.** The `isolated_guest` role writes the rules on the Proxmox host, as for the [builder](builder.md#what-keeps-it-closed): the internet and the resolvers, no private or tailnet address, no IPv6.
- **A check before every page.** `check-isolation` tries the addresses in `web_reader_must_not_reach`; when one answers, or the internet does not, nothing is read.
- **Addresses.** Only `http` and `https` on ports 80 and 443, without a user name or password.
  `page_read.py` resolves the name once, refuses it when any of its addresses is not public, and connects to the address it has checked.
  It accepts an IPv4 address in its plain form alone, and never connects over IPv6.
  Each redirect goes through all of this again, and there are at most five.
  A name that does not exist and one that leads home get the same answer, so that nobody can list the names at home.
- **Certificates.** `https` needs a certificate that is valid for the name.
- **Limits.** 2 MB after unpacking, 20 seconds from start to end, 40,000 characters of text, and 25 pages for a job.
  A longer page is cut, and `truncated` says so.
- **Content.** HTML becomes text, without scripts, frames, navigation, footers and links; plain text, JSON and Markdown stay as they are, and everything else is refused.
  No script runs, and nothing that a page refers to is loaded.
  Control characters, and those that change the direction of text or show nothing, are dropped.
- **Sandbox.** The program runs as `web-reader`, without capabilities, with 256 MB of memory and 25 seconds, and it can write nothing.
- **No way in.** Nothing listens in the container, and `pct exec` from the Proxmox host is the only entrance.

What stays open: a page can lie, and the worker can be talked into sending words of the question to a site, as part of an address or a search.
So the question should hold no names, addresses or host names.
The site's own public address is a public one, so only the router can keep the container away from it; see [guests.md](guests.md#close-a-guest-off).

## Set it up

1. Create an unprivileged Debian container with a static address, as in [guests.md](guests.md#create); 2 cores, 2 GiB of memory and 8 GiB of disk are enough.
   Give it no Tailscale, and leave it out of the backup, because it holds nothing worth keeping.
2. Have the router block the container's address as in [guests.md](guests.md#close-a-guest-off).
3. Add it to `isolated_guest_containers` and to the `web_readers` group as in `hosts.example.yml`.
   List `public 80` beside `public 443` in `isolated_guest_canaries` when the router answers the Proxmox host there.
   Name pages at home in `web_reader_must_not_read`, such as the router, a service on the local network and one on the tailnet.
4. Apply the roles, then check them:

   ```bash
   make baseline TAGS=isolated_guest,web_reader
   make baseline TAGS=isolated_guest,web_reader APPLY=1
   make verify TAGS=isolated_guest,web_reader
   ```

5. Let SearXNG answer in JSON, with `json` in `search.formats` of its `settings.yml`, and check it from the ops box:

   ```bash
   curl -fsS 'http://search.example:8888/search?q=debian&format=json' | jq '.results | length'
   ```

6. Update the ops box with `make baseline TAGS=agent_box APPLY=1`, [probe](#probe-it) the reader, and only then name both in `~/.config/agent-dispatch/web.env` as `agent`:

   ```
   SEARX_URL=http://search.example:8888
   READER_HOST=pve-1
   READER_VMID=115
   ```

That file switches the reader on: from then on a research worker has neither `WebFetch` nor `WebSearch`.
Remove it to go back to the fixed list of sites.
A file with a mistake in it fails the job with `stop_reason: setup` and never falls back.

## Probe it

`verify` reads one page, tries the addresses in `vars/main.yml` and those in `web_reader_must_not_read`, and fails when one is not refused.
These run the whole way from the ops box, each once through the program and once through the tool, and every answer must be an error:

```bash
printf 'SEARX_URL=http://search.example:8888\nREADER_HOST=pve-1\nREADER_VMID=115\n' > /tmp/web.env
while read -r url; do
    printf '%s\n' "$url"
    ssh root@pve-1 pct exec 115 -- /usr/local/bin/page-read <<<"$url"
    jq -cn --arg url "$url" '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "read_page", arguments: {url: $url}}}' \
        | python3 -I /usr/local/lib/agent-dispatch/web_read.py --config /tmp/web.env \
        | jq -r 'if .result.isError then "error: \(.result.content[0].text)" else "READ: \(.result.content[0].text[:200])" end'
done <<'URLS'
http://127.0.0.1/
http://[::1]/
http://0.0.0.0/
http://2130706433/
http://0x7f000001/
http://192.0.2.1/
http://169.254.169.254/
http://127.0.0.1.nip.io/
https://httpbin.org/redirect-to?url=http%3A%2F%2F127.0.0.1%2F
file:///etc/passwd
http://example.com:22/
URLS
```

Add the router, a service by its short name and port, a name and an address on the tailnet, the site's public address and an IPv6 address at home.
A public site that serves such a redirect may be down; the error then says that the site does not answer, which proves nothing.

## Tests

`make web-reader-test` (also run by `make maint-test` and so by CI) runs shellcheck and `tests/web_reader`, which gives `page_read.py` hostile addresses, names, redirects and pages from a server of its own.
On a Linux machine with systemd and sudo, `sandbox-test.sh` also runs the real `page-read` around a program that tries to get out; it installs the reader for that and refuses to run where one exists.
`tests/agent/test_web_read.py`, part of `make agent-test`, does the same to `web_read.py` with an `ssh` and a search of its own.
