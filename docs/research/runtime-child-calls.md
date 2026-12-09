# What a call in a runtime can dispatch, and what a step that calls anything would need

Research for [#28](https://github.com/karrystare-de/debox/issues/28), on the map
[#14](https://github.com/karrystare-de/debox/issues/14). It builds on the owner's answer to
[#19](https://github.com/karrystare-de/debox/issues/19): a pipeline step may call any operation,
any kit, or another saved pipeline. Sources: the code at `4abbe4c` and the design
(`docs/superpowers/specs/2026-12-08-debox-design.md`, cited as "design").

## Short answer

- A call in a runtime can only do what main planned before it started. It may run planned
  runtime children in its own process, read answers main fetched while planning, and queue
  main-side writes that main applies after the whole call ends. Everything else is
  `NOT_GRANTED`.
- So one ticket can serve a step only if the step's params are known while planning. Its
  inputs must also exist then, and any main-side write it makes must be needed by nothing
  later in the run.
- Runtime operations (`transfer.download`, `db.fetch_all`) mostly fit. Main-side reads fit as
  frozen `ask` answers. A main-side write fits only at the end of the run. Main-only kits
  don't fit at all. Another pipeline is refused today (`PLAN_CYCLE`).
- The smallest changes that allow all four: (A) looser grants in one ticket, (B) main runs
  the pipeline and gives each runtime step its own ticket, or (C) main runs the pipeline in
  segments, one ticket per runtime stretch. Only B and C let a main-side write feed a later
  step. C keeps the most of the owner's decisions.

## What a call in a runtime may dispatch today

Plugin code calls `context.dispatch(...)` the same way in main and in a runtime
(`src/debox/dispatch/handler.py:103-111`). In a runtime, the worker's Dispatcher holds a
`Grants` built from the ticket (`src/debox/dispatch/ticketrun.py:211-228`). It handles each
child call in one of three ways (design 1180-1198):

1. **A planned runtime child** (`planner.child`) runs right there, in the same worker process.
   The worker's specs have no executor (`ticketrun.py:238-241`), so the Dispatcher calls the
   handler in-process instead of handing it on (`src/debox/dispatch/dispatcher.py:550-554`).
   Its own plan ran in main, inside this plan (`src/debox/dispatch/planner.py:325-339`).
   Example: `db.fetch_all(to=...)` plans `dataset.write` (`src/debox/dispatch/files.py:714-722`).
2. **A main-side read answered in the ticket** (`planner.ask`, `planner.profile`). Main ran it
   while planning. In the runtime a stand-in returns the stored report (`ticketrun.py:258-265`).
   Only S0 operations can be asked (`planner.py:296-305`). The answer is JSON only
   (`planner.py:315-323`). A profile's secret comes the same way, through `vault.resolve` and
   `vault.secret` (`planner.py:272-290`).
3. **A main-side write granted as deferred** (`planner.defer`). In the runtime it is recorded
   as an `Effect` and returns `{"deferred": true}` plus any allocated ids at once
   (`ticketrun.py:277-280`). Main applies the effects after the call, in order, each through
   the normal gate as a child of the asking module (`src/debox/dispatch/apply.py:26-102`).
   `tests/unit/dispatch/test_inline.py:365-371` shows the order: the handler finishes first,
   then the writes run.

Matching is exact on (caller module, operation, every param with defaults filled)
(`src/debox/contracts/ticket.py:117-124`, `src/debox/dispatch/grants.py:121-131`). There are
two exceptions. A deferred `storage.write_file` may grant a folder (`path_under`), one write
per file (`grants.py:149-175`). And allocated ids are main's, whatever the runtime passes
(`grants.py:153`). Each deferred grant allows one write (`grants.py:133-147`,
`tests/unit/dispatch/test_grants.py:252-269`). Main checks every effect against the ticket a
second time (`apply.py:88-91`).

## What it can't dispatch

- **An operation that runs in main.** In a runtime every main handler is a stand-in
  (`ticketrun.py:239`, `ticketrun.py:243-256`). It can answer or defer, never run. The
  planner refuses `child` for a main operation (`NOT_A_RUNTIME_OPERATION`, `planner.py:330-336`,
  `tests/unit/dispatch/test_planner.py:278-283`). It refuses `ask` and `defer` for a runtime
  operation (`NOT_A_MAIN_OPERATION`, `planner.py:457-463`). The runtime can't open a catalog
  or reach the tenant's files (`src/debox/core/tenant.py:72-97`,
  `tests/unit/dispatch/test_grants.py:141-153`).
- **A runtime operation in another runtime.** There is no executor inside a runtime, so a
  child always runs in the caller's process and environment (`ticketrun.py:241`,
  `dispatcher.py:550-554`). Every child's features join one install. A pipeline refuses a
  clash at save time with `ENV_CONFLICT` (design 4173-4176).
- **Anything not planned.** An unplanned main read, runtime operation or unknown operation is
  `NOT_GRANTED`, never `UNKNOWN_OPERATION` (`dispatcher.py:574-588`, `dispatcher.py:619-621`,
  `tests/unit/dispatch/test_grants.py:64-73`). The ticket's only top-level call is its own
  runtime operation (`dispatcher.py:567-572`, `test_grants.py:199-208`).
- **A call whose params depend on an earlier result.** The grant holds the params main
  planned. A file name from a listing, a variable's value or an id from a report won't match
  (`grants.py:126`). Only the folder grant and allocated ids are loose.
- **A child whose inputs don't exist yet.** Each child's own plan runs in main, before the
  runtime starts. `files.fetch_*` checks its file is there (`plugins/files/src/debox_files/sources.py:168-189`;
  `path.is_file()` at line 185). `dataset.fetch_*` checks its table is there
  (`plugins/dataset/src/debox_dataset/refs.py:210-214`, `handlers.py:58-62`). So a ticket
  can't read a file or a new table that an earlier step of the same ticket makes.
  `plugins/files/tests/test_temp_read.py:36-40` only works because `planner.stage` copies the
  file while planning.
- **A main-side write's result, during the run.** A deferred write runs after the whole call
  (`apply.py:47-57`). During the run it returns only `{"deferred": true}` and the allocated
  ids. No later step can read what it made: a copied file, a saved query, a new artifact.
- **A main-side read that must see the run's own changes.** Answers are fetched once, while
  planning, and are keyed by the call (`planner.py:321-322`). Asking twice gives the same
  report.
- **A value across the boundary to main.** A deferred write can't carry an in-process value
  (`VALUE_NOT_DEFERRABLE`, `ticketrun.py:268-276`, `apply.py:92-99`). The data must be staged
  in the temp scope and passed as `staged`. An `ask` keeps the report only, never a value
  (`planner.py:318-320`).
- **S2, specifically: nothing refuses it.** `ask` takes S0 only, so S1 and S2 reads can't be
  asked. `defer` has no tier check, so an S2 main-side write can be deferred
  (`planner.py:341-373`). Today the only S2 handler is `runtimes.remove`
  (`src/debox/runtimes/maintenance.py:336`). On an archived tenant, S1 and S2 children and
  deferred writes are refused while planning (`planner.py:442-448`). Hidden and child-only
  operations are reachable too: `CHILD_ONLY` refuses only top-level calls
  (`dispatcher.py:483-484`). So which operations a step may name is the pipeline's own rule,
  not the machinery's (an input for #29).
- **Anything in a dry run that writes.** A dry run plans no deferred write and no write ask
  (`planner.py:306-312`, `planner.py:369-372`; `src/debox/dispatch/calls.py:197`).

One more limit is outside the dispatch code but bounds every option: the ticket travels once,
over stdin, and the worker closes stdin unless the call opens a cursor
(`src/debox/worker/__main__.py:240-248`). The only messages from main after the ticket are a
cursor's batch requests, which carry a size and grant nothing
(`src/debox/contracts/ticket.py:396-411`). The owner chose this one-way ticket over a runtime
that calls back to main (design 870-882).

## What a step would need, by case

`pipeline.run` runs in a runtime with one ticket (design 4123-4155). The cases below assume
that design. The pipeline plugin isn't built yet (Tasks 36-49 are unticked), so its plan is
read from the design.

### A main-only operation (`storage.copy_in`, `vault.*`, `query.save`)

| What the step does | One ticket today | What it would need |
|---|---|---|
| An S0 read with params known when saved (`query.text`, `lookups.get`, `storage.list`) | Works as `ask`. It runs while planning, before any step, also in a dry run. The report is frozen and JSON only. | Nothing. Accept that it can't see the run's own changes. |
| A write nothing later reads (`artifacts.link`, `query.save` as the last step) | Works as `defer`, with exact params. It runs after the run. In a dry run it is skipped by construction. | Nothing, if the step's params are constants. |
| A write a later step reads (`storage.copy_in` of an outside file, then `file(...)` on it; `query.save`, then a source that uses it) | No. The write runs after the run, and the later step's plan can't find the file or query (`sources.py:185`). `planner.stage` covers only "copy an outside file into the temp scope" (`planner.py:401-406`). | Main must run the write between steps (option B or C). |
| A main operation that fronts a runtime one (`query.fetch_all` → `db.fetch_all`, `vault.test` → `<module>.probe`) | No. It can't be a child, and an `ask` would run the whole fetch while planning and drop its value. | The step must be translated into its runtime child, as the `source(saved_query)` step does with `ask query.text` + `child db.fetch_all` (design 4139), or main must run it (B or C). |
| `vault.resolve` / `vault.secret` | Works through `planner.profile` when the step names a profile. | Nothing. |
| `vault.add` / `vault.edit` | Deferrable (S1), but `vault.add` takes the secret as a param (`src/debox/vault/handlers.py:76-80`). | The secret would sit in the saved document, which the rules forbid (design 4010-4011; plan Task 37 refuses `password`, `dsn`, `connection` keys). It needs a "secret by reference" form first (#27, #29). |

### A runtime operation (`transfer.download`)

- **Works as `child` when its params are known while planning.** Its profile is planned and its
  secret goes in the ticket. Its feature joins the pipeline's runtime.
- **Its inputs must exist while planning.** This rules out reading anything an earlier step
  of the same run made (see `sources.py:185`, `refs.py:210-214`).
- **Its files land late.** A download's writes are a folder grant (`path_under`), applied
  after the whole run (`src/debox/dispatch/files.py:745-779`). A later step can't read them from the target
  scope. It must read the copy staged in the call's temp scope, as the shortcuts do (design
  2317). Even then, `files.fetch_*` checks the file while planning, and a download's file is
  not there yet. So the shortcut pattern itself (Task 30) needs a "file made by this call"
  mode in `files.fetch_*` planning.
- **Its params can't come from earlier steps.** Downloading "each file `transfer.list`
  returned", or a name from a variable, won't match the exact grant.
- **Its value is fine.** An Arrow table or a `RecordBatchReader` comes back in-process to the
  calling step, which writes its Parquet (design 4071-4081).

### A kit (`toolkit.<kit>`)

The toolkit plugin isn't built (plan Task 33, unticked). By the design (3800-3829) and Task 33:

- **A runtime kit** (dependencies main lacks) is like any runtime operation: `child`, plus
  the feature `toolkit[<kit>]` in the pipeline's runtime. It is subject to the same clash rule:
  kit extras that can't install together go in `[tool.uv] conflicts`, and `pipeline.save`
  refuses them. Its inputs resolve through `ask storage.path`, so they must exist while
  planning. Its outputs go to the temp scope and move into place by a deferred
  `storage.write_file` with `path_under`, so they too land after the run. To take an
  earlier step's Parquet as input, it would need a "file in this run folder" source, like
  `dataset.write`'s `parquet` param (plan Task 39).
- **A main kit** (dependencies main has) has `runs_in="main"`. In a runtime it is a stand-in
  and can't run. A check kit (S0, no outputs) could be `ask`ed, but only on files that exist
  while planning, and it would run during planning. Yet a kit needs no catalog: it is a pure
  `process(config, params)` (design 3783-3789), and Task 33 gives every kit an extra, even an
  empty one. So the same handler could run in the pipeline's runtime. What's missing is a way
  to route a main kit there: `runs_in` is one fixed value per handler, and `register` refuses
  any other (`INVALID_RUNS_IN`).

### Another pipeline

`pipeline.run` is a runtime operation, so `planner.child("pipeline.run", name="b")` looks
allowed. With the code as it is, it breaks four ways:

- **It is refused.** The cycle check compares operation names (`planner.py:234-243`), so any
  `pipeline.run` inside `pipeline.run` is `PLAN_CYCLE`, even for another pipeline
  (`tests/unit/dispatch/test_planner.py:549-560` tests the name-based check).
- **The plan state is shared.** The child's planner shares the parent's state
  (`planner.py:255-265`). B's `use_runtime("pipeline-b")` replaces A's: the last call wins
  (`planner.py:408-411`). B's features merge into A's install. "Each pipeline's own runtime"
  (design 4157-4183) can't hold for B either way.
- **The run folder is shared.** The child planner gets the same `run_id` (`planner.py:258-263`).
  B's `ask storage.path(pipeline, runs/<run_id>)` is then the same call as A's: one folder for
  both, where generated step ids (`s1`, `s2`) can collide.
- **Its bookkeeping joins A's ticket.** B's `defer pipeline.record_run` and
  `defer artifacts.link` are added to A's ticket and applied after A ends. That part works.

What it would need: a cycle check keyed by the call (pipeline name and revision), a nested run
folder (`runs/<run_id>/<step>/`), and a rule for which runtime B uses. That is either A's
(features merged) or B's own (a separate ticket, which needs main between the two).

## Options: the smallest changes that allow it

Criteria, from the design's rules: one gate, single-use tickets, no secrets in documents or
run history, the owner's "one runtime, one ticket per pipeline" (design 4151-4153), and the
cost to build.

### A. Looser grants in one ticket

`pipeline.run` stays one ticket in one runtime. Its `plan()` plans every step's call up front.
Params that depend on earlier steps are left free and checked by a rule instead of a value.

- **Changes.**
  - A grant may leave named params free, as `path_under` does today, with a rule per param.
    For example, `child(op, free={"path": "in run folder"})`.
  - Child plans get a "made by this run" mode, so `files.fetch_*` and `dataset.fetch_*` skip
    their checks that the input exists.
  - A cycle check keyed by the call.
  - Nested run folders.
- **Keeps.** One ticket, single use. Secrets only in the ticket. One runtime per pipeline. The
  DuckDB sandbox in the runtime.
- **Breaks.** Exact matching (design 1194-1198): every free param is a hole that must be argued
  one by one. A param that changes what the child's own plan asks (a table, a scope, a profile)
  can never be free, because its answers were fetched for the planned value.
- **Still can't.** A main-side write that a later step reads (copy in, then read; save a
  query, then use it). A main-only kit. Writes still land only at the end.

### B. Main runs the pipeline, each runtime step gets its own ticket

`pipeline.run` becomes a main operation that walks the document. The design already does this
in other places: `vault.test` and `query.fetch_all` run in main and dispatch a runtime child,
which "is planned and ticketed exactly like a top-level call" (design 2008-2009;
`src/debox/vault/handlers.py:589-601`, `tests/unit/vault/test_vault_test.py:85-101`). Each
step is a plain child dispatch at the moment it runs. Main-side steps run in main through
their gates. Runtime steps are each planned when they start, with params from earlier
results. Another pipeline is a child dispatch, bounded by `MAX_DEPTH` (8,
`dispatcher.py:82`) and a cycle check keyed by the call.

- **Changes.**
  - `pipeline.run` changes `runs_in` from runtime to main. That reverses an owner decision
    (design 4125-4126).
  - A way to pin a child runtime call to `pipeline-<name>`. Today only the operation's own
    plan calls `use_runtime`, and the executor takes the runtime from the plan
    (`src/debox/runtimes/executor.py:191-195`).
  - The DuckDB and XML steps run in main. Main has pyarrow, duckdb and defusedxml, and the
    direct functions already run there (design 4185-4191).
- **Keeps.** One gate: every step is a dispatch in main. Single-use tickets, one per runtime
  step. Secrets only in tickets. Run history gets one child run per step.
- **Breaks.** "One runtime, one ticket" per pipeline. "Anything the document doesn't name is
  `NOT_GRANTED`" (design 4151-4153) becomes a check in the pipeline's own code, which would
  validate the document's calls before running instead of relying on a ticket. The DuckDB
  work moves into main's process, a notebook kernel included. That touches locality (#31).
- **Costs.** One worker start per runtime step.

### C. Main runs the pipeline in segments

Split the document only where a step needs main mid-run: a main-side write a later step
reads, a main-only operation or kit, a call whose params come from an earlier result, or
another pipeline. Each runtime stretch between those steps is one ticket. It goes to a hidden,
child-only runtime operation (say `pipeline.segment`) in the pipeline's own runtime. Main
runs the steps between segments as plain child dispatches. A pipeline with no such step is a
single segment, which is exactly today's design.

- **Changes.**
  - `pipeline.run` becomes a main operation. It plans the segments and passes each one
    the earlier segments' reports and Parquet references.
  - `pipeline.segment` is the runtime operation that calls `use_runtime("pipeline-<name>")`.
  - The run folder lives across segments: each segment asks `storage.path(..., write=True)`.
  - Each op in the step registry gets a flag that says whether it splits.
  - Another pipeline is dispatched from main between segments, in its own runtime, with a
    cycle check keyed by the call.
- **Keeps.** Exact grants inside each segment. Single-use tickets. One runtime per pipeline.
  DuckDB inside the runtime's sandbox. One ticket for a pure-data pipeline. Secrets only in
  tickets.
- **Breaks.** "One ticket per run" becomes "one ticket per segment". `pipeline.run` moves to
  main, as in B, but the data work stays in the runtime.
- **Costs.** One worker start per segment, not per step.

### Not an option without the owner: a runtime that calls back to main

The worker could ask main for each call mid-run, and main would check each request. That is
approach A in the design, which the owner rejected for the one-way ticket (design 872-879). It
would need a two-way channel. Today the only request is a cursor's batch, which grants nothing
(design 1283-1287).

## For #29 and #30

- Which operations a step may call is a pipeline rule. The machinery refuses neither S2 nor
  hidden operations.
- Nothing in one ticket lets a main-side write feed a later step. If steps like
  "copy in, then read" are wanted, `pipeline.run` must leave the runtime: option B or C.
- A step's results reach later steps only inside the runtime: an in-process value, then its
  Parquet. Reports from main reach a runtime only as answers fetched while planning.
- Nested pipelines are refused today by `PLAN_CYCLE`. They also need their own run folder and
  a runtime rule.
