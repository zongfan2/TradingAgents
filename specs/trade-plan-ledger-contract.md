# Trade Plan & Outcome Ledger Contract (v1)

The shared interface between the analysis runner (writer of decisions + plans),
the execution adapter (sole broker gateway; writer of `orders.jsonl` via its
submit and refresh entrypoints), the settle step (writer of `outcomes.jsonl` —
it never talks to the broker itself), and the webui (read-only renderer).

## Location

- Directory: `~/.tradingagents/ledger/`
  (env override `TRADINGAGENTS_LEDGER_DIR`, config key `ledger_dir`).
- Files: `decisions.jsonl`, `orders.jsonl`, `outcomes.jsonl` — append-only
  jsonl; each line is one record; writers append atomically (single-line
  `O_APPEND` writes). Nothing ever rewrites history: state changes are new
  rows, and "current state" is defined per file below.

## TradePlan schema (embedded in a decision record)

```json
{
  "action": "BUY",                  // BUY | SELL | HOLD
  "conviction": 0.7,                // 0-1
  "add_intent": false,              // BUY on a held ticker: true = deliberate add-on tranche
  "add_rationale": null,            // required non-empty when add_intent — the NEW information justifying the add
  "entry_zone": [280.0, 285.0],     // required for BUY; optional for SELL; absent for HOLD
  "stop": 268.0,
  "targets": [301.0, 315.0],        // 1-2 targets, ascending for BUY (any order for SELL)
  "horizon_days": 10,
  "invalidation": "daily close below the weekly mid-band",
  "sizing": {"risk_pct": 1.0},
  "source_levels": "entry = daily BOLL mid, stop = below daily lower band"
}
```

Semantics: `SELL` closes an existing long only (no short opening — non-goal).
`HOLD` carries no execution fields. A BUY on a ticker with an existing long
position is a **maintain** (no order) unless `add_intent: true` with a
non-empty `add_rationale` — persistence of a bullish view is not new
information; an add-on must cite what changed. `add_intent` plans pass the
same BUY level checks; `add_intent` on a flat ticker is treated as a plain
BUY. In a daily re-analysis loop this is what prevents "still bullish" from
silently compounding into an uncapped position. Plans come from the trader LLM, anchored to
the market analyst's technical levels, then checked by the deterministic
validator. Definitions used by the validator: **entry mid** = midpoint of
`entry_zone`; **last close** = close of the most recent *finished* session on
or before the analysis date, read through the market analyst's OHLCV loader (an
in-progress bar is never a close, and never decides which source is read, so
the source can differ from the one the analyst was served);
**ATR14** = 14-period average true range on the finished daily bars of that
same read. When either cannot be established a BUY plan is invalid: fewer than 15
finished bars exist, a listed bar among those 15 lacks a usable Open, High, Low
or Close, or the newest bar is not the latest finished regular NYSE session's
(a one-off closure fails that last rule as a missing session does). A `.SS`,
`.SZ` or `.HK` symbol must reach its own exchange's latest finished session, by
the announced holidays (2026-12-26); in a year not recorded it is exempt from
the rule, and its newest bar may be up to 10 calendar days old. A symbol of any
other exchange must reach the latest finished weekday (specs/ohlcv-fallback.md
"Plan validator").

- BUY: `stop < entry_zone[0] ≤ entry_zone[1] < min(targets)`; entry mid within
  ±10% of last close; stop distance (entry mid − stop) within
  [0.5 × ATR14, 15% of entry mid]; `0.1 ≤ sizing.risk_pct ≤ 2.0`;
  `1 ≤ horizon_days ≤ 30`.
- SELL: schema + numeric hygiene only. Broker-state checks (position exists,
  sellable qty, open legs) are deliberately NOT here — the validator is
  broker-blind; they are the execution adapter's S5 duties.
- HOLD: trivially valid.
- Numeric hygiene (all actions): every price finite and > 0; `entry_zone[0] ≤
  entry_zone[1]`; targets have no duplicates, and BUY targets are strictly
  ascending (SELL targets are typically written nearest-first, i.e.
  descending, and no consumer reads them); conviction in
  [0, 1]; NaN/Inf anywhere ⇒ invalid.
- Any violation ⇒ `plan_valid: false`: the decision stands as a directional
  opinion, the report is flagged, and the plan is never executable.

## decisions.jsonl record

```json
{
  "run_id": "2026-08-03-us-NVDA-brief-1",
  "pair_id": "2026-08-03-us-NVDA-a1",        // attempt-scoped: both arms of ONE pairing invocation share it; null if unpaired
  "date": "2026-08-03", "session": "us", "ticker": "NVDA",
  "arm": "brief",                            // brief | feeds  (arm bundle)
  "preset": "claude-sub",
  "trigger": "core",                         // core | catalyst | manual
  "catalyst_score": 7.5,                     // null for core runs without a brief
  "macro_eval_verdict": "pass",              // pass | warn | fail | missing
  "ticker_eval_verdict": "pass",
  "inputs": {                                // audit: exactly what this run consumed
    "macro_brief": {"path": "2026-08-03.us.md", "generated_at": "2026-08-03T12:35:00Z", "sha256": "…"},
    "ticker_brief": {"path": "NVDA/2026-08-03.md", "generated_at": "2026-08-03T12:41:00Z", "sha256": "…"},
    "pool": {"path": "us/2026-08-03.json", "generated_at": "2026-08-03T12:31:00Z", "sha256": "…"},
    "config_digest": "…"                     // resolvable, see below
  },
  "decided_at": "2026-08-03T13:02:11Z",      // UTC instant the run completed — anchors outcome returns
  "decision": "BUY",                         // BUY | SELL | HOLD | ERROR
  "plan": { ...TradePlan... },               // null when decision is HOLD-without-plan or ERROR
  "plan_valid": true
  // "position_unknown": true                // only when the run was given position state UNKNOWN; absent = false
}
```

`position_unknown` (optional, 2026-12-17; v1 stays compatible) records that the
run was told the position state `UNKNOWN` (specs/analysis-runner.md "Position
state"). The runner sets it on every such row, whatever the agents answered: a
HOLD held back from a BUY/SELL and a HOLD the agents gave themselves both mean
"no trade could be authorized", not an opinion on the ticker. The field is
written only when true, so a row without it — every older row, and every row
with a known position or none claimed (CN/HK) — reads false and dumps exactly
as before. The row is otherwise an ordinary decision: it is the ticker's latest,
and it counts as the slot's completed run. One reader acts on the field: the
core skip never relies on such a HOLD (specs/llm-cost.md R6).

`inputs` entries are null for whatever the run did not consume (feeds arm ⇒
both briefs null; withheld/absent brief ⇒ null). Combined with the contracts'
archive-on-overwrite rule, every hash resolves to preserved content — a rerun
can never silently rewrite what an earlier decision saw. `config_digest` is
content-addressed: the first time a digest appears, the runner writes the
effective-configuration snapshot (resolved run config + prompt-template file
hashes) to `ledger/config_snapshots/<digest>.json`, so the digest always
resolves to the full configuration that produced the run.

- `run_id` = `<date>-<session>-<ticker>-<arm>-<n>` where `<n>` is 1 + the
  count of existing decision rows with the same `(date, session, ticker, arm)`.
  The count-and-append is performed under an exclusive `flock` on
  `decisions.jsonl` (single host), so concurrent slot and manual runs cannot
  mint duplicate ids.
- `pair_id` = `<date>-<session>-<ticker>-a<k>`, `<k>` = pairing attempt
  number. A rerun re-runs the **whole pair** and mints `a<k+1>` for both arms
  — a pair_id therefore always has exactly two rows, one per arm.
- Decisions record **intent only**; no execution state is stored here — the
  runner finishes before the adapter runs, and rows are never edited. Derived
  states, by joining `orders.jsonl` on `run_id`: **submitted** = a `submitted`
  row with `dry_run: false` (order reached the broker); **filled** = submitted
  plus a later `refresh` row with `broker_status` `filled`/`partially_filled`.
  Aggregates must use *filled*, not *submitted*, wherever fills matter.

## orders.jsonl record (execution adapter only — submit and refresh entrypoints)

```json
{
  "run_id": "2026-08-03-us-NVDA-brief-1",
  "written_at": "2026-08-03T13:05:00Z",
  "session": "us", "ticker": "NVDA",
  "kind": "submitted",          // intent | submitted | skip | cancel | refresh
  "dry_run": false,
  "reason": null,               // required for kind=skip (cap hit, dedupe, halt, short-block, ...)
  "client_order_id": "2026-08-03-us-NVDA-entry",
  "order_kind": "bracket",      // bracket | close ; null for skip/refresh
  "tif": "gtc",
  "qty": 12, "limit_price": 285.0, "stop_price": 268.0, "target_price": 301.0,
  "broker_status": "filled",    // refresh rows: latest broker state
  "filled_avg_price": 283.6, "filled_qty": 12
}
```

- Current state of an order = the row with the greatest `written_at` for its
  `client_order_id` (every row carries `written_at`, so ordering never depends
  on physical line position).
- `client_order_id`: entries use `<date>-<session>-<ticker>-entry` —
  deliberately **excluding** `<n>` and arm, so the broker itself rejects a
  duplicate entry for the same ticker/day and crash recovery can query by a
  deterministic id (entries are never re-submitted; a re-entry is a new date).
  Closes use `<date>-<session>-<ticker>-close-<attempt>` — the broker rejects
  duplicate client ids, so the once-only re-submission is a new attempt
  number. The logical operation (the close of run X) is the set of its
  attempt rows.
- `intent` rows are appended immediately before a live broker submit; a
  recovery pass finding an `intent` without a matching `submitted`/`skip` row
  must query the broker by `client_order_id` before any resubmission.
- **Bracket legs** (2026-11-29): the broker mints an entry's stop-loss and
  take-profit legs, so they have no `intent`/`submitted` row. Once the entry
  shows a fill (`filled_qty` > 0), `refresh` records each leg as a `refresh`
  row under `<entry id>-stop` / `<entry id>-target` (the leg with a
  `stop_price` is the stop), carrying the entry's `run_id`, `session` and
  `ticker`, `order_kind: null`, and the leg's own `qty`, prices, status and
  fill. "Shows a fill" also covers a `filled`/`partially_filled` status whose
  quantity was not recorded. A row is appended only when the leg's status,
  quantity or fill differs from its latest recorded row, and the entry stops
  being polled once both legs are recorded terminal (`filled`, `canceled`,
  `rejected`, `expired`). An entry the broker cannot return, or that shows no
  legs, counts in the refresh summary's `errors` on every pass until it does
  (the execute job's refresh shows it as `warn`; execution adapter R3).
  A leg id appears on `refresh` rows only. Readers that join orders by
  `run_id` must not treat leg rows as the entry: its derived *filled* state
  is unchanged (its legs exist only after it filled), and its fill details
  come from its own id's rows.

## positions.json (execution adapter `refresh` only — atomic snapshot, not append-only)

```json
{
  "as_of": "2026-08-04T12:20:00Z",
  "next_session": "2026-08-05",
  "equity": 99985.65,
  "positions": [
    {"ticker": "NVDA", "qty": 12, "avg_entry": 283.6, "last_fill_at": "2026-08-03T14:32:00Z",
     "market_value": 3520.0, "unrealized_pl": 114.7, "tranches": 1,
     "open_orders": [{"client_order_id": "2026-08-03-us-NVDA-entry", "leg": "stop", "price": 268.0}]}
  ]
}
```

Written (atomic rewrite) by every adapter `refresh` from live broker state.
Readers: **decision context** — the runner states every US ticker's position
as `LONG`, `FLAT` or `UNKNOWN` in the trader and portfolio manager prompts
(specs/analysis-runner.md "Position state"); and **coverage** — the pool builder appends
every held name the core yaml does not list to the session's core layer
(pool-data-contract rule 1, 2026-11-09), using a snapshot not refreshed on the run date with a
warning rather than dropping coverage. The adapter itself never reads it (it
checks live broker state at submit time), and an `as_of` older than 1
trading day means the state is `UNKNOWN` — for a ticker it does not list too:
a stale snapshot proves neither a position nor its absence. An `as_of` whose
New York date is after the slot date (a backfill, a late rerun) is `UNKNOWN`
too: it shows what was held later, not at the slot. So is one from an earlier
New York day with a weekday's regular close between it and the slot day: that
session's fills may be missing (specs/analysis-runner.md "Position state"). A
snapshot without a `positions` list is `UNKNOWN` as well, never `FLAT`.

`next_session` (optional, nullable) is the first US trading session strictly
after `as_of`'s UTC date, from the broker calendar at write time; it must
lie within 14 days after that date (the model rejects anything else — the
longest US closure plus weekends, 9/11, spanned 7). The runner
cannot query the broker (Rule 2), so this field is how it counts trading
days: the snapshot is stale iff `next_session` is earlier than the slot
date. Null or absent (calendar unavailable, or a pre-field snapshot) ⇒ the
runner falls back to counting weekdays, which can only over-report
staleness around a holiday, never under-report it. The field says nothing
about `as_of`'s UTC date itself — for a New York evening snapshot already the
next New York day — nor whether the snapshot's own session had closed; the
runner checks those closes separately (above).

## outcomes.jsonl record (settle step only)

```json
{
  "run_id": "2026-08-03-us-NVDA-brief-1",
  "settled_at": "2026-08-10T12:05:00Z",
  "returns": {"d1": 0.004, "d5": 0.021, "d20": null},          // null until computable
  "benchmark_returns": {"d1": 0.001, "d5": 0.008, "d20": null},
  "plan_replay": {                                             // BUY with plan_valid only; else null
    "entry_hit": true, "stop_hit_first": false,
    "target_hit_first": true, "ambiguous": false, "realized_rr": 0.94
  },
  "execution_replay": {                                        // same rows as plan_replay; optional
    "session_date": "2026-08-03", "entry_filled": true, "below_entry_zone": false,
    "session_unread": false, "session_closed": false, "fill_price": 99.6,
    "stop_hit_first": false, "target_hit_first": true, "ambiguous": false, "realized_rr": 1.04
  },
  "paper": {"realized_pnl": 214.7, "closed": true}             // null when run never executed
}
```

- The settle step emits/refreshes one record per `run_id` as horizons become
  computable; the current record is the one with the greatest `settled_at`.
- `paper` (2026-11-29 rule) is the realized P&L of the run's own entry
  (`<date>-<session>-<ticker>-entry`, once its current state carries a fill —
  any fill opened a position, whatever the order's final status): its fill
  price against the fills that exited it — its own bracket
  legs' fills (`<entry id>-stop` / `-target`, whenever written: the ids tie
  them to this entry) and close fills on the ticker inside the position
  window (at/after the entry's fill row, before the ticker's next filled
  entry), taken in `written_at` order up to the entry's filled quantity. Its
  own legs exiting more shares than it filled means the units changed (a
  split while held): no paper, with a warning.
  `closed: true` once those exits cover the filled quantity. Null when the
  run never executed live (no live `submitted` row) or nothing has exited
  yet. Settle stops re-reading a row whose paper is closed or can never be
  computed again: the run never executed live, holds no entry of its own (a
  SELL's close realizes its BUY run's position), its entry ended unfilled
  (`canceled`, `rejected` or `expired` with no filled quantity), or
  (2026-11-29) its own legs exited more shares than it filled — the units
  changed, and legs only ever add fills, so no paper is computed again (a
  block stored open before stays as it was).
  The entry id carries no `<n>`, so two runs of one ticker and day share it: a
  same-day rerun that closes the first run's position also executed live and
  carries the same `paper` block. It is one trade: the daily review counts it
  once, on the run whose live `submitted` row placed the entry
  (specs/daily-review.md `closed_paper`). The A/B paper column below stays a
  per-row sum.
- **Return anchor (no lookahead, no off-by-one)**: `d0` = the first regular-
  session close **at or after `decided_at`** in the ticker's own price
  calendar (a cn run finishing after the 09:30 open anchors to that same
  day's close, which is still in its future). `returns.dh` =
  close(d0 + h trading days) / close(d0) − 1; benchmark identically on the
  benchmark's calendar.
- `plan_replay` (BUY plans only; SELL/HOLD ⇒ null), on daily OHLC bars
  **strictly after `decided_at`**: `entry_hit` = low ≤ `entry_zone[1]` within
  `horizon_days` of the anchor; then
  first-touch ordering of `stop` vs `targets[0]` on subsequent bars.
  `realized_rr` = (exit − entry) / (entry − stop) with entry = `entry_zone[1]`
  and exit = the first-touched level. Both touched in one bar ⇒
  `ambiguous: true`, excluded from R:R aggregates. It measures the plan, not
  the order: the adapter's order lives one session (2026-11-28: over
  08-10..11-26, 104 of 116 US brief BUY plans entered on this window, 58 on
  the order's), so judge execution rules on `execution_replay`.
- `execution_replay` (added 2026-11-28; absent on older rows until settle
  backfills them — one read per symbol) replays the order the execution
  adapter places: a limit at `entry_zone[1]` for **one session only**,
  never moved to another day (the stale-entry cancel takes it after one
  trading day). For a run decided before its own date's open (147 of the
  150 US BUY plans to 2026-11-28) that session is the run's `date`, when
  the 09:45 submit runs; the adapter's market-day guard places nothing on a
  closed day, so a holiday run (2026-09-07; cn 09-25, 10-01: 18 BUY rows
  to 2026-11-28) is never replayed on the next session — nor is a run
  dated on a day neither series shows, whenever it was decided. A run
  decided after its date's open is replayed on the first session opening
  at/after `decided_at` that either series shows, once the benchmark shows
  one (a failed or stale benchmark read waits) — a counterfactual for a
  same-day submission (inline step 7, a manual `submit --execute`), which a
  daily bar cannot replay. The ticker's bar for the session proves it
  traded. Without it: a stored execution replay is never rewritten (a gap
  in a later read is not news) — except a stored `session_closed`, whose
  session is derived afresh on each recheck (it was inferred from both
  series missing the date: a healed read that shows the date replays a
  post-open run on the next session, and one with only the benchmark back
  turns it into `session_unread`) — and the verdict waits — a missing bar may
  be a vendor hole — until the benchmark (the calendar) has printed 5
  sessions past the order's; then no benchmark bar for it either ⇒
  `session_closed: true` — a closed day, the order placed nothing (so a
  fill rate can leave it out); else ⇒ `session_unread: true` (a suspension,
  a delisting or a vendor hole) — unknown. Both are unfilled with no S8a
  verdict, and final once 3 slot days have passed since written
  with nothing changing — counted in the session's local dates (its weekdays
  without the holidays on which it has no slot: for `us` since 2026-12-25, for
  `cn` since 2026-12-26), so every verdict is re-read on at least two slots: the one-time backfill
  draws it on its first read (every legacy row is weeks old), and a vendor
  hole in that one read gets those slots to heal. Each is logged with the run. An empty
  ticker read (a failed or unparsable fetch) is no evidence: no execution
  replay that run. `session_date` records the session the replay modelled; every later
  recompute keeps it (a `session_closed` one excepted, as above), so no
  later read can move a traded or unread order to another day.
  The first inference is final: a post-open run whose first replayable
  read misses the true next session in both series (one vendor hole across
  both) is pinned to the session after it — an accepted limit (3 of 150 US
  BUY plans are post-open). On the order session's bar: an open more than
  S8a's tolerance (1 %) below `entry_zone[0]` ⇒ `below_entry_zone: true`, unfilled. Else
  open ≤ `entry_zone[1]` ⇒ filled at the open; low ≤ `entry_zone[1]` ⇒
  filled at the limit; else unfilled. The bracket is live from the fill: on
  the fill bar a stop touch is a stop, a target touch is a target after an
  open fill and `ambiguous` after a limit fill (its high may precede the
  fill), both touched is `ambiguous`, and a fill at or below the stop (an
  open within S8a's 1 % but under a stop that close) is a stop exiting at
  the fill (R 0); on later bars an open through a level exits at the open,
  then first touch as in `plan_replay`. `fill_price` is
  on the plan's price scale; `realized_rr` = (exit − fill) /
  (`entry_zone[1]` − stop), the sizing's risk unit, null until a stop or
  target exit. The daily bar stands in for the 09:45 New York quote the
  adapter checks and fills at (2026-11-06 MSFT: open 524.68, filled
  530.26), so a gap day's fill can be off by the first 15 minutes' move.
  Rule filters on top of the order (S5 eval gates, S8c, S9 maintain) are
  the reader's to apply.
- **Price scale** (both replays): plan levels are the decision day's
  prices, so the replays run on split-adjusted, **not dividend-adjusted**
  OHLC (a later dividend lowering past highs and lows flipped a 10-16 MSFT
  target into a stop on a re-settle), and the levels are divided by the
  ratio of every split taking effect at a session open after `decided_at`
  (as the bars' own history lists it); `returns` stay on the dividend-
  adjusted close (a read with a row lacking one computes no returns that
  run — the stored ones stand, never re-based onto the raw close). An
  unreadable split history, or a scaled entry mid more than 12 % off the
  last close before `decided_at` (the plan validator held it within 10 %:
  a split not listed yet — sure to be caught from 5:4 or 4:5 on, a smaller
  ratio only when the mid sits near the close), computes no replay that
  run; a stored one is kept — never a replay on prices of another scale
  (2026-11-20: SNDK's 8:1 split had turned a +1.44 R target into a −1.0 R
  stop). A replay stored unscaled before this rule is corrected by the
  usual merge — a recompute wins when it ranks at least as high — and a
  wrong-scale value whose correct replay ranks lower would stay. The
  population of such rows is fixed (every replay since is split-scaled): a
  dry run of the backfill on the 2026-11-28 ledger found exactly one, SNDK
  10-26, whose correct target-first ranks with its wrong stop-first, so it
  is corrected; no row needs more. A replay never moves backwards. A row
  is final once its returns, plan replay and paper block are, and its
  execution replay is resolved, unfilled or `session_unread`; a null one
  is not computed yet — a row written before the field existed backfills
  it, a failed split read is retried. A BUY row whose replays stay
  unverifiable (splits unreadable, or the scale check failing on every
  run) is never final and is re-read on every run with a warning, as it
  always was for the plan replay; the 2026-11-28 backfill left none (239 of
  239 replayed). The one-time backfill
  recomputes both replays on these bars, so a stored `plan_replay` can
  change where it was computed on another scale; it re-reads the row's
  returns too, which merge as on any settle run (computed values win), so a
  vendor revision since the first settle lands then (a dry run on the
  2026-11-28 ledger: 1 plan replay changed — SNDK's — and 2 cn benchmark d20
  values; the rest float noise).

## A/B aggregate definitions (computed on demand — by the webui/report script — never stored)

Over decision rows joined with outcomes (and orders for execution status),
grouped by `arm` (and optionally `preset`):

- **Pair selection**: for each `(date, session, ticker)`, aggregates use only
  the **latest complete pairing attempt** (greatest `a<k>` with both arms
  present); earlier attempts are excluded everywhere.
- **direction agreement** (paired rows only): share of selected pairs whose
  two arms produced the same `decision`.
- **hit rate @ h** for h ∈ {d1, d5, d20}: share of BUY rows with
  `returns.h > benchmark_returns.h` (SELL rows: `<`; HOLD excluded).
- **excess return @ h**: mean of `returns.h − benchmark_returns.h`, signed
  positive for BUY, negated for SELL.
- **plan quality**: entry-hit rate; mean `realized_rr` over non-ambiguous
  replays; target-first share.
- **execution quality** (2026-11-29) over the same rows' `execution_replay`
  — the order the adapter places (execution replay above), reported beside
  plan quality and never merged into it. A `session_closed` replay (the
  market was closed: the order placed nothing) and a `session_unread` one
  (unknown) are each counted and left out of every rate and R below. Fill
  rate = `entry_filled` share of the remaining replays; S8a blocks = their
  count with `below_entry_zone`; mean and median `realized_rr` over the
  filled, non-ambiguous ones that carry it (R in the sizing's risk unit,
  `entry_zone[1]` − stop), with that count; filled ambiguous replays are
  counted.
- **paper**: realized paper P&L total and mean over *filled* rows carrying a
  `paper` block, with how many of those blocks are `closed` and how many
  still open.
- **eval weighting**: all metrics reported twice — all rows, and excluding
  rows whose consumed brief eval verdict is `fail` (`warn` shown both ways).

Statistical caveats (rendered with the numbers, not buried):

- This is a **conditional comparison**: catalyst-triggered pairs enter the
  sample because the *brief* arm's `catalyst_score` fired, so triggered-pair
  results are conditioned on the brief arm's selection — label them so; only
  core-rotation pairs approximate an unconditional comparison.
- Same-ticker rows across days are not independent samples: aggregates are
  also shown clustered per ticker and stratified per date.
- "≥ 100 pairs" counts **deduplicated `(date, session, ticker)` pairs**
  (one per latest complete attempt, per the pair-selection rule).
- `returns` are close-to-close on the decision date's series (plan and
  execution replays use daily OHLC — the execution replay models the
  adapter's order, not a broker fill); realized paper P&L — the broker's own
  fills — is reported as its own column, never mixed into the close-to-close
  metrics. Benchmarks come from the existing
  `benchmark_map` (SPY for US, ^HSI for .HK, index per suffix otherwise).

## Versioning

v1. Breaking changes bump the version and update every consumer in the same
change set.
