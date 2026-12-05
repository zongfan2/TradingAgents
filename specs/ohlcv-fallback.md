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
2. **Short** — its newest priced row is `INCOMPLETE_MIN_MISSING_WEEKDAYS`
   (2) or more weekdays before the requested date. A normal pre-market run
   misses 0 weekdays and a one-day market holiday 1; a longer holiday only
   costs one fallback attempt that is discarded as not newer (rule 4).

In `load_ohlcv` only, an empty five-year download (`Yahoo Finance returned
no rows`) is treated the same way. `get_YFin_data_online` keeps upstream
behavior on an empty range: it raises `NoMarketDataError` without asking
Alpaca (a range with no rows at all is not the incomplete-frame failure
this spec covers).

When a frame is incomplete:

3. With `ohlcv_fallback = "off"` (the default, upstream behavior) nothing
   changes: the priceless rows are dropped and the 10-day stale guard still
   raises. `load_ohlcv` adds a warning log naming the reason;
   `get_YFin_data_online` does not even run the check.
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

## Configuration

| Setting | Env var | Values | Default |
|---|---|---|---|
| `ohlcv_fallback` | `TRADINGAGENTS_OHLCV_FALLBACK` | `off`, `alpaca` | `off` |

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

1. A frame with a priceless tail or a 2+-weekday gap is served from Alpaca
   when the fallback is on and Alpaca's bars are newer; never with bars
   after the requested date.
2. With the fallback off, `load_ohlcv` and `get_YFin_data_online` return
   what they returned before, with no extra network call (`load_ohlcv`
   logs a warning).
3. A complete Yahoo frame, a non-US symbol, or bars that are not newer never
   use Alpaca; a failed fetch keeps Yahoo's result or its stale error.
4. Alpaca bars are cached for the day; an empty or failed fetch is not.
5. The env var rejects any value other than `off`/`alpaca`.
6. Tests are offline (`tests/test_ohlcv_fallback.py`).
