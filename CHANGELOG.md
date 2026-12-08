# Changelog

## [Unreleased]

## [0.1.1] - 2026-12-08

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
