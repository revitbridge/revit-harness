# Changelog

This project follows the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.

## [Unreleased]

### Removed

- **Breaking**. Removed the multi-role loops and specialist model routes, host
  parity recordings, web preset, mentions, selection-origin tracking, sketches,
  saved workflows, multi-step plans, view captures, unattended model-card evidence
  checks, and web bench comparisons. The built-in loop and default are now `lean`.

### Added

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
  CLI, MCP and bench support the same profile and confirmation policies.
- Host entries for terminal, MCP, web and adapter-defined confirmation steps.
  Python defaults to neutral. Bench records its entry and flags changes in comparisons.
- Unattended proposal instructions, a stop at the first card and recorded host
  request parity for reads, refusals and accepted proposals with supervisor reports.
- In-process task benchmarks across profiles, with per-role usage, trace
  cross-checks, repeat statistics, partial results and offline comparisons.
- Synthetic report turns through `Harness.report` and explicit, opt-in
  bench execution with designer attribution and unattended evidence checks.
- `run` and `chat` commands with streamed events, terminal forms, designer
  confirmation, per-turn profile selection and a UTF-8 JSON-lines protocol.
- Unattended first-card confirmation with the web host's evidence, selection,
  assumption and exclusion checks.
- Per-call model traces, optional request and reply files, and session usage totals.
- Python helpers for pending cards, ordered form answers and JSON-line events.
- Standalone CLI for offline model configuration checks and profile inspection.
- Role registry, hand-offs, plan and form data, and OpenAI-compatible model transport.
- Task-local ports, session and selection state, and a local Revit adapter
  for snapshot, query, proposal, direct-read, view, question and plan tools.
- Python turn engine with streaming events, form answers, role budgets and
  escalation, and designer confirmation with execution reporting. Its parity
  suite replays 19 conversations recorded from revit-bridge-web 0.3.0.
- Stdio MCP tools for requests, form answers, card confirmation,
  dismissal and status. The owner selects human elicitation, unattended
  evidence checks, a client permission prompt or disabled execution.
- Session-scoped MCP usage, stage and tool progress, and cancellation.

### Fixed

- Console and MCP form replies use the web form's localized punctuation
  and 8000-code-unit display limit.
- An open form after a proposal prevents unattended confirmation.
