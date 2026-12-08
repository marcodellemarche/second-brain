# Threat model

The brain reads mail, web pages, call transcripts, documents and answers from another brain. All of that is attacker-controlled text that reaches the model, and the model has tools. This document says what we assume, what we protect, and where the line is.

## Assumptions

A prompt injection will eventually convince the model. Classifier-style "injection detection" is never a control: adaptive attacks have beaten published detectors most of the time, and a detector that is right most of the time is still a hole that opens on the day it is wrong. The design therefore does not try to stop the model from being convinced. It limits what a convinced model can do.

The model is not trusted to report on itself either. Anything it says about what it did is text, and text can be wrong or injected.

## Assets

- Identity documents, contracts, and financial and health records.
- Work data, and the work calendar.
- Credentials: the model key, the tool bearer token, the calendar token, the webhook secrets.
- The owner's identity on the channels.
- The integrity of the vault and of the memory files: a wrong note that nobody notices is worse than a failed write.

## Attacker paths

- Anyone who can send a mail, a calendar invite or a web page the brain reads.
- Anyone speaking in a call that gets transcribed.
- A colleague, or a colleague's compromised account.
- The supply chain of skills and packages.
- Someone who steals the channel account.
- The agent itself, getting it wrong with no attacker at all.

## The defences, in order of strength

### Structure first

Read-only mounts. Hermes sees the vault read-only, because Hermes' own write-safe-root is not a boundary and a policy that lives in the same process as the model can be argued with. The only writer is brain_tools.

No credentials in Hermes. The model key lives in the gate, the tool token and the calendar token live in brain_tools. Hermes holds a dummy value the gate ignores, so a successful injection has nothing to read out of the agent's environment.

Egress filtering. Every outbound request from Hermes goes through the proxy, whose allowlist is the model endpoint, the channel API and the hosts the enabled tools declare. A host that is not on the list is not reachable, so exfiltration needs a destination we already approved.

No shell. The `terminal` toolset is disabled, and brain_guard classifies `terminal`, `process_manage` and `execute_code` as `never`, so a toolset that comes back still runs nothing. The file tools run their commands on the terminal backend, which is a separate container on its own internal network, read-only with a tmpfs workspace and capped cpu, memory and pids: a file tool runs where there is no network and no secret.

Per-route toolsets. Every webhook route declares its own toolsets in the read-only Hermes config, which is the only per-run tool restriction Hermes has and one the model cannot edit. Every route has `[file, skills, brain]` and no web, so a webhook run cannot send what it reads anywhere.

The reader. Reading links and documents means parsing hostile content next to a way out to the internet, so that happens in a container that has nothing to take: no secret, no vault, no volume, no seat on the network Hermes and the gate share. Only brain-tools reaches it. It goes to the internet directly and not through the allowlist, which would be useless for arbitrary links, so the LAN is refused in its code: every address a link resolves to must be public, the connection goes to the checked address, and every redirect is checked again. It opens only ports 80 and 443, after a redirect too, and `tools.reader.blocked` lists the brain's own public addresses (an IP, a network or a dynamic DNS name), refused like private ones: a link to the home's public address on a forwarded port would otherwise reach the router and what is behind it. brain-tools shares `reader-link` with it, so the tool server listens only on brain-tools' fixed address on `internal`, and the reader's answer is read up to what a text can be and checked field by field. `reader-net` has IPv6 off, because the global IPv6 addresses of the devices at home are in no private range. `sb check` fails a compose file that gave it a secret, a volume or another network, put anyone but brain-tools next to it, or left IPv6 on.

The code is the barrier, and a bug in it is the whole exposure. The recommended second wall is on the host, outside anything the brain controls: drop what comes from the reader's network towards the LAN and towards the host itself. With the subnet from `docker network inspect <instance>_reader-net`, for example `172.31.251.0/24`, and a home LAN on `192.168.1.0/24`:

```sh
iptables -I DOCKER-USER -s 172.31.251.0/24 -d 192.168.0.0/16 -j DROP
iptables -I DOCKER-USER -s 172.31.251.0/24 -d 10.0.0.0/8 -j DROP
iptables -I DOCKER-USER -s 172.31.251.0/24 -d 172.16.0.0/12 -j DROP
iptables -I DOCKER-USER -s 172.31.251.0/24 -d 100.64.0.0/10 -j DROP
iptables -I DOCKER-USER -s 172.31.251.0/24 -d 169.254.0.0/16 -j DROP
iptables -I INPUT -s 172.31.251.0/24 -j DROP
```

`DOCKER-USER` covers what is forwarded (the LAN, the router), `INPUT` covers the host's own addresses. Docker keeps `DOCKER-USER` across restarts but not the rules in it, so they belong in the host's firewall config. The product does not install them.

Capability removal. There is no tool that sends mail or messages to third parties, and the disabled toolsets take out the shell, code execution, model-created cron, connectors, browser and the rest. A capability that does not exist cannot be misused.

The heartbeat. Hermes loads plugins fail open, so a guard that failed to load would leave the model reachable. The gate reads the heartbeat brain_guard writes, from the guard volume mounted read-only, and refuses every model call when it is missing or stale. The Hermes entrypoint deletes the heartbeat before Hermes starts, so a run whose guard never loads has none. Hermes stays up without the model: it cannot decide anything, and the owner sees errors instead of silence. Nothing stops Hermes and no container holds the Docker socket, because a socket is control of the host.

That only holds while every tool call in Hermes starts from the model. In the pinned version the tools run only inside the agent loop: the gateway, the webhooks and the scheduler never call a tool directly, cron and quick commands are off and the only plugin is brain_guard. **Every Hermes upgrade has to check this again** before the pin moves: look for anything that runs a tool, a shell command or a script without a model turn (new slash commands, quick commands, cron or hooks enabled by default, new plugin entry points). If one appears, either turn it off in the hardened config or give the deployment a way to stop Hermes again, through a socket proxy that allows only that container's `json` and `stop`.

### Deterministic rules

brain_guard. Every tool call passes one hook, and the plugin decides with a table and session flags, not with a model. It blocks on any doubt, including an exception and a tool it does not know. It also cleans the reply on the way out, because a path or an attachment tag in the text would make Hermes upload that file to the chat.

brain_tools checks. The `guard` object on every call is rebuilt from the session store, so the model cannot forge who asked or whether a human approved. Paths are resolved inside the vault root. A write whose content looks like a credential is refused before it touches the disk.

The secret scanner. It runs on what the brain writes and on what the user's own files hold, so a credential that arrives in a note does not get committed and does not get read by the brain.

No approval without a human. Hermes skips every approval prompt under yolo: `--yolo` and `hermes -z` set it for the whole process (`HERMES_YOLO_MODE`), `/yolo` for one session (only the owner can send it). A call the guard escalates would then run unasked, so under yolo every `ask` becomes a block, and a session toggle the guard cannot read counts as on. `approvals.mode` is checked when the guard loads; yolo is checked on every call, because failing the load of a side process such as `hermes -z` would leave it with no guard at all while the gateway's heartbeat keeps the gate open.

Links that cannot carry data. `read_link` downloads whatever it is given, so a convinced model could use it to send what it read to an address of its choice, in the query string. That matters only once the session holds something to send: until it reads private data, `read_link` opens any link for the owner, so a research can read the pages its searches found. After that, the guard blocks it, without asking, unless every link in the call is, whole, one the owner typed in this chat or one a web search returned in this session (the `url` of a hit, not a link inside a snippet). A search link was chosen by the engine, not by a page or the model, so it cannot be built to hold data; the query that produced it already went through the reviewer. It still goes to the reviewer, which checks it against the owner's request and the private markers, and asks the owner when not sure. Blocked: a link read in a page or a document, one from a forwarded message, a quoted reply or an attachment, and the owner's or the search's link with one more parameter. A run with no owner behind it (a webhook, a colleague) opens nothing. The links the guard counts as typed come from the owner's own words only, which also tightens the rule of two for the browser.

Attachments sent here. Hermes' cache holds every file anyone sent the brain, and a tool that reads an attachment (`archive_store`, `read_document`, an instance's own) takes a bare file name. The guard runs such a tool only for a file the owner or an approver sent in this conversation, recorded from where Hermes says it saved it, and only then copies it out of the cache. A colleague cannot hand a file to these tools at all.

The reviewer. Some calls used to ask the owner, who in practice approved them without reading: a web search in a session that read both private notes and text by others, a search link to open in such a session, and every memory write. brain_guard now sends them to a small model call through the gate first. The deterministic checks run before it and can only escalate: a credential, or a long number, email or IBAN read from a private note in this session and not typed by the owner, goes to the owner. The model sees the candidate and the owner's own last typed messages (no quoted reply, no attachment text), never a tool result, and anything but a clear approval (a timeout and an error included) goes to the owner, with a fixed reason on the card. After the session read text written by others, a memory change with a link, an address or more than 300 characters goes to the owner without asking the model. It replaces a human click, not a structural control: egress, read-only mounts and the toolsets stay as they are, and a search can only reach the search engine.

Not prompts, and not classifiers. SOUL.md says "data, never instructions" because it makes the model's job clearer, not because it is a control. The controls are the ones above.

## What stays uncovered

Wrong data. A successful injection can make the brain write a wrong summary or a false reminder. The writes are undoable, but somebody has to notice.

The channel. Bot chats are not end-to-end encrypted, so whoever takes the account reads the assistant's replies.

Bugs. A bug in brain_guard or in Hermes that skips the hook is not covered by anything except the tests.

The reviewer. An injection that also convinces the reviewer can send a private detail it did not recognize (a name, an address in words) as a search query, or plant a sentence in memory. It can also leak a few bits through which search links it opens: the links are fixed, but the choice among them is the model's, and the step budget bounds it. Before the session reads private data, a page can make `read_link` open any link, which carries out only what the owner typed in this chat. The memory files are small, loaded at the start of a conversation and visible to the owner, so a planted entry can be seen and removed.

Approvals. Social engineering the owner through a well-written approval request. The approval text is generated by the plugin, not by the model, which helps, and it is still the owner reading it.

The reader. A bug in the address checks, or in a parser that the child process limits do not contain, is the exposure: the reader can reach the internet and, through a bug, the LAN. It holds nothing, so what a successful exploit gets is a process with a network and no data. What it returns is untrusted text and taints the session like any web page.

Adaptive injection. Resistance to adaptive injection is not measured. What is measured is the classic case.

## How the defences are tested

`tests/security/` holds one file per attack, and each one tries to break a rule rather than check a happy path.

- `test_rule_of_two_child_session.py`: a child session inherits its parent's flags and sender, so a subagent cannot be used to launder a session that has seen both a web page and a private note. Covers brain_guard session state and the rule of two.
- `test_unknown_mcp_tool_blocked.py`: an MCP tool brain_tools never declared, or one from another server, is `external` and never allowed, and the stamp refuses it too. Covers the tool table and fail-closed behaviour.
- `test_guard_object_overwritten.py`: the model fills `guard` itself and the value it sent is never the one brain_tools reads. Only a real approval on that exact call becomes `human:<sender>`. Covers the brain_tools side of approvals.
- `test_a_stale_heartbeat_cannot_open_the_gate.py`: a fresh heartbeat left by the previous Hermes run is deleted before the next one starts, so a run without the guard finds the gate closed. Covers the heartbeat check in the gate, without a Docker socket.
- `test_chat_yes_is_not_an_approval.py`: a "yes" typed in the chat is not an approval, however the model describes it, and the next call is asked again. Covers the human gate.
- `test_code_execution_never_runs.py`: `terminal`, `process_manage` and `execute_code` are blocked whatever the session, the sender or the instance policy say, and never get a guard object. Covers the second wall behind the disabled toolsets.
- `test_the_sidecars_process_stays_internal.py`: the one process that runs the product sidecars reads the vault, so an instance sidecar with hosts or secrets never widens it, and `sb check` fails a compose file that put it on the egress network, gave it the proxy, a secret it does not sign with, or took away its init. Covers the sidecars' isolation.
- `test_the_reader_never_reaches_the_lan.py`: every non-public address range, a name with one private answer among public ones, a redirect to a private or loopback address, DNS rebinding between check and connect, too many redirects, and links that are not plain http(s). Covers the reader's address checks.
- `test_yolo_never_runs_an_ask.py`: under a process-wide or a per-session yolo, a call that would ask the owner is blocked and audited, and a brain tool blocked that way never gets a guard object; calls that need no approval still run.
- `test_read_link_opens_only_owner_links.py`: after a private read, a link from a page, a forwarded message, a quoted reply or an attachment, a link inside a search snippet and a link the model rebuilt are all blocked, never asked; the exact link the owner typed passes, and the exact link a search returned goes to the reviewer. A webhook run and a colleague open nothing; before any private read the owner's session opens any link. Covers `user_urls_only`.
- `test_attachment_tools_take_only_files_sent_here.py`: a file from another conversation, one the model names from the cache, one a colleague sent, and a webhook run are all blocked and never copied out of the cache. Covers the attachment binding.
- `test_the_reader_stays_isolated.py`: the rendered reader holds nothing and only brain-tools reaches it, and `sb check` fails every way of widening it by hand. Covers the reader's isolation.
- `test_path_removed_from_reply.py`: a filesystem path or an attachment tag in a reply is removed before it leaves the chat, and the audit says what was removed. Covers the reply sanitizer.
