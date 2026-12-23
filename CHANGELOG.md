# Changelog

## [Unreleased]

## [0.4.1] - 2026-12-23

### Fixed

- Under `REVIT_HARNESS_ABLATION=no-row-checks`, a table that the designer approved no longer alternates between
  `monitor_question` and `grant_budget` (or `ask_in_chat` in chat). The answer to the monitor is kept while the
  designer is asked again. A high-risk card whose question stayed open runs on the designer's next approval
  without another review, as it does without the switch.
- `harness_status.monitor` counts a high-risk card's question that stayed open as `undecided`. The key appears
  only when there is one. The trace already wrote this `outcome`, but no counter included it.
- Under `REVIT_HARNESS_ABLATION=no-tables`, the input schemas no longer list `rows`, `rows_from` and the fields
  that work only with them, nor `kind: sources`. Sending `rows` or `rows_from` is still refused.

## [0.4.0] - 2026-12-23

### Changed

- The `levels` source accepts `storeys` with `pairs: true`: each named storey is paired with the
  project's next level. `names` still filters the levels before pairing, and the two cannot be combined.
  A named top level is skipped as `no_next_level` and a name without a level as `unknown_storey`.
- The unattended `start` answer says when to send a table, one cross for equal storeys, and `where` or
  `skip` for a partial grid. Its table example names two storeys. Only a `rows_from` form from
  experience replaces it. The `grid_intersections` entry shows an L-shaped plan.
- When a second storey repeats a table, the reply names the two storeys as written and gives the
  form for others with an empty list of names. Sent as shown it writes nothing. This comes once per
  tool and table, after the write, and not when the tops are not the next level.
- The connection records every row it writes with its element id and a status: `written`, `existing`,
  `failed`, `removed`, or `changed` when the element was edited after the write. Equal rows have a record each.
  `harness_state` shows the counts per category once something was written. Its new optional `elements`
  argument gives counts per level and type, the ids of one level, type or place, or with `ids_of` all ids
  of one row. It answers from memory without a Revit read. `as_of` is the change number it is current to.
- A row of a built-in creating tool that this session already wrote is left out of a table or a single
  `params` call, and reported under `existing` with its id. The add-in's change journal decides: every
  change since the write must be known and none may have deleted or modified the element. Only a creating
  write of this connection by a built-in creating tool may modify it, such as a later wall that joins. An
  edit by the model itself, such as `move_elements`, counts. A changed or deleted element's row is written.
  The same holds for the element that a row names by `wall_id` or `reference_id`. Where 0.3.0 answered
  `already_ran` for a changed element, the row is now written and can duplicate it. The reply and the
  preview then name the element under `notices` or in `text`.
  Without the journal, after a gap in it or a failed read, the call runs as before.
  The record never leaves out rows of saved tools and of `harness_code`. A whole table sent again to a
  saved tool can still be answered with `already_ran`, as before, by a presence read.
  `REVIT_HARNESS_ABLATION=no-row-checks` turns the check off.
- `run_again: true` skips this check. It is accepted on `harness_code` and on a `calls` batch too.
- A repeated call to a built-in creating tool is answered from memory when the journal proves every
  element it made is unchanged. A proven change or deletion runs it again. Without proof the presence
  read decides as before.
  A call that left rows out is not remembered.
- A row that was left out closes no repair. Only the repairs a call names and those of rows it wrote close.
- `harness_state` refuses `elements` together with `since`, `wait_s` or `plan`.
- `scripts/check_written_elements.py` checks this record against real Revit.
- A monitor question that stays open no longer releases a high-risk card. When the second review still asks,
  or the question allowance is used up, a card that deletes, may delete, keeps running or is hard to undo
  returns `autonomy_unavailable` with the whole question. Other cards still run with the question as a note.
- `harness_tools` lists, `needs`, `task` picks and `nearest_tools` choose from one pool that includes
  `ensure_material`, `ensure_family_type` and `ensure_layered_type`.
- Tool search treats plural and singular as one word and does not require numbers, sizes and level marks to match.
- A need without any English word is `judged: false` instead of `missing: true` when no monitor judged it.
  A tool that shares only one word with a need is no longer a settled answer.
- The hint that elements passed the fixed row checks comes only for tables whose program checked each
  element. A table of a saved function without `verify`, such as beams, no longer counts.
- The planning guide says to poll `harness_state` only after `wait: false`. The `harness_code` description says
  that code without rows runs once and is not saved as a tool.
- The examples of row sources and of the `code` guide use neutral names.
- `REVIT_HARNESS_ABLATION=no-tables` now removes only tables. Built-in creating tools stay listed and take
  one element per call in `params`. `no-context` now also removes the advice about sources, loops and tables from
  the instructions, tool descriptions and `planning` guide, while tables keep working. Both switches changed meaning, so
  runs made with them before this change cannot be pooled with later runs.
- `harness_state.repairs` groups the open failed rows by tool, check and error text: the count and one example per
  group within 1,500 characters. The new argument `repairs: {"group": ...}` gives every row of a group with its id,
  values and the full error in pages of 3,000 characters, and `repairs: {}` lists every group.
  `repairs_open` is on every board reply, and `repairs_more` counts groups. The list held up to 50 full rows before.
- In unattended replies, failed rows with the same check and error are one entry of `failed` with `count` and
  `indexes`. `failed_more` counts the rows of further errors. A `TryEach` reply gives its failed rows once.
- A refused `table.path` names the folders of `--data-dir`, or says that none is allowed and to use `table.text`.
  A relative path is looked up in those folders, not in the server's working folder.
- `ensure_family_type` reports in `notices` when Revit keeps a material as the default of new instances. The type
  itself then reads back empty. The refusals of a material by its bare name and of `{material: name}` beside `map`
  give the accepted form.
- An unattended reply no longer offers `harness_confirm` for a card that has run.
- `rows_typed` names the tool and the table form, so one tool's notice no longer hides another's.
  `REVIT_HARNESS_ABLATION=no-context` removes it.
- In unattended mode a new row function of `harness_code` runs before its monitor review when its
  dry run is short and deletes nothing but Revit's internal elements. The reply has `monitor: "after"` and
  `review_state: "pending"`. The function is saved only when the monitor approves it. Until then a
  `harness_call` by its name, or the same code again, runs at once too and shares that review.
  A call that needs it saved, such as another function calling it, waits. A rejection leaves the rows in the model,
  lists them under `ran_before_review` and saves nothing. A table that changed nothing is not reviewed
  (`review_state: "not_reviewed"`). Careful code, `replaces`, batches, `derived` values and code already
  rejected are still reviewed first. `--review-first` turns this off.
- `scripts/check_run_first_rows.py` checks this against real Revit with a stub monitor.
- Each row of `harness_status.built` has the new field `checks`: the row checks that ran on every successful row
  under that tool's name, from `created`, `verify`, `offsets` and `sill`. `offsets` and `sill` count only when a value
  was compared, so not for a wall without a top level. It is empty for tools used in single calls and for functions
  that do not return their element. In ask mode a probe of such unchecked elements, or of those only checked as
  `created`, now runs instead of being answered with `in_summary` or `already_verified`. The closing rule now asks for one targeted read-back of tools whose `checks` are
  empty or only `created`, and for no other read. `scripts/check_built_coverage.py` checks the field against real Revit.
- `harness_call` and `harness_code` accept `keep_reason` (30 to 500 characters) with chat approval. It answers
  `use_source`, `use_levels` and `use_builtin` in one field. `typed_rows_reason` and `own_function_reason` still
  work and win when given beside it. Where no refusal uses it, the reply lists it under `ignored`.
- The sentences of the chat instructions, the `planning` guide, tool descriptions and those refusals come from
  one table, `rules.py`. A guide file can name a group of it with `rules_from` in place of `rules` and `short`.
  The guides that `harness_tools` returns keep their fields.
- Without a plan, `harness_state.stages` lists only the stages that have elements, a failed table or an open
  repair, and `closing`. It listed every stage before and named the first one without elements as `next`.
  `stage_note` is given only for a listed stage, and a write reply never says `stage_next: "closing"`. A plan works
  as before. The unattended `start` answer says that a plan is what gives next calls.

## [0.3.0] - 2026-12-19

### Changed

- After the first write, chat `harness_status` and `harness_state` carry a `summary` of the open
  model from one fixed read: levels, grids, counts by category, level and type, rooms, wall lengths,
  floor areas, openings, structural materials, sill heights, warnings and the materials and types
  this connection created. It is cached until the document changes, cut to 8,000 characters and
  paged with `summary_*` sections. Read-only probes and read batches after it return the summary
  with `in_summary` unless `read_anyway` is set.
- Built-in grid rows no longer fail verification because a new grid has no curve before regeneration.
- A later successful write that creates a failed row's element closes its repair with `closed_by`.
  `abandon` also takes a list of IDs with one `reason`, or `all_superseded`.
- Run-once and reused code report journal additions, touches, moves and removals.
  Eligible changes can run before review even on a first run-once card.
  The monitor sees moved and removed elements first. An adverse verdict blocks
  that code identity on the connection. Other tools remain eligible.
- Chat `harness_code` accepts optional `considered` reasons and up to 12 expectations.
  Probes and run-once calls default the description to the task. Run-once writes
  without expectations receive review first and report measured category counts.
- New `harness_code` writes run once by default and ignore `single_use`.
  Preparation and replacements still save. The 0.2.0 protocol still honors `single_use`.
  The harness trims `harness/run_history.jsonl` to 200 rows above 260 and skips
  rows over 80,000 JSON characters. Discovery by compare and extract is now disabled.
  Built-in matches on run-once writes appear in `builtin_alternatives`.
  Exact duplicate code still blocks the write.
  The dormant discovery path retains `tool_changes`, `next_tools` and `verified: false`.
  One-off names are display labels. Reserved names return `name_taken`.
  Saved tools with three or more numbered inputs following the same pattern
  show `fixed_units` and a note about reuse across different unit counts.
- `TryEach` checks each element with `IsCreated` in its own sub-transaction,
  rolls back and lists failed rows, and totals hosting kinds at creation.
  Explained shortfalls return `partial: true`. Chat clients can repair or `abandon` items from
  `harness_state.repairs` and track `repairs_open` and outcomes in status.
- Create one kind per call with `rows` or `rows_from`. A new element function
  becomes a pending tool. Use defaults for optional inputs and overloads for different shapes.
  Fixed row, verifier, journal and movement checks decide done, partial or check.
  HostWallAt resolves door and window hosts by level and point.
  The new `mcp --no-code` option disables caller and planner code submission.
  Successful batch entries return only their index, `ids` and any notices.
  Category totals appear in `counts`. Full records remain in evidence.
  The 0.2.0 protocol is unchanged.
- The planning guide recommends copying storeys when extending an existing model.
  The new helpers are `LevelElements`, `CopyToLevel` and `TopsNotAtALevel`.
  Copies must reference the existing target level and receive the usual placement offset notices.
- Brief `harness_status` shortens review text and notes and counts older entries.
  It reduces list sizes above 20,000 characters and flags any remaining overflow.
  A new file at the same path gets a separate report if none of the sampled
  created IDs remain.
  Each connection tracks eight documents. Unsaved documents have separate
  reports and keep their history on first save. Agent reviews, monitor
  reviews and chat approvals remain available across connections.
  `other_documents` counts omitted work and pending tools remain shared.
  Use `report: 'full'` for all retained history and tool details.
- Successful code and user tool writes report unexplained placement offsets
  on new columns and walls in `notices`. A batch gets one advisory check.

- For benchmarks, the owner can repeat `mcp --hide-tools NAMES` to hide
  built-in and user tools for one server process. Equivalent code can be
  saved under a new name. Unknown names stop startup. Refused calls show
  the requested name in activity and completion rows just like unknown
  names. Saving under a hidden name returns `name_taken` and asks for another name.
- After the first card and between renewals, only the 24 built-in creating tools
  in `CREATING_BUILTINS` qualify for the unattended built-in review exception.
  Other built-in writes require review of the whole card. Creating tools
  can skip review even with derived values. The harness owns and checks
  the code, and the calling agent owns the values. Every entry must qualify.
  Results and ledger rows show `monitor: "builtin"` and `derived_unreviewed`.
  During an open autonomy period, qualifying cards run without confirmation
  or grant charges. The monitor reviews the whole card that would exceed
  500 such writes on the connection. Any card review resets the count.
  `harness_state.gates` and `harness_status` show `grant_left` and `builtin_left`.
  The unattended report totals skipped built-in writes for the period,
  including the number with derived values. Reviewed cards, approved templates
  and ask mode retain their grant rules. Use `--review-every-call` for review
  of every unattended card.
- `harness_call.calls` accepts 1-50 writes with chat approval and up to
  20 without it. Careful built-ins require separate calls in all modes.
  Large batches omit column padding. The 60,000-character JSON limit
  still covers the complete proposal. A long approval prompt shows whole
  leading entries, a cut marker and the omitted count within 30,000 characters.
- Clear `needs` matches return immediately. A single six-second monitor
  attempt queues behind reviews. If it fails, undecided lexical results
  carry `judged: false`.
- `harness_state.gates` reports median `review_s` after three reviews and
  `write_s_per_entry` after a write. Results that waited for a review include
  `review_waited_s`. The planning guide explains when `wait: false` helps.
- Preparation rejects excess deletions with `expect_mismatch`. Reads and
  probes respect `after`. An `autonomy_ready` card retains dependencies
  through confirmation, returning `dependency_failed` if a prerequisite failed.
- `harness_code` with `prepare: true` now requires `expect` and checks the
  defaults during rollback. Failed checks prevent publication. Template
  reuse requires an exact add-only match and token equality at the published
  defaults. Revocation follows the proposed save name.
- Calls take their place on arrival. A failed prerequisite now returns
  `dependency_failed` even when the dependent call could reuse an approval.
  With `--monitor-parallel 1`, background calls and preparations wait their turn.
- The board distinguishes pending cards and `input_required` from execution
  failures. It bounds timing samples and tool history, ends waits at shutdown
  and ignores changes to `review_slots_free` alone when advancing `seq`.
- `harness_tools` with `needs` omits tools excluded in the current mode and
  marks tools still saving. The planning guide covers preparation expectations.
- A pending user tool can reuse a monitor-approved template with derived
  values when the usual checks pass, including `expect` on every call.
  Results and ledger rows list `derived_unreviewed`. The unattended
  report counts these calls. Every batch entry must qualify.
- A question converted to rejection now revokes template approval and
  counts toward rejection limits. Cancelling a started review revokes
  approvals and blocks the card's code without counting a rejection.
- Except for eligible run-once code, the monitor must approve the first
  unattended card and renewals before execution. Derived values still rule out run-first. Only
  pending user tools with readable review records qualify for run-first
  structured calls. Mode and grant notices honor both review switches.
- Run-first requires a document watcher and a valid state header before
  measurement. Otherwise cards get prior review with `no_change_journal`.
  Checks use this connection's card review times and exact expected
  additions, allowing identified dependants. A dry-run exception falls back to prior review. Only an
  unconfirmed rollback halts rewrites. Unknown or different real counts
  and unsuccessful receipts even with matching counts trigger
  `run_differs_from_dry_run` and stop run-first process-wide.
  A failed check follows written code across save names.
- Rejection, unavailability, failure, expiry or cancellation during a
  review stops run-first for that identity for the rest of the connection across mode changes.
  Rejection memory, counts and template revocation apply immediately,
  even on declined cards or cancellation while waiting to write. Earlier
  writes and saves cannot restore a revoked template approval. Shutdown
  records unfinished and newly arriving reviews as `unreviewed`, diagnoses
  unapproved runs and waits up to one second for pending `after_review` records.
- Under autonomy and grants for every change, eligible measured changes can
  run after a verified rollback check and receive their monitor review
  in the background. Use `--review-first` to opt out. Results explain
  `review_first_because` or show the pending review. Status counts
  `after` and `after_rejected` across the process. `harness_status.run_first`
  reports `enabled`, `disabled_because` when off, `after` and counts by
  `review_first_because` per connection. Tool review waits at task end, and
  `ran_before_review` lists runs needing the designer's decision.
- MCP runs up to four monitor reviews concurrently by default. Set
  `--monitor-parallel` from 1 to 8. Writes, including late form replies,
  keep arrival order. A limit of 1 also serializes review with verification.
  Status shows in-flight calls and uses cached connectivity during work.
  Clients can wait for each result without polling.
- Verified written runs return before parameterization and atomic publication.
  Calls wait for the save outside the write lock. Tool review waits up to
  the save deadline. Failed replacements leave installed versions callable.
  Shutdown stops saves before rewrites.
- Pending user tools can share one monitored batch. Eligible calls with
  checks reuse an approved template for up to 19 consecutive calls. The
  twentieth gets a fresh review. See `monitor_evidence_id`, the skipped
  count and `--review-every-call`. Rejection and unavailability revoke
  reuse across the card. Only approvals and questions get a fresh review
  after intervening failures. Cancelled retries count against the retry limit.
- Monitor reasons, questions, notes, selection and duplicate explanations and
  parameter descriptions retain the complete redacted text. Length alone
  never invalidates a reply. Traces include `monitor_reply`, and the ledger
  and histories retain the review text. The `trimmed` counter stays at zero.
- T75 filters proposed parameters by their literal sites and reports up
  to five dropped names and grounds in `parameterization_dropped`.
  `harness_code` completes missing base helper calls in `uses` and reports
  `uses_added`. Document identity guards now flag `scene_default` without
  changing saved values.
- T73 wraps long C# lines, flags scene-specific defaults and catches fixed
  IDs and coordinates before review. Tool search shows oversize saves.
  Duplicate checks compare descriptions and past tasks. Review shows why
  a rewrite failed and lets the designer retry it. Interrupted jobs and
  temporary writer failures can retry once after restart.
- T72 reports ignored fields and shortened text, returns exact catalogue
  rows with tool origins, and groups argument and pack errors. Written
  parameters can infer types from defaults. Declines can include a card ID,
  reason and designer reply. Rollback refusals identify the token and line.
- T71 asks once per connection for the mode. Answer with `harness_mode`
  and `mode_ticket`. Reads can continue while the choice is pending.
  Client choices report `mode_by: "client"` and the repeatable
  `--unattended-client` option reports `mode_by: "owner:policy"`.
  Unattended runs report assumptions and can send one Esc to a verified
  popup. The `defaults` guide is available on request. Queued confirmations
  report intervening declines and personal approvals preserve grant runs.
- Probes allow 24,000 caller characters and unattended writes allow 64,000,
  without line limits. Ask cards retain their display limits. Combined source
  fits 120,000 characters for ask and probes, 176,000 for unattended writes.
  The monitor sees hashes and model effects for verified helpers and full
  source for unverified ones. Required evidence must fit in full.
- Oversize unattended saves report their size and require a version that
  fits before use in ask mode. Background rewrites of oversize or single-use
  unattended saves await designer acceptance in `harness_review_tools`.
- Lookups can run alongside Revit reads and probes, which run in order.
  Each connection queues writes through verification, mode changes and
  tool reviews. Dialog answers can unblock a running write. Pending mode
  choices leave reads free. A mode change invalidates an in-flight plan.
- `harness_tools` with `kind: helpers` lists all names, groups and summaries
  by default. Query by group or Chinese geometry keywords. The
  `reference-geometry` v8 guide starts with helper search and covers
  the 29 base geometry helpers. Experimental `SlabRegions` v1 assigns
  shared corners in order. The seven-slab probe checks tiling, total area
  and all 21 pairs.
- Unattended confirmation uses the connection's mode choice. Omit
  `designer_reply` for autonomy and supply `context` on the proposal.
  Personal decisions on unattended cards, dialogs and tool reviews
  return `mode_required` with a next step for that operation.
- `OffsetLoopEach` v5 and `OffsetLoopEachOn` v4 step between collinear
  offsets, including zero. `BoundaryOffsetsMm` v3 supports `exterior`
  for the non-overlapping slabs in `reference-geometry` v7. The fixture
  probe compares seven slab areas with the outline and checks all 21 pairs.
  Combined source errors list helper sizes.
- The README lists verification and limits by feature. `UnionStatus` v6,
  `OuterBoundary` v7 and `outer-boundary` v5 give advice for plain rings
  and flag undetermined outlines as incomplete. The probe reports no
  perimeter failures. Covered wall ends and enclosed cores inside open
  perimeters are excluded. `LinkedElements` v2 can report unloaded and
  nested links in `unread`.
- `CircuitLoops` and `BoundaryOffsetsMm` probes measure committed circuits.
  An optional fixture separation line enables the merge checks. Both loop
  helpers and `reference-geometry` v5 explain when new boundaries become visible.
- Status reports the mode and pending tools. Unattended reports include
  the notice and earlier actions. Earlier action summaries are limited
  to 50 rows and 16,000 characters.
- Chat tool review requires a designer reply and a one-time ticket for
  the listed rows. Stale tickets return the current list for a fresh
  decision. Unattended sessions leave the tools pending.
- Corrected code can replace an open monitor question in its own session.
  A new session leaves earlier cards pending. Monitor reviews of stored
  tools and rewrites show C# braces without the bridge's template escapes.
- Dialog inspection refuses ambiguous owned windows. A press dispatched
  before a timeout counts as an attempt even if the provider hangs.

- Experimental `UnionStatus` v5 and `OuterBoundary` v6 require an inner
  ring and no free ends, report unread geometry and bridge full wall
  ends only at the designer's stated length. `PlanFootprint` v2 flags
  partial tops and compares the mid-height section.
- `RoomLoops` v2 joins within 0.1 mm. It and `BoundaryOffsetsMm` v2 use
  `LoopRoles` v1 to distinguish holes. `OffsetLoopEach` v3 and
  `OffsetLoopEachOn` v2 name adjacent collinear edges with unequal offsets.
- Mixed catalogue rows identify their kind and explain helper usage.
  Calling a helper as a tool gives instructions for `harness_code`.
  These hints are disabled with `--no-chat-approval`.
- Experimental `OuterBoundary` v5 and `UnionStatus` v4 leave gaps open by
  default. Enclosed outlines remain available. `skippedComponents` lists
  open components and their gaps. When none are enclosed, `failed` is
  true and `failure` names the gaps. The `outer-boundary` guide v3 requires
  the designer's request and length before bridging. Report every bridge.
  Saved tools retain their pinned versions.
- The monitor trims long reasons, questions and notes and keeps the first
  three notes. Status counts shortened replies in `monitor.trimmed`.
  A malformed verdict gets one retry, as for a timeout.
- Failed count checks report up to five changed categories when known.
  The next card and monitor brief show the earlier failure even when
  the check stays in place. The process remembers 20 tool and document
  pairs, flags stale evidence and never retries the write.
- The dialog reader recognises the Chinese save reminder and exact cancel
  choices on unfamiliar dialogs. Client-policy autonomy returns permitted
  choices or stops without waiting for a person. A ten-second connection
  cache avoids repeated bridge delays.
- A good write no longer hides earlier unverified writes on the connection.
  Only the designer's own save choice with verified closure and no following
  dialog clears them. Status lists the last five, and dialog answers and
  report rows show `save_chosen` and the count.
- The monitor checks safety and consistency. The caller owns input values
  and can correct or confirm them before execution. Rejections require
  `destructive`, `out_of_scope`, `irreversible`, `mismatch` or `unsafe_code`.
  After three rejections on a connection for the same code tool name or
  normalized body, unattended callers stop resubmitting it and report it.
- Reviews and save-time parameterization now get three times the monitor
  budget (60 seconds by default) at every brief size. Both can extend an
  active stream once and retry a timeout or transient transport failure once.

### Added

- With chat approval, `harness_state` shows active calls, recent completions,
  user tools and available monitor slots. Wait for changes with `since` and
  `wait_s` without contacting Revit or a model.
- Submit up to eight automatic calls with `wait: false`, require earlier
  successes with `after` and collect full results with `harness_result`.
- Prepare new tools without a model write. Require monitor approval,
  guarded rollback and a single save. Mark unused preparations at review.
- Read the `planning` guide and match up to twelve needs against installed
  tools in one `harness_tools` call.

- Blocking Revit dialogs appear on status and bridge timeouts. Reads
  can return early with `revit_dialog_open` while sent writes finish.
  Direct ask mode with chat approval adds `harness_dialog` for one
  verified choice under a wide grant, autonomy or a personal form or
  chat answer. Dialog presses spend grant runs and have separate ledger
  and unattended report rows. Use `scripts/check_dialogs.py` for a
  read-only Windows snapshot.

- Supply up to 1,500 characters of `context` with `harness_call`
  or `harness_code`. The redacted account is bound to
  the card ID. A `monitor_question` pauses the card without spending a run.
  Submit a correction or send `monitor_answer` with the session and card
  IDs. The monitor sees new probes and can ask once per card, up to five
  times per connection per 20 executed cards.
- Approvals carry `monitor_notes` through the result, ledger and status.
  `harness_status.monitor` counts questions. Call `harness_status` with
  `report: 'full'` and show the designer
  `harness_status.unattended_report` at task end for the last 50 runs
  on this connection, including count checks and changed-element counts.
- Read `reference-geometry` with `harness_tools` using `kind: guides` for
  rules and helper signatures. Writers receive matching rules automatically.
  Status lists guides fetched in full. Code replies flag likely coordinate
  literals with a hint.
- Search versioned C# base helpers with `harness_tools` using `kind: helpers`
  or `all`. Name helpers in `harness_code.uses` for a probe or change. Cards
  show the versions, saved tools pin them, and the monitor sees their source.
  `harness_status.helpers` reports the catalogue count and digest.
- Direct ask mode enables autonomy by default with chat grants and a
  configured monitor. The owner can disable it with `--no-autonomy`.
  The monitor reviews the first card and each renewal before execution
  unless run-once code qualifies for measured execution first. Runs use
  `agent:mcp-autonomy`.
- At save time the monitor can suggest parameters for literals. The harness
  accepts them only after verifying C# token equality at the original
  defaults and repeating the sandbox and compile checks.

- MCP can generalize a saved single-use tool in the background. The writer
  derives scene values from the open Revit document. The harness verifies
  the rewrite in a rollback-only dry run and requires monitor approval or
  explicit designer acceptance. Check progress in `harness_status.tool_changes`,
  proceed with the published version or wait with `harness_tools`. The owner
  can disable jobs with `mcp --no-generalize`.
- `harness_code` accepts `probe: true` to read exact Revit API facts such as
  arc radii, face geometry and type layers. The harness checks and compiles
  the code, refuses careful code and requires confirmed rollback. Probes
  need no approval and save no tool. The planner and review monitor receive
  recent probe results from the same session.
- An optional `monitor` model reviews submitted code and careful cards
  under wide grants in direct ask mode with chat approval enabled. A rejection leaves the card for
  personal approval only. An unavailable monitor returns the cause and
  requires agent review. The owner can set `mcp --monitor-budget`.
- `harness_tools` accepts the designer's `task` in any language and reports
  whether the monitor or lexical search selected the tools.
- `harness_code` can extend an installed user tool with `replaces`. The
  monitor can also identify an extension. Passing the structural checks
  and the expected count changes publishes a minor version, archives the
  previous version and ends the previous keep. `harness_status` reports
  recent tool changes and monitor reviews.
- `harness_code` requires English tool and parameter descriptions and
  preserves the designer's task in the saved tool's `source_query`.
- A first derived or careful card can offer a conversation grant in chat
  or the client form. The designer approves the first card personally.
  Later writes remain subject to review and the grant limit.
- `harness_tools` can inspect up to 20 names in order. An exact name returns
  one full parameter table. Word searches rank pack metadata with BM25,
  support Chinese queries and offer `detail: brief` for scanning. When no
  tool matches, `none_fit` and `nearest` help the caller decide what to try next.
- `harness_code` and writing user tools on `harness_call` accept category count
  changes in `expect`. Conversation and project grants for every change
  and autonomy require them, as does every replacement. The card and approval
  prompt show the checks. A mismatch reports the actual changes and leaves
  the write in place without saving the tool or queuing a review.
- Parameterless tools with fixed element IDs or large literal coordinates are
  marked `single_use` for review. They remain available by name and stay out
  of catalogue results and duplicate suggestions.
- Direct MCP ask mode supports approval on any client when the client cannot
  show an approval form or answers it unseen and the harness window is unavailable.
  The agent shows the card in chat and asks the designer to choose from
  `ask_options` in a question tool (on dsh, `ask_user_question`) or plain chat.
  `designer_decision` defaults to `once`. When offered, `conversation` also grants
  every change on this connection, with the usual review and run limits.
  The harness records the redacted reply and executes the card as `designer:mcp-chat`.
  It cannot verify who answered and never infers a grant from the reply text.
  Owners can disable chat grants with `--no-chat-grant` or all chat approval with
  `--no-chat-approval`. `harness_status` reports `client_adapter`, `chat_approval`,
  `chat_grant` and the decision for each chat approval.

### Fixed

- Row functions that may delete, call indirectly or keep running require review for every table.
  A skipped or failed replacement no longer grants approval to the old file.
- Batches that group repeated creators reject careful or excluded sibling writes before preparing a card.
- The in-transaction row limit honors `single_body` for levels, grids, views, materials and element types.
- Repeat replies above 2,000 created IDs report how many elements the harness checked out of the total.
- Each writing user tool in a `harness_call` batch accepts its own `expect`.
  Missing required checks reject the entire batch before execution.
  The card and monitor show each entry's checks and the harness verifies
  them around that entry's dispatch.
- Oversized monitor briefs return `monitor_rejected`. The connection
  remembers rejections across task and snapshot changes. A valid designer
  decision can still run the card. With `--no-chat-approval`, careful
  changes under wide grants use the agent review promised by the form.
- Grant budgets now apply per connection. The monitor never receives
  the client's optional mode notes. `harness_status` uses `autonomy_access`
  for availability and `autonomy_runs` for first runs, renewals and later runs.
- Discard can restore the last kept bytes even after a single-use
  replacement was generalized. A form discard can restore the prior keep.
  A relayed discard leaves the restored tool pending review.
- Probes and background rewrites return `probe_refused` for side effects
  that can survive rollback, including application settings, file writes,
  worksharing and link operations. Checks include pinned helper bodies.
- Background checks use ledger action `generalize_dry_run`. A bridge refusal
  before dispatch reports `dry_run_unavailable`. An unconfirmed rollback
  stops all rewrite jobs, logs a diagnostic and sends a one-time notice
  on the affected connection.
- Rewrite markers refresh while waiting and running. Finished rows show
  zero remaining time. Cancellation prevents further model and Revit calls.
- Written-code parameter declarations now treat empty and whitespace-only
  units as omitted. Non-empty units still go through pack validation.
- MCP tool results and app-server output no longer contain a negative zero
  (`-0.0`), which some clients refuse as not lossless JSON. Ledger and evidence
  files keep the values Revit returned.
- Argument errors for a wrong `harness_call` shape and a wrong `considered`
  type in `harness_code` now say how to fix the call.

## [0.2.0] - 2026-12-11

### Added

- Optional `roles.coder` sends code writing and repairs to a separate model
  when harness-written code is enabled. Planner and coder share the turn
  budget, validation and approval path. Status, usage and trace rows identify
  the configured coder and its calls. Planner, coder and looker requests
  redact configured keys in tool results, facts, briefs and context text.
  Model keys and bridge tokens accept any length. Redaction covers keys of
  eight or more characters. For shorter keys, `doctor` and `harness_status`
  name the variable and explain that its value can appear in output.
  Commands that load models also emit this note on stderr at startup.
  Structured CLI calls also report short environment keys. Short host-supplied
  keys produce one warning per supplied key set. Ordinary model replies and
  Responses failure codes can contain short keys. HTTP error bodies that echo
  a key are suppressed.
- Code cards, approval prompts and review excerpts use C# physical line numbers.
  String binding reports the parameter name when a static local function or
  static lambda cannot capture the argument array. Structured selection binding
  requires explicit opt-in at the engine entry point.
- `mcp --route delegate` sends the designer's request to the harness planner
  first. Planner code defaults on and the planner budget defaults to 300
  seconds. `--no-planner-code` and `--planner-budget` override these choices.
  The caller receives the planner's answer or full review card without
  intermediate read payloads. Both routes use the same approval rules.
  `--route delegate` is experimental, has not been run against real calling
  agents, and relies on instructions alone to prevent unattended takeover of a
  refused change, decline a replaced card or form, and mark derived values.
  `harness_status` reports `route` and `planner_code`. MCP trace rows identify
  the route. `direct` remains the default. Delegate requests and answers
  report `wrote: false` and include the error when the last tool failed.
  Delegate checks the live card's confirmation reason. A blocked card directs
  the caller to decline it. Auto and never return a terminal stop on both a
  model proposal and its dismissal. Client mode returns `client_approves`
  for a model proposal so the client can prompt for the agent's replacement
  structured call. Ask mode without an approval UI ends writes with a report
  to the designer. Only delegate cards retain standing refusals, including
  a designer's decline and a removed tool. A failed client prompt can be
  retried once. Budget held by a running write can be rechecked when it ends.
  Session status accepts the agent review history in its output schema.
  A planning handoff identifies any open
  form and lists up to five other sessions' cards in `pending_cards`, with
  a count of the rest. Only delegate decline can close a form.
  The caller declines a form or card its own call
  replaces. Profile switches take effect once the new turn starts. Caller
  errors give retry instructions. A delegate
  handoff on the final model call keeps its reason and nearby tools. Code cards
  require the caller to read the code and check its scope against the designer's request.
- Legacy MCP form waits retain the client request for up to 30 more minutes.
  A retry collects the answer to the same review, approval-mode choice,
  clarification or write card within that deadline. Dismissed cards and
  expired sessions release the original call to prepare a fresh card.
  Only a foreground confirmation can execute a late-approved write.
  Project grant changes invalidate held mode choices for that project.
  Revocation removes the grant rows even if recording their revisions fails.
  The CLI reports that partial failure. A held mode choice requires a fresh
  answer when the revision history is incomplete or missing from an existing store.
  Single direct built-in reads and read batches skip the mode form.
  Ticket clients retain the existing one-time expiry.
- `--trace` records phase milliseconds for each MCP structured call, including
  batches. Built-in pack loads reuse parsing of identical file contents while
  checking current visibility, defaults and usage on each load.
- MCP `harness_call` accepts 1-20 eligible structured writes on one ordered
  card. One confirmation covers the set. Each dispatched write gets its own
  gate token. Each attempted entry has a ledger row. A failure returns a
  partial result identifying the remaining entries. Each watched write after the first compares
  its project revision with the preceding write's post-write observation.
  Interrupted entries that never start release their reservations and have
  no ledger rows. The approval form shows the write count and fits every
  entry and derived mark within 30,000 characters or asks for fewer writes.
  A grant with too few runs left sends the whole batch to the designer.
  Designer-approved batches use no grant capacity, including the batch that
  grants future runs.
- If only the choices change on an open approval ticket, a decline,
  cancellation or empty answer still stands. A replacement card or changed
  prompt text requires a fresh ticket for every decision, even under a new grant.
  A watched batch retries a missing post-write state once. For a pre-execution
  refusal, `next` points to the failed entry's error in `results`. Only a
  project-check stop advises checking the model and sending the unrun entries
  as a new call.

- Local pack and code writes verify the approved document in the write
  callback. Client-written code cards carry project identity on legacy add-ins.
  Direct reads record the source and age of snapshot document metadata.
  Read batches share one document-state poll until invalidated and identify
  the reused revision in the ledger.
- Full batch evidence copies expire oldest first at 200 files or 50 MB.
  Ledger summaries remain available by evidence ID. Project roots also
  recognize the machine's fully qualified hostname.

- Add-ins advertising `document_changes` can validate cached project facts
  and avoid an extra snapshot on view confirmation. The harness tracks incremental
  changes, updates known levels selectively, and reports the observed changes
  in MCP status and planner context. Ledger document metadata records the
  verification basis. Capability discovery repeats on reconnect.

- On add-ins without a document watcher, independent direct reads can share
  a project snapshot across sessions for five seconds. Inline readers collect
  their live validation samples in the reader's add-in request.
  Read batches accept a descriptive top-level `task` and retain one snapshot
  across entries until a write, failure, reconnect or document switch.
  Pack and code confirmation compare the active document and fingerprint using
  the execution's fresh precondition and ledger probes, even with a matching
  change number. The first write of a batch uses the same comparison. The ledger
  records the comparison as `reread`. Selection-bound cards read membership
  live at binding and confirmation. The selection counter only refreshes
  planner context and picker caches.

- `harness_review_tools` shows one titled multi-select, up to 20 tools with
  every displayed tool selected. The designer can discard any subset, including
  all of them. An expired review or approval-mode ticket returns retry guidance
  instead of automatically opening another form. The write approval form also collects a
  single decision, including any eligible standing grant.
- `harness_call` accepts ordered batches of 1-50 direct built-in reads.
  Preflight rejects ineligible entries before execution. Each admitted read
  returns its own evidence and later entries run even if an earlier one fails.
  Batch replies allow 20,000 JSON characters per entry and 200,000 overall.
  Shortened entries carry `cut: true` and a preview with the original length.
  Their full redacted receipts are saved alongside the bridge ledger under the same evidence ID.
  The geometry tool listing distinguishes one explicit ID from a multi-element
  Revit selection.
- The calling agent may pass values it calculated to `harness_call` and must
  list their parameter names in `derived`. The card and approval prompt show
  `agent:derived`. A per-tool grant prompts the designer for each structured
  write. A conversation or project grant requires agent review for derived
  writes and records `agent:mcp-review`. Auto and client modes refuse derived
  writes before contacting Revit. Only built-in packs qualify for read-only handling.
- Project roots recognize short numeric loopback addresses and the local
  machine name in drive-share paths. Home and drive-depth checks use the local path.

- `revit-harness doctor` reports in one read-only pass the version and path
  of the executable, the model routing and whether its key is present, whether
  the Revit add-in answers, its version and whether it opens views by ID, and
  the next steps. It prints the whole report whatever is missing and never a
  key. The README has a new section, Verify an install, written for agents
  and apps as well as people.
- The `harness_request` tool schema is one flat object. It kept `context`
  under `allOf` with `unevaluatedProperties`; a client that builds its own
  tool declaration from the schema then showed its model only `context`, and
  the model had to guess the name of `message`. A call with wrong arguments
  now names the unknown, missing and mistyped fields and lists the fields the
  tool takes, without echoing a value.
- In ask mode the approval prompt offers a per-tool grant until this server
  restarts. The designer gives the grant in the client's prompt;
  no tool argument and no agent can. The grant auto-executes only cards the harness
  can vouch for: switching the view, or a tool card where every value is the
  tool's declared default or the designer's own selection in Revit. A value
  that occurs in the request text does not qualify, nor does a selection the
  assistant set, a structured call or written code. Tools on the exclusion list are never
  granted. After 20 runs the designer is asked again. `harness_status` lists
  the grants as `session_grants`.
- The same prompt offers a grant for every change until this server
  restarts. That grant also covers values the model chose, structured calls
  and newly written code. The harness checks types, units and Revit choices.
  Ordinary cards run immediately. Careful cards are not run unseen under
  it: tools on the exclusion list, `set_parameter`, `change_type`,
  `change_type_by_name`, `load_family`, `link_cad`, `link_revit_model`, tools
  that are not built in and code that may delete, that calls by name at
  run time or that keeps running after the run come back as
  `agent_review_required` with a `review` object. The calling agent checks
  the card against the designer's request and approves it only with
  `harness_confirm`, giving the `session_id`, the `card_id`,
  `review: "approve"` and a `review_reason`. Without the grant `review`
  changes nothing. The designer is
  asked again after 20 runs that were sent to Revit.
- The ledger tells granted and reviewed runs from prompted ones:
  `designer:mcp-grant`, `designer:mcp-call-grant` and `agent:mcp-review`. The
  result of such a run carries `granted` or `agent_reviewed`, and
  `harness_status` lists the reviewed changes with their reasons as
  `agent_reviewed`.
- Ask mode offers the designer a conversation or remembered project grant in
  the client's form before the first change-capable call reaches the planner.
  A project is the complete set of client-declared file roots.
  `harness_status` reports `grant_scope` and `project_label`.
  `revit-harness grants` lists remembered grants and `--revoke <prefix|all>`
  removes them. Project executions use `designer:mcp-project-grant` or
  `designer:mcp-call-project-grant` and share the existing review and run limits.
- Client forms have a 120-second deadline, configurable with the owner's
  `mcp --form-wait SECONDS` (0 disables it). Unanswered approval forms leave
  setup or the card pending. Expired mode tickets can be replaced on the next call.
  Timeout results for mode, card, question and review forms describe how to
  retry on the negotiated protocol.
- The project form displays full paths and excludes home directories, shallow
  roots and share roots. It offers project approval only with a writable store.
  Project grants expire after 30 days. The grant listing includes client and
  expiry. Store updates preserve a `.bad` backup and recover valid rows.
  Loopback administrative shares use the local drive's identity and eligibility
  checks. Whole-volume mount roots are ineligible. Grant timestamps allow one
  day of clock skew. Writes prune expired grants and revocation matches active
  grants only.
- The stdio diagnostics writer uses its own copy of fd 2 so a full stderr
  pipe on Windows allows the MCP SDK to initialize and the server to exit.
- Written code. When no installed tool fits, the planner's new `write_code`
  function and the new MCP tool `harness_code` propose C#. The harness refuses
  a request that contains a configured key, code past 120 lines or 8,000
  characters, a name that exists, code an installed tool already has and any
  likely duplicate not listed in `considered`,
  validates the tool as a bridge pack, runs the sandbox review and a compile
  check in Revit, and only then shows a code card (the bridge's
  `execute_code` action) with the task, the name, the description, the
  whole code and the line `Written by the model`. A code card never runs in
  the `auto`, `client` or `never` modes or with `run --yes`, and the per-tool
  grant never covers it. Under the designer's grant for every change, code
  that passes every check runs and is reported. After a successful run
  the code is saved as a user tool, usable with `run` at once, and the result
  carries `new_tools`. A failed or declined run saves nothing.
  `write_code: false` on a profile turns the feature off. It needs an add-in
  that compiles code without running it.
- The entry decides who writes that code. `run`, `chat` and `bench` offer the
  planner `write_code`. With the defaults for MCP direct and `app-server`, the planner calls
  `no_tool_fits`, the turn ends after one model request and the result carries
  `no_tool_fits`, `no_tool_reason` and `nearest_tools`, with the advice to
  submit code with `harness_code`. `--planner-code` on either command gives the
  planner `write_code` back.
- In written code only `{name}` of a declared parameter is a placeholder. All
  other braces are plain C# and reach Revit unchanged; the saved template
  respells them so the bridge leaves them alone. `harness_code` states its
  rules in its description and field descriptions, and reports every argument
  problem in one refusal. A parameter without a default is now refused as
  `invalid_args`.
- A planner reply that ends at its output limit ends the turn with
  `planner_output_cut` instead of being sent back to the model as bad
  arguments and asked for again.
- Under MCP direct and `app-server` the planner's model calls of one turn share a
  time budget of 60 seconds (`--planner-budget SECONDS`, `0` for none). At
  the budget the running call is cancelled and the turn returns
  `code: planner_budget` with `planner_budget`, `budget_s`, `nearest_tools`
  and `ran_tools`, and the advice not to send the request again.
- New MCP tool `harness_tools`: the installed tools with their declared
  parameters, whether each writes and whether it is careful, with an optional
  `query` and `limit`. It asks no model and works without one. A row is
  marked `excluded` for an owner-excluded tool and `pending_review` for a new
  tool awaiting the designer's choice.
- Written code that subscribes to any event is recognised by the shape of the
  subscription, not by the event's name, as are `Register...` calls, failures
  processors, timers, continuations and threads: such a card never runs unseen
  under the grant for every change.
- Redaction makes up to three passes over the text as typed or as spelled
  with escapes. A log record that cannot be formatted and a trace file that
  cannot be written no longer fail the call; the trace failure is reported
  once. Both stdio servers write their diagnostics from a background thread and
  drops them when 1000 are waiting, so a client that stops reading stderr does
  not stop the server. `app-server` writes stderr as UTF-8.
- The trace shows how much of a reply was thinking. A `--trace` row has
  `reasoning` (the provider's reasoning token count, null when it reports
  none; `output` is unchanged), `finish` and `cut`. A `--trace-requests` file
  has `reasoning_text`, `reasoning_chars`, `text_chars`, `finish`, `usage` and
  `ended`, and is written for a cut, cancelled or failed call with what had
  arrived. The `usage` event and a turn result's usage totals carry
  `reasoning`.
- At exit both stdio servers wait up to one second for queued diagnostics.
  Interpreter shutdown can finish even when a client leaves the stderr pipe full.
- Reasoning capture counts deltas in linear time. Only request traces retain
  text. They keep up to 400,000 characters, omit unfinished keys at the cut,
  and report the full non-image character count in `reasoning_chars`.
- `nearest_tools` rows now carry each tool's `parameters`. A cut reply and a
  turn at the model-request limit carry fallback tools on MCP direct and
  `app-server`. A refused `harness_call` names `harness_tools`, and the
  `harness_request` description says when not to use it.
- New tools await the designer's review. They are recorded in
  `harness/new_tools.json` under the bridge's data directory, listed by
  `harness_status` as `tools_to_review`, and kept or discarded with the new
  MCP tool `harness_review_tools`: a form in a client that can ask, otherwise
  `keep` and `discard` relayed by the agent. A discarded tool is deleted only
  while it is still the tool that was saved. When a client that shows forms
  fails to show this one, a relayed `keep` is applied and a relayed
  `discard` is not.

- A single-choice form is shown in the MCP client's own form when the client
  can ask: `harness_request` and `harness_answer` prompt for the choice and
  go on to the card in the same call. A form with several choices or free
  text, or a client without prompts, gets the form as a tool result as before.
  The server instructions tell the agent to call `harness_confirm` as soon as
  a card comes back in ask mode, so the designer is not asked twice.
- Approval works with MCP clients on protocol 2026-07-28. That version has no
  server request in the middle of a call, so `harness_confirm` returns
  `input_required` with the approval prompt and the client calls again with
  the designer's answer. Each prompt carries a one-time ticket. Approval
  requires the same session, prompt text and decision schema. Before, the prompt
  could not be sent and every confirmation ended in `client_cannot_ask`.
  Clients on earlier versions are asked with a request during the call, as
  before.
- When a client that advertises an approval prompt then fails it,
  `harness_confirm` reports the client's own error in `confirm.detail` and on
  stderr. Before, it only said `client_cannot_ask`.
- A last resort the owner switches on with `REVIT_HARNESS_WINDOW=1` (Windows
  only, off by default): in `ask` mode, when the client cannot show the
  prompt or answers it without showing it, the server asks in its own window on
  the designer's desktop. The window shows the whole card prompt, up to the
  30,000-character prompt cap, in a scrollable read-only box with Execute once
  and Cancel buttons (Cancel is the default, no keyboard shortcut approves) and
  a 120-second limit. Where the server's Python has no Tk, a message box asks
  for prompts up to 6000 characters.
  Approval belongs in the client; this is for a client that cannot ask.
- The MCP server starts when no model is configured. `harness_status` then
  reports `model_error` and the steps to fix it, `harness_request` and
  `harness_answer` answer `model_not_configured`, and `harness_call` works.
  Before, the server exited at startup, the client saw no tools and an agent
  asked to check the install had nothing to call. `harness_status` also
  reports `version`. The server sends MCP `instructions`: verify with
  `harness_status`, do not read the source or connect to Revit directly, pass
  the designer's words unchanged.
- A views query remembers exposed IDs for the current thread, device scope and
  open document. The fixed dry run returns `DocumentId` using the selection
  read's document hash. A fresh query replaces the previous turn's choices.
  Proposal rechecks the row, picks up a rename, refuses a deletion and asks
  for a fresh query after a document change.
- The harness writes the label of every choice in a question from the Revit
  read. The planner gives option values only; `label` is optional in the `ask`
  tool and a label that no read returned is replaced, not refused. Earlier
  versions refused it, which cost a model request each time the model added
  or translated a word. A value that no read returned is still refused. A
  written label is trimmed, falls back to the value when the Revit name is
  empty, and is cut to 500 characters, so every shown choice can be answered. A
  remembered view ID is shown as `<name> (<type>, <level>, id <n>)`, omitting
  the level when absent. By-ID activation and choice values
  share the browser-safe ceiling of 9,007,199,254,740,991. For larger IDs,
  use a unique name or switch in Revit.
- By-ID cards in both languages show `Activate view: id 321, FloorPlan - L1 - Architectural`,
  with the escaped, bounded name last. Approval binds the document, ID, type
  and exact name. The existing bridge document-stamp read catches a document
  switch before issuing a token and clears the card with `card_changed`.
  Hosts without a code reader rely on the receipt. A different ID fails the
  receipt. A different type at the approved ID reports `view_changed` with
  both types. A rename at the same ID and type reports the new name.
- A session keeps the results of what ran. The planner's data block had only
  a one-line summary of the last execution, for one turn, so a planner asked
  to continue proposed the same read again and the designer was prompted for
  it each time. Every later turn of the session now gets `earlier_executions`:
  up to three card runs and three direct reads, with a fresh result replacing
  an earlier record with the same key. Each includes tool, parameters, success and the result as
  JSON text (at most 6000 characters, cut with a marker that gives the total
  length), or the error text of a failed run; redacted and marked as data
  from the host. `last_execution` is unchanged.
- Within 300 seconds of a successful run, the planner receives the earlier
  result once for the same tool, values, selection and project fingerprint.
  An overlapping or intervening write attempt in any session prevents the
  reminder. An explicit `repeat: true` or second identical call in the same
  turn bypasses the reminder. Direct readers run again and other calls produce
  their usual card. A turn ending after the reminder carries
  `repeated_run: true`, `earlier_result` and advice on requesting the repeat.
  Oversized remembered parameters use the result's redacted 6000-character preview.
- The planner's system text points to earlier results and explicit repeats. Where the
  calling program writes the code, `no_tool_fits` is also to be called when
  the remaining step needs geometry or logic no tool offers.
- The MCP `instructions` are now the complete operating protocol for the
  calling agent (routing, approval, agent review, written code, end of task,
  results), under 2500 characters, so the designer pastes no opening prompt.
  MCP results that need a next step carry it as one line in the new field
  `next`: a card to confirm, a card to review, `no_tool_fits`,
  `planner_budget`, `repeated_run`, `planner_output_cut`, and `new_tools`.
  `revit-harness mcp --print-instructions` prints the instructions and exits.

### Changed

- Written-code defaults and installed-tool calls now accept 4000 JSON
  characters per value and 16000 per call, including each batch entry.
  Large string substitutions can use the existing code argument array for
  the first run. The sandbox also checks the saved pack's inline defaults.
  A long value in a constant context is refused with its parameter name.
  Single cards and batches share a 30,000-character displayed prompt limit
  and a 60,000-character JSON card limit. The card measurement includes source
  evidence and excludes volatile confirmation metadata and ID copies from the
  current Revit selection. Selection cards cover up to 5,000 elements, including
  single reviewed calls to built-in ID-list pickers. Code cards show the digest
  and numbered body before the values. Wrapped code continues with `    | `.
  Continuation lines keep escapes and counted space runs together. When a
  constant pattern needs a shorter value, the refusal names the parameter.
  Tool descriptions publish the data and code limits. Long literal lines
  suggest moving data into parameters or wrapping the line.

- A corrupt or unwritable pending grant marker hides the project choice.
  Revoking all grants repairs a corrupt marker under the writer lock.

- An MCP confirmation refusal suggests another confirmation mode only when
  the server's mode caused it: `never`, `lean_needs_person` in auto and client
  modes, and `auto_budget` in auto mode.

- Requires `revit-bridge==0.15.0`. By-ID activation requires Revit Bridge
  add-in 0.7.0 or later and its `features.activate_view_by_id` capability.
- The optional port method `view_id_supported()` and public helper
  `embed.view_id_supported(client)` use the bridge's connection-scoped
  capability discovery. The planner checks once per eligible turn. Older
  add-ins get name-only choices immediately and unreadable capabilities are
  retried next turn. Ports accepting `view_id` without the method are assumed
  capable. A post-approval `no_view_id` receipt explains the add-in update.
- The planner describes and enforces exactly one argument to
  `open_view(name=None, *, view_id=None)`. Its schema omits `minProperties`
  and `maxProperties`. Name-only ports retain the 0.1.3 unique-exact-name
  guidance, by-name card text and card IDs, and store no view IDs.
- User tool grants require a matching SHA-256 of the current template in
  `harness/kept_tools.json`. The designer's review-form keep and the owner's
  `revit-harness tools --trust NAME` record that digest. A form keep checks
  the digest against the pending review. A changed template stays pending
  and appears with its reason in `not_kept`. The owner can list records with
  `--list`. The `--untrust NAME` result says whether it removed trust. Relayed keeps
  settle pending reviews without granting trust. Missing or unreadable records,
  pending tools and template edits require review. Matching templates still
  pass through the three code guards and name lists. `harness_tools` marks a
  matching record with `kept: true`.
- Lingering-code checks recognize subscriptions split by directives or line
  comments, asynchronous dispatch, progress callbacks, awaiters and task factories.
  `Timer` and `Thread` match whole words with their API capitalization.

### Fixed

- A choice that arrives after its form closed returns the session status
  instead of `no_open_form`.
- Any error while reading the exclusion list, not only a configuration
  error, means no grant applies; the approval prompt is still shown.
- A key written with unicode or hex escapes, as rendered code
  spells a string default, is redacted like the key itself, also when it
  arrives split across streamed pieces.
- A card too long for the harness window is refused as `prompt_too_long`.
  Before, it was reported as `declined` although nothing had been shown.
- A client that answers the approval form itself without showing it, with a
  cancel or a decline within two seconds of the prompt (a later one is the
  designer's own), no longer counts as the
  designer's decline. The harness asks in its own window when the owner
  enabled it, and asks later cards on that connection without the client.
  Without the window, the result is `client_did_not_show`: it says nothing was
  written, names `REVIT_HARNESS_WINDOW=1`, and the card stays pending. Before,
  `harness_code` and `harness_confirm` reported `declined` for such a client.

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
