# Architecture

One brain is a Hermes Agent container plus the containers around it: the tool server that owns the vault, the sidecars that notice and trigger, and the gate that holds the model key. Nothing in Hermes can write the vault, and nothing in Hermes can reach the model without the policy plugin loaded.

## The picture

```
channel (Telegram / Slack)
   │
Hermes (container, pinned) ── plugin: brain_guard ──► policy decisions, audit
   │  vault mounted READ-ONLY
   │  MCP (HTTP, bearer token, internal network)
   ▼
brain_tools (container) ── the ONLY writer of the vault, the ONLY holder of credentials
   core tools: vault_write / vault_move / vault_delete / vault_undo, todo_list / todo_add /
               todo_done, calendar, weather,
               nextcloud_link, archive_store / archive_discard, notify,
               read_link / read_document
   extension API: instance repos add their own tools
   │  HTTP, reader-link network only
   ▼
reader (container, optional) ── downloads a link, extracts the text of a document; no secret,
                                no volume, straight to the internet, LAN refused in code
sidecars (one process) ── vault watcher, scheduler ─► Hermes webhooks (HMAC)
model_gate ── reverse proxy in front of the model endpoint: holds the API key, refuses
              requests when the brain_guard heartbeat is missing or stale
```

The deployment has three Docker networks: `internal` for everything that must not reach the internet, `terminal-net` for the shell container, and `egress-net` for the three services allowed to see the internet. A brain with the reader has two more, `reader-link` and `reader-net`, see below. No port is published. The way out is an egress proxy.

## Components

### Hermes and the brain_guard plugin

Hermes runs the conversation, the tools and the skills. Its config is mounted read-only from the deployment, so the agent cannot edit its own tool surface, and its cron is off, so the model never decides when work happens.

brain_guard is a Hermes plugin that sees every tool call, every tool result, every model call and every reply. It keeps one in-memory state per session, and turns what a session reads into flags the policy checks later. Children point at their parent and every lookup walks the chain, so a flag set on a parent after a child started still applies. Anything that means "cannot decide" is raised and never swallowed, because Hermes blocks the tool on a hook exception and a plugin that cannot read its config stops, which the gate notices.

### brain_tools

brain_tools is an MCP server over streamable HTTP. It is the only writer of the vault and the only container holding credentials. Every registered tool declares an effect class, a default autonomy, the hosts it needs and the secrets it uses, and its input schema is a pydantic model with no free-form passthrough.

Every tool call carries one extra optional `guard` object that brain_guard fills before the call leaves Hermes. A call that arrives without it is refused, so a caller that skipped the guard cannot write. The HTTP layer refuses every request without the bearer token before it reaches the handler.

Instance repos add their own tools through the `second_brain.tools` entry point group.

### The vault and its git history

The vault is a folder of markdown notes with a `_meta/SCHEMA.md` that maps logical zone names to localized folder names. Hermes mounts it read-only. brain_tools mounts it read-write.

Every change is an atomic file operation followed by one git commit. The trailers record who asked, why, from which session, whether the session had seen untrusted content and whether a human approved. Paths are vault-relative and resolved inside the root, so a symlink that leaves the root is refused. A write whose content looks like a credential is refused before it touches the disk.

The user also edits the vault in an editor, and file sync drops those changes in on its own. Those are committed separately, authored by `human`, before the brain touches anything, so a brain commit only ever contains the paths the brain changed. A user file that looks like it holds a credential is left out of that commit and stays in the working tree until the secret is gone, and the brain then refuses to touch it.

Git is also the undo. `vault_undo` applies the inverse of a change, and it refuses with `conflict` when a later change makes the inverse impossible to apply cleanly. The other error codes are `outside_vault`, `zone_denied`, `quiet_window`, `hash_mismatch`, `secret_detected`, `not_found`, `exists` and `git_failed`.

There is no `_meta/log.md` and no `_meta/index.md` to keep up to date: the history of the vault is its git log, read with `vault_log`.

### The todo list

Things to do and deadlines live in one place: the `commitments` page of `_brain`, a markdown checklist with one item per line, `- [ ] what due:YYYY-MM-DD [[source note]]`, where the date and the source are there only when they are known. A done item becomes `- [x] ... done:YYYY-MM-DD` and stays on the page. Items are numbered by their position among the checklist lines, done ones included, so closing one never renumbers the others. `todo_list` reads it, `todo_add` appends one item (an open item with the same text is not added twice) and `todo_done` closes one by number or by text. Both writes run without asking: they cannot choose the page, they write one line, and they go through the same vault write as everything else, so they are one commit, undoable and scanned for secrets. The chat, the digest, the brief, the triage and the ingest of a call read and write only this list, and nothing on it is copied to a calendar.

### Sidecars

The product sidecars run in one container, `sidecars`, as one process with a thread per sidecar. A sidecar whose section is missing from `sidecars.yaml` does not run. When a loop ends for any reason other than a stop, the process stops the others and exits with an error, so Docker restarts the whole container instead of leaving it up with a loop gone. The container is on the internal network alone, opens no port, mounts the vault read-only, and holds only the two webhook secrets it signs with. It talks to Hermes only through a signed webhook. Its one writable mount is the data volume, for the scheduler's state file.

An instance package can add its own sidecars (a mail poller, an audio worker, a feed fetcher): each one is a container of its own, with the same hardening and only the hosts, secrets and volumes its spec declares. They do not join the `sidecars` process on purpose: an instance sidecar that downloads from the internet or holds a credential would bring that next to a read-only copy of the whole vault and the scheduler's secret, and the point of the shared process is that it has no way out.

The vault watcher keeps a snapshot of every file's size and mtime and sends `{kind, path}` for what moved. It polls instead of using inotify, because the vault is a network-synced folder where inotify misses what the sync client writes underneath and fires on temporary files that never become notes. It never reads a note's content and never writes. It skips the bookkeeping folders, the temporary files of a sync in progress, and the paths the brain itself changed, recognised by a commit authored by `brain@localhost` in the last two polls. A sync conflict copy is reported immediately, because it is the one thing a human has to look at. A changed note waits until its size and mtime stop moving, because a half-written note is worse than a late event.

A note created or changed in the capture folder of the calls is sent as `call_arrived` instead, and that event starts the ingest of the call. Every call that lands in a brain's capture folder is that brain's: which calls reach which vault is decided before the vault, where the recordings are synced, never by the brain. The ingest removes the note once the call is in the vault, so a note still there when the watcher starts was never ingested and is sent on its first poll.

The scheduler fires the tasks Hermes is not allowed to schedule itself: the morning and evening digest, the nightly lint and the brief before a call. Its payload names the task and nothing else, no vault content and no instructions. Each entry fires at most once per due moment, and the last due moment that succeeded is kept in a small JSON file, so a restart does not lose the day and a brain that was off all night does not send yesterday's lint at noon.

### Model gate

The model key lives in the gate, never in Hermes. The gate is a reverse proxy in front of an OpenAI-compatible endpoint: it forwards only `/v1/...` paths. Responses are relayed chunk by chunk, because the model answers with SSE streams that must reach the client as they are produced.

The gate is also the last line of defence. Hermes loads plugins fail open, so the deployment needs something outside it to check. Before every request the gate reads the heartbeat the plugin writes, from the guard volume mounted read-only: a missing or stale heartbeat is a 503 and the upstream is never contacted, and without the model Hermes cannot decide to call a tool. A file left over from a previous run cannot vouch for a new one, because the Hermes image deletes it before Hermes starts. No container in the deployment holds the Docker socket.

### Egress proxy and SearXNG

The egress proxy is the one door out. Its allowlist is rendered from the model endpoint host, the chat API and the hosts the enabled brain_tools tools declare. Hermes sends every outbound request through it, with the internal names in `NO_PROXY` so the call to brain_tools and the call to the gate stay off the proxy.

SearXNG is a local search instance, so `web_search` reaches it instead of an external search API. It sits on `egress-net` because it needs the internet to reach its engines.

### Reader

The reader is there when `tools.reader` is on. It turns a link or a document into plain text for two brain_tools tools: `read_link` (a URL) and `read_document` (a chat attachment, staged by the guard like the archive's). Both tools keep the full text themselves, as a new note in the raw zone (`raw/web/<YYYY>/` and `raw/documents/<YYYY>/`, through the same vault write as any note: one commit, the secret scan, `type: source` and `trust: untrusted`), and give the model the note's path and the text cut at 30,000 characters. A copy the vault refuses leaves no file, and the answer says why with `raw_code`. `read_document` writes, so it is `internal`, and an owner's document can be a contract or an ID, so it marks the session private as well as untrusted. The reader itself is a small HTTP service on the standard library, with two endpoints, `POST /fetch` and `POST /extract`, and it reads HTML, plain text, PDF (with pypdf), DOCX and EPUB. Every job runs in a child process with capped memory and CPU that is killed after 45 seconds, so a document that sends a parser into a loop costs one process. Any failure is an error with a stable code (`bad_url`, `blocked_address`, `unsupported_type`, `too_large`, `timeout`, `no_text`, ...), never part of a text.

It holds no secret, mounts no volume, runs read-only with no capabilities, and sits on two networks of its own: `reader-link`, internal, shared with brain-tools alone, and `reader-net`, its own bridge to the internet. It does not go through the squid allowlist, because any host on the internet is the point. The LAN behind that bridge is kept out in code: the reader resolves the host itself, refuses the link when any address it resolves to is loopback, private, link-local, carrier-grade NAT, multicast, reserved or unspecified (IPv4 hidden in IPv6 included), and connects to the address it checked, so a second DNS answer cannot move the connection. A redirect is a new link with the same checks, five at most. Downloads stop at 15 MB and 30 seconds, carry no cookie and no credential, and the text stops at 200,000 characters with `truncated`.

brain_guard runs `read_link` only for the owner (`user_urls_only` on the spec). Once the session read private data, the link must be one the owner typed in this chat or one a web search returned in it, exactly as given, and a search link goes through the reviewer: see the threat model.

### Terminal container

The model has no shell: the `terminal` toolset is disabled. The container is still there because Hermes' file tools (`read_file`, `search_files`) run their commands on the terminal backend, so they run here and not inside Hermes, which holds the env secrets. Hermes reaches it over ssh and never starts it. It is on `terminal-net` alone, an internal network, because on the shared internal network it could still open a CONNECT through the egress proxy to any allowlisted host, and the allowlist is not a place to trust a shell. It is read-only with a tmpfs workspace, so nothing a command writes survives a restart, and it has capped cpu, memory and pids.

## How a request flows

### A chat message that writes a note

1. The message arrives on the channel. Hermes accepts it only from the owner's id.
2. `pre_llm_call` runs in brain_guard, which opens the session and records the sender.
3. Hermes calls the model through the gate. The gate checks the heartbeat first, then forwards to the upstream with the real key.
4. The model asks for `mcp__brain__vault_write`. `pre_tool_call` classifies the name against the instance table, applies the session flags and the policy, and either allows the call, blocks it or turns it into an approval.
5. The call goes to brain_tools with the bearer token and a `guard` object rebuilt from the session store. A forged `guard` in the model's own arguments is overwritten.
6. brain_tools resolves the path inside the vault root, scans the content for secrets, writes the file atomically and commits with the trailers.
7. `transform_llm_output` cleans the reply, removing filesystem paths and attachment tags, and the audit records what was removed.

### A scheduled digest

1. The scheduler compares the local time against its entries. Local times are built with `zoneinfo`, so a time that does not exist fires once that day and an ambiguous one fires once, at its first occurrence.
2. It signs a payload naming the task and the due moment, and POSTs it to the `scheduled-digest` route.
3. The route loads the `digest` skill with `[file, skills, brain]` and no web, and its `deliver` is the chat platform of this brain, because the digest is the message to the owner.
4. The skill reads what it needs from the vault through brain_tools and composes the message. Every tool call it makes passes brain_guard like any other.
5. The reply is delivered to the chat. The scheduler records the due moment as succeeded, so a restart does not send it twice.

## Core concepts

- Zones: logical vault areas, mapped to localized folder names by `_meta/SCHEMA.md` of each vault. Logical names: `inbox`, `raw`, `calls`, `topics`, `knowledge`, `ideas`, `projects`, `people`, `work`, `documents`, `answers`, `drawings`, `archive`, `_brain`, `_meta`. Code always uses logical names and resolves them through the schema map.
- Frontmatter keys are always English: `type`, `created`, `updated`, `tags`, `domain`, `share`, `sources`, `confidence`, `contested`, `trust`, `status`, `date`, `start`, `participants`, `organizer`, `event`, `audio`, `transcript`, `category`, `parties`, `issued`, `expires`, `original`, `original_sha256`, `project`, `jira`, `due`, `index`.
- Effect classes of a tool: `read`, `internal` (changes only our own data, undoable), `visible` (seen by other people: shared expenses, calendar invites, media requests), `external` (leaves the system: web fetch, questions to another brain, PRs to other repos).
- Autonomy levels: `auto` (just do it, audit only), `notify` (do it, report in the daily digest with undo), `ask` (needs an approval bound to the exact call), `never`.
- Session flags kept by brain_guard: `untrusted_seen` (the session read mail, web, call transcripts, another brain's answer, or a note with `trust: untrusted`) and `private_seen` (the session read private notes, `_brain`, documents or mail). Children inherit their parent's flags and sender.
- Rule of two: an `external` call needs `ask` when the session has both `untrusted_seen` and `private_seen`, unless the exact URL or question came literally from the user. A `visible` call is `notify` only when the user asked for it in a session without `untrusted_seen`, otherwise `ask`.
- Instance policy can only tighten a tool's default autonomy, never loosen `never`.
