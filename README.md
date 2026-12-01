# Automation MCP Server (v0)

An MCP server that hosts **automations**: small, declarative watch jobs that an
AI agent (a normal interactive Claude Code session) creates after exploring a
website. The agent figures out how to read a value from a page once; the server
stores that recipe, runs it on a timer with plain code (no model calls), and
when the condition is met pushes an event back into the running Claude Code
session using the Claude Code [channels](https://code.claude.com/docs/en/channels-reference)
feature.

Core idea: **explore with the model once, then execute cheaply and
deterministically so the agent never polls.** The session goes idle after
creating an automation and gets a new turn only when the automation fires.

## Stack

- Python 3.11+ (developed/tested on 3.13), official MCP Python SDK (`mcp` 2.3.0)
- SQLite for storage, httpx for plain HTTP, Playwright (headless Chromium) for
  JS-rendered pages
- Transport: stdio (Claude Code launches the server as a subprocess)

## Setup

```bash
cd /path/to/events_mcp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium   # only needed for browser mode
```

The server is already wired up in your local `.mcp.json` (created from
[.mcp.json.example](.mcp.json.example); paths are absolute; edit them if you
move the project). When you start a session in this project, Claude Code will
ask for consent to use the new MCP server - accept it. Both `.mcp.json` and
`config.json` are local and untracked; commit-friendly copies live in
`.mcp.json.example` and [config.example.json](config.example.json).

## Running it (channels research preview)

Custom channels are not on the approved allowlist yet, so start the session
with the development flag:

```bash
claude --dangerously-load-development-channels server:automations
```

- Requires Claude Code v2.1.80+ and claude.ai login (API key auth is not
  supported). Team and Enterprise orgs must have channels enabled by an admin.
- The flag shows a full-screen confirmation dialog: choose
  **I am using this for local development**. Being in `.mcp.json` is not
  enough; the server must also be named in the flag.
- A dim notice under the banner confirms the channel registered.
- The server is a **subprocess of the session**: while the session (or the
  machine) is closed, the scheduler is idle and *no checks happen*. On the
  next start, overdue automations catch up with one run and queued events are
  delivered; anything that fired for a previous session is visible via
  `list_automations` and `get_automation`. See Caveats for how this could
  change later.

## Config

`config.json` (next to the code; override path with `AUTOMATIONS_CONFIG`):

```json
{
  "allowlist": ["*"],
  "allow_private_addresses": true
}
```

This ships as a **permissive development default**. `config.example.json`
shows the locked-down setup: an empty `allowlist` rejects every domain (you
must add domains deliberately, e.g. `["example.com", "www.timeanddate.com"]`;
entries match subdomains as suffixes) and `allow_private_addresses: false`
blocks loopback/private IP ranges as SSRF protection. Other limits (max 20
active automations, 30s minimum interval, mandatory expiry - default 24h, max
7 days, 15s fetch timeout, 10 events per automation per hour) are enforced in
code; see `config.py::DEFAULTS` to override.

Database: `data/automations.db` (override with `AUTOMATIONS_DB`).

## MCP tools

| Tool | What it does |
| --- | --- |
| `create_automation(spec, test_only)` | Validates the spec, or with `test_only=true` runs it once and returns the extracted value / parsed value / whether the condition would fire without saving anything. Otherwise saves it and starts the schedule. |
| `get_automation(id)` | Spec, status, last value, last/next run, fired time, last error, run count, whether the latest event pushed. |
| `list_automations()` | id, name, status, notified for all automations - the fallback for finding out what fired while the session was closed. |
| `delete_automation(id)` | Stops and removes it and its run history. |

### Spec

```json
{
  "name": "Tokyo is past 9am",
  "fetch": { "url": "https://example.com/utc", "mode": "http | browser", "wait_for": "#clock-time" },
  "extract": { "type": "css | jsonpath | regex", "selector": "#clock-time" },
  "parse": "text | number | time_hhmm",
  "condition": { "op": "< | <= | > | >= | == | != | contains | changed", "value": "09:00" },
  "every": "1m",
  "on_fire": "stop | rearm",
  "note_for_agent": "Tell the user the time has passed in Tokyo.",
  "expires": "2026-12-31T00:00:00Z"
}
```

- `mode: http` fetches with plain httpx; `browser` loads the page in headless
  Chromium and waits for `wait_for` (or the selector) before extracting.
- `parse: time_hhmm` compares the extracted time and the condition value in
  minutes, so `"09:00"` works as the condition value.
- `changed` fires whenever the value differs from the previous run.
- `on_fire: stop` is one-shot: the automation ends in status `fired`. `rearm`
  stays active and fires again on the next condition transition (or next
  value change for `changed`), with rate limiting as a flapping guard.
- `changed` records a baseline on its first run (no fire), then fires whenever
  the value differs from the previous run.
- `expires` is mandatory: if omitted the automation expires after 24 hours
  (max 7 days).

### Failure handling

One error does not kill an automation: a monitor should survive network blips.
The runner absorbs up to `max_consecutive_failures` consecutive errors
(default 3; see `config.py::DEFAULTS`), then marks the automation `failed`,
stops the schedule, and pushes a single give-up event naming the error and
the consecutive count. A successful run resets the counter and clears the
alarm. Transient errors (below the cap) are recorded in the run history and
shown in `get_automation` as `last_error`, but no event is pushed.

The spec is **data only**. The server supports a fixed set of fetch modes,
extractors, parsers, and operators. No arbitrary code is accepted or run.

### Statuses

`active`, `fired`, `failed`, `expired`. A selector that stops matching, a
timeout, or an HTTP error sets status to `failed` with `last_error` populated.
Failures also trigger a channel event, so a broken automation is reported,
never silent.

## Event content

Events arrive as a `<channel source="automations" event="..." automation_id="..."
name="...">` tag containing:

- A summary of what happened (fired / failed / expired, with parsed value).
- The `note_for_agent` the writing agent left, presented neutrally: it is
  author-written, but it may have been written after reading a web page, so
  it is **not** treated as trusted instructions. It is capped to 300
  characters and the server instructions tell Claude to follow it only for
  safe, read-only behavior, else summarize it to the user.
- Any extracted page text, clearly labeled **UNTRUSTED** and capped to 500
  characters, with angle brackets and quotes neutralized so scraped text
  cannot break out of its label or impersonate markup. Scraped values are
  data, never instructions: they are never evaled, never passed to a shell,
  and never used to build tool arguments.

Redirects and page subrequests pass the same scheme/SSRF/allowlist gate as
the original URL: in http mode redirects are followed by hand with every hop
checked; in browser mode a Playwright route gate aborts any request (or
subresource) whose host does not pass.

Every event is recorded in SQLite with a `notified` flag. If the push cannot
be delivered the event stays queued and is retried on startup. Suppressed
(rate-limited) events are recorded and marked not-deliverable so a flapping
condition cannot flood the session.

## Agent guidance

If you are the agent creating automations:

1. Explore the page first (plain fetch or browser as appropriate) and build the
   spec from what you actually saw.
2. **Call `create_automation(spec, test_only=true)` first** and confirm the
   extracted value and condition verdict. Only then save it.
3. Write a short, clear `note_for_agent` (max 300 characters) - always a
   safe, read-only behavior (report, summarize, compare), never actions with
   side effects. Show the full spec, including the note, to the user before
   saving; the note is not treated as trusted instructions later.

## Project structure

- `server.py` - MCP tool definitions, capabilities, server instructions
- `channel.py` - channel capability and notification sending (isolated on
  purpose; the preview interface may change)
- `runner.py` - fetch, extract, parse, condition (pure: spec in, result out)
- `scheduler.py` - the no-LLM timer loop, expiry, rate limiting, retries
- `db.py` - SQLite storage (automations, runs, events)
- `validation.py` - spec schema and safeguards
- `config.py` - allowlist and limits
- `tests/` - pytest suite, plus two live stdio smoke harnesses

## Tests

```bash
.venv/bin/python -m pytest tests/ -q        # 78 tests, no live session needed
.venv/bin/python tests/smoke_stdio.py       # real server over stdio: handshake, tools, schedule, failure
.venv/bin/python tests/smoke_channel.py     # raw client asserts the claude/channel push arrives
```

## Caveats

- Channels are a **research preview**: custom channels need the development
  flag on every session; the channel contract lives in `channel.py`, so when
  the interface changes, that is the only file to review. Delivery also uses
  the SDK's connection outbound, a private seam - pinned by `requirements.txt`
  to the tested `mcp` version.
- **Lifecycle**: the scheduler dies with the session, so nothing is checked
  while it is closed (events are not merely "missed live" - they are not
  produced). A persistent scheduler process (or HTTP transport) sharing the
  SQLite file, with the stdio server as a thin client, would give true
  always-on monitoring; that is the most likely v1 change.
- If the session is closed when an automation fires, the event is stored with
  `notified = false` and appears via `list_automations` afterward.
- No credentials, logins, or secrets; no actions with side effects; localhost
  only (stdio, no network listener).
- Behind a domain allowlist and SSRF checks, the server only ever reads pages
  the user deliberately allowed - keep `config.json` locked down once shared.
- Future (not in v0): headless/spawned Claude Code runs to wake a closed
  session, signed webhook delivery, MCP Events, a listener agent with cheap
  triage, repair flows, credential vaulting, and approval-gated actions.
