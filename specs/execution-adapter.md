# Spec: Execution Adapter (Alpaca paper)

**Builder**: Claude Code · **Status**: Open · Contract:
[trade-plan-ledger-contract.md](trade-plan-ledger-contract.md)
(plan reader, sole `orders.jsonl` writer)

## Goal

Turn validated `brief`-arm TradePlans from the `us` session into Alpaca
**paper** orders, with structural guarantees that this code can never touch a
live account. The adapter is the **only broker gateway in the system**: it has
two entrypoints, `submit` (slot step 7) and `refresh` (invoked by the settle
step for order-status refresh and stale-order hygiene). Nothing else — settle
included — constructs a broker client.

## Safety invariants (non-negotiable, tested)

- **S1 — Paper-only, fail-closed**: the endpoint is hard-pinned to
  `https://paper-api.alpaca.markets`; no env/config override exists for it. At
  startup (both entrypoints) the adapter fetches the account and **refuses to
  run** unless `account_number` starts with `PA`. Any violation ⇒ abort before
  any order.
- **S2 — Opt-in**: config `execution_enabled` (env
  `TRADINGAGENTS_EXECUTION_ENABLED`), default **false**. When false, `submit`
  runs dry: it appends the `orders.jsonl` rows it *would* place with
  `"dry_run": true` and submits nothing. (`refresh` is read-mostly and always
  allowed; its cancels are hygiene, see below.)
- **S3 — Kill switch**: the file `~/.tradingagents/EXECUTION_HALT` existing ⇒
  submit behaves as if `execution_enabled=false`. Checked at startup **and
  immediately before every individual submission**, so a mid-slot halt stops
  the remaining queue. Touchable by hand or from the webui.
- **S4 — One entry per ticker per day**: before submitting an entry, the
  adapter must find no prior `submitted` row with `dry_run: false` and
  `order_kind: bracket` for the same `(date, session, ticker)` — the dedupe
  key is the ticker/day, NOT
  `run_id`, so reruns, `--force` slots, and recovery passes cannot double-buy.
  The deterministic `client_order_id` (`<date>-<session>-<ticker>-entry`)
  makes the broker a second line of defense. Crash recovery: an `intent` row
  without a result row ⇒ query the broker by `client_order_id` before
  deciding.
- **S5 — Eligibility**: only records with `session: us`, `arm: brief`,
  `plan_valid: true`, `action: BUY | SELL`, and `trigger: core | catalyst`.
  Manual-trigger records are never auto-executed; a human runs
  `execution_adapter submit --run-id <id> --execute` to execute one
  deliberately. No short opening: a SELL with no long position at the broker
  is logged (`skip`, reason `no-position`) — and close qty never exceeds the
  broker's reported available+held qty. No market orders.
- **S6 — Caps** (config, defaults): per-order notional ≤ 15% of equity (BUY
  only — closes are risk-reducing and exempt); gross exposure after the order
  (positions market value + open entry-order notional) ≤ 100% of equity
  (`max_gross_exposure`, no margin use); open positions + pending entry
  orders ≤ 10; ≤ 10 live submissions per slot. The 15% notional cap is sized
  so the 1% risk budget binds first whenever the stop distance ≥ ~6.7% — the
  cap is a backstop, not the effective sizer.
- **S7 — Secrets**: `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` read from `.env`
  (canonical names win; the alternate names `ALPACA_API_KEY_ID` /
  `ALPACA_API_SECRET_KEY` are accepted as fallbacks); never logged, never
  echoed into ledger or status files.
- **S8 — Market-state guards** (checked before any live submit): the broker
  calendar/clock must say today is a trading session (holiday/weekend ⇒ skip
  all, reason `market-closed`; half-days are fine — DAY orders respect the
  early close); the asset's broker status must be tradable (suspensions ⇒
  skip, `not-tradable`); the latest trade/quote timestamp must be within
  `max_quote_age` (default 15 min; else skip, `stale-quote`). Alpaca exposes
  no authoritative real-time exchange-halt feed — the quote-freshness guard
  is the operational halt proxy (a halted name goes stale within minutes),
  which is why `max_quote_age` must stay small. **Fail-closed**: if any guard
  source (clock, calendar, asset, quote) errors or is unreachable, skip with
  reason `guard-unavailable` — never submit on missing information.
  A quote timestamp later than the broker clock at the time of its check is
  inconsistent guard evidence and also skips with `guard-unavailable`, before
  any submission or SELL protective-order cancellation. Valid quote age is the
  inclusive interval `[0, max_quote_age]`. Apply the same rule to close
  re-submission in `refresh`; a guard rejection does not consume its once-only
  retry. Existing naive timestamps retain their UTC interpretation.
- **S8a — Entry-zone guard** (BUY entries and add-ons, after the S8
  guards and after S9's `maintain` — a held name without `add_intent` is a
  view refresh, never an entry attempt, 2026-11-06): the lower usable side of the live
  quote (ask or bid — the quote feed is one venue, IEX, so a wide quote's
  ask can sit in the zone while the market trades below it) more than 1 %
  below the plan's `entry_zone[0]` skips the order,
  reason `below-entry-zone`. The bracket's limit sits at the zone top, so a
  gap below the zone would otherwise fill at once at the lower price:
  2026-10-30 MU (zone 925–940, stop 850) filled at 893.92 on a gap-down,
  5 % above its stop with the setup it was planned on broken. A quote with
  no usable price (missing, non-positive or non-finite) fails closed
  (`guard-unavailable`). A price above the
  zone is unchanged: the limit rests until a pullback.
- **S8b — Reward/risk gate — retired 2026-11-17** (user decision after the
  re-test it was merged for). It skipped a BUY whose first target paid
  under 1 R (`low-reward-risk`). Its evidence was wrong: the replay counted
  the feeds arm and manual reruns as separate plans. On the 62 closed US
  brief-arm BUY brackets of 2026-08-24..10-30, plans under 1 R averaged
  +0.24 R (n=38) and the others +0.33 R (n=24); the gate would have halved
  the total (+17 R to +7.9 R). Old `low-reward-risk` rows stay as written.
- **S8c — Brief-impact gate** (BUY entries and add-ons, including the
  manual path, right after S8a; user decision 2026-11-17): a BUY whose ticker
  brief — the exact revision the run read, `inputs.ticker_brief` (path under
  the ticker-brief directory, sha256) — ends on a `mixed` Impact skips the
  order, reason `mixed-brief`. Evidence, same replay: mixed-brief BUYs
  averaged −0.53 R (n=21, 24 % won), the others about 0; without them the
  total rose from +17 R to +28 R; held to five sessions, mixed-brief names
  trailed SPY by 2.7 % (n=131) against 0.5 % for neutral (n=66). A run that
  read no ticker brief (none, or one withheld after an eval fail) is not
  judged; a referenced brief that is missing, unreadable or no longer that
  revision fails closed, `brief-unverified`. Analysis is unchanged (a mixed
  name is still analysed — a held one needs its sell signal); a held name
  without `add_intent` stays `maintain`. Re-judged after more mixed-brief
  BUYs accrue.
- **S9 — Portfolio constraints**:
  - A BUY for a held ticker without `add_intent` ⇒ skip (`maintain`) — not an
    error; the plan is a view refresh, not an order.
  - With `add_intent`, an **add-on tranche** is allowed only when ALL hold:
    existing tranches for the ticker < `max_tranches_per_ticker` (default 2)
    — a tranche is a filled entry bracket after the ticker's last filled
    close, unless one of its own bracket legs (ledger contract "Bracket
    legs") is recorded `filled` (2026-11-29: an entry its stop or target
    closed no longer counts toward a later position). The broker sizes the
    legs to the shares the entry holds, so a filled leg sold them all
    whatever a split did to the units; a leg still working after a partial
    fill keeps the tranche counting. The `positions.json` `tranches` field
    uses the same count over the ledger as that refresh left it;
    the new `entry_zone[0]` is above the ticker's last fill price
    (pyramid into strength — `pyramid_up_only`, default true; averaging down
    stays excluded); ≥ `add_spacing_days` (default 3) trading days since the
    last fill, counted as broker-calendar sessions after the fill date up to
    and including the slot date (calendar unavailable ⇒ skip `add-spacing`,
    fail-closed); position market value + new order notional ≤
    `per_ticker_notional_cap` (default 20% of equity). Each violated
    condition skips with its specific reason. Every tranche is its own GTC
    bracket; a SELL close cancels all open orders for the ticker and closes
    the **entire** position, all tranches.
  - Required buying power is checked before submit (insufficient ⇒ skip,
    `buying-power`); total open risk — Σ over open positions and pending
    entries of (entry − stop) × qty — must stay ≤ `max_total_risk` (default
    5% of equity) after the order.

## Order mapping

- **BUY** ⇒ bracket order, **TIF GTC**: limit at `entry_zone[1]` (the worst
  acceptable fill), `qty` from sizing, stop-loss leg at `stop`, take-profit
  leg at `targets[0]`. GTC keeps the protective legs alive for the plan's
  multi-day horizon — a DAY bracket would silently drop the stop at the close
  of entry day.
  - Entry-order lifecycle: `refresh` cancels any **unfilled** entry order older
    than 1 trading day (the next slot's plan decides re-entry), counted in
    broker-calendar sessions; if the calendar is unavailable the count falls
    back to weekdays, which errs toward canceling earlier, never later. Filled
    positions keep their GTC stop/TP legs until a leg fills or a SELL close
    cancels them.
- `qty = floor((equity × sizing.risk_pct/100) / (entry_zone[1] − stop))`,
  reduced to honor the notional cap; qty 0 after caps ⇒ `skip` row, reason.
- **SELL (close)** ⇒ a two-step sequence: (1) cancel **all open orders** for
  the ticker (bracket legs included — otherwise the close is rejected for held
  qty, or a leg plus the close double-sells into a short); (2) submit a DAY
  limit for the full available qty at `entry_zone[0]` when present, else at
  the broker's current bid − 0.2% (marketable limit from a live quote — never
  from a stale close). An unfilled close at day end is re-submitted **once**
  by the next `refresh` as a fresh marketable limit under the next attempt's
  `client_order_id` (`-close-2` — Alpaca rejects reused client ids), then
  escalated to a notification if still unfilled.

## Requirements

- **R1**: `submit` is invoked as a subprocess by the orchestrator and reads
  the slot's `decisions.jsonl` rows itself (no in-process handoff), applies
  S1–S9 in order, and appends one `orders.jsonl` row per attempt/outcome —
  `intent` before each live submit, then `submitted`, or `skip` with a reason.
- **R2**: broker interaction via `alpaca-py` pinned in requirements. The
  broker seam exposes the calendar as both today's session (S8) and the
  session dates in an inclusive date range (S9 spacing, stale-entry age,
  `positions.json` `next_session`).
- **R3**: `refresh` appends `refresh` rows with current broker status/fills
  for every non-terminal order, and for a `filled` order whose ledger row
  carries no fill quantity or price (a submit answered `filled` records none)
  until its fill is recorded (partial fills record `filled_qty` — protective
  legs follow the broker's own bracket qty adjustment; a `rejected`/`canceled`
  status triggers a notification), records a filled entry's bracket legs
  (ledger contract "Bracket legs": a `refresh` row under `<entry id>-stop` /
  `<entry id>-target` whenever a leg's status or fill changes, polled through
  the nested parent order until both legs are recorded terminal; leg rows
  count in `refreshed`; a failed leg read, an entry unknown at the broker or
  one showing no legs count in the summary's `errors` — the execute job's
  refresh and settle's pre-market refresh both map them to `warn`), performs
  the two
  hygiene duties above
  (stale entry cancels, close re-submission), rewrites the `positions.json`
  snapshot from live broker state (ledger contract), and never submits new
  entries. The broker is the source of truth for positions and order states;
  the ledger mirrors it, never the reverse. `refresh --no-close-resubmit`
  skips the close re-submission duty entirely (no rows, no alerts; the
  once-only retry stays unspent; summary `close_resubmit: false`) — settle's
  pre-market refresh uses it when the deferred execute job, which runs a full
  refresh after the open, owns re-submission (orchestrator spec "Deferred us
  execution").
- **R4**: any broker API error on one order logs and continues to the next
  (never aborts the slot); summary line to stdout for the orchestrator.
  The `submit` summary also carries `orders`: one entry per non-`intent`
  row the run wrote (`ticker`, `kind`, `dry_run`, `reason`, `order_kind`,
  `qty`, `limit_price`, `stop_price`, `target_price`, `broker_status`), in
  write order — the orchestrator renders it per order in the Lark summary.
- **R5**: `--dry-run` flag forces S2 behavior regardless of config.

## Non-goals

- Live trading (S1 makes this structural). Options, shorts, crypto. Trailing
  stops, averaging **down**, partial closes, portfolio rebalancing,
  sector/correlation concentration limits (post-v2). Free-form manual orders — the only manual path is
  `submit --run-id <id> --execute` against an existing decision record. CN/HK
  brokers (future futu OpenD adapter).

## Acceptance criteria

1. Tests with a faked broker client: S1 refusal on non-`PA` account (both
   entrypoints), S2/S3 dry-run incl. mid-queue halt, S4 ticker/day dedupe
   across distinct run_ids + intent-row recovery path, S5 filters
   (manual-trigger exclusion, short-block, close-qty clamp), S6 caps counting
   pending entries incl. the gross-exposure ceiling, S8 market-state guards
   (closed day, non-tradable asset, stale quote, guard-unavailable each ⇒ the
   right skip reason), S8a (a quote gapped below the entry zone ⇒
   `below-entry-zone` for entries, add-ons and the manual path; inside or
   above the zone ⇒ submitted; an unusable or non-finite quote ⇒
   `guard-unavailable`; a held name without `add_intent` stays `maintain`), S8c (a BUY on a mixed ticker brief ⇒ `mixed-brief` for entries, add-ons and the manual path; a brief read but unverifiable ⇒ `brief-unverified`; none read ⇒ not judged; a held view refresh stays `maintain`; S8b retired: a 0.66 R plan goes through), S9 add-on rules (maintain skip without add_intent;
   tranche cap, pyramid-up, spacing, and per-ticker notional each
   individually violated ⇒ its specific skip) plus buying-power / total-risk
   skips, sizing math incl. cap reduction and qty-0 skip.
2. Order-mapping tests: GTC bracket construction; refresh cancels a 2-day-old
   unfilled entry but not a filled position's legs; SELL cancels legs before
   closing and re-submits an unfilled close exactly once; refresh records a
   filled entry's legs under the leg ids (an unchanged leg writes no row; an
   entry whose recorded legs are all terminal is not queried again; a failed
   leg read is an error that never stops the pass).
3. A fixture slot of mixed plans produces the exact expected `orders.jsonl`
   (dry-run) with reasons on every skip.
4. Grep-level check: the paper URL literal appears exactly once (the pin) and
   no live-endpoint literal exists in the codebase.
