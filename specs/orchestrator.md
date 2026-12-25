# Spec: Orchestrator (scheduling, settle, status, notifications)

**Builder**: Claude Code · **Status**: Open · Contracts: all (invoker); writer
of per-session status files and `ledger/outcomes.jsonl` (settle step)

## Goal

One static schedule entry per session drives the whole slot: settle → macro
collect/eval → pool build → ticker collect/eval → analysis → execution →
notify. Dynamic behavior lives in data (the pool file), never in scheduler
state — no schedule entries are ever created or deleted by code.

## Scheduling

- Config is the single source of truth: `sessions.cn.slot_time` /
  `sessions.us.slot_time` (default "08:30", market-local). The install script
  **generates** the launchd plists and the wrapper's acceptance window from
  config — nothing is hard-coded twice; changing `slot_time` requires
  re-running the install script, which the script itself prints as a reminder
  (`--print-schedule` shows the effective fire times).
- Generated jobs — **both sessions are treated identically; the host's
  timezone is never assumed** (this machine is America/Chicago, where 08:30
  Asia/Shanghai lands the *previous* local evening):
  - For each session, the install script converts `slot_time` in the
    session's IANA tz (`cn` = Asia/Shanghai, `us` = America/New_York) into
    every distinct host-local fire time across host-DST × market-DST
    combinations (≤ 4 candidates, deduped) and emits one launchd entry per
    candidate.
  - The wrapper runs only when the current time **in the session's timezone**
    is within `slot_time` ± 15 min, else exits 0.
  - **Slot identity is session-local**: the slot's `date` (used for
    filenames, ledger rows, and the trading-day gate) is the current date in the
    session's timezone at fire time — a cn slot firing Sunday 18:30/19:30
    Chicago time IS Monday's Shanghai session.
  - **Targets**: launchd plists on macOS; on a WSL host (2026-10-15 server
    migration) Windows Task Scheduler tasks instead, because WSL only runs
    while something starts it — a Linux-side timer would miss slots after a
    reboot or idle shutdown. Each task runs `conhost.exe --headless wsl.exe
    -d <distro> -u <user> --cd <repo> --exec /bin/sh -c "<job>"` with the
    same wrapper command, a baked PATH holding every installed backend CLI
    (configured ones first; only a missing configured one warns), and
    stdout/stderr appended to `<state_dir>/scheduler.<job>.{out,err}.log`.
    Settings: one instance at a time (`IgnoreNew`), no late catch-up start,
    wake to run, runs while the Windows user is logged on; a slot task's
    time limit is the sum of the configured component timeouts plus 1 h
    (re-install after raising a `TRADINGAGENTS_TIMEOUT_*`). Trigger times are
    host-local, so the Windows timezone must equal the host tz used for the
    enumeration. The installer writes the XML and prints the `schtasks`
    commands; it never registers them itself.
  - **watchdog**: fires hourly; if a session's expected slot has not *started*
    by `slot_time` + 1h on its trading day (per the status file), send one
    notification for that session/day. This catches sleep/wake-coalesced
    launchd fires that land outside the wrapper window — a missed slot is
    never silent.
- Weekdays only (weekday computed in the session's timezone), no us slot on a
  NYSE holiday and no cn slot on a day the mainland and the Hong Kong
  exchanges are both closed (next two sections). The adapter's S8 market-state
  guard stays the last word: it skips every new submission on a closed market
  (D17).
  Previously placed GTC orders resting at the broker are broker behavior, not
  new submissions.
- The user accepted that the cn slot's analysis tail may finish shortly after
  the 09:30 open.

### US market holidays (2026-12-25)

A us slot used to run on every weekday. Thanksgiving 2026-11-26 cost $7.49 for
briefs and decisions nothing could trade, and Christmas ran too. Worse was the
session after: every reader that took "the last weekday" for "the last
session" saw a missing day, so on 11-27 no BUY plan could be valid, no brief
had a price tape and no core run could be skipped.

- `tradingagents/dataflows/market_calendar.py` computes the NYSE's regular
  full-day holidays from the exchange's own rules (no table, no network; 2026
  and 2027 checked against nyse.com, 1986–2100 against pandas' rules). It is
  the only definition; every reader below uses it. Standard library only:
  `pipeline.common.market_calendar()` loads the file by its path, because the
  orchestrator and the web UI never import `tradingagents` (its `__init__`
  loads `.env` into the process and imports langchain).
- `pipeline.common.closed_day(session, day)` says why a session has no slot
  that day: a weekend, or a NYSE holiday for `us`. The slot and `execute`
  wrappers exit 0 on such a day, logging the reason, and the watchdog and the
  web UI's staleness rule expect no slot. Manual `run` and `execute --now`
  keep having no gate.
- Readers of "the last session": the price tape (price-tape.md P1), the plan
  validator (ohlcv-fallback.md), the core-skip and follow-up counts
  (llm-cost.md R6, analysis-runner.md), the daily review (daily-review.md).
- Counts of "the next slots" (`slot_days`): settle's rechecks of an inferred
  verdict (trade-plan-ledger-contract.md).
- Limits made to span a weekend span a holiday weekend too: the age up to
  which an earlier pool is served (pool-data-contract.md "Reading rule"), the
  news feed's window (us-news-feed.md N2) and the daily review's look-back
  (daily-review.md R3).
- Deliberately unchanged: a snapshot of the positions is dated by the broker's
  own calendar and, without it, by weekdays, which errs to `UNKNOWN`
  (analysis-runner.md "Position state"); a macro brief more than 3 days old
  still gets its staleness header.
- Only a US listing follows it (`last_session`: `NVDA`, `BRK-B`). A symbol of
  another exchange in the us session (`SHOP.TO`) keeps the weekday rule: its
  market can trade on a NYSE holiday, so that bar missing is missing data.
- Not known: a **one-off closure** (a day of mourning, a storm) still counts
  as a session. The slot runs, S8 blocks orders, and the readers above miss a
  bar the next day, which they treat as missing data.
- An early close (13:00) is a session.

### Mainland and Hong Kong holidays (2026-12-26)

The cn session covers two exchange groups with holidays of their own and knew
none of them. From 2026-09-25 to 10-19 the ledger got 59 decisions on names
whose exchange was closed that day, and by 12-25 the brief store held 21 such
briefs. A cn slot costs about $0.85, and on the first session after a holiday a
name would get no price tape (0981.HK on 12-28, after Hong Kong's Christmas).

- **Table.** No rule gives these holidays; the exchanges announce them year by
  year. `market_calendar.py` holds the closed weekdays of `.SS`/`.SZ` and of
  `.HK` for 2026 and 2027, copied from the Shanghai exchange's notices of
  2025-12-22 and 2026-12-23 (Shenzhen's calendar has the same days), HKEX's
  circular CT/077/26 (2027) and the Hong Kong government's general holidays
  (2026). `tests/test_market_calendar.py` quotes them, with their addresses, and
  compares every line with the table. Checked against Yahoo's bars from
  2026-01-01 to 12-25: 600519.SS, 688981.SS, 000001.SZ, 0700.HK and 0981.HK have
  a row on every other weekday and none on these.
- **Both closed: no slot.** `closed_day("cn", day)`; in 2027 on 01-01, 02-08,
  02-09, 04-05, 06-09 and 10-01. The watchdog, the web UI, the pool's age and
  every count of slot days follow it, as they do for the us session. The
  post-catalyst follow-up, which gives a name so many slots, also leaves out the
  days the name could not run.
- **One closed: the slot runs for the other's names** (19 more weekdays in
  2027). `pipeline.common.exchange_closed(ticker, day)` names the ones left out:
  the collector writes no brief for them and the runner starts no run, each
  recorded as `exchange-closed` (decision-funnel.md; the core of a session that
  does not analyse it keeps its everyday codes). The digest lists them as
  `所在交易所当天休市`. They stay in the pool, whose scores and streaks go on as on
  any other day. A name asked for by hand (`--tickers`, `--ticker`) is not held
  back, and neither is any name in a manual run on a day without a slot.
- **Last session.** `last_session` follows the table for these symbols: the
  price tape, the core-skip's price move, the plan validator, and the
  completeness check and the stale guard of the daily bars.
- **A year not in the table** keeps the rules from before it: every weekday is
  a session, and the validator exempts these symbols. A holiday then costs a
  slot or a tape, never a trading day. From a week before such a year on, the
  cn slot's summary says `no 2028 holidays recorded for .SS/.SZ/.HK`; RUNBOOK.md
  §8 says where to read them. HKEX publishes a year's days in June, the
  mainland's exchanges in the last ten days of December.
- A half day in Hong Kong is a session. A one-off closure is not known, as for
  the NYSE.
- **Prior art** (specs/README.md rule 6): gerrymanoim/exchange_calendars @
  `eb6e13dbd430` (Apache-2.0) also hard-codes Shanghai's holidays per announced
  year. Design taken: the last known year is explicit. It raises beyond that
  year; a slot must not, so here the old rule applies and the summary says so.
  No code copied, and no dependency: it needs pandas, which the orchestrator
  and the web UI do not load, and a new release every December. Its days for
  2026 are the same; it had none for 2027 yet.

## Deferred us execution (2026-10-20)

Alpaca's default quote feed for this account is IEX, which carries no
quotes before ~09:20 New York. A us slot at 05:30 reaches step 7 around
06:45–07:30, when the newest quote is the prior day's close, so the
adapter's S8 `stale-quote` guard skipped every order (35/35 in 2026-10).
The guard is correct and stays at 15 min; execution moves instead.

- Config `sessions.us.execution_time` (env `TRADINGAGENTS_EXECUTION_TIME_US`,
  `HH:MM` New York, unset by default). Unset ⇒ step 7 runs inline as before.
  Set (the server uses `09:45`) ⇒ **every us slot run except
  `--only execution_adapter` records step 7 as `skipped` with error
  `deferred to the execution task (<time> America/New_York)`**, and a
  separate scheduled job runs `orchestrator execute` at that time.
- `execute` (wrapper): the same ± 15 min window and trading-day gate as `slot`,
  evaluated against `execution_time` in New York; slot date = today in New
  York. It takes the **same slot lock** (`us-<date>.lock`), so it can never
  overlap the slot or itself. Then:
  - The day's us slot must be **finished** (status file `slot.date` = today
    and `slot.finished_at` set) — or left re-opened by a killed `execute`
    (`finished_at` null and `slot.reopened_for_execution: true`; holding the
    lock proves no execute is alive, and the adapter's S4 dedupe makes the
    re-run safe). Otherwise ⇒ no adapter call; one
    notification and one `orchestrator.log` line (`execution_adapter
    skipped`, reason "us slot … not finished"); exit 1. The status file is
    not touched.
  - The lock is held by another process ⇒ classified by the slot record,
    never by step 7: a slot that is finished or marked
    `reopened_for_execution` can only be held by an execute — alive (double
    fire) or killed at any point, since a real kill leaves the lock behind —
    so exit 0 with a warning log naming the lock (`execute --now` exits 1 and
    prints the lock path to remove instead); otherwise the slot itself
    is still running ⇒ notify + log as above, exit 0 (never write the file
    another process owns).
  - Otherwise it re-opens the finished slot (`finished_at` back to null and
    `slot.reopened_for_execution: true` until it re-finishes — the "a
    finished slot never contains `running`" rule keeps holding), runs
    step 7 exactly as the inline path (same argv, timeout, outcome mapping,
    failure notifications), finishes the slot again (dropping the marker),
    and only then sends the execution summary notification. The re-finish **replaces** the slot's existing
    `history` entry (same date + session + `started_at`) instead of
    appending a second one.
  - `execute --now [--date D]` is the manual path: no window/trading-day gate,
    everything else identical.
- The step-7 barrier rule is unchanged in substance: a finished slot has
  already recorded the macro-eval outcome.
- The end-of-slot summary reads `orders deferred to <time>` instead of
  `orders n/a` when step 7 was deferred.
- Watchdog: when `execution_time` is set, a trading day's us slot whose step 7 is
  still the `deferred …` skip — or that is still re-opened for execution,
  i.e. a killed execute, since the adapter's own timeout is 15 min — at
  `execution_time` + 1h notifies once
  (marker `us-<date>.execution.notified`). A slot that never started is
  already covered by the missed-slot alert.
- Install script: with `execution_time` set it also generates a
  `us-execution` job (launchd label `com.tradingagents.pipeline.us-execution`;
  Windows task `pipeline.us-execution`, logs `scheduler.us-execution.*`)
  running `orchestrator execute`, fire times enumerated exactly like a slot's;
  the Windows task's time limit is the adapter timeout plus 1 h.
- **Web UI task (2026-10-22, windows-tasks only)**: with
  `TRADINGAGENTS_WEBUI_PORT` set (1024–65535) the installer also generates
  `pipeline.webui`, running `python -m uvicorn webui.server:app --host
  127.0.0.1 --port <port>` (logs `scheduler.webui.*`): fired daily from
  00:00 and repeated every 10 min, `IgnoreNew` while one runs, no time
  limit, `StartWhenAvailable`. Never bound beyond loopback — remote viewing
  is an SSH tunnel. Unset ⇒ no task; an unusable value (non-integer,
  quoted, out of range) disables only the webui task with a config-load
  warning — like Lark, it never stops a job.
- **Close re-submission moves with it (2026-10-21)**: with `execution_time`
  set, settle's `execution_adapter refresh` (step 0, both sessions — all
  outside US hours) passes `--no-close-resubmit`, so it never spends a
  pre-market `stale-quote` skip row or alert on an expired close. Instead
  `execute` first runs a full `execution_adapter refresh --date <slot date>`
  (status component `execution_refresh`, same 900 s default timeout), which
  re-submits closes with post-open quotes, then step 7. A refresh `failed`
  never blocks step 7 (submit reads live broker state); broker errors,
  rejected/canceled orders or adapter alerts (e.g. `close-unfilled`) map to
  `warn` with the counts; no parseable summary is `warn`. The execution
  summary notification reports the refresh status and closes re-submitted;
  `execute` exits 1 if either step failed or timed out.

## Slot sequence

| # | Step | On failure |
|---|---|---|
| 0 | settle step (see below) | continue |
| 1 | macro collector `--session S` | continue — consumers degrade to newest older brief with warnings |
| 2 | macro evaluator (overlaps 3–4; **join barrier before 5**) | continue — verdict `missing`, flagged |
| 3 | pool builder | builder self-handles nomination failure (carried-forward pool); on hard crash, downstream reads the most recent prior pool file |
| 4 | ticker collectors (fan-out, concurrency-capped) | per-ticker isolation (collector R6) |
| 5 | ticker evaluators — every collected **core** brief + every would-trigger opportunity brief (post-catalyst follow-ups included); `skipped` (`macro-eval-fail`) when this run's step 2 wrote a revision-bound `fail` (below) | continue, `missing` gating |
| 6 | analysis runner (incl. A/B pairs) | per-run isolation (runner R3) |
| 7 | execution adapter `submit` (`us` slot only; deferred to the `execute` job when `execution_time` is set — see above) | per-order isolation (adapter R4) |
| 8 | notifications + final status write | — |

Steps 1 and 3 run in parallel (independent). **Steps 5 and 6 do not start
until the macro evaluator process has terminated** (verdict written, fail,
crash, or timeout — the last two record `missing`; 2026-11-29: the join moved
from before 6 to before 5, which waits only when steps 1–2 outlast steps 3–4);
step 7 additionally requires that the macro eval outcome is recorded in the
status file. A late verdict can therefore never be bypassed by timing.

**Macro-fail short-circuit (2026-11-29, llm-cost R13).** When step 2 ran in
this invocation and today's macro brief carries a revision-bound `fail`
verdict, step 6 runs every job feeds-only and no brief arm executes, so step
5 calls no model — the verdict is read exactly as step 6 reads it (the
brief's raw bytes against `brief_sha256`, the runner's
`get_eval_verdict` rule): the orchestrator runs `evaluator --batch-tickers
--macro-eval-fail`, which records each in-scope brief as `macro-eval-fail`
in the funnel, and the component is `skipped` with the reason and count.
Step 4 still collects (step 6 reads the briefs' catalyst scores and the R6
core-unchanged rule reads today's brief). A run that did not run step 2
(`--only`, `--from-step` 3+) never short-circuits.

## Settle step (0)

Never talks to the broker itself. Sequence:

1. Invoke `execution_adapter refresh` (the sole broker gateway) — order-status
   refresh rows, stale-entry cancels, close re-submissions per the adapter
   spec. A refresh that cannot run or exits non-zero, and (2026-11-29) one
   that exits 0 with `errors` > 0 in its final-line JSON summary or without a
   summary carrying an integer `errors`, degrades settle: the summary has
   `refresh_ok: false` and a `refresh_error` naming the cause (the error
   count), the orchestrator maps it to `warn`, and outcome computation
   proceeds regardless.
2. For decision records aged ≥ 1/5/20 trading days: compute close-to-close
   returns and benchmark returns (yfinance; benchmark per the existing
   `benchmark_map`), run the plan and execution replays per the ledger
   contract (split-scaled), emit/refresh the `outcomes.jsonl` record.
   Trading-day age uses the ticker's own price calendar (a date with a bar ⇒
   it traded), sidestepping holiday tables. Each symbol's bars and splits are
   read once per run, from the earliest start a record still settling needs.

## Status files (`~/.tradingagents/pipeline_status.<session>.json`)

One file per session — concurrent cn/us slots never clobber each other; the
webui reads both.

```json
{
  "slot": {"date": "2026-08-03", "session": "us", "started_at": "...", "finished_at": null},
  "components": {
    "macro_collector": {"status": "ok", "started_at": "…", "finished_at": "…", "duration_s": 412, "error": null},
    "macro_evaluator": {"status": "warn", "started_at": "…", "finished_at": "…", "duration_s": 300, "error": "verdict=fail: 2 flagged claims"},
    "pool_builder": {"status": "failed", "started_at": "…", "finished_at": "…", "duration_s": 88, "error": "one-line reason"}
  },
  "history": []
}
```

- `status` ∈ `ok` | `warn` | `failed` | `timeout` | `skipped`, plus the
  transient `running` for the currently in-flight component only (the
  write-as-you-go status file records a component as `running` with
  `finished_at: null` while its subprocess runs, so a kill mid-slot leaves a
  readable file naming it). A slot whose `finished_at` is set never contains
  `running` — consumers seeing it should render "in progress", not an error.
  An evaluator that completes and writes a `fail` **verdict** is `warn` here
  (the component worked; the content failed) — component `failed` means the
  process crashed or was refused, and gating then treats the verdict as
  `missing`.
- `history` holds the last 20 completed slot objects (same shape as `slot` +
  `components`).
- Atomic rewrite after every component. The webui renders red/green per
  component; a session with no slot started by `slot_time` + 1h on a trading
  day renders red (staleness).

## Notifications

### Repeated analysis errors (2026-12-04)

SNDK's analysis failed five slots in a row (11-30..12-04, no usable market
data after its split) and showed only as a `分析出错` digest line. At the end
of every slot — whatever the runner printed, so a runner that failed or timed
out is judged on the ERROR rows it wrote — the orchestrator reads the
ledger and alerts once per slot
(dedup `("analysis-repeat-errors", (session, date), "alert")`) when a
ticker's scheduled analysis failed in `REPEATED_ERROR_MIN_SLOTS` (2) or
more **analysed slots in a row**, this slot included:

- an analysed slot is a date with at least one non-manual ledger row for
  the ticker in the session, within `REPEATED_ERROR_LOOKBACK_DAYS` (30);
- it failed when the latest attempt of every arm that day is `ERROR` (a
  successful recovery rerun or a working feeds arm breaks the streak);
- the message names up to `REPEATED_ERROR_MAX_NAMED` (5) tickers, longest
  streaks first, each with its streak, first failed date and a fixed cause
  phrase (`no usable market data`, the `error_kinds` words, or `cause not
  reported`) — never the raw error text, which can quote provider responses;
- a failed ledger read logs a warning and sends nothing; the slot outcome
  never changes.


- Desktop notification on: any component `failed`/`timeout`, any
  eval `fail` verdict, a slot whose analysis runs mostly failed (≥ 3
  ERROR rows and at least half the planned runs — its own alert with the
  runner's `error_kinds`, "check the API keys" when keys were refused,
  specs/llm-provider-ladder.md L5; the runner component stays `warn`), a
  ticker whose analysis failed in consecutive analysed slots (see
  "Repeated analysis errors" above), any broker `rejected`/`canceled` surfaced by refresh,
  the watchdog's missed-slot alert, and (always) an end-of-slot summary —
  plans produced, orders submitted/dry-run, pairs run, failures. On macOS
  it is `osascript` `display notification`; under WSL (`WSL_DISTRO_NAME`
  set) it is a Windows toast shown through Windows PowerShell over WSL
  interop. The script is passed `-EncodedCommand`, and the text is inserted
  as XML text nodes. Both are desktop-only: an alert raised while nobody is
  at the machine is seen on return.
- **Lark/Feishu webhook (2026-10-21)**: when `TRADINGAGENTS_LARK_WEBHOOK_URL`
  is set (a custom-bot webhook, `https://` only), every notification is also
  POSTed there as a `text` message (`<title>\n<message>`), independently of
  the desktop channel. With `TRADINGAGENTS_LARK_WEBHOOK_SECRET` (the bot's
  signature-verification secret) the body carries `timestamp` (unix seconds)
  and `sign` = base64(HMAC-SHA256(key=`"<timestamp>\n<secret>"`, msg=empty)).
  10 s per socket operation and a hard 15 s bound on the whole delivery
  (the POST runs on a daemon thread abandoned past it); a non-200 response
  or a body `code`/`StatusCode` other than 0 is a failure. The URL and
  secret are credentials: they live only in `.env`, never in logs, status
  files, the config repr, or failure reasons — a transport exception is
  reported by its type name only, since its text can quote part of the
  token-bearing URL. The URL must be an unquoted `https://` URL with no
  whitespace, `#` comment, quote or control character (a secret: no
  whitespace or control characters); an unusable setting, or a secret
  without a URL, **disables only the Lark channel** with a config-load
  warning — it never stops a job. Unset ⇒ desktop only, as before.
- Per-order details (2026-10-22): the step 7 summary (end-of-slot inline,
  or the `execute` summary) appends one line per order to the **Lark**
  message only — from the adapter summary's `orders` list, e.g.
  `• AMZN BUY 37 @263 stop 249.8 target 278.8 (dry-run)` or
  `• LRCX skipped: no-position`; at most 15 lines, then a count. The desktop
  toast stays one line; no `orders` list ⇒ no detail lines.
- Dedup: at most one notification per (component, slot, reason) across all
  channels; the watchdog fires at most once per session/day.
- A notifier failure (missing `osascript`/PowerShell, non-zero exit, a Lark
  error) degrades that channel to log-only — the other channel is still
  tried, and notifications can never fail a slot.
- Config `notifications_enabled` (default true); false silences every
  channel (log-only).

## Requirements

- **R1**: every component runs as a subprocess with a per-component timeout
  from config. Defaults: macro collector 30 min, ticker fan-out 45 min
  aggregate, macro evaluator 20 min, ticker-evaluator fan-out 60 min aggregate
  (evaluations run concurrently under the same concurrency cap as ticker
  collection — up to ~15 evals must fit), analysis runner 120 min,
  adapter/settle 15 min. Timeouts are per step invocation (the fan-out steps
  get one aggregate budget each); a timeout counts as `timeout` and the slot
  continues per the table.

- **R2**: slot mutual exclusion via an `O_CREAT|O_EXCL` lockfile
  `~/.tradingagents/locks/<session>-<date>.lock` (stale locks older than 12h
  are broken with a warning) — atomic, no status-file TOCTOU. Concurrent
  cn/us overlap is allowed (disjoint data + separate status files).
- **R3**: `--only <component>` and `--from <step>` flags for manual recovery;
  every component stays independently runnable by hand. Recovery notes: rerun
  analyses append new decision rows with incremented `<n>` (ledger contract);
  the adapter's ticker/day dedupe (S4) makes recovery submission-safe.
- **R4**: logs to `~/.tradingagents/orchestrator.log`, one line per component
  per slot (machine-parseable prefix + human tail); size-based rotation (keep
  the last 5 × 10 MB). Logs and status files never contain secrets (adapter
  S7 applies system-wide).

### Runtime concurrency policy (P0)

The analysis runner uses `analysis_job_concurrency`, default 2, overridden by
`TRADINGAGENTS_ANALYSIS_JOB_CONCURRENCY`. Jobs are the concurrency unit; the
arms within each job run sequentially. Ledger writes are immediate and
flock-protected. The parent thread emits completed-job lines, while the final
summary is assembled in planned-job order.

## Non-goals

- No cron/systemd support: launchd (macOS) and Windows Task Scheduler (WSL
  host) are the only generated schedulers.
- No retries beyond each component's own retry logic (manual `--from` covers
  recovery).

## Acceptance criteria

1. Fake-component tests: ordering, 1∥3 parallelism, the evaluator join
   barrier before step 5 (2026-11-29; before step 6 until then), failure
   continuation matrix (each table row), per-component timeouts, lockfile
   exclusivity + stale-lock breaking, `--only`/`--from`, and the macro-fail
   short-circuit: a bound `fail` from this run's step 2 (`--from-step 2`
   included) passes `--macro-eval-fail` to step 5 and records it `skipped`;
   pass/warn, a fail bound to another revision, `--only`, `--from-step` 3+
   and an unreadable verdict evaluate as before. The shortcut reads the
   verdict exactly as step 6 does (the brief's raw bytes hashed).
2. Install script: generated plists cover all host-DST × market-DST
   renderings on an America/Chicago host for BOTH sessions (cn: 18:30 CST /
   19:30 CDT previous local day; us: 07:30 both, differing across the
   mismatched DST-transition weeks); the wrapper accepts `slot_time` ± 15 min
   evaluated in the session's tz and rejects other hours; the slot date and
   trading-day gate resolve in the session's tz (Sunday-evening Chicago fire ⇒
   Monday cn slot; on a NYSE holiday the us slot exits 0 and writes nothing
   while the cn slot runs; the cn slot does so only when the mainland and Hong
   Kong are both closed, and with one of them closed leaves out its names);
   `--print-schedule` matches the generated files;
   double-fire dedupe via the lockfile. The Windows-task target emits UTF-16
   task XML (cn 08:30; us 20:30 and 21:30 on an Asia/Shanghai host; hourly
   watchdog), runs `orchestrator slot`/`watchdog` inside the named distro and
   user from the repo root, rejects unsafe distro/user names and quoted
   paths, and never spawns `schtasks`.
3. Watchdog: a fixture day with no started slot by `slot_time`+1h notifies
   exactly once; a started slot suppresses it, and so does a day without a
   slot (a NYSE holiday for us, one of both exchanges for cn). With
   `execution_time` set, a
   still-deferred step 7 at `execution_time`+1h notifies exactly once.
4. Settle: fixture ledger + prices produce contract-valid outcomes rows;
   plan-replay first-touch and ambiguity cases covered; settle performs zero
   broker calls when the adapter refresh is stubbed out (verified by the fake).
5. Status file survives kill mid-slot (readable, shows the failed component);
   cn and us slots running concurrently leave both files intact.
6. Deferred execution: with `execution_time` set the slot skips step 7 as
   deferred (also via `--from`, never via `--only execution_adapter`);
   `execute` runs only inside its window on trading days, runs step 7 only on a
   finished slot of the same date, re-opens and re-finishes the slot with a
   single history entry, and on an unfinished slot or a held lock never
   calls the adapter or writes the status file; a killed execute is alerted
   by the watchdog and recovered by `execute --now` once its lock is gone.
   `execute` runs a full refresh before submit (whose failure never blocks
   submit) while settle's refresh then skips close re-submission.
   Unset ⇒ unchanged inline
   behavior and no extra scheduler job.
7. Lark webhook (tests/test_lark_notify.py, fully offline — injected POST,
   socket guard on the real-stack cases): the `text` body and the
   signature match the documented HMAC; HTTP 4xx/5xx report `HTTP <code>`
   and a non-zero `code`/`StatusCode` reports `code <n>`; a POST past the
   hard deadline is abandoned; desktop and Lark fail independently and
   dedup spans both; `notifications_enabled=false` sends nothing; the URL
   and secret never appear in logs, `LarkError` texts or reprs (transport
   errors by type only, incl. an `InvalidURL` that quotes the path); an
   unusable Lark env disables only Lark and the watchdog still runs; unset
   ⇒ desktop only. The step 7 per-order lines reach Lark only, capped at
   15 with a remainder count.
