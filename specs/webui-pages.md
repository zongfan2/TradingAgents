# Spec: WebUI Pages (pipeline v2)

**Builder**: Claude Code · **Status**: Open · Contracts: all (read-only
renderer; two write actions listed below). Extends the existing local
`webui/server.py` app.

## Pages / additions

### 1. Status banner (home)

Renders both `pipeline_status.<session>.json` files: per-component red/green
(`ok` green, `warn` amber, `failed`/`timeout` red, `skipped` grey, and the
transient `running` — the in-flight component of a mid-slot read — blue),
last slot date/time per session, and a staleness rule — a session with no slot started
by `slot_time` + 1h on its local trading day (no weekend, no holiday without a
slot: orchestrator.md) renders red. Shows the latest end-of-slot summary line.

The settings, here and on every page below, are at each request those a scheduled
job started then would read: the env the server was started with, then the repo
`.env`, parsed as `orchestrator._load_repo_dotenv` does, whatever the process has
loaded since. The webui task starts uvicorn without that loader: until 2026-12-27
the page showed the 08:30 default for the 05:30 us slot, and would have turned red
three hours late. A value the slots stop on fails the pages with its reason until
the file is corrected.

### 2. Pool view

Renders the latest pool file per session: all four lists (core, opportunity,
watch, removed) with scores, catalyst types, rationale, gate verdicts and the
Bollinger snapshot values. Core entries display their informative score when
present. `carried_forward: true` renders a visible warning badge.

### 3. Briefs view

Lists macro and ticker briefs by date/session with their eval verdicts
(`pass`/`warn`/`fail`/missing); clicking renders the markdown and the eval's
flagged claims.

### 4. A/B aggregates

Computes the metrics **exactly as defined in the ledger contract's "A/B
aggregate definitions" section** (direction agreement, hit rates, excess
return, plan quality, eval weighting) on demand from the three ledger files,
grouped by arm with an optional preset filter, plus a paired-rows-only toggle.
No aggregate is ever persisted. Plan quality (plan replay: the plan's levels
on daily bars), execution quality (execution replay: the order the adapter
places — 实盘口径) and paper P&L (the broker's fills) render as three
separately labeled blocks, never merged (2026-11-29).

### 5. Decisions & orders

Table of decision rows joined with their order state (execution derived per
the ledger contract join rule) and outcomes; filter by date/session/ticker/arm.
The outcome cell labels each part (2026-11-29): the plan replay's result,
the execution replay's (filled at its price with its exit and R; skipped by
S8a; unfilled; market closed; session unread) and the paper block (realized
P&L, closed or open).

**A `HOLD`** is "no order", and the page says what that means for the row
(2026-12-27: the user asked why names that were never bought are held; the
pushes were changed for the same question, research-digest.md): 不买 when nothing
was held, 继续持有 when shares were, 不操作 when that is not known. The code stays
in the tooltip.

- Whether shares were held is read from the order ledger as of `decided_at`: a
  live entry is filled, and neither its stop or target leg nor a later close is.
  The ledger has the legs' fills since 2026-11-30 only, so for an earlier row a
  bought name whose sale it does not show is not known; nor is a row with
  `position_unknown`. Mainland and Hong Kong names are never ordered. Trades made
  by hand on the paper account are not in the ledger.
- Beside it stands what would change the view: the plan's `invalidation`, in the
  Trader's words. A BUY, or a SELL of shares that are or may be held, was
  declined, and its text says when that order would be wrong; the page then says
  买入计划，未采纳 / 卖出计划，未采纳, with the plan's levels here and the recorded
  reason in the funnel.

## Write actions (the only two)

- **Manual analysis trigger**: a button that shells out to the analysis
  runner for a chosen ticker (`trigger: manual`), with the settings above: the
  model comes from the slots' ladder and is paid from their monthly budget
  (llm-cost.md). Until 2026-12-27 it had the server's own env, and so ran on
  DeepSeek unless another page had loaded the `.env` before. The page states that
  manual runs are never auto-executed (adapter S5).
- **Execution halt toggle**: creates/removes `~/.tradingagents/EXECUTION_HALT`
  and shows its current state prominently on every page while halted. It needs
  only the state dir, so it works while another setting is broken: a slot that is
  already running still looks for the file. When the `.env` cannot be read, or its
  state dir cannot be used, the switch fails with the reason: it never reports a halt
  no job would see. After any failure the page reads the state again and says so.
  A state that cannot be read is shown as unknown, with the reason, on every page:
  never as "not halted", nor as what was read before.

The webui never writes briefs, pools, ledger rows, or status files, and never
talks to the broker.

## Requirements

- **R1**: all reads tolerate missing files (pre-first-run state renders as
  "not yet run", never a 500).
- **R2**: aggregate computation is a pure function over ledger rows, unit-
  tested against fixture ledgers with known expected numbers (including the
  eval-weighted and paired-only variants and ambiguous-replay exclusion).
- **R3**: no external network calls; everything renders from local files.
- **R4**: the server binds `127.0.0.1` only — the write actions (manual
  trigger, halt toggle) must not be reachable from the network. Requests
  whose `Host` is not `127.0.0.1`/`localhost` (any port) are rejected with
  400 (2026-10-22: the always-on webui task makes DNS rebinding from a local
  browser a standing risk). Remote viewing is an SSH tunnel to
  `localhost:<port>`, or (2026-10-29, decision-funnel R5) a tailnet name
  added by `TRADINGAGENTS_WEBUI_ALLOWED_HOSTS` behind `tailscale serve`,
  which is **read-only**: write actions require a loopback Host and no
  proxy forwarding header; Funnel traffic is refused.

## Acceptance criteria

1. Fixture status/pool/ledger files render each page; staleness and
   carried-forward badges appear under the right fixtures.
2. Aggregate numbers match hand-computed fixtures for both arms, with and
   without eval weighting and pairing filters — execution quality included
   (`session_closed` / `session_unread` left out of the rates, S8a blocks,
   mean and median R) and the paper block's closed/open counts.
3. Halt toggle round-trips the file and is visible from every page while on, or
   while its state is unknown;
   manual trigger invokes the runner with the right arguments and the slots'
   settings (subprocess faked in tests).
4. A `HOLD` row carries its wording for each state of the ledger (never bought,
   entry open, entry canceled, stopped out, closed, bought before the legs'
   fills were recorded, position unknown) and its condition or declined order; a
   slot time set only in the repo `.env` moves the page's deadline, also after
   the briefs page has loaded that file into the process.
