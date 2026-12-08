# Changelog

This project follows the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.

## [Unreleased]

### Added

- Selection-target cards identify a matching selection set by a confirmed
  built-in pack in the same conversation. The hashed spec includes
  `selection.set_by` with the tool name and selected count.
- Embedding hosts can check for ready cards and open forms with
  `Service.awaiting_designer(thread_id)` and `Service.any_awaiting_designer()`.

### Fixed

- Execution reports show each validation check once, with its detail when available.
- MCP approval prompts show the selected element count in the card's language.
- Selection-target cards bind the recorded IDs to execution when a built-in pack's
  optional element picker can accept the entire set. Cards show up to 20 IDs
  from the current selection and the selected count, including on the device.
- Structured `call` accepts explicit corners for `select_in_box` and
  `set_section_box` without a selection-target refusal.
- Approval rechecks the document and membership before issuing a token. A change
  clears the card with `selection_changed`. A failed or incomplete selection read
  returns `revit_unreachable` and keeps the same card available for retry.
- Confirmation retires unused gate tokens on failure or cancellation. A failed
  preflight keeps the card available for retry. A dispatched write consumes it.
  A single cancellation during token issue retires the token before any write.
- Unexpected service failures log the traceback with request and exception
  payloads omitted and return `turn_error` to the caller.
- Active turns survive session expiry and eviction. The store evicts idle sessions
  without cards or forms first and returns `sessions_full` when every slot is active.
- Completed refusals and failures carry a machine-readable `code`.
- When a request includes images, the harness rejects replies whose base64 runs
  exceed 64,000 characters across text and tool arguments.
- Planar pack positions can match the x and y of a 3-D sketch point. A 3-D pack
  position still requires all three coordinates from one point for a sketch label.

### Removed

- **Breaking**. Removed the multi-role loops and specialist model routes, host
  parity recordings, web preset, mentions, selection-origin tracking, sketches,
  saved workflows, multi-step plans, view captures, unattended model-card evidence
  checks, and web bench comparisons. The built-in loop and default are now `lean`.
- Removed `TurnOptions.auto_policy`. Additional unattended tool exclusions
  now come only from the `AUTO_RUN_EXCLUDE` environment variable.

### Added

- Cards expose a stable `card_id`. Approval and decline can specify the displayed
  card's ID and receive `card_changed` if another card is pending.
  MCP accepts the optional ID on `harness_confirm`.
- In-process hosts can import `revit_harness.embed`, check `Service.has_thread`
  and disable image attachments and view capture with `TurnOptions(images=False)`.
  The service declares its AnyIO dependency.
- Raw per-turn element, image, point and text attachments for the service,
  app-server, MCP, terminal and bench. Lean reads selected elements in Revit,
  labels selection and sketch values on cards and can inspect the active view
  once with `look`. An optional vision looker shares the planner's call budget.
  Visual events and request traces omit image bytes.
- Approving with no ready card now returns `not_ready` (previously `invalid_spec`). Model-card approval
  requires a person label before execution.
- Transport-free thread and approval service shared by the terminal, MCP and
  bench. `revit-harness app-server` exposes protocol v1 over UTF-8 JSON-RPC
  stdio with streaming events, interruption and owner-controlled approvals.
- Query benchmarks can score required strings in the final reply with
  `expect_text`. Structured calls reject JSON floats for integer parameters.
  Lean approval prompts label omitted defaults, and the planner receives
  explicit instructions about duplicate proposals and confirmation.

- Structured CLI `call` and MCP `harness_call` execute typed pack parameters without a model.
  Lean model write cards require a person. The card labels request values and model choices,
  lists defaults and shows the read evidence behind Revit choices.
- A `lean` profile with a compact pack index, a bounded planner loop,
  Revit-derived parameter evidence and receipt reports in English and Chinese.
- In-process task benchmarks across profiles, with per-role usage, trace
  cross-checks, repeat statistics, partial results and offline comparisons.
- Synthetic benchmark feedback through `Harness.report`.
- `run` and `chat` commands with streamed events, terminal forms, designer
  confirmation, per-turn profile selection and a UTF-8 JSON-lines protocol.
- Per-call model traces, optional request and reply files, and session usage totals.
- Python helpers for pending cards, ordered form answers and JSON-line events.
- Standalone CLI for offline model configuration checks and profile inspection.
- Stdio MCP tools for requests, form answers, card confirmation,
  dismissal and status.
- Session-scoped MCP usage, stage and tool progress, and cancellation.
