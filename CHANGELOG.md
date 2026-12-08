# Changelog

## [Unreleased]

## [0.1.3] - 2026-12-08

### Added

- The optional `RevitPort.list_views()` read enables `query("views", ...)`.
  It lists openable views with exact names, types, levels, IDs, the active
  view ID, shared names and truncation status. The local port uses a fixed,
  rolled-back dry run and records it in the bridge ledger.

### Fixed

- The planner looks up names in one read before proposing a view switch and
  asks the designer to choose when several views fit. Available and matching
  view suggestions survive activation errors, with control characters escaped
  and long diagnostics bounded.
- When the final tool call fails at the model request limit, the designer
  sees the tool error as text.

## [0.1.2] - 2026-12-08

### Added

- The lean planner can activate an existing Revit view by exact name with
  `open_view`. The designer approves an `Activate view` card before the
  add-in switches views. When the add-in lacks the command, the harness asks
  the designer to switch in Revit.

### Changed

- `RevitPort`, exported from `revit_harness.embed`, gains
  `async open_view(name) -> dict`. The planner offers the tool only when
  the port implements the method.
- A card-event spec can carry `action: {"kind": "open_view", "name": ...}`
  with no `tool` field.
- `revit-bridge` writes the ledger entry for a view switch. It records
  `host:ui-only` and omits the approver's identity.

## [0.1.1] - 2026-12-08

### Changed

- The spec in card events now includes `omitted_defaults` and `card_hint`.
  The same proposal has a different `card_id` than in 0.1.0.
- Every approval card lists all omitted pack defaults under "Pack defaults".
  Task text in the stored spec fits on one line of at most 300 characters.
- A prompt-field mismatch returns `invalid_spec`. If an omitted pack default
  changes before approval, confirmation clears the card and returns `card_changed`
  before execution.
- Terminal output escapes control characters in model and Revit text and resets
  terminal attributes before displaying an approval card on a TTY.

### Security

- Normalize task text before hashing the spec and escape control characters in
  approval fields. The console, MCP prompts, app-server, embedded clients and
  confirmation gate reject cards whose fields introduce extra lines.

## [0.1.0] - 2026-12-08

### Added

- A single planning loop reads Revit project facts, asks for missing choices,
  and presents write cards for designer approval. Execution reports include
  element IDs and validation results in English or Chinese.
- Selection-target cards bind the document and element IDs. The optional
  `selection.set_by` field identifies a match with a confirmed selection write.
- The CLI, stdio MCP server and JSON-RPC app-server share a streaming service.
  Python hosts can check for pending decisions with `awaiting_designer(thread_id)`
  and `any_awaiting_designer()`.
- Named planner profiles, usage traces and repeatable task benchmarks support
  comparisons across model configurations.
- Structured `call` accepts explicit corners for `select_in_box` and
  `set_section_box`.
