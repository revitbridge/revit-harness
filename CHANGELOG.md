# Changelog

## [Unreleased]

## [0.2.0] - 2026-12-08

### Added

- The planner can open a view by an ID from this thread's views query.
  When views share a name, the designer can choose by type and level.
  The approval card shows the exact name, type and ID. The receipt reports
  a rename and flags a returned ID that differs from the approved ID.

### Changed

- Requires `revit-bridge==0.15.0`. By-ID activation requires Revit Bridge
  add-in 0.7.0 or later and its `features.activate_view_by_id` capability.
- The optional port method is `open_view(name=None, *, view_id=None)`.
  Existing name-only ports, by-name card text and by-name card IDs retain
  their 0.1.3 behavior.

## [0.1.3] - 2026-12-08

### Added

- The optional `RevitPort.list_views()` read enables `query("views", ...)`.
  The `embed.list_views(client, *, ledger, host, scope)` helper runs the local
  port's fixed, rolled-back dry run and maps bridge errors for embedding hosts.
  The ledger code head begins with `// revit-harness: list views (read only)`.
  A missing active view gives a null `active_view_id`. The snippet uses the
  same element ID conversion lambda as the bridge's built-in `create_window` pack.

### Fixed

- The view read retrieves up to 10,000 openable views. Type and name filters
  apply before the 4,000-character display limit. The result includes the
  total, the filtered count (`matched`), `source_truncated` and `truncated`
  so the planner can narrow a cut list. Each displayed name in `shared_names`
  includes its cross-filter candidates (type, level and ID) in `shared_views`.
- Before proposing a view switch, `open_view` validates against this turn's
  read when the read succeeds, including on form answers. Shared names and
  names missing from a complete list return candidates. If the read fails or
  a truncated source list omits the name, the tool accepts the exact name
  with a note that it was unchecked. The add-in checks the name on approval.
  The planner offers unique view choices and identifies shared views by type
  and ID so the designer can switch in Revit or rename one. Level choices
  with the same name still work. Available and matching suggestions survive
  activation errors, with control characters escaped and long diagnostics bounded.
- Queries and card checks reuse the first read or its error for the rest of
  the turn. If a read-only document or edit mode blocks the transaction group,
  the error asks the planner to get the exact view name from the designer.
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
