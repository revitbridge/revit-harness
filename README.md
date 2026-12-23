# revit-harness

A standalone Python harness for Revit work with one built-in planner loop, `lean`. Drive the local Revit
add-in from a terminal, another program, or Python. The harness streams text,
tool calls, proposed operations and execution reports. It supports
OpenAI-compatible Chat Completions and Responses endpoints. The `check` and
`profiles` commands inspect configuration offline.
To find out whether an install works, run `revit-harness doctor` (see [Verify an install](#verify-an-install)).

## Status

| Area | Status | Verified on | Known limits |
|---|---|---|---|
| Direct MCP route, ask mode, structured calls, written code with checks | released in 0.2.0 | - | - |
| Delegate route | experimental | - | No runs with real calling agents |
| Calling clients | released in 0.3.0 | Tuned and measured with two agents, a desktop agent that shows no forms and Codex | Antigravity ran through the 0.2.0 route. It has not been optimised or measured for this version. Expect slower or less reliable runs there. |
| Chat approval, unattended mode with the monitor, mode choice at startup, designer review of tools | released in 0.3.0 | Unattended runs on one desktop client that shows no forms | The harness cannot prove a chat-relayed reply came from the designer. The client chooses the mode. The new startup exchange and form clients are covered by tests only. |
| Base helpers (catalogue and pins) | released in 0.3.0 | Checks pass on Revit 2026 (2026.5) | Revit 2024 and 2025 not verified |
| Base geometry helpers | released in 0.3.0 | 29 real-machine checks passed on Revit 2026.5. Revit 2024 and 2025 compile only. | `RayHits` depends on the 3D view's visibility. `RegionBoolean` uses Revit's solid booleans and advises `AlignCurves` on failure. `SegmentCrossings` handles lines only. `ScreenMap` needs the view open in a window. |
| Room, face and plan circuit loops, offsets | released in 0.3.0 | The `SlabRegions` helper check and two runs producing seven non-overlapping slabs passed on Revit 2026.5 | `SlabRegions` and `BoundaryOffsetsMm` remain experimental by owner decision. Stepped offsets still need a fixture run. Merge verified only with a room separation line in the project. Plan topology misses elements created in the same uncommitted change. |
| Outer-boundary helpers (`UnionStatus`, `OuterBoundary`, `PlanFootprint`, `ElementSolids`, `LinkedElements`) | experimental, advice only | Reliable only for a plain ring of walls and columns | Unreliable with interior partitions, U or courtyard plans and wall-to-column gaps. Linked models not verified (no linked test model). |
| Revit dialogs read from outside the process and answered under a grant | released in 0.3.0 | Fake windows only | No real dialog verified. The known dialog table covers the save reminder in English and Chinese. |
| Background rewrite of single-use and oversize tools (`generalize`) | tested with simulated replies | One real attempt ended at the writer output limit | No successful real rewrite yet |
| Guides | advice only | - | Advisory text for the calling agent, including `outer-boundary` |

## Install

With Python 3.11 or later, try the CLI from PyPI with uv:

```sh
uvx revit-harness --version
```

To install it in your Python environment, run `pip install revit-harness`.
Harness 0.4.0 requires `revit-bridge==0.15.1`. Opening a view by ID requires
Revit Bridge add-in 0.7.0 or later.
For the stdio MCP server, install the extra with `pip install "revit-harness[mcp]"`.
Live model operations require Revit on Windows with the Revit Bridge add-in running
(see the `revit-bridge` project on PyPI for the add-in installer).
You can run `revit-harness check` and `revit-harness profiles` offline.
Add `--json` for machine-readable output. Configuration errors exit with
status 2. A valid mapping with an unset key reports `missing`.

## Verify an install

This section is for a person, or for an agent or app that has been asked
whether revit-harness is installed and working. One read-only command reports
key availability by variable name and prints the whole report even when setup is incomplete.

```sh
revit-harness doctor          # add --json for one JSON document
```

```text
revit-harness 0.4.0  (C:\tools\venv\Scripts\revit-harness)
MCP server: available
Model planner: environment / my-model, key set
Revit: connected at 127.0.0.1:18080, add-in 0.7.0, open view by id: yes
Ready: requests in words yes, structured calls yes
```

Run the executable the client is registered with, by its full path. Several
copies can exist on one machine (a project environment, a tool install), and
`revit-harness --version` on the PATH may be another copy.

| Line | Meaning | If it is wrong |
|---|---|---|
| `Model` | The planner's endpoint, model and whether its key is present | Set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` in the environment of the program that starts revit-harness, or pass `--models` with an absolute path. Never write a key into a file |
| `Revit` | Whether the add-in answers, its version and whether it opens views by ID | Start Revit, open a model, switch the bridge on (Add-Ins tab, Revit Bridge) |
| `Ready` | Requests in words need a model and Revit. Structured calls need only Revit | Follow the `Next:` lines the report prints |

The exit status is 0 when requests in words are ready, 1 otherwise and 2 for a
wrong command line. In
JSON the same facts are `models`, `revit`, `ready` and `next`.

From an MCP client the same check is one call, `harness_status`. The server
starts even when no model is configured, so the tool is always there; the
status then carries `model_error` with the steps above, `harness_request`
answers `model_not_configured`, and `harness_call` still works.

Rules for an agent checking or using an install:

- Use `doctor` or `harness_status`. Do not read the package's source, import
  `revit_harness`, start a second copy or connect to the add-in's port to
  check, and never to act. Anything done that way skips the designer's approval.
- A client reads its MCP servers when a conversation starts. After registering
  the server, open a new conversation before looking for the tools.
- A client may start the server with a reduced environment. If `doctor` in a
  terminal shows a key and `harness_status` does not, list the variable names
  for the server in the client's configuration.
- Pass the designer's words to `harness_request` unchanged and show the card
  or form it returns. When several things fit, the harness asks; do not choose
  for the designer or add a preference to the message.

## Architecture

The terminal (`run`, `chat`, `call`), MCP tools and bench are three bundled
clients of `revit_harness.service.Service`. The service owns threads, form
answers, pending cards and approval decisions. It binds the engine's
ports for each turn and sends approved writes through the same confirmation
gate, token and ledger. An in-process client consumes async streams of
`{thread_id, event, data}`. The last event is `turn_completed`.
In-process hosts can call `Service.awaiting_designer(thread_id)` to check for a
ready card or an open form, or `Service.any_awaiting_designer()` to check all
live threads owned by that service. Both return a boolean and leave session
activity timestamps alone. Unknown and expired threads return `False`.

A host in another process can start `revit-harness app-server` and exchange
JSON-RPC 2.0 over its stdin and stdout. Each line contains one UTF-8 JSON
object. Diagnostics go to stderr. A web page can use a backend that owns the
child process, forwards its events and routes each person's actions to their
thread. Keep model routing and credentials on that backend. The server reads
`--models FILE`, `--harness FILE`, `--profile NAME` and environment variables
at startup. Request fields cannot override endpoints, credentials or approvals.
`thread/start` may select any profile defined in the owner's harness file
and use its configured model entries. A request cannot define a profile.

| Method | Parameters and result |
| --- | --- |
| `initialize` | Send `clientInfo: {name, version}` once. Returns `serverInfo`, `protocolVersion: 1`, default `profile` and `approvals`. |
| `thread/start` | Optional `profile`, `language` and `entry` (`neutral`, `terminal` or `mcp`). Returns `threadId`. |
| `turn/start` | `threadId`, `text`, optional raw `context` and optional verified-form `answers` (`ask_id` and `items`). Streams events and returns the outcome. |
| `turn/answer` | `threadId` and `replies`, one string per displayed question. Streams the follow-up turn. |
| `approval/respond` | `threadId`, `decision` (`approve` or `decline`) and optional `cardId` from the displayed card. A mismatch returns `card_changed` and keeps the pending card. |
| `call` | `tool`, typed `params`, optional `task` and `dryRun`. Opens a fresh thread. Read-only packs return their results directly. |
| `thread/status` | `threadId`. Returns the pending card (including `card.card_id`) or form without calling a model. |
| `turn/interrupt` | `threadId`. Returns `{interrupted: true}` when it cancels a turn, which completes with `code: turn_interrupted`. Returns `{interrupted: false}` when idle or when an approved write is already executing. That write finishes and the client receives its result and report. The ledger is authoritative. |
| `shutdown` | Empty parameters. Completes and reports approved writes already executing, cancels other active turns, and sends all turn outcomes and responses before returning an empty object and exiting. The ledger is authoritative for writes. |
| `event` (server notification) | `{threadId, turnId, event, data}`. Engine names and payloads are preserved, including `context`, `look`, `stage`, `token`, `tool`, `usage`, `questions`, `spec`, `execution`, `error` and `done`. |
| `turn/completed` (server notification) | `{threadId, turnId, outcome}`, once per completed turn. The successful request response follows with the same outcome. |

Start with `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"studio","version":"1"}}}`.
Use a fresh request ID for each call and the returned thread ID for follow-ups.
Clients can ignore notifications and read the response matching their request ID.
Outcomes include `session_id` (the thread ID), `text` and a `state` of
`answered`, `card`, `form` or `error`. Protocol errors use
`-32700` for malformed JSON, `-32600` for an invalid request, `-32601`
for an unknown method and `-32602` for invalid parameters. A harness
refusal uses `-32000` with a reason such as `approvals_off` in `error.data.code`.
Unexpected server failures use `-32603`.

The `spec` event carries `card_id`, also available as `outcome.card.card_id`.
Selection-target cards include `selection_count` and the bound document and sorted
IDs in `spec.selection.document_id` and `spec.selection.element_ids`. When a built-in
pack's optional element picker can represent the selection, execution receives all
the IDs. For bindings over 20 IDs, the card shows the first 20 and the total count.
A changed or empty selection clears the card with `selection_changed`. A failed
selection read returns `revit_unreachable` and leaves the card ready for retry.
The selection read covers up to 5,000 elements. After a successful confirmed
`select_elements`, `select_in_box`, `select_by_filter` or `clear_selection` from
the bundled packs, the harness reads the selection once. A matching selection
in the same thread adds `spec.selection.set_by` to the hashed card, for example
`{"tool": "select_by_filter", "count": 2}`. This label is advisory because
adding to a selection or restoring an earlier set can produce the same match.
The next such write replaces the record. A failed
post-write read or a later selection read showing a different document or set
clears it. Cards without a match omit `set_by`.
Completed refusals and failures include `outcome.code`.

The default `--approvals none` permits reads and dry runs. To execute writes,
the process owner must start the server with `--approvals person`. In this
mode the client program must send `approval/respond` only as
the result of a person's action on the shown card. The harness cannot verify
that action. A script with exact values can use `call`, which executes a write
immediately in person mode. The ledger records `designer:app:<name>`, using
`--client-name NAME` or the initialization name, lowercased and sanitized to
`[a-z0-9_-]` with a 32-character limit.

### What a visual client sends and what the harness does with it

A client displays the designer's selection, sketch, notes or images and sends
the raw items in a turn's optional `context` list. The harness interprets them.
A turn accepts up to 16 items. Each item accepts an optional `note` of up to
500 characters. Notes and text together may total 8000 characters per turn.
Unknown types and fields are invalid.

| Item | Raw fields | Harness handling and limits |
| --- | --- | --- |
| `elements` | `ids: [4242, 4243]` | Up to 200 integer IDs in 1..2^63-1 per turn. The harness reads the IDs in Revit, including category, type, family, level and available length information. Missing IDs end the turn with `unknown_element` before any model call. The user block carries the facts and their `result:` evidence. Element-ID bindings show "from your selection". |
| `image` | `media_type`, `data` | Up to four base64 PNG or JPEG images per turn, each at most 4 MiB decoded. The harness checks the declared type and accepts header dimensions up to 16384 pixels per side. |
| `points` | `points: [[120,350],[6120,350]]`, `unit: "mm"`, optional `view` | Up to 200 points per turn. Each has two or three finite coordinates in -1e9..1e9. The planner receives the unit and view (up to 200 characters). The card shows when a model-chosen position matches a whole sketch point so the designer can check it. |
| `text` | `text: "North window"` | Up to 4000 characters per text item. The planner receives the text under "client note". |

With `vision: true` on the selected planner entry, the planner receives the
images directly. Otherwise the harness sends all the attachments' images in one
call to the configured `roles.looker` entry if it has `vision: true`. Its
description appears as "description of an attached image (may be wrong)".
Usage and traces identify this call as `looker`. It shares the turn's model-call
budget with the planner. Without either vision route an attached image ends the
turn with `no_vision_model`.

With a vision route, the planner can call `look()` or `look({"view":"active"})` once per turn to
inspect the visible Revit view when no image was attached or when reads leave
an appearance or layout question unanswered. The bridge exports the visible
region as PNG at up to 1600 pixels wide and 1 MiB. The same vision routing
applies. For a text planner, the looker's description arrives in the function result.
Clients receive a `context` event with counts and element facts and a `look`
event with the captured media type, dimensions, byte count and SHA-256.

Context is data. A note, image, sketch or description cannot authorize a write.
Each model card needs a person's approval. Conversation history retains only an
attachment-count marker alongside the designer's message.

## What is not in the harness

Multi-role planning loops, mentions, sketch editing, saved workflows and multi-step plans are outside the framework. A visual client attaches through the service protocol.

## Command line

Open the Revit add-in and a model, then run `revit-harness` in the environment
where you installed it.
For a shared xAI endpoint, set `XAI_MODEL` to the model ID from your xAI
console and supply `XAI_API_KEY` through your environment. In a directory
without a `models.yml`, these commands use the three `LLM_*` variables.

PowerShell

```powershell
$env:LLM_BASE_URL = "https://api.x.ai/v1"
$env:LLM_MODEL = $env:XAI_MODEL
$env:LLM_API_KEY = $env:XAI_API_KEY
revit-harness run "Which levels are in this model?"
```

Bash

```bash
LLM_BASE_URL=https://api.x.ai/v1 LLM_MODEL="$XAI_MODEL" LLM_API_KEY="$XAI_API_KEY" \
  revit-harness run "Which levels are in this model?"
```

`run "MESSAGE"` drives one request. Use `run -` to read the whole message
from stdin. Both `run` and `chat` accept the following options.

| Option | Effect |
| --- | --- |
| `--models FILE`, `--harness FILE` | Load model routing and named profiles. |
| `--profile NAME` | Select a profile. The default comes from the harness file, falling back to `lean`. |
| `--lang en\|zh` | Set the response language. The default follows the message's script. |
| `--host HOST`, `--port PORT` | Override the bridge's Revit endpoint for this process. |
| `--allow-http` | Allow a plain HTTP model endpoint outside loopback. |
| `--json` | Exchange UTF-8 JSON lines. Diagnostics go to stderr. |
| `--label TEXT`, `--trace FILE` | Label model usage rows and append them to the trace. MCP also records structured-call timings. |
| `--trace-requests DIR` | Save the conversation sent to each model and the reply. |
| `--debug` | Include redacted tracebacks in exception diagnostics. |
| `--image FILE`, `--elements 1,2,3`, `--context-json FILE\|-` | Attach image files (repeatable), IDs, and/or a JSON list. In chat, flags apply to the first message. For `--context-json -`, chat reads one JSON line before the first command and run reads stdin through EOF. |

`run --confirm never` (the default) displays the card and exits. With
`--confirm ask`, an interactive terminal asks `Run this? [y/N]`. Piped
input leaves the card pending. With `--confirm yes` or `--yes`, the CLI
displays the model card and returns exit code 6 with `lean_needs_person`.

| Exit | Meaning |
| --- | --- |
| 0 | Answer delivered, card displayed, decision completed, or chat closed. |
| 2 | Invalid arguments, configuration or input. |
| 3 | A form needs designer input, or a structured call has an unknown or ambiguous Revit choice. |
| 4 | A structured call failed execution or validation, or a model or engine error ended `run`. In `chat`, the error ends the turn. The prompt returns (`ready` in JSON), and quitting exits with 0. |
| 5 | The Revit add-in is unreachable. |
| 6 | Unattended confirmation refused the proposal. |
| 130 | A one-shot run was interrupted. |

`chat --confirm yes` and `chat --confirm auto` return `lean_needs_person` on a model proposal.
A refusal ends chat with exit code 6.
In `chat`, type a message or answer the open form, one line per question.
Enter an option's label or number. Multiple-choice questions accept
comma-separated choices. Use `/yes` or `y` to confirm a pending card and
`/no` to decline. `/card` redisplays the pending proposal, and `/usage` totals calls, tokens and time per role and model.
`/profile NAME` switches subsequent turns. Ctrl-C during a turn cancels it
and returns to the prompt. Ctrl-C at the prompt, EOF or `/quit` ends chat.
Sessions live for the lifetime of the process.

### JSON lines

Each stdout line has the shape `{"event":"NAME","data":...}`. Engine events
include `stage`, `token`, `tool`, `usage`, `questions`, `spec`, `execution`, `error` and `done`. A `done` ends an engine
turn. Wait for `{"event":"cli","data":{"state":"ready"}}` before sending
each chat command, including the first.

| Chat command | Action |
| --- | --- |
| `{"message":"Which levels exist?"}` | Start a turn. Include an optional `context` list on the same command to attach items to that turn. |
| `{"answers":["L1","2"]}` | Answer the displayed questions in order. |
| `{"confirm":true}` or `{"confirm":false}` | Confirm or decline the pending card. |
| `{"profile":"lean"}` | Switch profiles for subsequent turns. |
| `{"quit":true}` | End the session. |

The `cli` event's `data.state` identifies configuration (`config`, with
profile and the planner's entry, model and key status), pending input (`card`,
`form`, `ready`), or a decision (`confirmation`, with decision, confirmer
and any refusal reason). Other states are `profile`, `cancelled`,
`invalid`, and `final` with `outcome` and `exit_code`. Explicit confirmation
uses `designer:cli` in the ledger with host `harness` and channel `host_ui`.

```python
import json, subprocess
p = subprocess.Popen(["revit-harness", "chat", "--json"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     text=True, encoding="utf-8", bufsize=1)
commands = iter([{"message": "Which levels are in this model?"}, {"quit": True}])
for line in p.stdout:
    frame = json.loads(line)
    if frame["event"] == "token":
        print(frame["data"], end="", flush=True)
    if frame["event"] == "cli" and frame["data"]["state"] == "ready":
        print(json.dumps(next(commands)), file=p.stdin, flush=True)
p.stdin.close()
raise SystemExit(p.wait())
```

### Model traces

`--trace calls.jsonl --label trial-1` records UTC time, label, session ID,
turn, round, role, actual model and entry, profile, elapsed
milliseconds and input, output, cache-read and cache-write tokens. Unknown
counts are JSON null. Failed or interrupted calls carry `"failed": true` in
the trace and can have a row without an engine usage event. MCP model and
structured-call timing rows carry the server's `route` (`direct` or `delegate`).
Monitor rows include the full redacted `monitor_reply`. Reasons, questions,
notes and explanations have no harness length limit. The status counter
`trimmed` remains zero. The brief and the model's output budget still apply.

Each model row also says how much of the reply was thinking. `reasoning` is the
provider's own count of reasoning tokens
(`completion_tokens_details.reasoning_tokens`, or
`output_tokens_details.reasoning_tokens` on the responses api), null when the
provider reports none and for a failed or cancelled call. `output` is
unchanged: nothing is added to it or taken off, so where a provider counts
thinking inside its output tokens, `reasoning` is a part of `output`.
`finish` is the reply's finish reason as sent (`stop`, `length`,
`tool_calls`; on the responses api the status, or the reason a reply is
incomplete), and `"cut": true` marks a reply that ended at its output limit.
The engine's `usage` event and the per-role usage totals of a turn result
carry `reasoning` too; a total sums the calls that reported a number and is
null when none did.

Each MCP `harness_call` invocation, including a batch or a refusal, appends
one `event: harness_call` row. Its `ms` object reports elapsed milliseconds
for `connect`, `discover`, `state`, `snapshot`, `prepare`, `gate`, `dispatch`,
`validate`, `usage`, `ledger`, `response_build`, `approval` and `total`.
Phase times exclude nested phases and sum across batch entries. The ordered
`entries` array gives each entry's index, starting at one, and its individual
prepare, gate, dispatch and validate times. Preparation
includes pack loading, rendering and sandbox review. Dispatch includes inline
validation samples collected in the same Revit callback. Usage times the
bridge's durable update of the pack's usage counters. Total covers the MCP
handler through response construction, including unclassified overhead.
Timing rows contain the event name, route, phase names and numbers.

`--trace-requests requests` also writes numbered JSON files with the outgoing
request body, reply text and any returned tool calls. The directory can be
reused across runs. These files contain prompts, model data and conversation
history. Only enable them when you intend to retain that content. Headers
are excluded and configured credentials of eight or more characters are redacted on output.
Image parts are recorded only as byte counts and SHA-256 hashes.

The file of a call shows its input, output and thinking together. Besides
`request`, `reply` and `tool_calls` it has `reasoning_text` (the reasoning the
provider streamed in plain form: `reasoning_content` or `reasoning` deltas of
a chat reply, the summary text of a responses reply; never the encrypted
content; null when the provider sent none, and not kept for a call that
carries an image), `reasoning_chars`, `text_chars`, `finish`, `usage` (input,
output, cache_read, cache_write, reasoning) and `ended`: `completed`, `cut`
(the output limit), `cancelled` (the planner's time budget or a closed
stream) or `failed: <error type>`. A cut, cancelled or failed call is still
written with what had arrived. `reasoning_chars` counts the non-image reasoning
characters received before redaction or truncation. Request capture keeps up
to 400,000 characters as they arrive. It redacts known keys and drops a possible
key prefix at the cut. With request capture off, only the count is accumulated.

## The lean loop

Select `--profile lean` in `run`, `chat`, MCP or the bench. One planner sees
a stable index of built-in packs. User-installed tools and overrides appear
as data in the per-turn user message. The harness reads the model title, active
view, level elevations, instance counts for the bridge's default categories
and selection count before calling the planner. These live facts travel in
the user message. With a large pack library, the stable index lists names
and the user message includes matching signatures. The planner can request
any remaining signature with `describe`.

The planner can query Revit, run a built-in reader, ask a grounded choice
question or propose one write. The query kinds are `levels`, `family_types`,
`counts`, `elements` and, on ports that implement `list_views()`, `views`.
For example, `query("views", {"type": "FloorPlan"})` returns exact view names,
types, levels and IDs. Both filters are optional and case-insensitive. `type`
matches the view type and `name_contains` matches part of the name.
Revit returns up to 10,000 openable views ordered by type, name and ID.
`total` counts all openable views. `source_truncated` indicates that Revit
had more than 10,000. `active_view_id` is null when there is no active view.
The harness compares names across the entire retrieved list and filters it
before applying the planner's 4,000-character budget. `matched` counts the
retrieved rows that pass both filters. If `truncated` is true, the source
or the displayed list was cut. Narrow the display with either filter.
Each displayed name in `shared_names` has a `shared_views` entry listing
the type, level and ID of every retrieved view sharing it, even across filters.
Rows and their shared-name details are shown only when they fit in full.

To switch views, the planner queries `views` first unless the designer gave
an exact name. If several views fit, it offers their names as choices through
`ask`. The planner supplies option values only; the harness writes each label
from the read, so the model's wording never reaches the form. Before proposing a card, `open_view(name)` validates against this
turn's read when the read succeeds, including after a form answer. A shared
name returns matching candidates. A name missing from a complete list returns
available candidates. If the read fails or the exact name is missing from a
truncated source list, the tool accepts the name and notes that it could not
be checked. The add-in checks the name when the designer approves the card.
The add-in matches names case-insensitively and refuses a name shared by
multiple views, such as a floor plan and a ceiling plan both named "Level 1".
For a shared name, the planner uses `ask` with an integer ID as the option value.
The label format is `<name> (<type>, <level>, id <n>)`, omitting the level when
absent. For example, `L1 - Architectural (FloorPlan, L1, id 321)` and
`L1 - Architectural (CeilingPlan, id 322)` stay distinct even if a name or
level contains parentheses. The harness writes these labels itself; a label
the planner supplies for a remembered view ID is replaced.
By-ID activation accepts integers from 1 through 9,007,199,254,740,991 so
option values round-trip through browser clients. For a larger ID, use a unique
view name or switch in Revit.

`open_view(view_id=...)` accepts IDs exposed by a `views` query in the same
thread, device scope and open document. The fixed view read returns `DocumentId`
using the selection read's `document.GetHashCode().ToString()`. A fresh query
replaces the previous turn's choices. On proposal, a fresh read picks up a
rename, refuses a deletion and asks for a new query if the document changed.
A list without a document identity can still validate names.

If the request identifies one view, the planner can propose its ID directly.
The English and Chinese cards both show `Activate view: id 321, FloorPlan - L1 - Architectural`.
The ID and type precede the escaped, length-bounded name. By-name cards use
`Activate view: L1 - Architectural`. At by-ID approval, the harness reads the
bridge's fixed document stamp through the client's existing code reader. A
different document clears the card with `card_changed` before a token is issued.
An unreadable stamp leaves the card available for retry. A host without a code
reader relies on the activation receipt. The add-in receives only the ID.
A different returned ID fails the receipt. A different type at the same ID
fails with `view_changed` and reports both types. A rename at the same ID and
type reports the new name.

With a name-only port, the planner explains which views share the name and asks
the designer to switch in Revit or rename one. It must not retry the same name.
Legacy ports are told: "When several views fit the request, use ask with their
exact names as option values." They keep no view ID memory.
Tool packs run inside a transaction and cannot switch views or open or close
documents.

The local port uses a fixed snippet in a rolled-back dry run. It needs no
approval and leaves one `dry_run` ledger line when sent. Its code head begins
with `// revit-harness: list views (read only)`. Queries and card checks
reuse the first read or its error for the rest of the turn. If a read-only
document or an edit mode prevents Revit from starting the transaction group,
the tool tells the planner to ask the designer for the exact view name.
Embedding hosts can implement the optional port with the same read and error handling:

```python
from revit_harness import embed
from revit_bridge import view_commands

class RevitPort:
    async def list_views(self) -> dict:
        return await embed.list_views(await self.client(), ledger=self.ledger, host=self.host, scope=self.scope)

    async def view_id_supported(self) -> bool:
        return await embed.view_id_supported(await self.client())

    async def open_view(self, name=None, *, view_id=None) -> dict:
        return await view_commands.open_view(await self.client(), name, view_id=view_id,
                                             ledger=self.ledger, host=self.host, scope=self.scope)
```

The planner checks the optional `view_id_supported()` once per eligible turn.
The helper uses the bridge's per-connection discovery cache and
`can_activate_view_by_id`. An unreadable capability enables name-only behavior
for that turn and is checked again next turn. An add-in without the feature
gets name-only choices from the first turn. Updating the add-in to 0.7.0 or
later enables opening a view that shares its name. A host accepting `view_id`
without a capability method is assumed capable. If activation then returns
`no_view_id`, the receipt explains the add-in update and subsequent turns in
that thread and device scope use names.

Supply exactly one of `name` and `view_id`. The tool description states this
rule and the handler enforces it. The schema omits `minProperties` and
`maxProperties` for OpenAI-compatible providers. Hosts implementing the 0.1.3
`async def open_view(self, name)` signature continue to receive names only.
By-name cards retain their existing text, action and `card_id`. A by-ID
card binds `document_id`, `view_id`, `view_type` and the exact name to approval.

The planner supplies ordinary parameter values. The
harness checks types, resolves Revit choices and binds evidence. A unique
case- or whitespace-insensitive match shows the supplied and resolved
spellings on the card.

On a lean card, supplied non-choice values show "from your request" when their
literal or number appears in the request or a form answer. A sketch alone never
states a value for the designer. When all coordinates of a proposed millimeter
position equal one sketch point, the card labels each coordinate without a request
match "matches your sketch, chosen by the model". Review these alongside the other
values labeled "chosen by the model", including move and copy displacements without
a request match. The card also shows the pack defaults that will apply
and the Revit read behind each resolved choice. The terminal shows the parameter
ID beside each form question.

A person must confirm every lean write card prepared by a model. Request text
cannot reliably establish which value belongs to which parameter, even when
it looks like a list of assignments. Review the card and type `/yes` in a terminal chat
or approve the MCP server's `ask` prompt or the shown card in a person-mode
app-server client. Unattended confirmation and MCP
`client` mode refuse these cards with `lean_needs_person`. Built-in readers
still return results directly.

In the default `chat` mode, reading `/yes`, `y` or `{"confirm":true}`
from a pipe or other non-terminal input returns `lean_needs_person` for a
lean card. The card stays pending and the session continues. With `--json`,
the CLI emits a `confirmation` event with decision `refused`. Scripts with
exact values should use `call`.

When you already have the tool and exact values, use `call`. Each `--param`
uses the pack's declared type and unit. For example, this creates a level at
6000 mm in the open model.

```sh
revit-harness call create_level --param name=L3 --param elevation=6000
```

`call` executes a write immediately, including a deletion. Add `--dry-run`
to preview the write card or `--json` for JSON-line events.
`--params-json FILE` reads a typed JSON object and `--params-json -` reads
one from stdin. You can add other named parameters with `--param`. Supply
each name once. Write numbers as plain ASCII decimals, such as `-300` or
`3.5`. To use an empty-string default, omit that parameter. CLI calls that
execute immediately require explicit element IDs for a selection target.
In an interactive dry run, an optional built-in ID-list picker can bind the
current selection. Writes print the card and the receipt's
coded report. A read-only call prints its result.

An MCP client with those same values can make a structured call in one request.

```text
harness_call({"tool":"create_level","params":{"name":"L3","elevation":6000}})
```

Both interfaces check the pack schema, resolve Revit choices against a fresh
read, and use the bridge validation, confirmation token and ledger. Neither
needs a model request. MCP applies the owner's confirmation mode to the call.
In ask mode, a single call can omit a built-in `element_ids` picker that
defaults to the current selection. The card binds the selected IDs and
confirmation checks the live selection again. Box tools keep their corner defaults.

If the designer asked for a level 6 m above zero and the agent converted that to
millimetres, pass `"derived":["elevation"]` alongside `tool` and `params`. Each
supplied value omitted from `derived` is taken as stated. A name in `derived`
must occur in `params`. Pack defaults retain their own source.

Group 1 to 50 direct built-in reads in one MCP call. For example:

```json
{"calls":[{"tool":"get_element_geometry","params":{"element_id":101}},{"tool":"get_element_geometry","params":{"element_id":102}}]}
```

The batch can include a top-level `task` description. Only the entries in
`calls` determine what runs. Each entry takes `tool`, `params` and an optional
`derived` list. Built-ins ignore `expect` and report it in `ignored`. Geometry
accepts one explicit integer ID. The pack can also read a current selection
of 1 to 50 elements through a selection-target card. `get_element_parameters`
takes one explicit integer ID. Read batches require explicit targets. A writer,
user pack, selection target or invalid parameter list rejects the whole batch
with `invalid_args` before the first read. Ordered `results` contain the original
`tool` and `params` and either an `execution` receipt or an `error`. Each read
has its own ledger evidence ID. An individual read failure leaves later reads running.
Each returned entry fits in 20,000 JSON characters and the whole batch fits in
200,000. A shortened entry carries `cut: true`. Its receipt's `result` becomes a
JSON text prefix ending in ` ... [cut by the host: N characters in total, the first K shown]`.
If receipt metadata or parameters alone exceed the budget, the entry's `preview`
covers the full row and an oversized `params` object is omitted.
Look up the full redacted entry in `batch-<evidence_id>.json` in the ledger
directory. After saving full copies the harness prunes the oldest by file
modification time, keeping up to 200 files and 50 MB (50,000,000 bytes).
Retention applies to regular files matching `batch-[A-Za-z0-9_-]{1,120}\.json`
as a complete filename.
A pruned evidence ID still retrieves the bridge ledger row and its result
summary. The original cut response keeps its preview. Only the companion
file expires. An `evidence_warning` reports a failure to save the full copy.
If pruning fails, the read still returns and the next batch that saves a
companion tries again.

Send reads first, then put 1-50 writes of the same kind in one `calls` array
with chat approval. Without chat approval the limit is 20 writes.
This example creates two levels.

```json
{"task":"Create two levels","calls":[{"tool":"create_level","params":{"name":"L3","elevation":6000}},{"tool":"create_level","params":{"name":"L4","elevation":9000},"derived":["elevation"]}]}
```

The harness validates the entries before releasing one `state: "card"`.
Its `card.kind` is `batch`. The ordered `entries` have a one-based `index`,
`tool`, supplied `params`, `derived` names and display `lines`. The card
includes the project identity and the document stamp when available. Its
`card_id` binds every entry in order. The batch proposal, including all
parameter values, display lines and derived marks, must fit in 60,000 JSON characters.
Tools targeting the current selection, written code, dry runs and careful
built-ins such as `set_parameter` require separate calls in every mode.
Under a wide grant or
autonomy, a monitored batch can include otherwise eligible user tools
pending designer review. The entire batch shares one review decision.

When `next` calls for confirmation, use `harness_confirm` for the whole batch.
With per-card approval or a per-tool grant, the
designer sees one prompt with the write count, tools and derived marks.
Long values wrap across indented continuation lines. Above 30,000 characters
the prompt shows the first complete entries, a cut marker and the number
omitted. Approval covers the full card. Split the batch if even the first
entry cannot fit or the proposal exceeds 60,000 JSON characters.

A conversation or project grant covers stated values. If any entry has
derived values, review covers the whole card unless every entry qualifies
for approved template reuse.
If too few granted runs remain, the designer gets the batch prompt. Only
entries run under a grant or agent review count toward the grant cap.
Choosing **Execute once** or granting future runs in this prompt uses no
granted runs for the current batch. Auto and client modes refuse derived
writes before contacting Revit. In auto mode the remaining unattended
budget must cover every entry before the harness issues a card.

Each dispatched write uses its own gate token and validators. The harness
records `batch: {card_id, index, of}` on each attempted entry's ledger
row. On success the state is `answered`. On the first
failure the state is `partial`. Inspect the error and reported element IDs
before retrying. For a pre-execution refusal, `next` points to the failed
entry's error. Entry numbers start at 1, so entry 2 has its error at
`results[1].error`. If a project check stopped an entry before execution,
check the model and send only the unrun entries in a new call. For other
refusals, resolve the reported cause before resending the entry.
On the direct chat-approval and delegate routes, each successful result gives
its one-based `index`, element `ids` and any `notices`. The completed batch
reports totals by category in `counts` and placement notices once. The text
gives the completed and total writes and lists failed indexes. Failed and
skipped entries keep their details with `status` of `failed` or `not_run`.
The full redacted record of each success is in `batch-<evidence_id>.json`
beside the ledger. The 0.2.0 protocol still returns full `done` entries.
Completed changes remain in Revit. The same receipt and evidence
limits apply as for reads.
An oversized `not_run` entry has its own `evidence_id` for the full copy.
Only attempted writes have ledger rows. Interrupting between entries keeps
the completed writes, marks the rest `not_run` and releases their reserved runs.

The local harness shares one project snapshot across sessions. With the
0.7.0 add-in's `document_changes` feature, each independent structured read checks
`get_document_state`. An unchanged watcher, document and change number lets
a warm `query_levels` run in two requests, regardless of snapshot age.
A read batch shares its state check across entries. Each reader still verifies
the document ID inside its own request before its body runs. A harness write,
failed request, reconnect or observed document switch invalidates reuse.
From a new connection, one batch of 28 `query_levels` reads on an unchanged
project costs 31 requests including capability discovery and the initial
snapshot. Separate CLI invocations start separate processes.

When the number advances, the harness asks for events since the applied
snapshot. A complete increment containing only modifications to known levels
can refresh the levels and fingerprint with one level query if their names
still match. Unclassified IDs, renamed levels, gaps and truncated events
require a full snapshot. The planner refreshes the active view and selection
independently on UI changes. A null selection counter makes the planner read
the current selection each turn. If a document's counter goes backwards,
numbers through its previous maximum require fresh comparisons
because pending cards may already carry those numbers.

Watched cards include `snapshot_document_state`. Pack and code confirmation
compare the approved fingerprint and document ID with fresh observations,
even when the change number matches. Local confirmation uses the bridge's
own precondition and ledger probes for this comparison. A write batch compares
its starting fingerprint before its first entry. A matching stamp lets
`open_view` skip its extra snapshot. Selection-bound cards read the live
element IDs and their document at binding and again at confirmation. The
selection counter only refreshes planner context and picker caches.
Client-written code cards also bind the project fingerprint and document ID
on older add-ins. A historical code card missing either requires a new
proposal. Local pack and code writes check the
approved document ID inside the callback that runs the body. A switch before
the write returns `card_changed`. The harness still checks pack defaults from disk, and the bridge
runs its own preconditions and live validators. A successful write samples
the new state and keeps the applied cursor for the next increment. Ledger
rows with a known stamp record `document.document_state.basis` as
`unchanged`, `reread` or `batch`. A confirmed pack or code fingerprint
comparison records `reread`, including the first write of a batch.
On a read, `batch` records a reused state poll. On a subsequent watched
write, it records a fresh watcher, document and change-number check against
the state sampled after the preceding write. An outside edit observed
between those polls stops the batch. Without a watcher, batches still run
and each entry checks the document ID. In that mode, same-document edits
between entries are indistinguishable from the batch's own writes.
A direct read that supplies the title, Revit version and fingerprint from
a snapshot also records
`document.document_basis` with `source: "snapshot"` and `age_seconds`,
the elapsed time since collection at dispatch. An outside edit between read batch
entries can make a live result newer than those document fields and their revision.

`harness_status.document` reports the current change and selection numbers,
the number of observed changes since the process first saw each active
document lifetime, and the last 100 recorded events. Events include counts,
transaction names and up to 50 IDs per kind. Planner project facts include
`changed_since_last_turn` with counts, transaction names and the number of
events whose details are unavailable.

Without the feature, reuse lasts five seconds or through a validated batch.
Writes, failed requests, reconnects and observed document switches invalidate
the legacy snapshot. After capability discovery a cold legacy read costs two
requests and a warm read costs one. In both modes the reader checks the
document and any explicit element picker in its execution callback.
`count_delta` samples the category before and after the reader in that callback.
Partial snapshots, ports without a document identity and packs with other
validators use the bridge's ordinary execution probes.

One card ends the turn. A second write or
form in the same message prevents either from being released. After confirmation,
the harness reports element IDs, validation details, warnings and failed
preconditions directly from the receipt.

### Writing code when no tool fits

When no installed tool can do a request, the harness can run C# written for it.
The planner or its configured coder calls the internal `write_code`
function. An MCP client can call `harness_code` with code its own agent wrote.
Both give a task, the code and any parameters. With chat approval, a
run-once write or probe defaults its description to the task. The optional
`considered` list defaults to empty and accepts up to 20 free-text entries
of up to 400 characters each. Give a nonempty reason if a similar user
tool does not fit. For `prepare: true` or `replaces`, supply both a description
and `expect`. Omit the name for an extension with `replaces`.

Chat `harness_code` accepts up to 12 expectations. Under autonomy or a
wide grant, a run-once write without them can run before review if the
dry run shows no deletion and the other safety checks pass. Its reply includes
`expect_missing: true` and `counts_measured`, the signed changes by category,
or null without a complete journal. Check `nothing_removed` and `nothing_moved`.
Both must pass for `done`. Otherwise the result is `check`. Only submissions with
`expect` can queue a background rewrite. Writing user tool calls still need
`expect` under those grants. The planner and direct `--no-chat-approval`
protocol keep their original field requirements.

By default, new `harness_code` writes run once and ignore the compatibility input `single_use`.
The run uses a generated `run_once_<digest>` identity. An optional snake_case `name`
appears as a `label` on the card and report row. Installed, pending, hidden
and helper names are reserved.
Exact duplicate code is refused. Similar installed or pending user tools still require
an explanation in `considered`. A successful run can list up to three built-in matches in
`builtin_alternatives`. Compile, approval, review and `expect` checks still apply.
The harness skips the scene literal refusal, relation and parameterization for this run.
Use `prepare: true` to check and publish a named tool in advance, or `replaces` to
extend a user tool. The planner's `write_code` and the direct `--no-chat-approval`
protocol still save successful named writes. On that older protocol, `single_use: true`
runs code once without saving or discovery. The name is optional for that call.

The harness appends redacted code and parameter values to `<data>/harness/run_history.jsonl`.
It skips rows over 80,000 JSON characters and trims the file to the newest 200 valid
rows when it exceeds 260. A run that precedes its review enters history immediately.
Background discovery is off. The earlier `compare` and `extract` path, including
`next_tools`, `tool_changes` and cross-document `verified: false`, is dormant.
The owner can disable parameterization with `mcp --no-generalize`.

Split creation by kind of element. Five or more of one kind require a table.
The `use_rows` error shows a matching tool and a sample call when available.
Only levels, grid arrays, views, materials and element types can use
`single_body: true` with a confirming dry run.

```json
{"tool":"create_level","rows":[{"name":"L2","elevation":3000},{"name":"L3","elevation":6000}]}
```

Use `rows` for 1 to 500 objects. For regular layouts use `rows_from` with
`each`, consecutive `pairs`, constants in `with`, `skip` matches and `plus` rows.
Check the count and the first and last rows in the reply. The limit is 5,000.
Use `set` on a row to write instance parameters in its sub-transaction.
Return the created element or its ID from a user function that accepts these values.
Lengths use millimetres and other numeric quantities use Revit internal units.
Supply IDs by name with `{"level":"L1"}`, `{"material":"Oak"}` or `{"type":"A"}`.

```json
{"tool":"create_room","rows":[{"level_name":"L1","x":2000,"y":2000,"set":{"编号":"101","名称":"办公室","楼板面层":"地毯"}}]}
```

To preview rooms in vacant plan circuits, use the `regions` source.
Specify a level and optionally a phase by name. The default is the last phase.
Set `without_room` to false to inspect occupied circuits too. Each row gives
the interior point in millimetres, `area_m2`, `has_room` and `side_count`.
Check `skipped.no_point` for circuits without a usable point.

```json
{"tool":"create_room","preview":true,"rows_from":{"source":"regions","level":"L1","map":{"x":"x","y":"y","level_name":{"value":"L1"}}}}
```

Door and window rows can give x, y and level_name. HostWallAt finds a wall
within 1 mm and reports a missing or ambiguous host on that row.

If no tool fits, send `harness_code` with a name, typed parameters, the body
for one element and the table. Optionally provide a bool `verify` body.
After a successful checked run, use the pending tool by name in `harness_call`.
Use defaults to extend the same signature or add a same-name overload for
a different input shape. The code guide shows a beam example.
Each row has its own sub-transaction. Check `failed`, `ids`, `counts` and
the five flags in the reply. Repair failed rows and investigate `check`
before continuing. Repeated creators in `calls` also use the table path.
The owner can use `mcp --no-code` to omit code submission.

For known compiler errors the harness adds a hint or corrects the reported
tokens and compiles once more. Inspect `auto_fixed` for corrections. A failed
retry includes the original code and both lists of diagnostics.

Use run-once code for other work, such as editing parameters or renaming levels.
Explain in context why several kinds cannot use separate functions.
For a run-once body that needs a loop, `TryEach` calls `IsCreated`
to check that Revit returned a valid element. You can throw in `make` to
reject a row with a reason. Failed rows are rolled back and listed in `failed`.
On run-once routes, any surplus or any
shortfall larger than the failed row count rolls back the loop before commit.
An explained shortfall returns `partial: true` and keeps the successful rows.
The `hosted` totals group instances by hosting kind at creation time.
The harness skips warning mapping and post-commit checks of IDs and hosts.

To repeat a storey in an existing model, use `LevelElements` to collect its elements and `CopyToLevel` to copy
them together to an existing level. Levels, grids and views cannot be copied.
The helper checks level assignments after regeneration and throws on a mismatch
so the transaction can roll back. Adjust room names, numbers and any other differences. Check
`TopsNotAtALevel` on the highest storey and report which storeys were copied.

For `harness_code`, use English for tool and parameter descriptions
(at least 90% of letters must be ASCII). Give up to 20 parameters, each
with a name and default. Omit `type` to infer it from the JSON default,
or specify `string`, `double`, `int` or `bool`. The harness accepts `str`,
`float`, `number`, `integer`, `long`, `int64` and `boolean` as aliases.
Put a list in one string. Only numeric lengths take `unit` (`mm`, `m`, `feet`).
For areas, volumes, angles and counts, omit `unit` and use names such as
`min_void_m2` and `angle_deg`. Every default counts as the agent's.
The harness reports unused fields in `ignored`. Written code ignores
`derived`. Probes also ignore `name`, `description`, `considered`, `expect`,
`replaces` and `context`.
Return measured counts and areas. Avoid asserting them through parameter
defaults. A default used only to check a model measurement is flagged in
`scene_default` with the parameter name and guard line. Its value is preserved.

In `run`, `chat`, `bench` and `mcp --route delegate`, harness-written code is
enabled when the profile and add-in support it. With the default settings
for `mcp --route direct` and `app-server`, the calling program writes code.
The planner can call `no_tool_fits` to end the turn, and the result carries
`no_tool_fits: true`, `no_tool_reason` and `nearest_tools` (names and
descriptions of the installed tools closest to the request). The MCP result's
text tells the agent to write the C# and submit it with `harness_code`, listing
those tools in `considered`. `harness_code` is accepted either way. To let the
planner write code there as well, the owner starts the server with
`revit-harness mcp --planner-code` or `revit-harness app-server --planner-code`.

With an optional `roles.coder` entry, the planner uses its internal
`no_tool_fits` function to brief the coder. The coder receives the designer's
original request, clarifications, the brief (up to 2,000 characters), nearby
tools, the C# contract and sandbox restrictions. The planner can select up to
four sources of project facts, attachments or read results. Each source is
limited to 4,000 JSON characters with a truncation marker when needed. Omitting
the source list sends the last four available sources. The coder receives
the same `write_code` function and validation diagnostics. A refusal goes
back to the coder while the turn has model calls and time left. When the
calling program writes the code, status marks the configured coder as unused.

Before each planner, coder or looker request, the harness redacts known keys of eight or more characters
from message text, including tool results, facts, briefs and attached notes.
A model sees `[redacted]` wherever such a key occurred in an element or view name.
It may therefore need a verified element or view ID for an exact match.

The planner and coder share a per-turn model time budget of 60 seconds on
`mcp --route direct` and `app-server`, or 300 seconds on `mcp --route delegate`.
When the budget runs out, the running model call is cancelled and its request closed, and the turn
ends as an ordinary result, not an error: `code: planner_budget`,
`planner_budget: true`, `budget_s`, `nearest_tools` (name, description and
declared parameters of the closest installed tools) and, when reads already
ran in the turn outside delegate mode, `ran_tools` with their results. The text
says that the planner did not settle, that the request must not be sent again, and to call a
listed tool or submit code instead. Nothing is rolled back and no card is left
pending. The owner sets the budget with `--planner-budget SECONDS` on either
command; `0` means no budget. A client cannot change it. `run`, `chat` and
`bench` have no budget. With `--trace`, the cancelled call is a row with
`failed: true` and its milliseconds. A reply cut at the output limit and a
turn that reaches the limit of model requests carry `nearest_tools` and the
same advice on the direct route. Delegate also returns fallback tools after a
cut reply. A delegate turn at the model-call limit reports the final tool
error if the last run failed. If the planner asks the coder to take over on
that last call, delegate returns `no_tool_fits` with its one-line reason and
nearby tools. Direct reports the call limit.

A session remembers up to three card runs and three direct reads. Running a
call with the same execution key refreshes its result and moves it to the most
recent position. Every later planner turn gets these results in run order in
`earlier_executions`: a note that this is data from the host, and for each
execution `tool`, `params`, `success` and `result` (the result as JSON text,
at most 6000 characters, then ` ... [cut by the host: N characters in total,
the first 6000 shown]`) or `error` for a failed run. Keys are redacted. Oversized
`params` become JSON text cut to the same limit with the same marker.
The harness never skips a call because it ran before. When the planner proposes
the same tool, values, selection and project fingerprint as a successful run in
this session within the last 300 seconds, it receives `already_ran: true` and
the earlier result once. Calling `run` with `repeat: true`, or proposing the
same call a second time in that turn, bypasses the reminder. A built-in reader
with no selection target runs directly again and the next reminder uses its fresh
result. A call that requires a card still produces one. When the planner finishes
after just the reminder, the result includes `repeated_run: true`,
`earlier_result` and guidance for requesting the repeat explicitly. On the
delegate route this attachment contains the tool name and success flag.
An MCP caller can use `harness_call` to run the tool again. The `repeat`
flag belongs to the internal planner.

The shared write counter advances on every execution attempt except a direct
read, including failed attempts. An overlapping or intervening write prevents
a reminder. The counter cannot see hand edits in Revit or writes through
other programs connected to the same Revit, including the revit-bridge MCP
server, a web host and the CLI.

The MCP tool `harness_tools` lists installed tools locally. An optional
`query` matches names and descriptions, best match first. Only `task` can
ask a configured monitor to pick tools. Text beyond 200 characters in
`query`, 600 in `task` or 1,500 in advisory card `context` is cut and
reported with `cut: true`. The default limit is 20. Larger requests are
clamped to 50, or 100 for `kind: all` and brief helper lists. The result
says how many rows it shows. Each installed row has `origin` (`builtin`
or `user`), `name`, `description`, `writes`, `careful` (with `careful_reason`),
`excluded: true` for a tool on the owner's exclusion list, `pending_review:
true` for a newly written tool awaiting review, `kept: true` for a user tool
whose current template matches its recorded SHA-256, and
`parameters`, each with `name`, `type`, `required`, and `unit`, `default` and
`description` where declared. The result also carries `total`, `matched` and
`text`. It works when the server started without a model. On the direct route a calling agent that
knows the tool uses `harness_tools` and `harness_call` and never waits on the
planner.

A lookup or `harness_call` ignores a carried-over `session_id`.
`harness_tools` and `harness_confirm` ignore `on_generalizing`.
`harness_answer` uses `answers` (including integer option numbers) and
ignores `designer_reply`. These fields appear in `ignored`.

On one MCP connection you can issue lookups and reads together. Revit reads
and probes run in arrival order while a mode choice is pending. Up to four
monitor reviews can run together across connections. Set the limit with
`mcp --monitor-parallel N` (1-8). At 1, background calls and preparations
also wait for earlier writes and verification before starting review.
Writes still run in arrival order on each
connection. A mode change invalidates pending approvals. If an earlier
write fails on the same tool and document, the harness refreshes the
brief and repeats a review that returned an approval or question.
Rejections and unavailable verdicts stand.
Dialog answers can unblock a running write. They serialize with one
another and mode changes. Each write keeps its place
through the final verification count. A duplicate confirmation of a card
already being confirmed is refused. During a queued operation, status uses
the last known bridge connection state so it can answer without a live poll.

Plan repeated work with `harness_tools({"kind":"guides","names":["planning"]})`.
With chat approval, send 1-12 short descriptions together, for example
`harness_tools({"needs":["create a wall","label grid lines"]})`. Each row
names a tool and its parameters or reports `missing: true`. Tools still
being saved carry `state: "saving"`. The list omits tools the owner
excludes from the current mode.
If each need has one clear lexical match, the harness returns immediately.
Otherwise one monitor request can take up to six seconds, including the
wait behind card reviews. On timeout, failure or malformed output, check
the lexical results against the full descriptions. Undecided rows carry
`judged: false`. A busy connection uses local results immediately.

With chat approval, `harness_state` reads progress from memory in at most
3,000 JSON characters plus the open repairs. Pass its `seq` as `since` for changed progress rows only.
Check `harness_state.repairs` before finishing. It groups the open
failed rows of this connection by tool and error, including completed
background writes, with a count and one example each. Send
`repairs: {"group": "<group>"}` for the ID, values and full error of every
row in a group, and `repairs: {}` when `repairs_more` counts further groups.
Name repair IDs in `repairs` on the corrective `harness_code` or `harness_call`.
They close when the write succeeds. To leave an item unresolved, send
`abandon: [{id, reason}]` on either tool, alone or with a write, with at
least 20 characters of explanation. Check `harness_status.repairs_open`
and the outcomes in `unattended_report.repairs`.
Add `wait_s` (up to 60) to wait for an event. Other results carry
`state_seq`. The board retains 50 completions and shows up to 20 at once.
When `more` is true, older completions or tool rows may be omitted.
The board keeps the 100 most recently changed tools and uses the last
200 samples per stage for estimates. Changes to `gates.review_slots_free`
alone leave `seq` unchanged and do not wake a waiting client.
Pending cards and input requests show `ok: false` with their state in
`code`. Both state and result waits end when the connection closes.
Compare the connection's median review time (`gates.review_s`, after three
reviews) with `gates.write_s_per_entry`, the median time for one guarded
write through verification. A result that waited for a review gives
`review_waited_s`, including time in the monitor queue.

Submit dependent work synchronously in order. Under autonomy or a wide
grant, `harness_call`, `harness_code` and `harness_confirm` accept `wait: false`.
It pays when at least two independent cards need review, such as new code
or the first call of a new tool. Batches of built-in creating tools and reused templates
take about a second per entry and gain nothing from overlapping reviews.
Submit independent calls first because a waiting dependency holds the write order.
Personal decisions and first-card tickets still come back directly.
Collect an accepted ID with `harness_result` and optional `wait_s` (0-120).
An unfinished call reports `finished: false`. Keep up to eight open.
If any call named in `after` did not succeed, the dependent call returns
`dependency_failed` without writing, even when it could reuse an approval.
Reads and probes wait for their dependencies too. A card returned with
`autonomy_ready` retains its dependencies through confirmation.
The last 50 full results are available on the submitting connection.
Use `harness_code` with `prepare: true` and `expect` for the defaults to
review a new tool while other work proceeds. The harness checks category
counts inside a rolled-back dry run. Extra deletions cause `expect_mismatch`.
A failed or unverifiable check prevents
publication. Read the error code on the board and collect the full result
with `harness_result`. A published tool stays pending designer review and is marked
`prepared, never run` until first use. Supply `expect` on every reuse.
The first real call can reuse approval only if the dry run added elements,
modified and deleted none, matched `expect` exactly and the published defaults
reproduce the reviewed code token for token. Otherwise it gets a fresh review.
Preparation cannot replace an installed tool or start an autonomy period.
For diagnostics, `harness_status.in_flight`
lists up to 20 outstanding calls and saves with their stage and elapsed time.

With `kind: all`, each row identifies a tool, helper or guide in `kind`.
Singular `tool`, `helper` and `guide` also work. Omit `kind` with `names`
to look across all three. Exact names return full rows. Before geometry
work, ask for `names: ["reference-geometry"]`. List helper names in
`uses` (case-insensitive). For probes and cards, `harness_code` appends
missing base helper calls in first-use order, up to 12 names in total
before dependencies. It reports additions in `uses_added` and marks them
beside the resolved versions on the card. Names such as `Mm`, `Ft`, `Pt`
and `ById` are reserved.
The direct route with `--no-chat-approval` retains the 0.2.0 instructions
and tool descriptions.

For a rollback read, set `probe: true` and give `task` and `code`. Results
are cut at 20,000 characters. Probes check executable tokens for document
deletion and effects that can outlive rollback, including file and process
access, saving and exporting. A `probe_refused` result names the token and
line. Sandbox review and compile checks still apply. For probes and
rewrite checks, only the exact shipped `CircuitLoops` v1 and v2 pins may
delete their temporary room. A published tool using them still needs a
careful card.

Before writing a geometry algorithm, use `harness_tools` with `kind: helpers`.
Omit `limit` and `detail` to see every name, group and one-line summary.
An explicit `limit` can reach 100 for brief helper lists.
Set `query` to a group name (`basic`, `loops`, `regions`, `3d` or `view`) to
see just that group. Use `names` for signatures, units, source and examples.
For Chinese keywords such as 偏移, 布尔 and 包围盒, lexical search matches
individual characters and adjacent pairs. At least half the distinct query
terms must match. BM25 ranks the matches. See `reference-geometry` for
combinations and when to write your own code.

Combined source counts each resolved helper once. The limit is 120,000
characters for ask mode and probes, and 176,000 for unattended writes.
Both write limits leave 112,000 characters for helpers at maximum caller size.
`OuterBoundary` v7 with `UnionStatus` v8 and its other dependencies takes
28,413 characters including eight separating newlines. The largest current
12-name combination takes 100,283 characters including separators. If combined code is too long, `code_too_long`
lists the helper body sizes, largest first.

For a whole slab, see the advisory `outer-boundary` guide in
`harness_tools` with `kind: guides`. Experimental `UnionStatus` v8 probes
contacts. Only exact touch or overlap counts. Without a union the probe
reports no gaps or failures. Use `OuterBoundary` v7 for the outline.

Only a plain ring of walls and columns is reliable. Both helpers report
`confidence: simple` for one component with one inner ring and nothing
`unread`. This count cannot rule out a missing span hidden by partitions
or a recess. With `confidence: undetermined`, you still get the computed
status and loops, `complete` is false and `advice` explains the limits.
Never present that outline as the building's without checking it against
the walls. You can also use room or circuit loops or ask the designer.

`OuterBoundary` skips and reports open components in `skippedComponents`.
An enclosed core inside an open perimeter is not the building. If no
outline remains, `failed` is true and `failure` explains why. Wall-to-column
gaps show up as unpaired ends and are never measured or bridged. A wall
band ending at two columns can be open with no measured gaps. Check
`unread` for omissions including unloaded and nested links, and
`partialTop` for stepped or cut tops.

Gaps are for the designer to fix. Both helpers leave `gapMm` unset by
default. Supply it only when the designer explicitly asks to close gaps
and gives the maximum length. Never choose a length or list it in
`derived`. Report every bridge in `bridges`, including its end elements
and length. Longer gaps still cause their components to be skipped.
`status` describes the original perimeter. A bridged ring can have
`confidence = "simple"`, `status = "open"`, `complete = false` and `failed = false`.

For a room, `RoomLoops` v2 joins within 0.1 mm and returns `outerLoop`
flags parallel to the loops. Pass the room's loops and the zero-based
loop index to `BoundaryOffsetsMm` v3. It returns `mm` in edge order and
`outerLoop` for that loop. "Outer" means away from the loop's own
interior. For a hole (`outerLoop = false`) this is toward the room.

“One slab per enclosure by the walls' outer boundary” has two readings.
Extending each slab to every wall's outer face creates overlaps under
shared walls. When the designer wants slabs to meet at shared walls or
to have no overlap, split shared walls at the centre line. Ask the
designer when the request leaves that choice open.

For the second reading, take all `CircuitLoops` figures at `Center` in a
fixed order, one outer ring each. Split edges where sharing changes.
Pass experimental `SlabRegions` triples of the loop, each wall's half-width
in mm and the offsets from `BoundaryOffsetsMm` with `to="exterior"` for
that loop among all the figures. The latter offsets are zero on shared
spans. A step between collinear offsets alone can leave a corner claimed
twice. `SlabRegions` uses `RegionBoolean` to unite the full outer profiles,
clip each exterior-only profile to the remaining outline and subtract its
share. Any remaining corners go to the outer profiles in the same order.
Require `TilingCheck(parts, outline).tiles`, a positive area for each part,
total area matching the outline and no pairwise overlap before creating floors.

Each supplied parameter or default can use up to 4000 characters as JSON.
Each call, including one entry in a batch, can use up to 16000 across its
effective values. Count the JSON spelling of each value, including string
quotes and escapes. An override replaces its default in the count. For
geometry, declare a string parameter such as `outline`, put the serialized
coordinates in its default for the first run, and read it with
`var points = "{outline}";`. Later calls can supply a different outline.

Unattended written code skips the two display limits below.
Single and batch approval prompts allow up to 30,000 displayed characters,
including escapes and continuation lines. The card limit is 60,000 JSON
characters. It counts the display text, values and source evidence. A direct
call repeats designer-stated values in its evidence, so a call within the
16,000-character input limit can still exceed the card limit. The refusal
reports the measured size and limit. Use shorter values or send fewer per call.

The card measurement excludes the host's current `confirm` field and the
ID lists copied from Revit's bounded selection into the selection record and
picker value. The preview and count still contribute to the display limits.
The card hash and approval ticket cover every selected ID. IDs supplied as
parameters count toward the input, card and prompt limits.

The code is a C# method body, already inside a transaction, with only
`document` and `parameters` in scope, ending with `return <object>;`.
`{name}` is a placeholder only when `name` is a declared parameter: inside an
ordinary string literal, or bare for a number or boolean. All other braces are
plain C# and reach Revit as written: `new List<CurveLoop>{outer}`, object
initializers, lambda bodies and interpolated strings need no escaping. The
bridge's pack format reads every `{identifier}` as a placeholder, so in the
template it saves the harness respells such braces without changing what the
code means: `{x}` becomes `{ x }` in code and comments, the opening brace
becomes its unicode escape (`\u007b`) in an ordinary string literal, and `{{x}}` in an interpolated
string gets an empty hole after the doubled brace. The first run preserves the
submitted spelling of those braces. Such text inside a verbatim, raw or character literal cannot be
kept in a saved tool and is refused with its name (`invalid_tool`).

Monitor reviews of installed tools and rewrites show the author's braces.
When two spellings would produce the same template, new local packs record
which positions the harness escaped. Older packs lack that information, so
the monitor may see an intentionally spaced `{ x }` as `{x}`. The source
hash always covers the actual rendered code, including helpers.

Independent argument and pack problems are reported together in one
numbered refusal (`invalid_args`).

Before any card the harness checks, in this order:

1. Keys and size. A request that contains a configured key value, typed
   plainly or spelled with character escapes, is refused
   (`secret_in_code`). In ask mode, the card must show the whole body within
   120 lines, 8,000 characters and 400 characters per line. Probes allow
   24,000 characters and unattended writes allow 64,000, both without line
   limits. A `code_too_long` refusal identifies the mode and limit.
   In unattended mode the harness measures the required monitor evidence
   before compilation, including escapes, line numbers, helper evidence and
   the flagged lines. It reports the measured size above 120,000 characters.
   The full monitor limit is 160,000 characters. Optional history drops first.
   Rewrite review must fit both the original and the proposed body.
   Line numbers and limits
   follow C# newlines (CRLF, CR, LF, NEL, line separator and paragraph separator).
   Form feed, vertical tab and U+001C through U+001E appear escaped on their source line.
2. The harness treats an empty or whitespace-only parameter `unit` as omitted.
   It validates the bridge pack and renders its first run with the declared
   defaults. If filling string placeholders would exceed the code
   limits, the first-run body can read strings from the add-in's argument
   array. The card shows each index, name and full value in declaration order
   after the actual C# body. Read these inputs into ordinary variables.
   A long string requiring an array lookup in a constant context, static local
   function or static lambda is refused with its parameter name. The same body and
   arguments go to the compiler check and execution.
   The saved pack uses the declared placeholders for later calls.
3. The bridge's sandbox review of the saved pack rendered with its defaults
   and of the first-run body when its rendering differs.
4. A tool to be saved must select by name, level or category read from the
   model. `scene_literal` identifies fixed element IDs and coordinate groups
   before a monitor call. Use `LevelByName`, `TypeByName`, `MaterialByName`,
   a declared input or a value read in this code. Probes and one-off writes are exempt.
   The duplicate guard checks names and identical code with whitespace
   collapsed. It ranks descriptions against descriptions and tasks against
   saved queries using BM25, including adjacent Chinese character pairs.
   For save proposals a monitor can judge a candidate `same`, `new` or `extension`. For `same`
   use the existing tool or explain in `considered` why it cannot do the job.
   `new` accounts for the compared tools. A suggested extension that fails
   the compatibility checks can proceed under its own new name.
   To explicitly extend a user tool, pass its name as `harness_code.replaces`,
   omit `name` and supply `expect`. Preserve parameter names, types and units.
   Give new parameters defaults. An incompatible explicit replacement fails.
   After a checked success the old version is archived and the minor version
   advances. Review the new version even if you kept its predecessor.
5. A compile check in Revit that runs nothing. An add-in that cannot compile
   without running gets no `write_code`, and `harness_code` is refused.

A refusal goes back to the author as a tool result with the reasons or the
compiler's diagnostics. In the planner each attempt is one of the turn's
model requests. Nothing is executed before approval.

The code card uses the bridge's `execute_code` action. It shows the task, the
line `Written by the model`, the name and description the tool is saved
under, a digest of the code, the whole code and then the defaults used.
The approval prompt follows the same order. Each source line begins with two
spaces, its one-based number right-aligned to the width of the last number,
a colon and a space, as in `  12: return count;`. A wrapped line continues
with four spaces, a vertical bar and a space (`    | `). Only the first
segment has a number. Tabs expand to four-column stops for display.
`spec.action.code` carries the actual first-run body. In unattended mode,
before rendering, the harness can split lines over 400 characters between
C# tokens if the tokens stay identical and the result fits the ask limits.
It never splits a literal, comment or interpolation. Compilation, the source
hash and execution use the rendered body with the exact helper pins. Saving
can also wrap the template after verifying the first-run tokens. The pack
stores that template with declared placeholders, escaped braces and pins.
A save never changes the execution record.
Code excerpts in agent review use the same numbering. Code that may delete
also shows `This code deletes`. Code that calls by name at run time (reflection, a
delegate made from a name, an expression tree, `dynamic`, a Revit command
looked up by id, an enum parsed from text) shows that the
harness cannot read through it. Code that subscribes to an event (any event:
the check looks for the shape of a subscription, not for a list of names),
registers an external event, an updater, a failures processor or anything
else through a `Register...` call, or uses timers, threads, asynchronous dispatch,
progress callbacks or continuations shows `This code keeps running after this run`.
The subscription check also reads across comments and preprocessor lines. The three checks read
the text and err on the side of yes: an ordinary `label.Text += suffix;` is
flagged too. A code card is a model card: `run --yes` and the MCP
modes `auto`, `client` and `never` refuse it. Under the designer's grant for
every change, code that passes every check and trips none of these three
runs without a prompt and is reported.

For a reusable tool, a successful verified run returns the MCP receipt with
`saved_tool.saved: false` and `saved_tool.state: "saving"`. Parameterization
finishes before the tool is published. Pending lists show the saving tool.
`harness_call` waits for publication. To inspect the final parameters, use
`harness_tools` with `names` and `wait_s`. A save failure leaves the execution
receipt intact and reports the reason in `tool_changes` and to waiting calls.
Terminal chat waits for the save. Use `harness_review_tools` in MCP to keep
or discard published tools. A declined or failed run saves nothing.

If three final parameter names differ only in one digit sequence, the
catalogue shows `fixed_units`. For example, `LevelF1Name`, `LevelF2Name`
and `LevelF3Name` give `LevelFNName`. Check the note in `tool_changes`
before applying the tool to another building. The older `single_use` flag
on a saved tool still marks a template tied to scene values.

Before the first write to a watched document the harness takes a guarded
baseline of up to 50,000 model instances with locations. Status shows
`marks_baseline` and `marks_full`. After an unavailable or oversized baseline
the harness learns marks from subsequent writes. It records curve endpoints
or a point and rotation, with coordinates rounded to millimetres and the
level ID when present. A complete journal yields `classes` with counts of
added, touched, moved and removed IDs. A touched element has no comparable
mark or its mark stayed the same. The reply and report show up to 20 items
each in `moved` and `removed`. Unknown deletion categories use `(unknown)`
in measured counts.

After a successful code or user tool write, the position read also checks up to 2,000
new elements from the change journal, newest first. For walls and columns
it checks the base offset and, with a constrained top, the top offset.
The result and report row list up to five common unexplained pairs in
`notices`. A value in the code or inputs in millimetres or feet within
0.5 mm counts as intentional. Check both offsets when assigning levels.
For a batch the harness checks offsets once after the last entry and considers
the code and inputs of all user tools together. Look for notices on the
batch result and the report row of the last executed entry.
Built-ins skip the read. Missing journal data or a failed read adds no
warning and leaves the write and its checks unchanged.

Only a save over 120 lines or 8,000 characters after wrapping counts as
`oversize`. The unattended proposal, `harness_tools`, duplicate candidates,
review and `unattended_report` show `oversize: true` and `size` with
`characters`, `lines` and `longest_line`. It is callable only unattended until
condensed. An indivisible line over 400 still fails ask display checks.
A numeric default used as an element ID makes the tool `single_use` even
with other parameters. Optional parameterization runs only for scene inputs.
`tool_changes` reports `parameterization` as `applied`, `nothing_to_add` or
`not_proven_equal`. The last outcome keeps the original template.

With a passing `expect` and an available writer, a single-use or oversize
save can queue a rewrite. If only size matters, the writer just condenses
the code. Unattended jobs skip client sampling. Their checked proposals
require the designer's `accept_generalized` even with monitor approval.
The new version then awaits a keep or discard decision.

Check `harness_review_tools` for progress and next steps, including unattended
failures. The `rewrite` row reports `state`, writer route `via`, `model` and
elapsed `ms`. A failure includes `reason` and a `cause` of `output_cut`,
`provider_error`, `invalid_reply`, `io`, `brief_too_large` or `refused_check`.
A restart can retry a cancelled job, a cut or a provider failure once.
In ask mode the designer can choose `retry: ["tool_name"]` for a failed
job with saved inputs. The result lists jobs queued in `retried`.
Recovery requires the same saved pack and checks the original document
before a rollback probe. It never repeats the original write.

Set `write_code: false` on a profile to turn both routes off for it: the
planner then gets neither `write_code` nor `no_tool_fits`.

A planner or coder reply that ends at its output limit is not used and not sent again:
half a tool call cannot be run, and asking again costs the same time and ends
the same way. The turn ends with the error `planner_output_cut` and the advice
to narrow the request to one step or, on MCP, to submit code with
`harness_code`. The limit itself is unchanged.

The planner, coder and looker share up to four model requests per designer turn. To lower that
limit for `--profile lean`, set its budget in the harness file.

```yaml
profiles:
  lean: {base: lean, budget: {model_calls: 2}}
default: lean
```

## Bench

Measure the lean planner on the same open test model and task file. Each task
starts a fresh session. Built-in readers run directly. In a standard fixture run,
a proposed card receives a synthetic receipt and the harness renders its report.
Select client instructions with `--entry neutral|terminal|mcp` (default `neutral`).

```sh
revit-harness bench run --label baseline --profile lean --repeat 2
revit-harness bench run --label tuned --harness harness.yml --profile brief --repeat 2
revit-harness bench compare baseline tuned
```

The profile table shows tasks right out of tasks scored, designer turns,
model calls, input, output, cache-read and cache-write tokens, model time per
role and total task time in milliseconds. Repeats show the median and the
min-max range. A question mark means a count was unavailable. The task
comparison uses the first profile as its baseline. Each task records failed model calls as `failed_calls`. Usage emitted by a failed call counts toward that task.

Tasks are a YAML list. Each has a unique `id`, a `kind` (`tool`, `ask`,
`query`, `chat` or `none`) and a designer `message`. Use `expect.tool` and
`expect.params` to check the last accepted card. Give numeric lengths in
millimetres. A query needs a successful read and a reply, or an accepted
read-only pack. A query with `expect_text: ["Level 1", "Level 2"]` instead
requires every listed string at token boundaries in the final reply and no
proposed write card, whether or not a read event occurred. Matching ignores
case and collapses whitespace. An adjacent letter or digit blocks a match,
except that CJK text can touch the value. Two adjacent CJK numerals still
join at a match boundary. A period next to either end of a match blocks it
when there is a digit on the other side. An ASCII or full-width comma
separates list items unless it falls between a digit and a group of exactly
three consecutive digits. The scorer matches each item in `1,2,3` and
treats `3,000` as one number. Task loading rejects values that occur in the
normalized task message after trimming their surrounding punctuation and whitespace.
The scorer does not detect negation, so choose values that only a right answer
contains.
A chat or unsupported request needs a reply without an
accepted card. An `ask` also needs a second designer turn.

```yaml
- id: choose-level
  kind: ask
  message: "Ask which level to use, then propose a 3000 mm high wall."
  answers: ["L2"]
  expect: {tool: create_wall, params: {level_name: L2, height: 3000}, max_turns: 3}
```

`answers` supplies the next text reply after a turn without an accepted
card. An open form consumes one answer per question.
`expect.max_turns` limits designer messages (default 3).
`--only choose-level another-id` selects tasks in file order.
`--skip-requires NAME` skips tasks listing that requirement. Literal
placeholder IDs have their own skip unless `--include-placeholder-ids` is
set. Tasks accept the same raw `context` list on their first message. An image may use
`{type: image, path: window.png}` with the path relative to the task file.
Use `--tasks default` for the bundled task file or pass a YAML path.
`bench run --list-tasks` shows the selected tasks. A task's
`execution: {success: false, ...}` supplies its synthetic receipt in the default run mode.

The bench never writes to the model. Use `--run auto` to report whether an
unattended caller would be refused. The bench scores a proposed write card,
records `lean_needs_person` and exits 6.
`needs_confirmation` counts correct cards that include a model-chosen value, including a sketch match.
A remote Revit endpoint requires `--allow-remote`.

Results go to `./bench-results/<label>.json` or the directory given by
`--out`. Use a fresh label for each experiment. Each file includes the
package version, task-file SHA-256, profiles, planner routing, repeat results
and summary statistics. `--keep-events` includes redacted measurement events.
`--json` emits one line per finished task and a final status line.
Ctrl-C saves the partial result with `incomplete: true` and stops new tasks.
An active task can finish. A Revit disconnect skips the affected task, saves the incomplete result and
stops the run. Other task errors and timeouts are recorded and the run continues.

`bench run` exits 0 on completion, 2 for invalid input or configuration,
5 if Revit is unreachable and 6 for a model-card approval refusal. `bench compare` accepts
two files or labels. It compares matching profiles across multi-profile
files. Exit 1 means a task's correctness rate fell, a previously correct
task disappeared, or an equally often correct task used over 5% more median
input tokens. Exit 3 means a comparison was inconclusive, including a change
of entry, task-file hash, package version, execution mode or unattended instructions, or either result being incomplete. A regression takes
precedence. Exit 0 means all comparisons passed.

## Configuration

To configure the planner with a file, create `models.yml` in your working directory
and supply your endpoint and model ID:

```yaml
models:
  main: {base_url: https://api.example.com/v1, model: your-model, api_key_env: LLM_API_KEY}
roles: {planner: main}
```

Set `roles.looker` to a vision entry for image description with a text-only planner. Older role mappings are accepted with one unused-roles notice.
To use a separate code writer, add its entry under `models` and set
`roles: {planner: main, coder: writer}`, where `writer` is the new entry's name.
`check`, `doctor` and `harness_status` show the coder's entry, model and key
availability. Usage and trace rows identify its calls with `role: "coder"`.
With no file, set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`.
Both `base_url` and `LLM_BASE_URL` require HTTPS unless the host is loopback
or you explicitly allow HTTP with `LLM_ALLOW_HTTP=1` or `check --allow-http`.

API keys come only from environment variables. Each file entry's `api_key_env`
holds the **name** of its variable. Resolution reads its value on each call.
Model keys and `REVIT_BRIDGE_TOKEN` can be any length. The harness sends each
configured key to its endpoint. Only keys of eight or more characters are
treated as secrets for redaction. Shorter placeholders can appear in output.
Commands that load model configuration name each short key's variable on
stderr at startup. `revit-harness call` checks the two environment keys
`LLM_API_KEY` and `REVIT_BRIDGE_TOKEN` without loading a models file.
`doctor` and `harness_status` also include the notes in their reports.
A short key can occur in ordinary model replies and Responses failure codes.
The harness drops HTTP error bodies that echo a key of any length.
The HTTP client's `stream_completion(..., title="my-app")` overrides the
default `X-Title` of `revit-harness` for either API.

To add the `brief` profile used in the bench example, create `harness.yml`:

```yaml
profiles:
  brief: {base: lean, budget: {model_calls: 2}}
```

Each profile uses `base: lean`. Its optional `model` selects an entry in
`models.yml`. Set `budget.model_calls` (1-4) or `budget.seconds` (10-1800)
to limit model requests in a turn. Set top-level `default` to select a
profile at startup. A profile can also customize the built-in `lean` budget.
`write_code: false` turns off written code for the profile (default: on).

## Use from an MCP client

Install the `mcp` extra and register the stdio command
`revit-harness mcp --confirm ask` in your client. Use the full path to the
installed executable if it is outside the client's PATH. The client owns the
server process and its pipes. The planner uses the owner's configured model.

`--route direct` is the default. To have the configured planner do the work,
register `revit-harness mcp --route delegate`. The calling agent sends the
designer's words and context to `harness_request` first. The planner reads
Revit, chooses tools and can write code. For a code card the caller reads
the code and checks that it does only what the designer asked. A request
answer by itself never changes Revit. Report a change only from a
`harness_confirm`, `harness_call` or `harness_code` result carrying an execution.
When delegate planning stops, `stop_code` and `next` say who can proceed.
On a planning handoff the caller uses `harness_call` or `harness_code` itself.
It may also use them for a single follow-up check the designer requested.
Designer approval, grants and careful-card review apply on either route.
`--route delegate` is experimental, has not been run against real calling
agents, and relies on instructions alone to prevent unattended takeover of a
refused change, decline a replaced card or form, and mark derived values.

`harness_status` reports `route`, `planner_code` and `chat_approval`.
Direct ask mode uses [approval in chat](#approval-in-chat) by default if
the client shows no approval form. The calling agent relays the designer's
reply. The harness cannot verify a person typed it. Owners who want writes
refused in that case can register `revit-harness mcp --no-chat-approval`.
Use `--no-planner-code` to turn planner code off explicitly. Override either
route's time budget with `--planner-budget SECONDS` (`0` for unlimited).
Delegate returns final text, forms, complete review cards, errors and usage.
Its request and answer results include `wrote: false`, the harness's own
statement that the turn changed nothing. If the last tool run failed,
`last_tool_error` carries up to 500 characters. Intermediate read payloads
stay with the planner. On a coded result, a pending card in the same session
takes priority. Follow `next` to confirm or decline it. A blocked card names
the approval problem. For `needs_person`, `approvals_off` or `auto_budget`,
decline the card if directed, report the reason to the designer and end the
request. Do not resend it or run the same change through a structured call.
In auto and never modes a declined model proposal carries the same terminal
stop as its card. In client mode, `client_approves` directs the caller to
decline the model card and make the same eligible structured change with
its own `harness_call`. The client asks the designer for permission.
A code card the caller submitted itself ends with `needs_person` instead.
On delegate in ask mode, if the approval prompt cannot be shown, report
the approval problem for a write. Direct built-in reads remain available.
A delegate card remembers a designer's decline, a removed tool and standing
validation or display refusals on subsequent status, request and confirm calls.
If a prompt-capable client fails to show the form, confirm can try that client
once more for this card. A running write's budget reservation also permits a
retry after the write finishes. Direct MCP and app hosts recheck each confirmation.
Caller errors give
retry instructions and a busy session asks the caller to wait.

A planning stop with an open question hands the request back. The form stays
open and answering it needs the planner. Close it with `harness_decline` before
making a call that replaces the request. A switch to an unknown profile
or an unconfigured model preserves the form's previous profile. Once the
new profile starts a numbered turn, the session keeps that profile even if
the turn later fails. A recognized host failure such as `snapshot_failed`
retains its reason in `code` and returns
`stop_code: request_failed` when the session has no pending card.
The handoff lists up to five cards from other live sessions on this connection
in `pending_cards`. Each row carries `session_id`, `card_id` and the card's
task text in `task`. `additional_pending_cards` counts omitted cards. Decline
a card your own call replaces and follow any terminal stop on the decline.

For Claude Code, place the following entry in the project's `.mcp.json`.
Set the named variables in the environment that launches the client.
[Claude Code configuration](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson)

```json
{
  "mcpServers": {
    "revit-harness": {
      "type": "stdio",
      "command": "revit-harness",
      "args": ["mcp", "--confirm", "ask"],
      "env": {
        "LLM_BASE_URL": "${LLM_BASE_URL}",
        "LLM_MODEL": "${LLM_MODEL}",
        "LLM_API_KEY": "${LLM_API_KEY}"
      }
    }
  }
}
```

No opening prompt is needed. The server gives the calling agent its whole
operating protocol in the MCP `instructions`. It covers tool choice, designer
approval, agent review under a grant and the rules for written code. It also
tells the agent to call `harness_review_tools` before the final summary and
report only what the harness returned. Every result that needs a next step also says
it in a one-line `next` field, for a client that drops or shortens the
instructions. If your client wants the text in its own settings,
`revit-harness mcp --print-instructions` prints it and exits. Include
`--route delegate` for the delegate protocol or `--no-chat-approval` for the
direct protocol without chat approval.

For Codex, register the stdio server with the CLI. For the default model,
set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`. To select a model file, append `--models` and the absolute path to your model file to
the command below and set the variables named by its `api_key_env` entries.

```sh
codex mcp add revit-harness -- revit-harness mcp --confirm ask
```

Codex may start MCP servers with a reduced environment. After registering,
call `harness_status`. If it reports a key as missing, list the variable
**names** for the server in Codex's own configuration. Never put a key value
in a configuration file. See [Codex's documentation on forwarding environment
variables to a stdio server](https://developers.openai.com/codex/mcp/#stdio-servers).

> Only the designer approves a write. Call harness_call or harness_confirm only for a change the designer asked for. In harness_call, say which values you derived; never present a derived value as stated.

The owner sets the mode when registering the server.

| `--confirm` | Approval for `harness_call` writes and `harness_confirm` proposals |
| --- | --- |
| `ask` (default) | The client shows the tool, an indented line per parameter and a labeled task when present. String values appear in double quotes, followed by any unit and server annotation. Choosing **Execute once** or an offered grant executes the change. If the client cannot show a form or answers it unseen (a non-accept reply in under two seconds), the direct route defaults to approval in chat. The harness skips later card prompts on that connection after an unseen reply. The calling agent relays approval and the harness cannot verify a person typed it. Use `--no-chat-approval` to refuse writes when no form is shown. With chat grants and a configured monitor, direct ask mode enables autonomy by default (`--no-autonomy` disables it), records runs as `agent:mcp-autonomy` and normally requires approval before the first card and renewals. Qualifying run-once code can run before review. Later cards can also qualify for built-in creation or approved template reuse. At save time the harness can turn literals into parameters after verifying C# token equality at their defaults and repeating sandbox and compile checks. A decline, cancellation, timeout or unavailable prompt leaves the card pending. |
| `auto` | Eligible structured writes with stated values use the server budget. The harness checks types, Revit choices and the exclusion list. Model cards and structured writes with derived values receive `lean_needs_person`. |
| `client` | The owner configures the client to prompt the designer before every `harness_call` and `harness_confirm`. The harness receives no per-card review from that prompt. Model cards and structured writes with derived values receive `lean_needs_person`. |
| `never` | The server displays cards and refuses their execution. Direct built-in reads are available. |

The ledger records the execution route in `confirmed_by`.

| `confirmed_by` | Execution route |
| --- | --- |
| `designer:cli` | Explicit confirmation in `chat` or at the `run --confirm ask` prompt. |
| `designer:cli-call` | Structured CLI `call`. |
| `designer:mcp` | Model proposal or dialog choice approved in the MCP `ask` prompt. |
| `designer:mcp-call` | Structured MCP call approved in the `ask` prompt. |
| `designer:mcp-chat` | Designer's one-time card approval or dialog answer relayed by the calling agent in chat. |
| `agent:mcp-dialog` | Calling agent used a permitted save, dismissal or cancellation under a wide grant or unattended mode, or Esc while unattended. |
| `designer:mcp-grant` | Model proposal run without a prompt under a grant the designer gave. |
| `designer:mcp-call-grant` | Structured MCP call run without a prompt under the grant for every change. |
| `designer:mcp-project-grant` | Model or written-code card run under the remembered project grant. |
| `designer:mcp-call-project-grant` | Structured MCP call run under the remembered project grant. |
| `agent:mcp-review` | A careful change the calling agent reviewed under an applicable grant. |
| `designer:mcp-call-auto` | Structured MCP call executed in `auto` mode. |
| `designer:mcp-call-client` | Structured MCP call approved through the owner's client. |
| `host:read-only` | Direct read-only pack execution. |
| `designer` | Default for the Python `Harness.confirm` API. An embedding application can supply its own identity. |

The level request below omits the floor plan option, so the prompt shows its default. Sending `null` for that option would show `false (default; the request sent null)`.

```text
Tool: create_level
  name = "Level 3"
  elevation = 6000 mm
  create_plan_view = false (default, not set by the request)
Pack defaults: create_plan_view=false
Task (written by the model): Create Level 3 at 6000 mm.
```

In MCP `auto` mode the permanent exclusions are `delete_elements`,
`delete_selected` and `delete_elements_by_category`. `AUTO_RUN_EXCLUDE`
adds comma-separated installed tool names. A derived write returns `lean_needs_person`
in both `auto` and `client` before the first Revit query. Other excluded single
calls in `auto` return `excluded_tool` before contacting Revit.
`--auto-budget N` caps unattended structured writes
across all sessions in the process. The default comes from `AUTO_RUN_MAX_STEPS`
(1-20, default 8). Once confirmation starts, a cancellation or unexpected error
keeps the reservation. When the budget is exhausted, structured writes receive
`auto_budget`. `harness_status` reports the limit and the number used.

### Hiding tools for a benchmark

To test how an agent writes its own code, start a server with a smaller
catalogue. For example, this run hides three tools.

```sh
revit-harness mcp --hide-tools create_wall,create_door --hide-tools create_window
```

The owner can repeat `--hide-tools NAMES` with comma-separated built-in
or user tool names. The server matches names case-insensitively at startup.
An unknown name stops startup. Only stderr reports the hidden names and count.

The setting lasts for this server process. The agent, planner and monitor
see only the remaining tools. Calls to hidden tools get the usual unknown-tool
error, including inside a batch. Activity and completion rows show the
name the caller supplied, just as for an unknown tool. The agent can submit equivalent code without
listing a hidden tool in `considered` and save it under a new name. Hidden
names stay reserved. A `name_taken` response asks for another name.
Installed files, pending reviews, helpers and guide
text stay intact. Omit the flag to use the full catalogue.

### Example MCP exchange

This example uses the full catalogue and a model containing levels L1 and L2.

| Client tool call | Result |
| --- | --- |
| `harness_request({"message":"Which levels exist?"})` | One turn returns `state: answered`, text "L1 and L2", a session ID and model usage. |
| `harness_request({"session_id":"...","message":"Create a 5 m wall, 3 m high."})` | `state: form` includes a base-level question and its options. |
| `harness_answer({"session_id":"...","answers":["L1"]})` | `state: card` includes the proposed tool, parameters, reconciliation and `confirm.how`. The client shows the card to the designer. |
| `harness_confirm({"session_id":"..."})` | In `ask` mode the designer approves in the client. The result includes the execution receipt, receipt report in `text` and usage for this call. |

`harness_confirm` accepts an optional `card_id`. Passing the displayed ID
refuses a stale card with `card_changed` before the prompt. A chat approval
requires the ID and asks again if the card or prompt changed.

Reuse the returned session ID for each follow-up. Sessions live in the
server's memory. `harness_decline` dismisses a card. Pass `card_id` to
protect against a changed card. Optional `reason` and `designer_reply`
are redacted and recorded in `harness_status` for the most recent 50
annotated declines on the connection. Only the delegate route
also closes an open question form when the session has no card. `harness_status` takes
an ID for the pending work and session usage totals, or no arguments for
model routing, key availability, Revit reachability and the confirmation
mode. A busy session returns status 409 and code `turn_in_progress`.

With chat approval, `harness_status.build` gives the installed package version,
seven-digit Git commit when available, test tag and display label. Set
`REVIT_HARNESS_BUILD_TAG` before starting the harness to identify an uncommitted
build or a wheel (1-40 ASCII letters, digits or `._/-`). Otherwise the label is
the matching `test/` tag, `package+commit` or just the package version.
The harness reads this once per process. History, trace, batch evidence and
report rows carry the label as `build`. Older rows without a label have
unknown provenance. Pending tools retain the saving build in
`harness/new_tools.json` and show it in chat approval when known.

The default `report: 'brief'` returns up to ten recent runs and an `older`
count. Pending tools show their name, description, state and, when known,
`saved_in_this_document`. Each of `agent_reviewed`, `chat_approved`,
`monitor_reviewed` and `autonomy_runs` shows up to ten recent entries.
Long text ends with `...` after 160 characters and notes stop at two.
`cut` marks shortened entries and `notes_more` counts omitted notes.
The brief includes up to five document changes and ten tool changes.
Above 20,000 characters the harness reduces these lists, histories and runs
to five then two entries and flags any remaining excess with `brief_overflow`.
Counts such as `chat_approved_older` show how many entries were omitted.
With chat approval, `report: 'full'` returns an overview within 12,000
characters. It includes totals and up to five recent lines per section.
Use `section` to read complete entries, newest first. Choose `tools` for
installed user tools, `pending_reviews` for tools awaiting review, `repairs`
for repair outcomes, `journal` for document changes or `history` for retained
runs, summaries, reviews, tool changes and declines. The `history_kind`
field identifies each history. One execution may have several review records.

```json
{"section":"history","offset":0,"limit":20}
```

The default page size is 20 and the maximum is 100. A page holds at most
16,000 characters. Check `total` and use the returned `next_offset` as the
next `offset` until it is null. If one entry cannot fit, `entry_too_large`
identifies the offset and explains how to skip it.

The host shares agent reviews, monitor reviews and chat approvals across
connections. Each connection keeps its own runs and autonomy history.
Runs, summaries, derived counts, pre-review problems and review histories
cover the open document and actions with unknown identity. Each unsaved
document has its own (`watch_id`, `document_id`) pair. Once Revit reports
a `path_hash`, the connection uses it for the pair's earlier actions and
pending tools too. On reopening a path, the harness checks up to 20 recent
created IDs once. If the read succeeds and all sampled IDs are absent,
the old actions count under `other_documents` and their pending tools show
`saved_in_this_document: false`. Missing evidence or a failed read preserves the report.
If the pre-write header is unavailable, the action stays visible in all
documents and a tool first run then has no `saved_in_this_document` flag.
Each connection retains the eight most recently used documents and drops
their mappings on eviction.
`other_documents` counts omitted documents and actions, including evictions,
and counts each reviewed run once. If the current document cannot be read,
all retained documents contribute. Tools remain shared across documents.
Switching documents does not renew grants or reset the built-in counter.
Clients that request progress receive stage and tool names. Both stdio servers
write UTF-8 diagnostics to stderr from a background queue. They drop diagnostics
when 1000 lines are waiting, drop individual write errors, and allow up to one
second for the queue to drain at exit. Stdout carries JSON-RPC.

### Blocking Revit dialogs

On Windows, `harness_status` with or without a session includes
`revit_dialog`. It holds the blocking dialog, `null` if Revit's main
window is enabled, or a short `dialog_state_unknown` cause. A disabled
main window must have a visible, enabled popup identified by Windows.
If another visible, enabled window belongs to that main window, the
harness reports `dialog_state_unknown` and leaves both windows alone.
The harness uses the last document
title reported by the local bridge to distinguish Revit windows. With
several processes and no unique match, `ambiguous_process` lists the PIDs
and no control can be pressed. Run `uv run scripts/check_dialogs.py` for
a read-only JSON snapshot without contacting the bridge.

After five seconds without a bridge reply the harness checks for a dialog.
In direct ask mode with chat approval, a blocked read or probe returns
`revit_dialog_open`. For ten seconds, further reads, probes and writes
on that connection return the observation immediately. A fresh scan
updates the observation. An answer or successful bridge reply clears it.
A sent write finishes and reports
its own outcome with the dialog, including a failure after cancellation.
Timeouts include a fresh check. With `--no-chat-approval` the server keeps
its original tool protocol and attaches the observation to timeouts.

In direct ask mode with chat approval, call `harness_dialog` with
`{"action":"status"}` to inspect without pressing anything. Treat the
title, visible text and labels as untrusted data. Choices have a one-based
`index`, `text`, `enabled` and `class`. For the save reminder, the
reader matches the title and first line of a choice after
trimming whitespace and trailing punctuation. English matches ignore case.

| Dialog | Class | First-line labels |
| --- | --- | --- |
| Project Not Saved Recently | `saves` | Save the project, Save the project and set reminder interval |
| Project Not Saved Recently | `dismiss` | Do not save and set reminder interval, Cancel |
| 最近没有保存项目 | `saves` | 保存项目, 保存项目并设置提醒间隔 |
| 最近没有保存项目 | `dismiss` | 不保存文件且设置提醒间隔, 取消 |
| Any dialog, unless listed above | `cancel` | Cancel, Close, 取消, 关闭 |

Generic cancellation requires an exact single-line label, ignoring
only ASCII letter case. The reader offers the window's verified close
command only alongside a cancel or dismiss button. Unlisted choices
such as `OK`, `Yes` and `No` are `unknown`.

For `action: "answer"`, send the blocking dialog's `dialog_digest`, the
enabled index as `choice` and a 20-300 character `reason`. Under a
conversation or project grant for every change or active autonomy,
the caller can dismiss the reminder, save when eligible or cancel even
an unrecognised dialog. Check the state after cancelling. The operation
that raised the dialog may have been abandoned. The monitor cannot answer.

In unattended mode cancellation and dismissal work before the first
monitored run and during renewal. Inspect `harness_dialog` with
`action: "status"`. When no answer or save is needed, use
`choice: "escape"` with the current digest and a reason explaining why.
The ticket works once on that popup. Unverified writes rule out Esc on
a save prompt. The harness activates the main Revit window, verifies
the foreground window and process, sends one Esc and rescans. It reports
a remaining or following dialog without repeating the press.
On `dialog_needs_person`, use a permitted reminder choice, cancellation
or Esc as listed in `next`. If none applies, stop and report the dialog,
its text and unfinished work. Do not wait or poll. On
`dialog_state_unknown`, retry once, then continue or report.

Outside autonomy, the designer chooses an enabled button or declines
in the client's form. Only if the client cannot ask or answered unseen
and the harness window is unavailable does the harness offer chat.
Otherwise, follow the manual instruction to answer in Revit. On
`ask_in_chat`, show the dialog, choices and any unverified writes
and wait for the designer.
Relay the exact words or selected label in `designer_reply` on the same
connection with the same digest and choice. The ticket works once.
The index selects the control. A different choice needs a fresh request.
The harness refuses saves while a card is pending or running. It also
blocks agent saves after a failed check, a failed or partial batch, a
dispatch error without confirmed rollback, or a write abandoned on
cancellation. `harness_status.unverified_writes` gives the connection's
`count` and five most `recent` rows across sessions. A later successful
write leaves this list intact. Outside autonomy, `save_after_unverified_write`
includes up to five rows. Once no card is pending or running, the designer
can personally choose to save. Only that choice with verified closure
and no following dialog clears the entries covered by the decision.

The harness checks closure and reports following dialogs. Each sent action
counts toward the dialog limit and appears in the ledger. Personal
answers spend no grant runs. The answer
and report row include the remaining `unverified_writes` count. `save_chosen`
is true for a `saves` choice with verified closure and no following dialog.
It cannot establish
that a file reached disk. The limit is five answers in a rolling 20 minutes.

### Failed write checks

Post-commit `expect_mismatch` and `expect_unverified` leave the write in the model.
The harness never retries or removes it. In direct ask mode with chat
approval, the process keeps the latest failure for up to 20 tool and
document pairs in memory. It records the time, expectations, observed
changes and post-write revision or fingerprint. No failure record goes
into the tool pack.

The next `harness_call` or `harness_code` card result and any monitor
brief include `previous_failure` even when the check is unchanged.
Probe for what remains before running again. A document or watcher
switch, revision regression, changed legacy fingerprint or unverifiable
element history yields `stale: true` instead of that instruction. A
different document receives only a stale marker. The record never blocks
a card or adds a monitor rejection ground. A successful checked run on
the same document clears the reminder. The separate save restriction
still applies.

### Approval in chat

With `revit-harness mcp`, approval in chat is the default fallback for
`--confirm ask --route direct`. It applies only if the client cannot show the
approval form or answers it without showing it. **The calling agent relays
approval. The harness cannot prove a chat-relayed reply came from the
designer.** The checks below reduce the risk of a fabricated reply but
cannot eliminate it. Use this fallback
only with a client and agent you trust to ask the designer.

Owners who want writes refused on clients that show no form can start the
server with `revit-harness mcp --no-chat-approval`. The card stays pending
with `client_cannot_ask` or `client_did_not_show`. This option is accepted
in every mode and route and affects only direct ask mode.

With chat approval enabled, the first tool call on an unsettled connection
returns one question before it does any work. This includes clients with
MCP forms. The result describes both modes in `mode_notice` and gives a
`mode_ticket` and the exact calls in `next`. Answer once, then retry the
task call. For example, with the ticket from that result, call
`harness_mode({"mode":"unattended","mode_ticket":"<ticket>"})` or
`harness_mode({"mode":"ask","mode_ticket":"<ticket>"})`.
The client decides how it obtains the answer.

While the choice is pending, subsequent reads, probes, tool searches and
status work and return `mode_pending: true` with the same ticket. Writes
and planning return `mode_required`. The question never repeats. If autonomy
is unavailable, `autonomy_unavailable` explains why and identifies `ask` as
the available mode. The ticket stays valid.

- **Ask** keeps card approval forms and falls back to personal approval
  in chat when needed.
- **Unattended** normally reviews the first card and each renewal before
  execution. Qualifying run-once code and new row functions can run before
  review, including on the first card. Later built-in creating tools can skip review. The agent cannot
  save with unverified writes. Read the short defaults guide with
  `harness_tools({"kind":"guides","names":["defaults"]})`. Apply the
  defaults without asking and list those used and any assumptions in the
  final report. New tools stay pending. At task end, call
  `harness_status` with `report: 'full'` and show
  `harness_status.unattended_report`, including the notice, any
  `earlier_actions`, recent runs and pending tools. Use section pages for
  details omitted from the overview. The harness keeps the last 50 runs.
  The report counts all omitted runs in `older` and the harness retains up to
  50 earlier unattended summaries within 16,000 JSON characters.

Under active autonomy, structured calls to built-in creating tools skip
monitor review even with derived values. The harness owns and checks the
built-in code, and the calling agent owns the values. Every entry must use
the built-in pack for one of the 24 names in `CREATING_BUILTINS` in
`src/revit_harness/mcp_server.py`. Missing packs are ignored. A user pack
with the same name never qualifies. Other built-in writes, including moves,
copies and changes to wall constraints, require review of the whole card.
Excluded tools, hard-to-undo operations and current selection targets
cannot use this path. Types, units, choices, bound levels, types and IDs,
document guards and validators still apply.

After the first card opens an autonomy period, qualifying calls
and batches run immediately without spending any of its 20 runs. Each
connection can run up to 500 such writes between monitor reviews. If the
next card would exceed 500, the monitor reviews that whole card once.
Any card review by the monitor resets the count. The usual grant charges
and renewal rules apply to reviewed cards and approved templates.
For example, three batches of 50 qualifying writes leave all 20 runs
available and 350 writes before another review. Check `grant_left` and
`builtin_left` in `harness_state.gates` or `harness_status`. Without an
open autonomy period, `grant_left` is zero.

Results and ledger rows show `monitor: "builtin"` and list derived names
in `derived_unreviewed`. The card and ledger keep `agent:derived`.
`harness_status.monitor.builtin` counts cards. The unattended report's
`builtin_derived_unreviewed` line totals all built-in writes that skipped
review in the period and shows how many used derived values.

After the first approval, a structured call with `expect` can reuse a
monitor-approved user template on the same connection and mode ticket.
Only tools pending designer review qualify. The version, file digest and
helper pins must match. An approved written run qualifies when the saved
defaults reproduce its code. Careful code, excluded or hard-to-undo tools
and previous failures for the tool on this document require a fresh review.
Up to 19 consecutive calls can skip review. The twentieth gets a fresh
review and resets the count. Every entry must qualify to skip a batch
review. The result identifies the
approving run with `monitor: "template_approved"` and `monitor_evidence_id`.
These calls still spend grant capacity. Check `harness_status.monitor.skipped`
for the count. The owner can disable reuse with `mcp --review-every-call`.

Keep marking values you worked out, for example `"derived":["story"]` for
`"story":"F2"`. A call with these marks can reuse the approved template
when all other conditions hold.
The monitor approved the code, the calling agent owns the values, and
`expect` checks the outcome. The result and ledger list the names in
`derived_unreviewed`. A batch result lists each name once and each entry
records its own names. `harness_status.unattended_report.derived_unreviewed`
summarizes how many such calls ran on this connection, counting each
executed batch entry separately. Derived writes to kept tools still need
review, as do derived built-in writes under ask-mode grants.

Under autonomy or a grant for every change, the harness may run a
measured change before review. The caller cannot
request it. Only new written code and structured calls whose sole reason
for care is pending designer review qualify. Derived values, unreadable
review files, personal approvals, batches, replacements and careful code
rule out this run-first path. A previous failed check on this document
follows both the save name and the code's
normalized tokens. Three unfinished reviews of the same code force the
next review to finish before that write.

In unattended mode this includes a new row function of `harness_code`.
It is saved when the monitor approves it, not before. Until then a
`harness_call` by its name or the same code sent again also runs at once.
A call that needs the saved function waits for the review. If the monitor
rejects it, the rows stay in the model, `ran_before_review` lists them and
nothing is saved. A table that changed nothing is not reviewed.

Before measuring a change, the harness checks that the add-in advertises
`features.document_changes: true` and returns a valid `get_document_state`
header for the document. Otherwise the monitor reviews the card first
with `review_first_because: "no_change_journal"`. The separate category limit
on written code still applies.

The harness dry-runs the exact change and verifies rollback. It permits
modifications and unchanged counts. Deletions require review first, except in a row table where Revit only
replaced internal elements.
When supplied, `expect` must match the model categories and counts added.
The harness ignores identified dependants such as sketch lines and constraints
unless explicitly counted. With `expect` but no category breakdown, the total must
equal the sum of expected additions. Surplus or unexpected model additions
give `unexpected_additions`. A dry-run exception gives
`dry_run_failed` and sends the card to review first. An unconfirmed
rollback stops the write and disables both run-first and background
rewrites for the process. The dry run must take less than a third of
this connection's median card review time, or less than five seconds
until three card reviews finish. Rewrite and parameterization requests
do not count. Results show
`monitor: "after"` and `review_state` or explain `review_first_because`.
The owner can require review first with `mcp --review-first`. The stricter
`--review-every-call` also disables template reuse and reviews every unattended built-in card.

If the real run fails, even with matching counts, or its counts are
unknown or differ from the dry run, the harness immediately flags the
run in `ran_before_review` with ground
`run_differs_from_dry_run`, blocks the code and disables run-first for
the process. The background review still runs.

After execution, notices of moved or removed elements lead the review.
The monitor checks whether the task names those elements. A move or an
unanticipated removal prevents automatic template approval.
A review that does not approve a change blocks run-first for that code
identity for the rest of the connection. Cancelling a review also revokes the card's
template approvals without counting a rejection. A question that
becomes a rejection counts like any other rejection. The harness revokes
template approvals and records rejections as soon as the monitor returns,
even if the caller declines the card or cancels while waiting to write.
An earlier write or save finishing later cannot restore the revoked approval.

`harness_status.run_first` shows whether the path is `enabled`, how many
cards ran before review (`after`) and how often each `review_first_because`
reason occurred on this connection. When off, `disabled_because` identifies
the owner setting (`owner_flag`), a discrepancy (`run_differs_from_dry_run`),
an unconfirmed rollback (`dry_run_not_rolled_back`) or a missing watcher
(`no_change_journal`).

At task end call `harness_review_tools`, then check `harness_status` with `report: 'full'`.
The monitor counters include `after` and `after_rejected`. A rejected or
unfinished review leaves the change in place. The next result carries a
notice. Show the designer `ran_before_review` in the unattended report.
They can keep the change, undo it in Revit or request a separately approved
change to remove the listed elements. Diagnostics name each unapproved
run, its evidence ID and ground. Shutdown marks unfinished reviews and
reviews arriving during shutdown `unreviewed` immediately and waits up to
one second for the `after_review` ledger rows.

The owner can repeat `mcp --unattended-client NAME`. A matching client
starts unattended with `mode_by: "owner:policy"` and gets no question.
Matching ignores case and surrounding whitespace. Startup diagnostics
explain any ineffective setting.

Status reports `mode`, `mode_by`, `mode_at`, `mode_shown` and the current
ticket. A client selection records `mode_by: "client"`. Consumers that
branched on `designer` or `agent:policy` should handle `client` for both
and use `mode` to choose the workflow. The harness makes no claim about
who supplied the answer. Optional `designer_reply` and `policy` text is
redacted and stored with the optional `shown` flag for the record only.

A client-initiated change with the current ticket invalidates the old
tickets, conversation grant and pending monitor exchanges. Repeating the
current choice with its current ticket leaves them intact. A stale or
foreign ticket returns `invalid_approval_reply`.

Mode selection authorizes no write. For unattended confirmation after
`autonomy_ready`, use `harness_confirm` with `session_id`, `card_id`,
and `designer_decision: "autonomy"`. The harness ignores any `designer_reply`
on that confirmation. Each monitored run records `mode_by`. For compatibility
`autonomy_policy` carries the redacted policy text, the redacted mode reply
if the policy is empty, or `unattended` if both are empty. Personal decisions
on cards, dialogs and tool reviews return `mode_required` with a next step
for unattended work. Supply optional `context` when proposing a change with
`harness_call` or `harness_code`. Chat confirmation rejects `context` before
consuming the ticket.

Correct rejected code or values and submit the changed card for review.
After three rejections for one name or normalized code body, stop
submitting that code. Decline uncorrectable cards and those with no
monitor retries left, continue other work and list them in the final
report. Include excluded tools in that list. A confirmation overtaken by
a decline returns `declined_while_queued`.

For personal approval, show the full card text, offer only `ask_options`
and wait. Pass the designer's choice in `designer_decision` with their
words or selected label in `designer_reply` (1 to 400 trimmed characters).
Use `harness_decline` for a refusal. A single attempt consumes the
30-minute ticket for that connection, session, proposal, card and prompt.
Status lists redacted replies in `chat_approved`.

On Windows, owners can optionally set `REVIT_HARNESS_WINDOW=1`. When enabled
and available, the window takes priority over chat or refusal. It shows the
whole approval prompt, up to 30,000 characters, in a scrollable, read-only
box. It offers **Execute once**
and **Cancel**, defaults to Cancel, has no keyboard shortcut to approve and times
out after 120 seconds. A program that controls the desktop could still click it.
If the server's Python has no Tk, a message box asks
instead and accepts up to 6000 characters for the prompt and its question. For a
longer card the harness then returns `prompt_too_long` and keeps the card pending.

### Automatic execution

With `--confirm ask` on the delegate route or with `--no-chat-approval`,
the first planner request, single structured write or written-code request
triggers the mode form. The client's form offers **Ask each time**, **Allow everything in this
conversation**, and **Allow everything in this project** when the client supplies
project folders. A designer closing or declining the form selects **Ask each time** and continues the
request. The conversation remembers that answer. A stored project grant skips
the question on the next connection. Clients without forms skip this setup.
With chat approval enabled the client answers the one-time mode question above.
Eligible card forms still offer grants.

The form has one required string enum, `approval_mode`. Clients using
`input_required` receive `project_roots` for an advertised roots lookup and
`approval_mode` for the designer's choice. Each reply uses the issued
`request_state`. A mismatched or spent ticket returns `invalid_approval_reply`.
A different change-capable call arriving while the choice is pending returns
`approval_mode_pending` with a `next` instruction.

The owner can set `mcp --form-wait SECONDS` for all client forms. The default
is 120 seconds and 0 disables the deadline. While the legacy mode form is open,
status still returns its usual content.
Requests that need the answer return `approval_mode_unanswered` before planning. On an `input_required`
client the next call gets a fresh form after the ticket expires. An unanswered
card prompt returns a pending card with reason `approval_unanswered`. Questions
and tool reviews also stay pending.

On legacy MCP clients, repeat the same call within 1,800 seconds of the
original wait ending to collect the designer's answer. After that deadline
the answer expires, even if the designer replied in time. A clarification
resumes its original pending question. A late write approval, including a
batch approval, requires foreground confirmation of the same live session,
card ID and prompt. Dismissing or replacing the card, or losing its session,
releases the original structured call to prepare a fresh card. The server
records late declines. A late approval-mode choice requires an undecided mode,
the same roots and the same project grant state. Revoking all grants also
invalidates a held project choice when the store was empty.

The project comes from the client's MCP `roots/list`. The approval form shows
each full folder path. A home directory, a filesystem or drive root, a directory
only one segment below that root, or a UNC share root makes the project ineligible.
Administrative shares on localhost, a numeric loopback address such as `127.1`,
or the local machine's short or fully qualified hostname use the corresponding
local drive path. The harness compares names case-insensitively against
`socket.gethostname()` and checks `socket.getfqdn()` at most once per set of
roots. Numeric loopback aliases use numeric parsing. It performs no lookup
of the URI host. LAN interface addresses are not enumerated. Whole-volume mount roots at `/mnt/<volume>`, `/Volumes/<volume>`
and `/media/<user>/<volume>` are also ineligible.
The project option requires a writable grant store outside Git checkouts.
A grant applies to the complete set of roots, including in a
multi-folder workspace. `harness_status` reports `grant_scope` as `none`,
`conversation`, `project` or `autonomy`, and `project_label` as the folder names or `null`.

Grants expire 30 days after creation. Run `revit-harness grants` to list
active grants with the hash prefix, folder label, client, creation and expiry.
`revit-harness grants --revoke <prefix>` removes one unambiguous active match.
Each store write drops expired grants.
`revit-harness grants --revoke all` removes every stored grant. Revocation
takes effect on subsequent approvals in running servers, too. The per-user
file `<bridge data root>/harness/project_grants.json` stores a JSON object
keyed by the SHA-256 digest of normalized roots. Each value contains `created`
(UTC), `client` and `label`. The label contains the final folder names.
The sibling `project_grant_revisions.json` records revision tokens for changed
project digests and for revocations of all grants. These tokens let a running
server detect changes made by another process while a form was open.
The store replaces the grant rows before updating their revisions. If the
revision update fails during revocation, the grants are already revoked and
the command names the failed file and exits with status 2. A temporary
`project_grants.pending` marker keeps the history unknown and withholds any
unfinished grant until a successful update. Missing revisions beside an
existing grant file also require a fresh answer to a held mode form.
A corrupt or unwritable marker hides the project option. If the marker is
corrupt, `revit-harness grants --revoke all` replaces it under the writer
lock and removes the grant rows.
Only the designer's answer in the client's form can create a project grant.
A creation time more than one day in the future makes a row invalid. A malformed
store grants nothing. The next update saves a `.bad` copy and retains valid,
unexpired rows.

With **Ask each time**, the ordinary card prompt still offers two kinds of
grant until the server restarts. One required `decision` offers `decline`
(default), `once`, and eligible `tool` or `all` choices. The designer makes
one selection to execute and grant. If the choices change for the same card
while its approval ticket is open, a decline, cancellation or empty answer still stands. Other answers require
a fresh prompt with the current choices.
If the card or its displayed text changes, any reply to the old ticket shows
the current prompt again, even if a grant is now available.

- **One tool.** This grant automatically executes only cards the harness can
  vouch for: switching the view, or a tool card whose every value is the tool's
  declared default or the designer's own selection in Revit. A value found in
  the request text does not qualify, nor does a selection the assistant set, a
  structured `harness_call`, or written code for automatic execution. The
  designer approves each structured write, including its marked derived values.
  Tools on the exclusion list are never granted.
- **Every change.** A conversation grant, including a form decision for
  all tools, applies only to that connection. Only per-tool grants are shared
  process-wide. A conversation or project grant also covers values the
  model chose, structured calls and newly written code that passed the sandbox
  review and the compile check. The harness checks types, units and Revit
  choices. Ordinary cards run immediately under the grant.

Under a wide grant, direct chat approval sends careful cards to the monitor
unless they qualify for template reuse. These include tools on the exclusion list,
`set_parameter`, `change_type`, `change_type_by_name`, `load_family`,
`link_cad`, `link_revit_model`, a newly written tool the designer has not yet
reviewed (`pending review`), and code that may delete, that the harness cannot
read through or that keeps running after the run. User tools need a matching
kept record for either grant. A missing record, an edited template or an
unreadable review file keeps the tool careful. A matching template still passes
through all three code guards, the careful-name list and owner exclusions.
A structured write with any derived value is careful under a conversation or
project grant. Its card and approval prompt mark those values with source
`agent` and evidence `agent:derived`. With a per-tool grant or no grant, the
designer approves the marked card in ask mode. Direct built-in reads still run immediately.
When a careful card needs the calling agent's review under an applicable grant, it
comes back from `harness_confirm`, `harness_call` or `harness_code` with
`confirm.reason: agent_review_required` and a `review` object: the session
and card ids, the tool, its
parameters, the element count where the card gives it, the flagged lines of
code, and why it is careful. The agent checks it against the designer's
request and approves it only with `harness_confirm`: the `session_id`, the
`card_id`, `review: "approve"` and a `review_reason` of 20
to 500 characters. `reason` is an alias for `review_reason`.
`harness_call` and `harness_code` take no review. Otherwise
the agent calls `harness_decline`. Without that grant `review` does nothing: the
designer is asked as before.

The ledger records conversation grants as `designer:mcp-grant` and
`designer:mcp-call-grant`, project grants as `designer:mcp-project-grant`
and `designer:mcp-call-project-grant`, and agent review as `agent:mcp-review`.
The ledger has no free-text
field, so the agent's reason is kept in the server process and listed by
`harness_status` as `agent_reviewed`, with the tool, task, time and session.
A result carries `granted: true` or `agent_reviewed: true`. After 20 runs
under a grant the designer is asked again and may renew it. A run that was
refused before anything was sent to Revit does not count.

When the designer's whole request is done, the agent summarises what was
done, lists every change it approved with its reason, and calls
`harness_review_tools`. In ask mode a client that supports forms asks the designer there,
in one **Keep these tools** list of up to 20 tools, all selected by default,
whatever the call passed. Unselecting a displayed tool discards it. The form
says how many tools remain outside this review. A legacy retry applies a
late selection only while the displayed pending rows still match, including
their names and template digests. Changed rows require a fresh form. An
expired `input_required` ticket leaves the rows pending for a new review.
In ask mode with direct chat approval and no form, list pending tools
first and ask the designer about the current list. Relay
the designer's `keep`, `discard` or `accept_generalized` choices with
`designer_reply` and the one-time `review_ticket` for that exact list on
this connection. An expired or stale ticket returns the current pending
tools and a fresh ticket for a new decision. The words never determine
the choice. Status records
redacted answers in `tool_reviews`. In unattended mode or without an answer,
leave the tools pending and list them in the final report.
When the client offers a form and then fails to show it, only `keep` from
that call is applied; the relayed discards are not applied and stay pending,
and the result says so. On a client that shows forms, a tool is discarded
only by the designer's own answer. A declined form changes nothing.
A keep ticked in the client's form records trust only if the installed template
still matches the pending row's SHA-256. A mismatch leaves the tool pending and
returns its reason under `not_kept`. A relayed keep clears the pending row and
leaves the tool careful.
An owner can trust an installed user pack with `revit-harness tools --trust NAME`,
remove its record with `--untrust NAME`, and inspect the saved names and digests
with `--list`. Records live in `harness/kept_tools.json` beside `new_tools.json`.
A discarded tool is deleted from the user tool directory
only while it is still the tool that was saved: a pack that was replaced
since, or a built-in tool of the same name, is left alone and reported as
`not_deleted`. The rest stay pending and `harness_status` lists them as `tools_to_review`,
also after a restart.

## Use from Python

Reuse one harness across turns. `session()` creates a conversation and
`session(existing_id)` retrieves it from that harness's in-memory store.

```python
import asyncio
from pathlib import Path
from revit_harness.engine import Harness
from revit_harness.local import LocalRevit
from revit_harness.models import load_models
from revit_harness.ports import FileModels, Ports

async def main():
    models = FileModels(load_models(Path("models.yml")))
    harness = Harness(Ports(revit=LocalRevit(), models=models))
    session = harness.session()
    async with harness.bound():
        async for event in harness.message(session, "Which levels are in this model?"):
            print(event.name, event.data)
asyncio.run(main())
```

The harness checks written code for keys of eight or more characters from
`LLM_API_KEY`, `REVIT_BRIDGE_TOKEN` and the variables named in a `FileModels`
port's models file. A match blocks the proposal. A host that holds other keys, or uses its own model
port, passes them as `Ports(..., secrets=lambda: [...])`. The same eight-character
threshold applies to these values. When the harness reads a shorter nonempty
host key, it emits a Python warning naming `Ports.secrets` once per supplied
key set. The value can
appear in output.

`await harness.collect(harness.message, session, text)` binds the ports and
returns the events as a list. Use `message` to set the per-turn
`profile`, `language` and `run_label`. A harness can supply default values
for profile and language. `TurnOptions.entry` sets the client approval instructions.
Inspect `harness.pending(session)` for the spec or
`harness.pending_form(session)` for a question form. Use
`engine.answers_for(form, replies)` as the `answers` keyword on the next
message. After the designer approves a ready card, call
`await harness.collect(harness.confirm, session)` to execute it and receive the
report. Confirmation accepts `confirmed_by` (default `"designer"`) and an optional report language. Use `await harness.decline(session)` to dismiss the card.
Before a turn starts, callers can
receive an `ApiError` for a busy session (409), invalid input (422), or an
unreachable Revit add-in on confirm (503), while a missing or failing model
produces an `error` event in the stream. When stopping a stream early, use
`contextlib.aclosing` to release the session immediately.

## Development

From the source distribution, use uv to install the development dependencies, run the tests
and check the example configuration:

```sh
uv sync --all-extras
uv run python -m pytest -q
uv run revit-harness check --models models.example.yml --harness harness.example.yml
```
