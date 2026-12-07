# revit-harness

A standalone Python harness for multi-role Revit work. Drive the local Revit
add-in from a terminal, another program, or Python. The harness streams text,
tool calls, proposed operations and execution reports. It supports
OpenAI-compatible Chat Completions and Responses endpoints. The `check` and
`profiles` commands inspect configuration offline.

## Install and inspect

From a checkout with Python 3.11 or later and uv installed, run:

```sh
uv sync
uv run revit-harness --version
uv run revit-harness check --models models.example.yml --harness harness.example.yml
uv run revit-harness profiles --harness harness.example.yml
```

Add `--json` to `check` or `profiles` for machine-readable output. Configuration
errors exit with status 2. A valid mapping with an unset key reports `missing`.

## Architecture

The terminal (`run`, `chat`, `call`), MCP tools and bench are three bundled
clients of `revit_harness.service.Service`. The service owns threads, form
answers, proposal evidence and approval decisions. It binds the engine's
ports for each turn and sends approved writes through the same confirmation
gate, token and ledger. An in-process client consumes async streams of
`{thread_id, event, data}`. The last event is `turn_completed`.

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
| `thread/start` | Optional `profile`, `language` and `entry` (`neutral`, `web`, `terminal` or `mcp`). Returns `threadId`. |
| `turn/start` | `threadId`, `text` and optional verified-form `answers` (`ask_id` and `items`). Streams events and returns the outcome. |
| `turn/answer` | `threadId` and `replies`, one string per displayed question. Streams the follow-up turn. |
| `approval/respond` | `threadId`, `decision` (`approve` or `decline`) and optional `stepId`. Acts on the pending card. |
| `call` | `tool`, typed `params`, optional `task` and `dryRun`. Opens a fresh thread. Read-only packs return their results directly. |
| `thread/status` | `threadId`. Returns the pending card, form or plan without calling a model. |
| `turn/interrupt` | `threadId`. Returns `{interrupted: true}` when it cancels a turn, which completes with `code: turn_interrupted`. Returns `{interrupted: false}` when idle or when an approved write is already executing. That write finishes and the client receives its result and report. The ledger is authoritative. |
| `shutdown` | Empty parameters. Completes and reports approved writes already executing, cancels other active turns, and sends all turn outcomes and responses before returning an empty object and exiting. The ledger is authoritative for writes. |
| `event` (server notification) | `{threadId, turnId, event, data}`. Engine names and payloads are preserved, including `stage`, `token`, `tool`, `usage`, `questions`, `ask_selection`, `spec`, `review`, `plan`, `execution`, `capture_context`, `image_notice`, `view_image`, `missing_tool`, `error` and `done`. |
| `turn/completed` (server notification) | `{threadId, turnId, outcome}`, once per completed turn. The successful request response follows with the same outcome. |

Start with `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"studio","version":"1"}}}`.
Use a fresh request ID for each call and the returned thread ID for follow-ups.
Clients can ignore notifications and read the response matching their request ID.
Outcomes include `session_id` (the thread ID), `text` and a `state` of
`answered`, `card`, `form`, `plan` or `error`. Protocol errors use
`-32700` for malformed JSON, `-32600` for an invalid request, `-32601`
for an unknown method and `-32602` for invalid parameters. A harness
refusal uses `-32000` with a reason such as `approvals_off` in `error.data.code`.
Unexpected server failures use `-32603`.

The default `--approvals none` permits reads and dry runs. To execute writes,
the process owner must start the server with `--approvals person`. In this
mode the client program must send `approval/respond` only as
the result of a person's action on the shown card. The harness cannot verify
that action. A script with exact values can use `call`, which executes a write
immediately in person mode. The ledger records `designer:app:<name>`, using
`--client-name NAME` or the initialization name, lowercased and sanitized to
`[a-z0-9_-]` with a 32-character limit.

## Entries

An entry tells the model how the designer approves a proposal. The web page's
card presentation, confirmation button and workbench link belong to the web
adapter. Python defaults to `Entry.neutral()`, which leaves approval to the
host application. `Entry.terminal()` describes chat's `/yes` and the
`run --confirm ask` prompt. `Entry.mcp()` directs approval to the designer
in their MCP client. `Entry.web(button_label="确认并执行")` uses the web host's
original wording and accepts a custom button label.

A host adapter can pass its own confirmation step when constructing the harness.

```python
from revit_harness.engine import Harness
from revit_harness.ports import Entry, Ports, TurnOptions

def studio_harness(ports: Ports):
    entry = Entry("studio", "The designer approves the proposal in the review panel.")
    return Harness(ports, options=TurnOptions(entry=entry))
```

## Command line

Open the Revit add-in and a model. From an activated environment, run
`revit-harness` directly. From a checkout, prefix it with `uv run`.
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
| `--profile NAME` | Select a profile. The default comes from the harness file, falling back to `roles`. |
| `--lang en\|zh` | Set the response language. The default follows the message's script. |
| `--host HOST`, `--port PORT` | Override the bridge's Revit endpoint for this process. |
| `--allow-http` | Allow a plain HTTP model endpoint outside loopback. |
| `--json` | Exchange UTF-8 JSON lines. Diagnostics go to stderr. |
| `--label TEXT`, `--trace FILE` | Attach a run label and append one usage row per model call. |
| `--trace-requests DIR` | Save the conversation sent to each model and the reply. |
| `--debug` | Include redacted tracebacks in exception diagnostics. |

`run --confirm never` (the default) displays the card and exits. With
`--confirm ask`, an interactive terminal asks `Run this? [y/N]`. Piped
input leaves the card pending. With `--confirm yes` or `--yes`, the CLI
gives the model unattended instructions to ask for missing information and
cite exact values from reads. The proposal turn stops at the first card.
Lean write cards require a person. For other profiles, the CLI checks
readiness, exclusions, assumptions, selection provenance and
the evidence for every binding before it confirms. The host's permanent deletion
exclusions apply. `AUTO_RUN_EXCLUDE` adds comma-separated tool names and
`AUTO_RUN_MAX_STEPS` accepts 1 through 20 (default 8). A multi-step run
confirms one card, prints the supervisor report and plan state, and exits.
Start with `chat` to work through an entire plan in one session.

| Exit | Meaning |
| --- | --- |
| 0 | Answer delivered, card displayed, decision completed, or chat closed. |
| 2 | Invalid arguments, configuration or input. |
| 3 | A form needs designer input, or a structured call has an unknown or ambiguous Revit choice. |
| 4 | A structured call failed execution or validation, or a model or engine error ended `run`. In `chat`, the error ends the turn. The prompt returns (`ready` in JSON), and quitting exits with 0. |
| 5 | The Revit add-in is unreachable. |
| 6 | Unattended confirmation refused the proposal. |
| 130 | A one-shot run was interrupted. |

`chat --confirm yes` and `chat --confirm auto` apply the unattended checks to each proposal.
A refusal ends chat with exit code 6.
In `chat`, type a message or answer the open form, one line per question.
Enter an option's label or number. Multiple-choice questions accept
comma-separated choices. Use `/yes` or `y` to confirm a pending card and
`/no` to decline. `/card` redisplays the pending proposal, `/plan` shows
step status, and `/usage` totals calls, tokens and time per role and model.
`/profile NAME` switches subsequent turns. Ctrl-C during a turn cancels it
and returns to the prompt. Ctrl-C at the prompt, EOF or `/quit` ends chat.
Sessions live for the lifetime of the process.

### JSON lines

Each stdout line has the shape `{"event":"NAME","data":...}`. Engine events
include `stage`, `token`, `tool`, `usage`, `questions`, `ask_selection`,
`review`, `spec`, `plan`, `execution`, `error` and `done`; specialized
events such as `view_image` use the same envelope. A `done` ends an engine
turn. Wait for `{"event":"cli","data":{"state":"ready"}}` before sending
each chat command, including the first.

| Chat command | Action |
| --- | --- |
| `{"message":"Which levels exist?"}` | Start a turn. |
| `{"answers":["L1","2"]}` | Answer the displayed questions in order. |
| `{"confirm":true}` or `{"confirm":false}` | Confirm or decline the pending card. |
| `{"profile":"roles_analyst"}` | Switch profiles for subsequent turns. |
| `{"quit":true}` | End the session. |

The `cli` event's `data.state` identifies configuration (`config`, with
profile and each role's entry, model and key status), pending input (`card`,
`form`, `ready`), or a decision (`confirmation`, with decision, confirmer
and any refusal reason). Other states are `profile`, `plan`, `cancelled`,
`invalid`, and `final` with `outcome` and `exit_code`. Explicit confirmation
uses `designer:cli`; unattended confirmation uses `designer:cli-yes`.
Both appear in the ledger with host `harness` and channel `host_ui`.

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
turn, round, role, actual model and entry, profile, plan and step IDs, elapsed
milliseconds and input, output, cache-read and cache-write tokens. Unknown
counts are JSON null. Failed or interrupted calls carry `"failed": true` in
the trace and can have a row without an engine usage event.

`--trace-requests requests` also writes numbered JSON files with the outgoing
request body, reply text and any returned tool calls. The directory can be
reused across runs. These files contain prompts, model data and conversation
history. Only enable them when you intend to retain that content. Headers
are excluded and configured credentials are redacted on output.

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
question or propose one write. It supplies ordinary parameter values. The
harness checks types, resolves Revit choices and binds evidence. A unique
case- or whitespace-insensitive match shows the supplied and resolved
spellings on the card.

On a lean card, each supplied non-choice value is labeled "from your request"
when its literal or number appears in the request or a form answer, or "chosen
by the model" otherwise. The card also shows the pack defaults that will apply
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
`3.5`. To use an empty-string default, omit that parameter. A selection
target requires explicit element IDs. Writes print the card and the receipt's
coded report. A read-only call prints its result.

An MCP client with those same values can make a structured call in one request.

```text
harness_call({"tool":"create_level","params":{"name":"L3","elevation":6000}})
```

Both interfaces check the pack schema, resolve Revit choices against a fresh
read, and use the bridge validation, confirmation token and ledger. Neither
needs a model request. MCP applies the owner's confirmation mode to the call.

One card ends the turn. A second write or
form in the same message prevents either from being released. After confirmation,
the harness reports element IDs, validation details, warnings and failed
preconditions directly from the receipt.

For a request with several writes, the model's tool calls determine the outcome.
Lean releases one card at a time, or returns `lean_unsupported` if the model
calls `run` with `multi_step_plan` or proposes multiple writes in one message.
Lean also returns this error for attached mentions, selections or sketches,
a selected workflow, enabled specialist roles, or a `run` call naming one of
these features. Feature words in ordinary request text are allowed, including
room names such as `Analyst Office`.
The planner has up to four model requests per designer turn. To lower that
limit for `--profile lean`, set its budget in the harness file.

```yaml
profiles:
  lean: {base: lean, budget: {model_calls: 2}}
default: lean
```

Compare the two profiles' proposals on the same open test model and task
set. The default bench supplies fixture receipts for writes.

```sh
revit-harness bench run --profile roles --profile lean --label lean-comparison
```

## Bench

Use the same open test model and task file to compare harness profiles. The
bench drives the engine in process, starts a fresh conversation for each
task and includes report turns in the model-call, token and time totals.
Built-in read-only packs and view captures run directly, as they do in
`run`. Without both execution flags, only host-confirmed reads or UI-only
operations can add ledger rows (`host:read-only` / `host:ui-only`). Write
packs require both `--execute` and `--i-understand-this-changes-the-model`.
Use `--entry web|terminal|mcp|neutral` to select the adapter being measured.
The default is `web` for comparability with previous runs. Each result records
its entry. By default, accepted cards receive a synthetic execution result. A supervisor
send-back can trigger another fixture report, up to three reports per task.

```sh
revit-harness bench run --label baseline --profile single --profile roles --repeat 2
revit-harness bench run --label tuned --profile single --profile roles --repeat 2
revit-harness bench compare baseline tuned
```

The profile table shows tasks right out of tasks scored, designer turns,
model calls, input, output, cache-read and cache-write tokens, model time per
role and total task time in milliseconds. Repeats show the median and the
min-max range. A question mark means a count was unavailable. The task
comparison uses the first profile as its baseline. Each repeat also compares
its usage events to the independent CallTrace totals under its run label.
A mismatch names the affected fields. The cross-check compares successful
calls from scored tasks. Each task records failed trace rows separately as
`failed_calls`. If a failed call emitted usage, its cost stays in the task
metrics.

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
set. Designer mentions, selection attachments, sketches and saved workflow
inputs require features outside this package and appear as skipped.

Use `--tasks default` for the bundled `tasks.yml`, `--tasks supervisor` for
`tasks-supervisor.yml` (report and retry tests), or pass a YAML path.
`bench run --list-tasks` lists the selected task IDs, kinds and skip reasons.
A task's `execution: {success: false, ...}` overrides `--execution-fixture FILE`,
which accepts a JSON object. With `--confirm once`, a tool or ask task can
receive one "yes" after a ready reconcile without a proposal.
An active plan step requires its own confirmed receipt. Supplying a synthetic
receipt for that step records the engine's rejection as a task error.

For **real execution**, use a disposable model and pass both `--execute` and
`--i-understand-this-changes-the-model`. The default `--run confirm` executes
one eligible card per task. `--run auto` supplies the unattended model guidance
and ends each proposal turn at its first card, including in fixture runs.
With `--execute`, lean write cards need a person. The bench leaves them
unexecuted, reports `lean_needs_person` and exits 6. Executed-result
comparison between lean and the other profiles is therefore unavailable.
Other profiles apply their existing evidence rules and step limit in auto mode.
An excluded card can still earn credit for proposing the expected tool.
Cards whose only errors are unconfirmed interpretations
are scored for their tool and parameters. Across profiles, `needs_confirmation`
means the card carries an unconfirmed interpretation, including a value marked
"chosen by the model". The summary counts correct answers with that flag.
Real confirmations record `designer:bench`. A remote Revit endpoint requires `--allow-remote`.
Live view changes and UI-only packs that would take over selection or focus
are skipped when they require designer interaction.

Results go to `./bench-results/<label>.json` or the directory given by
`--out`. Use a fresh label for each experiment. Each file includes the
package version, task-file SHA-256, profiles, role routing, repeat results
and summary statistics. `--keep-events` includes redacted measurement events.
`--json` emits one line per finished task and a final status line.
Ctrl-C saves the partial result with `incomplete: true` and stops new tasks.
The current synthetic task can finish. In execution mode the current turn
can finish, including a write already underway. A pending write ends as
"interrupted before execution", including the next step of an auto plan.
A Revit disconnect skips the affected task, saves the incomplete result and
stops the run. Other task errors and timeouts are recorded and the run continues.

`bench run` exits 0 when it runs, 2 for invalid input or configuration and
5 if Revit is unreachable before or during a task. `bench compare` accepts
two files or labels. It compares matching profiles across multi-profile
files. Exit 1 means a task's correctness rate fell, a previously correct
task disappeared, or an equally often correct task used over 5% more median
input tokens. Exit 3 means a comparison was inconclusive, including a change
of entry, task-file hash, package or result-file version, execution mode, feedback
or confirmation policy, or either result being incomplete. A regression takes
precedence. Exit 0 means all comparisons passed.

### Differences from the web host's bench

- The harness drives the engine in process and checks usage against CallTrace.
  The web bench uses HTTP streams and the host's usage endpoint. In auto
  execution the harness counts one extra request per confirmed step for its
  execution and report. The web host handles both in the proposal stream.
- The harness submits verified form answers and reuses the form's routing.
  The web bench sends plain text. A form follow-up in `roles_analyst` uses
  one fewer analyst call here.
- Designer mentions, selection attachments, sketches and saved workflows are
  skipped. View changes and UI-only packs that require designer interaction
  are also skipped.
- A version 3 file can contain multiple local profiles. The web bench writes
  one host mode per version 2 file.

## Configuration

Copy `models.example.yml` to `models.yml` in the current directory to give roles
their own endpoints, model IDs and provider options. Only the planner mapping is
required. Analyst and supervisor default to its entry. Reviewer, looker and
optimizer inherit planner, and scout inherits analyst. With no file, set
`LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` for one shared target.
Both `base_url` and `LLM_BASE_URL` require HTTPS unless the host is loopback
or you explicitly allow HTTP with `LLM_ALLOW_HTTP=1` or `check --allow-http`.

API keys come only from environment variables. Each file entry's `api_key_env`
holds the **name** of its variable. Resolution reads its value on each call.
The HTTP client's `stream_completion(..., title="my-app")` overrides the
default `X-Title` of `revit-harness` for either API.

Copy `harness.example.yml` to `harness.yml` to add named profiles to the four
built-ins. `single` uses one loop. `lean` builds specs and reports in code.
`roles` enables planner and supervisor.
`roles_analyst` also enables analyst. A profile can enable additional roles,
select entries for escalation, and set call and time budgets. Use
`--harness FILE` or `--models FILE` to inspect a different configuration.

## Use from an MCP client

Install with `uv sync --extra mcp` and register the stdio command
`revit-harness mcp --confirm ask` in your client. Use the full path to the
installed executable if it is outside the client's PATH. The client owns the
server process and its pipes. The models in your harness configuration run
the analyst, planner, reviewer and supervisor roles.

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

For Codex, register the stdio server with the CLI. For the default model,
set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`. To route roles
separately, append `--models` and the absolute path to your model file to
the command below and set the variables named by its `api_key_env` entries.

```sh
codex mcp add revit-harness -- revit-harness mcp --confirm ask
```

Codex may start MCP servers with a reduced environment. After registering,
call `harness_status`. If it reports a key as missing, list the variable
**names** for the server in Codex's own configuration. Never put a key value
in a configuration file. See [Codex's documentation on forwarding environment
variables to a stdio server](https://developers.openai.com/codex/mcp/#stdio-servers).

> Only the designer approves a write. Call harness_call or harness_confirm only for a change the designer asked for. Use harness_call only with values the designer stated exactly; if you interpreted, converted or chose any value, use harness_request so a person confirms the card.

The owner sets the mode when registering the server.

| `--confirm` | Approval for `harness_call` writes and `harness_confirm` proposals |
| --- | --- |
| `ask` (default) | The client shows the tool, an indented line per parameter and a labeled task when present. String values appear in double quotes, followed by any unit and server annotation. Accepting with **yes** executes the change. A decline, cancellation or unavailable prompt leaves the card pending. |
| `auto` | With `harness_call`, the calling agent is responsible for the values it passes. The harness checks types, Revit choices and the exclusion list. It cannot tell whether the designer meant those values. Eligible writes use the server budget. For model proposals, the turn stops at its first card and `harness_confirm` applies the `run --yes` checks. Lean model cards receive `lean_needs_person`. A later turn makes a retained card `stale`. |
| `client` | The owner configures the client to prompt the designer before every `harness_call` and `harness_confirm`. A lean model card requires `ask` and returns `lean_needs_person` in client mode. |
| `never` | The server displays cards and refuses every execution request. |

The ledger records the execution route in `confirmed_by`.

| `confirmed_by` | Execution route |
| --- | --- |
| `designer:cli` | Explicit confirmation in `chat` or at the `run --confirm ask` prompt. |
| `designer:cli-yes` | Unattended CLI confirmation. |
| `designer:cli-call` | Structured CLI `call`. |
| `designer:mcp` | Model proposal approved in the MCP `ask` prompt. |
| `designer:mcp-auto` | Model proposal approved by the MCP unattended policy. |
| `designer:mcp-client` | Model proposal approved through the owner's MCP client. |
| `designer:mcp-call` | Structured MCP call approved in the `ask` prompt. |
| `designer:mcp-call-auto` | Structured MCP call executed in `auto` mode. |
| `designer:mcp-call-client` | Structured MCP call approved through the owner's client. |
| `designer:bench` | Bench execution. |
| `host:read-only` | Direct read-only pack execution. |
| `host:ui-only` | Direct UI-only pack execution. |
| `designer` | Default for the Python `Harness.confirm` API. An embedding application can supply its own identity. |

The level request below omits the floor plan option, so the prompt shows its default. Sending `null` for that option would show `false (default; the request sent null)`.

```text
Tool: create_level
  name = "Level 3"
  elevation = 6000 mm
  create_plan_view = false (default, not set by the request)
Task (written by the model): Create Level 3 at 6000 mm.
```

In `auto` mode the step limit and failure pause follow the web host's per-request
rule. The server refuses with `step_limit` after `AUTO_RUN_MAX_STEPS` executions
(default 8). A designer message resets the step count. A failed execution
pauses unattended follow-up work on that request.

Over MCP the calling agent sends the requests, so `--auto-budget N` sets the
binding limit. It defaults to `AUTO_RUN_MAX_STEPS` and counts unattended
executions across all sessions in the server process. Once confirmation starts,
MCP keeps the reservation on any cancellation or unexpected harness error, including
errors the web host refunds during its selection check. Once the budget is exhausted,
structured writes and eligible proposals receive `auto_budget`. Messages, answers and new sessions
share the same budget. Only restarting the server refills it. `harness_status`
reports the budget and the number used.

An example exchange with a model containing levels L1 and L2:

| Client tool call | Result |
| --- | --- |
| `harness_request({"message":"Which levels exist?"})` | One turn returns `state: answered`, text "L1 and L2", a session ID and model usage. |
| `harness_request({"session_id":"...","message":"Create a 5 m wall, 3 m high."})` | `state: form` includes a base-level question and its options. |
| `harness_answer({"session_id":"...","answers":["L1"]})` | `state: card` includes the proposed tool, parameters, reconciliation and `confirm.how`. The client shows the card to the designer. |
| `harness_confirm({"session_id":"..."})` | In `ask` mode the designer approves in the client. The result includes the execution receipt, supervisor's report in `text` and usage for this call. |

Reuse the returned session ID for each follow-up. Sessions live in the
server's memory. `harness_decline` dismisses a card. `harness_status` takes
an ID for the pending work and session usage totals, or no arguments for
model routing, key availability, Revit reachability and the confirmation
mode. A busy session returns status 409 and code `turn_in_progress`.
Clients that request progress receive stage and tool names. Diagnostics go
to stderr and stdout carries JSON-RPC.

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

`await harness.collect(harness.message, session, text)` binds the ports and
returns the events as a list. Both `message` and `confirm` accept per-turn
`profile`, `language` and `run_label`. A harness can supply default values
for profile and language. `TurnOptions(unattended=True)` enables the automatic
proposal instructions and first-card boundary. `message`, `confirm` and `report`
also accept a per-call `unattended` override. A proposal alone never executes a
write. For a citable model value, propose a built-in read-only pack such as
`query_levels` or `list_types` and bind the returned leaf with source `tool`
and evidence `result:<evidence_id>#<path>`. Plain `query` supplies values
without an evidence ID. Inspect `harness.pending(session)` for the spec or
`harness.pending_form(session)` for a question form. Use
`engine.answers_for(form, replies)` as the `answers` keyword on the next
message. After the designer approves a ready card, call
`await harness.collect(harness.confirm, session)` to execute it and receive the
report. Confirmation accepts `confirmed_by` (default `"designer"`), `step_id`,
and `run_label`. Use `await harness.decline(session)` to dismiss the card.
A stop reply also clears the pending card. Before a turn starts, callers can
receive an `ApiError` for a busy session (409), invalid input (422), or an
unreachable Revit add-in on confirm (503), while a missing or failing model
produces an `error` event in the stream. When stopping a stream early, use
`contextlib.aclosing` to release the session immediately.

## Local tool handlers

Python callers can invoke a model-facing tool directly. For example, this
lists the local capability packs using the installed `revit_bridge` package.
Reuse the same `LocalRevit` across sessions that drive the same add-in.

```python
from revit_harness import ports, tools
from revit_harness.local import LocalRevit
from revit_harness.session import Session

async def list_local_tools(revit: LocalRevit):
    with ports.use(ports.Ports(revit=revit)):
        outcome = await tools.call_tool("list_tools", {}, Session("example"))
    return outcome.result
```
