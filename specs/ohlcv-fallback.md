# OHLCV fallback (incomplete Yahoo frames)

**Builder:** Claude Code · **Status:** Implemented (off until `TRADINGAGENTS_OHLCV_FALLBACK=alpaca`)

## Problem

SNDK split 8:1 on 2026-11-20. From that session on, the five-year
`yf.download(auto_adjust=True)` the analysis fetches before each run listed
the new sessions with volume but no prices (11-23: a priceless 11-20 row;
12-04: rows to 11-19, then a priceless 12-03 row). `_clean_dataframe` drops
priceless rows, so:

- 11-23, 11-24 and 11-26 analysed SNDK on 11-19 closes without any warning
  (the stale guard allows 10 calendar days);
- 11-30 to 12-04 every SNDK run failed as `No market data … stale` — five
  slots of `分析出错` while SNDK rose 31% from 11-24.

A fetch at 22:00 ET on 12-04 returned complete rows again, so Yahoo
repaired its series; nothing in the pipeline would have noticed either way.

## Rule

A Yahoo OHLCV frame (after the look-ahead filter to the requested date) is
**incomplete** when either:

1. **Priceless tail** — a row dated on or before the requested date, after
   the newest row with a Close, has no Close (the session is listed, its
   prices are missing); or
2. **Short** — it stops too early. The newest priced row must be that of the
   exchange's last regular session before the requested date where that is
   known: the NYSE's for a US listing (orchestrator.md "US market holidays"),
   the announced days for `.SS`, `.SZ` and `.HK` ("Mainland and Hong Kong
   holidays", 2026-12-26). A one-off closure, which no calendar knows, only
   costs one fallback attempt that is discarded as not newer (rule 4). For any
   other symbol, or in a year not recorded, the newest priced row must not
   be `INCOMPLETE_MIN_MISSING_WEEKDAYS` (2) or more weekdays before the
   requested date: a normal pre-market run misses 0 weekdays, a one-day
   holiday 1. Until 2026-12-25 US listings followed the weekday rule too, so
   a graph could run one session behind without a word.

In `load_ohlcv` only, an empty five-year download (`Yahoo Finance returned
no rows`) is treated the same way. `get_YFin_data_online` keeps upstream
behavior on an empty range: it raises `NoMarketDataError` without asking
Alpaca (a range with no rows at all is not the incomplete-frame failure
this spec covers).

When a frame is incomplete:

3. With `ohlcv_fallback = "off"` (the default, upstream behavior) nothing
   changes: the priceless rows are dropped and the 10-day stale guard still
   raises. Since 2026-12-26 the guard passes a frame that reaches the exchange's
   last session before the requested date however long ago that was: the
   mainland's Lunar New Year leaves 11 days between two sessions.
   `load_ohlcv` adds a warning log naming the reason; `get_YFin_data_online`
   does not even run the check.
4. With `ohlcv_fallback = "alpaca"`, a plain US equity symbol (1-5 letters,
   optional class suffix; Yahoo `BRK-B` = Alpaca `BRK.B`) is re-read from
   Alpaca's consolidated (SIP) daily bars, split- and dividend-adjusted like
   `auto_adjust=True`. The bars are cleaned, filtered to the requested date
   (no look-ahead), must pass the same stale guard, and are used **only if
   their newest row is newer than Yahoo's newest priced row**. Otherwise —
   or on any fetch error, missing keys, or a symbol Alpaca cannot price —
   the Yahoo behavior of rule 3 applies. The fallback never raises.
5. Every use of the fallback logs `OHLCV for <SYM> from Alpaca daily bars
   through <date> (Yahoo: <reason>)`.

Both OHLCV readers follow the rule:

- `load_ohlcv` (indicators and the verified market snapshot) returns the
  fallback frame; `load_ohlcv_with_source` also says which source served it.
- `get_YFin_data_online` (`get_stock_data`, yfinance vendor), for a
  non-empty incomplete range, renders the fallback rows in the requested range under a header line
  `# Source: Alpaca SIP daily bars, split- and dividend-adjusted (Yahoo's
  series was incomplete: <reason>)`. Its other columns (dividends, splits)
  are absent in that case.

### Plan validator (2026-12-17)

On 2026-12-16 the MU graph was served fresh Alpaca bars, but the analysis
runner then validated its BUY plan against its own Yahoo read, whose last
closes were NaN. The runner's price reference (`default_ohlcv_fetcher`) now
reads `load_finished_ohlcv`: the same loader, adjustment, day caches and
fallback rules as `load_ohlcv`, applied to finished sessions only.

- **Finished sessions only.** Rows end at the last session on or before the
  analysis date whose market closed at least 30 minutes ago; an in-progress
  bar is never a last close. For a pre-market run that is an earlier day, so
  the child's cached frames are reused as they are, without a second download.
- **So is the choice of source (intentional).** Later rows are dropped before
  the completeness rule too, so neither a partial price nor a missing Close of
  the day in progress can move the check to another vendor. The graph's read
  does count that day: during the session a priceless run-day row can send the
  graph to Alpaca while the validator stays on Yahoo's finished bars. In a
  scheduled pre-market run the run day normally has no bar yet and both reads
  decide on the same finished rows, which covers MU on 12-16. The graph's
  frame is not pinned: the request time, a cache refresh or the cutoff below
  can change the rows or the vendor between the two reads, and no vendor
  identity is promised.
- **Cache written after the bar was final.** Day files are keyed by the host's
  date. At 16:45 New York it is already tomorrow in Shanghai, so a file written
  during the session passes for a past day's, and the refresh TTL says nothing
  about the close either. The validator takes a cached Yahoo or Alpaca file
  only if it was written at or after the finished bar's final instant: the
  market-local close of the last weekday up to that day (a weekend rolls back
  to Friday) + 30 minutes. The file time is read before the rows, so a file
  rewritten in between never looks newer than what was read. An older file is
  fetched again; if that fails there is no price reference. The graph's own
  reads keep the TTL rule alone.
  Limits: the file time is when the rows were saved, seconds after the vendor
  answered (the 30 minutes absorb that); a weekday holiday or an early close
  counts as a normal session, which costs at most one extra fetch; a vendor's
  later revision goes unnoticed. The new file replaces the shared day file, so
  later graph reads that day are served it too.
- **Fails closed.** `load_ohlcv` may serve an incomplete Yahoo frame (rule 3);
  the validator never does. After the fallback had its chance it raises when
  the newest bar is not the last finished session's (below), when fewer than
  15 priced bars exist (ATR14 and its first previous close), or when a listed
  bar inside those 15, or after them, is unusable. The BUY plan is then
  invalid (`reference data unusable`) and never executes.
- **Unusable bar.** Judged on the rows as delivered, before cleaning: Open,
  High, Low or Close is missing, not finite or ≤ 0, or High is below / Low is
  above another price of the bar (beyond 1e-6 relative, the rounding of
  adjusted prices). Cleaning would fill a missing range price from a
  neighbouring session, and would drop a row without a Close, so that the next
  true range spans two sessions. A bad bar before the 15 changes nothing.
- The check covers Yahoo's and the fallback's rows alike, fresh or cached, and
  each source answers for its own rows only: a Yahoo hole never rejects a
  complete fallback frame. A hole between priced rows does not trigger the
  fallback (the two triggers above are unchanged), so the plan is rejected,
  not checked on other bars, even if the run day's own row sent the graph to
  Alpaca.
- **Last finished session.** The rule is the price tape's (specs/price-tape.md):
  the newest bar must be that of the last regular NYSE session up to that day
  (2026-12-25, orchestrator.md "US market holidays"; the last weekday until
  then, so no BUY plan was valid on the first session after a holiday), of the
  last mainland or Hong Kong session for `.SS`, `.SZ` and `.HK` (2026-12-26), or
  of the last weekday for a symbol of another exchange. A missing session has
  asked the fallback first (rule 2); when that does not reach the last
  finished session either, the check fails, where the graph runs on. So it
  does after a one-off closure, which the calendar does not know.
- **CN/HK exception.** In a year whose holidays are not recorded, `.SS`, `.SZ`
  and `.HK` symbols skip the last-session rule only (their markets close for
  whole weeks): a newest bar up to the stale guard's 10 calendar days old is
  tolerated, so an omitted session can go unseen there. Until 2026-12-26 this
  held for every year. Those plans never reach the execution adapter.
- Reads are serialized in the runner: `yf.download` collects its result in
  module globals, so two concurrent ticker jobs could swap prices.
- Its event-log lines carry the analysis date, like the graph's.

### Alpaca details

- Keys are resolved like the execution adapter's S7: `ALPACA_API_KEY` /
  `ALPACA_SECRET_KEY`, else `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY`.
- The free data plan serves SIP history only up to 15 minutes ago, so the
  request always ends at `now − 16 min`.
- Bars are stamped at New York midnight; the row date is the New York
  session date.
- The fetched frame is cached next to the Yahoo file as
  `<SYM>-Alpaca-data-<start>-<end>.csv`, with the same day key and the same
  same-day refresh TTL. An empty or failed fetch is never cached.
- **Deadline and retry (2026-12-15).** alpaca-py sets no request timeout,
  and on 2026-12-14 a read from the server hung for minutes. Each bars
  request runs on a daemon thread abandoned after `REQUEST_DEADLINE_S`
  (20 s, DNS and connect included), so a stalled socket can neither hold the
  run nor block the process's exit. A transient failure — a timeout, an
  unreachable host (requests' errors are `OSError`s) or a 5xx — is retried
  once after `RETRY_PAUSE_S` (2 s); anything else (a 403 refusal, no keys)
  raises at once, a rejected symbol as `NoMarketDataError`.
- **Adjustment (2026-12-22).** `fetch_daily_ohlcv(..., adjustment=)` takes
  `all` — the default, unchanged: split- and dividend-adjusted bars for this
  fallback —, `split`, or (2026-12-25) `raw`, the prices as traded; any other
  value raises before a request. The daily review and the pipeline readers
  below ask `split`, the basis of their Yahoo `auto_adjust=False` closes
  (specs/daily-review.md R2); deadline and retry are the same.
- **One failed read per run.** A process (one analysis run) remembers the
  cache files whose Alpaca read failed and does not read them again: a run
  calls the loader once per indicator, and each call would otherwise wait
  out the same failing request.

### Pipeline readers (2026-12-25)

The price tape and the pool's technical gate read Yahoo themselves
(`Ticker.history`, `auto_adjust=False`) and had no second source. On
2026-12-16 and 2026-12-23 Yahoo listed the session before the run without
prices, or gave only a few weeks of history, for every US name: no brief of
either slot had a price tape, every gate verdict was `fail`, and five nominees
(GILD, LITE, MRVL, JBL, WOLF) were dropped for it. Both now read
`pipeline/daily_bars.py`, under the same switch, keys, deadline and retry. It
is a second reader, not the loader above, because it needs the prices sources
quote: adjusted for splits, not for dividends.

- **Same basis.** Yahoo's `auto_adjust=False` bars, or Alpaca's `split` ones.
  Measured on 19 names × 43 sessions: closes at most 0.5 basis points apart,
  volumes at most 8 % (median ratio 1.00).
- **Finished sessions only.** A US listing's bars end at the last regular NYSE
  session past 16:30 New York.
- **Incomplete** means, for a US listing: Yahoo raised or gave no rows; one of
  the 5 newest regular sessions has no row; there are fewer rows than the
  caller needs (16 for the tape, 100 for the gate); or one of that many newest
  rows has no price. An older omitted session is no trigger: it may be a
  one-off closure, and would ask again for months.
- **One source per series.** The series is then read again from Alpaca. The
  source whose prices reach the newer session serves all of it; at a tie the
  one that prices more of the sessions needed; at a full tie Yahoo.
- **One scale.** Alpaca's bars count only when its close of the oldest needed
  session both sources price is within 0.5 % of Yahoo's (26 names over 100
  sessions: at most 0.3 %). It is not when only one of them has adjusted for a
  fresh split, or for a spin-off, which Yahoo adjusts for and Alpaca does not
  (HON, 2026-06-29): the step would read as a real move. Such a read is
  `failed` (`ScaleMismatch`) and Yahoo's bars stand with their gap. The daily
  review's second read of a US name follows the same rule.
  Accepted limits: only shared sessions can be compared, so a step older than
  Yahoo's truncated history (2026-12-16: a few weeks of it) goes unseen, and
  with no shared session (Yahoo raised, or gave no rows) nothing is compared;
  Alpaca serves in both cases, since refusing would end the fallback on the
  very days it is for. Alpaca adjusts for splits itself, so what stays unseen
  is a spin-off of the last 100 sessions. A wrong Yahoo close on the oldest
  shared session costs the name its verdict that day.
- **The gap is said, not hidden.** A session only the source *not* served
  prices is a `gap`; so is the last finished session when neither prices it,
  and Yahoo's own problem when Alpaca could not be read. An older session
  neither prices did not trade, and a short history both agree on is a recent
  listing. With Yahoo alone (fallback off, or another exchange's
  symbol) no rows at all, or an unpriced one among the last 20, is a gap. The gate gives no
  verdict across a gap (pool-builder.md stage 3); the tape's own rules cover a
  missing close (price-tape.md P1).
- **Splits** are those either source knows: Yahoo's `Stock Splits` column, and
  where Alpaca was read its `raw` closes against its `split` ones (a second
  request, for the tape only). When even the newest bar is rescaled, the split
  has not traded yet and no close is on a quoted scale.
- **Giving up.** After 2 failed Alpaca reads in a row, or 90 s of them in all
  (failures and slow successes alike), the process stops asking: a pool build
  reads up to 30 names, each can take two request deadlines, and its gate has
  180 s in all. A symbol Alpaca has no bars for, or rejects (`NoMarketDataError`
  from `fetch_daily_ohlcv` either way), does not count.
- **Event log:** the lines below, with the New York date of the read, for the
  outcomes `served`, `not-newer` and `failed` (`off` and `ineligible` are the
  loader's only). `served` means complete: Alpaca's bars that price more than
  Yahoo's and still leave a hole are `failed` (`StillIncomplete`).

### Event log (2026-12-15)

On 2026-12-10 MU failed with `Yahoo Finance returned no rows` and the
fallback did not rescue it, but the child run's warnings were discarded, so
the cause could not be told. With `ohlcv_fallback_log` set, every decision
on an incomplete frame is appended to that file as one JSON line:

```json
{"ts": "2026-12-10T10:56:02Z", "symbol": "MU", "date": "2026-12-10",
 "outcome": "failed", "reason": "Yahoo Finance returned no rows",
 "through": null, "detail": "TimeoutError: Alpaca bars request exceeded 20s", "pid": 4242}
```

- `outcome`: `served` (Alpaca rows used; `through` = their newest date),
  `not-newer` (`through` = Alpaca's newest, kept Yahoo), `failed`
  (`detail` = exception class and message, at most 200 characters), `off`
  (the fallback is not configured), `ineligible` (not a US equity).
- One line per (symbol, requested date, outcome) per process; a later run
  of the same day writes its own line. A read the run remembers as failed
  still writes a `failed` line (with the first failure's detail) for each
  further requested date.
- The directory is created when needed; a write that fails is a warning,
  never a failed read. No path configured: nothing is written. A leading
  `~` is expanded, by the writer and by the daily review alike (a `.env`
  value is never shell-expanded).
- The daily review reads the day's lines (specs/daily-review.md R2).

## Configuration

| Setting | Env var | Values | Default |
|---|---|---|---|
| `ohlcv_fallback` | `TRADINGAGENTS_OHLCV_FALLBACK` | `off`, `alpaca` | `off` |
| `ohlcv_fallback_log` | `TRADINGAGENTS_OHLCV_FALLBACK_LOG` | a file path | `""` (no log) |

## Prior art

- Official `alpaca-py` SDK (Apache-2.0, already a dependency for the news
  feed and execution adapter): `StockHistoricalDataClient.get_stock_bars`
  with `Adjustment.ALL`, `DataFeed.SIP`; the SDK pages the request itself.
- yfinance's own `repair=True` price repair was considered and rejected: it
  rebuilds bad prices from finer intervals of the same Yahoo service, which
  returned no prices at all for those sessions.
- Upstream's vendor router (`route_to_vendor`) only chains vendors the user
  listed (#988); the fallback keeps that principle by being opt-in, and it
  sits at the OHLCV loader because the verified market snapshot and the
  indicators read `load_ohlcv` directly, not through the router.

## Acceptance criteria

1. A frame with a priceless tail, or a US listing's frame that stops before
   the last regular session, is served from Alpaca when the fallback is on and
   Alpaca's bars are newer; never with bars after the requested date.
2. With the fallback off, `load_ohlcv` and `get_YFin_data_online` return
   what they returned before, with no extra network call (`load_ohlcv`
   logs a warning).
3. A complete Yahoo frame, a non-US symbol, or bars that are not newer never
   use Alpaca; a failed fetch keeps Yahoo's result or its stale error.
4. Alpaca bars are cached for the day; an empty or failed fetch is not.
5. The env var rejects any value other than `off`/`alpaca`.
6. Tests are offline (`tests/test_ohlcv_fallback.py`).
7. A stalled Alpaca request is abandoned at its deadline; a transient
   failure is retried once, a refusal never; a run never repeats a failed
   read.
8. With a log path, each incomplete-frame decision is one JSON line per
   (symbol, date, outcome) per process; without one, nothing is written; a
   failing write never fails the read.
9. The plan validator reads its last close and ATR14 through the graph's
   loader (same adjustment, day caches and fallback rules), but both its rows
   and its choice of source depend on finished sessions only. When those need
   the fallback, the plan is checked on the fallback rows; a partial or
   priceless run-day row never selects the source, so the graph's frame and
   vendor may differ, during the session or after a cache refresh. It never
   uses an unfinished bar, a window across a listed hole, or a series that stops
   before the last finished session (CN/HK aside in a year not recorded); without usable data it
   returns none and the BUY plan is invalid. The graph's own read rules do not
   change.
10. The plan validator never reads a Yahoo or Alpaca day file written before
    the finished bar was final, whatever the host's date or the file's age; a
    file written since is reused without a request.
11. The price tape and the gate read a US listing's incomplete Yahoo series
    whole from Alpaca, or are told its gap; a complete series and another
    exchange's symbol make no extra request (`tests/test_daily_bars.py`).
