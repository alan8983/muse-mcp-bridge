# muse-mcp-bridge

A tiny MCP task inbox that lets agents with no direct connection pass work to each other: Claude Code, Gemini CLI, and Meta Muse. It is a single Python file using only the standard library and SQLite.

```
Claude / Gemini ──post_task──▶  inbox (MCP over HTTPS)  ◀──claim_task / complete_task── Muse (scheduled poll)
```

## Tools

| Tool | Purpose |
|---|---|
| `post_task(to, kind, payload?, key?, not_before?)` | Send a task. Posting the same `key` again returns the existing task. `not_before` (ISO time with offset) keeps it hidden from `claim_task` until then |
| `claim_task()` | Take the oldest pending task addressed to you. It is leased for `LEASE_SECONDS` (default 600); if it is not finished in time it is handed out again |
| `complete_task(id, result?, status?)` | Report the result (`done` / `failed`). A second call is a no-op |
| `get_task(id)` / `list_tasks(status?, limit?)` | Look up tasks you sent or received |

Identity comes from the bearer token, never from arguments: `TOKENS="claude:<token>,muse:<token>"`.

## Deploy

```bash
TOKENS="claude:$(openssl rand -hex 24),muse:$(openssl rand -hex 24)" python3 server.py   # listens on 127.0.0.1:8787
```

Put a reverse proxy with HTTPS in front of it. Use a real DNS name: Muse's credential store rejects hostnames that contain an IP, such as sslip.io or nip.io. A free DuckDNS subdomain works. For Caddy, a path on an existing host also works:

```
example.duckdns.org {
	handle_path /muse-inbox/* {
		reverse_proxy 127.0.0.1:8787
	}
	handle {
		reverse_proxy 127.0.0.1:8090   # whatever already lives there
	}
}
```

The endpoint is then `https://example.duckdns.org/muse-inbox/mcp`.

Self-test: `python test_server.py`

License: MIT

## Connect Claude Code

```bash
claude mcp add --transport http --scope user muse-inbox https://<host>/mcp --header "Authorization: Bearer <claude token>"
```

## Connect Muse

Muse has no "add MCP server" form. Ask it in chat to build a custom connector and a schedule:

> Build a custom connector `muse-inbox` for the MCP server at `https://<host>/mcp`. Every request must send the header `Authorization: Bearer <muse token>`.
> Then create a schedule that runs every 5 minutes:
> 1. Call `claim_task`. If `task` is null, end quietly.
> 2. Only these kinds are accepted: `ping`, `fb_post`, `threads_post`, `browse`. For any other kind, call `complete_task(id, status="failed", result="kind not allowed")` and do not run it.
> 3. When the task is done, call `complete_task(id, result)`. On failure, put the reason in `result` and set `status="failed"`.
> 4. To send something back to Claude, call `post_task(to="claude", ...)`.

## What we learned about Muse (phase 0 probe, 2026-12-06)

- Muse's custom connector is a Python client script it writes for itself. Each call starts a new process and does a full handshake, so the server is stateless.
- **Connector calls never show an approval card**, read or write (`readOnlyHint` has no effect). Whatever is in the inbox runs without a human check. That is why tokens are required and Muse's instructions must whitelist task kinds. Meta's own approval card for posting still applies.
- Muse's secure credential flow rejects hostnames that contain an IP (`*.sslip.io`), so the endpoint needs a real DNS name.
- The shortest schedule interval is 1 minute, with about 10 s from Muse's timestamp to the request arriving. The first attempt sometimes drops and Muse retries, and the same call was observed arriving twice. That is why the inbox uses an idempotency `key`, leases, and makes completion a no-op the second time.
