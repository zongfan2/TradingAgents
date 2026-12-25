# Spec: Daily post-close review and data archive

**Builder**: Claude Code · **Status**: Implemented (2026-11-07)

## Why

User decision 2026-11-07: after every close, review the day's operations,
judge whether the strategy needs optimising, send the result to Lark, and
keep all the related data, categorised and by date, under
`/mnt/d/massive/stock` (files chosen over Postgres: none runs on the server).
The 11-06 retrospective found real gaps only by putting each day's research,
decisions and orders next to the market's actual moves (MU bought on a
gap-down, three slots of 401 errors, core names skipped before a −17% day);
this makes that a daily habit instead of an ad-hoc one.

## Design

### R1 — Archive (deterministic)

`pipeline.daily_review.archive_day(config, day)` copies or extracts, for the
US trading date `day`, into `<root>/<category>/<day>/…` (root: env
`TRADINGAGENTS_ARCHIVE_DIR`, default `/mnt/d/massive/stock`):

| category | content |
|---|---|
| `macro_briefs` | `<session>.md` + `<session>.eval.json` (cn, us) |
| `ticker_briefs` | `<TICKER>.md` + `<TICKER>.eval.json` |
| `funnel` | `<session>.json` (the slot's decision-funnel snapshot) |
| `decisions` | `decisions.jsonl` — the ledger rows dated `day` |
| `orders` | `orders.jsonl` — the ledger order rows whose client order id is dated `day` |
| `digests` | `<session>.txt` — the research digest as sent (research_digest writes `state_dir/research_digest/<session>/<date>.txt` when it queues one) |
| `prices` | `closes.csv` — date, ticker, close, change % for the day's names and benchmarks (a change across a missing close, or a missing bar — the name's previous bar is not the benchmark's previous session —, is empty, never a two-session move); `quote_filled.json` — the names whose archived close came from the live quote (R2): written by every archive run, from its own fills or the review's (only when handed over with its prices — a retry reads its own), a damaged marker read as empty, and kept until a later archive refreshes that row from a listed close |
| `llm_usage` | `cli.jsonl` (the CLI usage log the writer uses, rows whose New York date is `day`), `analysis.jsonl` |
| `broker` | `account.json`, `positions.json`, `fills.json` — read-only Alpaca snapshot (only when archived on the day itself) |
| `reviews` | `review.md`, `review.json` (R2) |
| `influencers` | `<source>.jsonl` — the shadow influencer-call store ([influencer-signals.md](influencer-signals.md) R4; only when archived on the day itself) |

Every write is atomic and idempotent: re-archiving a day rewrites the same
content. A missing or unreadable input is skipped and counted
(`<category>:missing`) and **never replaces an archived file with an empty
one** (a missing or unreadable ledger or usage log, an empty or row-less
read of one — a truncated ledger —, an empty source file, a failed price
fetch, a date older than the data window); `closes.csv` is
merged — a partial refetch refreshes rows, never drops one. A root that
cannot be written (a missing drive) leaves the day without a done mark, so
the stuck retry archives it later (the message, already queued, is not
resent): the review as queued (facts, review, text) is kept in
`state_dir/daily_review/<date>.queued.json` before the send, and a retry
re-queues and archives that same text — no second model call. The review archives after its model call, so the day's
`daily_review` usage row is included, and reuses the facts' closes.
`python -m pipeline.daily_review archive --since D [--until D]` backfills.

### R2 — Review

`pipeline.daily_review.build_facts(config, day)` assembles only structured
facts (no brief prose — that is web-derived text and stays out of the
prompt):

- a day's close Yahoo has not listed yet (a NaN close, or no row — 510300.SS
  and ^HSI on 2026-11-10) is filled from Yahoo's chart quote
  (`regularMarketPrice`, its `regularMarketTime`, `previousClose`) for the
  benchmarks and the day's names only, read after that market's close
  (Shanghai 16:00, Hong Kong 17:00 — Yahoo's Asian quotes are delayed —,
  New York 16:30 local), only when the
  quote's own trade time is on the day at or after the regular close less
  10 minutes (a holiday, a suspension or an intraday price never passes),
  its previous close equals the series' last close before the day within
  0.2 % (no missed session), and no later bar exists; a listed close is
  never replaced. A shortened session (a US early close, a Hong Kong
  half-day) closes before that time, so its late close is not filled — the
  move stays null, never a wrong one;
- `core_analysed` per market: a market whose core is not analysed by
  configuration (llm-cost R6; cn today) lists its core names
  `core-session-off`, and the prompt tells the model this is by design, not
  a fault to report;
- `no_slot` (2026-12-26, in the cn block only when it applies): why cn had no
  slot that day — the mainland's and Hong Kong's exchanges were both closed
  (orchestrator.md "Mainland and Hong Kong holidays") — so the model does not
  report the missing macro brief and names. With one of them closed, the rules
  in force explain its names' code `exchange-closed`;
- per us/cn name of the day: brief impact word, catalyst score, eval verdict,
  trigger code, decision and PM rating, execute outcome, the day's close
  change and excess vs the benchmark (SPY / 510300.SS — the CSI 300 ETF: Yahoo serves the 000300.SS index
  as a single latest bar — / 2800.HK — the Tracker Fund, the HSI ETF: Yahoo
  lists ^HSI two sessions late at review time and its quote's previous close
  lags a session, so a missing ^HSI close could never be filled safely);
  the review reads split-adjusted history (returns stay right across a
  split, SNDK's 8:1 on 2026-11-20; the analysis price tape shows only the
  closes from the newest split on);
- names without a decision that moved ≥ 5 % that day (missed moves);
- the macro brief's six Impact words and eval verdict;
- account equity change, fills, open positions (us); each fill names the
  order it came from (`order_kind`: entry, close, stop, target, other, or
  unknown when the order cannot be read — the trade notifications' own
  classification), so a stop or target fill reads as planned (2026-11-17
  called the MSFT stop-out unplanned);
- analysis errors by kind, entry-zone skips, other execute skips;
- every funnel entry of the session, a brief-less one too (a failed
  collection, a watch name), with its layer and collect code;
- analysis errors by kind (`llm_usage.error_kind`), with ERROR decisions
  that left no usage row (a run refused before any call, such as a 401)
  counted as `unrecorded`, and the day's fills;
- `ohlcv_fallback` (2026-12-15, only when the day has any): the slot's OHLCV
  fallback outcomes from the event log that the analysis children and, since
  2026-12-25, the pool's technical gate and the price tape write
  (`TRADINGAGENTS_OHLCV_FALLBACK_LOG`, specs/ohlcv-fallback.md "Event log") for the review's date — `served` and `not_newer` symbol lists and
  `failed` (symbol → the exception class of its latest failure, never its
  text — a host name in it would fail the review's own check; a symbol served by a run
  after that failure, by the events' `ts`, is not failed). The log is read
  with undecodable bytes replaced: a damaged line is skipped, never the
  review. While the post-catalyst follow-up is on
  (`TRADINGAGENTS_POST_CATALYST_SESSIONS` > 0), the prompt's rules in force
  name it as the exception to the below-threshold rule. The message gets a line `行情兜底：Alpaca 补了 …；补数失败：X（类型）`,
  prefixed ⚠️ when anything failed; the prompt says only `failed` is an issue,
  and that a name not analysed may lack its price tape;
- `gate_unread` (2026-12-25, in a session only when it has any): the names whose
  pool gate gave no verdict that day, from the funnel's `gate_rule`
  (`fetch-error`, `data-gap`, `gate-error`). The fallback events cannot tell:
  a later reader may have served the same name. The prompt calls it an issue,
  and the message gets `⚠️ 股票池技术门没有结论（日线没读全）：X（data-gap）`.
- `price_reads`: how many price reads were skipped (budget spent) or
  failed, and how many closes were filled from the quote (`quote_filled`,
  named in `quote_filled_tickers`) — so an archived close from the quote is
  identifiable in `review.json` and in `prices/<day>/quote_filled.json`
  (R1); `failed_tickers` (name → why the read failed) and `unfilled` (name
  → why a missing day close, or the day's change, is not known) name them,
  in the facts and the message. **Unpriced names (2026-12-15):** a
  scoreboard-window name — neither a benchmark nor one of the day's names —
  that reads `no-usable-close` today and read so (or was already unpriced)
  in each of the latest `UNPRICED_AFTER_REVIEWS` (3) queued reviews before
  the day is moved out of `failed`/`failed_tickers` into `unpriced_tickers`
  and kept out of the ⚠ line (APGE and NUVL, 2026-11-10's pool, failed
  every review from early December: a daily warning and a review issue
  about nothing new). Fewer than 3 earlier reviews, or one that does not
  vouch for it, moves nothing; the day's own names always count as failed.
  The prompt says unpriced names are not a problem to report. The reasons: `no-session` — a later session
  is listed and finished and the day has no row at all (most likely a
  holiday; a later session still running, or a listed day with an unusable
  close, is `later-bar` instead); `previous-close-missing` — the day is
  listed but the session before it has an unusable close; `later-bar`,
  `before-close`, `no-prior-close`, `quote-error`, `quote-trade-date`,
  `quote-before-close`, `quote-unusable`, `missed-session` (the series
  also lacks the session before the day, or the quote's previous close is
  stale — never guessed: a two-session fill tried 2026-11-20 was withdrawn
  because ^HSI's quote carried a previous close one session old). Rendering: only
  `no-session`, or a `quote-trade-date` earlier than the day, of a cn/hk
  name whose market's benchmark (510300.SS, 2800.HK) shows the same gap goes
  under the ℹ️ 可能休市 note; every other reason — a US name, a single name
  of a market that traded (a suspension), `previous-close-missing` — is
  under ⚠️ 当天收盘或涨跌缺失.
  A truncated read is a fact in the prompt and a warning line in the
  message, never a quiet null.
  **US names with a hole (2026-12-25).** On 2026-12-23 Yahoo priced the day
  and not the session before, so 14 names had no daily move. The sessions SPY
  traded (its read comes first, next item) are the calendar for every US name
  after it: a name whose Yahoo series lacks a close of one of the newest 21
  (the day and the scoreboard's 20 before it) is read again from Alpaca's
  split-only bars, and that series (if adjusted like Yahoo's,
  specs/ohlcv-fallback.md "One scale") is used whole when it prices the day and
  Yahoo's does not, or else more of the 21. A day close it lacks too is filled
  from the quote or named in `unfilled`, like Yahoo's. Such names are listed in
  `alpaca_tickers`; the prompt says the change of source is no problem. Unlike
  SPY's own read this one needs the switch `TRADINGAGENTS_OHLCV_FALLBACK=alpaca`
  (ohlcv-fallback.md); it is tried only while the budget covers the adapter's
  worst case, and no more after 2 failures in a row. A session SPY traded that
  the series still omits becomes a None row, so no change spans it;
- **the US benchmark's read (2026-12-22).** On 2026-12-17 Yahoo returned an
  empty two-month SPY history: no prior close, so every US name's excess and
  all 20 scoreboard sessions were empty. SPY (the review's read of the `us`
  benchmark, given the day; the influencer read is unchanged) now comes from the first of three sources whose series has no
  problem, all inside the shared price budget:
  1. **Yahoo**, as before, read again once (`BENCHMARK_YAHOO_ATTEMPTS` = 2,
     3 s apart) when the read raises or its history has a problem;
  2. **Alpaca SIP daily bars** through the OHLCV fallback's adapter, asked
     for **split-only** adjustment — the basis of the review's Yahoo
     `auto_adjust=False` closes (the adapter's own default stays split and
     dividend) — from 75 days before the day. No keys is recorded
     `no-keys`, never an error. It is asked only while the remaining budget
     covers the adapter's worst case (two request deadlines and the retry
     pause, 42 s), else recorded `budget` and the cache is next — so a read
     that would have answered quickly is skipped too, and the budget still
     cannot interrupt a Yahoo or quote call already under way; only the default (unfetched) read asks
     Alpaca, so a test's injected fetch never does;
  3. **the local cache** `state_dir/daily_review/benchmark/SPY.json`: the
     bars of the last Yahoo or Alpaca series whose history had no problem,
     up to its first unusable close, written atomically after the read. It
     is merged with the cached bars only when every shared date agrees
     within 0.05 % (else replaced: a split or another adjustment moves every
     earlier close; SPY's dividends alone move them ~0.3 % a quarter — but
     never by a read that ends before the cache does), keeps
     150 days, and is not used when damaged, of another ticker or
     adjustment, or when its newest close is over 10 days before the day.

  Every source's bars are cut at the last final US session (a bar dated
  today before 16:30 New York, or later, is never a close); an unusable
  close stays in place as None, and a date listed twice with two different
  closes is unusable. **An omitted session is never a holiday by default:**
  a weekday with no row inside a series' range is a session unless it is one
  of the NYSE's regular holidays (orchestrator.md "US market holidays"). It becomes a None row — also between the last bar and
  a quote-filled day — so no day change, name change or scoreboard horizon
  jumps over it (Yahoo omitting only 2026-12-16 read as +4.44 % for 12-17
  instead of +3.30 %). A one-off closure (a day of mourning, a storm) is
  accepted only when Yahoo and Alpaca both omit the day inside their own
  ranges, no read lists it even without a close, and the cache, whatever its
  age, does not hold it; with one source only, its slot stays empty.
  A series' problems: `no-usable-close`; `gap:<date>` (the first unusable
  or omitted session before the day, or the day itself when a later bar is
  listed); `no-prior-close`;
  `stale:<date>` (the day not listed and a session missing between the
  series' last close and it); `short:<date>` (fewer than the scoreboard's 20
  closes before the day, from its first close — judged only when Alpaca or a
  cache can offer more; a short series is never cached);
  `day-missing` (after 16:30 New York no close for the day and no later
  bar, after the quote fill above — one quote read serves every source).
  Yahoo's retry ignores `day-missing` (a late listing is the quote's job).
  Without a problem-free source the best series is kept (no problem, then
  the scoreboard's 20 closes, then the day's close, then the newest close, then fewest unusable closes;
  the earlier source on a tie). Sources are **never mixed**: each lists its
  own sessions, so none is skipped between two of them, and the quote fill
  still refuses a missed session. A cache ending before the day still gives
  the scoreboard its history; the day's move (unless the quote fills it)
  and horizons past the cache's end stay null, never stale. The review of an
  older day gets no bar after that day, so a horizon that closed only later
  is not yet closed.
  When the read was not Yahoo's first answer or a problem remains,
  `price_reads.benchmark.SPY` gives `source` (`yahoo`, `alpaca`, `cache`,
  or null when nothing was usable — SPY is then failed as before),
  `adjustment` (`split`), `yahoo_attempts`, `through` (the newest close),
  `problem`, `cached_at` (cache only) and `not_used` (each other source
  tried → why). The message adds a line — ⚠️, or ℹ️ when a Yahoo retry
  alone fixed it — and the prompt says what each source means and that
  figures needing a SPY close after `through` are missing, not zero;
- a rolling scoreboard over the last 20 us sessions with a snapshot: the
  excess return over **1, 3 and 5 sessions** from the close before the
  pre-market decision (so it includes the overnight gap before the 09:45
  execution), by decision, brief impact word, Research Manager rating
  (recorded from the 2026-12-28 slot on) and PM rating; a
  horizon not yet closed, or whose start or end close is missing, is left out
  (only the two end closes are needed: a missing bar inside the span does not
  change the return between them). Each bucket gives its count `n`, mean,
  median, a trimmed mean (`int(n × 10 %)` samples dropped at each end, so
  none under 10) and `tickers`, its distinct names (one name's consecutive
  days overlap). The
  prompt has the model judge patterns on 3d/5d — 1d is one session's tape
  (2026-11-09: a sector rally made Underweight look inverted on 1d while its
  3d/5d agreed) — and never propose a change from 1d against 3d/5d. A
  proposal must also cite the median and the trimmed mean. A group
  difference that reverses or mostly vanishes on either one is a watch item,
  never a proposal. A bucket concentrated in a few names (`tickers` well
  under `n`) is named as a risk. Example, 2026-11-26: on 11-24 and 11-25 the
  review proposed an Underweight holding alert from a 5d mean of −7.34 %.
  That mean came from CAPR's −75 % crash in 3 of 37 rows; the median was
  −2.86 % and the trimmed mean −3.27 %, against Hold's −1.19 % and −2.22 %.
  The scoreboard is **directional only**: it starts before any order could
  fill and mixes the brief and feeds arms, so its `definition` and the prompt
  say it is never trade profit or a win rate;
- `trader_pm_funnel` (2026-12-17): the day's **scheduled US brief-arm**
  decisions only — ledger rows dated the day, no manual run, none decided
  after the day, the latest attempt per ticker — each linked by `run_id` to
  its decide event for the raw ratings. Counts: `n`; `rm_buy` (Research
  Manager Buy or Overweight; null when no run recorded one); `pm_buy` (a rating the
  runner projects to BUY: Buy or Overweight); `trader_buy` (the plan's own
  action); `both_buy_valid` (both, with a valid plan — before any gate, quote
  or risk check); `mismatch` (exactly one side says BUY); `plan_invalid`;
  `errors`; `pm_skipped` (the run ended at the Trader's HOLD with nothing
  held, specs/llm-cost.md R16: no PM rating by design, which the prompt says,
  so neither incomplete nor a mismatch); `incomplete` (no rating or no plan
  recorded: that side is not counted, nor a mismatch); `unlinked` (a brief decide event without a ledger
  row, outside `n`); `feeds_only` (names with only a feeds decision, outside
  every other count). Null when the ledger cannot be read;
- `closed_paper` (2026-12-17): the paper trades recorded closed by the
  **latest settlement** up to the day, one per entry order id among the runs
  whose latest outcome row has `paper.closed`. Two runs of one ticker and day
  share that id, and settle gives both the same closed `paper` (a BUY closed by
  a forced rerun's SELL): the trade counts once, on the run that submitted the
  entry, and the other run's copy is ignored whatever the row order. Settlement runs at the
  start of a slot, so a trade that exits during the day is normally recorded
  only by the next slot's: **today's exits may be missing**, with `n` 0 too.
  The prompt and the message line both say so, and the prompt sends the model
  to `fills` for today's exits. Return = realized P&L
  ÷ (average price × shares) of the run's own live entry order
  (`<date>-<session>-<ticker>-entry`, submitted by that run; a dry run or a
  bracket-leg row is never the entry). Rows settled or written after the day
  are ignored, so a late review never reads the future. Gives `n`, `wins`,
  `win_rate_pct`, `mean_win_pct`, `mean_return_pct` (all closed trades, gross
  of costs) and `excluded` (closed, but without a usable entry fill, or with no
  closed outcome on the run that submitted the entry; once per entry id). No
  closed trade: `n` 0 and null rates; losers only: rate 0 and a null mean
  win; a ledger that cannot be read: null. The message shows this and the
  funnel as one line each. The prompt keeps the three apart and, while the
  account is flat (`positions` read and empty), forbids proposals that only
  tune holding alerts;
- `influencer_shadow` ([influencer-signals.md](influencer-signals.md) R3):
  the shadow scores of influencer calls, refreshed just before (feed read,
  title extraction, one more price read) and left out when that step fails;
  the prompt marks it shadow data, never a rule, a watch item under 10
  samples.

The prompt also lists the trading rules in force (`RULES_IN_EFFECT`: each with
the code the pipeline emits, which a test checks still exists; plus the
rules without a code) and asks the model not to propose a live rule as new
(user decision 2026-11-20: reviews kept proposing the mixed-brief gate
after it went live).

One model call (the evaluator's model, `claude_command(..., role="eval")`,
schema-bound JSON, 300 s budget, usage component `daily_review`) writes, in
Chinese: a summary, issues (each with its evidence and severity), a strategy
verdict — `需要优化` / `继续观察` / `暂不调整` — and proposals (change, why,
evidence with counts, risk). The prompt requires evidence from the facts
only, calls a sample under 10 too small for a strategy change, and forbids
inventing data. **The review never changes the strategy**: proposals go to
the user, who decides.

A call that used a web tool (tool-call fields or a billed search) is
rejected: the review is the facts' alone. The output is checked before it
reaches anyone: every field has its schema shape and no text carries a
link or markup (any scheme, `www.`, a markdown link, an HTML/Lark tag, a
domain-like host other than a numeric exchange symbol — a plain comparison
such as `超额>2%` or `NVDA<SPY` is fine), and stays within its size bounds — an over-long field or list is cut to
its bound (with …), never a reason to drop the review (2026-11-18 lost one
that way); the log names the rule a rejected review failed
(300 characters a field, at most 8 issues, 5 proposals, 6 watch items, in the
prompt and the check — not the schema, which codex sends in OpenAI strict form; a rendered message over 6000 characters is replaced by
the facts). A rejected review gets **one retry**, its prompt appended with
that rule's fixed text, within what the first call left of the 300 s model
budget (none with under 90 s left); a timeout, envelope or web-tool failure
is not retried (2026-11-27 lost a review for quoting the facts' keys as
`us.macro`, which reads as a host; a replay of that prompt failed one time
in two). The prompt shows no dotted key path itself and tells the model to
name a field by its own key. A failure falls back to the facts. Every step but the send is guarded (facts, model, archive), so the
day's message is always queued.

The result is rendered as one Lark message to the trades group through the
trades outbox (key `review:<day>`, exactly once), and written to
`reviews/<day>/review.md` and `review.json`. Without the model (failure,
timeout) the facts alone are sent with `复盘模型不可用` — the day's data is
never lost.

### R3 — Schedule

The hourly watchdog (`_hourly_trade_notifications`, guarded) calls
`maybe_start`: once the New York clock is past 17:00 on a weekday whose us
funnel snapshot exists (a NYSE holiday has no us slot: its cn snapshot is
enough), it runs the review **inline** (its log is the watchdog's): the
price reads share a 240 s budget, read benchmarks first, then the day's
names, then the scoreboard window newest first (tickers left are skipped,
counted in `price_reads`) and the model call (its one retry included) has its own 300 s budget, inside the watchdog
task's 15-minute limit. Between them the influencer step adds at most about
4 minutes: a 20 s feed read per source, extraction within a 90 s budget (no
call starts after it; one call can run 60 s past it) and a 60 s price read. It runs whether or not a trades webhook exists. Marks
`state_dir/daily_review/<date>.started|done`: a started run older than 2 h is
retried, a done day never re-runs, and a day left undone (the host off all
evening, the drive missing past midnight) is still picked up for 3 days
(Monday reaches Friday), after a holiday weekend for 4 (Monday 12-28 reaches
Thursday 12-24), oldest first; a regular NYSE holiday, or a weekday the
broker's calendar calls closed, is archived and marked done without a model
call or a message (no broker calendar: the regular one stands). The read-only broker is
built for the calendar; its account/positions/fills snapshot is taken only
when the day is today; the done mark is written once the message
is queued (or when no trades channel is configured — the review is then only
archived, with a warning). By hand, `python -m pipeline.daily_review run
--date D` loads the repo `.env` first, like every job.

### R4 — Offline replay comparison (research only, 2026-12-17)

`python -m devtools.strategy_replay` compares entry filters on recorded
plans, each trade on its own. It only reads the ledger and the ticker briefs,
makes no network call and writes nothing. No order, quote, risk or eval rule
reads it; the pretest behind it did not support relaxing a safeguard.

- **Sample**: the ledger's pair selection, then per (date, ticker) the latest
  scheduled US brief attempt, kept when it is an executable BUY (valid plan).
- **Outcome**: the latest outcome's `execution_replay`. `session_closed`,
  `session_unread`, no replay, unfilled, ambiguous, still open and unusable
  rows are counted by state and never enter a rate. Return =
  `realized_rr` × (`entry_zone[1]` − `stop`) ÷ `fill_price`, less an optional
  round-trip `--cost-bps`.
- **Variants**: `all`; `s8c_non_mixed` (the adapter's own S8c check on the
  brief the run read: inside the brief directory, SHA-256 matching, Impact not
  mixed); `s8c_non_mixed_1r` (and a first target of at least 1 R from the
  limit); `no_brief_reference` (the run read no ticker brief — never merged
  into the verified ones). A changed, missing or out-of-directory brief is
  `unverified` and is only in `all`.
- **Reading**: each variant over the whole period and before / from one split
  date (default: the median decision date of the closed trades), with every
  eval verdict and again without rows whose macro or ticker eval is `missing`.
- **Bound**: `--until D` filters the raw rows before any pair, attempt or
  latest-outcome selection. It keeps decisions with a slot date and a
  `decided_at` on or before D, and outcomes with a `settled_at` on or before D.
  Both timestamps count by UTC day, D included; a missing, malformed or
  zone-less one drops the row. A later forced rerun of an old slot therefore
  changes nothing. Without `--until` every row is read.
- **Repeatability**: the bounded statistics repeat while the ledger only grows
  with rows stamped after D, its earlier rows are unchanged (no edits, no
  backdated writes) and the ticker briefs those runs read are still present
  with matching hashes. The printed SHA-256 values cover the whole input files,
  later rows included: they identify the exact input and change as the ledger
  grows, even when the bounded statistics do not.
- **Limits**: daily bars, no portfolio caps, and overlapping same-ticker
  plans: a screen for ideas, never proof that a rule pays.

## Prior art (specs/README.md rule 6)

- **freqtrade** — https://github.com/freqtrade/freqtrade @ `0789f5d5c3e7`,
  GPL-3.0 (design reference only, nothing copied): `/daily`, `/performance`
  and `/profit` Telegram reports summarise a bot's trades per day from its
  own trade database. Taken: one daily summary built from the system's own
  records, sent where the trades go. Avoided: profit-only reporting — this
  review also judges the research and the gates.
- **NautilusTrader** — https://github.com/nautechsystems/nautilus_trader @
  `df64cfe7b63f`, LGPL-3.0 (reference only): its portfolio analyzer computes
  return statistics from fills and positions after a run. Taken: the facts'
  numbers (moves, excess, scoreboard, account, fills) are computed from
  recorded fills/positions and prices, never by the model; the model's own
  prose figures are bound only by the prompt (cite the facts, invent nothing)
  — the user checks them against the archived `review.json` facts.
- **QuantConnect LEAN** — https://github.com/QuantConnect/Lean @
  `06eb5cb315c7`, Apache-2.0 (reference only, nothing copied): its result
  handler writes per-day statistics and orders into a results package next to
  the run. Taken: a by-date archive of every input next to the review, so a
  day can be re-examined later. Avoided: a single monolithic results blob —
  categories by date keep the archive browsable and re-archivable.
- **This repository's retry pattern** (trade outbox, research-digest pending
  marks): started/done marks with a stuck-retry age.

## Acceptance criteria

1. `archive_day` writes each category under `<root>/<category>/<day>/`,
   atomically and idempotently; missing inputs are skipped.
2. `build_facts` contains no brief prose, only structured fields and numbers.
3. One review message per day reaches the trades group; a model failure
   still sends the facts.
4. The review proposes, never applies, a strategy change.
5. The watchdog runs the review once per day after 17:00 ET, inline; a
   stuck run is retried after 2 h; a by-hand run loads `.env`.
6. A model call that used the web, a malformed or unsafe review, or any
   failure before the send still sends the facts; the archive never
   replaces a file with an empty one (a missing or empty source, a partial
   price refetch — closes are merged, never dropped).
7. Tests are offline (the broker is replaced in every test).
8. A retry never calls the model again for a queued day; a holiday sends
   nothing; a day undone at midnight is still reviewed within 3 days, or up
   to the next session after a holiday weekend.
9. The directional scoreboard, the day's Trader / PM funnel and the closed
   paper trades are separate facts; no closed trade never reads as a 0 % win
   rate, and no row after the review's day is used. The closed trades are
   always stated as of the latest settlement, never as complete for today.
10. The replay comparison is read-only and offline, and never counts a
    missing, unfilled, ambiguous or open replay as a win or a loss.
11. SPY is read again once, then from Alpaca's split-only SIP bars, then
    from the local cache of the last complete read; it never takes a running
    or future session, a series of another adjustment, a session skipped
    between sources or a close older than its source's own; a degraded read
    is named in `price_reads.benchmark` and the message; without Alpaca keys
    or a cache the review goes on as before.
