# Spec: Analysis Runner

**Builder**: Claude Code · **Status**: Open · Contracts:
[trade-plan-ledger-contract.md](trade-plan-ledger-contract.md) (writer),
[pool-data-contract.md](pool-data-contract.md),
[ticker-brief-data-contract.md](ticker-brief-data-contract.md),
[macro-brief-data-contract.md](macro-brief-data-contract.md) (readers)

## Goal

Decide which tickers get a full multi-agent analysis this slot, run them (with
A/B pairing), turn the trader's output into a validated TradePlan, and append
decision records to the ledger. The runner spends the analysis-LLM budget;
everything upstream只是 preparing its inputs.

## Trigger rules

Per session slot, from the day's pool file, without the names whose exchange is
closed that day while another of the session's trades (2026-12-26, funnel code
`exchange-closed`; orchestrator.md "Mainland and Hong Kong holidays"):

- **core**: every member, every slot (holdings risk is never skipped) —
  except the cost cuts of specs/llm-cost.md R6: a session outside
  `TRADINGAGENTS_CORE_ANALYSIS_SESSIONS` runs no core jobs, and with
  `TRADINGAGENTS_CORE_SKIP_UNCHANGED=on` an unchanged recent HOLD with no
  position is skipped. A ticker with shares or open orders is never skipped,
  whichever way its class share is spelled (`BRK.B` = `BRK-B`), and a missing
  or stale positions snapshot, one dated after the slot, one taken before an
  earlier session's close, or one without a `positions` list proves no
  absence: the ticker runs ("Position state" below — the prompts and this skip
  share one check). An explicit empty list does prove it. The HOLD itself must
  be an opinion: one decided on an `UNKNOWN` position never counts as
  unchanged.
- **opportunity**: members whose day's ticker brief has
  `catalyst_score ≥ analysis_trigger_threshold` (default 7.0). Brief absent or
  eval `fail` ⇒ no auto-trigger.
- **post-catalyst follow-up** (2026-12-15, user decision "D"; off until
  `TRADINGAGENTS_POST_CATALYST_SESSIONS` > 0): PANW (2026-11-20), DELL
  (11-27) and AVGO (12-11) fell below the trigger the session after their
  earnings and then moved +29%, +20% and +8.7% unanalysed. An opportunity
  member below the trigger still runs when all hold:
  - the slot day's own brief is served (eval non-`fail`);
  - the ticker had a scheduled `trigger: "catalyst"` ledger row of this
    session within the `POST_CATALYST_LOOKBACK_DAYS` (14) calendar days
    before the slot (the slot followed it for its catalyst; a follow-up's
    own row counts);
  - the latest `catalyst_window` end (a date, or `A..B` read as B) before
    the slot — named by today's brief, or by the brief one of those earlier
    rows served (`inputs.ticker_brief.path`: a brief written after the event
    may name the next event or `none` instead) — is within
    `post_catalyst_sessions` slot days of the slot (the slot day counted; a
    holiday without a slot is not, nor a day the ticker is left out because
    its own exchange is closed, orchestrator.md).

  It is a `catalyst` job (no new ledger trigger value) flagged
  `post-catalyst`, brief arm only — never paired (a macro `fail` slot runs
  it as the feeds arm, like every run) — so its brief-arm decision is
  execution-eligible by the state table. Step 5 evaluates its brief through
  the same predicate (`post_catalyst_due`, macro-brief-evaluator.md "Scope",
  2026-12-18); without that verdict the state table blocks execution. The
  budget guard drops it with the
  other unpaired catalyst runs, lowest score first. Its funnel reason reads
  `post-catalyst follow-up (catalyst_score N)`, and the config snapshot names
  `post_catalyst_sessions` only when it is on (an off setting changes no
  digest). The ledger row carries no flag (no contract change): a follow-up
  is a `catalyst` row whose `catalyst_score` is below the
  `analysis_trigger_threshold` of its config snapshot — an aggregation by
  trigger must split on that to keep threshold catalyst runs apart.
- **manual**: webui/CLI can trigger any ticker anytime (`trigger: "manual"`).
  Manual runs are never auto-executed (adapter S5); executing one requires an
  explicit adapter invocation.

## Eval gating (normative state table)

A verdict counts only when the eval's `brief_sha256` matches the hash of the
brief actually being served (contract revision binding); any mismatch — e.g.
a re-collected brief with a stale predecessor eval — is `missing`.

| macro eval | ticker eval | brief-arm run | feeds shadow (when paired) | auto-execution |
|---|---|---|---|---|
| pass/warn | pass/warn | runs | runs | eligible |
| pass/warn | missing | runs, flagged | runs | blocked unless `execute_on_missing_eval` |
| pass/warn | fail | runs with the ticker brief **withheld** (DATA_UNAVAILABLE) — core coverage never stops, contaminated input does | runs | blocked (skip reason `ticker-eval-fail`) |
| missing | pass/warn | runs, flagged | runs | blocked unless `execute_on_missing_eval` |
| fail | any | replaced by a feeds-arm run, flagged `macro-fail` | that run *is* the feeds arm | blocked — feeds never executes, so macro `fail` ⇒ no auto-execution that slot (deliberate) |

- `execute_on_missing_eval`: config, default **false** — a `missing` verdict
  means the evaluator broke (the orchestrator's join barrier otherwise
  guarantees a verdict), so execution defaults to requiring `pass`/`warn`.
- Catalyst auto-triggering additionally requires the ticker eval to be
  non-`fail` (trigger rules above); the table governs runs that happen anyway
  (core, manual).

## A/B pairing

- Arms are **bundles**: `brief` = macro brief + ticker brief + offline news
  side; `feeds` = upstream fixed feeds + live news APIs. One config axis;
  never mix per-switch (the `macro_source` / `ticker_source` switches exist
  for surgical debugging, but the protocol compares bundles).
- Pairing config `ab_pairing`: `off` | `paired` (default `paired` while the
  A/B campaign runs). Paired = run both arms for: (a) a rotating subset of
  core (`ab_core_pairs_per_slot` = k, default 3 **per session slot**),
  selected statelessly — sort the session's core tickers, take k wrapping
  from offset `(date.toordinal() mod ceil(len(core)/k)) × k` — every core
  ticker is paired within `ceil(len/k)` slots for ANY k/len combination (a
  plain `×k` stride skips tickers whenever len divides the stride), and
  rotation needs no cross-day state file; (b) every catalyst-triggered
  ticker — except a post-catalyst follow-up (trigger rules above), which is
  `brief`-arm only. All other runs are `brief`-arm only. A rerun re-runs the **whole
  pair** and mints the next pairing attempt (`pair_id` `a<k+1>`, ledger
  contract) — single arms are never re-run in isolation.
- Both runs of a pair share `pair_id`, identical preset/config, and execute
  back-to-back. **Only the `brief` arm may reach the execution adapter**; the
  `feeds` arm is always shadow — it never reaches the adapter, so it never
  gains an `orders.jsonl` submitted row.

## TradePlan production

1. The trader prompt (upstream `trader.py`, extended) must output, after its
   free-text reasoning, a fenced JSON block matching the TradePlan schema,
   with levels explicitly anchored to the market analyst's technical report.
   Every US run's prompt carries the ticker's position state (next section);
   for a held ticker it instructs: emit `add_intent` + `add_rationale`
   only on genuinely NEW information — a BUY without `add_intent` is a
   maintain and produces no order.
2. The runner parses the block (one repair-reprompt on parse failure), then
   runs the deterministic validator from the ledger contract. Its price/ATR
   reference is read through the market analyst's own OHLCV loader — same
   cache, same opt-in fallback rules — up to the last finished session, and
   never from a cache file written before that session's bar was final. The
   source is chosen on finished sessions alone, so it can differ from the one
   the analyst was served (ohlcv-fallback.md "Plan validator"). Unusable data
   fails the plan: a
   listed bar without usable prices, or a US series short of the last
   finished session.
3. `plan_valid: false` ⇒ decision recorded as directional opinion; report
   flagged; never executed. HOLD ⇒ trivially valid, no levels.

### Position state (2026-12-17)

MSFT was sold on 2026-11-17. The runner injected a position block only for a
held ticker, so on 11-24 nothing told the agents the position was gone, and
the Portfolio Manager ruled on the 16 shares its memory of earlier decisions
described. Every US run now states one of three states, read from
`positions.json` (ledger contract) and nothing else:

| State | When | Facts given |
|---|---|---|
| `LONG` | a fresh snapshot lists one position in the ticker with qty > 0 | `as_of`, qty, avg entry, unrealized P&L, tranches, protective stops |
| `FLAT` | a fresh snapshot lists no shares of the ticker | `as_of`, qty 0 |
| `UNKNOWN` | no snapshot, an unreadable or invalid one (one without a `positions` list included), one older than 1 trading day, dated after the slot or taken before an earlier session's close (below) — also when it does not list the ticker — or an entry that is not a single long position | the reason, and `as_of` when there is one |

- The Trader and the Portfolio Manager receive the same block, byte for byte,
  followed by their own instructions for the state. Both are told that prior
  decisions, lessons, plans and the debate are suggestions, never fills, and
  that the snapshot wins any conflict.
- `FLAT`: a BUY is a new entry; there is nothing to trim, add to or sell, so
  staying out is HOLD. `UNKNOWN`: no trade can be authorized; the answer is
  HOLD.
- The Portfolio Manager approves the Trader's proposed action (a rating in
  the same direction) or declines it (Hold); it does not substitute an order
  of its own.
- With `TRADINGAGENTS_SKIP_FLAT_HOLD` on, a `FLAT` run whose Trader proposes
  HOLD ends there: no risk debate and no Portfolio Manager, since no order
  could follow (specs/llm-cost.md R16).
- `UNKNOWN` is also enforced, not only asked for: `pipeline.run_one` records
  a BUY/SELL result as `HOLD`, keeps the raw `pm_rating` and the Trader's
  plan, and the run line (and its funnel event) carries the flag
  `position-unknown-hold`.
- Every run given `UNKNOWN` is also marked in the ledger: the runner sets
  `position_unknown` (ledger contract) from the facts it handed the child, not
  from the child's flag, which is set only when a BUY/SELL was held back. A
  HOLD the agents answered themselves on `UNKNOWN` is no opinion either. The
  marked row stays the ticker's latest decision and the slot's completed run,
  but a later slot's core skip never relies on it, nor falls back to an older
  HOLD (specs/llm-cost.md R6).
- "Dated after the slot" compares `as_of`'s New York date with the slot date,
  so a same-day evening rerun (already the next day in UTC) keeps its
  snapshot, while a backfill of an earlier day can neither trade on today's
  position nor read its absence as `FLAT`. This is the runner's rule only:
  the shared staleness rule and the pool builder's coverage are unchanged.
- "Taken before an earlier session's close" (runner only, too): a snapshot
  from an earlier New York day than the slot's counts only if no weekday's
  regular close (16:00 New York) falls between it and the slot day. One taken
  Thursday 06:00 misses every Thursday fill, so it is `UNKNOWN` for Friday,
  although the 1-trading-day rule accepts it; one taken after Friday's close
  serves Monday. A snapshot of the slot's own New York day is used as it is.
  - `next_session` excuses the weekdays strictly between `as_of`'s UTC date
    and itself (holidays), and no other. It never excuses the snapshot's own
    New York day, nor the UTC date of an evening snapshot, which is already
    the next New York day: 2026-12-17T00:30Z (Wednesday 19:30 New York,
    `next_session` 12-18) serves the 12-17 slot, but not 12-18 when the 12-17
    refresh was missed.
  - It errs to `UNKNOWN`: an early close is taken for a 16:00 one, and a
    holiday the calendar cannot vouch for is taken for a session.
  - It speaks for earlier regular closes only. Fills on the slot day, or
    after hours since the snapshot, can still be missing; the adapter's live
    checks at submit time cover them.
- Class shares match across spellings (broker `BRK.B`, pipeline `BRK-B`): a
  spelling difference must never read as `FLAT`.
- CN/HK tickers get no block — the snapshot covers the US broker account
  only. Without the runner's config keys both agents' prompts are
  byte-identical to upstream's.
- The instruction texts are part of the config digest. The adapter's own
  live-broker checks at submit time are unchanged and still decide.

### PM rating projection into execution intent

The graph returns the PM's canonical five-tier rating. Before legacy signal
fallback, project recognized ratings (case-insensitive, with outer whitespace trimmed)
as follows: Buy / Overweight ⇒ `BUY`; Hold / Underweight ⇒ `HOLD`; Sell ⇒ `SELL`.
Enum inputs use their string value. Underweight remains a cautious/partial-trim
research view in the saved PM report: its `HOLD` execution projection means
**no automated order expressible by v2**, not a neutral investment opinion.
The adapter supports full-position closes only; never turn Underweight into
an unintended full liquidation or fall back to a Trader BUY.

Preserve the Trader TradePlan unchanged. Normalized `HOLD` is ineligible;
BUY/SELL still require agreement with the Trader plan and all adapter gates.
With position state `UNKNOWN` (above) BUY and SELL also project to `HOLD`.
For unrecognized legacy signals only, retain the existing earliest
BUY/SELL/HOLD token, then plan-action, then HOLD fallback. This does not rewrite
historical ledger records or add partial-close execution support.

## Ledger writes

One `decisions.jsonl` record per run, per the contract, written immediately
after the run completes (crash between runs loses at most the in-flight run).
`run_id` = `<date>-<session>-<ticker>-<arm>-<n>`, with `<n>` assigned per the
ledger contract (1 + count of existing rows for the same date/session/ticker/
arm — reruns and manual runs increment it, assigned under the contract's
`flock` rule). The runner also records `decided_at` (UTC run-completion
instant — the outcome-return anchor). Execution state is never written
here; it is derived by joining `orders.jsonl` (contract rule). The runner
computes the record's `inputs` block itself — sha256 of the exact brief/pool
files it served to the agents plus the config digest — at consumption time,
so the hashes describe what the run actually saw, not what is on disk later.

## Requirements

- **Runtime concurrency policy (P0)**: `analysis_job_concurrency` defaults to
  2 and is overridden by `TRADINGAGENTS_ANALYSIS_JOB_CONCURRENCY`. A job is
  one ticker's complete execution; its `brief` and `feeds` arms remain
  sequential inside that job. Separate ticker jobs may run concurrently up to
  the configured limit. Every ledger row is written immediately through the
  existing flock-protected append. Child completion is reported by the
  parent thread, and the final summary is assembled in planned-job order.
- **Memory-log writes (2026-11-29)**: concurrent ticker jobs of one arm
  share that arm's `TradingMemoryLog` (`tradingagents/agents/utils/memory.py`,
  an upstream file this spec changes). Its three write paths —
  `store_decision` (idempotency check and append), `update_with_outcome` and
  `batch_update_with_outcomes` (read, rewrite, atomic replace) — each hold an
  exclusive `flock` on the sidecar `<log>.lock` for the whole operation, so a
  replace can never drop an entry appended after its read, nor two jobs
  append the same pending entry. A sidecar, because the replace swaps the
  log's inode. Reads (`load_entries`, `get_past_context` — the prompt
  injection) take no lock and are unchanged: the replace is atomic and an
  append is one small write. A host without `fcntl` writes unlocked, as before.
- **R1**: runs execute through the existing `TradingAgentsGraph` propagation
  (same code path as `compare/run.py`) with per-arm env/config injection;
  results/memory isolation per arm follows the compare-harness pattern so
  reflection memories never leak across arms.
- **R2**: budget guard: config `max_runs_per_slot` (default 30 — the default
  worst case is 10 core + 3 core-pair shadows + 5 triggered × 2 arms = 23,
  with headroom); when exceeded, drop in order: unpaired triggered runs
  (lowest catalyst_score first), then whole pairs (both arms together — never
  orphan one arm), and never core solo runs. Log every drop (no silent
  truncation).
- **R3**: a failed run (LLM error after retries) records a
  `decision: "ERROR"` ledger row and continues; the slot never aborts on one
  ticker.
- **R4**: emits a one-line JSON summary per run to stdout for the orchestrator
  (status + notification assembly). Runs whose LLM responses stopped at the
  output ceiling are counted there (`truncated_runs`, `truncated_outputs`;
  specs/llm-cost.md R15) and make the component `warn`.
- **R5**: CN/HK sessions produce plans too (for the ledger/plan-replay), but
  the execution adapter is never invoked for `session: cn` (Alpaca is
  US-only; CN/HK execution is a future adapter).

## Non-goals

- No portfolio-level optimization (per-ticker decisions only, v2).
- No intraday re-runs; no execution logic (adapter's spec).

## Acceptance criteria

1. Offline tests with a faked graph: trigger selection (core-all,
   threshold, eval-gated, manual), rotation fairness of core pairs, budget
   guard drop order, run_id/pair_id formats.
2. TradePlan parse→validate: fixture LLM outputs covering valid BUY, zone
   inversion, stop too tight/wide, entry too far from close, HOLD, parse
   failure + repair path.
3. Ledger rows validate against the contract schema; arm isolation of
   memory/results dirs verified.
4. Position state: fresh held ⇒ `LONG`, fresh unlisted ⇒ `FLAT`; stale,
   dated after the slot or taken before an earlier session's close (held or
   not), absent, invalid ⇒ `UNKNOWN`; the Trader and Portfolio Manager
   prompts carry the same facts; an `UNKNOWN` run never yields BUY/SELL;
   prompts without the runner's config keys are unchanged.
5. Core skip-unchanged: an explicit empty `positions` list allows the skip, an
   absent one does not, nor does any snapshot whose state is `UNKNOWN` by
   its date; shares or open orders under either class-share spelling run the
   ticker. After a slot with an `UNKNOWN` position its HOLD, held back or the
   agents' own, runs the ticker in the next slot even with a valid empty
   snapshot, a quiet brief and no price move; a HOLD on a known position there
   is skipped.
