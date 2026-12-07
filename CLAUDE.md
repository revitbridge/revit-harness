# revit-harness

## Build and test

```sh
uv sync
uv run pytest -q
uv build
uv run revit-harness --version
uv run revit-harness check --models models.example.yml --harness harness.example.yml
```

## Layout

- `engine.py` owns the Python driver, turn preparation and confirmation.
  `turn.py` runs the model and tool loops. `roles.py` exposes the role hand-offs.
  `events.py` defines structured events and their SSE and JSON-line serialization.

- `cli.py` parses arguments and builds one harness on one event loop.
  `console.py` drives terminal and JSON-line sessions. `auto.py` checks an
  unattended proposal against the web host's evidence rules before confirming.
  `trace.py` records per-call usage and opt-in request bodies. Request tracing
  observes the final transport payload without access to HTTP headers.
- `service.py` owns threads, streaming, form replies, proposal evidence and
  confirmation policy. Its producer binds the ports and releases them on
  completion, cancellation or stream closure. `driver.py` composes replies
  and summarizes engine events. The console, MCP host and bench drive this
  service. `app_server.py` maps its operations to JSON-RPC over stdio.
- `bench/commands.py` runs task sets using `cli.BuildOptions` and one engine.
  `bench/runner.py` feeds designer answers and fixture receipts into fresh
  sessions and cross-checks labeled call traces. `bench/metrics.py` scores
  proposals, direct reads and replies by the same rules for every profile and
  counts correct proposals that need confirmation. `bench/report.py` renders and compares results.
  `bench/tasks.py` validates the packaged task YAML and custom task files.
  `Harness.report` reviews a receipt without issuing a token or running a pack.

- Model-facing handlers live in `tools.py` and `direct_reads.py`. The lean loop
  dispatches functions in `lean.py`, builds context and reads in `lean_context.py`,
  and binds pack calls to specs in `lean_spec.py`. Bind their
  dependencies with `ports.use(Ports(...))`. `local.py` supplies the TCP
  adapter and `packs.py` adapts package lookups and result shapes.
- `session.py` owns conversation state. `selection.py` tracks selection
  provenance for a Revit device. Handler tests use the TCP fake in `tests/fake_revit.py`.

## Hard constraints

- In the lean loop, no code decides from request text that an unattended write is authorised.
  Only a structured call supplies the tool and values for unattended execution.

- Keep web-page wording out of engine strings. The entry supplies approval
  instructions, button labels, workbench links and other adapter-specific text.
  Use the web entry for the host parity recordings.

- The engine reaches models, Revit, time and the call log only through the
  bound ports. Bind in the consuming task with `Harness.bound()` or
  `Harness.collect()`. A yielding generator must never own a port binding.

- Keep FastAPI and Starlette out of core modules. Keep the CLI usable without a web host.
- Keep MCP SDK imports inside `mcp_server.py`. Only the designer approves a
  write. Request and answer may read Revit and prepare a card. A lean model card
  requires a human prompt. Structured calls honour the unattended exclusions before contacting Revit
  and share the MCP server's process-wide unattended execution budget.
  Keep the card pending if a prompt fails. For other model profiles, auto
  must use `auto.decide` on the proposing turn. Client mode requires the
  owner's per-call permission prompt. Never accept a caller-provided confirmer.
- App-server approval mode comes only from the owner's command line and defaults
  to `none`. There is no unattended mode. In `person` mode the server trusts the
  client program to approve a card only after a person acts on it. A write sent
  with `call` executes immediately in this mode unless `dryRun` is set, and the
  unattended exclusions do not apply. The namespaced exception to the confirmer
  rule is the ledger identity `designer:app:<name>`. The server takes the name
  from `--client-name` if supplied, otherwise from the client's `initialize`.
- Use httpx for OpenAI-compatible HTTP. Do not use a vendor LLM SDK.
- Access Revit only through the published `revit_bridge` package.
- Read API keys only from the environment. Never put a key in a file, log, event or trace.
- Use ASCII typographic symbols in code. Preserve functional Chinese literals.
- The only Markdown files are README.md, CHANGELOG.md and CLAUDE.md.
