# revit-harness

## Build and test

```sh
uv sync
uv run pytest -q
uv build
uv run revit-harness --version
uv run revit-harness check --models models.example.yml --harness harness.example.yml
```

`scripts/check_run_first_rows.py --model <open copy>` checks run-first row functions against real Revit
with a stub monitor. `scripts/check_built_coverage.py --model <open copy>` compares the `checks` of each
`harness_status.built` row with the row checks expected for that tool.

The suite runs in parallel worker processes. Add `-n 0` to run one test in a single process.

## Rules for tests

- Never write a test path, a temporary folder or a tool folder into the PATH that the machine
  keeps: not the user or system PATH in the registry, not `setx`, not a shell profile.
  A test that needs a different PATH sets it for its own process with `monkeypatch.setenv`.
- Do not start a tool that adds itself to the saved PATH on first run. If a test sets
  `DOTNET_CLI_HOME`, it also sets `DOTNET_ADD_GLOBAL_TOOLS_TO_PATH=0` and
  `DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1`.
- `tests/conftest.py` compares the user's saved PATH before and after the run and fails the run
  if an entry was added. Do not remove or weaken that check.
- Each test uses its own port and `tmp_path`, and shares no file or process state with another
  test, so that the suite stays correct in parallel.
- Keep the suite small: one case per rule, refusal code and boundary; at most 12 cases per
  parametrized test unless each case is a shipped item's own contract; no file per review round.
  A new test replaces or extends the one that covers the rule.
- Run C# stand-ins with a 60-second timeout and an unhandled-exception handler that writes to
  stderr and exits with code 1, keeping the inherited `SetErrorMode` and `CREATE_NO_WINDOW`
  on Windows so failures never open desktop dialogs.

## Build identity

- `build.py` caches `build_identity()` once per process. Both chat-approval
  `harness_status` views expose `build` with `package`, `commit`, `tag` and `label`.
  Prefer `REVIT_HARNESS_BUILD_TAG` (1-40 ASCII letters, digits or `._/-`),
  then the last matching `test/` tag in lexical order, then `package+commit`
  with seven hash digits, then the package version.
- Record the label in `build` on new history, trace, evidence companion,
  extended ledger and report rows. Store the saving build in
  `harness/new_tools.json` at `tools[].build`. Preserve pack files and 0.2.0
  replies. Missing labels stay unknown through reads and rewrites.

## Layout

- `written_code.py` checks code the model wrote (duplicate guard, pack validation, sandbox review, compile check), builds its card and saves reusable tools after a successful run. `evolution.py` verifies and archives replacements. `new_tools.py` stores pending reviews, kept template digests and the process's recent tool changes.
- `engine.py` owns session locking, pending cards, confirmation tokens and execution. `lean.py` runs the planner, meters model calls and reports execution receipts. `lean_context.py` builds the pack index, reads live project facts and remembers execution results. `lean_spec.py` binds typed parameters and Revit choices for model cards and structured calls.
- `models.py` resolves the configured roles. `monitor.py` requests a single structured assessment for review, tool selection, duplicate classification or parameterization. `profiles.py` loads lean variants and budgets. `llm.py` implements the model transport. `trace.py` records usage and optional redacted request bodies.
- `ports.py` binds dependencies to the consuming task. `local.py` implements the Revit port, `packs.py` adapts bridge pack data and `direct_reads.py` executes built-in read-only packs. Tests use a private TCP fake in `tests/fake_revit.py`.
- `session.py` holds bounded conversation state. `questions.py` verifies form answers. `entry.py` supplies client approval hints. `events.py` serializes events and `driver.py` composes form replies and turn outcomes.
- `clients.py` matches MCP client names to approval fallback adapters.
- `service.py` owns threads, streaming, approval decisions and cancellation. `write_batch.py` binds ordered writes. `cards.py` defines the shared card and prompt size limits. `approval.py` renders the designer prompt for proposal checks and confirmation. `batch_results.py` bounds batch receipts and saves their full evidence on a cut. `auto.py` holds structured-call exclusions and the execution budget. `app_server.py` exposes the protocol as JSON-RPC over stdio.
- The terminal (`cli.py`, `console.py`), MCP (`mcp_server.py`) and `bench/` are service clients. The bench measures tasks in fresh sessions and compares saved results.

## Base helpers

- Load only the packaged `helpers/<name>.yaml` catalogue at startup. Reject
  malformed records, duplicate C# names, missing or cyclic dependencies and
  sandbox failures. Allow `OffsetLoop` to prefix `OffsetLoopEach`, `OffsetLoopOn`
  and `OffsetLoopEachOn`, and `OffsetLoopEach` to prefix `OffsetLoopEachOn`.
  Reject all other prefix pairs. Match whole
  identifier tokens. Keep each record to a version, signature,
  English summary, group (default basic), returns, units, tags, applicability, exclusions, dependencies,
  minimum Revit year (default 2024), complete local function and short example.
  Designer data cannot extend this library.
- Before writing geometry code, list helpers or query a group with
  `harness_tools` and `kind: helpers`. Give the helper and reason in
  `considered` when no helper, tool or API example fits. Supply up to 12 names
  in `uses`. Append missing base calls in first-use order before applying
  that limit, skipping caller declarations. Retry checks once for missing
  helpers named by CS0103. Report `uses_added` and mark those names beside
  the resolved versions on cards. Show the caller's numbered body.
  Bind the pins to the card ID. Apply the usual body limits before adding
  dependencies in order. Limit combined source to 120,000 characters for
  probes and ask mode, 176,000 for unattended writes. Review,
  classify, compile and execute that source, including for probes. Report
  caller lines from one and identify library errors with `in_helper`.
- Save only the caller template and exact pins including dependencies. Missing
  pins make a tool unhealthy. Bump the version for any body change and retain
  `<name>@<version>.yaml` while a shipped default references it. Parameterize,
  compare tokens and find scene literals only in caller code. Replacements may
  change helpers under the same structural checks.
- Give the planner and coder rows on request. Give the rewrite writer the
  original pinned source and rows for its helpers plus at most six ranked
  against the task. Store reviewed effects beside the exact hashes in the
  manifest and test them against the computed effects. Put used
  signatures, summaries and units after caller code under `trusted library source`
  in monitor briefs. Show the body hash and model effects for exact shipped
  pins and the full body for all other helpers. Include each name and version
  once per batch or rewrite. Preserve the author's brace spelling for
  review and mark placeholders in the parameter table. Hash the rendered
  source including helpers. For ambiguous spellings, local packs retain
  `brace_escapes` offsets for display only. Re-escaping the displayed
  template must reproduce the stored template. Rewrite reviews have no question round.
- Load the packaged `guides/<name>.yaml` records at startup. Validate every
  helper reference. Use `harness_tools` with `kind: guides` and `names` to get
  rules and helper signatures. Track full reads in `harness_status.guides_read`.
  A guide may give one `short` form per rule for `start`. Full reads never include it.
  `rules.py` is the only source of the sentences in the chat instructions, the `planning` guide, the tool
  descriptions and the `next` of `use_source`, `use_levels`, `use_rows` and `use_builtin`. A guide takes its rules
  and short forms from there with `rules_from: <group>` in place of `rules` and `short`. Never write a sentence
  twice and never edit instruction text by replacement: a rule's tags say which experiment switches drop it.
  The 0.2.0 texts are separate constants.
  Use the usual BM25 threshold on trigger phrases to add at most one guide
  to a writer's prompt. The short `defaults` guide has no triggers and is
  available only on request. Keep defaults there and point to them from
  geometry and helper advice. Never put guide text in code or send it to the monitor.
  For geometry changes, read the model reference in the same code that uses it.
  Prefer existing loops. Offset, copy or split the geometry and preserve arcs.
  Use coordinates from the task only if the model has no reference.
- The outer-boundary helpers are advice only, with `confidence: simple` for
  one component with one inner ring and nothing unread, and `undetermined`
  otherwise. Probe contacts with `UnionStatus` and use `OuterBoundary` to skip
  open components, report their gaps and fail if no outline remains.
  Enclosure requires an inner ring and no free ends. Report `unread` with reasons and mark incomplete
  whenever input or contact information was dropped. Pass `gapMm` only when the
  designer explicitly asks to close gaps and gives the length. Never choose
  it or list it in `derived`. Report every bridge.
- Do not ship a helper until its checks in `scripts/check_helpers.py`
  or `scripts/check_geometry_helpers.py` pass on real Revit. Record each tested
  year here. Use a small open test project with a
  basic wall, floor type, level and material. Each helper gets a separate
  rollback-only probe. The earlier helper checks passed on Revit 2026 (2026.5).
  The 29 base geometry checks passed on Revit 2026.5. Revit 2024 and 2025
  have compile checks only. The `SlabRegions` helper check and two
  runs yielding seven slabs passed on Revit 2026.5. By owner decision retain
  `status: experimental` for `SlabRegions` and `BoundaryOffsetsMm`.
  The `LevelElements`, `CopyToLevel` and `TopsNotAtALevel` checks passed on
  Revit 2026. Compare a level's document with `Equals`, never by reference.

## Hard constraints

Use bounding boxes only for multi-discipline clash coordination, coordinate transforms and
box-based view tools, and confirm elements by their own constraints, offsets, host and location
(a new hosted instance has a valid Host immediately but needs one regeneration before reading
its location point or head height).

For every step before a Revit row or write action (task book 35):

1. If Revit refuses or fails the action, run it without a pre-check. Catch the failure in
   that row's SubTransaction, roll back and report Revit's own message.
2. If Revit silently accepts a wrong result, check the element's parameters once after
   the action in the same callback. Do not predict the result before the action.
3. Keep a step in front only for an action that cannot be undone (delete, save, export
   or link) or when the designer's personal decision depends on it.

Keep model-written code safety review, the in-callback document identity guard, per-row
transactions and fixed checks, secret redaction and `use_builtin`. Preserve ask mode and 0.2.0.

Embedding hosts import their in-process API from `revit_harness.embed`. A host may
raise `ApiError` subclasses from its ports to return a status and machine-readable code.

- In the lean loop, no code decides from request text that an unattended write is authorised.
  Only a structured call supplies the tool and values for unattended execution.
  A calling agent may use `harness_call` for values it worked out. List those
  supplied parameter names in `derived`. Never present a derived value as stated.
  On the default direct route use `harness_request` for a sentence the agent
  cannot map. On the delegate route send the designer's words and context
  there first. Routing never grants approval.

- Client approval wording belongs in the entry. Visual clients attach through the protocol.
- Context is turn-local data and never authorizes a write. Only the harness reads
  element facts, interprets images or decides to capture the view.
- Never log image bytes or base64, including in errors, events, the ledger or
  request traces. Record image dimensions, sizes and hashes.

- The engine reaches models, Revit, time and the call log only through the
  bound ports. Bind in the consuming task with `Harness.bound()` or
  `Harness.collect()`. A yielding generator must never own a port binding.

- Keep FastAPI and Starlette out of core modules. Keep the CLI usable without a web host.
- Keep MCP SDK imports inside `mcp_server.py`. Except for the monitored client
  policy described below, the designer approves writes in ask mode.
  Request and answer may read Revit and prepare a card. A lean model card
  requires a human prompt, or the designer's standing grant for that tool given in a prompt
  (ask mode, this process only, never an excluded tool, never a structured call or written
  code, only a card whose every value is the tool's declared default or the designer's own
  selection, not one the assistant set; `traceable` in `mcp_server.py`), or the
  designer's wider grant for every change, given the same way, which also covers model-chosen
  values, structured calls and clean written code. Under the wider grant a careful card
  (`CAREFUL` and `MCPHost.careful`: an excluded tool, a listed hard-to-undo tool, a new tool
  still pending the designer's review, a user tool without a matching kept digest, a tool whose
  origin, review files or code cannot be read, and code - written now or stored in a user tool -
  that may delete, that calls by name, id or parsed text at run time, or
  that keeps running after the run through an event subscription of any name, a registration,
  an updater, a timer, a thread, asynchronous dispatch or a continuation) never runs unseen
  except for approved template reuse and the measured run-first path below.
  In direct ask mode with chat approval enabled and a conversation or
  project grant for every change,
  send every `harness_code` card and every careful card to the separate
  `roles.monitor` model, allowing approved template reuse and the run-first path defined below.
  Include derived writes and review the whole marked
  batch as one card. Skip ordinary built-in calls. The monitor receives only
  bounded, redacted data. Remove optional history first to fit the
  160,000-character brief. An oversized required brief or installed
  body is a rejection (`monitor_rejected`). Never fall back to agent
  review for an oversized card. The monitor has no actions and cannot
  change code or values.
  With chat approval, record each monitor approval of a user tool (saved or row function: first run,
  preparation, replacement, run-first approval) in `approved_tools.json` beside `new_tools.json`, atomically
  under the registry lock: case-folded name, template and pack file SHA-256, version, exact helper pins,
  saving build, approving `monitor_evidence_id` and time. A designer's keep or `tools --trust` also counts.
  With a configured monitor, under a wide grant or autonomy, a single structured call or row table (not a
  combined `calls` batch) to a user tool whose installed
  bytes, version and pins equal a record runs like an unattended built-in creating tool, on any connection
  and in any process: no review, confirmation or grant charge beyond a built-in's. Count it in
  `builtin_since_review` against the 500-write limit and review the card that would pass it.
  Record `monitor: "tool_approved"` and the approving evidence ID in the result, ledger, histories and
  unattended report, and count it in `harness_status.monitor.tool_approved`. Keep `agent:derived` and
  list `derived_unreviewed`. Row tables need no `expect`. Other structured calls still require it
  and are reviewed after a failure of this tool on this document or a careful rendering.
  Review careful code, excluded, hard-to-undo, single-use, unhealthy and hidden tools, personal
  approvals, batches and every card under `--review-every-call` as before.
  Review a new function (a new row function under autonomy may run first, see run-first), `replaces`,
  a background rewrite and changed bytes, pins or version. A token-equal
  parameterization carries the approval to the published bytes and reports `approval_carried`.
  Never approve by name alone. A monitor rejection, a table whose rows all fail, `run_differs_from_dry_run`
  or the designer's discard removes the record. Some failed rows do not. An unreadable or corrupt file
  approves nothing and is set aside as `.bad` on the next write. The record is not the designer's trust
  and writes nothing to `kept_tools.json`.
  For calls no record covers, reuse a monitor approval only for a
  structured call to a user tool. Apart from values marked `derived`,
  pending designer review must be the only reason for care.
  The monitor approved the code, the calling agent owns the values, and
  `expect` checks the outcome.
  On that path require the same connection, mode ticket, file digest, version and helper
  pins as a monitor-approved run. A verified written run also qualifies
  when the published defaults are token-equal to the approved body and
  parameterization was `applied` or `nothing_to_add`. Require `expect` and no
  previous failure for this tool on this document. There 19 calls in a row may
  skip; the twentieth is reviewed and resets the count. Rejection,
  unavailability or cancellation of a started review revokes connection approval
  for every user tool on the card and blocks its code from run-first.
  Apply the same revocation and rejection counts when a question with
  blocking grounds becomes a rejection.
  Review derived writes before execution except on approved templates, approved tools and
  unattended built-in creating tools. Review excluded or hard-to-undo tools and
  code that may delete, call indirectly or keep running before execution.
  Skip a batch review only if every entry qualifies. Keep the approval identity and charge
  grant capacity as usual. Record `monitor: "template_approved"` and the
  approving run's `monitor_evidence_id` in the result, ledger, grant and
  autonomy histories and unattended report. Preserve `agent:derived` and
  list the names in `derived_unreviewed` on reuse with derived values.
  Count these calls in one line in the unattended report, once per spent
  batch entry. Count skipped cards in
  `harness_status.monitor.skipped`. Disable reuse with `mcp --review-every-call`.
  The calling agent owns the supplied values. The monitor checks safety
  and consistency. Neither the monitor nor a code writer should rederive
  or replace those values. Accept one structured verdict (`approve`,
  `ask` or `reject`) and a reason of at least 20 characters. Reject only for
  `destructive` (deleting or overwriting beyond the named task),
  `out_of_scope` (unnamed elements, documents, files or settings),
  `irreversible` (effects undo or rollback cannot reverse), `mismatch`
  (hidden or misdescribed actions), or `unsafe_code` (unfiltered writes
  across the model, swallowing write exceptions or fixed element IDs or
  coordinates in reusable code without parameters). Missing or unknown
  rejection grounds make the reply malformed. After three monitor
  rejections on this connection for either the save name or the normalized
  token sequence of the body, stop autonomous resubmission. Renaming,
  spacing and comments do not reset the body count. Keep host size blocks
  out of rejection memory. Do not group built-in calls by target.
  `harness_call` and `harness_code` accept optional
  `context` describing intent, chat decisions and sources. Redact it,
  keep the first 1,500 characters and report `cut: true` on truncation.
  Bind that text to the card ID. Reject context on
  chat confirmation before consuming the ticket. Put
  it after host facts as `caller's account (not verified)`. Neither it
  nor an answer authorizes a write, overrides host facts or grants access.
  Under autonomy or a wide grant suggest adding missing context.
  A monitor may ask its caller about a missing fact or value conflict
  once before execution. In unattended mode restrict this to checkable
  facts. Answer from the task, probes or documented defaults. Count a
  question only on delivery. Drop open questions when their mode or scope
  changes or a grant runs out. Decline and submit a new card if needed.
  Give the actual value, conflict and discrepancy in one question.
  Return `monitor_question` without spending capacity.
  Correct code in the same session to replace its open monitor question.
  Never dismiss another session's card automatically. Use `harness_decline`
  for a separate card the correction replaces, or use `harness_confirm`
  with the same session and card IDs and `monitor_answer` (1-800 characters).
  Probe model facts in that session first. Recheck the original proposal,
  connection, prompt and approval scope. Send the same brief with new host
  probes, the question and `caller's answer (not verified)`. Allow at most
  five questions per connection in a sliding window of 20 executed cards.
  A second or over-limit ask without a blocking ground becomes approval
  with the whole question as one additional note, except on a high-risk card (`MCPHost.high_risk`:
  an excluded or hard-to-undo tool, or code that deletes, calls by name or keeps running). That card
  does not run: return `autonomy_unavailable` with the whole question in `monitor_question`, revoke approvals
  as for an unavailable verdict and leave the card to the designer's own decision. A derived value or a
  pending review alone is not high risk. Keep remaining doubts
  in `monitor_notes` in the result (unattended chat replies keep a count and the first note's first
  160 characters), ledger, review and autonomy histories and unattended report. Notes allow execution.
  An approve permits the exact card under the existing grant after
  rechecking scope and capacity. A reject returns `monitor_rejected`.
  That proposal then requires the designer's own once decision in the form,
  window or chat. Agent review cannot override it. Remember the first
  rejection for each of the last 64 distinct rejected executions per
  connection, even across dismissal and resubmission. Hash ordered
  execution projections including the tool or combined code, parameter
  values, `expect` and document ID. Ignore task wording and snapshot
  revisions. Bind tickets to the full spec as before. Apply the designer's
  own valid form or chat answer even if another matching proposal was
  rejected while the question was open.
  Redact whole monitor replies. Impose no length or note count limit on
  reasons, questions, notes, explanations or parameter descriptions.
  Preserve complete replies in the trace and review text on the run.
  Outside brief status, apply display limits only to the whole item on that surface. Keep
  brief limits and output-cut handling unchanged. Report `trimmed` as zero.
  Retry malformed verdicts once as for a timeout. If the monitor is absent,
  late, cut, still malformed or fails, report
  `monitor: "unavailable"` and `monitor_cause`. Require a separate agent review.
  Return `agent_review_required`, then require `harness_confirm` with the
  session id, card id, `review` and reason. Delegate and direct
  `--no-chat-approval` use agent review for these cards even with a
  configured monitor. Other monitor operations remain available.
  `harness_call` and `harness_code` take no review. The base monitor deadline
  is 20 seconds (owner flag `mcp --monitor-budget`). Triple it for every
  review and parameterization regardless of brief size. Extend either
  stream once by half its deadline for a reply delta in the final quarter,
  capped at the last two seconds. After timeout or transient transport
  failure, repeat either operation once with the same request and budget.
  Keep selection and relation at one base deadline each. Label usage
  and timing with `monitor`. Log each attempt
  separately and report the brief length in timeout diagnostics. MCP usage
  sums time by role and model. A missing count makes that total unknown.
  A structured write with a derived value shows `source: agent` and `agent:derived`
  on the card and in the approval prompt. With a per-tool grant or no grant, the
  designer approves each structured write in ask mode. Conversation and project
  grants require review for derived writes unless the card qualifies for
  template reuse. Without a wide grant, `review`
  changes nothing. Of installed packs, only built-ins qualify for read-only handling. Auto and
  client modes refuse a derived write with `lean_needs_person` before contacting
  Revit or recording evidence. A reserved run that is refused before it is sent
  does not count. Track the ask-mode grant budget per connection.
  Per-tool grants, conversation grants, project grants and autonomy
  share `MAX_GRANTED_RUNS` there. Spending or renewing a grant on one
  connection leaves the others' budgets unchanged. Structured calls
  honour the unattended exclusions before contacting Revit. The auto
  mode execution budget remains process-wide.
  A read-only `calls` batch takes 1-50 direct built-in reads. Validate all entries before
  contacting Revit, reject selection targets, and recheck direct-read eligibility
  at execution. Return one ordered receipt or error per entry and continue after
  an individual read fails. Limit each returned entry to 20,000 JSON characters
  and the batch response to 200,000. Mark shortened entries with `cut: true`
  and the session memory's original-length and shown-length marker. Keep the
  complete redacted entry in `batch-<evidence_id>.json` beside its ledger.
  Prune only matching companion files, oldest first, to 200 files and
  50,000,000 bytes. A pruning failure must preserve the read receipt.
  Report a companion write failure in `evidence_warning`.
  A write-only MCP batch takes 1-50 installed, eligible structured writes with chat
  approval or 1-20 without it, on one ordered, hashed card.
  Validate every entry before releasing the card.
  Refuse mixed reads and writes, selection targets, unkept user tools, code
  and dry runs. Refuse `CAREFUL` built-ins in every batch.
  `set_parameter` is not careful when its `element_ids` names 1 to 50 distinct positive whole numbers,
  as comma-separated ASCII digits or one integer (`explicit_ids` in `mcp_server.py`). An empty value
  means the Revit selection and stays careful. Such entries share one card and one review.
  Classify batch entries by the installed pack. Refuse an unknown name as unknown, naming a matching
  helper, row source or guide, never as a mixed batch.
  Allow otherwise eligible pending user tools in
  monitored batches under a wide grant or autonomy, applying the approval
  rule to the whole card. Keep complete supplied params and derived marks
  and complete display lines on a proposal of at most 60,000 JSON characters.
  Put optional `expect` inside each writing user tool entry of
  `harness_call.calls`. Refuse a top-level batch `expect`. Ignore `expect`
  on built-ins and report it in `ignored`. Under a wide conversation or project grant or autonomy,
  reject the whole batch with `expect_required` before any entry runs
  if a user tool lacks checks. Recheck at confirmation, including the
  first autonomy decision. Show each expectation on the card, in the
  prompt and in the monitor brief. Measure counts around each entry's
  own dispatch. A failed check stops the batch and leaves that write
  and earlier writes in place.
  Apply the strictest entry's single-call approval rule once, with no per-tool
  grant option. Check the current project grant when preparing a batch. Its
  card prompt is the only designer decision for the set. When a wide grant
  covers every entry, review the entire marked card unless the whole batch
  qualifies for template reuse or consists of eligible unattended built-in creating tools.
  If the grant cannot cover the batch, prompt the designer. Show the entry count in
  the form title. At 30,000 prompt characters, show complete leading entries
  with all values and marks, the host cut marker and the omitted count.
  Refuse if the first entry or full proposal cannot fit.
  Reserve the entire batch before execution in auto mode or when a grant
  or review under a grant approved it, except for unattended cards that
  skip review as built-in creating tools. Charge only spent tokens. A designer's
  once or all answer consumes no grant capacity for that batch. Refuse an
  unaffordable auto batch before issuing a card.
  Compare the card's starting fingerprint before the first write, even when
  the document change number matches. Keep
  each write's document guard, bridge token, preconditions, validators and
  ledger row. Stamp each attempted entry with one-based batch membership.
  For subsequent watched entries, compare the current project revision with
  this batch's preceding post-write observation. On legacy add-ins only the
  document identity can be verified between entries. Stop on the first
  failure, document/watcher switch or interrupt between entries. Keep completed writes and the read batch receipt limits.
  On run-once routes omit the executed batch card and return ordered successes with `index`, `ids`, any `notices` and available journal classifications.
  Keep full redacted successes beside the ledger, full `failed` and `not_run` details in the reply and 0.2.0 replies unchanged.
  Report completed and total writes followed only by failed indexes, with category totals in `counts` and placement notices once per batch.
  A partial batch cannot be replayed.
  Keep the card pending if a prompt fails. Client mode requires the owner's
  per-call permission prompt for structured calls. Never accept a caller-provided confirmer.
  The one exception is the MCP approval prompt in ask mode: it may return `service.Approved`
  with an identity listed in `Approvals.identities`, and the service records that name for that
  one approval: `designer:mcp-grant` or `designer:mcp-call-grant` for a run under the designer's
  conversation grant without a prompt, `designer:mcp-project-grant` or
  `designer:mcp-call-project-grant` under a project grant, `designer:mcp-chat` for a one-time
  approval relayed in chat, `agent:mcp-review` for a card the calling agent
  reviewed and `monitor:mcp-review` for one the monitor reviewed. The caller
  never supplies the name. Keep reasons in `MCPHost.agent_reviewed` and
  `MCPHost.monitor_reviewed` respectively.
- Written code (`write_code`, `harness_code`) reaches a card only after the duplicate guard,
  the sandbox review and the add-in's compile check; never skip the check when the add-in
  lacks it. Reads through written code use `harness_code` with `probe: true` and only
  the bridge's `dry_run_code` through the bound port. Require the same secret,
  sandbox and compile checks. Allow 24,000 caller characters for probes,
  without line limits. Check executable tokens for document deletion
  and effects that survive rollback. Give the token and physical line.
  The bridge sandbox reserves the word `dynamic`. Rename a simple local
  of that name only for a probe, before sandbox review and compilation.
  For agent probes, rewrite checks and publication, exempt only the exact
  packaged `CircuitLoops` v1 and v2 bodies for temporary room cleanup.
  Check the caller and dependencies normally. Keep the combined source
  careful for calls to the published tool.
  Apply the lexer-based side-effect check to combined source including
  pinned helpers. Return `probe_refused` for operations that can outlive
  rollback, including file and process APIs, saving, exporting, printing,
  opening, creating, closing or copying documents, posted commands,
  application property writes (including aliases and tuple targets),
  transmission or model path writes, worksharing checkout, synchronization,
  reloads and loading families or links from files. Check executable
  interpolation expressions and ignore ordinary string and comment text.
  Success requires
  the bridge to confirm both success and rollback. A probe never makes a card,
  asks for approval, spends a grant, or saves or replaces a tool. Charge the
  unattended execution budget and keep the write counter unchanged. Share bounded,
  redacted probe results as host data with the planner and the review monitor.
  Cut probe results at 20,000 characters. Keep the last five successful
  probes per connection for rewrite evidence.
  A code card uses the bridge's `execute_code` action, is a model card, is never
  `traceable` and never runs in the auto, client or never modes or with `run --yes`; under the
  designer's grant for every change, code that passes every check runs and is reported.
  In ask mode show the whole caller body, up to 120 lines, 8000 characters
  and 400 characters per line. Recheck at confirmation and on user tool
  calls, even after a keep. Allow 64,000 caller characters without line
  limits on unattended connections. Before unattended compilation, measure
  the required monitor brief including numbering, escaping, helper metadata,
  context and flagged lines. Refuse above 120,000 characters with the measured
  size. Measure the old and new bodies together for rewrite review within
  the full 160,000-character budget.
  At unattended proposal and at save, wrap lines over 400 only between
  code tokens. Keep the result only with identical tokens and passing ask
  limits. Preserve strings, characters, comments and interpolation holes.
  Hash, compile and run the rendered proposal with pinned helpers. Save
  the wrapped template with the usual brace escapes and pins. Never mutate
  the approved body or its receipt during save.
  Under autonomy or wide grants, require `expect` for writing user tools and saved code.
  With chat approval require `description` and `expect` for preparation and replacement.
  Default an omitted description to the task for probes and run-once code.
  Default `considered` to an empty list and allow free text of any length up to the existing limits.
  Require a non-empty reason for similar user tools.
  Without `expect`, report `expect_missing: true` and signed `counts_measured` by category (null without a reliable journal).
  Return `done` only when journal classes confirm both `nothing_removed` and `nothing_moved`, otherwise `check`.
  For `harness_code` writes and probes add a (code, message regex, action) row to `api_hints.RULES` only for a real diagnostic seen in a run.
  Give a hint or repair only the reported caller tokens, repeat checks once and review and store the corrected source.
  Repair room finish names to ROOM_FINISH_{FLOOR,WALL,CEILING,BASE}, wrapper document.NewOpening to document.Create.NewOpening
  and FailureMessage.DescriptionText to GetDescriptionText(). Give hints for other opening receivers, Family.FamilyManager and Warning.
  Hint get_BoundingBox(view) for BoundingBox[view] (CS1546) and getBoundingBox (CS0122).
  With chat approval, `api_hints.token_hints` adds a reply `hint`, never a refusal, at most once per rule per connection.
  Code that creates an element and reads its bounding box, or reads a value after Regenerate, hears that fixed row
  checks decide creation and that a set reads its old value until regeneration. Code reading a room's Name hears to use ROOM_NAME.
  Report `auto_fixed` on success or the original code and both diagnostic lists on recompile failure.
  Personal approval and per-tool grants still allow omitted expectations.
  Show 1-12 expected category changes for chat `harness_code`, otherwise 1-5 (`added`, `deleted` or `unchanged: true`)
  after the summary and before the code on both surfaces. Run the bridge's
  `count_delta` reads around the guarded write. Report signed expected and actual
  changes. Preserve the installed pack validator alongside these checks
  in the receipt and ledger (an unattended chat reply omits a validation that passed).
  Post-commit check failures leave the write in place.
  Never retry, save or queue it
  for review. Report up to five changed categories on a mismatch using
  verified counts and the write's journal interval. With chat approval
  keep the last 20 failures by tool and document in process memory.
  Match written failures by save name or normalized body tokens on that document.
  Show `previous_failure` on later cards and in monitor briefs. Advise a
  probe unless stale, flag dropped checks and clear on checked success.
  Never block a card or add a rejection ground for this history.
  Before monitor or compilation refuse `scene_literal` on a template to
  be saved with literal element IDs (also through locals and casts) or
  groups of at least three four-digit coordinates in XYZ, point or array
  expressions. Give lines, literals and model lookup or parameter advice.
  Exempt probes and one-off writes. Use the same sites for `single_use` in the monitor and
  saved row regardless of parameter count. Include numeric defaults used
  as IDs there. Keep the digest in `single_use_tools.json` and omit these
  tools from duplicates except during active generalization.
  Without rows, new `harness_code` writes run once with an optional label, skipping relation and saving.
  Ignore `single_use` on this path and preserve preparation and replacement.
  On the 0.2.0 protocol, save by default and honor `single_use: true` for a one-off write without discovery.
  Preserve the 0.2.0 field, review, compile, approval, grant and evidence rules.
  For run-once writes, block exact duplicate code and keep `similar_tools` for installed and pending
  user tools. On success show up to three lexical built-in matches in `builtin_alternatives`.
  Use `run_once_<digest>` as the identity and show any supplied name only as `label` on the card and report row.
  Refuse installed, pending, helper and hidden names with `name_taken`.
  For a taken one-off label, suggest omitting or changing the name. Keep the hidden-name message unchanged.
  Append redacted rows to `harness/run_history.jsonl` under the registry lock.
  Skip rows above 80,000 JSON characters with `history_skipped` and reason `too_large`.
  Above 260 rows, compact to the newest 200 valid rows.
  Read candidates on a worker thread outside the lock.
  Record run-first writes immediately and compare them only after clean approval.
  Mark unapproved or problem runs `rejected` and exclude them from both sides of discovery.
  `DISCOVER_REPEATS = False` disables background compare and extract and hides their status fields.
  Keep parameterization and the generalization queue independent. The following discovery rules apply only when enabled.
  After the reply, `discovery.py` uses background monitor slots to compare up to three earlier runs
  and three user tools across documents in this data folder.
  Serialize discovery per host and report drops beyond five waiting jobs.
  Give `compare` twice the base deadline. Use the background rewrite writer, limits and retries for
  `extract` and trace it as `coder` or `planner`. Without a writer, report `extract_skipped` with
  `no_writer` once per connection and make no request.
  Preserve common code from the newer example and parameterize differences or read them from the model.
  Use the newer defaults and a list, table or model loop for varying unit counts.
  The owner's `--no-generalize` disables both operations and background rewrites.
  If the newer match created nothing, report `extract_skipped` with reason `nothing_created`.
  Check the pack, scene literals, sandbox and compilation, then verify defaults with confirmed rollback
  on the matching open document, requiring a positive delta for each observed created category.
  Allow one repair and apply the usual stop on uncertain rollback.
  After checks, a configured monitor reviews the tool with both examples and no question round.
  A rejection records `extract_failed` with its ground and prevents publication.
  Mark both examples, record `extracted_from` on the pending tool and review its first call normally.
  With another document open, save with `verified: false` on the pending row, `extracted` event
  and `next_tools` entry and request `expect` on the first call.
  Report discovery in `tool_changes` and suggest each tool once per connection on each of
  `harness_state` and `harness_code` via `next_tools`.
  Chat execution paths are reads, one kind of element per table, and run-once code without rows.
  Refuse five or more additions in one model category with `use_rows`, ignoring dependants.
  Row tables run once. For code without rows, reuse the run-first measurement (`review_dry_run`).
  Only ask mode makes a separate size measurement (`rows_dry_run`) when needed.
  If a safe measurement is unavailable or incomplete, retain required approvals and compare IDs inside a bounded sub-transaction before commit.
  In both checks, `single_body: true` exempts only levels, grid arrays, views, materials and element types.
  Split creation by kind. Prefer `rows_from` (up to 5,000 rows) to 1-500 typed `rows`.
  Keep `each` products in key order, consecutive pairs, constants, skip and plus.
  List fixed readers with `harness_tools` kind `sources` and request names for examples.
  Read grids in name order, levels by elevation then name and other elements by ID.
  Levels rows carry `level_number`, the last whole number in the name (F2 -> 2, Level 10 -> 10), else null.
  Use bounded straight grid intersections, adjacent spans and the counter-clockwise box of crossings.
  Map outline points as semicolon-separated x,y pairs in millimetres. Report CAD rotations in degrees.
  Skip wall spans with multiple neighbours. Count unreadable geometry and other omissions by reason.
  For room_edges keep mid_x and mid_y on the boundary and project that midpoint onto the wall's location
  curve for wall_x and wall_y. Measure offset_along_wall from the curve start as the normalized parameter
  times the curve length. Round all three values to 0.1 mm. Count edges without a wall location curve under no_location.
  room_edges rows carry the room's `level`. Without a level argument they list every level by elevation, then name
  (unknown elevation last), then the existing order.
  Pass arguments as data to guarded reads and project copied facts outside Revit.
  Readers open no transaction and make no edits. The add-in behind bridge 0.15.1 compiles each
  send_code request and wraps even reads in a transaction.
  For `regions`, read PlanCircuit interior points on the named level and phase (default last) in that callback.
  Skip occupied circuits unless `without_room: false` and count missing points under `no_point`.
  Sort by Y then X rounded to 1 mm and return X and Y to 0.1 mm, area in square metres to two decimals,
  room occupancy, side count and `region` (the point as x,y text). Never create a room to read a circuit.
  Read linked and imported CAD through `lines` and `cad_blocks`. Never send raster images or PDFs to a model for rows.
  A future recogniser must store primitives (grid positions, line segments, block positions) as a `table`
  for one designer review before deriving everything else through these sources and mappings.
  Accept Markdown or CSV text and UTF-8 CSV, TSV or JSON files under repeatable `mcp --data-dir` roots only.
  A relative `table.path` is looked up in the `--data-dir` folders only, and its refusal names them.
  Keep cells as strings until numeric binding. Expose `_from` and `_to` for a whole cell matching
  `\s*(N)\s*(?:到|-)\s*(N)\s*` where N is `[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)`.
  Apply cross, exact one-match join, where, map and set, skip, then plus. Refuse empty sources with `no_rows`.
  Validate where operators and operands even on null fields. Only not_in matches a null field.
  Map a field or use value, mid, add, concat or lookup. In concat use field names and literal separators.
  Preview counts, up to three count_by fields, end samples and skipped counts without review or writes.
  A row write reply carries `rows_sample` with the first and last row, so no preview is needed for the count.
  Unattended chat replies omit it for typed rows and previewed tickets, and omit the preview samples.
  When a second named storey repeats the same table, add `next` advice once per tool and table, after the
  write: name the two storeys written and give the cross for others with an empty `storeys` list, so that
  sent as shown it writes nothing. Give none when the tops are not the next level. `use_source` without
  cross says the same. This advice never refuses.
  Count the final rows by source or mapped tool fields, preferring tool fields for shared names.
  Count missing source values on plus rows as null and list both field sets for unknown names.
  Cache 16 tickets per connection. Bind the exact rows to the input, watcher, document and change sequence.
  On a stale ticket recount, return `rows_changed` and require a fresh preview. Recheck before dispatch.
  Limit guarded row writes to 128 rows per callback.
  Count typed rows per tool, connection and document across calls, so tables of 12, 16 and 16 rows add up.
  In unattended mode, run typed rows as supplied. Never read primitives or levels to find a replacement
  for a typed table or preview. Report `typed_rows_reason`, and `keep_reason` where no other rule uses it, in
  `ignored`. Above 20 rows, build `rows_typed`
  from the supplied fields. Name the tool and the table form in it, so one tool's notice does not hide
  another's. Use the existing cross-level advice when a table repeats on another storey.
  `level` in `rules.py` says per mode whether `use_source`, `use_levels`, `use_rows` and `use_builtin` refuse or
  only hint, and enforcement reads it. `use_rows` has no reason field.
  With chat approval, `keep_reason` (30 to 500 trimmed characters) stands for both `typed_rows_reason` and
  `own_function_reason` and is recorded under those names. Either of these given beside it wins.
  Only in ask mode, above 20 typed rows, try sources unless typed_rows_reason has 20 trimmed characters or more.
  Keep that reason on the report row. Cache each bounded primitive read per connection, watcher, document and
  change sequence for eight documents, sharing grids and line kinds and keying regions by level.
  Ignore case, underscores and trailing mm. Try start/end XY, XY numbered 1/2 or 0/1, XY, mid XY, then elevation.
  Match segments against grid spans then model, detail and room separation lines, points against grid crossings,
  first base level regions then room edge midpoints, and elevations against levels.
  Then, on one level, match a room point to the region whose interior point is nearest when no other row picks it
  and it lies within the side of a square of the region's area. Take x and y from the region and other values by lookup.
  For door and window rows read only room edges, at the table's level when it does not vary.
  Pair a typed row only with a room edge of its own level and never cross room edges with levels (task book 32 N3).
  Match a door or window point on a room edge's wall within the edge's extent. Map wall_x and wall_y at the midpoint,
  else wall_id and offset_along_wall (an add for one shared shift, else a lookup by wall) for built-ins with those fields.
  Add one where on neighbour_name, room_number or exterior that keeps exactly the matched edges.
  A wall from crossing to crossing along one grid reads grid_segments over that grid and its end grids with a where on grid.
  Otherwise keep typed rows. Keep them too when the proposal has more than 60% of their characters.
  Strip trailing name for string levels (level/base/baseLevel/bottomLevel/fromLevel/startLevel/level1
  and top/topLevel/nextLevel/toLevel/endLevel/level2). Cross geometry with levels when these vary,
  using adjacent pairs when both roles vary. Require exact varying level names and at most 1 mm per coordinate.
  Accept the first replayable maximum bipartite match covering at least 90% of typed rows, using each source row once per level.
  Return 422 use_source before execution with the count and rows_from in source order, mapping fields, constants and
  lookups, excluding holes by where or skip and appending unmatched rows or payload exceptions via plus.
  On no match, read failure or a check over 500 ms, keep the normal path with rows_typed.
  Then, in what is left of the same 500 ms and under the same rules, `repeated_storeys.py` groups the typed rows
  by their level fields. When two or more groups are equal without them (same count, values in any order, numbers
  within 1 mm), return 422 `use_levels` before execution with the count and rows_from: one group as a `table` in
  CSV text, cross with the `levels` source naming those levels (`storeys` with `pairs: true` when each top level is the project's
  next level, never `names` together with `storeys`, else the top as a value or a lookup on level), the map, set values every row shares as constants and the
  other groups through plus. The largest family of equal groups wins. A field equal only up to its level takes
  exactly one of two patterns and no other: concat of text with the level's name or `level_number` in front or
  behind (marks F2-01 / F3-01, room numbers "201" / "301"), or add of one constant to `level_number`.
  A whole-number field never takes concat. A header that names a levels field gets `row_`; a set value becomes a
  `set.<name>` column. Replay the proposal through the table parser and mapping, where only table cells stand
  for numbers. The 60% rule applies, typed_rows_reason overrides and rows_from rows are never checked.
  Never cancel a Revit request for an optional check or readback. Past its time it finishes in the background
  into the cache and the write goes on (`read_client.leave_running`).
  Combine repeated creators in `calls` at the first occurrence and keep the surrounding entries in order.
  Bind every row, the program chunks and the installed file hashes before approval.
  In `harness_code`, supply a snake_case name, camelCase parameters and one element body.
  Use ASCII letters and digits for identifiers within the method and PascalCase for methods and row properties.
  Give optional additions defaults to upgrade the version. Use a same-name overload for a different input shape.
  Group ordinary packs by the public name in the first C# comment. The first pack uses that name.
  Further packs append `__overload_` and 12 hex digits from a hash of sorted parameter names and types.
  The comment also stores the verifier body and the first successful category. Each pack keeps its own usage.
  Resolve rows to the same signature, include referenced overloads and built-ins, and reject recursion.
  Save a checked function as pending after at least one success. Use `replaces` for changed code of the same shape.
  The monitor reviews a new user function once per identity on the connection for the five grounds.
  Review every table whose code may delete, call indirectly or keep running. Store no approval for it.
  For new or replaced row functions, record approval only after a done result and successful publication,
  using the published file's digest.
  When a new row function runs before its review, hold publication until the monitor approves it.
  Until then serve a `harness_call` by its name, or the same code again, from connection memory and share
  that one review. A call that needs the function saved, such as another function calling it, waits for
  the verdict. Never save after a rejection, an unavailable review or a dry-run mismatch.
  Built-in tables bypass review and the built-in skip limit. Fixed checks alone decide the result.
  Before compiling or reviewing a `harness_code` row function, return 422 `use_builtin` when `builtin_rows`
  finds from the creation call one kind in `BUILTIN_FOR` and nothing in `cannot` that the built-in cannot take.
  Reply with the built-in's typed fields and units, a filled call mapping parameters to fields by name, the
  per-row `set` and the words "this built-in takes the same rows". Run nothing.
  `own_function_reason` (30 characters or more) proceeds and stays on the report row and in the monitor brief.
  When Revit keeps a value set on a type only as the default of new instances, the reply says so in `notices`, because the type reads back empty.
  `ensure_material`, `ensure_family_type` and `ensure_layered_type` are harness row tools with fixed code
  and verifiers, listed and reserved with the built-ins. A row naming an existing element is listed under `existing`.
  With chat approval, a plain `harness_tools` list starts with one `creating` line per creating tool.
  Creating built-in rows carry `rows: true`, `creates` and the row fields, and full descriptions name common `set` parameters.
  Skip readback for a set ElementId reference. Beam rows without elevation use the level's ProjectElevation.
  Generate a method and a sealed row class beside Execute in the add-in wrapper. Use a typed List and
  one SubTransaction per row. Roll back exceptions and failed IsCreated or Verify checks inside the loop.
  Apply optional row `set` values to the returned element or ID before Verify. Resolve a name exactly, then as a
  BuiltInParameter member, then as the English label (`LabelUtils.GetLabelFor` with `English_USA`, any case) of
  exactly one built-in parameter, skipping unreadable parameters, then by category for aliases and shared labels.
  An unresolved name lists up to 30 writable parameters with their built-in names.
  `Name` maps to DATUM_TEXT for levels and grids, VIEW_NAME for views and ROOM_NAME for rooms.
  For materials and element types, leave `set_parameter` names unchanged because the name members are read-only
  on Revit 2026. Row `set` writes and verifies `Element.Name`, including in the ensure tools. Duplicate names fail the row.
  If the installed `set_parameter` description advertises English names, pass them through without a category read.
  Otherwise (including bridge 0.15.1), with chat approval, before binding a call or batch entry whose `parameter_name` is a name in
  `element_source.COMMON_NAMES` (never a member name or GUID) and whose `element_ids` are explicit, read the categories of those
  ids in one guarded read (`parameter_names.py`, `(types)` for an element type), cached per connection,
  watcher, document and change sequence. When every element maps the name to the same member, send its first
  member and report `normalized` (`parameter_name: Name -> DATUM_TEXT`). The card and prompt show
  `(asked: "Name")` beside it and the ledger row keeps `asked`. Otherwise send the call unchanged.
  Use millimetres for lengths, Revit internal units for other quantities, and named type, level or material references for IDs.
  Fail the row on a set error and, with a verifier, require exact readback except for a tolerance of 1e-6 internal units on doubles.
  A verifier must not depend on derived data that stays null until the document regenerates. The row loop does not
  regenerate, and never regenerate only to verify. The built-in grid verifier checks the name and checks the ends
  only when Revit reports a curve.
  After a user function's verifier, check by kind from stored instance parameters. For a column or wall with a
  top level field in the row and on the element, top and base offsets equal the row's fields (typed matcher
  names, `unit` honoured) or 0. For a door
  or window, the sill height equals the row's when given. Skip without a recognisable field, for a value the
  row's `set` gives and for a missing parameter. A mismatch fails the row as `verify` and names the parameter,
  the actual and the expected millimetres. Beams are not checked: their end elevations need regeneration.
  Memoize TypeByName, LevelByName, MaterialByName and TypeOfCategory within each callback.
  Bridge 0.15.1 has no separate send_code size cap in revit/client.py. The 400,000-byte dry-run limit
  applies to source includes. SocketService.MaxRequestBytes limits a UTF-8 request to 16 MiB.
  Split at row boundaries within the harness budget of 176,000 guarded characters and recheck the document
  between transactions. Merge journals, IDs, notices and zero-based failure indices in order.
  For count_ok require one distinct returned ID per successful row among live journal additions classified by the guarded offsets read.
  Use categories for reporting, retaining the same-category fallback for opaque returns.
  For built-in array creators, looped or run per entry, require every returned ID among live additions and at least one per successful row.
  Bridge 0.15.1 journals IDs only. Mirror dry-run by_category keys (types), (none), (other) and BuiltInCategory names,
  keeping room points when Rotation is unsupported and type categories when known.
  Ignore dependants. Return done for five passes, partial for rows_ok alone failing, and check otherwise.
  Report failed rows, count_ok, nothing_removed, nothing_moved and verified through the reply and repairs
  (unattended chat replies put the five checks in `row_checks`).
  Collect the level's walls once per callback. HostWallAt v2 accepts points within half the wall's width
  plus 1 mm of its location curve. Project onto the nearest curve. Report no_host for no match or
  ambiguous_host when the two nearest distances differ by at most 1 mm. Honor explicit wall IDs.
  Door and window rows take one placement from `cs.placements`: wall_id with offset_along_wall, wall_id with x and y,
  or x, y and level_name. With wall_id, x and y, project the point onto that wall and report no_host beyond half
  its width plus 1 mm. The start pack's creating lines come from the same field table as the row check.
  Bool fields take table cells true, false, 1, 0, yes or no in any case. `derived` may name `set` or `set.<name>`.
  For face hosting, require projection of the point onto the bounded host face. The pinned bridge has no
  face-based creating tool. The HostWallAt probe and 500-wall timing await the planner's real-machine run.
  Reserve `TryEach` for run-once code that must loop. Explain in context why one function per kind cannot work.
  Roll back failed rows and list them in `failed`.
  Count `hosted` by hosting kind from the creation records. The real `IsCreated` and `TryEach` probes are pending.
  `MAP_WARNINGS` and `CONFIRM_AFTER_COMMIT` are off by the owner's decision (2026-12-18).
  On run-once routes, roll back the loop before commit on a surplus or a shortfall beyond the failed rows in any check.
  Keep explained shortfalls as answered, approved `partial` examples after normal review.
  Keep failed rows with the write's evidence ID. Preserve 0.2.0 behavior.
  With `--no-code`, omit `harness_code` and disable planner code generation. Installed tools remain available.
  To repeat existing storeys, use `LevelElements` and `CopyToLevel`, adjust differences and check
  `TopsNotAtALevel` on the top storey. Apply the same offset notices to copies.
  Reject levels, grids and views before copying. Translate by the difference in `ProjectElevation`
  between existing levels, regenerate and throw if any copy references the wrong base or reference level.
  Record `fixed_units` on save when three or more final parameter names differ only in one digit run.
  Replace that run with N, show it at every catalogue detail level and explain the reuse limit in `tool_changes`.
  Omit `fixed_units` from the monitor's `select` catalogue.
  On run-once and reuse routes, keep up to 50,000 position marks per connection and
  (`watch_id`, `document_id`). Before the first code or user tool write, take one guarded baseline of
  model instances with locations, excluding view-specific elements. Report `marks_baseline`
  and `marks_full` in status. Discard a failed or oversized baseline and learn from later reads.
  Limit the baseline scan to 250 ms. Invalidate stale marks after intervening edits.
  Read added and modified IDs as data in the offsets callback. Compare curve endpoints or
  point and rotation, rounding coordinates to millimetres and including the level ID.
  For each complete slice report unique `added`, `touched`, `moved` and `removed` counts in
  `classes` and up to 20 moved and 20 removed items in the reply and report row. Unattended chat replies omit
  `classes` and the empty lists when nothing moved or was removed.
  Count unchanged or unknown positions as touched and exclude new IDs from removals.
  With a complete baseline held, count a deleted ID without a mark that no write of this connection added
  as `classes.internal`, not as removed, and add one notice that Revit replaced internal elements.
  Keep a marked or created ID a removal. Without a complete baseline every deletion is a removal.
  After successful code or user tool writes, check the newest 2,000 additions in one guarded offset read.
  For a batch, read once after the last entry, check against all user code and parameter values together
  and put notices on the batch result and the last spent entry's report row.
  Report up to five frequent unexplained column or wall offset pairs in `notices` on the result and report row.
  Ignore values supplied in code or inputs within 0.5 mm in either millimetres or feet.
  Missing matching offsets are a review concern only, and a failed read leaves the write unchanged.
  Ask for optional parameterization only with scene inputs. Keep model
  names in lookups or comparisons, quantities with units, creation counts,
  element IDs and coordinates.
  Drop flags, helper options, unitless arithmetic, indices, tolerances,
  messages, labels and constants per parameter. Report up to five names
  and grounds in `tool_changes.parameterization_dropped`.
  Prove token equality at defaults with strings compared by decoded
  value. Repeat sandbox and compile checks. Preserve the original on
  failure. Report `parameterization` in
  `tool_changes` as `applied`, `nothing_to_add` or `not_proven_equal`.
  Flag measurement-only guards and inputs used only to throw or return
  early on document, project or active view identity checks as
  `scene_default` with name and line in review, unattended reports and
  writer briefs. Preserve the defaults.
  Return measured counts instead of asserting them through defaults.
  If a new review row fails, retry under the same locks then remove
  the fresh pack if the retry fails.
  Parameter defaults and supplied values take up to
  4000 JSON characters each and 16000 in total per call, including each batch entry.
  Show the full values on the card and in the approval form. When placeholder
  expansion would exceed the code limits, bind strings through the existing
  code argument array. Refuse a long value in a constant context or a static
  function that cannot capture the array, naming its parameter. Use C# line
  terminators for code numbering, limits and agent review excerpts.
  Sandbox-review the inline default rendering as well as the executed body.
  Compile-check the body with the same arguments that execution receives.
  In the card and approval form, show the summary, code digest and whole body
  before parameter values, with indices for bound arguments. Prefix each displayed
  code line with two spaces, its one-based number aligned to the last number,
  and `: `. Use the same numbering for agent review excerpts. Wrap with
  `    | ` and no number. Preserve escapes, including `\s{N}`, across wraps.
  For singles and batches, cap the displayed prompt at 30,000 characters and the
  measured card at 60,000 JSON characters, including source evidence even when
  supplied values fit the input limits. Skip both display limits for unattended
  written code. Exclude the volatile `confirm` metadata
  and Revit's bounded selection IDs in the selection record and its picker binding
  from the card measurement. Measure the preview, count and all caller-supplied
  IDs. Hash and ticket the full spec. A single reviewed structured call can
  bind a built-in ID-list picker that defaults to the current selection. Refuse
  oversized proposals with the measured size, limit and advice to shorten or
  split the data. Recheck the limits before approval.
  Refuse a request that contains a key `Ports.known_secrets()` returns, typed plainly
  or spelled with character escapes; an embedding host with other keys sets `Ports.secrets`.
  Save code only after a successful run or preparation and record it for
  the designer's review. The profile flag `write_code` says
  whether written code may run at all; `Entry.planner_code` enables a harness model to write it
  (off by default under MCP direct and `app-server`, on under MCP delegate;
  `--planner-code` enables it and MCP accepts `--no-planner-code`). When planner code
  is off, the planner can call `no_tool_fits` and the caller submits code. With planner code on
  and `roles.coder` configured, that function hands the designer's request, planner brief and
  bounded host facts to the coder. Only the coder receives `write_code` and its repair
  diagnostics. Redact known keys in message text at the shared planner, coder, monitor and looker
  request boundary. Accept model keys and bridge tokens of any length at their endpoints.
  Only register keys of eight or more characters for redaction, including host-supplied keys.
  For shorter values, commands that load models name the variable on stderr at startup.
  Keep these notes in `doctor` and `harness_status`. Warn about short keys from
  `Ports.secrets` once per supplied set without including their values. Structured CLI
  calls also report short environment keys. Keep readiness independent of key length.
  Accept short placeholders in successful model replies and suppress HTTP error bodies
  that echo any key.
  Without a coder role, preserve the planner's request bytes except for redaction
  and the helper search and `uses` schemas when written code is enabled.
  An embedding model port can opt in with `coder_configured` and `resolve("coder")`.
  Braces in written code that name
  no declared parameter are the author's C#: never refuse them, and render the first run from
  the code as submitted (`written_code.shielded` respells them only in the saved template).
  A planner or coder reply cut at its output limit ends the turn as `planner_output_cut`; never run or
  resend it. `TurnOptions.planner_budget` bounds their combined model-call time per turn (60 s under
  MCP direct and `app-server`, 300 s under MCP delegate, owner flag `--planner-budget`, never a client argument): at the budget
  the call is cancelled, its stream closed, and the turn ends as a `planner_stopped` event, not an
  error. Never put a `yield` inside the deadline in `Turn.completion`.
- With chat approval, `harness_code` with `prepare: true` requires `expect`
  and either unattended mode or a grant for every change. Return an ID and check a new tool
  in a private session without a confirmable write. Apply the normal
  relation, code and monitor checks on shared slots. Require a guarded
  `prepare_dry_run` at defaults with successful, confirmed rollback before
  the atomic save. Apply the usual rollback warning and process stop on
  uncertainty. Mark pending tools `prepared, never run` until first use.
  Check signed category deltas and change counts at defaults before publication.
  Excess deletions during preparation are an `expect_mismatch`.
  On a mismatch or missing evidence, publish nothing and report the measurement
  code in `harness_state` and `harness_result`.
  Reuse the preparation's approval for real calls only with the token-equality
  proof and an add-only dry run that matched `expect`. Otherwise review the
  first real call. Replacements still
  require a successful real write.
- A saved tool serves a need across scenes. MCP returns the verified run
  with `saved: false` and `state: "saving"`. After the reply, outside the
  write lock, finish parameterization and its proofs before a single atomic
  publication. Give waiting reviews priority over saves in the shared
  monitor slots. Allow one save per name, list it as pending and saving,
  and include it in duplicate checks. Wait for same-name saves outside the
  write lock. Report a failed save to waiters and to calls with no installed
  file. A failed replacement leaves the earlier version callable.
  On shutdown give saves one second, then cancel unfinished
  saves before publication and name them in diagnostics. Only after publication
  start the rewrite queue. After a successful written run with
  passing `expect`, queue a rewrite if a writer is available and the tool
  is single-use or an unattended save exceeds 120 lines or 8,000 characters
  after wrapping. A long line alone never queues condensation. Show
  `oversize` and `size` on the proposal, installed rows, duplicate candidates,
  review and unattended report. Explain the unattended-only restriction
  until condensed. Avoid recommending these tools in ask mode.
  Exclude probes and built-ins.
  The owner can disable this with `mcp --no-generalize`. Start model work
  after the reply, outside turn budgets. Allow one running job and three
  waiting per process. Drop the oldest excess job and report it. Cancel a
  connection's jobs on shutdown and wait at most one second. Claim `<name>.generalizing` exclusively
  with PID, original `start`, `beat` and file digest. Refresh `beat` at
  stage changes and at least every 30 seconds, including while queued.
  Persist restart inputs with the marker. Reconcile dead owners and
  heartbeats 360 seconds old at startup. Retry once on the next start
  after a cancellation, output cut or provider error. Revalidate the exact
  pack, retain the original document ID and never restore an approval.
  Remove only the owning job's marker and `claimed_sha256` on exit.
  Preserve the replacement's `file_sha256` and restore metadata.
  Check cancellation at every stage and before model or Revit calls.
  Carry each saved job's unattended code limits into the worker. Skip
  client sampling for unattended jobs. For other jobs use client sampling
  only if declared and supported without deprecation
  on this protocol, with no context or tools. Otherwise use the configured
  coder, then planner. Never use the monitor to write. Allow 120 seconds
  per request, 32,768 output tokens and low reasoning effort when supported.
  Retry one cut and one transport error. In `generalize_checks.messages`
  send the author template as `code` with declared parameters and the
  executed body only as evidence. Include the task, description, flags,
  recent successful probes from the connection as host data (or explicit
  absence), result and expectations. Include only body and result for a
  second scene. If there are no target literals, request condensation only.
  Exclude histories, reasons, prior
  failures and unrelated tools. Allow one compile repair with the same
  brief plus candidate code and diagnostics. Record role `coder` or
  `monitor`, kind `generalize` and report the writer route in `via`.
  Derive scene data through the Revit API. For floors bounded by walls,
  find closed regions, offset to the chosen face and retain arcs. Keep
  real inputs, original defaults and return shape. Require the structural
  extension gate, no fixed targets outside declared placeholders in the
  template, sandbox approval, the careful-code check with the exact
  `CircuitLoops` exception and add-in compilation. Apply probe refusals to both writer attempts
  before compile or dry run, and to the final publication including
  designer-accepted proposals. Give foreground writes priority and abandon a
  busy document after 30 seconds. Require the original document and a
  successful rollback-only dry run with defaults. Use ledger action
  `generalize_dry_run` for these checks and `dry_run` for agent probes.
  A bridge refusal before dispatch is `dry_run_unavailable` and allows
  the normal follow-up for a second scene. An unconfirmed rollback is
  `dry_run_not_rolled_back`. Record it in `tool_changes`, log a diagnostic,
  attach a one-time `notice` to the next tool result on that connection
  and stop all further rewrite jobs in the process. Compare known change
  counts against the original run and check signed category deltas inside
  the rollback group. Disclose a changes-only comparison when in-group
  counts are unavailable. Require monitor approval or, without a monitor,
  store a proposal for explicit designer acceptance at tool review.
  For unattended saves always require designer acceptance, even after
  monitor approval. Show pending, unavailable, failed and proposed rewrites
  in `harness_review_tools`, including unattended rows. Report `rewrite.state`,
  `via`, `model` and elapsed `ms`. Failures carry `reason`, a plain next step
  and `cause` (`output_cut`, `provider_error`, `invalid_reply`, `io`,
  `brief_too_large` or `refused_check`). Classify marker and heartbeat
  I/O errors as `io`. In ask mode allow a designer `retry` with saved inputs
  and list `retried` jobs. Keep the original callable within its limits.
  Both paths recheck the published digest under the sibling pack lock,
  use the replacement archive and leave the new tool pending review.
  A discard or intervening replacement supersedes the job.
  Keep the published version available while `generalizing`. Bind user
  calls to its version and file digest and refuse stale cards with
  `tool_changed`. For ask-mode jobs on first touch offer a choice to reorder work
  or proceed. A repeat or `on_generalizing: "proceed"` proceeds. Only an
  explicit `harness_tools` request with `names` and `wait_s` waits (1–30
  seconds), without session or Revit locks. For a matching need run the
  approved submission once without saving another tool. Include a different
  scene before dispatch or queue one follow-up with both examples. Show
  stage, elapsed time, a measured remaining range and process success rate
  in choices and `tool_changes`. Estimate from `planned_lines`, structured
  output rate and measured durations of stages still ahead. Mark both
  queued and outcome rows `finished` with zero remaining time on completion.
- The owner can repeat `mcp --hide-tools NAMES` for this process. Match
  comma-separated names against installed built-in and user tools by case-folding
  at startup. Reject unknown names and report hidden names and counts only on stderr.
  Treat hidden tools as absent from calls, batches, catalogues, suggestions,
  counts, planner and monitor inputs, duplicate and relation checks, `considered`,
  reviews, status and state. Show the caller's attempted name in activity
  and completion rows exactly as for unknown names. At save, return
  `name_taken` and direct the caller to choose another name with `harness_code`.
  Preserve their files and pending reviews. Leave helpers and guides unchanged.
- `harness_tools` reads local pack and review metadata. It never touches
  Revit, session history or the ledger. Cut `query` at 200 characters and
  `task` at 600, reporting `cut: true`. Only a supplied `task` or `needs` and
  a configured monitor allow a model request. With chat approval, accept
  1-12 short `needs` of up to 200 characters each. Return clear lexical
  matches immediately. Otherwise allow one six-second request for the list
  behind waiting reviews, including slot wait. On failure or malformed output,
  return lexical results with `judged: false` on undecided needs. Omit tools excluded
  in the current mode and mark pending saves `state: "saving"`.
  Return a tool name and parameter names or `missing: true` for each need in order. Without a monitor
  judgement a need with no ASCII letter or digit gets only `judged: false`.
  A single match by words is clear only when it shares two words without a digit.
  Rank lists, `needs`, `task` and `nearest_tools` over one pool (`packs.listed_tools`), which includes the
  `ensure_*` row tools when they are offered.
  For `task`, send the
  healthy brief catalogue, using the top 80 by lexical rank when it exceeds
  40,000 characters. Return up to three installed picks in full with
  `picked_by: "monitor"`. Without either input or a usable monitor return the lexical
  result with `picked_by: "lexical"`. List by name without a query. Inspect
  one exact name or 1-20 ordered `names` in full, flag single-use packs and
  return unknown names. With `names` and no `kind`, include tools, helpers and guides.
  Label installed rows with their origin. Accept singular `tool`, `helper`
  and `guide`. Default to 20 tools and clamp to 50, or 100 for `all` and
  brief helpers. Show the counts. An unqualified helper list shows all
  summaries.
  For word queries rank eligible packs with BM25 over
  English words, CJK characters and bigrams. In tool search join plurals and
  require half the distinct terms, not counting terms with a digit. In the duplicate guard and for guides
  keep plurals apart and count every term. Skip single-use packs and count unhealthy and `not_for` exclusions. Offer
  `detail: brief` for scanning and suggest it above 20,000 JSON characters.
  On `none_fit`, give up to three brief `nearest` alternatives for `considered`.
- Keep `harness_code` tool and parameter descriptions in English. Require at
  least 90 percent ASCII letters among letters. Save the designer's original
  task in `source_query`. Never translate requests in harness code.
  Accept up to 20 parameters with scalar defaults and up to 20 entries
  in `considered` of 400 characters each. Infer missing types from defaults.
  Accept `str` for string, `float` and `number` for double, `integer`, `long`
  and `int64` for int and `boolean` for bool. Only numeric lengths use `unit`
  (`mm`, `m` or `feet`). Every written default is the agent's.
  Merge pack and argument problems
  before comparing with installed code. Keep bridge metadata out of writer inputs.
  Accept `replaces` for an installed user tool with `expect`. For other save proposals,
  compare descriptions to descriptions and tasks to `source_query` with
  BM25 including CJK bigrams. Send similar user tools' parameters and
  bodies to a configured monitor. A reason in `considered` takes that
  candidate out of comparison and can override `same`. Keep exact name
  and code checks. `new` accounts for compared tools in `considered`.
  Apply the replacement gate to `extension`. If a suggested extension
  fails it, record the candidate and proceed under a distinct new name.
  Keep explicit replacements strict. Reject built-ins, unhealthy targets and
  single-use targets outside an active rewrite. Reject renamed tools,
  missing or retyped parameters, unit changes and
  additions without defaults. Bind the prior version and file digest to the
  card. Recheck before execution and publication. Only after a successful
  run passing `expect`, archive the old bytes under
  `tool_versions/<name>@<version>.yaml` in the harness data directory and
  atomically install the minor version with reset usage. Keep five versions
  per tool. End the old keep, report it and show the prior version at review.
  Report the last 20 tool changes, including rewrite events and quarantines,
  in `harness_status.tool_changes`.
- With chat approval and no form, require the designer's own reply and a
  single-use `review_ticket` bound to the connection and all pending rows
  before applying a review. Wait for saves up to the parameterization
  deadline and preserve the ticket on refusal. Keep the redacted answer in `tool_reviews`.
  Only the choice fields decide. Leave everything pending when unattended
  or without a reply and list the tools at task end.
- Discard requires the saved template digest and, for replacements, the
  exact saved file digest. Restore the last kept version from its
  verified archive across any unreviewed replacements. If the recorded
  archive is missing or changed, leave the replacement pending. Without
  a kept predecessor delete only the saved user pack and never hide a
  built-in. On a client that shows
  forms, only the designer's own form answer discards a tool.
  One required multi-select shows up to 20 pending tools, all selected. An accepted
  selection keeps those tools and discards the other displayed tools. An expired
  review ticket leaves them pending until an explicit retry.
  Only a keep selected in the client form or the owner's `tools --trust NAME` records new trust.
  A client-form discard may restore trust in the exact bytes the designer
  previously kept. A relayed discard restores those bytes pending fresh
  review, without restoring trust.
  A form keep must match the pending row and its saved template digest. A mismatch
  leaves the row pending and reports the reason under `not_kept`. The owner trusts the current file.
  Atomically store casefolded names and template SHA-256 digests in `kept_tools.json` next to
  `new_tools.json`. A relayed keep clears the pending row without granting trust. A fresh
  save must not inherit a previous keep. Unreadable review files authorize no user tools.
- Both stdio servers queue diagnostics off the event loop. Duplicate fd 2 before starting the
  writer and write UTF-8 bytes through its private descriptor. A failed write drops the line.
  Bound the exit flush to one second, including when interpreter shutdown flushes stderr.
- Count plain non-image reasoning as it arrives. Keep text only for request capture, up to
  400,000 characters per call, and drop an unfinished key at the cut.
- A session keeps its last `EXECUTIONS_KEPT` results in each of three groups, card runs,
  direct built-in reads and probes.
  Replace an earlier record with the same non-null call digest and preserve run
  order across the groups. The session keeps their parameters and results (bounded, redacted,
  marked as host data) and shows them to the planner on every later turn. For the same tool,
  values, selection and project fingerprint as a successful execution, remind the planner
  once per turn with `already_ran` and the earlier result. Only the internal
  planner can override this reminder on its next proposal. On MCP, call a read
  with `harness_call` to run it again. A creating call needs `run_again: true`. Direct readers run
  again and supply the next reminder's result. Calls requiring a card produce one.
  With chat approval, a row table or a single call to a built-in creating tool has a key: the kind, tool,
  installed file digest and final rows in order after mapping (`repeat_builds.py`). Keep the last 50 keys per
  connection with the reply, evidence ID, created IDs, document and change sequence after the write.
  Answer the same key with the earlier reply, `already_ran: true` and the first `evidence_id`, sending nothing,
  when the change journal proves every created ID unchanged since the call's first write (built-in creating
  tools only). Run normally on a proven change or deletion. Without proof, for tables of saved and `ensure_*`
  tools and under `no-row-checks`, use one guarded presence read: above 2,000 distinct created IDs check the
  first and last 1,000 and report how many were checked out of the total, and run normally when a sampled
  element was deleted, presence is unknown or another document is open. Do not remember a call that left
  rows out. `run_again: true` forces a run.
  Record every row written in `written_elements.py`, one record per row including equal rows, with IDs and a
  status: `written`, `existing`, `failed`, `changed` or `removed`. The key is the tool and the digest of its
  resolved values. Leave a row out only for a built-in creating tool sent as a table or a single `params` call,
  and only when `change_evidence.py` holds an unbroken journal chain for (`watch_id`, `document_id`) since its
  write in which no entry deleted or modified its IDs. One modification is harmless: a creating write of this
  connection by a guarded built-in creating tool, recognised by an ID it returned in the entry's `added` list.
  Any other entry counts, including the model's own moves and parameter edits. Treat every truncated entry as
  a gap. Never compare element facts for this. `changed` and `removed` are final: write the row and let Revit
  and the fixed checks decide. Without the journal, after a gap or a failed read, run the call unguarded and
  never refuse. Make at most one guard read per call, one state and one journal request within one second.
  The record never leaves out rows of user tools or `harness_code`. `ensure_*` tools report existing names
  themselves. `run_again: true` skips the check on every call form. A row that names another element
  (`wall_id`, `reference_id`) is left out only when that element is unchanged by the same rule. In a `calls`
  batch decide again before each group once an entry was sent, without another read. When a row is written
  although an equal record is `changed`, say so in `notices` (in `text` for a preview) with the row indexes
  and ids, five of each then a count. The designer is not expected to edit the
  model while the model works: do not add checks for concurrent hand edits.
  A first run with failed rows answers `partial` with those rows and says to send only them. A card's key
  waits for its confirmation, and a second confirmation stays refused. A run that created nothing, such as
  `ensure_*` rows that all existed, is not remembered and gives its own `existing` answer again.
  Every non-direct-read attempt in any session
  advances the shared write counter before execution, including attempts that fail.
  A reminder requires an unchanged count, no overlapping write and an age of at most
  `REPEAT_READ_SECONDS` (300 seconds) on the bound monotonic clock. Keep the timestamp, counter
  and call digest private.
- Share one project snapshot across sessions. Discover `document_changes`
  per connection. With the feature, check the add-in's watcher, document and
  change number on every independent use. A validated read batch may share
  its state poll while the local write count, connection and cached document
  remain valid. Check the document inside each reader's own request. Check
  the view ID when refreshing planner facts. The selection counter only
  refreshes planner context and picker caches.
  A null selection counter requires a fresh planner selection read. Read live
  selection membership and document identity together whenever a card binds
  or confirms a selection. Collect increments from
  the last applied revision. Refresh the full snapshot on uncertainty. Keep
  the applied revision when observing a successful write's new state.
  Without the feature, reuse for five seconds or through the validated batch.
  In that mode, write attempts, failed requests, reconnects and observed
  document switches invalidate the snapshot. Local direct reads verify document
  identity in their execution callback. At pack and code confirmation compare
  the card fingerprint and document ID with fresh observations. Local writes
  reuse the bridge's own precondition and ledger probes for the comparison.
  When a project read has no title because its code failed, or an unsent write's fingerprint is empty,
  read again once after 250 ms, then return `revit_unreachable` with nothing sent.
  A matching view card stamp can save the extra snapshot before opening the view.
  Stamp client-written code cards like planner code cards. Check the approved
  document ID inside each local pack or code write before running its body.
  Reread pack defaults from disk and preserve bridge preconditions, live
  validators, and the receipt and ledger verdict. Store the document-state
  basis beside the ledger fingerprint. Identify document metadata supplied
  from a snapshot and record its age at dispatch, including on legacy add-ins.
  Mark a reused batch poll with basis `batch`. Omit absent card stamps when serializing.
- Report ignored carry-over fields in `ignored` and exclude them from
  proposals, tickets and decisions. These are `derived` on `harness_code`,
  `session_id` on `harness_call` and `harness_tools`, `designer_reply` on
  `harness_answer` and `on_generalizing` on `harness_tools` and
  `harness_confirm`. Probes also ignore `name`, `description`, `considered`,
  `expect`, `replaces` and `context`. Accept plain text `harness_request.context`
  up to 4,000 characters and integer option numbers in `harness_answer.answers`.
  Normalize whole-number spellings for integer inputs, including explicit
  context IDs, counts, lookup limits and dialog choices. Preserve string
  names. For review require `review_reason` of 20 to 500 characters.
  Accept `reason` as an alias only when both agree if supplied together.
  With chat approval accept `reason` as `context` on a `harness_call` or `harness_code` write without
  `abandon` or `repairs`. Drop `expect` from a row write into `ignored`. Default a probe's `task` to its
  context, else "probe". Accept `const`, `literal`, `constant` and `fixed` for `value` in `rows_from` map
  and set. Replace a parameter description that fails the English rule with its name and return the text
  in `source_description`. The tool description keeps the rule. Report each rewrite in `normalized`.
  A bare map or set word that is no source field gets `did_you_mean` with `{value: word}` and the source
  `fields`. An `invalid_args` error about one rows, rows_from, map, where, set, cross, join or calls field
  carries `field`, `expected` and one filled `example`.
- On each MCP connection let local lookups run concurrently. Queue Revit
  reads and probes in arrival order. Number calls, code and confirmations
  on arrival before creating their worker tasks.
  Run monitor reviews outside the write lock. Limit concurrent requests per
  process with `mcp --monitor-parallel` (1-8, default 4). At 1, every review,
  including background calls and preparations, waits for earlier writes
  and verification. Hold the write lock
  for mode changes, tool reviews and the ordered write through verification.
  At each call's turn recheck its mode, ticket, grant, capacity, proposal,
  prompt, tool eligibility and project before applying an approval or question.
  Apply rejection memory, code rejection counts, template revocation and the
  run-first stop as applicable when the monitor returns, before waiting for
  the write turn or lock, even if the caller declines or cancels.
  An earlier write or save cannot restore a revoked template approval.
  After an intervening failure on the same tool and document, refresh the
  brief and review again only for an approval or question.
  Keep rejections and unavailable verdicts. Cancel abandoned
  reviews and skip cancelled queue entries. Serialize dialog answers
  with each other and mode changes.
  A dialog can block a running write, so its answer must be able to
  proceed. Return the chat mode question before joining any queue. Recheck the
  connection mode before publishing a planner card. Refuse a simultaneous
  duplicate confirmation. Report a queued decline as `declined_while_queued`. Answer
  status from cached connectivity while the connection is busy. During
  queued or active work, return status, tool lookups without `wait_s`
  and declines within one second using only local data.
  Show up to 20 outstanding calls in `in_flight` with tool, session ID
  when known, stage and elapsed milliseconds.
  With chat approval expose `harness_state` from connection memory only.
  Its `elements` argument answers from memory without a Revit read: counts per level and type, the IDs of one
  level, type or place, or all IDs of one row with `ids_of`. `as_of` is the change number it is current to.
  Refuse it together with `since`, `wait_s` or `plan`. A row that was left out closes no repair: only the
  repairs a call names and those matched by rows it wrote close.
  Outside the progress budget, `harness_state` gives `repairs_open` and the open repairs, including asynchronous writes, grouped by tool, check and error within 1,500 characters; `repairs_more` counts further groups. `repairs: {group, offset}` returns every row of a group with its id, values and full error in pages of 3,000 characters.
  An unattended reply for a card that has run never offers `harness_confirm`.
  Close named items on a successful write on that connection or use `abandon` with at least 20 characters of reason.
  A successful write on the same connection and document also closes an open failed-row repair with the same
  creation category and identity, across tools: the name for grids, levels, views, sheets and materials, otherwise
  the coordinates within 1 mm and the base level, or the name when the row has no coordinates. Record `closed_by`
  with the write's evidence ID. `abandon` takes a list of {id, reason}, a list of IDs with one top-level `reason`,
  or `all_superseded` for open repairs of a category that a later successful write created. Send it alone or with
  a write. A malformed abandon returns the expected shape and an example. `repairs_open` counts what stays open.
  Both status views show `repairs_open` and every outcome in the unattended report.
  The chat instructions say to read `harness_state.repairs` only when a reply shows `repairs_open` above 0.
  Each reply of a call that reached the write stage also carries `repairs_open`, `grant_left`,
  `builtin_left` and `pending_tools` (a count).
  Limit progress to 3,000 JSON characters, element counts included, prioritizing the first 20 open
  calls, recently changed tools and the latest 20 of 50 completion summaries.
  Limit progress rows to names, progress, counts, verdicts and identifiers.
  Tool suggestions include descriptions and parameters, using parameter names alone when space is tight.
  Keep the latest 200 samples per stage and the 100 most recently changed tools.
  Show connection medians in `gates.write_s_per_entry` after a spent write
  and `gates.review_s` after three card reviews. Include `review_waited_s`
  on results that waited for review, including slot time, except unattended chat replies.
  Advance `seq` on changes except slot availability, filter rows with `since`,
  wait up to 60 seconds with `wait_s` and return `state_seq` on other tool results.
  End board and result waits when the connection closes.
  With chat approval, `wait: false` on call, code or confirm may return a
  call ID under autonomy or a grant for every change. Keep personal
  decisions synchronous and preserve the first card and renewal tickets.
  Allow eight open asynchronous calls per connection. Recheck `after` under
  the write lock immediately before dispatch and fail with `dependency_failed`
  unless every named call succeeded.
  Reads and probes also wait for `after`, and `autonomy_ready` preserves
  dependencies through confirmation.
  Keep ordinary arrival order, approval checks and verification. Collect
  the last 50 full results with `harness_result`, waiting up to 120 seconds.
  Point callers to the `planning` guide and `harness_state` and leave
  asynchronous submission to the agent.
- Each route's MCP instructions are the whole operating protocol for the calling agent and stay under
  2500 characters. Preserve the 0.2.0 direct instructions and tool descriptions
  byte for byte with `--no-chat-approval`. Add reuse advice only to unfrozen descriptions. Delegate
  returns final text and complete forms and cards. Keep intermediate read results with the planner,
  including on exhaustion and repeats. Delegate reports write execution and the last failed tool run
  independently of model text. Every delegate stop names its `stop_code`. Its `next`
  directs the caller to take over or report to the designer. Before issuing a stop, check the live session's
  ready card and open question. Check a pending card's confirmation reason in the
  current request context. A standing block directs the caller to decline and says
  why. Only delegate remembers a standing prompt or engine refusal for the
  proposal that failed. Direct MCP and the app host retry confirmation.
  `--route delegate` is experimental, has not been run against real calling
  agents, and relies on instructions alone to prevent unattended takeover of a
  refused change, decline a replaced card or form, and mark derived values.
  A transient confirmation refusal says what must change before retrying.
  On delegate, a prompt error from a client that can ask is transient once per
  card and connection, and budget held by a running write gives the transient
  `auto_budget_pending`.
  Auto and never end a model write with a report to the designer, on both the
  card and its decline. In auto mode, "never take over that change" is a text-only
  rule. Dismissing a card clears its remembered refusal. In client mode,
  `client_approves` directs the caller to decline the planner's card and submit its
  own eligible structured call for the client's permission prompt. The caller's
  own code card is never replaced that way. On delegate in ask mode
  without a client prompt or an available window, report the approval problem
  for writes. Reads can still run. Only delegate decline can close a form.
  A stop with an open form hands off and identifies the form
  and session. Answering it needs the planner. Decline the form if the caller's
  own call replaces the request.
  Keep the previous profile when a requested profile is unknown or its model is
  unconfigured. On handoff, identify up to five pending cards in the connection's
  other live sessions in structured rows with their task text and count the rest.
  Keep model-authored task text out of `next`. Tell the caller to decline
  a card if its own call replaces it. Only listed planning and host failures permit
  a handoff. Caller errors give retry instructions. A last-call handoff keeps its bounded reason and nearest tools.
  Read code cards against the requested change before confirming. A result that needs a next step says it in `next`; no rule may depend on a
  prompt the designer pastes.
- Ask for approval in the MCP client: a request during the call for clients before
  protocol 2026-07-28, an `input_required` result for later ones. A single-choice
  task clarification form is asked the same way and never approves. A card approval
  has one decision field for decline, execute once and any eligible grant choices.
  Only on delegate or with `--no-chat-approval` in ask mode, open the
  legacy mode form before the first request, single structured write or
  written code card when no grant applies. Reads, probes, tool searches
  and status can proceed without a mode form.
  Only the designer's approval-mode form can create a project grant. Decline or close means
  ask each time. Resolve the complete project from client-declared file roots. Offer the project
  choice only for eligible roots and a writable store. Exclude the user's home, shallow
  roots, UNC share roots and whole-volume mount roots. Normalize the machine's
  short hostname, its own `socket.getfqdn()` and numeric loopback aliases,
  including short IPv4 forms. Map those drive shares to local paths before
  checking the root. Never resolve the client-supplied host through DNS.
  Show the full folder paths in the form. Store the digest and
  redacted leaf labels, client and creation time outside repositories. Project grants expire
  after 30 days. A creation time more than a day ahead is invalid. An unreadable or
  corrupt grant store authorizes nothing. Back up malformed data on update, retain
  valid unexpired rows and match revocations only against those rows. A corrupt
  pending marker withholds all grants. Omit the project option if the marker is
  corrupt or unwritable. Revoke-all replaces a corrupt marker under the writer
  lock and removes the grant rows. Only per-tool grants are process-wide.
  Keep every conversation-wide grant, including the form's `all`, on
  its connection. Conversation and project grants for everything use the existing
  careful-card checks and per-connection run limit. Bound client form waits and open form
  tickets to `FORM_WAIT_SECONDS` (120 by default,
  owner flag `mcp --form-wait`, 0 disables). A timeout leaves the decision pending.
  On legacy clients keep the listener and its answer for up to `FORM_LATE_SECONDS`
  (1800) from the end of the original wait. Tell the caller to repeat the call
  within that deadline. Match the displayed pending rows, the undecided mode's roots,
  project and grant state, or the live session and pending question ID. Revocation,
  expiry pruning and re-grant invalidate a held mode choice for the affected project.
  Replace the grant rows before writing revisions. A revision failure leaves a
  revoke effective, an unfinished allow ineligible and the history unknown until
  a successful update. Report the completed revoke and the failed revisions
  file to the owner. Missing revisions with an existing grant file also make
  the history unknown. Two missing files identify a clean first run.
  Dismissal clears its held forms. A repeated call starts fresh when the original
  session or pending item is gone. Apply a write decision only on foreground confirmation
  of the same session, card ID and exact prompt. A grant cannot supersede an
  outstanding decision. Record late declines. Stop listeners at connection shutdown.
  On ticket clients an expired ticket requires an explicit retry for a new form. Before
  the mode choice it releases the conversation lock without planning. A ticket-based reply
  requires a one-time ticket this server issued for that session. Approval requires the
  same card, exact prompt text and offered decision schema. On an unexpired ticket,
  a change to the card or its text requires a fresh prompt for any reply. If only the
  choices change, honor a decline or missing decision. Show the current
  prompt for any other decision before applying a grant or routing to agent review.
  A card prompt's non-accept reply sooner than `UNSHOWN_SECONDS` (2) on
  the bound monotonic clock after the prompt was sent, is the client's own reply: never the
  designer's decision, never an approval or grant. Remember it for the connection and ask that
  connection's later cards without the client. An accept is handled the same at any speed. The harness window
  (`window.py`) is an owner opt-in (`REVIT_HARNESS_WINDOW=1`), ask mode only, used when the
  client cannot ask or did not show the prompt. It shows the whole prompt up to the prompt cap,
  scrollable and read-only, offers only execute once or Cancel, has Cancel as the default and no
  keyboard shortcut that approves, stays in front, and runs off the event loop. Where Tk cannot
  build it, the message box asks within its own limit. A card too long for the window is refused as
  `prompt_too_long`. Without either fallback, an unseen prompt returns `client_did_not_show`.
  The card stays pending. Tests never open a real window.
- Default to `ask_in_chat` in direct MCP ask mode only, when the client cannot ask
  or answered unseen and the window is unavailable. The owner can disable chat approval
  with `--no-chat-approval` or limit it to one execution with `--no-chat-grant`.
  Match repeatable owner flag `mcp --unattended-client NAME` by trimmed,
  case-folded client name. Start matching connections unattended with
  `mode_by: "owner:policy"` and no question. Diagnose an ineffective flag
  and its reason at startup.
  On every other chat approval connection, return the mode question once,
  before validation, roots, client forms or dispatch of the first tool call.
  Include both modes in `mode_notice`, the `mode_ticket` and exact calls.
  Omit run-first wording from notices and grant choices with `--review-first`
  or `--review-every-call`.
  The client answers via `harness_mode` with just `mode` and `mode_ticket`.
  The first settled answer on a connection carries `start`, at most 6,000 characters: one line per creating
  tool with its row fields, an `editing` line with fields for each of `set_parameter`, `change_type` and
  `delete_elements` that is an installed built-in (set_parameter's line says member names always work and
  common English names are resolved), one line per source with arguments and fields, healthy visible saved user tools
  with description, parameter names and `approved: true` under a recorded approval, the planning and
  defaults rules in short form, the other guide names and three filled calls (in ask mode the second types one storey as a
  `table` crossed with levels). It says unattended synchronous writes need no `harness_state` polling and that a plan gives next calls. Cut saved tools, then sources,
  then creating tools, with `<list>_more` and `<list>_page`. Count both guides in `guides_read`.
  The mode question says so in `next`.
- In unattended chat, `harness_mode` and `harness_state` accept a replacement `plan` of stages or kinds with optional
  counts. Skip omitted stages. Without a plan use the stages of `guides/stages.yaml` that have a count above
  zero, a failed table or an open repair, and `closing`. Keep the plan, progress and guarded
  repeat keys in the host's document report memory across connections. Use existing summary, built and repair
  evidence only. Show `harness_state.stages` within 600 characters and `stage_next` on change.
  Without a plan never send `stage_next: "closing"`: more tables may follow.
  Report missing prerequisites, including a current complete observation of zero walls, in `stage_note`.
  Without a plan give it only for a stage that is shown.
  Let the wall lookup at placement time report `no_host` per row.
- In unattended chat, keep the newest 5,000 creating observations in `harness/experience.jsonl` without caller
  names, IDs or values. Count each clean shape once per connection at close. After two clean connections prefer
  the lowest median characters per row, then median time. Mark two refusals with the same code as avoid.
  Use compatible tool digests from the last 30 days for examples only. Show provenance only with explicit
  `harness_tools` detail full. Inspect with `revit-harness experience` or disable with `REVIT_HARNESS_EXPERIENCE=off`.
- Record `mode_by: "client"`. Store optional `designer_reply` and `policy`
  redacted, with the reported `shown` flag. Never infer the source of the
  answer or use these fields to decide it. Pending reads, probes, lookups
  and status still work with `mode_pending` and the ticket. Refuse unattended
  if autonomy is unavailable, giving the reason and naming ask as available.
  Never suggest a mode change. A client-initiated change invalidates this
  connection's grant, chat, proposal, review and dialog tickets and open
  monitor exchanges. Bind tickets to their issuing mode. Repeating the
  current mode with its current ticket leaves the mode unchanged and can replace the unattended plan.
  When unattended, apply guide `defaults` without asking and report every
  default used and assumption. Pass the mode to the planner and omit its ask
  tool. Skip client forms when unattended or previously unshown. Leave tool
  reviews pending. On personal decisions return `mode_required` with the
  unattended action for the card, dialog or review. In ask mode reissue
  stale review tickets with the current rows.
  Only settled unattended mode permits `designer_decision: "autonomy"` after
  `autonomy_ready`. Ignore `designer_reply` on autonomy confirmations.
  Require chat grants, a configured monitor and no `--no-autonomy`. Record
  `mode_by` and retain `autonomy_policy` in the ledger, histories and report, and on results outside
  unattended chat replies for receipt compatibility, using
  redacted policy text, redacted mode reply or the mode name in that order.
  The monitor receives a fixed instruction to judge the change and never
  receives the mode notes. Review the first card and each renewal before execution
  unless run-once code qualifies for measured execution before review.
  Later cards also allow qualifying built-in creating tools, approved user tools and template reuse.
  The harness owns and checks the built-in code, and the calling agent owns the values.
  Require every entry to use the built-in pack for a name in `CREATING_BUILTINS`
  in `src/revit_harness/mcp_server.py`. Ignore missing packs. User packs with
  the same name never qualify. Each entry must also be eligible, outside
  `CAREFUL`, easy to undo and independent of the current selection. Keep all binding, document and
  verification checks. In an open autonomy period, run qualifying cards
  without confirmation, review or grant charges for up to 500 writes
  between monitor reviews. Count spent entries per connection in
  `builtin_since_review`. Review the whole card that would exceed 500
  under the usual grant and renewal rules. Any monitor review of a card
  resets the count. Show remaining autonomy runs in `grant_left` (zero
  without an open period) and 500 minus the count in `builtin_left` in
  both `harness_state.gates` and `harness_status`. Record `monitor: "builtin"`,
  preserve `agent:derived` and list `derived_unreviewed` in results and ledger rows.
  Count cards in `harness_status.monitor.builtin` and report the period's
  total skipped built-in writes and how many used derived values in one line.
  Use `--review-every-call` to review every unattended card.
  Require `expect` for saved code and writing user tools,
  including each such batch entry. Refuse excluded tools before card
  preparation. Correct a rejected card and submit the change for fresh
  review or decline it, continue and list skipped work in the final report.
  After monitor unavailability allow at most two further autonomy
  confirmations on that connection for the same pending card and prompt.
  Each needs a valid ticket and fresh review. Charge a retry before the
  review starts, even if cancelled. Retrying a later card still
  spends the existing grant. Clear stale retries and remove the block on
  approval. When retries run out, decline, continue and report. Agent
  review cannot release the card. Record these runs
  as `agent:mcp-autonomy`, never as the designer. This policy lasts only on
  that connection for up to `MAX_GRANTED_RUNS` later charged runs.
- Under autonomy or a conversation or project grant for every change,
  the harness may run a `harness_code` card or a structured user tool
  before its monitor review. For a structured call, pending designer review
  must be the only reason for care. The calling agent has no say in it.
  Exclude derived writes, personal approvals, batches, replacements, excluded or hard-to-undo
  tools, careful code, open questions, retries and the twentieth template call.
  Allow run-once code without `expect` to run before review when the dry run shows no deletion.
  Allow a new row function without `expect` too, in unattended mode only, when its table is one program
  without `derived` values. Measure that exact program.
  Otherwise require `expect` without deletions. Require no previous failure on this document, no adverse
  review of the code on this connection and fewer than three unfinished
  reviews of it. Match run-once code by `run_once_<digest>` and user tools by name.
  Check the combined source against probe refusals. Before measuring, require
  `features.document_changes: true` and a valid `get_document_state` header
  for the card's document, or review first with `no_change_journal`. Measure the guarded
  card with `dry_run_code` and ledger action `review_dry_run`. Require success,
  confirmed rollback, exact declared deltas and no deletions. In a row table allow deletions that a
  complete marks baseline proves internal. Allow modifications,
  unchanged counts and extra non-model dependants. With `expect` but no category breakdown
  require the total added to equal the sum of expected additions. Review first on
  unexpected model additions (`unexpected_additions`) or a dry-run exception (`dry_run_failed`).
  Stop on unconfirmed rollback, warn the designer
  and disable this path and background rewrites for the process.
  Require less than one third of this connection's median card review time,
  or less than five seconds with fewer than three samples. Exclude rewrite
  and parameterization requests. Otherwise give
  `review_first_because` and review first. The owner can disable this path
  with `mcp --review-first` or `mcp --review-every-call`.
  Keep the ordered write, checks and receipt. Record `monitor: "after"`
  and `review_state` on the result, ledger and histories. Review the same
  brief in a background slot behind waiting reviews, without questions.
  Lead with moved and removed items under `notices` and check whether the task names them.
  Omit touches from the brief. Any move or a removal outside `expect` precludes automatic template approval.
  Append the verdict linked to the execution and apply the usual template
  proof on approval. Compare the real counts with the dry run immediately.
  If the receipt indicates failure even with matching counts, or counts are
  unknown or unequal beyond verified partial additions, block the code, disable run-first for the process and
  flag the run in `ran_before_review` with ground `run_differs_from_dry_run`
  while review continues.
  A rejection, unavailable or failed review, unreviewed expiry or cancellation
  of a started review blocks run-first only for the same code identity for the rest of the connection.
  Leave the write in place.
  A row table that changed nothing is not reviewed: report `review_state: "not_reviewed"` and save nothing.
  Diagnose each unapproved run with its tool, evidence ID and ground.
  At shutdown mark unfinished reviews `unreviewed`, including those starting
  during shutdown, and allow one second for pending `after_review` ledger rows.
  Notify the next call once. Show `ran_before_review` in
  status and the unattended report with time, task, created IDs, ground,
  full reason and the designer's choices to keep, undo in Revit or request
  separate approved removal. Identify IDs taken from the tool result
  when the change journal is incomplete or unavailable. At task end `harness_review_tools` waits up
  to the review deadline and lists unfinished reviews as unreviewed.
  On `ask_in_chat` in ask mode show the full card text and ask the designer to choose from
  `ask_options` using a client question tool (on dsh, `ask_user_question`) or plain chat.
  Never answer for the designer. Use `harness_decline` for decline.
  Check a supplied card ID before dismissing. Store optional reason and
  designer reply redacted in this connection's last 50 annotated declines. Approval requires
  a later `harness_confirm` with a one-time ticket bound to the connection, session,
  operating mode, proposal, card and exact prompt. Keep the designer's words or selected label in
  `designer_reply`, redacted. Reply text never decides. Execute as `designer:mcp-chat`.
  Only use `once` (default) or `conversation` when the designer answered this card. The latter also
  grants every change on this connection, subject to the usual review and run limits.
  Offer the conversation choice and the form's `all` even on a first card
  requiring review, including a derived batch a renewed grant can cover.
  Excluded tools stay ineligible. The designer personally approves that
  card once. Review applies to later runs. Require the conversation choice
  on the original ticket and recheck the form's `all`
  eligibility. Refuse an unavailable grant, keep the card pending and ask again.
  Never grant a project through chat.
- `harness_status` returns configuration and reachability without a
  session ID, or the session's turn and pending card or question with
  one. Both include `grant_scope`, `project_label`, `autonomy_access`
  (`allowed`, `why`), `helpers` (`count`, `set`) and `tool_changes`.
  Both include process-wide `monitor` statistics for all attempts
  (`calls`, `approvals`, `rejections`, `questions`, `timeouts`, automatic `reasks`,
  `trimmed`, `median_ms`, `max_ms`, `skipped`, `builtin`, `tool_approved`, `after` and `after_rejected`).
  Add `undecided` only when a high-risk question stayed open.
  Report `enabled`, `disabled_because` when off, the number of runs before
  review (`after`) and counts by `review_first_because` for this connection
  in `harness_status.run_first`.
  Keep `agent_reviewed`, `monitor_reviewed` and `chat_approved` on the host across connections.
  Keep `autonomy_runs` on the connection. Chat rows contain designer
  decisions (`once` or `conversation`). Autonomy rows record initial,
  renewed and subsequent runs with `autonomy_policy`, `monitor_reason`
  and `monitor_notes`. At task end call `harness_status` with `report: 'full'` and show the designer `unattended_report`.
  Brief and full chat status include built for this connection and document, grouped by function or tool with requested and
  successful rows, zero-based failed indices, five checks, created and present counts and category totals.
  Each row's `checks` names the row checks (`created`, `verify`, `offsets`, `sill`) that ran on every successful row
  of every write with `ok` above 0 under that name (`element_rows.fixed_checks`). Name `offsets` or `sill` only when the
  program's own `compared` count, which never leaves the harness, equals the successful rows: an unconnected top, a missing
  parameter or a value given in `set` compares nothing. Fewer returned ids than successful rows, and single calls, give an empty list.
  Check up to 5,000 distinct IDs in one guarded read (180 ms callback, one second overall), returning null for unknown presence.
  In unattended mode run requested read batches and probes, even with a current summary or covered categories.
  In ask mode return built with already_verified instead of running a covered counting or listing probe unless verify_anyway is true.
  Neither this nor `in_summary` answers a probe that reads a category or an element id of a tool whose `checks` are empty
  or only `created` (`Built.reads_unchecked`), because the closing rule asks for that read. While such a tool exists, a
  probe by a class outside `built.CLASSES` also runs. Read batches keep `in_summary`.
  Require return and document collectors filtered by literal built-in category, a braced foreach over a literal category
  array or a class in built.CLASSES, all covered by built. Check interpolation expressions too.
  Allow only the calls and members in built.METHODS and built.MEMBERS for collection, loops, lists and strings,
  with local assignments and counters. Send probes with helpers, parameters, writes or unrecognized operations through normally.
  After the connection's first write, both chat status views carry `summary` from one fixed guarded read in
  `model_summary.py` (arguments as data, 180 ms pages, ten seconds overall): levels, grids, model instances by
  category, level and type, rooms with set finishes, wall lengths, floor areas, openings, structural columns and
  framing by material, door and window sill heights, warnings, and the materials and element types among the
  journal additions of this connection's writes outside tables. An unreadable part is null with a reason.
  Count in `categories` only Model-category rooms, areas and located elements, never views, materials, element types,
  view-specific elements or model and sketch lines. Drop a category whose elements have neither a level nor a type.
  Count openings by the host's level and shaft openings by their base level.
  Cache it by (`watch_id`, `document_id`, `change_seq`) and reread only when the number moved. Cut it to 8,000
  characters beside the brief and full budgets, with 60 room rows and `<list>_more` counts, and page the lists
  with the `summary_*` sections in their own order. `harness_state` shows it from memory while no write has
  happened since it was read.
  In ask mode, while no write has happened since the summary was read and the change number is unchanged, answer a read
  batch, or a probe without helpers or parameters whose code `built.reads_only` accepts, with `summary` and
  notice `in_summary` instead of running it. That rule widens the counting rule: collectors, parameter reads,
  geometry reads and string building pass; creation, deletion, parameter or member writes, transactions, files,
  processes and calls by name run normally. `read_anyway` or `verify_anyway` runs it.
  A `harness_code` probe that `built.reads_only` accepts, whose collectors all select a literal category or a
  class in `built.CLASSES` and that reads by id only `GetElement(x.LevelId)` or `GetElement(x.GetTypeId())`,
  gets a `hint` once per connection when tables (not single calls) of this connection whose program ran more
  than IsCreated (`element_source.fixed_checks`) created every category it reads on the open document: "These
  elements passed their row checks; harness_status built lists which." Read the document header only after that local
  check passes. Never refuse for it (task book 32 N4).
  Scope runs, summaries, derived counts, review problems and all four histories to the open document
  plus unidentified actions. Identify an open document by the pair (`watch_id`, `document_id`).
  Once a read supplies a nonempty `path_hash`, use it for the pair, including earlier actions and pending tools.
  On the first status or write for a new pair at that path, check up to 20 newest created IDs
  in one guarded read. Only a successful read finding none of the sampled IDs closes the previous
  generation. Count it in `other_documents`, mark its pending tools as saved elsewhere and keep
  discovery history intact.
  A failed pre-write header read leaves the action and any first-run tool unidentified.
  Keep the eight most recently used documents per connection and forget their mappings on eviction.
  Count omitted documents and actions,
  including evictions, in `other_documents` without counting a reviewed run twice.
  Without a current document read, include all retained documents.
  Keep grant accounting unchanged and list all pending tools with `saved_in_this_document` when known.
  Default to `brief` with up to ten runs, `older`, `report_next`, no earlier summaries and only name, description, state,
  known document membership and, in chat approval, the known saving build on pending tools.
  Use compact JSON for brief chat status and share 600 characters across pending descriptions and
  build labels, allowing at least 28 characters per description.
  Start with ten entries per review history and ten tool changes, plus five recent document changes.
  In brief histories and runs, show 160 characters plus `...` for longer text and at most two notes.
  Mark shortened entries with `cut` and count omitted notes in `notes_more`. Above 20,000 wire characters,
  reduce these lists to five then two, preserving `older` and `<field>_older` counts.
  Set `brief_overflow` if still oversized. Preserve the 0.2.0 status protocol.
  Unattended, `report: full` also carries `tool_review`, the rows `harness_review_tools` lists there,
  and `review_tools_included: true`, after that call's waits for run-first reviews and saves when the
  connection is idle. It is false when those rows do not fit.
  With chat approval, fit `report: full` in 12,000 wire characters with status, totals and a count
  and five newest one-line summaries per section. Page `tools` (visible user packs), `pending_reviews`,
  `repairs`, `journal`, `history` and `built` newest first with zero-based `offset` and `limit` (default 20, maximum 100).
  Return `total` and `next_offset` (null at the end), dropping whole trailing entries to fit 16,000 characters.
  If the first entry cannot fit, report `entry_too_large` at its offset.
  Include the descriptive notice without the question for unattended work. List pending tools in status
  and, only with chat approval, in the report. Retain up to 50 `earlier_actions` summaries within 16,000
  JSON characters. Retain this connection's last 50 `runs` under autonomy,
  monitor review or grants, including agent review under a grant. Count
  omitted runs in `older`. Each spent batch entry has its own row. Include
  time, identity, tool or saved code name, one-line task, reason, notes,
  expectation checks and added, modified and deleted counts. Keep unknown
  counts null when complete document history is unavailable. Reserve the
  `autonomy` access object for call, code and confirm results. On those
  results `autonomous` marks execution in unattended mode (unattended chat replies omit it), and
  `agent_reviewed`, `monitor_reviewed` and `chat_approved` are booleans.
- Reply budgets (task book 32 P1, `reply_budgets.py`) apply with chat approval in unattended mode only. Ask mode
  and the 0.2.0 protocol are unchanged, and the stored result keeps every field for `harness_result` and the ledger.
  Budgets in wire characters: a table write reply (`harness_call`, `harness_code`, `harness_confirm`,
  `harness_result`) 900 without failures plus 300 per failed row for up to five (then `failed_more`); an error 900;
  failed rows with the same check and error are one entry of `failed` with `count` and `indexes`, and `failed_more` counts the rows of further errors;
  a plain `harness_tools` list 4,000; a `names` call 4,000 per name; `report: 'full'` 12,000 with each section
  at most 2,000. `tests/test_reply_budgets.py` measures each kind on one fake run.
  A write reply keeps state, text, rows, ok, counts, ids (first four, last four and `ids_total` above eight),
  failed, notices, `rows_sample` (not for typed rows or a previewed ticket), the five checks as `row_checks`,
  monitor, evidence_id, state_seq, the four gates, every safety field (`derived_unreviewed`, `previous_failure`,
  `review_state`, `already_ran`, `normalized`, `retried`, `repeat`, hints and warnings) and `next` only when it
  differs from the previous write tool reply's. Each `rows_typed` note names its tool and shows once
  per connection. Cut `existing` to five entries with `existing_more` only when every entry
  has an id (rows this session wrote earlier). Keep a list with an `ensure_*` entry whole. When a write reply
  with a notice and left-out rows exceeds its budget, hold the task-end reminder for a later reply, then list
  fewer `existing` entries and raise `existing_more`.
  `usage` stays as an empty list because the schema requires it. Moved to the ledger,
  histories, trace and report: `autonomy_policy`, `mode_by`, `autonomous`, `monitor_reason`, `seconds`,
  `review_waited_s`, `monitor_notes` (a count and the first note's first 160 characters stay), usage, `classes`
  with nothing moved or removed and a validation that passed.
  After the start pack a plain `harness_tools` list without query, names, needs, task or detail returns `names`
  only; `detail: brief` or `full` restores the rows. A `names` call keeps one `example` and drops `tool_changes`.
  In `report: 'full'` each list over 2,000 characters becomes `<list>_section` with its count, five newest
  one-line rows and the section to page. An error keeps one `text` and `errors[0]` with field, expected and
  example (from `row_forms.FORMS` by field), drops a message the text repeats, counts others in `errors_more` and
  removes the text from `next` unless nothing would remain.
- Once a write starts, let it finish. Retry cancellation of interruptible work
  until the producer exits, including when a stream closes.
- With chat approval, `call_retries.py` classes as infrastructure `revit_unreachable` (a refused or dropped
  connection, the harness's own read timeout, an unverified document read) and `source_read_failed`,
  `execution_failed` or a read's failed receipt whose message says the add-in timed out or is busy or the
  connection closed. `MCPHost.dispatch_retrying` runs a `harness_call` or `harness_code` again: a read or probe
  after 250 ms and again after 1 s, a write once after 250 ms only while its confirmation token was never
  consumed (`Activity.sent`), after dismissing the failed attempt's own new session. Never retry a write in the
  caller's session, a confirmation, an answer or a dialog. The final reply carries `retried: n`.
  Keep the last 20 failed calls per connection as (tool, digest of the arguments without task and context,
  error code, first error field). A failure with the same four as the previous failure of that tool adds
  `repeat` with `expected` and one filled `example`: the reply's row form, else `row_forms.FORMS` by field,
  `row_forms.CODES` by code or the tool's declared parameters. `repeat: 3` sets `next` to change the approach
  or skip and report. A success of the tool or other arguments reset the count. Never refuse for it.
  Monitor rejection counting is separate and unchanged.
- With `--trace`, append one content-free phase timing row per MCP `harness_call`
  invocation. Label MCP model usage and timing rows with the server route. Keep timing rows out of model usage accounting.
- App-server approval mode comes only from the owner's command line and defaults
  to `none`. There is no unattended mode. In `person` mode the server trusts the
  client program to approve a card only after a person acts on it. A write sent
  with `call` executes immediately in this mode unless `dryRun` is set, and the
  unattended exclusions do not apply. The namespaced exception to the confirmer
  rule is the ledger identity `designer:app:<name>`. The server takes the name
  from `--client-name` if supplied, otherwise from the client's `initialize`.
- Use httpx for OpenAI-compatible HTTP. Do not use a vendor LLM SDK.
- Access the Revit model only through the published `revit_bridge` package.
  Inspect blocking windows out of process in `revit_dialogs.py` on demand,
  after five seconds and on timeout. Require a disabled main window and
  its system-identified enabled popup. Refuse any other visible, enabled
  window owned by that main window as ambiguous. Cache a block per connection for ten
  seconds until an answer or successful reply. Refresh it on new scans.
  Redact and bound data. Bind the digest to the title, bounded text and choices.
  Finish sent writes with the dialog record. Only direct ask with chat
  approval may answer a fresh enabled choice. Wide grants and autonomy
  permit English and Chinese reminder choices and exact cancellations
  (`agent:mcp-dialog`). Check state after cancelling. Autonomy returns
  `dialog_needs_person` with alternatives or stops without waiting. On an
  unknown scan, retry the call once, then continue or report.
  In unattended mode permit cancellation and dismissal even before a
  grant or during renewal. Allow `escape` only on a fresh one-use scan
  bound to the digest and target, with the caller's reason why no answer
  or save is needed. Never on a save prompt with unverified writes.
  Activate the Revit main window, verify the process and foreground
  popup or main window, send one Esc and rescan. Report any remaining
  or following dialog. Stop and report if no permitted action can close it.
  Block saves during pending or running cards. Only in ask mode seek personal answers in
  a client form. Use one-time chat answers only under the card fallback
  rule. Otherwise the designer answers in Revit. Only a personal save
  choice with verified closure and no following dialog clears the displayed
  unverified writes on this connection. Log each sent press, including Esc,
  with `save_chosen` and the remaining count. Limit to five in 20 minutes.
  Personal answers spend no grant capacity. Verify closure with no further
  input or automatic retries.
  No monitor, planner, coder or probe can answer. Test only with fake windows.
- Read configured API keys only from the environment. Redact known secrets in files, logs, events and traces.
- Use ASCII typographic symbols in code. Preserve functional Chinese literals.
- The only Markdown files are README.md, CHANGELOG.md and CLAUDE.md.
